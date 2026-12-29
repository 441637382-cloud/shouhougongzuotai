"""脱敏模拟 EP 列表、详情与工作台关联，所有网络调用均由测试替换。"""
from uuid import UUID

import pytest
from fastapi import HTTPException
from sqlalchemy import select, update

from app import db
from app.config import settings
from app.ep import catalog, client as ep_client
from app.models import Role, Staff, Ticket, TicketEvent
from app.tickets import ep_match


CSV = '【V10.7】【BI报告】BI报告推送的附件类型支持选择csv【某客户，lts 】'
ENCRYPT = '【V10.7】【BI报告】推送的附件需要加密【某客户，lts 】'


def entry(ident, title=CSV, kind='Feature', **values):
    return dict(id=ident, name=title, productid=144, subProductId=241, state=1,
                issueId=f'{kind}-{ident}', stateName='新建', url='https://example.invalid/', **values)


@pytest.fixture
def match(client, monkeypatch):
    monkeypatch.setattr(settings, 'ep_transport', 'direct')
    calls = []
    pages = {'requirement': [entry(1), entry(2, ENCRYPT)], 'advise': []}
    detail = {}
    def request(method, path, **kw):
        calls.append((method, path))
        assert kw['email'] == 'me@example.com'
        endpoint = path.split('/')[2]
        rows = pages[endpoint]
        if path == f'/api/{endpoint}/listByPage/v2':
            assert method == 'POST'
            q = kw['json']
            assert q['subProductId'] == [241] and q['name']
            selected = [r for r in rows if q['name'].casefold() in r['name'].casefold()]
            start = q['offset']
            return {'list': selected[start:start + q['limit']], 'totalCount': len(selected)}
        assert method == 'GET' and path == f'/api/{endpoint}/get'
        row = next(r for r in rows if r['id'] == kw['params']['id'])
        return {endpoint: {**row, 'isDeleted': 0, **detail}, 'stateName': '已受理'}
    monkeypatch.setattr(catalog, 'call', request)
    with db.SessionLocal() as session:
        staff = session.get(Staff, UUID(client.get('/api/auth/me').json()['id']))
        staff.email = 'me@example.com'
        ticket = Ticket(number='T123', source='manual', title='【某客户】【有数BI/报告】BI报告推送的附件类型支持选择 CSV',
                        customer='某客户', product='有数BI', kind='suggestion', module='报告',
                        status='doing', assignee_id=staff.id, created_by=staff.name)
        session.add(ticket)
        session.commit()
        yield (session, ticket, staff), pages, detail, calls


def test_two_related_features_and_old_feedback_stay_separate(match):
    ctx, pages, detail, calls = match
    session, ticket, staff = ctx
    # 跨类型数字相同、相同主题不同客户、同客户不同事项。
    pages['advise'] += [entry(1, CSV, 'Feedback'), entry(3, CSV.replace('某客户', '另某客户'), 'Feedback')]
    result = ep_match.search(*ctx)
    assert result['complete']
    assert [(r['kind'], r['confidence']) for r in result['candidates']] == [('Feature', 'high'), ('Feedback', 'high')]
    for r in result['candidates']:
        assert r['url'].startswith('https://overmind-project.netease.com/v2/my_workbench/')
        assert 'example.invalid' not in str(r)
    assert ticket.ep_number is None and session.scalar(select(TicketEvent)) is None
    ticket.title = '【某客户】推送的附件需要加密'
    session.commit()
    result = ep_match.search(*ctx)
    assert [(r['kind'], r['id']) for r in result['candidates']] == [('Feature', 2)]
    ep_match.link(*ctx, 'Feature', 2, ENCRYPT)
    session.commit()
    assert ticket.ep_number == 'Feature-2' and ticket.ep_id is None
    assert ticket.status == 'wait_rd' and ticket.ep_status == '已受理'
    assert ticket.ep_submit_state == 'linked' and ticket.ep_filed_by == staff.name
    with pytest.raises(HTTPException):
        ep_match.link(*ctx, 'Feature', 2, ENCRYPT)
    assert len(session.scalars(select(TicketEvent).where(TicketEvent.kind == 'ep_filed')).all()) == 1
    assert calls[-1] == ('GET', '/api/requirement/get')


def test_multiple_same_name_require_explicit_selection(match):
    ctx, pages, detail, calls = match
    pages['requirement'].append(entry(8))
    assert len(ep_match.search(*ctx)['candidates']) == 2
    assert ctx[1].ep_number is None
    for args in [('Feature', 2, ENCRYPT), ('Feature', 8, '过时标题'), ('Feedback', 8, CSV),
                 ('Ticket', 8, CSV), ('Feature', True, CSV), ('https://example.invalid', 8, CSV)]:
        with pytest.raises(HTTPException):
            ep_match.link(*ctx, *args)
    assert all(method == 'POST' for method, _ in calls)
    ep_match.link(*ctx, 'Feature', 8, CSV)
    assert ctx[1].ep_number == 'Feature-8'


def test_permission_status_and_accepted_ticket(match):
    ctx, pages, detail, calls = match
    session, t, staff = ctx
    staff.role = Role.SUPPORT
    t.assignee_id = None
    with pytest.raises(HTTPException) as exc:
        ep_match.search(*ctx)
    assert exc.value.status_code == 403 and not calls
    t.status = 'new'
    assert ep_match.search(*ctx)['complete']
    with pytest.raises(HTTPException):
        ep_match.link(*ctx, 'Feature', 1, CSV)
    t.assignee_id = staff.id
    for role, status, kind in [(Role.DEVELOPER, 'doing', 'suggestion'), (Role.ADMIN, 'closed', 'suggestion'),
                               (Role.ADMIN, 'doing', 'rd_support')]:
        staff.role, t.status, t.kind = role, status, kind
        with pytest.raises(HTTPException):
            ep_match.search(*ctx)


@pytest.mark.parametrize('changed', [dict(subProductId=240), dict(productid=0), dict(name='另一条需求'),
                                     dict(id=2), dict(isDeleted=1)])
def test_detail_changed_fails_closed(match, changed):
    ctx, pages, detail, calls = match
    detail.update(changed)
    with pytest.raises(HTTPException) as exc:
        ep_match.link(*ctx, 'Feature', 1, CSV)
    assert exc.value.status_code == 409 and ctx[1].ep_number is None


def test_broken_pages_and_auth_failure_never_mean_no_match(match, monkeypatch):
    ctx, pages, detail, calls = match
    for bad in [None, {}, {'list': [], 'totalCount': 1}, {'list': [entry(3)]},
                {'list': [entry(4, kind='Feedback')], 'totalCount': 1},
                {'list': [entry(5), entry(5)], 'totalCount': 2}]:
        monkeypatch.setattr(catalog, 'call', lambda *args, **kw: bad)
        assert not ep_match.search(*ctx)['complete']
    def offline(*args, **kw):
        raise ep_client.EpHttpError(401, 'internal private info')
    monkeypatch.setattr(catalog, 'call', offline)
    result = ep_match.search(*ctx)
    assert not result['complete'] and 'private' not in str(result)
    with pytest.raises(HTTPException):
        ep_match.link(*ctx, 'Feature', 1, CSV)


def test_next_page_and_cap(match, monkeypatch):
    ctx, pages, detail, calls = match
    monkeypatch.setattr(ep_match, '_PAGE_SIZE', 1)
    assert len(ep_match.search(*ctx)['candidates']) == 1
    pages['requirement'].extend([entry(9), entry(10)])
    assert not ep_match.search(*ctx)['complete']


def test_unknown_only_exact_proposal(match):
    ctx, pages, detail, calls = match
    session, ticket, staff = ctx
    pages['advise'].extend([entry(3, CSV, 'Feedback'), entry(4, ticket.title, 'Feedback')])
    ticket.ep_submit_state = 'unknown'
    ticket.ep_submit_context = {'name': ticket.title}
    session.commit()
    for args in [('Feature', 1, CSV), ('Feedback', 3, CSV)]:
        with pytest.raises(HTTPException):
            ep_match.link(*ctx, *args)
    ep_match.link(*ctx, 'Feedback', 4, ticket.title)
    assert ticket.ep_number == 'Feedback-4' and ticket.ep_id is None


def test_racing_submit_cannot_be_overwritten(match, monkeypatch):
    ctx, pages, detail, calls = match
    session, ticket, staff = ctx
    original = catalog.call
    def concurrent(method, path, **kw):
        if method == 'GET':
            with db.SessionLocal() as other:
                other.execute(update(Ticket).where(Ticket.id == ticket.id).values(ep_submit_state='submitting'))
                other.commit()
        return original(method, path, **kw)
    monkeypatch.setattr(catalog, 'call', concurrent)
    with pytest.raises(HTTPException) as exc:
        ep_match.link(*ctx, 'Feature', 1, CSV)
    session.rollback()
    assert exc.value.status_code == 409 and ticket.ep_submit_state == 'submitting' and not ticket.ep_number


def test_historical_rewording_is_only_a_possible_match(match):
    ctx, pages, detail, calls = match
    old = '【某客户】推送的时候支持推送csv文件，当前只支持pdf，excel，图片'
    pages['advise'].append(entry(9, old, 'Feedback'))
    csv = ep_match.search(*ctx)['candidates']
    assert [(r['kind'], r['confidence']) for r in csv] == [('Feature', 'high'), ('Feedback', 'possible')]
    ctx[1].title = ENCRYPT
    assert [r['name'] for r in ep_match.search(*ctx)['candidates']] == [ENCRYPT]


def test_customer_and_version_evidence(match):
    ctx, pages, detail, calls = match
    ticket = ctx[1]
    ticket.title = '推送的附件需要加密'
    assert ep_match._match(ticket, ticket.title)[0] == 'possible'
    assert ep_match._match(ticket, ENCRYPT.replace('某客户', '别的某客户')) is None
    ticket.title = ENCRYPT.replace('10.7', '10.6')
    assert ep_match._match(ticket, ENCRYPT)[0] == 'possible'
    assert ep_match._match(ticket, ticket.title)[0] == 'high'


@pytest.mark.parametrize('kind, detail_path', [('Feature', 'requirementdetail'), ('Feedback', 'advisedetail')])
def test_api_confirmation_and_readback(client, match, kind, detail_path):
    ctx, pages, detail, calls = match
    pages['advise'].append(entry(1, CSV, 'Feedback'))
    api = f'/api/tickets/{ctx[1].id}'
    checked = client.get(api + '/ep-matches')
    assert checked.status_code == 200 and checked.json()['complete']
    selected = next(r for r in checked.json()['candidates'] if r['kind'] == kind)
    expected = f'https://overmind-project.netease.com/v2/my_workbench/{detail_path}/{kind}-1'
    selected['revision'] = checked.json()['revision']
    assert selected['url'] == expected
    assert client.get(api).json()['ep_number'] is None
    for change in ({'kind': 'Ticket'}, {'id': True}, {'id': -1}):
        assert client.post(api + '/ep-link', json=selected | change).status_code == 422
    assert client.post(api + '/ep-link', json=selected | {'name': '过期记录'}).status_code == 409
    assert client.post(api + '/ep', json={'ep_number': f'{kind}-1'}).status_code == 422
    response = client.post(api + '/ep-link', json=selected | {'url': 'https://example.invalid/'})
    assert response.status_code == 200 and response.json()['ep_url'] == expected
    current = client.get(api).json()
    assert current['ep_number'] == f'{kind}-1' and current['status'] == 'wait_rd'
    assert current['ep_submit_state'] == 'linked'
    assert client.post(api + '/ep-link', json=selected).status_code == 409
    assert all(path.endswith(('/listByPage/v2', '/get')) for _, path in calls)


def test_api_pending_reconcile_cannot_bypass_verification(client, match):
    ctx, pages, detail, calls = match
    session, ticket, staff = ctx
    ticket.ep_submit_state = 'unknown'
    ticket.ep_submit_context = {'name': ticket.title}
    pages['advise'].append(entry(8, ticket.title, 'Feedback'))
    session.commit()
    api = f'/api/tickets/{ticket.id}'
    assert client.post(api + '/ep', json={'ep_number': 'Advise-8'}).status_code == 409
    checked = client.post(api + '/ep-reconcile').json()
    assert checked['ep_number'] is None and checked['submit']['state'] == 'unknown'
    revision = client.get(api + '/ep-matches').json()['revision']
    assert client.post(api + '/ep-link', json={'kind': 'Feature', 'id': 1, 'name': CSV, 'revision': revision}).status_code == 409
    result = client.post(api + '/ep-link', json={'kind': 'Feedback', 'id': 8, 'name': ticket.title, 'revision': revision})
    assert result.status_code == 200 and result.json()['ep_number'] == 'Feedback-8'


def test_same_title_body_change_requires_fresh_match(client, match):
    ctx, pages, detail, calls = match
    api = f'/api/tickets/{ctx[1].id}'
    lookup = client.get(api + '/ep-matches').json()
    choice = lookup['candidates'][0]
    assert client.post(api + '/ep-link', json=choice).status_code == 422
    assert client.patch(api, json={'body': '同标题，已变更验收范围'}).status_code == 200
    assert client.post(api + '/ep-link', json=choice | {'revision': lookup['revision']}).status_code == 409
    assert client.get(api).json()['ep_number'] is None
    new = client.get(api + '/ep-matches').json()
    assert new['revision'] != lookup['revision']
    assert client.post(api + '/ep-link', json=choice | {'revision': new['revision']}).status_code == 200
