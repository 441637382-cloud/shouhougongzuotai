"""按各自的发生时间统计知识、工单、发送任务。"""
from collections import Counter, defaultdict

from sqlalchemy import or_, select

from app.models import (AlertEvent, CandidateStatus, Channel, EvalResult, EvalRun, KnowledgeCandidate,
                        Message, SendAgent, SendStatus, SendTask, Suggestion, Ticket)
from app.monitor import SCAN_HINT
from app.tickets.sla import utc
from .common import channel_name, distribution, middle, p90, ratio, seconds


def knowledge(session, directory, period):
    # 候选知识和评测不跟看板的渠道、组筛选。能追到来源群的候选也排除测试群。
    k, c = KnowledgeCandidate, CandidateStatus
    rows = session.execute(select(k.status, k.auto_state, k.created_at, k.synced_at, k.group_name,
                                  Message.channel, Message.group_id, Ticket.channel.label("ticket_channel"),
                                  Ticket.group_id.label("ticket_group"), Ticket.group_name.label("ticket_name"))
                           .outerjoin(Suggestion, Suggestion.id == k.suggestion_id)
                           .outerjoin(Message, Message.id == Suggestion.message_id)
                           .outerjoin(Ticket, Ticket.id == k.ticket_id)
                           .where(or_(period.where(k.created_at), period.where(k.synced_at))))
    statuses = Counter()
    approved_auto = synced = 0
    for r in rows:
        key = (r.channel, r.group_id) if r.group_id else (r.ticket_channel, r.ticket_group)
        if directory.excluded(key, r.group_name or r.ticket_name):
            continue
        if period.contains(r.created_at):
            statuses[r.status] += 1
            approved_auto += r.status == c.APPROVED and r.auto_state == "auto"
        synced += period.contains(r.synced_at)
    runs = session.execute(select(EvalRun.id, EvalRun.finished_at, EvalRun.set_version, EvalRun.total)
                           .where(EvalRun.status == "done", period.where(EvalRun.finished_at))
                           .order_by(EvalRun.finished_at)).all()
    passed = Counter(session.scalars(select(EvalResult.run_id).where(
        EvalResult.run_id.in_([r.id for r in runs]), EvalResult.passed.is_(True))))
    evaluations = [{"at": utc(r.finished_at), "set_version": r.set_version, "total": r.total,
                    "passed": passed[r.id], "pass_rate": ratio(passed[r.id], r.total)} for r in runs]
    return {"candidates": sum(statuses.values()), "approved": statuses[c.APPROVED], "auto_approved": approved_auto,
            "pending_review": statuses[c.PENDING], "rejected": statuses[c.REJECTED], "retired": statuses[c.RETIRED],
            "synced": synced, "eval": evaluations}


def tickets(session, directory, period, team, channel):
    t = Ticket
    query = select(t.channel, t.group_id, t.group_name, t.kind, t.product, t.status, t.created_at,
                   t.closed_at, t.first_breached, t.resolve_breached, t.ep_filed_at, t.ep_state_code)
    if team:
        query = query.where(t.team_id == team)
    if channel:
        query = query.where(t.channel == channel)
    rows = [t for t in session.execute(query) if not directory.excluded((t.channel, t.group_id), t.group_name)]
    created = [t for t in rows if period.contains(t.created_at)]
    closed = [t for t in rows if period.contains(t.closed_at)]
    filed = [t for t in rows if period.contains(t.ep_filed_at)]
    done = [t for t in filed if t.ep_state_code in (3, 4, 8)]
    return {
        "created": len(created), "closed": len(closed), "open": sum(t.status != "closed" for t in rows),
        "close_median": middle([seconds(t.created_at, t.closed_at) for t in closed]),
        "first_breached": sum(t.first_breached for t in created),
        "resolve_breached": sum(t.resolve_breached for t in created),
        "by_kind": distribution(t.kind for t in created), "by_product": distribution(t.product for t in created),
        "ep": {"filed": len(filed), "closed": len(done), "open": len(filed) - len(done),
               "close_median": middle([seconds(t.ep_filed_at, t.closed_at) for t in done if t.closed_at])},
    }, created


def sending(session, directory, period, channel):
    t, s = SendTask, SendStatus
    query = select(t.channel, t.group_id, t.group_name, t.agent_id, t.status, t.created_at, t.claimed_at,
                   t.finished_at, t.auto_retries, t.recall_status).where(
                       period.where(t.created_at), t.status.in_([s.SENT, s.FAILED, s.MANUAL]))
    if channel:
        query = query.where(t.channel == channel)
    tasks = defaultdict(list)
    for task in session.execute(query):
        if directory.excluded((task.channel, task.group_id), task.group_name):
            continue
        key = (task.agent_id or "") if task.channel == Channel.WECOM else task.channel.value
        tasks[task.channel, key].append(task)

    names = dict(session.execute(select(SendAgent.agent_id, SendAgent.account_name)).all())
    alerts = Counter()
    if channel in (None, Channel.WECOM):
        events = session.scalars(select(AlertEvent.keys).where(
            AlertEvent.kind == "problem", period.where(AlertEvent.created_at), AlertEvent.body.contains(SCAN_HINT)))
        for keys in events:
            for key in set(keys or []):
                if key.startswith("send_agent:"):
                    alerts[key.removeprefix("send_agent:")] += 1
        for agent in alerts:  # 电脑整天没登录，可能一次也没领到任务
            tasks.setdefault((Channel.WECOM, agent), [])
    rows = []
    for (ch, key), group in sorted(tasks.items()):
        name = channel_name(ch)
        if ch == Channel.WECOM:
            name = names.get(key) or key or "未指定电脑"
        counts = Counter(t.status for t in group)
        times = [seconds(t.claimed_at, t.finished_at) for t in group if t.claimed_at and t.finished_at]
        waits = [seconds(t.created_at, t.claimed_at) for t in group if t.claimed_at]
        rows.append({
            "key": key, "name": name, "channel": ch.value, "tasks": len(group), "sent": counts[s.SENT],
            "failed": counts[s.FAILED], "manual": counts[s.MANUAL], "success_rate": ratio(counts[s.SENT], len(group)),
            "median_seconds": middle(times), "p90_seconds": p90(times), "queue_median_seconds": middle(waits),
            "auto_retries": sum(t.auto_retries or 0 for t in group),
            "scan_alerts": alerts[key] if ch == Channel.WECOM else 0,
            "recalls": sum(bool(t.recall_status) for t in group),
        })
    return {"rows": rows}, ratio(sum(r["sent"] for r in rows), sum(r["tasks"] for r in rows))
