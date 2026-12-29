"""Structured JSON logging powered by google-cloud-logging with active PII scrubbing."""

from __future__ import annotations

import logging
import sys
from datetime import UTC, datetime
from typing import Any, TextIO

from google.cloud.logging_v2.handlers import StructuredLogHandler
from opentelemetry import trace

from app.adapters.pii import PiiScrubber
from app.config import AppSettings


class PiiScrubbingLogFilter(logging.Filter):
    """Scrubs PII and secrets from log messages and structured json_fields before emission."""

    def __init__(self, scrubber: PiiScrubber) -> None:
        super().__init__()
        self._scrubber = scrubber

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = self._scrubber.scrub_text(record.msg).text
        if record.args:
            if isinstance(record.args, dict):
                record.args = self._scrubber.scrub_data(record.args)
            elif isinstance(record.args, tuple):
                record.args = tuple(self._scrubber.scrub_data(arg) for arg in record.args)
        json_fields = getattr(record, "json_fields", None)
        if json_fields is not None:
            record.json_fields = self._scrubber.scrub_data(json_fields)
        return True


def configure_structured_logging(
    settings: AppSettings,
    scrubber: PiiScrubber,
    *,
    logger_name: str = "blog_writer_agent",
    stream: TextIO | None = None,
) -> logging.Logger:
    """Create a logger emitting single-line Cloud Logging JSON records with PII redaction."""
    logger = logging.getLogger(logger_name)
    logger.setLevel(getattr(logging, settings.log_level, logging.INFO))
    logger.propagate = False

    # Replace any existing handler on reconfiguration (keeps tests isolated and idempotent).
    for existing in list(logger.handlers):
        logger.removeHandler(existing)

    handler = StructuredLogHandler(
        stream=stream or sys.stderr,
        labels={
            "service": settings.app_name,
            "environment": settings.environment,
            "version": settings.app_version,
        },
        project_id=settings.google_cloud_project,
    )
    handler.addFilter(PiiScrubbingLogFilter(scrubber))
    logger.addHandler(handler)
    return logger


def emit_structured_event(
    logger: logging.Logger,
    event_type: str,
    *,
    level: int = logging.INFO,
    project_id: str | None = None,
    span_context: trace.SpanContext | None = None,
    **fields: Any,
) -> None:
    """Emit a structured JSON log record linked to the active OpenTelemetry trace/span."""
    span_ctx = span_context
    if span_ctx is None:
        span = trace.get_current_span()
        span_ctx = span.get_span_context() if span is not None else None
    trace_field = ""
    span_id_field = ""
    trace_sampled = False

    if span_ctx is not None and span_ctx.is_valid:
        trace_hex = f"{span_ctx.trace_id:032x}"
        span_id_field = f"{span_ctx.span_id:016x}"
        trace_sampled = bool(span_ctx.trace_flags.sampled)
        trace_field = f"projects/{project_id}/traces/{trace_hex}" if project_id else trace_hex

    payload = {
        "event_type": event_type,
        "recorded_at": datetime.now(UTC).isoformat(),
        **fields,
    }
    logger.log(
        level,
        event_type,
        extra={
            "json_fields": payload,
            "trace": trace_field,
            "span_id": span_id_field,
            "trace_sampled": trace_sampled,
        },
    )
