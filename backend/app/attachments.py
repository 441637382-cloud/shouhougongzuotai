"""附件存储：文件按 id 存在 settings.attachment_dir 下，数据库只记元信息。"""

import hashlib
import mimetypes
import uuid
from pathlib import Path

from sqlalchemy.orm import Session

from app.config import settings
from app.models import Attachment

# 常见图片的文件头，渠道下载的图片没有扩展名，靠它判断类型
_MAGIC = [(b"\xff\xd8\xff", "image/jpeg", ".jpg"), (b"\x89PNG", "image/png", ".png"),
          (b"GIF8", "image/gif", ".gif"), (b"BM", "image/bmp", ".bmp")]


class AttachmentTooLarge(Exception):
    pass


MB = 1024 * 1024

# 各渠道能发出的单个文件上限（MB），超了渠道接口会拒收。企业微信是发送电脑在客户端里粘贴发送，
# 客户端能发的文件比工作台上传上限大，不另设。前端 web/src/fileLimits.ts 里有同一份，改了两边一起改
SEND_LIMIT_MB = {
    "popo": {"file": 0, "image": 5},  # 泡泡公用账号的接口只能发文字和图片，图片不超过 5MB
    "feishu": {"file": 30, "image": 10},  # 飞书开放平台：上传文件不超过 30MB，上传图片不超过 10MB
}
CHANNEL_NAME = {"wecom": "企业微信", "dingtalk": "钉钉", "feishu": "飞书", "popo": "泡泡"}


def max_bytes(video: bool = False) -> int:
    """后台下载客户发来的图片、文件、视频的单个上限。"""
    return (settings.video_max_mb if video else settings.attachment_max_mb) * MB


def wecom_file_bytes() -> int:
    """企微单独发送的普通文件，其他渠道和图文附件仍用原上限。"""
    current = max_bytes()
    return max(50 * MB, current) if current > 0 else current  # 保留显式禁用


def upload_max_bytes() -> int:
    """同事在工作台上传、要发到群里的单个文件上限。"""
    return settings.upload_max_mb * MB


def size_text(size: int) -> str:
    return f"{size / MB:.1f}MB" if size >= MB else f"{max(1, round(size / 1024))}KB"


def send_limit_problem(channel: str, filename: str, size: int, is_image: bool) -> str | None:
    """这个文件在这个渠道发不出去时，给人看的原因；发得出去返回 None。"""
    limits = SEND_LIMIT_MB.get(str(getattr(channel, "value", channel)))
    if not limits:
        return None
    kind = "image" if is_image else "file"
    if size <= limits[kind] * MB:
        return None
    if not limits[kind]:
        return f"「{filename}」发不了：泡泡这边只能发文字和图片。请截图发，或改发网盘链接"
    what = "图片" if is_image else "文件"
    name = CHANNEL_NAME.get(str(getattr(channel, "value", channel)), "这个渠道")
    return (f"「{filename}」有 {size_text(size)}，{name}群里最多只能发 {limits[kind]}MB 的{what}。"
            "请压缩或拆开后再发，或改发网盘链接")


def path_of(att_id: uuid.UUID) -> Path:
    return Path(settings.attachment_dir) / att_id.hex


def sniff(data: bytes, filename: str) -> tuple[str, str]:
    """返回 (mime, 文件名)。没有扩展名的图片按文件头补上扩展名。"""
    for magic, mime, ext in _MAGIC:
        if data.startswith(magic):
            if not Path(filename).suffix:
                filename += ext
            return mime, filename
    if data[4:8] == b"ftyp":  # MP4 / MOV 视频
        mime, ext = ("video/quicktime", ".mov") if data[8:12] == b"qt  " else ("video/mp4", ".mp4")
        return mime, filename if Path(filename).suffix else filename + ext
    if data[8:12] == b"WEBP":
        return "image/webp", filename if Path(filename).suffix else filename + ".webp"
    return mimetypes.guess_type(filename)[0] or "application/octet-stream", filename


def clean_name(filename: str) -> str:
    name = Path(filename.replace("\\", "/")).name.strip() or "未命名文件"
    return name[:200]


def save(session: Session, data: bytes, filename: str, source: str, operator: str | None = None,
         limit: int | None = None) -> Attachment:
    """保存附件（调用方负责 commit）。limit 为字节上限，默认 attachment_max_mb。"""
    limit = limit or max_bytes()
    if len(data) > limit:
        raise AttachmentTooLarge(f"文件超过 {limit // MB}MB")
    mime, filename = sniff(data, clean_name(filename))
    att = Attachment(id=uuid.uuid4(), filename=filename, mime=mime, size=len(data),
                     sha256=hashlib.sha256(data).hexdigest(), source=source, created_by=operator)
    path = path_of(att.id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    session.add(att)
    session.flush()
    return att
