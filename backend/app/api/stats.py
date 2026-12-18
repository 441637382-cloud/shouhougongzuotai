"""AI 建议采纳情况：按人按周统计（北京时间，周一为一周开始）。以后算积分排名也用这些数据。"""

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.ai import worker
from app.auth import current_staff
from app.db import get_session
from app.metrics.common import Reply
from app.models import CandidateStatus, KnowledgeCandidate, Message, Suggestion, SuggestionStatus
from app.schemas import AdoptionRow, AdoptionStats, AdoptionWeek

router = APIRouter(prefix="/api", dependencies=[Depends(current_staff)])

BEIJING = timezone(timedelta(hours=8))
S, C = SuggestionStatus, CandidateStatus
COUNTED = ("answers", "adopted", "ack", "hold", "ask", "late", "replied", "exact", "minor", "major", "unused", "via_chat", "missed", "dismissed",
           "knowledge_submitted", "knowledge_approved", "reviews")


def _aware(dt: datetime | None) -> datetime | None:
    """SQLite 读出来的时间不带时区（存的是 UTC）。"""
    return dt.replace(tzinfo=timezone.utc) if dt is not None and dt.tzinfo is None else dt


def _week(dt: datetime) -> date:
    d = _aware(dt).astimezone(BEIJING).date()
    return d - timedelta(days=d.weekday())


def _who(name: str | None) -> str:
    return (name or "").strip() or "未填写"  # 上线登录之前处理的


@router.get("/stats/adoption", response_model=AdoptionStats)
def adoption(weeks: int = Query(8, ge=1, le=52), session: Session = Depends(get_session)) -> AdoptionStats:
    this_week = _week(datetime.now(timezone.utc))
    first = this_week - timedelta(weeks=weeks - 1)
    since = datetime.combine(first, datetime.min.time(), BEIJING).astimezone(timezone.utc)
    counts: dict[date, dict[str, dict[str, int]]] = defaultdict(lambda: defaultdict(lambda: dict.fromkeys(COUNTED, 0)))

    # 和看板按同一条件区分接住、追问、来不及。按处理和求助时间分别归周、归人。
    t = Suggestion
    base = (select(t.status, t.handled_at, t.handled_by, t.auto_dismissed, t.reason, t.via_chat, t.adoption,
                   t.missed, t.missed_at, t.missed_by, t.reply_kind, t.ai_ready, t.same_meaning,
                   (func.length(t.content) > 0).label("suggested"))
            .join(Message, Message.id == t.message_id).where(Message.recalled_at.is_(None)))
    sugs = session.execute(base.where(
        Suggestion.handled_at >= since,
        Suggestion.status.in_([S.ADOPTED, S.EDITED, S.DISMISSED]),
    ))
    for s in sugs:
        if s.auto_dismissed and s.reason == worker.RECALLED_REASON:
            continue  # 客户自己撤回的，不算 AI 判的无需回复
        row = counts[_week(s.handled_at)]["AI" if s.auto_dismissed else _who(s.handled_by)]
        if s.status in (S.ADOPTED, S.EDITED):
            row["replied"] += 1
            reply = Reply(s)
            if reply.kind in ("ack", "hold", "ask"):
                row[reply.kind] += 1
            row["late"] += reply.late
            row["answers"] += reply.answer_ai
            row["adopted"] += reply.adopted
            if reply.adoption:
                row[reply.adoption] += 1
            row["via_chat"] += s.via_chat
        else:
            row["dismissed"] += 1
    # AI 没答上：算在改写、自己写、转给同事求助的人头上（早期转人工的算转的人）
    for s in session.execute(base.where(t.missed_at >= since, t.status.not_in((S.MERGED, S.DISMISSED)))):
        if Reply(s).missed:
            counts[_week(s.missed_at)][_who(s.missed_by)]["missed"] += 1

    cands = session.scalars(select(KnowledgeCandidate).where(or_(
        KnowledgeCandidate.confirmed_at >= since, KnowledgeCandidate.reviewed_at >= since)))
    for c in cands:
        if c.confirmed_at and _aware(c.confirmed_at) >= since and c.status not in (C.DECLINED, C.PROPOSED, C.NOT_GENERAL):
            counts[_week(c.confirmed_at)][_who(c.confirmed_by)]["knowledge_submitted"] += 1
        if c.reviewed_at and _aware(c.reviewed_at) >= since:
            counts[_week(c.reviewed_at)][_who(c.reviewer)]["reviews"] += 1
            if c.status in (C.APPROVED, C.RETIRED):
                counts[_week(c.reviewed_at)][_who(c.author)]["knowledge_approved"] += 1

    out = []
    for i in range(weeks):
        wk = this_week - timedelta(weeks=i)
        people = [AdoptionRow(operator=name, **vals) for name, vals in counts.get(wk, {}).items()]
        people.sort(key=lambda r: (r.operator in ("AI", "未填写"), -r.replied, r.operator))
        total = {k: sum(getattr(r, k) for r in people) for k in COUNTED}
        out.append(AdoptionWeek(week=wk.isoformat(), total=AdoptionRow(operator="全部", **total), people=people))
    return AdoptionStats(weeks=out)
