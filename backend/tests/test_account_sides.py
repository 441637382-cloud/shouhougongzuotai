"""会话页按看的人自己组用的号分左右（泡泡 #44 楚展航、用户 12-18 定）。

中台技术支持用平台-小帆、中台运维用平台-小数、BI 组（含 BI 运维）用小易：本组号发的放右边，不管是组里哪位同事用它发的；
别的组的号放左边、标是哪个组的号；同事自己的企业微信号、客户都不算我方号。
"""

import itertools
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app import db, send_queue
from app.config import settings
from app.main import app
from app.models import Message, SendAgent, SendStatus, SendTask, SyncCursor

TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
GROUP = "wrMIX"
T0 = datetime.now(timezone.utc) - timedelta(hours=1)
_n = itertools.count(1)


@pytest.fixture()
def setup(client, monkeypatch):
    monkeypatch.setattr(settings, "send_agent_token", TOKEN)
    teams = {t["name"]: t["id"] for t in client.get("/api/teams").json()}
    teams["中台运维"] = client.post("/api/teams", json={"name": "中台运维"}).json()["id"]
    teams["BI 运维"] = client.post("/api/teams", json={"name": "BI 运维"}).json()["id"]
    assert client.patch(f"/api/teams/{teams['BI 运维']}", json={"ops_for_team_id": teams["BI 组"]}).status_code == 200
    for agent, account, team in (("pc1", "xiaoyi", "BI 组"), ("pc2", "xiaoshu", "中台运维"), ("pc3", "xiaofan", "中台组")):
        assert client.post("/api/agent/heartbeat", headers=AUTH, json={"agent_id": agent, "wecom_ready": True}).status_code == 200
        r = client.patch(f"/api/send/agents/{agent}", json={"account_id": account, "team_id": teams[team]})
        assert r.status_code == 200, r.text
    return teams


def _msg(client, sender, name, content):
    n = next(_n)
    r = client.post("/api/messages", json={
        "channel": "wecom", "external_id": f"x{n}", "group_id": GROUP, "group_name": "某客户-BD&BI-支持",
        "is_external_group": True, "sender_id": sender, "sender_name": name, "content": content,
        "sent_at": (T0 + timedelta(seconds=n)).isoformat()})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _viewer(client, teams, team):
    """一位同事（管理员角色，免得还要先把群分给他；左右只看组）。"""
    n = next(_n)
    body = {"name": f"同事{n}", "username": f"v{n}", "password": "secret-123", "role": "admin",
            "team_id": teams[team] if team else None}
    assert client.post("/api/staff", json=body).status_code == 201
    c = TestClient(app)
    assert c.post("/api/auth/login", json={"username": f"v{n}", "password": "secret-123"}).status_code == 200
    return c


def _sides(c):
    items = c.get("/api/conversation", params={"channel": "wecom", "group_id": GROUP}).json()["items"]
    return {i["message"]["content"]: (i["message"]["our_account"], i["message"]["own_account"], i["message"]["account_team"])
            for i in items}


def test_own_team_account_goes_right_whoever_sent(client, setup):
    _msg(client, "wmCustomer0001", "客户张三", "客户问")
    _msg(client, "xiaoyi", "数帆小易", "小易回")
    _msg(client, "xiaoshu", "平台-小数", "小数回")
    _msg(client, "xiaofan", "平台-小帆", "小帆回")
    _msg(client, "wangsong", "王松", "同事自己的号说")

    # 中台技术支持：只有小帆算自己的号，小易、小数是别的组的我方号，王松自己的号、客户都不是
    s = _sides(_viewer(client, setup, "中台组"))
    assert s["小帆回"] == (True, True, "中台组")
    assert s["小易回"] == (True, False, "BI 组")
    assert s["小数回"] == (True, False, "中台运维")
    assert s["同事自己的号说"] == (False, False, None)
    assert s["客户问"] == (False, False, None)
    # 中台运维：小数在右边，小帆不算
    s = _sides(_viewer(client, setup, "中台运维"))
    assert s["小数回"][1] is True and s["小帆回"][1] is False and s["小易回"][1] is False
    # BI 运维和 BI 技术支持共用小易
    for team in ("BI 运维", "BI 组"):
        s = _sides(_viewer(client, setup, team))
        assert s["小易回"][1] is True and s["小帆回"][1] is False and s["小数回"][1] is False
    # 没分组的（或组里没有号的）：我方号都算自己的
    for team in (None, "开发"):
        s = _sides(_viewer(client, setup, team))
        assert s["小易回"][1] and s["小数回"][1] and s["小帆回"][1]
        assert s["同事自己的号说"] == (False, False, None)


def test_former_account_still_counts_for_its_team(client, setup):
    # 12-18 一号机从数帆小易换回原号：数帆小易以前发的仍是 BI 组的号
    _msg(client, "xiaoyi", "数帆小易", "换号前")
    r = client.patch("/api/send/agents/pc1", json={"account_id": "yiyongjie"})
    assert r.status_code == 200
    _msg(client, "yiyongjie", "BI-小易-紧急热线", "换号后")
    with db.SessionLocal() as s:
        assert s.get(SendAgent, "pc1").former_accounts == ["xiaoyi"]
    s = _sides(_viewer(client, setup, "BI 组"))
    assert s["换号前"] == (True, True, "BI 组") and s["换号后"] == (True, True, "BI 组")
    s = _sides(_viewer(client, setup, "中台组"))
    assert s["换号前"] == (True, False, "BI 组")
    # 换回来：现在的号不留在以前的号里
    client.patch("/api/send/agents/pc1", json={"account_id": "xiaoyi"})
    with db.SessionLocal() as s:
        assert s.get(SendAgent, "pc1").former_accounts == ["yiyongjie"]


def test_outbox_side_follows_the_account_it_goes_out_on(client, setup, monkeypatch):
    monkeypatch.setattr(settings, "send_min_interval_seconds", 0)
    _msg(client, "wmCustomer0001", "客户张三", "客户问")
    bi = _viewer(client, setup, "BI 组")
    r = bi.post("/api/conversations/send", json={"channel": "wecom", "group_id": GROUP, "content": "BI 这边回", "agent_id": "pc1"})
    assert r.status_code in (200, 201), r.text
    out = lambda c: {t["content"]: t["own_account"] for t in  # noqa: E731
                     c.get("/api/conversation", params={"channel": "wecom", "group_id": GROUP}).json()["outbox"]}
    assert out(_viewer(client, setup, "BI 运维")) == {"BI 这边回": True}  # 同组别人发的也在右边
    assert out(_viewer(client, setup, "中台组")) == {"BI 这边回": False}


def test_backfill_remembers_account_used_before_the_switch(client, setup):
    # 换号功能上线前就换过号的（一号机 12-18 09:17），按它发出的回复在存档里是谁说的补记
    now = datetime.now(timezone.utc)
    with db.SessionLocal() as s:
        s.execute(delete(SyncCursor).where(SyncCursor.key == send_queue.FORMER_KEY))
        agent = s.get(SendAgent, "pc1")
        agent.account_id, agent.former_accounts = "yiyongjie", None
        for i in range(send_queue.FORMER_MIN):
            at = now - timedelta(days=2, minutes=i)
            s.add(SendTask(channel="wecom", group_id=GROUP, group_name="g", content=f"回复{i}", status=SendStatus.SENT,
                           agent_id="pc1", created_at=at, finished_at=at, created_by="李四"))
            s.add(Message(channel="wecom", external_id=f"old{i}", group_id=GROUP, group_name="g", is_external_group=True,
                          sender_id="xiaoyi", sender_name="数帆小易", msg_type="text", content=f"回复{i}",
                          sent_at=at + timedelta(seconds=20)))
        # 同事刚好说了一样的话，几次而已，不算
        for i in range(3):
            at = now - timedelta(days=1, minutes=i)
            s.add(SendTask(channel="wecom", group_id=GROUP, group_name="g", content="好的", status=SendStatus.SENT,
                           agent_id="pc1", created_at=at, finished_at=at, created_by="李四"))
            s.add(Message(channel="wecom", external_id=f"ok{i}", group_id=GROUP, group_name="g", is_external_group=True,
                          sender_id="wangsong", sender_name="王松", msg_type="text", content="好的",
                          sent_at=at + timedelta(seconds=5)))
        s.commit()
    send_queue.remember_former_accounts_once()
    with db.SessionLocal() as s:
        assert s.get(SendAgent, "pc1").former_accounts == ["xiaoyi"]
        assert s.get(SendAgent, "pc2").former_accounts is None  # 小数自己发的不算以前的号
        assert "pc1:xiaoyi" in s.get(SyncCursor, send_queue.FORMER_KEY).value
    send_queue.remember_former_accounts_once()  # 只跑一次
    with db.SessionLocal() as s:
        assert s.get(SendAgent, "pc1").former_accounts == ["xiaoyi"]
