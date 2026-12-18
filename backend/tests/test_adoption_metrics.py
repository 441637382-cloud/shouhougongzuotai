"""运营指标与每周清单使用同一批轮次核对。"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app import db
from app.config import settings
from app.metrics import cache
from app.models import (CandidateStatus as C, CustomerNote, GroupLineOwner, KnowledgeCandidate,
                        Staff, SuggestionStatus as S, Team)
from tests.test_developer_role import _member
from tests.test_metrics import W, conversation, link, metrics, question


def test_new_and_raw_metrics(client):
    cache.clear()
    now = datetime.now(timezone.utc)
    with db.SessionLocal() as session:
        person = session.scalar(select(Staff))
        person.team_id = session.scalar(select(Team.id).where(Team.name == "BI 组"))
        c = conversation(session, handlers=[person])
        session.add(link())
        session.add_all([CustomerNote(customer="甲公司", channel=W, group_id="another", kind=kind, content="文字", author="甲")
                         for kind in ("note", "error")])

        def add(kind, adoption, ready=True, missed=None, products=None, **kw):
            return question(session, c, S.EDITED, reply=now, handled_by="李四", content="AI 草稿", reply_kind=kind,
                            adoption=adoption, ai_ready=ready, products=products or ["bi"], missed=missed,
                            missed_at=now if missed else None, missed_by="李四" if missed else None, **kw)

        add("answer", "exact", ack_content="收到")
        add("answer", "major", same_meaning=True)
        add("answer", "unused", missed="own", unused_reason="wrong")
        add("answer", "minor", missed="transfer")
        add("answer", "unused", ready=False, missed="own", products=["zs", "ed"])
        add("ack", None, ready=None)
        add("hold", None, ready=None)
        add("ask", "minor", missed="rewritten")
        question(session, c, S.ANSWERED, reply=now, reply_kind="ask", products=["zs"])
        b = conversation(session, "b")
        question(session, b, S.CLOSED, content="AI 草稿", missed="ticket", missed_at=now, missed_by="李四", products=["ed"])
        question(session, b, S.CLOSED)
        session.commit()
    data = metrics(client)
    k = {key: value["value"] for key, value in data["kpis"].items()}
    assert k["adoption_rate"] == 3 / 4 and k["exact_rate"] == 1 / 4
    assert k["ai_missed_rate"] == 3 / 11 and k["ai_late_rate"] == 1 / 5
    # 旧口径照旧规则：意思一致的大改、收到、稍等虽然 missed 为空，旧规则下也记没答上
    assert k["adoption_rate_raw"] == 3 / 8 and k["ai_missed_rate_raw"] == 8 / 11
    assert k["workbench_reply_rate"] == 8 / 9
    ai = data["ai"]
    assert ai["reply_kinds"] == dict(answer=5, hold=1, ack=1, ask=1)
    assert ai["direct_kinds"] == dict(answer=0, hold=0, ack=0, ask=1)
    assert [ai[f] for f in ("answers", "answers_ai", "adopted", "same_meaning", "late", "followups")] == [5, 4, 3, 1, 1, 1]
    assert ai["unused_reasons"]["wrong"] == ai["unused_reasons"]["none"] == 1
    assert ai["missed"]["total"] == 3
    for row in [data["daily"][0], *(data["breakdown"][k][0] for k in ("person", "team", "channel"))]:
        assert (row["answers"], row["adopted"], row["late"]) == (4, 3, 1)
    assert data["breakdown"]["person"][0]["missed"] == 3
    products = {r["key"]: r for r in data["products"]}
    assert products["bi"]["adoption_rate"] == 3 / 4 and products["bi"]["missed_rate"] == 2 / 7
    assert products["zs"]["direct"] == products["mixed"]["late"] == products["ed"]["missed"] == 1
    assert [(g["group_id"], g["notes"], g["missed"], g["rounds"]) for g in data["missed_groups"]] == [
        ("a", 1, 2, 9), ("b", None, 1, 2)]
    stats = client.get("/api/stats/adoption?weeks=1").json()["weeks"][0]
    for row in (stats["total"], stats["people"][0]):
        assert [row[k] for k in ("answers", "adopted", "late", "missed", "ack", "hold", "ask")] == [4, 3, 1, 3, 1, 1, 1]
        assert [row[k] for k in ("exact", "minor", "major", "unused")] == [1, 1, 1, 1]
    cache.clear()


def gap(session, c, **kw):
    values = dict(content="有把握的建议", final_content="不支持", handled_by="李四", adoption="major", ai_ready=True,
                  reply_kind="answer", missed="rewritten", missed_at=datetime.now(timezone.utc), confidence="high",
                  knowledge=[{"title": "帮助文档", "cited": True}], can_answer=True, products=["bi"])
    return question(session, c, S.EDITED, **{**values, **kw})


def test_weekly_filters(client):
    with db.SessionLocal() as session:
        c = conversation(session)
        now = datetime.now(timezone.utc)
        for i in range(12):
            gap(session, c, missed_at=now - timedelta(minutes=i), short_reply=f"简答{i}", unused_reason="style")
        gap(session, c, content="需要确认", confidence="low", final_content="@张先生 " + "答" * 80)
        gap(session, c, content="需要确认", confidence="low", final_content="答" * 81)
        gap(session, c, can_answer=False, missed_at=now - timedelta(days=4))
        gap(session, c, can_answer=False, reply_kind="hold")
        gap(session, c, can_answer=False, ai_ready=False)
        gap(session, c, same_meaning=True)
        gap(session, c, knowledge=[{"cited": False}])
        gap(session, c, missed=None, missed_at=None)
        session.commit()
    assert len(client.get("/api/gaps?kind=hedged").json()["items"]) == 2
    assert len(client.get("/api/gaps?kind=hedged&days=2").json()["items"]) == 1
    data = client.get("/api/gaps?kind=regret").json()
    assert data["counts"] == {"todo": 12, "filled": 0, "skipped": 0}
    assert [r["short_reply"] for r in data["items"]] == [f"简答{i}" for i in range(10)]
    assert data["items"][0]["unused_reason"] == "style" and data["items"][0]["confidence"] == "high"
    assert len(client.get("/api/gaps?kind=regret&limit=11").json()["items"]) == 11
    assert client.get("/api/gaps?kind=no").status_code == 422


@pytest.mark.parametrize("state", [None, C.NOT_GENERAL, C.DECLINED])
def test_harvest_needs_owner_and_review(client, monkeypatch, state):
    monkeypatch.setattr(settings, "auto_review_enabled", True)
    owner_id, owner = _member(client, "负责人", "BI 组")
    _, author = _member(client, "回复人", "中台组")
    with db.SessionLocal() as session:
        c = conversation(session)
        s = gap(session, c, handled_by="回复人", question="导出报错" * 20)
        session.add(GroupLineOwner(channel=W, group_id="a", line="bi", owner_id=uuid.UUID(owner_id)))
        if state:
            session.add(KnowledgeCandidate(suggestion_id=s.id, status=state, branch="有数"))
        session.commit()
        url = f"/api/gaps/{s.id}/harvest"
    assert author.post(url).status_code == 403
    r = owner.post(url)
    assert r.status_code == 200, r.text
    cand = r.json()["candidate"]
    assert cand["status"] == "pending" and cand["auto_state"] == "manual"
    assert client.post(url).status_code == 409
    with db.SessionLocal() as session:
        item = session.scalars(select(KnowledgeCandidate)).one()
        assert item.author == "回复人" and item.answer == item.customer_reply == "不支持"
        assert item.title == item.question[:40] and item.customer_question == "问题"
    assert author.get("/api/candidates/counts").json()["pending"] == 1
    assert author.post(f"/api/candidates/{cand['id']}/approve", json={}).json()["status"] == "approved"


def test_pending_backlog(client):
    url = "/api/candidates/counts"
    assert client.get(url).json()["pending_oldest_at"] is None
    with db.SessionLocal() as session:
        items = [KnowledgeCandidate(status=C.PENDING) for _ in range(20)]
        session.add_all(items)
        session.commit()
        counts = client.get(url).json()
        assert counts["pending"] == 20 and not counts["pending_overdue"]
        items[0].created_at = datetime.now(timezone.utc) - timedelta(hours=49)
        session.commit()
        counts = client.get(url).json()
        assert counts["pending_overdue"] and counts["pending_oldest_at"]
        items[0].created_at = datetime.now(timezone.utc)
        session.add(KnowledgeCandidate(status=C.PENDING))
        session.commit()
        assert client.get(url).json()["pending_overdue"]


def test_missed_only_counts_rounds_in_denominator():
    from types import SimpleNamespace

    from app.metrics.common import Reply

    def row(**kw):
        base = dict(status=S.CLOSED, reply_kind=None, ai_ready=None, suggested=False, adoption=None,
                    same_meaning=None, missed=None)
        return SimpleNamespace(**{**base, **kw})

    # AI 没写出建议就转交：分子分母都不算
    empty = Reply(row(missed="transfer"))
    assert (empty.missed, empty.missed_base) == (False, False)
    drafted = Reply(row(missed="ticket", suggested=True))
    assert (drafted.missed, drafted.missed_base) == (True, True)
    answered = Reply(row(status=S.EDITED, reply_kind="answer", ai_ready=True, suggested=True, adoption="unused", missed="own"))
    assert (answered.missed, answered.missed_base, answered.adopted) == (True, True, False)
