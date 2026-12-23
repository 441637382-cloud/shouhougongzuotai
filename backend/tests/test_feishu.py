import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select

from app import attachments, channels, db, quotes, send_queue
from app.channels.feishu import events, listener, sync
from app.channels.feishu.client import FeishuClient
from app.channels.feishu.directory import Directory
from app.config import settings
from app.models import Channel, FeishuChat, Message, SendStatus, SendTask, Suggestion, SuggestionStatus


@pytest.fixture(autouse=True)
def fresh_aliases():
    # 管理员填的真名缓存在内存里：每个测试都从空库重读
    from app.channels.feishu import names
    names._cache = (float('-inf'), {})
    yield
    names._cache = (float('-inf'), {})


class DirectoryFake:
    def __init__(self):
        self.name = '客户群'
    def chat(self, chat_id):
        return self.name, True
    def members(self, chat_id, member=None):
        return {'ou_a': '王工'}
    def invalidate(self, chat_id):
        pass


def event(message_id='om_1', kind='text', body=None, sender_type='user', tenant='other', chat_type='group'):
    return {'header': {'tenant_key': 'ours', 'token': 'secret'}, 'event': {'sender': {
        'sender_id': {'open_id': 'ou_a'}, 'sender_type': sender_type, 'tenant_key': tenant},
        'message': {'message_id': message_id, 'chat_id': 'oc_1', 'chat_type': chat_type,
                    'create_time': str(int(datetime.now(timezone.utc).timestamp() * 1000)),
                    'message_type': kind, 'content': json.dumps(body or {'text': '如何处理？'}, ensure_ascii=False)}}}


def test_parse_types():
    d = DirectoryFake()
    e = event(body={'text': '@_user_1 你好'})
    e['event']['message']['mentions'] = [{'key': '@_user_1', 'name': '王工'}]
    msg = events.to_message_in(e, d)
    assert msg.content == '@王工 你好' and 'token' not in msg.raw['header']
    for kind, body, text in [('post', {'title': '标题', 'content': [[{'tag': 'text', 'text': '正文'}, {'tag': 'img'}]]}, '标题\n正文[图片]'),
                             ('post', {'zh_cn': {'title': '题', 'content': [[{'tag': 'at', 'user_name': '甲'}]]}}, '题\n@甲'),
                             ('image', {'image_key': 'x'}, '[图片]'), ('file', {'file_name': 'a.pdf'}, '[文件] a.pdf'),
                             ('media', {'file_name': 'a.mp4'}, '[视频] a.mp4'),
                             ('interactive', {'header': {'title': {'content': '标题'}}}, '[卡片] 标题'),
                             # 12-11 #28：视频会议、日程等原来都显示「[其他消息]」
                             ('video_chat', {'topic': '长鑫周会', 'start_time': '1796970600000'}, '[视频会议] 长鑫周会，12-11 14:30'),
                             ('video_chat', {'topic': '进行中', 'start_time': '1796970600000', 'end_time': None}, '[视频会议] 进行中，12-11 14:30'),
                             ('video_chat', {}, '[视频会议]'),
                             ('share_calendar_event', {'summary': '报表评审', 'start_time': '1796961600000', 'end_time': '1796965200000'},
                              '[日程] 报表评审，12-11 12:00–13:00'),
                             ('calendar', {'summary': '跨天', 'start_time': '1796961600', 'end_time': '1797048000'},
                              '[日程] 跨天，12-11 12:00 – 12-12 12:00'),
                             ('location', {'name': '长鑫存储'}, '[位置] 长鑫存储'),
                             ('todo', {'summary': {'title': '', 'content': [[{'tag': 'text', 'text': '补日志'}]]}, 'due_time': 'x'}, '[任务] 补日志'),
                             ('vote', {'topic': '升级时间', 'options': ['周六', '周日']}, '[投票] 升级时间（周六／周日）'),
                             ('hongbao', {}, '[红包]'),
                             ('unknown', {}, '[其他消息]')]:
        assert events.to_message_in(event(kind=kind, body=body), d).content == text
    assert events.to_message_in(event(chat_type='p2p'), d) is None
    assert events.to_message_in(event(kind='system', body={'template': '{from_user} 邀请 {to_chatters} 加入了群聊'}), d) is None


def test_customer_ingest_dedupe_and_recall(client, monkeypatch):
    monkeypatch.setattr(sync, 'directory', DirectoryFake())
    with db.SessionLocal() as session:
        assert sync.receive(session, event())
        assert not sync.receive(session, event())
        assert session.scalar(select(Suggestion)) is not None
        sync.recall_event(session, 'om_1')
        assert session.scalar(select(Message).where(Message.external_id == 'om_1')).recalled_at
        sug = session.scalar(select(Suggestion))
        assert sug.status == SuggestionStatus.DISMISSED and sug.auto_dismissed  # 客户撤回了：不留在待回复
        # 我方（本企业的人、机器人）的发言入库，不生成建议
        assert sync.receive(session, event('om_2', tenant='ours'))
        assert sync.receive(session, event('om_3', sender_type='app'))
        assert len(session.scalars(select(Suggestion)).all()) == 1



def test_customer_quote_reply_shows_quoted_message(client, monkeypatch):
    monkeypatch.setattr(sync, 'directory', DirectoryFake())
    with db.SessionLocal() as session:
        assert sync.receive(session, event('om_q1', body={'text': '报表打不开'}))
        reply = event('om_q2', body={'text': '还是不行'})
        reply['event']['message']['parent_id'] = 'om_q1'
        assert sync.receive(session, reply)
        old = event('om_q3', body={'text': '早先那条'})
        old['event']['message']['parent_id'] = 'om_never_seen'
        assert sync.receive(session, old)
        got = {m.external_id: m.content for m in session.scalars(select(Message))}
        quoted = session.scalar(select(Message).where(Message.external_id == 'om_q1'))
        group_id, quoted_id = quoted.group_id, str(quoted.id)
    assert quotes.split_quote(got['om_q2']) == ('王工', '报表打不开', '还是不行')
    assert got['om_q3'] == '早先那条'
    # 会话页知道引用的是哪一条（泡泡 #89），点了直接跳过去
    items = {i['message']['external_id']: i['message'] for i in
             client.get('/api/conversation', params={'channel': 'feishu', 'group_id': group_id}).json()['items']}
    assert items['om_q2']['quoted_id'] == quoted_id and items['om_q2']['quoted_attachment'] is None
    assert items['om_q3']['quoted_id'] is None


def test_token_refresh_and_pagination():
    calls = []
    def handler(request):
        calls.append(request.url.path)
        if request.url.path.endswith('/internal'):
            return httpx.Response(200, json={'code': 0, 'tenant_access_token': 't' + str(calls.count(request.url.path)), 'expire': 7200})
        if request.headers['authorization'] == 'Bearer t1':
            return httpx.Response(200, json={'code': 99991663, 'msg': 'expired'})
        if 'page_token' not in request.url.params:
            return httpx.Response(200, json={'code': 0, 'data': {'items': [{'member_id': 'ou_1', 'name': '甲'}], 'has_more': True, 'page_token': 'next'}})
        return httpx.Response(200, json={'code': 0, 'data': {'items': [{'member_id': 'ou_2', 'name': '乙'}]}})
    c = FeishuClient('app', 'secret', 'https://test.invalid', httpx.MockTransport(handler))
    assert c.chat_members('oc') == {'ou_1': '甲', 'ou_2': '乙'}
    assert calls.count('/open-apis/auth/v3/tenant_access_token/internal') == 2


class FakeClient:
    def __init__(self):
        self.sent = []
        self.failure = None
        self.recall_failure = None
        self.items = []
    def token(self): return 'token'
    def bot_info(self): return {'app_name': '小助理', 'open_id': 'ou_bot'}
    def upload_image(self, data, name): return 'image_key'
    def upload_file(self, data, name): return 'file_key'
    def send(self, chat, kind, body, uuid):
        if len(self.sent) + 1 == self.failure: raise ValueError('模拟发送失败')
        self.sent.append((kind, body, uuid))
        return 'om_sent' + str(len(self.sent))
    def recall(self, message_id):
        if message_id == self.recall_failure: raise ValueError('模拟撤回失败')
    def list_messages(self, *args): return iter(self.items)


@pytest.fixture
def feishu(client, monkeypatch, tmp_path):
    import app.channels.feishu.client as clientmod
    fake = FakeClient()
    monkeypatch.setattr(settings, 'feishu_app_id', 'test')
    monkeypatch.setattr(settings, 'feishu_app_secret', 'test')
    monkeypatch.setattr(settings, 'attachment_dir', str(tmp_path))
    monkeypatch.setattr(clientmod, 'get_client', lambda app_id=None: fake)
    monkeypatch.setattr(clientmod, 'client_for_chat', lambda chat_id: fake)
    directory = DirectoryFake()
    monkeypatch.setattr(sync, 'directory', directory)
    import app.channels.feishu.directory as directorymod
    monkeypatch.setattr(directorymod, 'directory', directory)
    monkeypatch.setitem(listener._state, 'bot_open_id', 'ou_bot')
    monkeypatch.setitem(listener._state, 'bot_name', '小助理')
    with db.SessionLocal() as session:
        session.add(FeishuChat(chat_id='oc_1', name='客户群', external=True, bot_in=True))
        session.commit()
    return fake


def test_send_landed_recall(feishu):
    with db.SessionLocal() as s:
        image = attachments.save(s, b'\x89PNGdata', 'a.png', 'upload')
        file = attachments.save(s, b'file', 'a.pdf', 'upload')
        task = send_queue.enqueue(s, Channel.FEISHU, 'oc_1', '@王工 您好', [image.id, file.id], '李四',
                                  mentions=[{'name': '王工', 'user_id': 'ou_a'}])
        task_id = task.id
        s.commit()
    send_queue._send_feishu(task_id)
    assert [x[0] for x in feishu.sent] == ['text', 'image', 'file']
    assert feishu.sent[0][1]['text'] == '<at user_id="ou_a">王工</at> 您好'
    with db.SessionLocal() as s:
        task = s.get(SendTask, task_id)
        assert task.status == SendStatus.SENT and len(task.external_ids) == 3
        assert send_queue.landed(s, [task])[task.id].complete
        task.recall_status = 'recalling'
        s.commit()
    send_queue._recall_feishu(task_id)
    with db.SessionLocal() as s:
        task = s.get(SendTask, task_id)
        assert task.recall_status == 'recalled'
        assert all(m.recalled_at for m in send_queue.landed(s, [task])[task.id].messages)


def test_files_over_feishu_limit_rejected_before_queue(feishu, client, monkeypatch):
    # 飞书开放平台：文件最多 30MB、图片最多 10MB。超了在建任务前就说清楚，不等飞书接口报错
    monkeypatch.setattr(attachments, 'MB', 1)
    with db.SessionLocal() as s:
        big = attachments.save(s, b'x' * 31, '用户手册.docx', 'upload', limit=100)
        ok = attachments.save(s, b'x' * 30, '说明.pdf', 'upload', limit=100)
        pic = attachments.save(s, b'\x89PNG' + b'x' * 7, 'a.png', 'upload', limit=100)
        s.commit()
        ids = {'big': str(big.id), 'ok': str(ok.id), 'pic': str(pic.id)}
        with pytest.raises(send_queue.SendRejected, match='最多只能发 30MB 的文件'):
            send_queue.enqueue(s, Channel.FEISHU, 'oc_1', '', [big.id], '李四')
        with pytest.raises(send_queue.SendRejected, match='最多只能发 10MB 的图片'):
            send_queue.enqueue(s, Channel.FEISHU, 'oc_1', '', [pic.id], '李四')
        assert send_queue.enqueue(s, Channel.FEISHU, 'oc_1', '', [ok.id], '李四')
        s.rollback()
    monkeypatch.setattr(send_queue, 'kick_feishu', lambda *a: None)
    r = client.post('/api/conversations/send', json={'channel': 'feishu', 'group_id': 'oc_1', 'content': '手册',
                                                     'attachment_ids': [ids['big']]})
    assert r.status_code == 409, r.text
    assert r.json()['detail'].startswith('「用户手册.docx」有 31.0MB，飞书群里最多只能发 30MB 的文件')
    # 企业微信不受飞书的上限影响
    assert attachments.send_limit_problem(Channel.WECOM, 'a.docx', 10**9, False) is None


def test_failure_allowlist_and_partial_recall(feishu, monkeypatch):
    with db.SessionLocal() as s:
        monkeypatch.setattr(settings, 'feishu_send_allow_chats', 'oc_other')
        with pytest.raises(send_queue.SendRejected, match='测试群'):
            send_queue.enqueue(s, Channel.FEISHU, 'oc_1', 'hello', [], '李四')
        monkeypatch.setattr(settings, 'feishu_send_allow_chats', '')
        chat = s.get(FeishuChat, 'oc_1'); chat.bot_in = False; s.commit()
        with pytest.raises(send_queue.SendRejected, match='不在这个群'):
            send_queue.enqueue(s, Channel.FEISHU, 'oc_1', 'hello', [], '李四')
        chat.bot_in = True
        image = attachments.save(s, b'\x89PNGdata', 'a.png', 'upload')
        task = send_queue.enqueue(s, Channel.FEISHU, 'oc_1', 'hello', [image.id], '李四')
        tid = task.id; s.commit()
    feishu.failure = 2
    send_queue._send_feishu(tid)
    with db.SessionLocal() as s:
        task = s.get(SendTask, tid)
        assert task.status == SendStatus.FAILED and '没发出' in task.error and len(task.external_ids) == 1


@pytest.mark.parametrize('text,failed_at', [('请查收', 2), ('请查收', 3), ('', 2)])
def test_resend_only_unsent_feishu_parts(feishu, text, failed_at):
    with db.SessionLocal() as s:
        image = attachments.save(s, b'\x89PNGdata', 'a.png', 'upload')
        file = attachments.save(s, b'file', 'a.pdf', 'upload')
        tid = send_queue.enqueue(s, Channel.FEISHU, 'oc_1', text, [image.id, file.id], '李四').id
        s.commit()
    feishu.failure = failed_at
    send_queue._send_feishu(tid)
    feishu.failure = None
    with db.SessionLocal() as s:
        task = s.get(SendTask, tid)
        assert task.status == SendStatus.FAILED
        retry = send_queue.resend_task(s, task, '李四')
        s.commit()
    send_queue._send_feishu(retry.id)
    assert [x[0] for x in feishu.sent] == (['text'] if text else []) + ['image', 'file']
    with db.SessionLocal() as s:
        assert s.get(SendTask, retry.id).status == SendStatus.SENT


def test_two_resends_from_same_failure_create_one_task(feishu):
    with db.SessionLocal() as first, db.SessionLocal() as second:
        task = send_queue.enqueue(first, Channel.FEISHU, 'oc_1', '请查收', [], '李四')
        task.status = SendStatus.FAILED
        first.commit()
        # 两次点击拿到的是同一份失败记录。
        stale = second.get(SendTask, task.id)
        new = send_queue.resend_task(first, task, '李四')
        first.commit()
        with pytest.raises(send_queue.ReportConflict):
            send_queue.resend_task(second, stale, '李四')
        second.rollback()
        assert set(first.scalars(select(SendTask.id))) == {task.id, new.id}


def test_sync_and_api(feishu, client):
    with db.SessionLocal() as s:
        assert sync.receive(s, event())
        feishu.items = [{'message_id': 'om_1', 'create_time': str(int(datetime.now(timezone.utc).timestamp() * 1000)),
                         'msg_type': 'text', 'body': {'content': '{"text":"hello"}'}, 'sender': {'id': 'ou_a', 'sender_type': 'user'}}]
        assert sync.sync_chat(s, 'oc_1') == 0
    assert client.get('/api/send/status').json()['feishu']['enabled']
    assert client.get('/api/feishu/chats').json()[0]['message_count'] == 1


def test_join_backfill_rename(feishu, monkeypatch):
    d = DirectoryFake()
    monkeypatch.setattr(sync, 'directory', d)
    feishu.items = [{'message_id': 'om_history', 'create_time': str(int((datetime.now(timezone.utc) - timedelta(hours=3)).timestamp() * 1000)),
                     'msg_type': 'text', 'body': {'content': '{"text":"历史问题"}'},
                     'sender': {'id': 'ou_a', 'sender_type': 'user', 'tenant_key': 'other'}}]
    sync.handle_event('im.chat.member.bot.added_v1', {'event': {'chat_id': 'oc_2'}})
    with db.SessionLocal() as s:
        assert s.get(FeishuChat, 'oc_2').bot_in
        assert s.scalar(select(Message).where(Message.external_id == 'om_history')).group_name == '客户群'
    d.name = '改名后的群'
    sync.handle_event('im.chat.updated_v1', {'event': {'chat_id': 'oc_2'}})
    e = event('om_new'); e['event']['message']['chat_id'] = 'oc_2'
    sync.handle_event('im.message.receive_v1', e)
    with db.SessionLocal() as s:
        assert s.get(FeishuChat, 'oc_2').name == '改名后的群'
        assert s.scalar(select(Message).where(Message.external_id == 'om_new')).group_name == '改名后的群'


def test_colleague_is_internal(feishu):
    from app import colleagues
    from app.models import ColleagueAccount
    with db.SessionLocal() as s:
        s.add(ColleagueAccount(channel=Channel.FEISHU, sender_id='ou_a', name='同事'))
        s.commit()
    colleagues.refresh()
    with db.SessionLocal() as s:
        sync.receive(s, event())
        assert s.scalar(select(Suggestion)) is None
        assert not channels.ADAPTERS[Channel.FEISHU].is_customer(s.scalar(select(Message)))


def test_partial_recall_reopens_suggestion(feishu):
    with db.SessionLocal() as s:
        sync.receive(s, event())
        sug = s.scalar(select(Suggestion))
        sug.status = SuggestionStatus.ADOPTED
        image = attachments.save(s, b'\x89PNGdata', 'a.png', 'upload')
        task = send_queue.enqueue(s, Channel.FEISHU, 'oc_1', '回复', [image.id], '李四', sug)
        tid, sid = task.id, sug.id
        s.commit()
    send_queue._send_feishu(tid)
    with db.SessionLocal() as s:
        task = s.get(SendTask, tid)
        assert s.get(Suggestion, sid).send_status == SendStatus.SENT
        task.recall_status = 'recalling'; s.commit()
    feishu.recall_failure = 'om_sent2'
    send_queue._recall_feishu(tid)
    with db.SessionLocal() as s:
        task = s.get(SendTask, tid)
        assert task.recall_status == 'partial' and task.recall_error
        assert s.get(Suggestion, sid).status == SuggestionStatus.READY
        assert s.scalar(select(Message).where(Message.external_id == 'om_sent1')).recalled_at
        assert not s.scalar(select(Message).where(Message.external_id == 'om_sent2')).recalled_at


def test_not_configured_rejected(client):
    with db.SessionLocal() as s:
        with pytest.raises(send_queue.SendRejected, match='飞书机器人没连上'):
            send_queue.enqueue(s, Channel.FEISHU, 'oc_1', '你好', [], '李四')


def test_missing_mention_is_plain_text(feishu, monkeypatch):
    import app.channels.feishu.directory as directorymod
    monkeypatch.setattr(directorymod, 'directory', DirectoryFake())
    with db.SessionLocal() as s:
        task = send_queue.enqueue(s, Channel.FEISHU, 'oc_1', '@不在群里 你好', [], '李四',
                                  mentions=[{'name': '不在群里', 'user_id': 'ou_missing'}])
        tid = task.id; s.commit()
    send_queue._send_feishu(tid)
    assert feishu.sent[0][1]['text'] == '@不在群里 你好'
    with db.SessionLocal() as s:
        assert '未能提醒' in s.get(SendTask, tid).warning


def test_rest_send_and_resource():
    seen = []
    def handler(request):
        seen.append(request)
        if request.url.path.endswith('/internal'):
            return httpx.Response(200, json={'code': 0, 'tenant_access_token': 'token', 'expire': 7200})
        if request.url.path.endswith('/resources/img'):
            return httpx.Response(200, content=b'hello', headers={'content-disposition': "attachment; filename*=UTF-8''a.txt"})
        return httpx.Response(200, json={'code': 0, 'data': {'message_id': 'om_1'}})
    c = FeishuClient('app', 'secret', 'https://test.invalid', httpx.MockTransport(handler))
    assert c.send('oc_1', 'text', {'text': '你好'}, 'uuid-1') == 'om_1'
    assert json.loads(seen[1].content)['uuid'] == 'uuid-1'
    assert c.download_resource('om_1', 'img', 'image') == (b'hello', 'a.txt')


def test_old_history_no_suggestion(feishu, monkeypatch):
    monkeypatch.setattr(settings, 'ai_suggest_max_age_minutes', 120)
    e = event()
    e['event']['message']['create_time'] = str(int((datetime.now(timezone.utc) - timedelta(hours=3)).timestamp() * 1000))
    with db.SessionLocal() as s:
        sync.receive(s, e)
        assert s.scalar(select(Suggestion)) is None


def test_history_uses_persisted_tenant_after_restart(feishu, monkeypatch):
    e = event('om_first', tenant='ours')
    sync.handle_event('im.message.receive_v1', e)
    monkeypatch.setitem(listener._state, 'tenant_key', None)
    feishu.items = [{'message_id': 'om_history', 'create_time': str(int(datetime.now(timezone.utc).timestamp() * 1000)),
                     'msg_type': 'text', 'body': {'content': '{"text":"内部消息"}'},
                     'sender': {'id': 'ou_a', 'sender_type': 'user', 'tenant_key': 'ours'}}]
    with db.SessionLocal() as s:
        assert sync.sync_chat(s, 'oc_1') == 1
        assert s.scalar(select(Suggestion)) is None
        assert not channels.ADAPTERS[Channel.FEISHU].is_customer(s.scalar(select(Message).where(Message.external_id == 'om_history')))


def test_api_send_and_recall_after_commit(feishu, client, monkeypatch):
    monkeypatch.setattr(send_queue, 'kick_feishu', send_queue._send_feishu)
    monkeypatch.setattr(send_queue, 'kick_feishu_recall', send_queue._recall_feishu)
    response = client.post('/api/conversations/send', json={'channel': 'feishu', 'group_id': 'oc_1', 'content': '你好'})
    assert response.status_code == 201, response.text
    assert response.json()['agent_label'] == '飞书机器人（小助理）'
    tid = response.json()['id']
    response = client.post(f'/api/send-tasks/{tid}/recall')
    assert response.status_code == 200, response.text
    with db.SessionLocal() as s:
        import uuid
        task = s.get(SendTask, uuid.UUID(tid))
        assert task.recall_status == 'recalled'


def test_media_fetch(feishu, monkeypatch):
    from app.channels.feishu import media
    monkeypatch.setattr(media, 'client_for_chat', lambda chat_id: feishu)
    monkeypatch.setattr(feishu, 'download_resource', lambda *a: (b'\x89PNGdata', 'image.png'), raising=False)
    monkeypatch.setattr(settings, 'media_extract_enabled', False)
    with db.SessionLocal() as s:
        data = events.to_message_in(event(kind='image', body={'image_key': 'key'}), DirectoryFake())
        from app.ingest import save_message
        msg, _ = save_message(s, data)
        mid = msg.id
    assert media.fetch(mid)
    with db.SessionLocal() as s:
        msg = s.get(Message, mid)
        assert msg.attachment_id and msg.attachment.source == 'channel'


def test_sdk_dispatch_registers_all_events():
    import lark_oapi as lark
    builder = lark.EventDispatcherHandler.builder('', '')
    for kind in listener.EVENTS:
        builder.register_p2_customized_event(kind, lambda obj: None)
    handler = builder.build()
    assert all('p2.' + kind in handler._processorMap for kind in listener.EVENTS)


def test_directory_new_member_throttle(monkeypatch):
    import app.channels.feishu.directory as directorymod
    clock = [1000]
    monkeypatch.setattr(directorymod.time, 'monotonic', lambda: clock[0])
    class Fake:
        calls = 0
        def chat_members(self, chat_id):
            self.calls += 1
            return {'ou_a': '甲'} if self.calls == 1 else {'ou_a': '甲', 'ou_b': '乙'}
    fake = Fake()
    directory = Directory(fake)
    assert 'ou_b' not in directory.members('oc', 'ou_b')
    clock[0] += 59
    assert 'ou_b' not in directory.members('oc', 'ou_b') and fake.calls == 1
    clock[0] += 1
    assert directory.members('oc', 'ou_b')['ou_b'] == '乙' and fake.calls == 2


def test_recall_event_for_own_message(feishu):
    with db.SessionLocal() as s:
        task = send_queue.enqueue(s, Channel.FEISHU, 'oc_1', '你好', [], '李四')
        tid = task.id
        s.commit()
    send_queue._send_feishu(tid)
    sync.handle_event('im.message.recalled_v1', {'event': {'message_id': 'om_sent1'}})
    with db.SessionLocal() as s:
        assert s.get(SendTask, tid).recall_status == 'recalled'
        assert s.scalar(select(Message).where(Message.external_id == 'om_sent1')).recalled_at


def test_dispatch_keeps_header_without_token(monkeypatch):
    from types import SimpleNamespace
    captured = []
    monkeypatch.setattr(listener._executor, 'submit', lambda fn, kind, data, app_id: captured.append((kind, data, app_id)))
    obj = SimpleNamespace(header=SimpleNamespace(tenant_key='ours', event_id='event-1', token='secret'), event={'message': {}})
    listener._dispatch('im.message.receive_v1', obj, 'cli_bi')
    assert captured[0][1]['header'] == {'tenant_key': 'ours', 'event_id': 'event-1'} and captured[0][2] == 'cli_bi'


def test_http_400_keeps_feishu_hint_and_refreshes_token():
    tokens = []
    def handler(request):
        if request.url.path.endswith('/internal'):
            tokens.append(1)
            return httpx.Response(200, json={'code': 0, 'tenant_access_token': f't{len(tokens)}', 'expire': 7200})
        if request.headers['authorization'] == 'Bearer t1':
            return httpx.Response(400, json={'code': 99991663, 'msg': 'token invalid'})
        return httpx.Response(400, json={'code': 230002, 'msg': 'Bot is not in the chat'})
    c = FeishuClient('app', 'secret', 'https://test.invalid', httpx.MockTransport(handler))
    with pytest.raises(Exception, match='机器人不在群里'):
        c.send('oc_1', 'text', {'text': '你好'}, 'u')
    assert len(tokens) == 2


def test_message_from_unknown_chat_registers_it(feishu):
    e = event('om_new'); e['event']['message']['chat_id'] = 'oc_missed'
    sync.handle_event('im.message.receive_v1', e)
    with db.SessionLocal() as s:
        chat = s.get(FeishuChat, 'oc_missed')
        assert chat.bot_in and chat.name == '客户群' and chat.external
        chat.bot_in = False; s.commit()
    late = event('om_late'); late['event']['message']['chat_id'] = 'oc_missed'
    sync.handle_event('im.message.receive_v1', late)
    sync.handle_event('im.chat.member.user.added_v1', {'event': {'chat_id': 'oc_missed'}})
    with db.SessionLocal() as s:
        assert not s.get(FeishuChat, 'oc_missed').bot_in


def test_resume_queued_after_restart(feishu, monkeypatch):
    monkeypatch.setattr(send_queue, 'kick_feishu', send_queue._send_feishu)
    with db.SessionLocal() as s:
        tid = send_queue.enqueue(s, Channel.FEISHU, 'oc_1', '你好', [], '李四').id
        s.commit()
    send_queue.resume_feishu()
    send_queue.resume_feishu()
    assert len(feishu.sent) == 1
    with db.SessionLocal() as s:
        assert s.get(SendTask, tid).status == SendStatus.SENT


def _now_ms(**delta):
    return str(int((datetime.now(timezone.utc) - timedelta(**delta)).timestamp() * 1000))


class BotClient(FakeClient):
    def __init__(self, name, open_id, chats, tenant='ours'):
        super().__init__()
        self.name, self.open_id, self.chats, self.tenant = name, open_id, chats, tenant
        self.history = {}
    def bot_info(self): return {'app_name': self.name, 'open_id': self.open_id}
    def list_chats(self): return [{'chat_id': c, 'name': '群' + c, 'external': True} for c in self.chats]
    def tenant_key(self): return self.tenant
    def list_messages(self, chat_id, *args): return iter(self.history.get(chat_id, []))


@pytest.fixture
def two_bots(client, monkeypatch, tmp_path):
    import app.channels.feishu.client as clientmod
    import app.channels.feishu.directory as directorymod
    bi, zt = BotClient('BI-小易', 'ou_bi', ['oc_bi', 'oc_both']), BotClient('平台-小帆', 'ou_zt', ['oc_zt', 'oc_both'])
    for key, value in [('feishu_app_id', 'cli_bi'), ('feishu_app_secret', 's1'), ('feishu_app_id_2', 'cli_zt'),
                       ('feishu_app_secret_2', 's2'), ('feishu_listen', False), ('attachment_dir', str(tmp_path))]:
        monkeypatch.setattr(settings, key, value)
    by_app = {'cli_bi': bi, 'cli_zt': zt, None: bi}
    monkeypatch.setattr(clientmod, 'get_client', lambda app_id=None: by_app.get(app_id))
    monkeypatch.setattr(clientmod, 'client_for_chat', lambda chat_id: by_app.get(clientmod.app_of_chat(chat_id)))
    directory = DirectoryFake()
    monkeypatch.setattr(sync, 'directory', directory)
    monkeypatch.setattr(directorymod, 'directory', directory)
    for key in ('bot_open_id', 'bot_name', 'tenant_key', 'poll_ok', 'poll_error'):
        monkeypatch.setitem(listener._state, key, None)
    monkeypatch.setattr(listener, '_conns', {})
    monkeypatch.setattr(listener, '_bots', {})
    monkeypatch.setattr(sync, '_last_deep', None)
    return bi, zt


def test_apps_from_settings(monkeypatch):
    from app.channels.feishu import client as clientmod
    monkeypatch.setattr(settings, 'feishu_app_id', 'a'); monkeypatch.setattr(settings, 'feishu_app_secret', 'x')
    monkeypatch.setattr(settings, 'feishu_app_id_2', 'b'); monkeypatch.setattr(settings, 'feishu_app_secret_2', 'y')
    monkeypatch.setattr(settings, 'feishu_app_id_3', 'c'); monkeypatch.setattr(settings, 'feishu_app_secret_3', '')
    assert clientmod.apps() == [('a', 'x'), ('b', 'y')]
    assert clientmod.get_client('b').app_id == 'b' and clientmod.get_client().app_id == 'a'
    assert clientmod.get_client('c') is None


def test_discover_poll_and_send_with_each_bot(two_bots, monkeypatch):
    bi, zt = two_bots
    bi.history['oc_bi'] = [{'message_id': 'om_c', 'create_time': _now_ms(minutes=1), 'msg_type': 'text',
                            'body': {'content': '{"text":"客户问题"}'}, 'sender': {'id': 'ou_c', 'sender_type': 'user', 'tenant_key': 'cust'}},
                           {'message_id': 'om_i', 'create_time': _now_ms(minutes=1), 'msg_type': 'text',
                            'body': {'content': '{"text":"同事说话"}'}, 'sender': {'id': 'ou_i', 'sender_type': 'user', 'tenant_key': 'ours'}}]
    sync.reconcile()
    with db.SessionLocal() as s:
        chats = {c.chat_id: c for c in s.scalars(select(FeishuChat))}
        assert {k: (c.app_id, c.bot_in) for k, c in chats.items()} == {
            'oc_bi': ('cli_bi', True), 'oc_both': ('cli_bi', True), 'oc_zt': ('cli_zt', True)}
        customer = s.scalar(select(Message).where(Message.external_id == 'om_c'))
        assert channels.ADAPTERS[Channel.FEISHU].is_customer(customer)
        assert not channels.ADAPTERS[Channel.FEISHU].is_customer(s.scalar(select(Message).where(Message.external_id == 'om_i')))
        assert len(s.scalars(select(Suggestion)).all()) == 1
    st = listener.status()
    assert st['ready'] and st['bot_names'] == 'BI-小易、平台-小帆' and st['mode'] == 'poll'
    with db.SessionLocal() as s:
        tid = send_queue.enqueue(s, Channel.FEISHU, 'oc_zt', '你好', [], '李四').id
        s.commit()
    send_queue._send_feishu(tid)
    assert zt.sent and not bi.sent
    with db.SessionLocal() as s:
        msg = s.scalar(select(Message).where(Message.external_id == 'om_sent1'))
        assert msg.sender_id == 'ou_zt' and msg.sender_name == '平台-小帆'


def test_bot_leaves_and_other_bot_takes_over(two_bots):
    bi, zt = two_bots
    sync.reconcile()
    bi.chats = ['oc_bi']
    with db.SessionLocal() as s:
        sync.discover(s)
        assert s.get(FeishuChat, 'oc_both').app_id == 'cli_zt' and s.get(FeishuChat, 'oc_both').bot_in
    zt.chats = ['oc_zt']
    with db.SessionLocal() as s:
        sync.discover(s)
        chat = s.get(FeishuChat, 'oc_both')
        assert not chat.bot_in and chat.left_at


def test_poll_marks_recalled_and_respects_receive_allowlist(two_bots, monkeypatch):
    bi, _ = two_bots
    item = {'message_id': 'om_r', 'create_time': _now_ms(minutes=3), 'msg_type': 'text',
            'body': {'content': '{"text":"要撤回的"}'}, 'sender': {'id': 'ou_c', 'sender_type': 'user', 'tenant_key': 'cust'}}
    bi.history['oc_bi'] = [item]
    bi.history['oc_both'] = [{**item, 'message_id': 'om_other'}]
    monkeypatch.setattr(settings, 'feishu_receive_chats', 'oc_bi')
    sync.reconcile()
    with db.SessionLocal() as s:
        assert s.scalar(select(Message).where(Message.external_id == 'om_r'))
        assert s.scalar(select(Message).where(Message.external_id == 'om_other')) is None
    bi.history['oc_bi'] = [{**item, 'deleted': True, 'body': {'content': '{"text":"This message was recalled"}'}},
                           {**item, 'message_id': 'om_never', 'deleted': True}]
    sync.reconcile()
    with db.SessionLocal() as s:
        assert s.scalar(select(Message).where(Message.external_id == 'om_r')).recalled_at
        assert s.scalar(select(Message).where(Message.external_id == 'om_never')) is None


def test_poll_errors_show_in_status(two_bots, monkeypatch):
    bi, _ = two_bots
    def broken():
        raise RuntimeError('缺少权限')
    monkeypatch.setattr(bi, 'list_chats', broken)
    sync.reconcile()
    st = listener.status()
    assert not st['ready'] and 'cli_bi' in st['detail'] and '缺少权限' in st['detail']


def test_first_round_is_deep_right_after_boot(two_bots, monkeypatch):
    # time.monotonic() 是开机时长：机器刚开机时它很小，第一轮也必须重拉群列表
    monkeypatch.setattr(sync.time, 'monotonic', lambda: 30.0)
    sync.reconcile()
    with db.SessionLocal() as s:
        assert {c.chat_id for c in s.scalars(select(FeishuChat))} == {'oc_bi', 'oc_both', 'oc_zt'}


def _live(app_id, events=True):
    """模拟这个机器人的长连接连上了；events：连上后收到过事件。"""
    listener._conns[app_id] = {'connected': True, 'last_error': None,
                               'last_event_at': datetime.now(timezone.utc) if events else None}


def test_one_bot_live_other_polled(two_bots, monkeypatch):
    from app.channels.feishu import client as clientmod
    bi, zt = two_bots
    monkeypatch.setattr(settings, 'feishu_listen_app', 'cli_bi')
    assert clientmod.listen_apps() == ['cli_bi']
    sync.reconcile()  # 第一轮是深轮：两个机器人的群都拉一遍
    _live('cli_bi')
    def item(mid):
        return {'message_id': mid, 'create_time': _now_ms(seconds=10), 'msg_type': 'text',
                'body': {'content': '{"text":"新问题"}'}, 'sender': {'id': 'ou_c', 'sender_type': 'user', 'tenant_key': 'cust'}}
    bi.history['oc_bi'] = [item('om_bi_poll')]
    zt.history['oc_zt'] = [item('om_zt_poll')]
    sync.reconcile()  # 平常轮：只轮询小帆的群，小易的群等长连接推
    with db.SessionLocal() as s:
        assert s.scalar(select(Message).where(Message.external_id == 'om_zt_poll'))
        assert s.scalar(select(Message).where(Message.external_id == 'om_bi_poll')) is None
    e = event('om_bi_live'); e['event']['message']['chat_id'] = 'oc_bi'
    sync.handle_event('im.message.receive_v1', e, 'cli_bi')
    with db.SessionLocal() as s:
        assert s.scalar(select(Message).where(Message.external_id == 'om_bi_live'))
    listener._conns['cli_bi']['connected'] = False
    st = listener.status()
    assert st['mode'] == 'mixed' and not st['ready']  # 长连接断了
    listener._conns['cli_bi']['connected'] = True
    st = listener.status()
    assert st['ready'] and [b['mode'] for b in st['bots']] == ['listen', 'poll']
    assert st['mode_note'] == 'BI-小易实时收消息；平台-小帆和七鱼并行，每分钟读一次'


def test_both_bots_live(two_bots, monkeypatch):
    from app.channels.feishu import client as clientmod
    bi, zt = two_bots
    monkeypatch.setattr(settings, 'feishu_listen_app', 'cli_bi, cli_zt')
    assert clientmod.listen_apps() == ['cli_bi', 'cli_zt']
    sync.reconcile()
    _live('cli_bi'); _live('cli_zt')
    assert clientmod.polled_apps() == []
    zt.history['oc_zt'] = [{'message_id': 'om_zt_poll', 'create_time': _now_ms(seconds=10), 'msg_type': 'text',
                            'body': {'content': '{"text":"新问题"}'}, 'sender': {'id': 'ou_c', 'sender_type': 'user', 'tenant_key': 'cust'}}]
    sync.reconcile()  # 平常轮：两个机器人都实时，不轮询
    with db.SessionLocal() as s:
        assert s.scalar(select(Message).where(Message.external_id == 'om_zt_poll')) is None
    e = event('om_zt_live'); e['event']['message']['chat_id'] = 'oc_zt'
    sync.handle_event('im.message.receive_v1', e, 'cli_zt')
    with db.SessionLocal() as s:
        assert s.scalar(select(Message).where(Message.external_id == 'om_zt_live'))
    st = listener.status()
    assert st['ready'] and st['mode'] == 'listen' and st['mode_note'] == '实时收消息'
    listener._conns['cli_zt'].update(connected=False, last_error='连接被关闭')
    st = listener.status()
    assert not st['ready'] and st['detail'] == '平台-小帆：连接被关闭'


def test_connected_without_events_keeps_polling(two_bots, monkeypatch):
    # 飞书后台没改成长连接、或改了没发版：连接照样连得上，却收不到事件，这时照旧轮询
    from app.channels.feishu import client as clientmod
    bi, zt = two_bots
    monkeypatch.setattr(settings, 'feishu_listen_app', 'cli_bi,cli_zt')
    sync.reconcile()
    _live('cli_bi'); _live('cli_zt', events=False)
    assert clientmod.polled_apps() == ['cli_zt']
    zt.history['oc_zt'] = [{'message_id': 'om_zt_poll', 'create_time': _now_ms(seconds=10), 'msg_type': 'text',
                            'body': {'content': '{"text":"新问题"}'}, 'sender': {'id': 'ou_c', 'sender_type': 'user', 'tenant_key': 'cust'}}]
    sync.reconcile()
    with db.SessionLocal() as s:
        assert s.scalar(select(Message).where(Message.external_id == 'om_zt_poll'))
    listener._dispatch('im.message.receive_v1', type('E', (), {'header': None, 'event': {}})(), 'cli_zt')
    assert clientmod.polled_apps() == []
    listener._conns['cli_zt']['connected'] = False  # 断线重连期间也轮询
    assert clientmod.polled_apps() == ['cli_zt']


def test_listen_app_must_be_configured(two_bots, monkeypatch):
    from app.channels.feishu import client as clientmod
    monkeypatch.setattr(settings, 'feishu_listen_app', 'cli_unknown')
    assert clientmod.listen_apps() == [] and clientmod.polled_apps() == ['cli_bi', 'cli_zt']
    monkeypatch.setattr(settings, 'feishu_listen_app', '')
    monkeypatch.setattr(settings, 'feishu_listen', True)
    assert clientmod.listen_apps() == ['cli_bi', 'cli_zt']


def test_live_bot_events_only_touch_its_own_groups(two_bots, monkeypatch):
    monkeypatch.setattr(settings, 'feishu_listen_app', 'cli_bi')
    sync.reconcile()
    sync.handle_event('im.chat.member.bot.deleted_v1', {'event': {'chat_id': 'oc_zt'}}, 'cli_bi')
    with db.SessionLocal() as s:
        assert s.get(FeishuChat, 'oc_zt').bot_in  # 小帆的群，小易的「机器人离群」事件不算
    sync.handle_event('im.chat.member.bot.deleted_v1', {'event': {'chat_id': 'oc_bi'}}, 'cli_bi')
    e = event('om_new_group'); e['event']['message']['chat_id'] = 'oc_new'
    sync.handle_event('im.message.receive_v1', e, 'cli_bi')
    with db.SessionLocal() as s:
        assert not s.get(FeishuChat, 'oc_bi').bot_in
        assert s.get(FeishuChat, 'oc_new').app_id == 'cli_bi'


def test_listener_starts_only_for_live_bots(two_bots, monkeypatch):
    started = []
    monkeypatch.setattr(listener, '_run', lambda pairs: started.append(pairs))
    monkeypatch.setattr(listener, '_thread', None)
    listener.start()
    assert started == []  # 没指定实时的机器人：不开长连接
    monkeypatch.setattr(settings, 'feishu_listen_app', 'cli_zt')
    listener.start()
    listener._thread.join(timeout=5)
    assert started == [[('cli_zt', 's2')]]
    monkeypatch.setattr(settings, 'feishu_listen_app', 'cli_bi,cli_zt')
    listener.start()
    listener._thread.join(timeout=5)
    assert started[-1] == [('cli_bi', 's1'), ('cli_zt', 's2')]  # 两个机器人共用一个线程
    assert set(listener._conns) == {'cli_bi', 'cli_zt'}


def test_quote_reply_and_fallback(feishu, monkeypatch):
    from app.channels.feishu.client import FeishuError
    replies = []

    def reply(message_id, kind, body, uuid):
        if message_id == 'om_gone':
            raise FeishuError(230011, '消息已撤回')
        replies.append((message_id, kind, body, uuid))
        return 'om_reply' + str(len(replies))
    monkeypatch.setattr(feishu, 'reply', reply, raising=False)
    with db.SessionLocal() as s:
        sync.receive(s, event('om_q'))
        sync.receive(s, event('om_gone'))
        q = s.scalar(select(Message).where(Message.external_id == 'om_q'))
        gone = s.scalar(select(Message).where(Message.external_id == 'om_gone'))
        ok = send_queue.enqueue(s, Channel.FEISHU, 'oc_1', '您好', [], '李四', quote=q).id
        fb = send_queue.enqueue(s, Channel.FEISHU, 'oc_1', '您好', [], '李四', quote=gone).id
        s.commit()
    send_queue._send_feishu(ok)
    send_queue._send_feishu(fb)
    assert replies == [('om_q', 'text', {'text': '您好'}, f'{ok}-1')]
    assert feishu.sent[-1][1]['text'].startswith('「王工：如何处理？」\n- - -') and feishu.sent[-1][1]['text'].endswith('\n您好')
    with db.SessionLocal() as s:
        a, b = s.get(SendTask, ok), s.get(SendTask, fb)
        assert a.status == SendStatus.SENT and a.quote_mode == 'native' and a.external_ids == ['om_reply1']
        assert b.status == SendStatus.SENT and b.quote_mode == 'text' and '没能引用' in b.warning
        assert send_queue.landed(s, [a, b])[b.id].messages[0].content.startswith('「王工：')


def test_edit_sent_message(feishu, client, monkeypatch):
    # 12-04 用户要的：飞书也像钉钉一样能直接改已发出的消息（编辑消息接口），不撤回重发
    from app.channels.feishu.client import FeishuError
    edits, fail = [], {}

    def edit(message_id, kind, body):
        if fail.get('code'):
            raise FeishuError(fail['code'], 'x')
        edits.append((message_id, kind, body))
    monkeypatch.setattr(feishu, 'edit', edit, raising=False)
    monkeypatch.setattr(send_queue, 'kick_feishu', send_queue._send_feishu)
    r = client.post('/api/conversations/send', json={'channel': 'feishu', 'group_id': 'oc_1', 'content': '@王工 您好\n稍等',
                                                     'mentions': [{'name': '王工', 'user_id': 'ou_a'}]})
    assert r.status_code == 201, r.text
    tid = r.json()['id']
    out = client.get('/api/conversation', params={'channel': 'feishu', 'group_id': 'oc_1'}).json()['outbox']
    assert [t['can_edit'] for t in out if t['id'] == tid] == [True]

    r = client.post(f'/api/send-tasks/{tid}/edit', json={'content': '@王工 您好\n已经处理好了',
                                                        'mentions': [{'name': '王工', 'user_id': 'ou_a'}]})
    assert r.status_code == 200, r.text
    assert r.json()['edited_by'] and r.json()['content'] == '@王工 您好\n已经处理好了' and r.json()['can_edit']
    assert edits == [('om_sent1', 'text', {'text': '<at user_id="ou_a">王工</at> 您好\n已经处理好了'})]
    with db.SessionLocal() as s:
        msg = s.scalar(select(Message).where(Message.external_id == 'om_sent1'))
        assert msg.content == '@王工 您好\n已经处理好了' and msg.raw['edited_by']
        import uuid
        assert send_queue.landed(s, [s.get(SendTask, uuid.UUID(tid))])[uuid.UUID(tid)].complete

    # 飞书没改成（比如超过可改时间、改满 20 次）：原样不动，报看得懂的原因
    for code, words in [(230075, '超过飞书允许修改的时间'), (230072, '20 次'), (230027, '外部群')]:
        fail['code'] = code
        r = client.post(f'/api/send-tasks/{tid}/edit', json={'content': '再改一次'})
        assert r.status_code == 409 and '飞书没改成' in r.json()['detail'] and words in r.json()['detail'], r.text
    fail.clear()
    with db.SessionLocal() as s:
        assert s.get(SendTask, uuid.UUID(tid)).content == '@王工 您好\n已经处理好了'
    # 撤回过的改不了
    with db.SessionLocal() as s:
        s.get(SendTask, uuid.UUID(tid)).recall_status = 'recalled'; s.commit()
    r = client.post(f'/api/send-tasks/{tid}/edit', json={'content': '再改'})
    assert r.status_code == 409 and '撤回' in r.json()['detail']


def test_edit_quote_reply_keeps_quote(feishu, monkeypatch):
    # 引用回复也是文字消息能改；当初引用不了、在开头写明引用的话的，改的时候那几行留着
    from app.channels.feishu.client import FeishuError
    edits = []
    monkeypatch.setattr(feishu, 'edit', lambda mid, kind, body: edits.append((mid, body['text'])), raising=False)

    def reply(message_id, kind, body, uuid):
        if message_id == 'om_gone':
            raise FeishuError(230011, '消息已撤回')
        return 'om_reply'
    monkeypatch.setattr(feishu, 'reply', reply, raising=False)
    with db.SessionLocal() as s:
        sync.receive(s, event('om_q'))
        sync.receive(s, event('om_gone'))
        q = s.scalar(select(Message).where(Message.external_id == 'om_q'))
        gone = s.scalar(select(Message).where(Message.external_id == 'om_gone'))
        native = send_queue.enqueue(s, Channel.FEISHU, 'oc_1', '您好', [], '李四', quote=q).id
        texted = send_queue.enqueue(s, Channel.FEISHU, 'oc_1', '您好', [], '李四', quote=gone).id
        s.commit()
    send_queue._send_feishu(native)
    send_queue._send_feishu(texted)
    with db.SessionLocal() as s:
        a, b = s.get(SendTask, native), s.get(SendTask, texted)
        assert send_queue.feishu_edit_block(s, a) is None and send_queue.feishu_edit_block(s, b) is None
        send_queue.edit_feishu(s, a, '改好了', [], '李四')
        send_queue.edit_feishu(s, b, '改好了', [], '李四')
        s.commit()
        assert edits[0] == ('om_reply', '改好了')
        assert edits[1][0] == b.external_ids[0] and edits[1][1].startswith('「王工：如何处理？」\n- - -') and edits[1][1].endswith('\n改好了')
        assert '没能引用' in b.warning  # 发送时的提示留着
        landed = send_queue.landed(s, [a, b])
        assert landed[a.id].messages[0].content == '改好了'
        assert landed[b.id].messages[0].content.startswith('「王工：') and landed[b.id].messages[0].content.endswith('改好了')


def test_edit_uses_the_bot_that_sent_it(feishu, monkeypatch):
    # 两个机器人都在群里、群后来换给另一个机器人收发时：飞书只让发消息的那个机器人改
    import app.channels.feishu.client as clientmod
    monkeypatch.setattr(clientmod, 'apps', lambda: [('cli_bi', 's1'), ('cli_zt', 's2')])
    monkeypatch.setattr(listener, 'bot', lambda app_id=None: {'open_id': {'cli_bi': 'ou_bot_bi', 'cli_zt': 'ou_bot'}[app_id or 'cli_bi']})
    with db.SessionLocal() as s:
        msg = Message(channel=Channel.FEISHU, external_id='om_x', group_id='oc_1', sender_id='ou_bot',
                      msg_type='text', content='x', sent_at=datetime.now(timezone.utc))
        chat = s.get(FeishuChat, 'oc_1')
        chat.app_id = 'cli_bi'
        assert send_queue._feishu_sender_app(s, msg, chat) == 'cli_zt'
        assert send_queue._feishu_sender_app(s, None, chat) == 'cli_bi'


def test_client_edit_request():
    seen = []
    def handler(request):
        if request.url.path.endswith('/internal'):
            return httpx.Response(200, json={'code': 0, 'tenant_access_token': 't', 'expire': 7200})
        seen.append((request.method, request.url.path, json.loads(request.content)))
        if 'om_old' in request.url.path:
            return httpx.Response(400, json={'code': 230075, 'msg': 'The message has exceeded the time that can be edited.'})
        return httpx.Response(200, json={'code': 0, 'data': {'message_id': 'om_1', 'updated': True}})
    c = FeishuClient('app', 'secret', 'https://test.invalid', httpx.MockTransport(handler))
    c.edit('om_1', 'text', {'text': '改后'})
    assert seen == [('PUT', '/open-apis/im/v1/messages/om_1', {'msg_type': 'text', 'content': '{"text": "改后"}'})]
    from app.channels.feishu.client import FeishuError
    with pytest.raises(FeishuError) as exc:
        c.edit('om_old', 'text', {'text': '改后'})
    assert exc.value.code == 230075


def _post_event(message_id='om_p1', sender='ou_c', key_name='用户481061', streaming=True):
    # 12-04 名创优品群里的真实形态（长连接事件）：一句话带截图是富文本，@ 的人跨企业、飞书只给打码名
    body = {'title': '', 'content': [[{'tag': 'img', 'image_key': 'img_v3_a', 'width': 827, 'height': 488}],
                                     [{'tag': 'at', 'user_id': '@_user_1', 'user_name': key_name, 'style': []},
                                      {'tag': 'text', 'text': ' 麻烦看下定时调度这个报错是什么意思', 'style': []}]]}
    mention = {'key': '@_user_1', 'name': key_name, 'tenant_key': 'netease',
               'id': {'open_id': 'ou_masked', 'union_id': 'on_x', 'user_id': ''} if streaming else 'ou_masked'}
    message = {'message_id': message_id, 'chat_id': 'oc_1', 'chat_type': 'group', 'mentions': [mention],
               'create_time': str(int(datetime.now(timezone.utc).timestamp() * 1000))}
    if streaming:
        message.update(message_type='post', content=json.dumps(body, ensure_ascii=False))
    else:  # 历史/查消息接口的形态
        message.update(msg_type='post', body={'content': json.dumps(body, ensure_ascii=False)})
    return {'header': {'tenant_key': 'ours'}, 'event': {'sender': {
        'sender_id': {'open_id': sender}, 'sender_type': 'user', 'tenant_key': 'other'}, 'message': message}}


def test_post_with_image_downloads_first_image(feishu, monkeypatch):
    from app.channels.feishu import media
    for streaming in (True, False):
        msg = events.to_message_in(_post_event(streaming=streaming), DirectoryFake())
        assert msg.msg_type == 'text' and msg.content == '[图片]\n@用户481061 麻烦看下定时调度这个报错是什么意思'
        assert media.media_info(msg.raw) == ('img_v3_a', 'image', None)
    submitted = []
    monkeypatch.setattr(media, 'submit', submitted.append)
    with db.SessionLocal() as s:
        assert sync.receive(s, _post_event())
        mid = s.scalar(select(Message.id).where(Message.external_id == 'om_p1'))
    assert submitted == [mid]
    got = []
    monkeypatch.setattr(media, 'client_for_chat', lambda chat_id: feishu)
    monkeypatch.setattr(feishu, 'download_resource', lambda *a: got.append(a) or (b'\x89PNGdata', None), raising=False)
    monkeypatch.setattr(settings, 'media_extract_enabled', False)
    assert media.fetch(mid)
    assert got == [('om_p1', 'img_v3_a', 'image')]
    with db.SessionLocal() as s:
        assert s.get(Message, mid).attachment.is_image
    # 没图的富文本、纯文字不下载
    plain = _post_event('om_p2')
    body = json.loads(plain['event']['message']['content'])
    body['content'] = body['content'][1:]
    plain['event']['message']['content'] = json.dumps(body, ensure_ascii=False)
    assert media.media_info(plain) is None


def test_backfill_lists_post_images(feishu, monkeypatch):
    from app.channels.feishu import backfill_media, media
    monkeypatch.setattr(media, 'submit', lambda mid: None)
    with db.SessionLocal() as s:
        sync.receive(s, _post_event('om_old'))
        sync.receive(s, event('om_text'))
        names = [m.external_id for m in backfill_media.pending(s, datetime.now(timezone.utc) - timedelta(days=1))]
    assert names == ['om_old']


def test_masked_names_can_be_given_real_names(feishu, client, monkeypatch):
    # 跨企业、对方企业不让应用看成员信息：飞书只给「用户481061」，管理员填真名后工作台里都显示真名
    from app.channels.feishu import media, names
    monkeypatch.setattr(media, 'submit', lambda mid: None)
    names.refresh()

    class Masked(DirectoryFake):
        def members(self, chat_id, member=None):
            return {'ou_a': '王工', 'ou_masked': '用户481061', 'ou_c': '余小梅'}
    directory = Masked()
    monkeypatch.setattr(sync, 'directory', directory)
    import app.channels.feishu.directory as directorymod
    monkeypatch.setattr(directorymod, 'directory', directory)
    said = event('om_m1', body={'text': '定时调度报错是因为资源不够'})
    said['event']['sender']['sender_id']['open_id'] = 'ou_masked'
    quoting = event('om_m2', body={'text': '@_user_1 好的谢谢'})
    quoting['event']['message']['parent_id'] = 'om_m1'
    quoting['event']['message']['mentions'] = [{'key': '@_user_1', 'name': '用户481061', 'id': 'ou_masked'}]
    with db.SessionLocal() as s:
        for e in (_post_event(), said, quoting):
            assert sync.receive(s, e)
        got = {m.external_id: (m.sender_name, m.content) for m in s.scalars(select(Message))}
    assert got['om_m1'][0] == '用户481061'
    assert got['om_m2'][1].startswith('「用户481061：') and got['om_m2'][1].endswith('@用户481061 好的谢谢')

    r = client.post('/api/sender-aliases', json={'channel': 'feishu', 'sender_id': 'ou_masked', 'name': '用户123456'})
    assert r.status_code == 422
    r = client.post('/api/sender-aliases', json={'channel': 'feishu', 'sender_id': 'ou_masked', 'name': '张三'})
    assert r.status_code == 200, r.text
    assert r.json()['masked'] == '用户481061' and r.json()['changed'] == 3
    with db.SessionLocal() as s:
        got = {m.external_id: (m.sender_name, m.content) for m in s.scalars(select(Message))}
    assert got['om_m1'][0] == '张三'
    assert got['om_p1'][1] == '[图片]\n@张三 麻烦看下定时调度这个报错是什么意思'
    assert got['om_m2'][1].startswith('「张三：') and got['om_m2'][1].endswith('@张三 好的谢谢')
    # 之后新来的消息、@ 选人名单也是真名
    later = event('om_m3', body={'text': '@_user_1 还在吗'})
    later['event']['message']['mentions'] = [{'key': '@_user_1', 'name': '用户481061', 'id': {'open_id': 'ou_masked'}}]
    with db.SessionLocal() as s:
        sync.receive(s, later)
        assert s.scalar(select(Message.content).where(Message.external_id == 'om_m3')) == '@张三 还在吗'
    members = client.get('/api/conversation/members', params={'channel': 'feishu', 'group_id': 'oc_1'})
    assert members.status_code == 200, members.text
    assert '张三' in [m['name'] for m in members.json()] and '用户481061' not in [m['name'] for m in members.json()]
    # 填错了改一次：按原始消息重算，不会误改别人
    r = client.post('/api/sender-aliases', json={'channel': 'feishu', 'sender_id': 'ou_masked', 'name': '张珊'})
    assert r.status_code == 200 and r.json()['changed'] == 4
    with db.SessionLocal() as s:
        assert s.scalar(select(Message.content).where(Message.external_id == 'om_m3')) == '@张珊 还在吗'
    # 飞书群里没说过话的人填不了
    r = client.post('/api/sender-aliases', json={'channel': 'feishu', 'sender_id': 'ou_nobody', 'name': '李四'})
    assert r.status_code == 404


# ---------- 接口用量：少调用、数得清、用完不丢消息 ----------


@pytest.fixture
def fresh_usage(monkeypatch):
    from collections import Counter
    from app.channels.feishu import usage
    monkeypatch.setattr(usage, '_pending', Counter())
    monkeypatch.setattr(usage, '_exhausted_at', None)
    return usage


def _customer_item(mid, chat=None, **ago):
    return {'message_id': mid, 'create_time': _now_ms(**(ago or {'seconds': 10})), 'msg_type': 'text',
            'body': {'content': '{"text":"新问题"}'}, 'sender': {'id': 'ou_c', 'sender_type': 'user', 'tenant_key': 'cust'}}


def test_known_messages_do_not_query_feishu(feishu, monkeypatch):
    feishu.items = [_customer_item('om_k')]
    with db.SessionLocal() as s:
        assert sync.sync_chat(s, 'oc_1') == 1
        def boom(*a): raise AssertionError('收过的消息不该再查群名和成员')
        monkeypatch.setattr(sync.directory, 'chat', boom, raising=False)
        monkeypatch.setattr(sync.directory, 'members', boom, raising=False)
        assert sync.sync_chat(s, 'oc_1') == 0
        assert s.scalar(select(Message).where(Message.external_id == 'om_k')).group_name


def test_message_kept_when_directory_refused(feishu, monkeypatch):
    # 额度用完：推送还在，查群名和成员被拒，消息照收，名字用存着的
    sync.handle_event('im.message.receive_v1', event('om_before'))
    def refused(*a): raise RuntimeError('额度用完')
    monkeypatch.setattr(sync.directory, 'chat', refused, raising=False)
    monkeypatch.setattr(sync.directory, 'members', refused, raising=False)
    sync.handle_event('im.message.receive_v1', event('om_after'))
    with db.SessionLocal() as s:
        before, after = (s.scalar(select(Message).where(Message.external_id == m)) for m in ('om_before', 'om_after'))
        assert after.sender_name == before.sender_name == '王工'
        assert after.group_name == s.get(FeishuChat, 'oc_1').name


def test_proven_bot_not_polled_after_restart(two_bots, monkeypatch):
    from app.channels.feishu import client as clientmod
    monkeypatch.setattr(settings, 'feishu_listen_app', 'cli_bi,cli_zt')
    monkeypatch.setattr(listener, '_run', lambda pairs: None)
    monkeypatch.setattr(listener, '_thread', None)
    listener.start(); listener._thread.join(5)
    e = event('om_live'); e['event']['message']['chat_id'] = 'oc_zt'
    sync.handle_event('im.message.receive_v1', e, 'cli_zt')
    listener.start()  # 重启
    for conn in listener._conns.values():
        listener._connected(conn)
    assert clientmod.polled_apps() == ['cli_bi']  # 小帆以前收到过，小易从没收到过
    # 刚升级上来还没有记录：看以前收的消息里有没有推送来的
    e = event('om_old_push'); e['event']['message']['chat_id'] = 'oc_bi'; e['header']['event_id'] = 'ev1'
    with db.SessionLocal() as s:
        sync._ensure_chat(s, 'oc_bi', 'cli_bi')
        assert not listener._was_proven('cli_bi')
        sync.receive(s, e)
        assert listener._was_proven('cli_bi')
        listener.distrust(s, 'cli_bi')
        assert not listener._was_proven('cli_bi')  # 发现漏推后，重启也不再信


def test_missed_push_goes_back_to_polling(two_bots, monkeypatch):
    from app.channels.feishu import client as clientmod
    _, zt = two_bots
    monkeypatch.setattr(settings, 'feishu_listen_app', 'cli_bi,cli_zt')
    _live('cli_bi'); _live('cli_zt')
    zt.history['oc_zt'] = [_customer_item('om_1', minutes=30)]
    sync.reconcile()
    listener._conns['cli_zt']['since'] = datetime.now(timezone.utc) - timedelta(minutes=20)
    zt.history['oc_zt'].append(_customer_item('om_just_now', seconds=5))  # 刚发的可能还在路上，不算漏
    monkeypatch.setattr(sync, '_last_deep', None)
    sync.reconcile()
    assert clientmod.polled_apps() == []
    zt.history['oc_zt'].append(_customer_item('om_missed', minutes=5))
    monkeypatch.setattr(sync, '_last_deep', None)
    sync.reconcile()
    assert clientmod.polled_apps() == ['cli_zt']
    listener._dispatch('im.message.receive_v1', type('E', (), {'header': None, 'event': {}})(), 'cli_zt')
    assert clientmod.polled_apps() == []


def test_reconnect_catches_up_once(two_bots, monkeypatch):
    _, zt = two_bots
    monkeypatch.setattr(settings, 'feishu_listen_app', 'cli_bi,cli_zt')
    _live('cli_bi'); _live('cli_zt')
    sync.reconcile()
    assert not sync.due()
    zt.history['oc_zt'] = [_customer_item('om_gap', minutes=2)]
    listener._connected(listener._conns['cli_zt'])
    assert sync.due()
    sync.reconcile()
    assert not sync.due()
    with db.SessionLocal() as s:
        assert s.scalar(select(Message).where(Message.external_id == 'om_gap'))
    listener._conns['cli_zt']['connected'] = False
    monkeypatch.setattr(sync, '_last_poll', sync.time.monotonic() - settings.feishu_poll_seconds - 1)
    assert sync.due()  # 断线期间靠轮询


def test_departed_member_not_requeried(monkeypatch):
    import app.channels.feishu.directory as directorymod
    clock = [1000]
    monkeypatch.setattr(directorymod.time, 'monotonic', lambda: clock[0])
    class Fake:
        calls = 0
        def chat_members(self, chat_id):
            self.calls += 1
            return {'ou_a': '甲'}
    fake = Fake()
    directory = Directory(fake)
    for _ in range(20):
        directory.members('oc', 'cli_bot')
        clock[0] += 61
    assert fake.calls == 2


def test_usage_counted_and_exhausted(client, fresh_usage, monkeypatch):
    usage = fresh_usage
    refuse = [False]
    def handler(request):
        if request.url.path.endswith('/internal'):
            return httpx.Response(200, json={'code': 0, 'tenant_access_token': 't', 'expire': 7200})
        if refuse[0]:
            return httpx.Response(429, json={'code': 99991403, 'msg': 'quota exceeded'})
        return httpx.Response(200, json={'code': 0, 'data': {'items': []}})
    c = FeishuClient('cli_aa5f75501fb9dc1c', 'x', 'https://test.invalid', httpx.MockTransport(handler))
    list(c.list_messages('oc_1', 0)); list(c.list_messages('oc_2', 0)); c.list_chats()
    usage.flush(); usage.flush()
    c.recall('om_1'); usage.flush(); c.recall('om_2'); usage.flush()
    month = f'{usage.today():%Y-%m}'
    monkeypatch.setattr(settings, 'feishu_usage_base', f'2020-01:7,{month}:900021')
    with db.SessionLocal() as s:
        use = usage.summary(s)
    assert use['today'] == 5 and use['used'] == 900026
    refuse[0] = True
    with pytest.raises(Exception, match='额度用完'):
        c.send('oc_1', 'text', {'text': '你好'}, 'u')
    assert usage.exhausted() and usage.paused() and not sync.due()
    refuse[0] = False
    c.list_chats()
    assert not usage.exhausted()


def test_quota_alert(feishu, fresh_usage, monkeypatch):
    from app import monitor
    from app.models import SyncCursor
    usage = fresh_usage
    monkeypatch.setattr(usage, 'today', lambda: datetime(2026, 12, 23, 12, tzinfo=usage.BEIJING))
    monkeypatch.setattr(settings, 'feishu_usage_base', '2026-12:900000')
    key = 'feishu_calls:2026-12-23:cli_x:read'
    with db.SessionLocal() as s:
        s.add(SyncCursor(key=key, value='1000')); s.commit()
        assert monitor.check_feishu_quota(s)[0].state == 'ok'  # 一天约 2 千次，够用
        s.get(SyncCursor, key).value = '20000'; s.commit()
        item = monitor.check_feishu_quota(s)[0]
        assert item.state == 'bad' and '撑不到月底' in item.detail
        usage.note_exhausted()
        assert '用完了' in monitor.check_feishu_quota(s)[0].detail
