"""离线覆盖七鱼、运维任务、两代人工工时和客户问题比对。"""
import asyncio
import json
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from io import BytesIO
from unittest.mock import AsyncMock, Mock

import pytest
from openpyxl import load_workbook
from sqlalchemy import select
from sqlalchemy.dialects import mysql
from sqlalchemy.schema import CreateTable

from app import customers, db, main, sensitive
from app.ai import usage
from app.config import settings
from app.metrics import issues, ledger, ledger_match as match, ledger_store, report, worklog
from app.metrics.common import Period, midnight
from app.metrics.export import workbook
from app.metrics.ledger_names import matcher
from app.models import CustomerIssueLedger as L, CustomerProfile, ServiceRecord, SyncCursor, Ticket
from app.tickets.worktime import BEIJING
from tests.test_metrics import W, conversation, link, ticket

TODAY = datetime.now(BEIJING).date()
NAME = "示例证券"


@pytest.mark.parametrize("text,values", [
    ("账号密码为admin Abc@123", ["admin", "Abc@123"]), ("用户名密码：admin Abc@123", ["admin", "Abc@123"]),
    ("密码改为Abc123", ["Abc123"]), ("密码重置为 Abc@123", ["Abc@123"]), ("密码已重置：Abc@123", ["Abc@123"]),
    ("password abc123", ["abc123"]), ("pwd: x9", ["x9"]), ("账户：admin", ["admin"]), ("帐户为admin", ["admin"]),
    ("账密：admin Abc@123", ["admin", "Abc@123"]), ("账密：a/b", ["a", "b"]),
    ("账号admin，密码改为Abc123", ["admin", "Abc123"]),
    ("密码xx", ["xx"]), ("密码 yy", ["yy"]), ("用户名为 xx，密码 yy", ["xx", "yy"]),
    ("账号/密码：a/b", ["a", "b"]), ("账号／密码 zz / xx", ["zz", "xx"]),
    ("账号abc，口令为yy", ["abc", "yy"]), ("密码：xx", ["xx"]), ("密码=abc!x", ["abc"]),
    ("用户名为 demo@example.invalid，密码 tm!X", ["demo", "tm!X"]),
    ("连10.20.30.40的库", ["10.20.30.40"]), ("地址是10.20.30.40.", ["10.20.30.40"]),
    ("这个gp用户的密码已经修改了，修改为 Gp@2025x!", ["Gp@2025x!"]),
    ("root/Abc123 登录服务器", ["root", "Abc123"]), ("用 admin / x9@Yz 登录", ["admin", "x9@Yz"]),
])
def test_mask(text, values):
    masked = sensitive.mask(text)
    assert all(value not in masked for value in values)
    assert sensitive.mask(masked) == masked
    assert not sensitive.hits(masked)


@pytest.mark.parametrize("text", ["账号SSO登录失败", "账号SSO,登录失败", "账号密码错误/无法登录",
                                  "用户名LDAP同步异常", "账号ID不一致", "hive账号kerberos认证失败",
                                  "密码修改接口报错500", "密码策略8位以上", "账号密码错误无法登录", "密码改为永不过期",
                                  "重置密码后恢复", "忘记密码", "密码过期", "修改密码失败", "账号权限问题",
                                  "账号密码后恢复登录", "修改密码", "密码错误", "版本 v6.3.0.1",
                                  "root/admin 账号都不能用", "/admin/login2 页面打不开", "http://x.cn/admin/a1b2 报错"])
def test_mask_preserves(text):
    assert sensitive.mask(text) == text


def test_account_needs_password_in_same_segment():
    assert sensitive.mask("账号SSO登录失败。密码改为Abc123") == "账号SSO登录失败。密码改为[密码]"


def test_schema_and_names():
    assert L.__table__.comment and all(c.comment for c in L.__table__.columns)
    assert "COMMENT" in str(CreateTable(L.__table__).compile(dialect=mysql.dialect()))
    names = matcher([NAME, "北方银行", "北方证券", "示范集团", "示范公司"], {"旧简称": NAME})
    assert names("示例（运维）") == names("示例证券股份有限公司") == names("旧简称") == NAME
    assert names("北方") is names("示范") is names("证") is None
    assert usage.purpose_for(match.LedgerMatches) == "ledger_match"
    names = matcher(["互娱非营销", "网易有道", "陕西大数据", "上海质子医院"])
    assert names("互娱") is None and names("互娱非营销") == "互娱非营销"
    assert [names(n) for n in ("有道", "陕数", "上海质子重离子")] == ["网易有道", "陕西大数据", "上海质子医院"]


@pytest.mark.parametrize("key,day,category,keep", [
    (900000000000000001, "2026-09-22", "其他", False),
    (900000000000000000, "2026-10-21", "其他", False),
    (20000, "2026-09-16", "其他", False),
    (10000000000, "2026-01-01", "咨询", False),
    (10000999999, "2026-06-01", "其他", False),
    (123, "2026-02-01", "手工上报", False),
    (19999, "2026-09-16", None, True),
    (10000999999, "2025-12-31", "咨询", True),
    (23001, "2026-09-15", "运维", True),
    (1, None, None, False),
])
def test_segments(key, day, category, keep):
    with sqlite3.connect(":memory:") as conn:
        conn.execute("ATTACH ':memory:' AS youdatacrm")
        conn.execute("CREATE TABLE youdatacrm.filling_workhour(id, submit_date, issue_type_level1, cust_name, "
                     "product_type, description, submitter, issuse_long)")
        conn.execute("INSERT INTO youdatacrm.filling_workhour VALUES(?,?,?,NULL,NULL,NULL,NULL,NULL)",
                     (key, day, category))
        assert bool(conn.execute(worklog.FILLING).fetchall()) == keep


def filling(i=1, day=TODAY, **changes):
    return dict(id=i, cust_name=NAME, description="任务执行失败 | 已重新执行", product_type="1",
                submitter="wb.shimingyuan01@example.invalid", submit_date=day,
                issue_type_level1="排查 / 任务排查", issuse_long=30) | changes


def task(i=1, day=TODAY, **changes):
    at = datetime.combine(day, datetime.min.time())
    return dict(id=i, title="调度任务异常密码xx", task_type="code", customer_name=NAME,
                product_type="ED平台", environment="PROD", actual_hours="1.5", assignee="模拟甲",
                status="completed", created_at=at - timedelta(days=10), updated_at=at,
                completed_at=at.replace(hour=23, minute=59, second=59), deleted_at=None,
                outcome_note="用户名为 xx，密码 yy") | changes


def record(i=1, day=TODAY, **kw):
    return ServiceRecord(id=i, chat_id=kw.pop("chat_id", ""), customer_name=NAME,
                         served_on=day.isoformat(), description="调度任务异常", category="任务排查", **kw)


def write(kind, *rows):
    with db.SessionLocal() as s:
        return worklog._write(s, kind, rows, matcher([NAME]), {"code": "集群巡检"}, {"wb.shimingyuan01": "模拟乙"})


def get(key):
    with db.SessionLocal() as s:
        return s.get(L, key)


class Provider:
    def __init__(self, answer):
        self.answer = answer
        self.calls = []

    def generate(self, system, prompt, schema):
        data = json.loads(prompt)
        self.calls.append(data)
        answers = []
        for row in data["work"]:
            choice = self.answer(row, data["candidates"])
            answers.append(dict(index=row["index"], customer_service=choice != "internal",
                                same_as=choice if isinstance(choice, int) else None,
                                summary="调度任务排查", resolution="已处理"))
        return schema(matches=answers), "fake"


@pytest.fixture
def source(client, monkeypatch):
    monkeypatch.setattr(settings, "customer_db_config_file", "")
    monkeypatch.setattr(settings, "ops_task_db_config_file", "")
    with db.SessionLocal() as s:
        s.add(CustomerProfile(name=NAME))
        s.commit()
    provider = Provider(lambda row, options: next(iter(row["allowed"]), None))
    monkeypatch.setattr(match.labeling, "_provider", lambda: provider)
    return provider


def test_match_totals_report_and_delete(source):
    with db.SessionLocal() as s:
        s.add(record())
        s.commit()
    ledger.sweep()
    write("task", task(), task(2, actual_hours=1))
    write("workhour", filling())
    match.prepare()
    assert get("task:1").skip_reason == "checking"
    assert match.sweep() == 1
    assert get("task:1").summary.startswith("调度任务异常") and get("task:1").environment == "生产环境"
    assert "xx" not in get("task:1").summary and "yy" not in get("task:1").resolution
    assert get("task:1").window_start == TODAY - timedelta(days=7)
    assert get("workhour:1").summary == "调度任务排查"
    assert get("record:1").work_minutes == 180
    assert match.sweep() == 0
    with db.SessionLocal() as s:
        data, rows, _ = report.collect(s, NAME, Period(TODAY, TODAY), True)
        assert len(rows) == 1 and rows[0]["work_minutes"] == 180
        assert data["issues"]["task_linked"] == [{"key": "任务排查", "count": 1}]
        assert report.support_hours(data, data["standards"]) == 0 and data["ops"]["hours"] == 2.5
        s.delete(s.get(ServiceRecord, 1))
        s.commit()
    ledger.sweep()
    match.sweep()
    assert all(get(key).counted for key in ("task:1", "task:2", "workhour:1"))


def settle(source, *answers):
    """按顺序回答「办完没有」，每项是 (没办完的部分, 办完没有, 处理结果)，最后一项一直用下去。"""
    plain, asked = source.generate, []

    def generate(system, prompt, schema):
        if schema is not match.Settlement:
            return plain(system, prompt, schema)
        asked.append(json.loads(prompt))
        answer = answers[min(len(asked), len(answers)) - 1]
        if answer is None:
            raise RuntimeError("模拟超时")
        return schema(left=answer[0], settled=answer[1], resolution=answer[2]), "fake"
    source.generate = generate
    return asked


def full():
    ledger._sync(True, {})


DONE = ("", True, "已完成生产环境组件部署，密码改为Abc123")


def test_finished_task_settles_issue(source):
    with db.SessionLocal() as s:
        s.add_all([record(resolved=0, solution="暂无后续"), record(2, day=TODAY - timedelta(days=30), resolved=0)])
        s.commit()
    ledger.sweep()
    asked = settle(source, DONE)
    write("task", task())
    assert match.sweep() == 2
    assert len(asked) == 2 and asked[0]["issue"]["status"] == "待跟进" and len(asked[0]["tasks"]) == 1
    assert "xx" not in json.dumps(asked, ensure_ascii=False)
    row = get("record:1")
    assert (row.status, row.resolution) == ("已解决", "已完成生产环境组件部署，密码改为[密码]")
    assert (row.original_status, row.original_resolution, row.work_minutes) == ("待跟进", "暂无后续", 90)
    assert get("record:2").status == "待跟进" and get("record:2").settle_key is None
    # 状态改过以后不能当成来源或候选变了，否则每轮都重写、重问。
    synced = row.synced_at
    full()
    assert match.sweep() == 0 and get("record:1").status == "已解决" and get("record:1").synced_at == synced
    with db.SessionLocal() as s:
        items = issues.preview(s, Period(TODAY, TODAY), NAME)["items"]
        assert [(i["status"], i["resolution"]) for i in items] == [("已解决", "已完成生产环境组件部署，密码改为[密码]")]
        s.get(ServiceRecord, 1).staff_name = "模拟丙"  # 和办没办完无关的字段，不用重问
        s.commit()
    full()
    assert (get("record:1").handler, get("record:1").status) == ("模拟丙", "已解决")
    with db.SessionLocal() as s:
        s.get(ServiceRecord, 1).solution = "等待窗口"
        s.commit()
    full()
    row = get("record:1")
    assert (row.status, row.resolution, row.settled) == ("待跟进", "等待窗口", None)
    match.sweep()
    assert get("record:1").status == "已解决"
    write("task", task(deleted_at=datetime.now()))
    row = get("record:1")
    assert (row.status, row.resolution, row.work_minutes, row.settle_key) == ("待跟进", "等待窗口", None, None)


@pytest.mark.parametrize("answers,times", [
    ([("", False, "已部署")], 1), ([("分批下线还没做完", True, "已扩容")], 1), ([("", True, " ")], 1),
    ([DONE, ("影响还在评估", False, "")], 2),
])
def test_doubtful_settlement_keeps_status(source, answers, times):
    with db.SessionLocal() as s:
        s.add(record(resolved=2, solution="暂无后续"))
        s.commit()
    ledger.sweep()
    asked = settle(source, *answers)
    write("task", task())
    match.sweep()
    assert len(asked) == times and get("record:1").settled is False
    assert (get("record:1").status, get("record:1").resolution) == ("部分解决", "暂无后续")
    full()
    assert match.sweep() == 0


@pytest.mark.parametrize("kind,changes,resolved", [
    ("task", dict(status="in_progress"), 0), ("workhour", {}, 0), ("task", {}, 1), ("task", {}, None)])
def test_settlement_not_asked(source, kind, changes, resolved):
    with db.SessionLocal() as s:
        s.add(record(resolved=resolved))
        s.commit()
    ledger.sweep()
    asked = settle(source, DONE)
    write(kind, (task if kind == "task" else filling)(**changes))
    match.sweep()
    assert get(kind + ":1").skip_reason == "duplicate" and not asked and get("record:1").settle_key is None


def test_settlement_failure_and_older_merges(source):
    with db.SessionLocal() as s:
        s.add(record(day=TODAY - timedelta(days=40), resolved=0))
        s.commit()
    ledger.sweep()
    asked = settle(source, None)
    write("task", task(day=TODAY - timedelta(days=40)))
    for _ in range(4):
        match.sweep()
    assert len(asked) == 3 and get("record:1").settled is False and get("task:1").skip_reason == "duplicate"
    with db.SessionLocal() as s:  # 上线这个判断以前并好的样子
        row = s.get(L, "record:1")
        row.settled = row.original_status = row.settle_key = None
        s.commit()
    db.init_db()
    assert get("record:1").original_status == "待跟进"
    calls = len(source.calls)
    settle(source, DONE)
    full()
    assert match.sweep() == 1
    # 只补问办完没有，不重新判重，工时一直在。
    assert len(source.calls) == calls and get("record:1").status == "已解决" and get("record:1").work_minutes == 90


def test_failed_rows_are_retried_alone(source):
    with db.SessionLocal() as s:
        s.add(record())
        s.commit()
    ledger.sweep()
    write("workhour", *(filling(i, description=f"模拟任务异常{i}") for i in range(3)))
    fine, source.answer = source.answer, Mock(side_effect=RuntimeError("模拟超时"))
    assert match.sweep() == 1
    source.answer = fine
    assert match.sweep() == 3 and all(len(c["work"]) == 1 for c in source.calls[1:])


def test_late_candidate_and_changed_key(source):
    write("workhour", filling())
    match.sweep()
    assert get("workhour:1").counted
    with db.SessionLocal() as s:
        s.add(record())
        s.commit()
    ledger.sweep()
    source.answer = lambda *_: None
    assert match.sweep() == 1 and get("workhour:1").counted
    source.answer = lambda *_: "internal"
    with db.SessionLocal() as s:
        s.get(L, "record:1").summary = "另一个问题"
        s.commit()
    assert match.sweep() == 1 and get("workhour:1").skip_reason == "internal"
    assert write("workhour", filling()) == 0
    assert match.sweep() == 0


def test_failure_and_missing_connections(source, monkeypatch):
    with db.SessionLocal() as s:
        s.add(record())
        s.commit()
    ledger.sweep()
    write("workhour", filling())
    assert worklog.sync_once() == {}
    match.prepare()
    with monkeypatch.context() as m:
        m.setattr(match.labeling, "_provider", lambda: None)
        assert match.sweep() == 0 and get("workhour:1").counted
    source.answer = Mock(side_effect=RuntimeError("模拟失败"))
    for _ in range(3):
        assert match.sweep() == 1
    assert get("workhour:1").counted and get("workhour:1").match_tries == 3
    assert match.sweep() == 0


def test_split_and_limit(source):
    with db.SessionLocal() as s:
        s.add_all(record(i) for i in range(27))
        s.commit()
    ledger.sweep()
    write("workhour", *(filling(i, description=f"模拟任务异常{i}") for i in range(11)))
    source.answer = lambda row, options: None if len(options) == 25 else 1
    assert match.sweep(limit=1) == 1
    assert len(source.calls[0]["work"]) == 10 and len(source.calls[0]["candidates"]) == 25
    for _ in range(3):
        match.sweep()
    assert all(get(f"workhour:{i}").skip_reason == "duplicate" for i in range(11))


def test_records_rebind_and_ticket(source):
    with db.SessionLocal() as s:
        s.add_all([link(customer=NAME), record(chat_id="a"), record(2, day=TODAY - timedelta(days=1), chat_id="a"),
                   ticket("X1", customer="另一个", channel=W, group_id="a")])
        conversation(s, start=midnight(TODAY))
        s.commit()
    ledger.sweep()
    assert get("record:1").skip_reason == "taken_over"
    assert get("record:2").counted
    with db.SessionLocal() as s:
        t = s.scalar(select(Ticket))
        key = "ticket:" + str(t.id)
        t.status, t.ep_number, t.solution = "closed", "E2", "完成"
        s.commit()
    ledger.sweep()
    assert get(key).status == "已解决" and get(key).ep_numbers == "E2" and get(key).resolution == "完成"
    with db.SessionLocal() as s:
        s.get(ledger.CustomerGroupLink, (W, "a")).customer = "新绑定"
        s.commit()
    ledger.sweep()
    assert get("record:2").customer == get(key).customer == "新绑定"


def test_sweep_touches_only_changed_groups(source, monkeypatch):
    """平时只处理新改的行和变了的群，不把几万条旧记录全过一遍。"""
    from app.models import ConversationIssue, GroupName
    old = datetime(2026, 1, 5, tzinfo=BEIJING)
    with db.SessionLocal() as s:
        s.add_all([link("a", customer=NAME), link("b", customer=NAME),
                   *(record(i, day=TODAY - timedelta(days=9), chat_id="ab"[i % 2],
                            source_updated_at=old + timedelta(days=i))
                     for i in range(6))])
        for days, gid in enumerate("ba"):
            conv = conversation(s, gid, start=midnight(TODAY - timedelta(days=3)))
            s.add(ConversationIssue(conversation_id=conv.id, channel=W, group_id=gid, seq=1, customer=NAME,
                                    first_at=conv.opened_at, last_at=conv.opened_at, summary="打开报表失败",
                                    product="有数BI", resolved="resolved", created_at=old + timedelta(days=days)))
        s.commit()
    ledger.sweep()
    saved, original = [], ledger._save_rows
    monkeypatch.setattr(ledger, "_save_rows", lambda s, values: saved.extend(v["id"] for v in values) or original(s, values))

    def sweep(change):
        with db.SessionLocal() as s:
            change(s)
            s.commit()
        saved.clear()
        ledger.sweep()
        assert ledger.sweep() == {}
        return sorted(saved)

    def update(s):
        s.get(ServiceRecord, 2).solution = "补充结果"
        s.get(ServiceRecord, 2).source_updated_at = datetime.now(BEIJING)
    assert sweep(update) == ["record:2", "record:5"]  # 5 号是上次的最后一条，在重叠时段里
    assert get("record:2").resolution == "补充结果"
    # 刚改过的 2 号仍在重叠时段里，另外只有换了绑定的那个群。
    rows = sweep(lambda s: setattr(s.get(ledger.CustomerGroupLink, (W, "b")), "customer", "新绑定"))
    assert [r for r in rows if r.startswith("record:")] == ["record:1", "record:2", "record:3", "record:5"]
    assert sum(r.startswith("issue:") for r in rows) == 2  # b 群的，加上时间最近的那条
    assert get("record:1").customer == "新绑定" and get("record:0").customer == NAME
    # 改名成测试群的不再算，原表删掉的跟着删。
    sweep(lambda s: s.add(GroupName(channel=W, group_id="b", name="测试1群-外部客户")))
    assert get("record:1") is None and get("record:0")
    assert not issues.preview(db.SessionLocal(), Period(TODAY - timedelta(days=30), TODAY), "新绑定")["items"]

    def drop(s):
        s.delete(s.get(ServiceRecord, 0))
        customers._set_cursor(s, "ledger_records_revision", "删了一条")
    sweep(drop)
    assert get("record:0") is None and get("record:4")


def test_parallel_match(source):
    with db.SessionLocal() as s:
        s.add_all(record(i, day=TODAY - timedelta(days=i * 9)) for i in range(5))
        s.commit()
    ledger.sweep()
    write("workhour", *(filling(i, day=TODAY - timedelta(days=i * 9), description=f"模拟任务异常{i}") for i in range(5)))
    assert match.sweep(limit=3, workers=3) == 3
    assert match.sweep(workers=3) == 2
    assert all(get(f"workhour:{i}").duplicate_of == f"record:{i}" for i in range(5))


def test_flags_export_and_unknown(source):
    write("task", task())
    write("workhour", filling())
    with db.SessionLocal() as s:
        p = Period(TODAY, TODAY)
        data = issues.preview(s, p, NAME)
        assert data["summary"]["unknown"] == data["summary"]["tasks"] == data["summary"]["workhours"] == 1
        assert len(issues.preview(s, p, NAME, tasks=False)["items"]) == 1
        assert not issues.preview(s, p, NAME, records=False)["items"]
        assert issues.customer_list(s, p, "")["customers"][0]["records"] == 2
        sheet = load_workbook(BytesIO(workbook(data, set(), True))).active
        assert "另有 1 个只登记了服务工时" in sheet["A2"].value
        assert {sheet["I4"].value, sheet["I5"].value} == {"已解决", "—"}
    stats = dict(total=10, resolved=1, partial=0, unknown=9, positive_feedback=0,
                 first_response_count=0, first_response_median=None)
    assert "resolve" not in report.default_hidden(dict(issues=stats))


class SourceCursor:
    def __init__(self):
        self.connection = Mock()
        self.tasks = [task()]
        self.manual = [dict(id=2, title="人工登记的故障", time_note="已恢复密码 yy", visitor=NAME, agent="模拟甲",
                            start_time=f"{TODAY} 00:00:00", work_duration_sec=1500, updated_at=None)]
        self.filled = [filling(), filling(2), filling(3, description="反馈异常\n已确认", cust_name="内部-学习"),
                       filling(4, description="问题处理"), filling(5, description="数据源创建异常", cust_name="待建档")]
        self.calls = []
        self.fail = False

    def execute(self, sql, args=()):
        self.calls.append((sql, args))
        if "ops_work_task_types" in sql:
            self.data = [dict(code="code", name="集群巡检")]
        elif "SELECT DISTINCT" in sql:
            self.data = [dict(created_by_email="demo@example.invalid", created_by_name="模拟丙")]
        elif "ops_work_tasks" in sql:
            self.data = self.tasks
        elif "workhours_issues" in sql:
            assert "source_type='manual'" in sql and "Super Admin" in sql
            self.data = self.manual
        else:
            assert "youdatacrm.filling_workhour" in sql
            if self.fail and "id > %s" in sql:
                raise OSError("模拟中断")
            self.data = self.filled
        if "id > %s" in sql:
            self.data = [r for r in self.data if r["id"] > args[-1]]

    def fetchall(self):
        return self.data[:ledger_store.BATCH]


@pytest.fixture
def external(source, monkeypatch):
    cur = SourceCursor()

    @contextmanager
    def readonly():
        yield cur

    monkeypatch.setattr(worklog.report_ops, "readonly", readonly)
    monkeypatch.setattr(settings, "ops_task_db_config_file", "fake")
    return cur


def test_rebuild_twice_and_diffs(external, source, monkeypatch):
    monkeypatch.setattr(ledger_store, "BATCH", 2)
    with db.SessionLocal() as s:
        s.add(record())
        s.commit()
    ledger.rebuild()
    assert not source.calls
    assert get("workhour:1").handler == "史明源"
    assert get("workhour:2").duplicate_of == "workhour:1"
    assert get("workhour:3").skip_reason == "internal"
    assert get("workhour:4").skip_reason == "vague"
    assert get("workhour:5").skip_reason == "no_customer"
    manual = get("manual:2")
    assert manual.source == "workhour" and manual.product == "" and manual.work_minutes == 25
    assert manual.handler == "模拟甲" and "yy" not in manual.resolution
    assert get("workhour:1").original_resolution == "已重新执行"
    with db.SessionLocal() as s:
        snapshot = s.execute(select(L.__table__).order_by(L.id)).all()
    assert not any(ledger.rebuild().values())
    with db.SessionLocal() as s:
        assert snapshot == s.execute(select(L.__table__).order_by(L.id)).all()
        s.add(CustomerProfile(name="待建档"))
        s.commit()
    ledger.sweep()
    assert get("workhour:5").customer == "待建档"
    external.tasks[0]["actual_hours"] = 2
    external.manual.clear()
    external.filled[0]["issuse_long"] = 55
    worklog.sync_once()
    assert get("task:1").work_minutes == 120 and get("manual:2") is None
    assert get("workhour:1").work_minutes == 55
    query, args = next((q, a) for q, a in external.calls if "updated_at >=" in q)
    assert args[0] == external.tasks[0]["updated_at"] - timedelta(hours=1)
    assert any("submit_date >= %s" in q for q, _ in external.calls)
    external.tasks[0]["deleted_at"] = datetime.now()
    external.filled.pop(0)
    worklog.sync_once(full=True)
    assert get("task:1") is None and get("workhour:1") is None and get("workhour:2").counted


def test_interrupted_full_read_does_not_prune(external, monkeypatch, caplog):
    monkeypatch.setattr(ledger_store, "BATCH", 2)
    worklog.sync_once(full=True)
    external.fail = True
    external.filled = external.filled[:2]
    external.filled[0]["issuse_long"] = 45
    assert worklog.sync_once(full=True) is None
    assert get("workhour:1").work_minutes == 45 and get("workhour:5") is not None
    assert NAME not in caplog.text and "任务执行失败" not in caplog.text


def test_qiyu_full_and_incremental(source, monkeypatch):
    monkeypatch.setattr(ledger_store, "BATCH", 2)
    at = datetime(2026, 11, 20, 12)
    owners = {"wr1": NAME}
    rows = [dict(id=i, chat_id="wr1", date_id="2026-11-20", record_status="normal",
                 service_desc="排查调度失败", updated_at=at) for i in (1, 2, 3)]
    cur = Mock()
    # 没给群对应的客户时现读群绑定。两列没有权限读，查询里不能出现。
    cur.fetchall.side_effect = [[dict(chat_id="wr1", group_id="", simple_name=NAME)], [], rows[:2], rows[2:]]
    customers._sync_records(cur)
    sql = cur.execute.call_args.args[0]
    assert "LEFT(chat_id, 2) = 'wr'" in sql and "simple_name" not in sql and "source_system" not in sql
    with db.SessionLocal() as s:
        assert s.get(ServiceRecord, 1).chat_id == "wr1" and s.get(ServiceRecord, 1).customer_name == NAME
        cursor = datetime.fromisoformat(customers._cursor(s, customers.RECORD_KEY))
    cur.fetchall.side_effect = [rows[:2], OSError()]
    with pytest.raises(OSError):
        customers._sync_records(cur, owners=owners)
    with db.SessionLocal() as s:
        assert s.get(ServiceRecord, 3)
    cur.fetchall.side_effect = [[dict(rows[0], record_status="excluded_daily_chat")]]
    customers._sync_records(cur, cursor, owners=owners)
    assert cur.execute.call_args.args[1][0] == at - timedelta(hours=1)
    with db.SessionLocal() as s:
        assert s.get(ServiceRecord, 1) is None
    cur.fetchall.side_effect = [rows[:1]]
    customers._sync_records(cur, owners=owners)
    with db.SessionLocal() as s:
        assert list(s.scalars(select(ServiceRecord.id))) == [1]


@pytest.mark.parametrize("raw,expected", [("咨询 / 产品咨询", "产品咨询"), ("任务排查", "任务排查"),
                                           ("客户服务 / 运维 / 问题排查", "产品排查"), (None, "其他")])
def test_category(raw, expected):
    assert worklog.category(raw) == expected


def test_late_ticket_and_relabel(source):
    from types import SimpleNamespace
    from app.models import ConversationIssue
    with db.SessionLocal() as s:
        s.add(link(customer=NAME))
        at = midnight(TODAY)
        conv = conversation(s, start=at)
        meta = SimpleNamespace(id=conv.id, channel=W, group_id="a", attempts=0, signature=None)
        issue = ConversationIssue(conversation_id=conv.id, channel=W, group_id="a", seq=1, first_at=at, last_at=at,
                                  customer=NAME, summary="打开报表失败", product="有数BI", resolved="resolved")
        match.labeling._save(s, meta, NAME, "initial", "ok", [issue])
        iid = "issue:" + str(issue.id)
        assert get(iid).counted
        ledger.sweep()
        t = ticket("X2", channel=W, group_id="a", conversation_id=conv.id, created_at=at)
        s.add(t)
        s.commit()
        tid = "ticket:" + str(t.id)
        ledger.sweep()
        assert get(tid).duplicate_of == iid and get(tid).skip_reason == "linked"
        t.ep_number = "EP2"
        s.commit()
        ledger.sweep()
        assert get(iid).ep_numbers == "EP2"
        write("task", task())
        match.sweep()
        assert get(iid).work_minutes == 90
        match.labeling._save(s, meta, NAME, "changed", "skip")
        assert get(iid) is None and get("task:1").duplicate_of is None
        ledger.sweep()
        assert get(tid).counted and get("task:1").counted


def test_old_version_warmup(source):
    with db.SessionLocal() as s:
        s.add_all([record(1), record(2)])
        s.commit()
    cur = Mock()
    cur.fetchall.return_value = [dict(id=i, chat_id="wr1", date_id=TODAY.isoformat(),
                                      service_desc="新小结", updated_at=datetime.now()) for i in (2, 3)]
    customers._sync_records(cur, owners={"wr1": "补充简称"}, prune=False)
    with db.SessionLocal() as s:
        assert s.get(ServiceRecord, 1)
        assert s.get(ServiceRecord, 2).description == "调度任务异常"
        assert s.get(ServiceRecord, 2).customer_name == "补充简称"
        assert s.get(ServiceRecord, 3).description == "新小结"


def test_before_start_and_invalidated_target(source):
    old = date(2025, 9, 7)
    with db.SessionLocal() as s:
        s.add_all([record(day=old), record(2, day=TODAY - timedelta(days=7), chat_id="a")])
        s.commit()
    ledger.sweep()
    write("workhour", filling(day=old))
    write("task", task())
    assert match.sweep() == 1 and get("workhour:1").counted
    assert get("task:1").duplicate_of == "record:2"
    with db.SessionLocal() as s:
        conversation(s, start=midnight(TODAY - timedelta(days=7)))
        s.commit()
    ledger.sweep()
    assert get("record:2").skip_reason == "taken_over"
    assert get("task:1").counted and get("record:2").work_minutes is None


def test_actual_old_schema_rebuild(source):
    from sqlalchemy import inspect, text
    if db.engine.dialect.name != "sqlite":
        pytest.skip("只在独立内存库模拟旧结构")
    with db.engine.begin() as conn:
        L.__table__.drop(conn)
        conn.execute(text("ALTER TABLE service_records DROP COLUMN customer_name"))
    ledger.rebuild()
    assert inspect(db.engine).has_table(L.__tablename__)
    assert "customer_name" in {c["name"] for c in inspect(db.engine).get_columns("service_records")}


@pytest.mark.parametrize("target", [None, "不存在"])
def test_alias_stops_fuzzy_match(target):
    resolve = matcher(["中金", NAME], {"示例": target})
    assert resolve("中金所") is resolve("示例") is resolve("示例（运维）") is None
    assert resolve("示例证券集团") == NAME


@pytest.mark.parametrize("text,answer", [
    ("1. xxx\n2. xxx\n3. xxx", ""), ("1. xxx\n2. xxx", ""), ("问题\n  （二）事项", ""),
    ("问题\n- 事项", ""), ("问题\n• 事项", ""), ("问题\n二、事项", ""), ("问题\n操作\n结果", ""),
    ("问题。已恢复", ""), ("问题\r\n\r\n已恢复", "已恢复"), ("问题｜1. 操作\n2. 确认", "1. 操作\n2. 确认"),
])
def test_description_parts(text, answer):
    values = worklog._values("workhour", filling(description=text), {}, {})
    assert values["original_summary"] == ("问题" if answer else text)
    assert values["original_resolution"] == answer


@pytest.mark.parametrize("description,reply,expected", [
    ("执行异常。重新执行后恢复", "密码改为Abc123，" + "已恢复" * 30, ("密码改为[密码]，" + "已恢复" * 30)[:80]),
    ("执行异常 | 已重新执行", " ", "已重新执行"),
    ("执行异常 | 已重新执行", "重新执行后恢复", "重新执行后恢复"),
])
def test_model_resolution(source, monkeypatch, description, reply, expected):
    write("workhour", filling(description=description))
    decision = match.Decision(index=1, same_as=None, customer_service=True, summary="执行异常", resolution=reply)
    monkeypatch.setattr(match, "_call", lambda *args: {1: decision})
    assert match.sweep() == 1
    assert get("workhour:1").resolution == expected


def test_alias_outage_preserves_merge_and_cursors(external, monkeypatch):
    ops = worklog.report_ops
    assert ops._aliases() == {}
    external.tasks[0]["customer_name"] = "旧称"
    with db.SessionLocal() as s:
        s.add(record())
        s.commit()
    with monkeypatch.context() as m:
        m.setattr(ops, "_aliases", lambda: {"旧称": NAME})
        ledger.sweep()
        worklog.sync_once()
        match.sweep()
    assert get("task:1").duplicate_of == "record:1"

    def snapshot():
        with db.SessionLocal() as s:
            return [s.execute(select(model.__table__).order_by(key)).all()
                    for model, key in [(L, L.id), (SyncCursor, SyncCursor.key)]]

    before = snapshot()
    with db.SessionLocal() as s:
        s.add(CustomerProfile(name="新档案"))
        s.commit()
    with monkeypatch.context() as m:
        m.setattr(settings, "customer_db_config_file", "fake")
        m.setattr(customers, "_connect", Mock(side_effect=customers.SourceError("模拟失败")))
        assert ops._aliases() is None
        assert ledger.sweep()["aliases_failed"] and ledger.reconcile()["aliases_failed"]
        assert worklog.sync_once(full=True) is None
        assert snapshot() == before
        m.setattr(ops, "_read", lambda period: ({}, [task(done_at=TODAY)], [], [], []))
        result = ops.collect(NAME, [NAME], Period(TODAY, TODAY), str)
        assert result["ok"] and len(result["tasks"]) == 1
    monkeypatch.setattr(ops, "_aliases", lambda: {"旧称": NAME})
    assert "remapped" in ledger.sweep()
    assert get("task:1").duplicate_of == "record:1"
    assert ledger.sweep() == {}


@pytest.mark.parametrize("failure,note", [(None, "没配旧系统只读连接"), (OSError(), "旧系统运维数据暂时读不了")])
def test_report_partial_failure(source, monkeypatch, failure, note):
    ops = worklog.report_ops
    monkeypatch.setattr(ops, "_read", Mock(side_effect=failure, return_value=None))
    result = ops.collect(NAME, [NAME], Period(TODAY, TODAY), str, [task(done_at=TODAY)])
    assert not result["ok"] and result["note"] == note
    assert len(result["tasks"]) == 1 and result["hours"] == 1.5


@pytest.mark.parametrize("existing,missing,blocked", [(201, 200, False), (1005, 201, False), (1004, 201, True)])
def test_prune_threshold(existing, missing, blocked):
    stale = set(range(missing))
    assert ledger_store.guarded_deletions("task", stale, existing) == (set() if blocked else stale)


@pytest.mark.parametrize("kind,attr", [("task", "tasks"), ("manual", "manual"), ("workhour", "filled")])
def test_guard_per_source(external, caplog, kind, attr):
    sample = getattr(external, attr)[0]
    setattr(external, attr, [dict(sample, id=i) for i in range(1, 203)])
    worklog.sync_once(full=True)
    other = "manual" if kind != "manual" else "workhour"
    getattr(external, "manual" if other == "manual" else "filled").clear()
    field = "description" if kind == "workhour" else "title"
    setattr(external, attr, [dict(sample, id=i, **{field: "变更后的问题标题"}) for i in (2, 999)])
    caplog.clear()
    assert worklog.sync_once(full=True)[kind] == 2
    assert get(kind + ":1") and get(kind + ":999")
    assert get(kind + ":2").original_summary == "变更后的问题标题"
    assert get(other + (":2" if other == "manual" else ":1")) is None
    assert caplog.messages == [f"{kind} 已有 202 条，消失 201 条，跳过删除"]


def test_bad_date_and_same_person_two_spellings(external, caplog):
    """填成 2024-09-00 的只跳过那一条；两张工时表里一边写姓名一边写邮箱前缀，还是同一条。"""
    external.filled = [filling(1, "2024-09-00"), filling(2, submitter="wb.moni@example.invalid", description="报表|已恢复")]
    external.manual = [dict(external.manual[0], id=1, agent="模拟丁", title="报表", time_note="已恢复")]
    assert worklog.sync_once(full=True)
    assert get("workhour:1") is None and "workhour 有 1 条日期无效，跳过" in caplog.text
    assert get("manual:1").counted and get("workhour:2").duplicate_of == "manual:1"
    assert get("workhour:2").handler != get("manual:1").handler
    assert not any(worklog.sync_once(full=True).values())


def test_local_rows_are_masked(source):
    with db.SessionLocal() as s:
        row = record()
        row.description, row.solution = "服务器10.20.30.40连不上", "初始密码Abc@123已发"
        s.add_all([row, ticket("X9", customer=NAME, channel=W, group_id="a", title="登录10.20.30.41失败")])
        s.commit()
    ledger.sweep()
    assert get("record:1").summary == "服务器[IP]连不上" and "Abc@123" not in get("record:1").resolution
    with db.SessionLocal() as s:
        assert s.scalar(select(L.summary).where(L.source == "ticket")) == "登录[IP]失败"


def test_empty_source_and_reloaded_ids(external, caplog):
    external.tasks = [task(i) for i in range(1, 202)]
    worklog.sync_once(full=True)
    external.tasks.clear()
    caplog.clear()
    assert worklog.sync_once(full=True)["task"] == 0
    assert get("task:1") and get("task:201")
    # 若把这一轮新插入的编号算入分母，消失比例会被稀释到 20%。
    external.tasks = [task(i) for i in range(202, 1006)]
    assert worklog.sync_once(full=True)["task"] == 804
    assert get("task:1") and get("task:1005")
    assert caplog.messages == ["task 已有 201 条，消失 201 条，跳过删除"] * 2


def test_guard_records(source, caplog):
    with db.SessionLocal() as s:
        s.add_all(record(i) for i in range(1, 203))
        s.commit()
    cur = Mock()
    cur.fetchall.return_value = [dict(id=i, chat_id="wr1", date_id=TODAY.isoformat(),
                                      service_desc="重新排查") for i in (2, 999)]
    caplog.clear()
    customers._sync_records(cur, owners={})
    with db.SessionLocal() as s:
        assert s.get(ServiceRecord, 1) and s.get(ServiceRecord, 999)
        assert s.get(ServiceRecord, 2).description == "重新排查"
    assert caplog.messages == ["service_records 已有 202 条，消失 201 条，跳过删除"]


@pytest.mark.parametrize("error", [None, customers.SourceError("错误码 1045"), ValueError("模拟 SQL 参数")])
def test_hourly_customer_logging(source, monkeypatch, caplog, error):
    monkeypatch.setattr(main.log, "propagate", True)
    monkeypatch.setattr(settings, "customer_db_config_file", "fake" if error else "")
    monkeypatch.setattr(settings, "ops_task_db_config_file", "fake")
    sync, work, fail, ok = Mock(side_effect=error), Mock(return_value={}), Mock(), Mock()
    if error is None:
        monkeypatch.setattr(customers, "sync_once", sync)
    else:
        monkeypatch.setattr(customers, "fetch_source", sync)
    monkeypatch.setattr(worklog, "sync_once", work)
    monkeypatch.setattr(main.monitor, "note_error", fail)
    monkeypatch.setattr(main.monitor, "note_ok", ok)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(main._sync_customers())
    work.assert_called_once_with()
    ok.assert_called_once_with("worklog_sync")
    if error is None:
        sync.assert_not_called()
        fail.assert_not_called()
    elif isinstance(error, customers.SourceError):
        fail.assert_called_once_with("customers_sync", error)
        with db.SessionLocal() as s:
            assert customers._cursor(s, customers.ERROR_KEY) == str(error)
        assert "错误码 1045" in caplog.text and caplog.records[-1].exc_info
    else:
        assert "ValueError" in caplog.text and "模拟 SQL 参数" not in caplog.text
        assert str(fail.call_args.args[1]) == "ValueError"


def test_label_error_type(source, monkeypatch, caplog):
    labeling = match.labeling
    monkeypatch.setattr(settings, "metrics_label_batch", 1)
    monkeypatch.setattr(labeling, "_pending", lambda *args: [(Mock(id="test"), [], "")])
    monkeypatch.setattr(labeling, "_label", Mock(side_effect=ValueError("模拟 SQL 参数")))
    assert labeling.sweep() == 1
    assert "ValueError" in caplog.text and "模拟 SQL 参数" not in caplog.text


@pytest.mark.parametrize("loop,step,message", [
    (main._metrics_sweep, "sweep", "客户问题巡检失败"),
    (main._ledger_daily, "reconcile", "客户问题每日核对失败"),
    (main._metrics_sweep, "sweep", None),
])
def test_scheduled_ledger_errors(source, monkeypatch, caplog, loop, step, message):
    monkeypatch.setattr(main.log, "propagate", True)
    monkeypatch.setattr(settings, "metrics_label_seconds", 1)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=[None, asyncio.CancelledError]))
    monkeypatch.setattr(match.labeling, "sweep", Mock())
    monkeypatch.setattr(main.metrics, "warm", Mock())
    monkeypatch.setattr(match, "sweep", Mock())
    failure = ValueError("模拟 SQL 参数") if message else None
    monkeypatch.setattr(ledger, step, Mock(side_effect=failure, return_value={"aliases_failed": 1}))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(loop())
    if message:
        assert message + "：ValueError" in caplog.text and "模拟 SQL 参数" not in caplog.text
    else:
        ledger.sweep.assert_called_once_with()
        match.sweep.assert_not_called()
