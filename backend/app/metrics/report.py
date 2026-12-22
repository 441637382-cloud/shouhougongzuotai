"""维保报告快照。问题和清单共用同一次 preview，明细只用来做统计和挑选写作素材。"""
import re
from collections import Counter
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import func, select, tuple_

from app import sensitive
from app.models import Channel, ConversationIssue, ConversationLabel, CustomerIssueLedger as L, CustomerProfile, Staff
from app.tickets.worktime import BEIJING
from . import issues, report_ops
from .common import Period
from .export import _public_text, _text

FALLBACK_HOURS = 0.5
HOURS = {
    "使用咨询": 0.5, "产品咨询": 0.5, "业务咨询": 0.5, "其他": 0.5, "未分类": 0.5,
    "任务排查": 1, "产品排查": 1, "功能异常": 1, "性能问题": 1, "运维服务": 1,
    "会议沟通": 1, "功能增强": 1, "体验优化": 1, "故障处理": 2, "部署与集成支持": 2,
}


class ReportPeriod(Period):
    max_days = 400


def today():
    return datetime.now(BEIJING).date()


def suggested(session, customer):
    now = today()
    entries = session.scalar(select(CustomerProfile.maintenance).where(CustomerProfile.name == customer))
    dates = {}
    for item in entries or ():
        if not isinstance(item, dict):
            continue
        for key in ("next_expire", "expire"):
            try:
                expiry = date.fromisoformat(item.get(key))
            except (ValueError, TypeError):
                continue
            if expiry.year == 1:
                continue
            dates.setdefault(expiry, item.get("source"))
            break
    if not dates:
        return dict(start=now - timedelta(days=364), end=now, basis="近一年（没查到维保到期日）")
    expiry = min((d for d in dates if d >= now - timedelta(days=90)), default=max(dates))
    try:
        last_year = expiry.replace(year=expiry.year - 1)
    except ValueError:  # 闰日
        last_year = expiry.replace(year=expiry.year - 1, day=28)
    source = f"（{dates[expiry]}）" if dates[expiry] else ""
    start, end = last_year + timedelta(days=1), min(expiry, now)
    if start > end:  # 到期日还在一年以后（多年合同、刚续过）：这一期还没开始，就给近一年
        return dict(start=now - timedelta(days=364), end=now, basis=f"近一年（维保到期 {expiry}{source}还早）")
    return dict(start=start, end=end, basis=f"维保到期 {expiry}{source}往前一年")


def support_hours(data, standards):
    hours = {s["category"]: s["hours"] for s in standards}
    other = hours.get("其他", FALLBACK_HOURS)
    linked = {c["key"]: c["count"] for c in data["issues"].get("task_linked", [])}
    return sum(max(0, c["count"] - linked.get(c["key"], 0)) * hours.get(c["key"], other)
               for c in data["issues"]["by_category"])


def default_hidden(data):
    i = data["issues"]
    hidden = []
    known = i["total"] - i.get("unknown", 0)
    if not known or (i["resolved"] + i["partial"]) / known < .8:
        hidden.append("resolve")
    if i["first_response_median"] is None or i["first_response_median"] > 1800 or i["first_response_count"] < 5:
        hidden.append("first_response")
    if i["positive_feedback"] < 3:
        hidden.append("positive")
    return hidden


_URL = re.compile(r"(?i)(?:[a-z]+://|www\.)[^\s，。；、！？（）<>]+|"
                  r"[\w.%+-]+@[\w.-]+\.[a-z]+|"
                  r"(?:[\w-]+\.)+(?:com|cn|net|org|io|internal|local)\b(?::\d+)?(?:/[^\s，。；、]*)?", re.ASCII)
_PRIVATE = re.compile(
    r"(?i)(?:\bGD-\d{6}-\d{3}|(?:EP|工单)(?:编号|号)?\s*[:：#-]?\s*[A-Z0-9_-]*\d[A-Z0-9_-]*)"
    r"|(?:账号|帐号|用户名|端口|密码|口令|password|token|密钥)\s*[:：=为是]?\s*[\w.@+/=-]+"
    r"|(?:[¥￥]\s*[\d,.]+|[\d,.]+\s*(?:万|亿)?元)",
    re.ASCII,  # \w 只认英文数字，否则「账号密码后恢复登录」会把后面的中文整句吃掉
)


def cleaner(names=()):
    """旧系统自由文本、模型输入输出和 Word 共用。人名只用于本次去除，不写入快照。"""
    staff = sorted({name for name in names if name and len(name) >= 2}, key=len, reverse=True)
    people = re.compile("|".join(map(re.escape, staff))) if staff else None

    def clean(value, ep=None):
        text = _text(str(value or "")).strip()
        text = _URL.sub("", text)
        text = sensitive.mask(_public_text(text, ep))
        text = _PRIVATE.sub("", text)
        if people:
            text = people.sub("服务团队", text)
        # 「超时」不删：查询超时、任务超时是技术问题本身，删了句子就变了意思；不写响应超时靠提示词约束
        return (text.replace("待跟进", "持续跟进").replace("未解决", "持续跟进")
                .replace("漏回", "").replace("投诉", "").strip())

    return clean


def _positive(session, period, groups):
    keys = [(Channel(g["channel"]), g["group_id"]) for g in groups]
    if not keys:
        return 0
    i, label = ConversationIssue, ConversationLabel
    return session.scalar(select(func.count(func.distinct(i.conversation_id)))
                          .join(label, label.conversation_id == i.conversation_id)
                          .where(label.feedback == "positive", period.where(i.first_at),
                                 tuple_(i.channel, i.group_id).in_(keys)))


def _statistics(session, period, preview, groups):
    summary, rows = preview["summary"], preview["items"]
    stats = {k: summary[k] for k in ("total", "resolved", "partial", "pending", "workbench", "records", "workhours", "unknown", "tickets", "tasks",
                                     "first_response_median", "by_category", "by_product")}
    from .ledger_store import chunks
    categories = {r["id"]: r["category"] or "未分类" for r in rows if r["source"] in ("workbench", "record")}
    linked = Counter()
    for ids in chunks(categories):
        linked.update(categories[key] for key in session.scalars(select(L.duplicate_of).where(
            L.source == "task", L.duplicate_of.in_(ids)).distinct()))
    stats["task_linked"] = [dict(key=k, count=n) for k, n in linked.most_common()]
    times = [r["first_response_seconds"] for r in rows if r["source"] == "workbench"
             and r["first_response_seconds"] is not None]
    modules = Counter((r["product"], r["module"]) for r in rows if r["product"] and r["module"])
    counts = Counter(r["date"][:7] for r in rows)
    months = []
    month = period.start.replace(day=1)
    while month <= period.end:
        key = month.isoformat()[:7]
        months.append(dict(month=key, count=counts[key]))
        month = (month + timedelta(days=31)).replace(day=1)
    stats.update(first_response_count=len(times), first_response_within_10min=sum(s <= 600 for s in times),
                 by_month=months, by_module=[dict(product=p, module=m, count=n)
                                            for (p, m), n in modules.most_common(10)],
                 handlers=len({r["handler"] for r in rows if r["handler"]}),
                 positive_feedback=_positive(session, period, groups))
    return stats


def collect(session, customer, period, records):
    preview = issues.preview(session, period, customer, records, tasks=False)
    groups = [g for g in preview["groups"] if not g["group_id"].startswith("single:")]
    stats = _statistics(session, period, preview, groups)
    profiles = set(session.scalars(select(CustomerProfile.name)))
    names = set(session.scalars(select(Staff.name)))
    names.update(r["handler"] for r in preview["items"] if r["handler"])
    tasks = report_ops.completed(session, customer, period)
    session.commit()  # 查旧库、调用模型时都不占用工作台连接
    clean = cleaner(names)
    ops = report_ops.collect(customer, profiles, period, clean, tasks)
    data = dict(customer=customer, start=period.start.isoformat(), end=period.end.isoformat(),
                generated_at=datetime.now(timezone.utc).isoformat(), profile=preview["profile"],
                groups=[dict(channel=g["channel"], group_name=g["group_name"]) for g in groups],
                issues=stats, ops=ops, standards=[dict(category=c["key"], hours=HOURS.get(c["key"], FALLBACK_HOURS))
                                                  for c in stats["by_category"]])
    return data, preview["items"], clean
