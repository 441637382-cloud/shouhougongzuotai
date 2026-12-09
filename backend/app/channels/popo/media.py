"""在后台下载泡泡截图和文件；临时文件地址绝不保存或输出。"""
import logging
import re
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from app import attachments, db, popo_feedback
from app.channels.popo import client
from app.config import settings
from app.models import Message

log = logging.getLogger(__name__)
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix='popo-media')


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def media_info(msg):
    data = (msg.raw or {}).get('eventData') or {}
    _, images = popo_feedback.clean(str(data.get('notify') or ''))
    match = re.search(r'#img(\d+)$', msg.external_id)
    index = int(match.group(1)) if match else 0
    if index < len(images):
        return 'image', images[index], '图片'
    info = data.get('fileInfo') or {}
    if not match and info.get('fileId'):
        return 'file', info['fileId'], info.get('name') or '文件'
    return None


def submit(message_id):
    _executor.submit(fetch, message_id)


def fetch(message_id):
    with db.SessionLocal() as session:
        msg = session.get(Message, message_id)
        if not msg or msg.attachment_id or msg.recalled_at:
            return bool(msg)
        info = media_info(msg)
        try:
            if not info:
                raise ValueError('没有可下载的内容')
            kind, key, name = info
            url = client.file_download_url(key) if kind == 'file' else key
            limit = attachments.max_bytes()
            opener = urllib.request.build_opener(_NoRedirect())
            with opener.open(urllib.request.Request(url), timeout=15) as response:
                if kind == 'image' and not response.headers.get('Content-Type', '').lower().startswith('image/'):
                    raise ValueError('图片类型无效')
                data = response.read(limit + 1)
            if len(data) > limit:
                raise ValueError('附件超过大小限制')
            att = attachments.save(session, data, name, 'channel', limit=limit)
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
            if msg:
                msg.media_error = '下载失败，请检查文件或网络'
                session.commit()
            log.warning('泡泡媒体下载失败 message=%s error=%s', message_id, type(exc).__name__)
            return False
