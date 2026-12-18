"""会话监控：哪些会话算进来、回没回、三种报警、下班时间、别人的群看不到客户说的话。"""
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import db
from app.main import app
from app.metrics import live
from app.models import (Channel, Conversation, ConversationHandler, ConversationJoin, ConversationTakeover, CustomerGroupLink,
                        GroupOwner, GroupName, Message, Staff, Suggestion, SuggestionStatus, Team)

URL = "/api/live/conversations"
S = SuggestionStatus
W = Channel.WECOM
BJ = timezone(timedelta(hours=8))


def at(d=16, h=10, m=0):
    return datetime(2026, 12, d, h, m, tzinfo=BJ).astimezone(timezone.utc)


@pytest.fixture(autouse=True)
def _now(monkeypatch):
    # 2026-12-16 周三 11:00（北京时间）
    monkeypatch.setattr(live, "_now", lambda: at(16, 11))
    live._cache.clear()
    yield
    live._cache.clear()


def conversation(session, gid="g1", start=None, end=None, assignee_id=None, assigned_at=None, **kw):
    c = Conversation(channel=W, group_id=gid, opened_at=start or at(), ended_at=end, **kw)
    session.add(c)
    session.flush()
    if assignee_id:
        session.add(ConversationHandler(conversation_id=c.id, staff_id=assignee_id, assigned_at=assigned_at or c.opened_at))
        session.flush()
    return c


def ask(session, c, when, status=S.READY, reply=None, content="报表导出一直转圈", name="银行客户-有数项目群", **kw):
    msg = Message(channel=c.channel, group_id=c.group_id, group_name=name, external_id=str(uuid.uuid4()),
                  sender_id="wmCustomer", sender_name="王经理", content=content, sent_at=when)
    session.add(msg)
    session.flush()
    row = Suggestion(message_id=msg.id, status=status, handled_at=reply, **kw)
    session.add(row)
    session.flush()
    return row


def get(client, **params):
    r = client.get(URL, params=params)
    assert r.status_code == 200, r.text
    return r.json()


def by_group(data):
    return {r["group_id"]: r for r in data["rows"]}


def kinds(row):
    return {a["kind"] for a in row["alerts"]}


def test_today_rows_reply_and_alerts(client):
    with db.SessionLocal() as session:
        team = session.query(Team).filter_by(name="BI 组").one()
        me = session.query(Staff).filter_by(username="lisi").one()
        me.team_id = team.id
        # 9:00 进来，9:05 回了：没报警
        a = conversation(session, "a", at(16, 9), assignee_id=me.id, assigned_at=at(16, 9))
        ask(session, a, at(16, 9), S.ADOPTED, sent_at=at(16, 9, 5))
        # 9:30 进来，一直没回，等到 11:00 已 90 分钟：零回复 + 响应超时
        b = conversation(session, "b", at(16, 9, 30))
        ask(session, b, at(16, 9, 30))
        # 10:50 进来还没回，等了 10 分钟：不报警
        c = conversation(session, "c", at(16, 10, 50), assignee_id=me.id, assigned_at=at(16, 10, 51))
        ask(session, c, at(16, 10, 50))
        # 昨天就开着、今天客户又问：算进来；昨天回过，所以不算零回复；开着没结束不算会话超时
        d = conversation(session, "d", at(15, 14), assignee_id=me.id, assigned_at=at(15, 14))
        ask(session, d, at(15, 14), S.ANSWERED, reply=at(15, 14, 2))
        ask(session, d, at(16, 9, 10))
        # 昨天开、今天没动静：不算
        e = conversation(session, "e", at(15, 16))
        ask(session, e, at(15, 16), S.ANSWERED, reply=at(15, 16, 1))
        # 今天 8:00（下班时间）进来、已结束，结束时没回：零回复 + 响应超时（结束时都没回）
        f = conversation(session, "f", at(16, 8), end=at(16, 9, 10), ended_by="李四")
        ask(session, f, at(16, 8), S.CLOSED)
        # 我方主动发起
        conversation(session, "g", at(16, 10), started_by="李四", assignee_id=me.id, assigned_at=at(16, 10))
        # 测试群不列
        t = conversation(session, "t", at(16, 10))
        ask(session, t, at(16, 10), name="测试1群-外部客户两个员工账号")
        session.add(CustomerGroupLink(channel=W, group_id="a", customer="甲银行", source="manual"))
        session.add(GroupName(channel=W, group_id="b", name="零售客户-有数运维群"))
        session.commit()

    data = get(client)
    rows = by_group(data)
    assert set(rows) == {"a", "b", "c", "d", "f", "g"}
    assert [r["group_id"] for r in data["rows"]][:2] == ["c", "g"]  # 新进来的在前
    assert data["label"] == "今天"

    assert rows["a"]["reply_state"] == "replied" and rows["a"]["alerts"] == []
    assert rows["a"]["first_response_seconds"] == 300
    assert rows["a"]["customer"] == "甲银行"
    assert rows["a"]["handlers"][0]["name"] == "李四" and rows["a"]["handlers"][0]["team"] == "BI 组"
    assert rows["a"]["can_open"] and rows["a"]["mine"]

    assert rows["b"]["group_name"] == "零售客户-有数运维群"
    assert rows["b"]["status"] == "unassigned"
    assert rows["b"]["reply_state"] == "waiting" and rows["b"]["waited_seconds"] == 90 * 60
    assert kinds(rows["b"]) == {"zero_reply", "slow"}

    assert rows["c"]["alerts"] == [] and rows["c"]["reply_state"] == "waiting"

    assert rows["d"]["continued"] and rows["d"]["arrived_at"].startswith("2026-12-16T01:10")
    assert kinds(rows["d"]) == {"slow"}  # 今天 9:10 那条等了 110 分钟；会话虽然昨天 14:00 就开着，不算会话超时
    assert rows["d"]["reply_state"] == "waiting"  # 今天的那条还没回（昨天回过的不算今天）

    assert rows["f"]["off_hours"] and rows["f"]["status"] == "ended"
    assert rows["f"]["reply_state"] == "missed"
    assert kinds(rows["f"]) == {"zero_reply", "slow"}

    assert rows["g"]["reply_state"] == "started" and rows["g"]["alerts"] == []
    assert not rows["a"]["off_hours"]


def test_thresholds_from_page(client):
    with db.SessionLocal() as session:
        c = conversation(session, "a", at(16, 9))
        ask(session, c, at(16, 9), S.ADOPTED, sent_at=at(16, 9, 20))
        session.commit()
    assert kinds(get(client)["rows"][0]) == set()
    row = get(client, response_minutes=10, session_hours=1)["rows"][0]
    assert kinds(row) == {"slow"}  # 20 分钟才回；开到现在 2 小时，但只来回了 20 分钟，不算会话超时
    assert "超过 10 分钟才回" in [a for a in row["alerts"] if a["kind"] == "slow"][0]["detail"]


def test_session_timeout_is_first_to_last_message(client):
    with db.SessionLocal() as session:
        # 上周五开着没结束，今天 9:10 客户又问、9:12 回了，10:40 又问、10:45 回了：从 9:10 到 10:45 是 1.6 个工作小时
        old = conversation(session, "old", at(11, 14))
        ask(session, old, at(11, 14), S.ANSWERED, reply=at(11, 14, 2))
        ask(session, old, at(16, 9, 10), S.ANSWERED, reply=at(16, 9, 12))
        ask(session, old, at(16, 10, 40), S.ANSWERED, reply=at(16, 10, 45))
        # 9:00 问了一句一直没回：只算响应超时，不算会话超时
        quiet = conversation(session, "quiet", at(16, 9))
        ask(session, quiet, at(16, 9))
        # 昨天 20:00（下班后）进来，今天 10:30 才回：从今天 9:00 上班算，1.5 个工作小时
        night = conversation(session, "night", at(15, 20))
        ask(session, night, at(15, 20), S.ANSWERED, reply=at(16, 10, 30))
        session.commit()
    rows = by_group(get(client))
    assert "long" not in kinds(rows["old"])
    rows = by_group(get(client, session_hours=1))
    assert [a for a in rows["old"]["alerts"] if a["kind"] == "long"][0]["detail"] == \
        "从进来到最后一条消息过了 1.6 个工作小时，超过 1 小时"
    assert kinds(rows["quiet"]) == {"zero_reply", "slow"}
    assert "long" not in kinds(by_group(get(client, range="offhours"))["night"])
    night = by_group(get(client, range="offhours", session_hours=1))["night"]
    assert [a for a in night["alerts"] if a["kind"] == "long"][0]["detail"].startswith("从进来到最后一条消息过了 1.5 个")


def test_off_hours_window(client):
    with db.SessionLocal() as session:
        for gid, when in [("before", at(15, 18, 20)), ("night", at(15, 21)), ("early", at(16, 8, 30)), ("work", at(16, 9, 30))]:
            c = conversation(session, gid, when)
            ask(session, c, when)
        session.commit()
    data = get(client, range="offhours")
    assert set(by_group(data)) == {"night", "early"}
    assert data["label"] == "12月15日 18:30 下班后到12月16日 9:00 上班"
    assert all(r["off_hours"] for r in data["rows"])
    # 今天里下班时间进来的会标出来
    rows = by_group(get(client))
    assert rows["early"]["off_hours"] and not rows["work"]["off_hours"]


def test_off_hours_window_shapes(monkeypatch):
    # 周一上午：从上周五 18:30 到周一 9:00
    w = live.window("offhours", None, at(14, 10))
    assert (w.since, w.until) == (at(11, 18, 30), at(14, 9))
    # 周三晚上 20:00：从今天 18:30 到现在
    w = live.window("offhours", None, at(16, 20))
    assert (w.since, w.until) == (at(16, 18, 30), at(16, 20))
    # 周三早上 8:00：从周二 18:30 到现在
    w = live.window("offhours", None, at(16, 8))
    assert (w.since, w.until) == (at(15, 18, 30), at(16, 8))
    # 周六：从周五 18:30 起
    w = live.window("offhours", None, at(12, 15))
    assert w.since == at(11, 18, 30)
    # 某一天：整天；今天只到现在
    w = live.window("day", date(2026, 12, 15), at(16, 11))
    assert (w.since, w.until) == (at(15, 0), at(16, 0))
    assert live.window("yesterday", None, at(16, 11)).since == at(15, 0)


def test_day_and_validation(client):
    with db.SessionLocal() as session:
        c = conversation(session, "y", at(15, 10), end=at(15, 10, 30))
        ask(session, c, at(15, 10), S.ADOPTED, sent_at=at(15, 10, 1))
        session.commit()
    assert set(by_group(get(client, range="yesterday"))) == {"y"}
    assert set(by_group(get(client, range="day", day="2026-12-15"))) == {"y"}
    assert get(client)["rows"] == []
    assert client.get(URL, params={"range": "day"}).status_code == 422
    assert client.get(URL, params={"range": "day", "day": "2026-12-17"}).status_code == 422
    assert client.get(URL, params={"range": "week"}).status_code == 422


def test_support_sees_all_but_only_own_text(client):
    info = dict(username="jiangyu", password="test-12345")
    assert client.post("/api/staff", json=dict(**info, name="姜瑜", role="support")).status_code == 201
    with db.SessionLocal() as session:
        jy = session.query(Staff).filter_by(username="jiangyu").one()
        other = session.query(Staff).filter_by(username="lisi").one()
        mine = conversation(session, "mine", at(16, 10), assignee_id=jy.id, assigned_at=at(16, 10))
        ask(session, mine, at(16, 10), content="我的群的问题")
        owned = conversation(session, "owned", at(16, 10, 5), assignee_id=other.id, assigned_at=at(16, 10, 5))
        ask(session, owned, at(16, 10, 5), content="我负责的群")
        session.add(GroupOwner(channel=W, group_id="owned", owner_id=jy.id))
        theirs = conversation(session, "theirs", at(16, 10, 10), assignee_id=other.id, assigned_at=at(16, 10, 10))
        ask(session, theirs, at(16, 10, 10), content="别人群里的话")
        session.commit()
    c = TestClient(app)
    assert c.post("/api/auth/login", json=info).status_code == 200
    rows = by_group(get(c))
    assert set(rows) == {"mine", "owned", "theirs"}
    assert rows["mine"]["mine"] and rows["mine"]["can_open"] and rows["mine"]["last_text"] == "我的群的问题"
    assert not rows["owned"]["mine"] and rows["owned"]["can_open"]
    assert not rows["theirs"]["can_open"] and rows["theirs"]["last_text"] is None
    assert rows["theirs"]["handlers"][0]["name"] == "李四"

    dev = dict(username="dev1", password="test-12345")
    assert client.post("/api/staff", json=dict(**dev, name="开发甲", role="developer")).status_code == 201
    d = TestClient(app)
    assert d.post("/api/auth/login", json=dev).status_code == 200
    assert d.get(URL).status_code == 403


def test_merged_round_waits_from_first_message(client):
    with db.SessionLocal() as session:
        c = conversation(session, "m", at(16, 10, 0))
        lead = ask(session, c, at(16, 10, 40), content="补充：是 6.2 版本")
        ask(session, c, at(16, 10, 0), S.MERGED, merged_into=lead.id, content="导出报错了")
        session.commit()
    row = get(client)["rows"][0]
    assert row["asked"] == 1 and row["waiting"] == 1
    assert row["waited_seconds"] == 60 * 60  # 从 10:00 那句算起，不从 10:40 算
    assert kinds(row) == {"zero_reply", "slow"}
    assert row["last_text"] == "补充：是 6.2 版本"


def test_each_team_handler_listed(client):
    with db.SessionLocal() as session:
        bi = session.query(Team).filter_by(name="BI 组").one()
        zt = session.query(Team).filter_by(name="中台组").one()
        me = session.query(Staff).filter_by(username="lisi").one()
        other = Staff(name="唐已杰", username="tangyijie", password_hash="x", team_id=zt.id)
        session.add(other)
        session.flush()
        c = conversation(session, "both", at(16, 10), assignee_id=me.id, assigned_at=at(16, 10))
        # 中台那一份 10:05 分给唐已杰；跨组转来的人仍记在原来那组名下
        session.add(ConversationHandler(conversation_id=c.id, staff_id=other.id, team_id=bi.id, assigned_at=at(16, 10, 5)))
        ask(session, c, at(16, 10))
        session.commit()
    row = get(client)["rows"][0]
    assert [(h["name"], h["team"]) for h in row["handlers"]] == [("李四", None), ("唐已杰", "BI 组")]
    assert row["handlers"][1]["assigned_at"].startswith("2026-12-16T02:05")
    assert [h["how"] for h in row["handlers"]] == [None, None]  # 按规则分的没有记录，页面写「分到」


def test_handler_shows_who_transferred(client):
    """同事点「转给」、不在线转交、「我来接」：监控页写清怎么到他手上的（12-18 泡泡 #74 魏璐璐）。"""
    with db.SessionLocal() as session:
        me = session.query(Staff).filter_by(username="lisi").one()
        wb = Staff(name="王博", username="wangbo", password_hash="x")
        hx = Staff(name="何焕鑫", username="hehuanxin", password_hash="x")
        session.add_all([wb, hx])
        session.flush()
        a = conversation(session, "a", at(16, 10), assignee_id=me.id, assigned_at=at(16, 10, 5))
        session.add(ConversationJoin(conversation_id=a.id, channel=W, group_id="a", staff_id=me.id, staff_name="李四",
                                     by_id=hx.id, by_name="何焕鑫", kind="transfer", side="team", from_name="何焕鑫",
                                     at=at(16, 10, 5)))
        b = conversation(session, "b", at(16, 10), assignee_id=hx.id, assigned_at=at(16, 10, 6))
        session.add(ConversationJoin(conversation_id=b.id, channel=W, group_id="b", staff_id=hx.id, staff_name="何焕鑫",
                                     kind="away_switch", side="team", from_name="王博", at=at(16, 10, 6)))
        c = conversation(session, "c", at(16, 10), assignee_id=wb.id, assigned_at=at(16, 10, 7))
        session.add(ConversationTakeover(conversation_id=c.id, channel=W, group_id="c", by_id=wb.id, by_name="王博",
                                         from_id=hx.id, from_name="何焕鑫", at=at(16, 10, 7)))
        # 早先转来过、后来又按规则重新分到的：只看分到那一刻的记录
        d = conversation(session, "d", at(16, 9), assignee_id=me.id, assigned_at=at(16, 10, 30))
        session.add(ConversationJoin(conversation_id=d.id, channel=W, group_id="d", staff_id=me.id, staff_name="李四",
                                     by_id=hx.id, by_name="何焕鑫", kind="transfer", side="team", at=at(16, 9, 10)))
        for conv in (a, b, c, d):
            ask(session, conv, at(16, 10))
        session.commit()
    rows = by_group(get(client))
    assert {g: rows[g]["handlers"][0]["how"] for g in "abcd"} == {
        "a": "何焕鑫 转来", "b": "王博不在线转来", "c": "从何焕鑫手上接过来", "d": None}
