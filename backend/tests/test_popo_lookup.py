"""私聊「技术支持小易」问客户版本：当场查、当场回；查不准给候选，查不成照旧「收到」留给 Claude。"""
import pytest

from app import db, popo_feedback, popo_lookup
from app.models import CliQuery, PopoFeedback, Role, SsoAccount, Staff
from tests.test_cli import old  # noqa: F401
from tests.test_popo_feedback import _post, at_event, dm, events, relay  # noqa: F401

ME = "kaifa@corp.netease.com"
FI = popo_feedback.FeedbackIntent


@pytest.fixture()
def me(old, relay, events, fake_llm):  # noqa: F811
    with db.SessionLocal() as s:
        s.add(Staff(name="开发", username="kaifa", password_hash="x", email="Kaifa@corp.netease.com", role=Role.SUPPORT))
        s.commit()
    return events


def ask(fake_llm, uuid, text, *names, intent="lookup"):
    fake_llm.results[FI] = FI(intent=intent, customers=list(names))
    _post(dm(uuid, text))


def row(n):
    with db.SessionLocal() as s:
        return s.get(PopoFeedback, n)


def test_answers_right_away(me, old, fake_llm):  # noqa: F811
    ask(fake_llm, "k-1", "泸南银行现在是哪个日期更新的哪个版本", "泸南银行")
    assert me == [(ME, "泸南银行\n有数BI\n  生产环境：10.3（已核实，2026-12-07）\n  技术支持：没登记；运维：没登记")]
    assert old["emails"] == ["Kaifa@corp.netease.com"]  # 以本人身份查
    fb = row(1)
    assert (fb.kind, fb.status, fb.title) == ("lookup", "done", "问客户版本：泸南银行") and fb.acked_at and fb.done_at
    with db.SessionLocal() as s:
        q = s.query(CliQuery).one()
        assert (q.staff_name, q.query, q.outcome, q.token_name) == ("开发", "泸南银行", "found", "私聊技术支持小易")
    # 接着问另一家：另记一条，也当场回；变更和没核实的说清楚
    ask(fake_llm, "k-2", "那华东证券和泸南发展呢", "华东证券", "泸南发展")
    text = me[1][1]
    assert "生产环境：V10.0-Update09（已核实）" in text and "测试环境：V9.0（没核实，可能不准）" in text and "POC环境：版本没有登记" in text
    assert "数据中台 生产环境：V10.0-Update08 → V10.0-Update09，升级成功（2026-12-15）" in text
    assert "参考：10.1（BI 运维任务已完成，版本没核实，2026-10-20），可能不是现在的版本" in text
    assert "有数BI：10.1 → 10.4，版本变更已排期（计划日期 2026-12-23）" in text and "10.1.2.3" not in text
    assert row(2).status == "done" and len(me) == 2


def test_asks_which_one_then_answers(me, fake_llm):
    ask(fake_llm, "k-1", "泸南是什么版本", "泸南")
    assert me[0][1] == "「泸南」没对上是哪一家，可能是：泸南发展、泸南银行。告诉我是哪一家，我再查。"
    assert (row(1).status, row(1).kind) == ("new", "lookup")
    ask(fake_llm, "k-2", "泸南银行", "泸南银行")  # 接着说的并进同一条，照样当场回
    assert me[1][1].startswith("泸南银行\n") and row(1).status == "done" and row(2) is None
    assert "你对这条已经回过：「泸南」没对上" in fake_llm.generated[-1][1]


def test_unknown_name(me, fake_llm):
    ask(fake_llm, "k-1", "东方公司什么版本", "东方公司")
    assert me[0][1] == "没找到叫「东方公司」的客户，换个简称或全名再发我一下。" and row(1).status == "new"


def test_greeting_first_then_question(me, fake_llm):
    ask(fake_llm, "k-1", "在吗", intent="other")
    ask(fake_llm, "k-2", "泸南银行什么版本", "泸南银行")
    assert [t.split("\n")[0] for _, t in me] == ["收到", "泸南银行"] and row(1).status == "done"


def test_other_things_wait_for_claude(me, fake_llm):
    ask(fake_llm, "k-1", "导出坏了", intent="feedback")
    ask(fake_llm, "k-2", "还有泸南银行什么版本", intent="feedback")
    assert me == [(ME, "收到")] and row(1).status == "new"
    # AI 说的客户名对方没说过；带图的
    with db.SessionLocal() as s:
        s.get(PopoFeedback, 1).status = "done"
        s.commit()
    ask(fake_llm, "k-3", "他们是什么版本", "华东证券")
    assert me[-1] == (ME, "收到") and row(2).status == "new"
    ask(fake_llm, "k-4", "泸南银行[img]https://img.example/1.png[/img]", "泸南银行")
    assert len(me) == 2


@pytest.mark.parametrize("why", ["developer", "inactive", "nobody", "forbidden", "down"])
def test_falls_back_to_ack(me, old, fake_llm, monkeypatch, why):  # noqa: F811
    with db.SessionLocal() as s:
        staff = s.query(Staff).filter_by(name="开发").one()
        if why == "developer":
            staff.role = Role.DEVELOPER
        if why == "inactive":
            staff.active = False
        if why == "nobody":
            staff.email = "other@corp.netease.com"
        s.commit()
    if why == "forbidden":
        old["forbid"].add("/api/customer-envs/customers")
    if why == "down":
        monkeypatch.setattr(popo_lookup.lookup, "customer", lambda *a: 1 / 0)
    ask(fake_llm, "k-1", "泸南银行什么版本", "泸南银行")
    assert me == [(ME, "收到")]
    fb = row(1)
    assert fb.status == "new" and fb.kind is None and "没能当场查" in fb.note and "corp.netease" not in fb.note


def test_group_is_not_answered_with_versions(me, fake_llm):
    fake_llm.results[FI] = FI(intent="lookup", customers=["泸南银行"])
    _post(at_event(notify="@技术支持小易 泸南银行什么版本"))
    assert [t for _, t in me] == ["收到"] and row(1).status == "new"


def test_says_more_while_looking_up(me, fake_llm, monkeypatch):
    """查的这会儿又报了个问题：答了版本，这条还留着。"""
    real = popo_lookup.lookup.customer

    def slow(*a):
        monkeypatch.setattr(popo_feedback, "_later", lambda *b: None)
        _post(dm("k-2", "还有导出坏了"))
        return real(*a)

    monkeypatch.setattr(popo_lookup.lookup, "customer", slow)
    ask(fake_llm, "k-1", "泸南银行什么版本", "泸南银行")
    assert me[0][1].startswith("泸南银行\n") and row(1).status == "new" and row(1).text.endswith("导出坏了")


def test_matches_sso_account(me, fake_llm):
    with db.SessionLocal() as s:
        staff = s.query(Staff).filter_by(name="开发").one()
        staff.email = None
        s.add(SsoAccount(subject="kaifa", staff_id=staff.id, email=ME))
        s.commit()
    ask(fake_llm, "k-1", "泸南银行什么版本", "泸南银行")
    assert me[0][1].startswith("泸南银行\n")
