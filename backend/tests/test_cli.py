"""命令行工具：令牌只管查询接口、停用和过期、只给挑过的字段、已核实和参考分开、名字对不准只给候选、留查询记录；客户端真跑一遍。"""

import json
import os
import subprocess
import sys
import threading
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient

from app import db
from app.api import cli, portal
from app.auth import _now
from app.config import settings
from app.main import app
from app.models import CliToken, CustomerProfile, Role, Staff

SECRET = "http://10.1.2.3 账号 root 密码 abc"


def _customer(cid, name, products=(), details=()):
    return {"customer_id": cid, "customer_name": name, "service_products": list(products), "details": list(details)}


ED = _customer(1, "华东证券", [{"product_type": "数开平台", "state": "in_progress", "tech_support": "何一", "ops_support": "郭二"}], [
    {"product_type": "数开平台", "env_address": SECRET, "remark": SECRET, "deploy_info": SECRET, "ops_support": "旧负责人",
     "workspace": {"instances": [
         {"environment_type": "PROD", "name": "生产环境", "version": "V10.0-Update09", "version_status": "confirmed", "documents": [{"url": SECRET}]},
         {"environment_type": "TEST", "name": "测试环境", "version": "V9.0", "version_status": "pending"},
         {"environment_type": "POC", "name": "POC环境", "version": "", "version_status": "missing"},
         {"environment_type": "PROD", "name": "老环境", "version": "V7", "version_status": "confirmed", "archived": True}]}}])
BI = _customer(2, "泸南发展", [{"product_type": "有数BI", "state": "completed", "tech_support": "姜三", "ops_support": ""}])
BI_OK = _customer(3, "泸南银行", [], [{"product_type": "有数BI", "workspace": {"instances": [
    {"environment_type": "PROD", "name": "生产环境", "bi_version": {"version": "10.3", "status": "confirmed", "source_at": "2026-12-07T19:38:50+08:00"}}]}}])
CUSTOMERS = [ED, BI, BI_OK]
HISTORY = [{"customer_id": 1, "environment": "生产环境", "kind": "upgrade", "result": "success", "from_version": "V10.0-Update08",
            "to_version": "V10.0-Update09", "effective_at": "2026-12-15T18:36:26+08:00", "operator": "郭二", "note": SECRET}]
CHANGES = [
    {"id": 1, "customer_id": 2, "product_type": "有数BI", "change_type": "release", "status": "scheduled", "progress": "准备中", "current_version": "10.1",
     "target_version": "10.4", "plan_end_time": "2026-12-23T18:00:00+08:00", "executors": ["胡四"], "issue": SECRET, "detail": SECRET},
    {"id": 2, "customer_id": 2, "product_type": "有数BI", "change_type": "release", "status": "draft", "progress": "已完成", "current_version": "9.26",
     "target_version": "10.1", "plan_end_time": "2026-10-20T18:00:00+08:00", "executors": []},
    # 没关联客户编号的：只有名字，有的带环境
    *({"id": 10 + i, "customer_id": 0, "customer_name": n, "product_type": "有数BI", "change_type": "release", "status": "scheduled",
       "current_version": "10.1", "target_version": v, "plan_end_time": f"2026-12-0{i + 1}T18:00:00+08:00", "executors": None}
      for i, (n, v) in enumerate([("华东证券", "11.1"), ("华东证券-生产", "11.2"), ("华东证券-海外环境", "11.3"), ("华东证券-资管子公司", "11.4"),
                                  ("新华东证券", "11.5")]))]


@pytest.fixture()
def old(monkeypatch):
    state = {"forbid": set(), "emails": []}

    def handler(request):
        path = request.url.path
        if path == "/api/auth/workbench/exchange":
            state["emails"].append(json.loads(request.content)["email"])
            return httpx.Response(200, json={"data": {"token": "t", "expires_at": "2099-01-01T00:00:00Z"}})
        assert request.method == "GET"
        q = {k: v[0] for k, v in parse_qs(request.url.query.decode()).items()}
        if path in state["forbid"]:
            return httpx.Response(403, json={"error": "forbidden"})
        rows = {"/api/customer-envs/customers": [c for c in CUSTOMERS if q.get("customer_name", "") in c["customer_name"]],
                "/api/ops/ed-versions/history": [h for h in HISTORY if str(h["customer_id"]) == q.get("customer_id")],
                "/api/ops/changes": [c for c in CHANGES if (q["keyword"] in json.dumps(c, ensure_ascii=False) if "keyword" in q
                                                         else str(c["customer_id"]) == q.get("customer_id"))]}[path]
        return httpx.Response(200, json={"data": {"items": rows, "total": len(rows)}})

    monkeypatch.setattr(portal, "_transport", httpx.MockTransport(handler))
    monkeypatch.setattr(settings, "portal_base_url", "http://portal.test")
    monkeypatch.setattr(settings, "portal_exchange_key", "k")
    portal.forget()
    yield state
    portal.forget()


@pytest.fixture()
def token(client, old):
    sid = client.get("/api/auth/me").json()["id"]
    assert client.patch(f"/api/staff/{sid}", json={"email": "lisi@example.com"}).status_code == 200
    r = client.post("/api/cli/tokens", json={"name": " 笔记本 "})
    assert r.status_code == 201 and r.headers["cache-control"] == "no-store"
    return r.json()


def ask(token, name="华东证券", path="customer", **params):
    """不带网页登录，只带令牌。"""
    params = {"name": name, **params} if path == "customer" else params
    return TestClient(app).get(f"/api/cli/v1/{path}", params=params, headers={"Authorization": f"Bearer {token}"})


def test_token_scope(client, token):
    raw = token["token"]
    assert token["name"] == "笔记本" and raw.endswith(token["hint"])
    listed = client.get("/api/cli/tokens")
    assert raw not in listed.text and len(listed.json()) == 1
    with db.SessionLocal() as s:
        assert s.query(CliToken).one().token_hash != raw
    assert ask(raw, path="me").json()["name"] == "李四"
    # 令牌在别的接口、包括管令牌的接口上都不管用
    for path in ("cli/tokens", "cli/queries", "groups", "staff", "portal/customer-envs/customers", "auth/me"):
        assert TestClient(app).get(f"/api/{path}", headers={"Authorization": f"Bearer {raw}"}).status_code == 401, path
    assert TestClient(app).get("/api/cli/v1/customer?name=x").status_code == 401
    # 带了错的令牌，不会退回去用网页登录
    assert client.get("/api/cli/v1/me", headers={"Authorization": "Bearer bad"}).status_code == 401
    assert client.get("/api/cli/v1/me").status_code == 200


def test_token_stops_working(client, token):
    raw = token["token"]
    with db.SessionLocal() as s:
        s.query(CliToken).one().expires_at = _now() - timedelta(seconds=1)
        s.commit()
    assert "过期" in ask(raw, path="me").json()["detail"]
    with db.SessionLocal() as s:
        s.query(CliToken).one().expires_at = _now() + timedelta(days=1)
        s.query(Staff).one().role = Role.DEVELOPER
        s.commit()
    assert ask(raw, path="me").status_code == 403
    with db.SessionLocal() as s:
        person = s.query(Staff).one()
        person.role, person.active = Role.ADMIN, False
        s.commit()
    assert ask(raw, path="me").status_code == 401
    with db.SessionLocal() as s:
        s.query(Staff).one().active = True
        s.commit()
    assert ask(raw, path="me").status_code == 200
    assert client.delete(f"/api/cli/tokens/{token['id']}").status_code == 204
    assert ask(raw, path="me").status_code == 401 and client.get("/api/cli/tokens").json() == []


def test_using_cli_does_not_mark_online(client, token):
    with db.SessionLocal() as s:
        s.query(Staff).one().last_seen = None
        s.commit()
    assert ask(token["token"]).status_code == 200
    with db.SessionLocal() as s:
        assert s.query(Staff).one().last_seen is None and s.query(CliToken).one().last_used_at


def test_token_limit_and_owner(client, token):
    for i in range(cli.MAX_TOKENS - 1):
        assert client.post("/api/cli/tokens", json={"name": f"t{i}"}).status_code == 201
    assert client.post("/api/cli/tokens", json={"name": "多了"}).status_code == 409
    assert client.post("/api/cli/tokens", json={"name": "  "}).status_code == 422
    r = client.post("/api/staff", json={"name": "王五", "username": "wangwu", "password": "password123", "role": "support"})
    assert r.status_code == 201, r.text
    other = TestClient(app)
    assert other.post("/api/auth/login", json={"username": "wangwu", "password": "password123"}).status_code == 200
    assert other.get("/api/cli/tokens").json() == []
    assert other.delete(f"/api/cli/tokens/{token['id']}").status_code == 404
    ask(token["token"])
    assert other.get("/api/cli/queries").json() == [] and len(client.get("/api/cli/queries").json()) == 1


def test_customer(client, token, old):
    r = ask(token["token"])
    assert r.status_code == 200, r.text
    assert old["emails"] == ["lisi@example.com"]  # 以本人身份查
    for leak in ("10.1.2.3", "密码", "env_address", "remark", "documents", "旧负责人", "V7"):
        assert leak not in r.text
    d = r.json()
    p = d["products"][0]
    assert (d["customer"], p["product"], p["service"], p["tech_support"], p["ops_support"]) == ("华东证券", "数据中台", "维保中", "何一", "郭二")
    assert [(e["environment"], e["version"], e["status"]) for e in p["environments"]] == [
        ("生产", "V10.0-Update09", "confirmed"), ("测试", "V9.0", "unconfirmed"), ("POC", None, "missing")]
    assert d["recent_changes"][0]["to_version"] == "V10.0-Update09" and d["recent_changes"][0]["date"] == "2026-12-15"


def test_bi_changes_without_customer_id(client, token):
    d = ask(token["token"], changes=20).json()
    assert [(c["to_version"], c["environment"]) for c in d["recent_changes"] if c["product"] == "有数BI"] == [
        ("11.3", "海外环境"), ("11.2", "生产"), ("11.1", None)]


def test_references_only_without_confirmed(client, token):
    with db.SessionLocal() as s:
        for name in ("泸南发展", "泸南银行"):
            s.add(CustomerProfile(name=name, companies=[f"{name}集团有限公司"], environments=[
                {"product": "有数BI", "instances": [{"env": "生产", "version": "LTS_9.8"}]}]))
        s.commit()
    d = ask(token["token"], "泸南发展").json()
    p = d["products"][0]
    assert p["environments"] == [] and p["ops_support"] is None
    # 排期中的 10.4 只在变更里，不能当成现在的版本
    assert [(r["version"], r["as_of"]) for r in p["references"]] == [("10.1", "2026-10-20"), ("LTS_9.8", None)]
    assert [(c["to_version"], c["status"]) for c in d["recent_changes"]] == [("10.4", "已排期"), ("10.1", "已完成")]
    p = ask(token["token"], "泸南银行").json()["products"][0]
    assert p["environments"][0]["version"] == "10.3" and p["environments"][0]["as_of"] == "2026-12-07" and p["references"] == []


def test_names_and_log(client, token):
    raw = token["token"]
    assert ask(raw, "华东").json()["customer"] == "华东证券"  # 只有一家对得上
    assert ask(raw, "泸南").json() == {"query": "泸南", "found": False, "candidates": ["泸南发展", "泸南银行"]}
    with db.SessionLocal() as s:
        s.add(CustomerProfile(name="泸南发展", companies=["四川泸南集团有限公司"]))
        s.commit()
    assert ask(raw, "四川泸南").json()["candidates"] == ["泸南发展"]
    assert ask(raw, "没有这家").json()["candidates"] == []
    assert ask(raw, "  ").status_code == 422
    assert [(q["query"], q["outcome"], q["token_name"]) for q in reversed(client.get("/api/cli/queries").json())] == [
        ("华东", "found", "笔记本"), ("泸南", "candidates", "笔记本"), ("四川泸南", "candidates", "笔记本"), ("没有这家", "none", "笔记本")]


def test_partial_and_errors(client, token, old, monkeypatch):
    old["forbid"].add("/api/ops/changes")
    d = ask(token["token"]).json()
    assert d["found"] and d["recent_changes"] and "有数BI" in d["warnings"][0]
    old["forbid"].add("/api/customer-envs/customers")
    assert ask(token["token"]).status_code == 403
    assert client.get("/api/cli/queries").json()[0]["outcome"] == "error"
    monkeypatch.setattr(cli, "PER_MINUTE", 2)
    assert ask(token["token"]).status_code == 429


# ---------- 客户端 ----------


def test_client_script(client, token, tmp_path):
    """把下载到的脚本真跑起来，请求经本地小服务转给测试里的后台。"""
    class Relay(BaseHTTPRequestHandler):
        def do_GET(self):
            r = TestClient(app).get(self.path, headers={"Authorization": self.headers.get("Authorization", "")})
            self.send_response(r.status_code)
            self.end_headers()
            self.wfile.write(r.content)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Relay)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        site = f"http://127.0.0.1:{server.server_port}"
        script = tmp_path / "wb"
        body = TestClient(app).get("/api/cli/wb")
        assert body.status_code == 200 and "__SITE__" not in body.text
        script.write_text(body.text, encoding="utf-8")

        def run(*args, tok=token["token"]):
            env = {**os.environ, "HOME": str(tmp_path), "WB_SITE": site, "WB_TOKEN": tok, "no_proxy": "*"}
            return subprocess.run([sys.executable, str(script), *args], env=env, capture_output=True, text=True, timeout=30)

        r = run("customer", "华东证券")
        assert r.returncode == 0, r.stderr
        assert "生产：V10.0-Update09（已核实）" in r.stdout and "POC：没登记" in r.stdout and "V10.0-Update08 → V10.0-Update09" in r.stdout
        assert json.loads(run("customer", "华东证券", "--json").stdout)["customer"] == "华东证券"
        assert run("customer", "泸南").returncode == 3
        r = run("customer", "泸南发展")
        assert "参考：10.1（BI 运维任务已完成，版本没核实，2026-10-20）" in r.stdout and "（计划）" in r.stdout
        assert "李四" in run("whoami").stdout
        r = run("whoami", tok="bad")
        assert r.returncode == 1 and "重新生成" in r.stderr and "Traceback" not in r.stderr
        assert "还没登录" in run("whoami", tok="").stderr
        assert run().returncode == 2
    finally:
        server.shutdown()
