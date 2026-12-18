"""会话监控（12-16，泡泡 #39 何焕鑫、#41 范建伟）：一段时间里进来的会话，几点进、分给谁、回没回、有没有报警。

像七鱼「智能监控」那样每行一个会话，所有技术支持都能看。别人的群只给群名、人和时间，
自己能看的群（管理员看全部）才带客户最后一句话、能点进聊天。

口径：
- 进来：这段时间里开始的会话，或之前就开着、这段时间里客户又发了要处理的消息的会话。
  进来时间取会话开始时间（之前就开着的取这段时间里客户第一条要处理的消息）。
- 下班时间：不在工作时间里（tickets/worktime.py：工作日 9:00–18:30，节假日、调休按 ticket_holidays/ticket_workdays）。
- 回没回：这段时间里客户要回的消息，我方回了没有。工作台发出、直接在企业微信/钉钉/飞书里回的都算；
  AI 或人标了「无需回复」的不算要回。
- 报警，时长都按工作时间算（下班时间发来的从下一个上班时间起算），和运营指标的超时口径一致：
  - 坐席零回复：客户问了，这次会话里我方一句没回，并且会话已结束、或第一条已经等过「响应超时」的时长。
  - 响应超时：有消息超过 N 分钟才回、到现在还没回，或会话结束时都没回。
  - 会话超时：从进来到最后一条消息（客户发的或我方回的）超过 M 小时，即一个问题来回拖得久。
    同事聊完常不点「结束」（12-16 线上今天 60 个会话 55 个开着），所以不算到现在、也不看点结束的时间，
    只是开着不算超时；之前就开着的会话从这段时间里客户第一条要处理的消息算，不从会话最初开始算。
- 测试群（群名含 metrics_exclude_groups 里的词）不列。
"""
import time as clock
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from threading import Lock
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app import quotes
from app.ai.worker import RECALLED_REASON
from app.channels.wecom import single
from app.config import settings
from app.models import (OPEN_SUGGESTION, Conversation, ConversationHandler, ConversationJoin, ConversationTakeover,
                        CustomerGroupLink, GroupName, Message, MessageType, Staff, Suggestion, SuggestionStatus, Team)
from app.tickets import worktime
from app.tickets.sla import utc
from .common import REPLIED, reply_at

S = SuggestionStatus
BEIJING = worktime.BEIJING
RANGES = ("today", "offhours", "yesterday", "day")
CACHE_SECONDS = 15  # 页面半分钟刷一次，好几个人同时开着也只算一遍
_cache: dict = {}
_lock = Lock()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _holidays():
    return settings.ticket_holidays, settings.ticket_workdays


def _workday(d: date) -> bool:
    return worktime.is_workday(d, *_holidays())


def _work(start, end) -> int:
    return int(max(0, worktime.work_seconds_between(start, end, *_holidays())))


def off_hours(at) -> bool:
    local = utc(at).astimezone(BEIJING)
    return not (_workday(local.date()) and worktime.START <= local.time() < worktime.END)


def _at(d: date, t: time) -> datetime:
    return datetime.combine(d, t, BEIJING).astimezone(timezone.utc)


def _last_workday(before: date) -> date:
    d = before - timedelta(days=1)
    for _ in range(60):  # 春节这种长假也够
        if _workday(d):
            return d
        d -= timedelta(days=1)
    return d


@dataclass(frozen=True)
class Window:
    since: datetime
    until: datetime  # 不含；今天、正在下班时间里取到现在
    label: str


def window(kind: str, day: date | None, now: datetime) -> Window:
    local = now.astimezone(BEIJING)
    today = local.date()
    if kind == "today":
        return Window(_at(today, time.min), now, "今天")
    if kind == "yesterday":
        day, kind = today - timedelta(days=1), "day"
    if kind == "day":
        if day is None:
            raise HTTPException(422, "请选日期")
        if day > today:
            raise HTTPException(422, "不能选以后的日子")
        until = min(now, _at(day + timedelta(days=1), time.min))
        return Window(_at(day, time.min), until, f"{day.month}月{day.day}日")
    if kind == "offhours":
        # 最近一段下班时间：上班时看「上个工作日 18:30 到今天 9:00」，下班时看「这次下班到现在」
        working = _workday(today) and worktime.START <= local.time() < worktime.END
        if working:
            start_day, end = _last_workday(today), _at(today, worktime.START)
        else:
            after_work = _workday(today) and local.time() >= worktime.END
            start_day, end = (today if after_work else _last_workday(today)), now
        since = _at(start_day, worktime.END)
        end_local = end.astimezone(BEIJING)
        label = f"{start_day.month}月{start_day.day}日 18:30 下班后到" + (
            "现在" if end == now else f"{end_local.month}月{end_local.day}日 9:00 上班")
        return Window(since, end, label)
    raise HTTPException(422, "范围只能是今天、下班留言、昨天或某一天")


def _excluded(name: str | None) -> bool:
    words = [w.strip() for w in settings.metrics_exclude_groups.split(",") if w.strip()]
    return any(w in (name or "") for w in words)


def _preview(msg_type, content) -> str:
    if msg_type != MessageType.TEXT:
        return content or ""
    text = " ".join(quotes.own_text(content or "").split())
    return text if len(text) <= 60 else text[:60] + "…"


def _handlers(session: Session, conv_ids: list) -> dict:
    """每个会话正在处理的人：(成员, 负责哪个组那一份, 分到他手上的时间)，先分到的在前。
    已结束的会话留着最后结束的那几位；中途结束了自己那份的人不在名单里。"""
    h = ConversationHandler
    out = defaultdict(list)
    for i in range(0, len(conv_ids), 500):
        for row in session.execute(select(h.conversation_id, h.staff_id, h.team_id, h.assigned_at)
                                   .where(h.conversation_id.in_(conv_ids[i:i + 500]), h.assist.is_(False))  # 协助的人不算分给谁
                                   .order_by(h.assigned_at, h.staff_id)):
            out[row.conversation_id].append(row)
    return out


def _how(session: Session, conv_ids: list) -> dict:
    """每个人手上那一份是怎么来的：{(会话, 成员): [(时间, 说法)]}。自动按规则分的没有记录，显示「分到」。
    12-18 泡泡 #74 魏璐璐：会话被同事转回来，监控页只写「分到」，看不出是谁转的。"""
    out = defaultdict(list)
    j, t = ConversationJoin, ConversationTakeover
    for i in range(0, len(conv_ids), 500):
        ids = conv_ids[i:i + 500]
        for r in session.execute(select(j.conversation_id, j.staff_id, j.kind, j.by_id, j.by_name, j.from_name, j.at)
                                 .where(j.conversation_id.in_(ids), j.staff_id.is_not(None))):
            if r.kind == "transfer":
                how = "自己接过来" if r.by_id == r.staff_id else f"{r.by_name} 转来"
            elif r.kind == "away_switch":
                how = f"{r.from_name or '原来的人'}不在线转来"
            elif r.kind == "invite":
                how = "自己加入" if r.by_id == r.staff_id else f"{r.by_name or '同事'} 拉进来"
            elif r.kind in ("ai_add", "ai_switch"):
                how = "AI 按分工分到"
            else:
                continue
            out[(r.conversation_id, r.staff_id)].append((utc(r.at), how))
        for r in session.execute(select(t.conversation_id, t.by_id, t.from_name, t.at)
                                 .where(t.conversation_id.in_(ids), t.by_id.is_not(None))):
            out[(r.conversation_id, r.by_id)].append((utc(r.at), f"从{r.from_name}手上接过来"))
    return out


def _how_now(records: list, assigned_at) -> str | None:
    """分到他手上那一刻（前后 2 秒内）的记录。"""
    if assigned_at is None:
        return None
    at = utc(assigned_at)
    near = [(abs((when - at).total_seconds()), how) for when, how in records]
    near = [x for x in near if x[0] <= 2]
    return min(near)[1] if near else None


def _names(session: Session, keys: set, known: set = frozenset()) -> dict:
    """群名：人工填的优先，否则这个群最近一条带群名的消息。known 是已经从这段时间的消息里拿到群名的，不再翻历史。"""
    if not keys:
        return {}
    gids = {g for _, g in keys}
    missing = {g for _, g in keys - known}
    latest = select(Message.channel, Message.group_id, Message.group_name, func.row_number().over(
        partition_by=(Message.channel, Message.group_id), order_by=(Message.sent_at.desc(), Message.id.desc())
    ).label("rn")).where(Message.group_name.is_not(None), Message.group_id.in_(missing)).subquery()
    names = {(c, g): n for c, g, n in session.execute(
        select(latest.c.channel, latest.c.group_id, latest.c.group_name).where(latest.c.rn == 1))
        if (c, g) in keys} if missing else {}
    names.update({(c, g): n for c, g, n in session.execute(
        select(GroupName.channel, GroupName.group_id, GroupName.name).where(GroupName.group_id.in_(gids)))
        if (c, g) in keys})
    return names


def _match(convs: list, at):
    """这条消息落在哪次会话里：两段会话交界在同一秒时归后开的一段（和运营指标一致）。"""
    at = utc(at)
    for c in reversed(convs):
        if utc(c.opened_at) <= at and (c.ended_at is None or at <= utc(c.ended_at)):
            return c
    return None


def _alerts(conv, asked, rounds, arrived, now, minutes, hours) -> list[dict]:
    limit = minutes * 60
    slow = []
    for r in asked:
        reply = reply_at(r)
        if reply is not None:
            waited = _work(r.at, reply)
            if waited > limit:
                slow.append(("late", waited))
        elif r.status in OPEN_SUGGESTION:
            waited = _work(r.at, now)
            if waited > limit:
                slow.append(("waiting", waited))
        elif r.status == S.CLOSED:
            slow.append(("closed", None))
    replied = [r for r in asked if reply_at(r) is not None]
    alerts = []
    if asked and not replied and (conv.ended_at is not None or _work(min(r.at for r in asked), now) > limit):
        alerts.append({"kind": "zero_reply", "label": "坐席零回复",
                       "detail": "会话结束了，客户的消息我方一句没回" if conv.ended_at else
                       f"客户第一条消息等了超过 {minutes} 分钟，我方还一句没回"})
    if slow:
        parts = []
        waiting = [w for k, w in slow if k == "waiting"]
        late = [w for k, w in slow if k == "late"]
        closed = sum(k == "closed" for k, _ in slow)
        if waiting:
            parts.append(f"{len(waiting)} 条还在等，最久等了 {max(waiting) // 60} 分钟")
        if late:
            parts.append(f"{len(late)} 条超过 {minutes} 分钟才回")
        if closed:
            parts.append(f"{closed} 条结束时都没回")
        alerts.append({"kind": "slow", "label": "响应超时", "count": len(slow), "detail": "；".join(parts)})
    last = max([r.msg_at for r in rounds] + [at for r in rounds if (at := reply_at(r)) is not None], default=arrived)
    lasted = _work(arrived, last)
    if lasted > hours * 3600:
        alerts.append({"kind": "long", "label": "会话超时",
                       "detail": f"从进来到最后一条消息过了 {lasted / 3600:.1f} 个工作小时，超过 {hours} 小时"})
    return alerts


def _build(session: Session, win: Window, now: datetime, minutes: int, hours: int) -> dict:
    s, m = Suggestion, Message
    # 这段时间里客户要处理的消息（一轮一条；客户自己撤回、AI 自动标不用回的不算）。
    # 同一轮连发几句被并进最新一条（MERGED）的，等待从这一轮最早那句算起，不从最后一句算
    rounds, earliest = [], {}
    for r in session.execute(
            select(s.id, s.status, s.sent_at, s.handled_at, s.auto_dismissed, s.merged_into,
                   (func.coalesce(s.reason, "") == RECALLED_REASON).label("recalled"),
                   m.channel, m.group_id, m.group_name, m.sent_at.label("at"), m.msg_type, m.content)
            .join(m, m.id == s.message_id)
            .where(m.sent_at >= win.since, m.sent_at < win.until)
            .order_by(m.sent_at, m.id)):
        if r.status == S.MERGED:
            if r.merged_into is not None:
                earliest.setdefault(r.merged_into, utc(r.at))
        elif not (r.auto_dismissed and r.recalled):
            rounds.append(SimpleNamespace(**r._mapping))
    for r in rounds:
        r.msg_at = utc(r.at)  # 这条消息自己的时间：认会话、最后一句用它
        r.at = min(r.msg_at, earliest.get(r.id, r.msg_at))
    # 和这段时间有交集的会话：这段时间里开始的，或那时还开着的
    cv = Conversation
    convs = session.execute(select(
        cv.id, cv.channel, cv.group_id, cv.opened_at, cv.ended_at, cv.ended_by, cv.started_by,
    ).where(cv.opened_at < win.until, or_(cv.ended_at.is_(None), cv.ended_at >= win.since))
        .order_by(cv.opened_at, cv.id)).all()
    by_group = defaultdict(list)
    for c in convs:
        by_group[(c.channel, c.group_id)].append(c)
    per_conv = defaultdict(list)
    for r in rounds:
        conv = _match(by_group.get((r.channel, r.group_id), ()), r.msg_at)
        if conv is not None:
            per_conv[conv.id].append(r)
    picked = [c for c in convs if utc(c.opened_at) >= win.since or per_conv.get(c.id)]
    keys = {(c.channel, c.group_id) for c in picked}
    seen = {(r.channel, r.group_id): r.group_name for r in rounds if r.group_name}
    names = {**seen, **_names(session, keys, known=set(seen))}
    picked = [c for c in picked if not _excluded(names.get((c.channel, c.group_id)))]
    keys = {(c.channel, c.group_id) for c in picked}

    # 之前就开着的会话：这段时间之前我方回过没有（算「零回复」要看整次会话）
    earlier = {c.id for c in picked if utc(c.opened_at) < win.since}
    replied_before = set()
    if earlier:
        first = min(utc(c.opened_at) for c in picked if c.id in earlier)
        groups = {(c.channel, c.group_id) for c in picked if c.id in earlier}
        for ch, gid, at in session.execute(
                select(m.channel, m.group_id, m.sent_at).join(s, s.message_id == m.id)
                .where(s.status.in_(REPLIED), m.sent_at >= first, m.sent_at < win.since,
                       m.group_id.in_({g for _, g in groups}))):
            conv = _match(by_group.get((ch, gid), ()), at)
            if conv is not None and conv.id in earlier:
                replied_before.add(conv.id)

    staff = {x.id: x for x in session.execute(select(Staff.id, Staff.name, Staff.team_id))}
    teams = dict(session.execute(select(Team.id, Team.name)).all())
    customers = {(c, g): name for c, g, name in session.execute(
        select(CustomerGroupLink.channel, CustomerGroupLink.group_id, CustomerGroupLink.customer)
        .where(CustomerGroupLink.group_id.in_({g for _, g in keys}))) if name and (c, g) in keys}
    singles = single.outputs(session, keys)
    handler_rows = _handlers(session, [c.id for c in picked])
    hows = _how(session, [c.id for c in picked])

    rows = []
    for c in picked:
        key = (c.channel, c.group_id)
        rs = per_conv.get(c.id, [])
        asked = [r for r in rs if r.status != S.DISMISSED]
        continued = c.id in earlier
        arrived = min(r.at for r in rs) if continued and rs else utc(c.opened_at)
        first_reply = min((at for r in asked if (at := reply_at(r)) is not None), default=None)
        waiting = [r for r in asked if r.status in OPEN_SUGGESTION]
        closed = [r for r in asked if r.status == S.CLOSED]
        if not asked:
            state = "started" if c.started_by and not rs else "no_need"
        elif waiting:
            state = "partial" if first_reply else "waiting"
        elif closed:
            state = "missed"
        else:
            state = "replied"
        alerts = _alerts(c, asked, rs, arrived, now, minutes, hours)
        if continued and c.id in replied_before:
            alerts = [a for a in alerts if a["kind"] != "zero_reply"]
        handlers = []
        for h in handler_rows.get(c.id, ()):
            x = staff.get(h.staff_id)
            if x is not None:
                team = h.team_id or x.team_id  # 负责哪个组那一份；跨组转给同事后仍算原来那组
                handlers.append({"id": str(h.staff_id), "name": x.name, "team": teams.get(team),
                                 "team_id": str(team) if team else None, "assigned_at": utc(h.assigned_at),
                                 "how": _how_now(hows.get((c.id, h.staff_id), []), h.assigned_at)})
        last = rs[-1] if rs else None
        sc = singles.get(key)
        name = names.get(key)
        if sc is not None:
            name = f"{sc.contact_name}（单聊 · {sc.account_name}）"
        rows.append({
            "id": str(c.id), "channel": c.channel.value, "group_id": c.group_id, "group_name": name or "",
            "single": sc is not None, "customer": customers.get(key),
            "opened_at": utc(c.opened_at), "arrived_at": arrived, "continued": continued,
            "off_hours": off_hours(arrived), "started_by": c.started_by,
            "handlers": handlers, "status": "ended" if c.ended_at else ("unassigned" if not handlers else "open"),
            "ended_at": utc(c.ended_at) if c.ended_at else None, "ended_by": c.ended_by,
            "messages": len(rs), "asked": len(asked), "waiting": len(waiting), "closed": len(closed),
            "reply_state": state, "first_reply_at": first_reply,
            "first_response_seconds": _work(min(r.at for r in asked), first_reply) if asked and first_reply else None,
            "waited_seconds": _work(min(r.at for r in waiting), now) if waiting else None,
            "last_customer_at": last.msg_at if last else None,
            "last_text": _preview(last.msg_type, last.content) if last else None,
            "alerts": alerts,
        })
    rows.sort(key=lambda r: (r["arrived_at"], r["id"]), reverse=True)
    return {"rows": rows, "teams": [{"id": str(k), "name": v} for k, v in teams.items() if v != "开发"]}


def monitor(session: Session, kind: str, day: date | None, minutes: int, hours: int) -> dict:
    now = _now()
    win = window(kind, day, now)
    key = (session.get_bind(), kind, day, minutes, hours, win.since, settings.metrics_exclude_groups,
           settings.ticket_holidays, settings.ticket_workdays)
    with _lock:
        hit = _cache.get(key)
        if hit and hit[0] > clock.monotonic():
            return hit[1]
    data = {"range": kind, "label": win.label, "since": win.since, "until": win.until, "now": now,
            "response_minutes": minutes, "session_hours": hours, **_build(session, win, now, minutes, hours)}
    with _lock:
        for k in [k for k, v in _cache.items() if v[0] <= clock.monotonic()]:
            del _cache[k]
        _cache[key] = (clock.monotonic() + CACHE_SECONDS, data)
    return data
