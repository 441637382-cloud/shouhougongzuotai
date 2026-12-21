"""盲评只给评审人看分到自己的 AI 建议，实际答复和采纳情况只参与汇总。"""
import uuid
from datetime import date, datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import blind
from app.ai import eval_refresh, followup
from app.ai.suggest import _before
from app.auth import require_admin, require_ops_viewer, signed_in
from app.channels import ADAPTERS
from app.config import settings
from app.db import get_session
from app.metrics.common import PRODUCT_LABELS, product_key
from app.models import BlindReview, CustomerGroupLink, GroupName, Message, Staff, Suggestion
from app.tickets.worktime import BEIJING

router = APIRouter(prefix="/api/blind")


class SampleIn(BaseModel):
    week: date | None = None


class MoveIn(BaseModel):
    line: Literal["bi", "ed"]


class JudgeIn(BaseModel):
    verdict: Literal["send", "tweak", "partial", "wrong", "unsure"]
    note: str | None = None


@router.post("/sample")
def sample(body: SampleIn = SampleIn(), _: Staff = Depends(require_admin), session: Session = Depends(get_session)):
    week = body.week or blind.monday(datetime.now(BEIJING))
    if week.weekday() or week.year == 1:
        raise HTTPException(422, "请填写这一批的周一日期")
    return {"week": week.isoformat(), "count": blind.sample(session, week, settings.blind_review_size)}


def _item(session: Session, review: BlindReview, sug: Suggestion, msg: Message) -> dict:
    adapter = ADAPTERS[msg.channel]
    current = [m for m in followup.original_round(session, sug, msg) if m.id == msg.id or adapter.is_customer(m)] or [msg]
    first = min(current, key=lambda m: (m.sent_at, m.received_at))
    # 从第一句客户提问往前取。不能把这一轮后面的「收到」、实际回复或客户追问带进来。
    before = list(session.scalars(select(Message).where(
        Message.channel == msg.channel, Message.group_id == msg.group_id, Message.recalled_at.is_(None), _before(first))
        .order_by(Message.sent_at.desc(), Message.received_at.desc()).limit(6)))
    key = msg.channel, msg.group_id
    link, named = session.get(CustomerGroupLink, key), session.get(GroupName, key)
    names = {sug.handled_by, sug.acked_by, link.customer if link else None, named.name if named else None}
    for m in current + before:
        names.update((m.sender_name, m.group_name))
    names = sorted((n for n in names if n), key=len, reverse=True)

    def clean(text):
        text = eval_refresh.clean(text)
        for name in names:
            text = text.replace(name, "[已隐藏]")
        return text

    return dict(id=review.id, week=review.week, line=review.line, group_name=PRODUCT_LABELS[product_key(sug.products)],
                products=sug.products or [], customer_text="\n".join(clean(m.content) for m in current),
                history=[dict(role="客户" if adapter.is_customer(m) else "我方", content=clean(m.content))
                         for m in reversed(before)],
                content=clean(sug.content), short_reply=clean(sug.short_reply) if sug.short_reply else None,
                knowledge_titles=[clean(k["title"]) for k in sug.knowledge or [] if k.get("cited") and k.get("title")])


@router.get("/mine")
def mine(staff: Staff = Depends(signed_in), session: Session = Depends(get_session)):
    rows = session.execute(select(BlindReview, Suggestion, Message)
                           .join(Suggestion, Suggestion.id == BlindReview.suggestion_id)
                           .join(Message, Message.id == Suggestion.message_id)
                           .where(BlindReview.reviewer == staff.name, BlindReview.verdict.is_(None),
                                  Message.recalled_at.is_(None))
                           .order_by(BlindReview.week.desc(), BlindReview.created_at, BlindReview.id).limit(20))
    return [_item(session, review, sug, msg) for review, sug, msg in rows]


@router.get("/summary")
def summary(weeks: int = Query(8, ge=1, le=52), _: Staff = Depends(require_ops_viewer),
            session: Session = Depends(get_session)):
    return blind.summary(session, weeks)


@router.post("/{review_id}/move")
def move(review_id: uuid.UUID, body: MoveIn, staff: Staff = Depends(signed_in), session: Session = Depends(get_session)):
    """分错组了（泡泡 #86 姜瑜）：评的人把还没评的一条转给另一条产品线的同事。"""
    row = session.get(BlindReview, review_id, with_for_update=True)
    if row is None:
        raise HTTPException(404, "盲评记录不存在")
    if row.reviewer != staff.name:
        raise HTTPException(403, "只能转分给自己的建议")
    if row.verdict is not None:
        raise HTTPException(409, "这条已经评过了，不用再转")
    person = blind.move(session, row, body.line)
    if person is None:
        raise HTTPException(409, f"{blind.LINES[body.line]}现在没有能评的同事")
    session.commit()
    return dict(id=row.id, reviewer=person.name, line=row.line)


@router.post("/{review_id}")
def judge(review_id: uuid.UUID, body: JudgeIn, staff: Staff = Depends(signed_in), session: Session = Depends(get_session)):
    row = session.get(BlindReview, review_id, with_for_update=True)
    if row is None:
        raise HTTPException(404, "盲评记录不存在")
    if row.reviewer != staff.name:
        raise HTTPException(403, "只能评审分给自己的建议")
    row.verdict, row.note, row.judged_at = body.verdict, body.note, datetime.now(timezone.utc)
    session.commit()
    return dict(id=row.id, verdict=row.verdict, note=row.note, judged_at=row.judged_at)
