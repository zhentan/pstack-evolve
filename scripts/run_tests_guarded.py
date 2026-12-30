#!/usr/bin/env python3
"""Fail-closed zero-work test runner for unittest suites.

Blocks silent green builds caused by empty discovery, dropped test counts,
import errors, or unallowlisted skipped tests.
"""

from __future__ import annotations

import argparse
import json
import sys
import unittest
from pathlib import Path
from typing import Any, Sequence


def run_guarded_suite(
    *,
    start_dir: Path,
    pattern: str = "test*.py",
    top_level_dir: Path | None = None,
    min_executed: int = 1,
    max_skips: int = 0,
    allowed_skip_substrings: Sequence[str] = (),
    verbosity: int = 2,
) -> dict[str, Any]:
    if min_executed < 1:
        raise ValueError("min_executed must be >= 1")
    if max_skips < 0:
        raise ValueError("max_skips must be >= 0")

    start = Path(start_dir).resolve()
    if not start.is_dir():
        raise FileNotFoundError(f"test start_dir not found: {start}")
    if top_level_dir is not None:
        top = Path(top_level_dir).resolve()
    elif (start / "__init__.py").is_file():
        top = start.parent
    else:
        top = start
    if str(top) not in sys.path:
        sys.path.insert(0, str(top))

    loader = unittest.TestLoader()
    suite = loader.discover(start_dir=str(start), pattern=pattern, top_level_dir=str(top))
    runner = unittest.TextTestRunner(verbosity=verbosity)
    result = runner.run(suite)

    skipped_list = [(str(test), str(reason)) for test, reason in result.skipped]
    # SubTest skips add entries to result.skipped without incrementing testsRun per subTest.
    subtest_cls = getattr(unittest.case, "_SubTest", None)
    method_skips = sum(
        1 for test, _ in result.skipped if not (subtest_cls is not None and isinstance(test, subtest_cls))
    )
    executed = max(0, result.testsRun - method_skips)
    violations: list[str] = []

    if result.errors:
        violations.append(f"errors={len(result.errors)}")
    if result.failures:
        violations.append(f"failures={len(result.failures)}")
    if result.unexpectedSuccesses:
        violations.append(f"unexpected_successes={len(result.unexpectedSuccesses)}")
    if executed < min_executed:
        violations.append(
            f"ZERO_WORK_VIOLATION: executed {executed} tests (< min_executed={min_executed}, discovered={result.testsRun})"
        )
    if len(skipped_list) > max_skips:
        violations.append(
            f"SKIP_BUDGET_EXCEEDED: {len(skipped_list)} skipped (> max_skips={max_skips})"
        )

    unallowlisted_skips: list[dict[str, str]] = []
    allow_tokens = [tok for tok in allowed_skip_substrings if tok]
    for test_name, reason in skipped_list:
        if not allow_tokens or not any(tok in reason for tok in allow_tokens):
            unallowlisted_skips.append({"test": test_name, "reason": reason})
    if unallowlisted_skips:
        violations.append(
            f"UNALLOWLISTED_SKIP: {len(unallowlisted_skips)} skipped test(s) lacked an allowed skip reason"
        )

    ok = result.wasSuccessful() and len(violations) == 0
    return {
        "ok": ok,
        "tests_run": result.testsRun,
        "executed": executed,
        "skipped": len(skipped_list),
        "failures": len(result.failures),
        "errors": len(result.errors),
        "min_executed": min_executed,
        "max_skips": max_skips,
        "unallowlisted_skips": unallowlisted_skips,
        "violations": violations,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fail-closed unittest runner enforcing minimum executed tests and strict skip allowlists."
    )
    parser.add_argument("--start-dir", type=Path, default=Path("tests"))
    parser.add_argument("--top-level-dir", type=Path, default=None)
    parser.add_argument("--pattern", default="test*.py")
    parser.add_argument("--min-executed", type=int, default=1)
    parser.add_argument("--max-skips", type=int, default=0)
    parser.add_argument(
        "--allow-skip-substring",
        action="append",
        default=[],
        dest="allowed_skip_substrings",
        help="Substring a skipTest reason must contain to be permitted (repeatable).",
    )
    parser.add_argument("-q", "--quiet", action="store_true")
    parser.add_argument("--json", action="store_true", help="Print JSON guard summary to stdout.")
    args = parser.parse_args(argv)

    try:
        summary = run_guarded_suite(
            start_dir=args.start_dir,
            pattern=args.pattern,
            top_level_dir=args.top_level_dir,
            min_executed=args.min_executed,
            max_skips=args.max_skips,
            allowed_skip_substrings=args.allowed_skip_substrings,
            verbosity=0 if args.quiet else 2,
        )
    except (ValueError, FileNotFoundError, OSError) as exc:
        print(f"run_tests_guarded: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(summary, indent=2, sort_keys=True))
    else:
        status = "PASS" if summary["ok"] else "FAIL"
        print(
            f"[zero-work-guard] {status}: executed={summary['executed']} "
            f"(min={summary['min_executed']}), skipped={summary['skipped']} "
            f"(max={summary['max_skips']}), failures={summary['failures']}, errors={summary['errors']}"
        )
        for v in summary["violations"]:
            print(f"[zero-work-guard] VIOLATION: {v}", file=sys.stderr)
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
