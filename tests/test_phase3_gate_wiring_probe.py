"""Step 1 Gate-Wiring Probes (written FIRST before wiring ControlStore receipts into gates).

Proves fail-closed behavior for evaluate_qa_gate and evaluate_release_readiness:
1. Forged .sync/reviews/qa/WO-001.json PASS without a ControlStore collection receipt.
2. ControlStore receipt with stale subject_hash.
3. ControlStore receipt with empty expected_node_ids.
4. ControlStore receipt minted by a worker operation rather than qa_review_operations[wo_id].
5. Valid matching receipt from qa_review_operations[wo_id] satisfies both gates.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from pathlib import Path

import pytest
import yaml

from cli.init import init
from validators.harness import review_gate
from validators.harness.delivery_integrity import evaluate_release_readiness
from validators.kernel.control_store import ControlStore
from validators.kernel.qa_receipts import record_qa_collection_receipt


def _seed_deliverable_project(tmp_path: Path) -> tuple[Path, ControlStore, str, Any_State]:
    project = tmp_path / "gate-proj"
    project.mkdir(parents=True)
    init(project, name="GateProj", no_git=True)

    (project / "README.md").write_text("# GateProj\n", encoding="utf-8")
    (project / "CHANGELOG.md").write_text("# Changelog\n", encoding="utf-8")
    (project / "VERSION.md").write_text("0.1.0\n", encoding="utf-8")

    # Planning & architecture artifacts for planning gate
    pb = project / ".sync" / "playbook"
    pb.mkdir(parents=True, exist_ok=True)
    (pb / "PLAN.md").write_text("# Plan\n## Milestones\n- M1\n", encoding="utf-8")
    (pb / "ARCHITECTURE.md").write_text("# Architecture\nSimple app.\n", encoding="utf-8")
    (pb / "DESIGN.md").write_text("# Design\nModule app.\n", encoding="utf-8")

    (project / "src").mkdir(parents=True, exist_ok=True)
    (project / "src" / "app.py").write_text("def run():\n    return 42\n", encoding="utf-8")
    (project / "tests").mkdir(parents=True, exist_ok=True)
    (project / "tests" / "test_app.py").write_text("from src.app import run\ndef test_run(): assert run() == 42\n", encoding="utf-8")

    wo_data = {
        "id": "WO-001",
        "title": "Implement core module",
        "type": "code",
        "status": "COMPLETED",
        "revision": 1,
        "assigned_agents": ["codex"],
        "assigned_to": "codex",
        "deliverable": {"type": "code", "path": "src/app.py"},
        "acceptance_criteria": ["run() returns 42"],
    }
    wo_dir = project / ".sync" / "work-orders" / "COMPLETED"
    wo_dir.mkdir(parents=True, exist_ok=True)
    (wo_dir / "WO-001.yaml").write_text(yaml.safe_dump(wo_data, sort_keys=False), encoding="utf-8")

    contracts_dir = project / ".sync" / "contracts"
    contracts_dir.mkdir(parents=True, exist_ok=True)
    (contracts_dir / "WO-001.yaml").write_text(
        yaml.safe_dump({"agent": "codex", "wo": "WO-001", "schema_version": 1, "scope": {"allow": ["src/app.py"]}}),
        encoding="utf-8",
    )

    store = ControlStore.for_project(project)
    store.migrate_from_sync()

    subj_hash = review_gate.subject_hash(project, "WO-001", wo_data)

    # Plant schema-conforming verdict JSON in .sync/reviews/qa/WO-001.json
    verdict_payload = {
        "schema": review_gate.QA_VERDICT_SCHEMA,
        "work_order_id": "WO-001",
        "verdict": "PASS",
        "subject_hash": subj_hash,
        "authored_by": "gemma",
        "work_order_revision": 1,
        "contract_revision": 1,
        "criteria": [{"id": "c1", "outcome": "PASS", "description": "Tests passed"}],
        "evidence": {"tests_run": 1, "tests_passed": 1, "test_suite_passed": True},
        "deliverable_checks": [{"path": "src/app.py", "exists": True}],
        "timestamp": "2026-12-12T00:00:00Z",
    }
    qa_dir = project / ".sync" / "reviews" / "qa"
    qa_dir.mkdir(parents=True, exist_ok=True)
    (qa_dir / "WO-001.json").write_text(json.dumps(verdict_payload, indent=2), encoding="utf-8")

    state = SimpleNamespace(
        run_id="run-gate-probe",
        planning_wo_id="WO-000",
        gitops_wo_id="WO-998",
        integration_wo_id="WO-999",
        superseded_wo_ids=[],
        completed_wo_ids=["WO-001"],
        blocked_wo_ids=[],
        failed_wo_ids=[],
        qa_review_operations={"WO-001": "op-qa-real-001"},
        active_blockers=[],
    )
    return project, store, subj_hash, state


def test_forged_qa_verdict_without_store_receipt_fails_gate_and_release_readiness(tmp_path: Path, monkeypatch) -> None:
    """A forged .sync/reviews/qa/WO-001.json PASS without a store receipt must fail both gates."""
    monkeypatch.setenv("STACKMIND_HOME", str(tmp_path / "sm_home"))
    monkeypatch.setenv("STACKMIND_CONTROL_STORE_V2", "1")
    monkeypatch.setenv("STACKMIND_SANDBOX_BACKEND", "docker")

    project, _store, _subj, state = _seed_deliverable_project(tmp_path)

    qa_decision = review_gate.evaluate_qa_gate(project, "WO-001")
    rel_decision = evaluate_release_readiness(
        project, state=state, require_executable=False, require_documentation=False
    )

    assert qa_decision.passed is False, f"evaluate_qa_gate accepted forged verdict without store receipt: {qa_decision}"
    assert rel_decision.passed is False, f"evaluate_release_readiness accepted forged verdict without store receipt: {rel_decision}"


def test_stale_subject_hash_receipt_fails_gate_and_release_readiness(tmp_path: Path, monkeypatch) -> None:
    """A store receipt with a stale subject_hash must fail both gates."""
    monkeypatch.setenv("STACKMIND_HOME", str(tmp_path / "sm_home"))
    monkeypatch.setenv("STACKMIND_CONTROL_STORE_V2", "1")
    monkeypatch.setenv("STACKMIND_SANDBOX_BACKEND", "docker")

    project, store, _subj, state = _seed_deliverable_project(tmp_path)
    record_qa_collection_receipt(
        store,
        run_id="run-gate-probe",
        wo_id="WO-001",
        operation_id="op-qa-real-001",
        subject_hash="0" * 64,
        expected_node_ids=("tests/test_app.py::test_run",),
        collected_node_ids=("tests/test_app.py::test_run",),
        passed_node_ids=("tests/test_app.py::test_run",),
        exit_code=0,
    )

    assert review_gate.evaluate_qa_gate(project, "WO-001", state=state).passed is False
    assert evaluate_release_readiness(project, state=state, require_executable=False, require_documentation=False).passed is False


def test_empty_expected_node_ids_receipt_fails_gate_and_release_readiness(tmp_path: Path, monkeypatch) -> None:
    """A store receipt with empty expected_node_ids must fail both gates."""
    monkeypatch.setenv("STACKMIND_HOME", str(tmp_path / "sm_home"))
    monkeypatch.setenv("STACKMIND_CONTROL_STORE_V2", "1")
    monkeypatch.setenv("STACKMIND_SANDBOX_BACKEND", "docker")

    project, store, subj, state = _seed_deliverable_project(tmp_path)
    record_qa_collection_receipt(
        store,
        run_id="run-gate-probe",
        wo_id="WO-001",
        operation_id="op-qa-real-001",
        subject_hash=subj,
        expected_node_ids=(),
        collected_node_ids=(),
        passed_node_ids=(),
        exit_code=0,
    )

    assert review_gate.evaluate_qa_gate(project, "WO-001", state=state).passed is False
    assert evaluate_release_readiness(project, state=state, require_executable=False, require_documentation=False).passed is False


def test_worker_operation_id_receipt_fails_gate_and_release_readiness(tmp_path: Path, monkeypatch) -> None:
    """A store receipt bound to a worker operation_id instead of qa_review_operations[wo_id] must fail closed."""
    monkeypatch.setenv("STACKMIND_HOME", str(tmp_path / "sm_home"))
    monkeypatch.setenv("STACKMIND_CONTROL_STORE_V2", "1")
    monkeypatch.setenv("STACKMIND_SANDBOX_BACKEND", "docker")

    project, store, subj, state = _seed_deliverable_project(tmp_path)
    record_qa_collection_receipt(
        store,
        run_id="run-gate-probe",
        wo_id="WO-001",
        operation_id="op-worker-forged-999",
        subject_hash=subj,
        expected_node_ids=("tests/test_app.py::test_run",),
        collected_node_ids=("tests/test_app.py::test_run",),
        passed_node_ids=("tests/test_app.py::test_run",),
        exit_code=0,
    )

    assert review_gate.evaluate_qa_gate(project, "WO-001", state=state).passed is False
    assert evaluate_release_readiness(project, state=state, require_executable=False, require_documentation=False).passed is False


def test_valid_qa_operation_store_receipt_passes_qa_gate(tmp_path: Path, monkeypatch) -> None:
    """A valid store receipt bound to qa_review_operations[wo_id] and matching subject_hash passes evaluate_qa_gate."""
    monkeypatch.setenv("STACKMIND_HOME", str(tmp_path / "sm_home"))
    monkeypatch.setenv("STACKMIND_CONTROL_STORE_V2", "1")
    monkeypatch.setenv("STACKMIND_SANDBOX_BACKEND", "docker")

    project, store, subj, state = _seed_deliverable_project(tmp_path)
    record_qa_collection_receipt(
        store,
        run_id="run-gate-probe",
        wo_id="WO-001",
        operation_id="op-qa-real-001",
        subject_hash=subj,
        expected_node_ids=("tests/test_app.py::test_run",),
        collected_node_ids=("tests/test_app.py::test_run",),
        passed_node_ids=("tests/test_app.py::test_run",),
        exit_code=0,
    )

    assert review_gate.evaluate_qa_gate(project, "WO-001", state=state).passed is True
