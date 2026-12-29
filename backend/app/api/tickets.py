"""内部工单接口。"""
import uuid
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from sqlalchemy import case, func, literal_column, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, load_only, raiseload

from app import auth, popo, routing
from app.ai import reflow, worker
from app.db import get_session
from app.models import (Attachment, Channel, GroupName, GroupOwner, Message, Role, Staff, Suggestion,
                        SuggestionStatus, Team, Ticket, TicketCollaborator, TicketEvent, TicketLink, TicketRead)
from app.tickets import ep_advise, ep_match, ep_submit, service, sla, views
from app.ep import catalog, client as ep_client
from app.tickets.schemas import (AttachIn, BatchTransferIn, CollaboratorIn, CommentIn, EPIn, EPLinkIn, EPSubmitIn, NotifyRdIn, PrefillIn,
                                 SolveIn, StatusIn, TicketCreate, TicketPatch, TransferIn)
from app.tickets.worktime import BEIJING

router = APIRouter(prefix="/api/tickets")


def now():
    return datetime.now(timezone.utc)


def get_ticket(session, ticket_id, staff, *, edit=False, transfer=False, lock=False, review=False):
    if lock and session.bind.dialect.name == "sqlite":
        session.execute(update(Ticket).where(Ticket.id == ticket_id).values(updated_at=Ticket.updated_at))
    ticket = session.get(Ticket, ticket_id, with_for_update=lock)
    if ticket is None:
        raise HTTPException(404, "工单不存在")
    if not service.can_view(session, ticket, staff):
        raise HTTPException(403, "这张工单没有分给你")
    if edit and not service.can_edit(session, ticket, staff):
        raise HTTPException(403, "你不能修改这张工单")
    if transfer and not service.can_transfer(session, ticket, staff):
        raise HTTPException(403, "你不能转交这张工单")
    if lock and ticket.kind == "suggestion" and (
            ticket.ep_submit_state == "submitting"
            or (ticket.ep_submit_state == "unknown" and not (review or transfer))):
        raise HTTPException(409, "建议正在提交或结果尚未核实，请先核对 EP")
    return ticket


def active_staff(session, staff_id):
    if staff_id is None:
        return None
    member = session.get(Staff, staff_id)
    if member is None or not member.active:
        raise HTTPException(422, "成员不存在或已停用")
    return auth.not_developer(member)  # 开发看不到工单，不能派给他、拉他协作


def group_name(session, channel, group_id):
    if not channel or not group_id:
        return None
    custom = session.get(GroupName, (channel, group_id))
    if custom:
        return custom.name
    return session.scalar(select(Message.group_name).where(Message.channel == channel, Message.group_id == group_id,
                          Message.group_name.is_not(None)).order_by(Message.sent_at.desc()).limit(1))


def group_tickets(session, channel, group_id):
    linked = select(TicketLink.ticket_id).where(TicketLink.channel == channel, TicketLink.group_id == group_id)
    return list(session.scalars(select(Ticket).where(Ticket.status.in_(service.OPEN),
                 ((Ticket.channel == channel) & (Ticket.group_id == group_id)) | Ticket.id.in_(linked))))


def chosen_assignee(session, staff, source, channel, group_id, explicit=False, assignee_id=None):
    conv = routing.current(session, channel, group_id) if channel and group_id else None
    if explicit:
        return active_staff(session, assignee_id), conv, "手工指定"
    if source in {"conversation", "suggestion", "end"}:
        # 一起处理时优先给建单人，建单人没在处理就给最先接手的人。
        rows = routing.handler_rows(conv)
        if rows:
            person = staff.id if staff.id in routing.handlers(conv) else rows[0].staff_id
            return active_staff(session, person), conv, "当前会话处理人"
        if staff.role != Role.ADMIN:
            return staff, conv, "建单人"
        # 管理员不接单（和会话分流一致）：按群负责人规则分，没人就待分配
        member = service.pick_assignee(session, channel, group_id) if channel and group_id else None
        return member, conv, "群负责人分派规则" if member else "待分配"
    if channel and group_id:
        return service.pick_assignee(session, channel, group_id), conv, "群负责人分派规则"
    return None, None, "待分配"


def result(session, ticket, staff):
    return views.detail(session, ticket, staff)


def _link_suggestion(session, suggestion_id, ticket, staff):
    if suggestion_id is None:
        return
    sug = session.get(Suggestion, suggestion_id, with_for_update=True)
    if sug is None:
        raise HTTPException(422, "来源建议不存在")
    sug.ticket_id = ticket.id
    reflow.mark_missed(sug, "ticket", staff.name)
    # 转工单后即使此前已经记过其他原因，也必须避免回执触发候选知识。
    sug.missed, sug.missed_by, sug.missed_at = "ticket", staff.name, now()


def _allocate_number(session, stamp):
    prefix = "GD-" + stamp.astimezone(BEIJING).strftime("%y%m%d") + "-"
    last = session.scalar(select(Ticket.number).where(Ticket.number.like(prefix + "%"))
                          .order_by(Ticket.number.desc()).limit(1))
    seq = int(last[-3:]) + 1 if last else 1
    if seq > 999:
        raise HTTPException(409, "当天工单编号已用完")
    return f"{prefix}{seq:03d}"


@router.get("/options")
def options(_: Staff = Depends(auth.current_staff), session: Session = Depends(get_session)):
    # 最近通知过的研发，提 EP 时可以直接选
    recent = session.execute(select(Ticket.rd_contact).where(Ticket.rd_contact.is_not(None))
                             .group_by(Ticket.rd_contact).order_by(func.max(Ticket.updated_at).desc()).limit(50)).scalars()
    return views.options() | {"popo_ready": popo.ready(), "rd_contacts": list(recent)}


@router.get("/by-group")
def by_group(channel: Channel, group_id: str, staff: Staff = Depends(auth.current_staff),
             session: Session = Depends(get_session)):
    return [views.brief(session, t, staff) for t in group_tickets(session, channel, group_id)
            if service.can_view(session, t, staff)]


_SLA_FIELDS = (Ticket.id, Ticket.status, Ticket.priority, Ticket.accepted_at,
               Ticket.first_response_due, Ticket.resolve_due)


def visible_rows(staff, *fields):
    # 只关联本人那条协作记录，一张工单始终只占一行。
    query = (select(*fields).select_from(Ticket)
             .outerjoin(Team, Team.id == Ticket.team_id)
             .outerjoin(TicketCollaborator, (TicketCollaborator.ticket_id == Ticket.id) &
                        (TicketCollaborator.staff_id == staff.id)))
    if staff.role != Role.ADMIN:
        # 与 service.can_view 一致；没有分组的人不能因此看见所有无组工单。
        same_team = Ticket.team_id.is_not(None) & (Ticket.team_id == staff.team_id)
        query = query.where(Ticket.assignee_id.is_(None) | is_mine(staff) | same_team | (Team.lead_id == staff.id))
    return query


def is_mine(staff):
    return (Ticket.assignee_id == staff.id) | TicketCollaborator.ticket_id.is_not(None)


def is_team(staff):
    # 「本组」只是自己所在的组和自己当组长的组，管理员也一样；看所有组用「全部」，那里能按组筛。
    # 12-17：管理员王松管中台组，原来管理员的本组等于所有组，BI 的单混在里面。
    return Team.id.is_not(None) & ((Team.id == staff.team_id) | (Team.lead_id == staff.id))


def has_team(session, staff):
    """在某个组里，或者当着某个组的组长。都不是的人没有「本组」页签。"""
    return bool(staff.team_id or session.scalar(select(Team.id).where(Team.lead_id == staff.id).limit(1)))


def supervised(staff, scoped):
    """红数字里「我管的组里超时的」：自己当组长的组；管理员再加上自己所在的组。

    在某个组里或带着某个组（scoped）的管理员只算自己的组，不替别的组兜底
    （12-17：王松管中台，红数字里全是没设组长的 BI 组的超时单）。
    不在任何组也不带组的管理员照旧兜底：没设组长的组、所有没人接的单都算他的。
    """
    clause = Team.lead_id == staff.id
    if staff.role == Role.ADMIN:
        if not scoped:
            clause |= (Team.id.is_not(None) & Team.lead_id.is_(None)) | Ticket.assignee_id.is_(None)
        elif staff.team_id:
            clause |= Ticket.team_id == staff.team_id
    return clause


def counts_for(session, staff):
    query = visible_rows(staff, func.count(case((is_mine(staff), 1))),
                         func.count(case((is_team(staff), 1))),
                         func.count(case((Ticket.assignee_id.is_(None), 1))), func.count())
    mine, team, unassigned, total = session.execute(query.where(Ticket.status.in_(service.OPEN))).one()
    return {"mine": mine, "team": team if has_team(session, staff) else None, "unassigned": unassigned,
            "all": total if staff.role == Role.ADMIN else None}


@router.get("/summary")
def summary(staff: Staff = Depends(auth.current_staff), session: Session = Depends(get_session)):
    mine = is_mine(staff)
    watched = supervised(staff, staff.role == Role.ADMIN and has_team(session, staff))
    opened = visible_rows(staff, *_SLA_FIELDS, Ticket.assignee_id, mine.label("mine"), watched.label("supervised"),
                          is_team(staff).label("in_team")).where(Ticket.status.in_(service.OPEN))
    # 协作人也会收到 @ 提醒。
    events = views.newer_events(session, staff, opened.with_only_columns(Ticket.id).where(mine),
                                kinds=("customer_replied", "ep_stale", "ep_status_changed", "comment"))
    stamp = now()
    attention = mine_open = team_overdue = unassigned = 0
    overdue_view = None
    for t in session.execute(opened.where(mine | watched | Ticket.assignee_id.is_(None))):
        unassigned += t.assignee_id is None
        if not (t.mine or t.supervised):
            continue
        info = sla.describe(t, stamp)
        if t.mine:
            mine_open += 1
            attention += bool(views.attention_for(t, staff, info, events.get(t.id, ())))
        if t.supervised and info["state"] == "overdue":
            team_overdue += 1
            # 点进工单页时停在能看到这些超时单的页签：自己的组在「本组」，兜底的（没组长的组、没人接的）在「全部」。
            overdue_view = "team" if t.in_team or overdue_view == "team" else "all"
    return {"attention": attention, "mine_open": mine_open, "team_overdue": team_overdue, "unassigned": unassigned,
            "overdue_view": overdue_view}


@router.get("/end-check")
def end_check(channel: Channel, group_id: str, staff: Staff = Depends(auth.current_staff),
              session: Session = Depends(get_session)):
    all_tickets = group_tickets(session, channel, group_id)
    tickets = [t for t in all_tickets if service.can_view(session, t, staff)]
    conv = routing.current(session, channel, group_id)
    if all_tickets or conv is None:
        return {"ask": False, "reason": "", "open_tickets": [views.brief(session, t, staff) for t in tickets]}
    suggestions = session.scalars(select(Suggestion).join(Message, Suggestion.message_id == Message.id).where(
        Message.channel == channel, Message.group_id == group_id, Message.sent_at >= conv.opened_at)).all()
    pending = [s for s in suggestions if s.status in (SuggestionStatus.READY, SuggestionStatus.FAILED, SuggestionStatus.GENERATING)
               and s.needs_reply is not False]
    ask = bool(pending or any(s.ticket_hint or s.missed for s in suggestions))
    reason = f"还有 {len(pending)} 条客户消息没回复" if pending else ("本次会话有待跟进的问题" if ask else "")
    return {"ask": ask, "reason": reason, "open_tickets": []}


@router.get("")
def list_tickets(view: Literal["mine", "team", "unassigned", "all"] = "mine",
                 state: Literal["open", "done", "all"] = "open", q: str = "", product: str = "",
                 priority: str = "", team: str = "", limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0),
                 staff: Staff = Depends(auth.current_staff), session: Session = Depends(get_session)):
    counts = counts_for(session, staff)
    query = visible_rows(staff, *_SLA_FIELDS, Ticket.created_at, Ticket.solved_at, Ticket.closed_at, Ticket.updated_at)
    if view == "mine":
        query = query.where(is_mine(staff))
    elif view == "team":
        query = query.where(is_team(staff))
    elif view == "unassigned":
        query = query.where(Ticket.assignee_id.is_(None))
    # 按组筛：组 id，或 none 表示没分组的
    if team == "none":
        query = query.where(Ticket.team_id.is_(None))
    elif team:
        try:
            query = query.where(Ticket.team_id == uuid.UUID(team))
        except ValueError:
            raise HTTPException(422, "分组不存在") from None
    if state != "all":
        opened = Ticket.status.in_(service.OPEN)
        query = query.where(opened if state == "open" else ~opened)
    if product:
        query = query.add_columns(Ticket.product).where(Ticket.product == product)
    if priority:
        query = query.where(Ticket.priority == priority)
    if q:
        query = query.add_columns(Ticket.number, Ticket.title, Ticket.customer, Ticket.group_name, Ticket.ep_number)
    # 排序键相同时沿用原来的全表读取顺序，避免状态索引打乱分页。
    if session.bind.dialect.name == "sqlite":
        query = query.order_by(literal_column("tickets.rowid"))
    elif session.bind.dialect.name == "mysql":
        query = query.order_by(Ticket.id)

    # 保留原来的大小写和字面子串匹配，避免数据库排序规则或 LIKE 通配符改变结果。
    needle = q.casefold()
    stamp = now()

    def key(t):
        if t.status not in service.OPEN:
            date = t.solved_at or t.closed_at or t.updated_at
            return (3, -sla.utc(date).timestamp(), 0)
        info = sla.describe(t, stamp)
        rank = 0 if info["state"] == "overdue" else 2 if info["state"] == "paused" else 1
        return (rank, info["remaining_seconds"] or 0, -sla.utc(t.created_at).timestamp())

    rows = [t for t in session.execute(query)
            if (not product or t.product == product) and (not priority or t.priority == priority)
            and (not q or any(needle in (x or "").casefold() for x in
                              (t.number, t.title, t.customer, t.group_name, t.ep_number)))]
    rows.sort(key=key)
    ids = [t.id for t in rows[offset:offset + limit]]
    if not ids:
        return {"items": [], "total": len(rows), "counts": counts}

    # 只补当页的工单、负责人和事件，按上面的时限顺序返回。
    page = (visible_rows(staff, Ticket, Staff, Team, TicketCollaborator.staff_id)
            .outerjoin(Staff, Staff.id == Ticket.assignee_id).where(Ticket.id.in_(ids))
            .options(load_only(*_SLA_FIELDS, Ticket.number, Ticket.title, Ticket.kind, Ticket.product, Ticket.module,
                               Ticket.customer, Ticket.group_name, Ticket.ep_number, Ticket.assignee_id,
                               Ticket.created_at, Ticket.updated_at, Ticket.solved_at, Ticket.closed_at, raiseload=True),
                     load_only(Staff.name), load_only(Team.name), raiseload("*")))
    events = views.newer_events(session, staff, ids)
    items = {}
    for ticket, assignee, team, collaborator_id in session.execute(page):
        related = (events.get(ticket.id, ()), collaborator_id is not None, assignee, team)
        items[ticket.id] = views.brief(session, ticket, staff, now=stamp, prefetched=related)
    return {"items": [items[i] for i in ids if i in items], "total": len(rows), "counts": counts}


@router.post("")
def create_ticket(body: TicketCreate, staff: Staff = Depends(auth.current_staff),
                  session: Session = Depends(get_session)):
    if body.source_suggestion_id:
        source_suggestion = session.get(Suggestion, body.source_suggestion_id)
        source_message = session.get(Message, source_suggestion.message_id) if source_suggestion else None
        if source_message is None:
            raise HTTPException(422, "来源建议不存在")
        if body.channel is None and body.group_id is None:
            body.channel, body.group_id = source_message.channel, source_message.group_id
        if source_message.channel != body.channel or source_message.group_id != body.group_id:
            raise HTTPException(422, "来源建议与所选群不一致")
    if bool(body.channel) != bool(body.group_id):
        raise HTTPException(422, "渠道和群必须一起填写")
    if body.source_message_ids:
        messages = list(session.scalars(select(Message).where(Message.id.in_(body.source_message_ids))))
        if len(messages) != len(set(body.source_message_ids)) or any(
                m.channel != body.channel or m.group_id != body.group_id for m in messages):
            raise HTTPException(422, "来源消息不存在或不属于所选群")
    if body.attachment_ids:
        attachments = list(session.scalars(select(Attachment.id).where(Attachment.id.in_(body.attachment_ids))))
        if len(attachments) != len(set(body.attachment_ids)):
            raise HTTPException(422, "部分附件不存在")
    views.validate_classification(body.product, body.module, body.category)
    stamp = now()
    name = group_name(session, body.channel, body.group_id)
    if body.link_to:
        ticket = get_ticket(session, body.link_to, staff, edit=True, lock=True)
        if ticket.status not in service.OPEN:
            raise HTTPException(409, "只能挂到未结工单")
        session.add(TicketLink(ticket_id=ticket.id, channel=body.channel, group_id=body.group_id,
                               group_name=name, source_message_ids=[str(v) for v in body.source_message_ids],
                               suggestion_id=body.source_suggestion_id, linked_by=staff.name, linked_at=stamp))
        hidden = [str(v) for v in dict.fromkeys(body.hidden_attachment_ids)]
        if hidden:
            ticket.hidden_attachment_ids = list(dict.fromkeys([str(v) for v in views.ids(ticket.hidden_attachment_ids)] + hidden))
        service.add_event(session, ticket, staff, "linked", f"{staff.name}将会话挂到此工单",
                          {"attachment_ids": [str(v) for v in body.attachment_ids if str(v) not in hidden]}, at=stamp)
        _link_suggestion(session, body.source_suggestion_id, ticket, staff)
        session.commit()
        return result(session, ticket, staff)
    assignee, conv, _ = chosen_assignee(session, staff, body.source, body.channel, body.group_id,
                                         "assignee_id" in body.model_fields_set, body.assignee_id)
    owner_row = session.get(GroupOwner, (body.channel, body.group_id)) if body.channel and body.group_id else None
    owner = owner_row.owner if owner_row else None
    team_id = assignee.team_id if assignee else (owner.team_id if owner else None)
    fields = body.model_dump(exclude={"assignee_id", "link_to", "source_message_ids", "attachment_ids", "hidden_attachment_ids"})
    hidden = [str(v) for v in dict.fromkeys(body.hidden_attachment_ids)]
    if body.channel == Channel.POPO and not fields.get("customer"):
        fields["customer"] = "网易内部"
    if session.bind.dialect.name == "sqlite":
        # SQLite 没有行锁，先获得写锁再取流水号；正式 PostgreSQL 使用唯一约束重试。
        session.execute(update(Staff).where(Staff.id == staff.id).values(id=Staff.id))
    for attempt in range(10):
        try:
            with session.begin_nested():
                ticket = Ticket(**fields, id=uuid.uuid4(), number=_allocate_number(session, stamp), group_name=name,
                                source_message_ids=[str(v) for v in body.source_message_ids],
                                attachment_ids=[str(v) for v in body.attachment_ids if str(v) not in hidden],
                                hidden_attachment_ids=hidden or None, assignee_id=assignee.id if assignee else None,
                                team_id=team_id, creator_id=staff.id, created_by=staff.name,
                                conversation_id=conv.id if conv else None, status="doing" if assignee and assignee.id == staff.id else "new",
                                accepted_at=stamp if assignee and assignee.id == staff.id else None,
                                status_changed_at=stamp, created_at=stamp, updated_at=stamp, paused_seconds=0)
                sla.recalculate(ticket)
                session.add(ticket)
                session.flush()
            break
        except IntegrityError:
            if attempt == 9:
                raise HTTPException(409, "工单编号冲突，请重试")
    kept = len([v for v in body.attachment_ids if str(v) not in hidden])
    service.add_event(session, ticket, staff, "created", f"{staff.name}建单，带 {len(body.source_message_ids)} 条消息和 {kept} 个附件", at=stamp)
    _link_suggestion(session, body.source_suggestion_id, ticket, staff)
    session.commit()
    return result(session, ticket, staff)


@router.post("/prefill")
def prefill(body: PrefillIn, staff: Staff = Depends(auth.current_staff), session: Session = Depends(get_session)):
    from app.tickets.prefill import build
    return build(session, staff, body)


def _transfer(session, ticket, member, staff, reason):
    old = session.get(Staff, ticket.assignee_id) if ticket.assignee_id else None
    ticket.assignee_id, ticket.team_id = member.id, member.team_id
    service.add_event(session, ticket, staff, "transferred",
                      f"{staff.name}将工单从{old.name if old else '待分配'}转给{member.name}" + (f"（{reason}）" if reason else ""),
                      {"to_staff_id": str(member.id), "reason": reason})


@router.post("/batch-transfer")
def batch_transfer(body: BatchTransferIn, staff: Staff = Depends(auth.require_admin), session: Session = Depends(get_session)):
    member = active_staff(session, body.to_staff_id)
    tickets = [get_ticket(session, tid, staff, transfer=True, lock=True) for tid in dict.fromkeys(body.ticket_ids)]
    for ticket in tickets:
        if ticket.status not in service.OPEN:
            raise HTTPException(409, "只能转交未结工单")
        _transfer(session, ticket, member, staff, body.reason.strip())
    session.commit()
    return {"items": [views.brief(session, ticket, staff) for ticket in tickets]}


@router.get("/{ticket_id}")
def detail(ticket_id: uuid.UUID, staff: Staff = Depends(auth.current_staff), session: Session = Depends(get_session)):
    ticket = get_ticket(session, ticket_id, staff)
    read = session.get(TicketRead, (ticket.id, staff.id))
    if read:
        read.seen_at = now()
    else:
        session.add(TicketRead(ticket_id=ticket.id, staff_id=staff.id, seen_at=now()))
    try:
        session.commit()
    except IntegrityError:
        # 同一人同时打开两次，保留更新后的阅读时间。
        session.rollback()
        read = session.get(TicketRead, (ticket.id, staff.id))
        if read:
            read.seen_at = now()
            session.commit()
    return result(session, ticket, staff)


@router.patch("/{ticket_id}")
def patch_ticket(ticket_id: uuid.UUID, body: TicketPatch, staff: Staff = Depends(auth.current_staff),
                 session: Session = Depends(get_session)):
    ticket = get_ticket(session, ticket_id, staff, edit=True, lock=True)
    changes = body.model_dump(exclude_unset=True)
    crosses_type = (changes.get("kind", ticket.kind) == "suggestion") != (ticket.kind == "suggestion")
    if crosses_type and (ticket.ep_number or ticket.ep_submit_state in ("submitting", "unknown")):
        raise HTTPException(409, "已关联或正在提交的工单不能变更类型")
    if any(v is None for v in changes.values()):
        raise HTTPException(422, "工单字段不能为空")
    views.validate_classification(changes.get("product", ticket.product), changes.get("module", ticket.module),
                                  changes.get("category", ticket.category))
    labels = {"title": "标题", "kind": "类型", "priority": "优先级", "product": "产品", "module": "业务模块",
              "category": "问题类别", "customer": "客户", "customer_version": "客户实际版本",
              "environment": "环境", "body": "正文"}
    priority_changed = False
    for key, value in changes.items():
        previous = getattr(ticket, key)
        if previous == value:
            continue
        setattr(ticket, key, value)
        priority_changed |= key == "priority"
        text = f"{staff.name}改了正文" if key == "body" else f"{staff.name}修改{labels[key]}：{previous or '空'} → {value or '空'}"
        data = {"field": key} if key == "body" else {"field": key, "old": previous, "new": value}
        service.add_event(session, ticket, staff, "field_changed", text, data)
    if priority_changed:
        session.flush()
        sla.recalculate_priority(session, ticket)
    session.commit()
    return result(session, ticket, staff)


@router.post("/{ticket_id}/accept")
def accept(ticket_id: uuid.UUID, staff: Staff = Depends(auth.current_staff), session: Session = Depends(get_session)):
    ticket = get_ticket(session, ticket_id, staff, lock=True)
    if ticket.status != "new":
        raise HTTPException(409, "这张工单已经受理")
    if ticket.assignee_id is not None and ticket.assignee_id != staff.id:
        raise HTTPException(403, "只有负责人能接单")
    stamp = now()
    if ticket.assignee_id is None:
        ticket.assignee_id, ticket.team_id = staff.id, staff.team_id
        service.add_event(session, ticket, staff, "assigned", f"{staff.name}认领了工单", at=stamp)
    service.record_breach(session, ticket, stamp)
    ticket.accepted_at = stamp
    service.transition(session, ticket, "doing", staff, at=stamp)
    service.add_event(session, ticket, staff, "accepted", f"{staff.name}已接单", at=stamp)
    session.commit()
    return result(session, ticket, staff)


@router.post("/{ticket_id}/status")
def status_change(ticket_id: uuid.UUID, body: StatusIn, staff: Staff = Depends(auth.current_staff),
                  session: Session = Depends(get_session)):
    ticket = get_ticket(session, ticket_id, staff, edit=True, lock=True)
    if body.to == "doing" and ticket.status == "new":
        raise HTTPException(409, "请使用接单操作")
    if body.merged_into:
        if body.to != "closed" or body.close_reason != "duplicate":
            raise HTTPException(422, "只有重复工单可以指定合并目标")
        try:
            target_id = uuid.UUID(body.merged_into)
        except ValueError:
            target_id = session.scalar(select(Ticket.id).where(Ticket.number == body.merged_into))
        target = get_ticket(session, target_id, staff) if target_id else None
        if target is None or target.id == ticket.id:
            raise HTTPException(422, "合并目标不存在或与当前工单相同")
        ticket.merged_into_id = target.id
    old = ticket.status
    reopen = body.to == "doing" and old in {"solved", "closed"}
    # 从没接过单（建错、重复关掉的）：重开后回到待受理，接单时才开始算给客户答复的时间
    target = "new" if reopen and ticket.accepted_at is None else body.to
    service.transition(session, ticket, target, staff, note=body.note, close_reason=body.close_reason)
    if body.to == "closed":
        service.add_event(session, ticket, staff, "closed", f"{staff.name}关闭了工单")
    elif reopen:
        service.add_event(session, ticket, staff, "reopened",
                          f"{staff.name}重新打开了工单" + ("，等负责人接单" if target == "new" else ""))
    session.commit()
    return result(session, ticket, staff)


@router.post("/{ticket_id}/transfer")
def transfer(ticket_id: uuid.UUID, body: TransferIn, staff: Staff = Depends(auth.current_staff),
             session: Session = Depends(get_session)):
    ticket = get_ticket(session, ticket_id, staff, transfer=True, lock=True)
    if ticket.status not in service.OPEN:
        raise HTTPException(409, "只能转交未结工单")
    if not body.reason.strip():
        raise HTTPException(422, "请填写转交原因")
    _transfer(session, ticket, active_staff(session, body.to_staff_id), staff, body.reason.strip())
    session.commit()
    return result(session, ticket, staff)


def _add_collaborator(session, ticket, member, staff):
    if session.get(TicketCollaborator, (ticket.id, member.id)) is None:
        session.add(TicketCollaborator(ticket_id=ticket.id, staff_id=member.id, added_by=staff.name))
        session.flush()
        service.add_event(session, ticket, staff, "collaborator_added", f"{staff.name}添加{member.name}为协作人",
                          {"staff_id": str(member.id)})


@router.post("/{ticket_id}/collaborators")
def add_collaborator(ticket_id: uuid.UUID, body: CollaboratorIn, staff: Staff = Depends(auth.current_staff),
                     session: Session = Depends(get_session)):
    ticket = get_ticket(session, ticket_id, staff, edit=True, lock=True)
    _add_collaborator(session, ticket, active_staff(session, body.staff_id), staff)
    session.commit()
    return result(session, ticket, staff)


@router.delete("/{ticket_id}/collaborators/{staff_id}")
def remove_collaborator(ticket_id: uuid.UUID, staff_id: uuid.UUID, staff: Staff = Depends(auth.current_staff),
                        session: Session = Depends(get_session)):
    ticket = get_ticket(session, ticket_id, staff, edit=True, lock=True)
    collaborator = session.get(TicketCollaborator, (ticket.id, staff_id))
    if collaborator:
        member = session.get(Staff, staff_id)
        session.delete(collaborator)
        service.add_event(session, ticket, staff, "collaborator_removed", f"{staff.name}移除了协作人{member.name if member else ''}",
                          {"staff_id": str(staff_id)})
    session.commit()
    # 移除自己后不再返回可能已失去查看权限的详情。
    return {"ok": True}


@router.post("/{ticket_id}/comments")
def comment(ticket_id: uuid.UUID, body: CommentIn, staff: Staff = Depends(auth.current_staff),
            session: Session = Depends(get_session)):
    ticket = get_ticket(session, ticket_id, staff, lock=True, review=True)
    if not body.text.strip():
        raise HTTPException(422, "跟进内容不能为空")
    members = [active_staff(session, mid) for mid in dict.fromkeys(body.mention_ids)]
    for member in members:
        _add_collaborator(session, ticket, member, staff)
    service.add_event(session, ticket, staff, "comment", body.text.strip(), {"mention_ids": [str(m.id) for m in members]})
    session.commit()
    return result(session, ticket, staff)


@router.post("/{ticket_id}/ep")
def ep(ticket_id: uuid.UUID, body: EPIn, staff: Staff = Depends(auth.current_staff), session: Session = Depends(get_session)):
    import re
    ticket = get_ticket(session, ticket_id, staff, edit=True, lock=True)
    if ticket.ep_submit_state == "submitting" or (ticket.ep_submit_state == "unverified" and not ticket.ep_number):
        raise HTTPException(409, "EP 提交或核查正在进行")
    value = body.ep_number.strip()
    if ticket.kind == "suggestion":
        if ticket.ep_number or ticket.status != "doing":
            raise HTTPException(409, "仅可为已受理且尚未关联的建议回填")
        if not re.fullmatch(r"Advise-[1-9][0-9]{0,14}", value) or body.rd_contact:
            raise HTTPException(422, "仅可回填历史建议，当前需求和建议请从查重候选中核对关联")
    if value.isdigit():
        value = ("Advise-" if ticket.kind == "suggestion" else "Ticket-") + value
    if not re.fullmatch(r"(?:Ticket|Advise)-[0-9]+", value):
        raise HTTPException(422, "EP 单号格式应为 Ticket-数字或 Advise-数字")
    contact = _rd_contact(body.rd_contact) if body.rd_contact and body.rd_contact.strip() else None
    # 工单号记下数字，手工提的单子也能被定时同步 EP 状态；建议（Advise-）不同步
    ep_id = int(value[7:]) if value.startswith("Ticket-") else None
    if ticket.ep_submit_state == "unknown":
        ticket.ep_submit_state = "unverified"
        ticket.ep_id, ticket.ep_state_code = ep_id, None
    elif ticket.ep_number != value:
        # 人工改了单号：换成新单号同步，旧单的提交记录作废
        ticket.ep_id, ticket.ep_state_code = ep_id, None
        ticket.ep_submit_state, ticket.ep_submit_context = None, None
    ep_submit.file_ticket(session, ticket, staff, value, body.ep_status, contact)
    session.commit()
    notice = _notify_rd(session, ticket, staff) if contact else None
    return result(session, ticket, staff) | ({"notify": notice} if notice else {})


def _rd_contact(value: str) -> str:
    if not popo.ready():
        raise HTTPException(422, "还没配置泡泡机器人，发不了通知")
    try:
        return popo.normalize(value)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


def _notify_rd(session, ticket, staff) -> dict:
    """泡泡机器人给研发接口人发工单卡片。工单已先保存，发不出去只记一条处理记录，不影响工单。"""
    to = ticket.rd_contact
    card = views.rd_card(ticket, staff)
    try:
        popo.send(to, **card)
    except popo.PopoError as exc:
        service.add_event(session, ticket, staff, "rd_notify_failed", f"泡泡通知研发 {to} 没发出去：{exc}", {"to": to})
        session.commit()
        return {"ok": False, "to": to, "error": str(exc)}
    service.add_event(session, ticket, staff, "rd_notified", f"泡泡机器人已给研发 {to} 发了工单卡片", {"to": to})
    session.commit()
    return {"ok": True, "to": to}


@router.post("/{ticket_id}/notify-rd")
def notify_rd(ticket_id: uuid.UUID, body: NotifyRdIn, staff: Staff = Depends(auth.current_staff),
              session: Session = Depends(get_session)):
    ticket = get_ticket(session, ticket_id, staff, edit=True, lock=True)
    ticket.rd_contact = _rd_contact(body.rd_contact)
    session.commit()
    notice = _notify_rd(session, ticket, staff)
    return result(session, ticket, staff) | {"notify": notice}


@router.post("/{ticket_id}/attachments")
def add_attachments(ticket_id: uuid.UUID, body: AttachIn, staff: Staff = Depends(auth.current_staff),
                    session: Session = Depends(get_session)):
    """建好工单后补截图或文件。"""
    ticket = get_ticket(session, ticket_id, staff, edit=True, lock=True)
    wanted = list(dict.fromkeys(body.attachment_ids))
    found = set(session.scalars(select(Attachment.id).where(Attachment.id.in_(wanted))))
    if len(found) != len(wanted):
        raise HTTPException(422, "部分附件不存在")
    have = [str(v) for v in views.ids(ticket.attachment_ids)]
    added = [str(v) for v in wanted if str(v) not in have]
    if added:
        ticket.attachment_ids = have + added
        # 去掉过又补回来的：重新列出来
        if ticket.hidden_attachment_ids:
            ticket.hidden_attachment_ids = [v for v in ticket.hidden_attachment_ids if str(v) not in added] or None
        ticket.updated_at = now()
        service.add_event(session, ticket, staff, "attachments_added", f"{staff.name}补充了 {len(added)} 个截图或文件",
                          {"attachment_ids": added})
    session.commit()
    return result(session, ticket, staff)


@router.delete("/{ticket_id}/attachments/{attachment_id}")
def remove_attachment(ticket_id: uuid.UUID, attachment_id: uuid.UUID, staff: Staff = Depends(auth.current_staff),
                      session: Session = Depends(get_session)):
    """去掉一个不要的截图或文件（自己补的、聊天里自动带进来的都行）：不再列进截图和文件、不随 EP 上传。
    聊天里的图在聊天记录里照样看得到；文件本身不删。"""
    ticket = get_ticket(session, ticket_id, staff, edit=True, lock=True)
    key = str(attachment_id)
    shown = {str(a["id"]) for a in views.detail(session, ticket, staff)["attachments"]}
    if key not in shown:
        raise HTTPException(404, "这张工单里没有这个截图或文件，请刷新")
    ticket.attachment_ids = [v for v in (ticket.attachment_ids or []) if str(v) != key]
    ticket.hidden_attachment_ids = list(dict.fromkeys([str(v) for v in views.ids(ticket.hidden_attachment_ids)] + [key]))
    ticket.updated_at = now()
    attachment = session.get(Attachment, attachment_id)
    name = f"「{attachment.filename}」" if attachment is not None else "1 个截图或文件"
    service.add_event(session, ticket, staff, "attachments_removed", f"{staff.name}去掉了{name}", {"attachment_ids": [key]})
    session.commit()
    return result(session, ticket, staff)


@router.get("/{ticket_id}/ep-matches")
def ep_matches(ticket_id: uuid.UUID, staff: Staff = Depends(auth.current_staff), session: Session = Depends(get_session)):
    ticket = get_ticket(session, ticket_id, staff)
    return ep_match.search(session, ticket, staff) | {"revision": ticket.updated_at.isoformat()}


@router.post("/{ticket_id}/ep-link")
def ep_link(ticket_id: uuid.UUID, body: EPLinkIn, staff: Staff = Depends(auth.current_staff),
            session: Session = Depends(get_session)):
    ticket = get_ticket(session, ticket_id, staff, edit=True)
    if ticket.updated_at.isoformat() != body.revision:
        raise HTTPException(409, "建议已更新，请刷新并重新核对后再关联")
    ep_match.link(session, ticket, staff, body.kind, body.id, body.name)
    session.commit()
    return result(session, ticket, staff)


@router.get("/{ticket_id}/ep-form")
def ep_form(ticket_id: uuid.UUID, refresh: bool = False, sub_product_id: int | None = None,
            staff: Staff = Depends(auth.current_staff), session: Session = Depends(get_session)):
    return ep_submit.form(session, get_ticket(session, ticket_id, staff, edit=True), staff, refresh, sub_product_id)


@router.get("/{ticket_id}/ep-customers")
def ep_customers(ticket_id: uuid.UUID, q: str = "", sub_product_id: int | None = None,
                 staff: Staff = Depends(auth.current_staff), session: Session = Depends(get_session)):
    ticket = get_ticket(session, ticket_id, staff, edit=True)
    reason = ep_submit.available(session, ticket, staff)
    if reason:
        raise HTTPException(422, reason)
    if ticket.kind == "suggestion":
        return ep_advise.customers(ticket, staff, q)
    try:
        return catalog.customers(ep_submit.sub_product(ticket, sub_product_id), q, ep_submit.company_email(staff))
    except (catalog.EpApiError, ep_client.EpError) as exc:
        raise HTTPException(422, ep_client.safe(str(exc))) from None


@router.post("/{ticket_id}/ep-submit")
def ep_submit_ticket(ticket_id: uuid.UUID, body: EPSubmitIn, staff: Staff = Depends(auth.current_staff), session: Session = Depends(get_session)):
    ticket = get_ticket(session, ticket_id, staff, edit=True)
    outcome = ep_submit.submit(session, ticket, staff, body)
    if 'duplicates' in outcome:
        raise HTTPException(409, detail=outcome)
    if outcome['state'] == 'unknown':
        return JSONResponse(status_code=202, content=outcome)
    notice = outcome.pop('notify')
    return result(session, ticket, staff) | {'submit': outcome, 'notify': notice}


@router.post("/{ticket_id}/ep-reconcile")
def ep_reconcile(ticket_id: uuid.UUID, staff: Staff = Depends(auth.current_staff), session: Session = Depends(get_session)):
    ticket = get_ticket(session, ticket_id, staff, edit=True)
    if ticket.kind == "suggestion":
        if ticket.ep_submit_state != "unknown":
            raise HTTPException(409, "建议不在待核查状态")
        checked = ep_match.search(session, ticket, staff)
        if not checked["complete"]:
            raise HTTPException(409, checked["reason"])
        return result(session, ticket, staff) | {"submit": {"state": "unknown", "ep_number": None,
                                                            "candidates": checked["candidates"]}}
    try:
        state, candidates = ep_submit.reconcile(session, ticket)
    except (catalog.EpApiError, ep_client.EpError) as exc:
        raise HTTPException(422, ep_client.safe(str(exc))) from None
    except ValueError:
        raise HTTPException(422, 'EP 查重结果不完整') from None
    return result(session, ticket, staff) | {'submit': {'state': state, 'ep_number': ticket.ep_number,
                                                         'candidates': candidates}}


@router.get("/{ticket_id}/ep-draft")
def ep_draft(ticket_id: uuid.UUID, staff: Staff = Depends(auth.current_staff), session: Session = Depends(get_session)):
    return views.ep_draft(get_ticket(session, ticket_id, staff))


@router.post("/{ticket_id}/solution-draft")
def solution_draft(ticket_id: uuid.UUID, staff: Staff = Depends(auth.current_staff), session: Session = Depends(get_session)):
    from app.tickets.knowledge import draft_solution
    return {"solution": draft_solution(session, get_ticket(session, ticket_id, staff, edit=True))}


@router.post("/{ticket_id}/reply-draft")
def reply_draft(ticket_id: uuid.UUID, staff: Staff = Depends(auth.current_staff), session: Session = Depends(get_session)):
    from app.tickets.knowledge import draft_reply
    return {"reply": draft_reply(session, get_ticket(session, ticket_id, staff, edit=True))}


@router.post("/{ticket_id}/solve")
def solve(ticket_id: uuid.UUID, body: SolveIn, staff: Staff = Depends(auth.current_staff), session: Session = Depends(get_session)):
    from app.tickets.knowledge import generate_candidate
    ticket = get_ticket(session, ticket_id, staff, edit=True, lock=True)
    if not body.solution.strip():
        raise HTTPException(422, "请填写结案方案")
    stamp = now()
    ticket.solution, ticket.replied_customer = body.solution.strip(), body.replied_customer
    service.transition(session, ticket, "solved", staff, at=stamp)
    service.add_event(session, ticket, staff, "solved", f"{staff.name}结案" + ("，已回复客户" if body.replied_customer else "，尚未回复客户"), at=stamp)
    session.commit()
    worker.submit(generate_candidate, ticket.id, stamp)
    session.expire_all()
    ticket = session.get(Ticket, ticket.id)
    return result(session, ticket, staff)
