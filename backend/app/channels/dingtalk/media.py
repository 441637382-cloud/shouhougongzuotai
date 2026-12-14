import logging
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from sqlalchemy import or_, select
from app import attachments, db
from app.channels.dingtalk import events
from app.channels.dingtalk.dws import client
from app.channels.dingtalk.events import media_of
from app.config import settings
from app.models import Channel, Message, MessageType, Suggestion, SuggestionStatus

log = logging.getLogger(__name__)
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix='dingtalk-media')


def media_info(raw):
    """(下载方式, 编号, 文件名)：图片、语音、视频按消息里的 mediaId 下，文件按钉盘 fileId 下。没有返回 None。"""
    info = media_of(raw)
    if info.get('fileId'):
        return 'file', info['fileId'], info.get('fileName')
    if info.get('mediaId'):
        return 'media', info['mediaId'], info.get('fileName')
    return None


CROSS_ORG = '客户企业的文件，钉钉不让跨组织下载，请在钉钉里打开'


def wants_media(msg):
    # 文字消息：图文混排里的图片
    return (msg.msg_type in (MessageType.IMAGE, MessageType.FILE, MessageType.VIDEO, MessageType.TEXT)
            and bool(media_info(msg.raw)))


def submit(message_id):
    _executor.submit(fetch, message_id)


def fetch(message_id):
    with db.SessionLocal() as session:
        msg = session.get(Message, message_id)
        if not msg or msg.attachment_id:
            return bool(msg)
        try:
            info = media_info(msg.raw)
            if not info:
                raise ValueError('没有可下载的内容')
            way, key, name = info
            name = name or ('视频' if msg.msg_type == MessageType.VIDEO else '图片' if way == 'media' else '附件')
            with tempfile.TemporaryDirectory() as temp:
                path = Path(temp) / 'out' / attachments.clean_name(name)
                path.parent.mkdir()
                if way == 'file':
                    client.download_file(key, path)
                else:
                    client.download(msg.group_id, msg.external_id, key, path)
                if not path.is_file():  # 有的版本把输出当目录、按资源编号起名
                    found = [p for p in path.parent.rglob('*') if p.is_file()]
                    if len(found) != 1:
                        raise ValueError('钉钉没有返回文件')
                    path = found[0]
                limit = attachments.max_bytes(msg.msg_type == MessageType.VIDEO)
                if path.stat().st_size > limit:
                    raise attachments.AttachmentTooLarge(f'文件超过 {limit // (1024 * 1024)}MB')
                att = attachments.save(session, path.read_bytes(), name, 'channel', limit=limit)
            msg.attachment_id, msg.media_error = att.id, None
            session.commit()
            if settings.media_extract_enabled:
                from app.ai import media as ai_media, worker
                att.extract_status = 'pending'
                session.commit()
                worker.submit(ai_media.run, att.id)
            return True
        except Exception as exc:
            session.rollback()
            msg = session.get(Message, message_id)
            # 群里客户发的文件存在客户企业的钉盘，小易所在的组织拿不到（12-04 实测 forbidden.accessDenied）
            msg.media_error = CROSS_ORG if '跨组织' in str(exc) else f'下载失败：{exc}'
            session.commit()
            log.warning('钉钉媒体下载失败 message=%s: %s', message_id, exc)
            return False


def repair_text_media(days=30):
    """以前钉钉的图片、文件、语音存成了一段原文（「[文件] 名字 fileId: …」）：后台启动时补一次。

    改成图片、文件的样子并下载；这一轮的 AI 建议还没处理的重新生成。只动还带着下载编号原文的消息，重复跑没关系。
    工作台自己发出去的文件已经挂着附件，只把文字改干净。
    """
    since = datetime.now(timezone.utc) - timedelta(days=days)
    fixed = []
    with db.SessionLocal() as session:
        rows = session.scalars(select(Message).where(
            Message.channel == Channel.DINGTALK, Message.sent_at >= since,
            or_(Message.content.contains('mediaId='), Message.content.contains('fileId:')))).all()
        for msg in rows:
            # 工作台自己发出去的：原始数据是发送记录，按存下的文字认
            n = None if (msg.raw or {}).get('source') == 'workbench' else events.normalize(msg.raw or {}, 'history')
            if n:
                typ, content = events.content_of(n)
            elif parsed := events.parse_text(msg.content):
                typ, content = events.message_type(parsed[0]), parsed[1]
            else:
                continue
            if (typ, content) != (msg.msg_type, msg.content):
                msg.msg_type, msg.content = typ, content
                fixed.append(msg.id)
        session.commit()
    targets = []
    for message_id in fixed:
        with db.SessionLocal() as session:
            msg = session.get(Message, message_id)
            want = msg.attachment_id is None and wants_media(msg)
        if want:
            fetch(message_id)
        if (target := _open_round(message_id)) and target not in targets:
            targets.append(target)
    if fixed:
        from app.ai import worker
        for target in targets:
            worker.regenerate(target)
        log.info('钉钉存成原文的图片、文件已补好 %d 条，重新生成建议 %d 条', len(fixed), len(targets))
    return len(fixed)


def _open_round(message_id):
    """这条消息所在一轮的建议还没人处理（生成好或失败）：返回要重新生成的那条消息。"""
    from app.ai.worker import ACTIVE
    with db.SessionLocal() as session:
        sug = session.scalar(select(Suggestion).where(Suggestion.message_id == message_id))
        seen = set()
        while sug is not None and sug.status == SuggestionStatus.MERGED and sug.merged_into and sug.id not in seen:
            seen.add(sug.id)
            sug = session.get(Suggestion, sug.merged_into)
        return sug.message_id if sug is not None and sug.status in ACTIVE else None
