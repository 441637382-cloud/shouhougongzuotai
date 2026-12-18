import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import Column, ForeignKey, Integer, Table, Uuid, event, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import db
from app.ai import evaluate, similar
from app.config import settings
from app.ep import queue
from app.models import AlertEvent, Channel, Conversation, EpJob, ModelPrice, PopoFeedback, PopoGroup, QaEntry, Staff, Team, TokenUsage
from app.renewals.models import RenewalItem


def test_vector_cache_tracks_changes_and_matches_cosine(client):
    with db.SessionLocal() as session:
        entries = [QaEntry(source='reply', question=str(i), answer='a', model=settings.embedding_model,
                           message_id=uuid.uuid4(), branch=('知数' if i == 1 else None),
                           embedding=[float(i + 1), float(4 - i), 0.0]) for i in range(3)]
        session.add_all(entries)
        session.add(QaEntry(source='reply', question='no vector', answer='a', model=settings.embedding_model, embedding=None))
        session.commit()
        q = [0.8, 0.2, 0.0]
        expected = sorted(entries, key=lambda e: -similar._cosine(q, e.embedding))
        found = similar._nearest(session, q, 'reply', set(), 10, -1)
        assert [e.id for e, _ in found] == [e.id for e in expected]
        found = similar._nearest(session, q, 'reply', {expected[0].message_id}, 2, -1, branches={'知数'})
        assert [e.id for e, _ in found] == [e.id for e in expected[1:]]
        added = QaEntry(source='reply', question='new', answer='a', model=settings.embedding_model, embedding=q)
        session.add(added)
        session.commit()
        statements = []
        def record(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement.lower())
        event.listen(db.engine, 'before_cursor_execute', record)
        try:
            assert similar._nearest(session, q, 'reply', set(), 1, -1)[0][0].id == added.id
        finally:
            event.remove(db.engine, 'before_cursor_execute', record)
        vector_reads = [sql for sql in statements if 'qa_entries.embedding' in sql.split('from qa_entries')[0]]
        assert vector_reads and all('qa_entries.id =' in sql or 'qa_entries.id in' in sql for sql in vector_reads)
        added.embedding = [0.0, 1.0, 0.0]
        session.commit()
        assert similar._nearest(session, q, 'reply', set(), 1, -1)[0][0].id != added.id
        session.delete(added)
        session.commit()
        assert added.id not in [e.id for e, _ in similar._nearest(session, q, 'reply', set(), 10, -1)]


def test_migration_rejects_same_database_even_with_different_users():
    from app.migrate_db import migrate
    with pytest.raises(ValueError, match='Source and target'):
        migrate('mysql+pymysql://alice@localhost:3307/wb', 'mysql+pymysql://bob@127.0.0.1:3307/WB', truncate=True)


def test_vector_cache_invalidated_when_table_is_rebuilt():
    engine = db.make_engine('sqlite+pysqlite:///:memory:')
    db.Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(QaEntry(source='reply', question='old', answer='a', model=settings.embedding_model,
                            embedding=[1.0, 0.0]))
        session.commit()
        assert len(similar._nearest(session, [1.0, 0.0], 'reply', set(), 1, -1)) == 1
    QaEntry.__table__.drop(engine)
    db.Base.metadata.create_all(engine)
    with Session(engine) as session:
        assert similar._nearest(session, [1.0, 0.0], 'reply', set(), 1, -1) == []
    engine.dispose()


mysql = pytest.mark.skipif(not os.environ.get('TEST_DATABASE_URL', '').startswith('mysql'), reason='需要 TEST_DATABASE_URL 指向 MySQL 8.0 测试库')


@mysql
def test_mysql_session_settings(client):
    with db.engine.connect() as conn:
        row = conn.execute(text('SELECT @@session.time_zone, @@session.sql_mode, @@session.innodb_lock_wait_timeout, @@session.transaction_isolation, @@character_set_connection')).one()
        assert row[0] == '+00:00' and 'STRICT_TRANS_TABLES' in row[1]
        assert row[2] == settings.db_lock_wait_seconds and row[3] == 'READ-COMMITTED' and row[4] == 'utf8mb4'
        assert 'index_merge_intersection=off' in conn.execute(text('SELECT @@session.optimizer_switch')).scalar()


@mysql
def test_mysql_old_nullable_column_preserves_foreign_key(client, monkeypatch):
    name = 'zz_nullable_probe_test'
    probe = Table(name, db.Base.metadata, Column('id', Integer, primary_key=True),
                  Column('suggestion_id', Uuid, ForeignKey('suggestions.id', ondelete='CASCADE'), nullable=False))
    try:
        probe.create(db.engine)
        monkeypatch.setattr(db, '_DROP_NOT_NULL', {name: ['suggestion_id']})
        db._add_missing_columns()
        inspector = inspect(db.engine)
        assert next(c['nullable'] for c in inspector.get_columns(name) if c['name'] == 'suggestion_id')
        fks = inspector.get_foreign_keys(name)
        assert len(fks) == 1 and fks[0]['referred_table'] == 'suggestions'
        assert fks[0].get('options', {}).get('ondelete') == 'CASCADE'
    finally:
        probe.drop(db.engine, checkfirst=True)
        db.Base.metadata.remove(probe)


@mysql
def test_mysql_time_text_and_open_conversation(client):
    beijing = timezone(timedelta(hours=8))
    instant = datetime(2026, 12, 7, 12, 34, 56, 123456, tzinfo=beijing)
    with db.SessionLocal() as session:
        event = AlertEvent(kind='test', title='big', body='中' * 70000, created_at=instant)
        first = Conversation(channel=Channel.WECOM, group_id='concurrent-test', ended_at=instant)
        session.add_all([event, first])
        session.commit()
        event_id = event.id
        session.add(Conversation(channel=Channel.WECOM, group_id='concurrent-test'))
        session.commit()
        session.add(Conversation(channel=Channel.WECOM, group_id='concurrent-test'))
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()
        session.expire_all()
        read = session.get(AlertEvent, event_id)
        assert read.created_at == instant.astimezone(timezone.utc)
        assert read.created_at.microsecond == 123456 and len(read.body) == 70000


@mysql
def test_mysql_two_concurrent_conversations(client):
    barrier = threading.Barrier(2)
    def create(_):
        with db.SessionLocal() as session:
            session.add(Conversation(channel=Channel.WECOM, group_id='race-test'))
            barrier.wait(timeout=10)
            try:
                session.commit()
                return True
            except IntegrityError:
                session.rollback()
                return False
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(create, (0, 1))) == [False, True]


@mysql
def test_mysql_eval_set_lock_follows_transaction(client):
    first_has_lock = threading.Event()
    second_attempted = threading.Event()
    second_has_lock = threading.Event()
    release_first = threading.Event()

    def first():
        with db.SessionLocal() as session:
            evaluate.lock_set(session, 'serial-test')
            first_has_lock.set()
            assert release_first.wait(5)
            session.commit()

    def second():
        assert first_has_lock.wait(5)
        with db.SessionLocal() as session:
            second_attempted.set()
            evaluate.lock_set(session, 'serial-test')
            second_has_lock.set()
            session.rollback()

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.submit(first), pool.submit(second)
        try:
            assert second_attempted.wait(5)
            assert not second_has_lock.wait(0.2)
        finally:
            release_first.set()
        a.result(timeout=5)
        b.result(timeout=5)
    assert second_has_lock.is_set()


@mysql
def test_mysql_concurrent_ep_claims(client):
    with db.SessionLocal() as session:
        session.add_all([EpJob(method='GET', path='/a'), EpJob(method='GET', path='/b')])
        session.commit()
    barrier = threading.Barrier(2)
    def claim(agent):
        with db.SessionLocal() as session:
            barrier.wait(timeout=10)
            job = queue.claim(session, agent)
            return job.id if job else None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(claim, ('a', 'b')))
    assert None not in results and len(set(results)) == 2


@mysql
def test_mysql_sqlite_migration_round_trip(client, tmp_path):
    from app.migrate_db import migrate
    source = f'sqlite+pysqlite:///{tmp_path / "source.db"}'
    result = f'sqlite+pysqlite:///{tmp_path / "result.db"}'
    engine = db.make_engine(source)
    db.Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(AlertEvent(id=42, kind='test', title='copy', body='long ' * 20000,
                               created_at=datetime(2026, 1, 1, 1, 2, 3, 123456, tzinfo=timezone.utc),
                               keys=['b', 'a'], receivers=['x']))
        session.add(QaEntry(id=uuid.uuid4(), source='reply', question='q', answer='a',
                            model=settings.embedding_model, embedding=[0.1] * 1024))
        session.add(ModelPrice(model='precise', input_price=12345.678901, output_price=12.345678))
        session.add_all([ModelPrice(model=name) for name in ('A', 'a', '中', 'À')])
        session.add_all([PopoFeedback(id=42, msg_id='copy', event_type='test'),
                         RenewalItem(id=42, customer='copy'),
                         TokenUsage(id=42, purpose='test', model='test')])
        team = Team(name='copy team')
        session.add(team)
        session.flush()
        staff = Staff(name='copy staff', username='copy', password_hash='test', team_id=team.id)
        session.add(staff)
        session.flush()
        team.lead_id = staff.id
        session.commit()
    engine.dispose()
    mysql_url = os.environ['TEST_DATABASE_URL']
    from tests.conftest import _check_test_database_url
    _check_test_database_url(mysql_url)  # 下面会清空目标库：先确认是专门的测试库
    assert migrate(source, mysql_url, truncate=True)
    with pytest.raises(ValueError, match='Target tables are not empty'):
        migrate(source, mysql_url)
    assert migrate(mysql_url, result)
    result_engine = db.make_engine(result)
    with Session(result_engine) as session:
        session.get(AlertEvent, 42).body = 'changed after copy'
        session.commit()
    result_engine.dispose()
    assert not migrate(mysql_url, result, verify_only=True)
    with db.SessionLocal() as session:
        records = [AlertEvent(kind='test', title='next'),
                   PopoFeedback(msg_id='next', event_type='test'),
                   RenewalItem(customer='next'), TokenUsage(purpose='test', model='test')]
        session.add_all(records)
        session.commit()
        assert [record.id for record in records] == [43, 43, 43, 43]


@mysql
def test_mysql_popo_group_created_and_persisted(client):
    assert inspect(db.engine).has_table('popo_groups')
    with db.SessionLocal() as session:
        group = PopoGroup(group_id='123')
        session.add(group)
        session.commit()
        assert session.get(PopoGroup, '123').receiving is True
        assert group.first_seen_at and group.last_event_at
