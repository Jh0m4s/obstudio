import asyncio
import json

import pytest
from fastapi.testclient import TestClient
from opentelemetry.trace import SpanKind, StatusCode

import app as demo


@pytest.fixture
def client():
    with TestClient(demo.app, raise_server_exceptions=False) as test_client:
        yield test_client


def _by_name(exporter):
    return {span.name: span for span in exporter.get_finished_spans()}


def _points(reader, name):
    data = reader.get_metrics_data()
    points = []
    for resource_metrics in data.resource_metrics if data else []:
        for scope_metrics in resource_metrics.scope_metrics:
            for metric in scope_metrics.metrics:
                if metric.name == name:
                    points.extend(metric.data.data_points)
    return points


def _sum(reader, name, **attributes):
    total = 0
    for point in _points(reader, name):
        if all(point.attributes.get(key) == value for key, value in attributes.items()):
            total += getattr(point, "value", None) if hasattr(point, "value") else point.count
    return total


def test_chat_turn_trace_shape(client, spans):
    response = client.post("/v1/chat", json={"prompt": "summarize metadata health", "session_id": "s-1"})
    assert response.status_code == 200
    body = response.json()
    named = _by_name(spans)
    server = named["POST /v1/chat"]
    workflow = named["invoke_workflow build_turn"]
    chat = named["chat demo-gpt-4o-mini"]
    tools = [named["execute_tool search_docs"], named["execute_tool lookup_customer"]]

    assert server.kind == SpanKind.SERVER and server.attributes["http.route"] == "/v1/chat"
    assert workflow.parent.span_id == server.context.span_id
    assert workflow.attributes["gen_ai.operation.name"] == "invoke_workflow"
    assert workflow.attributes["gen_ai.workflow.name"] == "build_turn"
    assert workflow.attributes["gen_ai.conversation.id"] == "s-1"
    assert workflow.attributes["assistant.tool.call_count"] == 2
    assert json.loads(workflow.attributes["gen_ai.output.messages"])[0]["parts"][0]["content"] == body["answer"]

    assert chat.kind == SpanKind.CLIENT and chat.parent.span_id == workflow.context.span_id
    assert chat.attributes["gen_ai.provider.name"] == "demo-provider"
    assert chat.attributes["gen_ai.request.model"] == "demo-gpt-4o-mini"
    assert chat.attributes["gen_ai.response.model"] == "demo-gpt-4o-mini"
    assert chat.attributes["gen_ai.usage.input_tokens"] == body["input_tokens"]
    assert chat.attributes["gen_ai.usage.output_tokens"] == body["output_tokens"]
    assert chat.attributes["gen_ai.response.finish_reasons"] == ("stop",)
    assert chat.attributes["assistant.context.tokens"] == body["context_tokens"]
    input_messages = json.loads(chat.attributes["gen_ai.input.messages"])
    assert [message["role"] for message in input_messages] == ["user", "tool", "tool"]

    for tool in tools:
        assert tool.parent.span_id == workflow.context.span_id
        assert tool.attributes["gen_ai.operation.name"] == "execute_tool"
        assert tool.attributes["gen_ai.tool.type"] == "function"
        assert "gen_ai.tool.call.result" in tool.attributes
    assert workflow.status.status_code == StatusCode.UNSET


def test_provider_error_marks_chat_and_workflow(client, spans):
    response = client.post("/v1/chat", json={"prompt": "provider_error now"})
    assert response.status_code == 500
    named = _by_name(spans)
    chat = named["chat demo-gpt-4o-mini"]
    workflow = named["invoke_workflow build_turn"]
    for span in (chat, workflow):
        assert span.status.status_code == StatusCode.ERROR
        assert span.attributes["error.type"] == "provider_error"
        assert "gen_ai.output.messages" not in span.attributes
    assert "gen_ai.usage.input_tokens" not in chat.attributes


def test_context_limit_rejection(client, spans):
    response = client.post("/v1/chat", json={"prompt": "too_long request"})
    assert response.status_code == 413
    chat = _by_name(spans)["chat demo-gpt-4o-mini"]
    assert chat.attributes["error.type"] == "context_length_exceeded"
    assert "gen_ai.usage.output_tokens" not in chat.attributes


def test_truncation_signal(client, spans, metric_reader):
    before = _sum(metric_reader, "assistant.response.truncations")
    response = client.post("/v1/chat", json={"prompt": "truncate this answer"})
    assert response.status_code == 200 and response.json()["truncated"] is True
    chat = _by_name(spans)["chat demo-gpt-4o-mini"]
    assert chat.attributes["gen_ai.response.finish_reasons"] == ("length",)
    assert chat.attributes["assistant.response.truncated"] is True
    assert _sum(metric_reader, "assistant.response.truncations") == before + 1
    assert _points(metric_reader, "assistant.context.utilization")


def test_tool_error_keeps_turn_successful(client, spans):
    response = client.post("/v1/chat", json={"prompt": "tool_error lookup"})
    assert response.status_code == 200 and response.json()["tool_error_count"] == 1
    named = _by_name(spans)
    failed = named["execute_tool lookup_customer"]
    assert failed.status.status_code == StatusCode.ERROR
    assert failed.attributes["error.type"] == "tool_error"
    assert "gen_ai.tool.call.result" not in failed.attributes
    assert named["execute_tool search_docs"].status.status_code == StatusCode.UNSET
    assert named["invoke_workflow build_turn"].status.status_code == StatusCode.UNSET


def test_content_is_redacted_and_bounded(client, spans):
    prompt = "api_key=supersecret123 contact jane@example.com " + "word " * 600
    assert client.post("/v1/chat", json={"prompt": prompt}).status_code == 200
    for span in spans.get_finished_spans():
        for value in span.attributes.values():
            if isinstance(value, str):
                assert "supersecret123" not in value and "jane@example.com" not in value
    content = json.loads(_by_name(spans)["invoke_workflow build_turn"].attributes["gen_ai.input.messages"])
    assert len(content[0]["parts"][0]["content"]) <= demo.genai_telemetry.CONTENT_LIMIT_CHARS + len("...[truncated]")


def test_genai_metrics_are_low_cardinality(client, metric_reader):
    client.post("/v1/chat", json={"prompt": "metrics please", "session_id": "unique-session-123"})
    durations = _points(metric_reader, "gen_ai.client.operation.duration")
    operations = {point.attributes["gen_ai.operation.name"] for point in durations}
    assert operations == {"execute_tool", "invoke_workflow"}
    inference = _points(metric_reader, "gen_ai.client.inference.duration")
    assert {point.attributes["gen_ai.operation.name"] for point in inference} == {"chat"}
    assert all(point.attributes["gen_ai.provider.name"] for point in inference)
    for name in ("gen_ai.client.inference.usage.input_tokens", "gen_ai.client.inference.usage.output_tokens"):
        usage = _points(metric_reader, name)
        assert usage and all(point.value > 0 for point in usage)
        assert {point.attributes["gen_ai.token.modality"] for point in usage} == {"text"}
        assert all("gen_ai.token.type" not in point.attributes for point in usage)
    assert not _points(metric_reader, "gen_ai.client.token.usage")
    data = metric_reader.get_metrics_data()
    for resource_metrics in data.resource_metrics:
        for scope_metrics in resource_metrics.scope_metrics:
            for metric in scope_metrics.metrics:
                for point in metric.data.data_points:
                    assert "unique-session-123" not in point.attributes.values()
                    assert "gen_ai.conversation.id" not in point.attributes


@pytest.mark.parametrize(("prompt", "outcome"), [("stream hello", "completed"), ("provider_error stream", "error")])
def test_stream_outcomes(client, spans, metric_reader, prompt, outcome):
    before = _sum(metric_reader, "assistant.stream.duration", **{"assistant.stream.outcome": outcome})
    with client.stream("POST", "/v1/chat/stream", json={"prompt": prompt}) as response:
        text = "".join(response.iter_text())
    assert ("event: done" if outcome == "completed" else "event: error") in text
    assert _sum(metric_reader, "assistant.stream.duration", **{"assistant.stream.outcome": outcome}) == before + 1
    assert _sum(metric_reader, "assistant.stream.active") == 0
    assert _by_name(spans)["POST /v1/chat/stream"].attributes["assistant.stream.outcome"] == outcome
    if outcome == "completed":
        assert _points(metric_reader, "gen_ai.client.inference.time_to_first_chunk")


def test_stream_cancellation(metric_reader):
    before = _sum(metric_reader, "assistant.stream.duration", **{"assistant.stream.outcome": "cancelled"})

    async def run():
        response = await demo.chat_stream(demo.ChatRequest(prompt="cancel me"))
        first_chunk = asyncio.Event()

        async def consume():
            async for _chunk in response.body_iterator:
                first_chunk.set()

        task = asyncio.create_task(consume())
        await first_chunk.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert _sum(metric_reader, "assistant.stream.duration", **{"assistant.stream.outcome": "cancelled"}) == before + 1
    assert _sum(metric_reader, "assistant.stream.active") == 0
    assert demo.active_streams == {}


def test_feedback_export_success_and_failure(client, metric_reader, monkeypatch):
    destination = {"assistant.feedback.destination": "demo-warehouse"}
    demo.feedback_queue.clear()
    client.post("/v1/feedback", json={"session_id": "s", "rating": 5})
    client.post("/v1/feedback", json={"session_id": "s", "rating": 4})
    assert _sum(metric_reader, "assistant.feedback.queue.depth") == 2

    monkeypatch.setattr(demo.random, "random", lambda: 0.0)
    failures = _sum(metric_reader, "assistant.feedback.export.duration", **{"assistant.feedback.export.outcome": "failure"})
    assert client.post("/v1/feedback/export").status_code == 502
    assert len(demo.feedback_queue) == 2
    assert _sum(metric_reader, "assistant.feedback.export.duration", **{"assistant.feedback.export.outcome": "failure"}) == failures + 1

    monkeypatch.setattr(demo.random, "random", lambda: 0.99)
    exported = _sum(metric_reader, "assistant.feedback.export.records", **destination)
    response = client.post("/v1/feedback/export")
    assert response.status_code == 200 and response.json()["records_exported"] == 2
    assert _sum(metric_reader, "assistant.feedback.export.records", **destination) == exported + 2
    assert _sum(metric_reader, "assistant.feedback.queue.depth") == 0


def test_all_routes_have_server_spans(client, spans):
    client.get("/health")
    client.get("/v1/streams")
    server_spans = [span for span in spans.get_finished_spans() if span.kind == SpanKind.SERVER]
    assert {"/health", "/v1/streams"} <= {span.attributes.get("http.route") for span in server_spans}
    for span in server_spans:
        assert span.attributes["http.request.method"] == "GET"
        assert span.attributes["http.response.status_code"] == 200


def test_http_server_duration_metric(client, metric_reader):
    client.get("/health")
    routes = {point.attributes.get("http.route") for point in _points(metric_reader, "http.server.request.duration")}
    assert "/health" in routes
