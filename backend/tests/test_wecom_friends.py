"""发起会话能选发送号里所有的企业微信好友（12-16）：好友名单同步、发起会话里能搜到、还没聊过的好友能发起和发第一句。"""

from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app import db, send_queue
from app.channels.wecom import friends, single
from app.models import (Channel, CustomerGroupLink, CustomerProfile, GroupName, Message, SendAgent, SendTask,
                        WecomFriend)
from tests.test_start_conversation import _member, _start, sending  # noqa: F401  sending 是 fixture

WANG = "wmWangWangWangWangWangWangWang01"
LI = "wmLiLiLiLiLiLiLiLiLiLiLiLiLiLiLi02"
ZHAO = "wmZhaoZhaoZhaoZhaoZhaoZhaoZhao03"
NOW = int(datetime.now(timezone.utc).timestamp())


def _item(ext, name, remark=None, corp=None, created=NOW, type_=1):
    return {"external_contact": {"external_userid": ext, "name": name, "type": type_, "corp_name": corp},
            "follow_info": {"userid": "xiaoyi", "remark": remark, "createtime": created}}


class Directory:
    def __init__(self, data):
        self.data = data  # 号 → 好友列表；None 表示这个号查失败

    def friends(self, userid):
        return self.data.get(userid)


def _agents(session, *accounts):
    now = datetime.now(timezone.utc)
    for account, name in accounts:
        session.add(SendAgent(agent_id=f"pc-{account}", account_id=account, account_name=name, last_seen=now,
                              wecom_ready=True, features=["single_chat"]))
    session.commit()


def test_sync_adds_updates_and_removes(client):
    with db.SessionLocal() as s:
        _agents(s, ("xiaoyi", "数帆小易"), ("pingtai", "平台-小数"))
        d = Directory({"xiaoyi": [_item(WANG, "王", "甲公司-王工", created=NOW - 86400), _item(LI, "钱多多")],
                       "pingtai": [_item(ZHAO, "赵", "乙-赵总", corp="乙公司", type_=2)]})
        assert friends.sync(s, d) == {"xiaoyi": 2, "pingtai": 1}
        wang = s.get(WecomFriend, ("xiaoyi", WANG))
        assert (wang.name, wang.nickname, wang.type) == ("甲公司-王工", "王", 1)
        assert s.get(WecomFriend, ("xiaoyi", LI)).name == "钱多多"  # 没备注用微信名
        assert s.get(WecomFriend, ("pingtai", ZHAO)).corp_name == "乙公司"
        # 钱多多删了好友、王工改了备注；平台-小数这次没查成，原来的名单不动
        d.data = {"xiaoyi": [_item(WANG, "王", "甲-王工")], "pingtai": None}
        assert friends.sync(s, d) == {"xiaoyi": 1}
        s.expire_all()
        assert s.get(WecomFriend, ("xiaoyi", LI)) is None
        assert s.get(WecomFriend, ("xiaoyi", WANG)).name == "甲-王工"
        assert s.get(WecomFriend, ("pingtai", ZHAO)) is not None
        # 号不再接入工作台：它的好友也不列
        s.delete(s.get(SendAgent, "pc-pingtai"))
        s.commit()
        friends.sync(s, d)
        s.expire_all()
        assert s.get(WecomFriend, ("pingtai", ZHAO)) is None


def _directory(c, **params):
    r = c.get("/api/groups/directory", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def test_directory_lists_friends_not_chatted(sending):
    _, jy_c = _member(sending, "姜瑜")
    with db.SessionLocal() as s:
        _agents(s, ("xiaoyi", "数帆小易"))
        friends.sync(s, Directory({"xiaoyi": [
            _item(WANG, "王", "甲公司-王工", created=NOW - 86400),
            _item(LI, "钱多多", corp="丙科技", created=NOW),
            _item(ZHAO, "姜瑜", created=NOW - 60),  # 同事的个人微信（和工作台成员同名）：不列
            _item("wmDupDupDupDupDupDupDupDupDup04", "x", "同名", created=NOW - 600),
            _item("wmDupDupDupDupDupDupDupDupDup05", "y", "同名", created=NOW - 600),
        ]}))
    # 王工已经在工作台聊过：在群那部分里，不在好友里重复出现
    gid = single.make_id("xiaoyi", WANG)
    r = sending.post("/api/messages", json={
        "channel": "wecom", "external_id": "w1", "group_id": gid, "group_name": "甲公司-王工", "is_external_group": True,
        "sender_id": WANG, "content": "在吗", "sent_at": datetime.now(timezone.utc).isoformat()})
    assert r.status_code == 201, r.text
    rows = _directory(jy_c)
    assert [g["group_id"] for g in rows].count(gid) == 1
    fresh = [g for g in rows if g["friend_since"]]
    assert [g["group_name"] for g in fresh][:1] == ["钱多多"]  # 最近加的在前
    assert {g["group_name"] for g in fresh} == {"钱多多", "同名"}
    li = fresh[0]
    assert li["group_id"] == single.make_id("xiaoyi", LI) and li["last_message_at"] is None
    assert li["single"] == {"account_id": "xiaoyi", "account_name": "数帆小易", "contact_name": "钱多多",
                            "corp_name": "丙科技", "contact_type": "wechat"}
    assert not li["conversation_open"] and not li["name_clash"]
    assert all(g["name_clash"] for g in fresh if g["group_name"] == "同名")
    # 按备注、微信名、公司都能搜到
    assert [g["group_name"] for g in _directory(jy_c, q="丙科技")] == ["钱多多"]
    assert [g["group_name"] for g in _directory(jy_c, q="甲公司")] == ["甲公司-王工"]
    assert {g["group_name"] for g in _directory(jy_c, kind="friend")} == {"钱多多", "同名"}
    assert all(not g["friend_since"] for g in _directory(jy_c, kind="group"))


def test_start_and_send_first_message_to_new_friend(sending, monkeypatch):
    jy, jy_c = _member(sending, "姜瑜")
    _, sb_c = _member(sending, "宋奔")
    monkeypatch.setattr(send_queue, "kick", lambda task: None)
    with db.SessionLocal() as s:
        _agents(s, ("xiaoyi", "数帆小易"))
        friends.sync(s, Directory({"xiaoyi": [_item(LI, "钱多多", "丙-李经理")]}))
    gid = single.make_id("xiaoyi", LI)
    # 不是好友、也没聊过的单聊：发起不了
    assert _start(jy_c, single.make_id("xiaoyi", "wmNobodyNobodyNobodyNobody0006")).status_code == 404
    r = _start(jy_c, gid)
    assert r.status_code == 201, r.text
    assert r.json()["started_by"] == "姜瑜"
    # 群列表里有它（聊天记录还是空的），只有发起的人看得到
    g = next(g for g in jy_c.get("/api/groups").json() if g["group_id"] == gid)
    assert g["group_name"] == "丙-李经理" and g["message_count"] == 0 and [h["name"] for h in g["handlers"]] == ["姜瑜"]
    assert g["single"]["account_name"] == "数帆小易"
    assert all(x["group_id"] != gid for x in sb_c.get("/api/groups").json())
    conv = jy_c.get("/api/conversation", params={"channel": "wecom", "group_id": gid}).json()
    assert conv["items"] == [] and conv["conversation_open"] and conv["single"]["contact_name"] == "丙-李经理"
    # 发起会话的弹窗里：姜瑜在处理，别人点就是「我来接」
    row = next(x for x in _directory(sb_c, q="李经理") if x["group_id"] == gid)
    assert row["conversation_open"] and [h["name"] for h in row["handlers"]] == ["姜瑜"]
    assert _start(sb_c, gid).status_code == 409
    # 发第一句：按好友备注找人
    r = jy_c.post("/api/conversations/send", json={"channel": "wecom", "group_id": gid, "content": "李经理您好"})
    assert r.status_code == 201, r.text
    with db.SessionLocal() as s:
        task = s.scalar(select(SendTask).where(SendTask.group_id == gid))
        assert (task.group_name, task.assigned_agent) == ("丙-李经理", "pc-xiaoyi")


def test_send_rejected_when_friend_name_clashes(client):
    a, b = "wmSameSameSameSameSameSameSame07", "wmSameSameSameSameSameSameSame08"
    with db.SessionLocal() as s:
        _agents(s, ("xiaoyi", "数帆小易"))
        friends.sync(s, Directory({"xiaoyi": [_item(a, "x", "张总"), _item(b, "y", "张总")]}))
        with pytest.raises(send_queue.SendRejected, match="不止一个好友叫「张总」"):
            send_queue.target_group_name(s, Channel.WECOM, single.make_id("xiaoyi", a))
        # 改了备注就能发；聊天记录里还是旧名字的，按现在的备注找
        friends.sync(s, Directory({"xiaoyi": [_item(a, "x", "张总-甲"), _item(b, "y", "张总")]}))
        assert send_queue.target_group_name(s, Channel.WECOM, single.make_id("xiaoyi", a)) == "张总-甲"


def test_search_miss_resyncs_once(sending, monkeypatch):
    _, jy_c = _member(sending, "姜瑜")
    with db.SessionLocal() as s:
        _agents(s, ("xiaoyi", "数帆小易"))
    d = Directory({"xiaoyi": []})
    calls = []
    monkeypatch.setattr(friends, "_directory", lambda: calls.append(1) or d)
    monkeypatch.setattr(friends, "_last_sync", 0.0)
    assert _directory(jy_c, q="新客户") == []
    d.data = {"xiaoyi": [_item(LI, "新客户")]}  # 刚加的好友
    monkeypatch.setattr(friends, "_last_sync", 0.0)
    assert [g["group_name"] for g in _directory(jy_c, q="新客户")] == ["新客户"]
    n = len(calls)
    assert _directory(jy_c, q="没有这个人") == [] and len(calls) == n  # 一分钟内不再现查


FOUR = "wmFourFourFourFourFourFourFour09"
FIVE = "wmFiveFiveFiveFiveFiveFiveFive10"


def _msg(s, gid, ext_id, sender, at, tolist=None, name=None):
    s.add(Message(channel=Channel.WECOM, external_id=ext_id, group_id=gid, group_name=name, is_external_group=True,
                  sender_id=sender, content="x", sent_at=datetime.fromtimestamp(NOW + at, tz=timezone.utc),
                  raw={"tolist": tolist} if tolist else {}))


def test_friend_groups_and_customer(sending):
    """好友在哪些群里（最新一条消息的收件人名单、说过话的群）、是哪家客户（公司名 > 群 > 备注），能按客户和群搜。"""
    _, jy_c = _member(sending, "姜瑜")
    with db.SessionLocal() as s:
        _agents(s, ("xiaoyi", "数帆小易"))
        s.add_all([CustomerProfile(name="甲公司", companies=["甲公司有限公司"]), CustomerProfile(name="乙方"),
                   CustomerProfile(name="丙方"), CustomerProfile(name="丁方"),
                   CustomerGroupLink(channel=Channel.WECOM, group_id="wrA", customer="甲公司", source="bind"),
                   CustomerGroupLink(channel=Channel.WECOM, group_id="wrB", customer="乙方", source="tasks"),
                   GroupName(channel=Channel.WECOM, group_id="wrB", name="乙方-数据中台群")])
        # 甲公司群：以前钱多多也在（老消息的名单里有他），最新一条的名单里已经没有了
        _msg(s, "wrA", "a1", "xiaoyi", -300, [LI, WANG, "emp"], "甲公司-有数支持群")
        _msg(s, "wrA", "a2", "emp", -10, [WANG, ZHAO, FOUR, "xiaoyi"], "甲公司-有数支持群")
        # 乙方群：最新一条没带名单（往前找），钱多多在里面说过话
        _msg(s, "wrB", "b1", LI, -200, None)
        _msg(s, "wrB", "b2", "emp", -100, [FOUR, "xiaoyi"])
        _msg(s, "wrB", "b3", "emp", -5, None)
        s.commit()
        friends.sync(s, Directory({"xiaoyi": [
            _item(WANG, "王", "王工"), _item(LI, "钱多多", created=NOW - 10),
            _item(ZHAO, "赵", "赵总", corp="丙方科技有限公司", type_=2, created=NOW - 20),
            _item(FOUR, "四", created=NOW - 30), _item(FIVE, "五", "丁方-周经理", created=NOW - 40)]}))
        got = {r.external_userid: (r.customer, r.customer_candidates, [g["name"] for g in r.groups or []])
               for r in s.scalars(select(WecomFriend))}
    assert got[WANG] == ("甲公司", None, ["甲公司-有数支持群"])
    assert got[LI] == ("乙方", None, ["乙方-数据中台群"])  # 说过话的群算；甲公司群他已经不在了
    assert got[ZHAO] == ("丙方", None, ["甲公司-有数支持群"])  # 公司名优先于群
    assert got[FOUR] == (None, ["乙方", "甲公司"], ["乙方-数据中台群", "甲公司-有数支持群"])  # 两家都像：最近有消息的群在前
    assert got[FIVE] == ("丁方", None, [])  # 不在群里，备注开头是客户简称
    rows = {g["group_name"]: g for g in _directory(jy_c, kind="friend")}
    assert (rows["王工"]["customer"], rows["王工"]["friend_groups"]) == ("甲公司", ["甲公司-有数支持群"])
    assert (rows["四"]["customer"], rows["四"]["customer_candidates"]) == (None, ["乙方", "甲公司"])
    # 按客户、按群名都能搜到人
    assert {g["group_name"] for g in _directory(jy_c, kind="friend", q="乙方")} == {"钱多多", "四"}
    assert {g["group_name"] for g in _directory(jy_c, kind="friend", q="有数支持群")} == {"王工", "赵总", "四"}
    # 王工聊过以后：单聊对客户也认他所在的群；发起会话里那一行带上客户，也能按客户搜到
    gid = single.make_id("xiaoyi", WANG)
    with db.SessionLocal() as s:
        _msg(s, gid, "w1", WANG, 0, None, "王工")
        s.flush()
        link = single.resolve_customer(s, gid)
        assert (link.customer, link.source) == ("甲公司", "groups")
        s.commit()
    row = next(g for g in _directory(jy_c, q="甲公司", kind="group") if g["group_id"] == gid)
    assert row["customer"] == "甲公司" and row["friend_since"] is None


def test_shown_as_remark_corp(client):
    """设了备注企业的好友，企业微信里显示成「备注-备注企业」（真机 12-16「飞-通用技术集团@微信」），交给发送电脑一起核对。"""
    from app.api.sending import _shown_as
    from app.models import WecomContact

    fei, other = "wmFeiFeiFeiFeiFeiFeiFeiFeiFei09", "wmOtherOtherOtherOtherOther0010"
    item = _item(fei, "飞", "飞")
    item["follow_info"]["remark_corp_name"] = "通用技术集团"
    with db.SessionLocal() as s:
        _agents(s, ("xiaoyi", "数帆小易"))
        friends.sync(s, Directory({"xiaoyi": [item, _item(other, "老王", "王总", corp="某公司", type_=2)]}))
        gid = single.make_id("xiaoyi", fei)
        assert friends.shown_as(s, gid, "飞") == ["飞-通用技术集团"]
        # 企业微信用户自己的企业不算备注企业；没备注企业的不加
        assert friends.shown_as(s, single.make_id("xiaoyi", other), "王总") == []
        assert friends.shown_as(s, "wrGroupGroupGroupGroup", "某群") == []
        # 聊过的：单聊资料里这个号的备注企业优先
        s.add(WecomContact(external_userid=fei, name="飞", type=1,
                           follow={"xiaoyi": {"remark": "飞", "remark_corp_name": "通用技术"}}))
        s.commit()
        assert friends.shown_as(s, gid, "飞") == ["飞-通用技术"]
        task = SendTask(channel=Channel.WECOM, group_id=gid, group_name="飞", content="你好")
        assert _shown_as(s, task) == ["飞-通用技术"]
        assert _shown_as(s, SendTask(channel=Channel.WECOM, group_id="wrX", group_name="群", content="")) == []


def test_single_named_by_id_gets_friend_name_after_sync(client):
    """刚加的好友第一句进来时企业微信还查不到他，标题和发言人记成了编号：好友名单同步到以后改成备注名。"""
    new = "wm2A6sNewNewNewNewNewNewNewNew11"
    gid = single.make_id("xiaoyi", new)
    with db.SessionLocal() as s:
        _agents(s, ("xiaoyi", "数帆小易"))
        _msg(s, gid, "n1", new, -60, None, new)
        s.add(Message(channel=Channel.WECOM, external_id="n2", group_id=gid, group_name=new, is_external_group=True,
                      sender_id="xiaoyi", sender_name="数帆小易", content="您好",
                      sent_at=datetime.fromtimestamp(NOW - 30, tz=timezone.utc)))
        s.query(Message).filter(Message.external_id == "n1").update({"sender_name": new})
        # 好友名单还没有他：先不动
        friends.sync(s, Directory({"xiaoyi": []}))
        assert set(s.scalars(select(Message.group_name).where(Message.group_id == gid))) == {new}
        friends.sync(s, Directory({"xiaoyi": [_item(new, "微信名", "丁方-周经理")]}))
        s.expire_all()
        rows = {m.external_id: (m.group_name, m.sender_name) for m in s.scalars(select(Message).where(Message.group_id == gid))}
    assert rows == {"n1": ("丁方-周经理", "丁方-周经理"), "n2": ("丁方-周经理", "数帆小易")}
