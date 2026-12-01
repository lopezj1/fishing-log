"""
Live parser eval (issue #55). Calls the Anthropic API once per case.

- test_synthetic_fixtures: tests/eval/fixtures (synthetic, in the repo)
- test_private_cases: $FISHING_LOG_DATA_DIR/eval/parser_cases.json (real messages,
  outside the repo); skipped when the file is missing.

Both are skipped without Anthropic credentials. Deselect with `pytest -m "not eval"`.
Full report: uv run python -m pipeline.parser.evaluation --verbose
"""

import os

import pytest

from pipeline.parser import evaluation

pytestmark = [
    pytest.mark.eval,
    pytest.mark.skipif(not evaluation.has_credentials(), reason="no Anthropic credentials"),
]

MIN_ACCURACY = float(os.environ.get("FISHING_LOG_EVAL_MIN_ACCURACY", "0.85"))


def _check(cases):
    results = evaluation.run_eval(cases)
    report = evaluation.format_report(results)
    print(report)
    summary = evaluation.summarize(results)
    assert summary["errors"] == 0, report
    assert summary["field_accuracy"] >= MIN_ACCURACY, report


def test_synthetic_fixtures():
    _check(evaluation.load_fixtures())


def test_private_cases():
    cases = evaluation.load_private_cases()
    if not cases:
        pytest.skip(f"no private cases at {evaluation.private_cases_path()}")
    _check(cases)
