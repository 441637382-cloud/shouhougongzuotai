"""新消息提醒：只报分给我的会话里的客户新消息、新转给我的会话；管理员另外只报等他分配的会话。"""

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from sqlalchemy import select

from app import db
from app.main import app
from app.models import Suggestion

CUSTOMER = "wmAbCdEfGhIjKlMnOpQrStUvWxYz012345"
T0 = datetime.now(timezone.utc) - timedelta(hours=1)
_n = iter(range(10_000))


def _msg(client, group, sender=CUSTOMER, content=None):
    n = next(_n)
    r = client.post("/api/messages", json={
        "channel": "wecom", "external_id": f"{group}-{n}", "group_id": group, "group_name": f"{group}群",
        "is_external_group": True, "sender_id": sender, "sender_name": "客户张三" if sender == CUSTOMER else "李四",
        "content": content or f"问题{n}", "sent_at": (T0 + timedelta(seconds=n)).isoformat(),
    })
    assert r.status_code == 201, r.text


def _member(client, name, team="BI 组", online=True):
    teams = {t["name"]: t["id"] for t in client.get("/api/teams").json()}
    username = f"u{next(_n)}"
    r = client.post("/api/staff", json={"name": name, "username": username, "password": "secret-123",
                                        "role": "support", "team_id": teams[team]})
    assert r.status_code == 201, r.text
    c = TestClient(app)
    if online:
        assert c.post("/api/auth/login", json={"username": username, "password": "secret-123"}).status_code == 200
    return r.json()["id"], c


def _owner(client, group, staff_id):
    _msg(client, group, sender="lisi")  # 员工先在群里说过话，工作台才知道有这个群
    r = client.put("/api/groups/owner", json={"channel": "wecom", "group_id": group, "owner_id": staff_id})
    assert r.status_code == 204, r.text


def _start(c):
    r = c.get("/api/alerts")
    assert r.status_code == 200, r.text
    assert r.json()["items"] == []
    return r.json()["now"]


def _alerts(c, after):
    r = c.get("/api/alerts", params={"after": after})
    assert r.status_code == 200, r.text
    return r.json()["items"]


def test_only_my_conversations(client):
    jy, jy_c = _member(client, "姜瑜")
    sb, sb_c = _member(client, "宋奔")
    _owner(client, "wrA", jy)
    _owner(client, "wrB", sb)
    t_jy, t_sb, t_admin = _start(jy_c), _start(sb_c), _start(client)
    _msg(client, "wrA", content="报表导出\n一直转圈")
    _msg(client, "wrB")
    _msg(client, "wrA", sender="lisi")  # 我方的发言不报

    items = _alerts(jy_c, t_jy)
    assert [(i["kind"], i["group_id"]) for i in items] == [("message", "wrA")]
    assert items[0]["group_name"] == "wrA群" and items[0]["sender_name"] == "客户张三"
    assert items[0]["preview"] == "报表导出 一直转圈"
    assert [i["group_id"] for i in _alerts(sb_c, t_sb)] == ["wrB"]
    # 管理员不因为分给别人的会话被提醒
    assert _alerts(client, t_admin) == []
    # 没登录不行
    assert TestClient(app).get("/api/alerts").status_code == 401


def test_after_cursor_and_overlap(client):
    jy, jy_c = _member(client, "姜瑜")
    _owner(client, "wrA", jy)
    _msg(client, "wrA")
    # 起点以前的不报（往前多看的几秒里的，由页面按 id 去重）
    later = (datetime.now(timezone.utc) + timedelta(seconds=10)).isoformat()
    assert _alerts(jy_c, later) == []
    first = _alerts(jy_c, (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat())
    assert len(first) == 1 and first[0]["kind"] == "message"
    # 太久以前的起点只往回看两小时
    assert len(_alerts(jy_c, "2020-01-01T00:00:00+00:00")) == 1


def test_admin_alerted_for_unassigned(client):
    _member(client, "姜瑜", online=False)
    t_admin = _start(client)
    _msg(client, "wrA")  # 没有负责人、没人在线：等管理员分配
    items = _alerts(client, t_admin)
    assert [(i["kind"], i["group_id"]) for i in items] == [("unassigned", "wrA")]


def test_transfer_to_me(client):
    jy, jy_c = _member(client, "姜瑜")
    sb, sb_c = _member(client, "宋奔")
    _owner(client, "wrA", jy)
    _msg(client, "wrA")
    with db.SessionLocal() as session:  # 这条是一分钟前来的，早就报给姜瑜了
        for sug in session.scalars(select(Suggestion)):
            sug.created_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        session.commit()
    t_sb = _start(sb_c)
    r = jy_c.post("/api/conversations/assign", json={"channel": "wecom", "group_id": "wrA", "staff_id": sb})
    assert r.status_code == 200, r.text
    items = _alerts(sb_c, t_sb)
    assert [(i["kind"], i["group_id"], i["group_name"]) for i in items] == [("assigned", "wrA", "wrA群")]
    assert items[0]["preview"] == "姜瑜 把会话转给你"
    # 客户再发消息：报消息，不再另报转来
    _msg(client, "wrA")
    kinds = [i["kind"] for i in _alerts(sb_c, t_sb)]
    assert kinds == ["message"]


def test_started_by_me_not_alerted(client):
    jy, jy_c = _member(client, "姜瑜")
    _msg(client, "wrA", sender="lisi")
    t = _start(jy_c)
    assert jy_c.post("/api/conversations/start", json={"channel": "wecom", "group_id": "wrA"}).status_code == 201
    assert _alerts(jy_c, t) == []
