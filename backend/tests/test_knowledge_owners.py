"""知识库按群分给负责人；混合群（BI + 中台）按产品线分给 BI 负责人或中台负责人。"""

import uuid

from app import db, knowledge_owners
from app.ai import reflow

from .test_feedback import _adopt, _msg, _sug, support

MIXED = ("wrMix", "某证券-BI+BD-支持群")


def _teams(client):
    return {t["name"]: t["id"] for t in client.get("/api/teams").json()}


def _member(client, name, username, team):
    c = support(client, name, username)
    assert client.patch(f"/api/staff/{c.staff_id}", json={"team_id": _teams(client)[team]}).status_code == 200
    return c


def _knowledge(client, fake_llm, branch, content):
    fake_llm.results[reflow.Judgement] = reflow.Judgement(
        general=True, reason="通用", title=content, question=content, answer="这样做就行。", branch=branch)
    mid = _msg(client, content, group=MIXED[0], name=MIXED[1])
    _adopt(client, _sug(client, mid, group=MIXED[0])["id"], "您好，按这个步骤操作就行，有问题再找我们。")
    cid = _sug(client, mid, group=MIXED[0])["candidate"]["id"]
    assert client.post(f"/api/candidates/{cid}/confirm", json={}).json()["status"] == "pending"
    return cid


def test_mixed_group_split_by_line(client, fake_llm):
    bi = _member(client, "王五", "ww", "BI 组")
    ed = _member(client, "陈七", "cq", "中台组")
    other = _member(client, "赵六", "zl", "BI 组")
    _msg(client, "你好", group=MIXED[0], name=MIXED[1])
    groups = {g["group_id"]: g for g in client.get("/api/groups").json()}
    assert groups[MIXED[0]]["mixed"] is True and groups[MIXED[0]]["line_owners"] == {"bi": None, "ed": None}
    assert client.put("/api/groups/owner", json={"channel": "wecom", "group_id": MIXED[0],
                                                 "owner_id": bi.staff_id}).status_code == 204
    # 中台那条线单独设负责人；只有管理员能设
    body = {"channel": "wecom", "group_id": MIXED[0], "line": "ed", "owner_id": ed.staff_id}
    assert bi.put("/api/groups/line-owner", json=body).status_code == 403
    assert client.put("/api/groups/line-owner", json=body).status_code == 204
    assert client.get("/api/groups").json()[0]["line_owners"]["ed"]["name"] == "陈七"

    bi_cid = _knowledge(client, fake_llm, "有数", "看板怎么分享")
    ed_cid = _knowledge(client, fake_llm, "数据中台", "离线任务怎么重跑")
    general = _knowledge(client, fake_llm, "通用", "怎么改登录密码")

    def pending(c):
        return {x["id"]: x["assignee"] for x in c.get("/api/candidates", params={"view": "pending"}).json()}

    assert pending(bi) == {bi_cid: "王五", general: "王五"}  # 有数的和通用的归群负责人（BI）
    assert pending(ed) == {ed_cid: "陈七"}
    assert pending(other) == {}
    assert len(pending(client)) == 3  # 管理员看全部
    assert ed.get("/api/candidates/counts").json()["pending"] == 1
    assert ed.post(f"/api/candidates/{bi_cid}/approve", json={}).status_code == 403
    assert ed.post(f"/api/candidates/{ed_cid}/approve", json={}).json()["reviewer"] == "陈七"
    # 中台负责人也能看这个群的会话（审核时回去看上下文）
    assert ed.get("/api/conversation", params={"channel": "wecom", "group_id": MIXED[0]}).status_code == 200
    assert other.get("/api/conversation", params={"channel": "wecom", "group_id": MIXED[0]}).status_code == 403


def test_infer_line_owners(client, fake_llm):
    bi = _member(client, "王五", "ww", "BI 组")
    _member(client, "陈七", "cq", "中台组")
    _msg(client, "你好", group=MIXED[0], name=MIXED[1])
    _msg(client, "你好", group="wrOnlyBI", name="某银行-有数项目群")
    client.put("/api/groups/owner", json={"channel": "wecom", "group_id": MIXED[0], "owner_id": bi.staff_id})
    # 陈七在这个群回复过：推断为中台负责人
    mid = _msg(client, "离线任务失败了", group=MIXED[0], name=MIXED[1])
    from app.models import Suggestion

    with db.SessionLocal() as session:
        session.get(Suggestion, uuid.UUID(_sug(client, mid, group=MIXED[0])["id"])).handled_by = "陈七"
        session.commit()
    with db.SessionLocal() as session:
        rows = knowledge_owners.infer(session)
    assert len(rows) == 1  # 只有混合群
    assert rows[0]["bi"] == "王五" and rows[0]["ed"] == "陈七" and "回复最多" in rows[0]["ed_basis"]
    with db.SessionLocal() as session:
        knowledge_owners.infer(session, apply=True)
    line = client.get("/api/groups").json()
    mixed = next(g for g in line if g["group_id"] == MIXED[0])
    assert mixed["line_owners"]["bi"]["name"] == "王五" and mixed["line_owners"]["ed"]["name"] == "陈七"


def test_owners_from_task_table(client, fake_llm):
    from app.models import Channel, CustomerGroupLink

    bi = _member(client, "王五", "ww", "BI 组")
    _member(client, "陈七", "cq", "中台组")
    _member(client, "赵六", "zl", "BI 组")
    _msg(client, "你好", group=MIXED[0], name="某证券-BD&BI-支持群")
    _msg(client, "你好", group="wrBank", name="某银行-有数项目群")
    _msg(client, "你好", group="wrFund", name="某基金-BD-支持群")
    with db.SessionLocal() as session:
        session.add(CustomerGroupLink(channel=Channel.WECOM, group_id=MIXED[0], customer="某证券", source="bind"))
        # 之前按回复推断填的中台负责人：任务表有明确的人就换掉
        session.add(knowledge_owners.GroupLineOwner(channel=Channel.WECOM, group_id=MIXED[0], line="ed",
                                                    owner_id=uuid.UUID(bi.staff_id),
                                                    updated_by="按现有数据推断"))
        session.commit()
    tasks = [{"team": "bi", "owner": "王五", "customer": "某证券"},
             {"team": "platform", "owner": "陈七", "customer": "某证券"},
             {"team": "bi", "owner": "王五", "customer": "某银行"}, {"team": "bi", "owner": "赵六", "customer": "某银行"},
             {"team": "platform", "owner": "外部的人", "customer": "某基金"}]
    groups = {"wrBank": {"某银行"}, "wrFund": {"某基金"}}
    with db.SessionLocal() as session:
        rows = {r["group_id"]: r for r in knowledge_owners.from_tasks(session, tasks, groups)}
    knowledge_owners._print_tasks(list(rows.values()), False)
    mixed = rows[MIXED[0]]
    assert mixed["new_owner"] == "陈七"  # 群名先写 BD：群负责人取中台的人
    assert (mixed["bi"], mixed["ed"], sorted(mixed["filled"])) == ("王五", "陈七", ["bi", "ed"])
    assert rows["wrBank"]["new_owner"] is None and "王五、赵六" in rows["wrBank"]["notes"][0]
    assert rows["wrFund"]["new_owner"] is None and "不是工作台成员" in rows["wrFund"]["notes"][0]
    with db.SessionLocal() as session:
        knowledge_owners.from_tasks(session, tasks, groups, apply=True)
    g = next(g for g in client.get("/api/groups").json() if g["group_id"] == MIXED[0])
    assert g["owner"]["name"] == "陈七"
    assert g["line_owners"]["bi"]["name"] == "王五" and g["line_owners"]["ed"]["name"] == "陈七"
    # 再跑一次：都设好了，不再列出
    with db.SessionLocal() as session:
        assert MIXED[0] not in {r["group_id"] for r in knowledge_owners.from_tasks(session, tasks, groups)}


def test_ticket_knowledge_goes_to_ticket_group_owner(client, fake_llm):
    from app.models import Channel, KnowledgeCandidate, Ticket

    owner = _member(client, "孙八", "sb", "BI 组")
    _msg(client, "你好", group="wrTk", name="某银行-有数群")
    assert client.put("/api/groups/owner", json={"channel": "wecom", "group_id": "wrTk",
                                                 "owner_id": owner.staff_id}).status_code == 204
    with db.SessionLocal() as session:
        ticket = Ticket(number="GD-261130-901", title="工单知识", kind="follow_up", source="manual", created_by="李四",
                        channel=Channel.WECOM, group_id="wrTk")
        session.add(ticket)
        session.flush()
        cand = KnowledgeCandidate(ticket_id=ticket.id, title="看板导出", question="看板导出失败？", answer="清缓存。",
                                  branch="有数", status="pending", auto_flags=["ticket"])
        session.add(cand)
        session.commit()
        cid = str(cand.id)
    items = {x["id"]: x["assignee"] for x in owner.get("/api/candidates", params={"view": "pending"}).json()}
    assert items == {cid: "孙八"}


def test_autofill_new_group_owner_and_assign(client):
    """新群第一次进来没有负责人：定时按任务表补上负责人，等着的会话再按规则分出去。"""
    from app import routing
    from app.models import Channel, CustomerGroupLink

    ww = _member(client, "王五", "ww", "BI 组")
    ww.put("/api/auth/me/status", json={"status": "away"})  # 没人在线：会话先等着
    _msg(client, "报表打不开", group="wrNew", name="某银行-网易-BI-支持")
    _msg(client, "你好", group="wrNobody", name="某基金-网易-BI-支持")
    groups = {g["group_id"]: g for g in client.get("/api/groups").json()}
    assert groups["wrNew"]["owner"] is None and groups["wrNew"]["assignee"] is None
    with db.SessionLocal() as session:
        session.add(CustomerGroupLink(channel=Channel.WECOM, group_id="wrNew", customer="某银行", source="bind"))
        session.commit()
    calls = []

    def fetch():
        calls.append(1)
        return [{"team": "bi", "owner": "王五", "customer": "某银行"}], {}

    with db.SessionLocal() as session:
        assert knowledge_owners.autofill(session, fetch) == 1
        assert routing.assign_waiting(session) == 1  # 有负责人了：全组不在线也给负责人
    groups = {g["group_id"]: g for g in client.get("/api/groups").json()}
    assert groups["wrNew"]["owner"]["name"] == "王五" and groups["wrNew"]["assignee"]["name"] == "王五"
    # 任务表定不了的群不设负责人，等有人在线再分
    assert groups["wrNobody"]["owner"] is None and groups["wrNobody"]["assignee"] is None
    ww.put("/api/auth/me/status", json={"status": "online"})
    with db.SessionLocal() as session:
        assert knowledge_owners.autofill(session, fetch) == 0
        assert routing.assign_waiting(session) == 1
    assert next(g for g in client.get("/api/groups").json() if g["group_id"] == "wrNobody")["owner"] is None
    # 所有群都有负责人时不再查任务表
    assert client.put("/api/groups/owner", json={"channel": "wecom", "group_id": "wrNobody",
                                                 "owner_id": ww.staff_id}).status_code == 204
    n = len(calls)
    with db.SessionLocal() as session:
        assert knowledge_owners.autofill(session, fetch) == 0
    assert len(calls) == n


def test_reply_author_reviews_and_can_transfer(client, fake_llm):
    """12-16 用户定（泡泡 #38）：候选知识谁回复谁审；审核的人或管理员可以转给别的技术支持，转给的人停用就回到回复人。"""
    from app.models import KnowledgeCandidate, Staff

    owner = _member(client, "王五", "ww", "BI 组")
    author = _member(client, "陈七", "cq", "BI 组")
    other = _member(client, "赵六", "zl", "中台组")
    outsider = _member(client, "钱九", "qj", "BI 组")
    _msg(client, "你好", group="wrRv", name="某银行-有数群")
    assert client.put("/api/groups/owner", json={"channel": "wecom", "group_id": "wrRv",
                                                 "owner_id": owner.staff_id}).status_code == 204
    fake_llm.results[reflow.Judgement] = reflow.Judgement(
        general=True, reason="通用", title="看板怎么分享", question="看板怎么分享", answer="点右上角分享。", branch="有数")
    mid = _msg(client, "看板怎么分享", group="wrRv", name="某银行-有数群")
    _adopt(client, _sug(client, mid, group="wrRv")["id"], "您好，点看板右上角的分享就行，有问题再找我们。")
    cid = _sug(client, mid, group="wrRv")["candidate"]["id"]
    assert client.post(f"/api/candidates/{cid}/confirm", json={}).json()["status"] == "pending"

    # 管理员回复的照旧给群负责人
    assert owner.get("/api/candidates", params={"view": "pending"}).json()[0]["assignee"] == "王五"
    with db.SessionLocal() as session:  # 换成技术支持陈七回复的
        session.get(KnowledgeCandidate, uuid.UUID(cid)).author = "陈七"
        session.commit()

    def pending(c):
        return {x["id"]: x["assignee"] for x in c.get("/api/candidates", params={"view": "pending"}).json()}

    assert pending(author) == {cid: "陈七"}
    assert pending(owner) == {cid: "陈七"}  # 群负责人照样看得到自己群里来的
    assert pending(other) == {} and pending(outsider) == {}
    assert author.get("/api/candidates/counts").json()["pending"] == 1
    assert owner.get("/api/candidates/counts").json()["pending"] == 0
    assert owner.post(f"/api/candidates/{cid}/approve", json={}).status_code == 403

    # 转给别人审：只有分给的人和管理员能转；转给自己现在这位不行
    assert owner.post(f"/api/candidates/{cid}/assign", json={"staff_id": other.staff_id}).status_code == 403
    assert author.post(f"/api/candidates/{cid}/assign", json={"staff_id": author.staff_id}).status_code == 409
    assert author.post(f"/api/candidates/{cid}/assign", json={"staff_id": str(uuid.uuid4())}).status_code == 422
    r = author.post(f"/api/candidates/{cid}/assign", json={"staff_id": other.staff_id})
    assert r.status_code == 200 and r.json()["assignee"] == "赵六" and r.json()["review_assigned_by"] == "陈七"
    assert pending(other) == {cid: "赵六"} and other.get("/api/candidates/counts").json()["pending"] == 1
    assert pending(author) == {cid: "赵六"} and author.get("/api/candidates/counts").json()["pending"] == 0
    assert author.post(f"/api/candidates/{cid}/approve", json={}).status_code == 403

    # 转给的人停用了：回到回复人
    with db.SessionLocal() as session:
        session.get(Staff, uuid.UUID(other.staff_id)).active = False
        session.commit()
    out = author.get("/api/candidates", params={"view": "pending"}).json()[0]
    assert out["assignee"] == "陈七" and out["review_assigned_by"] is None
    with db.SessionLocal() as session:
        session.get(Staff, uuid.UUID(other.staff_id)).active = True
        session.commit()

    # 管理员也能转；转到的人审核通过
    assert client.post(f"/api/candidates/{cid}/assign", json={"staff_id": outsider.staff_id}).json()["assignee"] == "钱九"
    r = outsider.post(f"/api/candidates/{cid}/approve", json={})
    assert r.status_code == 200 and r.json()["reviewer"] == "钱九"
    assert outsider.post(f"/api/candidates/{cid}/assign", json={"staff_id": author.staff_id}).status_code == 409
