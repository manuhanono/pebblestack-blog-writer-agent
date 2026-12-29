"""Application configuration loaded from environment variables and optional .env files."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class AppSettings(BaseSettings):
    """Strongly typed runtime settings for the blog writer agent.

    Secrets are never given hardcoded literal defaults. In production, configure
    ``SECRET_BACKEND=gcp_secret_manager`` (or ``GOOGLE_GENAI_USE_VERTEXAI=true``
    with Application Default Credentials / Workload Identity).
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    # Core runtime
    app_name: str = Field(default="blog_writer_agent", min_length=1)
    app_version: str = Field(default="0.1.0", min_length=1)
    environment: Literal["development", "staging", "production", "test"] = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    data_dir: Path = Field(default=Path(".local_data"))
    published_dir: Path = Field(default=Path(".local_data/published"))

    # Strategic model routing
    fast_model: str = Field(default="gemini-2.5-flash", min_length=1)
    pro_model: str = Field(default="gemini-2.5-pro", min_length=1)
    routing_complexity_threshold: int = Field(default=3, ge=1, le=20)

    # Gemini / Vertex AI authentication
    google_genai_use_vertexai: bool = Field(default=False)
    google_cloud_project: str | None = Field(default=None)
    google_cloud_location: str = Field(default="us-central1")

    # Secret management
    secret_backend: Literal["env", "gcp_secret_manager"] = "env"  # noqa: S105
    google_api_key_secret_name: str = Field(default="google-api-key", min_length=1)
    google_api_key_secret_version: str = Field(default="latest", min_length=1)
    google_api_key: SecretStr | None = Field(default=None)

    # Session & memory backends
    session_backend: Literal["sqlite", "vertex_ai"] = "sqlite"
    memory_backend: Literal["sqlite", "vertex_ai"] = "sqlite"
    vertex_agent_engine_id: str | None = Field(default=None)

    # History compaction & context caching
    compaction_mode: Literal["extractive", "llm"] = "extractive"
    compaction_interval: int = Field(default=3, ge=1, le=50)
    compaction_overlap_size: int = Field(default=1, ge=0, le=10)
    compaction_token_threshold: int = Field(default=4000, ge=256)
    compaction_event_retention_size: int = Field(default=6, ge=0, le=50)
    enable_context_cache: bool = Field(default=False)

    # Knowledge base adapter
    knowledge_base_backend: Literal["local", "vertex_ai_search"] = "local"
    vertex_search_data_store_id: str | None = Field(default=None)
    vertex_search_location: str = Field(default="global")
    vertex_search_serving_config: str = Field(default="default_search")

    # PII redaction
    pii_backend: Literal["regex", "cloud_dlp"] = "regex"

    # Observability & tracing
    enable_cloud_trace: bool = Field(default=False)
    enable_sqlite_trace_exporter: bool = Field(default=True)
    trace_jsonl_path: Path | None = Field(default=Path(".local_data/traces.jsonl"))

    # Guardrails
    max_user_input_chars: int = Field(default=8000, ge=100, le=50000)

    @property
    def session_db_path(self) -> Path:
        """Return path to the local SQLite database storing ADK sessions."""
        return self.data_dir / "sessions.db"

    @property
    def blog_db_path(self) -> Path:
        """Return path to the local SQLite database storing drafts, posts, and memories."""
        return self.data_dir / "blog_store.db"

    @property
    def trace_db_path(self) -> Path:
        """Return path to the local SQLite database storing OpenTelemetry spans."""
        return self.data_dir / "traces.db"

    def ensure_local_directories(self) -> None:
        """Create local storage directories when using filesystem-backed adapters."""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.published_dir.mkdir(parents=True, exist_ok=True)
        if self.trace_jsonl_path is not None:
            self.trace_jsonl_path.parent.mkdir(parents=True, exist_ok=True)
