"""Tests for autonomous self-healing auto-resumption in SessionManager._drive_run."""

import tempfile
from pathlib import Path
from threading import Event
import pytest

from validators.kernel.daemon.storage import DaemonStorage
from validators.kernel.daemon.manager import SessionManager
from validators.kernel.daemon.supervisor.models import Phase, AdvanceResult


def test_drive_run_auto_resumes_only_on_transient_provider_or_verified_recovery(tmp_path: Path, monkeypatch) -> None:
    """Verify _drive_run auto-resumes transient provider errors with bounded backoff and halts on deterministic exhaustion."""
    monkeypatch.setattr("validators.kernel.daemon.manager.time.sleep", lambda _s: None)
    manager = SessionManager(DaemonStorage(tmp_path / "daemon"))
    session = manager.create_session("claude", "mock-provider", {"allow": ["*"], "deny": []}, str(tmp_path))
    sid = session["session_id"]

    # 1. Transient provider failure (503 / produced no output) retries up to completion
    run_id = "run-autoresume-transient"
    state = manager.supervisor.start_run(run_id, "Test transient resume", tmp_path, sid)
    manager._active_runs[run_id] = state

    calls = 0

    def mock_transient_advance(st):
        nonlocal calls
        calls += 1
        if calls == 1:
            st.phase = Phase.BLOCKED
            st.error = "PROVIDER_NO_OUTPUT: configured provider produced no output for 180s"
            return AdvanceResult.BLOCKED
        st.phase = Phase.COMPLETE
        return AdvanceResult.COMPLETE

    manager.supervisor.advance = mock_transient_advance
    manager._drive_run(run_id, Event(), max_wait_seconds=1.0)
    assert calls == 2
    assert state._auto_resumes_used == 1
    assert state.phase == Phase.COMPLETE

    # 2. Deterministic repair/recovery exhaustion in BLOCKED is TERMINAL and must NOT auto-resume
    run_term = "run-blocked-exhausted"
    st_term = manager.supervisor.start_run(run_term, "Test exhausted block", tmp_path, sid)
    manager._active_runs[run_term] = st_term
    term_calls = 0

    def mock_exhausted_advance(st):
        nonlocal term_calls
        term_calls += 1
        st.phase = Phase.BLOCKED
        st.error = "Architect repair turn failed and repair attempts are exhausted (2/2); operator intervention required"
        return AdvanceResult.BLOCKED

    manager.supervisor.advance = mock_exhausted_advance
    manager._drive_run(run_term, Event(), max_wait_seconds=1.0)
    assert term_calls == 1
    assert st_term._auto_resumes_used == 0
    assert st_term.phase == Phase.BLOCKED


def test_drive_run_halts_on_hard_model_limitation(tmp_path: Path) -> None:
    """Verify that _drive_run DOES halt when an actual hard model limit (daily usage / quota) is encountered."""
    manager = SessionManager(DaemonStorage(tmp_path / "daemon.json"))
    session = manager.create_session("claude", "mock-provider", {"allow": ["*"], "deny": []}, str(tmp_path))
    sid = session["session_id"]

    run_id = "run-hard-limit-test"
    state = manager.supervisor.start_run(run_id, "Test hard limit", tmp_path, sid)
    manager._active_runs[run_id] = state

    calls = 0

    def mock_advance(st):
        nonlocal calls
        calls += 1
        st.phase = Phase.BLOCKED
        st.error = "Provider API error: 429 Insufficient quota or daily usage expired for model"
        return AdvanceResult.BLOCKED

    manager.supervisor.advance = mock_advance
    stop_event = Event()

    manager._drive_run(run_id, stop_event, max_wait_seconds=1.0)

    # Must halt at BLOCKED because daily usage / quota is a hard limit
    assert calls == 1
    assert getattr(state, "_auto_resumes_used", 0) == 0
    assert state.phase == Phase.BLOCKED


def test_drive_run_never_auto_resumes_waiting_for_human_even_on_changed_fingerprint(tmp_path: Path) -> None:
    """P0-A: WAITING_FOR_HUMAN (including recovery exhaustion) must remain terminal until explicit user resume."""
    manager = SessionManager(DaemonStorage(tmp_path / "daemon"))
    session = manager.create_session("claude", "mock-provider", {"allow": ["*"], "deny": []}, str(tmp_path))
    sid = session["session_id"]

    run_id = "run-waiting-human-terminal-test"
    state = manager.supervisor.start_run(run_id, "Test waiting human remains terminal", tmp_path, sid)
    manager._active_runs[run_id] = state

    calls = 0

    def mock_advance(st):
        nonlocal calls
        calls += 1
        (tmp_path / "README.md").write_text(f"edited-{calls}", encoding="utf-8")
        st.phase = Phase.WAITING_FOR_HUMAN
        st.error = "Architect recovery attempts for WO-004 exhausted (10/10); operator intervention required"
        return AdvanceResult.WAITING_FOR_HUMAN

    manager.supervisor.advance = mock_advance
    manager._drive_run(run_id, Event(), max_wait_seconds=1.0)

    assert calls == 1
    assert state.auto_resumes_used == 0
    assert state.phase == Phase.WAITING_FOR_HUMAN
    assert state.last_outcome in ("WAIT_FOR_HUMAN", None)


def test_dispatch_ineligible_pending_orders_halts_without_recovery_cycle(tmp_path: Path) -> None:
    """P0-A: Ineligible pending orders with no live op/dep wait halt at BLOCKED instead of bouncing to recovery."""
    import yaml

    ws = tmp_path / "ws_disp"
    wo_dir = ws / ".sync" / "work-orders" / "ACTIVE"
    wo_dir.mkdir(parents=True, exist_ok=True)
    wo_path = wo_dir / "WO-001.yaml"
    wo_path.write_text(
        yaml.safe_dump(
            {
                "id": "WO-001",
                "type": "FEATURE",
                "title": "Blocked without contract",
                "status": "ACTIVE",
                "priority": "P1",
                "assigned_agents": ["codex"],
                "dependencies": [],
                "deliverable": {"type": "code", "path": "src/a.py", "description": "a"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    mgr = SessionManager(DaemonStorage(tmp_path / "daemon"))
    sess = mgr.create_session("claude", "mock-provider", {"allow": ["*"], "deny": []}, str(ws))
    state = mgr.supervisor.start_run("run-disp-halt", "Goal", ws, sess["session_id"])
    state.phase = Phase.DISPATCHING
    state.worker_wo_ids = ["WO-001"]
    state.blocked_wo_ids = ["WO-001"]

    res = mgr.supervisor.advance(state)
    assert res == AdvanceResult.BLOCKED
    assert state.phase == Phase.BLOCKED
    assert "DISPATCH_NO_EXECUTABLE_WORK" in (state.error or "")
    assert state.recovery_attempts == {}
    assert state.last_dispatch_decision.get("pending") == ["WO-001"]
    assert state.last_outcome == "TERMINAL"

