"""值班排班：下班时间负责人不在线，会话先给当天值班的人（12-18 泡泡 #74 魏璐璐，用户卡片定）。

排班数据在旧运维门户（工作台「值班排班」页也是转发它），这里只读 duty/range-view：每天技术支持班（support，
早上 8:30 到第二天 8:30）、运维班（ops，按自然日）各排一人，排班里只有数据中台的人。技术支持班给中台组那一份，
运维班给中台运维那一份；BI 没有排班，照旧。按名字对上工作台成员，请假的不算。

旧系统可能慢或连不上：分人时只看缓存，不现查。每分钟分配那一轮顺带刷新（十分钟一次，失败两分钟后再试），
取不到就当没排班，照原来的规则分。
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import date, datetime, time as clock_time, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Role, Staff, SyncCursor, Team

log = logging.getLogger(__name__)

REFRESH_SECONDS = 600
RETRY_SECONDS = 120
SUPPORT_START = clock_time(8, 30)  # 技术支持班从早上 8:30 到第二天 8:30

_lock = threading.Lock()
_roster: dict[date, dict[str, list[str]]] = {}  # 日期 -> {"support": [名字], "ops": [名字]}
_next_fetch = 0.0


def _now() -> datetime:
    from app import auth

    return auth._now()


def _local(at: datetime | None = None) -> datetime:
    from app.tickets import worktime

    return (at or _now()).astimezone(worktime.BEIJING)


def off_hours(at: datetime | None = None) -> bool:
    """下班时间：工作日 routing_duty_hours 以外（默认 8:30–18:30 是上班），周末节假日全天。"""
    from app.tickets import worktime

    local = _local(at)
    start, _, end = (settings.routing_duty_hours or "").partition("-")
    if not start or not end:
        return False
    workday = worktime.is_workday(local.date(), settings.ticket_holidays, settings.ticket_workdays)
    return not (workday and clock_time.fromisoformat(start.strip()) <= local.time() < clock_time.fromisoformat(end.strip()))


def shift_of(team: Team | None) -> str | None:
    """这个组那一份看哪个班：数据中台的组看技术支持班，中台运维看运维班；别的组没有排班。
    中台运维在团队设置里没填「服务哪个组」（填了会影响可见范围、「我来接」），按组名认。"""
    from app import knowledge_owners

    if team is None:
        return None
    if team.ops_for_team_id or "运维" in team.name:
        line = knowledge_owners.line_of_team(team.ops_for_team) if team.ops_for_team else (
            "ed" if "中台" in team.name else None)
        return "ops" if line == "ed" else None
    return "support" if knowledge_owners.line_of_team(team) == "ed" else None


def _shift_day(shift: str, at: datetime | None = None) -> date:
    local = _local(at)
    if shift == "support" and local.time() < SUPPORT_START:
        return local.date() - timedelta(days=1)  # 早上 8:30 前还是昨天那一班
    return local.date()


def on_duty(session: Session, team: Team | None, at: datetime | None = None,
            names_override: list[str] | None = None) -> list[Staff]:
    """现在这个组那一份的值班人（工作台里能接会话的成员）。没排班、没取到、对不上人都返回空。"""
    shift = shift_of(team)
    if shift is None:
        return []
    if names_override is None:
        with _lock:
            names = list(_roster.get(_shift_day(shift, at), {}).get(shift, []))
    else:
        names = names_override
    if not names:
        return []
    side = {team.id, team.ops_for_team_id} - {None}
    people = session.scalars(select(Staff).where(Staff.name.in_(names), Staff.active.is_(True),
                                                 Staff.role == Role.SUPPORT)).all()
    # 同名的只认这个组（或它服务的组）里的人
    return [s for s in people if s.team_id in side] or []


def duty_names(at: datetime | None = None) -> set[str]:
    """现在在班的人名（技术支持班、运维班），转给同事时标「今天值班」。"""
    with _lock:
        return {n for shift in ("support", "ops") for n in _roster.get(_shift_day(shift, at), {}).get(shift, [])}


def _email(session: Session) -> str | None:
    """用谁的身份读旧系统：配了 duty_roster_email 用它，否则用工作台第一个登记了邮箱的管理员。"""
    if settings.duty_roster_email:
        return settings.duty_roster_email
    return session.scalar(select(Staff.email).where(Staff.role == Role.ADMIN, Staff.active.is_(True),
                                                    Staff.email.is_not(None)).order_by(Staff.created_at).limit(1))


def _on_leave(name: str, day: date, leaves: list[dict]) -> bool:
    for leave in leaves:
        if (leave.get("user_name") or "").strip() == name and \
                str(leave.get("start_date") or "")[:10] <= day.isoformat() <= str(leave.get("end_date") or "")[:10]:
            return True
    return False


def parse(data: dict, days: list[date]) -> dict[date, dict[str, list[str]]]:
    leaves = data.get("leaves") or []
    out: dict[date, dict[str, list[str]]] = {d: {} for d in days}
    for shift in data.get("shifts") or []:
        try:
            day = date.fromisoformat(str(shift.get("date") or "")[:10])
        except ValueError:
            continue
        name = (shift.get("engineer") or "").strip()
        kind = shift.get("shift_type")
        if day in out and name and kind in ("support", "ops") and not _on_leave(name, day, leaves):
            out[day].setdefault(kind, []).append(name)
    return out


# Only the existing roster refresher publishes this cache. The inbox never requests a roster.
_SHARED_PREFIX = "ding_duty:"
_SHARED_TTL = REFRESH_SECONDS + 2 * RETRY_SECONDS


def _roster_date(value: object) -> date | None:
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        day = date.fromisoformat(value[:10])
        if len(value) > 10:
            datetime.fromisoformat(value)
        return day
    except ValueError:
        return None


def _complete_roster(data: object) -> bool:
    """Only publish an empty shared roster when the range response explicitly supplies valid lists."""
    if not isinstance(data, dict):
        return False
    shifts, leaves = data.get("shifts"), data.get("leaves")
    if not isinstance(shifts, list) or not isinstance(leaves, list):
        return False
    for shift in shifts:
        if (not isinstance(shift, dict) or _roster_date(shift.get("date")) is None
                or shift.get("shift_type") not in ("support", "ops")
                or not isinstance(shift.get("engineer"), str) or not shift["engineer"].strip()):
            return False
    for leave in leaves:
        if not isinstance(leave, dict) or not isinstance(leave.get("user_name"), str) or not leave["user_name"].strip():
            return False
        start, end = _roster_date(leave.get("start_date")), _roster_date(leave.get("end_date"))
        if start is None or end is None or start > end:
            return False
    return True


def publish_shared(session: Session, roster: dict[date, dict[str, list[str]]]) -> None:
    now = _now()
    for shift in ("support", "ops"):
        for offset in (-1, 0, 1):
            day = _local(now).date() + timedelta(days=offset)
            names = roster.get(day)
            value = json.dumps([day.isoformat(), names.get(shift, []) if names is not None else None],
                               ensure_ascii=False)
            session.merge(SyncCursor(key=f"{_SHARED_PREFIX}{shift}:{offset}", updated_at=now,
                                     value=value if len(value) <= 128 else "null"))


def shared_names(session: Session, team: Team, at: datetime) -> list[str] | None:
    """An empty verified roster permits the existing fallback. Missing/stale evidence defers the handover."""
    from app.auth import _aware

    shift = shift_of(team)
    day = _shift_day(shift, at)
    now = _now()
    entries = session.scalars(select(SyncCursor).where(
        SyncCursor.key.in_([f"{_SHARED_PREFIX}{shift}:{offset}" for offset in (-1, 0, 1)])))
    for entry in entries:
        age = (now - _aware(entry.updated_at)).total_seconds()
        if not 0 <= age <= _SHARED_TTL:
            continue
        try:
            value = json.loads(entry.value)
        except ValueError:
            continue
        if (isinstance(value, list) and len(value) == 2 and value[0] == day.isoformat()
                and isinstance(value[1], list) and all(isinstance(n, str) for n in value[1])):
            return value[1]
    return None


def refresh(session: Session, force: bool = False) -> bool:
    """从旧系统取昨天到明天的排班进缓存。没接旧系统、没到时间就不取。返回这次取没取成。"""
    global _next_fetch
    if not settings.portal_base_url or not settings.portal_exchange_key or not settings.routing_duty_hours:
        return False
    if not force and time.monotonic() < _next_fetch:
        return False
    from app.api import portal

    today = _local().date()
    days = [today - timedelta(days=1), today, today + timedelta(days=1)]
    try:
        email = _email(session)
        if not email:
            raise RuntimeError("没有能读旧系统的管理员邮箱")
        r = portal._forward("GET", "duty/range-view", f"start={days[0]}&end={days[-1]}", b"", None, email)
        if r.status_code != 200:
            raise RuntimeError(f"旧系统返回 {r.status_code}")
        data = r.json().get("data")
        roster = parse(data or {}, days)
    except Exception as exc:  # noqa: BLE001  取不到照原来的规则分
        log.warning("读值班排班失败：%s", getattr(exc, "detail", exc))
        _next_fetch = time.monotonic() + RETRY_SECONDS
        return False
    with _lock:
        _roster.clear()
        _roster.update(roster)
    _next_fetch = time.monotonic() + REFRESH_SECONDS
    if not _complete_roster(data):
        return True  # 主服务沿用原解析结果，共享缓存保留原更新时间。
    try:
        from app import db
        with db.SessionLocal.begin() as cache:
            publish_shared(cache, roster)
    except Exception:
        log.warning("双号离开转接值班缓存更新失败")
    return True


def set_roster(roster: dict[date, dict[str, list[str]]]) -> None:
    """测试用：直接放排班。"""
    global _next_fetch
    with _lock:
        _roster.clear()
        _roster.update(roster)
    _next_fetch = time.monotonic() + REFRESH_SECONDS
