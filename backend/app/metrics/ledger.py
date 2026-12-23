"""客户问题总表的本地来源、巡检和离线命令。"""
import argparse
import logging
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from uuid import UUID

from sqlalchemy import delete, func, inspect, or_, select, text

from app import customers, db, sensitive
from app.config import settings
from app.models import (Channel, Conversation, ConversationIssue, CustomerGroupLink, CustomerIssueLedger as L,
                        CustomerProfile, GroupName, ServiceRecord, Suggestion, Ticket)
from app.tickets.sla import utc
from . import cache, report_ops, worklog
from .common import Directory, day, midnight
from .issues import STATUS
from .ledger_names import matcher
from .ledger_store import batches, changed, chunks, digest, lock, now, release, remove, totals

log = logging.getLogger(__name__)


def _cutoffs(session):
    result = {}
    for model, at in ((Conversation, Conversation.opened_at), (ConversationIssue, ConversationIssue.first_at)):
        for gid, first in session.execute(select(model.group_id, func.min(at)).where(
                model.channel == Channel.WECOM).group_by(model.group_id)):
            result[gid] = min(result.get(gid, date.max), day(first))
    return result


def _numbers(session):
    # 只保留有单号的问题，避免加载所有会话。多条引用同一单时按时间、编号取第一条。
    links = {}
    for key, numbers in session.execute(select(L.id, L.ticket_numbers).where(
            L.source == "workbench", L.ticket_numbers.is_not(None)).order_by(L.happened_at, L.id)):
        for number in numbers.split("、"):
            links.setdefault(number, key)
    return links


def _issue(r, name, customer, eps, related=()):
    numbers = list(r.ticket_numbers or [])
    numbers.extend(sorted(set(related) - set(numbers)))
    return dict(id="issue:" + str(r.id), source="workbench", served_on=day(r.first_at), happened_at=utc(r.first_at),
                customer_raw=r.customer or "", customer=customer, channel=r.channel, group_id=r.group_id,
                group_name=name, product=r.product, module=r.module, category=r.category, summary=sensitive.mask(r.summary),
                resolution=sensitive.mask(r.resolution), status=STATUS[r.resolved], handler=r.handler, handler_raw=r.handler,
                first_response_seconds=r.first_response_seconds, ticket_numbers="、".join(numbers)[:255] or None,
                ep_numbers="、".join(eps[n] for n in numbers if eps.get(n))[:255] or None,
                source_updated_at=utc(r.created_at))


def _record(r, name, customer, cutoff):
    served = date.fromisoformat(r.served_on)
    lines = customers.group_lines(name)
    reason = None
    if "归纳失败" in (r.description or ""):
        reason = "vague"
    elif served >= cutoff.get(r.chat_id, date.max):
        reason = "taken_over"
    return dict(id=f"record:{r.id}", source="record", served_on=served, happened_at=midnight(served),
                customer_raw=r.customer_name or "", customer=customer, channel=Channel.WECOM, group_id=r.chat_id,
                group_name=name, product="数据中台" if "BD" in lines else "有数BI" if "BI" in lines else "",
                category=r.category or "", summary=sensitive.mask(r.description),
                resolution=sensitive.mask(r.solution) or None,
                status=customers.RESOLVED.get(r.resolved, "未登记"), handler=r.staff_name, handler_raw=r.staff_name,
                source_updated_at=r.source_updated_at, skip_reason=reason)


def _ticket(r, name, customer, directory, links):
    target = links.get(r.number)
    handler = directory.name(r.assignee_id)
    return dict(id="ticket:" + str(r.id), source="ticket", served_on=day(r.created_at), happened_at=utc(r.created_at),
                customer_raw=r.customer or "", customer=customer, channel=r.channel, group_id=r.group_id,
                group_name=name, product=r.product, module=r.module, category=r.category, summary=sensitive.mask(r.title),
                resolution=sensitive.mask(r.solution) or None, status="已解决" if r.status in ("closed", "solved") else "处理中",
                handler=handler, handler_raw=handler, ticket_numbers=r.number, ep_numbers=r.ep_number,
                source_updated_at=utc(r.updated_at), duplicate_of=target, skip_reason="linked" if target else None)


def _save_rows(session, values):
    old = {r.id: r for r in session.scalars(select(L).where(L.id.in_([v["id"] for v in values])))}
    invalid, touched, count = [], [], 0
    for v in values:
        # 来源原文另存一份：已有的行 status、resolution 可能按并入的运维任务改过，不拿来比对，由 totals 决定要不要改回。
        v["original_status"], v["original_resolution"] = v["status"], v["resolution"]
        v["skip_reason"] = v.get("skip_reason") or (None if v["customer"] else "no_customer")
        v["counted"] = not v["skip_reason"]
        row = old.get(v["id"])
        if row is None:
            session.add(L(**v))
            count += 1
            continue
        v = {k: value for k, value in v.items() if k not in ("status", "resolution")}
        if changed(row, v):
            touched.append(row.id)
            if row.counted and (not v["counted"] or row.customer != v["customer"] or row.served_on != v["served_on"]):
                invalid.append(row.id)
                row.work_minutes = None
            for k, value in v.items():
                setattr(row, k, value)
            row.synced_at = now()
        else:
            continue
        count += 1
    if invalid:
        release(session, invalid)
    if touched:
        totals(session, touched)
    return count


def replace_issues(session, conv, customer, issues):
    # 由 labeling._save 提交，不能在此处开启另一个事务。
    ids = ["issue:" + str(i) for i in session.scalars(select(ConversationIssue.id).where(
        ConversationIssue.conversation_id == conv.id))]
    for part in chunks(ids):
        release(session, part)
        session.execute(delete(L).where(L.id.in_(part)))
    session.execute(delete(ConversationIssue).where(ConversationIssue.conversation_id == conv.id))
    session.add_all(issues)
    session.flush()
    if not issues:
        return
    name = (customers.group_name(session, conv.channel, conv.group_id) or "")[:255]
    if any(w.strip() and w.strip() in name for w in settings.metrics_exclude_groups.split(",")):
        return
    numbers = {n for i in issues for n in i.ticket_numbers or []}
    eps = {}
    for part in chunks(numbers):
        eps.update(session.execute(select(Ticket.number, Ticket.ep_number).where(Ticket.number.in_(part))).all())
    _save_rows(session, [_issue(r, name, customer, eps) for r in issues])


def _related(session, rows):
    # 整理以后才建的工单，原来的 ticket_numbers 里还没有。从会话和提问两条路径补齐。
    convs, suggestions = defaultdict(set), {}
    for part in chunks({r.conversation_id for r in rows}):
        for cid, number in session.execute(select(Ticket.conversation_id, Ticket.number).where(
                Ticket.conversation_id.in_(part))):
            convs[cid].add(number)
    for part in chunks({UUID(k) for r in rows for k in r.suggestion_ids or []}):
        for sid, number in session.execute(select(Suggestion.id, Ticket.number).join(
                Ticket, Ticket.id == Suggestion.ticket_id).where(Suggestion.id.in_(part))):
            suggestions[str(sid)] = number
    return {r.id: convs[r.conversation_id] | {suggestions[k] for k in r.suggestion_ids or [] if k in suggestions}
            for r in rows}


def _sync_local(session, model, source, directory, resolve, cutoff, scope=None):
    """scope 为空时整表核对；否则是（更新时间列, 起点, 变了的群），只处理新改的行和这些群的行。"""
    links = _numbers(session) if model is Ticket else {}
    eps = dict(session.execute(select(Ticket.number, Ticket.ep_number)).all()) if model is ConversationIssue else {}
    seen, count = set(), 0
    started = now()
    filters, group = [], ServiceRecord.chat_id if model is ServiceRecord else model.group_id
    if scope:
        column, since, groups = scope
        filters = [or_(column >= since, group.in_(groups))]
    for rows in batches(session, model, *filters):
        related = _related(session, rows) if model is ConversationIssue else {}
        values = []
        for r in rows:
            key = (Channel.WECOM, r.chat_id) if model is ServiceRecord else (r.channel, r.group_id)
            fallback = r.group_name if model is Ticket else None
            if directory.excluded(key, fallback):
                continue
            name = (directory.names.get(key) or fallback or "")[:255]
            customer = directory.customers.get(key)
            if model is ServiceRecord:
                item = _record(r, name, customer or resolve(r.customer_name), cutoff)
            elif model is Ticket:
                item = _ticket(r, name, customer or resolve(r.customer), directory, links)
            else:
                item = _issue(r, name, customer, eps, related[r.id])
            values.append(item)
            seen.add(item["id"])
        count += _save_rows(session, values)
    mine = [L.source == source, L.synced_at <= started]
    if scope:
        # 原表里已经没有的，加上变了的群里这次没再写入的（改成测试群等）。
        prefix = {"workbench": "issue:"}.get(source, source + ":")
        stale = set(session.scalars(select(L.id).where(*mine)))
        stale.difference_update(prefix + str(i) for i in session.scalars(select(model.id)))
        stale.update(set(session.scalars(select(L.id).where(*mine, L.group_id.in_(groups)))) - seen)
    else:
        stale = set(session.scalars(select(L.id).where(*mine))) - seen
    return count + remove(session, stale)


# 上一轮各群的客户、群名、接手日期，用来找出哪些群变了。重启后为空，第一次有变化时整表核对一遍。
_groups = {}
MAX_GROUPS = 300


def _group_state(directory, cutoff):
    keys = {*directory.names, *directory.customers, *((Channel.WECOM, gid) for gid in cutoff)}
    return {key: (directory.customers.get(key), directory.names.get(key),
                  cutoff.get(key[1]) if key[0] == Channel.WECOM else None) for key in keys}


def _sync(full, aliases=None):
    with lock, db.SessionLocal() as session:
        profiles = set(session.scalars(select(CustomerProfile.name)))
        cutoff = _cutoffs(session)
        links = session.execute(select(CustomerGroupLink.channel, CustomerGroupLink.group_id,
                                       CustomerGroupLink.customer).order_by(CustomerGroupLink.channel,
                                                                            CustomerGroupLink.group_id)).all()
        i, r, t = ConversationIssue, ServiceRecord, Ticket
        latest = {name: session.execute(select(func.count(), func.max(column))).one()
                  for name, column in (("issues", i.created_at), ("records", r.source_updated_at),
                                       ("tickets", t.updated_at))}
        state = {
            "profiles": digest(sorted(profiles), settings.metrics_exclude_groups),
            "groups": digest(links, session.scalar(select(func.max(GroupName.updated_at)))),
            "cutoff": digest(cutoff),
            "issues": digest(latest["issues"]),
            "records": digest(customers._cursor(session, "ledger_records_revision"), latest["records"]),
            "tickets": digest(latest["tickets"]),
        }
        before = {k: customers._cursor(session, "ledger_" + k) for k in state}
        dirty = {k for k, v in state.items() if full or before[k] != v}
        if not dirty:
            return {}
        since = {k: customers._cursor(session, f"ledger_{k}_since") for k in latest}
        session.commit()
        if aliases is None:
            aliases = report_ops._aliases()
            if aliases is None:
                log.warning("客户别名读取失败，跳过本轮总表巡检")
                return {"aliases_failed": 1}
        resolve = matcher(profiles, aliases)
        directory = Directory(session)
        groups = _group_state(directory, cutoff)
        moved = {key[1] for key in groups.keys() | _groups.keys() if groups.get(key) != _groups.get(key)}
        everything = "profiles" in dirty or not _groups or len(moved) > MAX_GROUPS

        def scope(name, column, extra=()):
            # 起点往前多留两小时，补上来源里晚到的更新。
            if everything or before[name] is None or not since[name]:
                return None
            return column, datetime.fromisoformat(since[name]) - timedelta(hours=2), moved | set(extra)

        counts = {}
        if everything or moved or dirty & {"issues", "tickets"}:
            # 工单建在同一个群里，单号、研发单号变了只影响这个群的问题；新问题引用工单同理。
            fresh = {name: session.scalars(select(model.group_id).where(column >= part[1]).distinct()).all()
                     if (part := scope(name, column)) else ()
                     for name, model, column in (("issues", i, i.created_at), ("tickets", t, t.updated_at))}
            counts["workbench"] = _sync_local(session, i, "workbench", directory, resolve, cutoff,
                                              scope("issues", i.created_at, fresh["tickets"]))
            counts["ticket"] = _sync_local(session, t, "ticket", directory, resolve, cutoff,
                                           scope("tickets", t.updated_at, fresh["issues"]))
        if everything or moved or "records" in dirty:
            counts["record"] = _sync_local(session, r, "record", directory, resolve, cutoff,
                                           scope("records", r.source_updated_at))
        if "profiles" in dirty:
            counts["remapped"] = worklog.remap(session, resolve)
        if full:
            for rows in batches(session, L, L.source.in_(("workbench", "record", "ticket"))):
                totals(session, [row.id for row in rows])
        for k, v in state.items():
            customers._set_cursor(session, "ledger_" + k, v)
        for k, (_, last) in latest.items():
            if last:
                customers._set_cursor(session, f"ledger_{k}_since", utc(last).isoformat())
        session.commit()
        _groups.clear()
        _groups.update(groups)
        if full or any(counts.values()):
            cache.clear()
        return counts


def sweep():
    return _sync(False)


def reconcile(*, external=True, rebuild=False):
    # 外部工时与本地重算必须使用同一份别名，失败时也不推进七鱼游标。
    aliases = report_ops._aliases()
    if aliases is None:
        log.warning("客户别名读取失败，跳过本轮总表核对")
        return {"aliases_failed": 1}
    counts = {}
    if external:
        try:
            customers.reconcile_records(prune=not rebuild)
        except Exception as exc:
            log.warning("七鱼全量核对失败：%s", sensitive.trace(exc))
            counts["qiyu_failed"] = 1
        work = worklog.sync_once(full=True, aliases=aliases)
        counts.update(work if work is not None else {"worklog_failed": 1})
    counts.update(_sync(True, aliases))
    from . import ledger_match
    ledger_match.prepare()
    log.info("客户问题总表核对：%s", counts)
    return counts


def rebuild():
    # 不调用 init_db，避免运行旧版本仍在用的其他表的数据迁移和 DDL。
    with db.engine.begin() as conn:
        if not inspect(conn).has_table("service_records"):
            db.Base.metadata.create_all(conn)
        else:
            L.__table__.create(conn, checkfirst=True)
            if "customer_name" not in {c["name"] for c in inspect(conn).get_columns("service_records")}:
                conn.execute(text("ALTER TABLE service_records ADD COLUMN customer_name VARCHAR(255)"))
    return reconcile(rebuild=True)


def _stats(session):
    for row in session.execute(select(L.source, L.counted, L.skip_reason, func.count()).group_by(
            L.source, L.counted, L.skip_reason)):
        print(*row, sep="\t")
    d = Directory(session)
    cutoff = _cutoffs(session)
    old = Counter()
    for ch, gid, count in session.execute(select(ConversationIssue.channel, ConversationIssue.group_id,
            func.count()).group_by(ConversationIssue.channel, ConversationIssue.group_id)):
        old[d.customers.get((ch, gid))] += count
    for gid, served in session.execute(select(ServiceRecord.chat_id, ServiceRecord.served_on)).yield_per(750):
        if date.fromisoformat(served) < cutoff.get(gid, date.max):
            old[d.customers.get((Channel.WECOM, gid))] += 1
    for ch, gid, raw, group in session.execute(select(Ticket.channel, Ticket.group_id, Ticket.customer, Ticket.group_name)):
        if not d.excluded((ch, gid), group):
            for name in {d.customers.get((ch, gid)), raw}:
                old[name] += 1
    new = dict(session.execute(select(L.customer, func.count()).where(L.counted.is_(True)).group_by(L.customer)).all())
    print("客户\t旧清单（含工单，接手前群记录）\t总表计入（均不含临时会话）")
    for name in sorted(filter(None, set(old) | set(new))):
        print(name, old[name], new.get(name, 0), sep="\t")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("rebuild", "match", "stats", "names"))
    parser.add_argument("--limit", type=int)
    parser.add_argument("--workers", type=int, default=1, help="同时问几次模型，只在补历史时调大")
    args = parser.parse_args()
    if args.command == "rebuild":
        print(rebuild())
    elif args.command == "match":
        from . import ledger_match
        print(ledger_match.sweep(args.limit, args.workers))
    else:
        with db.SessionLocal() as session:
            if args.command == "stats":
                _stats(session)
            else:
                for raw, name, count in session.execute(select(L.customer_raw, L.customer, func.count()).where(
                        L.source.in_(("workhour", "task"))).group_by(L.customer_raw, L.customer)):
                    if raw != name:
                        print(raw, name or "未匹配", count, sep="\t")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # SQLAlchemy 的异常文本可能附带参数，容器日志中只保留错误类型。
        raise SystemExit("总表命令失败：" + sensitive.trace(exc)) from None
