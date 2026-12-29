"""Action-oriented research tools for knowledge-base, style-guide, and memory lookup."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from google.adk.tools.tool_context import ToolContext

from app.memory.store import extract_text_from_content
from app.schemas import (
    FetchStyleGuideInput,
    FetchStyleGuideOutput,
    MemoryNoteHit,
    RecallAuthorMemoryInput,
    RecallAuthorMemoryOutput,
    SearchKnowledgeBaseInput,
    SearchKnowledgeBaseOutput,
)
from app.tools.validation import (
    ToolDependencies,
    attach_tool_schemas,
    build_tool_error,
    validate_tool_input,
)


def build_research_tools(deps: ToolDependencies) -> list[Callable[..., Any]]:
    """Instantiate research tools bound to the supplied dependencies."""

    def search_editorial_knowledge_base(
        query: str,
        category: str = "all",
        max_results: int = 3,
    ) -> dict[str, Any]:
        """Search the PebbleStack Labs editorial knowledge base for grounded technical notes.

        Queries either Google Cloud Vertex AI Search (when configured) or the
        local deterministic synthetic corpus for articles, architecture briefs,
        and playbooks relevant to the given topic.

        Args:
            query: Search keywords or short phrase describing the technical topic
                (2 to 300 characters, e.g., ``"opentelemetry tracing agents"``).
            category: Optional domain filter. Must be one of ``"all"``,
                ``"engineering"``, ``"architecture"``, ``"governance"``, or
                ``"security"``. Defaults to ``"all"``.
            max_results: Maximum number of ranked documents to return (integer
                from 1 to 10). Defaults to ``3``.

        Returns:
            On success, a dictionary matching ``SearchKnowledgeBaseOutput`` with
            keys ``status`` (``"ok"``), ``backend``, ``query``, ``total_hits``,
            and ``results`` (list of hits containing ``doc_id``, ``title``,
            ``category``, ``summary``, ``content``, ``tags``, and
            ``relevance_score``). On failure, a ``ToolErrorResponse`` dictionary
            with ``status="error"`` and ``recovery_instructions``.
        """
        req, err = validate_tool_input(
            SearchKnowledgeBaseInput,
            {"query": query, "category": category, "max_results": max_results},
        )
        if err is not None or req is None:
            return err or {}
        try:
            hits = deps.knowledge_base.search(
                req.query,
                category=req.category,
                max_results=req.max_results,
            )
        except Exception as exc:
            return build_tool_error(
                error_code="KNOWLEDGE_BASE_UNAVAILABLE",
                message=f"Knowledge base search failed: {type(exc).__name__}.",
                recovery_instructions=[
                    "Verify the knowledge base backend configuration or try a simpler query.",
                    "If the backend remains unavailable, inform the user that grounded notes "
                    "could not be retrieved and do not fabricate citations.",
                ],
                retryable=True,
            )
        return SearchKnowledgeBaseOutput(
            backend=deps.knowledge_base.backend_name,
            query=req.query,
            total_hits=len(hits),
            results=hits,
        ).model_dump()

    def fetch_style_guide_rules(style_category: str = "technical_blog") -> dict[str, Any]:
        """Fetch PebbleStack Labs editorial style-guide rules for a publication format.

        Retrieves target audience, tone, required Markdown sections, word-count
        limits, maximum title length, banned phrases, and writing rules.

        Args:
            style_category: Publication format identifier. Must be one of
                ``"technical_blog"``, ``"release_note"``, or
                ``"executive_brief"``. Defaults to ``"technical_blog"``.

        Returns:
            On success, a dictionary matching ``FetchStyleGuideOutput`` with
            keys ``status`` (``"ok"``), ``style_category``, ``audience``,
            ``tone``, ``required_sections``, ``min_words``, ``max_words``,
            ``max_title_length``, ``banned_phrases``, and ``rules``. On failure,
            a ``ToolErrorResponse`` dictionary with ``status="error"`` and
            ``recovery_instructions``.
        """
        req, err = validate_tool_input(FetchStyleGuideInput, {"style_category": style_category})
        if err is not None or req is None:
            return err or {}
        try:
            guide = deps.knowledge_base.get_style_guide(req.style_category)
        except KeyError as exc:
            return build_tool_error(
                error_code="STYLE_GUIDE_NOT_FOUND",
                message=str(exc),
                recovery_instructions=[
                    "Retry with one of: 'technical_blog', 'release_note', or 'executive_brief'."
                ],
                retryable=True,
            )
        min_words, max_words = guide["word_count_range"]
        return FetchStyleGuideOutput(
            style_category=req.style_category,
            audience=guide["audience"],
            tone=guide["tone"],
            required_sections=list(guide["required_sections"]),
            min_words=int(min_words),
            max_words=int(max_words),
            max_title_length=int(guide["max_title_length"]),
            banned_phrases=list(guide["banned_phrases"]),
            rules=list(guide["rules"]),
        ).model_dump()

    async def recall_author_memory_notes(
        query: str,
        tool_context: ToolContext,
        max_results: int = 5,
    ) -> dict[str, Any]:
        """Recall PII-scrubbed long-term author preferences and prior draft notes.

        Searches the ADK-configured persistent memory service (local SQLite
        memory store or Vertex AI Memory Bank) scoped to the active user.

        Args:
            query: Keywords describing the preference or past topic to recall
                (2 to 300 characters, e.g., ``"preferred tone audience"``).
            tool_context: ADK-injected execution context providing access to the
                configured memory service.
            max_results: Maximum number of memory notes to return (integer from
                1 to 10). Defaults to ``5``.

        Returns:
            On success, a dictionary matching ``RecallAuthorMemoryOutput`` with
            keys ``status`` (``"ok"``), ``query``, ``total_hits``, and
            ``memories`` (list of ``{author, text, timestamp}`` entries). On
            failure, a ``ToolErrorResponse`` dictionary with
            ``recovery_instructions``.
        """
        req, err = validate_tool_input(
            RecallAuthorMemoryInput,
            {"query": query, "max_results": max_results},
        )
        if err is not None or req is None:
            return err or {}
        try:
            if deps.memory_service is not None:
                response = await deps.memory_service.search_memory(
                    app_name=tool_context.session.app_name,
                    user_id=tool_context.user_id,
                    query=req.query,
                )
            else:
                response = await tool_context.search_memory(req.query)
        except Exception as exc:
            return build_tool_error(
                error_code="MEMORY_SEARCH_FAILED",
                message=f"Unable to search author memory: {type(exc).__name__}.",
                recovery_instructions=[
                    "Continue drafting with default style-guide preferences.",
                    "Mention to the user that prior long-term memory could not be queried.",
                ],
                retryable=False,
            )

        hits = [
            MemoryNoteHit(
                author=entry.author or "memory",
                text=extract_text_from_content(entry.content),
                timestamp=entry.timestamp,
            )
            for entry in response.memories[: req.max_results]
        ]
        return RecallAuthorMemoryOutput(
            query=req.query,
            total_hits=len(hits),
            memories=hits,
        ).model_dump()

    return [
        attach_tool_schemas(
            search_editorial_knowledge_base,
            input_schema=SearchKnowledgeBaseInput,
            output_schema=SearchKnowledgeBaseOutput,
        ),
        attach_tool_schemas(
            fetch_style_guide_rules,
            input_schema=FetchStyleGuideInput,
            output_schema=FetchStyleGuideOutput,
        ),
        attach_tool_schemas(
            recall_author_memory_notes,
            input_schema=RecallAuthorMemoryInput,
            output_schema=RecallAuthorMemoryOutput,
        ),
    ]
