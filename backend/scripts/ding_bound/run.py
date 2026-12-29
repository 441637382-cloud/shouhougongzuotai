"""独立只收进程。默认退出，所有输入输出仅在主机进程间传递，终端只输出计数。"""
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import time

SLOTS = ('support', 'operations')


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
    def __init__(self, clock=time.time):
        self.clock = clock
        self.activation = clock()
        self.progress = {}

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
        for plan in plans:
            try:
                slot = plan['slot']
                if slot not in live:
                    raise ValueError
                # 在每个群实际查询前重新核对动态绑定，不能沿用首轮名单。
                if plan not in backend('plan', live=live):
                    continue
                key = plan['version']
                cut = max(self.activation, plan['bound'], self.progress.get(key, 0))
                started = self.clock()
                packet = source(dict(slot=slot, op='read', since=cut, activation=self.activation,
                                     local=plan['local']))
                if packet['slot'] != slot or packet['verified'] is not True:
                    raise ValueError
                rows = packet.pop('rows')
                live[slot] = packet
                accepted += backend('accept', live=live, rows=rows, permit=plan, since=cut)
                # 在当前绑定内保留短重叠，已存事件由数据库唯一约束去重。
                self.progress[key] = max(cut, started - 15)
            except Exception:
                errors += 1
        return len(plans), accepted, errors


if __name__ == '__main__':
    if sys.argv[1:] != ['--receive-new-bound-only']:
        raise SystemExit(2)
    fd = os.open(__file__, os.O_RDONLY)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    worker = Receiver()
    while True:
        try:
            print('groups=%d received=%d errors=%d' % worker.cycle(), flush=True)
        except Exception:
            print('snapshot unavailable', flush=True)
        time.sleep(10)
