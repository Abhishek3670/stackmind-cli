"""Tests for Phase 2 recovery semantics, change-aware BLOCKED auto-resume, and shadow/enforce strict gates."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml


def test_turn_timeout_marks_blocked_timeout_not_cancelled_and_stays_required(tmp_path: Path):
    from validators.harness import review_gate
    from validators.kernel.daemon.manager import SessionManager
    from validators.kernel.daemon.storage import DaemonStorage
    from validators.kernel.daemon.supervisor.core import LifecycleSupervisor
    from validators.kernel.daemon.supervisor.models import Phase, RunState
    from validators.kernel.work_order_ops import heal_work_order_graph

    ws = tmp_path / "ws"
    active_dir = ws / ".sync" / "work-orders" / "ACTIVE"
    active_dir.mkdir(parents=True, exist_ok=True)
    (ws / ".sync" / "work-orders" / "COMPLETED").mkdir(parents=True, exist_ok=True)

    (active_dir / "WO-001.yaml").write_text(
        yaml.safe_dump({
            "id": "WO-001",
            "title": "API module",
            "status": "ACTIVE",
            "assigned_agents": ["backend"],
            "dependencies": [],
            "deliverable": {"type": "code", "path": "src/api.js"},
        }),
        encoding="utf-8",
    )
    (active_dir / "WO-002.yaml").write_text(
        yaml.safe_dump({
            "id": "WO-002",
            "title": "UI module",
            "status": "ACTIVE",
            "assigned_agents": ["frontend"],
            "dependencies": ["WO-001"],
            "deliverable": {"type": "code", "path": "src/ui.js"},
        }),
        encoding="utf-8",
    )

    mgr = SessionManager(DaemonStorage(tmp_path / "daemon.json"))
    sess = mgr.create_session("codex", "openai", {}, str(ws))
    _cancel, op_id = mgr.begin_operation(sess["session_id"], "turn")
    mgr._sessions[sess["session_id"]]["journal"][-1]["work_order_id"] = "WO-001"

    sup = LifecycleSupervisor(mgr)
    state = RunState(
        run_id="run-to",
        product_goal="Goal",
        workspace=str(ws),
        session_id=sess["session_id"],
        phase=Phase.EXECUTING,
        executing_wo_id="WO-001",
        worker_wo_ids=["WO-001", "WO-002"],
        max_worker_retries=1,
    )
    sup._transition(state, Phase.EXECUTING)

    sup._handle_turn_timeout(state)

    wo1 = yaml.safe_load((active_dir / "WO-001.yaml").read_text(encoding="utf-8"))
    assert wo1["status"] == "BLOCKED"
    assert "BLOCKED_TIMEOUT" in str(wo1.get("blocked_reason", ""))
    assert "cancellation_reason" not in wo1

    from cli.validate import WORK_ORDER_ALLOWED_STATUSES
    schema = json.loads((Path(__file__).resolve().parents[1] / "schemas" / "work-order.schema.json").read_text(encoding="utf-8"))
    assert wo1["status"] in schema["properties"]["status"]["enum"]
    assert wo1["status"] in WORK_ORDER_ALLOWED_STATUSES["ACTIVE"]

    # Graph self-healing must NOT prune dependencies on a BLOCKED_TIMEOUT work order.
    heal_work_order_graph(ws)
    wo2 = yaml.safe_load((active_dir / "WO-002.yaml").read_text(encoding="utf-8"))
    assert wo2["dependencies"] == ["WO-001"]

    # Acceptance prerequisites must still require BLOCKED_TIMEOUT WO-001 even if removed from worker_wo_ids.
    state.worker_wo_ids = ["WO-002"]
    assert "WO-001" in review_gate.required_wo_ids_for_run(state, ws)


def test_laya_timeout_policy_amends_then_splits_never_cancels():
    from validators.routing.laya_adapter import LayaDecisionAdapter

    laya = LayaDecisionAdapter()
    first = laya.decide_recovery_action(
        wo_id="WO-107",
        error_message="BLOCKED_TIMEOUT: Worker turn timed out after 600.0s",
        failure_code="WORKER_TIMEOUT",
        evidence={"contract_revision": 1, "recovery_attempt": 1},
    )
    assert first["action"] == "amend_contract"
    assert first["contract_revision"] == 2

    second = laya.decide_recovery_action(
        wo_id="WO-107",
        error_message="BLOCKED_TIMEOUT: Worker turn timed out after 600.0s",
        failure_code="WORKER_TIMEOUT",
        evidence={"contract_revision": 2, "recovery_attempt": 2},
    )
    assert second["action"] == "architect_fix"
    assert "split" in second["reason"].lower()


def test_repair_work_order_targeting_completed_file_not_cancelled_by_reconcile(tmp_path: Path):
    from validators.kernel.daemon.authoring import reconcile_active_work_orders_with_plan

    active_dir = tmp_path / ".sync" / "work-orders" / "ACTIVE"
    comp_dir = tmp_path / ".sync" / "work-orders" / "COMPLETED"
    active_dir.mkdir(parents=True, exist_ok=True)
    comp_dir.mkdir(parents=True, exist_ok=True)
    (tmp_path / "PLAN.md").write_text("# Plan\n- [ ] Build UI (Agent: gemini)\n", encoding="utf-8")

    (comp_dir / "WO-081.yaml").write_text(
        yaml.safe_dump({
            "id": "WO-081",
            "status": "COMPLETED",
            "title": "Build index.html",
            "assigned_agents": ["gemini"],
            "deliverable": {"type": "code", "path": "index.html"},
        }),
        encoding="utf-8",
    )
    (active_dir / "WO-118.yaml").write_text(
        yaml.safe_dump({
            "id": "WO-118",
            "status": "ACTIVE",
            "type": "REPAIR",
            "title": "Integration fix for index.html",
            "assigned_agents": ["gemini"],
            "synthesized_by": "architect_repair",
            "dependencies": [],
            "deliverable": {"type": "code", "path": "index.html"},
        }),
        encoding="utf-8",
    )

    reconcile_active_work_orders_with_plan(tmp_path)

    saved = yaml.safe_load((active_dir / "WO-118.yaml").read_text(encoding="utf-8"))
    assert saved["status"] == "ACTIVE"
    assert "cancellation_reason" not in saved


def test_change_aware_auto_resume_keeps_blocked_terminal_without_wiping_counters(tmp_path: Path, monkeypatch):
    from validators.kernel.daemon.manager import SessionManager
    from validators.kernel.daemon.storage import DaemonStorage
    from validators.kernel.daemon.supervisor.models import AdvanceResult, Phase, RunState

    ws = tmp_path / "ws"
    (ws / ".sync" / "work-orders" / "ACTIVE").mkdir(parents=True, exist_ok=True)
    (ws / ".sync" / "work-orders" / "COMPLETED").mkdir(parents=True, exist_ok=True)
    (ws / ".sync" / "contracts").mkdir(parents=True, exist_ok=True)

    mgr = SessionManager(DaemonStorage(tmp_path / "daemon.json"))
    sess = mgr.create_session("codex", "openai", {}, str(ws))
    state = RunState(
        run_id="run-blocked",
        product_goal="Goal",
        workspace=str(ws),
        session_id=sess["session_id"],
        phase=Phase.BLOCKED,
        error="ARCHITECT_REPAIR_EXHAUSTED: non-transient failure",
        authoring_repair_attempts=2,
        worker_retries={"WO-001": 2},
        recovery_attempts={"WO-001": 2},
        worker_blockers={"WO-001": {"failure_code": "CONTRACT_SCOPE_VIOLATION"}},
    )

    # 1. preserve_counters=True must NOT erase failure counters or blockers.
    mgr._prepare_run_for_resume(state, sess, ws, preserve_counters=True)
    assert state.authoring_repair_attempts == 2
    assert state.worker_retries == {"WO-001": 2}
    assert state.recovery_attempts == {"WO-001": 2}
    assert "WO-001" in state.worker_blockers

    # 2. _drive_run keeps non-transient PERMANENT_FAILURE terminal immediately without spurious resume.
    monkeypatch.setattr("validators.kernel.daemon.manager.time.sleep", lambda _s: None)
    advances = {"n": 0}

    def _always_blocked(st):
        advances["n"] += 1
        st.phase = Phase.BLOCKED
        st.error = "PERMANENT_FAILURE: unresolved defect"
        return AdvanceResult.BLOCKED

    mgr.supervisor.advance = _always_blocked
    mgr.supervisor.save_run_state = lambda _s, _w: None
    mgr._active_runs["run-blocked"] = state

    stop_ev = threading.Event()
    mgr._drive_run("run-blocked", stop_ev)

    assert advances["n"] == 1
    assert state._auto_resumes_used == 0
    assert state.phase == Phase.BLOCKED


def test_waiting_for_human_halts_cleanly_and_emits_terminal_once(tmp_path: Path, monkeypatch):
    from validators.kernel.daemon.manager import SessionManager
    from validators.kernel.daemon.storage import DaemonStorage
    from validators.kernel.daemon.supervisor.models import AdvanceResult, Phase, RunState

    ws = tmp_path / "ws_wfh"
    (ws / ".sync" / "work-orders" / "ACTIVE").mkdir(parents=True, exist_ok=True)
    (ws / ".sync" / "work-orders" / "COMPLETED").mkdir(parents=True, exist_ok=True)

    mgr = SessionManager(DaemonStorage(tmp_path / "daemon.json"))
    sess = mgr.create_session("codex", "openai", {}, str(ws))
    state = RunState(
        run_id="run-wfh",
        product_goal="Goal",
        workspace=str(ws),
        session_id=sess["session_id"],
        phase=Phase.WAITING_FOR_HUMAN,
        error="FINAL_ACCEPTANCE_BLOCKED: mandatory QA gate not satisfied",
    )

    monkeypatch.setattr("validators.kernel.daemon.manager.time.sleep", lambda _s: None)
    advances = {"n": 0}

    def _always_wfh(st):
        advances["n"] += 1
        st.phase = Phase.WAITING_FOR_HUMAN
        st.error = "FINAL_ACCEPTANCE_BLOCKED: mandatory QA gate not satisfied"
        return AdvanceResult.WAITING_FOR_HUMAN

    mgr.supervisor.advance = _always_wfh
    mgr.supervisor.save_run_state = lambda _s, _w: None
    mgr._active_runs["run-wfh"] = state

    stop_ev = threading.Event()
    mgr._drive_run("run-wfh", stop_ev)

    assert advances["n"] == 1
    assert state._auto_resumes_used == 0
    assert state.phase == Phase.WAITING_FOR_HUMAN
    blocked_events = [e for e in mgr.events.dump() if e.get("name") == "run.blocked_terminal"]
    assert len(blocked_events) == 1


def test_strict_runtime_gates_shadow_vs_enforce_manifest_imports_and_boot(tmp_path: Path, monkeypatch):
    from validators.harness import delivery_integrity as di
    from validators.harness import review_gate
    from validators.harness.integration_gate import IntegrationGate
    from validators.kernel.daemon.supervisor.models import Phase, RunState

    ws = tmp_path / "app"
    (ws / "src" / "routes").mkdir(parents=True)
    (ws / "tests").mkdir(parents=True)
    (ws / ".sync" / "work-orders" / "COMPLETED").mkdir(parents=True)
    (ws / ".sync" / "reviews" / "qa").mkdir(parents=True)
    (ws / "PLAN.md").write_text("# Plan\n", encoding="utf-8")

    # Broken package.json / node_modules / missing uuid / dead index.html import / broken integration server
    (ws / "package.json").write_text(
        json.dumps({"name": "demo", "type": "module", "main": "src/server.js", "dependencies": {"express": "^4.19.2"}}),
        encoding="utf-8",
    )
    (ws / "node_modules" / "express").mkdir(parents=True)  # Empty dir, no package.json!
    (ws / "src" / "routes" / "notes.js").write_text("import { v4 } from 'uuid';\nexport default v4;\n", encoding="utf-8")
    (ws / "src" / "server.js").write_text("import express from 'express';\n", encoding="utf-8")
    (ws / "index.html").write_text(
        '<html><head><script type="module">import "/src/missing.js";</script></head></html>',
        encoding="utf-8",
    )
    (ws / "tests" / "api.test.js").write_text("// test placeholder\n", encoding="utf-8")
    (ws / ".sync" / "work-orders" / "COMPLETED" / "WO-001.yaml").write_text(
        yaml.safe_dump({
            "id": "WO-001",
            "status": "COMPLETED",
            "type": "FEATURE",
            "assigned_agents": ["backend"],
            "deliverable": {"type": "code", "path": "src/server.js"},
        }),
        encoding="utf-8",
    )
    # Minimal passing syntax-only QA verdict with NO_TEST_EVIDENCE
    (ws / ".sync" / "reviews" / "qa" / "WO-001.json").write_text(
        json.dumps({
            "schema": review_gate.QA_VERDICT_SCHEMA,
            "work_order_id": "WO-001",
            "reviewer": "gemma",
            "role": "qa",
            "verdict": review_gate.QA_NO_TEST_EVIDENCE,
            "subject_hash": review_gate.subject_hash(ws, "WO-001"),
            "criteria": [{"id": "WO-001-c1", "outcome": "PASS", "description": "Syntax valid"}],
            "evidence": [{"kind": "syntax", "command": "node --check src/server.js", "passed": True}],
        }),
        encoding="utf-8",
    )
    (ws / ".sync" / "reviews" / "final").mkdir(parents=True, exist_ok=True)
    (ws / ".sync" / "reviews" / "final" / "run-strict.json").write_text(
        json.dumps({
            "schema": review_gate.FINAL_REVIEW_SCHEMA,
            "run_id": "run-strict",
            "plan_id": "PLAN-001",
            "plan_hash": review_gate.plan_hash(ws),
            "status": "PASS",
            "reviewer": "claude",
            "reviewed_work_orders": [{"id": "WO-001", "subject_hash": review_gate.subject_hash(ws, "WO-001")}],
            "acceptance_criteria": [{"id": "final-1", "outcome": "PASS", "description": "Deliverables reviewed"}],
        }),
        encoding="utf-8",
    )
    # Audit entry with NO explicit returncode on test command
    op = {"result": {"status": "completed", "tool_calls_audit": [{"tool": "run_command", "args": {"command": "npx vitest run"}}]}}
    state = RunState(run_id="run-strict", product_goal="Goal", workspace=str(ws), session_id="s1", phase=Phase.INTEGRATION_REVIEW, worker_wo_ids=["WO-001"], completed_wo_ids=["WO-001"], plan_id="PLAN-001")

    # Shadow mode (default): passes while recording every strict finding!
    monkeypatch.delenv("STACKMIND_STRICT_GATES_MODE", raising=False)
    dec_shadow = IntegrationGate(ws).evaluate(state=state, integration_op=op)
    assert dec_shadow.passed is True
    checks_seen = {f["check"] for f in dec_shadow.evidence["strict_shadow_findings"]}
    assert {"strict_manifest_dependencies", "strict_frontend_imports", "strict_http_boot_probe", "test_execution_missing_returncode"} <= checks_seen

    # delivery_integrity.qa_status returns INCONCLUSIVE for NO_TEST_EVIDENCE
    qa_st, _ = di.qa_status(ws, "WO-001")
    assert qa_st == di.QA_INCONCLUSIVE

    # Shadow mode final acceptance logs final_qa_no_test_evidence without failing
    state.integration_evidence = {"passed": True}
    rep_shadow = review_gate.evaluate_final_acceptance(state, ws)
    assert rep_shadow.passed is True
    assert any(f["check"] == "final_qa_no_test_evidence" for f in state.strict_gate_shadow_findings)

    # Enforce mode: blocks both IntegrationGate and FINAL_REVIEW on those exact defects!
    monkeypatch.setenv("STACKMIND_STRICT_GATES_MODE", "enforce")
    dec_enforce = IntegrationGate(ws).evaluate(state=state, integration_op=op)
    assert dec_enforce.passed is False
    rep_enforce = review_gate.evaluate_final_acceptance(state, ws)
    assert rep_enforce.passed is False
    assert any("NO_TEST_EVIDENCE" in r for r in rep_enforce.reasons)


def test_strict_http_boot_probe_passes_healthy_server(tmp_path: Path):
    from validators.harness.strict_runtime_gate import check_http_boot_probe

    ws = tmp_path / "healthy_srv"
    ws.mkdir()
    (ws / "node_modules").mkdir()
    (ws / "server.mjs").write_text(
        "import http from 'node:http';\n"
        "const port = Number(process.env.PORT || 3000);\n"
        "const srv = http.createServer((req, res) => {\n"
        "  if (req.url === '/api/health') { res.writeHead(200, {'content-type':'application/json'}); res.end('{\"status\":\"ok\"}'); }\n"
        "  else { res.writeHead(200); res.end('ok'); }\n"
        "});\n"
        "srv.listen(port, '127.0.0.1');\n",
        encoding="utf-8",
    )
    (ws / "package.json").write_text(json.dumps({"name": "ok", "main": "server.mjs"}), encoding="utf-8")

    res = check_http_boot_probe(ws, timeout_seconds=5.0)
    assert res.passed is True, res.message
    assert res.evidence["probe_statuses"]["/api/health"] == 200


def test_resume_fingerprint_ignores_mtime_and_volatile_timestamps(tmp_path: Path):
    from validators.kernel.daemon.manager import SessionManager
    from validators.kernel.daemon.storage import DaemonStorage
    from validators.kernel.daemon.supervisor.models import Phase, RunState

    ws = tmp_path / "ws_fp"
    active_dir = ws / ".sync" / "work-orders" / "ACTIVE"
    active_dir.mkdir(parents=True)
    wo_path = active_dir / "WO-116.yaml"
    wo_path.write_text(
        yaml.safe_dump({"id": "WO-116", "status": "ACTIVE", "updated": "2026-12-03T01:00:00Z"}),
        encoding="utf-8",
    )

    mgr = SessionManager(DaemonStorage(tmp_path / "daemon.json"))
    state = RunState(run_id="run-fp", product_goal="Goal", workspace=str(ws), session_id="s-fp", phase=Phase.WAITING_FOR_HUMAN)
    fp1 = mgr._compute_resume_fingerprint(state, ws)

    # Touching updated timestamp & mtime without semantic change must keep identical fingerprint.
    wo_path.write_text(
        yaml.safe_dump({"id": "WO-116", "status": "ACTIVE", "updated": "2026-12-03T02:00:00Z"}),
        encoding="utf-8",
    )
    fp2 = mgr._compute_resume_fingerprint(state, ws)
    assert fp1 == fp2

    # Semantic edit (changing status) MUST change the fingerprint.
    wo_path.write_text(
        yaml.safe_dump({"id": "WO-116", "status": "COMPLETED", "updated": "2026-12-03T02:00:00Z"}),
        encoding="utf-8",
    )
    fp3 = mgr._compute_resume_fingerprint(state, ws)
    assert fp3 != fp2


def test_incomplete_wo_never_marked_completed_and_dir_deliverables_hash(tmp_path: Path):
    from validators.kernel.daemon.supervisor.recovery import _is_valid_completed_wo
    from validators.kernel.daemon.supervisor.release import completion_record_for

    # 1. Incomplete completion record or missing declared deliverable must NOT look completed.
    broken_wo = {
        "id": "WO-083",
        "status": "COMPLETED",
        "deliverable": {"type": "module", "path": "src/frontend/assets"},
        "completion": {"missing_deliverables": ["src/frontend/assets"], "deliverable_hashes": {}},
    }
    assert _is_valid_completed_wo(broken_wo, deliv_on_disk=False, has_declared_deliverables=True) is False
    assert _is_valid_completed_wo({"id": "WO-083", "status": "COMPLETED", "deliverable": {"path": "src/a.js"}}, deliv_on_disk=False, has_declared_deliverables=True) is False

    # 2. Empty directory counts as missing; non-empty directory hashes cleanly in completion_record_for.
    assets_dir = tmp_path / "src" / "frontend" / "assets"
    assets_dir.mkdir(parents=True)
    rec_empty = completion_record_for(tmp_path, "WO-083", {"deliverable": {"path": "src/frontend/assets"}}, "2026-12-03T00:00:00Z")
    assert "src/frontend/assets" in rec_empty.get("missing_deliverables", [])

    (assets_dir / "app.js").write_text("console.log('ok');\n", encoding="utf-8")
    rec_ok = completion_record_for(tmp_path, "WO-083", {"deliverable": {"path": "src/frontend/assets"}}, "2026-12-03T00:00:00Z")
    assert "missing_deliverables" not in rec_ok
    assert "src/frontend/assets" in rec_ok["deliverable_hashes"]


def test_completed_directory_wo_satisfies_dependencies_and_stays_immutable_to_agents(tmp_path: Path):
    from validators.kernel.daemon.supervisor.dependencies import DependencyStatus, evaluate_dependencies
    from validators.kernel.daemon.supervisor.release import archive_completed_work_orders
    from validators.kernel.identity import is_architect_writable_path, is_immutable_completed_wo_path
    from validators.kernel.tools import ToolGateway

    # 1. Immutability guards block agent mutations on COMPLETED/ paths.
    assert is_immutable_completed_wo_path(".sync/work-orders/COMPLETED/WO-083.yaml") is True
    assert is_immutable_completed_wo_path("work-orders/COMPLETED/WO-083.yaml") is True
    assert is_architect_writable_path(".sync/work-orders/COMPLETED/WO-083.yaml") is False
    assert is_architect_writable_path(".sync/work-orders/ACTIVE/WO-083.yaml") is True

    class _NoopWorkspace:
        authoritative_root = tmp_path

    class _NoopBoundary:
        pass

    rt = ToolGateway.__new__(ToolGateway)
    rt.actor_id = "claude"
    rt.workspace = _NoopWorkspace()
    rt.boundary = _NoopBoundary()
    with pytest.raises(PermissionError, match="immutability"):
        rt.write_file(".sync/work-orders/COMPLETED/WO-083.yaml", "id: WO-083\n")
    with pytest.raises(PermissionError, match="immutability"):
        rt.edit_file(".sync/work-orders/COMPLETED/WO-083.yaml", "a", "b")
    with pytest.raises(PermissionError, match="immutability"):
        rt.apply_patch(".sync/work-orders/COMPLETED/WO-083.yaml", "--- a\n+++ b\n")
    with pytest.raises(PermissionError, match="immutability"):
        rt.move_file(".sync/work-orders/ACTIVE/WO-083.yaml", ".sync/work-orders/COMPLETED/WO-083.yaml")
    with pytest.raises(PermissionError, match="immutability"):
        rt.delete_file(".sync/work-orders/COMPLETED/WO-083.yaml")

    # 2. Archived directory-deliverable WO satisfies downstream dependencies cleanly.
    assets_dir = tmp_path / "src" / "frontend"
    assets_dir.mkdir(parents=True)
    (assets_dir / "main.js").write_text("export default 1;\n", encoding="utf-8")
    active_dir = tmp_path / ".sync" / "work-orders" / "ACTIVE"
    comp_dir = tmp_path / ".sync" / "work-orders" / "COMPLETED"
    active_dir.mkdir(parents=True)
    comp_dir.mkdir(parents=True)
    (active_dir / "WO-092.yaml").write_text(
        yaml.safe_dump({
            "id": "WO-092",
            "title": "Frontend tree",
            "status": "COMPLETED",
            "priority": "P1",
            "revision": 1,
            "assigned_agents": ["frontend"],
            "dependencies": [],
            "deliverable": {"type": "module", "path": "src/frontend"},
        }),
        encoding="utf-8",
    )
    (active_dir / "WO-083.yaml").write_text(
        yaml.safe_dump({
            "id": "WO-083",
            "title": "Frontend assets",
            "status": "ACTIVE",
            "priority": "P1",
            "revision": 1,
            "assigned_agents": ["frontend"],
            "dependencies": ["WO-092"],
            "deliverable": {"type": "code", "path": "index.html"},
        }),
        encoding="utf-8",
    )
    assert archive_completed_work_orders(tmp_path, ["WO-092"]) == ["WO-092"]
    dep_res = evaluate_dependencies(tmp_path, "WO-083")
    assert dep_res.status is DependencyStatus.SATISFIED, dep_res.detail


def test_plan_milestones_skip_separators_match_wo_ids_and_avoid_double_test_prefix(tmp_path: Path):
    from validators.harness.authoring_readiness import _wo_matches_milestone, load_plan_milestones
    from validators.kernel.daemon.authoring import (
        derive_implementation_estimate,
        extract_deliverable_spec,
    )

    playbook_dir = tmp_path / ".sync" / "playbook"
    playbook_dir.mkdir(parents=True)
    (playbook_dir / "PLAN.md").write_text(
        "# Plan\n\n## Work Orders\n\n"
        "| Work Order | Title | Agent |\n"
        "| ---------- | ----- | ----- |\n"
        "| WO-010 | Auth Service | backend |\n"
        "| WO-011 | Auth Integration Tests | qa |\n",
        encoding="utf-8",
    )

    milestones = load_plan_milestones(tmp_path) or []
    ids = [m["id"] for m in milestones]
    assert ids == ["WO-010", "WO-011"]
    assert all("-" * 3 not in m["title"] for m in milestones)

    assert _wo_matches_milestone(
        {
            "id": "WO-010",
            "milestone_id": "Milestone 2",
            "title": "Totally different phrasing",
            "assigned_agents": ["backend"],
        },
        {"id": "WO-010", "title": "Auth Service", "agent": "backend"},
    ) is True

    spec = extract_deliverable_spec("Test Auth Endpoints", ["Write tests for test_auth"], "qa")
    assert "test_test_" not in str(spec.get("path", "")).lower()

    est = derive_implementation_estimate("Test auth", "Add tests", "tests/test_auth.py")
    assert all("test_test_" not in str(p).lower() for p in (est or {}).get("files", []))


def test_repair_outcome_routes_qa_required_wo_to_qa_and_never_closes_qa_fail(tmp_path: Path):
    from validators.harness import review_gate
    from validators.kernel.daemon.manager import SessionManager
    from validators.kernel.daemon.storage import DaemonStorage
    from validators.kernel.daemon.supervisor.core import LifecycleSupervisor
    from validators.kernel.daemon.supervisor.models import Phase, RunState
    from validators.kernel.daemon.supervisor.recovery import _can_close_repaired_wo

    ws = tmp_path / "ws"
    active_dir = ws / ".sync" / "work-orders" / "ACTIVE"
    completed_dir = ws / ".sync" / "work-orders" / "COMPLETED"
    qa_dir = ws / ".sync" / "reviews" / "qa"
    active_dir.mkdir(parents=True)
    completed_dir.mkdir(parents=True)
    qa_dir.mkdir(parents=True)
    (ws / "app").mkdir(parents=True)
    (ws / "app" / "service.py").write_text("def ping() -> str:\n    return 'pong'\n", encoding="utf-8")

    wo_data = {
        "id": "WO-010",
        "title": "Service module",
        "status": "ACTIVE",
        "priority": "P1",
        "revision": 1,
        "assigned_agents": ["backend"],
        "dependencies": [],
        "deliverable": {"type": "code", "path": "app/service.py"},
    }
    (active_dir / "WO-010.yaml").write_text(yaml.safe_dump(wo_data), encoding="utf-8")

    # No QA verdict yet -> must not close directly as COMPLETED, needs QA only.
    can_close, needs_qa_only = _can_close_repaired_wo(
        ws,
        "WO-010",
        wo_data,
        deliv_on_disk=True,
        check_passed=True,
        unmet_deps=[],
        is_already_completed=False,
    )
    assert can_close is False
    assert needs_qa_only is True

    # QA verdict FAIL -> must never close even with is_already_completed=True.
    (qa_dir / "WO-010.json").write_text(
        json.dumps({"work_order_id": "WO-010", "verdict": review_gate.QA_FAIL, "summary": "broken"}),
        encoding="utf-8",
    )
    can_close_fail, needs_qa_fail = _can_close_repaired_wo(
        ws,
        "WO-010",
        wo_data,
        deliv_on_disk=True,
        check_passed=True,
        unmet_deps=[],
        is_already_completed=True,
    )
    assert can_close_fail is False
    assert needs_qa_fail is False

    mgr = SessionManager(DaemonStorage(tmp_path / "daemon.json"))
    sess = mgr.create_session("codex", "openai", {}, str(ws))
    sup = LifecycleSupervisor(mgr)
    state = RunState(
        run_id="run-qa-guard",
        product_goal="Goal",
        workspace=str(ws),
        session_id=sess["session_id"],
        phase=Phase.BLOCKED,
        blocked_wo_ids=["WO-010"],
        worker_wo_ids=["WO-010"],
    )
    (active_dir / "WO-010.yaml").write_text(
        yaml.safe_dump({**wo_data, "status": "COMPLETED"}),
        encoding="utf-8",
    )
    sup._clear_worker_blocker(state, ws, "WO-010", redispatch=False)
    assert "WO-010" not in state.completed_wo_ids
    reloaded = yaml.safe_load((active_dir / "WO-010.yaml").read_text(encoding="utf-8"))
    assert reloaded["status"] == "ACTIVE"


def test_architect_turn_waits_without_cancelling_live_sibling_worker_thread(tmp_path: Path, monkeypatch):
    from validators.kernel.daemon.manager import SessionManager
    from validators.kernel.daemon.storage import DaemonStorage
    from validators.kernel.daemon.supervisor.core import LifecycleSupervisor
    from validators.kernel.daemon.supervisor.models import AdvanceResult, OperationContentionError, Phase, RunState

    ws = tmp_path / "ws"
    (ws / ".sync" / "decisions" / "recovery").mkdir(parents=True)
    (ws / ".sync" / "contracts").mkdir(parents=True)

    mgr = SessionManager(DaemonStorage(tmp_path / "daemon.json"))
    sess = mgr.create_session("codex", "openai", {}, str(ws))
    sup = LifecycleSupervisor(mgr)

    release_worker = threading.Event()
    worker_thread = threading.Thread(target=release_worker.wait, kwargs={"timeout": 5.0}, daemon=True)
    worker_thread.start()
    mgr._turn_threads["op-worker"] = worker_thread

    force_clear_calls = 0

    def _spy_force_clear(*_args, **_kwargs):
        nonlocal force_clear_calls
        force_clear_calls += 1

    monkeypatch.setattr(mgr, "force_clear_active_operation", _spy_force_clear, raising=False)

    def _raise_contention(*_args, **_kwargs):
        raise OperationContentionError("active operation op-worker still running")

    monkeypatch.setattr(mgr, "start_turn", _raise_contention)

    state = RunState(
        run_id="run-live-thread",
        product_goal="Goal",
        workspace=str(ws),
        session_id=sess["session_id"],
        phase=Phase.ARCHITECT_RECOVERY_DECISION,
        recovery_wo_id="WO-004",
        worker_blockers={"WO-004": {"failure_code": "WORKER_FAILURE", "canonical_message": "boom"}},
    )
    try:
        res = sup._advance_recovery_decision(state)
    finally:
        release_worker.set()
        worker_thread.join(timeout=2.0)

    assert res == AdvanceResult.WAITING_FOR_OPERATION
    assert force_clear_calls == 0
    assert "OperationContentionError" in (state.last_dispatch_error or "")


def test_reevaluate_dependency_waits_auto_revalidates_stale_config_manifest(tmp_path: Path):
    from validators.kernel.daemon.manager import SessionManager
    from validators.kernel.daemon.storage import DaemonStorage
    from validators.kernel.daemon.supervisor.core import LifecycleSupervisor
    from validators.kernel.daemon.supervisor.dependencies import (
        DependencyStatus,
        PrerequisiteState,
        evaluate_dependencies,
    )
    from validators.kernel.daemon.supervisor.models import Phase, RunState
    from validators.kernel.daemon.supervisor.release import archive_completed_work_orders

    ws = tmp_path / "ws"
    active_dir = ws / ".sync" / "work-orders" / "ACTIVE"
    completed_dir = ws / ".sync" / "work-orders" / "COMPLETED"
    active_dir.mkdir(parents=True)
    completed_dir.mkdir(parents=True)
    (ws / "pyproject.toml").write_text("[project]\nname = 'demo'\ndependencies = []\n", encoding="utf-8")

    (active_dir / "WO-002.yaml").write_text(
        yaml.safe_dump({
            "id": "WO-002",
            "title": "Project config",
            "status": "COMPLETED",
            "priority": "P0",
            "revision": 1,
            "assigned_agents": ["gitops"],
            "dependencies": [],
            "deliverable": {"type": "config", "path": "pyproject.toml"},
        }),
        encoding="utf-8",
    )
    (active_dir / "WO-003.yaml").write_text(
        yaml.safe_dump({
            "id": "WO-003",
            "title": "App service",
            "status": "ACTIVE",
            "priority": "P1",
            "revision": 1,
            "assigned_agents": ["backend"],
            "dependencies": ["WO-002"],
            "deliverable": {"type": "code", "path": "app/main.py"},
        }),
        encoding="utf-8",
    )
    assert archive_completed_work_orders(tmp_path / "ws", ["WO-002"]) == ["WO-002"]

    # Mutate pyproject.toml in-place (like adding a dependency during the run).
    (ws / "pyproject.toml").write_text(
        "[project]\nname = 'demo'\ndependencies = ['fastapi']\n",
        encoding="utf-8",
    )
    stale_eval = evaluate_dependencies(ws, "WO-003")
    assert stale_eval.status is DependencyStatus.WAITING
    assert stale_eval.prerequisites[0].state is PrerequisiteState.COMPLETED_STALE

    mgr = SessionManager(DaemonStorage(tmp_path / "daemon.json"))
    sess = mgr.create_session("codex", "openai", {}, str(ws))
    sup = LifecycleSupervisor(mgr)
    state = RunState(
        run_id="run-stale-cfg",
        product_goal="Goal",
        workspace=str(ws),
        session_id=sess["session_id"],
        phase=Phase.EXECUTING,
        dependency_waits={
            "WO-003": {
                "work_order_id": "WO-003",
                "blocking_dependency_ids": ["WO-002"],
            }
        },
        blocked_wo_ids=["WO-003"],
    )

    sup._reevaluate_dependency_waits(state, ws, set(), set())
    assert "WO-003" not in state.dependency_waits
    assert "WO-003" not in state.blocked_wo_ids
    assert evaluate_dependencies(ws, "WO-003").status is DependencyStatus.SATISFIED


def test_clear_worker_blocker_defers_when_dependency_waiting(tmp_path: Path, monkeypatch):
    from validators.kernel.daemon.manager import SessionManager
    from validators.kernel.daemon.storage import DaemonStorage
    from validators.kernel.daemon.supervisor.core import LifecycleSupervisor
    from validators.kernel.daemon.supervisor.models import Phase, RunState

    ws = tmp_path / "ws"
    active_dir = ws / ".sync" / "work-orders" / "ACTIVE"
    completed_dir = ws / ".sync" / "work-orders" / "COMPLETED"
    active_dir.mkdir(parents=True)
    completed_dir.mkdir(parents=True)
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "main.py").write_text("print('hi')\n", encoding="utf-8")

    (active_dir / "WO-008.yaml").write_text(
        yaml.safe_dump({
            "id": "WO-008",
            "title": "CLI commands",
            "status": "ACTIVE",
            "priority": "P1",
            "revision": 1,
            "assigned_agents": ["codex"],
            "dependencies": [],
            "deliverable": {"type": "code", "path": "src/cli.py"},
        }),
        encoding="utf-8",
    )
    (active_dir / "WO-009.yaml").write_text(
        yaml.safe_dump({
            "id": "WO-009",
            "title": "Entry point",
            "status": "ACTIVE",
            "priority": "P1",
            "revision": 1,
            "assigned_agents": ["codex"],
            "dependencies": ["WO-008"],
            "deliverable": {"type": "code", "path": "src/main.py"},
        }),
        encoding="utf-8",
    )

    mgr = SessionManager(DaemonStorage(tmp_path / "daemon.json"))
    sess = mgr.create_session("codex", "openai", {}, str(ws))
    sup = LifecycleSupervisor(mgr)
    dispatched: list[str] = []

    def _spy_start_turn(*_args, **kwargs):
        dispatched.append(str(kwargs.get("work_order_id")))
        return {"operation_id": "op-unexpected"}

    monkeypatch.setattr(mgr, "start_turn", _spy_start_turn)

    state = RunState(
        run_id="run-wait-guard",
        product_goal="Goal",
        workspace=str(ws),
        session_id=sess["session_id"],
        phase=Phase.ARCHITECT_REPAIR,
        worker_wo_ids=["WO-008", "WO-009"],
        blocked_wo_ids=["WO-009"],
        worker_blockers={"WO-009": {"failure_code": "LOOP_GUARD_TRIPPED"}},
    )

    sup._clear_worker_blocker(state, ws, "WO-009", redispatch=True)
    assert dispatched == []
    assert "WO-009" in state.dependency_waits
    assert state.phase in (Phase.DISPATCHING, Phase.EXECUTING)


def test_escalate_wo_to_recovery_increments_and_halts_at_max_retries(tmp_path: Path):
    from validators.kernel.daemon.manager import SessionManager
    from validators.kernel.daemon.storage import DaemonStorage
    from validators.kernel.daemon.supervisor.core import LifecycleSupervisor
    from validators.kernel.daemon.supervisor.models import AdvanceResult, Phase, RunState

    ws = tmp_path / "ws"
    (ws / ".sync" / "work-orders" / "ACTIVE").mkdir(parents=True)
    mgr = SessionManager(DaemonStorage(tmp_path / "daemon.json"))
    sess = mgr.create_session("codex", "openai", {}, str(ws))
    sup = LifecycleSupervisor(mgr)
    state = RunState(
        run_id="run-cap",
        product_goal="Goal",
        workspace=str(ws),
        session_id=sess["session_id"],
        phase=Phase.EXECUTING,
        max_retries=2,
        qa_review_attempts={"WO-009": 2},
    )

    sup.escalate_wo_to_recovery(state, "WO-009", reason="first")
    assert state.recovery_attempts["WO-009"] == 1
    sup.escalate_wo_to_recovery(state, "WO-009", reason="second")
    assert state.recovery_attempts["WO-009"] == 2

    res = sup._handle_qa_gate_pending(
        state,
        ws,
        "WO-009",
        SimpleNamespace(passed=False, verdict=None, detail="no verdict", findings=(), required_actions=()),
    )
    assert res == AdvanceResult.WAITING_FOR_HUMAN
    assert state.phase == Phase.WAITING_FOR_HUMAN


def test_transitive_completed_stale_code_dep_runs_qa_and_unblocks_chain(tmp_path: Path, monkeypatch):
    from validators.harness import review_gate
    from validators.kernel.daemon.manager import SessionManager
    from validators.kernel.daemon.storage import DaemonStorage
    from validators.kernel.daemon.supervisor.core import LifecycleSupervisor
    from validators.kernel.daemon.supervisor.dependencies import (
        DependencyStatus,
        PrerequisiteState,
        evaluate_dependencies,
    )
    from validators.kernel.daemon.supervisor.models import Phase, RunState
    from validators.kernel.daemon.supervisor.release import archive_completed_work_orders

    ws = tmp_path / "ws"
    active_dir = ws / ".sync" / "work-orders" / "ACTIVE"
    completed_dir = ws / ".sync" / "work-orders" / "COMPLETED"
    active_dir.mkdir(parents=True)
    completed_dir.mkdir(parents=True)
    (ws / "app").mkdir(parents=True)
    (ws / "app" / "models.py").write_text("VALUE = 1\n", encoding="utf-8")
    (ws / "app" / "storage.py").write_text("from app.models import VALUE\n", encoding="utf-8")

    (active_dir / "WO-003.yaml").write_text(
        yaml.safe_dump({
            "id": "WO-003",
            "title": "Models",
            "status": "COMPLETED",
            "priority": "P0",
            "revision": 1,
            "assigned_agents": ["codex"],
            "dependencies": [],
            "deliverable": {"type": "code", "path": "app/models.py"},
        }),
        encoding="utf-8",
    )
    (active_dir / "WO-004.yaml").write_text(
        yaml.safe_dump({
            "id": "WO-004",
            "title": "Storage",
            "status": "COMPLETED",
            "priority": "P1",
            "revision": 1,
            "assigned_agents": ["codex"],
            "dependencies": ["WO-003"],
            "deliverable": {"type": "code", "path": "app/storage.py"},
        }),
        encoding="utf-8",
    )
    (active_dir / "WO-008.yaml").write_text(
        yaml.safe_dump({
            "id": "WO-008",
            "title": "CLI",
            "status": "ACTIVE",
            "priority": "P1",
            "revision": 1,
            "assigned_agents": ["codex"],
            "dependencies": ["WO-004"],
            "deliverable": {"type": "code", "path": "app/cli.py"},
        }),
        encoding="utf-8",
    )
    assert archive_completed_work_orders(ws, ["WO-003", "WO-004"]) == ["WO-003", "WO-004"]

    # Modify upstream WO-003 deliverable bytes cleanly, making WO-004 -> WO-003 COMPLETED_STALE.
    (ws / "app" / "models.py").write_text("VALUE = 2\n", encoding="utf-8")
    stale_eval = evaluate_dependencies(ws, "WO-008")
    assert stale_eval.status is DependencyStatus.WAITING
    assert stale_eval.prerequisites[0].state is PrerequisiteState.COMPLETED_STALE

    mgr = SessionManager(DaemonStorage(tmp_path / "daemon.json"))
    sess = mgr.create_session("codex", "openai", {}, str(ws))
    sup = LifecycleSupervisor(mgr)

    ops_by_id: dict[str, dict] = {}
    qa_dispatches: list[tuple[str | None, str]] = []

    def _fake_start_turn(session_id, prompt, **kwargs):
        op_id = f"op-{len(ops_by_id) + 1}"
        rec = {"operation_id": op_id, "status": "RUNNING", "result": {}}
        ops_by_id[op_id] = rec
        qa_dispatches.append((kwargs.get("role"), prompt))
        return rec

    monkeypatch.setattr(mgr, "start_turn", _fake_start_turn)
    monkeypatch.setattr(sup, "_get_operation", lambda oid: ops_by_id.get(oid))

    state = RunState(
        run_id="run-stale-code",
        product_goal="Goal",
        workspace=str(ws),
        session_id=sess["session_id"],
        phase=Phase.EXECUTING,
        dependency_waits={"WO-008": {"work_order_id": "WO-008", "blocking_dependency_ids": ["WO-004"]}},
        blocked_wo_ids=["WO-008"],
    )

    sup._reevaluate_dependency_waits(state, ws, set(), set())
    assert "WO-003" in state.qa_review_operations
    assert qa_dispatches and qa_dispatches[0][0] == "qa"
    assert "WO-008" in state.dependency_waits

    # Complete QA with a valid PASS verdict bound to the updated models.py bytes.
    qa_op_id = state.qa_review_operations["WO-003"]
    ops_by_id[qa_op_id]["status"] = "COMPLETED"
    qa_dir = ws / ".sync" / "reviews" / "qa"
    qa_dir.mkdir(parents=True, exist_ok=True)
    (qa_dir / "WO-003.json").write_text(
        json.dumps({
            "schema": review_gate.QA_VERDICT_SCHEMA,
            "work_order_id": "WO-003",
            "verdict": review_gate.QA_PASS,
            "subject_hash": review_gate.subject_hash(ws, "WO-003"),
        }),
        encoding="utf-8",
    )

    sup._reevaluate_dependency_waits(state, ws, set(), set())
    assert "WO-008" not in state.dependency_waits
    assert evaluate_dependencies(ws, "WO-008").status is DependencyStatus.SATISFIED


def test_task_contract_existing_deliverable_avoids_blind_rewrite_instruction(tmp_path: Path):
    from validators.harness.task_contract import compile_worker_task_contract

    (tmp_path / "src").mkdir(parents=True)
    (tmp_path / "src" / "main.py").write_text("def main():\n    pass\n", encoding="utf-8")

    task = SimpleNamespace(
        work_order_id="WO-009",
        title="Entry point",
        deliverable_path="src/main.py",
        acceptance_criteria=["src/main.py exists"],
        body="Create src/main.py",
    )
    wo_data = {"id": "WO-009", "title": "Entry point", "deliverable": {"path": "src/main.py"}}
    contract = compile_worker_task_contract(task, wo_data, None, tmp_path)
    deliv_info = contract["your_deliverable"]
    assert deliv_info["already_exists_on_disk"] is True
    assert "written in one write_file call" not in deliv_info["content"]


def test_config_manifest_wo_exempt_from_runtime_qa(tmp_path: Path):
    from validators.harness import review_gate

    wo_pkg = {
        "id": "WO-001",
        "title": "Configure pyproject.toml",
        "status": "ACTIVE",
        "assigned_agents": ["codex"],
        "deliverable": {"type": "config", "path": "pyproject.toml"},
    }
    wo_py_cfg = {
        "id": "WO-002",
        "title": "App config module",
        "status": "ACTIVE",
        "assigned_agents": ["codex"],
        "deliverable": {"type": "config", "path": "src/config.py"},
    }
    assert review_gate.requires_qa(tmp_path, "WO-001", wo_pkg) is False
    assert review_gate.requires_qa(tmp_path, "WO-002", wo_py_cfg) is True


def test_shared_deliverable_dedup_merges_scope_and_avoids_backend_fallback(tmp_path: Path):
    from validators.harness.authoring_readiness import (
        load_plan_milestones,
        validate_authoring_readiness,
    )
    from validators.kernel.daemon.authoring import reconcile_active_work_orders_with_plan

    playbook_dir = tmp_path / ".sync" / "playbook"
    active_dir = tmp_path / ".sync" / "work-orders" / "ACTIVE"
    contracts_dir = tmp_path / ".sync" / "contracts"
    playbook_dir.mkdir(parents=True)
    active_dir.mkdir(parents=True)
    contracts_dir.mkdir(parents=True)

    (playbook_dir / "PLAN.md").write_text(
        "# Plan\n\n## Work Orders\n\n"
        "| Work Order | Title | Agent |\n"
        "| ---------- | ----- | ----- |\n"
        "| WO-005 | Implement add command | codex |\n"
        "| WO-006 | Implement list command | codex |\n"
        "| WO-007 | Implement done command | codex |\n",
        encoding="utf-8",
    )

    for wid, title, desc, ac in (
        ("WO-005", "Implement add command", "Implement tasker add", ["tasker add works"]),
        ("WO-006", "Implement list command", "Implement tasker list", ["tasker list works"]),
        ("WO-007", "Implement done command", "Implement tasker done", ["tasker done works"]),
    ):
        (active_dir / f"{wid}.yaml").write_text(
            yaml.safe_dump({
                "id": wid,
                "milestone_id": wid,
                "title": title,
                "description": desc,
                "status": "ACTIVE",
                "priority": "P1",
                "assigned_agents": ["codex"],
                "dependencies": [],
                "deliverable": {"type": "code", "path": "src/tasker/cli.py"},
                "acceptance_criteria": ac,
            }, sort_keys=False),
            encoding="utf-8",
        )
        (contracts_dir / f"{wid}.yaml").write_text(
            yaml.safe_dump({
                "schema_version": 1,
                "agent_id": "codex",
                "work_order": wid,
                "identity": {"role": "backend", "reports_to": "claude"},
                "scope": {
                    "allow": [
                        {"module": "src/tasker/cli.py"},
                        {"module": ".sync/inbox/claude/**"},
                    ],
                    "deny": [],
                    "write": "read-write",
                },
                "budget": {"max_files_touched": 3, "max_tokens": 50000},
            }, sort_keys=False),
            encoding="utf-8",
        )

    reconcile_active_work_orders_with_plan(tmp_path)

    active_names = sorted(p.stem for p in active_dir.glob("WO-*.yaml"))
    assert active_names == ["WO-005"]
    wo5 = yaml.safe_load((active_dir / "WO-005.yaml").read_text(encoding="utf-8"))
    assert "Merged from WO-006" in wo5["description"]
    assert "Merged from WO-007" in wo5["description"]
    assert set(wo5["acceptance_criteria"]) == {
        "tasker add works",
        "tasker list works",
        "tasker done works",
    }

    cancelled_dir = tmp_path / ".sync" / "work-orders" / "CANCELLED"
    for cid in ("WO-006", "WO-007"):
        cdata = yaml.safe_load((cancelled_dir / f"{cid}.yaml").read_text(encoding="utf-8"))
        assert cdata["superseded_by"] == "WO-005"

    res = validate_authoring_readiness(tmp_path, expected_milestones=load_plan_milestones(tmp_path))
    assert "MILESTONE_UNCOVERED" not in res.issue_codes(), [i.to_dict() for i in res.issues]


def test_contract_revision_never_downgraded_and_completed_contract_protected(tmp_path: Path):
    from validators.kernel.daemon.manager import SessionManager
    from validators.kernel.daemon.storage import DaemonStorage
    from validators.kernel.daemon.supervisor.core import LifecycleSupervisor
    from validators.kernel.daemon.supervisor.models import Phase, RunState

    ws = tmp_path / "ws"
    active_dir = ws / ".sync" / "work-orders" / "ACTIVE"
    completed_dir = ws / ".sync" / "work-orders" / "COMPLETED"
    contracts_dir = ws / ".sync" / "contracts"
    active_dir.mkdir(parents=True)
    completed_dir.mkdir(parents=True)
    contracts_dir.mkdir(parents=True)

    (active_dir / "WO-003.yaml").write_text(
        yaml.safe_dump({
            "id": "WO-003",
            "title": "Models",
            "status": "ACTIVE",
            "assigned_agents": ["codex"],
            "deliverable": {"type": "code", "path": "src/models.py"},
        }),
        encoding="utf-8",
    )
    disk_contract = {
        "schema_version": 1,
        "agent_id": "codex",
        "work_order": "WO-003",
        "contract_revision": 4,
        "identity": {"role": "backend", "reports_to": "claude"},
        "scope": {"allow": [{"module": "src/models.py"}], "deny": [], "write": "read-write"},
        "budget": {"max_files_touched": 5, "max_tokens": 50000},
    }
    (contracts_dir / "WO-003.yaml").write_text(yaml.safe_dump(disk_contract, sort_keys=False), encoding="utf-8")

    mgr = SessionManager(DaemonStorage(tmp_path / "daemon.json"))
    sess = mgr.create_session("codex", "openai", {}, str(ws))
    sup = LifecycleSupervisor(mgr)
    stale_orig = {**disk_contract, "contract_revision": 2}
    state = RunState(
        run_id="run-rev-guard",
        product_goal="Goal",
        workspace=str(ws),
        session_id=sess["session_id"],
        phase=Phase.ARCHITECT_REPAIR,
        contract_revisions={"WO-003": 2},
        repair_context={"original_contract": stale_orig},
    )

    sup._write_recovery_repair_authorization(ws, "WO-003", "amend_contract", stale_orig, state=state)
    sup._restore_worker_contract_after_recovery(ws, "WO-003", state=state)
    loaded = yaml.safe_load((contracts_dir / "WO-003.yaml").read_text(encoding="utf-8"))
    assert loaded["contract_revision"] >= 4
    assert state.contract_revisions["WO-003"] >= 4

    # Completed WO contracts are sealed against restoration overwrites.
    (active_dir / "WO-003.yaml").rename(completed_dir / "WO-003.yaml")
    state.repair_context = {"original_contract": {**disk_contract, "agent_id": "codex", "contract_revision": 1}}
    sup._restore_worker_contract_after_recovery(ws, "WO-003", state=state)
    loaded_after = yaml.safe_load((contracts_dir / "WO-003.yaml").read_text(encoding="utf-8"))
    assert loaded_after["contract_revision"] == 4


def test_idle_stall_targets_stale_wait_root_and_heals_downgraded_contract(tmp_path: Path):
    from validators.harness import review_gate
    from validators.kernel.daemon.manager import SessionManager
    from validators.kernel.daemon.storage import DaemonStorage
    from validators.kernel.daemon.supervisor.core import LifecycleSupervisor
    from validators.kernel.daemon.supervisor.dependencies import DependencyStatus, evaluate_dependencies
    from validators.kernel.daemon.supervisor.models import Phase, RunState
    from validators.kernel.daemon.supervisor.release import archive_completed_work_orders

    ws = tmp_path / "ws"
    active_dir = ws / ".sync" / "work-orders" / "ACTIVE"
    completed_dir = ws / ".sync" / "work-orders" / "COMPLETED"
    contracts_dir = ws / ".sync" / "contracts"
    qa_dir = ws / ".sync" / "reviews" / "qa"
    active_dir.mkdir(parents=True)
    completed_dir.mkdir(parents=True)
    contracts_dir.mkdir(parents=True)
    qa_dir.mkdir(parents=True)
    (ws / "app").mkdir(parents=True)
    (ws / "app" / "models.py").write_text("X = 1\n", encoding="utf-8")

    (active_dir / "WO-003.yaml").write_text(
        yaml.safe_dump({
            "id": "WO-003",
            "title": "Models",
            "status": "COMPLETED",
            "priority": "P0",
            "revision": 1,
            "assigned_agents": ["codex"],
            "dependencies": [],
            "deliverable": {"type": "code", "path": "app/models.py"},
        }),
        encoding="utf-8",
    )
    (contracts_dir / "WO-003.yaml").write_text(
        yaml.safe_dump({"schema_version": 1, "agent_id": "codex", "work_order": "WO-003", "contract_revision": 4}),
        encoding="utf-8",
    )
    assert archive_completed_work_orders(ws, ["WO-003"]) == ["WO-003"]

    # Downgrade WO-003 contract on disk from r4 -> r2, matching clean_test failure,
    # with valid QA PASS on current models.py bytes.
    (contracts_dir / "WO-003.yaml").write_text(
        yaml.safe_dump({"schema_version": 1, "agent_id": "codex", "work_order": "WO-003", "contract_revision": 2}),
        encoding="utf-8",
    )
    (qa_dir / "WO-003.json").write_text(
        json.dumps({
            "schema": review_gate.QA_VERDICT_SCHEMA,
            "work_order_id": "WO-003",
            "verdict": review_gate.QA_PASS,
            "subject_hash": review_gate.subject_hash(ws, "WO-003"),
        }),
        encoding="utf-8",
    )
    (active_dir / "WO-004.yaml").write_text(
        yaml.safe_dump({
            "id": "WO-004",
            "title": "Storage",
            "status": "ACTIVE",
            "priority": "P1",
            "revision": 1,
            "assigned_agents": ["codex"],
            "dependencies": ["WO-003"],
            "deliverable": {"type": "code", "path": "app/storage.py"},
        }),
        encoding="utf-8",
    )
    (active_dir / "WO-005.yaml").write_text(
        yaml.safe_dump({
            "id": "WO-005",
            "title": "CLI",
            "status": "ACTIVE",
            "priority": "P1",
            "revision": 1,
            "assigned_agents": ["codex"],
            "dependencies": ["WO-004"],
            "deliverable": {"type": "code", "path": "app/cli.py"},
        }),
        encoding="utf-8",
    )

    mgr = SessionManager(DaemonStorage(tmp_path / "daemon.json"))
    sess = mgr.create_session("codex", "openai", {}, str(ws))
    sup = LifecycleSupervisor(mgr)
    state = RunState(
        run_id="run-stale-downgrade",
        product_goal="Goal",
        workspace=str(ws),
        session_id=sess["session_id"],
        phase=Phase.DISPATCHING,
        completed_wo_ids=["WO-003"],
        worker_wo_ids=["WO-004", "WO-005"],
        dependency_waits={"WO-004": {"work_order_id": "WO-004", "blocking_dependency_ids": ["WO-003"]}},
    )

    # Idle-stall must escalate root stale waiter WO-004, never downstream WO-005.
    sup._escalate_idle_stall_to_recovery(state)
    assert state.recovery_wo_id == "WO-004"

    # Reevaluating dependency waits heals the r4 -> r2 downgrade when hashes & QA PASS match.
    state.phase = Phase.EXECUTING
    sup._reevaluate_dependency_waits(state, ws, set(), set())
    assert "WO-004" not in state.dependency_waits
    assert evaluate_dependencies(ws, "WO-004").status is DependencyStatus.SATISFIED


def test_tree_yaml_projects_authoritative_run_state(tmp_path: Path):
    """RunState transitions and active/blocked work orders project onto TREE.yaml."""
    from validators.kernel.daemon.manager import SessionManager
    from validators.kernel.daemon.storage import DaemonStorage
    from validators.kernel.daemon.supervisor.core import LifecycleSupervisor
    from validators.kernel.daemon.supervisor.models import Phase, RunState

    ws = tmp_path / "ws"
    (ws / ".sync" / "work-orders" / "ACTIVE").mkdir(parents=True)
    (ws / ".sync" / "work-orders" / "ACTIVE" / "WO-003.yaml").write_text(
        yaml.safe_dump({"id": "WO-003", "title": "Core", "status": "ACTIVE", "assigned_agents": ["codex"]}),
        encoding="utf-8",
    )
    mgr = SessionManager(DaemonStorage(tmp_path / "daemon.json"))
    sess = mgr.create_session("codex", "openai", {}, str(ws))
    sup = LifecycleSupervisor(mgr)
    state = RunState(
        run_id="run-tree-proj",
        product_goal="Goal",
        workspace=str(ws),
        session_id=sess["session_id"],
        phase=Phase.EXECUTING,
        completed_wo_ids=["WO-001", "WO-002"],
        worker_wo_ids=["WO-003"],
        blocked_wo_ids=["WO-003"],
        executing_wo_id="WO-003",
        worker_blockers={
            "WO-003": {
                "failure_code": "NO_PROGRESS_LOOP",
                "canonical_message": "Validation tripped loop guard: NoProgress",
            },
        },
    )

    res = sup._transition(state, Phase.WAITING_FOR_HUMAN)
    tree = yaml.safe_load((ws / ".sync" / "runtime" / "TREE.yaml").read_text(encoding="utf-8"))
    assert tree["current_phase"] == "WAITING_FOR_HUMAN"
    assert tree["phase_status"] == "BLOCKED"
    assert tree["work_orders"]["total_completed"] == 2
    assert tree["work_orders"]["total_blocked"] == 1
    assert tree["agents"]["codex"]["status"] == "active"
    assert tree["agents"]["codex"]["assigned_work_orders"] == ["WO-003"]
    assert any("WO-003: NO_PROGRESS_LOOP" in b for b in tree["agents"]["codex"]["blockers"])

    # When work completes and no active WO remains, status, assignments, and blockers reset even after 'Executing ...'.
    state.executing_wo_id = None
    state.blocked_wo_ids = []
    state.worker_blockers = {}
    state.completed_wo_ids = ["WO-001", "WO-002", "WO-003"]
    state.worker_wo_ids = []
    sup._transition(state, Phase.COMPLETE)
    tree2 = yaml.safe_load((ws / ".sync" / "runtime" / "TREE.yaml").read_text(encoding="utf-8"))
    assert tree2["current_phase"] == "COMPLETE"
    assert tree2["phase_status"] == "COMPLETE"
    assert tree2["agents"]["codex"]["status"] == "idle"
    assert tree2["agents"]["codex"]["assigned_work_orders"] == []
    assert tree2["agents"]["codex"]["blockers"] == []


def test_real_worker_dispatch_updates_tree_from_live_manager_operations(tmp_path: Path, caplog):
    """Real Phase.DISPATCHING worker dispatch projects 'active' onto TREE.yaml without setting executing_wo_id."""
    from validators.kernel.daemon.manager import SessionManager
    from validators.kernel.daemon.storage import DaemonStorage
    from validators.kernel.daemon.supervisor.core import LifecycleSupervisor
    from validators.kernel.daemon.supervisor.models import Phase, RunState

    ws = tmp_path / "ws"
    (ws / ".sync" / "work-orders" / "ACTIVE").mkdir(parents=True)
    (ws / ".sync" / "contracts").mkdir(parents=True)
    (ws / ".sync" / "work-orders" / "ACTIVE" / "WO-001.yaml").write_text(
        yaml.safe_dump({
            "id": "WO-001",
            "title": "Build API",
            "status": "ACTIVE",
            "priority": "P0",
            "revision": 1,
            "assigned_agents": ["codex"],
            "dependencies": [],
            "deliverable": {"type": "code", "path": "src/api.py"},
        }),
        encoding="utf-8",
    )
    (ws / ".sync" / "contracts" / "WO-001.yaml").write_text(
        yaml.safe_dump({
            "schema_version": 1,
            "work_order": "WO-001",
            "agent_id": "codex",
            "allowed_paths": ["src/api.py"],
            "max_files_touched": 3,
            "status": "ACTIVE",
        }),
        encoding="utf-8",
    )
    mgr = SessionManager(DaemonStorage(tmp_path / "daemon.json"))
    sess = mgr.create_session("codex", "openai", {}, str(ws))
    sup = LifecycleSupervisor(mgr)
    state = RunState(
        run_id="run-real-dispatch",
        product_goal="Goal",
        workspace=str(ws),
        session_id=sess["session_id"],
        phase=Phase.DISPATCHING,
        worker_wo_ids=["WO-001"],
    )
    # Note: executing_wo_id intentionally left None; real dispatch records operation in SessionManager.
    assert state.executing_wo_id is None
    sup.advance(state)

    tree = yaml.safe_load((ws / ".sync" / "runtime" / "TREE.yaml").read_text(encoding="utf-8"))
    assert tree["agents"]["codex"]["status"] == "active"
    assert tree["agents"]["codex"]["assigned_work_orders"] == ["WO-001"]

    # Saving run state (as _drive_run does) while worker op is live must NOT erase active worker status.
    sup.save_run_state(state, ws)
    tree_after_save = yaml.safe_load((ws / ".sync" / "runtime" / "TREE.yaml").read_text(encoding="utf-8"))
    assert tree_after_save["agents"]["codex"]["status"] == "active"
    assert tree_after_save["agents"]["codex"]["assigned_work_orders"] == ["WO-001"]

    # Transient list_operations lookup failure must log warning and preserve active status instead of resetting to idle.
    import logging

    orig_list = mgr.list_operations
    try:
        mgr.list_operations = lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("store locked"))
        with caplog.at_level(logging.WARNING, logger="stackmind.supervisor"):
            sup.sync_tree_state(state)
    finally:
        mgr.list_operations = orig_list
    assert any("store locked" in rec.message for rec in caplog.records)
    tree_after_err = yaml.safe_load((ws / ".sync" / "runtime" / "TREE.yaml").read_text(encoding="utf-8"))
    assert tree_after_err["agents"]["codex"]["status"] == "active"
    assert tree_after_err["agents"]["codex"]["assigned_work_orders"] == ["WO-001"]

    # Completing all live operations resets codex back to idle on next advance/sync
    for op in mgr.list_operations(sess["session_id"]):
        mgr.complete_operation(op["operation_id"], status="COMPLETED")
    state.completed_wo_ids = ["WO-001"]
    state.batch_operation_id = None
    sup.sync_tree_state(state)
    tree_done = yaml.safe_load((ws / ".sync" / "runtime" / "TREE.yaml").read_text(encoding="utf-8"))
    assert tree_done["agents"]["codex"]["status"] == "idle"
    assert tree_done["agents"]["codex"]["assigned_work_orders"] == []


def test_tree_projection_logs_errors_and_returns_false(tmp_path: Path, monkeypatch, caplog):
    """Malformed or unwritable TREE.yaml logs a diagnostic with run ID and returns False."""
    import logging
    from validators.kernel.daemon.supervisor.models import Phase, RunState
    from validators.kernel.daemon.supervisor.release import sync_tree_from_run_state

    ws = tmp_path / "ws"
    (ws / ".sync" / "runtime").mkdir(parents=True)
    state = RunState(run_id="run-tree-err", product_goal="Goal", workspace=str(ws), session_id="s-1", phase=Phase.EXECUTING)

    def _boom(*a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr("validators.kernel.io.durable_write_yaml", _boom)
    with caplog.at_level(logging.WARNING, logger="stackmind.supervisor"):
        assert sync_tree_from_run_state(ws, state) is False
    assert any("run-tree-err" in rec.message for rec in caplog.records)


def test_sandbox_utf8_subprocess_capture_and_qa_prompt(tmp_path: Path):
    """Sandbox enforces UTF-8 env/capture on Windows and QA prompt checks behavior/exit codes."""
    import sys
    from validators.kernel.daemon.manager import SessionManager
    from validators.kernel.daemon.storage import DaemonStorage
    from validators.kernel.daemon.supervisor.core import LifecycleSupervisor
    from validators.kernel.daemon.supervisor.models import Phase, RunState
    from validators.kernel.sandbox import ProcessSandbox
    from validators.kernel.workspace import ScratchWorkspace

    ws = tmp_path / "ws"
    (ws / ".sync" / "work-orders" / "ACTIVE").mkdir(parents=True)
    (ws / ".sync" / "work-orders" / "ACTIVE" / "WO-008.yaml").write_text(
        yaml.safe_dump({
            "id": "WO-008",
            "title": "CLI Commands",
            "status": "ACTIVE",
            "deliverable": {"type": "code", "path": "src/cli.py"},
            "acceptance_criteria": ["CLI exits 0 on valid input"],
        }),
        encoding="utf-8",
    )

    scratch = ScratchWorkspace.create(ws, "utf8-test")
    sb = ProcessSandbox(scratch)
    env = sb._child_env()
    assert env["PYTHONIOENCODING"] == "utf-8"
    assert env["PYTHONUTF8"] == "1"

    pytest_like_script = scratch.root / "emit_utf8.py"
    pytest_like_script.write_text("print('✓ utf8 arrow → done — ok')\n", encoding="utf-8")
    res = sb.run([sys.executable, "emit_utf8.py"])
    assert res.returncode == 0
    assert "✓ utf8 arrow → done — ok" in res.stdout

    mgr = SessionManager(DaemonStorage(tmp_path / "daemon.json"))
    sess = mgr.create_session("codex", "openai", {}, str(ws))
    sup = LifecycleSupervisor(mgr)
    state = RunState(run_id="run-qa", product_goal="CLI", workspace=str(ws), session_id=sess["session_id"], phase=Phase.EXECUTING)
    prompt = sup._qa_review_prompt(state, ws, "WO-008")
    assert "exit codes" in prompt
    assert "target implementation/CLI source" in prompt
    assert "submit_qa_verdict" in prompt
    assert "Alternatively" not in prompt
    assert "write_file" not in prompt


def test_harness_empty_diff_no_progress_preserves_scope_verified(tmp_path: Path):
    """Blocked QA / empty-diff NoProgress turns fail outcome_verified, not scope_verified."""
    from click.testing import CliRunner
    from cli.main import cli
    from validators.harness import AgentRunner
    from validators.harness.runner import CompletionRecord

    class _StaticProvider:
        provider_name = "static"
        model_name = "static-v1"

        def complete(self, request):
            return CompletionRecord(
                provider=self.provider_name,
                model=self.model_name,
                payload={
                    "status": "blocked",
                    "summary": "QA loop halted",
                    "report_markdown": "QA loop halted due to NoProgress",
                    "blockers": ["Validation tripped loop guard: NoProgress"],
                    "modified_files": ["tests/test_cli_expenses.py"],
                    "retrieval_queries": [],
                    "uncertainty": [],
                    "commands": [],
                },
                prompt_tokens=10,
                completion_tokens=10,
                cost_estimate=0.0,
            )

    project = tmp_path / "proj"
    project.mkdir()
    res = CliRunner().invoke(cli, ["init", str(project)])
    assert res.exit_code == 0, res.output
    wo_file = project / ".sync" / "work-orders" / "ACTIVE" / "WO-013.yaml"
    wo_file.parent.mkdir(parents=True, exist_ok=True)
    wo_file.write_text(
        yaml.safe_dump({
            "id": "WO-013",
            "type": "VALIDATION",
            "title": "CLI Expense Tests",
            "description": "CLI tests",
            "status": "ACTIVE",
            "priority": "P0",
            "assigned_agents": ["gemma"],
            "dependencies": [],
            "deliverable": {
                "type": "code",
                "path": "tests/test_cli_expenses.py",
                "description": "CLI tests",
            },
        }),
        encoding="utf-8",
    )
    contract_file = project / ".sync" / "contracts" / "WO-013.yaml"
    contract_file.parent.mkdir(parents=True, exist_ok=True)
    contract_file.write_text(
        yaml.safe_dump({
            "schema_version": 1,
            "work_order": "WO-013",
            "agent_id": "gemma",
            "allowed_paths": ["tests/test_cli_expenses.py", ".sync/reviews/"],
            "max_files_touched": 5,
            "status": "ACTIVE",
        }),
        encoding="utf-8",
    )
    AgentRunner._sync_index_and_tree_yaml(project)

    result = AgentRunner(project, "gemma", llm_provider=_StaticProvider()).run_once(work_order_id="WO-013")
    assert result.status == "blocked"
    assert "scope_verified" not in (result.reason or "")
    assert result.meta["verification_dimensions"]["scope_verified"] is True
    assert result.meta["failure"]["failure_code"] == "NO_PROGRESS_LOOP"
    assert "artifact_hashes" in result.meta

    class _EmptyCompletedProvider:
        provider_name = "static"
        model_name = "static-v1"

        def complete(self, request):
            return CompletionRecord(
                provider=self.provider_name,
                model=self.model_name,
                payload={
                    "status": "completed",
                    "summary": "Claimed done with no file writes",
                    "report_markdown": "Claimed done with no file writes",
                    "blockers": [],
                    "modified_files": [],
                    "retrieval_queries": [],
                    "uncertainty": [],
                    "commands": [],
                },
                prompt_tokens=10,
                completion_tokens=10,
                cost_estimate=0.0,
            )

    (project / ".sync" / "work-orders" / "ACTIVE" / "WO-014.yaml").write_text(
        yaml.safe_dump({
            "id": "WO-014",
            "type": "FEATURE",
            "title": "CLI Feature",
            "description": "CLI feature",
            "status": "ACTIVE",
            "priority": "P0",
            "assigned_agents": ["codex"],
            "dependencies": [],
            "deliverable": {
                "type": "code",
                "path": "src/cli_feature.py",
                "description": "CLI feature",
            },
        }),
        encoding="utf-8",
    )
    (project / ".sync" / "contracts" / "WO-014.yaml").write_text(
        yaml.safe_dump({
            "schema_version": 1,
            "work_order": "WO-014",
            "agent_id": "codex",
            "allowed_paths": ["src/cli_feature.py"],
            "max_files_touched": 3,
            "status": "ACTIVE",
        }),
        encoding="utf-8",
    )
    AgentRunner._sync_index_and_tree_yaml(project)

    res2 = AgentRunner(project, "codex", llm_provider=_EmptyCompletedProvider()).run_once(work_order_id="WO-014")
    assert res2.status == "blocked"
    assert "scope_verified" not in (res2.reason or "")
    assert "outcome_verified" in (res2.reason or "")
    assert res2.meta["failure"]["failure_code"] == "OUTCOME_NOT_VERIFIED"
    assert "artifact_hashes" in res2.meta


def test_recovery_decision_deduplicates_identical_evidence_and_loop_classification(tmp_path: Path):
    """Duplicate recovery evidence halts to WAITING_FOR_HUMAN; NO_PROGRESS_LOOP & contention classify cleanly."""
    from validators.kernel.daemon.manager import SessionManager
    from validators.kernel.daemon.storage import DaemonStorage
    from validators.kernel.daemon.supervisor.attempts import FailureClass, classify_failure
    from validators.kernel.daemon.supervisor.core import LifecycleSupervisor
    from validators.kernel.daemon.supervisor.models import AdvanceResult, OperationContentionError, Phase, RunState

    assert classify_failure("NO_PROGRESS_LOOP") is FailureClass.RECOVERY_REQUIRED
    assert classify_failure(exception=OperationContentionError("op in flight")) is FailureClass.CONTENTION

    ws = tmp_path / "ws"
    (ws / ".sync" / "work-orders" / "ACTIVE").mkdir(parents=True)
    (ws / ".sync" / "work-orders" / "ACTIVE" / "WO-013.yaml").write_text(
        yaml.safe_dump({
            "id": "WO-013",
            "title": "CLI Tests",
            "status": "ACTIVE",
            "assigned_agents": ["codex"],
            "deliverable": {"type": "code", "path": "tests/test_cli.py"},
        }),
        encoding="utf-8",
    )
    mgr = SessionManager(DaemonStorage(tmp_path / "daemon.json"))
    sess = mgr.create_session("codex", "openai", {}, str(ws))
    sup = LifecycleSupervisor(mgr)
    state = RunState(
        run_id="run-dedup",
        product_goal="Goal",
        workspace=str(ws),
        session_id=sess["session_id"],
        phase=Phase.ARCHITECT_RECOVERY_DECISION,
        worker_wo_ids=["WO-013"],
        blocked_wo_ids=["WO-013"],
        worker_blockers={
            "WO-013": {
                "failure_code": "NO_PROGRESS_LOOP",
                "canonical_message": "Validation tripped loop guard: NoProgress",
                "contract_hash": "hash-rev1",
                "subject_hash": "subj-rev1",
            },
        },
    )

    # Seed an already-applied recovery record with identical evidence_key
    ev_key = sup._recovery_evidence_digest(state, ws, "WO-013", "NO_PROGRESS_LOOP", state.worker_blockers["WO-013"])
    state.recovery_decisions.append({
        "work_order": "WO-013",
        "action": "architect_fix",
        "evidence_key": ev_key,
        "applied": True,
    })

    adv, err = sup._apply_recovery_decision(
        state, ws, "WO-013", {"action": "architect_fix", "reason": "Try same fix again"},
    )
    assert err is None
    assert adv is AdvanceResult.WAITING_FOR_HUMAN
    assert state.phase is Phase.WAITING_FOR_HUMAN
    assert state.recovery_decisions[-1]["deduplicated"] is True
    assert state.recovery_decisions[-1]["applied"] is False


def test_tui_followup_queues_fifo_and_surfaces_op_and_blocker(monkeypatch, tmp_path: Path):
    """Follow-up message queues FIFO without cancelling active op; panel shows ID, age, last step, blocker."""
    from unittest.mock import MagicMock
    from cli.tui.commands import dispatch_delivery_command, drain_pending_user_queue
    from cli.tui.runtime_panel import format_current_operation
    from cli.tui.state import AutonomousDeliveryState, OperationNode, WorkOrderItem

    state = AutonomousDeliveryState(
        work_orders=[WorkOrderItem("WO-013", "Test CLI", status="BLOCKED")],
        operations={"op-run-42": OperationNode("op-run-42", "Executing", role="Backend", backend="Codex", status="RUNNING")},
    )
    state.add_activity("Backend", "ran pytest", "WO-012 passed")
    state.error = "NO_PROGRESS_LOOP"
    session = {"session_id": "sess-fifo", "active_operation": "op-run-42"}
    client = MagicMock()
    adapter = MagicMock()
    adapter.command.return_value = {"operation_id": "op-next-1"}

    dispatch_delivery_command(adapter, client, session, "check WO-013 status", state)
    client.operation_cancel.assert_not_called()
    adapter.command.assert_not_called()
    assert state.pending_user_queue == ["check WO-013 status"]

    cur_op = state.get_current_operation()
    assert cur_op is not None
    cur_op["status"] = "blocked"
    cur_op["error"] = "Validation tripped loop guard"
    rendered = "\n".join(line.plain for line in format_current_operation(cur_op, width=80, state=state))
    assert "op-run-42" in rendered
    assert "Last: Backend: ran pytest WO-012 passed" in rendered
    assert "[WO-013]" in rendered
    assert "Queued: 1 follow-up(s)" in rendered

    monkeypatch.setattr("cli.tui.commands._stream_turn_execution", lambda *a, **kw: (session, False))
    session["active_operation"] = None
    client.get_session.return_value = {"session_id": "sess-fifo", "active_operation": None}
    # Failed dispatch must retain the queued prompt at head instead of dropping it
    adapter.command.side_effect = ConnectionError("daemon unreachable")
    drain_pending_user_queue(adapter, client, session, state)
    assert state.pending_user_queue == ["check WO-013 status"]
    assert "Retained queued prompt" in (state.composer_alert or "")

    # Newer prompt submitted while retained head exists must queue behind it (no FIFO bypass)
    dispatched_prompts: list[str] = []

    def _record_dispatch(cmd, **kw):
        dispatched_prompts.append(cmd)
        return {"operation_id": f"op-{len(dispatched_prompts)}"}

    adapter.command.side_effect = _record_dispatch
    dispatch_delivery_command(adapter, client, session, "second prompt", state)
    assert dispatched_prompts == ["check WO-013 status"]
    assert state.pending_user_queue == ["second prompt"]

    # Draining remaining item dispatches second prompt; user prompts appear in transcript once each
    drain_pending_user_queue(adapter, client, session, state)
    assert dispatched_prompts == ["check WO-013 status", "second prompt"]
    assert state.pending_user_queue == []
    user_msgs = [m.content for m in state.messages if m.role == "user"]
    assert user_msgs == ["check WO-013 status", "second prompt"]

    # Reconcile if failed RPC actually started the turn on daemon, even if terminal (active_operation is None)
    # and prompt only appears in metadata.prompt; also verify start_turn idempotency_key deduplication.
    from validators.kernel.daemon.manager import SessionManager
    from validators.kernel.daemon.storage import DaemonStorage

    state2 = AutonomousDeliveryState()
    sess2 = {"session_id": "sess-recon", "active_operation": None}
    client2 = MagicMock()
    client2.get_session.return_value = {"session_id": "sess-recon", "active_operation": None, "journal": []}
    client2.operation_list.side_effect = [
        [],
        [
            {
                "operation_id": "op-daemon-100",
                "status": "COMPLETED",
                "metadata": {"prompt": "completed timed-out follow-up"},
            },
        ],
    ]
    adapter2 = MagicMock()
    adapter2.command.side_effect = TimeoutError("read timed out after daemon accepted")
    state2.pending_user_queue.append("completed timed-out follow-up")
    drain_pending_user_queue(adapter2, client2, sess2, state2)
    assert state2.pending_user_queue == []
    assert [m.content for m in state2.messages if m.role == "user"] == ["completed timed-out follow-up"]

    ws_i = tmp_path / "idem_ws"
    (ws_i / ".sync").mkdir(parents=True)
    mgr_i = SessionManager(DaemonStorage(tmp_path / "idem.json"))
    s_i = mgr_i.create_session("codex", "openai", {}, str(ws_i))
    # Launch concurrent start_turn calls with the same idempotency_key behind a barrier.
    barrier = threading.Barrier(4)

    def _submit_concurrent():
        barrier.wait()
        return mgr_i.start_turn(s_i["session_id"], "same prompt", idempotency_key="idem-xyz")

    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = [f.result() for f in [pool.submit(_submit_concurrent) for _ in range(4)]]
    op_ids = {r["operation_id"] for r in results}
    assert len(op_ids) == 1
    assert len([o for o in mgr_i.list_operations(s_i["session_id"]) if o.get("operation_id") in op_ids]) == 1
    for t in list(getattr(mgr_i, "_turn_threads", {}).values()):
        t.join(timeout=2.0)


def test_tui_reconstructed_operation_preserves_journal_elapsed_age():
    """Rebuilding an active operation from daemon journal preserves elapsed age across reconnects."""
    import datetime
    from cli.tui.state import AutonomousDeliveryState

    started_iso = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=95)).isoformat()
    state = AutonomousDeliveryState()
    state.update_from_session({
        "session_id": "sess-reconnect",
        "active_operation": "op-long-1",
        "journal": [
            {
                "operation_id": "op-long-1",
                "operation": "execute",
                "role": "Backend",
                "backend": "Codex",
                "status": "RUNNING",
                "started_at": started_iso,
            },
        ],
    })
    cur_op = state.get_current_operation()
    assert cur_op is not None
    assert cur_op["operation_id"] == "op-long-1"
    assert cur_op["elapsed_seconds"] is not None
    assert cur_op["elapsed_seconds"] >= 90


def test_supervisor_honors_client_timeout_zero_and_raised_default_timeouts(tmp_path: Path):
    """Interactive runs with settings client_timeout=0 omit turn_deadline; default active timeouts are >= 3600s."""
    from validators.kernel.daemon.manager import SessionManager
    from validators.kernel.daemon.storage import DaemonStorage
    from validators.kernel.daemon.supervisor.core import LifecycleSupervisor
    from validators.kernel.daemon.supervisor.models import DEFAULT_TIMEOUTS, Phase, RunState

    assert DEFAULT_TIMEOUTS[Phase.EXECUTING] >= 3600.0
    assert DEFAULT_TIMEOUTS[Phase.QA_REVIEW] >= 3600.0
    assert DEFAULT_TIMEOUTS[Phase.ARCHITECT_RECOVERY_DECISION] >= 3600.0

    ws = tmp_path / "ws"
    (ws / ".sync" / "work-orders" / "ACTIVE").mkdir(parents=True)
    (ws / ".sync" / "settings.json").write_text(
        json.dumps({"client_timeout": 0, "stream_idle_timeout": 600}),
        encoding="utf-8",
    )
    mgr = SessionManager(DaemonStorage(tmp_path / "daemon.json"))
    sess = mgr.create_session("codex", "openai", {}, str(ws))
    sup = LifecycleSupervisor(mgr, headless=False)
    state = RunState(
        run_id="run-no-turn-deadline",
        product_goal="Goal",
        workspace=str(ws),
        session_id=sess["session_id"],
        phase=Phase.EXECUTING,
        worker_wo_ids=["WO-001"],
    )
    sup.advance(state)
    assert sup.get_timeout_for_phase(Phase.EXECUTING) == 0.0
    assert state.turn_deadline is None

    # Headless mode still enforces bounded deadlines
    sup_headless = LifecycleSupervisor(mgr, headless=True)
    sup_headless._current_state = state
    assert sup_headless.get_timeout_for_phase(Phase.EXECUTING) == 3600.0







