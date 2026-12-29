"""Strict Pydantic v2 schemas for tool contracts and structured agent outputs."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

SLUG_PATTERN = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"
PublishChannel = Literal["engineering_blog", "developer_changelog", "internal_digest"]
StyleGuideCategory = Literal["technical_blog", "release_note", "executive_brief"]
KnowledgeCategory = Literal["all", "engineering", "architecture", "governance", "security"]
DraftStatus = Literal["draft", "approved", "published"]


class StrictSchema(BaseModel):
    """Base schema rejecting unknown fields and stripping outer whitespace on strings."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


# ---------------------------------------------------------------------------
# Shared error envelope (Criterion 4: Guided Error Handling)
# ---------------------------------------------------------------------------


class ToolErrorResponse(StrictSchema):
    """Structured error payload returned by tools instead of raising unhandled exceptions."""

    status: Literal["error"] = "error"
    error_code: str = Field(..., description="Machine-readable error category identifier.")
    message: str = Field(..., description="Clear human-readable summary of what went wrong.")
    recovery_instructions: list[str] = Field(
        ...,
        min_length=1,
        description="Concrete step-by-step instructions the agent can follow to recover.",
    )
    field_errors: dict[str, str] = Field(
        default_factory=dict,
        description="Optional mapping of invalid input parameter names to validation reasons.",
    )
    retryable: bool = Field(
        default=True,
        description="Whether retrying with corrected inputs or prerequisites can succeed.",
    )


# ---------------------------------------------------------------------------
# Structured LLM outputs (Criterion 3: Explicit JSON Schemas)
# ---------------------------------------------------------------------------


class ResearchBrief(StrictSchema):
    """Structured synthesis of retrieved background material and style constraints."""

    topic: str = Field(..., min_length=3, max_length=200)
    target_audience: str = Field(..., min_length=3, max_length=200)
    style_category: StyleGuideCategory = "technical_blog"
    key_facts: list[str] = Field(..., min_length=1, max_length=12)
    source_doc_ids: list[str] = Field(default_factory=list, max_length=10)
    outline_headings: list[str] = Field(..., min_length=2, max_length=8)


class BlogDraft(StrictSchema):
    """Structured technical blog draft emitted by the technical writer agent."""

    slug: str = Field(
        ...,
        pattern=SLUG_PATTERN,
        min_length=3,
        max_length=80,
        description="URL-safe lowercase hyphenated identifier (e.g., 'tracing-adk-agents').",
    )
    title: str = Field(..., min_length=10, max_length=110)
    summary: str = Field(..., min_length=20, max_length=320)
    audience: str = Field(..., min_length=3, max_length=160)
    style_category: StyleGuideCategory = "technical_blog"
    tags: list[str] = Field(..., min_length=1, max_length=8)
    body_markdown: str = Field(
        ...,
        min_length=200,
        description="Complete Markdown body using ## headings for each major section.",
    )
    sources_cited: list[str] = Field(default_factory=list, max_length=10)

    @field_validator("tags")
    @classmethod
    def _normalize_tags(cls, value: list[str]) -> list[str]:
        cleaned = [tag.strip().lower() for tag in value if tag.strip()]
        if not cleaned:
            raise ValueError("Provide at least one non-empty tag.")
        return list(dict.fromkeys(cleaned))


class EditorialReview(StrictSchema):
    """Structured verdict produced by the editorial reviewer agent."""

    slug: str = Field(..., pattern=SLUG_PATTERN, min_length=3, max_length=80)
    approved: bool = Field(
        ..., description="True only when the draft meets quality and safety bar."
    )
    score: int = Field(..., ge=0, le=100, description="Overall rubric score from 0 to 100.")
    strengths: list[str] = Field(default_factory=list, max_length=8)
    required_revisions: list[str] = Field(default_factory=list, max_length=12)
    reviewer_notes: str = Field(..., min_length=10, max_length=600)


# ---------------------------------------------------------------------------
# Tool input / output schemas
# ---------------------------------------------------------------------------


class SearchKnowledgeBaseInput(StrictSchema):
    """Input arguments for ``search_editorial_knowledge_base``."""

    query: str = Field(..., min_length=2, max_length=300)
    category: KnowledgeCategory = "all"
    max_results: int = Field(default=3, ge=1, le=10)


class KnowledgeDocumentHit(StrictSchema):
    """Single knowledge base search result."""

    doc_id: str
    title: str
    category: str
    summary: str
    content: str
    tags: list[str] = Field(default_factory=list)
    relevance_score: float = Field(..., ge=0.0)


class SearchKnowledgeBaseOutput(StrictSchema):
    """Output payload for ``search_editorial_knowledge_base``."""

    status: Literal["ok"] = "ok"
    backend: str
    query: str
    total_hits: int = Field(..., ge=0)
    results: list[KnowledgeDocumentHit]


class FetchStyleGuideInput(StrictSchema):
    """Input arguments for ``fetch_style_guide_rules``."""

    style_category: StyleGuideCategory


class FetchStyleGuideOutput(StrictSchema):
    """Output payload for ``fetch_style_guide_rules``."""

    status: Literal["ok"] = "ok"
    style_category: StyleGuideCategory
    audience: str
    tone: str
    required_sections: list[str]
    min_words: int
    max_words: int
    max_title_length: int
    banned_phrases: list[str]
    rules: list[str]


class RecallAuthorMemoryInput(StrictSchema):
    """Input arguments for ``recall_author_memory_notes``."""

    query: str = Field(..., min_length=2, max_length=300)
    max_results: int = Field(default=5, ge=1, le=10)


class MemoryNoteHit(StrictSchema):
    """Single recalled long-term memory entry."""

    author: str
    text: str
    timestamp: str | None = None


class RecallAuthorMemoryOutput(StrictSchema):
    """Output payload for ``recall_author_memory_notes``."""

    status: Literal["ok"] = "ok"
    query: str
    total_hits: int = Field(..., ge=0)
    memories: list[MemoryNoteHit]


class DraftQualityCheckInput(StrictSchema):
    """Input arguments for ``run_draft_quality_and_policy_checks``."""

    title: str = Field(..., min_length=1, max_length=200)
    body_markdown: str = Field(..., min_length=20, max_length=40000)
    style_category: StyleGuideCategory = "technical_blog"


class DraftQualityCheckOutput(StrictSchema):
    """Output payload for ``run_draft_quality_and_policy_checks``."""

    status: Literal["ok"] = "ok"
    passed: bool
    score: int = Field(..., ge=0, le=100)
    word_count: int = Field(..., ge=0)
    heading_count: int = Field(..., ge=0)
    pii_findings: list[str] = Field(default_factory=list)
    banned_phrase_hits: list[str] = Field(default_factory=list)
    issues: list[str] = Field(default_factory=list)


class RecordEditorialReviewInput(EditorialReview):
    """Input arguments for ``record_editorial_review_verdict``."""


class RecordEditorialReviewOutput(StrictSchema):
    """Output payload for ``record_editorial_review_verdict``."""

    status: Literal["ok"] = "ok"
    slug: str
    approved: bool
    score: int
    loop_escalated: bool
    message: str


class SaveBlogDraftInput(StrictSchema):
    """Input arguments for ``save_blog_draft_snapshot``."""

    slug: str = Field(..., pattern=SLUG_PATTERN, min_length=3, max_length=80)
    title: str = Field(..., min_length=10, max_length=110)
    summary: str = Field(..., min_length=20, max_length=320)
    body_markdown: str = Field(..., min_length=200, max_length=40000)
    tags: list[str] = Field(default_factory=list, max_length=8)
    audience: str = Field(default="software engineers", min_length=3, max_length=160)
    style_category: StyleGuideCategory = "technical_blog"


class SaveBlogDraftOutput(StrictSchema):
    """Output payload for ``save_blog_draft_snapshot``."""

    status: Literal["ok"] = "ok"
    slug: str
    version: int = Field(..., ge=1)
    draft_status: DraftStatus
    updated_at: str


class ListBlogDraftsInput(StrictSchema):
    """Input arguments for ``list_blog_drafts``."""

    status_filter: Literal["all", "draft", "approved", "published"] = "all"
    limit: int = Field(default=10, ge=1, le=50)


class BlogDraftSummary(StrictSchema):
    """Compact summary record returned when listing saved drafts."""

    slug: str
    title: str
    status: DraftStatus
    version: int
    review_score: int | None = None
    updated_at: str


class ListBlogDraftsOutput(StrictSchema):
    """Output payload for ``list_blog_drafts``."""

    status: Literal["ok"] = "ok"
    total: int = Field(..., ge=0)
    drafts: list[BlogDraftSummary]


class PublishBlogPostInput(StrictSchema):
    """Input arguments for ``publish_blog_post_to_cms``."""

    slug: str = Field(..., pattern=SLUG_PATTERN, min_length=3, max_length=80)
    channel: PublishChannel = "engineering_blog"
    release_note: str = Field(default="Initial publication", min_length=3, max_length=240)


class PublishBlogPostOutput(StrictSchema):
    """Output payload for ``publish_blog_post_to_cms``."""

    status: Literal["awaiting_human_confirmation", "published", "rejected"]
    published: bool
    slug: str
    channel: PublishChannel
    publication_id: str | None = None
    approved_by: str | None = None
    published_path: str | None = None
    message: str


class SelfEvalResult(StrictSchema):
    """Deterministic self-evaluation score recorded by the guardrail plugin."""

    passed: bool
    score: int = Field(..., ge=0, le=100)
    pii_detected: list[str] = Field(default_factory=list)
    flags: list[str] = Field(default_factory=list)
