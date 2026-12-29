"""Tests for Criteria 18-19: Secret Manager, env fallback, adapters, and repo hygiene."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from google.adk.apps import App

from app.adapters.knowledge_base import VertexAiSearchKnowledgeAdapter
from app.config import AppSettings
from app.secrets import (
    GcpSecretManagerProvider,
    MissingSecretError,
    resolve_gemini_api_key,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_secret_manager_provider_fetches_and_fails_closed() -> None:
    class FakeSmClient:
        def __init__(self) -> None:
            self.last_name = ""

        def access_secret_version(self, *, request: dict):
            self.last_name = request["name"]
            return SimpleNamespace(payload=SimpleNamespace(data=b"  synthetic-key-value \n"))

    client = FakeSmClient()
    provider = GcpSecretManagerProvider(project_id="demo-proj", client=client)
    assert provider.get_secret("google-api-key", version="3") == "synthetic-key-value"
    assert client.last_name == "projects/demo-proj/secrets/google-api-key/versions/3"

    class BrokenSmClient:
        def access_secret_version(self, *, request: dict):
            _ = request
            raise PermissionError("denied")

    broken = GcpSecretManagerProvider(project_id="demo-proj", client=BrokenSmClient())
    with pytest.raises(MissingSecretError):
        broken.get_secret("google-api-key")


def test_resolve_gemini_api_key_vertex_and_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    vertex_cfg = AppSettings(_env_file=None, google_genai_use_vertexai=True)
    assert resolve_gemini_api_key(vertex_cfg, required=True) is None

    empty_cfg = AppSettings(_env_file=None, google_genai_use_vertexai=False)
    assert resolve_gemini_api_key(empty_cfg, required=False) is None
    with pytest.raises(MissingSecretError):
        resolve_gemini_api_key(empty_cfg, required=True)


def test_vertex_ai_search_adapter_parses_results() -> None:
    captured_requests: list = []

    class FakeSearchClient:
        def search(self, *, request):
            captured_requests.append(request)
            doc = SimpleNamespace(
                id="va-doc-1",
                struct_data={
                    "title": "Vertex Grounded Note",
                    "category": "engineering",
                    "summary": "Short summary.",
                    "content": "Detailed synthetic note.",
                    "tags": ["vertex", "search"],
                },
                derived_struct_data={},
            )
            return [SimpleNamespace(document=doc)]

    adapter = VertexAiSearchKnowledgeAdapter(
        project_id="demo-proj",
        data_store_id="editorial-kb",
        client=FakeSearchClient(),
    )
    hits = adapter.search("tracing", category="engineering", max_results=2)
    assert len(hits) == 1
    assert hits[0].doc_id == "va-doc-1"
    assert "dataStores/editorial-kb" in captured_requests[0]["serving_config"]
    assert "category:engineering" in captured_requests[0]["query"]


def test_env_example_and_repo_contain_no_secrets_or_todos() -> None:
    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "GOOGLE_API_KEY=\n" in env_example
    assert ".env\n" in (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")

    secret_patterns = [
        re.compile(r"AIza[0-9A-Za-z_\-]{35}"),
        re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
        re.compile(r"ghp_[A-Za-z0-9]{36}"),
    ]
    todo_pattern = re.compile(r"\bTODO\b")
    for folder in ("app", "evals", "deployment"):
        for path in (REPO_ROOT / folder).rglob("*"):
            if not path.is_file() or "__pycache__" in path.parts or ".terraform" in path.parts:
                continue
            text = path.read_text(encoding="utf-8")
            for pat in secret_patterns:
                assert not pat.search(text), f"Secret-like token found in {path}"
            assert not todo_pattern.search(text), f"Placeholder TODO found in {path}"


def test_adk_agent_entrypoint_exports_app_and_root_agent() -> None:
    from app import agent as agent_module

    assert isinstance(agent_module.app, App)
    assert agent_module.app.name == "app"
    assert agent_module.root_agent.name == "editorial_coordinator"
