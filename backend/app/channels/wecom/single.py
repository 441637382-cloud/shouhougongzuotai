"""企业微信单聊标识、联系人及客户归属。"""
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.models import Channel, CustomerGroupLink, CustomerProfile, Message, SendAgent, Team, WecomContact, WecomFriend

log = logging.getLogger(__name__)
PREFIX = 'single:'


def make_id(account: str, external: str) -> str:
    return f'{PREFIX}{account}:{external}'


def parse(group_id: str) -> tuple[str, str] | None:
    if not group_id or not group_id.startswith(PREFIX):
        return None
    parts = group_id[len(PREFIX):].split(':')
    return (parts[0], parts[1]) if len(parts) == 2 and all(parts) else None


def is_single(group_id: str) -> bool:
    return parse(group_id) is not None


def contact(session, external_userid, directory):
    row = session.get(WecomContact, external_userid)
    now = datetime.now(timezone.utc)
    if row and row.updated_at:
        updated = row.updated_at.replace(tzinfo=timezone.utc) if row.updated_at.tzinfo is None else row.updated_at
        if now - updated < timedelta(days=1):
            return row
    try:
        data = directory.contact(external_userid) if directory else None
    except Exception:
        log.warning('查询单聊联系人失败，使用已有资料', exc_info=True)
        data = None
    if data:
        row = save_contact(session, external_userid, data, row)
    return row


def save_contact(session, external_userid, data, row=None):
    """把企业微信 externalcontact/get 查到的联系人资料存进 wecom_contacts。"""
    row = row or session.get(WecomContact, external_userid) or WecomContact(external_userid=external_userid)
    info = data.get('external_contact', {})
    row.name = info.get('name')
    row.type = info.get('type')
    row.corp_name = info.get('corp_name')
    row.corp_full_name = info.get('corp_full_name')
    row.follow = {f['userid']: {k: f.get(k) for k in ('remark', 'remark_corp_name', 'description')}
                  for f in data.get('follow_user', []) if f.get('userid')}
    row.updated_at = datetime.now(timezone.utc)
    session.add(row)
    session.flush()
    return row


def display_name(person, account):
    if not person:
        return None
    if isinstance(person, dict):
        info = person.get('external_contact', {})
        follow = {x.get('userid'): x for x in person.get('follow_user', [])}
        return (follow.get(account, {}).get('remark') or info.get('name') or info.get('external_userid'))
    return (person.follow or {}).get(account, {}).get('remark') or person.name or person.external_userid


def _normal(value):
    return re.sub(r'\s+', '', value or '').replace('（', '(').replace('）', ')')


_REMARK_SEP = re.compile(r'[-_—\s（(]')


def profile_index(profiles) -> list[tuple[str, str, list[str]]]:
    """客户档案 → (客户简称, 归一后的简称, 归一后的签约公司)，对公司名、备注时用。"""
    return [(p.name, _normal(p.name), [_normal(c) for c in p.companies or [] if c]) for p in profiles]


def corp_customers(index, companies) -> set[str]:
    """好友的公司名（企业微信好友自带的、我们填的备注企业）对得上的客户。"""
    companies = [_normal(c) for c in companies if c]
    return {name for name, short, signed in index
            if any(c == short or (len(short) >= 2 and short in c) or
                   any(c == s or (len(s) >= 4 and (s in c or c in s)) for s in signed) for c in companies)}


def remark_customers(index, remarks) -> set[str]:
    """备注开头一截（「国投证券-朱燕军」的「国投证券」）正好是客户简称的。"""
    heads = {_normal(_REMARK_SEP.split(r or '', maxsplit=1)[0]) for r in remarks}
    return {name for name, short, _ in index if short and short in heads}


def pick_customer(corp: set[str], groups: set[str], remark: set[str]) -> tuple[set[str], str]:
    """公司名优先，其次所在的群对上的客户，再次备注；几家都像时用另一条线索收窄。返回 (候选客户, 依据)。"""
    if corp:
        return (corp & groups if len(corp) > 1 and len(corp & groups) == 1 else corp), 'corp'
    if groups:
        return (groups & remark if len(groups) > 1 and len(groups & remark) == 1 else groups), 'groups'
    return remark, 'remark'


def group_customers(session, group_ids) -> set[str]:
    """这些企业微信群对上的客户（单聊不算）。"""
    group_ids = [g for g in group_ids if not is_single(g)]
    if not group_ids:
        return set()
    return set(session.scalars(select(CustomerGroupLink.customer).where(
        CustomerGroupLink.channel == Channel.WECOM, CustomerGroupLink.group_id.in_(group_ids),
        CustomerGroupLink.customer.is_not(None))))


def resolve_customer(session, group_id):
    ids = parse(group_id)
    if not ids:
        return None
    _, external = ids
    row = session.get(CustomerGroupLink, (Channel.WECOM, group_id))
    if row and row.source == 'manual':
        return row
    person = session.get(WecomContact, external)
    profiles = list(session.scalars(select(CustomerProfile)))
    index = profile_index(profiles)
    follow = (person.follow or {}) if person else {}
    # 发送号的好友名单：所在的群（群成员名单里有他，后台同步时算好）、公司名、备注
    friend_rows = list(session.scalars(select(WecomFriend).where(WecomFriend.external_userid == external)))
    companies = [person.corp_full_name, person.corp_name] if person else []
    companies += [f.get('remark_corp_name') for f in follow.values()]
    companies += [f.corp_name for f in friend_rows]
    corp = corp_customers(index, companies)
    spoke = set(session.scalars(select(Message.group_id).where(
        Message.channel == Channel.WECOM, Message.sender_id == external).distinct()))
    member = {g['id'] for f in friend_rows for g in f.groups or [] if isinstance(g, dict) and g.get('id')}
    groups = group_customers(session, spoke | member) & {p.name for p in profiles}
    remark = remark_customers(index, [f.get('remark') for f in follow.values()] + [f.name for f in friend_rows])
    candidate, source = pick_customer(corp, groups, remark)
    row = row or CustomerGroupLink(channel=Channel.WECOM, group_id=group_id)
    row.customer = next(iter(candidate)) if len(candidate) == 1 else None
    row.source = source if row.customer else 'auto'
    row.candidates = sorted(candidate)[:5] if len(candidate) > 1 else None
    session.add(row)
    session.flush()
    return row


_task_lock = threading.Lock()
_task_cache = (0.0, None)


def fill_owner(session, group_id):
    from app import knowledge_owners
    from app.config import settings
    from app.ops_support import assignments
    global _task_cache
    link = session.get(CustomerGroupLink, (Channel.WECOM, group_id))
    if not link or not link.customer or not settings.ops_task_db_config_file:
        return
    with _task_lock:
        if time.monotonic() - _task_cache[0] >= 300 or _task_cache[1] is None:
            try:
                path = settings.ops_task_db_config_file
                data = (assignments.fetch(path)['assignments'], assignments.fetch_ops(path),
                        assignments.fetch_group_customers(path))
                _task_cache = (time.monotonic(), data)
            except Exception:
                log.warning('读取任务表失败，单聊使用现有分流规则', exc_info=True)
                return
        technical, ops, groups = _task_cache[1]
    key = (Channel.WECOM, group_id)
    knowledge_owners.from_tasks(session, technical, groups, apply=True, only={key})
    team = session.scalar(select(Team).where(Team.name == settings.ops_team_name))
    if team:
        knowledge_owners.team_owners_from_tasks(session, ops, groups, team, apply=True, only={key})


def prepare(session, group_id, directory=None):
    ids = parse(group_id)
    if not ids:
        return
    if directory is None:
        from app.channels.wecom.archive import get_syncer
        syncer = get_syncer()
        directory = syncer.directory if syncer else None
    contact(session, ids[1], directory)
    resolve_customer(session, group_id)
    fill_owner(session, group_id)
    session.commit()


def outputs(session, keys):
    """批量构造接口字段，联系人及发送号各查一次。"""
    from app.schemas import SingleChatOut
    parsed = {key: parse(key[1]) for key in keys if key[0] == Channel.WECOM}
    parsed = {key: ids for key, ids in parsed.items() if ids}
    from app.channels.popo import ids as popo_ids, events as popo_events
    from app.config import settings
    result = {key: SingleChatOut(account_id="popo-bot", account_name=settings.popo_account_name,
        contact_name=popo_events.display(session, popo_ids.p2p_email(key[1])), corp_name=None, contact_type="popo")
        for key in keys if key[0] == Channel.POPO and popo_ids.is_p2p(key[1])}
    if not parsed:
        return result
    contacts = {p.external_userid: p for p in session.scalars(select(WecomContact).where(
        WecomContact.external_userid.in_({ids[1] for ids in parsed.values()})))}
    agents = {a.account_id: a for a in session.scalars(select(SendAgent).where(
        SendAgent.account_id.in_({ids[0] for ids in parsed.values()})))}
    for key, (account, external) in parsed.items():
        person, agent = contacts.get(external), agents.get(account)
        follow = (person.follow or {}).get(account, {}) if person else {}
        # 还没聊过的好友、联系人资料还没查到时：用好友名单里的名字和公司
        friend = session.get(WecomFriend, (account, external)) if person is None else None
        result[key] = SingleChatOut(account_id=account, account_name=(agent.account_name if agent else None) or account,
            contact_name=display_name(person, account) or (friend.name if friend else None) or external,
            corp_name=(person.corp_full_name or person.corp_name or follow.get('remark_corp_name')) if person
            else (friend.corp_name if friend else None),
            contact_type='wechat' if (person.type == 1 if person and person.type in (1, 2) else external.startswith('wm')) else 'wecom')
    return result
