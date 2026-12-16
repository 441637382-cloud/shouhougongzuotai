"""企业微信群里有没有接入工作台的发送号（12-08 用户定）。

会话存档收的是企业里所有开了存档的员工所在群的消息，可工作台只能用接入的发送号（发送电脑上登录的企业微信，
现在是数帆小易、平台-小数）往群里发。这些号一个都不在的群（如只有还没接入的平台-小帆在的群）工作台回不了：
消息照常入库，但不开会话、不分给人、不生成 AI 建议，会话列表和发起会话的选群里也不显示。
以后把那个号接成发送号、或者把已接入的号拉进群，群就照常显示、按规则分。

怎么判断，两样都说「不在」才算没接入：
1. 会话存档里群消息的 tolist 是收到这条的群成员，加上发的人 from，就是发这条时群里的人。看最新一条带 tolist 的。
2. 企业微信的群成员名单（客户群、内部群接口）。号是最近一条消息之后才拉进群、之后没人说过话的（12-08 比心、印闪
   都是这样：最后一条消息时小易还没进群，用户截图小易在），靠这个认出来。这个名单最多 DIR_RECHECK 秒重查一次，
   号被拉进群后最晚这么久出现。接口明确查不到的群（客户自己建的群，如 12-08 只有平台-小帆在的「未命名」群）只看 1。
   没查成（网络出错等）、还没查过的：照旧显示、分配。群列表这种页面请求不现查企业微信，只用后台查好的结果
   （refresh 每分钟查一轮还没查或该重查的群），入库、分配这些后台的事可以现查。
判断不了的都照旧（显示、分配）：飞书、钉钉（机器人只收得到自己在的群）、单聊、最近几条消息都没有 tolist、
还没有发送电脑、或有发送电脑还没认出登录的是哪个号。
"""

import logging
import threading
import time
from datetime import datetime, timezone

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.models import (OPEN_SUGGESTION, Channel, Conversation, Message, SendAgent, SendTask, Suggestion,
                        SuggestionStatus, SyncCursor)

log = logging.getLogger(__name__)

GroupKey = tuple[Channel, str]
LOOK_BACK = 5  # 最新一条没有 tolist（很少见）时，往前最多再看这么多条
ENDED_BY = "系统"
NOTE = "群里没有接入工作台的企业微信号（数帆小易、平台-小数等），工作台回不了，会话自动结束"
RELEASE_KEY = "reach_release_v1"

DIR_RECHECK = 600  # 收件人名单里没有接入的号的群：企业微信群成员名单最多这么多秒重查一次
MISSING_RECHECK = 86400  # 接口查不到的群（客户自己建的群）重查也一样，一天查一次就够

_lock = threading.Lock()
# 群 → (看过的最新一条消息的时间, 那条消息时群里我方员工的企业微信 id；最近几条都没有 tolist 时为 None)
_seen: dict[str, tuple[datetime, frozenset[str] | None]] = {}
# 群 → (查的时间 time.monotonic(), 企业微信群成员名单)。名单：接口明确查不到这个群时为 None，没查成时为空集合
_roster: dict[str, tuple[float, frozenset[str] | None]] = {}
_warmed = False


def _aware(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def _applies(channel: Channel, group_id: str) -> bool:
    from app.channels.wecom import single
    return channel == Channel.WECOM and not single.is_single(group_id)


def _staff_ids(raw, sender: str | None) -> frozenset[str] | None:
    """这条消息发出时群里我方员工的 id（tolist 加上发的人，去掉客户）。没有 tolist 返回 None。"""
    tolist = raw.get("tolist") if isinstance(raw, dict) else None
    if not isinstance(tolist, list) or not tolist:
        return None
    from app.channels.wecom.archive import sender_kind
    ids = {x for x in tolist if isinstance(x, str) and x} | ({sender} if sender else set())
    return frozenset(x for x in ids if sender_kind(x) == "internal")


def accounts(session: Session) -> frozenset[str] | None:
    """接入的发送号：发送电脑上登录的企业微信号（发送电脑离线多久都算，免得电脑一停群就不见了）。
    还没有发送电脑、或最近连过的发送电脑还没认出登录的号时返回 None：判断不了，全都照旧。"""
    from app import send_queue
    if any(not a.account_id for a in send_queue.known_agents(session)):
        return None
    ids = frozenset(session.scalars(select(SendAgent.account_id).where(SendAgent.account_id.is_not(None))))
    return ids or None


def note(msg: Message) -> None:
    """新入库的企业微信群消息：记下这时群里有哪些我方员工（只认比记过的新的）。"""
    if not _applies(msg.channel, msg.group_id):
        return
    ids, at = _staff_ids(msg.raw, msg.sender_id), _aware(msg.sent_at)
    with _lock:
        cached = _seen.get(msg.group_id)
        if cached is not None and at < cached[0]:
            return
        if ids is not None:
            _seen[msg.group_id] = (at, ids)
        elif cached is not None:
            _seen[msg.group_id] = (at, cached[1])  # 这条没有 tolist：沿用上一条的
        # 没记过、这条又没有 tolist：等用到时从库里往前找


def _load(session: Session, latest: dict[str, datetime]) -> None:
    """这些群（群 → 最新一条消息的时间）读最新一条消息里的成员进缓存。"""
    if not latest:
        return
    found: dict[str, frozenset[str] | None] = {}
    items = list(latest.items())
    for i in range(0, len(items), 100):
        # 按（群, 时间）直接找那一条，走群 id / 时间的索引，不用再按群算一遍最新时间
        latest_rows = or_(*(and_(Message.group_id == gid, Message.sent_at == at) for gid, at in items[i:i + 100]))
        for gid, sender, raw in session.execute(select(Message.group_id, Message.sender_id, Message.raw)
                                                .where(Message.channel == Channel.WECOM, latest_rows)):
            staff = _staff_ids(raw, sender)
            if staff is not None or gid not in found:
                found[gid] = staff
    for gid in latest:
        if found.get(gid) is None:  # 最新一条没有 tolist：往前再看几条
            for sender, raw in session.execute(
                    select(Message.sender_id, Message.raw)
                    .where(Message.channel == Channel.WECOM, Message.group_id == gid)
                    .order_by(Message.sent_at.desc()).limit(LOOK_BACK)):
                staff = _staff_ids(raw, sender)
                if staff is not None:
                    found[gid] = staff
                    break
    with _lock:
        for gid, at in latest.items():
            cached = _seen.get(gid)
            if cached is None or cached[0] <= at:
                _seen[gid] = (at, found.get(gid))


def _staff_in(session: Session, latest: dict[str, datetime]) -> dict[str, frozenset[str] | None]:
    with _lock:
        stale = {gid: at for gid, at in latest.items()
                 if (c := _seen.get(gid)) is None or c[0] < at}
    _load(session, stale)
    with _lock:
        return {gid: (_seen.get(gid) or (None, None))[1] for gid in latest}


def _directory():
    from app.channels.wecom.archive import get_syncer
    syncer = get_syncer()
    return syncer.directory if syncer else None


def _due(cached: tuple[float, frozenset[str] | None] | None) -> bool:
    """该（重）查企业微信群成员名单了：没查过，或超过 DIR_RECHECK（接口查不到的群 MISSING_RECHECK）。"""
    if cached is None:
        return True
    return time.monotonic() - cached[0] >= (MISSING_RECHECK if cached[1] is None else DIR_RECHECK)


def _roster_of(group_id: str, network: bool) -> tuple[bool, frozenset[str] | None]:
    """企业微信群成员名单：(查没查过, 名单)。network=False 只用查好的（多旧都用）；True 时到期（_due）就重查。"""
    with _lock:
        cached = _roster.get(group_id)
    if cached is not None and (not network or not _due(cached)):
        return True, cached[1]
    if not network:
        return False, None
    directory = _directory()
    if directory is None:
        roster: frozenset[str] | None = None  # 没配会话存档（本机开发、测试）：没有名单可查，只看收件人名单
    else:
        try:
            got = directory.roster(group_id, max_age=DIR_RECHECK)
        except Exception:  # noqa: BLE001  查不成就当没查过，照旧显示
            log.warning("查企业微信群 %s 的成员名单失败", group_id, exc_info=True)
            return False, None
        roster = None if got is None else frozenset(got)
    with _lock:
        _roster[group_id] = (time.monotonic(), roster)
    return True, roster


def _verdict(group_id: str, staff: frozenset[str] | None, accs: frozenset[str], network: bool) -> bool:
    """接入的号一个都不在：收件人名单里没有，企业微信群成员名单里也没有（或接口查不到这个群）。"""
    if staff is None or staff & accs:
        return False
    checked, roster = _roster_of(group_id, network)
    if not checked:
        return False  # 还没查过、没查成：照旧
    if roster is None:
        return True  # 接口查不到这个群：只能看收件人名单
    return bool(roster) and not roster & accs  # 空名单是没查成


def unreachable_keys(session: Session, latest: dict[GroupKey, datetime], network: bool = False) -> set[GroupKey]:
    """这些群（群 → 最新一条消息的时间）里，接入的发送号一个都不在的。群列表用：一次判断一批，
    默认不现查企业微信（network=False），只用后台查好的群成员名单。"""
    wanted = {g: _aware(at) for (c, g), at in latest.items() if at is not None and _applies(c, g)}
    if not wanted:
        return set()
    accs = accounts(session)
    if accs is None:
        return set()
    staff = _staff_in(session, wanted)
    return {(Channel.WECOM, g) for g, ids in staff.items() if _verdict(g, ids, accs, network)}


def unreachable(session: Session, channel: Channel, group_id: str, network: bool = True) -> bool:
    """这个群里接入的发送号一个都不在（工作台回不了）。判断不了时返回 False。
    入库、分配这些后台的事用：收件人名单里没有接入的号时，可以现查企业微信群成员名单（network=True）。"""
    if not _applies(channel, group_id):
        return False
    at = session.scalar(select(func.max(Message.sent_at)).where(
        Message.channel == Channel.WECOM, Message.group_id == group_id))
    return bool(at) and (channel, group_id) in unreachable_keys(session, {(channel, group_id): at}, network)


def staff_in_group(session: Session, channel: Channel, group_id: str) -> frozenset[str] | None:
    """最新一条带收件人名单的群消息发出时，群里有哪些我方员工（企业微信 id）。判断不了（不是企业微信群、
    最近几条都没有 tolist）返回 None。发送前选号用：群接口查不到成员名单的群（客户自己建的群）只能靠这个
    知道哪个发送号在群里（泡泡 #50：只有平台-小帆在的群，转给 BI 组的人会选数帆小易，发不出去）。"""
    if not _applies(channel, group_id):
        return None
    at = session.scalar(select(func.max(Message.sent_at)).where(
        Message.channel == Channel.WECOM, Message.group_id == group_id))
    return _staff_in(session, {group_id: _aware(at)}).get(group_id) if at else None


def refresh(session: Session) -> int:
    """后台每分钟一轮：收件人名单里没有接入的号的群，查（或按 DIR_RECHECK 重查）企业微信群成员名单，
    群列表就能直接用查好的结果。第一轮先把所有企业微信群最新一条消息的收件人名单读进来。返回这轮查了几个群。"""
    global _warmed
    accs = accounts(session)
    if accs is None:
        return 0
    if not _warmed:
        latest = dict(session.execute(select(Message.group_id, func.max(Message.sent_at))
                                      .where(Message.channel == Channel.WECOM).group_by(Message.group_id)).all())
        _staff_in(session, {g: _aware(at) for g, at in latest.items() if _applies(Channel.WECOM, g)})
        _warmed = True
    with _lock:
        candidates = [g for g, (_, staff) in _seen.items() if staff is not None and not staff & accs]
        due = [g for g in candidates if _due(_roster.get(g))]
    for g in due:
        _roster_of(g, network=True)
    return len(due)


def release(session: Session, conv: Conversation, now: datetime | None = None) -> int:
    """结束没接入的群里进行中的会话：还没回复的客户消息随会话结束（不删，留记录，和手动结束一样），
    没发出去的回复不再发。返回随会话结束的客户消息数。不提交。"""
    from app import send_queue
    now = now or datetime.now(timezone.utc)
    open_sugs = session.scalars(
        select(Suggestion).join(Message, Message.id == Suggestion.message_id)
        .where(Message.channel == conv.channel, Message.group_id == conv.group_id,
               Suggestion.status.in_(OPEN_SUGGESTION))).all()
    for sug in open_sugs:
        sug.status, sug.handled_by, sug.handled_at = SuggestionStatus.CLOSED, ENDED_BY, now
        sug.note = NOTE
    for task in session.scalars(select(SendTask).where(
            SendTask.channel == conv.channel, SendTask.group_id == conv.group_id, SendTask.replaced_by.is_(None),
            SendTask.status.in_(send_queue.NEEDS_ACTION))).all():
        send_queue.dismiss_task(session, task)
    conv.ended_at, conv.ended_by, conv.closed_count = now, ENDED_BY, len(open_sugs)
    return len(open_sugs)


def release_group(session: Session, channel: Channel, group_id: str) -> bool:
    """群里来了新消息、看出接入的号都不在（号被移出群等）：有进行中的会话就结束。返回有没有结束。"""
    from app import routing
    conv = routing.current(session, channel, group_id, lock=True)
    if conv is None:
        return False
    names = _handler_names(conv)
    release(session, conv)
    session.commit()
    log.info("群 %s 里接入的企业微信号都不在了，结束进行中的会话（%s）", group_id, names or "没分给人")
    return True


def _handler_names(conv: Conversation) -> str:
    from app import routing
    return "、".join(r.staff.name for r in routing.handler_rows(conv))


def release_once(session: Session) -> int:
    """上线前已经开在这类群里的会话（如分给了姜瑜、王博的几个）：结束一次。之后靠来消息时判断，不再整体扫。
    判断不了（发送电脑还没认出号）时不记「跑过」，下次启动再试。"""
    if session.get(SyncCursor, RELEASE_KEY) is not None:
        return 0
    if accounts(session) is None:
        return 0
    convs = list(session.scalars(select(Conversation).where(
        Conversation.channel == Channel.WECOM, Conversation.ended_at.is_(None))))
    latest = dict(session.execute(select(Message.group_id, func.max(Message.sent_at)).where(
        Message.channel == Channel.WECOM, Message.group_id.in_([c.group_id for c in convs]))
        .group_by(Message.group_id)).all()) if convs else {}
    hidden = unreachable_keys(session, {(Channel.WECOM, g): at for g, at in latest.items()}, network=True)
    ended = 0
    for conv in convs:
        if (conv.channel, conv.group_id) in hidden:
            names = _handler_names(conv)
            closed = release(session, conv)
            log.info("群 %s 里没有接入的企业微信号，结束进行中的会话（%s，随会话结束的客户消息 %d 条）",
                     conv.group_id, names or "没分给人", closed)
            ended += 1
    session.add(SyncCursor(key=RELEASE_KEY, value=str(ended)))
    session.commit()
    return ended


def forget() -> None:
    """测试用：清掉缓存。"""
    global _warmed
    with _lock:
        _seen.clear()
        _roster.clear()
        _warmed = False
