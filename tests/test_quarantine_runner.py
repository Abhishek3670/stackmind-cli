"""Unit tests for scripts.run_quarantined_pytest."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from scripts.run_quarantined_pytest import (
    evaluate_quarantine,
    load_quarantine_allowlist,
    normalize_nodeid,
)


def test_normalize_nodeid_handles_windows_backslashes() -> None:
    assert (
        normalize_nodeid(r"tests\sub\test_x.py::TestCls::test_one[a\b]")
        == r"tests/sub/test_x.py::TestCls::test_one[a\b]"
    )


def test_load_quarantine_allowlist_reads_tracked_baseline_79_win32_and_77_linux() -> None:
    baseline = Path(__file__).resolve().parent / "quarantine-pre-phase1-5ad0775.txt"
    win_entries = load_quarantine_allowlist(baseline, platform="win32")
    linux_entries = load_quarantine_allowlist(baseline, platform="linux")
    assert len(win_entries) == 79
    assert len(linux_entries) == 77
    assert "tests/test_tool_hardening.py::test_consecutive_tool_failures_halt_loop" in linux_entries
    assert (
        "tests/test_tui_alternate_buffer_and_layout.py::test_render_full_screen_workspace_preserves_ansi_styling_and_badges"
        in win_entries
    )
    assert (
        "tests/test_tui_alternate_buffer_and_layout.py::test_render_full_screen_workspace_preserves_ansi_styling_and_badges"
        not in linux_entries
    )


def test_load_quarantine_allowlist_platform_filtering_and_unknown_tag(tmp_path: Path) -> None:
    cfg = tmp_path / "bl.txt"
    cfg.write_text(
        "[win32] tests/a.py::test_win\n"
        "[linux] tests/a.py::test_lin\n"
        "tests/a.py::test_all\n",
        encoding="utf-8",
    )
    assert load_quarantine_allowlist(cfg, platform="win32") == {
        "tests/a.py::test_win",
        "tests/a.py::test_all",
    }
    assert load_quarantine_allowlist(cfg, platform="linux") == {
        "tests/a.py::test_lin",
        "tests/a.py::test_all",
    }

    bad = tmp_path / "bad.txt"
    bad.write_text("[solaris] tests/a.py::test_x\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Unknown quarantine platform tag"):
        load_quarantine_allowlist(bad, platform="linux")


def test_load_quarantine_allowlist_fails_closed_when_missing_or_empty(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_quarantine_allowlist(tmp_path / "missing.txt")

    empty = tmp_path / "empty.txt"
    empty.write_text("# comment only\n\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_quarantine_allowlist(empty)


def test_evaluate_quarantine_distinguishes_unexpected_quarantined_and_stale() -> None:
    summary = evaluate_quarantine(
        [r"tests\a.py::test_known", "tests/b.py::test_new_regression"],
        {"tests/a.py::test_known", "tests/c.py::test_fixed"},
        full_suite=True,
    )
    assert summary.unexpected == ("tests/b.py::test_new_regression",)
    assert summary.quarantined == ("tests/a.py::test_known",)
    assert summary.stale == ("tests/c.py::test_fixed",)


def test_runner_fails_on_unexpected_or_stale_and_passes_when_exact_match(tmp_path: Path) -> None:
    sample_test = tmp_path / "test_sample.py"
    sample_test.write_text(
        "def test_ok():\n    assert True\n\n"
        "def test_known():\n    assert False\n",
        encoding="utf-8",
    )
    script = Path(__file__).resolve().parent.parent / "scripts" / "run_quarantined_pytest.py"

    # 1. Unexpected failure -> exits 1
    bad_baseline = tmp_path / "other.txt"
    bad_baseline.write_text("tests/unrelated.py::test_x\n", encoding="utf-8")
    res_fail = subprocess.run(
        [
            sys.executable,
            str(script),
            "--baseline",
            str(bad_baseline),
            "--",
            "-q",
            "--rootdir",
            str(tmp_path),
            "-o",
            "testpaths=.",
            "test_sample.py",
        ],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_fail.returncode == 1
    assert "UNEXPECTED:" in res_fail.stderr
    assert "test_known" in res_fail.stderr

    emitted = next(
        line.split("UNEXPECTED:", 1)[1].strip()
        for line in res_fail.stderr.splitlines()
        if "UNEXPECTED:" in line
    )

    # 2. Matching exact nodeid with --strict-stale -> exits 0
    ok_baseline = tmp_path / "ok.txt"
    ok_baseline.write_text(emitted + "\n", encoding="utf-8")
    res_ok = subprocess.run(
        [
            sys.executable,
            str(script),
            "--baseline",
            str(ok_baseline),
            "--strict-stale",
            "--",
            "-q",
            "--rootdir",
            str(tmp_path),
            "-o",
            "testpaths=.",
            "test_sample.py",
        ],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_ok.returncode == 0
    assert "0 unexpected failures" in res_ok.stdout

    # 3. Extra stale entry (now passing) with --strict-stale -> exits 1
    stale_baseline = tmp_path / "stale.txt"
    passing_nodeid = emitted.replace("::test_known", "::test_ok")
    stale_baseline.write_text(f"{emitted}\n{passing_nodeid}\n", encoding="utf-8")
    res_stale = subprocess.run(
        [
            sys.executable,
            str(script),
            "--baseline",
            str(stale_baseline),
            "--strict-stale",
            "--",
            "-q",
            "--rootdir",
            str(tmp_path),
            "-o",
            "testpaths=.",
            "test_sample.py",
        ],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_stale.returncode == 1
    assert "STALE:" in res_stale.stderr
    assert "test_ok" in res_stale.stderr


def test_sharded_reports_and_aggregate_strict_stale(tmp_path: Path) -> None:
    sample_test = tmp_path / "test_sharded.py"
    sample_test.write_text(
        "def test_ok_1():\n    assert True\n\n"
        "def test_ok_2():\n    assert True\n\n"
        "def test_known_fail():\n    assert False\n",
        encoding="utf-8",
    )
    script = Path(__file__).resolve().parent.parent / "scripts" / "run_quarantined_pytest.py"
    baseline = tmp_path / "bl.txt"
    baseline.write_text("test_sharded.py::test_known_fail\n", encoding="utf-8")

    # Run 2 shards and write JSON reports
    reports = []
    for idx in range(2):
        rep = tmp_path / f"shard-{idx}.json"
        reports.append(str(rep))
        res = subprocess.run(
            [
                sys.executable,
                str(script),
                "--baseline",
                str(baseline),
                "--shard-index",
                str(idx),
                "--shard-count",
                "2",
                "--report-json",
                str(rep),
                "--",
                "-q",
                "--rootdir",
                str(tmp_path),
                "-o",
                "testpaths=.",
                "test_sharded.py",
            ],
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr

    # Aggregate with --strict-stale -> passes because test_known_fail failed in one shard
    agg_ok = subprocess.run(
        [sys.executable, str(script), "--baseline", str(baseline), "--strict-stale", "--aggregate", *reports],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert agg_ok.returncode == 0, agg_ok.stderr

    # Extra stale entry in baseline -> aggregate --strict-stale fails closed
    stale_bl = tmp_path / "stale_bl.txt"
    stale_bl.write_text("test_sharded.py::test_known_fail\ntest_sharded.py::test_ok_1\n", encoding="utf-8")
    agg_stale = subprocess.run(
        [sys.executable, str(script), "--baseline", str(stale_bl), "--strict-stale", "--aggregate", *reports],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert agg_stale.returncode == 1
    assert "STALE:" in agg_stale.stderr
