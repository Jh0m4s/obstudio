import logging
import os
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from opentelemetry import logs, metrics, trace
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.logging.handler import LoggingHandler
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

os.environ["AI_ASSISTANT_DISABLE_AUTO_OTEL"] = "true"

import app as demo_app  # noqa: E402


@pytest.fixture(scope="module")
def telemetry_harness():
    span_exporter = InMemorySpanExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(span_exporter))
    trace.set_tracer_provider(tracer_provider)

    metric_reader = InMemoryMetricReader()
    meter_provider = MeterProvider(metric_readers=[metric_reader])
    metrics.set_meter_provider(meter_provider)

    log_exporter = InMemoryLogRecordExporter()
    logger_provider = LoggerProvider()
    logger_provider.add_log_record_processor(SimpleLogRecordProcessor(log_exporter))
    logs.set_logger_provider(logger_provider)

    log_handler = LoggingHandler(level=logging.INFO, logger_provider=logger_provider)
    logging.getLogger("ai_assistant_demo").addHandler(log_handler)

    FastAPIInstrumentor.instrument_app(
        demo_app.app,
        tracer_provider=tracer_provider,
        meter_provider=meter_provider,
    )
    demo_app.init_instruments(meter_provider.get_meter("ai_assistant_demo", "0.1.0"))

    client = TestClient(demo_app.app)
    yield {
        "client": client,
        "spans": span_exporter,
        "metrics": metric_reader,
        "logs": log_exporter,
    }

    logging.getLogger("ai_assistant_demo").removeHandler(log_handler)
    FastAPIInstrumentor.uninstrument_app(demo_app.app)


def _metric_names(metric_reader: InMemoryMetricReader) -> dict[str, list]:
    data = metric_reader.get_metrics_data()
    out: dict[str, list] = {}
    if data is None:
        return out
    for rm in data.resource_metrics:
        for sm in rm.scope_metrics:
            for m in sm.metrics:
                out.setdefault(m.name, []).extend(m.data.data_points)
    return out


def test_health_and_http_instrumentation(telemetry_harness):
    telemetry_harness["spans"].clear()
    resp = telemetry_harness["client"].get("/health")
    assert resp.status_code == 200
    spans = telemetry_harness["spans"].get_finished_spans()
    http_spans = [s for s in spans if s.attributes.get("http.route") == "/health"]
    assert http_spans, "Expected FastAPI server span with http.route=/health"


def test_genai_chat_success_spans_and_metrics(telemetry_harness):
    telemetry_harness["spans"].clear()
    resp = telemetry_harness["client"].post(
        "/v1/chat",
        json={
            "session_id": "test-session",
            "prompt": "summarize metadata for user@example.com",
            "tools": ["search_docs", "lookup_customer"],
        },
    )
    assert resp.status_code == 200
    spans = telemetry_harness["spans"].get_finished_spans()
    names = [s.name for s in spans]
    assert "invoke_agent ai-assistant" in names
    assert "execute_tool search_docs" in names
    assert "execute_tool lookup_customer" in names
    assert "chat demo-gpt-4o-mini" in names

    chat_span = next(s for s in spans if s.name == "chat demo-gpt-4o-mini")
    assert chat_span.attributes["gen_ai.provider.name"] == "demo-provider"
    assert chat_span.attributes["gen_ai.request.model"] == "demo-gpt-4o-mini"
    assert chat_span.attributes["gen_ai.usage.input_tokens"] > 0
    assert chat_span.attributes["gen_ai.usage.output_tokens"] > 0
    assert list(chat_span.attributes["gen_ai.response.finish_reasons"]) == ["stop"]
    assert "user@example.com" not in chat_span.attributes["gen_ai.input.messages"]
    assert "[REDACTED]" in chat_span.attributes["gen_ai.input.messages"]

    m = _metric_names(telemetry_harness["metrics"])
    for expected in [
        "gen_ai.client.inference.duration",
        "gen_ai.client.inference.usage.input_tokens",
        "gen_ai.client.inference.usage.output_tokens",
        "ai_assistant.turn.duration",
        "ai_assistant.context.budget_ratio",
        "ai_assistant.tool.calls",
        "ai_assistant.tool.duration",
    ]:
        assert expected in m, f"Missing metric {expected}"


def test_genai_chat_truncated(telemetry_harness):
    telemetry_harness["spans"].clear()
    resp = telemetry_harness["client"].post(
        "/v1/chat",
        json={"session_id": "test-trunc", "prompt": "please truncate this response"},
    )
    assert resp.status_code == 200
    spans = telemetry_harness["spans"].get_finished_spans()
    chat_span = next(s for s in spans if s.name == "chat demo-gpt-4o-mini")
    assert list(chat_span.attributes["gen_ai.response.finish_reasons"]) == ["length"]
    m = _metric_names(telemetry_harness["metrics"])
    assert "ai_assistant.context.truncated" in m


def test_genai_tool_error_and_correlated_log(telemetry_harness):
    telemetry_harness["spans"].clear()
    telemetry_harness["logs"].clear()
    resp = telemetry_harness["client"].post(
        "/v1/chat",
        json={"session_id": "test-tool-err", "prompt": "trigger tool_error on customer"},
    )
    assert resp.status_code == 200
    assert resp.json()["tool_error_count"] == 1
    spans = telemetry_harness["spans"].get_finished_spans()
    tool_span = next(s for s in spans if s.name == "execute_tool lookup_customer")
    assert tool_span.status.status_code == StatusCode.ERROR
    assert tool_span.attributes["error.type"] == "tool_error"

    logs = telemetry_harness["logs"].get_finished_logs()
    assert any(
        "tool failed" in str(lr.log_record.body) and lr.log_record.trace_id != 0
        for lr in logs
    )


def test_genai_provider_limit_error(telemetry_harness):
    telemetry_harness["spans"].clear()
    resp = telemetry_harness["client"].post(
        "/v1/chat",
        json={"session_id": "test-limit", "prompt": "too_long context"},
    )
    assert resp.status_code == 413
    spans = telemetry_harness["spans"].get_finished_spans()
    chat_span = next(s for s in spans if s.name == "chat demo-gpt-4o-mini")
    assert chat_span.status.status_code == StatusCode.ERROR
    assert chat_span.attributes["error.type"] == "context_length_exceeded"
    m = _metric_names(telemetry_harness["metrics"])
    assert "ai_assistant.context.limit_errors" in m


def test_stream_telemetry(telemetry_harness):
    telemetry_harness["spans"].clear()
    with telemetry_harness["client"].stream(
        "POST",
        "/v1/chat/stream",
        json={"session_id": "test-stream", "prompt": "stream answer", "tools": ["search_docs"]},
    ) as resp:
        assert resp.status_code == 200
        lines = list(resp.iter_lines())
    assert any("event: done" in line for line in lines)
    spans = telemetry_harness["spans"].get_finished_spans()
    assert any(s.name == "chat.stream demo-gpt-4o-mini" for s in spans)
    m = _metric_names(telemetry_harness["metrics"])
    assert "gen_ai.client.inference.time_to_first_token" in m
    assert "ai_assistant.stream.outcomes" in m
    assert "ai_assistant.streams.active" in m
    assert "ai_assistant.streams.oldest_age" in m


def test_feedback_queue_and_export(telemetry_harness):
    demo_app.feedback_queue.clear()
    telemetry_harness["spans"].clear()
    telemetry_harness["logs"].clear()

    r1 = telemetry_harness["client"].post(
        "/v1/feedback",
        json={"session_id": "fb-1", "rating": 5, "comment": "great"},
    )
    assert r1.status_code == 200

    with patch("app.random.random", return_value=0.01):
        r_fail = telemetry_harness["client"].post("/v1/feedback/export")
        assert r_fail.status_code == 502

    with patch("app.random.random", return_value=0.99):
        r_ok = telemetry_harness["client"].post("/v1/feedback/export")
        assert r_ok.status_code == 200
        assert r_ok.json()["records_exported"] == 1

    spans = telemetry_harness["spans"].get_finished_spans()
    export_spans = [s for s in spans if s.name == "feedback.export demo-warehouse"]
    assert len(export_spans) == 2
    assert any(s.status.status_code == StatusCode.ERROR for s in export_spans)

    logs = telemetry_harness["logs"].get_finished_logs()
    assert any(
        "feedback export destination failed" in str(lr.log_record.body)
        and lr.log_record.trace_id != 0
        for lr in logs
    )

    m = _metric_names(telemetry_harness["metrics"])
    for expected in [
        "ai_assistant.feedback.queue_depth",
        "ai_assistant.feedback.received",
        "ai_assistant.feedback.export.duration",
        "ai_assistant.feedback.export.records",
        "ai_assistant.feedback.export.outcomes",
    ]:
        assert expected in m, f"Missing metric {expected}"
