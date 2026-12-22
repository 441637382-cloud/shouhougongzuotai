"""升级申请的权限、旧系统交接和通知都用本地替身测试。"""
import json
import re
from datetime import datetime, timezone
from urllib.parse import parse_qs
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import auth, db, popo, routing
from app.api import portal, upgrades
from app.main import app
from app.models import Channel, CustomerGroupLink, CustomerProfile, Message, MessageType, Role, Staff, Team, UpgradeRequest


@pytest.fixture
def people(client, monkeypatch):
    monkeypatch.setattr(routing, "ensure_access", lambda *args: None)
    monkeypatch.setattr(popo, "ready", lambda: True)
    sent = []
    monkeypatch.setattr(popo, "send", lambda **kwargs: sent.append(kwargs))
    with db.SessionLocal() as session:
        bi = session.scalar(select(Team).where(Team.name == "BI 组"))
        ed = session.scalar(select(Team).where(Team.name == "中台组"))
        ops = Team(name="BI 运维组", ops_for_team_id=bi.id)
        session.add(ops)
        session.flush()
        users = []
        for name, team in (("支持", bi), ("运维负责人", ops), ("运维组长", ops), ("中台", ed), ("另一支持", bi)):
            member = Staff(name=name, username=name, password_hash=auth.hash_password("password123"),
                           email=name + "@example.com", team_id=team.id, role=Role.SUPPORT)
            session.add(member)
            users.append(member)
        session.flush()
        ops.lead_id = users[2].id
        session.add_all([CustomerGroupLink(channel=Channel.WECOM, group_id="group", customer="客户甲", source="manual"),
                         CustomerProfile(name="客户甲", environments=[{"product": "有数BI", "ops_support": ["运维负责人"],
                                                                         "instances": [{"env": "生产", "version": "LTS_9.24"}, {"env": "POC", "version": "9.1"}]}])])
        session.commit()
        ids = {u.name: u.id for u in users}
    clients = {}
    for name in ids:
        c = TestClient(app)
        assert c.post("/api/auth/login", json={"username": name, "password": "password123"}).status_code == 200
        clients[name] = c
    clients["管理员"] = client
    return clients, ids, sent


@pytest.fixture
def form():
    return {"channel": "wecom", "group_id": "group", "group_name": "客户群", "customer_name": "客户甲",
            "customer_id": 5, "environment": "生产环境", "current_version": "6.0", "target_version": "6.15",
            "detail": "升级修复问题", "customer_quote": "客户要求升级", "expected_time_note": "周六晚上",
            "risk_level": "low", "script_upgrade": "否", "impact_scope": "业务系统",
            "execute_steps": "升级", "rollback_condition": "失败", "rollback_plan": "恢复备份", "verify_method": "检查报表"}


@pytest.fixture
def old(monkeypatch):
    calls = []
    records = {}
    # 旧系统客户资料：客户甲有数BI 的环境，保存时校验 revision，新环境编号从 100 起、client_key 改成 instance:编号
    ws = {"customer_id": 5, "customer_name": "客户甲", "product_type": "有数BI", "customer_env_id": 7, "env_address": "",
          "documents": [], "tech_support": "支持", "ops_support": "", "deploy_owner": "", "remark": "备注",
          "revision": "a" * 64, "can_delete": False, "instances": []}
    behavior = {"create_error": None, "reject_applicant": False, "ws": ws, "customers": [{"customer_id": 5, "customer_name": "客户甲"}],
                "bi": None, "save_error": None, "create_lost": False, "create_down": False}
    labels = {"PROD": "生产环境", "TEST": "测试环境", "DR": "灾备环境"}
    def bi_version(instance):
        record = records.get(1) or {}
        if behavior["bi"]:
            return behavior["bi"]
        if record.get("status") == "completed" and record.get("environment") == labels[instance["environment_type"]]:
            return {"status": "confirmed", "version": record["target_version"]}
        return {"status": "pending", "reason": "尚无已完成或人工确认的 BI 版本记录"}
    def forward(method, path, query, body, content_type, email):
        payload = json.loads(body) if body else None
        calls.append((method, path, payload, email))
        if path == "customer-envs/customers":
            name = parse_qs(query)["customer_name"][0]
            items = [c for c in behavior["customers"] if name in c["customer_name"]]
            return httpx.Response(200, json={"data": {"items": items, "total": len(items)}, "error": ""})
        if path == "customer-envs/workspace" and method == "GET":
            assert parse_qs(query) == {"customer_id": [str(ws["customer_id"])], "product_type": ["有数BI"]}
            return httpx.Response(200, json={"data": {**ws, "instances": [{**i, "bi_version": bi_version(i)} for i in ws["instances"]]}, "error": ""})
        if path == "customer-envs/workspace":
            if behavior["save_error"]:
                return httpx.Response(400, json={"error": behavior["save_error"]})
            assert payload["revision"] == ws["revision"]
            saved = []
            for item in payload["instances"]:
                item = {**item, "id": item["id"] or 100 + len(saved)}
                saved.append({**item, "client_key": f"instance:{item['id']}"})
            ws.update(instances=saved, revision="b" * 64)
            return httpx.Response(200, json={"data": ws, "error": ""})
        if path == "ops/changes" and method == "GET":
            keyword = parse_qs(query)["keyword"][0]
            items = [r for r in records.values() if keyword in r.get("issue", "") + r.get("background", "")]
            return httpx.Response(200, json={"data": {"items": items, "total": len(items)}, "error": ""})
        if path == "ops/changes" and behavior["create_down"]:
            raise upgrades.HTTPException(502, "旧系统没有响应，请稍后再试")
        if path == "ops/changes" and behavior["reject_applicant"] and email.startswith("支持@"):
            raise upgrades.HTTPException(403, "旧系统账号未审批")
        if path == "ops/changes" and behavior["create_error"]:
            return httpx.Response(400, json={"error": behavior["create_error"]})
        if path == "ops/changes":
            records[1] = {**payload, "id": 1, "change_id": "CHG-001", "revision": 4, "status": "draft"}
            if behavior["create_lost"]:  # 旧系统建好了，回话在路上丢了
                raise upgrades.HTTPException(502, "旧系统没有响应，请稍后再试")
            return httpx.Response(200, json={"data": records[1], "error": ""})
        if path.endswith("/submit"):
            records[1]["status"] = "scheduled"
            return httpx.Response(200, json={"data": "ok", "error": ""})
        if path.endswith("/progress"):
            records[1].update(progress=payload["progress"], revision=records[1]["revision"] + 1, status="completed")
            return httpx.Response(200, json={"data": "ok", "error": ""})
        return httpx.Response(200, json={"data": records[1], "error": ""})
    monkeypatch.setattr(portal, "_forward", forward)
    return calls, records, behavior


PLAN = {"plan_start_time": "2026-12-13T21:00:00+08:00", "plan_end_time": "2026-12-13T23:00:00+08:00",
        "executors": ["运维负责人"], "time_note": "提前备份"}


def create(client, form):
    result = client.post("/api/upgrades", json=form)
    assert result.status_code == 200, result.text
    return result.json()


def test_access_and_validation(people, form):
    clients, _, _ = people
    assert clients["中台"].get("/api/upgrades/access").json()["allowed"] is False
    assert clients["中台"].get("/api/upgrades").status_code == 403
    assert clients["中台"].post("/api/upgrades/prefill", json={"channel": "wecom", "group_id": "group"}).status_code == 403
    for name in ("管理员", "支持", "运维负责人"):
        assert clients[name].get("/api/upgrades/access").json()["allowed"] is True
    assert clients["管理员"].get("/api/upgrades/access").json()["can_approve"] is False
    for changes in ({"target_version": ""}, {"environment": "开发环境"}, {"risk_level": "high", "risk_control": ""}):
        assert clients["支持"].post("/api/upgrades", json=form | changes).status_code == 422


def test_approver_selection(people, form):
    clients, ids, _ = people
    assert create(clients["支持"], form)["approver_id"] == str(ids["运维负责人"])
    with db.SessionLocal() as session:
        profile = session.get(CustomerProfile, "客户甲")
        profile.environments = [{"product": "有数BI", "ops_support": "中台"}]
        session.commit()
    assert create(clients["支持"], form)["approver_id"] == str(ids["运维组长"])
    with db.SessionLocal() as session:
        ops = session.scalar(select(Team).where(Team.name == "BI 运维组"))
        ops.lead_id = None
        session.commit()
    assert create(clients["支持"], form)["approver_id"] is None


def test_applicant_can_pick_another_ops_approver(people, form):
    """12-15 #32 姜瑜：审批人默认自动定（客户运维负责人，没有就组长），提交时可以换成 BI 运维组别的人，提醒发给选的人。"""
    clients, ids, sent = people
    names = [m["name"] for m in clients["支持"].get("/api/upgrades/approvers").json()["members"]]
    assert names == sorted(["运维负责人", "运维组长"])  # 只有 BI 运维组的人，不含支持、中台、管理员
    sent.clear()
    row = create(clients["支持"], form | {"approver_id": str(ids["运维组长"])})
    assert row["approver_id"] == str(ids["运维组长"]) and row["approver_name"] == "运维组长"
    assert [s["receiver"] for s in sent] == ["运维组长@example.com"]
    events = clients["支持"].get("/api/upgrades/" + row["id"]).json()["events"]
    assert any("审批人选了运维组长" in (e.get("note") or e.get("text") or "") for e in events)
    # 不是运维组的人不能选
    for who in ("另一支持", "中台"):
        assert clients["支持"].post("/api/upgrades", json=form | {"approver_id": str(ids[who])}).status_code == 422
    # 改申请时换人：改了就提醒新的人；不传就不动
    path = "/api/upgrades/" + row["id"]
    sent.clear()
    res = clients["支持"].put(path, json=form | {"approver_id": str(ids["运维负责人"])}).json()
    assert res["approver_name"] == "运维负责人" and [s["receiver"] for s in sent] == ["运维负责人@example.com"]
    sent.clear()
    assert clients["支持"].put(path, json=form | {"detail": "补一句"}).json()["approver_name"] == "运维负责人" and not sent
    # 退回后重提：按选的人
    assert clients["运维组长"].post(path + "/reject", json={"reason": "补充"}).status_code == 200
    res = clients["支持"].put(path, json=form | {"approver_id": str(ids["运维组长"])}).json()
    assert res["status"] == "pending" and res["approver_name"] == "运维组长"


def test_approver_follows_customer_in_form(people, form):
    """在一个客户的群里提另一家客户的升级（12-15 中控群里提三花）：审批人按申请里填的客户定，填简称也认得出。"""
    clients, ids, sent = people
    with db.SessionLocal() as session:
        session.add(CustomerGroupLink(channel=Channel.WECOM, group_id="other", customer="客户乙", source="manual"))
        session.add(CustomerProfile(name="客户乙", environments=[{"product": "有数BI", "ops_support": "中台"}]))
        session.commit()
    other = form | {"group_id": "other", "customer_name": "客户乙"}
    assert create(clients["支持"], other)["approver_name"] == "运维组长"  # 群关联的客户乙没有运维负责人：组长兜底
    assert create(clients["支持"], other | {"customer_name": "客户甲"})["approver_name"] == "运维负责人"
    assert create(clients["支持"], other | {"customer_name": "甲"})["approver_name"] == "运维负责人"  # 简称
    got = clients["支持"].get("/api/upgrades/approvers", params={"channel": "wecom", "group_id": "other", "customer": "客户甲"}).json()
    assert got["auto"]["name"] == "运维负责人" and got["from_owner"] is True
    got = clients["支持"].get("/api/upgrades/approvers", params={"channel": "wecom", "group_id": "other", "customer": "客户乙"}).json()
    assert got["auto"]["name"] == "运维组长" and got["from_owner"] is False
    # 改申请时改了客户、没自己选人：审批人跟着换，并提醒新的人
    row = create(clients["支持"], other)
    sent.clear()
    res = clients["支持"].put("/api/upgrades/" + row["id"], json=other | {"customer_name": "客户甲"}).json()
    assert res["approver_name"] == "运维负责人" and [s["receiver"] for s in sent] == ["运维负责人@example.com"]


def test_permissions_reject_and_resubmit(people, form):
    clients, _, _ = people
    row = create(clients["支持"], form)
    path = "/api/upgrades/" + row["id"]
    assert clients["支持"].post(path + "/approve", json=PLAN).status_code == 403
    assert clients["管理员"].post(path + "/reject", json={"reason": "补充"}).status_code == 403
    assert clients["另一支持"].put(path, json=form).status_code == 403
    assert clients["另一支持"].post(path + "/withdraw").status_code == 403
    assert clients["运维组长"].post(path + "/reject", json={"reason": "补充"}).json()["status"] == "rejected"
    res = clients["支持"].put(path, json=form | {"detail": "已补充"})
    assert res.json()["status"] == "pending" and res.json()["reject_reason"] is None
    assert "resubmitted" in [e["kind"] for e in res.json()["events"]]


def test_approve_body_and_submit(people, form, old):
    clients, _, _ = people
    calls, _, _ = old
    row = create(clients["支持"], form)
    res = clients["运维组长"].post(f"/api/upgrades/{row['id']}/approve", json=PLAN)
    assert res.status_code == 200, res.text
    assert res.json()["stage"] == "已排期" and res.json()["status"] == "approved"
    method, path, body, email = calls[0]
    assert (method, path, email) == ("POST", "ops/changes", "支持@example.com")
    assert body["executors"] == PLAN["executors"] and body["plan_start_time"].endswith("+08:00")
    assert body["time_note"] == "周六晚上；提前备份" and body["impact_dimensions"] == ["业务系统"]
    assert body["issue"] == f"客户原话：客户要求升级\n来自工作台升级申请 {row['number']}（客户群）"
    assert body["background"] == f"申请人 支持，审批人 运维组长，工作台升级申请 {row['number']}"
    assert calls[1][1] == "ops/changes/1/submit" and calls[1][3] == email


def test_approve_errors_and_fallback(people, form, old):
    clients, _, _ = people
    calls, _, behavior = old
    row = create(clients["支持"], form)
    path = f"/api/upgrades/{row['id']}"
    behavior["create_error"] = "version upgrade requires current and target version"
    res = clients["运维负责人"].post(path + "/approve", json=PLAN)
    assert res.status_code == 502 and behavior["create_error"] in res.text
    pending = clients["支持"].get(path).json()
    assert pending["status"] == "pending" and pending["change_id"] is None
    behavior.update(create_error=None, reject_applicant=True)
    res = clients["运维负责人"].post(path + "/approve", json=PLAN)
    assert res.status_code == 200, res.text
    assert calls[-2][3] == "运维负责人@example.com" and calls[-1][3] == "运维负责人@example.com"
    assert any("改用审批人" in event["text"] for event in res.json()["events"])


def test_sync_and_verify(people, form, old):
    clients, _, sent = people
    calls, records, _ = old
    row = create(clients["支持"], form)
    path = f"/api/upgrades/{row['id']}"
    assert clients["运维负责人"].post(path + "/approve", json=PLAN).status_code == 200
    assert clients["支持"].post(path + "/verify", json={}).status_code == 409
    sent.clear()
    for progress in ("执行中", "待验证"):
        records[1]["progress"] = progress
        records[1]["revision"] += 1
        res = clients["支持"].post(path + "/refresh")
        assert res.json()["stage"] == progress
    assert [x["title"] for x in sent] == ["升级进度：执行中", "升级进度：待验证"]
    rev = records[1]["revision"]
    res = clients["支持"].post(path + "/verify", json={"note": "客户已验证"})
    assert res.status_code == 200, res.text
    assert res.json()["stage"] == "已完成"
    progress_call = next(x for x in calls if x[1].endswith("/progress"))
    assert progress_call[2] == {"revision": rev, "progress": "已完成", "note": "客户已验证"}
    before = len(calls)
    clients["支持"].post(path + "/refresh")
    upgrades.sweep()
    assert len(calls) == before


def test_notifications_failure_and_prefill(people, form, old, monkeypatch):
    clients, _, _ = people
    monkeypatch.setattr(popo, "send", lambda **kwargs: (_ for _ in ()).throw(RuntimeError("发送失败")))
    row = create(clients["支持"], form)
    res = clients["运维负责人"].post(f"/api/upgrades/{row['id']}/approve", json=PLAN)
    assert res.status_code == 200 and any(e["kind"] == "notify_failed" for e in res.json()["events"])
    with db.SessionLocal() as session:
        customer = Message(channel=Channel.WECOM, external_id=str(uuid4()), group_id="group", sender_id="wm" + "a" * 24,
                           sender_name="客户", content="升到 6.15", sent_at=datetime.now(timezone.utc))
        support = Message(channel=Channel.WECOM, external_id=str(uuid4()), group_id="group", sender_id="employee",
                          sender_name="同事", content="内部回复", sent_at=datetime.now(timezone.utc), msg_type=MessageType.TEXT)
        session.add_all([customer, support]); session.commit()
        ids = [str(customer.id), str(support.id)]
    monkeypatch.setattr(upgrades, "get_provider", lambda: (_ for _ in ()).throw(RuntimeError("没配置")))
    res = clients["支持"].post("/api/upgrades/prefill", json={"channel": "wecom", "group_id": "group", "message_ids": ids})
    assert res.status_code == 200 and res.json()["ai_error"]
    assert "升到 6.15" in res.json()["quote"] and "内部回复" not in res.json()["quote"]
    assert res.json()["profile_versions"] == [{"environment": "生产环境", "version": "LTS_9.24"}]


def test_sync_through_completion_and_changed_plan(people, form, old):
    clients, _, sent = people
    calls, records, _ = old
    row = create(clients["支持"], form)
    path = f"/api/upgrades/{row['id']}"
    assert clients["运维负责人"].post(path + "/approve", json=PLAN).status_code == 200
    sent.clear()
    for progress in ("执行中", "待验证", "已完成"):
        records[1]["progress"] = progress
        result = clients["支持"].post(path + "/refresh")
        assert result.json()["stage"] == progress
    assert [n["title"] for n in sent] == ["升级进度：执行中", "升级进度：待验证", "升级进度：已完成"]
    count = len(calls)
    upgrades.sweep()
    assert len(calls) == count


def test_submit_failure_and_sync_error_dedup(people, form, old, monkeypatch):
    clients, _, sent = people
    original = portal._forward
    def failing(method, path, query, body, content_type, email):
        if path.endswith("/submit"):
            return httpx.Response(400, json={"error": "排期失败"})
        if method == "GET":
            return httpx.Response(400, json={"error": "读取失败"})
        return original(method, path, query, body, content_type, email)
    monkeypatch.setattr(portal, "_forward", failing)
    row = create(clients["支持"], form)
    path = f"/api/upgrades/{row['id']}"
    sent.clear()
    res = clients["运维负责人"].post(path + "/approve", json=PLAN)
    assert res.status_code == 200 and res.json()["status"] == "approved"
    assert any(e["kind"] == "submit_failed" for e in res.json()["events"])
    # 排期没提交上去：不显示已排期，也不发「升级已排期」，告诉申请人先别和客户约时间
    assert res.json()["stage"] == "待排期"
    assert [n["title"] for n in sent] == ["升级审批通过了，排期还没提交成功"]
    clients["支持"].post(path + "/refresh")
    res = clients["支持"].post(path + "/refresh").json()
    assert res["sync_error"] == "读取失败"
    assert sum(e["kind"] == "sync_failed" for e in res["events"]) == 1


def test_ops_can_approve_own_and_admin_cannot(people, form, old):
    clients, ids, _ = people
    row = create(clients["运维负责人"], form)
    assert clients["运维负责人"].post(f"/api/upgrades/{row['id']}/approve", json=PLAN).status_code == 200
    with db.SessionLocal() as session:
        admin = session.scalar(select(Staff).where(Staff.username == "lisi"))
        ops = session.get(Staff, ids["运维负责人"])
        admin.team_id = ops.team_id
        session.commit()
    assert clients["管理员"].get("/api/upgrades/access").json()["can_approve"] is False


def test_group_access_is_enforced(client, monkeypatch, form):
    with db.SessionLocal() as session:
        bi = session.scalar(select(Team).where(Team.name == "BI 组"))
        user = Staff(name="无群权限", username="nogroup", password_hash=auth.hash_password("password123"), team_id=bi.id)
        session.add(user)
        session.commit()
    c = TestClient(app)
    assert c.post("/api/auth/login", json={"username": "nogroup", "password": "password123"}).status_code == 200
    assert c.post("/api/upgrades", json=form).status_code == 403
    assert c.post("/api/upgrades/prefill", json={"channel": "wecom", "group_id": "group"}).status_code == 403
    assert c.get("/api/upgrades", params={"channel": "wecom", "group_id": "group", "scope": "all"}).status_code == 403


def verified(clients, records, row):
    path = f"/api/upgrades/{row['id']}"
    assert clients["运维负责人"].post(path + "/approve", json=PLAN).status_code == 200
    records[1]["progress"] = "待验证"
    assert clients["支持"].post(path + "/refresh").json()["stage"] == "待验证"
    res = clients["支持"].post(path + "/verify", json={})
    assert res.status_code == 200, res.text
    return res.json()


def links(result):
    return [e["text"] for e in result["events"] if e["kind"] == "env_link"]


TEST_ENV = {"id": 3, "client_key": "instance:3", "business_line": "", "environment_type": "TEST", "name": "测试环境",
            "is_primary": True, "current_version_id": 0, "current_version": "", "memo": "老环境", "documents": [],
            "archived": False, "revision": 2}


def test_verify_registers_missing_environment(people, form, old):
    clients, _, _ = people
    calls, records, behavior = old
    behavior["ws"]["instances"] = [dict(TEST_ENV)]
    result = verified(clients, records, create(clients["支持"], form))
    assert result["stage"] == "已完成"
    assert links(result) == ["已在客户资料登记生产环境，版本 6.15 已确认"]
    [(_, _, body, email)] = [c for c in calls if c[0] == "PUT"]
    assert email == "支持@example.com"
    assert {k: body[k] for k in ("customer_id", "product_type", "customer_env_id", "remark", "tech_support", "revision")} == \
        {"customer_id": 5, "product_type": "有数BI", "customer_env_id": 7, "remark": "备注", "tech_support": "支持", "revision": "a" * 64}
    assert re.fullmatch(r"[A-Za-z0-9_-]{8,80}", body["request_key"])
    kept, added = body["instances"]
    assert kept == TEST_ENV
    assert added == {"id": 0, "client_key": f"wb-upgrade-{result['number']}", "business_line": "", "environment_type": "PROD",
                     "name": "生产环境", "is_primary": False, "current_version_id": 0, "current_version": "", "memo": "",
                     "documents": [], "archived": False, "revision": 0}


def test_completion_from_sync_registers_first_environment_as_primary(people, form, old):
    clients, _, _ = people
    calls, records, _ = old
    row = create(clients["支持"], form)
    path = f"/api/upgrades/{row['id']}"
    assert clients["运维负责人"].post(path + "/approve", json=PLAN).status_code == 200
    records[1].update(progress="已完成", status="completed")
    result = clients["支持"].post(path + "/refresh").json()
    assert links(result) == ["已在客户资料登记生产环境，版本 6.15 已确认"]
    [(_, _, body, email)] = [c for c in calls if c[0] == "PUT"]
    assert email == "支持@example.com" and body["instances"][0]["is_primary"] is True


def test_registered_pending_unknown_customer_and_save_failure(people, form, old):
    clients, _, _ = people
    calls, records, behavior = old
    behavior["ws"]["instances"] = [{**TEST_ENV, "id": 9, "environment_type": "PROD", "name": "生产环境"}]
    behavior["bi"] = {"status": "pending", "reason": "存在未核实或不同系统的版本记录，请在 BI 变更中核实"}
    result = verified(clients, records, create(clients["支持"], form))
    assert links(result) == ["客户资料里生产环境版本旧系统还要核实：存在未核实或不同系统的版本记录，请在 BI 变更中核实"]
    assert not [c for c in calls if c[0] == "PUT"]

    behavior.update(bi=None)
    behavior["ws"]["instances"] = [{**TEST_ENV, "id": 9, "environment_type": "PROD", "name": "生产环境", "business_line": "零售"}]
    result = verified(clients, records, create(clients["支持"], form))
    assert links(result) == ["客户资料里已有生产环境，但和这次升级的业务线对不上，版本要到客户资料核实"]
    behavior["ws"]["instances"].append({**TEST_ENV, "id": 10, "environment_type": "PROD", "name": "生产二", "business_line": "零售"})
    result = verified(clients, records, create(clients["支持"], {**form, "business_line": "零售"}))
    assert links(result) == ["客户资料里有 2 套生产环境，这次没选是哪一套，版本要到客户资料核实"]
    assert not [c for c in calls if c[0] == "PUT"]

    behavior.update(customers=[{"customer_id": 6, "customer_name": "客户甲二部"}])
    result = verified(clients, records, create(clients["支持"], {**form, "customer_id": 0}))
    assert links(result) == ["旧系统客户资料里没找到「客户甲」，生产环境没登记，版本要到客户资料手工登记"]

    behavior.update(customers=[{"customer_id": 5, "customer_name": "客户甲"}], save_error="请重新打开环境资料后保存")
    behavior["ws"]["instances"] = []
    result = verified(clients, records, create(clients["支持"], {**form, "customer_id": 0}))
    assert result["stage"] == "已完成"
    assert links(result) == ["生产环境没能登记到客户资料：请重新打开环境资料后保存"]


def test_change_binds_environment_only_when_type_has_several(people, form, old):
    clients, _, _ = people
    calls, _, behavior = old
    prod = {**TEST_ENV, "id": 9, "environment_type": "PROD", "name": "生产环境"}
    behavior["ws"]["instances"] = [prod, dict(TEST_ENV)]
    for instances, bound in (([prod, dict(TEST_ENV)], 0), ([prod, {**prod, "id": 10, "name": "生产二"}], 9)):
        behavior["ws"]["instances"] = instances
        row = create(clients["支持"], {**form, "environment_instance_id": 9, "customer_env_id": 7})
        calls.clear()
        assert clients["运维负责人"].post(f"/api/upgrades/{row['id']}/approve", json=PLAN).status_code == 200
        assert calls[0][:2] == ("GET", "customer-envs/workspace")
        assert calls[1][1] == "ops/changes" and calls[1][2]["environment_instance_id"] == bound


def _creates(calls):
    return sum(1 for method, path, _, _ in calls if (method, path) == ("POST", "ops/changes"))


def _age(request_id, minutes):
    """把「点了通过、在等旧系统回话」的时间往前拨，模拟过了几分钟"""
    with db.SessionLocal() as session:
        row = session.get(UpgradeRequest, UUID(request_id))
        row.updated_at = datetime.now(timezone.utc) - upgrades.timedelta(minutes=minutes)
        session.commit()


def test_approve_never_creates_twice_when_result_unknown(people, form, old):
    """旧系统建好了但回话丢了：马上按申请号找到那条接着排期，不会再建一条。"""
    clients, _, _ = people
    calls, records, behavior = old
    row = create(clients["支持"], form)
    path = f"/api/upgrades/{row['id']}"
    behavior["create_lost"] = True
    res = clients["运维负责人"].post(path + "/approve", json=PLAN)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "approved" and body["change_id"] == 1 and body["stage"] == "已排期"
    assert _creates(calls) == 1 and records[1]["status"] == "scheduled"
    assert any("按申请号找到刚建好的记录" in e["text"] for e in body["events"])
    # 再点也不会再建
    assert clients["运维负责人"].post(path + "/approve", json=PLAN).status_code == 409
    assert _creates(calls) == 1


def test_approve_waits_then_retries_only_when_surely_not_created(people, form, old):
    """旧系统没回话、按申请号也找不到：先不让再建，过了等待时间还找不到才重新建；明确拒了的可以马上再点。"""
    clients, _, sent = people
    calls, records, behavior = old
    row = create(clients["支持"], form)
    path = f"/api/upgrades/{row['id']}"
    behavior["create_down"] = True
    res = clients["运维负责人"].post(path + "/approve", json=PLAN)
    assert res.status_code == 502 and "不会重复建" in res.text
    detail = clients["支持"].get(path).json()
    assert detail["status"] == "pending" and detail["change_status"] == upgrades.CREATING
    assert detail["can_edit"] is False and detail["can_withdraw"] is False
    assert any(e["kind"] == "old_record_unknown" for e in detail["events"])
    # 紧接着再点、退回、撤回、修改都不行：说不准旧系统是不是正在建
    behavior["create_down"] = False
    res = clients["运维负责人"].post(path + "/approve", json=PLAN)
    assert res.status_code == 409 and "过几分钟" in res.text
    assert clients["运维负责人"].post(path + "/reject", json={"reason": "不升了"}).status_code == 409
    assert clients["支持"].post(path + "/withdraw").status_code == 409
    assert clients["支持"].put(path, json=form).status_code == 409
    assert _creates(calls) == 1
    # 过了等待时间还找不到：确实没建成，可以重新建
    _age(row["id"], 5)
    sent.clear()
    res = clients["运维负责人"].post(path + "/approve", json=PLAN)
    assert res.status_code == 200, res.text
    assert res.json()["stage"] == "已排期" and _creates(calls) == 2 and records[1]["status"] == "scheduled"

    # 明确拒了：标记清掉，改好马上能再点
    row2 = create(clients["支持"], form)
    path2 = f"/api/upgrades/{row2['id']}"
    behavior["create_error"] = "version upgrade requires current and target version"
    assert clients["运维负责人"].post(path2 + "/approve", json=PLAN).status_code == 502
    assert clients["支持"].get(path2).json()["change_status"] is None
    behavior["create_error"] = None
    assert clients["运维负责人"].post(path2 + "/approve", json=PLAN).status_code == 200


def test_approve_resumes_on_found_or_saved_record_after_restart(people, form, old, monkeypatch):
    """拿到编号后进程挂了：编号已记下的接着排期；没记下但旧系统里有的，按申请号找到接着排期；都不再建第二条。"""
    clients, _, _ = people
    calls, records, behavior = old
    row = create(clients["支持"], form)
    path = f"/api/upgrades/{row['id']}"
    original = upgrades.notify_scheduled

    def crash(*args, **kwargs):
        raise RuntimeError("进程重启")
    monkeypatch.setattr(upgrades, "notify_scheduled", crash)
    with pytest.raises(RuntimeError):
        clients["运维负责人"].post(path + "/approve", json=PLAN)
    detail = clients["支持"].get(path).json()
    assert detail["status"] == "pending" and detail["change_id"] == 1
    # 编号记下了：不能退回、撤回，只能点通过接着排期
    assert clients["运维负责人"].post(path + "/reject", json={"reason": "不升了"}).status_code == 409
    monkeypatch.setattr(upgrades, "notify_scheduled", original)
    submits = sum(1 for _, p, _, _ in calls if p == "ops/changes/1/submit")
    res = clients["运维负责人"].post(path + "/approve", json=PLAN)
    assert res.status_code == 200, res.text
    assert res.json()["change_id"] == 1 and res.json()["stage"] == "已排期" and _creates(calls) == 1
    # 挂之前旧系统里已经提交过排期了：不再提交一遍
    assert sum(1 for _, p, _, _ in calls if p == "ops/changes/1/submit") == submits

    # 旧系统建好了，编号还没来得及记下进程就挂了：只留下「在建」标记
    row2 = create(clients["支持"], form)
    path2 = f"/api/upgrades/{row2['id']}"
    with db.SessionLocal() as session:
        session.get(UpgradeRequest, UUID(row2["id"])).change_status = upgrades.CREATING
        session.commit()
    records[2] = {"id": 2, "change_id": "CHG-002", "status": "draft", "revision": 1,
                  "issue": f"客户原话：客户要求升级\n来自工作台升级申请 {row2['number']}（客户群）", "background": ""}
    before = _creates(calls)
    res = clients["运维负责人"].post(path2 + "/approve", json=PLAN)
    assert res.status_code == 200, res.text
    assert res.json()["change_id"] == 2 and _creates(calls) == before
    assert ("POST", "ops/changes/2/submit") in [(m, p) for m, p, _, _ in calls]
    assert any("按申请号找到上次建好的旧系统记录 CHG-002" in e["text"] for e in res.json()["events"])

    # 旧系统里有两条带同一申请号的（别的途径重复建了）：不挑，请运维先在旧系统里处理
    row3 = create(clients["支持"], form)
    path3 = f"/api/upgrades/{row3['id']}"
    with db.SessionLocal() as session:
        session.get(UpgradeRequest, UUID(row3["id"])).change_status = upgrades.CREATING
        session.commit()
    mark = f"工作台升级申请 {row3['number']}"
    records[3] = {"id": 3, "change_id": "CHG-003", "status": "draft", "issue": "", "background": f"申请人 支持，{mark}"}
    records[4] = {"id": 4, "change_id": "CHG-004", "status": "draft", "issue": "", "background": f"申请人 支持，{mark}"}
    res = clients["运维负责人"].post(path3 + "/approve", json=PLAN)
    assert res.status_code == 409 and "CHG-003、CHG-004" in res.text
    records[4]["status"] = "canceled"  # 运维取消了多的那条
    res = clients["运维负责人"].post(path3 + "/approve", json=PLAN)
    assert res.status_code == 200 and res.json()["change_id"] == 3 and _creates(calls) == before


def test_direct_request_without_conversation(people, form, old):
    """12-15 用户：有些客户的会话没接进工作台，也要能提升级。在「升级申请」页直接提：不带渠道和群，按填的客户定审批人，审批排期照旧。"""
    clients, ids, sent = people
    calls, records, _ = old
    direct = form | {"channel": None, "group_id": "", "group_name": "", "customer_quote": "", "source_message_ids": ["x"]}
    # 渠道和群只填一个不行；BI 以外的人不能提
    assert clients["支持"].post("/api/upgrades", json=form | {"group_id": ""}).status_code == 422
    assert clients["支持"].post("/api/upgrades", json=direct | {"channel": "wecom"}).status_code == 422
    assert clients["中台"].post("/api/upgrades", json=direct).status_code == 403
    # 按客户名带出档案里的版本、运维负责人；审批人候选按客户定
    info = clients["支持"].get("/api/upgrades/customer-info", params={"name": "客户甲"}).json()
    assert info["customer"] == "客户甲" and info["ops_owner"] == "运维负责人"
    assert info["profile_versions"] == [{"environment": "生产环境", "version": "LTS_9.24"}]
    assert clients["支持"].get("/api/upgrades/customer-info", params={"name": "没有这家"}).json()["customer"] is None
    assert clients["中台"].get("/api/upgrades/customer-info", params={"name": "客户甲"}).status_code == 403
    approvers = clients["支持"].get("/api/upgrades/approvers", params={"customer": "客户甲"}).json()
    assert approvers["auto"]["name"] == "运维负责人" and approvers["from_owner"] is True
    sent.clear()
    row = create(clients["支持"], direct)
    assert row["channel"] is None and row["group_id"] == "" and row["group_name"] == "" and row["source_message_ids"] == []
    assert row["approver_name"] == "运维负责人" and [s["receiver"] for s in sent] == ["运维负责人@example.com"]
    assert "直接提交" in sent[0]["body"]
    assert any(e["text"].startswith("直接提交升级申请") for e in clients["支持"].get("/api/upgrades/" + row["id"]).json()["events"])
    # 列表里能看到，运维照常审批排期；旧系统记录写明是直接提的，按申请号还能对上
    assert row["id"] in [u["id"] for u in clients["支持"].get("/api/upgrades").json()]
    assert row["id"] in [u["id"] for u in clients["运维负责人"].get("/api/upgrades", params={"scope": "approve"}).json()]
    path = "/api/upgrades/" + row["id"]
    assert clients["支持"].put(path, json=direct | {"detail": "补一句"}).json()["detail"] == "补一句"
    result = clients["运维负责人"].post(path + "/approve", json=PLAN)
    assert result.status_code == 200, result.text
    assert result.json()["stage"] == "已排期"
    # 批完就不在「待我审批」里了，「全部」里还能看到（泡泡 #98）
    seen = {scope: [u["id"] for u in clients["运维负责人"].get("/api/upgrades", params={"scope": scope}).json()]
            for scope in ("approve", "all")}
    assert row["id"] not in seen["approve"] and row["id"] in seen["all"]
    body = next(c[2] for c in calls if c[:2] == ("POST", "ops/changes"))
    assert body["issue"] == f"来自工作台升级申请 {row['number']}（直接提交，不经会话）"
    # 申请号写在说明里：回话丢了再点通过，也能按申请号找到这条，不重复建
    with db.SessionLocal() as session:
        assert len(upgrades.created_before(session, session.get(UpgradeRequest, UUID(row["id"])), session.get(Staff, ids["运维负责人"]))) == 1
