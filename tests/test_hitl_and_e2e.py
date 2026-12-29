"""Tests for Criterion 12: HITL confirmation gate (pause, reject, approve) and revision loop."""

from __future__ import annotations

import asyncio
from pathlib import Path

from evals.offline_llm import ScriptedScenarioState
from tests.conftest import FakeToolContext


def test_hitl_pause_and_approve_publishes_post(runtime_factory) -> None:
    async def _run() -> None:
        rt, _, _, _ = runtime_factory()
        try:
            turn = await rt.run_turn(
                user_id="pub-user",
                message="Write and publish a technical blog post about OpenTelemetry tracing.",
            )
            assert turn.pending_confirmation is not None
            assert turn.pending_confirmation.original_tool_name == "publish_blog_post_to_cms"
            assert turn.pending_confirmation.payload["slug"] == "tracing-distributed-agents"
            # Nothing is published while paused awaiting human confirmation.
            assert rt.store.list_publications() == []

            resumed = await rt.submit_confirmation(
                user_id="pub-user",
                session_id=turn.session_id,
                pending=turn.pending_confirmation,
                approved=True,
                reviewer="morgan-lead",
                note="Looks accurate.",
            )
            assert "published" in resumed.final_text.lower()
            pubs = rt.store.list_publications()
            assert len(pubs) == 1
            assert pubs[0]["approved_by"] == "morgan-lead"
            assert Path(pubs[0]["published_path"]).is_file()
        finally:
            await rt.close()

    asyncio.run(_run())


def test_hitl_pause_and_reject_prevents_publication(runtime_factory) -> None:
    async def _run() -> None:
        rt, _, _, _ = runtime_factory()
        try:
            turn = await rt.run_turn(
                user_id="pub-user",
                message="Write and publish a technical blog post about tiered model routing.",
            )
            assert turn.pending_confirmation is not None
            resumed = await rt.submit_confirmation(
                user_id="pub-user",
                session_id=turn.session_id,
                pending=turn.pending_confirmation,
                approved=False,
                reviewer="morgan-lead",
                note="Hold for next sprint.",
            )
            assert "rejected" in resumed.final_text.lower()
            assert rt.store.list_publications() == []
            draft = rt.store.get_draft("tiered-model-routing-pipelines")
            assert draft is not None and draft["status"] == "approved"
        finally:
            await rt.close()

    asyncio.run(_run())


def test_publish_rejects_unapproved_draft_before_hitl(runtime_factory) -> None:
    rt, _, _, _ = runtime_factory()
    try:
        tools = {fn.__name__: fn for fn in rt.tools}
        ctx = FakeToolContext()
        tools["save_blog_draft_snapshot"](
            slug="unreviewed-post",
            title="Unreviewed Draft Title",
            summary="A valid summary explaining an unreviewed draft.",
            body_markdown="word " * 80,
            tool_context=ctx,
        )
        res = tools["publish_blog_post_to_cms"](slug="unreviewed-post", tool_context=ctx)
        assert res["status"] == "error"
        assert res["error_code"] == "REVIEW_NOT_APPROVED"
        assert ctx.confirmation_requests == []
    finally:
        asyncio.run(rt.close())


def test_draft_review_loop_revises_flawed_draft_and_exits_on_approval(runtime_factory) -> None:
    async def _run() -> None:
        scenario = ScriptedScenarioState(force_first_draft_revision=True)
        rt, _, _, _ = runtime_factory(state=scenario)
        try:
            turn = await rt.run_turn(
                user_id="rev-user",
                message="Draft a technical blog post about OpenTelemetry tracing. Do not publish.",
            )
            assert scenario.writer_attempts == 2
            assert turn.tool_calls.count("run_draft_quality_and_policy_checks") == 2
            assert turn.tool_calls.count("record_editorial_review_verdict") == 2
            assert "Saved approved draft" in turn.final_text
        finally:
            await rt.close()

    asyncio.run(_run())
