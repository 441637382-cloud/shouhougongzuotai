"""判断回调要不要进工作台，并投递后台；不得影响泡泡回执。

- 公用账号「有数支持」的订阅（/popo/channel-callback）：MSG_SEND 私聊和群消息，MSG_RECALL 撤回。
- 机器人「技术支持小易」（旧入口）：只认开通了「群内全部会话消息」的群，补上公用账号收不到的、没 @ 的消息。
  小易的私聊和群 @ 另有用处（Autoloop、反馈群），不进渠道。
"""
import logging
from concurrent.futures import ThreadPoolExecutor
from app import db, popo_feedback
from app.channels.popo import client, events
from app.config import settings

log = logging.getLogger(__name__)
# 同一消息的接收、编辑、撤回按投递顺序处理，避免后到事件抢在入库前。
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='popo-channel')
ACCOUNT = {'MSG_SEND', 'MSG_RECALL'}
ROBOT = {'IM_CHAT_ALL_MSG', 'IM_CHAT_USER_RECALL_AT_MSG', 'IM_MSG_EDIT'}


def _route(event, kinds):
    if not settings.popo_channel_enabled or not isinstance(event, dict) or event.get('eventType') not in kinds:
        return False
    data = event.get('eventData')
    if not isinstance(data, dict):
        return False
    if str(data.get('sessionType')) == '1':
        if event['eventType'] not in ACCOUNT or not settings.popo_p2p_enabled:
            return False
        contact = str(data.get('sessionId') or data.get('to') or '').strip().lower()
        if contact == client.account():
            contact = str(data.get('from') or '').strip().lower()
        if not p2p_allowed(contact):
            return False
    else:
        gid = popo_feedback._group_of(data)
        if not gid or gid in popo_feedback.groups():
            return False
        allowed = {x.strip() for x in settings.popo_receive_groups.split(',') if x.strip()}
        if 'none' in {x.lower() for x in allowed} or (allowed and gid not in allowed):
            return False
    # 线程持有的副本不含令牌；原事件仍原样转给中转。
    try:
        _executor.submit(handle, events.normalize(event))
    except Exception as exc:
        log.warning('泡泡渠道投递失败 error=%s', type(exc).__name__)
        return False
    return True


def p2p_allowed(email):
    allowed = {x.strip().lower() for x in settings.popo_p2p_allow.split(',') if x.strip()}
    return not allowed or email in allowed


def from_account(event):
    return _route(event, ACCOUNT)


def from_robot(event):
    return _route(event, ROBOT)


def handle(event):
    from app.channels.popo import status, sync
    kind, data = event.get('eventType'), event.get('eventData') or {}
    try:
        with db.SessionLocal() as session:
            status.note_event(session)
            if kind in ('MSG_SEND', 'IM_CHAT_ALL_MSG'):
                sync.receive(session, event)
                return
            if str(data.get('sessionType')) != '1' and not sync.note_group(session, popo_feedback._group_of(data)):
                return
            if kind == 'IM_MSG_EDIT':
                sync.edit_event(session, event)
            else:
                sync.recall_event(session, str(data.get('uuid') or ''))
    except Exception as exc:
        log.warning('泡泡渠道入库失败 error=%s', type(exc).__name__)
