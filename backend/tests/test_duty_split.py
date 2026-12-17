"""BI 技术支持和运维按轮分工的接口及分流回归。"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app import db, routing, send_queue
from app.ai.duty import DutyCheck
from app.ai import worker
from app.config import settings
from app.models import Channel, ConversationJoin, GroupName, GroupTeamOwner, Message, SendAgent, SendStatus, SendTask, Staff, Suggestion, Team
from tests.test_routing import _member, _owner, _group, _msg


@pytest.fixture
def split(client, monkeypatch, fake_llm):
    monkeypatch.setattr(settings, "ai_round_window_minutes", 0)
    monkeypatch.setattr(send_queue, "membership", lambda session, channel, group, agent, **kw: True)
    support_id, support = _member(client, "技术支持甲", "BI 组")
    bi = next(t["id"] for t in client.get("/api/teams").json() if t["name"] == "BI 组")
    ops = client.post("/api/teams", json={"name": "BI 运维"}).json()["id"]
    hu, hu_client = _member(client, "胡耀民", "BI 运维")
    lin, lin_client = _member(client, "林涛", "BI 运维")
    result = client.patch(f"/api/teams/{ops}", json={"lead_id": hu, "ops_for_team_id": bi})
    assert result.status_code == 200, result.text
    with db.SessionLocal() as session:
        session.add(SendAgent(agent_id="bi", team_id=uuid.UUID(bi), takes_groups=True, account_id="bi-account"))
        session.commit()
    _owner(client, "duty", support_id)
    return dict(client=client, fake=fake_llm, support=support, support_id=support_id, hu=hu_client,
                hu_id=hu, lin=lin_client, lin_id=lin, bi=bi, ops=ops)


def decide(x, value):
    x["fake"].results[DutyCheck] = DutyCheck(duty=value, reason="测试分工")


def suggestion(c):
    return c.get("/api/inbox", params={"view": "all", "group_id": "duty"}).json()[0]["suggestion"]


def test_support_and_ops_switch_and_alert_pending(split, monkeypatch):
    x = split
    delayed = []
    monkeypatch.setattr(worker, "schedule", lambda delay, fn, *args: delayed.append((fn, args)))
    since = x["support"].get("/api/alerts").json()["now"]
    decide(x, "ops")
    _msg(x["client"], "duty")
    assert suggestion(x["client"])["duty"] == "pending"
    assert x["support"].get("/api/alerts", params={"after": since}).json()["items"] == []
    delayed.pop()[0](*[uuid.UUID(suggestion(x["client"])["message_id"])])
    group = _group(x["client"], "duty")
    assert [h["name"] for h in group["handlers"]] == ["胡耀民"]
    assert _group(x["support"], "duty")["pending_count"] == 1  # 群负责人非处理人，数字不调整
    assert x["support"].get("/api/alerts", params={"after": since}).json()["items"] == []
    assert any(i["kind"] == "message" for i in x["hu"].get("/api/alerts", params={"after": since}).json()["items"])
    detail = x["hu"].get("/api/conversation", params={"channel": "wecom", "group_id": "duty"}).json()
    assert detail["joins"][0]["kind"] == "ai_switch" and detail["joins"][0]["from_name"] == "技术支持甲"
    assert detail["handlers"][0]["side"] == "ops"


def test_both_independent_counts_and_end_then_return(split):
    x = split
    decide(x, "both")
    _msg(x["client"], "duty")
    assert _group(x["support"], "duty")["pending_count"] == 1
    assert _group(x["hu"], "duty")["pending_count"] == 1
    sid = suggestion(x["client"])["id"]
    r = x["support"].post(f"/api/suggestions/{sid}/adopt", json={"send": False})
    assert r.status_code == 200, r.text
    assert r.json()["suggestion"]["sides_done"][0]["side"] == "support"
    assert _group(x["support"], "duty")["pending_count"] == 0
    assert _group(x["hu"], "duty")["pending_count"] == 1
    assert x["hu"].post(f"/api/suggestions/{sid}/side-done").status_code == 200
    assert _group(x["hu"], "duty")["pending_count"] == 0
    assert x["support"].post("/api/conversations/end", json={"channel":"wecom", "group_id":"duty"}).status_code == 201
    assert _group(x["hu"], "duty")["handlers"][0]["name"] == "胡耀民"
    decide(x, "support")
    _msg(x["client"], "duty")
    g = _group(x["client"], "duty")
    assert [h["name"] for h in g["handlers"]] == ["胡耀民", "技术支持甲"]


def test_ops_fallback_and_per_group_owner(split):
    x = split
    x["hu"].put("/api/auth/me/status", json={"status": "away"})
    with db.SessionLocal() as session:
        c = routing.current(session, Channel.WECOM, "duty")
        if not c:
            c = routing.open_conversation(session, Channel.WECOM, "duty")
        pair = routing.duty_pair(session, Channel.WECOM, "duty")
        assert routing.pick_side(session, c, "ops", pair).name == "林涛"
    x["lin"].put("/api/auth/me/status", json={"status": "away"})
    with db.SessionLocal() as session:
        c = routing.current(session, Channel.WECOM, "duty")
        pair = routing.duty_pair(session, Channel.WECOM, "duty")
        assert routing.pick_side(session, c, "ops", pair).name == "胡耀民"
        session.add(GroupTeamOwner(channel=Channel.WECOM, group_id="duty", team_id=uuid.UUID(x["ops"]), owner_id=uuid.UUID(x["lin_id"])))
        session.commit()
        assert routing.pick_side(session, c, "ops", pair).name == "林涛"
        assert send_queue.handling_team(session, session.get(Staff, uuid.UUID(x["hu_id"])), Channel.WECOM, "duty") == uuid.UUID(x["bi"])


def test_invite_permission_and_assignment_order(split):
    x = split
    decide(x, "ops")
    _msg(x["client"], "duty")
    body = {"channel": "wecom", "group_id": "duty", "side": "support"}
    r = x["hu"].post("/api/conversations/invite", json=body)
    assert r.status_code == 200, r.text
    g = _group(x["client"], "duty")
    assert [h["name"] for h in g["handlers"]] == ["胡耀民", "技术支持甲"]
    assert x["hu"].post("/api/conversations/invite", json=body).status_code == 409
    assert x["client"].post("/api/conversations/invite", json={**body, "group_id": "single:a:b"}).status_code == 409
    assert x["lin"].post("/api/conversations/invite", json={**body, "side": "ops"}).status_code == 403
    assert x["hu"].get("/api/conversation", params={"channel": "wecom", "group_id": "duty"}).json()["joins"][-1]["kind"] == "invite"


def test_visible_and_team_patch_validation(split):
    x = split
    assert _group(x["lin"], "duty") is not None
    r = x["client"].patch(f"/api/teams/{x['ops']}", json={"lead_id": x["lin_id"]})
    assert r.json()["ops_for_team_id"] == x["bi"]
    assert x["client"].patch(f"/api/teams/{x['ops']}", json={"ops_for_team_id": x["ops"]}).status_code == 422
    another = x["client"].post("/api/teams", json={"name":"另一组"}).json()["id"]
    assert x["client"].patch(f"/api/teams/{another}", json={"ops_for_team_id": x["ops"]}).status_code == 422
    assert x["client"].patch(f"/api/teams/{another}", json={"ops_for_team_id": x["bi"]}).status_code == 409


def test_support_only_then_existing_conversation_gets_ops(split):
    x = split
    decide(x, "support")
    _msg(x["client"], "duty")
    first = suggestion(x["client"])
    assert first["duty"] == "support"
    assert len(_group(x["client"], "duty")["handlers"]) == 1
    assert x["support"].post(f"/api/suggestions/{first['id']}/adopt", json={"send": False}).status_code == 200
    with db.SessionLocal() as session:
        conv = routing.current(session, Channel.WECOM, "duty")
        session.add(SendTask(channel=Channel.WECOM, group_id="duty", group_name="duty群",
                             content="回复", status=SendStatus.SENT, created_by="技术支持甲", created_at=conv.opened_at + timedelta(seconds=1)))
        session.commit()
    decide(x, "ops")
    _msg(x["client"], "duty")
    g = _group(x["client"], "duty")
    assert [h["name"] for h in g["handlers"]] == ["技术支持甲", "胡耀民"]
    assert _group(x["support"], "duty")["pending_count"] == 0
    assert _group(x["hu"], "duty")["pending_count"] == 1
    joins = x["hu"].get("/api/conversation", params={"channel":"wecom", "group_id":"duty"}).json()["joins"]
    assert joins[-1]["kind"] == "ai_add"


def test_two_accounts_switch_then_add_support(split):
    x = split
    mid, _ = _member(x["client"], "中台运维甲", "中台组")
    teams = {t["name"]: t["id"] for t in x["client"].get("/api/teams").json()}
    with db.SessionLocal() as session:
        session.add(SendAgent(agent_id="mid", team_id=uuid.UUID(teams["中台组"]), takes_groups=True, account_id="mid-account"))
        session.commit()
    decide(x, "ops")
    _msg(x["client"], "duty")
    g = _group(x["client"], "duty")
    assert {h["name"] for h in g["handlers"]} == {"胡耀民", "中台运维甲"}
    with db.SessionLocal() as session:
        conv = routing.current(session, Channel.WECOM, "duty")
        assert routing.missing_teams(session, conv) == []
    decide(x, "support")
    _msg(x["client"], "duty")
    assert suggestion(x["client"])["duty_reason"] == "测试分工"
    assert [h["name"] for h in _group(x["client"], "duty")["handlers"]] == ["中台运维甲", "胡耀民", "技术支持甲"]
    body = {"channel":"wecom", "group_id":"duty", "side":"support"}
    assert x["hu"].post("/api/conversations/invite", json=body).status_code == 409


def test_send_and_group_reply_mark_sides(split):
    from app import answered
    x = split
    decide(x, "both")
    _msg(x["client"], "duty")
    sid = uuid.UUID(suggestion(x["client"])["id"])
    with db.SessionLocal() as session:
        conv = routing.current(session, Channel.WECOM, "duty")
        task = SendTask(channel=Channel.WECOM, group_id="duty", group_name="duty群", content="回复",
                        status=SendStatus.SENT, created_by="技术支持甲", created_at=conv.opened_at + timedelta(seconds=3))
        session.add(task)
        session.flush()
        answered.after_sent(session, task)
        session.commit()
        sug = session.get(Suggestion, sid)
        assert sug.sides_done[0]["side"] == "support" and sug.sides_done[0]["how"] == "reply"
    assert _group(x["hu"], "duty")["pending_count"] == 1
    # 新一轮直接在群内回，双方都完成
    _msg(x["client"], "duty")
    sid2 = uuid.UUID(suggestion(x["client"])["id"])
    _msg(x["client"], "duty", sender="lisi")
    with db.SessionLocal() as session:
        assert {p["side"] for p in session.get(Suggestion, sid2).sides_done} == {"support", "ops"}


def test_classification_error_defaults_support(split, monkeypatch):
    from app.ai import duty
    x = split
    def fail(*args, **kwargs):
        raise RuntimeError("unavailable")
    monkeypatch.setattr(duty, "classify", fail)
    _msg(x["client"], "duty")
    sug = suggestion(x["client"])
    assert sug["duty"] == "support" and sug["duty_reason"] == "AI 没判断出来，先给技术支持"
    assert _group(x["client"], "duty")["handlers"][0]["name"] == "技术支持甲"


def test_ops_send_task_uses_bi_team_and_account(split, monkeypatch):
    from tests.test_sending import _online
    x = split
    monkeypatch.setattr(settings, "send_agent_token", "test-token")
    monkeypatch.setattr(settings, "send_min_interval_seconds", 0)
    _online(x["client"], agent="bi")
    decide(x, "ops")
    _msg(x["client"], "duty")
    result = x["hu"].post("/api/conversations/send", json={"channel":"wecom", "group_id":"duty", "content":"正在检查服务器"})
    assert result.status_code == 201, result.text
    with db.SessionLocal() as session:
        task = session.get(SendTask, uuid.UUID(result.json()["id"]))
        assert task.team_id == uuid.UUID(x["bi"])
        assert task.assigned_agent == "bi"


def test_self_join_and_other_side_end_marks_both(split):
    x = split
    decide(x, "support")
    _msg(x["client"], "duty")
    r = x["lin"].post("/api/conversations/invite", json={"channel":"wecom", "group_id":"duty", "side":"ops", "staff_id":x["lin_id"]})
    assert r.status_code == 200, r.text
    decide(x, "both")
    _msg(x["client"], "duty")
    sid = uuid.UUID(suggestion(x["client"])["id"])
    assert x["support"].post("/api/conversations/end", json={"channel":"wecom", "group_id":"duty"}).status_code == 201
    with db.SessionLocal() as session:
        done = session.get(Suggestion, sid).sides_done
        assert done[0]["side"] == "support" and done[0]["how"] == "end"
    assert _group(x["lin"], "duty")["pending_count"] == 1


def test_round_waits_for_latest_and_writes_all_suggestions(split, monkeypatch):
    x = split
    monkeypatch.setattr(settings, "ai_round_window_minutes", 5)
    queue = []
    monkeypatch.setattr(worker, "schedule", lambda delay, fn, *args: queue.append((fn, args)))
    decide(x, "both")
    _msg(x["client"], "duty")
    _msg(x["client"], "duty")
    first, last = queue[:2]
    first[0](*first[1])
    with db.SessionLocal() as session:
        rows = session.scalars(select(Suggestion).where(Suggestion.duty == "pending")).all()
        assert len(rows) == 2
    last[0](*last[1])
    with db.SessionLocal() as session:
        rows = session.scalars(select(Suggestion)).all()
        assert len(rows) == 2 and {s.duty for s in rows} == {"both"}
        assert all(s.duty_at and s.duty_reason == "测试分工" for s in rows)
    assert _group(x["support"], "duty")["pending_count"] == 2
    sid = suggestion(x["client"])["id"]
    assert x["support"].post(f"/api/suggestions/{sid}/adopt", json={"send":False}).status_code == 200
    assert _group(x["support"], "duty")["pending_count"] == 0
    assert _group(x["hu"], "duty")["pending_count"] == 2


def test_none_and_disabled_classification_leave_routing_alone(split, monkeypatch):
    x = split
    decide(x, "none")
    _msg(x["client"], "duty")
    assert suggestion(x["client"])["duty"] == "none"
    assert _group(x["client"], "duty")["handlers"][0]["name"] == "技术支持甲"
    assert len(_group(x["client"], "duty")["handlers"]) == 1
    monkeypatch.setattr(settings, "ai_duty_enabled", False)
    _msg(x["client"], "duty")
    assert suggestion(x["client"])["duty"] is None


def test_takeover_replaces_only_same_side(split):
    x = split
    decide(x, "both")
    _msg(x["client"], "duty")
    r = x["lin"].post("/api/conversations/take-over", json={"channel":"wecom", "group_id":"duty"})
    assert r.status_code == 200 and r.json()["previous"]["name"] == "胡耀民"
    g = _group(x["client"], "duty")
    assert [h["name"] for h in g["handlers"]] == ["技术支持甲", "林涛"]


def test_takeover_from_other_side_takes_own_side(split):
    """泡泡 #69：BI 组的人从运维手里「我来接」，按技术支持那一份接，不被当成运维；反过来也一样。"""
    x = split
    decide(x, "ops")
    _msg(x["client"], "duty")
    assert [h["name"] for h in _group(x["client"], "duty")["handlers"]] == ["胡耀民"]
    _, jiang = _member(x["client"], "姜瑜", "BI 组")
    r = jiang.post("/api/conversations/take-over", json={"channel": "wecom", "group_id": "duty"})
    assert r.status_code == 200 and r.json()["previous"]["name"] == "胡耀民"
    detail = jiang.get("/api/conversation", params={"channel": "wecom", "group_id": "duty"}).json()
    assert [(h["name"], h["side"]) for h in detail["handlers"]] == [("姜瑜", "support")]
    r = x["lin"].post("/api/conversations/take-over", json={"channel": "wecom", "group_id": "duty"})
    assert r.status_code == 200 and r.json()["previous"]["name"] == "姜瑜"
    detail = x["lin"].get("/api/conversation", params={"channel": "wecom", "group_id": "duty"}).json()
    assert [(h["name"], h["side"]) for h in detail["handlers"]] == [("林涛", "ops")]


def test_assigned_preview_and_alerts_only_matching_side(split):
    x = split
    decide(x, "support")
    _msg(x["client"], "duty")
    with db.SessionLocal() as session:
        sug = session.scalar(select(Suggestion))
        sug.created_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        sug.duty_at = sug.created_at
        session.commit()
    since = x["hu"].get("/api/alerts").json()["now"]
    body = {"channel":"wecom", "group_id":"duty", "side":"ops"}
    assert x["support"].post("/api/conversations/invite", json=body).status_code == 200
    items = x["hu"].get("/api/alerts", params={"after":since}).json()["items"]
    assert any(i["kind"] == "assigned" and i["preview"] == "技术支持甲 拉你一起处理" for i in items)
    since = datetime.now(timezone.utc).isoformat()
    _msg(x["client"], "duty")
    message_id = suggestion(x["client"])["message_id"]
    support_items = x["support"].get("/api/alerts", params={"after":since}).json()["items"]
    ops_items = x["hu"].get("/api/alerts", params={"after":since}).json()["items"]
    assert any(i["id"] == message_id for i in support_items)
    assert not any(i["id"] == message_id for i in ops_items)


def test_inflight_workbench_message_does_not_finish_other_side(split, monkeypatch):
    from types import SimpleNamespace
    from app import answered
    x = split
    decide(x, "both")
    _msg(x["client"], "duty")
    sid = uuid.UUID(suggestion(x["client"])["id"])
    with db.SessionLocal() as session:
        conv = routing.current(session, Channel.WECOM, "duty")
        task = SendTask(channel=Channel.WECOM, group_id="duty", group_name="duty群", content="回复",
                        status=SendStatus.SENDING, created_by="技术支持甲", agent_id="bi",
                        created_at=conv.opened_at + timedelta(seconds=1), claimed_at=conv.opened_at + timedelta(seconds=1))
        session.add(task)
        session.commit()
        task_id = task.id
    def match(session, tasks):
        assert tasks[0].status == SendStatus.SENT
        msg = session.scalar(select(Message).where(Message.sender_id == "lisi").order_by(Message.sent_at.desc()))
        return {task_id: SimpleNamespace(messages=[msg])}
    monkeypatch.setattr(send_queue, "landed", match)
    _msg(x["client"], "duty", sender="lisi")
    with db.SessionLocal() as session:
        assert session.get(Suggestion, sid).sides_done is None
        answered.after_sent(session, session.get(SendTask, task_id))
        session.commit()
        assert [row["side"] for row in session.get(Suggestion, sid).sides_done] == ["support"]


def test_duty_decision_time_makes_old_pending_message_alert(split, monkeypatch):
    x = split
    queue = []
    monkeypatch.setattr(worker, "schedule", lambda delay, fn, *args: queue.append((fn, args)))
    decide(x, "ops")
    _msg(x["client"], "duty")
    with db.SessionLocal() as session:
        sug = session.scalar(select(Suggestion))
        sug.created_at = datetime.now(timezone.utc) - timedelta(minutes=2)
        session.commit()
    since = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat()
    fn, args = queue.pop()
    fn(*args)
    assert any(i["kind"] == "message" for i in x["hu"].get("/api/alerts", params={"after": since}).json()["items"])


def test_mixed_group_with_platform_first_switches_bi_handler(split):
    x = split
    _member(x["client"], "平台处理人", "中台组")
    mid = next(t["id"] for t in x["client"].get("/api/teams").json() if t["name"] == "中台组")
    with db.SessionLocal() as session:
        session.add(GroupName(channel=Channel.WECOM, group_id="duty", name="BD BI 群"))
        session.add(SendAgent(agent_id="mid", team_id=uuid.UUID(mid), takes_groups=True, account_id="mid-account"))
        session.commit()
    decide(x, "ops")
    _msg(x["client"], "duty")
    g = _group(x["client"], "duty")
    assert g["handlers"][0]["name"] == "平台处理人"
    assert g["handlers"][1]["name"] == "胡耀民"
    joins = x["hu"].get("/api/conversation", params={"channel":"wecom", "group_id":"duty"}).json()["joins"]
    assert joins[-1]["kind"] == "ai_switch" and joins[-1]["from_name"] == "技术支持甲"


def test_start_joins_opposite_side_and_release_keeps_other_handler(split):
    x = split
    decide(x, "ops")
    _msg(x["client"], "duty")
    body = {"channel": "wecom", "group_id": "duty"}
    assert x["support"].post("/api/conversations/start", json=body).status_code == 201
    g = _group(x["client"], "duty")
    assert [h["name"] for h in g["handlers"]] == ["胡耀民", "技术支持甲"]
    detail = x["support"].get("/api/conversation", params=body).json()
    assert detail["joins"][-1]["kind"] == "invite" and detail["joins"][-1]["by_name"] == "技术支持甲"
    with db.SessionLocal() as session:
        person = session.get(Staff, uuid.UUID(x["support_id"]))
        person.active = False
        session.flush()
        assert routing.release(session, person) == 1
        session.commit()
        conv = routing.current(session, Channel.WECOM, "duty")
        assert routing.handlers(conv) == {uuid.UUID(x["hu_id"])}


def test_handled_while_pending_clears_duty(split, monkeypatch):
    """AI 排队期间已经有人处理了这一轮：不再判分工，也不能让「待判分工」一直挡着提醒。"""
    x = split
    delayed = []
    monkeypatch.setattr(worker, "schedule", lambda delay, fn, *args: delayed.append((fn, args)))
    since = x["support"].get("/api/alerts").json()["now"]
    decide(x, "ops")
    _msg(x["client"], "duty")
    sug = suggestion(x["client"])
    assert sug["duty"] == "pending"
    assert x["support"].post(f"/api/suggestions/{sug['id']}/dismiss", json={}).status_code == 200
    # 已经处理掉的「待判分工」不挡提醒
    items = x["support"].get("/api/alerts", params={"after": since}).json()["items"]
    assert any(i["kind"] == "assigned" and i["group_id"] == "duty" for i in items)
    fn, args = delayed.pop()
    fn(*args)
    assert suggestion(x["client"])["duty"] is None
    g = _group(x["client"], "duty")
    assert [h["name"] for h in g["handlers"]] == ["技术支持甲"]
