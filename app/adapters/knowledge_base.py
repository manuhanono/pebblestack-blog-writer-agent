"""Knowledge-base retrieval via Vertex AI Search with a local synthetic corpus fallback."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Protocol

from app.config import AppSettings
from app.schemas import KnowledgeDocumentHit

DEFAULT_CORPUS_PATH = Path(__file__).resolve().parent.parent / "data" / "synthetic_corpus.json"
_TOKEN_PATTERN = re.compile(r"[a-z0-9]{2,}")


def tokenize(text: str) -> set[str]:
    """Extract lowercase alphanumeric tokens of length >= 2."""
    return set(_TOKEN_PATTERN.findall(text.lower()))


class KnowledgeBaseAdapter(Protocol):
    """Interface for querying enterprise editorial knowledge and style guides."""

    backend_name: str

    def search(
        self,
        query: str,
        *,
        category: str = "all",
        max_results: int = 3,
    ) -> list[KnowledgeDocumentHit]:
        """Return ranked editorial notes matching ``query``."""

    def get_style_guide(self, style_category: str) -> dict[str, Any]:
        """Return the style-guide definition for ``style_category``."""


def load_synthetic_corpus(corpus_path: Path | None = None) -> dict[str, Any]:
    """Load the checked-in strictly synthetic editorial corpus JSON."""
    path = corpus_path or DEFAULT_CORPUS_PATH
    return json.loads(path.read_text(encoding="utf-8"))


class LocalSyntheticKnowledgeAdapter:
    """Deterministic offline retriever over the synthetic PebbleStack Labs corpus."""

    backend_name = "local_synthetic"

    def __init__(self, corpus_path: Path | None = None) -> None:
        raw = load_synthetic_corpus(corpus_path)
        self._documents: list[dict[str, Any]] = list(raw.get("documents", []))
        self._style_guides: dict[str, dict[str, Any]] = dict(raw.get("style_guides", {}))

    def search(
        self,
        query: str,
        *,
        category: str = "all",
        max_results: int = 3,
    ) -> list[KnowledgeDocumentHit]:
        query_tokens = tokenize(query)
        if not query_tokens:
            return []

        scored: list[tuple[float, dict[str, Any]]] = []
        for doc in self._documents:
            if category != "all" and doc.get("category") != category:
                continue
            title_tokens = tokenize(doc.get("title", ""))
            tag_tokens = {tag.lower() for tag in doc.get("tags", [])}
            body_tokens = tokenize(f"{doc.get('summary', '')} {doc.get('content', '')}")

            score = (
                3.0 * len(query_tokens & tag_tokens)
                + 2.0 * len(query_tokens & title_tokens)
                + 1.0 * len(query_tokens & body_tokens)
            )
            if score > 0:
                scored.append((round(score / max(len(query_tokens), 1), 3), doc))

        scored.sort(key=lambda pair: (-pair[0], pair[1].get("doc_id", "")))
        return [
            KnowledgeDocumentHit(
                doc_id=doc["doc_id"],
                title=doc["title"],
                category=doc["category"],
                summary=doc["summary"],
                content=doc["content"],
                tags=list(doc.get("tags", [])),
                relevance_score=score,
            )
            for score, doc in scored[:max_results]
        ]

    def get_style_guide(self, style_category: str) -> dict[str, Any]:
        if style_category not in self._style_guides:
            available = ", ".join(sorted(self._style_guides))
            raise KeyError(
                f"Unknown style category '{style_category}'. Valid options: {available}."
            )
        return dict(self._style_guides[style_category])


class VertexAiSearchKnowledgeAdapter:
    """Live Google Cloud Vertex AI Search (Discovery Engine) adapter."""

    backend_name = "vertex_ai_search"

    def __init__(
        self,
        *,
        project_id: str,
        data_store_id: str,
        location: str = "global",
        serving_config: str = "default_search",
        client: object | None = None,
        style_guide_fallback: LocalSyntheticKnowledgeAdapter | None = None,
    ) -> None:
        if not project_id or not data_store_id:
            raise ValueError("project_id and data_store_id are required for Vertex AI Search.")
        self._project_id = project_id
        self._data_store_id = data_store_id
        self._location = location
        self._serving_config = serving_config
        self._client = client
        self._style_guides = style_guide_fallback or LocalSyntheticKnowledgeAdapter()

    def _get_client(self):
        if self._client is None:
            from google.api_core.client_options import ClientOptions
            from google.cloud import discoveryengine_v1

            client_options = (
                ClientOptions(api_endpoint=f"{self._location}-discoveryengine.googleapis.com")
                if self._location != "global"
                else None
            )
            self._client = discoveryengine_v1.SearchServiceClient(client_options=client_options)
        return self._client

    def search(
        self,
        query: str,
        *,
        category: str = "all",
        max_results: int = 3,
    ) -> list[KnowledgeDocumentHit]:
        from google.cloud import discoveryengine_v1

        serving_config_path = (
            f"projects/{self._project_id}/locations/{self._location}"
            f"/collections/default_collection/dataStores/{self._data_store_id}"
            f"/servingConfigs/{self._serving_config}"
        )
        effective_query = query if category == "all" else f"{query} category:{category}"
        request = discoveryengine_v1.SearchRequest(
            serving_config=serving_config_path,
            query=effective_query,
            page_size=max_results,
        )
        hits: list[KnowledgeDocumentHit] = []
        for idx, result in enumerate(self._get_client().search(request=request)):
            doc = result.document
            struct = dict(getattr(doc, "struct_data", {}) or {})
            derived = dict(getattr(doc, "derived_struct_data", {}) or {})
            title = str(struct.get("title") or derived.get("title") or doc.id)
            summary = str(struct.get("summary") or derived.get("link") or title)
            content = str(struct.get("content") or summary)
            doc_category = str(struct.get("category") or "engineering")
            tags = [str(t) for t in (struct.get("tags") or [])]
            hits.append(
                KnowledgeDocumentHit(
                    doc_id=str(doc.id),
                    title=title,
                    category=doc_category,
                    summary=summary,
                    content=content,
                    tags=tags,
                    relevance_score=round(1.0 / (idx + 1), 3),
                )
            )
            if len(hits) >= max_results:
                break
        return hits

    def get_style_guide(self, style_category: str) -> dict[str, Any]:
        """Return editorial style rules stored alongside the repository configuration."""
        return self._style_guides.get_style_guide(style_category)


def build_knowledge_base_adapter(settings: AppSettings) -> KnowledgeBaseAdapter:
    """Construct the configured knowledge base adapter."""
    if settings.knowledge_base_backend == "vertex_ai_search":
        if not settings.google_cloud_project or not settings.vertex_search_data_store_id:
            raise ValueError(
                "GOOGLE_CLOUD_PROJECT and VERTEX_SEARCH_DATA_STORE_ID must be set when "
                "KNOWLEDGE_BASE_BACKEND=vertex_ai_search."
            )
        return VertexAiSearchKnowledgeAdapter(
            project_id=settings.google_cloud_project,
            data_store_id=settings.vertex_search_data_store_id,
            location=settings.vertex_search_location,
            serving_config=settings.vertex_search_serving_config,
        )
    return LocalSyntheticKnowledgeAdapter()
