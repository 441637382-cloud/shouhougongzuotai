"""看板、会话整理、客户清单和实际下载内容。模型用 conftest 的假实现。"""
import uuid
from datetime import datetime, timedelta, timezone
from io import BytesIO
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import select

from app import cards, db, routing
from app.ai import usage, worker
from app.config import settings
from app.main import app
from app.metrics import ledger, labeling
from app.metrics.labeling import IssueLabels
from app.models import (AlertEvent, Attachment, CandidateStatus, Channel, Conversation, ConversationIssue,
                        ConversationJoin, ConversationLabel, CustomerGroupLink, CustomerProfile, EvalCase,
                        EvalResult, EvalRun, GroupName, KnowledgeCandidate, Message, MessageType, SendAgent,
                        SendStatus, SendTask, ServiceRecord, Staff, Suggestion, SuggestionStatus, Team, Ticket)
from app.monitor import SCAN_HINT

URL = "/api/ops/metrics"
PERIOD = dict(start="2026-12-07", end="2026-12-13")
SELECTION = dict(customer="甲公司", **PERIOD)
S = SuggestionStatus
W, F, D = Channel.WECOM, Channel.FEISHU, Channel.DINGTALK
CUSTOMER = "wmAbCdEfGhIjKlMnOpQrStUvWxYz012345"


def at(d=7, h=10, m=0):
    return datetime(2026, 12, d, h, m, tzinfo=timezone(timedelta(hours=8))).astimezone(timezone.utc)


def conversation(session, gid="a", start=None, end=None, ch=W, handlers=(), **kw):
    c = Conversation(channel=ch, group_id=gid, opened_at=start or at(), ended_at=end, **kw)
    session.add(c)
    for person in handlers:
        routing.add_handler(session, c, person, person.team_id)
    session.flush()
    return c


def message(session, c, when, content="问题", name="BI 客户群", **kw):
    msg = Message(channel=c.channel, group_id=c.group_id, group_name=name, external_id=str(uuid.uuid4()),
                  sender_id=kw.pop("sender_id", CUSTOMER), sender_name=kw.pop("sender_name", "客户甲"),
                  content=content, sent_at=when, **kw)
    session.add(msg)
    session.flush()
    return msg


def question(session, c, status, when=None, reply=None, name="BI 客户群", **kw):
    msg = message(session, c, when or c.opened_at, name=name)
    row = Suggestion(message_id=msg.id, status=status, handled_at=reply, **kw)
    session.add(row)
    session.flush()
    return row


def link(gid="a", customer="甲公司", ch=W):
    return CustomerGroupLink(channel=ch, group_id=gid, customer=customer, source="manual")


def ticket(number, **kw):
    return Ticket(number=number, title=kw.pop("title", "提取很慢"), kind="rd_support", source="manual",
                  created_by="李四", created_at=kw.pop("created_at", at()), **kw)


@pytest.fixture(autouse=True)
def _fresh_cache():
    # 专用 MySQL 测试库跨用例共用一个连接池，看板缓存会把上一个用例的结果带过来。
    from app.metrics import cache
    cache.clear()
    with labeling._lock:
        labeling._priority.clear()
    yield


def metrics(client, **kw):
    result = client.get(URL, params={**PERIOD, **kw})
    assert result.status_code == 200, result.text
    return result.json()


def test_access_and_cache(client):
    empty = metrics(client)
    assert empty["kpis"]["adoption_rate"]["value"] is None
    assert empty["response"]["first_response"]["median"] is None
    assert empty["generated_at"] == metrics(client)["generated_at"]
    for role, expected in [("support", 403), ("developer", 200)]:
        info = dict(username="user-" + role, password="test-12345")
        assert client.post("/api/staff", json=dict(**info, name="测试" + role, role=role)).status_code == 201
        c = TestClient(app)
        assert c.post("/api/auth/login", json=info).status_code == 200
        for path in ("", "/customers", "/issues"):
            assert c.get(URL + path, params=SELECTION).status_code == expected
        for path in ("/issues/label", "/issues/export"):
            assert c.post(URL + path, json=SELECTION).status_code == expected


@pytest.mark.parametrize("start,end", [("2026-01-01", "2027-01-02"), ("2026-12-12", "2026-12-11")])
def test_dates(client, start, end):
    data = dict(customer="甲", start=start, end=end)
    for path in ("", "/customers", "/issues"):
        assert client.get(URL + path, params=data).status_code == 422
    for path in ("/issues/label", "/issues/export"):
        assert client.post(URL + path, json=data).status_code == 422
    assert client.get(URL + "/issues", params=PERIOD).status_code == 422
    assert len(metrics(client, start="2026-01-01", end="2027-01-01")["daily"]) == 366


def test_adoption_and_knowledge_sources(client):
    with db.SessionLocal() as session:
        a = conversation(session, end=at(7, 11))
        b = conversation(session, "b", ch=D)
        session.add_all([link(), link("b", ch=D)])
        question(session, a, S.ADOPTED, reply=at(7, 10, 1), handled_by="李四", content="建议",
                 confidence="high", can_answer=True, knowledge=[{"cited": True, "kind": "workbench"}])
        question(session, a, S.EDITED, at(7, 10, 2), at(7, 10, 3), adoption="minor", via_chat=True, content="建议",
                 knowledge=[{"cited": True, "kind": "history"}])
        question(session, a, S.EDITED, at(7, 10, 4), at(7, 10, 5), missed="rewritten", content="建议",
                 knowledge=[{"cited": False, "kind": "workbench"}])
        question(session, a, S.ANSWERED, at(7, 10, 6), at(7, 10, 7), handled_by="AI",
                 knowledge=[{"cited": True, "source_id": cards.CARD_PREFIX + "1"}])
        question(session, b, S.CLOSED, missed="ticket", reopened_by="李四", content="建议")
        question(session, b, S.MERGED, missed="own")
        question(session, b, S.DISMISSED, auto_dismissed=True)
        question(session, b, S.DISMISSED)
        question(session, b, S.DISMISSED, auto_dismissed=True, reason=worker.RECALLED_REASON)
        session.commit()
    result = metrics(client)
    k = {key: v["value"] for key, v in result["kpis"].items()}
    assert (k["conversations"], k["groups"], k["customers"], k["rounds"]) == (2, 2, 1, 5)
    assert (k["workbench_reply_rate"], k["adoption_rate"], k["exact_rate"]) == (3/4, 2/3, 1/3)
    assert k["ai_missed_rate_raw"] == 2/5
    assert k["ai_missed_rate"] == 2/5  # 分母和旧口径一样是全部轮次；分子是有建议却改写的一轮，加上转工单的一轮
    ai = result["ai"]
    assert [ai[x] for x in ("suggested", "confident", "exact", "minor", "major", "unused", "via_chat")] == [4, 1, 1, 1, 1, 0, 1]
    assert ai["dismissed_auto"] == ai["dismissed_manual"] == ai["reopened"] == 1
    assert ai["missed"] == dict(total=2, ticket=1, rewritten=1, own=0, transfer=0, escalated=0)
    assert ai["self_knowledge"] == dict(suggestions=3, replied=2, adopted=2, adoption_rate=1, others_adoption_rate=0)
    assert [p["label"] for p in result["breakdown"]["person"]] == ["李四"]


def test_work_natural_and_out_of_period_reply(client):
    with db.SessionLocal() as session:
        a = conversation(session, end=at(7, 10, 20))
        question(session, a, S.DISMISSED)
        question(session, a, S.ADOPTED, at(7, 10, 2), at(7, 10, 3), sent_at=at(7, 10, 12))
        b = conversation(session, "b", start=at(11, 18, 20), end=at(14, 9, 10))
        question(session, b, S.ANSWERED, reply=at(14, 9, 10))
        c = conversation(session, "c", started_by="李四")
        question(session, c, S.CLOSED)
        question(session, conversation(session, "d"), S.READY)
        question(session, conversation(session, "e"), S.DISMISSED)
        session.commit()
    first = metrics(client, end="2026-12-07")["response"]["first_response"]
    assert first["median"] == first["natural_median"] == 600
    assert first["unreplied"] == first["count"] == 1
    friday = metrics(client, start="2026-12-11")["response"]
    assert friday["first_response"]["median"] == friday["resolve"]["median"] == 1200
    assert friday["first_response"]["natural_median"] == (at(14, 9, 10) - at(11, 18, 20)).total_seconds()
    result = metrics(client)["response"]
    assert result["first_response"]["count"] == 2
    assert result["resolve"]["open"] == 3
    assert [r["count"] for r in result["buckets"]] == [0, 1, 0, 1, 1]


def test_overdue(client, monkeypatch):
    monkeypatch.setattr(settings, "ticket_holidays", "2026-12-09")
    with db.SessionLocal() as session:
        c = conversation(session)
        question(session, c, S.EDITED, reply=at(7, 10, 40))
        question(session, c, S.CLOSED, at(7, 11))
        question(session, c, S.ANSWERED, at(7, 23), at(8, 11))
        question(session, c, S.READY, at(8, 10))
        question(session, c, S.ANSWERED, at(8, 12), at(8, 12, 30))
        question(session, c, S.ANSWERED, at(9), at(10, 16))
        session.commit()
    result = metrics(client)
    overdue = result["overdue"]
    assert overdue["late"] == overdue["closed_unreplied"] == overdue["open_unreplied"] == 1
    assert overdue["groups"][0]["unreplied"] == 2
    assert result["kpis"]["overdue"]["value"] == 3
    assert metrics(client, overdue_minutes=40)["overdue"]["late"] == 0


def test_filter_prev_and_person(client):
    with db.SessionLocal() as session:
        teams = dict(session.execute(select(Team.name, Team.id)).all())
        a = session.scalar(select(Staff))
        a.team_id = teams["BI 组"]
        b = Staff(name="协助人", username="help", team_id=teams["中台组"], password_hash="unused")
        session.add(b)
        session.flush()
        c = conversation(session, start=at(7, 0), end=at(7, 12), handlers=(a, b))
        question(session, c, S.ADOPTED, reply=at(7, 0, 1), handled_by=b.name, content="建议")
        session.add(ConversationJoin(conversation_id=c.id, channel=W, group_id="a", at=at(),
                                     staff_name=b.name, kind="invite", side="bi"))
        prev = conversation(session, "b", start=at(6, 23, 59), end=at(7, 1), handlers=(b,))
        question(session, prev, S.CLOSED)
        question(session, prev, S.ANSWERED, at(7, 0, 30), at(7, 0, 31))
        other = conversation(session, "z", ch=F, handlers=(a,))
        question(session, other, S.CLOSED)
        question(session, c, S.ADOPTED, at(13, 23, 59), at(14, 0), handled_by=b.name)  # 对不上会话
        question(session, c, S.CLOSED, at(14, 0))  # 右边界不算
        session.commit()
    result = metrics(client, channel="wecom", team=str(teams["中台组"]))
    assert len(result["teams"]) == 2 and result["ai"]["transfers"] == 1
    assert result["prev_start"] == "2026-11-30" and result["prev_end"] == "2026-12-06"
    assert result["kpis"]["conversations"] == {"value": 1, "prev": 1}
    assert result["kpis"]["rounds"] == {"value": 2, "prev": 1}
    assert len(result["daily"]) == 7 and all(d["rounds"] == 0 for d in result["daily"][1:])
    assert len(result["breakdown"]["team"]) == 2
    people = {r["label"]: r for r in result["breakdown"]["person"]}
    assert people["协助人"]["exact"] == 1 and people["李四"]["exact"] == 0
    assert people["协助人"]["conversations"] == people["李四"]["conversations"] == 1
    assert metrics(client, team=str(teams["BI 组"]))["kpis"]["conversations"]["prev"] == 0
    assert metrics(client, channel="feishu")["kpis"]["rounds"]["value"] == 1
    assert metrics(client)["kpis"]["rounds"]["value"] == 4


def test_excluded_everywhere(client, fake_llm, monkeypatch):
    monkeypatch.setattr(settings, "metrics_exclude_groups", "测试1群, 另一个")
    with db.SessionLocal() as session:
        c = conversation(session, end=at(7, 12))
        r = question(session, c, S.CLOSED, name="内部测试1群-企微")
        session.add_all([link(), link("b"), GroupName(channel=W, group_id="b", name="另一个群"),
                         ServiceRecord(id=1, chat_id="a", served_on="2026-12-07"),
                         ticket("T1", group_id="a", channel=W, customer="甲公司"),
                         KnowledgeCandidate(suggestion_id=r.id, created_at=at()),
                         SendTask(channel=W, group_id="a", group_name="a", created_at=at(), status=SendStatus.SENT)])
        question(session, conversation(session, "b", end=at(7, 12)), S.ADOPTED)
        session.commit()
    ledger.sweep()
    result = metrics(client)
    assert result["kpis"]["conversations"]["value"] == result["kpis"]["rounds"]["value"] == 0
    assert not result["sending"]["rows"] and not result["customers"]
    assert result["knowledge"]["candidates"] == result["tickets"]["created"] == 0
    assert not client.get(URL + "/customers", params=PERIOD).json()["customers"]
    assert not client.get(URL + "/issues", params=SELECTION).json()["groups"]
    assert client.post(URL + "/issues/label", json=SELECTION).json() == {"queued": 0}
    assert labeling.sweep() == 0 and not fake_llm.generated


def test_sending(client):
    with db.SessionLocal() as session:
        session.add(SendAgent(agent_id="A", account_name="甲电脑"))
        for ch, agent, status, duration in [(W, "A", SendStatus.SENT, 8), (W, "A", SendStatus.FAILED, 4),
                                             (W, "B", SendStatus.SENT, 2), (W, None, SendStatus.MANUAL, None),
                                             (W, "A", SendStatus.QUEUED, None), (F, "bot", SendStatus.SENT, 5)]:
            session.add(SendTask(channel=ch, group_id="g", group_name="群", status=status, agent_id=agent,
                                 created_at=at(), claimed_at=at(7, 10, 1) if duration else None,
                                 finished_at=at(7, 10, 1) + timedelta(seconds=duration) if duration else None,
                                 replaced_by=uuid.uuid4() if duration == 4 else None,
                                 auto_retries=2 if duration == 4 else 0, recall_status="recalled" if duration == 8 else None))
        for kind, body in [("problem", SCAN_HINT), ("repeat", SCAN_HINT), ("problem", "其他")]:
            session.add(AlertEvent(kind=kind, title="提醒", body=body, keys=["send_agent:A"], created_at=at()))
        session.commit()
    result = metrics(client, team=str(uuid.uuid4()))
    rows = {r["key"]: r for r in result["sending"]["rows"]}
    a = rows["A"]
    assert a["name"] == "甲电脑" and a["tasks"] == 2 and a["success_rate"] == .5
    assert (a["median_seconds"], a["p90_seconds"], a["queue_median_seconds"]) == (6, 8, 60)
    assert (a["scan_alerts"], a["auto_retries"], a["recalls"]) == (1, 2, 1)
    assert rows["B"]["name"] == "B" and rows["feishu"]["sent"] == 1 and rows[""]["name"] == "未指定电脑"
    assert result["kpis"]["send_success_rate"]["value"] == .6
    assert metrics(client, channel="feishu")["sending"]["rows"] == [rows["feishu"]]


def _result(*refs):
    return IssueLabels(feedback="positive", feedback_reason="确认解决", issues=[
        dict(message_refs=[i], product="有数BI" if n == 0 else "未知", module="报告", category="使用咨询" if n == 0 else "未知",
             summary="报表打不开" * 20, resolution="清理缓存后恢复" * 20, resolved="resolved" if n == 0 else "partial")
        for n, i in enumerate(refs)])


def test_labels_and_relabel(client, fake_llm):
    assert usage.purpose_for(IssueLabels) == "issue_label"
    fake_llm.results[IssueLabels] = _result(1, 3)
    with db.SessionLocal() as session:
        owner = session.scalar(select(Staff))
        c = conversation(session, end=at(7, 12), handlers=(owner,))
        session.add(link())
        t = ticket("T1", channel=W, group_id="a")
        session.add_all([t, ticket("T2", conversation_id=c.id)])
        session.flush()
        first = question(session, c, S.ADOPTED, reply=at(7, 10, 10), handled_by="同事", ticket_id=t.id)
        message(session, c, at(7, 10, 9), "应该跳过", recalled_at=at(7, 10, 11))
        message(session, c, at(7, 10, 10), "请重试", sender_id="staff", sender_name="同事")
        second = question(session, c, S.CLOSED, at(7, 11))
        skipped = conversation(session, "b", end=at(7, 12))
        question(session, skipped, S.DISMISSED)
        session.commit()
    assert labeling.sweep() == 2 and len(fake_llm.generated) == 1
    schema, prompt = fake_llm.generated[0]
    assert schema is IssueLabels and "[1] 客户 客户甲 12-07 10:00" in prompt
    assert "[2] 我方 同事" in prompt and "应该跳过" not in prompt
    assert "已知产品：有数BI" in prompt and "使用咨询" in prompt
    with db.SessionLocal() as session:
        label = session.get(ConversationLabel, c.id)
        assert (label.status, label.customer, label.feedback, label.issue_count) == ("ok", "甲公司", "positive", 2)
        signature = label.signature
        assert session.get(ConversationLabel, skipped.id).status == "skip"
        a, b = session.scalars(select(ConversationIssue).order_by(ConversationIssue.seq)).all()
        assert a.suggestion_ids == [str(first.id)] and b.suggestion_ids == [str(second.id)]
        assert a.ticket_numbers == ["T1", "T2"] and b.ticket_numbers == ["T2"]
        assert a.first_response_seconds == 600 and b.first_response_seconds is None
        assert a.handler == "同事" and b.handler == "李四"
        assert a.product == "有数BI" and b.product == "其他" and not b.category
        assert len(a.summary) == 60 and len(b.resolution) == 80
    result = metrics(client)
    assert result["customers"][0]["positive"] == 1 and result["customers"][0]["issues"] == 2
    assert result["daily"][0]["products"] == {"有数BI": 1, "其他": 1}
    assert result["topics"]["categories"] == [{"key": "使用咨询", "count": 1, "prev": 0}]
    assert labeling.sweep() == 0
    fake_llm.results[IssueLabels] = _result(4)
    with db.SessionLocal() as session:
        third = question(session, c, S.CLOSED, at(7, 11, 30))
        session.commit()
    assert labeling.sweep() == 1
    with db.SessionLocal() as session:
        assert session.get(ConversationLabel, c.id).signature != signature
        current = session.scalars(select(ConversationIssue)).one()
        assert current.id not in (a.id, b.id) and current.suggestion_ids == [str(third.id)]


def test_failed_relabel_keeps_last_issues(client, fake_llm, monkeypatch):
    monkeypatch.setattr(labeling, "_priority", {})
    fake_llm.results[IssueLabels] = _result(1)
    with db.SessionLocal() as session:
        c = conversation(session, end=at(7, 12))
        session.add(link())
        question(session, c, S.ADOPTED)
        session.commit()
    assert labeling.sweep() == 1
    before = client.get(URL + "/issues", params=SELECTION).json()
    assert len(before["items"]) == 1 and before["unlabeled"] == 0
    with db.SessionLocal() as session:
        session.get(type(c), c.id).ended_at = at(7, 13)
        session.commit()
    fake_llm.error = RuntimeError("模拟失败")
    assert labeling.sweep() == 1
    ledger.sweep()
    after = client.get(URL + "/issues", params=SELECTION).json()
    # 上次整理好的还在，也不多出临时记录；仍算没整理完，可以在页面上点名重整。
    assert after["items"] == before["items"] and after["unlabeled"] == 1
    listed = client.get(URL + "/customers", params=PERIOD).json()["customers"]
    assert [r["issues"] for r in listed] == [1]
    assert client.post(URL + "/issues/label", json=SELECTION).json() == {"queued": 1}
    fake_llm.error = None
    assert labeling.sweep() == 1
    assert client.get(URL + "/issues", params=SELECTION).json()["unlabeled"] == 0


def test_failed_limit_priority_and_batch(client, fake_llm, monkeypatch):
    monkeypatch.setattr(labeling, "_priority", {})
    fake_llm.error = RuntimeError("不要记录这段内容")
    with db.SessionLocal() as session:
        c = conversation(session, end=at(7, 12))
        session.add(link())
        question(session, c, S.CLOSED)
        session.commit()
    for n in range(3):
        assert labeling.sweep() == 1
        with db.SessionLocal() as session:
            label = session.get(ConversationLabel, c.id)
            assert label.status == "failed" and label.attempts == n + 1
            assert "不要记录" not in label.error
    assert labeling.sweep() == 0 and len(fake_llm.generated) == 3
    assert metrics(client)["topics"]["unlabeled"] == 1
    fake_llm.error = None
    fake_llm.results[IssueLabels] = _result(1)
    monkeypatch.setattr(settings, "metrics_label_batch", 1)
    with db.SessionLocal() as session:
        for d in [8, 9]:
            new = conversation(session, str(d), start=at(d), end=at(d, 12))
            question(session, new, S.ADOPTED)
        session.commit()
    for _ in range(2):  # 重复点也只排一份
        assert client.post(URL + "/issues/label", json=SELECTION).json() == {"queued": 1}
    assert labeling.sweep() == 1
    with db.SessionLocal() as session:
        label = session.get(ConversationLabel, c.id)
        assert label.status == "ok" and label.attempts == 0
        assert not session.get(ConversationLabel, new.id)
    assert labeling.sweep() == 1
    with db.SessionLocal() as session:
        assert session.get(ConversationLabel, new.id).status == "ok"
    monkeypatch.setattr(labeling, "_provider", lambda: None)
    assert labeling.sweep() == 0


def test_open_conversation_and_prompt_limit(client, fake_llm, monkeypatch):
    monkeypatch.setattr(labeling, "_priority", {})
    now = datetime.now(timezone.utc)
    fake_llm.results[IssueLabels] = _result(1, 85)
    with db.SessionLocal() as session:
        recent = conversation(session, "recent", start=now - timedelta(hours=47))
        question(session, recent, S.ADOPTED)
        start = now - timedelta(hours=49)
        c = conversation(session, "old", start=start, ch=F)
        question(session, c, S.CLOSED)
        a = Attachment(filename="记录.pdf", mime="application/pdf", size=5, sha256="x", source="channel",
                       extracted_text="识别出文字" + "中"*250)
        session.add(a)
        session.flush()
        for n in range(2, 85):
            media = {2: MessageType.FILE, 3: MessageType.IMAGE}.get(n, MessageType.TEXT)
            message(session, c, start + timedelta(seconds=n), "甲"*600, msg_type=media,
                    raw={"source": "workbench"}, attachment_id=a.id if n == 2 else None)
        question(session, c, S.CLOSED, start + timedelta(seconds=85))
        session.commit()
    assert labeling.sweep() == 1
    prompt = fake_llm.generated[0][1]
    assert len(prompt) <= 12000 and "……省略 5 条……" in prompt and "[85] 客户" in prompt
    assert "[文件 记录.pdf] 识别出文字" in prompt and "[图片]" in prompt and "[2] 我方" in prompt
    with db.SessionLocal() as session:
        assert not session.get(ConversationLabel, recent.id)
        assert session.get(ConversationLabel, c.id).issue_count == 2
    fake_llm.results[IssueLabels] = _result(1)
    labeling.enqueue([recent.id])  # 点名整理的不等满 48 小时
    assert labeling.sweep() == 1
    with db.SessionLocal() as session:
        assert session.get(ConversationLabel, recent.id).status == "ok"


def test_knowledge_eval_tickets_ep(client):
    with db.SessionLocal() as session:
        for status, state in [(CandidateStatus.APPROVED, "auto"), (CandidateStatus.RETIRED, "auto"),
                              (CandidateStatus.PENDING, None), (CandidateStatus.REJECTED, None)]:
            session.add(KnowledgeCandidate(status=status, auto_state=state, created_at=at()))
        session.add(KnowledgeCandidate(created_at=at(5), synced_at=at()))
        run = EvalRun(set_name="题库", set_version=7, total=2, status="done", finished_at=at())
        case = EvalCase(set_name="题库", code="1", kind="通用", area="BI", question="问题", expected="回答")
        session.add_all([run, case, EvalRun(set_name="题库", status="stopped", finished_at=at())])
        session.flush()
        session.add(EvalResult(run_id=run.id, case_id=case.id, passed=True))
        team = session.scalar(select(Team.id).where(Team.name == "BI 组"))
        for n, state in enumerate([3, 4, 8, 1]):
            session.add(ticket(f"T{n}", ep_filed_at=at(), ep_state_code=state, ep_status="新建", team_id=team,
                               channel=W, first_breached=n == 0, resolve_breached=n == 1, product="知数",
                               closed_at=at(7, 11) if n == 0 else None, status="closed" if n == 0 else "doing"))
        session.add(ticket("old", team_id=team, channel=W, created_at=at(1)))
        session.add(ticket("other", channel=F))
        session.commit()
    data = metrics(client, channel="wecom", team=str(team))
    k = data["knowledge"]
    assert k["candidates"] == 4 and k["approved"] == k["auto_approved"] == k["synced"] == 1
    assert k["retired"] == k["rejected"] == k["pending_review"] == 1
    assert len(k["eval"]) == 1 and k["eval"][0]["pass_rate"] == .5 and k["eval"][0]["set_version"] == 7
    t = data["tickets"]
    assert t["created"] == t["open"] == 4 and t["closed"] == 1
    assert t["first_breached"] == t["resolve_breached"] == 1 and t["close_median"] == 3600
    assert t["ep"] == {"filed": 4, "closed": 3, "open": 1, "close_median": 3600}
    assert metrics(client, channel="feishu")["knowledge"] == k


def _seed_list():
    with db.SessionLocal() as session:
        session.add_all([CustomerProfile(name="甲公司", level="重要", purchased=["知数"]),
                         CustomerProfile(name="无活动公司"), link(), link("b"), link("c", ch=F),
                         GroupName(channel=W, group_id="b", name="BD 运维群")])
        a = conversation(session, start=at(9, 0, 1), end=at(9, 11))
        question(session, a, S.ADOPTED)
        session.add(ConversationLabel(conversation_id=a.id, channel=W, group_id="a", customer="旧绑定",
                                      status="ok", signature="old", feedback="negative", issue_count=1))
        session.add(ConversationIssue(conversation_id=a.id, channel=W, group_id="a", seq=1, customer="旧绑定",
                                      first_at=at(9), last_at=at(9, 11), summary="工作台问题", product="有数BI",
                                      category="使用咨询", module="报告", resolution="已回复", resolved="partial",
                                      first_response_seconds=600, ticket_numbers=["T1"], handler="王五"))
        c = conversation(session, "c", start=at(10), end=at(10, 11), ch=F)
        question(session, c, S.EDITED, reply=at(10, 10, 5), question="兜底问题" * 20, final_content="答复" * 50)
        question(session, c, S.CLOSED, at(10, 10, 20))
        for n, (gid, d) in enumerate([("a", 8), ("a", 9), ("a", 10), ("b", 12), ("c", 7)], 1):
            session.add(ServiceRecord(id=n, chat_id=gid, served_on=f"2026-12-{d:02}", description=f"旧记录{n}",
                                      solution="完成", category="功能异常", resolved=1 if n == 1 else None))
        session.add_all([ticket("T1", group_id="a", channel=W, ep_number="EP-001"),
                         ticket("T2", group_id="a", channel=W, ep_number="EP-002", solution="EP-002 " + "方案"*60),
                         ticket("T3", customer="甲公司", status="solved", title="=1+1")])
        session.commit()
    ledger.sweep()


def test_customers_preview_and_cutoff(client):
    _seed_list()
    customers = client.get(URL + "/customers", params=PERIOD).json()["customers"]
    assert len(customers) == 1
    row = customers[0]
    assert (row["issues"], row["records"], row["tickets"], len(row["groups"])) == (2, 2, 2, 3)
    result = client.get(URL + "/customers", params={**PERIOD, "q": "活动"}).json()["customers"]
    assert result[0]["customer"] == "无活动公司" and result[0]["issues"] == 0 and result[0]["last_at"] is None
    data = client.get(URL + "/issues", params=SELECTION).json()
    assert data["profile"]["level"] == "重要" and data["unlabeled"] == 1
    summary = data["summary"]
    assert summary["workbench"] == summary["records"] == summary["tickets"] == 2
    assert summary["first_response_median"] == 450 and summary["total"] == 6
    rows = data["items"]
    assert [r["date"] for r in rows] == sorted([r["date"] for r in rows], reverse=True)
    records = [r for r in rows if r["source"] == "record"]
    assert [r["id"] for r in records] == ["record:4", "record:1"]
    assert records[0]["product"] == "数据中台" and records[0]["status"] == "未登记"
    assert records[1]["product"] == "有数BI" and records[1]["status"] == "已解决"
    pending = next(r for r in rows if r["id"].startswith("conv:"))
    assert pending["status"] == "待跟进" and len(pending["summary"]) == 60 and len(pending["resolution"]) == 80
    assert [r["ticket"] for r in rows].count("T1") == 1
    tickets = {r["ticket"]: r for r in rows if r["ticket"]}
    assert tickets["T1"]["status"] == "部分解决" and tickets["T1"]["ep"] == "EP-001"
    assert tickets["T2"]["status"] == "处理中" and len(tickets["T2"]["resolution"]) == 80
    assert tickets["T3"]["status"] == "已解决"
    no_records = client.get(URL + "/issues", params=dict(**SELECTION, records=False)).json()
    assert no_records["summary"]["total"] == 4
    later = client.get(URL + "/issues", params={**SELECTION, "start": "2026-12-10"}).json()
    assert later["summary"]["records"] == 1  # a 群接手日早于区间，也不能重复


@pytest.mark.parametrize("handler", [True, False])
def test_export(client, handler):
    _seed_list()
    data = client.get(URL + "/issues", params=SELECTION).json()
    resp = client.post(URL + "/issues/export", json=dict(**SELECTION, handler=handler, exclude=["record:1"]))
    assert resp.status_code == 200
    assert "甲公司_问题处理清单_2026-12-07至2026-12-13.xlsx" in unquote(resp.headers["Content-Disposition"])
    book = load_workbook(BytesIO(resp.content))
    assert book.sheetnames == ["问题清单", "汇总"]
    sheet = book.active
    assert sheet.max_row == len(data["items"]) - 1 + 3
    assert sheet.freeze_panes == "A4" and sheet["G4"].alignment.wrap_text
    assert "共 5 个问题" in sheet["A2"].value
    assert ("处理人" in [c.value for c in sheet[3]]) == handler
    dates = [c.value for c in sheet["B"][3:]]
    assert dates == sorted(dates)
    assert [c.value for c in sheet["A"][3:]] == list(range(1, 6))
    assert next(c for c in sheet["G"] if c.value == "=1+1").data_type == "s"
    text = str(list(sheet.values)) + str(list(book["汇总"].values))
    assert not any(s in text for s in ("EP-", "重要", "旧记录1", "negative", "旧绑定"))
    assert ("王五" in text) == handler
    assert ("2026-12", 5, None) in list(book["汇总"].values)


def test_check_adoption_against_stats_page(client):
    # 两页按不同时间统计。把提问和处理都放在同一周，直接和原采纳页对账。
    now = datetime.now(timezone.utc)
    today = now.astimezone(timezone(timedelta(hours=8))).date()
    monday = today - timedelta(days=today.weekday())
    when = datetime.combine(monday, datetime.min.time(), timezone(timedelta(hours=8))).astimezone(timezone.utc)
    with db.SessionLocal() as session:
        c = conversation(session, start=when)
        for status, adoption in [(S.ADOPTED, None), (S.EDITED, "minor"), (S.EDITED, None), (S.EDITED, "unused")]:
            question(session, c, status, when, now, adoption=adoption, handled_by="李四", content="建议")
        question(session, c, S.DISMISSED, when, now, auto_dismissed=True, reason=worker.RECALLED_REASON)
        session.commit()
    old = client.get("/api/stats/adoption", params={"weeks": 1}).json()["weeks"][0]["total"]
    result = metrics(client, start=monday.isoformat(), end=today.isoformat())
    assert old["replied"] == result["ai"]["workbench_replies"] == 4
    for key in ("exact", "minor", "major", "unused"):
        assert result["ai"][key] == old[key] == 1
    assert result["kpis"]["adoption_rate"]["value"] == (old["exact"] + old["minor"]) / old["replied"]
    assert old["dismissed"] == result["ai"]["dismissed_auto"] == 0


def test_label_one_failure_does_not_stop_batch(client, fake_llm, monkeypatch):
    with db.SessionLocal() as session:
        first = conversation(session, "later", start=at(8), end=at(8, 12))
        second = conversation(session, "earlier", end=at(7, 12))
        question(session, first, S.CLOSED, name="甲群")
        question(session, second, S.CLOSED, name="乙群")
        session.commit()
    calls = []

    def generate(system, prompt, schema):
        calls.append(prompt)
        if "甲群" in prompt:
            raise RuntimeError
        return _result(1), "fake-model"

    monkeypatch.setattr(fake_llm, "generate", generate)
    assert labeling.sweep() == 2
    assert "甲群" in calls[0] and "乙群" in calls[1]
    with db.SessionLocal() as session:
        assert session.get(ConversationLabel, first.id).status == "failed"
        assert session.get(ConversationLabel, second.id).status == "ok"


def test_customer_without_group_and_empty_export(client):
    with db.SessionLocal() as session:
        session.add_all(CustomerProfile(name=f"客户{i}") for i in range(32))
        session.add(ticket("T4", customer="客户31", status="doing"))
        session.commit()
    ledger.sweep()
    names = client.get(URL + "/customers", params=dict(**PERIOD, q="客户")).json()["customers"]
    assert len(names) == 30 and names[0]["customer"] == "客户31" and names[0]["tickets"] == 1
    selection = dict(**PERIOD, customer="客户31")
    report = client.get(URL + "/issues", params=selection).json()
    assert not report["groups"] and len(report["items"]) == 1
    resp = client.post(URL + "/issues/export", json=dict(**selection, exclude=[report["items"][0]["id"]]))
    book = load_workbook(BytesIO(resp.content))
    assert book.active.max_row == 3 and "共 0 个问题" in book.active["A2"].value
    assert book["汇总"]["A1"].value == "问题类别"


def test_export_hides_addresses():
    from app.metrics.export import _public_text
    text = _public_text("访问 10.12.3.4:8080 报错，V1.2.3.4 版本，192.168.1.10 也不行，EP-9 跟进中", "EP-9")
    assert text == "访问 （地址略） 报错，V1.2.3.4 版本，（地址略） 也不行，相关事项 跟进中"
    # 总表入库时已经打码的，给客户看也换成中文说明
    assert _public_text("连[IP]:8080用[账号]/[密码]登录", None) == "连（地址略）用（略）登录"
    assert _public_text("https://docs.popo.netease.com/a/1?x=2", None) == ""
    assert _public_text("见 https://study.sf.163.com/documents/read/1", None) == "见 https://study.sf.163.com/documents/read/1"


def test_popo_channel(client):
    # 12-17 泡泡渠道接进来后，看板按渠道分时没有「泡泡」的名字，整页报 500。
    with db.SessionLocal() as session:
        c = conversation(session, "popo-g", ch=Channel.POPO, end=at(7, 12))
        question(session, c, S.ADOPTED, reply=at(7, 10, 1), name="有数内部问题群")
        session.add(SendTask(channel=Channel.POPO, group_id="popo-g", group_name="有数内部问题群", status=SendStatus.SENT,
                             created_at=at(), claimed_at=at(7, 10, 1), finished_at=at(7, 10, 2)))
        session.commit()
    result = metrics(client)
    assert {r["key"]: r["label"] for r in result["breakdown"]["channel"]} == {"popo": "泡泡"}
    assert [(r["name"], r["sent"]) for r in result["sending"]["rows"]] == [("泡泡", 1)]
    assert metrics(client, channel="popo")["kpis"]["conversations"]["value"] == 1
    assert metrics(client, channel="wecom")["kpis"]["conversations"]["value"] == 0
