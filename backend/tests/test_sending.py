"""自动发送队列：工作台确认发送 → 电脑端发送程序领取 → 回报结果。"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app import db
from app.config import settings
from app.models import SendTask

TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
GROUP = {
    "channel": "wecom",
    "group_id": "wrABC",
    "group_name": "某客户-有数项目群",
    "is_external_group": True,
    "sender_id": "wmAbCdEfGhIjKlMnOpQrStUvWxYz012345",  # wm 开头为外部客户
    "sender_name": "张三",
    "content": "报表导出一直转圈怎么办？",
}


@pytest.fixture()
def sending(client, monkeypatch):
    monkeypatch.setattr(settings, "send_agent_token", TOKEN)
    monkeypatch.setattr(settings, "send_min_interval_seconds", 0)
    return client


def _msg(client, n=1, **kw):
    sent_at = datetime.now(timezone.utc).isoformat()
    r = client.post("/api/messages", json={**GROUP, "external_id": f"m{n}", "sent_at": sent_at, **kw})
    assert r.status_code == 201
    items = client.get("/api/inbox", params={"view": "all"}).json()
    return next(i["suggestion"]["id"] for i in items if i["message"]["id"] == r.json()["id"])


def _online(client, ready=True, agent="pc1"):
    r = client.post("/api/agent/heartbeat", headers=AUTH, json={"agent_id": agent, "wecom_ready": ready})
    assert r.status_code == 200


def _adopt_send(client, sid, **kw):
    return client.post(f"/api/suggestions/{sid}/adopt", json={"send": True, "operator": "李四", **kw})


def _claim(client, agent="pc1"):
    r = client.post("/api/agent/claim", headers=AUTH, json={"agent_id": agent})
    assert r.status_code == 200
    return r.json()


def _report(client, task_id, ok, error=None, agent="pc1"):
    return client.post(f"/api/agent/tasks/{task_id}/result", headers=AUTH,
                       json={"agent_id": agent, "ok": ok, "error": error})


def _sug(client, sid, view="all"):
    return next(i["suggestion"] for i in client.get("/api/inbox", params={"view": view}).json()
                if i["suggestion"] and i["suggestion"]["id"] == sid)


def _in_view(client, sid, view):
    return any(i["suggestion"] and i["suggestion"]["id"] == sid
               for i in client.get("/api/inbox", params={"view": view}).json())


def test_full_send_flow(sending):
    _online(sending)
    status = sending.get("/api/send/status").json()
    assert status["enabled"] and status["ready"] and status["agents"][0]["agent_id"] == "pc1"

    sid = _msg(sending)
    r = _adopt_send(sending, sid, content="您好，请清理缓存后重试")
    assert r.status_code == 200 and r.json()["delivery"] == "agent"
    assert r.json()["suggestion"]["send_status"] == "queued"
    # 还没发出，留在待处理里
    assert _in_view(sending, sid, "todo") and not _in_view(sending, sid, "done")

    task = _claim(sending)["task"]
    assert task["group_name"] == "某客户-有数项目群" and task["content"] == "您好，请清理缓存后重试"
    assert _sug(sending, sid)["send_status"] == "sending"
    assert _claim(sending)["task"] is None  # 没有别的任务

    assert _report(sending, task["id"], True).json()["status"] == "sent"
    assert _report(sending, task["id"], True).status_code == 200  # 重复回报幂等
    sug = _sug(sending, sid)
    assert sug["send_status"] == "sent" and sug["sent_at"] and sug["status"] == "edited"
    assert _in_view(sending, sid, "done") and not _in_view(sending, sid, "todo")


@pytest.mark.parametrize("path", ["adopt", "conversation", "resend", "cancel"])
def test_reflow_only_after_sent(sending, monkeypatch, path):
    from app.ai import embedding, reflow, similar
    from app.models import KnowledgeCandidate, QaEntry, SendStatus, Suggestion
    from tests.test_feedback import FakeEmbedding

    monkeypatch.setattr(embedding, "_client", FakeEmbedding())
    calls = []
    original = reflow.after_reply

    def record(sid):
        with db.SessionLocal() as s:
            calls.append((str(sid), s.get(Suggestion, sid).send_status))
        original(sid)

    monkeypatch.setattr(reflow, "after_reply", record)
    _online(sending)
    sid = _msg(sending)
    content = "请改用后台导出，完成后在下载中心领取文件。"
    if path == "conversation":
        r = sending.post("/api/conversations/send", json={"channel": "wecom", "group_id": GROUP["group_id"],
                                                         "suggestion_id": sid, "content": content})
        assert r.status_code == 201
    else:
        assert _adopt_send(sending, sid, content=content).status_code == 200

    def check_empty():
        assert calls == [] and similar.backfill() == 0
        with db.SessionLocal() as s:
            assert s.scalar(select(QaEntry)) is None and s.scalar(select(KnowledgeCandidate)) is None

    check_empty()
    if path == "cancel":
        assert sending.post(f"/api/suggestions/{sid}/cancel-send").status_code == 200
        check_empty()
        return
    tid = _claim(sending)["task"]["id"]
    if path == "resend":
        assert _report(sending, tid, False, "没发出").status_code == 200
        check_empty()
        assert sending.post(f"/api/send-tasks/{tid}/resend").status_code == 200
        tid = _claim(sending)["task"]["id"]
    check_empty()
    for _ in range(2):
        assert _report(sending, tid, True).status_code == 200
    assert calls == [(sid, SendStatus.SENT)]
    with db.SessionLocal() as s:
        assert s.scalars(select(QaEntry.answer)).all() == [content]
        assert s.scalars(select(KnowledgeCandidate.customer_reply)).all() == [content]


@pytest.mark.parametrize("cancel", [False, True])
def test_reflow_when_failed_send_marked_sent_by_hand(sending, monkeypatch, cancel):
    """失败后点「已另外发出」：同事手动发了，要进历史经验；取消后点「不发了」：没发，不进。"""
    from app.ai import reflow

    calls = []
    monkeypatch.setattr(reflow, "after_reply", calls.append)
    _online(sending)
    sid = _msg(sending)
    assert _adopt_send(sending, sid).status_code == 200
    if cancel:
        assert sending.post(f"/api/suggestions/{sid}/cancel-send").status_code == 200
        with db.SessionLocal() as s:
            tid = str(s.scalar(select(SendTask.id)))
    else:
        tid = _claim(sending)["task"]["id"]
        assert _report(sending, tid, False, "没发出").status_code == 200
    assert not calls
    assert sending.post(f"/api/send-tasks/{tid}/mark-manual-sent").status_code == 200
    assert calls == ([] if cancel else [uuid.UUID(sid)])


def test_reflow_waits_for_commit_and_ignores_duplicate_sync(sending, monkeypatch):
    from app import send_queue
    from app.ai import reflow
    from app.models import SendStatus

    calls = []
    monkeypatch.setattr(reflow, "after_reply", calls.append)
    _online(sending)
    assert _adopt_send(sending, _msg(sending)).status_code == 200
    with db.SessionLocal() as s:
        task = s.scalar(select(SendTask))
        task.status = SendStatus.SENT
        send_queue._sync(s, task)
        s.rollback()
        s.commit()
        assert not calls
        with s.begin_nested() as nested:
            task.status = SendStatus.SENT
            send_queue._sync(s, task)
            nested.rollback()
        s.commit()
        assert not calls
        task.status = SendStatus.SENT
        send_queue._sync(s, task)
        send_queue._sync(s, task)
        assert not calls
        s.commit()
        send_queue._sync(s, task)
        s.commit()
        assert calls == [task.suggestion_id]


def test_backfill_checks_latest_send_or_manual(client, monkeypatch):
    from app.ai import embedding, similar
    from app.models import Channel, Message, QaEntry, SendStatus, Suggestion, SuggestionStatus
    from tests.test_feedback import FakeEmbedding

    monkeypatch.setattr(embedding, "_client", FakeEmbedding())
    now = datetime.now(timezone.utc)
    with db.SessionLocal() as s:
        for name, states in [("手动", []), ("未发", []), ("已发", ["failed", "sent"]),
                             ("失败", ["sent", "failed"]), ("排队", ["queued"]), ("取消", ["cancelled"])]:
            msg = Message(channel=Channel.WECOM, external_id=name, group_id="wr1", sender_id=GROUP["sender_id"],
                          content=GROUP["content"], sent_at=now)
            s.add(msg)
            s.flush()
            sug = Suggestion(message_id=msg.id, status=SuggestionStatus.EDITED, final_content=name,
                             delivery="manual" if name == "手动" else "agent")
            s.add(sug)
            s.flush()
            for i, state in enumerate(states):
                s.add(SendTask(channel=msg.channel, group_id=msg.group_id, group_name="客户群", suggestion_id=sug.id,
                               status=SendStatus(state), created_at=now + timedelta(seconds=i)))
        s.commit()
    assert similar.backfill() == 2
    with db.SessionLocal() as s:
        assert set(s.scalars(select(QaEntry.answer))) == {"手动", "已发"}


def test_agent_auth(sending, monkeypatch):
    body = {"agent_id": "pc1"}
    assert sending.post("/api/agent/claim", json=body).status_code == 401
    assert sending.post("/api/agent/claim", json=body, headers={"Authorization": "Bearer wrong"}).status_code == 401
    monkeypatch.setattr(settings, "send_agent_token", "")
    assert sending.post("/api/agent/claim", json=body, headers=AUTH).status_code == 503


def test_rejected_when_offline_or_not_logged_in(sending):
    sid = _msg(sending)
    r = _adopt_send(sending, sid)
    detail = r.json()["detail"]
    assert r.status_code == 409 and "没连上" in detail and "消息没发出去" in detail and "@技术支持小易" in detail
    assert "复制" not in detail and "发送号" not in detail
    _online(sending, ready=False)
    assert _adopt_send(sending, sid).status_code == 409
    assert sending.get("/api/send/status").json()["ready"] is False
    # 被拒绝时建议保持未处理，可以改为复制发送
    assert _sug(sending, sid)["status"] == "ready"
    assert sending.post(f"/api/suggestions/{sid}/adopt", json={}).json()["delivery"] == "manual"


def test_rejected_when_disabled(client):
    sid = _msg(client)
    r = _adopt_send(client, sid)
    assert r.status_code == 409 and "未启用" in r.json()["detail"]


def test_unknown_or_duplicate_group_name(sending):
    _online(sending)
    sid = _msg(sending, group_id="wrNoName", group_name=None)
    r = _adopt_send(sending, sid)
    assert r.status_code == 409 and "名字" in r.json()["detail"]

    _msg(sending, n=2, group_id="wrOther")  # 另一个群同名
    sid = _msg(sending, n=3)
    r = _adopt_send(sending, sid)
    assert r.status_code == 409 and "不止一个群" in r.json()["detail"]


def test_only_wecom(sending):
    _online(sending)
    sid = _msg(sending, channel="feishu")
    detail = _adopt_send(sending, sid).json()["detail"]
    assert "飞书机器人没连上" in detail and "复制" not in detail


def test_group_hourly_limit(sending, monkeypatch):
    monkeypatch.setattr(settings, "send_group_max_per_hour", 2)
    _online(sending)
    for n in (1, 2):
        assert _adopt_send(sending, _msg(sending, n=n)).status_code == 200
    r = _adopt_send(sending, _msg(sending, n=3))
    assert r.status_code == 409 and "上限" in r.json()["detail"]


def test_min_interval_between_sends(sending, monkeypatch):
    monkeypatch.setattr(settings, "send_min_interval_seconds", 30)
    _online(sending)
    for n in (1, 2):
        _adopt_send(sending, _msg(sending, n=n))
    assert _claim(sending)["task"] is not None
    second = _claim(sending)
    assert second["task"] is None and 0 < second["retry_after"] <= 30


def test_failure_then_resend_or_manual(sending):
    _online(sending)
    sid = _msg(sending)
    _adopt_send(sending, sid)
    task = _claim(sending)["task"]
    _report(sending, task["id"], False, "没有找到群「某客户-有数项目群」，未发送")
    sug = _sug(sending, sid)
    assert sug["send_status"] == "failed" and "没有找到群" in sug["send_error"]
    assert _in_view(sending, sid, "todo")

    r = sending.post(f"/api/suggestions/{sid}/resend", json={"operator": "李四"})
    assert r.status_code == 200 and r.json()["send_status"] == "queued" and r.json()["send_error"] is None
    # 排队中不能重发、不能标记手动
    assert sending.post(f"/api/suggestions/{sid}/resend", json={}).status_code == 409
    assert sending.post(f"/api/suggestions/{sid}/mark-manual-sent").status_code == 409

    task2 = _claim(sending)["task"]
    assert task2["id"] != task["id"]
    _report(sending, task2["id"], False, "企业微信未登录")
    r = sending.post(f"/api/suggestions/{sid}/mark-manual-sent")
    assert r.json()["send_status"] == "manual" and r.json()["delivery"] == "manual"
    assert _in_view(sending, sid, "done")


def test_cancel_queued_only(sending):
    _online(sending)
    sid = _msg(sending)
    _adopt_send(sending, sid)
    assert sending.post(f"/api/suggestions/{sid}/cancel-send").json()["send_status"] == "cancelled"
    assert _claim(sending)["task"] is None  # 取消的不会被领取
    assert _in_view(sending, sid, "todo")

    sending.post(f"/api/suggestions/{sid}/resend", json={})
    _claim(sending)
    r = sending.post(f"/api/suggestions/{sid}/cancel-send")
    assert r.status_code == 409 and "无法撤回" in r.json()["detail"]


def test_report_by_other_agent_rejected(sending):
    _online(sending)
    _adopt_send(sending, _msg(sending))
    task = _claim(sending)["task"]
    assert _report(sending, task["id"], True, agent="pc2").status_code == 409
    assert _report(sending, "00000000-0000-0000-0000-000000000000", True).status_code == 404


def _shift(task_id, **delta):
    """把任务的时间往前拨，模拟时间流逝。"""
    import uuid

    with db.SessionLocal() as s:
        t = s.get(SendTask, uuid.UUID(task_id))
        t.created_at -= timedelta(**delta)
        if t.claimed_at:
            t.claimed_at -= timedelta(**delta)
        s.commit()


def test_stale_queued_task_expires(sending):
    _online(sending)
    sid = _msg(sending)
    _adopt_send(sending, sid)
    with db.SessionLocal() as s:
        task_id = str(s.query(SendTask).one().id)
    _shift(task_id, minutes=settings.send_queue_timeout_minutes + 1)
    assert _claim(sending)["task"] is None  # 过时的回复不再发出
    sug = _sug(sending, sid)
    assert sug["send_status"] == "failed" and "没有发出" in sug["send_error"]


def test_sending_timeout_marks_unknown_and_accepts_late_result(sending):
    _online(sending)
    sid = _msg(sending)
    _adopt_send(sending, sid)
    task = _claim(sending)["task"]
    _shift(task["id"], minutes=settings.send_result_timeout_minutes + 1)
    sug = _sug(sending, sid)
    assert sug["send_status"] == "failed" and "确认" in sug["send_error"]
    # 迟到的结果仍然接受
    assert _report(sending, task["id"], True).json()["status"] == "sent"
    assert _sug(sending, sid)["send_status"] == "sent"


def test_heartbeat_offline_after_timeout(sending, monkeypatch):
    _online(sending)
    monkeypatch.setattr(settings, "send_agent_offline_seconds", -1)
    assert sending.get("/api/send/status").json() == {
        "enabled": True, "ready": False, "agents": [], "offline": ["pc1"], "feishu": None, "dingtalk": None, "popo": None}


def test_claim_waits_for_new_task(sending, monkeypatch):
    """发送程序带着 wait 来领任务：没有任务时服务端先等着，任务一来马上交出去。"""
    from app import send_queue
    from app.api import sending as sending_api
    from app.models import Channel

    _online(sending)
    _msg(sending)
    naps = []

    async def nap(seconds):
        naps.append(seconds)
        if len(naps) == 3:  # 等到第 3 下时，技术支持点了确认发送
            with db.SessionLocal() as s:
                send_queue.enqueue(s, Channel.WECOM, GROUP["group_id"], "稍等，马上处理", [], "李四")
                s.commit()

    monkeypatch.setattr(sending_api, "_nap", nap)
    r = sending.post("/api/agent/claim", headers=AUTH, json={"agent_id": "pc1", "wait": 20})
    assert r.status_code == 200 and r.json()["task"]["content"] == "稍等，马上处理"
    assert len(naps) == 3 and max(naps) <= sending_api.CLAIM_POLL_SECONDS


def test_claim_wait_gives_up_after_wait_seconds(sending, monkeypatch):
    from app.api import sending as sending_api

    clock = [0.0]

    async def nap(seconds):
        clock[0] += seconds

    monkeypatch.setattr(sending_api.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(sending_api, "_nap", nap)
    _online(sending)
    r = sending.post("/api/agent/claim", headers=AUTH, json={"agent_id": "pc1", "wait": 2})
    assert r.status_code == 200 and r.json() == {"task": None, "recall": None, "retry_after": 0}
    assert 2 <= clock[0] < 2.2
    # 等待时间有上限，免得一个请求挂太久
    assert sending.post("/api/agent/claim", headers=AUTH, json={"agent_id": "pc1", "wait": 300}).status_code == 422


def test_claim_wait_respects_min_interval(sending, monkeypatch):
    """两条消息之间的最小间隔照旧：等待期间不会提前把下一条交出去，间隔一到马上交。"""
    from app.api import sending as sending_api

    monkeypatch.setattr(settings, "send_min_interval_seconds", 5)
    _online(sending)
    for n in (1, 2):
        _adopt_send(sending, _msg(sending, n=n))
    assert _claim(sending)["task"] is not None
    naps = []

    async def nap(seconds):
        naps.append(seconds)
        with db.SessionLocal() as s:  # 假装时间过去了：把上一条的领取时间往前拨
            for t in s.scalars(select(SendTask)).all():
                if t.claimed_at:
                    t.claimed_at -= timedelta(seconds=seconds + 0.01)
            s.commit()

    monkeypatch.setattr(sending_api, "_nap", nap)
    r = sending.post("/api/agent/claim", headers=AUTH, json={"agent_id": "pc1", "wait": 20})
    assert r.json()["task"] is not None
    assert len(naps) == 1 and 4 < naps[0] <= 5


def test_claim_wait_stops_when_agent_gone(sending, monkeypatch):
    """发送程序在等任务时断开了：之后来的任务不能交给它（否则任务会卡在「发送中」没人发）。"""
    from starlette.requests import Request

    from app.api import sending as sending_api

    _online(sending)
    sid = _msg(sending)
    gone = []

    async def nap(seconds):
        gone.append(True)

    async def is_disconnected(self):
        return bool(gone)

    monkeypatch.setattr(sending_api, "_nap", nap)
    monkeypatch.setattr(Request, "is_disconnected", is_disconnected)
    r = sending.post("/api/agent/claim", headers=AUTH, json={"agent_id": "pc1", "wait": 20})
    assert r.json()["task"] is None and len(gone) == 1
    assert _adopt_send(sending, sid).status_code == 200
    assert _sug(sending, sid)["send_status"] == "queued"


# ---------- 确定没发出时自动重试 ----------


def _fail(client, task_id, reason=None, nothing_sent=True, error="没认出聊天标题，未发送", agent="pc1"):
    r = client.post(f"/api/agent/tasks/{task_id}/result", headers=AUTH,
                    json={"agent_id": agent, "ok": False, "error": error, "nothing_sent": nothing_sent, "reason": reason})
    assert r.status_code == 200
    return r.json()


def _task(task_id):
    import uuid
    with db.SessionLocal() as s:
        t = s.get(SendTask, uuid.UUID(task_id))
        s.expunge(t)
        return t


def test_auto_retry_until_limit(sending, monkeypatch):
    # 下午真机：发送电脑没认出聊天标题，什么都没发出，只能靠同事手动点重新发送
    monkeypatch.setattr(settings, "send_auto_retry_seconds", 0)
    _online(sending)
    sid = _msg(sending)
    assert _adopt_send(sending, sid).status_code == 200
    task_id = _claim(sending)["task"]["id"]
    for n in (1, 2):
        assert _fail(sending, task_id)["status"] == "queued"
        t = _task(task_id)
        assert t.auto_retries == n and "自动重试" in t.handoff and t.error is None
        assert _claim(sending)["task"]["id"] == task_id  # 还是这台再试一次
    assert _fail(sending, task_id)["status"] == "failed"  # 重试次数用完：失败，留给同事
    assert "没认出聊天标题" in _task(task_id).error


def test_auto_retry_waits(sending, monkeypatch):
    monkeypatch.setattr(settings, "send_auto_retry_seconds", 30)
    _online(sending)
    assert _adopt_send(sending, _msg(sending)).status_code == 200
    task_id = _claim(sending)["task"]["id"]
    assert _fail(sending, task_id, reason="wecom_unavailable")["status"] == "queued"
    out = _claim(sending)
    assert out["task"] is None and 20 < out["retry_after"] <= 30
    import uuid
    with db.SessionLocal() as s:
        s.get(SendTask, uuid.UUID(task_id)).retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        s.commit()
    assert _claim(sending)["task"]["id"] == task_id


def test_auto_retry_skipped_when_already_in_group(sending, monkeypatch):
    # 重试前同事已经在企业微信里手动发了：不再发，免得客户群里出现两遍
    monkeypatch.setattr(settings, "send_auto_retry_seconds", 0)
    _online(sending)
    assert _adopt_send(sending, _msg(sending), content="请清理浏览器缓存后再试").status_code == 200
    task_id = _claim(sending)["task"]["id"]
    assert _fail(sending, task_id)["status"] == "queued"
    later = (datetime.now(timezone.utc) + timedelta(seconds=2)).isoformat()
    assert sending.post("/api/messages", json={**GROUP, "external_id": "manual", "sent_at": later, "sender_id": "lisi",
                                               "sender_name": "李四", "content": "请清理浏览器缓存后再试"}).status_code == 201
    assert _claim(sending)["task"] is None
    t = _task(task_id)
    assert t.status.value == "sent" and "没有再发" in t.handoff


@pytest.mark.parametrize("case,expected", [
    ("旧同文", "sending"), ("文字已撤回", "sending"), ("同事已发文字", "sent"),
    ("缺附件", "failed"), ("附件已撤回", "failed"), ("少一份", "failed"),
    ("同名不同内容", "failed"), ("客户发的附件", "failed"), ("全部发出", "sent"),
])
def test_auto_retry_checks_archive_parts(sending, monkeypatch, tmp_path, case, expected):
    from app import attachments, send_queue
    from app.models import Channel, Message, MessageType, Suggestion, SuggestionStatus

    monkeypatch.setattr(settings, "send_auto_retry_seconds", 0)
    monkeypatch.setattr(settings, "attachment_dir", str(tmp_path))
    _online(sending)
    _msg(sending, sent_at=(send_queue._now() - timedelta(seconds=10)).isoformat())
    with db.SessionLocal() as s:
        pdf = attachments.save(s, b"pdf", "说明.pdf", "upload")
        files = [] if case in ("文字已撤回", "同事已发文字") else [pdf.id]
        if case == "少一份":
            files.append(pdf.id)
        task = send_queue.enqueue(s, Channel.WECOM, GROUP["group_id"], "好的", files, "李四")
        tid = str(task.id)
        s.commit()
    assert _claim(sending)["task"]["id"] == tid
    assert _fail(sending, tid)["status"] == "queued"
    with db.SessionLocal() as s:
        now = send_queue._now()
        s.add(Message(channel=Channel.WECOM, group_id=GROUP["group_id"], external_id="manual",
                      sender_id="lisi", msg_type=MessageType.TEXT, content="好的",
                      sent_at=now - timedelta(seconds=24) if case == "旧同文" else now,
                      recalled_at=now if case == "文字已撤回" else None))
        if files and case not in ("旧同文", "缺附件"):
            if case == "同名不同内容":
                pdf = attachments.save(s, b"other", "说明.pdf", "channel")
            s.add(Message(channel=Channel.WECOM, group_id=GROUP["group_id"], external_id="pdf",
                          sender_id=GROUP["sender_id"] if case == "客户发的附件" else "lisi",
                          msg_type=MessageType.FILE, content="[文件] 说明.pdf", attachment_id=pdf.id,
                          sent_at=now, recalled_at=now if case == "附件已撤回" else None))
        s.commit()
    claimed = _claim(sending)["task"]
    task = _task(tid)
    assert task.status.value == expected
    assert bool(claimed) == (expected == "sending")
    if expected == "failed":
        assert task.error == "群里已经有同样的文字，附件没看到发出去，请确认后重发附件"
    with db.SessionLocal() as s:
        assert (s.scalar(select(Suggestion)).status == SuggestionStatus.ANSWERED) == (expected == "sent")


@pytest.mark.parametrize("kw", [{"nothing_sent": False}, {"reason": "ambiguous_group"}, {"reason": "name_truncated"}])
def test_no_auto_retry_when_unsure_or_hopeless(sending, monkeypatch, kw):
    # 可能已经发出（按过发送键）不能自动重发；同名群、群名显示不全再试也一样
    monkeypatch.setattr(settings, "send_auto_retry_seconds", 0)
    _online(sending)
    assert _adopt_send(sending, _msg(sending)).status_code == 200
    task_id = _claim(sending)["task"]["id"]
    assert _fail(sending, task_id, **kw)["status"] == "failed"


def test_sending_timeout_gives_big_files_more_time(sending):
    """带大文件的任务：发送电脑要先下载 60MB，期限按大小放宽（每 10MB 多 1 分钟），不会传到一半被标成结果未知。"""
    import uuid

    from app import attachments
    from app.models import Attachment

    _online(sending)
    _msg(sending)
    with db.SessionLocal() as s:
        att = attachments.save(s, b"PK\x03\x04", "用户手册.docx", "upload")
        s.get(Attachment, att.id).size = 60 * 1024 * 1024
        s.commit()
        att_id = str(att.id)
    r = sending.post("/api/conversations/send", json={"channel": GROUP["channel"], "group_id": GROUP["group_id"],
                                                      "content": "", "attachment_ids": [att_id]})
    assert r.status_code == 201, r.text
    task = _claim(sending)["task"]

    def status():
        sending.get("/api/inbox", params={"view": "all"})  # 查列表时顺带清理超时任务
        with db.SessionLocal() as s:
            t = s.get(SendTask, uuid.UUID(task["id"]))
            return t.status.value, t.timed_out

    _shift(task["id"], minutes=settings.send_result_timeout_minutes + 5)
    assert status()[0] == "sending"  # 3 + 6 分钟内还在等
    _shift(task["id"], minutes=5)
    assert status() == ("failed", True)


def test_claim_gives_recent_group_chat(sending):
    """发送任务带上这个群最近几条文字消息（新的在前）：发送号给群设了备注、搜群名只搜到显示成备注的群时，
    发送程序点开后拿来核对是不是这个群。太短的、撤回的、别的群的、两周前的不给。"""
    _online(sending)
    old = (datetime.now(timezone.utc) - timedelta(days=20)).isoformat()
    _msg(sending, 1, content="两周多以前说的一句比较长的话", sent_at=old)
    _msg(sending, 2, content="我的识别码是 ABC-123，麻烦\n帮忙看一下")
    _msg(sending, 3, content="好的谢谢")
    _msg(sending, 4, content="别的群里说的一句比较长的话", group_id="wrOTHER", group_name="别的群")
    sid = _msg(sending, 5, content="报表导出一直转圈怎么办？")
    assert _adopt_send(sending, sid, content="您好").status_code == 200
    task = _claim(sending)["task"]
    assert task["recent"] == ["报表导出一直转圈怎么办？", "我的识别码是 ABC-123，麻烦 帮忙看一下"]

