"""BI 管理员默认待审只改视图，不能改变分配或扩大权限。"""
from datetime import datetime, timedelta, timezone
import uuid

from sqlalchemy import select

from app import db
from app.models import CandidateStatus as C, KnowledgeCandidate as K, Staff, Team, Suggestion
from .test_knowledge_owners import _member, _knowledge

LIST = "/api/candidates?view=pending&review_scope=inbox"
COUNT = "/api/candidates/counts?review_scope=inbox"


def admin_team(team="BI 组"):
    with db.SessionLocal() as s:
        admin = s.scalar(select(Staff).where(Staff.name == "李四"))
        admin.team_id = s.scalar(select(Team.id).where(Team.name == team))
        assert admin.team_id
        s.commit()
        return admin.id


def test_inbox_filters_before_limit_and_preserves_full_access(client):
    admin = admin_team()
    other = _member(client, "同事乙", "memberb", "BI 组")
    now = datetime.now(timezone.utc)
    with db.SessionLocal() as s:
        s.add_all(K(status=C.PENDING, branch="数据中台", created_at=now) for _ in range(140))
        s.add_all(K(status=C.PENDING, branch="有数", created_at=now - timedelta(days=3)) for _ in range(29))
        s.add_all([K(status=C.PENDING, branch="知数", review_assignee_id=uuid.UUID(other.staff_id)),
                   K(status=C.PENDING, branch="通用", created_at=now - timedelta(days=10)),
                   K(status=C.PENDING, branch="数据中台", review_assignee_id=admin),
                   K(status=C.PROPOSED, author="李四"), K(status=C.PROPOSED, author="李四", auto_state="observing")])
        s.commit()
    counts = client.get(COUNT).json()
    assert (counts["pending"], counts["bi_direct"], counts["bi_unassigned"], counts["mine"]) == (29, 0, 29, 1)
    assert counts["pending_overdue"] and counts["pending_oldest_at"].startswith((now - timedelta(days=3)).date().isoformat())
    assert counts["by_status"]["pending"] == 172
    assert client.get("/api/candidates/counts").json()["pending"] == 171
    rows = client.get(LIST).json()
    assert len(rows) == 29 and all(c["branch"] == "有数" and not c["assignee"] for c in rows)
    assert rows == client.get(LIST + "&limit=12").json() + client.get(LIST + "&offset=12").json()
    full = "/api/candidates?view=pending&review_scope=all"
    seen = client.get(full).json() + client.get(full + "&offset=100").json()
    assert len({c["id"] for c in seen}) == 172
    assert client.get(LIST + "&offset=-1").status_code == 422
    assert client.get(LIST.replace("inbox", "unknown")).status_code == 422
    assert client.get(COUNT).json() == counts
    # 普通员工切到全部也只读到原先分给自己的那条；不可代审管理员兜底知识。
    assert other.get(LIST).json() == other.get(full).json()
    assert len(other.get(full).json()) == 1
    assert other.post(f"/api/candidates/{rows[0]['id']}/approve", json={}).status_code == 403
    admin_team("中台组")
    assert client.get(LIST).json() == client.get(full).json()
    assert client.get(COUNT).json()["bi_direct"] is None


def test_direct_and_overdue_only_in_scope(client):
    admin = admin_team()
    with db.SessionLocal() as s:
        s.add_all([K(status=C.PENDING, branch="数据中台", created_at=datetime.now(timezone.utc) - timedelta(days=9)),
                   K(status=C.PENDING, branch="知数", review_assignee_id=admin)])
        s.commit()
    count = client.get(COUNT).json()
    assert count["pending"] == count["bi_direct"] == 1 and count["bi_unassigned"] == 0
    assert not count["pending_overdue"]
    assert client.get(LIST).json()[0]["assignee"] == "李四"


def test_mixed_source_and_generic(client, fake_llm):
    admin_team()
    generic = _knowledge(client, fake_llm, "通用", "应用中台数据的 BI 报表")
    mixed = _knowledge(client, fake_llm, "有数", "涉及两个产品的问题")
    with db.SessionLocal() as s:
        for cid, products in [(generic, ["bi"]), (mixed, ["bi", "ed"])]:
            c = s.get(K, uuid.UUID(cid))
            s.get(Suggestion, c.suggestion_id).products = products
        s.commit()
    assert [c["id"] for c in client.get(LIST).json()] == [generic]
    assert client.get(COUNT).json()["pending"] == 1
    assert len(client.get("/api/candidates?view=pending").json()) == 2
    with db.SessionLocal() as s:
        c = s.get(K, uuid.UUID(generic))
        s.get(Suggestion, c.suggestion_id).products = ["ed"]
        s.commit()
    assert client.get(COUNT).json()["pending"] == 0
    assert client.get(LIST).json() == []
