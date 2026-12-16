"""知识库按群分给负责人：候选知识、待补知识从哪个群来，就归负责这个群的人看；管理员看全部。

候选知识谁审（12-16 用户定，泡泡 #38 姜瑜）：谁回复谁审，审核时可以「转给别人审」；
回复的人不是在用的技术支持（管理员、开发、离职、旧纠错卡没有回复人）时，照旧给来源群的负责人。

混合群（群名或指定的产品里既有有数/知数、又有数据中台）可以按产品线分别设负责人：
有数、知数的问题归 BI 负责人，数据中台的归中台负责人；通用的、或那条线没设负责人的，归群负责人。
"""

import uuid
from collections import Counter
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai import products
from app.models import (Channel, GroupLineOwner, GroupName, GroupOwner, GroupProduct, Message, Role, Staff, Suggestion,
                        Team)

LINES = ("bi", "ed")
LINE_LABELS = {"bi": "BI", "ed": "中台"}
GroupKey = tuple[Channel, str]


def line_of_branch(branch: str | None) -> str | None:
    """知识的适用分支 → 产品线：有数、知数归 BI，数据中台归中台，通用不分。"""
    if branch in ("有数", "知数"):
        return "bi"
    if branch == "数据中台":
        return "ed"
    return None


def line_of_products(codes: list[str] | None) -> str | None:
    """建议查的产品 → 产品线；几条线都查或不确定时不分。"""
    lines = {"ed" if c == "ed" else "bi" for c in codes or [] if c in ("bi", "zs", "ed")}
    return lines.pop() if len(lines) == 1 else None


def line_of_team(team: Team | None) -> str | None:
    """技术支持组对应的产品线。运维组（如「中台运维组」）不按产品线接群，返回 None。"""
    name = team.name if team else ""
    if "运维" in name:
        return None
    if "中台" in name:
        return "ed"
    if any(k in name.upper() for k in ("BI", "有数", "知数")):
        return "bi"
    return None


def is_mixed(codes: list[str]) -> bool:
    return bool({"bi", "zs"} & set(codes)) and "ed" in codes


def group_codes(session: Session, channel: Channel, group_id: str, group_name: str | None) -> list[str]:
    row = session.get(GroupProduct, (channel, group_id))
    if row is not None and products.normalize(row.products):
        return products.normalize(row.products)
    from app.channels.popo.ids import is_p2p
    if channel == Channel.POPO and is_p2p(group_id):
        return []  # 对方姓名不是群名，不能据此推断产品线
    from app.channels.wecom import single
    if channel == Channel.WECOM and (ids := single.parse(group_id)):
        from app.models import SendAgent
        agent = session.scalar(select(SendAgent).where(SendAgent.account_id == ids[0]).limit(1))
        team = session.get(Team, agent.team_id) if agent and agent.team_id else None
        if team and '中台' in team.name:
            return ['ed']
        return ['bi'] if line_of_team(team) == 'bi' else []
    return products.by_name(group_name)


@dataclass
class Owners:
    """各群的负责人，一次读出来，按条判断时不再查库。"""

    group: dict[GroupKey, Staff]
    line: dict[tuple[Channel, str, str], Staff]
    # 在用的成员（按编号）、在用技术支持（按名字，重名的不算）：定候选知识谁审
    people: dict[uuid.UUID, Staff] = field(default_factory=dict)
    supports: dict[str, Staff] = field(default_factory=dict)

    @classmethod
    def load(cls, session: Session) -> "Owners":
        group = {(o.channel, o.group_id): o.owner for o in session.scalars(select(GroupOwner)) if o.owner.can_own}
        line = {(o.channel, o.group_id, o.line): o.owner for o in session.scalars(select(GroupLineOwner))
                if o.owner.can_own}
        people = {s.id: s for s in session.scalars(select(Staff)) if s.can_own}
        names = Counter(s.name for s in people.values())
        supports = {s.name: s for s in people.values() if s.role == Role.SUPPORT and names[s.name] == 1}
        return cls(group, line, people, supports)

    def responsible(self, channel: Channel | None, group_id: str | None, line: str | None) -> Staff | None:
        if channel is None or group_id is None:
            return None
        if line and (channel, group_id, line) in self.line:
            return self.line[(channel, group_id, line)]
        return self.group.get((channel, group_id))

    def reviewer(self, assigned_id: uuid.UUID | None, author: str | None, group_owner: Staff | None) -> Staff | None:
        """候选知识谁审：转给了谁就是谁；否则回复的人（在用的技术支持）；都不是就给来源群的负责人。"""
        if assigned_id is not None and assigned_id in self.people:
            return self.people[assigned_id]
        if author and author in self.supports:
            return self.supports[author]
        return group_owner

    def groups_of(self, staff_id: uuid.UUID) -> set[GroupKey]:
        """这个人负责的群（群负责人或某条产品线的负责人）。"""
        return {k for k, s in self.group.items() if s.id == staff_id} | {
            (c, g) for (c, g, _), s in self.line.items() if s.id == staff_id}


def can_see(staff: Staff, responsible: Staff | None, author: str | None, group_owner: Staff | None = None) -> bool:
    """管理员看全部；其他人看分给自己的、自己回复的，和自己负责的群里来的。"""
    return staff.role == Role.ADMIN or any(s is not None and s.id == staff.id for s in (responsible, group_owner)) or (
        author is not None and author == staff.name)


def can_review(staff: Staff, responsible: Staff | None) -> bool:
    """审核：分给谁谁审；管理员都能审。"""
    return staff.role == Role.ADMIN or (responsible is not None and responsible.id == staff.id)


def is_mine(staff: Staff, responsible: Staff | None) -> bool:
    """算进「等我审核」：分给我的；管理员另外算没人负责的。"""
    if responsible is not None:
        return responsible.id == staff.id
    return staff.role == Role.ADMIN


# ---------- 混合群的产品线负责人：按现有数据推断 ----------


def _group_name(session: Session, channel: Channel, group_id: str) -> str | None:
    named = session.get(GroupName, (channel, group_id))
    if named is not None and named.name:
        return named.name
    return session.scalar(select(Message.group_name).where(
        Message.channel == channel, Message.group_id == group_id, Message.group_name.is_not(None),
        Message.group_name != "").order_by(Message.sent_at.desc()).limit(1))


def infer(session: Session, apply: bool = False) -> list[dict]:
    """给还没设产品线负责人的混合群推断：群负责人所在组那条线就是他；另一条线取这个群里回复最多的、那个组的同事。

    返回每个混合群的推断结果；apply=True 时把推断出来的写进库（已设的不动）。"""
    staff_by_name = {s.name: s for s in session.scalars(select(Staff).where(Staff.active.is_(True),
                                                                           Staff.role != Role.DEVELOPER))}
    owners = Owners.load(session)
    keys = session.execute(select(Message.channel, Message.group_id).where(Message.is_external_group)
                           .group_by(Message.channel, Message.group_id)).all()
    out = []
    for channel, group_id in keys:
        name = _group_name(session, channel, group_id)
        if name and ("非真实群" in name or name.startswith("【模拟】")):
            continue
        if not is_mixed(group_codes(session, channel, group_id, name)):
            continue
        owner = owners.group.get((channel, group_id))
        replied = Counter(n for n in session.scalars(
            select(Suggestion.handled_by).join(Message, Message.id == Suggestion.message_id)
            .where(Message.channel == channel, Message.group_id == group_id, Suggestion.handled_by.is_not(None))))
        row = {"channel": channel.value, "group_id": group_id, "group_name": name,
               "owner": owner.name if owner else None}
        for line in LINES:
            existing = owners.line.get((channel, group_id, line))
            if existing is not None:
                row[line], row[f"{line}_basis"] = existing.name, "已设置"
                continue
            pick, basis = None, None
            if owner is not None and line_of_team(owner.team) == line:
                pick, basis = owner, "群负责人就在这个组"
            else:
                for n, count in replied.most_common():
                    s = staff_by_name.get(n)
                    if s is not None and line_of_team(s.team) == line:
                        pick, basis = s, f"在这个群回复最多的{LINE_LABELS[line]}组同事（{count} 次）"
                        break
            row[line], row[f"{line}_basis"] = (pick.name if pick else None), basis
            if apply and pick is not None:
                session.add(GroupLineOwner(channel=channel, group_id=group_id, line=line, owner_id=pick.id,
                                           updated_by="按现有数据推断"))
        out.append(row)
    if apply:
        session.commit()
    return out


# ---------- 按运维任务表填负责人 ----------

TASK_TEAM_LINE = {"bi": "bi", "platform": "ed"}  # 任务表 product 分组 → 产品线（数开平台、NDH 是中台）
TASK_BASIS = "按任务表"
_FIRST_LINE_WORDS = (("ed", ("BD", "中台", "平台", "NDH", "数开")), ("bi", ("BI", "有数", "知数", "指标")))


def _first_line(name: str | None) -> str | None:
    """群名里先出现的是哪条线（如「BD&BI」→ 中台），混合群的群负责人取这条线的人。"""
    text = (name or "").upper()
    hits = [(text.find(w), line) for line, words in _FIRST_LINE_WORDS for w in words if w in text]
    return min(hits)[1] if hits else None


def from_tasks(session: Session, assignments: list[dict], group_customers: dict[str, set[str]],
               apply: bool = False, only: set[GroupKey] | None = None) -> list[dict]:
    """按运维任务表（进行中的技术支持任务：客户 × 产品 → 负责人）给群补负责人。

    群对哪家客户：客户档案里对上的客户，加上任务表群对照里这个群的客户名。
    - 没设群负责人的群：单线群取那条线的人；混合群取群名里先出现的那条线的人。
    - 混合群没设的 BI / 中台负责人：取这家客户那条线的人。
    一条线有几位不同的人时不填，列出来让人选；任务表里的人不是工作台成员也不填。
    已经有人手动设好的不动；之前「按现有数据推断」填的，任务表有明确的人就换成任务表的。"""
    from app.models import CustomerGroupLink

    staff_by_name = {s.name: s for s in session.scalars(select(Staff).where(Staff.active.is_(True),
                                                                           Staff.role != Role.DEVELOPER))}
    by_customer: dict[str, dict[str, set[str]]] = {}
    for a in assignments:
        line = TASK_TEAM_LINE.get(a.get("team"))
        if line:
            by_customer.setdefault(a["customer"], {}).setdefault(line, set()).add(a["owner"])
    keys = session.execute(select(Message.channel, Message.group_id).where(Message.is_external_group)
                           .group_by(Message.channel, Message.group_id)).all()
    if only is not None:
        keys = list(only)
    out = []
    for channel, group_id in keys:
        name = _group_name(session, channel, group_id)
        if name and ("非真实群" in name or name.startswith("【模拟】")):
            continue
        codes = group_codes(session, channel, group_id, name)
        mixed = is_mixed(codes)
        owner_row = session.get(GroupOwner, (channel, group_id))
        line_rows = {line: session.get(GroupLineOwner, (channel, group_id, line)) for line in LINES}
        if owner_row is not None and owner_row.owner.active and (not mixed or all(
                r is not None and r.updated_by != "按现有数据推断" for r in line_rows.values())):
            continue  # 都设好了
        link = session.get(CustomerGroupLink, (channel, group_id))
        customers = ({link.customer} if link is not None and link.customer else set()) | group_customers.get(group_id, set())
        row = {"channel": channel.value, "group_id": group_id, "group_name": name, "mixed": mixed,
               "customers": sorted(customers), "owner": owner_row.owner.name if owner_row else None, "notes": []}
        picks: dict[str, Staff | None] = {}
        for line in LINES:
            names = set().union(*(by_customer.get(c, {}).get(line, set()) for c in customers)) if customers else set()
            members = sorted(n for n in names if n in staff_by_name)
            if owner_row is not None and owner_row.owner.name in members:
                members = [owner_row.owner.name]
            picks[line] = staff_by_name[members[0]] if len(members) == 1 else None
            if len(members) > 1:
                row["notes"].append(f"{LINE_LABELS[line]}有几位：{'、'.join(members)}")
            elif not members and names:
                row["notes"].append(f"{LINE_LABELS[line]}是 {'、'.join(sorted(names))}，不是工作台成员")
            row[line] = picks[line].name if picks[line] else None
        if not customers:
            row["notes"].append("这个群没对上客户")
        elif not any(by_customer.get(c) for c in customers):
            row["notes"].append(f"任务表里 {'、'.join(sorted(customers))} 没有进行中的技术支持任务")
        else:
            for line in LINES:
                has = any(by_customer.get(c, {}).get(line) for c in customers)
                if not has and (mixed or line_of_products(codes) == line):
                    row["notes"].append(f"任务表里这家客户没有{LINE_LABELS[line]}的技术支持任务")

        # 群负责人
        new_owner = None
        if owner_row is None:
            if mixed:
                first = _first_line(name)
                order = [first, *[l for l in LINES if l != first]] if first else list(LINES)
            else:
                want = line_of_products(codes)
                order = [want] if want else [l for l in LINES if picks[l]]
                if not want and len({p.id for p in picks.values() if p}) > 1:
                    order = []  # 不知道是哪条线、两条线又是不同的人
            new_owner = next((picks[l] for l in order if l and picks[l]), None)
            row["new_owner"] = new_owner.name if new_owner else None
            if apply and new_owner is not None:
                session.add(GroupOwner(channel=channel, group_id=group_id, owner_id=new_owner.id, updated_by=TASK_BASIS))
        # 混合群的产品线负责人
        row["filled"] = []
        row["kept"] = [l for l in LINES if line_rows[l] is not None and line_rows[l].updated_by != "按现有数据推断"]
        if mixed:
            for line in LINES:
                current, pick = line_rows[line], picks[line]
                if pick is None or (current is not None and current.updated_by != "按现有数据推断"):
                    continue
                row["filled"].append(line)
                if apply:
                    if current is None:
                        session.add(GroupLineOwner(channel=channel, group_id=group_id, line=line, owner_id=pick.id,
                                                   updated_by=TASK_BASIS))
                    else:
                        current.owner_id, current.updated_by = pick.id, TASK_BASIS
        out.append(row)
    if apply:
        session.commit()
    return out


def team_owners_from_tasks(session: Session, ops: list[dict], group_customers: dict[str, set[str]], team: Team,
                           apply: bool = False, only: set[GroupKey] | None = None) -> list[dict]:
    """按任务表（客户 → 负责人：中台运维看运维任务，BI 组、中台组看那条线的技术支持任务）给群绑这个组的负责人（GroupTeamOwner）。

    只绑这个组的发送号（勾了「所在群归本组」的）在里面的群。群对哪家客户和 from_tasks 一样（客户档案 + 任务表群对照）。
    这家客户只有一位运维、而且是工作台成员时才绑；几位都是成员的不绑、列出来。
    管理员手动设的不动；之前按任务表绑的，任务表换了人就跟着换。"""
    from app import send_queue
    from app.models import CustomerGroupLink, GroupTeamOwner, SendAgent, SendMembership

    takers = list(session.scalars(select(SendAgent).where(SendAgent.takes_groups.is_(True),
                                                           SendAgent.team_id == team.id)))
    if not takers:
        return []

    staff_by_name = {s.name: s for s in session.scalars(select(Staff).where(Staff.active.is_(True),
                                                                           Staff.role != Role.DEVELOPER))}
    by_customer: dict[str, set[str]] = {}
    for a in ops:
        by_customer.setdefault(a["customer"], set()).add(a["owner"])
    keys = session.execute(select(Message.channel, Message.group_id).where(Message.is_external_group)
                           .group_by(Message.channel, Message.group_id)).all()
    if only is not None:
        keys = list(only)
    # 客户对照、已绑的人、发送号记下的在群名单一次读出来，不逐群查库（定时每 5 分钟跑，几个组各跑一遍）
    links = {(l.channel, l.group_id): l.customer for l in session.scalars(select(CustomerGroupLink))}
    bound = {(r.channel, r.group_id): r for r in session.scalars(
        select(GroupTeamOwner).where(GroupTeamOwner.team_id == team.id))}
    accounts = {a.agent_id: a.account_id for a in takers}
    known = {(m.channel, m.group_id) for m in session.scalars(select(SendMembership).where(
        SendMembership.agent_id.in_(accounts), SendMembership.member.is_(True)))
        if m.account_id == accounts[m.agent_id]}

    def in_group(channel: Channel, group_id: str) -> bool:
        return (channel, group_id) in known or any(
            send_queue.membership(session, channel, group_id, a, fresh=False) is True for a in takers)

    out = []
    for channel, group_id in keys:
        linked = links.get((channel, group_id))
        customers = ({linked} if linked else set()) | group_customers.get(group_id, set())
        names = set().union(*(by_customer.get(c, set()) for c in customers)) if customers else set()
        if not names or not in_group(channel, group_id):
            continue
        members = sorted(n for n in names if n in staff_by_name)
        row = {"channel": channel.value, "group_id": group_id, "group_name": _group_name(session, channel, group_id),
               "customers": sorted(customers), "ops": sorted(names), "owner": None, "note": None}
        current = bound.get((channel, group_id))
        if current is not None and current.updated_by != TASK_BASIS:
            row["owner"], row["note"] = current.owner.name, "管理员设的，不动"
        elif len(members) == 1:
            pick = staff_by_name[members[0]]
            row["owner"] = pick.name
            if apply and (current is None or current.owner_id != pick.id):
                if current is None:
                    session.add(GroupTeamOwner(channel=channel, group_id=group_id, team_id=team.id,
                                               owner_id=pick.id, updated_by=TASK_BASIS))
                else:
                    current.owner_id = pick.id
        elif members:
            row["note"] = f"有几位：{'、'.join(members)}"
        else:
            row["note"] = f"{'、'.join(sorted(names))} 不是工作台成员"
        out.append(row)
    if apply:
        session.commit()
    return out


def team_autofill(session: Session, fetch_ops, fetch_groups, fetch_support=None) -> int:
    """定时跑：按任务表给接群的组在群里绑负责人。中台运维（settings.ops_team_name）按运维任务；
    BI 组、中台组这类按产品线接群的组，按那条线的技术支持任务（几个组的号都在一个群时，每组先给任务表里的人）。
    fetch_support() 返回进行中的技术支持任务（assignments.fetch 的 assignments）。返回这次新绑或换了人的群数。"""
    from app.config import settings
    from app.models import GroupTeamOwner, SendAgent

    ops_team = session.scalar(select(Team).where(Team.name == settings.ops_team_name))
    takers = set(session.scalars(select(SendAgent.team_id).where(SendAgent.takes_groups.is_(True),
                                                                SendAgent.team_id.is_not(None))))
    line_teams = [t for t in session.scalars(select(Team).where(Team.id.in_(takers))) if line_of_team(t)] \
        if fetch_support is not None and takers else []
    if ops_team is None and not line_teams:
        return 0
    before = {(r.channel, r.group_id, r.team_id): r.owner_id for r in session.scalars(select(GroupTeamOwner))}
    groups = fetch_groups()
    keys = {(c, g) for c, g in session.execute(select(Message.channel, Message.group_id).where(
        Message.is_external_group).group_by(Message.channel, Message.group_id))}  # 几个组共用一份
    if ops_team is not None:
        team_owners_from_tasks(session, fetch_ops(), groups, ops_team, apply=True, only=keys)
    support = fetch_support() if line_teams else []
    for team in line_teams:
        rows = [{"owner": a["owner"], "customer": a["customer"]} for a in support
                if TASK_TEAM_LINE.get(a.get("team")) == line_of_team(team)]
        team_owners_from_tasks(session, rows, groups, team, apply=True, only=keys)
    after = {(r.channel, r.group_id, r.team_id): r.owner_id for r in session.scalars(select(GroupTeamOwner))}
    return sum(1 for k, v in after.items() if before.get(k) != v)


def needs_owner(session: Session) -> bool:
    """有没有外部群还没设群负责人（演示、联调用的假群不算）。"""
    owned = {(c, g) for c, g in session.execute(select(GroupOwner.channel, GroupOwner.group_id))}
    for channel, group_id in session.execute(select(Message.channel, Message.group_id).where(Message.is_external_group)
                                             .group_by(Message.channel, Message.group_id)):
        if (channel, group_id) in owned:
            continue
        name = _group_name(session, channel, group_id)
        if not (name and ("非真实群" in name or name.startswith("【模拟】"))):
            return True
    return False


def autofill(session: Session, fetch) -> int:
    """定时跑：新进工作台的群还没负责人时按任务表补上（已经有人设好的不动，任务表定不了的不设）。

    fetch() 返回 (任务表里进行中的技术支持任务, 任务表群对照)。所有群都有负责人时不调 fetch。返回补上负责人的群数。
    等着分配的会话由 routing.assign_waiting 再分。"""
    if not needs_owner(session):
        return 0
    assignments, group_customers = fetch()
    return sum(1 for r in from_tasks(session, assignments, group_customers, apply=True) if r.get("new_owner"))


def _print_infer(rows: list[dict], applied: bool) -> None:
    todo = 0
    for r in rows:
        parts = []
        for line in LINES:
            who = r[line] or "推断不了"
            todo += r[line] is None
            parts.append(f"{LINE_LABELS[line]}：{who}" + (f"（{r[line + '_basis']}）" if r[line] else ""))
        print(f"{r['group_name'] or r['group_id']}｜群负责人 {r['owner'] or '未指定'}｜" + "；".join(parts))
    print(f"混合群 {len(rows)} 个，{'已写入' if applied else '可推断'}的之外还有 {todo} 个位置推断不了")


def _print_tasks(rows: list[dict], applied: bool) -> None:
    done = todo = 0
    for r in rows:
        parts = [f"客户 {'、'.join(r['customers']) or '没对上'}"]
        if "new_owner" in r:
            parts.append(f"群负责人 → {r['new_owner'] or '取不到'}")
            done += r["new_owner"] is not None
            todo += r["new_owner"] is None
        else:
            parts.append(f"群负责人 {r['owner']}（已设）")
        if r["mixed"]:
            for line in LINES:
                if line in r["filled"]:
                    parts.append(f"{LINE_LABELS[line]} → {r[line]}")
                    done += 1
                else:
                    parts.append(f"{LINE_LABELS[line]} {'已设' if line in r['kept'] else '取不到'}")
        if r["notes"]:
            parts.append("原因：" + "；".join(r["notes"]))
        print(f"{r['group_name'] or r['group_id']}{'（混合群）' if r['mixed'] else ''}｜" + "｜".join(parts))
    print(f"要补的群 {len(rows)} 个；{'已写入' if applied else '能填'} {done} 个位置，群负责人还有 {todo} 个取不到")


def main() -> None:
    """容器内运行：
    python -m app.knowledge_owners [--apply]               按回复记录推断混合群的 BI / 中台负责人
    python -m app.knowledge_owners --from-tasks [--apply]  按运维任务表补群负责人和混合群的 BI / 中台负责人
    python -m app.knowledge_owners --ops-from-tasks [--apply]  按任务表的中台运维任务给群绑中台运维负责人"""
    import argparse

    from app import db
    from app.config import settings

    parser = argparse.ArgumentParser(description="补群负责人和混合群的 BI / 中台负责人")
    parser.add_argument("--apply", action="store_true", help="写进库（已手动设置的不动）")
    parser.add_argument("--from-tasks", action="store_true", help="按运维任务表里进行中的技术支持任务")
    parser.add_argument("--ops-from-tasks", action="store_true", help="按任务表里进行中的中台运维任务绑运维负责人")
    args = parser.parse_args()
    with db.SessionLocal() as session:
        if args.ops_from_tasks:
            from app.ops_support import assignments

            team = session.scalar(select(Team).where(Team.name == settings.ops_team_name))
            if team is None:
                print(f"工作台里没有「{settings.ops_team_name}」这个组")
                return
            ops = assignments.fetch_ops(settings.ops_task_db_config_file)
            groups = assignments.fetch_group_customers(settings.ops_task_db_config_file)
            rows = team_owners_from_tasks(session, ops, groups, team, apply=args.apply)
            for r in rows:
                print(f"{r['group_name'] or r['group_id']}｜客户 {'、'.join(r['customers'])}｜运维 {'、'.join(r['ops'])}"
                      f"｜{'绑 ' + r['owner'] if r['owner'] else '不绑'}{'（' + r['note'] + '）' if r['note'] else ''}")
            print(f"任务表中台运维任务 {len(ops)} 条；对上运维的群 {len(rows)} 个，"
                  f"{'已绑' if args.apply else '能绑'} {sum(1 for r in rows if r['owner'])} 个")
        elif args.from_tasks:
            from app.ops_support import assignments

            data = assignments.fetch(settings.ops_task_db_config_file)
            try:
                groups = assignments.fetch_group_customers(settings.ops_task_db_config_file)
            except assignments.AssignmentError as exc:
                print(f"任务表群对照读不了（{exc}），只按客户档案对上的客户")
                groups = {}
            print(f"任务表：进行中的技术支持任务 {len(data['assignments'])} 条（{data['queriedAt']}）")
            _print_tasks(from_tasks(session, data["assignments"], groups, apply=args.apply), args.apply)
        else:
            _print_infer(infer(session, apply=args.apply), args.apply)


if __name__ == "__main__":
    main()
