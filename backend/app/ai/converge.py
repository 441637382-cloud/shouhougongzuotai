"""待回复收敛：一个群里攒了好几轮待回复时，让 AI 结合上下文看前面几轮还要不要单独回。

我方一回话，之前的都算已回复（见 app/answered.py）；这里管的是我方还没回、客户隔一阵又说一轮的情况
（超过一轮的时间窗口就成了新的一轮，顶部「待回复」会有好几项）。前面那几轮如果是同一件事接着说、
客户自己内部在聊、已经被后面的话解决或盖过，就并到最新一轮（status=merged，merged_into=最新一轮，
fold_note 记 AI 的理由）；确实还有别的问题没人回的才留着。大多数时候只剩最新一项。
前几天的待回复（客户今天又说了新的）按过时直接并，不问 AI；只有今天的几轮才让 AI 判断。

- 红数字不变：并进去的消息照样算在最新一轮里，我方一回一起清零；
- 并错了，聊天记录里点「要回复」改回（reopened_by 记下，之后不再并它）；
- 转了工单、转同事求助、正在发送的不并。
"""

import logging
import uuid
from datetime import timedelta, timezone

from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app import db, rowlock
from app.ai import usage
from app.ai.llm import get_provider
from app.config import settings
from app.models import Message, Suggestion, SuggestionStatus as S, SyncCursor

log = logging.getLogger(__name__)

BACKFILL_KEY = "converge_backfill"
BEIJING = timezone(timedelta(hours=8))
STALE_NOTE = "前几天的待回复，客户今天又说了新的，按过时并到最新一条"
HISTORY_LIMIT = 80  # 带给 AI 的群聊记录条数上限


class RoundCheck(BaseModel):
    round: int = Field(description="待回复的编号")
    keep: bool = Field(description="true：这是另一个还没人回答的问题，要单独回；false：并到最新一轮")
    reason: str = Field(description="一句话理由，给技术支持看")


class Convergence(BaseModel):
    rounds: list[RoundCheck] = Field(
        default_factory=list,
        description="除最新一轮外，每轮一个对象组成的数组。每个对象必填三个字段："
                    "round（整数，原待回复轮次编号，从 1 开始）、keep（布尔值 true 或 false）、reason（字符串，一句话理由）",
    )


SYSTEM = (
    "你在帮售后技术支持整理一个客户群里还没回复的消息。客户发的话按时间分成了几轮待回复，编号从 1 开始，"
    "最后一轮是最新的，技术支持会回它，一定保留。请结合聊天记录，判断最新一轮之前的每一轮还要不要单独回复：\n"
    "- keep=false（并到最新一轮）：和后面是同一件事（客户在接着补充、追问、换个说法、发截图）；"
    "客户公司内部的人互相在讨论、回答，不是在问我们；只是确认、致谢、寒暄；后面的聊天里已经有人回答或解决了；"
    "话题已经被后面的对话盖过、过时了。\n"
    "- keep=true（单独留着）：这一轮里有一个明确的、要我方回答或处理的问题、请求或报错，和最新一轮不是一件事，"
    "而且后面没有任何人回答、解决它。\n"
    "大多数情况下只留最新一轮；只有确实还有别的问题没人回答才保留。拿不准是不是同一件事时并到最新一轮，"
    "技术支持回最新一轮时会看到整段聊天。reason 用一句中文说明，不要写客户名。"
)


def _open(session: Session, channel, group_id: str) -> list[Suggestion]:
    """这个群里还没处理的各轮（不含并进别处的），按时间排。"""
    return list(session.scalars(
        select(Suggestion).join(Message, Message.id == Suggestion.message_id)
        .where(Message.channel == channel, Message.group_id == group_id,
               Suggestion.status.in_((S.GENERATING, S.READY, S.FAILED)))
        .order_by(Message.sent_at, Message.received_at)))


def _foldable(s: Suggestion) -> bool:
    # 有人点过「要回复」、转了工单、转同事求助、正在发送的，都不动
    return (s.status in (S.READY, S.FAILED) and not s.reopened_by and not s.ticket_id and not s.missed
            and s.send_status is None)


def _round_messages(session: Session, s: Suggestion) -> list[Message]:
    ids = [uuid.UUID(str(i)) for i in (s.covers or [])] or [s.message_id]
    return list(session.scalars(select(Message).where(Message.id.in_(ids)).order_by(Message.sent_at)))


def _history_lines(session: Session, first: Message) -> list[str]:
    """最早一轮前面几条 + 之后到现在的聊天；太长时留开头和最近的，中间省略。"""
    from app.ai.suggest import _line, _status_labels

    q = select(Message).where(Message.channel == first.channel, Message.group_id == first.group_id,
                              Message.recalled_at.is_(None))
    before = list(session.scalars(q.where(Message.sent_at < first.sent_at)
                                  .order_by(Message.sent_at.desc(), Message.received_at.desc()).limit(10)))[::-1]
    since = list(session.scalars(q.where(Message.sent_at >= first.sent_at)
                                 .order_by(Message.sent_at, Message.received_at).limit(HISTORY_LIMIT + 1)))
    gap = None
    if len(since) > HISTORY_LIMIT:
        tail = list(session.scalars(q.where(Message.sent_at >= first.sent_at)
                                    .order_by(Message.sent_at.desc(), Message.received_at.desc())
                                    .limit(HISTORY_LIMIT // 2)))[::-1]
        tail_ids = {m.id for m in tail}
        head = [m for m in since[:HISTORY_LIMIT // 2] if m.id not in tail_ids]
        since, gap = head + tail, len(before) + len(head)
    labels = _status_labels(session, before + since)
    lines = [_line(m, labels) for m in before + since]
    if gap is not None:
        lines.insert(gap, "……（中间的聊天省略）")
    return lines


def _prompt(session: Session, leads: list[Suggestion]) -> str:
    from app.ai.suggest import _line

    parts = ["<chat_history>", *_history_lines(session, (_round_messages(session, leads[0]) or [session.get(Message, leads[0].message_id)])[0]),
             "</chat_history>", "<pending_rounds>"]
    for n, s in enumerate(leads, 1):
        parts.append(f"第 {n} 轮" + ("（最新一轮，保留）：" if n == len(leads) else "："))
        parts += [_line(m) for m in _round_messages(session, s) if m.recalled_at is None]
    parts.append("</pending_rounds>")
    return "\n".join(parts)


def fold(session: Session, s: Suggestion, into: Suggestion, reason: str) -> None:
    """把 s 这一轮并到 into：这一轮里原来并在 s 上的消息也跟着指过去（红数字照算）。调用方提交。"""
    ids = rowlock.lock_ids(session, select(Suggestion.id).where(Suggestion.merged_into == s.id, Suggestion.status == S.MERGED))
    if ids:
        session.execute(update(Suggestion).where(Suggestion.id.in_(ids))
                        .values(merged_into=into.id).execution_options(synchronize_session=False))
    s.status, s.merged_into = S.MERGED, into.id
    s.fold_note = (reason or "").strip()[:300] or "和后面最新一轮是同一件事"


def unfold(session: Session, s: Suggestion) -> None:
    """「要回复」：并过去的这一轮恢复成单独一项，它自己那几条消息也指回来。调用方提交。"""
    ids = [uuid.UUID(str(i)) for i in (s.covers or []) if str(i) != str(s.message_id)]
    if ids:
        ids = rowlock.lock_ids(session, select(Suggestion.id).where(Suggestion.message_id.in_(ids), Suggestion.status == S.MERGED))
        if ids:
            session.execute(update(Suggestion).where(Suggestion.id.in_(ids))
                            .values(merged_into=s.id).execution_options(synchronize_session=False))
    s.merged_into, s.fold_note = None, None


def check(channel, group_id: str) -> int:
    """群里有两轮以上待回复时让 AI 收敛，返回并掉的轮数。出错只记日志。"""
    if not settings.ai_converge_enabled:
        return 0
    try:
        with db.SessionLocal() as session:
            return _check(session, channel, group_id)
    except Exception:  # noqa: BLE001  收敛是锦上添花，出错不影响别的
        log.exception("待回复收敛失败 group=%s", group_id)
        return 0


def _day(session: Session, s: Suggestion):
    """这一轮最后一句话是北京时间哪天说的（建议挂在一轮的最后一条消息上）。"""
    at = session.get(Message, s.message_id).sent_at
    return (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).astimezone(BEIJING).date()


def _check(session: Session, channel, group_id: str) -> int:
    leads = _open(session, channel, group_id)
    if len(leads) < 2 or any(s.status == S.GENERATING for s in leads):
        return 0  # 还在生成的那一轮生成完会再来一次
    if not any(_foldable(s) for s in leads[:-1]):
        return 0
    # 前几天的：客户今天又说了新的，按过时直接并；今天的几轮才让 AI 看还有没有别的问题没人回
    today = _day(session, leads[-1])
    stale = [s.id for s in leads[:-1] if _day(session, s) < today]
    recent = [s for s in leads if s.id not in stale]
    ids = [s.id for s in recent]
    verdict: dict[int, RoundCheck] = {}
    if any(_foldable(s) for s in recent[:-1]):
        prompt = _prompt(session, recent)
        scope = usage.for_message(session.get(Message, recent[-1].message_id))
        session.rollback()  # 等模型时不占着事务
        with usage.scope(**scope):
            result, _ = get_provider().generate(SYSTEM, prompt, Convergence)
        verdict = {r.round: r for r in result.rounds}
    plan = [(sid, STALE_NOTE) for sid in stale]
    plan += [(sid, verdict[n].reason) for n, sid in enumerate(ids[:-1], 1) if n in verdict and not verdict[n].keep]
    # 最新一轮和要并掉的几轮一起按主键顺序锁（见 rowlock）
    rows = {r.id: r for r in rowlock.lock_rows(session, Suggestion, select(Suggestion.id).where(
        Suggestion.id.in_([ids[-1], *(sid for sid, _ in plan)])))}
    target = rows.get(ids[-1])
    if target is None or target.status not in (S.READY, S.FAILED):
        session.rollback()
        return 0
    folded = 0
    for sid, reason in plan:
        row = rows.get(sid)
        if row is None or not _foldable(row):  # 判断期间有人处理了
            continue
        fold(session, row, target, reason)
        folded += 1
    session.commit()
    if folded:
        log.info("待回复收敛：%d 轮并到最新一轮 group=%s", folded, group_id)
    return folded


def backfill_once() -> int:
    """上线前就攒了好几轮待回复的群，各收敛一次。只跑一次，在后台跑。"""
    if not settings.ai_converge_enabled:
        return 0
    with db.SessionLocal() as session:
        if session.get(SyncCursor, BACKFILL_KEY) is not None:
            return 0
        rows = session.execute(
            select(Message.channel, Message.group_id).join(Suggestion, Suggestion.message_id == Message.id)
            .where(Suggestion.status.in_((S.READY, S.FAILED)))).all()
        counts: dict[tuple, int] = {}
        for channel, group_id in rows:
            counts[(channel, group_id)] = counts.get((channel, group_id), 0) + 1
        groups = [k for k, n in counts.items() if n >= 2]
        session.add(SyncCursor(key=BACKFILL_KEY, value=f"{len(groups)} 群"))
        session.commit()
    folded = sum(check(channel, group_id) for channel, group_id in groups)
    log.info("待回复收敛补跑：%d 个群，并掉 %d 轮", len(groups), folded)
    return folded
