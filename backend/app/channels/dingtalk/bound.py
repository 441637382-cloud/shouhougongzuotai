"""专号只收。由同机受控收件进程调用，不注册 HTTP 路由，不启动旧账号监听。"""
from datetime import datetime, timezone
import hashlib
import json

from sqlalchemy import select

from app import ding_groups as dg
from app.models import CustomerGroupLink, DingTalkChat, Message, SyncCursor, GroupTeamOwner, GroupLineOwner
from . import events

SLOTS = ('support', 'operations')


def utc(t):
    return t.astimezone(timezone.utc) if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _key(cid):
    return 'ding-in:' + hashlib.sha256(cid.encode()).hexdigest()[:48]


def origin(session, cid):
    row = session.get(SyncCursor, _key(cid))
    return row.value if row else None


def assign_bound(session, conv, skip_left):
    """None 仅代表原有群；无明确归属返回 0，阻止后台轮询将冲突群分给其他组。"""
    from app import routing
    cid = conv.group_id
    slot = origin(session, cid)
    if slot is None:
        return None
    directory = dg.catalog(session)
    link = session.get(CustomerGroupLink, (dg.DING, cid))
    if not directory or not link or not link.customer or link.customer not in directory.customers:
        return 0
    owner = routing.owner_of(session, dg.DING, cid)
    if not owner:
        explicit = {row.owner_id: row.owner for row in session.scalars(select(GroupTeamOwner).where(
            GroupTeamOwner.channel == dg.DING, GroupTeamOwner.group_id == cid)) if row.owner.can_own}
        if not explicit:
            # 不让任务推断覆盖已有产品线责任。异线与多负责人冲突留给待分配。
            lines = [row for row in session.scalars(select(GroupLineOwner).where(
                GroupLineOwner.channel == dg.DING, GroupLineOwner.group_id == cid)) if row.owner.can_own]
            if lines:
                route = dg.first_assignment(session, cid)
                if (slot == 'shared' or not route or not route[0] or len(lines) != 1
                        or lines[0].line != 'ed' or lines[0].owner.team_id != route[0].id):
                    return 0
                explicit[lines[0].owner_id] = lines[0].owner
        if len(explicit) > 1:
            return 0
        owner = next(iter(explicit.values()), None)
    if owner:
        person = owner
        team_id = owner.team_id
    else:
        if slot == 'shared' or set(directory.groups.get(cid, {})) != {slot}:
            return 0
        route = dg.first_assignment(session, cid)
        if not route or not route[0]:
            return 0
        team, task_owner = route
        owner = routing.team_owner(session, dg.DING, cid, team, task_owner=task_owner)
        if not owner:
            return 0
        person = routing._pick_for_owner(session, owner)
        team_id = team.id
        if not person or person.team_id != team_id:
            return 0
    if skip_left and str(team_id) in (conv.left_teams or []):
        return 0
    routing.add_handler(session, conv, person, team_id)
    session.flush()
    return 1


def _allowed(session, directory, cid, live, now, lock=False):
    """仅目录、分号当前在群和现有有效绑定的交集。旧号在群仍由其负责。"""
    members = directory.groups.get(cid) or {}
    if not members or not set(members) <= set(SLOTS):
        return
    ids = {cid} | {x['cid'] for x in members.values()}
    if session.scalar(select(DingTalkChat.cid).where(DingTalkChat.cid.in_(ids), DingTalkChat.in_group)):
        return
    if any(v['kind'] != 'external' or v['name'].lstrip('[【').startswith(('工作通知', '机器人通知'))
           for v in members.values()):
        return
    available = []
    for slot in SLOTS:
        snapshot = live.get(slot)
        if not snapshot or snapshot.get('slot') != slot or snapshot.get('verified') is not True:
            continue
        age = now.timestamp() - snapshot['at']
        if not 0 <= age <= 120:
            continue
        group = members.get(slot)
        matches = [r for r in snapshot['groups'] if r['cid'] in ids]
        if not matches:
            continue
        if not group or len(matches) != 1 or matches[0] != group:
            return
        available.append(slot)
    if not available:
        return
    link = session.get(CustomerGroupLink, (dg.DING, cid), with_for_update=lock, populate_existing=True)
    if (not link or link.group_id != cid or not link.customer or link.customer not in directory.customers
            or link.candidates):
        return
    # 两号同群固定唯一采集方，不能在单方短时失效时换号重收。
    slot = next(k for k in SLOTS if k in members)
    if slot not in available:
        return
    item = members[slot]
    version = hashlib.sha256(json.dumps([cid, members, link.customer, utc(link.updated_at).isoformat()],
                                         sort_keys=True).encode()).hexdigest()
    return dict(slot=slot, cid=cid, local=item['cid'], version=version, bound=utc(link.updated_at).timestamp(),
                team=slot if len(members) == 1 else 'shared')


def plan(session, live, now):
    catalog = dg.catalog(session)
    if not catalog:
        return []
    return [p for cid in catalog.groups if (p := _allowed(session, catalog, cid, live, now))]


def _outside(row, local):
    if not isinstance(row, dict) or any(row[k] != local for k in events.CID if k in row):
        return True
    for key, value in row.items():
        field = key.lower().replace('_', '')
        tag = str(value).lower().strip()
        if field in ('history', 'ishistory', 'isprivate', 'issingle', 'isnotice', 'issystem', 'isrobot'):
            if tag not in ('false', '0', ''):
                return True
        if field == 'source' and tag in ('history', 'private', 'notice', 'robot'):
            return True
        if field in ('conversationtype', 'chattype', 'sessiontype', 'grouptype'):
            if tag not in ('2', 'group', 'group_chat', 'groupchat', 'normal_group',
                           'external', 'old_external_group', 'new_external_group'):
                return True
    return False


def _external_id(cid, mid):
    # 原表唯一键为 (channel, external_id)。专号以统一群号和渠道消息号共同构造，不含槽位。
    pair = json.dumps([cid, mid], separators=(',', ':')).encode()
    return 'ding-bound:' + hashlib.sha256(pair).hexdigest()


def _own_fingerprints(live, now):
    fingerprints = set()
    for slot in SLOTS:
        snap = live.get(slot) or {}
        fingerprint = snap.get('self_fingerprint')
        verified_at = snap.get('self_verified_at')
        if (snap.get('slot') != slot or not isinstance(fingerprint, str)
                or len(fingerprint) != 64 or any(c not in '0123456789abcdef' for c in fingerprint)
                or type(verified_at) not in (float, int) or not 0 <= now.timestamp() - verified_at <= 120):
            return set()
        fingerprints.add(fingerprint)
    return fingerprints if len(fingerprints) == len(SLOTS) else set()


def _other_sender(row, own, depth=0):
    """Reject any matching sender anywhere in the event envelope for the handover decision."""
    if not isinstance(row, dict) or depth > 3:
        return False
    fields = ('sender_id', 'senderId', 'sender_open_dingtalk_id', 'senderOpenDingTalkId',
              'senderOpenDingtalkId', 'senderDingtalkId', 'senderDingTalkId',
              'senderUserId', 'senderStaffId', 'sender_dingtalk_id')
    sender = row.get('sender')
    values = [row.get(key) for key in fields]
    if isinstance(sender, dict):
        values.extend(sender.get(key) for key in (*fields, 'openDingTalkId', 'openDingtalkId', 'dingtalkId', 'id'))
    else:
        values.append(sender)
    if any(isinstance(v, str) and hashlib.sha256(v.encode()).hexdigest() in own for v in values):
        return False
    for key in ('data', 'event', 'payload', 'message', 'msg', 'detail'):
        inner = row.get(key)
        if isinstance(inner, str) and inner.lstrip().startswith('{'):
            try:
                inner = json.loads(inner)
            except ValueError:
                return False
        if isinstance(inner, dict) and not _other_sender(inner, own, depth + 1):
            return False
    return True


def receive(session, permit, live, rows, since, now):
    """在独立事务中复核绑定再落库，变更时整批不接收。调用者负责提交。"""
    from app import routing
    from app.ai.suggest import starts_round
    from app.channels import ADAPTERS
    from app.ingest import _is_recent
    from . import is_internal

    directory = dg.catalog(session, lock=True)
    if not directory or not permit or _allowed(session, directory, permit['cid'], live, now, True) != permit:
        return 0
    cid, slot = permit['cid'], permit['slot']
    start = max(since, permit['bound'])
    added = 0
    latest_eligible = None
    own = _own_fingerprints(live, now)
    for raw in rows:
        if _outside(raw, permit['local']):
            continue
        envelope = raw
        raw = events._unwrap(raw)
        if _outside(raw, permit['local']):
            continue
        if not events.pick(raw, *events.MID) or not events.pick(raw, *events.SENT):
            continue
        # 仅显式指定群的 list 接口可在缺少本地群号时补入请求目标。
        n = events.normalize({**raw, 'conversation_id': permit['local']}, 'event')
        if (not n or n['cid'] != permit['local'] or not n['sender_id'] or n['recalled']
                or not start < n['create_time'].timestamp() <= now.timestamp()
                or len(n['message_id']) > 128):
            continue
        external_id = _external_id(cid, n['message_id'])
        if session.scalar(select(Message.id).where(Message.channel == dg.DING, Message.group_id == cid,
                                                   Message.external_id.in_([external_id, n['message_id']])).limit(1)):
            continue
        if str(n['msg_type']).lower() in ('system', 'notice', 'notification', 'robot_notice', 'work_notice'):
            continue
        data = events.to_message_in(n, directory.groups[cid][slot]['name'], True, {})
        data.group_id = cid
        data.external_id = external_id
        # 不留原始事件和下载标识，不启动媒体下载、模型、通知或发送队列。
        data.raw = {'ding_inbox': slot}
        if raw.get('senderCorpId'):
            data.raw['senderCorpId'] = raw['senderCorpId']
        message = Message(**data.model_dump())
        adapter = ADAPTERS[message.channel]
        # 原始发言者信息只用于当前判断，仍按既有规则保存精简后的 raw。
        sent_at = utc(message.sent_at)
        if (own and (latest_eligible is None or sent_at > latest_eligible)
                and hashlib.sha256(message.sender_id.encode()).hexdigest() not in own
                and _other_sender(envelope, own) and _is_recent(message)
                and (adapter.needs_reply(message) or starts_round(message))
                and not is_internal(raw, message.sender_id, message.sender_name)):
            latest_eligible = sent_at
        session.add(message)
        session.flush()
        added += 1
    if added:
        session.merge(SyncCursor(key=_key(cid), value=permit['team']))
        session.flush()
        conv = routing.current(session, dg.DING, cid, lock=True)
        if conv is None:
            from app.models import Conversation
            conv = Conversation(channel=dg.DING, group_id=cid, opened_at=now)
            session.add(conv)
            session.flush()
        if not conv.handlers:
            routing.assign_new(session, conv)
        elif latest_eligible is not None:
            routing.handover_away(session, conv, ding_sent_at=latest_eligible)
    return added


def main():
    import sys
    from app import db
    if sys.argv[1:] not in (['plan'], ['accept']):
        raise SystemExit(2)
    body = json.load(sys.stdin)
    if body.get('enabled') is not True:
        raise SystemExit(2)
    with db.SessionLocal() as session:
        now = datetime.now(timezone.utc)
        if sys.argv[1] == 'plan':
            result = plan(session, body['live'], now)
        else:
            result = receive(session, body['permit'], body['live'], body['rows'], body['since'], now)
            session.commit()
    print(json.dumps(result))


if __name__ == '__main__':
    main()
