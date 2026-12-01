"""
Field-level eval for the trip parser (issue #55).

Two case sets, same format:
  synthetic  tests/eval/fixtures/*.json (in the repo; fictional spots from
             tests/eval/spots.json, invented messages only)
  private    $FISHING_LOG_DATA_DIR/eval/parser_cases.json (default data/eval/,
             gitignored). Real messages live ONLY here, never in the repo. The file
             is a list of cases, or {"spots_file": "<path>", "cases": [...]}; without
             spots_file the normal seed/spots.json is used. Skipped when missing.

Each case:

    {
      "id": "...", "description": "...",
      "text": "<message>", "sent_at": "<ISO with offset>",
      "previous_message": "<optional>",
      "expected": { ...partial ParsedTrip... }
    }

`expected` is partial: only the fields it lists are scored, one point per leaf.
Leaf matchers:
  "str" / 3 / true / null   exact match (strings: case- and whitespace-insensitive;
                            null also matches an empty list)
  {"$any": [a, b]}          matches any of the alternatives
  {"$contains": "x"}        actual text (or list of texts) contains substring(s);
                            a list means all substrings must appear
  {"$approx": 20, "tol": 1} numeric within tolerance
  {"$len": n} / {"$min_len": n}   list length
  {"$some": {...}}          some list item matches every leaf of the sub-expectation
  {"$none": {...}}          no list item matches the sub-expectation
A list of objects is matched order-independently: each expected item is paired
with the best-matching unused actual item, then its leaves are scored.
Virtual top-level key "_total_catch_qty" scores the sum of my_catches[].qty.

Run against the live API (skips when no credentials are found):

    uv run python -m pipeline.parser.evaluation [--set synthetic|private|all]
        [--only ID] [--verbose] [--json out.json]
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

FIXTURES_DIR = Path(__file__).resolve().parents[2] / "tests" / "eval" / "fixtures"
EVAL_SPOTS_FILE = FIXTURES_DIR.parent / "spots.json"


def private_cases_path() -> Path:
    data_dir = Path(os.environ.get("FISHING_LOG_DATA_DIR", FIXTURES_DIR.parents[2] / "data"))
    return data_dir / "eval" / "parser_cases.json"


@dataclass
class FieldResult:
    path: str
    ok: bool
    expected: Any
    actual: Any


@dataclass
class FixtureResult:
    id: str
    fields: list[FieldResult] = field(default_factory=list)
    error: str | None = None
    output: dict | None = None

    @property
    def correct(self) -> int:
        return sum(f.ok for f in self.fields)

    @property
    def total(self) -> int:
        return len(self.fields)

    @property
    def accuracy(self) -> float:
        return self.correct / self.total if self.total else 0.0


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------

def _norm(s: Any) -> str:
    return re.sub(r"\s+", " ", str(s)).strip().lower()


def _text(actual: Any) -> str:
    if isinstance(actual, list):
        return " | ".join(_text(a) for a in actual)
    if isinstance(actual, dict):
        return " | ".join(_text(v) for v in actual.values() if v is not None)
    return "" if actual is None else _norm(actual)


def _is_op(x: Any) -> bool:
    return isinstance(x, dict) and any(k.startswith("$") for k in x)


def _match_leaf(expected: Any, actual: Any) -> bool:
    if _is_op(expected):
        if "$any" in expected:
            return any(_match_leaf(alt, actual) for alt in expected["$any"])
        if "$contains" in expected:
            subs = expected["$contains"]
            subs = subs if isinstance(subs, list) else [subs]
            hay = _text(actual)
            return bool(hay) and all(_norm(s) in hay for s in subs)
        if "$approx" in expected:
            if not isinstance(actual, (int, float)) or isinstance(actual, bool):
                return False
            return abs(actual - expected["$approx"]) <= expected.get("tol", 0.5)
        if "$len" in expected:
            return isinstance(actual, list) and len(actual) == expected["$len"]
        if "$min_len" in expected:
            return isinstance(actual, list) and len(actual) >= expected["$min_len"]
        if "$some" in expected:
            return isinstance(actual, list) and any(_all_match(expected["$some"], a) for a in actual)
        if "$none" in expected:
            return not isinstance(actual, list) or not any(_all_match(expected["$none"], a) for a in actual)
        raise ValueError(f"unknown matcher {expected}")
    if expected is None:
        return actual is None or actual == []
    if isinstance(expected, bool) or isinstance(actual, bool):
        return expected is actual
    if isinstance(expected, (int, float)):
        return isinstance(actual, (int, float)) and abs(actual - expected) < 1e-6
    if isinstance(expected, str):
        return actual is not None and _norm(expected) == _norm(actual)
    return expected == actual


def _all_match(expected: Any, actual: Any) -> bool:
    results = _score(expected, actual, "")
    return bool(results) and all(r.ok for r in results)


def _score(expected: Any, actual: Any, path: str) -> list[FieldResult]:
    if isinstance(expected, dict) and not _is_op(expected):
        actual = actual if isinstance(actual, dict) else {}
        out: list[FieldResult] = []
        for key, exp in expected.items():
            out += _score(exp, actual.get(key), f"{path}.{key}" if path else key)
        return out
    if isinstance(expected, list) and all(isinstance(e, dict) and not _is_op(e) for e in expected):
        return _score_object_list(expected, actual if isinstance(actual, list) else [], path)
    return [FieldResult(path, _match_leaf(expected, actual), expected, actual)]


def _score_object_list(expected: list[dict], actual: list, path: str) -> list[FieldResult]:
    """Greedy order-independent pairing of expected objects with actual objects."""
    used: set[int] = set()
    out: list[FieldResult] = []
    for i, exp in enumerate(expected):
        best, best_results = None, None
        for j, act in enumerate(actual):
            if j in used:
                continue
            res = _score(exp, act, f"{path}[{i}]")
            if best_results is None or sum(r.ok for r in res) > sum(r.ok for r in best_results):
                best, best_results = j, res
        if best is None:
            best_results = _score(exp, {}, f"{path}[{i}]")
            for r in best_results:
                r.ok = False
        else:
            used.add(best)
        out += best_results
    return out


def score(expected: dict, actual: dict) -> list[FieldResult]:
    expected = dict(expected)
    results: list[FieldResult] = []
    if "_total_catch_qty" in expected:
        exp_total = expected.pop("_total_catch_qty")
        total = sum((c.get("qty") or 0) for c in actual.get("my_catches") or [])
        results.append(FieldResult("_total_catch_qty", _match_leaf(exp_total, total), exp_total, total))
    return results + _score(expected, actual, "")


# ---------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------

def load_fixtures(directory: Path = FIXTURES_DIR) -> list[dict]:
    fixtures = []
    for p in sorted(directory.glob("*.json")):
        data = json.loads(p.read_text())
        data.setdefault("id", p.stem)
        data.setdefault("spots_file", str(EVAL_SPOTS_FILE))
        fixtures.append(data)
    return fixtures


def load_private_cases(path: Path | None = None) -> list[dict]:
    """Cases from the private (out-of-repo) file; [] when it does not exist."""
    path = path or private_cases_path()
    if not path.exists():
        return []
    raw = json.loads(path.read_text())
    spots_file = None
    if isinstance(raw, dict):
        spots_file = raw.get("spots_file")
        raw = raw.get("cases", [])
    cases = []
    for i, case in enumerate(raw):
        case = dict(case)
        case.setdefault("id", f"private_{i + 1:02d}")
        if spots_file and "spots_file" not in case:
            case["spots_file"] = str((path.parent / spots_file).resolve())
        cases.append(case)
    return cases


def has_credentials() -> bool:
    """Best-effort check for Anthropic credentials the SDK would pick up."""
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        return True
    if os.environ.get("ANTHROPIC_FEDERATION_RULE_ID") and (
        os.environ.get("ANTHROPIC_IDENTITY_TOKEN") or os.environ.get("ANTHROPIC_IDENTITY_TOKEN_FILE")
    ):
        return True
    if shutil.which("ant"):
        try:
            out = subprocess.run(["ant", "auth", "status"], capture_output=True, text=True, timeout=15)
            if "(active)" in out.stdout:
                return True
        except (OSError, subprocess.SubprocessError):
            pass
    return False


ParseFn = Callable[[dict], dict]


def default_parse_fn(fixture: dict) -> dict:
    from .client import parse_message

    parsed = parse_message(
        fixture["text"],
        sent_at=fixture.get("sent_at"),
        tz=fixture.get("tz", "America/New_York"),
        previous_message=fixture.get("previous_message"),
        spots_file=Path(fixture["spots_file"]) if fixture.get("spots_file") else None,
    )
    return parsed.model_dump(mode="json")


def run_eval(fixtures: list[dict], parse_fn: ParseFn = default_parse_fn) -> list[FixtureResult]:
    results = []
    for fx in fixtures:
        res = FixtureResult(fx["id"])
        try:
            res.output = parse_fn(fx)
            res.fields = score(fx["expected"], res.output)
        except Exception as e:  # report and keep going
            res.error = f"{type(e).__name__}: {e}"
            res.fields = [
                FieldResult(r.path, False, r.expected, None) for r in score(fx["expected"], {})
            ]
        results.append(res)
    return results


def summarize(results: list[FixtureResult]) -> dict:
    correct = sum(r.correct for r in results)
    total = sum(r.total for r in results)
    return {
        "fixtures": len(results),
        "errors": sum(r.error is not None for r in results),
        "fields_correct": correct,
        "fields_total": total,
        "field_accuracy": round(correct / total, 4) if total else 0.0,
        "per_fixture": {r.id: round(r.accuracy, 4) for r in results},
    }


def format_report(results: list[FixtureResult], verbose: bool = False) -> str:
    lines = []
    for r in results:
        status = f"ERROR {r.error}" if r.error else f"{r.correct}/{r.total}"
        lines.append(f"{r.id:<32} {r.accuracy:6.1%}  {status}")
        for f in r.fields:
            if verbose or not f.ok:
                mark = "ok  " if f.ok else "MISS"
                lines.append(f"    {mark} {f.path}: expected {f.expected!r}, got {f.actual!r}")
    s = summarize(results)
    lines.append("")
    lines.append(
        f"Field accuracy: {s['fields_correct']}/{s['fields_total']} = {s['field_accuracy']:.1%} "
        f"across {s['fixtures']} fixtures ({s['errors']} errors)"
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="python -m pipeline.parser.evaluation", description=__doc__.split("\n")[1])
    ap.add_argument("--set", choices=["synthetic", "private", "all"], default="all",
                    help="Which case set to run (default: all available)")
    ap.add_argument("--only", help="Run fixtures whose id contains this string")
    ap.add_argument("--verbose", action="store_true", help="Show every scored field, not just misses")
    ap.add_argument("--json", help="Write summary and raw model outputs to this file")
    args = ap.parse_args(argv)

    if not has_credentials():
        print("Skipping parser eval: no Anthropic credentials (set ANTHROPIC_API_KEY or run `ant auth login`).")
        return 0
    fixtures = []
    if args.set in ("synthetic", "all"):
        fixtures += load_fixtures()
    if args.set in ("private", "all"):
        private = load_private_cases()
        if not private:
            print(f"(no private cases at {private_cases_path()})")
        fixtures += private
    if args.only:
        fixtures = [f for f in fixtures if args.only in f["id"]]
    results = run_eval(fixtures)
    print(format_report(results, verbose=args.verbose))
    if args.json:
        Path(args.json).write_text(json.dumps(
            {"summary": summarize(results), "outputs": {r.id: r.output for r in results}}, indent=2
        ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
