"""回复里 @ 群成员：群成员名单（给工作台输入框选人）、发送前核对、比较采纳情况时去掉 @。

工作台发出的回复里写的是「@名字」，另外带上要 @ 的人（按在回复里出现的先后）。电脑端发送程序在企业微信里
打 @、输入名字、从弹出的成员列表里点中这个人，对方收到的才是真正的 @ 提醒；选不中时按普通文字发出并回报原因。
"""

import logging
import re
from collections import Counter
from datetime import datetime, timedelta

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Channel, Message, SendAgent, SendStatus, SendTask
from app.schemas import AgentMention, MemberOut, MentionIn, strip_controls

MAX_MENTIONS = 20

log = logging.getLogger(__name__)


class MentionError(ValueError):
    pass


def _kind(channel: Channel, user_id: str) -> str:
    if channel == Channel.POPO:
        from app import colleagues
        return "internal" if user_id.lower() in colleagues.staff_emails() else "external"
    if channel == Channel.FEISHU:
        from app.channels.feishu import is_internal
        return "internal" if is_internal(None, user_id) else "external"
    if channel == Channel.DINGTALK:
        from app.channels.dingtalk import is_internal
        return "internal" if is_internal(None, user_id) else "external"
    if channel == Channel.WECOM:
        from app.channels.wecom.archive import sender_kind

        return sender_kind(user_id)
    return "external"


def _directory_members(channel: Channel, group_id: str) -> dict[str, str]:
    if channel == Channel.FEISHU:
        from app.channels.feishu.directory import directory
        from app.channels.feishu.names import display
        return {k: display(k, v) for k, v in directory.members(group_id).items()}
    if channel == Channel.DINGTALK:
        from app.channels.dingtalk.directory import directory
        return {k: v.get("name") for k, v in directory.members(group_id).items() if v.get("name")}
    if channel != Channel.WECOM:
        return {}
    from app.channels.wecom.archive import get_syncer

    syncer = get_syncer()
    if syncer is None or syncer.directory is None:
        return {}
    return syncer.directory.members(group_id)


def agent_accounts(session: Session, channel: Channel) -> set[str]:
    """发送电脑上登录的客服账号：工作台自动发出的回复，在会话存档里是谁说的。

    它在企业微信里 @ 不了自己，不列进成员名单。按「发出后 10 分钟内、同一个群里、内容一字不差」对上；企业微信只认本企业员工。
    """
    matched = _matched_senders(session, channel)
    if channel == Channel.DINGTALK:
        from app.channels.dingtalk import self_info
        own = self_info(session).get("open_dingtalk_id")
        if own:
            matched.add(own)
    if channel == Channel.WECOM:
        matched.update(session.scalars(select(SendAgent.account_id).where(SendAgent.account_id.is_not(None))))
    return matched


def _matched_senders(session: Session, channel: Channel) -> set[str]:
    """最近 200 条发出的回复，各自发出后 10 分钟内在同一个群里一字不差出现时是谁说的。

    先取这 200 条，再按群只查各自发出后 10 分钟内的消息。12-17 以前一条连接查询把所有群发出的回复和聊天记录对一遍，
    线上企业微信一次 0.44 秒，每切一个群都要查一次 @ 名单；这样 0.05 秒，认出来的一样。"""
    from app.send_queue import _aware

    window = timedelta(minutes=10)
    tasks = session.execute(
        select(SendTask.group_id, SendTask.content, SendTask.created_at)
        .where(SendTask.channel == channel, SendTask.status == SendStatus.SENT, SendTask.content != "")
        .order_by(SendTask.created_at.desc()).limit(200)
    ).all()
    by_group: dict[str, list[tuple[str, datetime]]] = {}
    for group_id, content, created in tasks:
        by_group.setdefault(group_id, []).append((content, _aware(created)))
    if not by_group:
        return set()
    rows = session.execute(select(Message.group_id, Message.sender_id, Message.content, Message.sent_at).where(
        Message.channel == channel,
        or_(*(and_(Message.group_id == group_id, Message.sent_at >= min(at for _, at in sent),
                   Message.sent_at <= max(at for _, at in sent) + window, Message.content.in_({c for c, _ in sent}))
              for group_id, sent in by_group.items()))))
    matched = {sender for group_id, sender, content, sent_at in rows
               if any(c == content and at <= _aware(sent_at) <= at + window for c, at in by_group[group_id])}
    if channel == Channel.WECOM:
        # 客户（微信、其他企业的企业微信）不可能是发送电脑登录的账号：客户正好回了同一句「好的」也不算
        # （12-11 #27 绿城管理群：胡耀民发「好的」，1 秒后客户汪科蓉也回「好的」，她被当成发送账号，@ 名单里没了她）
        from app.channels.wecom.archive import sender_kind
        matched = {sender for sender in matched if sender_kind(sender) == "internal"}
    return matched


def group_members(session: Session, channel: Channel, group_id: str,
                  directory: dict[str, str] | None = None, accounts: dict[str, str] | None = None) -> list[MemberOut]:
    """群里能 @ 的人：企业微信外部群用群成员接口的名单（群昵称优先，和企业微信 @ 列表里显示的一致）；
    名单拿不到时（内部群接口不给名字、没配客户联系 Secret）用在群里说过话、知道名字的人。

    最近说过话的排在前面，其次客户在员工前面。没有名字的人没法在企业微信里选中，不列出来；
    发送电脑上的客服账号自己也不列出来；accounts 里的（我方别的组用的号 → 组名，泡泡 #75 曹俊）照样列，标上组名。
    """
    from app.channels.wecom import single
    if channel == Channel.DINGTALK:
        from app.channels.dingtalk.bound import origin
        if origin(session, group_id):
            return []  # 只收群不通过原账号查询成员
    if channel == Channel.POPO:
        from app.channels.popo.ids import is_p2p
        if is_p2p(group_id):
            return []
        rows = session.scalars(select(Message).where(Message.channel == channel, Message.group_id == group_id)
                               .order_by(Message.sent_at.desc())).all()
        seen, members = set(), []
        for msg in rows:
            sender = (msg.sender_id or '').strip().lower()
            if (sender in seen or not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', sender)
                    or sender.endswith('@app.robot.popo.com') or sender == settings.popo_account.strip().lower() or (msg.raw or {}).get('source') == 'workbench'):
                continue
            seen.add(sender)
            kind = _kind(channel, sender)
            members.append(MemberOut(id=sender, name=msg.sender_name or sender.split('@')[0], kind=kind,
                                     customer=kind != 'internal', last_spoke_at=msg.sent_at, duplicate=False))
        counts = Counter(member.name for member in members)
        for member in members:
            member.duplicate = counts[member.name] > 1
        _tell_apart(channel, members)
        return members
    if channel == Channel.WECOM and single.is_single(group_id):
        return []
    names = _directory_members(channel, group_id) if directory is None else directory
    spoke = session.execute(
        select(Message.sender_id, func.max(Message.sender_name), func.max(Message.sent_at), func.count())
        .where(Message.channel == channel, Message.group_id == group_id)
        .group_by(Message.sender_id)
    ).all()
    last = {sender: at for sender, _, at, _ in spoke}
    said = {sender: n for sender, _, _, n in spoke}
    if channel == Channel.DINGTALK:
        # 钉钉成员名单的编号（memberDingtalkId）不能直接 @；说过话的人用消息里的 openDingTalkId，
        # 名单里同名的就不再重复列；没说过话的先按名单列出
        spoken = {sender: name for sender, name, _, _ in spoke if name}
        spoken_names = set(spoken.values())
        names = {**{k: v for k, v in (names or {}).items() if v not in spoken_names}, **spoken}
    elif not names:
        names = {sender: name for sender, name, _, _ in spoke if name}
    me = agent_accounts(session, channel) - set(accounts or {})
    names = {user_id: name for user_id, name in names.items() if user_id not in me}
    counts = Counter(name for name in names.values())
    members = []
    for user_id, name in names.items():
        kind = _kind(channel, user_id)
        if channel == Channel.DINGTALK and kind != "internal":
            from app.channels.dingtalk import is_internal
            from app.channels.dingtalk.directory import directory as ding_directory
            try:
                info = ding_directory.members(group_id).get(user_id) or {}
                kind = "internal" if is_internal({"sender_corp_id": info.get("corp_id")}, user_id) else "external"
            except Exception:
                pass
        if channel == Channel.FEISHU and kind != "internal":
            from app.channels.feishu import is_internal
            recent = session.scalar(select(Message).where(Message.channel == channel, Message.group_id == group_id,
                                                           Message.sender_id == user_id).order_by(Message.sent_at.desc()).limit(1))
            if recent and is_internal(recent.raw, user_id):
                kind = "internal"
        members.append(MemberOut(id=user_id, name=name, kind=kind, customer=kind != "internal",
                                 last_spoke_at=last.get(user_id), duplicate=counts[name] > 1,
                                 said=said.get(user_id, 0), account_team=(accounts or {}).get(user_id)))
    _tell_apart(channel, members)
    members.sort(key=lambda m: (m.last_spoke_at is None, -(m.last_spoke_at.timestamp() if m.last_spoke_at else 0),
                                not m.customer, m.name))
    return members


def _tell_apart(channel: Channel, members: list[MemberOut]) -> None:
    """同名的人（泡泡 #68 国贸信托群两个「张艳荣」：名单里两行一模一样，看不出谁是谁）：
    - ambiguous：同名又同一种来源。发送电脑按来源（员工 / @微信 / @公司名）能分开不同来源的同名人，同一种来源的分不清；
    - note：企业微信客户写上公司名、我们的同事给他设的备注、他的微信名（客户详情查得到时；没人加过他的查不到）。"""
    same = Counter((m.name, m.kind) for m in members)
    for m in members:
        m.ambiguous = same[(m.name, m.kind)] > 1
        if m.duplicate and channel == Channel.WECOM:
            m.note = _wecom_note(m.id, m.name)


def _wecom_note(user_id: str, name: str) -> str | None:
    from app.channels.wecom.archive import get_syncer, is_external_user

    if not is_external_user(user_id):
        return None
    try:
        syncer = get_syncer()
        directory = syncer.directory if syncer is not None else None
        contact = directory.contact(user_id) if directory is not None else None
    except Exception:  # noqa: BLE001  查不到只是少写几个字
        log.warning("查同名客户的详情失败", exc_info=True)
        return None
    if not contact:
        return None
    ext = contact.get("external_contact") or {}
    parts = []
    corp = (ext.get("corp_name") or ext.get("corp_full_name") or "").strip()
    if corp:
        parts.append(corp)
    remarks = []
    for follow in contact.get("follow_user") or []:
        remark = (follow.get("remark") or "").strip()
        if remark and remark != name and remark not in remarks:
            remarks.append(remark)
    if remarks:
        parts.append("备注 " + "、".join(remarks[:2]))
    nick = (ext.get("name") or "").strip()
    if nick and nick != name and nick not in remarks:
        parts.append("微信名 " + nick if ext.get("type") != 2 else nick)
    return " · ".join(parts) or None


def clean(content: str) -> str:
    """要发出去的回复：去掉看不见的控制字符（名字里带的 DEL 等，泡泡 #67），再去掉首尾空白。"""
    return strip_controls(content).strip()


def check(channel: Channel, content: str, mentions: list[MentionIn]) -> list[dict]:
    """核对要 @ 的人都按顺序出现在回复里（「@名字」），返回存进发送任务的样子。
    content 要先用 clean 处理过；名字里的控制字符同样去掉。"""
    if len(mentions) > MAX_MENTIONS:
        raise MentionError(f"一条回复最多 @ {MAX_MENTIONS} 个人")
    out, pos = [], 0
    for m in mentions:
        name = strip_controls(m.name)
        at = content.find("@" + name, pos)
        if at < 0:
            raise MentionError(f"回复里找不到「@{name}」，请重新选择要 @ 的人")
        out.append({"user_id": m.user_id, "name": name, "kind": _kind(channel, m.user_id) if m.user_id else ""})
        pos = at + 1 + len(name)
    return out


def without_mentions(content: str, names: list[str]) -> str:
    """去掉回复里的「@名字」，用来和 AI 建议比较采纳情况（填建议时自动加上的 @ 不算改动）。"""
    for name in sorted({n for n in names if n}, key=len, reverse=True):
        content = re.sub(re.escape("@" + name) + r"\s*", "", content)
    return content.strip()


def other_names(contact: dict | None, account: str | None) -> list[str]:
    """客户详情里这个人别的名字：发送号给他设的备注（企业微信对备注过的人在 @ 列表里显示备注），再是微信名。"""
    if not contact:
        return []
    out: list[str] = []
    if account:
        for follow in contact.get("follow_user") or []:
            if (follow.get("userid") or "").casefold() == account.casefold():
                out.append((follow.get("remark") or "").strip())
    out.append(((contact.get("external_contact") or {}).get("name") or "").strip())
    return [n for i, n in enumerate(out) if n and n not in out[:i]]


def for_agent(session: Session, task: SendTask, agent_id: str) -> list[AgentMention]:
    """交给发送程序的要 @ 的人：企业微信外部联系人带上他在这台电脑 @ 列表里可能显示的别的名字。

    12-07「平台-小数」号把 PUMPKIN 备注成「比心PUMPKIN」，@ 列表按备注显示，发送程序只认 PUMPKIN 就认不出。
    查不到（没配客户联系、接口出错）时照旧只给名字。
    """
    out = [AgentMention.model_validate(m) for m in task.mentions or []]
    if task.channel != Channel.WECOM or not out:
        return out
    agent = session.get(SendAgent, agent_id)
    if agent is not None and agent.account_id:
        # 号 @ 不了自己（泡泡 #75：@ 名单列了我方别的号，正好排给那个号发）：不当 @，「@名字」照普通文字发
        out = [m for m in out if m.user_id != agent.account_id]
    try:
        from app.channels.wecom.archive import get_syncer, is_external_user

        syncer = get_syncer()
        directory = syncer.directory if syncer is not None else None
        if directory is None:
            return out
        agent = session.get(SendAgent, agent_id)
        account = agent.account_id if agent is not None else None
        for m in out:
            if m.user_id and is_external_user(m.user_id):
                m.aliases = [n for n in other_names(directory.contact(m.user_id), account) if n != m.name][:10]
    except Exception:  # noqa: BLE001  查不到别的名字不影响发送
        log.warning("查要 @ 的人的备注失败", exc_info=True)
    return out
