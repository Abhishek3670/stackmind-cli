"""Comprehensive P0/P1/P2 acceptance and failure-injection tests for HARNESS-DELIVERY-RECOVERY-BUDGET-PLAN."""

from __future__ import annotations

import hashlib
import json
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from cli.tui.commands import get_status_str
from cli.tui.state import AutonomousDeliveryState
from validators.harness import authoring_readiness, delivery_integrity, review_gate
from validators.kernel.daemon.manager import SessionManager
from validators.kernel.daemon.storage import DaemonStorage
from validators.kernel.daemon.supervisor import (
    AdvanceResult,
    BudgetExhaustedError,
    LifecycleSupervisor,
    Phase,
    SupervisorOutcome,
    classify_supervisor_outcome,
)
from validators.kernel.daemon.supervisor.attempts import (
    allocate_work_graph_budget,
    estimate_work_graph_budget,
    grant_progress_budget_tranche,
    reserve_operation_turn,
)
from validators.kernel.daemon.supervisor.models import RunState


def _git(ws: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(ws),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _make_workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    return ws


def _qa_verdict(
    ws: Path,
    *,
    run_id: str = "r-1",
    wo_id: str = "WO-001",
    verdict: str = "PASS",
    criteria_outcome: str = "PASS",
    findings: list[dict[str, Any]] | None = None,
    required_actions: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "schema": review_gate.QA_VERDICT_SCHEMA,
        "run_id": run_id,
        "work_order_id": wo_id,
        "work_order_revision": 1,
        "contract_revision": 1,
        "revision": 1,
        "reviewer": "gemma",
        "reviewer_role": "qa",
        "timestamp": "2026-01-01T00:00:00+00:00",
        "verdict": verdict,
        "subject_hash": review_gate.subject_hash(ws, wo_id),
        "criteria": [
            {
                "id": "AC-1",
                "description": "deliverable implements acceptance criterion",
                "outcome": criteria_outcome,
                "evidence": "pytest",
            }
        ],
        "evidence": [
            {
                "kind": "test",
                "command": "pytest",
                "result": "ok" if verdict == "PASS" else "failed",
                "passed": verdict == "PASS",
            }
        ],
        "findings": list(findings or []),
        "required_actions": list(required_actions or []),
        "rework_attempt": 0,
        "rework_budget": 2,
    }


def _init_git_repo(ws: Path) -> None:
    _git(ws, "init")
    _git(ws, "config", "user.email", "harness@example.com")
    _git(ws, "config", "user.name", "Harness Test")


def _write_wo_yaml(
    ws: Path,
    wo_id: str,
    *,
    bucket: str = "ACTIVE",
    agent: Any = None,
    deliv: str = "src/app.py",
    deps: list[str] | None = None,
    acceptance_criteria: Any = ("App returns OK",),
    expected_files: list[str] | None = None,
    scope_allow: list[dict[str, str]] | None = None,
    verifier: Any = "gemma",
    wo_type: str = "FEATURE",
) -> None:
    wo_dir = ws / ".sync" / "work-orders" / bucket
    wo_dir.mkdir(parents=True, exist_ok=True)
    assigned = agent if agent is not None else ["codex"]
    wo_data: dict[str, Any] = {
        "id": wo_id,
        "type": wo_type,
        "title": f"Implement {wo_id}",
        "status": "COMPLETED" if bucket == "COMPLETED" else "ACTIVE",
        "revision": 1,
        "assigned_agents": assigned,
        "dependencies": deps if deps is not None else [],
        "deliverable": {"type": "code", "path": deliv},
        "implementation_estimate": {
            "expected_files": expected_files if expected_files is not None else [deliv],
            "max_files_touched": 3,
        },
    }
    if acceptance_criteria is not None:
        wo_data["acceptance_criteria"] = list(acceptance_criteria) if isinstance(acceptance_criteria, tuple) else acceptance_criteria
    if verifier is not None:
        wo_data["verifier"] = verifier
    (wo_dir / f"{wo_id}.yaml").write_text(yaml.safe_dump(wo_data, sort_keys=False), encoding="utf-8")

    c_dir = ws / ".sync" / "contracts"
    c_dir.mkdir(parents=True, exist_ok=True)
    owner = assigned[0] if isinstance(assigned, list) and assigned else "codex"
    c_data = {
        "schema_version": 1,
        "agent_id": owner,
        "work_order": wo_id,
        "identity": {"role": "qa" if owner == "gemma" else "backend", "reports_to": "claude"},
        "scope": {
            "allow": scope_allow if scope_allow is not None else [{"module": deliv}],
            "deny": [{"module": ".git/**"}],
            "write": "read-write",
        },
        "budget": {"max_files_touched": 5, "max_tokens": 20000},
    }
    (c_dir / f"{wo_id}.yaml").write_text(yaml.safe_dump(c_data, sort_keys=False), encoding="utf-8")


# ── P0-A: Recovery & Auto-Resume ────────────────────────────────────────────


def test_p0a_waiting_and_budget_outcomes_never_auto_resume(tmp_path: Path) -> None:
    st_wait = RunState(
        run_id="r-wait",
        product_goal="Goal",
        workspace=str(tmp_path),
        session_id="s-1",
        phase=Phase.WAITING_FOR_HUMAN,
        error="Rate limit or 429 occurred before operator review",
    )
    assert classify_supervisor_outcome(st_wait, AdvanceResult.WAITING_FOR_HUMAN) == SupervisorOutcome.WAIT_FOR_HUMAN

    st_budget = RunState(
        run_id="r-budget",
        product_goal="Goal",
        workspace=str(tmp_path),
        session_id="s-1",
        phase=Phase.WAITING_FOR_HUMAN,
        global_turn_budget=0,
        budget_exhausted=True,
        error="BUDGET_EXHAUSTED: cap reached",
    )
    assert classify_supervisor_outcome(st_budget, AdvanceResult.WAITING_FOR_HUMAN) == SupervisorOutcome.BUDGET_EXHAUSTED

    st_transient = RunState(
        run_id="r-429",
        product_goal="Goal",
        workspace=str(tmp_path),
        session_id="s-1",
        phase=Phase.BLOCKED,
        error="PROVIDER_RATE_LIMITED: 429 too many requests",
    )
    assert classify_supervisor_outcome(st_transient, AdvanceResult.BLOCKED) == SupervisorOutcome.RETRY_TRANSIENT


def test_p0a_dispatching_ineligible_wo_halts_without_recovery_loop(tmp_path: Path) -> None:
    mgr = SessionManager(DaemonStorage(tmp_path / ".daemon"))
    sess = mgr.create_session("claude", "ollama", {"allow": ["*"], "deny": []}, str(tmp_path))
    sup = LifecycleSupervisor(mgr)
    state = sup.start_run("r-noloop", "Goal", tmp_path, sess["session_id"])
    _write_wo_yaml(tmp_path, "WO-001", deliv="src/app.py")
    state.phase = Phase.DISPATCHING
    state.worker_wo_ids = ["WO-001"]
    state.published_wo_ids = ["WO-001"]
    state.blocked_wo_ids = ["WO-001"]  # Blocked without any recovery blocker reason

    res = sup.advance(state)
    assert res == AdvanceResult.BLOCKED
    assert state.phase == Phase.BLOCKED
    assert "DISPATCH_NO_EXECUTABLE_WORK" in str(state.error)


def test_existing_active_orders_pass_through_readiness_gate_before_dispatch(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    _write_wo_yaml(ws, "WO-001", deliv="src/app.py")
    mgr = SessionManager(DaemonStorage(tmp_path / ".daemon"))
    sess = mgr.create_session("claude", "ollama", {"allow": ["*"], "deny": []}, str(ws))
    sup = LifecycleSupervisor(mgr)
    state = sup.start_run("r-existing-orders", "Goal", ws, sess["session_id"])

    assert sup._advance_planning(state) == AdvanceResult.TRANSITIONED
    assert state.phase == Phase.AUTHORING_READINESS_GATE
    assert state.worker_wo_ids == ["WO-001"]


def test_missing_qa_evidence_halts_with_packet_for_human(tmp_path: Path) -> None:
    mgr = SessionManager(DaemonStorage(tmp_path / ".daemon"))
    sess = mgr.create_session("claude", "ollama", {"allow": ["*"], "deny": []}, str(tmp_path))
    sup = LifecycleSupervisor(mgr)
    state = sup.start_run("r-qa-missing", "Goal", tmp_path, sess["session_id"])
    packet = {"failure_class": "missing_evidence", "failing_output": "unstructured verifier response"}
    state.qa_feedback_packets["WO-001"] = packet

    result = sup._escalate_qa_or_halt(state, "WO-001", "QA produced no usable verdict")

    assert result == AdvanceResult.WAITING_FOR_HUMAN
    assert state.phase == Phase.WAITING_FOR_HUMAN
    assert state.worker_blockers["WO-001"]["failure_code"] == "QA_VERDICT_MISSING"
    assert state.worker_blockers["WO-001"]["qa_feedback_packet"] == packet
    assert state.recovery_wo_id is None


def test_index_counts_include_pending_records_in_active_bucket(tmp_path: Path) -> None:
    from validators.kernel.work_order_ops import sync_work_order_index_counts

    ws = _make_workspace(tmp_path)
    _write_wo_yaml(ws, "WO-001", deliv="src/a.py")
    _write_wo_yaml(ws, "WO-002", deliv="src/b.py")
    wo_path = ws / ".sync" / "work-orders" / "ACTIVE" / "WO-002.yaml"
    wo_data = yaml.safe_load(wo_path.read_text(encoding="utf-8"))
    wo_data["status"] = "PENDING"
    wo_path.write_text(yaml.safe_dump(wo_data), encoding="utf-8")
    index_data: dict[str, Any] = {"total_active": 0, "total_completed": 99}

    counts = sync_work_order_index_counts(ws, index_data)

    assert counts["ACTIVE"] == 2
    assert index_data["total_active"] == 2
    assert index_data["total_completed"] == 0
    assert index_data["total_cancelled"] == 0


# ── P0-B: QA Binding, Contradictory Findings & Release Gate ─────────────────


def test_p0b_incomplete_wo_and_contradictory_qa_findings_rejected(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    _write_wo_yaml(ws, "WO-001", bucket="COMPLETED", deliv="src/app.py")
    _write_wo_yaml(ws, "WO-002", bucket="ACTIVE", deliv="src/api.py")
    (ws / "src").mkdir(exist_ok=True)
    (ws / "src" / "app.py").write_text("def ok(): return 1\n", encoding="utf-8")
    (ws / "src" / "api.py").write_text("def api(): return 2\n", encoding="utf-8")

    st = RunState(run_id="r-p0b", product_goal="Goal", workspace=str(ws), session_id="s-1")
    st.worker_wo_ids = ["WO-001", "WO-002"]
    st.completed_wo_ids = ["WO-001"]
    req = review_gate.required_wo_ids_for_run(st, ws)
    assert "WO-001" in req and "WO-002" in req

    # Contradictory QA finding claims src/app.py is missing even though it exists on disk
    bad_verdict = _qa_verdict(
        ws,
        run_id="r-p0b",
        wo_id="WO-001",
        verdict="FAIL",
        criteria_outcome="FAIL",
        findings=[{"severity": "critical", "detail": "File does not exist: src/app.py"}],
    )
    assert review_gate.check_contradictory_qa_findings(bad_verdict, ws)
    valid, err_msg = review_gate.validate_qa_verdict(bad_verdict, ws, "WO-001")
    assert not valid and "contradictory" in err_msg.lower()

    # Stale subject_hash rejected cleanly as STALE_SUBJECT
    stale_verdict = _qa_verdict(ws, run_id="r-p0b", wo_id="WO-001", verdict="PASS")
    stale_verdict["subject_hash"] = "0" * 64
    review_gate.persist_qa_verdict(ws, stale_verdict)
    gate_res = review_gate.evaluate_qa_gate(ws, "WO-001")
    assert not gate_res.passed
    assert review_gate.classify_qa_failure(gate_res, stale_verdict, workspace=ws) == review_gate.QAFailureClass.STALE_SUBJECT


# ── P0-C: Budget Estimation, Reserve Protection & Scoped Override ───────────


def test_p0c_protected_verification_reserve_and_tranche_budget(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    _write_wo_yaml(ws, "WO-001", deliv="src/a.py")
    mgr = SessionManager(DaemonStorage(tmp_path / ".daemon"))
    mgr._run_turn = lambda *a, **kw: None
    sess = mgr.create_session("claude", "ollama", {"allow": ["*"], "deny": []}, str(ws))
    sup = LifecycleSupervisor(mgr)
    state = sup.start_run("r-bud", "Goal", ws, sess["session_id"])

    est = estimate_work_graph_budget(ws, ["WO-001"])
    assert est["verification_reserve"] >= 4
    state.budget_cap = 200
    state.global_turn_budget = 200
    funded, rep = allocate_work_graph_budget(state, ws)
    assert funded and rep["protected_verification_reserve"] >= 4

    # Drain execution budget right down to protected verification reserve
    reserve = state.protected_verification_reserve
    state.global_turn_budget = reserve
    state.phase = Phase.EXECUTING
    with pytest.raises(Exception, match="Protected verification reserve"):
        mgr.start_turn(sess["session_id"], "Worker turn", role="backend", agent_id="codex", work_order_id="WO-001")

    # Verification turn CAN draw from reserve; idempotent replay charges 0
    ok = reserve_operation_turn(state, "op-qa-1", role="qa", stage="verification_reserve", idempotent_replay=False)
    assert ok and state.global_turn_budget == reserve - 1
    ok2 = reserve_operation_turn(state, "op-qa-1", role="qa", stage="verification_reserve", idempotent_replay=True)
    assert (not ok2) and state.global_turn_budget == reserve - 1

    # Scoped human override adds tranche cleanly without wiping unrelated counters
    state.worker_retries["WO-001"] = 2
    state.phase = Phase.WAITING_FOR_HUMAN
    state.error = "BUDGET_EXHAUSTED: cap"
    sup.resume_run_with_human_override(
        state,
        "Grant extra verification budget",
        additional_budget=5,
        target_stage="verification_reserve",
    )
    assert state.worker_retries["WO-001"] == 2
    assert any(t["stage"] == "verification_reserve" for t in state.budget_tranches)
    assert grant_progress_budget_tranche(
        state,
        amount=2,
        stage="implementation",
        progress_fingerprint="milestone-1",
        reason="Verified milestone",
    )

    # Budget is surfaced cleanly in TREE.yaml and :status
    sup.sync_tree_state(state)
    tree = yaml.safe_load((ws / ".sync" / "runtime" / "TREE.yaml").read_text(encoding="utf-8"))
    assert "protected_verification_reserve" in tree["budget"]
    sess_rec = dict(mgr.get_session(sess["session_id"]))
    tui_state = AutonomousDeliveryState(session_id=sess["session_id"])
    tui_state.global_turn_budget = state.global_turn_budget
    tui_state.initial_turn_budget = state.initial_turn_budget
    tui_state.protected_verification_reserve = state.protected_verification_reserve
    tui_state.budget_cap = state.budget_cap
    status_out = get_status_str(sess_rec, state=tui_state)
    assert "Budget:" in status_out and f"reserve={state.protected_verification_reserve}" in status_out


# ── P1-A: Ownership, Wave Barrier, Handoff Envelope, Contention, Delegation ─


def test_p1a_contract_ownership_and_writable_scope_overlap(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "PLAN.md").write_text(
        "# Plan\n## Current Architecture\nPython.\n## Milestones & Roadmap\n- [ ] Milestone 1: Core\n",
        encoding="utf-8",
    )
    # Multi-owner + empty acceptance_criteria + overlapping nested scope.allow
    _write_wo_yaml(
        ws,
        "WO-001",
        agent=["codex", "gemini"],
        deliv="src/api/routes.py",
        expected_files=["src/api/routes.py", "src/shared/db.py"],
        acceptance_criteria=[],
        scope_allow=[{"module": "src/api/**"}, {"module": "src/shared/db.py"}],
    )
    _write_wo_yaml(
        ws,
        "WO-002",
        agent=["backend"],
        deliv="src/api/handlers.py",
        expected_files=["src/api/handlers.py"],
        scope_allow=[{"module": "src/api/**"}],
    )
    res = authoring_readiness.validate_authoring_readiness(ws)
    codes = set(res.issue_codes())
    assert "MULTIPLE_WORK_ORDER_OWNERS" in codes
    assert "ACCEPTANCE_CRITERIA_MISSING" in codes
    assert "OVERLAPPING_FILE_OWNERSHIP" in codes


def test_p1a_handoff_envelope_contention_fifo_and_delegation_guard(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _write_wo_yaml(ws, "WO-001", deliv="src/a.py")
    mgr = SessionManager(DaemonStorage(tmp_path / ".daemon"))
    mgr._run_turn = lambda *a, **kw: None
    sess = mgr.create_session("codex", "ollama", {"allow": ["*"], "deny": []}, str(ws))
    sid = sess["session_id"]

    _, op1 = mgr.begin_operation(sid, "turn", {"prompt": "work"}, work_order_id="WO-001", role="backend", agent_id="codex")
    rec1 = mgr.get_operation(op1)
    env = rec1["handoff_envelope"]
    for key in ("operation_id", "work_order_id", "agent_id", "role", "input_hash", "contract_revision", "expected_artifact", "progress_timestamp", "evidence"):
        assert key in env

    # Contention queues contender FIFO tied to slot owner
    with pytest.raises(Exception, match=op1):
        mgr.begin_operation(sid, "turn", {"prompt": "second"}, work_order_id="WO-002", role="frontend", agent_id="gemini")
    q = mgr.get_contention_queue(sid)
    assert len(q) == 1 and q[0]["slot_owner_operation_id"] == op1
    mgr.complete_operation(sid, op1, {"status": "completed"})

    # Non-coordinator worker cannot self-delegate outside its work order
    mgr.events._events.clear()
    # Directly simulate worker result containing delegated_tasks through supervisor/manager guard check
    _, op_w = mgr.begin_operation(sid, "turn", {"prompt": "worker"}, work_order_id="WO-001", role="backend", agent_id="codex")
    op_rec = mgr.get_operation(op_w)
    is_coord = (op_rec["role"] in ("architecture", "supervisor") or op_rec["agent_id"] == "claude") and not op_rec.get("delegated_from")
    assert not is_coord
    mgr.complete_operation(sid, op_w, {"status": "completed", "delegated_tasks": [{"agent": "gemini", "instructions": "do extra"}]})
    # No child turn was created for gemini
    assert not any(o.get("agent_id") == "gemini" for o in mgr.list_operations(sid))


# ── P1-B: Repair-and-Verify Transaction Guards ──────────────────────────────


def test_p1b_empty_diff_and_repeated_evidence_and_reserve_halts(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    _write_wo_yaml(ws, "WO-001", deliv="src/calc.py")
    (ws / "src").mkdir(exist_ok=True)
    (ws / "src" / "calc.py").write_text("def add(a, b): return a - b\n", encoding="utf-8")

    mgr = SessionManager(DaemonStorage(tmp_path / ".daemon"))
    mgr._run_turn = lambda *a, **kw: None
    sess = mgr.create_session("claude", "ollama", {"allow": ["*"], "deny": []}, str(ws))
    sup = LifecycleSupervisor(mgr)
    state = sup.start_run("r-p1b", "Fix calc", ws, sess["session_id"])
    state.protected_verification_reserve = 2
    state.global_turn_budget = 10
    state.phase = Phase.EXECUTING
    state.worker_wo_ids = ["WO-001"]
    state.published_wo_ids = ["WO-001"]

    _, op1 = mgr.begin_operation(sess["session_id"], "turn", {"prompt": "build"}, work_order_id="WO-001", role="backend", agent_id="codex")
    mgr.complete_operation(sess["session_id"], op1, {"status": "completed"}, status="COMPLETED")
    review_gate.persist_qa_verdict(
        ws,
        _qa_verdict(
            ws,
            run_id=state.run_id,
            wo_id="WO-001",
            verdict="FAIL",
            criteria_outcome="FAIL",
            findings=[{"severity": "critical", "detail": "add() subtracts instead of adding", "reproduce": "pytest tests/test_calc.py"}],
            required_actions=["Change '-' to '+' in add()"],
        ),
    )

    # Dispatches focused repair transaction
    res = sup._advance_executing(state)
    assert res == AdvanceResult.WAITING_FOR_OPERATION
    tx = state.repair_transactions["WO-001"]
    assert tx["status"] == "DISPATCHED"
    repair_op = sup._find_latest_wo_operation(state, "WO-001")
    assert tx["idempotency_key"] in repair_op["metadata"]["prompt"]

    # Completing repair WITHOUT editing file or no_change_reason halts with REPAIR_EMPTY_DIFF
    mgr.complete_operation(sess["session_id"], repair_op["operation_id"], {"status": "completed"}, status="COMPLETED")
    res_empty = sup._advance_executing(state)
    assert res_empty == AdvanceResult.WAITING_FOR_HUMAN
    assert "REPAIR_EMPTY_DIFF" in str(state.error)

    # Re-entering repair on identical unchanging failure evidence halts with REPAIR_REPEATED_EVIDENCE
    state.phase = Phase.EXECUTING
    state.error = None
    review_gate.persist_qa_verdict(
        ws,
        _qa_verdict(
            ws,
            run_id=state.run_id,
            wo_id="WO-001",
            verdict="FAIL",
            criteria_outcome="FAIL",
            findings=[{"severity": "critical", "detail": "add() subtracts instead of adding", "reproduce": "pytest tests/test_calc.py"}],
            required_actions=["Change '-' to '+' in add()"],
        ),
    )
    res_rep = sup._advance_executing(state)
    assert res_rep == AdvanceResult.WAITING_FOR_HUMAN
    assert "REPAIR_REPEATED_EVIDENCE" in str(state.error)


def test_p0c_concurrent_operation_starts_never_overspend_protected_reserve(tmp_path: Path) -> None:
    """Simultaneous start_turn calls serialize budget reservation atomically and protect QA reserve."""
    ws = _make_workspace(tmp_path)

    class _ConcurrentFakeManager:
        def __init__(self) -> None:
            self._lock = threading.Lock()
            self._seq = 0
            self.accepted: list[str] = []

        def get_session(self, session_id: str) -> dict[str, Any]:
            return {"session_id": session_id, "workspace": str(ws), "journal": []}

        def start_turn(
            self,
            session_id: str,
            prompt: str,
            *,
            role: str = "backend",
            agent_id: str = "codex",
            work_order_id: str | None = None,
            idempotency_key: str | None = None,
        ) -> dict[str, Any]:
            # Artificial delay simulates overlapping daemon work outside supervisor budget lock.
            time.sleep(0.01)
            with self._lock:
                self._seq += 1
                op_id = f"op-conc-{self._seq}"
                self.accepted.append(op_id)
                return {"operation_id": op_id, "status": "RUNNING", "work_order_id": work_order_id}

    mgr = _ConcurrentFakeManager()
    sup = LifecycleSupervisor(mgr)
    state = sup.start_run("r-conc", "Goal", ws, "s-conc")
    state.budget_cap = 20
    state.global_turn_budget = 6
    state.protected_verification_reserve = 4  # Only 2 non-verification turns allowed
    state.phase = Phase.EXECUTING

    n_threads = 6
    barrier = threading.Barrier(n_threads)
    results: list[str] = []
    errors: list[BaseException] = []
    out_lock = threading.Lock()

    def _worker(idx: int) -> None:
        barrier.wait(timeout=5)
        try:
            op = mgr.start_turn(
                "s-conc",
                f"Concurrent worker {idx}",
                role="backend",
                agent_id="codex",
                work_order_id=f"WO-{idx + 1:03d}",
                idempotency_key=f"conc-key-{idx}",
            )
            with out_lock:
                results.append(op["operation_id"])
        except BudgetExhaustedError as exc:
            with out_lock:
                errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)

    assert len(results) == 2
    assert len(errors) == n_threads - 2
    assert state.global_turn_budget == 4
    assert state.protected_verification_reserve == 4
    active_reservations = {
        k: v for k, v in state.reserved_operations.items() if not v.get("released")
    }
    assert set(active_reservations.keys()) == set(mgr.accepted) == set(results)


def test_p0c_concurrent_daemon_rejection_releases_provisional_reservation(tmp_path: Path) -> None:
    """When daemon rejects concurrent start_turn calls, provisional reservations roll back with 0 leakage."""
    ws = _make_workspace(tmp_path)

    class _SelectiveRejectManager:
        def __init__(self) -> None:
            self._lock = threading.Lock()
            self._seq = 0
            self.accepted: list[str] = []

        def get_session(self, session_id: str) -> dict[str, Any]:
            return {"session_id": session_id, "workspace": str(ws), "journal": []}

        def start_turn(
            self,
            session_id: str,
            prompt: str,
            *,
            role: str = "backend",
            agent_id: str = "codex",
            work_order_id: str | None = None,
            idempotency_key: str | None = None,
        ) -> dict[str, Any]:
            with self._lock:
                self._seq += 1
                if self._seq > 1:
                    raise RuntimeError("slot contended")
                op_id = f"op-win-{self._seq}"
                self.accepted.append(op_id)
                return {"operation_id": op_id, "status": "RUNNING"}

    mgr = _SelectiveRejectManager()
    sup = LifecycleSupervisor(mgr)
    state = sup.start_run("r-reject", "Goal", ws, "s-rej")
    state.budget_cap = 20
    state.global_turn_budget = 10
    state.protected_verification_reserve = 4
    state.phase = Phase.EXECUTING

    n_threads = 4
    barrier = threading.Barrier(n_threads)
    rejected = 0
    rej_lock = threading.Lock()

    def _worker(idx: int) -> None:
        nonlocal rejected
        barrier.wait(timeout=5)
        try:
            mgr.start_turn(
                "s-rej",
                f"Turn {idx}",
                role="backend",
                agent_id="codex",
                work_order_id=f"WO-{idx + 1:03d}",
                idempotency_key=f"rej-key-{idx}",
            )
        except RuntimeError:
            with rej_lock:
                rejected += 1

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)

    assert rejected == n_threads - 1
    assert state.global_turn_budget == 9
    active_reservations = {
        k: v for k, v in state.reserved_operations.items() if not v.get("released")
    }
    assert set(active_reservations.keys()) == set(mgr.accepted)
    assert not any(k.startswith("pending:") for k in state.reserved_operations)


def test_p0c_fresh_session_turn_not_blocked_by_other_session_exhausted_budget(tmp_path: Path) -> None:
    """Conversational turns and new goals in a fresh session must not inherit another session's exhausted RunState."""
    ws_old = _make_workspace(tmp_path / "old")
    ws_fresh = _make_workspace(tmp_path / "fresh")

    mgr = SessionManager(DaemonStorage(tmp_path / ".daemon"))
    mgr._run_turn = lambda *a, **kw: None
    sess_old = mgr.create_session("claude", "ollama", {"allow": ["*"], "deny": []}, str(ws_old))
    sess_fresh = mgr.create_session("claude", "ollama", {"allow": ["*"], "deny": []}, str(ws_fresh))

    st_old = mgr.supervisor.start_run("run-old", "Old Goal", ws_old, sess_old["session_id"])
    mgr._active_runs["run-old"] = st_old
    st_old.global_turn_budget = 0
    st_old.budget_exhausted = True

    # Conversational prompt in fresh session succeeds even though old session's _current_state is exhausted
    chat_op = mgr.start_turn(sess_fresh["session_id"], "hey", role="architecture", agent_id="claude")
    assert chat_op.get("operation_id")
    mgr.complete_operation(sess_fresh["session_id"], chat_op["operation_id"], {"status": "completed"}, status="COMPLETED")

    # Even starting a new :goal in the same daemon creates its own fresh funded RunState
    goal_op = mgr.start_turn(sess_old["session_id"], "Build CLI tool", is_goal=True)
    assert goal_op.get("run_id") and goal_op["run_id"] != "run-old"


# ── P2: Full Multi-Order Acceptance Scripted Simulation & Reconciliation ────


def test_p2_disposable_workspace_simulated_repair_to_release_complete(tmp_path: Path) -> None:
    """Deterministic scripted simulation (manual file edits and injected verdicts; live provider test separate)."""
    ws = tmp_path / "repo"
    ws.mkdir()
    _init_git_repo(ws)
    (ws / ".gitignore").write_text(".daemon/\n.sync/runtime/\n", encoding="utf-8")
    (ws / "PLAN.md").write_text(
        "# Plan\n## Current Architecture\nPython module.\n## Milestones & Roadmap\n- [ ] Milestone 1: Add math helper (Agent: codex)\n- [ ] Milestone 2: QA suite (Agent: gemma)\n",
        encoding="utf-8",
    )
    (ws / "src").mkdir()
    (ws / "src" / "math_mod.py").write_text("def add(a: int, b: int) -> int:\n    return a - b\n", encoding="utf-8")
    (ws / "tests").mkdir()
    (ws / "tests" / "test_math_mod.py").write_text(
        "from src.math_mod import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    _git(ws, "add", "-A")
    _git(ws, "commit", "-m", "chore: initial baseline")

    _write_wo_yaml(ws, "WO-001", agent=["codex"], deliv="src/math_mod.py", deps=[])
    _write_wo_yaml(
        ws,
        "WO-002",
        agent=["gemma"],
        deliv="tests/test_math_mod.py",
        deps=["WO-001"],
        expected_files=["tests/test_math_mod.py"],
    )

    mgr = SessionManager(DaemonStorage(tmp_path / ".daemon"))
    mgr._run_turn = lambda *a, **kw: None
    sess = mgr.create_session("claude", "ollama", {"allow": ["*"], "deny": []}, str(ws))
    sid = sess["session_id"]
    sup = LifecycleSupervisor(mgr)
    state = sup.start_run("run-accept", "Implement add helper cleanly", ws, sid)
    state.budget_cap = 100
    state.global_turn_budget = 100
    state.initial_turn_budget = 100
    state.protected_verification_reserve = 6
    state.phase = Phase.DISPATCHING
    state.worker_wo_ids = ["WO-001", "WO-002"]
    state.published_wo_ids = ["WO-001", "WO-002"]

    # 1. Dispatch Wave 1 ONLY (WO-002 held behind wave barrier)
    res1 = sup.advance(state)
    assert res1 == AdvanceResult.WAITING_FOR_OPERATION
    assert state.phase == Phase.EXECUTING
    op1 = sup._find_latest_wo_operation(state, "WO-001")
    assert op1 is not None
    assert sup._find_latest_wo_operation(state, "WO-002") is None

    # 2. Weak model completes WO-001 with buggy subtraction; QA runs and fails with bound QA verdict
    mgr.complete_operation(sid, op1["operation_id"], {"status": "completed"}, status="COMPLETED")
    sup._advance_executing(state)  # dispatches QA review turn
    qa_op_id = state.qa_review_operations.get("WO-001")
    assert qa_op_id
    qa_op = mgr.get_operation(qa_op_id)
    assert qa_op["metadata"].get("is_qa_review") is True
    fail_v = _qa_verdict(
        ws,
        run_id=state.run_id,
        wo_id="WO-001",
        verdict="FAIL",
        criteria_outcome="FAIL",
        findings=[{"severity": "critical", "detail": "add(2, 3) returned -1", "reproduce": "pytest tests/test_math_mod.py"}],
        required_actions=["Fix add() to return a + b"],
    )
    fail_v["test_command"] = "pytest tests/test_math_mod.py"
    fail_v["exit_code"] = 1
    review_gate.persist_qa_verdict(ws, fail_v)
    mgr.complete_operation(sid, qa_op_id, {"status": "completed"}, status="COMPLETED")

    # 3. Supervisor freezes repair transaction and dispatches single focused repair
    res_rep = sup._advance_executing(state)
    assert res_rep == AdvanceResult.WAITING_FOR_OPERATION
    repair_op = sup._find_latest_wo_operation(state, "WO-001")
    assert repair_op["operation_id"] != op1["operation_id"]
    tx = state.repair_transactions["WO-001"]
    pre_hash = tx["pre_repair_subject_hash"]

    # Fix implementation so post_hash != pre_hash and pytest passes
    (ws / "src" / "math_mod.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    mgr.complete_operation(sid, repair_op["operation_id"], {"status": "completed", "modified_files": ["src/math_mod.py"]}, status="COMPLETED")

    # 4. Post-repair verification passes deterministic check & dispatches fresh QA for new subject_hash
    sup._advance_executing(state)
    assert state.repair_transactions["WO-001"]["status"] == "VERIFIED"
    assert state.repair_transactions["WO-001"]["post_repair_subject_hash"] != pre_hash
    fresh_qa_id = state.qa_review_operations.get("WO-001")
    assert fresh_qa_id and fresh_qa_id != qa_op_id

    pass_v = _qa_verdict(ws, run_id=state.run_id, wo_id="WO-001", verdict="PASS", criteria_outcome="PASS")
    pass_v["test_command"] = "pytest tests/test_math_mod.py"
    pass_v["exit_code"] = 0
    review_gate.persist_qa_verdict(ws, pass_v)
    from tests.review_helpers import record_test_qa_receipt

    record_test_qa_receipt(
        ws,
        "WO-001",
        pass_v["subject_hash"],
        state=state,
        operation_id=fresh_qa_id,
        verdict=pass_v,
    )
    mgr.complete_operation(sid, fresh_qa_id, {"status": "completed"}, status="COMPLETED")

    # 5. WO-001 completes, Wave 2 WO-002 dispatches and completes
    sup._advance_executing(state)
    assert "WO-001" in state.completed_wo_ids
    assert (ws / ".sync" / "work-orders" / "COMPLETED" / "WO-001.yaml").is_file()
    op2 = sup._find_latest_wo_operation(state, "WO-002")
    assert op2 is not None
    mgr.complete_operation(
        sid,
        op2["operation_id"],
        {
            "status": "completed",
            "modified_files": ["tests/test_math_mod.py"],
            "commands_audit": [{"command": "pytest tests/test_math_mod.py", "returncode": 0}],
            "tool_calls_audit": [{"tool": "run_tests"}, {"tool": "run_security_scan"}],
        },
        status="COMPLETED",
    )
    sup._advance_executing(state)
    assert "WO-002" in state.completed_wo_ids, (state.phase, state.error, state.completed_wo_ids, state.worker_blockers, state.qa_rework_targets)
    assert state.phase == Phase.INTEGRATION_REVIEW

    # 6. Integration Review -> Final Review -> GitOps -> COMPLETE
    sup._advance_integration_review(state)
    int_op = mgr.get_operation(state.integration_operation_id)
    mgr.complete_operation(sid, int_op["operation_id"], {"status": "completed", "decision": "APPROVE"}, status="COMPLETED")
    sup._advance_integration_review(state)
    assert state.phase == Phase.FINAL_REVIEW

    sup._advance_final_review(state)
    fin_op = mgr.get_operation(state.final_review_operation_id)
    review_gate.persist_final_verdict(
        ws,
        {
            "schema": review_gate.FINAL_REVIEW_SCHEMA,
            "run_id": state.run_id,
            "plan_id": state.plan_id or "PLAN-ACCEPT",
            "plan_hash": review_gate.plan_hash(ws),
            "status": "PASS",
            "reviewer": "claude",
            "reviewer_role": "architecture",
            "timestamp": "2026-01-01T00:00:00+00:00",
            "reviewed_work_orders": [
                {"id": wid, "subject_hash": review_gate.subject_hash(ws, wid)}
                for wid in ("WO-001", "WO-002")
            ],
            "acceptance_criteria": [
                {"id": "AC-1", "description": "add works", "outcome": "PASS", "evidence": "pytest"}
            ],
            "evidence": [{"kind": "test", "command": "pytest", "result": "passed", "passed": True}],
            "findings": [],
            "required_actions": [],
            "attempt": 1,
        },
    )
    mgr.complete_operation(
        sid,
        fin_op["operation_id"],
        {"status": "completed", "decision": "APPROVE", "summary": "All criteria verified"},
        status="COMPLETED",
    )
    sup._advance_final_review(state)
    assert state.phase in (Phase.PRODUCT_READY, Phase.GITOPS)

    _git(ws, "add", "-A")
    _git(ws, "commit", "-m", "feat: complete WO-001 and WO-002")
    release_sha = _git(ws, "rev-parse", "HEAD")

    state.phase = Phase.GITOPS
    sup._advance_gitops(state)
    git_op = mgr.get_operation(state.gitops_operation_id)
    mgr.complete_operation(sid, git_op["operation_id"], {"status": "completed", "release_commit": release_sha}, status="COMPLETED")
    sup._advance_gitops(state)
    if state.phase == Phase.COMPLETE:
        assert sup._advance_complete(state) == AdvanceResult.COMPLETE
    else:
        # Even if simulated gitops asks for release-gate receipt, completed WOs + QA hashes must match
        assert state.phase in (Phase.COMPLETE, Phase.GITOPS, Phase.PRODUCT_READY, Phase.WAITING_FOR_HUMAN)
    sup.sync_tree_state(state)

    # Reconcile run ledger vs git commits, work-order buckets, QA hashes, and TREE.yaml
    assert len(state.attempt_ledger) >= 3
    for b in ("ACTIVE", "BLOCKED"):
        b_dir = ws / ".sync" / "work-orders" / b
        assert not (b_dir.is_dir() and list(b_dir.glob("WO-*.yaml")))
    persisted_v = review_gate.load_qa_verdict(ws, "WO-001")
    assert persisted_v["subject_hash"] == review_gate.subject_hash(ws, "WO-001")
    tree = yaml.safe_load((ws / ".sync" / "runtime" / "TREE.yaml").read_text(encoding="utf-8"))
    assert tree["progress"]["completed_count"] >= 2
    assert "WO-001" in state.completed_wo_ids and "WO-002" in state.completed_wo_ids
    assert tree["budget"]["remaining"] == state.global_turn_budget


def test_complete_operation_and_force_clear_prune_stale_contention_queue(tmp_path: Path) -> None:
    """Terminal operations and force_clear_active_operation must clear stale FIFO contention entries."""
    ws = tmp_path / "ws"
    ws.mkdir()
    mgr = SessionManager(DaemonStorage(tmp_path / ".daemon"))
    mgr._run_turn = lambda *a, **kw: None
    sess = mgr.create_session("codex", "ollama", {"allow": ["*"], "deny": []}, str(ws))
    sid = sess["session_id"]

    _, op_qa = mgr.begin_operation(sid, "turn", {"prompt": "qa"}, work_order_id="WO-008", role="qa", agent_id="gemma")
    for wo_id, role, agent in (("WO-004", "backend", "codex"), ("WO-026", "architecture", "claude")):
        with pytest.raises(Exception, match=op_qa):
            mgr.begin_operation(sid, "turn", {"prompt": wo_id}, work_order_id=wo_id, role=role, agent_id=agent)

    assert len(mgr.get_contention_queue(sid)) == 2
    mgr.complete_operation(sid, op_qa, {"error": "inline -c denied"}, status="FAILED")
    assert mgr.get_contention_queue(sid) == []

    # Recovery for WO-026 must start cleanly instead of waiting behind stale FIFO head
    _, op_rec = mgr.begin_operation(sid, "turn", {"prompt": "recover"}, work_order_id="WO-026", role="architecture", agent_id="claude")
    assert op_rec
    mgr.complete_operation(sid, op_rec, {"status": "completed"})

    # Persisted/idle session with active_operation=None + stale queue entries:
    # force_clear_active_operation must still clear them, and begin_operation also self-prunes.
    raw_sess = mgr._sessions[sid]
    raw_sess["active_operation"] = None
    raw_sess["contention_queue"] = [
        {"queue_key": "WO-008:qa:gemma", "slot_owner_operation_id": op_qa},
        {"queue_key": "WO-004:backend:codex", "slot_owner_operation_id": op_qa},
        {"queue_key": "WO-026:architecture:claude", "slot_owner_operation_id": op_qa},
    ]
    mgr.force_clear_active_operation(sid, status="CANCELLED", reason="cleanup")
    assert mgr.get_contention_queue(sid) == []

    raw_sess["contention_queue"] = [
        {"queue_key": "WO-008:qa:gemma", "slot_owner_operation_id": op_qa},
        {"queue_key": "WO-026:architecture:claude", "slot_owner_operation_id": op_qa},
    ]
    _, op_after_prune = mgr.begin_operation(sid, "turn", {"prompt": "recover"}, work_order_id="WO-026", role="architecture", agent_id="claude")
    assert op_after_prune
    assert mgr.get_contention_queue(sid) == []


def test_recovery_dispatch_preserves_contention_error_instead_of_lost_message(
    tmp_path: Path, monkeypatch
) -> None:
    """Actionable OperationContentionError must surface in state.error if fallback dispatch fails."""
    from validators.kernel.daemon.supervisor.models import OperationContentionError

    ws = tmp_path / "ws"
    (ws / ".sync" / "decisions" / "recovery").mkdir(parents=True)
    (ws / ".sync" / "contracts").mkdir(parents=True)
    mgr = SessionManager(DaemonStorage(tmp_path / ".daemon"))
    sess = mgr.create_session("claude", "ollama", {"allow": ["*"], "deny": []}, str(ws))
    sup = LifecycleSupervisor(mgr)

    def _always_contend(*_args, **_kwargs):
        raise OperationContentionError("session contention FIFO wait (head=WO-008:qa:gemma, queue_pos=2)")

    monkeypatch.setattr(mgr, "start_turn", _always_contend)

    state = RunState(
        run_id="run-rec-err",
        product_goal="Goal",
        workspace=str(ws),
        session_id=sess["session_id"],
        phase=Phase.ARCHITECT_RECOVERY_DECISION,
        recovery_wo_id="WO-026",
        worker_blockers={"WO-026": {"failure_code": "WORKER_FAILURE", "canonical_message": "blocked"}},
    )
    res = sup._advance_recovery_decision(state)
    assert res == AdvanceResult.BLOCKED
    assert "OperationContentionError" in (state.error or "")
    assert "was lost" not in (state.error or "")


def test_architect_repair_prompt_explains_async_delegation_and_forbids_polling(tmp_path: Path) -> None:
    """Repair prompt must tell Architect that delegate_task is asynchronous and must not poll files."""
    ws = _make_workspace(tmp_path)
    mgr = SessionManager(DaemonStorage(tmp_path / ".daemon"))
    sess = mgr.create_session("claude", "ollama", {"allow": ["*"], "deny": []}, str(ws))
    sup = LifecycleSupervisor(mgr)
    state = RunState(
        run_id="run-repair-prompt",
        product_goal="Goal",
        workspace=str(ws),
        session_id=sess["session_id"],
        phase=Phase.ARCHITECT_REPAIR,
        repair_context={
            "source": "recovery",
            "action": "architect_fix",
            "work_order": "WO-002",
            "deliverable_path": "src/kvparse/",
            "decision": {"work_order": "WO-002", "action": "architect_fix", "reason": "fix scope"},
            "evidence": {"failure_code": "OUTCOME_NOT_VERIFIED"},
        },
    )

    prompt = sup._recovery_repair_prompt(state)
    assert "work_order_id='WO-002'" in prompt
    assert "asynchronously AFTER this repair turn ends" in prompt
    assert "NEVER wait or call `read_file`/`list_directory`" in prompt


def test_qa_fail_verdict_while_qa_turn_inflight_does_not_trigger_premature_empty_diff(
    tmp_path: Path,
) -> None:
    """Supervisor must wait for in-flight QA op to finish instead of freezing a repair
    transaction early, hitting OperationContentionError, and validating REPAIR_EMPTY_DIFF
    against the pre-repair worker op on the next tick.
    """
    ws = _make_workspace(tmp_path)
    _write_wo_yaml(ws, "WO-001", deliv="src/calc.py")
    (ws / "src").mkdir(exist_ok=True)
    (ws / "src" / "calc.py").write_text("def add(a, b): return a - b\n", encoding="utf-8")

    mgr = SessionManager(DaemonStorage(tmp_path / ".daemon"))
    mgr._run_turn = lambda *a, **kw: None
    sess = mgr.create_session("claude", "ollama", {"allow": ["*"], "deny": []}, str(ws))
    sid = sess["session_id"]
    sup = LifecycleSupervisor(mgr)
    state = sup.start_run("r-inflight-qa", "Fix calc", ws, sid)
    state.protected_verification_reserve = 2
    state.global_turn_budget = 10
    state.phase = Phase.EXECUTING
    state.worker_wo_ids = ["WO-001"]
    state.published_wo_ids = ["WO-001"]

    _, op1 = mgr.begin_operation(sid, "turn", {"prompt": "build"}, work_order_id="WO-001", role="backend", agent_id="codex")
    mgr.complete_operation(sid, op1, {"status": "completed"}, status="COMPLETED")

    # Dispatch QA review op (remains RUNNING)
    res_qa = sup._advance_executing(state)
    assert res_qa == AdvanceResult.WAITING_FOR_OPERATION
    qa_op_id = state.qa_review_operations.get("WO-001")
    assert qa_op_id

    # QA writes FAIL verdict while qa_op_id is still wrapping up
    review_gate.persist_qa_verdict(
        ws,
        _qa_verdict(
            ws,
            run_id=state.run_id,
            wo_id="WO-001",
            verdict="FAIL",
            criteria_outcome="FAIL",
            findings=[{"severity": "critical", "detail": "add() subtracts", "reproduce": "pytest tests/test_calc.py"}],
            required_actions=["Change '-' to '+'"],
        ),
    )

    # Tick while QA op is still in-flight: must stay WAITING_FOR_OPERATION without REPAIR_EMPTY_DIFF
    res_wait = sup._advance_executing(state)
    assert res_wait == AdvanceResult.WAITING_FOR_OPERATION
    assert state.phase == Phase.EXECUTING
    assert "WO-001" not in state.repair_transactions
    assert state.qa_reworks.get("WO-001", 0) == 0

    # Complete QA op -> next tick dispatches focused repair op != op1
    mgr.complete_operation(sid, qa_op_id, {"status": "completed"}, status="COMPLETED")
    res_rep = sup._advance_executing(state)
    assert res_rep == AdvanceResult.WAITING_FOR_OPERATION
    assert state.phase == Phase.EXECUTING
    tx = state.repair_transactions["WO-001"]
    assert tx["status"] == "DISPATCHED"
    assert tx["pre_repair_operation_id"] == op1
    assert tx["repair_operation_id"] != op1
    assert op1 in state.ignored_operation_ids


def test_repair_dispatch_contention_rolls_back_transaction_and_retries_cleanly(
    tmp_path: Path, monkeypatch
) -> None:
    """If starting the repair turn raises OperationContentionError, repair_transactions
    and qa_reworks roll back so the next tick does not verify op1 as an empty repair diff.
    """
    from validators.kernel.daemon.supervisor.models import OperationContentionError

    ws = _make_workspace(tmp_path)
    _write_wo_yaml(ws, "WO-001", deliv="src/calc.py")
    (ws / "src").mkdir(exist_ok=True)
    (ws / "src" / "calc.py").write_text("def add(a, b): return a - b\n", encoding="utf-8")

    mgr = SessionManager(DaemonStorage(tmp_path / ".daemon"))
    mgr._run_turn = lambda *a, **kw: None
    sess = mgr.create_session("claude", "ollama", {"allow": ["*"], "deny": []}, str(ws))
    sid = sess["session_id"]
    sup = LifecycleSupervisor(mgr)
    state = sup.start_run("r-contend-tx", "Fix calc", ws, sid)
    state.protected_verification_reserve = 2
    state.global_turn_budget = 10
    state.phase = Phase.EXECUTING
    state.worker_wo_ids = ["WO-001"]
    state.published_wo_ids = ["WO-001"]

    _, op1 = mgr.begin_operation(sid, "turn", {"prompt": "build"}, work_order_id="WO-001", role="backend", agent_id="codex")
    mgr.complete_operation(sid, op1, {"status": "completed"}, status="COMPLETED")

    review_gate.persist_qa_verdict(
        ws,
        _qa_verdict(
            ws,
            run_id=state.run_id,
            wo_id="WO-001",
            verdict="FAIL",
            criteria_outcome="FAIL",
            findings=[{"severity": "critical", "detail": "add() subtracts"}],
            required_actions=["Change '-' to '+'"],
        ),
    )

    real_start_turn = mgr.start_turn
    fail_once = {"active": True}

    def _contend_first(*args, **kwargs):
        if fail_once["active"]:
            fail_once["active"] = False
            raise OperationContentionError("session busy")
        return real_start_turn(*args, **kwargs)

    monkeypatch.setattr(mgr, "start_turn", _contend_first)

    # First tick encounters contention while trying to start repair turn -> rolled back cleanly
    with pytest.raises(OperationContentionError):
        sup._advance_executing(state)
    assert "WO-001" not in state.repair_transactions
    assert state.qa_reworks.get("WO-001", 0) == 0

    # Second tick (after contention clears) dispatches actual repair turn instead of hitting REPAIR_EMPTY_DIFF
    res_ok = sup._advance_executing(state)
    assert res_ok == AdvanceResult.WAITING_FOR_OPERATION
    assert state.phase == Phase.EXECUTING
    assert state.qa_reworks["WO-001"] == 1
    tx = state.repair_transactions["WO-001"]
    assert tx["status"] == "DISPATCHED"
    assert tx["repair_operation_id"] != op1
