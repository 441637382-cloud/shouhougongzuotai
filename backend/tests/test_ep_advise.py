"""只使用隔离工作台和模拟 EP，测试建议提交生命周期。"""
import json
from uuid import UUID

import pytest

from app import db, popo
from app.config import settings
from app.ep import catalog, client as transport
from app.models import Staff, Ticket
from tests.test_ticket_popo import new_ticket, upload


@pytest.fixture
def ep(client, monkeypatch):
    monkeypatch.setattr(settings, 'ep_transport', 'direct')
    monkeypatch.setattr(popo, 'send', lambda *a, **k: pytest.fail('不得通知'))
    catalog._cache.clear()
    with db.SessionLocal() as session:
        actor = session.get(Staff, UUID(client.get('/api/auth/me').json()['id']))
        actor.email = 'owner@example.com'
        session.commit()
    work = {'calls': [], 'creates': [], 'matches': [], 'sp': 241, 'uploads': []}

    def request(method, path, **kw):
        work['calls'].append(path)
        assert kw['email'] == 'owner@example.com'
        sp = work['sp']
        if path == '/api/subproduct/customfield/list4Advise':
            assert kw['params'] == {'subProductId': sp}
            result = [{'name': '描述', 'id': 915, 'fieldkey': 'description'},
                      {'name': '项目', 'fieldkey': 'projectId', 'required': 1},
                      {'name': '客户', 'id': 12, 'fieldkey': 'customField_1', 'required': 1, 'type': 2,
                       'productCustomFieldValueVOList': [{'id': 13, 'customlabel': '测试客户'}]},
                      {'name': '是否承诺时间', 'id': 14, 'fieldkey': 'customField_2', 'required': 1, 'type': 2,
                       'productCustomFieldValueVOList': [{'id': 15, 'customlabel': '否'}]}]
            if work.get('unsupported'):
                result.append({'fieldkey': 'new', 'name': '新字段', 'required': 1, 'type': 3})
        elif path == '/api/project/listByPage':
            assert kw['json']['productId'] == [144] and kw['json']['subProductId'] == [sp]
            result = {'list': [{'id': n, 'title': '演示项目', 'product': {'id': 144}, 'subProduct': {'id': sid},
                                'statusName': status} for n, sid, status in
                               [(1, sp, '新建'), (2, sp, '结项'), (3, 932, '新建')]], 'totalCount': 3}
        elif path == '/api/module/list':
            assert kw['json']['subProductId'] == sp
            result = [{'productModule': {'id': 11, 'name': '报告'},
                       'responseUser': {'email': 'dev@example.com', 'realname': '研发'}}]
        elif path.endswith('/listByPage/v2'):
            if work.get('incomplete'):
                raise transport.EpTimeout()
            rows = work['matches'] if 'requirement' in path else []
            result = {'totalCount': len(rows), 'list': rows}
        elif path == '/api/upload':
            work['uploads'].append(kw['files'][0]['filename'])
            result = {'url': 'https://example.test/upload.png'}
        elif path == '/api/advise/add':
            payload = kw['json']
            assert method == 'POST'
            work['creates'].append(payload)
            if work.get('during'):
                work['during']()
            if work.get('error'):
                raise work['error']
            result = work.get('ident', 42)
        elif path == '/api/advise/get':
            if work.get('unreadable'):
                raise transport.EpTimeout()
            data = work['creates'][0]
            values = json.loads(data['custom_field_values'])
            result = {'advise': {'id': 42, 'subProductId': sp, 'productid': 144, 'moduleid': 11, 'projectId': 1,
                                 'level': data['level'], 'isDeleted': 0, 'name': work.get('title', data['name'])},
                      'stateName': '新建', 'responseUser': {'email': 'dev@example.com'},
                      'submitUser': {'email': 'owner@example.com'}, 'attachmentCount': len(json.loads(data.get('attachments', '[]'))),
                      'adviseCustomFieldRelationInfoList': [
                          {'adviseCustomFieldRelation': {'customfieldid': int(f['customfieldid']), **f['value'][0]}}
                          for f in values]}
        else:
            pytest.fail(path)
        return type('Response', (), {'json': lambda _: {'code': 200, 'result': result}})()

    monkeypatch.setattr(transport, 'request', request)
    yield work
    catalog._cache.clear()


def create(client, **extra):
    params = dict(title='【测试客户】【有数BI/报告】报表推送格式增加 CSV', kind='suggestion', product='有数BI',
                  module='报告', body='场景：推送\n痛点：格式不足\n期望效果：CSV\n收益：兼容\n验收标准：能打开')
    ticket = new_ticket(client, **(params | extra))
    return '/api/tickets/' + ticket['id']


def form(client, path):
    r = client.get(path + '/ep-form').json()
    assert r['supported'] and r['advise'] and r['projects'] == [{'id': 1, 'name': '演示项目'}]
    assert not r['project_id'] and r['customer']['selected']['id'] == 13
    assert r['extras'][0]['selected_id'] is None
    return {'revision': r['revision'], 'project_id': 1, 'module_id': 11, 'handler_email': 'dev@example.com',
            'customer_id': 13, 'customer_label': '测试客户', 'extras': {'14': 15}, 'notify': False}


def test_submit_images_and_file_once(client, ep):
    a, b = upload(client), upload(client, '已删除.png')
    f = client.post('/api/attachments', files={'file': ('说明.txt', b'example', 'text/plain')}).json()['id']
    path = create(client, attachment_ids=[a, b, f])
    assert client.delete(f'{path}/attachments/{b}').status_code == 200
    data = form(client, path)
    assert client.get(path + '/ep-customers?q=测试').json()[0]['id'] == 13
    r = client.post(path + '/ep-submit', json=data)
    assert r.status_code == 200, r.text
    detail = r.json()
    assert detail['status'] == 'wait_rd' and detail['ep_submit_state'] == 'created'
    assert detail['ep_url'].endswith('/advisedetail/Feedback-42') and not detail['notify']
    assert client.get(path).json()['ep_number'] == 'Feedback-42'
    assert client.post(path + '/ep-submit', json=data).status_code == 422
    assert client.post(path + '/ep', json={'ep_number': 'Advise-43'}).status_code == 409
    assert len(ep['creates']) == 1 and sorted(ep['uploads']) == sorted(['报错.png', '说明.txt'])
    payload = ep['creates'][0]
    assert payload['projectId'] == '1' and payload['subproductid'] == 241 and payload['moduleid'] == 11
    assert payload['submitemail'] == 'owner@example.com'
    assert 'LTS9.26' in payload['description'] and payload['description'].count('<img ') == 1
    assert json.loads(payload['attachments'])[0]['name'] == '说明.txt'
    with db.SessionLocal() as session:
        assert session.get(Ticket, UUID(detail['id'])).ep_id is None


@pytest.mark.parametrize('change', [
    {'revision': 'old'}, {'project_id': 2}, {'project_id': 3}, {'handler_email': ''}, {'customer_id': 10},
    {'module_id': 222}, {'extras': {}}, {'extras': {'14': 14}}, {'ignore_duplicates': True},
    {'submit_email': 'other@example.com'}, {'sub_product_id': 932}, {'version_text': '猜测'},
])
def test_fields(client, ep, change):
    path = create(client)
    assert client.post(path + '/ep-submit', json=form(client, path) | change).status_code in (409, 422)
    assert not ep['creates']


def test_mandatory_new_field_blocks(client, ep):
    path = create(client)
    data = form(client, path)
    ep['unsupported'] = True
    assert client.post(path + '/ep-submit', json=data).status_code == 422
    assert not ep['creates']


def test_pending_and_missing_version(client, ep):
    path = create(client, assignee_id=None, customer_version='')
    assert client.get(path + '/ep-matches').json()['complete']
    assert client.post(path + '/ep-submit', json={}).status_code in (403, 409)
    assert not ep['creates']


def test_recheck_and_no_ignore(client, ep):
    path = create(client)
    data = form(client, path)
    ep['incomplete'] = True
    assert client.post(path + '/ep-submit', json=data).status_code == 409
    ep['incomplete'] = False
    ep['matches'] = [{'id': 9, 'name': '【测试客户】报表推送格式增加 CSV', 'productid': 144,
                      'issueId': 'Feature-9', 'subProductId': 241, 'stateName': '新建'}]
    for extra in ({}, {'dismissed_matches': ['Feature-9']}):
        assert client.post(path + '/ep-submit', json=data | extra).status_code == 409
    assert not ep['creates']


@pytest.mark.parametrize('error', [transport.EpTimeout(), transport.EpUnavailable(), catalog.EpApiError(500, '故障'), ValueError()])
def test_unknown_never_replays(client, ep, error):
    path = create(client)
    data = form(client, path)
    ep['error'] = error
    r = client.post(path + '/ep-submit', json=data)
    assert r.status_code == 202 and r.json()['state'] == 'unknown'
    assert client.post(path + '/ep-reconcile').json()['submit']['state'] == 'unknown'
    assert client.post(path + '/ep', json={'ep_number': 'Advise-42'}).status_code == 409
    assert client.post(path + '/ep-submit', json=data).status_code == 409
    assert client.post(path + '/comments', json={'text': '已请管理员核查回执'}).status_code == 200
    assert client.patch(path, json={'title': '修改后重试'}).status_code == 409
    assert len(ep['creates']) == 1


@pytest.mark.parametrize('change', [{'unreadable': True}, {'title': '不同标题'}])
def test_readback_difference(client, ep, change):
    ep.update(change)
    path = create(client)
    r = client.post(path + '/ep-submit', json=form(client, path)).json()
    assert r['ep_number'] == 'Feedback-42' and r['ep_submit_state'] == 'unverified'
    assert len(ep['creates']) == 1


def test_race_same_ticket_and_same_draft(client, ep):
    path, twin = create(client), create(client)
    data = form(client, path)
    other = form(client, twin)
    def overlap():
        assert client.post(path + '/ep-submit', json=data).status_code == 409
        assert client.post(twin + '/ep-submit', json=other).status_code == 409
    ep['during'] = overlap
    assert client.post(path + '/ep-submit', json=data).status_code == 200
    assert len(ep['creates']) == 1


def test_explicit_rejection_and_retry(client, ep):
    path = create(client)
    ep['error'] = catalog.EpApiError(400, '缺少字段')
    assert client.post(path + '/ep-submit', json=form(client, path)).status_code == 422
    del ep['error']
    assert client.post(path + '/ep-submit', json=form(client, path)).status_code == 200
    assert len(ep['creates']) == 2


@pytest.mark.parametrize('product,sp', [('数据中台', 240), ('指标平台', 241), ('知数', 241)])
def test_product_routes(client, ep, product, sp):
    ep['sp'] = sp
    opts = client.get('/api/tickets/options').json()
    module = (opts['modules'][product] or ['后台'])[0]
    path = create(client, product=product, module=module)
    r = client.post(path + '/ep-submit', json=form(client, path))
    assert r.status_code == 200, r.text
    assert ep['creates'][0]['subproductid'] == sp


def test_possible_changed_after_review(client, ep):
    path = create(client)
    data = form(client, path)
    ep['matches'] = [{'id': 10, 'name': '【测试客户】报表推送格式增加 CSV 和 PDF', 'productid': 144,
                      'issueId': 'Feature-10', 'subProductId': 241, 'stateName': '新建'}]
    assert client.post(path + '/ep-submit', json=data | {'dismissed_matches': ['Feature-9']}).status_code == 409
    assert not ep['creates']
    assert client.post(path + '/ep-submit', json=data | {'dismissed_matches': ['Feature-10']}).status_code == 200
