"""泡泡群名和发言人姓名：事件里只有群号和邮箱，缺了就用机器人接口查来补上；管理员填过的不改。"""
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import select, update

from app import db
from app.channels.popo import client, events
from app.channels.popo.ids import is_p2p
from app.models import Channel, GroupName, Message, SyncCursor

log = logging.getLogger(__name__)
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='popo-directory')
EVERY = 600  # 同一个群最多十分钟查一次
_lock = threading.Lock()
_asked = {}


def check(session, msg):
    """群里来了新消息：缺群名或缺发言人姓名就到后台查。"""
    if is_p2p(msg.group_id):
        return
    if session.get(GroupName, (Channel.POPO, msg.group_id)) and events.known_name(session, msg.sender_id):
        return
    with _lock:
        if time.monotonic() - _asked.get(msg.group_id, float('-inf')) < EVERY:
            return
        _asked[msg.group_id] = time.monotonic()
    _executor.submit(refresh, msg.group_id)


def refresh(group_id):
    for step in (_fill_name, _fill_senders):  # 两个接口分别开通，一个查不了不影响另一个
        try:
            with db.SessionLocal() as session:
                step(session, group_id)
        except Exception as exc:
            log.warning('泡泡群资料没查到 step=%s error=%s code=%s', step.__name__, type(exc).__name__, getattr(exc, 'code', None))


def _fill_name(session, group_id):
    if session.get(GroupName, (Channel.POPO, group_id)):
        return
    name = client.group_name(group_id)[:256]
    if not name:
        return
    session.add(GroupName(channel=Channel.POPO, group_id=group_id, name=name))
    session.execute(update(Message).where(Message.channel == Channel.POPO, Message.group_id == group_id)
                    .values(group_name=name))
    session.commit()


def _fill_senders(session, group_id):
    senders = session.scalars(select(Message.sender_id).distinct().where(
        Message.channel == Channel.POPO, Message.group_id == group_id, Message.sender_id.contains('@'))).all()
    missing = [s for s in senders if not events.known_name(session, s)]
    if not missing:
        return
    members = client.group_members(group_id)
    for sender in missing:
        name = members.get(sender, '')[:128]
        if name:
            session.add(SyncCursor(key=events.name_key(sender), value=name))
            session.execute(update(Message).where(Message.channel == Channel.POPO, Message.sender_id == sender)
                            .values(sender_name=name))
    session.commit()
