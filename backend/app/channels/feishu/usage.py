"""飞书接口用量：飞书按企业限制每月的接口调用次数（基础免费版 100 万次，北京时间每月 1 号清零），用完后所有接口都会被拒。
这里数工作台自己调了多少次（按天、机器人、接口分开），给告警页看，照这个用法撑不到月底就提前通知。
同一个飞书企业里别的应用也占这个额度，工作台数不到，已知的部分用 feishu_usage_base 补上。

只数成功的调用：飞书说明 4xx/5xx 不计量，取令牌也不计量。先记在内存里，每分钟写一次库（sync_cursors 表）。
"""
import logging
import re
import threading
import time
from collections import Counter
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select

from app import db
from app.config import settings
from app.models import SyncCursor

log = logging.getLogger(__name__)
BEIJING = timezone(timedelta(hours=8))
PREFIX = 'feishu_calls:'
EXHAUSTED = 99991403  # 本月接口调用额度用完
RETRY_SECONDS = 1800  # 额度用完后，隔这么久才再试一次定时查询（发消息不受这个限制）
KEEP_DAYS = 70

_lock = threading.Lock()
_pending = Counter()
_flush_lock = threading.Lock()
_exhausted_at = None


def today():
    return datetime.now(BEIJING)


def kind_of(method, path):
    """接口路径归类：去掉群号、消息号，只留是哪种调用。"""
    path = re.sub(r'^/open-apis/', '', path)
    if path == 'im/v1/messages' and method == 'GET':
        return 'read'  # 读群消息（定时查询）
    if path == 'im/v1/chats':
        return 'chats'  # 机器人在哪些群
    if path.endswith('/members'):
        return 'members'
    if re.fullmatch(r'im/v1/chats/[^/]+', path):
        return 'chat'
    if '/resources/' in path:
        return 'download'
    if path.startswith('im/v1/'):
        return 'send'  # 发送、引用、修改、撤回、上传
    return 'other'


def record(app_id, method, path):
    global _exhausted_at
    with _lock:
        _pending[f'{PREFIX}{today():%Y-%m-%d}:{app_id[-20:]}:{kind_of(method, path)}'] += 1
        _exhausted_at = None


def note_exhausted():
    global _exhausted_at
    with _lock:
        if _exhausted_at is None:
            log.error('飞书本月的接口调用额度用完了')
        _exhausted_at = time.monotonic()


def exhausted():
    return _exhausted_at is not None


def paused():
    """额度用完了：定时查询先停一停，隔一阵再试。"""
    at = _exhausted_at
    return at is not None and time.monotonic() - at < RETRY_SECONDS


def flush():
    """把内存里数到的加进库里。写不进去就留着下次再写。"""
    with _flush_lock:
        with _lock:
            counts = dict(_pending)
            _pending.clear()
        if not counts:
            return
        try:
            with db.SessionLocal() as session:
                for key, count in counts.items():
                    row = session.get(SyncCursor, key)
                    if row is None:
                        session.add(SyncCursor(key=key, value=str(count)))
                    else:
                        row.value = str(int(row.value) + count)
                old = f'{PREFIX}{today() - timedelta(days=KEEP_DAYS):%Y-%m-%d}'
                session.execute(delete(SyncCursor).where(SyncCursor.key.startswith(PREFIX), SyncCursor.key < old))
                session.commit()
        except Exception:
            with _lock:
                _pending.update(counts)
            raise


def _base(month):
    """feishu_usage_base 里这个月的底数，写法「2026-12:905000」，别的月份不算。"""
    for part in settings.feishu_usage_base.split(','):
        name, _, count = part.strip().partition(':')
        if name == month and count.strip().isdigit():
            return int(count)
    return 0


def summary(session):
    """本月用了多少、按现在的用法月底会到多少。"""
    at = today()
    month = f'{at:%Y-%m}'
    days = Counter()
    for key, value in session.execute(select(SyncCursor.key, SyncCursor.value).where(SyncCursor.key.startswith(PREFIX))):
        days[key[len(PREFIX):len(PREFIX) + 10]] += int(value)
    used = _base(month) + sum(n for day, n in days.items() if day.startswith(month))
    midnight = at.replace(hour=0, minute=0, second=0, microsecond=0)
    passed = (at - midnight).total_seconds() / 86400
    spent = days[f'{at:%Y-%m-%d}']
    yesterday = days[f'{at - timedelta(days=1):%Y-%m-%d}']
    # 刚过零点那会儿今天的数太少，看不出来，用昨天的
    per_day = spent / passed if passed >= 2 / 24 else yesterday
    next_month = (midnight.replace(day=1) + timedelta(days=32)).replace(day=1)
    left_days = (next_month - at).total_seconds() / 86400
    return {'used': used, 'today': spent, 'yesterday': yesterday, 'per_day': round(per_day),
            'left_days': left_days, 'forecast': round(used + per_day * left_days), 'limit': settings.feishu_monthly_quota}
