"""候选知识：AI 建议沉淀 → 分级审核（检查没问题、客户没再追问的自动收录；拿不准的由其他技术支持审核）
→ 工作台生成建议时用，并写入售后数字人。见 app/ai/auto_review.py。

待补知识：AI 没答上的问题（客服大改或没用 AI 建议、转给同事求助），补知识、提高命中率时从这里看缺什么。
"""

import hmac
import logging
import re
import threading
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from time import monotonic
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session, load_only

from app import cards, knowledge_owners
from app.ai import auto_review, reflow, similar, worker
from app.ai.reply_kind import plain_text
from app.ai.embedding import EmbeddingError
from app.auth import current_staff
from app.config import settings
from app.db import get_session
from app.metrics.common import Reply
from app.models import (CandidateStatus, GroupLineOwner, GroupOwner, KnowledgeCandidate, Message, Role, Staff, Suggestion,
                        SuggestionStatus)
from app.schemas import (CandidateBrief, CandidateCounts, CandidateEdit, CandidateOut, CardsOut, CardsSyncedIn, GapOut,
                         GapsOut, ReviewAssignIn)
from app.tickets.sla import utc

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api", dependencies=[Depends(current_staff)])

C = CandidateStatus
VIEWS: dict[str, list[CandidateStatus]] = {
    "proposed": [C.PROPOSED],
    "pending": [C.PENDING],
    "approved": [C.APPROVED],
    "rejected": [C.REJECTED, C.RETIRED],
    "skipped": [C.NOT_GENERAL, C.DECLINED],
}


def _where(session: Session, cands: list[KnowledgeCandidate]) -> dict[uuid.UUID, tuple]:
    """候选知识从哪个群来：{suggestion_id: (channel, group_id, message_id)}。"""
    ids = [c.suggestion_id for c in cands]
    if not ids:
        return {}
    rows = session.execute(
        select(Suggestion.id, Message.channel, Message.group_id, Message.id)
        .join(Message, Message.id == Suggestion.message_id).where(Suggestion.id.in_(ids)))
    return {sid: (ch, gid, mid) for sid, ch, gid, mid in rows}


def _group_owner(owners: knowledge_owners.Owners, cand: KnowledgeCandidate, where: tuple | None) -> Staff | None:
    """来源群（混合群按产品线）的负责人。"""
    channel, group_id = (where[0], where[1]) if where else (None, None)
    if channel is None and cand.ticket_id and cand.ticket is not None:
        # 工单结案整理出来的知识没有来源建议：按工单的群算负责人
        channel, group_id = cand.ticket.channel, cand.ticket.group_id
    return owners.responsible(channel, group_id, knowledge_owners.line_of_branch(cand.branch))


def _responsible(owners: knowledge_owners.Owners, cand: KnowledgeCandidate, where: tuple | None
                 ) -> tuple[Staff | None, Staff | None]:
    """(谁审, 来源群负责人)。谁审：转给了谁就是谁，否则回复的技术支持，都不是就给来源群负责人（12-16 用户定）。"""
    owner = _group_owner(owners, cand, where)
    return owners.reviewer(cand.review_assignee_id, cand.author, owner), owner


def _out(session: Session, cand: KnowledgeCandidate, where: dict | None = None,
         owners: knowledge_owners.Owners | None = None) -> CandidateOut:
    out = CandidateOut.model_validate(cand)
    where = where if where is not None else _where(session, [cand])
    row = where.get(cand.suggestion_id)
    if row:
        out.channel, out.group_id, out.message_id = row
    owners = owners or knowledge_owners.Owners.load(session)
    who, _ = _responsible(owners, cand, row)
    out.assignee = who.name if who else None
    out.assignee_id = who.id if who else None
    if cand.review_assignee_id is None or who is None or who.id != cand.review_assignee_id:
        out.review_assigned_by = out.review_assigned_at = None  # 转给的人已停用、回到默认规则时不再显示「谁转的」
    return out


def _check(session: Session, cand: KnowledgeCandidate, staff: Staff, review: bool = False) -> None:
    """看：分给自己的、自己回复的、自己负责的群里来的；审核要是分给自己的（管理员都行）。"""
    who, owner = _responsible(knowledge_owners.Owners.load(session), cand,
                              _where(session, [cand]).get(cand.suggestion_id))
    if review and not knowledge_owners.can_review(staff, who):
        raise HTTPException(status.HTTP_403_FORBIDDEN,
                            f"这条知识分给{who.name}审核" if who else "这个群还没有负责人，请管理员审核")
    if not knowledge_owners.can_see(staff, who, cand.author, owner):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "这条知识不是你负责的群里的")


def _get(session: Session, candidate_id: uuid.UUID) -> KnowledgeCandidate:
    cand = session.get(KnowledgeCandidate, candidate_id, with_for_update=True)
    if cand is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "候选知识不存在")
    return cand


def _need(cand: KnowledgeCandidate, *allowed: CandidateStatus) -> None:
    if cand.status not in allowed:
        raise HTTPException(status.HTTP_409_CONFLICT, f"这条候选知识的状态已经变了（{cand.status.value}），请刷新")


def _edit(cand: KnowledgeCandidate, body: CandidateEdit, who: str) -> bool:
    """按页面上改的保存，返回问答内容有没有改动。"""
    changed = False
    for field in ("title", "question", "answer", "branch", "kind", "module"):
        value = getattr(body, field)
        if value is None:
            continue
        value = value.strip() if isinstance(value, str) else value
        if value != getattr(cand, field):
            setattr(cand, field, value)
            changed = True
    if changed:
        cand.updated_by = who
    if not cand.question.strip() or not cand.answer.strip():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "问题和答案都要填写")
    if not cand.title.strip():
        cand.title = cand.question.strip()[:80]
    return changed


def _visible(session: Session, staff: Staff, cands: list[KnowledgeCandidate], where: dict | None = None):
    """[(候选知识, 来源群, 负责人)]，只留这个人能看的。"""
    where = _where(session, cands) if where is None else where
    owners = knowledge_owners.Owners.load(session)
    out = []
    for c in cands:
        who, owner = _responsible(owners, c, where.get(c.suggestion_id))
        if knowledge_owners.can_see(staff, who, c.author, owner):
            out.append((c, who))
    return out, where, owners


def _bi_inbox(staff: Staff, review_scope: str) -> bool:
    # 仅限 BI 技术支持组的管理员。后台提醒、非 BI 组及旧调用方仍按原范围处理。
    return (review_scope == "inbox" and staff.role == Role.ADMIN
            and knowledge_owners.line_of_team(staff.team) == "bi")


def _bi_pending(session: Session, staff: Staff, seen: list[tuple[KnowledgeCandidate, Staff | None]]
                ) -> list[tuple[KnowledgeCandidate, Staff | None]]:
    """在原有可见范围中筛选本人及本线待管理员处理的条目，不改变审核归属或权限。"""
    mine = [(c, who) for c, who in seen if c.status == C.PENDING and knowledge_owners.is_mine(staff, who)]
    ids = {c.suggestion_id for c, _ in mine if c.suggestion_id}
    sources = dict(session.execute(select(Suggestion.id, Suggestion.products)
                                   .where(Suggestion.id.in_(ids))).all()) if ids else {}

    def belongs(c: KnowledgeCandidate) -> bool:
        products = sources.get(c.suggestion_id) or []
        line = knowledge_owners.line_of_branch(c.branch)
        # 已标中台或来源跨线的放在全部里。通用知识仅在来源明确为 BI 时进入本线。
        if "ed" in products or line == "ed":
            return False
        return line == "bi" or knowledge_owners.line_of_products(products) == "bi"

    return [(c, who) for c, who in mine if belongs(c)]


@router.get("/candidates", response_model=list[CandidateOut])
def list_candidates(
    view: Literal["proposed", "pending", "approved", "rejected", "skipped"] = "pending",
    author: str | None = Query(None, max_length=64, description="只看这个人回复的"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    review_scope: Literal["all", "inbox"] = "all",
    staff: Staff = Depends(current_staff),
    session: Session = Depends(get_session),
) -> list[CandidateOut]:
    """管理员看全部；其他人看来源群分给自己的，和自己回复的。"""
    stmt = select(KnowledgeCandidate).where(KnowledgeCandidate.status.in_(VIEWS[view]))
    if author:
        stmt = stmt.where(KnowledgeCandidate.author == author)
    order = KnowledgeCandidate.reviewed_at if view in ("approved", "rejected") else KnowledgeCandidate.created_at
    stmt = stmt.order_by(order.is_(None), order.desc(), KnowledgeCandidate.created_at.desc(), KnowledgeCandidate.id)
    seen, where, owners = _visible(session, staff, list(session.scalars(stmt)))
    if view == "pending" and _bi_inbox(staff, review_scope):
        seen = _bi_pending(session, staff, seen)
    return [_out(session, c, where, owners) for c, _ in seen[offset:offset + limit]]


COUNTS_TTL = 300.0  # 候选知识和负责人表都没变时，同一个人的数字最多用这么久（人员停用、工单换群这类不算进版本的最晚这么久跟上）。
# 页面一分钟数一次，设 60 秒等于从不命中；12-17、12-18 工作时间约七成的分钟里版本没变
_counts_lock = threading.Lock()
_counts_cache: dict[tuple, tuple[tuple, float, CandidateCounts]] = {}


def _counts_version(session: Session, bi_inbox: bool = False) -> tuple:
    """会改变数字的几张表：候选知识（新增、改状态、转人都会更新 updated_at）、群负责人、产品线负责人。一条查询。"""
    K = KnowledgeCandidate
    parts = [select(func.count(K.id)), select(func.max(K.updated_at))]
    if bi_inbox:
        # 产品归属更正会改变 BI 待办。只看待审候选关联的建议，避免无关会话让缓存失效。
        parts.append(select(func.max(Suggestion.updated_at)).select_from(K)
                     .join(Suggestion, K.suggestion_id == Suggestion.id).where(K.status == C.PENDING))
    for model in (GroupOwner, GroupLineOwner):
        parts += [select(func.count()).select_from(model), select(func.max(model.updated_at))]
    return tuple(session.execute(select(*(p.scalar_subquery() for p in parts))).one())


@router.get("/candidates/counts", response_model=CandidateCounts)
def counts(staff: Staff = Depends(current_staff), session: Session = Depends(get_session),
           review_scope: Literal["all", "inbox"] = "all") -> CandidateCounts:
    """只数这个人能看的。pending：分给我审核的（管理员另算没人负责的群）。

    只取数数要用的几列：页面每 30 秒数一次，整行带着问答、客户原话、AI 原建议，12-07 每分钟搬 12MB。
    每个开着的页面都定时来数，每次要把两千条候选知识逐条判断一遍（12-18 一次 0.25–0.3 秒 CPU）：
    候选知识和负责人都没变时，同一个人直接用上次数的（最多 COUNTS_TTL 秒）。"""
    bi_inbox = _bi_inbox(staff, review_scope)
    key = (staff.id, staff.role, staff.name, bi_inbox)
    version = _counts_version(session, bi_inbox)
    hit = _counts_cache.get(key)
    if hit is not None and hit[0] == version and monotonic() - hit[1] < COUNTS_TTL:
        return hit[2].model_copy(deep=True)
    with _counts_lock:  # 同时来的几个请求只数一次
        hit = _counts_cache.get(key)
        if hit is not None and hit[0] == version and monotonic() - hit[1] < COUNTS_TTL:
            return hit[2].model_copy(deep=True)
        out = _count(session, staff, bi_inbox)
        _counts_cache[key] = (version, monotonic(), out)
        return out.model_copy(deep=True)


def _count(session: Session, staff: Staff, bi_inbox: bool = False) -> CandidateCounts:
    K = KnowledgeCandidate
    rows = session.scalars(select(K).options(load_only(K.id, K.suggestion_id, K.ticket_id, K.status, K.author,
                                                       K.auto_state, K.branch, K.review_assignee_id, K.created_at)))
    # 来源群一次连表查齐：不把两千个建议编号拼进 IN 里（光拼语句、转编号就 0.3 秒）
    where = {sid: (ch, gid, mid) for sid, ch, gid, mid in session.execute(
        select(Suggestion.id, Message.channel, Message.group_id, Message.id)
        .join(K, K.suggestion_id == Suggestion.id).join(Message, Message.id == Suggestion.message_id))}
    seen, _, _ = _visible(session, staff, list(rows), where)
    by_status = dict(Counter(c.status.value for c, _ in seen))
    # 早期版本等回复的人确认的；分级审核后观察中的不用谁确认
    mine = sum(c.status == C.PROPOSED and c.author == staff.name and c.auto_state is None for c, _ in seen)
    pending_rows = (_bi_pending(session, staff, seen) if bi_inbox else
                    [(c, who) for c, who in seen if c.status == C.PENDING and knowledge_owners.is_mine(staff, who)])
    dates = [utc(c.created_at) for c, _ in pending_rows]
    direct = sum(who is not None for _, who in pending_rows) if bi_inbox else None
    pending, oldest = len(dates), min(dates, default=None)
    overdue = pending > 20 or (oldest is not None and oldest < datetime.now(timezone.utc) - timedelta(hours=48))
    auto = sum(c.status == C.APPROVED and c.auto_state == "auto" for c, _ in seen)
    return CandidateCounts(mine=mine, pending=pending, by_status=by_status, bi_direct=direct,
                           bi_unassigned=len(dates) - direct if direct is not None else None, observing=by_status.get("proposed", 0),
                           auto=auto, pending_oldest_at=oldest, pending_overdue=overdue)


@router.post("/candidates/{candidate_id}/confirm", response_model=CandidateOut)
def confirm(candidate_id: uuid.UUID, body: CandidateEdit, staff: Staff = Depends(current_staff),
            session: Session = Depends(get_session)) -> CandidateOut:
    """加入候选知识（可以先改问答内容），等其他技术支持审核。AI 判断不收录、或之前选了不用的，也可以改为收录。

    观察中（等自动收录）的：保存修改，照旧等客户反应后自动收录；改了问答内容的先按改后的内容重新检查一遍
    （敏感信息、只适用这个客户等），之前那次检查只看过改前的内容。"""
    cand = _get(session, candidate_id)
    _check(session, cand, staff)
    _need(cand, C.PROPOSED, C.NOT_GENERAL, C.DECLINED)
    changed = _edit(cand, body, staff.name)
    now = datetime.now(timezone.utc)
    if cand.status == C.PROPOSED and cand.auto_state in ("observing", "unchecked"):
        cand.confirmed_by, cand.confirmed_at = staff.name, now
        if changed:
            cand.auto_state, cand.auto_due_at = "unchecked", None  # 定时检查时按改后的内容重新过一遍
    else:
        cand.status, cand.confirmed_by, cand.confirmed_at = C.PENDING, staff.name, now
        if settings.auto_review_enabled:
            cand.auto_state, cand.auto_flags, cand.auto_due_at = "manual", None, None
    session.commit()
    return _out(session, cand)


@router.post("/candidates/{candidate_id}/decline", response_model=CandidateOut)
def decline(candidate_id: uuid.UUID, staff: Staff = Depends(current_staff),
            session: Session = Depends(get_session)) -> CandidateOut:
    """不用沉淀：回复的人觉得不用，或观察中的（等自动收录）有同事觉得不该收。"""
    cand = _get(session, candidate_id)
    _check(session, cand, staff)
    _need(cand, C.PROPOSED)
    cand.status, cand.confirmed_by, cand.confirmed_at = C.DECLINED, staff.name, datetime.now(timezone.utc)
    cand.auto_due_at = None
    session.commit()
    return _out(session, cand)


def _reindex(candidate_id: uuid.UUID) -> None:
    """审核通过后存向量（之后同类问题生成建议时就能用上），停用后删掉。"""
    from app import db

    with db.SessionLocal() as session:
        cand = session.get(KnowledgeCandidate, candidate_id)
        if cand is None:
            return
        try:
            similar.index_knowledge(session, cand)
            session.commit()
        except EmbeddingError as exc:
            session.rollback()
            log.warning("工作台知识存向量失败 candidate=%s：%s（下次启动时补存）", candidate_id, exc)


@router.post("/candidates/{candidate_id}/approve", response_model=CandidateOut)
def approve(candidate_id: uuid.UUID, body: CandidateEdit, staff: Staff = Depends(current_staff),
            session: Session = Depends(get_session)) -> CandidateOut:
    """审核通过：工作台之后生成建议时会用；有数和通用的写入售后数字人（BI 纠错卡），知数、数据中台暂时只在工作台用。"""
    cand = _get(session, candidate_id)
    _need(cand, C.PENDING)
    _check(session, cand, staff, review=True)
    _edit(cand, body, staff.name)
    cand.status, cand.reviewer, cand.reviewed_at = C.APPROVED, staff.name, datetime.now(timezone.utc)
    cand.review_note = (body.note or "").strip() or None
    cand.card_id = cards.card_id_for(cand)
    session.commit()
    worker.submit(_reindex, cand.id)
    return _out(session, cand)


@router.post("/candidates/{candidate_id}/reject", response_model=CandidateOut)
def reject(candidate_id: uuid.UUID, body: CandidateEdit, staff: Staff = Depends(current_staff),
           session: Session = Depends(get_session)) -> CandidateOut:
    cand = _get(session, candidate_id)
    _need(cand, C.PENDING)
    _check(session, cand, staff, review=True)
    cand.status, cand.reviewer, cand.reviewed_at = C.REJECTED, staff.name, datetime.now(timezone.utc)
    cand.review_note = (body.note or "").strip() or None
    session.commit()
    return _out(session, cand)


def _tell_reviewer(email: str, title: str, body: str) -> None:
    """泡泡私聊提醒被转到的人（后台发，发不出去只记日志，不挡转人）。"""
    from app import popo

    url = f"{settings.site_url.rstrip('/')}/#knowledge"
    try:
        popo.send(receiver=email, title=title, body=body, footer="工作台知识库", plain=f"{title}\n{body}\n{url}",
                  last=title, url=url, link_text="打开知识库", prefix="knowledge")
    except Exception as exc:  # noqa: BLE001
        log.warning("转审核提醒没发出去：%s", exc)


@router.post("/candidates/{candidate_id}/assign", response_model=CandidateOut)
def assign_reviewer(candidate_id: uuid.UUID, body: ReviewAssignIn, staff: Staff = Depends(current_staff),
                    session: Session = Depends(get_session)) -> CandidateOut:
    """转给别人审：现在分给谁（或管理员）可以转给任一在用的技术支持，对方泡泡收到提醒。"""
    cand = _get(session, candidate_id)
    _need(cand, C.PENDING)
    _check(session, cand, staff, review=True)
    target = session.get(Staff, body.staff_id)
    if target is None or not target.can_own:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "只能转给在用的技术支持")
    owners = knowledge_owners.Owners.load(session)
    who, _ = _responsible(owners, cand, _where(session, [cand]).get(cand.suggestion_id))
    if who is not None and who.id == target.id:
        raise HTTPException(status.HTTP_409_CONFLICT, f"这条已经分给{target.name}审核了")
    cand.review_assignee_id, cand.review_assigned_by = target.id, staff.name
    cand.review_assigned_at = datetime.now(timezone.utc)
    session.commit()
    email = (target.email or (target.sso_account.email if target.sso_account else None) or "").strip()
    if email and target.id != staff.id:
        title = f"{staff.name} 转给你一条知识审核"
        text = (f"问题：{cand.question[:200]}\n来源：{cand.author or '技术支持'} 回复 · {cand.group_name or '客户群'}\n"
                "到工作台「知识库 · 待人工审核」里看。")
        worker.submit(_tell_reviewer, email, title, text)
    elif not email:
        log.info("转审核：%s 没登记邮箱，没发泡泡提醒", target.name)
    return _out(session, cand)


@router.post("/candidates/{candidate_id}/retire", response_model=CandidateOut)
def retire(candidate_id: uuid.UUID, body: CandidateEdit, staff: Staff = Depends(current_staff),
           session: Session = Depends(get_session)) -> CandidateOut:
    """停用审核通过的知识（答案过时或有误）：工作台不再用，售后数字人里的卡同步为停用。"""
    cand = _get(session, candidate_id)
    _check(session, cand, staff, review=True)
    _need(cand, C.APPROVED)
    cand.status, cand.updated_by = C.RETIRED, staff.name
    cand.review_note = (body.note or "").strip() or cand.review_note
    session.commit()
    worker.submit(_reindex, cand.id)
    return _out(session, cand)


# ---------- 待补知识 ----------


def _gap_state(sug: Suggestion) -> str:
    cand = sug.candidate
    if cand is not None and cand.status == C.APPROVED:
        return "filled"
    if sug.status == SuggestionStatus.DISMISSED or (cand is not None and cand.status in (C.NOT_GENERAL, C.DECLINED)):
        return "skipped"
    return "todo"


def _gap(sug: Suggestion, message: Message, texts: dict[uuid.UUID, str], state: str) -> GapOut:
    ids = [uuid.UUID(v) for v in (sug.covers or [str(message.id)])]
    knowledge = sug.knowledge or []
    return GapOut(
        suggestion_id=sug.id, message_id=message.id, channel=message.channel, group_id=message.group_id,
        group_name=message.group_name,
        customer_text="\n".join(texts[i] for i in ids if i in texts) or message.content,
        question=sug.question, ai_suggestion=sug.content, can_answer=sug.can_answer, ai_reason=sug.reason,
        reply_kind=sug.reply_kind, same_meaning=sug.same_meaning, unused_reason=sug.unused_reason,
        short_reply=sug.short_reply, confidence=sug.confidence,
        knowledge_found=len(knowledge), knowledge_cited=sum(bool(k.get("cited")) for k in knowledge),
        knowledge_problem=sug.knowledge_error or sug.knowledge_note,
        status=sug.status, final_content=sug.final_content, handled_by=sug.handled_by, note=sug.note,
        missed=sug.missed, missed_by=sug.missed_by, missed_at=sug.missed_at,
        candidate=CandidateBrief.model_validate(sug.candidate) if sug.candidate else None, state=state,
    )


_HEDGED = re.compile(r"确认|核实|稍后回复|稍后答复|跟进|反馈给|请同事|我这边看下|查一下|稍等|排查一下")


def _weekly(sug: Suggestion, kind: str) -> bool:
    if kind == "all":
        return True
    if not Reply(sug).answer_ai:
        return False
    if kind == "hedged":
        text = plain_text(sug.final_content)
        return 0 < len(text) <= 80 and (sug.can_answer is False or bool(_HEDGED.search(sug.content or "")))
    return (sug.can_answer is True and sug.confidence == "high" and not sug.same_meaning
            and sug.adoption in (reflow.MAJOR, reflow.UNUSED) and any(k.get("cited") for k in sug.knowledge or []))


def _gap_owner(owners, sug, msg):
    return owners.responsible(msg.channel, msg.group_id, knowledge_owners.line_of_products(sug.products))


@router.get("/gaps", response_model=GapsOut)
def list_gaps(
    view: Literal["todo", "filled", "skipped", "all"] = "todo",
    kind: Literal["all", "hedged", "regret"] = "all",
    days: int | None = Query(None, ge=1),
    limit: int | None = Query(None, ge=1, le=500),
    staff: Staff = Depends(current_staff),
    session: Session = Depends(get_session),
) -> GapsOut:
    """AI 没答上的问题，最近的在前。整理成的知识审核通过算已补上；个案、无需回复的算不用补。

    和候选知识一样按群分：管理员看全部，其他人看来源群（按问题所属产品线）分给自己的，和自己经手的。"""
    limit = limit or (10 if kind == "regret" else 100)
    stmt = (select(Suggestion, Message).join(Message, Message.id == Suggestion.message_id)
            .where(Suggestion.missed.is_not(None), Suggestion.status != SuggestionStatus.MERGED)
            .order_by(Suggestion.missed_at.desc(), Suggestion.id))
    now = datetime.now(timezone.utc)
    if days is not None and days < now.toordinal():
        stmt = stmt.where(Suggestion.missed_at >= now - timedelta(days=days))
    if kind != "all":
        stmt = stmt.where(Suggestion.status.in_((SuggestionStatus.ADOPTED, SuggestionStatus.EDITED)),
                          Message.recalled_at.is_(None))
    owners = knowledge_owners.Owners.load(session)
    rows = [(sug, msg) for sug, msg in session.execute(stmt) if _weekly(sug, kind) and (
        knowledge_owners.can_see(staff, _gap_owner(owners, sug, msg), None) or staff.name in (sug.handled_by, sug.missed_by))]
    states = [(sug, msg, _gap_state(sug)) for sug, msg in rows]
    counts = {k: sum(st == k for *_, st in states) for k in ("todo", "filled", "skipped")}
    picked = [(s, m, st) for s, m, st in states if view == "all" or st == view][:limit]
    ids = {uuid.UUID(v) for s, m, _ in picked for v in (s.covers or [])}
    texts = {i: c for i, c in session.execute(select(Message.id, Message.content).where(Message.id.in_(ids)))} if ids else {}
    return GapsOut(items=[_gap(s, m, texts, st) for s, m, st in picked], counts=counts)


@router.post("/gaps/{suggestion_id}/harvest", response_model=GapOut)
def harvest(suggestion_id: uuid.UUID, staff: Staff = Depends(current_staff),
            session: Session = Depends(get_session)) -> GapOut:
    """负责人一键送审。能看到自己经手的待补项，不代表能替产品线决定送审。"""
    sug = session.get(Suggestion, suggestion_id, with_for_update=True)
    if not sug or not sug.missed or sug.status == SuggestionStatus.MERGED:
        raise HTTPException(404, "待补知识不存在")
    msg = session.get(Message, sug.message_id)
    if not knowledge_owners.can_see(staff, _gap_owner(knowledge_owners.Owners.load(session), sug, msg), None):
        raise HTTPException(403, "只有管理员或这条知识的负责人能送审")
    cand = session.scalar(select(KnowledgeCandidate).where(KnowledgeCandidate.suggestion_id == suggestion_id)
                          .with_for_update().execution_options(populate_existing=True))
    if cand and cand.status not in (C.NOT_GENERAL, C.DECLINED):
        raise HTTPException(409, "已经在知识库流程里")
    if not Reply(sug).answer or not (sug.final_content or "").strip() or msg.recalled_at:
        raise HTTPException(409, "还没有可收录的实质答复")
    original = reflow._round_original(session, sug, msg)
    if cand is None:
        cand = KnowledgeCandidate(suggestion_id=sug.id, branch=similar.branch_of(sug.products) or "通用")
        session.add(cand)
    cand.customer_question, cand.customer_reply = original, sug.final_content
    cand.ai_suggestion, cand.group_name, cand.author = sug.content, msg.group_name, sug.handled_by
    cand.question = (cand.question or "").strip() or sug.question or original
    cand.answer = (cand.answer or "").strip() or sug.final_content
    cand.title = cand.question[:40]
    cand.status, cand.confirmed_by, cand.confirmed_at = C.PENDING, staff.name, datetime.now(timezone.utc)
    if settings.auto_review_enabled:
        cand.auto_state, cand.auto_flags, cand.auto_due_at = "manual", None, None
    session.commit()
    session.expire(sug, ["candidate"])  # 关系只读，新建的要从库里重读
    return _gap(sug, msg, {msg.id: original}, _gap_state(sug))


# ---------- 写入售后数字人：后台每天自己同步（app/cards_sync.py）；这两个接口留给别处的同步脚本，凭 CARDS_SYNC_TOKEN 访问（不用登录） ----------


def sync_token(authorization: str | None = Header(default=None)) -> None:
    expected = settings.cards_sync_token
    if not expected:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "没有配置 CARDS_SYNC_TOKEN，不能同步纠错卡")
    if not hmac.compare_digest(authorization or "", f"Bearer {expected}"):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "同步口令不对")


sync_router = APIRouter(prefix="/api/digital-human", dependencies=[Depends(sync_token)])


@sync_router.get("/cards", response_model=CardsOut)
def digital_human_cards(session: Session = Depends(get_session)) -> CardsOut:
    """要放进售后数字人卡库的 BI 纠错卡。"""
    found, unsynced = cards.library(session)
    return CardsOut(cards=found, unsynced=unsynced)


@sync_router.post("/cards/synced", response_model=CardsOut)
def cards_synced(body: CardsSyncedIn, session: Session = Depends(get_session)) -> CardsOut:
    """同步脚本把卡片写进卡库后回报：记下版本，之后不再重复写。"""
    cards.mark_synced(session, body.version, body.card_ids)
    return digital_human_cards(session)
