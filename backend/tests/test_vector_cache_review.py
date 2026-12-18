import os
import sys
import uuid

import numpy as np
import pytest
from sqlalchemy import event, inspect, select, text, update
from sqlalchemy.orm import Session

from app import db
from app.ai import similar
from app.config import settings
from app.models import EvalCase, QaEntry


@pytest.fixture
def vector_engine(tmp_path):
    engine = db.make_engine(f'sqlite+pysqlite:///{tmp_path / "vector.db"}')
    db.Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


def check_external_changes(engine, monkeypatch):
    monkeypatch.setattr(settings, 'vector_cache_max_age_seconds', 300)
    model = settings.embedding_model
    with Session(engine, expire_on_commit=False) as session:
        old = QaEntry(source='external', question='old', answer='a', model=model, embedding=[0.8, 0.6])
        case = EvalCase(set_name='external', code='old', kind='确认答对', area='通用', question='old',
                        embedding=[0.8, 0.6], embedding_model=model)
        session.add_all([old, case])
        session.commit()
        assert similar._nearest(session, [1, 0], 'external', set(), 1, -1)[0][0].id == old.id
        assert len(similar.cached_eval_vectors(session, 'external')[0]) == 1
        new_id, case_id = uuid.uuid4(), uuid.uuid4()
        with engine.begin() as other:
            other.execute(QaEntry.__table__.insert().values(id=new_id, source='external', question='new',
                          answer='a', model=model, embedding=[1.0, 0.0]))
            other.execute(EvalCase.__table__.insert().values(id=case_id, set_name='external', code='new',
                          kind='确认答对', area='通用', question='new', embedding=[1.0, 0.0], embedding_model=model))
        assert similar._nearest(session, [1, 0], 'external', set(), 1, -1)[0][0].id == new_id
        assert case_id in similar.cached_eval_vectors(session, 'external')[0]
        # Keep the timestamps unchanged: only the cache lifetime can reveal these raw updates.
        with engine.begin() as other:
            other.execute(update(QaEntry.__table__).where(QaEntry.id == new_id).values(embedding=[0.0, 1.0]))
            old_updated_at = other.scalar(select(EvalCase.updated_at).where(EvalCase.id == case_id))
            other.execute(update(EvalCase.__table__).where(EvalCase.id == case_id)
                          .values(embedding=[0.0, 1.0], updated_at=old_updated_at))
        monkeypatch.setattr(settings, 'vector_cache_max_age_seconds', 0)
        assert similar._nearest(session, [1, 0], 'external', set(), 1, -1)[0][0].id == old.id
        ids, matrix = similar.cached_eval_vectors(session, 'external')
        assert np.allclose(matrix[ids.index(case_id)], [0.0, 1.0])


def test_external_insert_and_timeout_refresh_sqlite(vector_engine, monkeypatch):
    check_external_changes(vector_engine, monkeypatch)


@pytest.mark.skipif(not os.environ.get('TEST_DATABASE_URL', '').startswith('mysql'), reason='需要 MySQL 8.0 测试库')
def test_external_insert_and_timeout_refresh_mysql(client, monkeypatch):
    check_external_changes(db.engine, monkeypatch)
    assert 'vector_cache_revision' not in inspect(db.engine).get_table_names()
    assert any(column['name'] == 'embedding_present' and column.get('computed')
               for column in inspect(db.engine).get_columns('qa_entries'))
    with db.engine.connect() as conn:
        assert conn.scalar(text("SELECT COUNT(*) FROM information_schema.TRIGGERS "
                                "WHERE TRIGGER_SCHEMA=DATABASE()")) == 0


def test_uncommitted_vectors_are_private_and_rollback_keeps_shared_cache(vector_engine):
    with Session(vector_engine, expire_on_commit=False) as writer:
        a = QaEntry(source='transaction', question='a', answer='a', model=settings.embedding_model, embedding=[1, 0])
        b = QaEntry(source='transaction', question='b', answer='a', model=settings.embedding_model, embedding=[0.8, 0.6])
        writer.add_all([a, b])
        writer.commit()
        assert similar._nearest(writer, [1, 0], 'transaction', set(), 1, -1)[0][0].id == a.id
        key = ('qa', 'transaction', settings.embedding_model)
        cached_before = similar._vector_cache[vector_engine][key]
        a.embedding = [0, 1]
        writer.flush()
        assert similar._nearest(writer, [1, 0], 'transaction', set(), 1, -1)[0][0].id == b.id
        with Session(vector_engine) as reader:
            assert similar._nearest(reader, [1, 0], 'transaction', set(), 1, -1)[0][0].id == a.id
        writer.rollback()
        assert similar._vector_cache[vector_engine][key] is cached_before
        assert similar._nearest(writer, [1, 0], 'transaction', set(), 1, -1)[0][0].id == a.id


def test_orm_commit_invalidates_cached_branch_and_bulk_update(vector_engine):
    with Session(vector_engine, expire_on_commit=False) as session:
        a = QaEntry(source='branch', question='a', answer='a', model=settings.embedding_model, embedding=[1, 0])
        b = QaEntry(source='branch', question='b', answer='a', model=settings.embedding_model, embedding=[0.8, 0.6])
        session.add_all([a, b])
        session.commit()
        assert similar._nearest(session, [1, 0], 'branch', set(), 1, -1, branches={'有数'})[0][0].id == a.id
        a.branch = '数据中台'
        session.commit()
        assert similar._nearest(session, [1, 0], 'branch', set(), 1, -1, branches={'有数'})[0][0].id == b.id
        session.execute(update(QaEntry).where(QaEntry.id == a.id).values(branch=None))
        session.commit()
        assert similar._nearest(session, [1, 0], 'branch', set(), 1, -1, branches={'有数'})[0][0].id == a.id
        a_id, b_id = a.id, b.id
    # 批量写入是新 Session 的第一条语句时，事件发生在 SQLAlchemy 自动开启事务之前。
    with Session(vector_engine) as writer:
        assert writer.get_transaction() is None
        writer.execute(update(QaEntry).where(QaEntry.id == a_id).values(branch='数据中台'))
        writer.commit()
    with Session(vector_engine) as reader:
        assert similar._nearest(reader, [1, 0], 'branch', set(), 1, -1, branches={'有数'})[0][0].id == b_id


def test_nested_rollback_keeps_shared_cache(vector_engine):
    with Session(vector_engine, expire_on_commit=False) as session:
        entry = QaEntry(source='nested', question='a', answer='a', model=settings.embedding_model, embedding=[1, 0])
        session.add(entry)
        session.commit()
        similar._nearest(session, [1, 0], 'nested', set(), 1, -1)
        key = ('qa', 'nested', settings.embedding_model)
        cached_before = similar._vector_cache[vector_engine][key]
        with session.begin_nested() as nested:
            entry.embedding = [0, 1]
            session.flush()
            nested.rollback()
        session.commit()
        assert similar._vector_cache[vector_engine][key] is cached_before
        assert similar._nearest(session, [1, 0], 'nested', set(), 1, -1)[0][1] > 0.99


def test_migration_prints_redacted_urls_and_full_error(monkeypatch, capsys):
    from app import migrate_db
    source = 'mysql+pymysql://alice:src%3Apass%40word@127.0.0.1:3307/wb'
    target = 'mysql+pymysql://bob:target%2B%24pass@127.0.0.1:3307/other?password=query%40secret'
    def fail(*args):
        raise RuntimeError(f'detailed database failure: {source} / src:pass@word / {target} / target+$pass / query@secret')
    monkeypatch.setattr(migrate_db, 'migrate', fail)
    monkeypatch.setattr(sys, 'argv', ['migrate_db', '--source', source, '--target', target])
    assert migrate_db.main() == 1
    output = capsys.readouterr().out
    for secret in ('src%3Apass%40word', 'src:pass@word', 'target%2B%24pass', 'target+$pass', 'query%40secret', 'query@secret'):
        assert secret not in output
    assert 'detailed database failure:' in output and 'RuntimeError' in output
    assert 'alice:***@127.0.0.1:3307/wb' in output and 'bob:***@127.0.0.1:3307/other' in output


def test_migration_real_refusal_redacts_passwords(monkeypatch, capsys):
    from app import migrate_db
    source = 'mysql+pymysql://alice:first%40secret@127.0.0.1:3307/wb'
    target = 'mysql+pymysql://bob:second%3Asecret@localhost:3307/WB'
    monkeypatch.setattr(sys, 'argv', ['migrate_db', '--source', source, '--target', target, '--truncate'])
    assert migrate_db.main() == 1
    output = capsys.readouterr().out
    assert 'Source and target must differ' in output
    assert all(secret not in output for secret in ('first%40secret', 'first@secret', 'second%3Asecret', 'second:secret'))


def test_migration_invalid_url_still_redacts_password(monkeypatch, capsys):
    from app import migrate_db
    source = 'mysql+pymysql://alice:bad%40secret@[::1/wb'
    target = 'sqlite+pysqlite:///:memory:'
    def fail(*args):
        raise ValueError(f'invalid address {source}; decoded bad@secret')
    monkeypatch.setattr(migrate_db, 'migrate', fail)
    monkeypatch.setattr(sys, 'argv', ['migrate_db', '--source', source, '--target', target])
    assert migrate_db.main() == 1
    output = capsys.readouterr().out
    assert 'invalid address' in output
    assert 'bad%40secret' not in output and 'bad@secret' not in output


def test_unsafe_test_database_rejected_before_engine(monkeypatch):
    from tests import conftest
    monkeypatch.setattr(conftest, '_TEST_ENGINE', None)
    monkeypatch.setenv('TEST_DATABASE_URL', 'mysql+pymysql://user@192.0.2.12:3306/production')
    called = []
    monkeypatch.setattr(db, 'make_engine', lambda *args, **kwargs: called.append(True))
    with pytest.raises(ValueError, match='拒绝清空'):
        conftest._test_engine()
    assert not called
    # 本机地址也可能是端口转发过来的正式库：库名不带 test 一律拒绝
    for url in ('mysql+pymysql://user@127.0.0.1:3307/wb', 'mysql+pymysql://user@localhost/shouhou_workbench',
                'mysql+pymysql://user@[::1]/wb'):
        with pytest.raises(ValueError, match='拒绝清空'):
            conftest._check_test_database_url(url)
    for url in ('mysql+pymysql://user@127.0.0.1:3307/wb_test', 'mysql+pymysql://user@192.0.2.12/support_TEST'):
        conftest._check_test_database_url(url)


def test_structured_index_sql_matches_postgresql_baseline():
    expected = [
        'CREATE INDEX IF NOT EXISTS ix_messages_received_at ON messages (received_at)',
        'CREATE INDEX IF NOT EXISTS ix_suggestions_reply_kind ON suggestions (reply_kind)',
        'CREATE INDEX IF NOT EXISTS ix_suggestions_updated_at ON suggestions (updated_at)',
        'CREATE INDEX IF NOT EXISTS ix_suggestions_created_at ON suggestions (created_at)',
        'CREATE INDEX IF NOT EXISTS ix_suggestions_duty_at ON suggestions (duty_at)',
        'CREATE INDEX IF NOT EXISTS ix_tickets_updated_at ON tickets (updated_at)',
        'CREATE INDEX IF NOT EXISTS ix_messages_group_sender ON messages (channel, group_id, sender_id, sent_at)',
        'CREATE INDEX IF NOT EXISTS ix_messages_group_sent ON messages (channel, group_id, sent_at)',
        'CREATE INDEX IF NOT EXISTS ix_send_tasks_agent_status ON send_tasks (agent_id, status)',
    ]
    assert [db._index_ddl(*index) for index in db._INDEXES] == expected


def test_create_all_has_no_vector_revision_or_triggers(vector_engine):
    assert 'vector_cache_revision' not in inspect(vector_engine).get_table_names()
    with vector_engine.connect() as conn:
        assert conn.scalar(text("SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND name LIKE 'vector_revision_%'")) == 0
