"""Shared pytest fixtures for building isolated offline ADK runtimes."""

from __future__ import annotations

import io
import json
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from google.adk.tools.tool_confirmation import ToolConfirmation
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.config import AppSettings
from app.runtime import AgentRuntime, create_runtime
from evals.offline_llm import ScriptedScenarioState, build_scripted_llms


@dataclass
class FakeToolActions:
    """Minimal stand-in for ADK EventActions in direct tool unit tests."""

    escalate: bool = False
    skip_summarization: bool = False


@dataclass
class FakeToolContext:
    """Lightweight ToolContext double for exercising tool functions directly."""

    state: dict[str, Any] = field(default_factory=dict)
    actions: FakeToolActions = field(default_factory=FakeToolActions)
    tool_confirmation: ToolConfirmation | None = None
    confirmation_requests: list[dict[str, Any]] = field(default_factory=list)
    memories: list[Any] = field(default_factory=list)
    agent_name: str = "test_agent"
    invocation_id: str = "inv-test-1"

    def request_confirmation(self, *, hint: str | None = None, payload: Any | None = None) -> None:
        self.confirmation_requests.append({"hint": hint, "payload": payload})

    async def search_memory(self, query: str) -> Any:
        _ = query
        return type("Resp", (), {"memories": self.memories})()


def parse_json_lines(raw: str) -> list[dict[str, Any]]:
    """Parse newline-delimited JSON records, ignoring blank lines."""
    return [json.loads(line) for line in raw.splitlines() if line.strip()]


@pytest.fixture()
def runtime_factory(tmp_path: Path):
    """Return a factory creating isolated offline AgentRuntime instances."""
    created: list[AgentRuntime] = []

    def _make(
        *,
        state: ScriptedScenarioState | None = None,
        data_subdir: str | None = None,
        compaction_interval: int = 3,
        compaction_overlap_size: int = 1,
        memory_delay_seconds: float = 0.0,
        enable_sqlite_traces: bool = False,
        enable_compaction: bool = True,
    ) -> tuple[AgentRuntime, io.StringIO, InMemorySpanExporter, ScriptedScenarioState]:
        folder = tmp_path / (data_subdir or f"rt_{uuid.uuid4().hex[:8]}")
        settings = AppSettings(
            environment="test",
            data_dir=folder / "data",
            published_dir=folder / "published",
            trace_jsonl_path=folder / "traces.jsonl",
            enable_sqlite_trace_exporter=enable_sqlite_traces,
            compaction_interval=compaction_interval,
            compaction_overlap_size=compaction_overlap_size,
        )
        scenario = state or ScriptedScenarioState()
        fast_llm, pro_llm = build_scripted_llms(settings, state=scenario)
        log_buf = io.StringIO()
        span_exporter = InMemorySpanExporter()
        rt = create_runtime(
            settings=settings,
            fast_llm=fast_llm,
            pro_llm=pro_llm,
            log_stream=log_buf,
            logger_name=f"test_logger_{uuid.uuid4().hex[:8]}",
            extra_span_exporters=[span_exporter],
            register_otel_globally=False,
            memory_simulated_delay_seconds=memory_delay_seconds,
            enable_compaction=enable_compaction,
        )
        created.append(rt)
        return rt, log_buf, span_exporter, scenario

    return _make
