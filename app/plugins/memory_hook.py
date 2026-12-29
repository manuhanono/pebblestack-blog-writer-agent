"""ADK plugin that queues non-blocking background memory consolidation after each run."""

from __future__ import annotations

from google.adk.agents.invocation_context import InvocationContext
from google.adk.plugins.base_plugin import BasePlugin

from app.memory.async_worker import AsyncMemoryConsolidator


class AsyncMemoryEnqueuerPlugin(BasePlugin):
    """Triggers non-blocking session memory consolidation when an invocation completes."""

    def __init__(self, consolidator: AsyncMemoryConsolidator) -> None:
        super().__init__(name="async_memory_enqueuer_plugin")
        self._consolidator = consolidator

    async def after_run_callback(self, *, invocation_context: InvocationContext) -> None:
        self._consolidator.enqueue_session(invocation_context.session)
