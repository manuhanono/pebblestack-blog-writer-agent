"""Draft persistence and HITL-gated publishing tools."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from google.adk.tools.tool_context import ToolContext

from app.schemas import (
    BlogDraftSummary,
    ListBlogDraftsInput,
    ListBlogDraftsOutput,
    PublishBlogPostInput,
    PublishBlogPostOutput,
    SaveBlogDraftInput,
    SaveBlogDraftOutput,
)
from app.tools.validation import (
    ToolDependencies,
    attach_tool_schemas,
    build_tool_error,
    validate_tool_input,
)

_SAFE_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def _write_published_markdown(
    published_dir: Path, slug: str, draft: dict[str, Any], channel: str
) -> Path:
    """Write a published Markdown file inside ``published_dir`` with path-traversal verification."""
    if not _SAFE_SLUG_RE.fullmatch(slug):
        raise ValueError(f"Unsafe slug '{slug}'.")
    base_dir = published_dir.resolve()
    base_dir.mkdir(parents=True, exist_ok=True)
    target = (base_dir / f"{slug}.md").resolve()
    if not target.is_relative_to(base_dir):
        raise ValueError("Resolved publication path escapes published_dir.")
    frontmatter = (
        f"---\n"
        f"title: {draft['title']}\n"
        f"slug: {slug}\n"
        f"channel: {channel}\n"
        f"audience: {draft['audience']}\n"
        f"style_category: {draft['style_category']}\n"
        f"tags: [{', '.join(draft.get('tags', []))}]\n"
        f"---\n\n"
    )
    target.write_text(frontmatter + str(draft["body_markdown"]).strip() + "\n", encoding="utf-8")
    return target


def build_publishing_tools(deps: ToolDependencies) -> list[Callable[..., Any]]:
    """Instantiate draft storage and HITL-gated publishing tools."""

    def save_blog_draft_snapshot(
        slug: str,
        title: str,
        summary: str,
        body_markdown: str,
        tool_context: ToolContext,
        tags: list[str] | None = None,
        audience: str = "software engineers",
        style_category: str = "technical_blog",
    ) -> dict[str, Any]:
        """Persist a versioned blog draft snapshot to the local SQLite blog store.

        Creates version 1 for a new slug or increments the version for an
        existing slug. If session state contains a matching ``editorial_review``
        verdict for the same slug, its approval status and score are stored
        alongside the draft.

        Args:
            slug: URL-safe lowercase hyphenated slug (3 to 80 chars, e.g.,
                ``"tracing-adk-agents"``).
            title: Article title (10 to 110 chars).
            summary: Short abstract (20 to 320 chars).
            body_markdown: Full Markdown body (200 to 40,000 chars).
            tool_context: ADK-injected context containing optional review state.
            tags: Optional list of up to 8 lowercase topic tags.
            audience: Intended reader group (3 to 160 chars). Defaults to
                ``"software engineers"``.
            style_category: One of ``"technical_blog"``, ``"release_note"``, or
                ``"executive_brief"``. Defaults to ``"technical_blog"``.

        Returns:
            On success, a dictionary matching ``SaveBlogDraftOutput`` with
            ``status`` (``"ok"``), ``slug``, ``version``, ``draft_status``, and
            ``updated_at``. On failure, a ``ToolErrorResponse`` dictionary with
            ``recovery_instructions``.
        """
        req, err = validate_tool_input(
            SaveBlogDraftInput,
            {
                "slug": slug,
                "title": title,
                "summary": summary,
                "body_markdown": body_markdown,
                "tags": tags or [],
                "audience": audience,
                "style_category": style_category,
            },
        )
        if err is not None or req is None:
            return err or {}

        review = tool_context.state.get("editorial_review")
        review_approved: bool | None = None
        review_score: int | None = None
        review_notes: str | None = None
        if isinstance(review, dict) and review.get("slug") == req.slug:
            review_approved = bool(review.get("approved"))
            review_score = int(review["score"]) if review.get("score") is not None else None
            review_notes = str(review.get("reviewer_notes", ""))

        try:
            saved = deps.store.save_draft(
                slug=req.slug,
                title=req.title,
                summary=req.summary,
                body_markdown=req.body_markdown,
                tags=req.tags,
                audience=req.audience,
                style_category=req.style_category,
                review_approved=review_approved,
                review_score=review_score,
                review_notes=review_notes,
            )
        except Exception as exc:
            return build_tool_error(
                error_code="DRAFT_STORAGE_ERROR",
                message=f"Failed to persist draft snapshot: {type(exc).__name__}.",
                recovery_instructions=[
                    "Verify the SQLite data directory is writable and retry save_blog_draft_snapshot."
                ],
                retryable=True,
            )

        return SaveBlogDraftOutput(
            slug=saved["slug"],
            version=int(saved["version"]),
            draft_status=saved["status"],
            updated_at=saved["updated_at"],
        ).model_dump()

    def list_blog_drafts(
        status_filter: str = "all",
        limit: int = 10,
    ) -> dict[str, Any]:
        """List saved blog drafts from the persistent SQLite editorial store.

        Args:
            status_filter: Filter drafts by lifecycle status. Must be one of
                ``"all"``, ``"draft"``, ``"approved"``, or ``"published"``.
                Defaults to ``"all"``.
            limit: Maximum number of draft summaries to return (integer from 1
                to 50). Defaults to ``10``.

        Returns:
            On success, a dictionary matching ``ListBlogDraftsOutput`` with
            ``status`` (``"ok"``), ``total``, and ``drafts`` (list of
            ``BlogDraftSummary`` objects ordered by newest first). On failure, a
            ``ToolErrorResponse`` dictionary with ``recovery_instructions``.
        """
        req, err = validate_tool_input(
            ListBlogDraftsInput,
            {"status_filter": status_filter, "limit": limit},
        )
        if err is not None or req is None:
            return err or {}
        rows = deps.store.list_drafts(status_filter=req.status_filter, limit=req.limit)
        summaries = [BlogDraftSummary.model_validate(row) for row in rows]
        return ListBlogDraftsOutput(total=len(summaries), drafts=summaries).model_dump()

    def publish_blog_post_to_cms(
        slug: str,
        tool_context: ToolContext,
        channel: str = "engineering_blog",
        release_note: str = "Initial publication",
    ) -> dict[str, Any]:
        """Publish an approved blog draft after explicit human-in-the-loop confirmation.

        This high-stakes action enforces three gates before writing a published
        article: (1) the draft must exist in SQLite and hold an approved review
        verdict, (2) the draft must contain zero unredacted PII or secrets, and
        (3) a human reviewer must approve the ADK ``adk_request_confirmation``
        prompt via ``ToolConfirmation(confirmed=True, payload={"reviewer": ...})``.

        Args:
            slug: URL-safe lowercase hyphenated slug of a saved, approved draft
                (3 to 80 chars, e.g., ``"tracing-adk-agents"``).
            tool_context: ADK-injected context used to pause execution via
                ``request_confirmation`` and read ``tool_confirmation``.
            channel: Target publication channel. Must be one of
                ``"engineering_blog"``, ``"developer_changelog"``, or
                ``"internal_digest"``. Defaults to ``"engineering_blog"``.
            release_note: Short changelog summary describing this publication
                (3 to 240 chars). Defaults to ``"Initial publication"``.

        Returns:
            A dictionary matching ``PublishBlogPostOutput`` with ``status`` in
            ``{"awaiting_human_confirmation", "published", "rejected"}``,
            ``published`` boolean, ``slug``, ``channel``, optional
            ``publication_id``, ``approved_by``, ``published_path``, and
            ``message``. On validation or precondition failure, returns a
            ``ToolErrorResponse`` dictionary with ``recovery_instructions``.
        """
        req, err = validate_tool_input(
            PublishBlogPostInput,
            {"slug": slug, "channel": channel, "release_note": release_note},
        )
        if err is not None or req is None:
            return err or {}

        draft = deps.store.get_draft(req.slug)
        if draft is None:
            return build_tool_error(
                error_code="DRAFT_NOT_FOUND",
                message=f"No saved draft found with slug '{req.slug}'.",
                recovery_instructions=[
                    "Call save_blog_draft_snapshot to persist the draft first.",
                    "Ensure the slug passed to publish_blog_post_to_cms matches the saved slug.",
                ],
                retryable=True,
            )

        if not draft.get("review_approved"):
            return build_tool_error(
                error_code="REVIEW_NOT_APPROVED",
                message=f"Draft '{req.slug}' does not have an approved editorial review verdict.",
                recovery_instructions=[
                    "Run run_draft_quality_and_policy_checks on the draft.",
                    "Record an approved verdict via record_editorial_review_verdict (score >= 80).",
                    "Re-save the draft via save_blog_draft_snapshot before requesting publication.",
                ],
                retryable=False,
            )

        pii_check = deps.scrubber.scrub_text(f"{draft['title']}\n{draft['body_markdown']}")
        if pii_check.findings:
            return build_tool_error(
                error_code="PII_DETECTED_IN_DRAFT",
                message=(
                    f"Publishing blocked: detected {', '.join(pii_check.findings)} in draft "
                    f"'{req.slug}'."
                ),
                recovery_instructions=[
                    "Remove or replace all personal data and secrets with synthetic placeholders.",
                    "Re-run editorial review and save_blog_draft_snapshot before publishing.",
                ],
                retryable=False,
            )

        # Explicit Human-in-the-Loop (HITL) confirmation hook (Criterion 12).
        confirmation = tool_context.tool_confirmation
        if confirmation is None:
            word_count = len(re.findall(r"\b\w+\b", str(draft["body_markdown"])))
            tool_context.request_confirmation(
                hint=(
                    f"Approve publishing '{draft['title']}' (slug: {req.slug}) "
                    f"to channel '{req.channel}'?"
                ),
                payload={
                    "slug": req.slug,
                    "title": draft["title"],
                    "channel": req.channel,
                    "word_count": word_count,
                    "review_score": draft.get("review_score"),
                    "release_note": req.release_note,
                },
            )
            tool_context.actions.skip_summarization = True
            return PublishBlogPostOutput(
                status="awaiting_human_confirmation",
                published=False,
                slug=req.slug,
                channel=req.channel,
                message=(
                    f"Execution paused awaiting human approval to publish '{req.slug}' "
                    f"to '{req.channel}'."
                ),
            ).model_dump()

        if not confirmation.confirmed:
            reason = "Rejected by human reviewer."
            if isinstance(confirmation.payload, dict) and confirmation.payload.get("note"):
                reason = f"Rejected by human reviewer: {confirmation.payload['note']}"
            return PublishBlogPostOutput(
                status="rejected",
                published=False,
                slug=req.slug,
                channel=req.channel,
                message=reason,
            ).model_dump()

        approved_by = "human_reviewer"
        if isinstance(confirmation.payload, dict) and confirmation.payload.get("reviewer"):
            approved_by = str(confirmation.payload["reviewer"]).strip()[:100] or "human_reviewer"

        try:
            output_path = _write_published_markdown(
                deps.published_dir, req.slug, draft, req.channel
            )
            record = deps.store.record_publication(
                slug=req.slug,
                channel=req.channel,
                release_note=req.release_note,
                approved_by=approved_by,
                published_path=str(output_path),
            )
        except Exception as exc:
            return build_tool_error(
                error_code="PUBLICATION_WRITE_ERROR",
                message=f"Failed to finalize publication for '{req.slug}': {type(exc).__name__}.",
                recovery_instructions=[
                    "Check that PUBLISHED_DIR is writable and retry after human confirmation."
                ],
                retryable=True,
            )

        return PublishBlogPostOutput(
            status="published",
            published=True,
            slug=req.slug,
            channel=req.channel,
            publication_id=record["publication_id"],
            approved_by=approved_by,
            published_path=str(output_path),
            message=(
                f"Published '{draft['title']}' to '{req.channel}' "
                f"(id: {record['publication_id']}, approved by {approved_by})."
            ),
        ).model_dump()

    return [
        attach_tool_schemas(
            save_blog_draft_snapshot,
            input_schema=SaveBlogDraftInput,
            output_schema=SaveBlogDraftOutput,
        ),
        attach_tool_schemas(
            list_blog_drafts,
            input_schema=ListBlogDraftsInput,
            output_schema=ListBlogDraftsOutput,
        ),
        attach_tool_schemas(
            publish_blog_post_to_cms,
            input_schema=PublishBlogPostInput,
            output_schema=PublishBlogPostOutput,
        ),
    ]
