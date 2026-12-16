"""发送号的企业微信好友名单（12-16 泡泡群华柄印提）：「发起会话」能选数帆小易、平台-小数、平台-小帆
三个号里所有的微信好友，不只在工作台聊过的。

名单用企业微信客户联系接口 externalcontact/batch/get_by_user 按号拉（一页 100 个），后台每 10 分钟同步进
wecom_friends；搜名字搜不到时（可能是刚加的）现查一次。还没聊过的好友发起会话后先开一个空会话，第一句发出去、
会话存档拉回来以后就和别的单聊一样。同事的个人微信不列（单聊入库也不收）。显示名（备注）和同一个号里别的好友
重名的，发送电脑按名字搜分不清是谁，不让自动发。
"""
import logging
import threading
import time
from datetime import datetime, timezone

from sqlalchemy import delete, select

from app.channels.wecom import single
from app.models import Channel, Message, SendAgent, WecomFriend

log = logging.getLogger(__name__)

SEARCH_RESYNC = 60  # 搜不到好友时现查一次企业微信，最多每分钟一次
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
        session.commit()
        _last_sync = time.monotonic()
        return counts
    except Exception:
        session.rollback()
        raise
    finally:
        _lock.release()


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
    q = q.strip().lower()
    return not q or any(q in (v or "").lower() for v in (row.name, row.nickname, row.corp_name))


def choices(session, q: str = "", exclude: set[str] = frozenset()) -> list[WecomFriend]:
    """发起会话可选的好友：还没在工作台聊过的（exclude 是已经有聊天记录的单聊 group_id），最近加的在前。"""
    from app import colleagues
    staff = colleagues.staff_names()
    rows = [r for r in session.scalars(select(WecomFriend))
            if single.make_id(r.account_id, r.external_userid) not in exclude and matches(r, q)
            and not is_colleague(r, staff)]
    return sorted(rows, key=lambda r: (r.added_at.timestamp() if r.added_at else 0, r.external_userid), reverse=True)
