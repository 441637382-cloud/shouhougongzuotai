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

SLOTS = ('support', 'operations')
OLD = '/opt/shouhou-ding-inbox/run.py'
STATE = Path('/run/shouhou-ding-inbox')
MAX_GAP = 600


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
            try:
                info = source(dict(slot=slot, op='groups'))
                if info['slot'] != slot or info['verified'] is not True:
                    raise ValueError
                live[slot] = info
            except Exception:
                errors += 1
        if not live:
            return 0, 0, errors
        plans = backend('plan', live=live)
        if self.durable and not errors:
            keys = {p['version'] for p in plans}
            self.inherited = {k: v for k, v in self.inherited.items() if k in keys}
            self.progress = {k: v for k, v in self.progress.items() if k in keys}
            persist(self.progress, self.clock())
        for plan in plans:
            try:
                slot = plan['slot']
                if slot not in live:
                    raise ValueError
                # 在每个群实际查询前重新核对动态绑定，不能沿用首轮名单。
                if plan not in backend('plan', live=live):
                    continue
                key = plan['version']
                floor = self.floor(plan)
                cut = max(floor, self.progress.get(key, 0))
                started = self.clock()
                packet = source(dict(slot=slot, op='read', since=cut, activation=floor,
                                     local=plan['local']))
                if packet['slot'] != slot or packet['verified'] is not True:
                    raise ValueError
                rows = packet.pop('rows')
                live[slot] = packet
                if plan not in backend('plan', live=live):
                    continue
                added = backend('accept', live=live, rows=rows, permit=plan, since=cut)
                accepted += added
                if plan not in backend('plan', live=live):
                    continue
                # 在当前绑定内保留短重叠，已存事件由数据库唯一约束去重。
                self.progress[key] = max(cut, started - 15)
                if self.durable:
                    persist(self.progress, self.clock())
            except Exception:
                errors += 1
        return len(plans), accepted, errors


def open_stream(slot):
    if slot not in SLOTS:
        raise ValueError
    req = dict(slot=slot, op='stream')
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


class Streams:
    """每个专号一个独立 all-group 消费者，绑定表只控制投递，不控制连接。"""
    def __init__(self, activation, floor=None):
        self.activation = activation
        self.floor = floor or (lambda p: max(self.activation, p['bound']))
        self.ready = set()
        self.guard = threading.Lock()
        self.accepted = self.errors = self.received = 0

    def consume(self, slot, proc):
        permits = {}
        live = {}
        while True:
            line = proc.stdout.readline(4 * 1024 * 1024)
            if not line or not line.endswith(b'\n'):
                return
            if line == b'ready\n':
                with self.guard:
                    self.ready.add(slot)
                continue
            if line in (b'open\n', b'ping\n'):
                proc.stdin.write(b'+')
                proc.stdin.flush()
                continue
            if line == b'pending\n':
                # 不向主机传未知群号或正文。每批重新取完整在群与已绑定交集。
                permits = {}
                try:
                    info = source(dict(slot=slot, op='groups'))
                    if info['slot'] != slot or info['verified'] is not True:
                        return
                    live = {slot: info}
                    plans = backend('plan', live=live) if info['groups'] else []
                    permits = {p['local']: p for p in plans if p['slot'] == slot}
                    if len(permits) != len(plans):
                        raise ValueError
                except Exception:
                    with self.guard:
                        self.errors += 1
                    return
                cuts = {cid: self.floor(p) for cid, p in permits.items()}
                proc.stdin.write(json.dumps(cuts, allow_nan=False).encode() + b'\n')
                proc.stdin.flush()
                continue
            rows = json.loads(line)
            if not permits or not isinstance(rows, dict) or not rows or not rows.keys() <= permits.keys():
                raise ValueError
            for cid, messages in rows.items():
                plan = permits[cid]
                if not isinstance(messages, list) or not messages:
                    raise ValueError
                try:
                    if plan not in backend('plan', live=live):
                        continue
                    # 后端在同一事务内复核在群、绑定版本、归属和消息时间。
                    n = backend('accept', permit=plan, live=live, rows=messages,
                                since=self.floor(plan))
                    with self.guard:
                        self.accepted += n
                        self.received += len(messages)
                except Exception:
                    with self.guard:
                        self.errors += 1
            permits = {}

    def watch(self, slot):
        delay = 1
        while True:
            try:
                proc = open_stream(slot)
                try:
                    self.consume(slot, proc)
                finally:
                    close_stream(proc)
            except Exception:
                pass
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
        try:
            print('repair groups=%d received=%d errors=%d' % worker.cycle(), flush=True)
        except Exception:
            print('repair unavailable', flush=True)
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
    streams = Streams(worker.activation, worker.floor)
    for slot in SLOTS:
        threading.Thread(target=streams.watch, args=(slot,), daemon=True).start()
    threading.Thread(target=repair, args=(worker,), daemon=True).start()
    while True:
        print('live ready=%d support=%d operations=%d matched=%d received=%d errors=%d' % streams.stats(), flush=True)
        time.sleep(5)
