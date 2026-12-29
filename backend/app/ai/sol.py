"""企业 Chat Completions 的可选路由。复用当前服务端通道，每个业务调用最多尝试一次。"""
import json
import logging
import time
from urllib.parse import urlsplit

import httpx

from app.ai import usage
from app.config import settings

MODEL = "gpt-6.2-sol"
UNVERIFIED = "unverified-model"
CONFIRMED = {MODEL, "gpt-6.2-sol-2026-11-17"}
# 显式列举，新增场景和任意同名外部结构不自动切换。
SCHEMAS = {
    "ai.llm": ("SuggestionDraft",),
    "ai.suggest": ("RoundQuery",),
    "ai.converge": ("Convergence",),
    "ai.refine": ("RefinedReply",),
    "ai.reflow": ("Judgement",),
    "ai.auto_review": ("Assessment", "Followup", "Correction", "Duplicate"),
    "ai.evaluate": ("Verdict", "QuestionVerdict"),
    "ai.eval_refresh": ("QuestionCheck", "Redacted"),
    "ai.duty": ("DutyCheck",),
    "api.upgrades": ("AIOut",),
    "tickets.schemas": ("TicketPrefill", "TicketKnowledge", "SolutionDraft", "ReplyDraft", "ModuleGuess"),
    "popo_feedback": ("FeedbackIntent",),
    "metrics.labeling": ("IssueLabels",),
    "metrics.ledger_match": ("LedgerMatches", "Settlement"),
    "metrics.report_ai": ("MaintenanceNarrative",),
}
EXTRA = {"DutyCheck": "duty", "AIOut": "upgrade_prefill", "ModuleGuess": "ep_module", "Settlement": "ledger_match"}
TEXT = {EXTRA.get(n) or usage.PURPOSE_BY_SCHEMA[n] for names in SCHEMAS.values() for n in names}
log = logging.getLogger(__name__)


def enabled(route, url, model):
    if not settings.ai_sol_routes or settings.llm_provider != "openai_compatible":
        return False
    routes = {s.strip() for s in settings.ai_sol_routes.split(",")}
    if "all_text" in routes:
        routes.update(TEXT)
    if routes - TEXT - {"all_text", "vision", "suggest_image"} or route not in routes:
        return False
    if settings.ai_sol_protocol not in ("json", "tool") or model != settings.llm_model or not model or model in CONFIRMED:
        return False
    try:
        addr = urlsplit(url)
        return (url == settings.llm_base_url.rstrip("/") + "/chat/completions" and addr.scheme == "https"
                and bool(addr.hostname) and not (addr.username or addr.password or addr.query or addr.fragment))
    except ValueError:
        return False


def _unique(items):
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError
    return obj


def _indexes(values):
    if len(values) != len(set(values)) or any(index < 1 for index in values):
        raise ValueError


def _check_reference(schema, result):
    """只信调用方提供的编号集合，不从客户文字、模型内容或提示词中猜测。"""
    from app.ai.llm import InvalidSolReference

    if schema is None or schema.__module__ != "app.ai.auto_review":
        return
    if schema.__name__ == "Assessment":
        ref = result.related.strip().upper()
        required = result.relation != "none"
    elif schema.__name__ == "Duplicate":
        ref = result.duplicate.strip().upper()
        required = bool(result.duplicate)
    else:
        return
    if not required and not ref:
        return
    if ref.startswith("[") and ref.endswith("]"):
        ref = ref[1:-1]
    if not required or ref not in usage.reference_ids():
        raise InvalidSolReference("unverified knowledge reference")


def _parse(choice, schema, tool):
    msg = choice["message"]
    if msg.get("refusal") or msg.get("function_call") or msg.get("role") != "assistant":
        raise ValueError
    if tool:
        if choice["finish_reason"] != "tool_calls" or msg.get("content"):
            raise ValueError
        call, = msg["tool_calls"]
        if call["type"] != "function" or call["function"]["name"] != "return_result":
            raise ValueError
        text = call["function"]["arguments"]
    else:
        if choice["finish_reason"] != "stop" or msg.get("tool_calls"):
            raise ValueError
        text = msg["content"]
    if not isinstance(text, str) or not text.strip():
        raise ValueError
    if schema is None:
        return text.strip(), text
    fields = json.loads(text, object_pairs_hook=_unique)
    if not isinstance(fields, dict) or fields.keys() != schema.model_fields.keys():
        raise ValueError
    result = schema.model_validate_json(text, strict=True)
    # 旧模型的 before 验证器会宽松修正未知枚举和 null。目标响应不能依赖这种修正，
    # 包括嵌套默认值、额外属性以及 Python 中相等的 true / 1 / 1.0。
    canonical = result.model_dump(mode="json")
    if json.dumps(fields, sort_keys=True, allow_nan=False) != json.dumps(canonical, sort_keys=True, allow_nan=False):
        raise ValueError
    if schema.__name__ == "Convergence":
        _indexes([item.round for item in result.rounds])
    elif schema.__name__ == "LedgerMatches":
        _indexes([item.index for item in result.matches])
        if any(item.same_as is not None and item.same_as < 1 for item in result.matches):
            raise ValueError
    elif schema.__name__ == "IssueLabels":
        for issue in result.issues:
            _indexes(issue.message_refs)
    if schema.__name__ == "SuggestionDraft" and (not result.reply.strip() or not result.reason.strip()):
        raise ValueError
    return result, text


def attempt(post, url, headers, route, body, timeout, fallback, schema=None, *, deadline=None):
    from app.ai.llm import InvalidSolReference, LLMError, record_openai

    def check_budget():
        if deadline is not None and time.monotonic() >= deadline:
            if route == "vision":
                raise ValueError("识图等待预算已耗尽")
            raise LLMError("会话问题整理等待预算已耗尽")

    check_budget()
    started = time.monotonic()
    data = text = None
    model, error = UNVERIFIED, "invalid_response"
    try:
        tool = schema is not None and settings.ai_sol_protocol == "tool"
        payload = dict(body, model=MODEL)
        if tool:
            # 仅接收一种返回值，永不执行模型请求的动作。
            payload.pop("response_format", None)
            payload["tools"] = [{"type": "function", "function": {
                "name": "return_result", "parameters": schema.model_json_schema()}}]
            payload["tool_choice"] = {"type": "function", "function": {"name": "return_result"}}
            payload["parallel_tool_calls"] = False
        cap = 30.0 if route in ("vision", "issue_label") else 8.0
        response = post(url, headers=headers, json=payload, timeout=min(timeout, cap), follow_redirects=False)
        response.raise_for_status()
        data = response.json()
        echo = data.get("model") if isinstance(data, dict) else None
        if not isinstance(echo, str) or echo not in CONFIRMED:
            error = "unexpected_model"
            raise ValueError
        model = echo
        choice, = data["choices"]
        result, text = _parse(choice, schema, tool)
        _check_reference(schema, result)
        error = None
        return result, model
    except InvalidSolReference:
        error = "invalid_reference"
        raise
    except httpx.HTTPStatusError as exc:
        error = "http_" + str(exc.response.status_code)
    except httpx.HTTPError as exc:
        error = type(exc).__name__
    except Exception:
        # 结构异常、验证器错误等均交还原模型，不输出业务正文。
        pass
    finally:
        try:
            record_openai(route, model, data, body["messages"], text, started, error=error)
        except Exception:
            log.warning("AI usage unavailable route=%s", route)
    # 一次业务调用只记一次回退结果，不将原模型的格式重试重复计为回退。
    check_budget()
    ok = False
    try:
        result = fallback()
        _check_reference(schema, result[0])
        ok = True
        return result
    finally:
        log.warning("AI fallback route=%s eval=%s reason=%s ok=%s total_ms=%d",
                    route, usage.in_eval(), error, ok, int((time.monotonic() - started) * 1000))


def evaluation_label():
    """评测批次记录路由策略，逐次实际模型由 token_usage 给出。"""
    if settings.llm_provider != "openai_compatible":
        return settings.claude_model
    base = settings.llm_model
    url = settings.llm_base_url.rstrip("/") + "/chat/completions"
    if settings.llm_json_mode and any(enabled(k, url, base) for k in
                                      ("suggest", "suggest_image", "round_query", "eval_judge", "eval_question")):
        return f"{MODEL} / {base}"[:64]
    return base


def structured(provider, schema, images, headers, body):
    if not settings.ai_sol_routes or not headers or not provider.json_mode:
        return None
    name = schema.__name__
    module = schema.__module__
    if not module.startswith("app.") or name not in SCHEMAS.get(module[4:], ()):
        return None
    route = EXTRA.get(name) or usage.purpose_for(schema)
    if images:
        if route != "suggest":
            return None
        route = "suggest_image"
    if not enabled(route, provider.url, provider.model):
        return None
    if route == "issue_label":
        # 会话问题整理通常需要较长输出。首轮、连接退避及原模型格式重试共用原时限。
        budget = min(settings.llm_timeout, provider._timeout)
        deadline = time.monotonic() + budget
        return attempt(provider._client.post, provider.url, headers, route, body, budget / 2,
                       lambda: provider._original(schema, headers, body, route, deadline=deadline), schema,
                       deadline=deadline)
    return attempt(provider._client.post, provider.url, headers, route, body, settings.llm_timeout,
                   lambda: provider._original(schema, headers, body, route), schema)
