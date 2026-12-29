"""EP 一键提单：全部请求由假 EP 接管，不访问网络。"""
import json
from datetime import timedelta
from types import SimpleNamespace
from uuid import UUID
import pytest
from app import db, popo
from app.config import settings
from app.ep import catalog, client as ep_client
from app.models import Staff, Ticket
from app.tickets import ep_submit
from tests.test_ticket_popo import new_ticket, upload

@pytest.fixture
def fake_ep(client, monkeypatch):
    monkeypatch.setattr(settings, 'ep_transport', 'direct')
    catalog._cache.clear()
    me = client.get('/api/auth/me').json()['id']
    with db.SessionLocal() as session:
        session.get(Staff, UUID(me)).email = 'lisi@corp.netease.com'
        session.commit()
    state = {'calls': [], 'list': [], 'error': None, 'read_diff': False, 'state': 1, 'created': None}
    def request(method, path, **kw):
        state['calls'].append((method, path, kw))
        if path == '/api/subproduct/customfield/list4Advise':
            result = []  # 只有研发工单字段、缺少建议目录时不可借用工单表单
        elif path == '/api/module/list':
            result = [{'productModule': {'id': 2219, 'name': '后台管理'}, 'ticketResponseUser': {
                'email': 'rd@corp.netease.com', 'realname': '研发', 'password': 'secret', 'mobile': 'secret'}}]
        elif path == '/api/subproduct/customfield/list4Ticket' and state.get('fields'):
            result = state['fields']
        elif path == '/api/subproduct/customfield/list4Ticket':
            result = [{'id': 915, 'name': '描述', 'fieldkey': 'description', 'type': 3},
                      {'id': 1566, 'name': '客户', 'fieldkey': 'customField_10213', 'type': 2,
                       'productCustomFieldValueVOList': [{'id': 10, 'customlabel': '测试客户'}]},
                      {'id': 3238, 'name': '发现版本', 'fieldkey': 'findVersionId', 'type': 2}]
        elif path == '/api/noAuth/version/list':
            result = [{'id': 99, 'name': '9.26', 'state': 1}]
        elif path == '/api/ticket/listByPage/v2':
            result = {'list': state['list']}
        elif path == '/api/upload':
            result = {'url': 'https://example.invalid/' + kw['files'][0]['filename']}
        elif path == '/api/ticket/add':
            if state['error'] == 'timeout':
                raise ep_client.EpTimeout('请求超时')
            if state['error'] == 'api':
                return SimpleNamespace(json=lambda: {'code': 400, 'msg': '明确错误'})
            state['created'] = kw['json']
            result = 123
        elif path == '/api/ticket/get':
            payload = state['created']
            fields = json.loads(payload['customFieldValues'])
            result = {'ticket': {'subProductId': 1077, 'moduleId': 999 if state['read_diff'] else payload['moduleId'],
                      'name': payload['name'], 'level': payload['level'], 'state': state['state']},
                      'stateName': {1: '新建', 3: '已解决', 8: '已驳回'}[state['state']],
                      'ticketCustomFieldRelationInfoList': [
                          {'productCustomField': {'id': int(f['customfieldid'])},
                           'ticketCustomFieldRelation': {'customValue': f['value'][0]['customvalue'],
                               'customFieldValueId': f['value'][0]['customfieldvalueid']}} for f in fields]}
        else:
            raise AssertionError(path)
        return SimpleNamespace(json=lambda: {'code': 200, 'result': result})
    monkeypatch.setattr(ep_client, 'request', request)
    state['notices'] = []
    monkeypatch.setattr(popo, 'send', lambda to, **card: state['notices'].append((to, card)))
    yield state
    catalog._cache.clear()

def params(**extra):
    return {'module_id': 2219, 'handler_email': 'rd', 'customer_id': 10, 'customer_label': '测试客户',
            'version_id': 99} | extra

def submit(client, ticket, **extra):
    return client.post(f"/api/tickets/{ticket['id']}/ep-submit", json=params(**extra))

def set_ticket(ticket, **values):
    with db.SessionLocal() as session:
        row = session.get(Ticket, UUID(ticket['id']))
        for key, value in values.items():
            setattr(row, key, value)
        session.commit()

def test_form_and_submit_images_and_notify(client, fake_ep):
    a, b = upload(client), upload(client, '另一个.png')
    t = new_ticket(client, module='后台管理', attachment_ids=[a, b])
    f = client.get(f"/api/tickets/{t['id']}/ep-form").json()
    assert f['supported'] and f['module_id'] == 2219 and f['version']['selected_id'] == 99
    assert 'secret' not in json.dumps(f) and f['customer']['selected']['id'] == 10
    r = submit(client, t)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data['submit']['state'] == 'created' and data['ep_number'] == 'Ticket-123' and data['status'] == 'wait_rd'
    assert data['notify']['ok'] and fake_ep['notices'][0][0] == 'rd@corp.netease.com'
    assert 'Ticket-123' in fake_ep['notices'][0][1]['body']
    payload = fake_ep['created']
    desc = json.loads(payload['customFieldValues'])[0]['value'][0]['customvalue']
    assert desc.count('<img ') == 2 and 'EP-SUPPORT' not in desc and '<strong>客户：</strong>' in desc
    assert [x[1] for x in fake_ep['calls']].count('/api/upload') == 2
    assert submit(client, t).status_code == 422

def test_removed_image_not_sent_to_ep(client, fake_ep):
    # 12-11 宋奔：去掉的图不随 EP 上传、不放进正文
    a, b = upload(client), upload(client, '不要的.png')
    t = new_ticket(client, module='后台管理', attachment_ids=[a, b])
    assert client.delete(f"/api/tickets/{t['id']}/attachments/{b}").status_code == 200
    r = submit(client, t)
    assert r.status_code == 200, r.text
    desc = json.loads(fake_ep['created']['customFieldValues'])[0]['value'][0]['customvalue']
    assert desc.count('<img ') == 1
    assert [x[1] for x in fake_ep['calls']].count('/api/upload') == 1


def test_duplicates_and_ignore(client, fake_ep):
    t = new_ticket(client, module='后台管理')
    fake_ep['list'] = [{'id': 8, 'name': t['title'], 'state': 1, 'stateName': '新建'}]
    r = submit(client, t)
    assert r.status_code == 409 and r.json()['detail']['duplicates'][0]['id'] == 8
    assert submit(client, t, ignore_duplicates=True).json()['submit']['state'] == 'created'

def test_lock_failure_and_validation(client, fake_ep):
    t = new_ticket(client, module='后台管理')
    set_ticket(t, ep_submit_state='submitting', ep_submit_at=ep_submit.now())
    assert submit(client, t).status_code == 409
    set_ticket(t, ep_submit_state=None)
    for change in ({'module_id': None}, {'handler_email': ''}, {'customer_id': None}, {'version_id': None}):
        assert submit(client, t, **change).status_code == 422
    fake_ep['error'] = 'api'
    r = submit(client, t)
    assert r.status_code == 422 and r.json()['detail'] == 'EP 返回错误：明确错误'
    fake_ep['error'] = None
    assert submit(client, t).json()['submit']['state'] == 'created'

def test_timeout_reconcile_and_failed(client, fake_ep):
    t = new_ticket(client, module='后台管理')
    fake_ep['error'] = 'timeout'
    r = submit(client, t)
    assert r.status_code == 202 and r.json()['state'] == 'unknown'
    assert [x[1] for x in fake_ep['calls']].count('/api/ticket/add') == 1
    set_ticket(t, ep_submit_at=ep_submit.now() - timedelta(minutes=6))
    r = client.post(f"/api/tickets/{t['id']}/ep-reconcile")
    assert r.json()['submit']['state'] == 'failed'
    assert submit(client, t).status_code == 202
    with db.SessionLocal() as session:
        ctx = session.get(Ticket, UUID(t['id'])).ep_submit_context
    fake_ep['created'] = {'name': t['title'], 'moduleId': ctx['moduleId'], 'level': ctx['level'],
                          'customFieldValues': ep_submit.custom_values({'description': {'id': 915}, 'customer': {'id': 1566}}, 10, '测试客户',
                                                                       '<p>' + '正' * ctx['description_chars'] + '</p>', '')}
    fake_ep['list'] = [{'id': 123, 'name': t['title']}]
    r = client.post(f"/api/tickets/{t['id']}/ep-reconcile")
    assert r.json()['submit']['state'] == 'created' and r.json()['ep_number'] == 'Ticket-123'

def test_unverified_suggestion_and_sync(client, fake_ep):
    suggestion = new_ticket(client, kind='suggestion')
    assert not client.get(f"/api/tickets/{suggestion['id']}/ep-form").json()['supported']
    t = new_ticket(client, module='后台管理')
    fake_ep['read_diff'] = True
    r = submit(client, t)
    assert r.json()['submit']['state'] == 'unverified' and r.json()['ep_number'] == 'Ticket-123'
    event = next(e for e in r.json()['events'] if e['kind'] == 'ep_submitted')
    assert {'field': 'moduleId', 'expected': 2219, 'actual': 999} in event['data']['differences']
    fake_ep['read_diff'] = False
    fake_ep['state'] = 8
    with db.SessionLocal() as session:
        row = session.get(Ticket, UUID(t['id']))
        ep_submit.sync_state(session, row)
        assert row.status == 'wait_rd' and row.ep_status == '已驳回'
    fake_ep['state'] = 3
    with db.SessionLocal() as session:
        row = session.get(Ticket, UUID(t['id']))
        ep_submit.sync_state(session, row)
        assert row.status == 'to_reply' and row.ep_status == '已解决'
    items = client.get('/api/tickets?view=all').json()['items']
    assert 'ep_updated' in next(x for x in items if x['id'] == t['id'])['attention']


def test_catalog_cache_customer_matching_and_version_normalization(client, fake_ep):
    from app.ep import catalog
    assert ep_submit.version_key(' LTS 9.26 ') == ep_submit.version_key('v9.26')
    assert ep_submit.version_key('【LTS】EasyData-V8.0') == ep_submit.version_key('EasyData-V8.0')
    assert catalog.customers(1077, '测试', 'lisi@corp.netease.com') == [{'id': 10, 'label': '测试客户'}]
    catalog.ticket_fields(1077, 'lisi@corp.netease.com')
    assert [x[1] for x in fake_ep['calls']].count('/api/subproduct/customfield/list4Ticket') == 1
    catalog.ticket_fields(1077, 'lisi@corp.netease.com', refresh=True)
    assert [x[1] for x in fake_ep['calls']].count('/api/subproduct/customfield/list4Ticket') == 2


def test_fail_closed_duplicate_lookup(client, fake_ep, monkeypatch):
    t = new_ticket(client, module='后台管理')
    original = ep_client.request
    def request(method, path, **kwargs):
        if path == '/api/ticket/listByPage/v2':
            raise ep_client.EpUnavailable('查重失败')
        return original(method, path, **kwargs)
    monkeypatch.setattr(ep_client, 'request', request)
    assert submit(client, t).status_code == 422
    assert not any(x[1] == '/api/ticket/add' for x in fake_ep['calls'])


def test_text_version_and_required_retry(client, fake_ep, monkeypatch):
    t = new_ticket(client, module='后台管理', body='实际现象：<错误>\n证据：第一行\n第二行')
    original = ep_client.request
    attempts = []
    def request(method, path, **kwargs):
        if path == '/api/subproduct/customfield/list4Ticket':
            return SimpleNamespace(json=lambda: {'code': 200, 'result': [
                {'id': 915, 'name': '描述', 'fieldkey': 'description', 'type': 3},
                {'id': 1566, 'name': '客户', 'fieldkey': 'x', 'type': 2,
                 'productCustomFieldValueVOList': [{'id': 10, 'customlabel': '测试客户'}]},
                {'id': 4345, 'name': '发现版本', 'fieldkey': 'x', 'type': 1}]})
        if path == '/api/ticket/add':
            attempts.append(dict(kwargs['json']))
            if len(attempts) == 1:
                return SimpleNamespace(json=lambda: {'code': 400, 'msg': '发现版本不能为空'})
        return original(method, path, **kwargs)
    monkeypatch.setattr(ep_client, 'request', request)
    r = submit(client, t, version_id=None, version_text='LTS9.26')
    assert r.status_code == 200 and len(attempts) == 2
    assert 'findVersionId' not in attempts[0] and attempts[1]['findVersionId'] == 0
    fields = json.loads(attempts[1]['customFieldValues'])
    assert fields[-1]['customfieldid'] == '4345' and fields[-1]['value'][0]['customvalue'] == 'LTS9.26'
    assert '&lt;错误&gt;' in fields[0]['value'][0]['customvalue'] and '第一行<br>第二行' in fields[0]['value'][0]['customvalue']


def test_sensitive_response_removed_before_storage():
    from app.ep.codec import sanitize_response
    raw = json.dumps({'code': 200, 'result': [{'productModule': {'id': 1}, 'ticketResponseUser':
                       {'email': 'a', 'realname': 'b', 'password': 'secret', 'mobile': 'secret'}}]}).encode()
    result = json.loads(sanitize_response('/api/module/list', raw))
    assert result['result'][0]['ticketResponseUser'] == {'email': 'a', 'realname': 'b'}
    raw = json.dumps({'code': 200, 'result': {'ticket': {'id': 1}, 'responseUser': {'email': 'c', 'password': 'secret'},
                                                'submitUser': {'mobile': 'secret'},
                                                'stateTimestampInfoList': [{'optUser': {'nick': 'd', 'password': 'secret'}}]}}).encode()
    cleaned = sanitize_response('/api/ticket/get', raw)
    assert b'secret' not in cleaned and json.loads(cleaned)['result']['responseUser'] == {'email': 'c'}
    raw = json.dumps({'code': 200, 'result': {'list': [{'submitUser': {'email': 'e', 'mobile': 'secret'}}]}}).encode()
    assert b'secret' not in sanitize_response('/api/ticket/listByPage/v2', raw)
    assert sanitize_response('/api/attachment/x', b'binary secret') == b'binary secret'


def test_reconcile_multiple_and_sweep(client, fake_ep):
    t = new_ticket(client, module='后台管理')
    fake_ep['error'] = 'timeout'
    assert submit(client, t).status_code == 202
    fake_ep['list'] = [{'id': 10, 'name': t['title']}, {'id': 11, 'name': t['title']}]
    ep_submit._last_sync = ep_submit.now()
    ep_submit.sweep_ep(ep_submit.now())
    with db.SessionLocal() as session:
        row = session.get(Ticket, UUID(t['id']))
        assert row.ep_submit_state == 'unknown'
        events = ep_submit.views.events_of(session, row)
        assert any(e.kind == 'ep_reconcile' and e.data['ep_ids'] == [10, 11] for e in events)


def test_files_and_oversize_images(client, fake_ep):
    big = upload(client, '大图.png')
    picture = upload(client, '小图.png')
    r = client.post('/api/attachments', files={'file': ('日志.txt', b'log', 'text/plain')})
    file_id = r.json()['id']
    from app.models import Attachment
    with db.SessionLocal() as session:
        session.get(Attachment, UUID(big)).size = 10 * 1024 * 1024 + 1
        session.commit()
    t = new_ticket(client, module='后台管理', attachment_ids=[big, picture, file_id])
    r = submit(client, t, notify=False)
    assert r.status_code == 200 and len(r.json()['submit']['warnings']) == 1
    assert '大图.png' in r.json()['submit']['warnings'][0]
    assert not fake_ep['notices']
    files = json.loads(fake_ep['created']['attachments'])
    assert len(files) == 1 and files[0]['name'] == '日志.txt' and files[0]['suffix'] == 'txt'
    assert len([x for x in fake_ep['calls'] if x[1] == '/api/upload']) == 2


def test_reconcile_truncated_results_never_unlocks(client, fake_ep, monkeypatch):
    t = new_ticket(client, module='后台管理')
    fake_ep['error'] = 'timeout'
    assert submit(client, t).status_code == 202
    set_ticket(t, ep_submit_at=ep_submit.now() - timedelta(minutes=6))
    original = ep_client.request
    def request(method, path, **kwargs):
        if path == '/api/ticket/listByPage/v2':
            return SimpleNamespace(json=lambda: {'code': 200, 'result': {'list': [], 'totalCount': 21}})
        return original(method, path, **kwargs)
    monkeypatch.setattr(ep_client, 'request', request)
    r = client.post(f"/api/tickets/{t['id']}/ep-reconcile")
    assert r.json()['submit']['state'] == 'unknown'


def test_malformed_lookup_never_submits_or_unlocks(client, fake_ep, monkeypatch):
    t = new_ticket(client, module='后台管理')
    original = ep_client.request
    def request(method, path, **kwargs):
        if path == '/api/ticket/listByPage/v2':
            return SimpleNamespace(json=lambda: {'code': 200, 'result': None})
        return original(method, path, **kwargs)
    monkeypatch.setattr(ep_client, 'request', request)
    assert submit(client, t).status_code == 422
    assert not any(x[1] == '/api/ticket/add' for x in fake_ep['calls'])


def test_reconcile_malformed_lookup_remains_unknown(client, fake_ep, monkeypatch):
    t = new_ticket(client, module='后台管理')
    fake_ep['error'] = 'timeout'
    assert submit(client, t).status_code == 202
    set_ticket(t, ep_submit_at=ep_submit.now() - timedelta(minutes=6))
    original = ep_client.request
    def request(method, path, **kwargs):
        if path == '/api/ticket/listByPage/v2':
            return SimpleNamespace(json=lambda: {'code': 200, 'result': None})
        return original(method, path, **kwargs)
    monkeypatch.setattr(ep_client, 'request', request)
    r = client.post(f"/api/tickets/{t['id']}/ep-reconcile")
    assert r.status_code == 422 and '不完整' in r.json()['detail']
    with db.SessionLocal() as session:
        assert session.get(Ticket, UUID(t['id'])).ep_submit_state == 'unknown'


def test_state_sync_compares_code_and_only_flags_actionable_states(client, fake_ep):
    t = new_ticket(client, module='后台管理')
    assert submit(client, t).status_code == 200
    fake_ep['state'] = 3
    with db.SessionLocal() as session:
        row = session.get(Ticket, UUID(t['id']))
        row.ep_status = '已解决'  # 名称相同但代码变化也要处理
        session.commit()
        ep_submit.sync_state(session, row)
        assert row.ep_state_code == 3 and row.status == 'to_reply'


def test_manual_change_does_not_sync_old_ep_id(client, fake_ep):
    t = new_ticket(client, module='后台管理')
    assert submit(client, t).status_code == 200
    r = client.post(f"/api/tickets/{t['id']}/ep", json={'ep_number': '456'})
    assert r.status_code == 200 and r.json()['ep_number'] == 'Ticket-456'
    with db.SessionLocal() as session:
        row = session.get(Ticket, UUID(t['id']))
        assert row.ep_id == 456 and row.ep_state_code is None
        assert row.ep_submit_state is None and row.ep_submit_context is None
    # 手工回填的单子按处理人邮箱同步；第一次只记状态不出事件，研发解决后转待回复客户
    with db.SessionLocal() as session:
        row = session.get(Ticket, UUID(t['id']))
        ep_submit.sync_state(session, row)
        assert row.ep_state_code == 1 and row.status == 'wait_rd'
        fake_ep['state'] = 3
        ep_submit.sync_state(session, row)
        assert row.status == 'to_reply'
    kinds = [e['kind'] for e in client.get(f"/api/tickets/{t['id']}").json()['events']]
    assert kinds.count('ep_status_changed') == 1
    s = new_ticket(client, kind='suggestion')
    client.post(f"/api/tickets/{s['id']}/ep", json={'ep_number': 'Advise-77'})
    with db.SessionLocal() as session:
        assert session.get(Ticket, UUID(s['id'])).ep_id is None


def test_sso_email_fallback_and_follow_up(client, fake_ep):
    from app.models import SsoAccount
    me = UUID(client.get('/api/auth/me').json()['id'])
    t = new_ticket(client, module='后台管理', kind='follow_up')
    with db.SessionLocal() as session:
        session.get(Staff, me).email = None
        session.commit()
    f = client.get(f"/api/tickets/{t['id']}/ep-form").json()
    assert not f['supported'] and '公司邮箱' in f['reason']
    # 团队设置没填邮箱：用绑定的公司账号的邮箱
    with db.SessionLocal() as session:
        session.add(SsoAccount(subject='lisi', staff_id=me, email='LiSi@corp.netease.com'))
        session.commit()
    f = client.get(f"/api/tickets/{t['id']}/ep-form").json()
    assert f['supported'] and f['submitter_email'] == 'lisi@corp.netease.com'
    r = submit(client, t)
    assert r.status_code == 200, r.text
    assert fake_ep['created']['submitEmail'] == 'lisi@corp.netease.com'
    assert all(kw.get('email') in (None, 'lisi@corp.netease.com') for _, _, kw in fake_ep['calls'])


def test_outsourced_mesg_email_can_submit():
    # 12-11 唐已杰：外包同事登录账号带的是 @mesg.corp.netease.com 邮箱，原来被当成没有公司邮箱
    from app.models import SsoAccount
    staff = SimpleNamespace(email=None, sso_account=SsoAccount(subject='wb', email='WB.TangYijie@mesg.corp.netease.com'))
    assert ep_submit.company_email(staff) == 'wb.tangyijie@mesg.corp.netease.com'
    for good in ('a@netease.com', 'a@corp.netease.com', 'a@mesg.corp.netease.com', 'wang.wu@vendor-example.com'):
        assert ep_submit.EMAIL_RE.fullmatch(good)
    for bad in ('a@', 'a@corp', '张三@corp.netease.com', 'a b@corp.netease.com'):
        assert not ep_submit.EMAIL_RE.fullmatch(bad)


def test_outsourced_email_can_submit(client, fake_ep):
    """外包同事：网易账号带的 mesg 域邮箱、团队设置里填的外包公司邮箱都能一键提。"""
    from app.models import SsoAccount
    me = UUID(client.get('/api/auth/me').json()['id'])
    t = new_ticket(client, module='后台管理', kind='follow_up')
    with db.SessionLocal() as session:
        session.get(Staff, me).email = None
        session.add(SsoAccount(subject='wb.wangwu', staff_id=me, email='wb.wangwu@mesg.corp.netease.com'))
        session.commit()
    f = client.get(f"/api/tickets/{t['id']}/ep-form").json()
    assert f['supported'] and f['submitter_email'] == 'wb.wangwu@mesg.corp.netease.com'
    r = client.patch(f'/api/staff/{me}', json={'email': 'Wang.Wu@vendor-example.com'})
    assert r.status_code == 200, r.text
    f = client.get(f"/api/tickets/{t['id']}/ep-form").json()
    assert f['supported'] and f['submitter_email'] == 'wang.wu@vendor-example.com'
    r = submit(client, t)
    assert r.status_code == 200, r.text
    assert fake_ep['created']['submitEmail'] == 'wang.wu@vendor-example.com'


def test_ep_unknown_email_reason(client, fake_ep, monkeypatch):
    """邮箱填错（EP 里没这个人）：弹窗说清是哪个邮箱、去哪改。"""
    me = client.get('/api/auth/me').json()['id']
    client.patch(f'/api/staff/{me}', json={'email': 'typo@vendor-example.com'})
    t = new_ticket(client, module='后台管理', kind='follow_up')
    monkeypatch.setattr(ep_client, 'request', lambda method, path, **kw: SimpleNamespace(
        json=lambda: {'code': 402, 'msg': '对应用户不存在'}))
    catalog._cache.clear()
    f = client.get(f"/api/tickets/{t['id']}/ep-form").json()
    assert not f['supported'] and 'typo@vendor-example.com' in f['reason'] and '团队设置' in f['reason']


def test_staff_email_format_checked(client):
    me = client.get('/api/auth/me').json()['id']
    for bad in ('zhangsan@', '张三@corp', 'zhangsan'):
        r = client.patch(f'/api/staff/{me}', json={'email': bad})
        assert r.status_code == 422, bad
    assert client.patch(f'/api/staff/{me}', json={'email': ' wb.li@mesg.corp.netease.com '}).json()['email'] == 'wb.li@mesg.corp.netease.com'
    assert client.patch(f'/api/staff/{me}', json={'email': ''}).json()['email'] is None


def ticket_like(body):
    return SimpleNamespace(customer='平安产险', customer_version='lts10.3', product='知数', module='智能问答',
                           category='功能异常', body=body)


def test_description_keeps_free_text_body():
    body = ('客户在智能问答里问「上月保费」，返回空结果。\n复现：\n1. 打开智能问答\n2. 输入 **上月保费**\n\n'
            '已确认权限正常，<script> 不应执行')
    desc = ep_submit.description(ticket_like(body), [('https://img.invalid/a.png', 'a.png')])
    assert '<strong>客户：</strong>平安产险' in desc and '<strong>问题类别：</strong>功能异常' in desc
    assert '返回空结果。<br><strong>复现：</strong><br>1. 打开智能问答<br>2. 输入 <strong>上月保费</strong>' in desc
    assert '<p>已确认权限正常，&lt;script&gt; 不应执行</p>' in desc and '<script>' not in desc
    assert desc.endswith('<p><img src="https://img.invalid/a.png" alt="a.png"></p>')
    assert ep_submit.text_length(desc) > len('客户在智能问答里问上月保费返回空结果')


def test_description_keeps_text_before_sections_and_places_images():
    body = '客户反馈很急，今天要答复。\n场景：月底对账\n实际现象：打开报 500\n证据：见截图\n处理诉求：请定位'
    desc = ep_submit.description(ticket_like(body), [('https://img.invalid/a.png', 'a.png')])
    order = [desc.index(x) for x in ('客户反馈很急', '<strong>场景：</strong>', '<strong>证据：</strong>见截图',
                                       '<img ', '<strong>处理诉求：</strong>请定位')]
    assert order == sorted(order)


def test_verify_flags_truncated_description(client, fake_ep):
    t = new_ticket(client, module='后台管理')
    assert submit(client, t).status_code == 200
    with db.SessionLocal() as session:
        context = session.get(Ticket, UUID(t['id'])).ep_submit_context
    assert context['description_chars'] > 0
    assert ep_submit.verify(123, context)[0] == []
    fields = json.loads(fake_ep['created']['customFieldValues'])
    fields[0]['value'][0]['customvalue'] = '<p>只剩一行</p>'
    fake_ep['created']['customFieldValues'] = json.dumps(fields)
    differences = ep_submit.verify(123, context)[0]
    assert [d['field'] for d in differences] == ['description']


def test_description_free_labels_and_indent():
    body = '问题：\n会话一直被占用\n\n现场临时处理（不换包）：\n第 97 行后加：\n    return {lost: true}; // TEMP'
    desc = ep_submit.description(ticket_like(body), [])
    assert '<p><strong>问题：</strong><br>会话一直被占用</p>' in desc
    assert '<strong>现场临时处理（不换包）：</strong><br>第 97 行后加：<br>&nbsp;&nbsp;&nbsp;&nbsp;return {lost: true}; // TEMP' in desc


def test_rebind_during_sync_drops_old_status(client, fake_ep, monkeypatch):
    """同步线程刚查 123，另一边把单号改成 456：123 查回来的「已解决」不能记到 456 上。"""
    t = new_ticket(client, module='后台管理')
    assert submit(client, t).status_code == 200
    real = catalog.call

    def call(method, path, **kw):
        if path == '/api/ticket/get' and kw.get('purpose') == '同步工单状态':
            assert client.post(f"/api/tickets/{t['id']}/ep", json={'ep_number': '456'}).status_code == 200
            fake_ep['state'] = 3
        return real(method, path, **kw)

    monkeypatch.setattr(catalog, 'call', call)
    with db.SessionLocal() as session:
        row = session.get(Ticket, UUID(t['id']))
        assert row.ep_id == 123
        ep_submit.sync_state(session, row)
    with db.SessionLocal() as session:
        row = session.get(Ticket, UUID(t['id']))
        assert row.ep_id == 456 and row.status == 'wait_rd' and row.ep_state_code is None


@pytest.mark.parametrize('problem', ['customer', 'module', 'readback'])
def test_reconcile_same_name_but_not_matching_is_only_listed(client, fake_ep, problem, monkeypatch):
    """超时后 EP 上只有一张同名单：客户、模块对不上或回读失败，都只列出来请人确认，不绑定、不转等研发、不通知。"""
    t = new_ticket(client, module='后台管理')
    fake_ep['error'] = 'timeout'
    assert submit(client, t).status_code == 202
    with db.SessionLocal() as session:
        ctx = session.get(Ticket, UUID(t['id'])).ep_submit_context
    customer = 11 if problem == 'customer' else 10
    fake_ep['created'] = {'name': t['title'], 'moduleId': ctx['moduleId'], 'level': ctx['level'],
                          'customFieldValues': ep_submit.custom_values({'description': {'id': 915}, 'customer': {'id': 1566}},
                                                                       customer, '别的客户', '<p>' + '正' * ctx['description_chars'] + '</p>', '')}
    fake_ep['read_diff'] = problem == 'module'
    if problem == 'readback':
        original = ep_client.request
        def request(method, path, **kwargs):
            if path == '/api/ticket/get':
                raise ep_client.EpTimeout('请求超时')
            return original(method, path, **kwargs)
        monkeypatch.setattr(ep_client, 'request', request)
    fake_ep['list'] = [{'id': 456, 'name': t['title'], 'state': 1, 'stateName': '新建'}]
    for _ in range(2):
        r = client.post(f"/api/tickets/{t['id']}/ep-reconcile")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body['submit']['state'] == 'unknown' and body['ep_number'] is None and body['status'] == 'doing'
        assert [c['id'] for c in body['submit']['candidates']] == [456] and body['submit']['candidates'][0]['mismatch']
    notes = [e for e in body['events'] if e['kind'] == 'ep_reconcile']
    assert len(notes) == 1 and 'Ticket-456' in notes[0]['text'] and '没有自动记下' in notes[0]['text']
    expected = {'customer': '客户对不上', 'module': '模块对不上', 'readback': '回读不到内容'}[problem]
    assert expected in notes[0]['text']
    assert not fake_ep['notices']
    # 同事看过确认就是这张：照常回填
    filed = client.post(f"/api/tickets/{t['id']}/ep", json={'ep_number': 'Ticket-456'})
    assert filed.status_code == 200 and filed.json()['ep_number'] == 'Ticket-456' and filed.json()['status'] == 'wait_rd'


def data_platform_fields(fake_ep):
    opts = lambda *pairs: [{'id': i, 'customlabel': label, 'customvalue': label} for i, label in pairs]
    fake_ep['fields'] = [
        {'id': 915, 'name': '描述', 'fieldkey': 'description', 'type': 3, 'required': 2, 'system': 1},
        {'id': 1566, 'name': '客户', 'fieldkey': 'customField_10213', 'type': 2, 'required': 1, 'system': 2,
         'productCustomFieldValueVOList': [{'id': 10, 'customlabel': '测试客户'}]},
        {'id': 7289, 'name': '发现问题版本', 'fieldkey': 'customField_10256', 'type': 2, 'required': 1, 'system': 2,
         'productCustomFieldValueVOList': opts((54016, '【Hotfix】EasyData-V7.0-Hotfix02'), (54017, 'EasyData-V8.0'))},
        {'id': 1113, 'name': '严重程度', 'fieldkey': 'customField_10192', 'type': 2, 'required': 1, 'system': 2,
         'productCustomFieldValueVOList': opts((2332, '严重(critical)'), (2333, '重要(major)'), (2334, '正常(normal)'))},
        {'id': 1114, 'name': 'bug分类', 'fieldkey': 'customField_10191', 'type': 2, 'required': 2, 'system': 2,
         'productCustomFieldValueVOList': opts((2338, '功能实现缺陷'),)},
    ]


SECTIONS = {'version': 'EasyData-V8.0', 'summary': '调度任务一直排队', 'detail': '场景：每天凌晨的任务\n\n实际现象：一直排队不跑'}


def test_data_platform_custom_version_and_required_severity(client, fake_ep):
    """数据中台（EP 933）的版本字段叫「发现问题版本」，是自定义下拉；「严重程度」也必填（泡泡 #58 楚展航：提交时才报缺版本）。
    12-17 易永洁和王松定：严重程度默认正常（不按优先级），负责人留空要人选，模块要人确认，描述按样板三段。"""
    data_platform_fields(fake_ep)
    t = new_ticket(client, product='数据中台', module='后台管理', priority='P1')
    f = client.get(f"/api/tickets/{t['id']}/ep-form").json()
    assert f['supported'] and f['version']['mode'] == 'custom' and f['version']['label'] == '发现问题版本'
    assert [v['id'] for v in f['version']['options']] == [54016, 54017] and f['version']['selected_id'] is None
    assert [(x['name'], x['selected_id']) for x in f['extras']] == [('严重程度', 2334)]  # 选填的 bug分类 不出来；P1 也预选「正常」
    assert f['template'] and f['module_confirm'] and f['module_id'] == 2219 and not f['module_guessed']
    assert f['handler_email'] is None and '处理人' in f['missing'] and '版本' in f['missing']
    assert f['target']['sub_product_id'] == 933 and [o['id'] for o in f['target']['options']] == [933, 932, 1077, 1078]
    assert f['sections'] == {'version': 'LTS9.26\n生产', 'summary': '报表 500',
                             'detail': '场景：问答\n实际现象：打开报表报 500\n预期结果：恢复\n影响范围：一人\n证据：截图\n处理诉求：排查原因'}

    ok = dict(sections=SECTIONS, module_confirmed=True, extras={'1113': 2334})
    r = submit(client, t, **ok | {'version_id': None})
    assert r.status_code == 422 and r.json()['detail'] == '请选择发现问题版本'
    r = submit(client, t, **ok | {'version_id': 54017, 'extras': {}})
    assert r.status_code == 422 and r.json()['detail'] == '请选择严重程度'
    r = submit(client, t, **ok | {'version_id': 54017})
    assert r.status_code == 200, r.text
    payload = fake_ep['created']
    assert 'findVersionId' not in payload and payload['subProductId'] == 933
    assert payload['submitEmail'] == 'lisi@corp.netease.com'
    values = {int(v['customfieldid']): v['value'][0] for v in json.loads(payload['customFieldValues'])}
    assert values[7289]['customfieldvalueid'] == 54017 and values[7289]['customvalue'] == 'EasyData-V8.0'
    assert values[1113]['customfieldvalueid'] == 2334 and values[1113]['customvalue'] == '正常(normal)'
    assert 1114 not in values
    assert values[915]['customvalue'] == ('<h3>1、版本</h3><p>EasyData-V8.0</p><h3>2、问题概要：</h3><p>调度任务一直排队</p>'
                                          '<h3>3、问题详情：</h3><p>场景：每天凌晨的任务</p><p>实际现象：一直排队不跑</p>')


def test_data_platform_template_rules(client, fake_ep):
    """三段缺一段、模块没确认都不能提；报告人可以改；子产品只能在开发支持里换。"""
    data_platform_fields(fake_ep)
    t = new_ticket(client, product='数据中台', module='后台管理', customer_version='',
                   body='场景：问答\n环境与版本：【待补充：版本】\n实际现象：【待补充：现象】')
    f = client.get(f"/api/tickets/{t['id']}/ep-form").json()
    assert f['sections'] == {'version': '', 'summary': '报表 500', 'detail': '场景：问答'}
    assert '版本' in f['missing']  # 第一段空着

    base = dict(version_id=54017, extras={'1113': 2334}, module_confirmed=True)
    r = submit(client, t, **base | {'sections': SECTIONS | {'version': '【待补充：版本】', 'detail': ' '}})
    assert r.status_code == 422 and r.json()['detail'] == '请补充：版本、问题详情'
    r = submit(client, t, **base | {'sections': SECTIONS, 'module_confirmed': False})
    assert r.status_code == 422 and r.json()['detail'] == '请补充：确认处理模块'
    r = submit(client, t, **base | {'sections': SECTIONS, 'handler_email': ''})
    assert r.status_code == 422 and '处理人' in r.json()['detail']
    r = submit(client, t, **base | {'sections': SECTIONS, 'sub_product_id': 240})
    assert r.status_code == 422 and r.json()['detail'] == '不能提到这个子产品'
    r = submit(client, t, **base | {'sections': SECTIONS, 'submit_email': 'not an email'})
    assert r.status_code == 422 and '报告人' in r.json()['detail']
    assert client.get(f"/api/tickets/{t['id']}/ep-form", params={'sub_product_id': 240}).status_code == 422

    r = submit(client, t, **base | {'sections': SECTIONS, 'submit_email': 'wangsong', 'sub_product_id': 1077})
    assert r.status_code == 200, r.text
    payload = fake_ep['created']
    assert payload['submitEmail'] == 'wangsong@corp.netease.com' and payload['subProductId'] == 1077
    assert payload['responseEmail'] == 'rd@corp.netease.com'


def test_data_platform_module_guess(client, fake_ep, fake_llm):
    """工单里的模块和 EP 对不上时 AI 先猜一个；猜的名字不在 EP 模块里就留空。"""
    from app.tickets.schemas import ModuleGuess
    data_platform_fields(fake_ep)
    t = new_ticket(client, product='数据中台', module='调度')
    fake_llm.results[ModuleGuess] = ModuleGuess(module='后台管理')
    f = client.get(f"/api/tickets/{t['id']}/ep-form").json()
    assert f['module_id'] == 2219 and f['module_guessed'] and f['handler_email'] is None
    assert any(kind is ModuleGuess for kind, _ in fake_llm.generated)

    ep_submit._module_guesses.clear()
    fake_llm.results[ModuleGuess] = ModuleGuess(module='编出来的模块')
    f = client.get(f"/api/tickets/{t['id']}/ep-form").json()
    assert f['module_id'] is None and '模块' in f['missing']


def test_other_products_keep_old_rules(client, fake_ep):
    """不是数据中台的照旧：带模块默认处理人，不出子产品选项，不要三段。"""
    t = new_ticket(client, module='后台管理')
    f = client.get(f"/api/tickets/{t['id']}/ep-form").json()
    assert not f['template'] and f['sections'] is None and f['target']['options'] == []
    assert f['handler_email'] == 'rd@corp.netease.com'
    assert client.get(f"/api/tickets/{t['id']}/ep-form", params={'sub_product_id': 933}).status_code == 422


def test_data_platform_version_ignores_bracket_prefix(client, fake_ep):
    """EP 里的版本名带【LTS】【Hotfix】前缀，工单里照常写的版本也能自动选上（12-17 测试单 Ticket-46469 要手选）。"""
    data_platform_fields(fake_ep)
    t = new_ticket(client, product='数据中台', module='后台管理', customer_version='EasyData-V7.0-Hotfix02')
    f = client.get(f"/api/tickets/{t['id']}/ep-form").json()
    assert f['version']['selected_id'] == 54016


def test_stale_suggestion_form_does_not_create_ticket(client, fake_ep):
    t = new_ticket(client, module='后台管理', kind='suggestion')
    path = f"/api/tickets/{t['id']}"
    assert client.patch(path, json={'kind': 'rd_support'}).status_code == 200
    for fields in [{'revision': 'old'}, {'project_id': 1}, {'dismissed_matches': []}]:
        assert submit(client, t, **fields).status_code == 409
    assert not fake_ep['created']
    assert submit(client, t).status_code == 200
    assert client.patch(path, json={'kind': 'follow_up'}).status_code == 200
    assert client.patch(path, json={'kind': 'suggestion'}).status_code == 409
