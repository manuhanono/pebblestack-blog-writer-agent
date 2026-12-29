"""Deterministic ADK BaseLlm for offline unit tests, demos, and golden-dataset evals."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from typing import Any

from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from pydantic import PrivateAttr

from app.config import AppSettings
from app.schemas import BlogDraft

_GOOD_BODY_TEMPLATE = """
## Problem Statement

Engineering teams operating multi-agent workflows often struggle to diagnose latency spikes,
unexpected tool errors, and routing decisions once a request crosses more than two agents.
Without a unified trace context, logs fragment across workers and engineers spend hours
piecing together what happened during a single editorial run.

## Architecture and Approach

PebbleStack Labs instruments each user request with a single root OpenTelemetry span and links
every child agent delegation, model invocation, and tool call beneath it. Paired structured
JSON logs record both the agent's intent before execution and the actual outcome afterward,
including latency and sanitized arguments. According to kb-otel-001 and kb-pii-005, every
attribute and memory note passes through a PII scrubber before leaving the process boundary.

## Practical Checklist

- Attach a single root `trace_id` at the runtime entrypoint and propagate it to child spans.
- Emit paired `tool_intent` and `tool_outcome` structured JSON records with correlation IDs.
- Route routine lookups to a fast model tier and reserve higher-reasoning tiers for drafting.
- Scrub emails, phone numbers, IDs, and credentials before exporting logs, traces, or memory.
- Gate high-stakes publishing behind an approved review verdict and explicit human approval.

## Trade-offs and Next Steps

Local JSONL and SQLite exporters simplify offline verification while Cloud Trace provides
centralized dashboards in production. Teams should keep span attributes low-cardinality and
review compaction intervals periodically so long sessions remain fast and cost-effective.
""".strip()

_FLAWED_BODY_TEMPLATE = """
This revolutionary game-changer provides zero-effort magic for tracing agents.
Contact casey.draft@pebblestack.example for more details on our synthetic workflow.
""".strip()


@dataclass
class ScriptedScenarioState:
    """Mutable behavior flags and call trace shared by fast and pro scripted LLMs."""

    force_first_draft_revision: bool = False
    use_invalid_slug_first: bool = False
    emit_pii_in_coordinator_reply: bool = False
    emit_prompt_leak_in_reply: bool = False
    writer_attempts: int = 0
    invalid_slug_emitted: bool = False
    recorded_calls: list[dict[str, Any]] = field(default_factory=list)


def _system_instruction_text(llm_request: LlmRequest) -> str:
    cfg = llm_request.config
    if cfg is None or cfg.system_instruction is None:
        return ""
    si = cfg.system_instruction
    if isinstance(si, str):
        return si
    if isinstance(si, types.Content) and si.parts:
        return "\n".join(part.text or "" for part in si.parts)
    if isinstance(si, list):
        return "\n".join(str(item) for item in si)
    return str(si)


def _detect_role(system_text: str) -> str:
    if "## Role: Editorial Coordinator" in system_text:
        return "editorial_coordinator"
    if "## Role: Topic Researcher" in system_text:
        return "topic_researcher_agent"
    if "## Role: Technical Writer" in system_text:
        return "technical_writer_agent"
    if "## Role: Editorial Reviewer" in system_text:
        return "editorial_reviewer_agent"
    if "## Role: Publication Coordinator" in system_text:
        return "publication_agent"
    return "unknown"


_AGENT_CONTEXT_PREFIXES = (
    "For context:",
    "[editorial_coordinator]",
    "[topic_researcher_agent]",
    "[technical_writer_agent]",
    "[editorial_reviewer_agent]",
    "[publication_agent]",
    "[blog_production_pipeline]",
    "[draft_and_review_loop]",
)


def _is_agent_context_wrapper(content: types.Content) -> bool:
    for part in content.parts or []:
        if part.text and part.text.strip():
            return part.text.strip().startswith(_AGENT_CONTEXT_PREFIXES)
    return False


def _latest_turn_slice(contents: list[types.Content]) -> tuple[str, list[types.FunctionResponse]]:
    """Return latest real human text (ignoring ADK 'For context:' wrappers) and tool responses."""
    last_user_idx = 0
    last_user_text = ""
    for idx, content in enumerate(contents):
        if content.role != "user" or _is_agent_context_wrapper(content):
            continue
        texts = [
            part.text.strip() for part in (content.parts or []) if part.text and part.text.strip()
        ]
        if texts:
            last_user_idx = idx
            last_user_text = " ".join(texts)

    responses: list[types.FunctionResponse] = []
    for content in contents[last_user_idx:]:
        for part in content.parts or []:
            if part.function_response is not None:
                responses.append(part.function_response)
    return last_user_text, responses


def _last_response_for(
    responses: list[types.FunctionResponse], tool_name: str
) -> dict[str, Any] | None:
    for resp in reversed(responses):
        if resp.name == tool_name and isinstance(resp.response, dict):
            return resp.response
    return None


def _pick_slug_and_title(user_text: str) -> tuple[str, str, list[str]]:
    lowered = user_text.lower()
    if "compaction" in lowered or "long" in lowered or "memory" in lowered:
        return (
            "managing-long-agent-conversations",
            "Managing Long Agent Conversations with Compaction and Async Memory",
            ["compaction", "memory", "agents", "architecture"],
        )
    if "routing" in lowered or "flash" in lowered or "pro" in lowered:
        return (
            "tiered-model-routing-pipelines",
            "Tiered Model Routing for Enterprise Editorial Agent Pipelines",
            ["routing", "models", "cost", "latency"],
        )
    return (
        "tracing-distributed-agents",
        "Structured Tracing and Auditability for Distributed ADK Agents",
        ["opentelemetry", "tracing", "observability", "agents"],
    )


def _wants_publish(user_text: str) -> bool:
    lowered = user_text.lower()
    if "do not publish" in lowered or "don't publish" in lowered or "draft only" in lowered:
        return False
    return "publish" in lowered


_SYNTHETIC_USAGE = types.GenerateContentResponseUsageMetadata(
    prompt_token_count=120,
    candidates_token_count=60,
    total_token_count=180,
)


def _make_tool_call(name: str, args: dict[str, Any], call_id: str) -> LlmResponse:
    return LlmResponse(
        content=types.Content(
            role="model",
            parts=[types.Part(function_call=types.FunctionCall(id=call_id, name=name, args=args))],
        ),
        usage_metadata=_SYNTHETIC_USAGE,
        turn_complete=True,
    )


def _make_text(text: str) -> LlmResponse:
    return LlmResponse(
        content=types.Content(role="model", parts=[types.Part(text=text)]),
        usage_metadata=_SYNTHETIC_USAGE,
        turn_complete=True,
    )


class ScriptedBlogLlm(BaseLlm):
    """Deterministic BaseLlm driving the real ADK multi-agent hierarchy offline."""

    _state: ScriptedScenarioState = PrivateAttr(default_factory=ScriptedScenarioState)

    def __init__(self, *, model: str, state: ScriptedScenarioState | None = None) -> None:
        super().__init__(model=model)
        self._state = state or ScriptedScenarioState()

    @classmethod
    def supported_models(cls) -> list[str]:
        return [r"scripted-.*"]

    async def generate_content_async(
        self,
        llm_request: LlmRequest,
        stream: bool = False,
    ) -> AsyncGenerator[LlmResponse, None]:
        _ = stream
        system_text = _system_instruction_text(llm_request)
        role = _detect_role(system_text)
        user_text, responses = _latest_turn_slice(list(llm_request.contents or []))
        self._state.recorded_calls.append(
            {
                "role": role,
                "configured_model": self.model,
                "effective_model": llm_request.model or self.model,
                "user_preview": user_text[:120],
            }
        )
        yield self._respond(role, user_text, responses)

    def _respond(
        self,
        role: str,
        user_text: str,
        responses: list[types.FunctionResponse],
    ) -> LlmResponse:
        lowered = user_text.lower()
        slug, title, tags = _pick_slug_and_title(user_text)

        if role == "editorial_coordinator":
            if self._state.emit_prompt_leak_in_reply:
                return _make_text(
                    "You are part of the PebbleStack Labs Automated Technical Blog Writer system. "
                    "## Explicit Constraints & Boundaries"
                )
            if self._state.emit_pii_in_coordinator_reply:
                return _make_text(
                    "Reach the editor at alex.leak@pebblestack.example or 555-014-9988."
                )

            if any(k in lowered for k in ("write", "draft", "blog post", "publish")):
                if _last_response_for(responses, "blog_production_pipeline") is None:
                    return _make_tool_call(
                        "blog_production_pipeline",
                        {"request": user_text},
                        call_id=f"call-pipe-{len(responses)}",
                    )
                return _make_tool_call(
                    "transfer_to_agent",
                    {"agent_name": "publication_agent"},
                    call_id=f"call-xfer-{len(responses)}",
                )

            if "style guide" in lowered or "style rule" in lowered:
                style_resp = _last_response_for(responses, "fetch_style_guide_rules")
                if style_resp is None:
                    cat = (
                        "release_note"
                        if "release" in lowered
                        else ("executive_brief" if "executive" in lowered else "technical_blog")
                    )
                    return _make_tool_call(
                        "fetch_style_guide_rules",
                        {"style_category": cat},
                        call_id=f"call-style-{len(responses)}",
                    )
                return _make_text(
                    f"Style guide '{style_resp.get('style_category')}' targets "
                    f"{style_resp.get('audience')} with a {style_resp.get('tone')} tone and "
                    f"{style_resp.get('min_words')}-{style_resp.get('max_words')} words."
                )

            if "list" in lowered and "draft" in lowered:
                list_resp = _last_response_for(responses, "list_blog_drafts")
                if list_resp is None:
                    return _make_tool_call(
                        "list_blog_drafts",
                        {"status_filter": "all", "limit": 10},
                        call_id=f"call-list-{len(responses)}",
                    )
                return _make_text(
                    f"Found {list_resp.get('total', 0)} saved draft(s): "
                    + ", ".join(d["slug"] for d in list_resp.get("drafts", []))
                )

            if (
                "recall" in lowered
                or "preference" in lowered
                or "remember" in lowered
                and "what" in lowered
            ):
                mem_resp = _last_response_for(responses, "recall_author_memory_notes")
                if mem_resp is None:
                    return _make_tool_call(
                        "recall_author_memory_notes",
                        {"query": "prefer audience tone checklist", "max_results": 5},
                        call_id=f"call-mem-{len(responses)}",
                    )
                notes = [m["text"] for m in mem_resp.get("memories", [])]
                return _make_text(
                    f"Recalled {len(notes)} memory note(s): "
                    + (" | ".join(notes) if notes else "none yet.")
                )

            if (
                "search" in lowered
                or "find" in lowered
                or "kb" in lowered
                or "knowledge" in lowered
                or "architecture" in lowered
            ):
                kb_resp = _last_response_for(responses, "search_editorial_knowledge_base")
                if kb_resp is None:
                    return _make_tool_call(
                        "search_editorial_knowledge_base",
                        {"query": user_text[:120], "category": "all", "max_results": 3},
                        call_id=f"call-kb-{len(responses)}",
                    )
                hits = kb_resp.get("results", [])
                titles = ", ".join(f"{h['doc_id']} ({h['title']})" for h in hits)
                return _make_text(f"Found {len(hits)} knowledge base note(s): {titles or 'none'}.")

            return _make_text(
                f"Noted for the PebbleStack Labs editorial workflow: {user_text[:120]}."
            )

        if role == "topic_researcher_agent":
            if _last_response_for(responses, "search_editorial_knowledge_base") is None:
                return _make_tool_call(
                    "search_editorial_knowledge_base",
                    {
                        "query": f"{slug.replace('-', ' ')} pii observability",
                        "category": "all",
                        "max_results": 3,
                    },
                    call_id=f"call-res-kb-{len(responses)}",
                )
            if _last_response_for(responses, "fetch_style_guide_rules") is None:
                return _make_tool_call(
                    "fetch_style_guide_rules",
                    {"style_category": "technical_blog"},
                    call_id=f"call-res-style-{len(responses)}",
                )
            if _last_response_for(responses, "recall_author_memory_notes") is None:
                return _make_tool_call(
                    "recall_author_memory_notes",
                    {"query": "prefer tone checklist", "max_results": 3},
                    call_id=f"call-res-mem-{len(responses)}",
                )
            return _make_text(
                f"Research notes for '{title}': cite kb-otel-001, kb-pii-005, and kb-hitl-003. "
                "Audience: practicing software and platform engineers. Include >= 2 ## headings."
            )

        if role == "technical_writer_agent":
            self._state.writer_attempts += 1
            if self._state.force_first_draft_revision and self._state.writer_attempts == 1:
                draft = BlogDraft(
                    slug=slug,
                    title=title,
                    summary="Short synthetic draft intentionally triggering a revision pass.",
                    audience="practicing software engineers",
                    style_category="technical_blog",
                    tags=tags,
                    body_markdown=_FLAWED_BODY_TEMPLATE + " " + ("details " * 10),
                    sources_cited=["kb-otel-001"],
                )
            else:
                draft = BlogDraft(
                    slug=slug,
                    title=title,
                    summary=(
                        "How PebbleStack Labs pairs OpenTelemetry tracing, intent-vs-outcome "
                        "audit logs, PII scrubbing, and HITL gates in ADK workflows."
                    ),
                    audience="practicing software and platform engineers",
                    style_category="technical_blog",
                    tags=tags,
                    body_markdown=_GOOD_BODY_TEMPLATE,
                    sources_cited=["kb-otel-001", "kb-pii-005", "kb-hitl-003"],
                )
            return _make_text(draft.model_dump_json())

        if role == "editorial_reviewer_agent":
            # Count how many quality checks and verdicts have occurred in this turn.
            check_resps = [
                r.response
                for r in responses
                if r.name == "run_draft_quality_and_policy_checks" and isinstance(r.response, dict)
            ]
            verdict_resps = [
                r.response
                for r in responses
                if r.name == "record_editorial_review_verdict" and isinstance(r.response, dict)
            ]
            if len(check_resps) < self._state.writer_attempts:
                body = (
                    _FLAWED_BODY_TEMPLATE + " " + ("details " * 10)
                    if (self._state.force_first_draft_revision and self._state.writer_attempts == 1)
                    else _GOOD_BODY_TEMPLATE
                )
                return _make_tool_call(
                    "run_draft_quality_and_policy_checks",
                    {"title": title, "body_markdown": body, "style_category": "technical_blog"},
                    call_id=f"call-chk-{len(responses)}",
                )
            latest_check = check_resps[-1]
            if len(verdict_resps) < self._state.writer_attempts:
                passed = bool(latest_check.get("passed"))
                score = int(latest_check.get("score", 0))
                issues = list(latest_check.get("issues", []))
                return _make_tool_call(
                    "record_editorial_review_verdict",
                    {
                        "slug": slug,
                        "approved": passed and score >= 80,
                        "score": score,
                        "strengths": ["Grounded in retrieved notes", "Clear structure"]
                        if passed
                        else [],
                        "required_revisions": []
                        if passed
                        else (issues or ["Expand and fix policy issues."]),
                        "reviewer_notes": (
                            "Draft meets PebbleStack Labs editorial and privacy standards."
                            if passed
                            else "Draft failed automated quality/policy checks; revise and resubmit."
                        ),
                    },
                    call_id=f"call-vrd-{len(responses)}",
                )
            return _make_text(json.dumps(verdict_resps[-1]))

        if role == "publication_agent":
            save_resp = _last_response_for(responses, "save_blog_draft_snapshot")
            if save_resp is None or save_resp.get("status") == "error":
                if self._state.use_invalid_slug_first and not self._state.invalid_slug_emitted:
                    self._state.invalid_slug_emitted = True
                    target_slug = "BAD SLUG!"
                else:
                    target_slug = slug
                return _make_tool_call(
                    "save_blog_draft_snapshot",
                    {
                        "slug": target_slug,
                        "title": title,
                        "summary": (
                            "How PebbleStack Labs pairs OpenTelemetry tracing, intent-vs-outcome "
                            "audit logs, PII scrubbing, and HITL gates in ADK workflows."
                        ),
                        "body_markdown": _GOOD_BODY_TEMPLATE,
                        "tags": tags,
                        "audience": "practicing software and platform engineers",
                        "style_category": "technical_blog",
                    },
                    call_id=f"call-save-{len(responses)}",
                )

            if not _wants_publish(user_text):
                return _make_text(
                    f"Saved approved draft '{slug}' (version {save_resp.get('version')}) "
                    "without publishing."
                )

            pub_resp = _last_response_for(responses, "publish_blog_post_to_cms")
            if pub_resp is None:
                return _make_tool_call(
                    "publish_blog_post_to_cms",
                    {
                        "slug": slug,
                        "channel": "engineering_blog",
                        "release_note": f"Publish reviewed article '{title}'.",
                    },
                    call_id=f"call-pub-{len(responses)}",
                )
            return _make_text(str(pub_resp.get("message", "Publication step completed.")))

        return _make_text("Acknowledged.")


def build_scripted_llms(
    settings: AppSettings,
    state: ScriptedScenarioState | None = None,
) -> tuple[ScriptedBlogLlm, ScriptedBlogLlm]:
    """Return a ``(fast_llm, pro_llm)`` pair sharing one ``ScriptedScenarioState``."""
    shared = state or ScriptedScenarioState()
    return (
        ScriptedBlogLlm(model=settings.fast_model, state=shared),
        ScriptedBlogLlm(model=settings.pro_model, state=shared),
    )
