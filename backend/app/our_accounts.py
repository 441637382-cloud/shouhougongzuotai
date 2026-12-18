"""我方回客户用的号：企业微信发送号、飞书机器人、钉钉专用号、泡泡公用账号。

会话页按看的人自己组用的那个号分左右（泡泡 #44 楚展航、用户 12-18 定）：中台技术支持用平台-小帆、中台运维用平台-小数、
BI 组（含 BI 运维）用小易。本组号发的放右边，不管是组里哪位同事用它发的；别的组的号放左边，标「我方·组名」。
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Channel, Message, SendAgent, SendTask, Staff, Team


@dataclass
class Sides:
    """看的人这边：哪些号算「自己组的号」。"""

    # 企业微信发送号（现在和以前登录过的）→ 用它的组；没配组的号算大家共用
    wecom: dict[str, uuid.UUID | None] = field(default_factory=dict)
    # 发送电脑 → 用它的组（还没发出的消息看排给哪台）
    agents: dict[str, uuid.UUID | None] = field(default_factory=dict)
    # 看的人自己组；None 时所有我方号都算自己的（没分组、开发组这类组里没有号的人）
    team: uuid.UUID | None = None
    team_names: dict[uuid.UUID, str] = field(default_factory=dict)
    dingtalk_self: dict = field(default_factory=dict)

    def own(self, team_id: uuid.UUID | None) -> bool:
        return self.team is None or team_id is None or team_id == self.team


def sides(session: Session, staff: Staff, channel: Channel) -> Sides:
    out = Sides()
    agents = list(session.scalars(select(SendAgent)))
    for agent in agents:
        for account in agent.former_accounts or []:
            out.wecom.setdefault(account, agent.team_id)
    for agent in agents:
        if agent.account_id:
            out.wecom[agent.account_id] = agent.team_id
        out.agents[agent.agent_id] = agent.team_id
    team = session.get(Team, staff.team_id) if staff.team_id else None
    # 自己组有号用自己组的（中台运维有平台-小数）；BI 运维自己没有号，和 BI 技术支持共用小易，算 BI 组那边
    used = set(out.wecom.values())
    out.team = next((t for t in (team.id, team.ops_for_team_id) if t and t in used), None) if team else None
    out.team_names = dict(session.execute(select(Team.id, Team.name)).all())
    if channel == Channel.DINGTALK:
        from app.channels.dingtalk import self_info
        out.dingtalk_self = self_info(session)
    return out


def account_team(m: Message, s: Sides) -> tuple[bool, uuid.UUID | None]:
    """这条是不是我方回客户用的号发的，是的话这个号是哪个组用的（只有企业微信发送号分组）。"""
    raw = m.raw or {}
    sender = m.sender_id or ""
    if m.channel == Channel.WECOM:
        if sender in s.wecom:
            return True, s.wecom[sender]
        return raw.get("source") == "workbench", None
    if raw.get("source") == "workbench":
        return True, None
    if m.channel == Channel.FEISHU:
        event = raw.get("event", raw)
        return (event.get("sender") or {}).get("sender_type") == "app", None
    if m.channel == Channel.DINGTALK:
        from app.channels.dingtalk.dws import pick
        me = s.dingtalk_self
        nick = pick(raw, "senderNick", "senderName", "sender_nick", "sender_name")
        name = me.get("user_name")
        return bool((me.get("open_dingtalk_id") and sender == me["open_dingtalk_id"])
                    or (name and (nick == name or m.sender_name == name))), None
    if m.channel == Channel.POPO:
        from app.channels.popo import client
        who = sender.strip().lower()
        return who == "popo-bot" or who.endswith("@app.robot.popo.com") or (bool(who) and who == client.account()), None
    return False, None


def mark(out, m: Message, s: Sides) -> None:
    """给一条 MessageOut 标上 our_account / own_account / account_team。"""
    if out.from_customer:
        return
    ours, team = account_team(m, s)
    if not ours:
        return
    out.our_account = True
    out.own_account = s.own(team)
    out.account_team = s.team_names.get(team) if team else None


def task_own(task: SendTask, s: Sides) -> bool:
    """工作台还没认出来的发送（排队、发送中、失败的）：排给的发送电脑是不是自己组的号。"""
    if task.channel != Channel.WECOM:
        return True
    agent = task.agent_id or task.assigned_agent
    team = s.agents.get(agent) if agent else task.team_id
    return s.own(team)
