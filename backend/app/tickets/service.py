"""工单流转的公共规则，供接口和巡检复用。"""
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models import Staff, Ticket, TicketEvent
from app.tickets.sla import change_pause, utc

OPEN = {"new", "doing", "wait_customer", "wait_rd", "to_reply"}
LABELS = {"new": "待受理", "doing": "处理中", "wait_customer": "等客户", "wait_rd": "等研发",
          "to_reply": "待回复客户", "solved": "已解决", "closed": "已关闭"}
TRANSITIONS = {
    "new": {"doing", "closed"},
    "doing": {"wait_customer", "wait_rd", "to_reply", "solved", "closed"},
    "wait_customer": {"doing", "solved", "closed"},
    "wait_rd": {"doing", "to_reply", "solved", "closed"},
    "to_reply": {"solved", "closed"},
    "solved": {"doing", "closed", "new"},
    "closed": {"doing", "new"},  # 没接过单的重开后回到待受理，由负责人接单
}


def add_event(session: Session, ticket: Ticket, actor: Staff | None, kind: str, text: str,
              data: dict | None = None, at: datetime | None = None) -> TicketEvent:
    now = utc(at or datetime.now(timezone.utc))
    # 一个动作里连着记的几条（认领、状态、接单）时间相同，往后错开 1 微秒，处理记录按发生顺序排
    last = getattr(ticket, "_last_event_at", None)
    if last is not None and now <= last:
        now = last + timedelta(microseconds=1)
    ticket._last_event_at = now
    ticket.updated_at = now
    event = TicketEvent(ticket_id=ticket.id, actor=actor.name if actor else "系统",
                        actor_id=actor.id if actor else None, kind=kind, text=text, data=data, at=now)
    session.add(event)
    return event


def sla_noted(session: Session, ticket: Ticket, event_kind: str, sla_kind: str) -> bool:
    """这一项（首次响应/解决）记过「快到时限」或「已超时」没有。时限按新规则重算（sla_reset）之前记的不算。"""
    from sqlalchemy import select
    events = session.scalars(select(TicketEvent).where(TicketEvent.ticket_id == ticket.id,
                             TicketEvent.kind.in_((event_kind, "sla_reset")))
                             .order_by(TicketEvent.at, TicketEvent.id)).all()
    noted = False
    for event in events:
        if event.kind == "sla_reset":
            noted = False
        elif (event.data or {}).get("kind") == sla_kind:
            noted = True
    return noted


def record_breach(session: Session, ticket: Ticket, at: datetime) -> None:
    """流转前补记已超时的事项，避免巡检间隔内接单或结案漏记。"""
    from sqlalchemy import select
    if ticket.status not in OPEN:
        return
    first = ticket.accepted_at is None
    due = ticket.first_response_due if first else ticket.resolve_due
    effective = ticket.paused_at if not first and ticket.paused_at else at
    if not due or utc(effective) < utc(due):
        return
    kind = "first_response" if first else "resolve"
    if first:
        ticket.first_breached = True
    else:
        ticket.resolve_breached = True
    session.flush()
    if not sla_noted(session, ticket, "sla_overdue", kind):
        add_event(session, ticket, None, "sla_overdue", "首次响应已超时" if first else "给客户答复已超时",
                  {"kind": kind}, at)


def transition(session: Session, ticket: Ticket, target: str, actor: Staff | None, *, note: str = "",
               close_reason: str | None = None, at: datetime | None = None) -> None:
    old = ticket.status
    if target not in TRANSITIONS.get(old, set()):
        raise HTTPException(409, f"不能从{LABELS.get(old, old)}转为{LABELS.get(target, target)}")
    if target == "closed":
        valid = {"manual", "auto"} if old == "solved" else {"duplicate", "mistake"}
        if close_reason not in valid:
            raise HTTPException(409, "关闭原因不符合当前状态")
    if target == "wait_customer" and not note.strip():
        raise HTTPException(422, "请填写需要客户补充的信息")
    now = utc(at or datetime.now(timezone.utc))
    if isinstance(ticket, Ticket):
        record_breach(session, ticket, now)
    change_pause(ticket, old, target, now)
    ticket.status, ticket.status_changed_at = target, now
    if target == "solved":
        ticket.solved_at = now
    if target == "closed":
        ticket.closed_at, ticket.close_reason = now, close_reason
    if old in {"solved", "closed"} and target in {"doing", "new"}:
        ticket.solved_at = ticket.closed_at = ticket.close_reason = None
        ticket.merged_into_id = None  # 重开了就不再算并到别的单
    actor_name = actor.name if actor else "系统"
    suffix = f"（{note.strip()}）" if note.strip() else ""
    add_event(session, ticket, actor, "status", f"{actor_name}：{LABELS[old]} → {LABELS[target]}{suffix}",
              {"from": old, "to": target}, now)


def can_view(session: Session, ticket: Ticket, staff: Staff) -> bool:
    from app.models import Role, Team, TicketCollaborator

    if staff.role == Role.ADMIN or ticket.assignee_id in (None, staff.id):
        return True
    if session.get(TicketCollaborator, (ticket.id, staff.id)) is not None:
        return True
    if ticket.team_id and ticket.team_id == staff.team_id:
        return True
    team = session.get(Team, ticket.team_id) if ticket.team_id else None
    return bool(team and team.lead_id == staff.id)


def can_edit(session: Session, ticket: Ticket, staff: Staff) -> bool:
    from app.models import Role, Team, TicketCollaborator

    if staff.role == Role.ADMIN or ticket.assignee_id == staff.id:
        return True
    if session.get(TicketCollaborator, (ticket.id, staff.id)) is not None:
        return True
    team = session.get(Team, ticket.team_id) if ticket.team_id else None
    return bool(team and team.lead_id == staff.id)


def can_transfer(session: Session, ticket: Ticket, staff: Staff) -> bool:
    from app.models import Role, Team

    if staff.role == Role.ADMIN or ticket.assignee_id == staff.id:
        return True
    team = session.get(Team, ticket.team_id) if ticket.team_id else None
    return bool(team and team.lead_id == staff.id)


def pick_assignee(session: Session, channel, group_id: str) -> Staff | None:
    """和会话分流同一套规则：群负责人在线给负责人，否则给同组在线、手上未结工单最少的；永远不分给管理员。"""
    from sqlalchemy import func, select
    from app import auth, routing
    from app.models import Role

    owner = routing.owner_of(session, channel, group_id)
    if owner is None:
        return None
    owner_takes = owner.role == Role.SUPPORT
    if owner_takes and auth.is_online(owner):
        return owner
    if owner.team_id:
        mates = list(session.scalars(select(Staff).where(
            Staff.team_id == owner.team_id, Staff.active.is_(True), Staff.id != owner.id, Staff.role == Role.SUPPORT)))
        online = [s for s in mates if auth.is_online(s)]
        # 负责人是管理员时，同组都不在线也照样给同组的人，不留给管理员
        pool = online or ([] if owner_takes else mates)
        if pool:
            counts = dict(session.execute(select(Ticket.assignee_id, func.count(Ticket.id)).where(
                Ticket.status.in_(OPEN), Ticket.assignee_id.is_not(None)).group_by(Ticket.assignee_id)).all())
            return min(pool, key=lambda s: (counts.get(s.id, 0), s.name))
    return owner if owner_takes else None


def release_assigned(session: Session, staff: Staff) -> None:
    """停用后只处理未结单；原群负责人停用时仍尝试其组内在线成员。"""
    from sqlalchemy import func, select
    from app import auth
    from app.models import GroupOwner, Role

    rows = session.scalars(select(Ticket).where(Ticket.assignee_id == staff.id,
                                                Ticket.status.in_(OPEN)).with_for_update()).all()
    for ticket in rows:
        member = pick_assignee(session, ticket.channel, ticket.group_id) if ticket.channel and ticket.group_id else None
        owner_row = session.get(GroupOwner, (ticket.channel, ticket.group_id)) if ticket.channel and ticket.group_id else None
        if member is None and owner_row and owner_row.owner_id == staff.id and staff.team_id:
            mates = [m for m in session.scalars(select(Staff).where(Staff.team_id == staff.team_id,
                     Staff.active.is_(True), Staff.id != staff.id, Staff.role != Role.DEVELOPER)) if auth.is_online(m)]
            if mates:
                counts = dict(session.execute(select(Ticket.assignee_id, func.count(Ticket.id)).where(
                    Ticket.status.in_(OPEN), Ticket.assignee_id.is_not(None)).group_by(Ticket.assignee_id)).all())
                member = min(mates, key=lambda m: (counts.get(m.id, 0), m.name))
        ticket.assignee_id = member.id if member else None
        ticket.team_id = member.team_id if member else (staff.team_id if owner_row and owner_row.owner_id == staff.id else None)
        add_event(session, ticket, None, "assigned", f"成员停用，工单重新分给{member.name if member else '待分配'}")
        session.flush()
