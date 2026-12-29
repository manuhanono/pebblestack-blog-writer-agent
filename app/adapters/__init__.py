"""Structured adapters for external GCP services and local offline fallbacks."""

from app.adapters.knowledge_base import (
    KnowledgeBaseAdapter,
    LocalSyntheticKnowledgeAdapter,
    VertexAiSearchKnowledgeAdapter,
    build_knowledge_base_adapter,
)
from app.adapters.pii import (
    CloudDlpPiiScrubber,
    PiiScrubber,
    RegexPiiScrubber,
    ScrubResult,
    build_pii_scrubber,
)

__all__ = [
    "CloudDlpPiiScrubber",
    "KnowledgeBaseAdapter",
    "LocalSyntheticKnowledgeAdapter",
    "PiiScrubber",
    "RegexPiiScrubber",
    "ScrubResult",
    "VertexAiSearchKnowledgeAdapter",
    "build_knowledge_base_adapter",
    "build_pii_scrubber",
]
