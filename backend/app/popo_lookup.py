"""名单里的人私聊「技术支持小易」问客户版本、最近变更、负责人：当场查、当场回（用户 12-23 定）。

查法和口径就是命令行工具那套（app/cli/lookup.py）：以发送人本人的工作台账号去查，本人看不到的客户这里也查不到；
名字对不准只给候选，不猜。回话是按查到的字段拼的，不经过 AI，免得版本号写走样。
"""
import logging

from fastapi import HTTPException
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.cli import lookup
from app.models import CliQuery, Role, SsoAccount, Staff

log = logging.getLogger(__name__)
MAX_NAMES = 5
SHOWN_CANDIDATES = 10
SHOWN_CHANGES = 3


def staff_of(session: Session, email: str) -> Staff | None:
    """发送人对应的工作台成员；停用的、开发角色（不能查客户）、对上不止一个的都不算。"""
    rows = session.scalars(select(Staff).outerjoin(SsoAccount, SsoAccount.staff_id == Staff.id).where(
        Staff.active.is_(True), Staff.role != Role.DEVELOPER,
        or_(func.lower(Staff.email) == email.lower(), func.lower(SsoAccount.email) == email.lower()))).unique().all()
    return rows[0] if len(rows) == 1 else None


def answer(session: Session, email: str, names: list[str]) -> tuple[str, bool]:
    """(回什么, 是不是都查到了)。没法查的抛 LookupError，由调用方照旧回「收到」、留给 Claude。"""
    staff = staff_of(session, email)
    if staff is None:
        raise LookupError("发送人对不上能查客户的工作台账号")
    parts, complete = [], True
    for name in names[:MAX_NAMES]:
        row = CliQuery(staff_id=staff.id, staff_name=staff.name, token_name="私聊技术支持小易", query=name[:100])
        session.add(row)
        session.commit()  # 先记下来再查，同命令行工具：查出错的那次也留记录
        try:
            found = lookup.customer(session, staff, name, SHOWN_CHANGES)
        except HTTPException as exc:
            raise LookupError(f"旧系统没查成（{exc.status_code}）") from exc
        row.outcome = "found" if found["found"] else "candidates" if found["candidates"] else "none"
        session.commit()
        parts.append(render(found))
        complete = complete and found["found"]
    return "\n\n".join(parts), complete


def render(d: dict) -> str:
    if not d["found"]:
        if not d["candidates"]:
            return f"没找到叫「{d['query']}」的客户，换个简称或全名再发我一下。"
        some = d["candidates"][:SHOWN_CANDIDATES]
        more = "等" if len(d["candidates"]) > len(some) else ""
        return f"「{d['query']}」没对上是哪一家，可能是：{'、'.join(some)}{more}。告诉我是哪一家，我再查。"
    lines = [d["customer"]]
    for p in d["products"]:
        lines.append(p["product"] + (f"（{p['service']}）" if p["service"] else ""))
        lines += [f"  {_environment(e)}" for e in p["environments"]] or ["  版本没有登记"]
        lines += [f"  参考：{_place(r['environment']) or ''}{' ' if r['environment'] else ''}{r['version']}"
                  f"（{'，'.join(x for x in (r['source'], r['as_of']) if x)}），可能不是现在的版本" for r in p["references"]]
        lines.append(f"  技术支持：{p['tech_support'] or '没登记'}；运维：{p['ops_support'] or '没登记'}")
    if d["recent_changes"]:
        lines.append("最近的版本变更")
        lines += [f"  {_change(c)}" for c in d["recent_changes"]]
    if not d["products"] and not d["recent_changes"]:
        lines.append("没有登记产品和版本。")
    return "\n".join(lines + [f"注意：{w}" for w in d["warnings"]])


def _place(env: str | None) -> str:
    """登记里有的写「生产」有的写「生产环境」，回话里统一带上「环境」。"""
    return env if not env or env.endswith("环境") else env + "环境"


def _environment(e: dict) -> str:
    where = _place(e["environment"]) + (f"/{e['business_line']}" if e["business_line"] else "")
    if not e["version"]:
        return f"{where}：版本没有登记"
    state = "已核实" if e["status"] == "confirmed" else "没核实，可能不准"
    return f"{where}：{e['version']}（{'，'.join(x for x in (state, e['as_of']) if x)}）"


def _change(c: dict) -> str:
    when = ("计划日期 " if c.get("date_is_plan") and c["date"] else "") + (c["date"] or "日期不详")
    where = " ".join(x for x in (c["product"], _place(c["environment"])) if x)
    return f"{where}：{c['from_version'] or '未填'} → {c['to_version'] or '未填'}，{c['kind']}{c['status']}（{when}）"
