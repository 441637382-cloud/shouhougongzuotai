from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app import db, send_queue
from app.channels.wecom import single
from app.channels.wecom.archive import ArchiveSyncer
from app.channels.wecom.directory import GroupInfo
from app.channels.wecom.single_backfill import run
from app.models import (Channel, CustomerGroupLink, CustomerProfile, Message, SendAgent, SyncCursor,
                        WecomContact)
from tests.test_wecom import CUST, FakeArchive, KEY, _item, rec


class Directory:
    def contact(self, uid):
        return {'external_contact': {'external_userid': uid, 'name': '客户', 'type': 1,
                                      'corp_full_name': '甲公司'},
                'follow_user': [{'userid': 'xiaoyi', 'remark': '甲-王工'}]}

    def lookup(self, room_id, member=None):
        return GroupInfo('群', True)


def test_archive_single_filters_and_names(client, monkeypatch):
    monkeypatch.setattr('app.ai.worker.enqueue', lambda *args: None)
    with db.SessionLocal() as s:
        s.add_all([SendAgent(agent_id='a', account_id='xiaoyi', account_name='小易'),
                   CustomerProfile(name='甲', companies=['甲公司'])])
        s.commit()
    rows = [_item(1, rec('one', CUST, '问题', room='', tolist=['xiaoyi'])),
            _item(2, rec('two', 'xiaoyi', '答复', room='', tolist=[CUST])),
            _item(3, rec('skip', CUST, '忽略', room='', tolist=['other'])),
            _item(4, rec('inside', 'xiaoyi', '内部', room='', tolist=['other']))]
    syncer = ArchiveSyncer(lambda: FakeArchive(rows), {'1': KEY}, Directory())
    assert syncer.sync_once() == 2
    with db.SessionLocal() as s:
        msgs = {m.external_id: m for m in s.scalars(select(Message))}
        assert set(msgs) == {'one', 'two'}
        assert msgs['one'].group_id == single.make_id('xiaoyi', CUST)
        assert msgs['one'].group_name == msgs['one'].sender_name == '甲-王工'
        assert msgs['two'].sender_name == '小易'
        assert s.get(CustomerGroupLink, (Channel.WECOM, msgs['one'].group_id)).customer == '甲'
        assert s.get(SyncCursor, 'wecom_archive_seq').value == '4'


def test_customer_resolution_and_manual(client):
    gid = single.make_id('xiaoyi', CUST)
    with db.SessionLocal() as s:
        s.add_all([CustomerProfile(name='甲', companies=['甲公司']), CustomerProfile(name='乙', companies=['乙公司']),
                   WecomContact(external_userid=CUST, name='王', corp_name='甲公司', follow={})])
        s.commit()
        link = single.resolve_customer(s, gid)
        assert (link.customer, link.source) == ('甲', 'corp')
        link.source, link.customer = 'manual', '乙'
        assert single.resolve_customer(s, gid).customer == '乙'


def test_single_send_restrictions(client):
    gid = single.make_id('xiaoyi', CUST)
    with db.SessionLocal() as s:
        a = SendAgent(agent_id='a', account_id='xiaoyi', account_name='小易',
                      last_seen=datetime.now(timezone.utc), wecom_ready=True, features=[])
        s.add(a)
        s.commit()
        assert send_queue.membership(s, Channel.WECOM, gid, a) is True
        assert '版本太旧' in send_queue.route(s, Channel.WECOM, gid, None).message
        a.features = ['single_chat']
        assert send_queue.route(s, Channel.WECOM, gid, None).agent == a
        s.add_all([Message(channel=Channel.WECOM, external_id='a', group_id=gid, group_name='王工',
                           is_external_group=True, sender_id=CUST, sent_at=datetime.now(timezone.utc), content='a'),
                   Message(channel=Channel.WECOM, external_id='b', group_id=single.make_id('other', CUST),
                           group_name='王工', is_external_group=True, sender_id=CUST,
                           sent_at=datetime.now(timezone.utc), content='b')])
        s.commit()
        assert send_queue.target_group_name(s, Channel.WECOM, gid) == '王工'
        s.add(Message(channel=Channel.WECOM, external_id='c', group_id=single.make_id('xiaoyi', 'wm' + 'z'*25),
                      group_name='王工', is_external_group=True, sender_id=CUST,
                      sent_at=datetime.now(timezone.utc), content='c'))
        s.commit()
        with pytest.raises(send_queue.SendRejected, match='不止一个联系人'):
            send_queue.target_group_name(s, Channel.WECOM, gid)


def test_backfill_preview_and_apply(client):
    now = datetime.now(timezone.utc)
    items = [_item(1, rec('hist', CUST, '问题', room='', tolist=['xiaoyi'], ts=int(now.timestamp()*1000))),
             _item(2, rec('group', CUST, '群消息'))]
    syncer = ArchiveSyncer(lambda: FakeArchive(items), {'1': KEY}, Directory())
    with db.SessionLocal() as s:
        s.add_all([SendAgent(agent_id='a', account_id='xiaoyi'), SyncCursor(key='wecom_archive_seq', value='2'),
                   CustomerProfile(name='甲', companies=['甲公司'])])
        s.commit()
        assert run(syncer, s)['messages'] == 1
        assert s.scalar(select(Message.id)) is None
        assert s.get(WecomContact, CUST) is None
        assert run(syncer, s, apply=True)['open_conversations'] == 1
        assert s.scalar(select(Message.external_id)) == 'hist'
        assert s.get(SyncCursor, 'wecom_archive_seq').value == '2'


def test_backfill_since_hours_skips_older(client):
    now = datetime.now(timezone.utc)
    old = int((now.timestamp() - 3 * 86400) * 1000)
    items = [_item(1, rec('old', CUST, '三天前', room='', tolist=['xiaoyi'], ts=old)),
             _item(2, rec('new', CUST, '刚才', room='', tolist=['xiaoyi'], ts=int(now.timestamp() * 1000)))]
    syncer = ArchiveSyncer(lambda: FakeArchive(items), {'1': KEY}, Directory())
    with db.SessionLocal() as s:
        s.add_all([SendAgent(agent_id='a', account_id='xiaoyi'), SyncCursor(key='wecom_archive_seq', value='2')])
        s.commit()
        assert run(syncer, s, since_hours=48)['messages'] == 1
        assert run(syncer, s)['messages'] == 2
        run(syncer, s, apply=True, since_hours=48)
        assert set(s.scalars(select(Message.external_id))) == {'new'}


def test_resolution_ambiguity_groups_and_remark(client):
    gid = single.make_id('xiaoyi', CUST)
    with db.SessionLocal() as s:
        s.add_all([CustomerProfile(name='甲方', companies=['共同公司']),
                   CustomerProfile(name='乙方', companies=['共同公司']),
                   WecomContact(external_userid=CUST, name='客户', corp_name='共同公司',
                                follow={'xiaoyi': {'remark': '乙方-王'}})])
        s.commit()
        link = single.resolve_customer(s, gid)
        assert link.customer is None and link.candidates == ['乙方', '甲方']
        s.add_all([CustomerGroupLink(channel=Channel.WECOM, group_id='wr1', customer='甲方', source='bind'),
                   Message(channel=Channel.WECOM, external_id='group1', group_id='wr1', group_name='客户群',
                           is_external_group=True, sender_id=CUST, sent_at=datetime.now(timezone.utc), content='x')])
        s.flush()
        link = single.resolve_customer(s, gid)
        assert (link.customer, link.source) == ('甲方', 'corp')
        person = s.get(WecomContact, CUST)
        person.corp_name = None
        assert single.resolve_customer(s, gid).source == 'groups'
        s.add_all([CustomerGroupLink(channel=Channel.WECOM, group_id='wr2', customer='乙方', source='bind'),
                   Message(channel=Channel.WECOM, external_id='group2', group_id='wr2', group_name='客户群2',
                           is_external_group=True, sender_id=CUST, sent_at=datetime.now(timezone.utc), content='x')])
        s.flush()
        link = single.resolve_customer(s, gid)
        assert (link.customer, link.source) == ('乙方', 'groups')
        for msg in s.scalars(select(Message)):
            s.delete(msg)
        s.flush()
        assert single.resolve_customer(s, gid).source == 'remark'
        person.follow = {}
        assert single.resolve_customer(s, gid).customer is None


def test_prepare_assigns_ops_before_first_message(client, monkeypatch):
    from app import knowledge_owners, routing
    from app.config import settings
    from app.models import GroupTeamOwner, Staff, Team
    from app.ops_support import assignments
    monkeypatch.setattr(settings, 'ops_task_db_config_file', '/unused')
    monkeypatch.setattr(settings, 'ops_team_name', '中台运维组')
    monkeypatch.setattr(single, '_task_cache', (0.0, None))
    monkeypatch.setattr(assignments, 'fetch', lambda _: {'assignments': []})
    monkeypatch.setattr(assignments, 'fetch_ops', lambda _: [{'customer': '甲', 'owner': '运维同事'}])
    monkeypatch.setattr(assignments, 'fetch_group_customers', lambda _: {})
    with db.SessionLocal() as s:
        team = s.scalar(select(Team).where(Team.name == '中台运维组')) or Team(name='中台运维组')
        s.add(team)
        s.flush()
        staff = Staff(name='运维同事', username='opsuser', password_hash='x', team_id=team.id)
        s.add_all([staff, SendAgent(agent_id='a', account_id='xiaoyi', account_name='小易',
                                    team_id=team.id, takes_groups=True),
                   CustomerProfile(name='甲', companies=['甲公司'])])
        s.commit()
        gid = single.make_id('xiaoyi', CUST)
        single.prepare(s, gid, Directory())
        assert knowledge_owners.group_codes(s, Channel.WECOM, gid, None) == ['ed']
        assert s.get(GroupTeamOwner, (Channel.WECOM, gid, team.id)).owner_id == staff.id
        assert routing.pick(s, Channel.WECOM, gid).id == staff.id
        conv = routing.open_conversation(s, Channel.WECOM, gid)
        assert [(h.staff_id, h.team_id) for h in conv.handlers] == [(staff.id, team.id)]


def test_claim_does_not_give_single_to_old_or_wrong_account(client):
    from app.models import SendTask
    now = datetime.now(timezone.utc)
    with db.SessionLocal() as s:
        s.add_all([SendAgent(agent_id='old', account_id='xiaoyi', last_seen=now),
                   SendAgent(agent_id='wrong', account_id='other', last_seen=now),
                   SendTask(channel=Channel.WECOM, group_id=single.make_id('xiaoyi', CUST), group_name='客户',
                            content='回复', created_at=now)])
        s.commit()
        assert send_queue.claim(s, 'old', [])[0] is None
        assert send_queue.claim(s, 'wrong', ['single_chat'])[0] is None
        assert send_queue.claim(s, 'old', ['single_chat'])[0] is not None


def test_api_fields_and_single_cannot_count_as_colleague_group(client):
    from app import colleagues
    gid = single.make_id('xiaoyi', CUST)
    now = datetime.now(timezone.utc)
    with db.SessionLocal() as s:
        s.add_all([SendAgent(agent_id='a', account_id='xiaoyi', account_name='小易'),
                   WecomContact(external_userid=CUST, name='客户', type=1, corp_name='甲公司',
                                follow={'xiaoyi': {'remark': '王工'}}),
                   Message(channel=Channel.WECOM, external_id='one', group_id=gid, group_name='王工',
                           is_external_group=True, sender_id=CUST, sender_name='王工', sent_at=now, content='问题')])
        s.commit()
        assert colleagues._external_senders(s, set()) == []
    params = {'channel': 'wecom', 'group_id': gid}
    group = client.get('/api/groups').json()[0]
    directory = client.get('/api/groups/directory').json()[0]
    conversation = client.get('/api/conversation', params=params).json()
    card = client.get('/api/customers/card', params=params).json()
    for info in [group['single'], directory['single'], conversation['single'], card['contact']]:
        assert (info['account_name'], info['contact_name'], info['corp_name'], info['contact_type']) == ('小易', '王工', '甲公司', 'wechat')
    assert client.get('/api/conversation/members', params=params).json() == []


def test_customer_sync_preserves_manual_and_reresolves_automatic(client, monkeypatch):
    from app import customers
    from app.config import settings
    from tests.test_customers import _source
    gids = [single.make_id('xiaoyi', CUST), single.make_id('other', CUST)]
    with db.SessionLocal() as s:
        s.add_all([WecomContact(external_userid=CUST, name='王', corp_full_name='甲方食品集团股份有限公司', follow={}),
                   CustomerGroupLink(channel=Channel.WECOM, group_id=gids[0], customer=None, source='auto'),
                   CustomerGroupLink(channel=Channel.WECOM, group_id=gids[1], customer='乙方汽车', source='manual')])
        for i, gid in enumerate(gids):
            s.add(Message(channel=Channel.WECOM, external_id=f'sync{i}', group_id=gid, group_name='王',
                          is_external_group=True, sender_id=CUST, sent_at=datetime.now(timezone.utc), content='x'))
        s.commit()
    calls = []
    monkeypatch.setattr(settings, 'customer_db_config_file', '/unused')
    apply = customers.apply
    monkeypatch.setattr(customers, 'fetch_source', lambda cursor: _source())
    monkeypatch.setattr(customers, 'apply', lambda s, src, ids: calls.append(ids) or apply(s, src, ids))
    assert '同步了' in customers.sync_once()
    assert calls == [[]]
    with db.SessionLocal() as s:
        assert s.get(CustomerGroupLink, (Channel.WECOM, gids[0])).customer == '甲方股份'
        assert s.get(CustomerGroupLink, (Channel.WECOM, gids[1])).customer == '乙方汽车'


def test_contact_directory_caches_success_and_failure(monkeypatch):
    from app.channels.wecom.directory import GroupDirectory
    import httpx
    calls = []
    def response(request):
        calls.append(request.url.path)
        if request.url.path.endswith('/gettoken'):
            return httpx.Response(200, json={'access_token': 'test', 'expires_in': 7200})
        uid = request.url.params['external_userid']
        return httpx.Response(200, json=({'errcode': 0, 'external_contact': {'name': '客户'}, 'follow_user': []}
                                        if uid == CUST else {'errcode': 40001}))
    client = httpx.Client(transport=httpx.MockTransport(response))
    directory = GroupDirectory('corp', '', 'secret', client=client)
    assert directory.contact(CUST)
    assert directory.contact(CUST)
    assert directory.contact('bad') is None
    assert directory.contact('bad') is None
    assert calls.count('/cgi-bin/externalcontact/get') == 2
    info = directory.lookup(single.make_id('xiaoyi', CUST))
    assert info.name == '客户' and info.member_ids == {'xiaoyi', CUST}


def test_single_assignee_can_link_and_existing_assignment_kept(client, monkeypatch):
    from app import routing
    from app.api.customers import set_link
    from app.models import Conversation, Staff
    from app.schemas import CustomerLinkIn
    gid = single.make_id('xiaoyi', CUST)
    with db.SessionLocal() as s:
        staff = Staff(name='处理人', username='handler', password_hash='x')
        s.add_all([staff, CustomerProfile(name='甲', companies=[]),
                   Message(channel=Channel.WECOM, external_id='x', group_id=gid, group_name='客户',
                           is_external_group=True, sender_id=CUST, sent_at=datetime.now(timezone.utc), content='x')])
        s.flush()
        conv = Conversation(channel=Channel.WECOM, group_id=gid)
        s.add(conv)
        routing.add_handler(s, conv, staff, staff.team_id)
        s.commit()
        monkeypatch.setattr(single, 'fill_owner', lambda session, group_id: None)
        set_link(CustomerLinkIn(channel=Channel.WECOM, group_id=gid, customer='甲'), staff, s)
        assert routing.handlers(routing.current(s, Channel.WECOM, gid)) == {staff.id}
        assert s.get(CustomerGroupLink, (Channel.WECOM, gid)).source == 'manual'


def test_single_prompt_identifies_account_and_customer(client):
    from app.ai import suggest
    gid = single.make_id('xiaoyi', CUST)
    with db.SessionLocal() as s:
        msg = Message(channel=Channel.WECOM, external_id='prompt', group_id=gid, group_name='王工',
                      is_external_group=True, sender_id=CUST, sender_name='王工',
                      sent_at=datetime.now(timezone.utc), content='怎么操作')
        s.add_all([msg, SendAgent(agent_id='a', account_id='xiaoyi', account_name='小易'),
                   WecomContact(external_userid=CUST, name='王工', type=1, corp_name='甲公司', follow={})])
        s.commit()
        prompt = suggest.build_prompt(s, msg, history=[msg], round=[msg], statuses={})
        assert '「小易」的单聊（一对一私聊）。客户：王工（甲公司）' in prompt
        assert '单聊（一对一私聊）里按一对一的口吻写，不要 @ 人' in suggest.SYSTEM_PROMPT


def test_single_rejects_colleague_and_too_long_id(client, caplog):
    from app.channels.wecom.archive import single_message
    from app.models import ColleagueAccount
    with db.SessionLocal() as s:
        s.add(ColleagueAccount(channel=Channel.WECOM, sender_id=CUST, is_colleague=True, source='manual'))
        s.commit()
        from app import colleagues
        colleagues.refresh()
        record = rec('no', CUST, '问题', room='', tolist=['xiaoyi'])
        assert single_message(s, record, {'xiaoyi': '小易'}, Directory()) is None
        long_account = 'a' * 100
        record['tolist'] = [long_account]
        assert single_message(s, record, {long_account: '小易'}, Directory()) is None
        assert '超过 128' in caplog.text


def test_first_customer_message_routes_to_task_owner(client, monkeypatch):
    from app.config import settings
    from app.models import Conversation, Staff, Team
    from app.ops_support import assignments
    monkeypatch.setattr(settings, 'ops_task_db_config_file', '/unused')
    monkeypatch.setattr(single, '_task_cache', (0.0, None))
    monkeypatch.setattr(assignments, 'fetch', lambda _: {'assignments': [{'team': 'bi', 'customer': '甲', 'owner': '技术同事'}]})
    monkeypatch.setattr(assignments, 'fetch_ops', lambda _: [])
    monkeypatch.setattr(assignments, 'fetch_group_customers', lambda _: {})
    monkeypatch.setattr('app.ai.worker.enqueue', lambda *args: None)
    with db.SessionLocal() as s:
        team = s.scalar(select(Team).where(Team.name == 'BI 组'))
        staff = Staff(name='技术同事', username='techuser', password_hash='x', team_id=team.id)
        s.add_all([staff, SendAgent(agent_id='a', account_id='xiaoyi', account_name='小易', team_id=team.id),
                   CustomerProfile(name='甲', companies=['甲公司'])])
        s.commit()
        staff_id = staff.id
    now = int(datetime.now(timezone.utc).timestamp() * 1000)
    item = _item(1, rec('first', CUST, '问题', room='', tolist=['xiaoyi'], ts=now))
    assert ArchiveSyncer(lambda: FakeArchive([item]), {'1': KEY}, Directory()).sync_once() == 1
    with db.SessionLocal() as s:
        conv = s.scalar(select(Conversation).where(Conversation.group_id == single.make_id('xiaoyi', CUST)))
        assert conv and [h.staff_id for h in conv.handlers] == [staff_id]


class NoContact(Directory):
    def contact(self, uid):
        return None  # 刚加的好友：企业微信联系人接口还查不到


def test_archive_single_new_friend_uses_friend_list_name(client, monkeypatch):
    """联系人接口还查不到、好友名单里已经有他：标题和发言人用好友名单里的备注，不记编号；都没有才记编号。"""
    from app.models import WecomFriend
    monkeypatch.setattr('app.ai.worker.enqueue', lambda *args: None)
    with db.SessionLocal() as s:
        s.add_all([SendAgent(agent_id='a', account_id='xiaoyi', account_name='小易'),
                   WecomFriend(account_id='xiaoyi', external_userid=CUST, name='乙-李经理')])
        s.commit()
    rows = [_item(1, rec('hi', CUST, '我通过了你的联系人验证请求，现在我们可以开始聊天了', room='', tolist=['xiaoyi']))]
    assert ArchiveSyncer(lambda: FakeArchive(rows), {'1': KEY}, NoContact()).sync_once() == 1
    with db.SessionLocal() as s:
        msg = s.scalar(select(Message).where(Message.external_id == 'hi'))
        assert (msg.group_name, msg.sender_name) == ('乙-李经理', '乙-李经理')


class Later(Directory):
    """刚加的好友：一开始联系人接口查不到，过几秒查得到。"""
    ready = False

    def contact(self, uid):
        if not self.ready:
            return None
        data = super().contact(uid)
        data['follow_user'][0]['createtime'] = 1797561360
        return data

    def forget_contact(self, uid):
        pass


def test_new_friend_name_is_looked_up_again_within_seconds(client, monkeypatch):
    """第一句进来时查不到名字记成编号；几秒后只查他一个人，查到就改标题、发言人，记进好友名单（不用等 10 分钟同步）。"""
    from app.channels.wecom import friends
    from app.models import WecomFriend
    monkeypatch.setattr('app.ai.worker.enqueue', lambda *args: None)
    monkeypatch.setattr(friends, 'RETRY_AFTER', (0, 0, 0))
    monkeypatch.setattr(friends, '_pending', {})
    with db.SessionLocal() as s:
        s.add(SendAgent(agent_id='a', account_id='xiaoyi', account_name='小易'))
        s.commit()
    d = Later()
    rows = [_item(1, rec('hi', CUST, '我通过了你的联系人验证请求，现在我们可以开始聊天了', room='', tolist=['xiaoyi']))]
    syncer = ArchiveSyncer(lambda: FakeArchive(rows), {'1': KEY}, d)
    assert syncer.sync_once() == 1
    gid = single.make_id('xiaoyi', CUST)
    with db.SessionLocal() as s:
        msg = s.scalar(select(Message).where(Message.external_id == 'hi'))
        assert (msg.group_name, msg.sender_name) == (CUST, CUST)
        assert friends.retry_names(s, d) == 0 and gid in friends._pending  # 还查不到：过会儿再查
        d.ready = True
        assert friends.retry_names(s, d) == 1 and gid not in friends._pending
        s.expire_all()
        msg = s.scalar(select(Message).where(Message.external_id == 'hi'))
        assert (msg.group_name, msg.sender_name) == ('甲-王工', '甲-王工')
        assert s.get(WecomFriend, ('xiaoyi', CUST)).name == '甲-王工'  # 发起会话、单聊发送马上能用
        assert s.get(WecomContact, CUST).corp_full_name == '甲公司'


def test_send_to_new_friend_looks_up_name_first(client, monkeypatch):
    """名字还是编号时点发送：当场只查这一个人，查到就按名字发；查不到不按编号去搜，提示过一两分钟再发。"""
    from app.channels.wecom import friends
    gid = single.make_id('xiaoyi', CUST)
    d = Later()
    monkeypatch.setattr(friends, '_directory', lambda: d)
    with db.SessionLocal() as s:
        s.add(Message(channel=Channel.WECOM, external_id='hi', group_id=gid, group_name=CUST, is_external_group=True,
                      sender_id=CUST, sender_name=CUST, sent_at=datetime.now(timezone.utc), content='hi'))
        s.commit()
        with pytest.raises(send_queue.SendRejected, match='刚加的好友'):
            send_queue.target_group_name(s, Channel.WECOM, gid)
        d.ready = True
        assert send_queue.target_group_name(s, Channel.WECOM, gid) == '甲-王工'
        s.commit()
        assert s.scalar(select(Message.group_name).where(Message.external_id == 'hi')) == '甲-王工'
