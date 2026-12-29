"""Tests for Criteria 13, 14, and 16: JSON logging, intent-vs-outcome, and PII redaction."""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace

from app.adapters.pii import CloudDlpPiiScrubber, RegexPiiScrubber
from tests.conftest import parse_json_lines

APP_DIR = Path(__file__).resolve().parent.parent / "app"


def test_no_bare_print_statements_in_app_package() -> None:
    offenders: list[str] = []
    for py_file in sorted(APP_DIR.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "print"
            ):
                offenders.append(f"{py_file.relative_to(APP_DIR)}:{node.lineno}")
    assert not offenders, f"Found bare print() calls in app/: {offenders}"


def test_regex_pii_scrubber_redacts_common_patterns_and_sensitive_keys() -> None:
    scrubber = RegexPiiScrubber()
    fake_api_key = "sk-" + "syntheticDemoKeyValue99"
    fake_bearer = "Bearer " + "synthetic.jwt.payload"
    sample = (
        f"Email sam@pebblestack.example, phone +1-555-010-2233, ssn 000-12-3456, "
        f"ip 192.0.2.44, card 4242-4242-4242-4242, key {fake_api_key}, auth {fake_bearer}, "
        f"non-card-id 1234567890123456."
    )
    result = scrubber.scrub_text(sample)
    assert "sam@pebblestack.example" not in result.text
    assert "555-010-2233" not in result.text
    assert "000-12-3456" not in result.text
    assert "192.0.2.44" not in result.text
    assert "4242-4242-4242-4242" not in result.text
    assert fake_api_key not in result.text
    assert "synthetic.jwt.payload" not in result.text
    # Non-Luhn 16-digit identifier is preserved.
    assert "1234567890123456" in result.text
    assert {"EMAIL", "PHONE", "SSN", "IP_ADDRESS", "CREDIT_CARD", "SECRET"}.issubset(
        result.findings
    )

    nested = scrubber.scrub_data({"api_key": "raw-val", "user": {"email": "a@example.com"}})
    assert nested["api_key"] == "[REDACTED:SECRET]"
    assert nested["user"]["email"] == "[REDACTED:EMAIL]"


def test_cloud_dlp_scrubber_uses_client_and_falls_back_safely_on_error() -> None:
    calls: list[dict] = []

    class FakeDlpClient:
        def deidentify_content(self, *, request: dict):
            calls.append(request)
            return SimpleNamespace(
                item=SimpleNamespace(value="Contact [EMAIL_ADDRESS] today."),
                overview=SimpleNamespace(
                    transformation_summaries=[
                        SimpleNamespace(info_type=SimpleNamespace(name="EMAIL_ADDRESS"))
                    ]
                ),
            )

    scrubber = CloudDlpPiiScrubber(project_id="demo-proj", client=FakeDlpClient())
    res = scrubber.scrub_text("Contact a@example.com today.")
    assert len(calls) == 1
    assert calls[0]["parent"] == "projects/demo-proj"
    assert res.text == "Contact [EMAIL_ADDRESS] today."
    assert "EMAIL_ADDRESS" in res.findings
    assert not res.used_fallback

    class FailingDlpClient:
        def deidentify_content(self, *, request: dict):
            _ = request
            raise RuntimeError("simulated RPC outage")

    failing_scrubber = CloudDlpPiiScrubber(project_id="demo-proj", client=FailingDlpClient())
    fallback_res = failing_scrubber.scrub_text("Email dev@example.com")
    assert fallback_res.used_fallback is True
    assert "dev@example.com" not in fallback_res.text
    assert "[REDACTED:EMAIL]" in fallback_res.text


def test_structured_json_logs_capture_intent_vs_outcome_without_pii(runtime_factory) -> None:
    async def _run() -> None:
        rt, log_buf, _, _ = runtime_factory()
        try:
            await rt.run_turn(
                user_id="editor-log",
                message="Search the KB for OpenTelemetry tracing (contact dev@pebblestack.example).",
            )
            await rt.consolidator.drain()
        finally:
            await rt.close()

        raw = log_buf.getvalue()
        assert "dev@pebblestack.example" not in raw
        records = parse_json_lines(raw)
        event_types = [r.get("event_type") for r in records if "event_type" in r]
        assert "tool_intent" in event_types
        assert "tool_outcome" in event_types
        assert "agent_intent" in event_types
        assert "agent_outcome" in event_types

        intents = {
            r["correlation_id"]: r
            for r in records
            if r.get("event_type") == "tool_intent"
            and r.get("tool_name") == "search_editorial_knowledge_base"
        }
        outcomes = {
            r["correlation_id"]: r
            for r in records
            if r.get("event_type") == "tool_outcome"
            and r.get("tool_name") == "search_editorial_knowledge_base"
        }
        assert intents
        assert set(intents) == set(outcomes)
        corr_id = next(iter(intents))
        assert intents[corr_id]["rationale"]
        assert "sanitized_args" in intents[corr_id]
        assert "dev@pebblestack.example" not in str(intents[corr_id]["sanitized_args"])
        assert outcomes[corr_id]["status"] == "ok"
        assert outcomes[corr_id]["latency_ms"] >= 0.0
        assert outcomes[corr_id]["logging.googleapis.com/trace"]
        assert outcomes[corr_id]["logging.googleapis.com/spanId"]

    asyncio.run(_run())
