"""泡泡渠道及反馈的本地测试，不访问真实接口。"""
import pytest

from app import db, popo_feedback
from app.config import settings
from app.models import PopoFeedback


@pytest.mark.parametrize(("data", "expected"), [
    ({"msgType": 1, "notify": "文字"}, "文字"),
    ({"msgType": 171, "fileInfo": {"name": "说明.pdf"}}, "[文件] 说明.pdf"),
    ({"msgType": 142, "videoInfo": {"fileName": "演示.mp4"}}, "[视频] 演示.mp4"),
    ({"msgType": 161, "mergeTitle": "记录", "notify": "甲:好<br />乙:收到"}, "[聊天记录] 记录\n甲:好\n乙:收到"),
    ({"msgType": 182, "notify": "云文档"}, "云文档"),
    ({"msgType": 211, "notify": "回复"}, "回复"),
    ({"msgType": 213, "notify": "多条回复"}, "多条回复"),
    ({"msgType": "invalid"}, "[其他消息]"),
])
def test_popo_content_types(data, expected):
    from app.channels.popo.events import content_of
    assert content_of(data)[1] == expected


def test_message_parsing_and_private_id(client):
    from datetime import datetime, timezone
    from app.channels.popo.events import to_message_in
    from app.channels.popo.ids import is_p2p, p2p_email

    event = {"meta": {"auth": "secret"}, "eventType": "IM_CHAT_TO_ROBOT_AT_MSG",
             "eventData": {"uuid": "123-1", "sessionId": "123", "sessionType": 3,
                           "from": "USER@EXAMPLE.COM", "addtime": "2026-12-09 12:30:00",
                           "notify": "@技术支持小易 测试<br />[img]https://example.com/a[/img]", "msgType": 1}}
    msg = to_message_in(event)
    assert msg.content == "测试\n[图片]" and msg.sender_id == "user@example.com"
    assert msg.sent_at == datetime(2026, 12, 9, 4, 30, tzinfo=timezone.utc)
    assert "meta" not in msg.raw and "https://example.com/a" in str(msg.raw)
    event["eventData"].update(sessionType=1, sessionId="USER@EXAMPLE.COM", notify="hello")
    msg = to_message_in(event)
    assert is_p2p(msg.group_id) and p2p_email(msg.group_id) == "user@example.com"


def test_feedback_drops_meta_and_scrub_preserves_other_fields(client, monkeypatch, capsys):
    monkeypatch.setattr(settings, "popo_feedback_groups", "123")
    monkeypatch.setattr(settings, "popo_feedback_ack", "")
    event = {"eventType": popo_feedback.GROUP_AT, "meta": {"auth": {"fabricAgentToken": "secret"}},
             "eventData": {"uuid": "one", "sessionId": "123", "from": "a@example.com", "notify": "hello"}}
    popo_feedback.record(event)
    with db.SessionLocal() as session:
        fb = session.query(PopoFeedback).one()
        assert fb.raw == {"eventType": event["eventType"], "eventData": event["eventData"]}
        assert "meta" in event  # 不影响原始事件及中转
        fb.raw = event
        session.commit()
    assert popo_feedback.main(["scrub"]) == 0
    assert "1 条" in capsys.readouterr().out
    with db.SessionLocal() as session:
        assert session.query(PopoFeedback).one().raw == {"eventType": event["eventType"], "eventData": event["eventData"]}
    assert popo_feedback.main(["scrub"]) == 0
    assert "0 条" in capsys.readouterr().out


def event(uuid='m1', **changes):
    data = {'uuid': uuid, 'sessionId': '123', 'sessionType': 3, 'from': 'person@example.com',
            'addtime': '2020-01-01 12:00:00', 'msgType': 1, 'notify': '@技术支持小易 你好'}
    data.update(changes)
    return {'eventType': 'IM_CHAT_TO_ROBOT_AT_MSG', 'meta': {'auth': {'fabricAgentToken': 'secret'}}, 'eventData': data}


def test_merge_and_quote_names(client, monkeypatch):
    from app.channels.popo import events, sync
    from app.models import Channel, Message, SenderAlias, Staff
    from sqlalchemy import select
    merge = {'msgType': 161, 'mergeTitle': '记录', 'mergeList': [{'fromUserName': '甲', 'notify': '好'}, {'fromUserName': '乙', 'notify': '收到'}]}
    assert events.content_of(merge)[1] == '[聊天记录] 记录\n甲: 好\n乙: 收到'
    monkeypatch.setattr(sync.media, 'submit', lambda *args: None)
    quoted = {'uuid': 'old', 'from': 'named@example.com', 'fromUserName': '张三', 'notify': '原话'}
    with db.SessionLocal() as s:
        assert sync.receive(s, event(msgType=211, notify='@技术支持小易 回复', quoteInfo=quoted))
        msg = s.scalar(select(Message).where(Message.external_id == 'm1'))
        assert msg.content.startswith('「张三：原话」') and msg.content.endswith('回复')
        assert 'meta' not in msg.raw
        follow = events.to_message_in(event(uuid='m2', **{'from': 'named@example.com'}), s)
        assert follow.sender_name == '张三'
        s.add(SenderAlias(channel=Channel.POPO, sender_id='named@example.com', name='别名'))
        s.commit()
        assert events.to_message_in(event(uuid='m3', **{'from': 'named@example.com'}), s).sender_name == '别名'
        s.add(Staff(name='成员', email='NAMED@example.com', username='staff123', password_hash='x'))
        s.commit()
        assert events.to_message_in(event(uuid='m4', **{'from': 'named@example.com'}), s).sender_name == '成员'


def test_receive_multimedia_edit_recall_and_ack(client, monkeypatch):
    from sqlalchemy import select
    from app.channels.popo import sync
    from app.models import Channel, Message, PopoGroup
    fetched, acknowledgements, recalled = [], [], []
    monkeypatch.setattr(sync.media, 'submit', lambda mid: fetched.append(mid))
    monkeypatch.setattr(settings, 'popo_ack_sticker', 'GET')
    monkeypatch.setattr(popo_feedback, '_later', lambda fn, *args: fn(*args))
    monkeypatch.setattr(sync.client, 'sticker', lambda *a: acknowledgements.append(a))
    from app.ai import worker
    monkeypatch.setattr(worker, 'after_recall', lambda session, msg: recalled.append(msg.external_id))
    img = event(notify='@技术支持小易 截图 [img]https://a[/img][img]https://b[/img]')
    with db.SessionLocal() as s:
        assert sync.receive(s, img)
        assert not sync.receive(s, img)
        rows = s.scalars(select(Message).where(Message.channel == Channel.POPO).order_by(Message.external_id)).all()
        assert [m.external_id for m in rows] == ['m1', 'm1#img1']
        assert len(fetched) == 2 and acknowledgements == [('m1', '123', 'GET', 1)]
        assert s.get(PopoGroup, '123').last_event_at
        changed = event(notify='@技术支持小易 已改 [img]https://a[/img]')
        sync.edit_event(s, changed)
        assert rows[0].content == '已改 [图片]' and rows[0].raw['edited_from'] == '截图 [图片][图片]'
        assert rows[1].recalled_at is not None
        sync.recall_event(s, 'm1')
        assert all(m.recalled_at for m in rows) and set(recalled) == {'m1', 'm1#img1'}
        s.get(PopoGroup, '123').receiving = False
        s.commit()
        assert not sync.receive(s, event(uuid='blocked'))
        assert not s.scalar(select(Message).where(Message.external_id == 'blocked'))


def test_client_retry_upload_and_download(monkeypatch):
    import hashlib
    import httpx
    from app import popo
    from app.channels.popo import client as api
    calls = []
    monkeypatch.setattr(api, '_access_token', lambda fresh=False: calls.append(('token', fresh)) or ('fresh' if fresh else 'old'))
    def locked(*args):
        calls.append(('post', args[0]))
        raise popo.PopoError('locked', code=65337)
    monkeypatch.setattr(popo, '_post', locked)
    with pytest.raises(api.PopoLocked):
        api.send('123', 'text', {'content': 'x'})
    assert calls == [('token', False), ('post', '/im/send-msg')]
    calls.clear()
    def expired(endpoint, payload, token):
        calls.append((endpoint, token, payload))
        if token == 'old':
            raise popo.PopoError('expired', code=42001)
        return {'msgInfo': {'123': 'id'}}
    monkeypatch.setattr(popo, '_post', expired)
    assert api.send('123', 'text', {'content': 'x'}, ['q']) == 'id'
    assert [x for x in calls if x[0] == 'token'] == [('token', False), ('token', True)]
    assert calls[-1][2]['replyMsgIds'] == ['q']
    calls.clear()
    def prereg(endpoint, payload, token):
        calls.append((endpoint, payload, token))
        return {'uploadUrl': 'https://upload.invalid', 'fileKey': 'key'}
    monkeypatch.setattr(popo, '_post', prereg)
    def upload(url, **kwargs):
        calls.append(('upload', kwargs))
        return httpx.Response(200, json={'errcode': 0})
    monkeypatch.setattr(httpx, 'post', upload)
    assert api.upload(b'abc', 'test.png') == 'key'
    assert calls[1][1]['fileMd5'] == hashlib.md5(b'abc').hexdigest()
    assert calls[-1][1]['files']['file'][1] == b'abc'
    monkeypatch.setattr(httpx, 'get', lambda *a, **kw: httpx.Response(200, json={'errcode': 0, 'data': {'downloadUrl': 'https://temporary.invalid?secret=1'}}))
    assert api.file_download_url('id').startswith('https://temporary')
    monkeypatch.setattr(popo, '_post', lambda *a: (_ for _ in ()).throw(popo.PopoUnreachable('network')))
    calls.clear()
    with pytest.raises(popo.PopoUnreachable):
        api.send('123', 'text', {})
    assert calls == [('token', False)]


def test_staff_cache_and_invalidation(client, monkeypatch):
    from types import SimpleNamespace
    from app import colleagues
    from app.channels.popo import PopoAdapter
    from app.models import Staff
    monkeypatch.setattr(colleagues, '_staff_email_cache', (float('-inf'), frozenset()))
    adapter = PopoAdapter()
    message = SimpleNamespace(sender_id='new@example.com', raw={})
    assert adapter.sender_kind(message) == 'corp'
    with db.SessionLocal() as s:
        s.add(Staff(name='同事甲', username='a', password_hash='x', email='NEW@example.com'))
        s.commit()
    assert adapter.sender_kind(message) == 'corp'
    colleagues.refresh()
    assert adapter.sender_kind(message) == 'internal'
    assert not adapter.is_customer(SimpleNamespace(sender_id='popo-bot', raw={}))
    assert not adapter.is_customer(SimpleNamespace(sender_id='x@example.com', raw={'source': 'workbench'}))


def test_dispatch_routes_and_legacy_forward(client, monkeypatch, tmp_path):
    import hashlib
    import json
    import time
    from fastapi.testclient import TestClient
    from fastapi.responses import Response
    from app.api import popo_relay
    from app.channels.popo import dispatch
    from app.main import app
    token, aes = 'test-token', '12345678901234567890123456789012'
    (tmp_path / 'token').write_text(token)
    (tmp_path / 'aes').write_text(aes)
    monkeypatch.setattr(settings, 'popo_event_token_file', str(tmp_path / 'token'))
    monkeypatch.setattr(settings, 'popo_event_aes_file', str(tmp_path / 'aes'))
    monkeypatch.setattr(settings, 'popo_feedback_groups', '123')
    monkeypatch.setattr(settings, 'popo_feedback_ack', '')
    monkeypatch.setattr(settings, 'ops_popo_relay_url', 'http://fixture')
    monkeypatch.setattr(settings, 'popo_receive_groups', '456')
    monkeypatch.setattr(settings, 'popo_p2p_enabled', True)
    monkeypatch.setattr(settings, 'popo_p2p_skip', 'skip@example.com')
    queued, forwarded = [], []
    monkeypatch.setattr(dispatch._executor, 'submit', lambda fn, ev: queued.append(ev))
    monkeypatch.setattr(popo_relay, 'forward', lambda *a: forwarded.append(a) or Response('relay', status_code=201))
    def send(anonymous, ev, path='/popo/autoloop-callback'):
        ts = str(int(time.time()))
        sig = hashlib.sha256(''.join(sorted([token, ts, 'n'])).encode()).hexdigest()
        body = json.dumps({'encrypt': popo_feedback.encrypt(json.dumps(ev), aes)})
        return anonymous.post(f'{path}?signature={sig}&timestamp={ts}&nonce=n', content=body)
    cases = [event(uuid='feedback'), event(uuid='group', sessionId='456'),
             {'eventType': 'IM_P2P_TO_ROBOT_MSG', 'eventData': {'uuid': 'p2p', 'sessionType': 1, 'sessionId': 'yes@example.com'}},
             {'eventType': 'IM_P2P_TO_ROBOT_MSG', 'eventData': {'uuid': 'skip', 'sessionType': 1, 'sessionId': 'skip@example.com'}}]
    with TestClient(app) as anon:
        monkeypatch.setattr(settings, 'popo_channel_enabled', True)
        for case in cases:
            response = send(anon, case)
            assert (response.status_code, response.text) == (201, 'relay')
        assert len(forwarded) == 4 and [e['eventData']['uuid'] for e in queued] == ['group', 'p2p']
        assert all('meta' not in e for e in queued)
        with db.SessionLocal() as s:
            assert s.query(PopoFeedback).count() == 1
        queued.clear()
        monkeypatch.setattr(settings, 'popo_channel_enabled', False)
        for case in cases + [{**event(uuid='recall'), 'eventType': 'IM_CHAT_USER_RECALL_AT_MSG'},
                             {**event(uuid='edit'), 'eventType': 'IM_MSG_EDIT'}, {'eventType': 'unknown', 'eventData': {}}]:
            response = send(anon, case)
            assert (response.status_code, response.text) == (201, 'relay')
        assert not queued
        assert anon.post('/popo/channel-callback').status_code == 404
        monkeypatch.setattr(settings, 'popo_channel_event_token_file', str(tmp_path / 'token'))
        monkeypatch.setattr(settings, 'popo_channel_event_aes_file', str(tmp_path / 'aes'))
        monkeypatch.setattr(settings, 'popo_channel_enabled', True)
        before = len(forwarded)
        response = send(anon, cases[1], '/popo/channel-callback')
        assert response.status_code == 200 and popo_feedback.decrypt(response.json()['success'], aes) == 'success'
        assert len(queued) == 1 and len(forwarded) == before
        monkeypatch.setattr(dispatch, 'route', lambda *a, **kw: (_ for _ in ()).throw(RuntimeError('broken')))
        assert send(anon, cases[1], '/popo/channel-callback').status_code == 200


def test_popo_group_ddl_all_dialects(client):
    from sqlalchemy import inspect
    from sqlalchemy.dialects import mysql, postgresql, sqlite
    from sqlalchemy.schema import CreateTable
    from app.models import PopoGroup
    assert inspect(db.engine).has_table('popo_groups')
    for dialect in (mysql.dialect(), postgresql.dialect(), sqlite.dialect()):
        ddl = str(CreateTable(PopoGroup.__table__).compile(dialect=dialect))
        assert 'popo_groups' in ddl and 'last_event_at' in ddl and 'receiving' in ddl


def test_media_fetch_rejects_redirect_and_unsafe_content_and_redacts_url(client, monkeypatch, tmp_path, caplog):
    from sqlalchemy import select
    from app.channels.popo import media, sync
    from app.models import Message
    monkeypatch.setattr(settings, 'attachment_dir', str(tmp_path))
    monkeypatch.setattr(settings, 'media_extract_enabled', False)
    monkeypatch.setattr(sync.media, 'submit', lambda mid: None)
    with db.SessionLocal() as s:
        assert sync.receive(s, event(uuid='picture', notify='@技术支持小易 [img]https://image.invalid/a[/img]'))
        assert sync.receive(s, event(uuid='file', msgType=171, notify='a.txt', fileInfo={'name': 'a.txt', 'fileId': 'id'}))
        picture = s.scalar(select(Message).where(Message.external_id == 'picture')).id
        file = s.scalar(select(Message).where(Message.external_id == 'file')).id
    class Response:
        headers = {'Content-Type': 'image/png'}
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def read(self, limit): return b'\x89PNG\r\n\x1a\nabc'
    class Opener:
        def open(self, request, timeout): return Response()
    monkeypatch.setattr(media.urllib.request, 'build_opener', lambda handler: Opener())
    assert media.fetch(picture)
    with db.SessionLocal() as s:
        assert s.get(Message, picture).attachment_id
    monkeypatch.setattr(media.client, 'file_download_url', lambda key: 'https://temporary.invalid/?token=SECRET')
    class Fail:
        def open(self, request, timeout): raise RuntimeError(request.full_url)
    monkeypatch.setattr(media.urllib.request, 'build_opener', lambda handler: Fail())
    assert not media.fetch(file)
    with db.SessionLocal() as s:
        assert 'SECRET' not in str(s.get(Message, file).media_error)
        assert 'SECRET' not in str(s.get(Message, file).raw)
    assert 'SECRET' not in caplog.text
    assert media._NoRedirect().redirect_request(None, None, 302, '', {}, 'https://elsewhere') is None


def test_disabled_callback_matches_original_baseline(client, monkeypatch, tmp_path):
    """对照 A 总任务单指定的 fb4b300 原始 receive，覆盖回执及转发。"""
    import hashlib
    import json
    import subprocess
    import time
    from fastapi.testclient import TestClient
    from fastapi.responses import Response
    from app.api import popo_relay
    from app.main import app
    source = subprocess.check_output(['git', 'show', 'fb4b300:backend/app/popo_feedback.py'], text=True)
    start = source.index('def receive(query:')
    end = source.index('\n\ndef _group_of', start)
    namespace = dict(vars(popo_feedback))
    exec(source[start:end], namespace)
    legacy = namespace['receive']
    (tmp_path / 'token').write_text('token')
    (tmp_path / 'aes').write_text('12345678901234567890123456789012')
    monkeypatch.setattr(settings, 'popo_event_token_file', str(tmp_path / 'token'))
    monkeypatch.setattr(settings, 'popo_event_aes_file', str(tmp_path / 'aes'))
    monkeypatch.setattr(settings, 'popo_channel_enabled', False)
    monkeypatch.setattr(settings, 'ops_popo_relay_url', 'http://fixture')
    forwarded = []
    monkeypatch.setattr(popo_relay, 'forward', lambda *a: forwarded.append(a[1:]) or Response('offline', status_code=502))
    recorded = []
    def record(ev): recorded.append(ev)
    namespace['record'] = record
    monkeypatch.setattr(popo_feedback, 'record', record)
    current = popo_feedback.receive
    ts = str(int(time.time()))
    signature = hashlib.sha256(''.join(sorted(['token', ts, 'nonce'])).encode()).hexdigest()
    path = f'/popo/autoloop-callback?signature={signature}&timestamp={ts}&nonce=nonce'
    cases = [event(), {'eventType': 'IM_P2P_TO_ROBOT_MSG', 'eventData': {}},
             {'eventType': 'IM_MSG_EDIT', 'eventData': {}}, {'eventType': 'IM_CHAT_USER_RECALL_AT_MSG', 'eventData': {}},
             {'eventType': 'valid_url'}, {'eventType': 'unknown'}, None, []]
    with TestClient(app) as anon:
        for case in cases:
            body = json.dumps({'encrypt': popo_feedback.encrypt(json.dumps(case), '12345678901234567890123456789012')})
            outputs = []
            for implementation in (legacy, current):
                monkeypatch.setattr(popo_feedback, 'receive', implementation)
                before = len(recorded)
                r = anon.post(path, content=body)
                outputs.append((r.status_code, r.content, recorded[before:], forwarded[-1]))
            assert outputs[0] == outputs[1]


def test_existing_and_multiple_quotes(client, monkeypatch):
    from sqlalchemy import select
    from app.channels.popo import sync
    from app.models import Message
    from app.ai import worker
    monkeypatch.setattr(worker, 'enqueue', lambda *a, **k: None)
    monkeypatch.setattr(sync.media, 'submit', lambda *a: None)
    with db.SessionLocal() as s:
        assert sync.receive(s, event(uuid='old', notify='@技术支持小易 第一条'))
        quote_list = [{'uuid': 'old', 'from': 'person@example.com'},
                      {'uuid': 'outside', 'from': 'other@example.com', 'fromUserName': '其他', 'notify': '第二条'}]
        assert sync.receive(s, event(uuid='answer', msgType=213, notify='@技术支持小易 回复', quoteInfos=quote_list))
        msg = s.scalar(select(Message).where(Message.external_id == 'answer'))
        assert '「person：第一条」' in msg.content and '「其他：第二条」' in msg.content


def test_token_expired_minus_one_and_sticker_failure(client, monkeypatch):
    from app import popo
    from app.channels.popo import client as api, sync
    from app.ai import worker
    calls = []
    monkeypatch.setattr(api, '_access_token', lambda fresh=False: calls.append(fresh) or ('new' if fresh else 'old'))
    def send(endpoint, body, token):
        if token == 'old': raise popo.PopoError('expired', code=-1)
        return {'msgInfo': {'123': 'ok'}}
    monkeypatch.setattr(popo, '_post', send)
    assert api.send('123', 'text', {}) == 'ok' and calls == [False, True]
    monkeypatch.setattr(worker, 'enqueue', lambda *a, **k: None)
    monkeypatch.setattr(settings, 'popo_ack_sticker', 'GET')
    monkeypatch.setattr(popo_feedback, '_later', lambda fn, *a: fn(*a))
    monkeypatch.setattr(sync.client, 'sticker', lambda *a: (_ for _ in ()).throw(RuntimeError('failure')))
    with db.SessionLocal() as s:
        assert sync.receive(s, event(uuid='ack-failure'))


def test_image_media_rejects_wrong_type_and_oversize(client, monkeypatch, tmp_path):
    from sqlalchemy import select
    from app.channels.popo import media, sync
    from app.models import Message
    from app.ai import worker
    monkeypatch.setattr(worker, 'enqueue', lambda *a, **k: None)
    monkeypatch.setattr(sync.media, 'submit', lambda *a: None)
    monkeypatch.setattr(settings, 'attachment_dir', str(tmp_path))
    with db.SessionLocal() as s:
        sync.receive(s, event(uuid='badtype', notify='@技术支持小易 [img]https://img.invalid/a[/img]'))
        sync.receive(s, event(uuid='large', notify='@技术支持小易 [img]https://img.invalid/b[/img]'))
        a = s.scalar(select(Message).where(Message.external_id == 'badtype')).id
        b = s.scalar(select(Message).where(Message.external_id == 'large')).id
    class Response:
        def __init__(self, mime): self.headers = {'Content-Type': mime}
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def read(self, n): return b'x' * n
    class Opener:
        def __init__(self, mime): self.mime = mime
        def open(self, *a, **kw): return Response(self.mime)
    monkeypatch.setattr(media.attachments, 'max_bytes', lambda: 10)
    monkeypatch.setattr(media.urllib.request, 'build_opener', lambda *a: Opener('text/html'))
    assert not media.fetch(a)
    monkeypatch.setattr(media.urllib.request, 'build_opener', lambda *a: Opener('image/png'))
    assert not media.fetch(b)
    with db.SessionLocal() as s:
        assert s.get(Message, a).attachment_id is None and s.get(Message, b).attachment_id is None


def test_edit_does_not_enqueue_new_suggestion(client, monkeypatch):
    from app.channels.popo import sync
    from app.ai import worker
    enqueued = []
    monkeypatch.setattr(worker, 'enqueue', lambda *a, **kw: enqueued.append(a))
    with db.SessionLocal() as s:
        assert sync.receive(s, event(uuid='edit-once'))
        before = len(enqueued)
        sync.edit_event(s, event(uuid='edit-once', notify='@技术支持小易 修改后'))
        assert len(enqueued) == before


def test_channel_credentials_fallback_and_identity(client, monkeypatch, tmp_path):
    import json
    from app import popo
    from app.channels.popo import client as api
    credentials = tmp_path / 'robot.json'
    credentials.write_text(json.dumps({'appKey': 'key', 'appSecret': 'secret'}))
    monkeypatch.setattr(settings, 'popo_robot_file', str(credentials))
    monkeypatch.setattr(settings, 'popo_channel_robot_file', '')
    monkeypatch.setattr(settings, 'popo_channel_app_id', 'dedicated')
    monkeypatch.setattr(api, '_token', None)
    monkeypatch.setattr(popo, '_post', lambda *args: {'accessToken': 'mock'})
    monkeypatch.setattr(popo, '_claims', lambda token: {'appId': 'dedicated'})
    assert api._access_token() == 'mock'
    monkeypatch.setattr(popo, '_claims', lambda token: {'appId': 'different'})
    with pytest.raises(popo.PopoError, match='身份不匹配'):
        api._access_token(fresh=True)


def test_strip_bot_only_removes_bot_mention(monkeypatch):
    from app.channels.popo import events
    monkeypatch.setattr(settings, 'popo_bot_name', '技术支持小易')
    assert events.strip_bot('@张三 帮忙看下 @技术支持小易') == '@张三 帮忙看下'
    assert events.strip_bot('@技术支持小易 你好') == '你好'
    monkeypatch.setattr(settings, 'popo_bot_name', '')
    assert events.strip_bot('@小易 你好') == '你好'


def test_feedback_ignores_p2p_recall_and_edit(monkeypatch):
    from app import popo_feedback
    monkeypatch.setattr(settings, 'popo_feedback_groups', '6764551')
    for kind, data in (('IM_P2P_USER_RECALL_MSG', {'sessionId': 'a@corp.netease.com', 'uuid': 'x1', 'sessionType': 1}),
                       ('IM_MSG_EDIT', {'sessionId': 'a@corp.netease.com', 'uuid': 'x2', 'sessionType': 1, 'notify': '改'})):
        assert popo_feedback.record({'eventType': kind, 'eventData': data}) is None


def test_all_group_messages(client, monkeypatch):
    """开通收全部消息的群：没 @ 的文字、截图、文件都进来，@ 的两种事件只存一次，别的机器人说话不算我方已回复。"""
    from sqlalchemy import select
    from app import answered
    from app.ai import worker
    from app.channels.popo import dispatch, sync
    from app.models import Channel, Message, MessageType, PopoGroup
    fetched, acks, ours = [], [], []
    monkeypatch.setattr(worker, 'enqueue', lambda *a, **k: None)
    monkeypatch.setattr(answered, 'after_our_message', lambda session, msg: ours.append(msg.external_id))
    monkeypatch.setattr(sync.media, 'submit', lambda mid: fetched.append(mid))
    monkeypatch.setattr(sync.directory, 'check', lambda *a: None)
    monkeypatch.setattr(settings, 'popo_ack_sticker', 'GET')
    monkeypatch.setattr(popo_feedback, '_later', lambda fn, *args: fn(*args))
    monkeypatch.setattr(sync.client, 'sticker', lambda *a: acks.append(a[0]))
    monkeypatch.setattr(settings, 'popo_channel_enabled', True)
    monkeypatch.setattr(settings, 'popo_receive_groups', '123')
    monkeypatch.setattr(dispatch._executor, 'submit', lambda fn, *a: fn(*a))
    def all_msg(uuid, **changes):
        return {**event(uuid=uuid, **changes), 'eventType': 'IM_CHAT_ALL_MSG'}
    with db.SessionLocal() as s:
        assert dispatch.route(event(uuid='first'))
        assert s.get(PopoGroup, '123').all_messages is False
    for item in (all_msg('text', notify='报表打不开'), all_msg('shot', notify='[img]https://a[/img]'),
                 all_msg('file', msgType=171, notify='', fileInfo={'fileId': 'f1', 'name': '日志.txt'}),
                 all_msg('at'), event(uuid='at'),
                 all_msg('robot', **{'from': 'abc@app.robot.popo.com', 'notify': '任务告警'})):
        assert dispatch.route(item)
    assert not dispatch.route(all_msg('other', sessionId='456'))
    with db.SessionLocal() as s:
        assert s.get(PopoGroup, '123').all_messages is True
        rows = {m.external_id: m for m in s.scalars(select(Message).where(Message.channel == Channel.POPO))}
        assert set(rows) == {'first', 'text', 'shot', 'file', 'at', 'robot'}
        assert rows['shot'].msg_type == MessageType.IMAGE and rows['file'].content == '[文件] 日志.txt'
        assert set(fetched) == {rows['shot'].id, rows['file'].id}
    assert acks == ['first', 'at'] and ours == []


def test_group_name_and_sender_names(client, monkeypatch):
    """缺群名、缺姓名时自动查；一个接口没开通不影响另一个；管理员填过的不改；同一个群十分钟内不重复查。"""
    from app import popo
    from app.ai import worker
    from app.channels.popo import directory, sync
    from app.models import Channel, GroupName, Message
    from sqlalchemy import select
    monkeypatch.setattr(worker, 'enqueue', lambda *a, **k: None)
    monkeypatch.setattr(directory, '_asked', {})
    monkeypatch.setattr(directory._executor, 'submit', lambda fn, *a: fn(*a))
    asked = []
    def denied(gid):
        asked.append(gid)
        raise popo.PopoError('没有权限', code=1)
    pages = {1: [{'uid': 'PERSON@example.com', 'name': '张三'}], 2: [{'uid': 'b@example.com', 'name': '李四'}]}
    monkeypatch.setattr(directory.client, 'group_name', denied)
    monkeypatch.setattr(directory.client, '_get', lambda path, what, params=None: {'records': pages.get(params['page'], []), 'total': 2})
    with db.SessionLocal() as s:
        sync.receive(s, event(uuid='a'))
        sync.receive(s, event(uuid='b'))
        assert asked == ['123']
        s.expire_all()
        msg = s.scalar(select(Message).where(Message.external_id == 'a'))
        assert (msg.sender_name, msg.group_name) == ('张三', '泡泡群 123')
        assert s.scalar(select(Message.sender_name).where(Message.external_id == 'b')) == '张三'
    monkeypatch.setattr(directory.client, 'group_name', lambda gid: '有数支持群')
    directory.refresh('123')
    with db.SessionLocal() as s:
        assert s.get(GroupName, (Channel.POPO, '123')).name == '有数支持群'
        assert s.scalar(select(Message.group_name).where(Message.external_id == 'a')) == '有数支持群'
        s.get(GroupName, (Channel.POPO, '123')).name = '管理员填的'
        s.commit()
    directory.refresh('123')
    with db.SessionLocal() as s:
        assert s.get(GroupName, (Channel.POPO, '123')).name == '管理员填的'
