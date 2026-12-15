import os
import threading
import warnings
from urllib.parse import urlsplit, urlunsplit

from opentelemetry import metrics, trace
from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.logging import LoggingInstrumentor
from opentelemetry.logs import set_logger_provider
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import OTELResourceDetector, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

DEFAULT_SERVICE_NAME = "ai-assistant-demo"
DEFAULT_SERVICE_VERSION = "0.1.0"
DEFAULT_DEPLOYMENT_ENVIRONMENT = "local"

# Emit stable HTTP semantic conventions (http.request.method, http.server.request.duration).
os.environ.setdefault("OTEL_SEMCONV_STABILITY_OPT_IN", "http")
# No Splunk Observability Studio receiver was advertised or configured during
# instrumentation, so the conventional local OTLP/HTTP receiver is approved.
PREFLIGHT_APPROVED_LOCAL_OTLP_LOGS_ENDPOINT = "http://127.0.0.1:4318/v1/logs"


def _local_http_endpoint(endpoint):
    try:
        parsed = urlsplit(endpoint)
        approved = urlsplit(PREFLIGHT_APPROVED_LOCAL_OTLP_LOGS_ENDPOINT)
        return (
            parsed.scheme == approved.scheme == "http"
            and bool(parsed.hostname)
            and parsed.username is None
            and parsed.password is None
            and "?" not in endpoint
            and "#" not in endpoint
            and not any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in endpoint)
            and parsed.hostname in {"127.0.0.1", "localhost"}
            and (parsed.path or "/") == (approved.path or "/")
        )
    except ValueError:
        return False


def _skip_local_logs(reason):
    warnings.warn(f"local OTLP logs disabled: {reason}", RuntimeWarning)
    return None


def _http_logs_endpoint_from_base(endpoint):
    parsed = urlsplit(endpoint)
    path = parsed.path if parsed.path.endswith("/") else parsed.path + "/"
    return urlunsplit(parsed._replace(path=path + "v1/logs"))


def _use_default_local_log_export():
    configured = os.environ.get("OTEL_LOGS_EXPORTER")
    if configured is not None and configured.strip():
        return configured.strip().lower() == "otlp"
    return True


def _local_log_exporter():
    generic_protocol = (os.environ.get("OTEL_EXPORTER_OTLP_PROTOCOL") or "http/protobuf").strip().lower()
    protocol = (os.environ.get("OTEL_EXPORTER_OTLP_LOGS_PROTOCOL") or generic_protocol).strip().lower()
    if protocol != "http/protobuf":
        return _skip_local_logs("select the official exporter matching the configured logs protocol")
    if os.environ.get("OTEL_EXPORTER_OTLP_HEADERS", "").strip():
        return _skip_local_logs("move generic OTLP headers to trace/metric signal variables")
    endpoint = os.environ.get("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT", "").strip()
    if not endpoint:
        generic_endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
        if generic_protocol == protocol and generic_endpoint:
            try:
                endpoint = _http_logs_endpoint_from_base(generic_endpoint)
            except ValueError:
                return _skip_local_logs("invalid generic logs endpoint")
        else:
            endpoint = PREFLIGHT_APPROVED_LOCAL_OTLP_LOGS_ENDPOINT
    if not _local_http_endpoint(endpoint):
        return _skip_local_logs("logs endpoint is not a local OTLP/HTTP receiver")
    return OTLPLogExporter(endpoint=endpoint)


def _application_resource():
    return Resource.create(
        {
            "service.name": DEFAULT_SERVICE_NAME,
            "service.version": DEFAULT_SERVICE_VERSION,
            "deployment.environment.name": DEFAULT_DEPLOYMENT_ENVIRONMENT,
            **OTELResourceDetector().detect().attributes,
        }
    )


def configure_opentelemetry():
    """Register one provider per signal and return (install_logging_bridge, shutdown)."""
    if os.environ.get("OTEL_SDK_DISABLED", "").strip().lower() == "true" or isinstance(
        trace.get_tracer_provider(), TracerProvider
    ):
        # Disabled SDK, or an embedding process (such as the test suite) already owns the providers.
        return (lambda: None), (lambda: None)

    log_exporter = _local_log_exporter() if _use_default_local_log_export() else None
    resource = _application_resource()

    tracer_provider = TracerProvider(resource=resource)
    tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    meter_provider = MeterProvider(
        resource=resource,
        metric_readers=[PeriodicExportingMetricReader(OTLPMetricExporter())],
    )
    logger_provider = None
    if log_exporter is not None:
        logger_provider = LoggerProvider(resource=resource)
        logger_provider.add_log_record_processor(BatchLogRecordProcessor(log_exporter))

    trace.set_tracer_provider(tracer_provider)
    metrics.set_meter_provider(meter_provider)
    if logger_provider is not None:
        set_logger_provider(logger_provider)

    logging_instrumentor = None
    shutdown_lock = threading.Lock()
    shutdown_complete = False

    def install_logging_bridge():
        nonlocal logging_instrumentor
        if logger_provider is None or logging_instrumentor is not None:
            return
        logging_instrumentor = LoggingInstrumentor()
        logging_instrumentor.instrument(set_logging_format=False, inject_trace_context=True)

    def shutdown():
        nonlocal shutdown_complete
        with shutdown_lock:
            if shutdown_complete:
                return
            shutdown_complete = True
            actions = []
            if logging_instrumentor is not None:
                actions.append(("logging bridge", logging_instrumentor.uninstrument))
            if logger_provider is not None:
                actions.append(("log provider", logger_provider.shutdown))
            actions.extend((("meter provider", meter_provider.shutdown), ("tracer provider", tracer_provider.shutdown)))
            failures = []
            for owner, action in actions:
                try:
                    action()
                except Exception as exc:
                    failures.append((owner, exc))
            if failures:
                owners = ", ".join(owner for owner, _ in failures)
                raise RuntimeError(f"OpenTelemetry shutdown failed for: {owners}") from failures[0][1]

    return install_logging_bridge, shutdown
