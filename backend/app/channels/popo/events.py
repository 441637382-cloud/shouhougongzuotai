"""将泡泡事件归一化；媒体地址只供接收过程使用，不保存到原始报文。"""
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from app import db, popo_feedback
from app.channels.popo.ids import p2p_id
from app.models import Channel, GroupName, MessageType, SenderAlias, Staff
from app.schemas import MessageIn

BEIJING = ZoneInfo("Asia/Shanghai")


def _clean(value):
    text, _ = popo_feedback.clean(str(value or ""))
    return re.sub(r"\[图片\d+\]", "[图片]", text)


def content_of(data):
    try:
        kind = int(data.get("msgType") or 1)
    except (TypeError, ValueError):
        kind = -1
    text = _clean(data.get("notify"))
    if kind in (1, 182, 211, 213):
        return MessageType.TEXT, text
    if kind == 171:
        return MessageType.FILE, "[文件] " + str((data.get("fileInfo") or {}).get("name") or text)
    if kind == 142:
        return MessageType.VIDEO, "[视频] " + str((data.get("videoInfo") or {}).get("fileName") or "")
    if kind == 161:
        title = str(data.get("mergeTitle") or "")
        return MessageType.TEXT, ("[聊天记录] " + title + ("\n" + text if text else "")).strip()
    return MessageType.OTHER, "[其他消息]"


def _safe(value):
    if isinstance(value, dict):
        return {k: _safe(v) for k, v in value.items() if k != "meta" and k.lower() not in ("url", "coverurl", "downloadurl")}
    if isinstance(value, list):
        return [_safe(v) for v in value]
    if isinstance(value, str):
        return popo_feedback.IMG.sub("[图片]", value)
    return value


def to_message_in(event):
    data = event.get("eventData") or {}
    if not isinstance(data, dict):
        return None
    sender = str(data.get("from") or "").strip().lower()
    msg_id = str(data.get("uuid") or "").strip()
    session_id = str(data.get("sessionId") or data.get("to") or "").strip()
    is_private = str(data.get("sessionType") or "") == "1"
    group_id = p2p_id(session_id) if is_private else session_id
    if not sender or not msg_id or not session_id or (not is_private and not session_id.isdigit()):
        return None
    try:
        sent_at = datetime.strptime(data["addtime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=BEIJING).astimezone(timezone.utc)
    except (KeyError, ValueError, TypeError):
        return None
    with db.SessionLocal() as session:
        staff = session.scalar(select(Staff).where(func.lower(Staff.email) == sender))
        alias = session.get(SenderAlias, (Channel.POPO, sender))
        name = (staff.name if staff else None) or (alias.name if alias else None) or sender.split("@")[0]
        group = session.get(GroupName, (Channel.POPO, group_id)) if not is_private else None
        group_name = name if is_private else (group.name if group else f"泡泡群 {group_id}")
    typ, content = content_of(data)
    if not is_private:
        content = re.sub(r"^@[^\s\u3000]+[\s\u3000]*", "", content, count=1)
    return MessageIn(channel=Channel.POPO, external_id=msg_id, group_id=group_id, group_name=group_name,
                     sender_id=sender, sender_name=name, msg_type=typ, content=content, sent_at=sent_at,
                     raw=_safe(event))
