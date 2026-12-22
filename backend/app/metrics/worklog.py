"""运维任务和两代人工工时。外库只读，工作台按页提交，完整扫描成功后才对消失的编号。"""
import logging
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import func, select

from app import customers, db, sensitive
from app.config import settings
from app.models import CustomerIssueLedger as L, CustomerProfile, Staff
from app.tickets.worktime import BEIJING
from . import cache, report_ops
from .ledger_names import matcher
from .ledger_store import batches, changed, chunks, digest, guarded_deletions, lock, pages, remove, reset, totals
from .common import midnight

log = logging.getLogger(__name__)
TASK_CURSOR = "ledger_tasks_updated"
TASK = """SELECT id, title, task_type, customer_name, product_type, environment, actual_hours, outcome_note,
                 completed_at, created_at, updated_at, deleted_at, assignee, status FROM ops_work_tasks WHERE 1=1"""
MANUAL = """SELECT id, visitor, agent, title, time_note, work_duration_sec, start_time, updated_at,
                   created_by_email, created_by_name FROM workhours_issues
            WHERE source_type='manual' AND COALESCE(created_by_name,'') <> 'Super Admin'"""
FILLING = """SELECT id, cust_name, product_type, issue_type_level1, description, submitter, submit_date, issuse_long
             FROM youdatacrm.filling_workhour WHERE submit_date IS NOT NULL AND id < 900000000000000000
             AND COALESCE(issue_type_level1,'') <> '手工上报'
             AND (submit_date < '2026-01-01' OR id NOT BETWEEN 10000000000 AND 10000999999)
             AND (submit_date < '2026-09-16' OR id < 20000)"""

RULES = (
    ("故障处理", "故障|宕机|应急|事故|中断"),
    ("任务排查", "任务排查|任务异常|调度|任务失败|作业"),
    ("产品排查", "排查|缺陷|异常|报错|问题处理|bug"),
    ("会议沟通", "会议|沟通|反馈|跟进|交流|培训|周会"),
    ("业务咨询", "业务|场景|需求|方案"),
    ("产品咨询", "咨询|答疑|使用指导"),
    ("运维服务", "运维|部署|变更|升级|巡检|安装|迁移|扩容|授权|配置|上线|优化|环境"),
    ("其他", "其他"),
)


def category(value):
    text = (value or "").strip()
    if text in dict(RULES):
        return text
    return next((name for name, pattern in RULES if re.search(pattern, text, re.I)), "其他")


def internal(value):
    return bool(re.match(r"^(?:内部|公技支持|新人培训|请假|休假|年假|调休|公司内部)", value.strip()))


def _minutes(value, multiplier=1, divisor=1):
    return int((Decimal(str(value or 0)) * multiplier / divisor).quantize(1, rounding=ROUND_HALF_UP)) or None


def _at(value):
    at = customers._source_time(value)
    return at.astimezone(timezone.utc) if at else None


def _prefix(value):
    return (value or "").strip().split("@")[0][:128] or None


def _handlers(session, cur):
    cur.execute("""SELECT DISTINCT created_by_email, created_by_name FROM workhours_issues
                   WHERE created_by_email IS NOT NULL AND created_by_name IS NOT NULL
                   AND created_by_name <> 'Super Admin'""")
    names = {"wb.shimingyuan01": "史明源", "wb.guowenbin02": "郭文彬"}
    for r in cur.fetchall():
        names[_prefix(r["created_by_email"])] = r["created_by_name"]
    for email, name in session.execute(select(Staff.email, Staff.name).where(Staff.email.is_not(None))):
        names[_prefix(email)] = name
    names.pop(None, None)
    return names


_LIST_START = re.compile(r"^(?:[-*+•●▪·◆]|[（(]?[0-9一二三四五六七八九十]+[.．、:：)）]|[①-⑳])")


def _split_description(description):
    parts = re.split(r"[|｜]+", description, maxsplit=1)
    if len(parts) == 1:
        parts = [line.strip() for line in description.splitlines() if line.strip()]
        if len(parts) != 2 or _LIST_START.match(parts[1]):
            return description, ""
    if not all(part.strip() for part in parts):
        return description, ""
    return parts[0], parts[1]


def _values(kind, r, types, handlers):
    if kind == "task":
        at = _at(r["completed_at"] or r["created_at"])
        served = at.astimezone(BEIJING).date()
        start = report_ops._day(r["created_at"])
        cat = types.get(r["task_type"]) or r["task_type"] or ""
        product = r["product_type"]
        return dict(source="task", customer_raw=r["customer_name"][:255], served_on=served, happened_at=at,
                    window_start=min(served, max(start, served - timedelta(days=7))),
                    original_summary=sensitive.mask(r["title"]), original_resolution=sensitive.mask(r["outcome_note"]),
                    product="数据中台" if product == "ED平台" else (product or "")[:32],
                    category=cat[:64], environment=report_ops._environment(r)[:32],
                    handler=(r["assignee"] or "")[:64] or None, handler_raw=(r["assignee"] or "")[:128] or None,
                    status="已解决" if r["status"] == "completed" else "处理中",
                    work_minutes=_minutes(r["actual_hours"], 60), source_updated_at=_at(r["updated_at"]),
                    base_reason="internal" if cat in ("团队协作", "文档输出") else None)
    if kind == "manual":
        served = report_ops._day(r["start_time"])
        raw, handler = r["visitor"], r["agent"]
        who = _prefix(handler)
        question, answer = r["title"] or "", r["time_note"] or ""
        description = question + ("|" + answer if answer else "")
        minutes = _minutes(r["work_duration_sec"], divisor=60)
        product, cat = "", "其他"  # 人工记录无产品，不能由执行人推断
    else:
        served = report_ops._day(r["submit_date"])
        raw, who = r["cust_name"], _prefix(r["submitter"])
        handler = handlers.get(who)
        description = r["description"] or ""
        question, answer = _split_description(description)
        minutes = _minutes(r["issuse_long"])
        product = {"1": "数据中台", "2": "有数BI"}.get(str(r["product_type"]), "")
        cat = category(r["issue_type_level1"])
    raw = (raw or "")[:255]
    short = re.sub(r"\s+", "", description)
    reason = None
    if internal(raw):
        reason = "internal"
    elif len(short) < 5 or re.fullmatch(r"(?:协助|日常|客户|常规)?(?:问题排查|问题处理|日常运维|协助排查|排查|运维)[。！.]*", short):
        reason = "vague"
    return dict(source="workhour", customer_raw=raw, served_on=served, happened_at=midnight(served),
                original_summary=sensitive.mask(question.strip()), original_resolution=sensitive.mask(answer.strip()),
                product=product, category=cat, handler=(handler or "")[:64] or None, handler_raw=who,
                work_minutes=minutes, status="未登记", source_updated_at=_at(r.get("updated_at")),
                base_reason=reason, description_key=digest(description))


def _exact_key(source, base_reason, served_on, description_key, customer):
    # 不看是谁填的：两张工时表里同一个人有时写姓名有时写邮箱前缀，同客户同日同一段描述就是同一件事。
    if source != "workhour" or base_reason or not customer:
        return None
    return digest(customer, served_on, description_key)


def _assign(row, customer):
    row.customer = customer
    row.exact_key = _exact_key(row.source, row.base_reason, row.served_on, row.description_key, customer)
    reset(row, row.base_reason or (None if customer else "no_customer"))


def _duplicates(session):
    # 只读重复组，先把旧指向失效的孤行恢复。首条由固定编号决定，不随读取顺序变化。
    grouped = select(L.exact_key, func.min(L.id).label("first_id")).where(
        L.exact_key.is_not(None)).group_by(L.exact_key).having(func.count() > 1)
    first = dict(session.execute(grouped).all())
    previous = set(session.scalars(select(L.exact_key).where(
        L.source == "workhour", L.skip_reason == "duplicate",
        (L.duplicate_of.like("workhour:%") | L.duplicate_of.like("manual:%")))))
    for keys in chunks(set(first) | previous):
        for rows in batches(session, L, L.exact_key.in_(keys)):
            targets = set()
            for row in rows:
                target = first.get(row.exact_key)
                if target and row.id != target:
                    if row.duplicate_of != target:
                        targets.add(row.duplicate_of)
                        reset(row, "duplicate", target)
                elif (row.duplicate_of or "").startswith(("manual:", "workhour:")):
                    reset(row)
            totals(session, targets)


def remap(session, resolve):
    count = 0
    for rows in batches(session, L, L.source.in_(("task", "workhour"))):
        targets = set()
        for row in rows:
            name = resolve(row.customer_raw)
            if row.customer != name:
                targets.add(row.duplicate_of)
                _assign(row, name)
                count += 1
        totals(session, targets)
    _duplicates(session)
    return count


def _write(session, kind, rows, resolve, types, handlers):
    ids = {f"{kind}:{r['id']}": r for r in rows}
    old = {r.id: r for r in session.scalars(select(L).where(L.id.in_(ids)))}
    targets, changes, broken = set(), 0, 0
    for key, data in ids.items():
        row = old.get(key)
        if data.get("deleted_at"):
            if row:
                targets.add(row.duplicate_of)
                session.delete(row)
                changes += 1
            continue
        try:
            values = _values(kind, data, types, handlers)
        except ValueError:  # 有填成 2024-09-00 的，跳过这一条，不能让整批停住
            broken += 1
            continue
        customer = resolve(values["customer_raw"])
        same = row and row.customer == customer and row.exact_key == _exact_key(
            values["source"], values["base_reason"], values["served_on"], values.get("description_key"), customer)
        if same and not changed(row, values):
            continue
        if not row:
            row = L(id=key)
            session.add(row)
        targets.add(row.duplicate_of)
        for name, value in values.items():
            setattr(row, name, value)
        _assign(row, customer)
        changes += 1
    totals(session, targets)
    session.commit()
    if broken:
        log.warning("%s 有 %d 条日期无效，跳过", kind, broken)
    return changes


def _sync(session, cur, full, resolve):
    cur.execute("SELECT code, name FROM ops_work_task_types")
    types = {r["code"]: r["name"] for r in cur.fetchall()}
    handlers = _handlers(session, cur)
    cursor = customers._cursor(session, TASK_CURSOR)
    high = datetime.fromisoformat(cursor) if cursor and not full else None
    session.commit()
    task, filling = TASK, FILLING
    task_args = fill_args = ()
    if high:
        task += " AND updated_at >= %s"
        task_args = ((high.astimezone(BEIJING) - timedelta(hours=1)).replace(tzinfo=None),)
    if not full:
        filling += " AND submit_date >= %s"
        fill_args = (datetime.now(BEIJING).date() - timedelta(days=59),)
    counts = {}
    for kind, query, args in (("task", task, task_args), ("manual", MANUAL, ()), ("workhour", filling, fill_args)):
        counts[kind] = 0
        scan = full or kind == "manual"
        stale = set(session.scalars(select(L.id).where(L.id.like(kind + ":%")))) if scan else set()
        previous = len(stale)
        session.commit()
        for rows in pages(cur, query, args):
            counts[kind] += _write(session, kind, rows, resolve, types, handlers)
            if scan:
                stale.difference_update(f"{kind}:{r['id']}" for r in rows)
            if kind == "task":
                high = max(filter(None, [high, *(_at(r["updated_at"]) for r in rows)]))
        if scan:
            stale = guarded_deletions(kind, stale, previous)
            counts[kind] += remove(session, stale)
            session.commit()
    if full or counts["workhour"] or counts["manual"]:
        _duplicates(session)
    if high:
        customers._set_cursor(session, TASK_CURSOR, high.isoformat())
    session.commit()
    return counts


def sync_once(full=False, *, aliases=None):
    if not settings.ops_task_db_config_file:
        return {}
    try:
        with lock, db.SessionLocal() as session:
            if aliases is None:
                aliases = report_ops._aliases()
                if aliases is None:
                    log.warning("客户别名读取失败，跳过本轮工时同步")
                    return None
            resolve = matcher(session.scalars(select(CustomerProfile.name)), aliases)
            session.commit()
            with report_ops.readonly() as cur:
                if cur is not None:
                    counts = _sync(session, cur, full, resolve)
                    if any(counts.values()):
                        cache.clear()
                    return counts
    except Exception as exc:
        log.warning("工时同步失败，保留未读到的数据：%s", sensitive.trace(exc))
    return None
