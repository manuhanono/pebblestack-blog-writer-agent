"""Tests for Criteria 1-4: docstrings, descriptive naming, schemas, and guided errors."""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest
from google.adk.tools.function_tool import FunctionTool
from pydantic import ValidationError

from app.adapters import LocalSyntheticKnowledgeAdapter, RegexPiiScrubber
from app.memory import SqliteBlogStore
from app.schemas import BlogDraft, ToolErrorResponse
from app.tools import (
    ToolDependencies,
    build_editorial_tools,
    build_publishing_tools,
    build_research_tools,
    export_tool_json_schemas,
)
from app.tools.publishing_tools import _write_published_markdown
from tests.conftest import FakeToolContext

GENERIC_NAMES = {"search", "get", "set", "update", "save", "delete", "run", "publish", "list"}
EXPECTED_TOOL_NAMES = {
    "search_editorial_knowledge_base",
    "fetch_style_guide_rules",
    "recall_author_memory_notes",
    "run_draft_quality_and_policy_checks",
    "record_editorial_review_verdict",
    "save_blog_draft_snapshot",
    "list_blog_drafts",
    "publish_blog_post_to_cms",
}


def _make_deps(tmp_path: Path) -> ToolDependencies:
    return ToolDependencies(
        knowledge_base=LocalSyntheticKnowledgeAdapter(),
        store=SqliteBlogStore(tmp_path / "blog.db"),
        scrubber=RegexPiiScrubber(),
        published_dir=tmp_path / "published",
    )


def test_all_tools_have_descriptive_names_and_complete_docstrings(tmp_path: Path) -> None:
    deps = _make_deps(tmp_path)
    tools = [
        *build_research_tools(deps),
        *build_editorial_tools(deps),
        *build_publishing_tools(deps),
    ]
    names = {fn.__name__ for fn in tools}
    assert names == EXPECTED_TOOL_NAMES
    assert names.isdisjoint(GENERIC_NAMES)

    for fn in tools:
        assert "_" in fn.__name__, f"Tool name should be specific and multi-word: {fn.__name__}"
        doc = inspect.getdoc(fn) or ""
        assert "Args:" in doc, f"{fn.__name__} missing Args section in docstring"
        assert "Returns:" in doc, f"{fn.__name__} missing Returns section in docstring"
        for param_name in inspect.signature(fn).parameters:
            assert f"{param_name}:" in doc, f"{fn.__name__} missing doc for param {param_name}"

        # ADK FunctionTool builds a valid declaration and strips tool_context automatically.
        decl = FunctionTool(fn)._get_declaration()
        assert decl is not None
        assert decl.name == fn.__name__


def test_schemas_are_strict_and_exportable(tmp_path: Path) -> None:
    deps = _make_deps(tmp_path)
    tools = [
        *build_research_tools(deps),
        *build_editorial_tools(deps),
        *build_publishing_tools(deps),
    ]
    exported = export_tool_json_schemas(tools)
    assert set(exported) == EXPECTED_TOOL_NAMES
    for name, contract in exported.items():
        assert contract["input_schema"] is not None, name
        assert contract["output_schema"] is not None, name
        assert contract["input_schema"].get("additionalProperties") is False

    # Extra unknown fields and bad slugs are rejected by BlogDraft.
    with pytest.raises(ValidationError):
        BlogDraft(
            slug="INVALID SLUG!",
            title="Valid Title Here",
            summary="A valid summary explaining the synthetic article.",
            audience="engineers",
            tags=["tracing"],
            body_markdown="x" * 220,
            unexpected_field="nope",  # type: ignore[call-arg]
        )


def test_guided_error_handling_returns_structured_recovery_instructions(tmp_path: Path) -> None:
    deps = _make_deps(tmp_path)
    search_tool = {fn.__name__: fn for fn in build_research_tools(deps)}[
        "search_editorial_knowledge_base"
    ]
    bad_search = search_tool(query="a", category="unknown_cat", max_results=99)
    parsed = ToolErrorResponse.model_validate(bad_search)
    assert parsed.error_code == "INVALID_TOOL_ARGUMENTS"
    assert {"query", "category", "max_results"}.issubset(parsed.field_errors)
    assert parsed.recovery_instructions

    publish_tool = {fn.__name__: fn for fn in build_publishing_tools(deps)}[
        "publish_blog_post_to_cms"
    ]
    ctx = FakeToolContext()
    missing = publish_tool(slug="nonexistent-post", tool_context=ctx)
    parsed_missing = ToolErrorResponse.model_validate(missing)
    assert parsed_missing.error_code == "DRAFT_NOT_FOUND"
    assert any("save_blog_draft_snapshot" in step for step in parsed_missing.recovery_instructions)

    verdict_tool = {fn.__name__: fn for fn in build_editorial_tools(deps)}[
        "record_editorial_review_verdict"
    ]
    ctx.state["last_quality_check"] = {"passed": False, "issues": ["Too short"]}
    bad_approval = verdict_tool(
        slug="sample-post",
        approved=True,
        score=90,
        reviewer_notes="Attempting to approve a failing draft.",
        tool_context=ctx,
    )
    assert ToolErrorResponse.model_validate(bad_approval).error_code == "QUALITY_CHECK_FAILED"


def test_publish_markdown_blocks_path_traversal_and_sql_injection(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Unsafe slug"):
        _write_published_markdown(
            tmp_path / "published",
            "../../escape",
            {
                "title": "t",
                "audience": "a",
                "style_category": "technical_blog",
                "body_markdown": "b",
            },
            "engineering_blog",
        )

    store = SqliteBlogStore(tmp_path / "blog.db")
    store.save_draft(
        slug="safe-post",
        title="Safe Post Title",
        summary="Summary text that is long enough to validate.",
        body_markdown="x" * 220,
        tags=["security"],
        audience="engineers",
        style_category="technical_blog",
    )
    # SQL injection payload returns None without altering or exposing other rows.
    assert store.get_draft("safe-post' OR '1'='1") is None
    assert len(store.list_drafts()) == 1
