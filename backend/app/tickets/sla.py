"""工单计时与暂停规则。

时限（用户 12-17 定：P0 30 分钟响应、当天解决；P1 当天响应、一周解决；P2 当月解决）。
P0 全天按自然时间算；P1、P2 按工作时间算（工作日 9:00–18:30，节假日顺延，调休见 TICKET_HOLIDAYS / TICKET_WORKDAYS）。
- P0 响应：建单后 30 分钟。
- P0 解决「当天」：当天 24 点前；晚上 8 点以后建的至少留 4 小时，算到第二天 24 点。
- P1 响应「当天」：当天 18:30 前；离下班不到 2 个工作小时（16:30 以后）、下班后或节假日建的，算到下一个工作日 18:30。
- P1 解决「一周」：5 个工作日，周三 10 点建的下周三 10 点前。
- P2 响应：1 个工作日（没改）。
- P2 解决「当月」：当月最后一个工作日 18:30 前；离那时不到 7 天的，算到下个月最后一个工作日 18:30。
等客户、等研发暂停的时间照旧往后顺延（P0 按自然时间，P1、P2 按工作时间）。
"""
import calendar
from datetime import date, datetime, time, timedelta, timezone
import math

from app.config import settings
from app.tickets.worktime import BEIJING, DAY_SECONDS, END, add_work_seconds, is_workday, work_seconds_between

# 给人看的时限说明（建单、改优先级时的下拉提示）
RULES = {"P0": ("30 分钟", "当天"), "P1": ("当天", "一周（5 个工作日）"), "P2": ("1 个工作日", "当月")}
# 剩多少开始提醒「快到时限」：响应、解决各一个，P0 是自然秒，P1、P2 是工作秒
WARN = {"P0": (900, 7200), "P1": (3600, DAY_SECONDS), "P2": (DAY_SECONDS * .2, DAY_SECONDS * 3)}
PAUSED = {"wait_customer", "wait_rd"}
DONE = {"solved", "closed"}


def utc(value):
    return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)


def elapsed(start, end, priority):
    start, end = utc(start), utc(end)
    if priority == "P0":
        return (end - start).total_seconds()
    return work_seconds_between(start, end, settings.ticket_holidays, settings.ticket_workdays)


def add(start, seconds, priority):
    start = utc(start)
    if priority == "P0":
        return start + timedelta(seconds=seconds)
    return add_work_seconds(start, seconds, settings.ticket_holidays, settings.ticket_workdays)


def _workday_close(day: date) -> datetime:
    return datetime.combine(day, END, BEIJING)


def _last_workday_close(year: int, month: int) -> datetime:
    day = date(year, month, calendar.monthrange(year, month)[1])
    while not is_workday(day, settings.ticket_holidays, settings.ticket_workdays):
        day -= timedelta(days=1)
    return _workday_close(day)


def first_response_due(start, priority):
    start = utc(start)
    if priority == "P0":
        return start + timedelta(minutes=30)
    if priority == "P1":
        # 当天下班前；先往后数 2 个工作小时，落在哪个工作日就是那天 18:30
        return utc(_workday_close(add(start, 7200, priority).astimezone(BEIJING).date()))
    return add(start, DAY_SECONDS, priority)


def resolve_base(start, priority):
    """不算暂停时的解决时限。"""
    start = utc(start)
    if priority == "P0":
        day = (start + timedelta(hours=4)).astimezone(BEIJING).date()
        return utc(datetime.combine(day + timedelta(days=1), time(0), BEIJING))
    if priority == "P1":
        return add(start, DAY_SECONDS * 5, priority)
    floor = (start + timedelta(days=7)).astimezone(BEIJING)
    year, month = floor.year, floor.month
    due = _last_workday_close(year, month)
    while due < floor:
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
        due = _last_workday_close(year, month)
    return utc(due)


def recalculate(ticket):
    ticket.first_response_due = first_response_due(ticket.created_at, ticket.priority)
    ticket.resolve_due = add(resolve_base(ticket.created_at, ticket.priority), ticket.paused_seconds or 0, ticket.priority)


def recalculate_priority(session, ticket):
    """按新优先级重新度量每段暂停；旧优先级下的秒数不能直接换算。"""
    from sqlalchemy import select
    from app.models import TicketEvent

    events = session.scalars(select(TicketEvent).where(
        TicketEvent.ticket_id == ticket.id, TicketEvent.kind == "status"
    ).order_by(TicketEvent.at, TicketEvent.id)).all()
    started = None
    seconds = 0
    ticket.first_response_due = first_response_due(ticket.created_at, ticket.priority)
    due = resolve_base(ticket.created_at, ticket.priority)
    for event in events:
        data = event.data or {}
        old, new = data.get("from"), data.get("to")
        if old not in PAUSED and new in PAUSED:
            started = event.at
        elif old in PAUSED and new not in PAUSED and started is not None:
            duration = max(0, int(elapsed(started, event.at, ticket.priority)))
            seconds += duration
            if utc(started) < utc(due):
                due = add(due, duration, ticket.priority)
            started = None
    ticket.paused_seconds = seconds
    ticket.resolve_due = due


def change_pause(ticket, old_status, new_status, now):
    if old_status in PAUSED and new_status not in PAUSED and ticket.paused_at:
        paused = max(0, int(elapsed(ticket.paused_at, now, ticket.priority)))
        ticket.paused_seconds = (ticket.paused_seconds or 0) + paused
        if utc(ticket.paused_at) < utc(ticket.resolve_due):
            ticket.resolve_due = add(ticket.resolve_due, paused, ticket.priority)
        ticket.paused_at = None
    elif old_status not in PAUSED and new_status in PAUSED:
        ticket.paused_at = now


def describe(ticket, now=None):
    now = utc(now or datetime.now(timezone.utc))
    kind = "first_response" if ticket.accepted_at is None else "resolve"
    due = ticket.first_response_due if kind == "first_response" else ticket.resolve_due
    if ticket.status in DONE:
        return {"state": "done", "kind": kind, "due_at": due, "remaining_seconds": 0,
                "label": "已解决" if ticket.status == "solved" else "已关闭"}
    if ticket.status in PAUSED and kind == "resolve":
        return {"state": "paused", "kind": kind, "due_at": due, "remaining_seconds": None, "label": "暂停计时"}
    remaining = elapsed(now, due, ticket.priority) if due else 0
    warn = WARN[ticket.priority][0 if kind == "first_response" else 1]
    overdue = bool(due and now >= utc(due))
    state = "overdue" if overdue else "warning" if remaining <= warn else "ok"
    seconds = abs(remaining)
    amount = max(1, math.ceil(seconds / (3600 if seconds >= 3600 else 60)))
    unit = "小时" if seconds >= 3600 else "分钟"
    label = ("超时 " if overdue else "剩 ") + str(amount) + " " + unit
    return {"state": state, "kind": kind, "due_at": due, "remaining_seconds": int(remaining), "label": label}


REBASE_KEY = "ticket_sla_rules_20261217"


def _short(value):
    return utc(value).astimezone(BEIJING).strftime("%m-%d %H:%M")


def rebase_once(session, now=None) -> int:
    """12-17 时限规则改了：未结的工单按新规则重算一次时限和「超时过没有」，处理记录里记一笔。只跑一次。"""
    from sqlalchemy import select
    from sqlalchemy.orm.attributes import flag_modified
    from app.models import SyncCursor, Ticket
    from app.tickets.service import OPEN, add_event

    if session.get(SyncCursor, REBASE_KEY) is not None:
        return 0
    now = utc(now or datetime.now(timezone.utc))
    count = 0
    for ticket in session.scalars(select(Ticket).where(Ticket.status.in_(OPEN)).order_by(Ticket.created_at)):
        recalculate_priority(session, ticket)
        ticket.first_breached = utc(ticket.accepted_at or now) >= utc(ticket.first_response_due)
        ticket.resolve_breached = utc(ticket.paused_at or now) >= utc(ticket.resolve_due)
        respond, resolve = RULES[ticket.priority]
        touched = ticket.updated_at  # 系统重算不算工单的新进展，列表上的更新时间不变
        add_event(session, ticket, None, "sla_reset",
                  f"时限按新规则重算（{ticket.priority}：{respond}响应、{resolve}解决）：首次响应 "
                  f"{_short(ticket.first_response_due)}，解决 {_short(ticket.resolve_due)}",
                  {"first_response_due": utc(ticket.first_response_due).isoformat(),
                   "resolve_due": utc(ticket.resolve_due).isoformat()}, now)
        ticket.updated_at = touched
        flag_modified(ticket, "updated_at")  # 值没变也要写回，否则保存时会自动改成现在
        count += 1
    session.add(SyncCursor(key=REBASE_KEY, value=now.isoformat()))
    session.commit()
    return count
