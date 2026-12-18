import time

from sqlalchemy import select
from app.channels.base import ChannelAdapter
from app.models import Channel, SyncCursor

# sync_cursors.value 只有 128 位，企微会话存档的游标也在这张表，不改列类型；本账号身份拆成三个短值分开存
_SELF_KEYS = {'open_dingtalk_id': 'dingtalk_self_id', 'user_name': 'dingtalk_self_name', 'corp_id': 'dingtalk_corp_id'}
# 换了登录号的时间（ISO 格式）。找撤回只拿这之后收的消息和列表比：消息编号可能按登录号各不相同
SELF_SINCE_KEY = 'dingtalk_self_since'


# 不带 session 查的（逐条判断消息是不是我方发的）几秒内用同一份：打开一个钉钉群要判断上百次，
# 每次另开连接查一遍库（12-18 一次 0.15 秒）。换登录号时本进程会马上清掉；别的进程换的最晚这么久后跟上
SELF_CACHE_SECONDS = 10.0
_self_cache = None  # (连的哪个库, 取到的时间, 结果)


def self_info(session=None):
    global _self_cache
    from app import db
    if session is None:
        hit = _self_cache
        if hit is not None and hit[0] is db.SessionLocal and time.monotonic() - hit[1] < SELF_CACHE_SECONDS:
            return dict(hit[2])
        with db.SessionLocal() as s:
            info = self_info(s)
        _self_cache = (db.SessionLocal, time.monotonic(), info)
        return dict(info)
    rows = {r.key: r.value for r in session.scalars(select(SyncCursor).where(SyncCursor.key.in_(_SELF_KEYS.values())))}
    return {name: rows[key] for name, key in _SELF_KEYS.items() if rows.get(key)}


def _forget_self():
    global _self_cache
    _self_cache = None


def save_self(info):
    from datetime import datetime, timezone
    from app import db
    with db.SessionLocal() as session:
        new_id = str(info.get('open_dingtalk_id') or '')[:128]
        old = session.get(SyncCursor, _SELF_KEYS['open_dingtalk_id'])
        # 退出登录会删掉本账号编号（old 为空），再登上就当换了号；查编号失败存过空值的不算换号
        if new_id and (old is None or (old.value and old.value != new_id)):
            since = session.get(SyncCursor, SELF_SINCE_KEY)
            value = datetime.now(timezone.utc).isoformat()
            if since:
                since.value = value
            else:
                session.add(SyncCursor(key=SELF_SINCE_KEY, value=value))
        for name, key in _SELF_KEYS.items():
            value = str(info.get(name) or '')[:128]
            row = session.get(SyncCursor, key)
            if row:
                row.value = value
            else:
                session.add(SyncCursor(key=key, value=value))
        session.commit()
    _forget_self()


def clear_self(session):
    _forget_self()
    for key in _SELF_KEYS.values():
        row = session.get(SyncCursor, key)
        if row:
            session.delete(row)


def is_internal(raw, sender_id='', name=None):
    """我方还是客户。消息里笼统的 corpId 可能是本账号自己的企业，不能当发言人的；判断不了一律当客户，宁可多出一条建议也不漏客户消息。"""
    from app import colleagues
    from app.channels.dingtalk.dws import pick
    raw = raw or {}
    if raw.get('source') == 'workbench':
        return True
    me = self_info()
    if sender_id and sender_id == me.get('open_dingtalk_id'):
        return True
    # 群成员编号（memberDingtalkId）和 openDingTalkId 不是一种编号（12-02 实测），本账号自己发的再按昵称认一次
    nick = pick(raw, 'senderNick', 'senderName', 'sender_nick', 'sender_name')
    if isinstance(nick, str) and nick and nick == me.get('user_name'):
        return True
    # 同事名单是人工登记的，用来纠正被当成客户的人，优先于企业比对
    if sender_id and colleagues.is_colleague(Channel.DINGTALK, sender_id, name):
        return True
    corp = pick(raw, 'senderCorpId', 'sender_corp_id')
    return bool(corp and me.get('corp_id') and corp == me['corp_id'])


class DingTalkAdapter(ChannelAdapter):
    channel = Channel.DINGTALK

    async def parse(self, request):
        raise NotImplementedError('钉钉消息由 dws 事件进程接收')

    def is_customer(self, message):
        return not is_internal(message.raw, message.sender_id, message.sender_name)

    def sender_kind(self, message):
        return 'external' if self.is_customer(message) else 'internal'
