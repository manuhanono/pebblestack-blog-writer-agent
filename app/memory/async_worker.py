"""Non-blocking asynchronous memory consolidation worker backed by asyncio.Queue."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
from dataclasses import dataclass
from typing import Any

from google.adk.memory.base_memory_service import BaseMemoryService
from google.adk.memory.memory_entry import MemoryEntry
from google.adk.sessions.session import Session
from google.genai import types
from opentelemetry import trace
from opentelemetry.trace import Tracer

from app.adapters.pii import PiiScrubber
from app.memory.store import extract_text_from_content
from app.observability.logging import emit_structured_event
from app.observability.tracing import set_safe_span_attributes

_PREFERENCE_CUES = (
    "prefer",
    "remember",
    "audience",
    "tone",
    "always write",
    "keep posts",
    "style",
)


@dataclass(slots=True)
class MemoryConsolidationJob:
    """Immutable snapshot of session data queued for background consolidation."""

    app_name: str
    user_id: str
    session_id: str
    user_messages: list[str]
    current_draft_slug: str | None = None
    current_draft_title: str | None = None
    review_score: int | None = None
    review_approved: bool | None = None


@dataclass(slots=True)
class MemoryWorkerStats:
    """Counters tracking background memory consolidation activity."""

    enqueued: int = 0
    processed: int = 0
    memories_written: int = 0
    duplicates_skipped: int = 0
    errors: int = 0
    dropped_when_full: int = 0


class AsyncMemoryConsolidator:
    """Consolidates durable author notes asynchronously without blocking user turns."""

    def __init__(
        self,
        *,
        memory_service: BaseMemoryService,
        scrubber: PiiScrubber,
        logger: logging.Logger,
        tracer: Tracer | None = None,
        project_id: str | None = None,
        max_queue_size: int = 256,
        simulated_delay_seconds: float = 0.0,
    ) -> None:
        self._memory_service = memory_service
        self._scrubber = scrubber
        self._logger = logger
        self._tracer = tracer or trace.get_tracer(__name__)
        self._project_id = project_id
        self._max_queue_size = max_queue_size
        self._simulated_delay_seconds = simulated_delay_seconds
        self._queue: asyncio.Queue[MemoryConsolidationJob] | None = None
        self._worker_task: asyncio.Task[None] | None = None
        self._seen_digests: set[str] = set()
        self.stats = MemoryWorkerStats()

    def _ensure_queue_and_worker(self) -> asyncio.Queue[MemoryConsolidationJob]:
        if self._queue is None:
            self._queue = asyncio.Queue(maxsize=self._max_queue_size)
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(
                self._worker_loop(), name="async-memory-consolidator"
            )
        return self._queue

    def start(self) -> None:
        """Eagerly start the background worker on the currently running event loop."""
        self._ensure_queue_and_worker()

    @property
    def pending_count(self) -> int:
        """Return number of queued jobs awaiting processing."""
        return 0 if self._queue is None else self._queue.qsize()

    def enqueue_session(self, session: Session) -> bool:
        """Enqueue a session snapshot without blocking. Returns True if accepted."""
        user_messages = [
            text
            for event in session.events
            if event.author == "user"
            and event.actions.compaction is None
            and (text := extract_text_from_content(event.content))
        ]
        state: dict[str, Any] = dict(session.state or {})
        draft = state.get("current_draft") if isinstance(state.get("current_draft"), dict) else {}
        review = (
            state.get("editorial_review") if isinstance(state.get("editorial_review"), dict) else {}
        )
        job = MemoryConsolidationJob(
            app_name=session.app_name,
            user_id=session.user_id,
            session_id=session.id,
            user_messages=user_messages[-10:],
            current_draft_slug=draft.get("slug"),
            current_draft_title=draft.get("title"),
            review_score=review.get("score"),
            review_approved=review.get("approved"),
        )
        queue = self._ensure_queue_and_worker()
        try:
            queue.put_nowait(job)
        except asyncio.QueueFull:
            self.stats.dropped_when_full += 1
            emit_structured_event(
                self._logger,
                "memory_queue_full",
                level=logging.WARNING,
                project_id=self._project_id,
                session_id=session.id,
            )
            return False
        self.stats.enqueued += 1
        return True

    def _extract_candidate_notes(self, job: MemoryConsolidationJob) -> list[str]:
        notes: list[str] = []
        for message in job.user_messages:
            lowered = message.lower()
            if any(cue in lowered for cue in _PREFERENCE_CUES):
                notes.append(f"Author preference: {message[:280]}")
        if job.current_draft_slug and job.current_draft_title:
            verdict = (
                f"approved (score {job.review_score})"
                if job.review_approved
                else (
                    f"needs revision (score {job.review_score})"
                    if job.review_score is not None
                    else "in progress"
                )
            )
            notes.append(
                f"Recent draft '{job.current_draft_title}' (slug: {job.current_draft_slug}) "
                f"is {verdict}."
            )
        return notes

    async def _process_job(self, job: MemoryConsolidationJob) -> None:
        with self._tracer.start_as_current_span("memory.consolidate") as span:
            set_safe_span_attributes(
                span,
                self._scrubber,
                {
                    "memory.session_id": job.session_id,
                    "memory.user_id": job.user_id,
                    "memory.message_count": len(job.user_messages),
                },
            )
            if self._simulated_delay_seconds > 0:
                await asyncio.sleep(self._simulated_delay_seconds)

            candidates = self._extract_candidate_notes(job)
            entries: list[MemoryEntry] = []
            for raw_note in candidates:
                scrubbed = self._scrubber.scrub_text(raw_note).text
                digest = hashlib.sha256(
                    f"{job.app_name}:{job.user_id}:{scrubbed.lower()}".encode()
                ).hexdigest()
                if digest in self._seen_digests:
                    self.stats.duplicates_skipped += 1
                    continue
                self._seen_digests.add(digest)
                entries.append(
                    MemoryEntry(
                        content=types.Content(role="model", parts=[types.Part(text=scrubbed)]),
                        author="async_memory_consolidator",
                        custom_metadata={"session_id": job.session_id},
                    )
                )

            if entries:
                await self._memory_service.add_memory(
                    app_name=job.app_name,
                    user_id=job.user_id,
                    memories=entries,
                )
                self.stats.memories_written += len(entries)

            self.stats.processed += 1
            emit_structured_event(
                self._logger,
                "memory_consolidated",
                project_id=self._project_id,
                session_id=job.session_id,
                memories_written=len(entries),
                duplicates_skipped=self.stats.duplicates_skipped,
            )

    async def _worker_loop(self) -> None:
        queue = self._queue
        if queue is None:
            return
        while True:
            job = await queue.get()
            try:
                await self._process_job(job)
            except Exception as exc:
                self.stats.errors += 1
                emit_structured_event(
                    self._logger,
                    "memory_consolidation_error",
                    level=logging.ERROR,
                    project_id=self._project_id,
                    session_id=job.session_id,
                    error_type=type(exc).__name__,
                )
            finally:
                queue.task_done()

    async def drain(self, *, timeout: float = 5.0) -> None:
        """Wait until all currently queued consolidation jobs finish."""
        if self._queue is None:
            return
        await asyncio.wait_for(self._queue.join(), timeout=timeout)

    async def stop(self, *, drain_timeout: float = 5.0) -> None:
        """Drain pending jobs and cancel the background worker cleanly."""
        if self._queue is not None:
            with contextlib.suppress(TimeoutError):
                await self.drain(timeout=drain_timeout)
        if self._worker_task is not None and not self._worker_task.done():
            self._worker_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._worker_task
        self._worker_task = None
