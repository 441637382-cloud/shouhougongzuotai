"""仅合成异常，不读取外部数据。"""
import io
import subprocess
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from scripts.ding_bound import run,reader
from tests.test_bound_streams import Device


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setattr(run,'_diag',{})
    monkeypatch.setattr(run,'monotonic',lambda:7.5)


@pytest.mark.parametrize('code,tag',[(31,'lock'),(32,'identity_before'),(33,'inventory'),(34,'read'),
    (35,'identity_after'),(36,'identity_stream'),(37,'identity_delivery'),(40,'permit'),(41,'listener_start'),
    (42,'listener_io'),(76,'identity_stream_timeout'),(125,'error')])
def test_fixed_codes(code,tag,capsys):
    for _ in range(3):
        run.failure('repair','read',7,subprocess.CalledProcessError(code,'PRIVATE',output=b'PRIVATE',stderr=b'PRIVATE'))
    run.failure('PRIVATE','read',1)
    run.failure('repair','PRIVATE',1)
    run.report()
    run.report()
    assert capsys.readouterr().out=='diag path=repair phase=read reason=%s count=3 max_ms=500\n'%tag


def test_locked_and_failed_identity(monkeypatch):
    monkeypatch.setattr(reader.time,'sleep',lambda _:None)
    def blocked(_):raise BlockingIOError('PRIVATE')
    with pytest.raises(BlockingIOError),reader.device_guard(blocked,'PRIVATE'):
        pytest.fail()
    assert reader._stage==31
    dev=Device()
    dev._identity=lambda:'wrong'
    with pytest.raises(ValueError): reader.execute(dev,dict(slot='support',op='groups'))
    assert reader._stage==32
    with pytest.raises(ValueError): reader.stream(dev,dict(slot='support'),lambda _:nullcontext())
    assert reader._stage==36


def test_repair_preserves_cursor(monkeypatch,capsys):
    worker=run.Receiver(lambda:702.)
    worker.progress={'PRIVATE':100}
    def bad(req):raise subprocess.TimeoutExpired('PRIVATE',100,output=b'PRIVATE')
    monkeypatch.setattr(run,'source',bad)
    class End(Exception):pass
    def sleep(t):
        assert t==60
        raise End
    monkeypatch.setattr(run,'time',SimpleNamespace(sleep=sleep))
    with pytest.raises(End):run.repair(worker)
    run.report()
    assert worker.progress=={'PRIVATE':100}
    assert capsys.readouterr().out.splitlines()==['repair groups=0 received=0 errors=2',
        'diag repair_ms=0 checkpoints=1 oldest_s=602',
        'diag path=repair phase=groups reason=timeout count=2 max_ms=0']


def test_exit_keeps_retry_and_counters(monkeypatch,capsys):
    proc=SimpleNamespace(stdout=io.BytesIO(b'ready\n'),stdin=io.BytesIO(),returncode=31)
    monkeypatch.setattr(run,'open_stream',lambda _:proc)
    monkeypatch.setattr(run,'close_stream',lambda _:None)
    class End(Exception):pass
    def sleep(t):
        assert t==1
        raise End
    monkeypatch.setattr(run,'time',SimpleNamespace(sleep=sleep))
    stream=run.Streams(0)
    with pytest.raises(End):stream.watch('support')
    assert stream.stats()==(0,0,0,0,0,1)
    run.report()
    assert capsys.readouterr().out=='diag path=stream phase=listen reason=lock count=1 lifetime_ms=0\n'


def test_fail_closed_output_and_gate(monkeypatch,capsys):
    def failed(*args,**kwargs):
        raise BrokenPipeError('PRIVATE')
    monkeypatch.setattr(run,'print',failed,raising=False)
    run.failure('repair','plan',7,ValueError('PRIVATE'))
    run.report()
    run.progress_summary(run.Receiver(lambda:0),7)
    assert not capsys.readouterr().out


def test_listener_timeout_code_and_no_stderr(monkeypatch,capsys):
    import runpy, sys
    from pathlib import Path
    src=Path(reader.__file__).read_text()
    class FakeDevice(Device):
        def __init__(self,config): pass
        def _check_home(self):pass
        def _identity(self):raise subprocess.TimeoutExpired(['PRIVATE'],30,stderr=b'PRIVATE')
    fake=dict(Device=FakeDevice,Config=SimpleNamespace(load=lambda s:None),Slot=str,
              _directory_lock=lambda _:nullcontext())
    monkeypatch.setattr(runpy,'run_path',lambda _:fake)
    monkeypatch.setattr(sys,'argv',['reader','{"op":"stream","slot":"support"}'])
    import hashlib
    digest='bd6c6871eccb599a108802754567cbff1bf99e50f71508a8784d5330939bf3bb'
    src=src.replace(digest,hashlib.sha256(b'mock').hexdigest())
    with pytest.raises(SystemExit) as ex:
        exec(src,{'__name__':'__main__','open':lambda *a:io.BytesIO(b'mock')})
    assert ex.value.code==76
    out=capsys.readouterr()
    assert not out.out and not out.err


def test_independent_batch_group_and_failure_clocks(monkeypatch,capsys):
    import io
    clock=[100]
    monkeypatch.setattr(run,'monotonic',lambda:clock[0])
    groups=[dict(slot='support',local=k,bound=1) for k in ('x','y','z')]
    def source(req):
        clock[0]+=2
        return dict(slot='support',verified=True,groups=[{}])
    def call(op,**kw):
        if op=='plan':
            clock[0]+=1
            return groups
        key=kw['permit']['local']
        clock[0]+={'x':2,'y':4,'z':5}[key]
        if key=='y':
            raise RuntimeError('PRIVATE')
        return 1
    class Feed(io.BytesIO):
        def readline(self,*a):
            line=super().readline(*a)
            if line.startswith(b'{'):
                clock[0]+=3
            return line
    monkeypatch.setattr(run,'source',source)
    monkeypatch.setattr(run,'backend',call)
    packet=b'pending\n{"x":[{}],"y":[{}],"z":[{}]}\n'
    stream=run.Streams(1)
    stream.consume('support',SimpleNamespace(stdout=Feed(packet*2),stdin=io.BytesIO()))
    assert stream.accepted==4 and stream.errors==2
    run.report()
    assert capsys.readouterr().out.splitlines()==[
        'live_ms inventory=2000 plan=1000 device=3000 recheck=1000 accept=2000',
        'live_ms inventory=2000 plan=1000 device=3000 recheck=1000 accept=5000']*2+[
        'diag path=stream phase=accept reason=error count=2 max_ms=4000']
