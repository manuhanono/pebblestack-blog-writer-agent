"""Shared dependency container, Pydantic validation helpers, and schema export."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

from google.adk.memory.base_memory_service import BaseMemoryService
from pydantic import BaseModel, ValidationError

from app.adapters.knowledge_base import KnowledgeBaseAdapter
from app.adapters.pii import PiiScrubber
from app.memory.store import SqliteBlogStore
from app.schemas import ToolErrorResponse

SchemaT = TypeVar("SchemaT", bound=BaseModel)


@dataclass(slots=True)
class ToolDependencies:
    """Injected services shared by editorial, research, and publishing tools."""

    knowledge_base: KnowledgeBaseAdapter
    store: SqliteBlogStore
    scrubber: PiiScrubber
    published_dir: Path
    memory_service: BaseMemoryService | None = None


def build_tool_error(
    *,
    error_code: str,
    message: str,
    recovery_instructions: list[str],
    field_errors: dict[str, str] | None = None,
    retryable: bool = True,
) -> dict[str, Any]:
    """Build a schema-validated structured error dictionary for the LLM."""
    return ToolErrorResponse(
        error_code=error_code,
        message=message,
        recovery_instructions=recovery_instructions,
        field_errors=field_errors or {},
        retryable=retryable,
    ).model_dump()


def validate_tool_input(
    schema_cls: type[SchemaT],
    payload: dict[str, Any],
) -> tuple[SchemaT | None, dict[str, Any] | None]:
    """Validate raw tool arguments against ``schema_cls``.

    Returns ``(validated_model, None)`` on success, or ``(None, error_dict)``
    containing actionable field-level recovery instructions on failure.
    """
    try:
        return schema_cls.model_validate(payload), None
    except ValidationError as exc:
        field_errors: dict[str, str] = {}
        for err in exc.errors():
            loc = ".".join(str(part) for part in err.get("loc", ())) or "input"
            field_errors[loc] = str(err.get("msg", "Invalid value"))
        return None, build_tool_error(
            error_code="INVALID_TOOL_ARGUMENTS",
            message=f"Input validation failed for {schema_cls.__name__}.",
            field_errors=field_errors,
            recovery_instructions=[
                "Inspect each key in `field_errors` and fix the invalid or missing argument.",
                "Ensure string lengths, enum options, numeric bounds, and slug format "
                "(lowercase letters, digits, hyphens) match the tool contract.",
                "Retry the tool call with only the documented parameters.",
            ],
            retryable=True,
        )


def attach_tool_schemas(
    func: Callable[..., Any],
    *,
    input_schema: type[BaseModel],
    output_schema: type[BaseModel],
) -> Callable[..., Any]:
    """Attach Pydantic input/output schema metadata to a tool callable for introspection."""
    func.input_schema = input_schema  # type: ignore[attr-defined]
    func.output_schema = output_schema  # type: ignore[attr-defined]
    return func


def export_tool_json_schemas(tools: list[Callable[..., Any]]) -> dict[str, dict[str, Any]]:
    """Return JSON Schema definitions for every tool carrying attached Pydantic contracts."""
    exported: dict[str, dict[str, Any]] = {}
    for tool_fn in tools:
        in_schema = getattr(tool_fn, "input_schema", None)
        out_schema = getattr(tool_fn, "output_schema", None)
        exported[tool_fn.__name__] = {
            "description": (tool_fn.__doc__ or "").strip(),
            "input_schema": in_schema.model_json_schema() if in_schema else None,
            "output_schema": out_schema.model_json_schema() if out_schema else None,
        }
    return exported
