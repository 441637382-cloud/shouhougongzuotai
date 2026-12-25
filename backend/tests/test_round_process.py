"""专用 MySQL 测试库。不同进程同时启动同一任务，强制交叠模拟模型调用。"""
import multiprocessing
import os
import time

import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from app import db
from app.ai import worker
from app.config import settings
from tests.test_round_media import S, attach, post, snapshot


def _timer(mid, barrier, counter, fail):
    from app.ai import suggest
    from app.ai.llm import SuggestionDraft
    from app.main import app  # noqa: F401  注册所有映射

    db.engine = db.make_engine(os.environ["TEST_DATABASE_URL"])
    db.SessionLocal = sessionmaker(bind=db.engine, expire_on_commit=False, autoflush=False)
    settings.ai_fast_wecom_rounds = True
    settings.ai_fast_wecom_groups = frozenset({"wrA"})
    settings.ai_converge_enabled = False

    def generate(*args, **kwargs):
        with counter.get_lock():
            counter.value += 1
        time.sleep(.6)
        if fail:
            raise suggest.SuggestionFailed("模拟失败")
        draft = SuggestionDraft(can_answer=True, confidence="high", reply="模拟结果", reason="", references=[])
        return suggest.Generated(draft, "fake", round_ids=[mid])

    suggest.generate = generate
    delayed = []
    worker.schedule = lambda d, fn, *args: delayed.append((d, fn, args))
    barrier.wait(timeout=20)
    worker.run(mid, 4)
    while delayed:
        delay, fn, args = delayed.pop(0)
        time.sleep(delay)
        fn(*args)
    with db.engine.connect() as conn:
        assert conn.scalar(text("SELECT IS_FREE_LOCK(:name)"), {"name": "wb-suggest-" + mid.hex}) == 1
    db.engine.dispose()


@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL", "").startswith("mysql"), reason="专用 MySQL 测试库")
@pytest.mark.parametrize("fail", [False, True])
def test_duplicate_timer_processes(client, monkeypatch, fail, fake_llm):
    monkeypatch.setattr(worker, "schedule", lambda *args: None)
    mid = post(client, 1, "[图片]", msg_type="image")
    attach(mid, "done", "示例")
    ctx = multiprocessing.get_context("spawn")
    counter, barrier = ctx.Value("i", 0), ctx.Barrier(2)
    children = [ctx.Process(target=_timer, args=(mid, barrier, counter, fail)) for _ in range(2)]
    try:
        for p in children:
            p.start()
        for p in children:
            p.join(35)
        assert [p.exitcode for p in children] == [0, 0]
        assert snapshot(mid).status == (S.FAILED if fail else S.READY)
        assert counter.value == 1
        # 显式重生成仍可运行；旧定时器再次到达时不应多生成。
        monkeypatch.setattr(settings, "ai_fast_wecom_rounds", True)
        monkeypatch.setattr(settings, "ai_fast_wecom_groups", frozenset({"wrA"}))
        worker.regenerate(mid)
        worker.run(mid)
        worker.run(mid, 4)
        assert snapshot(mid).status == S.READY
        assert len(fake_llm.calls) == 1
    finally:
        for p in children:
            if p.is_alive():
                p.terminate()
                p.join(5)
