"""Tests for Criteria 6, 7, and 8: compaction, persistent sessions, and async memory."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

from google.adk.events.event import Event
from google.adk.memory.memory_entry import MemoryEntry
from google.genai import types

from app.adapters.pii import RegexPiiScrubber
from app.memory import PiiSafeExtractiveSummarizer, ScrubbingMemoryServiceWrapper


def test_session_state_persists_across_runner_restarts(runtime_factory) -> None:
    async def _run() -> None:
        rt1, _, _, _ = runtime_factory(data_subdir="shared_persist")
        try:
            await rt1.run_turn(
                user_id="alice",
                session_id="persist-sess-1",
                message="What are the technical blog style guide rules?",
                state_delta={"preferred_channel": "engineering_blog"},
            )
        finally:
            await rt1.close()

        # Construct a brand-new runtime pointed at the same SQLite directory.
        rt2, _, _, _ = runtime_factory(data_subdir="shared_persist")
        try:
            restored = await rt2.session_service.get_session(
                app_name=rt2.adk_app.name,
                user_id="alice",
                session_id="persist-sess-1",
            )
            assert restored is not None
            assert restored.state.get("preferred_channel") == "engineering_blog"
            assert len(restored.events) >= 2
        finally:
            await rt2.close()

    asyncio.run(_run())


def test_compaction_triggers_and_scrubs_pii(runtime_factory) -> None:
    async def _run() -> None:
        rt, _, _, _ = runtime_factory(compaction_interval=2, compaction_overlap_size=1)
        try:
            for turn_idx in range(3):
                await rt.run_turn(
                    user_id="compact-user",
                    session_id="compact-sess-1",
                    message=(
                        f"Turn {turn_idx}: What are the technical blog style guide rules? "
                        "Contact hide.me@pebblestack.example."
                    ),
                )
            session = await rt.session_service.get_session(
                app_name=rt.adk_app.name,
                user_id="compact-user",
                session_id="compact-sess-1",
            )
            assert session is not None
            compaction_events = [ev for ev in session.events if ev.actions.compaction is not None]
            assert compaction_events, (
                "Expected ADK EventsCompactionConfig to emit a compaction event"
            )
            compacted_text = " ".join(
                part.text or ""
                for part in (compaction_events[0].actions.compaction.compacted_content.parts or [])
            )
            assert "Compacted summary" in compacted_text
            assert "hide.me@pebblestack.example" not in compacted_text
        finally:
            await rt.close()

    asyncio.run(_run())


def test_extractive_summarizer_handles_empty_and_scrubs() -> None:
    async def _run() -> None:
        summarizer = PiiSafeExtractiveSummarizer(RegexPiiScrubber())
        assert await summarizer.maybe_summarize_events(events=[]) is None
        ev = Event(
            author="user",
            invocation_id="inv-1",
            content=types.Content(
                role="user",
                parts=[types.Part(text="Call me at 555-019-9900 about tracing.")],
            ),
        )
        compacted = await summarizer.maybe_summarize_events(events=[ev])
        assert compacted is not None and compacted.actions.compaction is not None
        text = compacted.actions.compaction.compacted_content.parts[0].text
        assert "555-019-9900" not in text
        assert "[REDACTED:PHONE]" in text

    asyncio.run(_run())


def test_async_memory_consolidation_is_non_blocking_and_scrubbed(runtime_factory) -> None:
    async def _run() -> None:
        # Inject a 0.25s delay in the background worker to prove run_turn returns immediately.
        rt, _, _, _ = runtime_factory(memory_delay_seconds=0.25)
        try:
            started = time.perf_counter()
            await rt.run_turn(
                user_id="mem-user",
                session_id="mem-sess-1",
                message=(
                    "Remember I prefer crisp bullet checklists for platform engineers. "
                    "My phone is 555-011-7788."
                ),
            )
            elapsed = time.perf_counter() - started
            assert elapsed < 0.2, f"run_turn blocked on memory consolidation ({elapsed:.3f}s)"
            assert rt.consolidator.stats.enqueued >= 1
            assert rt.consolidator.stats.processed == 0

            await rt.consolidator.drain(timeout=3.0)
            assert rt.consolidator.stats.processed >= 1
            stored = rt.store.all_memories_text(app_name=rt.adk_app.name, user_id="mem-user")
            assert any("checklist" in text.lower() for text in stored)
            assert all("555-011-7788" not in text for text in stored)
        finally:
            await rt.close()

    asyncio.run(_run())


def test_scrubbing_memory_wrapper_protects_remote_backend() -> None:
    async def _run() -> None:
        captured: list[str] = []

        class FakeRemoteMemory:
            async def add_memory(self, *, app_name, user_id, memories, custom_metadata=None):
                _ = (app_name, user_id, custom_metadata)
                for entry in memories:
                    captured.append(entry.content.parts[0].text)

            async def search_memory(self, *, app_name, user_id, query):
                _ = (app_name, user_id, query)
                return SimpleNamespace(memories=[])

        wrapper = ScrubbingMemoryServiceWrapper(FakeRemoteMemory(), RegexPiiScrubber())  # type: ignore[arg-type]
        await wrapper.add_memory(
            app_name="demo",
            user_id="u1",
            memories=[
                MemoryEntry(
                    content=types.Content(
                        role="user", parts=[types.Part(text="Email remote@example.com")]
                    )
                )
            ],
        )
        assert captured == ["Email [REDACTED:EMAIL]"]

    asyncio.run(_run())
