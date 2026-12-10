"""判断回调去向并投递后台；不得影响泡泡回执。"""
import logging
from concurrent.futures import ThreadPoolExecutor
from app import db, popo_feedback
from app.config import settings

log = logging.getLogger(__name__)
# 同一消息的接收、编辑、撤回按投递顺序处理，避免后到事件抢在入库前。
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='popo-channel')
GROUP = {'IM_CHAT_TO_ROBOT_AT_MSG', 'IM_CHAT_ALL_MSG', 'IM_CHAT_USER_RECALL_AT_MSG'}
P2P = {'IM_P2P_TO_ROBOT_MSG', 'IM_P2P_USER_RECALL_MSG'}


def route(event, exclude_feedback=True):
    if not settings.popo_channel_enabled:
        return False
    data = event.get('eventData') or {}
    if not isinstance(data, dict):
        return False
    kind = event.get('eventType')
    private = kind in P2P or (kind == 'IM_MSG_EDIT' and str(data.get('sessionType')) == '1')
    group = kind in GROUP or (kind == 'IM_MSG_EDIT' and str(data.get('sessionType')) == '3')
    if private:
        email = str(data.get('sessionId') or data.get('from') or '').strip().lower()
        skip = {x.strip().lower() for x in settings.popo_p2p_skip.split(',') if x.strip()}
        if not settings.popo_p2p_enabled or not email or email in skip:
            return False
    elif group:
        gid = popo_feedback._group_of(data)
        if not gid or (exclude_feedback and gid in popo_feedback.groups()):
            return False
        allowed = {x.strip() for x in settings.popo_receive_groups.split(',') if x.strip()}
        if 'none' in {x.lower() for x in allowed} or (allowed and gid not in allowed):
            return False
    else:
        return False
    # 线程持有的副本不含令牌；原事件仍原样转给中转。
    from app.channels.popo.events import _safe
    try:
        _executor.submit(handle, _safe(event))
    except Exception as exc:
        log.warning('泡泡渠道投递失败 error=%s', type(exc).__name__)
        return False
    return True


def handle(event):
    from app.channels.popo import sync
    kind, data = event.get('eventType'), event.get('eventData') or {}
    try:
        with db.SessionLocal() as session:
            from app.channels.popo import status
            status.note_event(session)
            if kind in ('IM_CHAT_TO_ROBOT_AT_MSG', 'IM_CHAT_ALL_MSG', 'IM_P2P_TO_ROBOT_MSG'):
                sync.receive(session, event)
            else:
                group = popo_feedback._group_of(data) if kind == 'IM_CHAT_USER_RECALL_AT_MSG' or str(data.get('sessionType')) == '3' else ''
                if group and not sync.note_group(session, group):
                    return
                if kind in ('IM_CHAT_USER_RECALL_AT_MSG', 'IM_P2P_USER_RECALL_MSG'):
                    sync.recall_event(session, str(data.get('uuid') or ''))
                elif kind == 'IM_MSG_EDIT':
                    sync.edit_event(session, event)
    except Exception as exc:
        log.warning('泡泡渠道入库失败 error=%s', type(exc).__name__)
