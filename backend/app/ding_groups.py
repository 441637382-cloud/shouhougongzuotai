"""受控导入三号在群元数据。标准输入只接收完整快照，不接触钉钉或任务列表接口。"""
import argparse
import hashlib
import json
import re
import sys
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import inspect, select

from app import customers, db
from app.models import Channel, CustomerGroupLink, DingGroupCatalog

SLOTS = ("legacy", "operations", "support")
DING = Channel.DINGTALK


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Group(StrictModel):
    cid: str = Field(min_length=1, max_length=128)
    canonical: str | None = Field(default=None, min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=256)
    kind: Literal["external", "internal", "unknown"]


class Account(StrictModel):
    slot: Literal["legacy", "operations", "support"]
    verified: StrictBool
    complete: StrictBool
    groups: list[Group] = Field(min_length=1)


class Snapshot(StrictModel):
    version: Literal[1]
    captured_at: AwareDatetime
    accounts: list[Account] = Field(min_length=3, max_length=3)


def task_names():
    conn, cur = customers._connect()  # 已核实只读事务；完整任务表，不限状态、类型、负责人
    try:
        cur.execute("SELECT customer_name FROM ops_portal_prod.ops_tasks WHERE customer_name IS NOT NULL")
        names = sorted({r["customer_name"].strip() for r in cur.fetchall() if r["customer_name"].strip()})
    finally:
        conn.close()
    if not names or any(len(n) > 100 for n in names):
        raise ValueError("客户清单为空或存在超长名称")
    return names


def clean(value):
    return unicodedata.normalize("NFKC", value).casefold().strip()


# 只剥离完整的通用标签，避免把地区、子公司等区别信息当作噪声。
_TAG = r"(?:网易|数帆|小群|外部群|bd|告警|有数(?:bi)?|知数|bi|中台|数据中台|技术支持|售后服务|售后|运维|支持|技术|业务|服务|项目|客户|交流|沟通|对接|答疑|项目组|群聊|群)"
_SEP = r"[\s\-—_·|/()【】\[\]：:]+"
_NOISE = re.compile(rf"^(?:{_TAG})+$")


def recognize(name, names):
    text = clean(name)
    parts = [p for p in re.split(_SEP, text) if p and not _NOISE.fullmatch(p)]
    exact, possible = [], []
    for customer in names:
        key = clean(customer)
        if not key or _NOISE.fullmatch(key) or key not in text:
            continue
        possible.append(customer)
        if len(key) < 2 or key.isdigit() or "测试" in text:
            continue
        if text == key or (len(parts) == 1 and
                           (parts[0] == key or (parts[0].startswith(key) and
                            _NOISE.fullmatch(parts[0][len(key):])))):
            exact.append(customer)
    # 同名异写、包含多个客户、短词或只部分命中均交给人工选择。
    match = exact[0] if len(exact) == len(possible) == 1 else None
    return match, possible


def assemble(snapshot):
    if {a.slot for a in snapshot.accounts} != set(SLOTS):
        raise ValueError("需三号完整快照")
    if snapshot.captured_at > datetime.now(timezone.utc) + timedelta(minutes=5):
        raise ValueError("采集时间异常")
    groups, keys = {}, {}
    for account in sorted(snapshot.accounts, key=lambda a: SLOTS.index(a.slot)):
        if not account.verified or not account.complete:
            raise ValueError("账号或分页未核验")
        seen = set()
        for group in account.groups:
            name = group.name.strip()
            if not name:
                raise ValueError("群名为空")
            if name.lstrip("[【").startswith(("工作通知", "机器人通知")):
                continue
            cid = group.canonical or group.cid
            if account.slot == "legacy" and cid != group.cid:
                raise ValueError("原号群标识不能重定向")
            for key in (cid, group.cid):
                if key.strip() != key or not key.isprintable() or keys.setdefault(key.casefold(), (key, cid)) != (key, cid):
                    raise ValueError("群标识冲突")
            if group.cid in seen:
                raise ValueError("同号群重复")
            seen.add(group.cid)
            entry = groups.setdefault(cid, {})
            if account.slot in entry:
                raise ValueError("同号别名冲突")
            entry[account.slot] = dict(cid=group.cid, name=name, kind=group.kind)
        if not seen:
            raise ValueError("需三号完整在群清单")
    return groups


def label_without_binding(name):
    """项目名可以展示，却不一定代表合同主体。POC、业务项目只供人工核对。"""
    title = unicodedata.normalize("NFKC", name).strip(" 【】[]")
    for pattern in (r"(.+?)[_— -]+(?:网易)?POC(?:测试)?(?:群)?",
                    r"(.+?)(?:业务中台|网络与信息安全)沟通群"):
        hit = re.fullmatch(pattern, title, re.IGNORECASE)
        if hit and len(hit[1].strip()) >= 2:
            return hit[1].strip()
    return None


def describe(group, names):
    row = next(group[s] for s in SLOTS if s in group)
    name = row["name"]
    match, possible = recognize(name, names)
    project = label_without_binding(name)
    kinds = {r["kind"] for r in group.values()}
    kind = next(iter(kinds)) if len(kinds) == 1 else "unknown"
    if len({clean(r["name"]) for r in group.values()}) != 1:
        match = project = None
    return dict(name=name, kind=kind, slots=[s for s in SLOTS if s in group],
                recognized=project or match, automatic=bool(match and not project and kind == "external"),
                candidates=possible[:10])


def catalog(session, lock=False):
    stmt = select(DingGroupCatalog).where(DingGroupCatalog.id == 1)
    return session.scalar(stmt.with_for_update() if lock else stmt)


def links(session, lock=False):
    stmt = select(CustomerGroupLink).where(CustomerGroupLink.channel == DING)
    return {r.group_id: r for r in session.scalars(stmt.with_for_update() if lock else stmt)}


def synchronize(session, snapshot, names, apply=False):
    groups = assemble(snapshot)
    if not names:
        raise ValueError("客户清单为空")
    exists = apply or inspect(session.connection()).has_table(DingGroupCatalog.__tablename__)
    old = catalog(session, apply) if exists else None
    if old:
        previous = old.captured_at.replace(tzinfo=timezone.utc)
        if snapshot.captured_at < previous or (snapshot.captured_at == previous and groups != old.groups):
            raise ValueError("快照过期或时间冲突")
        history = {**old.archived, **old.groups}
        aliases = {g["cid"]: k for k, members in history.items() for g in members.values()}
        if any(aliases.get(g["cid"], k) != k for k, members in groups.items() for g in members.values()):
            raise ValueError("原有群映射发生变化")
    current = links(session, apply)
    folded = {g.casefold() for g in groups}
    for key in current:
        if key not in groups and key.casefold() in folded:
            raise ValueError("已有绑定的群号大小写冲突")
    stats = dict(groups=len(groups), customers=len(names), preserved=0, automatic=0, pending=0,
                 hidden=len(set(old.groups if old else {}) - groups.keys()))
    stats["evidence"] = []
    for cid, group in groups.items():
        if any(g["cid"] != cid and g["cid"] in current for g in group.values()):
            raise ValueError("已有客户关联需先核对")
        link = current.get(cid)
        if link and (link.customer or link.source == "manual"):
            stats["preserved"] += 1
            continue
        info = describe(group, names)
        if not info["automatic"]:
            stats["pending"] += 1
            continue
        stats["automatic"] += 1
        chosen = info["recognized"]
        stats["evidence"].append(dict(group=hashlib.sha256(cid.encode()).hexdigest()[:12],
                                      customer=hashlib.sha256(chosen.encode()).hexdigest()[:12],
                                      rule="exact" if clean(chosen) == clean(info["name"]) else "whole_label",
                                      candidates=len(info["candidates"]), slots=info["slots"], kind=info["kind"]))
        if apply:
            if link is None:
                link = CustomerGroupLink(channel=DING, group_id=cid)
                session.add(link)
            link.customer, link.source = info["recognized"], "ding_auto"
            link.candidates = link.updated_by = None
    if apply:
        if old is None:
            old = DingGroupCatalog(id=1, groups={}, archived={})
            session.add(old)
        old.archived = {k: v for k, v in {**old.archived, **old.groups}.items() if k not in groups}
        old.groups, old.customers, old.captured_at = groups, names, snapshot.captured_at
        old.synced_at = datetime.now(timezone.utc)
        session.commit()
    return stats


def first_message(session, slot, local_id, *, directory=None):
    """供分号接入端在已验证来源后调用。客户关联不决定分组，重叠群不接管。"""
    data = directory or catalog(session)
    if slot not in SLOTS or not data:
        return None
    for cid, group in data.groups.items():
        item = group.get(slot)
        if not item or item["cid"] != local_id:
            continue
        if slot != "legacy" and (len(group) != 1 or item["kind"] != "external"):
            return None
        link = session.get(CustomerGroupLink, (DING, cid))
        return dict(group_id=cid, customer=link.customer if link else None, slot=slot)
    return None


def first_assignment(session, cid):
    """首条新会话仅按单一、已核对的外部群来源定组。客户只用于组内匹配任务负责人。"""
    from app import knowledge_owners
    from app.models import CustomerProfile, DingTalkChat, Role, Staff, Team
    data = catalog(session)
    group = data.groups.get(cid) if data else None
    if not group or len(group) != 1 or "legacy" in group:
        return None
    # 原号的群目录优先，避免两次快照之间刚加入的群被接管。
    legacy = session.get(DingTalkChat, cid)
    if legacy and legacy.in_group:
        return None
    slot, item = next(iter(group.items()))
    source = first_message(session, slot, item["cid"], directory=data)
    if not source or source["group_id"] != cid:
        return None
    teams = list(session.scalars(select(Team)))
    support = [t for t in teams if knowledge_owners.line_of_team(t) == "ed"]
    targets = support
    if slot == "operations":
        targets = [t for t in teams if t.ops_for_team_id and any(t.ops_for_team_id == s.id for s in support)]
        if not targets:
            targets = [t for t in teams if "中台" in t.name and "运维" in t.name]
    if len(targets) != 1:
        return (None, None)  # 无唯一组时待分配，禁止转往其他组
    team = targets[0]
    customer = source["customer"]
    profile = session.get(CustomerProfile, customer) if customer else None
    if not profile or profile.name != customer:
        return team, None
    role = "ops" if slot == "operations" else "tech"
    people = {n.strip() for e in profile.environments or [] if e.get(role + "_source") == customers.SOURCE_TASKS
              and customers.product_label(e.get("product")) == "数据中台"
              for n in (e.get(role + "_support") or "").split("、") if n.strip()}
    if len(people) != 1:
        return team, None
    owner = session.scalar(select(Staff).where(Staff.name == next(iter(people)), Staff.team_id == team.id,
                                                Staff.role == Role.SUPPORT, Staff.active.is_(True)))
    return team, owner


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--check", action="store_true")
    args = parser.parse_args()
    try:
        data = Snapshot.model_validate_json(sys.stdin.buffer.read())
        assemble(data)
        names = task_names()
        with db.SessionLocal() as session:
            result = synchronize(session, data, names, args.apply)
        print(json.dumps(dict(result, applied=args.apply)))
        return 0
    except Exception as exc:
        print(json.dumps(dict(applied=False, error=type(exc).__name__)))
        return 1


if __name__ == "__main__":
    sys.exit(main())


def view(cid, group, names, link):
    info = describe(group, names)
    customer = link.customer if link else None
    source = link.source if link else None
    # 不回传修改人。比较群成员快照、名称、绑定及修改时间，避免旧选框覆盖较新选择。
    version = json.dumps([cid, group, customer, source, str(link.updated_at) if link else None], sort_keys=True)
    info.pop("automatic")
    return dict(info, cid=cid, customer=customer, source=source, listed=not customer or customer in names,
                revision=hashlib.sha256(version.encode()).hexdigest())


class Selection(StrictModel):
    cid: str = Field(min_length=1, max_length=128)
    revision: str = Field(min_length=64, max_length=64)
    customer: str | None = Field(max_length=100)
