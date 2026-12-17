import logging
import os
import re
from typing import Any

from fastapi import FastAPI
from opentelemetry import logs, metrics, trace
from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.logging import LoggingInstrumentor
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

DEFAULT_SERVICE_NAME = "ai-assistant-demo"
DEFAULT_OTLP_ENDPOINT = "http://127.0.0.1:4318"

_REDACT_PATTERNS = [
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]+"),
    re.compile(r"(?i)(api[_-]?key\s*[:=]\s*)\S+"),
    re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"),
]

_configured = False
_tracer_provider: TracerProvider | None = None
_meter_provider: MeterProvider | None = None
_logger_provider: LoggerProvider | None = None


def redact_and_truncate(text: str, max_len: int = 256) -> str:
    sanitized = text
    for pattern in _REDACT_PATTERNS:
        if pattern.groups:
            sanitized = pattern.sub(r"\1[REDACTED]", sanitized)
        else:
            sanitized = pattern.sub("[REDACTED]", sanitized)
    if len(sanitized) > max_len:
        return sanitized[: max_len - 3] + "..."
    return sanitized


def _build_resource() -> Resource:
    service_name = os.getenv("OTEL_SERVICE_NAME", DEFAULT_SERVICE_NAME)
    environment = os.getenv("OTEL_DEPLOYMENT_ENVIRONMENT", "local")
    return Resource.create(
        {
            "service.name": service_name,
            "service.version": "0.1.0",
            "deployment.environment.name": environment,
        }
    )


def configure_telemetry(app: FastAPI) -> None:
    global _configured, _tracer_provider, _meter_provider, _logger_provider
    if _configured:
        return
    if (
        os.getenv("OTEL_SDK_DISABLED", "").lower() in {"1", "true", "yes"}
        or os.getenv("AI_ASSISTANT_DISABLE_AUTO_OTEL", "").lower() in {"1", "true", "yes"}
    ):
        _configured = True
        return

    endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", DEFAULT_OTLP_ENDPOINT).rstrip("/")
    export_interval_ms = int(os.getenv("OTEL_METRIC_EXPORT_INTERVAL", "5000"))
    resource = _build_resource()

    _tracer_provider = TracerProvider(resource=resource)
    _tracer_provider.add_span_processor(
        BatchSpanProcessor(OTLPSpanExporter(endpoint=f"{endpoint}/v1/traces"))
    )
    trace.set_tracer_provider(_tracer_provider)

    metric_reader = PeriodicExportingMetricReader(
        OTLPMetricExporter(endpoint=f"{endpoint}/v1/metrics"),
        export_interval_millis=export_interval_ms,
    )
    _meter_provider = MeterProvider(resource=resource, metric_readers=[metric_reader])
    metrics.set_meter_provider(_meter_provider)

    _logger_provider = LoggerProvider(resource=resource)
    _logger_provider.add_log_record_processor(
        BatchLogRecordProcessor(OTLPLogExporter(endpoint=f"{endpoint}/v1/logs"))
    )
    logs.set_logger_provider(_logger_provider)

    LoggingInstrumentor().instrument(set_logging_format=True)

    FastAPIInstrumentor.instrument_app(
        app,
        tracer_provider=_tracer_provider,
        meter_provider=_meter_provider,
    )
    _configured = True


def shutdown_telemetry() -> None:
    global _configured, _tracer_provider, _meter_provider, _logger_provider
    if _logger_provider is not None:
        _logger_provider.shutdown()
        _logger_provider = None
    if _meter_provider is not None:
        _meter_provider.shutdown()
        _meter_provider = None
    if _tracer_provider is not None:
        _tracer_provider.shutdown()
        _tracer_provider = None
    _configured = False
