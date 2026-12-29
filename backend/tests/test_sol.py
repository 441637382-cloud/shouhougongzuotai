"""合成数据，MockTransport 不经真实服务。"""
import importlib
import json
import uuid

import httpx
import pytest
from pydantic import BaseModel

from app.ai import llm, media, sol, usage
from app.ai.refine import RefinedReply
from app.config import settings

BASE = "https://gateway.invalid/v1"
ECHO = "gpt-6.2-sol-2026-11-17"
ROUTES = "all_text,vision,suggest_image"


@pytest.fixture
def env(monkeypatch):
    for name, value in dict(llm_provider="openai_compatible", llm_base_url=BASE, llm_model="original",
                            llm_api_key="test", ai_sol_routes=ROUTES, ai_sol_protocol="json").items():
        monkeypatch.setattr(settings, name, value)
    calls, records = [], []
    monkeypatch.setattr(usage, "record", lambda *a, **kw: records.append((a, kw)))
    return calls, records


def answer(text, model=ECHO, tool=False):
    msg = {"role": "assistant", "content": text}
    if tool:
        msg = {"role": "assistant", "tool_calls": [{"type": "function", "function": {
            "name": "return_result", "arguments": text}}]}
    return {"model": model, "choices": [{"message": msg, "finish_reason": "tool_calls" if tool else "stop"}],
            "usage": {"prompt_tokens": 9, "completion_tokens": 3, "prompt_tokens_details": {"cached_tokens": 6}}}


def provider(env, fn, base=BASE, **kw):
    def send(req):
        body = json.loads(req.content)
        env[0].append(body)
        if body["model"] == sol.MODEL:
            return fn(body)
        return httpx.Response(200, json=answer('{"reply":"old","note":""}', "original"))
    client = httpx.Client(transport=httpx.MockTransport(send))
    return llm.OpenAICompatibleProvider(base, "test", "original", client=client, **kw)


def sample(schema):
    def fill(p):
        if "enum" in p:
            return p["enum"][0]
        if "$ref" in p:
            return fill(schema["$defs"][p["$ref"].split("/")[-1]])
        if "anyOf" in p:
            return fill(p["anyOf"][-1])
        if p.get("type") == "object":
            return {k: fill(v) for k, v in p["properties"].items()}
        if p.get("type") == "array":
            return [fill(p["items"]) for _ in range(p.get("minItems", 0))]
        return {"integer": 1, "number": 1.0, "boolean": True, "string": "test", "null": None}[p["type"]]
    return fill(schema)


@pytest.mark.parametrize("module,name", [(m,n) for m,names in sol.SCHEMAS.items() for n in names])
@pytest.mark.parametrize("protocol", ["json", "tool"])
def test_schema(env, monkeypatch, module, name, protocol):
    monkeypatch.setattr(settings, "ai_sol_protocol", protocol)
    schema = getattr(importlib.import_module("app." + module), name)
    fields = sample(schema.model_json_schema())
    if name == "Assessment":
        fields["related"] = ""
    if name == "Duplicate":
        fields["duplicate"] = ""
    text = json.dumps(fields)
    p = provider(env, lambda b: httpx.Response(200, json=answer(text, tool=protocol == "tool")))
    obj, model = p.generate("s", "p", schema)
    assert type(obj) is schema and model == ECHO
    (body,), ((args, kw),) = env
    assert body["model"] == sol.MODEL
    if protocol == "json":
        assert body["response_format"]["type"] == "json_object" and "tools" not in body
    else:
        assert len(body["tools"]) == 1 and body["tool_choice"]["function"]["name"] == "return_result"
        assert not body["parallel_tool_calls"] and "response_format" not in body
    assert args[0] not in ("other", "embedding") and args[1:] == (ECHO, 9, 3, 6) and kw["ok"]


@pytest.mark.parametrize("case", ["timeout", "429", "503", "401", "redirect", "model", "missing", "duplicate",
                                  "extra", "type", "invalid", "empty", "refusal", "length", "multiple", "tool",
                                  "wrong_tool", "two_tools", "tool_invalid", "role", "no_model", "foreign_alias"])
def test_fallback(env, monkeypatch, caplog, case):
    tool = case in ("wrong_tool", "two_tools", "tool_invalid")
    if tool:
        monkeypatch.setattr(settings, "ai_sol_protocol", "tool")

    def bad(body):
        if case == "timeout":
            raise httpx.ReadTimeout("private-marker")
        if case.isnumeric():
            return httpx.Response(int(case), text="private-marker")
        if case == "redirect":
            return httpx.Response(302, headers={"location": "https://elsewhere.invalid"})
        text = {"type": '{"reply":42,"note":""}', "missing": '{"reply":"abc"}', "invalid": "private-marker",
                "extra": '{"reply":"x","note":"","action":true}', "empty": "",
                "duplicate": '{"reply":"x","reply":"y","note":""}', "tool_invalid": "{}"}.get(
                    case, '{"reply":"abc","note":""}')
        data = answer(text, tool=tool or case == "tool")
        choice = data["choices"][0]
        msg = choice["message"]
        if case == "model":
            data["model"] = "wrong"
        if case == "no_model":
            del data["model"]
        if case == "foreign_alias":
            data["model"] = sol.MODEL + "-other"
        if case == "refusal":
            msg["refusal"] = "private-marker"
        if case == "length":
            choice["finish_reason"] = "length"
        if case == "multiple":
            data["choices"] *= 2
        if case == "role":
            msg["role"] = "user"
        if case == "wrong_tool":
            msg["tool_calls"][0]["function"]["name"] = "send"
        if case == "two_tools":
            msg["tool_calls"] *= 2
        return httpx.Response(200, json=data)
    result, model = provider(env, bad).generate("private-marker", "p", RefinedReply)
    assert result.reply == "old" and model == "original"
    calls, records = env
    assert [b["model"] for b in calls] == [sol.MODEL, "original"]
    assert "tools" not in calls[-1] and "response_format" in calls[-1]
    assert [k["ok"] for _, k in records] == [False, True]
    assert "private-marker" not in str(records) + caplog.text


@pytest.mark.parametrize("case", ["off", "unknown", "embedding", "other", "http", "query", "host", "provider",
                                  "protocol", "json_off", "schema"])
def test_closed(env, monkeypatch, case):
    class Local(BaseModel):
        reply: str
    if case in ("off", "unknown", "embedding", "other"):
        monkeypatch.setattr(settings, "ai_sol_routes", {"off": "", "unknown": "all_text,oops",
                            "embedding": "embedding", "other": "ticket_draft"}[case])
    if case == "provider":
        monkeypatch.setattr(settings, "llm_provider", "claude")
    if case == "protocol":
        monkeypatch.setattr(settings, "ai_sol_protocol", "unknown")
    base = {"http": "http://gateway.invalid", "query": BASE+"?id=1", "host": "https://other.invalid"}.get(case, BASE)
    if case in ("http", "query"):
        monkeypatch.setattr(settings, "llm_base_url", base)
    p = provider(env, lambda b: pytest.fail("unexpected request"), base, json_mode=case != "json_off")
    assert p.generate("s", "p", Local if case == "schema" else RefinedReply)[1] == "original"
    assert len(env[0]) == 1


@pytest.mark.parametrize("route", ["all_text", "suggest_image", "vision", ""])
def test_images(env, monkeypatch, route):
    monkeypatch.setattr(settings, "ai_sol_routes", route)
    text = json.dumps(sample(llm.SuggestionDraft.model_json_schema()))
    def send(body):
        env[0].append(body)
        assert body["messages"][-1]["content"][-1]["type"] == "image_url"
        return httpx.Response(200, json=answer(text, ECHO if body["model"] == sol.MODEL else "original"),
                              request=httpx.Request("POST", BASE))
    client = httpx.Client(transport=httpx.MockTransport(lambda req: send(json.loads(req.content))))
    p = llm.OpenAICompatibleProvider(BASE, "test", "original", client=client)
    _, model = p.draft("s", "p", [("image", "data:image/png;base64,AA==")])
    assert (model == ECHO) == (route == "suggest_image")
    monkeypatch.setattr(media, "image_data_url", lambda *a: "data:image/png;base64,AA==")
    monkeypatch.setattr(httpx, "post", lambda url, **kw: send(kw["json"]))
    assert (media._image(b"test", 10)[1] == ECHO) == (route == "vision")
    assert len(env[0]) == 2


@pytest.mark.parametrize("case", ["dedicated", "invalid", "timeout", "length"])
def test_vision_fallback(env, monkeypatch, case):
    if case == "dedicated":
        monkeypatch.setattr(settings, "vision_model", "dedicated")
    def send(url, **kw):
        model = kw["json"]["model"]
        env[0].append(model)
        if model == sol.MODEL and case == "timeout":
            raise httpx.ReadTimeout("timeout")
        data = answer("original text", model)
        if model == sol.MODEL:
            assert kw["timeout"] <= 5
            if case == "length":
                data["choices"][0]["finish_reason"] = "length"
            else:
                data["model"] = "other"
        return httpx.Response(200, json=data, request=httpx.Request("POST", BASE))
    monkeypatch.setattr(media, "image_data_url", lambda *a: "data:image/png;base64,AA==")
    monkeypatch.setattr(httpx, "post", send)
    assert media._image(b"test", 10)[0] == "original text"
    assert env[0] == (["dedicated"] if case == "dedicated" else [sol.MODEL, "original"])


def test_eval_label_and_disable(env, monkeypatch):
    assert sol.evaluation_label() == "gpt-6.2-sol / original"
    monkeypatch.setattr(settings, "ai_sol_routes", "")
    assert sol.evaluation_label() == "original"
    monkeypatch.setattr(settings, "llm_provider", "claude")
    assert sol.evaluation_label() == settings.claude_model


def test_only_one_candidate_on_original_format_retry(env):
    def send(req):
        body = json.loads(req.content)
        env[0].append(body["model"])
        if len(env[0]) < 3:
            return httpx.Response(200, json=answer("invalid", body["model"]))
        return httpx.Response(200, json=answer('{"reply":"old","note":""}', "original"))
    client = httpx.Client(transport=httpx.MockTransport(send))
    p = llm.OpenAICompatibleProvider(BASE, "test", "original", client=client)
    assert p.generate("s", "p", RefinedReply)[1] == "original"
    assert env[0] == [sol.MODEL, "original", "original"]


def test_both_unavailable(env, caplog):
    def send(req):
        env[0].append(json.loads(req.content)["model"])
        return httpx.Response(503)
    client = httpx.Client(transport=httpx.MockTransport(send))
    p = llm.OpenAICompatibleProvider(BASE, "test", "original", client=client)
    with usage.scope(is_eval=True), pytest.raises(llm.LLMError):
        p.generate("s", "p", RefinedReply)
    assert env[0] == [sol.MODEL, "original"]
    assert "route=refine eval=True reason=http_503 ok=False" in caplog.text


@pytest.mark.parametrize("field,value", [("relation", "unknown"), ("confidence", "HIGH"),
                                         ("reason", None), ("sensitive", "false")])
def test_no_lossy_review(field, value):
    from app.ai.auto_review import Assessment
    fields = sample(Assessment.model_json_schema())
    assert field in fields
    fields[field] = value
    with pytest.raises(ValueError):
        sol._parse(answer(json.dumps(fields))["choices"][0], Assessment, False)


@pytest.mark.parametrize("index", [True, 1.0, "1", -1, 0, None])
def test_invalid_nested_index(index):
    from app.ai.converge import Convergence
    fields = {"rounds": [{"round": index, "keep": False, "reason": "test"}]}
    with pytest.raises(ValueError):
        sol._parse(answer(json.dumps(fields))["choices"][0], Convergence, False)


@pytest.mark.parametrize("field", ["extra", "duplicate"])
def test_no_hidden_round(field):
    from app.ai.converge import Convergence
    item = {"round": 1, "keep": True, "reason": "test"}
    rows = [dict(item, hidden=True)] if field == "extra" else [item, item]
    with pytest.raises(ValueError):
        sol._parse(answer(json.dumps({"rounds": rows}))["choices"][0], Convergence, False)


@pytest.mark.parametrize("ref", ["", "E99", "E2", "[[E1]]", "E1 E2", "E1", "[e1]"])
def test_conflict_refs(env, monkeypatch, ref):
    from app.ai import auto_review
    from app.models import KnowledgeCandidate
    fields = dict(customer_specific=False, sensitive=False, sensitive_what="", messy=False, confidence="high",
                  relation="conflict", related=ref, reason="test")
    p = provider(env, lambda _: httpx.Response(200, json=answer(json.dumps(fields))))
    monkeypatch.setattr(auto_review, "get_provider", lambda: p)
    monkeypatch.setattr(auto_review, "_existing", lambda *_: [
        dict(ref="E1", kind="workbench", id="1", title="test", answer="[E99]")])
    cand = KnowledgeCandidate(title="test", question="[E2]", answer="test")
    assert auto_review.assess(None, cand) == "manual"
    assert cand.status == auto_review.C.PENDING and cand.auto_due_at is None
    valid = ref in ("E1", "[e1]")
    assert cand.auto_flags == (["conflict"] if valid else ["unsure"])
    assert env[1][0][1]["ok"] == valid and len(env[0]) == 1
    assert not usage.reference_ids()


@pytest.mark.parametrize("ref,state", [("E1", "duplicate"), ("", "auto"), ("E99", "manual"), (" ", "manual")])
def test_duplicate_refs(env, monkeypatch, ref, state):
    from types import SimpleNamespace
    from app.ai import auto_review
    from app.models import KnowledgeCandidate
    fields = dict(duplicate=ref, reason="test")
    p = provider(env, lambda _: httpx.Response(200, json=answer(json.dumps(fields))))
    monkeypatch.setattr(auto_review, "get_provider", lambda: p)
    entry = SimpleNamespace(candidate_id="1", question="test", answer="[E99]")
    monkeypatch.setattr(auto_review.similar, "related_knowledge", lambda *a, **kw: [(entry, 1)])
    cand = KnowledgeCandidate(id=uuid.uuid4(), title="test", question="[E99]", answer="test")
    assert auto_review._approve_unless_duplicate(None, cand, "test") == state
    assert env[1][0][1]["ok"] == (state != "manual")
    assert not usage.reference_ids()


@pytest.mark.parametrize("echo", [None, "unexpected-demo", "user@example.invalid", ["untrusted"]])
def test_unverified_model_accounting(env, echo, caplog):
    p = provider(env, lambda _: httpx.Response(200, json=answer("{}", echo)))
    assert p.generate("s", "p", RefinedReply)[1] == "original"
    (attempt, failed), (old, success) = env[1]
    assert attempt[1] == "unverified-model" and attempt[2:] == (9, 3, 6)
    assert not failed["ok"] and failed["error"] == "unexpected_model"
    assert old[1] == "original" and success["ok"]
    if echo:
        assert str(echo) not in str(env[1]) + caplog.text


def test_eval_reference_isolation(env):
    from app.ai.auto_review import Duplicate
    p = provider(env, lambda _: httpx.Response(200, json=answer('{"duplicate":"E2","reason":"test"}')))
    with usage.scope(is_eval=True, sol_refs=frozenset({"E1", "E2"})):
        assert p.generate("s", "p", Duplicate)[0].duplicate == "E2"
        with usage.scope(sol_refs=frozenset({"E1"})), pytest.raises(llm.InvalidSolReference):
            p.generate("s", "[E2]", Duplicate)
        assert usage.reference_ids() == {"E1", "E2"}
    assert not usage.reference_ids()


@pytest.mark.parametrize("configured,caller,steps,budgets,expected", [
    (60, None, [(18, "ok")], [30], ECHO),
    (60, None, [(61, "timeout")], [30], None),
    (60, None, [(30, "timeout"), (30, "length")], [30, 30], None),
    (90, None, [(30, "timeout"), (40, "ok")], [30, 60], "original"),
    (60, None, [(30, "timeout"), (30, "timeout")], [30, 30], None),
    (60, 25, [(12.5, "timeout"), (11, "ok")], [12.5, 12.5], "original"),
    (12, 90, [(6, "timeout"), (5, "ok")], [6, 6], "original"),
    (60, None, [(30, "timeout"), (8, "connect"), (20, "ok")], [30, 30, 21], "original"),
    (60, None, [(30, "timeout"), (29.5, "connect")], [30, 30], None),
    (60, None, [(30, "timeout"), (4, "length"), (25, "ok")], [30, 30, 26], "original"),
])
def test_vision_budget(env, monkeypatch, configured, caller, steps, budgets, expected):
    from types import SimpleNamespace
    elapsed = 0.0
    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds
    clock = SimpleNamespace(monotonic=lambda: elapsed, sleep=advance)
    monkeypatch.setattr(media, "time", clock)
    monkeypatch.setattr(sol, "time", clock)
    monkeypatch.setattr(settings, "vision_timeout", configured)
    monkeypatch.setattr(settings, "vision_retry_max_tokens", settings.vision_max_tokens * 2)
    monkeypatch.setattr(media, "image_data_url", lambda *args: "mock")
    calls = []
    def send(url, **kw):
        model = kw["json"]["model"]
        calls.append((model, kw["timeout"]))
        delay, outcome = steps[len(calls)-1]
        advance(delay)
        if outcome == "timeout":
            raise httpx.ReadTimeout("mock")
        if outcome == "connect":
            raise httpx.ConnectTimeout("mock")
        data = answer("ok", ECHO if model == sol.MODEL else model)
        if outcome == "length":
            data["choices"][0].update(message={"content": ""}, finish_reason="length")
        return httpx.Response(200, json=data, request=httpx.Request("POST", BASE))
    monkeypatch.setattr(httpx, "post", send)
    if expected is None:
        with pytest.raises(ValueError):
            media._image(b"test", caller)
    else:
        assert media._image(b"test", caller) == ("ok", expected)
    assert calls == [(sol.MODEL, budgets[0])] + [("original", b) for b in budgets[1:]]
    if not any(outcome == "connect" for _, outcome in steps):
        assert len(env[1]) == len(calls)
    if steps[0][0] == 61:  # 模拟网络阶段跨过预算，禁止再请求或虚记回退。
        assert len(calls) == 1
        return
    assert elapsed <= min(configured, caller if caller is not None else configured)


@pytest.mark.parametrize("route", ["suggest", "suggest_image", "round_query"])
def test_non_vision_cap(env, route):
    calls = []
    def send(url, **kw):
        calls.append(kw["timeout"])
        raise httpx.ReadTimeout("mock")
    sol.attempt(send, BASE, {}, route, {"messages": []}, 60, lambda: ("ok", "original"))
    assert calls == [8]


@pytest.mark.parametrize("configured,client_cap,steps,budgets,expected", [
    (60, 60, [(19, "ok")], [30], ECHO),
    (60, 60, [(61, "timeout")], [30], None),
    (60, 60, [(30, "timeout"), (30, "format")], [30, 30], None),
    (120, 120, [(28, "ok")], [30], ECHO),
    (60, 60, [(30, "timeout"), (21, "ok")], [30, 30], "original"),
    (60, 60, [(30, "timeout"), (30, "timeout")], [30, 30], None),
    (60, 60, [(30, "timeout"), (4, "connect"), (6, "format"), (18, "ok")], [30, 30, 25, 19], "original"),
    (60, 60, [(30, "timeout"), (29.5, "connect")], [30, 30], None),
    (60, 12, [(6, "timeout"), (6, "format")], [6, 6], None),
    (16, 60, [(8, "timeout"), (5, "ok")], [8, 8], "original"),
])
def test_issue_label_budget(env, monkeypatch, configured, client_cap, steps, budgets, expected):
    from types import SimpleNamespace
    from app.ai import net
    from app.metrics.labeling import IssueLabels

    elapsed = 0.0
    calls = []
    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds
    clock = SimpleNamespace(monotonic=lambda: elapsed, sleep=advance)
    for module in (net, sol, llm):
        monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(settings, "llm_timeout", configured)
    def send(url, **kw):
        model = kw["json"]["model"]
        calls.append((model, kw["timeout"]))
        delay, result = steps[len(calls)-1]
        advance(delay)
        if result == "timeout":
            raise httpx.ReadTimeout("mock")
        if result == "connect":
            raise httpx.ConnectError("mock")
        text = json.dumps(dict(feedback="neutral", feedback_reason="ok", issues=[]))
        data = answer("{" if result == "format" else text, ECHO if model == sol.MODEL else model)
        return httpx.Response(200, json=data, request=httpx.Request("POST", BASE))
    p = llm.OpenAICompatibleProvider(BASE, "test", "original", timeout=client_cap, client=SimpleNamespace(post=send))
    if expected is None:
        with pytest.raises(llm.LLMError):
            p.generate("s", "p", IssueLabels)
    else:
        assert p.generate("s", "p", IssueLabels)[1] == expected
    assert calls == [(sol.MODEL, budgets[0])] + [("original", b) for b in budgets[1:]]
    if not any(outcome == "connect" for _, outcome in steps):
        assert len(env[1]) == len(calls)
    if steps[0][0] == 61:  # 模拟网络阶段跨过预算，禁止再请求或虚记回退。
        assert len(calls) == 1
        return
    assert elapsed <= min(configured, client_cap)
