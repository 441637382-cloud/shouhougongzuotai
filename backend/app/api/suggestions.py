"""工作台收件箱与 AI 建议处理：采纳、修改后采纳、忽略、重新生成。"""

import uuid
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import AwareDatetime, BaseModel, ConfigDict
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app import mentions, routing, send_queue
from app.ai import converge, duty, followup, latency, reflow, worker
from app.ai.reply_kind import ACK_KINDS, kind_of
from app.auth import current_staff
from app.db import get_session
from app.models import OPEN_SUGGESTION, Channel, Message, Staff, Suggestion, SuggestionStatus
from app.schemas import AdoptIn, AdoptOut, HandleIn, InboxItem, MessageOut, ProductIn, SuggestionOut, UnusedReasonIn

router = APIRouter(prefix="/api", dependencies=[Depends(current_staff)])

S = SuggestionStatus
VIEWS: dict[str, list[SuggestionStatus] | None] = {
    "todo": [S.GENERATING, S.READY, S.FAILED],
    "done": [S.ADOPTED, S.EDITED, S.DISMISSED, S.CLOSED, S.ANSWERED],
    "all": None,
}
OPEN = OPEN_SUGGESTION
# 还能回复的：随会话结束的、我方回话时一并算已回复的消息，之后补上回复，也记为已回复
REPLYABLE = OPEN | {S.CLOSED, S.MERGED, S.ANSWERED}


@router.get("/inbox", response_model=list[InboxItem])
def inbox(
    view: Literal["todo", "done", "all"] = "todo",
    channel: Channel | None = None,
    group_id: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    staff: Staff = Depends(current_staff),
    session: Session = Depends(get_session),
) -> list[InboxItem]:
    """待处理的客户消息及其 AI 建议。view=all 时包含员工发言等没有建议的消息。

    自动发送还没成功的（排队、发送中、失败、取消）也算待处理，直到发出或标记为手动发送。
    """
    send_queue.expire_stale_if_due(session)
    stmt = select(Message, Suggestion).outerjoin(Suggestion, Suggestion.message_id == Message.id)
    statuses = VIEWS[view]
    pending_send = Suggestion.send_status.in_(send_queue.PENDING)
    if view == "todo":
        stmt = stmt.where(or_(Suggestion.status.in_(statuses), pending_send))
    elif view == "done":
        stmt = stmt.where(Suggestion.status.in_(statuses), or_(Suggestion.send_status.is_(None), ~pending_send))
    elif statuses is not None:
        stmt = stmt.where(Suggestion.status.in_(statuses))
    if channel:
        stmt = stmt.where(Message.channel == channel)
    if group_id:
        stmt = stmt.where(Message.group_id == group_id)
    scope = routing.message_scope(routing.visible(session, staff))
    if scope is not None:
        stmt = stmt.where(scope)
    stmt = stmt.order_by(Message.sent_at.desc()).limit(limit)
    return [
        InboxItem(message=MessageOut.model_validate(m), suggestion=SuggestionOut.model_validate(s) if s else None)
        for m, s in session.execute(stmt)
    ]


class VisibleIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    suggestion_id: uuid.UUID
    updated_at: AwareDatetime
    visible_at: AwareDatetime
    surface: Literal["desktop", "mobile"]


@router.post("/suggestions/visible", status_code=204)
def visible(body: VisibleIn, staff: Staff = Depends(current_staff), session: Session = Depends(get_session)) -> None:
    """前台实际展示后报告。与会话读取同范围，不锁行、不写业务状态。"""
    row = session.execute(select(Message.channel, Message.group_id, Message.id, Suggestion.updated_at,
                                 Suggestion.status, Suggestion.content.is_not(None))
                          .join(Suggestion, Suggestion.message_id == Message.id)
                          .where(Suggestion.id == body.suggestion_id)).one_or_none()
    if row is None:
        raise HTTPException(404, "建议不存在")
    channel, group_id, mid, updated, state, has_content = row
    routing.ensure_access(session, staff, channel, group_id)
    if has_content and state not in (S.GENERATING, S.FAILED, S.MERGED) and (
            latency.micros(updated) == latency.micros(body.updated_at)):
        latency.event("visible", mid, version=latency.micros(updated),
                      browser=latency.micros(body.visible_at), surface=body.surface)


def _get(session: Session, suggestion_id: uuid.UUID, staff: Staff) -> Suggestion:
    # 行锁：两人同时处理同一条建议时，后到的请求会看到已处理状态并返回 409
    sug = session.get(Suggestion, suggestion_id, with_for_update=True)
    if sug is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "建议不存在")
    msg = session.get(Message, sug.message_id)
    routing.ensure_access(session, staff, msg.channel, msg.group_id)
    return sug


def _ensure_open(sug: Suggestion, allowed: set[SuggestionStatus] = OPEN) -> None:
    if sug.status not in allowed:
        raise HTTPException(status.HTTP_409_CONFLICT, f"该建议已处理（{sug.status.value}）")


def _mark(sug: Suggestion, new_status: SuggestionStatus, staff: Staff) -> None:
    sug.status, sug.handled_by, sug.handled_at = new_status, staff.name, datetime.now(timezone.utc)


def record_reply(session: Session, sug: Suggestion, staff: Staff, content: str, plain: str, via_chat: bool) -> bool:
    """两个发送入口共用。已接住的可以接着答，再接一句不算换了处理人。"""
    if followup.awaiting(sug):
        if kind_of(plain) in ACK_KINDS:
            sug.ack_content, sug.acked_at = content, datetime.now(timezone.utc)
            return False
    else:
        _ensure_open(sug, REPLYABLE)
    # 原样发全文或原样发 AI 的一句话版本，都算原样采纳
    exact = plain in {(sug.content or "").strip(), (sug.short_reply or "").strip()} - {""}
    _mark(sug, S.ADOPTED if exact else S.EDITED, staff)
    duty.mark_side(session, sug, staff, "reply")
    sug.final_content = content
    reflow.record(session, sug, plain, via_chat)
    return True


@router.post("/suggestions/{suggestion_id}/unused-reason", response_model=SuggestionOut)
def unused_reason(suggestion_id: uuid.UUID, body: UnusedReasonIn, staff: Staff = Depends(current_staff),
                  session: Session = Depends(get_session)) -> Suggestion:
    sug = _get(session, suggestion_id, staff)
    if (sug.status not in (S.ADOPTED, S.EDITED) or sug.reply_kind != "answer"
            or sug.adoption not in (reflow.MAJOR, reflow.UNUSED)):
        raise HTTPException(status.HTTP_409_CONFLICT, "只能给已发出实质答复且大改或未用的建议记原因")
    sug.unused_reason = body.reason
    sug.unused_reason_by = staff.name if body.reason else None
    session.commit()
    return sug


@router.post("/suggestions/{suggestion_id}/adopt", response_model=AdoptOut)
def adopt(suggestion_id: uuid.UUID, body: AdoptIn, staff: Staff = Depends(current_staff),
          session: Session = Depends(get_session)) -> AdoptOut:
    """采纳建议。传入 content 且与 AI 建议不同时记为「修改后采纳」。

    send=true 时交给电脑端发送程序自动发到群里（不满足条件时返回 409 和原因，建议保持未处理）；
    否则由技术支持复制后在客户端手动发送。
    """
    sug = _get(session, suggestion_id, staff)
    content = mentions.clean(body.content if body.content is not None else sug.content or "")
    if not content:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "回复内容为空")
    message = session.get(Message, sug.message_id)
    try:
        at = mentions.check(message.channel, content, body.mentions)
    except mentions.MentionError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    plain = mentions.without_mentions(content, [m.name for m in body.mentions])  # 自动加上的「@客户」不算改动
    changed = record_reply(session, sug, staff, content, plain, body.via_chat)
    if changed and not body.send:
        sug.delivery = "manual"
        sug.send_status = sug.send_agent = sug.send_error = sug.sent_at = None
    detail = "请复制后在客户端发送"
    if body.send:
        try:
            task = send_queue.enqueue(session, message.channel, message.group_id, content, [], staff.name, sug, at, staff=staff, agent_id=body.agent_id)
        except send_queue.SendRejected as exc:
            session.rollback()
            raise HTTPException(status.HTTP_409_CONFLICT, send_queue.rejection_detail(exc)) from exc
        detail = "已加入发送队列"
    session.commit()
    if body.send:
        send_queue.kick(task)
    else:
        worker.submit(reflow.after_reply, sug.id)
    return AdoptOut(suggestion=SuggestionOut.model_validate(sug), delivery=sug.delivery if body.send else "manual", detail=detail)


@router.post("/suggestions/{suggestion_id}/dismiss", response_model=SuggestionOut)
def dismiss(suggestion_id: uuid.UUID, body: HandleIn, staff: Staff = Depends(current_staff),
            session: Session = Depends(get_session)) -> Suggestion:
    """忽略：这条消息无需回复（如“好的”“谢谢”）或已在群里回复过。"""
    sug = _get(session, suggestion_id, staff)
    _ensure_open(sug)
    duty.mark_side(session, sug, staff, "skip")
    _mark(sug, S.DISMISSED, staff)
    sug.note = body.note
    session.commit()
    return sug


@router.post("/suggestions/{suggestion_id}/waive", response_model=SuggestionOut)
def waive(suggestion_id: uuid.UUID, staff: Staff = Depends(current_staff),
          session: Session = Depends(get_session)) -> Suggestion:
    """已接住、等正式答复的这一轮不用再答复了（客户说好了、自己解决了，泡泡 #83）。
    只是不再等：这一轮已发的接住、采纳记录都不改，统计里照旧是接住，不算答复也不算没答上。"""
    sug = _get(session, suggestion_id, staff)
    if not followup.awaiting(sug):
        raise HTTPException(status.HTTP_409_CONFLICT, "这一轮已经不在等正式答复了")
    sug.waived_at, sug.waived_by = datetime.now(timezone.utc), staff.name
    session.commit()
    return sug


@router.post("/suggestions/{suggestion_id}/side-done", response_model=SuggestionOut)
def side_done(suggestion_id: uuid.UUID, staff: Staff = Depends(current_staff),
              session: Session = Depends(get_session)) -> Suggestion:
    sug = _get(session, suggestion_id, staff)
    msg = session.get(Message, sug.message_id)
    conv = routing.current(session, msg.channel, msg.group_id)
    row = routing.handler_for(conv, staff.id)
    if not row:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "只有正在处理会话的人可以操作")
    if not duty.mark_side(session, sug, staff, "skip", row=row):
        raise HTTPException(status.HTTP_409_CONFLICT, "这条建议不需要两边分别处理")
    session.commit()
    return sug


@router.post("/suggestions/{suggestion_id}/regenerate", response_model=SuggestionOut)
def regenerate(suggestion_id: uuid.UUID, staff: Staff = Depends(current_staff),
               session: Session = Depends(get_session)) -> Suggestion:
    sug = _get(session, suggestion_id, staff)
    if sug.status not in (S.READY, S.FAILED) and not followup.awaiting(sug):
        raise HTTPException(status.HTTP_409_CONFLICT, f"当前状态不能重新生成（{sug.status.value}）")
    session.rollback()  # 释放行锁，重新生成时用独立会话更新状态
    worker.regenerate(sug.message_id)
    session.refresh(sug)
    return sug


@router.post("/suggestions/{suggestion_id}/product", response_model=SuggestionOut)
def change_product(suggestion_id: uuid.UUID, body: ProductIn, staff: Staff = Depends(current_staff),
                   session: Session = Depends(get_session)) -> Suggestion:
    """技术支持改这条建议查知识的产品（AI 判断错了时），按新产品重新生成；第一次改之前的判断留作评测。"""
    sug = _get(session, suggestion_id, staff)
    if sug.status not in (S.READY, S.FAILED) and not followup.awaiting(sug):
        raise HTTPException(status.HTTP_409_CONFLICT, f"当前状态不能改（{sug.status.value}）")
    codes = [c for c in ("bi", "zs", "ed") if c in body.products]
    if sug.product_original is None and sug.products:
        sug.product_original = {"products": sug.products, "source": sug.product_source, "reason": sug.product_reason}
    sug.product_override, sug.product_corrected_by = codes, staff.name
    session.commit()
    worker.regenerate(sug.message_id)
    session.refresh(sug)
    return sug


@router.post("/suggestions/{suggestion_id}/reopen", response_model=SuggestionOut)
def reopen(suggestion_id: uuid.UUID, staff: Staff = Depends(current_staff),
           session: Session = Depends(get_session)) -> Suggestion:
    """把「无需回复」「已一并回复」「AI 并到最新一条」改回待回复（AI 判断错了、群里回的话没答到这条，或技术支持点错了）。"""
    sug = _get(session, suggestion_id, staff)
    folded = sug.status == S.MERGED and bool(sug.fold_note)
    if sug.status not in (S.DISMISSED, S.ANSWERED) and not folded:
        raise HTTPException(status.HTTP_409_CONFLICT, f"只有标为无需回复、已一并回复、AI 并过去的才能改回（{sug.status.value}）")
    if folded:
        converge.unfold(session, sug)
    sug.status = S.READY if sug.content else S.FAILED
    if not sug.content:
        sug.error = "AI 没有写回复，可以重新生成"
    sug.auto_dismissed, sug.reopened_by = False, staff.name
    sug.handled_by = sug.handled_at = sug.note = None
    sug.reply_kind = sug.ack_content = sug.acked_at = sug.acked_by = None
    session.commit()
    return sug
