"""只用内存样例、临时附件目录与模拟 SDK。"""
from datetime import datetime, timezone
import threading
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app import attachments, db, routing
from app.channels.wecom import archive, media
from app.channels.wecom.sdk import FinanceSdk, MediaTooLarge
from app.models import Channel, Message, MessageType
from tests.test_wecom import CUST
from tests.test_workspace import ws  # noqa: F401


MB = 1024 * 1024
OLD = "文件超过 20MB，未下载，请到企业微信里查看"
SIZE = round(23.35 * MB)


def insert(size, kind="file"):
    with db.SessionLocal() as s:
        msg = Message(channel=Channel.WECOM, external_id="fixture", group_id="wrTEST", is_external_group=True,
                      msg_type=MessageType(kind), sender_id=CUST, sent_at=datetime.now(timezone.utc),
                      content="[文件] example.bin", media_error=OLD,
                      raw={"msgtype": kind, kind: {"sdkfileid": "mock", "filesize": size, "filename": "example.bin"}})
        s.add(msg)
        s.commit()
        return msg.id


def page(ws):
    r = ws.get('/api/conversation', params={"channel": "wecom", "group_id": "wrTEST"})
    assert r.status_code == 200
    return r.json()["items"][0]["message"]


@pytest.mark.parametrize('size', [20*MB+1, SIZE, 50*MB, 50*MB+1])
def test_retry_old_without_rewriting_or_redownloading(ws, monkeypatch, size):
    mid = insert(size)
    calls = []
    def fake(fid, limit):
        calls.append((fid, limit))
        return b'x' * size
    monkeypatch.setattr(archive, 'get_syncer', lambda: SimpleNamespace(client=SimpleNamespace(get_media=fake)))
    monkeypatch.setattr(media, '_extract_later', lambda *_: pytest.fail('不自动识别新增的大文件'))
    before = page(ws)
    assert not calls and before['attachment'] is None
    with db.SessionLocal() as s:
        assert s.get(Message, mid).media_error == OLD
    if size > 50*MB:
        assert before['media_error'] == OLD.replace('20MB', '50MB')
        assert not media.fetch(mid) and not calls
        return
    assert "可重新下载" in before["media_error"] and '50 MB' in before['media_error']
    resp = ws.post(f'/api/messages/{mid}/fetch-media')
    assert resp.status_code == 200 and not resp.json()['media_error']
    att = resp.json()['attachment']
    assert att['size'] == size and att['extract_status'] == 'skipped'
    assert page(ws)['attachment']['id'] == att['id']
    assert media.fetch(mid) and calls == [('mock', 50*MB)]
    if size == SIZE:
        r = ws.get('/api/attachments/' + att['id'])
        assert len(r.content) == size and r.headers['content-disposition'].startswith('attachment')


def test_no_permission_no_sdk(ws, monkeypatch):
    mid = insert(SIZE)
    def deny(*_):
        raise HTTPException(403, 'denied')
    monkeypatch.setattr(routing, 'ensure_access', deny)
    monkeypatch.setattr(archive, 'get_syncer', lambda: pytest.fail('越权调用'))
    assert ws.post(f'/api/messages/{mid}/fetch-media').status_code == 403


@pytest.mark.parametrize('kind,cap', [('image', 20), ('video', 100)])
def test_other_limits(ws, monkeypatch, kind, cap):
    mid = insert(cap*MB+1, kind)
    monkeypatch.setattr(archive, 'get_syncer', lambda: pytest.fail('不得调高其他类型上限'))
    assert not media.fetch(mid)
    assert attachments.max_bytes() == 20*MB and attachments.upload_max_bytes() == 100*MB
    assert f'{cap}MB' in page(ws)['media_error']


def test_content_length_and_busy(ws,monkeypatch):
    mid = insert(SIZE)
    def fake(*_):
        return b'partial'
    monkeypatch.setattr(archive,'get_syncer',lambda:SimpleNamespace(client=SimpleNamespace(get_media=fake)))
    with media._large_files, media._large_files:
        assert not media.fetch(mid) and '繁忙' in page(ws)['media_error']
    assert not media.fetch(mid)
    assert not page(ws)['attachment'] and '大小不符' in page(ws)['media_error']


class Parts:
    def __init__(self, length):
        self.left, self.freed, self.read = length, 0, 0
        self.data = b'x' * MB

    def NewMediaData(self):
        return min(MB, self.left)

    def GetMediaData(self, sdk, index, fid, proxy, password, timeout, media):
        assert index == (b'next' if self.freed else b'')
        self.left -= media
        return 0

    def GetDataLen(self, m): return m
    def GetData(self, m):
        self.read += m
        return self.data
    def GetOutIndexBuf(self, m): return b'next'
    def GetIndexLen(self, m): return 4
    def IsMediaDataFinish(self, m): return self.left == 0
    def FreeMediaData(self, m): self.freed += 1


def test_real_sdk_loop_with_mock_chunks():
    sdk = SimpleNamespace(_sdk=None, _lock=threading.Lock(), _timeout=10, _proxy=None, _proxy_password=None)
    sdk._lib = Parts(50*MB)
    assert len(FinanceSdk.get_media(sdk,'mock',50*MB)) == 50*MB
    assert sdk._lib.freed == 50
    sdk._lib = Parts(50*MB+1)
    with pytest.raises(MediaTooLarge):
        FinanceSdk.get_media(sdk,'mock',50*MB)
    assert sdk._lib.freed == 51 and sdk._lib.read == 50*MB


@pytest.mark.parametrize('actual', [SIZE,50*MB,50*MB+1])
def test_unknown_size_actual_limit(ws, monkeypatch, actual):
    mid = insert(None)
    chunks = Parts(actual)
    sdk = SimpleNamespace(_sdk=None, _lib=chunks, _lock=threading.Lock(), _timeout=10, _proxy=None, _proxy_password=None)
    client = SimpleNamespace(get_media=lambda fid, cap: FinanceSdk.get_media(sdk, fid, cap))
    monkeypatch.setattr(archive,'get_syncer',lambda:SimpleNamespace(client=client))
    r = ws.post(f'/api/messages/{mid}/fetch-media').json()
    if actual > 50*MB:
        assert r['attachment'] is None and r['media_error'] == OLD.replace('20MB','50MB')
        assert page(ws)['media_error'] == r['media_error']
    else:
        assert r['attachment']['size'] == actual and not r['media_error']


def test_other_channels_remain_unchanged(ws):
    mid = insert(SIZE)
    from app.schemas import MessageOut
    with db.SessionLocal() as s:
        msg = s.get(Message, mid)
        for c in [Channel.FEISHU,Channel.POPO,Channel.DINGTALK]:
            msg.channel=c
            assert MessageOut.model_validate(msg).model_dump(include={'media_error'})['media_error']==OLD
