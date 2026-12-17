"""维保报告的旧系统数据。运维只查五张表，群绑定别名另用客户资料只读连接。"""
import json
import re
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from functools import cache
from pathlib import Path
from stat import S_IMODE

import pymysql

from app import customers
from app.config import settings
from app.tickets.worktime import BEIJING


def _aliases():
    if not settings.customer_db_config_file:
        return {}
    try:
        conn, cur = customers._connect()
        with closing(conn):
            try:
                src = {}
                # 和客户资料同步用同样三份：售后任务那份用来排除「简称自己在任务表里有任务」的误并（见 _task_aliases）
                for key in ("bind", "tasks", "service_tasks"):
                    cur.execute(customers.QUERIES[key])
                    src[key] = cur.fetchall()
                return customers._task_aliases(src)
            finally:
                conn.rollback()
    except Exception:
        return {}


def _short(name):
    name = re.sub(r"\s+|股份|集团|有限公司|公司", "", name)
    return re.sub(r"(?:-测试|（测试）|\(测试\)|测试)$", "", name)


def _matcher(customer, profiles, aliases):
    short = _short(customer)
    names = {name: _short(name) for name in profiles}

    @cache
    def matches(name):
        if not name:
            return False
        if name == customer or name in names:
            return name == customer
        if name in aliases:
            return aliases[name] == customer
        other = _short(name)
        if not other:
            return False
        if other == short:
            return True
        if min(len(short), len(other)) < 2 or (short not in other and other not in short):
            return False
        # 短名在全部档案中只能匹配这一家，不能只看本次选择的客户。
        return {n for n, s in names.items() if len(s) >= 2 and (s in other or other in s)} == {customer}

    return matches


def _connect(**kw):
    # 单独包一层：测试只换掉这里，不能动 pymysql.connect（MySQL 测试库自己也用它连）
    return pymysql.connect(**kw)


def _read(period):
    path = Path(settings.ops_task_db_config_file)
    if not path.is_file() or S_IMODE(path.stat().st_mode) & 0o077:  # 和 ops_support.assignments._read 一样
        return None
    cfg = json.loads(path.read_text(encoding="utf-8"))
    if cfg.get("type") != "mysql" or cfg.get("readOnly") is not True or cfg.get("database") != "ops_portal_prod":
        return None
    conn = _connect(host=cfg["host"], port=int(cfg.get("port", 3306)), user=cfg["username"],
                           password=cfg["password"], database="ops_portal_prod", charset="utf8mb4",
                           cursorclass=pymysql.cursors.DictCursor, connect_timeout=10, read_timeout=60,
                           autocommit=False)
    # 旧库 DATETIME 是北京时间，不能用工作台 UTC 的 period.since / until。
    bounds = (period.start, period.end + timedelta(days=1))
    with closing(conn):
        try:
            with conn.cursor() as cur:
                for sql in ("SET SESSION TRANSACTION READ ONLY", "SET SESSION MAX_EXECUTION_TIME=60000",
                            "SET SESSION time_zone = '+08:00'", "START TRANSACTION READ ONLY"):
                    cur.execute(sql)
                cur.execute("SELECT code, name FROM ops_work_task_types")
                types = {r["code"]: r["name"] for r in cur.fetchall()}
                cur.execute("""SELECT title, task_type, customer_name, product_type, environment,
                                      actual_hours, outcome_note, COALESCE(completed_at, created_at) AS done_at
                               FROM ops_work_tasks WHERE deleted_at IS NULL AND status='completed'
                               AND COALESCE(completed_at, created_at) >= %s
                               AND COALESCE(completed_at, created_at) < %s ORDER BY done_at DESC, id""", bounds)
                ed = cur.fetchall()
                cur.execute("""SELECT title, product_type, change_type, customer_name, environment,
                                      current_version, target_version, confirmed_version,
                                      plan_start_time, actual_start_time, actual_end_time
                               FROM ops_changes WHERE status='completed'
                               AND actual_end_time >= %s AND actual_end_time < %s
                               ORDER BY actual_end_time DESC, id""", bounds)
                bi = cur.fetchall()
                cur.execute("""SELECT customer_name, environment, from_version, to_version, effective_at
                               FROM ops_ed_version_events WHERE kind='upgrade' AND result='success'
                               AND effective_at >= %s AND effective_at < %s ORDER BY effective_at DESC""", bounds)
                events = cur.fetchall()
                cur.execute("SELECT payload, created_at FROM ops_governance_items")
                return types, ed, bi, events, cur.fetchall()
        finally:
            conn.rollback()


def _environment(row, *, bi=False):
    env = (row["environment"] or "").strip()
    if bi and not env and row["customer_name"].endswith(("测试", "（测试）", "(测试)")):
        return "测试环境"
    return {"生产": "生产环境", "PROD": "生产环境", "测试": "测试环境", "TEST": "测试环境",
            "仿真": "仿真环境", "SIM": "仿真环境"}.get(env.upper(), env)


def _version(value, clean):
    # 旧系统里有「当前版本」「默认版本」这种占位，还有中文句号写的版本号
    text = clean(value).replace("。", ".")
    return text if re.search(r"\d", text) else ""


def _hours(value):
    return float(Decimal(str(value or 0)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))


def _bi_hours(row):
    start = row["actual_start_time"] or row["plan_start_time"]
    if not start:
        return 0
    hours = (row["actual_end_time"] - start).total_seconds() / 3600
    if hours <= 0 or (not row["actual_start_time"] and hours > 8):
        return 0
    return _hours(min(hours, 8))


def _day(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if isinstance(value, datetime):
        return (value.astimezone(BEIJING) if value.tzinfo else value).date()
    if isinstance(value, date):
        return value
    raise ValueError("缺少日期")


def _governance(rows, matches, period, clean):
    for row in rows:
        try:
            item = json.loads(row["payload"])
            if not isinstance(item, dict) or not isinstance(item.get("targets"), list):
                continue
            created = _day(item.get("created_at") or row["created_at"])
            closed = _day(item["closed_at"]) if item.get("closed_at") else None
            if created > period.end or (closed and closed < period.start):
                continue
            if not any(isinstance(t, dict) and not t.get("excluded") and matches(t.get("customer_name"))
                       for t in item["targets"]):
                continue
            at = closed if closed and closed <= period.end else created
            yield dict(date=at.isoformat(), title=clean(item.get("title")), kind="governance",
                       status="completed" if closed else "in_progress")
        except (TypeError, ValueError, OverflowError):
            continue


def _assemble(rows, matches, period, clean):
    types, ed, bi, events, governance = rows
    tasks, upgrades = [], []
    proactive = list(_governance(governance, matches, period, clean))
    for r in ed:
        if not matches(r["customer_name"]):
            continue
        when = _day(r["done_at"]).isoformat()
        product = r["product_type"]
        title = clean(r["title"])
        name = types.get(r["task_type"], r["task_type"])
        tasks.append(dict(date=when, type=clean(name), title=title, outcome=clean(r["outcome_note"])[:80],
                          hours=_hours(r["actual_hours"]), environment=clean(_environment(r)),
                          product="数据中台" if product == "ED平台" else clean(product)))
        kind = {"漏洞修复": "security", "集群巡检": "inspection"}.get(name)
        if not kind:  # 类型填成「运维变更」等的也按标题认
            kind = next((k for k, pattern in (("security", r"漏洞"), ("inspection", r"巡检"),
                                               ("license", r"license|授权|证书"))
                         if re.search(pattern, title, re.I)), None)
        if kind:
            proactive.append(dict(date=when, title=title, kind=kind, status="completed"))

    for r in bi:
        if not matches(r["customer_name"]):
            continue
        when = _day(r["actual_end_time"]).isoformat()
        product = clean(r["product_type"]) or "有数BI"
        env = clean(_environment(r, bi=True))
        release = r["change_type"] in ("release", "upgrade")
        name = ("BI " if product == "有数BI" else product) + ("版本升级" if release else "运维变更")
        before = _version(r["current_version"], clean)
        after = _version(r["confirmed_version"], clean) or _version(r["target_version"], clean)
        # 配置变更也记着版本号（线上 9 条里 7 条前后不同），不算升级
        upgraded = release and before and after and before != after
        # 旧系统 BI 标题多是「三花 有数BI变更」这种，升级的直接写升到哪个版本
        title = f"{product} 从 {before} 升级至 {after}" if upgraded else clean(r["title"])
        tasks.append(dict(date=when, type=name, title=title, outcome="",
                          hours=_bi_hours(r), environment=env, product=product))
        if upgraded:
            upgrades.append(dict(date=when, product=product, environment=env, from_version=before,
                                 to_version=after, source="bi"))

    for r in events:
        after = _version(r["to_version"], clean)
        # 同一版本重装/补登（线上三花 12-10 Update10→Update10）不算一次升级
        if matches(r["customer_name"]) and after and after != _version(r["from_version"], clean):
            upgrades.append(dict(date=_day(r["effective_at"]).isoformat(), product="数据中台",
                                 environment=clean(_environment(r)), from_version=_version(r["from_version"], clean),
                                 to_version=_version(r["to_version"], clean), source="ed"))

    by_type = defaultdict(list)
    for task in tasks:
        by_type[task["type"]].append(task["hours"])
    totals = [dict(type=k, count=len(v), hours=_hours(sum(v))) for k, v in by_type.items()]
    unique = {}
    for item in sorted(proactive, key=lambda r: r["date"], reverse=True):
        if item["title"]:
            unique.setdefault(item["title"], item)
    return dict(ok=True, note=None, hours=_hours(sum(r["hours"] for r in totals)),
                by_type=sorted(totals, key=lambda r: -r["hours"]),
                tasks=sorted(tasks, key=lambda r: r["date"], reverse=True),
                upgrades=sorted(upgrades, key=lambda r: r["date"], reverse=True),
                proactive=list(unique.values())[:12])


def collect(customer, profiles, period, clean):
    try:
        rows = _read(period)
        if rows is not None:
            return _assemble(rows, _matcher(customer, profiles, _aliases()), period, clean)
        note = "没配旧系统只读连接"
    except Exception:
        # 连接异常可能含有连接信息和查询原文，不能回给页面或写到报告里。
        note = "旧系统运维数据暂时读不了"
    return dict(ok=False, note=note, hours=0, by_type=[], tasks=[], upgrades=[], proactive=[])
