"""主动发起会话：技术支持在任何群发起，会话归自己，客户回复也先到他那里；别人在处理的群发起不了。"""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app

TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
CUSTOMER = "wmAbCdEfGhIjKlMnOpQrStUvWxYz012345"
T0 = datetime.now(timezone.utc) - timedelta(hours=1)
_n = iter(range(10_000))


@pytest.fixture
def sending(client, monkeypatch):
    monkeypatch.setattr(settings, "send_agent_token", TOKEN)
    monkeypatch.setattr(settings, "send_min_interval_seconds", 0)
    monkeypatch.setattr(settings, "ai_round_window_minutes", 0)
    assert client.post("/api/agent/heartbeat", headers=AUTH, json={"agent_id": "pc1", "wecom_ready": True}).status_code == 200
    return client


def _msg(client, group, sender=CUSTOMER):
    n = next(_n)
    r = client.post("/api/messages", json={
        "channel": "wecom", "external_id": f"{group}-{n}", "group_id": group, "group_name": f"{group}群",
        "is_external_group": True, "sender_id": sender, "content": f"问题{n}",
        "sent_at": (T0 + timedelta(seconds=n)).isoformat(),
    })
    assert r.status_code == 201, r.text


def _member(client, name, team="BI 组"):
    teams = {t["name"]: t["id"] for t in client.get("/api/teams").json()}
    username = f"u{next(_n)}"
    r = client.post("/api/staff", json={"name": name, "username": username, "password": "secret-123",
                                        "role": "support", "team_id": teams[team]})
    assert r.status_code == 201, r.text
    c = TestClient(app)
    assert c.post("/api/auth/login", json={"username": username, "password": "secret-123"}).status_code == 200
    return r.json()["id"], c


def _group(c, group):
    return next((g for g in c.get("/api/groups").json() if g["group_id"] == group), None)


def _start(c, group):
    return c.post("/api/conversations/start", json={"channel": "wecom", "group_id": group})


def _end(c, group):
    return c.post("/api/conversations/end", json={"channel": "wecom", "group_id": group})


def test_start_in_someone_elses_ended_group(sending):
    jy, jy_c = _member(sending, "姜瑜")
    sb, sb_c = _member(sending, "宋奔")
    _msg(sending, "wrA", sender="lisi")
    assert sending.put("/api/groups/owner", json={"channel": "wecom", "group_id": "wrA", "owner_id": sb}).status_code == 204
    _msg(sending, "wrA")
    assert _end(sb_c, "wrA").status_code == 201
    # 姜瑜看不到宋奔的群，但发起会话时能在所有群里找到它
    assert _group(jy_c, "wrA") is None
    d = {g["group_id"]: g for g in jy_c.get("/api/groups/directory").json()}
    assert d["wrA"]["owner"]["name"] == "宋奔" and not d["wrA"]["conversation_open"] and d["wrA"]["ended_by"] == "宋奔"
    assert [g["group_id"] for g in jy_c.get("/api/groups/directory", params={"q": "wrA"}).json()] == ["wrA"]

    r = _start(jy_c, "wrA")
    assert r.status_code == 201, r.text
    assert r.json()["started_by"] == "姜瑜"
    g = _group(jy_c, "wrA")
    assert g["conversation_open"] and g["handlers"][0]["name"] == "姜瑜" and g["started_by"] == "姜瑜"
    conv = jy_c.get("/api/conversation", params={"channel": "wecom", "group_id": "wrA"}).json()
    assert conv["started_by"] == "姜瑜" and [s["started_by"] for s in conv["starts"]] == ["姜瑜"]
    # 发起的人能发消息；客户回复进同一个会话，还是姜瑜的（不按负责人宋奔重新分）
    assert jy_c.post("/api/conversations/send", json={"channel": "wecom", "group_id": "wrA", "content": "您好"}).status_code == 201
    _msg(sending, "wrA")
    g = _group(jy_c, "wrA")
    assert g["handlers"][0]["name"] == "姜瑜" and g["pending_count"] == 1
    # 别人在处理时再发起：不行
    r = _start(sb_c, "wrA")
    assert r.status_code == 409 and "姜瑜" in r.json()["detail"]
    # 自己再点一次没事
    assert _start(jy_c, "wrA").status_code == 201
    # 结束后会话不在了，下次客户再发就是普通会话
    assert _end(jy_c, "wrA").status_code == 201
    assert _group(sb_c, "wrA")["started_by"] is None


def test_send_in_own_ended_group_starts_conversation(sending):
    jy, jy_c = _member(sending, "姜瑜")
    _msg(sending, "wrB", sender="lisi")
    assert sending.put("/api/groups/owner", json={"channel": "wecom", "group_id": "wrB", "owner_id": jy}).status_code == 204
    g = _group(jy_c, "wrB")
    assert not g["conversation_open"]
    r = jy_c.post("/api/conversations/send", json={"channel": "wecom", "group_id": "wrB", "content": "通知：今晚升级"})
    assert r.status_code == 201, r.text
    g = _group(jy_c, "wrB")
    assert g["conversation_open"] and g["handlers"][0]["name"] == "姜瑜" and g["started_by"] == "姜瑜"
    # 已经有进行中的会话时，再发消息不会再开一个
    assert jy_c.post("/api/conversations/send", json={"channel": "wecom", "group_id": "wrB", "content": "补充一句"}).status_code == 201
    conv = jy_c.get("/api/conversation", params={"channel": "wecom", "group_id": "wrB"}).json()
    assert len(conv["starts"]) == 1


def test_send_rejected_does_not_start(client, monkeypatch):
    # 没有发送电脑在线：发不出去，也不算发起会话
    monkeypatch.setattr(settings, "send_agent_token", TOKEN)
    _msg(client, "wrC", sender="lisi")
    r = client.post("/api/conversations/send", json={"channel": "wecom", "group_id": "wrC", "content": "您好"})
    assert r.status_code == 409, r.text
    assert not _group(client, "wrC")["conversation_open"]


def test_unknown_group_cannot_start(sending):
    _, jy_c = _member(sending, "姜瑜")
    assert _start(jy_c, "wrE").status_code == 404  # 工作台没见过的群


def test_take_over_waiting_conversation(sending):
    jy, jy_c = _member(sending, "姜瑜")
    jy_c.put("/api/auth/me/status", json={"status": "away"})
    _msg(sending, "wrF")  # 没负责人、没人在线：等着分配
    assert _group(sending, "wrF")["handlers"] == []
    jy_c.put("/api/auth/me/status", json={"status": "online"})
    r = _start(jy_c, "wrF")
    assert r.status_code == 201 and r.json()["started_by"] is None  # 接手的不算主动发起
    g = _group(jy_c, "wrF")
    assert g["handlers"][0]["name"] == "姜瑜" and g["started_by"] is None
