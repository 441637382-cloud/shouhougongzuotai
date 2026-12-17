from datetime import datetime, timedelta, timezone
from sqlalchemy import select
from app import db, monitor, routing
from app.ai.suggest import build_prompt
from app.channels.popo import client as popo_client, status, sync
from app.config import settings
from app.models import (Channel, Conversation, ConversationJoin, GroupName, Message, PopoGroup,
                        Role, SendStatus, SendTask, Staff, Suggestion, SuggestionStatus, Team)

NOW = datetime.now(timezone.utc)


def msg(gid, external, sender='person@example.com', text='问题', at=NOW, raw=None):
    return Message(channel=Channel.POPO, group_id=gid, group_name=gid, external_id=external,
                   sender_id=sender, sender_name=sender.split('@')[0], content=text, sent_at=at, raw=raw)


def test_chats_groups_and_names(client, monkeypatch):
    monkeypatch.setattr(settings, 'popo_send_allow_groups', '1')
    with db.SessionLocal() as s:
        s.add_all([PopoGroup(group_id='1'), PopoGroup(group_id='2'),
                   msg('1', 'a', at=NOW-timedelta(hours=1)), msg('2', 'b'),
                   msg('p2p:person@example.com', 'c'), msg('p2p:person@example.com', 'd')])
        s.commit()
    data = client.get('/api/popo/chats').json()
    assert [x['group_id'] for x in data['groups']] == ['2', '1']
    assert [x['test_send'] for x in data['groups']] == [False, True]
    assert data['p2p']['count'] == 1 and data['p2p']['last_message_at']
    assert client.patch('/api/popo/chats/2', json={'receiving': False}).json()['receiving'] is False
    assert client.patch('/api/popo/chats/3', json={'receiving': True}).status_code == 404
    for group in ('1', '2'):
        result = client.put('/api/groups/name', json={'channel': 'popo', 'group_id': group, 'name': '同名'})
        assert result.status_code == 200 and result.json()['duplicate'] is False
    assert client.get('/api/popo/chats').json()['groups'][0]['name'] == '同名'
    from fastapi.testclient import TestClient
    from app.main import app
    teams = client.get('/api/teams').json()
    member = client.post('/api/staff', json={'name':'普通成员','username':'regular','password':'password123', 'role':'support', 'team_id':teams[0]['id']})
    assert member.status_code == 201, member.text
    other = TestClient(app)
    assert other.post('/api/auth/login', json={'username':'regular','password':'password123'}).status_code == 200
    assert other.get('/api/popo/chats').status_code == 403
    assert other.patch('/api/popo/chats/1', json={'receiving': False}).status_code == 403
    client.post('/api/auth/logout')
    assert client.get('/api/popo/chats').status_code in (401, 403)
    assert client.patch('/api/popo/chats/1', json={'receiving': True}).status_code in (401, 403)


def test_status_off_failure_and_cache(client, monkeypatch):
    monkeypatch.setattr(status, '_cache', None)
    monkeypatch.setattr(settings, 'popo_channel_enabled', False)
    assert client.get('/api/send/status').json()['popo'] is None
    monkeypatch.setattr(settings, 'popo_channel_enabled', True)
    monkeypatch.setattr(settings, 'popo_app_file', '/fake')
    calls = []
    def fail(**kw):
        calls.append(1)
        raise RuntimeError('secret')
    monkeypatch.setattr(popo_client, '_access_token', fail)
    first = client.get('/api/send/status').json()['popo']
    assert not first['ready'] and 'RuntimeError' in first['detail'] and 'secret' not in first['detail']
    assert first['receive_groups'] == 'none' and first['allow_groups'] == []
    client.get('/api/send/status')
    assert len(calls) == 1
    monkeypatch.setattr(status, '_cache', None)
    monkeypatch.setattr(popo_client, '_access_token', lambda **kw: 'fake')
    monkeypatch.setattr(settings, 'popo_receive_groups', '1,2')
    assert client.get('/api/send/status').json()['popo']['receive_groups'] == ['1', '2']
    assert client.get('/api/send/status').json()['popo']['ready'] is True


def test_single_prompt_alias_and_quote(client):
    gid = 'p2p:person@example.com'
    quoted = {'eventData': {'msgType': 211, 'notify': '继续', 'quoteInfo': {'uuid': 'q', 'from': 'person@example.com', 'notify': '问题'}}}
    with db.SessionLocal() as s:
        a, b = msg(gid, 'q'), msg(gid, 'r', sender='other@example.com', text='「person：问题」\n——\n继续', raw=quoted)
        s.add_all([a, b]); s.commit()
        prompt = build_prompt(s, a, history=[], statuses={})
        assert '公司内部同事通过泡泡私聊' in prompt and '不写「群里」' in prompt
        normal = msg('1', 'ordinary'); normal.channel = Channel.FEISHU
        assert '公司内部同事通过泡泡' not in build_prompt(s, normal, history=[], statuses={})
    result = client.post('/api/sender-aliases', json={'channel':'popo','sender_id':'PERSON@example.com','name':'张三'})
    assert result.status_code == 200, result.text
    assert result.json()['masked'] == 'person'
    with db.SessionLocal() as s:
        assert s.scalar(select(Message.sender_name).where(Message.external_id == 'q')) == '张三'
        assert '「张三：问题」' in s.scalar(select(Message.content).where(Message.external_id == 'r'))
    groups = client.get('/api/groups').json()
    assert next(g for g in groups if g['group_id'] == gid)['single']['contact_type'] == 'popo'
    detail = client.get('/api/conversation', params={'channel':'popo','group_id':gid})
    assert detail.status_code == 200 and detail.json()['single']['contact_name'] == '张三'
    card = client.get('/api/customers/card', params={'channel':'popo','group_id':gid})
    assert card.status_code == 200 and card.json()['contact']['contact_name'] == '张三'


def test_route_first_suggestion(client, monkeypatch):
    monkeypatch.setattr('app.auth.is_online', lambda staff: True)
    with db.SessionLocal() as s:
        bi, ed = Team(name='测试BI组'), Team(name='测试中台组')
        s.add_all([bi, ed]); s.flush()
        first = Staff(name='甲', username='a', email='a@example.com', password_hash='x', role=Role.SUPPORT, team_id=bi.id)
        second = Staff(name='乙', username='b', email='b@example.com', password_hash='x', role=Role.SUPPORT, team_id=ed.id)
        m = msg('p2p:person@example.com','s'); s.add_all([first, second, m]); s.flush()
        conv = Conversation(channel=Channel.POPO, group_id=m.group_id, opened_at=NOW-timedelta(minutes=1))
        sug = Suggestion(message_id=m.id, products=['ed'], status=SuggestionStatus.GENERATING)
        s.add_all([conv, sug]); s.flush()
        routing.add_handler(s, conv, first, bi.id)
        assert routing.route_popo_suggestion(s, conv, sug)
        assert routing.handlers(conv) == {second.id} and routing.handler_rows(conv)[0].team_id == ed.id
        assert s.new and any(isinstance(x, ConversationJoin) and '问题属于测试中台组' in x.reason and x.from_name == '甲' for x in s.new)
        assert not routing.route_popo_suggestion(s, conv, sug)
        routing.replace_handler(s, conv, second.id, first); routing.handler_rows(conv)[0].team_id = bi.id
        sug.products=['ed','bi']; assert not routing.route_popo_suggestion(s, conv, sug)
        sug.products=['ed']; s.add(msg(m.group_id,'sent',sender='a@example.com')); s.flush()
        assert not routing.route_popo_suggestion(s, conv, sug)


def test_ticket_default_and_monitor(client, monkeypatch):
    with db.SessionLocal() as s:
        s.add(msg('1','ticket')); s.commit()
    created = client.post('/api/tickets', json={'title':'泡泡问题','channel':'popo','group_id':'1','source':'conversation'})
    assert created.status_code == 200, created.text
    assert created.json()['customer'] == '网易内部'
    monkeypatch.setattr(settings, 'popo_channel_enabled', False)
    with db.SessionLocal() as s:
        assert [x.state for x in monitor.check_popo_channel(s)] == ['off','off']
    monkeypatch.setattr(settings, 'popo_channel_enabled', True)
    monkeypatch.setattr(status, 'readiness', lambda: (False, '失败'))
    with db.SessionLocal() as s:
        assert monitor.check_popo_channel(s)[0].state == 'bad'
    monkeypatch.setattr(status, 'readiness', lambda: (True, None))
    with db.SessionLocal() as s:
        items = monitor.check_popo_channel(s)
        assert [x.state for x in items] == ['ok','ok']
        keys = {x.key for x in monitor.check_sending(s)}
        assert {'send_fail:popo','send_backlog:popo'} <= keys
        s.add(SendTask(channel=Channel.POPO, group_id='1', group_name='群', status=SendStatus.FAILED, error='发送失败', finished_at=NOW))
        s.commit()
        assert monitor.check_popo_channel(s)[0].state == 'bad'


def test_reminder_and_failures(client, monkeypatch):
    monkeypatch.setattr(settings, 'popo_channel_enabled', True)
    monkeypatch.setattr(settings, 'monitor_popo_quiet_hours', 48)
    monkeypatch.setattr(status, 'readiness', lambda: (True, None))
    # 固定在周五，往前数到周一，超过 48 个工作日小时。
    friday = datetime(2026, 12, 11, 12, tzinfo=timezone.utc)
    monday = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(monitor, 'now', lambda: friday)
    monkeypatch.setattr(status, 'last_event', lambda session: monday)
    with db.SessionLocal() as s:
        m = msg('1', 'remind'); m.received_at = monday
        s.add(m)
        s.add(SendTask(channel=Channel.POPO, group_id='1', group_name='群', status=SendStatus.FAILED,
                       error='泡泡账号「有数支持」不在这个群里，或者被禁言了', finished_at=friday))
        s.commit()
        items = monitor.check_popo_channel(s)
        assert items[0].state == 'ok' and items[1].state == 'idle' and '48' in items[1].detail
        old = friday - timedelta(minutes=3)
        s.add(SendTask(channel=Channel.POPO, group_id='1', group_name='群', status=SendStatus.QUEUED, created_at=old))
        s.commit()
        assert next(i for i in monitor.check_sending(s) if i.key == 'send_backlog:popo').state == 'bad'


def test_no_reassign_after_partial_send(client, monkeypatch):
    monkeypatch.setattr('app.auth.is_online', lambda staff: True)
    with db.SessionLocal() as s:
        bi, ed = Team(name='另一BI组'), Team(name='另一中台组')
        s.add_all([bi, ed]); s.flush()
        a = Staff(name='处理人甲', username='a1', password_hash='x', role=Role.SUPPORT, team_id=bi.id)
        b = Staff(name='处理人乙', username='b1', password_hash='x', role=Role.SUPPORT, team_id=ed.id)
        m = msg('p2p:x@example.com','partial')
        s.add_all([a,b,m]); s.flush()
        conv = Conversation(channel=Channel.POPO, group_id=m.group_id, opened_at=NOW-timedelta(minutes=2))
        sug = Suggestion(message_id=m.id, products=['ed'], status=SuggestionStatus.GENERATING)
        s.add_all([conv, sug, SendTask(channel=Channel.POPO, group_id=m.group_id, group_name='x',
            created_by=a.name, created_at=NOW, status=SendStatus.FAILED, external_ids=['sent-part'])]); s.flush()
        routing.add_handler(s, conv, a, bi.id)
        assert not routing.route_popo_suggestion(s, conv, sug)


def test_same_named_groups_can_enqueue(client, monkeypatch, tmp_path):
    from app import send_queue
    path = tmp_path / 'credentials.json'
    path.write_text('{"appId":"mock","appSecret":"mock"}')
    monkeypatch.setattr(settings, 'popo_channel_enabled', True)
    monkeypatch.setattr(settings, 'popo_app_file', str(path))
    monkeypatch.setattr(settings, 'popo_send_allow_groups', '')
    with db.SessionLocal() as s:
        s.add_all([GroupName(channel=Channel.POPO, group_id='1', name='同名'),
                   GroupName(channel=Channel.POPO, group_id='2', name='同名')])
        s.commit()
        for gid in ('1', '2'):
            task = send_queue.enqueue(s, Channel.POPO, gid, '测试', [], '测试')
            assert task.group_name == '同名'
        s.rollback()


def test_worker_routes_first_suggestion(client, monkeypatch):
    from app.ai import worker, suggest
    from app.ai.llm import SuggestionDraft
    from app.ai.products import Decision
    monkeypatch.setattr('app.auth.is_online', lambda staff: True)
    with db.SessionLocal() as s:
        bi, ed = Team(name='联调BI组'), Team(name='联调中台组')
        s.add_all([bi, ed]); s.flush()
        a = Staff(name='联调甲', username='a2', password_hash='x', role=Role.SUPPORT, team_id=bi.id)
        b = Staff(name='联调乙', username='b2', password_hash='x', role=Role.SUPPORT, team_id=ed.id)
        m = msg('p2p:worker@example.com', 'worker')
        s.add_all([a,b,m]); s.flush()
        conv = Conversation(channel=Channel.POPO, group_id=m.group_id, opened_at=NOW-timedelta(minutes=1))
        sug = Suggestion(message_id=m.id, status=SuggestionStatus.GENERATING)
        s.add_all([conv,sug]); s.flush()
        routing.add_handler(s, conv, a, bi.id); s.commit()
        mid, cid, bid = m.id, conv.id, b.id
    draft = SuggestionDraft(reply='处理办法', can_answer=True, confidence='high', reason='模拟', references=[])
    monkeypatch.setattr(suggest, 'generate', lambda session, message, **kw: suggest.Generated(
        draft=draft, model='mock', round_ids=[message.id], product=Decision(['ed'], 'ai', '模拟')))
    worker.run(mid)
    with db.SessionLocal() as s:
        assert routing.handlers(s.get(Conversation, cid)) == {bid}
        assert s.scalar(select(Suggestion).where(Suggestion.message_id == mid)).status == SuggestionStatus.READY
        assert '问题属于联调中台组' in s.scalar(select(ConversationJoin.reason))


def test_private_contact_name_is_not_a_product_group(client):
    from app import knowledge_owners
    from app.ai import products
    gid = 'p2p:middle@example.com'
    with db.SessionLocal() as s:
        s.add(msg(gid, 'contact-name', text='问题'))
        s.flush()
        assert knowledge_owners.group_codes(s, Channel.POPO, gid, '中台小王') == []
        assert products.static(s, Channel.POPO, gid, '中台小王') is None
        assert products.from_ai(None, '', None).codes == ['bi', 'zs', 'ed']


def test_popo_owner_setting_and_routing(client, monkeypatch):
    """泡泡负责人（内部问题负责人）：在页面上按组设、能随时改；泡泡会话、工单默认给他，他不在线给同组在线的人；
    只设了 BI 组时，中台的问题也留在他手上；中台组也设了，中台的问题改分给中台那位。"""
    from app.models import GroupOwner
    online = set()
    monkeypatch.setattr('app.auth.is_online', lambda staff: staff.name in online)
    with db.SessionLocal() as s:
        existing = {t.name: t for t in s.scalars(select(Team))}
        bi, ed, ops = (existing.get(n) or Team(name=n) for n in ('BI 组', '中台组', '中台运维'))
        s.add_all([bi, ed, ops]); s.flush()
        lu = Staff(name='陆', username='lu', email='lu@example.com', password_hash='x', role=Role.SUPPORT, team_id=bi.id)
        jiang = Staff(name='姜', username='jiang', email='jiang@example.com', password_hash='x', role=Role.SUPPORT, team_id=bi.id)
        he = Staff(name='何', username='he', email='he@example.com', password_hash='x', role=Role.SUPPORT, team_id=ed.id)
        s.add_all([lu, jiang, he]); s.commit()
        ids = {x.name: str(x.id) for x in (bi, ed, ops, lu, jiang, he)}
    # 只能选本组在用的人，运维组不能设
    assert client.patch(f"/api/teams/{ids['BI 组']}", json={'popo_owner_id': ids['何']}).status_code == 422
    assert client.patch(f"/api/teams/{ids['中台运维']}", json={'popo_owner_id': ids['何']}).status_code == 422
    r = client.patch(f"/api/teams/{ids['BI 组']}", json={'popo_owner_id': ids['陆']})
    assert r.status_code == 200 and r.json()['popo_owner_name'] == '陆' and r.json()['lead_id'] is None
    assert next(t for t in client.get('/api/teams').json() if t['name'] == 'BI 组')['popo_owner_id'] == ids['陆']
    with db.SessionLocal() as s:
        lu, jiang, he = (s.get(Staff, routing.uuid.UUID(ids[n])) for n in ('陆', '姜', '何'))
        # 单聊、群都归泡泡负责人；单独设了群负责人的群按群负责人
        assert routing.owner_of(s, Channel.POPO, 'p2p:someone@example.com').id == lu.id
        assert routing.owner_of(s, Channel.POPO, '8837296').id == lu.id
        assert routing.owner_of(s, Channel.WECOM, '8837296') is None
        s.add(GroupOwner(channel=Channel.POPO, group_id='42', owner_id=he.id)); s.flush()
        assert routing.owner_of(s, Channel.POPO, '42').id == he.id
        # 新会话：他在线给他，不在线给同组在线的人
        online.update({'陆', '姜', '何'})
        m = msg('p2p:ask@example.com', 'ask'); s.add(m); s.flush()
        conv = Conversation(channel=Channel.POPO, group_id=m.group_id, opened_at=NOW - timedelta(minutes=1))
        s.add(conv); s.flush()
        assert routing.assign_new(s, conv) == 1 and routing.handlers(conv) == {lu.id}
        online.discard('陆')
        other = Conversation(channel=Channel.POPO, group_id='p2p:b@example.com', opened_at=NOW); s.add(other); s.flush()
        assert routing.assign_new(s, other) == 1 and routing.handlers(other) == {jiang.id}
        online.add('陆')
        # 泡泡负责人能看到所有泡泡会话
        assert {(Channel.POPO, 'p2p:ask@example.com'), (Channel.POPO, 'p2p:b@example.com')} <= routing.visible(s, lu)
        assert (Channel.POPO, 'p2p:b@example.com') not in routing.visible(s, he)
        # 中台的问题：中台组没设泡泡负责人，留在陆手上
        sug = Suggestion(message_id=m.id, products=['ed'], status=SuggestionStatus.GENERATING); s.add(sug); s.flush()
        assert not routing.route_popo_suggestion(s, conv, sug) and routing.handlers(conv) == {lu.id}
        s.commit()
    # 中台组也设了：中台的问题改分给中台那位
    assert client.patch(f"/api/teams/{ids['中台组']}", json={'popo_owner_id': ids['何']}).status_code == 200
    with db.SessionLocal() as s:
        conv = routing.current(s, Channel.POPO, 'p2p:ask@example.com')
        sug = s.scalar(select(Suggestion))
        assert routing.route_popo_suggestion(s, conv, sug) and routing.handlers(conv) == {routing.uuid.UUID(ids['何'])}
        s.rollback()
    # 随时能改、能清掉；都不设时回到原来的分法
    assert client.patch(f"/api/teams/{ids['BI 组']}", json={'popo_owner_id': ids['姜']}).json()['popo_owner_name'] == '姜'
    for team in ('BI 组', '中台组'):
        assert client.patch(f"/api/teams/{ids[team]}", json={'popo_owner_id': None}).json()['popo_owner_id'] is None
    with db.SessionLocal() as s:
        assert routing.owner_of(s, Channel.POPO, 'p2p:someone@example.com') is None
