"""客户清单。列表、预览和导出共用群绑定、接手日期和未整理会话的判断。"""
from collections import defaultdict
from datetime import date

from sqlalchemy import and_, func, or_, select, tuple_

from app import customers
from app.models import (Channel, ConversationIssue, CustomerProfile, Message, ServiceRecord, Suggestion,
                        Ticket)
from app.tickets.sla import utc
from .common import (Directory, FINISHED, S, WORKBENCH, day, distribution, first_reply, handler, middle,
                     midnight, reply_at, rounds, seconds)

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
    filters = (period.where(Message.sent_at), or_(*groups), Suggestion.status.in_(FINISHED))
    for row, conv in rounds(session, directory, *extra, conditions=filters):
        if conv and conv.id in pending:
            grouped[conv.id].append(row)
    return grouped


def pending_ids(session, period, customer):
    directory = Directory(session)
    keys = [key for key, name in directory.customers.items() if name == customer]
    return list(_unlabeled(session, directory, period, keys))


def _records(session, directory, period, keys, *, details=False):
    ids = [gid for ch, gid in keys if ch == Channel.WECOM]
    if not ids:
        return
    # 不限查询时段，逐群找第一次接手的北京时间日期。同一天的七鱼记录也不能再算。
    cutoff = {}
    for gid in ids:
        convs = directory.by_group.get((Channel.WECOM, gid))
        if convs:
            cutoff[gid] = day(convs[0].opened_at)
    i = ConversationIssue
    for gid, first in session.execute(select(i.group_id, func.min(i.first_at)).where(
            i.channel == Channel.WECOM, i.group_id.in_(ids)).group_by(i.group_id)):
        cutoff[gid] = min(cutoff.get(gid, date.max), day(first))
    r = ServiceRecord
    fields = [r.id, r.category, r.resolved, r.staff_name, func.substr(r.description, 1, 60).label("description"),
              func.substr(r.solution, 1, 80).label("solution")] if details else []
    query = select(r.chat_id, r.served_on, *fields).where(
        r.chat_id.in_(ids), r.served_on >= period.start.isoformat(), r.served_on <= period.end.isoformat())
    for rec in session.execute(query):
        served = date.fromisoformat(rec.served_on)
        if served < cutoff.get(rec.chat_id, date.max):
            yield rec, midnight(served)


def _tickets(session, directory, period, keys, *, names=None, details=False):
    t = Ticket
    extra = [t.id, t.title, t.status, t.assignee_id, t.product, t.module, t.category,
             func.substr(t.solution, 1, 80).label("solution")] if details else []
    query = select(t.channel, t.group_id, t.group_name, t.customer, t.created_at, t.number, t.ep_number,
                   *extra).where(period.where(t.created_at))
    if names is not None:
        query = query.where(or_(t.customer.in_(names), tuple_(t.channel, t.group_id).in_(keys)))
    for row in session.execute(query):
        if not directory.excluded((row.channel, row.group_id), row.group_name):
            yield row


def customer_list(session, period, q):
    directory = Directory(session)
    query = q.strip().casefold()
    names = None
    if query:
        all_names = set(session.scalars(select(CustomerProfile.name))) | set(directory.customers.values())
        names = {n for n in all_names if query in n.casefold()}
    keys = [k for k, n in directory.customers.items() if names is None or n in names]
    data = {}

    def add(name, field, at):
        if not name or (names is not None and name not in names):
            return
        entry = data.setdefault(name, dict(customer=name, issues=0, records=0, tickets=0, last_at=None))
        if at is not None:
            entry[field] += 1
            entry["last_at"] = max(entry["last_at"] or utc(at), utc(at))

    for name in names or ():
        add(name, None, None)
    i = ConversationIssue
    for ch, gid, at in session.execute(select(i.channel, i.group_id, i.first_at).where(
            period.where(i.first_at), tuple_(i.channel, i.group_id).in_(keys))):
        add(directory.customers[ch, gid], "issues", at)
    for rows in _unlabeled(session, directory, period, keys).values():
        r = rows[-1]
        add(directory.customers[r.channel, r.group_id], "issues", r.at)
    for rec, at in _records(session, directory, period, keys):
        add(directory.customers[Channel.WECOM, rec.chat_id], "records", at)
    for t in _tickets(session, directory, period, keys, names=names):
        for name in {directory.customers.get((t.channel, t.group_id)), t.customer}:
            add(name, "tickets", t.created_at)
    ordered = sorted(data.values(), key=lambda r: (-r["issues"] - r["records"], -r["tickets"], r["customer"]))
    if query:
        ordered = ordered[:30]
    for row in ordered:
        row["groups"] = _groups(directory, row["customer"])
    return {"customers": ordered}


def _item(key, source, at, channel, group_name, product="", module="", category="", summary="", resolution="",
          status="", handler=None, response=None, ticket=None, ep=None):
    return dict(id=key, source=source, date=day(at).isoformat(), at=utc(at), channel=channel.value if channel else None,
                group_name=group_name or "", product=product or "", module=module or "", category=category or "",
                summary=summary or "", resolution=resolution or "", status=status, handler=handler,
                first_response_seconds=response, ticket=ticket, ep=ep)


def _workbench(session, directory, period, keys, pending, tickets):
    i = ConversationIssue
    for r in session.execute(select(
            i.id, i.first_at, i.channel, i.group_id, i.product, i.module, i.category, i.summary, i.resolution,
            i.resolved, i.handler, i.first_response_seconds, i.ticket_numbers).where(
                period.where(i.first_at), tuple_(i.channel, i.group_id).in_(keys))):
        yield _item("issue:" + str(r.id), "workbench", r.first_at, r.channel,
                    directory.names.get((r.channel, r.group_id)), r.product, r.module, r.category, r.summary,
                    r.resolution, STATUS[r.resolved], r.handler, r.first_response_seconds), r.ticket_numbers or []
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
        "records": sum(r["source"] == "record" for r in items),
    }


def preview(session, period, customer, records):
    d = Directory(session)
    keys = [k for k, n in d.customers.items() if n == customer]
    p = CustomerProfile
    profile = session.execute(select(p.level, p.business_status, p.purchased, p.maintenance)
                              .where(p.name == customer)).one_or_none()
    pending = _unlabeled(session, d, period, keys, details=True)
    related = []
    if pending:
        ids = {r.ticket_id for rows in pending.values() for r in rows if r.ticket_id}
        related = session.execute(select(Ticket.id, Ticket.conversation_id, Ticket.number).where(
            or_(Ticket.conversation_id.in_(pending), Ticket.id.in_(ids))).order_by(Ticket.number)).all()
    workbench = list(_workbench(session, d, period, keys, pending, related))
    used = {n for _, numbers in workbench for n in numbers}
    ep = dict(session.execute(select(Ticket.number, Ticket.ep_number).where(Ticket.number.in_(used))).all())
    items = []
    for row, numbers in workbench:
        row["ticket"] = "、".join(numbers) or None
        row["ep"] = "、".join(ep[n] for n in numbers if ep.get(n)) or None
        items.append(row)
    if records:
        for rec, at in _records(session, d, period, keys, details=True):
            name = d.names.get((Channel.WECOM, rec.chat_id))
            lines = customers.group_lines(name)
            product = "数据中台" if "BD" in lines else "有数BI" if "BI" in lines else ""
            items.append(_item(f"record:{rec.id}", "record", at, Channel.WECOM, name, product,
                               category=rec.category, summary=rec.description, resolution=rec.solution,
                               status=customers.RESOLVED.get(rec.resolved, "—"), handler=rec.staff_name))
    for t in _tickets(session, d, period, keys, names=[customer], details=True):
        if t.number not in used:
            items.append(_item("ticket:" + str(t.id), "ticket", t.created_at, t.channel,
                               d.names.get((t.channel, t.group_id)) or t.group_name, t.product, t.module, t.category,
                               t.title, t.solution, "已解决" if t.status in ("closed", "solved") else "处理中",
                               d.name(t.assignee_id), ticket=t.number, ep=t.ep_number))
    items.sort(key=lambda r: (r["at"], r["id"]), reverse=True)
    return dict(customer=customer, start=period.start, end=period.end, groups=_groups(d, customer),
                profile=dict(level=profile.level if profile else None, business_status=profile.business_status if profile else None,
                             purchased=profile.purchased or [] if profile else [], maintenance=profile.maintenance or [] if profile else []),
                summary=summarize(items), unlabeled=len(pending), items=items)
