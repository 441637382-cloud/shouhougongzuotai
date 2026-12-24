"""自动发送队列。

流程：技术支持在工作台确认发送 → 建一条发送任务排队 → 电脑端发送程序（windows-agent/）领取任务，
操作官方企业微信客户端打开对应的群、核对群名、粘贴并发送 → 回报成功或失败。

安全约束：
- 只有人在工作台点了确认才会建任务；
- 发送端离线、群名未知、有同名群时直接拒绝，提示人工发送，不排队碰运气；
- 两次发送之间有最小间隔，每个群每小时有条数上限；
- 排队太久的任务自动取消（避免发送端恢复后才发出过时的回复）；
- 发送中太久没回报的任务标记为「结果未知」，不自动重发，由人到群里确认，避免重复发送。
"""

import logging
import re
import uuid
import time
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, delete, distinct, event, func, or_, select, update
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError

from app.config import settings
from app.models import (Attachment, CandidateStatus, Channel, GroupSendAgent, KnowledgeCandidate, Message,
                        MessageType, QaEntry, Role, SendAgent, SendMembership, SendStatus, SendTask, Staff, Suggestion, SuggestionStatus,
                        SyncCursor, Team)

log = logging.getLogger(__name__)
S = SendStatus
# 发送还没有结果、需要人跟进的状态：这些建议留在「待处理」里
PENDING = {S.QUEUED, S.SENDING, S.FAILED, S.CANCELLED}
NEEDS_ACTION = {S.FAILED, S.CANCELLED}  # 没发出去，要有人重发或标成已另外发出
SUPPORTED_CHANNELS = {Channel.WECOM, Channel.FEISHU, Channel.DINGTALK, Channel.POPO}


# 发不出去时让同事找谁（12-07 用户定）：同事们不在客户群里，没有「复制后自己发」这条路，
# 一律请他们在泡泡群里 @ 技术支持小易 机器人，或直接找易永洁。前端 web/src/api.ts 的 SEND_HELP 与此一致。
SEND_HELP = "请在泡泡「大数据客户成功部」群 @技术支持小易，或直接找易永洁"


def not_sent(reason: str) -> str:
    """发不出去的提示：原因 + 消息没发出去 + 找谁。用大白话，不说「发送号」这类词。"""
    return f"{reason.rstrip('。，；')}，消息没发出去。{SEND_HELP}"


class SendRejected(Exception):
    """不能自动发送（给人看的原因）。"""


class SendNeedsConfirm(SendRejected):
    def __init__(self, message: str, agent: SendAgent):
        self.agent_id, self.label = agent.agent_id, label(agent)
        super().__init__(f"{message}。要改用 {self.label} 发吗？")


def rejection_detail(exc: SendRejected):
    if isinstance(exc, SendNeedsConfirm):
        return {"code": "confirm_agent", "message": str(exc), "agent_id": exc.agent_id, "label": exc.label}
    return str(exc)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    # SQLite 读回的时间不带时区，统一按 UTC 处理
    return dt.replace(tzinfo=timezone.utc) if dt and dt.tzinfo is None else dt


def enabled() -> bool:
    return bool(settings.send_agent_token)


def online_agents(session: Session) -> list[SendAgent]:
    cutoff = _now() - timedelta(seconds=settings.send_agent_offline_seconds)
    return list(session.scalars(select(SendAgent).where(SendAgent.last_seen >= cutoff).order_by(SendAgent.agent_id)))


def ready_agents(session: Session) -> list[SendAgent]:
    return [a for a in online_agents(session) if a.wecom_ready]



def known_agents(session: Session) -> list[SendAgent]:
    cutoff = _now() - timedelta(days=settings.send_agent_forget_days)
    return list(session.scalars(select(SendAgent).where(SendAgent.last_seen >= cutoff).order_by(SendAgent.agent_id)))


def is_online(agent: SendAgent) -> bool:
    return bool(agent.last_seen and _aware(agent.last_seen) >= _now() - timedelta(seconds=settings.send_agent_offline_seconds))


def is_ready(agent: SendAgent) -> bool:
    return is_online(agent) and agent.wecom_ready


def label(agent: SendAgent) -> str:
    """发送电脑显示的名字：用登录的企业微信号的名字（12-07 用户要求，如「数帆小易」）；还没认出号时用电脑名。"""
    return agent.account_name or agent.agent_id


def _names(agents) -> str:
    """给人看的几个企业微信名：「数帆小易」、「平台-小数」"""
    return "、".join(f"「{label(a)}」" for a in agents)


def _state(agents) -> str:
    """这几个号为什么发不了，用大白话：连着但屏幕锁了（12-07 数帆小易那台笔记本没人碰 5 分钟就待机锁屏）、
    要扫码的直接说；别的都说没连上（细节鼠标停在顶部状态上能看到）。"""
    details = [a.detail or "" for a in agents if is_online(a)]
    if any("锁" in d for d in details):
        return "那台电脑屏幕锁了，要有人去电脑上解锁"
    if any("扫码" in d for d in details):
        return "要扫码登录"
    return "现在没连上"


def account_name(session: Session, account_id: str | None) -> str | None:
    if not account_id:
        return None
    return session.scalar(select(Message.sender_name).where(
        Message.channel == Channel.WECOM, Message.sender_id == account_id,
        Message.sender_name.is_not(None), Message.sender_name != "").order_by(Message.sent_at.desc()).limit(1))


def set_account(session: Session, agent: SendAgent, account_id: str | None, source: str | None) -> None:
    if agent.account_id != account_id:
        session.execute(delete(SendMembership).where(SendMembership.agent_id == agent.agent_id))
        # 换号前的号记下来：它以前发的消息仍算这个组的号（会话页放右边、认工作台发的）
        old = agent.account_id
        former = [a for a in agent.former_accounts or [] if a not in (old, account_id)]
        agent.former_accounts = [*former, old] if old else former or None
    agent.account_id, agent.account_source = account_id, source
    agent.account_name = account_name(session, account_id)


def accounts_of(agent: SendAgent | None, taken: Collection[str] = ()) -> set[str]:
    """这台发送电脑现在和以前登录过的企业微信号。taken：别的发送电脑现在登录的号，以前的号里有它就不算这台的。"""
    if agent is None:
        return set()
    return {a for a in [agent.account_id, *(x for x in agent.former_accounts or [] if x not in taken)] if a}


LEARN_DAYS = 30  # 认号只看最近这么多天发出的任务，库大了也不慢
_last_learned = float("-inf")  # 设置页上次认号的时间（心跳里另有每台 5 分钟一次的节流）


def learn_accounts(session: Session, min_interval: float = 0) -> None:
    """认出每台发送电脑登录的是哪个企业微信号：它发出的回复在会话存档里是谁说的。

    管理员指定过的不改。min_interval：距上次认号不到这么多秒就跳过（页面定时刷新时用）。
    """
    global _last_learned
    if min_interval:
        now = time.monotonic()
        if now - _last_learned < min_interval:
            return
        _last_learned = now
    learnable = list(session.scalars(select(SendAgent.agent_id).where(
        or_(SendAgent.account_source.is_(None), SendAgent.account_source != "admin"))))
    if not learnable:
        return
    counts = _task_senders(session, learnable)
    for agent in session.scalars(select(SendAgent)).all():
        if agent.account_source == "admin" or not counts.get(agent.agent_id):
            continue
        chosen = sorted(counts[agent.agent_id].items(), key=lambda pair: (-pair[1], pair[0]))[0][0]
        set_account(session, agent, chosen, "learned")
    session.flush()


def _task_senders(session: Session, agent_ids: list[str]) -> dict[str, Counter]:
    """最近 LEARN_DAYS 天这几台发出的企业微信回复，在会话存档里各是哪个号说的、几次（文字一样、10 分钟内的本企业号）。"""
    from app.channels.wecom.archive import sender_kind

    since = _now() - timedelta(days=LEARN_DAYS)
    rows = session.execute(select(SendTask.agent_id, Message.sender_id, Message.sent_at, SendTask.created_at)
        .join(Message, and_(Message.channel == SendTask.channel, Message.group_id == SendTask.group_id,
                            Message.content == SendTask.content, Message.sent_at >= SendTask.created_at))
        .where(SendTask.channel == Channel.WECOM, SendTask.status == S.SENT, SendTask.created_at >= since,
               SendTask.agent_id.in_(agent_ids), SendTask.content != ""))
    counts: dict[str, Counter] = {}
    for agent_id, sender, sent, created in rows:
        if _aware(sent) <= _aware(created) + timedelta(minutes=10) and sender_kind(sender) == "internal":
            counts.setdefault(agent_id, Counter())[sender] += 1
    return counts


FORMER_KEY = "send_agents_former_accounts"
FORMER_MIN = 20  # 一个号至少替这台发出过这么多条才算它以前登录的号（偶尔有同事刚好说了一样的「好的」不算）
FORMER_DAYS = 14


def _recent_task_senders(session: Session) -> dict[str, Counter]:
    """和 _task_senders 一样的认法，但在程序里对：先取最近 FORMER_DAYS 天的发送任务和这些群里本企业号说的话，
    按群和文字对上（库里按文字连表要把每个群发出后的消息都扫一遍，所有发送电脑一起认太慢）。"""
    from app.channels.wecom.archive import sender_kind

    since = _now() - timedelta(days=FORMER_DAYS)
    tasks = session.execute(select(SendTask.agent_id, SendTask.group_id, SendTask.content, SendTask.created_at).where(
        SendTask.channel == Channel.WECOM, SendTask.status == S.SENT, SendTask.created_at >= since,
        SendTask.agent_id.is_not(None), SendTask.content != "")).all()
    said: dict[tuple[str, str], list[tuple[str, datetime]]] = {}
    groups = sorted({g for _, g, _, _ in tasks})
    for i in range(0, len(groups), 200):
        for group_id, sender, content, sent in session.execute(
                select(Message.group_id, Message.sender_id, Message.content, Message.sent_at).where(
                    Message.channel == Channel.WECOM, Message.group_id.in_(groups[i:i + 200]), Message.sent_at >= since)):
            if sender and sender_kind(sender) == "internal":
                said.setdefault((group_id, content), []).append((sender, _aware(sent)))
    counts: dict[str, Counter] = {}
    for agent_id, group_id, content, created in tasks:
        start = _aware(created)
        for sender, sent in said.get((group_id, content), ()):
            if start <= sent <= start + timedelta(minutes=10):
                counts.setdefault(agent_id, Counter())[sender] += 1
    return counts


def remember_former_accounts_once() -> None:
    """记下每台以前登录过的企业微信号（只跑一次，后台跑）：换号功能上线前换过号的（12-18 一号机从数帆小易换回原号），
    按最近发出的回复在存档里是谁说的补上；之后再换号由 set_account 记。"""
    from app import db

    with db.SessionLocal() as session:
        if session.get(SyncCursor, FORMER_KEY) is not None:
            return
        agents = list(session.scalars(select(SendAgent)))
        current = {a.account_id for a in agents if a.account_id}
        counts = _recent_task_senders(session) if agents else {}
        added = []
        for agent in agents:
            found = [acct for acct, n in (counts.get(agent.agent_id) or Counter()).most_common()
                     if n >= FORMER_MIN and acct not in current and acct not in (agent.former_accounts or [])]
            if found:
                agent.former_accounts = [*(agent.former_accounts or []), *found]
                added.append(f"{agent.agent_id}:{','.join(found)}")
        session.add(SyncCursor(key=FORMER_KEY, value=("; ".join(added) or "none")[:128]))
        session.commit()
        if added:
            log.info("补记发送电脑以前登录过的企业微信号：%s", "; ".join(added))


def _directory_member_ids(channel: Channel, group_id: str, fresh: bool = False, max_age: float | None = None) -> set[str]:
    if channel != Channel.WECOM:
        return set()
    from app.channels.wecom.archive import get_syncer
    syncer = get_syncer()
    return syncer.directory.member_ids(group_id, fresh=fresh, max_age=max_age) if syncer and syncer.directory else set()


def _cached_member_ids(channel: Channel, group_id: str) -> set[str]:
    """只看缓存的企业微信成员名单，不去企业微信查（多旧都用）。"""
    if channel != Channel.WECOM:
        return set()
    from app.channels.wecom.archive import get_syncer
    syncer = get_syncer()
    return syncer.directory.cached_member_ids(group_id) if syncer and syncer.directory else set()


def membership(session: Session, channel: Channel, group_id: str, agent: SendAgent, fresh: bool = True,
               recheck: float | None = None, network: bool = True) -> bool | None:
    """这台发送电脑登录的号在不在这个群里。True 在，False 不在，None 不知道。

    发送程序回报过「搜不到群」只说明那一次没搜到：企业微信的成员名单里有这个号、或者之后会话存档里
    这个号在群里说过话，就仍然算在群里（12-03 真机上 POPO 挡住了企业微信，没搜到群，被误记成不在群里）。
    fresh：成员名单里没有这个号时是否重查最新的名单（发送前要准；分会话时用缓存就够，免得频繁查企业微信）。
    recheck：缓存的名单超过这么多秒就重查（默认 10 分钟）。
    network=False：只用缓存的成员名单，不去企业微信查（只为显示的地方用，不让页面等企业微信）。
    """
    from app.channels.wecom import single
    if channel == Channel.WECOM and (ids := single.parse(group_id)):
        return bool(agent.account_id and agent.account_id == ids[0])
    recorded = session.get(SendMembership, (channel, group_id, agent.agent_id))
    if recorded is not None and recorded.account_id == agent.account_id and recorded.member:
        return True
    if not agent.account_id:
        return recorded.member if recorded is not None and recorded.account_id is None else None
    spoke = select(Message.id).where(Message.channel == channel, Message.group_id == group_id,
                                     Message.sender_id == agent.account_id)
    stale = recorded is not None and recorded.account_id != agent.account_id
    if recorded is not None and not stale:
        # 记过「搜不到」：只认那之后的发言
        spoke = spoke.where(Message.sent_at > recorded.updated_at)
    if session.scalar(spoke.limit(1)):
        return True
    ids = _directory_member_ids(channel, group_id, max_age=recheck) if network else _cached_member_ids(channel, group_id)
    if ids and agent.account_id not in ids and fresh and network:
        # 缓存的名单可能是这个号进群前查的（12-03 新群「科博达」里有数帆小易，却被判成不在群里）：再查一次最新的
        ids = _directory_member_ids(channel, group_id, fresh=True) or ids
    if ids and agent.account_id in ids:
        return True
    if recorded is not None and not stale:
        return False
    if not ids and channel == Channel.WECOM:
        # 企业微信没给成员名单（客户自己建的群两个接口都查不到）：看会话存档里最新一条消息的收件人（泡泡 #50）
        from app import reach
        staff = reach.staff_in_group(session, channel, group_id)
        if staff is not None:
            return agent.account_id in staff
    return False if ids else None


def handling_team(session: Session, staff: Staff | None, channel: Channel, group_id: str) -> uuid.UUID | None:
    from app import routing
    if staff and staff.team_id:
        team = session.get(Team, staff.team_id)
        return team.ops_for_team_id if team and team.ops_for_team_id else staff.team_id
    owner = routing.owner_of(session, channel, group_id)
    return owner.team_id if owner else None


def primary(session: Session, agents: list[SendAgent], channel: Channel, group_id: str,
            team_id: uuid.UUID | None) -> SendAgent | None:
    if not agents:
        return None
    preferred = session.get(GroupSendAgent, (channel, group_id, str(team_id) if team_id else ""))
    if preferred:
        chosen = next((a for a in agents if a.agent_id == preferred.agent_id), None)
        if chosen:
            return chosen
    def key(a):
        sent_at = session.scalar(select(func.max(SendTask.finished_at)).where(
            SendTask.agent_id == a.agent_id, SendTask.status == S.SENT,
            SendTask.channel == channel, SendTask.group_id == group_id))
        spoke_at = session.scalar(select(func.max(Message.sent_at)).where(
            Message.channel == channel, Message.group_id == group_id, Message.sender_id == a.account_id)) if a.account_id else None
        recent = max((_aware(t).timestamp() for t in (sent_at, spoke_at) if t), default=0)
        total = session.scalar(select(func.count(SendTask.id)).where(SendTask.agent_id == a.agent_id, SendTask.status == S.SENT))
        return (-recent, -total, a.agent_id)
    return min(agents, key=key)


@dataclass
class Route:
    agent: SendAgent | None
    team_id: uuid.UUID | None
    confirm: SendAgent | None = None
    message: str | None = None


def route(session: Session, channel: Channel, group_id: str, team_id: uuid.UUID | None,
          agent_id: str | None = None, exclude: Collection[str] = ()) -> Route:
    from app.channels.wecom import single
    ids = single.parse(group_id) if channel == Channel.WECOM else None
    if ids:
        all_accounts = list(session.scalars(select(SendAgent).where(SendAgent.account_id == ids[0])))
        name = next((a.account_name for a in all_accounts if a.account_name), None) or account_name(session, ids[0]) or ids[0]
        matches = [a for a in all_accounts if a.agent_id not in exclude and (not agent_id or a.agent_id == agent_id)]
        if not matches:
            return Route(None, team_id, message=f'单聊只能用企业微信「{name}」回复，它现在没连上工作台')
        ready = [a for a in matches if is_ready(a)]
        if not ready:
            return Route(None, team_id, message=f'单聊要用的企业微信「{name}」现在没连上')
        supported = [a for a in ready if 'single_chat' in (a.features or [])]
        if not supported:
            return Route(None, team_id, message=f'企业微信「{name}」那台电脑上的发送程序版本太旧，还不会发单聊')
        return Route(primary(session, supported, channel, group_id, team_id), team_id)
    agents = [a for a in known_agents(session) if a.agent_id not in exclude]
    if agent_id:
        agent = next ( (a for a in agents if a.agent_id == agent_id), None)
        if agent is None:
            return Route(None, team_id, message="找不到选的那台发送电脑")
        if not is_ready(agent):
            return Route(None, team_id, message="选的那个企业微信现在没连上")
        if membership(session, channel, group_id, agent) is False:
            return Route(None, team_id, message="选的那个企业微信不在这个群里")
        return Route(agent, team_id)
    if len(agents) == 1 and len(known_agents(session)) == 1 and not exclude:
        return Route(agents[0] if is_ready(agents[0]) else None, team_id,
                     message=None if is_ready(agents[0]) else f"发消息用的企业微信{_names(agents)}{_state(agents)}")
    if not agents:
        return Route(None, team_id, message="发消息用的企业微信现在没连上")
    states = [(a, membership(session, channel, group_id, a)) for a in agents]
    known = [a for a, member in states if member is True]
    pool = known or [a for a, member in states if member is None]
    if not pool:
        return Route(None, team_id, message="我们发消息用的企业微信都不在这个群里（刚拉进群的话，过 1 分钟再发）")
    same = [a for a in pool if team_id and a.team_id == team_id]
    if same:
        ready = [a for a in same if is_ready(a)]
        if ready:
            return Route(primary(session, ready, channel, group_id, team_id), team_id)
        team = session.get(Team, team_id)
        message = f"{team.name if team else '本组'}发消息用的企业微信{_names(same)}{_state(same)}"
        other = [a for a in pool if a.team_id != team_id and is_ready(a)]
        other_primaries = []
        for other_team in {a.team_id for a in other}:
            choice = primary(session, [a for a in other if a.team_id == other_team], channel, group_id, other_team)
            if choice:
                other_primaries.append(choice)
        return Route(None, team_id, primary(session, other_primaries, channel, group_id, None), message)
    ready = [a for a in pool if is_ready(a)]
    if ready:
        return Route(primary(session, ready, channel, group_id, team_id), team_id)
    if known:
        return Route(None, team_id, message=f"这个群里发消息用的企业微信{_names(pool)}{_state(pool)}")
    # 剩下的号只是「不知道在不在群里」，又不在线：把在线但不在群里的号也说出来，免得以为是号掉线了
    outside = [a for a, member in states if member is False]
    message = f"发消息用的企业微信{_names(pool)}{_state(pool)}（也还没确认在不在这个群里）"
    if outside:
        message += f"；{_names(outside)}不在这个群的成员名单里（刚拉进群的话，过 1 分钟再发）"
    return Route(None, team_id, message=message)


def _reroute(session: Session, task: SendTask, exclude: Collection[str]) -> Route:
    result = route(session, task.channel, task.group_id, task.team_id, exclude=exclude)
    from app.channels.wecom import single
    if task.channel == Channel.WECOM and single.is_single(task.group_id):
        return result
    # 失败或掉线不能因排除原号而静默跨组；原组在群里有号即需要确认。
    if result.agent and task.team_id and result.agent.team_id != task.team_id:
        same = [a for a in known_agents(session) if a.team_id == task.team_id and
                (a.agent_id in exclude or membership(session, task.channel, task.group_id, a) is not False)]
        if same:
            return Route(None, task.team_id, result.agent, "本组发消息用的企业微信暂时发不了")
    return result


def _handoff(task: SendTask, text: str) -> None:
    task.handoff = f"{task.handoff}；{text}" if task.handoff else text


def _record_membership(session: Session, task: SendTask, agent_id: str, member: bool, source: str) -> None:
    agent = session.get(SendAgent, agent_id)
    row = session.get(SendMembership, (task.channel, task.group_id, agent_id))
    if row is None:
        row = SendMembership(channel=task.channel, group_id=task.group_id, agent_id=agent_id)
        session.add(row)
    row.member, row.source, row.account_id, row.updated_at = member, source, agent.account_id if agent else None, _now()
    session.flush()

def target_group_name(session: Session, channel: Channel, group_id: str) -> str:
    """群在企业微信客户端里显示的名字。发送程序靠它搜索并核对，不唯一时拒绝，宁可不发也不发错群。

    单聊按好友名单里现在的备注（改过备注的，聊天记录里还是旧名字）；还没聊过的好友只有好友名单里的名字。"""
    from app.channels.wecom import friends, single
    ids = single.parse(group_id) if channel == Channel.WECOM else None
    friend = friends.friend(session, group_id) if ids else None
    name = friend.name if friend else session.scalar(
        select(Message.group_name)
        .where(Message.channel == channel, Message.group_id == group_id,
               Message.group_name.is_not(None), Message.group_name != "")
        .order_by(Message.sent_at.desc())
        .limit(1)
    )
    if ids and (not name or name == ids[1]):
        # 刚加的好友：聊天记录里的名字还是编号，好友名单也还没同步到。只查这一个人，查到就用
        name = friends.learn(session, ids[0], ids[1], fresh=True)
        if not name:
            raise SendRejected(not_sent("刚加的好友，企业微信还没查到他的名字（发送电脑要按名字找人），没法自动发。过一两分钟再发"))
        friends.rename(session, group_id, name)
    if not name:
        raise SendRejected(not_sent("还不知道这个群在企业微信里的名字，没法自动发"))
    if ids:
        agent = session.scalar(select(SendAgent).where(SendAgent.account_id == ids[0]).limit(1))
        label_name = (agent.account_name if agent else None) or account_name(session, ids[0]) or ids[0]
        if friends.clash(session, ids[0], ids[1], name):
            raise SendRejected(not_sent(f'企业微信「{label_name}」里有不止一个好友叫「{name}」，为避免发错人没有自动发。'
                                        '请在企业微信里给其中一个改个备注，10 分钟后再发'))
        candidates = session.scalars(select(Message.group_id).where(
            Message.channel == channel, Message.group_name == name, Message.group_id != group_id).distinct())
        if any((parsed := single.parse(g)) and parsed[0] == ids[0] for g in candidates):
            raise SendRejected(not_sent(f'企业微信「{label_name}」里有不止一个联系人叫「{name}」，为避免发错人没有自动发'))
        return name
    others = session.scalar(
        select(func.count(distinct(Message.group_id))).where(
            Message.channel == channel, Message.group_name == name, Message.group_id != group_id,
            or_(Message.channel != Channel.WECOM, ~Message.group_id.startswith(single.PREFIX))
        )
    )
    if others:
        raise SendRejected(not_sent(f"有不止一个群叫「{name}」，为避免发错群没有自动发"))
    return name


def _check_group_rate(session: Session, group_id: str) -> None:
    since = _now() - timedelta(hours=1)
    count = session.scalar(
        select(func.count(SendTask.id)).where(
            SendTask.group_id == group_id, SendTask.created_at >= since,
            SendTask.status.in_([S.QUEUED, S.SENDING, S.SENT]),
        )
    )
    if count >= settings.send_group_max_per_hour:
        raise SendRejected(not_sent(f"这个群 1 小时内已自动发了 {count} 条，到上限了"))


def latest_task(session: Session, suggestion_id: uuid.UUID) -> SendTask | None:
    return session.scalar(
        select(SendTask).where(SendTask.suggestion_id == suggestion_id).order_by(SendTask.created_at.desc()).limit(1)
    )


def _reflow_on_commit(session: Session, suggestion_id: uuid.UUID) -> None:
    """回复真正发到群里后才进历史经验和候选知识。等这次提交成功再交给后台。"""
    tx = session.get_nested_transaction() or session.get_transaction()
    session.info.setdefault("sent_replies", {}).setdefault(tx, set()).add(suggestion_id)


@event.listens_for(Session, "after_commit")
def _reflow_sent(session: Session) -> None:
    """后台另开连接读建议，等发送结果真正提交后再交给它。"""
    pending = session.info.get("sent_replies")
    if not pending:
        return
    tx = session.get_nested_transaction() or session.get_transaction()
    ids = pending.pop(tx, None)
    if not ids:
        return
    if tx.parent is not None:
        pending.setdefault(tx.parent, set()).update(ids)
        return
    from app.ai import reflow, worker

    for sid in ids:
        worker.submit(reflow.after_reply, sid)


@event.listens_for(Session, "after_transaction_end")
def _forget_sent(session, transaction):
    # 保存点或整个事务回滚时，丢掉对应的回流请求。
    if "sent_replies" in session.info:
        session.info["sent_replies"].pop(transaction, None)
        if not session.info["sent_replies"]:
            session.info.pop("sent_replies")


def _before_answer(sug: Suggestion, task: SendTask) -> bool:
    # 先自动发「收到」，后来手动给了正式答复：旧发送任务可能仍是最后一个，不能再改正式答复。
    return bool(sug.acked_at and sug.handled_at and _aware(task.created_at) < _aware(sug.handled_at))


def sync_edited_reply(session: Session, task: SendTask, previous: str) -> None:
    if not task.suggestion_id:
        return
    sug = session.get(Suggestion, task.suggestion_id)
    if sug is None:
        return
    if sug.ack_content == previous:
        sug.ack_content = task.content
    if not _before_answer(sug, task) and sug.final_content == previous:
        sug.final_content = task.content


def _sync(session: Session, task: SendTask) -> None:
    """把任务状态同步到建议上（只同步该建议最近的一次任务）。状态变了才调用。"""
    if task.status == S.SENT:
        from app import answered

        answered.after_sent(session, task)  # 工作台回了一条：点发送之前客户发的都算已回复
    if task.suggestion_id is None:
        return
    latest = latest_task(session, task.suggestion_id)
    if latest is not None and latest.id != task.id:
        return
    sug = session.get(Suggestion, task.suggestion_id)
    if _before_answer(sug, task):
        return
    if task.status == S.SENT and sug.send_status != S.SENT and sug.status in REPLIED:
        _reflow_on_commit(session, sug.id)
    agent = session.get(SendAgent, task.agent_id or task.assigned_agent) if task.agent_id or task.assigned_agent else None
    sug.send_agent = label(agent) if agent else (task.agent_id or task.assigned_agent)
    sug.send_status = task.status
    sug.send_error = task.error if task.status == S.FAILED else None
    sug.sent_at = task.finished_at if task.status == S.SENT else None


def _check_send_limits(session: Session, channel: Channel, attachment_ids: list[uuid.UUID]) -> None:
    """渠道发不了这么大的文件：建任务前就说清楚，不等渠道接口报错。"""
    from app import attachments

    for aid in attachment_ids or []:
        att = session.get(Attachment, aid)
        problem = att and attachments.send_limit_problem(channel, att.filename, att.size, att.is_image)
        if problem:
            raise SendRejected(problem)


def enqueue(session: Session, channel: Channel, group_id: str, content: str, attachment_ids: list[uuid.UUID],
            operator: str | None, sug: Suggestion | None = None, mentions: list[dict] | None = None,
            *, staff: Staff | None = None, agent_id: str | None = None, quote: Message | None = None) -> SendTask:
    """建发送任务（调用方负责 commit）。不能自动发送时抛 SendRejected。

    mentions：文字里要真正 @ 的群成员（mentions.check 核对过的），发送程序在企业微信里逐个 @。
    quote：引用回复的那条群消息（quotes.check 核对过的）。
    """
    from app.schemas import strip_controls

    content = strip_controls(content)  # 名字里带的 DEL 等看不见的字符不发出去（泡泡 #67），重发老任务也一样
    _check_send_limits(session, channel, attachment_ids)
    if channel == Channel.DINGTALK:
        from app.channels.dingtalk.sending import enqueue as enqueue_dingtalk
        task = enqueue_dingtalk(session, group_id, content, attachment_ids, operator, sug, mentions)
        task.quote_message_id = quote.id if quote else None
        return task
    if channel == Channel.POPO:
        task = _enqueue_popo(session, group_id, content, attachment_ids, operator, sug, mentions)
        task.quote_message_id = quote.id if quote else None
        return task
    if channel == Channel.FEISHU:
        task = _enqueue_feishu(session, group_id, content, attachment_ids, operator, sug, mentions)
        task.quote_message_id = quote.id if quote else None
        return task
    if channel not in SUPPORTED_CHANNELS:
        raise SendRejected(not_sent("这个渠道还不支持自动发"))
    if not enabled():
        raise SendRejected(not_sent("自动发送未启用"))
    team_id = handling_team(session, staff, channel, group_id)
    selected = route(session, channel, group_id, team_id, agent_id)
    if selected.confirm:
        raise SendNeedsConfirm(selected.message or "本组发消息用的企业微信暂时发不了", selected.confirm)
    if not selected.agent:
        raise SendRejected(not_sent(selected.message or "没有能发这个群的企业微信"))
    if not content.strip() and not attachment_ids:
        raise SendRejected("没有要发送的内容")
    name = target_group_name(session, channel, group_id)
    _check_group_rate(session, group_id)
    from app.channels.wecom import single
    if channel == Channel.WECOM and single.is_single(group_id):
        mentions = None
    task = SendTask(suggestion_id=sug.id if sug else None, channel=channel, group_id=group_id, group_name=name,
                    content=content, attachment_ids=[str(a) for a in attachment_ids] or None,
                    mentions=mentions or None, created_by=operator, created_at=_now(),
                    assigned_agent=selected.agent.agent_id, team_id=team_id, quote_message_id=quote.id if quote else None)
    session.add(task)
    session.flush()
    _sync(session, task)
    if sug is not None:
        sug.delivery = "agent"
    return task


def _upload_allowance(session: Session, task: SendTask) -> timedelta:
    """带附件的任务多给的发送时间：每 10MB 多给 1 分钟（发送电脑要先下载，钉钉、飞书要先上传）。"""
    ids = [uuid.UUID(a) for a in task.attachment_ids or []]
    total = session.scalar(select(func.sum(Attachment.size)).where(Attachment.id.in_(ids))) if ids else 0
    return timedelta(minutes=float(total or 0) / (10 * 1024 * 1024))


def dingtalk_pending_id(task: SendTask) -> str | None:
    """钉钉先给任务号，确认发出后才换成消息号。一次只等一段。"""
    if task.channel == Channel.DINGTALK and task.external_ids:
        last = task.external_ids[-1]
        if last.startswith("task:"):
            return last.removeprefix("task:")
    return None


def expire_dingtalk_pending(session: Session, task: SendTask, now: datetime) -> bool:
    """钉钉一直查不清发没发出：过了期限就停下，请同事去群里看。带大文件的多等一会儿。"""
    deadline = (_aware(task.claimed_at or task.created_at) + timedelta(minutes=settings.send_queue_timeout_minutes)
                + _upload_allowance(session, task))
    if deadline > now:
        return False
    task.status, task.finished_at, task.timed_out = S.FAILED, now, True
    task.error = "还没查到发送结果，请先到钉钉群里确认是否发出，避免重复"
    _sync(session, task)
    return True


def expire_stale(session: Session) -> None:
    """取消排队太久的任务；发送中太久没回报的标记为结果未知。"""
    now = _now()
    queued_cutoff = now - timedelta(minutes=settings.send_queue_timeout_minutes)
    stale = select(SendTask).where(SendTask.status == S.QUEUED, SendTask.created_at < queued_cutoff).with_for_update(skip_locked=True)
    for task in session.scalars(stale).all():
        task.status, task.finished_at = S.FAILED, now
        why = "泡泡账号可能没连上" if task.channel == Channel.POPO else "飞书机器人可能没连上" if task.channel == Channel.FEISHU else "钉钉账号可能没登录" if task.channel == Channel.DINGTALK else "发消息用的企业微信可能没连上"
        task.error = (f"排队超过 {settings.send_queue_timeout_minutes} 分钟没有发出（{why}），已取消，消息没有发出。"
                      f"可以点重新发送；还发不出去，{SEND_HELP}")
        _sync(session, task)
    session.flush()
    for task in session.scalars(select(SendTask).where(
            SendTask.status == S.QUEUED, SendTask.assigned_agent.is_not(None), SendTask.channel == Channel.WECOM)
            .with_for_update(skip_locked=True)).all():
        agent = session.get(SendAgent, task.assigned_agent)
        if agent and is_ready(agent):
            continue
        unavailable_since = (_aware(agent.last_seen) + timedelta(seconds=settings.send_agent_offline_seconds)
                             if agent and not is_online(agent) else
                             (_aware(agent.unready_since) if agent and agent.unready_since else _aware(task.created_at)))
        if max(unavailable_since, _aware(task.created_at)) > now - timedelta(seconds=15):
            continue
        result = _reroute(session, task, [task.assigned_agent])
        if result.agent:
            old = label(agent) if agent else task.assigned_agent
            task.assigned_agent = result.agent.agent_id
            _handoff(task, f"{old} 离线，改由 {label(result.agent)} 发送")
            _sync(session, task)
    sending_cutoff = now - timedelta(minutes=settings.send_result_timeout_minutes)
    for task in session.scalars(
        select(SendTask).where(SendTask.status == S.SENDING,
                               SendTask.claimed_at <= max(sending_cutoff, queued_cutoff)).with_for_update(skip_locked=True)
    ).all():
        if dingtalk_pending_id(task):
            expire_dingtalk_pending(session, task, now)
            continue
        if _aware(task.claimed_at) > sending_cutoff - _upload_allowance(session, task):
            continue  # 带着大文件：下载、上传要多花时间，还没到它的期限
        task.status, task.finished_at, task.timed_out = S.FAILED, now, True
        task.error = ("泡泡发送结果未知，请先到泡泡会话里确认是否发出，避免重复" if task.channel == Channel.POPO else
                      "钉钉发送结果未知，请先到钉钉群里确认是否发出，避免重复" if task.channel == Channel.DINGTALK else
                      "飞书发送结果未知，请先到飞书群里确认是否发出，避免重复" if task.channel == Channel.FEISHU else
                      "发送程序一直没有回报结果，可能发出了也可能没有。请先到企业微信群里看一下，确认没发出再重新发送，避免重复")
        _sync(session, task)
    expire_recalls(session)
    session.commit()


def expire_stale_if_due(session: Session) -> None:
    """页面读群列表、聊天记录时顺手做的 expire_stale：先用一条不加锁的查询看有没有它可能要处理的任务，
    没有就不加锁、不提交（12-18 每次读页面都加锁查四遍再提交，一分钟上百次，绝大多数什么都没改）。"""
    now = _now()
    queued_cutoff = now - timedelta(minutes=settings.send_queue_timeout_minutes)
    sending_cutoff = now - timedelta(minutes=settings.send_result_timeout_minutes)
    due = session.scalar(select(SendTask.id).where(or_(
        and_(SendTask.status == S.QUEUED, SendTask.created_at < queued_cutoff),
        and_(SendTask.status == S.QUEUED, SendTask.assigned_agent.is_not(None), SendTask.channel == Channel.WECOM),
        and_(SendTask.status == S.SENDING, SendTask.claimed_at <= max(sending_cutoff, queued_cutoff)),
        SendTask.recall_status.in_(RECALL_ACTIVE))).limit(1))
    if due is not None:
        expire_stale(session)


def has_queued(session: Session, agent_id: str) -> bool:
    """有没有在排队的任务（发送程序等任务时用来快速看一眼）。"""
    return session.scalar(select(SendTask.id).where(SendTask.status == S.QUEUED,
        or_(SendTask.assigned_agent == agent_id, SendTask.assigned_agent.is_(None)),
        or_(SendTask.retry_at.is_(None), SendTask.retry_at <= _now())).limit(1)) is not None


OLD_AGENT_MENTION = "发送电脑上的发送程序是旧版本，{names}没 @ 上，按普通文字发出，对方收不到 @ 提醒。请更新发送程序"
TWIN_QUOTE = "这个群里还有一张和它几乎一样的图片，怕引用错，改成在回复开头写明引用的是几点发的那张"
OLD_AGENT_QUOTE = "发送电脑上的发送程序是旧版本，不会在企业微信里点「引用」，改成在回复开头写明引用的话。请更新发送程序"


def _quotes_twin(session: Session, task: SendTask, agent_id: str) -> bool:
    """引用的是图片、企业微信的引用条又看不到图（单聊、引用这个号自己发的），偏偏还有一张几乎一样的图。"""
    from app import quotes
    from app.channels.wecom import single

    quoted = session.get(Message, task.quote_message_id) if task.quote_message_id and task.channel == Channel.WECOM else None
    if quoted is None or quoted.msg_type != MessageType.IMAGE or task.quote_mode == "text":
        return False
    agent = session.get(SendAgent, agent_id)
    own = bool(agent and agent.account_id and agent.account_id == quoted.sender_id)
    return (own or single.is_single(task.group_id)) and quotes.has_twin(session, quoted)


def claim(session: Session, agent_id: str, features: list[str] | None = None) -> tuple[SendTask | None, float]:
    """发送程序领取下一条任务。返回 (任务或 None, 建议多少秒后再来)。

    features 是发送程序会做的事。旧版本没有 mentions：任务照常交给它（「@名字」按普通文字发出），
    并先记下提示，发出后工作台能看到这些人没有真正 @ 上。
    """
    expire_stale(session)
    last = _aware(session.scalar(select(func.max(SendTask.claimed_at)).where(SendTask.agent_id == agent_id)))
    agent = session.get(SendAgent, agent_id)
    retry_last = _aware(agent.retry_claimed_at) if agent else None
    if retry_last and (last is None or retry_last > last):
        last = retry_last
    if last is not None:
        wait = settings.send_min_interval_seconds - (_now() - last).total_seconds()
        if wait > 0:
            return None, wait
    now = _now()
    mine = and_(SendTask.status == S.QUEUED, or_(SendTask.assigned_agent == agent_id, SendTask.assigned_agent.is_(None)))
    from app.channels.wecom import single
    not_single = or_(SendTask.channel != Channel.WECOM, ~SendTask.group_id.startswith(single.PREFIX))
    if 'single_chat' not in (features or []) or not agent or not agent.account_id:
        mine = and_(mine, not_single)
    else:
        mine = and_(mine, or_(not_single, SendTask.group_id.startswith(single.make_id(agent.account_id, ''), autoescape=True)))
    task = session.scalar(
        select(SendTask).where(mine, or_(SendTask.retry_at.is_(None), SendTask.retry_at <= now))
        .order_by(SendTask.created_at).limit(1).with_for_update(skip_locked=True)
    )
    if task is None:
        later = _aware(session.scalar(select(func.min(SendTask.retry_at)).where(mine, SendTask.retry_at > now)))
        return None, (later - now).total_seconds() if later else 0
    if task.auto_retries and (match := _already_in_group(session, task)):
        # 文字已经发了，不能再整条发一次。附件没对上时留给同事确认。
        task.finished_at = now
        if match.complete:
            task.status, task.error = S.SENT, None
            _handoff(task, f"重试前在会话存档里看到 {match.messages[0].sender_name or '同事'} 已经把这条发到群里了，没有再发")
        else:
            task.status = S.FAILED
            task.error = "群里已经有同样的文字，附件没看到发出去，请确认后重发附件"
        _sync(session, task)
        session.commit()
        return None, 0
    twin = _quotes_twin(session, task, agent_id)
    # 条件更新：多个发送程序同时领取时只有一个能拿到
    claimed = session.execute(
        update(SendTask).where(SendTask.id == task.id, SendTask.status == S.QUEUED,
                               or_(SendTask.assigned_agent == agent_id, SendTask.assigned_agent.is_(None)))
        .values(status=S.SENDING, agent_id=agent_id, claimed_at=_now())
    ).rowcount
    if not claimed:
        session.rollback()
        return None, 0
    session.refresh(task)
    if task.mentions and "mentions" not in (features or []):
        names = "、".join(f"「{m.get('name')}」" for m in task.mentions)
        task.warning = OLD_AGENT_MENTION.format(names=names)
    if task.quote_message_id and "quote" not in (features or []):
        # 旧版发送程序不会在企业微信里点「引用」：在回复开头写明引用的话发出
        task.quote_mode = "text"
        task.warning = "；".join(filter(None, (task.warning, OLD_AGENT_QUOTE)))
    elif twin:
        task.quote_mode = "text"
        task.warning = "；".join(filter(None, (task.warning, TWIN_QUOTE)))
    _sync(session, task)
    session.commit()
    return task, 0


class ReportConflict(Exception):
    pass


def report(session: Session, task_id: uuid.UUID, agent_id: str, ok: bool, error: str | None,
           warning: str | None = None, nothing_sent: bool = False, reason: str | None = None,
           quote_mode: str | None = None) -> SendTask | None:
    """发送程序回报结果。重复回报同一结果是幂等的。warning：发出去了、但有没做到的（如有人没 @ 上）。
    quote_mode：引用回复实际怎么发的（native 在企业微信里点了「引用」/ text 在开头写明引用的话）。"""
    task = session.get(SendTask, task_id, with_for_update=True)
    if task is None:
        return None
    if task.agent_id != agent_id:
        raise ReportConflict("这条任务不是由该发送程序领取的")
    if task.status == S.QUEUED:
        raise ReportConflict("任务已重新排队，不能回报")
    new_status = S.SENT if ok else S.FAILED
    # 超时被标记为「结果未知」后，迟到的真实结果仍然接受
    if task.status == S.SENDING or (task.status == S.FAILED and task.timed_out):
        if ok:
            _record_membership(session, task, agent_id, True, "sent")
        elif reason == "group_not_found":
            _record_membership(session, task, agent_id, False, "not_found")
        elif reason == "wecom_unavailable":
            # 企业微信被挡住、没反应：和在不在群里无关，这台先算不可用，等下一次心跳报好了再派给它
            _mark_unready(session, agent_id, error)
        if not ok and nothing_sent and task.status == S.SENDING:
            tried = list(task.tried_agents or [])
            if agent_id not in tried:
                tried.append(agent_id)
            task.tried_agents = tried
            result = _reroute(session, task, tried)
            if result.agent:
                old = session.get(SendAgent, agent_id)
                if old:
                    old.retry_claimed_at = task.claimed_at
                _handoff(task, f"{label(old) if old else agent_id} 没发出（{(error or reason or '发送失败')[:60]}），改由 {label(result.agent)} 发送")
                task.status, task.assigned_agent, task.claimed_at, task.error = S.QUEUED, result.agent.agent_id, None, None
                task.agent_id = None
                _sync(session, task)
                session.commit()
                return task
            if _auto_retry(session, task, agent_id, error, reason):
                session.commit()
                return task
            if result.confirm:
                error = (error or "发送失败") + f"。本组没有别的企业微信能发，可以改用「{label(result.confirm)}」重新发送"
        task.status, task.finished_at, task.timed_out = new_status, _now(), False
        task.error = None if ok else (error or "发送失败")
        if warning:
            task.warning = "；".join(dict.fromkeys(filter(None, (task.warning, warning))))
        if task.quote_message_id and quote_mode in ("native", "text") and task.quote_mode != "text":
            task.quote_mode = quote_mode
        _sync(session, task)
        if not ok and not nothing_sent:
            # 按过发送键却说没发出：存档里已经有这条（存档比回报先到）就直接算发出了
            recover_landed(session, task)
        session.commit()
    elif task.status != new_status:
        raise ReportConflict(f"任务当前状态为 {task.status.value}，不能改为 {new_status.value}")
    return task


NO_RETRY = {"ambiguous_group", "name_truncated"}  # 再试也一样的失败（同名群、群名显示不全）


def _auto_retry(session: Session, task: SendTask, agent_id: str, error: str | None, reason: str | None) -> bool:
    """确定什么都没发出（一个发送键都没按过）、同组又没有别的号能接手：隔一会儿让原来那台再试。

    最多 send_auto_retries 次，第 n 次等 n × send_auto_retry_seconds 秒。重试前（领任务时）还会到会话存档里
    看一眼群里是不是已经有这条，有就不再发。
    """
    done = task.auto_retries or 0
    if done >= settings.send_auto_retries or reason in NO_RETRY:
        return False
    agent = session.get(SendAgent, agent_id)
    if reason == "group_not_found" and (agent is None or membership(session, task.channel, task.group_id, agent) is not True):
        return False  # 这个号多半真不在群里，再试也一样
    delay = settings.send_auto_retry_seconds * (done + 1)
    expires = _aware(task.created_at) + timedelta(minutes=settings.send_queue_timeout_minutes)
    if _now() + timedelta(seconds=delay + 30) > expires:
        return False  # 等到重试就要过期了
    _handoff(task, f"{label(agent) if agent else agent_id} 没发出（{(error or reason or '发送失败')[:60]}），"
                   f"确定没发出去，{int(delay)} 秒后自动重试（第 {done + 1} 次）")
    task.auto_retries, task.retry_at = done + 1, _now() + timedelta(seconds=delay)
    task.status, task.assigned_agent, task.agent_id, task.claimed_at, task.error = S.QUEUED, agent_id, None, None, None
    _sync(session, task)
    return True


RETRY_CLOCK_SKEW = timedelta(seconds=5)  # 重试时只容许两边时钟差几秒


def _already_in_group(session: Session, task: SendTask) -> "Landed | None":
    """重试前核对同事手动发出的文字和附件。同一份存档只能抵一个附件。"""
    text = _squash(sent_text(session, task))
    if task.channel != Channel.WECOM or not text:
        return None
    from app.channels.wecom.archive import sender_kind
    since = _aware(task.created_at) - RETRY_CLOCK_SKEW
    pool = [m for m in session.scalars(select(Message).where(
        Message.channel == task.channel, Message.group_id == task.group_id,
        Message.sent_at >= since, Message.recalled_at.is_(None)).order_by(Message.sent_at))
        if m.sender_id and sender_kind(m.sender_id) == "internal"]
    msg = _pick(pool, "text", text, [], _mention_names(task))
    if msg is None:
        return None
    found = [msg]
    for aid in task.attachment_ids or []:
        att = session.get(Attachment, uuid.UUID(aid))
        # 存档里有文件就比内容。还没下载时只认完整文件名，不能随便拿一张图片算发过。
        hit = next((m for m in pool if m not in found and att and
                    m.msg_type in (MessageType.IMAGE, MessageType.FILE, MessageType.VIDEO) and
                    (m.attachment.sha256 == att.sha256 if m.attachment else
                     m.msg_type == MessageType.FILE and not att.is_image and m.content == f"[文件] {att.filename}")), None)
        if hit is None:
            return Landed(found, False)
        found.append(hit)
    return Landed(found, True)


def _mark_unready(session: Session, agent_id: str, detail: str | None) -> None:
    agent = session.get(SendAgent, agent_id)
    if agent is None:
        return
    if agent.wecom_ready or not agent.unready_since:
        agent.unready_since = _now()
    agent.wecom_ready = False
    agent.detail = (detail or "企业微信现在操作不了")[:500]
    session.flush()


_last_learning: dict[str, float] = {}


def heartbeat(session: Session, agent_id: str, wecom_ready: bool, detail: str | None, version: str | None) -> None:
    agent = session.get(SendAgent, agent_id) or SendAgent(agent_id=agent_id)
    if not agent.created_at:
        agent.created_at = _now()
    if wecom_ready:
        agent.unready_since = None
    elif not agent.unready_since or agent.wecom_ready:
        agent.unready_since = _now()
    agent.last_seen, agent.wecom_ready, agent.detail, agent.version = _now(), wecom_ready, detail, version
    session.add(agent)
    session.flush()
    now = time.monotonic()
    if now - _last_learning.get(agent_id, float("-inf")) >= 300:
        learn_accounts(session)
        _last_learning[agent_id] = now
    session.commit()


# ---------- 失败或取消后的处理（按任务） ----------


def confirmed_parts(task: SendTask) -> int:
    """钉钉、飞书按顺序发。钉钉末尾的任务号还没查到结果，不能当作已发出。"""
    if task.channel not in (Channel.DINGTALK, Channel.FEISHU):
        return 0
    return len(task.external_ids or []) - int(bool(dingtalk_pending_id(task)))


def resend_task(session: Session, task: SendTask, operator: str | None, staff: Staff | None = None,
                agent_id: str | None = None) -> SendTask:
    if task.status not in (S.FAILED, S.CANCELLED):
        raise ReportConflict("只有发送失败或已取消的可以重新发送")
    if task.replaced_by is not None:
        raise ReportConflict("已经重新发送过了")
    if recover_landed(session, task):
        raise AlreadyLanded("会话存档里看到这条已经发到群里了，已改成「已发出」，不用再发")
    sug = session.get(Suggestion, task.suggestion_id) if task.suggestion_id else None
    sent = confirmed_parts(task)
    skip_files = max(0, sent - int(bool(task.content.strip())))
    files = [uuid.UUID(a) for a in (task.attachment_ids or [])[skip_files:]]
    quote = session.get(Message, task.quote_message_id) if not sent and task.quote_message_id else None
    new = enqueue(session, task.channel, task.group_id, "" if sent else task.content, files, operator, sug,
                  None if sent else task.mentions, staff=staff, agent_id=agent_id, quote=quote)
    # 两次点击可能读到了同一份失败记录，只有一个新任务能接替它。
    replaced = session.execute(update(SendTask).where(
        SendTask.id == task.id, SendTask.status.in_(NEEDS_ACTION), SendTask.replaced_by.is_(None)
    ).values(replaced_by=new.id)).rowcount
    if not replaced:
        session.rollback()
        raise ReportConflict("这条发送任务已经处理过了")
    return new


def cancel_task(session: Session, task: SendTask) -> None:
    if task.status != S.QUEUED:
        raise ReportConflict("只能取消还在排队的发送（已经在发送中的无法撤回）")
    claimed = session.execute(
        update(SendTask).where(SendTask.id == task.id, SendTask.status == S.QUEUED)
        .values(status=S.CANCELLED, finished_at=_now())
    ).rowcount
    if not claimed:
        session.rollback()
        raise ReportConflict("发送程序刚刚开始发送，无法取消")
    session.refresh(task)
    _sync(session, task)


def dismiss_task(session: Session, task: SendTask) -> None:
    """发送失败或取消后，技术支持已自己在企业微信里发出（或不再需要发）。"""
    if task.status not in (S.FAILED, S.CANCELLED):
        raise ReportConflict("只有发送失败或已取消的可以标记为已手动处理")
    sent_by_hand = task.status == S.FAILED  # 失败后点「已另外发出」：同事手动发了；取消后点「不发了」：没发
    task.status = S.MANUAL
    _sync(session, task)
    if task.suggestion_id:
        sug = session.get(Suggestion, task.suggestion_id)
        sug.delivery = "manual"
        if sent_by_hand and sug.status in REPLIED and latest_task(session, sug.id).id == task.id:
            _reflow_on_commit(session, sug.id)


# ---------- 按建议（取该建议最近一次任务） ----------


def _latest_or_conflict(session: Session, sug: Suggestion) -> SendTask:
    task = latest_task(session, sug.id)
    if task is None:
        raise ReportConflict("这条回复没有自动发送过")
    return task


def resend(session: Session, sug: Suggestion, operator: str | None, staff: Staff | None = None,
           agent_id: str | None = None) -> SendTask:
    return resend_task(session, _latest_or_conflict(session, sug), operator, staff, agent_id)


def cancel(session: Session, sug: Suggestion) -> None:
    cancel_task(session, _latest_or_conflict(session, sug))


def mark_manual(session: Session, sug: Suggestion) -> None:
    dismiss_task(session, _latest_or_conflict(session, sug))


# ---------- 撤回已发出的消息 ----------
#
# 由发出它的那台发送程序操作企业微信客户端：打开群、找到这几条、右键「撤回」。只有那个号能撤回自己发的消息。
# 时限：发送电脑上的企业微信第一次撤回时提示「你可以撤回24小时内发送的消息（旧版本不支持此功能）」，
# 客户群里也一样（2026-11-30 测试1群实测）。超时后菜单里就没有「撤回」，发送程序会如实报回来。

RECALL_WINDOW = timedelta(hours=24)
RECALL_MARGIN = timedelta(seconds=30)  # 发送程序打开群、找到消息要十几秒，留点余量
RECALL_CLAIM_TIMEOUT = timedelta(seconds=60)  # 这么久没被领走：发送程序大概离线了
RECALL_RESULT_TIMEOUT = timedelta(seconds=120)  # 领走后这么久没回报：结果未知
RECALL_ARCHIVE_WAIT = timedelta(seconds=5)  # 引用回复刚发出就撤回：最多等存档这么久（12-23：24 次里约 10 次还没到，晚 0~3.5 秒）
RECALL_ACTIVE = ("queued", "recalling")
RECALL_FEATURE = "recall"


def recall_deadline(session: Session, task: SendTask) -> datetime | None:
    """企业微信最晚能撤回到什么时候。从发送程序开始发的那一刻算（比真正发出早一点，宁可早不可晚）。"""
    if task.status != S.SENT or task.channel not in SUPPORTED_CHANNELS:
        return None
    if task.channel in (Channel.FEISHU, Channel.DINGTALK, Channel.POPO):
        return _aware(task.finished_at) + RECALL_WINDOW if task.finished_at else None
    return _aware(task.claimed_at or task.finished_at or task.created_at) + RECALL_WINDOW


def recall_until(session: Session, task: SendTask) -> datetime | None:
    """工作台上「撤回」按钮能点到什么时候（比企业微信的时限早几秒）。"""
    deadline = _aware(task.recall_deadline) if task.recall_deadline else recall_deadline(session, task)
    return deadline - RECALL_MARGIN if deadline else None


def can_recall(staff: Staff, task: SendTask) -> bool:
    """发这条的人和管理员能撤回。"""
    return staff.role == Role.ADMIN or (task.created_by is not None and task.created_by == staff.name)


def request_recall(session: Session, task: SendTask, staff: Staff) -> None:
    """同事在工作台点了撤回（已确认）：排进发出它的那台发送程序的撤回任务里。调用方负责 commit。"""
    if task.status in (S.QUEUED,):
        raise ReportConflict("这条还在排队，没有发出，点「取消发送」就行")
    if task.status == S.SENDING:
        raise ReportConflict("这条正在发送，发完才能撤回")
    if task.status != S.SENT:
        raise ReportConflict("这条没有自动发出，不用撤回")
    if not can_recall(staff, task):
        raise SendRejected(f"只有发这条的人（{task.created_by or '未知'}）或管理员能撤回")
    if task.recall_status in RECALL_ACTIVE:
        raise ReportConflict("正在撤回，请稍等")
    if task.recall_status == "recalled":
        raise ReportConflict("已经撤回了")
    deadline = recall_deadline(session, task)
    if deadline is None or _now() > deadline - RECALL_MARGIN:
        app = "泡泡" if task.channel == Channel.POPO else "飞书" if task.channel == Channel.FEISHU else "钉钉" if task.channel == Channel.DINGTALK else "企业微信"
        raise ReportConflict(f"已超过{app}的撤回时间（只能撤回 24 小时内发出的消息），撤不回了")
    if task.channel in (Channel.FEISHU, Channel.DINGTALK, Channel.POPO):
        task.recall_status, task.recall_by, task.recall_error = "recalling", staff.name, None
        task.recall_deadline, task.recall_requested_at = deadline, _now()
        task.recall_claimed_at, task.recall_finished_at = _now(), None
        return
    agent = session.get(SendAgent, task.agent_id) if task.agent_id else None
    if agent is None or not is_online(agent):
        raise ReportConflict(f"发这条的企业微信「{label(agent) if agent else task.agent_id or '未知'}」现在没连上，"
                             f"没法自动撤回。{SEND_HELP}")
    if RECALL_FEATURE not in (agent.features or []):
        raise ReportConflict(f"企业微信「{label(agent)}」那台电脑上的发送程序是旧版本，还不会撤回。{SEND_HELP}")
    if not is_ready(agent):
        raise ReportConflict(f"企业微信「{label(agent)}」现在用不了（{agent.detail or '未就绪'}），没法自动撤回。{SEND_HELP}")
    task.recall_status, task.recall_by, task.recall_error = "queued", staff.name, None
    task.recall_deadline, task.recall_requested_at = deadline, _now()
    task.recall_claimed_at = task.recall_finished_at = None


def note_features(session: Session, agent_id: str, features: list[str] | None) -> None:
    """记下发送程序会做的事（领任务时报上来的），工作台据此判断它会不会撤回。"""
    agent = session.get(SendAgent, agent_id)
    if agent is not None and (agent.features or []) != list(features or []):
        agent.features = list(features or [])
        session.commit()


def has_recall(session: Session, agent_id: str) -> bool:
    return session.scalar(select(SendTask.id).where(SendTask.recall_status == "queued", SendTask.agent_id == agent_id)
                          .limit(1)) is not None


def claim_recall(session: Session, agent_id: str, features: list[str] | None) -> SendTask | None:
    """发送程序领撤回任务（比发送任务优先，也不受两次发送的间隔限制：撤回有时限，而且不是在群里发消息）。"""
    if RECALL_FEATURE not in (features or []):
        return None
    expire_recalls(session)  # 过了企业微信时限还没领走的，不再交出去
    session.commit()
    from app.channels.wecom import single
    allowed = True if 'single_chat' in (features or []) else or_(SendTask.channel != Channel.WECOM, ~SendTask.group_id.startswith(single.PREFIX))
    task = session.scalar(
        select(SendTask).where(SendTask.recall_status == "queued", SendTask.agent_id == agent_id, allowed)
        .order_by(SendTask.recall_requested_at).limit(1).with_for_update(skip_locked=True))
    if task is None:
        return None
    if (_archived_text(session, task) is None and _guess_auto_at(session, task)
            and _now() - _aware(task.recall_requested_at) < RECALL_ARCHIVE_WAIT):
        # 群昵称和发送人名字不一样的，照存档才知道自动加的「@名字」是什么，名字不对就找不到要撤的那条
        session.rollback()
        return None
    claimed = session.execute(
        update(SendTask).where(SendTask.id == task.id, SendTask.recall_status == "queued")
        .values(recall_status="recalling", recall_claimed_at=_now())
    ).rowcount
    if not claimed:
        session.rollback()
        return None
    session.commit()
    session.refresh(task)
    return task


def expire_recalls(session: Session) -> None:
    """一直没被领走、或领走后一直没回报的撤回任务，标记为没撤回（不提交）。"""
    now = _now()
    for task in session.scalars(select(SendTask).where(SendTask.recall_status.in_(RECALL_ACTIVE))
                                .with_for_update(skip_locked=True)).all():
        if task.recall_status == "queued":
            deadline = _aware(task.recall_deadline) if task.recall_deadline else None
            if deadline is not None and now > deadline:
                error = "发送电脑没来得及撤回，已超过企业微信的撤回时间，没有撤回"
            elif now - _aware(task.recall_requested_at) > RECALL_CLAIM_TIMEOUT:
                error = f"发送电脑一直没来领撤回任务（可能没连上），没有撤回。要撤回的话，{SEND_HELP}"
            else:
                continue
        elif now - _aware(task.recall_claimed_at) > RECALL_RESULT_TIMEOUT:
            error = ("泡泡撤回一直没有结果，请到泡泡会话里看一下" if task.channel == Channel.POPO else
                     "钉钉撤回一直没有结果，可能撤回了也可能没有，请到钉钉群里看一下"
                     if task.channel == Channel.DINGTALK else
                     "飞书撤回一直没有结果（可能工作台重启了），可能撤回了也可能没有，请到飞书群里看一下"
                     if task.channel == Channel.FEISHU else
                     "发送程序一直没有回报撤回结果，可能撤回了也可能没有，请到企业微信群里看一下")
        else:
            continue
        task.recall_status, task.recall_error, task.recall_finished_at = "failed", error, now


def report_recall(session: Session, task_id: uuid.UUID, agent_id: str, ok: bool, error: str | None,
                  recalled: list[str] | None = None) -> SendTask | None:
    """发送程序回报撤回结果。重复回报是幂等的；超时被标成没撤回后，迟到的真实结果仍然接受。"""
    task = session.get(SendTask, task_id, with_for_update=True)
    if task is None:
        return None
    if task.agent_id != agent_id:
        raise ReportConflict("这条不是由该发送程序发出的")
    recalled = list(recalled or [])
    status = "recalled" if ok else ("partial" if recalled else "failed")
    if task.recall_status == "recalled":
        return task  # 会话存档里已经看到撤回了（发送程序没认出来时也以它为准），迟到的回报不再改
    if task.recall_status == "recalling" or (task.recall_status == "failed" and status != "failed"):
        task.recall_status, task.recall_finished_at = status, _now()
        task.recall_error = None if ok else (error or "没有撤回")
        if ok or "文字" in recalled or (not task.content.strip() and recalled):
            _after_recall(session, task)
        session.commit()
    elif task.recall_status != status:
        raise ReportConflict(f"撤回任务当前状态为 {task.recall_status}，不能改为 {status}")
    return task


REPLIED = {SuggestionStatus.ADOPTED, SuggestionStatus.EDITED}
UNREVIEWED = {CandidateStatus.PROPOSED, CandidateStatus.PENDING, CandidateStatus.NOT_GENERAL, CandidateStatus.DECLINED}


def _after_recall(session: Session, task: SendTask) -> None:
    """回复撤回了：这条客户消息回到待回复，不再算采纳；由它整理的相似问答、还没收录的候选知识都去掉。"""
    if task.suggestion_id is None:
        return
    latest = latest_task(session, task.suggestion_id)
    sug = session.get(Suggestion, task.suggestion_id, with_for_update=True)
    if sug is None or (latest is not None and latest.id != task.id) or sug.status not in REPLIED or _before_answer(sug, task):
        return
    sug.status = SuggestionStatus.READY if sug.content else SuggestionStatus.FAILED
    if not sug.content:
        sug.error = sug.error or "AI 没有写回复，可以重新生成"
    sug.handled_by = sug.handled_at = None
    sug.adoption = sug.adoption_score = None
    sug.reply_kind = sug.ai_ready = sug.same_meaning = None
    sug.ack_content = sug.acked_at = sug.acked_by = None
    sug.unused_reason = sug.unused_reason_by = None
    if sug.missed in ("own", "rewritten"):
        sug.missed = sug.missed_by = sug.missed_at = None
    sug.via_chat = False
    sug.send_status = sug.send_error = sug.sent_at = sug.delivery = None
    session.execute(delete(QaEntry).where(QaEntry.suggestion_id == sug.id, QaEntry.source == "reply"))
    session.execute(delete(KnowledgeCandidate).where(KnowledgeCandidate.suggestion_id == sug.id,
                                                     KnowledgeCandidate.status.in_(UNREVIEWED)))



# ---------- 发出的消息在聊天记录（会话存档）里是哪几条 ----------
#
# 工作台发出的消息过几秒会从会话存档回来一份，说话人是发送电脑登录的号。认出来以后：
# - 会话页不再把「刚发出」的那条和存档回来的那条各显示一次；
# - 存档里有这几条的撤回记录时，以它为准标成已撤回（发送程序没认出撤回成功、或有人直接在企业微信里撤回的）。

LAND_BEFORE = timedelta(seconds=30)  # 两边时钟可能差一点
LAND_AFTER = timedelta(minutes=10)


# 空白，和看不见的字符（表情后面的变体选择符、零宽字符、控制字符）：企业微信的输入框会丢掉其中一些，
# 存档回来的就和发出去的差几个字符（12-23：带 U+FE0F 的回复）
_UNSEEN = re.compile(r"[\s\x00-\x1f\x7f-\x9f\xad\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufe00-\ufe0f\ufeff]+")


def _squash(text: str | None) -> str:
    """比较内容时去掉所有空白（@ 人后面企业微信会加特殊空格）和看不见的字符。"""
    return _UNSEEN.sub("", text or "")


def _mention_names(task: SendTask) -> list[str]:
    return [m.get("name") for m in task.mentions or [] if isinstance(m, dict) and m.get("name")]


def _drop_alias_notes(text: str | None, names: list[str]) -> str:
    """群里那条里的「@名字(别名)」当成「@名字」：设了别名的同事，企业微信真 @ 上以后消息里就是这样（12-07 真机）。"""
    text = text or ""
    for name in sorted(set(names), key=len, reverse=True):
        text = re.sub(re.escape("@" + name) + r"[(（][^()（）\n]*[)）]", lambda _m, n=name: "@" + n, text)
    return text


@dataclass
class Landed:
    messages: list[Message]
    complete: bool  # 文字、每张图、每个文件都找到了
    file_indexes: tuple[int, ...] = ()  # 原附件下标，同名文件也分开核对


def _land_window(task: SendTask) -> tuple[datetime, datetime]:
    start = _aware(task.claimed_at or task.created_at)
    return start - LAND_BEFORE, _aware(task.finished_at or task.claimed_at or task.created_at) + LAND_AFTER


def landed(session: Session, tasks: list[SendTask], *, include_pending_files: bool = False,
           for_resend_guard: bool = False) -> dict[uuid.UUID, Landed]:
    """这些已发出的任务在会话存档里各对应哪几条消息。同一条消息只认给一个任务（按发出先后）。"""
    from app.channels.wecom.archive import sender_kind

    sent = sorted((t for t in tasks if t.status == S.SENT and t.channel == Channel.WECOM),
                  key=lambda t: _aware(t.claimed_at or t.created_at))
    out: dict[uuid.UUID, Landed] = {}
    # 飞书、钉钉、泡泡发出后记着消息编号：每个渠道一次查齐，不逐条任务查（12-18 打开一个钉钉群这里查了 38 次）
    by_ext: dict[tuple[Channel, str], Message] = {}
    wanted: dict[Channel, set[str]] = {}
    for task in tasks:
        if task.channel in (Channel.FEISHU, Channel.DINGTALK, Channel.POPO) and task.status == S.SENT:
            wanted.setdefault(task.channel, set()).update(task.external_ids or [])
    for channel, ext_ids in wanted.items():
        pending = sorted(ext_ids)
        for offset in range(0, len(pending), 500):
            for m in session.scalars(select(Message).where(Message.channel == channel,
                                                           Message.external_id.in_(pending[offset:offset + 500]))):
                by_ext[(channel, m.external_id)] = m
    for task in tasks:
        if task.channel in (Channel.FEISHU, Channel.DINGTALK, Channel.POPO) and task.status == S.SENT:
            ids = task.external_ids or []
            ordered = [by_ext[(task.channel, i)] for i in ids if (task.channel, i) in by_ext]
            expected = len(_popo_text_parts(task.content)) if task.channel == Channel.POPO else int(bool(task.content.strip()))
            out[task.id] = Landed(ordered, len(ordered) == expected + len(task.attachment_ids or []))
    if not sent:
        return out
    groups: dict[tuple[Channel, str], list[SendTask]] = {}
    for t in sent:
        groups.setdefault((t.channel, t.group_id), []).append(t)
    agents = {a.agent_id: a for a in session.scalars(
        select(SendAgent).where(SendAgent.agent_id.in_({t.agent_id for t in sent if t.agent_id})))}
    taken = set(session.scalars(select(SendAgent.account_id).where(SendAgent.account_id.is_not(None)))) \
        if any(a.former_accounts for a in agents.values()) else set()
    att_ids = {uuid.UUID(a) for t in sent for a in t.attachment_ids or []}
    atts = {a.id: a for a in session.scalars(select(Attachment).where(Attachment.id.in_(att_ids)))} if att_ids else {}
    for (channel, group_id), group_tasks in groups.items():
        lo = min(_land_window(t)[0] for t in group_tasks)
        hi = max(_land_window(t)[1] for t in group_tasks)
        msgs = list(session.scalars(
            select(Message).where(Message.channel == channel, Message.group_id == group_id,
                                  Message.sent_at >= lo, Message.sent_at <= hi)
            .order_by(Message.sent_at, Message.received_at)))
        used: set[uuid.UUID] = set()
        for t in group_tasks:
            start, end = _land_window(t)
            # 换过号的发送电脑：换号前发的仍是旧号说的
            accounts = accounts_of(agents.get(t.agent_id), taken)
            pool = [m for m in msgs if start <= _aware(m.sent_at) <= end and m.id not in used
                    and (m.sender_id in accounts if accounts else sender_kind(m.sender_id) == "internal")]
            found: list[Message] = []
            complete = True
            parts: list[tuple[str, object]] = [("att", atts.get(uuid.UUID(a))) for a in t.attachment_ids or []]
            if t.content.strip():
                parts.append(("quote" if t.quote_message_id else "text", _squash(sent_text(session, t))))
            names = _mention_names(t)
            # 企业微信清空输入框时文件可能还在上传。文件须来自已识别的发送账号，
            # 不能把领任务前的旧文件或其他同事手动补发的消息算进来。
            has_files = not for_resend_guard and any(isinstance(v, Attachment) and not v.is_image for _, v in parts)
            if has_files:
                pool = [m for m in pool if m.sender_id in accounts and
                        _aware(m.sent_at) >= _aware(t.claimed_at or t.created_at)]
            file_indexes = []
            for index, (kind, value) in enumerate(parts):
                if has_files and isinstance(value, Attachment) and not value.is_image:
                    # 展示已核实需要内容证据；失败任务的重发保护仍沿用较宽的原判断。
                    hit = next((m for m in pool if m not in found and m.msg_type in (MessageType.FILE, MessageType.VIDEO)
                                and m.attachment and value.sha256 and m.attachment.sha256 == value.sha256
                                and m.attachment.size == value.size and m.attachment.filename == value.filename), None)
                else:
                    hit = _pick(pool, kind, value, found, names)
                if hit is None and kind == "quote" and (old := _old_sent_text(session, t)):
                    hit = _pick(pool, kind, _squash(old), found, names)
                if hit is None:
                    complete = False
                else:
                    found.append(hit)
                    if has_files and len(found) == 1:
                        pool = [m for m in pool if m.sender_id == hit.sender_id]
                    if isinstance(value, Attachment) and not value.is_image:
                        file_indexes.append(index)
            used.update(m.id for m in found)
            if found or (include_pending_files and has_files):
                found.sort(key=lambda m: (_aware(m.sent_at), m.received_at))
                out[t.id] = Landed(found, complete, tuple(file_indexes))
    return out


def sent_text(session: Session, task: SendTask) -> str:
    """实际发到群里的文字：引用做不到、在开头写明引用的话时带上那几行。"""
    if task.quote_mode == "text" and task.quote_message_id:
        from app import quotes
        return quotes.with_prefix(session.get(Message, task.quote_message_id), task.content)
    return task.content


def _old_sent_text(session: Session, task: SendTask) -> str | None:
    """在开头写明引用、以前写法和现在不一样的那种（见 quotes.old_prefix）：以前实际发出去的文字。"""
    from app import quotes

    quoted = session.get(Message, task.quote_message_id) if task.quote_mode == "text" else None
    head = quotes.old_prefix(quoted) if quoted is not None else None
    return head + task.content if head else None


def auto_at(session: Session, task: SendTask) -> list[str]:
    """这条引用回复发出去后，企业微信自动加在最前面的「@名字」是什么名字（不带 @，没加就是空的）。

    聊天里显示成「@名字 回复」，撤回时要知道前面多了什么才找得到那条（12-23：30 天里 24 条真引用的撤回
    有 13 条「聊天里没找到」）。存档里有这条就照存档；还没到存档时用被引用那条的发送人名字。
    """
    text = _archived_text(session, task)
    if text is None:
        return _guess_auto_at(session, task)
    # 存档里是「引用的话 ------ @名字 回复」：从后往前数掉回复那么多字，剩下的最后一行就是 @
    left, cut = len(_squash(task.content)), len(text)
    while cut and left > 0:
        cut -= 1
        left -= len(_squash(text[cut]))
    head = text[:cut].rsplit("\n", 1)[-1].strip()
    return [head[1:].strip()] if head[:1] == "@" and head[1:].strip() else []


def _archived_text(session: Session, task: SendTask) -> str | None:
    """会话存档里这条真引用回复的文字；还没到存档、不是真引用的返回 None。"""
    if task.channel != Channel.WECOM or task.quote_mode != "native" or not task.content.strip():
        return None
    match = landed(session, [task]).get(task.id)
    return next((m.content for m in match.messages if m.msg_type == MessageType.TEXT), None) if match else None


def _guess_auto_at(session: Session, task: SendTask) -> list[str]:
    """没有存档可看时，自动加的「@名字」按被引用那条的发送人算；不会加 @ 的返回空的。"""
    if task.channel != Channel.WECOM or task.quote_mode != "native" or not task.content.strip():
        return []
    from app.channels.wecom import single

    quoted = session.get(Message, task.quote_message_id) if task.quote_message_id else None
    agent = session.get(SendAgent, task.agent_id) if task.agent_id else None
    if quoted is None or not quoted.sender_name or single.is_single(task.group_id) \
            or agent is not None and agent.account_id == quoted.sender_id \
            or task.content.lstrip().startswith("@"):  # 单聊、引用自己发的不加；回复自己以 @ 开头的不会再加一个
        return []
    return [quoted.sender_name]


def _pick(pool: list[Message], kind: str, value, taken: list[Message], names: list[str] | None = None) -> Message | None:
    free = [m for m in pool if m not in taken]

    def said(m: Message) -> set[str]:
        # 原话，和把「@名字(别名)」当成「@名字」的读法：回复里自己写着括号时原话就对得上
        return {_squash(m.content), _squash(_drop_alias_notes(m.content, names or []))}

    if kind == "text":
        return next((m for m in free if m.msg_type == MessageType.TEXT and value in said(m)), None)
    if kind == "quote":
        # 引用回复在会话存档里可能把被引用的话也带在文字里：文字一样，或以回复结尾都算
        return (next((m for m in free if m.msg_type == MessageType.TEXT and value in said(m)), None)
                or next((m for m in free if m.msg_type == MessageType.TEXT and value
                         and any(s.endswith(value) for s in said(m))), None))
    att: Attachment | None = value  # type: ignore[assignment]
    if att is None:
        return None
    is_image = att.mime.startswith("image/")
    types = (MessageType.IMAGE,) if is_image else (MessageType.FILE, MessageType.VIDEO)
    same = [m for m in free if m.msg_type in types]
    exact = next((m for m in same if m.attachment is not None and (
        m.attachment.sha256 == att.sha256 or (not is_image and m.attachment.filename == att.filename))), None)
    if exact is not None or not is_image:
        return exact or next((m for m in same if not is_image and att.filename and att.filename in (m.content or "")), None)
    # 图片在企业微信里可能被重新压缩、存档回来的图片也要过一会儿才下载完：按先后认还没下载或对不上的那张
    return next((m for m in same if m.attachment is None or m.attachment.sha256 != att.sha256), None)


def note_archive_recall(session: Session, msg: Message) -> SendTask | None:
    """会话存档里看到我们发的某条被撤回了：对应的发送任务以此为准（不提交）。

    发送程序点了撤回但没认出成功、或同事直接在企业微信里撤回的，工作台都能显示成已撤回，
    这条回复的客户消息也回到待回复。
    """
    if msg.channel != Channel.WECOM:
        return None
    at = _aware(msg.sent_at)
    tasks = list(session.scalars(
        select(SendTask).where(SendTask.channel == msg.channel, SendTask.group_id == msg.group_id,
                               SendTask.status == S.SENT,
                               SendTask.created_at >= at - LAND_AFTER - timedelta(minutes=10),
                               SendTask.created_at <= at + LAND_BEFORE)))
    match = landed(session, tasks)
    task = next((t for t in tasks if t.id in match and msg in match[t.id].messages), None)
    if task is None or task.recall_status == "recalled":
        return task
    parts = match[task.id]
    gone = [m for m in parts.messages if m.recalled_at is not None]
    text_gone = any(m.msg_type == MessageType.TEXT for m in gone)
    status = "recalled" if parts.complete and len(gone) == len(parts.messages) else "partial"
    if task.recall_status in RECALL_ACTIVE and status == "partial":
        return task  # 发送程序还在一条条撤，等它回报
    if task.recall_status == "partial" and status == "partial":
        return task
    task.recall_status, task.recall_finished_at = status, _now()
    task.recall_error = None if status == "recalled" else "只撤回了一部分，请到群里看一下"
    if text_gone or (not task.content.strip() and gone):
        _after_recall(session, task)
    return task


# ---------- 判成失败、其实已经发到群里的（12-16 东呈、中粮） ----------
#
# 发送程序按了发送键后要等输入框清空才算发出，没等到就报失败。真机 12-16 两条引用回复其实已经到了群里，
# 工作台却显示失败，同事点「重新发送」，群里出现两条一样的。会话存档里看得到发送号在领走任务到报失败之间
# 发出了这一条（文字、每张图、每个文件都对上）的，就改成已发出。重新发送的那条一定在报失败之后才发出，
# 不会被认成原来那条。

RECOVER_SKEW = timedelta(seconds=10)  # 存档里那条最多比报失败晚这么多（两边时钟差；按发送键到报失败之间还等了约 3 秒）


class AlreadyLanded(ReportConflict):
    """要重新发送的那条其实已经发到群里了（已改成已发出，调用方要提交）。"""


def _recover_match(session: Session, task: SendTask) -> Landed | None:
    """判成失败的企业微信任务：会话存档里有没有发送号在领走它到报失败之间发出的这一条（完整对上才算）。"""
    if task.channel != Channel.WECOM or task.status != S.FAILED or not task.agent_id or not task.claimed_at:
        return None
    agent = session.get(SendAgent, task.agent_id)
    if agent is None or not agent.account_id:
        return None
    start = _aware(task.claimed_at) - LAND_BEFORE
    end = _aware(task.finished_at or task.claimed_at) + RECOVER_SKEW
    msgs = list(session.scalars(select(Message).where(
        Message.channel == task.channel, Message.group_id == task.group_id, Message.sender_id == agent.account_id,
        Message.sent_at >= start, Message.sent_at <= end, Message.recalled_at.is_(None))
        .order_by(Message.sent_at, Message.received_at)))
    if not msgs:
        return None
    # 同一段时间里发出的别的任务已经认走的那几条不算
    others = list(session.scalars(select(SendTask).where(
        SendTask.channel == task.channel, SendTask.group_id == task.group_id, SendTask.status == S.SENT,
        SendTask.id != task.id, SendTask.claimed_at >= start - LAND_AFTER, SendTask.claimed_at <= end)))
    used = {m.id for match in landed(session, others, for_resend_guard=True).values() for m in match.messages}
    pool = [m for m in msgs if m.id not in used]
    parts: list[tuple[str, object]] = [("att", session.get(Attachment, uuid.UUID(a))) for a in task.attachment_ids or []]
    if task.content.strip():
        # 引用回复：存档里那条可能在开头带着被引用的话（引用不上时写明引用的话也是加在开头），以回复结尾就算
        parts.append(("quote", _squash(task.content)) if task.quote_message_id
                     else ("text", _squash(sent_text(session, task))))
    found: list[Message] = []
    names = _mention_names(task)
    for kind, value in parts:
        hit = _pick(pool, kind, value, found, names)
        if hit is None:
            return None
        found.append(hit)
    return Landed(found, True) if found else None


def recover_landed(session: Session, task: SendTask) -> bool:
    """判成失败、其实已经发到群里的任务改成已发出（不提交）。改了返回 True。"""
    match = _recover_match(session, task)
    if match is None:
        return False
    was = (task.error or "发送失败")[:60]
    task.status, task.error, task.timed_out = S.SENT, None, False
    task.finished_at = task.finished_at or _now()
    agent = session.get(SendAgent, task.agent_id)
    _handoff(task, f"{label(agent) if agent else task.agent_id} 当时报了「{was}」，"
                   "会话存档里看到这条已经发到群里了，改成已发出")
    _record_membership(session, task, task.agent_id, True, "sent")
    _sync(session, task)
    log.warning("发送任务 %s 判成失败、其实已经发出（存档里对上 %d 条），改成已发出", task.id, len(match.messages))
    return True


def note_archive_landed(session: Session, msg: Message) -> SendTask | None:
    """会话存档里来了发送号发的一条：它要是某条判成失败的任务发出的，把那条改成已发出（不提交）。"""
    if msg.channel != Channel.WECOM or not msg.sender_id or msg.sent_at is None:
        return None
    at = _aware(msg.sent_at)
    accounts = select(SendAgent.agent_id).where(SendAgent.account_id == msg.sender_id)
    tasks = list(session.scalars(select(SendTask).where(
        SendTask.channel == msg.channel, SendTask.group_id == msg.group_id, SendTask.status == S.FAILED,
        SendTask.agent_id.in_(accounts),
        SendTask.claimed_at >= at - LAND_AFTER, SendTask.claimed_at <= at + LAND_BEFORE)
        .order_by(SendTask.claimed_at)))
    for task in tasks:
        if recover_landed(session, task):
            return task
    return None


# 飞书直接由后端发送，只有事务提交后由 API 调用 kick_feishu。
def _enqueue_feishu(session, group_id, content, attachment_ids, operator, sug, mentions):
    from app.channels.feishu.client import get_client
    from app.channels.feishu import listener
    from app.models import FeishuChat
    chat = session.get(FeishuChat, group_id)
    client = get_client(chat.app_id if chat else None)
    if not client:
        raise SendRejected(not_sent('飞书机器人没连上'))
    if not listener.bot(chat.app_id if chat else None).get('open_id'):
        try:
            client.token()
        except Exception as exc:
            raise SendRejected(not_sent('飞书机器人没连上')) from exc
    allowed = {x.strip() for x in settings.feishu_send_allow_chats.split(',') if x.strip()}
    if allowed and group_id not in allowed:
        raise SendRejected(not_sent('飞书发送目前只开放测试群'))
    if not chat or not chat.bot_in:
        raise SendRejected(not_sent('飞书机器人不在这个群里（要先把机器人拉进群）'))
    if not content.strip() and not attachment_ids:
        raise SendRejected('没有要发送的内容')
    _check_group_rate(session, group_id)
    task = SendTask(suggestion_id=sug.id if sug else None, channel=Channel.FEISHU, group_id=group_id,
                    group_name=chat.name or group_id, content=content, attachment_ids=[str(a) for a in attachment_ids] or None,
                    mentions=mentions or None, created_by=operator, created_at=_now(),
                    assigned_agent='feishu-bot', agent_id='feishu-bot')
    session.add(task)
    session.flush()
    _sync(session, task)
    if sug:
        sug.delivery = 'agent'
    return task


_feishu_executor = None


def _submit_feishu(fn, task_id):
    global _feishu_executor
    if _feishu_executor is None:
        from concurrent.futures import ThreadPoolExecutor
        _feishu_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix='feishu-send')
    _feishu_executor.submit(fn, task_id)


def resume_feishu():
    """工作台重启前排上队、还没来得及发的飞书消息，启动后接着发（_send_feishu 只领排队中的，不会重复发）。"""
    from app import db
    with db.SessionLocal() as session:
        ids = list(session.scalars(select(SendTask.id).where(SendTask.channel == Channel.FEISHU, SendTask.status == S.QUEUED)))
    for task_id in ids:
        kick_feishu(task_id)


def kick_feishu(task_id):
    _submit_feishu(_send_feishu, task_id)


def kick_feishu_recall(task_id):
    _submit_feishu(_recall_feishu, task_id)


def _send_feishu(task_id):
    from app import attachments, db
    from app.channels.feishu import listener
    from app.channels.feishu.client import get_client
    from app.models import FeishuChat
    with db.SessionLocal() as session:
        task = session.get(SendTask, task_id)
        if not task or task.channel != Channel.FEISHU:
            return
        claimed = session.execute(update(SendTask).where(SendTask.id == task_id, SendTask.status == S.QUEUED)
                                  .values(status=S.SENDING, claimed_at=_now())).rowcount
        if not claimed:
            session.rollback()
            return
        session.refresh(task)
        _sync(session, task)
        session.commit()
        chat = session.get(FeishuChat, task.group_id)
        client = get_client(chat.app_id) if chat else None
        try:
            if not client or not chat or not chat.bot_in:
                raise ValueError('飞书未配置或机器人不在群里')
            me = listener.bot(chat.app_id)
            if not me.get('open_id'):
                raise ValueError(f"无法获取机器人身份：{me.get('error') or '未知原因'}")
            state = {'bot_open_id': me['open_id'], 'bot_name': me.get('name')}
            parts = []
            if task.content.strip():
                text, warnings = _feishu_mentions(task.group_id, task.content, task.mentions)
                task.warning = '；'.join(warnings) or None
                parts.append(('text', {'text': text}, MessageType.TEXT, task.content, None, '文字'))
            quoted = session.get(Message, task.quote_message_id) if task.quote_message_id else None
            for i, aid in enumerate(task.attachment_ids or [], 1):
                att = session.get(Attachment, uuid.UUID(aid))
                parts.append(('attachment', None, None, None, att, f'第 {i} 个附件'))
            for index, (kind, body, typ, content, att, label) in enumerate(parts, 1):
                try:
                    if kind == 'attachment':
                        if not att:
                            raise ValueError('附件不存在')
                        data = attachments.path_of(att.id).read_bytes()
                        if att.is_image:
                            kind, body, typ, content, label = 'image', {'image_key': client.upload_image(data, att.filename)}, MessageType.IMAGE, '[图片]', f'第 {index} 段图片'
                        else:
                            kind, body, typ, content, label = 'file', {'file_key': client.upload_file(data, att.filename)}, MessageType.FILE, '[文件] ' + att.filename, f'第 {index} 段文件'
                    if kind == 'text' and quoted is not None:
                        external_id, body, content = _reply_feishu(client, task, quoted, body, f'{task.id}-{index}')
                    else:
                        external_id = client.send(task.group_id, kind, body, f'{task.id}-{index}')
                    task.external_ids = (task.external_ids or []) + [external_id]
                    existing = session.scalar(select(Message).where(Message.channel == Channel.FEISHU,
                                                                      Message.external_id == external_id))
                    if existing:
                        existing.raw = {'source': 'workbench', 'send_task_id': str(task.id)}
                        existing.attachment_id = att.id if att else None
                    else:
                        try:
                            # 对账可能同时拿到同一条消息；冲突时保留已发出的飞书 ID。
                            with session.begin_nested():
                                session.add(Message(channel=Channel.FEISHU, external_id=external_id, group_id=task.group_id,
                                                    group_name=task.group_name, is_external_group=chat.external,
                                                    sender_id=state['bot_open_id'], sender_name=state.get('bot_name'),
                                                    msg_type=typ, content=content, sent_at=_now(), attachment_id=att.id if att else None,
                                                    raw={'source': 'workbench', 'send_task_id': str(task.id)}))
                                session.flush()
                        except IntegrityError:
                            existing = session.scalar(select(Message).where(Message.channel == Channel.FEISHU,
                                                                              Message.external_id == external_id))
                            if not existing:
                                raise
                            existing.raw = {'source': 'workbench', 'send_task_id': str(task.id)}
                            existing.attachment_id = att.id if att else None
                    session.commit()
                except Exception as exc:
                    raise RuntimeError(f'{"已有消息发出，" if task.external_ids else ""}{label}没发出：{exc}') from exc
            task.status, task.finished_at, task.error = S.SENT, _now(), None
        except Exception as exc:
            session.rollback()
            task = session.get(SendTask, task_id)
            task.status, task.finished_at, task.error = S.FAILED, _now(), str(exc)
        _sync(session, task)
        session.commit()


def _feishu_mentions(group_id, content, mentions):
    """把「@名字」换成飞书的 <at> 标签，返回 (正文, 没 @ 上的提示)。不在群成员名单里的人按普通文字发。"""
    from html import escape
    text, warnings = content, []
    if not mentions:
        return text, warnings
    try:
        from app.channels.feishu.directory import directory
        members = directory.members(group_id)
    except Exception:
        members = {}
    for mention in mentions:
        name, user_id = mention.get('name', ''), mention.get('user_id')
        if not user_id or user_id not in members:
            warnings.append(f'未能提醒 {name}')
        else:
            text = text.replace('@' + name, f'<at user_id="{escape(user_id, quote=True)}">{escape(name)}</at>', 1)
    return text, warnings


# 飞书「编辑消息」接口的错误码，换成同事看得懂的话
FEISHU_EDIT_HINTS = {
    230002: '机器人已经不在这个群里',
    230011: '这条已经撤回了', 230110: '这条已经被删除了',
    230027: '飞书不支持机器人在外部群里修改消息',
    230054: '只有文字消息能改',
    230071: '这条不是现在这个机器人发的',
    230072: '这条已经改过 20 次，飞书不让再改了',
    230073: '密聊群里的消息飞书不让改', 230074: '加密群里的消息飞书不让改',
    230075: '已经超过飞书允许修改的时间',
    230022: '内容里有敏感信息', 230028: '内容没通过飞书的安全审查（比如带了手机号、个人邮箱）',
    230018: '群设置不允许', 230035: '机器人在这个群里没有发言权限（群被禁言？）',
    232009: '群已经解散了',
}


def feishu_edit_block(session, task):
    """这条能不能在飞书里直接改：能改返回 None，不能改返回原因。

    飞书只能改机器人自己发的文字消息（编辑消息接口）；图片文件、撤回过的改不了。引用回复也是文字消息，能改。
    """
    if task.channel != Channel.FEISHU or task.status != S.SENT:
        return '只有已发到飞书群的消息能修改'
    if task.recall_status in ('queued', 'recalling', 'recalled', 'partial'):
        return '已撤回或正在撤回的消息不能修改'
    if not task.content.strip():
        return '这条没有文字，图片和文件改不了'
    if not (task.external_ids or [None])[0]:
        return '还没确认这条在飞书里的编号，改不了'
    if task.quote_mode == 'text' and (not task.quote_message_id or session.get(Message, task.quote_message_id) is None):
        return '开头写明引用的那条原消息找不到了，改不了，可以撤回后重新编辑'
    return None


def _feishu_sender_app(session, msg, chat):
    """发这条的是哪个机器人：飞书只让发消息的机器人自己改。群后来换给另一个机器人收发时按发言人认。"""
    from app.channels.feishu import listener
    from app.channels.feishu.client import apps
    if msg is not None and msg.sender_id:
        for app_id, _ in apps():
            if listener.bot(app_id).get('open_id') == msg.sender_id:
                return app_id
    return chat.app_id if chat else None


def edit_feishu(session, task, content, mentions, staff_name):
    """直接改群里那条文字消息（飞书「编辑消息」），改完同步发送记录、聊天记录和建议。调用方负责 commit。"""
    from app import quotes
    from app.channels.feishu.client import FeishuError, get_client
    from app.models import FeishuChat
    reason = feishu_edit_block(session, task)
    if reason:
        raise ReportConflict(reason)
    message_id = task.external_ids[0]
    msg = session.scalar(select(Message).where(Message.channel == Channel.FEISHU, Message.external_id == message_id))
    client = get_client(_feishu_sender_app(session, msg, session.get(FeishuChat, task.group_id)))
    if client is None:
        raise SendRejected('飞书机器人没连上，改不了')
    text, warnings = _feishu_mentions(task.group_id, content, mentions)
    if task.quote_mode == 'text':
        # 当初引用不了、在开头写明了引用的话：改的时候这几行照旧留着
        text = quotes.prefix(session.get(Message, task.quote_message_id)) + text
    try:
        client.edit(message_id, 'text', {'text': text})
    except FeishuError as exc:
        raise ReportConflict(f'飞书没改成：{FEISHU_EDIT_HINTS.get(exc.code, exc.hint)}') from exc
    except Exception as exc:
        raise ReportConflict(f'飞书没改成：{str(exc)[:200]}') from exc
    previous = task.content
    task.content, task.mentions = content, mentions or None
    # 「没能引用原消息」这类发送时的提示留着，只换掉 @ 的提示
    kept = [w for w in (task.warning or '').split('；') if w and not w.startswith('未能提醒')]
    task.warning = '；'.join(kept + warnings) or None
    task.edited_at, task.edited_by = _now(), staff_name
    if msg is not None:
        msg.content = sent_text(session, task)
        msg.raw = {**(msg.raw or {}), 'edited_at': task.edited_at.isoformat(), 'edited_by': staff_name}
    sync_edited_reply(session, task, previous)


def _reply_feishu(client, task, quoted, body, uuid_key):
    """飞书引用回复（回复接口，群里显示成引用）；回复不了（原消息删了、机器人看不到）就在开头写明引用的话发出。"""
    from app import quotes
    from app.channels.feishu.client import FeishuError
    if quoted.external_id and not quoted.external_id.startswith('local:'):
        try:
            external_id = client.reply(quoted.external_id, 'text', body, uuid_key)
            task.quote_mode = 'native'
            return external_id, body, task.content
        except FeishuError as exc:
            reason = exc.hint
    else:
        reason = '找不到原消息'
    text = quotes.prefix(quoted) + body['text']
    external_id = client.send(task.group_id, 'text', {'text': text}, uuid_key + '-q')
    task.quote_mode = 'text'
    task.warning = '；'.join(filter(None, (task.warning, f'飞书没能引用原消息（{reason}），改成在开头写明引用的话')))
    return external_id, {'text': text}, quotes.with_prefix(quoted, task.content)


def update_feishu_recall(session, task):
    ids = task.external_ids or []
    messages = list(session.scalars(select(Message).where(Message.channel == Channel.FEISHU, Message.external_id.in_(ids)))) if ids else []
    gone = [m for m in messages if m.recalled_at]
    if not gone:
        return
    task.recall_status = 'recalled' if len(gone) == len(ids) else 'partial'
    task.recall_finished_at = _now()
    task.recall_error = None if task.recall_status == 'recalled' else '只撤回了一部分，请到群里看一下'
    if any(m.msg_type == MessageType.TEXT for m in gone) or (not task.content.strip() and gone):
        _after_recall(session, task)


def _recall_feishu(task_id):
    from app import db
    from app.channels.feishu.client import get_client
    from app.models import FeishuChat
    with db.SessionLocal() as session:
        task = session.get(SendTask, task_id)
        if not task or task.channel != Channel.FEISHU or task.recall_status != 'recalling':
            return
        chat = session.get(FeishuChat, task.group_id)
        client = get_client(chat.app_id if chat else None)
        errors = []
        for external_id in task.external_ids or []:
            msg = session.scalar(select(Message).where(Message.channel == Channel.FEISHU, Message.external_id == external_id))
            if msg and msg.recalled_at:
                continue
            try:
                if client is None:
                    raise ValueError('飞书未配置')
                client.recall(external_id)
                if msg:
                    msg.recalled_at = _now()
                session.commit()
            except Exception as exc:
                errors.append(str(exc))
        update_feishu_recall(session, task)
        if errors:
            task.recall_error = '；'.join(errors)
            if task.recall_status != 'partial':
                task.recall_status = 'failed'
        elif not task.external_ids:
            task.recall_status, task.recall_error = 'failed', '没有可撤回的消息'
        task.recall_finished_at = _now()
        session.commit()


def kick(task):
    if task.channel == Channel.POPO:
        _submit_popo(_send_popo, task.id)
    elif task.channel == Channel.FEISHU:
        kick_feishu(task.id)
    elif task.channel == Channel.DINGTALK:
        from app.channels.dingtalk.sending import kick as kick_dingtalk
        kick_dingtalk(task.id)


def kick_recall(task):
    if task.channel == Channel.POPO:
        _submit_popo(_recall_popo, task.id)
    elif task.channel == Channel.FEISHU:
        kick_feishu_recall(task.id)
    elif task.channel == Channel.DINGTALK:
        from app.channels.dingtalk.sending import kick_recall as kick_dingtalk_recall
        kick_dingtalk_recall(task.id)


def resume_dingtalk():
    from app.channels.dingtalk.sending import resume
    resume()

# 泡泡的上限按实际发送的消息段计数；排队中的剩余段也预留额度。
_POPO_LOCKED = '泡泡账号发得太频繁被平台锁了，要人工解封，请联系管理员'
_POPO_CAP = '泡泡账号这一小时发得太多了，稍后再发'
_popo_executor = None


def _popo_mentions(content, mentions, group_id):
    """文字里写到的 @名字 各对应谁的邮箱：发的时候文字不变，邮箱放进提醒名单。"""
    from app.channels.popo.ids import is_p2p
    if is_p2p(group_id):
        return [], []
    warnings, people = [], []
    for mention in mentions or []:
        name = mention.get('name') or ''
        if not name or '@' + name not in content:
            continue
        email = (mention.get('user_id') or '').strip().lower()
        if re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', email):
            people.append((name, email))
        else:
            warnings.append(f'{name}没有可用邮箱，未能 @')
    return warnings, people


_POPO_TEXT = 2800  # 泡泡一条最多 3000 字，留出开头写明引用的几行


def _popo_text_parts(content):
    if not content.strip():
        return []
    parts, remaining = [], content
    while len(remaining) > _POPO_TEXT:
        cut = remaining.rfind('\n', 0, _POPO_TEXT + 1)
        if cut <= 0:
            cut = _POPO_TEXT
        else:
            cut += 1
        # 不把 @名字 从中间截断。
        for match in re.finditer(r'@[^\s@]{1,20}', remaining):
            if match.start() < cut < match.end() and match.start() > 0:
                cut = match.start()
                break
        parts.append(remaining[:cut])
        remaining = remaining[cut:]
    if remaining:
        parts.append(remaining)
    return parts


def _popo_reserved(task):
    return max(0, len(_popo_text_parts(task.content)) + len(task.attachment_ids or []) - len(task.external_ids or []))


def _check_popo_limit(session, group_id, additional=1, reserve=True):
    from app.channels.popo.ids import is_p2p
    since = _now() - timedelta(hours=1)
    locked = session.scalar(select(SendTask.id).where(SendTask.channel == Channel.POPO,
        SendTask.status == S.FAILED, SendTask.finished_at >= since, SendTask.error.contains(_POPO_LOCKED)).limit(1))
    if locked:
        raise SendRejected(_POPO_LOCKED)
    p2p = is_p2p(group_id)
    count = session.scalar(select(func.count(Message.id)).where(Message.channel == Channel.POPO,
        Message.sender_id == 'popo-bot', Message.sent_at >= since,
        Message.group_id.startswith('p2p:') if p2p else ~Message.group_id.startswith('p2p:'))) or 0
    if reserve:
        pending = session.scalars(select(SendTask).where(SendTask.channel == Channel.POPO,
            SendTask.status.in_([S.QUEUED, S.SENDING]))).all()
        count += sum(_popo_reserved(t) for t in pending if is_p2p(t.group_id) == p2p)
    cap = settings.popo_hourly_p2p_cap if p2p else settings.popo_hourly_group_cap
    if count + additional > cap:
        raise SendRejected(_POPO_CAP)


def _enqueue_popo(session, group_id, content, attachment_ids, operator, sug, mentions):
    from app import popo
    from app.channels.popo import client, dispatch
    from app.channels.popo.ids import is_p2p, p2p_email
    from app.models import GroupName
    try:
        if not settings.popo_channel_enabled:
            raise popo.PopoError('泡泡渠道没开')
        client.credentials()
    except popo.PopoError:
        raise SendRejected(not_sent('泡泡账号没配好')) from None
    allowed = {x.strip() for x in settings.popo_send_allow_groups.split(',') if x.strip()}
    if not is_p2p(group_id) and allowed and group_id not in allowed:
        raise SendRejected(not_sent('泡泡发送目前只开放测试群'))
    if is_p2p(group_id) and not dispatch.p2p_allowed(p2p_email(group_id)):
        raise SendRejected(not_sent('泡泡私聊目前只开放测试的同事'))
    if not content.strip() and not attachment_ids:
        raise SendRejected('没有要发送的内容')
    _check_group_rate(session, group_id)
    if is_p2p(group_id):
        mentions = None
    _check_popo_limit(session, group_id, len(_popo_text_parts(content)) + len(attachment_ids or []))
    group = session.get(GroupName, (Channel.POPO, group_id))
    recent = session.scalar(select(Message).where(Message.channel == Channel.POPO, Message.group_id == group_id)
                            .order_by(Message.sent_at.desc()).limit(1))
    name = (group.name if group else None) or (recent.group_name if recent else None) or group_id
    task = SendTask(suggestion_id=sug.id if sug else None, channel=Channel.POPO, group_id=group_id,
        group_name=name, content=content, attachment_ids=[str(a) for a in attachment_ids] or None,
        mentions=mentions or None, created_by=operator, created_at=_now(), assigned_agent='popo-bot', agent_id='popo-bot')
    session.add(task)
    session.flush()
    _sync(session, task)
    if sug:
        sug.delivery = 'agent'
    return task


def _submit_popo(fn, task_id):
    global _popo_executor
    if _popo_executor is None:
        from concurrent.futures import ThreadPoolExecutor
        _popo_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='popo-send')
    _popo_executor.submit(fn, task_id)


def resume_popo():
    from app import db
    with db.SessionLocal() as session:
        ids = list(session.scalars(select(SendTask.id).where(SendTask.channel == Channel.POPO, SendTask.status == S.QUEUED)))
    for task_id in ids:
        _submit_popo(_send_popo, task_id)


def _popo_error(exc):
    from app import popo
    from app.channels.popo.client import PopoLocked
    if isinstance(exc, popo.PopoUnreachable):
        return '泡泡发送结果未知，请先到泡泡会话里确认是否发出，避免重复'
    if isinstance(exc, PopoLocked) or getattr(exc, 'code', None) == 65337:
        return _POPO_LOCKED
    if getattr(exc, 'code', None) == 65343:
        return f'泡泡账号「{settings.popo_account_name}」不在这个群里，或者被禁言了'
    if getattr(exc, 'code', None) == 45009:
        return '泡泡今天能发的图片数用完了，请改发文字或网盘链接'
    if getattr(exc, 'code', None) == 40009:
        return '图片太大，泡泡不收，请压缩后再发'
    if getattr(exc, 'code', None) == 65611:
        return '泡泡找不到这个群或这个人'
    if isinstance(exc, SendRejected):
        return str(exc)
    return '泡泡发送失败，请联系管理员'


def _send_popo(task_id):
    from io import BytesIO
    from pathlib import Path
    from app import attachments, db, popo, quotes
    from app.channels.popo import client
    from app.channels.popo.ids import p2p_email
    with db.SessionLocal() as session:
        task = session.get(SendTask, task_id)
        if not task or task.channel != Channel.POPO:
            return
        claimed = session.execute(update(SendTask).where(SendTask.id == task_id, SendTask.status == S.QUEUED)
                                  .values(status=S.SENDING, claimed_at=_now())).rowcount
        if not claimed:
            session.rollback()
            return
        session.refresh(task)
        _sync(session, task)
        session.commit()
        try:
            warnings, people = _popo_mentions(task.content, task.mentions, task.group_id)
            task.warning = '；'.join(warnings) or None
            quoted = session.get(Message, task.quote_message_id) if task.quote_message_id else None
            private = p2p_email(task.group_id)
            receiver = private or task.group_id
            parts = [('text', part) for part in _popo_text_parts(task.content)]
            parts += [('image', aid) for aid in task.attachment_ids or []]
            for index, (kind, value) in enumerate(parts):
                _check_popo_limit(session, task.group_id, reserve=False)
                att = None
                if kind == 'text':
                    at_uids = list(dict.fromkeys(email for name, email in people if '@' + name in value))
                    if index == 0 and quoted is not None:
                        # 公用账号的接口没有引用回复，在开头写明引用的话
                        value, task.quote_mode = quotes.with_prefix(quoted, value), 'text'
                    external_id = client.send(receiver, value, private=bool(private), at_uids=at_uids)
                    typ, stored = MessageType.TEXT, value
                else:
                    att = session.get(Attachment, uuid.UUID(value))
                    if not att:
                        raise ValueError('附件不存在')
                    data, filename = attachments.path_of(att.id).read_bytes(), att.filename
                    if Path(filename).suffix.lower() not in ('.jpg', '.jpeg', '.gif', '.png'):
                        from PIL import Image
                        with Image.open(BytesIO(data)) as image:
                            out = BytesIO()
                            image.save(out, format='PNG')
                            data = out.getvalue()
                        filename = str(Path(filename).with_suffix('.png'))
                    if len(data) > 5 * attachments.MB:
                        raise SendRejected('转换后的图片超过泡泡 5MB 上限，请压缩后再发')
                    try:
                        url = client.upload_image(data, filename)
                    except popo.PopoUnreachable:
                        raise SendRejected('图片没传上去，没有发出，请重试') from None
                    external_id = client.send(receiver, f'[img]{url}[/img]', private=bool(private))
                    typ, stored = MessageType.IMAGE, '[图片]'
                if not external_id:
                    raise ValueError('泡泡未返回消息编号')
                task.external_ids = (task.external_ids or []) + [external_id]
                existing = session.scalar(select(Message).where(Message.channel == Channel.POPO, Message.external_id == external_id))
                if not existing:
                    existing = Message(channel=Channel.POPO, external_id=external_id, group_id=task.group_id,
                        group_name=task.group_name, is_external_group=False,
                        msg_type=typ, content=stored, sent_at=_now())
                    session.add(existing)
                # 自己发的也可能被推回来、先入了库，统一记成工作台发的
                existing.sender_id, existing.sender_name = 'popo-bot', settings.popo_account_name
                existing.raw = {'source': 'workbench', 'send_task_id': str(task.id)}
                existing.attachment_id = att.id if att else None
                session.commit()
            task.status, task.finished_at, task.error = S.SENT, _now(), None
        except Exception as exc:
            # 平台锁号结果必须在释放限额锁之前持久化，避免别的进程继续发。
            if getattr(exc, 'code', None) != 65337:
                session.rollback()
                task = session.get(SendTask, task_id)
            reason = _popo_error(exc)
            if task.external_ids and reason != _POPO_LOCKED:
                reason = '已有部分消息发出，请先到泡泡会话确认；' + reason
            task.status, task.finished_at, task.error = S.FAILED, _now(), reason
        _sync(session, task)
        session.commit()


def update_popo_recall(session, task):
    ids = task.external_ids or []
    messages = list(session.scalars(select(Message).where(Message.channel == Channel.POPO, Message.external_id.in_(ids)))) if ids else []
    gone = [m for m in messages if m.recalled_at]
    if not gone:
        return
    task.recall_status = 'recalled' if len(gone) == len(ids) else 'partial'
    task.recall_finished_at = _now()
    task.recall_error = None if task.recall_status == 'recalled' else '只撤回了一部分，请到泡泡会话里看一下'
    if any(m.msg_type == MessageType.TEXT for m in gone) or (not task.content.strip() and gone):
        _after_recall(session, task)


def _recall_popo(task_id):
    from app import db
    from app.channels.popo import client
    from app.channels.popo.ids import p2p_email
    with db.SessionLocal() as session:
        task = session.get(SendTask, task_id)
        if not task or task.channel != Channel.POPO or task.recall_status != 'recalling':
            return
        email = p2p_email(task.group_id)
        errors = []
        for external_id in task.external_ids or []:
            msg = session.scalar(select(Message).where(Message.channel == Channel.POPO, Message.external_id == external_id))
            if msg and msg.recalled_at:
                continue
            try:
                client.recall(external_id, email or task.group_id, 1 if email else 3)
                if msg:
                    msg.recalled_at = _now()
                session.commit()
            except Exception as exc:
                errors.append(_popo_error(exc))
        update_popo_recall(session, task)
        if errors:
            task.recall_error = '；'.join(errors)
            if task.recall_status != 'partial':
                task.recall_status = 'failed'
        elif not task.external_ids:
            task.recall_status, task.recall_error = 'failed', '没有可撤回的消息'
        task.recall_finished_at = _now()
        session.commit()
