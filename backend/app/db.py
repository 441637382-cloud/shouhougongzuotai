import logging
from collections.abc import Iterator

from datetime import timezone

from sqlalchemy import DateTime, Uuid, bindparam, column, create_engine, event, inspect, select, text
from sqlalchemy.dialects.mysql import DATETIME
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.types import Float, Text, TypeDecorator
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import settings

# 连接池默认只有 5+10=15 个连接，比 FastAPI 处理同步请求的线程（40 个）还少：连接被占满时，
# 拿着连接的请求在等线程、占着线程的请求在等连接，后台整个卡死（12-03 18:13 白屏 10 分钟）。
class UTCDateTime(TypeDecorator):
    impl = DateTime
    cache_ok = True

    def load_dialect_impl(self, dialect):
        return dialect.type_descriptor(DATETIME(fsp=6) if dialect.name == "mysql" else DateTime(timezone=True))

    def process_bind_param(self, value, dialect):
        if value is not None and dialect.name == "mysql":
            return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value
        return value

    def process_result_value(self, value, dialect):
        if value is not None and dialect.name == "mysql":
            return value.replace(tzinfo=timezone.utc)
        return value


@compiles(Text, "mysql")
def _mysql_text(element, compiler, **kw):
    return "LONGTEXT"


@compiles(Float, "mysql")
def _mysql_float(element, compiler, **kw):
    # PostgreSQL 的无精度 FLOAT 是双精度；保留迁库前的数值精度。
    return "DOUBLE"


def make_engine(url, **kwargs):
    from sqlalchemy.engine import make_url
    parsed = make_url(url)
    dialect = parsed.get_backend_name()
    if dialect in ("postgresql", "mysql"):
        kwargs.update(pool_size=settings.db_pool_size, max_overflow=settings.db_max_overflow,
                      pool_timeout=settings.db_pool_timeout)
    if dialect == "mysql":
        # 用 C 写的 mysqlclient（MySQLdb）：纯 Python 的 PyMySQL 光解析查询结果就占后台四成 CPU，
        # 后台只有一个进程，页面请求排长队（12-16 切群要等 8–15 秒）。镜像里装了它（见 Dockerfile）；
        # 没装 MySQL 客户端库的开发环境照旧用 PyMySQL
        import importlib.util

        if parsed.drivername == "mysql+pymysql" and importlib.util.find_spec("MySQLdb") is not None:
            parsed = parsed.set(drivername="mysql+mysqldb")
        parsed = parsed.update_query_dict({"charset": "utf8mb4"})
        kwargs.update(pool_recycle=settings.db_pool_recycle, isolation_level="READ COMMITTED")
    result = create_engine(parsed, pool_pre_ping=True, **kwargs)
    if dialect == "mysql":
        @event.listens_for(result, "connect")
        def _mysql_session(connection, record):
            cursor = connection.cursor()
            try:
                cursor.execute("SET SESSION time_zone = '+00:00'")
                cursor.execute("SET SESSION sql_mode = 'STRICT_TRANS_TABLES,NO_ZERO_IN_DATE,NO_ZERO_DATE,ERROR_FOR_DIVISION_BY_ZERO,NO_ENGINE_SUBSTITUTION'")
                cursor.execute("SET SESSION innodb_lock_wait_timeout = %s", (settings.db_lock_wait_seconds,))
                # 「群 = X 且渠道 = Y」这种条件，MySQL 爱把群号、渠道两个单列索引取交集，渠道只有几种值，要扫上万条索引；
                # 关掉后走（渠道, 群）开头的组合索引。12-18 实测：大群「看有没有新消息」库时间 138ms → 31ms，别的接口不变或略快
                cursor.execute("SET SESSION optimizer_switch = 'index_merge_intersection=off'")
            finally:
                cursor.close()
    return result


engine = make_engine(settings.database_url)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


@event.listens_for(Base.metadata, "after_create")
def _mysql_structures(metadata, connection, **kwargs):
    if connection.dialect.name == "mysql":
        _ensure_mysql_structures(connection)


def _ensure_mysql_structures(conn):
    inspector = inspect(conn)
    if inspector.has_table("conversations"):
        columns = {c["name"] for c in inspector.get_columns("conversations")}
        indexes = {i["name"]: i for i in inspector.get_indexes("conversations")}
        if "open_flag" not in columns:
            if "uq_conversations_open" in indexes:
                conn.execute(text("DROP INDEX uq_conversations_open ON conversations"))
            conn.execute(text("ALTER TABLE conversations ADD COLUMN open_flag TINYINT "
                              "GENERATED ALWAYS AS (IF(ended_at IS NULL, 1, NULL)) STORED"))
            indexes.pop("uq_conversations_open", None)
        if "uq_conversations_open" not in indexes:
            conn.execute(text("CREATE UNIQUE INDEX uq_conversations_open ON conversations (channel, group_id, open_flag)"))
    if inspector.has_table("ep_jobs") and "ix_ep_jobs_claim" not in {i['name'] for i in inspect(conn).get_indexes("ep_jobs")}:
        conn.execute(text("CREATE INDEX ix_ep_jobs_claim ON ep_jobs (status, created_at, id)"))
    if inspector.has_table("qa_entries"):
        columns = {c['name'] for c in inspect(conn).get_columns("qa_entries")}
        if "embedding_present" not in columns:
            conn.execute(text("ALTER TABLE qa_entries ADD COLUMN embedding_present TINYINT "
                              "GENERATED ALWAYS AS (embedding IS NOT NULL) STORED"))
        if "ix_qa_entries_vector_fingerprint" not in {i['name'] for i in inspect(conn).get_indexes("qa_entries")}:
            conn.execute(text("CREATE INDEX ix_qa_entries_vector_fingerprint ON qa_entries "
                              "(source, model, embedding_present, created_at)"))
    conn.execute(text("CREATE TABLE IF NOT EXISTS eval_set_locks (set_name VARCHAR(32) PRIMARY KEY)"))


def init_db() -> None:
    """建表。正式迭代时改为 Alembic 迁移。"""
    from app import models  # noqa: F401  确保模型已注册
    from app.renewals import models as _renewals  # noqa: F401  维保到期跟进

    if engine.dialect.name == "postgresql":
        # 知识库向量检索（问题自迭代）将依赖 pgvector
        with engine.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    Base.metadata.create_all(engine)
    _add_missing_columns()
    _keep_ledger_originals()
    _migrate_conversation_handlers()
    _merge_conversation_ends()


# 早期版本建的表缺少的列（create_all 不会给已有表加列）
_NEW_COLUMNS = {
    "service_records": {"customer_name": "VARCHAR(255)"},
    "customer_issue_ledger": {"original_status": "VARCHAR(16)", "settle_key": "VARCHAR(64)", "settled": "BOOLEAN"},
    "staff": {"email": "VARCHAR(128)"},
    "teams": {"lead_id": "UUID REFERENCES staff(id) ON DELETE SET NULL", "ops_for_team_id": "UUID REFERENCES teams(id) ON DELETE SET NULL",
              "popo_owner_id": "UUID REFERENCES staff(id) ON DELETE SET NULL"},
    "suggestions": {"duty": "VARCHAR(16)", "duty_reason": "TEXT", "duty_at": "TIMESTAMP WITH TIME ZONE", "sides_done": "JSON", "ticket_hint": "TEXT", "ticket_id": "UUID", "send_status": "VARCHAR(16)", "send_error": "TEXT", "send_agent": "VARCHAR(160)",
                    "sent_at": "TIMESTAMP WITH TIME ZONE",
                    "knowledge": "JSON", "knowledge_error": "TEXT", "knowledge_note": "TEXT",
                    "needs_reply": "BOOLEAN", "auto_dismissed": "BOOLEAN NOT NULL DEFAULT FALSE",
                    "reply_kind": "VARCHAR(8)", "ai_ready": "BOOLEAN", "ack_content": "TEXT",
                    "acked_at": "TIMESTAMP WITH TIME ZONE", "acked_by": "VARCHAR(64)",
                    "waived_at": "TIMESTAMP WITH TIME ZONE", "waived_by": "VARCHAR(64)",
                    "same_meaning": "BOOLEAN", "short_reply": "TEXT",
                    "unused_reason": "VARCHAR(16)", "unused_reason_by": "VARCHAR(64)",
                    "reopened_by": "VARCHAR(64)", "fold_note": "TEXT", "adoption": "VARCHAR(16)", "adoption_score": "DOUBLE PRECISION",
                    "via_chat": "BOOLEAN NOT NULL DEFAULT FALSE", "profile": "JSON",
                    "covers": "JSON", "merged_into": "UUID", "question": "TEXT",
                    "products": "JSON", "product_source": "VARCHAR(16)", "product_reason": "TEXT",
                    "product_override": "JSON", "product_original": "JSON", "product_corrected_by": "VARCHAR(64)",
                    "images": "JSON",
                    "missed": "VARCHAR(16)", "missed_by": "VARCHAR(64)", "missed_at": "TIMESTAMP WITH TIME ZONE"},
    "eval_results": {"question": "TEXT"},
    "eval_runs": {"set_version": "INTEGER", "case_ids": "JSON"},
    "eval_cases": {"source": "VARCHAR(16) NOT NULL DEFAULT 'import'", "source_ref": "VARCHAR(80)",
                   "added_at": "TIMESTAMP WITH TIME ZONE", "added_version": "INTEGER",
                   "retired_at": "TIMESTAMP WITH TIME ZONE", "retired_version": "INTEGER",
                   "retire_reason": "VARCHAR(16)", "embedding": f"vector({settings.embedding_dim})",
                   "embedding_model": "VARCHAR(64)"},
    "knowledge_candidates": {"ticket_id": "UUID", "legacy_card": "JSON", "auto_state": "VARCHAR(16)", "auto_flags": "JSON", "auto_note": "TEXT",
                             "auto_related": "JSON", "auto_due_at": "TIMESTAMP WITH TIME ZONE",
                             "review_assignee_id": "UUID REFERENCES staff(id) ON DELETE SET NULL",
                             "review_assigned_by": "VARCHAR(64)", "review_assigned_at": "TIMESTAMP WITH TIME ZONE"},
    "attachments": {"extracted_text": "TEXT", "extract_status": "VARCHAR(16)",
                    "extract_error": "TEXT", "extract_model": "VARCHAR(128)",
                    "extracted_at": "TIMESTAMP WITH TIME ZONE"},
    "messages": {"attachment_id": "UUID REFERENCES attachments(id) ON DELETE SET NULL", "media_error": "TEXT",
                 "recalled_at": "TIMESTAMP WITH TIME ZONE", "reactions": "JSON", "reactions_at": "TIMESTAMP WITH TIME ZONE",
                 "record": "JSON"},
    "feishu_chats": {"app_id": "VARCHAR(64)"},
    "wecom_friends": {"customer": "VARCHAR(100)", "customer_candidates": "JSON", "groups": "JSON"},
    "conversations": {"started_by": "VARCHAR(64)", "left_teams": "JSON"},
    "conversation_joins": {"team_name": "VARCHAR(32)"},
    "conversation_handlers": {"assist": "BOOLEAN NOT NULL DEFAULT FALSE"},
    "colleague_accounts": {"is_colleague": "BOOLEAN NOT NULL DEFAULT TRUE", "source": "VARCHAR(16) NOT NULL DEFAULT 'manual'",
                           "reason": "VARCHAR(128)"},
    "send_tasks": {"external_ids": "JSON", "attachment_ids": "JSON", "replaced_by": "UUID", "mentions": "JSON", "warning": "TEXT", "assigned_agent": "VARCHAR(64)",
                   "team_id": "UUID", "tried_agents": "JSON", "handoff": "TEXT",
                   "recall_status": "VARCHAR(16)", "recall_by": "VARCHAR(64)", "recall_error": "TEXT",
                   "recall_deadline": "TIMESTAMP WITH TIME ZONE", "recall_requested_at": "TIMESTAMP WITH TIME ZONE",
                   "recall_claimed_at": "TIMESTAMP WITH TIME ZONE", "recall_finished_at": "TIMESTAMP WITH TIME ZONE",
                   "quote_message_id": "UUID REFERENCES messages(id) ON DELETE SET NULL", "quote_mode": "VARCHAR(16)",
                   "auto_retries": "INTEGER DEFAULT 0", "retry_at": "TIMESTAMP WITH TIME ZONE",
                   "edited_at": "TIMESTAMP WITH TIME ZONE", "edited_by": "VARCHAR(64)"},
    "send_agents": {"account_id": "VARCHAR(128)", "account_name": "VARCHAR(128)",
                    "account_source": "VARCHAR(16)", "team_id": "UUID", "created_at": "TIMESTAMP WITH TIME ZONE",
                    "unready_since": "TIMESTAMP WITH TIME ZONE", "retry_claimed_at": "TIMESTAMP WITH TIME ZONE",
                    "features": "JSON", "ep_seen_at": "TIMESTAMP WITH TIME ZONE",
                    "takes_groups": "BOOLEAN DEFAULT FALSE", "holder_id": "UUID", "former_accounts": "JSON"},
    "tickets": {"rd_contact": "VARCHAR(128)", "ep_id": "INTEGER", "ep_state_code": "INTEGER", "ep_submit_state": "VARCHAR(16)",
                "ep_submit_at": "TIMESTAMP WITH TIME ZONE", "ep_submit_context": "JSON", "hidden_attachment_ids": "JSON"},
    "popo_feedback": {"title": "VARCHAR(80)", "outcome": "TEXT", "done_at": "TIMESTAMP WITH TIME ZONE"},
    "blind_reviews": {"line": "VARCHAR(8)"},
}
# 页面每几秒问一次的接口按这些列取最大值、按时间筛（/api/updates、/api/alerts），没有索引就每次把整张表扫一遍
# （12-07 忙时 messages、suggestions 每秒被读 4 万行左右）
_INDEXES = [
    ("messages", "ix_messages_received_at", "received_at"),
    ("suggestions", "ix_suggestions_reply_kind", "reply_kind"),
    ("suggestions", "ix_suggestions_updated_at", "updated_at"),
    ("suggestions", "ix_suggestions_created_at", "created_at"),
    ("suggestions", "ix_suggestions_duty_at", "duty_at"),
    ("tickets", "ix_tickets_updated_at", "updated_at"),
    # 「这个号在群里说过话没有、最后什么时候说的」（选发送号、核对群成员）：MySQL 只有单列索引时会选错，
    # 按 channel 扫几千行（12-08 演练 58 毫秒，PostgreSQL 不到 1 毫秒）
    ("messages", "ix_messages_group_sender", "channel, group_id, sender_id, sent_at"),
    # 按群取最近的消息（打开群的聊天记录、群列表和提醒补群名、发出的消息对聊天记录）：只有单列索引时 MySQL 常按发送时间
    # 倒着扫整张表找这个群的，最新一条没群名的群一次 70 毫秒（12-18 实测），聊天记录翻页也会这样
    ("messages", "ix_messages_group_sent", "channel, group_id, sent_at"),
    # 切群时页面要显示由哪个号发（/api/send/route）：每个号发出过几条，没有这个索引要按状态扫几千行（12-17 一次 12 毫秒、每次 4 遍）
    ("send_tasks", "ix_send_tasks_agent_status", "agent_id, status"),
]


def _index_ddl(table, name, column):
    return f"CREATE INDEX IF NOT EXISTS {name} ON {table} ({column})"


# 早期版本的非空约束需要放开
_DROP_NOT_NULL = {"send_tasks": ["suggestion_id"], "knowledge_candidates": ["suggestion_id"],
                  "upgrade_requests": ["channel"]}  # 升级申请可以不经会话直接提（12-15）

# 旧列只在启动搬数据时用。指定类型，让 MySQL 的 32 位编号和 PostgreSQL 的 UUID 都读成同一种值。
_OLD_HANDLER_COLUMNS = {
    "assignee_id": Uuid(), "assigned_at": UTCDateTime(), "co_assignee_id": Uuid(),
    "co_assigned_at": UTCDateTime(), "left_team_id": Uuid(),
}


def _keep_ledger_originals() -> None:
    """总表加列以前的行还没有另存来源原文，补上；不补的话下一次核对会把几万行当成有变化逐条重写。"""
    with engine.begin() as conn:
        conn.execute(text("UPDATE customer_issue_ledger SET original_status = status, original_resolution = resolution "
                          "WHERE source IN ('workbench', 'record', 'ticket') AND original_status IS NULL"))


def _migrate_conversation_handlers() -> None:
    """连同已结束的会话一起搬。整次搬完才提交，中途失败下次从头来。"""
    from app.models import Conversation, ConversationHandler, Staff, SyncCursor

    convs, handlers = Conversation.__table__, ConversationHandler.__table__
    cursor = SyncCursor.__table__
    key = "conversation_handlers_migrated"
    with engine.begin() as conn:
        existing = {c["name"] for c in inspect(conn).get_columns(convs.name)}
        if "assignee_id" not in existing or conn.scalar(select(handlers.c.staff_id).limit(1)) is not None:
            return
        # 全部处理人都交出会话后，新表也可能再次变空，不能把旧人重新搬回来。
        if conn.scalar(select(cursor.c.key).where(cursor.c.key == key)):
            return
        teams = dict(conn.execute(select(Staff.id, Staff.team_id)).all())
        old = [column(name, typ) for name, typ in _OLD_HANDLER_COLUMNS.items() if name in existing]
        query = select(convs.c.id, convs.c.opened_at, convs.c.ended_at, *old).order_by(convs.c.id).limit(500)
        update_left = convs.update().where(convs.c.id == bindparam("cid")).values(left_teams=bindparam("teams"))
        last = None
        missing = 0
        while True:
            rows = conn.execute(query if last is None else query.where(convs.c.id > last)).mappings().all()
            if not rows:
                break
            people, left = [], []
            for row in rows:
                first, other = row["assignee_id"], row.get("co_assignee_id")
                at = row.get("assigned_at") or row["opened_at"]
                for sid, when in ((first, at), (other if other != first else None, row.get("co_assigned_at") or at)):
                    if sid is None:
                        continue
                    if sid not in teams:  # 早期库里第二个人的编号没有外键
                        missing += 1
                        continue
                    people.append(dict(conversation_id=row["id"], staff_id=sid, team_id=teams[sid], assigned_at=when))
                if row["ended_at"] is None and row.get("left_team_id"):
                    left.append(dict(cid=row["id"], teams=[str(row["left_team_id"])]))
            if people:
                conn.execute(handlers.insert(), people)
            if left:
                conn.execute(update_left, left)
            last = rows[-1]["id"]
        if missing:
            logging.getLogger(__name__).warning("搬会话处理人时跳过了 %d 条找不到成员的记录", missing)
        conn.execute(cursor.insert().values(key=key, value="done"))


def _add_missing_columns(bind=None) -> None:
    engine = bind or globals()["engine"]
    if engine.dialect.name == "mysql":
        import hashlib
        import re
        with engine.begin() as conn:
            inspector = inspect(conn)
            for table, columns in _NEW_COLUMNS.items():
                existing = {c["name"] for c in inspector.get_columns(table)}
                for name, ddl in columns.items():
                    if name not in existing:
                        col = Base.metadata.tables[table].c.get(name)
                        if col is None:
                            raise RuntimeError(f"Missing model column {table}.{name}")
                        typ = col.type.compile(dialect=conn.dialect)
                        match = re.search(r"\bDEFAULT\s+('[^']*'|\w+)", ddl)
                        default = f" DEFAULT {match.group(1)}" if match else ""
                        nullable = " NOT NULL" if "NOT NULL" in ddl else ""
                        conn.execute(text(f"ALTER TABLE `{table}` ADD COLUMN `{name}` {typ}{nullable}{default}"))
                        for fk in col.foreign_keys:
                            target = fk.column
                            ondelete = f" ON DELETE {fk.ondelete}" if fk.ondelete else ""
                            conn.execute(text(f"ALTER TABLE `{table}` ADD CONSTRAINT `fk_{table}_{name}` "
                                              f"FOREIGN KEY (`{name}`) REFERENCES `{target.table.name}` (`{target.name}`){ondelete}"))
            indexes = [("teams", "uq_teams_ops_for_team_id", "ops_for_team_id", True),
                       ("eval_cases", "ix_eval_cases_source_ref", "source_ref", False)]
            indexes += [(table, name, column, False) for table, name, column in _INDEXES]
            for table, name, column, unique in indexes:
                if name not in {i["name"] for i in inspect(conn).get_indexes(table)}:
                    columns_sql = ", ".join(f"`{c.strip()}`" for c in column.split(","))
                    conn.execute(text(f"CREATE {'UNIQUE ' if unique else ''}INDEX `{name}` ON `{table}` ({columns_sql})"))
            for table, columns in {**_DROP_NOT_NULL, "conversations": _OLD_HANDLER_COLUMNS}.items():
                existing = {c['name']: c for c in inspect(conn).get_columns(table)}
                for name in columns:
                    if name in existing and not existing[name]['nullable']:
                        # 旧会话列已从模型移除，若不允许留空，沿用库里的类型、注释和外键。
                        col = Base.metadata.tables[table].c.get(name)
                        typ = (col.type if col is not None else existing[name]["type"]).compile(dialect=conn.dialect)
                        foreign_keys = [fk for fk in inspect(conn).get_foreign_keys(table) if name in fk['constrained_columns']]
                        actions = [f"DROP FOREIGN KEY `{fk['name']}`" for fk in foreign_keys]
                        comment = col.comment if col is not None else existing[name].get("comment")
                        # MODIFY 会把列注释清掉，按模型里的注释带上
                        comment_sql = " COMMENT '" + comment.replace("\\", "\\\\").replace("'", "''") + "'" if comment else ""
                        actions.append(f"MODIFY COLUMN `{name}` {typ} NULL{comment_sql}")
                        used_names = set(conn.execute(text("SELECT CONSTRAINT_NAME FROM information_schema.TABLE_CONSTRAINTS "
                                                           "WHERE CONSTRAINT_SCHEMA = DATABASE() AND CONSTRAINT_TYPE = 'FOREIGN KEY'")).scalars())
                        for fk in foreign_keys:
                            columns_sql = ', '.join(f"`{c}`" for c in fk['constrained_columns'])
                            refs_sql = ', '.join(f"`{c}`" for c in fk['referred_columns'])
                            options = fk.get('options') or {}
                            suffix = ''.join(f" ON {action} {options[key]}" for key, action in [('ondelete', 'DELETE'), ('onupdate', 'UPDATE')] if options.get(key))
                            # MySQL 校验新外键名时，旧名称即使在同一 ALTER 中删除仍被视为占用。
                            counter = 0
                            while True:
                                digest = hashlib.sha256(f"{table}:{fk['name']}:{counter}".encode()).hexdigest()[:8]
                                replacement = f"{fk['name'][:49]}_null_{digest}"
                                if replacement not in used_names:
                                    break
                                counter += 1
                            used_names.add(replacement)
                            actions.append(f"ADD CONSTRAINT `{replacement}` FOREIGN KEY ({columns_sql}) REFERENCES `{fk['referred_table']}` ({refs_sql}){suffix}")
                        conn.execute(text(f"ALTER TABLE `{table}` " + ', '.join(actions)))
            conn.execute(text("UPDATE messages SET msg_type = 'VIDEO' WHERE msg_type = 'OTHER' AND content = '[视频]' AND attachment_id IS NULL"))
            conn.execute(text("UPDATE suggestions SET missed = 'escalated', missed_by = handled_by, "
                              "missed_at = COALESCE(handled_at, updated_at), handled_by = NULL, handled_at = NULL, "
                              "status = CASE WHEN COALESCE(content, '') <> '' THEN 'READY' ELSE 'FAILED' END, "
                              "error = CASE WHEN COALESCE(content, '') <> '' THEN error ELSE COALESCE(error, 'AI 没有写回复，可以重新生成') END "
                              "WHERE status = 'ESCALATED'"))
            _ensure_mysql_structures(conn)
        return
    if engine.dialect.name == "sqlite":
        with engine.begin() as conn:
            inspector = inspect(conn)
            for table, columns in _NEW_COLUMNS.items():
                existing = {column["name"] for column in inspector.get_columns(table)}
                for name, ddl in columns.items():
                    if name not in existing:
                        conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} "
                                          f"{ddl.replace('TIMESTAMP WITH TIME ZONE', 'DATETIME')}"))
            conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_teams_ops_for_team_id ON teams (ops_for_team_id)"))
            for table, name, column in _INDEXES:
                conn.execute(text(_index_ddl(table, name, column)))
        return
    if engine.dialect.name != "postgresql":
        return
    with engine.begin() as conn:
        for table, columns in _NEW_COLUMNS.items():
            for name, ddl in columns.items():
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {name} {ddl}"))
        conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_teams_ops_for_team_id ON teams (ops_for_team_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_eval_cases_source_ref ON eval_cases (source_ref)"))
        for table, name, column in _INDEXES:
            conn.execute(text(_index_ddl(table, name, column)))
        for table, columns in _DROP_NOT_NULL.items():
            for name in columns:
                conn.execute(text(f"ALTER TABLE {table} ALTER COLUMN {name} DROP NOT NULL"))
        # 早期版本把企业微信视频存成「其他」消息，改成视频，工作台里才能下载、播放（枚举按名字存）
        conn.execute(text("UPDATE messages SET msg_type = 'VIDEO' "
                          "WHERE msg_type = 'OTHER' AND content = '[视频]' AND attachment_id IS NULL"))
        # 去掉了「转人工」：早期转人工、还没回复的消息回到待处理，记为 AI 没答上（谁、什么时候转的照留）
        conn.execute(text(
            "UPDATE suggestions SET missed = 'escalated', missed_by = handled_by, "
            "missed_at = COALESCE(handled_at, updated_at), handled_by = NULL, handled_at = NULL, "
            "status = CASE WHEN COALESCE(content, '') <> '' THEN 'READY' ELSE 'FAILED' END, "
            "error = CASE WHEN COALESCE(content, '') <> '' THEN error "
            "ELSE COALESCE(error, 'AI 没有写回复，可以重新生成') END "
            "WHERE status = 'ESCALATED'"))


def get_session() -> Iterator[Session]:
    with SessionLocal() as session:
        yield session


def _merge_conversation_ends() -> None:
    """早期版本只记了结束会话（conversation_ends），现在并入会话表 conversations。"""
    if engine.dialect.name != "postgresql":
        return
    with engine.begin() as conn:
        if conn.execute(text("SELECT to_regclass('conversation_ends')")).scalar() is None:
            return
        conn.execute(text(
            "INSERT INTO conversations (id, channel, group_id, opened_at, ended_at, ended_by, closed_count) "
            "SELECT id, channel, group_id, ended_at, ended_at, ended_by, closed_count FROM conversation_ends "
            "ON CONFLICT (id) DO NOTHING"
        ))
        conn.execute(text("DROP TABLE conversation_ends"))
