"""发送号的企业微信好友名单（12-16 泡泡群华柄印提）：「发起会话」能选数帆小易、平台-小数、平台-小帆
三个号里所有的微信好友，不只在工作台聊过的。

名单用企业微信客户联系接口 externalcontact/batch/get_by_user 按号拉（一页 100 个），后台每 10 分钟同步进
wecom_friends；搜名字搜不到时（可能是刚加的）现查一次。还没聊过的好友发起会话后先开一个空会话，第一句发出去、
会话存档拉回来以后就和别的单聊一样。同事的个人微信不列（单聊入库也不收）。显示名（备注）和同一个号里别的好友
重名的，发送电脑按名字搜分不清是谁，不让自动发。

每个好友在哪些客户群里、是哪家客户（12-16 用户问「我要知道这是哪个客户」）：同步时一起算好存进 wecom_friends。
群：会话存档里每个企业微信群最新一条带收件人名单（tolist）的消息，收件人加发的人就是当时群里的人；再加上他说过话的群。
客户：和单聊对客户一个规则（single.pick_customer）：公司名优先，其次所在的群对上的客户，再次备注开头一截是客户简称。
"""
import logging
import threading
import time
from datetime import datetime, timezone

from sqlalchemy import and_, delete, func, select

from app.channels.wecom import single
from app.models import (Channel, CustomerGroupLink, CustomerProfile, GroupName, Message, SendAgent, WecomContact,
                        WecomFriend)

log = logging.getLogger(__name__)

SEARCH_RESYNC = 60  # 搜不到好友时现查一次企业微信，最多每分钟一次
LOOK_BACK = 5  # 群里最新一条没带收件人名单时，往前最多再看这么多条
MAX_GROUPS = 20  # 每个好友最多记这么多个群（最近有消息的在前）
_lock = threading.Lock()
_last_sync = 0.0


def _directory():
    from app.channels.wecom.archive import get_syncer
    syncer = get_syncer()
    return syncer.directory if syncer else None


def accounts(session) -> dict[str, str]:
    """接入工作台的企业微信号 userid → 名字（数帆小易、平台-小数等）。"""
    result: dict[str, str] = {}
    for a in session.scalars(select(SendAgent).where(SendAgent.account_id.is_not(None)).order_by(SendAgent.agent_id)):
        if a.account_id and (a.account_id not in result or (a.account_name and result[a.account_id] == a.account_id)):
            result[a.account_id] = a.account_name or a.account_id
    return result


def _values(item: dict) -> dict:
    ec, fi = item.get("external_contact") or {}, item.get("follow_info") or {}
    nickname = (ec.get("name") or "").strip() or None
    name = (fi.get("remark") or "").strip() or nickname or ec["external_userid"]
    corp = (ec.get("corp_full_name") or ec.get("corp_name") or fi.get("remark_corp_name") or "").strip() or None
    created = fi.get("createtime")
    return {"name": name[:128], "nickname": nickname[:128] if nickname else None,
            "corp_name": corp[:255] if corp else None, "type": ec.get("type"),
            "added_at": datetime.fromtimestamp(created, tz=timezone.utc) if created else None}


def sync(session, directory=None, wait: bool = True) -> dict[str, int] | None:
    """把每个号的好友名单同步进库，返回 号 → 好友数。哪个号这次没查成，就不动它原来的名单。
    wait=False：别处正在同步就不等，直接返回 None（页面上现查时用）。"""
    global _last_sync
    directory = directory or _directory()
    if directory is None:
        return None
    if not _lock.acquire(blocking=wait):
        return None
    try:
        counts: dict[str, int] = {}
        now = datetime.now(timezone.utc)
        accs = accounts(session)
        for account in accs:
            items = directory.friends(account)
            if items is None:
                continue
            existing = {f.external_userid: f for f in session.scalars(
                select(WecomFriend).where(WecomFriend.account_id == account))}
            seen: set[str] = set()
            for item in items:
                ext = item["external_contact"]["external_userid"]
                if ext in seen or len(single.make_id(account, ext)) > 128:
                    continue
                seen.add(ext)
                row = existing.get(ext)
                if row is None:
                    row = WecomFriend(account_id=account, external_userid=ext)
                    session.add(row)
                for key, value in _values(item).items():
                    setattr(row, key, value)
                row.synced_at = now
            gone = set(existing) - seen
            if gone:  # 删了好友的
                session.execute(delete(WecomFriend).where(WecomFriend.account_id == account,
                                                          WecomFriend.external_userid.in_(gone)))
            counts[account] = len(seen)
        if accs:  # 号不再接入工作台的，好友也不再列
            session.execute(delete(WecomFriend).where(WecomFriend.account_id.not_in(list(accs))))
        session.flush()
        try:
            with session.begin_nested():
                place(session)
        except Exception:  # noqa: BLE001  算不出客户和群不影响好友名单本身
            log.warning("算好友所在的群和客户失败", exc_info=True)
        session.commit()
        _last_sync = time.monotonic()
        return counts
    except Exception:
        session.rollback()
        raise
    finally:
        _lock.release()


def _members(raw, sender: str | None) -> set[str] | None:
    """这条群消息发出时群里有谁：收件人名单加发的人。没带名单返回 None。"""
    tolist = raw.get("tolist") if isinstance(raw, dict) else None
    if not isinstance(tolist, list) or not tolist:
        return None
    return {x for x in tolist if isinstance(x, str) and x} | ({sender} if sender else set())


def _groups_of(session, people: set[str]) -> tuple[dict[str, set[str]], dict[str, tuple[datetime, str | None]]]:
    """这些人各在哪些企业微信群里（单聊不算），和这些群的 (最近一条消息时间, 群名)。"""
    last = (select(Message.group_id, func.max(Message.sent_at).label("at"))
            .where(Message.channel == Channel.WECOM).group_by(Message.group_id).subquery())
    latest = session.execute(
        select(Message.group_id, Message.group_name, Message.sender_id, Message.raw, last.c.at)
        .join(last, and_(Message.group_id == last.c.group_id, Message.sent_at == last.c.at))
        .where(Message.channel == Channel.WECOM))
    info: dict[str, tuple[datetime, str | None]] = {}
    members: dict[str, set[str] | None] = {}
    for gid, name, sender, raw, at in latest:
        if single.is_single(gid):
            continue
        prev = info.get(gid)
        info[gid] = (at, (prev and prev[1]) or name)
        found = _members(raw, sender)  # 同一时刻有几条时合起来
        if found is not None:
            members[gid] = (members.get(gid) or set()) | found
        else:
            members.setdefault(gid, None)
    for gid in [g for g, m in members.items() if m is None]:  # 最新一条没带名单：往前再看几条
        for sender, raw in session.execute(
                select(Message.sender_id, Message.raw).where(Message.channel == Channel.WECOM, Message.group_id == gid)
                .order_by(Message.sent_at.desc()).limit(LOOK_BACK)):
            if (found := _members(raw, sender)) is not None:
                members[gid] = found
                break
    result: dict[str, set[str]] = {}
    for gid, ids in members.items():
        for x in (ids or set()) & people:
            result.setdefault(x, set()).add(gid)
    if people:  # 说过话的群（后来退群的也算，看得出是哪家客户）
        for gid, sender in session.execute(select(Message.group_id, Message.sender_id).where(
                Message.channel == Channel.WECOM, Message.sender_id.in_(people)).distinct()):
            if gid in info:
                result.setdefault(sender, set()).add(gid)
    used = {g for v in result.values() for g in v}
    names = dict(session.execute(select(GroupName.group_id, GroupName.name).where(
        GroupName.channel == Channel.WECOM, GroupName.group_id.in_(list(used)))).all()) if used else {}
    for gid in used:  # 技术支持手动填的群名优先，最新一条没带群名的往前找
        at, name = info[gid]
        name = names.get(gid) or name or session.scalar(
            select(Message.group_name).where(Message.channel == Channel.WECOM, Message.group_id == gid,
                                             Message.group_name.is_not(None))
            .order_by(Message.sent_at.desc()).limit(1))
        info[gid] = (at, name)
    return result, info


def place(session) -> None:
    """算好每个好友在哪些客户群里、是哪家客户，存进 wecom_friends（同步完调用）。"""
    rows = list(session.scalars(select(WecomFriend)))
    if not rows:
        return
    in_groups, info = _groups_of(session, {r.external_userid for r in rows})
    links = dict(session.execute(select(CustomerGroupLink.group_id, CustomerGroupLink.customer).where(
        CustomerGroupLink.channel == Channel.WECOM, CustomerGroupLink.customer.is_not(None))).all())
    profiles = list(session.scalars(select(CustomerProfile)))
    index, known = single.profile_index(profiles), {p.name for p in profiles}
    for r in rows:
        gids = sorted(in_groups.get(r.external_userid, ()), key=lambda g: (_ts(info[g][0]), g), reverse=True)
        groups = [{"id": g, "name": info[g][1], **({"customer": links[g]} if g in links else {})}
                  for g in gids[:MAX_GROUPS]]
        candidate, _ = single.pick_customer(
            single.corp_customers(index, [r.corp_name]),
            {links[g] for g in gids if g in links} & known,
            single.remark_customers(index, [r.name]))
        customer = next(iter(candidate)) if len(candidate) == 1 else None
        candidates = sorted(candidate)[:5] if len(candidate) > 1 else None
        if (r.groups, r.customer, r.customer_candidates) != (groups or None, customer, candidates):
            r.groups, r.customer, r.customer_candidates = groups or None, customer, candidates


def _ts(at: datetime | None) -> float:
    if at is None:
        return 0.0
    return (at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at).timestamp()


def maybe_resync(session) -> bool:
    """搜不到好友时（可能是刚加的）现查一次，最多每分钟一次。查过返回 True。"""
    if time.monotonic() - _last_sync < SEARCH_RESYNC:
        return False
    try:
        return sync(session, wait=False) is not None
    except Exception:  # noqa: BLE001  企业微信查不了时照常用库里的名单
        log.warning("现查企业微信好友名单失败", exc_info=True)
        return False


def friend(session, group_id: str) -> WecomFriend | None:
    ids = single.parse(group_id)
    return session.get(WecomFriend, ids) if ids else None


def shown_as(session, group_id: str, name: str | None) -> list[str]:
    """单聊好友在企业微信里还可能显示成的名字，给发送电脑逐字核对用。

    设了备注企业的，企业微信显示成「备注-备注企业」（真机 12-16 平台-小帆：备注「飞」、备注企业「通用技术集团」的
    微信好友显示成「飞-通用技术集团@微信」，按「飞」核对，2 条私聊报了搜不到联系人）。"""
    ids = single.parse(group_id)
    if not ids or not name:
        return []
    account, external = ids
    contact = session.get(WecomContact, external)
    corp = (((contact.follow or {}).get(account) or {}).get("remark_corp_name") if contact else None) or None
    if not corp:
        row = session.get(WecomFriend, ids)
        # 微信好友没有自己的企业，好友名单里的企业就是备注企业（见 _values）
        corp = row.corp_name if row is not None and row.type == 1 else None
    corp = (corp or "").strip()
    return [f"{name}-{corp}"] if corp and not name.endswith(f"-{corp}") else []


def known(session, channel: Channel, group_id: str) -> bool:
    """工作台认不认识这个群（单聊）：有聊天记录，或者是发送号的企业微信好友（还没聊过）。"""
    if session.scalar(select(Message.id).where(Message.channel == channel, Message.group_id == group_id).limit(1)):
        return True
    return channel == Channel.WECOM and friend(session, group_id) is not None


def clash(session, account: str, external: str, name: str) -> bool:
    """同一个号里还有别的好友显示成这个名字：发送电脑按名字搜分不清是谁。"""
    return session.scalar(select(WecomFriend.external_userid).where(
        WecomFriend.account_id == account, WecomFriend.name == name,
        WecomFriend.external_userid != external).limit(1)) is not None


def name_clashes(session) -> set[tuple[str, str]]:
    """(号, 显示名) 里有两个以上好友的。"""
    seen: dict[tuple[str, str], int] = {}
    for account, name in session.execute(select(WecomFriend.account_id, WecomFriend.name)):
        seen[(account, name)] = seen.get((account, name), 0) + 1
    return {k for k, n in seen.items() if n > 1}


def is_colleague(row: WecomFriend, staff: frozenset[str]) -> bool:
    """同事的个人微信（名单上的、名字带公司名的、和工作台成员同名的）：和单聊入库一个口径，不列。"""
    from app import colleagues
    return (colleagues.is_colleague(Channel.WECOM, row.external_userid, row.name)
            or row.name in staff or (row.nickname or "") in staff)


def matches(row: WecomFriend, q: str) -> bool:
    """按备注、微信名、公司、对上的客户、所在的群搜。"""
    q = q.strip().lower()
    groups = [g.get("name") for g in row.groups or [] if isinstance(g, dict)]
    return not q or any(q in (v or "").lower() for v in (
        row.name, row.nickname, row.corp_name, row.customer, *(row.customer_candidates or []), *groups))


def choices(session, q: str = "", exclude: set[str] = frozenset()) -> list[WecomFriend]:
    """发起会话可选的好友：还没在工作台聊过的（exclude 是已经有聊天记录的单聊 group_id），最近加的在前。"""
    from app import colleagues
    staff = colleagues.staff_names()
    rows = [r for r in session.scalars(select(WecomFriend))
            if single.make_id(r.account_id, r.external_userid) not in exclude and matches(r, q)
            and not is_colleague(r, staff)]
    return sorted(rows, key=lambda r: (r.added_at.timestamp() if r.added_at else 0, r.external_userid), reverse=True)
