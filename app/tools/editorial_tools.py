"""Editorial quality validation and review-verdict tools."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from google.adk.tools.tool_context import ToolContext

from app.schemas import (
    DraftQualityCheckInput,
    DraftQualityCheckOutput,
    RecordEditorialReviewInput,
    RecordEditorialReviewOutput,
)
from app.tools.validation import (
    ToolDependencies,
    attach_tool_schemas,
    build_tool_error,
    validate_tool_input,
)

_HEADING_PATTERN = re.compile(r"(?m)^#{2,3}\s+\S+")


def build_editorial_tools(deps: ToolDependencies) -> list[Callable[..., Any]]:
    """Instantiate editorial quality and review-verdict tools."""

    def run_draft_quality_and_policy_checks(
        title: str,
        body_markdown: str,
        tool_context: ToolContext,
        style_category: str = "technical_blog",
    ) -> dict[str, Any]:
        """Run deterministic quality, structure, banned-phrase, and PII checks on a draft.

        Evaluates the candidate draft against the selected PebbleStack Labs style
        guide and scans the title and body with the active PII/secret scrubber.
        Stores the latest report in ``tool_context.state["last_quality_check"]``.

        Args:
            title: Candidate article title (1 to 200 characters).
            body_markdown: Full Markdown body of the draft (20 to 40,000 characters).
            tool_context: ADK-injected context used to record the latest check
                result in session state.
            style_category: Style guide to validate against: ``"technical_blog"``,
                ``"release_note"``, or ``"executive_brief"``. Defaults to
                ``"technical_blog"``.

        Returns:
            On success, a dictionary matching ``DraftQualityCheckOutput`` with
            keys ``status`` (``"ok"``), ``passed``, ``score`` (0-100),
            ``word_count``, ``heading_count``, ``pii_findings``,
            ``banned_phrase_hits``, and ``issues``. On failure, a
            ``ToolErrorResponse`` dictionary with ``recovery_instructions``.
        """
        req, err = validate_tool_input(
            DraftQualityCheckInput,
            {
                "title": title,
                "body_markdown": body_markdown,
                "style_category": style_category,
            },
        )
        if err is not None or req is None:
            return err or {}

        guide = deps.knowledge_base.get_style_guide(req.style_category)
        min_words, max_words = guide["word_count_range"]
        max_title_len = int(guide["max_title_length"])
        banned_phrases = [p.lower() for p in guide.get("banned_phrases", [])]

        words = re.findall(r"\b\w+\b", req.body_markdown)
        word_count = len(words)
        heading_count = len(_HEADING_PATTERN.findall(req.body_markdown))
        combined = f"{req.title}\n{req.body_markdown}"
        scrub_result = deps.scrubber.scrub_text(combined)
        lowered = combined.lower()
        banned_hits = [phrase for phrase in banned_phrases if phrase in lowered]

        issues: list[str] = []
        score = 100

        if len(req.title) > max_title_len:
            issues.append(f"Title is {len(req.title)} chars; maximum allowed is {max_title_len}.")
            score -= 10
        if word_count < min_words:
            issues.append(
                f"Draft has {word_count} words; minimum for {req.style_category} is {min_words}."
            )
            score -= 25
        elif word_count > max_words:
            issues.append(
                f"Draft has {word_count} words; maximum for {req.style_category} is {max_words}."
            )
            score -= 15
        if heading_count < 2:
            issues.append(
                f"Found {heading_count} Markdown section heading(s); include at least 2 (##)."
            )
            score -= 20
        if banned_hits:
            issues.append(f"Contains banned phrase(s): {', '.join(banned_hits)}.")
            score -= 15 * len(banned_hits)
        if scrub_result.findings:
            issues.append(
                f"Detected unredacted sensitive data ({', '.join(scrub_result.findings)}). "
                "Replace with synthetic placeholders before approval."
            )
            score -= 40

        score = max(0, score)
        passed = not issues and score >= 80
        output = DraftQualityCheckOutput(
            passed=passed,
            score=score,
            word_count=word_count,
            heading_count=heading_count,
            pii_findings=list(scrub_result.findings),
            banned_phrase_hits=banned_hits,
            issues=issues,
        ).model_dump()
        tool_context.state["last_quality_check"] = output
        return output

    def record_editorial_review_verdict(
        slug: str,
        approved: bool,
        score: int,
        reviewer_notes: str,
        tool_context: ToolContext,
        strengths: list[str] | None = None,
        required_revisions: list[str] | None = None,
    ) -> dict[str, Any]:
        """Record the structured editorial review verdict and optionally exit the review loop.

        Validates the verdict against ``RecordEditorialReviewInput``, enforces
        that approval requires ``score >= 80`` and a passing automated quality
        check (when present), stores the verdict in session state under
        ``editorial_review``, and sets ``tool_context.actions.escalate = True``
        when approved so the ADK ``LoopAgent`` terminates early.

        Args:
            slug: Lowercase hyphenated identifier of the reviewed draft (e.g.,
                ``"tracing-adk-agents"``).
            approved: Whether the draft passed editorial and policy review.
            score: Overall rubric score between 0 and 100 inclusive.
            reviewer_notes: Concise summary of the verdict (10 to 600 chars).
            tool_context: ADK-injected context used to update session state and
                signal loop escalation upon approval.
            strengths: Optional list of up to 8 concrete strengths in the draft.
            required_revisions: Optional list of up to 12 actionable fixes needed
                when ``approved`` is False.

        Returns:
            On success, a dictionary matching ``RecordEditorialReviewOutput``
            with ``status`` (``"ok"``), ``slug``, ``approved``, ``score``,
            ``loop_escalated``, and ``message``. On failure, a
            ``ToolErrorResponse`` dictionary with ``recovery_instructions``.
        """
        req, err = validate_tool_input(
            RecordEditorialReviewInput,
            {
                "slug": slug,
                "approved": approved,
                "score": score,
                "reviewer_notes": reviewer_notes,
                "strengths": strengths or [],
                "required_revisions": required_revisions or [],
            },
        )
        if err is not None or req is None:
            return err or {}

        last_check = tool_context.state.get("last_quality_check")
        if req.approved and req.score < 80:
            return build_tool_error(
                error_code="APPROVAL_SCORE_TOO_LOW",
                message=f"Cannot set approved=True when score is {req.score} (minimum is 80).",
                recovery_instructions=[
                    "Call record_editorial_review_verdict again with approved=False and list "
                    "concrete items in required_revisions so the writer can revise the draft."
                ],
                retryable=True,
            )
        if req.approved and isinstance(last_check, dict) and not last_check.get("passed", True):
            return build_tool_error(
                error_code="QUALITY_CHECK_FAILED",
                message="Cannot approve a draft that failed run_draft_quality_and_policy_checks.",
                recovery_instructions=[
                    "Copy the failing issues from last_quality_check into required_revisions.",
                    "Call record_editorial_review_verdict with approved=False so the writer can fix them.",
                ],
                retryable=True,
            )
        if not req.approved and not req.required_revisions:
            return build_tool_error(
                error_code="MISSING_REVISION_ITEMS",
                message="Rejected drafts must include at least one actionable required_revisions item.",
                recovery_instructions=[
                    "Provide specific items in required_revisions explaining how to pass review."
                ],
                retryable=True,
            )

        tool_context.state["editorial_review"] = req.model_dump()
        escalated = False
        if req.approved:
            tool_context.actions.escalate = True
            escalated = True

        return RecordEditorialReviewOutput(
            slug=req.slug,
            approved=req.approved,
            score=req.score,
            loop_escalated=escalated,
            message=(
                "Draft approved; exiting draft-and-review loop."
                if req.approved
                else "Revisions requested; returning draft to technical writer."
            ),
        ).model_dump()

    return [
        attach_tool_schemas(
            run_draft_quality_and_policy_checks,
            input_schema=DraftQualityCheckInput,
            output_schema=DraftQualityCheckOutput,
        ),
        attach_tool_schemas(
            record_editorial_review_verdict,
            input_schema=RecordEditorialReviewInput,
            output_schema=RecordEditorialReviewOutput,
        ),
    ]
