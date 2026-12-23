"""按客户名查部署版本、最近版本变更、负责人。

数据以查询人本人的身份从旧系统读（和网页同一套转发、同一套权限），再逐个字段挑出来：
环境访问地址、账号、备注、文档、License、聊天内容、客户联系方式一律不取，新字段不会自动带出去。

版本分两种，绝不混在一起：
- environments 里 status=confirmed 的是核实过的；没核实的标 unconfirmed，没登记的标 missing；
- references 是没有核实记录时的线索（完成了但没核实的 BI 任务、客户档案里的旧登记），可能已经过时。
"""

import json
from urllib.parse import urlencode

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api import portal
from app.customers import ENV_LABELS, env_label, product_label
from app.models import CustomerProfile, Staff

MAX_CANDIDATES = 20
SERVICE = {"in_progress": "维保中", "published": "待认领", "completed": "已结束", "unknown": "待核实"}
ED_KIND = {"baseline": "历史登记值", "initial": "初始登记", "upgrade": "升级", "rollback": "回滚", "correction": "更正"}
ED_RESULT = {"success": "成功", "failed": "失败", "cancelled": "取消", "unverified": "待核实"}
BI_KIND = {"release": "版本变更", "config": "配置变更"}
BI_STATUS = {"draft": "草稿", "scheduled": "已排期", "paused": "暂停", "waiting_verify": "待验证", "completed": "已完成",
             "rolled_back": "回滚", "canceled": "已取消"}


def fetch(staff: Staff, path: str, **params) -> dict:
    """以本人身份读旧系统的一个列表。"""
    query = urlencode({k: v for k, v in params.items() if v not in (None, "")})
    r = portal._forward("GET", path, query, b"", None, portal._email(staff))
    if r.status_code == 403:
        raise HTTPException(403, "你在旧系统的账号没有权限看这部分数据")
    if r.status_code != 200:
        raise HTTPException(502, "旧系统查询出错，请稍后再试")
    try:
        data = r.json().get("data")
    except (json.JSONDecodeError, AttributeError):
        raise HTTPException(502, "旧系统返回的内容不对，请稍后再试")
    return data if isinstance(data, dict) else {}


def _items(data: dict) -> list[dict]:
    return [x for x in data.get("items") or [] if isinstance(x, dict)]


def _text(v) -> str:
    return str(v or "").strip()


def _day(v) -> str | None:
    return _text(v)[:10] or None


def _find(session: Session, staff: Staff, name: str) -> tuple[dict | None, list[str]]:
    """(客户, 候选名)。名字完全一样或只有一家对得上才算找到；别的都只给候选，不替人猜是哪家。"""
    data = fetch(staff, "customer-envs/customers", customer_name=name, page=1, page_size=50)
    rows = _items(data)
    exact = [r for r in rows if _text(r.get("customer_name")).lower() == name.lower()]
    if exact:
        return exact[0], []
    hits = [r for r in rows if name.lower() in _text(r.get("customer_name")).lower()]
    if len(hits) == 1 and int(data.get("total") or 0) <= len(rows):
        return hits[0], []
    if hits:
        return None, [_text(r.get("customer_name")) for r in hits][:MAX_CANDIDATES]
    # 简称里没有：可能给的是公司全称，或者比登记的简称多几个字
    low = name.lower()
    near = [p.name for p in session.scalars(select(CustomerProfile).order_by(CustomerProfile.name))
            if any(low in _text(c).lower() for c in p.companies or []) or (len(p.name) >= 2 and p.name.lower() in low)]
    session.commit()
    return None, near[:MAX_CANDIDATES]


def _environment(i: dict) -> dict:
    bi = i.get("bi_version") if isinstance(i.get("bi_version"), dict) else None
    version = _text(bi.get("version") if bi else i.get("version"))
    state = _text(bi.get("status") if bi else i.get("version_status"))
    return {"environment": env_label(i.get("environment_type"), i.get("name")),
            "business_line": _text(i.get("business_line")) or None,
            "version": version or None,
            "status": "missing" if not version else "confirmed" if state == "confirmed" else "unconfirmed",
            "as_of": _day(bi.get("source_at")) if bi and version else None}


def _ed_changes(staff: Staff, customer: dict) -> list[dict]:
    rows = _items(fetch(staff, "ops/ed-versions/history", customer_id=customer["customer_id"], page=1, page_size=50))
    return [{"product": "数据中台", "environment": _text(e.get("environment_name")) or _text(e.get("environment")) or None,
             "kind": ED_KIND.get(_text(e.get("kind")), _text(e.get("kind"))),
             "status": ED_RESULT.get(_text(e.get("result")), _text(e.get("result"))),
             "from_version": _text(e.get("from_version")) or None, "to_version": _text(e.get("to_version")) or None,
             "date": _day(e.get("effective_at") or e.get("recorded_at")), "people": _text(e.get("operator")) or None}
            for e in rows if e.get("customer_id") == customer["customer_id"]]


def _bi_environment(c: dict, customer: dict) -> tuple[bool, str]:
    """(是不是这家的, 环境)。三分之一的 BI 任务没关联客户编号，只有名字，有的还带着环境：「某客户-生产」。
    没编号的只认名字完全一样、或后面跟着环境的；像「某客户-子公司」这种不认。"""
    env = _text(c.get("environment_name")) or _text(c.get("environment"))
    if c.get("customer_id"):
        return c["customer_id"] == customer["customer_id"], env
    name, label = _text(c.get("customer_name")), _text(customer.get("customer_name"))
    if name == label:
        return True, env
    rest = name[len(label) + 1:] if name.startswith(label + "-") else ""
    return rest.endswith("环境") or rest in ENV_LABELS.values(), env or rest


def _bi_changes(staff: Staff, customer: dict) -> list[dict]:
    rows = {}
    for by in ({"customer_id": customer["customer_id"]}, {"keyword": _text(customer.get("customer_name"))}):
        for c in _items(fetch(staff, "ops/changes", **by, page=1, page_size=100)):
            rows[c.get("id")] = c
    out = []
    for c in rows.values():
        before, after = _text(c.get("current_version")), _text(c.get("target_version"))
        mine, env = _bi_environment(c, customer)
        if not mine or not (before or after):
            continue
        # 流程状态常常没人改（还是草稿，进度已完成），和网页一样优先看进度
        out.append({"product": product_label(c.get("product_type")),
                    "environment": env or None,
                    "kind": BI_KIND.get(_text(c.get("change_type")), "变更"),
                    "status": "已排期" if c.get("status") == "scheduled" else
                              _text(c.get("progress")) or BI_STATUS.get(_text(c.get("status")), _text(c.get("status"))),
                    "from_version": before or None, "to_version": after or None,
                    "date": _day(c.get("plan_end_time")), "date_is_plan": True,
                    "people": "、".join(_text(x) for x in c.get("executors") or [] if _text(x)) or None})
    return out


def customer(session: Session, staff: Staff, name: str, limit: int = 5) -> dict:
    row, candidates = _find(session, staff, name)
    if row is None:
        return {"query": name, "found": False, "candidates": candidates}
    label = _text(row.get("customer_name"))
    products: dict[str, dict] = {}

    def product(raw) -> dict:
        key = product_label(raw)
        return products.setdefault(key, {"product": key, "service": None, "tech_support": None, "ops_support": None,
                                         "environments": [], "references": []})

    # 负责人只认售后任务表算出来的（service_products）；环境资料里手填的旧负责人不用
    for s in row.get("service_products") or []:
        p = product(s.get("product_type"))
        p.update(service=SERVICE.get(_text(s.get("state"))), tech_support=_text(s.get("tech_support")) or None,
                 ops_support=_text(s.get("ops_support")) or None)
    for d in row.get("details") or []:
        p = product(d.get("product_type"))
        for i in (d.get("workspace") or {}).get("instances") or []:
            if not i.get("archived"):
                p["environments"].append(_environment(i))

    changes, warnings = [], []
    for what, load in (("数据中台版本变更", _ed_changes), ("有数BI 版本变更", _bi_changes)):
        try:
            changes += load(staff, row)
        except HTTPException as exc:
            warnings.append(f"{what}没查到：{exc.detail}")
    changes.sort(key=lambda c: c["date"] or "", reverse=True)

    _references(session, label, products, changes)
    return {"query": name, "found": True, "customer": label, "products": list(products.values()),
            "recent_changes": changes[:limit], "warnings": warnings}


def _references(session: Session, label: str, products: dict[str, dict], changes: list[dict]) -> None:
    """有产品没核实过版本时，补上线索。已有核实版本的环境不补，免得旧值盖过新值。"""
    def add(p: dict, environment, version, source, as_of) -> None:
        name = env_label("", environment).removesuffix("环境")
        done = {e["environment"].removesuffix("环境") for e in p["environments"] if e["version"]}
        same = any(r["version"] == version and r["environment"] == (name or None) for r in p["references"])
        if version and name not in done and not same:
            p["references"].append({"environment": name or None, "version": version, "source": source, "as_of": as_of})

    lacking = {k: p for k, p in products.items() if not any(e["status"] == "confirmed" for e in p["environments"])}
    for c in changes:
        if c["product"] == "有数BI" and c["product"] in lacking and c["kind"] == "版本变更" and c["status"] == "已完成":
            add(lacking[c["product"]], c["environment"], c["to_version"], "BI 运维任务已完成，版本没核实", c["date"])
    profile = session.get(CustomerProfile, label)
    for e in (profile.environments or []) if profile else []:
        p = lacking.get(e.get("product"))
        for i in (e.get("instances") or []) if p else []:
            add(p, _text(i.get("env")), _text(i.get("version")), "客户档案旧登记，日期不详", None)
    session.commit()
