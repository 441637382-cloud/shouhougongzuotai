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
    # 泡泡表情只留名字，和企业微信里的写法一样（用户 12-18：不要露代码）
    ({"msgType": 1, "notify": "[img]http://x/a.png[/img]经常这样[emts]_popo_emoticon_sys_00129_ <br />捂脸 <br />[捂脸][/emts]"},
     "[图片]经常这样[捂脸]"),
    ({"msgType": 1, "notify": "好的[emts]_popo_emoticon_sys_00001_ <br />微笑[/emts]"}, "好的[微笑]"),
    ({"msgType": 1, "notify": "[emts]_popo_emoticon_x_[/emts]"}, "[表情]"),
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
                           "notify": "@有数支持 测试<br />[img]https://example.com/a[/img]", "msgType": 1}}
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


ACCOUNT = 'grp.youdata@corp.netease.com'


def event(uuid='m1', **changes):
    data = {'uuid': uuid, 'sessionId': '123', 'sessionType': 3, 'from': 'person@example.com',
            'addtime': '2020-01-01 12:00:00', 'msgType': 1, 'notify': '@有数支持 你好',
            'atType': 1, 'atList': [ACCOUNT]}
    data.update(changes)
    return {'eventType': 'MSG_SEND', 'meta': {'auth': {'fabricAgentToken': 'secret'}}, 'eventData': data}


def test_merge_and_quote_names(client, monkeypatch):
    from app.channels.popo import events, sync
    from app.models import Channel, Message, SenderAlias, Staff
    from sqlalchemy import select
    merge = {'msgType': 161, 'mergeTitle': '记录', 'mergeList': [{'fromUserName': '甲', 'notify': '好'}, {'fromUserName': '乙', 'notify': '收到'}]}
    assert events.content_of(merge)[1] == '[聊天记录] 记录\n甲: 好\n乙: 收到'
    monkeypatch.setattr(sync.media, 'submit', lambda *args: None)
    quoted = {'uuid': 'old', 'from': 'named@example.com', 'fromUserName': '张三', 'notify': '原话'}
    with db.SessionLocal() as s:
        assert sync.receive(s, event(msgType=211, notify='@有数支持 回复', quoteInfo=quoted))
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


def test_learn_names_from_quotes_and_at(client, monkeypatch):
    """泡泡不给按邮箱查名字：从引用和 @ 里认，认出来后这人之前的消息一起改；第一条就引用了自己的，当场显示对。"""
    from sqlalchemy import select
    from app.channels.popo import sync
    from app.channels.popo.ids import p2p_id
    from app.models import Message
    monkeypatch.setattr(sync.media, 'submit', lambda *args: None)

    def shown(s, uuid):
        msg = s.scalar(select(Message).where(Message.external_id == uuid))
        s.refresh(msg)
        return msg.sender_name, msg.group_name

    with db.SessionLocal() as s:
        assert sync.receive(s, event('a1', **{'from': 'cui@example.com', 'notify': '@有数支持 报表打不开'}))
        s.commit()
        assert shown(s, 'a1')[0] == 'cui'
        # 有数支持回他时 @ 了他：atList 只有他的邮箱，正文里是他的名字
        sync.receive(s, event('a2', **{'from': ACCOUNT, 'notify': '@曜珩(崔硕) 收到', 'atList': ['cui@example.com']}))
        s.commit()
        assert shown(s, 'a1')[0] == '曜珩(崔硕)'
        # 第一条就引用了自己之前说的话：引用里有名字，这条当场显示对
        quoted = {'uuid': 'old', 'from': 'new@example.com', 'fromUserName': '新人(王五)', 'notify': '之前的话'}
        sync.receive(s, event('a3', **{'from': 'new@example.com', 'msgType': 211, 'notify': '@有数支持 还是不行', 'quoteInfo': quoted}))
        s.commit()
        assert shown(s, 'a3')[0] == '新人(王五)'
        # 两个都不认得，对不上谁是谁，不记
        sync.receive(s, event('a4', **{'from': 'cui@example.com', 'notify': '@甲 @乙 看下',
                                       'atList': ['x@example.com', 'y@example.com']}))
        sync.receive(s, event('a5', **{'from': 'x@example.com', 'notify': '@有数支持 我也是'}))
        s.commit()
        assert shown(s, 'a5')[0] == 'x'
        # 去掉认得的（有数支持、崔硕），正好剩一个：记下小周；名字后面跟标点也认得出
        sync.receive(s, event('a6', **{'from': 'cui@example.com', 'notify': '@有数支持 @曜珩(崔硕) @小周，看下',
                                       'atList': [ACCOUNT, 'cui@example.com', 'x@example.com']}))
        s.commit()
        assert shown(s, 'a5')[0] == '小周'
        # 单聊：会话名是对方名字，认出来后一起改
        sync.receive(s, event('p1', **{'from': 'p@example.com', 'sessionType': 1, 'sessionId': ACCOUNT,
                                       'notify': '在吗', 'atList': []}))
        s.commit()
        assert shown(s, 'p1') == ('p', 'p')
        sync.receive(s, event('p2', **{'from': ACCOUNT, 'sessionType': 1, 'sessionId': 'p@example.com', 'msgType': 211,
                                       'notify': '在的', 'atList': [],
                                       'quoteInfo': {'uuid': 'p1', 'from': 'p@example.com', 'fromUserName': '小P', 'notify': '在吗'}}))
        s.commit()
        assert shown(s, 'p1') == ('小P', '小P')
        assert s.scalar(select(Message.group_name).where(Message.group_id == p2p_id('p@example.com'),
                                                         Message.external_id == 'p2')) == '小P'


def test_receive_multimedia_edit_and_recall(client, monkeypatch):
    from sqlalchemy import select
    from app.channels.popo import sync
    from app.models import Channel, Message, PopoGroup
    fetched, recalled = [], []
    monkeypatch.setattr(sync.media, 'submit', lambda mid: fetched.append(mid))
    from app.ai import worker
    monkeypatch.setattr(worker, 'after_recall', lambda session, msg: recalled.append(msg.external_id))
    img = event(notify='@有数支持 截图 [img]https://a[/img][img]https://b[/img]')
    with db.SessionLocal() as s:
        assert sync.receive(s, img)
        assert not sync.receive(s, img)
        rows = s.scalars(select(Message).where(Message.channel == Channel.POPO).order_by(Message.external_id)).all()
        assert [m.external_id for m in rows] == ['m1', 'm1#img1']
        assert len(fetched) == 2
        assert s.get(PopoGroup, '123').last_event_at
        changed = event(notify='@有数支持 已改 [img]https://a[/img]')
        sync.edit_event(s, changed)
        assert rows[0].content == '已改 [图片]' and rows[0].raw['edited_from'] == '截图 [图片][图片]'
        assert rows[1].recalled_at is not None
        sync.recall_event(s, 'm1')
        assert all(m.recalled_at for m in rows) and set(recalled) == {'m1', 'm1#img1'}
        s.get(PopoGroup, '123').receiving = False
        s.commit()
        assert not sync.receive(s, event(uuid='blocked'))
        assert not s.scalar(select(Message).where(Message.external_id == 'blocked'))


def fake_api(monkeypatch, tmp_path, answers):
    """假的开放平台：按地址给返回，记下每次请求。"""
    import httpx
    from app.channels.popo import client as api
    path = tmp_path / 'app.json'
    path.write_text('{"appId": "id", "appSecret": "secret"}')
    monkeypatch.setattr(settings, 'popo_app_file', str(path))
    monkeypatch.setattr(api, '_token', None)
    calls, tokens = [], []
    def request(method, url, headers=None, **kw):
        path = url.removeprefix(settings.popo_open_url)
        if path == '/token':
            assert kw['json'] == {'appId': 'id', 'appSecret': 'secret'}
            tokens.append(1)
            return httpx.Response(200, json={'errcode': 0, 'data': {'openAccessToken': f't{len(tokens)}', 'accessExpiredAt': 4102416000000}})
        kw.pop('timeout'), kw.pop('follow_redirects')
        calls.append((method, path, headers['Open-Access-Token'], kw))
        answer = answers[path]
        answer = answer(headers['Open-Access-Token']) if callable(answer) else answer
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(200, json=answer)
    monkeypatch.setattr(httpx, 'request', request)
    return api, calls, tokens


def test_client_requests(monkeypatch, tmp_path):
    ok = {'errcode': 0, 'errmsg': 'ok'}
    api, calls, tokens = fake_api(monkeypatch, tmp_path, {
        '/robot/v1/team': {**ok, 'data': {'msgId': '123-1'}}, '/robot/v1/p2p': {**ok, 'data': {'msgId': 'p'}},
        '/util/v1/fp/image': {**ok, 'data': {'url': 'https://img'}}, '/app-http/v1/session/recall': ok,
        '/app-http/v2/ufile/download': {**ok, 'data': {'downloadUrl': 'https://file'}},
        '/team/v1/team-info': {**ok, 'data': {'name': ' 支持群 '}}})
    assert api.send('123', '你好 @张三', at_uids=['a@example.com']) == '123-1'
    assert api.send('a@example.com', '你好', private=True, at_uids=['x']) == 'p'
    assert api.upload_image(b'png', 'a.png') == 'https://img'
    api.recall('123-1', '123', 3)
    assert api.file_download_url('f') == 'https://file' and api.group_name('123') == '支持群'
    assert tokens == [1] and {c[2] for c in calls} == {'t1'}
    assert [c[3] for c in calls] == [
        {'json': {'sender': ACCOUNT, 'receiver': '123', 'message': '你好 @张三', 'atUids': ['a@example.com']}},
        {'json': {'sender': ACCOUNT, 'receiver': 'a@example.com', 'message': '你好'}},
        {'files': {'file': ('a.png', b'png')}},
        {'json': {'uid': ACCOUNT, 'uuid': '123-1', 'sessionId': '123', 'sessionType': 3}},
        {'params': {'uid': ACCOUNT, 'fileId': 'f'}}, {'params': {'tid': '123', 'uid': ACCOUNT}}]


def test_client_errors(monkeypatch, tmp_path):
    """令牌过期换新的再来一次；锁号、网络断了都不重发；错误里不带平台原文。"""
    import httpx
    from app import popo
    answers = {'/robot/v1/team': lambda token: {'errcode': 42001} if token == 't1' else {'errcode': 0, 'data': {'msgId': 'ok'}}}
    api, calls, tokens = fake_api(monkeypatch, tmp_path, answers)
    assert api.send('123', 'x') == 'ok' and len(calls) == 2 and len(tokens) == 2
    calls.clear()
    answers['/robot/v1/team'] = {'errcode': 65337, 'errmsg': 'private'}
    with pytest.raises(api.PopoLocked) as error:
        api.send('123', 'x')
    assert error.value.code == 65337 and 'private' not in str(error.value) and len(calls) == 1
    answers['/robot/v1/team'] = httpx.ReadTimeout('t')
    with pytest.raises(popo.PopoUnreachable):
        api.send('123', 'x')
    assert len(calls) == 2
    monkeypatch.setattr(settings, 'popo_app_file', str(tmp_path / 'missing'))
    with pytest.raises(popo.PopoError, match='读不到泡泡接口凭据'):
        api.send('123', 'x')
    (tmp_path / 'part.json').write_text('{"appId": "id"}')
    monkeypatch.setattr(settings, 'popo_app_file', str(tmp_path / 'part.json'))
    with pytest.raises(popo.PopoError, match='凭据不完整'):
        api.credentials()


def test_subscribe_command(monkeypatch, tmp_path, capsys):
    from app.channels.popo import subscribe
    (tmp_path / 'token').write_text('tok\n')
    (tmp_path / 'aes').write_text('k' * 32)
    monkeypatch.setattr(settings, 'popo_channel_event_token_file', str(tmp_path / 'token'))
    monkeypatch.setattr(settings, 'popo_channel_event_aes_file', str(tmp_path / 'aes'))
    _, calls, _ = fake_api(monkeypatch, tmp_path, {
        '/sub-config/v1/subscribe': {'errcode': 0}, '/sub-config/v1/add': {'errcode': 0, 'data': True},
        '/sub-config/v1/show': {'errcode': 0, 'data': {'list': [{'uid': ACCOUNT, 'authTypes': [4, 5, 6]}]}}})
    assert subscribe.main(['setup', 'https://example.com/popo/channel-callback']) == 0
    assert calls[0][3]['json'] == {'requestUrl': 'https://example.com/popo/channel-callback', 'token': 'tok', 'aesKey': 'k' * 32, 'openMsgOpen': True, 'pushToOffice': True}
    assert calls[1][3]['json'] == {'uid': ACCOUNT, 'authTypes': [4, 5, 6]}
    assert subscribe.main(['teams', '123']) == 0 and calls[3][3]['json']['teams'] == [123]
    del calls[:]
    assert subscribe.main(['teams', *map(str, range(1, 8))]) == 0
    assert [c[3]['json']['teams'] for c in calls if c[1] == '/sub-config/v1/add'] == [[1, 2, 3, 4, 5], [6, 7]]
    out = capsys.readouterr().out
    assert ACCOUNT in out and 'tok' not in out
    assert subscribe.main(['teams', 'abc']) == 2 and subscribe.main([]) == 2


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
    assert not adapter.is_customer(SimpleNamespace(sender_id=ACCOUNT, raw={}))
    assert not adapter.is_customer(SimpleNamespace(sender_id='x@example.com', raw={'source': 'workbench'}))


def test_two_callbacks(client, monkeypatch, tmp_path):
    """公用账号的订阅进工作台；小易的旧入口照常转给中转，只有群内全部消息进工作台。"""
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
    monkeypatch.setattr(settings, 'popo_channel_enabled', True)
    queued, forwarded = [], []
    monkeypatch.setattr(dispatch._executor, 'submit', lambda fn, ev: queued.append(ev))
    monkeypatch.setattr(popo_relay, 'forward', lambda *a: forwarded.append(a) or Response('relay', status_code=201))
    def query():
        ts = str(int(time.time()))
        return f"signature={hashlib.sha256(''.join(sorted([token, ts, 'n'])).encode()).hexdigest()}&timestamp={ts}&nonce=n"
    def send(ev, path):
        return anon.post(f'{path}?{query()}', content=json.dumps({'encrypt': popo_feedback.encrypt(json.dumps(ev), aes)}))
    def names():
        out = [e['eventData']['uuid'] for e in queued]
        queued.clear()
        return out
    private = {'sessionType': 1, 'sessionId': 'person@example.com'}
    with TestClient(app) as anon:
        old, new = '/popo/autoloop-callback', '/popo/channel-callback'
        robot = [{**event(uuid='feedback'), 'eventType': 'IM_CHAT_TO_ROBOT_AT_MSG'},
                 {**event(uuid='at', sessionId='456'), 'eventType': 'IM_CHAT_TO_ROBOT_AT_MSG'},
                 {**event(uuid='all', sessionId='456'), 'eventType': 'IM_CHAT_ALL_MSG'},
                 {**event(uuid='to-robot', **private), 'eventType': 'IM_P2P_TO_ROBOT_MSG'},
                 {**event(uuid='edit', **private), 'eventType': 'IM_MSG_EDIT'}]
        for case in robot:
            response = send(case, old)
            assert (response.status_code, response.text) == (201, 'relay')
        assert len(forwarded) == 5 and names() == ['all']
        with db.SessionLocal() as s:
            assert s.query(PopoFeedback).count() == 1
        assert anon.post(new).status_code == 404 and anon.get(f'{new}?{query()}').status_code == 404
        monkeypatch.setattr(settings, 'popo_channel_event_token_file', str(tmp_path / 'token'))
        monkeypatch.setattr(settings, 'popo_channel_event_aes_file', str(tmp_path / 'aes'))
        check = anon.get(f'{new}?{query()}')
        assert (check.status_code, check.text) == (200, 'n')
        assert anon.get(f'{new}?signature=bad&timestamp=1&nonce=n').status_code == 404 and anon.get(new).status_code == 404
        account = [event(uuid='group', sessionId='456'), event(uuid='other', sessionId='789'), event(uuid='feedback-group'),
                   event(uuid='p2p', **private), {'eventType': 'MSG_RECALL', 'eventData': {'uuid': 'recall', **private}},
                   {**event(uuid='robot-kind', sessionId='456'), 'eventType': 'IM_CHAT_ALL_MSG'}, {'eventType': 'unknown'}, None, []]
        for case in account:
            response = send(case, new)
            assert (response.status_code, response.text) == (200, 'n')
        assert all('meta' not in e for e in queued) and names() == ['group', 'p2p', 'recall'] and len(forwarded) == 5
        monkeypatch.setattr(settings, 'popo_p2p_allow', 'tester@example.com')
        send(account[3], new)
        send({**event(uuid='own', sessionType=1, sessionId='tester@example.com', **{'from': ACCOUNT})}, new)
        assert names() == ['own']
        monkeypatch.setattr(settings, 'popo_p2p_enabled', False)
        send(account[3], new)
        monkeypatch.setattr(settings, 'popo_channel_enabled', False)
        send(account[0], new), send(robot[2], old)
        assert not queued
        monkeypatch.setattr(dispatch, 'from_account', lambda *a: (_ for _ in ()).throw(RuntimeError('broken')))
        assert send(account[0], new).status_code == 200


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
        assert sync.receive(s, event(uuid='picture', notify='@有数支持 [img]https://image.invalid/a[/img]'))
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
    try:
        source = subprocess.check_output(['git', 'show', 'fb4b300:backend/app/popo_feedback.py'], text=True, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.CalledProcessError):
        pytest.skip('要用 git 历史里的 fb4b300 对照，没有 git 或历史时跳过')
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
        assert sync.receive(s, event(uuid='old', notify='@有数支持 第一条'))
        quote_list = [{'uuid': 'old', 'from': 'person@example.com'},
                      {'uuid': 'outside', 'from': 'other@example.com', 'fromUserName': '其他', 'notify': '第二条'}]
        assert sync.receive(s, event(uuid='answer', msgType=213, notify='@有数支持 回复', quoteInfos=quote_list))
        msg = s.scalar(select(Message).where(Message.external_id == 'answer'))
        assert '「person：第一条」' in msg.content and '「其他：第二条」' in msg.content


def test_image_media_rejects_wrong_type_and_oversize(client, monkeypatch, tmp_path):
    from sqlalchemy import select
    from app.channels.popo import media, sync
    from app.models import Message
    from app.ai import worker
    monkeypatch.setattr(worker, 'enqueue', lambda *a, **k: None)
    monkeypatch.setattr(sync.media, 'submit', lambda *a: None)
    monkeypatch.setattr(settings, 'attachment_dir', str(tmp_path))
    with db.SessionLocal() as s:
        sync.receive(s, event(uuid='badtype', notify='@有数支持 [img]https://img.invalid/a[/img]'))
        sync.receive(s, event(uuid='large', notify='@有数支持 [img]https://img.invalid/b[/img]'))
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
        sync.edit_event(s, event(uuid='edit-once', notify='@有数支持 修改后'))
        assert len(enqueued) == before


def test_strip_account_only_removes_its_mention():
    from app.channels.popo import events
    assert events.strip_account('@张三 帮忙看下 @有数支持') == '@张三 帮忙看下'
    assert events.strip_account('@有数支持 你好') == '你好'


def test_account_events(client, monkeypatch):
    """私聊、撤回、引用、同事登录公用账号直接回：都按对方归会话。"""
    from sqlalchemy import select
    from app import answered
    from app.ai import worker
    from app.channels.popo import dispatch, sync
    from app.models import Channel, Message
    ours = []
    monkeypatch.setattr(worker, 'enqueue', lambda *a, **k: None)
    monkeypatch.setattr(answered, 'after_our_message', lambda session, msg: ours.append(msg.external_id))
    monkeypatch.setattr(sync.media, 'submit', lambda mid: None)
    monkeypatch.setattr(settings, 'popo_channel_enabled', True)
    monkeypatch.setattr(settings, 'popo_p2p_enabled', True)
    monkeypatch.setattr(dispatch._executor, 'submit', lambda fn, *a: fn(*a))
    private = {'sessionType': 1, 'sessionId': 'Person@example.com', 'atType': 0, 'atList': []}
    quoted = {'uuid': 'q', 'from': 'person@example.com', 'fromUserName': '小张(张三)', 'notify': '报表打不开 [img]https://old[/img]', 'replyText': '还是不行'}
    for item in (event(uuid='q', **{**private, 'notify': '报表打不开'}),
                 event(uuid='r', **{**private, 'msgType': 211, 'notify': '报表打不开 [img]https://old[/img] 还是不行', 'quoteInfo': quoted}),
                 event(uuid='ours', **{**private, 'from': ACCOUNT, 'notify': '我看下'}),
                 {'eventType': 'MSG_RECALL', 'eventData': {'sessionType': 1, 'sessionId': 'person@example.com', 'uuid': 'q'}}):
        assert dispatch.from_account(item)
    with db.SessionLocal() as s:
        rows = {m.external_id: m for m in s.scalars(select(Message).where(Message.channel == Channel.POPO))}
        assert {m.group_id for m in rows.values()} == {'p2p:person@example.com'}
        assert rows['r'].content.endswith('还是不行') and rows['r'].content.count('报表打不开') == 1 and not sync.media.media_info(rows['r'])
        assert rows['ours'].sender_name == '有数支持' and '有数支持' not in rows['ours'].group_name
        assert rows['q'].recalled_at and not rows['r'].recalled_at
    assert ours == ['ours']


def test_feedback_ignores_p2p_recall_and_edit(monkeypatch):
    from app import popo_feedback
    monkeypatch.setattr(settings, 'popo_feedback_groups', '6764551')
    for kind, data in (('IM_P2P_USER_RECALL_MSG', {'sessionId': 'a@corp.netease.com', 'uuid': 'x1', 'sessionType': 1}),
                       ('IM_MSG_EDIT', {'sessionId': 'a@corp.netease.com', 'uuid': 'x2', 'sessionType': 1, 'notify': '改'})):
        assert popo_feedback.record({'eventType': kind, 'eventData': data}) is None


@pytest.mark.parametrize('source', ['account', 'robot'])
def test_all_group_messages(client, monkeypatch, source):
    """收全部消息的群（公用账号订到的，或小易补收的）：没 @ 的文字、截图、文件都进来，同一条只存一次，机器人说话不算我方已回复。"""
    from sqlalchemy import select
    from app import answered
    from app.ai import worker
    from app.channels.popo import dispatch, sync
    from app.models import Channel, Message, MessageType, PopoGroup
    fetched, ours = [], []
    monkeypatch.setattr(worker, 'enqueue', lambda *a, **k: None)
    monkeypatch.setattr(answered, 'after_our_message', lambda session, msg: ours.append(msg.external_id))
    monkeypatch.setattr(sync.media, 'submit', lambda mid: fetched.append(mid))
    monkeypatch.setattr(sync.directory, 'check', lambda *a: None)
    monkeypatch.setattr(settings, 'popo_channel_enabled', True)
    monkeypatch.setattr(settings, 'popo_receive_groups', '123')
    monkeypatch.setattr(dispatch._executor, 'submit', lambda fn, *a: fn(*a))
    def plain(uuid, **changes):
        item = event(uuid=uuid, **{'atType': 0, 'atList': [], **changes})
        return {**item, 'eventType': 'IM_CHAT_ALL_MSG'} if source == 'robot' else item
    route = dispatch.from_robot if source == 'robot' else dispatch.from_account
    assert dispatch.from_account(event(uuid='at'))
    assert dispatch.from_account(event(uuid='everyone', atType=2, atList=[]))
    with db.SessionLocal() as s:
        assert s.get(PopoGroup, '123').all_messages is False
    for item in (plain('text', notify='报表打不开'), plain('shot', notify='[img]https://a[/img]'),
                 plain('file', msgType=171, notify='', fileInfo={'fileId': 'f1', 'name': '日志.txt'}), plain('at'),
                 plain('robot', **{'from': 'abc@app.robot.popo.com', 'notify': '任务告警'})):
        assert route(item)
    assert not route(plain('other', sessionId='456'))
    with db.SessionLocal() as s:
        assert s.get(PopoGroup, '123').all_messages is True
        rows = {m.external_id: m for m in s.scalars(select(Message).where(Message.channel == Channel.POPO))}
        assert set(rows) == {'at', 'everyone', 'text', 'shot', 'file', 'robot'}
        assert rows['shot'].msg_type == MessageType.IMAGE and rows['file'].content == '[文件] 日志.txt'
        assert set(fetched) == {rows['shot'].id, rows['file'].id}
    assert ours == []


def test_group_name(client, monkeypatch):
    """缺群名自动查；查不了不影响收消息；管理员填过的不改；同一个群十分钟内不重复查。"""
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
        raise popo.PopoError('没有权限', code=51709)
    monkeypatch.setattr(directory.client, 'group_name', denied)
    with db.SessionLocal() as s:
        assert sync.receive(s, event(uuid='a')) and sync.receive(s, event(uuid='b'))
    assert asked == ['123']
    def stored():
        with db.SessionLocal() as s:
            return s.scalar(select(Message.group_name).where(Message.external_id == 'a'))
    assert stored() == '泡泡群 123'
    monkeypatch.setattr(directory.client, 'group_name', lambda gid: '有数支持群')
    directory.refresh('123')
    assert stored() == '有数支持群'
    with db.SessionLocal() as s:
        s.get(GroupName, (Channel.POPO, '123')).name = '管理员填的'
        s.commit()
    directory.refresh('123')
    with db.SessionLocal() as s:
        assert s.get(GroupName, (Channel.POPO, '123')).name == '管理员填的'


def test_status_check_reuses_cached_token(monkeypatch, tmp_path):
    """状态每分钟探测一次，不能每次都向泡泡重新取令牌（12-16 取太多次被回 45009）。"""
    import json as _json
    import time as _time
    from app.channels.popo import client, status

    creds = tmp_path / 'popo-app.json'
    creds.write_text(_json.dumps({'appId': 'a', 'appSecret': 'b'}))
    monkeypatch.setattr(settings, 'popo_app_file', str(creds))
    calls = []

    def fake_http(method, path, what, token=None, **kwargs):
        calls.append(path)
        return {'openAccessToken': 'tok', 'accessExpiredAt': (_time.time() + 7200) * 1000}

    monkeypatch.setattr(client, '_http', fake_http)
    monkeypatch.setattr(client, '_token', None)
    for _ in range(3):
        monkeypatch.setattr(status, '_cache', None)  # 跳过一分钟的结果缓存，模拟三次探测
        assert status.readiness() == (True, None)
    assert calls == ['/token']


def test_group_subscribed_on_first_at(client, monkeypatch, tmp_path):
    """群里第一次有人 @ 公用账号：给这个群订全部消息；订过或已经收到没 @ 的消息就不再订，订失败下次再试。"""
    from app.ai import worker
    from app.channels.popo import dispatch, sync
    monkeypatch.setattr(worker, 'enqueue', lambda *a, **k: None)
    monkeypatch.setattr(sync.media, 'submit', lambda mid: None)
    monkeypatch.setattr(sync.directory, 'check', lambda *a: None)
    monkeypatch.setattr(sync, '_subscribed', set())
    monkeypatch.setattr(settings, 'popo_channel_enabled', True)
    monkeypatch.setattr(settings, 'popo_receive_groups', '')
    monkeypatch.setattr(settings, 'popo_p2p_enabled', True)
    monkeypatch.setattr(dispatch._executor, 'submit', lambda fn, *a: fn(*a))
    answer = {'errcode': 500}
    _, calls, _ = fake_api(monkeypatch, tmp_path, {'/sub-config/v1/add': lambda token: answer})
    adds = lambda: [c[3]['json'] for c in calls if c[1] == '/sub-config/v1/add']
    assert dispatch.from_account(event(uuid='a1'))
    assert adds() == [{'uid': ACCOUNT, 'authTypes': [4, 5, 6], 'teams': [123]}]
    from app.models import PopoGroup
    with db.SessionLocal() as s:
        assert not s.get(PopoGroup, '123').all_messages  # 没订上，不算
    answer = {'errcode': 0, 'data': True}
    assert dispatch.from_account(event(uuid='a2')) and len(adds()) == 2
    with db.SessionLocal() as s:
        assert s.get(PopoGroup, '123').all_messages  # 订上就显示收全部消息，不等没 @ 的消息
    assert dispatch.from_account(event(uuid='a3')) and len(adds()) == 2
    assert dispatch.from_account(event(uuid='p1', sessionType=1, sessionId=ACCOUNT, atList=[])) and len(adds()) == 2
    assert dispatch.from_account(event(uuid='plain', atType=0, atList=[], notify='报表打不开'))
    sync._subscribed.clear()
    assert dispatch.from_account(event(uuid='a4')) and len(adds()) == 2


def test_reconcile_subscriptions(client, monkeypatch):
    """每小时对账：收过消息但平台上没订的群补订，订上的都显示收全部消息；补订失败的下次再试。"""
    from app.channels.popo import sync
    from app.models import PopoGroup
    from app import popo
    with db.SessionLocal() as s:
        for gid, flag in (('111', False), ('222', False), ('333', True), ('444', False)):
            s.add(PopoGroup(group_id=gid, all_messages=flag))
        s.commit()
    added = []
    def sub(teams):
        if teams == ['444']:
            raise popo.PopoError('不在群里', code=51709)
        added.extend(teams)
    monkeypatch.setattr(sync.client, 'subscriptions', lambda: [{'uid': ACCOUNT, 'authTypes': [4, 5, 6], 'teams': [111, 333]}])
    monkeypatch.setattr(sync.client, 'subscribe_teams', sub)
    assert sync.reconcile_subscriptions() == (['222'], ['444'])
    assert added == ['222']
    with db.SessionLocal() as s:
        assert {g.group_id: g.all_messages for g in s.query(PopoGroup)} == {'111': True, '222': True, '333': True, '444': False}

