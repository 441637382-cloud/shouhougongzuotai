"""同事先接住客户后，保留本次会话的建议，最多等一天。"""

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, select
from sqlalchemy.orm import Session, object_session

from app import rowlock
from app.ai.reply_kind import ACK_KINDS
from app.models import Channel, Conversation, Message, Suggestion, SuggestionStatus

HANDLED = (SuggestionStatus.ADOPTED, SuggestionStatus.EDITED, SuggestionStatus.ANSWERED)


def _waiting(now: datetime, hours: int = 24):
    # 按提问时间认会话，防止群重新开了会话又把上一场的「收到」挂回来。
    return (select(Suggestion.id).join(Message, Message.id == Suggestion.message_id)
            .join(Conversation, and_(Conversation.channel == Message.channel,
                                     Conversation.group_id == Message.group_id,
                                     Conversation.opened_at <= Message.sent_at, Conversation.ended_at.is_(None)))
            .where(Suggestion.reply_kind.in_(ACK_KINDS), Suggestion.status.in_(HANDLED),
                   Suggestion.acked_at.between(now - timedelta(hours=hours), now), Suggestion.waived_at.is_(None),
                   Message.recalled_at.is_(None)))


def awaiting(sug: Suggestion, now: datetime | None = None) -> bool:
    if sug.reply_kind not in ACK_KINDS or sug.status not in HANDLED or sug.acked_at is None or sug.waived_at:
        return False
    now = now or datetime.now(timezone.utc)
    now = now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)
    acked = sug.acked_at if sug.acked_at.tzinfo else sug.acked_at.replace(tzinfo=timezone.utc)
    if not now - timedelta(hours=24) <= acked <= now:
        return False  # 翻看旧消息时别为每条「收到」都查一次会话
    session = object_session(sug)
    if session is None:
        return False
    return session.scalar(_waiting(now).where(Suggestion.id == sug.id)) is not None


def latest(session: Session, channel: Channel, group_id: str) -> Suggestion | None:
    stmt = (_waiting(datetime.now(timezone.utc), hours=2)
            .where(Message.channel == channel, Message.group_id == group_id)
            .order_by(Suggestion.acked_at.desc(), Message.sent_at.desc(), Suggestion.id.desc()).limit(1))
    rows = rowlock.lock_rows(session, Suggestion, stmt)
    return rows[0] if rows else None


def original_round(session: Session, sug: Suggestion, message: Message) -> list[Message]:
    # 重新生成时它已是「已回复」，正常的待回复合并逻辑会漏掉它，按上次记下的原话取。
    ids = [uuid.UUID(v) for v in sug.covers or [str(message.id)]]
    messages = {m.id: m for m in session.scalars(select(Message).where(Message.id.in_(ids),
                Message.channel == message.channel, Message.group_id == message.group_id, Message.recalled_at.is_(None)))}
    return [messages[mid] for mid in ids if mid in messages] or [message]
