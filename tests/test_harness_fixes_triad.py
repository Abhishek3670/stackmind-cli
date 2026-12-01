"""Unit tests for the three harness fixes in StackMind:
1. Native make_directory tool & ancestor flat-file auto-healing in write_file.
2. Cross-turn error-fingerprint circuit breaker preventing retry doom-loops.
3. Plan-time role and contract linter ensuring the Architect (claude) is never
   assigned to implement code deliverables.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
import pytest
import yaml

from validators.kernel.boundary import RuntimeBoundary
from validators.kernel.contract import ContractNormalizer
from validators.kernel.identity import AuthorizationPolicy, get_role_policy
from validators.kernel.operations import OperationJournal, OperationType
from validators.kernel.providers.gateway import STANDARD_KERNEL_TOOLS
from validators.kernel.tools import ToolGateway
from validators.kernel.workspace import ScratchWorkspace
from validators.kernel.daemon.supervisor.models import RunState
from validators.kernel.daemon.supervisor.recovery import (
    _compute_error_fingerprint,
    _RecoveryMixin,
)
from validators.harness.authoring_compiler import compile_authoring_artifacts
from validators.kernel.daemon.authoring import synthesize_child_work_orders


# ─── Fixtures & Helpers ──────────────────────────────────────────────────


def _setup_gateway(tmp_path: Path, role: str = "codex") -> tuple[ToolGateway, ScratchWorkspace]:
    authoritative = tmp_path / "authoritative"
    ws_dir = tmp_path / "scratch"
    authoritative.mkdir(parents=True, exist_ok=True)
    ws_dir.mkdir(parents=True, exist_ok=True)

    contract = ContractNormalizer.normalize({
        "agent_id": role,
        "work_order": "WO-001",
        "scope": {"allow": ["*"], "deny": [], "write": "read-write"},
        "budget": {"max_tokens": 10000, "max_tool_calls": 20, "max_turns": 10},
    })
    boundary = RuntimeBoundary(OperationJournal())
    policy = AuthorizationPolicy.permit(
        f"policy-{role}",
        (
            OperationType.READ_FILE.value,
            OperationType.WRITE_FILE.value,
            OperationType.EDIT_FILE.value,
            OperationType.MAKE_DIRECTORY.value,
        ),
    )
    workspace = ScratchWorkspace(authoritative_root=authoritative, root=ws_dir, attempt_id="test-attempt-1")
    gateway = ToolGateway(
        workspace=workspace,
        boundary=boundary,
        contract=contract,
        policy=policy,
        session_id="test-session-1",
        attempt_id="test-attempt-1",
        actor_id=role,
        provider_id="mock",
    )
    return gateway, workspace


def _make_state(tmp_path: Path, session_id: str = "sess-1") -> RunState:
    return RunState(
        run_id="run-1",
        product_goal="test-product",
        workspace=str(tmp_path),
        session_id=session_id,
    )


# ─── Fix 1: Directory Tooling & Flat-File Auto-Healing ─────────────────────


def test_standard_kernel_tools_includes_make_directory():
    names = {t.name for t in STANDARD_KERNEL_TOOLS}
    assert "make_directory" in names


def test_identity_policy_authorizes_make_directory():
    for role in ("architect", "backend", "frontend", "qa", "gitops"):
        pol = get_role_policy(role)
        assert pol.permits(OperationType.MAKE_DIRECTORY.value) is True


def test_make_directory_creates_dir_and_gitkeep(tmp_path: Path):
    gateway, ws = _setup_gateway(tmp_path)
    res = gateway.make_directory("src/frontend/assets")
    assert res["status"] == "success"
    target_dir = ws.root / "src" / "frontend" / "assets"
    assert target_dir.is_dir()
    assert (target_dir / ".gitkeep").is_file()


def test_make_directory_aliases(tmp_path: Path):
    gateway, ws = _setup_gateway(tmp_path)
    res1 = gateway.mkdir("src/backend/api")
    assert res1["status"] == "success"
    assert (ws.root / "src" / "backend" / "api").is_dir()

    res2 = gateway.create_directory("src/backend/models")
    assert res2["status"] == "success"
    assert (ws.root / "src" / "backend" / "models").is_dir()


def test_write_file_auto_heals_ancestor_flat_file_collision(tmp_path: Path):
    gateway, ws = _setup_gateway(tmp_path)
    # Simulate codex writing a flat text file at src/frontend
    flat_ancestor = ws.root / "src" / "frontend"
    flat_ancestor.parent.mkdir(parents=True, exist_ok=True)
    flat_ancestor.write_text("// frontend directory placeholder", encoding="utf-8")
    assert flat_ancestor.is_file()

    # Gemini writes a child file inside src/frontend/assets/js/modules/api.js
    gateway.write_file("src/frontend/assets/js/modules/api.js", "export const api = {};")
    assert (ws.root / "src" / "frontend").is_dir()
    child_file = ws.root / "src" / "frontend" / "assets" / "js" / "modules" / "api.js"
    assert child_file.is_file()
    assert child_file.read_text(encoding="utf-8") == "export const api = {};"


def test_write_file_trailing_slash_creates_directory(tmp_path: Path):
    gateway, ws = _setup_gateway(tmp_path)
    gateway.write_file("src/frontend/assets/js/modules/", "")
    target_dir = ws.root / "src" / "frontend" / "assets" / "js" / "modules"
    assert target_dir.is_dir()
    assert (target_dir / ".gitkeep").is_file()


# ─── Fix 2: Cross-Turn Error-Fingerprint Circuit Breaker ───────────────────


def test_compute_error_fingerprint_deterministic():
    evidence1 = {"failure_code": "NOT_A_DIR", "error": "Not a directory: W:\\Aatish\\Stuff\\clean_test\\src\\frontend"}
    evidence2 = {"failure_code": "NOT_A_DIR", "error": "Not a directory: W:\\Aatish\\Stuff\\clean_test\\src\\frontend"}
    fp1 = _compute_error_fingerprint("WO-006", evidence1, "")
    fp2 = _compute_error_fingerprint("WO-006", evidence2, "")
    assert isinstance(fp1, str)
    assert fp1 == fp2
    assert "WO-006:NOT_A_DIR:" in fp1


def test_error_fingerprint_serialization_in_runstate(tmp_path: Path):
    state = _make_state(tmp_path)
    state.error_fingerprints["fp-abc-123"] = 2
    d = state.to_dict()
    assert d["error_fingerprints"] == {"fp-abc-123": 2}

    restored = RunState.from_dict(d)
    assert restored.error_fingerprints == {"fp-abc-123": 2}


def test_circuit_breaker_active_warning_in_prompt(tmp_path: Path):
    state = _make_state(tmp_path)
    evidence = {"failure_code": "NOT_A_DIRECTORY", "error": "FileExistsError: [WinError 183] Cannot create a file"}
    fp = _compute_error_fingerprint("WO-006", evidence, "")
    state.error_fingerprints[fp] = 2  # Already failed twice across turns

    recovery = _RecoveryMixin()
    prompt = recovery._recovery_decision_prompt(
        state=state,
        wo_id="WO-006",
        evidence=evidence,
        corrective=None,
    )
    assert "CIRCUIT BREAKER ACTIVE" in prompt
    assert fp in prompt
    assert "CANNOT select 'retry_unchanged' or set 'transient: true'" in prompt


def test_circuit_breaker_rejects_retry_unchanged_and_transient_true(tmp_path: Path):
    state = _make_state(tmp_path)
    evidence = {"failure_code": "NOT_A_DIRECTORY", "error": "FileExistsError: [WinError 183] Cannot create a file"}
    fp = _compute_error_fingerprint("WO-006", evidence, "")
    state.worker_blockers["WO-006"] = evidence
    state.error_fingerprints[fp] = 2

    recovery = _RecoveryMixin()
    payload = {
        "work_order": "WO-006",
        "action": "retry_unchanged",
        "transient": True,
        "reason": "maybe it works now",
    }
    decision, err = recovery._load_recovery_decision(
        ws=tmp_path,
        wo_id="WO-006",
        result={"summary": json.dumps(payload)},
        state=state,
    )
    assert decision is None
    assert err is not None
    assert "Circuit breaker tripped" in err


def test_circuit_breaker_allows_structural_recovery(tmp_path: Path):
    state = _make_state(tmp_path)
    evidence = {"failure_code": "NOT_A_DIRECTORY", "error": "FileExistsError: [WinError 183] Cannot create a file"}
    fp = _compute_error_fingerprint("WO-006", evidence, "")
    state.worker_blockers["WO-006"] = evidence
    state.error_fingerprints[fp] = 2

    recovery = _RecoveryMixin()
    payload = {
        "work_order": "WO-006",
        "action": "architect_fix",
        "transient": False,
        "reason": "Re-architecting work orders to fix flat file collision",
    }
    decision, err = recovery._load_recovery_decision(
        ws=tmp_path,
        wo_id="WO-006",
        result={"summary": json.dumps(payload)},
        state=state,
    )
    assert err is None
    assert decision is not None
    assert decision["action"] == "architect_fix"
    assert decision["transient"] is False


# ─── Fix 3: Plan-Time Role & Contract Linter ──────────────────────────────


def test_authoring_compiler_normalizes_claude_frontend_work_order(tmp_path: Path):
    active_dir = tmp_path / ".sync" / "work-orders" / "ACTIVE"
    contracts_dir = tmp_path / ".sync" / "contracts"
    active_dir.mkdir(parents=True, exist_ok=True)
    contracts_dir.mkdir(parents=True, exist_ok=True)

    wo_file = active_dir / "WO-006.yaml"
    wo_data = {
        "id": "WO-006",
        "type": "FEATURE",
        "title": "Frontend JS modules",
        "status": "ACTIVE",
        "priority": "P1",
        "assigned_agents": ["claude"],  # Misassigned to architect
        "dependencies": [],
        "deliverable": {"type": "code", "path": "src/frontend/assets/js/modules/api.js"},
        "description": "Create frontend modules",
    }
    wo_file.write_text(yaml.safe_dump(wo_data), encoding="utf-8")

    c_file = contracts_dir / "WO-006.yaml"
    c_data = {
        "agent_id": "claude",
        "work_order": "WO-006",
        "scope": {"allow": [{"module": "src/frontend/**"}], "write": "read-write"},
        "budget": {"max_tokens": 10000, "max_tool_calls": 20, "max_turns": 10},
    }
    c_file.write_text(yaml.safe_dump(c_data), encoding="utf-8")

    compile_authoring_artifacts(tmp_path, None)

    saved_wo = yaml.safe_load(wo_file.read_text(encoding="utf-8"))
    assert saved_wo["assigned_agents"] == ["gemini"]

    saved_c = yaml.safe_load(c_file.read_text(encoding="utf-8"))
    assert saved_c["agent_id"] == "gemini"


def test_authoring_compiler_normalizes_claude_backend_work_order(tmp_path: Path):
    active_dir = tmp_path / ".sync" / "work-orders" / "ACTIVE"
    contracts_dir = tmp_path / ".sync" / "contracts"
    active_dir.mkdir(parents=True, exist_ok=True)
    contracts_dir.mkdir(parents=True, exist_ok=True)

    wo_file = active_dir / "WO-002.yaml"
    wo_data = {
        "id": "WO-002",
        "type": "FEATURE",
        "title": "Backend API server",
        "status": "ACTIVE",
        "priority": "P1",
        "assigned_agents": ["claude"],
        "dependencies": [],
        "deliverable": {"type": "code", "path": "src/backend/server.py"},
        "description": "Create server",
    }
    wo_file.write_text(yaml.safe_dump(wo_data), encoding="utf-8")

    compile_authoring_artifacts(tmp_path, None)

    saved_wo = yaml.safe_load(wo_file.read_text(encoding="utf-8"))
    assert saved_wo["assigned_agents"] == ["codex"]


def test_authoring_daemon_normalizes_architect_assignments(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    (ws / ".sync" / "work-orders" / "ACTIVE").mkdir(parents=True, exist_ok=True)
    (ws / ".sync" / "contracts").mkdir(parents=True, exist_ok=True)

    proposed = [
        {
            "id": "WO-006",
            "type": "FEATURE",
            "title": "Frontend Components",
            "description": "Implement UI components",
            "assigned_agents": ["claude"],  # Architect accidentally assigned
            "deliverable": {"type": "code", "path": "src/frontend/components/nav.js"},
        }
    ]

    records = synthesize_child_work_orders(ws, plan={"metadata": {"work_orders": proposed}})
    assert len(records) == 1
    assert records[0]["assigned_agents"] == ["gemini"]


# ─── Fix 4 & 5: Completed Work Order Lock Release & Polyglot QA Tests ─────


def test_completed_work_orders_do_not_lock_deliverables_in_post_turn_gates(tmp_path: Path):
    from validators.harness.contract_gate import (
        _collect_peer_owned_deliverables as cg_collect,
        verify_post_execution as cg_verify_post,
    )
    from validators.harness.contract_validation import (
        _collect_peer_owned_deliverables as cv_collect,
        verify_post_execution as cv_verify_post,
    )

    comp_dir = tmp_path / ".sync" / "work-orders" / "COMPLETED"
    active_dir = tmp_path / ".sync" / "work-orders" / "ACTIVE"
    contracts_dir = tmp_path / ".sync" / "contracts"
    comp_dir.mkdir(parents=True, exist_ok=True)
    active_dir.mkdir(parents=True, exist_ok=True)
    contracts_dir.mkdir(parents=True, exist_ok=True)

    # WO-001 completed by frontend (gemini) creating src/app.js
    (comp_dir / "WO-001.yaml").write_text(
        yaml.safe_dump({
            "id": "WO-001",
            "status": "COMPLETED",
            "assigned_agents": ["gemini"],
            "deliverable": {"type": "code", "path": "src/app.js"},
        }),
        encoding="utf-8",
    )
    # WO-003 active by another peer owning src/other.css
    (active_dir / "WO-003.yaml").write_text(
        yaml.safe_dump({
            "id": "WO-003",
            "status": "ACTIVE",
            "assigned_agents": ["gemini"],
            "deliverable": {"type": "code", "path": "src/other.css"},
        }),
        encoding="utf-8",
    )
    # WO-002 active for backend (codex) whose contract explicitly allows src/app.js
    (active_dir / "WO-002.yaml").write_text(
        yaml.safe_dump({
            "id": "WO-002",
            "status": "ACTIVE",
            "assigned_agents": ["codex"],
            "dependencies": ["WO-001"],
            "deliverable": {"type": "code", "path": "src/app.js"},
        }),
        encoding="utf-8",
    )
    (contracts_dir / "WO-002.yaml").write_text(
        yaml.safe_dump({
            "schema_version": 1,
            "agent_id": "codex",
            "work_order": "WO-002",
            "identity": {"role": "backend", "reports_to": "claude"},
            "scope": {"allow": [{"module": "src/app.js"}], "deny": [], "write": "read-write"},
            "budget": {"max_files_touched": 3, "max_tokens": 10000},
        }),
        encoding="utf-8",
    )

    owned_cg = cg_collect(tmp_path, "WO-002", "codex")
    owned_cv = cv_collect(tmp_path, "WO-002", "codex")
    assert owned_cg == owned_cv
    assert "src/app.js" not in owned_cg
    assert "src/other.css" in owned_cg

    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "app.js").write_text("// updated by backend\n", encoding="utf-8")
    task = type("FakeTask", (), {"work_order_id": "WO-002", "role": "backend", "deliverable_path": "src/app.js"})()
    decision = type("FakeDecision", (), {"status": "completed", "modified_files": ["src/app.js"]})()

    cg_verify_post(tmp_path, "codex", task, decision, observed_files=["src/app.js"])
    cv_verify_post(tmp_path, "codex", task, decision, observed_files=["src/app.js"])


def test_qa_reconciliation_preserves_js_test_deliverable_and_readiness_detects_js(tmp_path: Path):
    from validators.kernel.daemon.authoring import reconcile_active_work_orders_with_plan
    from validators.harness.authoring_readiness import _planned_test_paths

    (tmp_path / "PLAN.md").write_text(
        "# Plan\n\n## Milestones & Roadmap\n- [ ] Milestone 7: QA Verification (Agent: gemma)\n",
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text('{"name": "app", "type": "module"}', encoding="utf-8")
    active_dir = tmp_path / ".sync" / "work-orders" / "ACTIVE"
    active_dir.mkdir(parents=True, exist_ok=True)

    wo_file = active_dir / "WO-055.yaml"
    wo_data = {
        "id": "WO-055",
        "type": "VALIDATION",
        "title": "QA Verification Suite",
        "status": "ACTIVE",
        "priority": "P1",
        "assigned_agents": ["gemma"],
        "dependencies": [],
        "milestone_id": "Milestone 7",
        "deliverable": {"type": "code", "path": "tests/test_qa_verification.js", "description": "JS QA suite"},
        "description": "Create Node.js verification test at tests/test_qa_verification.js",
        "synthesized_by": "architect_delegation",
    }
    wo_file.write_text(yaml.safe_dump(wo_data, sort_keys=False), encoding="utf-8")

    reconcile_active_work_orders_with_plan(tmp_path)

    saved = yaml.safe_load(wo_file.read_text(encoding="utf-8"))
    assert saved["deliverable"]["path"] == "tests/test_qa_verification.js"
    assert "tests/test_qa_verification.js" in _planned_test_paths(saved)

    # Also verify doc deliverable in a Node.js project normalizes to .js from description
    wo_doc = {
        "id": "WO-055",
        "type": "VALIDATION",
        "title": "QA Report",
        "status": "ACTIVE",
        "priority": "P1",
        "assigned_agents": ["gemma"],
        "dependencies": [],
        "milestone_id": "Milestone 7",
        "deliverable": {"type": "doc", "path": "tests/report.md"},
        "description": "Write test suite at tests/api.test.js",
        "synthesized_by": "architect_delegation",
    }
    wo_file.write_text(yaml.safe_dump(wo_doc, sort_keys=False), encoding="utf-8")
    reconcile_active_work_orders_with_plan(tmp_path)
    saved_doc = yaml.safe_load(wo_file.read_text(encoding="utf-8"))
    assert saved_doc["deliverable"]["path"] == "tests/api.test.js"
    assert "tests/api.test.js" in _planned_test_paths(saved_doc)
