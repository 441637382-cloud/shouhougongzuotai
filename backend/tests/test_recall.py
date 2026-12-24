"""撤回已发出的消息：工作台点撤回 → 发出它的那台发送程序领撤回任务 → 在企业微信里右键撤回 → 回报结果。"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app import db, send_queue
from app.config import settings
from app.models import (CandidateStatus, KnowledgeCandidate, Message, QaEntry, Role, SendTask, Staff,
                        Suggestion)

TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
FEATURES = ["mentions", "recall"]
GROUP = {
    "channel": "wecom",
    "group_id": "wrABC",
    "group_name": "某客户-有数项目群",
    "is_external_group": True,
    "sender_id": "wmAbCdEfGhIjKlMnOpQrStUvWxYz012345",
    "sender_name": "张三",
    "content": "报表导出一直转圈怎么办？",
}


@pytest.fixture()
def sending(client, monkeypatch):
    monkeypatch.setattr(settings, "send_agent_token", TOKEN)
    monkeypatch.setattr(settings, "send_min_interval_seconds", 0)
    return client


def _msg(client, n=1, **kw):
    r = client.post("/api/messages", json={**GROUP, "external_id": f"m{n}",
                                           "sent_at": datetime.now(timezone.utc).isoformat(), **kw})
    assert r.status_code == 201
    items = client.get("/api/inbox", params={"view": "all"}).json()
    return next(i["suggestion"]["id"] for i in items if i["message"]["id"] == r.json()["id"])


def _online(client, agent="pc1", features=FEATURES):
    assert client.post("/api/agent/heartbeat", headers=AUTH, json={"agent_id": agent, "wecom_ready": True}).status_code == 200
    # 发送程序会做什么是领任务时报上来的
    return _claim(client, agent, features)


def _claim(client, agent="pc1", features=FEATURES):
    r = client.post("/api/agent/claim", headers=AUTH, json={"agent_id": agent, "features": features})
    assert r.status_code == 200
    return r.json()


def _sent_reply(client, content="您好，请清理缓存后重试", n=1, **msg):
    """客户问了一句，同事用自动发送回复，发送程序发出了。返回 (建议 id, 发送任务 id)。"""
    sid = _msg(client, n, **msg)
    r = client.post(f"/api/suggestions/{sid}/adopt", json={"send": True, "content": content})
    assert r.status_code == 200, r.text
    task = _claim(client)["task"]
    assert client.post(f"/api/agent/tasks/{task['id']}/result", headers=AUTH,
                       json={"agent_id": "pc1", "ok": True}).json()["status"] == "sent"
    return sid, task["id"]


def _outbox(client, group_id="wrABC"):
    return client.get("/api/conversation", params={"channel": "wecom", "group_id": group_id}).json()["outbox"]


def _sug(client, sid):
    return next(i["suggestion"] for i in client.get("/api/inbox", params={"view": "all"}).json()
                if i["suggestion"] and i["suggestion"]["id"] == sid)


def _recall_result(client, task_id, ok, error=None, recalled=(), agent="pc1"):
    return client.post(f"/api/agent/tasks/{task_id}/recall-result", headers=AUTH,
                       json={"agent_id": agent, "ok": ok, "error": error, "recalled": list(recalled)})


def _shift(task_id, **deltas):
    """把任务上的时间往前挪（模拟过了一会儿）。"""
    with db.SessionLocal() as s:
        task = s.get(SendTask, uuid.UUID(task_id))
        for field, delta in deltas.items():
            setattr(task, field, getattr(task, field) - delta)
        s.commit()


def test_recall_flow_reopens_reply(sending):
    _online(sending)
    sid, tid = _sent_reply(sending)
    out = _outbox(sending)[0]
    assert out["status"] == "sent" and out["recall_status"] is None
    # 企业微信：24 小时内能撤回（按钮比时限早一点关掉）
    until = datetime.fromisoformat(out["recall_until"])
    left = (until - datetime.now(timezone.utc).replace(tzinfo=until.tzinfo)).total_seconds()
    assert 24 * 3600 - 60 < left <= 24 * 3600

    r = sending.post(f"/api/send-tasks/{tid}/recall")
    assert r.status_code == 200 and r.json()["recall_status"] == "queued" and r.json()["recall_by"] == "李四"
    assert sending.post(f"/api/send-tasks/{tid}/recall").status_code == 409  # 正在撤回，不重复排

    got = _claim(sending)
    assert got["task"] is None and got["recall"]["id"] == tid
    assert got["recall"]["content"] == "您好，请清理缓存后重试" and got["recall"]["group_name"] == "某客户-有数项目群"
    assert got["recall"]["deadline"] and got["recall"]["sent_at"]
    assert got["recall"]["recent"] == ["报表导出一直转圈怎么办？"]  # 群在发送号里显示成备注时点开核对用
    assert _outbox(sending)[0]["recall_status"] == "recalling"
    assert _sug(sending, sid)["status"] == "edited"  # 还没撤回成功，先不动

    r = _recall_result(sending, tid, True, recalled=["文字"])
    assert r.status_code == 200 and r.json()["status"] == "recalled"
    assert _recall_result(sending, tid, True, recalled=["文字"]).status_code == 200  # 重复回报幂等
    out = _outbox(sending)[0]
    assert out["recall_status"] == "recalled" and out["recall_error"] is None
    # 回复撤回了：客户消息回到待回复，不算采纳
    sug = _sug(sending, sid)
    assert sug["status"] == "ready" and sug["send_status"] is None and sug["handled_by"] is None
    assert sug["adoption"] is None
    assert sending.post(f"/api/send-tasks/{tid}/recall").json()["detail"] == "已经撤回了"
    # 可以改了再回复
    r = sending.post(f"/api/suggestions/{sid}/adopt", json={"send": True, "content": "改好的回复"})
    assert r.status_code == 200 and r.json()["suggestion"]["send_status"] == "queued"


def test_recall_rejections(sending):
    _online(sending)
    sid = _msg(sending)
    queued = sending.post(f"/api/suggestions/{sid}/adopt", json={"send": True}).json()
    tid = sending.get("/api/conversation", params={"channel": "wecom", "group_id": "wrABC"}).json()["outbox"][0]["id"]
    r = sending.post(f"/api/send-tasks/{tid}/recall")
    assert r.status_code == 409 and "取消发送" in r.json()["detail"] and queued
    task = _claim(sending)["task"]
    r = sending.post(f"/api/send-tasks/{task['id']}/recall")
    assert r.status_code == 409 and "正在发送" in r.json()["detail"]
    sending.post(f"/api/agent/tasks/{tid}/result", headers=AUTH, json={"agent_id": "pc1", "ok": True})

    # 超过企业微信的时限（按钮比时限早一点关）
    _shift(tid, claimed_at=timedelta(hours=23, minutes=59, seconds=45), finished_at=timedelta(seconds=100))
    assert _outbox(sending)[0]["recall_until"] < datetime.now(timezone.utc).isoformat()
    r = sending.post(f"/api/send-tasks/{tid}/recall")
    assert r.status_code == 409 and "已超过" in r.json()["detail"]


def test_old_agent_or_offline_cannot_recall(sending):
    _online(sending, features=["mentions"])  # 旧版发送程序：不会撤回
    _, tid = _sent_reply(sending)
    # _sent_reply 里领任务时报了会撤回；改回旧版
    _claim(sending, features=["mentions"])
    r = sending.post(f"/api/send-tasks/{tid}/recall")
    assert r.status_code == 409 and "旧版本" in r.json()["detail"]
    _claim(sending)
    with db.SessionLocal() as s:
        from app.models import SendAgent

        s.get(SendAgent, "pc1").last_seen -= timedelta(minutes=5)
        s.commit()
    r = sending.post(f"/api/send-tasks/{tid}/recall")
    assert r.status_code == 409 and "没连上" in r.json()["detail"] and "易永洁" in r.json()["detail"]


def test_customer_group_has_24_hours(sending):
    """企业微信提示「你可以撤回24小时内发送的消息」，有微信用户的客户群也一样。"""
    _online(sending)
    _, tid = _sent_reply(sending)
    _shift(tid, claimed_at=timedelta(hours=3), finished_at=timedelta(hours=3))
    assert sending.post(f"/api/send-tasks/{tid}/recall").status_code == 200


def test_recall_goes_only_to_the_agent_that_sent_it_and_jumps_the_queue(sending, monkeypatch):
    _online(sending)
    _online(sending, agent="pc2")
    _, tid = _sent_reply(sending)
    assert sending.post(f"/api/send-tasks/{tid}/recall").status_code == 200
    # 别的号撤不了这个号发的消息
    assert _claim(sending, agent="pc2")["recall"] is None
    # 排着别的发送任务、发送间隔还没到，也先撤回
    monkeypatch.setattr(settings, "send_min_interval_seconds", 60)
    sid2 = _msg(sending, 2, content="还有个问题")
    assert sending.post(f"/api/suggestions/{sid2}/adopt", json={"send": True}).status_code == 200
    got = _claim(sending)
    assert got["recall"]["id"] == tid and got["task"] is None
    assert _claim(sending)["recall"] is None  # 已经领走


def test_recall_expires_when_not_claimed_or_not_reported(sending):
    _online(sending)
    _, tid = _sent_reply(sending)
    assert sending.post(f"/api/send-tasks/{tid}/recall").status_code == 200
    _shift(tid, recall_requested_at=timedelta(seconds=61))
    out = _outbox(sending)[0]
    assert out["recall_status"] == "failed" and "一直没来领" in out["recall_error"]
    # 还在时限内，可以再试一次
    assert sending.post(f"/api/send-tasks/{tid}/recall").status_code == 200
    assert _claim(sending)["recall"]["id"] == tid
    _shift(tid, recall_claimed_at=timedelta(seconds=121))
    out = _outbox(sending)[0]
    assert out["recall_status"] == "failed" and "没有回报" in out["recall_error"]
    # 迟到的真实结果仍然接受
    assert _recall_result(sending, tid, True, recalled=["文字"]).json()["status"] == "recalled"


def test_partial_and_failed_results(sending):
    _online(sending)
    sid, tid = _sent_reply(sending)
    sending.post(f"/api/send-tasks/{tid}/recall")
    _claim(sending)
    r = _recall_result(sending, tid, False, "图片「a.png」没找到，请到企业微信里手动撤回", recalled=[])
    assert r.json()["status"] == "failed"
    assert _sug(sending, sid)["status"] == "edited"  # 没撤回，回复还算发出了
    out = _outbox(sending)[0]
    assert out["recall_status"] == "failed" and "没找到" in out["recall_error"]

    sending.post(f"/api/send-tasks/{tid}/recall")
    _claim(sending)
    r = _recall_result(sending, tid, False, "文字撤回了；图片「a.png」没找到", recalled=["文字"])
    assert r.json()["status"] == "partial"
    assert _sug(sending, sid)["status"] == "ready"  # 回复的文字撤回了


def test_recall_removes_reply_knowledge(sending):
    _online(sending)
    sid, tid = _sent_reply(sending)
    with db.SessionLocal() as s:
        sug = s.get(Suggestion, uuid.UUID(sid))
        # 发出后 AI 已经判断过要不要沉淀（测试里同步执行）；没有就补一条
        if s.scalar(select(KnowledgeCandidate).where(KnowledgeCandidate.suggestion_id == sug.id)) is None:
            s.add(KnowledgeCandidate(suggestion_id=sug.id, status=CandidateStatus.PROPOSED, title="清缓存",
                                     question="导出转圈", answer="清理缓存"))
        if s.scalar(select(QaEntry).where(QaEntry.suggestion_id == sug.id)) is None:
            s.add(QaEntry(source="reply", suggestion_id=sug.id, question="导出转圈", answer="清理缓存",
                          embedding=[0.0] * 1024, model="m"))
        s.commit()
    sending.post(f"/api/send-tasks/{tid}/recall")
    _claim(sending)
    _recall_result(sending, tid, True, recalled=["文字"])
    with db.SessionLocal() as s:
        assert s.scalar(select(KnowledgeCandidate).where(KnowledgeCandidate.suggestion_id == uuid.UUID(sid))) is None
        assert s.scalar(select(QaEntry).where(QaEntry.suggestion_id == uuid.UUID(sid))) is None


def test_only_sender_or_admin_can_recall():
    task = SendTask(created_by="王五")
    assert send_queue.can_recall(Staff(name="王五", role=Role.SUPPORT), task)
    assert send_queue.can_recall(Staff(name="李四", role=Role.ADMIN), task)
    assert not send_queue.can_recall(Staff(name="赵六", role=Role.SUPPORT), task)
    assert not send_queue.can_recall(Staff(name="赵六", role=Role.SUPPORT), SendTask(created_by=None))


def test_archive_recall_record_marks_message(sending):
    from app.channels.wecom.archive import mark_recalled

    _msg(sending)
    with db.SessionLocal() as s:
        assert mark_recalled(s, {"action": "send", "revoke": {"pre_msgid": "m1"}}) is None
        msg = mark_recalled(s, {"action": "recall", "msgtime": 1764496800000, "revoke": {"pre_msgid": "m1"}})
        assert msg is not None and msg.recalled_at is not None
        s.commit()
        assert mark_recalled(s, {"action": "recall", "revoke": {"pre_msgid": "不存在"}}) is None
    items = sending.get("/api/conversation", params={"channel": "wecom", "group_id": "wrABC"}).json()["items"]
    assert items[0]["message"]["recalled_at"]
    with db.SessionLocal() as s:
        assert s.scalar(select(Message.recalled_at).where(Message.external_id == "m1")) is not None


OWN = "xiaoyi"  # 发送电脑登录的企业微信号（本企业员工）


def _archived(client, n, content, sent_at=None, sender=OWN, **kw):
    """会话存档回来的一条：发送电脑的号说的。"""
    r = client.post("/api/messages", json={**GROUP, "external_id": f"a{n}", "sender_id": sender, "sender_name": "数帆小易",
                                           "content": content,
                                           "sent_at": (sent_at or datetime.now(timezone.utc)).isoformat(), **kw})
    assert r.status_code == 201
    return r.json()["id"]


def test_archived_copy_is_matched_not_shown_twice(sending):
    _online(sending)
    _, tid = _sent_reply(sending, content="@张三 您好，请清理缓存")
    assert _outbox(sending)[0]["landed"] is False
    # 存档回来的文字里 @ 后面是企业微信的特殊空格
    mid = _archived(sending, 1, "@张三\u2005您好，请清理缓存")
    out = _outbox(sending)[0]
    assert out["landed"] is True and out["message_ids"] == [mid]
    # 过了 3 分钟（原来只显示 3 分钟）：认出来的仍然在，页面把撤回放在那条消息下面
    _shift(tid, finished_at=timedelta(minutes=30), claimed_at=timedelta(minutes=30), created_at=timedelta(minutes=30))
    with db.SessionLocal() as s:
        msg = s.get(Message, uuid.UUID(mid))
        msg.sent_at -= timedelta(minutes=30)
        s.commit()
    out = _outbox(sending)
    assert [o["id"] for o in out] == [tid] and out[0]["landed"] and out[0]["recall_until"]


def test_archived_copy_without_unseen_characters_is_matched(sending):
    # 12-23：表情后面的 U+FE0F 会被企业微信的输入框丢掉，存档回来的比发出去的少几个看不见的字符
    _online(sending)
    _sent_reply(sending, content="\u2757\ufe0f 先备份，\U0001f6e0\ufe0f 再升级")
    mid = _archived(sending, 1, "\u2757 先备份，\U0001f6e0 再升级")
    out = _outbox(sending)[0]
    assert out["landed"] is True and out["message_ids"] == [mid]


def test_archived_copy_with_colleague_alias_is_matched(sending):
    # 12-07 真机：@ 设了别名的同事，群里那条是「@平台-小帆(平台-小帆) 帮忙看下」，也认成工作台发出的这条
    _online(sending)
    sid = _msg(sending, 1)
    r = sending.post(f"/api/suggestions/{sid}/adopt", json={
        "send": True, "content": "@平台-小帆 帮忙看下", "mentions": [{"user_id": "xiaofan", "name": "平台-小帆"}]})
    assert r.status_code == 200, r.text
    task = _claim(sending)["task"]
    assert sending.post(f"/api/agent/tasks/{task['id']}/result", headers=AUTH,
                        json={"agent_id": "pc1", "ok": True}).json()["status"] == "sent"
    _archived(sending, 1, "@平台-小帆(别名) 不是这条")
    assert _outbox(sending)[0]["landed"] is False
    mid = _archived(sending, 2, "@平台-小帆(平台-小帆)\u2005帮忙看下")
    out = _outbox(sending)[0]
    assert out["landed"] is True and out["message_ids"] == [mid]


def test_other_people_or_old_messages_are_not_matched(sending):
    _online(sending)
    _, tid = _sent_reply(sending, content="好的")
    _archived(sending, 1, "好的", sender="wmAbCdEfGhIjKlMnOpQrStUvWxYz012345")  # 客户也说了「好的」
    _archived(sending, 2, "好的", sent_at=datetime.now(timezone.utc) - timedelta(hours=2))  # 更早发的
    assert _outbox(sending)[0]["message_ids"] == []
    mid = _archived(sending, 3, "好的")
    assert _outbox(sending)[0]["message_ids"] == [mid]


def test_two_same_replies_each_get_their_own_copy(sending):
    _online(sending)
    _, t1 = _sent_reply(sending, content="收到", n=1)
    _, t2 = _sent_reply(sending, content="收到", n=2)
    a = _archived(sending, 10, "收到")
    out = {o["id"]: o for o in _outbox(sending)}
    assert out[t1]["message_ids"] == [a] and out[t2]["message_ids"] == []
    b = _archived(sending, 11, "收到")
    out = {o["id"]: o for o in _outbox(sending)}
    assert out[t1]["message_ids"] == [a] and out[t2]["message_ids"] == [b]


def _archive_recall(external_id):
    from app.channels.wecom.archive import mark_recalled

    with db.SessionLocal() as s:
        msg = mark_recalled(s, {"action": "recall", "msgtime": int(datetime.now(timezone.utc).timestamp() * 1000),
                                "revoke": {"pre_msgid": external_id}})
        task = send_queue.note_archive_recall(s, msg)
        s.commit()
        return task


def test_archive_recall_confirms_when_agent_could_not(sending):
    """发送程序点了撤回但没认出成功；会话存档里的撤回记录为准。"""
    _online(sending)
    sid, tid = _sent_reply(sending)
    _archived(sending, 1, "您好，请清理缓存后重试")
    sending.post(f"/api/send-tasks/{tid}/recall")
    _claim(sending)
    r = _recall_result(sending, tid, False, "未确认撤回：文字；点了撤回但没确认撤回成功，请到群里看一下")
    assert r.json()["status"] == "failed" and _sug(sending, sid)["status"] == "edited"
    task = _archive_recall("a1")
    assert task is not None and str(task.id) == tid
    out = _outbox(sending)[0]
    assert out["recall_status"] == "recalled" and out["recall_error"] is None
    assert _sug(sending, sid)["status"] == "ready"
    # 发送程序迟到的回报不再改
    assert _recall_result(sending, tid, False, "没撤回").json()["status"] == "recalled"


def test_archive_recall_before_agent_reports(sending):
    _online(sending)
    sid, tid = _sent_reply(sending)
    _archived(sending, 1, "您好，请清理缓存后重试")
    sending.post(f"/api/send-tasks/{tid}/recall")
    _claim(sending)
    _archive_recall("a1")
    assert _outbox(sending)[0]["recall_status"] == "recalled"
    assert _recall_result(sending, tid, True, recalled=["文字"]).json()["status"] == "recalled"
    assert _sug(sending, sid)["status"] == "ready"


def test_recalled_directly_in_wecom(sending):
    """同事直接在企业微信里撤回了工作台发的回复：工作台也显示已撤回，客户消息回到待回复。"""
    _online(sending)
    sid, tid = _sent_reply(sending)
    _archived(sending, 1, "您好，请清理缓存后重试")
    _archive_recall("a1")
    out = _outbox(sending)[0]
    assert out["recall_status"] == "recalled" and out["recall_by"] is None
    assert _sug(sending, sid)["status"] == "ready"


def test_customer_recall_does_not_touch_tasks(sending):
    _online(sending)
    _, tid = _sent_reply(sending)
    assert _archive_recall("m1") is None  # 客户撤回了自己的提问
    assert _outbox(sending)[0]["recall_status"] is None


def _conv_messages(client):
    items = client.get("/api/conversation", params={"channel": "wecom", "group_id": "wrABC"}).json()["items"]
    return {i["message"]["id"]: i["message"] for i in items}


def test_conversation_tells_who_sent_each_workbench_message(sending):
    # 泡泡 #44：会话页只把自己发的放右边，要知道存档回来的每条是哪位同事在工作台发的，过了撤回时限也要知道
    _online(sending)
    _, tid = _sent_reply(sending, content="您好，请清理缓存")
    mine = _archived(sending, 1, "您好，请清理缓存")
    by_phone = _archived(sending, 2, "我用手机直接回的")  # 发送号的手机上直接回的，不是工作台发的
    msgs = _conv_messages(sending)
    assert msgs[mine]["sent_by"] == "李四"
    assert msgs[by_phone]["sent_by"] is None
    assert all(m["sent_by"] is None for m in msgs.values() if m["from_customer"])
    # 三天前发的：发件箱里早就没有了，聊天记录里照样知道是谁发的
    _shift(tid, finished_at=timedelta(days=3), claimed_at=timedelta(days=3), created_at=timedelta(days=3))
    with db.SessionLocal() as s:
        for m in s.scalars(select(Message).where(Message.group_id == "wrABC")):
            m.sent_at -= timedelta(days=3)
        s.commit()
    assert _outbox(sending) == []
    msgs = _conv_messages(sending)
    assert msgs[mine]["sent_by"] == "李四" and msgs[by_phone]["sent_by"] is None


def test_recall_only_wait_skips_sends_and_claims_once(sending, monkeypatch):
    import asyncio

    from app.api import sending as api
    from app.models import Channel

    _online(sending)
    _online(sending, "pc2")
    _, tid = _sent_reply(sending)
    with db.SessionLocal() as session:
        send_queue.enqueue(session, Channel.WECOM, GROUP["group_id"], "下一条", [], "李四")
        session.commit()

    def poll(agent="pc1", wait=0, features=FEATURES):
        return sending.post("/api/agent/claim-recall", headers=AUTH,
                            json={"agent_id": agent, "features": features, "wait": wait}).json()

    assert sending.post("/api/agent/claim-recall", json={"agent_id": "pc1"}).status_code in (401, 403)
    assert poll()["task"] is None
    naps = []

    async def nap(seconds):
        naps.append(seconds)
        assert len(naps) == 1
        res = await asyncio.to_thread(sending.post, f"/api/send-tasks/{tid}/recall")
        assert res.status_code == 200
        assert (await asyncio.to_thread(poll, "pc2"))["recall"] is None
        assert (await asyncio.to_thread(poll, features=[]))["recall"] is None

    monkeypatch.setattr(api, "_nap", nap)
    result = poll(wait=4.75)
    assert naps == [api.CLAIM_POLL_SECONDS]
    assert result["task"] is None and result["recall"]["id"] == tid
    assert poll()["recall"] is None
    assert _claim(sending)["task"]["content"] == "下一条"
