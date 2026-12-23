import logging
import time
from datetime import datetime, timedelta, timezone
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from app import db, ingest, quotes, send_queue
from app.channels.feishu import events, media, usage
from app.channels.feishu import client as clientmod
from app.channels.feishu.directory import directory
from app.config import settings
from app.models import Channel, FeishuChat, Message, MessageType, SendStatus, SendTask, SyncCursor

log = logging.getLogger(__name__)


def now():
    return datetime.now(timezone.utc)


def receive_allowed(chat_id):
    allowed = {x.strip() for x in settings.feishu_receive_chats.split(',') if x.strip()}
    return not allowed or chat_id in allowed


class _KnownMessage:
    """已经收过的消息重放时用：不查群名和成员，免得每次对账都占飞书接口额度。"""
    def chat(self, chat_id):
        return None, False

    def members(self, chat_id, member=None):
        return {}


class _Lookup:
    """查群名和发言人；飞书查不了时（比如本月接口额度用完）用工作台里存着的，消息照收不丢。"""
    def __init__(self, session):
        self.session = session

    def chat(self, chat_id):
        try:
            return directory.chat(chat_id)
        except Exception as exc:
            log.warning('查飞书群信息失败，用已存的 chat=%s: %s', chat_id, exc)
            chat = self.session.get(FeishuChat, chat_id)
            return (chat.name, bool(chat.external)) if chat else (None, False)

    def members(self, chat_id, member=None):
        try:
            return directory.members(chat_id, member)
        except Exception as exc:
            log.warning('查飞书群成员失败，用已存的 chat=%s: %s', chat_id, exc)
            name = self.session.scalar(select(Message.sender_name).where(
                Message.channel == Channel.FEISHU, Message.sender_id == member, Message.sender_name.is_not(None))
                .order_by(Message.sent_at.desc()).limit(1)) if member else None
            return {member: name} if name else {}


def receive(session, event):
    message = (event.get('event', event).get('message') or {})
    if message.get('chat_id') and not receive_allowed(message['chat_id']):
        return False
    known = message.get('message_id') and session.scalar(select(Message.id).where(
        Message.channel == Channel.FEISHU, Message.external_id == message['message_id']))
    data = events.to_message_in(event, _KnownMessage() if known else _Lookup(session))
    if not data:
        return False
    if message.get('parent_id') and data.msg_type == MessageType.TEXT:
        # 群里的引用回复：飞书只给被引用消息的编号。按企业微信引用的写法拼在前面，会话页显示成引用、点一下能跳过去。
        # 被引用的那条早于工作台收消息的范围（没收进来）时就不拼。
        quoted = session.scalar(select(Message).where(Message.channel == Channel.FEISHU,
                                                      Message.external_id == message['parent_id']))
        data.content = quotes.with_prefix(quoted, data.content, when=False)
    msg, created = ingest.ingest(session, data)
    if created:
        from app.channels.feishu import listener
        listener._state['last_event_at'] = now()
        if media.wants_media(msg):
            media.submit(msg.id)
    return created


def rerender(session, msg):
    """按收到时存的原始消息重新算一遍显示的文字（打码名换成真名后用）。改了返回 True。工作台自己发的不动。"""
    raw = msg.raw or {}
    message = (raw.get('event', raw) or {}).get('message') or {}
    if raw.get('source') == 'workbench' or not message.get('message_id'):
        return False
    from app.channels.feishu.names import display
    typ, content = events.content_of(message, display)
    if message.get('parent_id') and typ == MessageType.TEXT:
        quoted = session.scalar(select(Message).where(Message.channel == Channel.FEISHU,
                                                      Message.external_id == message['parent_id']))
        content = quotes.with_prefix(quoted, content, when=False)
    if content == msg.content:
        return False
    msg.content = content
    return True


def apply_alias(session, open_id, old_names):
    """管理员给打码的人填了真名：他说过的话改发言人名字；提到他（@、引用他的话）的消息按原始消息重算文字。
    old_names：他以前显示的名字（打码名、上次填的名字），只重算文字里出现过这些名字的消息。返回改了几条。"""
    from app.channels.feishu.names import display
    changed = 0
    for msg in session.scalars(select(Message).where(Message.channel == Channel.FEISHU, Message.sender_id == open_id)):
        name = display(open_id, msg.sender_name)
        if name != msg.sender_name:
            msg.sender_name, changed = name, changed + 1
    session.flush()  # 引用前缀里用的是被引用那条的发言人名字，先改好
    olds = [n for n in {*old_names} if n]
    if olds:
        from sqlalchemy import or_
        hits = session.scalars(select(Message).where(Message.channel == Channel.FEISHU,
                                                     or_(*[Message.content.contains(n) for n in olds]))
                               .order_by(Message.sent_at))
        changed += sum(rerender(session, msg) for msg in hits)
    return changed


def recall_event(session, message_id):
    msg = session.scalar(select(Message).where(Message.channel == Channel.FEISHU, Message.external_id == message_id))
    if not msg:
        return
    msg.recalled_at = msg.recalled_at or now()
    from app.ai import worker

    worker.after_recall(session, msg)  # 客户撤回的消息不再生成 AI 建议
    for task in session.scalars(select(SendTask).where(SendTask.channel == Channel.FEISHU,
                                                       SendTask.group_id == msg.group_id,
                                                       SendTask.status == SendStatus.SENT)):
        if message_id in (task.external_ids or []):
            send_queue.update_feishu_recall(session, task)
    session.commit()


def sync_chat(session, chat_id, start=None, fresh=None):
    """拉这个群从 start 起的历史消息，返回新收进来几条。fresh：传个列表进来，新收的真人消息的发送时间放进去。"""
    chat = session.get(FeishuChat, chat_id)
    if chat is None:
        raise ValueError('飞书群不存在')
    client = clientmod.get_client(chat.app_id)
    if not client:
        raise ValueError('飞书未配置')
    start = start or now() - timedelta(hours=settings.feishu_backfill_hours)
    tenant = own_tenant(session, chat.app_id, client)
    count = 0
    for item in client.list_messages(chat_id, start.timestamp(), now().timestamp()):
        if item.get('deleted'):
            # 轮询模式收不到撤回事件：历史接口里标了已撤回的，工作台里也标成撤回（没收过的就不收了）
            if session.scalar(select(Message.id).where(Message.channel == Channel.FEISHU, Message.external_id == item.get('message_id'),
                                                       Message.recalled_at.is_(None))):
                recall_event(session, item.get('message_id'))
            continue
        sender = item.get('sender') or {}
        # 历史接口与事件的消息结构略有不同。
        event = {'header': {'tenant_key': tenant}, 'event': {'sender': {
            'sender_id': {'open_id': sender.get('id') or sender.get('open_id') or ''},
            'sender_type': sender.get('sender_type') or sender.get('type'), 'tenant_key': sender.get('tenant_key')},
            'message': {**item, 'chat_id': chat_id, 'chat_type': 'group'}}}
        if receive(session, event):
            count += 1
            if fresh is not None and event['event']['sender']['sender_type'] == 'user':
                fresh.append(datetime.fromtimestamp(int(item['create_time']) / 1000, timezone.utc))
    chat = session.get(FeishuChat, chat_id)
    chat.last_synced_at, chat.last_error = now(), None
    session.commit()
    return count


BOT_MEMBERSHIP = ('im.chat.member.bot.added_v1', 'im.chat.member.bot.deleted_v1', 'im.chat.disbanded_v1')


def _ensure_chat(session, chat_id, app_id=None):
    """收到某个群的消息或群事件，说明机器人在群里。进群事件错过了（比如当时工作台没开）就在这里补登记，
    不然这个群能收消息却发不了。已登记的群不动，免得晚到的事件把已移出的群又标回「在群里」。"""
    if session.get(FeishuChat, chat_id) is not None:
        return
    chat = FeishuChat(chat_id=chat_id, app_id=app_id or clientmod.primary_app(), bot_in=True, external=False, joined_at=now())
    try:
        chat.name, chat.external = directory.chat(chat_id)
    except Exception as exc:
        chat.last_error = str(exc)
    session.add(chat)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()


def own_tenant(session, app_id, client):
    """本企业的 tenant_key：长连接事件头里有；轮询模式向飞书查一次后存起来。查不到时只能靠同事名单分辨自己人。"""
    from app.channels.feishu.listener import status
    key = 'feishu_tenant_' + (app_id or settings.feishu_app_id)
    cursor = session.get(SyncCursor, key)
    tenant = status().get('tenant_key') or (cursor.value if cursor else None)
    if tenant:
        return tenant
    try:
        tenant = client.tenant_key()
    except Exception as exc:
        log.warning('查不到飞书企业 tenant_key（缺 tenant:tenant:readonly 权限？），同企业的人可能被当成客户: %s', exc)
        return None
    if tenant:
        session.add(SyncCursor(key=key, value=tenant))
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
    return tenant


def handle_event(event_type, event, app_id=None):
    """处理长连接推来的事件；app_id 是推这条事件的机器人，空着就当主应用。"""
    from app.channels.feishu import listener
    data = event.get('event', event)
    app_id = app_id or clientmod.primary_app() or settings.feishu_app_id
    with db.SessionLocal() as session:
        tenant = (event.get('header') or {}).get('tenant_key')
        if tenant:
            key = 'feishu_tenant_' + app_id
            cursor = session.get(SyncCursor, key)
            if not cursor:
                session.add(SyncCursor(key=key, value=tenant))
            else:
                cursor.value = tenant
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
        if event_type == 'im.message.receive_v1':
            message = data.get('message') or {}
            if message.get('chat_type') == 'group' and message.get('chat_id'):
                _ensure_chat(session, message['chat_id'], app_id)
            receive(session, event)
            listener.trust(session, app_id)
            return
        if event_type == 'im.message.recalled_v1':
            recall_event(session, data.get('message_id'))
            return
        chat_id = data.get('chat_id')
        if not chat_id:
            return
        directory.invalidate(chat_id)
        if event_type not in BOT_MEMBERSHIP:
            _ensure_chat(session, chat_id, app_id)
        chat = session.get(FeishuChat, chat_id)
        if chat is None:
            chat = FeishuChat(chat_id=chat_id, app_id=app_id, bot_in=False, external=False)
            session.add(chat)
        if event_type == 'im.chat.member.bot.added_v1':
            if not chat.bot_in or not chat.app_id:
                chat.app_id = app_id
            chat.bot_in, chat.joined_at, chat.left_at = True, now(), None
            session.commit()
            try:
                chat.name, chat.external = directory.chat(chat_id)
                session.commit()
                sync_chat(session, chat_id)
            except Exception as exc:
                session.rollback()
                chat = session.get(FeishuChat, chat_id)
                chat.last_error = str(exc)
                session.commit()
                log.warning('飞书进群同步失败 chat=%s: %s', chat_id, exc)
        elif event_type == 'im.chat.disbanded_v1' or (event_type == 'im.chat.member.bot.deleted_v1' and chat.app_id in (None, app_id)):
            # 另一个机器人还在群里时只是这个机器人走了；下一轮深轮询重拉群列表会把群交给还在的那个
            chat.bot_in, chat.left_at = False, now()
            session.commit()
        elif event_type == 'im.chat.updated_v1':
            name, external = directory.chat(chat_id)
            chat.name, chat.external = name, external
            session.commit()


def discover(session):
    """拉每个机器人所在的群：新群登记上（下一步补拉最近几天的消息），不在列表里的标成已移出。
    返回出错的应用 [(app_id, 错误)]。"""
    errors = []
    for app_id, _ in clientmod.apps():
        client = clientmod.get_client(app_id)
        try:
            items = client.list_chats()
        except Exception as exc:
            session.rollback()
            errors.append((app_id, str(exc)))
            log.warning('拉飞书机器人所在的群失败 app=%s: %s', app_id, exc)
            continue
        seen = set()
        for item in items:
            chat_id = item.get('chat_id')
            if not chat_id or item.get('chat_status') not in (None, '', 'normal'):
                continue
            seen.add(chat_id)
            chat = session.get(FeishuChat, chat_id)
            if chat is None:
                chat = FeishuChat(chat_id=chat_id, app_id=app_id, bot_in=True, joined_at=now(), external=False)
                session.add(chat)
            elif not chat.bot_in or not chat.app_id:
                # 原来那个机器人退群了、这个机器人还在，就改由这个机器人收发
                if not chat.bot_in:
                    chat.joined_at, chat.left_at = now(), None
                chat.bot_in, chat.app_id = True, app_id
            if item.get('name'):
                chat.name = item['name']
            if 'external' in item:
                chat.external = bool(item['external'])
        for chat in session.scalars(select(FeishuChat).where(FeishuChat.app_id == app_id, FeishuChat.bot_in.is_(True))):
            if chat.chat_id not in seen:
                chat.bot_in, chat.left_at = False, now()
        session.commit()
    return errors


_last_deep = None  # 还没做过深轮；不能用 0：time.monotonic() 是开机时长，刚开机几分钟内会小于间隔
_last_poll = None
_deep_errors = []


def _deep_due():
    return _last_deep is None or time.monotonic() - _last_deep >= max(settings.feishu_reconcile_minutes, 1) * 60


def due():
    """该不该去查一次飞书。只看内存，不联网。三种情况：到了补漏的时间；长连接刚连上（补断开期间的消息）；
    有机器人只能靠轮询、且离上一轮够久了。本月接口额度用完时先停着。"""
    from app.channels.feishu import listener
    if usage.paused():
        return False
    if _deep_due() or any(c.get('connected') and c.get('catch_up') for c in listener._conns.values()):
        return True
    return bool(clientmod.polled_apps()) and (
        _last_poll is None or time.monotonic() - _last_poll >= max(settings.feishu_poll_seconds, 5))


def _missed(app_id, fresh):
    """长连接连着时发的消息、过了一分钟还没推过来，是补漏才收到的：说明推送靠不住。"""
    from app.channels.feishu import listener
    since = (listener._conns.get(app_id) or {}).get('since')
    return bool(since) and any(since + timedelta(seconds=30) < at < now() - timedelta(seconds=60) for at in fresh)


def reconcile():
    """轮询的机器人：这就是收消息的主流程（每 feishu_poll_seconds 秒一轮）。
    长连接连着、收得到事件的机器人：它的群只在深轮里、和刚重新连上时补漏。
    每 feishu_reconcile_minutes 分钟做一次「深」的：重拉群列表、回看 24 小时内的消息找撤回。"""
    global _last_deep, _last_poll, _deep_errors
    from app.channels.feishu import listener
    if not clientmod.apps():
        return
    deep = _deep_due()
    _last_poll = time.monotonic()
    failed = []
    with db.SessionLocal() as session:
        if deep:
            _deep_errors = []
            for app_id, _ in clientmod.apps():
                info = listener.bot(app_id)
                if info.get('error'):
                    _deep_errors.append((app_id, info['error']))
            _deep_errors += discover(session)
            _last_deep = time.monotonic()
        live = set(listener.live_apps())
        catch_up = {a for a, c in listener._conns.items() if c.get('connected') and c.pop('catch_up', False)}
        rows = [(c, app_id) for c, app_id in session.execute(select(FeishuChat.chat_id, FeishuChat.app_id).where(FeishuChat.bot_in.is_(True)))
               if receive_allowed(c) and (deep or app_id not in live or app_id in catch_up)]
        ids = [c for c, _ in rows]
        for chat_id, app_id in rows:
            try:
                last = session.scalar(select(func.max(Message.sent_at)).where(Message.channel == Channel.FEISHU, Message.group_id == chat_id))
                if last and last.tzinfo is None:
                    last = last.replace(tzinfo=timezone.utc)
                start = None
                if last:
                    # 从最后一条消息和上次查完的时间里早的那个接着查：长连接断开又连上时，后到的消息不能把中间漏的盖过去
                    synced = session.get(FeishuChat, chat_id).last_synced_at
                    if synced and synced.tzinfo is None:
                        synced = synced.replace(tzinfo=timezone.utc)
                    start = min(last, synced or last) - timedelta(minutes=2)
                    if deep and last > now() - timedelta(hours=24):
                        start = min(start, now() - timedelta(hours=24))
                fresh = []
                sync_chat(session, chat_id, start, fresh)
                if last and app_id in live and _missed(app_id, fresh):
                    log.warning('飞书长连接漏推了消息，改回轮询直到再收到事件 app=%s chat=%s 条数=%s', app_id, chat_id, len(fresh))
                    listener.distrust(session, app_id)
            except Exception as exc:
                session.rollback()
                chat = session.get(FeishuChat, chat_id)
                if chat:
                    chat.last_error = str(exc)
                    session.commit()
                failed.append(str(exc))
                log.warning('飞书群对账失败 chat=%s: %s', chat_id, exc)
    errors = [f'{a}: {e}' for a, e in _deep_errors]
    if ids and len(failed) == len(ids):
        errors.append(f'所有群都拉取失败：{failed[-1]}')
    listener._state.update(poll_ok=not errors, poll_error='；'.join(errors) or None)
