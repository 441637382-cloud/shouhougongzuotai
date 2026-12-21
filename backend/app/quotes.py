"""引用回复：回复时引用群里的某一条消息。

各渠道能做真引用就做真引用（企业微信由发送电脑在客户端里右键「引用」，钉钉用引用回复命令，飞书用回复接口），
做不到时退回在回复开头写明引用的是谁的哪句话（和微信里复制引用消息的格式一样）。
"""
import re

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
    """消息本身说的话：引用回复只取回复部分（群里气泡上显示的就是这部分）。"""
    parsed = split_quote(content)
    return parsed[2] if parsed else (content or "")


def who(msg: Message) -> str:
    return (msg.sender_name or "").strip() or "群成员"


def summary(msg: Message, limit: int = SUMMARY_CHARS) -> str:
    """被引用消息的一句话摘要：文字压成一行、太长截断；图片、文件等用「[图片]」「[文件] 名字」。"""
    if msg.msg_type == MessageType.TEXT:
        text = re.sub(r"\s+", " ", own_text(msg.content or "")).strip()
    elif msg.msg_type == MessageType.FILE:
        name = msg.attachment.filename if msg.attachment else re.sub(r"^\[文件\]\s*", "", msg.content or "")
        text = f"[文件] {name.strip()}"
    else:
        text = _PLACEHOLDER.get(msg.msg_type) or (msg.content or "").strip() or "[消息]"
    return text if len(text) <= limit else text[:limit] + "…"


def prefix(msg: Message) -> str:
    """真引用做不到时加在回复开头的几行。"""
    return f"「{who(msg)}：{summary(msg)}」\n{DIVIDER}\n"


def with_prefix(msg: Message | None, content: str) -> str:
    return prefix(msg) + content if msg is not None else content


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
