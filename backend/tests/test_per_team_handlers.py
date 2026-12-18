"""群里每个组各分一个处理人。"""
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import Uuid, column, event, inspect, select, table, text, update
from sqlalchemy.orm import Session

from app import db, routing, send_queue
from app.ai.duty import DutyCheck
from app.config import settings
from app.metrics.common import Directory
from app.models import (Channel, Conversation, ConversationHandler, ConversationTakeover, SendAgent, SendTask, Staff,
                        Suggestion, SuggestionStatus, Team)
from tests.test_routing import _end_by, _group, _member, _msg, _teams, _todo_ids

GROUP = "wrMulti"
BODY = {"channel": "wecom", "group_id": GROUP}
W = Channel.WECOM
BI, OPS, MID, MID_OPS = "BI 组", "BI 运维", "中台组", "中台运维"
ACCOUNTS = {BI: "小易", MID_OPS: "小数", MID: "小帆"}
NAMES = {BI: "技术甲", OPS: "运维甲", MID: "中台甲", MID_OPS: "平台运维甲"}


@pytest.fixture
def mixed(client, monkeypatch, fake_llm):
    monkeypatch.setattr(settings, "ai_round_window_minutes", 0)
    for team in [MID_OPS, OPS]:
        assert client.post("/api/teams", json={"name": team}).status_code == 201
    teams = _teams(client)
    assert client.patch(f"/api/teams/{teams[OPS]}", json={"ops_for_team_id": teams[BI]}).status_code == 200
    people = {t: _member(client, name, t) for t, name in NAMES.items()}
    accounts = set(ACCOUNTS.values())
    monkeypatch.setattr(send_queue, "_directory_member_ids", lambda *args, **kw: accounts)
    monkeypatch.setattr(send_queue, "_cached_member_ids", lambda *args: accounts)
    with db.SessionLocal() as s:
        for team, name in ACCOUNTS.items():
            s.add(SendAgent(agent_id=name, account_id=name, account_source="admin", wecom_ready=True,
                            team_id=uuid.UUID(teams[team]), takes_groups=True))
        s.commit()
    return SimpleNamespace(teams=teams, accounts=accounts, fake=fake_llm,
                           ids={t: p[0] for t, p in people.items()}, users={t: p[1] for t, p in people.items()})


def _detail(client):
    r = client.get("/api/conversation", params=BODY)
    assert r.status_code == 200, r.text
    return r.json()


def _by_team(client):
    return {h["team_name"]: h["name"] for h in _group(client, GROUP)["handlers"]}


def _decide(mixed, duty):
    mixed.fake.results[DutyCheck] = DutyCheck(duty=duty, reason="测试分工")


def test_three_accounts_assign_each_least_busy_and_show_cached_teams(client, mixed, monkeypatch):
    # 三组各有一位同事已有会话，名字排在前也不该再分给他。
    for team in ACCOUNTS:
        _, busy = _member(client, "A" + team, team)
        _msg(client, team, sender="lisi")
        assert busy.post("/api/conversations/start", json={**BODY, "group_id": team}).status_code == 201
    _msg(client, GROUP)
    monkeypatch.setattr(send_queue, "_directory_member_ids", lambda *a, **kw: pytest.fail("打开群不应查企业微信"))
    group = _group(client, GROUP)
    rows = group["handlers"]
    assert len(rows) == 3
    assert {h["team_name"]: h["id"] for h in rows} == {t: mixed.ids[t] for t in ACCOUNTS}
    assert all(h["team_id"] == mixed.teams[h["team_name"]] for h in rows)
    assert rows == sorted(rows, key=lambda h: (h["assigned_at"], h["id"]))
    assert {h["team_name"]: h["side"] for h in rows} == {BI: "support", MID: None, MID_OPS: None}
    directory = next(g for g in client.get("/api/groups/directory").json() if g["group_id"] == GROUP)
    # 拉人选项和分工用同一份缓存结果，避免重复查每个发送号的群成员记录。
    lookups = []
    original = routing.account_teams

    def accounts(*args, **kwargs):
        lookups.append(kwargs.get("network"))
        return original(*args, **kwargs)

    monkeypatch.setattr(routing, "account_teams", accounts)
    detail = _detail(client)
    assert lookups == [False]
    assert rows == detail["handlers"] == directory["handlers"]
    assert [t["name"] for t in detail["handler_teams"]] == [h["team_name"] for h in rows] + [OPS]
    assert detail["duty_pair"]["ops"]["id"] == mixed.teams[OPS]
    for team in ACCOUNTS:
        assert GROUP in _todo_ids(mixed.users[team])
    assert client.get("/api/groups?view=unassigned").json() == []


def test_third_team_online_fills_once(client, mixed):
    user = mixed.users[MID]
    user.put("/api/auth/me/status", json={"status": "away"})
    _msg(client, GROUP)
    assert _by_team(client) == {BI: NAMES[BI], MID_OPS: NAMES[MID_OPS]}
    user.put("/api/auth/me/status", json={"status": "online"})
    with db.SessionLocal(autoflush=False) as s:
        assert routing.assign_waiting(s) == 1
        assert routing.assign_waiting(s) == 0
        assert routing.open_counts(s) == {uuid.UUID(mixed.ids[t]): 1 for t in ACCOUNTS}
    assert _by_team(client) == {t: NAMES[t] for t in ACCOUNTS}


def test_no_refill_when_everything_answered_until_customer_writes_again(client, mixed):
    """都回完了的老会话不补人；客户再发消息时才补。"""
    user = mixed.users[MID]
    user.put("/api/auth/me/status", json={"status": "away"})
    _msg(client, GROUP)
    with db.SessionLocal() as s:
        for sug in s.scalars(select(Suggestion)):
            sug.status = SuggestionStatus.ADOPTED
        s.commit()
    user.put("/api/auth/me/status", json={"status": "online"})
    with db.SessionLocal() as s:
        assert routing.assign_waiting(s) == 0
    assert MID not in _by_team(client)
    _msg(client, GROUP)
    assert _by_team(client)[MID] == NAMES[MID]


def test_line_teams_bound_from_support_tasks(client, mixed, monkeypatch):
    """任务表里这家客户的中台技术支持是谁，中台组补人先给他，不按手上最少挑。"""
    from app import knowledge_owners

    monkeypatch.setattr(settings, "ops_team_name", MID_OPS)
    owner_id, _ = _member(client, "中台负责人", MID)
    support = [{"team": "platform", "owner": "中台负责人", "customer": "甲客户"},
               {"team": "bi", "owner": NAMES[BI], "customer": "甲客户"}]
    _msg(client, GROUP)
    routing_owner = _by_team(client)[MID]
    assert routing_owner == NAMES[MID]  # 还没绑：中台组按手上最少挑
    _end_by(client, GROUP)
    with db.SessionLocal() as s:
        n = knowledge_owners.team_autofill(s, lambda: [], lambda: {GROUP: {"甲客户"}}, lambda: support)
    assert n == 2  # 中台组、BI 组各绑一个；中台运维任务表里没人，不绑
    with db.SessionLocal() as s:
        team = s.get(Team, uuid.UUID(mixed.teams[MID]))
        assert routing.team_owner(s, W, GROUP, team).id == uuid.UUID(owner_id)
    _msg(client, GROUP)
    assert _by_team(client)[MID] == "中台负责人"


def test_existing_conversation_refreshes_locked_rows_and_only_commits_changes(client, mixed):
    _msg(client, GROUP)
    with db.SessionLocal(autoflush=False) as s:
        conv = routing.current(s, W, GROUP)
        commits = []
        event.listen(s, "after_commit", lambda session: commits.append(True))
        assert routing.open_conversation(s, W, GROUP) is conv
        assert not commits
        s.commit()  # 结束读事务，仍保留刚查到的三个处理人
        commits.clear()
        with db.SessionLocal() as other:
            actual = routing.current(other, W, GROUP)
            assert routing.leave(other, actual, other.get(Staff, uuid.UUID(mixed.ids[MID])))
            other.commit()
        assert len(conv.handlers) == 3
        routing.open_conversation(s, W, GROUP)
        assert len(commits) == 1
        assert not conv.left_teams and len(conv.handlers) == 3


def test_concurrent_open_reuses_existing_conversation(client, mixed, monkeypatch):
    _msg(client, GROUP)
    current, locks = routing.current, []

    def miss_first(session, channel, group_id, lock=False, refresh=False):
        locks.append(lock)
        return None if len(locks) == 1 else current(session, channel, group_id, lock=lock, refresh=refresh)

    monkeypatch.setattr(routing, "current", miss_first)
    with db.SessionLocal(autoflush=False) as s:
        conv = routing.open_conversation(s, W, GROUP)
        assert locks == [False, True] and len(conv.handlers) == 3
        assert s.scalars(select(Conversation)).one() is conv


@pytest.mark.parametrize("fresh", [False, True])
def test_ops_only_switches_fresh_bi_and_keeps_platform(client, mixed, fresh):
    mixed.accounts.remove("小帆")
    if not fresh:
        _msg(client, GROUP)
        assert _by_team(client) == {BI: NAMES[BI], MID_OPS: NAMES[MID_OPS]}
        with db.SessionLocal() as s:
            routing.current(s, W, GROUP).opened_at -= timedelta(minutes=10)
            s.commit()
    _decide(mixed, "ops")
    _msg(client, GROUP)
    detail = _detail(client)
    expected = {OPS: NAMES[OPS], MID_OPS: NAMES[MID_OPS]}
    if not fresh:
        expected[BI] = NAMES[BI]
    assert _by_team(client) == expected
    assert detail["joins"][-1]["kind"] == ("ai_switch" if fresh else "ai_add")
    assert detail["items"][-1]["suggestion"]["duty_reason"] == "测试分工"
    with db.SessionLocal() as s:
        assert routing.assign_waiting(s) == 0


def test_independent_end_multiple_left_and_customer_returns(client, mixed):
    _msg(client, GROUP)
    rows = _detail(client)["handlers"]
    before = client.get("/api/updates", params=BODY).json()
    result = _end_by(mixed.users[BI], GROUP)
    assert result["handed_to"] == "、".join(h["name"] for h in rows if h["team_name"] != BI)
    assert result["ended_at"] is None and result["closed_count"] == 0
    after = client.get("/api/updates", params=BODY).json()
    assert before["version"] != after["version"] and before["group"] != after["group"]
    assert _end_by(mixed.users[MID], GROUP)["handed_to"] == NAMES[MID_OPS]
    with db.SessionLocal() as s:
        assert routing.assign_waiting(s) == 0
        assert set(routing.current(s, W, GROUP).left_teams) == {mixed.teams[BI], mixed.teams[MID]}
        assert s.scalar(select(Suggestion)).status == SuggestionStatus.READY
    _msg(client, GROUP)
    assert _by_team(client) == {t: NAMES[t] for t in ACCOUNTS}
    with db.SessionLocal() as s:
        assert not routing.current(s, W, GROUP).left_teams
    for team in [MID_OPS, BI]:
        assert _end_by(mixed.users[team], GROUP)["ended_at"] is None
    last = _end_by(mixed.users[MID], GROUP)
    assert last["ended_at"] and last["closed_count"] == 2 and last["handed_to"] is None
    assert all(i["suggestion"]["status"] == "closed" for i in _detail(client)["items"])


def test_admin_ends_all_and_metrics_keep_three_handlers(client, mixed):
    _msg(client, GROUP)
    before = _detail(client)["handlers"]
    result = _end_by(client, GROUP)
    assert result["ended_at"] and result["closed_count"] == 1
    with db.SessionLocal() as s:
        assert routing.current(s, W, GROUP) is None and routing.open_counts(s) == {}
        directory = Directory(s)
        conv = directory.convs[uuid.UUID(result["id"])]
        owners = [str(p.id) for p in directory.owners(conv)]
        assert len(owners) == 3 and owners == [h["id"] for h in before]


def _transfer(client, target, **kwargs):
    return client.post("/api/conversations/assign", json={**BODY, "staff_id": target, **kwargs})


def test_transfer_keeps_responsible_team_and_admin_chooses_row(client, mixed):
    _msg(client, GROUP)
    helper, _ = _member(client, "跨组帮忙", MID)
    other, _ = _member(client, "中台乙", MID)
    unknown, _ = _member(client, "别组同事", MID)
    assert client.patch(f"/api/staff/{unknown}", json={"clear_team": True}).status_code == 200
    assert _transfer(mixed.users[MID_OPS], helper).status_code == 200
    assert _by_team(client) == {BI: NAMES[BI], MID: NAMES[MID], MID_OPS: "跨组帮忙"}
    with db.SessionLocal() as s:
        assert routing.assign_waiting(s) == 0
        sug = s.scalar(select(Suggestion))
        assert (sug.missed, sug.missed_by) == ("transfer", NAMES[MID_OPS])
    assert _transfer(client, other).status_code == 200
    assert _by_team(client) == {BI: NAMES[BI], MID: "中台乙", MID_OPS: "跨组帮忙"}
    r = _transfer(client, unknown)
    assert r.status_code == 409 and "请选转走谁的那一份" in r.json()["detail"]
    assert _transfer(client, unknown, from_staff_id=mixed.ids[MID]).status_code == 409
    assert _transfer(client, unknown, from_staff_id=helper).status_code == 200
    assert _by_team(client) == {BI: NAMES[BI], MID: "中台乙", MID_OPS: "别组同事"}
    assert _transfer(client, other, from_staff_id=unknown).status_code == 409
    assert _transfer(mixed.users[BI], mixed.ids[BI]).status_code == 409


def test_cross_team_transfer_uses_row_for_duty_actions_and_leave(client, mixed):
    _decide(mixed, "both")
    _msg(client, GROUP)
    helper, user = _member(client, "跨组技术支持", MID)
    assert _transfer(mixed.users[BI], helper).status_code == 200
    row = next(h for h in _detail(user)["handlers"] if h["id"] == helper)
    assert (row["team_name"], row["side"]) == (BI, "support")
    sid = _detail(user)["items"][-1]["suggestion"]["id"]
    r = user.post(f"/api/suggestions/{sid}/side-done")
    assert r.status_code == 200 and r.json()["sides_done"][0]["side"] == "support"
    assert _group(user, GROUP)["pending_count"] == 0
    _msg(client, GROUP)
    assert len(_detail(user)["handlers"]) == 4
    _end_by(user, GROUP)
    with db.SessionLocal() as s:
        assert routing.current(s, W, GROUP).left_teams == [mixed.teams[BI]]
    done = _detail(client)["items"][-1]["suggestion"]["sides_done"]
    assert [(d["side"], d["how"]) for d in done] == [("support", "end")]


def test_take_over_missing_exact_partner_and_oldest(client, mixed):
    _msg(client, GROUP)
    _end_by(mixed.users[MID], GROUP)
    r = mixed.users[MID].post("/api/conversations/take-over", json=BODY)
    assert r.status_code == 200 and r.json()["previous"] is None
    assert not _detail(client)["takeovers"]
    # BI 运维接 BI 组这一份：按运维那一份接（12-17 泡泡 #69：原来照搬对方那一份，技术支持被当成运维），仍算 BI 组有人。
    r = mixed.users[OPS].post("/api/conversations/take-over", json=BODY)
    assert r.json()["previous"]["id"] == mixed.ids[BI]
    assert _by_team(client).get(OPS) == NAMES[OPS] and BI not in _by_team(client)
    with db.SessionLocal() as s:
        conv = routing.current(s, Channel.WECOM, GROUP)
        assert BI not in {t.name for t in routing.missing_teams(s, conv)}
    _, new = _member(client, "中台接手人", MID)
    assert new.post("/api/conversations/take-over", json=BODY).json()["previous"]["id"] == mixed.ids[MID]
    first = _detail(client)["handlers"][0]
    assert client.post("/api/conversations/take-over", json=BODY).json()["previous"]["id"] == first["id"]
    with db.SessionLocal() as s:
        records = list(s.scalars(select(ConversationTakeover).order_by(ConversationTakeover.at)))
        assert [str(t.from_id) for t in records] == [mixed.ids[BI], mixed.ids[MID], first["id"]]


def test_start_joins_missing_team_and_busy_names_its_handler(client, mixed):
    _msg(client, GROUP)
    _, other = _member(client, "同组同事", MID)
    busy = other.post("/api/conversations/start", json=BODY)
    assert busy.status_code == 409 and NAMES[MID] in busy.json()["detail"]
    _end_by(mixed.users[MID], GROUP)
    for _ in range(2):
        assert other.post("/api/conversations/start", json=BODY).status_code == 201
    joins = _detail(other)["joins"]
    assert [(j["kind"], j["side"], j["team_name"], j["by_name"]) for j in joins] == [
        ("leave", "team", MID, NAMES[MID]), ("invite", "team", MID, "同组同事")]
    assert _by_team(client)[MID] == "同组同事"


def _invite(user, **kwargs):
    return user.post("/api/conversations/invite", json={**BODY, **kwargs})


def test_invite_by_team_or_side_and_self_join(client, mixed):
    _msg(client, GROUP)
    mid = mixed.teams[MID]
    assert _invite(client).status_code == 422
    assert _invite(client, team_id=mid, side="ops").status_code == 422
    assert _invite(client, team_id=mixed.teams["开发"]).status_code == 409
    duplicate = _invite(client, team_id=mid)
    assert duplicate.status_code == 409 and NAMES[MID] in duplicate.json()["detail"]
    _end_by(mixed.users[MID], GROUP)
    assert _invite(mixed.users[MID], team_id=mid).status_code == 403
    assert _invite(client, team_id=mid, staff_id=mixed.ids[OPS]).status_code == 422
    assert _invite(mixed.users[MID], team_id=mid, staff_id=mixed.ids[MID]).status_code == 200
    assert _invite(mixed.users[BI], side="ops").json()["id"] == mixed.ids[OPS]
    assert _invite(client, team_id=mixed.teams[OPS]).status_code == 409
    assert len(_detail(client)["handlers"]) == 4
    joins = _detail(client)["joins"]
    assert [(j["kind"], j["side"], j["team_name"]) for j in joins] == [
        ("leave", "team", MID), ("invite", "team", MID), ("invite", "ops", None)]
    with db.SessionLocal() as s:
        assert not routing.current(s, W, GROUP).left_teams
    _end_by(mixed.users[MID], GROUP)
    assert _invite(mixed.users[MID_OPS], team_id=mid).json()["id"] == mixed.ids[MID]


def test_deactivation_refills_only_missing_team(client, mixed):
    _msg(client, GROUP)
    _member(client, "中台替补", MID)
    assert client.patch(f"/api/staff/{mixed.ids[MID]}", json={"active": False}).status_code == 200
    assert _by_team(client) == {BI: NAMES[BI], MID: "中台替补", MID_OPS: NAMES[MID_OPS]}
    with db.SessionLocal() as s:
        assert not routing.current(s, W, GROUP).left_teams


def test_release_admin_preview_and_apply_only_his_share(client, mixed):
    from scripts import release_admin_conversations
    from tests.test_routing import _admin

    _msg(client, GROUP)
    admin, _ = _admin(client, "管理员代班", MID)
    assert _transfer(client, admin).status_code == 200
    before = _detail(client)["handlers"]
    assert before[-1]["id"] == admin
    assert release_admin_conversations.run(apply=False) == 1
    assert _detail(client)["handlers"] == before
    assert release_admin_conversations.run(apply=True) == 1
    after = _detail(client)["handlers"]
    assert after[:-1] == before[:-1] and after[-1]["id"] == mixed.ids[MID]
    assert release_admin_conversations.run(apply=True) == 0


def test_setting_owner_assigns_all_only_if_nobody_is_handling(client, mixed):
    for team in ACCOUNTS:
        mixed.users[team].put("/api/auth/me/status", json={"status": "away"})
    _msg(client, GROUP)
    assert _by_team(client) == {}
    for team in ACCOUNTS:
        mixed.users[team].put("/api/auth/me/status", json={"status": "online"})
    owner = {**BODY, "owner_id": mixed.ids[BI]}
    assert client.put("/api/groups/owner", json=owner).status_code == 204
    assert _by_team(client) == {t: NAMES[t] for t in ACCOUNTS}
    _end_by(mixed.users[MID], GROUP)
    assert client.put("/api/groups/owner", json={**BODY, "owner_id": mixed.ids[MID]}).status_code == 204
    assert _by_team(client) == {BI: NAMES[BI], MID_OPS: NAMES[MID_OPS]}


def test_alerts_for_all_assignments_and_only_matching_bi_rounds(client, mixed):
    since = client.get("/api/alerts").json()["now"]
    _msg(client, GROUP)
    with db.SessionLocal() as s:
        old = datetime.now(timezone.utc) - timedelta(minutes=10)
        for sug in s.scalars(select(Suggestion)):
            sug.created_at = sug.duty_at = old
        s.commit()
    for team in ACCOUNTS:
        items = mixed.users[team].get("/api/alerts", params={"after": since}).json()["items"]
        assert [(i["kind"], i["group_id"]) for i in items] == [("assigned", GROUP)]
    assert _invite(client, side="ops").status_code == 200
    helper, user = _member(client, "代技术支持", MID)
    assert _transfer(mixed.users[BI], helper).status_code == 200
    for side in ["ops", "support"]:
        _decide(mixed, side)
        _msg(client, GROUP)
        mid = _detail(client)["items"][-1]["message"]["id"]
        for person, matches in [(user, side == "support"), (mixed.users[OPS], side == "ops"),
                                (mixed.users[MID], True), (client, False)]:
            items = person.get("/api/alerts", params={"after": since}).json()["items"]
            assert any(i["id"] == mid for i in items) == matches


def test_send_uses_each_own_account_including_bi_ops(client, mixed, monkeypatch):
    monkeypatch.setattr(settings, "send_agent_token", "test-token")
    monkeypatch.setattr(settings, "send_min_interval_seconds", 0)
    _decide(mixed, "both")
    _msg(client, GROUP)
    for team in [MID, MID_OPS, OPS, BI]:
        r = mixed.users[team].post("/api/conversations/send", json={**BODY, "content": team + "收到"})
        assert r.status_code == 201, r.text
        with db.SessionLocal() as s:
            task = s.get(SendTask, uuid.UUID(r.json()["id"]))
            assert task.assigned_agent == ACCOUNTS[BI if team == OPS else team]


def test_send_joins_missing_side_and_keeps_busy_side(client, mixed, monkeypatch):
    monkeypatch.setattr(settings, "send_agent_token", "test-token")
    monkeypatch.setattr(settings, "send_min_interval_seconds", 0)
    _msg(client, GROUP)
    helper, other = _member(client, "中台替班", MID)
    assert client.put("/api/groups/owner", json={**BODY, "owner_id": helper}).status_code == 204
    body = {**BODY, "content": "这边我接着看"}
    # 自己这边已经有人：消息照发，处理人不变
    assert other.post("/api/conversations/send", json=body).status_code == 201
    assert _by_team(client)[MID] == NAMES[MID]
    _end_by(mixed.users[MID], GROUP)
    assert other.post("/api/conversations/send", json=body).status_code == 201
    assert _by_team(client)[MID] == "中台替班"
    assert _detail(client)["joins"][-1]["by_name"] == "中台替班"
    with db.SessionLocal() as s:
        assert [t.created_by for t in s.scalars(select(SendTask))] == ["中台替班", "中台替班"]


def test_ticket_prefers_creator_among_handlers_otherwise_first(client, mixed):
    _msg(client, GROUP)
    rows = _detail(client)["handlers"]
    body = {**BODY, "source": "conversation"}
    for user, expected in [(mixed.users[MID], mixed.ids[MID]), (client, rows[0]["id"])]:
        draft = user.post("/api/tickets/prefill", json=body)
        assert draft.status_code == 200, draft.text
        assert draft.json()["assignee_reason"] == "当前会话处理人"
        assert draft.json()["assignee"]["id"] == expected


def test_one_account_fills_even_with_unrelated_handler(client, mixed, monkeypatch):
    monkeypatch.setattr(routing, "has_pending", lambda *a: True)  # 还有客户消息等回复
    _msg(client, GROUP, sender="lisi")
    assert mixed.users[MID].post("/api/conversations/start", json=BODY).status_code == 201
    with db.SessionLocal(autoflush=False) as s:
        s.execute(update(SendAgent).where(SendAgent.agent_id != "小易").values(takes_groups=False))
        s.commit()
        assert routing.assign_waiting(s) == 1
    assert _by_team(client) == {MID: NAMES[MID], BI: NAMES[BI]}


def test_handler_order_fallback_and_recent_workload(client):
    a, _ = _member(client, "A同事", BI)
    b, _ = _member(client, "B同事", BI)
    now = datetime.now(timezone.utc)
    with db.SessionLocal(autoflush=False) as s:
        first, second = [s.get(Staff, uuid.UUID(i)) for i in (a, b)]
        conv = Conversation(channel=W, group_id=GROUP, opened_at=now - timedelta(days=3), ended_at=now)
        s.add(conv)
        s.flush()
        row = routing.add_handler(s, conv, first, None, at=now)
        assert routing.add_handler(s, conv, first, first.team_id) is row
        assert routing.slot_team(s, row) == first.team_id
        routing.add_handler(s, conv, second, second.team_id, at=now - timedelta(days=2))
        assert [r.staff_id for r in routing.handler_rows(conv)] == [second.id, first.id]
        s.commit()
        assert routing.open_counts(s) == {}
        assert routing.pick(s, W, GROUP).id == second.id  # 只看近一天接手的次数，不看会话开始时间
        row.assigned_at = now - timedelta(days=2)
        s.commit()
        s.expire_all()
        assert [r.staff_id for r in routing.handler_rows(conv)] == sorted([first.id, second.id])


def test_early_schema_migrates_only_existing_columns_without_dual_write(client):
    """只有一个旧处理人列的库也能升级。指定 MySQL 测试库时覆盖旧列非空的情况。"""
    engine = db.engine
    mysql = engine.dialect.name == "mysql"
    inspector = inspect(engine)
    assert not set(db._OLD_HANDLER_COLUMNS).intersection(c["name"] for c in inspector.get_columns("conversations"))
    assert set(inspector.get_pk_constraint("conversation_handlers")["constrained_columns"]) == {
        "conversation_id", "staff_id"}
    assert {fk["referred_table"]: fk["options"].get("ondelete")
            for fk in inspector.get_foreign_keys("conversation_handlers")} == {
        "conversations": "CASCADE", "staff": "CASCADE"}
    sid, _ = _member(client, "原负责人", BI)
    sid = uuid.UUID(sid)
    with db.SessionLocal() as s:
        original = Conversation(channel=W, group_id="wrOld")
        s.add(original)
        s.commit()
    old = table("conversations", column("id", Uuid()), column("assignee_id", Uuid()))
    with engine.begin() as conn:
        typ = Uuid().compile(dialect=conn.dialect)
        conn.execute(text(f"ALTER TABLE conversations ADD COLUMN assignee_id {typ}"))
        conn.execute(old.update().where(old.c.id == original.id).values(assignee_id=sid))
        if mysql:
            conn.execute(text(f"ALTER TABLE conversations MODIFY COLUMN assignee_id {typ} NOT NULL "
                              "COMMENT '旧处理人', ADD FOREIGN KEY (assignee_id) REFERENCES staff(id) ON DELETE CASCADE"))
    db.init_db()
    if mysql:
        inspector = inspect(engine)
        col = next(c for c in inspector.get_columns("conversations") if c["name"] == "assignee_id")
        assert col["nullable"] and col["comment"] == "旧处理人"
        fk = next(k for k in inspector.get_foreign_keys("conversations") if k["constrained_columns"] == ["assignee_id"])
        assert fk["referred_table"] == "staff" and fk["options"]["ondelete"] == "CASCADE"
    with db.SessionLocal() as s:
        migrated = s.get(Conversation, original.id)
        assert routing.handlers(migrated) == {sid}
        assert migrated.handlers[0].assigned_at == migrated.opened_at
        routing.remove_handler(s, migrated, sid)
        s.commit()
        new = routing.open_conversation(s, W, GROUP)
        assert routing.handlers(new) == {sid}
        assert dict(s.execute(select(old.c.id, old.c.assignee_id)).all()) == {original.id: sid, new.id: None}


def test_migrate_old_handlers_and_fill_two_missing_teams(monkeypatch):
    """用旧表的 32 位编号和空时间，跨批次迁移。旧库里两个人都在中台运维。"""
    engine = db.make_engine("sqlite+pysqlite:///:memory:")
    monkeypatch.setattr(db, "engine", engine)
    monkeypatch.setattr(routing, "has_pending", lambda *a: True)  # 老会话都还有客户消息等回复
    monkeypatch.setattr(send_queue, "_directory_member_ids", lambda *a, **kw: set(ACCOUNTS.values()))
    with engine.begin() as conn:
        conn.execute(text("""CREATE TABLE conversations (
            id CHAR(32) PRIMARY KEY, channel VARCHAR(16), group_id VARCHAR(128), opened_at DATETIME,
            ended_at DATETIME, ended_by VARCHAR(64), closed_count INTEGER DEFAULT 0,
            assignee_id CHAR(32), assigned_at DATETIME, co_assignee_id CHAR(32),
            co_assigned_at DATETIME, left_team_id CHAR(32))"""))
        conn.execute(text("CREATE TABLE conversation_joins (id CHAR(32) PRIMARY KEY, side VARCHAR(16) NOT NULL)"))
    db.Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as s:
        teams = {t: Team(name=t) for t in ACCOUNTS}
        s.add_all(teams.values())
        s.flush()
        for team, name in ACCOUNTS.items():
            s.add(SendAgent(agent_id=name, account_id=name, takes_groups=True, team_id=teams[team].id))
        a, b, bi, mid = [Staff(name=name, username=name, team_id=teams[t].id, password_hash="x",
                              last_seen=datetime.now(timezone.utc))
                         for name, t in [("甲", MID_OPS), ("乙", MID_OPS), ("丙", BI), ("丁", MID)]]
        s.add_all([a, b, bi, mid])
        s.commit()
    opened, given, later = [datetime(2026, 12, 10, 8, m, 0, 123456) for m in (1, 2, 3)]
    ids = [uuid.UUID(int=i + 1) for i in range(507)]
    legacy = []
    for i, cid in enumerate(ids):
        legacy.append(dict(id=cid.hex, gid=GROUP if not i else str(i), opened=opened,
                           ended=None if i < 4 else later, main=a.id.hex, at=None, other=None, extra=None, left=None))
    legacy[0].update(other=b.id.hex, at=given)
    legacy[1].update(other=a.id.hex, left=teams[MID].id.hex)
    legacy[2].update(main=None, other=b.id.hex)
    legacy[3].update(main=None)
    legacy[4].update(other=uuid.uuid4().hex)  # 找不到对应成员的旧记录不能阻断其余会话
    legacy[-1].update(other=b.id.hex, extra=later, left=teams[BI].id.hex)
    for row in legacy:
        for field in ("opened", "ended", "at", "extra"):
            if row[field]:
                row[field] = row[field].isoformat(" ")
    with engine.begin() as conn:
        conn.execute(text("""INSERT INTO conversations
            (id, channel, group_id, opened_at, ended_at, assignee_id, assigned_at, co_assignee_id, co_assigned_at, left_team_id)
            VALUES (:id, 'WECOM', :gid, :opened, :ended, :main, :at, :other, :extra, :left)"""), legacy)

    batches = []

    def interrupt(conn, cursor, statement, params, context, many):
        if statement.startswith("INSERT INTO conversation_handlers"):
            batches.append(len(params))
            if len(batches) == 2:
                raise RuntimeError("第二批中断")

    event.listen(engine, "before_cursor_execute", interrupt)
    try:
        with pytest.raises(RuntimeError, match="第二批中断"):
            db.init_db()
    finally:
        event.remove(engine, "before_cursor_execute", interrupt)
    with engine.connect() as conn:
        assert not conn.scalar(select(ConversationHandler.staff_id))
        assert not conn.scalar(select(Conversation.left_teams).where(Conversation.id == ids[1]))
    db.init_db()
    assert "team_name" in {c["name"] for c in inspect(engine).get_columns("conversation_joins")}
    with Session(engine, autoflush=False) as s:
        assert len(s.scalars(select(ConversationHandler)).all()) == len(ids) + 1
        conv = s.get(Conversation, ids[0])
        assert {(r.staff_id, r.team_id, r.assigned_at) for r in conv.handlers} == {
            (p.id, teams[MID_OPS].id, given) for p in (a, b)}
        same = s.get(Conversation, ids[1])
        assert routing.handlers(same) == {a.id} and same.left_teams == [str(teams[MID].id)]
        assert routing.handlers(s.get(Conversation, ids[2])) == {b.id}
        assert s.get(Conversation, ids[2]).handlers[0].assigned_at == opened
        assert not s.get(Conversation, ids[3]).handlers
        ended = s.get(Conversation, ids[-1])
        assert [(r.staff_id, r.assigned_at) for r in ended.handlers] == [(a.id, opened), (b.id, later)]
        assert not ended.left_teams
        assert routing.assign_waiting(s) == 4
        assert routing.handlers(conv) == {a.id, b.id, bi.id, mid.id}
        assert routing.handlers(same) == {a.id, bi.id}
        assert len(s.get(Conversation, ids[3]).handlers) == 3
        same.left_teams = None
        s.commit()
        count = len(s.scalars(select(ConversationHandler)).all())
    db.init_db()
    with Session(engine) as s:
        assert len(s.scalars(select(ConversationHandler)).all()) == count
        assert not s.get(Conversation, ids[1]).left_teams
        assert routing.handlers(s.get(Conversation, ids[0])) == {a.id, b.id, bi.id, mid.id}
    # 处理人全部交出后，新表又变空，不能从旧列把他们或已清除的结束标记搬回来。
    with engine.begin() as conn:
        conn.execute(ConversationHandler.__table__.delete())
    db.init_db()
    with Session(engine) as s:
        assert not s.scalar(select(ConversationHandler))
        assert not s.get(Conversation, ids[1]).left_teams
    engine.dispose()
