"""运营指标。会话按开始日、轮次按客户提问日、问题按首次提及日，三者独立落到日历上。"""
import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from sqlalchemy import Text, func, select, type_coerce

from app import cards
from app.config import settings
from app.models import ConversationIssue, ConversationJoin, CustomerNote, Message, OPEN_SUGGESTION, Suggestion
from app.tickets import worktime
from app.tickets.sla import utc
from . import activity
from .common import (Directory, Period, PRODUCT_LABELS, REPLIED, Reply, S, WORKBENCH, day, eligible, first_reply,
                     channel_name, middle, p90, product_key, ratio, reply_at, rounds, seconds)


def _work(start, end):
    return max(0, worktime.work_seconds_between(start, end, settings.ticket_holidays, settings.ticket_workdays))


def _overdue(row, minutes, now):
    if row.status == S.CLOSED:
        return "closed_unreplied"
    at = utc(row.at).astimezone(worktime.BEIJING)
    if not worktime.START <= at.time() < worktime.END or not worktime.is_workday(
            at.date(), settings.ticket_holidays, settings.ticket_workdays):
        return None
    if row.status in OPEN_SUGGESTION:
        return "open_unreplied" if _work(at, now) > minutes * 60 else None
    reply = reply_at(row)
    return "late" if reply and _work(at, reply) > minutes * 60 else None


def _self_knowledge(row):
    knowledge = row.knowledge
    if isinstance(knowledge, str):
        # 按原文取回，没有引用的（大多数）不用逐条解析 JSON；PostgreSQL 驱动会直接给解析好的列表。
        if '"cited": true' not in knowledge and '"cited":true' not in knowledge:
            return False
        knowledge = json.loads(knowledge)
    return any(isinstance(k, dict) and k.get("cited") and (
        k.get("kind") in ("workbench", "history") or str(k.get("source_id") or "").startswith(cards.CARD_PREFIX)
    ) for k in knowledge or [])


class Totals:
    """同一条会话或轮次同时记入总数、每天和各个分组。"""

    def __init__(self):
        self.counts = dict.fromkeys(("conversations", "rounds", "replied", "workbench", "answers", "adopted",
                                     "exact", "missed", "late", "overdue"), 0)
        self.first = []
        self.resolve = []
        self.products = Counter()

    def conversation(self, first, resolve):
        self.counts["conversations"] += 1
        if first is not None:
            self.first.append(first)
        if resolve is not None:
            self.resolve.append(resolve)

    def reply(self, row, reply, *, count_missed=True):
        self.counts["replied"] += row.status in REPLIED
        self.counts["workbench"] += row.status in WORKBENCH
        self.counts["answers"] += reply.answer_ai
        self.counts["adopted"] += reply.adopted
        self.counts["exact"] += reply.adoption == "exact"
        self.counts["missed"] += count_missed and reply.missed
        self.counts["late"] += reply.late

    def values(self):
        return {**self.counts, "first_response_median": middle(self.first)}

    def breakdown(self, key, label, team=None):
        return {"key": str(key), "label": label, "team": team, **self.values(),
                "first_response_p90": p90(self.first), "resolve_median": middle(self.resolve)}


def _response(work, natural, missing, key):
    return {"median": middle(work), "p90": p90(work), "natural_median": middle(natural),
            "natural_p90": p90(natural), "count": len(work), key: missing}


def _buckets(times, unreplied):
    labels = ["5 分钟内", "5–30 分钟", "30 分钟–2 小时", "2 小时以上", "没回复"]
    counts = [0, 0, 0, 0, unreplied]
    for t in times:
        counts[0 if t <= 300 else 1 if t <= 1800 else 2 if t <= 7200 else 3] += 1
    return [{"label": label, "count": count} for label, count in zip(labels, counts)]


def _topics(current, previous):
    result = {}
    for kind, counts in current.items():
        old = previous[kind]
        keys = sorted(counts.keys() | old.keys(), key=lambda k: (-counts[k], -old[k], k))
        if kind == "modules":
            keys = keys[:15]
        result[kind] = [
            {**({"product": k[0], "module": k[1]} if kind == "modules" else {"key": k}),
             "count": counts[k], "prev": old[k]} for k in keys]
    return result


class Dashboard:
    def __init__(self, directory, period, now, minutes):
        self.directory = directory
        self.period, self.now, self.minutes = period, now, minutes
        self.total = Totals()
        self.daily = {period.start + timedelta(days=i): Totals() for i in range(period.days)}
        self.channels, self.teams, self.people = (defaultdict(Totals) for _ in range(3))
        self.groups = set()
        self.customers = {}
        self.labels = dict.fromkeys(("labeled", "pending", "failed"), 0)
        self.topics = {k: Counter() for k in ("products", "modules", "categories")}
        self.natural_first, self.natural_resolve = [], []
        self.unreplied = self.open = 0
        self.overdue = dict.fromkeys(("late", "open_unreplied", "closed_unreplied"), 0)
        self.late_groups = {}
        self.ai = dict.fromkeys(("suggested", "confident", "exact", "minor", "major", "unused",
                                 "via_chat", "dismissed_auto", "dismissed_manual", "reopened"), 0)
        self.ai.update(answers=0, answers_ai=0, adopted=0, same_meaning=0, late=0, followups=0,
                       reply_kinds=dict.fromkeys(("answer", "ack", "hold", "ask"), 0),
                       direct_kinds=dict.fromkeys(("answer", "ack", "hold", "ask"), 0),
                       unused_reasons=dict.fromkeys(("wrong", "long", "context", "promise", "style", "late", "other", "none"), 0))
        self.raw_adopted = self.raw_missed = 0
        self.by_product = defaultdict(Totals)
        self.group_rounds, self.group_missed = Counter(), Counter()
        self.missed = dict.fromkeys(("total", "rewritten", "own", "transfer", "escalated", "ticket"), 0)
        self.own = dict.fromkeys(("suggestions", "replied", "adopted"), 0)

    def customer(self, key, at):
        customer = self.directory.customers.get(key)
        if customer not in self.customers:
            self.customers[customer] = dict(customer=customer, groups=set(), conversations=0, rounds=0, issues=0,
                                            tickets=0, times=[], overdue=0, positive=0, negative=0, last_at=utc(at))
        entry = self.customers[customer]
        if key[1]:
            entry["groups"].add(key)
        entry["last_at"] = max(entry["last_at"], utc(at))
        return entry

    def shared(self, conv, at):
        yield self.total
        yield self.daily[day(at)]
        if conv:
            yield self.channels[conv.channel]
            for team in self.directory.team_ids(conv):
                yield self.teams[team]

    def conversation(self, conv, rows):
        key = conv.channel, conv.group_id
        self.groups.add(key)
        entry = self.customer(key, conv.opened_at)
        entry["conversations"] += 1
        if eligible(conv, self.now):
            field = {"ok": "labeled", "skip": "labeled", "failed": "failed"}.get(conv.status, "pending")
            self.labels[field] += 1
        if conv.status == "ok" and conv.feedback in ("positive", "negative"):
            entry[conv.feedback] += 1
        first = resolve = None
        if not conv.started_by and rows:
            reply = first_reply(rows)
            if reply:
                first = int(_work(rows[0].at, reply))
                self.natural_first.append(seconds(rows[0].at, reply))
                entry["times"].append(first)
            else:
                self.unreplied += 1
        if conv.ended_at:
            resolve = int(_work(conv.opened_at, conv.ended_at))
            self.natural_resolve.append(seconds(conv.opened_at, conv.ended_at))
        else:
            self.open += 1
        for group in self.shared(conv, conv.opened_at):
            group.conversation(first, resolve)
        for owner in self.directory.owners(conv):
            self.people[owner.name].conversation(first, resolve)

    def record_overdue_group(self, key, at, kind):
        d = self.directory
        if key not in self.late_groups:
            latest = d.by_group.get(key)
            self.late_groups[key] = dict(**d.group(key), customer=d.customers.get(key), late=0, unreplied=0,
                                         last_at=utc(at), assignee=d.first_handler_name(latest[-1]) if latest else None)
        entry = self.late_groups[key]
        entry["late" if kind == "late" else "unreplied"] += 1
        entry["last_at"] = max(entry["last_at"], utc(at))

    def record_round(self, row, conv):
        ai = self.ai
        ai["reopened"] += bool(row.reopened_by)
        if row.status == S.DISMISSED:
            ai["dismissed_auto" if row.auto_dismissed else "dismissed_manual"] += 1
            return
        reply = Reply(row)
        key = row.channel, row.group_id
        self.group_rounds[key] += 1
        product = self.by_product[product_key(row.products)]
        product.counts["rounds"] += 1
        product.reply(row, reply)
        # 旧口径照旧规则算：工作台发出的和 AI 建议不像（大改、未用）都记没答上，收到、稍等、追问也算。
        # 上线时补记把这些行的 missed 清掉了，所以不能只看 missed。
        raw_adoption = (row.adoption or ("exact" if row.status == S.ADOPTED else "major")) if row.status in WORKBENCH else None
        self.raw_missed += bool(row.missed) or raw_adoption in ("major", "unused")
        if reply.missed:
            self.group_missed[key] += 1
            self.missed["total"] += 1
            if row.missed in self.missed and row.missed != "total":
                self.missed[row.missed] += 1
        ai["suggested"] += bool(row.suggested)
        ai["confident"] += bool(row.can_answer and row.confidence in ("high", "medium"))
        if row.status in WORKBENCH:
            self.raw_adopted += raw_adoption in ("exact", "minor")
            ai["reply_kinds"][reply.kind] += 1
            ai["via_chat"] += row.via_chat
            ai["answers"] += reply.answer
            ai["answers_ai"] += reply.answer_ai
            ai["late"] += reply.late
            ai["followups"] += reply.answer and bool(row.has_ack)
            ai["adopted"] += reply.adopted
            ai["same_meaning"] += reply.adopted and reply.adoption not in ("exact", "minor")
            if reply.adoption:
                ai[reply.adoption] += 1
                if reply.adoption in ("major", "unused"):
                    ai["unused_reasons"][row.unused_reason or "none"] += 1
        elif row.status == S.ANSWERED and row.reply_kind:
            ai["direct_kinds"][row.reply_kind] += 1
        if _self_knowledge(row):
            self.own["suggestions"] += 1
            self.own["replied"] += reply.answer_ai
            self.own["adopted"] += reply.adopted
        overdue = _overdue(row, self.minutes, self.now)
        if overdue:
            self.overdue[overdue] += 1
            if conv:
                self.record_overdue_group(key, row.at, overdue)
        for group in self.shared(conv, row.at):
            group.counts["rounds"] += 1
            group.counts["overdue"] += bool(overdue)
            group.reply(row, reply)
        if conv:
            entry = self.customer(key, row.at)
            entry["rounds"] += 1
            entry["overdue"] += bool(overdue)
            # 需要承接的轮次和漏回归会话负责人，实际回复归回话的人。
            for owner in self.directory.owners(conv):
                counts = self.people[owner.name].counts
                counts["rounds"] += 1
                counts["overdue"] += bool(overdue)
            name = (row.handled_by or "").strip()
            if name and name != "AI" and row.status in REPLIED:
                self.people[name].reply(row, reply, count_missed=False)
            # 转给同事求助后可能由别人回答，没答上仍记在求助人名下。
            missed_by = (row.missed_by or name).strip()
            if reply.missed and missed_by and missed_by != "AI":
                self.people[missed_by].counts["missed"] += 1

    def issue(self, r):
        self.topics["products"][r.product] += 1
        if r.module:
            self.topics["modules"][r.product, r.module] += 1
        if r.category:
            self.topics["categories"][r.category] += 1
        self.daily[day(r.first_at)].products[r.product] += 1
        self.customer((r.channel, r.group_id), r.first_at)["issues"] += 1

    def breakdown(self):
        d = self.directory
        people = []
        for name, counts in self.people.items():
            staff = d.by_name.get(name)
            people.append(counts.breakdown(staff.id if staff else name, name,
                                           d.teams.get(staff.team_id) if staff else None))
        return {
            "channel": [v.breakdown(k.value, channel_name(k)) for k, v in self.channels.items()],
            "team": [self.teams[k].breakdown(k, name) for k, name in d.teams.items() if k in self.teams],
            "person": sorted(people, key=lambda r: (-r["rounds"], r["label"])),
        }

    def add_activity(self, session, team, channel):
        self.knowledge = activity.knowledge(session, self.directory, self.period)
        self.tickets, created = activity.tickets(session, self.directory, self.period, team, channel)
        self.sending, self.success = activity.sending(session, self.directory, self.period, channel)
        for t in created:
            self.customer((t.channel, t.group_id), t.created_at)["tickets"] += 1

    def kpis(self):
        n = self.total.counts
        return dict(conversations=n["conversations"], groups=len(self.groups),
                    customers=len({self.directory.customers[g] for g in self.groups if g in self.directory.customers}),
                    rounds=n["rounds"], workbench_reply_rate=ratio(n["workbench"], n["replied"]),
                    adoption_rate=ratio(n["adopted"], n["answers"]), exact_rate=ratio(n["exact"], n["answers"]),
                    adoption_rate_raw=ratio(self.raw_adopted, n["workbench"]),
                    ai_missed_rate_raw=ratio(self.raw_missed, n["rounds"]),
                    ai_late_rate=ratio(n["late"], self.ai["answers"]),
                    first_response_median=middle(self.total.first), resolve_median=middle(self.total.resolve),
                    overdue=n["overdue"],
                    # 和旧口径同一个分母（所有要回复的提问），分子只算 AI 写好了建议、我们正式答复没用上的和转交的
                    ai_missed_rate=ratio(n["missed"], n["rounds"]),
                    knowledge_added=self.knowledge["approved"], tickets_created=self.tickets["created"],
                    send_success_rate=self.success)

    def product_rows(self):
        rows = []
        for key, label in PRODUCT_LABELS.items():
            if key not in self.by_product:
                continue
            group = self.by_product[key]
            n = group.counts
            rows.append(dict(key=key, label=label, rounds=n["rounds"], replied=n["replied"], workbench=n["workbench"],
                             answers=n["answers"], adopted=n["adopted"], adoption_rate=ratio(n["adopted"], n["answers"]),
                             missed=n["missed"], missed_rate=ratio(n["missed"], n["rounds"]), late=n["late"],
                             direct=n["replied"] - n["workbench"]))
        return rows

    def missed_groups(self, session):
        groups = self.group_missed.most_common(20)
        customers = self.directory.customers
        names = {customers[key] for key, _ in groups if key in customers}
        notes = dict(session.execute(select(CustomerNote.customer, func.count()).where(
            CustomerNote.customer.in_(names), CustomerNote.kind == "note").group_by(CustomerNote.customer)).all()) if names else {}
        return [dict(**self.directory.group(key), customer=customers.get(key), missed=n, rounds=self.group_rounds[key],
                     notes=notes.get(customers[key], 0) if key in customers else None) for key, n in groups]

    def details(self, previous, transfers):
        n, own = self.total.counts, self.own
        own["adoption_rate"] = ratio(own["adopted"], own["replied"])
        own["others_adoption_rate"] = ratio(n["adopted"] - own["adopted"], n["answers"] - own["replied"])
        groups = sorted(self.late_groups.values(), key=lambda g: (g["late"] + g["unreplied"], g["last_at"]), reverse=True)
        customers = sorted(self.customers.values(), key=lambda r: (r["rounds"], r["last_at"]), reverse=True)[:50]
        for row in customers:
            row["groups"] = len(row["groups"])
            row["first_response_median"] = middle(row.pop("times"))
        return {
            "labels": self.labels, "products": self.product_rows(),
            "knowledge": self.knowledge, "tickets": self.tickets, "sending": self.sending,
            "daily": [{"date": d, **v.values(), "products": dict(v.products)} for d, v in self.daily.items()],
            "breakdown": self.breakdown(),
            "response": {
                "first_response": _response(self.total.first, self.natural_first, self.unreplied, "unreplied"),
                "resolve": _response(self.total.resolve, self.natural_resolve, self.open, "open"),
                "buckets": _buckets(self.natural_first, self.unreplied),
            },
            "overdue": {"threshold_minutes": self.minutes, **self.overdue, "groups": groups[:20]},
            "ai": {**self.ai, "rounds": n["rounds"], "workbench_replies": n["workbench"], "missed": self.missed,
                   "transfers": transfers, "self_knowledge": own},
            "topics": {**_topics(self.topics, previous.topics), "unlabeled": self.labels["pending"] + self.labels["failed"]},
            "customers": customers,
        }


def build(session, period, team, channel, minutes):
    now = datetime.now(timezone.utc)
    directory = Directory(session)
    prev = Period(period.start - timedelta(days=period.days), period.start - timedelta(days=1))
    current, previous = (Dashboard(directory, p, now, minutes) for p in (period, prev))
    selected = {c.id: c for c in directory.convs.values() if (not channel or channel == c.channel)
                and (not team or team in directory.team_ids(c))}
    # 开在区间内的会话，可能到区间外才出现第一轮或第一次回复。多取到会话结束，轮次计数仍按提问日。
    opened = [c for c in selected.values() if prev.since <= utc(c.opened_at) < period.until]
    through = max([period.until] + [utc(c.ended_at) if c.ended_at else now for c in opened])
    grouped = defaultdict(list)
    s = Suggestion
    for row, conv in rounds(session, directory, s.adoption, s.via_chat, s.missed, s.missed_by, s.reopened_by,
                            s.reply_kind, s.ai_ready, s.same_meaning, s.unused_reason, s.products,
                            (func.length(s.short_reply) > 0).label("has_short"),
                            (func.length(s.ack_content) > 0).label("has_ack"),
                            s.can_answer, s.confidence, type_coerce(s.knowledge, Text).label("knowledge"),
                            (func.length(s.content) > 0).label("suggested"),
                            conditions=(Message.sent_at >= prev.since, Message.sent_at <= through)):
        if conv:
            if conv.id not in selected:
                continue
            if row.status != S.DISMISSED:
                grouped[conv.id].append(row)
        elif team or channel:
            continue
        if utc(row.at) < period.until:
            (current if period.contains(row.at) else previous).record_round(row, conv)
    for conv in opened:
        (current if period.contains(conv.opened_at) else previous).conversation(conv, grouped[conv.id])
    i = ConversationIssue
    for r in session.execute(select(i.conversation_id, i.channel, i.group_id, i.first_at, i.product, i.module, i.category)
                             .where(i.first_at >= prev.since, i.first_at < period.until)):
        if r.conversation_id in selected:
            (current if period.contains(r.first_at) else previous).issue(r)
    transfers = sum(cid in selected for cid in session.scalars(
        select(ConversationJoin.conversation_id).where(period.where(ConversationJoin.at),
                                                       ConversationJoin.kind != "leave")))  # 结束自己那份不算转人
    previous.add_activity(session, team, channel)
    current.add_activity(session, team, channel)
    old = previous.kpis()
    kpis = {k: {"value": v, "prev": old[k]} for k, v in current.kpis().items()}
    return dict(start=period.start, end=period.end, prev_start=prev.start, prev_end=prev.end, generated_at=now,
                teams=[{"id": str(k), "name": name} for k, name in directory.teams.items()],
                kpis=kpis, missed_groups=current.missed_groups(session), **current.details(previous, transfers))
