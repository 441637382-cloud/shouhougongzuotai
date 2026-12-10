"""泡泡事件转成工作台消息。"""
import hashlib
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from app import db, popo_feedback
from app.channels.popo.ids import p2p_id
from app.config import settings
from app.models import Channel, GroupName, MessageType, SenderAlias, Staff, SyncCursor
from app.schemas import MessageIn

BEIJING = ZoneInfo('Asia/Shanghai')


def _clean(value):
    text, _ = popo_feedback.clean(str(value or ''))
    return re.sub(r'\[图片\d+\]', '[图片]', text)


def content_of(data):
    try:
        kind = int(data.get('msgType') or 1)
    except (TypeError, ValueError):
        kind = -1
    text = _clean(data.get('notify'))
    if kind in (1, 182, 211, 213):
        return MessageType.TEXT, text
    if kind == 171:
        return MessageType.FILE, '[文件] ' + str((data.get('fileInfo') or {}).get('name') or text)
    if kind == 142:
        return MessageType.VIDEO, '[视频] ' + str((data.get('videoInfo') or {}).get('fileName') or '')
    if kind == 161:
        lines = []
        for item in data.get('mergeList') or []:
            if isinstance(item, dict):
                name = item.get('fromUserName') or item.get('senderName') or item.get('from') or ''
                body = _clean(item.get('notify') or item.get('content'))
                if body:
                    lines.append(f'{name}: {body}' if name else body)
            elif item:
                lines.append(_clean(item))
        return MessageType.TEXT, ('[聊天记录] ' + str(data.get('mergeTitle') or '') + ('\n' + '\n'.join(lines) if lines else ('\n' + text if text else ''))).strip()
    return MessageType.OTHER, '[其他消息]'


def strip_bot(text):
    """去掉「@机器人」（配置的机器人名字，在哪都去）；没配名字时只去开头那个 @。"""
    name = settings.popo_bot_name.strip()
    if name:
        return re.sub(r'@' + re.escape(name) + r'[\s\u3000]*', '', text).strip()
    return re.sub(r'^@[^\s\u3000]+[\s\u3000]*', '', text, count=1)


def _safe(value):
    if isinstance(value, dict):
        return {k: _safe(v) for k, v in value.items() if k.lower() not in ('meta', 'downloadurl')}
    if isinstance(value, list):
        return [_safe(v) for v in value]
    return value


def name_key(email):
    return 'popo_name_' + hashlib.sha256(email.encode()).hexdigest()[:48]


def known_name(session, sender):
    staff = session.scalar(select(Staff).where(func.lower(Staff.email) == sender))
    alias = session.get(SenderAlias, (Channel.POPO, sender))
    remembered = session.get(SyncCursor, name_key(sender))
    return ((staff.name if staff else None) or (alias.name if alias else None)
            or (remembered.value if remembered else None))


def display(session, sender, fallback=''):
    return (known_name(session, sender) or fallback or sender.split('@')[0])[:128]


def to_bot(event):
    """直接对机器人说的：私聊，或群里 @ 了它（开通收全部消息的群，@ 它的也可能先以全部消息事件到）。"""
    if event.get('eventType') != 'IM_CHAT_ALL_MSG':
        return True
    name = settings.popo_bot_name.strip()
    return bool(name) and '@' + name in _clean((event.get('eventData') or {}).get('notify'))


def to_message_in(event, session=None):
    data = event.get('eventData') or {}
    if not isinstance(data, dict):
        return None
    sender = str(data.get('from') or '').strip().lower()
    msg_id = str(data.get('uuid') or '').strip()
    session_id = str(data.get('sessionId') or data.get('to') or '').strip()
    private = str(data.get('sessionType') or '') == '1'
    group_id = p2p_id(session_id) if private else session_id
    if not sender or not msg_id or not session_id or (not private and not session_id.isdigit()):
        return None
    try:
        sent_at = datetime.strptime(data['addtime'], '%Y-%m-%d %H:%M:%S').replace(tzinfo=BEIJING).astimezone(timezone.utc)
    except (KeyError, ValueError, TypeError):
        return None
    def names(s):
        name = display(s, sender)
        group = s.get(GroupName, (Channel.POPO, group_id)) if not private else None
        return name, name if private else (group.name if group else f'泡泡群 {group_id}')
    if session is None:
        with db.SessionLocal() as s:
            name, group_name = names(s)
    else:
        name, group_name = names(session)
    typ, content = content_of(data)
    content = strip_bot(content)
    if typ == MessageType.TEXT and content == '[图片]':
        typ = MessageType.IMAGE  # 只发了一张截图
    return MessageIn(channel=Channel.POPO, external_id=msg_id, group_id=group_id, group_name=group_name,
                     sender_id=sender, sender_name=name, msg_type=typ, content=content, sent_at=sent_at,
                     raw=_safe(event))
