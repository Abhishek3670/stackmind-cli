"""Tests for autonomous self-healing auto-resumption in SessionManager._drive_run."""

import tempfile
from pathlib import Path
from threading import Event
import pytest

from validators.kernel.daemon.storage import DaemonStorage
from validators.kernel.daemon.manager import SessionManager
from validators.kernel.daemon.supervisor.models import Phase, AdvanceResult


def test_drive_run_auto_resumes_on_recoverable_blocker(tmp_path: Path) -> None:
    """Verify that _drive_run automatically self-heals and auto-resumes on non-quota blockers without waiting for human :resume."""
    manager = SessionManager(DaemonStorage(tmp_path / "daemon.json"))
    session = manager.create_session("claude", "mock-provider", {"allow": ["*"], "deny": []}, str(tmp_path))
    sid = session["session_id"]

    run_id = "run-autoresume-test"
    state = manager.supervisor.start_run(run_id, "Test auto resume", tmp_path, sid)
    manager._active_runs[run_id] = state

    calls = 0

    def mock_advance(st):
        nonlocal calls
        calls += 1
        if calls == 1:
            # First advance: simulate an Architect repair turn failure that would otherwise block
            st.phase = Phase.BLOCKED
            st.error = "Architect repair turn failed [staged stackmind validate failed: work-orders/ACTIVE/WO-003.yaml: amendments.0 — Additional properties are not allowed ('timestamp' was unexpected)] and repair attempts are exhausted (2/2); operator intervention required"
            return AdvanceResult.BLOCKED
        elif calls == 2:
            # Second advance: auto-resumption succeeded and reached EXECUTING
            assert st.phase in (Phase.DISPATCHING, Phase.EXECUTING, Phase.PLANNING)
            st.phase = Phase.COMPLETE
            return AdvanceResult.COMPLETE
        return AdvanceResult.COMPLETE

    manager.supervisor.advance = mock_advance
    stop_event = Event()

    # Drive the run
    manager._drive_run(run_id, stop_event, max_wait_seconds=1.0)

    # Must have auto-resumed and reached COMPLETE without stopping at BLOCKED
    assert calls >= 2
    assert state._auto_resumes_used >= 1
    assert state.phase == Phase.COMPLETE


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


def test_drive_run_auto_resumes_on_waiting_for_human_recovery_exhaustion(tmp_path: Path) -> None:
    """Verify that _drive_run auto-resumes when recovery attempts are exhausted (WAITING_FOR_HUMAN) without manual :resume."""
    manager = SessionManager(DaemonStorage(tmp_path / "daemon.json"))
    session = manager.create_session("claude", "mock-provider", {"allow": ["*"], "deny": []}, str(tmp_path))
    sid = session["session_id"]

    run_id = "run-waiting-human-autoresume-test"
    state = manager.supervisor.start_run(run_id, "Test waiting human autoresume", tmp_path, sid)
    manager._active_runs[run_id] = state

    calls = 0

    def mock_advance(st):
        nonlocal calls
        calls += 1
        if calls == 1:
            # Simulate architect recovery attempts exhausted -> WAITING_FOR_HUMAN
            st.phase = Phase.WAITING_FOR_HUMAN
            st.error = "Architect recovery attempts for WO-004 exhausted (10/10); operator intervention required"
            return AdvanceResult.WAITING_FOR_HUMAN
        elif calls == 2:
            # Second advance: auto-resumption succeeded
            assert st.phase in (Phase.DISPATCHING, Phase.EXECUTING, Phase.PLANNING)
            st.phase = Phase.COMPLETE
            return AdvanceResult.COMPLETE
        return AdvanceResult.COMPLETE

    manager.supervisor.advance = mock_advance
    stop_event = Event()

    manager._drive_run(run_id, stop_event, max_wait_seconds=1.0)

    assert calls >= 2
    assert state._auto_resumes_used >= 1
    assert state.phase == Phase.COMPLETE

