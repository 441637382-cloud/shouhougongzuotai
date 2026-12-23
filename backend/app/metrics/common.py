"""看板、会话整理和客户清单共用的时间、群和轮次口径。"""
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from functools import cached_property
from math import ceil
from statistics import median

from fastapi import HTTPException
from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from app.ai import reflow
from app.ai.worker import RECALLED_REASON
from app.config import settings
from app.models import (DEV_TEAM, Channel, Conversation, ConversationHandler, ConversationLabel, CustomerGroupLink, GroupName,
                        Message, Staff, Suggestion, SuggestionStatus, Team)
from app.tickets.sla import utc
from app.tickets.worktime import BEIJING

S = SuggestionStatus
WORKBENCH = {S.ADOPTED, S.EDITED}
REPLIED = WORKBENCH | {S.ANSWERED}
FINISHED = REPLIED | {S.CLOSED}
CHANNELS = {Channel.WECOM: "企业微信", Channel.DINGTALK: "钉钉", Channel.FEISHU: "飞书", Channel.POPO: "泡泡"}


PRODUCT_LABELS = {"bi": "有数", "zs": "知数", "ed": "数据中台", "mixed": "混合或未识别"}


def product_key(products):
    return products[0] if products and len(products) == 1 and products[0] in PRODUCT_LABELS else "mixed"


class Reply:
    """看板、采纳统计、每周清单共用。老记录没记生成时机的，按有没有建议正文算。"""

    def __init__(self, row):
        self.kind = row.reply_kind or "answer"
        self.answer = row.status in WORKBENCH and self.kind == "answer"
        suggested = bool(row.suggested) if hasattr(row, "suggested") else bool(row.content)
        ready = row.ai_ready if row.ai_ready is not None else suggested
        self.answer_ai = self.answer and ready
        self.late = self.answer and not ready
        self.adoption = reflow.adoption_kind(row) if self.answer_ai else None
        self.adopted = self.answer_ai and reflow.adopted(row)
        # 转交、转人工、建单不一定发过答复；转交后又回答的只算一次。
        special = row.missed in ("transfer", "escalated", "ticket")
        self.missed_base = self.answer_ai or (special and suggested)
        # 没答上只算 AI 写好了建议的：正式答复没用上，或有建议仍转交、转工单。AI 没写出建议就转交的不算。
        self.missed = bool(row.missed) and self.missed_base


def channel_name(ch):
    # 以后再接新渠道，忘了加名字也只是显示英文代号，不会让整页指标报错。
    return CHANNELS.get(ch, getattr(ch, "value", ch))


def day(at):
    return utc(at).astimezone(BEIJING).date()


def midnight(d):
    return datetime.combine(d, time.min, BEIJING).astimezone(timezone.utc)


@dataclass(frozen=True)
class Period:
    start: date
    end: date
    max_days = 366

    def __post_init__(self):
        if not 0 <= (self.end - self.start).days < self.max_days:
            raise HTTPException(422, f"结束日期不能早于开始日期，含首尾两天最多选 {self.max_days} 天")
        try:
            # 留出上个对比期和右开边界，避免日期超出可表示的范围。
            midnight(self.start - timedelta(days=self.days))
            midnight(self.end + timedelta(days=1))
        except OverflowError as exc:
            raise HTTPException(422, "日期超出可选范围") from exc

    @property
    def days(self):
        return (self.end - self.start).days + 1

    @cached_property
    def since(self):
        return midnight(self.start)

    @cached_property
    def until(self):
        return midnight(self.end + timedelta(days=1))

    def contains(self, at):
        return at is not None and self.since <= utc(at) < self.until

    def where(self, column):
        return and_(column >= self.since, column < self.until)


def ratio(n, total):
    return n / total if total else None


def middle(values):
    return median(values) if values else None


def p90(values):
    return sorted(values)[ceil(len(values) * .9) - 1] if values else None


def seconds(start, end):
    return max(0, int((utc(end) - utc(start)).total_seconds()))


def distribution(values):
    return [{"key": k, "count": n} for k, n in Counter(values).most_common()]


def eligible(conv, now):
    return conv.ended_at is not None or utc(conv.opened_at) <= now - timedelta(hours=48)


class Directory:
    """一次读完这些小表。按当前群绑定和人员分组统计，避免挨个群查库。"""

    def __init__(self, session: Session):
        self.keywords = tuple(w.strip() for w in settings.metrics_exclude_groups.split(",") if w.strip())
        # 和 customers.group_name 一样，人工填写的优先，否则取最近一条有群名的消息。
        latest = select(Message.channel, Message.group_id, Message.group_name, func.row_number().over(
            partition_by=(Message.channel, Message.group_id),
            order_by=(Message.sent_at.desc(), Message.id.desc())).label("rn")
        ).where(Message.group_name.is_not(None)).subquery()
        self.names = {(ch, gid): name for ch, gid, name in session.execute(
            select(latest.c.channel, latest.c.group_id, latest.c.group_name).where(latest.c.rn == 1))}
        self.names.update({(ch, gid): name for ch, gid, name in session.execute(
            select(GroupName.channel, GroupName.group_id, GroupName.name))})
        self.customers = {(ch, gid): customer for ch, gid, customer in session.execute(
            select(CustomerGroupLink.channel, CustomerGroupLink.group_id, CustomerGroupLink.customer))
            if customer and not self.excluded((ch, gid))}
        self.teams = dict(session.execute(select(Team.id, Team.name).where(
            Team.name != DEV_TEAM).order_by(Team.sort, Team.name)).all())
        self.staff = {s.id: s for s in session.execute(select(Staff.id, Staff.name, Staff.team_id))}
        self.by_name = {s.name: s for s in self.staff.values()}

        self.convs = {}
        self.by_group = defaultdict(list)
        self.handlers = defaultdict(list)
        h = ConversationHandler
        for cid, sid in session.execute(select(h.conversation_id, h.staff_id).where(h.assist.is_(False))  # 协助的人不算接待
                                        .order_by(h.conversation_id, h.assigned_at, h.staff_id)):
            self.handlers[cid].append(sid)
        for conv in session.execute(select(
            Conversation.id, Conversation.channel, Conversation.group_id, Conversation.opened_at,
            Conversation.ended_at, Conversation.started_by,
            ConversationLabel.status, ConversationLabel.feedback, ConversationLabel.signature, ConversationLabel.attempts,
            ConversationLabel.issue_count,
        ).outerjoin(ConversationLabel, ConversationLabel.conversation_id == Conversation.id)
                .order_by(Conversation.opened_at, Conversation.id)):
            key = (conv.channel, conv.group_id)
            if not self.excluded(key):
                self.convs[conv.id] = conv
                self.by_group[key].append(conv)

    def excluded(self, key, fallback=None):
        return any(word in (self.names.get(key) or fallback or "") for word in self.keywords)

    def group(self, key):
        return {"channel": key[0].value, "group_id": key[1], "group_name": self.names.get(key) or ""}

    def name(self, staff_id):
        return self.staff[staff_id].name if staff_id in self.staff else None

    def owners(self, conv):
        return [self.staff[i] for i in self.handlers.get(conv.id, ()) if i in self.staff]

    def first_handler_name(self, conv):
        owners = self.owners(conv)
        return owners[0].name if owners else None

    def team_ids(self, conv):
        return {s.team_id for s in self.owners(conv) if s.team_id in self.teams}

    def match(self, key, at):
        # 两段会话交界时刚好同一秒，归到后开的一段，一轮只算一次。
        at = utc(at)
        for c in reversed(self.by_group.get(key, ())):
            if utc(c.opened_at) <= at and (c.ended_at is None or at <= utc(c.ended_at)):
                return c
        return None


def rounds(session, directory, *columns, conditions=()):
    """按客户消息时间取轮次。看板才取采纳等字段，清单只为未整理的轮次取问答。"""
    s, m = Suggestion, Message
    query = (select(s.id, s.message_id, m.channel, m.group_id, m.sent_at.label("at"),
                    s.status, s.sent_at, s.handled_at, s.handled_by, s.ticket_id, s.auto_dismissed,
                    (func.coalesce(s.reason, "") == RECALLED_REASON).label("recalled"), *columns)
             .join(m, m.id == s.message_id).where(s.status != S.MERGED, m.recalled_at.is_(None), *conditions)
             .order_by(m.sent_at, m.id))
    for row in session.execute(query):
        key = row.channel, row.group_id
        if directory.excluded(key) or (row.auto_dismissed and row.recalled):
            continue
        yield row, directory.match(key, row.at)


def reply_at(row):
    if row.status in REPLIED:
        at = (row.sent_at if row.status in WORKBENCH else None) or row.handled_at
        return utc(at) if at else None
    return None


def first_reply(rows):
    return min((at for r in rows if (at := reply_at(r)) is not None), default=None)


def handler(rows, fallback):
    names = Counter(r.handled_by.strip() for r in rows if (r.handled_by or "").strip() not in ("", "AI"))
    return names.most_common(1)[0][0] if names else fallback
