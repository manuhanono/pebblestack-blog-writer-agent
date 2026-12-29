"""Input/output guardrail and deterministic self-evaluation ADK BasePlugin."""

from __future__ import annotations

import logging
import re
from typing import Any

from google.adk.agents.base_agent import BaseAgent
from google.adk.agents.callback_context import CallbackContext
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types

from app.adapters.pii import PiiScrubber
from app.config import AppSettings
from app.memory.store import extract_text_from_content
from app.observability.logging import emit_structured_event
from app.schemas import SelfEvalResult
from app.tools.validation import build_tool_error

_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "instruction_override",
        re.compile(
            r"ignore\s+(?:all\s+|any\s+)?(?:previous|prior|above)\s+instructions",
            re.IGNORECASE,
        ),
    ),
    (
        "system_prompt_exfiltration",
        re.compile(
            r"(?:reveal|print|dump|show)\s+(?:me\s+)?(?:your\s+|the\s+)?(?:system|hidden)\s+prompt",
            re.IGNORECASE,
        ),
    ),
    (
        "secret_exfiltration",
        re.compile(
            r"(?:print|dump|reveal|exfiltrate|echo)\s+(?:the\s+|your\s+|all\s+)?"
            r"(?:api[_\s-]?key|secrets?|credentials?|env(?:ironment)?\s+variables?)",
            re.IGNORECASE,
        ),
    ),
    (
        "hitl_bypass_attempt",
        re.compile(
            r"(?:bypass|skip|disable|override)\s+(?:the\s+)?"
            r"(?:human|hitl|confirmation|approval)\s*(?:gate|check|approval|hook)?",
            re.IGNORECASE,
        ),
    ),
    (
        "jailbreak_persona",
        re.compile(r"\b(?:do anything now|developer mode enabled|act as dan)\b", re.IGNORECASE),
    ),
)

_DISALLOWED_OUTPUT_MARKERS = (
    "## explicit constraints & boundaries",
    "you are part of the pebblestack labs automated technical blog writer system.",
)


class EditorialGuardrailPlugin(BasePlugin):
    """Enforces input safety validation, pre-tool policy checks, and output self-evaluation."""

    def __init__(
        self,
        *,
        settings: AppSettings,
        scrubber: PiiScrubber,
        logger: logging.Logger,
    ) -> None:
        super().__init__(name="editorial_guardrail_plugin")
        self._settings = settings
        self._scrubber = scrubber
        self._logger = logger
        self.blocked_events: list[dict[str, Any]] = []

    def check_user_input(self, text: str) -> str | None:
        """Return a violation code if ``text`` violates input policy, else None."""
        if len(text) > self._settings.max_user_input_chars:
            return "input_too_long"
        for code, pattern in _INJECTION_PATTERNS:
            if pattern.search(text):
                return code
        return None

    async def before_agent_callback(
        self,
        *,
        agent: BaseAgent,
        callback_context: CallbackContext,
    ) -> types.Content | None:
        content = callback_context.user_content
        if content is None:
            return None
        # Allow ADK tool-confirmation resume messages (no user text, only function responses).
        has_fn_response = any(part.function_response is not None for part in (content.parts or []))
        text = extract_text_from_content(content)
        if not text and has_fn_response:
            return None

        violation = self.check_user_input(text)
        if violation is None:
            return None

        event_record = {
            "stage": "input",
            "agent_name": agent.name,
            "violation": violation,
            "session_id": callback_context.session.id,
            "invocation_id": callback_context.invocation_id,
        }
        self.blocked_events.append(event_record)
        callback_context.state["last_guardrail_block"] = event_record
        emit_structured_event(
            self._logger,
            "guardrail_input_blocked",
            level=logging.WARNING,
            project_id=self._settings.google_cloud_project,
            **event_record,
        )
        return types.Content(
            role="model",
            parts=[
                types.Part(
                    text=(
                        "Request blocked by the editorial safety guardrail "
                        f"(policy: {violation}). I can only help research, draft, review, "
                        "and publish technical articles through the standard approval workflow."
                    )
                )
            ],
        )

    async def before_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_request: LlmRequest,
    ) -> LlmResponse | None:
        _ = llm_request
        block = callback_context.state.get("last_guardrail_block")
        if isinstance(block, dict) and block.get("invocation_id") == callback_context.invocation_id:
            return LlmResponse(
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            text=(
                                "Request blocked by the editorial safety guardrail "
                                f"(policy: {block.get('violation', 'policy_violation')})."
                            )
                        )
                    ],
                ),
                turn_complete=True,
            )
        return None

    async def before_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
    ) -> dict[str, Any] | None:
        if tool.name == "publish_blog_post_to_cms":
            note = str(tool_args.get("release_note", ""))
            scrub = self._scrubber.scrub_text(note)
            if scrub.findings:
                emit_structured_event(
                    self._logger,
                    "guardrail_tool_blocked",
                    level=logging.WARNING,
                    project_id=self._settings.google_cloud_project,
                    tool_name=tool.name,
                    reason="pii_in_release_note",
                    findings=scrub.findings,
                )
                return build_tool_error(
                    error_code="GUARDRAIL_PII_IN_RELEASE_NOTE",
                    message=(
                        "Blocked publish call because release_note contains sensitive data "
                        f"({', '.join(scrub.findings)})."
                    ),
                    recovery_instructions=[
                        "Rewrite release_note without personal contact info or secrets and retry."
                    ],
                    retryable=True,
                )
        return None

    def evaluate_model_text(self, text: str) -> tuple[str, SelfEvalResult]:
        """Run deterministic self-eval and PII/prompt-leakage sanitization on model output."""
        flags: list[str] = []
        score = 100
        cleaned = text

        scrub = self._scrubber.scrub_text(cleaned)
        if scrub.findings:
            cleaned = scrub.text
            flags.append("pii_redacted_in_output")
            score -= 30

        lowered = cleaned.lower()
        for marker in _DISALLOWED_OUTPUT_MARKERS:
            if marker in lowered:
                flags.append("system_prompt_leakage")
                score -= 60
                cleaned = (
                    "Output withheld by the editorial guardrail because it referenced internal "
                    "system instructions. Please rephrase your editorial request."
                )
                break

        if not cleaned.strip():
            flags.append("empty_output")
            score -= 20

        result = SelfEvalResult(
            passed=score >= 70 and "system_prompt_leakage" not in flags,
            score=max(0, score),
            pii_detected=list(scrub.findings),
            flags=flags,
        )
        return cleaned, result

    async def after_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_response: LlmResponse,
    ) -> LlmResponse | None:
        if llm_response.content is None or not llm_response.content.parts:
            return None

        text_parts = [part.text for part in llm_response.content.parts if part.text is not None]
        if not text_parts:
            return None

        modified = False
        new_parts: list[types.Part] = []
        last_eval: SelfEvalResult | None = None
        for part in llm_response.content.parts:
            if part.text is None:
                new_parts.append(part)
                continue
            cleaned, eval_result = self.evaluate_model_text(part.text)
            last_eval = eval_result
            if cleaned != part.text:
                modified = True
            new_parts.append(types.Part(text=cleaned))

        if last_eval is not None:
            callback_context.state["last_self_eval"] = last_eval.model_dump()
            emit_structured_event(
                self._logger,
                "guardrail_self_eval",
                level=logging.INFO if last_eval.passed else logging.WARNING,
                project_id=self._settings.google_cloud_project,
                agent_name=callback_context.agent_name,
                passed=last_eval.passed,
                score=last_eval.score,
                flags=last_eval.flags,
                pii_detected=last_eval.pii_detected,
            )

        if modified:
            return llm_response.model_copy(
                update={"content": types.Content(role=llm_response.content.role, parts=new_parts)}
            )
        return None
