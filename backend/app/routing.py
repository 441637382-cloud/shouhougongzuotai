"""会话分流和可见范围。

- 新会话先给群负责人；负责人不在线，给同组在线、手上会话最少的人；同组都不在线，还是给负责人，
  负责人上线时在工作台里提醒。
- 没有负责人的群（任务表定不了、新群还没补上）：给在线、手上会话最少的技术支持——群名看得出产品线的
  只给那条线的组（有数/知数 → BI 组，数据中台 → 中台组），看不出的给各组在线的人。都不在线就先等着，
  有人上线后由定时任务分出去（assign_waiting）；管理员也可以手动分。
- 管理员不接会话（只分配）：负责人是管理员的群，按同组技术支持分——先挑在线的，都不在线就给手上最少的；
  组里没有技术支持就等管理员分配。管理员手动把会话转给自己不受影响。
- 专用发送号所在的群（发送号设置里勾了「它所在的群归本组」，如中台运维的平台-小数）：新会话分给那个号所属的组——
  负责人在这个组就照上面的规则；不在，就给这个组在线、手上最少的人，都不在线先等着。
  几个组的号都在同一个群时，各组各分一个人。自己点结束后，客户再发消息才给这组补人。
  运维组只通过专用发送号接群，没有负责人的群不分给运维组。
- 处理人不在（设了离开、停用，或 10 分钟没打开工作台）时，客户在没结束的会话里发新消息、或者还有问题没回，
  他那一份交给同组在线、手上最少的人；同组都不在线还留给他（12-17 泡泡 #60）。
- 上班前留给负责人按产品线分（routing_owner_until，12-17 用户和王松定）：BI 这边（含 BI 运维）工作日 10:00 前
  进来的，有负责人就留给负责人当留言，不分给先到的同事、也不转；过了 10:00 负责人还不在，每分钟的定时检查把还没回的
  交给同组在线的人。数据中台 8:30–10:00 有值班，不分时间，负责人不在就交给同组在线的人。
- 下班时间（工作日 8:30–18:30 以外、周末节假日）数据中台那一份按值班排班（app/duty_roster.py，12-18 泡泡 #74）：
  负责人不在线，先给当天值班的人（技术支持班给中台组、运维班给中台运维）；值班的人也不在线，给同组在线的人；
  组里都不在线，给值班的人（不再给不在线的负责人）。处理人不在、客户还有问题没回时，也先交给在线的值班的人。
- 企业微信群里接入的发送号一个都不在（工作台回不了）：不开会话、不分给人，列表里也不显示（见 app/reach.py）。
- 管理员看全部群；其他人只看自己负责的群（含混合群里负责的产品线），和正在替别人处理的群。
- 技术支持可以主动发起会话（start）：任何群都能发起，会话直接归自己，不按上面的规则分；
  别人正在处理的群可以「我来接」（take_over）直接接过来，原来处理的人收到提醒。
"""

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from datetime import time as clock_time

from fastapi import HTTPException, status
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import auth, send_queue
from app.config import settings
from app.models import (OPEN_SUGGESTION, Channel, Conversation, ConversationHandler, ConversationJoin,
                        ConversationTakeover, GroupLineOwner, GroupOwner,
                        GroupTeamOwner, Message, Role, SendAgent, SendTask, Staff, StaffStatus, Suggestion, Team)

GroupKey = tuple[Channel, str]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def current(session: Session, channel: Channel, group_id: str, lock: bool = False,
            refresh: bool = False) -> Conversation | None:
    """这个群进行中的会话。lock 加行锁；lock、refresh 都按库里最新的值读（会话里已经读过的也重读）。"""
    stmt = select(Conversation).where(Conversation.channel == channel, Conversation.group_id == group_id,
                                      Conversation.ended_at.is_(None))
    if lock:
        stmt = stmt.with_for_update()
    if lock or refresh:
        stmt = stmt.execution_options(populate_existing=True)
    return session.scalar(stmt)


class OwnerRows:
    """负责人表一次读进来：群列表一次要算几十个群「这一份的负责人」，逐群 session.get 每个群查五六次库
    （没设负责人的群每次都查，查到的也会被回收再查），12-18 一次群列表多花 0.2–0.3 秒。人和组也一起读进来拿住，
    负责人、组长直接从这里取，不再逐个查。"""

    def __init__(self, session: Session):
        self.staff = list(session.scalars(select(Staff)))
        self.teams = list(session.scalars(select(Team)))
        # 负责人表只取编号，人从上面这份里拿：整行读会给几百行各建一个对象、再按 owner 关系查一遍人（12-18 一次 0.1 秒）
        people = {s.id: s for s in self.staff}

        def rows(*columns) -> dict[tuple, _Owned]:
            return {tuple(r[:-1]): _Owned(people[r[-1]]) for r in session.execute(select(*columns)) if r[-1] in people}

        self.group = rows(GroupOwner.channel, GroupOwner.group_id, GroupOwner.owner_id)
        self.team = rows(GroupTeamOwner.channel, GroupTeamOwner.group_id, GroupTeamOwner.team_id, GroupTeamOwner.owner_id)
        self.line = rows(GroupLineOwner.channel, GroupLineOwner.group_id, GroupLineOwner.line, GroupLineOwner.owner_id)


@dataclass(frozen=True, slots=True)
class _Owned:
    """负责人表的一行，只用得到负责人是谁（和 GroupOwner 等的 .owner 一样用）。"""
    owner: Staff


def owner_of(session: Session, channel: Channel, group_id: str, rows: OwnerRows | None = None) -> Staff | None:
    """群负责人。泡泡的群和单聊没单独设的，是那条产品线的泡泡负责人（内部问题负责人）。"""
    row = rows.group.get((channel, group_id)) if rows else session.get(GroupOwner, (channel, group_id))
    if row and row.owner.can_own:
        return row.owner
    return popo_owner(session, group_id) if channel == Channel.POPO else None


def _popo_owners(session: Session) -> list[Team]:
    """设了泡泡负责人的产品线组，BI 在前（「有数支持」是 BI 的账号）。"""
    from app import knowledge_owners

    teams = [t for t in session.scalars(select(Team).where(Team.popo_owner_id.is_not(None)))
             if knowledge_owners.line_of_team(t) and t.popo_owner.can_own and t.popo_owner.team_id == t.id]
    return sorted(teams, key=lambda t: (knowledge_owners.line_of_team(t) != "bi", t.sort, t.name))


def popo_owner(session: Session, group_id: str, line: str | None = None) -> Staff | None:
    """泡泡会话的负责人：那条产品线（line，没给就按群名、群产品看）的组设了泡泡负责人就是他；
    那条线没设或看不出，给设了的组里排第一的（只设一个组时，所有泡泡会话都归他）。都没设返回 None。"""
    from app import knowledge_owners

    teams = _popo_owners(session)
    if len(teams) < 2:
        return teams[0].popo_owner if teams else None
    if line is None:
        team = _line_team(session, Channel.POPO, group_id)
        line = knowledge_owners.line_of_team(team) if team else None
    return next((t.popo_owner for t in teams if knowledge_owners.line_of_team(t) == line), teams[0].popo_owner)


def open_counts(session: Session) -> dict[uuid.UUID, int]:
    """每个人手上的进行中会话数，一起处理的各算一次。"""
    h = ConversationHandler
    return dict(session.execute(
        select(h.staff_id, func.count()).join(Conversation, Conversation.id == h.conversation_id)
        .where(Conversation.ended_at.is_(None)).group_by(h.staff_id)
    ).all())


def _least_busy(session: Session, pool: list[Staff]) -> Staff:
    """手上进行中的会话最少的；一样多时给最近一天接得少的。"""
    counts = open_counts(session)
    h = ConversationHandler
    since = _now() - timedelta(hours=24)
    recent = dict(session.execute(
        select(h.staff_id, func.count()).where(h.assigned_at >= since).group_by(h.staff_id)
    ).all())
    return min(pool, key=lambda s: (counts.get(s.id, 0), recent.get(s.id, 0), s.name))


def _line_team(session: Session, channel: Channel, group_id: str) -> Team | None:
    """群属于哪条产品线的组（按管理员指定的产品或群名；混合群看群名里先写的那条线）。看不出时返回 None。"""
    from app import knowledge_owners

    name = knowledge_owners._group_name(session, channel, group_id)
    codes = knowledge_owners.group_codes(session, channel, group_id, name)
    line = knowledge_owners.line_of_products(codes)
    if line is None and knowledge_owners.is_mixed(codes):
        line = knowledge_owners._first_line(name)
    if line is None:
        return None
    return next((t for t in session.scalars(select(Team)) if knowledge_owners.line_of_team(t) == line), None)


def _pick_without_owner(session: Session, channel: Channel, group_id: str) -> Staff | None:
    """没有负责人的群：给在线、手上最少的技术支持（有产品线的只在那条线的组里挑）。都不在线返回 None。
    运维组这类不对应产品线的组不在这里挑（它们只接专用发送号所在的群）。"""
    from app import knowledge_owners

    stmt = select(Staff).where(Staff.active.is_(True), Staff.role == Role.SUPPORT, Staff.team_id.is_not(None))
    team = _line_team(session, channel, group_id)
    if team is not None:
        stmt = stmt.where(Staff.team_id == team.id)
    else:
        lines = [t.id for t in session.scalars(select(Team)) if knowledge_owners.line_of_team(t)]
        stmt = stmt.where(Staff.team_id.in_(lines))
    online = [s for s in session.scalars(stmt) if auth.is_online(s)]
    return _least_busy(session, online) if online else None


# 进行中的会话只有一个组的号在群里：另一个组的号可能刚被拉进群（12-04 广州地铁刚拉进数帆小易，
# 名单缓存 10 分钟，BI 过了几分钟才补上人）。补人那一轮名单超过这么多秒就重查
CO_RECHECK = 180


def account_teams(session: Session, channel: Channel, group_id: str, recheck: float | None = None,
                  network: bool = True) -> list[Team]:
    """按群里的发送号定这个群归哪些组：勾了「所在群归本组」的号在群里，就归它所属的组。没有返回空。

    几个组的号都在同一个群（如 BI 的数帆小易和中台运维的平台-小数）时都算，按群名先写的产品线排先后：
    数据中台在前的不是 BI 的组在前，BI 在前或看不出的 BI 组在前。每组各分一个人。
    recheck：企业微信成员名单缓存超过这么多秒就重查（默认 10 分钟）。
    network=False：只用缓存的成员名单，不去企业微信查。
    """
    from app import knowledge_owners

    agents = list(session.scalars(select(SendAgent).where(SendAgent.takes_groups.is_(True),
                                                          SendAgent.team_id.is_not(None))))
    ids = {a.team_id for a in agents
           if send_queue.membership(session, channel, group_id, a, fresh=False, recheck=recheck, network=network) is True}
    teams = [t for t in (session.get(Team, tid) for tid in ids) if t is not None]
    if len(teams) > 1:
        line = _line_team(session, channel, group_id)
        want_bi = line is None or knowledge_owners.line_of_team(line) != "ed"
        teams.sort(key=lambda t: (want_bi != (knowledge_owners.line_of_team(t) == "bi"), t.sort, t.name))
    return teams


def _duty(session: Session, team: Team | None, online_only: bool = True,
          exclude: set[uuid.UUID] = frozenset(), names_override: list[str] | None = None) -> Staff | None:
    """下班时间这个组那一份的值班人（见 app/duty_roster.py）；online_only 时只要在线的。不是下班时间、没排班返回 None。"""
    from app import duty_roster

    if team is None or duty_roster.shift_of(team) is None or not duty_roster.off_hours(_wall_clock()):
        return None
    people = [s for s in duty_roster.on_duty(session, team, _wall_clock(), names_override)
              if s.id not in exclude and (not online_only or auth.is_online(s))]
    return people[0] if people else None


def _pick_in_team(session: Session, team: Team) -> Staff | None:
    """专用发送号所在的群、负责人不在这个组：给组里在线、手上最少的人，都不在线先等着。
    下班时间先给在线的值班人；组里都不在线给值班的人。"""
    if duty := _duty(session, team):
        return duty
    mates = session.scalars(select(Staff).where(Staff.team_id == team.id, Staff.active.is_(True),
                                                Staff.role == Role.SUPPORT))
    online = [s for s in mates if auth.is_online(s)]
    return _least_busy(session, online) if online else _duty(session, team, online_only=False)


def team_owner(session: Session, channel: Channel, group_id: str, team: Team,
               rows: OwnerRows | None = None, *, task_owner: Staff | None = None) -> Staff | None:
    """这个组在这个群的负责人：单独绑的（如按任务表绑的中台运维）；没有就看群负责人、
    混合群这个组那条产品线的负责人，是这个组的人才算。rows：一次读好的负责人表（群列表用）。"""
    from app import knowledge_owners

    key = (channel, group_id, team.id)
    row = rows.team.get(key) if rows else session.get(GroupTeamOwner, key)
    if row is not None and row.owner.can_own:
        return row.owner
    candidates = [owner_of(session, channel, group_id, rows)]
    line = knowledge_owners.line_of_team(team)
    if line:
        key = (channel, group_id, line)
        line_row = rows.line.get(key) if rows else session.get(GroupLineOwner, key)
        candidates.append(line_row.owner if line_row else None)
    # 仅新钉钉群预绑定传入任务负责人。显式归属优先，组长仍为末位兜底。
    if task_owner is not None:
        candidates.append(task_owner)
    if team.ops_for_team_id:
        candidates.append(team.lead)
    return next((s for s in candidates if s is not None and s.can_own and s.team_id == team.id), None)


def _pick_for_team(session: Session, channel: Channel, group_id: str, team: Team) -> Staff | None:
    owner = team_owner(session, channel, group_id, team)
    return _pick_for_owner(session, owner) if owner else _pick_in_team(session, team)


def pick(session: Session, channel: Channel, group_id: str, *, teams: list[Team] | None = None) -> Staff | None:
    """单独选一人时先按发送号归属选，没有归组的号再看群负责人和产品线。"""
    if teams is None:
        teams = account_teams(session, channel, group_id)
    if teams:
        return _pick_for_team(session, channel, group_id, teams[0])
    owner = owner_of(session, channel, group_id)
    if owner is None:
        return _pick_without_owner(session, channel, group_id)
    return _pick_for_owner(session, owner)


def _pick_for_owner(session: Session, owner: Staff) -> Staff | None:
    """有负责人：他在线给他；不在线给同组在线、手上最少的人；同组都不在线还是给他（管理员、开发除外）。
    他那组早上留给负责人的时间（owner_hours，如 BI 10:00 前）不看在不在线，都给负责人。"""
    owner_takes = owner.role == Role.SUPPORT
    if owner_takes and (auth.is_online(owner) or owner_hours(owner.team)):
        return owner  # 早上还没到点，留给负责人等他上线
    # 下班时间数据中台：先给在线的值班人（12-18 泡泡 #74 魏璐璐：下班后会话挂在不在线的负责人名下）
    if duty := _duty(session, owner.team):
        return duty
    if owner.team_id:
        mates = list(session.scalars(
            select(Staff).where(Staff.team_id == owner.team_id, Staff.active.is_(True), Staff.id != owner.id,
                                Staff.role == Role.SUPPORT)
        ))
        online = [s for s in mates if auth.is_online(s)]
        if not online and (duty := _duty(session, owner.team, online_only=False)):
            return duty  # 组里都不在线：给值班的人，不留给不在线的负责人
        # 负责人是管理员时，同组都不在线也照样给同组的人（上线时提醒），不留给管理员
        pool = online or ([] if owner_takes else mates)
        if pool:
            return _least_busy(session, pool)
    return owner if owner_takes else None


def handler_rows(conv: Conversation | None) -> list[ConversationHandler]:
    """包括刚加进来、还没重新查过的处理人。时间相同时按成员编号排。"""
    return sorted(conv.handlers, key=lambda r: (send_queue._aware(r.assigned_at), r.staff_id)) if conv else []


def handlers(conv: Conversation | None) -> set[uuid.UUID]:
    return {r.staff_id for r in conv.handlers} if conv else set()


def primary_rows(conv: Conversation | None) -> list[ConversationHandler]:
    """负责某个组那一份的人，不含点名请来协助的。"""
    return [r for r in handler_rows(conv) if not r.assist]


def handler_for(conv: Conversation | None, staff_id: uuid.UUID) -> ConversationHandler | None:
    return next((r for r in conv.handlers if r.staff_id == staff_id), None) if conv else None


def add_handler(session: Session, conv: Conversation, staff: Staff, team_id: uuid.UUID | None,
                at: datetime | None = None, assist: bool = False) -> ConversationHandler:
    row = handler_for(conv, staff.id)
    if row is None:
        row = ConversationHandler(conversation_id=conv.id, staff_id=staff.id, staff=staff,
                                  team_id=team_id, assigned_at=at or _now(), assist=assist)
        conv.handlers.append(row)
        session.add(conv)
    elif row.assist and not assist:
        row.assist, row.team_id = False, team_id  # 协助的人被分到某个组那一份：从此按那一份算
    return row


def remove_handler(session: Session, conv: Conversation, staff_id: uuid.UUID) -> None:
    row = handler_for(conv, staff_id)
    if row is not None:
        conv.handlers.remove(row)  # 关系上配了移除时删行，同一次操作里也能马上看见还剩谁


def replace_handler(session: Session, conv: Conversation, old_staff_id: uuid.UUID,
                    new_staff: Staff) -> ConversationHandler:
    """把原来那一份转给同事，跨组转也不改这份归哪个组。"""
    old = handler_for(conv, old_staff_id)
    if old is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "要转走的人已经不在处理这个会话了")
    if new_staff.id in handlers(conv):
        raise HTTPException(status.HTTP_409_CONFLICT, f"{new_staff.name} 已经在处理这个会话了")
    remove_handler(session, conv, old_staff_id)
    return add_handler(session, conv, new_staff, old.team_id, assist=old.assist)  # 转走协助的那份，对方也是协助


def slot_team(session: Session, row: ConversationHandler) -> uuid.UUID | None:
    """这人负责哪个组那一份。没记组的用他现在的组；协助的人不负责哪一份。"""
    if row.assist:
        return None
    return row.team_id or row.staff.team_id


def _side_team(session: Session, team_id: uuid.UUID | None) -> uuid.UUID | None:
    """BI 运维也算 BI 组这边的人。"""
    team = session.get(Team, team_id) if team_id else None
    return (team.ops_for_team_id if team else None) or team_id


def covered_teams(session: Session, conv: Conversation) -> set[uuid.UUID]:
    covered = set()
    for row in conv.handlers:
        if team_id := slot_team(session, row):
            covered.add(team_id)
            covered.add(_side_team(session, team_id))
    return covered


def matching_handler(session: Session, conv: Conversation, team_id: uuid.UUID | None) -> ConversationHandler | None:
    """接手、转人时先找这个组负责的那一份，再找与它搭档的组。"""
    if not team_id:
        return None
    rows = handler_rows(conv)
    for row in rows:
        if slot_team(session, row) == team_id:
            return row
    side = _side_team(session, team_id)
    return next((r for r in rows if _side_team(session, slot_team(session, r)) == side), None)


def missing_teams(session: Session, conv: Conversation, recheck: float | None = None) -> list[Team]:
    """群里的发送号所属的组，哪些还没人负责，按群名里的产品线顺序排。"""
    teams = account_teams(session, conv.channel, conv.group_id, recheck)
    covered = covered_teams(session, conv)
    return [t for t in teams if t.id not in covered]


def _fill_teams(session: Session, conv: Conversation, teams: list[Team], skip_left: bool) -> int:
    added = 0
    for team in teams:
        if skip_left and str(team.id) in (conv.left_teams or []):
            continue
        if added and team.id in covered_teams(session, conv):
            continue  # 刚补上的运维也算它服务的组有人
        person = _pick_for_team(session, conv.channel, conv.group_id, team)
        row = handler_for(conv, person.id) if person else None
        if person is None or row is not None and not row.assist:
            continue
        add_handler(session, conv, person, team.id)
        session.flush()  # 下一个组挑手上最少的人时，要算上刚分的
        added += 1
    return added


def fill_missing(session: Session, conv: Conversation, skip_left: bool = False) -> int:
    """给群里每个还没人负责的组补一人，返回补了几人。"""
    return _fill_teams(session, conv, missing_teams(session, conv), skip_left)


def assign_new(session: Session, conv: Conversation, skip_left: bool = False) -> int:
    """还没人接的会话：按群里的号各组分人，没有归组的号就按群负责人分。"""
    if primary_rows(conv):
        return 0
    if conv.channel == Channel.DINGTALK:
        from app.channels.dingtalk.bound import assign_bound
        picked = assign_bound(session, conv, skip_left)
        if picked is not None:
            return picked
    teams = account_teams(session, conv.channel, conv.group_id)
    if teams:
        return _fill_teams(session, conv, teams, skip_left)
    if conv.channel == Channel.DINGTALK and owner_of(session, conv.channel, conv.group_id) is None:
        from app.ding_groups import first_assignment
        assignment = first_assignment(session, conv.group_id)
        if assignment is not None:
            team, task_owner = assignment
            if team is None or (skip_left and str(team.id) in (conv.left_teams or [])):
                return 0
            owner = team_owner(session, conv.channel, conv.group_id, team, task_owner=task_owner)
            person = _pick_for_owner(session, owner) if owner else _pick_in_team(session, team)
            if person is None:
                return 0
            add_handler(session, conv, person, team.id)
            session.flush()
            return 1
    person = pick(session, conv.channel, conv.group_id, teams=teams)
    if person is None:
        return 0
    add_handler(session, conv, person, person.team_id)
    session.flush()
    return 1


def leave(session: Session, conv: Conversation, staff: Staff) -> bool:
    """还有同事在处理时只结束自己这一份。最后一人或没在处理的管理员点结束，交给调用方结束整个会话。
    协助的人点结束只是自己退出；负责的人都结束了，协助的人跟着结束（交给调用方结束整个会话）。"""
    row = handler_for(conv, staff.id)
    if row is None or len(conv.handlers) == 1:
        return False
    if row.assist:
        remove_handler(session, conv, staff.id)
        return True
    if not any(not r.assist for r in conv.handlers if r is not row):
        return False
    team_id = _side_team(session, slot_team(session, row))
    remove_handler(session, conv, staff.id)
    if team_id and str(team_id) not in (conv.left_teams or []):
        conv.left_teams = [*(conv.left_teams or []), str(team_id)]
    return True


def _return_team(session: Session, conv: Conversation, team_id: uuid.UUID | None) -> None:
    """主动加入或被拉回来，这组以后可以正常补人。"""
    if conv.left_teams:
        side = _side_team(session, team_id)
        conv.left_teams = [t for t in conv.left_teams if t not in (str(team_id), str(side))] or None


# 关了工作台多久才算「不在了」：刚关掉、刷新一下的不换人
AWAY_GRACE = timedelta(minutes=10)


def _wall_clock() -> datetime:
    return auth._now()  # 测试里单独换掉，不影响在线判断用的时间


def owner_until(team: Team | None) -> clock_time | None:
    """这个组工作日早上几点前进来的留给负责人；没配的组（如数据中台）不分时间，返回 None。
    settings.routing_owner_until 按产品线写，如「bi=10:00」；运维组按它服务的组算（BI 运维算 bi）。"""
    from app import knowledge_owners

    if team is None:
        return None
    line = knowledge_owners.line_of_team(team.ops_for_team or team)
    for part in (settings.routing_owner_until or "").split(","):
        key, _, hhmm = part.partition("=")
        if line and key.strip() == line and hhmm.strip():
            return clock_time.fromisoformat(hhmm.strip())
    return None


def owner_hours(team: Team | None, at: datetime | None = None) -> bool:
    """现在是不是这个组「留给负责人」的时间：工作日早上 owner_until 之前（12-17 泡泡 #60，用户和王松定：
    BI 9:30 上班，10:00 前大家陆续到，进来的留给负责人；数据中台 8:30–10:00 有值班，不分时间）。
    这段时间负责人不在线也不分给先到的同事，已经在谁手上的也不转。晚上、周末节假日照常：不在就转。"""
    from app.tickets import worktime

    until = owner_until(team)
    if until is None:
        return False
    local = (at or _wall_clock()).astimezone(worktime.BEIJING)
    workday = worktime.is_workday(local.date(), settings.ticket_holidays, settings.ticket_workdays)
    return workday and local.time() < until


def away(staff: Staff) -> bool:
    """这人现在接不了客户的新消息：停用了、自己设了「离开」，或者超过 AWAY_GRACE 没打开工作台。"""
    if auth.is_online(staff):
        return False
    if not staff.active or staff.status != StaffStatus.ONLINE:
        return True
    seen = auth._aware(staff.last_seen)
    return seen is None or auth._now() - seen > AWAY_GRACE


def _handover_target(session: Session, conv: Conversation, row: ConversationHandler,
                     use_shared_roster: bool = False) -> tuple[Team, Staff] | None:
    team_id = slot_team(session, row)
    team = session.get(Team, team_id) if team_id else None
    if team is None or not away(row.staff) or owner_hours(team):
        return None
    taken = handlers(conv)
    if use_shared_roster:
        from app import duty_roster
        at = _wall_clock()
        if duty_roster.shift_of(team) is not None and duty_roster.off_hours(at):
            names = duty_roster.shared_names(session, team, at)
            if names is None:
                return None
            duty = _duty(session, team, exclude=taken, names_override=names)
        else:
            duty = None
    else:
        duty = _duty(session, team, exclude=taken)
    if duty:
        return team, duty  # 下班时间先交给在线的值班人
    mates = session.scalars(select(Staff).where(Staff.team_id == team.id, Staff.active.is_(True),
                                                Staff.role == Role.SUPPORT))
    online = [s for s in mates if s.id not in taken and auth.is_online(s)]
    return (team, _least_busy(session, online)) if online else None


def handover_rows(session: Session, conv: Conversation) -> list[ConversationHandler]:
    """客户又发了消息，负责某一份的人不在（away）、同组有人在线：要交出去的那几份。协助的人不算。"""
    return [r for r in primary_rows(conv) if _handover_target(session, conv, r)]


def handover_away(session: Session, conv: Conversation, *, ding_sent_at: datetime | None = None) -> int:
    """把不在的人那一份交给同组在线、手上最少的人（12-17 泡泡 #60 魏璐璐：会话昨晚补给她，
    今天 9:07 客户再发消息还挂在她名下，她 9:52 才上线）。同组都不在线就还留给原来的人。返回换了几份。"""
    moved = 0
    if ding_sent_at is None:
        rows = handover_rows(session, conv)
    elif ding_sent_at > send_queue._aware(conv.opened_at):
        rows = [row for row in primary_rows(conv) if ding_sent_at > send_queue._aware(row.assigned_at)]
    else:
        rows = []
    for row in rows:
        target = _handover_target(session, conv, row, use_shared_roster=ding_sent_at is not None)
        if target is None:
            continue
        team, person = target
        _join(session, conv, person, team, None, "away_switch", previous=row)
        session.flush()  # 下一份挑手上最少的人时，要算上刚交出去的
        moved += 1
    return moved


def open_conversation(session: Session, channel: Channel, group_id: str, at: datetime | None = None,
                      handover: bool = False) -> Conversation:
    """客户发来要处理的消息：没有进行中的会话就开一个、各组分人；有就照常补人，之前点过结束的组也补。

    handover：刚收到的新消息（不是补数据、重放），负责的人不在就交给同组在线的人。"""
    conv = current(session, channel, group_id, refresh=True)
    if conv is not None:
        # 先不加锁看要不要动（查群成员名单可能要等企业微信）；要动再锁住重看，改完马上提交放掉行锁（AI 判分工也要锁它）
        if conv.left_teams is None and not missing_teams(session, conv) and not (
                handover and handover_rows(session, conv)):
            return conv
        conv = current(session, channel, group_id, lock=True)
        if conv is not None:
            if handover:
                handover_away(session, conv)
            conv.left_teams = None
            fill_missing(session, conv)
            session.commit()
            return conv
    conv = Conversation(channel=channel, group_id=group_id, opened_at=at or _now())
    session.add(conv)
    try:
        session.flush()
    except IntegrityError:
        # 同一个群同时来了两条消息，另一边已经开了会话。
        session.rollback()
        existing = current(session, channel, group_id, lock=True)
        if existing is None:
            raise
        return existing
    assign_new(session, conv)
    session.commit()
    return conv


class Busy(Exception):
    """自己这边已经有人在处理。"""

    def __init__(self, person: Staff):
        super().__init__(f"{person.name} 正在处理这个群，请他转给你")


def start(session: Session, staff: Staff, channel: Channel, group_id: str) -> Conversation:
    """主动发起或加入还没人处理的那一边。和发送任务一起提交，发不出去就一起撤销。"""
    conv = current(session, channel, group_id, lock=True)
    if conv is None:
        conv = Conversation(channel=channel, group_id=group_id, opened_at=_now(), started_by=staff.name)
        try:
            with session.begin_nested():
                session.add(conv)
        except IntegrityError:
            conv = current(session, channel, group_id, lock=True)
            if conv is None:
                raise
    if staff.id in handlers(conv):
        return conv
    if not conv.handlers:
        add_handler(session, conv, staff, staff.team_id)
        _return_team(session, conv, staff.team_id)
        return conv
    teams, pair = handler_options(session, channel, group_id)
    side = side_of(staff, pair)
    team = next((t for t in teams if t.id == staff.team_id), None)
    if team and (team.id not in covered_teams(session, conv)
                 or side and all(row_side(session, r, pair) != side for r in conv.handlers)):
        _join(session, conv, staff, team, side, "invite", by=staff)
        return conv
    previous = matching_handler(session, conv, staff.team_id) or (primary_rows(conv) or handler_rows(conv))[0]
    raise Busy(previous.staff)


class NoConversation(Exception):
    """群里没有进行中的会话：直接发起就行，不用接。"""


def take_over(session: Session, staff: Staff, channel: Channel, group_id: str) -> Staff | None:
    """先接自己组的那一份。自己的组还缺人就直接加入，其他情况接最早那一份。"""
    conv = current(session, channel, group_id, lock=True)
    if conv is None:
        raise NoConversation("这个群现在没有进行中的会话，直接发起就行")
    if staff.id in handlers(conv):
        return None
    row = matching_handler(session, conv, staff.team_id)
    if row is None:
        if not conv.handlers or any(t.id == staff.team_id for t in missing_teams(session, conv)):
            add_handler(session, conv, staff, staff.team_id)
            _return_team(session, conv, staff.team_id)
            return None
        row = (primary_rows(conv) or handler_rows(conv))[0]
    previous = row.staff
    new = replace_handler(session, conv, row.staff_id, staff)
    slot = slot_team(session, new)
    if staff.team_id and slot and slot != staff.team_id and _side_team(session, slot) == _side_team(session, staff.team_id):
        # BI 组的人从 BI 运维手里接（或反过来）：按自己这边那一份接。原来照搬对方那一份，
        # 技术支持被记成运维，又被提醒去补运维那边（12-17 泡泡 #69 姜瑜接胡耀民那份）
        new.team_id = staff.team_id
        _return_team(session, conv, staff.team_id)
    session.add(ConversationTakeover(conversation_id=conv.id, channel=channel, group_id=group_id, by_id=staff.id,
                                     by_name=staff.name, from_id=previous.id, from_name=previous.name,
                                     at=new.assigned_at))
    return previous


def taken_from(session: Session, staff: Staff, channel: Channel, group_id: str) -> ConversationTakeover | None:
    """这个群进行中的会话是不是从这个人手里接走的（他再看这个群时告诉他被谁接走了）。"""
    conv = current(session, channel, group_id)
    if conv is None or staff.id in handlers(conv):
        return None
    return session.scalar(select(ConversationTakeover).where(
        ConversationTakeover.conversation_id == conv.id, ConversationTakeover.from_id == staff.id)
        .order_by(ConversationTakeover.at.desc()).limit(1))


def has_pending(session: Session, conv: Conversation) -> bool:
    """会话里还有客户消息等回复（AI 建议待处理、生成中、生成失败）。"""
    return session.scalar(select(Suggestion.id).join(Message, Message.id == Suggestion.message_id).where(
        Message.channel == conv.channel, Message.group_id == conv.group_id, Message.sent_at >= conv.opened_at,
        Suggestion.status.in_(OPEN_SUGGESTION)).limit(1)) is not None


def handover_waiting(session: Session) -> int:
    """处理人不在、会话里还有客户消息没回、同组有人在线：交给在线的人（泡泡 #60：昨晚 18:48 那句一直挂在
    没上线的人名下，今早同组有人上线了也没人看到）。返回换了人的会话数。"""
    from app import rowlock

    rows = session.execute(select(ConversationHandler.conversation_id, Staff).join(Staff).join(Conversation).where(
        Conversation.ended_at.is_(None), ConversationHandler.assist.is_(False))).all()
    gone = {staff.id for _, staff in rows if away(staff)}
    if not gone:
        return 0
    online_teams = {s.team_id for s in session.scalars(select(Staff).where(
        Staff.active.is_(True), Staff.role == Role.SUPPORT, Staff.team_id.is_not(None))) if auth.is_online(s)}
    if not online_teams:
        return 0
    ids = {conv_id for conv_id, staff in rows if staff.id in gone}
    session.commit()
    moved = 0
    for conv in rowlock.lock_rows(session, Conversation, select(Conversation.id).where(
            Conversation.id.in_(ids), Conversation.ended_at.is_(None))):
        if has_pending(session, conv) and handover_away(session, conv):
            moved += 1
    session.commit()
    return moved


def assign_waiting(session: Session) -> int:
    """给没分出去的会话分人，给缺人的组补人，把不在的人手上有客户等着的那一份交给同组在线的人。
    返回这次分了人的会话数。

    补人只补还有客户消息等回复的会话：都回完了的老会话不补，等客户再发消息（open_conversation）时再补
    （12-16 小帆接入后，中台组当时唯一在线的人被补进 51 个老会话）。"""
    from app import reach, rowlock

    moved = handover_waiting(session)
    waiting = select(Conversation.id).where(Conversation.ended_at.is_(None), ~Conversation.handlers.any())
    for conv in rowlock.lock_rows(session, Conversation, waiting):
        if not reach.unreachable(session, conv.channel, conv.group_id) and assign_new(session, conv, skip_left=True):
            moved += 1
    session.commit()

    takers = set(session.scalars(select(SendAgent.team_id).where(
        SendAgent.takes_groups.is_(True), SendAgent.team_id.is_not(None))))
    if not takers:
        return moved
    # 查群成员名单可能要等企业微信，先不加锁。每个接群的组都有人了、或没有等回复的消息就不用查；
    # 只锁缺人的会话（按编号锁，不顺着条件锁到别的群），再核对有没有人接过或点了结束。
    assigned = select(Conversation).where(Conversation.ended_at.is_(None), Conversation.handlers.any())
    ids = [c.id for c in session.scalars(assigned)
           if not takers <= covered_teams(session, c) and has_pending(session, c)
           and any(str(t.id) not in (c.left_teams or []) for t in missing_teams(session, c, CO_RECHECK))]
    session.commit()
    if not ids:
        return moved
    for conv in rowlock.lock_rows(session, Conversation, select(Conversation.id).where(
            Conversation.id.in_(ids), Conversation.ended_at.is_(None))):
        if fill_missing(session, conv, skip_left=True):
            moved += 1
    session.commit()
    return moved


def backfill(session: Session) -> int:
    """还有待处理的消息、却没有进行中会话的群（如分流上线前就在待处理里的），补开会话。"""
    pending = select(Message.channel, Message.group_id, func.min(Message.sent_at)).join(
        Suggestion, Suggestion.message_id == Message.id
    ).where(Suggestion.status.in_(OPEN_SUGGESTION)).group_by(Message.channel, Message.group_id)
    groups: dict[GroupKey, datetime | None] = {(c, g): at for c, g, at in session.execute(pending)}
    for c, g in session.execute(
        select(SendTask.channel, SendTask.group_id).where(
            SendTask.replaced_by.is_(None), SendTask.status.in_(send_queue.NEEDS_ACTION))
    ):
        groups.setdefault((c, g), None)
    from app import reach

    opened = 0
    for (c, g), at in groups.items():
        if current(session, c, g) is None and not reach.unreachable(session, c, g):
            open_conversation(session, c, g, at)
            opened += 1
    return opened


# ---------- 可见范围 ----------


def visible(session: Session, staff: Staff) -> set[GroupKey] | None:
    """这个人能看的群；管理员返回 None 表示全部。"""
    if staff.role == Role.ADMIN:
        return None
    owned = list(session.execute(select(GroupOwner.channel, GroupOwner.group_id).where(GroupOwner.owner_id == staff.id)))
    team = session.get(Team, staff.team_id) if staff.team_id else None
    if team and team.ops_for_team_id:
        owned += list(session.execute(select(GroupOwner.channel, GroupOwner.group_id)
            .join(Staff, GroupOwner.owner_id == Staff.id).where(Staff.team_id == team.ops_for_team_id)))
    # 混合群里某条产品线的负责人（审核那条线的知识时要能回到会话看上下文）
    owned += list(session.execute(
        select(GroupLineOwner.channel, GroupLineOwner.group_id).where(GroupLineOwner.owner_id == staff.id)))
    # 某个组在群里的负责人（如按任务表绑的中台运维）
    owned += list(session.execute(
        select(GroupTeamOwner.channel, GroupTeamOwner.group_id).where(GroupTeamOwner.owner_id == staff.id)))
    # 泡泡负责人：泡泡的群和单聊都能看
    if session.scalar(select(Team.id).where(Team.popo_owner_id == staff.id).limit(1)):
        owned += list(session.execute(select(Conversation.channel, Conversation.group_id)
                                      .where(Conversation.channel == Channel.POPO).distinct()))
    handling = session.execute(
        select(Conversation.channel, Conversation.group_id)
        .join(ConversationHandler, ConversationHandler.conversation_id == Conversation.id)
        .where(ConversationHandler.staff_id == staff.id, Conversation.ended_at.is_(None))
    )
    return {(c, g) for c, g in owned} | {(c, g) for c, g in handling}


def ensure_access(session: Session, staff: Staff, channel: Channel, group_id: str) -> None:
    keys = visible(session, staff)
    if keys is not None and (channel, group_id) not in keys:
        took = taken_from(session, staff, channel, group_id)
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"这个群已被{took.by_name}接走" if took else "这个群没有分给你")


def can_reassign(session: Session, staff: Staff, channel: Channel, group_id: str, conv: Conversation) -> bool:
    """管理员、群负责人和正在处理的人都可以转给同事。"""
    if staff.role == Role.ADMIN or staff.id in handlers(conv):
        return True
    owner = owner_of(session, channel, group_id)
    return owner is not None and owner.id == staff.id


def release_handler(session: Session, conv: Conversation, staff: Staff) -> None:
    """交出这一份，不算自己点结束。别的组已经点了结束的，仍等客户再发消息。"""
    remove_handler(session, conv, staff.id)
    session.flush()
    if not handlers(conv):
        assign_new(session, conv, skip_left=True)
    elif has_pending(session, conv):
        fill_missing(session, conv, skip_left=True)


def release(session: Session, staff: Staff) -> int:
    """停用、改成管理员或开发时，交出手上的进行中会话和工单。由调用方提交。"""
    from app import rowlock
    from app.tickets.service import release_assigned

    convs = rowlock.lock_rows(session, Conversation, select(Conversation.id).where(
        Conversation.ended_at.is_(None), Conversation.handlers.any(ConversationHandler.staff_id == staff.id)))
    for conv in convs:
        release_handler(session, conv, staff)
    release_assigned(session, staff)
    return len(convs)


def message_scope(staff_keys: set[GroupKey] | None):
    """把可见范围变成查询条件（用在按消息查的地方）。"""
    if staff_keys is None:
        return None
    if not staff_keys:
        return Message.id.is_(None)  # 一个都看不到
    return or_(*[(Message.channel == c) & (Message.group_id == g) for c, g in staff_keys])


@dataclass
class DutyPair:
    support: Team
    ops: Team


def team_sides(session: Session) -> dict[uuid.UUID, str]:
    """配了运维搭档的组各算哪一边：{组 id: "support" | "ops"}。一个都没配就是空的。

    一次查完，用来在列表、提醒这些按人判断的地方免掉逐群查发送号（那会查企业微信成员名单）。
    """
    sides: dict[uuid.UUID, str] = {}
    for ops in session.scalars(select(Team).where(Team.ops_for_team_id.is_not(None)).order_by(Team.name)):
        sides.setdefault(ops.ops_for_team_id, "support")
        sides[ops.id] = "ops"
    return sides


def _duty_pair(session: Session, channel: Channel, group_id: str, teams: list[Team]) -> DutyPair | None:
    from app.channels.wecom import single

    if not teams or (channel == Channel.WECOM and single.parse(group_id)):
        return None
    partners = {t.ops_for_team_id: t for t in session.scalars(
        select(Team).where(Team.ops_for_team_id.in_([t.id for t in teams])))}
    return next((DutyPair(t, partners[t.id]) for t in teams if t.id in partners), None)


def duty_pair(session: Session, channel: Channel, group_id: str, network: bool = True) -> DutyPair | None:
    """群里的发送号归的组配了运维搭档，就分技术支持和运维。打开群时只看缓存的成员名单。"""
    if not session.scalar(select(Team.id).where(Team.ops_for_team_id.is_not(None)).limit(1)):
        return None
    return _duty_pair(session, channel, group_id, account_teams(session, channel, group_id, network=network))


def handler_options(session: Session, channel: Channel, group_id: str,
                    network: bool = True) -> tuple[list[Team], DutyPair | None]:
    """群的归属和分工共用一次成员名单查询。"""
    teams = account_teams(session, channel, group_id, network=network)
    pair = _duty_pair(session, channel, group_id, teams)
    if pair and pair.ops not in teams:
        teams.append(pair.ops)
    return teams, pair


def handler_teams(session: Session, channel: Channel, group_id: str, network: bool = True) -> list[Team]:
    """这个群能拉来一起处理的组，包含技术支持组的运维搭档。"""
    return handler_options(session, channel, group_id, network)[0]


def _team_side(team_id: uuid.UUID | None, pair: DutyPair | None) -> str | None:
    if pair and team_id == pair.support.id:
        return "support"
    if pair and team_id == pair.ops.id:
        return "ops"
    return None


def side_of(staff: Staff | None, pair: DutyPair | None) -> str | None:
    return _team_side(staff.team_id, pair) if staff else None


def row_side(session: Session, row: ConversationHandler, pair: DutyPair | None) -> str | None:
    """按接手的那一份判断分工，跨组帮忙时也一样。"""
    return _team_side(slot_team(session, row), pair)


def pick_side(session: Session, conv: Conversation, side: str, pair: DutyPair) -> Staff | None:
    return _pick_for_team(session, conv.channel, conv.group_id, pair.support if side == "support" else pair.ops)


def _join(session: Session, conv: Conversation, staff: Staff, team: Team, side: str | None, kind: str,
          by: Staff | None = None, reason: str | None = None,
          previous: ConversationHandler | None = None) -> ConversationJoin:
    if previous is not None:
        row = replace_handler(session, conv, previous.staff_id, staff)
        row.team_id, row.assist = team.id, False  # AI 把新问题交给运维，负责的组也跟着换
    else:
        row = add_handler(session, conv, staff, team.id)
    _return_team(session, conv, team.id)
    record = ConversationJoin(conversation_id=conv.id, channel=conv.channel, group_id=conv.group_id,
                              staff_id=staff.id, staff_name=staff.name, by_id=by.id if by else None,
                              by_name=by.name if by else None, kind=kind, side=side or "team",
                              team_name=None if side else team.name, from_name=previous.staff.name if previous else None,
                              reason=reason, at=row.assigned_at)
    session.add(record)
    return record


def _fresh(session: Session, conv: Conversation, messages: list[Message]) -> bool:
    """刚为这一轮开了会话，没人接手、拉人或发过消息。"""
    first = min(send_queue._aware(m.sent_at) for m in messages)
    return (not conv.started_by and send_queue._aware(conv.opened_at) >= first - timedelta(seconds=2)
            and not session.scalar(select(ConversationTakeover.id).where(
                ConversationTakeover.conversation_id == conv.id).limit(1))
            and not session.scalar(select(ConversationJoin.id).where(ConversationJoin.conversation_id == conv.id).limit(1))
            and not session.scalar(select(SendTask.id).where(SendTask.channel == conv.channel,
                SendTask.group_id == conv.group_id, SendTask.created_at >= conv.opened_at).limit(1)))


def apply_duty(session: Session, conv: Conversation, sug: Suggestion, duty: str, reason: str,
               round_messages: list[Message] | None = None) -> list[ConversationJoin]:
    pair = duty_pair(session, conv.channel, conv.group_id)
    if not pair or duty == "none":
        return []
    result = []
    for side in (["support", "ops"] if duty == "both" else [duty]):
        rows = handler_rows(conv)
        if any(row_side(session, r, pair) == side for r in rows):
            continue
        staff = pick_side(session, conv, side, pair)
        if not staff or staff.id in handlers(conv):
            continue
        team = pair.support if side == "support" else pair.ops
        previous = None
        if duty == "ops":
            support = next((r for r in rows if row_side(session, r, pair) == "support"), None)
            if support and _fresh(session, conv, round_messages or [session.get(Message, sug.message_id)]):
                previous = support
        result.append(_join(session, conv, staff, team, side, "ai_switch" if previous else "ai_add",
                            reason=reason, previous=previous))
    return result


def invite(session: Session, staff: Staff, channel: Channel, group_id: str, team_id: uuid.UUID | None = None,
           side: str | None = None, target_id: uuid.UUID | None = None) -> Staff:
    if (team_id is None) == (side is None):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "请选择一个组或一种分工")
    if side:
        pair = duty_pair(session, channel, group_id)
        if not pair:
            raise HTTPException(status.HTTP_409_CONFLICT, "这个群不分技术支持和运维")
        team = pair.support if side == "support" else pair.ops
    else:
        team = next((t for t in handler_teams(session, channel, group_id) if t.id == team_id), None)
        if not team:
            raise HTTPException(status.HTTP_409_CONFLICT, "这个组不负责这个群")
    conv = current(session, channel, group_id, lock=True)
    if not conv:
        raise HTTPException(status.HTTP_409_CONFLICT, "这个群现在没有进行中的会话")
    joining_self = target_id == staff.id and staff.team_id == team.id
    if not joining_self and not can_reassign(session, staff, channel, group_id, conv):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "无权邀请处理人")
    for row in handler_rows(conv):
        if slot_team(session, row) == team.id:
            raise HTTPException(status.HTTP_409_CONFLICT, f"{row.staff.name} 已经在处理 {team.name} 这边了")
    if target_id:
        target = session.get(Staff, target_id)
        if not target or not target.active or target.team_id != team.id:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "指定成员不在对应组或已离职")
        auth.not_developer(target)
    else:
        target = _pick_for_team(session, channel, group_id, team)
    if not target:
        raise HTTPException(status.HTTP_409_CONFLICT, f"{team.name}还没有人能接")
    row = handler_for(conv, target.id)
    if row is not None and not row.assist:  # 协助的人可以被拉成这个组那一份
        raise HTTPException(status.HTTP_409_CONFLICT, f"{target.name} 已经在处理这个会话了")
    _join(session, conv, target, team, side, "invite", by=staff)
    return target


def assist(session: Session, staff: Staff, channel: Channel, group_id: str, target_id: uuid.UUID) -> Staff:
    """点名请任一同事协助（泡泡 #57 王博，像七鱼的申请协助）：自己照常处理，对方进来一起看、能帮着回；
    不占哪个组的那一份，不影响按组分人；对方点结束只是自己退出。"""
    conv = current(session, channel, group_id, lock=True)
    if not conv:
        raise HTTPException(status.HTTP_409_CONFLICT, "这个群现在没有进行中的会话")
    if not can_reassign(session, staff, channel, group_id, conv):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "接了这个会话才能请同事协助")
    target = session.get(Staff, target_id)
    if not target or not target.active:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "这位同事已停用")
    if target.id == staff.id:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "不能请自己协助")
    auth.not_developer(target)
    if target.role == Role.ADMIN:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "管理员不接会话，本来就能看所有群")
    if target.id in handlers(conv):
        raise HTTPException(status.HTTP_409_CONFLICT, f"{target.name} 已经在处理这个会话了")
    row = add_handler(session, conv, target, None, assist=True)
    session.add(ConversationJoin(conversation_id=conv.id, channel=conv.channel, group_id=conv.group_id,
                                 staff_id=target.id, staff_name=target.name, by_id=staff.id, by_name=staff.name,
                                 kind="assist", side="team", at=row.assigned_at))
    return target


def route_popo_suggestion(session: Session, conv: Conversation, sug: Suggestion) -> bool:
    """泡泡单聊第一条建议按产品线改分；已处理或无人在线时保留原处理人。
    设了泡泡负责人时只改分给那条线的泡泡负责人，那条线没设就留给原来的人（内部问题统一由泡泡负责人处理）。"""
    from app import knowledge_owners
    from app.channels.popo.ids import is_p2p
    from app.models import SuggestionStatus
    if conv.channel != Channel.POPO or not is_p2p(conv.group_id) or conv.ended_at:
        return False
    earlier = session.scalar(select(Suggestion.id).join(Message, Suggestion.message_id == Message.id).where(
        Message.channel == conv.channel, Message.group_id == conv.group_id, Message.sent_at >= conv.opened_at,
        Suggestion.id != sug.id, Suggestion.status.in_([SuggestionStatus.READY, SuggestionStatus.ADOPTED,
          SuggestionStatus.EDITED, SuggestionStatus.DISMISSED, SuggestionStatus.ANSWERED])).limit(1))
    if earlier:
        return False
    line = knowledge_owners.line_of_products(sug.products)
    rows = handler_rows(conv)
    if not line or any(knowledge_owners.line_of_team(session.get(Team, slot_team(session, r))) == line for r in rows):
        return False
    for row in rows:
        tasks = session.scalars(select(SendTask).where(SendTask.channel == conv.channel,
            SendTask.group_id == conv.group_id, SendTask.created_at >= conv.opened_at,
            SendTask.created_by == row.staff.name))
        sent = any(task.status == send_queue.S.SENT or task.external_ids for task in tasks)
        direct = session.scalar(select(Message.id).where(Message.channel == conv.channel,
            Message.group_id == conv.group_id, Message.sent_at >= conv.opened_at,
            func.lower(Message.sender_id) == (row.staff.email or '').lower()).limit(1)) if row.staff.email else None
        if sent or direct:
            return False
    if _popo_owners(session):
        # 设了泡泡负责人：那条线也设了就交给他（不在线给他同组在线的人）；没设就留在原来的人手上
        team = next((t for t in _popo_owners(session) if knowledge_owners.line_of_team(t) == line), None)
        target = _pick_for_owner(session, team.popo_owner) if team else None
        if target is None or target.id in handlers(conv):
            return False
    else:
        teams = [t for t in session.scalars(select(Team)) if knowledge_owners.line_of_team(t) == line]
        candidates = [member for team in teams if (member := _pick_in_team(session, team))]
        if not candidates:
            return False
        target = _least_busy(session, candidates)
    team = session.get(Team, target.team_id)
    _join(session, conv, target, team, 'support', 'ai_switch', previous=rows[0] if rows else None,
          reason=f'问题属于{team.name}' + ('' if team.name.endswith('组') else '组'))
    return True
