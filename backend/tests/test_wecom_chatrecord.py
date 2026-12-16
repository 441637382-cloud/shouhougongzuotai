"""企业微信转发的聊天记录（泡泡 #48）：展开里面的文字、下载里面的图片文件、AI 也看得到。"""

import json
from datetime import datetime, timezone

from sqlalchemy import select

from app import db
from app.ai import suggest
from app.channels.wecom import chatrecord
from app.channels.wecom.archive import ArchiveSyncer, set_syncer, to_message_in
from app.channels.wecom.directory import GroupInfo
from app.models import Channel, Message, MessageType
from tests.test_wecom import CUST, KEY, FakeDirectory, _item, rec
from tests.test_workspace import PNG, MediaArchive, ws  # noqa: F401  ws 是夹具


def _entry(kind, content, ts=1765868681):
    return {"type": kind, "msgtime": ts, "from_chatroom": False, "content": json.dumps(content, ensure_ascii=False)}


def _record(msgid="cr1", items=None, title="张三的聊天记录"):
    items = items if items is not None else [
        _entry("ChatRecordText", {"content": "总表数大概19万，元数据采集很慢"}),
        _entry("ChatRecordImage", {"md5sum": "x", "filesize": len(PNG), "sdkfileid": "IMG1"}),
        _entry("ChatRecordImage", {"md5sum": "y", "filesize": 10, "sdkfileid": "GONE"}),
        _entry("ChatRecordFile", {"filename": "采集日志.txt", "fileext": "txt", "md5sum": "z", "filesize": 5,
                                  "sdkfileid": "FILE1"}),
        # 12-09 以前的老数据里出现过：记录里又转了一段记录，type 是小写的 chatrecord
        _entry("chatrecord", {"title": "李四的聊天记录", "item": [_entry("ChatRecordText", {"content": "里面那句"})]}),
    ]
    return rec(msgid, CUST, msgtype="chatrecord", chatrecord={"title": title, "item": items})


def test_parse_chat_record():
    parsed = chatrecord.parse(_record())
    assert parsed["title"] == "张三的聊天记录"
    kinds = [i["kind"] for i in parsed["items"]]
    assert kinds == ["text", "image", "image", "file", "other"]
    assert parsed["items"][0]["at"] == 1765868681000  # 秒换成毫秒
    assert parsed["items"][3]["name"] == "采集日志.txt"
    assert "里面那句" in parsed["items"][4]["text"]
    text = chatrecord.summary(parsed)
    assert text.splitlines()[:5] == ["[聊天记录] 张三的聊天记录", "总表数大概19万，元数据采集很慢", "[图片]", "[图片]",
                                     "[文件] 采集日志.txt"]
    # 存库、给页面的不带 sdkfileid
    assert "IMG1" not in json.dumps(chatrecord.public(parsed))
    assert [n for n, _ in chatrecord.media_items(_record())] == [1, 2, 3]
    assert chatrecord.parse(rec("t1", CUST, "你好")) is None


def test_archive_message_is_text_with_record():
    msg = to_message_in(_record(), GroupInfo("南阳交投-网易-BD-支持", True, {CUST: "Do"}))
    assert msg.msg_type == MessageType.TEXT and msg.content.startswith("[聊天记录] 张三的聊天记录\n总表数大概19万")
    assert msg.record["items"][1] == {"kind": "image", "at": 1765868681000, "name": "", "size": len(PNG)}


def test_chat_record_media_downloaded_and_shown(ws):  # noqa: F811
    archive = MediaArchive([_item(1, _record())], {"IMG1": PNG, "FILE1": b"error"})
    syncer = ArchiveSyncer(lambda: archive, {"1": KEY}, FakeDirectory())
    set_syncer(syncer)
    try:
        assert syncer.sync_once() == 1
        page = ws.get("/api/conversation", params={"channel": "wecom", "group_id": "wrROOM1"}).json()
        m = page["items"][0]["message"]
        assert m["msg_type"] == "text" and m["content"].startswith("[聊天记录]")
        items = m["record"]["items"]
        assert items[1]["attachment"]["mime"] == "image/png"
        assert ws.get(f"/api/attachments/{items[1]['attachment']['id']}").content == PNG
        assert items[3]["attachment"]["filename"] == "采集日志.txt"
        assert "attachment" not in items[2] and "媒体已过期" in items[2]["error"]
        assert m["media_error"] == "聊天记录里有 1 个图片或文件没下载下来"
        # 重新下载：只补没下载下来的那张
        archive.blobs["GONE"] = PNG
        r = ws.post(f"/api/messages/{m['id']}/fetch-media")
        assert r.status_code == 200 and r.json()["media_error"] is None
        fixed = r.json()["record"]["items"]
        assert fixed[2]["attachment"]["mime"] == "image/png" and "error" not in fixed[2]
        assert fixed[1]["attachment"]["id"] == items[1]["attachment"]["id"]
        # AI 看聊天记录时，这条带上记录里的文字
        with db.SessionLocal() as s:
            msg = s.scalar(select(Message).where(Message.external_id == "cr1"))
            assert len(suggest._media_of(msg)) == 3
            assert "总表数大概19万" in suggest._line(msg)
    finally:
        set_syncer(None)


def test_backfill_old_chat_records(ws):  # noqa: F811
    # 上线前入库的：只有「[聊天记录]」，类型是 other
    archive = MediaArchive([], {"IMG1": PNG, "GONE": PNG, "FILE1": b"error"})
    set_syncer(ArchiveSyncer(lambda: archive, {"1": KEY}, FakeDirectory()))
    try:
        with db.SessionLocal() as s:
            raw = _record("old1")
            s.add(Message(channel=Channel.WECOM, external_id="old1", group_id="wrROOM1", group_name="某客户-有数项目群",
                          is_external_group=True, sender_id=CUST, sender_name="王工", msg_type=MessageType.OTHER,
                          content="[聊天记录]", sent_at=datetime.now(timezone.utc), raw=raw))
            s.commit()
        assert chatrecord.backfill(dry_run=True) == {"messages": 1, "updated": 1, "media": 1, "media_ok": 0}
        assert chatrecord.backfill() == {"messages": 1, "updated": 1, "media": 1, "media_ok": 1}
        with db.SessionLocal() as s:
            msg = s.scalar(select(Message).where(Message.external_id == "old1"))
            assert msg.msg_type == MessageType.TEXT and "总表数大概19万" in msg.content
            assert sum(1 for i in msg.record["items"] if i.get("attachment")) == 3
        # 再跑一次：都弄好了，不重复下载
        assert chatrecord.backfill() == {"messages": 1, "updated": 0, "media": 1, "media_ok": 1}
    finally:
        set_syncer(None)
