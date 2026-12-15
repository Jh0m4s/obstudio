.PHONY: sync dev load build test clean

sync:
	uv sync

OTEL_EXPORTER_OTLP_ENDPOINT ?= http://127.0.0.1:4318
OTEL_EXPORTER_OTLP_PROTOCOL ?= http/protobuf
OTEL_LOGS_EXPORTER ?= otlp
OTEL_METRIC_EXPORT_INTERVAL ?= 1000
OTEL_METRIC_EXPORT_TIMEOUT ?= 500
export OTEL_EXPORTER_OTLP_ENDPOINT OTEL_EXPORTER_OTLP_PROTOCOL OTEL_LOGS_EXPORTER OTEL_METRIC_EXPORT_INTERVAL OTEL_METRIC_EXPORT_TIMEOUT

dev: sync
	OTEL_SERVICE_NAME=ai-assistant-demo uv run uvicorn app:app --host 0.0.0.0 --port 8010 --reload

load: sync
	uv run python load_demo.py --base-url http://localhost:8010 --duration 60

build: test

test: sync
	uv run python -m compileall app.py genai_telemetry.py otel_setup.py load_demo.py
	uv run pytest -q tests

clean:
	rm -rf .venv __pycache__ .pytest_cache .observe
