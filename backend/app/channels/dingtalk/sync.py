import logging
from datetime import datetime, timedelta, timezone
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from app import db, ingest, quotes
from app.channels.dingtalk import SELF_SINCE_KEY, events, media
from app.channels.dingtalk.directory import directory
from app.channels.dingtalk.dws import client, DwsError
from app.config import settings
from app.models import Channel, DingTalkChat, Message, MessageType, SendStatus, SendTask, SyncCursor

log = logging.getLogger(__name__)


def now():
    return datetime.now(timezone.utc)


def internal_chat(chat):
    """公司内部群（钉钉群类型 INTERNAL）和「工作通知」会话：里面全是同事或系统通知。

    钉钉消息里没有发言人的企业，收进来同事的话都会被当成客户问题、开会话出建议，所以不设白名单时不收。
    """
    return chat is not None and (chat.external is False or (chat.name or '').startswith('工作通知'))


def receive_allowed(cid, chat=None):
    """设了 DINGTALK_RECEIVE_CHATS 就只收名单里的群（名单里的内部群也收）；没设就收账号所在的全部客户群。"""
    allowed = {x.strip() for x in settings.dingtalk_receive_chats.split(',') if x.strip()}
    if allowed:
        return cid in allowed
    return not internal_chat(chat)


def _ensure_chat(session, cid, title=None):
    chat = session.get(DingTalkChat, cid)
    if chat:
        return chat
    try:
        data = directory.groups().get(cid, {})
    except Exception as exc:
        log.warning('获取钉钉群信息失败 cid=%s: %s', cid, exc)
        data = {}
    # 群列表里查不到类型时当客户群：宁可多收一个群，也不漏客户消息
    chat = DingTalkChat(cid=cid, name=data.get('name') or title, external=data.get('external') is not False,
                        member_count=data.get('member_count'), in_group=True, joined_at=now())
    session.add(chat)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        chat = session.get(DingTalkChat, cid)
    return chat


def receive(session, raw, source='event'):
    n = events.normalize(raw, source)
    if not n or not receive_allowed(n['cid']):
        return False
    if n['recalled']:
        recall_event(session, n['message_id'])
        return False
    chat = _ensure_chat(session, n['cid'], n['title'])
    if not receive_allowed(n['cid'], chat):
        return False
    try:
        members = directory.members(n['cid'], n['sender_id'])
    except Exception as exc:
        log.debug('获取钉钉成员失败 cid=%s: %s', n['cid'], exc)
        members = {}
    data = events.to_message_in(n, chat.name, chat.external, members, quoted_who(session, n))
    member = members.get(n['sender_id']) or {}
    if member.get('corp_id'):
        data.raw['sender_corp_id'] = member['corp_id']
    msg, created = ingest.ingest(session, data)
    if created and media.wants_media(msg):
        media.submit(msg.id)
    return created


def quoted_who(session, n):
    """被引用的那条在工作台里的发送人名字（群昵称，和聊天记录里显示的一致）；没收过那条返回 None。"""
    q = n.get('quoted')
    if not q or not q['id']:
        return None
    return session.scalar(select(Message.sender_name).where(
        Message.channel == Channel.DINGTALK, Message.group_id == n['cid'], Message.external_id == q['id']))


def backfill_quotes(session):
    """之前收的钉钉引用回复只存了回复本身：按原始报文补上引用（已经补过的跳过），返回补了几条。部署后跑一次。"""
    count = 0
    for msg in session.scalars(select(Message).where(Message.channel == Channel.DINGTALK, Message.msg_type == MessageType.TEXT)):
        quoted = events.quoted_of(msg.raw) if isinstance(msg.raw, dict) else None
        if not quoted or quotes.split_quote(msg.content or ''):
            continue
        n = {'quoted': quoted, 'cid': msg.group_id}
        msg.content = events.with_quote(msg.content or '', quoted, quoted_who(session, n))
        count += 1
    session.commit()
    return count


def recall_event(session, message_id):
    from app.channels.dingtalk.sending import update_recall
    msg = session.scalar(select(Message).where(Message.channel == Channel.DINGTALK, Message.external_id == message_id))
    if not msg:
        return
    msg.recalled_at = msg.recalled_at or now()
    session.flush()
    from app.ai import worker

    worker.after_recall(session, msg)  # 客户撤回的消息不再生成 AI 建议
    for task in session.scalars(select(SendTask).where(SendTask.channel == Channel.DINGTALK,
                            SendTask.group_id == msg.group_id, SendTask.status == SendStatus.SENT)):
        if message_id in (task.external_ids or []):
            update_recall(session, task)
    session.commit()


def sync_chat(session, cid, since=None):
    chat = session.get(DingTalkChat, cid)
    if not chat:
        raise ValueError('钉钉群不存在')
    since = since or now() - timedelta(hours=settings.dingtalk_backfill_hours)
    started = now()
    # 已经收过的不再走一遍入库（回看 24 小时找撤回时，几乎全是收过的）
    known = set(session.scalars(select(Message.external_id).where(
        Message.channel == Channel.DINGTALK, Message.group_id == cid, Message.sent_at >= since - timedelta(minutes=5))))
    count, listed, state, reactions = 0, set(), {}, {}
    for obj in client.list_messages(cid, since, state=state):
        if not any(k in obj for k in ('openConversationId', 'open_conversation_id', 'conversation_id', 'conversationId', 'cid')):
            obj = {**obj, 'conversation_id': cid}
        mid = events.message_id(obj)
        if mid is None:
            state['unidentified'] = True  # 有认不出编号的消息，就说不清哪些还在列表里，这轮不找撤回
        else:
            reactions[mid] = events.reactions_of(obj)
        listed.add(mid)
        if mid in known:
            n = events.normalize(obj, 'history')
            if not (n and n['recalled']):
                continue
        count += bool(receive(session, obj, 'history'))
    update_reactions(session, cid, reactions)
    find_recalls(session, cid, since, listed, state, started)
    chat = session.get(DingTalkChat, cid)
    chat.last_synced_at, chat.last_error = now(), None
    session.commit()
    return count


def update_reactions(session, cid, found):
    """把消息列表里看到的表情回应记到消息上（钉钉按全部群监听收不到表情回应事件，只能每次拉列表时顺带看）。
    只显示在聊天记录里，不算客户回复、不开会话、不动待回复和红数字。found：消息编号 → reactions_of 的结果。"""
    if not found:
        return 0
    changed, ids = 0, list(found)
    for i in range(0, len(ids), 200):
        rows = session.scalars(select(Message).where(
            Message.channel == Channel.DINGTALK, Message.group_id == cid, Message.external_id.in_(ids[i:i + 200]))).all()
        for msg in rows:
            value = found[msg.external_id] or None
            if (msg.reactions or None) != value:
                msg.reactions, msg.reactions_at = value, now()
                changed += 1
    if changed:
        log.info('钉钉群 %s 表情回应有变化 %d 条', cid, changed)
    return changed


def _aware(value):
    return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value


def self_since(session):
    """当前这个钉钉号是什么时候登上的（换号时记下）。消息编号可能按登录号各不相同，换号前收的消息不拿来和列表比。"""
    row = session.get(SyncCursor, SELF_SINCE_KEY)
    try:
        return datetime.fromisoformat(row.value) if row and row.value else None
    except ValueError:
        return None


def find_recalls(session, cid, since, listed, state, started):
    """找出别人在钉钉里撤回了的消息，标上已撤回（和企业微信、飞书一样显示「已撤回」、不再生成 AI 建议）。

    钉钉按全部群监听时收不到撤回事件；拉消息列表时，撤回了的消息被直接拿掉、没有任何标记，
    按消息编号去取又照样能取到原文（12-07 实测）。所以拿库里这段时间的消息和列表对：库里有、列表里没有的就是撤回了。
    只判列表确实拉全了的那一段；刚进来的消息列表里可能还没有，留到下一轮；
    一次对不上一大批（比如换了登录号、消息编号全变了）不像是撤回，不判，只记日志。
    """
    missing, total, doubtful = recall_candidates(session, cid, since, listed, state, started)
    if doubtful:
        log.warning('钉钉群 %s 有 %d/%d 条消息在列表里找不到，不像是撤回，这次不标', cid, len(missing), total)
        return []
    for msg in missing:
        recall_event(session, msg.external_id)
    if missing:
        log.info('钉钉群 %s 发现撤回 %d 条', cid, len(missing))
    return [m.external_id for m in missing]


def recall_candidates(session, cid, since, listed, state, started):
    """库里有、列表里没有、还没标撤回的消息。返回 (这些消息, 比对范围内库里共几条, 是否对不上太多、不像撤回)。"""
    if state.get('unidentified'):
        return [], 0, False
    if state.get('complete'):
        until = started - timedelta(seconds=settings.dingtalk_recall_grace_seconds)
    else:
        until = state.get('last')  # 没拉全：只判到拿到的最后一条之前
    if not until:
        return [], 0, False
    lower = since + timedelta(seconds=1)  # 列表按秒取，边界上那一秒不判
    joined = self_since(session)
    if joined:
        lower = max(lower, joined)
    rows = session.scalars(select(Message).where(
        Message.channel == Channel.DINGTALK, Message.group_id == cid, Message.sent_at > lower, Message.sent_at < until)
        .order_by(Message.sent_at)).all()
    missing = [m for m in rows if m.recalled_at is None and m.external_id not in listed]
    return missing, len(rows), len(missing) > max(5, len(rows) // 2)


def discover(session):
    groups = client.my_groups()
    seen, new = set(), []
    for item in groups:
        cid = item.get('cid')
        if not cid:
            continue
        seen.add(cid)
        chat = session.get(DingTalkChat, cid)
        if not chat:
            chat = DingTalkChat(cid=cid, in_group=True, joined_at=now(), external=True)  # 类型不明当客户群
            session.add(chat)
            new.append(cid)
        elif not chat.in_group:
            chat.in_group, chat.left_at = True, None
        if item.get('name'):
            chat.name = item['name']
        if item.get('external') is not None:
            chat.external = bool(item['external'])
        chat.member_count = item.get('member_count')
    for chat in session.scalars(select(DingTalkChat).where(DingTalkChat.in_group.is_(True))).all():
        if chat.cid not in seen:
            chat.in_group, chat.left_at = False, now()
    session.commit()
    for cid in new:
        if receive_allowed(cid, session.get(DingTalkChat, cid)):
            try:
                sync_chat(session, cid)
            except Exception as exc:
                _record_error(session, cid, exc)
    return new


def _record_error(session, cid, exc):
    session.rollback()
    chat = session.get(DingTalkChat, cid)
    if chat:
        chat.last_error = str(exc)
        session.commit()
    log.warning('钉钉群同步失败 cid=%s: %s', cid, exc)


def _sync_groups(deep):
    from app.channels.dingtalk import listener
    if not settings.dingtalk_enabled or not listener.status()['logged_in']:
        return
    errors, successes = [], 0
    with db.SessionLocal() as session:
        if deep:
            try:
                discover(session)
            except Exception as exc:
                if not (isinstance(exc, DwsError) and listener.check_auth(exc)):
                    listener._state.update(detail=str(exc), poll_ok=False)
                return
        chats = session.scalars(select(DingTalkChat).where(DingTalkChat.in_group.is_(True))).all()
        for chat in chats:
            cid = chat.cid
            if not receive_allowed(cid, chat):
                continue
            last = _aware(session.scalar(select(func.max(Message.sent_at)).where(Message.channel == Channel.DINGTALK, Message.group_id == cid)))
            joined = _aware(chat.joined_at)
            if not deep and not ((last and last >= now() - timedelta(hours=2)) or (joined and joined >= now() - timedelta(hours=1))):
                continue
            since = (last - timedelta(minutes=2)) if last else now() - timedelta(hours=settings.dingtalk_backfill_hours)
            if deep:
                # 对账回看整个能撤回的时间段，顺带找撤回
                since = now() - timedelta(hours=settings.dingtalk_recall_window_hours)
            elif last:
                # 每分钟这轮：有人说话的群回看最近一段，撤回的一两分钟内就能标上
                since = min(since, now() - timedelta(minutes=settings.dingtalk_recall_recent_minutes))
            try:
                sync_chat(session, cid, since)
                successes += 1
            except Exception as exc:
                errors.append(exc)
                _record_error(session, cid, exc)
    if (errors and not successes and all(isinstance(e, DwsError) and (e.auth or e.suspect) for e in errors)
            and listener.check_auth(errors[-1])):
        return
    if not errors or successes:
        listener._state.update(poll_ok=True, detail=None)
    else:
        listener._state.update(poll_ok=False, detail=str(errors[-1]))


def poll():
    _sync_groups(False)


def reconcile():
    from app.channels.dingtalk import listener
    # 启动时 dws 一时没响应会停在未登录；没确认失效就每轮再试，确认失效的等人重新登录
    state = listener.status()
    if settings.dingtalk_enabled and not state['logged_in'] and not state['expired']:
        listener.start()
    _sync_groups(True)
