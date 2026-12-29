"""独立账号内的受控只读入口。仅在专用容器内通过标准输入运行。"""
import hashlib
import math
import json
import runpy
import subprocess
import sys
from datetime import datetime, timedelta, timezone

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


def execute(dev, req):
    slot = dev.config.slot.value
    if slot not in ('operations', 'support') or req.get('slot') != slot or not dev.config.allow_device:
        raise ValueError
    if dev._identity() != 'verified':
        raise ValueError
    groups = inventory(dev)
    out = dict(groups=groups, slot=slot, verified=True, at=datetime.now(timezone.utc).timestamp())
    if req['op'] == 'read':
        if not any(g['cid'] == req['local'] for g in groups) or req['since'] < req['activation']:
            raise ValueError
        rows = read_new(dev, req['local'], req['since'])
        # 禁止上传专号本人的发言。只交接当前群的消息字段，不转交成员目录。
        me = dev.config.expected.open_id
        if not me:
            raise ValueError
        out['rows'] = [r for r in rows if _other(r, me)]
    elif req['op'] != 'groups':
        raise ValueError
    if dev._identity() != 'verified':
        raise ValueError
    return out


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
        with m['_directory_lock'](dev.home):
            print(json.dumps(execute(dev, req)))
    except Exception:
        raise SystemExit(1)
