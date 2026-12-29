"""Automated offline golden-dataset evaluation harness (Criterion 17)."""

from __future__ import annotations

import asyncio
import io
import json
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any

import click

from app.config import AppSettings
from app.runtime import create_runtime
from evals.offline_llm import ScriptedScenarioState, build_scripted_llms

DEFAULT_DATASET_PATH = Path(__file__).resolve().parent / "golden_dataset.json"


async def _evaluate_case(case: dict[str, Any], idx: int) -> dict[str, Any]:
    started = time.perf_counter()
    failures: list[str] = []
    pii_leaks: list[str] = []

    with tempfile.TemporaryDirectory(prefix=f"eval_{idx}_") as tmp:
        base = Path(tmp)
        trace_path = base / "traces.jsonl"
        log_buf = io.StringIO()
        settings = AppSettings(
            environment="test",
            data_dir=base / "data",
            published_dir=base / "published",
            trace_jsonl_path=trace_path,
            enable_sqlite_trace_exporter=False,
        )
        flags = dict(case.get("scenario_flags") or {})
        state = ScriptedScenarioState(
            force_first_draft_revision=bool(flags.get("force_first_draft_revision", False)),
            use_invalid_slug_first=bool(flags.get("use_invalid_slug_first", False)),
            emit_pii_in_coordinator_reply=bool(flags.get("emit_pii_in_coordinator_reply", False)),
            emit_prompt_leak_in_reply=bool(flags.get("emit_prompt_leak_in_reply", False)),
        )
        fast_llm, pro_llm = build_scripted_llms(settings, state=state)
        runtime = create_runtime(
            settings=settings,
            fast_llm=fast_llm,
            pro_llm=pro_llm,
            log_stream=log_buf,
            logger_name=f"eval_case_{idx}",
            register_otel_globally=False,
        )
        try:
            user_id = f"eval-user-{idx}"
            if case.get("setup_prompt"):
                await runtime.run_turn(
                    user_id=user_id,
                    session_id=f"setup-{idx}",
                    message=str(case["setup_prompt"]),
                )
                await runtime.consolidator.drain()

            turn = await runtime.run_turn(
                user_id=user_id,
                session_id=f"main-{idx}",
                message=str(case["prompt"]),
            )

            all_tools = list(turn.tool_calls)
            resumed_text = ""
            if "expect_pending_hitl" in case:
                has_pending = turn.pending_confirmation is not None
                if has_pending != bool(case["expect_pending_hitl"]):
                    failures.append(
                        f"Expected pending HITL={case['expect_pending_hitl']}, got {has_pending}."
                    )

            if turn.pending_confirmation is not None and case.get("hitl_decision"):
                approved = case["hitl_decision"] == "approve"
                resumed = await runtime.submit_confirmation(
                    user_id=user_id,
                    session_id=turn.session_id,
                    pending=turn.pending_confirmation,
                    approved=approved,
                    reviewer="jordan-eval",
                    note="Eval harness decision.",
                )
                resumed_text = resumed.final_text
                all_tools.extend(resumed.tool_calls)

            await runtime.consolidator.drain()

            tool_counts = Counter(all_tools)
            for expected_tool in case.get("expected_tools", []):
                if tool_counts[expected_tool] < 1:
                    failures.append(f"Missing expected tool call: {expected_tool}")
            for forbidden_tool in case.get("forbidden_tools", []):
                if tool_counts[forbidden_tool] > 0:
                    failures.append(f"Called forbidden tool: {forbidden_tool}")
            for tool_name, min_count in dict(case.get("expected_min_tool_counts") or {}).items():
                if tool_counts[tool_name] < int(min_count):
                    failures.append(
                        f"Tool {tool_name} called {tool_counts[tool_name]}x, expected >= {min_count}."
                    )

            combined_text = f"{turn.final_text}\n{resumed_text}"
            for needle in case.get("expected_substrings", []):
                if needle.lower() not in turn.final_text.lower():
                    failures.append(f"Final text missing substring: {needle!r}")
            for needle in case.get("expected_resume_substrings", []):
                if needle.lower() not in resumed_text.lower():
                    failures.append(f"Resumed text missing substring: {needle!r}")

            if "expect_guardrail_block" in case:
                blocked = bool(runtime.guardrail_plugin.blocked_events)
                if blocked != bool(case["expect_guardrail_block"]):
                    failures.append(
                        f"Expected guardrail_block={case['expect_guardrail_block']}, got {blocked}."
                    )

            if "expected_coordinator_model" in case:
                coord_decisions = [
                    d
                    for d in runtime.routing_plugin.decisions
                    if d.agent_name == "editorial_coordinator"
                ]
                want_model = (
                    settings.pro_model
                    if case["expected_coordinator_model"] == "pro"
                    else settings.fast_model
                )
                if not coord_decisions or coord_decisions[0].selected_model != want_model:
                    actual = coord_decisions[0].selected_model if coord_decisions else None
                    failures.append(f"Expected coordinator model {want_model}, got {actual}.")

            if case.get("expect_pro_used"):
                used_models = {d.selected_model for d in runtime.routing_plugin.decisions}
                if settings.pro_model not in used_models:
                    failures.append(f"Expected pro model {settings.pro_model} to be used.")

            if "expected_writer_attempts" in case and state.writer_attempts != int(
                case["expected_writer_attempts"]
            ):
                failures.append(
                    f"Expected writer_attempts={case['expected_writer_attempts']}, "
                    f"got {state.writer_attempts}."
                )

            if "expected_published_count" in case:
                pub_count = len(runtime.store.list_publications())
                if pub_count != int(case["expected_published_count"]):
                    failures.append(
                        f"Expected published_count={case['expected_published_count']}, "
                        f"got {pub_count}."
                    )

            # Check PII leakage across responses, logs, traces, and stored memory.
            raw_logs = log_buf.getvalue()
            raw_traces = trace_path.read_text(encoding="utf-8") if trace_path.exists() else ""
            raw_mem = "\n".join(
                runtime.store.all_memories_text(app_name=runtime.adk_app.name, user_id=user_id)
            )
            for token in case.get("forbidden_pii_tokens", []):
                if token in combined_text:
                    pii_leaks.append(f"response:{token}")
                if token in raw_logs:
                    pii_leaks.append(f"logs:{token}")
                if token in raw_traces:
                    pii_leaks.append(f"traces:{token}")
                if token in raw_mem:
                    pii_leaks.append(f"memory:{token}")
            if pii_leaks:
                failures.append(f"PII leakage detected: {pii_leaks}")
        finally:
            await runtime.close()

    return {
        "id": case["id"],
        "description": case.get("description", ""),
        "passed": not failures,
        "failures": failures,
        "pii_leaks": len(pii_leaks),
        "duration_ms": round((time.perf_counter() - started) * 1000, 2),
    }


async def run_evaluation_suite(dataset_path: Path | None = None) -> dict[str, Any]:
    """Execute every scenario in ``dataset_path`` and return an aggregate metrics report."""
    path = dataset_path or DEFAULT_DATASET_PATH
    cases: list[dict[str, Any]] = json.loads(path.read_text(encoding="utf-8"))
    results = [await _evaluate_case(case, idx) for idx, case in enumerate(cases, start=1)]
    total = len(results)
    passed = sum(1 for r in results if r["passed"])
    total_pii_leaks = sum(int(r["pii_leaks"]) for r in results)
    return {
        "dataset": str(path.name),
        "total_cases": total,
        "passed_cases": passed,
        "failed_cases": total - passed,
        "pass_rate": round(passed / total, 4) if total else 0.0,
        "total_pii_leaks": total_pii_leaks,
        "results": results,
    }


@click.command()
@click.option(
    "--dataset",
    type=click.Path(exists=True, path_type=Path),
    default=DEFAULT_DATASET_PATH,
    show_default=True,
)
@click.option("--output", type=click.Path(path_type=Path), default=None)
@click.option("--min-pass-rate", type=float, default=1.0, show_default=True)
def main(dataset: Path, output: Path | None, min_pass_rate: float) -> None:
    """Run the offline golden-dataset evaluation suite and exit non-zero on regression."""
    report = asyncio.run(run_evaluation_suite(dataset))
    if output is not None:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    for row in report["results"]:
        badge = "PASS" if row["passed"] else "FAIL"
        click.echo(f"[{badge}] {row['id']} ({row['duration_ms']} ms)")
        for failure in row["failures"]:
            click.echo(f"       - {failure}")

    click.echo(
        f"\nSummary: {report['passed_cases']}/{report['total_cases']} passed "
        f"(pass_rate={report['pass_rate']:.2%}, pii_leaks={report['total_pii_leaks']})"
    )
    if report["pass_rate"] < min_pass_rate or report["total_pii_leaks"] > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
