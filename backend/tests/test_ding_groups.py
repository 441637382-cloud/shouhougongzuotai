from datetime import datetime, timedelta, timezone
from copy import deepcopy
import json

import pytest
from sqlalchemy import select

from app import auth, db, ding_groups as dg
from app.main import app
from app.models import CustomerGroupLink, DingTalkChat, Message, SendTask, Role, Staff

API = "/api/dingtalk/group-links"
NAMES = ["甲方示例", "乙方示例", "示例三", "大示例三", "示例云", "历史客户"]


def group(cid, name, kind="external"):
    return dict(cid=cid, name=name, kind=kind)


def snapshot():
    rows = [[group("g1", "甲方示例－网易-BI-支持（技术）"), group("notice", "工作通知：示例")],
            [group("g2", "乙方示例交流群"), group("g3", "示例云业务中台沟通群"), group("g4", "示例三", "internal")],
            [group("g2", "乙方示例交流群"), group("g5", "大示例三"), group("g6", "甲方示例"),
             group("g7", "乙方示例", "unknown"), group("g8", "甲方示例与乙方示例")]]
    return dg.Snapshot.model_validate(dict(version=1, captured_at=datetime.now(timezone.utc),
        accounts=[dict(slot=slot, verified=True, complete=True, groups=groups) for slot,groups in zip(dg.SLOTS,rows)]))


def apply(data):
    with db.SessionLocal() as s:
        return dg.synchronize(s, data, NAMES, True)


def read(client):
    result = client.get(API)
    assert result.status_code == 200
    return {r["cid"]: r for r in result.json()["groups"]}


def change(client,row,customer):
    return client.put(API,json=dict(cid=row["cid"],revision=row["revision"],customer=customer))


def test_preview_sync_and_first_message(client):
    data=snapshot()
    with db.SessionLocal() as s:
        stats=dg.synchronize(s,data,NAMES)
        assert not dg.catalog(s) and not dg.links(s)
    assert stats == apply(data)
    assert stats["groups"]==8 and stats["automatic"]==3 and stats["pending"]==5
    assert len(stats["evidence"])==3 and "示例" not in json.dumps(stats,ensure_ascii=False)
    rows=read(client)
    assert rows["g2"]["slots"]==["operations","support"]
    assert rows["g1"]["customer"]=="甲方示例"
    assert rows["g2"]["customer"]=="乙方示例"
    for key in ("g3","g4","g5","g7","g8"):
        assert rows[key]["customer"] is None
    assert apply(data)["automatic"]==0
    with db.SessionLocal() as s:
        assert dg.first_message(s,"support","g6")==dict(group_id="g6",customer="甲方示例",slot="support")
        assert dg.first_message(s,"legacy","g1")["slot"]=="legacy"
        assert dg.first_message(s,"operations","g2") is None
        assert dg.first_message(s,"support","g4") is None
        for model in (Message,SendTask,DingTalkChat):
            assert s.scalar(select(model)) is None


def test_manual_no_chat_no_profile_and_conflict(client):
    data=snapshot()
    apply(data)
    row=read(client)["g5"]
    assert change(client,row,"not-a-task-customer").status_code==422
    assert change(client,row,"历史客户").status_code==200
    assert change(client,row,"甲方示例").status_code==409
    row=read(client)["g5"]
    assert row["customer"]=="历史客户" and row["source"]=="manual"
    assert change(client,row,"乙方示例").status_code==200
    assert change(client,read(client)["g6"],None).status_code==200
    apply(data)
    rows=read(client)
    assert rows["g6"]["source"]=="manual" and rows["g6"]["customer"] is None
    assert rows["g5"]["customer"]=="乙方示例"
    with db.SessionLocal() as s:
        assert dg.first_message(s,"support","g5")["customer"]=="乙方示例"
        assert dg.first_message(s,"support","g6")["slot"]=="support"


def test_history_leave_and_rejoin(client):
    with db.SessionLocal() as s:
        for i in range(1,7):
            s.add(CustomerGroupLink(channel=dg.DING,group_id=f"g{i}",customer="原归属" if i<=4 else None,source="manual"))
        s.commit()
    data=snapshot()
    assert apply(data)["preserved"]==6
    old=read(client)["g1"]
    assert not old["listed"]
    clipped=deepcopy(data)
    clipped.captured_at+=timedelta(seconds=1)
    clipped.accounts[0].groups=[dg.Group(**group("g9","甲方示例"))]
    assert apply(clipped)["hidden"]==1
    assert "g1" not in read(client) and change(client,old,None).status_code==409
    with db.SessionLocal() as session:
        assert "g1" in dg.catalog(session).archived
    with pytest.raises(ValueError): apply(data)
    data.captured_at+=timedelta(seconds=2)
    apply(data)
    assert read(client)["g1"]["customer"]=="原归属"
    assert not read(client)["g6"]["customer"]


@pytest.mark.parametrize("bad",["complete","verified","cid","duplicate","slot","future","redirect"])
def test_atomic(client,bad):
    data=snapshot()
    apply(data)
    before=read(client)
    data.captured_at+=timedelta(seconds=2)
    a=data.accounts[0]
    if bad in ("complete","verified"):setattr(a,bad,False)
    if bad=="slot":a.slot="operations"
    if bad=="cid":a.groups[0].cid="G2"
    if bad=="duplicate":a.groups.append(a.groups[0])
    if bad=="future":data.captured_at+=timedelta(days=1)
    if bad=="redirect":a.groups[0].canonical="new"
    with pytest.raises(ValueError):apply(data)
    assert read(client)==before


def test_permissions(client):
    apply(snapshot())
    row=read(client)["g1"]
    app.dependency_overrides[auth.current_staff]=lambda:Staff(name="模拟",role=Role.SUPPORT)
    try:
        assert client.get(API).status_code==403
        assert change(client,row,None).status_code==403
    finally:
        app.dependency_overrides.pop(auth.current_staff)


def test_tasks_all(monkeypatch):
    class Reader:
        def execute(self,sql):
            assert sql=="SELECT customer_name FROM ops_portal_prod.ops_tasks WHERE customer_name IS NOT NULL"
        def fetchall(self):
            return [dict(customer_name=v) for v in ["示例"," 示例 ",""]+[f"客户{i}" for i in range(510)]]
        def close(self):pass
    monkeypatch.setattr(dg.customers,"_connect",lambda:(Reader(),Reader()))
    assert len(dg.task_names())==511


def test_three_account_shape_and_protected_links(client):
    data = snapshot()
    common = group("same", "甲方示例", "internal")
    legacy = [group("old"+str(i), "乙方示例") for i in range(5)]
    extra = [group("new"+str(i), "甲方示例") for i in range(8)]
    sets = [legacy, [], extra]
    for account, unique in zip(data.accounts, sets):
        account.groups = [dg.Group(**row) for row in [common, *unique, group("notice", "工作通知")]]
    with db.SessionLocal() as s:
        for i in range(5):
            s.add(CustomerGroupLink(channel=dg.DING, group_id=f"old{i}", source="manual",
                                    customer="旧客户" if i < 4 else None))
        s.add(CustomerGroupLink(channel=dg.DING, group_id="new0", source="manual", customer=None))
        s.commit()
    stats = apply(data)
    assert (stats["groups"],stats["preserved"],stats["automatic"],stats["pending"]) == (14,6,7,1)
    rows = read(client)
    assert len(rows)==14 and rows["same"]["slots"]==list(dg.SLOTS)
    assert not rows["same"]["customer"] and not rows["new0"]["customer"]
    assert rows["old0"]["customer"]=="旧客户"
    assert all(r["kind"]=="external" and r["candidates"]==1 for r in stats["evidence"])


def test_no_contact_side_effect(client):
    from app.models import CustomerNote
    with db.SessionLocal() as s:
        note = CustomerNote(channel=dg.DING, group_id="g1", content="示例备注", author="示例")
        s.add(note)
        s.commit()
    apply(snapshot())
    row = read(client)["g1"]
    assert change(client,row,"历史客户").status_code==200
    with db.SessionLocal() as s:
        assert s.scalar(select(CustomerNote)).customer is None
        assert not s.scalar(select(Message)) and not s.scalar(select(SendTask))


def test_recognize_and_bind_are_independent():
    cases=[
        ("数开平台支持的工作沟通群",None,False),
        ("【示例甲-网易数帆运维对接群】","示例甲",True),
        ("示例乙-网易POC","示例乙",False),
        ("【示例甲-网易运维告警群】","示例甲",True),
        ("某某云业务中台沟通群","某某云",False),
        ("示例丙-网易-BD-支持-外部群","示例丙",True),
        ("某某云网络与信息安全沟通群","某某云",False),
        ("示例甲-网易运维支持小群","示例甲",True),
    ]
    for name,label,automatic in cases:
        info=dg.describe({"support":group("local",name)},["示例甲","示例丙","项目某某云"])
        assert (info["recognized"],info["automatic"])==(label,automatic)


@pytest.mark.parametrize("scenario",["operations","support","manual","owner","handler","legacy","shared","missing","ops_task","ops_lead","ops_explicit","ops_conflict"])
def test_ingress_assigns_by_slot_and_preserves_owner(client,monkeypatch,scenario):
    from app.models import Team,GroupOwner,CustomerProfile,Conversation
    from app import routing
    from app.config import settings
    from tests.test_routing import _member
    import uuid
    monkeypatch.setattr(settings,"ai_suggest_enabled",False)
    monkeypatch.setattr(routing,"_duty",lambda *a,**kw:None)
    client.post("/api/teams",json={"name":"中台运维组"})
    ops,_=_member(client,"示例运维","中台运维组")
    tech,_=_member(client,"示例技术","中台组")
    _member(client,"候选技术","中台组")
    original,_=_member(client,"原负责人","BI 组")
    data=snapshot()
    data.accounts[1].groups.append(dg.Group(**group("g9","甲方示例")))
    apply(data)
    gid={"operations":"g9","missing":"g3","shared":"g2"}.get(scenario,"g6")
    if scenario.startswith("ops_"):
        gid="g9"
        lead,_=_member(client,"模拟组长","中台运维组")
        explicit,_=_member(client,"模拟指定人","中台运维组")
        with db.SessionLocal() as s:
            from app.models import GroupTeamOwner
            team=s.get(Staff,uuid.UUID(ops)).team
            team.lead_id=uuid.UUID(lead)
            team.ops_for_team_id=s.get(Staff,uuid.UUID(tech)).team_id
            if scenario=="ops_explicit":
                s.add(GroupTeamOwner(channel=dg.DING,group_id=gid,team_id=team.id,owner_id=uuid.UUID(explicit)))
            s.commit()
    if scenario=="manual":
        assert change(client,read(client)[gid],"历史客户").status_code==200
    with db.SessionLocal() as s:
        s.add(CustomerProfile(name="历史客户" if scenario=="manual" else "甲方示例",synced_at=datetime.now(timezone.utc),
               environments=[dict(product="数据中台",tech_source="任务表",tech_support="示例技术",
                                  ops_source="任务表",ops_support={"ops_lead": None,"ops_conflict": "示例运维、模拟指定人"}.get(scenario,"示例运维"))]))
        if scenario=="handler":
            conv=Conversation(channel=dg.DING,group_id=gid)
            s.add(conv)
            s.flush()
            person=s.get(Staff,uuid.UUID(original))
            routing.add_handler(s,conv,person,person.team_id)
        if scenario in ("owner","legacy","shared"):
            s.add(GroupOwner(channel=dg.DING,group_id=gid,owner_id=uuid.UUID(original)))
        if scenario=="legacy":
            s.add(DingTalkChat(cid=gid,name="旧群",in_group=True,external=True))
        s.commit()
    response=client.post("/api/messages",json=dict(channel="dingtalk",group_id=gid,group_name="模拟客户服务",
                external_id="sim",sender_id="fixture",sender_name="虚拟客户",is_external_group=True,
                content="如何配置？",sent_at=datetime.now(timezone.utc).isoformat()))
    assert response.status_code==201
    with db.SessionLocal() as s:
        target=ops if scenario in ("operations","missing") else tech if scenario in ("support","manual") else original
        if scenario.startswith("ops_"):
            target={"ops_task":ops,"ops_explicit":explicit}.get(scenario,lead)
        assert routing.handlers(routing.current(s,dg.DING,gid))=={uuid.UUID(target)}
        assert not s.scalar(select(SendTask))
