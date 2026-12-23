"""引用回复：回复时引用群里的某一条消息。

各渠道能做真引用就做真引用（企业微信由发送电脑在客户端里右键「引用」，钉钉用引用回复命令，飞书用回复接口），
做不到时退回在回复开头写明引用的是谁的哪句话（和微信里复制引用消息的格式一样）。
"""
import re
import time
from datetime import timedelta, timezone

from app.models import Message, MessageType

DIVIDER = "- - - - - - - - - - - - - - -"
SUMMARY_CHARS = 30

_PLACEHOLDER = {MessageType.IMAGE: "[图片]", MessageType.VIDEO: "[视频]"}


class QuoteError(Exception):
    pass


# 群里收到的引用回复（会话存档里只有文字，引用拼在前面）：
#   微信用户「名字：原话」、企业微信电脑端「回复: 原话」、企业微信手机端「这是一条引用/回复消息：\n"名字：\n原话"」，
#   下面一条分隔线（一串「- 」或「------」），再下面是回复。和网页上 quoteText.ts 的认法一致。
_DIVIDER = re.compile(r"^[ \t]*(?:-[ \t]*){6,}$")
_MOBILE_HEAD = re.compile(r"^这是一条引用/回复消息[：:]\s*")


def _head(text: str) -> tuple[str | None, str] | None:
    text = text.strip()
    if m := re.fullmatch(r"「([^：:\n「」]{1,40})[：:]([\s\S]*)」", text):
        return m.group(1).strip(), m.group(2).strip()
    if m := re.fullmatch(r"回复[：:]\s?([\s\S]+)", text):
        return None, m.group(1).strip()
    if _MOBILE_HEAD.match(text):
        body = re.sub(r"[\"”]$", "", re.sub(r"^[\"“]", "", _MOBILE_HEAD.sub("", text)))
        if m := re.fullmatch(r"([^：:\n]{1,40})[：:]\n([\s\S]*)", body):
            return m.group(1).strip(), m.group(2).strip()
        return None, body.strip()
    return None


def split_quote(content: str) -> tuple[str | None, str, str] | None:
    """认出引用回复：返回（引用了谁，被引用的话，回复）；不是引用回复返回 None。引用套引用按最后一条分隔线拆。"""
    lines = (content or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    for i in range(len(lines) - 1, 0, -1):
        if not _DIVIDER.match(lines[i]):
            continue
        head = _head("\n".join(lines[:i]))
        reply = "\n".join(lines[i + 1:]).strip()
        if not head or not reply:
            return None
        inner = split_quote(head[1])
        return head[0], inner[2] if inner else head[1], reply
    return None


def own_text(content: str) -> str:
    """消息本身说的话：引用回复只取回复部分（群里气泡上显示的就是这部分）。

    企业微信手机端的引用回复有时没有分隔线、也没有被引用的原话，「这是一条引用/回复消息：」下面直接就是回复
    （12-23 查近 30 天 1518 条里 68 条）；回复是表情这类存档里没有字的，只剩这一行，返回空。"""
    parsed = split_quote(content)
    return parsed[2] if parsed else _MOBILE_HEAD.sub("", content or "")


def who(msg: Message) -> str:
    return (msg.sender_name or "").strip() or "群成员"


def summary(msg: Message, limit: int = SUMMARY_CHARS) -> str:
    """被引用消息的一句话摘要：文字压成一行、太长截断；图片、文件等用「[图片]」「[文件] 名字」。"""
    if msg.msg_type == MessageType.TEXT:
        text = re.sub(r"\s+", " ", own_text(msg.content or "")).strip() or "[消息]"
    elif msg.msg_type == MessageType.FILE:
        name = msg.attachment.filename if msg.attachment else re.sub(r"^\[文件\]\s*", "", msg.content or "")
        text = f"[文件] {name.strip()}"
    else:
        text = _PLACEHOLDER.get(msg.msg_type) or (msg.content or "").strip() or "[消息]"
    return text if len(text) <= limit else text[:limit] + "…"


def _sent_when(msg: Message) -> str:
    """引用的是图片、视频时写上几点发的：只写「[图片]」，客户看不出是哪一张（泡泡 #99 王博）。
    总是带日期，同一条什么时候写出来都一样（发出后要拿这几行和会话存档对）。"""
    if msg.msg_type not in _PLACEHOLDER or msg.sent_at is None:
        return ""
    at = msg.sent_at if msg.sent_at.tzinfo else msg.sent_at.replace(tzinfo=timezone.utc)
    at = at.astimezone(timezone(timedelta(hours=8)))
    return f"（{at.month}月{at.day}日 {at:%H:%M} 发的）"


def prefix(msg: Message, when: bool = True) -> str:
    """真引用做不到时加在回复开头的几行。when=False：不写图片是几点发的（把收到的引用回复拼成同样格式时用）。"""
    return f"「{who(msg)}：{summary(msg)}{_sent_when(msg) if when else ''}」\n{DIVIDER}\n"


def old_prefix(msg: Message) -> str | None:
    """12-23 以前引用「没有分隔线的手机端引用回复」时，写在开头的几行里带着「这是一条引用/回复消息：」。
    拿以前发出的和会话存档对时用；别的消息返回 None。"""
    content = msg.content or ""
    if msg.msg_type != MessageType.TEXT or not _MOBILE_HEAD.match(content) or split_quote(content):
        return None
    text = re.sub(r"\s+", " ", content).strip()
    return f"「{who(msg)}：{text if len(text) <= SUMMARY_CHARS else text[:SUMMARY_CHARS] + '…'}」\n{DIVIDER}\n"


def with_prefix(msg: Message | None, content: str, when: bool = True) -> str:
    return prefix(msg, when) + content if msg is not None else content


TWIN_DAYS = 3  # 只和前后这么多天里的图比（发送程序往上最多翻 20 屏）
TWIN_COUNT = 40
# 12-22 用我方号 7 天的 1503 对图试：发送程序真会认混的最低 0.866；0.8 时约 2.4% 的图会被算成有近似的，只是退回写文字、不会引错
TWIN_SCORE = 0.8
TWIN_SECONDS = 2.0  # 最多比这么久（发送程序正等着领任务）：没比完就按有近似的算


def has_twin(session, msg: Message) -> bool:
    """同一个群里，这个人前后几天还发过一张和 msg 几乎一样的图（同一个页面连着截的，只差几个字）。

    引用自己发的图片时企业微信的引用条是空的，发送程序只能看聊天里那张像不像；这种图在聊天里缩得很小、
    分不出是哪张（12-22 用真实截图试过），宁可在开头写明是几点发的。内容一样的同一张图不算：引哪张客户看到的都一样。"""
    from sqlalchemy import select

    from app import attachments
    from app.image_alike import alike

    if msg.attachment is None:
        return False
    around = timedelta(days=TWIN_DAYS)
    others = session.scalars(select(Message).where(
        Message.channel == msg.channel, Message.group_id == msg.group_id, Message.sender_id == msg.sender_id,
        Message.msg_type == MessageType.IMAGE, Message.id != msg.id, Message.recalled_at.is_(None),
        Message.attachment_id.is_not(None), Message.sent_at.between(msg.sent_at - around, msg.sent_at + around),
    ).order_by(Message.sent_at.desc()).limit(TWIN_COUNT)).all()
    mine = attachments.path_of(msg.attachment.id)
    deadline = time.monotonic() + TWIN_SECONDS
    for other in others:
        if other.attachment is None or other.attachment.sha256 == msg.attachment.sha256:
            continue
        if time.monotonic() > deadline or alike(mine, attachments.path_of(other.attachment.id)) >= TWIN_SCORE:
            return True
    return False


def check(session, channel, group_id: str, message_id, content: str) -> Message | None:
    """发送前核对要引用的消息：同一个群、没被撤回，回复里有文字。"""
    if message_id is None:
        return None
    msg = session.get(Message, message_id)
    if msg is None or msg.channel != channel or msg.group_id != group_id:
        raise QuoteError("要引用的消息不存在或不在这个群里")
    if msg.recalled_at is not None:
        raise QuoteError("要引用的消息已经在群里撤回了，换一条引用或去掉引用")
    if not content.strip():
        raise QuoteError("引用回复要写几句文字")
    return msg


def brief(msg: Message | None) -> dict | None:
    """给页面显示的引用：谁、说了什么（摘要）。"""
    if msg is None:
        return None
    return {"message_id": msg.id, "sender_name": who(msg), "summary": summary(msg), "msg_type": msg.msg_type.value}


def quoted_external_id(msg: Message) -> str | None:
    """钉钉、飞书的引用回复带了被引用那条的消息号（泡泡 #89 宋奔）：钉钉在 quotedMessage 里，飞书是 parent_id。
    企业微信会话存档不带，返回 None（页面照旧按原话、按时间找）。"""
    from app.models import Channel

    raw = msg.raw if isinstance(msg.raw, dict) else None
    if raw is None or msg.msg_type != MessageType.TEXT:
        return None
    if msg.channel == Channel.DINGTALK:
        from app.channels.dingtalk import events

        quoted = events.quoted_of(raw)
        return (quoted or {}).get("id") or None
    if msg.channel == Channel.FEISHU:
        message = (raw.get("event", raw) or {}).get("message") or {}
        return message.get("parent_id") or None
    return None
