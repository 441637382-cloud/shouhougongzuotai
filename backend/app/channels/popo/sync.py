"""泡泡入库、撤回和编辑。"""
import logging
import re
from datetime import datetime, timezone
from types import SimpleNamespace
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from app import db, ingest, popo, quotes, popo_feedback
from app.config import settings
from app.channels.popo import client, directory, events, media
from app.channels.popo.ids import is_p2p, p2p_id
from app.models import Channel, Message, MessageType, PopoGroup, SyncCursor

log = logging.getLogger(__name__)
_subscribed = set()


def _now():
    return datetime.now(timezone.utc)


def _subscribe_all(session, group_id):
    """群里有人 @ 公用账号、这个群还没收全部消息：给它订上，之后没 @ 的也进来。每个群每次启动最多订一次。"""
    group = session.get(PopoGroup, group_id)
    if not group or group.all_messages or group_id in _subscribed:
        return
    _subscribed.add(group_id)
    try:
        client.subscribe_teams([group_id])
    except popo.PopoError as exc:
        _subscribed.discard(group_id)
        log.warning('泡泡群订全部消息失败 group=%s %s', group_id, exc)
        return
    group.all_messages = True  # 订上就算：泡泡群页显示「收全部消息」，不用等到有人没 @ 说话


def reconcile_subscriptions():
    """和平台对一遍：收过消息的群都要订上全部消息，平台那边没有的补订；订上的在泡泡群页显示「收全部消息」。

    平台不推「被拉进群」，也没有查公用账号在哪些群的接口：新群要等第一条 @ 它的消息才知道，那时当场订上（_subscribe_all）。
    """
    subscribed = {str(t) for item in client.subscriptions() for t in item.get('teams') or []}
    added, failed = [], []
    with db.SessionLocal() as session:
        groups = session.scalars(select(PopoGroup)).all()
        for group in groups:
            if group.group_id in subscribed or not group.group_id.isdigit():
                continue
            try:
                client.subscribe_teams([group.group_id])
                added.append(group.group_id)
            except popo.PopoError as exc:  # 账号已不在群里之类，下次再试
                failed.append(group.group_id)
                log.warning('泡泡群补订全部消息失败 group=%s %s', group.group_id, exc)
        for group in groups:
            if (group.group_id in subscribed or group.group_id in added) and not group.all_messages:
                group.all_messages = True
        session.commit()
    if added or failed:
        log.info('泡泡群订阅对账：补订 %s，没订上 %s', added, failed)
    return added, failed


def note_group(session, group_id, all_messages=False):
    if not group_id or is_p2p(group_id) or not group_id.isdigit():
        return True
    group = session.get(PopoGroup, group_id)
    if not group:
        group = PopoGroup(group_id=group_id, last_event_at=_now())
        session.add(group)
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
            group = session.get(PopoGroup, group_id)
    group.last_event_at = _now()
    if all_messages:
        group.all_messages = True
    session.commit()
    return group.receiving


def _quotes(data):
    value = data.get('quoteInfos') or data.get('quoteInfo') or []
    return [value] if isinstance(value, dict) else [q for q in value if isinstance(q, dict)] if isinstance(value, list) else []


def _remember(session, email, name):
    """记下泡泡同事的显示名。泡泡不给按邮箱查名字，只能从引用和 @ 里认；认出来或改了名，这人之前的消息一起改。"""
    email, name = email.strip().lower(), name.strip()[:128]
    if not email or not name or email == client.account() or email.endswith('@app.robot.popo.com'):
        return
    key = events.name_key(email)
    remembered = session.get(SyncCursor, key)
    if remembered and remembered.value == name:
        return
    before = events.display(session, email)
    if remembered:
        remembered.value = name
    else:
        session.add(SyncCursor(key=key, value=name))
    session.flush()
    after = events.display(session, email)
    if after != before:
        session.execute(update(Message).where(Message.channel == Channel.POPO, Message.sender_id == email)
                        .values(sender_name=after))
        session.execute(update(Message).where(Message.channel == Channel.POPO, Message.group_id == p2p_id(email))
                        .values(group_name=after))


def learn_names(session, data):
    """引用里有被引用人的邮箱和名字；@ 只给邮箱，名字在正文「@名字」里：去掉认得的，正好剩一个邮箱和一个名字才对上。"""
    for info in _quotes(data):
        _remember(session, str(info.get('from') or ''), str(info.get('fromUserName') or ''))
    at = list(dict.fromkeys(str(x).strip().lower() for x in data.get('atList') or []))
    at = [x for x in at if x and x != client.account()]
    if not at:
        return
    mentioned = list(dict.fromkeys(re.findall(r'@([^\s@<>，。：:,！？!?]+)', str(data.get('notify') or ''))))
    known = {events.known_name(session, x) for x in at} | {settings.popo_account_name.strip()}
    unknown = [x for x in at if not events.known_name(session, x)]
    left = [n for n in mentioned if n not in known]
    if len(unknown) == 1 and len(left) == 1:
        _remember(session, unknown[0], left[0])


def _content(session, data, text):
    for info in reversed(_quotes(data)):
        email = str(info.get('from') or '').strip().lower()
        name = str(info.get('fromUserName') or '').strip()
        if email and name:
            _remember(session, email, name)
        quoted = session.scalar(select(Message).where(Message.channel == Channel.POPO,
                                                       Message.external_id == str(info.get('uuid') or '')))
        if quoted is None:
            typ, body = events.content_of({'msgType': info.get('msgType') or (171 if info.get('fileName') else 1),
                                           'notify': info.get('notify'), 'fileInfo': {'name': info.get('fileName')}})
            quoted = SimpleNamespace(sender_name=events.display(session, email, name), msg_type=typ,
                                     content=body, attachment=None)
        text = quotes.with_prefix(quoted, text, when=False)
    return text


def receive(session, event):
    learn_names(session, event.get('eventData') or {})  # 先认名字，这条消息的发言人就能显示对
    data = events.to_message_in(event, session)
    plain = events.without_at(event)
    if not data or not note_group(session, data.group_id, plain):
        return False
    if not plain and not is_p2p(data.group_id):
        _subscribe_all(session, data.group_id)
    raw_data = event.get('eventData') or {}
    if str(raw_data.get('msgType')) in ('211', '213'):
        data.content = _content(session, raw_data, data.content)
        session.commit()
    # 群里的机器人（别的系统的通知）只存下来，不算我方已回复，也不要 AI 建议
    robot = data.sender_id.endswith('@app.robot.popo.com')
    store = ingest.save_message if robot else ingest.ingest
    msg, created = store(session, data)
    _, images = popo_feedback.clean(str(raw_data.get('notify') or ''))
    if created:
        directory.check(session, msg)
        if media.media_info(msg):
            media.submit(msg.id)
    for i in range(1, len(images)):
        part = data.model_copy(update={'external_id': f'{data.external_id}#img{i}', 'msg_type': MessageType.IMAGE, 'content': '[图片]'})
        split, new = store(session, part)
        if new:
            media.submit(split.id)
    return created


def _parts(session, uuid):
    # startswith 自动转义特殊字符，避免消息编号中的 % / _ 匹配到其他消息。
    return session.scalars(select(Message).where(Message.channel == Channel.POPO,
        (Message.external_id == uuid) | Message.external_id.startswith(uuid + '#img', autoescape=True))).all()


def _after_workbench_recall(session, msg, uuid):
    from app import send_queue
    from app.models import SendTask
    # 按消息编号核对，兼容回调先于工作台消息元数据写入的情况。
    session.flush()
    tasks = session.scalars(select(SendTask).where(SendTask.channel == Channel.POPO,
                                                   SendTask.group_id == msg.group_id)).all()
    for task in tasks:
        if uuid in (task.external_ids or []):
            send_queue.update_popo_recall(session, task)


def recall_event(session, uuid):
    from app.ai import worker
    for msg in _parts(session, uuid):
        if not msg.recalled_at:
            msg.recalled_at = _now()
            worker.after_recall(session, msg)
        _after_workbench_recall(session, msg, uuid)
    session.commit()


def edit_event(session, event):
    data = event.get('eventData') or {}
    uuid = str(data.get('uuid') or '')
    parts = _parts(session, uuid) if uuid else []
    original = next((p for p in parts if p.external_id == uuid), None)
    if not original:
        return
    typ, content = events.content_of(data)
    content = events.strip_account(content)
    if typ == MessageType.TEXT and content == '[图片]':
        typ = MessageType.IMAGE
    if str(data.get('msgType')) in ('211', '213'):
        content = _content(session, data, content)
    _, images = popo_feedback.clean(str(data.get('notify') or ''))
    old_raw = original.raw or {}
    _, old_images = popo_feedback.clean(str((old_raw.get('eventData') or {}).get('notify') or ''))
    to_fetch = []
    for msg in parts:
        previous = msg.content
        raw = events._safe(event)
        raw['edited_from'] = previous
        msg.raw = raw
        if msg is original:
            msg.content, msg.msg_type = content, typ
            index = 0
        else:
            index = int(msg.external_id.rsplit('#img', 1)[1])
            msg.content = '[图片]'
            if index >= len(images):
                msg.recalled_at = msg.recalled_at or _now()
                from app.ai import worker
                worker.after_recall(session, msg)
        if msg is original and old_images and not images:
            msg.attachment_id, msg.media_error = None, None
        if index < len(images) and (index >= len(old_images) or images[index] != old_images[index]):
            msg.attachment_id, msg.media_error, msg.recalled_at = None, None, None
            to_fetch.append(msg.id)
    session.commit()
    existing = {p.external_id for p in parts}
    for i in range(1, len(images)):
        external_id = f'{uuid}#img{i}'
        if external_id not in existing:
            part = events.to_message_in(event, session)
            if part:
                part = part.model_copy(update={'external_id': external_id, 'msg_type': MessageType.IMAGE, 'content': '[图片]'})
                split, new = ingest.save_message(session, part)
                if new:
                    to_fetch.append(split.id)
    for message_id in to_fetch:
        media.submit(message_id)


def apply_alias(session, sender_id):
    """刷新姓名，再按原始引用数据重算前缀。"""
    changed = 0
    name = events.display(session, sender_id)
    for msg in session.scalars(select(Message).where(Message.channel == Channel.POPO, Message.sender_id == sender_id)):
        if msg.sender_name != name:
            msg.sender_name = name
            changed += 1
    from sqlalchemy import update
    session.execute(update(Message).where(Message.channel == Channel.POPO,
        Message.group_id == p2p_id(sender_id)).values(group_name=name))
    session.flush()
    for msg in session.scalars(select(Message).where(Message.channel == Channel.POPO).order_by(Message.sent_at)):
        data = (msg.raw or {}).get('eventData') or {}
        if str(data.get('msgType')) not in ('211', '213') or not _quotes(data):
            continue
        if not any(str(q.get('from') or '').strip().lower() == sender_id or
                   session.scalar(select(Message.id).where(Message.channel == Channel.POPO,
                       Message.external_id == str(q.get('uuid') or ''), Message.sender_id == sender_id))
                   for q in _quotes(data)):
            continue
        _, text = events.content_of(data)
        text = _content(session, data, events.strip_account(text))
        if text != msg.content:
            msg.content = text
            changed += 1
    return changed
