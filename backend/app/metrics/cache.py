"""运营指标、客户列表的结果缓存。

一次要算两三秒（几千条轮次逐条在 Python 里过），数又是按天看的，不必每次打开都重算：
- 同样的查询 10 分钟内直接用上一份；
- 超过 10 分钟、不到 12 小时的，先给上一份，后台重算一份留给下次；
- 同一份同时只算一次，几个人一起打开也只算一遍；
- 每天第一次打开不用等：后台每隔几分钟看一眼，默认的那几份没有就先算好（warm）。
"""
import logging
import threading
import time
from datetime import datetime

from app import db
from app.tickets import worktime

log = logging.getLogger(__name__)

FRESH = 600
STALE = 12 * 3600
LIMIT = 128

_lock = threading.Lock()
_entries = {}  # key -> (算好的时刻, 结果)
_running = {}  # key -> 正在算时等它的 Event


def clear():
    with _lock:
        _entries.clear()


def _store(key, value):
    with _lock:
        _entries.pop(key, None)
        while len(_entries) >= LIMIT:
            del _entries[next(iter(_entries))]
        _entries[key] = time.monotonic(), value


def _compute(key, compute, event):
    try:
        with db.SessionLocal() as session:
            value = compute(session)
        _store(key, value)
        return value
    finally:
        with _lock:
            _running.pop(key, None)
        event.set()


def _refresh(key, compute, event):
    try:
        _compute(key, compute, event)
    except Exception:
        log.exception("后台重算运营指标缓存失败")


def get(key, compute):
    """compute(session) 算一份结果；能用缓存就用缓存。"""
    while True:
        now = time.monotonic()
        with _lock:
            hit = _entries.get(key)
            age = now - hit[0] if hit else None
            if hit and age < FRESH:
                return hit[1]
            event = _running.get(key)
            owner = event is None
            if owner:
                event = _running[key] = threading.Event()
            if hit and age < STALE:
                if owner:
                    threading.Thread(target=_refresh, args=(key, compute, event), daemon=True).start()
                return hit[1]
        if owner:
            return _compute(key, compute, event)
        # 别人正在算同一份，等它算完拿结果；它失败了就自己再算一次。
        event.wait(120)
        with _lock:
            hit = _entries.get(key)
        if hit:
            return hit[1]


def has(key):
    with _lock:
        hit = _entries.get(key)
        return bool(hit) and time.monotonic() - hit[0] < STALE


def warm(defaults, now=None):
    """工作日白天，网页默认打开的那几份没有缓存就先算好。defaults: [(key, compute)]。"""
    from app.config import settings
    at = (now or datetime.now(worktime.BEIJING)).astimezone(worktime.BEIJING)
    if not (8 <= at.hour < 20 and worktime.is_workday(at.date(), settings.ticket_holidays, settings.ticket_workdays)):
        return 0
    done = 0
    for key, compute in defaults:
        if not has(key):
            get(key, compute)
            done += 1
    return done


def customers_key(period, q, records, tasks, excluded):
    return "customers", period, q.strip(), records, tasks, excluded
