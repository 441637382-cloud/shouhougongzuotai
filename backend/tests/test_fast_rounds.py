"""虚拟计时器，只触发本地测试会话，模型使用 FakeLLM。"""
import pytest

from app.ai import worker
from app.config import settings
from tests.test_round_media import S, attach, finish, post, snapshot


@pytest.fixture
def jobs(client, monkeypatch):
    monkeypatch.setattr(settings, "ai_fast_wecom_groups", frozenset({"wrA"}))
    queue = []
    monkeypatch.setattr(settings, "ai_fast_wecom_rounds", True)
    monkeypatch.setattr(worker, "schedule", lambda delay, fn, *args: queue.append((delay, fn, args)))
    return queue


def tick(jobs, delay, index=0):
    wait, fn, args = jobs.pop(index)
    assert wait == delay
    fn(*args)


def test_early_image_uses_result(client, jobs, fake_llm):
    mid = post(client, 1, "[图片]", msg_type="image")
    a = attach(mid)
    tick(jobs, 4)
    assert not fake_llm.calls
    finish(a, "示例识别结果")
    worker.after_media(a)
    assert len(jobs) == 1
    tick(jobs, 4)
    assert snapshot(mid).status == S.READY and len(fake_llm.calls) == 1 and not jobs
    assert "示例识别结果" in fake_llm.calls[0][1]


def test_missing_attachment_keeps_fallback(client, jobs, fake_llm):
    mid = post(client, 1, "[文件]", msg_type="file")
    for d in (4, 4, 6, 8, 12):
        tick(jobs, d)
        assert not fake_llm.calls and len(jobs) == 1
    tick(jobs, 26)
    assert snapshot(mid).status == S.READY and not jobs and len(fake_llm.calls) == 1


@pytest.mark.parametrize("new_first", [True, False])
def test_text_takes_over_once(client, jobs, fake_llm, new_first):
    mid = post(client, 1, "[图片]", msg_type="image")
    attach(mid, "done", "示例内容")
    last = post(client, 2, "报错怎么解决？", 1)
    if new_first:
        tick(jobs, 2, 1)
        tick(jobs, 4)
    else:
        tick(jobs, 4)
        tick(jobs, 2)
    assert snapshot(mid).status == S.MERGED
    assert snapshot(last).covers == [str(mid), str(last)]
    assert len(fake_llm.calls) == 1 and not jobs


def test_supplement_during_query(client, jobs, fake_llm, monkeypatch):
    mid = post(client, 1, "[图片]", msg_type="image")
    attach(mid, "done", "识别文本")
    original = fake_llm.generate
    newer = []
    def supplement(*args, **kwargs):
        if not newer:
            newer.append(post(client, 2, "图中提示怎么处理？", 2))
        return original(*args, **kwargs)
    monkeypatch.setattr(fake_llm, "generate", supplement)
    tick(jobs, 4)
    assert not fake_llm.calls
    tick(jobs, 2)
    assert snapshot(mid).status == S.MERGED and snapshot(newer[0]).status == S.READY
    assert len(fake_llm.calls) == 1


@pytest.mark.parametrize("text,kind,wait", [
    ("导出一直报错？", "text", 1.5), ("等下", "text", 8),
    ("[视频]", "video", 60), ("[语音]", "other", 60),
])
def test_conditional(client, jobs, text, kind, wait):
    post(client, 1, text, msg_type=kind)
    assert jobs[0][0] == wait


def test_manual_answer_is_preserved(client, jobs, fake_llm):
    mid = post(client, 1, "如何导出报表？")
    s = snapshot(mid)
    url = f"/api/suggestions/{s.id}/adopt"
    assert client.post(url, json={"content": "请使用右上角的导出按钮。"}).status_code == 200
    tick(jobs, 1.5)
    assert snapshot(mid).status == S.EDITED and not fake_llm.calls


def test_failed_check_preserves_draft(client, jobs, monkeypatch, fake_llm):
    from sqlalchemy.exc import OperationalError

    def unavailable(_):
        raise OperationalError(None, None, Exception())

    monkeypatch.setattr(worker, "_can_yield", unavailable)
    mid = post(client, 1, "哪里切换图表？")
    tick(jobs, 1.5)
    assert snapshot(mid).status == S.READY and len(fake_llm.calls) == 1


def test_mixed_without_attachment_ref_keeps_wait(client, jobs):
    post(client, 1, "[图片]", msg_type="image")
    post(client, 2, "图里怎么报错了？", 2)
    assert [j[0] for j in jobs] == [4, 8]


@pytest.mark.parametrize("groups", [frozenset(), frozenset({"other"})])
def test_nonpilot_uses_original_delays(client, jobs, monkeypatch, groups):
    monkeypatch.setattr(settings, "ai_fast_wecom_groups", groups)
    post(client, 1, "[图片]", msg_type="image")
    post(client, 2, "这个怎么处理？", 2)
    assert [job[0] for job in jobs] == [60, 8]
