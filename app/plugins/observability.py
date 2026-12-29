"""Intent-vs-outcome audit logging and OpenTelemetry span plugin."""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass
from typing import Any

from google.adk.agents.base_agent import BaseAgent
from google.adk.agents.callback_context import CallbackContext
from google.adk.agents.invocation_context import InvocationContext
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types
from opentelemetry import trace
from opentelemetry.trace import Span, Status, StatusCode, Tracer

from app.adapters.pii import PiiScrubber
from app.config import AppSettings
from app.observability.logging import emit_structured_event
from app.observability.tracing import set_safe_span_attributes
from app.tools.validation import build_tool_error


@dataclass(slots=True)
class _ActiveExecution:
    correlation_id: str
    started_at: float
    span: Span
    label: str = ""


class ObservabilityAndAuditPlugin(BasePlugin):
    """Captures Intent vs. Outcome structured logs and linked OpenTelemetry spans."""

    def __init__(
        self,
        *,
        settings: AppSettings,
        scrubber: PiiScrubber,
        logger: logging.Logger,
        tracer: Tracer,
    ) -> None:
        super().__init__(name="observability_and_audit_plugin")
        self._settings = settings
        self._scrubber = scrubber
        self._logger = logger
        self._tracer = tracer
        self._agent_stacks: dict[str, list[_ActiveExecution]] = {}
        self._tool_stacks: dict[str, list[_ActiveExecution]] = {}
        self._model_stacks: dict[str, list[_ActiveExecution]] = {}
        self._tools_by_trace: dict[str, list[str]] = {}

    def executed_tools_for_trace(self, trace_id: str) -> list[str]:
        """Return ordered tool names invoked across all agents (including AgentTools) in a trace."""
        return list(self._tools_by_trace.get(trace_id, ()))

    def _parent_context_for_invocation(self, invocation_id: str):
        stack = self._agent_stacks.get(invocation_id)
        if stack:
            return trace.set_span_in_context(stack[-1].span)
        return None

    async def before_agent_callback(
        self,
        *,
        agent: BaseAgent,
        callback_context: CallbackContext,
    ) -> types.Content | None:
        inv_id = callback_context.invocation_id
        corr_id = f"agt-{uuid.uuid4().hex[:10]}"
        parent_ctx = self._parent_context_for_invocation(inv_id)
        span = self._tracer.start_span(f"agent.{agent.name}", context=parent_ctx)
        set_safe_span_attributes(
            span,
            self._scrubber,
            {
                "agent.name": agent.name,
                "agent.type": type(agent).__name__,
                "session.id": callback_context.session.id,
                "invocation.id": inv_id,
                "audit.correlation_id": corr_id,
            },
        )
        self._agent_stacks.setdefault(inv_id, []).append(
            _ActiveExecution(
                correlation_id=corr_id,
                started_at=time.perf_counter(),
                span=span,
                label=agent.name,
            )
        )
        emit_structured_event(
            self._logger,
            "agent_intent",
            project_id=self._settings.google_cloud_project,
            span_context=span.get_span_context(),
            correlation_id=corr_id,
            agent_name=agent.name,
            agent_type=type(agent).__name__,
            session_id=callback_context.session.id,
            invocation_id=inv_id,
            rationale=getattr(agent, "description", "") or "Execute assigned editorial role.",
        )
        return None

    async def after_agent_callback(
        self,
        *,
        agent: BaseAgent,
        callback_context: CallbackContext,
    ) -> types.Content | None:
        stack = self._agent_stacks.get(callback_context.invocation_id, [])
        active = stack.pop() if stack else None
        latency_ms = round((time.perf_counter() - active.started_at) * 1000, 3) if active else 0.0
        span_ctx = active.span.get_span_context() if active else None
        if active is not None:
            active.span.set_status(Status(StatusCode.OK))
            active.span.end()
        emit_structured_event(
            self._logger,
            "agent_outcome",
            project_id=self._settings.google_cloud_project,
            span_context=span_ctx,
            correlation_id=active.correlation_id if active else None,
            agent_name=agent.name,
            status="ok",
            latency_ms=latency_ms,
            session_id=callback_context.session.id,
            invocation_id=callback_context.invocation_id,
        )
        return None

    async def on_agent_error_callback(
        self,
        *,
        agent: BaseAgent,
        callback_context: CallbackContext,
        error: Exception,
    ) -> None:
        stack = self._agent_stacks.get(callback_context.invocation_id, [])
        active = stack.pop() if stack else None
        latency_ms = round((time.perf_counter() - active.started_at) * 1000, 3) if active else 0.0
        span_ctx = active.span.get_span_context() if active else None
        if active is not None:
            active.span.set_status(Status(StatusCode.ERROR, type(error).__name__))
            active.span.end()
        emit_structured_event(
            self._logger,
            "agent_outcome",
            level=logging.ERROR,
            project_id=self._settings.google_cloud_project,
            span_context=span_ctx,
            correlation_id=active.correlation_id if active else None,
            agent_name=agent.name,
            status="error",
            error_type=type(error).__name__,
            latency_ms=latency_ms,
            session_id=callback_context.session.id,
            invocation_id=callback_context.invocation_id,
        )

    async def before_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_request: LlmRequest,
    ) -> LlmResponse | None:
        key = f"{callback_context.invocation_id}:{callback_context.agent_name}"
        corr_id = f"mdl-{uuid.uuid4().hex[:10]}"
        parent_ctx = self._parent_context_for_invocation(callback_context.invocation_id)
        span = self._tracer.start_span(f"model.{callback_context.agent_name}", context=parent_ctx)
        routing = callback_context.state.get("last_routing_decision")
        routing_reason = routing.get("reason") if isinstance(routing, dict) else "default"
        set_safe_span_attributes(
            span,
            self._scrubber,
            {
                "gen_ai.request.model": llm_request.model or "unknown",
                "agent.name": callback_context.agent_name,
                "routing.reason": routing_reason,
                "audit.correlation_id": corr_id,
            },
        )
        self._model_stacks.setdefault(key, []).append(
            _ActiveExecution(correlation_id=corr_id, started_at=time.perf_counter(), span=span)
        )
        emit_structured_event(
            self._logger,
            "model_intent",
            project_id=self._settings.google_cloud_project,
            span_context=span.get_span_context(),
            correlation_id=corr_id,
            agent_name=callback_context.agent_name,
            model=llm_request.model or "unknown",
            routing_reason=routing_reason,
            message_count=len(llm_request.contents or []),
        )
        return None

    async def after_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_response: LlmResponse,
    ) -> LlmResponse | None:
        key = f"{callback_context.invocation_id}:{callback_context.agent_name}"
        stack = self._model_stacks.get(key, [])
        active = stack.pop() if stack else None
        latency_ms = round((time.perf_counter() - active.started_at) * 1000, 3) if active else 0.0
        span_ctx = active.span.get_span_context() if active else None
        has_tool_call = bool(
            llm_response.content
            and any(part.function_call is not None for part in (llm_response.content.parts or []))
        )
        if active is not None:
            set_safe_span_attributes(
                active.span,
                self._scrubber,
                {"model.has_tool_call": has_tool_call},
            )
            active.span.set_status(Status(StatusCode.OK))
            active.span.end()
        emit_structured_event(
            self._logger,
            "model_outcome",
            project_id=self._settings.google_cloud_project,
            span_context=span_ctx,
            correlation_id=active.correlation_id if active else None,
            agent_name=callback_context.agent_name,
            status="ok",
            has_tool_call=has_tool_call,
            latency_ms=latency_ms,
        )
        return None

    async def before_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
    ) -> dict[str, Any] | None:
        key = f"{tool_context.invocation_id}:{tool.name}"
        corr_id = f"tl-{uuid.uuid4().hex[:10]}"
        parent_ctx = self._parent_context_for_invocation(tool_context.invocation_id)
        sanitized_args = self._scrubber.scrub_data(tool_args)
        rationale = (
            (tool.description or "").splitlines()[0].strip() if tool.description else "Invoke tool."
        )

        span = self._tracer.start_span(f"tool.{tool.name}", context=parent_ctx)
        trace_hex = f"{span.get_span_context().trace_id:032x}"
        self._tools_by_trace.setdefault(trace_hex, []).append(tool.name)
        set_safe_span_attributes(
            span,
            self._scrubber,
            {
                "tool.name": tool.name,
                "agent.name": tool_context.agent_name,
                "tool.args": sanitized_args,
                "tool.rationale": rationale,
                "audit.correlation_id": corr_id,
            },
        )
        self._tool_stacks.setdefault(key, []).append(
            _ActiveExecution(correlation_id=corr_id, started_at=time.perf_counter(), span=span)
        )
        emit_structured_event(
            self._logger,
            "tool_intent",
            project_id=self._settings.google_cloud_project,
            span_context=span.get_span_context(),
            correlation_id=corr_id,
            agent_name=tool_context.agent_name,
            tool_name=tool.name,
            sanitized_args=sanitized_args,
            rationale=rationale,
            session_id=tool_context.session.id,
        )
        return None

    async def after_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        result: dict[str, Any],
    ) -> dict[str, Any] | None:
        _ = tool_args
        key = f"{tool_context.invocation_id}:{tool.name}"
        stack = self._tool_stacks.get(key, [])
        active = stack.pop() if stack else None
        latency_ms = round((time.perf_counter() - active.started_at) * 1000, 3) if active else 0.0
        sanitized_result = self._scrubber.scrub_data(result)
        outcome_status = (
            str(sanitized_result.get("status", "ok"))
            if isinstance(sanitized_result, dict)
            else "ok"
        )
        span_ctx = active.span.get_span_context() if active else None
        if active is not None:
            set_safe_span_attributes(
                active.span,
                self._scrubber,
                {"tool.outcome_status": outcome_status, "tool.latency_ms": latency_ms},
            )
            active.span.set_status(
                Status(StatusCode.ERROR if outcome_status == "error" else StatusCode.OK)
            )
            active.span.end()
        emit_structured_event(
            self._logger,
            "tool_outcome",
            level=logging.WARNING if outcome_status == "error" else logging.INFO,
            project_id=self._settings.google_cloud_project,
            span_context=span_ctx,
            correlation_id=active.correlation_id if active else None,
            agent_name=tool_context.agent_name,
            tool_name=tool.name,
            status=outcome_status,
            latency_ms=latency_ms,
            sanitized_result=sanitized_result,
            session_id=tool_context.session.id,
        )
        return None

    async def on_tool_error_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        error: Exception,
    ) -> dict[str, Any] | None:
        _ = tool_args
        key = f"{tool_context.invocation_id}:{tool.name}"
        stack = self._tool_stacks.get(key, [])
        active = stack.pop() if stack else None
        latency_ms = round((time.perf_counter() - active.started_at) * 1000, 3) if active else 0.0
        span_ctx = active.span.get_span_context() if active else None
        if active is not None:
            active.span.set_status(Status(StatusCode.ERROR, type(error).__name__))
            active.span.end()
        scrubbed_error = self._scrubber.scrub_text(str(error)).text
        emit_structured_event(
            self._logger,
            "tool_outcome",
            level=logging.ERROR,
            project_id=self._settings.google_cloud_project,
            span_context=span_ctx,
            correlation_id=active.correlation_id if active else None,
            agent_name=tool_context.agent_name,
            tool_name=tool.name,
            status="error",
            error_type=type(error).__name__,
            error_message=scrubbed_error,
            latency_ms=latency_ms,
            session_id=tool_context.session.id,
        )
        return build_tool_error(
            error_code="UNEXPECTED_TOOL_ERROR",
            message=f"Tool '{tool.name}' failed unexpectedly ({type(error).__name__}).",
            recovery_instructions=[
                "Check the supplied arguments and retry once if the issue appears transient.",
                "If it continues failing, report the limitation clearly to the user.",
            ],
            retryable=True,
        )

    async def after_run_callback(self, *, invocation_context: InvocationContext) -> None:
        """Close any remaining spans when an agent transfers control or pauses for HITL."""
        inv_id = invocation_context.invocation_id
        for key in [k for k in self._tool_stacks if k.startswith(f"{inv_id}:")]:
            for active in self._tool_stacks.pop(key):
                active.span.set_status(Status(StatusCode.OK))
                active.span.end()
        for key in [k for k in self._model_stacks if k.startswith(f"{inv_id}:")]:
            for active in self._model_stacks.pop(key):
                active.span.set_status(Status(StatusCode.OK))
                active.span.end()
        for active in reversed(self._agent_stacks.pop(inv_id, [])):
            latency_ms = round((time.perf_counter() - active.started_at) * 1000, 3)
            span_ctx = active.span.get_span_context()
            active.span.set_status(Status(StatusCode.OK))
            active.span.end()
            emit_structured_event(
                self._logger,
                "agent_outcome",
                project_id=self._settings.google_cloud_project,
                span_context=span_ctx,
                correlation_id=active.correlation_id,
                agent_name=active.label or "unknown",
                status="completed",
                latency_ms=latency_ms,
                session_id=invocation_context.session.id,
                invocation_id=inv_id,
            )
