"""会话分流和可见范围。"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app import db, routing
from app.config import settings
from app.main import app
from app.models import Channel, Conversation, Team

CUSTOMER = "wmAbCdEfGhIjKlMnOpQrStUvWxYz012345"
T0 = datetime.now(timezone.utc) - timedelta(hours=1)
_n = iter(range(10_000))


def _msg(client, group, sender=CUSTOMER):
    n = next(_n)
    r = client.post("/api/messages", json={
        "channel": "wecom", "external_id": f"{group}-{n}", "group_id": group, "group_name": f"{group}群",
        "is_external_group": True, "sender_id": sender, "content": f"问题{n}",
        "sent_at": (T0 + timedelta(seconds=n)).isoformat(),
    })
    assert r.status_code == 201, r.text


def _teams(client):
    return {t["name"]: t["id"] for t in client.get("/api/teams").json()}


def _member(client, name, team, online=True):
    """加一个成员；online=True 时登录（登录了就算在线），返回 (成员 id, 这个成员的客户端)。"""
    username = f"u{next(_n)}"
    r = client.post("/api/staff", json={"name": name, "username": username, "password": "secret-123",
                                        "role": "support", "team_id": _teams(client)[team]})
    assert r.status_code == 201, r.text
    c = TestClient(app)
    if online:
        assert c.post("/api/auth/login", json={"username": username, "password": "secret-123"}).status_code == 200
    return r.json()["id"], c


def _owner(client, group, staff_id):
    _msg(client, group, sender="lisi")  # 员工先在群里说过话，工作台才知道有这个群（员工发言不开会话）
    r = client.put("/api/groups/owner", json={"channel": "wecom", "group_id": group, "owner_id": staff_id})
    assert r.status_code == 204, r.text


def _group(client, group):
    return next((g for g in client.get("/api/groups").json() if g["group_id"] == group), None)


def _assignee(client, group):
    g = _group(client, group)
    return g["handlers"][0]["name"] if g and g["handlers"] else None


def _end(c, group):
    return c.post("/api/conversations/end", json={"channel": "wecom", "group_id": group})


def test_owner_online_gets_it_and_others_cannot_see(client, monkeypatch):
    # 本用例按一条消息一张建议测分流，不测一轮合并。
    monkeypatch.setattr(settings, "ai_round_window_minutes", 0)
    jy, jy_c = _member(client, "姜瑜", "BI 组")
    sb, sb_c = _member(client, "宋奔", "BI 组")
    _owner(client, "wrA", jy)
    _msg(client, "wrA")
    assert _assignee(client, "wrA") == "姜瑜"
    g = _group(jy_c, "wrA")
    assert g["owner"]["name"] == "姜瑜" and g["pending_count"] == 1
    # 同组的人看不到，也打不开、不能操作
    assert _group(sb_c, "wrA") is None
    assert sb_c.get("/api/conversation", params={"channel": "wecom", "group_id": "wrA"}).status_code == 403
    assert _end(sb_c, "wrA").status_code == 403
    assert sb_c.get("/api/inbox", params={"view": "all"}).json() == []
    sid = jy_c.get("/api/inbox").json()[0]["suggestion"]["id"]
    assert sb_c.post(f"/api/suggestions/{sid}/dismiss", json={}).status_code == 403
    # 后来的消息进同一个会话
    _msg(client, "wrA")
    assert _group(jy_c, "wrA")["pending_count"] == 2


def test_owner_offline_goes_to_least_busy_online_teammate(client):
    owner, _ = _member(client, "姜瑜", "BI 组", online=False)
    busy, busy_c = _member(client, "宋奔", "BI 组")
    free, free_c = _member(client, "史明源", "BI 组")
    _member(client, "唐已杰", "中台组")  # 别的组在线也不分给他
    # 宋奔手上已经有一个会话
    _owner(client, "wrX", busy)
    _msg(client, "wrX")
    _owner(client, "wrA", owner)
    _msg(client, "wrA")
    assert _assignee(client, "wrA") == "史明源"
    assert _group(free_c, "wrA") is not None  # 替别人处理的群也能看到
    assert _group(busy_c, "wrA") is None


def test_away_counts_as_offline_and_nobody_online_falls_back_to_owner(client):
    owner, owner_c = _member(client, "姜瑜", "BI 组")
    mate, mate_c = _member(client, "宋奔", "BI 组")
    owner_c.put("/api/auth/me/status", json={"status": "away"})
    _owner(client, "wrA", owner)
    _msg(client, "wrA")
    assert _assignee(client, "wrA") == "宋奔"
    # 全组都不在线：还是给负责人，等负责人上线
    mate_c.put("/api/auth/me/status", json={"status": "away"})
    _owner(client, "wrB", owner)
    _msg(client, "wrB")
    assert _assignee(client, "wrB") == "姜瑜"
    assert _group(owner_c, "wrB")["pending_count"] == 1


def _named_msg(client, group, name):
    n = next(_n)
    r = client.post("/api/messages", json={
        "channel": "wecom", "external_id": f"{group}-{n}", "group_id": group, "group_name": name,
        "is_external_group": True, "sender_id": CUSTOMER, "content": f"问题{n}",
        "sent_at": (T0 + timedelta(seconds=n)).isoformat(),
    })
    assert r.status_code == 201, r.text


def test_no_owner_goes_to_online_support(client):
    jy, jy_c = _member(client, "姜瑜", "BI 组")
    _msg(client, "wrA")  # 群名看不出产品线：给各组在线的人
    g = _group(client, "wrA")
    assert g["conversation_open"] and g["owner"] is None and g["handlers"][0]["name"] == "姜瑜"
    assert client.get("/api/groups", params={"view": "unassigned"}).json() == []
    assert _group(jy_c, "wrA") is not None  # 替这个群处理时看得到
    # 技术支持不能指定负责人
    assert jy_c.put("/api/groups/owner", json={"channel": "wecom", "group_id": "wrA", "owner_id": jy}).status_code == 403
    # 结束后群又回到没人负责：技术支持看不到了；列表里标出谁结束的
    assert _end(jy_c, "wrA").status_code == 201
    assert _group(jy_c, "wrA") is None
    g = _group(client, "wrA")
    assert not g["conversation_open"] and g["ended_by"] == "姜瑜" and g["ended_at"]
    _msg(client, "wrA")  # 客户又来消息：新会话进行中，不再带结束信息
    g = _group(client, "wrA")
    assert g["conversation_open"] and g["ended_by"] is None


def test_no_owner_by_product_line_and_waits_until_someone_online(client):
    _member(client, "姜瑜", "BI 组")
    busy, _ = _member(client, "宋奔", "BI 组")
    _owner(client, "wrX", busy)
    _msg(client, "wrX")  # 宋奔手上已经有一个
    _named_msg(client, "wrBI", "某银行-网易-BI-支持")
    assert _assignee(client, "wrBI") == "姜瑜"  # BI 组在线、手上最少的
    # 中台的群：中台组没人在线，不分给 BI 组的人，先等着
    _named_msg(client, "wrBD", "某证券-网易-BD-支持")
    assert _assignee(client, "wrBD") is None
    assert [x["group_id"] for x in client.get("/api/groups", params={"view": "unassigned"}).json()] == ["wrBD"]
    with db.SessionLocal() as s:
        assert routing.assign_waiting(s) == 0
    _member(client, "唐已杰", "中台组")  # 中台组有人上线了
    with db.SessionLocal() as s:
        assert routing.assign_waiting(s) == 1
    assert _assignee(client, "wrBD") == "唐已杰"
    # 管理员指定负责人后，以后的新会话按负责人走
    other, _ = _member(client, "华柄印", "中台组")
    _owner(client, "wrBD", other)
    _end(client, "wrBD")
    _named_msg(client, "wrBD", "某证券-网易-BD-支持")
    assert _assignee(client, "wrBD") == "华柄印"
    # 取消负责人：群还在，以后的新会话又按在线的人分
    client.put("/api/groups/owner", json={"channel": "wecom", "group_id": "wrBD", "owner_id": None})
    assert _group(client, "wrBD")["owner"] is None


def test_no_owner_nobody_online_waits_for_admin(client):
    jy, _ = _member(client, "姜瑜", "BI 组", online=False)
    _msg(client, "wrA")
    g = _group(client, "wrA")
    assert g["conversation_open"] and g["handlers"] == []
    # 管理员指定负责人后，正在等的会话直接分过去（负责人不在线、同组也没人在线，还是给负责人）
    _owner(client, "wrA", jy)
    assert _assignee(client, "wrA") == "姜瑜"


def test_transfer(client):
    owner, _ = _member(client, "姜瑜", "BI 组", online=False)
    mate, mate_c = _member(client, "宋奔", "BI 组")
    other, other_c = _member(client, "唐已杰", "中台组")
    _owner(client, "wrA", owner)
    _msg(client, "wrA")
    assert _assignee(client, "wrA") == "宋奔"
    body = {"channel": "wecom", "group_id": "wrA"}
    # 不相干的人不能转
    assert other_c.post("/api/conversations/assign", json={**body, "staff_id": other}).status_code == 403
    # 正在处理的人转给别人后，自己就看不到了
    r = mate_c.post("/api/conversations/assign", json={**body, "staff_id": other})
    assert r.status_code == 200 and r.json()["name"] == "唐已杰"
    assert _group(mate_c, "wrA") is None and _group(other_c, "wrA") is not None
    # 管理员能转回给群负责人
    staff = {s["name"]: s for s in client.get("/api/staff").json()}
    assert staff["唐已杰"]["open_count"] == 1
    r = client.post("/api/conversations/assign", json={**body, "staff_id": owner})
    assert r.status_code == 200 and _assignee(client, "wrA") == "姜瑜"
    # 每次「转给」都记下谁转给谁（12-18 泡泡 #74：会话被转回来，看不出是谁转的）
    joins = client.get("/api/conversation", params=body).json()["joins"]
    admin = client.get("/api/auth/me").json()["name"]
    assert [(j["kind"], j["by_name"], j["from_name"], j["staff_name"]) for j in joins] == [
        ("transfer", "宋奔", "宋奔", "唐已杰"), ("transfer", admin, "唐已杰", "姜瑜")]
    _end(client, "wrA")
    assert client.post("/api/conversations/assign", json={**body, "staff_id": mate}).status_code == 409


def test_end_then_new_session_routes_again(client):
    owner, owner_c = _member(client, "姜瑜", "BI 组")
    mate, mate_c = _member(client, "宋奔", "BI 组")
    _owner(client, "wrA", owner)
    owner_c.put("/api/auth/me/status", json={"status": "away"})
    _msg(client, "wrA")
    assert _assignee(client, "wrA") == "宋奔"
    # 全都回复完了也可以结束；结束后宋奔就看不到这个群了
    assert _end(mate_c, "wrA").status_code == 201
    assert _end(mate_c, "wrA").status_code == 403
    g = _group(client, "wrA")
    assert not g["conversation_open"] and g["handlers"] == []
    # 负责人回来了，客户再发消息：新会话给负责人
    owner_c.put("/api/auth/me/status", json={"status": "online"})
    _msg(client, "wrA")
    assert _assignee(client, "wrA") == "姜瑜"
    conv = owner_c.get("/api/conversation", params={"channel": "wecom", "group_id": "wrA"}).json()
    assert len(conv["ends"]) == 1 and conv["handlers"][0]["name"] == "姜瑜" and conv["owner"]["name"] == "姜瑜"


def test_deactivated_member_hands_back(client):
    owner, _ = _member(client, "姜瑜", "BI 组", online=False)
    mate, _ = _member(client, "宋奔", "BI 组")
    _owner(client, "wrA", owner)
    _msg(client, "wrA")
    assert _assignee(client, "wrA") == "宋奔"
    client.patch(f"/api/staff/{mate}", json={"active": False})
    assert _assignee(client, "wrA") == "姜瑜"  # 同组没人在线了，回到负责人
    client.patch(f"/api/staff/{owner}", json={"active": False})
    assert _assignee(client, "wrA") is None  # 负责人也停用：等管理员分配


def test_backfill_opens_sessions_for_old_pending(client):
    jy, _ = _member(client, "姜瑜", "BI 组")
    _owner(client, "wrA", jy)
    _msg(client, "wrA")
    _msg(client, "wrB")
    with db.SessionLocal() as s:  # 模拟分流上线前就在待处理里的群
        s.execute(delete(Conversation))
        s.commit()
        assert routing.backfill(s) == 2
        assert routing.backfill(s) == 0
    assert _assignee(client, "wrA") == "姜瑜"
    assert _group(client, "wrB")["conversation_open"]


def test_messages_api_is_admin_only(client):
    _, jy_c = _member(client, "姜瑜", "BI 组")
    assert jy_c.get("/api/messages").status_code == 403
    assert jy_c.post("/api/messages", json={}).status_code == 403


def _admin(client, name, team):
    sid, c = _member(client, name, team)
    assert client.patch(f"/api/staff/{sid}", json={"role": "admin"}).status_code == 200
    return sid, c


def test_admin_owner_never_gets_conversations(client, monkeypatch):
    monkeypatch.setattr(settings, "ai_round_window_minutes", 0)
    boss, _ = _admin(client, "管理员甲", "BI 组")
    jy, _ = _member(client, "姜瑜", "BI 组")
    _owner(client, "wrAdm", boss)
    _msg(client, "wrAdm")
    assert _assignee(client, "wrAdm") == "姜瑜"  # 负责人是管理员（在线也不给），给同组在线的技术支持


def test_admin_owner_team_offline_still_goes_to_support(client, monkeypatch):
    monkeypatch.setattr(settings, "ai_round_window_minutes", 0)
    boss, _ = _admin(client, "管理员乙", "BI 组")
    _member(client, "宋奔", "BI 组", online=False)
    _owner(client, "wrAdm2", boss)
    _msg(client, "wrAdm2")
    assert _assignee(client, "wrAdm2") == "宋奔"  # 同组都不在线，也不留给管理员


def test_becoming_admin_hands_over_open_conversations(client, monkeypatch):
    monkeypatch.setattr(settings, "ai_round_window_minutes", 0)
    yy, _ = _member(client, "易永洁", "BI 组")
    _member(client, "陆宣任", "BI 组")
    _owner(client, "wrAdm3", yy)
    _msg(client, "wrAdm3")
    assert _assignee(client, "wrAdm3") == "易永洁"
    assert client.patch(f"/api/staff/{yy}", json={"role": "admin"}).status_code == 200
    assert _assignee(client, "wrAdm3") == "陆宣任"


def test_release_script_moves_admin_conversations(client, monkeypatch):
    monkeypatch.setattr(settings, "ai_round_window_minutes", 0)
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location(
        "release_admin", Path(__file__).resolve().parents[1] / "scripts" / "release_admin_conversations.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)

    boss, _ = _admin(client, "管理员丙", "BI 组")
    hm, _ = _member(client, "何焕鑫", "BI 组")
    _owner(client, "wrAdm4", hm)
    _msg(client, "wrAdm4")
    assert client.post("/api/conversations/assign",
                       json={"channel": "wecom", "group_id": "wrAdm4", "staff_id": boss}).status_code == 200
    assert _assignee(client, "wrAdm4") == "管理员丙"
    assert script.run(apply=False) >= 1 and _assignee(client, "wrAdm4") == "管理员丙"  # 预览不改
    script.run(apply=True)
    assert _assignee(client, "wrAdm4") == "何焕鑫"


def test_assign_waiting_spreads_a_batch(client):
    """一轮要分好几个时（如上线时攒下的、都不在线后有人上线），按刚分完的人数挑下一个，不全给同一个人。"""
    a, a_c = _member(client, "姜瑜", "BI 组")
    b, b_c = _member(client, "宋奔", "BI 组")
    for c in (a_c, b_c):
        c.put("/api/auth/me/status", json={"status": "away"})
    for g in ("wrS1", "wrS2", "wrS3", "wrS4"):
        _named_msg(client, g, f"{g}-网易-BI-支持")
    for c in (a_c, b_c):
        c.put("/api/auth/me/status", json={"status": "online"})
    with db.SessionLocal(autoflush=False) as s:  # 和正式环境一样不自动 flush
        assert routing.assign_waiting(s) == 4
    who = [_assignee(client, g) for g in ("wrS1", "wrS2", "wrS3", "wrS4")]
    assert sorted(who) == ["姜瑜", "姜瑜", "宋奔", "宋奔"]


def _todo_ids(c):
    return [g["group_id"] for g in c.get("/api/groups", params={"view": "todo"}).json()]


def test_todo_has_all_my_open_conversations(client, monkeypatch):
    """待处理：分给我、没结束的会话都在（回完了也在），没回复的排前面；别人正在处理的不在。"""
    monkeypatch.setattr(settings, "ai_round_window_minutes", 0)
    jy, jy_c = _member(client, "姜瑜", "BI 组")
    sb, sb_c = _member(client, "宋奔", "BI 组")
    _owner(client, "wrA", jy)
    _owner(client, "wrB", jy)
    _owner(client, "wrC", jy)
    _msg(client, "wrA")
    _msg(client, "wrB")
    # 姜瑜离开时 wrC 来的消息分给了宋奔
    jy_c.put("/api/auth/me/status", json={"status": "away"})
    _msg(client, "wrC")
    jy_c.put("/api/auth/me/status", json={"status": "online"})
    assert _assignee(client, "wrC") == "宋奔"
    # wrA 的消息处理完了（标无需回复），会话没结束：还在待处理，排在有没回复消息的 wrB 后面
    sid = next(i["suggestion"]["id"] for i in jy_c.get("/api/conversation", params={"channel": "wecom", "group_id": "wrA"}).json()["items"]
               if i["suggestion"])
    assert jy_c.post(f"/api/suggestions/{sid}/dismiss", json={}).status_code == 200
    assert _group(jy_c, "wrA")["pending_count"] == 0
    assert _todo_ids(jy_c) == ["wrB", "wrA"]
    assert _todo_ids(sb_c) == ["wrC"]  # 宋奔替姜瑜处理的在宋奔这里，不在姜瑜的待处理
    # 结束以后就不在待处理了
    assert _end(jy_c, "wrA").status_code == 201
    assert _todo_ids(jy_c) == ["wrB"]
    # 管理员照旧看所有有待处理消息的群
    assert set(_todo_ids(client)) == {"wrB", "wrC"}


def _ops_setup(client, monkeypatch, members):
    """中台运维组 + 专用发送号「平台-小数」（pingtai）；members：群 → 这个群里的号。"""
    from app import send_queue
    from app.models import SendAgent

    r = client.post("/api/teams", json={"name": "中台运维组"})
    assert r.status_code == 201, r.text
    with db.SessionLocal() as s:
        s.add(SendAgent(agent_id="客服电脑2", account_id="pingtai", account_source="admin",
                        team_id=__import__("uuid").UUID(r.json()["id"]), takes_groups=True))
        s.add(SendAgent(agent_id="客服电脑1", account_id="xiaoyi", account_source="admin",
                        team_id=__import__("uuid").UUID(_teams(client)["BI 组"]), takes_groups=True))
        s.commit()
    monkeypatch.setattr(send_queue, "_directory_member_ids", lambda channel, group, fresh=False, max_age=None: members.get(group, set()))


def test_dedicated_account_groups_go_to_its_team(client, monkeypatch):
    """按号分：平台-小数所在的群给中台运维组，数帆小易所在的群给 BI 组；两个号都在的两组各分一人，按群名先写的产品线排先后。"""
    monkeypatch.setattr(settings, "ai_round_window_minutes", 0)
    _ops_setup(client, monkeypatch, {"wrOps": {"pingtai"}, "wrBI": {"pingtai", "xiaoyi"}, "wrBD2": {"pingtai", "xiaoyi"},
                                     "wrYi": {"xiaoyi"}, "wrT": {"pingtai", "xiaoyi"}})
    ts, _ = _member(client, "华柄印", "中台组")
    jy, _ = _member(client, "姜瑜", "BI 组")
    _member(client, "张鸿运", "中台运维组", online=False)
    _member(client, "李凌威", "中台运维组")
    _owner(client, "wrOps", ts)  # 任务表给的负责人是中台技术支持
    _named_msg(client, "wrOps", "某证券-网易-BD-支持")
    assert _assignee(client, "wrOps") == "李凌威"  # 在线的运维
    _named_msg(client, "wrBI", "某银行-网易-BI-支持")
    assert _assignee(client, "wrBI") == "姜瑜"  # 两个号都在、BI 写在前：BI 组在前
    _named_msg(client, "wrBD2", "某基金-网易-BD&BI-支持")
    assert _assignee(client, "wrBD2") == "李凌威"  # 两个号都在、BD 写在前：运维在前
    _named_msg(client, "wrT", "测试1群-外部客户两个员工账号")
    assert _assignee(client, "wrT") == "姜瑜"  # 两个号都在、看不出产品线：BI 组在前
    _owner(client, "wrYi", ts)
    _named_msg(client, "wrYi", "某券商-网易-BD-支持")
    assert _assignee(client, "wrYi") == "姜瑜"  # 只有数帆小易：给 BI 组，不看负责人是中台技术支持
    # 没有小数的中台群、没有负责人：照旧给中台技术支持，不给运维
    _named_msg(client, "wrBD3", "某信托-网易-BD-支持")
    assert _assignee(client, "wrBD3") == "华柄印"


def test_dedicated_account_team_nobody_online_waits(client, monkeypatch):
    monkeypatch.setattr(settings, "ai_round_window_minutes", 0)
    _ops_setup(client, monkeypatch, {"wrOps": {"pingtai"}})
    _member(client, "华柄印", "中台组")
    _named_msg(client, "wrOps", "某证券-网易-BD-支持")
    assert _assignee(client, "wrOps") is None  # 运维都不在线：先等着，不给技术支持
    _member(client, "郭文彬", "中台运维组")
    with db.SessionLocal() as s:
        assert routing.assign_waiting(s) == 1
    assert _assignee(client, "wrOps") == "郭文彬"


def test_ops_team_has_no_product_line(client):
    from app import knowledge_owners
    from app.models import Team
    assert knowledge_owners.line_of_team(Team(name="中台运维组")) is None
    assert knowledge_owners.line_of_team(Team(name="中台组")) == "ed"


def _end_by(c, group):
    r = _end(c, group)
    assert r.status_code == 201, r.text
    return r.json()


def test_both_accounts_in_group_two_teams_handle_it(client, monkeypatch):
    """两个组的号都在的群：两组各分一个人，都能看到；一人结束只是他那边，客户再发消息那组再分一个人。"""
    monkeypatch.setattr(settings, "ai_round_window_minutes", 0)
    _ops_setup(client, monkeypatch, {"wrMix": {"pingtai", "xiaoyi"}})
    _, jy_c = _member(client, "姜瑜", "BI 组")
    _, ops_c = _member(client, "李凌威", "中台运维组")
    _named_msg(client, "wrMix", "某集团-网易-BI&BD-支持")
    g = _group(client, "wrMix")
    assert [h["name"] for h in g["handlers"]] == ["姜瑜", "李凌威"]
    assert _group(jy_c, "wrMix") and _group(ops_c, "wrMix")  # 两个人都看得到
    assert [x["group_id"] for x in ops_c.get("/api/groups", params={"view": "todo"}).json()] == ["wrMix"]
    # 运维这边先结束：会话还在，姜瑜接着处理
    r = _end_by(ops_c, "wrMix")
    assert r["ended_at"] is None and r["handed_to"] == "姜瑜"
    # 泡泡 #80：记下谁结束了哪一份，会话里能看到
    left = [j for j in _joins(client, "wrMix") if j["kind"] == "leave"]
    assert [(j["staff_name"], j["team_name"]) for j in left] == [("李凌威", "中台运维组")]
    g = _group(client, "wrMix")
    assert g["conversation_open"] and [h["name"] for h in g["handlers"]] == ["姜瑜"]
    # 客户又发消息：运维那组再分一个人
    _named_msg(client, "wrMix", "某集团-网易-BI&BD-支持")
    assert _group(client, "wrMix")["handlers"][1]["name"] == "李凌威"
    # BI 先结束：运维接过来；运维再结束，会话才真的结束
    assert _end_by(jy_c, "wrMix")["handed_to"] == "李凌威"
    assert _group(client, "wrMix")["handlers"][0]["name"] == "李凌威"
    r = _end_by(ops_c, "wrMix")
    assert r["ended_at"] is not None and not _group(client, "wrMix")["conversation_open"]


def test_side_ended_not_refilled_until_customer_writes(client, monkeypatch):
    """12-08 姜瑜：两组一起处理的群，BI 这边点了结束，后台每分钟补人又把她加回来。
    自己结束的那组，客户再发消息前不补；客户发了照常补；另一组也结束，会话才真结束。"""
    monkeypatch.setattr(settings, "ai_round_window_minutes", 0)
    _ops_setup(client, monkeypatch, {"wrMix": {"pingtai", "xiaoyi"}})
    _, jy_c = _member(client, "姜瑜", "BI 组")
    _, ops_c = _member(client, "张鸿运", "中台运维组")
    _named_msg(client, "wrMix", "华信咨询-网易-BD-支持")
    g = _group(client, "wrMix")
    assert {h["name"] for h in g["handlers"]} == {"姜瑜", "张鸿运"}
    assert _end_by(jy_c, "wrMix")["handed_to"] == "张鸿运"
    with db.SessionLocal() as s:
        assert routing.assign_waiting(s) == 0
        assert routing.assign_waiting(s) == 0
    g = _group(client, "wrMix")
    assert [h["name"] for h in g["handlers"]] == ["张鸿运"]  # 没再把姜瑜加回来
    # 客户又发消息：BI 再分一个人
    _named_msg(client, "wrMix", "华信咨询-网易-BD-支持")
    assert _group(client, "wrMix")["handlers"][1]["name"] == "姜瑜"
    # 客户发消息时 BI 没人在线：先空着，有人上线后定时补人照常补上（标记已清掉）
    assert _end_by(jy_c, "wrMix")["handed_to"] == "张鸿运"
    jy_c.put("/api/auth/me/status", json={"status": "away"})
    _named_msg(client, "wrMix", "华信咨询-网易-BD-支持")
    assert len(_group(client, "wrMix")["handlers"]) == 1
    jy_c.put("/api/auth/me/status", json={"status": "online"})
    with db.SessionLocal() as s:
        assert routing.assign_waiting(s) == 1
    assert _group(client, "wrMix")["handlers"][1]["name"] == "姜瑜"
    # BI 再结束、运维也结束：会话真的结束
    _end_by(jy_c, "wrMix")
    assert _end_by(ops_c, "wrMix")["ended_at"] is not None
    with db.SessionLocal() as s:
        assert routing.assign_waiting(s) == 0
    assert not _group(client, "wrMix")["conversation_open"]


def test_side_ended_by_ops_of_team_counts_as_that_team(client, monkeypatch):
    """BI 运维（BI 组的运维）点了结束：算 BI 这边结束，定时补人也不给 BI 组补。"""
    monkeypatch.setattr(settings, "ai_round_window_minutes", 0)
    _ops_setup(client, monkeypatch, {"wrMix": {"pingtai", "xiaoyi"}})
    bi = _teams(client)["BI 组"]
    r = client.post("/api/teams", json={"name": "BI 运维"})
    assert r.status_code == 201, r.text
    assert client.patch(f"/api/teams/{r.json()['id']}", json={"ops_for_team_id": bi}).status_code == 200
    _member(client, "张鸿运", "中台运维组")
    _named_msg(client, "wrMix", "华信咨询-网易-BD-支持")
    assert len(_group(client, "wrMix")["handlers"]) == 1  # BI 组没人在线
    hu, hu_c = _member(client, "胡耀民", "BI 运维")
    body = {"channel": "wecom", "group_id": "wrMix"}
    assert hu_c.post("/api/conversations/start", json=body).status_code == 201
    _member(client, "姜瑜", "BI 组")
    with db.SessionLocal() as s:
        assert routing.assign_waiting(s) == 0  # 运维已经在处理，不再自动拉技术支持
    assert _end_by(hu_c, "wrMix")["handed_to"] == "张鸿运"
    with db.SessionLocal() as s:
        assert routing.assign_waiting(s) == 0
    assert len(_group(client, "wrMix")["handlers"]) == 1
    assert hu_c.post("/api/conversations/invite", json={**body, "side": "ops", "staff_id": hu}).status_code == 200
    with db.SessionLocal() as s:
        assert not routing.current(s, Channel.WECOM, "wrMix").left_teams


def test_both_accounts_other_team_offline_filled_later(client, monkeypatch):
    monkeypatch.setattr(settings, "ai_round_window_minutes", 0)
    _ops_setup(client, monkeypatch, {"wrMix": {"pingtai", "xiaoyi"}})
    _member(client, "姜瑜", "BI 组")
    _named_msg(client, "wrMix", "某集团-网易-BD&BI-支持")  # BD 在前：运维接，但运维没人在线
    g = _group(client, "wrMix")
    assert [h["name"] for h in g["handlers"]] == ["姜瑜"]  # 运维没人在线：先给 BI 的人
    _member(client, "郭文彬", "中台运维组")
    with db.SessionLocal() as s:
        routing.assign_waiting(s)
    g = _group(client, "wrMix")
    assert {h["name"] for h in g["handlers"]} == {"姜瑜", "郭文彬"}


def test_other_account_pulled_into_group_later_gets_handler(client, monkeypatch):
    """会话开着时把另一个组的号拉进群（12-04 广州地铁拉进数帆小易）：补人那一轮按 3 分钟重查名单，补上那组的人。"""
    from app import send_queue

    monkeypatch.setattr(settings, "ai_round_window_minutes", 0)
    members = {"wrMix": {"pingtai"}}
    _ops_setup(client, monkeypatch, members)
    ages = []

    def member_ids(channel, group, fresh=False, max_age=None):
        ages.append(max_age)
        return members.get(group, set())

    monkeypatch.setattr(send_queue, "_directory_member_ids", member_ids)
    _member(client, "姜瑜", "BI 组")
    _member(client, "李凌威", "中台运维组")
    _named_msg(client, "wrMix", "某地铁-网易-BD-支持")
    g = _group(client, "wrMix")
    assert [h["name"] for h in g["handlers"]] == ["李凌威"]  # 只有平台-小数：只给运维
    members["wrMix"].add("xiaoyi")
    ages.clear()
    with db.SessionLocal() as s:
        assert routing.assign_waiting(s) == 1
    assert routing.CO_RECHECK in ages
    g = _group(client, "wrMix")
    assert [h["name"] for h in g["handlers"]] == ["李凌威", "姜瑜"]


def test_team_owner_from_tasks_gets_ops_groups(client, monkeypatch):
    """按任务表给群绑中台运维负责人：会话先给他；不是工作台成员的不绑。"""
    from app import knowledge_owners
    from app.models import Team

    monkeypatch.setattr(settings, "ai_round_window_minutes", 0)
    monkeypatch.setattr(settings, "ops_team_name", "中台运维组")
    _ops_setup(client, monkeypatch, {"wrO1": {"pingtai"}, "wrO2": {"pingtai"}, "wrB1": {"xiaoyi"}})
    _member(client, "李凌威", "中台运维组")
    zhy, _ = _member(client, "张鸿运", "中台运维组", online=False)
    _named_msg(client, "wrO1", "甲客户-网易-BD-支持")
    _end(client, "wrO1")
    _named_msg(client, "wrO2", "乙客户-网易-BD-支持")
    _end(client, "wrO2")
    _named_msg(client, "wrB1", "甲客户-网易-BI-支持")  # 同一家客户的 BI 群：小数不在里面，不绑运维
    ops = [{"owner": "张鸿运", "customer": "甲客户"}, {"owner": "史建安", "customer": "乙客户"}]
    groups = {"wrO1": {"甲客户"}, "wrO2": {"乙客户"}, "wrB1": {"甲客户"}}
    with db.SessionLocal() as s:
        n = knowledge_owners.team_autofill(s, lambda: ops, lambda: groups)
    assert n == 1
    with db.SessionLocal() as s:
        team = s.scalar(__import__("sqlalchemy").select(Team).where(Team.name == "中台运维组"))
        rows = knowledge_owners.team_owners_from_tasks(s, ops, groups, team)
    notes = {r["group_id"]: (r["owner"], r["note"]) for r in rows}
    assert "wrB1" not in notes
    assert notes["wrO1"] == ("张鸿运", None) and notes["wrO2"][0] is None and "史建安" in notes["wrO2"][1]
    # 张鸿运不在线：给同组在线的李凌威；他上线后新会话给他
    _named_msg(client, "wrO1", "甲客户-网易-BD-支持")
    assert _assignee(client, "wrO1") == "李凌威"
    _end(client, "wrO1")
    c = TestClient(app)
    with db.SessionLocal() as s:
        username = s.get(__import__("app.models", fromlist=["Staff"]).Staff, __import__("uuid").UUID(zhy)).username
    assert c.post("/api/auth/login", json={"username": username, "password": "secret-123"}).status_code == 200
    _named_msg(client, "wrO1", "甲客户-网易-BD-支持")
    assert _assignee(client, "wrO1") == "张鸿运"
    assert _group(c, "wrO2") is None and _group(c, "wrO1") is not None  # 绑了的群他看得到


def test_handler_sees_own_slot_owner_not_group_owner(client, monkeypatch):
    """泡泡 #77 魏璐璐：广州公交整个群的负责人是中台运维的人，她那组那一份按任务表绑给了同组的华柄印，
    华柄印不在转给了她。列表和会话顶上原来写「替<整个群的负责人>」，以为分错了；要写「替华柄印」。
    只有看的人自己那一行带这一份的负责人。"""
    import uuid

    from app.models import Channel, GroupTeamOwner

    monkeypatch.setattr(settings, "ai_round_window_minutes", 0)
    _ops_setup(client, monkeypatch, {"wrBus": {"pingtai", "xiaoyi"}})
    zhy, _ = _member(client, "张鸿运", "中台运维组", online=False)
    _, ops_c = _member(client, "李凌威", "中台运维组")
    hby, _ = _member(client, "华柄印", "BI 组", online=False)
    _, jy_c = _member(client, "姜瑜", "BI 组")
    _owner(client, "wrBus", zhy)
    with db.SessionLocal() as s:
        s.add(GroupTeamOwner(channel=Channel.WECOM, group_id="wrBus", team_id=uuid.UUID(_teams(client)["BI 组"]),
                             owner_id=uuid.UUID(hby)))
        s.commit()
    _named_msg(client, "wrBus", "广州公交-网易-BD&BI-支持")
    g = _group(jy_c, "wrBus")
    rows = {h["name"]: h for h in g["handlers"]}
    assert set(rows) == {"李凌威", "姜瑜"} and g["owner"]["name"] == "张鸿运"
    assert rows["姜瑜"]["slot_owner"]["name"] == "华柄印"
    assert rows["李凌威"]["slot_owner"] is None  # 别人那一行不算
    conv = jy_c.get("/api/conversation", params={"channel": "wecom", "group_id": "wrBus"}).json()
    mine = next(h for h in conv["handlers"] if h["name"] == "姜瑜")
    assert mine["slot_owner"]["name"] == "华柄印"
    # 运维那份的人看到的是自己组的负责人（整个群的负责人正好是运维组的）
    ops_row = next(h for h in _group(ops_c, "wrBus")["handlers"] if h["name"] == "李凌威")
    assert ops_row["slot_owner"]["name"] == "张鸿运"


def test_both_accounts_other_team_uses_its_line_owner(client, monkeypatch):
    """BD 在前的混合群：运维接；BI 那组给这个群 BI 线的负责人，不是 BI 组里手上最少的人。"""
    monkeypatch.setattr(settings, "ai_round_window_minutes", 0)
    _ops_setup(client, monkeypatch, {"wrMix": {"pingtai", "xiaoyi"}})
    _member(client, "李凌威", "中台运维组")
    _member(client, "姜瑜", "BI 组")
    lt, _ = _member(client, "林涛", "BI 组")
    _named_msg(client, "wrMix", "某集团-网易-BD&BI-支持")
    _end(client, "wrMix")
    r = client.put("/api/groups/line-owner", json={"channel": "wecom", "group_id": "wrMix", "line": "bi", "owner_id": lt})
    assert r.status_code == 204, r.text
    _named_msg(client, "wrMix", "某集团-网易-BD&BI-支持")
    g = _group(client, "wrMix")
    assert [h["name"] for h in g["handlers"]] == ["李凌威", "林涛"]


def _set_seen(staff_id, minutes_ago):
    from uuid import UUID

    from app.models import Staff
    with db.SessionLocal() as s:
        s.get(Staff, UUID(staff_id)).last_seen = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
        s.commit()


def _joins(c, group):
    return c.get("/api/conversation", params={"channel": "wecom", "group_id": group}).json()["joins"]


def test_new_message_moves_away_handler_share_to_online_teammate(client, monkeypatch):
    """泡泡 #60 魏璐璐：会话昨晚补给了她（组里当时没人在线），一直没结束；今天 9:07 客户再发消息，
    她还没上线、同组已经有人在线：这一份交给同组在线的人，原来的人不再挂着。"""
    monkeypatch.setattr(settings, "ai_round_window_minutes", 0)
    owner, owner_c = _member(client, "魏璐璐", "中台组")
    mate, mate_c = _member(client, "何焕鑫", "中台组")
    mate_c.put("/api/auth/me/status", json={"status": "away"})
    _owner(client, "wrN", owner)
    owner_c.put("/api/auth/me/status", json={"status": "away"})
    _msg(client, "wrN")
    assert _assignee(client, "wrN") == "魏璐璐"  # 全组都不在：还是给负责人
    # 第二天：负责人还没上线（关了工作台一夜），同组的人上线了
    owner_c.put("/api/auth/me/status", json={"status": "online"})
    _set_seen(owner, 600)
    mate_c.put("/api/auth/me/status", json={"status": "online"})
    _msg(client, "wrN")
    g = _group(client, "wrN")
    assert [h["name"] for h in g["handlers"]] == ["何焕鑫"]
    join = _joins(mate_c, "wrN")[-1]
    assert join["kind"] == "away_switch" and join["staff_name"] == "何焕鑫" and join["from_name"] == "魏璐璐"
    assert _group(mate_c, "wrN")["pending_count"] == 2


def test_handler_just_closed_page_or_whole_team_away_keeps_it(client, monkeypatch):
    monkeypatch.setattr(settings, "ai_round_window_minutes", 0)
    owner, owner_c = _member(client, "魏璐璐", "中台组")
    mate, mate_c = _member(client, "何焕鑫", "中台组")
    _owner(client, "wrK", owner)
    _msg(client, "wrK")
    assert _assignee(client, "wrK") == "魏璐璐"
    # 刚关掉工作台几分钟（超过在线判断的 2 分钟、没到 10 分钟）：不换
    _set_seen(owner, 5)
    _msg(client, "wrK")
    assert _assignee(client, "wrK") == "魏璐璐"
    # 设了离开，但同组也没人在线：不换
    owner_c.put("/api/auth/me/status", json={"status": "away"})
    mate_c.put("/api/auth/me/status", json={"status": "away"})
    _msg(client, "wrK")
    assert _assignee(client, "wrK") == "魏璐璐"
    # 同组有人回来了：下一条客户消息时交给他
    mate_c.put("/api/auth/me/status", json={"status": "online"})
    _msg(client, "wrK")
    assert _assignee(client, "wrK") == "何焕鑫"


def test_away_switch_only_within_its_own_share(client, monkeypatch):
    """两组都在的群：不在的那一份只交给那个组的人，另一组那一份不动；协助的人不算一份。"""
    monkeypatch.setattr(settings, "ai_round_window_minutes", 0)
    jy, jy_c = _member(client, "姜瑜", "BI 组")
    sb, sb_c = _member(client, "宋奔", "BI 组")
    tang, tang_c = _member(client, "唐已杰", "中台组")
    _owner(client, "wrM", jy)
    _msg(client, "wrM")
    assert _assignee(client, "wrM") == "姜瑜"
    r = jy_c.post("/api/conversations/assist", json={"channel": "wecom", "group_id": "wrM", "staff_id": tang})
    assert r.status_code == 200, r.text
    tang_c.put("/api/auth/me/status", json={"status": "away"})  # 协助的人不在：不管
    jy_c.put("/api/auth/me/status", json={"status": "away"})
    _msg(client, "wrM")
    names = {h["name"]: h.get("assist") for h in _group(client, "wrM")["handlers"]}
    assert names == {"宋奔": False, "唐已杰": True}


def test_sweep_moves_unanswered_from_away_handler(client, monkeypatch):
    """定时看一遍：处理人不在、客户的问题还没回、同组有人上线了，不用等客户再发就交给在线的人；
    都回完了的不动（泡泡 #60：昨晚 18:48 那句今早同组有人上线时就该转过去）。"""
    monkeypatch.setattr(settings, "ai_round_window_minutes", 0)
    owner, owner_c = _member(client, "魏璐璐", "中台组")
    mate, mate_c = _member(client, "何焕鑫", "中台组")
    for c in (owner_c, mate_c):
        c.put("/api/auth/me/status", json={"status": "away"})
    _owner(client, "wrP", owner)
    _msg(client, "wrP")  # 客户的问题，还没回
    _owner(client, "wrQ", owner)
    _msg(client, "wrQ")
    items = owner_c.get("/api/inbox", params={"group_id": "wrQ"}).json()
    done = items[0]["suggestion"]["id"]
    assert owner_c.post(f"/api/suggestions/{done}/dismiss", json={}).status_code == 200  # 这个群的问题处理完了
    assert _assignee(client, "wrP") == "魏璐璐" and _assignee(client, "wrQ") == "魏璐璐"
    with db.SessionLocal(autoflush=False) as s:
        assert routing.assign_waiting(s) == 0  # 同组也没人在线：不动
    mate_c.put("/api/auth/me/status", json={"status": "online"})
    with db.SessionLocal(autoflush=False) as s:
        assert routing.assign_waiting(s) == 1
    assert _assignee(client, "wrP") == "何焕鑫"
    assert _assignee(client, "wrQ") == "魏璐璐"
    with db.SessionLocal(autoflush=False) as s:
        assert routing.assign_waiting(s) == 0  # 换过了不再动


def _at_beijing(monkeypatch, day: str, hhmm: str):
    from zoneinfo import ZoneInfo
    when = datetime.fromisoformat(f"{day}T{hhmm}").replace(tzinfo=ZoneInfo("Asia/Shanghai"))
    monkeypatch.setattr(settings, "routing_owner_until", "bi=10:00")
    monkeypatch.setattr(routing, "_wall_clock", lambda: when.astimezone(timezone.utc))


def test_bi_owner_keeps_messages_until_10(client, monkeypatch):
    """用户 12-17 和王松定：BI 9:30 上班，10:00 前大家陆续到，进来的留给负责人当留言，不分给先到的同事；
    过了 10:00 负责人还没上线，没回的交给同组在线的人。"""
    monkeypatch.setattr(settings, "ai_round_window_minutes", 0)
    owner, owner_c = _member(client, "姜瑜", "BI 组")
    _member(client, "宋奔", "BI 组")
    owner_c.put("/api/auth/me/status", json={"status": "away"})  # 还没上线
    _at_beijing(monkeypatch, "2026-12-17", "09:40")  # 星期四
    _owner(client, "wrE", owner)
    _msg(client, "wrE")
    assert _assignee(client, "wrE") == "姜瑜"  # 宋奔先到了也不给他
    _msg(client, "wrE")
    assert _assignee(client, "wrE") == "姜瑜"  # 客户再发也不转
    with db.SessionLocal(autoflush=False) as s:
        assert routing.assign_waiting(s) == 0
    _at_beijing(monkeypatch, "2026-12-17", "10:01")
    with db.SessionLocal(autoflush=False) as s:
        assert routing.assign_waiting(s) == 1  # 过了 10:00 她还没上线：交给在线的宋奔
    assert _assignee(client, "wrE") == "宋奔"
    # 10:00 以后新来的群：负责人不在就照旧给同组在线的人
    _owner(client, "wrF", owner)
    _msg(client, "wrF")
    assert _assignee(client, "wrF") == "宋奔"


def test_data_platform_hands_over_any_time(client, monkeypatch):
    """数据中台 8:30–10:00 有值班，不分时间：负责人不在就交给同组在线的人（泡泡 #60 魏璐璐 9:07 那次）。"""
    monkeypatch.setattr(settings, "ai_round_window_minutes", 0)
    owner, owner_c = _member(client, "魏璐璐", "中台组")
    _member(client, "王博", "中台组")  # 值班，已经在线
    owner_c.put("/api/auth/me/status", json={"status": "away"})
    _at_beijing(monkeypatch, "2026-12-17", "09:07")
    _owner(client, "wrG", owner)
    _msg(client, "wrG")
    assert _assignee(client, "wrG") == "王博"


def test_bi_night_and_weekend_hand_over(client, monkeypatch):
    """BI 只在工作日早上留给负责人；晚上、周末照常，负责人不在就给同组在线的人。"""
    monkeypatch.setattr(settings, "ai_round_window_minutes", 0)
    owner, owner_c = _member(client, "姜瑜", "BI 组")
    _member(client, "史明源", "BI 组")
    owner_c.put("/api/auth/me/status", json={"status": "away"})
    _at_beijing(monkeypatch, "2026-12-16", "19:07")
    _owner(client, "wrH", owner)
    _msg(client, "wrH")
    assert _assignee(client, "wrH") == "史明源"
    _at_beijing(monkeypatch, "2026-12-19", "09:00")  # 星期六
    _owner(client, "wrI", owner)
    _msg(client, "wrI")
    assert _assignee(client, "wrI") == "史明源"


def test_owner_hours_by_product_line(monkeypatch):
    monkeypatch.setattr(settings, "routing_owner_until", "bi=10:00")
    bi, ed = Team(name="BI 组"), Team(name="中台组")
    bi_ops, ed_ops = Team(name="BI 运维组", ops_for_team=bi), Team(name="中台运维组")
    friday = lambda hhmm: datetime(2026, 12, 18, *map(int, hhmm.split(":")), tzinfo=timezone(timedelta(hours=8)))
    assert routing.owner_hours(bi, friday("09:59")) and routing.owner_hours(bi_ops, friday("08:00"))
    assert not routing.owner_hours(bi, friday("10:00")) and not routing.owner_hours(bi, friday("19:00"))
    assert not routing.owner_hours(ed, friday("09:07")) and not routing.owner_hours(ed_ops, friday("09:07"))
    assert not routing.owner_hours(None, friday("09:07"))
    monkeypatch.setattr(settings, "routing_owner_until", "")
    assert not routing.owner_hours(bi, friday("09:07"))


@pytest.fixture
def roster():
    """值班排班：测试里直接放进缓存，用完清掉。"""
    from app import duty_roster

    yield duty_roster.set_roster
    duty_roster.set_roster({})


def test_off_hours_goes_to_duty_first(client, monkeypatch, roster):
    """12-18 泡泡 #74 魏璐璐：下班后负责人不在线，先给当天值班的人；值班的不在线给同组在线的；都不在线给值班的人。"""
    from datetime import date

    monkeypatch.setattr(settings, "ai_round_window_minutes", 0)
    owner, owner_c = _member(client, "魏璐璐", "中台组")
    duty, duty_c = _member(client, "王博", "中台组")
    mate, mate_c = _member(client, "何焕鑫", "中台组")
    owner_c.put("/api/auth/me/status", json={"status": "away"})
    roster({date(2026, 12, 17): {"support": ["王博"], "ops": ["王雨辰"]}})
    # 白天：照旧给同组在线、手上最少的人（不看排班）
    _at_beijing(monkeypatch, "2026-12-17", "15:00")
    _owner(client, "wrD1", owner)
    _msg(client, "wrD1")
    assert _assignee(client, "wrD1") in ("王博", "何焕鑫")
    first = _assignee(client, "wrD1")
    # 下班后：值班的王博在线，就给他（哪怕手上比何焕鑫多）
    _at_beijing(monkeypatch, "2026-12-17", "18:41")
    for g in ("wrD2", "wrD3"):
        _owner(client, g, owner)
        _msg(client, g)
        assert _assignee(client, g) == "王博"
    # 值班的设了离开：给同组在线的何焕鑫
    duty_c.put("/api/auth/me/status", json={"status": "away"})
    _owner(client, "wrD4", owner)
    _msg(client, "wrD4")
    assert _assignee(client, "wrD4") == "何焕鑫"
    # 组里都不在线：给值班的人，不留给不在线的负责人
    mate_c.put("/api/auth/me/status", json={"status": "away"})
    _owner(client, "wrD5", owner)
    _msg(client, "wrD5")
    assert _assignee(client, "wrD5") == "王博"
    # 第二天早上 8:30 前还算前一天那一班
    duty_c.put("/api/auth/me/status", json={"status": "online"})
    _at_beijing(monkeypatch, "2026-12-18", "07:50")
    _owner(client, "wrD6", owner)
    _msg(client, "wrD6")
    assert _assignee(client, "wrD6") == "王博"
    assert first  # 白天那个不受影响


def test_off_hours_handover_prefers_duty(client, monkeypatch, roster):
    """下班后处理人不在、客户又来消息：先交给在线的值班人。BI 没排班，照旧。"""
    from datetime import date

    monkeypatch.setattr(settings, "ai_round_window_minutes", 0)
    owner, owner_c = _member(client, "魏璐璐", "中台组")
    _owner(client, "wrH1", owner)
    _msg(client, "wrH1")
    assert _assignee(client, "wrH1") == "魏璐璐"
    mate, mate_c = _member(client, "何焕鑫", "中台组")
    duty, duty_c = _member(client, "王博", "中台组")
    roster({date(2026, 12, 17): {"support": ["王博"]}})
    _at_beijing(monkeypatch, "2026-12-17", "19:30")
    owner_c.put("/api/auth/me/status", json={"status": "away"})
    _msg(client, "wrH1")
    assert _assignee(client, "wrH1") == "王博"
    # BI 组不看排班（排班里也没有 BI 的人）
    jy, jy_c = _member(client, "姜瑜", "BI 组")
    sb, _ = _member(client, "宋奔", "BI 组")
    jy_c.put("/api/auth/me/status", json={"status": "away"})
    _owner(client, "wrH2", jy)
    _msg(client, "wrH2")
    assert _assignee(client, "wrH2") == "宋奔"


def test_staff_list_marks_on_duty(client, roster):
    from datetime import date

    from app import duty_roster

    _member(client, "王博", "中台组")
    _member(client, "何焕鑫", "中台组")
    today = duty_roster._shift_day("support")
    roster({today: {"support": ["王博"]}, duty_roster._local().date(): {"support": ["王博"]}})
    staff = {s["name"]: s["on_duty"] for s in client.get("/api/staff").json()}
    assert staff["王博"] is True and staff["何焕鑫"] is False


def test_duty_roster_parse_and_hours(monkeypatch):
    from datetime import date
    from zoneinfo import ZoneInfo

    from app import duty_roster

    bj = lambda d, hhmm: datetime.fromisoformat(f"{d}T{hhmm}").replace(tzinfo=ZoneInfo("Asia/Shanghai"))
    data = {"shifts": [{"date": "2026-12-17", "shift_type": "support", "engineer": "王博"},
                       {"date": "2026-12-17", "shift_type": "ops", "engineer": "张鸿运"},
                       {"date": "2026-12-18", "shift_type": "support", "engineer": "楚展航"},
                       {"date": "2026-12-30", "shift_type": "support", "engineer": "范建伟"}],
            "leaves": [{"user_name": "张鸿运", "start_date": "2026-12-16", "end_date": "2026-12-18", "type": "sick"}]}
    days = [date(2026, 12, 17), date(2026, 12, 18)]
    assert duty_roster.parse(data, days) == {date(2026, 12, 17): {"support": ["王博"]},
                                             date(2026, 12, 18): {"support": ["楚展航"]}}
    monkeypatch.setattr(settings, "routing_duty_hours", "08:30-18:30")
    assert duty_roster.off_hours(bj("2026-12-17", "18:41")) and duty_roster.off_hours(bj("2026-12-18", "08:10"))
    assert not duty_roster.off_hours(bj("2026-12-17", "10:00"))
    assert duty_roster.off_hours(bj("2026-12-19", "10:00"))  # 星期六
    assert duty_roster._shift_day("support", bj("2026-12-18", "08:10")) == date(2026, 12, 17)
    assert duty_roster._shift_day("ops", bj("2026-12-18", "08:10")) == date(2026, 12, 18)
    ed, ed_ops, bi = Team(name="中台组"), Team(name="中台运维组"), Team(name="BI 组")
    ed_ops.ops_for_team, ed_ops.ops_for_team_id = ed, uuid.uuid4()
    assert (duty_roster.shift_of(ed), duty_roster.shift_of(ed_ops), duty_roster.shift_of(bi)) == ("support", "ops", None)
    monkeypatch.setattr(settings, "routing_duty_hours", "")
    assert not duty_roster.off_hours(bj("2026-12-17", "18:41"))
