"""双号只收沿用已有离开转接规则。所有人员和消息均为合成数据。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import hashlib
import threading
import uuid

import pytest
from sqlalchemy import select

from app import db, ding_groups as dg, duty_roster, routing
from app.channels.dingtalk import bound, save_self
from app.models import Conversation, ConversationJoin, CustomerGroupLink, Message, SendTask, Staff, Suggestion
from tests.test_bound_inbox import fixture as inbox_fixture, plans, post
from tests.test_routing import _member


@pytest.fixture
def fixture(inbox_fixture, monkeypatch):
    for slot, snapshot in inbox_fixture.live.items():
        snapshot.update(self_fingerprint=hashlib.sha256(f"{slot}-open-id".encode()).hexdigest(),
                        self_verified_at=inbox_fixture.now.timestamp())
    monkeypatch.setattr(duty_roster, 'off_hours', lambda at=None: False)
    return inbox_fixture


def setup(f, *, online=False, candidate=True, multi=False, manual=False):
    old, old_client = _member(f.client, '当班甲', '中台组')
    other, _ = _member(f.client, '当班乙', '中台组', online=candidate)
    if not online:
        old_client.put('/api/auth/me/status', json={'status': 'away'}).raise_for_status()
    spare = uuid.UUID(f.old)
    with db.SessionLocal() as session:
        conv = Conversation(channel=dg.DING, group_id='g6', started_by='人工' if manual else None)
        session.add(conv)
        session.flush()
        staff = session.get(Staff, uuid.UUID(old))
        routing.add_handler(session, conv, staff, staff.team_id)
        if multi:
            op = session.scalar(select(Staff).where(Staff.name == '模拟运维'))
            routing.add_handler(session, conv, op, op.team_id)
            routing.add_handler(session, conv, session.get(Staff, spare), None, assist=True)
        session.commit()
    return uuid.UUID(old), uuid.UUID(other), other


def state():
    with db.SessionLocal() as session:
        conv = routing.current(session, dg.DING, 'g6')
        return set(routing.handlers(conv)), list(session.scalars(select(ConversationJoin.kind)))


@pytest.mark.parametrize('manual,multi',[(False,False),(True,True)])
def test_handover_only_once(fixture, manual, multi):
    f = fixture
    old, _, _ = setup(f, manual=manual, multi=multi)
    previous, _ = state()
    p = plans(f)['g6']
    assert post(f,p,'customer')==1
    assert post(f,p,'customer')==0
    after, events = state()
    assert old not in after and (previous-{old}) <= after and len(after)==len(previous)
    assert events==['away_switch']
    with db.SessionLocal() as s:
        assert not s.scalar(select(SendTask)) and not s.scalar(select(Suggestion))
        assert s.scalar(select(Message)).raw=={'ding_inbox':'support'}


@pytest.mark.parametrize('scenario',['online','no_candidate','owner_window','notice','internal','self','blocked','stale','old_cut'])
def test_no_transfer(fixture,monkeypatch,scenario):
    f=fixture
    old,_,_=setup(f, online=scenario=='online',candidate=scenario!='no_candidate')
    p=plans(f)['g6']
    extra={}
    stamp=f.now.timestamp()-1
    if scenario=='no_candidate':
        f.tech.put('/api/auth/me/status', json={'status':'away'}).raise_for_status()
    if scenario=='owner_window':
        monkeypatch.setattr(routing,'owner_hours',lambda team:True)
    if scenario=='notice': extra['msgType']='system'
    if scenario=='internal':
        save_self({'corp_id':'our-org'})
        extra['senderCorpId']='our-org'
    if scenario=='self':
        save_self({'open_dingtalk_id':'sender'})
    if scenario=='blocked':
        f.live['support']['verified']=False
    if scenario=='old_cut':
        stamp-=60
    if scenario=='stale':
        from app.config import settings
        monkeypatch.setattr(settings, 'ai_suggest_max_age_minutes', 120)
        # 合法补漏游标比此消息更早，消息仍入库，超龄不得触发转接。
        sent=f.now-timedelta(hours=3)
        with db.SessionLocal() as session:
            session.get(CustomerGroupLink,(dg.DING,'g6')).updated_at=sent-timedelta(seconds=10)
            session.commit()
        p=plans(f)['g6']
        row=dict(conversationId=p['local'],openMessageId='stale',senderOpenDingTalkId='sender',
                 createTime=int(sent.timestamp()*1000),content={'text':'旧客户问题'})
        with db.SessionLocal() as session:
            assert bound.receive(session,p,f.live,[row],sent.timestamp()-1,f.now)==1
            session.commit()
    else:
        assert post(f,p,scenario,stamp=stamp,**extra)==(0 if scenario in ('notice','blocked','old_cut') else 1)
    assert state()==({old},[])


def test_concurrent_duplicate(fixture):
    if db.engine.dialect.name!='mysql':
        pytest.skip('独立连接及真实行锁')
    old,_,_=setup(fixture)
    p=plans(fixture)['g6']
    gate=threading.Barrier(2)
    def send():
        gate.wait(5)
        return post(fixture,p,'real-repair-overlap')
    with ThreadPoolExecutor(2) as pool:
        first,second=pool.submit(send),pool.submit(send)
        assert sorted((first.result(10),second.result(10)))==[0,1]
    after,events=state()
    assert old not in after and events==['away_switch']


@pytest.mark.parametrize('data', [
    None,
    {},
    {'shifts': []},
    {'shifts': [], 'leaves': None},
    {'shifts': [{}], 'leaves': []},
    {'shifts': [{'date': '2026-12-31broken', 'engineer': '甲', 'shift_type': 'support'}], 'leaves': []},
    {'shifts': [{'date': '2026-12-31', 'engineer': '甲', 'shift_type': 'support'}, {}], 'leaves': []},
    {'shifts': [], 'leaves': [{'user_name': '甲', 'start_date': '2026-12-31', 'end_date': '2026-12-30'}]},
])
def test_partial_roster_cannot_publish_empty(data):
    assert not duty_roster._complete_roster(data)


@pytest.mark.parametrize('data', [
    {'shifts': [], 'leaves': []},
    {'shifts': [{'date': '2026-12-31T00:00:00+08:00', 'engineer':'甲','shift_type':'ops'}],
     'leaves': [{'user_name':'甲','start_date':'2026-12-30','end_date':'2026-12-31'}]},
])
def test_complete_roster_can_publish(data):
    assert duty_roster._complete_roster(data)


def test_invalid_refresh_preserves_shared_cache_expiry(fixture, monkeypatch):
    from datetime import datetime, timezone
    from httpx import Response
    from app.api import portal
    from app.config import settings
    from app.models import SyncCursor

    for key, val in {'portal_base_url': 'https://fixture.invalid', 'portal_exchange_key': 'fixture',
                     'duty_roster_email': 'fixture@example.invalid',
                     'routing_duty_hours': '08:30-18:30'}.items():
        monkeypatch.setattr(settings, key, val)
    clock = [datetime.now(timezone.utc).replace(microsecond=0)]
    monkeypatch.setattr(duty_roster, '_now', lambda: clock[0])
    day = duty_roster._shift_day('support')
    response = [{'data': {'shifts': [{'date': day.isoformat(), 'engineer': '甲', 'shift_type': 'support'}],
                          'leaves': []}}]
    monkeypatch.setattr(portal, '_forward', lambda *args: Response(200, json=response[0]))

    def snapshot():
        with db.SessionLocal() as session:
            rows = session.scalars(select(SyncCursor).where(SyncCursor.key.startswith('ding_duty:')))
            return {row.key: (row.value, row.updated_at) for row in rows}

    try:
        with db.SessionLocal() as session:
            assert duty_roster.refresh(session, force=True)
        first = snapshot()
        assert len(first) == 6 and any('甲' in value for value, _ in first.values())
        clock[0] += timedelta(minutes=1)
        response[0] = {'data': {'shifts': [{'date': day.isoformat(), 'engineer': '乙', 'shift_type': 'support'},
                                           {'date': 'broken'}], 'leaves': []}}
        with db.SessionLocal() as session:
            assert duty_roster.refresh(session, force=True)
        assert snapshot() == first
    finally:
        duty_roster.set_roster({})
