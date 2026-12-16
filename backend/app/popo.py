"""泡泡机器人「智能客服运营」：工单提给研发后，给研发私聊发一张工单卡片。

走泡泡开放平台（先用 appKey、appSecret 换令牌，再调发消息接口）。凭据只从服务器上的文件读，不进日志、接口和数据库。
"""
import base64
import json
import logging
import re
import threading
import time
import uuid

import httpx

from app.config import settings

log = logging.getLogger(__name__)
EMAIL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")


class PopoError(Exception):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


class PopoUnreachable(PopoError):
    """请求没发出去或没收到回应：不知道对方收没收到，不能重试。"""


def ready() -> bool:
    return bool(settings.popo_robot_file)


def normalize(value: str) -> str:
    """研发的泡泡账号就是公司邮箱；只写了邮箱前缀时补上公司域名。"""
    v = value.strip().lower()
    if v and "@" not in v:
        v = f"{v}@{settings.popo_email_domain}"
    if not EMAIL.fullmatch(v):
        raise ValueError("研发的泡泡账号要写公司邮箱，如 zhangsan@corp.netease.com")
    return v


_lock = threading.Lock()
_token: tuple[str, float] | None = None


def _post(endpoint: str, body: dict, token: str | None = None) -> dict:
    headers = {"Open-Access-Token": token} if token else {}
    try:
        r = httpx.post(settings.popo_base_url.rstrip("/") + endpoint, json=body, headers=headers, timeout=15)
    except httpx.HTTPError as exc:
        raise PopoUnreachable(f"连不上泡泡开放平台（{type(exc).__name__}）") from None
    try:
        data = r.json()
    except ValueError:
        data = None
    if r.status_code != 200 or not isinstance(data, dict) or data.get("errcode") != 0:
        code = data.get("errcode") if isinstance(data, dict) else None
        msg = str(data.get("errmsg") or "")[:120] if isinstance(data, dict) else ""
        raise PopoError(f"泡泡返回错误（HTTP {r.status_code}，errcode={code}）{msg}", code=code)
    return data.get("data") or {}


def _claims(token: str) -> dict:
    try:
        part = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except (IndexError, ValueError):
        return {}


def _access_token(fresh: bool = False) -> str:
    global _token
    with _lock:
        if _token and not fresh and _token[1] > time.time():
            return _token[0]
        try:
            with open(settings.popo_robot_file, encoding="utf-8") as f:
                robot = json.load(f)
        except (OSError, ValueError):
            raise PopoError("读不到泡泡机器人凭据") from None
        data = _post("/token", {"appKey": robot.get("appKey"), "appSecret": robot.get("appSecret")})
        value = data.get("accessToken")
        if not isinstance(value, str):
            raise PopoError("泡泡机器人令牌无效")
        claims = _claims(value)
        if settings.popo_robot_app_id and str(claims.get("appId")) != settings.popo_robot_app_id:
            raise PopoError("泡泡机器人身份不匹配，检查凭据文件")
        exp = claims.get("exp")
        until = (exp - 120) if isinstance(exp, (int, float)) else time.time() + 1800
        _token = (value, min(until, time.time() + 3600))
        return value


def _message(title: str, body: str, footer: str, plain: str, last: str, url: str = "",
             link_text: str = "", prefix: str = "ticket") -> tuple[str, dict]:
    options = {"enableForward": True, "lastMessage": last[:60], "compatibleMessage": plain[:3000]}
    if settings.popo_ticket_card_template:
        # 工单专用模板：底部「打开 EP 工单」按钮用系统浏览器打开 url；url 为空时模板不显示按钮
        return "card", {
            "templateUuid": settings.popo_ticket_card_template,
            "instanceUuid": f"{prefix}-{uuid.uuid4().hex[:20]}",
            "publicVariableMap": {"title": title[:120], "body": body[:3000], "result": footer[:200],
                                  "url": url if url.startswith("https://") else "", "linkText": link_text[:40]},
            "options": options,
        }
    if not settings.popo_card_template:
        return "text", {"content": plain[:3000]}
    return "card", {
        "templateUuid": settings.popo_card_template,
        "instanceUuid": f"{prefix}-{uuid.uuid4().hex[:20]}",
        # 模板里 state 不是 open 时不显示按钮，result 显示在卡片底部
        "publicVariableMap": {"title": title[:120], "body": body[:3000], "source": "", "options": [],
                              "cardNumber": "", "state": "closed", "result": footer[:200]},
        "options": options,
    }


def send(receiver: str, *, title: str, body: str, footer: str, plain: str, last: str, url: str = "",
         link_text: str = "", prefix: str = "ticket") -> str | None:
    """发一张卡片（没配模板就发文字），返回泡泡消息编号。失败抛 PopoError。prefix 只用来区分卡片实例编号（工单、告警）。"""
    if not ready():
        raise PopoError("还没配置泡泡机器人")
    msg_type, message = _message(title, body, footer, plain, last, url, link_text, prefix)
    payload = {"receiver": receiver, "msgType": msg_type, "message": message}
    token = _access_token()
    try:
        data = _post("/im/send-msg", payload, token)
    except PopoUnreachable:
        raise
    except PopoError:
        # 令牌可能提前失效：换一次新令牌再试（接口明确返回错误才重试；网络异常不重试，免得发两遍）
        data = _post("/im/send-msg", payload, _access_token(fresh=True))
    msg_id = (data.get("msgInfo") or {}).get(receiver)
    log.info("泡泡已发给 %s（%s）", receiver, msg_type)
    return msg_id


def send_text(receiver: str, content: str) -> str | None:
    """发一条纯文字：receiver 是邮箱（私聊）或群号（发到群里，机器人要在群里）。返回泡泡消息编号，失败抛 PopoError。"""
    if not ready():
        raise PopoError("还没配置泡泡机器人")
    payload = {"receiver": receiver, "msgType": "text", "message": {"content": content[:3000]}}
    try:
        data = _post("/im/send-msg", payload, _access_token())
    except PopoUnreachable:
        raise
    except PopoError:
        data = _post("/im/send-msg", payload, _access_token(fresh=True))
    return (data.get("msgInfo") or {}).get(receiver)
