"""「我来接」（12-07 用户定「谁都能接」）：技术支持把别人手上进行中的会话直接接过来，原来的人收到提醒、记录里留痕。"""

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


def _take(c, group):
    return c.post("/api/conversations/take-over", json={"channel": "wecom", "group_id": group})


def test_take_over_someone_elses_conversation(sending):
    sb, sb_c = _member(sending, "宋奔")
    jy, jy_c = _member(sending, "姜瑜")
    _msg(sending, "wrT", sender="lisi")
    assert sending.put("/api/groups/owner", json={"channel": "wecom", "group_id": "wrT", "owner_id": sb}).status_code == 204
    _msg(sending, "wrT")
    assert _group(sb_c, "wrT")["handlers"][0]["name"] == "宋奔"
    since = sb_c.get("/api/alerts").json()["now"]
    jy_since = jy_c.get("/api/alerts").json()["now"]

    # 姜瑜看不到这个群，但能「我来接」
    assert _group(jy_c, "wrT") is None
    r = _take(jy_c, "wrT")
    assert r.status_code == 200, r.text
    assert r.json()["previous"]["name"] == "宋奔"
    g = _group(jy_c, "wrT")
    assert g["conversation_open"] and g["handlers"][0]["name"] == "姜瑜"
    # 姜瑜能在这个群发消息，聊天记录里有一条接手记录
    assert jy_c.post("/api/conversations/send", json={"channel": "wecom", "group_id": "wrT", "content": "我来看"}).status_code == 201
    conv = jy_c.get("/api/conversation", params={"channel": "wecom", "group_id": "wrT"}).json()
    assert [(t["by_name"], t["from_name"]) for t in conv["takeovers"]] == [("姜瑜", "宋奔")]

    # 宋奔是群负责人，还看得到群，处理人变成姜瑜；他收到「接走了」的提醒
    assert _group(sb_c, "wrT")["handlers"][0]["name"] == "姜瑜"
    items = sb_c.get("/api/alerts", params={"after": since}).json()["items"]
    taken = [i for i in items if i["kind"] == "taken"]
    assert len(taken) == 1 and taken[0]["preview"] == "姜瑜 接走了这个会话" and taken[0]["group_name"] == "wrT群"
    # 姜瑜自己接的，不报「转给你处理了」
    assert [i for i in jy_c.get("/api/alerts", params={"after": jy_since}).json()["items"] if i["kind"] == "assigned"] == []

    # 再点一次没事；宋奔也能接回去
    assert _take(jy_c, "wrT").json()["previous"] is None
    assert _take(sb_c, "wrT").json()["previous"]["name"] == "姜瑜"
    conv = sb_c.get("/api/conversation", params={"channel": "wecom", "group_id": "wrT"}).json()
    assert [t["by_name"] for t in conv["takeovers"]] == ["姜瑜", "宋奔"]


def test_taken_from_non_owner_sees_who_took_it(sending):
    sb, sb_c = _member(sending, "宋奔")
    jy, jy_c = _member(sending, "姜瑜")
    wb, wb_c = _member(sending, "王博")
    _msg(sending, "wrU", sender="lisi")
    assert sending.put("/api/groups/owner", json={"channel": "wecom", "group_id": "wrU", "owner_id": sb}).status_code == 204
    _msg(sending, "wrU")
    # 宋奔转给王博（王博不是负责人，只因为在处理才看得到）
    assert sb_c.post("/api/conversations/assign", json={"channel": "wecom", "group_id": "wrU", "staff_id": wb}).status_code == 200
    assert _take(jy_c, "wrU").json()["previous"]["name"] == "王博"
    r = wb_c.get("/api/conversation", params={"channel": "wecom", "group_id": "wrU"})
    assert r.status_code == 403 and r.json()["detail"] == "这个群已被姜瑜接走"
    assert _group(wb_c, "wrU") is None


def test_take_over_needs_open_conversation(sending):
    sb, sb_c = _member(sending, "宋奔")
    jy, jy_c = _member(sending, "姜瑜")
    _msg(sending, "wrV", sender="lisi")
    assert sending.put("/api/groups/owner", json={"channel": "wecom", "group_id": "wrV", "owner_id": sb}).status_code == 204
    _msg(sending, "wrV")
    assert sb_c.post("/api/conversations/end", json={"channel": "wecom", "group_id": "wrV"}).status_code == 201
    r = _take(jy_c, "wrV")
    assert r.status_code == 409 and "直接发起" in r.json()["detail"]
    assert _take(jy_c, "wrNone").status_code == 404


def test_take_over_waiting_conversation(sending):
    jy, jy_c = _member(sending, "姜瑜")
    jy_c.put("/api/auth/me/status", json={"status": "away"})
    _msg(sending, "wrW")  # 没负责人、没人在线：等着分配
    jy_c.put("/api/auth/me/status", json={"status": "online"})
    r = _take(jy_c, "wrW")
    assert r.status_code == 200 and r.json()["previous"] is None
    assert _group(jy_c, "wrW")["handlers"][0]["name"] == "姜瑜"
    conv = jy_c.get("/api/conversation", params={"channel": "wecom", "group_id": "wrW"}).json()
    assert conv["takeovers"] == []  # 没从谁手里接，不留接手记录
