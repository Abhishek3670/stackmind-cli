"""Regression & acceptance matrix for HARNESS-RELIABILITY-PLAN.md (P0-A, P0-B, P1-A, P1-B, P2)."""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from typing import Any

import pytest
import yaml

from cli.init import ensure_canonical_tree, ensure_workspace_protocol_scaffolding
from tests.test_lifecycle_supervisor import MockSessionManager
from validators.harness import review_gate
from validators.harness.delivery_integrity import (
    evaluate_release_readiness,
    revalidate_stale_deliverables,
    sha256_file,
)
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


def test_final_review_round_counters_never_exceed_max_and_halt_auto_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """final_review_rounds never overshoots max_final_review_rounds and exhausted runs never auto-resume loop."""
    ws = tmp_path / "ws_fr_budget"
    ws.mkdir(parents=True)
    ensure_workspace_protocol_scaffolding(ws)
    ensure_canonical_tree(ws)
    (ws / "PLAN.md").write_text("# Plan\n\n## Milestones\n- [x] M1\n", encoding="utf-8")

    mgr = MockSessionManager(ws)
    sup = LifecycleSupervisor(mgr)
    state = sup.start_run("run-fr-budget", "Deliver app", ws, "sess-fr")
    state.plan_id = "PLAN-1"
    state.integration_evidence = {"passed": True, "issues_count": 0}
    state.integration_blockers = []
    state.max_final_review_rounds = 2
    state.final_review_rounds = 2
    state.phase = Phase.FINAL_REVIEW
    state.error = "release gate missing test evidence"

    # 1. Missing verdict at max budget halts without incrementing final_review_rounds to 3.
    op = mgr.start_turn("sess-fr", "final review", role="architecture", work_order_id="WO-FR-1")
    mgr.complete_operation(op["operation_id"], "COMPLETED", {"status": "completed"})
    state.final_review_operation_id = op["operation_id"]

    res = sup.advance(state)
    assert res == AdvanceResult.WAITING_FOR_HUMAN
    assert state.phase == Phase.WAITING_FOR_HUMAN
    assert state.final_review_rounds == 2
    assert "FINAL_REVIEW_BUDGET_EXHAUSTED" in (state.error or "")
    assert "without writing verdict" in (state.error or "")
    assert "release gate missing test evidence" in (state.error or "")

    # 2. Turn timeout counts bounded retries up to max, then halts cleanly without overshooting.
    state2 = sup.start_run("run-fr-timeout", "Deliver app", ws, "sess-fr-to")
    state2.max_final_review_rounds = 2
    state2.final_review_rounds = 0
    state2.phase = Phase.FINAL_REVIEW
    timeout_op1 = mgr.start_turn("sess-fr-to", "review 1", role="architecture")
    state2.final_review_operation_id = timeout_op1["operation_id"]
    assert sup._handle_turn_timeout(state2) == AdvanceResult.TRANSITIONED
    assert state2.final_review_rounds == 1

    timeout_op2 = mgr.start_turn("sess-fr-to", "review 2", role="architecture")
    state2.final_review_operation_id = timeout_op2["operation_id"]
    assert sup._handle_turn_timeout(state2) == AdvanceResult.TRANSITIONED
    assert state2.final_review_rounds == 2

    timeout_op3 = mgr.start_turn("sess-fr-to", "review 3", role="architecture")
    state2.final_review_operation_id = timeout_op3["operation_id"]
    assert sup._handle_turn_timeout(state2) == AdvanceResult.WAITING_FOR_HUMAN
    assert state2.phase == Phase.WAITING_FOR_HUMAN
    assert state2.final_review_rounds == 2
    assert "FINAL_REVIEW_BUDGET_EXHAUSTED" in (state2.error or "")

    # 3. Dispatch exception at max budget preserves blocker and never overshoots max_final_review_rounds.
    state3 = sup.start_run("run-fr-err", "Deliver app", ws, "sess-fr-err")
    state3.max_final_review_rounds = 2
    state3.final_review_rounds = 2
    state3.phase = Phase.FINAL_REVIEW
    state3.error = "prior blocker context"

    def _boom(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("backend unavailable")

    monkeypatch.setattr(mgr, "start_turn", _boom)
    report = review_gate.FinalAcceptanceReport(passed=True, plan_hash_value="abc123")
    assert sup._dispatch_final_review(state3, ws, [], report) == AdvanceResult.WAITING_FOR_HUMAN
    assert state3.phase == Phase.WAITING_FOR_HUMAN
    assert state3.final_review_rounds == 2
    assert "FINAL_REVIEW_BUDGET_EXHAUSTED" in (state3.error or "")
    assert "prior blocker context" in (state3.error or "")

    # 4. _drive_run treats FINAL_REVIEW_BUDGET_EXHAUSTED as a hard limitation (no auto-resume loop).
    storage = DaemonStorage(ws / ".sync" / "runtime" / "daemon" / "daemon-state.json")
    real_mgr = SessionManager(storage)
    sess = real_mgr.create_session("claude", "mock-provider", {"allow": ["*"], "deny": []}, str(ws))
    halted = RunState(
        run_id="run-halted",
        session_id=sess["session_id"],
        workspace=str(ws),
        product_goal="Goal",
        phase=Phase.WAITING_FOR_HUMAN,
        final_review_rounds=2,
        max_final_review_rounds=2,
        error="FINAL_REVIEW_BUDGET_EXHAUSTED: no final-review rounds remain | prior findings",
    )
    real_mgr._active_runs[halted.run_id] = halted
    drive_calls = 0

    def _halted_advance(_st: RunState) -> AdvanceResult:
        nonlocal drive_calls
        drive_calls += 1
        return AdvanceResult.WAITING_FOR_HUMAN

    monkeypatch.setattr(real_mgr.supervisor, "advance", _halted_advance)
    real_mgr._drive_run(halted.run_id, Event(), max_wait_seconds=0.5)
    assert drive_calls == 1
    assert halted.phase == Phase.WAITING_FOR_HUMAN
    assert getattr(halted, "_auto_resumes_used", 0) == 0


def test_pass_final_verdict_after_release_block_is_not_misclassified_as_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pre-block PASS verdict archives cleanly as stale-after-release-block; fresh PASS advances to PRODUCT_READY."""
    ws = tmp_path / "ws_pass_block"
    ws.mkdir(parents=True)
    ensure_workspace_protocol_scaffolding(ws)
    ensure_canonical_tree(ws)
    (ws / "PLAN.md").write_text("# Plan\n\n## Milestones\n- [x] M1\n", encoding="utf-8")
    (ws / "src").mkdir(parents=True, exist_ok=True)
    (ws / "src" / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    wo1_path = _write_wo(ws, "COMPLETED", "WO-001", deliverable_path="src/app.py")
    wo1_data = yaml.safe_load(wo1_path.read_text(encoding="utf-8"))
    wo1_qa = {
        "schema": review_gate.QA_VERDICT_SCHEMA,
        "work_order_id": "WO-001",
        "revision": 1,
        "reviewer": "gemma",
        "reviewer_role": "qa",
        "timestamp": "2026-01-01T00:00:00+00:00",
        "verdict": "PASS",
        "subject_hash": review_gate.subject_hash(ws, "WO-001", wo1_data),
        "criteria": [{"id": "AC-1", "description": "ok", "outcome": "PASS", "evidence": "pytest"}],
        "evidence": [{"kind": "test", "command": "pytest", "result": "1 passed", "passed": True}],
        "findings": [],
        "required_actions": [],
        "rework_attempt": 0,
        "rework_budget": 2,
    }
    review_gate.persist_qa_verdict(ws, wo1_qa)

    monkeypatch.setattr(review_gate, "run_stack_appropriate_verifier", lambda *_a, **_k: (True, "ok", []))

    mgr = MockSessionManager(ws)
    sup = LifecycleSupervisor(mgr)
    state = sup.start_run("run-pass-block", "Build app", ws, "sess-pb")
    from tests.review_helpers import record_test_qa_receipt

    record_test_qa_receipt(ws, "WO-001", wo1_qa["subject_hash"], state=state, verdict=wo1_qa)
    state.plan_id = "PLAN-1"
    state.worker_wo_ids = ["WO-001"]
    state.completed_wo_ids = ["WO-001"]
    state.integration_evidence = {"passed": True, "issues_count": 0}
    state.integration_blockers = []
    state.phase = Phase.FINAL_REVIEW
    state.final_review_rounds = 0
    state.max_final_review_rounds = 2

    # History shows release_integrity_blocked at T=5s; pre-block PASS verdict on disk was written at T=1s.
    state.final_review_history.append(
        {
            "event": "release_integrity_blocked",
            "timestamp": "2026-01-01T00:00:05+00:00",
            "reasons": ["stale dependency report"],
        }
    )
    state.final_review_operation_id = None

    def _write_final_pass(ts: str, summary: str) -> None:
        review_gate.persist_final_verdict(
            ws,
            {
                "schema": review_gate.FINAL_REVIEW_SCHEMA,
                "run_id": state.run_id,
                "plan_id": "PLAN-1",
                "plan_hash": review_gate.plan_hash(ws),
                "status": "PASS",
                "reviewer": "claude",
                "reviewer_role": "architecture",
                "timestamp": ts,
                "reviewed_work_orders": [
                    {"id": "WO-001", "subject_hash": review_gate.subject_hash(ws, "WO-001", wo1_data)}
                ],
                "acceptance_criteria": [{"id": "AC-1", "description": "Add", "outcome": "PASS", "evidence": "pytest"}],
                "evidence": [{"kind": "test", "command": "pytest", "result": "1 passed", "passed": True}],
                "findings": [],
                "required_actions": [],
                "attempt": 1,
                "summary": summary,
            },
        )

    _write_final_pass("2026-01-01T00:00:01+00:00", "Looks good")

    res1 = sup.advance(state)
    assert res1 == AdvanceResult.WAITING_FOR_OPERATION
    assert state.phase == Phase.FINAL_REVIEW
    assert state.final_review_rounds == 0
    archives = list((ws / ".sync" / "reviews" / "final").glob(f"{state.run_id}-*.json"))
    assert any("stale-after-release-block" in p.name for p in archives)
    assert not any("rejected" in p.name for p in archives)

    # Now fresh PASS verdict written at T=10s (after the T=5s release block) advances to PRODUCT_READY.
    op2_id = state.final_review_operation_id
    assert op2_id is not None
    mgr.complete_operation(op2_id, "COMPLETED", {"status": "completed"})
    _write_final_pass("2026-01-01T00:00:10+00:00", "Verified post-block")

    res2 = sup.advance(state)
    assert res2 == AdvanceResult.TRANSITIONED
    assert state.phase == Phase.PRODUCT_READY
    assert state.final_review_rounds == 0


def test_release_gate_deps_validation_overlaps_readme_revalidation_and_stranded_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Release gate resolves canonical deps, allows sequential VALIDATION passes, revalidates README.md, and cleans stranded WOs."""
    ws = tmp_path / "ws_release_reconcile"
    ws.mkdir(parents=True)
    ensure_workspace_protocol_scaffolding(ws)
    ensure_canonical_tree(ws)
    monkeypatch.setattr(review_gate, "run_stack_appropriate_verifier", lambda *_a, **_k: (True, "ok", []))

    (ws / "PLAN.md").write_text(
        "# Plan\n\n## Milestones\n- [x] M1: Core & Docs\n\n## Acceptance Criteria\n- App runs cleanly\n",
        encoding="utf-8",
    )
    (ws / "VERSION.md").write_text("0.1.0\n", encoding="utf-8")
    (ws / "CHANGELOG.md").write_text("# Changelog\n\n- Initial release\n", encoding="utf-8")
    (ws / "src").mkdir(parents=True, exist_ok=True)
    (ws / "src" / "app.py").write_text("def run() -> int:\n    return 1\n", encoding="utf-8")
    (ws / "tests").mkdir(parents=True, exist_ok=True)
    (ws / "tests" / "test_app.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    readme_v1 = "# Pocket Tasks\n\nInitial docs for the CLI app.\n"
    readme_v2 = "# Pocket Tasks\n\nUpdated installation and usage examples.\n"
    (ws / "README.md").write_text(readme_v1, encoding="utf-8")

    # WO-002 completed & pruned earlier, certified via QA PASS + applied recovery decision.
    qa_dir = ws / ".sync" / "reviews" / "qa"
    qa_dir.mkdir(parents=True, exist_ok=True)
    wo2_data = {
        "id": "WO-002",
        "type": "FEATURE",
        "deliverable": {"type": "code", "path": "src/app.py"},
        "acceptance_criteria": [],
        "tasks": [],
        "dependencies": [],
    }
    (qa_dir / "WO-002.json").write_text(
        json.dumps(
            {
                "schema": review_gate.QA_VERDICT_SCHEMA,
                "work_order_id": "WO-002",
                "revision": 1,
                "reviewer": "gemma",
                "reviewer_role": "qa",
                "verdict": "PASS",
                "subject_hash": review_gate.subject_hash(ws, "WO-002", wo2_data),
                "criteria": [{"id": "AC-1", "description": "App runs cleanly", "outcome": "PASS", "evidence": "pytest"}],
                "evidence": [{"kind": "test", "command": "pytest -q", "result": "1 passed", "passed": True}],
                "findings": [],
                "required_actions": [],
                "timestamp": "2026-01-01T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )

    # WO-003 depends on pruned WO-002.
    wo3_path = _write_wo(ws, "COMPLETED", "WO-003", deliverable_path="src/app.py", dependencies=["WO-002"])
    _write_contract(ws, "WO-003", extra_allow=["src/app.py"])
    wo3_data = yaml.safe_load(wo3_path.read_text(encoding="utf-8"))
    wo3_data["acceptance_criteria"] = ["App runs cleanly"]
    wo3_data["completion"] = {"deliverable_hashes": {"src/app.py": sha256_file(ws / "src" / "app.py")}}
    wo3_path.write_text(yaml.safe_dump(wo3_data, sort_keys=False), encoding="utf-8")
    (qa_dir / "WO-003.json").write_text(
        json.dumps(
            {
                "schema": review_gate.QA_VERDICT_SCHEMA,
                "work_order_id": "WO-003",
                "revision": 1,
                "reviewer": "gemma",
                "reviewer_role": "qa",
                "verdict": "PASS",
                "subject_hash": review_gate.subject_hash(ws, "WO-003", wo3_data),
                "criteria": [{"id": "AC-1", "description": "App runs cleanly", "outcome": "PASS", "evidence": "pytest"}],
                "evidence": [{"kind": "test", "command": "pytest -q", "result": "1 passed", "passed": True}],
                "findings": [],
                "required_actions": [],
                "timestamp": "2026-01-01T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )

    # WO-004 documents README.md; README.md is edited afterwards to readme_v2.
    wo4_path = _write_wo(ws, "COMPLETED", "WO-004", deliverable_path="README.md", wo_type="DOCUMENTATION")
    _write_contract(ws, "WO-004", extra_allow=["README.md"])
    wo4_data = yaml.safe_load(wo4_path.read_text(encoding="utf-8"))
    wo4_data["acceptance_criteria"] = ["README documents CLI usage"]
    wo4_data["completion"] = {"deliverable_hashes": {"README.md": sha256_file(ws / "README.md")}}
    wo4_path.write_text(yaml.safe_dump(wo4_data, sort_keys=False), encoding="utf-8")
    (qa_dir / "WO-004.json").write_text(
        json.dumps(
            {
                "schema": review_gate.QA_VERDICT_SCHEMA,
                "work_order_id": "WO-004",
                "revision": 1,
                "reviewer": "gemma",
                "reviewer_role": "qa",
                "verdict": "PASS",
                "subject_hash": review_gate.subject_hash(ws, "WO-004", wo4_data),
                "criteria": [{"id": "AC-2", "description": "README accurate", "outcome": "PASS", "evidence": "checked"}],
                "evidence": [{"kind": "test", "command": "pytest -q", "result": "1 passed", "passed": True}],
                "findings": [],
                "required_actions": [],
                "timestamp": "2026-01-01T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )

    # Sequential VALIDATION passes sharing tests/test_app.py must not trigger overlapping ownership failure.
    for val_id in ("WO-020", "WO-021"):
        val_path = _write_wo(
            ws,
            "COMPLETED",
            val_id,
            deliverable_path="tests/test_app.py",
            wo_type="VALIDATION",
            dependencies=["WO-003"],
            agent="gemma",
        )
        _write_contract(ws, val_id, agent="gemma", extra_allow=["tests/test_app.py"])
        val_data = yaml.safe_load(val_path.read_text(encoding="utf-8"))
        if val_id == "WO-021":
            val_data["title"] = "Integration & QA Verification"
        val_data["acceptance_criteria"] = ["Tests verify CLI"]
        val_data["completion"] = {
            "deliverable_hashes": {"tests/test_app.py": sha256_file(ws / "tests" / "test_app.py")}
        }
        val_path.write_text(yaml.safe_dump(val_data, sort_keys=False), encoding="utf-8")
        (qa_dir / f"{val_id}.json").write_text(
            json.dumps(
                {
                    "schema": review_gate.QA_VERDICT_SCHEMA,
                    "work_order_id": val_id,
                    "revision": 1,
                    "reviewer": "gemma",
                    "reviewer_role": "qa",
                    "verdict": "PASS",
                    "subject_hash": review_gate.subject_hash(ws, val_id, val_data),
                    "criteria": [{"id": "AC-3", "description": "Tests pass", "outcome": "PASS", "evidence": "pytest"}],
                    "evidence": [{"kind": "test", "command": "pytest -q", "result": "1 passed", "passed": True}],
                    "findings": [],
                    "required_actions": [],
                    "timestamp": "2026-01-01T00:00:00+00:00",
                }
            ),
            encoding="utf-8",
        )

    # Stranded ACTIVE Integration Review + self-cycle WO-054 + RESEARCH PLAN.md WO.
    w53 = _write_wo(ws, "ACTIVE", "WO-053", deliverable_path="", wo_type="VALIDATION", dependencies=["WO-053"])
    w53_data = yaml.safe_load(w53.read_text(encoding="utf-8"))
    w53_data["title"] = "Integration Review: verify tests"
    w53.write_text(yaml.safe_dump(w53_data, sort_keys=False), encoding="utf-8")
    _write_wo(ws, "ACTIVE", "WO-057", deliverable_path=".sync/playbook/PLAN.md", wo_type="RESEARCH")
    (ws / ".sync" / "playbook").mkdir(parents=True, exist_ok=True)
    (ws / ".sync" / "playbook" / "PLAN.md").write_text("# Playbook\n", encoding="utf-8")

    # Edit README.md post-QA to make WO-004's completion/QA evidence stale.
    (ws / "README.md").write_text(readme_v2, encoding="utf-8")

    mgr = MockSessionManager(ws)
    sup = LifecycleSupervisor(mgr)
    state = sup.start_run("run-release", "Deliver app", ws, "sess-rel")
    state.plan_id = "PLAN-1"
    state.phase = Phase.GITOPS
    state.worker_wo_ids = ["WO-003", "WO-004", "WO-020", "WO-021"]
    state.completed_wo_ids = ["WO-003", "WO-004", "WO-020", "WO-021"]
    state.integration_evidence = {"passed": True, "issues_count": 0}
    state.recovery_decisions = [{"work_order_id": "WO-002", "action": "architect_fix", "applied": True}]
    from tests.review_helpers import record_test_qa_receipt

    for qwid in ("WO-003", "WO-020", "WO-021"):
        qv = json.loads((qa_dir / f"{qwid}.json").read_text(encoding="utf-8"))
        record_test_qa_receipt(ws, qwid, qv["subject_hash"], state=state, verdict=qv)
    qv4 = json.loads((qa_dir / "WO-004.json").read_text(encoding="utf-8"))
    record_test_qa_receipt(ws, "WO-004", qv4["subject_hash"], state=state, verdict=qv4)

    # Negative guard: placeholder README.md must NOT be revalidated.
    (ws / "README.md").write_text("TODO: fill in later", encoding="utf-8")
    assert revalidate_stale_deliverables(ws, state)["revalidated"] == []

    # Restore valid README.md and run release reconciliation + doc revalidation.
    (ws / "README.md").write_text(readme_v2, encoding="utf-8")
    assert evaluate_release_readiness(ws, state).passed is False

    cleaned = sup._reconcile_stranded_review_orders(ws, state)
    assert any("WO-053" in item for item in cleaned)
    assert any("WO-057" in item for item in cleaned)
    assert "WO-002" in state.completed_wo_ids
    assert not (ws / ".sync" / "work-orders" / "ACTIVE" / "WO-053.yaml").exists()
    assert (ws / ".sync" / "work-orders" / "CANCELLED" / "WO-053.yaml").exists()
    assert (ws / ".sync" / "work-orders" / "COMPLETED" / "WO-057.yaml").exists()

    reval = revalidate_stale_deliverables(ws, state)
    assert "WO-004:README.md" in reval["revalidated"]
    wo4_after = yaml.safe_load((ws / ".sync" / "work-orders" / "COMPLETED" / "WO-004.yaml").read_text(encoding="utf-8"))
    assert wo4_after["completion"]["deliverable_hashes"]["README.md"] == sha256_file(ws / "README.md")
    qv4_fresh = json.loads((qa_dir / "WO-004.json").read_text(encoding="utf-8"))
    record_test_qa_receipt(ws, "WO-004", qv4_fresh["subject_hash"], state=state, verdict=qv4_fresh)

    # Persist final Architect verdict covering current subject hashes; release gate must now pass!
    required = review_gate.required_wo_ids_for_run(state, ws)
    review_gate.persist_final_verdict(
        ws,
        {
            "schema": review_gate.FINAL_REVIEW_SCHEMA,
            "run_id": state.run_id,
            "plan_id": "PLAN-1",
            "plan_hash": review_gate.plan_hash(ws),
            "status": "PASS",
            "reviewer": "claude",
            "reviewer_role": "architecture",
            "timestamp": "2026-01-01T00:00:10+00:00",
            "reviewed_work_orders": [
                {"id": w_id, "subject_hash": review_gate.subject_hash(ws, w_id)}
                for w_id in required
            ],
            "acceptance_criteria": [{"id": "AC-1", "description": "App runs cleanly", "outcome": "PASS", "evidence": "pytest"}],
            "evidence": [{"kind": "test", "command": "pytest -q", "result": "1 passed", "passed": True}],
            "findings": [],
            "required_actions": [],
            "attempt": 1,
            "summary": "Verified",
        },
    )
    decision = evaluate_release_readiness(ws, state)
    assert decision.passed is True, decision.issues
