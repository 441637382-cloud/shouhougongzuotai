"""我方回了话：这个群里之前还没回的客户消息都算已回复，会话列表上的红数字清零，客户再发从 1 开始数。

「我方回了话」包括两种：
- 工作台发出了回复（发送电脑、钉钉、飞书报已发出），算点发送之前客户发的；
- 我方的号或同事直接在企业微信、钉钉、飞书群里说了话（会话存档、监听收到我方的发言），算这句话之前客户发的。
  认得出是工作台发出去、从会话存档回来的那条，和发送成功回报一样只算点发送之前的：点了发送、还没真正发到群里的
  这几秒里客户又问的，照旧待回复。

标成 answered（聊天记录里显示「已一并回复」）；回的话没答到点上，可以点「要回复」改回待回复。
"""

import logging
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app import rowlock
from app.ai.reply_kind import ACK_KINDS, kind_of
from app.models import OPEN_SUGGESTION, Channel, Message, SendStatus, SendTask, Staff, Suggestion, SuggestionStatus, SyncCursor

log = logging.getLogger(__name__)

BACKFILL_KEY = "answered_backfill"


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def mark(session: Session, channel: Channel, group_id: str, before: datetime, who: str | None,
         at: datetime | None = None, text: str | None = None) -> int:
    """把这个群里 before 之前客户发的、还没处理的消息标成已一并回复，返回条数。调用方提交。

    只改仍是待处理的（同时有人采纳、标无需回复的，以他为准）。
    """
    ids = rowlock.lock_ids(session, select(Suggestion.id).join(Message, Message.id == Suggestion.message_id).where(
        Message.channel == channel, Message.group_id == group_id, Message.sent_at < before,
        Suggestion.status.in_(OPEN_SUGGESTION)))
    if not ids:
        return 0
    who, at = (who or "").strip()[:64] or None, at or datetime.now(timezone.utc)
    values = dict(status=SuggestionStatus.ANSWERED, handled_by=who, handled_at=at)
    if text is not None:
        values["reply_kind"] = kind_of(text)
        if values["reply_kind"] in ACK_KINDS:
            values.update(ack_content=text, acked_at=at, acked_by=who)
    result = session.execute(
        update(Suggestion)
        .where(Suggestion.id.in_(ids))
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    # 这个会话里已经读出来的建议过期掉，下次用到时从库里重读（会话设了提交后不过期）
    changed = set(ids)
    for obj in list(session.identity_map.values()):
        if isinstance(obj, Suggestion) and obj.id in changed:
            session.expire(obj)
    return result.rowcount or 0


def _workbench_task(session: Session, message: Message):
    """这条回流进来的我方发言是工作台哪次发送发出去的（发送时已按发送人记过单边）；认不出是 None。"""
    from app import send_queue
    tasks = list(session.scalars(select(SendTask).where(SendTask.channel == message.channel,
        SendTask.group_id == message.group_id, SendTask.status.in_((SendStatus.SENT, SendStatus.SENDING)),
        SendTask.created_at >= _aware(message.sent_at) - timedelta(hours=24))))
    candidates = []
    for task in tasks:
        if task.status == SendStatus.SENDING:
            # 会话存档可能先于发送成功回报到达；仅用于匹配，不修改数据库里的任务状态。
            fields = ("id", "channel", "group_id", "claimed_at", "created_at", "created_by", "agent_id",
                      "attachment_ids", "content", "mentions", "quote_message_id", "quote_mode", "external_ids")
            data = {name: getattr(task, name) for name in fields}
            candidates.append(SimpleNamespace(**data, status=SendStatus.SENT, finished_at=message.sent_at))
        else:
            candidates.append(task)
    by_id = {t.id: t for t in candidates}
    for task_id, match in send_queue.landed(session, candidates).items():
        if any(message.id == m.id for m in match.messages):
            return by_id[task_id]
    return None


def _mark_group_reply(session: Session, message: Message, from_workbench: bool) -> None:
    """同事直接在群里回了：两边都要的轮次记一笔「群里已回复」，两边都算回过。

    工作台发出去的消息也会回流到聊天记录，那种已经按发送人记过单边，不能再算两边都回了。
    出错只记日志：不影响下面标「已一并回复」。
    """
    from app import routing
    from app.ai import duty
    try:
        with session.begin_nested():
            conv = routing.current(session, message.channel, message.group_id)
            if conv is None:
                return
            rows = rowlock.lock_rows(session, Suggestion, select(Suggestion.id).join(Message, Message.id == Suggestion.message_id).where(
                Message.channel == message.channel, Message.group_id == message.group_id,
                Message.sent_at >= conv.opened_at, Message.sent_at < message.sent_at,
                Suggestion.duty == "both", Suggestion.status.in_(OPEN_SUGGESTION)))
            if not rows or from_workbench:
                return
            for sug in rows:
                duty.mark_group(sug, message.sender_name)
            session.flush()
    except Exception:  # noqa: BLE001
        log.exception("我方发言后记两边都回过失败 message=%s", message.id)


def after_our_message(session: Session, message: Message) -> None:
    """收到我方的一句发言（新入库的）：之前客户发的都算已回复。出错只记日志，不影响消息入库。"""
    if message.recalled_at is not None:
        return
    try:
        waiting = session.scalar(select(Suggestion.id).join(Message, Message.id == Suggestion.message_id).where(
            Message.channel == message.channel, Message.group_id == message.group_id,
            Message.sent_at < message.sent_at, Suggestion.status.in_(OPEN_SUGGESTION)).limit(1))
        task = None
        if waiting is not None:  # 没有待回复的客户消息时不用认是不是工作台发的
            try:
                task = _workbench_task(session, message)
            except Exception:  # noqa: BLE001  认不出就按同事直接回的算（和以前一样）
                log.exception("认工作台发出的消息失败 message=%s", message.id)
        _mark_group_reply(session, message, task is not None)
        # 工作台发出去的：只算点发送之前客户发的（发送成功回报也是这么算的），点发送后才来的追问照旧待回复
        before = _aware(task.created_at) if task is not None else _aware(message.sent_at)
        who = (task.created_by if task is not None else None) or message.sender_name
        n = mark(session, message.channel, message.group_id, before, who, _aware(message.sent_at),
                 text=task.content if task else message.content)
        session.commit()
    except Exception:  # noqa: BLE001
        session.rollback()
        log.exception("我方发言后标记已回复失败 message=%s", message.id)
        return
    if n:
        log.info("我方在群里说了话，之前 %d 条客户消息记为已回复 group=%s", n, message.group_id)


def after_sent(session: Session, task) -> None:
    """工作台发出了一条（发送任务变成已发出）：点发送之前客户发的都算已回复。调用方提交。

    放在保存点里：万一和别的操作抢同几条建议出了错，只是这次没标上，不影响记下「已发出」。
    """
    try:
        with session.begin_nested():
            from app import routing
            from app.ai import duty
            conv = routing.current(session, task.channel, task.group_id)
            staff = session.scalar(select(Staff).where(Staff.name == task.created_by)) if task.created_by else None
            if conv and staff:
                rows = rowlock.lock_rows(session, Suggestion, select(Suggestion.id).join(Message, Message.id == Suggestion.message_id).where(
                    Message.channel == task.channel, Message.group_id == task.group_id,
                    Message.sent_at >= conv.opened_at, Message.sent_at < task.created_at,
                    Suggestion.duty == "both"))
                for sug in rows:
                    duty.mark_side(session, sug, staff, "reply")
                session.flush()
            n = mark(session, task.channel, task.group_id, _aware(task.created_at), task.created_by,
                     _aware(task.finished_at) if task.finished_at else None, text=task.content)
    except Exception:  # noqa: BLE001
        log.exception("工作台发出后标记已回复失败 task=%s", task.id)
        return
    if n:
        log.info("工作台发出回复，之前 %d 条客户消息记为已回复 group=%s", n, task.group_id)


def backfill_once(session: Session) -> int:
    """上线这项规则前积下来的：客户消息之后我方已经在群里说过话的，补标成已回复。只跑一次。"""
    if session.get(SyncCursor, BACKFILL_KEY) is not None:
        return 0
    from app.channels import ADAPTERS

    rows = session.execute(
        select(Suggestion.id, Message.channel, Message.group_id, Message.sent_at)
        .join(Message, Message.id == Suggestion.message_id)
        .where(Suggestion.status.in_(OPEN_SUGGESTION))
    ).all()
    groups: dict[tuple, list] = defaultdict(list)
    for sid, channel, group_id, sent_at in rows:
        groups[(channel, group_id)].append((sid, _aware(sent_at)))
    marked = 0
    for (channel, group_id), items in groups.items():
        first = min(at for _, at in items)
        ours = [m for m in session.scalars(
            select(Message).where(Message.channel == channel, Message.group_id == group_id, Message.sent_at > first,
                                  Message.recalled_at.is_(None)).order_by(Message.sent_at))
            if not ADAPTERS[channel].is_customer(m)]
        for sid, at in items:
            reply = next((m for m in ours if _aware(m.sent_at) > at), None)
            if reply is None:
                continue
            marked += session.execute(
                update(Suggestion).where(Suggestion.id == sid, Suggestion.status.in_(OPEN_SUGGESTION))
                .values(status=SuggestionStatus.ANSWERED, handled_by=(reply.sender_name or "").strip()[:64] or None,
                        handled_at=_aware(reply.sent_at))
                .execution_options(synchronize_session=False)
            ).rowcount or 0
    session.add(SyncCursor(key=BACKFILL_KEY, value=f"{marked}/{len(rows)}"))
    session.commit()
    log.info("补标已在群里回复过的客户消息 %d 条（原来待处理 %d 条）", marked, len(rows))
    return marked
