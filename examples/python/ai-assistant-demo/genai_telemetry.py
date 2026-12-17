import functools
import json
import os
import re
import time
from typing import Any, Callable

from fastapi import HTTPException
from opentelemetry import metrics, trace
from opentelemetry.trace import SpanKind, Status, StatusCode

tracer = trace.get_tracer("ai_assistant_demo.genai")
meter = metrics.get_meter("ai_assistant_demo.genai")

CONTENT_LIMIT_CHARS = 1024
_DURATION_BUCKETS = [0.01, 0.02, 0.04, 0.08, 0.16, 0.32, 0.64, 1.28, 2.56, 5.12, 10.24, 20.48, 40.96, 81.92]
_INFERENCE_BUCKETS = [0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60]
_REDACTIONS = [
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+"), "Bearer [REDACTED]"),
    (re.compile(r"\b(?:sk|pk|api|key|tok)[-_][A-Za-z0-9_-]{8,}\b"), "[REDACTED_KEY]"),
    (re.compile(r"(?i)\b(password|passwd|secret|token|api[_-]?key)\s*[:=]\s*\S+"), r"\1=[REDACTED]"),
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "[REDACTED_EMAIL]"),
    (re.compile(r"\b\d{9,}\b"), "[REDACTED_NUMBER]"),
]

operation_duration = meter.create_histogram(
    "gen_ai.client.operation.duration",
    unit="s",
    description="GenAI operation duration.",
    explicit_bucket_boundaries_advisory=_DURATION_BUCKETS,
)
inference_duration = meter.create_histogram(
    "gen_ai.client.inference.duration",
    unit="s",
    description="GenAI client inference operation duration.",
    explicit_bucket_boundaries_advisory=_INFERENCE_BUCKETS,
)
input_tokens = meter.create_counter(
    "gen_ai.client.inference.usage.input_tokens",
    unit="{token}",
    description="The number of input (prompt) tokens used.",
)
output_tokens = meter.create_counter(
    "gen_ai.client.inference.usage.output_tokens",
    unit="{token}",
    description="The number of output (completion) tokens used.",
)
time_to_first_chunk = meter.create_histogram(
    "gen_ai.client.inference.time_to_first_chunk",
    unit="s",
    description="Time from stream start until the first answer chunk is sent.",
    explicit_bucket_boundaries_advisory=_INFERENCE_BUCKETS,
)
context_utilization = meter.create_histogram(
    "assistant.context.utilization",
    unit="1",
    description="Fraction of the context window used by a provider request.",
    explicit_bucket_boundaries_advisory=[0.1, 0.25, 0.5, 0.75, 0.9, 1.0],
)
response_truncations = meter.create_counter(
    "assistant.response.truncations",
    unit="{response}",
    description="Provider responses truncated because of context pressure.",
)
stream_active = meter.create_up_down_counter(
    "assistant.stream.active", unit="{stream}", description="Open SSE answer streams."
)
stream_duration = meter.create_histogram(
    "assistant.stream.duration",
    unit="s",
    description="SSE answer stream duration by outcome.",
    explicit_bucket_boundaries_advisory=_DURATION_BUCKETS,
)
feedback_export_records = meter.create_counter(
    "assistant.feedback.export.records", unit="{record}", description="Feedback records exported."
)
feedback_export_duration = meter.create_histogram(
    "assistant.feedback.export.duration",
    unit="s",
    description="Feedback export duration by outcome.",
    explicit_bucket_boundaries_advisory=_DURATION_BUCKETS,
)


def capture_content() -> bool:
    return os.environ.get("OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT", "true").strip().lower() != "false"


def redact(value: str) -> str:
    for pattern, replacement in _REDACTIONS:
        value = pattern.sub(replacement, value)
    if len(value) > CONTENT_LIMIT_CHARS:
        value = value[:CONTENT_LIMIT_CHARS] + "...[truncated]"
    return value


def _json(value: Any) -> str:
    return redact(json.dumps(value, separators=(",", ":"), default=str))


def _messages(messages: list[dict[str, Any]]) -> str:
    bounded = []
    for message in messages:
        parts = []
        for part in message["parts"]:
            part = dict(part)
            if "content" in part:
                part["content"] = redact(part["content"])
            if "response" in part:
                part["response"] = _json(part["response"])
            parts.append(part)
        bounded.append({**message, "parts": parts})
    return json.dumps(bounded, separators=(",", ":"))


def _set_content(span: trace.Span, key: str, messages: list[dict[str, Any]]) -> None:
    if capture_content():
        span.set_attribute(key, _messages(messages))


def _user_message(prompt: str) -> dict[str, Any]:
    return {"role": "user", "parts": [{"type": "text", "content": prompt}]}


def _assistant_message(text: str, finish_reason: str) -> dict[str, Any]:
    return {"role": "assistant", "parts": [{"type": "text", "content": text}], "finish_reason": finish_reason}


def error_type(exc: BaseException) -> str:
    classified = getattr(exc, "genai_error_type", None)
    if classified:
        return classified
    if isinstance(exc, HTTPException) and exc.status_code == 413:
        return "context_length_exceeded"
    return type(exc).__name__


def _fail(span: trace.Span, attributes: dict[str, Any], kind: str, exc: BaseException) -> None:
    attributes["error.type"] = kind
    span.set_attribute("error.type", kind)
    span.set_status(Status(StatusCode.ERROR, kind))
    span.record_exception(exc)


def workflow_span(workflow_name: str) -> Callable:
    """Instrument an assistant turn coroutine taking a ChatRequest and returning the turn dict."""

    def decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        async def wrapper(request, *args, **kwargs):
            metric_attributes = {"gen_ai.operation.name": "invoke_workflow", "gen_ai.workflow.name": workflow_name}
            started = time.perf_counter()
            with tracer.start_as_current_span(
                f"invoke_workflow {workflow_name}",
                kind=SpanKind.INTERNAL,
                attributes={**metric_attributes, "gen_ai.conversation.id": request.session_id},
                record_exception=False,
                set_status_on_exception=False,
            ) as span:
                _set_content(span, "gen_ai.input.messages", [_user_message(request.prompt)])
                try:
                    turn = await func(request, *args, **kwargs)
                except BaseException as exc:
                    _fail(span, metric_attributes, error_type(exc), exc)
                    raise
                finally:
                    operation_duration.record(time.perf_counter() - started, metric_attributes)
                span.set_attributes(
                    {
                        "gen_ai.provider.name": turn["provider"],
                        "gen_ai.request.model": turn["model"],
                        "assistant.tool.call_count": turn["tool_call_count"],
                        "assistant.tool.error_count": turn["tool_error_count"],
                        "assistant.llm.call_count": 1,
                    }
                )
                _set_content(span, "gen_ai.output.messages", [_assistant_message(turn["answer"], turn["finish_reason"])])
                return turn

        return wrapper

    return decorator


def tool_span(func: Callable) -> Callable:
    """Instrument a tool coroutine called as func(name, prompt)."""

    @functools.wraps(func)
    async def wrapper(name: str, prompt: str):
        metric_attributes = {"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": name}
        started = time.perf_counter()
        with tracer.start_as_current_span(
            f"execute_tool {name}",
            kind=SpanKind.INTERNAL,
            attributes={**metric_attributes, "gen_ai.tool.type": "function"},
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            if capture_content():
                span.set_attribute("gen_ai.tool.call.arguments", _json({"prompt": prompt}))
            try:
                result = await func(name, prompt)
            except BaseException as exc:
                _fail(span, metric_attributes, "tool_error", exc)
                raise
            finally:
                operation_duration.record(time.perf_counter() - started, metric_attributes)
            if capture_content():
                span.set_attribute("gen_ai.tool.call.result", _json(result))
            return result

    return wrapper


def chat_span(provider: str, model: str, context_usage: Callable, context_limit: int) -> Callable:
    """Instrument a provider coroutine called as func(prompt, tool_results) returning ProviderResult."""

    def decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        async def wrapper(prompt: str, tool_results: list[dict[str, Any]]):
            metric_attributes = {
                "gen_ai.operation.name": "chat",
                "gen_ai.provider.name": provider,
                "gen_ai.request.model": model,
            }
            context_tokens, utilization = context_usage(prompt, tool_results)
            started = time.perf_counter()
            with tracer.start_as_current_span(
                f"chat {model}",
                kind=SpanKind.CLIENT,
                attributes={
                    **metric_attributes,
                    "assistant.context.tokens": context_tokens,
                    "assistant.context.limit_tokens": context_limit,
                    "assistant.context.utilization": round(utilization, 3),
                },
                record_exception=False,
                set_status_on_exception=False,
            ) as span:
                _set_content(
                    span,
                    "gen_ai.input.messages",
                    [_user_message(prompt)]
                    + [
                        {"role": "tool", "parts": [{"type": "tool_call_response", "response": result}]}
                        for result in tool_results
                    ],
                )
                context_utilization.record(utilization, metric_attributes)
                try:
                    result = await func(prompt, tool_results)
                except BaseException as exc:
                    kind = error_type(exc)
                    if kind == "RuntimeError":
                        kind = "provider_error"
                    exc.genai_error_type = kind
                    _fail(span, metric_attributes, kind, exc)
                    raise
                finally:
                    inference_duration.record(time.perf_counter() - started, metric_attributes)
                span.set_attributes(
                    {
                        "gen_ai.response.model": model,
                        "gen_ai.usage.input_tokens": result.input_tokens,
                        "gen_ai.usage.output_tokens": result.output_tokens,
                        "gen_ai.response.finish_reasons": [result.finish_reason],
                        "assistant.response.truncated": result.truncated,
                    }
                )
                _set_content(span, "gen_ai.output.messages", [_assistant_message(result.text, result.finish_reason)])
                usage_attributes = {**metric_attributes, "gen_ai.response.model": model, "gen_ai.token.modality": "text"}
                if result.input_tokens > 0:
                    input_tokens.add(result.input_tokens, usage_attributes)
                if result.output_tokens > 0:
                    output_tokens.add(result.output_tokens, usage_attributes)
                if result.truncated:
                    response_truncations.add(1, metric_attributes)
                return result

        return wrapper

    return decorator
