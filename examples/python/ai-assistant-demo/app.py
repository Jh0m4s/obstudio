import asyncio
import json
import logging
import random
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from opentelemetry import metrics, trace
from opentelemetry.metrics import Observation
from opentelemetry.trace import SpanKind, Status, StatusCode
from pydantic import BaseModel, Field

from otel_setup import configure_telemetry, redact_and_truncate, shutdown_telemetry

logger = logging.getLogger("ai_assistant_demo")
logging.basicConfig(level=logging.INFO)

PROVIDER_NAME = "demo-provider"
MODEL_NAME = "demo-gpt-4o-mini"
AGENT_NAME = "ai-assistant"
FEEDBACK_DESTINATION = "demo-warehouse"

CONTEXT_LIMIT_TOKENS = 4096
TOKEN_LIMIT_ERROR_THRESHOLD = 3800
active_streams: dict[str, float] = {}
feedback_queue: list[dict[str, Any]] = []


class _Instruments:
    def __init__(self, meter: metrics.Meter) -> None:
        self.inference_duration = meter.create_histogram(
            "gen_ai.client.inference.duration",
            unit="s",
            description="Duration of GenAI provider inference calls",
        )
        self.input_tokens = meter.create_counter(
            "gen_ai.client.inference.usage.input_tokens",
            unit="{token}",
            description="Input tokens consumed by GenAI inference calls",
        )
        self.output_tokens = meter.create_counter(
            "gen_ai.client.inference.usage.output_tokens",
            unit="{token}",
            description="Output tokens produced by GenAI inference calls",
        )
        self.time_to_first_token = meter.create_histogram(
            "gen_ai.client.inference.time_to_first_token",
            unit="s",
            description="Time from stream start to first streamed token",
        )
        self.turn_duration = meter.create_histogram(
            "ai_assistant.turn.duration",
            unit="s",
            description="End-to-end duration of an AI assistant turn",
        )
        self.context_budget_ratio = meter.create_histogram(
            "ai_assistant.context.budget_ratio",
            unit="1",
            description="Fraction of context window consumed by prompt and tool results",
        )
        self.context_truncated = meter.create_counter(
            "ai_assistant.context.truncated",
            unit="{truncation}",
            description="Number of provider responses truncated due to context pressure",
        )
        self.context_limit_errors = meter.create_counter(
            "ai_assistant.context.limit_errors",
            unit="{error}",
            description="Number of requests rejected for exceeding context token limit",
        )
        self.tool_calls = meter.create_counter(
            "ai_assistant.tool.calls",
            unit="{call}",
            description="Tool executions by tool name and outcome",
        )
        self.tool_duration = meter.create_histogram(
            "ai_assistant.tool.duration",
            unit="s",
            description="Duration of individual tool executions",
        )
        self.stream_outcomes = meter.create_counter(
            "ai_assistant.stream.outcomes",
            unit="{stream}",
            description="SSE stream outcomes (completed, detached, error)",
        )
        self.feedback_received = meter.create_counter(
            "ai_assistant.feedback.received",
            unit="{record}",
            description="Feedback submissions queued by rating",
        )
        self.feedback_export_duration = meter.create_histogram(
            "ai_assistant.feedback.export.duration",
            unit="s",
            description="Duration of feedback warehouse export batches",
        )
        self.feedback_export_records = meter.create_counter(
            "ai_assistant.feedback.export.records",
            unit="{record}",
            description="Number of feedback records exported to destination",
        )
        self.feedback_export_outcomes = meter.create_counter(
            "ai_assistant.feedback.export.outcomes",
            unit="{export}",
            description="Feedback export attempts by destination and outcome",
        )

        meter.create_observable_gauge(
            "ai_assistant.streams.active",
            callbacks=[self._observe_active_streams],
            unit="{stream}",
            description="Current number of active SSE streams",
        )
        meter.create_observable_gauge(
            "ai_assistant.streams.oldest_age",
            callbacks=[self._observe_oldest_stream_age],
            unit="s",
            description="Age in seconds of the oldest active SSE stream",
        )
        meter.create_observable_gauge(
            "ai_assistant.feedback.queue_depth",
            callbacks=[self._observe_feedback_queue_depth],
            unit="{record}",
            description="Current number of queued feedback records awaiting export",
        )

    @staticmethod
    def _observe_active_streams(_options: Any) -> list[Observation]:
        return [Observation(len(active_streams))]

    @staticmethod
    def _observe_oldest_stream_age(_options: Any) -> list[Observation]:
        now = time.time()
        oldest = max((now - started for started in active_streams.values()), default=0.0)
        return [Observation(round(oldest, 3))]

    @staticmethod
    def _observe_feedback_queue_depth(_options: Any) -> list[Observation]:
        return [Observation(len(feedback_queue))]


_instruments: _Instruments | None = None


def init_instruments(meter: metrics.Meter | None = None) -> _Instruments:
    global _instruments
    active_meter = meter or metrics.get_meter("ai_assistant_demo", "0.1.0")
    _instruments = _Instruments(active_meter)
    return _instruments


def _get_instruments() -> _Instruments:
    if _instruments is None:
        return init_instruments()
    return _instruments


def _get_tracer() -> trace.Tracer:
    return trace.get_tracer("ai_assistant_demo", "0.1.0")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_instruments()
    try:
        yield
    finally:
        shutdown_telemetry()


app = FastAPI(title="AI Assistant Demo", lifespan=lifespan)
configure_telemetry(app)


class ChatRequest(BaseModel):
    prompt: str = Field(min_length=1)
    session_id: str = "demo-session"
    tools: list[str] = Field(default_factory=lambda: ["search_docs", "lookup_customer"])
    stream: bool = False


class FeedbackRequest(BaseModel):
    session_id: str
    rating: int = Field(ge=1, le=5)
    comment: str = ""


@dataclass
class ProviderResult:
    text: str
    input_tokens: int
    output_tokens: int
    finish_reason: str
    truncated: bool


def _estimate_tokens(text: str) -> int:
    return max(1, len(text.split()) * 2)


def _context_usage(prompt: str, tool_results: list[dict[str, Any]]) -> tuple[int, float]:
    prompt_tokens = _estimate_tokens(prompt)
    tool_tokens = sum(_estimate_tokens(json.dumps(result)) for result in tool_results)
    used = prompt_tokens + tool_tokens + 256
    return used, min(1.0, used / CONTEXT_LIMIT_TOKENS)


async def run_tool(name: str, prompt: str) -> dict[str, Any]:
    instruments = _get_instruments()
    started = time.perf_counter()
    with _get_tracer().start_as_current_span(
        f"execute_tool {name}",
        kind=SpanKind.INTERNAL,
        attributes={
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.tool.name": name,
            "gen_ai.tool.call.arguments": json.dumps({"prompt": redact_and_truncate(prompt, 128)}),
        },
    ) as span:
        try:
            await asyncio.sleep(random.uniform(0.02, 0.08))
            if "tool_error" in prompt and name == "lookup_customer":
                raise RuntimeError("lookup dependency failed")
            if name == "search_docs":
                result = {"tool": name, "matches": 3, "top_score": 0.91}
            elif name == "lookup_customer":
                result = {"tool": name, "tier": "enterprise", "region": "us0"}
            else:
                result = {"tool": name, "status": "unknown_tool"}
            elapsed = time.perf_counter() - started
            result["duration_ms"] = round(elapsed * 1000, 2)
            span.set_attribute("gen_ai.tool.call.result", redact_and_truncate(json.dumps(result)))
            instruments.tool_calls.add(1, {"gen_ai.tool.name": name, "outcome": "success"})
            instruments.tool_duration.record(elapsed, {"gen_ai.tool.name": name, "outcome": "success"})
            return result
        except Exception as exc:
            elapsed = time.perf_counter() - started
            span.record_exception(exc)
            span.set_attribute("error.type", "tool_error")
            span.set_status(Status(StatusCode.ERROR, str(exc)))
            instruments.tool_calls.add(
                1, {"gen_ai.tool.name": name, "outcome": "error", "error.type": "tool_error"}
            )
            instruments.tool_duration.record(elapsed, {"gen_ai.tool.name": name, "outcome": "error"})
            raise


async def call_provider(prompt: str, tool_results: list[dict[str, Any]]) -> ProviderResult:
    instruments = _get_instruments()
    context_tokens, usage = _context_usage(prompt, tool_results)
    started = time.perf_counter()
    base_attrs = {
        "gen_ai.operation.name": "chat",
        "gen_ai.provider.name": PROVIDER_NAME,
        "gen_ai.request.model": MODEL_NAME,
    }
    with _get_tracer().start_as_current_span(
        f"chat {MODEL_NAME}",
        kind=SpanKind.CLIENT,
        attributes={
            **base_attrs,
            "gen_ai.response.model": MODEL_NAME,
            "gen_ai.input.messages": json.dumps(
                [{"role": "user", "content": redact_and_truncate(prompt)}]
            ),
            "ai_assistant.context.tokens": context_tokens,
            "ai_assistant.context.budget_ratio": round(usage, 3),
        },
    ) as span:
        try:
            await asyncio.sleep(random.uniform(0.05, 0.16))
            if "provider_error" in prompt:
                raise RuntimeError("provider unavailable")
            if context_tokens > TOKEN_LIMIT_ERROR_THRESHOLD or "too_long" in prompt:
                raise HTTPException(status_code=413, detail="context token limit exceeded")
            truncated = usage > 0.75 or "truncate" in prompt
            output = "I found relevant metadata, checked tools, and prepared a short answer."
            if truncated:
                output = output[:48]
            output_tokens = _estimate_tokens(output)
            finish_reason = "length" if truncated else "stop"
            elapsed = time.perf_counter() - started

            span.set_attribute("gen_ai.usage.input_tokens", context_tokens)
            span.set_attribute("gen_ai.usage.output_tokens", output_tokens)
            span.set_attribute("gen_ai.response.finish_reasons", [finish_reason])
            span.set_attribute(
                "gen_ai.output.messages",
                json.dumps([{"role": "assistant", "content": redact_and_truncate(output)}]),
            )

            instruments.inference_duration.record(elapsed, base_attrs)
            instruments.input_tokens.add(
                context_tokens, {**base_attrs, "gen_ai.token.modality": "text"}
            )
            instruments.output_tokens.add(
                output_tokens, {**base_attrs, "gen_ai.token.modality": "text"}
            )
            if truncated:
                instruments.context_truncated.add(1, {"gen_ai.request.model": MODEL_NAME})

            return ProviderResult(
                text=output,
                input_tokens=context_tokens,
                output_tokens=output_tokens,
                finish_reason=finish_reason,
                truncated=truncated,
            )
        except HTTPException as exc:
            elapsed = time.perf_counter() - started
            error_type = "context_length_exceeded" if exc.status_code == 413 else "provider_error"
            span.record_exception(exc)
            span.set_attribute("error.type", error_type)
            span.set_status(Status(StatusCode.ERROR, exc.detail))
            instruments.inference_duration.record(elapsed, {**base_attrs, "error.type": error_type})
            if exc.status_code == 413:
                instruments.context_limit_errors.add(1, {"gen_ai.request.model": MODEL_NAME})
            raise
        except Exception as exc:
            elapsed = time.perf_counter() - started
            span.record_exception(exc)
            span.set_attribute("error.type", "provider_error")
            span.set_status(Status(StatusCode.ERROR, str(exc)))
            instruments.inference_duration.record(
                elapsed, {**base_attrs, "error.type": "provider_error"}
            )
            raise


async def build_turn(request: ChatRequest) -> dict[str, Any]:
    instruments = _get_instruments()
    started = time.perf_counter()
    with _get_tracer().start_as_current_span(
        f"invoke_agent {AGENT_NAME}",
        kind=SpanKind.INTERNAL,
        attributes={
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": AGENT_NAME,
            "gen_ai.conversation.id": request.session_id,
            "gen_ai.input.messages": json.dumps(
                [{"role": "user", "content": redact_and_truncate(request.prompt)}]
            ),
        },
    ) as span:
        tool_results = []
        tool_errors = []
        for tool_name in request.tools:
            try:
                tool_results.append(await run_tool(tool_name, request.prompt))
            except Exception as exc:
                logger.warning(
                    "tool failed", extra={"tool": tool_name, "error": type(exc).__name__}
                )
                tool_errors.append({"tool": tool_name, "error": type(exc).__name__})

        context_tokens, context_budget = _context_usage(request.prompt, tool_results)
        instruments.context_budget_ratio.record(
            round(context_budget, 3), {"gen_ai.request.model": MODEL_NAME}
        )

        try:
            provider = await call_provider(request.prompt, tool_results)
        except Exception as exc:
            elapsed = time.perf_counter() - started
            span.record_exception(exc)
            span.set_status(Status(StatusCode.ERROR, str(exc)))
            instruments.turn_duration.record(
                elapsed, {"gen_ai.agent.name": AGENT_NAME, "outcome": "error"}
            )
            raise

        elapsed = time.perf_counter() - started
        span.set_attribute("ai_assistant.tool_call_count", len(request.tools))
        span.set_attribute("ai_assistant.tool_error_count", len(tool_errors))
        span.set_attribute("ai_assistant.context.budget_ratio", round(context_budget, 3))
        span.set_attribute(
            "gen_ai.output.messages",
            json.dumps([{"role": "assistant", "content": redact_and_truncate(provider.text)}]),
        )
        instruments.turn_duration.record(
            elapsed, {"gen_ai.agent.name": AGENT_NAME, "outcome": "success"}
        )

        return {
            "session_id": request.session_id,
            "message_id": uuid.uuid4().hex,
            "answer": provider.text,
            "provider": PROVIDER_NAME,
            "model": MODEL_NAME,
            "finish_reason": provider.finish_reason,
            "truncated": provider.truncated,
            "input_tokens": provider.input_tokens,
            "output_tokens": provider.output_tokens,
            "context_tokens": context_tokens,
            "context_budget": round(context_budget, 3),
            "tool_call_count": len(request.tools),
            "tool_error_count": len(tool_errors),
            "tool_results": tool_results,
            "tool_errors": tool_errors,
            "duration_ms": round(elapsed * 1000, 2),
        }


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/v1/chat")
async def chat(request: ChatRequest) -> dict[str, Any]:
    if request.stream:
        raise HTTPException(status_code=400, detail="use /v1/chat/stream for streaming")
    return await build_turn(request)


@app.post("/v1/chat/stream")
async def chat_stream(request: ChatRequest) -> StreamingResponse:
    stream_id = uuid.uuid4().hex
    active_streams[stream_id] = time.time()
    instruments = _get_instruments()

    async def events():
        stream_started = time.perf_counter()
        first_token_recorded = False
        with _get_tracer().start_as_current_span(
            f"chat.stream {MODEL_NAME}",
            kind=SpanKind.INTERNAL,
            attributes={
                "gen_ai.operation.name": "chat",
                "gen_ai.provider.name": PROVIDER_NAME,
                "gen_ai.request.model": MODEL_NAME,
                "gen_ai.conversation.id": request.session_id,
                "ai_assistant.stream.id": stream_id,
            },
        ) as span:
            try:
                yield f"event: connected\ndata: {json.dumps({'stream_id': stream_id})}\n\n"
                turn = await build_turn(request)
                words = turn["answer"].split()
                for index, word in enumerate(words):
                    await asyncio.sleep(0.03)
                    if not first_token_recorded:
                        ttft = time.perf_counter() - stream_started
                        instruments.time_to_first_token.record(
                            ttft,
                            {
                                "gen_ai.provider.name": PROVIDER_NAME,
                                "gen_ai.request.model": MODEL_NAME,
                            },
                        )
                        span.set_attribute("ai_assistant.stream.ttft_seconds", round(ttft, 4))
                        first_token_recorded = True
                    yield f"event: token\ndata: {json.dumps({'index': index, 'text': word})}\n\n"
                span.set_attribute("ai_assistant.stream.token_chunks", len(words))
                instruments.stream_outcomes.add(1, {"outcome": "completed"})
                yield f"event: done\ndata: {json.dumps(turn)}\n\n"
            except asyncio.CancelledError:
                span.set_attribute("error.type", "stream_detached")
                instruments.stream_outcomes.add(1, {"outcome": "detached"})
                logger.info("stream detached", extra={"stream_id": stream_id})
                raise
            except Exception as exc:
                span.record_exception(exc)
                span.set_attribute("error.type", "stream_error")
                span.set_status(Status(StatusCode.ERROR, str(exc)))
                instruments.stream_outcomes.add(1, {"outcome": "error"})
                logger.exception(
                    "stream failed", extra={"stream_id": stream_id, "error": type(exc).__name__}
                )
                yield f"event: error\ndata: {json.dumps({'error': type(exc).__name__})}\n\n"
            finally:
                active_streams.pop(stream_id, None)

    return StreamingResponse(events(), media_type="text/event-stream")


@app.get("/v1/streams")
async def streams() -> dict[str, Any]:
    now = time.time()
    oldest_age = max((now - started for started in active_streams.values()), default=0.0)
    return {"active": len(active_streams), "oldest_age_seconds": round(oldest_age, 3)}


@app.post("/v1/feedback")
async def feedback(request: FeedbackRequest) -> dict[str, Any]:
    instruments = _get_instruments()
    record = request.model_dump()
    record["received_at"] = time.time()
    feedback_queue.append(record)
    instruments.feedback_received.add(1, {"rating": str(request.rating)})
    return {"queued": len(feedback_queue)}


@app.post("/v1/feedback/export")
async def export_feedback() -> dict[str, Any]:
    instruments = _get_instruments()
    started = time.perf_counter()
    with _get_tracer().start_as_current_span(
        f"feedback.export {FEEDBACK_DESTINATION}",
        kind=SpanKind.CLIENT,
        attributes={"feedback.destination": FEEDBACK_DESTINATION},
    ) as span:
        await asyncio.sleep(random.uniform(0.03, 0.12))
        if random.random() < 0.08:
            elapsed = time.perf_counter() - started
            span.set_attribute("error.type", "destination_error")
            span.set_status(Status(StatusCode.ERROR, "feedback destination failed"))
            instruments.feedback_export_outcomes.add(
                1, {"destination": FEEDBACK_DESTINATION, "outcome": "error"}
            )
            instruments.feedback_export_duration.record(
                elapsed, {"destination": FEEDBACK_DESTINATION, "outcome": "error"}
            )
            logger.error("feedback export destination failed")
            raise HTTPException(status_code=502, detail="feedback destination failed")
        exported = len(feedback_queue)
        feedback_queue.clear()
        elapsed = time.perf_counter() - started
        span.set_attribute("feedback.records_exported", exported)
        instruments.feedback_export_records.add(exported, {"destination": FEEDBACK_DESTINATION})
        instruments.feedback_export_outcomes.add(
            1, {"destination": FEEDBACK_DESTINATION, "outcome": "success"}
        )
        instruments.feedback_export_duration.record(
            elapsed, {"destination": FEEDBACK_DESTINATION, "outcome": "success"}
        )
        return {
            "records_exported": exported,
            "destination": FEEDBACK_DESTINATION,
            "duration_ms": round(elapsed * 1000, 2),
        }
