"""隔离管道、进程失效与真实 bound.main 协议，不调用设备或容器。"""
import io
import json
import sys
from types import SimpleNamespace
import pytest
from sqlalchemy import select
from app import db
from app.models import Message, SendTask, Suggestion, CustomerGroupLink
from app import ding_groups as dg
from tests.test_bound_streams import fixture, event, run, plans


def test_real_frames(fixture, monkeypatch, capsys):
    f = fixture
    p = plans(f)['g6']
    from app.channels.dingtalk import bound
    monkeypatch.setattr(bound,'datetime',SimpleNamespace(now=lambda _: f.now))
    packet = dict(enabled=True, live=f.live)
    row = event('g6','single',f.now.timestamp()-1)
    def send():
        delivery = dict(packet, permit=p, rows=[row], since=f.now.timestamp()-2)
        data = ''.join(op+' '+json.dumps(body)+'\n' for op,body in
                      [('plan',packet),('plan',packet),('accept',delivery),('accept',delivery)])
        mock = SimpleNamespace(buffer=io.BytesIO(data.encode()))
        with monkeypatch.context() as m:
            m.setattr(sys, 'stdin', mock)
            m.setattr(sys, '__stdin__', mock)
            m.setattr(sys, 'argv', [])
            exec(run.BRIDGE,{})
        log = capsys.readouterr()
        assert not log.err and 'single' not in log.out
        return [json.loads(line) for line in log.out.splitlines()]
    a,b,n,dupe=send()
    assert p in a and p in b and (n,dupe)==(1,0)
    with db.SessionLocal() as s:
        assert not s.scalar(select(SendTask)) and not s.scalar(select(Suggestion))
        assert s.scalar(select(Message))
        s.get(CustomerGroupLink,(dg.DING,'g6')).customer=None
        s.commit()
    a,b,n,dupe=send()
    assert p not in a and p not in b and n==dupe==0


class Pipe:
    def __init__(self, replies):
        self.stdout=io.BytesIO(replies)
        self.stdin=io.BytesIO()
        self.poll=lambda:None
        self.kill=lambda:None
    def wait(self, timeout):
        self.frames=self.stdin.getvalue() if not self.stdin.closed else b''
        return 0


def test_reuse_two_packets(fixture,monkeypatch,capsys):
    f=fixture
    plan=plans(f)['g6']
    reply=json.dumps([plan]).encode()+b'\n'
    commands=[]
    channel=Pipe((reply+reply+b'1\n')*2)
    def launch(args,**kw):
        commands.append(args)
        return channel
    monkeypatch.setattr(run.subprocess,'Popen',launch)
    monkeypatch.setattr(run,'source',lambda req:f.live[req['slot']])
    raw=b''.join(b'pending\n'+json.dumps({'g6':[event('g6',mid,f.now.timestamp()-1)]}).encode()+b'\n'
                 for mid in ['secret-one','secret-two'])
    stream=run.Streams(f.now.timestamp()-2,warm=True)
    stream.consume('support',Pipe(raw))
    assert len(commands)==1 and stream.accepted==2
    assert channel.stdin.closed and channel.stdout.closed
    out=capsys.readouterr().out
    assert out.count('live_ms ')==2 and 'secret' not in out and 'g6' not in out
    assert 'secret' not in str(commands)


@pytest.mark.parametrize('bad',[b'',b'1',b'null\n',b'[]\n',b'false\n',b'-1\n'])
def test_bad_write_never_retried(monkeypatch,bad):
    pipes=[Pipe(bad),Pipe(b'[]\n')]
    monkeypatch.setattr(run.subprocess,'Popen',lambda *a,**kw:pipes.pop(0))
    bridge=run.LiveBackend()
    with pytest.raises(ValueError):
        bridge('accept')
    assert bridge.proc is None and len(pipes)==1
    assert bridge('plan')==[]
    bridge.close()


def test_repair_yields_only_busy_slot(monkeypatch):
    order=[]
    class Gate:
        def __init__(self,slot):
            self.slot=slot
            self.busy=False
        def wait(self,timeout):
            assert timeout==15
            if self.busy:
                order.append(self.slot)
        def set(self): self.busy=False
        def clear(self): self.busy=True
    gates={slot:Gate(slot) for slot in run.SLOTS}
    monkeypatch.setattr(run,'IDLE',gates)
    def listing(req):
        if not order:
            assert gates['support'].busy and not gates['operations'].busy
            run.Receiver().cycle()
            raise ValueError
        return dict(slot=req['slot'],verified=True,groups=[])
    monkeypatch.setattr(run,'source',listing)
    monkeypatch.setattr(run,'backend',lambda *a,**kw:[])
    run.Streams(0).consume('support', Pipe(b'pending\n'))
    assert order==['support'] and not gates['support'].busy
