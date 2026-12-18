"""相似历史问答：工作台自己的向量检索（bge-m3 等 embedding，存 pgvector）。

两类问答：
- knowledge：审核通过的工作台知识（候选知识审核通过后），技术支持确认过，可信度和纠错卡相当
- reply：技术支持以前实际发出的回复，未经审核，只供模型参考思路和口径

生成回复建议时按客户消息查这两类，各取最相似的几条交给模型。没配置 embedding 时不查。
"""

import logging
import math
import threading
import time
import uuid
import weakref
from itertools import islice

import numpy as np

from sqlalchemy import event, func, literal_column, select, text
from sqlalchemy.orm import Session

from app.ai import embedding
from app.ai.embedding import EmbeddingError
from app.ai.knowledge import BRANCHES, KnowledgeItem, search_query
from app.ai.reply_kind import kind_of
from app.config import settings
from app.models import (CandidateStatus, EvalCase, KnowledgeCandidate, Message, QaEntry, SendStatus, SendTask,
                        Suggestion, SuggestionStatus)

log = logging.getLogger(__name__)

REPLIED = (SuggestionStatus.ADOPTED, SuggestionStatus.EDITED)
_vector_lock = threading.RLock()
_vector_cache = weakref.WeakKeyDictionary()
_SESSION_CHANGES = '_vector_cache_transaction_changes'
_SESSION_COMMITS = '_vector_cache_committed_transactions'


def _record_change(session, model, inserted=False):
    transaction = session.get_nested_transaction() or session.get_transaction()
    if transaction is None:
        return
    kind = 'qa' if model is QaEntry else 'eval'
    bind = session.get_bind(mapper=model)
    changes = session.info.setdefault(_SESSION_CHANGES, {}).setdefault(transaction, {})
    key = (bind, kind)
    changes[key] = max(changes.get(key, 0), 1 if inserted else 2)


@event.listens_for(Session, 'after_flush')
def _vector_after_flush(session, flush_context):
    for obj in session.new:
        if isinstance(obj, (QaEntry, EvalCase)):
            _record_change(session, type(obj), inserted=True)
    for obj in session.dirty:
        if isinstance(obj, (QaEntry, EvalCase)) and session.is_modified(obj, include_collections=False):
            _record_change(session, type(obj))
    for obj in session.deleted:
        if isinstance(obj, (QaEntry, EvalCase)):
            _record_change(session, type(obj))


@event.listens_for(Session, 'do_orm_execute')
def _vector_bulk_write(state):
    if (state.is_insert or state.is_update or state.is_delete) and state.bind_mapper is not None:
        model = state.bind_mapper.class_
        if model in (QaEntry, EvalCase):
            if state.session.get_transaction() is None and state.session.autobegin:
                state.session.begin()
            _record_change(state.session, model, inserted=state.is_insert)


def _invalidate_committed(changes):
    # 每个请求的登录校验都会提交一次，绝大多数没动问答向量：别去等锁。
    # 后台整份重读向量要拿着这把锁 4 秒多，12-18 晚上线后实测所有接口一起卡了 5 秒。
    if not changes:
        return
    with _vector_lock:
        for (bind, kind), severity in changes.items():
            cache = _vector_cache.get(bind)
            if not cache:
                continue
            for key in list(cache):
                if key[0] != kind:
                    continue
                if severity == 1:
                    cache[key]['invalidated'] = True
                else:
                    del cache[key]


@event.listens_for(Session, 'after_commit')
def _vector_after_commit(session):
    transaction = session.get_nested_transaction() or session.get_transaction()
    if transaction is None:
        return
    session.info.setdefault(_SESSION_COMMITS, set()).add(transaction)
    if transaction.parent is None:
        _invalidate_committed(session.info.get(_SESSION_CHANGES, {}).get(transaction, {}))


@event.listens_for(Session, 'after_transaction_end')
def _vector_transaction_end(session, transaction):
    changes = session.info.get(_SESSION_CHANGES, {})
    committed = session.info.get(_SESSION_COMMITS, set())
    child_changes = changes.pop(transaction, {})
    if transaction in committed:
        committed.discard(transaction)
        if transaction.parent is not None and child_changes:
            parent_changes = changes.setdefault(transaction.parent, {})
            for key, severity in child_changes.items():
                parent_changes[key] = max(parent_changes.get(key, 0), severity)
    if not changes:
        session.info.pop(_SESSION_CHANGES, None)
    if not committed:
        session.info.pop(_SESSION_COMMITS, None)


def _has_uncommitted_changes(session, bind, kind):
    return any((bind, kind) in changes for changes in session.info.get(_SESSION_CHANGES, {}).values())


def _vector_snapshot(session, kind, group, model):
    """Compare a cheap fingerprint; use ID differences to prove an append is safe."""
    bind = session.get_bind()
    if kind == 'qa':
        present = (literal_column('qa_entries.embedding_present') == 1 if bind.dialect.name == 'mysql'
                   else QaEntry.embedding.is_not(None))
        where = (QaEntry.source == group, QaEntry.model == model, present)
        id_col, time_col = QaEntry.id, QaEntry.created_at
        columns = (QaEntry.id, QaEntry.message_id, QaEntry.suggestion_id,
                   QaEntry.candidate_id, QaEntry.branch, QaEntry.embedding)
    else:
        where = (EvalCase.set_name == group, EvalCase.active.is_(True), EvalCase.embedding_model == model)
        id_col, time_col = EvalCase.id, func.coalesce(EvalCase.updated_at, EvalCase.added_at)
        columns = (EvalCase.id, EvalCase.embedding)
    key = (kind, group, model)

    def load_all(fingerprint):
        records = session.execute(select(*columns).where(*where)).all()
        ids = frozenset(r.id for r in records)
        records = [r for r in records if r.embedding is not None]
        if records:
            matrix = np.asarray([r.embedding for r in records], dtype=np.float32)
            norms = np.linalg.norm(matrix, axis=1, keepdims=True)
            np.divide(matrix, norms, out=matrix, where=norms != 0)
        else:
            matrix = np.empty((0, 0), dtype=np.float32)
        rows = (tuple((r.id, r.message_id, r.suggestion_id, r.candidate_id, r.branch) for r in records)
                if kind == 'qa' else tuple(r.id for r in records))
        return {'fingerprint': fingerprint, 'ids': ids, 'rows': rows, 'matrix': matrix,
                'loaded_at': time.monotonic(), 'invalidated': False}

    def fingerprint():
        return tuple(session.execute(select(func.count(id_col), func.max(time_col)).where(*where)).one())

    # Uncommitted rows are visible only in this transaction; never publish them to the shared cache.
    if _has_uncommitted_changes(session, bind, kind):
        result = load_all(fingerprint())
        return result['rows'], result['matrix']

    with _vector_lock:
        cache = _vector_cache.setdefault(bind, {})
        cached = cache.get(key)
        current = fingerprint()
        expired = cached is not None and time.monotonic() - cached['loaded_at'] >= max(0, settings.vector_cache_max_age_seconds)
        if cached is None or expired:
            cached = load_all(current)
        elif cached['fingerprint'] != current or cached['invalidated']:
            old_count, _ = cached['fingerprint']
            if current[0] > old_count:
                ids = frozenset(session.scalars(select(id_col).where(*where)))
                if len(ids) == current[0] and cached['ids'].issubset(ids):
                    new_ids = ids - cached['ids']
                    rows, matrix = list(cached['rows']), cached['matrix']
                    pending = list(new_ids)
                    records = []
                    for offset in range(0, len(pending), 1000):
                        records.extend(session.execute(select(*columns).where(*where, id_col.in_(pending[offset:offset + 1000]))).all())
                    if len(records) == len(new_ids):
                        records = [record for record in records if record.embedding is not None]
                        if records:
                            additions = np.asarray([record.embedding for record in records], dtype=np.float32)
                            norms = np.linalg.norm(additions, axis=1, keepdims=True)
                            np.divide(additions, norms, out=additions, where=norms != 0)
                            matrix = np.vstack((matrix, additions)) if len(matrix) else additions
                        for record in records:
                            rows.append((record.id, record.message_id, record.suggestion_id, record.candidate_id, record.branch)
                                        if kind == 'qa' else record.id)
                        cached = {'fingerprint': current, 'ids': ids, 'rows': tuple(rows), 'matrix': matrix,
                                  'loaded_at': cached['loaded_at'], 'invalidated': False}
                    else:
                        cached = load_all(current)
                else:
                    cached = load_all(current)
            else:
                cached = load_all(current)
        cache[key] = cached
        return cached['rows'], cached['matrix']


def _cached_vectors(session, source):
    return _vector_snapshot(session, 'qa', source, settings.embedding_model)


def cached_eval_vectors(session, set_name):
    return _vector_snapshot(session, 'eval', set_name, settings.embedding_model)


def _embed(texts: list[str]) -> list[list[float]] | None:
    client = embedding.get_client()
    return client.embed(texts) if client else None


def _upsert(session: Session, entry: QaEntry | None, **values) -> QaEntry:
    if entry is None:
        entry = QaEntry(**values)
        session.add(entry)
    else:
        for k, v in values.items():
            setattr(entry, k, v)
    return entry


def index_reply(session: Session, sug: Suggestion) -> bool:
    """把一条已发出的回复存成相似问答（寒暄、确认类的客户消息不存）。失败抛 EmbeddingError。"""
    message = session.get(Message, sug.message_id)
    answer = (sug.final_content or "").strip()
    question = (sug.question or message.content) if message is not None else ""
    if message is None or sug.status not in REPLIED or kind_of(answer) != "answer" or search_query(question) is None:
        return False
    vectors = _embed([question])
    if vectors is None:
        return False
    entry = session.scalar(select(QaEntry).where(QaEntry.suggestion_id == sug.id))
    _upsert(session, entry, source="reply", suggestion_id=sug.id, message_id=message.id,
            question=question[:2000], answer=answer[:4000], branch=branch_of(sug.products),
            group_name=message.group_name, author=sug.handled_by, embedding=vectors[0],
            model=settings.embedding_model)
    return True


def index_knowledge(session: Session, cand: KnowledgeCandidate) -> bool:
    """审核通过的工作台知识存成相似问答；停用后删掉。失败抛 EmbeddingError。"""
    entry = session.scalar(select(QaEntry).where(QaEntry.candidate_id == cand.id))
    if cand.status != CandidateStatus.APPROVED:
        if entry is not None:
            session.delete(entry)
        return False
    vectors = _embed([cand.question])
    if vectors is None:
        return False
    session.refresh(cand)  # 算向量要几秒：这期间被停用了就不能再写回去
    if cand.status != CandidateStatus.APPROVED:
        return False
    _upsert(session, entry, source="knowledge", candidate_id=cand.id, question=cand.question,
            answer=cand.answer, branch=cand.branch, group_name=None, author=cand.author,
            embedding=vectors[0], model=settings.embedding_model)
    return True


def branch_of(codes: list[str] | None) -> str | None:
    """建议查的产品只有一个时，存成那个产品的分支（有数 / 知数 / 数据中台）；几个都查或不确定时不标。"""
    codes = sorted(set(codes or []))
    return BRANCHES.get(codes[0]) if len(codes) == 1 else None


def allowed_branches(codes: list[str] | None) -> set[str] | None:
    """这一轮查哪些产品，就只参考这些产品和通用的问答；几个产品都查或不确定时不过滤。"""
    labels = {BRANCHES[c] for c in codes or [] if c in BRANCHES}
    if labels & {"有数", "知数"}:  # 知数跑在有数上，两边的问答互相参考（同查知识库时的做法）
        labels |= {"有数", "知数"}
    return labels if labels and len(labels) < len(BRANCHES) else None


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def _nearest(session: Session, vector: list[float], source: str, exclude: set[uuid.UUID], k: int,
             min_score: float, skip_suggestions: set[uuid.UUID] = frozenset(),
             branches: set[str] | None = None, skip_candidates: set[uuid.UUID] = frozenset()) -> list[tuple[QaEntry, float]]:
    if k <= 0:
        return []
    if session.get_bind().dialect.name == "postgresql":
        wanted = k * 5 + 10 if source == "reply" else k
        candidate_count = (wanted * 4 if branches else wanted) + len(exclude) + len(skip_suggestions) + len(skip_candidates)
        rows = session.execute(
            text("SELECT id, 1 - (embedding <=> CAST(:q AS vector)) AS score FROM qa_entries "
                 "WHERE source = :source AND embedding IS NOT NULL AND model = :model "
                 "ORDER BY embedding <=> CAST(:q AS vector) LIMIT :n"),
            {"q": "[" + ",".join(f"{x:.6f}" for x in vector) + "]", "source": source,
             "model": settings.embedding_model,
             "n": candidate_count},
        ).all()
        ranked = ((r.id, float(r.score)) for r in rows)
    else:
        rows, matrix = _cached_vectors(session, source)
        if not rows:
            return []
        query = np.asarray(vector, dtype=np.float32)
        norm = np.linalg.norm(query)
        scores = matrix @ (query / norm) if norm else np.zeros(len(rows), dtype=np.float32)
        # 向量已经排好序，只查需要的几条正文。前面全是「收到」时继续往后取，不让老条目挤掉答案。
        eligible = np.flatnonzero(scores >= min_score)
        ordered = eligible[np.argsort(-scores[eligible], kind="stable")]
        ranked = ((rows[i][0], float(scores[i])) for i in ordered
                  if rows[i][1] not in exclude and rows[i][2] not in skip_suggestions
                  and rows[i][3] not in skip_candidates
                  and (branches is None or rows[i][4] in (None, "", "通用") or rows[i][4] in branches))
    out = []
    page_size = max(8, k * 2) if source == "reply" else k
    while page := list(islice(ranked, page_size)):
        entries = {e.id: e for e in session.scalars(select(QaEntry).where(QaEntry.id.in_([i for i, _ in page])))}
        for entry_id, score in page:
            if score < min_score:
                return out
            entry = entries.get(entry_id)
            if (entry is None or entry.message_id in exclude or entry.suggestion_id in skip_suggestions
                    or entry.candidate_id in skip_candidates):
                continue
            if branches is not None and entry.branch not in (None, "", "通用") and entry.branch not in branches:
                continue
            if source == "reply" and kind_of(entry.answer) != "answer":
                continue
            out.append((entry, score))
            if len(out) == k:
                return out
    return out


def search(session: Session, question: str, exclude_messages: set[uuid.UUID] | None = None,
           exclude_same_question: bool = False, products: list[str] | None = None,
           exclude_suggestions: set[uuid.UUID] | None = None, exclude_candidates: set[uuid.UUID] | None = None) -> list[KnowledgeItem]:
    """按客户消息查相似的工作台知识和历史回复。没配置 embedding 或不需要查时返回空，失败抛 EmbeddingError。

    exclude_same_question：评测时用，题目取自真实群消息，问题原文一字不差的那条回复就是答案，不能给模型看。
    products：这一轮查的产品（bi / zs / ed），只参考这些产品和通用的问答，免得拿中台的回复去答有数的问题。
    """
    if search_query(question) is None:
        return []
    vectors = _embed([question])
    if vectors is None:
        return []
    exclude = exclude_messages or set()
    top, floor = settings.similar_qa_top, settings.similar_qa_min_score
    branches = allowed_branches(products)
    knowledge = _nearest(session, vectors[0], "knowledge", exclude, top, floor, skip_suggestions=exclude_suggestions or set(), branches=branches, skip_candidates=exclude_candidates or set())
    # 已经整理成工作台知识的那条回复，不再作为历史回复重复给模型
    distilled = {suggestion_id for suggestion_id in session.scalars(select(KnowledgeCandidate.suggestion_id).where(
        KnowledgeCandidate.id.in_([e.candidate_id for e, _ in knowledge]))) if suggestion_id is not None}
    replies = _nearest(session, vectors[0], "reply", exclude, top, floor, distilled | (exclude_suggestions or set()), branches, exclude_candidates or set())
    if exclude_same_question:
        same = question.strip()
        knowledge = [(e, x) for e, x in knowledge if e.question.strip() != same]
        replies = [(e, x) for e, x in replies if e.question.strip() != same]
    items: list[KnowledgeItem] = []
    for found, kind, prefix in ((knowledge, "workbench", "W"), (replies, "history", "H")):
        for i, (e, score) in enumerate(found, 1):
            items.append(KnowledgeItem(
                ref=f"{prefix}{i}", kind=kind, branch=e.branch or "通用", title=e.question[:120],
                source_id=str(e.candidate_id or e.suggestion_id or e.id), snippet=e.answer[:200],
                content=f"客户的问题：{e.question}\n{'审核过的答案' if kind == 'workbench' else '技术支持当时的回复'}：{e.answer}",
                author=e.author, group_name=e.group_name, score=round(score, 3)))
    return items


def related_knowledge(session: Session, question: str, exclude: uuid.UUID | None = None,
                      k: int = 5) -> list[tuple[QaEntry, float]]:
    """和这个问题相近的已收录工作台知识（自动审核查冲突、重复用），门槛比生成建议时低，交给模型判断是不是一回事。

    没配置 embedding 时返回空，失败抛 EmbeddingError。"""
    if not question.strip():
        return []
    vectors = _embed([question])
    if vectors is None:
        return []
    floor = max(0.45, settings.similar_qa_min_score - 0.2)
    found = _nearest(session, vectors[0], "knowledge", set(), k + 1, floor)
    return [(e, x) for e, x in found if e.candidate_id != exclude][:k]


BACKFILL_PAGE = 500


def _backfill_replies(session: Session, limit: int) -> int:
    """从新到旧补存回复，最多补 limit 条。

    「收到」「好的」这类短句不存向量，也不调模型；它们会一直留在没存的名单里，所以按页往后读，
    不能每次只看最新的一页，不然几百条短句就把更早的有效问答挡住了。"""
    fresh = select(QaEntry.suggestion_id).where(QaEntry.suggestion_id.is_not(None),
                                                QaEntry.model == settings.embedding_model)
    latest_status = (select(SendTask.status).where(SendTask.suggestion_id == Suggestion.id)
                     .order_by(SendTask.created_at.desc()).limit(1).scalar_subquery())
    pending = (select(Suggestion).where(Suggestion.status.in_(REPLIED), Suggestion.final_content.is_not(None),
                                        (Suggestion.delivery == "manual") | (latest_status == SendStatus.SENT),
                                        Suggestion.id.not_in(fresh))
               .order_by(Suggestion.handled_at.desc(), Suggestion.id))
    done = skipped = 0
    while done < limit:
        # 存上的提交后就不在名单里了，下一页从跳过的条数往后读
        page = session.scalars(pending.offset(skipped).limit(BACKFILL_PAGE)).all()
        if not page:
            break
        list(session.scalars(select(Message).where(Message.id.in_([s.message_id for s in page]))))  # 一次取齐原消息
        for sug in page:
            if done < limit and index_reply(session, sug):
                done += 1
            else:
                skipped += 1
        session.commit()
    return done


def backfill(limit: int = 500) -> int:
    """补上还没存向量的回复和工作台知识（如接入 embedding 之前发出的、隧道断开期间发出的、换了模型的）。

    也删掉已停用知识的向量：停用后删向量是后台做的，中途重启就没删成，不删的话检索还会把它当已审核的答案用。"""
    from app import db

    with db.SessionLocal() as session:
        stale = session.scalars(select(QaEntry).join(KnowledgeCandidate, KnowledgeCandidate.id == QaEntry.candidate_id)
                                .where(KnowledgeCandidate.status != CandidateStatus.APPROVED)).all()
        for entry in stale:
            session.delete(entry)
        session.commit()
        if stale:
            log.info("删掉已停用知识留下的向量 %d 条", len(stale))
    if embedding.get_client() is None:
        return 0
    done = 0
    with db.SessionLocal() as session:
        fresh_k = select(QaEntry.candidate_id).where(QaEntry.candidate_id.is_not(None),
                                                     QaEntry.model == settings.embedding_model)
        cands = session.scalars(
            select(KnowledgeCandidate).where(KnowledgeCandidate.status == CandidateStatus.APPROVED,
                                             KnowledgeCandidate.id.not_in(fresh_k))
        ).all()
        try:
            for c in cands:
                done += index_knowledge(session, c)
            session.commit()
            done += _backfill_replies(session, limit)
        except EmbeddingError as exc:
            log.warning("补存相似问答向量失败，下次启动再补：%s", exc)
        session.commit()
    if done:
        log.info("补存相似问答向量 %d 条", done)
    return done
