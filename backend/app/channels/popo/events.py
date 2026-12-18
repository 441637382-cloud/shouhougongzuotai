"""泡泡事件转成工作台消息。"""
import hashlib
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from app import db, popo_feedback
from app.channels.popo import client
from app.channels.popo.ids import p2p_id
from app.config import settings
from app.models import Channel, GroupName, MessageType, SenderAlias, Staff, SyncCursor
from app.schemas import MessageIn

BEIJING = ZoneInfo('Asia/Shanghai')


EMTS = re.compile(r'\[emts\]([\s\S]*?)\[/emts\]')


def emoticon(body):
    """泡泡表情「[emts]_popo_emoticon_sys_00129_ 捂脸 [捂脸][/emts]」只留名字「[捂脸]」，和企业微信里的表情写法一样。"""
    names = re.findall(r'\[([^\[\]\n]{1,16})\]', body)
    if names:
        return f'[{names[-1].strip()}]'
    words = [w.strip() for w in body.split('\n') if w.strip() and not w.strip().startswith('_')]
    return f'[{words[-1]}]' if words else '[表情]'


def _clean(value):
    text, _ = popo_feedback.clean(str(value or ''))
    text = EMTS.sub(lambda m: emoticon(m.group(1)), text)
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


def strip_account(text):
    """去掉提问里的「@有数支持」。"""
    return re.sub(r'@' + re.escape(settings.popo_account_name.strip()) + r'[\s\u3000]*', '', text).strip()


def _safe(value):
    if isinstance(value, dict):
        return {k: _safe(v) for k, v in value.items() if k.lower() not in ('meta', 'downloadurl')}
    if isinstance(value, list):
        return [_safe(v) for v in value]
    return value


def normalize(event):
    """去掉令牌和临时地址；公用账号推来的引用消息，notify 是原话和回复连在一起的，换成只剩回复。"""
    event = _safe(event)
    data = event['eventData']
    quoted = data.get('quoteInfo')
    if isinstance(quoted, dict) and quoted.get('replyText') is not None:
        data['notify'] = quoted['replyText']
    return event


def without_at(event):
    """群里没 @ 公用账号的消息也收到了：说明这个群订了全部消息。引用回复会自动 @，不拿来判断。"""
    if event.get('eventType') == 'IM_CHAT_ALL_MSG':
        return True
    data = event.get('eventData') or {}
    at = [str(x).strip().lower() for x in data.get('atList') or []]
    return (str(data.get('sessionType')) == '3' and str(data.get('msgType')) not in ('211', '213')
            and str(data.get('atType') or 0) != '2' and client.account() not in at
            and str(data.get('from') or '').strip().lower() != client.account())


def name_key(email):
    return 'popo_name_' + hashlib.sha256(email.encode()).hexdigest()[:48]


def known_name(session, sender):
    if sender == client.account():
        return settings.popo_account_name
    staff = session.scalar(select(Staff).where(func.lower(Staff.email) == sender))
    alias = session.get(SenderAlias, (Channel.POPO, sender))
    remembered = session.get(SyncCursor, name_key(sender))
    return ((staff.name if staff else None) or (alias.name if alias else None)
            or (remembered.value if remembered else None))


def display(session, sender, fallback=''):
    return (known_name(session, sender) or fallback or sender.split('@')[0])[:128]


def to_message_in(event, session=None):
    data = event.get('eventData') or {}
    if not isinstance(data, dict):
        return None
    sender = str(data.get('from') or '').strip().lower()
    msg_id = str(data.get('uuid') or '').strip()
    session_id = str(data.get('sessionId') or data.get('to') or '').strip()
    private = str(data.get('sessionType') or '') == '1'
    if private and session_id.lower() == client.account():
        session_id = sender  # 会话编号该是对方邮箱；给成公用账号自己时按发件人算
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
        return name, display(s, session_id.lower()) if private else (group.name if group else f'泡泡群 {group_id}')
    if session is None:
        with db.SessionLocal() as s:
            name, group_name = names(s)
    else:
        name, group_name = names(session)
    typ, content = content_of(data)
    content = strip_account(content)
    if typ == MessageType.TEXT and content == '[图片]':
        typ = MessageType.IMAGE  # 只发了一张截图
    return MessageIn(channel=Channel.POPO, external_id=msg_id, group_id=group_id, group_name=group_name,
                     sender_id=sender, sender_name=name, msg_type=typ, content=content, sent_at=sent_at,
                     raw=_safe(event))
