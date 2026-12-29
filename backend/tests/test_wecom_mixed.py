import json
from datetime import datetime, timezone

from sqlalchemy import select

from app import db
from app.ai import suggest
from app.channels.wecom import chatrecord, media
from app.channels.wecom.archive import ArchiveSyncer, set_syncer
from app.models import Message, Channel, MessageType
from tests.test_wecom import CUST, KEY, FakeDirectory, _item, rec
from tests.test_workspace import PNG, MediaArchive, ws  # noqa: F401


def mixed():
    def part(kind, **body):
        return dict(type=kind, content=json.dumps(body))
    return rec("mix", CUST, msgtype="mixed", mixed={"item": [
        part("text", content="前文"), part("image", sdkfileid="private-one"),
        part("text", content="后文"), part("image", sdkfileid="private-two")]})


def page(ws):
    res = ws.get("/api/conversation", params={"channel": "wecom", "group_id": "wrROOM1"})
    assert res.status_code == 200
    assert "private-" not in res.text and "sdkfileid" not in res.text
    return res.json()["items"][0]["message"]


def test_mixed_order_failure_and_retry(ws, monkeypatch):
    archive = MediaArchive([_item(1, mixed())], {"private-one": PNG})
    syncer = ArchiveSyncer(lambda: archive, {"1": KEY}, FakeDirectory())
    monkeypatch.setattr(media, "_extract_later", lambda *_: (_ for _ in ()).throw(AssertionError()))
    set_syncer(syncer)
    try:
        assert syncer.sync_once() == 1
        msg = page(ws)
        assert msg["content"] == "前文[图片]后文[图片]"
        assert msg["record"]["mixed"] and msg["record"]["retryable"]
        items = msg["record"]["items"]
        assert [i["kind"] for i in items] == ["text","image","text","image"]
        assert items[1]["attachment"]["mime"] == "image/png" and items[3]["error"]
        archive.blobs = {"private-two": PNG}
        res = ws.post("/api/messages/" + msg["id"] + "/fetch-media")
        assert res.status_code == 200 and "private-" not in res.text
        fresh = page(ws)
        assert not fresh["media_error"] and not fresh["record"]["retryable"]
        assert fresh["record"]["items"][1]["attachment"] == items[1]["attachment"]
        assert fresh["record"]["items"][3]["attachment"]["mime"] == "image/png"
        with db.SessionLocal() as s:
            row = s.scalar(select(Message).where(Message.external_id == 'mix'))
            assert not suggest._media_of(row)
    finally:
        set_syncer(None)


def test_existing_on_demand_and_recall(ws):
    archive = MediaArchive([], {"private-one": PNG, "private-two": PNG})
    set_syncer(ArchiveSyncer(lambda: archive, {"1": KEY}, FakeDirectory()))
    try:
        with db.SessionLocal() as s:
            s.add(Message(channel=Channel.WECOM, external_id="old", group_id="wrROOM1", sender_id=CUST,
                          msg_type=MessageType.TEXT, content="前文[图片]后文[图片]", raw=mixed(),
                          sent_at=datetime.now(timezone.utc), is_external_group=True))
            s.commit()
        old = page(ws)
        assert old["record"]["on_demand"]
        with db.SessionLocal() as s:
            assert s.scalar(select(Message).where(Message.external_id == 'old')).record is None
        path = "/api/messages/" + old["id"] + "/fetch-media"
        assert ws.post(path).json()["record"]["items"][1]["attachment"]
        with db.SessionLocal() as s:
            s.scalar(select(Message).where(Message.external_id == 'old')).recalled_at = datetime.now(timezone.utc)
            s.commit()
        assert ws.post(path).status_code == 422
    finally:
        set_syncer(None)


def test_malformed_and_missing_reference():
    raw = mixed()
    raw['mixed']['item'][1]['content'] = '{}'
    assert chatrecord.public(chatrecord.parse(raw))['items'][1]['error']
    raw['mixed']['item'][1]['content'] = '{broken'
    assert chatrecord.parse(raw) is None


def test_mixed_size_limit_and_non_image(ws):
    raw = mixed()
    raw["mixed"]["item"][1]["content"] = json.dumps(dict(sdkfileid="private-big", filesize=10**10))
    archive = MediaArchive([_item(1, raw)], {"private-two": b"not an image"})
    requests = []
    def fake(fid, limit):
        requests.append(fid)
        return archive.blobs[fid]
    archive.get_media = fake
    syncer = ArchiveSyncer(lambda: archive, {"1": KEY}, FakeDirectory())
    set_syncer(syncer)
    try:
        syncer.sync_once()
        msg = page(ws)
        assert requests == ["private-two"]
        assert "超过" in msg["record"]["items"][1]["error"]
        assert "attachment" not in msg["record"]["items"][3]
        assert msg["record"]["items"][2]["text"] == "后文"
    finally:
        set_syncer(None)


def test_recall_during_first_image_stops_next_and_hides_response(ws):
    archive = MediaArchive([], {})
    calls = []
    def fetch(fid, limit):
        calls.append(fid)
        with db.SessionLocal() as other:
            other.get(Message, mid).recalled_at = datetime.now(timezone.utc)
            other.commit()
        return PNG
    archive.get_media = fetch
    set_syncer(ArchiveSyncer(lambda: archive, {"1": KEY}, FakeDirectory()))
    try:
        with db.SessionLocal() as session:
            msg = Message(channel=Channel.WECOM, external_id="old", group_id="wrROOM1", sender_id=CUST,
                          msg_type=MessageType.TEXT, content="示例", raw=mixed(),
                          sent_at=datetime.now(timezone.utc), is_external_group=True)
            session.add(msg)
            session.commit()
            mid = msg.id
        res = ws.post(f"/api/messages/{mid}/fetch-media")
        assert res.status_code == 409 and "record" not in res.json()
        assert calls == ["private-one"] and page(ws)["record"] is None
    finally:
        set_syncer(None)


def test_actual_size_limit_without_metadata_is_terminal(ws):
    from app.channels.wecom.sdk import ArchiveError
    archive = MediaArchive([_item(1, mixed())], {})
    calls = []
    def fetch(fid, limit):
        calls.append(fid)
        if fid == "private-one":
            raise ArchiveError("文件太大，未下载")
        return PNG
    archive.get_media = fetch
    syncer = ArchiveSyncer(lambda: archive, {"1": KEY}, FakeDirectory())
    set_syncer(syncer)
    try:
        syncer.sync_once()
        msg = page(ws)
        assert not msg["record"]["retryable"]
        assert "超过" in msg["record"]["items"][1]["error"]
        assert msg["record"]["items"][3]["attachment"]
        ws.post(f"/api/messages/{msg['id']}/fetch-media")
        assert calls == ["private-one", "private-two"]
    finally:
        set_syncer(None)
