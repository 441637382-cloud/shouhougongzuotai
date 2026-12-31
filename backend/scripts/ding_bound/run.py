"""独立只收进程。默认退出，所有输入输出仅在主机进程间传递，终端只输出计数。"""
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from time import monotonic

SLOTS = ('support', 'operations')
OLD = '/opt/shouhou-ding-inbox/run.py'
STATE = Path('/run/shouhou-ding-inbox')
MAX_GAP = 600


# 每五秒按固定枚举合并。绝不拼接异常、请求、槽位和外部返回值。
_DEVICE = dict(enumerate((
    'init', 'lock', 'identity_before', 'inventory', 'read', 'identity_after',
    'identity_stream', 'identity_delivery', 'open', 'heartbeat', 'permit',
    'listener_start', 'listener_io', 'frame', 'delivery'), 30))
_PHASES = frozenset(('launch', 'listen', 'groups', 'plan', 'recheck', 'accept',
                     'persist', 'read', 'bridge', 'check_after', 'check_commit', 'cycle'))
_diag = {}
_diag_lock = threading.Lock()


def failure(path, phase, started, exc=None, code=None):
    if path not in ('stream', 'repair') or phase not in _PHASES:
        return
    if phase in ('groups', 'read') and isinstance(exc, subprocess.CalledProcessError):
        code = exc.returncode
    reason = 'exit' if exc is None else 'error'
    if isinstance(exc, subprocess.TimeoutExpired):
        reason = 'timeout'
    elif type(code) is int and code in _DEVICE:
        reason = _DEVICE[code]
    elif type(code) is int and code - 40 in _DEVICE:
        reason = _DEVICE[code - 40] + '_timeout'
    ms = max(0, min(86400000, int((monotonic() - started) * 1000)))
    with _diag_lock:
        key = path, phase, reason
        n, peak = _diag.get(key, (0, 0))
        _diag[key] = min(n+1, 999999), max(ms, peak)


def _emit(line):
    try:
        print(line, flush=True)
    except OSError:
        pass  # 诊断输出失败不能中断补漏或实时监听。


def report():
    with _diag_lock:
        batch = list(_diag.items())
        _diag.clear()
    for (path, phase, reason), (n, ms) in batch:
        field = 'lifetime_ms' if phase == 'listen' else 'max_ms'
        _emit('diag path=%s phase=%s reason=%s count=%d %s=%d' %
              (path, phase, reason, n, field, ms))


def progress_summary(worker, start):
    now = worker.clock()
    oldest = max((now - t for t in worker.progress.values()), default=-1)
    _emit('diag repair_ms=%d checkpoints=%d oldest_s=%d' %
          (min(86400000, int((monotonic()-start)*1000)), len(worker.progress),
           min(86400, max(-1, int(oldest)))))


def state_path():
    # /run 随主机启动清空。只保留许可版本摘要和时间，禁止正文、账号、群号和客户名。
    STATE.mkdir(mode=0o700, exist_ok=True)
    if STATE.is_symlink() or STATE.stat().st_uid != os.geteuid() or STATE.stat().st_mode & 0o077:
        raise ValueError
    return STATE / 'progress.json'


def persist(progress, now, previous=None):
    path = state_path()
    temp = path.with_suffix('.new')
    with os.fdopen(os.open(str(temp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600), 'w') as f:
        json.dump(dict(saved=now, cuts=progress, previous=previous), f, allow_nan=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(str(temp), str(path))


def rounds(pid, count, captured, now):
    # 原程序每轮结束打印一次并休眠 10 秒。要求快照后同 PID 连续两轮完整、无错。
    output = subprocess.check_output(['/usr/bin/journalctl', '--no-pager', '-b', '-u',
        'shouhou-ding-inbox.service', '_PID=' + str(pid), '-n', '2', '-o', 'json'],
        stderr=subprocess.DEVNULL, timeout=10)
    stamps = []
    for line in output.splitlines():
        row = json.loads(line)
        if (str(row['_PID']) != str(pid) or not re.fullmatch(
                r'groups=%d received=[0-9]+ errors=0' % count, row['MESSAGE'])):
            return None
        stamps.append(int(row['__REALTIME_TIMESTAMP']) / 1000000)
    if len(stamps) != 2 or not captured <= stamps[0] < stamps[0] + 10 < stamps[1] <= now:
        return None
    return stamps[0] + 10


def old_pid():
    line = subprocess.check_output(['/usr/bin/systemctl', 'show', '-p', 'MainPID',
                                    'shouhou-ding-inbox.service'], timeout=10)
    pid = int(line.decode().strip().split('=')[1])
    if pid <= 1 or OLD.encode() not in Path('/proc/%d/cmdline' % pid).read_bytes().split(b'\0'):
        raise ValueError
    if hashlib.sha256(Path(OLD).read_bytes()).hexdigest() != '838add1f551c12395654f05c0d22fd9e33326bfb6570016a1515743e8dd55bde':
        raise ValueError
    return pid


def prepare():
    # 仅首次替换原轮询时由唯一发布人运行，不接收外部时间参数或任意群名单。
    pid = old_pid()
    live = {slot: source(dict(slot=slot, op='groups')) for slot in SLOTS}
    if any(info['verified'] is not True or info['slot'] != slot for slot, info in live.items()):
        raise ValueError
    plans = backend('plan', live=live)
    captured = time.time()
    if not plans or any(p['bound'] > captured for p in plans):
        raise ValueError
    until = time.monotonic() + MAX_GAP
    while time.monotonic() < until:
        if old_pid() != pid:
            raise ValueError
        now = time.time()
        cut = rounds(pid, len(plans), captured, now)
        if cut and now - cut <= MAX_GAP:
            persist({p['version']: cut for p in plans}, now, dict(pid=pid, captured=captured))
            print('handoff groups=%d start=%d' % (len(plans), cut), flush=True)
            return
        time.sleep(2)
    raise ValueError


def resume(now):
    path = state_path()
    if not path.exists():
        return {}
    with os.fdopen(os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW)) as f:
        if os.fstat(f.fileno()).st_uid != os.geteuid() or os.fstat(f.fileno()).st_mode & 0o077:
            raise ValueError
        data = json.load(f)
    saved = data['saved']
    if not 0 <= now - saved <= MAX_GAP:
        print('handoff expired', flush=True)
        return {}
    cuts = data['cuts']
    if any(not re.fullmatch('[a-f0-9]{64}', k) or not math.isfinite(v) or v > saved for k,v in cuts.items()):
        raise ValueError
    if data['previous']:
        old = data['previous']
        latest = rounds(old['pid'], len(cuts), old['captured'], now)
        if not latest or latest < max(cuts.values()):
            raise ValueError
        cuts = {key: latest for key in cuts}
    # 旧轮次交接标记只消费一次，重启只认逐群成功进度，不用事件到达时间推进。
    cuts = {key: value for key, value in cuts.items() if now - value <= MAX_GAP}
    persist(cuts, now)
    return cuts


def invoke(name, args, data):
    return json.loads(subprocess.check_output(
        ['/usr/bin/docker', 'exec', '-i', name] + args, input=data,
        stderr=subprocess.DEVNULL, timeout=100))


def source(req):
    slot = req['slot']
    if slot not in SLOTS:
        raise ValueError
    code = Path(__file__).with_name('reader.py').read_bytes()
    # 请求只通过标准输入传入，进程参数不出现群号。
    start = ('import sys;sys.argv=["reader",%r]\n' % json.dumps(req)).encode()
    return invoke('shouhou-ding-' + slot, ['python3', '-I', '-S', '-B', '-'], start + code)


def backend(op, **payload):
    return invoke('shouhou-backend', ['python', '-B', '-m', 'app.channels.dingtalk.bound', op],
                  json.dumps(dict(enabled=True, **payload)).encode())


# 只让尚未开始的同号补漏短暂让行。已在进行的读取仍由原设备锁保护。
IDLE = {slot: threading.Event() for slot in SLOTS}
for signal in IDLE.values():
    signal.set()


class Renewal:
    """只用于调度。到期前预留一段同号设备锁窗口，不替代实际锁或任何校验。"""
    def __init__(self):
        self.condition = threading.Condition()
        self.due = None

    def reset(self, connected):
        with self.condition:
            self.due = monotonic() + 30 if connected else None
            self.condition.notify_all()

    def wait_turn(self, idle):
        # 共用原来每次最多 15 秒的让行预算，重连、持续事件均不能续期。
        end = monotonic() + 15
        idle.wait(15)
        waited = False
        with self.condition:
            while self.due is not None:
                now = monotonic()
                # 覆盖计划复核及正常读锁耗时。过期太久按连接卡住处理。
                if not -15 <= self.due - now <= 10 or now >= end:
                    break
                waited = True
                if not self.condition.wait(end - now):
                    return
        # 让行期间若又有实时事件进入，仅等剩余时间。绝不持条件锁等待设备。
        if waited:
            idle.wait(max(0, end - monotonic()))


RENEWALS = {slot: Renewal() for slot in SLOTS}


class Receiver:
    def __init__(self, clock=time.time, durable=False):
        self.clock = clock
        self.activation = clock()
        self.durable = durable
        self.inherited = resume(self.activation) if durable else {}
        self.progress = dict(self.inherited)

    def floor(self, plan):
        return max(self.inherited.get(plan['version'], self.activation), plan['bound'])

    def cycle(self):
        live, errors, accepted = {}, 0, 0
        for slot in SLOTS:
            phase, start = 'groups', monotonic()
            try:
                RENEWALS[slot].wait_turn(IDLE[slot])
                start = monotonic()
                info = source(dict(slot=slot, op='groups'))
                if info['slot'] != slot or info['verified'] is not True:
                    raise ValueError
                live[slot] = info
            except Exception as exc:
                failure('repair', phase, start, exc)
                errors += 1
        if not live:
            return 0, 0, errors
        self.step, self.since = 'plan', monotonic()
        plans = backend('plan', live=live)
        self.step, self.since = 'cycle', monotonic()
        if self.durable and not errors:
            keys = {p['version'] for p in plans}
            self.inherited = {k: v for k, v in self.inherited.items() if k in keys}
            self.progress = {k: v for k, v in self.progress.items() if k in keys}
            self.step, self.since = 'persist', monotonic()
            persist(self.progress, self.clock())
            self.step, self.since = 'cycle', monotonic()
        for plan in plans:
            phase, start = 'recheck', monotonic()
            try:
                slot = plan['slot']
                if slot not in live:
                    raise ValueError
                RENEWALS[slot].wait_turn(IDLE[slot])
                start = monotonic()
                # 在每个群实际查询前重新核对动态绑定，不能沿用首轮名单。
                if plan not in backend('plan', live=live):
                    continue
                key = plan['version']
                floor = self.floor(plan)
                cut = max(floor, self.progress.get(key, 0))
                started = self.clock()
                phase, start = 'read', monotonic()
                packet = source(dict(slot=slot, op='read', since=cut, activation=floor,
                                     local=plan['local']))
                if packet['slot'] != slot or packet['verified'] is not True:
                    raise ValueError
                rows = packet.pop('rows')
                live[slot] = packet
                phase, start = 'check_after', monotonic()
                if plan not in backend('plan', live=live):
                    continue
                phase, start = 'accept', monotonic()
                added = backend('accept', live=live, rows=rows, permit=plan, since=cut)
                accepted += added
                phase, start = 'check_commit', monotonic()
                if plan not in backend('plan', live=live):
                    continue
                # 在当前绑定内保留短重叠，已存事件由数据库唯一约束去重。
                self.progress[key] = max(cut, started - 15)
                if self.durable:
                    phase, start = 'persist', monotonic()
                    persist(self.progress, self.clock())
            except Exception as exc:
                failure('repair', phase, start, exc)
                errors += 1
        return len(plans), accepted, errors


def open_stream(slot):
    if slot not in SLOTS:
        raise ValueError
    req = dict(slot=slot, op='stream', identify=True)
    # 脚本与目标走 stdin。只传脚本长度给 docker，剩余 stdin 只传控制与过滤范围。
    bootstrap = ('import sys;sys.argv=["reader",%r]\n' % json.dumps(req)).encode()
    code = bootstrap + Path(__file__).with_name('reader.py').read_bytes()
    proc = subprocess.Popen(['/usr/bin/docker', 'exec', '-i', 'shouhou-ding-' + slot,
                             'python3', '-I', '-S', '-B', '-u', '-c',
                             'import sys;exec(sys.stdin.buffer.read(%d))' % len(code)],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        proc.stdin.write(code)
        proc.stdin.flush()
        return proc
    except Exception:
        close_stream(proc)
        raise


def close_stream(proc):
    try:
        proc.stdin.close()
    except OSError:
        pass
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        # 只结束本机 docker exec 客户端；容器内通过 stdin EOF 或心跳超时收尾。
        proc.terminate()
        proc.wait()
    proc.stdout.close()


# 复用正式容器内的同一入口。仅常驻模块，每帧仍由 bound.main 新建会话、
# 取当前时刻和事务内复核。无网络入口，不跨请求保存许可、正文或事务。
BRIDGE = """
import io, sys
from app.channels.dingtalk import bound
pipe = sys.stdin.buffer
def dispatch():
    line = pipe.readline(16 * 1024 * 1024)
    if not line:
        return False
    if not line.endswith(b'\\n'):
        raise ValueError
    op, body = line.split(b' ', 1)
    if op not in (b'plan', b'accept'):
        raise ValueError
    sys.argv = ['bound', op.decode('ascii')]
    with io.BytesIO(body) as frame:
        sys.stdin = frame
        try:
            bound.main()
        finally:
            sys.stdin = sys.__stdin__
    return True
while dispatch():
    pass
"""


class LiveBackend:
    """每个实时流独占一条顺序管道。失联重建，不重试结果不明的写入。"""
    def __init__(self):
        self.proc = None

    def warm(self):
        if self.proc is not None and self.proc.poll() is None:
            return
        self.close()
        self.proc = subprocess.Popen(['/usr/bin/docker', 'exec', '-i', 'shouhou-backend',
                                      'python', '-B', '-u', '-c', BRIDGE],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL)

    def close(self):
        proc, self.proc = self.proc, None
        if proc is not None:
            close_stream(proc)

    def __call__(self, op, **payload):
        if op not in ('plan', 'accept'):
            raise ValueError
        self.warm()
        proc = self.proc
        frame = op.encode() + b' ' + json.dumps(dict(enabled=True, **payload), allow_nan=False).encode() + b'\n'
        if len(frame) > 16 * 1024 * 1024:
            raise ValueError
        timer = threading.Timer(100, proc.kill)
        timer.daemon = True
        timer.start()
        try:
            proc.stdin.write(frame)
            proc.stdin.flush()
            line = proc.stdout.readline(16 * 1024 * 1024)
            if not line.endswith(b'\n'):
                raise ValueError
            result = json.loads(line)
            if not (isinstance(result, list) if op == 'plan' else type(result) is int and result >= 0):
                raise ValueError
            return result
        except Exception:
            self.close()
            raise
        finally:
            timer.cancel()


class Streams:
    """每个专号一个独立 all-group 消费者，绑定表只控制投递，不控制连接。"""
    def __init__(self, activation, floor=None, warm=False):
        self.warm = warm
        self.activation = activation
        self.floor = floor or (lambda p: max(self.activation, p['bound']))
        self.ready = set()
        self.identities = {}
        self.guard = threading.Lock()
        self.accepted = self.errors = self.received = 0

    def consume(self, slot, proc):
        bridge = LiveBackend() if self.warm else None
        try:
            self._consume(slot, proc, bridge)
        finally:
            RENEWALS[slot].reset(False)
            IDLE[slot].set()
            with self.guard:
                self.identities.pop(slot, None)
            if bridge is not None:
                bridge.close()

    def _consume(self, slot, proc, bridge):
        call = bridge or backend
        permits = {}
        live = {}
        while True:
            line = proc.stdout.readline(4 * 1024 * 1024)
            if not line or not line.endswith(b'\n'):
                return
            if re.fullmatch(b'identity [0-9a-f]{64}\n', line):
                with self.guard:
                    self.identities[slot] = dict(slot=slot, self_fingerprint=line[9:-1].decode('ascii'),
                                                 self_verified_at=time.time())
                continue
            if line == b'renewed\n':
                RENEWALS[slot].reset(True)
                continue
            if line == b'open\n':
                RENEWALS[slot].reset(True)
            if line == b'ready\n':
                with self.guard:
                    self.ready.add(slot)
                continue
            if line in (b'open\n', b'ping\n'):
                IDLE[slot].set()
                proc.stdin.write(b'+')
                proc.stdin.flush()
                continue
            if line == b'pending\n':
                IDLE[slot].clear()
                # 不向主机传未知群号或正文。每批重新取完整在群与已绑定交集。
                permits = {}
                try:
                    phase, batch_start = 'bridge', monotonic()
                    tick = batch_start
                    if bridge is not None:
                        bridge.warm()
                    phase, tick = 'groups', monotonic()
                    info = source(dict(slot=slot, op='groups'))
                    listed = monotonic()
                    if info['slot'] != slot or info['verified'] is not True:
                        return
                    # The other slot contributes exclusion evidence, never another group's permit.
                    with self.guard:
                        live = {**self.identities, slot: info}
                    phase, tick = 'plan', listed
                    plans = call('plan', live=live) if info['groups'] else []
                    allowed = monotonic()
                    permits = {p['local']: p for p in plans if p['slot'] == slot}
                    if len(permits) != len(plans):
                        raise ValueError
                except Exception as exc:
                    failure('stream', phase, tick, exc)
                    with self.guard:
                        self.errors += 1
                    return
                cuts = {cid: self.floor(p) for cid, p in permits.items()}
                proc.stdin.write(json.dumps(cuts, allow_nan=False).encode() + b'\n')
                proc.stdin.flush()
                continue
            IDLE[slot].set()
            arrived = monotonic()
            rows = json.loads(line)
            if not permits or not isinstance(rows, dict) or not rows or not rows.keys() <= permits.keys():
                raise ValueError
            for cid, messages in rows.items():
                plan = permits[cid]
                if not isinstance(messages, list) or not messages:
                    raise ValueError
                try:
                    phase, checking = 'recheck', monotonic()
                    tick = checking
                    if plan not in call('plan', live=live):
                        continue
                    # 后端在同一事务内复核在群、绑定版本、归属和消息时间。
                    phase, tick = 'accept', monotonic()
                    checked = tick
                    n = call('accept', permit=plan, live=live, rows=messages,
                                since=self.floor(plan))
                    with self.guard:
                        self.accepted += n
                        self.received += len(messages)
                    if n:
                        costs = (listed-batch_start, allowed-listed, arrived-allowed,
                                 checked-checking, monotonic()-checked)
                        print('live_ms inventory=%d plan=%d device=%d recheck=%d accept=%d' %
                              tuple(int(t * 1000) for t in costs), flush=True)
                except Exception as exc:
                    failure('stream', phase, tick, exc)
                    with self.guard:
                        self.errors += 1
            permits = {}

    def watch(self, slot):
        delay = 1
        while True:
            phase, started, proc = 'launch', monotonic(), None
            try:
                proc = open_stream(slot)
                phase = 'listen'
                try:
                    self.consume(slot, proc)
                finally:
                    close_stream(proc)
            except Exception as exc:
                failure('stream', phase, started, exc)
            else:
                failure('stream', phase, started, code=getattr(proc, 'returncode', None))
            with self.guard:
                if slot in self.ready:
                    delay = 1
                self.ready.discard(slot)
                self.errors += 1
            time.sleep(delay)
            delay = min(30, delay * 2)

    def stats(self):
        with self.guard:
            result = (len(self.ready), int('support' in self.ready), int('operations' in self.ready),
                      self.received, self.accepted, self.errors)
            self.received = self.accepted = self.errors = 0
            return result


def repair(worker):
    # 原有轮询仅做低频补漏，始终以本次启动、当前绑定和重叠游标中的最晚时刻为界。
    while True:
        started = monotonic()
        worker.step, worker.since = 'cycle', started
        try:
            print('repair groups=%d received=%d errors=%d' % worker.cycle(), flush=True)
        except Exception as exc:
            failure('repair', worker.step, worker.since, exc)
            print('repair unavailable', flush=True)
        progress_summary(worker, started)
        time.sleep(60)


def claim_runner():
    # 使用既有服务入口的 inode，与原轮询版以及不同发布目录的新版互斥。
    fd = os.open(OLD, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        os.close(fd)
        raise
    return fd


if __name__ == '__main__':
    if sys.argv[1:] == ['--prepare-handoff']:
        try:
            prepare()
        except Exception:
            sys.exit('handoff unavailable')
        raise SystemExit(0)
    if sys.argv[1:] != ['--receive-new-bound-only']:
        raise SystemExit(2)
    fd = claim_runner()
    worker = Receiver(durable=True)
    print('handoff restored=%d' % len(worker.inherited), flush=True)
    streams = Streams(worker.activation, worker.floor, warm=True)
    for slot in SLOTS:
        threading.Thread(target=streams.watch, args=(slot,), daemon=True).start()
    threading.Thread(target=repair, args=(worker,), daemon=True).start()
    while True:
        print('live ready=%d support=%d operations=%d matched=%d received=%d errors=%d' % streams.stats(), flush=True)
        report()
        time.sleep(5)
