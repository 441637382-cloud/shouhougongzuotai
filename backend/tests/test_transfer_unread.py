import uuid
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select

from app import db, routing
from app.main import app
from app.models import Channel, Conversation, ConversationJoin, Staff, TransferUnread
from tests.test_group_stars import groups, seed, star
from tests.test_routing import _member, _owner, _msg, _end


def transfer(c, user, group='wrOld'):
    r = c.post('/api/conversations/assign', json=dict(channel='wecom', group_id=group, staff_id=user))
    assert r.status_code == 200, r.text


def detail(c, group='wrOld'):
    return c.get('/api/conversation', params={'channel':'wecom','group_id':group})


def ack(c, token):
    assert c.post('/api/conversations/transfer-read/'+token).status_code == 204


def test_personal_ack_active_only_and_late_device(client):
    aid,a = _member(client,'模拟原处理','BI 组')
    bid,b = _member(client,'模拟接收','中台组')
    _,other = _member(client,'无关同事','BI 组')
    _owner(client,'wrOld',aid)
    _msg(client,'wrOld')
    pending = groups(a,'todo')[0]['pending_count']
    transfer(a,bid)
    t = groups(b,'todo')[0]['unread_transfer']
    assert t and detail(b).json()['unread_transfer'] == t
    assert detail(other).status_code == 403
    assert not detail(client).json()['unread_transfer']
    assert not groups(b,'all')[0]['unread_transfer']
    assert star(b,'wrOld').status_code == 200 and not groups(b)[0]['unread_transfer']
    ack(other,t)
    ack(client,t)
    assert groups(b,'todo')[0]['unread_transfer'] == t
    transfer(b,aid)
    assert not groups(b,'todo')
    transfer(a,bid)
    again = detail(b).json()['unread_transfer']
    assert again and t != again
    ack(b,t)
    assert groups(b,'todo')[0]['unread_transfer']==again
    version = b.get('/api/updates').json()['version']
    ack(b,again)
    ack(b,again)
    assert version != b.get('/api/updates').json()['version']
    row = groups(b,'todo')[0]
    assert row['unread_transfer'] is None and row['pending_count']==pending and row['starred']


def test_offline_multi_device_and_pagination(client):
    a_id,a = _member(client,'原处理人','BI 组')
    b_id,_ = _member(client,'离线同事','BI 组',online=False)
    _owner(client,'wrOld',a_id)
    _msg(client,'wrOld')
    transfer(a,b_id)
    with db.SessionLocal() as s:
        staff=s.get(Staff,uuid.UUID(b_id))
        username=staff.username
        for i in range(4):
            seed(s,'wrRecent'+str(i),i)
            c=Conversation(channel=Channel.WECOM,group_id='wrRecent'+str(i))
            s.add(c)
            s.flush()
            routing.add_handler(s,c,staff,staff.team_id)
        s.commit()
    devices=[TestClient(app),TestClient(app)]
    for device in devices:
        assert device.post('/api/auth/login',json={'username':username,'password':'secret-123'}).status_code==200
        assert groups(device,'todo',limit=1)[0]['group_id']=='wrOld'
        assert groups(device,'all',limit=1)[0]['group_id']!='wrOld'
        assert groups(device,'todo',q='Old')[0]['unread_transfer']
    x,y=devices
    token=detail(x).json()['unread_transfer']
    assert token and detail(y).json()['unread_transfer']==token
    v=y.get('/api/updates').json()['version']
    ack(x,token)
    assert v!=y.get('/api/updates').json()['version']
    assert detail(y).json()['unread_transfer'] is None
    assert not any(g['unread_transfer'] for g in groups(y,'todo'))


def test_old_transfer_no_backfill_and_self(client):
    aid,a=_member(client,'原处理甲','BI 组')
    bid,b=_member(client,'接收乙','中台组')
    _owner(client,'wrOld',aid)
    _msg(client,'wrOld')
    transfer(a,bid)
    with db.SessionLocal() as s:
        s.query(TransferUnread).delete()
        s.commit()
        assert s.scalar(select(ConversationJoin.id))
    assert not groups(b,'todo')[0]['unread_transfer']
    transfer(a,aid)
    assert not detail(a).json()['unread_transfer']
    transfer(a,bid)
    assert _end(b,'wrOld').status_code==201
    assert not groups(b,'todo')
    assert not detail(client).json()['unread_transfer']


def test_before_pagination_and_without_pending(client):
    from app.models import Message, Suggestion, SuggestionStatus
    aid,a=_member(client,'转出人','中台组')
    bid,b=_member(client,'接收人','BI 组')
    _owner(client,'wrOld',aid)
    _msg(client,'wrOld')
    with db.SessionLocal() as s:
        for msg in s.scalars(select(Message).where(Message.group_id == "wrOld")):
            msg.sent_at -= timedelta(days=2)
        for suggestion in s.scalars(select(Suggestion)):
            suggestion.status = SuggestionStatus.CLOSED
        staff=s.get(Staff,uuid.UUID(bid))
        for i in range(505):
            gid=f"wrList{i}"
            seed(s,gid,i)
            conv=Conversation(channel=Channel.WECOM,group_id=gid)
            s.add(conv)
            routing.add_handler(s,conv,staff,staff.team_id)
        s.commit()
    transfer(a,bid)
    first=groups(b,'todo',limit=1)[0]
    assert first['group_id']=='wrOld' and first['unread_transfer'] and first['pending_count']==0
    assert groups(b,'all',limit=1)[0]['group_id']!='wrOld'
    assert groups(b,'todo',q='同名示例',limit=2)[0]['group_id']!='wrOld'
    buckets=groups(b,'todo',limit=500)+groups(b,'todo',limit=500,offset=500)
    assert len(buckets)==len({r['group_id'] for r in buckets})==506
    ack(b,first['unread_transfer'])
    assert groups(b,'todo',limit=1)[0]['group_id']!='wrOld'
    assert groups(b,'todo',offset=505,limit=1)[0]['group_id']=='wrOld'


def test_multiple_and_unassigned(client):
    aid,a=_member(client,'甲方人员','中台组')
    bid,b=_member(client,'乙方人员','BI 组')
    for gid in ['wrFirst','wrSecond']:
        _owner(client,gid,aid)
        _msg(client,gid)
    transfer(a,bid,'wrSecond')
    transfer(a,bid,'wrFirst')
    assert [r['group_id'] for r in groups(b,'todo')]==['wrFirst','wrSecond']
    assert all(r['unread_transfer'] for r in groups(b,'todo'))
    assert not any(r['unread_transfer'] for r in groups(client,'all'))
    with db.SessionLocal() as s:
        seed(s,'wrNew',0)
        s.add(Conversation(channel=Channel.WECOM,group_id='wrNew'))
        s.commit()
    transfer(client,bid,'wrNew')
    assert detail(b,'wrNew').json()['unread_transfer'] is None


def test_old_ack_commits_before_reassignment(client):
    aid, a = _member(client, '模拟转出', 'BI 组')
    bid, b = _member(client, '模拟接收', 'BI 组')
    _owner(client, 'wrOld', aid)
    _msg(client, 'wrOld')
    transfer(a, bid)
    old = detail(b).json()['unread_transfer']
    transfer(b, aid)
    ack(b, old)
    transfer(a, bid)
    new = detail(b).json()['unread_transfer']
    assert new and old != new and not groups(a, 'todo')
    ack(b, old)
    assert detail(b).json()['unread_transfer'] == new


def test_mysql_ack_interleaving(client):
    """两条独立请求真实争用。回执在转交写入前提交，或转交已更新、回执在其提交前定位到旧编号。"""
    import pytest
    from sqlalchemy import event
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    if db.engine.dialect.name != 'mysql':
        pytest.skip('需要独立 MySQL 连接和行锁')
    aid, a = _member(client, '模拟转出', 'BI 组')
    bid, b = _member(client, '模拟接收', 'BI 组')
    _owner(client, 'wrOld', aid)
    _msg(client, 'wrOld')
    transfer(a, bid)
    for phase in ('before', 'after'):
        old = detail(b).json()['unread_transfer']
        transfer(b, aid)
        hit, release, ack_read = Event(), Event(), Event()

        def pause(conn, cursor, statement, parameters, context, many):
            if statement.startswith('UPDATE transfer_unread SET') and not hit.is_set():
                hit.set()
                assert release.wait(8)

        def seen(conn, cursor, statement, parameters, context, many):
            if statement.startswith('SELECT transfer_unread.conversation_id') and hit.is_set():
                ack_read.set()

        hook = phase + '_cursor_execute'
        event.listen(db.engine, hook, pause)
        event.listen(db.engine, 'after_cursor_execute', seen)
        try:
            with ThreadPoolExecutor(2) as pool:
                try:
                    handoff = pool.submit(transfer, a, bid)
                    assert hit.wait(5)
                    receipt = pool.submit(ack, b, old)
                    assert ack_read.wait(5)
                    if phase == 'before':
                        receipt.result(timeout=5)
                    else:
                        assert not receipt.done()
                finally:
                    release.set()
                handoff.result(timeout=8)
                receipt.result(timeout=8)
        finally:
            event.remove(db.engine, hook, pause)
            event.remove(db.engine, 'after_cursor_execute', seen)
        fresh = detail(b).json()['unread_transfer']
        assert fresh and fresh != old and not groups(a, 'todo')
        assert groups(b, 'todo')[0]['unread_transfer'] == fresh
        ack(b, old)
        assert detail(b).json()['unread_transfer'] == fresh
