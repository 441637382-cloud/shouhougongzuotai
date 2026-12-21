"""公司单点登录（网易 OpenID Connect）：用假的公司登录服务走完整个流程。"""

import base64
import hashlib
import hmac
import json
import time
import uuid
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from app import sso
from app.config import settings
from app.main import app

CLIENT_ID = "wb-client-id"
SECRET = "wb-client-secret-0123456789"
REDIRECT = "http://testserver/api/auth/sso/callback"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def make_token(claims: dict, secret: str = SECRET, alg: str = "HS256") -> str:
    head = _b64(json.dumps({"alg": alg, "typ": "JWT"}).encode())
    body = _b64(json.dumps(claims).encode())
    sig = _b64(hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest())
    return f"{head}.{body}.{sig}"


class FakeProvider:
    """假的 login.netease.com：记住授权请求里的 nonce，换 token 时签进 id_token。"""

    def __init__(self):
        self.sub = "yiyongjie"
        self.fullname = "易永杰"
        self.nonce = ""
        self.claims: dict = {}  # 额外覆盖 id_token 里的字段
        self.secret = SECRET
        self.userinfo_status = 200
        self.userinfo_sub: str | None = None
        self.email: str | None = None  # userinfo 里的邮箱，默认 账号@corp.netease.com
        self.token_requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/connect/token":
            self.token_requests.append(request)
            now = int(time.time())
            claims = {"iss": "https://login.netease.com/connect", "aud": CLIENT_ID, "sub": self.sub,
                      "iat": now, "exp": now + 600, "nonce": self.nonce, **self.claims}
            return httpx.Response(200, json={"access_token": "at-123", "token_type": "Bearer", "expires_in": 3600,
                                             "id_token": make_token(claims, self.secret)})
        if request.url.path == "/connect/userinfo":
            assert request.headers["authorization"] == "Bearer at-123"
            return httpx.Response(self.userinfo_status, json={
                "sub": self.userinfo_sub or self.sub, "fullname": self.fullname,
                "email": self.email or f"{self.sub}@corp.netease.com"})
        return httpx.Response(404)


@pytest.fixture()
def op(monkeypatch):
    fake = FakeProvider()
    monkeypatch.setattr(settings, "sso_client_id", CLIENT_ID)
    monkeypatch.setattr(settings, "sso_client_secret", SECRET)
    monkeypatch.setattr(settings, "sso_redirect_uri", REDIRECT)
    monkeypatch.setattr(sso, "_transport", httpx.MockTransport(fake.handler))
    return fake


def _add(client, name, username, role="support"):
    # 配了单点登录就只能用网易账号登录，加成员不设密码
    r = client.post("/api/staff", json={"name": name, "username": username, "role": role})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _start(c: TestClient, op: FakeProvider) -> str:
    """点「用网易账号登录」，返回 state。"""
    r = c.get("/api/auth/sso/login", follow_redirects=False)
    assert r.status_code == 302
    url = urlsplit(r.headers["location"])
    assert f"{url.scheme}://{url.netloc}{url.path}" == "https://login.netease.com/connect/authorize"
    q = {k: v[0] for k, v in parse_qs(url.query).items()}
    assert q["client_id"] == CLIENT_ID and q["redirect_uri"] == REDIRECT and q["response_type"] == "code"
    assert q["scope"].split() == ["openid", "nickname", "fullname", "email"]
    op.nonce = q["nonce"]
    return q["state"]


def _sso_login(op: FakeProvider, c: TestClient | None = None):
    """走一遍公司登录，返回（浏览器, 回调的响应）。"""
    c = c or TestClient(app)
    state = _start(c, op)
    r = c.get("/api/auth/sso/callback", params={"code": "code-1", "state": state}, follow_redirects=False)
    return c, r


def _error(r) -> dict:
    assert r.status_code == 302, r.text
    url = urlsplit(r.headers["location"])
    assert url.path == "/"
    return {k: v[0] for k, v in parse_qs(url.query).items()}


def test_off_until_configured(client):
    assert client.get("/api/auth/state").json()["sso_enabled"] is False
    r = TestClient(app).get("/api/auth/sso/login", follow_redirects=False)
    assert _error(r) == {"sso_error": "off"}


def test_switch_account_forces_relogin(client, op):
    """泡泡 #87：浏览器记住了公共邮箱的网易账号，点「换一个网易账号登录」要公司登录页重新输账号密码。"""
    _add(client, "易永杰", "YiYongJie")

    def prompt(path):
        r = TestClient(app).get(path, follow_redirects=False)
        assert r.status_code == 302
        return parse_qs(urlsplit(r.headers["location"]).query).get("prompt")

    assert prompt("/api/auth/sso/login") is None
    assert prompt("/api/auth/sso/login?switch=1") == ["login"]


def test_auto_bind_when_account_and_name_match(client, op):
    sid = _add(client, "易永杰", "YiYongJie")
    assert client.get("/api/auth/state").json()["sso_enabled"] is True

    c, r = _sso_login(op)
    assert r.status_code == 302 and r.headers["location"] == "/"
    me = c.get("/api/auth/me").json()
    assert me["id"] == sid and me["sso_subject"] == "yiyongjie"
    # 换 token 用的是 Basic 认证、登记的回调地址
    req = op.token_requests[0]
    assert req.headers["authorization"] == "Basic " + base64.b64encode(f"{CLIENT_ID}:{SECRET}".encode()).decode()
    assert parse_qs(req.content.decode())["redirect_uri"] == [REDIRECT]
    # 团队设置里显示绑定的公司账号；第二次登录直接进
    assert {s["name"]: s["sso_subject"] for s in client.get("/api/staff").json()}["易永杰"] == "yiyongjie"
    assert _sso_login(op)[1].headers["location"] == "/"


def test_unbound_account_waits_for_admin(client, op):
    sid = _add(client, "张珊", "zhangshan_bi")  # 账号、姓名都对不上，不自动认
    op.sub, op.fullname = "zhangsan", "张三"
    c, r = _sso_login(op)
    assert _error(r) == {"sso_error": "unbound", "account": "zhangsan"}
    assert c.get("/api/auth/me").status_code == 401

    rows = client.get("/api/sso/accounts").json()
    assert len(rows) == 1
    row = rows[0]
    assert row["subject"] == "zhangsan" and row["fullname"] == "张三" and row["email"] == "zhangsan@corp.netease.com"
    assert row["staff_id"] is None and row["suggested_staff_id"] is None

    r = client.put("/api/sso/accounts/zhangsan", json={"staff_id": sid})
    assert r.status_code == 200 and r.json()["staff_name"] == "张珊"
    c, r = _sso_login(op)
    assert r.headers["location"] == "/" and c.get("/api/auth/me").json()["id"] == sid


def test_name_alone_is_enough(client, op):
    sid = _add(client, "易永杰", "yiyj")  # 工作台账号和公司账号不一样，姓名一样就认
    op.sub = "yiyongjie1"
    c, r = _sso_login(op)
    assert r.headers["location"] == "/" and c.get("/api/auth/me").json()["id"] == sid


def test_account_alone_is_enough(client, op):
    sid = _add(client, "小易", "yiyongjie")  # 姓名写法不一样，账号一样就认
    c, r = _sso_login(op)
    assert r.headers["location"] == "/" and c.get("/api/auth/me").json()["id"] == sid


def test_account_and_name_point_to_different_people(client, op):
    _add(client, "易永杰", "someone_else")
    _add(client, "别人", "yiyongjie")
    assert _error(_sso_login(op)[1])["sso_error"] == "unbound"


def test_member_already_bound_is_not_taken_again(client, op):
    sid = _add(client, "易永杰", "yiyj")
    assert _sso_login(op)[1].headers["location"] == "/"
    op.sub = "yiyongjie_other"  # 同名的另一个公司账号
    assert _error(_sso_login(op)[1])["sso_error"] == "unbound"
    assert {a["subject"]: a["staff_id"] for a in client.get("/api/sso/accounts").json()} == {
        "yiyongjie": sid, "yiyongjie_other": None}


def test_state_is_one_time_and_bound_to_browser(client, op):
    _add(client, "易永杰", "yiyongjie")
    c = TestClient(app)
    state = _start(c, op)
    # 别的浏览器拿着这个 state 回调不行
    r = TestClient(app).get("/api/auth/sso/callback", params={"code": "x", "state": state}, follow_redirects=False)
    assert _error(r)["sso_error"] == "expired"
    ok = c.get("/api/auth/sso/callback", params={"code": "x", "state": state}, follow_redirects=False)
    assert ok.headers["location"] == "/"
    # 同一个 state 再用一次不行
    c.cookies.set("wb_sso_state", state, path="/api/auth/sso")
    again = c.get("/api/auth/sso/callback", params={"code": "x", "state": state}, follow_redirects=False)
    assert _error(again)["sso_error"] == "expired"


@pytest.mark.parametrize("tamper", [
    {"secret": "wrong-secret-0123456789"},
    {"claims": {"aud": "other-app"}},
    {"claims": {"iss": "https://evil.example.com/connect"}},
    {"claims": {"nonce": "replayed"}},
    {"claims": {"exp": int(time.time()) - 10}},
    {"claims": {"at_hash": "not-the-hash"}},
    {"userinfo_sub": "someone-else"},
])
def test_rejects_bad_tokens(client, op, tamper):
    _add(client, "易永杰", "yiyongjie")
    op.secret = tamper.get("secret", SECRET)
    op.claims = tamper.get("claims", {})
    op.userinfo_sub = tamper.get("userinfo_sub")
    c, r = _sso_login(op)
    assert _error(r)["sso_error"] == "failed"
    assert c.get("/api/auth/me").status_code == 401


def test_userinfo_down_still_logs_in_bound_account(client, op):
    sid = _add(client, "易永杰", "yiyongjie")
    assert _sso_login(op)[1].headers["location"] == "/"  # 先自动绑上
    op.userinfo_status = 500
    c, r = _sso_login(op)
    assert r.headers["location"] == "/" and c.get("/api/auth/me").json()["id"] == sid


def test_denied_and_disabled(client, op):
    sid = _add(client, "易永杰", "yiyongjie")
    c = TestClient(app)
    _start(c, op)
    r = c.get("/api/auth/sso/callback", params={"error": "access_denied"}, follow_redirects=False)
    assert _error(r)["sso_error"] == "denied"

    client.put("/api/sso/accounts/yiyongjie", json={"staff_id": sid})
    client.patch(f"/api/staff/{sid}", json={"active": False})
    assert _error(_sso_login(op)[1])["sso_error"] == "disabled"


def test_login_button_points_at_registered_address(client, op, monkeypatch):
    monkeypatch.setattr(settings, "sso_redirect_uri", "http://localhost:5173/api/auth/sso/callback")
    state = client.get("/api/auth/state").json()
    assert state["sso_login_url"] == "http://localhost:5173/api/auth/sso/login" and state["sso_logout_url"] is None
    monkeypatch.setattr(settings, "sso_upstream_logout", True)
    assert client.get("/api/auth/state").json()["sso_logout_url"] == "https://login.netease.com/logout/"


def test_binding_rules(client, op):
    a = _add(client, "姜瑜", "jiangyu")
    b = _add(client, "宋奔", "songben")
    assert client.put("/api/sso/accounts/JiangYu", json={"staff_id": a}).json()["subject"] == "jiangyu"
    assert client.put("/api/sso/accounts/bad name", json={"staff_id": a}).status_code == 422
    # 已经绑给姜瑜的账号不能再绑给宋奔
    assert client.put("/api/sso/accounts/jiangyu", json={"staff_id": b}).status_code == 409
    # 给姜瑜换一个账号：旧账号变成没绑定
    client.put("/api/sso/accounts/wb.jiangyu", json={"staff_id": a})
    rows = {r["subject"]: r["staff_id"] for r in client.get("/api/sso/accounts").json()}
    assert rows == {"wb.jiangyu": a, "jiangyu": None}
    assert {s["name"]: s["sso_subject"] for s in client.get("/api/staff").json()}["姜瑜"] == "wb.jiangyu"
    # 绑着的不能直接忽略；解除后可以
    assert client.delete("/api/sso/accounts/wb.jiangyu").status_code == 409
    assert client.delete("/api/sso/accounts/jiangyu").status_code == 204
    assert [r["subject"] for r in client.get("/api/sso/accounts").json()] == ["wb.jiangyu"]


def test_unbinding_signs_that_member_out(client, op):
    sid = _add(client, "易永杰", "yiyongjie")
    c, _ = _sso_login(op)
    assert c.get("/api/auth/me").status_code == 200
    assert client.put("/api/sso/accounts/yiyongjie", json={"staff_id": None}).json()["staff_id"] is None
    assert c.get("/api/auth/me").status_code == 401  # 可能之前绑错了人，已有的登录作废
    assert client.get("/api/auth/me").status_code == 200  # 操作的管理员自己不受影响
    assert sid


def test_support_cannot_manage_bindings(client, op):
    _add(client, "姜瑜", "jiangyu")
    op.sub, op.fullname = "jiangyu", "姜瑜"
    c, r = _sso_login(op)
    assert r.headers["location"] == "/" and c.get("/api/auth/me").json()["role"] == "support"
    assert c.get("/api/sso/accounts").status_code == 403
    assert c.put("/api/sso/accounts/jiangyu", json={"staff_id": None}).status_code == 403


def test_validate_rejects_other_algorithms(op):
    now = time.time()
    token = make_token({"iss": settings.sso_issuer, "aud": CLIENT_ID, "sub": "a", "iat": now, "exp": now + 60,
                        "nonce": "n"}, alg="none")
    with pytest.raises(sso.SsoError):
        sso.validate_id_token(token, "n", now)
    good = make_token({"iss": settings.sso_issuer, "aud": [CLIENT_ID], "azp": CLIENT_ID, "sub": "a", "iat": now,
                       "exp": now + 60, "nonce": "n"})
    assert sso.validate_id_token(good, "n", now)["sub"] == "a"
    # 发起登录之前签发的 token（被拿来重放）不认
    with pytest.raises(sso.SsoError):
        sso.validate_id_token(good, "n", now + 3600)


def test_admin_creates_member_for_new_colleague(client, op):
    op.sub, op.fullname = "lintao09", "林涛"
    assert _error(_sso_login(op)[1])["sso_error"] == "unbound"
    r = client.post("/api/sso/accounts/lintao09/staff")
    assert r.status_code == 201 and r.json()["staff_name"] == "林涛"
    staff = {s["name"]: s for s in client.get("/api/staff").json()}["林涛"]
    assert staff["role"] == "support" and staff["team"] is None and staff["has_password"] is False
    assert staff["username"] == "lintao09" and staff["sso_subject"] == "lintao09"
    c, r = _sso_login(op)
    assert r.headers["location"] == "/" and c.get("/api/auth/me").json()["id"] == staff["id"]
    assert client.post("/api/sso/accounts/lintao09/staff").status_code == 409  # 已经绑上了


def test_create_member_refuses_duplicate_name(client, op):
    _add(client, "林涛", "lintao_old")
    op.sub, op.fullname = "lintao09", "林涛"
    assert _sso_login(op)[1].headers["location"] == "/"  # 姓名一样直接认了
    op.sub = "lintao10"
    _sso_login(op)
    r = client.post("/api/sso/accounts/lintao10/staff")
    assert r.status_code == 409 and "林涛" in r.json()["detail"]


def test_only_admin_creates_member(client, op):
    op.sub, op.fullname = "lintao09", "林涛"
    _sso_login(op)
    assert TestClient(app).post("/api/sso/accounts/lintao09/staff").status_code == 401


# ---------- 只留网易账号登录 ----------


def test_password_login_closed_once_sso_is_configured(client, op):
    """配好单点登录后：登录页只有网易账号登录，账号密码登录、改密码、设密码的接口都关掉。"""
    state = client.get("/api/auth/state").json()
    assert state["sso_enabled"] is True and state["password_login"] is False
    # conftest 里的管理员李四是用密码建的，密码对也登录不了，也不透露账号存不存在
    for body in ({"username": "lisi", "password": "password123"}, {"username": "nobody", "password": "x"}):
        r = TestClient(app).post("/api/auth/login", json=body)
        assert r.status_code == 403 and r.json()["detail"] == "工作台只能用网易账号登录"
    assert client.put("/api/auth/me/password", json={"old_password": "password123",
                                                     "new_password": "another-123"}).status_code == 403
    # 管理员加成员不用设密码；硬要设也不行
    r = client.post("/api/staff", json={"name": "宋奔", "username": "songben", "password": "secret-123"})
    assert r.status_code == 422 and "不用设密码" in r.json()["detail"]
    sid = _add(client, "宋奔", "songben")
    staff = {s["name"]: s for s in client.get("/api/staff").json()}["宋奔"]
    assert staff["has_password"] is False
    assert client.patch(f"/api/staff/{sid}", json={"password": "secret-123"}).status_code == 422
    assert client.patch(f"/api/staff/{sid}", json={"name": "宋奔奔"}).status_code == 200
    # 第一次用网易账号登录就按账号自动绑上
    op.sub, op.fullname = "songben", "宋奔"
    c, r = _sso_login(op)
    assert r.headers["location"] == "/" and c.get("/api/auth/me").json()["id"] == sid
    # 已经登录着的人不受影响（Cookie 照常用）
    assert client.get("/api/auth/me").json()["username"] == "lisi"


def test_emergency_switch_brings_password_login_back(client, op, monkeypatch):
    """公司登录出故障时，服务器上打开 PASSWORD_LOGIN_ENABLED，账号密码登录、设密码都回来。"""
    monkeypatch.setattr(settings, "password_login_enabled", True)
    assert client.get("/api/auth/state").json()["password_login"] is True
    assert TestClient(app).post("/api/auth/login", json={"username": "lisi", "password": "password123"}).status_code == 200
    r = client.post("/api/staff", json={"name": "宋奔", "username": "songben", "password": "secret-123"})
    assert r.status_code == 201 and r.json()["has_password"] is True
    # 应急时加成员也可以不设密码（之后用网易账号登录）
    assert client.post("/api/staff", json={"name": "姜瑜", "username": "jiangyu"}).status_code == 201


def test_password_still_needed_without_sso(client):
    """没配单点登录（本机开发、新装）时照旧用账号密码，加成员必须设初始密码。"""
    assert client.get("/api/auth/state").json()["password_login"] is True
    r = client.post("/api/staff", json={"name": "宋奔", "username": "songben"})
    assert r.status_code == 422 and "初始密码" in r.json()["detail"]
    assert client.post("/api/staff", json={"name": "宋奔", "username": "songben", "password": "short"}).status_code == 422
    assert client.post("/api/staff", json={"name": "宋奔", "username": "songben",
                                            "password": "secret-123"}).status_code == 201
    assert TestClient(app).post("/api/auth/login", json={"username": "songben",
                                                         "password": "secret-123"}).status_code == 200


def test_set_password_command_for_emergencies(client, op, monkeypatch, capsys):
    """应急命令：按工作台账号或姓名给成员设随机临时密码，打开应急开关后能用它登录。"""
    from app import set_password

    _add(client, "宋奔", "songben")
    assert set_password.main(["宋奔"]) == 0
    out = capsys.readouterr().out
    password = out.split("临时密码：")[1].split()[0]
    assert len(password) == set_password.LENGTH and "PASSWORD_LOGIN_ENABLED=true" in out  # 开关没开时提醒
    login = {"username": "songben", "password": password}
    assert TestClient(app).post("/api/auth/login", json=login).status_code == 403
    monkeypatch.setattr(settings, "password_login_enabled", True)
    assert TestClient(app).post("/api/auth/login", json=login).status_code == 200
    assert set_password.main(["SongBen"]) == 0 and "PASSWORD_LOGIN_ENABLED" not in capsys.readouterr().out
    assert TestClient(app).post("/api/auth/login", json=login).status_code == 401  # 换了新密码，旧的作废
    assert set_password.main(["没有这个人"]) == 1
    assert set_password.main([]) == 2


def test_login_fills_blank_email_from_company_account(client, op):
    """团队设置里邮箱空着：用网易账号登录后补上账号带的邮箱（外包是 mesg 域）；填过的不动。"""
    sid = _add(client, "唐已杰", "wb.tangyijie")
    op.sub, op.fullname, op.email = "wb.tangyijie", "唐已杰", "wb.tangyijie@mesg.corp.netease.com"
    _sso_login(op)
    emails = {s["name"]: s["email"] for s in client.get("/api/staff").json()}
    assert emails["唐已杰"] == "wb.tangyijie@mesg.corp.netease.com"
    # 管理员改过的邮箱，再登录也不覆盖
    client.patch(f"/api/staff/{sid}", json={"email": "tang@vendor-example.com"})
    _sso_login(op)
    assert {s["name"]: s["email"] for s in client.get("/api/staff").json()}["唐已杰"] == "tang@vendor-example.com"


def test_bind_and_startup_backfill_fill_blank_email(client, op):
    from app import db
    from app.api import sso as sso_api
    from app.models import SsoAccount, Staff
    a = _add(client, "姜瑜", "jiangyu")
    b = _add(client, "宋奔", "songben")
    with db.SessionLocal() as session:
        session.add(SsoAccount(subject="wb.jiangyu", email="wb.jiangyu@mesg.corp.netease.com"))
        session.add(SsoAccount(subject="songben01", email="songben01@corp.netease.com"))
        session.commit()
    # 管理员绑定时补上
    client.put("/api/sso/accounts/wb.jiangyu", json={"staff_id": a})
    assert {s["name"]: s["email"] for s in client.get("/api/staff").json()}["姜瑜"] == "wb.jiangyu@mesg.corp.netease.com"
    # 早先绑好、邮箱还空着的：启动时补
    with db.SessionLocal() as session:
        session.get(SsoAccount, "songben01").staff_id = uuid.UUID(b)
        session.commit()
        assert sso_api.backfill_emails(session) == 1
        assert session.get(Staff, uuid.UUID(b)).email == "songben01@corp.netease.com"
        assert sso_api.backfill_emails(session) == 0
