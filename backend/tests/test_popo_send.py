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
    app = tmp_path / 'app.json'
    app.write_text('{"appId":"test","appSecret":"test"}')
    monkeypatch.setattr(settings, 'popo_channel_enabled', True)
    monkeypatch.setattr(settings, 'popo_app_file', str(app))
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
    def send(receiver, content, private=False, at_uids=None):
        calls.append((receiver, content, private, at_uids or []))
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


def test_send_quote_mentions_image_and_recall(setup_popo, monkeypatch):
    calls = fake_send(monkeypatch)
    uploads = []
    monkeypatch.setattr(popo_client, 'upload_image', lambda data, name: uploads.append((data, name)) or 'https://img')
    image = add_attachment('a.png', 'image/png', b'png')
    quote = add_message()
    task_id = make_task(content='请 @小李 查一下', attachment_ids=[image],
                        mention_list=[{'name': '小李', 'user_id': 'user@example.com'}], quote=quote)
    send_queue._send_popo(task_id)
    assert calls[0][1].startswith('「小李：[图片]」') and calls[0][1].endswith('请 @小李 查一下')
    assert (calls[0][0], *calls[0][2:]) == ('123', False, ['user@example.com'])
    assert calls[1:] == [('123', '[img]https://img[/img]', False, [])] and uploads == [(b'png', 'a.png')]
    recalls = []
    monkeypatch.setattr(popo_client, 'recall', lambda *args: recalls.append(args))
    with db.SessionLocal() as s:
        task = s.get(SendTask, task_id)
        assert task.status == SendStatus.SENT and task.external_ids == ['out-1', 'out-2']
        assert task.quote_mode == 'text' and task.warning is None
        landed = send_queue.landed(s, [task])[task.id]
        assert landed.complete and [m.msg_type for m in landed.messages] == [MessageType.TEXT, MessageType.IMAGE]
        assert {m.sender_name for m in landed.messages} == {'有数支持'}
        send_queue.request_recall(s, task, Staff(name='张三', role=Role.ADMIN)); s.commit()
    send_queue._recall_popo(task_id)
    assert recalls == [('out-1', '123', 3), ('out-2', '123', 3)]
    with db.SessionLocal() as s:
        assert s.get(SendTask, task_id).recall_status == 'recalled'


def test_p2p_allow_list(setup_popo, monkeypatch):
    monkeypatch.setattr(settings, 'popo_p2p_allow', 'Tester@example.com')
    with db.SessionLocal() as s:
        with pytest.raises(send_queue.SendRejected, match='只开放测试的同事'):
            send_queue.enqueue(s, Channel.POPO, 'p2p:other@example.com', '你好', [], '张三')
        assert send_queue.enqueue(s, Channel.POPO, 'p2p:tester@example.com', '你好', [], '张三')


def test_files_and_upload_failures(setup_popo, monkeypatch):
    """公用账号发不了文件，提交时就说清楚；图片没传上去是没发出，不是结果未知。"""
    calls = fake_send(monkeypatch)
    file = add_attachment('b.txt', 'text/plain', b'file')
    with db.SessionLocal() as s:
        with pytest.raises(send_queue.SendRejected, match='只能发文字和图片'):
            send_queue.enqueue(s, Channel.POPO, '123', '看附件', [file], '张三')
    monkeypatch.setattr(popo_client, 'upload_image', lambda *a: (_ for _ in ()).throw(popo.PopoUnreachable('x')))
    tid = make_task(content='', attachment_ids=[add_attachment('a.png', 'image/png', b'png')])
    send_queue._send_popo(tid)
    with db.SessionLocal() as s:
        assert '没有发出' in s.get(SendTask, tid).error
    assert calls == []


def test_private_no_mention_and_quote(setup_popo, monkeypatch):
    calls = fake_send(monkeypatch)
    quote = add_message('orig', group='p2p:user@example.com')
    tid = make_task('p2p:user@example.com', '@小李 你好', mention_list=[{'name': '小李', 'user_id': 'user@example.com'}], quote=quote)
    send_queue._send_popo(tid)
    assert calls[0][0] == 'user@example.com' and calls[0][1].endswith('@小李 你好') and calls[0][2:] == (True, [])
    with db.SessionLocal() as s:
        t = s.get(SendTask, tid); send_queue.request_recall(s, t, Staff(name='张三', role=Role.ADMIN)); s.commit()
    calls = []
    monkeypatch.setattr(popo_client, 'recall', lambda *args: calls.append(args))
    send_queue._recall_popo(tid)
    assert calls == [('out-1', 'user@example.com', 1)]


def test_webp_split_warning_and_size(setup_popo, monkeypatch):
    calls = fake_send(monkeypatch)
    uploads = []
    monkeypatch.setattr(popo_client, 'upload_image', lambda data, name: uploads.append((data, name)) or 'key')
    out = BytesIO(); Image.new('RGB', (2, 2)).save(out, format='WEBP')
    aid = add_attachment('x.webp', 'image/webp', out.getvalue())
    text = '甲' * 2998 + '\n' + '乙' * 3002 + '@无邮箱'
    tid = make_task(content=text, attachment_ids=[aid], mention_list=[{'name': '无邮箱', 'user_id': ''}])
    send_queue._send_popo(tid)
    assert all(len(c[1]) <= 2800 for c in calls) and ''.join(c[1] for c in calls[:-1]) == text
    assert calls[-1][1] == '[img]key[/img]'
    assert uploads[0][1] == 'x.png' and uploads[0][0].startswith(b'\x89PNG')
    with db.SessionLocal() as s:
        assert '未能 @' in s.get(SendTask, tid).warning
        a = s.get(Attachment, aid); a.size = 5 * attachments.MB + 1; s.commit()
        with pytest.raises(send_queue.SendRejected, match='5MB'):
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


@pytest.mark.parametrize('code, message', [(65343, '不在这个群里'), (45009, '图片数用完'), (40009, '图片太大'), (65611, '找不到')])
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
    add_message('account', 'grp.youdata@corp.netease.com', '有数支持')
    with db.SessionLocal() as s:
        assert [m.id for m in mentions.group_members(s, Channel.POPO, '123')] == ['abc@example.com']
        assert mentions.group_members(s, Channel.POPO, 'p2p:abc@example.com') == []
    pending = make_task('456')
    submitted = []
    monkeypatch.setattr(send_queue, '_submit_popo', lambda fn, task_id: submitted.append(task_id))
    send_queue.resume_popo()
    assert pending in submitted and tid not in submitted


def test_disabled_account_quote_and_mentions_checks(setup_popo, monkeypatch):
    from app import quotes
    from app.schemas import MentionIn
    monkeypatch.setattr(settings, 'popo_channel_enabled', False)
    with db.SessionLocal() as s:
        with pytest.raises(send_queue.SendRejected, match='账号没配好'):
            send_queue.enqueue(s, Channel.POPO, '123', 'hello', [], '张三')
    monkeypatch.setattr(settings, 'popo_channel_enabled', True)
    monkeypatch.setattr(settings, 'popo_app_file', '/does/not/exist')
    with db.SessionLocal() as s:
        with pytest.raises(send_queue.SendRejected, match='账号没配好'):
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
