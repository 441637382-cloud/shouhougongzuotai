"""「开发」角色和分组（12-08 用户要求）：只看运营看板，别的页面、会话、分配都看不到，也不接会话、不接工单。"""

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app.main import app

CUSTOMER = "wmAbCdEfGhIjKlMnOpQrStUvWxYz012345"
T0 = datetime.now(timezone.utc) - timedelta(hours=1)
_n = iter(range(10_000))


def _teams(client):
    return {t["name"]: t for t in client.get("/api/teams").json()}


def _member(client, name, team, role="support"):
    """加一个成员并登录（登录了就算在线），返回 (成员 id, 这个成员的客户端)。"""
    username = f"dev{next(_n)}"
    r = client.post("/api/staff", json={"name": name, "username": username, "password": "secret-123",
                                        "role": role, "team_id": _teams(client)[team]["id"]})
    assert r.status_code == 201, r.text
    c = TestClient(app)
    assert c.post("/api/auth/login", json={"username": username, "password": "secret-123"}).status_code == 200
    return r.json()["id"], c


def _msg(client, group, sender=CUSTOMER):
    n = next(_n)
    r = client.post("/api/messages", json={
        "channel": "wecom", "external_id": f"{group}-{n}", "group_id": group, "group_name": f"{group}群",
        "is_external_group": True, "sender_id": sender, "content": f"问题{n}",
        "sent_at": (T0 + timedelta(seconds=n)).isoformat(),
    })
    assert r.status_code == 201, r.text


def _assignee(client, group):
    g = next((g for g in client.get("/api/groups").json() if g["group_id"] == group), None)
    return g["handlers"][0]["name"] if g and g["handlers"] else None


def test_dev_team_is_there_and_marked(client):
    teams = _teams(client)
    assert teams["开发"]["is_dev"] is True
    assert not teams["BI 组"]["is_dev"] and not teams["中台组"]["is_dev"]
    assert list(teams)[-1] == "开发"  # 排在最后


def test_developer_only_sees_ops_dashboard(client):
    dev_id, dev = _member(client, "程序员甲", "开发", role="developer")
    me = dev.get("/api/auth/me").json()
    assert me["role"] == "developer" and me["team"]["name"] == "开发"
    # 运营看板：能看（没配数据源时是 503，不是 403）、维保到期跟进能看能写
    assert dev.get("/api/ops/support/sync").status_code == 200
    assert dev.get("/api/ops/support/snapshot").status_code != 403
    assert dev.get("/api/ops/renewals").status_code == 200
    assert dev.post("/api/ops/renewals", json={"customer": "开发加的客户"}).status_code == 201
    # 别的都进不去
    for method, url in [("get", "/api/groups"), ("get", "/api/inbox"), ("get", "/api/staff"), ("get", "/api/teams"),
                        ("get", "/api/tickets/summary"), ("get", "/api/candidates/counts"), ("get", "/api/send/status"),
                        ("get", "/api/stats/adoption"), ("get", "/api/usage"), ("post", "/api/conversations/end"),
                        ("put", "/api/auth/me/status")]:
        r = getattr(dev, method)(url)
        assert r.status_code == 403, (url, r.status_code)
        assert r.json()["detail"] in ("开发只能看运营看板",), url
    # 退出照常
    assert dev.post("/api/auth/logout").status_code == 204
    assert dev.get("/api/auth/me").status_code == 401


def test_support_still_cannot_see_ops_dashboard(client):
    _member(client, "程序员甲", "开发", role="developer")
    _, tech = _member(client, "技术支持乙", "BI 组")
    assert tech.get("/api/ops/support/sync").status_code == 403
    assert tech.get("/api/ops/renewals").status_code == 403
    assert tech.get("/api/groups").status_code == 200
    # 成员列表：管理员、技术支持在前，开发排后面
    assert [s["role"] for s in client.get("/api/staff").json()] == ["admin", "support", "developer"]


def test_developer_never_gets_conversations(client):
    # 开发即使在 BI 组、在线、还挂着群负责人，也不分给他；同组在线的技术支持接
    dev_id, _ = _member(client, "程序员甲", "BI 组", role="developer")
    _msg(client, "wrNo")  # 没负责人的群：给 BI 组在线、手上最少的技术支持，开发不算
    assert _assignee(client, "wrNo") is None
    sup_id, _ = _member(client, "姜瑜", "BI 组")
    _msg(client, "wrNo2")
    assert _assignee(client, "wrNo2") == "姜瑜"
    # 不能把开发设成群负责人、不能把会话转给开发
    _msg(client, "wrNo2", sender="lisi")
    r = client.put("/api/groups/owner", json={"channel": "wecom", "group_id": "wrNo2", "owner_id": dev_id})
    assert r.status_code == 422 and "开发" in r.json()["detail"]
    r = client.post("/api/conversations/assign", json={"channel": "wecom", "group_id": "wrNo2", "staff_id": dev_id})
    assert r.status_code == 422 and "开发" in r.json()["detail"]
    assert _assignee(client, "wrNo2") == "姜瑜"


def test_support_turned_developer_hands_over_and_stops_owning(client):
    a_id, _ = _member(client, "姜瑜", "BI 组")
    b_id, _ = _member(client, "宋奔", "BI 组")
    _msg(client, "wrA", sender="lisi")
    assert client.put("/api/groups/owner", json={"channel": "wecom", "group_id": "wrA", "owner_id": a_id}).status_code == 204
    _msg(client, "wrA")
    assert _assignee(client, "wrA") == "姜瑜"
    # 姜瑜改做开发、换到开发组：手上的会话交给同组的宋奔
    dev_team = _teams(client)["开发"]["id"]
    r = client.patch(f"/api/staff/{a_id}", json={"role": "developer", "team_id": dev_team})
    assert r.status_code == 200 and r.json()["role"] == "developer"
    assert _assignee(client, "wrA") == "宋奔"
    # 群负责人还挂着他，但按没设负责人分：新会话照样给 BI 组在线的技术支持
    assert client.post("/api/conversations/end", json={"channel": "wecom", "group_id": "wrA"}).status_code == 201
    _msg(client, "wrA")
    assert _assignee(client, "wrA") == "宋奔"


def test_developer_cannot_get_tickets(client):
    dev_id, _ = _member(client, "程序员甲", "开发", role="developer")
    r = client.post("/api/tickets", json={"title": "报错", "source": "manual", "priority": "P2",
                                          "description": "看一下", "assignee_id": dev_id})
    assert r.status_code == 422 and "开发" in r.json()["detail"]


def test_last_admin_cannot_become_developer(client):
    me = client.get("/api/auth/me").json()
    r = client.patch(f"/api/staff/{me['id']}", json={"role": "developer"})
    assert r.status_code == 409
