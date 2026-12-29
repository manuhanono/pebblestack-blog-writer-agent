"""Runtime wiring for ADK App, Runner, sessions, memory, telemetry, and HITL resume."""

from __future__ import annotations

import logging
import os
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, TextIO

from google.adk.agents import LlmAgent
from google.adk.apps import App, ResumabilityConfig
from google.adk.events.event import Event
from google.adk.flows.llm_flows.functions import REQUEST_CONFIRMATION_FUNCTION_CALL_NAME
from google.adk.memory.base_memory_service import BaseMemoryService
from google.adk.models.base_llm import BaseLlm
from google.adk.runners import Runner
from google.adk.sessions.base_session_service import BaseSessionService
from google.adk.sessions.sqlite_session_service import SqliteSessionService
from google.adk.tools.tool_confirmation import ToolConfirmation
from google.genai import types
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SpanExporter
from opentelemetry.trace import Status, StatusCode, Tracer

from app.adapters import (
    KnowledgeBaseAdapter,
    PiiScrubber,
    build_knowledge_base_adapter,
    build_pii_scrubber,
)
from app.config import AppSettings
from app.memory import (
    AsyncMemoryConsolidator,
    ScrubbedSqliteMemoryService,
    ScrubbingMemoryServiceWrapper,
    SqliteBlogStore,
    build_compaction_config,
    build_context_cache_config,
    extract_text_from_content,
)
from app.observability import (
    configure_structured_logging,
    configure_tracing,
    emit_structured_event,
    set_safe_span_attributes,
)
from app.plugins import (
    AsyncMemoryEnqueuerPlugin,
    EditorialGuardrailPlugin,
    ObservabilityAndAuditPlugin,
    StrategicModelRoutingPlugin,
)
from app.secrets import resolve_gemini_api_key
from app.sub_agents import build_agent_hierarchy
from app.tools import ToolDependencies


@dataclass(slots=True)
class PendingConfirmation:
    """Details of an ADK ``adk_request_confirmation`` pause awaiting a human decision."""

    confirmation_call_id: str
    invocation_id: str
    original_tool_name: str
    original_args: dict[str, Any]
    hint: str
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class TurnResult:
    """Aggregated outcome of running a single user turn or HITL confirmation resume."""

    session_id: str
    invocation_id: str | None
    final_text: str
    events: list[Event]
    tool_calls: list[str]
    pending_confirmation: PendingConfirmation | None
    trace_id: str


def build_session_service(settings: AppSettings) -> BaseSessionService:
    """Construct the configured persistent ADK session backend."""
    if settings.session_backend == "vertex_ai":
        from google.adk.sessions.vertex_ai_session_service import VertexAiSessionService

        return VertexAiSessionService(
            project=settings.google_cloud_project,
            location=settings.google_cloud_location,
            agent_engine_id=settings.vertex_agent_engine_id,
        )
    settings.ensure_local_directories()
    return SqliteSessionService(db_path=str(settings.session_db_path))


def build_memory_service(
    settings: AppSettings,
    store: SqliteBlogStore,
    scrubber: PiiScrubber,
) -> BaseMemoryService:
    """Construct the configured persistent memory service with mandatory PII scrubbing."""
    if settings.memory_backend == "vertex_ai":
        from google.adk.memory.vertex_ai_memory_bank_service import VertexAiMemoryBankService

        inner = VertexAiMemoryBankService(
            project=settings.google_cloud_project,
            location=settings.google_cloud_location,
            agent_engine_id=settings.vertex_agent_engine_id,
        )
        return ScrubbingMemoryServiceWrapper(inner=inner, scrubber=scrubber)
    return ScrubbedSqliteMemoryService(store=store, scrubber=scrubber)


def find_pending_confirmation(events: Sequence[Event]) -> PendingConfirmation | None:
    """Inspect emitted ADK events for an unresolved HITL tool-confirmation request."""
    for event in reversed(events):
        for fn_call in event.get_function_calls():
            if fn_call.name != REQUEST_CONFIRMATION_FUNCTION_CALL_NAME or not fn_call.id:
                continue
            args = dict(fn_call.args or {})
            original = dict(args.get("originalFunctionCall") or {})
            confirmation = dict(args.get("toolConfirmation") or {})
            return PendingConfirmation(
                confirmation_call_id=fn_call.id,
                invocation_id=event.invocation_id,
                original_tool_name=str(original.get("name", "")),
                original_args=dict(original.get("args") or {}),
                hint=str(confirmation.get("hint", "")),
                payload=dict(confirmation.get("payload") or {}),
            )
    return None


def _collect_turn_summary(
    *,
    session_id: str,
    events: list[Event],
    trace_id: str,
    observed_tools: list[str] | None = None,
) -> TurnResult:
    tool_calls: list[str] = list(observed_tools) if observed_tools is not None else []
    final_texts: list[str] = []
    invocation_id: str | None = None

    for event in events:
        if event.invocation_id:
            invocation_id = event.invocation_id
        if observed_tools is None:
            for call in event.get_function_calls():
                if call.name and call.name != REQUEST_CONFIRMATION_FUNCTION_CALL_NAME:
                    tool_calls.append(call.name)
        text = extract_text_from_content(event.content)
        if text and event.is_final_response():
            final_texts.append(text)

    pending = find_pending_confirmation(events)
    if pending is not None:
        invocation_id = pending.invocation_id
    final_text = (
        final_texts[-1]
        if final_texts
        else (f"Paused awaiting human approval: {pending.hint}" if pending is not None else "")
    )
    return TurnResult(
        session_id=session_id,
        invocation_id=invocation_id,
        final_text=final_text,
        events=events,
        tool_calls=tool_calls,
        pending_confirmation=pending,
        trace_id=trace_id,
    )


@dataclass
class AgentRuntime:
    """Bundled, testable runtime holding the ADK App, Runner, stores, and telemetry."""

    settings: AppSettings
    adk_app: App
    root_agent: LlmAgent
    runner: Runner
    session_service: BaseSessionService
    memory_service: BaseMemoryService
    store: SqliteBlogStore
    knowledge_base: KnowledgeBaseAdapter
    scrubber: PiiScrubber
    consolidator: AsyncMemoryConsolidator
    guardrail_plugin: EditorialGuardrailPlugin
    routing_plugin: StrategicModelRoutingPlugin
    observability_plugin: ObservabilityAndAuditPlugin
    logger: logging.Logger
    tracer_provider: TracerProvider
    tracer: Tracer
    tools: list[Any]

    async def ensure_session(self, *, user_id: str, session_id: str | None = None) -> str:
        """Return an existing session ID or create a new persistent session."""
        target_id = session_id or f"sess-{uuid.uuid4().hex[:12]}"
        existing = await self.session_service.get_session(
            app_name=self.adk_app.name,
            user_id=user_id,
            session_id=target_id,
        )
        if existing is None:
            await self.session_service.create_session(
                app_name=self.adk_app.name,
                user_id=user_id,
                session_id=target_id,
            )
        return target_id

    async def run_turn(
        self,
        *,
        user_id: str,
        message: str,
        session_id: str | None = None,
        state_delta: dict[str, Any] | None = None,
    ) -> TurnResult:
        """Execute a user message inside a root OpenTelemetry span and return its summary."""
        resolved_session_id = await self.ensure_session(user_id=user_id, session_id=session_id)
        content = types.Content(role="user", parts=[types.Part(text=message)])
        events: list[Event] = []

        with self.tracer.start_as_current_span("blog_writer.request") as span:
            trace_id = f"{span.get_span_context().trace_id:032x}"
            set_safe_span_attributes(
                span,
                self.scrubber,
                {
                    "session.id": resolved_session_id,
                    "user.id": user_id,
                    "request.kind": "user_message",
                    "request.preview": message[:240],
                },
            )
            emit_structured_event(
                self.logger,
                "request_started",
                project_id=self.settings.google_cloud_project,
                session_id=resolved_session_id,
                user_id=user_id,
                preview=message[:240],
            )
            try:
                async for event in self.runner.run_async(
                    user_id=user_id,
                    session_id=resolved_session_id,
                    new_message=content,
                    state_delta=state_delta,
                ):
                    events.append(event)
                span.set_status(Status(StatusCode.OK))
            except Exception as exc:
                span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
                raise

        return _collect_turn_summary(
            session_id=resolved_session_id,
            events=events,
            trace_id=trace_id,
            observed_tools=self.observability_plugin.executed_tools_for_trace(trace_id),
        )

    async def submit_confirmation(
        self,
        *,
        user_id: str,
        pending: PendingConfirmation,
        session_id: str,
        approved: bool,
        reviewer: str = "human_reviewer",
        note: str = "",
    ) -> TurnResult:
        """Resume a paused HITL tool call with an explicit human approval or rejection."""
        confirmation = ToolConfirmation(
            hint=pending.hint,
            confirmed=approved,
            payload={"reviewer": reviewer, "note": note},
        )
        resume_message = types.Content(
            role="user",
            parts=[
                types.Part(
                    function_response=types.FunctionResponse(
                        id=pending.confirmation_call_id,
                        name=REQUEST_CONFIRMATION_FUNCTION_CALL_NAME,
                        response=confirmation.model_dump(exclude_none=True),
                    )
                )
            ],
        )
        events: list[Event] = []
        with self.tracer.start_as_current_span("blog_writer.hitl_resume") as span:
            trace_id = f"{span.get_span_context().trace_id:032x}"
            set_safe_span_attributes(
                span,
                self.scrubber,
                {
                    "session.id": session_id,
                    "user.id": user_id,
                    "hitl.approved": approved,
                    "hitl.tool_name": pending.original_tool_name,
                    "hitl.reviewer": reviewer,
                },
            )
            emit_structured_event(
                self.logger,
                "hitl_decision_submitted",
                project_id=self.settings.google_cloud_project,
                session_id=session_id,
                tool_name=pending.original_tool_name,
                approved=approved,
                reviewer=reviewer,
            )
            async for event in self.runner.run_async(
                user_id=user_id,
                session_id=session_id,
                invocation_id=pending.invocation_id,
                new_message=resume_message,
            ):
                events.append(event)
            span.set_status(Status(StatusCode.OK))

        return _collect_turn_summary(
            session_id=session_id,
            events=events,
            trace_id=trace_id,
            observed_tools=self.observability_plugin.executed_tools_for_trace(trace_id),
        )

    async def close(self, *, drain_memory: bool = True) -> None:
        """Drain background memory tasks, flush traces, and close the ADK Runner."""
        if drain_memory:
            await self.consolidator.stop()
        else:
            await self.consolidator.stop(drain_timeout=0.05)
        await self.runner.close()
        self.tracer_provider.force_flush()


def create_runtime(
    settings: AppSettings | None = None,
    *,
    fast_llm: str | BaseLlm | None = None,
    pro_llm: str | BaseLlm | None = None,
    scrubber: PiiScrubber | None = None,
    knowledge_base: KnowledgeBaseAdapter | None = None,
    log_stream: TextIO | None = None,
    logger_name: str = "blog_writer_agent",
    extra_span_exporters: Sequence[SpanExporter] = (),
    register_otel_globally: bool = True,
    require_live_credentials: bool = False,
    memory_simulated_delay_seconds: float = 0.0,
    enable_compaction: bool = True,
    app_name_override: str | None = None,
) -> AgentRuntime:
    """Assemble the complete ADK runtime with injectable adapters for local or GCP use."""
    cfg = settings or AppSettings()
    cfg.ensure_local_directories()

    if fast_llm is None and pro_llm is None:
        if cfg.google_genai_use_vertexai:
            os.environ.setdefault("GOOGLE_GENAI_USE_VERTEXAI", "true")
            if cfg.google_cloud_project:
                os.environ.setdefault("GOOGLE_CLOUD_PROJECT", cfg.google_cloud_project)
            os.environ.setdefault("GOOGLE_CLOUD_LOCATION", cfg.google_cloud_location)
        else:
            api_key = resolve_gemini_api_key(cfg, required=require_live_credentials)
            if api_key and not os.environ.get("GOOGLE_API_KEY"):
                os.environ["GOOGLE_API_KEY"] = api_key

    active_scrubber = scrubber or build_pii_scrubber(cfg)
    active_kb = knowledge_base or build_knowledge_base_adapter(cfg)
    logger = configure_structured_logging(
        cfg, active_scrubber, logger_name=logger_name, stream=log_stream
    )
    tracer_provider, tracer = configure_tracing(
        cfg,
        active_scrubber,
        extra_exporters=extra_span_exporters,
        register_globally=register_otel_globally,
    )

    store = SqliteBlogStore(cfg.blog_db_path)
    session_service = build_session_service(cfg)
    memory_service = build_memory_service(cfg, store, active_scrubber)
    consolidator = AsyncMemoryConsolidator(
        memory_service=memory_service,
        scrubber=active_scrubber,
        logger=logger,
        tracer=tracer,
        project_id=cfg.google_cloud_project,
        simulated_delay_seconds=memory_simulated_delay_seconds,
    )

    guardrail_plugin = EditorialGuardrailPlugin(
        settings=cfg, scrubber=active_scrubber, logger=logger
    )
    routing_plugin = StrategicModelRoutingPlugin(settings=cfg, logger=logger)
    observability_plugin = ObservabilityAndAuditPlugin(
        settings=cfg, scrubber=active_scrubber, logger=logger, tracer=tracer
    )
    memory_plugin = AsyncMemoryEnqueuerPlugin(consolidator)

    deps = ToolDependencies(
        knowledge_base=active_kb,
        store=store,
        scrubber=active_scrubber,
        published_dir=cfg.published_dir,
        memory_service=memory_service,
    )
    root_agent, all_tools = build_agent_hierarchy(
        settings=cfg,
        deps=deps,
        fast_llm=fast_llm,
        pro_llm=pro_llm,
    )

    compaction_cfg = build_compaction_config(cfg, active_scrubber) if enable_compaction else None
    cache_cfg = build_context_cache_config(cfg) if (fast_llm is None and pro_llm is None) else None

    adk_app = App(
        name=app_name_override or cfg.app_name,
        root_agent=root_agent,
        plugins=[
            guardrail_plugin,
            routing_plugin,
            observability_plugin,
            memory_plugin,
        ],
        events_compaction_config=compaction_cfg,
        context_cache_config=cache_cfg,
        resumability_config=ResumabilityConfig(is_resumable=True),
    )

    runner = Runner(
        app=adk_app,
        session_service=session_service,
        memory_service=memory_service,
    )

    return AgentRuntime(
        settings=cfg,
        adk_app=adk_app,
        root_agent=root_agent,
        runner=runner,
        session_service=session_service,
        memory_service=memory_service,
        store=store,
        knowledge_base=active_kb,
        scrubber=active_scrubber,
        consolidator=consolidator,
        guardrail_plugin=guardrail_plugin,
        routing_plugin=routing_plugin,
        observability_plugin=observability_plugin,
        logger=logger,
        tracer_provider=tracer_provider,
        tracer=tracer,
        tools=all_tools,
    )
