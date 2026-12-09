"""同事的个人微信：有的同事用个人微信（wm 开头，和客户一样是外部联系人）在客户群里回复。

渠道只按账号类型分客户和员工，这些同事会被当成客户：他们的话会生成 AI 建议，他们的回复也不算「已回」。
名单上的账号按我方处理。三种来源：
- 管理员在团队设置或会话页标的（source=manual）；
- 自动识别（source=auto）：名字里带公司名（「网易」「数帆」），或在好几家不同客户的群里都说过话；
- 管理员认定「不是同事」的（is_colleague=False）：自动识别和候选都不再算它。
名单很短，缓存在内存里，改名单时立即刷新，平时每分钟重读一次。
"""

import logging
import re
import threading
import time
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import (Channel, ColleagueAccount, CustomerGroupLink, GroupName, Message, OPEN_SUGGESTION, Suggestion,
                        SuggestionStatus)

log = logging.getLogger(__name__)

REFRESH_SECONDS = 60
# 自动认作同事：名字里带公司名或我方支持岗位前缀的外部账号（客户不会这样起名），一说话就按我方处理
AUTO_NAME_HINTS = ("网易", "数帆", "BI支持", "BD支持")
# 自动认作同事：在这么多家不同客户的群里都说过话（客户一般只在自己公司的群里，集成商也很少跨这么多家）
AUTO_MIN_CUSTOMERS = 5
AUTO_BY = "自动识别"
# 候选（等管理员确认）：显示名带这些字，或在这么多个客户群里说过话
NAME_HINTS = AUTO_NAME_HINTS + ("技术支持", "有数", "知数", "售后")
MIN_GROUPS = 3

_lock = threading.Lock()
# (读取时间, 按同事处理的账号, 管理员认定不是同事的账号)
_cache: tuple[float, frozenset[tuple[str, str]], frozenset[tuple[str, str]]] = (float("-inf"), frozenset(), frozenset())
_staff_email_cache: tuple[float, frozenset[str]] = (float("-inf"), frozenset())
_staff_cache: tuple[float, frozenset[str]] = (float("-inf"), frozenset())  # -inf：开机不到一分钟时也会读


def _key(channel, sender_id: str) -> tuple[str, str]:
    return Channel(channel).value, sender_id


def _load(session: Session | None = None) -> tuple[frozenset[tuple[str, str]], frozenset[tuple[str, str]]]:
    from app import db

    def read(s: Session):
        return s.execute(select(ColleagueAccount.channel, ColleagueAccount.sender_id, ColleagueAccount.is_colleague)).all()

    if session is not None:
        rows = read(session)
    else:
        with db.SessionLocal() as s:
            rows = read(s)
    yes = frozenset(_key(c, s) for c, s, flag in rows if flag is not False)
    no = frozenset(_key(c, s) for c, s, flag in rows if flag is False)
    return yes, no


def refresh() -> None:
    global _cache, _staff_cache, _staff_email_cache
    with _lock:
        _cache = (time.monotonic(), *_load())
        _staff_cache = (float("-inf"), _staff_cache[1])  # 成员姓名下次用到时重读
        _staff_email_cache = (float("-inf"), _staff_email_cache[1])


def _lists() -> tuple[frozenset[tuple[str, str]], frozenset[tuple[str, str]]]:
    global _cache
    if time.monotonic() - _cache[0] > REFRESH_SECONDS:
        try:
            refresh()
        except Exception:  # noqa: BLE001  数据库暂时连不上时沿用上次的名单，过一会儿再读
            _cache = (time.monotonic(), _cache[1], _cache[2])
    return _cache[1], _cache[2]


def name_hint(name: str | None, hints: tuple[str, ...] = AUTO_NAME_HINTS) -> str | None:
    return next((h for h in hints if h in (name or "")), None)


def _staff_names(session: Session) -> frozenset[str]:
    from app.models import Staff

    return frozenset(n.strip() for n in session.scalars(select(Staff.name)) if n and n.strip() and n.strip() != "admin")


def staff_names() -> frozenset[str]:
    """工作台成员的姓名（缓存，每分钟重读）。"""
    global _staff_cache
    if time.monotonic() - _staff_cache[0] > REFRESH_SECONDS:
        from app import db

        try:
            with db.SessionLocal() as s:
                _staff_cache = (time.monotonic(), _staff_names(s))
        except Exception:  # noqa: BLE001  数据库暂时连不上时沿用上次的
            _staff_cache = (time.monotonic(), _staff_cache[1])
    return _staff_cache[1]


def staff_emails() -> frozenset[str]:
    """工作台成员邮箱，每分钟刷新；名单更新时立即失效。"""
    global _staff_email_cache
    if time.monotonic() - _staff_email_cache[0] > REFRESH_SECONDS:
        from app import db
        from app.models import Staff
        try:
            with db.SessionLocal() as session:
                emails = frozenset(e.strip().lower() for e in session.scalars(select(Staff.email)) if e and e.strip())
            _staff_email_cache = (time.monotonic(), emails)
        except Exception:
            _staff_email_cache = (time.monotonic(), _staff_email_cache[1])
    return _staff_email_cache[1]


def staff_namesake(channel, name: str | None, staff: frozenset[str] | None = None) -> str | None:
    """钉钉消息里没有发言人的企业，看不出是不是同事；显示名和工作台成员姓名一字不差的，按同事处理。

    同名的客户可以在会话页标「不是同事」改回来。企业微信、飞书有企业信息，不用这条。
    """
    if Channel(channel) != Channel.DINGTALK or not name:
        return None
    name = name.strip()
    return name if name in (staff_names() if staff is None else staff) else None


def is_colleague(channel, sender_id: str, name: str | None = None) -> bool:
    """外部账号是不是我们的同事：管理员的认定优先，其次是名单，再看名字里有没有公司名、钉钉里是不是和工作台成员同名。"""
    yes, no = _lists()
    key = _key(channel, sender_id)
    if key in no:
        return False
    return key in yes or name_hint(name) is not None or staff_namesake(channel, name) is not None


def close_open_suggestions(session: Session, channel: Channel, sender_id: str, who: str) -> int:
    """名单上的人以前被当成客户、还没处理的建议：随这次加入名单一起结束（不删，留记录）。"""
    rows = session.scalars(
        select(Suggestion).join(Message, Message.id == Suggestion.message_id)
        .where(Message.channel == channel, Message.sender_id == sender_id, Suggestion.status.in_(OPEN_SUGGESTION))
    ).all()
    now = datetime.now(timezone.utc)
    for sug in rows:
        sug.status, sug.handled_by, sug.handled_at = SuggestionStatus.CLOSED, who, now
        sug.note = "发言人是同事的个人微信，已不按客户处理"
    return len(rows)


_SPLIT = re.compile(r"[-－—_&＆(（/\s]|网易")


def customer_key(group_name: str | None, group_id: str) -> str:
    """群名看是哪家客户：「科博达-网易BI-支持」「科博达-网易-BD-支持」都是科博达。看不出来就按群算。"""
    head = _SPLIT.split(group_name or "", maxsplit=1)[0].strip()
    head = re.sub(r"(?i)(bi|bd|ed)$", "", head).strip()
    return head or group_name or group_id


def _channel_says_customer(session: Session, channel: Channel, sender_id: str) -> bool:
    """只按渠道判断（不看同事名单）这个账号算不算客户：企业微信看账号类型，飞书、钉钉看最近几条消息里的组织。"""
    if channel == Channel.WECOM:
        from app.channels.wecom.archive import is_external_user

        return is_external_user(sender_id)
    if channel in (Channel.FEISHU, Channel.DINGTALK):
        if channel == Channel.FEISHU:
            from app.channels.feishu import is_internal
        else:
            from app.channels.dingtalk import is_internal
        samples = session.scalars(select(Message.raw).where(Message.channel == channel, Message.sender_id == sender_id)
                                  .order_by(Message.sent_at.desc()).limit(20)).all()
        return any(not is_internal(raw, sender_id) for raw in samples)
    return False


def _external_senders(session: Session, skip: set[tuple[str, str]]) -> list[dict]:
    """客户群里说过话、渠道按客户算的外部账号：名字、在几个群/几家客户的群里说过话、条数、最近一次。"""
    rows = session.execute(
        select(Message.channel, Message.sender_id, Message.group_id, func.max(Message.sender_name),
               func.max(Message.group_name), func.count(Message.id), func.max(Message.sent_at))
        .where(Message.is_external_group.is_(True))
        .group_by(Message.channel, Message.sender_id, Message.group_id)
    ).all()
    links = {(Channel(c).value, g): cust for c, g, cust in session.execute(
        select(CustomerGroupLink.channel, CustomerGroupLink.group_id, CustomerGroupLink.customer)).all() if cust}
    names = {(Channel(c).value, g): n for c, g, n in session.execute(
        select(GroupName.channel, GroupName.group_id, GroupName.name)).all()}
    by: dict[tuple[str, str], dict] = {}
    from app.channels.wecom import single
    for channel, sender_id, group_id, name, group_name, count, last in rows:
        if channel == Channel.WECOM and single.is_single(group_id):
            continue
        key = _key(channel, sender_id)
        if not sender_id or key in skip:
            continue
        s = by.setdefault(key, {"channel": key[0], "sender_id": sender_id, "name": "", "groups": set(),
                                "customers": set(), "messages": 0, "last_at": None, "_name_at": None})
        g = (key[0], group_id)
        s["groups"].add(group_id)
        s["customers"].add(links.get(g) or customer_key(names.get(g) or group_name, group_id))
        s["messages"] += count
        if last is not None and (s["last_at"] is None or last > s["last_at"]):
            s["last_at"] = last
        if name and (s["_name_at"] is None or (last is not None and last > s["_name_at"])):
            s["name"], s["_name_at"] = name, last  # 用最近说话那个群里的名字
    out = []
    for key, s in by.items():
        if not _channel_says_customer(session, Channel(key[0]), s["sender_id"]):
            continue
        s.pop("_name_at")
        s["groups"], s["customers"] = len(s["groups"]), len(s["customers"])
        out.append(s)
    return out


def auto_reason(sender: dict, staff: frozenset[str] = frozenset()) -> str | None:
    hint = name_hint(sender["name"])
    if hint:
        return f"名字里有「{hint}」"
    same = staff_namesake(sender["channel"], sender["name"], staff)
    if same:
        return f"和工作台成员「{same}」同名（钉钉看不出发言人公司）"
    if sender["customers"] >= AUTO_MIN_CUSTOMERS:
        return f"在 {sender['customers']} 家客户的群里说过话"
    return None


def auto_mark(session: Session) -> list[ColleagueAccount]:
    """自动认出同事的个人微信，加进名单（来源记为自动识别），他们以前被当成客户、还没处理的建议一起结束。
    管理员认定过的（是或不是同事）不动。"""
    yes, no = _load(session)
    staff = _staff_names(session)
    added = []
    for s in _external_senders(session, set(yes | no)):
        reason = auto_reason(s, staff)
        if not reason:
            continue
        acc = ColleagueAccount(channel=Channel(s["channel"]), sender_id=s["sender_id"], name=(s["name"] or "")[:128],
                               added_by=AUTO_BY, source="auto", reason=reason, is_colleague=True)
        session.add(acc)
        close_open_suggestions(session, acc.channel, acc.sender_id, AUTO_BY)
        added.append(acc)
    if added:
        session.commit()
        refresh()
        log.info("自动认出 %d 个同事的个人微信：%s", len(added), "、".join(f"{a.name}（{a.reason}）" for a in added))
    return added


def candidates(session: Session, limit: int = 50) -> list[dict]:
    """可能是同事、要管理员确认的外部账号：显示名带「技术支持」等，或在好几个客户群里说过话。
    已在名单上的（含认定不是同事的）、够自动识别条件的不列。"""
    yes, no = _load(session)
    staff = _staff_names(session)
    out = []
    for s in _external_senders(session, set(yes | no)):
        if auto_reason(s, staff):
            continue
        hint = name_hint(s["name"], NAME_HINTS)
        if hint is None and s["groups"] < MIN_GROUPS:
            continue
        reason = f"名字里有「{hint}」" if hint else f"在 {s['groups']} 个客户群里说过话"
        out.append({**s, "reason": reason})
    out.sort(key=lambda r: (-r["customers"], -r["groups"], -r["messages"]))
    return out[:limit]
