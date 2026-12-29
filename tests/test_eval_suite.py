"""Tests for Criterion 17: runs the offline golden-dataset evaluation suite."""

from __future__ import annotations

import asyncio

from evals.run_evals import run_evaluation_suite


def test_golden_dataset_evaluation_suite_passes_without_pii_leaks() -> None:
    report = asyncio.run(run_evaluation_suite())
    assert report["total_cases"] >= 10
    assert report["failed_cases"] == 0, report["results"]
    assert report["pass_rate"] == 1.0
    assert report["total_pii_leaks"] == 0
