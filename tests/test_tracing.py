"""Tests for Criterion 15: OpenTelemetry end-to-end distributed tracing."""

from __future__ import annotations

import asyncio
import json


def test_spans_share_single_trace_id_and_redact_pii(runtime_factory) -> None:
    async def _run() -> None:
        rt, _, span_exporter, _ = runtime_factory()
        try:
            turn = await rt.run_turn(
                user_id="trace-user",
                message="Write a technical blog post about OpenTelemetry tracing. Do not publish. "
                "Contact taylor@pebblestack.example.",
            )
            await rt.consolidator.drain()
        finally:
            await rt.close()

        spans = span_exporter.get_finished_spans()
        names = {s.name for s in spans}
        assert "blog_writer.request" in names
        assert "agent.editorial_coordinator" in names
        assert "agent.blog_production_pipeline" in names
        assert "tool.search_editorial_knowledge_base" in names
        assert "tool.save_blog_draft_snapshot" in names
        assert any(name.startswith("model.") for name in names)

        request_spans = [
            s for s in spans if f"{s.get_span_context().trace_id:032x}" == turn.trace_id
        ]
        assert len(request_spans) >= 8

        # Verify parent-child hierarchy connects agent/tool spans under the root request span.
        root = next(s for s in request_spans if s.name == "blog_writer.request")
        assert root.parent is None
        child_spans = [s for s in request_spans if s.parent is not None]
        assert child_spans

        # Verify JSONL span exporter contains valid JSON and zero PII.
        assert rt.settings.trace_jsonl_path is not None
        raw_jsonl = rt.settings.trace_jsonl_path.read_text(encoding="utf-8")
        assert "taylor@pebblestack.example" not in raw_jsonl
        parsed = [json.loads(line) for line in raw_jsonl.splitlines() if line.strip()]
        assert any(row["name"] == "blog_writer.request" for row in parsed)

    asyncio.run(_run())
