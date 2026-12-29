"""Strategic complexity-based model routing plugin (Flash vs. Pro)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from google.adk.agents.callback_context import CallbackContext
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins.base_plugin import BasePlugin

from app.config import AppSettings
from app.memory.store import extract_text_from_content
from app.observability.logging import emit_structured_event

_COMPLEXITY_KEYWORDS = (
    "architecture",
    "trade-off",
    "tradeoff",
    "distributed",
    "migration",
    "compare",
    "benchmark",
    "multi-region",
    "security audit",
    "deep dive",
    "rfc",
    "compliance",
    "scalability",
)


@dataclass(slots=True)
class RoutingDecision:
    """Recorded model-selection decision for a single LLM invocation."""

    agent_name: str
    requested_model: str
    selected_model: str
    complexity_score: int
    reason: str


class StrategicModelRoutingPlugin(BasePlugin):
    """Routes lightweight turns to Flash and complex reasoning turns to Pro."""

    def __init__(self, *, settings: AppSettings, logger: logging.Logger) -> None:
        super().__init__(name="strategic_model_routing_plugin")
        self._settings = settings
        self._logger = logger
        self.decisions: list[RoutingDecision] = []

    def score_complexity(self, prompt_text: str, *, revision_pending: bool = False) -> int:
        """Compute a deterministic complexity score from prompt cues and length."""
        score = 0
        lowered = prompt_text.lower()
        for keyword in _COMPLEXITY_KEYWORDS:
            if keyword in lowered:
                score += 1
        if len(prompt_text) >= 900:
            score += 2
        elif len(prompt_text) >= 400:
            score += 1
        if prompt_text.count("?") >= 2 or prompt_text.count("\n-") >= 3:
            score += 1
        if revision_pending:
            score += 1
        return score

    async def before_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_request: LlmRequest,
    ) -> LlmResponse | None:
        requested = llm_request.model or self._settings.fast_model
        latest_user_text = extract_text_from_content(callback_context.user_content)
        if not latest_user_text:
            for content in reversed(llm_request.contents or []):
                if content.role != "user":
                    continue
                text = extract_text_from_content(content)
                if text and not text.startswith("For context:"):
                    latest_user_text = text
                    break

        review = callback_context.state.get("editorial_review")
        revision_pending = isinstance(review, dict) and review.get("approved") is False
        complexity = self.score_complexity(latest_user_text, revision_pending=revision_pending)

        if requested == self._settings.pro_model:
            selected = self._settings.pro_model
            reason = "role_assigned_pro"
        elif complexity >= self._settings.routing_complexity_threshold:
            selected = self._settings.pro_model
            reason = "escalated_high_complexity"
        else:
            selected = self._settings.fast_model
            reason = "role_assigned_fast"

        llm_request.model = selected
        decision = RoutingDecision(
            agent_name=callback_context.agent_name,
            requested_model=requested,
            selected_model=selected,
            complexity_score=complexity,
            reason=reason,
        )
        self.decisions.append(decision)
        decision_dict: dict[str, Any] = {
            "agent_name": decision.agent_name,
            "requested_model": decision.requested_model,
            "selected_model": decision.selected_model,
            "complexity_score": decision.complexity_score,
            "reason": decision.reason,
        }
        callback_context.state["last_routing_decision"] = decision_dict
        emit_structured_event(
            self._logger,
            "model_routing_decision",
            project_id=self._settings.google_cloud_project,
            **decision_dict,
        )
        return None
