"""泡泡发送与撤回：仅用本地数据库和模拟客户端。"""
from datetime import timedelta
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image
from sqlalchemy import select

from app import attachments, db, mentions, popo, send_queue
from app.channels.popo import client as popo_client, sync
from app.config import settings
from app.models import Attachment, Channel, Message, MessageType, Role, SendStatus, SendTask, Staff


@pytest.fixture
def setup_popo(client, monkeypatch, tmp_path):
    robot = tmp_path / 'robot.json'
    robot.write_text('{"appKey":"test","appSecret":"test"}')
    monkeypatch.setattr(settings, 'popo_channel_enabled', True)
    monkeypatch.setattr(settings, 'popo_robot_file', str(robot))
    monkeypatch.setattr(settings, 'popo_channel_robot_file', '')
    monkeypatch.setattr(settings, 'popo_send_allow_groups', '')
    monkeypatch.setattr(settings, 'popo_hourly_group_cap', 1000)
    monkeypatch.setattr(settings, 'popo_hourly_p2p_cap', 5000)
    monkeypatch.setattr(settings, 'send_group_max_per_hour', 100)
    monkeypatch.setattr(settings, 'attachment_dir', str(tmp_path))
    return client


def make_task(group='123', content='你好', attachment_ids=None, mention_list=None, quote=None):
    with db.SessionLocal() as s:
        t = send_queue.enqueue(s, Channel.POPO, group, content, attachment_ids or [], '张三', mentions=mention_list, quote=quote)
        s.commit()
        return t.id


def fake_send(monkeypatch):
    calls = []
    def send(receiver, typ, msg, reply_ids=None):
        calls.append((receiver, typ, msg, reply_ids))
        return f'out-{len(calls)}'
    monkeypatch.setattr(popo_client, 'send', send)
    return calls


def add_attachment(name, mime, data):
    with db.SessionLocal() as s:
        a = Attachment(filename=name, mime=mime, size=len(data), sha256='x', source='upload')
        s.add(a); s.commit()
        attachments.path_of(a.id).write_bytes(data)
        return a.id


def add_message(external='orig#img1', sender='user@example.com', name='小李', group='123', raw=None):
    with db.SessionLocal() as s:
        m = Message(channel=Channel.POPO, external_id=external, group_id=group, group_name='群',
                    sender_id=sender, sender_name=name, msg_type=MessageType.IMAGE,
                    content='[图片]', sent_at=send_queue._now(), raw=raw)
        s.add(m); s.commit(); return m


def test_send_quote_mentions_attachments_and_recall(setup_popo, monkeypatch):
    calls = fake_send(monkeypatch)
    uploads = []
    monkeypatch.setattr(popo_client, 'upload', lambda data, name: uploads.append((data, name)) or f'key{len(uploads)}')
    image = add_attachment('a.png', 'image/png', b'png')
    file = add_attachment('b.txt', 'text/plain', b'file')
    quote = add_message()
    task_id = make_task(content='请 @小李 查一下', attachment_ids=[image, file],
                        mention_list=[{'name': '小李', 'user_id': 'user@example.com'}], quote=quote)
    send_queue._send_popo(task_id)
    assert calls == [('123', 'text', {'content': '请 @user@example.com 查一下', 'atUids': ['user@example.com']}, ['orig']),
                     ('123', 'file', {'fileKey': 'key1'}, None), ('123', 'file', {'fileKey': 'key2'}, None)]
    assert uploads == [(b'png', 'a.png'), (b'file', 'b.txt')]
    recalls = []
    monkeypatch.setattr(popo_client, 'recall', lambda *args: recalls.append(args))
    with db.SessionLocal() as s:
        task = s.get(SendTask, task_id)
        assert task.status == SendStatus.SENT and task.external_ids == ['out-1', 'out-2', 'out-3']
        assert send_queue.landed(s, [task])[task.id].complete
        assert [m.msg_type for m in send_queue.landed(s, [task])[task.id].messages] == [MessageType.TEXT, MessageType.IMAGE, MessageType.FILE]
        send_queue.request_recall(s, task, Staff(name='张三', role=Role.ADMIN)); s.commit()
    send_queue._recall_popo(task_id)
    assert recalls == [('out-1', '123', 3), ('out-2', '123', 3), ('out-3', '123', 3)]
    with db.SessionLocal() as s:
        assert s.get(SendTask, task_id).recall_status == 'recalled'


def test_private_no_mention_and_quote(setup_popo, monkeypatch):
    calls = fake_send(monkeypatch)
    quote = add_message('orig', group='p2p:user@example.com')
    tid = make_task('p2p:user@example.com', '@小李 你好', mention_list=[{'name': '小李', 'user_id': 'user@example.com'}], quote=quote)
    send_queue._send_popo(tid)
    assert calls == [('user@example.com', 'text', {'content': '@小李 你好'}, ['orig'])]
    with db.SessionLocal() as s:
        t = s.get(SendTask, tid); send_queue.request_recall(s, t, Staff(name='张三', role=Role.ADMIN)); s.commit()
    calls = []
    monkeypatch.setattr(popo_client, 'recall', lambda *args: calls.append(args))
    send_queue._recall_popo(tid)
    assert calls == [('out-1', 'user@example.com', 1)]


def test_webp_split_warning_and_size(setup_popo, monkeypatch):
    calls = fake_send(monkeypatch)
    uploads = []
    monkeypatch.setattr(popo_client, 'upload', lambda data, name: uploads.append((data, name)) or 'key')
    out = BytesIO(); Image.new('RGB', (2, 2)).save(out, format='WEBP')
    aid = add_attachment('x.webp', 'image/webp', out.getvalue())
    text = '甲' * 2998 + '\n' + '乙' * 3002 + '@无邮箱'
    tid = make_task(content=text, attachment_ids=[aid], mention_list=[{'name': '无邮箱', 'user_id': ''}])
    send_queue._send_popo(tid)
    assert all(len(c[2]['content']) <= 3000 for c in calls if c[1] == 'text')
    assert ''.join(c[2]['content'] for c in calls if c[1] == 'text') == text
    assert uploads[0][1] == 'x.png' and uploads[0][0].startswith(b'\x89PNG')
    with db.SessionLocal() as s:
        assert '未能 @' in s.get(SendTask, tid).warning
        a = s.get(Attachment, aid); a.size = 20 * attachments.MB + 1; s.commit()
        with pytest.raises(send_queue.SendRejected, match='20MB'):
            send_queue.enqueue(s, Channel.POPO, '123', '', [aid], '张三')


def test_locked_no_retry_and_following_tasks_rejected(setup_popo, monkeypatch):
    count = []
    def fail(*args, **kwargs):
        count.append(1); raise popo_client.PopoLocked('locked', code=65337)
    monkeypatch.setattr(popo_client, 'send', fail)
    first, second = make_task('123'), make_task('456')
    send_queue._send_popo(first); send_queue._send_popo(second)
    with db.SessionLocal() as s:
        assert s.get(SendTask, first).error == send_queue._POPO_LOCKED
        assert s.get(SendTask, second).error == send_queue._POPO_LOCKED
        with pytest.raises(send_queue.SendRejected, match='人工解封'):
            send_queue.enqueue(s, Channel.POPO, '789', '你好', [], '张三')
    assert len(count) == 1


@pytest.mark.parametrize('code, message', [(65612, '可见范围'), (65605, '可见范围'), (65611, '找不到')])
def test_errors(setup_popo, monkeypatch, code, message):
    def fail(*a, **kw):
        raise popo.PopoError('secret', code=code)
    monkeypatch.setattr(popo_client, 'send', fail)
    tid = make_task(); send_queue._send_popo(tid)
    with db.SessionLocal() as s:
        assert message in s.get(SendTask, tid).error and 'secret' not in s.get(SendTask, tid).error


def test_limit_allow_groups_and_reservation(setup_popo, monkeypatch):
    monkeypatch.setattr(settings, 'popo_send_allow_groups', '123')
    monkeypatch.setattr(settings, 'popo_hourly_group_cap', 1)
    make_task('123')
    with db.SessionLocal() as s:
        with pytest.raises(send_queue.SendRejected, match='这一小时'):
            send_queue.enqueue(s, Channel.POPO, '123', '再次', [], '张三')
        with pytest.raises(send_queue.SendRejected, match='测试群'):
            send_queue.enqueue(s, Channel.POPO, '456', '你好', [], '张三')
    make_task('p2p:user@example.com')


def test_recall_event_resume_and_members(setup_popo, monkeypatch):
    calls = fake_send(monkeypatch)
    tid = make_task(); send_queue._send_popo(tid)
    with db.SessionLocal() as s:
        sync.recall_event(s, 'out-1')
        assert s.get(SendTask, tid).recall_status == 'recalled'
    add_message('other', 'abc@example.com', '甲')
    add_message('bot', 'x@app.robot.popo.com', '机器人')
    add_message('own', 'operator@example.com', '我', raw={'source': 'workbench'})
    with db.SessionLocal() as s:
        assert [m.id for m in mentions.group_members(s, Channel.POPO, '123')] == ['abc@example.com']
        assert mentions.group_members(s, Channel.POPO, 'p2p:abc@example.com') == []
    pending = make_task('456')
    submitted = []
    monkeypatch.setattr(send_queue, '_submit_popo', lambda fn, task_id: submitted.append(task_id))
    send_queue.resume_popo()
    assert pending in submitted and tid not in submitted


def test_token_refresh_and_upload_two_steps(setup_popo, monkeypatch):
    tokens, calls = [], []
    monkeypatch.setattr(popo_client, '_access_token', lambda fresh=False: tokens.append(fresh) or ('fresh' if fresh else 'old'))
    def post(endpoint, payload, token):
        calls.append((endpoint, token, payload))
        if token == 'old':
            raise popo.PopoError('expired', code=42001)
        return {'uploadUrl': 'https://upload.invalid/temporary', 'fileKey': 'key'}
    monkeypatch.setattr(popo, '_post', post)
    class Response:
        status_code = 200
        def json(self): return {'errcode': 0}
    monkeypatch.setattr(popo_client.httpx, 'post', lambda *a, **kw: Response())
    assert popo_client.upload(b'hello', 'a.txt') == 'key'
    assert tokens == [False, True, False] and calls[0][2]['fileMd5'] == '5d41402abc4b2a76b9719d911017c592'


def test_client_65337_is_never_retried(setup_popo, monkeypatch):
    calls, tokens = [], []
    monkeypatch.setattr(popo_client, '_access_token', lambda fresh=False: tokens.append(fresh) or 'token')
    def request(*args):
        calls.append(1)
        raise popo.PopoError('secret', code=65337)
    monkeypatch.setattr(popo, '_post', request)
    with pytest.raises(popo_client.PopoLocked):
        popo_client.send('123', 'text', {'content': 'hello'})
    assert calls == [1] and tokens == [False]


def test_disabled_robot_quote_and_mentions_checks(setup_popo, monkeypatch):
    from app import quotes
    from app.schemas import MentionIn
    monkeypatch.setattr(settings, 'popo_channel_enabled', False)
    with db.SessionLocal() as s:
        with pytest.raises(send_queue.SendRejected, match='机器人没配好'):
            send_queue.enqueue(s, Channel.POPO, '123', 'hello', [], '张三')
    monkeypatch.setattr(settings, 'popo_channel_enabled', True)
    monkeypatch.setattr(settings, 'popo_robot_file', '/does/not/exist')
    with db.SessionLocal() as s:
        with pytest.raises(send_queue.SendRejected, match='机器人没配好'):
            send_queue.enqueue(s, Channel.POPO, '123', 'hello', [], '张三')
    quote = add_message('quoted')
    with db.SessionLocal() as s:
        assert quotes.check(s, Channel.POPO, '123', quote.id, '回复').id == quote.id
    assert mentions.check(Channel.POPO, '@小李 你好', [MentionIn(name='小李', user_id='user@example.com')])[0]['user_id'] == 'user@example.com'


def test_lock_expires_after_hour(setup_popo, monkeypatch):
    def fail(*args, **kwargs):
        raise popo_client.PopoLocked('locked', code=65337)
    monkeypatch.setattr(popo_client, 'send', fail)
    tid = make_task(); send_queue._send_popo(tid)
    with db.SessionLocal() as s:
        task = s.get(SendTask, tid)
        task.finished_at = send_queue._now() - timedelta(hours=1, seconds=1)
        s.commit()
    make_task('456')


def test_network_uncertainty_does_not_retry(setup_popo, monkeypatch):
    calls = []
    def fail(*args, **kwargs):
        calls.append(1)
        raise popo.PopoUnreachable('not known')
    monkeypatch.setattr(popo_client, 'send', fail)
    tid = make_task(); send_queue._send_popo(tid)
    with db.SessionLocal() as s:
        assert '结果未知' in s.get(SendTask, tid).error
    assert calls == [1]


def test_quote_falls_back_to_text_when_reply_fails(setup_popo, monkeypatch):
    calls = []
    def send(receiver, typ, msg, reply_ids=None):
        calls.append((typ, dict(msg), reply_ids))
        if reply_ids:
            raise popo.PopoError('原消息不存在', code=99999)
        return 'out-1'
    monkeypatch.setattr(popo_client, 'send', send)
    quote = add_message(external='orig', name='小李', raw=None)
    task_id = make_task(content='好的', quote=quote)
    send_queue._send_popo(task_id)
    assert calls[0][2] == ['orig'] and calls[1][2] is None
    assert calls[1][1]['content'].endswith('好的') and '小李' in calls[1][1]['content']
    with db.SessionLocal() as s:
        task = s.get(SendTask, task_id)
        assert task.status == SendStatus.SENT and task.quote_mode == 'text' and '没能引用' in task.warning


def test_quote_does_not_fall_back_when_bot_locked(setup_popo, monkeypatch):
    calls = []
    def send(receiver, typ, msg, reply_ids=None):
        calls.append(reply_ids)
        raise popo_client.PopoLocked('locked', code=65337)
    monkeypatch.setattr(popo_client, 'send', send)
    quote = add_message(external='orig')
    task_id = make_task(content='好的', quote=quote)
    send_queue._send_popo(task_id)
    assert calls == [['orig']]
    with db.SessionLocal() as s:
        assert s.get(SendTask, task_id).status == SendStatus.FAILED
