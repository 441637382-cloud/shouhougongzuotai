"""接入的企业微信号都不在的群：消息照存，不开会话、不分人、不生成建议、列表里不显示（12-08）。"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app import db, reach, routing
from app.config import settings
from app.ingest import save_message
from app.models import Channel, Conversation, Message, Staff, Suggestion, SuggestionStatus, SyncCursor
from app.schemas import MessageIn
from tests.test_routing import _member
from tests.test_sending import AUTH

CUSTOMER = "wmAbCdEfGhIjKlMnOpQrStUvWxYz012345"
OTHER = "wmZyXwVuTsRqPoNmLkJiHgFeDcBa543210"
FAN = "PingTai-XiaoFan"  # 还没接入的号
T0 = datetime.now(timezone.utc) - timedelta(hours=1)
_n = iter(range(10_000))


@pytest.fixture
def agents(client, monkeypatch):
    """两台发送电脑：登录数帆小易（XiaoYi）、平台-小数（pingtai）。"""
    monkeypatch.setattr(settings, "send_agent_token", "test-token")
    for agent, account in (("客服电脑1", "XiaoYi"), ("客服电脑2", "pingtai")):
        r = client.post("/api/agent/heartbeat", headers=AUTH, json={"agent_id": agent, "wecom_ready": True})
        assert r.status_code == 200
        assert client.patch(f"/api/send/agents/{agent}", json={"account_id": account}).status_code == 200
    return client


def _msg(client, group, tolist, sender=CUSTOMER, name=None):
    """会话存档进来的一条群消息：tolist 是收到这条的群成员（None 表示报文里没有 tolist）。"""
    n = next(_n)
    raw = {"msgid": f"{group}-{n}", "action": "send", "from": sender, "roomid": group}
    if tolist is not None:
        raw["tolist"] = tolist
    r = client.post("/api/messages", json={
        "channel": "wecom", "external_id": f"{group}-{n}", "group_id": group, "group_name": name,
        "is_external_group": True, "sender_id": sender, "content": f"问题{n}",
        "sent_at": (T0 + timedelta(seconds=n)).isoformat(), "raw": raw,
    })
    assert r.status_code == 201, r.text


def _groups(c, **params):
    return {g["group_id"]: g for g in c.get("/api/groups", params=params).json()}


def _directory(c):
    return {g["group_id"] for g in c.get("/api/groups/directory").json()}


def _conv(group):
    with db.SessionLocal() as s:
        return s.scalar(select(Conversation).where(Conversation.group_id == group)
                        .order_by(Conversation.opened_at.desc()).limit(1))


def _suggestions(group):
    with db.SessionLocal() as s:
        return list(s.scalars(select(Suggestion).join(Message, Message.id == Suggestion.message_id)
                              .where(Message.group_id == group)))


def test_group_without_our_accounts_is_stored_but_not_shown_or_assigned(agents):
    _member(agents, "姜瑜", "BI 组")
    # 只有还没接入的平台-小帆和 WangSong 在的群（客户自己建的群，查不到群名）
    _msg(agents, "wrFan", [FAN, "WangSong", OTHER])
    _msg(agents, "wrFan", [FAN, "WangSong", CUSTOMER], sender=OTHER)
    # 有数帆小易的群照常
    _msg(agents, "wrOurs", ["XiaoYi", "YiYongJie", OTHER], name="长安汽车-网易-BI-支持")

    assert len(agents.get("/api/messages", params={"group_id": "wrFan"}).json()) == 2  # 消息照存
    assert _conv("wrFan") is None and _suggestions("wrFan") == []  # 不开会话、不生成建议
    groups = _groups(agents)  # 管理员看全部，也看不到
    assert "wrFan" not in groups and groups["wrOurs"]["handlers"][0]["name"] == "姜瑜"
    assert "wrFan" not in _groups(agents, view="todo") and "wrFan" not in _groups(agents, view="unassigned")
    assert "wrFan" not in _directory(agents) and "wrOurs" in _directory(agents)

    # 把数帆小易拉进群：再来消息就照常显示、按规则分
    _msg(agents, "wrFan", [FAN, "WangSong", "XiaoYi", OTHER])
    assert _groups(agents)["wrFan"]["handlers"][0]["name"] == "姜瑜"
    assert len(_suggestions("wrFan")) == 1
    assert "wrFan" in _directory(agents)


def test_our_account_speaking_counts_as_in_group(agents):
    _msg(agents, "wrSpoke", ["WangSong", CUSTOMER], sender="pingtai")  # 平台-小数自己发的，tolist 里没有它
    assert "wrSpoke" in _groups(agents)


def test_new_account_shows_its_groups_at_once(agents):
    _msg(agents, "wrFan", [FAN, OTHER])
    assert "wrFan" not in _groups(agents)
    # 平台-小帆接成发送号（第三台发送电脑）：不用等新消息
    r = agents.post("/api/agent/heartbeat", headers=AUTH, json={"agent_id": "客服电脑3", "wecom_ready": True})
    assert r.status_code == 200
    assert "wrFan" in _groups(agents)  # 还没认出登录的号：判断不了，照旧显示
    assert agents.patch("/api/send/agents/客服电脑3", json={"account_id": FAN}).status_code == 200
    assert "wrFan" in _groups(agents)


def test_account_removed_from_group_ends_open_conversation(agents):
    _member(agents, "姜瑜", "BI 组")
    _msg(agents, "wrLeft", ["XiaoYi", OTHER])
    assert routing.handlers(_conv("wrLeft"))
    # 数帆小易被移出群后客户又发了消息
    _msg(agents, "wrLeft", ["WangSong", OTHER])
    conv = _conv("wrLeft")
    assert conv.ended_at is not None and conv.ended_by == reach.ENDED_BY and conv.closed_count == 1
    sug = _suggestions("wrLeft")
    assert [s.status for s in sug] == [SuggestionStatus.CLOSED] and sug[0].note == reach.NOTE
    assert "wrLeft" not in _groups(agents)


def test_cannot_judge_keeps_old_behavior(client, monkeypatch):
    _member(client, "姜瑜", "BI 组")
    # 还没有发送电脑：判断不了
    _msg(client, "wrA", [FAN, OTHER])
    assert _groups(client)["wrA"]["handlers"][0]["name"] == "姜瑜"
    # 有发送电脑、还没认出登录的号：也判断不了
    monkeypatch.setattr(settings, "send_agent_token", "test-token")
    assert client.post("/api/agent/heartbeat", headers=AUTH, json={"agent_id": "pc1", "wecom_ready": True}).status_code == 200
    _msg(client, "wrB", [FAN, OTHER])
    assert _groups(client)["wrB"]["handlers"]
    # 认出号以后，报文里没有 tolist 的群（联调假数据等）照旧显示
    assert client.patch("/api/send/agents/pc1", json={"account_id": "XiaoYi"}).status_code == 200
    _msg(client, "wrC", None)
    assert "wrC" in _groups(client)
    # 判断不了时分出去的 wrB：处理人还在处理，先留着；群里再来消息时才结束、不再显示
    assert _groups(client)["wrB"]["handlers"]
    _msg(client, "wrB", [FAN, OTHER])
    assert "wrB" not in _groups(client) and _conv("wrB").ended_by == reach.ENDED_BY


def test_feishu_and_single_chat_untouched(agents):
    r = agents.post("/api/messages", json={
        "channel": "feishu", "external_id": "f1", "group_id": "oc_1", "group_name": "飞书群", "is_external_group": True,
        "sender_id": "ou_customer", "content": "你好", "sent_at": T0.isoformat(), "raw": {"tolist": [FAN]}})
    assert r.status_code == 201
    assert "oc_1" in _groups(agents)
    with db.SessionLocal() as s:
        assert not reach.unreachable(s, Channel.WECOM, f"single:XiaoYi:{CUSTOMER}")


def _seed_old(group, tolist, assignee=None):
    """上线前就开着的会话：消息和建议直接写库（不走入库时的判断）。"""
    with db.SessionLocal() as s:
        msg, _ = save_message(s, MessageIn(channel=Channel.WECOM, external_id=f"old-{group}", group_id=group,
                                           sender_id=CUSTOMER, content="还在吗", sent_at=T0,
                                           raw={"from": CUSTOMER, "tolist": tolist}))
        s.add(Suggestion(message_id=msg.id, status=SuggestionStatus.READY, content="您好"))
        conv = Conversation(channel=Channel.WECOM, group_id=group, opened_at=T0)
        s.add(conv)
        if assignee:
            staff = s.get(Staff, uuid.UUID(assignee))
            routing.add_handler(s, conv, staff, staff.team_id)
        s.commit()


def test_release_once_ends_existing_conversations(agents):
    jy, _ = _member(agents, "姜瑜", "BI 组")
    _seed_old("wrOld", [FAN, "WangSong"], assignee=jy)
    _seed_old("wrKeep", ["XiaoYi"], assignee=jy)
    _seed_old("wrWait", [FAN])  # 没分出去的
    with db.SessionLocal() as s:
        assert routing.assign_waiting(s) == 0  # 没接入的群不分
        assert reach.release_once(s) == 2
        assert reach.release_once(s) == 0  # 只跑一次
    assert _conv("wrOld").ended_by == reach.ENDED_BY and _conv("wrWait").ended_at is not None
    assert _conv("wrKeep").ended_at is None
    assert [x.status for x in _suggestions("wrOld")] == [SuggestionStatus.CLOSED]
    assert [x.status for x in _suggestions("wrKeep")] == [SuggestionStatus.READY]


def test_release_once_waits_when_accounts_unknown(client, monkeypatch):
    monkeypatch.setattr(settings, "send_agent_token", "test-token")
    assert client.post("/api/agent/heartbeat", headers=AUTH, json={"agent_id": "pc1", "wecom_ready": True}).status_code == 200
    _seed_old("wrOld", [FAN])
    with db.SessionLocal() as s:
        assert reach.release_once(s) == 0
        assert s.get(SyncCursor, reach.RELEASE_KEY) is None  # 没记「跑过」，认出号后下次启动再跑
    assert _conv("wrOld").ended_at is None


def test_offline_agent_still_counts(agents):
    """发送电脑停了好几天（超过「忘掉」的天数）：它的号所在的群照常显示，不因为电脑停了就不见。"""
    _msg(agents, "wrMid", ["pingtai", OTHER])
    with db.SessionLocal() as s:
        from app.models import SendAgent
        s.get(SendAgent, "客服电脑2").last_seen = datetime.now(timezone.utc) - timedelta(days=30)
        s.commit()
    assert "wrMid" in _groups(agents)


class FakeDirectory:
    """企业微信群成员名单：群 → 成员 id；None 表示接口查不到这个群；没列的群返回空（没查成）。"""

    def __init__(self, rosters):
        self.rosters, self.calls = rosters, []

    def roster(self, group_id, max_age=None):
        self.calls.append(group_id)
        value = self.rosters.get(group_id, set())
        return None if value is None else set(value)


@pytest.fixture
def directory(monkeypatch):
    d = FakeDirectory({})
    monkeypatch.setattr(reach, "_directory", lambda: d)
    return d


def test_account_added_after_last_message_still_shown(agents, directory):
    """比心、印闪：最后一条消息时小易还没进群（收件人名单里没有），后来拉进群、之后没人说话（12-08 用户截图小易在）。"""
    jy, _ = _member(agents, "姜瑜", "BI 组")
    directory.rosters.update({"wrBixin": {"XiaoYi", "YiYongJie", OTHER}, "wrFeiniao": {"YiYongJie", OTHER},
                              "wrNoName": None})
    _seed_old("wrBixin", ["YiYongJie"], assignee=jy)
    _seed_old("wrFeiniao", ["YiYongJie"], assignee=jy)
    _seed_old("wrNoName", [FAN, "WangSong"], assignee=jy)  # 客户自己建的群：接口查不到，只能看收件人名单
    with db.SessionLocal() as s:
        assert reach.release_once(s) == 2
    assert _conv("wrBixin").ended_at is None
    assert _conv("wrFeiniao").ended_by == reach.ENDED_BY and _conv("wrNoName").ended_by == reach.ENDED_BY
    groups = _groups(agents)
    assert "wrBixin" in groups and "wrFeiniao" not in groups and "wrNoName" not in groups
    # 客户在比心群里再问：照常开会话、分人
    _msg(agents, "wrBixin", ["YiYongJie", OTHER])
    assert len(_suggestions("wrBixin")) == 2


def test_list_never_asks_wecom_and_refresh_fills_in(agents, directory):
    directory.rosters["wrFeiniao"] = {"YiYongJie", OTHER}
    with db.SessionLocal() as s:
        save_message(s, MessageIn(channel=Channel.WECOM, external_id="fn-1", group_id="wrFeiniao", sender_id=CUSTOMER,
                                  content="在吗", sent_at=T0, raw={"from": CUSTOMER, "tolist": ["YiYongJie"]}))
    # 页面请求不现查企业微信：还没查过成员名单的，先照旧显示
    assert "wrFeiniao" in _groups(agents) and directory.calls == []
    with db.SessionLocal() as s:
        assert reach.refresh(s) == 1  # 后台一轮查好
    assert "wrFeiniao" not in _groups(agents) and directory.calls == ["wrFeiniao"]
    with db.SessionLocal() as s:
        assert reach.refresh(s) == 0  # 不到 DIR_RECHECK 不重查


def test_pulled_into_group_shows_without_new_message(agents, directory, monkeypatch):
    directory.rosters["wrSupor"] = {"YiYongJie", OTHER}
    _msg(agents, "wrSupor", ["YiYongJie", OTHER])
    assert "wrSupor" not in _groups(agents) and _conv("wrSupor") is None
    # 把小易拉进群，群里没人说话：后台重查成员名单后就出现
    directory.rosters["wrSupor"] = {"YiYongJie", "XiaoYi", OTHER}
    monkeypatch.setattr(reach, "DIR_RECHECK", 0)
    with db.SessionLocal() as s:
        reach.refresh(s)
    assert "wrSupor" in _groups(agents)


def test_roster_lookup_failed_keeps_old_behavior(agents, directory):
    """成员名单没查成（网络出错等，返回空）：照旧显示、分配。"""
    _member(agents, "姜瑜", "BI 组")
    _msg(agents, "wrErr", ["YiYongJie", OTHER])
    assert _groups(agents)["wrErr"]["handlers"][0]["name"] == "姜瑜"
