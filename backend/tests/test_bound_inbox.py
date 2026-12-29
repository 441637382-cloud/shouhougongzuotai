import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select, func

from app import db, ding_groups as dg, routing, send_queue
from app.channels.dingtalk import bound, sending
from app.models import (CustomerGroupLink, Conversation, DingTalkChat, GroupOwner, Message,
                        Staff, CustomerProfile, SendTask, Suggestion)
from scripts.ding_bound import run, reader
from tests.test_ding_groups import snapshot, apply, group
from tests.test_routing import _member


@pytest.fixture
def fixture(client,monkeypatch):
    client.post('/api/teams',json={'name':'中台运维组'})
    ops,opclient=_member(client,'模拟运维','中台运维组')
    tech,techclient=_member(client,'模拟技术','中台组')
    old,oldclient=_member(client,'模拟原负责人','BI 组')
    data=snapshot()
    data.accounts[1].groups.append(dg.Group(**group('g9','甲方示例')))
    apply(data)
    with db.SessionLocal() as s:
        s.add(CustomerProfile(name='甲方示例',synced_at=datetime.now(timezone.utc),
              environments=[dict(product='数据中台',tech_source='任务表',tech_support='模拟技术',
                                 ops_source='任务表',ops_support='模拟运维')]))
        s.commit()
    now=datetime.now(timezone.utc)+timedelta(seconds=3)
    live={a.slot:dict(at=now.timestamp(),slot=a.slot,verified=True,
          groups=[dict(cid=g.cid,kind=g.kind,name=g.name) for g in a.groups if g.kind=='external'])
          for a in data.accounts if a.slot!='legacy'}
    monkeypatch.setattr(routing,'_duty',lambda *a,**kw:None)
    return SimpleNamespace(now=now,live=live,tech=techclient,ops=opclient,old=old,client=client)


def plans(f):
    with db.SessionLocal() as s:
        return {p['cid']:p for p in bound.plan(s,f.live,f.now)}


def post(f,p,mid='mock',stamp=None,**extra):
    row=dict(conversationId=p['local'],openMessageId=mid,senderOpenDingTalkId='sender',
             createTime=int((stamp or f.now.timestamp()-1)*1000),content={'text':'模拟客户问题'})
    with db.SessionLocal() as s:
        count=bound.receive(s,p,f.live,[{**row,**extra}],f.now.timestamp()-10,f.now)
        s.commit()
        return count


def test_real_groups_only_no_send(fixture):
    f=fixture
    pp=plans(f)
    assert set(pp)=={'g2','g6','g9'}
    for cid,who in [('g6',f.tech),('g9',f.ops)]:
        p=pp[cid]
        assert post(f,p,cid)==1
        assert post(f,p,cid)==0
        groups=who.get('/api/groups?view=todo').json()
        assert cid in {r['group_id'] for r in groups}
        page=who.get('/api/conversation',params=dict(channel='dingtalk',group_id=cid))
        assert page.status_code==200 and page.json()['items'][0]['message']['content']=='模拟客户问题'
        assert who.get('/api/customers/card',params=dict(channel='dingtalk',group_id=cid)).json()['link']['customer']=='甲方示例'
        with db.SessionLocal() as s:
            with pytest.raises(send_queue.SendRejected,match='只收'):
                sending.enqueue(s,cid,'模拟',[],None,None,[])
            for model in [Suggestion,SendTask,DingTalkChat]:
                assert s.scalar(select(func.count()).select_from(model))==0


def test_shared_no_auto_dispatch(fixture):
    f=fixture
    p=plans(f)['g2']
    assert p['team']=='shared' and post(f,p)==1
    assert not post(f,{**p,'slot':'operations'},'renumbered')
    with db.SessionLocal() as s:
        assert not routing.current(s,dg.DING,'g2').handlers
    assert 'g2' in {r['group_id'] for r in f.client.get('/api/groups?view=unassigned').json()}


def test_unbind_rebind_preserve_owner(fixture):
    f=fixture
    p=plans(f)['g6']
    with db.SessionLocal() as s:
        s.add(GroupOwner(channel=dg.DING,group_id='g6',owner_id=uuid.UUID(f.old)))
        s.commit()
    assert post(f,p)
    with db.SessionLocal() as s:
        assert uuid.UUID(f.old) in routing.handlers(routing.current(s,dg.DING,'g6'))
        link=s.get(CustomerGroupLink,(dg.DING,'g6'))
        link.customer=None
        s.commit()
        assert 'g6' not in plans(f)
        assert not post(f,p,'late')
        link.customer='甲方示例'
        link.updated_at=f.now-timedelta(milliseconds=500)
        s.commit()
    new=plans(f)['g6']
    assert p!=new and not post(f,p,'changed')
    assert not post(f,new,'late')
    assert post(f,new,'new',stamp=f.now.timestamp()-.1)
    with db.SessionLocal() as s:
        assert uuid.UUID(f.old) in routing.handlers(routing.current(s,dg.DING,'g6'))


def test_expiry_empty_and_legacy(fixture):
    f=fixture
    p=plans(f)['g6']
    f.live['support']['verified']=False
    assert not post(f,p)
    assert set(plans(f))=={'g9'}
    f.live['support']['verified']=True
    with db.SessionLocal() as s:
        s.add(DingTalkChat(cid='g6',in_group=True,external=True,joined_at=f.now))
        s.commit()
    assert 'g6' not in plans(f)
    f.live={}
    assert not plans(f)


@pytest.mark.parametrize('change',[{'conversationId':'other'},{'history':True},{'recalled':True},
                                    {'createTime':1},{'senderOpenDingTalkId':''}])
def test_invalid_input(fixture,change):
    assert not post(fixture,plans(fixture)['g6'],**change)


def test_cycle_dynamic_add_drop_rebind_and_restart(fixture,monkeypatch):
    f=fixture
    clock=[f.now.timestamp()]
    sent=[]
    reads=[]
    def fake_source(req):
        slot=req['slot']
        packet={**f.live[slot],'at':clock[0]}
        if req['op']=='read':
            reads.append((slot,req['local']))
            packet['rows']=[dict(conversationId=req['local'],openMessageId=req['local']+str(i),
                                 senderOpenDingTalkId='outside',createTime=int(t*1000),content='模拟')
                            for i,t in enumerate(sent)]
        return packet
    def backend(op,**payload):
        with db.SessionLocal() as s:
            now=datetime.fromtimestamp(clock[0],timezone.utc)
            if op=='plan':
                return bound.plan(s,payload['live'],now)
            count=bound.receive(s,now=now,**payload)
            s.commit()
            return count
    def bind(customer):
        with db.SessionLocal() as s:
            s.merge(CustomerGroupLink(channel=dg.DING,group_id='g5',customer=customer,
                                      source='manual',updated_at=datetime.fromtimestamp(clock[0],timezone.utc)))
            s.commit()
    monkeypatch.setattr(run,'source',fake_source)
    monkeypatch.setattr(run,'backend',backend)
    worker=run.Receiver(lambda:clock[0])
    sent.append(clock[0]-1)
    assert worker.cycle()==(3,0,0)
    assert ('support','g5') not in reads and reads.count(('support','g2'))==1
    clock[0]+=5
    bind('甲方示例')
    sent.extend([clock[0]-.5,clock[0]+1])
    clock[0]+=3
    assert worker.cycle()==(4,7,0)
    assert worker.cycle()==(4,0,0)
    clock[0]+=2
    bind(None)
    reads.clear()
    sent.append(clock[0]+1)
    clock[0]+=2
    assert worker.cycle()==(3,3,0)
    assert ('support','g5') not in reads
    bind('甲方示例')
    assert worker.cycle()==(4,0,0)
    assert run.Receiver(lambda:clock[0]).cycle()==(4,0,0)
    with db.SessionLocal() as s:
        assert s.scalar(select(func.count()).select_from(Message).where(Message.group_id=='g5'))==1
        assert s.scalar(select(func.count()).select_from(SendTask))==0


def test_empty_never_reads_and_disabled_default(monkeypatch):
    def source(req):
        assert req['op']=='groups'
        return dict(slot=req['slot'],verified=True,groups=[],at=1)
    monkeypatch.setattr(run,'source',source)
    monkeypatch.setattr(run,'backend',lambda *a,**kw:[])
    assert run.Receiver().cycle()==(0,0,0)


def test_scoped_reader_uses_fixed_group_only():
    commands=[]
    class Fake:
        config=SimpleNamespace(slot=SimpleNamespace(value='support'),allow_device=True,expected=SimpleNamespace(open_id='self'))
        home='/fixture'
        def _identity(self):return 'verified'
        def env(self):return {}
        def _query(self,*args):
            assert args==('chat','+my-groups','--page-all')
            return dict(groups=[dict(type=t,name=n,conversationId=g) for g,t,n in [
                ('a','NEW_EXTERNAL_GROUP','模拟外群'),('b','INTERNAL_GROUP','内部'),
                ('c','UNKNOWN_TYPE','工作通知'),('d','NORMAL_GROUP','工作通知：模拟')]],
                count=4,pagesFetched=1,complete=True,paginationKnown=True,partial=False,failedCount=0,
                truncated=False,truncatedByPageLimit=False,truncatedByResultLimit=False,hasMore=False)
        def runner(self,args,**kw):
            commands.append(args)
            return SimpleNamespace(stdout=json.dumps({'messages':[{'senderOpenDingTalkId':'self'}],'hasMore':False}))
    dev=Fake()
    req=dict(op='read',slot='support',since=100,activation=100,local='a')
    for cid in ('b','c','d',''):
        with pytest.raises(ValueError):
            reader.execute(dev,{**req,'local':cid})
    assert not commands
    assert reader.execute(dev,req)['rows']==[]
    assert len(commands)==1 and commands[0][1:6]==['chat','message','list','--group','a']
    dev._identity=lambda:'unknown'
    with pytest.raises(ValueError):reader.execute(dev,req)
    assert len(commands)==1


@pytest.mark.parametrize('bad', [dict(isPrivate=True),dict(conversationType='single'),dict(history=True),dict(msgType='notice')])
def test_no_private_or_old(fixture,bad):
    assert post(fixture,plans(fixture)['g6'],**bad)==0


def test_no_task_owner_still_receives_waiting(fixture):
    f=fixture
    with db.SessionLocal() as s:
        s.merge(CustomerGroupLink(channel=dg.DING,group_id='g5',customer='历史客户',
                                  source='manual',updated_at=f.now-timedelta(seconds=2)))
        s.commit()
    assert post(f,plans(f)['g5'])==1
    assert 'g5' in {r['group_id'] for r in f.client.get('/api/groups?view=unassigned').json()}


def test_replay_or_binding_changed_after_capture(fixture):
    f=fixture
    p=plans(f)['g6']
    with db.SessionLocal() as s:
        link=s.get(CustomerGroupLink,(dg.DING,'g6'))
        link.customer='历史客户'
        link.updated_at=f.now-timedelta(milliseconds=300)
        s.commit()
    assert post(f,p)==0
    fresh=plans(f)['g6']
    assert not post(f,fresh,'old')
    assert post(f,fresh,'new',stamp=f.now.timestamp()-.05)==1
    with db.SessionLocal() as s:
        assert s.scalar(select(func.count()).select_from(Message))==1


def test_existing_handler_is_never_replaced(fixture):
    f=fixture
    with db.SessionLocal() as s:
        c=Conversation(channel=dg.DING,group_id='g6')
        s.add(c)
        s.flush()
        owner=s.get(Staff,uuid.UUID(f.old))
        routing.add_handler(s,c,owner,owner.team_id)
        s.commit()
    assert post(f,plans(f)['g6'])
    with db.SessionLocal() as s:
        assert set(routing.handlers(routing.current(s,dg.DING,'g6')))=={uuid.UUID(f.old)}


def test_pages_do_not_skip_or_fall_back(monkeypatch):
    cursor=[]
    def page(dev,cid,since):
        cursor.append((cid,since))
        return ([{'createTime':1010000000000}],True) if len(cursor)==1 else ([{'createTime':1010000001000}],False)
    monkeypatch.setattr(reader,'read_page',page)
    assert len(reader.read_new(None,'g6',1000000000))==2
    assert cursor==[('g6',1000000000),('g6',1010000000)]
    monkeypatch.setattr(reader,'read_page',lambda *_:([],True))
    with pytest.raises(ValueError):reader.read_new(None,'g6',1000000000)


def test_same_number_different_groups_is_scoped(fixture):
    f=fixture
    pp=plans(f)
    for cid in ['g6','g9','g2']:
        assert post(f,pp[cid],'same')==1
        assert post(f,pp[cid],'same')==0
    with db.SessionLocal() as s:
        assert len(set(s.scalars(select(Message.external_id))))==3
        assert not s.scalar(select(SendTask))


@pytest.mark.parametrize('wrapper',['data','event','message','payload','msg','detail'])
def test_self_and_wrapped_sender(wrapper):
    row={'sender':{'openDingTalkId':'self'},'openMessageId':'a'}
    assert not reader._other({'senderId':'other',wrapper:json.dumps(row)},'self')
    assert not reader._other({'senderId':'self',wrapper:{'senderId':'other'}},'self')
    assert reader._other({'data':{'sender':{'id':'other'}}},'self')


@pytest.mark.parametrize('flag',[{'conversation_type':'single'},{'is_private':True},
                                  {'chat_type':'private'},{'is_robot':1},{'sessionType':'notification'}])
def test_other_private_keys(fixture,flag):
    assert post(fixture,plans(fixture)['g6'],**flag)==0


def test_conflicting_line_owner_never_reassigned(fixture):
    from app.models import GroupLineOwner
    f=fixture
    with db.SessionLocal() as s:
        s.add(GroupLineOwner(channel=dg.DING,group_id='g6',owner_id=uuid.UUID(f.old),line='bi'))
        s.commit()
    assert post(f,plans(f)['g6'])==1
    with db.SessionLocal() as s:
        assert not routing.handlers(routing.current(s,dg.DING,'g6'))
        assert not routing.assign_new(s,routing.current(s,dg.DING,'g6'))
    assert 'g6' in {r['group_id'] for r in f.client.get('/api/groups?view=unassigned').json()}


def test_members_not_requested_for_bound(fixture,monkeypatch):
    from app import mentions
    monkeypatch.setattr(mentions,'_directory_members',lambda *_:pytest.fail('不借原号查询'))
    f=fixture
    assert post(f,plans(f)['g6'])==1
    r=f.tech.get('/api/conversation/members',params={'channel':'dingtalk','group_id':'g6'})
    assert r.status_code==200 and r.json()==[]


def test_floor_at_start_and_progress_in_same_second(fixture,monkeypatch):
    f=fixture
    stamp=f.now.replace(microsecond=500000)
    f.now=stamp
    captured=[]
    class Fake:
        home='/fixture'
        def env(self):return {}
        def runner(self,args,**kw):
            captured.append(args[args.index('--time')+1])
            return SimpleNamespace(stdout=json.dumps({'messages':[],'hasMore':False}))
    reader.read_page(Fake(),'g6',stamp.timestamp()-.2)
    assert captured==[(stamp+timedelta(hours=8)).strftime('%Y-%m-%d %H:%M:%S')]
    p=plans(f)['g6']
    cursor=stamp.timestamp()-.2
    with db.SessionLocal() as s:
        rows=[dict(openMessageId=str(i),createTime=int((cursor+offset)*1000),senderId='mock',
                   conversationId='g6',content='mock') for i,offset in enumerate([-.1,0,.1])]
        assert bound.receive(s,p,f.live,rows,cursor,f.now)==1


def test_page_complete_at_capacity_and_identity_during_fetch(monkeypatch):
    class Device:
        config=SimpleNamespace(slot=SimpleNamespace(value='support'),allow_device=True,expected=SimpleNamespace(open_id='self'))
        home='/fixture'
        def env(self):return {}
        def runner(self,args,**kw):
            return SimpleNamespace(stdout=json.dumps({'messages':[{'createTime':1700000000001}]*100,'hasMore':False}))
    dev=Device()
    assert len(reader.read_new(dev,'g6',1700000000))==100
    states=iter(['verified','expired'])
    dev._identity=lambda:next(states)
    monkeypatch.setattr(reader,'inventory',lambda d:[dict(cid='g6')])
    with pytest.raises(ValueError):
        reader.execute(dev,dict(slot='support',op='read',local='g6',activation=1700000000,since=1700000000))


def test_prior_handler_wins_even_if_line_conflicts(fixture):
    from app.models import GroupLineOwner
    f=fixture
    with db.SessionLocal() as s:
        c=Conversation(channel=dg.DING,group_id='g6')
        s.add(c)
        s.flush()
        person=s.scalar(select(Staff).where(Staff.name=='模拟技术'))
        routing.add_handler(s,c,person,person.team_id)
        s.add(GroupLineOwner(channel=dg.DING,group_id='g6',line='bi',owner_id=uuid.UUID(f.old)))
        s.commit()
        handler=person.id
    assert post(f,plans(f)['g6'])==1
    with db.SessionLocal() as s:
        assert routing.handlers(routing.current(s,dg.DING,'g6'))=={handler}
