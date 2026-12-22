"""模型偶尔不按格式输出：重问一次；两次都不对才报错。"""

import json

import httpx
import pytest

from app.ai.llm import LLMError, OpenAICompatibleProvider, SuggestionDraft

GOOD = {"needs_reply": True, "can_answer": True, "confidence": "high", "reply": "您好", "reason": "常见问题", "references": []}


def _provider(replies):
    calls = []

    def handler(request):
        calls.append(request)
        content = replies[min(len(calls), len(replies)) - 1]
        return httpx.Response(200, json={"model": "m", "choices": [{"message": {"content": content}}]})

    p = OpenAICompatibleProvider("http://llm.test/v1", "", "m", client=httpx.Client(transport=httpx.MockTransport(handler)))
    return p, calls


def test_retry_once_when_output_is_not_json():
    p, calls = _provider(["抱歉，我来整理一下", json.dumps(GOOD)])
    draft, _ = p.draft("s", "p")
    assert isinstance(draft, SuggestionDraft) and draft.reply == "您好" and len(calls) == 2


def test_give_up_after_second_bad_output():
    p, calls = _provider(["不是 JSON", "还是不是"])
    with pytest.raises(LLMError, match="没有返回 JSON"):
        p.draft("s", "p")
    assert len(calls) == 2


def test_interface_error_is_not_retried():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(500)

    p = OpenAICompatibleProvider("http://llm.test/v1", "", "m", client=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(LLMError, match="调用模型接口失败"):
        p.draft("s", "p")
    assert len(calls) == 1


def _flaky(monkeypatch, failures, exc=httpx.ConnectError):
    """前 failures 次连不上，之后正常。返回 (模型, 连了几次, 每次等了几秒)。"""
    from app.ai import net

    calls, waits = [], []
    monkeypatch.setattr(net.time, "sleep", waits.append)

    def handler(request):
        calls.append(request)
        if len(calls) <= failures:
            raise exc("[Errno -2] Name or service not known")
        return httpx.Response(200, json={"model": "m", "choices": [{"message": {"content": json.dumps(GOOD)}}]})

    return (OpenAICompatibleProvider("http://llm.test/v1", "", "m",
                                     client=httpx.Client(transport=httpx.MockTransport(handler))), calls, waits)


def test_cannot_connect_is_retried(monkeypatch):
    # 泡泡 #96：域名解析失败了一下，建议当场生成失败
    p, calls, waits = _flaky(monkeypatch, 2)
    assert p.draft("s", "p")[0].reply == "您好" and len(calls) == 3 and waits == [1, 3]


def test_cannot_connect_gives_up(monkeypatch):
    p, calls, waits = _flaky(monkeypatch, 99)
    with pytest.raises(LLMError, match="Name or service not known"):
        p.draft("s", "p")
    assert len(calls) == 4 and waits == [1, 3, 6]


def test_error_after_connected_is_not_retried(monkeypatch):
    p, calls, waits = _flaky(monkeypatch, 99, httpx.ReadTimeout)  # 请求已经发出去了，再发会重复计费
    with pytest.raises(LLMError):
        p.draft("s", "p")
    assert len(calls) == 1 and not waits
