"""把 dws 的事件和历史消息归一化。"""
import copy
import json
import logging
import re
from pathlib import Path
from app.channels.dingtalk.dws import pick, timestamp
from app.models import Channel, MessageType
from app.schemas import MessageIn

log = logging.getLogger(__name__)


def _body(value):
    """content 可能是 JSON 字符串；只有解析出对象或列表才算，客户只发一串数字（单号、手机号）、true 之类的照原文用。"""
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return value
        return parsed if isinstance(parsed, (dict, list)) else value
    return value


# dws 的事件和历史消息都没有消息类型：图片、语音、视频写成「[图片消息](mediaId=…)」，
# 文件写成「[文件] 文件名 fileId: …」（fileId 是钉盘 dentryUuid），后面跟一句下载提示（12-04 实测）
_HINT = re.compile(r'\s*注意：如需下载使用\s*dws\s+(?:chat message download-media|drive download)\s*命令下载\s*')
_TAG = re.compile(r'\[([^\[\]\n]{0,20})\]\(mediaId=([^\s)]+)\)')
_FILE = re.compile(r'^\s*\[文件\]\s*(.*?)\s+fileId:\s*(\S+)', re.S)
_IMAGE_EXT = {'.png', '.jpg', '.jpeg', '.gif', '.bmp', '.webp', '.heic'}
_VIDEO_EXT = {'.mp4', '.mov', '.m4v', '.avi', '.mkv', '.wmv', '.flv', '.3gp'}
_SHOWN = {'image': '[图片]', 'video': '[视频]', 'audio': '[语音]', 'file': '[文件]'}


def _tag_kind(label):
    for word, kind in (('图片', 'image'), ('视频', 'video'), ('语音', 'audio')):
        if word in label:
            return kind
    return 'file'


def parse_text(text):
    """认出写成文字的图片、文件、语音、视频。返回 (类型, 显示的文字, 下载信息)，普通文字返回 None。

    类型是 image / video / file / audio / text；下载信息是 {'mediaId'} 或 {'fileId', 'fileName'}，没有可下载的为 {}。
    文字里夹着图片（图文混排，钉钉里截图带一句话大多是这样）按文字处理，图片位置显示「[图片]」，
    下载第一张图片挂在这条文字消息上（一条消息只能挂一个附件，其余的在钉钉里看）。
    """
    if not isinstance(text, str) or ('mediaId=' not in text and 'fileId:' not in text):
        return None
    if m := _FILE.match(text):
        name, file_id = _HINT.sub('', m.group(1)).strip(), m.group(2)
        ext = Path(name).suffix.lower()
        kind = 'image' if ext in _IMAGE_EXT else 'video' if ext in _VIDEO_EXT else 'file'
        shown = '[文件]' + (' ' + name if name else '') if kind == 'file' else _SHOWN[kind]
        return kind, shown, {'fileId': file_id, 'fileName': name}
    tags = list(_TAG.finditer(text))
    if not tags:
        return None
    rest = _HINT.sub(' ', _TAG.sub(' ', text)).strip()
    if len(tags) == 1:
        kind, media_id = _tag_kind(tags[0].group(1)), tags[0].group(2)
        if kind == 'audio':  # 语音前面是钉钉转好的文字
            return ('text', '[语音] ' + rest, {}) if rest else ('audio', '[语音]', {})
        if not rest:
            return kind, _SHOWN[kind], {'mediaId': media_id}
    shown = _HINT.sub(' ', _TAG.sub(lambda t: _SHOWN[_tag_kind(t.group(1))], text))
    first = next((t.group(2) for t in tags if _tag_kind(t.group(1)) in ('image', 'video')), None)
    return 'text', re.sub(r'[ \t]{2,}', ' ', shown).strip(), {'mediaId': first} if first else {}


def message_type(kind):
    return {'image': MessageType.IMAGE, 'video': MessageType.VIDEO, 'file': MessageType.FILE,
            'audio': MessageType.OTHER}.get(kind, MessageType.TEXT)


def media_of(raw):
    """消息原文里能下载的图片、文件：{'mediaId'} / {'fileId', 'fileName'}，没有返回 {}。"""
    body = _body(pick(raw or {}, 'content', 'body', 'text', 'msgContent'))
    if isinstance(body, dict):
        key = pick(body, 'mediaId', 'media_id', 'downloadCode', 'download_code')
        return {'mediaId': key, 'fileName': pick(body, 'fileName', 'file_name', 'name')} if key else {}
    parsed = parse_text(body)
    return parsed[2] if parsed else {}


MID = ('message_id', 'openMessageId', 'open_message_id', 'messageId', 'msgId', 'msg_id', 'openMsgId')
CID = ('conversation_id', 'openConversationId', 'open_conversation_id', 'conversationId', 'cid', 'chatId', 'chat_id')
SENT = ('create_time', 'createTime', 'sent_at', 'createAt', 'createdAt', 'sendTime', 'send_time', 'timestamp')
_WRAPPERS = ('data', 'event', 'payload', 'message', 'msg', 'detail')
_shapes_logged = set()


def _unwrap(obj, depth=0):
    """不带 --flatten 时消息可能套在 data / event / payload / message 里：本层没有消息编号就往里找，外层的键补进来。"""
    if not isinstance(obj, dict) or depth > 3 or pick(obj, *MID):
        return obj
    for key in _WRAPPERS:
        inner = _body(obj.get(key))
        if isinstance(inner, dict) and inner:
            found = _unwrap(inner, depth + 1)
            if pick(found, *MID):
                return {**{k: v for k, v in obj.items() if k != key}, **found}
    return obj


def message_id(obj):
    """消息编号，其他字段不全也取得到；取不到返回 None。"""
    mid = pick(_unwrap(obj), *MID) if isinstance(obj, dict) else None
    return str(mid) if mid else None


def shape(obj, depth=0):
    """只要键名和层级、不要值，用来在日志里记下没认出来的格式。"""
    if isinstance(obj, dict) and depth < 3:
        return '{' + ','.join(f'{k}{shape(v, depth + 1)}' for k, v in list(obj.items())[:40]) + '}'
    if isinstance(obj, list) and obj and depth < 3:
        return '[' + shape(obj[0], depth + 1) + ']'
    return ''


def normalize(obj, source):
    if not isinstance(obj, dict):
        return None
    obj = _unwrap(obj)
    mid = pick(obj, *MID)
    cid = pick(obj, *CID)
    sent = timestamp(pick(obj, *SENT))
    if not mid or not cid or not sent:
        form = shape(obj)
        if form not in _shapes_logged and len(_shapes_logged) < 50:
            _shapes_logged.add(form)
            log.warning('钉钉%s字段不全，跳过；字段结构：%s', '事件' if source == 'event' else '消息', form)
        return None
    sender = pick(obj, 'sender_open_dingtalk_id', 'senderOpenDingTalkId', 'sender_id', 'senderId', 'senderDingtalkId',
                  'senderDingTalkId', 'senderUserId', 'senderStaffId') or ''
    name = pick(obj, 'senderNick', 'senderName', 'sender_name', 'sender_nick', 'sender')
    if isinstance(name, dict):
        sender = sender or pick(name, 'openDingTalkId', 'dingtalkId', 'id') or ''
        name = pick(name, 'nick', 'name')
    body = _body(pick(obj, 'content', 'body', 'text', 'msgContent'))
    typ = pick(obj, 'msg_type', 'message_type', 'msgType', 'messageType', 'contentType', 'content_type', 'msgtype') or 'text'
    return dict(message_id=str(mid), cid=str(cid), sender_id=str(sender), sender_name=name, msg_type=str(typ),
                content=body, create_time=sent, media=body if isinstance(body, dict) else {},
                recalled=pick(obj, 'recalled', 'isRecalled', 'is_recalled') in (True, 1, 'true', '1'),
                title=pick(obj, 'conversation_title', 'conversation_name', 'conversationTitle'), quoted=quoted_of(obj), raw=obj)


def quoted_of(obj):
    """引用回复里被引用的那条：事件里是 quoted_message，历史消息里是 quotedMessage（12-07 demo 库实测，都只一层）。
    返回 {'id', 'sender_id', 'sender', 'text'}；不是引用回复返回 None。"""
    q = _body(pick(obj, 'quoted_message', 'quotedMessage', 'quoteMessage')) if isinstance(obj, dict) else None
    if not isinstance(q, dict) or not q:
        return None
    text = pick(q, 'content', 'text')
    text = text if isinstance(text, str) else _rich(text) if text is not None else ''
    if parsed := parse_text(text):
        text = parsed[1]
    sender = pick(q, 'sender', 'senderNick', 'senderName', 'sender_name')
    if isinstance(sender, dict):
        sender = pick(sender, 'nick', 'name')
    return {'id': str(pick(q, 'message_id', 'openMessageId', 'messageId', 'msgId') or ''),
            'sender_id': str(pick(q, 'sender_open_dingtalk_id', 'senderOpenDingTalkId', 'senderId', 'sender_id') or ''),
            'sender': str(sender or ''), 'text': text.strip()}


def _who(value):
    """点表情的人：钉钉给名字字符串，也可能是带名字的对象。"""
    if isinstance(value, dict):
        value = pick(value, 'name', 'nick', 'userName', 'user_name', 'nickName', 'displayName')
    return str(value).strip() if value not in (None, '') else ''


def _emoji(value):
    if isinstance(value, dict):
        value = pick(value, 'emoji', 'emotion', 'name', 'text', 'reactionName', 'reaction_name', 'emotionName')
    return str(value).strip() if value not in (None, '') else ''


def reactions_of(obj):
    """别人在钉钉里对这条消息点的表情回应（「表情回复」）。只有拉消息列表时的原始数据带（12-14 实测），实时事件里没有。

    列表里写在 reactions.details（每种表情和点的人名）、reactions.counts（每种几个人）和 emotionReplyList 里，三处合起来。
    返回 [{'emoji': '👌', 'users': ['张莹'], 'count': 1}]，按钉钉里的顺序；没人点（或点了又取消）返回 []。
    """
    if not isinstance(obj, dict):
        return []
    obj = _unwrap(obj)
    found = {}

    def add(emoji, users=(), count=0):
        emoji = _emoji(emoji)
        if not emoji:
            return
        r = found.setdefault(emoji, {'emoji': emoji, 'users': [], 'count': 0})
        for u in users if isinstance(users, list) else []:
            name = _who(u)
            if name and name not in r['users']:
                r['users'].append(name)
        try:
            r['count'] = max(r['count'], int(count or 0))
        except (TypeError, ValueError):
            pass

    def details(rows):
        for x in rows if isinstance(rows, list) else []:
            if isinstance(x, dict):
                add(x, _body(pick(x, 'replyUsers', 'reply_users', 'users', 'userList', 'operators', 'replyUserDetails')) or [])

    reactions = _body(pick(obj, 'reactions', 'reaction'))
    if isinstance(reactions, dict):
        details(_body(pick(reactions, 'details', 'detail')))
        counts = _body(pick(reactions, 'counts', 'count'))
        for x in counts if isinstance(counts, list) else []:
            if isinstance(x, dict):
                add(x, count=pick(x, 'count', 'num', 'total'))
    elif isinstance(reactions, list):
        details(reactions)
    details(_body(pick(obj, 'emotionReplyList', 'emotion_reply_list', 'emotionReplies')))
    out = []
    for r in found.values():
        r['count'] = max(r['count'], len(r['users']))
        if r['count']:
            out.append(r)
    return out


_AT_ID = re.compile(r'@(\d{4,})')


def with_quote(content, quoted, who=None, members=None):
    """钉钉的引用回复在工作台里和企业微信一样显示：正文前面拼上「名字：被引用的话」和分隔线（app.quotes 认这种格式），
    聊天记录里显示成回复下面一块引用、AI 也看得到引用了什么。被引用的话里 @ 的人钉钉只给编号，认得出的换成名字。"""
    from app.quotes import DIVIDER

    if not quoted or not quoted.get('text'):
        return content
    members = members or {}
    text = _AT_ID.sub(lambda m: '@' + ((members.get(m.group(1)) or {}).get('name') or m.group(1)), quoted['text'])
    who = who or (members.get(quoted['sender_id']) or {}).get('name') or quoted['sender'] or '群成员'
    who = re.sub(r'[：:「」\n]', ' ', who).strip()[:40] or '群成员'
    return f'「{who}：{text}」\n{DIVIDER}\n{content}'



def _rich(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return ''.join(_rich(x) for x in value)
    if isinstance(value, dict):
        typ = str(pick(value, 'type', 'msgType') or '').lower()
        if typ in ('image', 'picture', 'img') or pick(value, 'image', 'picture'):
            return '[图片]'
        nested = pick(value, 'richText', 'rich_text', 'segments', 'items', 'content', 'text')
        return _rich(nested) if nested is not value else ''
    return ''


def content_of(n):
    kind = n['msg_type'].lower()
    body = n['content']
    if kind in ('text', 'markdown', 'richtext', 'rich_text'):
        if parsed := parse_text(body):
            return message_type(parsed[0]), parsed[1]
        return MessageType.TEXT, _rich(body)
    if kind in ('picture', 'image'):
        return MessageType.IMAGE, '[图片]'
    if kind == 'file':
        name = pick(body, 'fileName', 'file_name', 'name') or ''
        return MessageType.FILE, '[文件]' + (' ' + str(name) if name else '')
    if kind == 'video':
        return MessageType.VIDEO, '[视频]'
    if kind in ('audio', 'voice'):
        return MessageType.OTHER, '[语音]'
    if kind == 'link':
        return MessageType.TEXT, ' '.join(str(x) for x in (pick(body, 'title'), pick(body, 'url', 'link', 'messageUrl')) if x)
    if kind in ('interactivecard', 'interactive_card', 'card'):
        title = pick(body, 'title') or ''
        return MessageType.OTHER, '[卡片]' + (' ' + str(title) if title else '')
    return MessageType.OTHER, '[其他消息]'


def _safe(obj):
    if isinstance(obj, dict):
        return {k: _safe(v) for k, v in obj.items() if 'token' not in k.lower()}
    if isinstance(obj, list):
        return [_safe(x) for x in obj]
    if isinstance(obj, str) and obj.lstrip().startswith(('{', '[')):
        try:
            return json.dumps(_safe(json.loads(obj)), ensure_ascii=False)
        except ValueError:
            pass
    return copy.deepcopy(obj)


def to_message_in(n, chat_name, external, members, quoted_who=None):
    typ, content = content_of(n)
    if typ == MessageType.TEXT and n.get('quoted'):
        content = with_quote(content, n['quoted'], quoted_who, members)
    member = members.get(n['sender_id']) or {}
    return MessageIn(channel=Channel.DINGTALK, external_id=n['message_id'], group_id=n['cid'], group_name=chat_name or n['title'],
                     is_external_group=bool(external), sender_id=n['sender_id'], sender_name=member.get('name') or n['sender_name'],
                     msg_type=typ, content=content, sent_at=n['create_time'], raw=_safe(n['raw']))
