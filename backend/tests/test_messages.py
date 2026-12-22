from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from app import db, ingest, reach, routing
from app.ai import worker
from app.config import settings
from app.models import Conversation, Message, Suggestion, SuggestionStatus
from app.schemas import MessageIn

MSG = {
    "channel": "feishu",
    "external_id": "om_123",
    "group_id": "oc_abc",
    "group_name": "某客户-有数项目群",
    "is_external_group": True,
    "sender_id": "ou_1",
    "sender_name": "张三",
    "content": "报表导出一直转圈怎么办？",
    "sent_at": "2026-11-19T08:00:00Z",
    "raw": {"any": "payload"},
}


def test_health(client):
    assert client.get("/api/health").json() == {"status": "ok"}


def test_ingest_and_list(client):
    r = client.post("/api/messages", json=MSG)
    assert r.status_code == 201
    body = r.json()
    assert body["channel"] == "feishu" and "raw" not in body

    # 重复推送去重
    assert client.post("/api/messages", json=MSG).json()["id"] == body["id"]

    rows = client.get("/api/messages", params={"channel": "feishu"}).json()
    assert len(rows) == 1 and rows[0]["content"] == MSG["content"]
    assert rows[0]["is_external_group"] is True
    assert client.get("/api/messages", params={"channel": "wecom"}).json() == []


@pytest.mark.parametrize("stage", ["open", "enqueue"])
def test_replay_repairs_interrupted_dispatch(client, monkeypatch, fake_llm, stage):
    data = MessageIn(**MSG)

    def interrupt(*args, **kwargs):
        raise RuntimeError("分派中断")

    with monkeypatch.context() as patch, db.SessionLocal() as s:
        if stage == "open":
            patch.setattr(routing, "open_conversation", interrupt)
        else:
            patch.setattr(worker, "enqueue", interrupt)
        with pytest.raises(RuntimeError, match="分派中断"):
            ingest.ingest(s, data)
    with db.SessionLocal() as s:
        msg, created = ingest.ingest(s, data)
        assert not created and s.scalars(select(Message)).all() == [msg]
        assert len(s.scalars(select(Conversation)).all()) == 1
        sug = s.scalars(select(Suggestion)).one()
        assert sug.message_id == msg.id and sug.status == SuggestionStatus.READY
        monkeypatch.setattr(routing, "open_conversation", interrupt)
        assert not ingest.ingest(s, data)[1]
        assert len(fake_llm.calls) == 1


@pytest.mark.parametrize("case", ["无需回复", "历史", "我方", "群不可达", "已撤回", "关闭建议"])
def test_replay_skips_ineligible_messages(client, monkeypatch, case):
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(settings, "ai_suggest_max_age_minutes", 60)
    monkeypatch.setattr(settings, "ai_suggest_enabled", case != "关闭建议")
    monkeypatch.setattr(reach, "unreachable", lambda *args: case == "群不可达")
    data = MessageIn(**{**MSG, "sent_at": now - timedelta(days=1) if case == "历史" else now,
                        **({"msg_type": "other", "content": "[表情]"} if case == "无需回复" else {}),
                        "raw": {"source": "workbench"} if case == "我方" else {}})
    with db.SessionLocal() as s:
        msg, _ = ingest.save_message(s, data)
        if case == "已撤回":
            msg.recalled_at = now
            s.commit()
        assert not ingest.ingest(s, data)[1]
        assert s.scalar(select(Conversation)) is None and s.scalar(select(Suggestion)) is None


def test_concurrent_replay_schedules_once(client, tmp_path, monkeypatch):
    # 两个回调各用自己的连接，同时走到写建议这一步。
    engine = create_engine(f"sqlite:///{tmp_path / 'replay.db'}")
    sessions = sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
    monkeypatch.setattr(db, "SessionLocal", sessions)
    db.Base.metadata.create_all(engine)
    data = MessageIn(**MSG)
    with sessions() as s:
        msg, _ = ingest.save_message(s, data)
    scheduled = []
    monkeypatch.setattr(worker, "schedule", lambda delay, fn, mid: scheduled.append(mid))
    both = Barrier(2, timeout=5)

    @event.listens_for(sessions, "before_flush")
    def before_insert(session, *_):
        if any(isinstance(obj, Suggestion) for obj in session.new):
            both.wait()

    def replay():
        with sessions() as s:
            return ingest.ingest(s, data)[1]

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(replay) for _ in range(2)]
            assert [result.result() for result in results] == [False, False]
        with sessions() as s:
            assert s.scalars(select(Suggestion.message_id)).all() == [msg.id]
            assert len(s.scalars(select(Conversation)).all()) == 1 and scheduled == [msg.id]
    finally:
        engine.dispose()


def test_invalid_channel(client):
    assert client.post("/api/messages", json={**MSG, "channel": "qq"}).status_code == 422


def test_webhook_not_implemented(client):
    assert client.post("/webhooks/dingtalk", json={}).status_code == 501
