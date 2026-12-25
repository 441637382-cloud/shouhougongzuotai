"""本机临时 MySQL：重调度必须发生在模型调用之前，释放失败不得重做业务。"""
import os

import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.engine import Connection

from app import db
from app.ai import worker
from app.config import settings
from tests.test_round_media import post, snapshot, S

pytestmark = pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL", "").startswith("mysql"), reason="专用 MySQL 测试库")


@pytest.fixture
def pilot(client, monkeypatch):
    jobs = []
    monkeypatch.setattr(settings, "ai_fast_wecom_rounds", True)
    monkeypatch.setattr(settings, "ai_fast_wecom_groups", frozenset({"wrA"}))
    monkeypatch.setattr(worker, "schedule", lambda delay, fn, *args: jobs.append((delay, fn, args)))
    mid = post(client, 1, "怎么查看报表？")
    jobs.clear()
    return mid, jobs


@pytest.mark.parametrize("fault", ["connect", "lock", "null", "busy", "pool", "slots"])
def test_recover_before_generation(pilot, monkeypatch, fake_llm, fault):
    mid, jobs = pilot
    original = Connection.scalar

    def fail(*args, **kwargs):
        raise OperationalError(None, None, Exception())

    def broken(self, stmt, *args, **kwargs):
        if "GET_LOCK" in str(stmt):
            if fault == "lock":
                fail()
            return None if fault == "null" else 0
        return original(self, stmt, *args, **kwargs)

    with monkeypatch.context() as patch:
        if fault == "connect":
            patch.setattr(worker, "_lock_connection", fail)
        elif fault == "pool":
            patch.setattr(db.engine.pool, "checkedout", lambda: db.engine.pool.size())
        elif fault == "slots":
            patch.setattr(worker._lock_slots, "acquire", lambda **kw: False)
        else:
            patch.setattr(Connection, "scalar", broken)
        worker.run(mid)
        worker.run(mid)
        assert len(jobs) == 1 and not fake_llm.calls
        delay, fn, args = jobs.pop()
        fn(*args)
        assert len(jobs) == 1 and jobs[0][0] > delay
    _, fn, args = jobs.pop()
    fn(*args)
    assert not jobs and snapshot(mid).status == S.READY and len(fake_llm.calls) == 1


def test_release_failure_does_not_replay(pilot, monkeypatch, fake_llm):
    mid, jobs = pilot
    original = Connection.scalar

    def release_error(self, stmt, *args, **kwargs):
        if "RELEASE_LOCK" in str(stmt):
            raise OperationalError(None, None, Exception())
        return original(self, stmt, *args, **kwargs)

    monkeypatch.setattr(Connection, "scalar", release_error)
    worker.run(mid)
    assert not jobs and snapshot(mid).status == S.READY and len(fake_llm.calls) == 1


def test_retry_limit_exposes_failure_and_allows_manual_retry(pilot, monkeypatch, fake_llm):
    mid, jobs = pilot
    with monkeypatch.context() as patch:
        patch.setattr(worker._lock_slots, "acquire", lambda **kw: False)
        worker.run(mid)
        for pause in (2, 4, 8, 16):
            assert len(jobs) == 1
            delay, fn, args = jobs.pop()
            assert delay == pause
            fn(*args)
    assert not jobs and not fake_llm.calls
    assert snapshot(mid).status == S.FAILED and snapshot(mid).error
    worker.regenerate(mid)
    _, fn, args = jobs.pop()
    fn(*args)
    assert snapshot(mid).status == S.READY and len(fake_llm.calls) == 1


def test_owner_outlives_retries(pilot, fake_llm):
    from sqlalchemy import text
    mid, jobs = pilot
    params = {"name": "wb-suggest-" + mid.hex}
    with db.engine.connect() as conn:
        assert conn.scalar(text("SELECT GET_LOCK(:name, 0)"), params) == 1
        try:
            worker.run(mid, attempt=worker._RETRY_LIMIT)
            assert not jobs and snapshot(mid).status == S.GENERATING
        finally:
            conn.scalar(text("SELECT RELEASE_LOCK(:name)"), params)
    worker.run(mid)
    assert len(fake_llm.calls) == 1 and snapshot(mid).status == S.READY


def test_nonpilot_no_lock_scope_query(pilot, monkeypatch, fake_llm):
    from sqlalchemy import event
    mid, jobs = pilot
    monkeypatch.setattr(settings, "ai_fast_wecom_groups", frozenset({"other"}))
    monkeypatch.setattr(worker, "_lock_connection", lambda: pytest.fail("nonpilot requested lock"))
    statements = []
    def capture(conn, cursor, statement, params, context, many):
        statements.append(" ".join(statement.lower().split()))
    event.listen(db.engine, "before_cursor_execute", capture)
    try:
        worker.run(mid)
    finally:
        event.remove(db.engine, "before_cursor_execute", capture)
    assert not any("select messages.channel, messages.group_id from messages where messages.id" in q
                   or "get_lock(" in q for q in statements)
    assert len(fake_llm.calls) == 1 and not jobs and snapshot(mid).status == S.READY


def test_exhausted_preserves_manual_reply(pilot, monkeypatch, fake_llm, client):
    mid, jobs = pilot
    s = snapshot(mid)
    url = f"/api/suggestions/{s.id}/adopt"
    assert client.post(url, json={"content": "请选择导出按钮完成操作。"}).status_code == 200
    monkeypatch.setattr(worker._lock_slots, "acquire", lambda **kw: False)
    worker.run(mid, attempt=worker._RETRY_LIMIT)
    assert not jobs and not fake_llm.calls
    assert snapshot(mid).status == S.EDITED and snapshot(mid).error is None
