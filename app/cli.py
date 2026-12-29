"""Command-line interface for running the agent locally, inspecting schemas, and demos."""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path

import click

from app.config import AppSettings
from app.runtime import create_runtime
from app.tools import export_tool_json_schemas


@click.group()
def main() -> None:
    """PebbleStack Labs Automated Technical Blog Writer CLI."""


@main.command()
@click.argument("prompt")
@click.option("--user-id", default="editor-1", show_default=True, help="Logical user identifier.")
@click.option("--session-id", default=None, help="Existing session ID to resume across turns.")
@click.option("--reviewer", default="alex-editor", show_default=True, help="HITL reviewer label.")
@click.option(
    "--auto-reject",
    is_flag=True,
    help="Automatically reject any HITL publish confirmation instead of prompting.",
)
def ask(
    prompt: str,
    user_id: str,
    session_id: str | None,
    reviewer: str,
    auto_reject: bool,
) -> None:
    """Send a prompt to the live Gemini-backed ADK agent with interactive HITL approval."""

    async def _run() -> None:
        runtime = create_runtime(settings=AppSettings(), require_live_credentials=True)
        try:
            result = await runtime.run_turn(
                user_id=user_id,
                session_id=session_id,
                message=prompt,
            )
            if result.pending_confirmation is not None:
                pending = result.pending_confirmation
                click.echo(f"\n[HITL PAUSE] {pending.hint}")
                click.echo(json.dumps(pending.payload, indent=2))
                approved = (
                    False
                    if auto_reject
                    else click.confirm("Approve this publication?", default=False)
                )
                result = await runtime.submit_confirmation(
                    user_id=user_id,
                    session_id=result.session_id,
                    pending=pending,
                    approved=approved,
                    reviewer=reviewer,
                    note="Approved via CLI" if approved else "Rejected via CLI",
                )
            click.echo(f"\nSession: {result.session_id}")
            click.echo(f"Trace ID: {result.trace_id}")
            click.echo(result.final_text)
        finally:
            await runtime.close()

    asyncio.run(_run())


@main.command()
@click.option("--approve/--reject", default=True, show_default=True, help="HITL decision to demo.")
@click.option(
    "--output-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Directory to write demo SQLite DBs, logs, published Markdown, and traces.jsonl.",
)
def demo(approve: bool, output_dir: Path | None) -> None:
    """Run a deterministic offline walkthrough showing multi-agent, PII, HITL, and tracing."""
    from evals.offline_llm import build_scripted_llms

    async def _run(base_dir: Path) -> None:
        log_path = base_dir / "structured_logs.jsonl"
        trace_path = base_dir / "traces.jsonl"
        settings = AppSettings(
            environment="test",
            data_dir=base_dir / "data",
            published_dir=base_dir / "published",
            trace_jsonl_path=trace_path,
            enable_sqlite_trace_exporter=False,
        )
        fast_llm, pro_llm = build_scripted_llms(settings)
        with log_path.open("w", encoding="utf-8") as log_handle:
            runtime = create_runtime(
                settings=settings,
                fast_llm=fast_llm,
                pro_llm=pro_llm,
                log_stream=log_handle,
                logger_name="blog_writer_demo",
                register_otel_globally=False,
            )
            try:
                click.echo("1) Running multi-agent blog workflow (with synthetic PII in note)...")
                turn = await runtime.run_turn(
                    user_id="demo-editor",
                    session_id="demo-session-1",
                    message=(
                        "Please write and publish a technical blog post about OpenTelemetry "
                        "tracing for distributed agents. Remember I prefer concise checklists. "
                        "Draft contact: casey.reviewer@pebblestack.example, phone 555-019-2834."
                    ),
                )
                click.echo(f"   Tools called: {turn.tool_calls}")
                click.echo(f"   Trace ID: {turn.trace_id}")

                if turn.pending_confirmation is not None:
                    click.echo(f"2) HITL gate paused: {turn.pending_confirmation.hint}")
                    click.echo(json.dumps(turn.pending_confirmation.payload, indent=2))
                    decision_label = "APPROVING" if approve else "REJECTING"
                    click.echo(f"3) {decision_label} confirmation as 'jordan-lead'...")
                    resumed = await runtime.submit_confirmation(
                        user_id="demo-editor",
                        session_id=turn.session_id,
                        pending=turn.pending_confirmation,
                        approved=approve,
                        reviewer="jordan-lead",
                        note="Verified synthetic demo output.",
                    )
                    click.echo(f"   Final response: {resumed.final_text}")
                    click.echo(f"   Resume Trace ID: {resumed.trace_id}")

                await runtime.consolidator.drain()
                raw_logs = log_path.read_text(encoding="utf-8")
                memories = runtime.store.all_memories_text(
                    app_name=runtime.adk_app.name, user_id="demo-editor"
                )
                raw_mem = "\n".join(memories)
                pii_leaked = (
                    "casey.reviewer@pebblestack.example" in raw_logs
                    or "555-019-2834" in raw_logs
                    or "casey.reviewer@pebblestack.example" in raw_mem
                    or "555-019-2834" in raw_mem
                )
                span_count = len(trace_path.read_text(encoding="utf-8").splitlines())
                click.echo(f"4) PII leaked in logs or memory: {pii_leaked}")
                click.echo(f"   Stored scrubbed memories: {len(memories)}")
                click.echo(f"   Exported OTel spans: {span_count} ({trace_path})")
                click.echo(f"   Structured JSON logs: {log_path}")
                click.echo(f"   Published posts count: {len(runtime.store.list_publications())}")
            finally:
                await runtime.close()

    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)
        asyncio.run(_run(output_dir))
    else:
        with tempfile.TemporaryDirectory(prefix="blog_writer_demo_") as tmp:
            asyncio.run(_run(Path(tmp)))


@main.command()
def schemas() -> None:
    """Print JSON Schema definitions for every registered agent tool."""
    with tempfile.TemporaryDirectory(prefix="blog_writer_schemas_") as tmp:
        settings = AppSettings(
            environment="test",
            data_dir=Path(tmp) / "data",
            published_dir=Path(tmp) / "published",
            trace_jsonl_path=None,
            enable_sqlite_trace_exporter=False,
        )
        runtime = create_runtime(settings=settings, register_otel_globally=False)
        click.echo(json.dumps(export_tool_json_schemas(runtime.tools), indent=2))


if __name__ == "__main__":
    main()
