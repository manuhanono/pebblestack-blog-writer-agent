"""ADK CLI entrypoint exposing ``app`` and ``root_agent`` for ``adk run`` / ``adk web``."""

from __future__ import annotations

from app.config import AppSettings
from app.runtime import create_runtime

# ADK's AgentLoader expects App.name to match the loaded package name ("app")
# when invoked from the repository root via `adk run app` or `adk web .`.
_default_runtime = create_runtime(
    settings=AppSettings(),
    app_name_override="app",
    require_live_credentials=False,
)

app = _default_runtime.adk_app
root_agent = _default_runtime.root_agent

__all__ = ["app", "root_agent"]
