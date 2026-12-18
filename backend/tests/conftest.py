import os

os.environ["DATABASE_URL"] = "sqlite+pysqlite:///:memory:"
os.environ["APP_ENV_FILE"] = ""  # 不读本机的 backend/.env，测试只用代码里的默认配置

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import db  # noqa: E402
from app.ai import llm, worker  # noqa: E402
from app.ai.duty import DutyCheck  # noqa: E402
from app.ai.llm import SuggestionDraft  # noqa: E402
from app.ai.reflow import Judgement  # noqa: E402
from app.ai.suggest import RoundQuery  # noqa: E402
from app.ai.refine import RefinedReply  # noqa: E402
from app.config import settings  # noqa: E402
from app.main import app  # noqa: E402
from app.tickets.schemas import TicketPrefill, TicketKnowledge, SolutionDraft, ReplyDraft, ModuleGuess  # noqa: E402


class FakeLLM:
    """记录调用并返回固定建议，避免测试访问真实模型。"""

    def __init__(self):
        self.calls: list[tuple[str, str]] = []
        self.draft_result = SuggestionDraft(can_answer=True, confidence="high",
                                            reply="您好，请清理浏览器缓存后重试。", reason="常见问题",
                                            references=[])
        self.error: Exception | None = None
        # 和 AI 对话、回流判断的固定结果，按输出结构取
        self.results: dict[type, object] = {
            DutyCheck: DutyCheck(duty="support", reason="使用问题"),
            RoundQuery: RoundQuery(question="补全后的客户问题"),
            RefinedReply: RefinedReply(reply="您好，请先清理浏览器缓存再重新导出。", note=""),
            Judgement: Judgement(general=True, reason="导出问题，别的客户也会遇到", title="报表导出一直转圈",
                                 question="报表导出一直转圈怎么办？", answer="请先清理浏览器缓存再重新导出。",
                                 module="报表导出", branch="有数", kind="troubleshoot"),
            TicketPrefill: TicketPrefill(title="【客户】【知数/智能问答】问答报错", kind="rd_support", priority="P1",
                                         product="知数", module="智能问答", category="功能异常",
                                         body="场景：问答\n实际现象：报错\n影响范围：【待补充：影响范围】",
                                         receipt="问题已登记，我们正在排查。"),
            TicketKnowledge: TicketKnowledge(general=True, reason="通用", title="问答报错", question="如何处理？",
                                             answer="检查配置", branch="知数", kind="troubleshoot", module="智能问答"),
            SolutionDraft: SolutionDraft(solution="问题：报错\n原因：待补充\n处理办法：检查配置\n适用产品和版本：待补充"),
            ReplyDraft: ReplyDraft(reply="请检查配置后重试。"),
            ModuleGuess: ModuleGuess(module=""),
        }
        self.generated: list[tuple[type, str]] = []
        self.images: list = []  # 每次 draft 附带的原图（None 表示没附）

    def draft(self, system: str, prompt: str, images=None):
        self.calls.append((system, prompt))
        self.images.append(images)
        if self.error:
            raise self.error
        return self.draft_result, "fake-model"

    def generate(self, system: str, prompt: str, schema):
        self.generated.append((schema, prompt))
        if self.error:
            raise self.error
        return self.results[schema], "fake-model"


@pytest.fixture()
def fake_llm(monkeypatch):
    fake = FakeLLM()
    monkeypatch.setattr(llm, "_provider", fake)
    return fake


_TEST_ENGINE = None


def _check_test_database_url(url):
    from sqlalchemy.engine import make_url
    parsed = make_url(url)
    if parsed.get_backend_name() not in ("mysql", "postgresql"):
        raise ValueError("TEST_DATABASE_URL 必须指向 MySQL 或 PostgreSQL 测试库")
    # 只认库名：本机地址也可能是端口转发过来的正式库（正式库名 shouhou_workbench），一律要专门的 test 库
    database = (parsed.database or "").lower()
    if "test" not in database:
        raise ValueError("拒绝清空 TEST_DATABASE_URL：库名里不含 test，不像专门的测试库")


def _test_engine():
    """TEST_DATABASE_URL 指向一个专用的 MySQL / PostgreSQL 测试库时，用例跑在那个库上（迁库验收用）：
    表只建一次，每个用例开始前清空、自增编号归 1；测试里建过旧结构的表删掉，让启动时按现在的结构重建。"""
    global _TEST_ENGINE
    from sqlalchemy import inspect, text

    from app import models  # noqa: F401
    from app.db import Base
    from app.renewals import models as _renewals  # noqa: F401

    url = os.environ["TEST_DATABASE_URL"]
    _check_test_database_url(url)
    first = _TEST_ENGINE is None
    if first:
        _TEST_ENGINE = db.make_engine(url)
    mysql = _TEST_ENGINE.dialect.name == "mysql"
    q = _TEST_ENGINE.dialect.identifier_preparer.quote
    with _TEST_ENGINE.begin() as conn:
        if mysql:
            conn.execute(text("SET FOREIGN_KEY_CHECKS=0"))
        insp = inspect(conn)
        keep = []
        for t in insp.get_table_names():
            meta = Base.metadata.tables.get(t)
            stale = meta is None or {c["name"] for c in insp.get_columns(t) if not c.get("computed")} != {c.name for c in meta.columns}
            if t == "eval_set_locks" and not first:
                stale = False
            # 专用测试库可能残留旧版本结构（例如 DATETIME 没有微秒），第一次先全部按当前模型重建
            if first or stale:
                conn.execute(text(f"DROP TABLE {q(t)}" + ("" if mysql else " CASCADE")))
            else:
                keep.append(t)
        if mysql:
            for t in keep:
                conn.execute(text(f"DELETE FROM {q(t)}"))
            for (t,) in conn.execute(text("SELECT table_name FROM information_schema.tables "
                                          "WHERE table_schema = DATABASE() AND auto_increment > 1")):
                conn.execute(text(f"ALTER TABLE {q(t)} AUTO_INCREMENT = 1"))
            conn.execute(text("SET FOREIGN_KEY_CHECKS=1"))
        elif keep:
            conn.execute(text("TRUNCATE TABLE " + ", ".join(q(t) for t in keep) + " RESTART IDENTITY CASCADE"))
    return _TEST_ENGINE


@pytest.fixture()
def client(monkeypatch, fake_llm):
    if os.environ.get("TEST_DATABASE_URL"):
        engine = _test_engine()
    else:
        engine = create_engine("sqlite+pysqlite:///:memory:", poolclass=StaticPool,
                               connect_args={"check_same_thread": False})
    monkeypatch.setattr(db, "engine", engine)
    monkeypatch.setattr(db, "SessionLocal", sessionmaker(bind=engine, expire_on_commit=False))
    from app import colleagues

    monkeypatch.setattr(colleagues, "_cache", (float("-inf"), frozenset(), frozenset()))  # 每个用例重新读同事名单
    monkeypatch.setattr(colleagues, "_staff_cache", (float("-inf"), frozenset()))
    monkeypatch.setattr(colleagues, "_staff_email_cache", (float("-inf"), frozenset()))
    from app import reach

    reach.forget()  # 群里有哪些我方员工的缓存：每个用例的库是新的
    from app.api import conversations as conversations_api

    conversations_api._rows_cache.clear()  # 群列表共用的那份：每个用例的库是新的
    from app.api import candidates as candidates_api
    from app.channels import dingtalk as dingtalk_channel

    candidates_api._counts_cache.clear()  # 知识库数字：同上
    dingtalk_channel._forget_self()  # 钉钉本账号是谁：同上
    monkeypatch.setattr(settings, "colleague_auto_minutes", 0)  # 自动识别同事由用例自己调
    # 建议生成改为同步执行，便于断言
    monkeypatch.setattr(worker, "submit", lambda fn, *args: fn(*args))
    monkeypatch.setattr(worker, "schedule", lambda delay, fn, *args: worker.submit(fn, *args))
    # 测试数据的时间是固定的，不受“只为近期消息生成建议”的限制
    monkeypatch.setattr(settings, "ai_suggest_max_age_minutes", 10**8)
    # 分级审核默认关掉（老用例测人工确认、审核的流程），tests/test_auto_review.py 里单独打开
    monkeypatch.setattr(settings, "auto_review_enabled", False)
    # 待回复收敛默认关掉（老用例按一轮一项断言），tests/test_converge.py 里单独打开
    monkeypatch.setattr(settings, "ai_converge_enabled", False)
    monkeypatch.setattr(settings, "eval_rolling_enabled", False)
    monkeypatch.setattr(settings, "eval_weekly_enabled", False)
    monkeypatch.setattr(settings, "blind_review_enabled", False)  # 周一抽样由盲评测试自己触发
    monkeypatch.setattr(settings, "monitor_enabled", False)  # 通道监控由 tests/test_monitor.py 自己调
    # 上班前留给负责人的规则看墙上时间：默认关掉，老用例不受跑测试的时刻影响；tests/test_routing.py 里单独打开
    monkeypatch.setattr(settings, "routing_owner_until", "")
    with TestClient(app) as c:
        # 工作台接口都要登录：先设一个管理员并登录，Cookie 留在 c 里
        r = c.post("/api/auth/setup", json={"name": "李四", "username": "lisi", "password": "password123"})
        assert r.status_code == 201, r.text
        yield c


# 建议、发送任务两张表的加锁读（不含 SKIP LOCKED 的领任务）、批量改、删除必须按主键或唯一键找行（app/rowlock.py 说明了为什么）。
# 每个用例都守着：违规的语句记下来、用例结束时报错（有的调用方会吞掉异常，所以不在执行时抛）。
_ROW_LOCK_TABLES = {"suggestions", "send_tasks"}


def _keyed(where, table) -> bool:
    from sqlalchemy.sql import operators
    from sqlalchemy.sql.elements import BinaryExpression, BooleanClauseList

    if where is None:
        return False
    parts = list(where.clauses) if isinstance(where, BooleanClauseList) and where.operator is operators.and_ else [where]
    keys = [c for c in table.columns if c.primary_key or c.unique]

    def on_key(part, ops):
        return isinstance(part, BinaryExpression) and part.operator in ops and any(part.left.compare(k) for k in keys)

    # 主键（唯一键）等于某个值：只碰这一行；只按主键 IN：只碰这几行。别的条件混进 IN 里，MySQL 可能改走别的索引
    return any(on_key(p, (operators.eq,)) for p in parts) or (len(parts) == 1 and on_key(parts[0], (operators.in_op,)))


def _row_lock_problem(state) -> str | None:
    from sqlalchemy.sql.util import find_tables

    stmt = state.statement
    if state.is_select:
        fu = stmt._for_update_arg
        if fu is None or fu.skip_locked:
            return None
        sources = fu.of or stmt.get_final_froms()
        how = "加锁读"
    elif state.is_update or state.is_delete:
        sources, how = [stmt.table], ("批量改" if state.is_update else "删除")
    else:
        return None
    for source in sources:
        for table in find_tables(source, include_joins=True):
            if table.name in _ROW_LOCK_TABLES and not _keyed(stmt.whereclause, table):
                return f"{table.name} 上不按主键的{how}：{stmt}"
    return None


@pytest.fixture(autouse=True)
def guard_row_locks():
    from sqlalchemy import event
    from sqlalchemy.orm import Session

    problems: list[str] = []

    def check(state):
        problem = _row_lock_problem(state)
        if problem:
            problems.append(problem)

    event.listen(Session, "do_orm_execute", check)
    yield
    event.remove(Session, "do_orm_execute", check)
    assert not problems, ("先不加锁查出编号再按主键锁，用 app.rowlock.lock_ids / lock_rows（为什么见 app/rowlock.py）：\n"
                          + "\n".join(problems))
