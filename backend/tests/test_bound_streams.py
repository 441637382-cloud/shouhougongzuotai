"""只用合成事件、内存管道及隔离数据库；禁止真实 CLI 和收发。"""
import io
import json
import os
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app import db, ding_groups as dg, routing, send_queue
from app.channels.dingtalk import bound, sending
from app.models import Message, Conversation, CustomerGroupLink, SendTask, Suggestion
from scripts.ding_bound import reader, run
from tests.test_bound_inbox import fixture, plans, post


def event(cid='g6', mid='first', at=100):
    return dict(type='user_im_message_receive_group_all', conversation_id=cid, message_id=mid,
                create_time=int(at * 1000), sender_open_dingtalk_id='customer', content='合成消息')


@pytest.mark.parametrize('change', [
    {'type':'user_im_message_receive_group'}, {'type':'user_im_message_receive_single'},
    {'conversation_id':'other'}, {'openConversationId':'other'}, {'history':True}, {'source':'history'},
    {'is_private':True}, {'conversation_type':'single'}, {'isNotice':True}, {'message_id':''},
    {'msgId':'foreign'}, {'sender_open_dingtalk_id':'own'}, {'sender':{'id':'own'}},
    {'data':{'senderId':'own'}}, {'payload':{'conversation_id':'other'}},
])
def test_not_allowed(change):
    assert not reader.scoped_event({**event(), **change}, 'g6', 'own')


class Device:
    config = SimpleNamespace(slot=SimpleNamespace(value='support'), allow_device=True,
                             expected=SimpleNamespace(open_id='own'))
    home = '/fixture'

    def _identity(self):
        return 'verified'


def test_group_only_reader(monkeypatch, capsys):
    group = dict(cid='g6', kind='external', name='模拟')
    req = dict(slot='support', local='g6', group=group)
    dev = Device()
    dev.env = lambda: {}
    monkeypatch.setattr(reader, 'inventory', lambda _: [group])
    controls, commands = [], []
    monkeypatch.setattr(reader, 'authorize', lambda state: controls.append(state) or {'g6': 0})
    r, w = os.pipe()
    data = [event(at=1_700_000_000), event('outside', at=1_700_000_000), dict(event(at=1_700_000_000), senderId='own'), dict(event(at=1_700_000_000), isPrivate=True)]
    os.write(w, b'\n'.join(json.dumps(row).encode() for row in data) + b'\n')
    os.close(w)
    with os.fdopen(r,'rb') as stdout:
        proc = SimpleNamespace(stdout=stdout, stdin=SimpleNamespace(close=lambda:controls.append('end')),
                               stderr=object(), poll=lambda:None,
                               wait=lambda timeout:0)
        def launch(args, **kw):
            commands.append(args)
            return proc
        monkeypatch.setattr(reader.subprocess, 'Popen', launch)
        monkeypatch.setattr(reader.select, 'select', lambda *args:([stdout], [], []))
        reader.stream(dev,req,lambda _:nullcontext())
    assert controls == ['open','pending','pending','end']
    assert commands == [['/usr/local/bin/dws','event','+listen-im','--kind','all-group',
                         '-f','ndjson','--events','message']]
    assert json.loads(capsys.readouterr().out) == {'g6':[data[0]]}


@pytest.mark.parametrize('bad', ['expired','legacy','disabled'])
def test_device_guard(monkeypatch,bad):
    dev = Device()
    group = dict(cid='g6', kind='external', name='模拟')
    req = dict(slot='support', local='g6', group=group)
    if bad=='expired':
        dev._identity=lambda:'mismatch'
    if bad=='legacy':
        req['slot']='legacy'
    if bad=='disabled':
        dev.config=SimpleNamespace(slot=dev.config.slot,allow_device=False)
    if bad=='missing':
        req['local']='other'
    monkeypatch.setattr(reader,'inventory',lambda _: [] if bad=='empty' else [group])
    monkeypatch.setattr(reader,'authorize',lambda *_:pytest.fail('unexpected opening'))
    with pytest.raises(ValueError):
        reader.stream(dev,req,lambda _:nullcontext())


def setup_live(f, monkeypatch):
    now=f.now.timestamp()
    monkeypatch.setattr(run,'time',SimpleNamespace(time=lambda:now))
    def bridge(op,**kw):
        with db.SessionLocal(autoflush=False) as s:
            if op=='plan':
                return bound.plan(s,kw['live'],f.now)
            assert op=='accept'
            n=bound.receive(s,now=f.now,**kw)
            s.commit()
            return n
    monkeypatch.setattr(run,'backend',bridge)
    stream=run.Streams(now-2)
    monkeypatch.setattr(run,'source',lambda req:f.live[req['slot']])
    stream.allowed=plans(f)
    return stream


def deliver(stream, plan, rows):
    proc=SimpleNamespace(stdout=io.BytesIO(b'open\nready\nping\npending\n'+json.dumps({plan['local']:rows}).encode()+b'\n'),
                         stdin=io.BytesIO())
    stream.consume(plan['slot'],proc)
    return json.loads(proc.stdin.getvalue()[2:])


def test_live_end_to_end(fixture,monkeypatch):
    f=fixture
    stream=setup_live(f,monkeypatch)
    for cid,who,other in [('g6',f.tech,f.ops),('g9',f.ops,f.tech)]:
        plan=stream.allowed[cid]
        msg=event(cid,'one',f.now.timestamp()-1)
        assert deliver(stream,plan,[msg,msg,event(cid,'old',f.now.timestamp()-10)])[cid]==stream.activation
        assert not post(f,plan,'one')
        assert deliver(stream,plan,[msg,event(cid,'two',f.now.timestamp()-.5)])[cid]==stream.activation
        assert cid in {r['group_id'] for r in who.get('/api/groups?view=todo').json()}
        args=dict(channel='dingtalk',group_id=cid)
        assert len(who.get('/api/conversation',params=args).json()['items'])==2
        assert other.get('/api/conversation',params=args).status_code==403
        with db.SessionLocal() as s,pytest.raises(send_queue.SendRejected):
            sending.enqueue(s,cid,'模拟',[],None,None,[])
    assert stream.accepted==4
    with db.SessionLocal() as s:
        assert not s.scalar(select(SendTask)) and not s.scalar(select(Suggestion))


def test_unbound_and_reconnect(fixture,monkeypatch):
    f=fixture
    stream=setup_live(f,monkeypatch)
    plan=stream.allowed['g6']
    msg=event('g6','one',f.now.timestamp()-1)
    with db.SessionLocal() as s:
        link=s.get(CustomerGroupLink,(dg.DING,'g6'))
        link.customer=None
        s.commit()
    assert 'g6' not in plans(f)
    assert stream.accepted==0
    assert deliver(stream,stream.allowed['g9'],[event('g9','one',f.now.timestamp()-1)])
    assert stream.accepted==1
    f.live['support']['groups']=[]
    f.live['operations']['groups']=[]
    assert not plans(f)

def test_payload_plain_and_conflicting():
    inner = event(at=1_700_000_000)
    kind = inner.pop('type')
    assert reader.approved({'type':kind,'payload':inner},{'g6':0},'own') == ('g6',event(at=1_700_000_000))
    assert reader.approved({'type':kind,'payload':json.dumps(inner)},{'g6':0},'own') == ('g6',event(at=1_700_000_000))
    assert not reader.approved({'type':kind,'conversation_id':'other','payload':inner},{'g6':0},'own')
    assert not reader.approved({'type':kind,'payload':dict(inner,is_private=True)},{'g6':0},'own')
    assert not reader.approved({'type':kind,'payload':dict(inner,senderId='own')},{'g6':0},'own')


def test_reconnect_recheck_and_isolation(fixture,monkeypatch):
    f=fixture
    stream=setup_live(f,monkeypatch)
    attempts=[]
    class Stop(Exception):pass
    def launch(slot):
        attempts.append(slot)
        if len(attempts)==1:raise OSError()
        data=json.dumps({'g6':[event('g6','reconnected',f.now.timestamp()-1)]}).encode()
        return SimpleNamespace(stdin=io.BytesIO(),stdout=io.BytesIO(b'open\nready\npending\n'+data+b'\n'))
    def sleep(delay):
        assert 1<=delay<=30
        if len(attempts)==1:
            assert deliver(stream,stream.allowed['g9'],[event('g9','ok',f.now.timestamp()-1)])
        if len(attempts)>=2:raise Stop
    monkeypatch.setattr(run,'open_stream',launch)
    monkeypatch.setattr(run,'close_stream',lambda _:None)
    monkeypatch.setattr(run.time,'sleep',sleep,raising=False)
    with pytest.raises(Stop):stream.watch('support')
    assert attempts==['support','support'] and stream.accepted==2 and 'operations' in stream.ready


def test_rotating_binding_never_commits_stale_packet(fixture,monkeypatch):
    f=fixture
    stream=setup_live(f,monkeypatch)
    plan=stream.allowed['g6']
    original=run.backend
    def swap(op,**kw):
        if op=='accept':
            with db.SessionLocal() as s:
                s.get(CustomerGroupLink,(dg.DING,'g6')).customer=None
                s.commit()
        return original(op,**kw)
    monkeypatch.setattr(run,'backend',swap)
    deliver(stream,plan,[event('g6','late',f.now.timestamp()-.5)])
    assert stream.accepted==0
    with db.SessionLocal() as s:
        assert not s.scalar(select(Message)) and not s.scalar(select(Conversation))


def test_runner_lock(tmp_path,monkeypatch):
    marker=tmp_path/'run.py'
    marker.touch()
    real=os.open
    monkeypatch.setattr(run.os,'open',lambda p,f:real(marker,f))
    fd=run.claim_runner()
    try:
        with pytest.raises(BlockingIOError):
            run.claim_runner()
    finally:
        os.close(fd)
    os.close(run.claim_runner())


def test_directory_lock_busy(monkeypatch):
    attempts=[]
    monkeypatch.setattr(reader.time,'sleep',lambda d:None)
    def short(home):
        attempts.append(1)
        if len(attempts)<3:raise BlockingIOError
        return nullcontext()
    with reader.device_guard(short,'mock'):
        assert len(attempts)==3
    def always(home):raise BlockingIOError
    with pytest.raises(BlockingIOError),reader.device_guard(always,'mock'):
        pytest.fail('should not run')


def test_shared_and_unassigned(fixture,monkeypatch):
    f=fixture
    stream=setup_live(f,monkeypatch)
    plan=stream.allowed['g2']
    with pytest.raises(ValueError):deliver(stream,{**plan,'slot':'operations'},[event('g2')])
    deliver(stream,plan,[event('g2','shared',f.now.timestamp()-1)])
    with db.SessionLocal() as s:
        assert not routing.handlers(routing.current(s,dg.DING,'g2'))
    assert stream.accepted==1

def test_event_and_repair_race(fixture):
    if db.engine.dialect.name != 'mysql':
        pytest.skip('MySQL only')
    from threading import Barrier
    from concurrent.futures import ThreadPoolExecutor
    f=fixture
    p=plans(f)['g6']
    gate=Barrier(2)
    def insert(live):
        gate.wait(timeout=5)
        if not live:
            return post(f,p,'one')
        with db.SessionLocal(autoflush=False) as s:
            n=bound.receive(s,p,f.live,[event('g6','one',f.now.timestamp()-1)],
                            f.now.timestamp()-2,f.now)
            s.commit()
            return n
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(insert,[True,False]))==[0,1]
    with db.SessionLocal() as s:
        assert len(s.scalars(select(Message)).all())==1
        assert len(s.scalars(select(Conversation)).all())==1
        assert not s.scalar(select(SendTask))


def test_wrong_identity_during_delivery(monkeypatch,capsys):
    group=dict(cid='g6',kind='external',name='模拟')
    dev=Device()
    dev.env=lambda:{}
    states=iter(['verified','expired'])
    dev._identity=lambda:next(states)
    monkeypatch.setattr(reader,'inventory',lambda _:[group])
    monkeypatch.setattr(reader,'authorize',lambda _:{'g6':0})
    r,w=os.pipe()
    os.write(w,json.dumps(event(at=1_700_000_000)).encode()+b'\n')
    os.close(w)
    with os.fdopen(r,'rb') as output:
        pipe=io.BytesIO()
        proc=SimpleNamespace(stdin=pipe,stdout=output,stderr=object(),poll=lambda:None,wait=lambda timeout:0)
        monkeypatch.setattr(reader.subprocess,'Popen',lambda *a,**kw:proc)
        monkeypatch.setattr(reader.select,'select',lambda *a:([output],[],[]))
        with pytest.raises(ValueError):
            reader.stream(dev,dict(slot='support',local='g6',group=group),lambda _:nullcontext())
        assert pipe.closed and not capsys.readouterr().out


def test_zero_bindings_keep_both_listeners(fixture,monkeypatch):
    f=fixture
    stream=setup_live(f,monkeypatch)
    for slot in run.SLOTS:
        f.live[slot]['groups']=[]
        proc=SimpleNamespace(stdout=io.BytesIO(b'open\nready\npending\n'),stdin=io.BytesIO())
        stream.consume(slot,proc)
        assert proc.stdin.getvalue()==b'+{}\n'
    assert stream.stats()==(2,1,1,0,0,0)
    assert reader.approved(event(),{},'own') is None


@pytest.mark.parametrize('extra',[{'type':'user_im_message_receive_group'},{'type':'user_im_message_receive_single'},
 {'source':'history'},{'is_private':True},{'isNotice':True},{'is_robot':True},{'sender':{'id':'own'}},
 {'msg_type':'notice'},{'recalled':True},{'conversation_id':'unknown'},{'create_time':1700000000}])
def test_not_forwarded(extra):
    row=dict(event(at=1700000001),**extra)
    assert reader.approved(row,{'g6':1700000000},'own') is None

@pytest.mark.parametrize("slot", ["operations", "support"])
def test_empty_live_filter_drops_private_and_unbound_at_device(slot, monkeypatch, capsys):
    dev=Device()
    dev.config=SimpleNamespace(slot=SimpleNamespace(value=slot),allow_device=True,expected=SimpleNamespace(open_id='own'))
    dev.env=lambda:{}
    commands=[]
    monkeypatch.setattr(reader,'authorize',lambda state:{})
    r,w=os.pipe()
    os.write(w,(json.dumps(dict(event(at=1700000000),content='NEVER_FORWARD'))+'\n').encode())
    os.close(w)
    with os.fdopen(r,'rb') as output:
        pipe=io.BytesIO()
        proc=SimpleNamespace(stdin=pipe,stdout=output,stderr=object(),poll=lambda:None,wait=lambda timeout:0)
        def start(args,**kw):
            commands.append(args)
            return proc
        monkeypatch.setattr(reader.subprocess,'Popen',start)
        monkeypatch.setattr(reader.select,'select',lambda *a:([output],[],[]))
        reader.stream(dev,dict(slot=slot,op='stream'),lambda _:nullcontext())
    assert commands==[reader.listen_args()] and pipe.closed
    captured=capsys.readouterr()
    assert not captured.out and not captured.err


def test_new_binding_effective_without_restarting_stream(fixture,monkeypatch):
    from datetime import timedelta
    f=fixture
    stream=setup_live(f,monkeypatch)
    with db.SessionLocal() as s:
        s.merge(CustomerGroupLink(channel=dg.DING,group_id='g5',customer='甲方示例',source='manual',
                                  updated_at=f.now-timedelta(seconds=1)))
        s.commit()
    p=plans(f)['g5']
    cut=deliver(stream,p,[event('g5','early',f.now.timestamp()-1.5),event('g5','new',f.now.timestamp()-.5)])
    assert cut['g5']==p['bound'] and stream.accepted==1
    with db.SessionLocal() as s:
        s.get(CustomerGroupLink,(dg.DING,'g5')).customer=None
        s.commit()
    proc=SimpleNamespace(stdout=io.BytesIO(b'pending\n'),stdin=io.BytesIO())
    stream.consume('support',proc)
    assert 'g5' not in json.loads(proc.stdin.getvalue())
    assert stream.accepted==1
