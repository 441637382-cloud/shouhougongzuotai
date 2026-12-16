from datetime import datetime, timedelta, timezone
import uuid

import pytest
from sqlalchemy import select
from app import db, send_queue
from app.config import settings
from app.models import Channel, SendAgent, SendMembership, SendTask, Staff
from tests.test_sending import AUTH, GROUP, _adopt_send, _claim, _msg, _online, _report


@pytest.fixture
def multi(client, monkeypatch):
    monkeypatch.setattr(settings, 'send_agent_token', 'test-token')
    monkeypatch.setattr(settings, 'send_min_interval_seconds', 0)
    monkeypatch.setattr(send_queue, '_directory_member_ids', lambda *args, **kw: {'userA', 'userB'})
    for agent in ('A', 'B'):
        _online(client, agent=agent)
        assert client.patch(f'/api/send/agents/{agent}', json={'account_id': 'user' + agent}).status_code == 200
    return client


def team(c, name):
    r = c.post('/api/teams', json={'name': name})
    if r.status_code == 409:
        return next(t['id'] for t in c.get('/api/teams').json() if t['name'] == name)
    assert r.status_code == 201
    return r.json()['id']


def assign(c, agent, team_id):
    assert c.patch(f'/api/send/agents/{agent}', json={'team_id': team_id}).status_code == 200


def my_team(team_id):
    with db.SessionLocal() as s:
        s.scalar(select(Staff).where(Staff.name == '李四')).team_id = uuid.UUID(team_id)
        s.commit()


def offline(agent):
    with db.SessionLocal() as s:
        s.get(SendAgent, agent).last_seen = datetime.now(timezone.utc) - timedelta(seconds=120)
        s.commit()


def send(c, n=1, **kwargs):
    sid = _msg(c, n=n)
    return _adopt_send(c, sid, content=f'回复{n}', **kwargs), sid


def test_directory_and_independent_throttle(multi, monkeypatch):
    monkeypatch.setattr(send_queue, '_directory_member_ids', lambda *args, **kw: {'userA'})
    monkeypatch.setattr(settings, 'send_min_interval_seconds', 30)
    assert send(multi)[0].status_code == 200
    assert _claim(multi, 'B')['task'] is None
    assert _claim(multi, 'A')['task'] is not None
    monkeypatch.setattr(send_queue, '_directory_member_ids', lambda *args, **kw: {'userB'})
    assert send(multi, 2)[0].status_code == 200
    assert _claim(multi, 'B')['task'] is not None


def test_team_and_absent_team_fallback(multi, monkeypatch):
    bi, mid = team(multi, 'BI组'), team(multi, '中台组')
    assign(multi, 'A', bi); assign(multi, 'B', mid)
    my_team(bi)
    assert send(multi)[0].json()['suggestion']['send_agent'] == 'A'
    my_team(mid)
    assert send(multi, 2)[0].json()['suggestion']['send_agent'] == 'B'
    monkeypatch.setattr(send_queue, '_directory_member_ids', lambda *args, **kw: {'userA'})
    assert send(multi, 3)[0].json()['suggestion']['send_agent'] == 'A'


def test_primary_recent_admin_and_offline(multi):
    bi = team(multi, 'BI组'); my_team(bi)
    assign(multi, 'A', bi); assign(multi, 'B', bi)
    r = multi.post('/api/messages', json={**GROUP, 'external_id': 'm1', 'sent_at': datetime.now(timezone.utc).isoformat(), 'sender_id': 'userB', 'sender_name': '乙', 'content': '最近发言'})
    assert r.status_code == 201
    assert send(multi, 2)[0].json()['suggestion']['send_agent'].startswith('B')
    assert multi.put('/api/send/route', json={'channel': 'wecom', 'group_id': GROUP['group_id'], 'team_id': bi, 'agent_id': 'A'}).status_code == 204
    assert send(multi, 3)[0].json()['suggestion']['send_agent'] == 'A'
    offline('A')
    assert send(multi, 4)[0].json()['suggestion']['send_agent'].startswith('B')


def test_confirmation_and_explicit_agent(multi):
    bi, mid = team(multi, 'BI组'), team(multi, '中台组')
    assign(multi, 'A', bi); assign(multi, 'B', mid); my_team(bi); offline('A')
    result, sid = send(multi)
    assert result.status_code == 409 and result.json()['detail']['code'] == 'confirm_agent'
    assert result.json()['detail']['agent_id'] == 'B'
    assert _adopt_send(multi, sid, content='回复1', agent_id='B').json()['suggestion']['send_agent'] == 'B'


def test_safe_and_unsafe_failure(multi):
    bi = team(multi, 'BI组'); my_team(bi)
    assign(multi, 'A', bi); assign(multi, 'B', bi)
    assert send(multi)[0].status_code == 200
    task = _claim(multi, 'A')['task']
    result = multi.post(f"/api/agent/tasks/{task['id']}/result", headers=AUTH,
                        json={'agent_id': 'A', 'ok': False, 'error': '屏幕已锁定', 'nothing_sent': True})
    assert result.json()['status'] == 'queued'
    assert _report(multi, task['id'], False, agent='A').status_code == 409
    assert _claim(multi, 'B')['task']['id'] == task['id']
    with db.SessionLocal() as s:
        t = s.get(SendTask, uuid.UUID(task['id']))
        assert '屏幕已锁定' in t.handoff and t.tried_agents == ['A']
    assert _report(multi, task['id'], False, '可能已发出', agent='B').json()['status'] == 'failed'


def test_group_not_found(multi, monkeypatch):
    monkeypatch.setattr(send_queue, '_directory_member_ids', lambda *args, **kw: set())  # 查不到成员名单时，以发送程序的回报为准
    assert send(multi)[0].status_code == 200
    task = _claim(multi, 'A')['task']
    result = multi.post(f"/api/agent/tasks/{task['id']}/result", headers=AUTH,
                        json={'agent_id': 'A', 'ok': False, 'nothing_sent': True, 'reason': 'group_not_found'})
    assert result.json()['status'] == 'queued'
    with db.SessionLocal() as s:
        row = s.get(SendMembership, (Channel.WECOM, GROUP['group_id'], 'A'))
        assert row.member is False and row.source == 'not_found'
    assert _claim(multi, 'B')['task']['id'] == task['id']
    assert send(multi, 2)[0].json()['suggestion']['send_agent'] == 'B'


def _members(c):
    accounts = c.get('/api/send/route', params={'channel': 'wecom', 'group_id': GROUP['group_id']}).json()['accounts']
    return {a['agent_id']: a['member'] for a in accounts}


def test_not_found_overruled_by_directory_or_later_message(multi, monkeypatch):
    # 12-03 真机：POPO 挡住了企业微信，没搜到群，被记成「不在群里」，之后这个群一直派不到这个号
    assert send(multi)[0].status_code == 200
    task = _claim(multi, 'A')['task']
    multi.post(f"/api/agent/tasks/{task['id']}/result", headers=AUTH,
               json={'agent_id': 'A', 'ok': False, 'nothing_sent': True, 'reason': 'group_not_found'})
    assert _claim(multi, 'B')['task']['id'] == task['id']
    # 企业微信的成员名单里有这个号：仍然算在群里
    assert _members(multi)['A'] is True
    offline('B')
    assert send(multi, 2)[0].json()['suggestion']['send_agent'] == 'A'
    # 名单里没有、之后也没在群里说过话：不算
    monkeypatch.setattr(send_queue, '_directory_member_ids', lambda *args, **kw: set())
    assert _members(multi)['A'] is False
    # 之后会话存档里这个号在群里说话了：又算在群里
    later = (datetime.now(timezone.utc) + timedelta(seconds=5)).isoformat()
    assert multi.post('/api/messages', json={**GROUP, 'external_id': 'spoke', 'sent_at': later, 'sender_id': 'userA',
                                             'sender_name': '客服甲', 'content': '我来看一下'}).status_code == 201
    assert _members(multi)['A'] is True


def test_wecom_unavailable_switches_agent_without_marking_not_member(multi):
    bi = team(multi, 'BI组'); my_team(bi)
    assign(multi, 'A', bi); assign(multi, 'B', bi)
    assert send(multi)[0].status_code == 200
    task = _claim(multi, 'A')['task']
    error = '企业微信被「POPO」的窗口挡住了，未发送'
    r = multi.post(f"/api/agent/tasks/{task['id']}/result", headers=AUTH,
                   json={'agent_id': 'A', 'ok': False, 'nothing_sent': True, 'reason': 'wecom_unavailable', 'error': error})
    assert r.json()['status'] == 'queued'
    assert _claim(multi, 'B')['task']['id'] == task['id']
    with db.SessionLocal() as s:
        assert s.get(SendMembership, (Channel.WECOM, GROUP['group_id'], 'A')) is None
    # 工作台马上把 A 显示成不可用（不等下一次心跳），新的回复派给 B
    a = next(a for a in multi.get('/api/send/status').json()['agents'] if a['agent_id'] == 'A')
    assert a['wecom_ready'] is False and 'POPO' in a['detail']
    assert send(multi, 2)[0].json()['suggestion']['send_agent'] == 'B'
    # A 的发送程序下一次心跳报好了，就恢复
    _online(multi, agent='A')
    a = next(a for a in multi.get('/api/send/status').json()['agents'] if a['agent_id'] == 'A')
    assert a['wecom_ready'] is True


def test_learn_and_admin_override(multi, monkeypatch):
    monkeypatch.setattr(send_queue, '_directory_member_ids', lambda *args, **kw: set())
    multi.patch('/api/send/agents/A', json={'account_id': None})
    assert send(multi)[0].status_code == 200
    task = _claim(multi, 'A')['task']
    assert _report(multi, task['id'], True, agent='A').status_code == 200
    assert multi.post('/api/messages', json={**GROUP, 'external_id': 'm2', 'sent_at': datetime.now(timezone.utc).isoformat(), 'sender_id': 'new_user', 'sender_name': '客服甲', 'content': '回复1'}).status_code == 201
    a = next(a for a in multi.get('/api/send/agents').json() if a['agent_id'] == 'A')
    assert (a['account_id'], a['account_name'], a['account_source']) == ('new_user', '客服甲', 'learned')
    multi.patch('/api/send/agents/A', json={'account_id': 'manual_user'})
    assert next(a for a in multi.get('/api/send/agents').json() if a['agent_id'] == 'A')['account_id'] == 'manual_user'
    with db.SessionLocal() as s:
        assert s.get(SendMembership, (Channel.WECOM, GROUP['group_id'], 'A')) is None


def test_queued_offline_reassigns(multi):
    bi = team(multi, 'BI组'); my_team(bi)
    assign(multi, 'A', bi); assign(multi, 'B', bi)
    assert send(multi)[0].status_code == 200
    with db.SessionLocal() as s:
        task = s.scalar(select(SendTask)); task.created_at -= timedelta(seconds=90); s.commit()
    offline('A')
    task = _claim(multi, 'B')['task']
    assert task is not None
    with db.SessionLocal() as s:
        assert '离线' in s.get(SendTask, uuid.UUID(task['id'])).handoff


def test_route_structure_and_admin_permissions(multi):
    result = multi.get('/api/send/route', params={'channel': 'wecom', 'group_id': GROUP['group_id']})
    assert result.status_code == 200
    data = result.json()
    assert set(data) == {'team_id', 'team_name', 'agent', 'confirm', 'message', 'accounts'}
    assert set(data['accounts'][0]) == {'agent_id', 'label', 'team_id', 'team_name', 'member', 'ready', 'primary'}
    assert multi.post('/api/staff', json={'name': '同事', 'username': 'colleague', 'password': 'password123', 'role': 'support'}).status_code == 201
    multi.post('/api/auth/logout')
    assert multi.post('/api/auth/login', json={'username': 'colleague', 'password': 'password123'}).status_code == 200
    assert multi.patch('/api/send/agents/A', json={'account_id': 'new'}).status_code == 403
    assert multi.delete('/api/send/agents/A').status_code == 403
    assert multi.put('/api/send/route', json={'channel': 'wecom', 'group_id': 'x', 'agent_id': 'A'}).status_code == 403
    assert multi.post('/api/teams', json={'name': '新组'}).status_code == 403


def test_failure_does_not_silently_switch_teams_and_resend(multi, monkeypatch):
    monkeypatch.setattr(settings, 'send_auto_retries', 0)  # 自动重试用完以后
    bi, mid = team(multi, 'BI组'), team(multi, '中台组')
    assign(multi, 'A', bi); assign(multi, 'B', mid); my_team(bi)
    result, sid = send(multi)
    task = _claim(multi, 'A')['task']
    result = multi.post(f"/api/agent/tasks/{task['id']}/result", headers=AUTH,
                        json={'agent_id': 'A', 'ok': False, 'nothing_sent': True, 'error': '未发送'})
    assert result.json()['status'] == 'failed'
    with db.SessionLocal() as s:
        assert '可以改用「B」' in s.get(SendTask, uuid.UUID(task['id'])).error
    offline('A')
    r = multi.post(f'/api/suggestions/{sid}/resend')
    assert r.status_code == 409 and r.json()['detail']['code'] == 'confirm_agent'
    assert multi.post(f'/api/suggestions/{sid}/resend', json={'agent_id': 'B'}).status_code == 200


def test_retry_keeps_each_agents_throttle(multi, monkeypatch):
    bi = team(multi, 'BI组'); my_team(bi)
    assign(multi, 'A', bi); assign(multi, 'B', bi)
    monkeypatch.setattr(settings, 'send_min_interval_seconds', 30)
    assert send(multi)[0].status_code == 200
    task = _claim(multi, 'A')['task']
    multi.post(f"/api/agent/tasks/{task['id']}/result", headers=AUTH,
               json={'agent_id': 'A', 'ok': False, 'nothing_sent': True})
    assert _claim(multi, 'B')['task']['id'] == task['id']
    assert send(multi, 2)[0].status_code == 200
    assert _claim(multi, 'A')['retry_after'] > 0


def test_directory_member_ids_include_unnamed():
    from app.channels.wecom.directory import GroupDirectory
    d = GroupDirectory('corp', 'archive', 'contact')
    d._post = lambda tokens, path, body, client=None, invalid=None: (
        {'group_chat': {'member_list': [{'userid': 'employee'}, {'userid': 'client', 'name': '客户'}]}}
        if path.startswith('externalcontact') else {'members': [{'memberid': 'inside'}]})
    assert d.member_ids('external') == {'employee', 'client'}
    assert d.members('external') == {'client': '客户'}
    d._contact = None
    assert d.member_ids('internal') == {'inside'}


def test_sqlite_old_database_columns(client):
    from sqlalchemy import inspect, text
    with db.engine.begin() as conn:
        conn.execute(text('ALTER TABLE send_agents RENAME TO send_agents_old'))
        conn.execute(text('CREATE TABLE send_agents (agent_id VARCHAR(64) PRIMARY KEY, last_seen DATETIME, wecom_ready BOOLEAN, detail TEXT, version VARCHAR(32))'))
    db._add_missing_columns()
    columns = {c['name'] for c in inspect(db.engine).get_columns('send_agents')}
    assert {'account_id', 'account_name', 'account_source', 'team_id', 'created_at'} <= columns


def test_group_not_found_does_not_automatically_switch_teams(multi, monkeypatch):
    monkeypatch.setattr(settings, 'send_auto_retries', 0)  # 自动重试用完以后
    bi, mid = team(multi, 'BI组'), team(multi, '中台组')
    assign(multi, 'A', bi); assign(multi, 'B', mid); my_team(bi)
    assert send(multi)[0].status_code == 200
    task = _claim(multi, 'A')['task']
    r = multi.post(f"/api/agent/tasks/{task['id']}/result", headers=AUTH,
                   json={'agent_id': 'A', 'ok': False, 'nothing_sent': True, 'reason': 'group_not_found'})
    assert r.json()['status'] == 'failed'
    assert _claim(multi, 'B')['task'] is None
    with db.SessionLocal() as s:
        assert '可以改用「B」' in s.get(SendTask, uuid.UUID(task['id'])).error


def test_directory_refreshed_when_account_missing(multi, monkeypatch):
    """缓存的成员名单是号进群前查的（新群）：查不到这个号时再查一次最新的，不直接判成不在群里。"""
    calls = []

    def member_ids(channel, group_id, fresh=False, max_age=None):
        calls.append(fresh)
        return {'userA', 'userB'} if fresh else {'userB'}

    monkeypatch.setattr(send_queue, '_directory_member_ids', member_ids)
    assert _members(multi)['A'] is True
    assert True in calls


def test_route_message_names_accounts_outside_group(multi, monkeypatch):
    """只剩「不知道在不在群里」的号又不在线时，说清楚另一个号是不在成员名单里，不说成都不在线。"""
    monkeypatch.setattr(send_queue, '_directory_member_ids', lambda *args, **kw: {'userB', 'someone'})
    with db.SessionLocal() as s:
        s.get(SendAgent, 'B').account_id = None
        s.commit()
    offline('B')
    message = multi.get('/api/send/route', params={'channel': 'wecom', 'group_id': GROUP['group_id']}).json()['message']
    assert message.startswith('发消息用的企业微信「B」现在没连上（也还没确认在不在这个群里）；「A」不在这个群的成员名单里')
    assert '都没连上' not in message


def test_directory_fresh_member_ids_refetch_after_a_minute(monkeypatch):
    from app.channels.wecom import directory as directory_mod
    d = directory_mod.GroupDirectory('corp', 'archive', 'contact')
    lists = [[{'userid': 'old'}], [{'userid': 'old'}, {'userid': 'new'}]]
    d._post = lambda tokens, path, body, client=None, invalid=None: {'group_chat': {'member_list': lists[0]}}
    now = [1000.0]
    monkeypatch.setattr(directory_mod.time, 'time', lambda: now[0])
    assert d.member_ids('room') == {'old'}
    lists.pop(0)
    now[0] += 30
    assert d.member_ids('room', fresh=True) == {'old'}  # 不到 1 分钟不重查
    now[0] += 31
    assert d.member_ids('room') == {'old'}  # 平时 10 分钟内用缓存
    assert d.member_ids('room', fresh=True) == {'old', 'new'}


def test_directory_member_ids_custom_max_age(monkeypatch):
    """分会话补人时名单按调用方给的时长重查（3 分钟），不等默认的 10 分钟。"""
    from app.channels.wecom import directory as directory_mod
    d = directory_mod.GroupDirectory('corp', 'archive', 'contact')
    lists = [[{'userid': 'pingtai'}], [{'userid': 'pingtai'}, {'userid': 'XiaoYi'}]]
    d._post = lambda tokens, path, body, client=None, invalid=None: {'group_chat': {'member_list': lists[0]}}
    now = [1000.0]
    monkeypatch.setattr(directory_mod.time, 'time', lambda: now[0])
    assert d.member_ids('room', max_age=180) == {'pingtai'}
    lists.pop(0)
    now[0] += 120
    assert d.member_ids('room', max_age=180) == {'pingtai'}  # 不到 3 分钟用缓存
    now[0] += 61
    assert d.member_ids('room') == {'pingtai'}  # 默认还是 10 分钟
    assert d.member_ids('room', max_age=180) == {'pingtai', 'XiaoYi'}


def test_rejection_says_screen_locked_in_plain_words(multi):
    """本组的号连着但屏幕锁了：提示说去电脑上解锁、找谁，不说「发送号」「复制后手动发送」（12-07 用户要求）。"""
    bi, mid = team(multi, 'BI组'), team(multi, '中台组')
    assign(multi, 'A', bi); assign(multi, 'B', mid); my_team(bi)
    r = multi.post('/api/agent/heartbeat', headers=AUTH, json={
        'agent_id': 'A', 'wecom_ready': False, 'detail': '发送电脑的屏幕已锁定，无法操作企业微信（请设置为不锁屏）'})
    assert r.status_code == 200
    offline('B')
    detail = send(multi)[0].json()['detail']
    assert detail.startswith('BI组发消息用的企业微信「A」那台电脑屏幕锁了')
    assert detail.endswith(send_queue.SEND_HELP)
    assert '发送号' not in detail and '复制' not in detail


def test_membership_without_network_uses_cached_list_only(multi, monkeypatch):
    """打开群、刷新聊天记录时判断群里有哪些号，只用缓存的成员名单，不让页面等企业微信（12-07 每次多等 0.3–1 秒）。"""
    def no_network(*args, **kw):
        raise AssertionError('不该去企业微信查成员名单')

    monkeypatch.setattr(send_queue, '_directory_member_ids', no_network)
    monkeypatch.setattr(send_queue, '_cached_member_ids', lambda channel, group_id: {'userA'})
    with db.SessionLocal() as s:
        a, b = s.get(SendAgent, 'A'), s.get(SendAgent, 'B')
        assert send_queue.membership(s, Channel.WECOM, GROUP['group_id'], a, fresh=True, network=False) is True
        assert send_queue.membership(s, Channel.WECOM, GROUP['group_id'], b, fresh=True, network=False) is False


def test_directory_cached_member_ids_never_fetches(monkeypatch):
    from app.channels.wecom import directory as directory_mod
    d = directory_mod.GroupDirectory('corp', 'archive', 'contact')
    calls = []

    def post(tokens, path, body, client=None, invalid=None):
        calls.append(path)
        return {'group_chat': {'member_list': [{'userid': 'old'}]}}

    d._post = post
    now = [1000.0]
    monkeypatch.setattr(directory_mod.time, 'time', lambda: now[0])
    assert d.cached_member_ids('room') == set() and not calls  # 没查过：空的，也不去查
    assert d.member_ids('room') == {'old'}
    fetched = len(calls)
    now[0] += 86400 * 2  # 早就过期了也照用缓存
    assert d.cached_member_ids('room') == {'old'} and len(calls) == fetched


def test_membership_from_latest_recipients_when_directory_has_no_list(multi, monkeypatch):
    """客户自己建的群企业微信不给成员名单：按会话存档最新一条消息的收件人（tolist）认哪个号在群里，
    BI 组的人处理也选群里真有的号（泡泡 #50：只有平台-小帆在的群选了数帆小易）。"""
    monkeypatch.setattr(send_queue, '_directory_member_ids', lambda *args, **kw: set())
    monkeypatch.setattr(send_queue, '_cached_member_ids', lambda *args, **kw: set())
    bi, mid = team(multi, 'BI组'), team(multi, '中台组')
    assign(multi, 'A', bi); assign(multi, 'B', mid)
    my_team(bi)
    r = multi.post('/api/messages', json={**GROUP, 'external_id': 'tl1', 'sent_at': datetime.now(timezone.utc).isoformat(),
                                         'raw': {'tolist': ['userB', 'wmSomeCustomer000000000000000000']}})
    assert r.status_code == 201
    with db.SessionLocal() as s:
        a, b = s.get(SendAgent, 'A'), s.get(SendAgent, 'B')
        assert send_queue.membership(s, Channel.WECOM, GROUP['group_id'], a) is False
        assert send_queue.membership(s, Channel.WECOM, GROUP['group_id'], b) is True
        assert send_queue.route(s, Channel.WECOM, GROUP['group_id'], uuid.UUID(bi)).agent.agent_id == 'B'
