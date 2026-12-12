"""Shared helpers for tests that must satisfy the mandatory review gates.

Kept deliberately tiny: tests provision a *structured, revision-bound* verdict
exactly the way the real QA/Architect reviewers do, so the gate logic under test
is never bypassed.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml

from validators.harness import review_gate
from validators.kernel.io import durable_write_yaml


def record_test_qa_receipt(
    ws: Path,
    wo_id: str,
    subj_hash: str,
    *,
    state: Any = None,
    operation_id: str | None = None,
    verdict: dict[str, Any] | None = None,
) -> None:
    """Provision an authoritative ControlStore QACollectionReceipt for test setups under v2."""
    from validators.kernel.control_store import ControlStore, is_control_store_v2_enabled
    from validators.kernel.qa_receipts import record_qa_collection_receipt

    if not is_control_store_v2_enabled():
        return
    store = ControlStore.for_project(ws)
    existing_op = None
    if state is not None and isinstance(getattr(state, "qa_review_operations", None), dict):
        existing_op = state.qa_review_operations.get(wo_id)
    if not existing_op and state is not None and isinstance(getattr(state, "completed_qa_operations", None), dict):
        existing_op = state.completed_qa_operations.get(wo_id)
    op_id = str(operation_id or existing_op or f"op-qa-{wo_id}")
    if state is not None and isinstance(getattr(state, "qa_review_operations", None), dict):
        state.qa_review_operations[wo_id] = op_id
    if state is not None and isinstance(getattr(state, "completed_qa_operations", None), dict):
        state.completed_qa_operations[wo_id] = op_id
    if verdict is not None:
        store.write_control_text(f"verdicts/qa_review_{wo_id}.json", json.dumps(verdict, indent=2))
    node_id = f"tests/test_{wo_id.lower()}.py::test_pass"
    record_qa_collection_receipt(
        store,
        run_id=str(getattr(state, "run_id", None) or "test-run"),
        wo_id=wo_id,
        operation_id=op_id,
        subject_hash=subj_hash,
        expected_node_ids=(node_id,),
        collected_node_ids=(node_id,),
        passed_node_ids=(node_id,),
        exit_code=0,
    )


def qa_pass(
    ws: Path,
    wo_id: str,
    *,
    reviewer: str = "gemma",
    state: Any = None,
    operation_id: str | None = None,
) -> dict[str, Any]:
    """Persist a valid QA PASS verdict bound to the work order's current revision."""
    verdict = {
        "schema": review_gate.QA_VERDICT_SCHEMA,
        "work_order_id": wo_id,
        "revision": 1,
        "reviewer": reviewer,
        "reviewer_role": "qa",
        "timestamp": "2026-01-01T00:00:00+00:00",
        "verdict": "PASS",
        "subject_hash": review_gate.subject_hash(ws, wo_id),
        "criteria": [
            {
                "id": "AC-1",
                "description": "plan delivered",
                "outcome": "PASS",
                "evidence": "pytest -q",
            }
        ],
        "evidence": [
            {"kind": "test", "command": "pytest -q", "result": "passed", "passed": True}
        ],
        "findings": [],
        "required_actions": [],
        "rework_attempt": 0,
        "rework_budget": 2,
    }
    review_gate.persist_qa_verdict(ws, verdict)
    record_test_qa_receipt(
        ws,
        wo_id,
        verdict["subject_hash"],
        state=state,
        operation_id=operation_id,
        verdict=verdict,
    )
    return verdict


def final_pass(
    ws: Path,
    run_id: str,
    plan_id: str,
    wo_ids: list[str],
    *,
    reviewer: str = "claude",
    state: Any = None,
) -> dict[str, Any]:
    """Persist a valid Architect final-review PASS for the current revisions."""
    from validators.harness.delivery_integrity import load_work_orders

    plan_file = ws / "PLAN.md"
    plan_content = plan_file.read_text(encoding="utf-8") if plan_file.is_file() else "# Approved Plan\n\nDeliver the goal.\n"
    if "acceptance criteria" not in plan_content.lower() and "requirements" not in plan_content.lower():
        plan_content += "\n## Acceptance Criteria\n- plan delivered\n"
        plan_file.write_text(plan_content, encoding="utf-8")

    # If no work orders exist on disk, provision a mock completed WO-001 so delivery integrity passes
    existing_orders = load_work_orders(ws)
    target_wo_ids = list(wo_ids)
    if not existing_orders:
        mock_wo_id = "WO-001"
        target_wo_ids = [mock_wo_id]
        wo_dir = ws / ".sync" / "work-orders" / "COMPLETED"
        wo_dir.mkdir(parents=True, exist_ok=True)
        (wo_dir / f"{mock_wo_id}.yaml").write_text(
            yaml.safe_dump({
                "id": mock_wo_id,
                "title": "Core Implementation",
                "status": "COMPLETED",
                "assigned_agents": ["codex"],
                "deliverable": {"path": "src/app.py", "type": "code"},
                "acceptance_criteria": ["plan delivered"],
                "test_plan": "pytest -q tests/",
            }),
            encoding="utf-8",
        )
        deliv = ws / "src" / "app.py"
        deliv.parent.mkdir(parents=True, exist_ok=True)
        if not deliv.is_file():
            deliv.write_text("def run():\n    return 'ok'\nrun()\n", encoding="utf-8")
        c_dir = ws / ".sync" / "contracts"
        c_dir.mkdir(parents=True, exist_ok=True)
        (c_dir / f"{mock_wo_id}.yaml").write_text(
            yaml.safe_dump({
                "schema_version": 1,
                "agent_id": "codex",
                "work_order": mock_wo_id,
                "scope": {"allow": [{"module": "src/app.py"}], "deny": [], "write": "read-write"},
            }),
            encoding="utf-8",
        )
        qa_pass(ws, mock_wo_id, state=state)
    else:
        for wid, wdata in existing_orders.items():
            if str(wdata.get("type", "")).upper() not in ("QA", "GITOPS", "RELEASE"):
                deliv_info = wdata.get("deliverable")
                p = deliv_info.get("path") if isinstance(deliv_info, dict) else None
                deliv_added = False
                if not p:
                    p = f"src/{wid.lower()}.py"
                    wdata["deliverable"] = {"path": p, "type": "code"}
                    deliv_added = True
                    if not wdata.get("acceptance_criteria"):
                        wdata["acceptance_criteria"] = ["plan delivered"]
                    if not wdata.get("test_plan"):
                        wdata["test_plan"] = "pytest -q"
                    wo_loc = ws / ".sync" / "work-orders" / "COMPLETED" / f"{wid}.yaml"
                    if not wo_loc.is_file():
                        wo_loc = ws / ".sync" / "work-orders" / "ACTIVE" / f"{wid}.yaml"
                    if wo_loc.is_file():
                        wo_loc.write_text(yaml.safe_dump(wdata), encoding="utf-8")
                target_file = ws / p
                target_file.parent.mkdir(parents=True, exist_ok=True)
                if not target_file.is_file():
                    target_file.write_text("def run():\n    return 'ok'\nrun()\n", encoding="utf-8")
                    deliv_added = True
                c_file = ws / ".sync" / "contracts" / f"{wid}.yaml"
                if not c_file.is_file():
                    c_file.parent.mkdir(parents=True, exist_ok=True)
                    c_file.write_text(
                        yaml.safe_dump({
                            "schema_version": 1,
                            "agent_id": "codex",
                            "work_order": wid,
                            "scope": {"allow": [{"module": p}], "deny": [], "write": "read-write"},
                        }),
                        encoding="utf-8",
                    )
                qa_file = ws / ".sync" / "reviews" / "qa" / f"{wid}.json"
                if not qa_file.is_file() or deliv_added:
                    qa_pass(ws, wid, state=state)
        if not target_wo_ids:
            target_wo_ids = list(existing_orders.keys())

    verdict = {
        "schema": review_gate.FINAL_REVIEW_SCHEMA,
        "run_id": run_id,
        "plan_id": plan_id,
        "plan_hash": review_gate.plan_hash(ws),
        "status": "PASS",
        "reviewer": reviewer,
        "reviewer_role": "architecture",
        "timestamp": "2026-01-01T00:00:00+00:00",
        "reviewed_work_orders": [
            {"id": wo_id, "subject_hash": review_gate.subject_hash(ws, wo_id)}
            for wo_id in target_wo_ids
        ],
        "acceptance_criteria": [
            {
                "id": "AC-1",
                "description": "plan delivered",
                "outcome": "PASS",
                "evidence": "pytest -q",
            }
        ],
        "evidence": [
            {"kind": "test", "command": "pytest -q", "result": "passed", "passed": True}
        ],
        "findings": [],
        "required_actions": [],
        "attempt": 1,
    }
    review_gate.persist_final_verdict(ws, verdict)
    return verdict


def ensure_completed(ws: Path, wo_id: str, *, to: str = "COMPLETED") -> None:
    """Move a work order YAML into the COMPLETED archive (test scaffolding)."""
    src = ws / ".sync" / "work-orders" / "ACTIVE" / f"{wo_id}.yaml"
    dst_dir = ws / ".sync" / "work-orders" / to
    dst_dir.mkdir(parents=True, exist_ok=True)
    if src.is_file():
        data = yaml.safe_load(src.read_text(encoding="utf-8")) or {}
        data["status"] = to
        durable_write_yaml(dst_dir / f"{wo_id}.yaml", data)
        src.unlink()
