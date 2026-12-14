"""第 22 条：固定时刻核对工单列表、角标和查询次数。"""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import auth, db
from app.api import tickets
from app.main import app
from app.models import Role, Staff, Team, Ticket, TicketCollaborator, TicketEvent, TicketRead
from app.tickets import sla

NOW = datetime(2026, 12, 14, 6, tzinfo=timezone.utc)
USERS = {"admin": UUID(int=1), "member": UUID(int=2), "lead": UUID(int=3), "other": UUID(int=4)}
ROLES = ("admin", "member", "lead")
VIEWS = ("mine", "team", "unassigned", "all")


@pytest.fixture
def ticket_db(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    monkeypatch.setattr(sla, "datetime", Clock)
    monkeypatch.setattr(tickets, "now", lambda: NOW)
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    db.Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(db, "SessionLocal", sessions)
    with sessions() as session:
        # 组长本人在一组，带二组。三组没组长。
        teams = [Team(id=UUID(int=i), name=f"测试{i}组") for i in (1, 2, 3)]
        session.add_all(teams)
        session.flush()
        for name, uid in USERS.items():
            team = {"member": 1, "lead": 1, "other": 2}.get(name)
            session.add(Staff(id=uid, username=name, name=name, password_hash="unused",
                              role=Role.ADMIN if name == "admin" else Role.SUPPORT,
                              team_id=UUID(int=team) if team else None))
        session.flush()
        teams[0].lead_id, teams[1].lead_id = USERS["other"], USERS["lead"]
        session.commit()
    yield sessions
    engine.dispose()


# 负责人、组、状态、距时限的分钟数、优先级、协作人。
CASES = [
    ("member", 1, "doing", -90, "P0", "lead"),
    ("other", 2, "doing", -30, "P1", "member"),
    (None, 2, "new", -20, "P0", None),
    ("lead", 2, "to_reply", 10, "P1", None),
    ("admin", 3, "doing", -10, "P2", None),
    ("member", 1, "wait_customer", -60, "P1", None),
    ("other", 3, "doing", 120, "P0", "admin"),
    ("other", 2, "solved", 30, "P1", "member"),
    (None, None, "new", 10, "P0", None),
    ("lead", 1, "closed", 0, "P2", None),
    ("member", 1, "new", 10, "P0", None),
    ("lead", 2, "wait_rd", 20, "P2", "admin"),
    ("other", None, "doing", -60, "P0", None),
    ("member", 1, "doing", 120, "P0", None),
    ("admin", 3, "closed", 0, "P1", None),
    ("member", 1, "doing", 180, "P0", None),
]


def seed(sessions, start, end):
    with sessions() as session:
        for i in range(start, end):
            n = i % len(CASES) + 1
            owner, team, status, minutes, priority, collaborator = CASES[n - 1]
            tid = UUID(int=i + 1)
            created = NOW - timedelta(hours=5, minutes=i)
            due = NOW + timedelta(minutes=minutes)
            session.add(Ticket(
                id=tid, number=f"GD-{i + 1:04}", title="Straße 100%_BI" if n == 2 else f"报表{i + 1}",
                customer="客户甲" if n == 1 else "客户乙", group_name="支持群" if n == 4 else None,
                ep_number="Ticket-456" if n == 2 else None, product="知数" if n % 2 else "有数BI",
                kind="follow_up", source="manual", created_by="admin", assignee_id=USERS.get(owner),
                team_id=UUID(int=team) if team else None, status=status, priority=priority,
                created_at=created, updated_at=NOW, accepted_at=None if status == "new" else created,
                first_response_due=due if status == "new" else created, resolve_due=due,
                solved_at=NOW - timedelta(hours=2 if n == 8 else 3) if n in (8, 10) else None,
                closed_at=NOW - timedelta(minutes=n) if status == "closed" else None))
            if collaborator:
                session.add(TicketCollaborator(ticket_id=tid, staff_id=USERS[collaborator], added_by="admin"))
            if n in (1, 2, 6, 14, 16):
                session.add(TicketRead(ticket_id=tid, staff_id=USERS["member"], seen_at=NOW - timedelta(minutes=2)))
            events = {
                1: [("customer_replied", None), ("ep_stale", None), ("ep_status_changed", {"state": 3})],
                2: [("comment", {"mention_ids": [str(USERS["member"])]})],
                4: [("ep_status_changed", {"state": 8})],
                6: [("ep_status_changed", {"state": 4}), ("customer_replied", None)],
                7: [("comment", {"mention_ids": [str(USERS["admin"])]})],
                8: [("comment", {"mention_ids": [str(USERS["member"])]})],
                9: [("comment", {"mention_ids": [str(USERS["lead"])]})],
                14: [("ep_status_changed", {"state": 2}), ("ep_stale", None)],
                16: [("comment", None)],
            }.get(n, [])
            for j, (kind, data) in enumerate(events):
                session.add(TicketEvent(ticket_id=tid, kind=kind, data=data, actor="系统", text=kind,
                                        actor_id=USERS["member"] if n == 16 else None,
                                        at=NOW - timedelta(seconds=(120 if n == 14 else 60) + j * 10)))
        session.commit()


def test_ticket_query_count_stays_bounded(ticket_db):
    counts = {(role, view): [] for role in ROLES for view in (*VIEWS, "summary")}
    start = 0
    for total in (10, 100, 1000):
        seed(ticket_db, start, total)
        start = total
        for (role, view), samples in counts.items():
            with ticket_db() as session:
                staff = session.get(Staff, USERS[role])
                queries = []

                @event.listens_for(session.connection(), "before_cursor_execute")
                def record(conn, cursor, statement, parameters, context, executemany):
                    queries.append(statement)

                if view == "summary":
                    tickets.summary(staff, session)
                else:
                    result = tickets.list_tickets(view=view, limit=10, offset=0, staff=staff, session=session)
                    assert len(result["items"]) == min(10, result["total"])
                samples.append(len(queries))
    for key, samples in counts.items():
        print(*key, samples)
    assert all(max(samples) - min(samples) <= 3 for samples in counts.values()), counts


def test_ticket_list_and_summary_match_original(ticket_db, monkeypatch):
    seed(ticket_db, 0, len(CASES))
    # bcc5cbe 实际返回。相同工单只存一份，各身份补上有差异的字段。
    expected = json.loads(Path(__file__).with_name("ticket_queries.json").read_text(encoding="utf-8"))
    client = TestClient(app)
    for role in ROLES:
        with ticket_db() as session:
            staff = session.get(Staff, USERS[role])
        monkeypatch.setitem(app.dependency_overrides, auth.current_staff, lambda: staff)
        user = expected[role]
        assert client.get("/api/tickets/summary").json() == user["summary"]
        for query, numbers in user["lists"].items():
            items = [expected["items"][n] | user["changes"].get(n, {}) for n in numbers]
            for offset in range(0, len(items) + 1, 3):
                response = client.get(f"/api/tickets?{query}&limit=3&offset={offset}")
                assert response.status_code == 200, response.text
                assert response.json() == {"items": items[offset:offset + 3], "total": len(items),
                                           "counts": user["counts"]}, (role, query, offset)


def test_ticket_equal_deadlines_keep_page_order(ticket_db):
    # 时限、创建时间都相同，不能因走状态索引而按状态重新分组。
    with ticket_db() as session:
        staff = session.get(Staff, USERS["admin"])
        for i, status in enumerate(("to_reply", "doing", "wait_rd", "wait_customer", "doing", "new")):
            session.add(Ticket(id=UUID(int=100 - i), number=f"GD-{i}", title=status, kind="follow_up",
                               source="manual", created_by=staff.name, assignee_id=staff.id, status=status,
                               priority="P0", accepted_at=None if status == "new" else NOW,
                               resolve_due=NOW, first_response_due=NOW, created_at=NOW, updated_at=NOW))
        session.commit()
        numbers = []
        for offset in (0, 2, 4):
            page = tickets.list_tickets(limit=2, offset=offset, staff=staff, session=session)
            numbers.extend(t["number"] for t in page["items"])
        assert numbers == ["GD-0", "GD-1", "GD-4", "GD-5", "GD-2", "GD-3"]
