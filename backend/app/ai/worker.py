"""后台生成回复建议：入库后立即返回，建议在线程池里生成。"""

import logging
import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select, text, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app import db, rowlock
from app.ai import converge, followup, latency, usage
from app.config import settings
from app.models import Attachment, Channel, Message, Suggestion, SuggestionStatus

log = logging.getLogger(__name__)

_executor: ThreadPoolExecutor | None = None


def _get_executor() -> ThreadPoolExecutor:
    global _executor
    if _executor is None:
        _executor = ThreadPoolExecutor(max_workers=settings.ai_workers, thread_name_prefix="suggest")
    return _executor


def submit(fn, *args) -> None:
    """测试中会被替换为同步执行。"""
    _get_executor().submit(fn, *args)


def schedule(delay: float, fn, *args) -> None:
    if delay <= 0:
        submit(fn, *args)
    else:
        timer = threading.Timer(delay, submit, args=(fn, *args))
        timer.daemon = True
        timer.start()


def enqueue(message_id: uuid.UUID, wait: float | None = None, duty_pending: bool = False, *, probe: bool = False) -> None:
    """首次分派只建新建议，回调重试不能重置已有建议。"""
    if not settings.ai_suggest_enabled:
        return
    with db.SessionLocal() as session:
        sug = Suggestion(message_id=message_id, duty="pending" if duty_pending else None)
        session.add(sug)
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
            # 同一消息只允许一条建议，先写入的回调负责排队。
            if session.scalar(select(Suggestion.id).where(Suggestion.message_id == message_id)) is None:
                raise
            return
    delay = settings.ai_round_wait_seconds if wait is None else wait
    if probe:
        schedule(delay, run, message_id, delay)
    else:
        schedule(delay, run, message_id)


def regenerate(message_id: uuid.UUID) -> None:
    """同事要求重新生成，或附件识别有了新结果，才重置已有建议。"""
    if not settings.ai_suggest_enabled:
        return
    with db.SessionLocal() as session:
        sug = session.scalar(select(Suggestion).where(Suggestion.message_id == message_id).with_for_update())
        if sug is None:
            return
        if followup.awaiting(sug):
            # 已经接住，不把它放回待回复；清空旧稿让 run 认得出要补写的这轮。
            sug.content = sug.short_reply = None
        elif sug.status in ACTIVE or (sug.status == SuggestionStatus.DISMISSED and not sug.handled_by):
            sug.status = SuggestionStatus.GENERATING
        else:
            return  # 释放接口的锁后，可能已经有人正式回复了
        sug.error = None
        session.commit()
    schedule(0, run, message_id)


def resume_pending() -> int:
    """后台启动时调用：重启前还在生成中的建议（生成任务随进程丢了）重新排队，返回排队条数。

    太久以前的消息不再生成（和入库时的规则一样），标为生成失败，工作台上可以点「重新生成」。
    """
    from app.ingest import _is_recent

    if not settings.ai_suggest_enabled:
        return 0
    with db.SessionLocal() as session:
        stuck = session.scalars(select(Suggestion).where(Suggestion.status == SuggestionStatus.GENERATING)).all()
        again = []
        for sug in stuck:
            message = session.get(Message, sug.message_id)
            if message is not None and _is_recent(message):
                again.append(message.id)
            else:
                sug.status, sug.error = SuggestionStatus.FAILED, "生成时后台重启了，可以点「重新生成」"
        session.commit()
    for message_id in again:
        schedule(0, run, message_id)
    if stuck:
        log.info("重启前没生成完的建议 %d 条，重新生成 %d 条", len(stuck), len(again))
    return len(again)


def _resume_previous(session, message: Message) -> None:
    """被人工处理的任务不能接管前面的消息，唤醒窗口内最新的待生成消息。"""
    from app.ai.suggest import _key, round_messages

    if settings.ai_round_window_minutes <= 0:
        return
    candidates = round_messages(session, message)
    ids = [m.id for m in candidates if _key(m) < _key(message)]
    generating = set(session.scalars(select(Suggestion.message_id).where(
        Suggestion.message_id.in_(ids), Suggestion.status == SuggestionStatus.GENERATING)))
    previous = next((m.id for m in reversed(candidates) if m.id in generating), None)
    if previous:
        # 测试时 schedule 立即执行；生产中也应先释放现有会话和锁。
        session.rollback()
        session.close()
        schedule(0, run, previous)


def _write_draft(sug: Suggestion, result) -> None:
    draft = result.draft
    sug.content, sug.can_answer = draft.reply, draft.can_answer
    sug.confidence, sug.reason, sug.model = draft.confidence, draft.reason, result.model
    sug.ticket_hint = draft.ticket_reason.strip() if not draft.can_answer else ""
    sug.knowledge = [k.to_record() for k in result.knowledge]
    sug.knowledge_error, sug.knowledge_note = result.knowledge_error, result.knowledge_note
    sug.profile = result.profile
    if result.product is not None:
        sug.products, sug.product_source = result.product.codes, result.product.source
        sug.product_reason = result.product.reason
    sug.short_reply = draft.short_reply.strip() or None
    sug.images = result.images or None
    sug.needs_reply = draft.needs_reply


def _superseded(message: Message) -> bool:
    try:
        return _can_yield(message)
    except SQLAlchemyError:
        # 可选的复查失败时继续原流程，提交前仍有状态和行锁保护。
        log.warning("建议合并复查不可用，继续原生成流程")
        return False


def _can_yield(message: Message) -> bool:
    """执行耗时步骤后用新事务复查。只有新任务确实能合并本条时才让出。"""
    from app.ai.suggest import _key, round_messages
    from app.channels import ADAPTERS

    with db.SessionLocal() as check:
        newer = check.scalars(select(Message).join(Suggestion, Suggestion.message_id == Message.id).where(
            Message.channel == message.channel, Message.group_id == message.group_id,
            Message.sent_at >= message.sent_at, Message.recalled_at.is_(None),
            Message.sent_at <= message.sent_at + timedelta(minutes=settings.ai_round_window_minutes),
            Suggestion.status == SuggestionStatus.GENERATING)).all()
        return any(_key(m) > _key(message) and ADAPTERS[m.channel].is_customer(m)
                   and any(old.id == message.id for old in round_messages(check, m))
                   for m in newer)


def fast_round(channel, group_id):
    return (settings.ai_fast_wecom_rounds and channel == Channel.WECOM
            and group_id in settings.ai_fast_wecom_groups and settings.ai_round_window_minutes > 0
            and (db.engine.dialect.name == "mysql" or db.engine.url.database == ":memory:"))


# 每进程最多两条附加锁连接，常驻池过半则让出，避免把正常会话挤到溢出池。
_lock_slots = threading.BoundedSemaphore(2)
_retry_guard = threading.Lock()
_retry_pending: set[uuid.UUID] = set()


_RETRY_LIMIT = 4


def _stop_retry(message_id):
    # 不把另一进程还在生成的任务改失败；终态和人工已处理的任务不重放。
    with db.SessionLocal() as session:
        sug = session.scalar(select(Suggestion).where(Suggestion.message_id == message_id).with_for_update())
        if sug is None or session.scalar(text("SELECT IS_USED_LOCK(:name)"),
                                         {"name": "wb-suggest-" + message_id.hex}) is not None:
            return
        message = session.get(Message, message_id)
        if message is None:
            return
        if sug.status == SuggestionStatus.GENERATING:
            sug.status = SuggestionStatus.FAILED
        elif sug.content or not followup.awaiting(sug):
            return
        sug.error = "生成资源暂时不可用，请稍后重新生成"
        if sug.duty == "pending":
            sug.duty = None
        session.commit()
        latency.completed(sug, [message], True)
        _resume_previous(session, message)


def _retry_later(message_id, probe_at, attempt, reason):
    if attempt >= _RETRY_LIMIT:
        latency.event("exhausted", message_id, reason=reason)
        _stop_retry(message_id)
        return
    # 同一任务同一进程最多一个重试定时器。持续故障时封顶退避，不绕过互斥直接调用模型。
    with _retry_guard:
        if message_id in _retry_pending:
            return
        _retry_pending.add(message_id)
    delay = min(30, 2 << min(attempt, 4))
    latency.event("deferred", message_id, reason=reason, wait=delay)
    try:
        schedule(delay, _retry, message_id, probe_at, attempt + 1)
    except Exception:
        with _retry_guard:
            _retry_pending.discard(message_id)
        raise


def _retry(message_id, probe_at, attempt):
    with _retry_guard:
        _retry_pending.discard(message_id)
    run(message_id, probe_at, attempt)


def _lock_connection():
    return db.engine.connect().execution_options(isolation_level="AUTOCOMMIT")


def _try_pilot(message_id, probe_at):
    """返回已运行或需重试的原因。已进入业务逻辑后绝不自动重放。"""
    started = False
    acquired = False
    try:
        if db.engine.pool.checkedout() * 2 >= db.engine.pool.size():
            return "pool"
        acquired = _lock_slots.acquire(blocking=False)
        if not acquired:
            return "slots"
        with _lock_connection() as conn:
            params = {"name": "wb-suggest-" + message_id.hex}
            try:
                locked = conn.scalar(text("SELECT GET_LOCK(:name, 0)"), params)
                if locked == 0:
                    return "busy"
                if locked != 1:
                    conn.invalidate()
                    return "lock"
            except SQLAlchemyError:
                conn.invalidate()
                return "lock"
            try:
                started = True
                _run(message_id, probe_at)
            finally:
                try:
                    if conn.scalar(text("SELECT RELEASE_LOCK(:name)"), params) != 1:
                        conn.invalidate()
                        log.error("建议生成锁未能正常释放")
                except SQLAlchemyError:
                    conn.invalidate()
                    log.error("建议生成连接已断开，已丢弃连接")
            return "done"
    except SQLAlchemyError:
        if started:
            raise
        return "connection"
    finally:
        if acquired:
            _lock_slots.release()


def run(message_id: uuid.UUID, probe_at: float | None = None, attempt: int = 0) -> None:
    # 复用原本就要读取的消息。名单外不借锁连接，也不执行额外范围查询。
    with db.SessionLocal() as session:
        message = session.get(Message, message_id)
        if message is None:
            return
        if db.engine.dialect.name != "mysql" or not fast_round(message.channel, message.group_id):
            _run(message_id, probe_at, loaded=(session, message))
            return
    state = _try_pilot(message_id, probe_at)
    if state != "done":
        _retry_later(message_id, probe_at, attempt, state)


def _run(message_id: uuid.UUID, probe_at: float | None = None, *, loaded=None) -> None:
    from app.ai.suggest import SuggestionFailed, Superseded, _key, generate, round_messages, wordless
    from app.channels import ADAPTERS

    with (nullcontext(loaded[0]) if loaded else db.SessionLocal()) as session:
        message = loaded[1] if loaded else session.get(Message, message_id)
        sug = session.query(Suggestion).filter_by(message_id=message_id).one_or_none()
        if message is None or sug is None:
            return
        if sug.status == SuggestionStatus.GENERATING and message.recalled_at is not None:
            after_recall(session, message)  # 排队期间客户撤回了（撤回记录先到也算）：不生成
            session.commit()
        waiting = not sug.content and followup.awaiting(sug)
        if sug.status != SuggestionStatus.GENERATING and not waiting:
            if sug.duty == "pending":
                # 排队期间已经有人回了、标了无需回复或客户撤回了：这一轮不用再分工，别让「待判分工」一直挂着
                sug.duty = None
                session.commit()
            _resume_previous(session, message)
            return
        if waiting:
            round = followup.original_round(session, sug, message)
        else:
            newer = session.scalars(select(Message).join(Suggestion, Suggestion.message_id == Message.id).where(
                Message.channel == message.channel, Message.group_id == message.group_id,
                Message.sent_at >= message.sent_at,
                Message.sent_at <= message.sent_at + timedelta(minutes=settings.ai_round_window_minutes),
                Suggestion.status == SuggestionStatus.GENERATING)).all()
            newer = [m for m in newer if _key(m) > _key(message) and ADAPTERS[m.channel].is_customer(m)]
            if newer and settings.ai_round_window_minutes > 0:
                # 中间有我方发言时，新消息不能合并本条，因此本条不能让出生成任务。
                intervening = session.scalars(select(Message).where(
                    Message.channel == message.channel, Message.group_id == message.group_id,
                    Message.sent_at >= message.sent_at, Message.sent_at <= max(m.sent_at for m in newer))).all()
                support = [m for m in intervening if not ADAPTERS[m.channel].is_customer(m)]
                if any(not any(_key(message) < _key(m) < _key(candidate) for m in support) for candidate in newer):
                    return
            round = round_messages(session, message) or [message]
            if probe_at is not None and wordless(round) and probe_at < settings.ai_round_media_wait_seconds:
                if not all(m.attachment and m.attachment.extract_status == "done" for m in round):
                    # 每次仅有一个后继计时器。到原上限走原流程，不占住生成线程等识别。
                    limit = settings.ai_round_media_wait_seconds
                    next_at = min(limit, next((t for t in (8, 14, 22, 34) if t > probe_at), limit))
                    schedule(next_at - probe_at, run, message_id, next_at)
                    return
            round_sugs = list(session.scalars(select(Suggestion).where(Suggestion.message_id.in_([m.id for m in round]))))
            if any(item.duty == "pending" for item in round_sugs):
                from app import routing
                from app.ai import duty
                try:
                    decision = duty.classify(session, message, round)
                except Exception:  # noqa: BLE001
                    log.exception("AI 分工判断失败 message=%s", message_id)
                    decision = duty.DutyCheck(duty="support", reason="AI 没判断出来，先给技术支持")
                at = datetime.now(timezone.utc)
                for item in round_sugs:
                    item.duty, item.duty_reason, item.duty_at = decision.duty, decision.reason, at
                conv = routing.current(session, message.channel, message.group_id, lock=True)
                if conv:
                    routing.apply_duty(session, conv, sug, decision.duty, decision.reason, round)
                session.commit()
        override = sug.product_override
        result = error = None
        try:
            with usage.scope(**usage.for_message(message)):
                if fast_round(message.channel, message.group_id) and not waiting and not override:
                    result = generate(session, message, round=round, product_override=override,
                                      superseded=lambda: _superseded(message))
                else:
                    result = generate(session, message, round=round, product_override=override)
        except Superseded:
            latency.event("superseded", message_id)
            return
        except SuggestionFailed as exc:
            error = str(exc)
        except Exception as exc:  # noqa: BLE001
            log.exception("生成回复建议失败 message=%s", message_id)
            error = f"内部错误：{exc}"
        # 生成期间可能已被忽略或采纳，锁住后再看是不是还该写。这条和同一轮其他几条一起按主键顺序锁（见 rowlock）
        round_ids = result.round_ids if result is not None else [m.id for m in round]
        other_msgs = [mid for mid in round_ids if mid != message_id]
        locked = rowlock.lock_rows(session, Suggestion, select(Suggestion.id).where(
            or_(Suggestion.id == sug.id, Suggestion.message_id.in_(other_msgs))))
        if (sug in locked and not sug.content and followup.awaiting(sug)
                and sug.product_override == override):
            # 可能刚排队就接住了，也可能是等模型返回时接住的。只补内容，不改分工、合并或消除红点。
            if result is None:
                sug.error = error
            else:
                sug.covers = [str(mid) for mid in round_ids]
                sug.question = result.question
                _write_draft(sug, result)
            session.commit()
            latency.completed(sug, round, result is None)
            # 前一条可能已把生成让给了这条。这里只补内容、不合并，还待处理的前一条要自己生成。
            _resume_previous(session, message)
            return
        if sug not in locked or sug.status != SuggestionStatus.GENERATING:
            _resume_previous(session, message)
            return
        others = [other for other in locked if other is not sug]
        sug.covers = [str(mid) for mid in round_ids]
        sug.question = result.question if result is not None else "\n".join(m.content for m in round)
        sug.merged_into = None
        for other in others:
            if other.status in (SuggestionStatus.GENERATING, SuggestionStatus.READY, SuggestionStatus.FAILED,
                                 SuggestionStatus.MERGED):
                other.status, other.merged_into = SuggestionStatus.MERGED, sug.id
                if other.missed and not sug.missed:  # 转给同事求助后客户又补了话：这一轮照样算 AI 没答上
                    sug.missed, sug.missed_by, sug.missed_at = other.missed, other.missed_by, other.missed_at
        # 之前并到它们上面的（待回复收敛时并过来的前几轮）也跟着指到这条，红数字照算
        moved = [other.id for other in others if other.merged_into == sug.id]
        if moved:
            ids = rowlock.lock_ids(session, select(Suggestion.id).where(Suggestion.merged_into.in_(moved),
                                                                        Suggestion.status == SuggestionStatus.MERGED))
            if ids:
                session.execute(update(Suggestion).where(Suggestion.id.in_(ids))
                                .values(merged_into=sug.id).execution_options(synchronize_session=False))
        if result is None:
            sug.status, sug.error = SuggestionStatus.FAILED, error
            sug.knowledge = sug.knowledge_error = sug.knowledge_note = sug.profile = sug.images = None
        else:
            draft = result.draft
            sug.status = SuggestionStatus.READY
            _write_draft(sug, result)
            from app.channels.popo.ids import is_p2p
            if message.channel == Channel.POPO and is_p2p(message.group_id):
                from app import routing
                if conv := routing.current(session, message.channel, message.group_id, lock=True):
                    routing.route_popo_suggestion(session, conv, sug)
            if (not draft.needs_reply and all(auto_dismissable(m.content) for m in round) and not wordless(round)
                    and not sug.reopened_by):
                # AI 判断无需回复（寒暄、致谢、测试）：直接标记，不算待处理；工作台上可以改回待回复
                sug.status, sug.auto_dismissed = SuggestionStatus.DISMISSED, True
                sug.handled_by, sug.handled_at = None, datetime.now(timezone.utc)
        session.commit()
        latency.completed(sug, round, result is None)
        checked = result.media_checked_at if result is not None else None
        if checked is not None:
            # 生成期间才识别完的图片、文件没进提示词：整轮再生成一次（识别结果已在库里，不会再等）
            late = session.scalars(select(Attachment.id).join(Message, Message.attachment_id == Attachment.id).where(
                Message.id.in_(round_ids), Attachment.extract_status == "done", Attachment.extracted_at > checked,
                Attachment.extracted_at <= datetime.now(timezone.utc))).first()
            if late is not None:
                log.info("附件在生成建议期间识别完，重新生成 message=%s", message_id)
                regenerate(message_id)
                return
        # 群里攒了好几轮待回复：让 AI 看前面几轮还要不要单独回
        converge.check(message.channel, message.group_id)


ACTIVE = (SuggestionStatus.READY, SuggestionStatus.FAILED)
RECALLED_REASON = "客户在群里撤回了这条消息，不用回复，也不再生成 AI 建议"


def after_recall(session, message: Message) -> None:
    """客户撤回了消息（企业微信、钉钉、飞书都走这里）：这条不再生成 AI 建议，省下生成的费用。

    还在排队、生成中：标为无需回复，生成完的结果作废（run 写结果前会看状态）；同一轮前面没撤回的消息照常生成。
    已经生成好、这一轮的消息都撤回了：也标为无需回复，不留在待回复里。这一轮还有客户没撤回的话，建议照常留着。
    只改状态、不提交，由调用的地方和撤回记录一起提交。只有客户的消息才有建议，同事撤回自己的话这里什么都不做。
    """
    sug = session.query(Suggestion).filter_by(message_id=message.id).one_or_none()
    if sug is not None and sug.status == SuggestionStatus.MERGED and sug.merged_into:
        sug = session.get(Suggestion, sug.merged_into)  # 并进了后面那条的建议：看那一轮是不是都撤回了
    if sug is None or sug.status not in (SuggestionStatus.GENERATING, *ACTIVE):
        return
    merged = session.scalars(select(Message).join(Suggestion, Suggestion.message_id == Message.id).where(
        Suggestion.merged_into == sug.id, Suggestion.status == SuggestionStatus.MERGED)).all()
    owner = session.get(Message, sug.message_id)
    if any(m.recalled_at is None for m in [owner, *merged] if m is not None):
        return
    sug.status, sug.auto_dismissed, sug.reason = SuggestionStatus.DISMISSED, True, RECALLED_REASON
    sug.handled_by, sug.handled_at = None, datetime.now(timezone.utc)
    log.info("客户撤回了消息，建议不再生成 message=%s", sug.message_id)


def after_media(attachment_id: uuid.UUID) -> None:
    """图片、文件在后台识别完（生成建议时没等到）：这一轮的建议还没发出去，就带上识别内容重新生成。"""
    from app.ingest import _is_recent

    if not settings.ai_suggest_enabled:
        return
    with db.SessionLocal() as session:
        attachment = session.get(Attachment, attachment_id)
        if attachment is None or attachment.extract_status != "done" or attachment.extracted_at is None:
            return
        message = session.scalar(select(Message).where(Message.attachment_id == attachment_id))
        if message is None or not _is_recent(message):
            return
        sug = session.scalar(select(Suggestion).where(Suggestion.message_id == message.id))
        seen = set()
        while sug is not None and sug.status == SuggestionStatus.MERGED and sug.merged_into and sug.id not in seen:
            seen.add(sug.id)
            sug = session.get(Suggestion, sug.merged_into)
        if sug is None:
            return
        # 生成中的由 run 结束时检查；同事已经回复、手动标无需回复的不动
        can_regenerate = sug.status in ACTIVE or (sug.status == SuggestionStatus.DISMISSED and sug.auto_dismissed
                                                  and not sug.handled_by)
        if not can_regenerate or sug.updated_at >= attachment.extracted_at:
            return
        if sug.status == SuggestionStatus.DISMISSED:
            sug.auto_dismissed = False
        target = sug.message_id
        session.commit()
    log.info("附件识别完，整轮重新生成建议 attachment=%s message=%s", attachment_id, target)
    regenerate(target)


_STRIP = re.compile(r"@\S+|[\W_]+")


def auto_dismissable(text: str) -> bool:
    """AI 判为无需回复时，只有短、不带问号、不 @ 人的消息才自动标记；其余只提示，避免漏回客户。

    @ 了技术支持的（如同步进度、交代事情），对方通常在等一句回应。
    """
    if any(c in text for c in "?？@＠"):
        return False
    return len(_STRIP.sub("", text or "")) <= settings.auto_dismiss_max_chars


def shutdown() -> None:
    if _executor is not None:
        _executor.shutdown(wait=False, cancel_futures=True)
