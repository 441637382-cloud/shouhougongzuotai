"""下载客户在群里发的图片、文件，存成附件，工作台里可以直接查看。

会话存档里的媒体内容需要用 sdkfileid 单独拉取。入库后在后台线程下载，失败时记录原因，可在工作台重试。
"""

import hashlib
import logging
import uuid
from threading import BoundedSemaphore
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app import attachments, db
from app.config import settings
from app.channels.wecom.sdk import ArchiveError, MediaTooLarge
from app.models import Attachment, Message, MessageType

log = logging.getLogger(__name__)

_executor: ThreadPoolExecutor | None = None


# 手动重试也会进入此处。限制扩容文件并发，避免分片与拼接时内存峰值叠加。
_large_files = BoundedSemaphore(2)


def media_info(raw: dict | None) -> tuple[str, str, int] | None:
    """(sdkfileid, 文件名, 大小)；不是可下载的图片、文件、视频时返回 None。"""
    if not raw:
        return None
    t = raw.get("msgtype")
    body = raw.get(t) if isinstance(raw.get(t), dict) else None
    if t not in ("image", "file", "video") or not body or not body.get("sdkfileid"):
        return None
    default = f"视频_{raw.get('msgid', '')[:8]}.mp4" if t == "video" else f"图片_{raw.get('msgid', '')[:8]}"
    name = body.get("filename") or default
    return body["sdkfileid"], name, int(body.get("filesize") or 0)


def submit(message_id: uuid.UUID) -> None:
    """测试中会被替换为同步执行。"""
    global _executor
    if _executor is None:
        _executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="wecom-media")
    _executor.submit(fetch, message_id)


def _own_upload(session, msg: Message, name: str, size: int) -> Attachment | None:
    """我们自己从工作台发出的文件：工作台里已经有这份，直接用，不再从会话存档下载。

    大文件（比如 60MB 的手册）超过下载上限，存档那条会显示「超过 20MB 未下载」，和工作台发出的合成一条后就看不到文件了。
    只认本企业员工发的、文件名和大小都一样、两天内在工作台上传的文件；图片在企业微信里会被重新压缩，大小对不上，照常下载。
    """
    from app.channels.wecom.archive import sender_kind

    if msg.msg_type == MessageType.IMAGE or not size or sender_kind(msg.sender_id) != "internal":
        return None
    since = datetime.now(timezone.utc) - timedelta(days=2)
    candidates = select(Attachment).where(
        Attachment.source == "upload", Attachment.filename == attachments.clean_name(name), Attachment.size == size,
        Attachment.created_at >= since).order_by(Attachment.created_at.desc())
    if msg.msg_type != MessageType.FILE:
        return session.scalar(candidates.limit(1))
    # 同名同大小的不同版本不能直接取最新一份，否则后续核对只是上传文件与自己比较。
    # 在下载线程按渠道提供的校验值流式核对，限制候选数，不在会话查询时反复读取大文件。
    checksum = str(((msg.raw or {}).get("file") or {}).get("md5sum") or "").lower()
    if not checksum:
        latest = session.scalar(candidates.limit(1))
        if latest and not session.scalar(candidates.where(Attachment.sha256 != latest.sha256).limit(1)):
            return latest  # 兼容旧存档仅有唯一版本的情况
        return None
    for att in session.scalars(candidates.limit(3)):
        try:
            with attachments.path_of(att.id).open("rb") as f:
                if hashlib.file_digest(f, lambda: hashlib.md5(usedforsecurity=False)).hexdigest() == checksum:
                    return att
        except OSError:
            continue
    return None


def _extract_later(session, att: Attachment) -> None:
    """下载好的图片、文件排队自动识别（AI 建议用）。排队失败不影响下载。"""
    if not settings.media_extract_enabled:
        return
    try:
        from app.ai import media as ai_media, worker

        att.extract_status = "pending"
        session.commit()
        worker.submit(ai_media.run, att.id)
    except Exception:  # 下载成功不能因识别排队失败而报错
        log.exception("提交附件识别失败 attachment=%s", att.id)
        session.rollback()


def fetch_record(session, msg: Message) -> bool:
    """转发的聊天记录里的图片、文件、视频：逐个下载，存成附件填进 msg.record（泡泡 #48）。全部下载好返回 True。"""
    from app.channels.wecom import chatrecord
    from app.channels.wecom.archive import get_syncer

    todo = chatrecord.media_items(msg.raw)
    record = msg.record or chatrecord.public(chatrecord.parse(msg.raw))
    if not todo or not record:
        msg.media_error = "这条消息没有可下载的内容"
        session.commit()
        return False
    items = [dict(i) for i in record["items"]]
    syncer = get_syncer()
    failed = 0
    saved: list[Attachment] = []
    for n, item in todo:
        if n >= len(items) or items[n].get("attachment"):
            continue
        video = item["kind"] == "video"
        limit = attachments.max_bytes(video)
        default = f"{'视频' if video else '图片'}_{(msg.external_id or '')[:8]}_{n + 1}{'.mp4' if video else ''}"
        name = item.get("name") or default
        if item.get("size", 0) > limit:
            items[n]["error"] = f"{'视频' if video else '文件'}超过 {limit // (1024 * 1024)}MB，未下载，请到企业微信里查看"
            failed += 1
            continue
        if syncer is None:
            items[n]["error"] = "会话存档未配置，无法下载"
            failed += 1
            continue
        try:
            data = syncer.client.get_media(item["fid"], limit)
            att = attachments.save(session, data, name, "channel", limit=limit)
            session.flush()
        except Exception as exc:  # noqa: BLE001  一张没下载下来不影响别的
            log.warning("下载聊天记录里的媒体失败 message=%s 第 %s 项: %s", msg.id, n + 1, exc)
            items[n]["error"] = f"下载失败：{exc}"
            failed += 1
            continue
        items[n].pop("error", None)
        items[n]["attachment"] = {"id": str(att.id), "filename": att.filename, "mime": att.mime, "size": att.size}
        saved.append(att)
    msg.record = {**record, "items": items}
    msg.media_error = f"聊天记录里有 {failed} 个图片或文件没下载下来" if failed else None
    session.commit()
    for att in saved:
        _extract_later(session, att)
    return not failed


def _fetch_mixed(session, msg: Message) -> bool:
    """只展示混排图片。网络等待期间不占事务；逐项保存时重新核对撤回和并发结果。"""
    from app.channels.wecom import chatrecord
    from app.channels.wecom.archive import get_syncer
    from app.channels.wecom.sdk import ArchiveError

    mid = msg.id
    todo = chatrecord.media_items(msg.raw)
    initial = chatrecord.public(chatrecord.parse(msg.raw))
    session.rollback()
    if not todo or not initial:
        return False
    limit = attachments.max_bytes()
    over = f"图片超过 {limit // attachments.MB}MB，请在企业微信里查看"
    for n, part in todo:
        current = session.get(Message, mid, populate_existing=True)
        if current is None or current.recalled_at:
            return False
        entry = (current.record or initial)["items"][n]
        session.rollback()
        if entry.get("attachment") or entry.get("retry") is False:
            continue
        name = f"图片_{n + 1}"
        error = None
        data = None
        try:
            if part["size"] > limit:
                error = over
            else:
                data = get_syncer().client.get_media(part["fid"], limit)
                if len(data) > limit:
                    error = over
                elif not attachments.sniff(data, name)[0].startswith("image/"):
                    error = "图片格式不支持，请在企业微信里查看"
        except Exception as exc:
            error = (over if isinstance(exc, attachments.AttachmentTooLarge)
                     or (isinstance(exc, ArchiveError) and str(exc) == "文件太大，未下载")
                     else "图片暂时无法加载，请重试或在企业微信查看")

        # MySQL 默认隔离级别下必须重新开始事务，不能用下载前的快照。
        current = session.get(Message, mid, populate_existing=True, with_for_update=True)
        if current is None or current.recalled_at:
            return False
        record = current.record or initial
        items = [dict(i) for i in record["items"]]
        entry = items[n]
        if entry.get("attachment") or entry.get("retry") is False:
            session.rollback()
            continue
        if error:
            entry["error"] = error
            entry["retry"] = error != over and data is None
        else:
            att = attachments.save(session, data, name, "channel", limit=limit)
            entry.pop("error", None)
            entry.pop("retry", None)
            entry["attachment"] = {"id": str(att.id), "filename": att.filename, "mime": att.mime, "size": att.size}
        current.record = {**record, "items": items, "retryable": any(i.get("retry") for i in items)}
        failed = sum(bool(i.get("error")) for i in items)
        current.media_error = f"有 {failed} 张图片未加载" if failed else None
        session.commit()
    current = session.get(Message, mid, populate_existing=True)
    return bool(current and not current.recalled_at and not current.media_error)


def record_attachments(session, msg: Message) -> list[Attachment]:
    """转发的聊天记录里已经下载好的图片、文件（按记录里的先后）。"""
    if (msg.record or {}).get("mixed"):
        return []
    ids = []
    for item in (msg.record or {}).get("items") or []:
        try:
            ids.append(uuid.UUID((item.get("attachment") or {}).get("id")))
        except (TypeError, ValueError):
            continue
    if not ids:
        return []
    found = {a.id: a for a in session.scalars(select(Attachment).where(Attachment.id.in_(ids)))}
    return [found[i] for i in ids if i in found]


def fetch(message_id: uuid.UUID) -> bool:
    """下载一条消息的图片或文件。返回是否成功。"""
    from app.channels.wecom.archive import get_syncer

    with db.SessionLocal() as session:
        msg = session.get(Message, message_id)
        if msg is not None and (msg.raw or {}).get("msgtype") == "mixed":
            return False if msg.recalled_at else _fetch_mixed(session, msg)
        if msg is not None and (msg.raw or {}).get("msgtype") == "chatrecord":
            return fetch_record(session, msg)
        if msg is None or msg.attachment_id is not None:
            return msg is not None
        info = media_info(msg.raw)
        if info is None:
            msg.media_error = "这条消息没有可下载的内容"
            session.commit()
            return False
        sdkfileid, name, size = info
        own = _own_upload(session, msg, name, size)
        if own is not None:
            msg.attachment_id, msg.media_error = own.id, None
            session.commit()
            return True
        video = msg.msg_type == MessageType.VIDEO
        file = msg.msg_type == MessageType.FILE and (msg.raw or {}).get("msgtype") == "file"
        limit = attachments.wecom_file_bytes() if file else attachments.max_bytes(video)
        if size > limit:
            msg.media_error = f"{'视频' if video else '文件'}超过 {limit // (1024 * 1024)}MB，未下载，请到企业微信里查看"
            session.commit()
            return False
        syncer = get_syncer()
        if syncer is None:
            msg.media_error = "会话存档未配置，无法下载"
            session.commit()
            return False
        reserve = file and (size <= 0 or size > attachments.max_bytes())
        if reserve and not _large_files.acquire(blocking=False):
            msg.media_error = "大文件下载繁忙，请稍后重新下载"
            session.commit()
            return False
        try:
            data = syncer.client.get_media(sdkfileid, limit)
            if file and len(data) > limit:
                raise MediaTooLarge("文件超过上限")
            if file and size > 0 and len(data) != size:
                raise ValueError("文件大小不符，请重新下载")
            att = attachments.save(session, data, name, "channel", limit=limit)
            del data
        except Exception as exc:  # noqa: BLE001  下载失败不影响消息本身
            if file and (isinstance(exc, (MediaTooLarge, attachments.AttachmentTooLarge))
                         or (isinstance(exc, ArchiveError) and str(exc) == "文件太大，未下载")):
                msg.media_error = f"文件超过 {limit // attachments.MB}MB，未下载，请到企业微信里查看"
                session.commit()
                return False
            log.warning("下载企业微信媒体失败 message=%s: %s", message_id, exc)
            session.rollback()
            msg = session.get(Message, message_id)
            msg.media_error = f"下载失败：{exc}"
            session.commit()
            return False
        finally:
            if reserve:
                _large_files.release()
        msg.attachment_id, msg.media_error = att.id, None
        large_file = file and att.size > attachments.max_bytes()
        if large_file:
            # 下载提限不扩大自动解析范围，避免建议线程再读一份大文件。
            att.extract_status, att.extract_error = "skipped", "大文件仅供下载"
        session.commit()
        if not large_file:
            _extract_later(session, att)
        return True


def wants_media(msg: Message) -> bool:
    from app.channels.wecom import chatrecord

    if (msg.raw or {}).get("msgtype") == "mixed":
        return not msg.recalled_at and bool(chatrecord.media_items(msg.raw))
    if (msg.raw or {}).get("msgtype") == "chatrecord":
        return bool(chatrecord.media_items(msg.raw))
    return (msg.msg_type in (MessageType.IMAGE, MessageType.FILE, MessageType.VIDEO)
            and media_info(msg.raw) is not None)
