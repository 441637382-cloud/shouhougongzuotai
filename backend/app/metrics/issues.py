"""客户清单。列表、预览和导出共用群绑定、接手日期和未整理会话的判断。"""
from collections import defaultdict

from sqlalchemy import and_, func, or_, select

from app.models import CustomerIssueLedger as L, CustomerProfile, Message, Suggestion, Ticket
from app.tickets.sla import utc
from .ledger_store import chunks
from .common import (Directory, FINISHED, S, WORKBENCH, day, distribution, first_reply, handler, middle,
                     reply_at, rounds, seconds)

STATUS = {"resolved": "已解决", "partial": "部分解决", "pending": "待跟进"}


def _groups(directory, customer):
    return [directory.group(key) for key, name in directory.customers.items() if name == customer]


def _unlabeled(session, directory, period, keys, *, details=False):
    # 期间有已回或随会话关闭的提问，才给一行临时记录。清单按提问时间，允许会话在更早的时候开始。
    pending = {c.id: c for key in keys for c in directory.by_group.get(key, ()) if c.status not in ("ok", "skip")}
    grouped = defaultdict(list)
    if not pending:
        return grouped
    extra = []
    if details:
        extra = [func.substr(Suggestion.question, 1, 60).label("question"),
                 func.substr(Suggestion.final_content, 1, 80).label("final_content")]
    # 没整理的会话大多是这两天的，只取它们所在的群、从各群最早那段会话开始之后的提问；
    # 别的轮次对不上这些会话，取出来也会丢掉（一年的客户列表原来要过几千条）。
    since = {}
    for c in pending.values():
        key = c.channel, c.group_id
        since[key] = min(since.get(key, utc(c.opened_at)), utc(c.opened_at))
    groups = [and_(Message.channel == ch, Message.group_id == gid, Message.sent_at >= at)
              for (ch, gid), at in since.items()]
    for start in range(0, len(groups), 300):
        filters = (period.where(Message.sent_at), or_(*groups[start:start + 300]), Suggestion.status.in_(FINISHED))
        for row, conv in rounds(session, directory, *extra, conditions=filters):
            if conv and conv.id in pending:
                grouped[conv.id].append(row)
    return grouped


def _no_issues(directory, pending):
    # 重新整理失败、但还留着上次整理结果的会话，清单照旧用那些问题，不再加临时记录。
    return {cid: rows for cid, rows in pending.items() if not directory.convs[cid].issue_count}


def pending_ids(session, period, customer):
    directory = Directory(session)
    keys = [key for key, name in directory.customers.items() if name == customer]
    return list(_unlabeled(session, directory, period, keys))


def _filters(period, records, tasks):
    filters = [L.counted.is_(True), L.served_on.between(period.start, period.end)]
    if not records:
        filters.append(L.source.not_in(("record", "task", "workhour")))
    elif not tasks:
        filters.append(L.source != "task")
    return filters


def customer_list(session, period, q, records=True, tasks=True):
    directory = Directory(session)
    query = q.strip().casefold()
    names = None
    if query:
        all_names = set(session.scalars(select(CustomerProfile.name))) | set(directory.customers.values())
        names = {n for n in all_names if query in n.casefold()}
    keys = [k for k, n in directory.customers.items() if names is None or n in names]
    data = {}

    def add(name, field, at, count=1):
        if not name or (names is not None and name not in names):
            return
        entry = data.setdefault(name, dict(customer=name, issues=0, records=0, tickets=0, last_at=None))
        if at is not None:
            entry[field] += count
            entry["last_at"] = max(entry["last_at"] or utc(at), utc(at))

    for name in names or ():
        add(name, None, None)
    stats = select(L.customer, L.source, func.count(), func.max(L.happened_at)).where(
        *_filters(period, records, tasks)).group_by(L.customer, L.source)
    for name, source, count, at in session.execute(stats):
        field = {"workbench": "issues", "ticket": "tickets"}.get(source, "records")
        add(name, field, at, count)
    for rows in _no_issues(directory, _unlabeled(session, directory, period, keys)).values():
        r = rows[-1]
        add(directory.customers[r.channel, r.group_id], "issues", r.at)
    ordered = sorted(data.values(), key=lambda r: (-r["issues"] - r["records"], -r["tickets"], r["customer"]))
    if query:
        ordered = ordered[:30]
    for row in ordered:
        row["groups"] = _groups(directory, row["customer"])
    return {"customers": ordered}


def _item(key, source, at, channel, group_name, product="", module="", category="", summary="", resolution="",
          status="", handler=None, response=None, ticket=None, ep=None, work_minutes=None):
    return dict(id=key, source=source, date=day(at).isoformat(), at=utc(at), channel=channel.value if channel else None,
                group_name=group_name or "", product=product or "", module=module or "", category=category or "",
                summary=(summary or "")[:60], resolution=(resolution or "")[:80], work_minutes=work_minutes,
                status=status, handler=handler,
                first_response_seconds=response, ticket=ticket, ep=ep)


def _temporary(directory, pending, tickets):
    for cid, rows in pending.items():
        c = directory.convs[cid]
        first, reply = rows[0], first_reply(rows)
        last = max((r for r in rows if r.status in WORKBENCH), key=lambda r: reply_at(r) or utc(r.at), default=None)
        ids = {r.ticket_id for r in rows if r.ticket_id}
        numbers = [t.number for t in tickets if t.conversation_id == cid or t.id in ids]
        yield _item("conv:" + str(cid), "workbench", first.at, c.channel, directory.names.get((c.channel, c.group_id)),
                    summary=first.question, resolution=last.final_content if last else "",
                    status="待跟进" if any(r.status == S.CLOSED for r in rows) else "已解决",
                    handler=handler(rows, directory.first_handler_name(c)),
                    response=seconds(first.at, reply) if reply else None), numbers


def summarize(items):
    return {
        "total": len(items), "resolved": sum(r["status"] == "已解决" for r in items),
        "partial": sum(r["status"] == "部分解决" for r in items),
        "pending": sum(r["status"] in ("待跟进", "处理中") for r in items),
        "by_category": distribution(r["category"] or "未分类" for r in items),
        "by_product": distribution(r["product"] or "未分类" for r in items),
        "first_response_median": middle([r["first_response_seconds"] for r in items
                                         if r["source"] == "workbench" and r["first_response_seconds"] is not None]),
        "tickets": sum(r["source"] == "ticket" for r in items),
        "workbench": sum(r["source"] == "workbench" for r in items),
        "unknown": sum(r["status"] == "未登记" for r in items),
        "tasks": sum(r["source"] == "task" for r in items),
        "workhours": sum(r["source"] == "workhour" for r in items),
        "records": sum(r["source"] == "record" for r in items),
    }


def preview(session, period, customer, records=True, tasks=True):
    d = Directory(session)
    keys = [k for k, n in d.customers.items() if n == customer]
    p = CustomerProfile
    profile = session.execute(select(p.level, p.business_status, p.purchased, p.maintenance)
                              .where(p.name == customer)).one_or_none()
    unlabeled = _unlabeled(session, d, period, keys, details=True)
    pending = _no_issues(d, unlabeled)
    related = {}
    for field, values in ((Ticket.conversation_id, pending),
                          (Ticket.id, {r.ticket_id for rows in pending.values() for r in rows if r.ticket_id})):
        for part in chunks(values):
            for t in session.execute(select(Ticket.id, Ticket.conversation_id, Ticket.number, Ticket.ep_number)
                                     .where(field.in_(part))):
                related[t.number] = t
    workbench = list(_temporary(d, pending, [related[n] for n in sorted(related)]))
    used = {n for _, numbers in workbench for n in numbers}
    ep = {n: t.ep_number for n, t in related.items()}
    items = []
    for row, numbers in workbench:
        row["ticket"] = "、".join(numbers) or None
        row["ep"] = "、".join(ep[n] for n in numbers if ep.get(n)) or None
        items.append(row)
    query = select(L.id, L.source, L.happened_at, L.channel, L.group_name, L.product, L.module, L.category,
                   func.substr(L.summary, 1, 60), func.substr(L.resolution, 1, 80), L.status, L.handler,
                   L.first_response_seconds, L.ticket_numbers, L.ep_numbers, L.work_minutes).where(
                       L.customer == customer, *_filters(period, records, tasks))
    for r in session.execute(query):
        if r.source != "ticket" or r.ticket_numbers not in used:
            items.append(_item(*r))
    items.sort(key=lambda r: (r["at"], r["id"]), reverse=True)
    return dict(customer=customer, start=period.start, end=period.end, groups=_groups(d, customer),
                profile=dict(level=profile.level if profile else None, business_status=profile.business_status if profile else None,
                             purchased=profile.purchased or [] if profile else [], maintenance=profile.maintenance or [] if profile else []),
                summary=summarize(items), unlabeled=len(unlabeled), items=items)
