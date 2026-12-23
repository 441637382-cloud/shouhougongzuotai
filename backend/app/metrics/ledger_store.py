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
    row.summary, row.resolution = row.original_summary or "", row.original_resolution
    row.synced_at = now()


def finished(session, ids):
    """并到这些问题上、已经做完的运维任务，按日期排。"""
    found = {}
    for target, *task in sorted(tuple(r) for r in session.execute(select(
            L.duplicate_of, L.served_on, L.id, L.original_summary, L.original_resolution).where(
                L.duplicate_of.in_(ids), L.source == "task", L.skip_reason == "duplicate", L.status == "已解决"))):
        found.setdefault(target, []).append(task)
    return found


def totals(session, ids):
    """留下的那条合计并入的工时。还没解决、又有做完的运维任务并进来的，记下 settle_key 等模型判断办完没有；
    问题或任务变了就作废，状态和处理结果回到来源原文。"""
    session.flush()
    for part in chunks(set(ids) - {None}):
        sums = dict(session.execute(select(L.duplicate_of, func.sum(L.work_minutes)).where(
            L.duplicate_of.in_(part), L.source.in_(("task", "workhour")),
            L.skip_reason == "duplicate").group_by(L.duplicate_of)).all())
        works = finished(session, part)
        for row in session.scalars(select(L).where(L.id.in_(part), L.source.in_(("workbench", "record", "ticket")))):
            if row.original_status is None:
                row.original_status, row.original_resolution = row.status, row.resolution
            minutes = int(sums[row.id]) if sums.get(row.id) is not None else None
            tasks = works.get(row.id) if row.original_status in ("待跟进", "部分解决") else None
            key = digest(row.summary, row.original_status, row.original_resolution, tasks) if tasks else None
            values = dict(work_minutes=minutes)
            if key != row.settle_key:
                values.update(settle_key=key, settled=None, match_tries=0)
            if key != row.settle_key or not row.settled:
                values.update(status=row.original_status, resolution=row.original_resolution)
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
