"""建议耗时事件。仅在现有运维日志里用消息 UUID 的短摘要关联，不记录身份或正文。"""
import hashlib
import json
import logging
from datetime import timezone
from time import time_ns

log = logging.getLogger(__name__)


def key(mid):
    return hashlib.sha256(b"suggestion-v1:" + mid.bytes).hexdigest()[:24]


def micros(stamp):
    utc = stamp.astimezone(timezone.utc) if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
    return int(utc.timestamp()) * 1_000_000 + utc.microsecond


def event(kind, mid, **fields):
    # 统计异常不能中止生成或导致业务重试。
    try:
        row = dict(event=kind, key=key(mid), at=time_ns() // 1000, **fields)
        log.info("suggest_latency %s", json.dumps(row, separators=(",", ":")))
    except Exception:
        pass


def queued(msg, wait):
    event("queued", msg.id, received=micros(msg.received_at), media=msg.msg_type.value, wait=wait)


def completed(sug, messages, failed):
    # 仅在提交成功后记录，避免把模型返回或失败回滚记成可展示。
    kind = "failed" if failed else "auto" if sug.auto_dismissed else "ready" if sug.content else "empty"
    event(kind, sug.message_id, version=micros(sug.updated_at),
          inputs=[key(m.id) for m in messages],
          first=min(micros(m.received_at) for m in messages),
          last=max(micros(m.received_at) for m in messages),
          media=sorted({m.msg_type.value for m in messages}))
