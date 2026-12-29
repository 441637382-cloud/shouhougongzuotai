"""企业微信转发的聊天记录（会话存档 msgtype=chatrecord）：解析出里面的文字、图片、文件，在工作台展开显示、交给 AI 一起看。

泡泡 #48（12-16 魏璐璐）：客户转发来一段聊天记录（里面 3 张截图），工作台只显示「[聊天记录]」，图片没下载也看不到。

会话存档里的结构：{"chatrecord": {"title": "群聊的聊天记录", "item": [{"type": "ChatRecordText",
"msgtime": ..., "content": "<JSON 字符串>", "from_chatroom": true}, ...]}}。每一项不带说话人，只有时间。
图片、文件、视频和普通消息一样带 sdkfileid，要单独下载（见 media.fetch_record）。

存到 messages.record：{"title": 标题, "items": [{"kind": text/image/file/video/other, "at": 毫秒, "text": 文字,
"name": 文件名, "size": 字节, "attachment": {id, filename, mime, size}, "error": 下载失败原因}]}，不带 sdkfileid。

已经入库的老消息：python -m app.channels.wecom.chatrecord [--dry-run]  补解析并下载里面的图片、文件。
"""

import argparse
import json
import logging

log = logging.getLogger(__name__)

MAX_ITEMS = 200  # 一段记录最多展开这么多条，再多的只算条数
MAX_DEPTH = 2  # 记录里又转了一段记录：最多往里看两层

KINDS = {"text": "text", "image": "image", "file": "file", "video": "video", "link": "link", "location": "location",
         "mixed": "mixed", "emotion": "emotion", "voice": "voice", "card": "card", "chatrecord": "chatrecord",
         "miniprogram": "weapp", "weapp": "weapp", "markdown": "markdown"}
LABELS = {"image": "图片", "file": "文件", "video": "视频", "link": "链接", "location": "位置", "emotion": "表情",
          "voice": "语音", "card": "名片", "chatrecord": "聊天记录", "weapp": "小程序"}
MEDIA = ("image", "file", "video")


def _kind(type_name: str | None) -> str:
    """ChatRecordText → text；普通消息里的 text、image 也认。"""
    name = (type_name or "").strip()
    if name.lower().startswith("chatrecord") and len(name) > len("chatrecord"):
        name = name[len("chatrecord"):]
    return KINDS.get(name.lower(), name.lower() or "other")


def _json(value) -> dict:
    if isinstance(value, dict):
        return value
    try:
        out = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {"content": value} if isinstance(value, str) else {}
    return out if isinstance(out, dict) else {}


def _ms(value) -> int | None:
    """项里的时间有的是秒、有的是毫秒，统一成毫秒。"""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    if n <= 0:
        return None
    return n * 1000 if n < 10**12 else n


def _items(entries, at=None, depth=0) -> list[dict]:
    """一段记录里的每一项 → 展开后的条目（图文混排拆成几条；里面又转了一段记录时取它的文字）。带 fid（sdkfileid）。"""
    out: list[dict] = []
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        kind = _kind(entry.get("type"))
        body = _json(entry.get("content"))
        when = _ms(entry.get("msgtime")) or at
        if kind == "text" or kind == "markdown":
            text = body.get("content")
            if isinstance(body.get("info"), dict):
                text = body["info"].get("content") or text
            out.append({"kind": "text", "at": when, "text": str(text or "")})
        elif kind in MEDIA:
            name = body.get("filename") or ""
            if kind == "file" and not name and body.get("fileext"):
                name = f"文件.{body['fileext']}"
            out.append({"kind": kind, "at": when, "name": str(name), "size": int(body.get("filesize") or 0),
                        "fid": body.get("sdkfileid") or None})
        elif kind == "mixed":
            out.extend(_items(body.get("item"), when, depth))
        elif kind == "link":
            text = " ".join(str(x) for x in (body.get("title"), body.get("link_url")) if x)
            out.append({"kind": "other", "at": when, "text": f"[链接] {text}".strip()})
        elif kind == "location":
            text = " ".join(str(x) for x in (body.get("title"), body.get("address")) if x)
            out.append({"kind": "other", "at": when, "text": f"[位置] {text}".strip()})
        elif kind == "chatrecord":
            inner = body.get("item") if isinstance(body.get("item"), list) else []
            title = str(body.get("title") or "聊天记录")
            lines = [line for line in (_line(i) for i in _items(inner, when, depth + 1)) if line] if depth < MAX_DEPTH else []
            text = f"[聊天记录] {title}" + ("\n" + "\n".join(f"  {line}" for line in lines) if lines else "")
            out.append({"kind": "other", "at": when, "text": text})
        else:
            out.append({"kind": "other", "at": when, "text": f"[{LABELS.get(kind, '其他消息')}]"})
        if len(out) >= MAX_ITEMS:
            break
    return out[:MAX_ITEMS]


def _line(item: dict) -> str:
    kind = item.get("kind")
    if kind == "image":
        return "[图片]"
    if kind == "video":
        return "[视频]"
    if kind == "file":
        return f"[文件] {item.get('name') or ''}".strip()
    return item.get("text") or ""


def _mixed(raw: dict) -> dict | None:
    """普通企微图文只展开文字和图片，顺序按原始分段。其他格式沿用原摘要。"""
    body = raw.get("mixed")
    parts = body.get("item") if isinstance(body, dict) else None
    if not isinstance(parts, list) or not 0 < len(parts) <= MAX_ITEMS:
        return None
    items = []
    for entry in parts:
        if not isinstance(entry, dict) or entry.get("type") not in ("text", "image"):
            return None
        try:
            data = json.loads(entry["content"]) if isinstance(entry.get("content"), str) else entry.get("content")
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        if entry["type"] == "text":
            if not isinstance(data.get("content"), str):
                return None
            items.append({"kind": "text", "at": None, "text": data["content"]})
            continue
        fid = data.get("sdkfileid")
        size = str(data.get("filesize") or 0)
        amount = int(size) if size.isascii() and size.isdigit() and len(size) < 16 else 0
        item = {"kind": "image", "at": None, "size": amount}
        if isinstance(fid, str) and fid.strip():
            item["fid"] = fid
        else:
            item["error"] = "图片不可用，请在企业微信原会话查看"
        items.append(item)
    if any(item["kind"] == "image" for item in items):
        return {"title": "图文消息", "mixed": True, "items": items}
    return None


def parse(raw: dict | None) -> dict | None:
    """会话存档里的一条转发的聊天记录 → {"title", "items"}（items 带 fid）；不是聊天记录返回 None。"""
    if raw and raw.get("msgtype") == "mixed":
        return _mixed(raw)
    if not raw or raw.get("msgtype") != "chatrecord":
        return None
    body = raw.get("chatrecord") if isinstance(raw.get("chatrecord"), dict) else {}
    return {"title": str(body.get("title") or "聊天记录"), "items": _items(body.get("item"))}


def public(parsed: dict | None) -> dict | None:
    """存库、给页面的样子：去掉 sdkfileid。"""
    if parsed is None:
        return None
    return {"title": parsed["title"], **({"mixed": True} if parsed.get("mixed") else {}),
            "items": [{k: v for k, v in i.items() if k != "fid"} for i in parsed["items"]]}


def summary(parsed: dict) -> str:
    """消息的文字内容（聊天列表、搜索、AI 都看它）：「[聊天记录] 标题」加每一项一行。"""
    lines = [line for line in (_line(i) for i in parsed["items"]) if line]
    return f"[聊天记录] {parsed['title']}" + ("\n" + "\n".join(lines) if lines else "")


def media_items(raw: dict | None) -> list[tuple[int, dict]]:
    """要下载的图片、文件、视频：(在 items 里的位置, 那一项)。"""
    parsed = parse(raw)
    if parsed is None:
        return []
    return [(n, i) for n, i in enumerate(parsed["items"]) if i["kind"] in MEDIA and i.get("fid")]


def backfill(dry_run: bool = False) -> dict:
    """已经入库、只显示「[聊天记录]」的老消息：补上内容和展开的记录，下载里面的图片、文件。"""
    from sqlalchemy import select

    from app import db
    from app.channels.wecom import media
    from app.models import Channel, Message, MessageType

    stats = {"messages": 0, "updated": 0, "media": 0, "media_ok": 0}
    with db.SessionLocal() as session:
        rows = [m for m in session.scalars(select(Message).where(Message.channel == Channel.WECOM,
                                                                 Message.content.like("[聊天记录]%")))
                if (m.raw or {}).get("msgtype") == "chatrecord"]
        stats["messages"] = len(rows)
        todo = []
        for msg in rows:
            parsed = parse(msg.raw)
            if msg.record is None:
                stats["updated"] += 1
                if not dry_run:
                    msg.record = public(parsed)
                    msg.content = summary(parsed)
                    msg.msg_type = MessageType.TEXT
            if media_items(msg.raw):
                todo.append(msg.id)
        if not dry_run:
            session.commit()
    stats["media"] = len(todo)
    if not dry_run:
        for message_id in todo:
            stats["media_ok"] += bool(media.fetch(message_id))
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="补解析企业微信转发的聊天记录，下载里面的图片、文件")
    parser.add_argument("--dry-run", action="store_true", help="只数一数，不改库、不下载")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    print(json.dumps(backfill(args.dry_run), ensure_ascii=False))


if __name__ == "__main__":
    main()
