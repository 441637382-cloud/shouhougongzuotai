"""仅合成设备与单调时钟，覆盖真实线程交错及原有等待上限。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from types import SimpleNamespace
import io
import threading
import pytest
from scripts.ding_bound import run, reader
from tests.test_bound_streams import Device


@pytest.fixture
def gates(monkeypatch):
    clock=[100.]
    idle={slot:threading.Event() for slot in run.SLOTS}
    for event in idle.values():
        event.set()
    schedule={slot:run.Renewal() for slot in run.SLOTS}
    monkeypatch.setattr(run,'IDLE',idle)
    monkeypatch.setattr(run,'RENEWALS',schedule)
    monkeypatch.setattr(run,'monotonic',lambda:clock[0])
    return clock,schedule['support'],idle['support']


@pytest.mark.parametrize('recover',[True,False])
def test_parallel_renew_or_disconnect(gates,monkeypatch,recover):
    clock,gate,idle=gates
    gate.reset(True)
    clock[0]+=21
    waiting=threading.Event()
    original=gate.condition.wait
    def hook(timeout):
        waiting.set()
        return original(timeout)
    monkeypatch.setattr(gate.condition,'wait',hook)
    with ThreadPoolExecutor(2) as pool:
        task=pool.submit(gate.wait_turn,idle)
        try:
            assert waiting.wait(1)
            assert not task.done()
            pool.submit(run.RENEWALS['operations'].wait_turn,run.IDLE['operations']).result(1)
            clock[0]+=11
        finally:
            gate.reset(recover)
        task.result(1)
    assert gate.due==(162 if recover else None)


def test_hung_renewal_and_busy_event_bounded(gates,monkeypatch):
    clock,gate,idle=gates
    gate.reset(True)
    clock[0]+=20
    waits=[]
    def busy(timeout):
        waits.append(timeout)
        clock[0]+=8
    def stalled(timeout):
        waits.append(timeout)
        clock[0]+=timeout
        return False
    monkeypatch.setattr(idle,'wait',busy)
    monkeypatch.setattr(gate.condition,'wait',stalled)
    gate.wait_turn(idle)
    assert waits==[15,7] and clock[0]==135
    clock[0]=150
    gate.wait_turn(idle)
    assert waits==[15,7,15]


def test_protocol_and_release(gates):
    clock,gate,idle=gates
    class Feed(io.BytesIO):
        def readline(self,*a):
            line=super().readline(*a)
            if line==b'renewed\n':
                assert gate.due==130
                clock[0]+=32
            if not line:
                assert gate.due==162
            return line
    proc=SimpleNamespace(stdout=Feed(b'open\nready\nrenewed\nping\n'),stdin=io.BytesIO())
    run.Streams(0).consume('support',proc)
    assert gate.due is None and idle.is_set() and proc.stdin.getvalue()==b'++'


@pytest.mark.parametrize('failed',[True,False])
def test_device_only_signals_success(monkeypatch,capsys,failed):
    clock=[0]
    dev=Device()
    dev.env=lambda:{}
    identities=iter(['verified','wrong' if failed else 'verified'])
    dev._identity=lambda:next(identities)
    monkeypatch.setattr(reader,'time',SimpleNamespace(monotonic=lambda:clock[0]))
    monkeypatch.setattr(reader,'authorize',lambda _:None)
    proc=SimpleNamespace(stdout=object(),stderr=object(),stdin=io.BytesIO(),poll=lambda:None,wait=lambda timeout:0)
    monkeypatch.setattr(reader.subprocess,'Popen',lambda *a,**kw:proc)
    def poll(*a):
        clock[0]+=30
        return ([0] if clock[0]>30 else [],[],[])
    monkeypatch.setattr(reader.select,'select',poll)
    with pytest.raises(ValueError) if failed else nullcontext():
        reader.stream(dev,{'slot':'support'},lambda _:nullcontext())
    assert capsys.readouterr().out==('' if failed else 'renewed\n')


def test_repair_rechecks_binding_after_yield(gates,monkeypatch):
    clock,gate,idle=gates
    gate.reset(True)
    plan=dict(slot='support',version='sample',local='group',bound=1)
    allowed=[plan]
    reads=[]
    def source(req):
        if req['op']=='read':
            reads.append(req['since'])
        return dict(slot=req['slot'],verified=True,groups=[],rows=[])
    def backend(op,**kw):
        if op=='plan':
            if clock[0]==100:clock[0]+=21
            return list(allowed)
        return 0
    def renew(timeout):
        allowed.clear()
        clock[0]+=11
        gate.reset(True)
        return True
    monkeypatch.setattr(gate.condition,'wait',renew)
    monkeypatch.setattr(run,'source',source)
    monkeypatch.setattr(run,'backend',backend)
    worker=run.Receiver(lambda:clock[0])
    assert worker.cycle()==(1,0,0)
    assert not reads and not worker.progress
    allowed.append(plan)
    assert worker.cycle()==(1,0,0)
    assert reads==[100] and worker.progress=={'sample':117}
