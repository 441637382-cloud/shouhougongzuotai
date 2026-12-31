"""独立账号内的受控只读入口。仅在专用容器内通过标准输入运行。"""
import hashlib
import math
import json
import os
import runpy
import select
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

# 单次独立设备进程。只通过非零退出码报告故障阶段，不输出异常及输入。
_stage = 30


def stage(code):
    global _stage
    _stage = code


KINDS = {'NORMAL_GROUP', 'OLD_EXTERNAL_GROUP', 'NEW_EXTERNAL_GROUP'}


def inventory(dev):
    data = dev._query('chat', '+my-groups', '--page-all')
    rows = data['groups']
    if not (data.get('complete') is True and data.get('paginationKnown') is True and
            data.get('count') == len(rows) and data.get('pagesFetched', 0) >= 1 and
            data.get('failedCount') == 0 and not data.get('failures') and
            all(data.get(k) is False for k in ['hasMore', 'partial', 'truncated',
                                               'truncatedByPageLimit', 'truncatedByResultLimit'])):
        raise ValueError
    eligible = []
    seen = set()
    for item in rows:
        if item.get('type') not in KINDS:
            continue
        key = item.get('openConversationId') or item.get('conversationId')
        title = item['name'].strip()
        if not title or title.lstrip('[【').startswith(('工作通知', '机器人通知')):
            continue
        if not key or key in seen or not key.isprintable() or key.startswith('-'):
            raise ValueError
        seen.add(key)
        eligible.append(dict(cid=key, name=title, kind='external'))
    return eligible


def read_page(dev, cid, since):
    # 单一外部群。接口只支持秒，边界秒在工作台按事件毫秒严格排除。
    stamp = datetime.fromtimestamp(math.floor(since), timezone(timedelta(hours=8))).strftime('%Y-%m-%d %H:%M:%S')
    args = ['/usr/local/bin/dws', 'chat', 'message', 'list', '--group', cid, '--time', stamp,
            '--direction', 'newer', '--limit', '100', '--format', 'json']
    proc = dev.runner(args, env=dev.env(), cwd=dev.home, stdin=subprocess.DEVNULL,
                      capture_output=True, text=True, timeout=30, check=True)
    obj = json.loads(proc.stdout)
    if obj.get('error') or obj.get('success') is False or obj.get('partial') or obj.get('truncated'):
        raise ValueError
    data = obj.get('data', obj.get('result', obj))
    rows = data.get('messages', data.get('items', data.get('list')))
    if not isinstance(rows, list) or len(rows) > 100 or any(not isinstance(r, dict) for r in rows):
        raise ValueError
    flags = [str(x[k]).lower() for x in (obj, data) for k in ('hasMore', 'has_more') if k in x]
    if any(v not in ('true', '1', 'false', '0') for v in flags) or data.get('partial') or data.get('truncated'):
        raise ValueError('incomplete result')
    return rows, any(v in ('true', '1') for v in flags) or (not flags and len(rows) == 100)


def read_new(dev, cid, since):
    result = []
    cursor = since
    for _ in range(10):
        rows, more = read_page(dev, cid, cursor)
        result.extend(rows)
        if not more:
            return result
        # 只沿用本次已准入的时间窗口，保留边界秒，在数据库按消息编号去重。
        times = [int(r.get('createTime') or r.get('create_time') or 0) for r in rows]
        last = max(times, default=0)
        nxt = last // 1000 if last > 10**11 else last
        if nxt <= math.floor(cursor):
            break
        cursor = nxt
    raise ValueError('incomplete page')


_SENDERS = ('sender_open_dingtalk_id', 'senderOpenDingTalkId', 'sender_id', 'senderId',
            'senderDingtalkId', 'senderDingTalkId', 'senderUserId', 'senderStaffId')


def _other(row, me, depth=0):
    """检查事件每一层，外层不能用另一个发言人覆盖内层本人，反之亦然。"""
    if not isinstance(row, dict) or depth > 3:
        return False
    if any(row.get(key) == me for key in _SENDERS):
        return False
    sender = row.get('sender')
    if sender == me or (isinstance(sender, dict) and any(sender.get(key) == me for key in
            (*_SENDERS, 'openDingTalkId', 'openDingtalkId', 'dingtalkId', 'id'))):
        return False
    for key in ('data', 'event', 'payload', 'message', 'msg', 'detail'):
        inner = row.get(key)
        if isinstance(inner, str) and inner.lstrip().startswith('{'):
            try:
                inner = json.loads(inner)
            except ValueError:
                return False
        if isinstance(inner, dict) and not _other(inner, me, depth + 1):
            return False
    return True


def _self_fingerprint(dev):
    identity = dev.config.expected.open_id
    if not identity:
        raise ValueError
    return hashlib.sha256(identity.encode()).hexdigest()


def execute(dev, req):
    slot = dev.config.slot.value
    if slot not in ('operations', 'support') or req.get('slot') != slot or not dev.config.allow_device:
        raise ValueError
    stage(32)
    if dev._identity() != 'verified':
        raise ValueError
    stage(33)
    groups = inventory(dev)
    out = dict(groups=groups, slot=slot, verified=True, at=datetime.now(timezone.utc).timestamp())
    if req['op'] == 'read':
        if not any(g['cid'] == req['local'] for g in groups) or req['since'] < req['activation']:
            raise ValueError
        stage(34)
        rows = read_new(dev, req['local'], req['since'])
        # 禁止上传专号本人的发言。只交接当前群的消息字段，不转交成员目录。
        me = dev.config.expected.open_id
        if not me:
            raise ValueError
        out['rows'] = [r for r in rows if _other(r, me)]
    elif req['op'] != 'groups':
        raise ValueError
    stage(35)
    if dev._identity() != 'verified':
        raise ValueError
    out.update(self_fingerprint=_self_fingerprint(dev), self_verified_at=time.time())
    return out


def listen_args():
    return ['/usr/local/bin/dws', 'event', '+listen-im', '--kind', 'all-group', '-f', 'ndjson',
            '--events', 'message']


def scoped_event(raw, local, me):
    """全群流必须有明确群号。未知事件、标识不一致、私聊和本人均不转交。"""
    if not me or not _other(raw, me):
        return False
    if raw.get('type') != 'user_im_message_receive_group_all':
        return False
    ids = [raw[k] for k in ('conversation_id', 'openConversationId', 'open_conversation_id',
                            'conversationId', 'cid', 'chatId', 'chat_id') if k in raw]
    if not ids or any(cid != local for cid in ids):
        return False
    mid = raw.get('message_id')
    if not (isinstance(mid, str) and mid.strip() and raw.get('create_time')
            and (any(raw.get(k) for k in _SENDERS) or isinstance(raw.get('sender'), dict))):
        return False
    if any(raw[k] != mid for k in ('openMessageId', 'open_message_id', 'messageId', 'msgId', 'msg_id', 'openMsgId') if k in raw):
        return False
    if any(raw.get(k) for k in ('data', 'payload', 'event', 'detail', 'history', 'isPrivate', 'isSingle')):
        return False
    for k, value in raw.items():
        field = k.lower().replace('_', '')
        if field in ('conversationtype', 'chattype', 'sessiontype', 'grouptype') and str(value).lower() not in (
                '2', 'group', 'group_chat', 'groupchat', 'normal_group', 'external', 'old_external_group', 'new_external_group'):
            return False
        if field in ('isprivate', 'issingle', 'isnotice', 'issystem', 'isrobot', 'ishistory') and value:
            return False
    if raw.get('source') in ('history', 'private', 'notice', 'robot'):
        return False
    return True


def _stamp(value):
    if isinstance(value, bool):
        raise ValueError
    try:
        n = float(value)
        return n / 1000 if n > 10**11 else n
    except (TypeError, ValueError):
        t = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return (t if t.tzinfo else t.replace(tzinfo=timezone(timedelta(hours=8)))).timestamp()


def approved(raw, cuts, me):
    """账号容器内过滤；未绑定正文、名称、标识不出进程。"""
    if not cuts or not _other(raw, me) or raw.get('type') != 'user_im_message_receive_group_all':
        return None
    row = dict(raw)
    inner = row.pop('payload', None)
    if isinstance(inner, str):
        inner = json.loads(inner)
    if inner is not None:
        if not isinstance(inner, dict) or any(row[k] != inner[k] for k in row.keys() & inner.keys()):
            return None
        row.update(inner)
    cid = row.get('conversation_id') or row.get('openConversationId') or row.get('conversationId')
    if cid not in cuts or not scoped_event(row, cid, me):
        return None
    if not cuts[cid] < _stamp(row.get('create_time')) <= time.time():
        return None
    if any(row.get(k) in (True, 1, 'true', '1') for k in ('recalled','isRecalled','is_recalled')):
        return None
    for k in ('msg_type','message_type','msgType','messageType','contentType','content_type','msgtype'):
        if str(row.get(k, '')).lower() in ('system','notice','notification','robot_notice','work_notice'):
            return None
    return cid, row


def authorize(state):
    stage({'open':38, 'ping':39, 'pending':40}[state])
    print(state, flush=True)
    if not select.select([0], [], [], 25)[0]:
        raise ValueError
    if state == 'pending':
        line = sys.stdin.buffer.readline(1024 * 1024)
        if not line.endswith(b'\n'):
            raise ValueError
        cuts = json.loads(line)
        if not isinstance(cuts, dict):
            raise ValueError
        return cuts
    if os.read(0, 1) != b'+':
        raise ValueError


@contextmanager
def device_guard(lock, home):
    # 既有设备锁为非阻塞；轮询补漏与实时事件短时碰撞不应导致整号掉线。
    from contextlib import ExitStack
    stage(31)
    with ExitStack() as stack:
        for attempt in range(41):
            try:
                stack.enter_context(lock(home))
                break
            except BlockingIOError:
                if attempt == 40:
                    raise
                time.sleep(.25)
        yield


def stream(dev, req, lock):
    slot = req['slot']
    if slot not in ('support', 'operations') or slot != dev.config.slot.value or not dev.config.allow_device:
        raise ValueError
    def check():
        # 同槽位共享只读身份检查的目录锁，不持锁等待事件或后端。
        with device_guard(lock, dev.home):
            stage(36)
            if dev._identity() != 'verified' or not dev.config.expected.open_id:
                raise ValueError

    def notify_identity():
        if req.get('identify') is True:
            print('identity ' + _self_fingerprint(dev), flush=True)

    check()
    notify_identity()
    authorize('open')
    stage(41)
    proc = subprocess.Popen(listen_args(), cwd=dev.home, env=dev.env(), stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
    try:
        buf = err = b''
        next_check = time.monotonic() + 2
        startup = time.monotonic() + 30
        renew = time.monotonic() + 30
        while proc.poll() is None:
            stage(42)
            ready = select.select([0, proc.stdout, proc.stderr], [], [], 2)[0]
            if 0 in ready or (startup and time.monotonic() > startup):
                return
            if time.monotonic() >= renew:
                check()
                renew = time.monotonic() + 30
                # 仅通知同号补漏重新排队；不携带身份或授权，不等待回执。
                notify_identity()
                print('renewed', flush=True)
            if time.monotonic() >= next_check:
                authorize('ping')
                next_check = time.monotonic() + 2
            stage(42)
            if proc.stderr in ready:
                part = os.read(proc.stderr.fileno(), 8192)
                if not part:
                    return
                err += part
                if b'[event] ready' in err:
                    startup = None
                    print('ready', flush=True)
                    err = b''
                err = err[-32:]
            if proc.stdout not in ready:
                continue
            cuts = authorize('pending')
            stage(43)
            part = os.read(proc.stdout.fileno(), 65536)
            if not part:
                return
            buf += part
            if len(buf) > 1024 * 1024:
                raise ValueError
            lines = buf.split(b'\n')
            buf = lines.pop()
            if not lines:
                continue
            events = {}
            for line in lines:
                try:
                    result = approved(json.loads(line), cuts, dev.config.expected.open_id)
                    if result:
                        cid, row = result
                        events.setdefault(cid, []).append(row)
                except (ValueError, TypeError, OverflowError, RecursionError):
                    continue
            if events:
                with device_guard(lock, dev.home):
                    stage(37)
                    if dev._identity() != 'verified':
                        raise ValueError
                stage(44)
                print(json.dumps(events, ensure_ascii=False), flush=True)
            del events, lines, line, part
            result = None
    finally:
        if proc.poll() is None:
            proc.stdin.close()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.terminate()
                proc.wait(timeout=10)


if __name__ == '__main__':
    try:
        path = '/opt/ding/device.py'
        with open(path, 'rb') as f:
            if hashlib.sha256(f.read()).hexdigest() != 'bd6c6871eccb599a108802754567cbff1bf99e50f71508a8784d5330939bf3bb':
                raise ValueError
        m = runpy.run_path(path)
        req = json.loads(sys.argv[1])
        dev = m['Device'](m['Config'].load(m['Slot'](req['slot'])))
        dev._check_home()
        if req['op'] == 'stream':
            stream(dev, req, m['_directory_lock'])
        else:
            with device_guard(m['_directory_lock'], dev.home):
                print(json.dumps(execute(dev, req)))
    except Exception as exc:
        raise SystemExit(_stage + (40 if isinstance(exc, subprocess.TimeoutExpired) else 0))
