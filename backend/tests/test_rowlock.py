"""点发送撞上数据库死锁（12-16 早上两次）：加锁只按主键，撞上了自动重来。"""

import os
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pymysql
import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import OperationalError

from app import db, rowlock, send_queue
from app.models import Channel, Message, MessageType, SendTask, Suggestion, SuggestionStatus as S
from tests.conftest import _row_lock_problem
from tests.test_workspace import ws  # noqa: F401  ws 是夹具

CUSTOMER = "wmAbCdEfGhIjKlMnOpQrStUvWxYz012345"
T0 = datetime.now(timezone.utc) - timedelta(hours=1)


def _msg(client, n, group="wrA"):
    r = client.post("/api/messages", json={
        "channel": "wecom", "external_id": f"{group}-{n}", "group_id": group, "group_name": f"{group}群",
        "is_external_group": True, "sender_id": CUSTOMER, "sender_name": "张三", "content": f"第{n}条",
        "sent_at": (T0 + timedelta(minutes=n)).isoformat()})
    assert r.status_code == 201, r.text
    with db.SessionLocal() as session:
        return session.scalar(select(Suggestion.id).where(Suggestion.message_id == uuid.UUID(r.json()["id"])))


def _deadlock():
    return OperationalError("UPDATE suggestions SET status=...", {}, pymysql.err.OperationalError(
        1213, "Deadlock found when trying to get lock; try restarting transaction"))


def _problem(stmt):
    return _row_lock_problem(SimpleNamespace(statement=stmt, is_select=stmt.is_select, is_update=stmt.is_update,
                                             is_delete=stmt.is_delete))


def test_guard_rejects_locks_that_scan_by_status():
    # 12-16 那次：按群找待处理建议加锁，MySQL 顺着状态索引把所有群的待处理建议都锁上
    old = (select(Suggestion).join(Message, Message.id == Suggestion.message_id)
           .where(Message.group_id == "wrA", Suggestion.status.in_([S.READY])).with_for_update(of=Suggestion))
    assert "suggestions" in _problem(old)
    assert _problem(update(Suggestion).where(Suggestion.merged_into == Suggestion.id, Suggestion.status == S.MERGED))
    assert _problem(update(Suggestion).where(Suggestion.id.in_(["a"]), Suggestion.status == S.READY))
    assert _problem(select(SendTask).where(SendTask.group_id == "wrA").with_for_update())
    # 按主键、唯一键找的，以及领任务用的 SKIP LOCKED 不管
    assert _problem(select(Suggestion).where(Suggestion.id == "a", Suggestion.status == S.READY).with_for_update()) is None
    assert _problem(select(Suggestion.id).where(Suggestion.id.in_(["a", "b"])).with_for_update()) is None
    assert _problem(update(Suggestion).where(Suggestion.message_id == "m").values(status=S.GENERATING)) is None
    assert _problem(select(SendTask).where(SendTask.status == "queued").with_for_update(skip_locked=True)) is None
    assert _problem(select(Suggestion).where(Suggestion.status == S.READY)) is None  # 不加锁的读随便


def test_lock_ids_drops_rows_changed_before_lock(client):
    a, b = _msg(client, 1), _msg(client, 1, group="wrB")
    stmt = select(Suggestion.id).where(Suggestion.id.in_([a, b]), Suggestion.status == S.READY)
    with db.SessionLocal() as session:
        real = session.scalars
        calls = []

        def scalars(q, *args, **kw):
            calls.append(q)
            if len(calls) == 2:  # 查出编号之后、锁上之前，b 被别人处理了
                session.execute(update(Suggestion).where(Suggestion.id == b).values(status=S.EDITED))
            return real(q, *args, **kw)

        session.scalars = scalars
        assert rowlock.lock_ids(session, stmt) == [a]
        rows = rowlock.lock_rows(session, Suggestion, select(Suggestion.id).where(Suggestion.id.in_([a, b])))
        assert {r.id for r in rows} == {a, b}


def test_send_retries_after_deadlock(ws, monkeypatch):  # noqa: F811
    sid = _msg(ws, 1)
    real = send_queue.enqueue
    calls = []

    def enqueue(*args, **kw):
        calls.append(1)
        if len(calls) == 1:
            raise _deadlock()
        return real(*args, **kw)

    monkeypatch.setattr(send_queue, "enqueue", enqueue)
    r = ws.post("/api/conversations/send", json={"channel": "wecom", "group_id": "wrA", "content": "好的我查一下",
                                                   "suggestion_id": str(sid)})
    assert r.status_code == 201, r.text
    assert len(calls) == 2
    with db.SessionLocal() as session:
        tasks = session.scalars(select(SendTask)).all()
        assert len(tasks) == 1 and tasks[0].suggestion_id == sid and tasks[0].content == "好的我查一下"
        sug = session.get(Suggestion, sid)
        assert sug.status == S.EDITED and sug.final_content == "好的我查一下" and sug.send_status == "queued"


def test_send_gives_up_after_retries_and_other_errors_not_retried(ws, monkeypatch):  # noqa: F811
    sid = _msg(ws, 1)
    calls = []

    def enqueue(*args, **kw):
        calls.append(1)
        raise _deadlock() if len(calls) <= 3 else AssertionError("不该再试")

    monkeypatch.setattr(send_queue, "enqueue", enqueue)
    monkeypatch.setattr(rowlock.time, "sleep", lambda s: None)
    body = {"channel": "wecom", "group_id": "wrA", "content": "好的", "suggestion_id": str(sid)}
    with pytest.raises(OperationalError):
        ws.post("/api/conversations/send", json=body)
    assert len(calls) == rowlock.DEADLOCK_RETRIES

    def lost(*args, **kw):
        calls.append(1)
        raise OperationalError("SELECT 1", {}, pymysql.err.OperationalError(2013, "Lost connection to MySQL server"))

    calls.clear()
    monkeypatch.setattr(send_queue, "enqueue", lost)
    with pytest.raises(OperationalError):
        ws.post("/api/conversations/send", json=body)
    assert len(calls) == 1
    with db.SessionLocal() as session:
        assert session.scalars(select(SendTask)).all() == []
        assert session.get(Suggestion, sid).status == S.READY  # 没发成，建议照旧待处理


mysql = pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL", "").startswith("mysql"),
                           reason="需要 TEST_DATABASE_URL 指向 MySQL 8.0 测试库")


@mysql
def test_mysql_end_other_group_not_blocked_by_send(ws):  # noqa: F811
    """A 群有人点发送（锁住 A 群那条建议、正要改状态）时，B 群结束会话、我方发言标已回复都不去碰 A 群那条。"""
    a = _msg(ws, 1)
    _msg(ws, 2, group="wrB")
    # 像线上：两个群各有上千条已处理的消息，全库待处理的只有这两条，MySQL 才会顺着状态索引找
    msgs, sugs = [], []
    for i in range(3000):
        mid = uuid.uuid4()
        msgs.append(dict(id=mid, channel=Channel.WECOM, external_id=f"old-{i}", group_id="wrA" if i % 2 else "wrB",
                         is_external_group=True, sender_id=CUSTOMER, content="旧消息", msg_type=MessageType.TEXT,
                         sent_at=T0 - timedelta(days=1, minutes=i), received_at=T0))
        sugs.append(dict(id=uuid.uuid4(), message_id=mid, status=S.ANSWERED))
    with db.engine.begin() as conn:
        conn.execute(Message.__table__.insert(), msgs)
        conn.execute(Suggestion.__table__.insert(), sugs)
        conn.execute(text("ANALYZE TABLE suggestions, messages"))
    sender = db.SessionLocal()
    sender.get(Suggestion, a, with_for_update=True)
    done = {}

    def other_group():
        started = time.monotonic()
        r = ws.post("/api/conversations/end", json={"channel": "wecom", "group_id": "wrB", "operator": "李四"})
        done["end"] = (r.status_code, time.monotonic() - started)

    t = threading.Thread(target=other_group)
    t.start()
    t.join(timeout=5)
    try:
        assert not t.is_alive(), "B 群结束会话被 A 群点发送卡住了"
        assert done["end"][0] == 201
        # A 群这边接着改状态、提交，不撞死锁
        sender.execute(text("SET SESSION innodb_lock_wait_timeout = 3"))
        sug = sender.get(Suggestion, a)
        sug.status, sug.final_content = S.EDITED, "好的我查一下"
        sender.commit()
    finally:
        sender.rollback()
        sender.close()
        t.join()
    with db.SessionLocal() as session:
        assert session.get(Suggestion, a).status == S.EDITED
