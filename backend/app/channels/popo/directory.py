"""泡泡群名：事件里只有群号，缺群名就用公用账号查来补上；管理员填过的不改。"""
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import update

from app import db
from app.channels.popo import client
from app.channels.popo.ids import is_p2p
from app.models import Channel, GroupName, Message

log = logging.getLogger(__name__)
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='popo-directory')
EVERY = 600  # 同一个群最多十分钟查一次
_lock = threading.Lock()
_asked = {}


def check(session, msg):
    """群里来了新消息，还没有群名就到后台查。"""
    if is_p2p(msg.group_id) or session.get(GroupName, (Channel.POPO, msg.group_id)):
        return
    with _lock:
        if time.monotonic() - _asked.get(msg.group_id, float('-inf')) < EVERY:
            return
        _asked[msg.group_id] = time.monotonic()
    _executor.submit(refresh, msg.group_id)


def refresh(group_id):
    try:
        name = client.group_name(group_id)[:256]
        with db.SessionLocal() as session:
            if not name or session.get(GroupName, (Channel.POPO, group_id)):
                return
            session.add(GroupName(channel=Channel.POPO, group_id=group_id, name=name))
            session.execute(update(Message).where(Message.channel == Channel.POPO, Message.group_id == group_id)
                            .values(group_name=name))
            session.commit()
    except Exception as exc:
        log.warning('泡泡群名没查到 error=%s code=%s', type(exc).__name__, getattr(exc, 'code', None))
