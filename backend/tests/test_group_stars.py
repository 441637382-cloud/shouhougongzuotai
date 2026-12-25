"""个人关注只取可见会话，并在分页之前筛选。"""
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from fastapi.testclient import TestClient

from app import db, reach, auth
from app.main import app
from app.models import Channel, GroupOwner, GroupStar, Message, MessageType, Role, SendTask, Staff
from tests.test_conversations import _msg
from tests.test_routing import _member, _owner


def star(c, gid, on=True, channel="wecom", **extra):
    return c.put("/api/groups/star",json=dict(channel=channel,group_id=gid,starred=on,**extra))


def groups(c, view="starred", **kw):
    r = c.get("/api/groups",params=dict(view=view,**kw))
    assert r.status_code == 200
    return r.json()


def seed(s, cid, i, channel=Channel.WECOM):
    t = datetime.now(timezone.utc) - timedelta(minutes=i)
    s.add(Message(channel=channel, group_id=cid, group_name="同名示例", sender_id="fixture",
                  sent_at=t, received_at=t, external_id=cid, msg_type=MessageType.TEXT, content="模拟"))


def test_user_scope_lost_access_and_regrant(client):
    uid,a = _member(client,"模拟甲","BI 组")
    _,b = _member(client,"模拟乙","BI 组")
    _owner(client,"wrSolo",uid)
    assert star(a,"wrSolo").json()=={"starred":True}
    assert star(a,"wrSolo").status_code==200
    assert len(groups(a))==1 and not groups(client) and not groups(b)
    assert star(b,"wrSolo").status_code==403
    assert star(client,"wrSolo",staff_id=uid).status_code==422
    assert star(client,"wrSolo").status_code==200
    assert star(client,"wrSolo",False).status_code==200
    assert len(groups(a))==1 and not groups(client)
    with db.SessionLocal() as s:
        s.delete(s.get(GroupOwner,(Channel.WECOM,"wrSolo")))
        s.commit()
    assert groups(a)==[] and groups(a,"all")==[]
    assert star(a,"wrSolo",False).status_code==403
    assert star(a,"wrSolo").status_code==403
    with db.SessionLocal() as s:
        s.add(GroupOwner(channel=Channel.WECOM,group_id="wrSolo",owner_id=uuid.UUID(uid)))
        s.commit()
    assert len(groups(a))==1


def test_channel_isolation(client):
    with db.SessionLocal() as s:
        for i,ch in enumerate(Channel):
            seed(s,"same",i,ch)
        s.commit()
    assert len(groups(client,"all"))==4
    assert star(client,"same",channel="feishu").status_code==200
    assert [x["channel"] for x in groups(client)]==["feishu"]
    assert len(groups(client,"all",channel="wecom"))==1
    assert not groups(client,channel="wecom")
    for _ in range(2):
        assert star(client,"same",False,"feishu").status_code==200
    assert not groups(client)


def test_before_limit_and_search(client):
    with db.SessionLocal() as s:
        for i in range(505):
            seed(s,f"demo{i}",i)
        s.commit()
        s.scalar(select(Message).where(Message.group_id=="demo504")).group_name="末页示例"
        s.commit()
    assert len(groups(client,"all"))==500
    for g in (504,501,1):
        assert star(client,f"demo{g}").status_code==200
    assert [r["group_id"] for r in groups(client,limit=2)]==["demo1","demo501"]
    assert [r["group_id"] for r in groups(client,limit=2,offset=2)]==["demo504"]
    assert [r["group_id"] for r in groups(client,q="末页",limit=1)]==["demo504"]
    assert not groups(client,q="不匹配")


def test_no_extra_side_effects(client):
    _msg(client,1)
    _msg(client,2,group="wrB")
    before=groups(client,"todo")
    version=client.get("/api/updates").json()
    assert star(client,"wrA").status_code==200
    after=groups(client,"todo")
    assert [x["group_id"] for x in after]==[x["group_id"] for x in before]
    assert {x["group_id"] for x in after if x["starred"]}=={"wrA"}
    assert [dict(x,starred=False) for x in after]==before
    assert client.get("/api/updates").json()==version
    with db.SessionLocal() as s:
        assert not s.scalar(select(SendTask))
        assert len(s.scalars(select(GroupStar)).all())==1


def test_unknown_hidden_and_role(client,monkeypatch):
    assert star(client,"unknown").status_code==404
    assert star(client,"unknown","yes").status_code==422
    assert star(TestClient(app),"unknown").status_code==401
    with db.SessionLocal() as s:
        seed(s,"hidden",1)
        s.commit()
    assert star(client,"hidden").status_code==200
    monkeypatch.setattr(reach,"unreachable_keys",lambda *a,**kw:{(Channel.WECOM,"hidden")})
    assert groups(client)==[]
    assert star(client,"hidden").status_code==403
    app.dependency_overrides[auth.signed_in]=lambda:Staff(role=Role.DEVELOPER)
    try:
        assert star(client,"hidden").status_code==403
        assert client.get("/api/groups?view=starred").status_code==403
    finally:
        del app.dependency_overrides[auth.signed_in]


def test_same_account_second_device_and_no_new_alert(client):
    from tests.test_alerts import _start, _alerts
    _msg(client,1)
    cursor=_start(client)
    # 提醒查询有重叠窗口，以相同游标核对事件序列没有新增。
    before=_alerts(client,cursor)
    other=TestClient(app)
    assert other.post("/api/auth/login",json={"username":"lisi","password":"password123"}).status_code==200
    assert star(client,"wrA").status_code==200
    assert [x["group_id"] for x in groups(other)]==["wrA"]
    assert star(other,"wrA",False).status_code==200
    assert not groups(client)
    assert _alerts(client,cursor)==before
