import json
import subprocess
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import pytest
from sqlalchemy import select
from app import attachments, channels, colleagues, db, send_queue
from app.channels.dingtalk import events, is_internal, listener, save_self, self_info, sync, sending
from app.channels.dingtalk.dws import Dws, DwsError
from app.config import settings
from app.models import Channel, ColleagueAccount, DingTalkChat, Message, MessageType, SendStatus, SendTask, Suggestion, SuggestionStatus, SyncCursor


def event(mid='m1', sender='customer', **extra):
    return {'message_id': mid, 'conversation_id': 'c1', 'sender_open_dingtalk_id': sender,
            'sender': '客户', 'content': '如何处理？', 'create_time': int(datetime.now(timezone.utc).timestamp() * 1000), **extra}


class FakeDws:
    def __init__(self):
        self.groups = [{'cid': 'c1', 'name': '客户群', 'external': True, 'member_count': 4}]
        self.history = {}; self.calls = []; self.fail = None; self.recall_fail = None; self.pending = False
        self.listed = []; self.complete = True; self.last = None
    def my_groups(self): return self.groups
    def members(self, cid): return {'customer': {'name': '王工', 'corp_id': 'client'}, 'internal': {'name': '同事', 'corp_id': 'ours'}}
    def list_messages(self, cid, since, state=None):
        self.listed.append((cid, since))
        yield from self.history.get(cid, [])
        if state is not None: state.update(complete=self.complete, last=self.last)
    def send_text(self, cid, text, ids, key): return self._send('text', cid, text, ids, key)
    def send_file(self, cid, path, key): return self._send('file', cid, path.name, [], key)
    def _send(self, kind, cid, text, ids, key):
        self.calls.append((kind, cid, text, ids, key))
        if self.fail == len(self.calls): raise ValueError('模拟失败')
        return str(len(self.calls))
    def send_status(self, tid): return {'status': 'pending' if self.pending else 'sent', 'message_id': None if self.pending else 'sent' + tid}
    def recall(self, cid, mid):
        if mid == self.recall_fail: raise ValueError('撤回失败')
    def edit_text(self, cid, mid, text, ids):
        self.calls.append(('edit', cid, mid, text, ids))
        if self.fail == 'edit': raise DwsError('消息超过可编辑时间')


@pytest.fixture
def ding(client, monkeypatch, tmp_path):
    import app.channels.dingtalk.directory as directorymod
    fake = FakeDws(); directory = directorymod.Directory(fake)
    monkeypatch.setattr(sync, 'client', fake); monkeypatch.setattr(sync, 'directory', directory)
    monkeypatch.setattr(sending, 'client', fake); monkeypatch.setattr(sending, 'directory', directory)
    monkeypatch.setattr(directorymod, 'directory', directory)
    monkeypatch.setattr(settings, 'dingtalk_enabled', True); monkeypatch.setattr(settings, 'dingtalk_listen', False)
    monkeypatch.setattr(settings, 'attachment_dir', str(tmp_path))
    monkeypatch.setattr(listener, '_state', {**listener._state, 'logged_in': True, 'expired': False, 'detail': None})
    monkeypatch.setattr(listener, '_last_auth_check', None)
    save_self({'open_dingtalk_id': 'self', 'user_name': '小易', 'corp_id': 'ours'})
    with db.SessionLocal() as s:
        s.add(DingTalkChat(cid='c1', name='客户群', external=True, in_group=True, joined_at=datetime.now(timezone.utc)))
        s.get(SyncCursor, 'dingtalk_self_since').value = '2026-01-01T00:00:00+00:00'  # 这个号早就登着
        s.commit()
    return fake


@pytest.mark.parametrize('kind,body,expected', [
    ('text', {'text': '正文'}, (MessageType.TEXT, '正文')), ('markdown', '{"text":"正文"}', (MessageType.TEXT, '正文')),
    ('richText', {'richText': [{'text': '甲'}, {'type': 'image'}, {'text': '乙'}]}, (MessageType.TEXT, '甲[图片]乙')),
    ('picture', {}, (MessageType.IMAGE, '[图片]')), ('image', {}, (MessageType.IMAGE, '[图片]')),
    ('file', {'fileName': 'a.pdf'}, (MessageType.FILE, '[文件] a.pdf')), ('video', {}, (MessageType.VIDEO, '[视频]')),
    ('audio', {}, (MessageType.OTHER, '[语音]')), ('link', {'title': '标题', 'url': 'https://example.invalid'}, (MessageType.TEXT, '标题 https://example.invalid')),
    ('interactiveCard', {'title': '标题'}, (MessageType.OTHER, '[卡片] 标题')), ('unknown', {}, (MessageType.OTHER, '[其他消息]')),
    # 客户只发一串数字或 true/null 这类，原文照用，不能被当成 JSON 解析成空
    ('text', '2026120401', (MessageType.TEXT, '2026120401')), ('text', 'true', (MessageType.TEXT, 'true')),
    ('text', 'null', (MessageType.TEXT, 'null')), ('text', '"带引号"', (MessageType.TEXT, '"带引号"')),
])
def test_content(kind, body, expected):
    assert events.content_of(events.normalize(event(msg_type=kind, content=body), 'event')) == expected


def test_receive(ding, monkeypatch):
    with db.SessionLocal() as s:
        assert sync.receive(s, event(token='secret', quoted_message={'token': 'secret'}))
        h = {'openMessageId': 'm1', 'openConversationId': 'c1', 'senderOpenDingTalkId': 'customer', 'senderNick': '客户',
             'content': {'text': '如何处理？'}, 'msgType': 'text', 'createTime': event()['create_time']}
        assert not sync.receive(s, h, 'history')
        assert sync.receive(s, event('m2', sender='internal')) and sync.receive(s, event('m3', sender='self'))
        s.add(ColleagueAccount(channel=Channel.DINGTALK, sender_id='colleague', name='同事')); s.commit(); colleagues.refresh()
        assert sync.receive(s, event('m4', sender='colleague'))
        assert len(s.scalars(select(Suggestion)).all()) == 1
        msg = s.scalar(select(Message).where(Message.external_id == 'm1'))
        assert msg.sender_name == '王工' and 'token' not in msg.raw and 'token' not in msg.raw['quoted_message']
        assert not channels.ADAPTERS[Channel.DINGTALK].is_customer(s.scalar(select(Message).where(Message.external_id == 'm2')))
        monkeypatch.setattr(settings, 'dingtalk_receive_chats', 'other')
        assert not sync.receive(s, event('m5')) and not s.scalar(select(Message).where(Message.external_id == 'm5'))


def test_discover_recall(ding):
    ding.groups.append({'cid': 'c2', 'name': '新群', 'external': True}); ding.history['c2'] = [event('m2', conversation_id='c2')]
    with db.SessionLocal() as s:
        sync.discover(s)
        assert s.get(DingTalkChat, 'c2').in_group and s.scalar(select(Message).where(Message.external_id == 'm2'))
        ding.groups = [{'cid': 'c2', 'name': '改名'}]; sync.discover(s)
        assert not s.get(DingTalkChat, 'c1').in_group and s.get(DingTalkChat, 'c2').name == '改名'
        ding.history['c2'] = [event('m2', conversation_id='c2', recalled=True), event('never', conversation_id='c2', recalled=True)]
        sync.sync_chat(s, 'c2')
        m2 = s.scalar(select(Message).where(Message.external_id == 'm2'))
        assert m2.recalled_at
        sug = s.scalar(select(Suggestion).where(Suggestion.message_id == m2.id))
        assert sug.status == SuggestionStatus.DISMISSED and sug.auto_dismissed  # 客户撤回了：不留在待回复
        assert not s.scalar(select(Message).where(Message.external_id == 'never'))


def test_send_recall(ding):
    with db.SessionLocal() as s:
        sync.receive(s, event()); sug = s.scalar(select(Suggestion)); sug.status = SuggestionStatus.ADOPTED
        image = attachments.save(s, b'\x89PNGdata', 'a.png', 'upload'); file = attachments.save(s, b'file', 'a.pdf', 'upload')
        task = send_queue.enqueue(s, Channel.DINGTALK, 'c1', '@王工 @没人\n您好', [image.id, file.id], '李四', sug,
                                  [{'name': '王工', 'user_id': 'customer'}, {'name': '没人', 'user_id': 'missing'}])
        tid, sid = task.id, sug.id; s.commit()
    sending.send(tid)
    assert [c[0] for c in ding.calls] == ['text', 'file', 'file']
    assert ding.calls[0][2] == '<@customer> @没人  \n您好' and ding.calls[0][3] == ['customer']
    assert [c[4] for c in ding.calls] == [f'{tid}-1', f'{tid}-2', f'{tid}-3']
    with db.SessionLocal() as s:
        task = s.get(SendTask, tid)
        assert task.status == SendStatus.SENT and len(task.external_ids) == 3 and '没人' in task.warning
        assert s.get(Suggestion, sid).send_status == SendStatus.SENT and send_queue.landed(s, [task])[tid].complete
        task.recall_status = 'recalling'; s.commit()
    ding.recall_fail = 'sent2'; sending.recall(tid)
    with db.SessionLocal() as s:
        task = s.get(SendTask, tid); assert task.recall_status == 'partial' and s.get(Suggestion, sid).status == SuggestionStatus.READY
        task.recall_status = 'recalling'; s.commit()
    ding.recall_fail = None; sending.recall(tid)
    with db.SessionLocal() as s: assert s.get(SendTask, tid).recall_status == 'recalled'


def test_resend_only_unsent_dingtalk_parts(ding, client, monkeypatch):
    from app.api.sending import task_out

    monkeypatch.setattr(sending, 'kick', sending.send)
    with db.SessionLocal() as s:
        sync.receive(s, event())
        quote = s.scalar(select(Message))
        file = attachments.save(s, b'file', 'a.pdf', 'upload')
        task = send_queue.enqueue(s, Channel.DINGTALK, 'c1', '@王工 请查收', [file.id], '李四',
                                  mentions=[{'name': '王工', 'user_id': 'customer'}], quote=quote)
        tid = task.id
        s.commit()
    monkeypatch.setattr(ding, 'reply_text', lambda cid, mid, uid, text, ids, key:
                        (ding.send_text(cid, text, ids, key), None), raising=False)
    ding.fail = 2
    sending.send(tid)
    with db.SessionLocal() as s:
        failed = s.get(SendTask, tid)
        assert failed.status == SendStatus.FAILED and failed.external_ids == ['sent1']
        out = task_out(s, failed).model_dump()
    url = f'/api/send-tasks/{tid}/resend'
    retry = client.post(url)
    assert retry.status_code == 200 and client.post(url).status_code == 409
    assert [c[0] for c in ding.calls] == ['text', 'file', 'file']
    assert out['partially_sent']
    with db.SessionLocal() as s:
        assert len(s.scalars(select(SendTask)).all()) == 2
        new = s.get(SendTask, s.get(SendTask, tid).replaced_by)
        assert new.status == SendStatus.SENT and new.attachment_ids == [str(file.id)]
        assert not new.content and not new.mentions and not new.quote_message_id


def test_reject_failure_pending(ding, monkeypatch):
    with db.SessionLocal() as s:
        monkeypatch.setattr(settings, 'dingtalk_send_allow_chats', 'other')
        with pytest.raises(send_queue.SendRejected, match='测试群'): send_queue.enqueue(s, Channel.DINGTALK, 'c1', 'x', [], '李四')
        monkeypatch.setattr(settings, 'dingtalk_send_allow_chats', '')
        chat = s.get(DingTalkChat, 'c1'); chat.in_group = False; s.commit()
        with pytest.raises(send_queue.SendRejected, match='不在这个群'): send_queue.enqueue(s, Channel.DINGTALK, 'c1', 'x', [], '李四')
        chat.in_group = True; s.commit(); monkeypatch.setattr(settings, 'dingtalk_enabled', False)
        with pytest.raises(send_queue.SendRejected, match='没登录'): send_queue.enqueue(s, Channel.DINGTALK, 'c1', 'x', [], '李四')
        monkeypatch.setattr(settings, 'dingtalk_enabled', True)
        att = attachments.save(s, b'foo', 'a.txt', 'upload'); tid = send_queue.enqueue(s, Channel.DINGTALK, 'c1', 'x', [att.id], '李四').id; s.commit()
    ding.fail = 2; sending.send(tid)
    with db.SessionLocal() as s:
        task = s.get(SendTask, tid); assert task.status == SendStatus.FAILED and '第 1 个附件没发出' in task.error
        tid = send_queue.enqueue(s, Channel.DINGTALK, 'c1', 'x', [], '李四').id; s.commit()
    ding.fail = None; ding.pending = True; monkeypatch.setattr(sending.time, 'sleep', lambda n: None); sending.send(tid)
    with db.SessionLocal() as s:
        task = s.get(SendTask, tid); assert task.status == SendStatus.SENDING and '发送结果待确认' in task.warning
        assert task.external_ids[0].startswith('task:')


def _pending_send(ding, monkeypatch, with_file=False):
    monkeypatch.setattr(sending.time, 'sleep', lambda n: None)
    ding.pending = True
    with db.SessionLocal() as s:
        sync.receive(s, event())
        files = [attachments.save(s, b'file', 'a.pdf', 'upload').id] if with_file else []
        tid = send_queue.enqueue(s, Channel.DINGTALK, 'c1', '请查收', files, '李四').id
        s.commit()
    sending.send(tid)
    return tid


def test_pending_resumes_after_restart_once(ding, monkeypatch):
    from app import answered

    marked = []
    original = answered.after_sent
    def record(session, task):
        marked.append(task.id)
        original(session, task)

    monkeypatch.setattr(answered, 'after_sent', record)
    monkeypatch.setattr(sending, 'kick', sending.send)
    tid = _pending_send(ding, monkeypatch, with_file=True)
    sending.resume()
    with db.SessionLocal() as s:
        task = s.get(SendTask, tid)
        assert task.status == SendStatus.SENDING and task.external_ids == ['task:1']
        assert s.scalar(select(Suggestion)).status == SuggestionStatus.READY
        assert not marked and len(ding.calls) == 1
    ding.pending = False
    sending.resume()
    sending.resume()
    with db.SessionLocal() as s:
        task = s.get(SendTask, tid)
        assert task.status == SendStatus.SENT and task.external_ids == ['sent1', 'sent2']
        assert not task.warning and send_queue.landed(s, [task])[tid].complete
        assert s.scalar(select(Suggestion)).status == SuggestionStatus.ANSWERED
        assert marked == [tid] and [c[0] for c in ding.calls] == ['text', 'file']


def test_pending_query_error_then_failure(ding, monkeypatch):
    def broken(tid):
        raise DwsError('查不到结果')
    monkeypatch.setattr(ding, 'send_status', broken)
    monkeypatch.setattr(sending, 'kick', sending.send)
    tid = _pending_send(ding, monkeypatch)
    monkeypatch.setattr(ding, 'send_status', lambda tid: {'status': 'failed', 'error': '群里禁止发言'})
    sending.resume()
    with db.SessionLocal() as s:
        task = s.get(SendTask, tid)
        assert task.status == SendStatus.FAILED and '群里禁止发言' in task.error
        assert not task.external_ids and len(ding.calls) == 1
        assert s.scalar(select(Suggestion)).status == SuggestionStatus.READY


def test_pending_survives_record_error(ding, monkeypatch):
    monkeypatch.setattr(sending, 'kick', sending.send)
    tid = _pending_send(ding, monkeypatch)
    ding.pending = False

    def interrupted(*args):
        raise RuntimeError('保存消息中断')

    with monkeypatch.context() as patch:
        patch.setattr(sending, '_record', interrupted)
        sending.resume()
    with db.SessionLocal() as s:
        task = s.get(SendTask, tid)
        assert task.status == SendStatus.SENDING and task.external_ids == ['task:1']
    sending.resume()
    with db.SessionLocal() as s:
        assert s.get(SendTask, tid).status == SendStatus.SENT and len(ding.calls) == 1


def test_pending_attachment_failed_then_resend(ding, monkeypatch):
    monkeypatch.setattr(sending, 'kick', sending.send)
    tid = _pending_send(ding, monkeypatch, with_file=True)
    monkeypatch.setattr(ding, 'send_status', lambda n: {'status': 'pending'} if n == '2' else
                        {'status': 'sent', 'message_id': 'sent' + n})
    sending.resume()
    with db.SessionLocal() as s:
        task = s.get(SendTask, tid)
        assert task.status == SendStatus.SENDING and task.external_ids == ['sent1', 'task:2']
        assert s.scalar(select(Suggestion)).status == SuggestionStatus.READY
    monkeypatch.setattr(ding, 'send_status', lambda n: {'status': 'failed'} if n == '2' else
                        {'status': 'sent', 'message_id': 'sent' + n})
    sending.resume()
    with db.SessionLocal() as s:
        task = s.get(SendTask, tid)
        assert task.status == SendStatus.FAILED and task.external_ids == ['sent1']
        new = send_queue.resend_task(s, task, '李四')
        s.commit()
    sending.send(new.id)
    with db.SessionLocal() as s:
        assert s.get(SendTask, new.id).status == SendStatus.SENT
        assert [c[0] for c in ding.calls] == ['text', 'file', 'file']


def test_pending_timeout_needs_confirmation(ding, monkeypatch):
    tid = _pending_send(ding, monkeypatch)
    with db.SessionLocal() as s:
        task = s.get(SendTask, tid)
        task.claimed_at = send_queue._now() - timedelta(minutes=settings.send_result_timeout_minutes + 1)
        s.commit()
        send_queue.expire_stale(s)
        assert task.status == SendStatus.SENDING
        task.claimed_at = send_queue._now() - timedelta(minutes=settings.send_queue_timeout_minutes + 1)
        s.commit()
        send_queue.expire_stale(s)
        assert task.status == SendStatus.FAILED and task.timed_out and '钉钉群里确认' in task.error
        assert s.scalar(select(Suggestion)).status == SuggestionStatus.READY
        new = send_queue.resend_task(s, task, '李四')
        assert new.content == '请查收'


def test_dws(monkeypatch):
    calls = []
    def runner(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if 'list' in cmd: return SimpleNamespace(returncode=0, stdout=json.dumps({'data': {'items': [{'createTime': 1700000000000}], 'hasMore': False}}), stderr='')
        return SimpleNamespace(returncode=0, stdout='diagnostic\n'+json.dumps({'data': {'openTaskId': 't'}}), stderr='')
    monkeypatch.setattr(settings, 'dingtalk_profile', 'test'); c = Dws(runner)
    assert c.send_text('c', 'private', ['u'], 'k') == 't'
    assert '--ai-tag=false' in calls[0][0] and calls[0][0][1:3] == ['--profile', 'test'] and calls[0][1]['env']['DWS_DISABLE_KEYCHAIN'] == '1'
    assert len(list(c.list_messages('c', datetime.now(timezone.utc)))) == 1
    def bad(cmd, **kwargs): return SimpleNamespace(returncode=2, stdout='{"error":{"message":"token invalid"}}', stderr='')
    with pytest.raises(DwsError) as error: Dws(bad).auth_status()
    assert error.value.auth and error.value.code == 2 and '钉钉' in str(error.value)
    def timed(cmd, **kwargs): raise subprocess.TimeoutExpired(cmd, 1)
    with pytest.raises(DwsError, match='超时'): Dws(timed).auth_status()
    # 报错只是带登录类字样：疑似，不直接算失效
    def words(cmd, **kwargs): return SimpleNamespace(returncode=1, stdout='', stderr='no auth scope for this group')
    with pytest.raises(DwsError) as error: Dws(words).my_groups()
    assert not error.value.auth and error.value.suspect and '执行失败' in str(error.value)
    def status(text): return Dws(lambda cmd, **kwargs: SimpleNamespace(returncode=0, stdout=text, stderr='')).auth_status()['logged_in']
    assert status('{"data":{"loggedIn":false}}') is False and status('{"status":"authenticated"}') is True
    assert status('{"status":"ok"}') is None and status('{}') is None


def test_status_api(ding, client):
    st = client.get('/api/send/status').json()['dingtalk']; assert st['enabled'] and st['logged_in']
    assert client.get('/api/dingtalk/chats').json()[0]['cid'] == 'c1'
    assert client.post('/api/dingtalk/chats/c1/sync').json() == {'created': 0}


def test_permissions(ding, client):
    from fastapi.testclient import TestClient
    from app.main import app
    team = client.get('/api/teams').json()[0]['id']
    assert client.post('/api/staff', json={'name': '技术', 'username': 'support', 'password': 'secret-123',
                                            'role': 'support', 'team_id': team}).status_code == 201
    other = TestClient(app)
    assert other.post('/api/auth/login', json={'username': 'support', 'password': 'secret-123'}).status_code == 200
    assert other.get('/api/dingtalk/chats').status_code == 200
    assert other.get('/api/dingtalk/login').status_code == 200
    for url in ['/api/dingtalk/login', '/api/dingtalk/logout', '/api/dingtalk/chats/c1/sync']:
        assert other.post(url).status_code == 403


def test_listener_ready_exit_and_auth(ding, monkeypatch):
    import io
    import threading
    ready = threading.Event(); states = []; submitted = []
    class Stdout:
        def __iter__(self):
            assert ready.wait(2)
            states.append(listener.status()['connected'])
            yield json.dumps(event('first'))
            yield json.dumps(event('second'))
    class Stderr:
        def __iter__(self):
            yield '[event] ready listening'
            ready.set()
    class Proc:
        stdout, stderr = Stdout(), Stderr()
        def wait(self, timeout=None): return 0
        def poll(self): return 0
    monkeypatch.setattr(settings, 'dingtalk_listen', True)
    monkeypatch.setattr(listener.subprocess, 'Popen', lambda *a, **k: Proc())
    def process(fn, obj):
        submitted.append(obj)
        fn(obj)
    monkeypatch.setattr(listener._executor, 'submit', process)
    listener._stop.clear()
    waits = []
    def wait(delay):
        waits.append(delay); listener._stop.set(); return True
    monkeypatch.setattr(listener._stop, 'wait', wait)
    listener._run()
    assert states == [True] and [m['message_id'] for m in submitted] == ['first', 'second']
    assert not listener.status()['connected'] and waits == [5]
    with db.SessionLocal() as s:
        assert len(s.scalars(select(Message).where(Message.external_id.in_(['first', 'second']))).all()) == 2


def test_listener_backoff_resets_after_connect(ding, monkeypatch):
    runs = iter([([], []), ([], []), (['[event] ready'], []), ([], []), ([], [json.dumps(event('x'))]), ([], [])])
    class Proc:
        def __init__(self): self.stderr, self.stdout = next(runs)
        def wait(self, timeout=None): return 0
        def poll(self): return 0
    monkeypatch.setattr(settings, 'dingtalk_listen', True)
    monkeypatch.setattr(listener.subprocess, 'Popen', lambda *a, **k: Proc())
    monkeypatch.setattr(listener._executor, 'submit', lambda fn, obj: None)
    waits = []
    def wait(delay):
        waits.append(delay)
        if len(waits) == 6: listener._stop.set()
        return False
    monkeypatch.setattr(listener._stop, 'wait', wait)
    listener._stop.clear()
    listener._run()
    # 第 3 轮报了就绪、第 5 轮收到事件，之后都从 5 秒重新退避
    assert waits == [5, 15, 5, 15, 5, 15]


def test_auth_words_in_log_are_confirmed(ding, monkeypatch):
    import io
    replies = iter([{'logged_in': True}, DwsError('钉钉命令超时'), {'logged_in': None}, {'logged_in': False}])
    def auth_status():
        reply = next(replies)
        if isinstance(reply, Exception): raise reply
        return reply
    monkeypatch.setattr(listener.client, 'auth_status', auth_status)
    for _ in range(3):  # 复查还登录着、复查超时、认不出字段：都照常收
        monkeypatch.setattr(listener, '_last_auth_check', None); listener._stop.clear()
        listener._stderr(SimpleNamespace(stderr=io.StringIO('token refreshed\n')))
        assert not listener._stop.is_set() and listener.status()['logged_in']
    listener._stderr(SimpleNamespace(stderr=io.StringIO('login expired\n')))  # 一分钟内不重复复查
    assert listener.status()['logged_in']
    monkeypatch.setattr(listener, '_last_auth_check', None)
    listener._stderr(SimpleNamespace(stderr=io.StringIO('login expired\n')))
    st = listener.status()
    assert listener._stop.is_set() and not st['logged_in'] and st['expired'] and '重新登录' in st['detail']


def test_sync_errors_need_confirmed_auth(ding, monkeypatch):
    def broken(): raise DwsError('钉钉命令执行失败：no auth scope', 1, suspect=True)
    monkeypatch.setattr(ding, 'my_groups', broken)
    monkeypatch.setattr(listener.client, 'auth_status', lambda: {'logged_in': True})
    sync.reconcile()
    st = listener.status(); assert st['logged_in'] and not st['expired'] and 'no auth scope' in st['detail']
    monkeypatch.setattr(listener.client, 'auth_status', lambda: {'logged_in': False})
    sync.reconcile()
    st = listener.status(); assert not st['logged_in'] and st['expired']
    monkeypatch.setattr(listener.client, 'auth_status', lambda: pytest.fail('确认失效后等人重新登录，不再自动查'))
    sync.reconcile()
    def exit2(): raise DwsError('钉钉账号登录失效：x', 2, auth=True)
    monkeypatch.setattr(listener, '_state', {**listener._state, 'logged_in': True, 'expired': False})
    monkeypatch.setattr(ding, 'my_groups', exit2)
    sync.reconcile()
    assert listener.status()['expired']


def test_reconcile_retries_start_until_confirmed(ding, monkeypatch):
    monkeypatch.setitem(listener._state, 'logged_in', False)
    monkeypatch.setattr(listener.client, 'auth_status', lambda: {'logged_in': True, 'open_dingtalk_id': 'self', 'user_name': '小易', 'corp_id': 'ours'})
    sync.reconcile()
    assert listener.status()['logged_in']


@pytest.mark.parametrize('raw,sender,internal', [
    ({'source': 'workbench'}, 'x', True), ({}, 'self', True),
    ({'sender_corp_id': 'ours'}, 'x', True), ({'senderCorpId': 'ours'}, 'x', True),
    ({'sender_corp_id': 'client'}, 'x', False),
    ({'corpId': 'ours', 'orgId': 'ours', 'corp_id': 'ours'}, 'x', False),  # 笼统的企业编号不算发言人的
    ({}, 'colleague', True),  # 拿不到发言人组织时看同事名单
    ({'sender_corp_id': 'client'}, 'colleague', True),  # 人工登记的同事优先
    ({}, 'x', False), (None, '', False),  # 判断不了当客户
])
def test_is_internal(ding, raw, sender, internal):
    with db.SessionLocal() as s:
        s.add(ColleagueAccount(channel=Channel.DINGTALK, sender_id='colleague', name='同事')); s.commit()
    colleagues.refresh()
    assert is_internal(raw, sender) is internal


def test_customer_with_only_generic_corp_gets_suggestion(ding, monkeypatch):
    monkeypatch.setattr(ding, 'members', lambda cid: {})
    with db.SessionLocal() as s:
        assert sync.receive(s, event('g1', sender='stranger', corpId='ours'))
        assert len(s.scalars(select(Suggestion)).all()) == 1


def test_self_info_short_keys(ding, monkeypatch):
    from app.channels.dingtalk import login
    assert SyncCursor.__table__.c.value.type.length == 128
    save_self({'open_dingtalk_id': 'id', 'user_name': '名' * 200, 'corp_id': 'ours'})
    assert self_info() == {'open_dingtalk_id': 'id', 'user_name': '名' * 128, 'corp_id': 'ours'}
    monkeypatch.setattr(login.client, 'run', lambda *a, **k: '')
    monkeypatch.setattr(login.listener, 'stop', lambda: None)
    login.logout()
    assert self_info() == {}


def test_login_success_failure(ding, monkeypatch):
    import io
    from app.channels.dingtalk import login
    import app.channels.dingtalk.sync as syncmod
    class Proc:
        def __init__(self, code):
            self.stdout = io.StringIO('请打开 https://example.invalid/device code: ABCD-1234\n')
            self.stderr = io.StringIO('失败原因\n' if code else '')
            self.code = code
        def wait(self, timeout=None): return self.code
    info = {'logged_in': True, 'open_dingtalk_id': 'newself', 'user_name': '新账号', 'corp_id': 'newcorp', 'corp_name': '公司'}
    monkeypatch.setattr(login.client, 'auth_status', lambda: info)
    monkeypatch.setattr(login.client, 'grant_cross_org', lambda: None)
    monkeypatch.setattr(login.listener, 'start', lambda: None)
    monkeypatch.setattr(login.listener, 'stop', lambda: None)
    monkeypatch.setattr(syncmod, 'reconcile', lambda: None)
    monkeypatch.setattr(login.subprocess, 'Popen', lambda *a, **k: Proc(0))
    monkeypatch.setattr(login, '_generation', 1)
    login._state.update(state='waiting', url=None, code=None, error=None)
    login._run(1)
    assert login.status()['state'] == 'done' and login.status()['url'] == 'https://example.invalid/device'
    assert login.status()['code'] == 'ABCD-1234'
    assert self_info()['open_dingtalk_id'] == 'newself'
    monkeypatch.setattr(login.subprocess, 'Popen', lambda *a, **k: Proc(1))
    login._state.update(state='waiting', url=None, code=None, error=None)
    login._run(1)
    assert login.status()['state'] == 'failed' and '失败原因' in login.status()['error']


def test_download_media(ding, monkeypatch):
    from app.channels.dingtalk import media
    from app.ingest import save_message
    monkeypatch.setattr(settings, 'media_extract_enabled', False)
    def download(cid, mid, resource, path):
        assert (cid, mid, resource) == ('c1', 'pic', 'media1')
        path.write_bytes(b'\x89PNGdata')
    monkeypatch.setattr(media.client, 'download', download)
    with db.SessionLocal() as s:
        n = events.normalize(event('pic', msg_type='image', content={'mediaId': 'media1', 'fileName': 'x.png'}), 'event')
        msg, _ = save_message(s, events.to_message_in(n, '群', True, {})); mid = msg.id
    assert media.fetch(mid)
    with db.SessionLocal() as s:
        assert s.get(Message, mid).attachment.source == 'channel'


HINT = ' 注意：如需下载使用dws chat message download-media命令下载'


@pytest.mark.parametrize('text,expected', [
    ('[文件] LICENSE fileId: f1 注意：如需下载使用dws drive download命令下载', ('file', '[文件] LICENSE', {'fileId': 'f1', 'fileName': 'LICENSE'})),
    ('[文件] 巡检 报告(1).md fileId: f2', ('file', '[文件] 巡检 报告(1).md', {'fileId': 'f2', 'fileName': '巡检 报告(1).md'})),
    ('[文件] 截图.PNG fileId: f3', ('image', '[图片]', {'fileId': 'f3', 'fileName': '截图.PNG'})),
    ('[文件] 录屏.mov fileId: f4', ('video', '[视频]', {'fileId': 'f4', 'fileName': '录屏.mov'})),
    ('[图片消息](mediaId=p1)' + HINT, ('image', '[图片]', {'mediaId': 'p1'})),
    ('[视频消息](mediaId=v1)', ('video', '[视频]', {'mediaId': 'v1'})),
    ('[图片消息](mediaId=p1)那个mi是?', ('text', '[图片]那个mi是?', {'mediaId': 'p1'})),
    ('@沈工[图片消息](mediaId=p1)你看看底色' + HINT, ('text', '@沈工[图片]你看看底色', {'mediaId': 'p1'})),
    ('[图片](mediaId=p1)[图片消息](mediaId=p2)两张图', ('text', '[图片][图片]两张图', {'mediaId': 'p1'})),
    ('你是谁？\n[语音消息](mediaId=a1)' + HINT, ('text', '[语音] 你是谁？', {})),
    ('[语音消息](mediaId=a1)', ('audio', '[语音]', {})),
])
def test_parse_text_media(text, expected):
    assert events.parse_text(text) == expected


def test_parse_text_plain():
    assert events.parse_text('普通文字') is None and events.parse_text('接口返回 fileId: 123 怎么用') is None
    n = events.normalize(event(content='[文件] LICENSE fileId: f1 注意：如需下载使用dws drive download命令下载'), 'event')
    assert events.content_of(n) == (MessageType.FILE, '[文件] LICENSE')


def _sync_media(monkeypatch):
    from app.channels.dingtalk import media
    monkeypatch.setattr(settings, 'media_extract_enabled', False)
    monkeypatch.setattr(media, 'submit', media.fetch)
    return media


def test_receive_text_image_and_file(ding, monkeypatch):
    media = _sync_media(monkeypatch)
    got = []
    def download(cid, mid, resource, path):
        got.append((cid, mid, resource)); path.parent.joinpath(resource).write_bytes(b'\x89PNGdata')  # 按资源编号起名
    def download_file(file_id, path):
        raise DwsError('钉钉命令执行失败：出于安全考虑，不支持跨组织访问数据')
    monkeypatch.setattr(media.client, 'download', download); monkeypatch.setattr(media.client, 'download_file', download_file)
    with db.SessionLocal() as s:
        assert sync.receive(s, event('mix', content='@小易[图片消息](mediaId=p1)这个报错怎么办？' + HINT))
        assert sync.receive(s, event('doc', content='[文件] LICENSE fileId: f1 注意：如需下载使用dws drive download命令下载'))
    assert got == [('c1', 'mix', 'p1')]
    with db.SessionLocal() as s:
        mix = s.scalar(select(Message).where(Message.external_id == 'mix'))
        assert (mix.msg_type, mix.content) == (MessageType.TEXT, '@小易[图片]这个报错怎么办？')
        assert mix.attachment.is_image and mix.attachment.filename == '图片.png'
        doc = s.scalar(select(Message).where(Message.external_id == 'doc'))
        assert (doc.msg_type, doc.content, doc.attachment_id) == (MessageType.FILE, '[文件] LICENSE', None)
        assert doc.media_error == media.CROSS_ORG


def test_repair_text_media(ding, monkeypatch):
    from app.ai import worker
    from app.ingest import save_message
    media = _sync_media(monkeypatch)
    monkeypatch.setattr(media.client, 'download', lambda cid, mid, resource, path: path.write_bytes(b'\x89PNGdata'))
    queued = []
    monkeypatch.setattr(worker, 'regenerate', queued.append)
    with db.SessionLocal() as s:
        # 以前存成原文的：类型是文字、内容带着下载编号
        n = events.normalize(event('old', content='[图片消息](mediaId=p1)那个mi是?'), 'event')
        data = events.to_message_in(n, '群', True, {}); data.msg_type, data.content = MessageType.TEXT, '[图片消息](mediaId=p1)那个mi是?'
        old, _ = save_message(s, data)
        s.add(Suggestion(message_id=old.id, status=SuggestionStatus.READY, content='旧建议')); s.commit(); old_id = old.id
        # 工作台自己发出去的文件：原始数据是发送记录、已经挂着附件，只改文字
        n = events.normalize(event('own', sender='self', content='[文件] a.sh fileId: f9 注意：如需下载使用dws drive download命令下载'), 'event')
        data = events.to_message_in(n, '群', True, {}); data.msg_type, data.content = MessageType.TEXT, n['content']
        own, _ = save_message(s, data); own.attachment_id = attachments.save(s, b'echo', 'a.sh', 'upload').id
        own.raw = {'source': 'workbench', 'send_task_id': 'x'}; s.commit(); own_id = own.id
    monkeypatch.setattr(media.client, 'download_file', lambda *a: pytest.fail('已有附件不该再下载'))
    assert media.repair_text_media() == 2 and queued == [old_id]
    assert media.repair_text_media() == 0  # 补过的不再动
    with db.SessionLocal() as s:
        old = s.get(Message, old_id)
        assert old.content == '[图片]那个mi是?' and old.attachment.is_image
        own = s.get(Message, own_id)
        assert (own.msg_type, own.content, own.attachment.filename) == (MessageType.FILE, '[文件] a.sh', 'a.sh')


def test_pagination_and_send_command_details():
    seen = []
    def runner(cmd, **kwargs):
        seen.append(cmd)
        if 'query-send-status' in cmd:
            return SimpleNamespace(returncode=0, stdout='{"data":{"sendStatus":"SUCCESS","openMessageId":"m","openConversationId":"c"}}', stderr='')
        if 'list' in cmd:
            page = len([c for c in seen if 'list' in c])
            data = {'messages': [{'createTime': 1700000000000 + page * 1000}], 'hasMore': page < 2}
            return SimpleNamespace(returncode=0, stdout=json.dumps({'result': data}), stderr='')
        return SimpleNamespace(returncode=0, stdout='{"openTaskId":"t"}', stderr='')
    c = Dws(runner)
    assert len(list(c.list_messages('c', datetime.fromtimestamp(1699999999, timezone.utc)))) == 2
    assert c.send_file('c', '/tmp/a.png', 'k') == 't'
    assert '--msg-type' in seen[-1] and '--ai-tag=false' in seen[-1] and '--idempotency-key' in seen[-1]
    status = c.send_status('t'); assert status['message_id'] == 'm' and status['conversation_id'] == 'c'


def test_api_send_and_recall(ding, client, monkeypatch):
    monkeypatch.setattr(sending, 'kick', sending.send)
    monkeypatch.setattr(sending, 'kick_recall', sending.recall)
    response = client.post('/api/conversations/send', json={'channel': 'dingtalk', 'group_id': 'c1', 'content': '你好'})
    assert response.status_code == 201, response.text
    assert response.json()['agent_label'] == '钉钉账号（小易）'
    task_id = response.json()['id']
    response = client.post(f'/api/send-tasks/{task_id}/recall')
    assert response.status_code == 200, response.text
    with db.SessionLocal() as s:
        import uuid
        assert s.get(SendTask, uuid.UUID(task_id)).recall_status == 'recalled'


def test_poll_only_active_and_group_errors(ding, monkeypatch):
    from datetime import timedelta
    now = datetime.now(timezone.utc)
    calls = []
    with db.SessionLocal() as s:
        s.add(DingTalkChat(cid='old', name='旧群', external=True, in_group=True, joined_at=now - timedelta(days=1)))
        s.add(DingTalkChat(cid='bad', name='故障群', external=True, in_group=True, joined_at=now))
        s.commit()
    def history(cid, since, state=None):
        calls.append(cid)
        if cid == 'bad':
            raise DwsError('钉钉命令失败')
        return iter([])
    monkeypatch.setattr(ding, 'list_messages', history)
    sync.poll()
    assert set(calls) == {'c1', 'bad'}
    with db.SessionLocal() as s:
        assert s.get(DingTalkChat, 'bad').last_error and s.get(DingTalkChat, 'c1').last_synced_at


def test_disabled_does_not_run_dws(client, monkeypatch):
    monkeypatch.setattr(settings, 'dingtalk_enabled', False)
    monkeypatch.setattr(listener.client, 'auth_status', lambda: pytest.fail('关闭时不能执行 dws'))
    listener.start()
    assert client.get('/api/send/status').json()['dingtalk'] is None
    assert client.post('/api/dingtalk/login').status_code == 409


def test_dws_shapes_from_real_samples(monkeypatch):
    """按 12-02 在 demo 上用真实账号采到的结构（只有字段名，值是编的）"""
    calls = []
    groups = {'complete': True, 'count': 4, 'groups': [
        {'conversationId': 'g1', 'name': '客户群', 'memberCount': 9, 'type': 'NORMAL_GROUP'},
        {'conversationId': 'g2', 'name': '内部群', 'memberCount': 3, 'type': 'INTERNAL_GROUP'},
        {'conversationId': 'g3', 'name': '老外部群', 'memberCount': 5, 'type': 'OLD_EXTERNAL_GROUP'},
        {'conversationId': 'g4', 'name': '不知道', 'memberCount': 2, 'type': 'UNKNOWN_TYPE'}], 'hasMore': False}
    members = {'bots': [], 'buckets': {'bots': [], 'users': []}, 'counts': {'total': 2}, 'users': [
        {'memberDingtalkId': 'u1', 'memberGroupNick': '', 'memberNick': '王工', 'nick': '王', 'name': '王某'},
        {'memberDingtalkId': 'u2', 'openDingtalkId': 'DLb-u2', 'memberGroupNick': '小易（售后）', 'memberNick': '小易', 'name': '易', 'role': 'member'}]}
    status = {'success': True, 'authenticated': True, 'token_valid': True, 'corp_id': 'ours', 'corp_name': '公司',
              'user_id': 'staff1', 'user_name': '小易'}
    me = {'result': [{'orgEmployeeModel': {'openDingTalkId': 'open-self', 'userId': 'staff1', 'orgUserName': '小易', 'corpId': 'ours'}}]}
    def runner(cmd, **kwargs):
        calls.append(cmd)
        out = groups if '+my-groups' in cmd else members if '+chat-members-list' in cmd else me if 'get-self' in cmd else status if 'status' in cmd else {}
        return SimpleNamespace(returncode=0, stdout=json.dumps(out), stderr='')
    c = Dws(runner)
    assert {g['cid']: g['external'] for g in c.my_groups()} == {'g1': True, 'g2': False, 'g3': True, 'g4': True}
    assert c.members('g1') == {'u1': {'name': '王工', 'corp_id': None, 'external': None, 'open': False},
                               'DLb-u2': {'name': '小易（售后）', 'corp_id': None, 'external': None, 'open': True}}
    info = c.identity()
    assert info['logged_in'] is True and info['open_dingtalk_id'] == 'open-self' and info['corp_id'] == 'ours'
    c.grant_cross_org()
    assert '--yes' in calls[-1] and 'cross-org' in calls[-1]
    # 查编号失败不影响登录状态
    def no_self(cmd, **kwargs):
        if 'get-self' in cmd: return SimpleNamespace(returncode=1, stdout='', stderr='boom')
        return SimpleNamespace(returncode=0, stdout=json.dumps(status), stderr='')
    info = Dws(no_self).identity()
    assert info['logged_in'] is True and not info.get('open_dingtalk_id')


def test_normalize_nested_event_and_logs_unknown_shape(caplog):
    nested = {'eventType': 'message', 'data': {'msgId': 'n1', 'openConversationId': 'c1', 'senderDingtalkId': 'u1',
              'senderNick': '王工', 'msgType': 'text', 'content': {'text': '你好'}, 'createAt': 1700000000000}}
    n = events.normalize(nested, 'event')
    assert n['message_id'] == 'n1' and n['cid'] == 'c1' and n['sender_id'] == 'u1' and events.content_of(n)[1] == '你好'
    as_string = {'payload': json.dumps({'message': {'messageId': 'n2', 'conversationId': 'c1', 'createTime': 1700000000000}})}
    assert events.normalize(as_string, 'event')['message_id'] == 'n2'
    weird = {'kind': 'heartbeat', 'data': {'seq': 1, 'secret': '不该出现在日志里'}}
    with caplog.at_level('WARNING'):
        assert events.normalize(weird, 'event') is None
        assert events.normalize(weird, 'event') is None
    logged = [r.getMessage() for r in caplog.records if '字段结构' in r.getMessage()]
    assert len(logged) == 1 and 'secret' in logged[0] and '不该出现' not in logged[0]


def test_listen_args_and_events_fallback(monkeypatch):
    monkeypatch.setattr(listener, '_events_ok', True)
    args = listener.listen_args()
    assert '--flatten' not in args and args[args.index('--events') + 1] == 'message'
    monkeypatch.setitem(listener._state, 'connected', False)
    monkeypatch.setitem(listener._state, 'detail', None)
    listener._diagnostics.clear()
    listener._diagnostics.append('● Error: [VALIDATION] --kind all-group 不支持 event recall')
    listener._stop.clear()
    listener._exited(3, False)
    assert '--events' not in listener.listen_args() and '没连上' in listener.status()['detail']


def test_own_messages_recognised_by_nick(ding):
    save_self({'open_dingtalk_id': 'open-self', 'user_name': '小易', 'corp_id': 'ours'})
    assert is_internal({'senderNick': '小易'}, 'member-123')
    assert not is_internal({'senderNick': '王工'}, 'member-456')


def test_mention_by_sender_open_id_not_in_member_list(ding):
    """12-02 实测：成员名单编号是 memberDingtalkId，消息发言人是 openDingTalkId；@ 发过言的人要用后者"""
    from app import mentions
    ding.members = lambda cid: {'member-1': {'name': '黄晓薇', 'corp_id': None, 'open': False},
                                'member-2': {'name': '没说过话', 'corp_id': None, 'open': False},
                                'DLb-open-3': {'name': '有编号', 'corp_id': None, 'open': True}}
    with db.SessionLocal() as s:
        e = event('q1', sender='DLb-open-1'); e['sender'] = '黄晓薇'
        sync.receive(s, e)
    with db.SessionLocal() as s:
        listed = {m.name: m.id for m in mentions.group_members(s, Channel.DINGTALK, 'c1')}
        assert listed == {'黄晓薇': 'DLb-open-1', '没说过话': 'member-2', '有编号': 'DLb-open-3'}
        task = send_queue.enqueue(s, Channel.DINGTALK, 'c1', '@黄晓薇 @有编号 @没说过话 好的', [], '李四', None,
                                  [{'name': '黄晓薇', 'user_id': 'DLb-open-1'}, {'name': '有编号', 'user_id': 'DLb-open-3'},
                                   {'name': '没说过话', 'user_id': 'member-2'}])
        tid = task.id; s.commit()
    sending.send(tid)
    assert ding.calls[-1][2] == '<@DLb-open-1> <@DLb-open-3> @没说过话 好的' and ding.calls[-1][3] == ['DLb-open-1', 'DLb-open-3']
    with db.SessionLocal() as s:
        assert s.get(SendTask, tid).warning == '未能提醒 没说过话'


def _bus_folder(home):
    folder = home / '.dws' / 'events' / 'open' / 'personal_stream' / '5d102e325785b49d'
    folder.mkdir(parents=True)
    (folder / 'bus.lock').write_text('215\n')
    (folder / 'bus.meta').write_text(json.dumps({'source_kind': 'personal_stream', 'bus_pid': 215}))
    (folder / 'bus.log').write_text('bus: idle timeout reached\n')
    return folder


def test_clear_stale_bus_after_container_rebuild(tmp_path, monkeypatch):
    # 12-03 实测：容器重建后登记的 215 在新容器里是 uvicorn 的线程，dws 以为 bus 还活着，监听连失败
    monkeypatch.setattr(settings, 'dingtalk_home', str(tmp_path))
    folder = _bus_folder(tmp_path)
    seen = []
    monkeypatch.setattr(listener, '_is_dws', lambda pid: seen.append(pid) or False)
    assert listener.clear_stale_bus() == [str(folder)]
    assert seen == [215]
    assert sorted(p.name for p in folder.iterdir()) == ['bus.log']
    assert listener.clear_stale_bus() == []


def test_clear_stale_bus_keeps_live_bus(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'dingtalk_home', str(tmp_path))
    folder = _bus_folder(tmp_path)
    monkeypatch.setattr(listener, '_is_dws', lambda pid: pid == 215)
    assert listener.clear_stale_bus() == []
    assert (folder / 'bus.lock').exists() and (folder / 'bus.meta').exists()


def test_is_dws_checks_real_process(tmp_path, monkeypatch):
    import os
    import shutil
    fake = tmp_path / 'dws'
    shutil.copy(shutil.which('sleep'), fake)
    monkeypatch.setattr(settings, 'dingtalk_dws_bin', '/usr/local/bin/dws')
    proc = subprocess.Popen([str(fake), '30'])
    try:
        import time
        deadline = time.monotonic() + 5
        while not listener._is_dws(proc.pid) and time.monotonic() < deadline:
            time.sleep(0.02)  # 刚 fork 出来还没 exec 时 cmdline 还是 python 的
        assert listener._is_dws(proc.pid)
        assert not listener._is_dws(os.getpid())  # 号还在，但不是 dws（就像新容器里的 uvicorn）
    finally:
        proc.kill()
        proc.wait()
    assert not listener._is_dws(proc.pid)  # 进程没了


def test_quote_reply_and_fallback(ding):
    replies = []

    def reply_text(cid, ref, sender, text, ids, key):
        if ref == 'gone':
            raise DwsError('钉钉命令执行失败：消息不存在')
        replies.append((cid, ref, sender, text, ids, key))
        return 'rt1', None
    ding.reply_text = reply_text
    with db.SessionLocal() as s:
        sync.receive(s, event('q1')); sync.receive(s, event('gone'))
        q = s.scalar(select(Message).where(Message.external_id == 'q1'))
        gone = s.scalar(select(Message).where(Message.external_id == 'gone'))
        ok = send_queue.enqueue(s, Channel.DINGTALK, 'c1', '@王工 第一行\n第二行', [], '李四',
                                mentions=[{'name': '王工', 'user_id': 'customer'}], quote=q).id
        fb = send_queue.enqueue(s, Channel.DINGTALK, 'c1', '您好', [], '李四', quote=gone).id
        s.commit()
    sending.send(ok); sending.send(fb)
    # 引用回复按纯文本发：换行不改成 Markdown 的两个空格
    assert replies == [('c1', 'q1', 'customer', '<@customer> 第一行\n第二行', ['customer'], f'{ok}-1')]
    assert ding.calls[-1][2].startswith('「王工：如何处理？」  \n- - -') and ding.calls[-1][4] == f'{fb}-1-q'
    with db.SessionLocal() as s:
        a, b = s.get(SendTask, ok), s.get(SendTask, fb)
        assert a.status == SendStatus.SENT and a.quote_mode == 'native' and a.external_ids == ['sentrt1']
        assert b.status == SendStatus.SENT and b.quote_mode == 'text' and '没能引用' in b.warning
        sent = s.scalar(select(Message).where(Message.external_id == b.external_ids[0]))
        assert sent.content.startswith('「王工：如何处理？」\n')


def test_reply_command_details():
    seen = []

    class Done:
        returncode, stderr, stdout = 0, '', '{"result": {"openTaskId": "t9"}}'
    def runner(cmd, **kw):
        seen.append(cmd)
        return Done()
    assert Dws(runner).reply_text('c1', 'm1', 'u1', '好的', ['u2'], 'k1') == ('t9', None)
    args = seen[0][seen[0].index('chat'):]
    assert args[:3] == ['chat', 'message', 'reply'] and '--ai-tag=false' in args
    for flag, value in (('--group', 'c1'), ('--ref-msg-id', 'm1'), ('--ref-sender', 'u1'), ('--content', '好的'),
                        ('--uuid', 'k1'), ('--at-open-dingtalk-ids', 'u2')):
        assert args[args.index(flag) + 1] == value


def test_open_receive_skips_internal_groups(ding, monkeypatch):
    # 12-04 放开全部群：小易还在公司全员群和「工作通知」会话里，那些不收；名单里点名的内部群照收
    ding.groups += [{'cid': 'staff', 'name': '网易数帆售后', 'external': False, 'member_count': 8},
                    {'cid': 'notice', 'name': '工作通知:网易数帆售后', 'external': True, 'member_count': 3}]
    ding.history['staff'] = [event('s1', conversation_id='staff')]
    ding.history['notice'] = [event('n1', conversation_id='notice')]
    monkeypatch.setattr(settings, 'dingtalk_receive_chats', '')
    with db.SessionLocal() as s:
        sync.discover(s)
        assert not s.scalar(select(Message).where(Message.external_id.in_(['s1', 'n1'])))
        assert not sync.receive(s, event('s2', conversation_id='staff'))
        assert sync.receive(s, event('c9'))  # 客户群照收
        # 群列表里查不到的新群当客户群收
        ding.groups = ding.groups[:1]
        assert sync.receive(s, event('u1', conversation_id='unknown-cid'))
        assert s.get(DingTalkChat, 'unknown-cid').external
        monkeypatch.setattr(settings, 'dingtalk_receive_chats', 'staff')
        assert sync.receive(s, event('s3', conversation_id='staff'))


def test_colleagues_in_dingtalk_by_name(ding, client):
    # 12-04 放开后：钉钉消息里没有企业，同事「BI支持-姜姜」「林涛」（工作台成员）被当成客户出了建议
    from app import colleagues
    assert client.post('/api/staff', json={'name': '林涛', 'username': 'lt', 'password': 'secret-123', 'role': 'support'}).status_code == 201
    colleagues.refresh()
    ding.members = lambda cid: {}
    adapter = channels.ADAPTERS[Channel.DINGTALK]
    with db.SessionLocal() as s:
        assert sync.receive(s, {**event('j1', sender='jiang'), 'sender': 'BI支持-姜姜'})
        assert sync.receive(s, {**event('l1', sender='lintao'), 'sender': '林涛'})
        assert sync.receive(s, {**event('k1', sender='cust'), 'sender': '王工'})
        msgs = {m.external_id: m for m in s.scalars(select(Message).where(Message.external_id.in_(['j1', 'l1', 'k1'])))}
        assert not adapter.is_customer(msgs['j1']) and not adapter.is_customer(msgs['l1']) and adapter.is_customer(msgs['k1'])
        assert {m.external_id for m in s.scalars(select(Message).join(Suggestion, Suggestion.message_id == Message.id))} == {'k1'}
        added = colleagues.auto_mark(s)
        assert sorted((a.name, a.reason) for a in added) == [
            ('BI支持-姜姜', '名字里有「BI支持」'), ('林涛', '和工作台成员「林涛」同名（钉钉看不出发言人公司）')]
    # 同名的客户：标「不是同事」就按客户处理
    assert client.post('/api/colleague-accounts/not-colleague', json={'channel': 'dingtalk', 'sender_id': 'lintao'}).status_code == 200
    with db.SessionLocal() as s:
        assert adapter.is_customer(s.scalar(select(Message).where(Message.external_id == 'l1')))
    # 企业微信不按同名算
    assert colleagues.staff_namesake(Channel.WECOM, '林涛') is None


def test_edit_sent_message(ding, client):
    # 12-04 用户要的「修改」：像钉钉客户端的「重新编辑」，直接改群里那条，不撤回重发
    with db.SessionLocal() as s:
        sync.receive(s, event())
        task = send_queue.enqueue(s, Channel.DINGTALK, 'c1', '@王工 您好\n稍等', [], '李四', None,
                                  [{'name': '王工', 'user_id': 'customer'}])
        tid = task.id; s.commit()
    sending.send(tid)
    out = client.get('/api/conversation', params={'channel': 'dingtalk', 'group_id': 'c1'}).json()['outbox']
    assert [t['can_edit'] for t in out if t['id'] == str(tid)] == [True]

    ding.calls.clear()
    r = client.post(f'/api/send-tasks/{tid}/edit', json={'content': '@王工 您好\n已经处理好了',
                                                        'mentions': [{'name': '王工', 'user_id': 'customer'}]})
    assert r.status_code == 200, r.text
    assert r.json()['edited_by'] == '李四' and r.json()['content'] == '@王工 您好\n已经处理好了' and r.json()['can_edit']
    assert ding.calls == [('edit', 'c1', 'sent1', '<@customer> 您好  \n已经处理好了', ['customer'])]
    with db.SessionLocal() as s:
        msg = s.scalar(select(Message).where(Message.external_id == 'sent1'))
        assert msg.content == '@王工 您好\n已经处理好了' and msg.raw['edited_by'] == '李四'
        assert send_queue.landed(s, [s.get(SendTask, tid)])[tid].complete

    # 钉钉没改成：原样不动，报原因
    ding.fail = 'edit'
    r = client.post(f'/api/send-tasks/{tid}/edit', json={'content': '再改一次'})
    assert r.status_code == 409 and '没改成' in r.json()['detail']
    with db.SessionLocal() as s:
        assert s.get(SendTask, tid).content == '@王工 您好\n已经处理好了'
    ding.fail = None
    # 「@名字」被删掉了却还带着 @ 的人：报错
    r = client.post(f'/api/send-tasks/{tid}/edit', json={'content': '好的', 'mentions': [{'name': '王工', 'user_id': 'customer'}]})
    assert r.status_code == 422
    # 引用回复（钉钉按纯文本发）和撤回过的改不了
    with db.SessionLocal() as s:
        task = s.get(SendTask, tid); task.quote_mode = 'native'; s.commit()
        assert sending.edit_block(task) and '引用' in sending.edit_block(task)
        task.quote_mode, task.recall_status = None, 'recalled'; s.commit()
    r = client.post(f'/api/send-tasks/{tid}/edit', json={'content': '再改'})
    assert r.status_code == 409 and '撤回' in r.json()['detail']


def _ago(minutes):
    return int((datetime.now(timezone.utc).timestamp() - minutes * 60) * 1000)


def _recalled(s, mid):
    return s.scalar(select(Message).where(Message.external_id == mid)).recalled_at is not None


def test_recall_found_when_missing_from_list(ding):
    """钉钉消息列表直接拿掉撤回了的消息：库里有、列表里没有的标已撤回，不再生成建议；刚进来的不判。"""
    from datetime import timedelta
    with db.SessionLocal() as s:
        for mid, minutes, sender in (('keep', 10, 'self'), ('gone', 9, 'customer')):
            assert sync.receive(s, event(mid, sender=sender, create_time=_ago(minutes)))
        gone = s.scalar(select(Message).where(Message.external_id == 'gone'))
        assert s.scalar(select(Suggestion).where(Suggestion.message_id == gone.id))
        ding.history['c1'] = [event('keep', sender='self', create_time=_ago(10))]
        sync.sync_chat(s, 'c1', datetime.now(timezone.utc) - timedelta(minutes=30))
        assert not _recalled(s, 'keep') and _recalled(s, 'gone')
        sug = s.scalar(select(Suggestion).where(Suggestion.message_id == gone.id))
        s.refresh(sug)
        assert sug.status == SuggestionStatus.DISMISSED and sug.auto_dismissed  # 撤回了：不再留在待回复
        # 刚进来的消息列表里可能还没有：这轮不判
        assert sync.receive(s, event('fresh', sender='internal', create_time=_ago(0.2)))
        sync.sync_chat(s, 'c1', datetime.now(timezone.utc) - timedelta(minutes=30))
        assert not _recalled(s, 'fresh')


def test_recall_only_judged_where_list_complete(ding):
    from datetime import timedelta
    with db.SessionLocal() as s:
        for mid, minutes in (('a', 20), ('b', 15), ('c', 5)):
            sync.receive(s, event(mid, create_time=_ago(minutes)))
        since = datetime.now(timezone.utc) - timedelta(minutes=30)
        # 没拉全（还有下一页没拿到）：只判到拿到的最后一条之前
        ding.history['c1'] = [event('b', create_time=_ago(15))]
        ding.complete, ding.last = False, datetime.now(timezone.utc) - timedelta(minutes=15)
        sync.sync_chat(s, 'c1', since)
        assert _recalled(s, 'a') and not _recalled(s, 'b') and not _recalled(s, 'c')
        # 一页都没拿到又没拉全：什么都不判
        ding.history['c1'], ding.last = [], None
        sync.sync_chat(s, 'c1', since)
        assert not _recalled(s, 'c')


def test_recall_skips_mass_mismatch_and_before_account_switch(ding):
    from datetime import timedelta
    with db.SessionLocal() as s:
        for i in range(8):
            sync.receive(s, event(f'm{i}', create_time=_ago(20 - i)))
        ding.history['c1'] = []
        sync.sync_chat(s, 'c1', datetime.now(timezone.utc) - timedelta(minutes=30))
        assert not any(_recalled(s, f'm{i}') for i in range(8))  # 一下对不上 8 条：不像撤回，不标
        # 换了登录号：之前收的消息不拿来比
        save_self({'open_dingtalk_id': 'new-account', 'user_name': '小易', 'corp_id': 'ours'})
        sync.receive(s, event('after', create_time=_ago(-0.1)))
        s.get(SyncCursor, 'dingtalk_self_since').value = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        s.commit()
        ding.history['c1'] = [event(f'm{i}', create_time=_ago(20 - i)) for i in range(7)]
        sync.sync_chat(s, 'c1', datetime.now(timezone.utc) - timedelta(minutes=30))
        assert not _recalled(s, 'm7')
        save_self({'open_dingtalk_id': 'new-account', 'user_name': '小易', 'corp_id': 'ours'})  # 同一个号再存：时间不动
        assert s.get(SyncCursor, 'dingtalk_self_since').value < datetime.now(timezone.utc).isoformat()


def test_poll_and_reconcile_look_back_for_recalls(ding):
    from datetime import timedelta
    with db.SessionLocal() as s:
        sync.receive(s, event('m1', create_time=_ago(1)))
    sync.poll()
    _, since = ding.listed[-1]
    assert abs((datetime.now(timezone.utc) - since).total_seconds() - 30 * 60) < 60  # 有人说话的群每分钟回看 30 分钟
    sync._sync_groups(True)
    _, since = ding.listed[-1]
    assert abs((datetime.now(timezone.utc) - since).total_seconds() - 24 * 3600) < 60  # 对账回看 24 小时


def test_dws_list_reports_whether_complete():
    pages = [{'messages': [{'createTime': 1700000001000}], 'hasMore': True}, {'messages': [], 'hasMore': True}]
    def runner(cmd, **kwargs):
        return SimpleNamespace(returncode=0, stdout=json.dumps({'result': pages.pop(0)}), stderr='')
    state = {}
    assert len(list(Dws(runner).list_messages('c', datetime.fromtimestamp(1700000000, timezone.utc), state=state))) == 1
    assert state['complete'] is False and state['last'] == datetime.fromtimestamp(1700000001, timezone.utc)
    pages = [{'messages': [{'createTime': 1700000001000}], 'hasMore': False}]
    state = {}
    list(Dws(runner).list_messages('c', datetime.fromtimestamp(1700000000, timezone.utc), state=state))
    assert state['complete'] is True


def test_recall_check_cli_lists_without_marking(ding, capsys):
    from app.channels.dingtalk import recall_check
    with db.SessionLocal() as s:
        sync.receive(s, event('keep', sender='self', create_time=_ago(10)))
        sync.receive(s, event('gone', create_time=_ago(9)))
    ding.history['c1'] = [event('keep', sender='self', create_time=_ago(10))]
    recall_check.main(['--hours', '1'])
    out = capsys.readouterr().out
    assert '客户群' in out and '列表里没有的 1 条' in out and '如何处理' in out
    with db.SessionLocal() as s:
        assert not _recalled(s, 'gone')
    recall_check.main(['--hours', '1', '--apply'])
    with db.SessionLocal() as s:
        assert _recalled(s, 'gone')


def test_recall_not_judged_when_list_has_unidentified_rows(ding):
    from datetime import timedelta
    with db.SessionLocal() as s:
        sync.receive(s, event('gone', create_time=_ago(9)))
        ding.history['c1'] = [{'createTime': _ago(8), 'content': '没有编号'}]
        sync.sync_chat(s, 'c1', datetime.now(timezone.utc) - timedelta(minutes=30))
        assert not _recalled(s, 'gone')


def test_customer_quote_shown_like_wecom(ding):
    """客户在钉钉里引用回复：工作台聊天记录里显示被引用的话（12-07 泡泡反馈群姜瑜反馈，之前只存了回复本身）。"""
    from app import quotes
    with db.SessionLocal() as s:
        assert sync.receive(s, event('q0', sender='internal', content='新建的数据表格拖入的字段预览后也有这个问题吗?'))
        # 事件（下划线格式）：被引用人名字取工作台里那条的发送人（群昵称），引用原文里 @ 的编号认得出的换成名字
        quoted = {'message_id': 'q0', 'conversation_id': 'c1', 'sender': '姜姜', 'sender_open_dingtalk_id': 'internal',
                  'content': '新建的数据表格拖入的字段预览后也有这个问题吗?', 'create_time': 1}
        assert sync.receive(s, event('r1', content='@BI支持-姜姜 请问这个能解决吗', quoted_message=quoted))
        msg = s.scalar(select(Message).where(Message.external_id == 'r1'))
        assert quotes.split_quote(msg.content) == ('同事', '新建的数据表格拖入的字段预览后也有这个问题吗?', '@BI支持-姜姜 请问这个能解决吗')
        assert quotes.own_text(msg.content) == '@BI支持-姜姜 请问这个能解决吗'
        # 历史消息（驼峰格式）、被引用的是图片、工作台没收过那条：用引用里给的名字
        h = {'openMessageId': 'r2', 'openConversationId': 'c1', 'senderOpenDingTalkId': 'customer', 'sender': '客户',
             'content': '这个图里的报错', 'createTime': event()['create_time'],
             'quotedMessage': {'openMessageId': 'old', 'sender': '老李', 'senderOpenDingTalkId': 'x9',
                               'content': '[图片](mediaId=abc)', 'createTime': '1'}}
        assert sync.receive(s, h, 'history')
        msg = s.scalar(select(Message).where(Message.external_id == 'r2'))
        assert quotes.split_quote(msg.content) == ('老李', '[图片]', '这个图里的报错')
        assert events.with_quote('好的', {'id': '', 'sender_id': '', 'sender': '甲：乙「丙」', 'text': '@123456 看下'},
                                 members={'123456': {'name': '王工'}}) == f'「甲 乙 丙：@王工 看下」\n{quotes.DIVIDER}\n好的'
        # 之前收的只存了回复：补一次，已补过的不重复
        msg.content = '这个图里的报错'
        s.commit()
        assert sync.backfill_quotes(s) == 1 and sync.backfill_quotes(s) == 0
        assert quotes.split_quote(s.scalar(select(Message).where(Message.external_id == 'r2')).content)[1] == '[图片]'


def test_customer_quote_of_image_points_at_that_message(ding, client):
    """泡泡 #89 宋奔：客户引用我方发的图片，引用块原来只有「小易：[图片]」。钉钉给了被引用那条的消息号，
    会话页按它对上工作台里那条，带上它的图片；没收过那条的不给。"""
    from app.models import Attachment, MessageType
    with db.SessionLocal() as s:
        assert sync.receive(s, event('img', sender='self', create_time=_ago(60 * 24 * 3), content='截图'))
        pic = s.scalar(select(Message).where(Message.external_id == 'img'))
        att = Attachment(filename='a.png', mime='image/png', size=3, sha256='0' * 64, source='channel')
        s.add(att)
        s.flush()
        pic.msg_type, pic.content, pic.attachment_id = MessageType.IMAGE, '[图片]', att.id
        s.commit()
        pic_id, att_id = str(pic.id), str(att.id)
        h = {'openMessageId': 'r9', 'openConversationId': 'c1', 'senderOpenDingTalkId': 'customer', 'sender': '客户',
             'content': '@小易 这个还是有问题', 'createTime': event()['create_time'],
             'quotedMessage': {'openMessageId': 'img', 'sender': '小易', 'senderOpenDingTalkId': 'self',
                               'content': '[图片](mediaId=abc)', 'createTime': '1'}}
        assert sync.receive(s, h, 'history')
        h2 = {**h, 'openMessageId': 'r10', 'quotedMessage': {**h['quotedMessage'], 'openMessageId': 'gone'}}
        assert sync.receive(s, h2, 'history')
    items = {i['message']['external_id']: i['message'] for i in
             client.get('/api/conversation', params={'channel': 'dingtalk', 'group_id': 'c1'}).json()['items']}
    assert items['r9']['quoted_id'] == pic_id and items['r9']['quoted_attachment']['id'] == att_id
    assert items['r10']['quoted_id'] is None and items['r10']['quoted_attachment'] is None
    assert items['img']['quoted_id'] is None


@pytest.mark.parametrize('raw,expected', [
    ({'reactions': {'counts': [{'emoji': '👌', 'count': 1}], 'details': [{'emoji': '👌', 'replyUsers': ['张莹']}]}},
     [{'emoji': '👌', 'users': ['张莹'], 'count': 1}]),
    ({'emotionReplyList': [{'emoji': '赞', 'replyUsers': [{'name': '王工'}, {'nick': '李工'}]}]},
     [{'emoji': '赞', 'users': ['王工', '李工'], 'count': 2}]),
    # 只有人数、没给名字；同一个表情在两处都写了只算一个
    ({'reactions': json.dumps({'counts': [{'emoji': '👍', 'count': 3}]}),
      'emotionReplyList': [{'emoji': '👍', 'replyUsers': ['王工']}]}, [{'emoji': '👍', 'users': ['王工'], 'count': 3}]),
    ({'reactions': {'counts': [], 'details': []}, 'emotionReplyList': []}, []),
    ({'reactions': {'counts': [{'emoji': '👌', 'count': 0}]}}, []),  # 点了又取消
    ({}, []), ({'reactions': None}, []), ({'reactions': {'count': 2}}, []),
])
def test_reactions_of(raw, expected):
    assert events.reactions_of(event(**raw)) == expected


def test_reactions_shown_only_not_counted_as_reply(ding, client):
    """钉钉里客户对消息点的表情回应：拉列表时记到那条消息上显示，聊天记录页刷新；不入库成新消息、不开会话、不动建议。"""
    from datetime import timedelta
    from app.api.conversations import _group_version
    with db.SessionLocal() as s:
        assert sync.receive(s, event('ours', sender='self', create_time=_ago(10), content='已经处理好了'))
        sugs = len(s.scalars(select(Suggestion)).all())
        messages = len(s.scalars(select(Message)).all())
        before = _group_version(s, Channel.DINGTALK, 'c1')
        liked = {'reactions': {'counts': [{'emoji': '👌', 'count': 1}], 'details': [{'emoji': '👌', 'replyUsers': ['张莹']}]}}
        ding.history['c1'] = [event('ours', sender='self', create_time=_ago(10), content='已经处理好了', **liked)]
        since = datetime.now(timezone.utc) - timedelta(minutes=30)
        sync.sync_chat(s, 'c1', since)
        msg = s.scalar(select(Message).where(Message.external_id == 'ours'))
        assert msg.reactions == [{'emoji': '👌', 'users': ['张莹'], 'count': 1}] and msg.reactions_at
        assert len(s.scalars(select(Message)).all()) == messages and len(s.scalars(select(Suggestion)).all()) == sugs
        shown = _group_version(s, Channel.DINGTALK, 'c1')
        assert shown != before
        sync.sync_chat(s, 'c1', since)  # 没变化：不改、页面不刷新
        assert _group_version(s, Channel.DINGTALK, 'c1') == shown
    items = client.get('/api/conversation', params={'channel': 'dingtalk', 'group_id': 'c1'}).json()['items']
    assert [i['message']['reactions'] for i in items if i['message']['content'] == '已经处理好了'] == [
        [{'emoji': '👌', 'users': ['张莹'], 'count': 1}]]
    with db.SessionLocal() as s:  # 取消了：去掉
        ding.history['c1'] = [event('ours', sender='self', create_time=_ago(10), content='已经处理好了')]
        sync.sync_chat(s, 'c1', datetime.now(timezone.utc) - timedelta(minutes=30))
        assert s.scalar(select(Message).where(Message.external_id == 'ours')).reactions is None


def test_reactions_on_new_message_from_list(ding):
    from datetime import timedelta
    with db.SessionLocal() as s:
        ding.history['c1'] = [event('new', create_time=_ago(5), emotionReplyList=[{'emoji': '赞', 'replyUsers': ['王工']}])]
        assert sync.sync_chat(s, 'c1', datetime.now(timezone.utc) - timedelta(minutes=30)) == 1
        assert s.scalar(select(Message).where(Message.external_id == 'new')).reactions == [
            {'emoji': '赞', 'users': ['王工'], 'count': 1}]
