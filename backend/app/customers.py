"""客户档案：从售后系统、运维门户的数据库只读同步客户资料，按群对上客户，给档案卡和 AI 建议用。

数据来源（都在同一个 MySQL 实例上，只读事务、只查下面固定的表和列）：

- 群对应哪家客户：售后系统群绑定 sw_admin.biz_qiyu_chat_bind（chat_id 就是企业微信群 id）为主，
  任务表库 ops_portal_prod.wecom_customer_groups 为辅
- 签约公司、等级、分组、销售、已购产品：sw_ticket.biz_customer_repurchase
- 技术支持、运维：只认任务表 ops_portal_prod.ops_tasks 里进行中的客户服务任务，没有就空着
  （用户 12-08 定：负责人唯一依据是任务表；运维门户 customer_envs 里的人是旧登记，不用）
- 维保状态和到期日：以任务表为准，任务表里没有的用售后系统维保总览 sw_admin.v_fpm_customer_line 补
- 商务状态：sw_admin.biz_crm_customer_profile
- 环境：运维门户 customer_envs 及其下的环境实例、版本；售后系统环境表 biz_cus_env_info；
  集群类型 sw_ticket.sys_customer_cluster
- 服务记录：sw_ticket.biz_service_record_all（七鱼时代起，每次服务一句话小结），按更新时间增量同步

运维门户的环境表里还存着账号密码、访问地址、服务器信息，这里一律不查。
"""

import json
import logging
import re
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from app import db
from app.config import settings
from app.ops_support.assignments import products as task_products
from app.models import (Channel, CustomerGroupLink, CustomerNote, CustomerProfile, GroupName, Message,
                        ServiceRecord, SyncCursor)

log = logging.getLogger(__name__)

SOURCE_TZ = timezone(timedelta(hours=8))  # 源库里的时间是北京时间
SYNCED_KEY, ERROR_KEY, MAINT_KEY = "customer_synced_at", "customer_sync_error", "customer_maint_updated_at"

LINE_LABELS = {"BI": "有数BI", "BD": "数据中台"}
BAD_MAINTENANCE = ("过期", "流失")
BAD_BUSINESS = ("过保", "流失")
RESOLVED = {0: "待跟进", 1: "已解决", 2: "部分解决"}

_SPLIT = re.compile(r"[,，、;；]")

# ---------- 读源库 ----------

QUERIES = {
    # 企业微信群 id（wr 开头）多数记在 chat_id，少数记在 group_id
    "bind": "SELECT chat_id, group_id, simple_name FROM sw_admin.biz_qiyu_chat_bind "
            "WHERE (chat_id LIKE 'wr%' OR group_id LIKE 'wr%') AND simple_name IS NOT NULL AND simple_name <> ''",
    "tasks": "SELECT chat_id, customer_name FROM ops_portal_prod.wecom_customer_groups",
    "repurchase": "SELECT simple_name, cus_company, cus_industry, vip_level, sale_name, purchased_sku "
                  "FROM sw_ticket.biz_customer_repurchase",
    "crm": "SELECT simple_name, bus_status, sale_name FROM sw_admin.biz_crm_customer_profile",
    "lines": "SELECT simple_name, product_line, line_status, status_struct, next_expire_date, expire_date "
             "FROM sw_admin.v_fpm_customer_line",
    "maint_updated": "SELECT MAX(updated_at) AS at FROM sw_admin.dws_fpm_maint_interval",
    "envs": "SELECT id, customer_name, product_type, tech_support, ops_support FROM ops_portal_prod.customer_envs",
    "ndh": "SELECT n.id, n.customer_env_id, n.env_type, n.env_name, n.platform_version, "
           "v.current_version, v.confirmed, v.confirmed_at, v.archived "
           "FROM ops_portal_prod.customer_env_ndh_instances n "
           "LEFT JOIN ops_portal_prod.ops_ed_environment_versions v ON v.instance_id = n.id",
    "bi": "SELECT id, customer_env_id, env_type, env_name FROM ops_portal_prod.customer_env_bi_instances",
    "envinfo": "SELECT simple_name, product_name, env_type, update_version, hotfix_version FROM sw_admin.biz_cus_env_info",
    "cluster": "SELECT simple_name, cluster_type FROM sw_ticket.sys_customer_cluster",
    # 任务表里的客户服务任务：谁是技术支持、谁是运维，这条产品线还在不在服务（金额、描述等列不取）
    "service_tasks": "SELECT customer_name, product_type, task_role, assignee, status, customer_stage, due_at "
                     "FROM ops_portal_prod.ops_tasks WHERE category = 'customer_service'",
}
SOURCE_TASKS, SOURCE_OVERVIEW, SOURCE_PORTAL = "任务表", "维保总览", "运维门户"
LONG_TERM_YEAR = 2040  # 任务截止日在这之后的（如 2044、2099）是长期任务的占位日期，不当到期日
# 只读账号读不了这张表的客户简称和来源系统两列（错误码 1143），客户按群绑定对。
# 来源只要企业微信群：群 id 是 wr 开头，内部泡泡群等不是。
RECORD_COLUMNS = ("SELECT id, chat_id, date_id, category, service_desc, solution, is_resolved, emp_name, "
                  "record_status, updated_at FROM sw_ticket.biz_service_record_all WHERE LEFT(chat_id, 2) = 'wr'")


class SourceError(Exception):
    pass


def _connect():
    import pymysql

    path = Path(settings.customer_db_config_file)
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
        conn = pymysql.connect(host=cfg["host"], port=int(cfg.get("port", 3306)), user=cfg["username"],
                               password=cfg["password"], charset="utf8mb4", connect_timeout=10, read_timeout=120,
                               cursorclass=pymysql.cursors.DictCursor, autocommit=False)
    except (OSError, ValueError, KeyError) as exc:
        raise SourceError(f"客户资料数据库连接配置读不了（{type(exc).__name__}）") from None
    except pymysql.MySQLError as exc:
        raise SourceError(f"连不上客户资料数据库（错误码 {exc.args[0] if exc.args else '?'}）") from None
    try:
        cur = conn.cursor()
        for sql in ("SET SESSION TRANSACTION READ ONLY", "SET SESSION MAX_EXECUTION_TIME=60000",
                    "SET SESSION time_zone = '+08:00'", "START TRANSACTION READ ONLY"):
            cur.execute(sql)
        cur.execute("SELECT @@session.transaction_read_only AS ro")
        read_only = cur.fetchone()["ro"] == 1
    except pymysql.MySQLError as exc:
        conn.close()
        raise SourceError(f"客户资料数据库设置只读会话出错（错误码 {exc.args[0] if exc.args else '?'}）") from None
    if not read_only:
        conn.close()
        raise SourceError("没能进入只读事务，不同步")
    return conn, cur


def fetch_source(record_cursor: datetime | None) -> dict:
    """读出档案要用的全部数据。服务记录按更新时间增量写进工作台，没接入工作台的企业微信群也要。"""
    import pymysql

    conn, cur = _connect()
    try:
        out = {}
        for key, sql in QUERIES.items():
            cur.execute(sql)
            out[key] = cur.fetchall()
        out["record_count"] = _sync_records(cur, record_cursor, owners=_group_owners(out))
        return out
    except pymysql.MySQLError as exc:
        raise SourceError(f"读客户资料出错（错误码 {exc.args[0] if exc.args else '?'}）") from None
    finally:
        conn.rollback()
        conn.close()


# ---------- 整理成档案 ----------


def _text(v) -> str:
    return "" if v is None else str(v).strip()


def _cut(v, size: int) -> str | None:
    """按工作台表的列宽截断（PostgreSQL 上超长会让整次同步写入失败）；空的给 None。"""
    return _text(v)[:size] or None


def _split(v) -> list[str]:
    seen: list[str] = []
    for part in _SPLIT.split(_text(v)):
        part = part.strip()
        if part and part not in seen:
            seen.append(part)
    return seen


def _date(v) -> str | None:
    s = _text(v)[:10]
    return s if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s) and not s.startswith("0000") else None


def _source_time(v) -> datetime | None:
    if isinstance(v, datetime):
        return v.replace(tzinfo=SOURCE_TZ) if v.tzinfo is None else v
    try:
        return datetime.fromisoformat(_text(v)).replace(tzinfo=SOURCE_TZ) if _text(v) else None
    except ValueError:
        return None


def product_label(raw: str) -> str:
    """运维门户、售后系统里的产品写法（BI、有数BI、ED+NDH、NDH、数开平台、知数）统一成档案上的叫法。"""
    s = _text(raw)
    if not s:
        return "其他"
    if "知数" in s:
        return "知数"
    if "指标" in s:
        return "指标平台"
    if any(k in s.upper() for k in ("ED", "NDH", "EASYDATA")) or any(k in s for k in ("数开", "数据开发", "中台")):
        return "数据中台"
    if "BI" in s.upper():
        return "有数BI"
    return s


ENV_LABELS = {"PROD": "生产", "PRD": "生产", "TEST": "测试", "TST": "测试", "SIM": "仿真", "UAT": "验收",
              "DEV": "开发", "POC": "POC", "TRIAL": "试用", "DR": "灾备", "PRE": "预发布"}


def env_label(env_type: str, env_name: str = "") -> str:
    """PROD / PRD-生产 / 生产-PRD / TEST → 生产、测试；运维门户里起了名字的环境用它的名字。"""
    t = _text(env_type)
    name = _text(env_name)
    if "-" in t:  # 售后系统环境表的写法：PRD-生产，也有写反的 生产-PRD
        parts = [p for p in t.split("-", 1) if p]
        cjk = [p for p in parts if re.search(r"[\u4e00-\u9fff]", p)]
        return cjk[0] if cjk else ENV_LABELS.get(parts[0].upper(), t)
    label = ENV_LABELS.get(t.upper(), t)
    if name and name not in (f"{label}环境", label):
        return name
    return label or name or "环境"


def _environments(src: dict) -> dict[str, list[dict]]:
    """客户 → [{product, tech_support, ops_support, instances: [{env, version, confirmed_at}]}]"""
    by_env: dict[int, list[dict]] = {}
    for n in src["ndh"]:
        if n.get("archived") == 1:
            continue
        version = _text(n.get("current_version")) or _text(n.get("platform_version"))
        confirmed = n.get("confirmed_at") if n.get("confirmed") == 1 and version else None
        by_env.setdefault(n["customer_env_id"], []).append({
            "env": env_label(n.get("env_type"), n.get("env_name")), "version": version or None,
            "confirmed_at": _date(confirmed)})
    for b in src["bi"]:
        by_env.setdefault(b["customer_env_id"], []).append({
            "env": env_label(b.get("env_type"), b.get("env_name")), "version": None, "confirmed_at": None})

    result: dict[str, dict[str, dict]] = {}
    for e in src["envs"]:
        name = _text(e.get("customer_name"))
        if not name:
            continue
        product = product_label(e.get("product_type"))
        entry = result.setdefault(name, {}).setdefault(
            product, {"product": product, "tech_support": [], "ops_support": [], "instances": []})
        for key in ("tech_support", "ops_support"):
            for person in _split(e.get(key)):
                if person not in entry[key]:
                    entry[key].append(person)
        entry["instances"] += by_env.get(e["id"], [])

    # 售后系统环境表补版本：运维门户里同一个环境没写版本的补上，没有的环境加上
    for r in src["envinfo"]:
        name = _text(r.get("simple_name"))
        version = " ".join(x for x in (_text(r.get("update_version")), _text(r.get("hotfix_version"))) if x)
        if not name or not version:
            continue
        product = product_label(r.get("product_name"))
        entry = result.setdefault(name, {}).setdefault(
            product, {"product": product, "tech_support": [], "ops_support": [], "instances": []})
        env = env_label(r.get("env_type"))
        same = [i for i in entry["instances"] if i["env"] == env]
        if any(i["version"] for i in same):
            continue
        if same:
            same[0]["version"] = version
        else:
            entry["instances"].append({"env": env, "version": version, "confirmed_at": None})

    out: dict[str, list[dict]] = {}
    for name, products in result.items():
        items = []
        for entry in products.values():
            uniq, seen = [], set()
            for i in entry["instances"]:
                key = (i["env"], i["version"])
                if key not in seen:
                    seen.add(key)
                    uniq.append(i)
            entry["instances"] = sorted(uniq, key=lambda i: (i["env"] != "生产", i["env"]))
            entry["tech_support"] = "、".join(entry["tech_support"]) or None
            entry["ops_support"] = "、".join(entry["ops_support"]) or None
            entry["tech_source"] = SOURCE_PORTAL if entry["tech_support"] else None
            entry["ops_source"] = SOURCE_PORTAL if entry["ops_support"] else None
            items.append(entry)
        order = ["有数BI", "知数", "指标平台", "数据中台"]
        out[name] = sorted(items, key=lambda x: order.index(x["product"]) if x["product"] in order else 9)
    return out


PRODUCT_LINE = {"有数BI": "BI", "知数": "BI", "指标平台": "BI", "数据中台": "BD"}


def _task_data(src: dict, aliases: dict[str, str] | None = None) -> dict[str, dict]:
    """任务表里的客户服务任务 → 客户 → {people: {产品: {tech, ops}}, lines: {产品线: 维保}}。

    - 技术支持、运维：进行中的任务的负责人（按产品）
    - 维保：这条产品线有进行中的服务任务（不算售前）就是在保，到期日取这些任务里最晚的截止日；
      只有售前任务的记为售前；没有进行中的、但有已完成的服务任务，记为过期，到期日取最后一个任务的截止日
    - aliases：任务表里的客户名 → 售后系统简称；这样的任务同时算在两个名字下
    """
    aliases = aliases or {}
    out: dict[str, dict] = {}
    for t in src.get("service_tasks", []):
        task_name = _text(t.get("customer_name"))
        if not task_name:
            continue
        due = _date(t.get("due_at"))
        running = _text(t.get("status")) == "in_progress"
        presale = _text(t.get("customer_stage")) == "售前"
        role = {"技术支持": "tech", "运维": "ops"}.get(_text(t.get("task_role")))
        who = _text(t.get("assignee"))
        # 一条任务写了几个产品（「有数BI,指标平台」）的，每个产品都算
        labels = list(dict.fromkeys(product_label(p) for p in task_products(t.get("product_type")))) or ["其他"]
        for name in {task_name, aliases.get(task_name, task_name)}:
            d = out.setdefault(name, {"people": {}, "lines": {}})
            for product in labels:
                line = PRODUCT_LINE.get(product)
                if running:
                    people = d["people"].setdefault(product, {"tech": [], "ops": []})
                    if role and who and who not in people[role]:
                        people[role].append(who)
                if line:
                    acc = d["lines"].setdefault(line, {"running": [], "presale": [], "done": []})
                    acc["presale" if running and presale else "running" if running else "done"].append(due)
    for d in out.values():
        lines = {}
        for line, acc in d["lines"].items():
            def last(dates):
                real = [x for x in dates if x]
                return max(real) if real else None
            if acc["running"]:
                status, when = "在保", last(acc["running"])
            elif acc["presale"]:
                status, when = "售前", last(acc["presale"])
            elif acc["done"]:
                status, when = "过期", last(acc["done"])
            else:
                continue
            long_term = bool(when) and int(when[:4]) >= LONG_TERM_YEAR
            lines[line] = {"line": line, "label": LINE_LABELS[line], "status": status,
                           "structure": "长期服务任务" if long_term else None,
                           "next_expire": None if long_term or status == "过期" else when,
                           "expire": None if long_term else when, "source": SOURCE_TASKS}
        d["lines"] = lines
    return out


def _task_aliases(src: dict) -> dict[str, str]:
    """任务表里的客户名 → 售后系统简称：同一个群在售后系统群绑定和任务表群对照里各只有一个名字、又不一样时。

    售后系统简称自己在任务表里就有任务的，是另一家客户，不合并（12-08：售后系统把浙通服的群也绑成「华信咨询」，
    浙通服的有数BI 技术支持、运维被算到华信咨询头上）；一个任务表客户名对到几个不同简称的，也不合并。"""
    own = {_text(t.get("customer_name")) for t in src.get("service_tasks", [])}
    bind: dict[str, set] = {}
    for r in src["bind"]:
        for key in {_text(r.get("chat_id")), _text(r.get("group_id"))}:
            if key.startswith("wr"):
                bind.setdefault(key, set()).add(_text(r["simple_name"]))
    tasks: dict[str, set] = {}
    for r in src["tasks"]:
        if _text(r.get("customer_name")):
            tasks.setdefault(_text(r["chat_id"]), set()).add(_text(r["customer_name"]))
    found: dict[str, set] = {}
    for chat_id, names in tasks.items():
        b = bind.get(chat_id, set())
        if len(names) == 1 and len(b) == 1 and names != b and next(iter(b)) not in own:
            found.setdefault(next(iter(names)), set()).add(next(iter(b)))
    return {name: next(iter(b)) for name, b in found.items() if len(b) == 1}


def _merge_people(envs: list[dict], people: dict[str, dict]) -> list[dict]:
    """技术支持、运维只认任务表（进行中的任务）；任务表里这个产品没有人的就空着，不用运维门户的旧登记
    （12-08 华信咨询：任务表没有有数BI 任务，档案却显示运维门户里的宋奔）。"""
    envs = [dict(e, tech_support=None, ops_support=None, tech_source=None, ops_source=None) for e in envs]
    by_product = {e["product"]: e for e in envs}
    for product, p in people.items():
        e = by_product.get(product)
        if e is None:
            e = {"product": product, "tech_support": None, "ops_support": None, "instances": [],
                 "tech_source": None, "ops_source": None}
            envs.append(e)
            by_product[product] = e
        if p["tech"]:
            e["tech_support"], e["tech_source"] = "、".join(p["tech"]), SOURCE_TASKS
        if p["ops"]:
            e["ops_support"], e["ops_source"] = "、".join(p["ops"]), SOURCE_TASKS
    order = ["有数BI", "知数", "指标平台", "数据中台"]
    return sorted(envs, key=lambda x: order.index(x["product"]) if x["product"] in order else 9)


def build_profiles(src: dict, now: datetime) -> list[CustomerProfile]:
    rep = {_text(r["simple_name"]): r for r in src["repurchase"] if _text(r.get("simple_name"))}
    crm = {_text(r["simple_name"]): r for r in src["crm"] if _text(r.get("simple_name"))}
    lines: dict[str, list[dict]] = {}
    for r in src["lines"]:
        name = _text(r.get("simple_name"))
        if not name:
            continue
        code = _text(r.get("product_line")).upper()
        lines.setdefault(name, []).append({
            "line": code, "label": LINE_LABELS.get(code, "产品线待定"), "status": _text(r.get("line_status")) or None,
            "structure": _text(r.get("status_struct")) or None, "next_expire": _date(r.get("next_expire_date")),
            "expire": _date(r.get("expire_date")), "source": SOURCE_OVERVIEW})
    envs = _environments(src)
    task_data = _task_data(src, _task_aliases(src))
    cluster = {_text(r["simple_name"]): _cut(r.get("cluster_type"), 40) for r in src["cluster"]
               if _text(r.get("simple_name"))}
    names = set(rep) | set(crm) | set(lines) | set(envs) | set(cluster) | set(task_data)
    names |= {_text(r["simple_name"]) for r in src["bind"]} | {_text(r["customer_name"]) for r in src["tasks"]}
    names.discard("")
    profiles = []
    for name in sorted(names):
        r, c = rep.get(name, {}), crm.get(name, {})
        t = task_data.get(name, {"people": {}, "lines": {}})
        # 维保以任务表为准；任务表里没有这条产品线的，用维保总览补
        maintenance = list(t["lines"].values()) + [m for m in lines.get(name, []) if m["line"] not in t["lines"]]
        environments = _merge_people(envs.get(name, []), t["people"])
        profiles.append(CustomerProfile(
            name=name[:100], companies=_split(r.get("cus_company")) or None,
            level=_cut(r.get("vip_level"), 20), industry=_cut(r.get("cus_industry"), 100),
            sales=_cut(_text(r.get("sale_name")) or _text(c.get("sale_name")), 60),
            purchased=_split(r.get("purchased_sku")) or None,
            business_status=_cut(c.get("bus_status"), 20),
            maintenance=sorted(maintenance, key=lambda x: (x["line"] != "BI", x["line"])) or None,
            environments=environments or None, cluster_type=cluster.get(name), synced_at=now))
    return profiles


def resolve_link(bind: list[str], tasks: list[str]) -> tuple[str | None, str | None, list[str] | None]:
    """群对应哪家客户：(客户, 来源, 候选)。

    售后系统群绑定里只有一家就用它（任务表群对照里的简称有时和售后系统不一致，以售后系统为准）；
    绑了几家时，和任务表群对照里一致的那家；还定不了就把候选列出来，等人选。
    """
    bind, tasks = sorted(set(bind)), sorted(set(tasks))
    if len(bind) == 1:
        return bind[0], "bind", None
    if len(bind) > 1:
        both = [b for b in bind if b in tasks]
        if len(both) == 1:
            return both[0], "bind", None
        return None, "bind", bind
    if len(tasks) == 1:
        return tasks[0], "tasks", None
    if len(tasks) > 1:
        return None, "tasks", tasks
    return None, None, None


def _group_names(src: dict) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """每个企业微信群在售后系统群绑定、任务表群对照里各写的是哪几家。"""
    bind: dict[str, list[str]] = {}
    for r in src["bind"]:
        for key in {_text(r.get("chat_id")), _text(r.get("group_id"))}:
            if key.startswith("wr"):
                bind.setdefault(key, []).append(_text(r["simple_name"])[:100])
    tasks: dict[str, list[str]] = {}
    for r in src["tasks"]:
        if _text(r.get("customer_name")):
            tasks.setdefault(_text(r["chat_id"]), []).append(_text(r["customer_name"])[:100])
    return bind, tasks


def _group_owners(src: dict) -> dict[str, str]:
    """能定下来是哪一家的群。服务记录里没接入工作台的群靠它对客户。"""
    bind, tasks = _group_names(src)
    found = {key: resolve_link(bind.get(key, []), tasks.get(key, []))[0] for key in bind.keys() | tasks.keys()}
    return {key: name for key, name in found.items() if name}


def apply(session: Session, src: dict, chat_ids: list[str]) -> None:
    """把读到的数据写进工作台（调用方 commit）。档案整体替换；人工选的群对应不动。"""
    now = datetime.now(timezone.utc)
    session.execute(delete(CustomerProfile))
    session.add_all(build_profiles(src, now))

    bind, tasks = _group_names(src)
    for chat_id in chat_ids:
        row = session.get(CustomerGroupLink, (Channel.WECOM, chat_id))
        if row is not None and row.source == "manual":
            continue
        customer, source, candidates = resolve_link(bind.get(chat_id, []), tasks.get(chat_id, []))
        if source is None:
            if row is not None:
                session.delete(row)
            continue
        if row is None:
            row = CustomerGroupLink(channel=Channel.WECOM, group_id=chat_id)
            session.add(row)
        row.customer, row.source, row.candidates, row.updated_by = customer, source, candidates, None

    if src.get("records"):
        _apply_records(session, src["records"], _group_owners(src))

    maint = src.get("maint_updated") or []
    _set_cursor(session, MAINT_KEY, _date(maint[0].get("at")) if maint and maint[0].get("at") else "")


RECORD_KEY = "ledger_qiyu_cursor"


def _apply_records(session, rows, owners, *, warm=False):
    existing_rows = {r.id: r for r in session.scalars(select(ServiceRecord).where(
        ServiceRecord.id.in_([int(r["id"]) for r in rows])))}
    for r in rows:
        rid = int(r["id"])
        existing = existing_rows.get(rid)
        if warm and existing:
            # 预热只补旧行的新列，不覆盖旧容器仍在维护的内容。
            existing.customer_name = owners.get(_text(r["chat_id"]))
            continue
        # 被标成闲聊、无实质内容的不要（有的没打标记，但小结里写着「无实质服务事项」）
        if _text(r.get("record_status")) not in ("", "normal") or "无实质" in _text(r.get("service_desc")):
            if existing is not None:
                session.delete(existing)
            continue
        rec = existing or ServiceRecord(id=rid)
        rec.customer_name = owners.get(_text(r["chat_id"]))
        rec.chat_id, rec.served_on = _text(r["chat_id"])[:128], (_date(r.get("date_id")) or _text(r.get("date_id"))[:10])
        rec.category, rec.staff_name = _cut(r.get("category"), 32), _cut(r.get("emp_name"), 64)
        rec.description, rec.solution = _text(r.get("service_desc")) or None, _text(r.get("solution")) or None
        rec.resolved = r.get("is_resolved")
        at = _source_time(r.get("updated_at"))
        at = at.astimezone(timezone.utc) if at else None
        if not rec.source_updated_at or rec.source_updated_at.replace(tzinfo=timezone.utc) != at:
            rec.source_updated_at = at
        if existing is None:
            session.add(rec)


def _sync_records(cur, cursor=None, *, owners=None, prune=True):
    from app.metrics.ledger_store import chunks, guarded_deletions, pages

    if owners is None:
        src = {}
        for key in ("bind", "tasks"):
            cur.execute(QUERIES[key])
            src[key] = cur.fetchall()
        owners = _group_owners(src)
    sql = RECORD_COLUMNS
    args = ()
    if cursor:
        sql += " AND updated_at >= %s"
        args = ((cursor.astimezone(SOURCE_TZ) - timedelta(hours=1)).replace(tzinfo=None),)
    else:
        sql += " AND record_status='normal'"
    high = cursor
    count = 0
    modified = False
    with db.SessionLocal() as session:
        stale = set(session.scalars(select(ServiceRecord.id))) if not cursor and prune else set()
        previous = len(stale)
        session.commit()
        for rows in pages(cur, sql, args):
            _apply_records(session, rows, owners, warm=not prune)
            if session.new or session.deleted or any(session.is_modified(r) for r in session.dirty):
                modified = True
            session.commit()
            count += len(rows)
            for row in rows:
                stale.discard(int(row["id"]))
                at = _source_time(row.get("updated_at"))
                if at and (not high or at > high):
                    high = at
        # 只能在全量正常读完后按编号清理。换版预热期间不清理旧库行。
        if not cursor and prune:
            stale = guarded_deletions("service_records", stale, previous)
            for part in chunks(stale):
                session.execute(delete(ServiceRecord).where(ServiceRecord.id.in_(part)))
                session.commit()
        _set_cursor(session, RECORD_KEY, (high or datetime(1970, 1, 1, tzinfo=timezone.utc)).isoformat())
        if modified or not cursor:
            _set_cursor(session, "ledger_records_revision", datetime.now(timezone.utc).isoformat())
        session.commit()
    return count


def reconcile_records(*, prune=True):
    if not settings.customer_db_config_file:
        return 0
    with _lock:
        conn, cur = _connect()
        try:
            return _sync_records(cur, prune=prune)
        finally:
            conn.rollback()
            conn.close()


def _set_cursor(session: Session, key: str, value: str) -> None:
    row = session.get(SyncCursor, key) or SyncCursor(key=key, value="")
    row.value = (value or "")[:128]
    session.add(row)


def _cursor(session: Session, key: str) -> str | None:
    row = session.get(SyncCursor, key)
    return row.value if row and row.value else None


_lock = threading.Lock()


def sync_once(*, raise_source_error=False) -> str:
    """同步一次，返回结果说明。没配置时什么也不做。同一时间只跑一个。"""
    if not settings.customer_db_config_file:
        return "没配置客户资料数据库，跳过"
    if not _lock.acquire(blocking=False):
        return "正在同步"
    try:
        from app.channels.wecom import single
        with db.SessionLocal() as session:
            chat_ids = list(session.scalars(
                select(Message.group_id).where(Message.channel == Channel.WECOM).distinct()))
            chat_ids = [g for g in chat_ids if not single.is_single(g)]
            value = _cursor(session, RECORD_KEY)
        try:
            src = fetch_source(datetime.fromisoformat(value) if value else None)
        except SourceError as exc:
            with db.SessionLocal() as session:
                _set_cursor(session, ERROR_KEY, str(exc))
                session.commit()
            # 定时任务需上报原始错误码，手动同步仍向调用方返回提示。
            if raise_source_error:
                raise
            log.warning("客户档案同步失败：%s", exc)
            return str(exc)
        with db.SessionLocal() as session:
            apply(session, src, chat_ids)
            _set_cursor(session, SYNCED_KEY, datetime.now(timezone.utc).isoformat())
            _set_cursor(session, ERROR_KEY, "")
            session.commit()
            ids = session.scalars(select(Message.group_id).where(Message.channel == Channel.WECOM).distinct()).all()
            for group_id in ids:
                if single.is_single(group_id):
                    link = single.resolve_customer(session, group_id)
                    if link and link.customer and link.source != 'manual':
                        single.fill_owner(session, group_id)
            session.commit()
        msg = f"同步了 {len(src['repurchase'])} 家客户资料、{src.get('record_count', len(src.get('records', [])))} 条服务记录"
        log.info("客户档案%s", msg)
        return msg
    finally:
        _lock.release()


# ---------- 给档案卡和 AI 用 ----------


def group_name(session: Session, channel: Channel, group_id: str) -> str | None:
    row = session.get(GroupName, (channel, group_id))
    if row:
        return row.name
    return session.scalar(
        select(Message.group_name).where(Message.channel == channel, Message.group_id == group_id,
                                         Message.group_name.is_not(None))
        .order_by(Message.sent_at.desc()).limit(1))


def group_lines(name: str | None) -> set[str]:
    """从群名看这个群管哪条产品线：带 BD / DB / 中台 / 平台的是数据中台，带 BI / 知数 / 指标的是有数BI。"""
    n = (name or "").upper()
    lines = set()
    if re.search(r"BD|DB|中台|平台|NDH", n):
        lines.add("BD")
    if re.search(r"BI|知数|问数|指标|有数", n):
        lines.add("BI")
    return lines


def alerts(profile: CustomerProfile | None, lines: set[str]) -> list[str]:
    """只给内部看的提醒：这个群对应产品线的维保过期或流失（任务表里没有进行中的服务任务）。"""
    if profile is None:
        return []
    out = []
    relevant = [m for m in profile.maintenance or [] if not lines or m["line"] in lines]
    for m in relevant:
        if m.get("status") not in BAD_MAINTENANCE:
            continue
        if m.get("source") == SOURCE_TASKS:
            when = f"，最后一个任务 {m['expire']} 到期" if m.get("expire") else ""
            out.append(f"{m['label']}维保过期：任务表里没有进行中的服务任务{when}")
        else:
            out.append(f"{m['label']}维保{m['status']}")
    if not relevant and profile.business_status in BAD_BUSINESS:
        out.append(f"商务状态：{profile.business_status}")
    return out


def notes_for(session: Session, channel: Channel, group_id: str, customer: str | None) -> list[CustomerNote]:
    cond = (CustomerNote.channel == channel) & (CustomerNote.group_id == group_id)
    if customer:
        cond = or_(cond, CustomerNote.customer == customer)
    return list(session.scalars(select(CustomerNote).where(cond).order_by(CustomerNote.created_at.desc())))


def recent_records(session: Session, channel: Channel, group_id: str, limit: int) -> list[ServiceRecord]:
    if channel != Channel.WECOM:
        return []
    return list(session.scalars(
        select(ServiceRecord).where(ServiceRecord.chat_id == group_id)
        .order_by(ServiceRecord.served_on.desc(), ServiceRecord.id.desc()).limit(limit)))


def record_count(session: Session, channel: Channel, group_id: str) -> int:
    if channel != Channel.WECOM:
        return 0
    return session.scalar(select(func.count(ServiceRecord.id)).where(ServiceRecord.chat_id == group_id)) or 0


def link_of(session: Session, channel: Channel, group_id: str) -> CustomerGroupLink | None:
    return session.get(CustomerGroupLink, (channel, group_id))


def sync_status(session: Session) -> dict:
    synced = _cursor(session, SYNCED_KEY)
    at = datetime.fromisoformat(synced) if synced else None
    return {"configured": bool(settings.customer_db_config_file), "synced_at": at,
            "error": _cursor(session, ERROR_KEY), "maintenance_updated_on": _cursor(session, MAINT_KEY)}


def _env_text(env: dict) -> str:
    parts = [f"{i['env']} {i['version'] or '版本未登记'}" for i in env.get("instances") or []]
    return "；".join(parts) or "环境未登记"


def summary(profile: CustomerProfile) -> str:
    """建议卡上「参考了客户档案」后面那一句：客户 + 集群类型 + 第一个登记了版本的环境。"""
    parts = [profile.name]
    if profile.cluster_type:
        parts.append(profile.cluster_type)
    for env in profile.environments or []:
        inst = next((i for i in env.get("instances") or [] if i.get("version")), None)
        if inst:
            parts.append(f"{env['product']} {inst['env']} {inst['version']}")
            break
    return " · ".join(parts)


def prompt_context(session: Session, channel: Channel, group_id: str) -> tuple[str, dict] | None:
    """生成建议时带给 AI 的客户档案（全部是内部信息），和建议卡上显示的摘要。没有可带的返回 None。"""
    link = link_of(session, channel, group_id)
    customer = link.customer if link else None
    profile = session.get(CustomerProfile, customer) if customer else None
    notes = notes_for(session, channel, group_id, customer)
    records = recent_records(session, channel, group_id, settings.customer_records_in_prompt)
    if profile is None and not notes and not records:
        return None
    lines = []
    if profile is not None:
        head = [f"客户：{profile.name}"]
        if profile.companies:
            head.append(f"签约公司 {'、'.join(profile.companies)}")
        if profile.level:
            head.append(f"等级 {profile.level}")
        lines.append("；".join(head))
        if profile.purchased:
            lines.append(f"已购产品：{'、'.join(profile.purchased)}")
        if profile.cluster_type:
            lines.append(f"集群类型：{profile.cluster_type}")
        if profile.environments:
            lines.append("环境（运维门户、售后系统登记，可能不是最新）：")
            lines += [f"- {e['product']}：{_env_text(e)}" for e in profile.environments]
        maint = [f"{m['label']} {m['status'] or '状态未知'}"
                 + (f"，最近到期 {m['next_expire'] or m['expire']}" if (m.get("next_expire") or m.get("expire")) else "")
                 + (f"（{m['source']}）" if m.get("source") else "")
                 for m in profile.maintenance or []]
        if maint or profile.business_status:
            lines.append("维保：" + "；".join(maint + ([f"商务状态 {profile.business_status}"]
                                                     if profile.business_status else [])))
    elif customer:
        lines.append(f"客户：{customer}（售后系统里还没有这家的资料）")
    team = [n for n in notes if n.kind == "note"]
    errors = [n for n in notes if n.kind == "error"]
    if team:
        lines.append("团队补充：")
        lines += [f"- {n.content}" for n in team[:10]]
    if errors:
        lines.append("技术支持指出档案里这些资料有误（以这里为准）：")
        lines += [f"- {n.content}" for n in errors[:5]]
    if records:
        lines.append("这个群最近的服务记录（以前的客服小结，只作背景）：")
        lines += [f"- {r.served_on[5:]} {r.description or r.category or ''}"
                  + (f"（{RESOLVED[r.resolved]}）" if r.resolved in RESOLVED else "") for r in records]
    shown = summary(profile) if profile is not None else (customer or "团队补充和服务记录")
    return "\n".join(lines), {"customer": customer, "summary": shown}
