from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app.tickets.worktime import add_work_seconds, work_seconds_between

TZ = ZoneInfo("Asia/Shanghai")


def dt(day, hour, minute=0):
    return datetime(2026, 11, day, hour, minute, tzinfo=TZ)


def test_weekend_and_after_hours():
    assert add_work_seconds(dt(27, 17), 7200) == dt(30, 9, 30)
    monday = dt(30, 18, 40)
    assert add_work_seconds(monday, 9.5 * 3600) == datetime(2026, 12, 1, 18, 30, tzinfo=TZ)
    assert work_seconds_between(dt(27, 17), dt(30, 9, 30)) == 7200


def test_holiday_and_makeup_workday():
    assert add_work_seconds(dt(27, 17), 7200, holidays="2026-11-30") == datetime(2026, 12, 1, 9, 30, tzinfo=TZ)
    assert add_work_seconds(dt(27, 17), 7200, workdays="2026-11-28") == dt(28, 9, 30)
    assert work_seconds_between(dt(27, 18), dt(28, 10), workdays="2026-11-28") == 5400
    assert work_seconds_between(dt(30, 10), dt(30, 9)) == -3600
    assert add_work_seconds(dt(30, 18, 30), 0) == dt(30, 18, 30)


def test_p0_and_paused_resolution():
    from types import SimpleNamespace
    from app.tickets.sla import change_pause, describe, recalculate

    start = dt(27, 17)
    ticket = SimpleNamespace(created_at=start, priority="P0", paused_seconds=0, accepted_at=start,
                             paused_at=None, status="doing")
    recalculate(ticket)
    assert ticket.first_response_due == dt(27, 17, 30)
    assert ticket.resolve_due == dt(28, 0)  # P0 当天 24 点前
    change_pause(ticket, "doing", "wait_customer", dt(27, 18))
    ticket.status = "wait_customer"
    assert describe(ticket, dt(28, 10))["state"] == "paused"
    change_pause(ticket, "wait_customer", "doing", dt(28, 10))
    ticket.status = "doing"
    assert ticket.paused_seconds == 16 * 3600
    assert ticket.resolve_due == dt(28, 16)


def test_work_pause_extends_only_by_work_hours():
    from types import SimpleNamespace
    from app.tickets.sla import change_pause, recalculate

    ticket = SimpleNamespace(created_at=dt(27, 17), priority="P1", paused_seconds=0, paused_at=None)
    recalculate(ticket)
    original_due = ticket.resolve_due
    change_pause(ticket, "doing", "wait_rd", dt(27, 18))
    change_pause(ticket, "wait_rd", "doing", dt(30, 10))
    assert ticket.paused_seconds == 5400
    assert work_seconds_between(original_due, ticket.resolve_due) == 5400


def test_priority_recalculates_each_pause_interval(client):
    from app import db
    from app.models import Staff, Ticket
    from app.tickets import sla
    from app.tickets.service import transition
    from sqlalchemy import select

    with db.SessionLocal() as session:
        actor = session.scalar(select(Staff).where(Staff.username == 'lisi'))
        ticket = Ticket(number='GD-261127-120', title='暂停时限', kind='follow_up', source='manual',
                        created_by=actor.name, status='doing', priority='P1', created_at=dt(27, 17),
                        status_changed_at=dt(27, 17), accepted_at=dt(27, 17), paused_seconds=0)
        session.add(ticket)
        session.flush()
        sla.recalculate(ticket)
        transition(session, ticket, 'wait_customer', actor, note='截图', at=dt(27, 18))
        transition(session, ticket, 'doing', actor, at=dt(30, 10))
        session.flush()
        assert ticket.paused_seconds == 5400
        ticket.priority = 'P0'
        sla.recalculate_priority(session, ticket)
        assert ticket.paused_seconds == 64 * 3600
        assert ticket.resolve_due == dt(30, 16)
        ticket.priority = 'P2'
        sla.recalculate_priority(session, ticket)
        assert ticket.paused_seconds == 5400
        transition(session, ticket, 'wait_rd', actor, at=dt(30, 11))
        session.flush()
        ticket.priority = 'P0'
        sla.recalculate_priority(session, ticket)
        assert ticket.paused_at == dt(30, 11)
        transition(session, ticket, 'doing', actor, at=dt(30, 12))
        assert ticket.paused_seconds == 65 * 3600


def test_late_pause_does_not_erase_overdue_deadline(client):
    from app import db
    from app.models import Staff, Ticket
    from app.tickets import sla
    from app.tickets.service import transition
    from sqlalchemy import select

    with db.SessionLocal() as session:
        actor = session.scalar(select(Staff).where(Staff.username == 'lisi'))
        ticket = Ticket(number='GD-261127-121', title='逾期暂停', kind='follow_up', source='manual',
                        created_by=actor.name, status='doing', priority='P0', created_at=dt(27, 9),
                        status_changed_at=dt(27, 9), accepted_at=dt(27, 9), paused_seconds=0)
        session.add(ticket)
        session.flush()
        sla.recalculate(ticket)
        transition(session, ticket, 'wait_rd', actor, at=dt(28, 1))
        transition(session, ticket, 'doing', actor, at=dt(28, 2))
        session.flush()
        assert ticket.resolve_breached and ticket.paused_seconds == 3600
        assert ticket.resolve_due == dt(28, 0)
        sla.recalculate_priority(session, ticket)
        assert ticket.resolve_due == dt(28, 0)


def test_sla_rules_20261217(monkeypatch):
    """用户 12-17 定：P0 30 分钟响应、当天解决；P1 当天响应、一周解决；P2 当月解决（响应 1 个工作日）。"""
    from app.config import settings
    from app.tickets.sla import first_response_due, resolve_base

    def d(month, day, hour, minute=0, year=2026):
        return datetime(year, month, day, hour, minute, tzinfo=TZ)

    # 12-17 是周四
    assert first_response_due(d(12, 17, 10), "P0") == d(12, 17, 10, 30)
    assert resolve_base(d(12, 17, 10), "P0") == d(12, 18, 0)
    assert resolve_base(d(12, 17, 19, 59), "P0") == d(12, 18, 0)
    assert resolve_base(d(12, 17, 20), "P0") == d(12, 19, 0)  # 晚上 8 点以后建的至少留 4 小时
    assert resolve_base(d(12, 19, 10), "P0") == d(12, 20, 0)  # P0 周末也算

    assert first_response_due(d(12, 17, 10), "P1") == d(12, 17, 18, 30)
    assert first_response_due(d(12, 17, 16, 30), "P1") == d(12, 17, 18, 30)
    assert first_response_due(d(12, 17, 16, 31), "P1") == d(12, 18, 18, 30)
    assert first_response_due(d(12, 17, 19), "P1") == d(12, 18, 18, 30)
    assert first_response_due(d(12, 19, 10), "P1") == d(12, 21, 18, 30)  # 周六建的，周一下班前
    assert resolve_base(d(12, 17, 10), "P1") == d(12, 24, 10)  # 5 个工作日：下周四同一时间
    assert resolve_base(d(12, 19, 10), "P1") == d(12, 25, 18, 30)

    assert first_response_due(d(12, 17, 10), "P2") == d(12, 18, 10)
    assert resolve_base(d(12, 17, 10), "P2") == d(12, 31, 18, 30)
    assert resolve_base(d(12, 24, 10), "P2") == d(12, 31, 18, 30)
    assert resolve_base(d(12, 25, 10), "P2") == d(1, 29, 18, 30, year=2027)  # 离月底不到 7 天，算到下个月最后一个工作日
    monkeypatch.setattr(settings, "ticket_holidays", "2026-12-31")
    assert resolve_base(d(12, 17, 10), "P2") == d(12, 30, 18, 30)
    assert resolve_base(d(12, 24, 10), "P2") == d(1, 29, 18, 30, year=2027)


def test_rebase_once_recalculates_open_tickets(client):
    from app import db
    from app.models import Staff, SyncCursor, Ticket, TicketEvent
    from app.tickets import sla
    from app.tickets.service import transition
    from app.tickets.sweep import sweep
    from sqlalchemy import delete, select

    def d(day, hour, minute=0):
        return datetime(2026, 12, day, hour, minute, tzinfo=TZ)

    now = d(17, 10)
    with db.SessionLocal() as session:
        session.execute(delete(SyncCursor).where(SyncCursor.key == sla.REBASE_KEY))  # 启动时已在空库上跑过
        actor = session.scalar(select(Staff).where(Staff.username == 'lisi'))
        # 旧规则 P1 一个工作日：12-11 10:23 就超时了；新规则 5 个工作日，中间等客户暂停 1 小时
        p1 = Ticket(number='GD-261210-002', title='升级后推送未触发', kind='follow_up', source='manual',
                    created_by=actor.name, status='doing', priority='P1', created_at=d(10, 10, 23),
                    status_changed_at=d(10, 10, 23), accepted_at=d(10, 10, 23), paused_seconds=0,
                    updated_at=d(14, 17, 34).astimezone(timezone.utc))
        p0 = Ticket(number='GD-261210-001', title='定时抽取未触发', kind='follow_up', source='manual',
                    created_by=actor.name, status='doing', priority='P0', created_at=d(10, 9, 33),
                    status_changed_at=d(10, 9, 33), accepted_at=d(10, 9, 33), paused_seconds=0)
        done = Ticket(number='GD-261201-001', title='已结', kind='follow_up', source='manual', created_by=actor.name,
                      status='closed', priority='P1', created_at=d(1, 10), status_changed_at=d(2, 10), paused_seconds=0)
        session.add_all([p1, p0, done])
        session.flush()
        for t in (p1, p0, done):
            sla.recalculate(t)
        done_due = done.resolve_due
        # 按旧规则补出来的状态：已超时、记过超时
        p1.resolve_due, p1.resolve_breached = d(11, 10, 23), True
        session.add(TicketEvent(ticket_id=p1.id, kind='sla_overdue', actor='系统', text='工单超时 1 小时',
                                data={'kind': 'resolve'}, at=d(11, 10, 24)))
        transition(session, p1, 'wait_customer', actor, note='截图', at=d(11, 11))
        transition(session, p1, 'doing', actor, at=d(11, 12))
        p1.resolve_due = d(11, 10, 23)
        p1.updated_at = d(14, 17, 34).astimezone(timezone.utc)
        session.commit()
        p1_id, p0_id, done_id = p1.id, p0.id, done.id

        assert sla.rebase_once(session, now) == 2
        assert sla.rebase_once(session, now) == 0
    with db.SessionLocal() as session:
        p1, p0, done = (session.get(Ticket, i) for i in (p1_id, p0_id, done_id))
        assert sla.utc(p1.resolve_due) == d(17, 11, 23)  # 12-17 10:23 再加暂停的 1 个工作小时
        assert not p1.resolve_breached and not p1.first_breached
        assert sla.utc(p1.updated_at) == d(14, 17, 34)
        assert sla.utc(p0.resolve_due) == d(11, 0) and p0.resolve_breached  # P0 当天没解决，仍是超时
        assert sla.utc(done.resolve_due) == done_due
        reset = session.scalars(select(TicketEvent).where(TicketEvent.ticket_id == p1_id,
                                                          TicketEvent.kind == 'sla_reset')).all()
        assert len(reset) == 1 and '一周' in reset[0].text and '12-17 11:23' in reset[0].text
    # 重算后再超时：巡检照样记「已超时」，不被重算前那条挡住
    sweep(d(17, 11, 30))
    with db.SessionLocal() as session:
        overdue = session.scalars(select(TicketEvent).where(TicketEvent.ticket_id == p1_id,
                                                            TicketEvent.kind == 'sla_overdue')).all()
        assert len(overdue) == 2 and session.get(Ticket, p1_id).resolve_breached
