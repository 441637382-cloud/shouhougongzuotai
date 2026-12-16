"""泡泡渠道状态：令牌探测结果缓存一分钟。
探测用发消息同一份令牌缓存，令牌快过期才向泡泡重取：原来每分钟强制重取，后端和看门狗两个进程
一天要取近三千次，12-16 18:22 起泡泡回 45009（多半是取令牌次数超限），告警时好时坏。"""
import threading
import time
from datetime import datetime, timezone
from sqlalchemy import func, select
from app.config import settings
from app.models import Channel, Message, PopoGroup, SyncCursor

_lock = threading.Lock()
_cache = None
EVENT_KEY = 'popo_channel_last_event'


def readiness():
    global _cache
    key = settings.popo_app_file
    with _lock:
        if _cache and _cache[0] == key and time.monotonic() - _cache[1] < 60:
            return _cache[2]
        if not key:
            result = (False, '未配置泡泡接口凭据')
        else:
            from app.channels.popo import client
            try:
                client._access_token()
                result = (True, None)
            except Exception as exc:
                # 避免输出平台可能回显的敏感内容。
                from app import popo
                known = {'连不上泡泡开放平台', '读不到泡泡接口凭据', '泡泡接口凭据不完整', '泡泡接口令牌无效'}
                if isinstance(exc, popo.PopoError) and str(exc) in known:
                    detail = str(exc)
                elif isinstance(exc, popo.PopoError) and exc.code is not None:
                    detail = f'取令牌失败（错误码 {exc.code}）'
                else:
                    detail = f'取令牌失败（{type(exc).__name__}）'
                result = (False, detail)
        _cache = (key, time.monotonic(), result)
        return result


def note_event(session):
    row = session.get(SyncCursor, EVENT_KEY)
    if not row:
        row = SyncCursor(key=EVENT_KEY)
        session.add(row)
    row.value = datetime.now(timezone.utc).isoformat()
    session.commit()


def last_event(session):
    row = session.get(SyncCursor, EVENT_KEY)
    try:
        event = datetime.fromisoformat(row.value) if row and row.value else None
    except ValueError:
        event = None
    group = session.scalar(select(func.max(PopoGroup.last_event_at)))
    message = session.scalar(select(func.max(Message.received_at)).where(
        Message.channel == Channel.POPO, Message.sender_id != 'popo-bot'))
    values = [x.replace(tzinfo=timezone.utc) if x.tzinfo is None else x for x in (event, group, message) if x]
    return max(values) if values else None


def state(session):
    if not settings.popo_channel_enabled:
        return None
    ready, detail = readiness()
    receive = settings.popo_receive_groups.strip()
    groups = [x.strip() for x in receive.split(',') if x.strip()]
    return dict(enabled=True, ready=ready, detail=detail, account_name=settings.popo_account_name,
                last_event_at=last_event(session), p2p_enabled=settings.popo_p2p_enabled,
                receive_groups='none' if any(x.lower() == 'none' for x in groups) else groups or 'all',
                allow_groups=[x.strip() for x in settings.popo_send_allow_groups.split(',') if x.strip()])
