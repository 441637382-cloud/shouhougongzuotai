"""维保报告。只用工作台测试夹具、内存数据和假模型。"""
import base64
import json
from datetime import date, datetime, timedelta
from io import BytesIO
from urllib.parse import unquote
from uuid import UUID

import httpx
import pytest
from docx import Document
from docx.shared import Cm
from PIL import Image
from sqlalchemy import select
from sqlalchemy.dialects import mysql
from sqlalchemy.schema import CreateTable

from app import customers, db
from app.ai import llm, usage
from app.config import settings
from app.metrics import report, report_ai, report_docx, report_ops
from app.models import (ConversationIssue, ConversationLabel, CustomerProfile, GroupName, MaintenanceReport,
                        Role, ServiceRecord, Staff, TokenUsage)
from tests.test_metrics import W, at, conversation, link, ticket

URL = "/api/ops/reports"
BODY = dict(customer="甲公司", start="2026-10-01", end="2026-12-13", records=True)
TODAY = date(2026, 12, 17)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(report, "today", lambda: TODAY)
    monkeypatch.setattr(settings, "ops_task_db_config_file", "")
    monkeypatch.setattr(settings, "customer_db_config_file", "")
    monkeypatch.setattr(report_ops, "_connect", lambda **kw: pytest.fail("不应建立真实连接"))


def create(client, **kw):
    res = client.post(URL, json=BODY | kw)
    assert res.status_code == 200, res.text
    return res.json()


def seed():
    with db.SessionLocal() as session:
        session.add_all([CustomerProfile(name="甲公司", purchased=["有数BI"], level="重要"),
                         link(), link("single:abc"), link("b", customer="乙公司"),
                         GroupName(channel=W, group_id="a", name="支持群")])
        for gid, d, times in [("a", 9, [0, 600, 601, None, 120, 300]), ("a", 15, [20]), ("b", 10, [10])]:
            c = conversation(session, gid, start=at(d), end=at(d, 11))
            session.add(ConversationLabel(conversation_id=c.id, channel=W, group_id=gid, customer="旧绑定",
                                          status="ok", signature="x", feedback="positive"))
            for n, seconds in enumerate(times):
                session.add(ConversationIssue(conversation_id=c.id, channel=W, group_id=gid, seq=n,
                                              first_at=at(d), last_at=at(d), product="有数BI", module="报表",
                                              summary="导出异常", resolution="王五已处理 EP-123 10.0.1.2:9080",
                                              category="功能异常", resolved="partial" if n == 0 else "resolved",
                                              handler="王五", first_response_seconds=seconds))
        session.add(ServiceRecord(id=1, chat_id="a", served_on="2026-10-08", description="旧记录",
                                  category="新类型", resolved=0, staff_name="赵六"))
        session.commit()


def test_lifecycle(client, fake_llm, monkeypatch):
    seed()
    monkeypatch.setattr(settings, "report_issuer", "服务中心")
    r = create(client, customer=" 甲公司 ")
    url = f"{URL}/{r['id']}"
    assert r == client.get(url).json()
    assert r["status"] == "draft" and r["version"] == 1 and r["updated_by"] is None
    d, c = r["data"], r["content"]
    assert c["issuer"] == "服务中心" and c["report_date"] == "2026-12-17"
    assert c["title"] == "甲公司售后维保服务报告" and c["hidden"] == ["positive"]
    assert c["standards"] == d["standards"] == [dict(category="功能异常", hours=1), dict(category="新类型", hours=.5)]
    assert d["groups"] == [dict(channel="wecom", group_name="支持群")]
    preview = client.get("/api/ops/metrics/issues", params=BODY).json()
    assert d["profile"] == preview["profile"]
    stats = d["issues"]
    for key, value in preview["summary"].items():
        if key != "tickets":
            assert stats[key] == value
    assert stats["handlers"] == 2 and stats["positive_feedback"] == 1
    assert (stats["first_response_count"], stats["first_response_within_10min"]) == (5, 4)
    assert stats["by_month"] == [dict(month=f"2026-{month}", count=count)
                                 for month, count in [(10, 1), (11, 0), (12, 6)]]
    assert stats["by_module"] == [dict(product="有数BI", module="报表", count=6)]
    assert "王五" not in json.dumps(d, ensure_ascii=False)

    c["title"], c["overview"] = "客户年度回顾", "人工修改过"
    c["standards"][0]["hours"] = 1.5
    c["kpi_text"] = {"issues": {"value": "自定数字", "note": ""}}
    body = dict(version=1, content=c)
    saved = client.put(url, json=body).json()
    assert saved["version"] == 2 and saved["updated_by"] == r["created_by"]
    assert saved["title"] == c["title"] and saved["content"] == c
    assert saved["data"] == d
    for res in (client.put(url, json=body), client.post(url + "/refresh", json={"version": 1})):
        assert res.status_code == 409 and res.json()["detail"] == "别人刚改过这份报告，请重新打开再改"
    with db.SessionLocal() as s:
        s.add(ticket("T12", customer="甲公司", category="故障处理", status="solved"))
        s.commit()
    refreshed = client.post(url + "/refresh", json={"version": 2}).json()
    assert refreshed["version"] == 3 and refreshed["data"]["issues"]["total"] == 8
    c["standards"].append(dict(category="故障处理", hours=2))
    assert refreshed["content"] == c and len(fake_llm.generated) == 1
    final = client.put(url, json=dict(version=3, content=c, status="final")).json()
    assert final["version"] == 4 and final["status"] == "final"
    res = client.post(url + "/refresh", json={"version": 4})
    assert res.status_code == 409 and res.json()["detail"] == "已定稿的报告要先改回草稿"
    doc = download(client, url, {"monthly": chart(), "categories": chart()})
    text = all_text(doc)
    assert all(s in text for s in ("客户年度回顾", "人工修改过", "自定数字", "约 11.5 小时", "约 1 人天",
                                  "80% 的问题 10 分钟内响应", "功能异常 1.5 小时/项", "企业微信", "12 月最多，7 项"))
    assert "通过 1 个服务群" not in text and "运维保障工作" not in text
    assert len(doc.inline_shapes) == 2 and doc.inline_shapes[0].width == Cm(16)
    assert client.put(url, json=dict(version=4, content=c, status="draft")).json()["status"] == "draft"

    other = create(client, customer="乙公司")
    full_list = client.get(URL).json()
    assert full_list["suggested"] is None
    assert [x["id"] for x in full_list["reports"]] == [other["id"], r["id"]]
    assert set(full_list["reports"][0]) == set(r) - {"version", "content", "data"}
    assert len(client.get(URL, params={"customer": "甲公司"}).json()["reports"]) == 1
    assert client.delete(url).json() == {"ok": True}
    assert client.get(URL, params={"customer": "甲公司"}).json()["reports"] == []
    for res in (client.get(url), client.put(url, json=body), client.post(url + "/refresh", json={"version": 5}),
                client.post(url + "/docx", json={"charts": {}}), client.delete(url)):
        assert res.status_code == 404
    with db.SessionLocal() as s:
        assert s.get(MaintenanceReport, UUID(r["id"])).deleted_at is not None


def test_refresh_remembers_selection_and_checks_version_after_fetch(client, monkeypatch):
    seed()
    r = create(client, records=False)
    url = URL + "/" + r["id"]
    assert r["data"]["issues"]["records"] == 0
    with db.SessionLocal() as s:
        s.add(ServiceRecord(id=2, chat_id="a", served_on="2026-10-09", resolved=1))
        s.commit()
    refreshed = client.post(url + "/refresh", json=dict(version=1)).json()
    assert refreshed["data"]["issues"]["records"] == 0

    def concurrent(*args):
        with db.SessionLocal() as s:
            row = s.get(MaintenanceReport, UUID(r["id"]))
            row.version += 1
            row.content = dict(row.content, overview="另一位编辑")
            s.commit()
        return None

    monkeypatch.setattr(report_ops, "_read", concurrent)
    res = client.post(url + "/refresh", json=dict(version=2))
    assert res.status_code == 409 and client.get(url).json()["content"]["overview"] == "另一位编辑"


@pytest.mark.parametrize("entries,start,end,basis", [
    ([], "2025-12-18", "2026-12-17", "近一年（没查到维保到期日）"),
    ([dict(expire="2026-08-01"), dict(next_expire="2027-06-07"), dict(next_expire="2026-12-31",
       expire="2026-11-01", source="任务表")], "2026-01-01", "2026-12-17", "维保到期 2026-12-31（任务表）往前一年"),
    ([dict(expire="2026-11-30"), dict(expire="2026-12-31")], "2025-12-01", "2026-11-30", "维保到期 2026-11-30往前一年"),
    ([dict(expire="2023-12-01"), dict(next_expire="异常", expire="2024-02-29", source="维保总览")],
     "2023-03-01", "2024-02-29", "维保到期 2024-02-29（维保总览）往前一年"),
    ([dict(next_expire="2028-03-31", source="任务表")], "2025-12-18", "2026-12-17", "近一年（维保到期 2028-03-31（任务表）还早）"),
])
def test_suggested(client, entries, start, end, basis):
    if entries:
        with db.SessionLocal() as s:
            s.add(CustomerProfile(name="甲公司", maintenance=entries))
            s.commit()
    assert client.get(URL, params={"customer": "甲公司"}).json()["suggested"] == dict(start=start, end=end, basis=basis)


def test_dates_and_access(client):
    for invalid in (dict(customer=" "), dict(end="2026-12-18"), dict(start="2026-12-14"),
                    dict(start=(TODAY - timedelta(days=400)).isoformat(), end=TODAY.isoformat())):
        assert client.post(URL, json=BODY | invalid).status_code == 422
    period = dict(start=(TODAY - timedelta(days=399)).isoformat(), end=TODAY.isoformat())
    r = create(client, **period)
    assert client.get("/api/ops/metrics/issues", params=BODY | period).status_code == 422
    url = URL + "/" + r["id"]
    with db.SessionLocal() as s:
        s.scalar(select(Staff)).role = Role.SUPPORT
        s.commit()
    for res in (client.get(URL), client.get(url), client.post(URL, json=BODY), client.delete(url),
                client.put(url, json=dict(version=1, content=r["content"])), client.post(url + "/refresh", json={"version": 1}),
                client.post(url + "/docx", json={"charts": {}})):
        assert res.status_code == 403
    with db.SessionLocal() as s:
        s.scalar(select(Staff)).role = Role.DEVELOPER
        s.commit()
    assert client.get(url).status_code == 200 and create(client)["version"] == 1


def chart():
    img = BytesIO()
    Image.new("RGB", (160, 40), "#2380C4").save(img, "PNG")
    return report_docx.PNG + base64.b64encode(img.getvalue()).decode()


def download(client, url, charts):
    res = client.post(url + "/docx", json={"charts": charts})
    assert res.status_code == 200 and "wordprocessingml.document" in res.headers["content-type"]
    assert unquote(res.headers["content-disposition"]).endswith(
        "filename*=UTF-8''甲公司_维保服务报告_2026-10-01至2026-12-13.docx")
    return Document(BytesIO(res.content))


def all_text(doc):
    return "\n".join([p.text for p in doc.paragraphs] +
                     [c.text for t in doc.tables for row in t.rows for c in row.cells])


def test_chart_validation(client):
    url = URL + "/" + create(client)["id"] + "/docx"
    for charts in ({"other": chart()}, {"ops": "data:image/jpeg;base64,YQ=="}, {"monthly": report_docx.PNG + "!!"},
                   {"categories": report_docx.PNG + "YWJj"}, {"ops": chart()[:50]},
                   {"ops": report_docx.PNG + "A" * (4 * 1024 * 1024 + 4)}):
        assert client.post(url, json={"charts": charts}).status_code == 422


def test_ops_unavailable_and_model_fallback(client, monkeypatch, fake_llm):
    seed()
    fake_llm.error = llm.LLMError("不能出现在报告中的错误")
    r = create(client)
    assert r["data"]["ops"] == dict(ok=False, note="没配旧系统只读连接", hours=0, by_type=[],
                                     tasks=[], upgrades=[], proactive=[])
    assert "7 项" in r["content"]["overview"] and "6.5 小时" in r["content"]["overview"]
    assert r["content"]["highlights"] == [] and len(r["content"]["suggestions"]) == 3

    def error(period):
        raise OSError("不能出现在报告中的错误")

    monkeypatch.setattr(report_ops, "_read", error)
    r = create(client)
    assert r["data"]["ops"]["note"] == "旧系统运维数据暂时读不了"
    assert "不能出现在" not in json.dumps(r, ensure_ascii=False)


def test_invalid_json_retries_once_then_template_and_records_usage(client, monkeypatch):
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "格式不对"}}]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as mock:
        provider = llm.OpenAICompatibleProvider("http://llm.test/v1", "", "fake", client=mock)
        monkeypatch.setattr(llm, "_provider", provider)
        r = create(client)
    assert len(calls) == 2 and len(r["content"]["suggestions"]) == 2
    with db.SessionLocal() as s:
        rows = s.scalars(select(TokenUsage)).all()
        assert len(rows) == 2 and {row.purpose for row in rows} == {"maintenance_report"}
        assert usage.PURPOSES["maintenance_report"] == "维保报告"


@pytest.mark.parametrize("customer,expected,other", [
    ("国投证券", ["国投证券", "国投证券股份有限公司"], ["国投", "中国投资"]),
    ("华泰证券", ["华泰证券", "华泰"], ["华", "国投"]),
    ("三花智控", ["三花智控", "三花智控-测试", "三花智控（测试）", "三花智控(测试)", "三花智控测试",
               "三 花智控 集团股份有限公司", "三花", "别称"], ["华泰", "国投", "别家"]),
])
def test_customer_match(customer, expected, other):
    names = {"国投证券", "中国投资", "华泰证券", "三花智控"}
    matches = report_ops._matcher(customer, names, {"别称": "三花智控"})
    assert all(matches(n) for n in expected)
    assert not any(matches(n) for n in [*other, "", None])


def ed(title="集群调整", kind="运维变更", day=8, **kw):
    return dict(title=title, task_type=kind, customer_name="甲公司", product_type="ED平台", actual_hours=1.5,
                outcome_note="已完成", environment="PROD", done_at=datetime(2026, 12, day, 23, 59, 59)) | kw


def bi(**kw):
    return dict(title="服务升级", product_type="", change_type="release", customer_name="甲公司-测试", environment="",
                current_version="v1", confirmed_version="v2", target_version="v3", actual_end_time=datetime(2026, 12, 12, 17),
                plan_start_time=datetime(2026, 12, 12, 15, 15), actual_start_time=None) | kw


@pytest.mark.parametrize("actual,plan,expected", [
    (12, 1, 8), (1.25, 3, 1.3), (-1, 3, 0), (None, None, 0), (None, -1, 0), (None, 8, 8),
    (None, 8.01, 0), (None, 48, 0), (None, 1.75, 1.8),
])
def test_bi_hours(actual, plan, expected):
    end = bi()["actual_end_time"]
    row = bi(actual_start_time=end - timedelta(hours=actual) if actual is not None else None,
             plan_start_time=end - timedelta(hours=plan) if plan is not None else None)
    assert report_ops._bi_hours(row) == expected


def governance(title, created="2026-09-12", closed=None, excluded=False, name="甲公司"):
    payload = dict(title=title, created_at=created, closed_at=closed, targets=[dict(customer_name=name, excluded=excluded)],
                   owner="不公开", logs=["不公开"])
    return dict(payload=json.dumps(payload), created_at=created)


def ops_rows():
    work = [ed("集群检查", "cluster_inspection"), ed("集群检查", "集群巡检", 9),
            ed("续期 License", "运维变更", 10, environment="仿真"), ed("补丁", "漏洞修复", 11, environment="TEST"),
            ed("升级 https://example.test/path 10.0.0.1:8000", "版本升级", outcome_note="10.0.0.1:8000 " + "完成" * 60),
            ed(customer_name="无关客户")]
    changes = [bi(), bi(product_type="数开平台", environment="生产", change_type="config", current_version="v2",
                       confirmed_version="v9"),
               bi(product_type="数开平台", change_type="upgrade", confirmed_version="", target_version="v4"),
               bi(product_type="有数BI", change_type="config", confirmed_version=None, target_version=None)]
    events = [dict(customer_name="甲公司", environment="SIM", effective_at=datetime(2026, 12, 7),
                   from_version="ED5.2-1", to_version="ED5.3-2"),
              dict(customer_name="甲公司", environment="PROD", effective_at=datetime(2026, 12, 6),
                   from_version="", to_version="当前版本"),
              dict(customer_name="甲公司", environment="TEST", effective_at=datetime(2026, 12, 5),
                   from_version="ED5.3-2", to_version="ED5.3-2")]
    gov = [governance("已治理", closed="2026-09-30T16:30:00+00:00"), governance("持续治理"),
           governance("以后关闭", closed="2026-12-18"), governance("不计1", excluded=True),
           governance("不计2", name="无关客户"), governance("不计3", closed="2026-09-30"),
           governance("不计4", created="2026-12-14"), dict(payload="坏数据"), dict(payload="[]")]
    return {"cluster_inspection": "集群巡检"}, work, changes, events, gov


def test_ops_word_and_ai(client, monkeypatch, fake_llm):
    seed()
    monkeypatch.setattr(report_ops, "_read", lambda period: ops_rows())
    fake_llm.results[report_ai.MaintenanceNarrative] = report_ai.MaintenanceNarrative(
        overview="为贵方提供技术支持。", analysis="主要为功能异常。", closing="期待继续合作。",
        highlights=[dict(title=t, date=d, background="功能异常", action="调整", result="已完成")
                    for t, d in [("补丁", "2026-12-11"), ("服务升级", "2026-12-09"), ("集群检查", "2026-12-09")]],
        proactive=["主动巡检"], suggestions=[dict(title=t, text="建议延续服务。") for t in ["使用培训", "版本评估", "维保"]])
    r = create(client)
    c, ops = r["content"], r["data"]["ops"]
    assert ops["ok"] and ops["note"] is None and len(ops["tasks"]) == 9
    assert ops["hours"] == 14.7 and ops["by_type"][0] == dict(type="集群巡检", hours=3, count=2)
    tasks = {t["type"]: t for t in ops["tasks"]}
    assert tasks["BI 版本升级"]["environment"] == "测试环境"
    assert tasks["BI 版本升级"]["title"] == "有数BI 从 v1 升级至 v2"
    assert tasks["数开平台运维变更"]["environment"] == "生产环境"
    assert tasks["BI 运维变更"]["product"] == "有数BI"
    assert tasks["漏洞修复"]["environment"] == "测试环境"
    assert tasks["运维变更"]["environment"] == "仿真环境"
    assert tasks["版本升级"]["product"] == "数据中台" and len(tasks["版本升级"]["outcome"]) == 80
    assert [(u["source"], u["product"], u["to_version"], u["environment"]) for u in ops["upgrades"]] == [
        ("bi", "有数BI", "v2", "测试环境"), ("bi", "数开平台", "v4", "测试环境"), ("ed", "数据中台", "ED5.3-2", "仿真环境")]
    assert [(p["title"], p["kind"], p["date"], p["status"]) for p in ops["proactive"]] == [
        ("补丁", "security", "2026-12-11", "completed"), ("续期 License", "license", "2026-12-10", "completed"),
        ("集群检查", "inspection", "2026-12-09", "completed"), ("已治理", "governance", "2026-10-01", "completed"),
        ("持续治理", "governance", "2026-09-12", "in_progress"), ("以后关闭", "governance", "2026-09-12", "completed")]
    (schema, prompt), = fake_llm.generated
    assert schema == report_ai.MaintenanceNarrative and c["overview"] == "为贵方提供技术支持。"
    assert [h["date"] for h in c["highlights"]] == ["2026-12-09", "2026-12-09", "2026-12-11"]
    for private in ("王五", "EP-123", "10.0.", "9080", "8000", "example.test", "不公开", "支持群"):
        assert private not in prompt and private not in json.dumps(ops, ensure_ascii=False)
    facts = json.loads(prompt)
    assert facts["技术支持折算小时"] == 6.5 and facts["运维任务数"] == 9 and facts["升级次数"] == 3
    assert "持续跟进数" not in facts and facts["首次响应中位数秒"] is not None
    assert any("补丁" in line for line in facts["重点事项候选"])

    url = URL + "/" + r["id"]
    charts = dict(monthly=chart(), categories=chart(), ops=chart())
    doc = download(client, url, charts)
    text = all_text(doc)
    assert "五、主动服务与隐患排查" in text and "六、下一年度服务建议" in text
    assert "约 21.2 小时" in text and "最近升级至 v2" in text and "运维任务明细" in text
    assert "数据中台" in text and "仿真环境" in text and "成效" in text
    assert len(doc.inline_shapes) == 3 and "微软雅黑" in doc.styles["Normal"].element.xml
    assert doc.sections[0].header.paragraphs[0].text == "甲公司售后维保服务报告"
    assert "PAGE" in doc.sections[0].footer._element.xml
    assert abs(doc.sections[0].page_width - Cm(21)) < 500 and abs(doc.sections[0].top_margin - Cm(2)) < 500
    c["hidden"] += ["section:analysis", "section:notes", "section:proactive", "team", "upgrades"]
    c["overview"] = "待跟进 10.1.2.3:8080 https://example.test/path 李四"
    assert client.put(url, json=dict(version=1, content=c)).status_code == 200
    doc = download(client, url, charts)
    text = all_text(doc)
    assert len(doc.inline_shapes) == 1
    for s in ("服务内容分析", "口径说明", "主动巡检", "研发协同", "最近升级至", "10.1.", "8080", "example.test", "李四", "待跟进"):
        assert s not in text
    for s in ("二、运维保障工作", "三、重点服务事项", "四、下一年度服务建议", "持续跟进"):
        assert s in text


def test_limits_and_fallback_titles(client, monkeypatch):
    work = [ed(f"巡检第{i}次", "集群巡检", done_at=datetime(2026, 11, i)) for i in range(1, 18)]
    monkeypatch.setattr(report_ops, "_read", lambda period: ({}, work, [], [], []))
    r = create(client)
    assert len(r["data"]["ops"]["proactive"]) == 12 and len(r["content"]["proactive"]) == 6
    assert r["content"]["proactive"][0] == "巡检第17次"
    text = all_text(download(client, URL + "/" + r["id"], {}))
    assert "最近 15 项，共 17 项" in text and "巡检第3次" in text and "巡检第2次" not in text
    assert "服务内容分析" not in text and "二、运维保障工作" in text
    items = [dict(date="2026-12-09", status="待跟进", category="其他", product="产品", module="模块",
                  resolution="长" * 100, summary="需跟进", ep=None, ticket=None)] * 61
    lines = report_ai._candidates(items, [dict(type="故障处理", title="有结果", date="2026-10-01", outcome="OK")],
                                  report.cleaner())
    assert len(lines) == 60 and max(map(len, lines)) <= 120 and "有结果" in lines[0]


def test_read_only_queries_and_aliases(monkeypatch, tmp_path):
    from unittest.mock import MagicMock

    period = report.ReportPeriod(date(2026, 10, 1), date(2026, 12, 13))
    connection = MagicMock()
    cur = connection.cursor.return_value.__enter__.return_value
    cur.fetchall.side_effect = [[dict(code="code", name="类型")], [ed()], [bi()], [], []]
    connect = MagicMock(return_value=connection)
    monkeypatch.setattr(report_ops, "_connect", connect)
    path = tmp_path / "source.json"
    monkeypatch.setattr(settings, "ops_task_db_config_file", str(path))
    cfg = dict(type="mysql", readOnly=True, database="ops_portal_prod", host="", username="", password="")
    path.write_text(json.dumps(cfg))
    path.chmod(0o644)
    assert report_ops._read(period) is None
    path.chmod(0o600)
    for change in (dict(readOnly="true"), dict(database="other"), dict(type="other")):
        path.write_text(json.dumps(cfg | change))
        assert report_ops._read(period) is None
    connect.assert_not_called()
    path.write_text(json.dumps(cfg))
    rows = report_ops._read(period)
    assert rows[0] == {"code": "类型"} and rows[1] == [ed()] and rows[2] == [bi()]
    connect.assert_called_once()
    statements = [call.args[0] for call in cur.execute.call_args_list]
    assert statements[:4] == ["SET SESSION TRANSACTION READ ONLY", "SET SESSION MAX_EXECUTION_TIME=60000",
                              "SET SESSION time_zone = '+08:00'", "START TRANSACTION READ ONLY"]
    assert len(statements) == 9 and all(x.startswith("SELECT ") for x in statements[4:])
    assert "deleted_at IS NULL AND status='completed'" in statements[5]
    assert "COALESCE(completed_at, created_at)" in statements[5]
    assert "status='completed'" in statements[6] and "actual_end_time < %s" in statements[6]
    assert "kind='upgrade' AND result='success'" in statements[7]
    assert "effective_at < %s" in statements[7]
    for call in cur.execute.call_args_list[5:8]:
        assert call.args[1] == (period.start, date(2026, 12, 14))
    for forbidden in ("*", "assignee", "operator", "description", "outcome_url", "customer_env", "type_fields", "ops_tasks"):
        assert forbidden not in " ".join(statements)
    connection.rollback.assert_called_once()
    connection.close.assert_called_once()
    cur.execute.side_effect = OSError("读取失败")
    result = report_ops.collect("甲公司", set(), period, report.cleaner())
    assert not result["ok"] and connection.rollback.call_count == 2 and connection.close.call_count == 2

    monkeypatch.setattr(settings, "customer_db_config_file", "mock")
    alias_conn, alias_cur = MagicMock(), MagicMock()
    alias_cur.fetchall.side_effect = [[dict(chat_id="wr1", simple_name="甲公司")],
                                     [dict(chat_id="wr1", customer_name="旧称")], []]
    monkeypatch.setattr(customers, "_connect", lambda: (alias_conn, alias_cur))
    assert report_ops._aliases() == {"旧称": "甲公司"}
    alias_conn.rollback.assert_called_once()
    alias_conn.close.assert_called_once()
    alias_cur.execute.side_effect = OSError()
    monkeypatch.setattr(report_ops, "_read", lambda p: ops_rows())
    assert report_ops.collect("甲公司", set(), period, report.cleaner())["ok"]


def test_mysql_metadata_and_calculation_edges():
    table = MaintenanceReport.__table__
    ddl = str(CreateTable(table).compile(dialect=mysql.dialect()))
    assert "maintenance_reports" in ddl and "FOREIGN KEY" in ddl and "ON DELETE SET NULL" in ddl
    assert " JSON" in ddl and " DATE" in ddl and table.c.customer.index
    i = dict(total=10, resolved=7, partial=1, first_response_median=1800, first_response_count=5, positive_feedback=3)
    assert report.default_hidden(dict(issues=i)) == []
    assert report.default_hidden(dict(issues=dict(i, partial=0, first_response_median=1801, positive_feedback=2))) == [
        "resolve", "first_response", "positive"]
    assert report.default_hidden(dict(issues=dict(i, first_response_count=4))) == ["first_response"]
    d = dict(issues=dict(by_category=[dict(key="新增", count=2), dict(key="故障处理", count=1)]))
    assert report.support_hours(d, [dict(category="其他", hours=1.25), dict(category="故障处理", hours=0)]) == 2.5
    assert [report_docx.hours_text(h) for h in [.25, 100.5, 1200]] == ["0.3", "101", "1,200"]
    assert [report_docx._pct(p) for p in [.001, .125, .998, 1]] == ["不到 1%", "13%", "99.8%", "100%"]
    assert [report_docx._duration(t) for t in [4.5, 90, 4500, 37800, 86400]] == [
        "5 秒", "2 分钟", "1.3 小时", "11 小时", "1.0 天"]


def test_public_fields_and_invalid_highlight_date(client, fake_llm):
    clean = report.cleaner(["经办甲"])
    text = clean("经办甲 待跟进 EP-999 GD-261211-123 10.0.0.1:7000 https://10.0.0.1/path "
                 "www.example.test 联系邮箱 abc@example.com 账号=mock 99万元 投诉 查询超时")
    assert "持续跟进" in text and "查询超时" in text
    for s in ("经办甲", "EP", "GD-", "10.0", "7000", "path", "example", "abc", "mock", "99", "投诉"):
        assert s not in text
    assert clean("重置管理员账号密码后恢复登录，端口 8080 已放通") == "重置管理员账号密码后恢复登录， 已放通"
    seed()
    fake_llm.results[report_ai.MaintenanceNarrative] = report_ai.MaintenanceNarrative(
        overview="日期无依据", analysis="", closing="谢谢", proactive=[],
        highlights=[dict(title="导出", date="2099-01-01", background="异常", action="修复", result="已处理")] * 3,
        suggestions=[dict(title="培训", text="安排培训")] * 3)
    content = create(client)["content"]
    assert len(fake_llm.generated) == 1 and not content["highlights"] and content["overview"] == "日期无依据"
    assert [x["title"] for x in content["suggestions"]] == ["培训"] * 3

    good = dict(title="导出", date="2026-12-09", background="异常", action="修复", result="已处理")
    fake_llm.results[report_ai.MaintenanceNarrative] = report_ai.MaintenanceNarrative(
        overview="概述" * 120, analysis="", closing="谢谢", proactive=["没有依据的主动服务"],
        highlights=[good] * 4 + [dict(good, date="2099-01-01")] + [good] * 2,
        suggestions=[dict(title="培训", text="安排培训")] * 7)
    content = create(client)["content"]
    assert len(content["highlights"]) == 5 and all(h["date"] == "2026-12-09" for h in content["highlights"])
    assert content["proactive"] == [] and len(content["suggestions"]) == 5 and len(content["overview"]) == 240


def test_proactive_by_title_and_word_follows_page_rules():
    period = report.ReportPeriod(date(2026, 10, 1), date(2026, 12, 13))
    work = [ed("修复 Log4j 漏洞", "运维变更", 8), ed("季度巡检", "运维变更", 9), ed("扩容", "运维变更", 10)]
    ops = report_ops._assemble(({}, work, [], [], []), lambda name: name == "甲公司", period, report.cleaner())
    assert [(p["title"], p["kind"]) for p in ops["proactive"]] == [("季度巡检", "inspection"), ("修复 Log4j 漏洞", "security")]

    calls = []

    class Writer:
        def paragraph(self, *a, **kw):
            calls.append(("p", a[0]))

        def chart(self, title, raw):
            calls.append(("chart", title))

        def rows(self, *a, **kw):
            calls.append(("table", a[0]))

    months = [dict(month=m, count=c) for m, c in [("2026-04", 0), ("2026-05", 0), ("2026-06", 3), ("2026-07", 9)]]
    issues = dict(total=12, by_month=months, by_module=[dict(product="有数BI", module="报表", count=3)])
    report_docx._analysis(Writer(), issues, "", {})
    assert ("chart", "每月受理问题数　7 月最多，9 项") in calls and not any(k == "table" for k, _ in calls)
    assert report_docx._months(issues) == (months[2:], True)
    calls.clear()
    report_docx._analysis(Writer(), dict(issues, by_module=[dict(product="有数BI", module="报表", count=10)]), "", {})
    assert ("table", ["产品", "模块", "问题数"]) in calls
    assert report_docx._months(dict(by_month=months[2:])) == (months[2:], False)
