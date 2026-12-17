"""滚动题库在 SQLite 和假模型下的业务验收。"""
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app import db, sensitive
from app.ai import evaluate, eval_refresh, similar, suggest
from app.ai.auto_review import Duplicate
from app.ai.evaluate import Verdict
from app.ai.knowledge import KnowledgeItem
from app.config import settings
from app.main import _eval_schedule_once
from app.models import (CandidateStatus, Channel, EvalCase, EvalIntake, EvalResult, EvalRun, EvalSetVersion,
                        KnowledgeCandidate, Message, MessageType, QaEntry, Suggestion, SyncCursor)

NOW = datetime(2026, 12, 7, 4, tzinfo=eval_refresh.BEIJING)


@pytest.fixture
def fake_redact(fake_llm, monkeypatch):
    original = fake_llm.generate
    def generate(system, prompt, schema):
        if schema is eval_refresh.Redacted:
            fake_llm.generated.append((schema, prompt))
            return schema(**json.loads(prompt)), "fake"
        return original(system, prompt, schema)
    monkeypatch.setattr(fake_llm, "generate", generate)
    fake_llm.results[eval_refresh.QuestionCheck] = eval_refresh.QuestionCheck(verdict="提问", reason="在问怎么设置")
    return fake_llm


def make_case(session, code, area="BI+知数", days=30, **kw):
    c = EvalCase(set_name="滚动", code=code, kind=kw.pop("kind", "确认答对"), area=area, branch="有数",
                 question=kw.pop("question", code), context="", expected="", must_not="", reference="",
                 expected_keys=[], active=True, added_at=NOW - timedelta(days=days), **kw)
    session.add(c)
    session.flush()
    return c


def add_source(session, question="怎么设置缓存？", group="客户服务群", candidate=True, status=CandidateStatus.APPROVED,
               auto_dismissed=False, previous=True):
    group_id = str(uuid.uuid4())
    if previous:
        session.add(Message(channel=Channel.WECOM, external_id=str(uuid.uuid4()), group_id=group_id,
                            group_name=group, sender_id="staff", sender_name="李四", is_external_group=True,
                            msg_type=MessageType.TEXT, content="之前的上下文", sent_at=NOW - timedelta(minutes=5)))
    m = Message(channel=Channel.WECOM, external_id=str(uuid.uuid4()), group_id=group_id, group_name=group,
                sender_id="wm_012345678901234567890123456789ab", sender_name="张三", is_external_group=True,
                msg_type=MessageType.TEXT, content=question, sent_at=NOW - timedelta(minutes=1))
    session.add(m)
    session.flush()
    s = Suggestion(message_id=m.id, final_content="回复: 原文\n- - - -\n请打开设置", auto_dismissed=auto_dismissed,
                   reopened_by="李四" if auto_dismissed else None)
    session.add(s)
    session.flush()
    c = None
    if candidate:
        c = KnowledgeCandidate(suggestion_id=s.id, status=status, title="缓存", answer="打开设置", branch="有数",
                               customer_question=question, customer_reply="请打开设置", reviewer="李四", reviewed_at=NOW)
        session.add(c)
        session.flush()
    return m, s, c


def test_candidate_intake_retire_and_sources(client, fake_redact):
    with db.SessionLocal() as s:
        make_case(s, "seed")
        m, sug, cand = add_source(s, "@张三 怎么设置缓存？")
        add_source(s, "不应加入测试群", group="联调测试群")
        add_source(s, "未审核", status=CandidateStatus.PENDING)
        add_source(s, "观察中", status=CandidateStatus.PROPOSED)
        _, _, ticket_cand = add_source(s, "有关联建议的工单")
        ticket_cand.ticket_id = uuid.uuid4()
        _, _, legacy_cand = add_source(s, "关联建议的旧卡")
        legacy_cand.legacy_card = {"old": True}
        s.add(KnowledgeCandidate(status=CandidateStatus.APPROVED, title="工单", ticket_id=uuid.uuid4()))
        s.commit()
        result = eval_refresh.refresh(s, NOW)
        assert len(result['added']) == 1 and result['skipped'] == 1 and result['version'] == 1
        case = s.scalar(select(EvalCase).where(EvalCase.source_ref == f"cand:{cand.id}"))
        assert case.question == "@某人 怎么设置缓存？"
        assert case.context == "技术支持：之前的上下文" and case.expected == "请打开设置"
        assert case.data['src_messages'] == [str(m.id)] and case.data['src_suggestion'] == str(sug.id)
        assert case.data['src_candidate'] == str(cand.id) and case.added_version == 1
        assert not eval_refresh.refresh(s, NOW)['added']
        cand.status = CandidateStatus.RETIRED
        s.commit()
        result = eval_refresh.refresh(s, NOW)
        assert len(result['retired']) == 1 and result['version'] == 2
        assert case.retire_reason == "知识已下架" and case.retired_version == 2


def test_mask_and_model_rewrite_failure_retry(client, fake_redact, monkeypatch):
    assert sensitive.mask("手机13812345678 邮箱a@example.com IP 192.168.1.2 版本v10.2.3.4 密码: abcdef") == \
        "手机[手机号] 邮箱[邮箱] IP [IP] 版本v10.2.3.4 密码: [密码]"
    assert sensitive.hits("密码: [密码]") == []
    with db.SessionLocal() as s:
        _, _, cand = add_source(s, "某某公司如何配置数据集？")
        s.commit()
        def rewrite(system, prompt, schema):
            if schema is eval_refresh.QuestionCheck:
                return schema(verdict="提问"), "fake"
            obj = json.loads(prompt)
            obj['question'] = obj['question'].replace("某某公司", "某公司")
            return schema(**obj), "fake"
        monkeypatch.setattr(fake_redact, "generate", rewrite)
        assert len(eval_refresh.refresh(s, NOW)['added']) == 1
        assert s.scalar(select(EvalCase).where(EvalCase.source_ref == f"cand:{cand.id}")).question.startswith("某公司")
        _, _, cand2 = add_source(s, "不同的查询问题")
        s.commit()
        def bad(system, prompt, schema):
            if schema is eval_refresh.QuestionCheck:
                return schema(verdict="提问"), "fake"
            obj = json.loads(prompt)
            obj['question'] = "x"
            return schema(**obj), "fake"
        monkeypatch.setattr(fake_redact, "generate", bad)
        assert eval_refresh.refresh(s, NOW)['pending'] == 1
        assert s.get(EvalIntake, f"cand:{cand2.id}") is None


def test_dedupe_exact_vector_and_model(client, fake_redact, monkeypatch):
    with db.SessionLocal() as s:
        make_case(s, "A", question="怎么设置缓存？", embedding=[1, 0], embedding_model="fake")
        s.commit()
        assert eval_refresh.duplicate(s, "怎么设置 缓存!", "工作台真实群")[0].code == "A"
        monkeypatch.setattr(settings, "embedding_model", "fake")
        monkeypatch.setattr(similar, "_embed", lambda texts: [[1, 0] for _ in texts])
        assert eval_refresh.duplicate(s, "别的说法", "工作台真实群")[0].code == "A"
        monkeypatch.setattr(similar, "_embed", lambda texts: [[0.85, (1 - .85**2)**.5] for _ in texts])
        fake_redact.results[Duplicate] = Duplicate(duplicate="E1", reason="同一问题")
        assert eval_refresh.duplicate(s, "另一种说法", "工作台真实群")[0].code == "A"
        assert eval_refresh.duplicate(s, "怎么设置缓存？", "是否需要回复")[0] is None


def test_trim_difficult_recent_and_easy(client, monkeypatch):
    monkeypatch.setattr(settings, "eval_rolling_cap_bi", 2)
    with db.SessionLocal() as s:
        easy = make_case(s, "easy", days=90)
        old = make_case(s, "old", days=80)
        hard = make_case(s, "hard", days=70)
        new = make_case(s, "new", days=1)
        for i in range(3):
            run = EvalRun(set_name="滚动", status="done", total=2, started_at=NOW - timedelta(days=i))
            s.add(run); s.flush()
            s.add(EvalResult(run_id=run.id, case_id=easy.id, passed=True))
            if i == 0:
                s.add(EvalResult(run_id=run.id, case_id=hard.id, passed=False))
        s.flush()
        retired, notes = eval_refresh.trim(s, NOW)
        assert [(c.code, c.retire_reason) for c in retired] == [("easy", "长期全对"), ("old", "超出上限")]
        assert hard.active and new.active and not notes
        monkeypatch.setattr(settings, "eval_rolling_cap_bi", 1)
        _, notes = eval_refresh.trim(s, NOW)
        assert "暂超上限 1 道" in notes[0]


def test_seed_and_reopened(client, fake_redact, monkeypatch):
    monkeypatch.setattr(settings, "eval_rolling_cap_bi", 1)
    with db.SessionLocal() as s:
        evaluate.import_cases(s, "v1", [{"id": str(i), "kind": "确认答对", "branch": "有数", "question": f"问题{i}"} for i in range(2)])
        for c in s.scalars(select(EvalCase)):
            c.updated_at = NOW - timedelta(days=30)
        s.commit()
        report = eval_refresh.seed(s, ["v1"], NOW)
        assert report['version'] == 1 and report['areas']['BI+知数']['留下'] == 1
        with pytest.raises(evaluate.EvalError):
            eval_refresh.seed(s, ["v1"], NOW)
        add_source(s, "这条消息要回复", candidate=False, auto_dismissed=True)
        s.commit()
        result = eval_refresh.refresh(s, NOW)
        c = s.scalar(select(EvalCase).where(EvalCase.source_ref.like("sug:%")))
        assert len(result['added']) == 1 and c.kind == "是否需要回复" and c.expect_reply is True and c.area == "通用"


def test_api_schedule_versions_and_trend(client, fake_redact, monkeypatch):
    monkeypatch.setattr(evaluate, "submit", lambda *args: None)
    monkeypatch.setattr(settings, "eval_rolling_enabled", True)
    monkeypatch.setattr(settings, "eval_weekly_enabled", True)
    with db.SessionLocal() as s:
        c = make_case(s, "A")
        evaluate.record_version(s, "滚动", "初始化", [c], [])
        s.commit()
    _eval_schedule_once(NOW)
    with db.SessionLocal() as s:
        run = s.scalar(select(EvalRun))
        assert run.started_by == "每周自动评测" and run.set_version == 1 and run.case_ids == [str(c.id)]
        assert s.get(SyncCursor, "eval_refresh") is not None
        run.status = "done"
        run.started_at = NOW
        s.add(EvalResult(run_id=run.id, case_id=c.id, passed=True))
        s.commit()
    _eval_schedule_once(NOW)
    with db.SessionLocal() as s:
        assert len(s.scalars(select(EvalRun)).all()) == 1
    row = client.get('/api/eval/sets').json()[0]
    assert row['rolling'] and row['version'] == 1 and row['caps']['通用'] == 60 and row['last_refresh_at']
    assert client.get('/api/eval/sets/滚动/versions').json()[0]['version'] == 1
    assert client.post('/api/eval/sets/v1/refresh').status_code == 409
    trend = client.get('/api/eval/trend', params={'set_name': '滚动'}).json()
    assert len(trend) == 1 and trend[0]['passed'] == 1 and trend[0]['areas'][0]['done'] == 1


def test_evaluation_excludes_original_reply_knowledge_and_card(client, fake_llm, monkeypatch):
    from app import cards
    monkeypatch.setattr(settings, "embedding_model", "fake")
    monkeypatch.setattr(settings, "knowledge_mcp_url", "http://fake.test")
    monkeypatch.setattr(similar, "_embed", lambda texts: [[1.0, 0.0] for _ in texts])
    fake_llm.results[Verdict] = Verdict(verdict="对", reason="正确")
    with db.SessionLocal() as s:
        m, sug, cand = add_source(s, "怎么配置缓存？")
        s.add(QaEntry(source="reply", suggestion_id=sug.id, message_id=m.id, question="缓存原来的问法",
                      answer="原始回复不得出现", embedding=[1, 0], model="fake"))
        s.add(QaEntry(source="knowledge", candidate_id=cand.id, question="缓存整理后的问法",
                      answer="原始知识不得出现", embedding=[1, 0], model="fake"))
        s.add(QaEntry(source="reply", message_id=uuid.uuid4(), question="其他缓存问法",
                      answer="其他历史回复可用", embedding=[1, 0], model="fake"))
        card = cards.card_id_for(cand)
        c = make_case(s, "case", question="请问如何配置缓存", data={"src_candidate": str(cand.id),
                      "src_suggestion": str(sug.id), "src_messages": [str(m.id)], "card_id": card})
        s.commit()
        spec = evaluate.CaseSpec.of(c)
    monkeypatch.setattr(suggest, "retrieve_knowledge", lambda *args, **kwargs: [
        KnowledgeItem(kind="card", branch="有数", title="原题卡", source_id=card, snippet="纠错卡答案不得出现"),
        KnowledgeItem(kind="faq", branch="有数", title="可用资料", source_id="other", snippet="可用资料")])
    result = evaluate.run_case(spec)
    assert not result.get('error')
    prompt = fake_llm.calls[-1][1]
    assert "原始回复不得出现" not in prompt and "原始知识不得出现" not in prompt and "纠错卡答案不得出现" not in prompt
    assert "可用资料" in prompt and "其他历史回复可用" in prompt


def test_daily_limit_and_embedding_failure_retry(client, fake_redact, monkeypatch):
    monkeypatch.setattr(settings, "eval_daily_max_new", 1)
    with db.SessionLocal() as s:
        _, _, first_cand = add_source(s, "第一条不同问题")
        _, _, second = add_source(s, "第二条不同问题")
        s.commit()
        first = eval_refresh.refresh(s, NOW)
        assert len(first['added']) == 1 and first['pending'] == 1
        again = eval_refresh.refresh(s, NOW)
        assert len(again['added']) == 0 and again['pending'] == 1
        monkeypatch.setattr(similar, "_embed", lambda texts: (_ for _ in ()).throw(RuntimeError("向量服务失败")))
        failed = eval_refresh.refresh(s, NOW + timedelta(days=1))
        assert failed['pending'] == 1
        assert sum(s.get(EvalIntake, f"cand:{c.id}") is None for c in (first_cand, second)) == 1


def test_scheduler_waits_for_other_run_and_sets_are_fixed(client, fake_redact, monkeypatch):
    monkeypatch.setattr(evaluate, "submit", lambda *args: None)
    monkeypatch.setattr(settings, "eval_rolling_enabled", True)
    monkeypatch.setattr(settings, "eval_weekly_enabled", True)
    with db.SessionLocal() as s:
        c = make_case(s, "A")
        evaluate.record_version(s, "滚动", "初始化", [c], [])
        other = EvalRun(set_name="别的", status="running", total=1)
        s.add(other); s.commit()
    _eval_schedule_once(NOW)
    with db.SessionLocal() as s:
        assert not s.scalar(select(EvalRun.id).where(EvalRun.started_by == "每周自动评测"))
        s.get(EvalRun, other.id).status = "done"
        s.commit()
    _eval_schedule_once(NOW)
    with db.SessionLocal() as s:
        run = s.scalar(select(EvalRun).where(EvalRun.started_by == "每周自动评测"))
        c = s.get(EvalCase, c.id)
        c.active = False
        make_case(s, "B")
        s.commit()
        assert [x.code for x in evaluate.selected_cases(s, run)] == ["A"]


def test_import_versions_and_permissions(client):
    from fastapi.testclient import TestClient
    from app.main import app
    records = [{"id": "A", "kind": "确认答对", "question": "第一个问题"},
               {"id": "B", "kind": "确认答对", "question": "第二个问题"}]
    def upload(rows):
        return client.post('/api/eval/sets/v1/import', files={'file': ('x.json', json.dumps(rows).encode())})
    assert upload(records).status_code == 200
    assert upload([dict(records[0], question="改写的问题")]).status_code == 200
    versions = client.get('/api/eval/sets/v1/versions').json()
    assert [v['version'] for v in versions] == [2, 1] and versions[0]['by'] == "李四"
    assert versions[0]['retired'] == 1
    with db.SessionLocal() as s:
        old = s.scalar(select(EvalCase).where(EvalCase.set_name == "v1", EvalCase.code == "B"))
        assert old.retire_reason == "导入时停用" and old.retired_version == 2
    assert upload(records).status_code == 200
    with db.SessionLocal() as s:
        old = s.scalar(select(EvalCase).where(EvalCase.set_name == "v1", EvalCase.code == "B"))
        assert old.retired_at is None and old.retire_reason is None and old.retired_version is None
    client.post('/api/staff', json={'name': '王五', 'username': 'wangwu', 'password': 'secret-123', 'role': 'support'})
    visitor = TestClient(app)
    assert visitor.post('/api/auth/login', json={'username': 'wangwu', 'password': 'secret-123'}).status_code == 200
    assert visitor.post('/api/eval/sets/滚动/refresh').status_code == 403
    assert visitor.get('/api/eval/sets/v1/versions').status_code == 200


def test_multiple_customer_messages_and_media(client, fake_redact):
    from app.models import Attachment
    with db.SessionLocal() as s:
        first, sug, cand = add_source(s, "第一条客户问题")
        attachment = Attachment(filename="image.png", mime="image/png", size=1, sha256="a" * 64,
                                source="channel", extracted_text="识别出的报错文字")
        s.add(attachment); s.flush()
        second = Message(channel=first.channel, external_id=str(uuid.uuid4()), group_id=first.group_id,
                         group_name=first.group_name, sender_id=first.sender_id, sender_name="客户",
                         is_external_group=True, msg_type=MessageType.IMAGE, content="[图片]",
                         attachment_id=attachment.id, sent_at=NOW)
        s.add(second); s.flush()
        sug.covers = [str(second.id), str(first.id)]
        s.commit()
        result = eval_refresh.refresh(s, NOW)
        assert len(result['added']) == 1
        case = s.scalar(select(EvalCase).where(EvalCase.source_ref == f"cand:{cand.id}"))
        assert case.question == "第一条客户问题\n识别出的报错文字"
        assert case.data['round'] == ["客户：第一条客户问题", "客户：识别出的报错文字"]
        assert case.data['src_messages'] == [str(first.id), str(second.id)]


def test_seed_uses_original_results_and_protects_hard_case(client, monkeypatch):
    monkeypatch.setattr(settings, "eval_rolling_cap_bi", 1)
    with db.SessionLocal() as s:
        evaluate.import_cases(s, "v1", [{"id": i, "kind": "确认答对", "branch": "有数", "question": i} for i in ("简单", "难题")])
        originals = {c.code: c for c in s.scalars(select(EvalCase).where(EvalCase.set_name == "v1"))}
        for c in originals.values():
            c.updated_at = NOW - timedelta(days=60)
        for i in range(3):
            run = EvalRun(set_name="v1", status="done", started_at=NOW - timedelta(days=i), total=2)
            s.add(run); s.flush()
            s.add_all([EvalResult(run_id=run.id, case_id=originals["简单"].id, passed=True),
                       EvalResult(run_id=run.id, case_id=originals["难题"].id, passed=False if i == 0 else True)])
        s.commit()
        result = eval_refresh.seed(s, ["v1"], NOW)
        rows = {c.code: c for c in s.scalars(select(EvalCase).where(EvalCase.set_name == "滚动"))}
        assert result['areas']['BI+知数']['长期全对'] == 1
        assert rows['简单'].retire_reason == "长期全对" and rows['难题'].active
        assert rows['难题'].source_ref == "v1/难题"


def test_trend_filters_partial_and_stopped_runs(client):
    with db.SessionLocal() as s:
        c = make_case(s, "A")
        for status, areas, total in (("done", None, 1), ("done", ["BI+知数"], 1),
                                     ("stopped", None, 10), ("stopped", None, 1), ("running", None, 1)):
            run = EvalRun(set_name="滚动", status=status, areas=areas, total=total, started_at=NOW)
            s.add(run); s.flush()
            s.add(EvalResult(run_id=run.id, case_id=c.id, passed=True))
        s.commit()
    data = client.get('/api/eval/trend', params={'set_name': '滚动'}).json()
    assert len(data) == 2 and all(r['done'] == 1 and r['passed'] == 1 for r in data)


def _judge_by_round(fake, monkeypatch, verdicts):
    """按「本轮」原话给出是不是提问的判断；没列的算提问，值为异常时抛出。"""
    original = fake.generate
    def generate(system, prompt, schema):
        if schema is eval_refresh.QuestionCheck:
            fake.generated.append((schema, prompt))
            verdict = verdicts.get(json.loads(prompt)["本轮"], "提问")
            if isinstance(verdict, Exception):
                raise verdict
            return schema(verdict=verdict, reason=f"判为{verdict}"), "fake"
        return original(system, prompt, schema)
    monkeypatch.setattr(fake, "generate", generate)


def test_closing_rounds_are_not_added(client, fake_redact, monkeypatch):
    """客户只是道谢、说好了（同事的回答其实是给更早的问题的），这种不能当题；判断失败留到下次。"""
    _judge_by_round(fake_redact, monkeypatch, {"谢谢老师": "收尾", "远程用完帮忙关下电脑": "对不上",
                                               "判断会失败": RuntimeError("模型超时")})
    with db.SessionLocal() as s:
        _, _, real = add_source(s, "怎么设置缓存？")
        _, _, thanks = add_source(s, "谢谢老师")
        _, _, chore = add_source(s, "远程用完帮忙关下电脑")
        _, _, flaky = add_source(s, "判断会失败")
        _, reopened, _ = add_source(s, "谢谢老师", candidate=False, auto_dismissed=True)
        s.commit()
        result = eval_refresh.refresh(s, NOW)
        assert [a['question'] for a in result['added']] == ["怎么设置缓存？", "谢谢老师"]
        assert result['not_question'] == 2 and result['skipped'] == 2 and result['pending'] == 1
        case = s.scalar(select(EvalCase).where(EvalCase.source_ref == f"cand:{real.id}"))
        assert case.kind == "工作台真实群" and case.data['question_check']['verdict'] == "提问"
        # 「AI 判无需回复、同事改回」那类题本来就是考要不要回，不查
        assert s.scalar(select(EvalCase).where(EvalCase.source_ref == f"sug:{reopened.id}")).kind == "是否需要回复"
        assert s.get(EvalIntake, f"cand:{thanks.id}").note.startswith("不是提问（收尾）")
        assert s.get(EvalIntake, f"cand:{chore.id}").note.startswith("不是提问（对不上）")
        assert s.get(EvalIntake, f"cand:{flaky.id}") is None


def test_recheck_retires_existing_closing_cases(client, fake_redact, monkeypatch):
    _judge_by_round(fake_redact, monkeypatch, {"谢谢老师": "收尾", "@某人 可以了": "对不上", "判断会失败": RuntimeError("超时")})
    with db.SessionLocal() as s:
        real = make_case(s, "RT-1", kind="工作台真实群", question="怎么设置缓存？", source="auto")
        thanks = make_case(s, "RT-2", kind="工作台真实群", question="谢谢老师", source="auto")
        done = make_case(s, "RT-3", kind="工作台真实群", question="@某人 可以了", source="auto", area="数据中台")
        old = make_case(s, "seed-1", kind="工作台真实群", question="@某人 可以了", source="seed",
                        data={"question_check": {"verdict": "提问"}})
        other = make_case(s, "need", kind="是否需要回复", question="谢谢老师", expect_reply=False)
        flaky = make_case(s, "RT-4", kind="工作台真实群", question="判断会失败", source="auto")
        s.commit()
        preview = eval_refresh.recheck(s, NOW, dry_run=True)
        assert [r['code'] for r in preview['retired']] == ["RT-2", "RT-3"] and preview['failed'] == 1
        assert thanks.active and not (thanks.data or {}).get("question_check")
        result = eval_refresh.recheck(s, NOW)
        assert result['checked'] == 3 and result['kept'] == 1 and result['failed'] == 1
        assert result['areas'] == {"BI+知数": 1, "数据中台": 1}
        assert not thanks.active and thanks.retire_reason == "收尾话"
        assert not done.active and done.retire_reason == "题答对不上"
        assert real.active and real.data['question_check']['verdict'] == "提问"
        assert old.active and other.active and flaky.active and not (flaky.data or {}).get("question_check")
        version = s.scalar(select(EvalSetVersion).where(EvalSetVersion.set_name == "滚动"))
        assert version.by == "清理不是提问的题" and version.retired == 2 and thanks.retired_version == version.version
        # 查过的不再查，只补查上次失败的
        again = eval_refresh.recheck(s, NOW)
        assert again['checked'] == 0 and again['failed'] == 1 and again['version'] == version.version


def test_monday_before_refresh_waits_and_dry_run_rolls_back(client, fake_redact, monkeypatch):
    monkeypatch.setattr(evaluate, "submit", lambda *args: None)
    monkeypatch.setattr(settings, "eval_rolling_enabled", True)
    monkeypatch.setattr(settings, "eval_weekly_enabled", True)
    monkeypatch.setattr(settings, "eval_weekly_hour", 1)
    with db.SessionLocal() as s:
        make_case(s, "A")
        add_source(s, "尚未录入的问题")
        s.commit()
        result = eval_refresh.refresh(s, NOW, dry_run=True)
        assert len(result['added']) == 1
        assert s.scalar(select(EvalIntake.source_ref)) is None and s.get(SyncCursor, "eval_refresh") is None
    _eval_schedule_once(NOW.replace(hour=1))
    with db.SessionLocal() as s:
        assert s.scalar(select(EvalRun.id)) is None
        assert s.get(SyncCursor, "eval_refresh") is None


def test_import_reviewing_cases_counts_only_when_usable(client):
    records = [{"id": "R", "kind": "确认答对", "question": "需要复核的问题", "status": "待复核"}]
    def upload(rows):
        return client.post('/api/eval/sets/review/import', files={'file': ('x.json', json.dumps(rows).encode())})
    assert upload(records).status_code == 200
    assert client.get('/api/eval/sets/review/versions').json() == []  # 待复核的题不参与评测，不算新增
    assert upload([dict(records[0], status="可用")]).status_code == 200
    version = client.get('/api/eval/sets/review/versions').json()[0]
    assert version['version'] == 1 and version['added'] == 1 and version['total'] == 1


def test_seed_copies_are_not_protected_as_new(client, monkeypatch):
    """初始化时原题刚导入没几天（added_at 用原题的 updated_at），也要按原题历史修剪，不能整块当新题保护。"""
    monkeypatch.setattr(settings, "eval_rolling_cap_bi", 1)
    with db.SessionLocal() as s:
        evaluate.import_cases(s, "v1", [{"id": i, "kind": "确认答对", "branch": "有数", "question": i} for i in ("甲", "乙")])
        originals = {c.code: c for c in s.scalars(select(EvalCase).where(EvalCase.set_name == "v1"))}
        for c in originals.values():
            c.updated_at = NOW - timedelta(days=2)
        s.commit()
        result = eval_refresh.seed(s, ["v1"], NOW)
        assert result['areas']['BI+知数']['留下'] == 1 and result['areas']['BI+知数']['超出上限'] == 1
        assert "暂超上限" not in result['note']
