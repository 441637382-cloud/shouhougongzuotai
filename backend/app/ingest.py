"""消息入库的统一入口：去重写入，新消息触发 AI 回复建议。"""

from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.models import GroupName, Message, Suggestion
from app.schemas import MessageIn


def _find(session: Session, data: MessageIn) -> Message | None:
    return session.scalar(
        select(Message).where(Message.channel == data.channel, Message.external_id == data.external_id)
    )


def save_message(session: Session, data: MessageIn) -> tuple[Message, bool]:
    """写入消息，返回 (消息, 是否新建)。同一 channel + external_id 只入库一次。"""
    existing = _find(session, data)
    if existing:
        return existing, False
    if not data.group_name:
        # 渠道查不到群名时，用技术支持在工作台里填的
        manual = session.get(GroupName, (data.channel, data.group_id))
        if manual:
            data = data.model_copy(update={"group_name": manual.name})
    msg = Message(**data.model_dump())
    session.add(msg)
    try:
        session.commit()
    except IntegrityError:
        # 渠道并发重试回调：另一请求已先写入同一条消息
        session.rollback()
        existing = _find(session, data)
        if existing is None:
            raise
        return existing, False
    return msg, True


def _is_recent(msg: Message) -> bool:
    """首次接入时会导入历史消息，只为近期消息生成建议，避免大量调用模型、塞满收件箱。"""
    sent = msg.sent_at if msg.sent_at.tzinfo else msg.sent_at.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - sent <= timedelta(minutes=settings.ai_suggest_max_age_minutes)


def ingest(session: Session, data: MessageIn) -> tuple[Message, bool]:
    """入库并分派。消息已存、分派中断时，重放补齐会话和建议。"""
    from app.ai import latency, worker
    from app.channels import ADAPTERS

    from app import reach, routing

    from app.ai.suggest import round_messages, starts_round, wordless

    msg, created = save_message(session, data)
    if not created:
        # 关闭建议时本来就不会有记录，重放不能因此反复开会话。
        if not settings.ai_suggest_enabled or msg.recalled_at or not _is_recent(msg):
            return msg, False
        if session.scalar(select(Suggestion.id).where(Suggestion.message_id == msg.id)) is not None:
            return msg, False
    else:
        reach.note(msg)

    # 群里没有接入工作台的企业微信号，消息照常存，不分派。重放不重复结束会话。
    unreachable = reach.unreachable(session, msg.channel, msg.group_id)
    if created and unreachable:
        reach.release_group(session, msg.channel, msg.group_id)
    adapter = ADAPTERS[msg.channel]
    if not adapter.is_customer(msg):
        if created:
            # 我方发言只在首次入库时处理，重放不能再清一次待回复。
            from app import answered

            answered.after_our_message(session, msg)
        return msg, created
    if unreachable or (created and not _is_recent(msg)):
        return msg, created
    if adapter.needs_reply(msg) or starts_round(msg):
        # 这一轮还一个字没写：多等一会儿再生成，多半接着就发文字，并成一轮
        wait = settings.ai_round_media_wait_seconds if wordless([*round_messages(session, msg), msg]) else None
        routing.open_conversation(session, msg.channel, msg.group_id, msg.sent_at, handover=created)
        if settings.ai_suggest_enabled:
            latency.queued(msg, settings.ai_round_wait_seconds if wait is None else wait)
        if settings.ai_duty_enabled and routing.duty_pair(session, msg.channel, msg.group_id):
            worker.enqueue(msg.id, wait, duty_pending=True)
        else:
            worker.enqueue(msg.id, wait)
    return msg, created
