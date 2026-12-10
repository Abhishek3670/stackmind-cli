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


# ─── Fix 6 & 7: Implied Parent Dir Exclusion & Upstream Timeout/Degraded Resilience ──


def test_post_turn_gates_ignore_implied_parent_dir_from_flat_file_heal(tmp_path: Path):
    import pytest
    from validators.harness.contract_gate import verify_post_execution as cg_verify_post
    from validators.harness.contract_validation import verify_post_execution as cv_verify_post
    from validators.knowledge.contract import ContractAccessDenied

    contracts_dir = tmp_path / ".sync" / "contracts"
    contracts_dir.mkdir(parents=True, exist_ok=True)
    # Authoritative root still has flat 0-byte file `public` before scratch merge-back.
    (tmp_path / "public").write_text("", encoding="utf-8")

    (contracts_dir / "WO-112.yaml").write_text(
        yaml.safe_dump({
            "schema_version": 1,
            "agent_id": "gemini",
            "work_order": "WO-112",
            "identity": {"role": "frontend", "reports_to": "claude"},
            "scope": {"allow": [{"module": "public/sw.js"}], "deny": [], "write": "read-write"},
            "budget": {"max_files_touched": 1, "max_tokens": 10000},
        }),
        encoding="utf-8",
    )
    task = type("FakeTask", (), {"work_order_id": "WO-112", "role": "frontend", "deliverable_path": "public/sw.js"})()
    decision = type("FakeDecision", (), {"status": "completed", "modified_files": ["public/sw.js"]})()

    # Scratch workspace unlinked flat `public` and wrote `public/sw.js`, so git diff reports both.
    cg_verify_post(tmp_path, "gemini", task, decision, observed_files=["public", "public/sw.js"])
    cv_verify_post(tmp_path, "gemini", task, decision, observed_files=["public", "public/sw.js"])

    # Direct modification to `public` alone (with no child path) must still be rejected.
    with pytest.raises(ContractAccessDenied):
        cg_verify_post(tmp_path, "gemini", task, decision, observed_files=["public"])
    with pytest.raises(ContractAccessDenied):
        cv_verify_post(tmp_path, "gemini", task, decision, observed_files=["public"])


def test_first_chunk_timeout_and_degraded_function_transient_resilience(monkeypatch, tmp_path: Path):
    import io
    import json
    import urllib.error
    import urllib.request
    from validators.kernel.providers import adapter as adapter_mod
    from validators.kernel.providers import gateway as gateway_mod
    from validators.kernel.providers.adapter import OpenAICompatibleAdapter
    from validators.kernel.daemon.supervisor.core import LifecycleSupervisor
    from validators.kernel.daemon.supervisor.models import AdvanceResult, Phase, RunState

    assert gateway_mod.DEFAULT_STREAM_FIRST_CHUNK_TIMEOUT == 180.0

    # Adapter retries HTTP 400 "DEGRADED function cannot be invoked" with bounded backoff.
    attempts = {"count": 0}
    monkeypatch.setattr(adapter_mod.time, "sleep", lambda _secs: None)

    class _FakeResp:
        def read(self) -> bytes:
            return json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    def _fake_urlopen(_req, timeout=None):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise urllib.error.HTTPError(
                url="https://example.test/v1/chat/completions",
                code=400,
                msg="Bad Request",
                hdrs={},
                fp=io.BytesIO(b"Function id '948fe171': DEGRADED function cannot be invoked"),
            )
        return _FakeResp()

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    client = OpenAICompatibleAdapter(base_url="https://example.test/v1", api_key="test-key", model="test-model")
    resp = client._execute_request({"model": "test-model", "messages": []}, stream=False, timeout=10, cancellation_token=None)
    assert attempts["count"] == 2
    assert json.loads(resp.read().decode("utf-8"))["choices"][0]["message"]["content"] == "ok"

    # Supervisor treats DEGRADED function failures as transient without burning authoring_repair_attempts.
    from validators.kernel.daemon.supervisor import recovery as recovery_mod
    monkeypatch.setattr(recovery_mod.time, "sleep", lambda _secs: None)

    sup = LifecycleSupervisor.__new__(LifecycleSupervisor)
    state = RunState(
        run_id="run-degraded",
        product_goal="Test goal",
        session_id="sess-degraded",
        workspace=str(tmp_path),
        phase=Phase.ARCHITECT_REPAIR,
        authoring_repair_attempts=0,
        max_authoring_repairs=3,
        architect_repair_operation_id="op-fail-1",
        repair_context={"source": "authoring"},
    )
    sup._get_operation = lambda _op_id: {
        "operation_id": "op-fail-1",
        "status": "FAILED",
        "error": "[400] Function id '948fe171': DEGRADED function cannot be invoked",
        "result": {},
    }
    sup._dispatch_repair_turn = lambda _st, _ws: {"operation_id": "op-retry-2"}
    sup._transition = lambda st, ph: setattr(st, "phase", ph)

    res = sup._advance_architect_repair(state)
    assert res == AdvanceResult.WAITING_FOR_OPERATION
    assert state.authoring_repair_attempts == 0
    assert state.repair_context["transient_error_attempts"] == 1
    assert state.architect_repair_operation_id == "op-retry-2"

    # handle_invalid_turn_output also spares DEGRADED function until transient cap is reached.
    state.phase = Phase.AUTHORING
    state.global_turn_budget = 20
    sup._sync_budget_file = lambda _st: None
    inv_res = sup.handle_invalid_turn_output(
        state,
        role="architecture",
        error_type="PROVIDER_ERROR",
        raw_output="Function id '948fe171': DEGRADED function cannot be invoked",
    )
    assert inv_res == AdvanceResult.TRANSITIONED
    assert state.authoring_repair_attempts == 0
    assert state.repair_context["transient_error_attempts"] == 2


def test_staging_and_commit_heal_flat_file_ancestors(tmp_path: Path):
    from validators.harness.runner.staging import copy_workspace_for_staging
    from validators.harness.runner.verification import _VerificationMixin

    auth_root = tmp_path / "authoritative"
    (auth_root / "src").mkdir(parents=True)
    (auth_root / "src" / "frontend").write_text("# placeholder file\n", encoding="utf-8")

    scratch_root = tmp_path / "scratch"
    (scratch_root / "src" / "frontend" / "assets" / "js" / "modules").mkdir(parents=True)
    store_content = "export const DB_NAME = 'StackMindDB';\n"
    (scratch_root / "src" / "frontend" / "assets" / "js" / "modules" / "store.js").write_text(
        store_content, encoding="utf-8"
    )

    # 1. Staging overlay: authoritative copied first (src/frontend is a file), then scratch
    # (src/frontend is now a directory) overlaid on top must not raise WinError 183 / FileExistsError.
    staged_root = tmp_path / "staged"
    copy_workspace_for_staging(auth_root, staged_root)
    assert (staged_root / "src" / "frontend").is_file()
    copy_workspace_for_staging(scratch_root, staged_root, extra_ignore_patterns=(".sync",))
    assert (staged_root / "src" / "frontend").is_dir()
    assert (staged_root / "src" / "frontend" / "assets" / "js" / "modules" / "store.js").read_text(encoding="utf-8") == store_content

    # 2. Live write-back: _apply_verified_workspace_diff must also unlink flat placeholder
    # ancestors on authoritative root and skip directory entries in diff.deleted safely.
    class _FakeRunner(_VerificationMixin):
        def __init__(self, project_path: Path):
            self.project_path = project_path
            self._synced = False

        def _sync_index_and_tree_yaml(self, _path: Path) -> None:
            self._synced = True

    diff = type(
        "FakeDiff",
        (),
        {
            "added": ["src/frontend/assets/js/modules/store.js"],
            "modified": [],
            "deleted": ["src/frontend"],
        },
    )()
    runner = _FakeRunner(auth_root)
    runner._apply_verified_workspace_diff(staged_root, diff)

    assert runner._synced
    assert (auth_root / "src" / "frontend").is_dir()
    assert (auth_root / "src" / "frontend" / "assets" / "js" / "modules" / "store.js").read_text(encoding="utf-8") == store_content


def test_sandbox_memory_headroom_and_node_modules_resolution(monkeypatch, tmp_path: Path):
    import os
    from validators.kernel import sandbox as sandbox_mod
    from validators.kernel.sandbox import ProcessSandbox
    from validators.kernel.workspace import ScratchWorkspace, WorkspaceEscapeError

    assert sandbox_mod.DEFAULT_MEMORY_LIMIT_BYTES == 4096 * 1024 * 1024
    monkeypatch.setenv("STACKMIND_SANDBOX_MEMORY_MB", "2048")
    assert sandbox_mod._default_memory_limit_bytes() == 2048 * 1024 * 1024

    auth_root = tmp_path / "node_project"
    nm_bin = auth_root / "node_modules" / ".bin"
    pkg_dir = auth_root / "node_modules" / "vite"
    nm_bin.mkdir(parents=True)
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "package.json").write_text('{"name":"vite"}', encoding="utf-8")

    ws = ScratchWorkspace.create(auth_root, "node-test")
    sb = ProcessSandbox(ws)
    child_env = sb._child_env()
    path_key = next(k for k in child_env if k.upper() == "PATH")
    assert str(nm_bin) in child_env[path_key].split(os.pathsep)
    assert str(auth_root / "node_modules") in child_env.get("NODE_PATH", "").split(os.pathsep)

    # Scratch must never create a live node_modules junction/symlink into authoritative_root.
    assert not os.path.lexists(ws.root / "node_modules")

    # Python 3.10+ safe_rmtree backstop must never descend into detected reparse points.
    from validators.kernel import turn_snapshot as ts_mod
    from validators.kernel.workspace import safe_rmtree
    target_dir = tmp_path / "protected_target"
    target_dir.mkdir()
    protected_file = target_dir / "keep.txt"
    protected_file.write_text("do not delete", encoding="utf-8")
    cleanup_dir = tmp_path / "cleanup_parent"
    fake_junction = cleanup_dir / "node_modules"
    fake_junction.mkdir(parents=True)
    # Put a sentinel file inside fake_junction that os.walk would fail to remove via rmdir;
    # instead verify os.rmdir (unlinking the empty reparse dir without walking children) is called
    # and does not recurse into flagged reparse paths.
    removed_rp: list[str] = []
    orig_rp = ts_mod.is_reparse_point
    monkeypatch.setattr(
        ts_mod,
        "is_reparse_point",
        lambda p: (Path(p).resolve() == fake_junction.resolve()) or orig_rp(p),
    )
    orig_walk_file = target_dir / "keep.txt"
    safe_rmtree(cleanup_dir)
    assert not cleanup_dir.exists()
    assert orig_walk_file.is_file()

    import pytest
    with pytest.raises(WorkspaceEscapeError):
        ws.path_for("node_modules/../../outside.txt")


def test_final_review_does_not_synthesize_missing_verdict(tmp_path: Path):
    from validators.harness import review_gate
    from validators.kernel.daemon.supervisor.core import LifecycleSupervisor
    from validators.kernel.daemon.supervisor.models import AdvanceResult, Phase, RunState

    ws = tmp_path / "ws"
    (ws / ".sync" / "work-orders" / "COMPLETED").mkdir(parents=True, exist_ok=True)
    (ws / ".sync" / "reviews" / "final").mkdir(parents=True, exist_ok=True)
    (ws / ".sync" / "PLAN.md").write_text("# Plan\n", encoding="utf-8")

    sup = LifecycleSupervisor.__new__(LifecycleSupervisor)
    sup._get_operation = lambda _op_id: {
        "operation_id": "op-final-1",
        "status": "COMPLETED",
        "result": {"status": "completed"},
    }
    sup._transition = lambda st, ph, **_kw: setattr(st, "phase", ph)
    sup._dispatch_final_review = lambda _st, _ws, _req, _rep: AdvanceResult.WAITING_FOR_OPERATION

    class _FakeReport:
        passed = True
        reasons = []
        plan_hash_value = "abc"
        missing_wo_ids = []
        blocked_wo_ids = []
        qa_failures = []

    orig_gate = review_gate.evaluate_final_acceptance
    orig_req = review_gate.required_wo_ids_for_run
    review_gate.evaluate_final_acceptance = lambda *_a, **_kw: _FakeReport()
    review_gate.required_wo_ids_for_run = lambda *_a, **_kw: ["WO-001"]
    try:
        state = RunState(
            run_id="run-no-synth",
            product_goal="Goal",
            session_id="sess-no-synth",
            workspace=str(ws),
            phase=Phase.FINAL_REVIEW,
            final_review_operation_id="op-final-1",
            final_review_rounds=2,
            max_final_review_rounds=2,
        )
        res = sup._advance_final_review(state)
    finally:
        review_gate.evaluate_final_acceptance = orig_gate
        review_gate.required_wo_ids_for_run = orig_req

    assert res == AdvanceResult.WAITING_FOR_HUMAN
    assert state.phase == Phase.WAITING_FOR_HUMAN
    assert "FINAL_REVIEW_MISSING_VERDICT" in str(state.error)
    assert review_gate.load_final_verdict(ws, "run-no-synth") is None
