"""Regression & acceptance matrix for HARNESS-RELIABILITY-PLAN.md (P0-A, P0-B, P1-A, P1-B, P2)."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.test_lifecycle_supervisor import MockSessionManager
from validators.harness.plan import PlanValidationError
from validators.kernel.daemon.authoring import synthesize_child_work_orders
from validators.kernel.daemon.manager import SessionManager
from validators.kernel.daemon.storage import DaemonStorage
from validators.kernel.daemon.supervisor.core import LifecycleSupervisor
from validators.kernel.daemon.supervisor.models import AdvanceResult, Phase, RunState
from validators.kernel.daemon.supervisor.release import (
    PROJECTION_VERSION,
    sync_tree_from_run_state,
    validate_projection_invariants,
)
from validators.kernel.work_order_ops import reconcile_run_state_work_orders, scan_canonical_work_orders


def _write_wo(
    ws: Path,
    bucket: str,
    wo_id: str,
    *,
    deliverable_path: str = "src/mod.py",
    dependencies: list[str] | None = None,
    wo_type: str = "FEATURE",
    agent: str = "codex",
) -> Path:
    path = ws / ".sync" / "work-orders" / bucket / f"{wo_id}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] = {
        "id": wo_id,
        "type": wo_type,
        "title": f"Task {wo_id}",
        "status": bucket,
        "priority": "P1",
        "revision": 1,
        "assigned_agents": [agent],
        "dependencies": list(dependencies or []),
        "deliverable": {"type": "code", "description": f"{wo_id} output", "path": deliverable_path},
        "implementation_estimate": {
            "expected_files": [deliverable_path],
            "max_files_touched": 2,
            "rationale": "Single deliverable",
        },
        "created": "2026-01-01T00:00:00+00:00",
        "updated": "2026-01-01T00:00:00+00:00",
    }
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _write_contract(ws: Path, wo_id: str, agent: str = "codex", extra_allow: list[str] | None = None) -> Path:
    path = ws / ".sync" / "contracts" / f"{wo_id}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    allow = [{"module": "src/**"}, *({"module": p} for p in (extra_allow or []))]
    data = {
        "schema_version": 1,
        "agent_id": agent,
        "work_order": wo_id,
        "identity": {"role": "backend", "reports_to": "claude"},
        "scope": {"allow": allow, "deny": [{"module": ".git/**"}], "write": "read-write"},
        "budget": {"max_files_touched": 3, "max_tokens": 0},
    }
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def test_phantom_wo_id_cleaned_and_active_dependent_halts(tmp_path: Path) -> None:
    """P0-A: unreferenced phantom WO ID is dropped deterministically; active dependent halts to human."""
    ws = tmp_path / "ws_orphan"
    completed = _write_wo(ws, "COMPLETED", "WO-028", deliverable_path="src/done.py")
    raw_before = completed.read_bytes()

    mgr = MockSessionManager(ws)
    sup = LifecycleSupervisor(mgr)
    state = sup.start_run("run-phantom", "Goal", ws, "sess-1")
    state.phase = Phase.ARCHITECT_RECOVERY_DECISION
    state.worker_wo_ids = ["WO-028", "WO-005"]
    state.blocked_wo_ids = ["WO-005"]
    state.recovery_wo_id = "WO-005"
    state.worker_blockers = {"WO-005": {"failure_code": "MISSING_WO", "canonical_message": "orphan"}}

    res = sup.advance(state)
    assert res == AdvanceResult.TRANSITIONED
    assert "WO-005" not in state.worker_wo_ids
    assert "WO-005" not in state.blocked_wo_ids
    assert state.recovery_wo_id is None
    assert "WO-028" in state.completed_wo_ids
    assert completed.read_bytes() == raw_before
    # Zero LLM turns started for phantom recovery
    assert mgr.list_operations("sess-1") == []

    # Now an active WO depends on phantom WO-005 -> fail closed to WAITING_FOR_HUMAN
    ws_dep = tmp_path / "ws_dep"
    _write_wo(ws_dep, "ACTIVE", "WO-006", deliverable_path="src/ext.py", dependencies=["WO-005"])
    _write_contract(ws_dep, "WO-006")
    sup2 = LifecycleSupervisor(MockSessionManager(ws_dep))
    state2 = sup2.start_run("run-dep-phantom", "Goal", ws_dep, "sess-2")
    state2.phase = Phase.DISPATCHING
    state2.worker_wo_ids = ["WO-006", "WO-005"]

    res2 = sup2.advance(state2)
    assert res2 == AdvanceResult.WAITING_FOR_HUMAN
    assert state2.phase == Phase.WAITING_FOR_HUMAN
    assert "WO-005" in (state2.error or "")


def test_cross_bucket_duplicate_halted_deterministically(tmp_path: Path) -> None:
    """P0-A: same WO ID present in both ACTIVE and COMPLETED halts without dispatching."""
    ws = tmp_path / "ws_dup"
    _write_wo(ws, "ACTIVE", "WO-001", deliverable_path="src/a.py")
    _write_wo(ws, "COMPLETED", "WO-001", deliverable_path="src/a.py")
    _write_contract(ws, "WO-001")

    mgr = MockSessionManager(ws)
    sup = LifecycleSupervisor(mgr)
    state = sup.start_run("run-dup", "Goal", ws, "sess-dup")
    state.phase = Phase.DISPATCHING
    state.worker_wo_ids = ["WO-001"]

    res = sup.advance(state)
    assert res == AdvanceResult.WAITING_FOR_HUMAN
    assert state.phase == Phase.WAITING_FOR_HUMAN
    assert "Duplicate" in (state.error or "")
    assert mgr.list_operations("sess-dup") == []


def test_terminal_wo_immutable_under_recovery_and_repair_guards(tmp_path: Path) -> None:
    """P0-A: completed/cancelled WOs stay byte-for-byte unchanged and refuse ARCHITECT_REPAIR."""
    ws = tmp_path / "ws_term"
    comp_file = _write_wo(ws, "COMPLETED", "WO-028", deliverable_path="src/final.py")
    canc_file = _write_wo(ws, "CANCELLED", "WO-027", deliverable_path="src/old.py")
    _write_contract(ws, "WO-028")
    comp_bytes = comp_file.read_bytes()
    canc_bytes = canc_file.read_bytes()

    mgr = MockSessionManager(ws)
    sup = LifecycleSupervisor(mgr)
    state = sup.start_run("run-term", "Goal", ws, "sess-term")
    state.phase = Phase.ARCHITECT_RECOVERY_DECISION
    state.worker_wo_ids = ["WO-028"]
    state.recovery_wo_id = "WO-028"
    state.worker_blockers = {"WO-028": {"failure_code": "NO_PROGRESS_LOOP", "canonical_message": "stale"}}

    res = sup.advance(state)
    assert res == AdvanceResult.TRANSITIONED
    assert comp_file.read_bytes() == comp_bytes
    assert canc_file.read_bytes() == canc_bytes
    assert mgr.list_operations("sess-term") == []

    # Direct _enter_recovery_repair on CANCELLED target refuses ARCHITECT_REPAIR
    state.phase = Phase.ARCHITECT_RECOVERY_DECISION
    state.repair_context = {"source": "recovery", "action": "architect_fix", "work_order": "WO-027"}
    adv, err = sup._enter_recovery_repair(state, ws, {"work_order": "WO-027", "action": "architect_fix"})
    assert err is None
    assert adv == AdvanceResult.WAITING_FOR_HUMAN
    assert canc_file.read_bytes() == canc_bytes
    assert comp_file.read_bytes() == comp_bytes


def test_idempotent_plan_synthesis_and_transactional_rollback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """P0-B: repeated plan synthesis is idempotent, normalized deliverable dup rejected, and failure rolls back cleanly."""
    ws = tmp_path / "ws_plan"
    ws.mkdir(parents=True, exist_ok=True)
    plan = """# Plan

## Current Architecture
Python utility project.

## Milestones & Roadmap
- [ ] Milestone 1: Core API (src/core_api.py)
- [ ] Milestone 2: CLI Handler (src/cli_handler.py)
"""
    (ws / "PLAN.md").write_text(plan, encoding="utf-8")

    first = synthesize_child_work_orders(ws, plan)
    second = synthesize_child_work_orders(ws, plan)
    assert [w["id"] for w in first] == [w["id"] for w in second]
    assert len(list((ws / ".sync" / "work-orders" / "ACTIVE").glob("WO-*.yaml"))) == len(first)

    # Cross-bucket normalized deliverable duplicate rejected
    ws_dup_deliv = tmp_path / "ws_dup_deliv"
    _write_wo(ws_dup_deliv, "COMPLETED", "WO-010", deliverable_path="src/core_api.py")
    plan_dup_payload = {
        "content": plan,
        "metadata": {
            "work_orders": [
                {
                    "id": "WO-011",
                    "title": "Rewrite Core API",
                    "assigned_agents": ["codex"],
                    "deliverable": {"type": "code", "description": "dup", "path": "./src\\core_api.py"},
                }
            ]
        },
    }
    with pytest.raises(PlanValidationError, match="already owned"):
        synthesize_child_work_orders(ws_dup_deliv, plan_dup_payload)

    # Oversized validation work-order count rejected
    ws_val_cap = tmp_path / "ws_val_cap"
    monkeypatch.setenv("STACKMIND_MAX_VALIDATION_WOS", "1")
    plan_two_val = {
        "content": plan,
        "metadata": {
            "work_orders": [
                {
                    "id": "WO-021",
                    "type": "VALIDATION",
                    "title": "Validate Alpha",
                    "assigned_agents": ["gemma"],
                    "deliverable": {"type": "test", "description": "t1", "path": "tests/test_a.py"},
                },
                {
                    "id": "WO-022",
                    "type": "VALIDATION",
                    "title": "Validate Beta",
                    "assigned_agents": ["gemma"],
                    "deliverable": {"type": "test", "description": "t2", "path": "tests/test_b.py"},
                },
            ]
        },
    }
    with pytest.raises(PlanValidationError, match="validation work orders"):
        synthesize_child_work_orders(ws_val_cap, plan_two_val)

    # Transactional rollback: fail on second item gate validation -> zero partial files left behind
    ws_tx = tmp_path / "ws_tx"
    plan_tx = """# Plan

## Current Architecture
Python utility project.

## Milestones & Roadmap
- [ ] Milestone 1: Alpha Module (src/alpha.py)
- [ ] Milestone 2: Beta Module (src/beta.py)
"""
    from validators.harness.authoring_gate import AuthoringGate

    orig_validate = AuthoringGate.validate_artifact_content
    call_count = {"n": 0}

    def _fail_second(self: Any, rel_path: str, content: str, *args: Any, **kwargs: Any) -> Any:
        call_count["n"] += 1
        if call_count["n"] == 3:
            raise ValueError("injected failure on second item")
        return orig_validate(self, rel_path, content, *args, **kwargs)

    monkeypatch.setattr(AuthoringGate, "validate_artifact_content", _fail_second)
    with pytest.raises(ValueError, match="injected failure on second item"):
        synthesize_child_work_orders(ws_tx, plan_tx)

    active_dir = ws_tx / ".sync" / "work-orders" / "ACTIVE"
    contracts_dir = ws_tx / ".sync" / "contracts"
    assert not list(active_dir.glob("*.yaml")) if active_dir.exists() else True
    assert not list(contracts_dir.glob("*.yaml")) if contracts_dir.exists() else True
    assert not (ws_tx / ".sync" / "work-orders" / "INDEX.yaml").exists()

    # Oversized plan cap & oversized validation WO cap
    ws_cap = tmp_path / "ws_cap"
    monkeypatch.setenv("STACKMIND_MAX_PLAN_WOS", "1")
    with pytest.raises(PlanValidationError, match="exceeding fan-out limit"):
        synthesize_child_work_orders(ws_cap, plan_tx)


def test_recovery_fanout_expansion_cap_and_recursive_validation_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0-B / P1-A: recovery fan-out, run expansion cap, and recursive VALIDATION spawning are bounded."""
    ws = tmp_path / "ws_rec_bounds"
    _write_wo(ws, "ACTIVE", "WO-001", deliverable_path="src/one.py")
    _write_wo(ws, "ACTIVE", "WO-009", deliverable_path="tests/test_val.py", wo_type="VALIDATION")
    _write_contract(ws, "WO-001")
    _write_contract(ws, "WO-009")

    sup = LifecycleSupervisor(MockSessionManager(ws))
    state = sup.start_run("run-bounds", "Goal", ws, "sess-b")
    state.phase = Phase.ARCHITECT_RECOVERY_DECISION
    state.worker_wo_ids = ["WO-001", "WO-009"]
    state.blocked_wo_ids = ["WO-001"]

    monkeypatch.setenv("STACKMIND_MAX_RECOVERY_FANOUT", "2")
    monkeypatch.setenv("STACKMIND_MAX_RUN_EXPANSIONS", "1")

    adv, err = sup._apply_recovery_decision(
        state,
        ws,
        "WO-001",
        {
            "action": "split_work_order",
            "reason": "too big",
            "replacement_work_orders": ["WO-101", "WO-102", "WO-103"],
        },
    )
    assert adv is None
    assert err and "exceeding fan-out limit" in err

    # Recursive validation child spawn blocked
    adv2, err2 = sup._apply_recovery_decision(
        state,
        ws,
        "WO-009",
        {
            "action": "split_work_order",
            "reason": "split QA",
            "replacement_work_orders": ["WO-201"],
        },
    )
    assert adv2 is None
    assert err2 and "cannot recursively spawn" in err2

    # Run-wide expansion cap exhausted halts to WAITING_FOR_HUMAN
    state.recovery_decisions.append({"work_order": "WO-001", "action": "split_work_order", "applied": True})
    adv3, err3 = sup._apply_recovery_decision(
        state,
        ws,
        "WO-001",
        {
            "action": "create_dependency_work_order",
            "reason": "expand again",
            "replacement_work_orders": ["WO-301"],
        },
    )
    assert err3 is None
    assert adv3 == AdvanceResult.WAITING_FOR_HUMAN
    assert "budget exhausted" in (state.error or "").lower()


def test_deterministic_policy_halt_without_llm_turn(tmp_path: Path) -> None:
    """P1-A: BUDGET_EXHAUSTED, HUMAN_APPROVAL_WAIT, and repeated NO_PROGRESS_LOOP halt without LLM turn."""
    for failure_code, attempts in (
        ("D025_DESTRUCTIVE_OPERATION", 0),
        ("BUDGET_EXHAUSTED", 0),
        ("NO_PROGRESS_LOOP", 1),
    ):
        ws = tmp_path / f"ws_{failure_code}_{attempts}"
        _write_wo(ws, "ACTIVE", "WO-001", deliverable_path="src/x.py")
        _write_contract(ws, "WO-001")

        mgr = MockSessionManager(ws)
        sup = LifecycleSupervisor(mgr)
        state = sup.start_run(f"run-{failure_code}", "Goal", ws, f"sess-{failure_code}")
        state.phase = Phase.ARCHITECT_RECOVERY_DECISION
        state.worker_wo_ids = ["WO-001"]
        state.blocked_wo_ids = ["WO-001"]
        state.recovery_wo_id = "WO-001"
        state.recovery_attempts = {"WO-001": attempts}
        state.worker_blockers = {
            "WO-001": {"failure_code": failure_code, "canonical_message": f"{failure_code} hit"},
        }

        res = sup.advance(state)
        assert res == AdvanceResult.WAITING_FOR_HUMAN
        assert state.phase == Phase.WAITING_FOR_HUMAN
        assert mgr.list_operations(state.session_id) == []


def test_tree_projection_canonical_counts_no_max_and_invariants(tmp_path: Path) -> None:
    """P1-B: canonical bucket counts override stale INDEX.yaml (no max()), terminal WOs never shown active."""
    ws = tmp_path / "ws_tree"
    _write_wo(ws, "COMPLETED", "WO-001", deliverable_path="src/done.py")
    _write_wo(ws, "ACTIVE", "WO-002", deliverable_path="src/todo.py")
    (ws / ".sync" / "work-orders" / "BLOCKED").mkdir(parents=True, exist_ok=True)
    # Poison INDEX.yaml with inflated counts
    (ws / ".sync" / "work-orders" / "INDEX.yaml").write_text(
        yaml.safe_dump({"total_active": 99, "total_completed": 99, "total_blocked": 99}),
        encoding="utf-8",
    )

    state = RunState(
        run_id="run-tree-canon",
        product_goal="Goal",
        workspace=str(ws),
        session_id="sess-tree",
        phase=Phase.EXECUTING,
        worker_wo_ids=["WO-001", "WO-002"],
        completed_wo_ids=["WO-001"],
        executing_wo_id="WO-001",  # stale pointer to completed WO!
    )
    ok = sync_tree_from_run_state(
        ws,
        state,
        live_operations=[
            {"operation_id": "op-stale", "status": "RUNNING", "agent_id": "gemma", "work_order_id": "WO-001"},
        ],
    )
    assert ok is True
    tree = yaml.safe_load((ws / ".sync" / "runtime" / "TREE.yaml").read_text(encoding="utf-8"))
    assert tree["projection_version"] == PROJECTION_VERSION
    assert tree["work_orders"]["total_active"] == 1
    assert tree["work_orders"]["total_completed"] == 1
    assert tree["work_orders"]["total_blocked"] == 0
    assert tree["agents"]["codex"]["assigned_work_orders"] == []
    assert tree["agents"]["gemma"]["assigned_work_orders"] == []
    assert tree["projection_health"]["index_mismatch"] is True
    assert any("terminal_wo_live_op" in v for v in tree["projection_health"]["violations"])

    # Invariant checker flags terminal assignment & cross-bucket duplicates cleanly
    _write_wo(ws, "ACTIVE", "WO-001", deliverable_path="src/done.py")
    inv = validate_projection_invariants(ws, state, tree)
    assert inv["ok"] is False
    assert any("cross_bucket_duplicates" in v for v in inv["violations"])


def test_tree_projection_ttl_expiry_and_structured_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """P1-B: lookup failure stays cached within TTL and flips to stale_unknown/idle with diagnostics after TTL."""
    ws = tmp_path / "ws_ttl"
    _write_wo(ws, "ACTIVE", "WO-001", deliverable_path="src/api.py")
    _write_contract(ws, "WO-001")

    mgr = SessionManager(DaemonStorage(tmp_path / "daemon.json"))
    sess = mgr.create_session("codex", "openai", {}, str(ws))
    sup = LifecycleSupervisor(mgr)
    state = RunState(
        run_id="run-ttl",
        product_goal="Goal",
        workspace=str(ws),
        session_id=sess["session_id"],
        phase=Phase.DISPATCHING,
        worker_wo_ids=["WO-001"],
    )
    sup.advance(state)

    monkeypatch.setenv("STACKMIND_LIVE_OP_TTL_SECONDS", "10.0")
    monkeypatch.setattr(mgr, "list_operations", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("store locked")))

    # Within TTL: still active with cached_stale freshness
    sup.sync_tree_state(state)
    tree_cached = yaml.safe_load((ws / ".sync" / "runtime" / "TREE.yaml").read_text(encoding="utf-8"))
    assert tree_cached["agents"]["codex"]["status"] == "active"
    assert tree_cached["agents"]["codex"]["freshness"] == "cached_stale"

    # Simulate elapsed TTL > 10s
    state._live_operations_snapshot_at = time.monotonic() - 25.0
    caplog.set_level(logging.WARNING, logger="stackmind.supervisor")
    sup.sync_tree_state(state)
    tree_expired = yaml.safe_load((ws / ".sync" / "runtime" / "TREE.yaml").read_text(encoding="utf-8"))
    assert tree_expired["agents"]["codex"]["status"] == "idle"
    assert tree_expired["agents"]["codex"]["assigned_work_orders"] == []
    assert tree_expired["agents"]["codex"]["freshness"] == "stale_unknown"
    assert "stale" in tree_expired["agents"]["codex"]["last_task"].lower()
    assert any(
        "run_id=run-ttl" in r.getMessage() and f"projection_version={PROJECTION_VERSION}" in r.getMessage()
        for r in caplog.records
    )


def test_clean_test_incident_replay(tmp_path: Path) -> None:
    """P2 acceptance: replay clean_test topology (passed WO-028, completed WO-016, cancelled WO-027, phantom WO-005)."""
    ws = tmp_path / "ws_clean_replay"
    f028 = _write_wo(ws, "COMPLETED", "WO-028", deliverable_path="src/final_test.py", wo_type="VALIDATION")
    f016 = _write_wo(ws, "COMPLETED", "WO-016", deliverable_path="src/core.py")
    f027 = _write_wo(ws, "CANCELLED", "WO-027", deliverable_path="src/deprecated.py")
    bytes_028, bytes_016, bytes_027 = f028.read_bytes(), f016.read_bytes(), f027.read_bytes()
    (ws / ".sync" / "work-orders" / "INDEX.yaml").write_text(
        yaml.safe_dump({"total_active": 12, "total_completed": 5, "total_blocked": 4}),
        encoding="utf-8",
    )

    mgr = MockSessionManager(ws)
    sup = LifecycleSupervisor(mgr)
    state = sup.start_run("run-clean-replay", "Goal", ws, "sess-replay")
    state.phase = Phase.ARCHITECT_RECOVERY_DECISION
    state.worker_wo_ids = ["WO-005", "WO-016", "WO-028"]
    state.blocked_wo_ids = ["WO-005", "WO-028"]
    state.recovery_wo_id = "WO-005"
    state.executing_wo_id = "WO-016"
    state.qa_review_operations = {"WO-027": "op-stale-qa"}
    state.worker_blockers = {
        "WO-005": {"failure_code": "NO_PROGRESS_LOOP", "canonical_message": "phantom"},
        "WO-028": {"failure_code": "VERIFICATION_FAILED", "canonical_message": "stale"},
    }

    res = sup.advance(state)
    assert res == AdvanceResult.TRANSITIONED
    assert state.recovery_wo_id is None
    assert "WO-005" not in state.worker_wo_ids
    assert "WO-028" in state.completed_wo_ids
    assert "WO-016" in state.completed_wo_ids
    assert "WO-027" in state.superseded_wo_ids
    assert mgr.list_operations("sess-replay") == []

    # Terminal artifacts are untouched byte-for-byte
    assert f028.read_bytes() == bytes_028
    assert f016.read_bytes() == bytes_016
    assert f027.read_bytes() == bytes_027

    # TREE.yaml reports canonical bucket counts and zero active assignments on terminal WOs
    sync_tree_from_run_state(ws, state)
    tree = yaml.safe_load((ws / ".sync" / "runtime" / "TREE.yaml").read_text(encoding="utf-8"))
    reg = scan_canonical_work_orders(ws)
    assert reg.bucket_counts == {"ACTIVE": 0, "BLOCKED": 0, "COMPLETED": 2, "CANCELLED": 1}
    assert tree["work_orders"]["total_active"] == 0
    assert tree["work_orders"]["total_completed"] == 2
    assert tree["work_orders"]["total_blocked"] == 0
    assert tree["work_orders"]["total_cancelled"] == 1
    assert tree["agents"]["codex"]["assigned_work_orders"] == []
    assert tree["agents"]["gemma"]["assigned_work_orders"] == []
    recon = reconcile_run_state_work_orders(ws, state)
    assert recon["conflicts"] == []


def test_authoring_batch_transaction_rolls_back_on_batch_record_or_index_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fix 1: failure writing INDEX.yaml or authoring-batches.json surfaces and rolls back all written files."""
    ws = tmp_path / "ws_tx_full"
    idx_file = ws / ".sync" / "work-orders" / "INDEX.yaml"
    idx_file.parent.mkdir(parents=True, exist_ok=True)
    orig_index_bytes = yaml.safe_dump({"schema_version": 1, "next_id": 1, "orders": []}).encode("utf-8")
    idx_file.write_bytes(orig_index_bytes)

    plan = """# Plan

## Current Architecture
Python utility project.

## Milestones & Roadmap
- [ ] Milestone 1: First Service (src/first.py)
- [ ] Milestone 2: Second Service (src/second.py)
"""
    orig_write_text = Path.write_text

    def _fail_batches_write(self: Path, data: str, *args: Any, **kwargs: Any) -> int:
        if self.name == "authoring-batches.json":
            raise PermissionError("simulated read-only batches ledger")
        return orig_write_text(self, data, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", _fail_batches_write)
    with pytest.raises(PermissionError, match="simulated read-only batches ledger"):
        synthesize_child_work_orders(ws, plan)

    # WOs, contracts, INDEX.yaml, and authoring-batches.json are all cleanly rolled back.
    assert list((ws / ".sync" / "work-orders" / "ACTIVE").glob("*.yaml")) == []
    assert list((ws / ".sync" / "contracts").glob("*.yaml")) == []
    assert idx_file.read_bytes() == orig_index_bytes
    assert not (ws / ".sync" / "runtime" / "authoring-batches.json").exists()

    # Subsequent retry without the failure succeeds cleanly without duplicates.
    monkeypatch.undo()
    committed = synthesize_child_work_orders(ws, plan)
    replayed = synthesize_child_work_orders(ws, plan)
    assert [w["id"] for w in committed] == [w["id"] for w in replayed]


def test_deliverable_path_normalizer_handles_parent_segments_and_windows_case(tmp_path: Path) -> None:
    """Fix 2: shared path normalizer resolves ./.. and catches case-only Windows deliverable duplicates."""
    import os
    from validators.kernel.work_order_ops import normalize_deliverable_path

    assert normalize_deliverable_path("./src/sub/../Task.py") == (
        "src/task.py" if os.name == "nt" else "src/Task.py"
    )
    if os.name == "nt":
        assert normalize_deliverable_path("src/Task.py") == normalize_deliverable_path("SRC\\sub\\../task.py")

        ws = tmp_path / "ws_case"
        _write_wo(ws, "COMPLETED", "WO-010", deliverable_path="src/Task.py")
        plan_payload = {
            "content": "# Plan\n\n## Current Architecture\nPython.\n\n## Milestones & Roadmap\n- [ ] Milestone 1: Task\n",
            "metadata": {
                "work_orders": [
                    {
                        "id": "WO-011",
                        "title": "Case-different duplicate",
                        "assigned_agents": ["codex"],
                        "deliverable": {"type": "code", "description": "dup", "path": "./src/sub/../task.py"},
                    }
                ]
            },
        }
        with pytest.raises(PlanValidationError, match="already owned"):
            synthesize_child_work_orders(ws, plan_payload)


def test_filename_id_mismatch_flagged_as_registry_conflict_and_halted(tmp_path: Path) -> None:
    """Fix 3: ACTIVE/WO-001.yaml claiming id: WO-002 is not dispatchable and halts dispatch & recovery."""
    ws = tmp_path / "ws_mismatch"
    wo_path = ws / ".sync" / "work-orders" / "ACTIVE" / "WO-001.yaml"
    wo_path.parent.mkdir(parents=True, exist_ok=True)
    wo_path.write_text(
        yaml.safe_dump({
            "id": "WO-002",
            "type": "FEATURE",
            "title": "Mismatched ID",
            "status": "ACTIVE",
            "assigned_agents": ["codex"],
            "dependencies": [],
            "deliverable": {"type": "code", "path": "src/a.py"},
        }),
        encoding="utf-8",
    )
    _write_contract(ws, "WO-002")

    reg = scan_canonical_work_orders(ws)
    assert "WO-001" in reg.mismatches
    assert not reg.is_dispatchable("WO-002")
    assert not reg.is_dispatchable("WO-001")

    mgr = MockSessionManager(ws)
    sup = LifecycleSupervisor(mgr)
    state = sup.start_run("run-mm", "Goal", ws, "sess-mm")
    state.phase = Phase.DISPATCHING
    state.worker_wo_ids = ["WO-002"]

    res = sup.advance(state)
    assert res == AdvanceResult.WAITING_FOR_HUMAN
    assert state.phase == Phase.WAITING_FOR_HUMAN
    assert "mismatch" in (state.error or "").lower()
    assert mgr.list_operations("sess-mm") == []

    # Recovery also halts deterministically without dispatching an LLM turn.
    state.phase = Phase.ARCHITECT_RECOVERY_DECISION
    state.recovery_wo_id = "WO-002"
    state.error = None
    res_rec = sup.advance(state)
    assert res_rec == AdvanceResult.WAITING_FOR_HUMAN
    assert state.phase == Phase.WAITING_FOR_HUMAN
    assert "mismatch" in (state.error or "").lower()
    assert mgr.list_operations("sess-mm") == []


def test_idempotency_key_invalidates_when_work_order_metadata_changes(tmp_path: Path) -> None:
    """Changing any single execution/verification field invalidates the key without changing supersedes."""
    import json
    from validators.kernel.daemon.authoring import _normalize_wo_batch_signature
    from validators.kernel.work_order_ops import normalize_deliverable_path

    ws = tmp_path / "ws_meta_change"
    plan_md = "# Plan\n\n## Current Architecture\nPython.\n\n## Milestones & Roadmap\n- [ ] Milestone 1: Feature\n"
    base_wo: dict[str, Any] = {
        "id": "WO-001",
        "title": "Build Feature",
        "assigned_agents": ["codex"],
        "dependencies": [],
        "acceptance_criteria": ["passes unit tests"],
        "deliverable": {"type": "code", "description": "main module", "path": "src/feat.py"},
    }
    first = synthesize_child_work_orders(ws, {"content": plan_md, "metadata": {"work_orders": [dict(base_wo)]}})
    assert first[0]["assigned_agents"] == ["codex"]

    batches_path = ws / ".sync" / "runtime" / "authoring-batches.json"
    batches = json.loads(batches_path.read_text(encoding="utf-8"))
    assert len(batches) == 1

    # Identical payload (even with a different generated id) hits cache without adding a new batch key.
    retry_same = synthesize_child_work_orders(
        ws,
        {"content": plan_md, "metadata": {"work_orders": [{**base_wo, "id": "WO-099"}]}},
    )
    assert [w["id"] for w in retry_same] == [w["id"] for w in first]
    assert len(json.loads(batches_path.read_text(encoding="utf-8"))) == 1

    # Direct signature check: stable on id-only change, distinct on every isolated metadata field.
    base_sig = _normalize_wo_batch_signature([base_wo], normalize_deliverable_path)
    assert _normalize_wo_batch_signature([{**base_wo, "id": "WO-099"}], normalize_deliverable_path) == base_sig

    isolated_overrides = (
        {"dependencies": ["WO-000"]},
        {"assigned_agents": ["gemini"]},
        {"acceptance_criteria": ["passes unit AND integration tests"]},
        {"deliverables": [{"type": "test", "path": "tests/test_feat.py"}]},
        {"priority": "P0"},
        {"description": "Updated verification criteria description"},
    )
    for override in isolated_overrides:
        assert _normalize_wo_batch_signature([{**base_wo, **override}], normalize_deliverable_path) != base_sig

    # End-to-end cache invalidation for each single-field change (no extra fields like supersedes added).
    expected_keys = 1
    for override in isolated_overrides[:4]:
        res = synthesize_child_work_orders(
            ws,
            {"content": plan_md, "metadata": {"work_orders": [{**base_wo, **override}]}},
        )
        batches_after = json.loads(batches_path.read_text(encoding="utf-8"))
        expected_keys += 1
        assert len(batches_after) == expected_keys
        if "dependencies" in override:
            assert res[0]["dependencies"] == override["dependencies"]
        if "assigned_agents" in override:
            assert res[0]["assigned_agents"] == override["assigned_agents"]
        if "deliverables" in override:
            assert res[0]["deliverables"] == override["deliverables"]

    # Replaying the original Batch A key after WO-001 was updated on disk must NOT return the newer WO-001 definition.
    with pytest.raises(PlanValidationError, match="Stale authoring batch conflict"):
        synthesize_child_work_orders(
            ws,
            {"content": plan_md, "metadata": {"work_orders": [{**base_wo, "id": "WO-099"}]}},
        )


def test_legacy_authoring_ledger_migrates_cleanly_and_detects_changed_records(tmp_path: Path) -> None:
    """Old-format authoring-batches.json (without record_hashes) migrates when unchanged and halts if modified."""
    import json

    ws = tmp_path / "ws_legacy_ledger"
    plan_md = "# Plan\n\n## Current Architecture\nPython.\n\n## Milestones & Roadmap\n- [ ] Milestone 1: Core Module (src/core_mod.py)\n"
    first = synthesize_child_work_orders(ws, plan_md)
    assert len(first) == 1

    batches_path = ws / ".sync" / "runtime" / "authoring-batches.json"
    batches = json.loads(batches_path.read_text(encoding="utf-8"))
    key = next(iter(batches.keys()))
    # Strip record_hashes to simulate a pre-upgrade ledger created by an older Harness release.
    batches[key] = {"wo_ids": batches[key]["wo_ids"], "committed_at": batches[key]["committed_at"]}
    batches_path.write_text(json.dumps(batches, indent=2), encoding="utf-8")

    replayed = synthesize_child_work_orders(ws, plan_md)
    assert [w["id"] for w in replayed] == [w["id"] for w in first]
    migrated = json.loads(batches_path.read_text(encoding="utf-8"))
    assert set(migrated[key]["record_hashes"].keys()) == {w["id"] for w in first}

    # Mutating ANY execution/verification field (agent, acceptance_criteria, description, skills, estimate)
    # under an old-format ledger must raise stale conflict rather than migrating the tampered record.
    wo_file = ws / ".sync" / "work-orders" / "ACTIVE" / f"{first[0]['id']}.yaml"
    original_raw = wo_file.read_text(encoding="utf-8")
    for field_override in (
        {"assigned_agents": ["gemini"]},
        {"acceptance_criteria": ["weakened acceptance check"]},
        {"description": "tampered task description"},
        {"skills": ["custom-unapproved-skill"]},
        {"implementation_estimate": {"expected_files": ["src/core_mod.py"], "max_files_touched": 99, "rationale": "inflated"}},
    ):
        wo_data = yaml.safe_load(original_raw)
        wo_data.update(field_override)
        wo_file.write_text(yaml.safe_dump(wo_data, sort_keys=False), encoding="utf-8")
        migrated[key] = {"wo_ids": migrated[key]["wo_ids"], "committed_at": migrated[key]["committed_at"]}
        batches_path.write_text(json.dumps(migrated, indent=2), encoding="utf-8")

        with pytest.raises(PlanValidationError, match="Stale authoring batch conflict"):
            synthesize_child_work_orders(ws, plan_md)
