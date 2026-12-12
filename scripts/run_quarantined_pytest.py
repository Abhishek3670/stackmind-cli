"""Run pytest and fail closed on unexpected failures or stale allowlist entries.

Usage:
    python scripts/run_quarantined_pytest.py --baseline tests/quarantine-pre-phase1-5ad0775.txt --strict-stale -- -q --tb=line
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

import pytest


@dataclass(frozen=True)
class QuarantineSummary:
    """Comparison of observed failing/executed node IDs against a tracked allowlist."""

    unexpected: tuple[str, ...]
    quarantined: tuple[str, ...]
    stale: tuple[str, ...]


def normalize_nodeid(nodeid: str) -> str:
    """Normalize Windows/POSIX separators in pytest node IDs while preserving test params."""
    text = str(nodeid or "").strip()
    if "::" in text:
        path_part, rest = text.split("::", 1)
        return f"{path_part.replace('\\', '/')}" + f"::{rest}"
    return text.replace("\\", "/")


def load_quarantine_allowlist(path: Path) -> set[str]:
    """Load non-empty, non-comment pytest node IDs from a tracked allowlist file."""
    allowlist_path = Path(path)
    if not allowlist_path.is_file():
        raise FileNotFoundError(f"Quarantine allowlist not found: {allowlist_path}")
    entries: set[str] = set()
    for raw_line in allowlist_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        entries.add(normalize_nodeid(line))
    if not entries:
        raise ValueError(f"Quarantine allowlist is empty: {allowlist_path}")
    return entries


def evaluate_quarantine(
    failed_nodeids: Sequence[str],
    allowlist: set[str],
    *,
    executed_nodeids: Sequence[str] | None = None,
    full_suite: bool = False,
) -> QuarantineSummary:
    """Partition observed outcomes into unexpected failures, matched quarantine IDs, and stale entries."""
    norm_allow = {normalize_nodeid(n) for n in allowlist}
    observed_failed = {normalize_nodeid(n) for n in failed_nodeids if str(n).strip()}
    if full_suite:
        stale_set = norm_allow - observed_failed
    elif executed_nodeids is not None:
        observed_exec = {normalize_nodeid(n) for n in executed_nodeids if str(n).strip()}
        stale_set = (norm_allow & observed_exec) - observed_failed
    else:
        stale_set = set()
    return QuarantineSummary(
        unexpected=tuple(sorted(observed_failed - norm_allow)),
        quarantined=tuple(sorted(observed_failed & norm_allow)),
        stale=tuple(sorted(stale_set)),
    )


class _FailureCollector:
    """Pytest plugin collecting exact normalized node IDs across setup/call/teardown/collection."""

    def __init__(self) -> None:
        self.failed_nodeids: list[str] = []
        self.executed_nodeids: list[str] = []

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        norm = normalize_nodeid(report.nodeid)
        if report.when == "call" or (report.when == "setup" and (report.failed or report.skipped)):
            self.executed_nodeids.append(norm)
        if report.failed:
            self.failed_nodeids.append(norm)

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        if report.failed:
            self.failed_nodeids.append(normalize_nodeid(report.nodeid))


def run_quarantined_pytest(
    baseline_path: Path,
    pytest_args: Sequence[str],
    *,
    strict_stale: bool = False,
) -> int:
    """Execute pytest with exact failure and stale-allowlist enforcement."""
    allowlist = load_quarantine_allowlist(baseline_path)
    collector = _FailureCollector()
    exit_code = int(pytest.main(list(pytest_args), plugins=[collector]))
    summary = evaluate_quarantine(
        collector.failed_nodeids,
        allowlist,
        executed_nodeids=collector.executed_nodeids,
        full_suite=strict_stale,
    )

    if summary.unexpected:
        print(
            f"[quarantine-gate] FAIL: {len(summary.unexpected)} unexpected failure(s) outside {baseline_path}:",
            file=sys.stderr,
        )
        for nid in summary.unexpected:
            print(f"  UNEXPECTED: {nid}", file=sys.stderr)
        return 1

    # Exit codes other than 0 (all pass) and 1 (tests failed) indicate interrupted/usage/internal error.
    if exit_code not in (0, 1):
        print(
            f"[quarantine-gate] FAIL: pytest exited abnormally with code {exit_code}.",
            file=sys.stderr,
        )
        return exit_code

    if strict_stale and summary.stale:
        print(
            f"[quarantine-gate] FAIL: {len(summary.stale)} stale quarantine entry/entries in {baseline_path} "
            f"(tests now pass or were removed — shrink the allowlist):",
            file=sys.stderr,
        )
        for nid in summary.stale:
            print(f"  STALE: {nid}", file=sys.stderr)
        return 1

    if summary.stale:
        print(
            f"[quarantine-gate] WARN: {len(summary.stale)} executed quarantined test(s) passed; remove from {baseline_path}:"
        )
        for nid in summary.stale:
            print(f"  PASSED_QUARANTINED: {nid}")

    print(
        f"[quarantine-gate] PASS: 0 unexpected failures "
        f"({len(summary.quarantined)} quarantined matched in {baseline_path})."
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run pytest gated on a tracked quarantine allowlist.")
    parser.add_argument("--baseline", required=True, type=Path, help="Path to newline-delimited allowlist file.")
    parser.add_argument(
        "--strict-stale",
        action="store_true",
        help="Fail closed if any entry in --baseline no longer fails (enforces allowlist shrinkage).",
    )
    parser.add_argument("pytest_args", nargs=argparse.REMAINDER, help="Arguments passed through to pytest.")
    ns = parser.parse_args(argv)
    args = list(ns.pytest_args)
    if args and args[0] == "--":
        args = args[1:]
    return run_quarantined_pytest(ns.baseline, args, strict_stale=bool(ns.strict_stale))


if __name__ == "__main__":
    raise SystemExit(main())
