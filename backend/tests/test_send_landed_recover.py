"""判成失败、其实已经发到群里的（12-16 东呈、中粮）：会话存档里看到发送号发出了这一条，就改成已发出。"""

import uuid
from datetime import timedelta

import pytest

from app import db, send_queue
from app.config import settings
from app.models import Channel, Message, MessageType, SendAgent, SendTask, Suggestion, SuggestionStatus
from tests.test_sending import AUTH, GROUP, TOKEN, _adopt_send, _claim, _fail, _msg, _online, _task

ACCOUNT = "xiaofan"
PRESSED = "按了发送键，但输入框没有清空。请到群里确认消息有没有发出，再检查企业微信的发送快捷键设置"


@pytest.fixture()
def sending(client, monkeypatch):
    monkeypatch.setattr(settings, "send_agent_token", TOKEN)
    monkeypatch.setattr(settings, "send_min_interval_seconds", 0)
    monkeypatch.setattr(settings, "send_auto_retry_seconds", 0)
    _online(client)
    with db.SessionLocal() as s:
        s.get(SendAgent, "pc1").account_id = ACCOUNT
        s.commit()
    return client


def _archive(external_id, content, *, sender=ACCOUNT, delta=0, recalled=False, group=GROUP["group_id"]):
    with db.SessionLocal() as s:
        now = send_queue._now() + timedelta(seconds=delta)
        s.add(Message(channel=Channel.WECOM, group_id=group, external_id=external_id, sender_id=sender,
                      msg_type=MessageType.TEXT, content=content, sent_at=now, recalled_at=now if recalled else None))
        s.commit()


def _note(external_id):
    with db.SessionLocal() as s:
        msg = s.query(Message).filter_by(external_id=external_id).one()
        task = send_queue.note_archive_landed(s, msg)
        s.commit()
        return task.id if task else None


def _start(client, content="请清理浏览器缓存后再试", n=1):
    sid = _msg(client, n)
    assert _adopt_send(client, sid, content=content).status_code == 200
    return sid, _claim(client)["task"]["id"]


def test_archive_after_failure_marks_sent(sending):
    sid, tid = _start(sending)
    assert _fail(sending, tid, nothing_sent=False, error=PRESSED)["status"] == "failed"
    _archive("landed", "请清理浏览器缓存后再试", delta=-1)
    assert _note("landed") == uuid.UUID(tid)
    t = _task(tid)
    assert t.status.value == "sent" and t.error is None and "已经发到群里" in t.handoff
    with db.SessionLocal() as s:
        sug = s.get(Suggestion, uuid.UUID(sid))
        assert sug.send_status.value == "sent" and sug.sent_at is not None and sug.status == SuggestionStatus.EDITED


def test_archive_before_failure_report(sending):
    # 存档比发送程序的回报先到：回报失败时就直接算发出
    _, tid = _start(sending)
    _archive("early", "请清理浏览器缓存后再试")
    assert _fail(sending, tid, nothing_sent=False, error=PRESSED)["status"] == "sent"


def test_resend_refused_when_already_landed(sending):
    _, tid = _start(sending)
    with db.SessionLocal() as s:  # 存档到之前就报了失败（没在回报时对上）
        s.get(SendTask, uuid.UUID(tid)).claimed_at = send_queue._now() - timedelta(seconds=40)
        s.commit()
    _fail(sending, tid, nothing_sent=False, error=PRESSED)
    with db.SessionLocal() as s:
        s.add(Message(channel=Channel.WECOM, group_id=GROUP["group_id"], external_id="late", sender_id=ACCOUNT,
                      msg_type=MessageType.TEXT, content="请清理浏览器缓存后再试",
                      sent_at=send_queue._now() - timedelta(seconds=3)))
        s.commit()
    r = sending.post(f"/api/send-tasks/{tid}/resend", json={})
    assert r.status_code == 409 and "已经发到群里" in r.json()["detail"]
    t = _task(tid)
    assert t.status.value == "sent" and t.replaced_by is None
    with db.SessionLocal() as s:
        assert s.query(SendTask).count() == 1  # 没有建第二条


@pytest.mark.parametrize("case", ["别的号发的", "撤回了", "文字不一样", "重新发送的那条", "别的群"])
def test_not_recovered(sending, case):
    _, tid = _start(sending)
    _fail(sending, tid, nothing_sent=False, error=PRESSED)
    kw = {"别的号发的": {"sender": "lisi"}, "撤回了": {"recalled": True}, "重新发送的那条": {"delta": 30},
          "别的群": {"group": "wrOTHER"}}.get(case, {})
    _archive("m", "好的，我看一下" if case == "文字不一样" else "请清理浏览器缓存后再试", **kw)
    assert _note("m") is None
    assert _task(tid).status.value == "failed"


def test_message_already_taken_by_earlier_sent_task(sending):
    # 前一条一样的话已经发出、认走了存档里那条：判失败的这条不能也拿它算发出
    _, first = _start(sending, "好的，收到")
    assert sending.post(f"/api/agent/tasks/{first}/result", headers=AUTH,
                        json={"agent_id": "pc1", "ok": True}).status_code == 200
    _archive("first", "好的，收到", delta=-1)
    _, second = _start(sending, "好的，收到", n=2)
    _fail(sending, second, nothing_sent=False, error=PRESSED)
    assert _note("first") is None
    assert _task(second).status.value == "failed"


def test_quote_reply_with_quoted_text_in_front(sending):
    _, tid = _start(sending)
    with db.SessionLocal() as s:
        s.get(SendTask, uuid.UUID(tid)).quote_message_id = s.query(Message).first().id
        s.commit()
    _fail(sending, tid, nothing_sent=False, error=PRESSED)
    _archive("q", "张三：报表导出一直转圈怎么办？\n请清理浏览器缓存后再试")
    assert _note("q") == uuid.UUID(tid)


def test_command_lists_then_applies(sending, monkeypatch, capsys):
    _, tid = _start(sending)
    with db.SessionLocal() as s:  # 上线前就判错的：存档早到了，当时没对
        t = s.get(SendTask, uuid.UUID(tid))
        t.status, t.error, t.finished_at = send_queue.S.FAILED, PRESSED, send_queue._now()
        s.add(Message(channel=Channel.WECOM, group_id=GROUP["group_id"], external_id="old", sender_id=ACCOUNT,
                      msg_type=MessageType.TEXT, content="请清理浏览器缓存后再试", sent_at=send_queue._now()))
        s.commit()
    from app import recover_landed

    monkeypatch.setattr("sys.argv", ["recover_landed"])
    recover_landed.main()
    assert "其实已经发出 1 条" in capsys.readouterr().out and _task(tid).status.value == "failed"
    monkeypatch.setattr("sys.argv", ["recover_landed", "--apply"])
    recover_landed.main()
    assert "已改成已发出" in capsys.readouterr().out and _task(tid).status.value == "sent"
