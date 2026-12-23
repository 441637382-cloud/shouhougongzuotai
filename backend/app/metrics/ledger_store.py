"""总表各来源共用的分批读写。"""
import hashlib
import json
import logging
from datetime import date, datetime, timezone
from threading import RLock

from sqlalchemy import delete, func, select

from app.models import CustomerIssueLedger as L
from app.tickets.sla import utc

BATCH = 750
START = date(2025, 9, 8)
lock = RLock()


def guarded_deletions(source, stale, previous):
    # 按扫描前的存量判断，避免重灌产生的新编号稀释消失比例。
    if len(stale) > 200 and len(stale) * 5 > previous:
        logging.getLogger(__name__).warning("%s 已有 %d 条，消失 %d 条，跳过删除", source, previous, len(stale))
        return set()
    return stale


def digest(*parts):
    return hashlib.sha256(json.dumps(parts, default=str, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def pages(cur, sql, args=()):
    last = None
    while True:
        where = "" if last is None else " AND id > %s"
        cur.execute(sql + where + f" ORDER BY id LIMIT {BATCH}", args if last is None else (*args, last))
        batch = cur.fetchall()
        # 外库已设置 SESSION READ ONLY。按主键翻页，写本地和做文本处理时不保留外库快照。
        cur.connection.rollback()
        if not batch:
            break
        if last is not None and batch[0]["id"] <= last:
            raise ValueError("编号顺序异常")
        yield batch
        last = batch[-1]["id"]
        if len(batch) < BATCH:
            break


def chunks(values):
    values = list(values)
    for i in range(0, len(values), BATCH):
        yield values[i:i + BATCH]


def batches(session, model, *conditions):
    last = None
    while True:
        # MySQL filesort 只带编号。长文本和 JSON 通过主键取，避免排序缓冲区溢出。
        query = select(model.id).where(*conditions).order_by(model.id).limit(BATCH)
        ids = session.scalars(query if last is None else query.where(model.id > last)).all()
        if not ids:
            break
        last = ids[-1]
        yield session.scalars(select(model).where(model.id.in_(ids))).all()
        session.commit()  # 每批重新开启读视图，不依赖数据库默认隔离级别
        session.expunge_all()


def now():
    return datetime.now(timezone.utc)


def changed(row, values):
    def norm(v):
        return utc(v) if isinstance(v, datetime) else v
    return any(norm(getattr(row, k)) != norm(v) for k, v in values.items())


def reset(row, reason=None, target=None):
    row.skip_reason, row.duplicate_of, row.counted = reason, target, not reason
    row.match_key, row.match_tries, row.match_offset = None, 0, 0
    row.match_pending = not reason and row.served_on >= START
    row.settled = None
    row.summary, row.resolution = row.original_summary or "", row.original_resolution
    row.synced_at = now()


def totals(session, ids):
    """留下的那条合计并入的工时；来源里还没解决、但并入的运维任务已经把事办完的，状态和处理结果按任务写。"""
    session.flush()
    for part in chunks(set(ids) - {None}):
        sums = dict(session.execute(select(L.duplicate_of, func.sum(L.work_minutes)).where(
            L.duplicate_of.in_(part), L.source.in_(("task", "workhour")),
            L.skip_reason == "duplicate").group_by(L.duplicate_of)).all())
        done = {target: text for _, _, target, text in sorted(session.execute(select(
            L.served_on, L.id, L.duplicate_of, L.resolution).where(
                L.duplicate_of.in_(part), L.skip_reason == "duplicate", L.settled.is_(True))).all())}
        for row in session.scalars(select(L).where(L.id.in_(part), L.source.in_(("workbench", "record", "ticket")))):
            if row.original_status is None:
                row.original_status, row.original_resolution = row.status, row.resolution
            minutes = int(sums[row.id]) if sums.get(row.id) is not None else None
            values = dict(work_minutes=minutes, status=row.original_status, resolution=row.original_resolution)
            if row.id in done and row.original_status != "已解决":
                values.update(status="已解决", resolution=done[row.id])
            if changed(row, values):
                for name, value in values.items():
                    setattr(row, name, value)
                row.synced_at = now()


def release(session, ids):
    # 被合并的目标消失、换客户或不计入，不能继续沿用旧结论。
    session.flush()
    for part in chunks(ids):
        for row in session.scalars(select(L).where(L.duplicate_of.in_(part))):
            if row.source == "ticket":
                row.duplicate_of = None
                row.counted = bool(row.customer)
                row.skip_reason = None if row.customer else "no_customer"
            else:
                reset(row, row.base_reason)
        session.flush()


def remove(session, ids):
    count = 0
    for part in chunks(ids):
        targets = set(session.scalars(select(L.duplicate_of).where(L.id.in_(part))))
        release(session, part)
        count += session.execute(delete(L).where(L.id.in_(part))).rowcount
        totals(session, targets)
        session.commit()
    return count
