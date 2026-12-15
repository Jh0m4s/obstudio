import os
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

SERVICE_ROOT = Path(__file__).resolve().parents[1]


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _Receiver(ThreadingHTTPServer):
    def __init__(self):
        self.requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(handler):
                body = handler.rfile.read(int(handler.headers.get("Content-Length", 0)))
                self.requests.append((handler.path, body))
                handler.send_response(200)
                handler.send_header("Content-Type", "application/x-protobuf")
                handler.end_headers()

            def log_message(handler, *_args):
                pass

        super().__init__(("127.0.0.1", _free_port()), Handler)


def _run_app(extra_env):
    receiver = _Receiver()
    threading.Thread(target=receiver.serve_forever, daemon=True).start()
    app_port = _free_port()
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("OTEL_")
    }
    env.update(
        {
            "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{receiver.server_address[1]}",
            "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
            "OTEL_METRIC_EXPORT_INTERVAL": "500",
            "OTEL_BSP_SCHEDULE_DELAY": "100",
            **extra_env,
        }
    )
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(app_port)],
        cwd=SERVICE_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        base = f"http://127.0.0.1:{app_port}"
        for _ in range(100):
            try:
                if httpx.get(f"{base}/health").status_code == 200:
                    break
            except httpx.TransportError:
                time.sleep(0.1)
        else:
            pytest.fail("app did not start")
        assert httpx.post(f"{base}/v1/chat", json={"prompt": "tool_error runtime check"}, timeout=10).status_code == 200
    finally:
        process.send_signal(signal.SIGTERM)
        output, _ = process.communicate(timeout=20)
        receiver.shutdown()
    return receiver.requests, output


def test_exports_traces_metrics_and_correlated_logs_to_configured_port():
    requests, output = _run_app({})
    paths = {path for path, _ in requests}
    assert {"/v1/traces", "/v1/metrics", "/v1/logs"} <= paths, output
    assert "tool failed" in output

    span_names = set()
    services = set()
    for path, body in requests:
        if path == "/v1/traces":
            export = ExportTraceServiceRequest.FromString(body)
            for resource_spans in export.resource_spans:
                services.update(
                    attr.value.string_value for attr in resource_spans.resource.attributes if attr.key == "service.name"
                )
                for scope_spans in resource_spans.scope_spans:
                    span_names.update(span.name for span in scope_spans.spans)
    assert services == {"ai-assistant-demo"}
    versions = {
        attr.value.string_value
        for path, body in requests
        if path == "/v1/traces"
        for resource_spans in ExportTraceServiceRequest.FromString(body).resource_spans
        for attr in resource_spans.resource.attributes
        if attr.key in {"service.version", "deployment.environment.name"}
    }
    assert versions == {"0.1.0", "local"}
    assert {"POST /v1/chat", "invoke_workflow build_turn", "chat demo-gpt-4o-mini", "execute_tool lookup_customer"} <= span_names

    tool_failures = []
    for path, body in requests:
        if path == "/v1/logs":
            for resource_logs in ExportLogsServiceRequest.FromString(body).resource_logs:
                for scope_logs in resource_logs.scope_logs:
                    tool_failures.extend(
                        record for record in scope_logs.log_records if record.body.string_value == "tool failed"
                    )
    assert len(tool_failures) == 1
    attributes = {attr.key: attr.value.string_value for attr in tool_failures[0].attributes}
    assert attributes["tool"] == "lookup_customer" and attributes["error"] == "RuntimeError"
    assert any(tool_failures[0].trace_id) and any(tool_failures[0].span_id)


def test_logs_exporter_none_disables_only_log_export():
    requests, output = _run_app({"OTEL_LOGS_EXPORTER": "none"})
    paths = {path for path, _ in requests}
    assert "/v1/logs" not in paths
    assert {"/v1/traces", "/v1/metrics"} <= paths
    assert "tool failed" in output
