"""泡泡渠道状态：令牌探测结果缓存一分钟。"""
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
    key = (settings.popo_channel_robot_file, settings.popo_robot_file,
           settings.popo_channel_app_id, settings.popo_robot_app_id)
    with _lock:
        if _cache and _cache[0] == key and time.monotonic() - _cache[1] < 60:
            return _cache[2]
        if not (key[0] or key[1]):
            result = (False, '未配置泡泡机器人凭据')
        else:
            from app.channels.popo import client
            try:
                client._access_token(fresh=True)
                result = (True, None)
            except Exception as exc:
                # 避免输出平台可能回显的敏感内容。
                from app import popo
                known = {'读不到泡泡机器人凭据', '泡泡机器人令牌无效', '泡泡机器人身份不匹配，检查凭据文件'}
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
    return dict(enabled=True, ready=ready, detail=detail, bot_name=settings.popo_bot_name,
                last_event_at=last_event(session), p2p_enabled=settings.popo_p2p_enabled,
                receive_groups='none' if any(x.lower() == 'none' for x in groups) else groups or 'all',
                allow_groups=[x.strip() for x in settings.popo_send_allow_groups.split(',') if x.strip()])
