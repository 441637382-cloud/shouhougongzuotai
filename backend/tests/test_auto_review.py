"""候选知识分级审核：检查没问题、客户没再追问的自动收录；拿不准的转人工；被同事纠正的自动下架。"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app import db, sensitive
from app.ai import auto_review, reflow
from app.ai.auto_review import Assessment, Correction, Duplicate, Followup
from app.ai.llm import LLMError
from app.config import settings
from app.models import CandidateStatus, KnowledgeCandidate, Suggestion

from .test_feedback import FakeEmbedding, _adopt, _msg, _sug, support, wangwu  # noqa: F401  wangwu 是 fixture

CLEAN = Assessment(customer_specific=False, sensitive=False, messy=False, confidence="high", relation="none",
                   reason="通用的导出做法")
REPLY = "您好，导出转圈一般是数据量大，请在导出设置里改成后台导出，完成后会在消息中心通知您。"


@pytest.fixture()
def auto(client, fake_llm, monkeypatch):
    monkeypatch.setattr(settings, "auto_review_enabled", True)
    fake_llm.results[Assessment] = CLEAN
    fake_llm.results[Followup] = Followup(verdict="resolved", reason="客户说好了")
    fake_llm.results[Correction] = Correction(contradicts=True, reason="后台导出已经改到了任务中心")
    fake_llm.results[Duplicate] = Duplicate(duplicate="", reason="")
    return fake_llm


def _reply(client, content="报表导出一直转圈怎么办？", reply=REPLY):
    mid = _msg(client, content)
    sid = _sug(client, mid)["id"]
    _adopt(client, sid, reply)
    cand = _sug(client, mid)["candidate"]
    assert cand is not None
    return mid, sid, cand


def _cand(cid) -> KnowledgeCandidate:
    with db.SessionLocal() as session:
        return session.get(KnowledgeCandidate, uuid.UUID(str(cid)))


def _expire(cid):
    """观察期提前到期。"""
    with db.SessionLocal() as session:
        session.get(KnowledgeCandidate, uuid.UUID(str(cid))).auto_due_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        session.commit()


def _customer_says(client, text, minutes=1):
    from .test_feedback import CUSTOMER

    r = client.post("/api/messages", json={
        "channel": "wecom", "external_id": f"after-{text}", "group_id": "wrA", "group_name": "某银行-有数项目群",
        "is_external_group": True, "sender_id": CUSTOMER, "content": text,
        "sent_at": (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat(),
    })
    assert r.status_code == 201


def test_clean_reply_observed_then_auto_approved(client, auto, monkeypatch):
    monkeypatch.setattr(settings, "cards_sync_token", "sync-secret")
    _, _, brief = _reply(client)
    assert brief["status"] == "proposed" and brief["auto_state"] == "observing" and brief["auto_due_at"]
    assert any(schema is Assessment for schema, _ in auto.generated)
    # 观察中的不用谁确认，不算进角标
    counts = client.get("/api/candidates/counts").json()
    assert counts["mine"] == 0 and counts["pending"] == 0 and counts["observing"] == 1

    assert auto_review.sweep() == {}  # 还没到期
    _expire(brief["id"])
    assert auto_review.sweep() == {"auto": 1}
    cand = _cand(brief["id"])
    assert cand.status == CandidateStatus.APPROVED and cand.auto_state == "auto"
    assert cand.reviewer == auto_review.AUTO_REVIEWER and cand.card_id.startswith("bi-verified-wb-")
    assert cand.auto_note.startswith("客户之后没再追问")
    assert not any(schema is Followup for schema, _ in auto.generated)  # 没有客户消息不用问模型
    assert client.get("/api/candidates/counts").json()["auto"] == 1

    card = client.get("/api/digital-human/cards", headers={"Authorization": "Bearer sync-secret"}).json()["cards"][0]
    assert card["status"] == "confirmed" and "自动收录" in card["sources"][0]["note"]


def test_customer_still_asking_goes_to_review(client, auto, wangwu):  # noqa: F811
    _, _, brief = _reply(client)
    auto.results[Followup] = Followup(verdict="unresolved", reason="客户说改了还是转圈")
    _customer_says(client, "改成后台导出了还是一直转圈")
    _expire(brief["id"])
    assert auto_review.sweep() == {"manual": 1}
    listed = client.get("/api/candidates", params={"view": "pending"}).json()
    assert listed[0]["auto_flags"] == ["still_asking"] and "还是转圈" in listed[0]["auto_note"]
    # 分给群负责人王五审核，别的技术支持不行
    assert support(client, "赵六", "zl").post(f"/api/candidates/{brief['id']}/approve", json={}).status_code == 403
    assert wangwu.get("/api/candidates/counts").json()["pending"] == 1
    out = wangwu.post(f"/api/candidates/{brief['id']}/approve", json={}).json()
    assert out["status"] == "approved" and out["reviewer"] == "王五"


def test_customer_question_after_30_messages_not_missed(client, auto):
    from .test_feedback import CUSTOMER  # noqa: F401

    _, _, brief = _reply(client)
    # 回复后同事在群里聊了 30 条，第 31 条客户才说还没解决
    for i in range(30):
        r = client.post("/api/messages", json={
            "channel": "wecom", "external_id": f"inner-{i}", "group_id": "wrA", "group_name": "某银行-有数项目群",
            "is_external_group": True, "sender_id": "pingtai-xiaofan", "sender_name": "平台-小帆", "content": f"内部同步 {i}",
            "sent_at": (datetime.now(timezone.utc) + timedelta(seconds=30 + i)).isoformat()})
        assert r.status_code == 201
    auto.results[Followup] = Followup(verdict="unresolved", reason="客户说还没解决")
    _customer_says(client, "原来的问题还没解决", minutes=2)
    _expire(brief["id"])
    assert auto_review.sweep() == {"manual": 1}
    assert any(schema is Followup for schema, _ in auto.generated)


def test_customer_thanks_approved(client, auto):
    _, _, brief = _reply(client)
    _customer_says(client, "好的，可以了，谢谢")
    _expire(brief["id"])
    assert auto_review.sweep() == {"auto": 1}
    assert _cand(brief["id"]).auto_note.startswith("客户确认解决了")


def test_flags_go_to_review(client, auto):
    auto.results[Assessment] = Assessment(customer_specific=True, sensitive=False, messy=True, confidence="low",
                                          relation="none", reason="用的是这个客户单独打的补丁")
    _, _, brief = _reply(client)
    cand = _cand(brief["id"])
    assert cand.status == CandidateStatus.PENDING and cand.auto_state == "manual"
    assert cand.auto_flags == ["customer_specific", "messy", "unsure"]
    assert "单独打的补丁" in cand.auto_note


def test_sensitive_found_by_pattern(client, auto):
    auto.results[reflow.Judgement] = reflow.Judgement(
        general=True, reason="", title="导出", question="报表导出一直转圈怎么办？",
        answer="请改成后台导出，有问题打 13812345678 或登录 10.12.3.4 查看日志。", branch="有数")
    _, _, brief = _reply(client)
    cand = _cand(brief["id"])
    assert cand.auto_flags == ["sensitive"] and "手机号" in cand.auto_note and "IP 地址" in cand.auto_note


def test_sensitive_patterns():
    assert sensitive.hits("升级到 V6.3.0.1 后再试") == []
    assert sensitive.hits("版本 7.2.0.12 已修复") == []
    assert sensitive.hits("连 192.168.1.20:8080 看看") == ["IP 地址"]
    assert sensitive.hits("联系 zhang.san@example.com") == ["邮箱"]
    assert sensitive.hits("账号 admin 密码：Abc12345") == ["密码或密钥"]
    assert sensitive.hits("@张三 你好，请清理缓存") == []


@pytest.fixture()
def fake_embedding(monkeypatch):
    from app.ai import embedding

    monkeypatch.setattr(embedding, "_client", FakeEmbedding())


def _approved_knowledge(client, auto) -> str:
    _, _, brief = _reply(client)
    _expire(brief["id"])
    auto_review.sweep()
    assert _cand(brief["id"]).status == CandidateStatus.APPROVED
    return brief["id"]


def test_duplicate_and_conflict(client, auto, fake_embedding):
    first = _approved_knowledge(client, auto)
    # 同一个问题又来一次，AI 判断和已收录的一样：不再收录
    auto.results[Assessment] = Assessment(customer_specific=False, sensitive=False, messy=False, confidence="high",
                                          relation="same", related="E1", reason="和已有知识一致")
    _, _, brief = _reply(client, "报表导出一直在转圈")
    _, prompt = [g for g in auto.generated if g[0] is Assessment][-1]
    assert "[E1]（工作台知识）" in prompt and "<existing_knowledge>" in prompt
    cand = _cand(brief["id"])
    assert cand.status == CandidateStatus.NOT_GENERAL and cand.auto_state == "duplicate"
    assert cand.auto_related["id"] == first and "重复" in cand.auto_note
    # 做法不一样：转人工，附上那条已有知识
    auto.results[Assessment] = Assessment(customer_specific=False, sensitive=False, messy=False, confidence="high",
                                          relation="conflict", related="E1", reason="新版本改到任务中心导出")
    _, _, brief = _reply(client, "报表导出老是转圈怎么办")
    out = next(c for c in client.get("/api/candidates", params={"view": "pending"}).json() if c["id"] == brief["id"])
    assert out["auto_flags"] == ["conflict"] and out["auto_related"]["relation"] == "conflict"


def test_corrected_knowledge_retired(client, auto, fake_embedding):
    cid = _approved_knowledge(client, auto)
    mid = _msg(client, "导出报表一直转圈圈")
    sid = _sug(client, mid)["id"]
    with db.SessionLocal() as session:  # 建议引用了那条自动收录的知识
        session.get(Suggestion, uuid.UUID(sid)).knowledge = [{"ref": "W1", "kind": "workbench", "branch": "有数", "title": "导出",
                                                   "source_id": cid, "snippet": "", "cited": True}]
        session.commit()
    _adopt(client, sid, "现在要到任务中心里导出，报表页的导出按钮已经下线了，导出完在任务中心下载。")
    cand = _cand(cid)
    assert cand.status == CandidateStatus.RETIRED and cand.updated_by == auto_review.AUTO_RETIRER
    assert "任务中心" in cand.review_note and "李四" in cand.review_note
    retired = client.get("/api/candidates", params={"view": "rejected"}).json()
    assert retired[0]["id"] == cid


def test_corrected_human_approved_kept(client, auto, fake_embedding, wangwu):  # noqa: F811
    auto.results[Assessment] = Assessment(customer_specific=True, sensitive=False, messy=False, confidence="high",
                                          reason="个案")
    _, _, brief = _reply(client)
    wangwu.post(f"/api/candidates/{brief['id']}/approve", json={})
    mid = _msg(client, "导出报表一直转圈圈")
    sid = _sug(client, mid)["id"]
    with db.SessionLocal() as session:
        session.get(Suggestion, uuid.UUID(sid)).knowledge = [{"ref": "W1", "kind": "workbench", "branch": "有数", "title": "导出",
                                                   "source_id": brief["id"], "snippet": "", "cited": True}]
        session.commit()
    _adopt(client, sid, "现在要到任务中心里导出，报表页的导出按钮已经下线了。")
    assert _cand(brief["id"]).status == CandidateStatus.APPROVED  # 同事审核过的不自动下架
    assert not any(schema is Correction for schema, _ in auto.generated)


def test_observing_edit_and_decline(client, auto):
    _, _, brief = _reply(client)
    r = client.post(f"/api/candidates/{brief['id']}/confirm", json={"answer": "改成后台导出，完成后到消息中心下载。"})
    # 改了答案：等着按改后的内容重新检查（之前那次检查只看过改前的）
    assert r.json()["status"] == "proposed" and r.json()["auto_state"] == "unchecked"
    assert r.json()["answer"] == "改成后台导出，完成后到消息中心下载。"
    assert client.post(f"/api/candidates/{brief['id']}/decline").json()["status"] == "declined"
    _expire(brief["id"])
    assert auto_review.sweep() == {}  # 不收录的不再自动收录


def test_observing_edit_rechecked_before_auto_approve(client, auto):
    _, _, brief = _reply(client)
    # 观察中改了答案，带上了客户的邮箱：不能沿用改前的检查结论自动收录
    client.post(f"/api/candidates/{brief['id']}/confirm",
                json={"answer": "改成后台导出，导出不了发邮件到 zhangsan@example-bank.com 找我。"})
    _expire(brief["id"])
    assert auto_review.sweep() == {"manual": 1}
    cand = _cand(brief["id"])
    assert cand.status == CandidateStatus.PENDING and cand.auto_flags == ["sensitive"]
    # 只是确认、内容没改：照旧观察
    _, _, other = _reply(client, "仪表板打不开怎么办？", "您好，请清一下浏览器缓存后再打开。")
    r = client.post(f"/api/candidates/{other['id']}/confirm", json={})
    assert r.json()["auto_state"] == "observing"


def test_check_failure_retried(client, auto):
    mid = _msg(client)
    sid = _sug(client, mid)["id"]

    real = auto.generate

    def flaky(system, prompt, schema):
        if schema is Assessment:
            raise LLMError("网关超时")
        return real(system, prompt, schema)

    auto.generate = flaky
    _adopt(client, sid, REPLY)
    cand = _sug(client, mid)["candidate"]
    assert cand["status"] == "proposed" and cand["auto_state"] == "unchecked"
    auto.generate = real
    assert auto_review.sweep() == {"observing": 1}


def test_backfill_old_candidates(client, auto, monkeypatch):
    monkeypatch.setattr(settings, "auto_review_enabled", False)  # 早期版本：等确认、等审核
    _, _, a = _reply(client)
    _, _, b = _reply(client, "报表导出很慢")
    client.post(f"/api/candidates/{b['id']}/confirm", json={})
    assert _cand(b["id"]).status == CandidateStatus.PENDING and _cand(a["id"]).auto_state is None
    monkeypatch.setattr(settings, "auto_review_enabled", True)
    monkeypatch.setattr(settings, "auto_review_observe_minutes", -1)  # 观察期已过
    assert auto_review.backfill(dry_run=True) == {"auto": 2}
    assert _cand(a["id"]).status == CandidateStatus.PROPOSED  # 只看结果，没改
    assert auto_review.backfill() == {"auto": 2}
    assert {_cand(a["id"]).status, _cand(b["id"]).status} == {CandidateStatus.APPROVED}
    assert auto_review.backfill() == {}  # 跑过的不重跑


def test_two_observing_same_question_only_one_kept(client, auto, fake_embedding):
    """两条同样的问题同时在观察，彼此看不到：后到期的那条收录前再查一次，重复的不收。"""
    _, _, a = _reply(client)
    _, _, b = _reply(client, "报表导出一直在转圈")
    assert _cand(a["id"]).auto_state == _cand(b["id"]).auto_state == "observing"
    _expire(a["id"])
    assert auto_review.sweep() == {"auto": 1}
    auto.results[Duplicate] = Duplicate(duplicate="E1", reason="同一个问题，答案一样")
    _expire(b["id"])
    assert auto_review.sweep() == {"duplicate": 1}
    cand = _cand(b["id"])
    assert cand.status == CandidateStatus.NOT_GENERAL and cand.auto_related["id"] == a["id"]
    assert "同一个问题" in cand.auto_note


def test_dedupe_existing(client, auto, fake_embedding):
    # 早期补跑时两条意思一样的都收录了（当时模型判断不重复）
    first = _approved_knowledge(client, auto)
    second = _approved_knowledge(client, auto)
    auto.results[Duplicate] = Duplicate(duplicate="E1", reason="同一个问题")
    assert len(auto_review.dedupe(dry_run=True)) == 2  # 只看结果时两条互相算重复
    assert _cand(first).status == _cand(second).status == CandidateStatus.APPROVED
    done = auto_review.dedupe()
    assert len(done) == 1
    states = {_cand(first).status, _cand(second).status}
    assert states == {CandidateStatus.APPROVED, CandidateStatus.RETIRED}


def _legacy(question, answer):
    with db.SessionLocal() as session:
        cand = KnowledgeCandidate(suggestion_id=None, status=CandidateStatus.PENDING, title=question, question=question,
                                  answer=answer, branch="有数", kind="how_to", reason="旧纠错卡导入；编号：c1",
                                  customer_question="", customer_reply="", confirmed_by=auto_review.LEGACY_SOURCE,
                                  auto_state="manual")
        session.add(cand)
        session.commit()
        return str(cand.id)


def test_archive_legacy_cards(client, auto, fake_embedding):
    known = _approved_knowledge(client, auto)
    clean = _legacy("仪表板怎么设置定时刷新？", "在仪表板设置里打开定时刷新，选好频率保存。")
    secret = _legacy("怎么连测试库？", "地址 10.12.3.4，密码: abc12345")
    dup = _legacy("报表导出一直转圈", "改成后台导出。")
    # 只有和导出转圈那条比时判重复
    def gen(system, prompt, schema):
        if schema is Duplicate:
            return (Duplicate(duplicate="E1", reason="同一个问题") if "报表导出一直转圈\n" in prompt
                    else Duplicate(duplicate="", reason="")), None
        return auto.results[schema], None
    auto.generate = gen
    assert auto_review.archive_legacy(dry_run=True)["archived"] == 1
    assert _cand(clean).status == CandidateStatus.PENDING
    done = auto_review.archive_legacy()
    assert (done["archived"], done["duplicate"], done["sensitive"]) == (1, 1, 1)
    c = _cand(clean)
    assert c.status == CandidateStatus.APPROVED and c.reviewer == auto_review.LEGACY_ARCHIVER and c.auto_state == "auto"
    assert c.card_id
    assert _cand(secret).status == CandidateStatus.PENDING
    assert _cand(dup).status == CandidateStatus.NOT_GENERAL and _cand(dup).auto_related["id"] == known


def test_startup_backfill_drops_retired_knowledge_vectors(client):
    """停用后删向量的后台任务没跑完就重启了：启动补录时删掉，检索不再把它当已审核的答案。"""
    from app.ai import similar
    from app.models import QaEntry

    with db.SessionLocal() as session:
        live = KnowledgeCandidate(status=CandidateStatus.APPROVED, title="导出", question="导出转圈", answer="后台导出")
        gone = KnowledgeCandidate(status=CandidateStatus.RETIRED, title="旧做法", question="导出转圈", answer="旧答案")
        session.add_all([live, gone])
        session.flush()
        for c in (live, gone):
            session.add(QaEntry(source="knowledge", candidate_id=c.id, question=c.question, answer=c.answer,
                                model=settings.embedding_model))
        session.commit()
        live_id = live.id
    similar.backfill()
    with db.SessionLocal() as session:
        assert [e.candidate_id for e in session.scalars(select(QaEntry))] == [live_id]


def test_startup_backfill_reads_past_short_replies(client, monkeypatch):
    """500 条较新的「收到」不存向量，也不能把更早的有效问答一直挡在外面；短句不调模型，重复跑不重复存。"""
    from datetime import datetime, timedelta, timezone

    from app import db
    from app.ai import embedding, similar
    from app.models import Channel, Message, QaEntry, Suggestion, SuggestionStatus
    from tests.test_feedback import FakeEmbedding

    fake = FakeEmbedding()
    monkeypatch.setattr(embedding, "_client", fake)
    now = datetime.now(timezone.utc)
    with db.SessionLocal() as s:
        rows = [("老问题", "报表导出一直转圈打不开怎么处理", "请清理浏览器缓存后重新导出", now - timedelta(days=3))]
        rows += [(f"短{i}", "收到", "好的", now - timedelta(minutes=i)) for i in range(500)]
        for ext, question, answer, at in rows:
            msg = Message(channel=Channel.WECOM, external_id=ext, group_id="wr-bf", sender_id="wmCUSTOMER",
                          content=question, sent_at=at)
            s.add(msg)
            s.flush()
            s.add(Suggestion(message_id=msg.id, status=SuggestionStatus.EDITED, final_content=answer,
                             delivery="manual", handled_at=at))
        s.commit()
    assert similar.backfill() == 1
    assert fake.calls == 1
    assert similar.backfill() == 0
    with db.SessionLocal() as s:
        assert s.scalars(select(QaEntry.answer)).all() == ["请清理浏览器缓存后重新导出"]
