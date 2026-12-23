"""泡泡群里同事 @ 机器人「技术支持小易」报的 bug 和建议；指定的几个人私聊它说的也收。

泡泡把群里 @ 机器人的消息（事件 IM_CHAT_TO_ROBOT_AT_MSG）加密推到 /popo/autoloop-callback。这里验签、解密，
是 settings.popo_feedback_groups 里的群就记一条 PopoFeedback，马上用机器人在群里回一句「收到」；
AI 看出是来问进度的（「XX 修好了吗」），就按处理记录回状态（待处理、在修、已上线带时间、不做带原因），不回「收到」；
对不上是哪一条的，不算处理完，留着给 Claude 看。
Claude 定时来看，判断修不修，修完用 `reply` 在群里回结果、`mark` 记状态。事件照旧转给中转（私聊那套不变）。
settings.popo_feedback_people 里的人私聊机器人（用户 12-23 定，先只有一位开发）：一样记下、私聊回「收到」和结果，
不再转给中转；10 分钟内接着说的并成一条，只回一次「收到」。私聊里只是问某个客户的版本、最近变更、负责人的，
当场查了直接回（app/popo_lookup.py），不等 Claude 来看；没对上是哪家的留着，对方补了名字接着查。

在后端容器里用（Claude 经 Remote Control 调）：
    python -m app.popo_feedback list [--all]        待处理的（--all 含已处理），一行一条 JSON
    python -m app.popo_feedback show 12             一条的详情（事件字段名，图片只给个数）
    python -m app.popo_feedback images 12 /tmp/fb   把这条的图片下到目录里，只打印文件名
    python -m app.popo_feedback reply 12 已修好…    机器人在这条所在的群里回一句；私聊来的就私聊回
    python -m app.popo_feedback mark 12 done --kind bug --note "PR #170" --outcome "导出按钮已修好"
    python -m app.popo_feedback add --sender a@corp.netease.com --name 张三 --text …   补记没 @ 机器人、在群里报的
图片地址不带令牌就能下，所以不进日志、不在命令行里打印。
"""
import argparse
import base64
import hashlib
import hmac
import html
import json
import logging
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from typing import Literal

from cryptography.hazmat.primitives import padding
from pydantic import BaseModel, Field
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from sqlalchemy import func, or_, select

from app import db, popo
from app.config import settings
from app.models import PopoFeedback, Staff

log = logging.getLogger(__name__)
GROUP_AT = "IM_CHAT_TO_ROBOT_AT_MSG"
PRIVATE = "IM_P2P_TO_ROBOT_MSG"
SAME_TALK = timedelta(minutes=10)  # 私聊里这么久以内接着说的，并进上一条（先发文字、再补截图）
SIGNATURE_WINDOW = 600  # 秒，同中转
BEIJING = ZoneInfo("Asia/Shanghai")
IMG = re.compile(r"\[img\]([\s\S]*?)\[/img\]", re.I)
STATUSES = ("new", "doing", "done", "skip")
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="popo-feedback")


def _later(fn, *args) -> None:
    """回「收到」放后台单独一个线程，不排在 AI 建议后面、也不拖慢给泡泡的回执。测试里换成同步。"""
    _executor.submit(fn, *args)


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as f:
        return f.read().strip()


def enabled() -> bool:
    return bool(settings.popo_event_token_file and settings.popo_event_aes_file)


def groups() -> set[str]:
    return {g.strip() for g in settings.popo_feedback_groups.split(",") if g.strip()}


def people() -> set[str]:
    return {p.strip().lower() for p in settings.popo_feedback_people.split(",") if p.strip()}


def private(event) -> bool:
    """名单里的人私聊机器人的消息：归反馈，不归中转。"""
    data = event.get("eventData") if isinstance(event, dict) else None
    return (isinstance(data, dict) and event.get("eventType") == PRIVATE
            and str(data.get("from") or "").strip().lower() in people())


# ---- 验签、加解密：同中转 relay.cjs（AES-128-CBC，key 取 aesKey 前 16 位、iv 取后 16 位，PKCS7，Base64） ----

def verified(query: dict, token: str, now: float | None = None) -> bool:
    sig, ts, nonce = query.get("signature"), query.get("timestamp"), query.get("nonce")
    if not sig or not ts or not nonce:
        return False
    try:
        seconds = float(ts)
    except ValueError:
        return False
    seconds = seconds / 1000 if seconds > 1e12 else seconds
    if abs((now or time.time()) - seconds) > SIGNATURE_WINDOW:
        return False
    expect = hashlib.sha256("".join(sorted([token, str(ts), str(nonce)])).encode()).hexdigest()
    return hmac.compare_digest(expect, str(sig).lower())


def verified_by(query: dict, token_path: str) -> bool:
    try:
        return verified(query, _read(token_path))
    except OSError:
        return False


def _cipher(aes_key: str) -> Cipher:
    if len(aes_key) != 32:
        raise ValueError("aesKey 长度应为 32")
    return Cipher(algorithms.AES(aes_key[:16].encode()), modes.CBC(aes_key[16:32].encode()))


def encrypt(text: str, aes_key: str) -> str:
    padder = padding.PKCS7(128).padder()
    data = padder.update(text.encode()) + padder.finalize()
    enc = _cipher(aes_key).encryptor()
    return base64.b64encode(enc.update(data) + enc.finalize()).decode()


def decrypt(b64: str, aes_key: str) -> str:
    dec = _cipher(aes_key).decryptor()
    data = dec.update(base64.b64decode(b64)) + dec.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    return (unpadder.update(data) + unpadder.finalize()).decode()


def ack_body() -> bytes:
    """回给泡泡的「收到」回执：{"success": 加密的 "success"}。"""
    return json.dumps({"success": encrypt("success", _read(settings.popo_event_aes_file))}).encode()


# ---- 收事件 ----

def decode_event(query: dict, body: bytes | None, token_path: str, aes_path: str):
    """两种入口共用验签与解密；失败不暴露原始内容。"""
    if not token_path or not aes_path or not body:
        return None
    try:
        encrypted = json.loads(body).get("encrypt")
        if not isinstance(encrypted, str) or not verified(query, _read(token_path)):
            return None
        event = json.loads(decrypt(encrypted, _read(aes_path)))
        return (event,)
    except Exception as exc:
        log.warning("泡泡事件解不开：%s", type(exc).__name__)
        return None


def receive(query: dict, body: bytes | None) -> bool | Literal["private"]:
    """旧入口验签一次，反馈仍按原行为处理，渠道另行异步入库。没验过签返回 False；
    是名单里的人私聊机器人的返回 "private"：归反馈，不用再转给中转。"""
    decoded = decode_event(query, body, settings.popo_event_token_file, settings.popo_event_aes_file)
    if decoded is None:
        return False
    event = decoded[0]
    try:
        record(event)
    except Exception:
        log.exception("泡泡群反馈没记下")
    if settings.popo_channel_enabled and isinstance(event, dict):
        try:
            from app.channels.popo import dispatch
            dispatch.from_robot(event)
        except Exception as exc:
            log.warning("泡泡渠道分流失败 error=%s", type(exc).__name__)
    return "private" if private(event) else True


def _group_of(data: dict) -> str:
    for key in ("sessionId", "session_id", "groupId", "group_id", "chatId", "teamId", "to"):
        value = str(data.get(key) or "").strip()
        if value.isdigit():
            return value
    return ""


def clean(notify: str, start: int = 0) -> tuple[str, list[str]]:
    """泡泡正文是 HTML：<br /> 换行、去标签、反转义；[img]地址[/img] 摘出来，正文里换成 [图片1]（前面已有 start 张就接着编）。"""
    images: list[str] = []

    def keep(m: re.Match) -> str:
        images.append(html.unescape(m.group(1).strip()))
        return f"[图片{start + len(images)}]"

    text = IMG.sub(keep, notify or "")
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text).strip(), images


def _content(data: dict, start: int = 0) -> tuple[str, list[str]]:
    """一条消息的正文和图片。文件、视频、合并转发的聊天记录（私聊里会有）写法同泡泡渠道。"""
    text, images = clean(str(data.get("notify") or data.get("content") or ""), start)
    if _int(data.get("msgType")) in (142, 161, 171):
        from app.channels.popo.events import content_of
        text = content_of(data)[1]
    return text, images


def _name_of(session, data: dict, email: str) -> str:
    for key in ("fromName", "senderName", "nickName", "nickname", "name"):
        value = str(data.get(key) or "").strip()
        if value:
            return value[:64]
    if email:
        staff = session.scalars(select(Staff).where(func.lower(Staff.email) == email.lower())).first()
        if staff:
            return staff.name
    return email.split("@")[0][:64]


def record(event: dict) -> PopoFeedback | None:
    """群里 @ 机器人的消息：是收反馈的群（或认不出群号，先记下以免漏）就存一条；收反馈的群里的回一句「收到」。
    名单里的人私聊机器人的也存一条，私聊回「收到」。"""
    kind = str(event.get("eventType") or "")
    data = event.get("eventData") or {}
    # 只有群里 @ 机器人的、名单里的人私聊的消息算反馈；别人的私聊、撤回、编辑等事件（认不出群号）不能当反馈记下
    direct = private(event)
    if not direct and (kind != GROUP_AT or not isinstance(data, dict)):
        return None
    group = "" if direct else _group_of(data)
    wanted = groups()
    if not direct and (not wanted or (group and group not in wanted)):
        return None
    msg_id = str(data.get("uuid") or data.get("msgId") or data.get("messageId") or "")
    if not msg_id:
        msg_id = "h" + hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:40]
    text, images = _content(data)
    email = str(data.get("from") or "").strip()
    with db.SessionLocal() as session:
        if session.scalar(select(PopoFeedback.id).where(PopoFeedback.msg_id == msg_id)):
            return None  # 泡泡重推的同一条
        if direct and (last := _same_talk(session, email)):
            _append(last, event, msg_id)
            session.commit()
            log.info("泡泡私聊反馈并进 #%s", last.id)
            _later(follow, last.id)
            return last
        fb = PopoFeedback(msg_id=msg_id, event_type=kind[:64], group_id=group, sender=email[:128],
                          sender_name=_name_of(session, data, email), text=text, images=images or None,
                          raw={k: v for k, v in event.items() if k != "meta"}, msg_type=_int(data.get("msgType")))
        session.add(fb)
        session.commit()
        session.refresh(fb)
    log.info("泡泡群反馈 #%s 已记下（%s，%s 张图）", fb.id, "私聊" if direct else f"群 {group or '认不出'}", len(images))
    if receiver(fb) and settings.popo_feedback_ack.strip():
        _later(respond, fb.id)
    return fb


def _same_talk(session, email: str) -> PopoFeedback | None:
    """这个人刚私聊说过、还没开始处理的那一条：接着说的并进去。"""
    return session.scalars(select(PopoFeedback).where(
        PopoFeedback.event_type == PRIVATE, func.lower(PopoFeedback.sender) == email.lower(), PopoFeedback.status == "new",
        PopoFeedback.received_at >= datetime.now(timezone.utc) - SAME_TALK)
        .order_by(PopoFeedback.id.desc()).limit(1)).first()


def _append(fb: PopoFeedback, event: dict, msg_id: str) -> None:
    raw = fb.raw or {}
    more = raw.get("more") or []
    if any(m.get("id") == msg_id for m in more):
        return  # 泡泡重推的同一条
    text, images = _content(event["eventData"], len(fb.images or []))
    fb.text = f"{fb.text}\n{text}".strip()
    fb.images = [*(fb.images or []), *images] or None
    fb.raw = {**raw, "more": [*more, {"id": msg_id, "event": {k: v for k, v in event.items() if k != "meta"}}]}
    if fb.kind in ("other", "query", "lookup"):  # 先打了个招呼、问了句进度或版本，接着才说事
        fb.kind = fb.title = None


def receiver(fb: PopoFeedback) -> str:
    """回到哪里：群里报的回那个群，私聊来的私聊回本人；认不出群号的回不了，返回空。"""
    return fb.group_id or (fb.sender if fb.event_type == PRIVATE else "")


def _int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _say(session, fb: PopoFeedback, text: str) -> str | None:
    msg_id = popo.send_text(receiver(fb), text)
    fb.replies = [*(fb.replies or []), {"at": datetime.now(timezone.utc).isoformat(), "text": text, "msg_id": msg_id}]
    return msg_id


# ---- 回群：新反馈回「收到」，问进度的按记录回状态 ----

class FeedbackIntent(BaseModel):
    intent: Literal["feedback", "query", "lookup", "other"] = Field(
        description="feedback=报新问题、提建议、请帮忙查或答一件事、补充新情况；query=在问自己之前报过的问题处理得怎么样；"
                    "lookup=只是在查某个客户的版本、版本变更、负责人；other=打招呼、道谢等")
    refers_to: list[int] = Field(default_factory=list, description="intent 是 query 时，问的是候选里哪几条（编号）；看不出就空")
    title: str = Field(default="", description="intent 是 feedback 时，不超过 20 个字概括问题，如「导出 Excel 报错」")
    customers: list[str] = Field(default_factory=list, description="intent 是 lookup 时，要查的客户名，照消息里的写法，如「某某基金」")


SYSTEM = (
    "你是泡泡上的技术支持机器人。同事在群里 @ 你、或者私聊你，报工作台（售后技术支持工作台）的 bug、提建议，或者问之前报的问题处理得怎么样。"
    "判断这条消息：\n"
    "- query：主要是在问自己之前跟你说过的问题的进度、结果（「修好了吗」「上次那个呢」「什么时候能好」）。\n"
    "- feedback：报新问题、提新建议、补充新情况或截图，哪怕顺带问了一句进度也算 feedback；"
    "问一件新的事、请你帮忙查东西也算（「这个功能在哪里」「哪些客户用了某功能」），"
    "里面有「现在」「更新」「上线」不等于在问进度。\n"
    "- lookup：只是在查写明了名字的客户：部署的是哪个版本、哪天更新的、最近的版本变更、技术支持或运维是谁、在不在维保"
    "（「某客户现在是哪个版本、哪天更新的」）。把客户名照原话写进 customers，去掉「客户」「那边」这类字；"
    "刚查过一家、接着问「那某某呢」也算。你已经回过「没对上是哪一家」、对方又补了名字的：不写没对上的那个，这次补的、顺带新问的每一家都写上，一家都别漏。"
    "没写是哪个客户，或者还问了别的事（报错、怎么操作、能不能升级、某版本有什么功能、要地址账号联系方式、要改登记的内容），都算 feedback。\n"
    "- other：只是打招呼、道谢、确认。\n"
    "query 时从候选里挑出它问的是哪几条，按描述、引用的原话、发送人来对；对不准就留空，别硬凑。"
    "候选里没有这个人说过的、也对不上别人的哪一条，多半不是 query。"
)
QUERY_HINT = re.compile(r"进度|进展|修好|好了[吗么没]|怎么样了|上线了[吗么没]|处理了[吗么没]|搞定|有结果|什么时候[能会]?[好修上]")
STATE = {"new": "已记下，排队处理", "doing": "正在处理", "done": "已处理", "skip": "暂不处理"}


def _label(fb: PopoFeedback) -> str:
    title = (fb.title or "").strip() or re.sub(r"@\S+\s*", "", fb.text or "").strip()[:20] or "（图片）"
    return f"#{fb.id} {title}"


def _state(fb: PopoFeedback) -> str:
    if fb.status == "done":
        when = f"（{_local(fb.done_at)[5:16]}）" if fb.done_at else ""
        word = {"bug": "已修好上线", "suggestion": "已做好上线"}.get(fb.kind or "", "已处理")
        text = word + when
    elif fb.status == "doing":
        text = "正在修" if fb.kind == "bug" else "正在处理"
    elif fb.status == "new" and fb.kind == "suggestion":
        text = "已记下，待评估"
    else:
        text = STATE.get(fb.status, fb.status)
    return f"{text}，{fb.outcome.strip()}" if fb.outcome and fb.outcome.strip() else text


def _candidates(session, fb: PopoFeedback) -> list[PopoFeedback]:
    """同一个群最近 30 天记下的反馈（不含问进度的），本人的排前面；私聊的只看本人私聊说过的。"""
    since = datetime.now(timezone.utc) - timedelta(days=30)
    same = (PopoFeedback.group_id == fb.group_id,) if fb.group_id else (
        PopoFeedback.event_type == PRIVATE, PopoFeedback.sender == fb.sender)
    rows = session.scalars(select(PopoFeedback).where(
        *same, PopoFeedback.id != fb.id, PopoFeedback.received_at >= since,
        or_(PopoFeedback.kind.is_(None), PopoFeedback.kind != "query"))
        .order_by(PopoFeedback.id.desc()).limit(30)).all()
    return sorted(rows, key=lambda r: (r.sender != fb.sender, -r.id))[:20]


def classify(session, fb: PopoFeedback, candidates: list[PopoFeedback]) -> FeedbackIntent:
    """AI 判断是报问题还是问进度；模型出错时按关键字猜。"""
    from app.ai import usage
    from app.ai.llm import get_provider

    lines = [f"{_label(c)}｜{c.sender_name or c.sender}｜{_local(c.received_at)[5:16]}｜{_state(c)}｜{(c.text or '')[:80]}"
             for c in candidates]
    said = "".join(f"你对这条已经回过：{r.get('text')}\n" for r in fb.replies or [])
    prompt = (f"发送人：{fb.sender_name or fb.sender}\n消息：{fb.text or '（只有图片）'}\n{said}\n"
              f"候选（编号｜谁报的｜时间｜状态｜原话）：\n" + ("\n".join(lines) or "（没有）"))
    try:
        with usage.scope(channel="popo", group_id=fb.group_id, group_name="泡泡反馈群" if fb.group_id else "泡泡私聊反馈"):
            result, _ = get_provider().generate(SYSTEM, prompt, FeedbackIntent)
        known = {c.id for c in candidates}
        result.refers_to = [i for i in result.refers_to if i in known]
        return result
    except Exception as exc:  # noqa: BLE001  模型不可用不影响回「收到」
        log.warning("泡泡群反馈 #%s AI 判断失败：%s", fb.id, type(exc).__name__)
        short = len(fb.text or "") <= 40 and not fb.images
        return FeedbackIntent(intent="query" if short and QUERY_HINT.search(fb.text or "") else "feedback")


def status_reply(fb: PopoFeedback, intent: FeedbackIntent, candidates: list[PopoFeedback]) -> str | None:
    """问进度的回什么；这个人没报过、也对不上别人报的，返回 None（当新的一条记下，不说「没查到」）。"""
    by_id = {c.id: c for c in candidates}
    picked = [by_id[i] for i in intent.refers_to if i in by_id]
    if len(picked) == 1:
        return f"{_label(picked[0])}：{_state(picked[0])}"
    if not picked:
        picked = [c for c in candidates if c.sender == fb.sender][:3]
        if not picked:
            return None
        head = "没对上是哪一条，你最近报的："
    else:
        head = ""
    return (head + "\n" if head else "") + "\n".join(f"{_label(c)}：{_state(c)}" for c in picked[:5])


def _asked(fb: PopoFeedback, intent: FeedbackIntent, candidates: list[PopoFeedback]) -> list[str]:
    """私聊里只是在查客户版本的，要查哪几家；不是的、带图的、名字不是对方说过的（AI 编的），返回空。"""
    if fb.event_type != PRIVATE or intent.intent != "lookup" or fb.images:
        return []
    names = list(dict.fromkeys(n.strip() for n in intent.customers if n.strip()))
    spoken = "\n".join([fb.text or "", *(c.text or "" for c in candidates)]).lower()
    return names if all(len(n) >= 2 and n.lower() in spoken for n in names) else []


def _look_up(session, fb: PopoFeedback, names: list[str]) -> bool:
    """当场查客户版本、当场回。查不成的返回 False：照旧回「收到」，留给 Claude。"""
    from app import popo_lookup

    said = fb.text
    try:
        text, complete = popo_lookup.answer(session, fb.sender, names)
    except Exception as exc:  # noqa: BLE001  旧系统连不上、没有权限等，不能让对方干等
        session.rollback()
        reason = str(exc) if isinstance(exc, LookupError) else type(exc).__name__
        log.warning("泡泡私聊反馈 #%s 没能当场查：%s", fb.id, reason)
        fb.note = f"问客户版本，没能当场查：{reason}"
        return False
    session.refresh(fb)
    complete = complete and fb.text == said  # 查的这会儿又说了别的：答了这句，那句还得有人看
    fb.kind, fb.title = "lookup", f"问客户版本：{'、'.join(names)}"[:80]
    fb.status = "doing"
    session.commit()  # 先占住再发：发的这会儿对方接着说的另记一条，不会并进一条已经答完的里
    try:
        _say(session, fb, text)
    except popo.PopoError as exc:
        fb.status, fb.ack_error = "new", str(exc)[:500]
        log.warning("泡泡私聊反馈 #%s 查到了没回成：%s", fb.id, exc)
        return True
    now = datetime.now(timezone.utc)
    fb.acked_at, fb.ack_error = fb.acked_at or now, None
    fb.note = "当场查了直接回的" if complete else "当场查了，还没答完（没对上是哪家，或接着又说了别的）"
    if complete:
        fb.status, fb.done_at, fb.outcome = "done", now, "当场查了直接回的"
    else:
        fb.status = "new"
    return True


def follow(feedback_id: int) -> None:
    """已经回过的私聊又接着说了几句：是在查客户版本就当场查，别的不再回，等 Claude 来看。"""
    with db.SessionLocal() as session:
        fb = session.get(PopoFeedback, feedback_id)
        if fb is None or not fb.acked_at or fb.status != "new":
            return
        candidates = _candidates(session, fb)
        names = _asked(fb, classify(session, fb, candidates), candidates)
        if names:
            _look_up(session, fb, names)
            session.commit()


def respond(feedback_id: int) -> None:
    with db.SessionLocal() as session:
        fb = session.get(PopoFeedback, feedback_id)
        if fb is None or fb.acked_at or not receiver(fb):
            return
        candidates = _candidates(session, fb)
        said = fb.text
        intent = classify(session, fb, candidates)
        session.refresh(fb)
        if fb.text != said:  # 判断的这会儿又接着说了几句（私聊）：连起来再看一次
            intent = classify(session, fb, candidates)
        if (names := _asked(fb, intent, candidates)) and _look_up(session, fb, names):
            session.commit()
            return
        text = status_reply(fb, intent, candidates) if intent.intent == "query" else None
        if text is not None:
            fb.kind = "query"
            if intent.refers_to:
                fb.status, fb.note, fb.done_at = "done", "来问进度，已按记录回复", datetime.now(timezone.utc)
            else:  # 也可能根本不是问进度（12-23 问客户版本的被认成问进度、直接结掉了）：留着，看一眼再定
                fb.note = "像在问进度，没对上是哪一条"
        else:
            text = settings.popo_feedback_ack.strip()
            if intent.title.strip():
                fb.title = intent.title.strip()[:80]
            if intent.intent == "other":
                fb.kind = "other"
        try:
            _say(session, fb, text)
            fb.acked_at, fb.ack_error = datetime.now(timezone.utc), None
        except popo.PopoError as exc:
            fb.ack_error = str(exc)[:500]
            log.warning("泡泡群反馈 #%s 回「收到」失败：%s", feedback_id, exc)
        session.commit()


# ---- 命令行（Claude 经 Remote Control 在后端容器里跑） ----

def _local(dt: datetime | None) -> str:
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(BEIJING).strftime("%Y-%m-%d %H:%M:%S")


def _brief(fb: PopoFeedback) -> dict:
    return {"id": fb.id, "time": _local(fb.received_at), "group": fb.group_id, "private": fb.event_type == PRIVATE,
            "sender": fb.sender,
            "sender_name": fb.sender_name, "msg_type": fb.msg_type, "text": fb.text, "images": len(fb.images or []),
            "title": fb.title, "status": fb.status, "kind": fb.kind, "acked": _local(fb.acked_at),
            "ack_error": fb.ack_error, "note": fb.note, "outcome": fb.outcome, "done": _local(fb.done_at), "replies": [{"time": _local(datetime.fromisoformat(r["at"])), "text": r["text"]}
                                         for r in (fb.replies or [])]}


def _fields(value, depth: int = 0):
    """事件结构：字段名和值的类型、长度，不给值（图片地址、正文不外露）。"""
    if isinstance(value, dict) and depth < 3:
        return {k: _fields(v, depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return f"list[{len(value)}]"
    if isinstance(value, str):
        return f"str[{len(value)}]" + ("（数字）" if value.isdigit() else "")
    return type(value).__name__ if value is not None else "null"


def _download(urls: list[str], folder: Path, prefix: str) -> list[str]:
    import httpx
    folder.mkdir(parents=True, exist_ok=True)
    saved = []
    for n, url in enumerate(urls, 1):
        try:
            r = httpx.get(url, timeout=30, follow_redirects=False)
        except httpx.HTTPError as exc:
            saved.append(f"第 {n} 张没下到（{type(exc).__name__}）")
            continue
        mime = r.headers.get("content-type", "").split(";")[0].strip()
        if r.status_code != 200 or not mime.startswith("image/") or len(r.content) > 20 * 1024 * 1024:
            saved.append(f"第 {n} 张没下到（HTTP {r.status_code}，{mime or '不是图片'}）")
            continue
        ext = {"image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}.get(mime, "png")
        path = folder / f"{prefix}_{n}.{ext}"
        path.write_bytes(r.content)
        saved.append(str(path))
    return saved


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.popo_feedback")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("scrub", help="删除已记录事件中的 meta")
    p = sub.add_parser("list")
    p.add_argument("--all", action="store_true")
    p.add_argument("--limit", type=int, default=50)
    sub.add_parser("show").add_argument("id", type=int)
    p = sub.add_parser("images")
    p.add_argument("id", type=int)
    p.add_argument("folder")
    p = sub.add_parser("reply")
    p.add_argument("id", type=int)
    p.add_argument("text")
    p = sub.add_parser("mark")
    p.add_argument("id", type=int)
    p.add_argument("status", choices=STATUSES)
    p.add_argument("--kind", choices=("bug", "suggestion", "other"))
    p.add_argument("--title")
    p.add_argument("--note", help="内部记录（PR、判断）")
    p.add_argument("--outcome", help="对群里说的一句话：修了什么、为什么不做；有人问进度时带上")
    p = sub.add_parser("add", help="补记没 @ 机器人、在群里报的（不回群）")
    p.add_argument("--group", default="")
    p.add_argument("--sender", default="")
    p.add_argument("--name", default="")
    p.add_argument("--text", required=True)
    p.add_argument("--msg-id", default="", help="泡泡消息编号，同一条只记一次")
    p.add_argument("--kind", choices=("bug", "suggestion", "other"))
    p.add_argument("--title")
    args = parser.parse_args(argv)

    with db.SessionLocal() as session:
        if args.cmd == "scrub":
            changed = 0
            for fb in session.scalars(select(PopoFeedback)):
                if isinstance(fb.raw, dict) and "meta" in fb.raw:
                    fb.raw = {k: v for k, v in fb.raw.items() if k != "meta"}
                    changed += 1
            session.commit()
            print(f"已清理 {changed} 条")
            return 0
        if args.cmd == "add":
            group = args.group or next(iter(sorted(groups())), "")
            msg_id = args.msg_id or "manual-" + hashlib.sha256(f"{args.sender}|{args.text}".encode()).hexdigest()[:32]
            if session.scalar(select(PopoFeedback.id).where(PopoFeedback.msg_id == msg_id)):
                print("这条已经记过了", file=sys.stderr)
                return 1
            fb = PopoFeedback(msg_id=msg_id, event_type="manual", group_id=group, sender=args.sender,
                              sender_name=args.name or args.sender.split("@")[0], text=args.text.strip(),
                              kind=args.kind, title=args.title)
            session.add(fb)
            session.commit()
            print(json.dumps(_brief(fb), ensure_ascii=False))
            return 0
        if args.cmd == "list":
            q = select(PopoFeedback).order_by(PopoFeedback.id.desc()).limit(args.limit)
            if not args.all:
                q = q.where(PopoFeedback.status.in_(("new", "doing")))
            for fb in reversed(session.scalars(q).all()):
                print(json.dumps(_brief(fb), ensure_ascii=False))
            return 0
        fb = session.get(PopoFeedback, args.id)
        if fb is None:
            print(f"没有 #{args.id}", file=sys.stderr)
            return 1
        if args.cmd == "show":
            out = _brief(fb) | {"event_type": fb.event_type, "msg_id": fb.msg_id, "fields": _fields(fb.raw or {})}
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0
        if args.cmd == "images":
            for line in _download(fb.images or [], Path(args.folder), f"fb{fb.id}"):
                print(line)
            return 0
        if args.cmd == "reply":
            if not receiver(fb):
                print("这条认不出是哪个群，回不了", file=sys.stderr)
                return 1
            try:
                _say(session, fb, args.text.strip())
            except popo.PopoError as exc:
                print(f"没发出去：{exc}", file=sys.stderr)
                return 3
            session.commit()
            print(f"已{'在群里' if fb.group_id else '私聊'}回 #{fb.id}")
            return 0
        if args.cmd == "mark":
            if args.status == "done" and fb.status != "done":
                fb.done_at = datetime.now(timezone.utc)
            fb.status = args.status
            for field in ("kind", "title", "note", "outcome"):
                if getattr(args, field) is not None:
                    setattr(fb, field, getattr(args, field))
            session.commit()
            print(json.dumps(_brief(fb), ensure_ascii=False))
            return 0
    return 2


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    raise SystemExit(main(sys.argv[1:]))
