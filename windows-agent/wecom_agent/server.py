"""和工作台后端通信（只用标准库）。"""

import base64
import json
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from wecom_agent import VERSION
from wecom_agent.config import ServerConfig
from wecom_agent.mention import Mention

# 告诉工作台这个版本会做的事：mentions = 能在企业微信里真正 @ 人（旧版本只会把「@名字」当普通文字发）；
# recall = 能把已发出的消息在企业微信里撤回（旧版本领不到撤回任务）；
# quote = 能在企业微信里右键「引用」群消息再回复（旧版本领到的引用回复，工作台会改成在开头写明引用的话）；
# scan = 企业微信要扫码时会把画面传给工作台，会照做工作台上的「刷新二维码」「打开企业微信」、点截图上的按钮
FEATURES = ["mentions", "recall", "quote", "single_chat", "scan"]


class ServerError(Exception):
    """网络不通或服务端出错，稍后重试即可。"""


class ServerRejected(Exception):
    """服务端明确拒绝（口令错误、任务冲突等），重试也没用。"""


@dataclass
class Attachment:
    id: str
    filename: str
    size: int | None = None  # 多少字节：撤回文件时用来分清同名的


@dataclass
class Quote:
    """文字要引用的群消息。"""

    sender_name: str
    msg_type: str  # text / image / file / video / other
    content: str  # 文字消息的原话（用来在聊天里认出是哪条）
    prefix: str  # 引用不上时加在回复开头的几行
    filename: str | None = None  # 文件消息的文件名
    attachment: Attachment | None = None  # 图片消息的图片（下载下来比对画面）
    from_self: bool = False  # 引用的是这个号自己发的（在聊天右边）
    image: Path | None = None  # 图片下载到本机的位置
    sent_at: str | None = None  # 原消息什么时候发的（ISO，带时区）：往上找时看到更早的时间分隔线就不再翻
    size: int | None = None  # 文件消息的文件多少字节（旧版工作台没有）


@dataclass
class Task:
    id: str
    group_name: str
    content: str
    attachments: list[Attachment] = field(default_factory=list)
    mentions: list[Mention] = field(default_factory=list)  # 文字里要真正 @ 的人，按出现的先后
    # send：把这条发到群里；recall：把之前发出的这条撤回（内容、图片文件和发送时一样）
    kind: str = "send"
    sent_at: str | None = None  # recall：当初发出的时间（ISO 格式）
    deadline: str | None = None  # recall：企业微信最晚能撤回到什么时候（ISO 格式，工作台估的，可能为空）
    quote: Quote | None = None  # send：文字要引用的群消息
    chat_type: str = "group"
    # 工作台记的这个群最近几条文字消息（新的在前）：这个号给群设了备注、搜群名只搜到显示成备注的群时，点开核对用
    recent: list[str] = field(default_factory=list)
    # 单聊：这个好友在企业微信里还可能显示成的名字（真机 12-16：备注「飞」、备注企业「通用技术集团」的微信好友，
    # 搜索结果和会话列表里显示成「飞-通用技术集团@微信」）
    shown_as: list[str] = field(default_factory=list)
    # recall：这条是引用别人的回复时，企业微信自动加在最前面的「@名字」里的名字（可能的几种，不带 @）
    auto_at: list[str] = field(default_factory=list)


def _quote(q: dict | None) -> Quote | None:
    if not q:
        return None
    att = q.get("attachment")
    return Quote(sender_name=q.get("sender_name") or "", msg_type=q.get("msg_type") or "text",
                 content=q.get("content") or "", prefix=q.get("prefix") or "", filename=q.get("filename"), size=q.get("size"),
                 attachment=Attachment(att["id"], att["filename"]) if att else None, from_self=bool(q.get("from_self")),
                 sent_at=q.get("sent_at"))


class Server:
    def __init__(self, cfg: ServerConfig, timeout: float = 15, ep_enabled: bool = False):
        self.cfg, self.timeout = cfg, timeout
        self.features = FEATURES + (["ep"] if ep_enabled else [])

    def _post(self, path: str, body: dict, timeout: float | None = None) -> dict:
        raw = self._request(path, json.dumps(body, ensure_ascii=False).encode("utf-8"), timeout)
        return json.loads(raw.decode("utf-8") or "{}")

    def _request(self, path: str, data: bytes | None = None, timeout: float | None = None) -> bytes:
        req = urllib.request.Request(
            f"{self.cfg.url}{path}",
            data=data,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.cfg.token}"},
            method="POST" if data is not None else "GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            try:
                detail = json.loads(exc.read().decode("utf-8")).get("detail", "")
            except Exception:  # noqa: BLE001
                detail = ""
            if exc.code in (401, 403, 404, 409, 422):
                raise ServerRejected(f"{exc.code} {detail}") from exc
            raise ServerError(f"{exc.code} {detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ServerError(f"连不上工作台 {self.cfg.url}：{exc}") from exc

    def heartbeat(self, ready: bool, detail: str) -> list[dict]:
        """报一下现在能不能发；返回管理员在工作台点了、要这里照做的事（「刷新二维码」等，旧版工作台没有）。"""
        data = self._post("/api/agent/heartbeat",
                          {"agent_id": self.cfg.agent_id, "wecom_ready": ready, "detail": detail[:1000], "version": VERSION})
        commands = data.get("commands") if isinstance(data, dict) else None
        return [c for c in commands if isinstance(c, dict)] if isinstance(commands, list) else []

    def scan(self, kind: str, note: str, image: bytes | None, width: int, height: int, qr: tuple | None, seq: int,
             expires_in: int | None = None) -> None:
        """把企业微信要扫码的画面传给工作台（kind=none：不用扫了，让工作台清掉）。画面是 PNG，只传不存。"""
        body = {"agent_id": self.cfg.agent_id, "kind": kind, "note": note[:300], "seq": seq,
                "image": base64.b64encode(image).decode("ascii") if image else None,
                "width": width, "height": height, "qr": list(qr) if qr else None, "expires_in": expires_in}
        self._post("/api/agent/scan", body, timeout=self.timeout + 15)

    def claim(self, wait: float = 0, *, recall_only: bool = False) -> tuple[Task | None, float]:
        """领取下一条任务。wait > 0 时请工作台最多留着这次请求 wait 秒：一有任务马上返回。"""
        path = "/api/agent/claim-recall" if recall_only else "/api/agent/claim"
        data = self._post(path, {"agent_id": self.cfg.agent_id, "wait": wait, "features": self.features},
                          timeout=(1 if recall_only else self.timeout) + wait)
        if recall_only and data.get("task") is not None:
            raise ServerRejected("仅领撤回时收到普通任务，已停止本次处理")
        t, kind = data.get("task"), "send"
        if not t and data.get("recall"):
            t, kind = data["recall"], "recall"
        task = Task(id=t["id"], group_name=t["group_name"], content=t.get("content") or "",
                    attachments=[Attachment(a["id"], a["filename"], a.get("size")) for a in t.get("attachments") or []],
                    mentions=[Mention(m["name"], m.get("kind") or "", m.get("user_id") or "",
                                      [a for a in m.get("aliases") or [] if isinstance(a, str) and a.strip()])
                              for m in t.get("mentions") or [] if m.get("name")],
                    kind=kind, sent_at=t.get("sent_at"), deadline=t.get("deadline"),
                    quote=_quote(t.get("quote")), chat_type=t.get("chat_type") or "group",
                    recent=[r for r in t.get("recent") or [] if isinstance(r, str) and r.strip()][:20],
                    shown_as=[n for n in t.get("shown_as") or [] if isinstance(n, str) and n.strip()][:5],
                    auto_at=[n for n in t.get("auto_at") or [] if isinstance(n, str) and n.strip()][:5]) if t else None
        return task, float(data.get("retry_after") or 0)

    def report(self, task_id: str, ok: bool, error: str | None, warning: str | None = None,
               nothing_sent: bool = False, reason: str | None = None, quote_mode: str | None = None) -> None:
        """nothing_sent：失败且确定什么都没发出，工作台可以换别的号再发。reason：失败的种类（如 group_not_found）。
        quote_mode：引用回复实际怎么发的（native 点了「引用」/ text 在开头写明引用的话）。"""
        body = {"agent_id": self.cfg.agent_id, "ok": ok, "error": (error or "")[:2000] or None,
                "warning": (warning or "")[:2000] or None, "nothing_sent": bool(nothing_sent and not ok),
                "reason": reason if not ok else None}
        if quote_mode and ok:
            body["quote_mode"] = quote_mode
        self._post(f"/api/agent/tasks/{task_id}/result", body)

    def report_recall(self, task_id: str, ok: bool, error: str | None, recalled: list[str] | None = None,
                      reason: str | None = None) -> None:
        """撤回的结果。ok：全部撤回了；recalled：撤回了的部分（如「文字」「图片「a.png」」）；
        reason：没撤回的种类（expired 超过了企业微信的撤回时间，not_found 在聊天里没找到这条，group_not_found 搜不到群）。"""
        self._post(f"/api/agent/tasks/{task_id}/recall-result",
                   {"agent_id": self.cfg.agent_id, "ok": ok, "error": (error or "")[:2000] or None,
                    "recalled": list(recalled or []), "reason": reason if not ok else None})

    def download(self, att: Attachment, folder: Path) -> Path:
        """下载要发出的图片、文件，按原文件名保存（企业微信里显示的就是这个名字）。"""
        name = Path(att.filename.replace("\\", "/")).name or att.id
        path = folder / att.id / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self._request(f"/api/agent/attachments/{att.id}"))
        return path

    def ep_claim(self, wait: float = 20) -> dict | None:
        return self._post('/api/agent/ep/claim', {'agent_id': self.cfg.agent_id, 'wait': wait}, timeout=self.timeout + wait).get('job')

    def ep_file(self, job_id: str, index: int) -> bytes:
        from urllib.parse import quote
        return self._request(f'/api/agent/ep/jobs/{job_id}/files/{index}?agent_id={quote(self.cfg.agent_id, safe="")}')

    def ep_result(self, job_id: str, result: dict) -> None:
        self._post(f'/api/agent/ep/jobs/{job_id}/result', {'agent_id': self.cfg.agent_id, **result})
