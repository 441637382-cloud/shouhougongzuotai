"""断网合成样例：不经过模型、审核、发送或外部客户接口。"""
import logging
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import IntegrityError

from app import db, send_queue
from app.ai import reflow
from app.models import (CandidateStatus, Channel, KnowledgeCandidate as K, Message,
                        SendStatus, SendTask, Suggestion, SuggestionStatus)

real_judge = reflow.judge


def candidate(sid):
    return K(suggestion_id=sid, author="模拟人员", customer_question="模拟问题",
             customer_reply="模拟答复", ai_suggestion="模拟原建议", status=CandidateStatus.NOT_GENERAL)


@pytest.fixture
def example(client, monkeypatch):
    with db.SessionLocal() as s:
        now = datetime.now(timezone.utc)
        msg = Message(channel=Channel.WECOM, group_id="fixture", external_id="fixture",
                      sender_id="sample", content="模拟问题", sent_at=now)
        s.add(msg)
        s.flush()
        sug = Suggestion(message_id=msg.id, status=SuggestionStatus.EDITED, reply_kind="answer",
                         handled_by="模拟人员", handled_at=now, sent_at=now, delivery="agent",
                         send_status=SendStatus.SENT, final_content="模拟答复", content="模拟原建议")
        s.add(sug)
        s.commit()
        sid = sug.id
    audits = []
    monkeypatch.setattr(reflow.similar, "index_reply", lambda *_: None)
    monkeypatch.setattr(reflow.auto_review, "check_corrections", lambda *_: [])
    monkeypatch.setattr(reflow.auto_review, "after_judge", lambda _, row: audits.append(row.id))

    def judge(session, suggestion):
        row = candidate(suggestion.id)
        session.add(row)
        return row

    monkeypatch.setattr(reflow, "judge", judge)
    return sid, audits


def test_normal_replay(example):
    sid, audits = example
    reflow.after_reply(sid)
    reflow.after_reply(sid)
    with db.SessionLocal() as s:
        assert audits == [s.scalars(select(K)).one().id]


@pytest.mark.parametrize("case", ["same", "reply", "owner", "question", "current", "ticket", "legacy",
                                  "missing", "other_key", "other_code", "other_sql", "other_id", "time", "covers"])
def test_rollback_and_verify(example, monkeypatch, caplog, case):
    sid, audits = example
    judge = reflow.judge
    winner = uuid.uuid4()
    rolled_back = []

    def competing(session, sug):
        row = judge(session, sug)
        sug.same_meaning = True
        rollback = session.rollback

        def fail():
            session.flush()
            key = "PRIMARY" if case == "other_key" else "knowledge_candidates.suggestion_id"
            code = 1048 if case == "other_code" else 1062
            value = uuid.uuid4().hex if case == "other_id" else sid.hex
            statement = "INSERT INTO knowledge_candidates (id)" if case != "other_sql" else "UPDATE suggestions"
            raise IntegrityError(statement, {"content": "不应输出"}, Exception(
                code, f"Duplicate entry '{value}' for key '{key}'"))

        def undo():
            rollback()
            if rolled_back:
                return
            rolled_back.append(True)
            with db.SessionLocal() as other:
                assert other.scalar(select(K)) is None
                current = other.get(Suggestion, sid)
                assert current.same_meaning is None
                if case == "missing":
                    return
                existing = candidate(sid)
                existing.id = winner
                if case == "reply":
                    existing.customer_reply += " "
                if case == "owner":
                    existing.author = "另一位"
                if case == "question":
                    existing.customer_question += "补充"
                if case == "current":
                    current.final_content = "新答复"
                if case == "time":
                    current.handled_at = None
                if case == "covers":
                    current.covers = [str(uuid.uuid4())]
                if case == "ticket":
                    existing.ticket_id = uuid.uuid4()
                if case == "legacy":
                    existing.legacy_card = {"legacy": True}
                other.add(existing)
                other.commit()

        monkeypatch.setattr(session, "commit", fail)
        monkeypatch.setattr(session, "rollback", undo)
        return row

    monkeypatch.setattr(reflow, "judge", competing)
    with caplog.at_level(logging.WARNING, logger=reflow.__name__):
        reflow.after_reply(sid)
    assert rolled_back and not audits
    assert ("历史版次无法确认" in caplog.text) == (case == "same")
    assert ("IntegrityError" in caplog.text) == (case != "same")
    assert "不应输出" not in caplog.text
    with db.SessionLocal() as s:
        assert s.scalars(select(K.id)).all() == ([] if case == "missing" else [winner])
        assert s.get(Suggestion, sid).send_status == SendStatus.SENT


def test_mysql_competing_inserts(example, monkeypatch, caplog):
    if db.engine.dialect.name != "mysql":
        pytest.skip("需要隔离 MySQL")
    sid, audits = example
    barrier = threading.Barrier(2)
    judge = reflow.judge

    def together(session, sug):
        row = judge(session, sug)
        barrier.wait(timeout=10)
        return row

    monkeypatch.setattr(reflow, "judge", together)
    inserts = []

    def trace(conn, cursor, sql, *args):
        if sql.startswith("INSERT INTO knowledge_candidates "):
            inserts.append(1)

    event.listen(db.engine, "before_cursor_execute", trace)
    try:
        with caplog.at_level(logging.WARNING, logger=reflow.__name__), ThreadPoolExecutor(2) as pool:
            list(pool.map(reflow.after_reply, [sid, sid]))
    finally:
        event.remove(db.engine, "before_cursor_execute", trace)
    assert len(inserts) == 1 and "历史版次无法确认" in caplog.text
    with db.SessionLocal() as s:
        assert audits == [s.scalars(select(K)).one().id]
    assert not [r for r in caplog.records if r.name == reflow.__name__ and r.levelno >= logging.ERROR]


@pytest.mark.parametrize("old_first", [True, False])
@pytest.mark.parametrize("fields", [("handled_at",), ("sent_at",), ("handled_at", "sent_at")])
def test_stale_writer_never_commits(example, monkeypatch, caplog, old_first, fields):
    if db.engine.dialect.name != "mysql":
        pytest.skip("独立连接复现 MySQL 可重复读")
    sid, audits = example

    class Stub:
        def generate(self, *args):
            return reflow.Judgement(general=True, answer="模拟", reason="模拟"), "mock"

    monkeypatch.setattr(reflow, "get_provider", Stub)
    with db.SessionLocal(autoflush=False) as early, db.SessionLocal(autoflush=False) as late:
        old = early.get(Suggestion, sid)
        first = real_judge(early, old)
        with db.SessionLocal() as third:
            current = third.get(Suggestion, sid)
            for field in fields:
                setattr(current, field, getattr(current, field) + timedelta(microseconds=1))
            third.commit()
        new = late.get(Suggestion, sid)
        second = real_judge(late, new)
        assert (first.author, first.customer_reply) == (second.author, second.customer_reply)
        order = [(early, old, first, False), (late, new, second, True)]
        if not old_first:
            order.reverse()
        for session, suggestion, cand, expected in order:
            assert reflow._commit_candidate(session, suggestion, cand) is expected
            if not expected:
                assert not session.in_transaction()
        assert "提交前来源或版次变化" in caplog.text and "历史版次无法确认" not in caplog.text
    with db.SessionLocal() as check:
        assert check.scalars(select(K.id)).one() == second.id
        assert check.scalar(select(SendTask)) is None and not audits


def test_unverified_existing_winner_warns_and_preserves_approval(example, caplog):
    if db.engine.dialect.name != "mysql":
        pytest.skip("独立连接复现真实唯一键冲突")
    sid, audits = example
    with db.SessionLocal(autoflush=False) as late, db.SessionLocal(autoflush=False) as early:
        winner = candidate(sid)
        winner.status = CandidateStatus.APPROVED
        winner.answer, winner.reviewer = "人工内容", "模拟审核"
        with db.SessionLocal() as third:
            current = third.get(Suggestion, sid)
            current.handled_at += timedelta(seconds=1)
            current.sent_at += timedelta(seconds=1)
            third.commit()
        newer = late.get(Suggestion, sid)
        pending = candidate(sid)
        late.add(pending)
        # 模拟不经过新守卫的旧写入端。不能从当前建议反推既有候选的历史版次。
        early.add(winner)
        early.commit()
        assert reflow._commit_candidate(late, newer, pending) is False
        assert "历史版次无法确认" in caplog.text
    with db.SessionLocal() as check:
        saved = check.scalars(select(K)).one()
        assert (saved.id, saved.status, saved.answer, saved.reviewer) == (
            winner.id, CandidateStatus.APPROVED, "人工内容", "模拟审核")
        assert check.scalar(select(SendTask)) is None and not audits


@pytest.mark.parametrize("first", ["recall", "reflow"])
def test_replacement_vs_recall(example, monkeypatch, first):
    if db.engine.dialect.name != "mysql":
        pytest.skip("需要隔离 MySQL 行锁")
    sid, audits = example
    with db.SessionLocal() as s:
        prior = candidate(sid)
        prior.customer_reply = "模拟旧回复"
        task = SendTask(suggestion_id=sid, channel=Channel.WECOM, group_id="fixture", group_name="demo",
                        content="模拟", agent_id="mock", status=SendStatus.SENT, recall_status="recalling")
        s.add_all([prior, task])
        s.commit()
        tid = task.id
    locked, attempted = threading.Event(), threading.Event()
    ready = threading.Event()
    order = []

    class Stub:
        def generate(self, *args):
            assert not order
            return reflow.Judgement(general=True, answer="模拟", reason="模拟"), "mock"

    monkeypatch.setattr(reflow, "get_provider", Stub)

    def observe(session, side):
        conn = session.connection()
        conn.exec_driver_sql("SET SESSION innodb_lock_wait_timeout=5")

        @event.listens_for(conn, "before_cursor_execute")
        def before(conn, cursor, sql, *args):
            if side == "reflow" and "FOR UPDATE" in sql:
                order.append("suggestion" if "FROM suggestions" in sql else "candidate")
            if side != first and "FROM suggestions" in sql and "FOR UPDATE" in sql:
                attempted.set()

        @event.listens_for(conn, "after_cursor_execute")
        def after(conn, cursor, sql, *args):
            if side == first and "FROM suggestions" in sql and "FOR UPDATE" in sql:
                locked.set()
                assert attempted.wait(8)

    def replace():
        with db.SessionLocal(autoflush=False) as s:
            observe(s, "reflow")
            obj = s.get(Suggestion, sid)
            draft = real_judge(s, obj)
            assert not order
            ready.set()
            if first == "recall":
                assert locked.wait(8)
            return reflow._commit_candidate(s, obj, draft)

    def recall():
        assert ready.wait(8)
        if first == "reflow":
            assert locked.wait(8)
        with db.SessionLocal(autoflush=False) as s:
            observe(s, "recall")
            assert send_queue.report_recall(s, tid, "mock", True, None).recall_status == "recalled"

    with ThreadPoolExecutor(2) as pool:
        writer, receiver = pool.submit(replace), pool.submit(recall)
        receiver.result(timeout=20)
        assert writer.result(timeout=20) is (first == "reflow")
    assert order == (["suggestion", "candidate"] if first == "reflow" else ["suggestion"])
    with db.SessionLocal() as s:
        assert s.get(Suggestion, sid).status == SuggestionStatus.READY
        assert s.get(SendTask, tid).recall_status == "recalled"
        assert s.scalar(select(K)) is None and not audits


@pytest.mark.parametrize("approved", [True, False])
def test_replace_only_unchanged_unreviewed(example, approved):
    sid, audits = example
    with db.SessionLocal() as s:
        prior = candidate(sid)
        prior.customer_reply = "旧回复"
        if approved:
            prior.status, prior.reviewer = CandidateStatus.APPROVED, "模拟审核"
        s.add(prior)
        s.commit()
        original_id = prior.id
    reflow.after_reply(sid)
    with db.SessionLocal() as s:
        current = s.scalars(select(K)).one()
        if approved:
            assert current.id == original_id and not audits
        else:
            assert current.id != original_id and audits == [current.id]
