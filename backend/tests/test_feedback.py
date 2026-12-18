"""和 AI 对话润色、无需回复判断、采纳统计、候选知识回流、相似历史问答。"""

import math
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.ai import embedding, reflow
from app.ai.llm import LLMError, SuggestionDraft
from app.config import settings
from app.main import app

CUSTOMER = "wmAbCdEfGhIjKlMnOpQrStUvWxYz012345"
N = 0


def _msg(client, content="报表导出一直转圈怎么办？", group="wrA", name="某银行-有数项目群"):
    global N
    N += 1
    r = client.post("/api/messages", json={
        "channel": "wecom", "external_id": f"e{N}", "group_id": group, "group_name": name,
        "is_external_group": True, "sender_id": CUSTOMER, "content": content,
        "sent_at": datetime(2026, 11, 27, 2, N % 60, tzinfo=timezone.utc).isoformat(),
    })
    assert r.status_code == 201
    return r.json()["id"]


def _sug(client, message_id, group="wrA"):
    items = client.get("/api/conversation", params={"channel": "wecom", "group_id": group}).json()["items"]
    return next(i["suggestion"] for i in items if i["message"]["id"] == message_id)


def _adopt(client, sid, content, via_chat=False):
    r = client.post(f"/api/suggestions/{sid}/adopt", json={"content": content, "via_chat": via_chat})
    assert r.status_code == 200, r.text
    return r.json()["suggestion"]


def support(client, name, username):
    """新建一个技术支持并登录。"""
    r = client.post("/api/staff", json={"name": name, "username": username, "password": "secret-123", "role": "support"})
    assert r.status_code == 201, r.text
    c = TestClient(app)
    c.staff_id = r.json()["id"]
    assert c.post("/api/auth/login", json={"username": username, "password": "secret-123"}).status_code == 200
    return c


@pytest.fixture()
def wangwu(client):
    """第二个技术支持「王五」，负责测试里的几个群，审核李四（client 登录的管理员）回复后整理的知识。"""
    import uuid as _uuid

    from app import db
    from app.models import Channel, GroupOwner

    c = support(client, "王五", "ww")
    with db.SessionLocal() as session:
        for g in ("wrA", "wrB", "wrC", "wrBD"):
            session.add(GroupOwner(channel=Channel.WECOM, group_id=g, owner_id=_uuid.UUID(c.staff_id)))
        session.commit()
    return c


def test_classify():
    ai = "您好，请先清理浏览器缓存再重新导出。"
    assert reflow.classify(ai, "您好，请先清理浏览器缓存再重新导出") == ("exact", 1.0)  # 只差标点
    assert reflow.classify(ai, "您好，请先清理浏览器缓存后再重新导出。")[0] == "minor"
    assert reflow.classify(ai, "您好，导出转圈一般是数据量大，请改成后台导出，导出完成后会通知您下载。")[0] in ("major", "unused")
    assert reflow.classify(ai, "麻烦发一下报表名称，我们查一下日志")[0] == "unused"
    assert reflow.classify(None, "随便写的")[0] == "unused"


def test_no_reply_auto_dismissed_and_reopen(client, fake_llm):
    fake_llm.draft_result = SuggestionDraft(needs_reply=False, can_answer=True, confidence="high", reply="不客气～",
                                            reason="客户在致谢", references=[])
    mid = _msg(client, "好的，谢谢")
    s = _sug(client, mid)
    assert s["status"] == "dismissed" and s["auto_dismissed"] and s["handled_by"] is None
    groups = client.get("/api/groups", params={"view": "todo"}).json()
    assert groups == []
    assert s["knowledge_note"] == "没配置售后数字人知识库"
    r = client.post(f"/api/suggestions/{s['id']}/reopen")
    assert r.status_code == 200 and r.json()["status"] == "ready" and r.json()["reopened_by"] == "李四"
    assert client.post(f"/api/suggestions/{s['id']}/reopen").status_code == 409


def test_no_reply_with_mention_only_hinted(client, fake_llm):
    fake_llm.draft_result = SuggestionDraft(needs_reply=False, can_answer=True, confidence="high", reply="收到",
                                            reason="同步进度", references=[])
    mid = _msg(client, "@李四 今天迁移了 5T 数据，下周继续")
    s = _sug(client, mid)
    assert s["status"] == "ready" and s["needs_reply"] is False and not s["auto_dismissed"]


def test_resume_generating_after_restart(client, fake_llm, monkeypatch):
    import uuid
    from datetime import timedelta

    from app import db
    from app.ai import worker
    from app.models import Message

    pending = []
    monkeypatch.setattr(worker, "submit", lambda fn, *args: pending.append((fn, args)))
    fresh, old = _msg(client), _msg(client, "很久以前的问题")
    assert len(pending) == 2  # 重启前排了队、还没生成，任务随进程丢了
    with db.SessionLocal() as session:
        session.get(Message, uuid.UUID(fresh)).sent_at = datetime.now(timezone.utc) - timedelta(minutes=5)
        session.get(Message, uuid.UUID(old)).sent_at = datetime(2020, 1, 1, tzinfo=timezone.utc)
        session.commit()
    monkeypatch.setattr(settings, "ai_suggest_max_age_minutes", 120)
    monkeypatch.setattr(worker, "submit", lambda fn, *args: fn(*args))
    assert worker.resume_pending() == 1
    assert _sug(client, fresh)["status"] == "ready"
    s = _sug(client, old)
    assert s["status"] == "failed" and "重新生成" in s["error"]


def test_no_reply_long_question_only_hinted(client, fake_llm):
    fake_llm.draft_result = SuggestionDraft(needs_reply=False, can_answer=False, confidence="low", reply="收到",
                                            reason="像是闲聊", references=[])
    mid = _msg(client, "你们那边今天是不是有人在处理我们的升级？")
    s = _sug(client, mid)
    assert s["status"] == "ready" and s["needs_reply"] is False and not s["auto_dismissed"]


def test_small_talk_note(client, fake_llm, monkeypatch):
    monkeypatch.setattr(settings, "knowledge_mcp_url", "http://mcp.test/messages")
    mid = _msg(client, "收到")
    assert _sug(client, mid)["knowledge_note"] == "寒暄、确认类消息，没查知识库"


def test_chat_refine_then_send(client, fake_llm):
    mid = _msg(client)
    sid = _sug(client, mid)["id"]
    r = client.post(f"/api/suggestions/{sid}/chat", json={"content": "让他清缓存，不行再发日志"})
    assert r.status_code == 200
    turns = r.json()
    assert [t["role"] for t in turns] == ["staff", "ai"] and turns[1]["content"].startswith("您好")
    assert turns[0]["operator"] == "李四"
    schema, prompt = fake_llm.generated[-1]
    assert "让他清缓存" in prompt and "报表导出一直转圈" in prompt and "<ai_first_draft>" in prompt
    # 第二轮带上前面的对话
    fake_llm.results[type(fake_llm.results[schema])] = schema(reply="您好，请先清理缓存；还不行的话麻烦发一下日志。")
    turns = client.post(f"/api/suggestions/{sid}/chat", json={"content": "加上发日志"}).json()
    assert len(turns) == 4 and "让他清缓存" in fake_llm.generated[-1][1]
    assert client.get(f"/api/suggestions/{sid}/chat").json() == turns

    sug = _adopt(client, sid, turns[-1]["content"], via_chat=True)
    assert sug["status"] == "edited" and sug["via_chat"] is True and sug["adoption"] in ("major", "minor")
    assert client.post(f"/api/suggestions/{sid}/chat", json={"content": "再改改"}).status_code == 409


def test_chat_failure_keeps_nothing(client, fake_llm):
    mid = _msg(client)
    sid = _sug(client, mid)["id"]
    fake_llm.error = LLMError("超时")
    r = client.post(f"/api/suggestions/{sid}/chat", json={"content": "说一下"})
    assert r.status_code == 502 and "超时" in r.json()["detail"]
    fake_llm.error = None
    assert client.get(f"/api/suggestions/{sid}/chat").json() == []


def test_via_chat_needs_real_chat(client, fake_llm):
    mid = _msg(client)
    sid = _sug(client, mid)["id"]
    assert _adopt(client, sid, "自己写的回复", via_chat=True)["via_chat"] is False


def test_exact_adoption_not_reflowed(client, fake_llm):
    mid = _msg(client)
    s = _sug(client, mid)
    sug = _adopt(client, s["id"], s["content"])
    assert sug["adoption"] == "exact"
    assert not any(schema is reflow.Judgement for schema, _ in fake_llm.generated)
    assert _sug(client, mid)["candidate"] is None


def _edited_reply(client, content="报表导出一直转圈怎么办？"):
    mid = _msg(client, content)
    sid = _sug(client, mid)["id"]
    _adopt(client, sid, "您好，导出转圈一般是数据量大，请在导出设置里改成后台导出，完成后会在消息中心通知您。")
    cand = _sug(client, mid)["candidate"]
    assert cand and cand["status"] == "proposed"
    return mid, cand["id"]


def test_reflow_confirm_review_and_cards(client, fake_llm, wangwu, monkeypatch):
    monkeypatch.setattr(settings, "cards_sync_token", "sync-secret")
    sync = {"Authorization": "Bearer sync-secret"}
    mid, cid = _edited_reply(client)
    _, prompt = next((s, p) for s, p in fake_llm.generated if s is reflow.Judgement)
    assert "<actual_reply" in prompt and "后台导出" in prompt

    mine = client.get("/api/candidates/counts").json()
    assert mine["mine"] == 1 and mine["pending"] == 0
    listed = client.get("/api/candidates", params={"view": "proposed"}).json()
    assert listed[0]["customer_reply"].startswith("您好，导出转圈") and listed[0]["message_id"] == mid
    assert listed[0]["customer_question"] == "报表导出一直转圈怎么办？" and listed[0]["group_id"] == "wrA"

    # 答案不能清空；回复的人确认时可以改答案
    assert client.post(f"/api/candidates/{cid}/confirm", json={"answer": " "}).status_code == 422
    r = client.post(f"/api/candidates/{cid}/confirm", json={"answer": "改成后台导出，完成后到消息中心下载。"})
    assert r.status_code == 200 and r.json()["status"] == "pending" and r.json()["updated_by"] == "李四"
    assert wangwu.get("/api/candidates/counts").json()["pending"] == 1
    assert client.get("/api/candidates/counts").json()["pending"] == 0  # 分给了王五，管理员不算等我审核

    # 知识分给来源群的负责人（王五）审核；别的技术支持看不到、也不能审
    zhaoliu = support(client, "赵六", "zl")
    assert zhaoliu.get("/api/candidates", params={"view": "pending"}).json() == []
    assert zhaoliu.post(f"/api/candidates/{cid}/approve", json={}).status_code == 403
    assert wangwu.get("/api/candidates", params={"view": "pending"}).json()[0]["assignee"] == "王五"
    r = wangwu.post(f"/api/candidates/{cid}/approve", json={"branch": "通用"})
    out = r.json()
    assert r.status_code == 200 and out["status"] == "approved" and out["reviewer"] == "王五"
    assert out["card_id"].startswith("bi-verified-wb-")

    # 同步脚本凭口令取卡，不用登录
    assert TestClient(app).get("/api/digital-human/cards").status_code == 401
    cards = TestClient(app).get("/api/digital-human/cards", headers=sync).json()
    assert cards["unsynced"] == 1
    card = cards["cards"][0]
    required = ["card_id", "product", "module", "kind", "title", "question", "phrasings", "answer", "internal_note",
                "not_applicable", "must_not", "sources", "deprecate_docs", "versions", "visibility", "gaps", "status",
                "confidence", "author", "reviewer", "created", "review_by"]
    assert all(k in card for k in required)
    assert card["status"] == "confirmed" and card["reviewer"] == "王五" and card["author"] == "李四"
    assert card["answer"] == "改成后台导出，完成后到消息中心下载。" and card["sources"]

    r = client.post("/api/digital-human/cards/synced", headers=sync,
                    json={"version": "v0.1.1.wb1", "card_ids": [card["card_id"]]})
    assert r.json()["unsynced"] == 0
    wangwu.post(f"/api/candidates/{cid}/retire", json={"note": "版本变了"})
    cards = client.get("/api/digital-human/cards", headers=sync).json()
    assert cards["unsynced"] == 1 and cards["cards"][0]["status"] == "retired"


def test_zhishu_knowledge_not_written_to_cards(client, fake_llm, wangwu, monkeypatch):
    monkeypatch.setattr(settings, "cards_sync_token", "sync-secret")
    _, cid = _edited_reply(client)
    client.post(f"/api/candidates/{cid}/confirm", json={"branch": "知数"})
    out = wangwu.post(f"/api/candidates/{cid}/approve", json={}).json()
    assert out["status"] == "approved" and out["card_id"] is None
    cards = client.get("/api/digital-human/cards", headers={"Authorization": "Bearer sync-secret"}).json()
    assert cards == {"cards": [], "unsynced": 0}


def test_cards_sync_needs_token(client):
    assert client.get("/api/digital-human/cards").status_code == 403  # 没配口令时不开放


def test_decline_and_not_general(client, fake_llm):
    _, cid = _edited_reply(client)
    assert client.post(f"/api/candidates/{cid}/decline").json()["status"] == "declined"
    fake_llm.results[reflow.Judgement] = reflow.Judgement(general=False, reason="只针对这个客户的任务")
    mid = _msg(client, "我们那个同步任务帮忙重启下")
    _adopt(client, _sug(client, mid)["id"], "已经帮您重启了")
    cand = _sug(client, mid)["candidate"]
    assert cand["status"] == "not_general"
    skipped = client.get("/api/candidates", params={"view": "skipped"}).json()
    assert {c["status"] for c in skipped} == {"declined", "not_general"}
    # AI 判断不收录的可以改为收录
    r = client.post(f"/api/candidates/{cand['id']}/confirm",
                    json={"question": "同步任务怎么重启", "answer": "在任务列表里点重启"})
    assert r.json()["status"] == "pending"


class FakeEmbedding:
    """按字符计数的假向量：字差不多的句子相似度高。"""

    def __init__(self):
        self.calls = 0

    def embed(self, texts):
        self.calls += 1
        out = []
        for t in texts:
            v = [0.0] * 64
            for ch in t:
                if not ch.isspace():
                    v[ord(ch) % 64] += 1
            n = math.sqrt(sum(x * x for x in v)) or 1
            out.append([x / n for x in v])
        return out


@pytest.fixture()
def fake_embedding(monkeypatch):
    fake = FakeEmbedding()
    monkeypatch.setattr(embedding, "_client", fake)
    monkeypatch.setattr(settings, "similar_qa_min_score", 0.8)
    return fake


def test_similar_history_and_workbench_knowledge(client, fake_llm, fake_embedding, wangwu, monkeypatch):
    # 本用例按一条消息一张建议测相似问答，不测一轮合并。
    monkeypatch.setattr(settings, "ai_round_window_minutes", 0)
    _, cid = _edited_reply(client, content="报表导出一直转圈怎么办？")
    # 别的群里同样的问题：带上历史回复
    mid = _msg(client, "报表导出一直在转圈怎么办", group="wrB", name="某券商-有数群")
    prompt = fake_llm.calls[-1][1]
    assert "<similar_qa>" in prompt and "[H1] 历史回复" in prompt and "后台导出" in prompt
    s = _sug(client, mid, group="wrB")
    h = next(k for k in s["knowledge"] if k["kind"] == "history")
    assert h["author"] == "李四" and h["group_name"] == "某银行-有数项目群" and h["score"] >= 0.8

    # 审核通过后，工作台知识排在前面
    client.post(f"/api/candidates/{cid}/confirm", json={})
    wangwu.post(f"/api/candidates/{cid}/approve", json={})
    fake_llm.draft_result = SuggestionDraft(can_answer=True, confidence="high", reply="改成后台导出即可。", reason="工作台知识",
                                            references=["W1"])
    mid = _msg(client, "报表导出总是转圈怎么办", group="wrC", name="某保险-有数群")
    prompt = fake_llm.calls[-1][1]
    assert "[W1] 工作台知识｜有数｜技术支持已审核" in prompt
    assert "[H1]" not in prompt  # 整理成工作台知识的那条回复不再重复给
    s = _sug(client, mid, group="wrC")
    assert [k["ref"] for k in s["knowledge"] if k["cited"]] == ["W1"]

    # 寒暄不查
    calls = fake_embedding.calls
    _msg(client, "好的", group="wrC")
    assert fake_embedding.calls == calls


def test_similar_failure_still_suggests(client, fake_llm, monkeypatch):
    class Broken:
        def embed(self, texts):
            raise embedding.EmbeddingError("连不上")

    monkeypatch.setattr(embedding, "_client", Broken())
    mid = _msg(client)
    s = _sug(client, mid)
    assert s["status"] == "ready" and "相似历史问答没查成" in s["knowledge_error"]


def test_adoption_stats(client, fake_llm, wangwu):
    s1 = _sug(client, _msg(client))
    _adopt(client, s1["id"], s1["content"])
    s2 = _sug(client, _msg(client))
    # 王五是群负责人，已在处理，不能重复转给他。
    r = client.post("/api/conversations/assign", json={"channel": "wecom", "group_id": "wrA", "staff_id": wangwu.staff_id})
    assert r.status_code == 409 and "已经在处理" in r.json()["detail"]
    _adopt(wangwu, s2["id"], "完全自己写的另一段回复内容")
    s3 = _sug(client, _msg(client))
    # 王五把会话转给同事求助：还没回复的这条记为王五那边 AI 没答上
    me = client.get("/api/auth/me").json()["id"]
    r = wangwu.post("/api/conversations/assign", json={"channel": "wecom", "group_id": "wrA", "staff_id": me})
    assert r.status_code == 200, r.text
    assert client.post(f"/api/suggestions/{s3['id']}/dismiss", json={}).status_code == 200
    fake_llm.draft_result = SuggestionDraft(needs_reply=False, can_answer=True, confidence="high", reply="不客气",
                                            reason="致谢", references=[])
    _msg(client, "谢谢")
    week = client.get("/api/stats/adoption", params={"weeks": 2}).json()["weeks"][0]
    people = {p["operator"]: p for p in week["people"]}
    assert people["李四"]["exact"] == 1 and people["李四"]["replied"] == 1
    assert people["王五"]["unused"] == 1 and people["王五"]["missed"] == 1  # 转给同事后标为无需回复的那一轮不计入
    assert people["李四"]["missed"] == 0
    assert people["AI"]["dismissed"] == 1
    assert week["total"]["replied"] == 2 and week["total"]["exact"] == 1


def _gaps(client, view="todo"):
    r = client.get("/api/gaps", params={"view": view})
    assert r.status_code == 200, r.text
    return r.json()


def test_ai_missed_goes_to_gaps(client, fake_llm, wangwu):
    """大改、没用 AI 建议自己写的记为 AI 没答上，进待补知识；原样采纳、小改的不算。"""
    ai = "您好，请清理浏览器缓存后重试。"
    exact = _sug(client, _msg(client, "导出按钮点了没反应"))
    assert _adopt(client, exact["id"], exact["content"])["missed"] is None
    minor = _sug(client, _msg(client, "导出按钮还是没反应"))
    assert _adopt(client, minor["id"], ai[:-1] + "，再试一次。")["missed"] is None
    own_mid = _msg(client, "报表导出一直转圈怎么办？")
    own = _adopt(client, _sug(client, own_mid)["id"], "您好，导出转圈一般是数据量大，请在导出设置里改成后台导出。")
    assert own["missed"] == "own" and own["missed_by"] == "李四" and own["missed_at"]
    rw_mid = _msg(client, "怎么清缓存")
    rw = _adopt(client, _sug(client, rw_mid)["id"], "您好，请按 Ctrl+Shift+Delete 清理浏览器缓存后再刷新页面重试。")
    assert rw["adoption"] == "major" and rw["missed"] == "rewritten"

    gaps = _gaps(client)
    assert gaps["counts"] == {"todo": 2, "filled": 0, "skipped": 0}
    first = gaps["items"][1]  # 最近的在前
    assert first["message_id"] == own_mid and first["customer_text"] == "报表导出一直转圈怎么办？"
    assert first["final_content"].startswith("您好，导出转圈") and first["ai_suggestion"] == ai
    assert first["candidate"]["status"] == "proposed" and first["state"] == "todo"
    assert first["knowledge_found"] == 0 and first["group_name"] == "某银行-有数项目群"

    # 整理成的知识审核通过：已补上；回复的人觉得不用沉淀：不用补
    cid = first["candidate"]["id"]
    client.post(f"/api/candidates/{cid}/confirm", json={})
    assert wangwu.post(f"/api/candidates/{cid}/approve", json={}).status_code == 200
    client.post(f"/api/candidates/{_sug(client, rw_mid)['candidate']['id']}/decline")
    assert _gaps(client)["counts"] == {"todo": 0, "filled": 1, "skipped": 1}
    assert [g["message_id"] for g in _gaps(client, "filled")["items"]] == [own_mid]
    assert len(_gaps(client, "all")["items"]) == 2


def test_transfer_marks_open_rounds_missed(client, fake_llm, wangwu):
    """转给同事求助时，还没回复的几轮记为 AI 没答上；分给还没人处理的会话不算。同事原样用了建议也照样整理知识。"""
    sid = _sug(client, _msg(client, group="wrWait"), group="wrWait")["id"]
    body = {"channel": "wecom", "group_id": "wrWait"}
    assert client.post("/api/conversations/assign", json={**body, "staff_id": wangwu.staff_id}).status_code == 200
    s = next(i["suggestion"] for i in client.get("/api/conversation", params=body).json()["items"]
             if i["suggestion"] and i["suggestion"]["id"] == sid)
    assert s["missed"] is None  # 管理员分给王五：不是求助
    me = client.get("/api/auth/me").json()["id"]
    assert wangwu.post("/api/conversations/assign", json={**body, "staff_id": me}).status_code == 200
    gaps = _gaps(client)["items"]
    assert [(g["suggestion_id"], g["missed"], g["missed_by"], g["status"]) for g in gaps] == [(sid, "transfer", "王五", "ready")]
    # 同事回复：原样用了 AI 建议，也照样整理成候选知识
    out = _adopt(client, sid, gaps[0]["ai_suggestion"])
    assert out["adoption"] == "exact" and out["missed"] == "transfer" and out["missed_by"] == "王五"
    assert _gaps(client)["items"][0]["candidate"]["status"] == "proposed"


def test_zhongtai_knowledge_not_written_to_cards(client, fake_llm, wangwu, monkeypatch):
    monkeypatch.setattr(settings, "cards_sync_token", "sync-secret")
    _, cid = _edited_reply(client)
    client.post(f"/api/candidates/{cid}/confirm", json={"branch": "数据中台"})
    out = wangwu.post(f"/api/candidates/{cid}/approve", json={}).json()
    assert out["status"] == "approved" and out["branch"] == "数据中台" and out["card_id"] is None
    cards = client.get("/api/digital-human/cards", headers={"Authorization": "Bearer sync-secret"}).json()
    assert cards == {"cards": [], "unsynced": 0}


def test_judgement_branch_zhongtai():
    from app.ai.reflow import Judgement

    assert Judgement(general=True, reason="", branch="数据中台").branch == "数据中台"
    assert Judgement(general=True, reason="", branch="中台").branch == "数据中台"
    assert Judgement(general=True, reason="", branch="BD").branch == "数据中台"
    assert Judgement(general=True, reason="", branch="有数 BI").branch == "有数"


def test_similar_branch_filter():
    from app.ai import similar

    assert similar.branch_of(["ed"]) == "数据中台" and similar.branch_of(["bi", "zs"]) is None
    assert similar.allowed_branches(["ed"]) == {"数据中台"}
    assert similar.allowed_branches(["bi"]) == {"有数", "知数"}
    assert similar.allowed_branches(["bi", "zs", "ed"]) is None and similar.allowed_branches([]) is None


def test_similar_skips_other_product(client, fake_llm, fake_embedding, monkeypatch):
    """中台群发出的回复，不拿去给有数群的同类问题参考。"""
    monkeypatch.setattr(settings, "ai_round_window_minutes", 0)
    mid = _msg(client, "报表导出一直转圈怎么办？", group="wrBD", name="某银行-BD-支持")
    _adopt(client, _sug(client, mid, group="wrBD")["id"], "您好，导出转圈一般是数据量大，请改成后台导出。")
    _msg(client, "报表导出一直在转圈怎么办", group="wrBI", name="某券商-BI-支持")
    assert "[H1]" not in fake_llm.calls[-1][1]
    _msg(client, "报表导出一直在转圈怎么办", group="wrBD2", name="某保险-BD-支持")
    assert "[H1]" in fake_llm.calls[-1][1]


def test_import_candidates(client, fake_llm, tmp_path, monkeypatch):
    import json

    from app import db, import_candidates
    from app.models import KnowledgeCandidate

    mid = _msg(client, "抽数任务能批量改来源吗", group="wrBD", name="某银行-BD-支持")
    sid = _sug(client, mid, group="wrBD")["id"]
    path = tmp_path / "drafts.jsonl"
    path.write_text("\n".join([
        json.dumps({"suggestion_id": sid, "question": "抽数任务能批量改来源吗？", "answer": "不支持批量修改。",
                    "branch": "中台", "kind": "not_supported", "author": "客服号"}, ensure_ascii=False),
        json.dumps({"suggestion_id": sid, "question": "重复的一条", "answer": "x"}, ensure_ascii=False),
        json.dumps({"suggestion_id": "00000000-0000-0000-0000-000000000000", "question": "q", "answer": "a"}),
        json.dumps({"suggestion_id": sid, "question": "", "answer": "a"}),
    ]), encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["x", str(path)])
    import_candidates.main()
    with db.SessionLocal() as session:
        rows = session.query(KnowledgeCandidate).all()
    assert len(rows) == 1 and rows[0].branch == "数据中台" and rows[0].status.value == "pending"
    assert rows[0].confirmed_by == "真实回复复盘"
    listed = client.get("/api/candidates", params={"view": "pending"}).json()
    assert [c["question"] for c in listed] == ["抽数任务能批量改来源吗？"]
