"""我方回了话，之前客户发的都算已回复：会话列表的待处理数清零，客户再发从 1 开始数。"""

from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app import answered, db
from app.models import Channel, Message, Suggestion, SuggestionStatus as S, SyncCursor
from tests.test_workspace import AUTH, ws  # noqa: F401  ws 是夹具

CUSTOMER = "wmAbCdEfGhIjKlMnOpQrStUvWxYz012345"
T0 = datetime.now(timezone.utc) - timedelta(hours=1)


def _msg(client, n, sender=CUSTOMER, name="张三", group="wrA", minutes=None):
    r = client.post("/api/messages", json={
        "channel": "wecom", "external_id": f"{group}-{n}", "group_id": group, "group_name": "客户A群",
        "is_external_group": True, "sender_id": sender, "sender_name": name, "content": f"第{n}条",
        "sent_at": (T0 + timedelta(minutes=n if minutes is None else minutes)).isoformat()})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _pending(client, group="wrA"):
    return next(g["pending_count"] for g in client.get("/api/groups").json() if g["group_id"] == group)


def _items(client, group="wrA"):
    return client.get("/api/conversation", params={"channel": "wecom", "group_id": group}).json()["items"]


def _status(client, group="wrA"):
    return {i["message"]["content"]: i["suggestion"]["status"] for i in _items(client, group) if i["suggestion"]}


def test_counts_messages_and_clears_when_we_speak_in_group(client):
    # 客户连发三句：AI 合成一条建议，但待处理按消息条数算 3
    for n in (1, 2, 3):
        _msg(client, n)
    assert _status(client) == {"第1条": "merged", "第2条": "merged", "第3条": "ready"}
    assert _pending(client) == 3

    # 同事直接在企业微信里回了一句（会话存档收到我方发言）：之前的都算已回复，清零
    _msg(client, 4, sender="pingtai-xiaofan", name="平台-小帆")
    assert _pending(client) == 0
    items = _items(client)
    lead = next(i["suggestion"] for i in items if i["message"]["content"] == "第3条")
    assert lead["status"] == "answered" and lead["handled_by"] == "平台-小帆"

    # 客户再发：从 1 开始数
    _msg(client, 5)
    assert _pending(client) == 1
    assert _status(client)["第5条"] == "ready"

    # 别的群不受影响
    _msg(client, 1, group="wrB")
    _msg(client, 2, sender="pingtai-xiaofan", name="平台-小帆")
    assert _pending(client, "wrB") == 1


def test_reopen_answered_back_to_pending(client):
    _msg(client, 1)
    _msg(client, 2, sender="pingtai-xiaofan", name="平台-小帆")
    sid = next(i["suggestion"]["id"] for i in _items(client) if i["suggestion"])
    r = client.post(f"/api/suggestions/{sid}/reopen")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "ready" and r.json()["handled_by"] is None
    assert _pending(client) == 1
    # 改回后还能照常在工作台回复它
    r = client.post(f"/api/suggestions/{sid}/adopt", json={"content": "好的"})
    assert r.status_code == 200 and r.json()["suggestion"]["status"] == "edited"


def test_answered_message_can_still_be_replied(client):
    _msg(client, 1)
    _msg(client, 2, sender="pingtai-xiaofan", name="平台-小帆")
    sid = next(i["suggestion"]["id"] for i in _items(client) if i["suggestion"])
    r = client.post(f"/api/suggestions/{sid}/adopt", json={"content": "补充一下"})
    assert r.status_code == 200 and r.json()["suggestion"]["status"] == "edited"


def test_workbench_send_clears_messages_before_clicking_send(ws):  # noqa: F811
    _msg(ws, 1, minutes=-30)
    _msg(ws, 2, minutes=-20)
    r = ws.post("/api/conversations/send", json={"channel": "wecom", "group_id": "wrA", "content": "稍等，我看一下"})
    assert r.status_code == 201, r.text
    assert _pending(ws) == 2  # 还在排队，没发出去
    # 点发送之后客户又说了一句：不算这次回的
    _msg(ws, 3, minutes=70)
    task = ws.post("/api/agent/claim", headers=AUTH, json={"agent_id": "pc1"}).json()["task"]
    ws.post(f"/api/agent/tasks/{task['id']}/result", headers=AUTH, json={"agent_id": "pc1", "ok": True})
    # 第1、2条连发，合成一条建议（第2条那张）；两条都算回了
    assert _status(ws) == {"第1条": "merged", "第2条": "answered", "第3条": "ready"}
    assert _pending(ws) == 1
    handled = {i["message"]["content"]: i["suggestion"]["handled_by"] for i in _items(ws) if i["suggestion"]}
    assert handled["第2条"] == "李四"


def _post(client, ext, content, sender=CUSTOMER, name="张三", at=None):
    r = client.post("/api/messages", json={
        "channel": "wecom", "external_id": ext, "group_id": "wrA", "group_name": "客户A群",
        "is_external_group": True, "sender_id": sender, "sender_name": name, "content": content,
        "sent_at": (at or datetime.now(timezone.utc)).isoformat()})
    assert r.status_code == 201, r.text


def _send_and_archive(ws, report_first):  # noqa: F811
    _msg(ws, 1, minutes=-30)
    r = ws.post("/api/conversations/send", json={"channel": "wecom", "group_id": "wrA", "content": "稍等，我看一下"})
    assert r.status_code == 201, r.text
    clicked = datetime.now(timezone.utc)
    # 点了发送、还没真正发到群里：客户又问了一句
    _post(ws, "follow", "还有一个问题，导出的文件打不开", at=clicked + timedelta(seconds=1))
    task = ws.post("/api/agent/claim", headers=AUTH, json={"agent_id": "pc1"}).json()["task"]
    archive = lambda: _post(ws, "ours", "稍等，我看一下", sender="pingtai-xiaofan", name="平台-小帆",  # noqa: E731
                            at=clicked + timedelta(seconds=3))
    if not report_first:
        archive()  # 会话存档先到，发送程序还没报成功
    ws.post(f"/api/agent/tasks/{task['id']}/result", headers=AUTH, json={"agent_id": "pc1", "ok": True})
    if report_first:
        archive()
    statuses = {i["message"]["content"]: i["suggestion"]["status"] for i in _items(ws) if i["suggestion"]}
    return statuses


def test_archive_copy_of_workbench_send_keeps_later_question(ws):  # noqa: F811
    # 发送程序先报成功、会话存档后到：存档回来的那条只算点发送之前的，后来的追问照旧待回复
    statuses = _send_and_archive(ws, report_first=True)
    assert statuses["第1条"] == "answered"
    assert statuses["还有一个问题，导出的文件打不开"] == "ready"


def test_archive_before_report_keeps_later_question(ws):  # noqa: F811
    statuses = _send_and_archive(ws, report_first=False)
    assert statuses["第1条"] == "answered"
    assert statuses["还有一个问题，导出的文件打不开"] == "ready"


def test_colleague_typing_in_group_still_clears_everything_before(ws):  # noqa: F811
    # 不是工作台发的（同事直接在企业微信里回）：照旧算这句话之前客户发的
    _msg(ws, 1, minutes=-30)
    now = datetime.now(timezone.utc)
    _post(ws, "follow", "还有一个问题", at=now)
    _post(ws, "ours", "我来看下", sender="pingtai-xiaofan", name="平台-小帆", at=now + timedelta(seconds=2))
    statuses = {i["message"]["content"]: i["suggestion"]["status"] for i in _items(ws) if i["suggestion"]}
    assert statuses["还有一个问题"] == "answered"


def test_failed_send_does_not_clear(ws):  # noqa: F811
    _msg(ws, 1, minutes=-30)
    ws.post("/api/conversations/send", json={"channel": "wecom", "group_id": "wrA", "content": "稍等"})
    task = ws.post("/api/agent/claim", headers=AUTH, json={"agent_id": "pc1"}).json()["task"]
    ws.post(f"/api/agent/tasks/{task['id']}/result", headers=AUTH, json={"agent_id": "pc1", "ok": False, "error": "找不到群"})
    assert _status(ws) == {"第1条": "ready"}
    assert _pending(ws) == 2  # 客户消息还没回 + 这条没发出去


def test_adopted_or_dismissed_are_left_alone(client, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "ai_round_window_minutes", 0)  # 一条消息一张建议
    for n in (1, 2, 3):
        _msg(client, n)
    sids = {i["message"]["content"]: i["suggestion"]["id"] for i in _items(client) if i["suggestion"]}
    client.post(f"/api/suggestions/{sids['第1条']}/adopt", json={"content": "好的"})
    client.post(f"/api/suggestions/{sids['第2条']}/dismiss", json={})
    _msg(client, 4, sender="pingtai-xiaofan", name="平台-小帆")
    assert _status(client) == {"第1条": "edited", "第2条": "dismissed", "第3条": "answered"}


def test_backfill_once_marks_old_pending_already_replied_in_group(client):
    _msg(client, 1)
    _msg(client, 2, group="wrB")
    # 规则上线前：同事在群里回的话已经入库，但当时没把之前的标成已回复
    with db.SessionLocal() as session:
        session.add(Message(channel=Channel.WECOM, external_id="old-reply", group_id="wrA", group_name="客户A群",
                            is_external_group=True, sender_id="pingtai-xiaofan", sender_name="平台-小帆",
                            content="已处理", sent_at=T0 + timedelta(minutes=5)))
        session.commit()
        session.delete(session.get(SyncCursor, answered.BACKFILL_KEY))  # 测试库启动时已经跑过一次（空库）
        session.commit()
    assert _pending(client) == 1 and _pending(client, "wrB") == 1

    with db.SessionLocal() as session:
        assert answered.backfill_once(session) == 1
        assert answered.backfill_once(session) == 0  # 只跑一次
        sug = session.scalar(select(Suggestion).join(Message, Message.id == Suggestion.message_id)
                             .where(Message.group_id == "wrA"))
        assert sug.status == S.ANSWERED and sug.handled_by == "平台-小帆"
    assert _pending(client) == 0 and _pending(client, "wrB") == 1  # 群里没人回过的照旧待处理
