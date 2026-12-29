"""独立服务交接，仅假时钟、内存事件和隔离数据库，不读取真实主机状态。"""
from datetime import timedelta
import json
import pytest

from app import db, ding_groups as dg
from app.models import CustomerGroupLink, Message, SendTask, Suggestion
from scripts.ding_bound import run
from tests.test_bound_inbox import fixture, plans, select
from tests.test_bound_streams import setup_live, event, deliver


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(run, "STATE", tmp_path / "run")
    return run.STATE


def journal(monkeypatch, stamps=(110, 205), pid=22, count=2, errors=0):
    def read(cmd, **kw):
        assert cmd[0] == '/usr/bin/journalctl'
        return b'\n'.join(json.dumps(dict(_PID=str(pid), __REALTIME_TIMESTAMP=str(int(t*1e6)),
            MESSAGE='groups=%d received=1 errors=%d' % (count, errors))).encode() for t in stamps)
    monkeypatch.setattr(run.subprocess, 'check_output', read)


def test_proven_handoff_once(monkeypatch):
    from types import SimpleNamespace
    now = [100.]
    monkeypatch.setattr(run, 'old_pid', lambda: 22)
    monkeypatch.setattr(run, 'time', SimpleNamespace(time=lambda:now[0], monotonic=lambda:now[0],
                                                   sleep=lambda d:now.__setitem__(0, now[0]+d)))
    monkeypatch.setattr(run, 'source', lambda req: dict(slot=req['slot'], verified=True))
    monkeypatch.setattr(run, 'backend', lambda op, **kw: [
        dict(version=v*64, bound=90, cid='mock-private',customer='hidden') for v in 'ab'])
    journal(monkeypatch)
    run.prepare()
    saved=run.state_path().read_text()
    assert 'mock-private' not in saved and 'hidden' not in saved
    journal(monkeypatch,(205,315))
    assert run.resume(321)=={'a'*64:215,'b'*64:215}
    assert not json.loads(run.state_path().read_text())['previous']
    monkeypatch.setattr(run, 'rounds', lambda *a:pytest.fail('不得重复使用旧服务日志'))
    assert run.resume(330)['a'*64]==215
    assert run.resume(816)=={}


@pytest.mark.parametrize('params',[dict(stamps=(99,205)),dict(stamps=(120,125)),
                                   dict(pid=99),dict(count=1),dict(errors=1),dict(stamps=(120,)),
                                   dict(stamps=(120,301))])
def test_invalid_evidence(monkeypatch,params):
    journal(monkeypatch,**params)
    assert run.rounds(22,2,100,300) is None


def test_restart_and_expiry():
    assert run.resume(200)=={}
    run.persist({'a'*64:100, 'b'*64:690},700)
    worker=run.Receiver(lambda:701, durable=True)
    assert worker.floor(dict(version='a'*64,bound=1))==701
    assert worker.floor(dict(version='b'*64,bound=695))==695
    assert worker.floor(dict(version='b'*64,bound=689))==690
    assert worker.floor(dict(version='c'*64,bound=702))==702
    run.persist({'c'*64:750},700)
    with pytest.raises(ValueError):
        run.resume(710)


def test_live_switch_restart_unbind(fixture,monkeypatch):
    f=fixture
    clock=[f.now.timestamp()]
    setup_live(f,monkeypatch)
    permit=plans(f)['g6']
    prior=clock[0]-1.5
    run.persist({permit['version']:prior},clock[0]-.1)
    worker=run.Receiver(lambda:clock[0],durable=True)
    live=run.Streams(worker.activation,worker.floor)
    assert worker.floor(permit)==prior
    assert worker.floor(plans(f)['g9'])==clock[0]
    rows=[event('g6','old',prior-.25),event('g6','gap',prior+.25)]
    deliver(live,permit,rows)
    assert live.accepted==1
    requests=[]
    def source(req):
        snap=dict(f.live[req['slot']],at=clock[0])
        if req['op']=='read':
            requests.append(req)
            snap['rows']=rows if req['local']=='g6' else []
        return snap
    monkeypatch.setattr(run,'source',source)
    clock[0]+=30
    f.now+=timedelta(seconds=30)
    assert worker.cycle()==(3,0,0)
    sent=next(r for r in requests if r['local']=='g6')
    assert sent['since']==sent['activation']==prior
    assert next(r for r in requests if r['local']=='g9')['since']==worker.activation
    new=run.Receiver(lambda:clock[0]+2,durable=True)
    assert new.floor(permit)==clock[0]-15
    with db.SessionLocal() as session:
        link=session.get(CustomerGroupLink,(dg.DING,'g6'))
        link.customer=None
        session.commit()
        assert new.cycle()==(2,0,0)
        assert permit['version'] not in run.resume(clock[0]+3)
        link.customer='甲方示例'
        link.updated_at=f.now+timedelta(seconds=3)
        session.commit()
    fresh=plans(f)['g6']
    assert fresh['version']!=permit['version']
    assert new.floor(fresh)>=fresh['bound']>clock[0]
    with db.SessionLocal() as s:
        assert len(s.scalars(select(Message)).all())==1
        assert not s.scalar(select(SendTask)) and not s.scalar(select(Suggestion))
