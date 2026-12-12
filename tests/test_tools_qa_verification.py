"""Tests for Phase 7 QA Verification and Verdict Engine Tools in ToolGateway."""

from pathlib import Path
import pytest
import yaml

from validators.kernel import (
    AgentSession, ContractNormalizer,
    OperationJournal, OperationType, RuntimeBoundary, ToolGateway,
    ScratchWorkspace,
)
from validators.kernel.identity import get_role_policy


def _setup_gateway(tmp_path: Path, agent: str = "gemma", allow_patterns=None, deny_patterns=None, write_mode="read-write"):
    if allow_patterns is None:
        allow_patterns = ["**"]
    if deny_patterns is None:
        deny_patterns = []

    contract = ContractNormalizer.normalize({
        "agent": agent,
        "wo": "WO-001",
        "contract_version": 3,
        "scope": {
            "allowed": allow_patterns,
            "denied": deny_patterns,
            "write": write_mode,
        },
    })
    session = AgentSession(agent, "test-provider", str(tmp_path), session_id="s1")
    attempt = session.create_attempt(contract, attempt_id="a1")
    journal = OperationJournal()
    boundary = RuntimeBoundary(journal)
    policy = get_role_policy(agent)
    workspace = ScratchWorkspace(authoritative_root=tmp_path, root=tmp_path, attempt_id="a1")
    gateway = ToolGateway(
        boundary=boundary,
        policy=policy,
        contract=attempt.contract,
        workspace=workspace,
        sandbox=None,
        session_id="s1",
        attempt_id="a1",
        actor_id=agent,
        provider_id="test-provider",
    )
    return gateway, journal


def test_verify_deliverables(tmp_path):
    # Setup work order with deliverables
    wo_dir = tmp_path / ".sync" / "work-orders" / "ACTIVE"
    wo_dir.mkdir(parents=True, exist_ok=True)
    wo_file = wo_dir / "WO-010.yaml"
    wo_data = {
        "id": "WO-010",
        "type": "FEATURE",
        "title": "Auth Feature",
        "status": "PENDING",
        "priority": "P1",
        "assigned_agents": ["codex"],
        "dependencies": [],
        "deliverables": [
            {"path": "src/auth.py", "type": "code"},
            {"path": "tests/test_auth.py", "type": "test"},
        ],
    }
    wo_file.write_text(yaml.dump(wo_data), encoding="utf-8")

    gateway, _ = _setup_gateway(tmp_path, "gemma")

    # Missing deliverables first
    res1 = gateway.verify_deliverable("WO-010")
    assert res1["passed"] is False
    assert "src/auth.py" in res1["deliverables_missing"]

    # Create files
    src_file = tmp_path / "src" / "auth.py"
    src_file.parent.mkdir(parents=True, exist_ok=True)
    src_file.write_text("def auth(): pass\n", encoding="utf-8")

    test_file = tmp_path / "tests" / "test_auth.py"
    test_file.parent.mkdir(parents=True, exist_ok=True)
    test_file.write_text("def test_auth(): assert True\n", encoding="utf-8")

    res2 = gateway.verify_deliverable("WO-010")
    assert res2["passed"] is True
    assert "src/auth.py" in res2["deliverables_found"]
    assert "tests/test_auth.py" in res2["deliverables_found"]


def test_verdict_role_enforcement(tmp_path):
    # Codex cannot approve work orders or submit verdicts
    codex_gw, _ = _setup_gateway(tmp_path, "codex")
    with pytest.raises(PermissionError, match="policy denies operation"):
        codex_gw.approve_work_order("WO-001")

    with pytest.raises(PermissionError, match="policy denies operation"):
        codex_gw.submit_verdict("WO-001", "APPROVED", "report")

    # Claude cannot submit verdicts
    claude_gw, _ = _setup_gateway(tmp_path, "claude")
    with pytest.raises(PermissionError, match="policy denies operation"):
        claude_gw.approve_work_order("WO-001")


def test_gemma_verdict_submission_lifecycle(tmp_path):
    gemma_gw, journal = _setup_gateway(tmp_path, "gemma")

    # Request changes writes to codex inbox
    msg1 = gemma_gw.request_changes("WO-001", ["Missing unit tests for edge cases"])
    assert "NEEDS_CHANGES" in msg1
    codex_inbox = tmp_path / ".sync" / "inbox" / "codex" / "verdict_WO-001.md"
    assert codex_inbox.is_file()
    assert "Missing unit tests" in codex_inbox.read_text(encoding="utf-8")

    # Approve writes to claude inbox
    msg2 = gemma_gw.approve_work_order("WO-001", signature="gemma-sig-123")
    assert "APPROVED" in msg2
    claude_inbox = tmp_path / ".sync" / "inbox" / "claude" / "verdict_WO-001.md"
    assert claude_inbox.is_file()
    assert "gemma-sig-123" in claude_inbox.read_text(encoding="utf-8")


def test_skill_verification_and_release_metadata(tmp_path):
    gemma_gw, _ = _setup_gateway(tmp_path, "gemma")

    # Skill test
    s_test = gemma_gw.skill_test("auth_pattern")
    assert s_test["status"] == "verified"
    assert s_test["canary_simulation"] == "passed"

    # Skill audit
    s_audit = gemma_gw.skill_audit()
    assert s_audit["audited"] is True

    # Validate release metadata
    (tmp_path / "CHANGELOG.md").write_text("# Changelog\n", encoding="utf-8")
    meta = gemma_gw.validate_release_metadata()
    assert meta["valid"] is True


def test_verify_deliverable_catches_broken_media_assets(tmp_path):
    wo_dir = tmp_path / ".sync" / "work-orders" / "ACTIVE"
    wo_dir.mkdir(parents=True, exist_ok=True)
    wo_file = wo_dir / "WO-020.yaml"
    wo_data = {
        "id": "WO-020",
        "type": "FEATURE",
        "title": "Landing Page",
        "status": "PENDING",
        "priority": "P1",
        "assigned_agents": ["gemini"],
        "dependencies": [],
        "deliverables": [
            {"path": "index.html", "type": "code"},
        ],
    }
    wo_file.write_text(yaml.dump(wo_data), encoding="utf-8")

    # Deliverable with a broken search URL used as img src
    html_file = tmp_path / "index.html"
    html_file.write_text("""<!DOCTYPE html>
<html><body>
<h1>Shop</h1>
<img src="https://unsplash.com/s/photos/crochet" alt="broken search URL">
</body></html>""", encoding="utf-8")

    gateway, _ = _setup_gateway(tmp_path, "gemma")
    res = gateway.verify_deliverable("WO-020")
    assert res["passed"] is False
    assert len(res["content_issues"]) > 0
    assert any("Unsplash search gallery page" in issue for issue in res["content_issues"])


def test_submit_qa_verdict_persists_schema_conforming_json(tmp_path):
    import json
    from validators.harness.review_gate import validate_qa_verdict

    # Setup work order with deliverable + real passing test file so QA runs tests honestly
    wo_dir = tmp_path / ".sync" / "work-orders" / "ACTIVE"
    wo_dir.mkdir(parents=True, exist_ok=True)
    wo_file = wo_dir / "WO-010.yaml"
    wo_data = {
        "id": "WO-010",
        "type": "FEATURE",
        "title": "Auth Feature",
        "status": "PENDING",
        "priority": "P1",
        "assigned_agents": ["codex"],
        "dependencies": [],
        "deliverable": {"path": "src/auth.py", "type": "code"},
    }
    wo_file.write_text(yaml.dump(wo_data), encoding="utf-8")

    src_file = tmp_path / "src" / "auth.py"
    src_file.parent.mkdir(parents=True, exist_ok=True)
    src_file.write_text("def auth(): return True\n", encoding="utf-8")

    test_file = tmp_path / "tests" / "test_auth.py"
    test_file.parent.mkdir(parents=True, exist_ok=True)
    test_file.write_text("from src.auth import auth\ndef test_auth():\n    assert auth() is True\n", encoding="utf-8")

    gemma_gw, journal = _setup_gateway(tmp_path, "gemma")

    # Run real pytest via ToolGateway so kernel observes collection & pass before PASS verdict
    test_res = gemma_gw.run_tests("tests/test_auth.py")
    assert test_res["success"] is True, test_res

    # Gemma submits verdict via submit_qa_verdict
    res = gemma_gw.submit_qa_verdict(
        wo_id="WO-010",
        verdict="PASS",
        summary="Verified auth module and passing pytest suite",
    )
    assert res["success"] is True
    assert res["verdict"] == "PASS"
    assert res["work_order_id"] == "WO-010"
    assert res["subject_hash"] != ""

    v_file = tmp_path / ".sync" / "reviews" / "qa" / "WO-010.json"
    assert v_file.is_file()

    doc = json.loads(v_file.read_text(encoding="utf-8"))
    assert doc["verdict"] == "PASS"
    assert doc["reviewer"] == "gemma"
    assert doc["reviewer_role"] == "qa"
    assert doc["subject_hash"] == res["subject_hash"]
    assert doc["revision"] == 1
    assert "timestamp" in doc

    # Validate against strict schema (and ControlStore receipt when CONTROL_STORE_V2=1)
    valid, errors = validate_qa_verdict(doc, tmp_path, "WO-010")
    assert valid is True, f"Validation errors: {errors}"
    assert ".sync/reviews/qa/WO-010.json" in gemma_gw.written_files


@pytest.mark.v1_legacy
def test_submit_qa_verdict_v1_process_allows_inspection_only_pass(tmp_path, monkeypatch):
    """Rollback test (STACKMIND_CONTROL_STORE_V2=0, SANDBOX_BACKEND=process): inspection-only PASS remains valid."""
    import json
    from validators.harness.review_gate import validate_qa_verdict

    monkeypatch.setenv("STACKMIND_CONTROL_STORE_V2", "0")
    monkeypatch.setenv("STACKMIND_SANDBOX_BACKEND", "process")

    wo_dir = tmp_path / ".sync" / "work-orders" / "ACTIVE"
    wo_dir.mkdir(parents=True, exist_ok=True)
    (wo_dir / "WO-010.yaml").write_text(
        yaml.dump({
            "id": "WO-010",
            "type": "FEATURE",
            "title": "Auth Feature",
            "status": "PENDING",
            "assigned_agents": ["codex"],
            "deliverable": {"path": "src/auth.py", "type": "code"},
        }),
        encoding="utf-8",
    )
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "auth.py").write_text("def auth(): return True\n", encoding="utf-8")

    gemma_gw, _ = _setup_gateway(tmp_path, "gemma")
    res = gemma_gw.submit_qa_verdict(wo_id="WO-010", verdict="PASS", summary="Verified auth module")
    assert res["success"] is True
    doc = json.loads((tmp_path / ".sync" / "reviews" / "qa" / "WO-010.json").read_text(encoding="utf-8"))
    valid, errors = validate_qa_verdict(doc, tmp_path, "WO-010")
    assert valid is True, f"Validation errors: {errors}"


def test_submit_qa_verdict_role_enforcement(tmp_path):
    # Setup minimal WO
    wo_dir = tmp_path / ".sync" / "work-orders" / "ACTIVE"
    wo_dir.mkdir(parents=True, exist_ok=True)
    (wo_dir / "WO-001.yaml").write_text("id: WO-001\ntype: FEATURE\n", encoding="utf-8")

    # Codex cannot invoke submit_qa_verdict
    codex_gw, _ = _setup_gateway(tmp_path, "codex")
    with pytest.raises(PermissionError, match="policy denies operation"):
        codex_gw.submit_qa_verdict("WO-001", "PASS")

    # Claude (architect) CAN invoke submit_qa_verdict for architect recovery turns
    claude_gw, _ = _setup_gateway(tmp_path, "claude")
    res = claude_gw.submit_qa_verdict("WO-001", "PASS", summary="Architect repair verdict")
    assert res["success"] is True


def test_compute_file_hash(tmp_path):
    src_file = tmp_path / "index.html"
    src_file.write_text("<!DOCTYPE html><html><body>Test</body></html>\n", encoding="utf-8")

    gemma_gw, _ = _setup_gateway(tmp_path, "gemma")
    res = gemma_gw.compute_file_hash("index.html")
    assert res["exists"] is True
    assert len(res["sha256"]) == 64
    assert res["size_bytes"] > 0

    # Non-existent file
    res_missing = gemma_gw.compute_file_hash("nonexistent.txt")
    assert res_missing["exists"] is False


def test_extract_unstructured_fallback_qa_history_handling(tmp_path):
    """Verify _extract_unstructured_fallback handles QA review tasks without NameError on history."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from validators.harness.runner.completion import _CompletionMixin
    from validators.harness.runner.models import HarnessTask, LLMRequest

    class DummyMixin(_CompletionMixin):
        def __init__(self, project_path):
            self.project_path = project_path

    mixin = DummyMixin(tmp_path)
    task = HarnessTask(
        identifier="WO-006",
        title="Mandatory QA review for work order WO-006",
        kind="validation",
        work_order_id="WO-006",
        work_order_type="QA",
        path=tmp_path / ".sync" / "work-orders" / "ACTIVE" / "WO-006.yaml",
        body="Verify deliverables",
        query="",
    )
    req = LLMRequest(
        agent="gemma",
        session_count=1,
        task=task,
        context=MagicMock(),
        retrieval=MagicMock(),
    )

    # 1. history=None (must not raise NameError)
    payload, written = mixin._extract_unstructured_fallback(
        request=req,
        raw_text="Finished checking tests.",
        tool_runtime=None,
        written_files=[],
        history=None,
    )
    assert payload["status"] in ("completed", "blocked")

    # 2. history with submit_qa_verdict tool call
    tc = SimpleNamespace(
        name="submit_qa_verdict",
        arguments={"wo_id": "WO-006", "verdict": "PASS"},
    )
    msg = SimpleNamespace(role="assistant", tool_calls=[tc])
    payload2, written2 = mixin._extract_unstructured_fallback(
        request=req,
        raw_text="All tests pass.",
        tool_runtime=None,
        written_files=[],
        history=[msg],
    )
    assert payload2["status"] == "completed"
    assert ".sync/reviews/qa/WO-006.json" in written2


def test_qa_test_side_effects_excluded_from_scope_gate(tmp_path):
    """Verify test side effects (like data/cards.json) are not treated as QA scope violations."""
    from validators.harness.contract_gate import verify_post_execution, _is_ephemeral_test_file
    from validators.harness.runner.models import HarnessTask, HarnessDecision

    # 1. Ephemeral path check
    assert _is_ephemeral_test_file(".pytest_cache/v/cache") is True
    assert _is_ephemeral_test_file("__pycache__/foo.cpython-312.pyc") is True
    assert _is_ephemeral_test_file("coverage/lcov.info") is True

    # 2. Setup QA contract allowing only .sync/reviews/**
    contract_dir = tmp_path / ".sync" / "contracts"
    contract_dir.mkdir(parents=True, exist_ok=True)
    contract_yaml = """
schema_version: 1
work_order_id: WO-026
agent: gemma
write_mode: read-write
scope:
  allow:
    - .sync/reviews/**
budget:
  max_files_touched: 5
"""
    (contract_dir / "WO-026.yaml").write_text(contract_yaml, encoding="utf-8")

    task = HarnessTask(
        identifier="WO-026",
        title="Mandatory QA review for work order WO-026",
        kind="validation",
        work_order_id="WO-026",
        work_order_type="QA",
        path=tmp_path / ".sync" / "work-orders" / "ACTIVE" / "WO-026.yaml",
        body="Verify deliverables",
        query="",
    )
    decision = HarnessDecision(
        status="completed",
        summary="QA passed",
        report_markdown="QA passed",
        blockers=(),
        release_target=None,
        retrieval_queries=(),
        uncertainty=None,
        modified_files=[".sync/reviews/qa/WO-026.json"],
    )

    # QA's observed files may include process side effects like data/cards.json
    # verify_post_execution must safely ignore undeclared non-review files during QA validation
    observed_with_side_effects = (".sync/reviews/qa/WO-026.json", "data/cards.json")
    verify_post_execution(tmp_path, "gemma", task, decision, observed_files=observed_with_side_effects)




