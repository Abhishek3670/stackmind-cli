"""Run pytest and fail closed on unexpected failures or stale allowlist entries.

Usage:
    python scripts/run_quarantined_pytest.py --baseline tests/quarantine-pre-phase1-5ad0775.txt --strict-stale -- -q --tb=line
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

import pytest

_KNOWN_PLATFORMS = frozenset({"win32", "linux", "darwin"})
_PLATFORM_LINE_RE = re.compile(r"^\[([a-z0-9_-]+)\]\s+(.+)$")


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


def load_quarantine_allowlist(path: Path, *, platform: str | None = None) -> set[str]:
    """Load non-empty, non-comment pytest node IDs for the active platform."""
    allowlist_path = Path(path)
    if not allowlist_path.is_file():
        raise FileNotFoundError(f"Quarantine allowlist not found: {allowlist_path}")
    active_platform = sys.platform if platform is None else str(platform)
    entries: set[str] = set()
    parsed_any = False
    for raw_line in allowlist_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parsed_any = True
        match = _PLATFORM_LINE_RE.match(line)
        if match:
            tag, target = match.group(1), match.group(2).strip()
            if tag not in _KNOWN_PLATFORMS:
                raise ValueError(f"Unknown quarantine platform tag {tag!r} in {allowlist_path}")
            if tag != active_platform:
                continue
            entries.add(normalize_nodeid(target))
        else:
            entries.add(normalize_nodeid(line))
    if not parsed_any:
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
    """Pytest plugin collecting exact normalized node IDs and optionally sharding items."""

    def __init__(self, *, shard_index: int | None = None, shard_count: int | None = None) -> None:
        self.failed_nodeids: list[str] = []
        self.executed_nodeids: list[str] = []
        self.shard_index = shard_index
        self.shard_count = shard_count

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, config: pytest.Config, items: list[pytest.Item]) -> None:
        if self.shard_count is None or self.shard_index is None:
            return
        ordered = sorted(items, key=lambda item: normalize_nodeid(item.nodeid))
        kept: list[pytest.Item] = []
        deselected: list[pytest.Item] = []
        for idx, item in enumerate(ordered):
            if idx % self.shard_count == self.shard_index:
                kept.append(item)
            else:
                deselected.append(item)
        if deselected:
            config.hook.pytest_deselected(items=deselected)
        items[:] = kept

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        norm = normalize_nodeid(report.nodeid)
        if report.when == "call" or (report.when == "setup" and (report.failed or report.skipped)):
            self.executed_nodeids.append(norm)
        if report.failed:
            self.failed_nodeids.append(norm)

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        if report.failed:
            self.failed_nodeids.append(normalize_nodeid(report.nodeid))


def _report_summary(
    summary: QuarantineSummary,
    *,
    baseline_path: Path,
    exit_code: int,
    strict_stale: bool,
) -> int:
    if summary.unexpected:
        print(
            f"[quarantine-gate] FAIL: {len(summary.unexpected)} unexpected failure(s) outside {baseline_path}:",
            file=sys.stderr,
        )
        for nid in summary.unexpected:
            print(f"  UNEXPECTED: {nid}", file=sys.stderr)
        if os.environ.get("GITHUB_ACTIONS") == "true":
            for nid in summary.unexpected[:8]:
                print(f"::error title=Unexpected pytest failure::{nid}", file=sys.stderr)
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
        if os.environ.get("GITHUB_ACTIONS") == "true":
            for nid in summary.stale[:8]:
                print(f"::error title=Stale quarantine entry::{nid}", file=sys.stderr)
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


def run_quarantined_pytest(
    baseline_path: Path,
    pytest_args: Sequence[str],
    *,
    strict_stale: bool = False,
    platform: str | None = None,
    shard_index: int | None = None,
    shard_count: int | None = None,
    report_json: Path | None = None,
) -> int:
    """Execute pytest with exact failure, optional sharding, and stale-allowlist enforcement."""
    if (shard_index is None) != (shard_count is None):
        raise ValueError("--shard-index and --shard-count must be supplied together")
    if shard_count is not None:
        if shard_count < 1 or shard_index is None or not (0 <= shard_index < shard_count):
            raise ValueError(f"Invalid shard specification: {shard_index}/{shard_count}")
        if shard_count > 1 and strict_stale:
            raise ValueError("--strict-stale cannot be checked on an individual shard; run it on --aggregate")

    allowlist = load_quarantine_allowlist(baseline_path, platform=platform)
    collector = _FailureCollector(shard_index=shard_index, shard_count=shard_count)
    exit_code = int(pytest.main(list(pytest_args), plugins=[collector]))
    summary = evaluate_quarantine(
        collector.failed_nodeids,
        allowlist,
        executed_nodeids=collector.executed_nodeids,
        full_suite=strict_stale,
    )
    if report_json is not None:
        report_path = Path(report_json)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "exit_code": exit_code,
            "failed": sorted({normalize_nodeid(n) for n in collector.failed_nodeids if str(n).strip()}),
            "executed": sorted({normalize_nodeid(n) for n in collector.executed_nodeids if str(n).strip()}),
        }
        report_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    return _report_summary(summary, baseline_path=baseline_path, exit_code=exit_code, strict_stale=strict_stale)


def aggregate_quarantine_reports(
    baseline_path: Path,
    report_specs: Sequence[str],
    *,
    strict_stale: bool = False,
    platform: str | None = None,
) -> int:
    """Aggregate shard JSON reports and enforce quarantine + stale allowlist across the union."""
    allowlist = load_quarantine_allowlist(baseline_path, platform=platform)
    report_paths: list[Path] = []
    for spec in report_specs:
        matched = sorted(glob.glob(spec, recursive=True))
        if matched:
            report_paths.extend(Path(p) for p in matched)
        else:
            report_paths.append(Path(spec))
    if not report_paths:
        print("[quarantine-gate] FAIL: no shard report files supplied.", file=sys.stderr)
        return 2

    all_failed: list[str] = []
    all_executed: list[str] = []
    for path in report_paths:
        if not path.is_file():
            print(f"[quarantine-gate] FAIL: shard report not found: {path}", file=sys.stderr)
            return 2
        data = json.loads(path.read_text(encoding="utf-8"))
        shard_exit = int(data.get("exit_code", 2))
        if shard_exit not in (0, 1):
            print(f"[quarantine-gate] FAIL: shard {path} exited abnormally with {shard_exit}.", file=sys.stderr)
            return shard_exit
        executed = list(data.get("executed") or [])
        if not executed:
            print(f"[quarantine-gate] FAIL: shard {path} executed 0 tests.", file=sys.stderr)
            return 2
        all_executed.extend(executed)
        all_failed.extend(data.get("failed") or [])

    summary = evaluate_quarantine(
        all_failed,
        allowlist,
        executed_nodeids=all_executed,
        full_suite=strict_stale,
    )
    return _report_summary(summary, baseline_path=baseline_path, exit_code=0 if not all_failed else 1, strict_stale=strict_stale)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run pytest gated on a tracked quarantine allowlist.")
    parser.add_argument("--baseline", required=True, type=Path, help="Path to newline-delimited allowlist file.")
    parser.add_argument(
        "--strict-stale",
        action="store_true",
        help="Fail closed if any entry in --baseline no longer fails (enforces allowlist shrinkage).",
    )
    parser.add_argument("--shard-index", type=int, default=None, help="Zero-based shard index.")
    parser.add_argument("--shard-count", type=int, default=None, help="Total shard count.")
    parser.add_argument("--report-json", type=Path, default=None, help="Write JSON shard report to this path.")
    parser.add_argument("--aggregate", nargs="+", default=None, help="Aggregate JSON shard reports instead of running pytest.")
    parser.add_argument("--platform", type=str, default=None, help="Override sys.platform for allowlist platform tags.")
    parser.add_argument("pytest_args", nargs=argparse.REMAINDER, help="Arguments passed through to pytest.")
    ns = parser.parse_args(argv)
    if ns.aggregate is not None:
        return aggregate_quarantine_reports(
            ns.baseline,
            ns.aggregate,
            strict_stale=bool(ns.strict_stale),
            platform=ns.platform,
        )
    args = list(ns.pytest_args)
    if args and args[0] == "--":
        args = args[1:]
    return run_quarantined_pytest(
        ns.baseline,
        args,
        strict_stale=bool(ns.strict_stale),
        platform=ns.platform,
        shard_index=ns.shard_index,
        shard_count=ns.shard_count,
        report_json=ns.report_json,
    )


if __name__ == "__main__":
    raise SystemExit(main())
