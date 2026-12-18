"""回复里 @ 群成员：群成员名单、发送时带上要 @ 的人、发送程序回报没 @ 上的原因。"""

from datetime import datetime, timedelta, timezone

import pytest

from app import db, mentions
from app.config import settings
from app.models import Channel

TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
CUST = "wmAbCdEfGhIjKlMnOpQrStUvWxYz012345"  # wm 开头为微信用户
CUST2 = "woZyXwVuTsRqPoNmLkJiHgFeDcBa98765"  # wo 开头为其他企业的企业微信用户
GROUP = {"channel": "wecom", "group_id": "wrABC", "group_name": "某客户-有数项目群", "is_external_group": True}


@pytest.fixture()
def sending(client, monkeypatch):
    monkeypatch.setattr(settings, "send_agent_token", TOKEN)
    monkeypatch.setattr(settings, "send_min_interval_seconds", 0)
    r = client.post("/api/agent/heartbeat", headers=AUTH, json={"agent_id": "pc1", "wecom_ready": True})
    assert r.status_code == 200
    return client


def _msg(client, n, sender=CUST, name="张三", content="报表导出一直转圈怎么办？", minutes_ago=0):
    sent_at = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()
    r = client.post("/api/messages", json={**GROUP, "external_id": f"m{n}", "sent_at": sent_at,
                                           "sender_id": sender, "sender_name": name, "content": content})
    assert r.status_code == 201
    return r.json()["id"]


def _sid(client, message_id):
    items = client.get("/api/inbox", params={"view": "all"}).json()
    return next(i["suggestion"]["id"] for i in items if i["message"]["id"] == message_id)


def _send(client, content, at, **kw):
    return client.post("/api/conversations/send", json={"channel": "wecom", "group_id": "wrABC",
                                                        "content": content, "mentions": at, **kw})


def _claim(client, features=("mentions",)):
    r = client.post("/api/agent/claim", headers=AUTH, json={"agent_id": "pc1", "features": list(features)})
    assert r.status_code == 200
    return r.json()["task"]


def _outbox(client):
    return client.get("/api/conversation", params={"channel": "wecom", "group_id": "wrABC"}).json()["outbox"]


def test_members_from_directory_recent_speakers_first(client, monkeypatch):
    _msg(client, 1, sender=CUST2, name="李四", minutes_ago=30)
    _msg(client, 2, sender=CUST, name="张三", minutes_ago=5)
    monkeypatch.setattr(mentions, "_directory_members", lambda channel, group_id: {
        "zhangsan": "平台-小帆", CUST: "张三", CUST2: "李四", "wmQqQqQqQqQqQqQqQqQqQqQqQqQq": "张三"})
    r = client.get("/api/conversation/members", params={"channel": "wecom", "group_id": "wrABC"})
    assert r.status_code == 200
    got = [(m["id"], m["name"], m["kind"], m["duplicate"]) for m in r.json()]
    assert got == [
        (CUST, "张三", "wechat", True),  # 最近说过话
        (CUST2, "李四", "wecom", False),
        ("wmQqQqQqQqQqQqQqQqQqQqQqQqQq", "张三", "wechat", True),  # 没说过话：客户在员工前面
        ("zhangsan", "平台-小帆", "internal", False),
    ]


def test_same_name_members_told_apart(client, monkeypatch):
    """泡泡 #68 国贸信托群两个「张艳荣」：名单里写上公司、备注、微信名和说过几句；不同来源的同名人发送电脑分得开。"""
    from types import SimpleNamespace
    from app.channels.wecom import archive

    other = "woQqQqQqQqQqQqQqQqQqQqQqQqQq"  # 浙商金汇信托的企业微信用户，没人加过她
    for n in range(3):
        _msg(client, n, sender=CUST, name="张艳荣", minutes_ago=30 - n)
    _msg(client, 9, sender=other, name="张艳荣", minutes_ago=1)
    contacts = {CUST: {"external_contact": {"name": "云夜九星", "type": 1},
                       "follow_user": [{"userid": "pingtai", "remark": "国贸信托张艳荣"}, {"userid": "xy", "remark": ""}]}}
    monkeypatch.setattr(archive, "get_syncer", lambda: SimpleNamespace(directory=SimpleNamespace(contact=contacts.get)))
    monkeypatch.setattr(mentions, "_directory_members", lambda channel, group_id: {
        CUST: "张艳荣", other: "张艳荣", CUST2: "李四"})
    r = client.get("/api/conversation/members", params={"channel": "wecom", "group_id": "wrABC"})
    got = {m["id"]: (m["duplicate"], m["ambiguous"], m["said"], m["note"]) for m in r.json()}
    assert got == {
        other: (True, False, 1, None),
        CUST: (True, False, 3, "备注 国贸信托张艳荣 · 微信名 云夜九星"),
        CUST2: (False, False, 0, None),  # 不同名的不查详情
    }
    # 同名又同是微信用户：发送电脑分不清
    contacts[CUST2] = {"external_contact": {"name": "李四", "corp_name": "某某科技", "type": 2}}
    monkeypatch.setattr(mentions, "_directory_members", lambda channel, group_id: {
        CUST: "张艳荣", "wmZzZzZzZzZzZzZzZzZzZzZzZzZz": "张艳荣", CUST2: "张艳荣"})
    got = {m["id"]: (m["ambiguous"], m["note"]) for m in client.get(
        "/api/conversation/members", params={"channel": "wecom", "group_id": "wrABC"}).json()}
    assert got[CUST][0] and got["wmZzZzZzZzZzZzZzZzZzZzZzZzZz"] == (True, None)
    assert got[CUST2] == (False, "某某科技 · 李四")


def test_members_fall_back_to_people_who_spoke(client, monkeypatch):
    _msg(client, 1, sender=CUST, name="张三")
    _msg(client, 2, sender="yuangong", name=None, content="收到")  # 没有名字的没法 @
    monkeypatch.setattr(mentions, "_directory_members", lambda channel, group_id: {})
    r = client.get("/api/conversation/members", params={"channel": "wecom", "group_id": "wrABC"})
    assert [m["name"] for m in r.json()] == ["张三"]


def test_send_with_mentions_and_agent_reports_warning(sending):
    sid = _sid(sending, _msg(sending, 1))
    # 填建议时自动加上的「@张三」不算改动：仍记为原样采纳
    r = _send(sending, "@张三 您好，请清理浏览器缓存后重试。", [{"user_id": CUST, "name": "张三"}], suggestion_id=sid)
    assert r.status_code == 201, r.text
    assert r.json()["mentions"] == [{"user_id": CUST, "name": "张三", "kind": "wechat"}]
    item = next(i for i in sending.get("/api/inbox", params={"view": "all"}).json()
                if i["suggestion"] and i["suggestion"]["id"] == sid)
    assert item["suggestion"]["status"] == "adopted" and item["suggestion"]["adoption"] == "exact"
    assert item["suggestion"]["final_content"] == "@张三 您好，请清理浏览器缓存后重试。"

    task = _claim(sending)
    assert task["mentions"] == [{"user_id": CUST, "name": "张三", "kind": "wechat", "aliases": []}]
    warning = "「张三」（群里有 2 个叫「张三」的人，分不清是哪一个）没 @ 上，按普通文字发出，对方收不到 @ 提醒"
    r = sending.post(f"/api/agent/tasks/{task['id']}/result", headers=AUTH,
                     json={"agent_id": "pc1", "ok": True, "warning": warning})
    assert r.status_code == 200
    out = _outbox(sending)
    assert out[0]["status"] == "sent" and out[0]["warning"] == warning


def test_old_agent_gets_task_but_warning_recorded(sending):
    _msg(sending, 1)
    assert _send(sending, "@张三 好的", [{"user_id": CUST, "name": "张三"}]).status_code == 201
    task = _claim(sending, features=())
    assert task["content"] == "@张三 好的"
    out = _outbox(sending)
    assert out[0]["warning"] == "发送电脑上的发送程序是旧版本，「张三」没 @ 上，按普通文字发出，对方收不到 @ 提醒。请更新发送程序"


def test_invisible_control_chars_in_names_do_not_break_mentions(sending):
    """12-17 泡泡 #67：存档里客户「南风」的名字后面带两个 DEL（0x7F），工作台填「@南风」时带进回复，
    发送电脑点中了他、核对输入框时对不上，整段按普通文字发出。现在名字入库、回复发出前都去掉这类字符。"""
    mid = _msg(sending, 1, name="南风\x7f\x7f")
    shown = sending.get("/api/conversation", params={"channel": "wecom", "group_id": "wrABC"}).json()
    assert next(i for i in shown["items"] if i["message"]["id"] == mid)["message"]["sender_name"] == "南风"
    # 老消息里存着带 DEL 的名字、页面照样填进回复：发出去的和要 @ 的人都不带
    r = _send(sending, "@南风\x7f\x7f 可以参考这个文档创建下", [{"user_id": CUST, "name": "南风\x7f\x7f"}])
    assert r.status_code == 201, r.text
    task = _claim(sending)
    assert task["content"] == "@南风 可以参考这个文档创建下"
    assert [m["name"] for m in task["mentions"]] == ["南风"]
    assert mentions.clean(" 第一行\r\n\t第二行\x00\x7f ") == "第一行\r\n\t第二行"


def test_mention_must_be_in_text_in_order(sending):
    _msg(sending, 1)
    r = _send(sending, "好的", [{"user_id": CUST, "name": "张三"}])
    assert r.status_code == 422 and "找不到「@张三」" in r.json()["detail"]
    r = _send(sending, "@李四 @张三 好的", [{"name": "张三"}, {"name": "李四"}])
    assert r.status_code == 422


def test_resend_keeps_mentions(sending):
    _msg(sending, 1)
    _send(sending, "@张三 好的", [{"user_id": CUST, "name": "张三"}])
    task = _claim(sending)
    sending.post(f"/api/agent/tasks/{task['id']}/result", headers=AUTH,
                 json={"agent_id": "pc1", "ok": False, "error": "搜不到群"})
    r = sending.post(f"/api/send-tasks/{task['id']}/resend")
    assert r.status_code == 200 and r.json()["mentions"][0]["name"] == "张三"
    assert _claim(sending)["mentions"][0]["name"] == "张三"


class _Directory:
    def __init__(self, contacts):
        self.contacts = contacts
        self.asked = []

    def contact(self, external_userid):
        self.asked.append(external_userid)
        if external_userid == "boom":
            raise RuntimeError("接口出错")
        return self.contacts.get(external_userid)


def test_claim_gives_agent_remark_and_wechat_name(sending, monkeypatch):
    # 12-07「平台-小数」号（pingtai）把 PUMPKIN 备注成「比心PUMPKIN」，@ 列表按备注显示，发送程序认不出：
    # 领任务时把这台电脑登录的号给他设的备注、他的微信名一起给发送程序
    import types

    from app.channels.wecom import archive

    directory = _Directory({CUST: {"external_contact": {"name": "PUMPKIN"}, "follow_user": [
        {"userid": "PingTai-XiaoFan", "remark": "PUMPKIN"}, {"userid": "PingTai", "remark": "比心PUMPKIN"}]}})
    monkeypatch.setattr(archive, "get_syncer", lambda: types.SimpleNamespace(directory=directory))
    assert sending.patch("/api/send/agents/pc1", json={"account_id": "pingtai"}).status_code == 200
    _msg(sending, 1, name="PUMPKIN")
    assert _send(sending, "@PUMPKIN @平台-小帆 你们VPN怎么上不去了",
                 [{"user_id": CUST, "name": "PUMPKIN"}, {"user_id": "xiaofan", "name": "平台-小帆"}]).status_code == 201
    task = _claim(sending)
    assert [(m["name"], m["aliases"]) for m in task["mentions"]] == [("PUMPKIN", ["比心PUMPKIN"]), ("平台-小帆", [])]
    assert directory.asked == [CUST]  # 员工不查
    # 发出后工作台里看到的 @ 不带这些（只给发送程序）
    assert "aliases" not in _outbox(sending)[0]["mentions"][0]


def test_claim_mentions_without_contact_info(sending, monkeypatch):
    import types

    from app.channels.wecom import archive

    # 查客户详情出错：照旧只给名字，任务照常领到
    directory = _Directory({})
    monkeypatch.setattr(archive, "get_syncer", lambda: types.SimpleNamespace(directory=directory))
    monkeypatch.setattr(archive, "is_external_user", lambda u: u == "boom" or u.startswith("wm"))
    _msg(sending, 1)
    assert _send(sending, "@张三 好的", [{"user_id": "boom", "name": "张三"}]).status_code == 201
    task = _claim(sending)
    assert directory.asked == ["boom"]
    assert task["mentions"][0]["aliases"] == [] and task["content"] == "@张三 好的"


def test_other_names_from_contact():
    contact = {"external_contact": {"name": "天边的云"}, "follow_user": [
        {"userid": "pingtai", "remark": "小浪底天边的云"}, {"userid": "XiaoYi", "remark": ""}]}
    assert mentions.other_names(contact, "PingTai") == ["小浪底天边的云", "天边的云"]
    assert mentions.other_names(contact, "XiaoYi") == ["天边的云"]  # 这个号没设备注
    assert mentions.other_names(contact, None) == ["天边的云"]
    assert mentions.other_names(None, "pingtai") == []

def test_without_mentions():
    assert mentions.without_mentions("@张三 @张三丰 您好", ["张三", "张三丰"]) == "您好"
    assert mentions.without_mentions("好的 @李四 看下", ["李四"]) == "好的 看下"


def test_members_leave_out_the_sending_account(sending, monkeypatch):
    """发送电脑上的客服账号 @ 不了自己：工作台发出的回复在存档里是它说的，就不列进名单。"""
    _msg(sending, 1)
    monkeypatch.setattr(mentions, "_directory_members", lambda channel, group_id: {CUST: "张三", "kefu": "客服小易"})
    assert _send(sending, "好的，我看一下", []).status_code == 201
    task = _claim(sending)
    sending.post(f"/api/agent/tasks/{task['id']}/result", headers=AUTH, json={"agent_id": "pc1", "ok": True})
    names = lambda: [m["name"] for m in sending.get(  # noqa: E731
        "/api/conversation/members", params={"channel": "wecom", "group_id": "wrABC"}).json()]
    assert names() == ["张三", "客服小易"]
    _msg(sending, 2, sender="kefu", name="客服小易", content="好的，我看一下")  # 存档拉回来了：是客服账号发的
    assert names() == ["张三"]


def test_sending_account_only_matched_in_same_group_within_ten_minutes(sending, monkeypatch):
    """认发送号只看发出后 10 分钟内、同一个群里一字不差的那句：别的群、发出以前、过了 10 分钟说同样的话的同事都不算。"""
    _msg(sending, 1)
    names = {CUST: "张三", "kefu": "客服小易", "laowang": "老王", "xiaoli": "小李", "dazhang": "大张"}
    monkeypatch.setattr(mentions, "_directory_members", lambda channel, group_id: names)
    assert _send(sending, "收到，马上看", []).status_code == 201
    task = _claim(sending)
    sending.post(f"/api/agent/tasks/{task['id']}/result", headers=AUTH, json={"agent_id": "pc1", "ok": True})
    _msg(sending, 2, sender="xiaoli", name="小李", content="收到，马上看", minutes_ago=5)  # 发出以前就说过
    _msg(sending, 3, sender="dazhang", name="大张", content="收到，马上看", minutes_ago=-11)  # 过了 10 分钟
    other = {**GROUP, "group_id": "wrOTHER", "group_name": "另一个客户群", "external_id": "o1",
             "sent_at": datetime.now(timezone.utc).isoformat(), "sender_id": "laowang", "sender_name": "老王",
             "content": "收到，马上看"}
    assert sending.post("/api/messages", json=other).status_code == 201  # 别的群
    _msg(sending, 4, sender="kefu", name="客服小易", content="收到，马上看")  # 存档拉回来了：是客服账号发的
    got = [m["name"] for m in sending.get("/api/conversation/members", params={"channel": "wecom", "group_id": "wrABC"}).json()]
    assert "客服小易" not in got
    assert {"小李", "大张"} <= set(got)
    with db.SessionLocal() as session:
        assert mentions._matched_senders(session, Channel.WECOM) == {"kefu"}


def test_customer_saying_the_same_words_is_not_the_sending_account(sending, monkeypatch):
    """12-11 #27：工作台发出「好的」，1 秒后客户也回「好的」，客户被当成发送账号，@ 名单里没了她"""
    _msg(sending, 1)
    monkeypatch.setattr(mentions, "_directory_members", lambda channel, group_id: {CUST: "张三", CUST2: "汪科蓉", "kefu": "客服小易"})
    assert _send(sending, "好的", []).status_code == 201
    task = _claim(sending)
    sending.post(f"/api/agent/tasks/{task['id']}/result", headers=AUTH, json={"agent_id": "pc1", "ok": True})
    _msg(sending, 2, sender="kefu", name="客服小易", content="好的")
    _msg(sending, 3, sender=CUST2, name="汪科蓉", content="好的")
    _msg(sending, 4, sender=CUST, name="张三", content="好的")
    names = [m["name"] for m in sending.get("/api/conversation/members", params={"channel": "wecom", "group_id": "wrABC"}).json()]
    assert sorted(names) == ["张三", "汪科蓉"]


def test_members_list_other_teams_accounts(sending, monkeypatch):
    """泡泡 #75 曹俊：会话里能 @ 我方别的组用的号（平台-小帆、平台-小数、小易），标组名；自己组发消息的那个号 @ 不了自己，不列。"""
    teams = {t["name"]: t["id"] for t in sending.get("/api/teams").json()}
    me = sending.get("/api/auth/me").json()["id"]
    assert sending.patch(f"/api/staff/{me}", json={"team_id": teams["中台组"]}).status_code == 200
    r = sending.post("/api/agent/heartbeat", headers=AUTH, json={"agent_id": "pc2", "wecom_ready": True})
    assert r.status_code == 200
    assert sending.patch("/api/send/agents/pc1", json={"account_id": "pingtai-xiaofan", "team_id": teams["中台组"]}).status_code == 200
    assert sending.patch("/api/send/agents/pc2", json={"account_id": "XiaoYi", "team_id": teams["BI 组"]}).status_code == 200
    _msg(sending, 1)
    monkeypatch.setattr(mentions, "_directory_members", lambda channel, group_id: {
        CUST: "张三", "pingtai-xiaofan": "平台-小帆", "XiaoYi": "小易", "huyaomin": "胡耀民"})
    got = {m["name"]: m.get("account_team") for m in sending.get(
        "/api/conversation/members", params={"channel": "wecom", "group_id": "wrABC"}).json()}
    assert got == {"张三": None, "小易": "BI 组", "胡耀民": None}  # 自己组的平台-小帆不列
    # 正好排给被 @ 的那个号发：号 @ 不了自己，那个 @ 照普通文字发，不报没 @ 上
    assert _send(sending, "@小易 @张三 麻烦看下", [{"user_id": "XiaoYi", "name": "小易"},
                                                 {"user_id": CUST, "name": "张三"}]).status_code == 201
    task = mentions.for_agent  # 直接按发送电脑领任务时的逻辑看
    with db.SessionLocal() as session:
        from app.models import SendTask
        row = session.query(SendTask).order_by(SendTask.created_at.desc()).first()
        assert [m.name for m in task(session, row, "pc2")] == ["张三"]
        assert [m.name for m in task(session, row, "pc1")] == ["小易", "张三"]


def test_ops_team_without_partner_setting_uses_ops_shift():
    """中台运维在团队设置里没填「服务哪个组」：按组名认，看运维班（12-18 上线后核对发现）。"""
    from app import duty_roster
    from app.models import Team

    assert duty_roster.shift_of(Team(name="中台运维")) == "ops"
    assert duty_roster.shift_of(Team(name="中台组")) == "support"
    assert duty_roster.shift_of(Team(name="BI 运维")) is None
    assert duty_roster.shift_of(Team(name="BI 组")) is None
