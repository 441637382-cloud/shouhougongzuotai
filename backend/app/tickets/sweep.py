"""工单定期巡检。每个工单的每项检查独立提交，失败后继续下一项。"""
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update

from app import db
from app.ai.auto_review import _is_customer
from app.models import Message, Ticket, TicketEvent, TicketLink
from app.tickets.service import OPEN, add_event, sla_noted, transition
from app.tickets.sla import describe, elapsed, utc
from app.tickets.worktime import DAY_SECONDS

log = logging.getLogger(__name__)


def _sla(session, ticket, now):
    if ticket.status not in OPEN:
        return
    info = describe(ticket, now)
    if info["state"] not in {"warning", "overdue"}:
        return
    kind = "sla_warning" if info["state"] == "warning" else "sla_overdue"
    if sla_noted(session, ticket, kind, info["kind"]):
        return
    if kind == "sla_overdue":
        if info["kind"] == "first_response":
            ticket.first_breached = True
        else:
            ticket.resolve_breached = True
    add_event(session, ticket, None, kind, "工单" + info["label"], {"kind": info["kind"]}, now)


def _stale(session, ticket, now):
    if ticket.status != "wait_rd":
        return
    latest = session.scalar(select(TicketEvent.at).where(TicketEvent.ticket_id == ticket.id)
                            .order_by(TicketEvent.at.desc()).limit(1)) or ticket.status_changed_at
    # EP 催办间隔永远按工作时间计算。
    if elapsed(latest, now, "P1") >= 3 * DAY_SECONDS:
        add_event(session, ticket, None, "ep_stale", "EP 单 3 个工作日没动静，记得去催", at=now)


def _close(session, ticket, now):
    if ticket.status == "solved" and ticket.solved_at and now - utc(ticket.solved_at) >= timedelta(hours=72):
        transition(session, ticket, "closed", None, close_reason="auto", at=now)
        add_event(session, ticket, None, "closed", "3 天没再提，自动关闭", at=now)


def _customer(session, ticket, now):
    if ticket.status != "wait_customer":
        return
    groups = [(ticket.channel, ticket.group_id)]
    groups.extend((link.channel, link.group_id) for link in session.scalars(
        select(TicketLink).where(TicketLink.ticket_id == ticket.id)))
    first = None
    for channel, group in groups:
        if not channel or not group:
            continue
        messages = session.scalars(select(Message).where(
            Message.channel == channel, Message.group_id == group, Message.sent_at > ticket.status_changed_at,
            Message.sent_at <= now
        ).order_by(Message.sent_at)).all()
        for message in messages:
            if _is_customer(message):
                if first is None or utc(message.sent_at) < utc(first.sent_at):
                    first = message
                break
    if first is not None:
        transition(session, ticket, "doing", None, at=first.sent_at)
        add_event(session, ticket, None, "customer_replied", "客户回复：" + first.content[:100], at=now)


def sweep(now: datetime | None = None):
    now = now or datetime.now(timezone.utc)
    with db.SessionLocal() as session:
        ids = list(session.scalars(select(Ticket.id).where(Ticket.status.in_(OPEN | {"solved"}))))
    for ticket_id in ids:
        for step in (_sla, _stale, _close, _customer):
            with db.SessionLocal() as session:
                try:
                    if session.bind.dialect.name == "sqlite":
                        session.execute(update(Ticket).where(Ticket.id == ticket_id).values(updated_at=Ticket.updated_at))
                    ticket = session.get(Ticket, ticket_id, with_for_update=True)
                    if ticket is not None:
                        step(session, ticket, now)
                    session.commit()
                except Exception:
                    session.rollback()
                    log.exception("工单巡检失败：工单 %s，步骤 %s", ticket_id, step.__name__)

    from app.tickets.ep_submit import sweep_ep
    try:
        sweep_ep(now)
    except Exception:
        log.exception("EP 提单核查或状态同步出错")
