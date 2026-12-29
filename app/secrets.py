"""Secure secret loading backed by Google Cloud Secret Manager or environment variables."""

from __future__ import annotations

import os
from typing import Protocol

from app.config import AppSettings


class MissingSecretError(RuntimeError):
    """Raised when a required secret cannot be loaded (fail-closed behavior)."""


class SecretProvider(Protocol):
    """Interface for retrieving runtime secrets without hardcoding literals."""

    def get_secret(self, name: str, *, version: str = "latest") -> str | None:
        """Return the secret value or None if absent."""


class EnvSecretProvider:
    """Reads secrets from environment variables (for local development and tests)."""

    def __init__(self, settings: AppSettings) -> None:
        self._settings = settings

    def get_secret(self, name: str, *, version: str = "latest") -> str | None:
        """Resolve a secret by converting kebab-case names to UPPER_SNAKE_CASE."""
        _ = version
        env_key = name.strip().upper().replace("-", "_")
        if env_key == "GOOGLE_API_KEY" and self._settings.google_api_key is not None:
            value = self._settings.google_api_key.get_secret_value().strip()
            return value or None
        raw = os.environ.get(env_key, "").strip()
        return raw or None


class GcpSecretManagerProvider:
    """Reads secrets from Google Cloud Secret Manager using the official SDK client."""

    def __init__(self, project_id: str, client: object | None = None) -> None:
        if not project_id or not project_id.strip():
            raise ValueError("project_id is required when using GCP Secret Manager.")
        self._project_id = project_id.strip()
        self._client = client

    def _get_client(self):
        if self._client is None:
            from google.cloud import secretmanager_v1

            self._client = secretmanager_v1.SecretManagerServiceClient()
        return self._client

    def get_secret(self, name: str, *, version: str = "latest") -> str | None:
        """Fetch a secret payload from ``projects/{project}/secrets/{name}/versions/{version}``."""
        client = self._get_client()
        resource_name = f"projects/{self._project_id}/secrets/{name}/versions/{version}"
        try:
            response = client.access_secret_version(request={"name": resource_name})
        except Exception as exc:
            raise MissingSecretError(
                f"Failed to access secret '{name}' (version '{version}') from Secret Manager: "
                f"{type(exc).__name__}"
            ) from exc
        payload = response.payload.data.decode("utf-8").strip()
        return payload or None


def build_secret_provider(settings: AppSettings) -> SecretProvider:
    """Construct the configured secret provider."""
    if settings.secret_backend == "gcp_secret_manager":  # noqa: S105
        if not settings.google_cloud_project:
            raise MissingSecretError(
                "GOOGLE_CLOUD_PROJECT must be set when SECRET_BACKEND=gcp_secret_manager."
            )
        return GcpSecretManagerProvider(project_id=settings.google_cloud_project)
    return EnvSecretProvider(settings=settings)


def resolve_gemini_api_key(
    settings: AppSettings,
    *,
    provider: SecretProvider | None = None,
    required: bool = False,
) -> str | None:
    """Load the Gemini API key when not authenticating through Vertex AI ADC.

    When ``settings.google_genai_use_vertexai`` is True, returns ``None`` because
    the SDK authenticates with Application Default Credentials / Workload Identity.
    """
    if settings.google_genai_use_vertexai:
        return None
    active_provider = provider or build_secret_provider(settings)
    value = active_provider.get_secret(
        settings.google_api_key_secret_name,
        version=settings.google_api_key_secret_version,
    )
    if required and not value:
        raise MissingSecretError(
            "No Gemini API key found. Configure GOOGLE_API_KEY in .env (for local dev), "
            "set SECRET_BACKEND=gcp_secret_manager with GOOGLE_CLOUD_PROJECT, or enable "
            "GOOGLE_GENAI_USE_VERTEXAI=true."
        )
    return value
