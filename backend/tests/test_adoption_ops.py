"""先接住再正式回，只有确实答了才看 AI 有没有帮上。"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, inspect, select

from app import db, send_queue
from app.ai import followup, llm, reflow, reply_kind, similar, worker
from app.models import (CandidateStatus as C, Channel, KnowledgeCandidate, QaEntry, SendTask,
                        Suggestion, SuggestionStatus as S, SyncCursor)
from tests.test_answered import _post
from tests.test_feedback import _adopt, _sug, fake_embedding  # noqa: F401
from tests.test_metrics import conversation, question
from tests.test_workspace import AUTH, _customer_msg, ws  # noqa: F401


@pytest.mark.parametrize("text, expected", [
    ("", "ack"), ("@张-三 @小王 收到啦！[握手]", "ack"), ("好的", "ack"), ("哈哈！", "ack"),
    ("[笑脸][鼓掌]~👍", "ack"), ("@小李 OKK～", "ack"), ("谢谢呀", "ack"), ("嗯嗯", "ack"),
    ("好的，收到", "ack"), ("收到，谢谢", "ack"), ("嗯嗯好的", "ack"), ("好的，谢谢您", "ack"), ("好的哈", "ack"),
    ("稍等，方便发下吗？", "hold"), ("拉一下研发同事", "hold"), ("我看下", "hold"),
    ("稍等" + "字" * 38, "hold"), ("稍等" + "字" * 39, "answer"),
    ("@李工 麻烦您发一张图", "ask"), ("具体是哪个菜单", "ask"), ("有截图吗？", "ask"),
    ("字" * 59 + "?", "ask"), ("字" * 60 + "？", "answer"),
    ("@小李，不支持", "answer"), ("不支持", "answer"), ("是的，默认按天", "answer"), ("好的，已开通权限", "answer"),
    ("您刷新后再看下", "answer"), ("我看了下，这是 4.2 的已知问题，升级到 4.3 就好", "answer"),
    ("我这边确认下原因，有结论第一时间回您", "hold"), ("我们查一下", "hold"), ("帮您问下研发", "hold"),
])
def test_kind(text, expected):
    assert reply_kind.kind_of(text) == expected


def test_kind_long_near_ack_is_fast():
    # 几个接住的词连着说可以重复匹配，一长串对不上时不能回溯很久。
    for text in ("哈的" * 3000 + "不", "好的哈" * 2000 + "不", "嗯" * 5000 + "X"):
        assert reply_kind.kind_of(text) == "answer"


def test_short_and_deleted():
    first = "请在管理后台打开权限管理并为该用户授予导出权限。"
    second = "操作完成后重新登录即可生效。"
    link = "参考 https://example.invalid/help/permissions/export/2026"
    ai = "您好，" + first + second + link
    for text in ("您好，" + first + second, first + link, first):
        assert reflow.classify(ai, text) == ("minor", 1.0)
    assert reflow.classify(ai, "收到")[0] == "unused"
    assert reflow.classify(ai, "客户端网络故障，切换热点试试")[0] == "unused"
    assert reflow.classify(ai, "先授权再重登", "先授权再重登。") == ("exact", 1.0)
    assert "short_reply" in llm.json_instruction(llm.SuggestionDraft)


@pytest.mark.parametrize("direct", [True, False])
@pytest.mark.parametrize("during", [True, False])
def test_result_after_ack(client, fake_llm, monkeypatch, direct, during):
    pending = []
    monkeypatch.setattr(worker, "schedule", lambda delay, fn, *args: pending.append((fn, args)))
    mid = _customer_msg(client)
    sid = _sug(client, mid)["id"]
    fake_llm.draft_result.short_reply = "  清理缓存后重试  "
    fake_llm.draft_result.needs_reply = False
    original = fake_llm.draft

    def ack():
        if direct:
            _post(client, "ours", "收到", sender="pingtai-xiaofan", name="小帆")
        else:
            _adopt(client, sid, "收到")
        assert _sug(client, mid)["awaiting_answer"]

    def generate(*args, **kwargs):
        if during:
            ack()
        return original(*args, **kwargs)

    monkeypatch.setattr(fake_llm, "draft", generate)
    if not during:
        ack()
    fn, args = pending[0]
    fn(*args)
    s = _sug(client, mid)
    assert s["status"] == ("answered" if direct else "edited")
    assert s["short_reply"] == "清理缓存后重试" and s["content"] and s["needs_reply"] is False
    assert s["ack_content"] == "收到" and s["acked_by"] == ("小帆" if direct else "李四")
    assert s["adoption"] is s["ai_ready"] is s["missed"] is s["candidate"] is None
    assert client.get("/api/inbox").json() == []
    again = _adopt(client, sid, "稍等，我看下")
    assert again["ack_content"] == "稍等，我看下" and again["acked_by"] == s["acked_by"]
    assert again["status"] == s["status"] and again["final_content"] == s["final_content"]
    done = _adopt(client, sid, s["short_reply"])
    # 原样发 AI 的一句话版本，也算原样采纳
    assert done["adoption"] == "exact" and done["status"] == "adopted" and done["ai_ready"]
    assert done["reply_kind"] == "answer" and not done["awaiting_answer"] and done["handled_by"] == "李四"
    assert done["ack_content"] == again["ack_content"] and done["acked_by"] == s["acked_by"]


def test_regenerate_and_end(client, fake_llm):
    mid = _customer_msg(client)
    sid = _sug(client, mid)["id"]
    _adopt(client, sid, "稍等")
    url = f"/api/suggestions/{sid}"
    fake_llm.error = llm.LLMError("超时")
    s = client.post(url + "/regenerate").json()
    assert s["status"] == "edited" and s["error"] and not s["content"] and s["awaiting_answer"]
    fake_llm.error = None
    fake_llm.draft_result.reply = "新建议"
    s = client.post(url + "/product", json={"products": ["ed"]}).json()
    assert s["status"] == "edited" and s["products"] == ["ed"] and s["content"] == "新建议"
    assert not s["error"] and s["awaiting_answer"]
    assert client.post("/api/conversations/end", json={"channel": "wecom", "group_id": "wrA"}).status_code == 201
    assert not _sug(client, mid)["awaiting_answer"]
    _customer_msg(client, 2)
    assert not _sug(client, mid)["awaiting_answer"]
    assert client.post(url + "/regenerate").status_code == 409


def test_waive_awaiting_round(client, fake_llm):
    """泡泡 #83：已接住、等正式答复的那一轮，客户说好了就能标「不用再答复」，接住的记录不改。"""
    mid = _customer_msg(client)
    sid = _sug(client, mid)["id"]
    url = f"/api/suggestions/{sid}"
    assert client.post(url + "/waive").status_code == 409  # 还没接住，不在等正式答复
    _adopt(client, sid, "稍等")
    assert _sug(client, mid)["awaiting_answer"]
    s = client.post(url + "/waive").json()
    assert not s["awaiting_answer"] and s["waived_by"] == "李四"
    assert s["status"] == "edited" and s["reply_kind"] in reply_kind.ACK_KINDS
    with db.SessionLocal() as session:
        sug = session.get(Suggestion, uuid.UUID(sid))
        assert sug.waived_at and sug.acked_at and sug.ack_content == "稍等"
        assert followup.latest(session, Channel.WECOM, "wrA") is None  # 之后群里正式答复不会再挂回这一轮
    assert client.post(url + "/waive").status_code == 409


@pytest.mark.parametrize("age, text, attached", [(30, "不支持", True), (180, "不支持", False), (5, "好的", False),
                                                   (5, "能否截图", False)])
def test_free_send(ws, age, text, attached):
    now = datetime.now(timezone.utc)
    _post(ws, "customer", "如何操作", at=now - timedelta(hours=5))
    _post(ws, "staff", "收到", sender="pingtai-xiaofan", name="小帆", at=now - timedelta(minutes=age))
    sid = ws.get("/api/inbox?view=done").json()[0]["suggestion"]["id"]
    r = ws.post("/api/conversations/send", json={"channel": "wecom", "group_id": "wrA", "content": text})
    assert r.status_code == 201, r.text
    assert r.json()["suggestion_id"] == (sid if attached else None)
    if attached:
        task = ws.post("/api/agent/claim", headers=AUTH, json={"agent_id": "pc1"}).json()["task"]
        ws.post(f"/api/agent/tasks/{task['id']}/result", headers=AUTH, json={"agent_id": "pc1", "ok": True})
        s = ws.get("/api/inbox?view=done").json()[0]["suggestion"]
        assert s["final_content"] == text and s["candidate"] and s["acked_by"] == "小帆"


def test_late_ask_and_unused_reason(client, monkeypatch):
    monkeypatch.setattr(worker, "schedule", lambda *args: None)
    mid = _customer_msg(client)
    sid = _sug(client, mid)["id"]
    url = f"/api/suggestions/{sid}/unused-reason"
    assert client.post(url, json={"reason": "late"}).status_code == 409
    s = _adopt(client, sid, "不支持")
    assert not s["ai_ready"] and s["adoption"] == "unused" and s["missed"] is None
    assert client.post(url, json={"reason": "bad"}).status_code == 422
    assert client.post(url, json={"reason": "late"}).json()["unused_reason_by"] == "李四"
    assert _sug(client, mid)["unused_reason"] == "late"
    s = client.post(url, json={"reason": None}).json()
    assert s["unused_reason"] is s["unused_reason_by"] is None
    mid = _customer_msg(client, 2)
    worker.run(uuid.UUID(mid))
    sid = _sug(client, mid)["id"]
    s = _adopt(client, sid, "请提供截图")
    assert s["ai_ready"] and s["reply_kind"] == "ask" and s["adoption"]
    assert s["missed"] is _sug(client, mid)["candidate"] is None
    assert client.post(f"/api/suggestions/{sid}/unused-reason", json={"reason": "style"}).status_code == 409


@pytest.mark.parametrize("reason, age, kept", [("own", 0, False), ("rewritten", 5, True), ("transfer", 0, True)])
def test_same_meaning_and_replace_old_candidate(client, fake_llm, reason, age, kept):
    mid = _customer_msg(client)
    sid = uuid.UUID(_sug(client, mid)["id"])
    _adopt(client, str(sid), "收到")
    with db.SessionLocal() as session:
        s = session.get(Suggestion, sid)
        s.missed = reason
        s.missed_by = "李四"
        s.missed_at = datetime.now(timezone.utc) - timedelta(minutes=age)
        session.add(KnowledgeCandidate(status=C.NOT_GENERAL, suggestion_id=sid, customer_reply="收到"))
        session.commit()
    fake_llm.results[reflow.Judgement].same_meaning = True
    _adopt(client, str(sid), "请清空本机的浏览数据")
    with db.SessionLocal() as session:
        s = session.get(Suggestion, sid)
        assert s.same_meaning and reflow.adopted(s)
        assert s.candidate.customer_reply == s.final_content and s.candidate.status == C.PROPOSED
        assert s.missed == (reason if kept else None)
        if not kept:
            assert s.missed_at is s.missed_by is None


def test_backfill(client):
    with db.SessionLocal() as session:
        assert any(i["name"] == "ix_suggestions_reply_kind" for i in inspect(session.bind).get_indexes("suggestions"))
        session.delete(session.get(SyncCursor, reply_kind.BACKFILL_KEY))
        c = conversation(session)
        now = datetime.now(timezone.utc)
        ids = [question(session, c, st, reply=now, handled_by="老李", final_content=text, content=ai,
                        missed=miss, missed_at=now, missed_by="老李", adoption="unused", adoption_score=0).id
               for st, text, ai, miss in [(S.EDITED, "@张工 稍等", "建议", "own"),
                                          (S.ADOPTED, "收到", None, "transfer"), (S.EDITED, "请发截图", "建议", "own"),
                                          (S.EDITED, "不支持", "", "rewritten"), (S.EDITED, "支持", "建议", "own"),
                                          (S.ANSWERED, "收到", None, "own")]]
        session.commit()
        assert reply_kind.backfill_once(session) == 5
        assert reply_kind.backfill_once(session) == 0
        session.expire_all()
        hold, ack, ask, late, answer, direct = [session.get(Suggestion, sid) for sid in ids]
        assert hold.ack_content == hold.final_content and hold.acked_at == hold.handled_at and hold.acked_by == "老李"
        assert hold.adoption is hold.adoption_score is hold.missed is hold.missed_at is hold.missed_by is None
        assert ack.missed == "transfer" and not ack.ai_ready and ack.adoption is None
        assert ask.reply_kind == "ask" and ask.missed is None and ask.adoption == "unused"
        assert not late.ai_ready and not late.missed and answer.ai_ready and answer.missed == "own"
        assert direct.reply_kind is None and direct.missed == "own"


def test_skip_old_non_answers(client, fake_embedding):
    with db.SessionLocal() as session:
        c = conversation(session)
        for i, text in enumerate(["收到", "稍等", "请发截图"] * 6 + ["不支持"]):
            s = question(session, c, S.EDITED, final_content=text, question="导出报表怎么办")
            if i < 18:
                assert not similar.index_reply(session, s)
            session.add(QaEntry(source="reply", suggestion_id=s.id, question=s.question, answer=text,
                                model=similar.settings.embedding_model, embedding=[1.0, i * 0.01]))
        session.commit()
        matches = similar._nearest(session, [1.0, 0.0], "reply", set(), 1, 0.5)
        assert [e.answer for e, _ in matches] == ["不支持"]
        assert len(session.scalars(select(QaEntry)).all()) == 19


def test_old_schema_adds_columns_and_index():
    # 造早期表，确保不仅全新安装有列，旧库启动也能补齐；第二次应无变化。
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE suggestions (id CHAR(32) PRIMARY KEY, created_at DATETIME, updated_at DATETIME)")
    db.Base.metadata.create_all(engine)
    db._add_missing_columns(engine)
    db._add_missing_columns(engine)
    inspector = inspect(engine)
    columns = {col["name"] for col in inspector.get_columns("suggestions") if col["nullable"]}
    assert {"reply_kind", "ai_ready", "ack_content", "acked_at", "acked_by", "waived_at", "waived_by", "same_meaning",
            "short_reply", "unused_reason", "unused_reason_by"} <= columns
    assert "ix_suggestions_reply_kind" in {i["name"] for i in inspector.get_indexes("suggestions")}
    assert "blind_reviews" in inspector.get_table_names()
    engine.dispose()


def test_latest_and_expiration(client):
    now = datetime.now(timezone.utc)
    with db.SessionLocal() as session:
        c = conversation(session, start=now - timedelta(days=2))
        rows = [question(session, c, S.EDITED, when=c.opened_at, reply_kind="ack", acked_at=now - delta)
                for delta in (timedelta(hours=24), timedelta(hours=1), timedelta(minutes=5))]
        session.commit()
        assert followup.awaiting(rows[0], now)
        assert not followup.awaiting(rows[0], now + timedelta(seconds=1))
        assert followup.latest(session, c.channel, c.group_id) == rows[2]


def test_delayed_reflow_waits_for_actual_send(ws):
    mid = _customer_msg(ws)
    sid = _sug(ws, mid)["id"]
    _adopt(ws, sid, "收到")
    body = dict(channel="wecom", group_id="wrA", suggestion_id=sid)
    r = ws.post("/api/conversations/send", json={**body, "content": "不支持"})
    assert r.status_code == 201 and r.json()["suggestion_id"] == sid
    reflow.after_reply(uuid.UUID(sid))
    assert _sug(ws, mid)["candidate"] is None
    task = ws.post("/api/agent/claim", headers=AUTH, json={"agent_id": "pc1"}).json()["task"]
    ws.post(f"/api/agent/tasks/{task['id']}/result", headers=AUTH, json={"agent_id": "pc1", "ok": True})
    assert _sug(ws, mid)["candidate"] is not None


def test_old_ack_cannot_replace_manual_answer(ws):
    mid = _customer_msg(ws)
    sid = _sug(ws, mid)["id"]
    body = dict(channel="wecom", group_id="wrA", suggestion_id=sid, content="收到")
    tid = ws.post("/api/conversations/send", json=body).json()["id"]
    ws.post("/api/agent/claim", headers=AUTH, json={"agent_id": "pc1"})
    _adopt(ws, sid, "不支持")
    ws.post(f"/api/agent/tasks/{tid}/result", headers=AUTH, json={"agent_id": "pc1", "ok": True})
    with db.SessionLocal() as session:
        task = session.get(SendTask, uuid.UUID(tid))
        task.content = "收到啦"
        send_queue.sync_edited_reply(session, task, "收到")
        send_queue._after_recall(session, task)
        session.commit()
    s = _sug(ws, mid)
    assert s["ack_content"] == "收到啦" and s["final_content"] == "不支持"
    assert s["send_status"] is None and s["status"] == "edited" and s["delivery"] == "manual"
