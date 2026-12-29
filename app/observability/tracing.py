"""OpenTelemetry distributed tracing setup for local JSONL/SQLite and GCP Cloud Trace."""

from __future__ import annotations

import json
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from google.adk.telemetry.setup import OTelHooks, maybe_set_otel_providers
from google.adk.telemetry.sqlite_span_exporter import SqliteSpanExporter
from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import (
    SimpleSpanProcessor,
    SpanExporter,
    SpanExportResult,
)
from opentelemetry.trace import Span, Tracer

from app.adapters.pii import PiiScrubber
from app.config import AppSettings


class JsonlSpanExporter(SpanExporter):
    """Thread-safe OpenTelemetry exporter that writes PII-scrubbed spans as JSON lines."""

    def __init__(self, output_path: Path, scrubber: PiiScrubber) -> None:
        self._output_path = output_path
        self._output_path.parent.mkdir(parents=True, exist_ok=True)
        self._scrubber = scrubber
        self._lock = threading.Lock()

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        lines: list[str] = []
        for span in spans:
            ctx = span.get_span_context()
            parent = span.parent
            start_ns = span.start_time or 0
            end_ns = span.end_time or start_ns
            raw_attrs = dict(span.attributes or {})
            record = {
                "name": span.name,
                "trace_id": f"{ctx.trace_id:032x}",
                "span_id": f"{ctx.span_id:016x}",
                "parent_span_id": f"{parent.span_id:016x}" if parent is not None else None,
                "start_time_ns": start_ns,
                "end_time_ns": end_ns,
                "duration_ms": round((end_ns - start_ns) / 1_000_000, 3),
                "status": span.status.status_code.name,
                "attributes": self._scrubber.scrub_data(raw_attrs),
            }
            lines.append(json.dumps(record, default=str))

        if lines:
            with self._lock, self._output_path.open("a", encoding="utf-8") as handle:
                handle.write("\n".join(lines) + "\n")
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        return None


def set_safe_span_attributes(
    span: Span,
    scrubber: PiiScrubber,
    attributes: dict[str, Any],
) -> None:
    """Attach PII-scrubbed scalar attributes to an OpenTelemetry span."""
    for key, raw_value in attributes.items():
        if raw_value is None:
            continue
        cleaned = scrubber.scrub_data(raw_value)
        if isinstance(cleaned, (str, bool, int, float)):
            span.set_attribute(key, cleaned)
        else:
            serialized = json.dumps(cleaned, default=str)
            span.set_attribute(key, scrubber.scrub_text(serialized[:1024]).text)


def configure_tracing(
    settings: AppSettings,
    scrubber: PiiScrubber,
    *,
    extra_exporters: Sequence[SpanExporter] = (),
    register_globally: bool = True,
) -> tuple[TracerProvider, Tracer]:
    """Build an OpenTelemetry TracerProvider for local exporters and optional Cloud Trace."""
    resource = Resource.create(
        {
            "service.name": settings.app_name,
            "service.version": settings.app_version,
            "deployment.environment": settings.environment,
        }
    )
    processors = []

    if settings.trace_jsonl_path is not None:
        processors.append(
            SimpleSpanProcessor(JsonlSpanExporter(settings.trace_jsonl_path, scrubber))
        )
    if settings.enable_sqlite_trace_exporter:
        settings.ensure_local_directories()
        processors.append(
            SimpleSpanProcessor(SqliteSpanExporter(db_path=str(settings.trace_db_path)))
        )
    for exporter in extra_exporters:
        processors.append(SimpleSpanProcessor(exporter))

    if settings.enable_cloud_trace:
        from google.adk.telemetry.google_cloud import get_gcp_exporters

        gcp_hooks = get_gcp_exporters(enable_cloud_tracing=True)
        processors.extend(gcp_hooks.span_processors)

    if register_globally and processors:
        maybe_set_otel_providers(
            otel_hooks_to_setup=[OTelHooks(span_processors=list(processors))],
            otel_resource=resource,
        )
        global_provider = trace.get_tracer_provider()
        if isinstance(global_provider, TracerProvider):
            return global_provider, global_provider.get_tracer(
                settings.app_name, settings.app_version
            )

    provider = TracerProvider(resource=resource)
    for processor in processors:
        provider.add_span_processor(processor)
    return provider, provider.get_tracer(settings.app_name, settings.app_version)
