from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app import routing
from app.tickets.service import transition


def test_transition_checks_and_records_event():
    class Session:
        def __init__(self):
            self.rows = []
        def add(self, row):
            self.rows.append(row)

    now = datetime(2026, 11, 30, 9, tzinfo=timezone.utc)
    t = SimpleNamespace(id=uuid4(), status="doing", priority="P0", paused_at=None,
                        paused_seconds=0, resolve_due=now)
    session = Session()
    actor = SimpleNamespace(id=uuid4(), name="张三")
    with pytest.raises(HTTPException) as bad:
        transition(session, t, "new", actor, at=now)
    assert bad.value.status_code == 409
    transition(session, t, "wait_customer", actor, note="提供截图", at=now)
    assert t.status == "wait_customer" and t.paused_at == now
    assert session.rows[0].kind == "status" and "提供截图" in session.rows[0].text


def test_team_visibility_and_collaborator_permissions(client):
    from app import db
    from app.models import Role, Staff, Team, Ticket, TicketCollaborator
    from app.tickets.service import can_edit, can_transfer, can_view

    with db.SessionLocal() as session:
        first = Team(name="工单权限一组")
        second = Team(name="工单权限二组")
        session.add_all([first, second])
        session.flush()
        owner = Staff(name="负责人测试", username="ticket_owner", password_hash="x", team_id=first.id)
        mate = Staff(name="组员测试", username="ticket_mate", password_hash="x", team_id=first.id)
        outsider = Staff(name="外组测试", username="ticket_other", password_hash="x", team_id=second.id)
        session.add_all([owner, mate, outsider])
        session.flush()
        ticket = Ticket(number="GD-261130-088", title="权限", kind="follow_up", source="manual",
                        created_by=owner.name, assignee_id=owner.id, team_id=first.id)
        session.add(ticket)
        session.flush()
        assert can_view(session, ticket, mate)
        assert not can_edit(session, ticket, mate)
        assert not can_view(session, ticket, outsider)
        session.add(TicketCollaborator(ticket_id=ticket.id, staff_id=outsider.id, added_by=owner.name))
        session.flush()
        assert can_view(session, ticket, outsider) and can_edit(session, ticket, outsider)
        assert not can_transfer(session, ticket, outsider)


def test_manual_ticket_api_flow(client):
    from app import db
    from app.models import Ticket

    options = client.get('/api/tickets/options').json()
    assert '知数' in options['products']
    created = client.post('/api/tickets', json={'title': '客户问答报错', 'source': 'manual', 'priority': 'P1',
                                                   'product': '知数', 'module': options['modules']['知数'][0],
                                                   'category': options['categories'][0], 'body': '场景：问答'})
    assert created.status_code == 200, created.text
    ticket = created.json()
    assert ticket['status'] == 'new' and ticket['assignee'] is None
    assert ticket['number'].startswith('GD-')
    tid = ticket['id']
    assert client.post(f'/api/tickets/{tid}/status', json={'to': 'wait_rd'}).status_code == 409
    accepted = client.post(f'/api/tickets/{tid}/accept')
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()['status'] == 'doing'
    invalid = client.post(f'/api/tickets/{tid}/status', json={'to': 'closed', 'close_reason': 'manual'})
    assert invalid.status_code == 409
    ep = client.post(f'/api/tickets/{tid}/ep', json={'ep_number': '44957', 'ep_status': '待受理'})
    assert ep.status_code == 200, ep.text
    assert ep.json()['status'] == 'wait_rd' and ep.json()['ep_url'].endswith('/ticketdetail/Ticket-44957')
    assert client.get(f'/api/tickets/{tid}/ep-draft').status_code == 200
    assert client.get('/api/tickets').json()['counts']['mine'] == 1
    assert client.get('/api/tickets/summary').json()['mine_open'] == 1
    with db.SessionLocal() as session:
        assert session.get(Ticket, __import__('uuid').UUID(tid)).paused_at is not None


def seed_conversation(group='wr-test', *, assignee=None):
    from datetime import timedelta
    from app import db
    from app.models import Channel, Conversation, Message, Suggestion, SuggestionStatus, Staff
    from sqlalchemy import select
    now = datetime.now(timezone.utc)
    with db.SessionLocal() as session:
        staff = session.get(Staff, assignee) if assignee else session.scalar(select(Staff).where(Staff.username == 'lisi'))
        msg = Message(channel=Channel.WECOM, external_id=f'm-{group}', group_id=group, group_name='客户-知数群',
                      sender_id='wm' + 'a' * 24, sender_name='客户', content='问答报错了', sent_at=now)
        session.add(msg)
        session.flush()
        sug = Suggestion(message_id=msg.id, status=SuggestionStatus.READY, content='请检查配置', can_answer=False,
                         needs_reply=True, covers=[str(msg.id)], products=['zs'])
        conv = Conversation(channel=Channel.WECOM, group_id=group, opened_at=now - timedelta(minutes=1))
        session.add_all([sug, conv])
        routing.add_handler(session, conv, staff, staff.team_id)
        session.commit()
        return str(msg.id), str(sug.id), str(staff.id)


def test_suggestion_prefill_create_solve_and_gaps(client, fake_llm):
    from app import db
    from app.models import Channel, CustomerGroupLink, CustomerProfile, KnowledgeCandidate, Suggestion
    from uuid import UUID
    msg_id, sug_id, actor_id = seed_conversation()
    with db.SessionLocal() as session:
        session.add(CustomerGroupLink(channel=Channel.WECOM, group_id='wr-test', customer='测试客户', source='manual'))
        session.add(CustomerProfile(name='测试客户', environments=[{'product': '知数', 'instances': [{'env': '生产', 'version': 'LTS9.26'}]}]))
        session.commit()
    draft = client.post('/api/tickets/prefill', json={'suggestion_id': sug_id, 'channel': 'wecom', 'group_id': 'wr-test'})
    assert draft.status_code == 200, draft.text
    draft = draft.json()
    assert draft['customer'] == '测试客户' and draft['customer_version'] == 'LTS9.26'
    assert draft['title'].startswith('【测试客户】【知数/智能问答】')
    assert draft['customer_source'] == '档案卡' and '影响范围' in draft['missing']
    assert draft['assignee']['id'] == actor_id and msg_id in draft['source_message_ids']
    create = client.post('/api/tickets', json={'title': draft['title'], 'kind': draft['kind'], 'priority': draft['priority'],
                       'product': draft['product'], 'module': draft['module'], 'category': draft['category'],
                       'customer': draft['customer'], 'customer_version': draft['customer_version'], 'body': draft['body'],
                       'source': 'suggestion', 'channel': 'wecom', 'group_id': 'wr-test', 'source_suggestion_id': sug_id,
                       'source_message_ids': draft['source_message_ids']})
    assert create.status_code == 200, create.text
    ticket = create.json()
    assert ticket['status'] == 'doing' and ticket['accepted_at']
    with db.SessionLocal() as session:
        sug = session.get(Suggestion, UUID(sug_id))
        assert str(sug.ticket_id) == ticket['id'] and sug.missed == 'ticket'
        from app.schemas import SuggestionOut
        assert SuggestionOut.model_validate(sug).ticket.number == ticket['number']
    assert client.get('/api/gaps').status_code == 200
    solved = client.post(f"/api/tickets/{ticket['id']}/solve", json={'solution': '检查配置后恢复', 'replied_customer': True})
    assert solved.status_code == 200, solved.text
    assert solved.json()['status'] == 'solved' and solved.json()['candidate']['status'] == 'pending'
    with db.SessionLocal() as session:
        cand = session.get(KnowledgeCandidate, UUID(solved.json()['candidate']['id']))
        assert str(cand.ticket_id) == ticket['id'] and str(cand.suggestion_id) == sug_id
        assert cand.auto_flags == ['ticket'] and cand.auto_state == 'manual'
    assert client.get('/api/candidates?view=pending').status_code == 200
    assert client.get('/api/gaps').status_code == 200


def test_prefill_long_environment_and_version_still_saves(client, fake_llm):
    """12-11 #23：AI 把环境写成一句话、档案里版本很长，预填照搬，保存被后台以超长拒掉、界面没反应"""
    from app import db
    from app.models import Channel, CustomerGroupLink, CustomerProfile
    from app.tickets import views
    from app.tickets.schemas import TicketPrefill
    assert [views.environment(v) for v in ("测试", "生产环境（私有化部署）", "【待补充：环境，生产还是测试】",
                                           "客户测试环境（内网）", "", None, "UAT 验收环境")] == ["测试", "生产", "生产", "测试", "生产", "生产", "验收"]
    msg_id, sug_id, _ = seed_conversation()
    long_version = "V9.24.0（2025-03 升级，含报表导出、权限、数据源连接池三个补丁，客户说下月还要升级）" * 2
    with db.SessionLocal() as session:
        session.add(CustomerGroupLink(channel=Channel.WECOM, group_id='wr-test', customer='测试客户', source='manual'))
        session.add(CustomerProfile(name='测试客户', environments=[{'product': '知数', 'instances': [{'env': '生产', 'version': long_version}]}]))
        session.commit()
    fake_llm.results[TicketPrefill] = fake_llm.results[TicketPrefill].model_copy(update={"environment": "生产环境（广州地铁私有化部署，版本待客户确认）"})
    draft = client.post('/api/tickets/prefill', json={'suggestion_id': sug_id, 'channel': 'wecom', 'group_id': 'wr-test'}).json()
    assert draft['environment'] == '生产' and draft['customer_version'] == long_version[:64]
    create = client.post('/api/tickets', json={k: draft[k] for k in ('title', 'kind', 'priority', 'product', 'module', 'category',
                                                                     'customer', 'customer_version', 'environment', 'body')}
                         | {'source': 'suggestion', 'channel': 'wecom', 'group_id': 'wr-test', 'source_suggestion_id': sug_id,
                            'source_message_ids': draft['source_message_ids']})
    assert create.status_code == 200, create.text
    # 还超长的话，日志里记下是哪一项（不记填的内容）
    import logging
    records = []
    handler = logging.Handler()
    handler.emit = records.append
    logging.getLogger('app.main').addHandler(handler)
    try:
        bad = client.post('/api/tickets', json={'title': '超长', 'environment': '生产环境（私有化部署，广州地铁线网中心）'})
    finally:
        logging.getLogger('app.main').removeHandler(handler)
    assert bad.status_code == 422
    line = "\n".join(r.getMessage() for r in records)
    assert 'POST /api/tickets：environment string_too_long' in line and '广州地铁' not in line


def make_user(client, name, username, team_id):
    from fastapi.testclient import TestClient
    from app.main import app
    r = client.post('/api/staff', json={'name': name, 'username': username, 'password': 'password123', 'team_id': team_id})
    assert r.status_code == 201, r.text
    c = TestClient(app)
    assert c.post('/api/auth/login', json={'username': username, 'password': 'password123'}).status_code == 200
    return r.json()['id'], c


def test_permissions_attention_comments_transfer_and_reads(client):
    teams = client.get('/api/teams').json()
    owner_id, owner = make_user(client, '负责人', 'owner', teams[0]['id'])
    mate_id, mate = make_user(client, '同组成员', 'mate', teams[0]['id'])
    other_id, other = make_user(client, '外组成员', 'other', teams[1]['id'])
    created = client.post('/api/tickets', json={'title': '权限测试', 'assignee_id': owner_id}).json()
    tid = created['id']
    assert other.get(f'/api/tickets/{tid}').status_code == 403
    assert mate.get(f'/api/tickets/{tid}').status_code == 200
    assert mate.patch(f'/api/tickets/{tid}', json={'title': '无权修改'}).status_code == 403
    assert mate.post(f'/api/tickets/{tid}/comments', json={'text': '请一起处理', 'mention_ids': [other_id]}).status_code == 200
    listing = other.get('/api/tickets').json()['items']
    assert listing[0]['unread'] and 'mentioned' in listing[0]['attention']
    assert other.get(f'/api/tickets/{tid}').status_code == 200
    assert not other.get('/api/tickets').json()['items'][0]['unread']
    assert other.patch(f'/api/tickets/{tid}', json={'title': '协作人已修改'}).status_code == 200
    assert other.post(f'/api/tickets/{tid}/transfer', json={'to_staff_id': mate_id, 'reason': '交接'}).status_code == 403
    assert owner.get('/api/tickets/summary').json()['attention'] == 1
    assert owner.post(f'/api/tickets/{tid}/accept').json()['status'] == 'doing'
    assert owner.post(f'/api/tickets/{tid}/transfer', json={'to_staff_id': mate_id, 'reason': ''}).status_code == 422
    moved = owner.post(f'/api/tickets/{tid}/transfer', json={'to_staff_id': mate_id, 'reason': '交接'})
    assert moved.status_code == 200 and moved.json()['assignee']['id'] == mate_id
    assert client.post('/api/tickets/batch-transfer', json={'ticket_ids': [tid], 'to_staff_id': owner_id}).status_code == 200


def test_end_check_and_fallback_duplicates(client, fake_llm):
    msg_id, sug_id, _ = seed_conversation('wr-end')
    params = {'channel': 'wecom', 'group_id': 'wr-end'}
    assert client.get('/api/tickets/end-check', params=params).json()['ask'] is True
    create = client.post('/api/tickets', json={'title': '问题跟进', 'source': 'suggestion', **params,
                                               'source_suggestion_id': sug_id, 'source_message_ids': [msg_id]})
    assert create.status_code == 200, create.text
    assert client.get('/api/tickets/end-check', params=params).json()['ask'] is False
    draft = client.post('/api/tickets/prefill', json={'suggestion_id': sug_id, **params})
    assert draft.status_code == 200
    assert draft.json()['duplicates'][0]['id'] == create.json()['id']
    assert '同一个群' in draft.json()['duplicates'][0]['reason']
    fake_llm.error = RuntimeError('无服务')
    assert client.post('/api/tickets/prefill', json={'text': '问题'}).status_code == 502


def test_manual_solve_candidate_without_suggestion(client):
    created = client.post('/api/tickets', json={'title': '知识回流', 'assignee_id': client.get('/api/auth/me').json()['id']})
    assert created.status_code == 200
    tid = created.json()['id']
    solved = client.post(f'/api/tickets/{tid}/solve', json={'solution': '重新配置后恢复', 'replied_customer': True})
    assert solved.status_code == 200 and solved.json()['candidate']['status'] == 'pending'
    pending = client.get('/api/candidates?view=pending')
    assert pending.status_code == 200
    candidate = next(c for c in pending.json() if c['ticket_id'] == tid)
    assert candidate['suggestion_id'] is None and candidate['ticket_number'] == created.json()['number']
    assert client.get('/api/gaps').status_code == 200


def test_after_ticket_receipt_does_not_generate_candidate(client, fake_llm, monkeypatch):
    from app import db
    from app.ai import reflow, similar
    from app.models import KnowledgeCandidate, Suggestion, SuggestionStatus
    from sqlalchemy import select
    from uuid import UUID
    msg_id, sug_id, _ = seed_conversation('wr-receipt')
    created = client.post('/api/tickets', json={'title': '转工单', 'source': 'suggestion', 'channel': 'wecom',
                                                'group_id': 'wr-receipt', 'source_suggestion_id': sug_id})
    assert created.status_code == 200
    with db.SessionLocal() as session:
        sug = session.get(Suggestion, UUID(sug_id))
        sug.status = SuggestionStatus.EDITED
        sug.final_content = '已登记'
        sug.adoption = 'major'
        session.commit()
    indexed = []
    monkeypatch.setattr(similar, 'index_reply', lambda session, sug: indexed.append(sug.id))
    reflow.after_reply(UUID(sug_id))
    with db.SessionLocal() as session:
        assert session.scalar(select(KnowledgeCandidate.id)) is None
    assert indexed == [UUID(sug_id)]


def test_reopen_updates_unreviewed_candidate_but_preserves_reviewed(client):
    from app import db
    from app.models import CandidateStatus, KnowledgeCandidate
    from uuid import UUID
    me = client.get('/api/auth/me').json()['id']
    ticket = client.post('/api/tickets', json={'title': '多次处理', 'assignee_id': me}).json()
    tid = ticket['id']
    first = client.post(f'/api/tickets/{tid}/solve', json={'solution': '第一版', 'replied_customer': True}).json()
    cid = first['candidate']['id']
    assert client.post(f'/api/tickets/{tid}/status', json={'to': 'doing'}).status_code == 200
    second = client.post(f'/api/tickets/{tid}/solve', json={'solution': '第二版', 'replied_customer': True}).json()
    assert second['candidate']['id'] == cid
    with db.SessionLocal() as session:
        candidate = session.get(KnowledgeCandidate, UUID(cid))
        assert candidate.customer_reply == '第二版'
        candidate.status = CandidateStatus.APPROVED
        session.commit()
    assert client.post(f'/api/tickets/{tid}/status', json={'to': 'doing'}).status_code == 200
    client.post(f'/api/tickets/{tid}/solve', json={'solution': '第三版', 'replied_customer': True})
    with db.SessionLocal() as session:
        assert session.get(KnowledgeCandidate, UUID(cid)).customer_reply == '第二版'


def test_prefill_from_only_message_ids(client):
    msg_id, _, _ = seed_conversation('wr-message')
    response = client.post('/api/tickets/prefill', json={'message_ids': [msg_id]})
    assert response.status_code == 200, response.text
    assert response.json()['group_id'] == 'wr-message'


def test_manual_group_assignment_and_inactive_release(client):
    from app import db
    from app.models import Channel, GroupOwner, Staff
    from uuid import UUID
    teams = client.get('/api/teams').json()
    owner_id, owner = make_user(client, '群负责人', 'groupowner', teams[0]['id'])
    backup_id, backup = make_user(client, '备用负责人', 'backup', teams[0]['id'])
    with db.SessionLocal() as session:
        session.add(GroupOwner(channel=Channel.WECOM, group_id='wr-owned', owner_id=UUID(owner_id)))
        person = session.get(Staff, UUID(owner_id))
        person.last_seen = datetime(2020, 1, 1, tzinfo=timezone.utc)
        session.commit()
    new = client.post('/api/tickets', json={'title': '群提单', 'channel': 'wecom', 'group_id': 'wr-owned'})
    assert new.status_code == 200, new.text
    assert new.json()['assignee']['id'] == backup_id
    # 显式指定可覆盖自动分派，停用后按同组在线规则交回备用成员。
    assigned = client.post('/api/tickets', json={'title': '指定负责人', 'channel': 'wecom', 'group_id': 'wr-owned',
                                                 'assignee_id': owner_id})
    assert assigned.status_code == 200
    tid = assigned.json()['id']
    disabled = client.patch(f'/api/staff/{owner_id}', json={'active': False})
    assert disabled.status_code == 200, disabled.text
    detail = client.get(f'/api/tickets/{tid}').json()
    assert detail['assignee']['id'] == backup_id
    assert any(e['kind'] == 'assigned' and '停用' in e['text'] for e in detail['events'])
    standalone = client.post('/api/tickets', json={'title': '无群工单'}).json()
    assert standalone['assignee'] is None
    assert backup.post(f"/api/tickets/{standalone['id']}/accept").json()['assignee']['id'] == backup_id


def test_updates_ep_draft_link_and_draft_actions(client):
    from app import db
    from app.models import Channel, Message, Suggestion, SuggestionStatus
    from uuid import UUID
    before = client.get('/api/updates').json()['version']
    me = client.get('/api/auth/me').json()['id']
    opt = client.get('/api/tickets/options').json()
    original = client.post('/api/tickets', json={'title': '规范稿', 'assignee_id': me, 'kind': 'rd_support',
        'product': '知数', 'module': opt['modules']['知数'][0], 'category': opt['categories'][0],
        'customer': '测试客户', 'customer_version': 'LTS9.26',
        'body': '场景：问答\n环境与版本：生产\n实际现象：报错\n预期结果：恢复\n影响范围：一人\n证据：截图\n处理诉求：排查'}).json()
    tid = original['id']
    assert client.get('/api/updates').json()['version'] != before
    ep = client.get(f'/api/tickets/{tid}/ep-draft').json()
    assert ep['ready'] and ep['target']['name'] == '知数-开发支持' and ep['target']['url'].endswith('.com/')
    assert [c['label'] for c in ep['classification']] == ['产品', '业务模块', '问题类别', '处理模块']
    assert 'EP-SUPPORT' not in ep['body'] and '处理模块' not in ep['body']
    assert client.post(f'/api/tickets/{tid}/solution-draft').json()['solution'].startswith('问题：')
    assert client.post(f'/api/tickets/{tid}/reply-draft').json()['reply']
    mid, sid, _ = seed_conversation('wr-linked')
    linked = client.post('/api/tickets', json={'title': '挂载', 'source': 'suggestion', 'channel': 'wecom',
                    'group_id': 'wr-linked', 'source_suggestion_id': sid, 'source_message_ids': [mid], 'link_to': tid})
    assert linked.status_code == 200, linked.text
    assert linked.json()['id'] == tid and linked.json()['links'][0]['group_id'] == 'wr-linked'
    assert linked.json()['messages'][0]['id'] == mid
    assert client.get('/api/tickets/by-group', params={'channel': 'wecom', 'group_id': 'wr-linked'}).json()[0]['id'] == tid
    with db.SessionLocal() as session:
        assert str(session.get(Suggestion, UUID(sid)).ticket_id) == tid


def test_end_check_hint_missed_and_no_conversation(client):
    from app import db
    from app.models import Suggestion, SuggestionStatus
    from uuid import UUID
    params = {'channel': 'wecom', 'group_id': 'wr-end-cases'}
    assert not client.get('/api/tickets/end-check', params=params).json()['ask']
    _, sid, _ = seed_conversation('wr-end-cases')
    with db.SessionLocal() as session:
        suggestion = session.get(Suggestion, UUID(sid))
        suggestion.status, suggestion.needs_reply, suggestion.ticket_hint = SuggestionStatus.ADOPTED, False, '疑似故障'
        session.commit()
    assert client.get('/api/tickets/end-check', params=params).json()['ask']
    with db.SessionLocal() as session:
        suggestion = session.get(Suggestion, UUID(sid))
        suggestion.ticket_hint, suggestion.missed = '', 'own'
        session.commit()
    assert client.get('/api/tickets/end-check', params=params).json()['ask']
    with db.SessionLocal() as session:
        suggestion = session.get(Suggestion, UUID(sid))
        suggestion.missed = None
        session.commit()
    assert not client.get('/api/tickets/end-check', params=params).json()['ask']


def test_prefill_duplicate_vectors_and_unrelated_product(client, monkeypatch):
    from app.ai import embedding
    me = client.get('/api/auth/me').json()['id']
    first = client.post('/api/tickets', json={'title': '问答报错', 'product': '知数', 'assignee_id': me}).json()
    client.post('/api/tickets', json={'title': '不相关', 'product': '有数BI', 'assignee_id': me})
    class FakeEmbedding:
        def embed(self, texts):
            return [[1., 0.] for _ in texts]
    monkeypatch.setattr(embedding, 'get_client', lambda: FakeEmbedding())
    prefill = client.post('/api/tickets/prefill', json={'text': '知数问答报错'}).json()
    assert [row['id'] for row in prefill['duplicates']] == [first['id']]
    assert prefill['duplicates'][0]['reason'] == '同产品、问题描述相近'


def test_existing_suggestion_candidate_keeps_new_ticket_candidate_unlinked(client):
    from app import db
    from app.models import CandidateStatus, KnowledgeCandidate
    from uuid import UUID
    msg_id, sug_id, _ = seed_conversation('wr-existing-candidate')
    with db.SessionLocal() as session:
        session.add(KnowledgeCandidate(suggestion_id=UUID(sug_id), status=CandidateStatus.APPROVED,
                                       title='旧知识', question='问题', answer='旧答案'))
        session.commit()
    ticket = client.post('/api/tickets', json={'title': '存在旧知识', 'source': 'suggestion', 'channel': 'wecom',
                         'group_id': 'wr-existing-candidate', 'source_suggestion_id': sug_id, 'source_message_ids': [msg_id]}).json()
    solved = client.post(f"/api/tickets/{ticket['id']}/solve", json={'solution': '新处理', 'replied_customer': True}).json()
    with db.SessionLocal() as session:
        cand = session.get(KnowledgeCandidate, UUID(solved['candidate']['id']))
        assert cand.suggestion_id is None and str(cand.ticket_id) == ticket['id']
        assert cand.ai_suggestion == '请检查配置'
    assert client.get('/api/candidates?view=pending').status_code == 200


def test_breach_recorded_on_accept_without_waiting_for_sweep(client):
    from app import db
    from app.models import Ticket, TicketEvent
    from sqlalchemy import select
    from uuid import UUID
    from datetime import timedelta
    ticket = client.post('/api/tickets', json={'title': '逾期接单'}).json()
    tid = UUID(ticket['id'])
    with db.SessionLocal() as session:
        session.get(Ticket, tid).first_response_due = datetime.now(timezone.utc) - timedelta(minutes=10)
        session.commit()
    accepted = client.post(f'/api/tickets/{tid}/accept')
    assert accepted.status_code == 200
    with db.SessionLocal() as session:
        assert session.get(Ticket, tid).first_breached
        events = session.scalars(select(TicketEvent).where(TicketEvent.ticket_id == tid,
                                                           TicketEvent.kind == 'sla_overdue')).all()
        assert len(events) == 1 and events[0].data['kind'] == 'first_response'


def test_missing_sections_keep_multiline_content():
    from app.tickets.prefill import _body
    from app.tickets.views import missing
    text = '场景：问答\n实际现象：出现异常\n报错：【待补充：报错原文】\n影响范围：一人'
    rendered = _body(text, 'rd_support')
    assert '报错：【待补充：报错原文】' in rendered
    assert '实际现象' in missing(rendered, '客户', '版本')
    assert '报错' not in missing(rendered, '客户', '版本')


def test_prefill_attachment_context_and_server_missing(client, fake_llm):
    from app import db
    from app.models import Attachment, Message
    from app.tickets.schemas import TicketPrefill
    from uuid import UUID
    mid, sid, _ = seed_conversation('wr-image')
    with db.SessionLocal() as session:
        attachment = Attachment(filename='报错.png', mime='image/png', size=123, sha256='a' * 64, source='channel',
                                extracted_text='识别到关系模式不可信')
        session.add(attachment)
        session.flush()
        session.get(Message, UUID(mid)).attachment_id = attachment.id
        session.commit()
        aid = str(attachment.id)
    fake_llm.results[TicketPrefill] = TicketPrefill(title='报错', kind='rd_support', product='知数',
        module='智能问答', category='功能异常', body='场景：问答\n实际现象：报错\n影响范围：【待补充：影响范围】',
        related_attachments=[1])
    response = client.post('/api/tickets/prefill', json={'suggestion_id': sid})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result['attachments'][0]['id'] == aid and result['attachment_ids'] == [aid] and result['hidden_attachment_ids'] == []
    assert {'影响范围', '客户', '客户实际版本'} <= set(result['missing'])
    assert '附件1 报错.png：识别到关系模式不可信' in fake_llm.generated[-1][1]


def test_prefill_brings_only_related_chat_images(client, fake_llm):
    # 12-11 宋奔：转工单把这次会话里所有的图都带上，一张单十几张。改成只带 AI 判断和这个问题有关的
    from app import db
    from app.models import Attachment, Channel, Message
    from app.tickets.schemas import TicketPrefill
    from datetime import timedelta
    mid, sid, me = seed_conversation('wr-many-images')
    texts = ['报表导出报错 500', '', '表情包：好的', '另一个问题：权限配置页', '']
    base = datetime.now(timezone.utc) - timedelta(seconds=50)  # 会话 1 分钟前开的
    ids, mids = [], []
    with db.SessionLocal() as session:
        for i, text in enumerate(texts):
            att = Attachment(filename=f'图{i}.png', mime='image/png', size=10, sha256=f'{i}' * 64, source='channel',
                             extracted_text=text or None)
            session.add(att)
            session.flush()
            msg = Message(channel=Channel.WECOM, external_id=f'm-many-{i}', group_id='wr-many-images', group_name='客户-知数群',
                          sender_id='wm' + 'b' * 24, sender_name='客户', content='[图片]', sent_at=base + timedelta(seconds=i),
                          attachment_id=att.id)
            session.add(msg)
            session.flush()
            ids.append(str(att.id))
            mids.append(str(msg.id))
        session.commit()
    fake_llm.results[TicketPrefill] = fake_llm.results[TicketPrefill].model_copy(update={'related_attachments': [1, 99]})
    # 整次会话转工单（没选哪一轮）：只带 AI 挑的第 1 张；没识别出文字的不在选中的消息里，也不带
    whole = client.post('/api/tickets/prefill', json={'channel': 'wecom', 'group_id': 'wr-many-images', 'source': 'end'}).json()
    assert '附件1 图0.png：报表导出报错 500' in fake_llm.generated[-1][1]
    assert whole['attachment_ids'] == [ids[0]] and set(whole['hidden_attachment_ids']) == set(ids[1:])
    # 选了消息：选中消息里还没识别出文字的图判断不了，带上
    picked = client.post('/api/tickets/prefill', json={'channel': 'wecom', 'group_id': 'wr-many-images',
                                                       'message_ids': [mids[0], mids[1], mids[2]]}).json()
    assert picked['attachment_ids'] == [ids[0], ids[1]] and set(picked['hidden_attachment_ids']) == set(ids[2:])
    # 按预填建单：去掉的不列进截图和文件，聊天记录里照样有
    t = client.post('/api/tickets', json={'title': '导出报错', 'channel': 'wecom', 'group_id': 'wr-many-images',
                                          'source_message_ids': whole['source_message_ids'], 'attachment_ids': whole['attachment_ids'],
                                          'hidden_attachment_ids': whole['hidden_attachment_ids'], 'assignee_id': me}).json()
    assert [a['id'] for a in t['attachments']] == [ids[0]]
    assert {m['attachment_id'] for m in t['messages'] if m['attachment_id']} == set(ids)


def test_team_lead_visibility_and_overdue_summary(client):
    from app import db
    from app.models import Ticket
    from uuid import UUID
    from datetime import timedelta
    teams = client.get('/api/teams').json()
    lead_id, lead = make_user(client, '跨组组长', 'lead', teams[1]['id'])
    member_id, member = make_user(client, '被管理成员', 'leadmember', teams[0]['id'])
    assert client.patch(f"/api/teams/{teams[0]['id']}", json={'lead_id': lead_id}).status_code == 200
    t = client.post('/api/tickets', json={'title': '组内超时', 'assignee_id': member_id}).json()
    with db.SessionLocal() as session:
        session.get(Ticket, UUID(t['id'])).first_response_due = datetime.now(timezone.utc) - timedelta(minutes=3)
        session.commit()
    assert lead.get(f"/api/tickets/{t['id']}").status_code == 200
    assert lead.patch(f"/api/tickets/{t['id']}", json={'title': '组长可改'}).status_code == 200
    assert lead.get('/api/tickets/summary').json()['team_overdue'] == 1
    counts = lead.get('/api/tickets?view=team').json()['counts']
    assert counts['team'] == 1 and counts['all'] is None


def test_deactivation_unassigned_when_no_group_owner(client):
    teams = client.get('/api/teams').json()
    member_id, _ = make_user(client, '停用人员', 'disabled_person', teams[0]['id'])
    ticket = client.post('/api/tickets', json={'title': '停用待分配', 'assignee_id': member_id}).json()
    assert client.patch(f'/api/staff/{member_id}', json={'active': False}).status_code == 200
    detail = client.get(f"/api/tickets/{ticket['id']}").json()
    assert detail['assignee'] is None
    assert any(event['kind'] == 'assigned' and '待分配' in event['text'] for event in detail['events'])


def test_prefill_stops_at_followup_round(client, fake_llm):
    from app import db
    from app.models import Channel, Message
    from app.tickets.schemas import TicketPrefill
    from uuid import UUID
    from datetime import timedelta
    mid, sid, _ = seed_conversation('wr-round')
    with db.SessionLocal() as session:
        original = session.get(Message, UUID(mid))
        base = original.sent_at
        session.add_all([
            Message(channel=Channel.WECOM, external_id='reply-round', group_id='wr-round', sender_id='staff',
                    content='本轮已答', sent_at=base + timedelta(seconds=10)),
            Message(channel=Channel.WECOM, external_id='next-round', group_id='wr-round', sender_id='wm' + 'c' * 24,
                    content='后续另一问题', sent_at=base + timedelta(seconds=20))])
        session.commit()
    response = client.post('/api/tickets/prefill', json={'suggestion_id': sid})
    assert response.status_code == 200, response.text
    prompt = next(prompt for schema, prompt in reversed(fake_llm.generated) if schema is TicketPrefill)
    assert '本轮已答' in prompt and '后续另一问题' not in prompt


def test_auto_review_never_processes_ticket_candidates(client, monkeypatch, fake_llm):
    from app import db
    from app.ai import auto_review
    from app.config import settings
    from app.models import CandidateStatus, KnowledgeCandidate
    with db.SessionLocal() as session:
        candidate = KnowledgeCandidate(status=CandidateStatus.PROPOSED, auto_state='unchecked', auto_flags=['ticket'],
                                       title='工单知识', question='问题', answer='答案')
        session.add(candidate)
        session.commit()
        cid = candidate.id
    monkeypatch.setattr(settings, 'auto_review_enabled', True)
    assert not auto_review.sweep()
    with db.SessionLocal() as session:
        assert session.get(KnowledgeCandidate, cid).status == CandidateStatus.PROPOSED
    assert not fake_llm.generated


def test_priority_patch_and_body_event(client):
    me = client.get('/api/auth/me').json()['id']
    ticket = client.post('/api/tickets', json={'title': '修改时限', 'assignee_id': me, 'priority': 'P1'}).json()
    tid = ticket['id']
    assert client.post(f'/api/tickets/{tid}/status', json={'to': 'wait_customer', 'note': '补截图'}).status_code == 200
    patched = client.patch(f'/api/tickets/{tid}', json={'priority': 'P0', 'body': '这段正文不能出现在事件里'})
    assert patched.status_code == 200, patched.text
    detail = patched.json()
    assert detail['priority'] == 'P0' and detail['sla']['state'] == 'paused'
    events = [event for event in detail['events'] if event['kind'] == 'field_changed']
    assert len(events) == 2 and any('改了正文' in event['text'] for event in events)
    assert all('这段正文不能出现在事件里' not in str(event) for event in events)
    resumed = client.post(f'/api/tickets/{tid}/status', json={'to': 'doing'})
    assert resumed.status_code == 200 and resumed.json()['status'] == 'doing'


def test_unassigned_conversation_ticket_goes_to_creator(client):
    from app import db
    from app.models import Conversation
    from sqlalchemy import select
    teams = client.get('/api/teams').json()
    member_id, member = make_user(client, '转单人', 'converter', teams[0]['id'])
    _, sug_id, _ = seed_conversation('wr-unassigned', assignee=__import__('uuid').UUID(member_id))
    # 群分给了这个人（他才看得到），但这次会话还没人接
    assert client.put('/api/groups/owner', json={'channel': 'wecom', 'group_id': 'wr-unassigned',
                                                 'owner_id': member_id}).status_code == 204
    with db.SessionLocal() as session:
        conv = session.scalar(select(Conversation).where(Conversation.group_id == 'wr-unassigned'))
        routing.remove_handler(session, conv, __import__('uuid').UUID(member_id))
        session.commit()
    body = {'title': '没人接的会话转工单', 'source': 'suggestion', 'channel': 'wecom',
            'group_id': 'wr-unassigned', 'source_suggestion_id': sug_id}
    # 技术支持转的：谁转谁负责，直接算接单
    draft = member.post('/api/tickets/prefill', json={'suggestion_id': sug_id, 'source': 'suggestion'}).json()
    assert draft['assignee']['id'] == member_id and draft['assignee_reason'] == '建单人'
    created = member.post('/api/tickets', json=body).json()
    assert created['assignee']['id'] == member_id and created['status'] == 'doing'
    assert created['conversation_id'] is not None
    # 管理员转的：管理员不接单，按群负责人规则分
    draft = client.post('/api/tickets/prefill', json={'suggestion_id': sug_id, 'source': 'suggestion'}).json()
    assert draft['assignee']['id'] == member_id and draft['assignee_reason'] == '群负责人分派规则'
    by_admin = client.post('/api/tickets', json={**body, 'title': '管理员转的'}).json()
    assert by_admin['assignee']['id'] == member_id and by_admin['status'] == 'new'


def test_events_in_one_action_keep_their_order(client):
    created = client.post('/api/tickets', json={'title': '认领顺序'}).json()
    detail = client.post(f"/api/tickets/{created['id']}/accept").json()
    kinds = [e['kind'] for e in detail['events']]
    assert kinds == ['created', 'assigned', 'status', 'accepted']


def test_chat_images_can_be_left_out_and_removed_later(client):
    # 12-11 宋奔：转工单时聊天里自动带进来的图去不掉。建单时可以去掉，建好后也能去掉；去掉的不列进截图和文件
    from app import db
    from app.models import Attachment, Channel, Message
    from uuid import UUID
    mid, sid, me = seed_conversation('wr-hide-images')
    with db.SessionLocal() as session:
        chat = []
        for i in range(3):
            att = Attachment(filename=f'图片_{i}.png', mime='image/png', size=10, sha256=f'{i}' * 64, source='channel')
            session.add(att)
            session.flush()
            msg = Message(channel=Channel.WECOM, external_id=f'm-hide-{i}', group_id='wr-hide-images', group_name='客户-知数群',
                          sender_id='wm' + 'a' * 24, sender_name='客户', content='[图片]', sent_at=datetime.now(timezone.utc),
                          attachment_id=att.id)
            session.add(msg)
            session.flush()
            chat.append((str(msg.id), str(att.id)))
        session.commit()
    mids, aids = [m for m, _ in chat], [a for _, a in chat]
    r = client.post('/api/tickets', json={'title': '去掉不要的图', 'channel': 'wecom', 'group_id': 'wr-hide-images',
                                          'source_message_ids': [mid, *mids], 'attachment_ids': aids,
                                          'hidden_attachment_ids': [aids[0]], 'assignee_id': me})
    assert r.status_code == 200, r.text
    t = r.json()
    assert [a['id'] for a in t['attachments']] == aids[1:]
    assert any(m['attachment_id'] == aids[0] for m in t['messages'])  # 聊天记录里照样看得到
    # 建好后再去掉一张聊天里带进来的
    r = client.delete(f"/api/tickets/{t['id']}/attachments/{aids[1]}")
    assert r.status_code == 200, r.text
    assert [a['id'] for a in r.json()['attachments']] == aids[2:]
    assert r.json()['events'][-1]['kind'] == 'attachments_removed' and '图片_1.png' in r.json()['events'][-1]['text']
    assert client.delete(f"/api/tickets/{t['id']}/attachments/{aids[1]}").status_code == 404
    # 自己补的也能去掉；去掉过的再补回来又列出来
    extra = client.post('/api/attachments', files={'file': ('补充.png', b'\x89PNG\r\n\x1a\n', 'image/png')}).json()['id']
    assert client.post(f"/api/tickets/{t['id']}/attachments", json={'attachment_ids': [extra]}).status_code == 200
    r = client.delete(f"/api/tickets/{t['id']}/attachments/{extra}")
    assert [a['id'] for a in r.json()['attachments']] == aids[2:]
    r = client.post(f"/api/tickets/{t['id']}/attachments", json={'attachment_ids': [aids[0]]})
    assert {a['id'] for a in r.json()['attachments']} == {aids[0], aids[2]}


def test_reopen_never_accepted_ticket_goes_back_to_pending(client):
    """建错关掉、又重开的单：没接过单的回到待受理，接单后才按给客户答复计时；接过的照旧回到处理中。"""
    teams = client.get('/api/teams').json()
    owner_id, owner = make_user(client, '重开负责人', 'reopen_owner', teams[0]['id'])
    me = client.get('/api/auth/me').json()['id']

    # 没有负责人：谁都能接
    loose = client.post('/api/tickets', json={'title': '建错了'}).json()['id']
    assert client.post(f'/api/tickets/{loose}/status', json={'to': 'closed', 'close_reason': 'mistake'}).status_code == 200
    reopened = client.post(f'/api/tickets/{loose}/status', json={'to': 'doing', 'note': '其实要处理'}).json()
    assert reopened['status'] == 'new' and reopened['permissions']['can_accept']
    assert any(e['kind'] == 'reopened' and '等负责人接单' in e['text'] for e in reopened['events'])
    accepted = client.post(f'/api/tickets/{loose}/accept')
    assert accepted.status_code == 200 and accepted.json()['status'] == 'doing'
    assert accepted.json()['assignee']['id'] == me
    paused = client.post(f'/api/tickets/{loose}/status', json={'to': 'wait_customer', 'note': '要截图'}).json()
    assert paused['sla']['kind'] == 'resolve' and paused['sla']['state'] == 'paused'

    # 指派了别人、还没接：并到别的单关掉后重开，回到待受理，只有负责人能接，不再算并到别的单
    other = client.post('/api/tickets', json={'title': '主单', 'assignee_id': me}).json()
    dup = client.post('/api/tickets', json={'title': '重复单', 'assignee_id': owner_id}).json()['id']
    closed = client.post(f'/api/tickets/{dup}/status', json={'to': 'closed', 'close_reason': 'duplicate',
                                                             'merged_into': other['number']}).json()
    assert closed['merged_into']['id'] == other['id']
    reopened = client.post(f'/api/tickets/{dup}/status', json={'to': 'doing'}).json()
    assert reopened['status'] == 'new' and reopened['merged_into'] is None and reopened['close_reason'] is None
    assert not reopened['permissions']['can_accept']
    assert client.post(f'/api/tickets/{dup}/accept').status_code == 403
    assert owner.post(f'/api/tickets/{dup}/accept').json()['status'] == 'doing'

    # 接过单的：重开照旧回到处理中
    done = client.post('/api/tickets', json={'title': '接过的', 'assignee_id': me}).json()['id']
    assert client.post(f'/api/tickets/{done}/solve', json={'solution': '好了', 'replied_customer': True}).status_code == 200
    again = client.post(f'/api/tickets/{done}/status', json={'to': 'doing'}).json()
    assert again['status'] == 'doing' and again['sla']['kind'] == 'resolve'
