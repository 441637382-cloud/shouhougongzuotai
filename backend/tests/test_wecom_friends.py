"""发起会话能选发送号里所有的企业微信好友（12-16）：好友名单同步、发起会话里能搜到、还没聊过的好友能发起和发第一句。"""

from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app import db, send_queue
from app.channels.wecom import friends, single
from app.models import Channel, SendAgent, SendTask, WecomFriend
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
