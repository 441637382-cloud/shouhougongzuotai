"""发送端回报成功不等于每个企微文件都已进入存档。仅使用内存库。"""
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select

from app import db, send_queue
from app.api.conversations import _outbox
from app.models import Attachment, Channel, Message, MessageType, SendAgent, SendStatus, SendTask


def _file(session, name, digest, size=82_000_000):
    f = Attachment(filename=name, sha256=digest * 64, size=size, mime="application/octet-stream", source="upload")
    session.add(f)
    session.flush()
    return f


def _task(session, files, account="original"):
    at = send_queue._now() - timedelta(minutes=8)
    session.add(SendAgent(agent_id="pc", account_id=account, wecom_ready=True))
    task = SendTask(channel=Channel.WECOM, group_id="sample", group_name="示例", agent_id="pc",
                    status=SendStatus.SENT, attachment_ids=[str(f.id) for f in files],
                    created_at=at, claimed_at=at, finished_at=at + timedelta(seconds=20))
    session.add(task)
    session.commit()
    return task


def _archive(session, task, f, sender="original", delta=2, group="sample", download=True):
    msg = Message(channel=task.channel, group_id=group, external_id=str(uuid.uuid4()),
                  sender_id=sender, msg_type=MessageType.FILE, content=f"[文件] {f.filename}",
                  sent_at=task.finished_at + timedelta(seconds=delta), attachment=f if download else None)
    session.add(msg)
    session.commit()
    return msg


def _read(session, task, matched, complete=False):
    (out,) = _outbox(session, task.channel, task.group_id)
    assert out.status == SendStatus.SENT
    assert out.landed is complete
    assert out.archived_file_indexes == matched
    assert len(out.message_ids) == len(matched)
    assert not out.partially_sent
    assert not task.auto_retries and not task.replaced_by
    assert session.scalars(select(SendTask)).all() == [task]


def test_two_files_partial_then_archive_catches_up(client):
    with db.SessionLocal() as s:
        first, second = _file(s, "a.part2", "a"), _file(s, "a.part1", "b")
        t = _task(s, [first, second])
        _read(s, t, [])  # 已过三分钟，不能把待核实的文件隐藏
        _archive(s, t, first)
        _archive(s, t, second, sender="someone-else")
        _archive(s, t, second, group="other")
        _read(s, t, [0])
        msg = _archive(s, t, second, delta=360, download=False)
        _read(s, t, [0])
        msg.attachment = _file(s, second.filename, "b")
        s.commit()
        _read(s, t, [0, 1], True)
        _read(s, t, [0, 1], True)


@pytest.mark.parametrize("case", ["same-name", "different-size", "other-account", "unknown-account",
                                  "before-claim", "outside-window", "substring", "single"])
def test_single_file_requires_archive_evidence(client, case):
    with db.SessionLocal() as s:
        f = _file(s, "one.pdf", "a")
        t = _task(s, [f], None if case == "unknown-account" else "original")
        other = _file(s, "one.pdf.old" if case == "substring" else f.filename,
                      "c" if case == "same-name" else "a", f.size + int(case == "different-size"))
        _archive(s, t, other, sender="other" if case == "other-account" else "original",
                 delta={"before-claim": -22, "outside-window": 601}.get(case, 1))
        _read(s, t, [0] if case == "single" else [], case == "single")


def test_one_message_cannot_confirm_two_files(client):
    with db.SessionLocal() as s:
        f = _file(s, "one.pdf", "a")
        t = _task(s, [f, f])
        _archive(s, t, f)
        _read(s, t, [0])


def test_same_filename_reversed_order_and_recall(client):
    with db.SessionLocal() as s:
        first, second = _file(s, "one.pdf", "a"), _file(s, "one.pdf", "b")
        t = _task(s, [first, second])
        m2 = _archive(s, t, second)
        _read(s, t, [1])
        m1 = _archive(s, t, first, delta=4)
        _read(s, t, [0, 1], True)
        m2.recalled_at = send_queue._now()
        assert send_queue.note_archive_recall(s, m2) == t and t.recall_status == "partial"
        m1.recalled_at = send_queue._now()
        assert send_queue.note_archive_recall(s, m1) == t and t.recall_status == "recalled"


def test_reuse_checks_wecom_checksum_before_linking(client, monkeypatch, tmp_path):
    import hashlib

    from app import attachments
    from app.channels.wecom.media import _own_upload
    from app.config import settings

    monkeypatch.setattr(settings, "attachment_dir", str(tmp_path))
    with db.SessionLocal() as s:
        original = attachments.save(s, b"first", "same.bin", "upload")
        original.created_at = send_queue._now() - timedelta(minutes=1)
        attachments.save(s, b"other", "same.bin", "upload")
        s.commit()
        msg = Message(sender_id="staff", msg_type=MessageType.FILE)
        assert _own_upload(s, msg, "same.bin", 5) is None
        msg.raw = {"file": {"md5sum": "f" * 32}}
        assert _own_upload(s, msg, "same.bin", 5) is None
        msg.raw = {"file": {"md5sum": hashlib.md5(b"first", usedforsecurity=False).hexdigest().upper()}}
        assert _own_upload(s, msg, "same.bin", 5) == original
        attachments.path_of(original.id).unlink()
        assert _own_upload(s, msg, "same.bin", 5) is None


def test_failed_file_resend_guard_survives_pending_archive_download(client):
    """原重发保护在附件下载前就生效。页面仍不能因此把它标成逐份已核实。"""
    with db.SessionLocal() as s:
        f = _file(s, "one.pdf", "a")
        t = _task(s, [f])
        t.status = SendStatus.FAILED
        _archive(s, t, f, delta=-1, download=False)
        with pytest.raises(send_queue.AlreadyLanded):
            send_queue.resend_task(s, t, "示例")
        _read(s, t, [])
