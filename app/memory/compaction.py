"""ADK history compaction summarizers and context-cache configuration."""

from __future__ import annotations

from google.adk.agents.context_cache_config import ContextCacheConfig
from google.adk.apps.app import EventsCompactionConfig
from google.adk.apps.base_events_summarizer import BaseEventsSummarizer
from google.adk.apps.llm_event_summarizer import LlmEventSummarizer
from google.adk.events.event import Event
from google.adk.events.event_actions import EventActions, EventCompaction
from google.genai import types

from app.adapters.pii import PiiScrubber
from app.config import AppSettings
from app.memory.store import extract_text_from_content

COMPACTION_PROMPT_TEMPLATE = (
    "Summarize the following editorial assistant conversation into concise bullet points "
    "capturing the user's topic, preferences, draft slugs, review outcomes, and open tasks. "
    "Omit any personal contact info or secrets.\n\n"
    "{conversation_history}"
)


class PiiSafeExtractiveSummarizer(BaseEventsSummarizer):
    """Deterministic ADK event summarizer that compacts turns while scrubbing PII."""

    def __init__(self, scrubber: PiiScrubber, *, max_chars_per_event: int = 180) -> None:
        self._scrubber = scrubber
        self._max_chars_per_event = max_chars_per_event

    async def maybe_summarize_events(self, *, events: list[Event]) -> Event | None:
        if not events:
            return None

        bullets: list[str] = []
        for event in events:
            raw_text = extract_text_from_content(event.content)
            if not raw_text:
                calls = event.get_function_calls()
                if calls:
                    names = ", ".join(call.name or "tool" for call in calls)
                    raw_text = f"called tools: {names}"
                else:
                    continue
            scrubbed = self._scrubber.scrub_text(raw_text).text
            clipped = (
                scrubbed[: self._max_chars_per_event - 3] + "..."
                if len(scrubbed) > self._max_chars_per_event
                else scrubbed
            )
            bullets.append(f"- [{event.author}] {clipped}")

        if not bullets:
            return None

        summary_text = f"Compacted summary of {len(events)} earlier events:\n" + "\n".join(bullets)
        compaction = EventCompaction(
            start_timestamp=events[0].timestamp,
            end_timestamp=events[-1].timestamp,
            compacted_content=types.Content(role="model", parts=[types.Part(text=summary_text)]),
        )
        return Event(
            author="user",
            actions=EventActions(compaction=compaction),
            invocation_id=Event.new_id(),
        )


class PiiSafeLlmEventSummarizer(BaseEventsSummarizer):
    """Wraps ADK's LlmEventSummarizer to scrub PII from inputs and the compacted output."""

    def __init__(self, inner: LlmEventSummarizer, scrubber: PiiScrubber) -> None:
        self._inner = inner
        self._scrubber = scrubber

    def _scrub_event(self, event: Event) -> Event:
        if event.content is None or not event.content.parts:
            return event
        parts = [
            types.Part(text=self._scrubber.scrub_text(part.text).text)
            if part.text is not None
            else part
            for part in event.content.parts
        ]
        return event.model_copy(
            update={"content": types.Content(role=event.content.role, parts=parts)}
        )

    async def maybe_summarize_events(self, *, events: list[Event]) -> Event | None:
        if not events:
            return None
        scrubbed_events = [self._scrub_event(ev) for ev in events]
        compacted = await self._inner.maybe_summarize_events(events=scrubbed_events)
        if compacted is None or compacted.actions.compaction is None:
            return compacted
        original = compacted.actions.compaction.compacted_content
        scrubbed_parts = [
            types.Part(text=self._scrubber.scrub_text(part.text).text)
            if part.text is not None
            else part
            for part in (original.parts or [])
        ]
        compacted.actions.compaction.compacted_content = types.Content(
            role="model", parts=scrubbed_parts
        )
        return compacted


def build_compaction_config(
    settings: AppSettings,
    scrubber: PiiScrubber,
    *,
    llm_summarizer: LlmEventSummarizer | None = None,
) -> EventsCompactionConfig:
    """Build ADK's EventsCompactionConfig with sliding-window and token-threshold triggers."""
    summarizer: BaseEventsSummarizer
    if settings.compaction_mode == "llm":
        if llm_summarizer is None:
            from google.adk.models.google_llm import Gemini

            llm_summarizer = LlmEventSummarizer(
                llm=Gemini(model=settings.fast_model),
                prompt_template=COMPACTION_PROMPT_TEMPLATE,
            )
        summarizer = PiiSafeLlmEventSummarizer(llm_summarizer, scrubber)
    else:
        summarizer = PiiSafeExtractiveSummarizer(scrubber)

    return EventsCompactionConfig(
        summarizer=summarizer,
        compaction_interval=settings.compaction_interval,
        overlap_size=settings.compaction_overlap_size,
        token_threshold=settings.compaction_token_threshold,
        event_retention_size=settings.compaction_event_retention_size,
    )


def build_context_cache_config(settings: AppSettings) -> ContextCacheConfig | None:
    """Return ADK ContextCacheConfig when enabled for repeated live Gemini prompts."""
    if not settings.enable_context_cache:
        return None
    return ContextCacheConfig(cache_intervals=10, ttl_seconds=1800, min_tokens=1024)
