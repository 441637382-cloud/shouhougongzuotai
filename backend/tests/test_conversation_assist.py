"""点名请同事协助（泡泡 #57 王博，像七鱼的申请协助）：自己照常处理，对方进来一起看、能帮着回，不占哪个组的那一份。"""
from datetime import datetime, timedelta, timezone

from app import db, routing
from app.api import conversations
from app.metrics.common import Directory
from app.models import Channel
from tests.test_per_team_handlers import BODY, GROUP, MID, NAMES, mixed  # noqa: F401  mixed 是夹具
from tests.test_routing import _end, _end_by, _group, _member, _msg, _todo_ids

W = Channel.WECOM


def _assist(c, staff_id):
    return c.post("/api/conversations/assist", json={**BODY, "staff_id": staff_id})


def _rows(client):
    return {h["name"]: h for h in _group(client, GROUP)["handlers"]}


def test_assist_joins_without_taking_a_team_slot(client, mixed, monkeypatch):
    _msg(client, GROUP)
    me = mixed.users[MID]
    helper_id, helper = _member(client, "中台乙", MID)
    monkeypatch.setattr(conversations, "ALERT_OVERLAP", timedelta(0))  # 客户消息在请协助之前，这次只报「请你协助」
    after = datetime.now(timezone.utc).isoformat()

    r = _assist(me, helper_id)
    assert r.status_code == 200, r.text
    assert r.json()["name"] == "中台乙"
    rows = _rows(client)
    assert rows["中台乙"]["assist"] is True and rows["中台乙"]["team_id"] is None
    assert rows[NAMES[MID]]["assist"] is False and rows[NAMES[MID]]["team_id"] == mixed.teams[MID]
    # 协助的人看得到这个群，在他的待处理里，并收到「谁请你协助」的提醒
    assert GROUP in _todo_ids(helper)
    items = helper.get("/api/alerts", params={"after": after}).json()["items"]
    assert any(i["kind"] == "assigned" and i["preview"] == f"{NAMES[MID]} 请你协助" for i in items)
    # 聊天记录里留一条「谁请谁协助」
    detail = client.get("/api/conversation", params=BODY).json()
    assert any(j["kind"] == "assist" and j["staff_name"] == "中台乙" and j["by_name"] == NAMES[MID]
               for j in detail["joins"])
    # 不占中台组的那一份：中台组照旧算中台甲负责，按组拉人、补人不受影响
    with db.SessionLocal() as s:
        conv = routing.current(s, W, GROUP)
        assert routing.missing_teams(s, conv) == []
        assert len(routing.handler_rows(conv)) == 4
        assert "中台乙" not in {r.staff.name for r in routing.primary_rows(conv)} and len(routing.primary_rows(conv)) == 3
        # 运营统计、会话监控不把协助的人算成接待的人
        assert helper_id not in {str(x) for x in Directory(s).handlers[conv.id]}

    # 重复请、请自己、请管理员都不行
    assert _assist(me, helper_id).status_code == 409
    assert _assist(me, mixed.ids[MID]).status_code == 422
    admin_id = client.get("/api/auth/me").json()["id"]
    assert _assist(me, admin_id).status_code == 422
    # 没在处理、也不是群负责人的同事不能替别人请
    _, outsider = _member(client, "中台丙", MID)
    assert _assist(outsider, helper_id).status_code in (403, 409)


def test_helper_end_only_leaves_and_last_primary_ends_all(client, mixed):
    _msg(client, GROUP)
    helper_id, helper = _member(client, "中台乙", MID)
    assert _assist(mixed.users[MID], helper_id).status_code == 200

    # 协助的人点结束：只是自己退出，不算中台组点了结束
    out = _end_by(helper, GROUP)
    assert out["ended_at"] is None and "中台乙" not in out["handed_to"]
    with db.SessionLocal() as s:
        conv = routing.current(s, W, GROUP)
        assert conv is not None and not conv.left_teams
        assert "中台乙" not in {r.staff.name for r in routing.handler_rows(conv)}
    # 会话里记一笔「中台乙 结束了协助」（泡泡 #80）
    joins = client.get("/api/conversation", params={"channel": "wecom", "group_id": GROUP}).json()["joins"]
    assert [(j["staff_name"], j["reason"]) for j in joins if j["kind"] == "leave"] == [("中台乙", "assist")]

    # 再请一次；负责的人一个个结束，最后一位结束时整个会话结束，协助的人跟着结束
    assert _assist(mixed.users[MID], helper_id).status_code == 200
    primaries = [n for n, h in _rows(client).items() if not h["assist"]]
    users = {NAMES[t]: u for t, u in mixed.users.items()}
    for name in primaries[:-1]:
        assert _end_by(users[name], GROUP)["ended_at"] is None
    assert _end_by(users[primaries[-1]], GROUP)["ended_at"] is not None
    with db.SessionLocal() as s:
        assert routing.current(s, W, GROUP) is None
    assert _end(helper, GROUP).status_code == 403  # 会话结束后协助的人就看不到这个群了


def test_take_over_takes_the_team_share_not_the_helper(client, mixed):
    _msg(client, GROUP)
    helper_id, _ = _member(client, "中台乙", MID)
    assert _assist(mixed.users[MID], helper_id).status_code == 200
    _, other = _member(client, "中台丙", MID)
    r = other.post("/api/conversations/take-over", json=BODY)
    assert r.status_code == 200, r.text
    rows = _rows(client)
    assert NAMES[MID] not in rows
    assert rows["中台丙"]["assist"] is False and rows["中台丙"]["team_id"] == mixed.teams[MID]
    assert rows["中台乙"]["assist"] is True


def test_helper_transfers_own_share_as_assist(client, mixed):
    _msg(client, GROUP)
    helper_id, helper = _member(client, "中台乙", MID)
    assert _assist(mixed.users[MID], helper_id).status_code == 200
    other_id, _ = _member(client, "中台丙", MID)
    r = helper.post("/api/conversations/assign", json={**BODY, "staff_id": other_id})
    assert r.status_code == 200, r.text
    rows = _rows(client)
    assert "中台乙" not in rows and rows["中台丙"]["assist"] is True
