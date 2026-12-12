"""QA defect routing: a QA turn blocked on failing tests must route the defect
back to the developer work order instead of retrying QA on the same failing
suite (which can only trip the loop guard again).

Covers:
1. Routing on a named verdict: a NEEDS_CHANGES verdict file naming a completed
   work order re-opens that work order and dispatches a rework turn.
2. Hold-back: the QA work order is not re-dispatched until every rework target
   has re-completed; after rework, a fresh QA turn is dispatched.
3. Routing on deliverable-path evidence when no verdict file exists, while the
   QA work order's own test suite is never chosen as a rework target.
4. Governance failures (contract violations) are NOT defect-routed — they keep
   the Architect recovery path.
5. RunState roundtrip preserves qa_rework_targets.
6. The runner's QA system prompt carries the scan-ordering and defect
   finalization doctrine, and is wired into the gemma turn's system message.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import yaml

from tests.test_lifecycle_supervisor import MockSessionManager
from validators.kernel.daemon.supervisor import (
    AdvanceResult,
    LifecycleSupervisor,
    Phase,
    RunState,
)
from validators.harness.runner import (
    AgentRunner,
    GovernedToolRuntime,
    HarnessTask,
    LLMRequest,
    QA_SYSTEM_PROMPT,
    EchoLLMProvider,
)
from validators.harness.retrieval import RetrievalBatch
from validators.kernel.providers.models import Message


def _write_worker_yaml(ws: Path, wo_id: str, agent: str, deliverable: str | None) -> None:
    wo_dir = ws / ".sync" / "work-orders" / "ACTIVE"
    wo_dir.mkdir(parents=True, exist_ok=True)
    record: dict[str, Any] = {
        "id": wo_id,
        "type": "FEATURE",
        "title": f"Task {wo_id}",
        "status": "ACTIVE",
        "assigned_agents": [agent],
        "dependencies": [],
        "deliverable": {"type": "code", "description": f"{wo_id} deliverable"},
    }
    if deliverable:
        record["deliverable"]["path"] = deliverable
    (wo_dir / f"{wo_id}.yaml").write_text(
        yaml.safe_dump(record, sort_keys=False), encoding="utf-8"
    )


def _write_contract_yaml(ws: Path, wo_id: str, agent: str) -> None:
    contract_dir = ws / ".sync" / "contracts"
    contract_dir.mkdir(parents=True, exist_ok=True)
    record = {
        "schema_version": 1,
        "agent_id": agent,
        "work_order": wo_id,
        "identity": {"role": "qa", "reports_to": "claude"},
        "scope": {
            "allow": [{"module": "tests/**"}, {"module": ".sync/inbox/claude/**"}],
            "deny": [],
            "write": "read-write",
        },
        "budget": {"max_files_touched": 5, "max_tokens": 0},
    }
    (contract_dir / f"{wo_id}.yaml").write_text(
        yaml.safe_dump(record, sort_keys=False), encoding="utf-8"
    )


def _make_state(tmp_path: Path, worker_wo_ids: list[str]) -> tuple[LifecycleSupervisor, MockSessionManager, RunState]:
    mock_mgr = MockSessionManager(tmp_path)
    supervisor = LifecycleSupervisor(mock_mgr)
    state = supervisor.start_run("run-001", "Build landing page", tmp_path, "sess-001")
    state.phase = Phase.EXECUTING
    state.worker_wo_ids = list(worker_wo_ids)
    state.gitops_wo_id = "WO-005"
    return supervisor, mock_mgr, state


@pytest.mark.v1_legacy
def test_qa_blocked_turn_routes_defect_to_developer(tmp_path: Path) -> None:
    """A blocked gemma turn with a NEEDS_CHANGES verdict naming WO-001 re-opens
    WO-001 with a rework turn instead of retrying QA."""
    _write_worker_yaml(tmp_path, "WO-001", "gemini", "index.html")
    _write_worker_yaml(tmp_path, "WO-004", "gemma", "tests/test_animations.py")
    (tmp_path / "index.html").write_text("<h1>hi</h1>", encoding="utf-8")
    (tmp_path / "tests").mkdir(exist_ok=True)
    (tmp_path / "tests" / "test_animations.py").write_text("def test_x():\n    assert True\n", encoding="utf-8")
    reviews = tmp_path / ".sync" / "reviews"
    reviews.mkdir(parents=True, exist_ok=True)
    verdict = reviews / "WO-001-qa-verdict.md"
    verdict.write_text(
        "Verdict: NEEDS_CHANGES\nFailing: index.html is missing element with class 'welcome-text'\n",
        encoding="utf-8",
    )

    supervisor, mock_mgr, state = _make_state(tmp_path, ["WO-004", "WO-001"])
    state.completed_wo_ids = ["WO-001"]

    wo1_op = mock_mgr.start_turn("sess-001", "Build page", work_order_id="WO-001", agent_id="gemini")
    mock_mgr.complete_operation(wo1_op["operation_id"], "COMPLETED")
    wo4_op = mock_mgr.start_turn("sess-001", "QA page", work_order_id="WO-004", agent_id="gemma")
    mock_mgr.complete_operation(
        wo4_op["operation_id"],
        "BLOCKED",
        result={
            "status": "blocked",
            "summary": "QA found an application defect",
            "blockers": ["index.html missing element with class 'welcome-text'"],
            "commands_audit": [{"command": "pytest tests/test_animations.py", "returncode": 1}],
        },
    )

    res = supervisor.advance(state)

    assert res == AdvanceResult.WAITING_FOR_OPERATION
    assert state.phase == Phase.EXECUTING
    assert state.qa_rework_targets == {"WO-004": ["WO-001"]}
    assert "WO-001" not in state.completed_wo_ids
    # The blocked QA turn and the stale completed developer turn are consumed.
    assert wo4_op["operation_id"] in state.ignored_operation_ids
    assert wo1_op["operation_id"] in state.ignored_operation_ids
    # A rework turn was dispatched for the developer work order.
    rework_ops = [
        op for op in mock_mgr.list_operations()
        if op.get("work_order_id") == "WO-001" and op["operation_id"] != wo1_op["operation_id"]
    ]
    assert len(rework_ops) == 1
    assert "Rework work order WO-001" in rework_ops[0]["prompt"]
    assert "index.html" in rework_ops[0]["prompt"]
    assert rework_ops[0]["agent_id"] == "gemini"
    assert state.attempt_counts.get("WO-001") == 1 or state.retry_counts.get("WO-001") == 1
    # The consumed verdict is archived so it cannot re-trigger rework.
    assert not verdict.exists()
    consumed = list((reviews / "_consumed").glob("WO-001-qa-verdict*"))
    assert len(consumed) == 1
    # Both work orders are ACTIVE on disk for re-dispatch.
    wo1 = yaml.safe_load((tmp_path / ".sync" / "work-orders" / "ACTIVE" / "WO-001.yaml").read_text())
    wo4 = yaml.safe_load((tmp_path / ".sync" / "work-orders" / "ACTIVE" / "WO-004.yaml").read_text())
    assert wo1["status"] == "ACTIVE"
    assert wo4["status"] == "ACTIVE"


def test_qa_redispatch_waits_for_rework_completion(tmp_path: Path) -> None:
    """The QA work order stays held back until every rework target re-completes;
    then a fresh QA turn is dispatched."""
    _write_worker_yaml(tmp_path, "WO-001", "gemini", "index.html")
    _write_worker_yaml(tmp_path, "WO-004", "gemma", "tests/test_animations.py")
    (tmp_path / "index.html").write_text("<h1>hi</h1>", encoding="utf-8")
    (tmp_path / "tests").mkdir(exist_ok=True)
    (tmp_path / "tests" / "test_animations.py").write_text("def test_x():\n    assert True\n", encoding="utf-8")
    reviews = tmp_path / ".sync" / "reviews"
    reviews.mkdir(parents=True, exist_ok=True)
    (reviews / "WO-001-qa-verdict.md").write_text(
        "Verdict: NEEDS_CHANGES\nindex.html defect\n", encoding="utf-8"
    )

    supervisor, mock_mgr, state = _make_state(tmp_path, ["WO-004", "WO-001"])
    state.completed_wo_ids = ["WO-001"]
    wo1_op = mock_mgr.start_turn("sess-001", "Build page", work_order_id="WO-001", agent_id="gemini")
    mock_mgr.complete_operation(wo1_op["operation_id"], "COMPLETED")
    wo4_op = mock_mgr.start_turn("sess-001", "QA page", work_order_id="WO-004", agent_id="gemma")
    mock_mgr.complete_operation(
        wo4_op["operation_id"], "BLOCKED",
        result={"status": "blocked", "summary": "QA found defects", "blockers": ["index.html broken"]},
    )

    supervisor.advance(state)  # routes the defect
    assert state.qa_rework_targets == {"WO-004": ["WO-001"]}
    ops_before = len(mock_mgr.list_operations())

    # While rework is still in flight, the QA work order must not be re-dispatched.
    res = supervisor.advance(state)
    assert res == AdvanceResult.WAITING_FOR_OPERATION
    assert len(mock_mgr.list_operations()) == ops_before
    assert state.qa_rework_targets == {"WO-004": ["WO-001"]}

    # The rework turn completes; the next advance re-completes WO-001.
    rework_op = next(
        op for op in reversed(mock_mgr.list_operations())
        if op.get("work_order_id") == "WO-001" and op["operation_id"] != wo1_op["operation_id"]
    )
    mock_mgr.complete_operation(
        rework_op["operation_id"], "COMPLETED",
        result={"status": "completed", "summary": "fixed index.html", "modified_files": ["index.html"]},
    )
    from tests.review_helpers import qa_pass
    qa_pass(tmp_path, "WO-001")  # mandatory QA gate
    supervisor.advance(state)
    assert "WO-001" in state.completed_wo_ids

    # Now the QA work order is re-dispatched fresh.
    res = supervisor.advance(state)
    assert res == AdvanceResult.WAITING_FOR_OPERATION
    assert state.qa_rework_targets == {}
    qa_ops = [
        op for op in mock_mgr.list_operations()
        if op.get("work_order_id") == "WO-004" and op["operation_id"] != wo4_op["operation_id"]
    ]
    assert len(qa_ops) == 1
    assert qa_ops[0]["agent_id"] == "gemma"


def test_qa_blocked_without_verdict_routes_by_deliverable_path(tmp_path: Path) -> None:
    """Without a verdict file, the deliverable path named in the blocker routes
    the defect; the QA work order's own test suite is never a target."""
    _write_worker_yaml(tmp_path, "WO-001", "gemini", "index.html")
    _write_worker_yaml(tmp_path, "WO-004", "gemma", "tests/test_animations.py")

    supervisor, mock_mgr, state = _make_state(tmp_path, ["WO-004", "WO-001"])
    state.completed_wo_ids = ["WO-001"]
    wo1_op = mock_mgr.start_turn("sess-001", "Build page", work_order_id="WO-001", agent_id="gemini")
    mock_mgr.complete_operation(wo1_op["operation_id"], "COMPLETED")
    wo4_op = mock_mgr.start_turn("sess-001", "QA page", work_order_id="WO-004", agent_id="gemma")
    mock_mgr.complete_operation(
        wo4_op["operation_id"], "BLOCKED",
        result={
            "status": "blocked",
            "summary": "test_animations.py failed: Element with class 'welcome-text' not found in index.html",
            "blockers": ["AssertionError in test_animations.py: element missing in index.html"],
        },
    )

    res = supervisor.advance(state)

    assert res == AdvanceResult.WAITING_FOR_OPERATION
    assert state.qa_rework_targets == {"WO-004": ["WO-001"]}
    rework_ops = [
        op for op in mock_mgr.list_operations()
        if op.get("work_order_id") == "WO-001" and op["operation_id"] != wo1_op["operation_id"]
    ]
    assert len(rework_ops) == 1


def test_qa_governance_failure_keeps_architect_recovery_path(tmp_path: Path) -> None:
    """A contract-violation evidence packet is governance, not a defect finding:
    it must keep routing to the Architect recovery decision."""
    _write_worker_yaml(tmp_path, "WO-004", "gemma", "tests/test_animations.py")
    _write_contract_yaml(tmp_path, "WO-004", "gemma")

    supervisor, mock_mgr, state = _make_state(tmp_path, ["WO-004"])
    wo4_op = mock_mgr.start_turn("sess-001", "QA page", work_order_id="WO-004", agent_id="gemma")
    mock_mgr.complete_operation(
        wo4_op["operation_id"], "BLOCKED",
        result={
            "status": "blocked",
            "summary": "outside contract scope",
            "blockers": [],
            "failure": {
                "failure_code": "CONTRACT_SCOPE_VIOLATION",
                "canonical_message": "CONTRACT_SCOPE_VIOLATION: wrote outside allow scope",
            },
        },
    )

    res = supervisor.advance(state)

    assert res == AdvanceResult.WAITING_FOR_OPERATION
    assert state.phase == Phase.ARCHITECT_RECOVERY_DECISION
    assert state.qa_rework_targets == {}


def test_run_state_roundtrip_preserves_qa_rework_targets() -> None:
    state = RunState(
        run_id="run-rt", product_goal="goal", workspace="ws", session_id="sess",
    )
    state.qa_rework_targets = {"WO-004": ["WO-001", "WO-002"]}
    restored = RunState.from_dict(state.to_dict())
    assert restored.qa_rework_targets == {"WO-004": ["WO-001", "WO-002"]}


def test_qa_system_prompt_carries_defect_doctrine() -> None:
    text = QA_SYSTEM_PROMPT
    # Scan ordering: immediately after run_tests, regardless of outcome.
    assert "IMMEDIATELY after `run_tests`" in text
    assert "run_security_scan" in text
    assert "never skip it because tests already failed" in text
    # Product defects are reported in the worker result; supervisor owns verdict routing.
    assert "Do not write a verdict into an agent inbox" in text
    assert "the supervisor owns QA verdict routing" in text
    assert "routes the fix to the developer agent" in text
    assert "status 'blocked'" in text
    assert "Do NOT edit application source code" in text
    assert "Do NOT rewrite or re-run the test suite more than once" in text


def test_qa_turn_system_message_is_the_compiled_doctrine(tmp_path: Path, monkeypatch: Any) -> None:
    """The gemma branch wires QA_SYSTEM_PROMPT into the turn's system message."""
    from validators.kernel.providers.gateway import ProviderGateway

    captured: dict[str, Any] = {}

    def fake_gateway_run_loop(self: Any, messages: list[Message], **kwargs: Any) -> list[Message]:
        captured["messages"] = list(messages)
        captured["kwargs"] = kwargs
        return [
            Message.assistant(json.dumps({
                "status": "blocked",
                "summary": "QA found an application defect in index.html",
                "report_markdown": "index.html is missing .welcome-text",
                "modified_files": ["tests/test_animations.py"],
                "blockers": ["index.html missing element with class 'welcome-text'"],
            })),
        ]

    monkeypatch.setattr(ProviderGateway, "run_loop", fake_gateway_run_loop)

    stub_gateway = SimpleNamespace(run_loop=fake_gateway_run_loop, written_files=[], contract=None)
    runtime = GovernedToolRuntime(
        workspace=SimpleNamespace(root=tmp_path, attempt_id="attempt-test"), gateway=stub_gateway,
    )
    runner = AgentRunner(tmp_path, "gemma", llm_provider=EchoLLMProvider())
    task = HarnessTask(
        kind="work_order",
        identifier="WO-004",
        path=tmp_path,
        title="QA animations",
        body="",
        query="",
        work_order_id="WO-004",
        deliverable_path="tests/test_animations.py",
    )
    request = LLMRequest(
        agent="gemma",
        session_count=1,
        task=task,
        context=None,
        retrieval=RetrievalBatch(
            results=(), evidence=(), searches_used=0, cache_hits=0,
            cap_exhausted=False, mode="internal_only", cost_estimate=0.0,
        ),
    )

    record = runner._complete_request(request, runtime)

    messages = captured["messages"]
    assert messages[0].content.startswith(QA_SYSTEM_PROMPT)
    assert captured["kwargs"]["required_deliverable"] == "tests/test_animations.py"
    assert record.payload["status"] == "blocked"
    assert record.payload["blockers"], "defect finding must surface as a blocker"


@pytest.mark.v1_legacy
def test_qa_completed_turn_with_defect_verdict_routes_to_developer(tmp_path: Path) -> None:
    """When a gemma turn completes its tools with status 'completed' but authored a
    NEEDS_CHANGES verdict naming WO-001, the supervisor routes the defect to WO-001
    instead of completing without rework."""
    _write_worker_yaml(tmp_path, "WO-001", "gemini", "index.html")
    _write_worker_yaml(tmp_path, "WO-004", "gemma", "tests/test_animations.py")
    (tmp_path / "index.html").write_text("<h1>hi</h1>", encoding="utf-8")
    (tmp_path / "tests").mkdir(exist_ok=True)
    (tmp_path / "tests" / "test_animations.py").write_text("def test_x(): assert True\n", encoding="utf-8")
    reviews = tmp_path / ".sync" / "reviews"
    reviews.mkdir(parents=True, exist_ok=True)
    verdict = reviews / "WO-001-qa-verdict.md"
    verdict.write_text(
        "Verdict: NEEDS_CHANGES\nDeliverable: index.html missing .welcome-text\n",
        encoding="utf-8",
    )

    supervisor, mock_mgr, state = _make_state(tmp_path, ["WO-004", "WO-001"])
    state.completed_wo_ids = ["WO-001"]

    wo1_op = mock_mgr.start_turn("sess-001", "Build page", work_order_id="WO-001", agent_id="gemini")
    mock_mgr.complete_operation(wo1_op["operation_id"], "COMPLETED")
    wo4_op = mock_mgr.start_turn("sess-001", "QA page", work_order_id="WO-004", agent_id="gemma")
    mock_mgr.complete_operation(
        wo4_op["operation_id"],
        "COMPLETED",
        result={
            "status": "completed",
            "summary": "QA completed turn via tools",
            "commands_audit": [],
            "tool_calls_audit": [
                {"tool": "run_tests"},
                {"tool": "run_security_scan"},
            ],
        },
    )

    res = supervisor.advance(state)

    assert res == AdvanceResult.WAITING_FOR_OPERATION
    assert state.phase == Phase.EXECUTING
    assert state.qa_rework_targets == {"WO-004": ["WO-001"]}
    assert "WO-001" not in state.completed_wo_ids
    assert wo4_op["operation_id"] in state.ignored_operation_ids
    assert wo1_op["operation_id"] in state.ignored_operation_ids
    rework_ops = [
        op for op in mock_mgr.list_operations()
        if op.get("work_order_id") == "WO-001" and op["operation_id"] != wo1_op["operation_id"]
    ]
    assert len(rework_ops) == 1
    assert "Rework work order WO-001" in rework_ops[0]["prompt"]


def test_qa_work_order_never_retries_itself_on_qa_verdict(tmp_path: Path) -> None:
    """A QA work order must never evaluate _check_qa_verdict against itself, preventing
    infinite self-retry loops when a verdict file references the QA work order ID."""
    _write_worker_yaml(tmp_path, "WO-001", "gemini", "index.html")
    _write_worker_yaml(tmp_path, "WO-004", "gemma", "tests/test_animations.py")
    (tmp_path / "index.html").write_text("<h1>hi</h1>", encoding="utf-8")
    (tmp_path / "tests").mkdir(exist_ok=True)
    (tmp_path / "tests" / "test_animations.py").write_text("def test_x(): assert True\n", encoding="utf-8")
    claude_inbox = tmp_path / ".sync" / "inbox" / "claude"
    claude_inbox.mkdir(parents=True, exist_ok=True)
    # A verdict file named with the QA WO ID itself
    verdict = claude_inbox / "WO-004-qa-verdict.md"
    verdict.write_text(
        "# QA Verdict for WO-004\n## Status: NEEDS_CHANGES\nDependency missing in environment\n",
        encoding="utf-8",
    )

    supervisor, mock_mgr, state = _make_state(tmp_path, ["WO-001", "WO-004"])
    state.completed_wo_ids = ["WO-001"]

    # _check_qa_verdict on the QA work order must return None
    assert supervisor._check_qa_verdict("WO-004", tmp_path) is None

    wo4_op = mock_mgr.start_turn("sess-001", "QA page", work_order_id="WO-004", agent_id="gemma")
    mock_mgr.complete_operation(
        wo4_op["operation_id"],
        "COMPLETED",
        result={
            "status": "completed",
            "summary": "QA completed",
            "tool_calls_audit": [
                {"tool": "run_tests"},
                {"tool": "run_security_scan"},
            ],
        },
    )

    res = supervisor.advance(state)

    # QA completes without re-triggering itself on its own verdict file
    assert "WO-004" in state.completed_wo_ids
    assert state.retry_counts.get("WO-004", 0) == 0


@pytest.mark.v1_legacy
def test_qa_completed_turn_with_deliverable_defect_routes_rework_to_developer(tmp_path: Path) -> None:
    """When a QA turn completes but authored a NEEDS_CHANGES verdict naming a deliverable path
    (e.g. index.html) instead of an explicit WO ID, supervisor routes rework to the developer WO
    owning index.html (WO-001)."""
    _write_worker_yaml(tmp_path, "WO-001", "gemini", "index.html")
    _write_worker_yaml(tmp_path, "WO-004", "gemma", "tests/test_animations.py")
    (tmp_path / "index.html").write_text("<h1>hi</h1>", encoding="utf-8")
    (tmp_path / "tests").mkdir(exist_ok=True)
    (tmp_path / "tests" / "test_animations.py").write_text("def test_x(): assert True\n", encoding="utf-8")
    claude_inbox = tmp_path / ".sync" / "inbox" / "claude"
    claude_inbox.mkdir(parents=True, exist_ok=True)
    verdict = claude_inbox / "WO-004-qa-verdict.md"
    verdict.write_text(
        "# QA Verdict: WO-004\n## Status: NEEDS_CHANGES\n"
        "Blocker: index.html is missing element with id='animated-text'\n",
        encoding="utf-8",
    )

    supervisor, mock_mgr, state = _make_state(tmp_path, ["WO-001", "WO-004"])
    state.completed_wo_ids = ["WO-001"]

    wo1_op = mock_mgr.start_turn("sess-001", "Build page", work_order_id="WO-001", agent_id="gemini")
    mock_mgr.complete_operation(wo1_op["operation_id"], "COMPLETED")

    wo4_op = mock_mgr.start_turn("sess-001", "QA page", work_order_id="WO-004", agent_id="gemma")
    mock_mgr.complete_operation(
        wo4_op["operation_id"],
        "COMPLETED",
        result={
            "status": "completed",
            "summary": "QA executed tests",
            "tool_calls_audit": [
                {"tool": "run_tests"},
                {"tool": "run_security_scan"},
            ],
        },
    )

    res = supervisor.advance(state)

    assert res == AdvanceResult.WAITING_FOR_OPERATION
    assert state.qa_rework_targets == {"WO-004": ["WO-001"]}
    assert "WO-001" not in state.completed_wo_ids
    assert "WO-004" not in state.completed_wo_ids
    rework_ops = [
        op for op in mock_mgr.list_operations()
        if op.get("work_order_id") == "WO-001" and op["operation_id"] != wo1_op["operation_id"]
    ]
    assert len(rework_ops) == 1
    assert "Rework work order WO-001" in rework_ops[0]["prompt"]
    assert "index.html" in rework_ops[0]["prompt"]


@pytest.mark.v1_legacy
def test_qa_defect_routing_resets_retry_budget_for_previously_exhausted_worker(tmp_path: Path) -> None:
    """When a worker used all retries in initial dev, QA defect routing resets its budget to allow rework."""
    _write_worker_yaml(tmp_path, "WO-001", "gemini", "index.html")
    _write_worker_yaml(tmp_path, "WO-004", "gemma", "tests/test_animations.py")
    (tmp_path / "index.html").write_text("<html></html>\n", encoding="utf-8")
    (tmp_path / "tests").mkdir(exist_ok=True)
    (tmp_path / "tests" / "test_animations.py").write_text("def test_x(): assert True\n", encoding="utf-8")
    claude_inbox = tmp_path / ".sync" / "inbox" / "claude"
    claude_inbox.mkdir(parents=True, exist_ok=True)
    verdict = claude_inbox / "WO-004-qa-verdict.md"
    verdict.write_text(
        "# QA Verdict: WO-004\n## Status: NEEDS_CHANGES\n"
        "Blocker: index.html is missing element with id='animated-text'\n",
        encoding="utf-8",
    )

    supervisor, mock_mgr, state = _make_state(tmp_path, ["WO-001", "WO-004"])
    state.completed_wo_ids = ["WO-001"]
    # Simulate WO-001 having used all 2 retries in initial development
    state.retry_counts["WO-001"] = state.max_retries
    state.failed_wo_ids = ["WO-001"]

    wo4_op = mock_mgr.start_turn("sess-001", "QA page", work_order_id="WO-004", agent_id="gemma")
    mock_mgr.complete_operation(
        wo4_op["operation_id"],
        "COMPLETED",
        result={
            "status": "completed",
            "summary": "QA executed tests",
            "tool_calls_audit": [
                {"tool": "run_tests"},
                {"tool": "run_security_scan"},
            ],
        },
    )

    res = supervisor.advance(state)

    assert res == AdvanceResult.WAITING_FOR_OPERATION
    assert "WO-001" not in state.failed_wo_ids
    # Rework dispatch consumed 1 attempt of the reset fresh budget
    assert state.attempt_counts.get("WO-001") == 1 or state.retry_counts.get("WO-001") == 1
    # Verdict file should be moved to _consumed
    consumed = tmp_path / ".sync" / "reviews" / "_consumed"
    assert consumed.is_dir()
    assert any("WO-004-qa-verdict" in p.name for p in consumed.glob("*.md"))


def test_integration_rework_resets_retry_budget_for_reworkable_wos(tmp_path: Path) -> None:
    """Integration review blocker routing clears failed status, resets retry budget, and unarchives deliverable."""
    _write_worker_yaml(tmp_path, "WO-002", "codex", "src/app.py")
    (tmp_path / "src").mkdir(exist_ok=True)
    (tmp_path / "src" / "app.py").write_text("SECRET_KEY = 'hardcoded'\n", encoding="utf-8")

    # Move WO-002 to completed
    active_wo = tmp_path / ".sync" / "work-orders" / "ACTIVE" / "WO-002.yaml"
    completed_dir = tmp_path / ".sync" / "work-orders" / "COMPLETED"
    completed_dir.mkdir(parents=True, exist_ok=True)
    active_wo.rename(completed_dir / "WO-002.yaml")

    mock_mgr = MockSessionManager(tmp_path)
    supervisor = LifecycleSupervisor(mock_mgr)
    state = supervisor.start_run("run-int", "Goal", tmp_path, "sess-int")
    state.phase = Phase.INTEGRATION_REVIEW
    state.worker_wo_ids = ["WO-002"]
    state.completed_wo_ids = ["WO-002"]
    state.max_retries = 2
    state.retry_counts["WO-002"] = 2
    state.failed_wo_ids = ["WO-002"]

    # Dispatch integration review operation
    int_op = mock_mgr.start_turn("sess-int", "Integration review", work_order_id="WO-REV", role="architect")
    state.integration_operation_id = int_op["operation_id"]
    state.integration_wo_id = "WO-REV"

    # Complete integration review as BLOCKED with blocker in src/app.py
    mock_mgr.complete_operation(
        int_op["operation_id"],
        "BLOCKED",
        result={
            "status": "blocked",
            "blockers": ["Hardcoded secret key in src/app.py"],
            "blocker_details": [
                {"finding": "Hardcoded secret key", "path": "src/app.py", "remediation": "Use env var"}
            ],
        },
    )

    res = supervisor.advance(state)

    assert res == AdvanceResult.WAITING_FOR_OPERATION
    assert state.phase == Phase.EXECUTING
    assert state.integration_rework_rounds == 1
    assert "WO-002" not in state.completed_wo_ids
    assert "WO-002" not in state.failed_wo_ids
    assert state.retry_counts["WO-002"] == 0
    # Deliverable WO-002 unarchived to ACTIVE
    assert (tmp_path / ".sync" / "work-orders" / "ACTIVE" / "WO-002.yaml").is_file()


def test_qa_rework_target_unarchived_and_registered_in_worker_wo_ids(tmp_path: Path) -> None:
    """When a QA rework target is not in worker_wo_ids and archived on disk,
    _advance_executing unarchives it, registers it in worker_wo_ids, and dispatches it."""
    _write_worker_yaml(tmp_path, "WO-002", "codex", "src/backend.py")
    _write_worker_yaml(tmp_path, "WO-004", "gemma", "tests/test_backend.py")
    (tmp_path / "src").mkdir(exist_ok=True)
    (tmp_path / "src" / "backend.py").write_text("print('hello')", encoding="utf-8")
    (tmp_path / "tests").mkdir(exist_ok=True)
    (tmp_path / "tests" / "test_backend.py").write_text("def test_b(): pass", encoding="utf-8")

    # Move WO-002 to COMPLETED
    active_wo = tmp_path / ".sync" / "work-orders" / "ACTIVE" / "WO-002.yaml"
    completed_dir = tmp_path / ".sync" / "work-orders" / "COMPLETED"
    completed_dir.mkdir(parents=True, exist_ok=True)
    active_wo.rename(completed_dir / "WO-002.yaml")

    mock_mgr = MockSessionManager(tmp_path)
    supervisor = LifecycleSupervisor(mock_mgr)
    state = supervisor.start_run("run-qa-target", "Goal", tmp_path, "sess-qa-target")
    state.phase = Phase.EXECUTING
    # WO-002 is NOT in worker_wo_ids initially (e.g. from state loaded after completion)
    state.worker_wo_ids = ["WO-004"]
    state.completed_wo_ids = []
    state.qa_rework_targets = {"WO-004": ["WO-002"]}

    res = supervisor.advance(state)

    assert res == AdvanceResult.WAITING_FOR_OPERATION
    assert "WO-002" in state.worker_wo_ids
    assert (tmp_path / ".sync" / "work-orders" / "ACTIVE" / "WO-002.yaml").is_file()
    # WO-002 turn was dispatched
    dispatched = [
        op for op in mock_mgr.list_operations()
        if op.get("work_order_id") == "WO-002"
    ]
    assert len(dispatched) == 1
    assert dispatched[0]["agent_id"] == "codex"


def test_check_qa_verdict_ignores_verdicts_explicitly_targeting_other_wos(tmp_path: Path) -> None:
    """_check_qa_verdict for WO-002 must ignore verdict files targeting WO-004, even if deliverable name is mentioned."""
    _write_worker_yaml(tmp_path, "WO-002", "codex", "src/app.py")
    _write_worker_yaml(tmp_path, "WO-004", "gemma", "tests/test_suite.py")

    inbox = tmp_path / ".sync" / "inbox" / "claude"
    inbox.mkdir(parents=True, exist_ok=True)
    other_verdict = inbox / "WO-004-qa-verdict.md"
    other_verdict.write_text(
        "# QA Verdict for WO-004 (Integration Review Round 2/2)\n"
        "**Status:** NEEDS_CHANGES\n"
        "**Verdict:** BLOCKED\n\n"
        "Security defects found in `src/app.py`: Hardcoded Secret Key.\n",
        encoding="utf-8",
    )

    mock_mgr = MockSessionManager(tmp_path)
    supervisor = LifecycleSupervisor(mock_mgr)

    # When checking WO-002, the WO-004 verdict must NOT match
    assert supervisor._check_qa_verdict("WO-002", tmp_path) is None
    assert supervisor._get_qa_feedback("WO-002", tmp_path) == ""

    # When an actual verdict for WO-002 is written, it matches
    wo2_verdict = inbox / "WO-002-qa-verdict.md"
    wo2_verdict.write_text("Status: NEEDS_CHANGES\nFix the database schema\n", encoding="utf-8")
    assert supervisor._check_qa_verdict("WO-002", tmp_path) == "NEEDS_CHANGES"
    assert "Fix the database schema" in supervisor._get_qa_feedback("WO-002", tmp_path)


def test_delegation_brief_reaches_the_worker_dispatch_prompt(tmp_path: Path) -> None:
    """A ``delegate_task`` briefing must be injected into the worker's prompt.

    ``delegate_task`` writes ``{ts}_{actor}_delegation.md`` into the target
    agent's inbox, but the supervisor only accepted ``verdict``/``review``
    filenames, so a hand-authored defect brief never reached its worker. A
    briefing is addressed to the worker and is injected whole, without needing
    a verdict token.
    """
    _write_worker_yaml(tmp_path, "WO-008", "gemini", "script.js")
    inbox = tmp_path / ".sync" / "inbox" / "gemini"
    inbox.mkdir(parents=True, exist_ok=True)
    brief = inbox / "20261105_131910_claude_delegation.md"
    brief.write_text(
        "# Delegated Task: Frontend\n\n"
        "**To:** gemini (frontend)\n\n"
        "### Instructions\n"
        "You are fixing Work Order WO-008 targeting script.js.\n"
        "Repro: 2, +, 3, = displays 25 (expected 5).\n",
        encoding="utf-8",
    )

    mock_mgr = MockSessionManager(tmp_path)
    supervisor = LifecycleSupervisor(mock_mgr)

    feedback = supervisor._get_qa_feedback("WO-008", tmp_path)
    assert "displays 25 (expected 5)" in feedback

    # A briefing is not a judgement: it must not set the work order's QA status.
    assert supervisor._check_qa_verdict("WO-008", tmp_path) is None

    # A QA verdict derived from running the deliverable outranks the briefing,
    # even when the briefing was written later.
    verdict = tmp_path / ".sync" / "reviews" / "WO-008-review.md"
    verdict.parent.mkdir(parents=True, exist_ok=True)
    verdict.write_text("Status: NEEDS_CHANGES\n2 + 3 = returns 25, expected 5\n", encoding="utf-8")
    assert "returns 25, expected 5" in supervisor._get_qa_feedback("WO-008", tmp_path)


def test_task_contract_extracts_and_renders_critical_turn_instructions(tmp_path: Path) -> None:
    """When a task includes Turn Instructions, compile_worker_task_contract extracts them and renders the directive banner."""
    from validators.harness.task_contract import compile_worker_task_contract, render_task_block, render_worker_system

    task = SimpleNamespace(
        work_order_id="WO-002",
        deliverable_path="src/app.py",
        title="Backend Core & Database",
        body=(
            "Implement the backend infrastructure: 1. Database... 2. Authentication...\n\n"
            "Turn Instructions:\n"
            "CRITICAL: Fix hardcoded SECRET_KEY and disable debug mode in src/app.py."
        ),
        identifier="WO-002",
    )
    wo_data = {
        "id": "WO-002",
        "title": "Backend Core & Database",
        "description": "Implement the backend infrastructure: 1. Database... 2. Authentication...",
    }

    contract = compile_worker_task_contract(task, wo_data, None, tmp_path)
    assert contract.get("critical_turn_instructions") == "CRITICAL: Fix hardcoded SECRET_KEY and disable debug mode in src/app.py."

    task_block = render_task_block(contract)
    assert "CRITICAL TURN INSTRUCTIONS (PRIMARY DIRECTIVE" in task_block
    assert "Fix hardcoded SECRET_KEY" in task_block

    system_prompt = render_worker_system(contract)
    assert "CRITICAL DIRECTIVE: Satisfy all instructions in 'critical_turn_instructions'" in system_prompt







def test_qa_defect_routing_prioritizes_deliverable_owner_over_hallucinated_wo(tmp_path: Path) -> None:
    """When QA verdict hallucinates that WO-006 owns index.html, supervisor correctly
    routes rework to WO-001 (the actual deliverable owner in the contract)."""
    # WO-001 owns index.html
    _write_worker_yaml(tmp_path, "WO-001", "gemini", "index.html")
    # WO-006 owns assets/css/styles.css
    _write_worker_yaml(tmp_path, "WO-006", "gemini", "assets/css/styles.css")
    # WO-004 is QA
    _write_worker_yaml(tmp_path, "WO-004", "gemma", "tests/test_qa.py")

    (tmp_path / "index.html").write_text("<html><body>no hooks</body></html>", encoding="utf-8")
    (tmp_path / "assets" / "css").mkdir(parents=True, exist_ok=True)
    (tmp_path / "assets" / "css" / "styles.css").write_text("body { color: red; }", encoding="utf-8")
    (tmp_path / "tests").mkdir(exist_ok=True)
    (tmp_path / "tests" / "test_qa.py").write_text("def test_x(): assert False", encoding="utf-8")

    reviews = tmp_path / ".sync" / "reviews"
    reviews.mkdir(parents=True, exist_ok=True)
    # Gemma authors a verdict file named WO-006-qa-verdict claiming WO-006 owns index.html
    verdict = reviews / "WO-006-qa-verdict-20261028.md"
    verdict.write_text(
        "# QA Verdict: NEEDS_CHANGES — WO-006\n"
        "## Defective Deliverable\n"
        "- index.html (owning developer work order WO-006)\n"
        "## Failing Assertions\n"
        "Missing Integration hooks in index.html: navbar, hero, services.\n",
        encoding="utf-8",
    )

    supervisor, mock_mgr, state = _make_state(tmp_path, ["WO-001", "WO-006", "WO-004"])
    state.completed_wo_ids = ["WO-001", "WO-006"]

    wo4_op = mock_mgr.start_turn("sess-001", "QA turn", work_order_id="WO-004", agent_id="gemma")
    mock_mgr.complete_operation(
        wo4_op["operation_id"],
        "BLOCKED",
        result={
            "status": "blocked",
            "summary": "QA reported defects in index.html",
            "blockers": ["Defective Deliverable: index.html (owning developer work order WO-006)"],
        },
    )

    res = supervisor.advance(state)

    assert res == AdvanceResult.WAITING_FOR_OPERATION
    # Must route to WO-001 (index.html owner), NOT WO-006!
    assert state.qa_rework_targets == {"WO-004": ["WO-001"]}
    assert "WO-001" not in state.completed_wo_ids
    assert "WO-006" in state.completed_wo_ids  # WO-006 remains completed

    rework_ops = [
        op for op in mock_mgr.list_operations()
        if op.get("work_order_id") == "WO-001"
    ]
    assert len(rework_ops) == 1
    assert "Rework work order WO-001" in rework_ops[0]["prompt"]
    assert "index.html" in rework_ops[0]["prompt"]


def test_handle_qa_evidence_gap_contention_error_does_not_fail_work_order(tmp_path: Path) -> None:
    """When manager.start_turn raises OperationContentionError during QA retry,
    the work order is NOT marked as failed and the attempt count is preserved."""
    from validators.kernel.daemon.supervisor import OperationContentionError

    _write_worker_yaml(tmp_path, "WO-004", "gemma", "tests/test_qa.py")
    supervisor, mock_mgr, state = _make_state(tmp_path, ["WO-004"])
    state.phase = Phase.EXECUTING
    state.attempt_counts["WO-004"] = 1

    op = {
        "operation_id": "op-qa-1",
        "work_order_id": "WO-004",
        "result": {"status": "blocked", "summary": "incomplete run"},
    }

    # Simulate start_turn raising OperationContentionError
    def raise_contention(*args, **kwargs):
        raise OperationContentionError("session already has an active operation")

    mock_mgr.start_turn = raise_contention

    res = supervisor._handle_qa_evidence_gap(state, tmp_path, "WO-004", op, "no test results produced")

    assert res == AdvanceResult.WAITING_FOR_OPERATION
    assert "WO-004" not in state.failed_wo_ids
    assert state.retry_counts.get("WO-004", 0) == 0  # Rolled back!


def test_qa_json_verdict_ingestion_and_formatting(tmp_path: Path) -> None:
    """A structured JSON QA verdict (.sync/reviews/qa/{wo_id}.json) must be
    ingested and formatted into human-readable Markdown for worker dispatch."""
    import json
    _write_worker_yaml(tmp_path, "WO-002", "gemini", "script.js")
    qa_dir = tmp_path / ".sync" / "reviews" / "qa"
    qa_dir.mkdir(parents=True, exist_ok=True)
    verdict_json = qa_dir / "WO-002.json"
    verdict_json.write_text(
        json.dumps({
            "schema": "stackmind.qa-verdict.v1",
            "work_order_id": "WO-002",
            "verdict": "FAIL",
            "reviewer": "gemma",
            "findings": [
                {
                    "severity": "major",
                    "detail": "Operator evaluation broken: 2+3 evaluates to 25 instead of 5",
                    "reproduce": "test_behavioral_case[addition]",
                }
            ],
            "criteria": [
                {
                    "id": "CR-2",
                    "description": "Add/subtract/multiply/divide pass",
                    "outcome": "FAIL",
                    "evidence": "addition got '25' expected '5'",
                }
            ],
            "required_actions": [
                "Fix arithmetic evaluation in script.js",
            ],
            "evidence": [
                {
                    "command": "run_tests tests/test_qa_verification.py",
                    "passed": False,
                    "result": "25 collected, 16 passed, 9 failed",
                }
            ],
        }),
        encoding="utf-8",
    )

    mock_mgr = MockSessionManager(tmp_path)
    supervisor = LifecycleSupervisor(mock_mgr)

    # 1. Verdict checking recognises JSON verdict as NEEDS_CHANGES
    assert supervisor._check_qa_verdict("WO-002", tmp_path) == "NEEDS_CHANGES"

    # 2. Worker feedback extraction formats JSON into rich Markdown
    feedback = supervisor._get_qa_feedback("WO-002", tmp_path)
    assert "# QA Review Verdict: FAIL" in feedback
    assert "Operator evaluation broken: 2+3 evaluates to 25 instead of 5" in feedback
    assert "(Repro: `test_behavioral_case[addition]`)" in feedback
    assert "CR-2" in feedback
    assert "Fix arithmetic evaluation in script.js" in feedback
    assert "run_tests tests/test_qa_verification.py" in feedback


def test_qa_markdown_verdict_with_fail_token_ingested(tmp_path: Path) -> None:
    """A Markdown QA review (.sync/reviews/{wo_id}.md) with Verdict: FAIL
    must be recognized as NEEDS_CHANGES and returned in feedback."""
    _write_worker_yaml(tmp_path, "WO-002", "gemini", "script.js")
    reviews_dir = tmp_path / ".sync" / "reviews"
    reviews_dir.mkdir(parents=True, exist_ok=True)
    review_file = reviews_dir / "WO-002.md"
    review_file.write_text(
        "# QA Review — WO-002\n\n"
        "## Verdict: FAIL\n\n"
        "### Reproducible failures\n"
        "- addition: '25' vs '5'\n"
        "- divide_by_zero: '0.1' vs 'Error'\n",
        encoding="utf-8",
    )

    mock_mgr = MockSessionManager(tmp_path)
    supervisor = LifecycleSupervisor(mock_mgr)

    assert supervisor._check_qa_verdict("WO-002", tmp_path) == "NEEDS_CHANGES"
    feedback = supervisor._get_qa_feedback("WO-002", tmp_path)
    assert "Verdict: FAIL" in feedback
    assert "addition: '25' vs '5'" in feedback


def test_is_qa_work_order_validation_and_test_paths(tmp_path: Path) -> None:
    """is_qa_work_order must recognize type: VALIDATION, type: TEST, and test paths."""
    from validators.harness.review_gate import is_qa_work_order, requires_qa

    wo_val = {
        "id": "WO-002",
        "type": "VALIDATION",
        "assigned_agents": ["gemini"],
        "deliverable": {"type": "code", "path": "tests/test_qa_verification.py"},
    }
    assert is_qa_work_order(wo_val) is True
    assert requires_qa(tmp_path, "WO-002", wo_val) is False

    wo_test = {
        "id": "WO-005",
        "type": "FEATURE",
        "assigned_agents": ["gemini"],
        "deliverable": {"type": "code", "path": "tests/test_something.py"},
    }
    assert is_qa_work_order(wo_test) is True
    assert requires_qa(tmp_path, "WO-005", wo_test) is False

    wo_app = {
        "id": "WO-004",
        "type": "FEATURE",
        "assigned_agents": ["gemini"],
        "deliverable": {"type": "code", "path": "script.js"},
    }
    assert is_qa_work_order(wo_app) is False
    assert requires_qa(tmp_path, "WO-004", wo_app) is True


def test_bugfix_order_prerequisite_unblocked_when_deliverable_present_on_disk(tmp_path: Path) -> None:
    """A BUGFIX work order depending on a blocked prerequisite can be satisfied
    when the prerequisite's deliverable is already present on disk to be repaired."""
    from validators.kernel.daemon.supervisor.dependencies import evaluate_dependencies, DependencyStatus

    # Create predecessor WO-004 (BLOCKED) with deliverable script.js
    (tmp_path / "script.js").write_text("broken code", encoding="utf-8")
    _write_worker_yaml(tmp_path, "WO-004", "gemini", "script.js")

    # Create bugfix WO-008 depending on WO-004
    wo_dir = tmp_path / ".sync" / "work-orders" / "ACTIVE"
    wo_dir.mkdir(parents=True, exist_ok=True)
    wo_file = wo_dir / "WO-008.yaml"
    wo_file.write_text(
        "id: WO-008\n"
        "type: BUGFIX\n"
        "title: Fix script.js defects\n"
        "dependencies:\n"
        "  - WO-004\n"
        "assigned_agents:\n"
        "  - gemini\n"
        "deliverable:\n"
        "  type: code\n"
        "  path: script.js\n",
        encoding="utf-8",
    )

    res = evaluate_dependencies(
        tmp_path,
        "WO-008",
        completed_ids=[],
        blocked_ids=["WO-004"],
        failed_ids=[],
        superseded_ids=[],
    )
    assert res.status == DependencyStatus.SATISFIED
    assert "deliverable present on disk for BUGFIX repair" in res.prerequisites[0].detail


def test_qa_passing_glyph_does_not_route_false_defect(tmp_path: Path) -> None:
    """When QA reports passing checkmarks/exit 0 on a deliverable (e.g. node --check ✅),
    it must NOT be treated as an active defect finding routing developer rework."""
    _write_worker_yaml(tmp_path, "WO-001", "codex", "src/server.js")
    _write_worker_yaml(tmp_path, "WO-004", "gemma", "tests/test_api.py")

    supervisor, mock_mgr, state = _make_state(tmp_path, ["WO-004", "WO-001"])
    state.completed_wo_ids = ["WO-001"]
    wo1_op = mock_mgr.start_turn("sess-001", "Build server", work_order_id="WO-001", agent_id="codex")
    mock_mgr.complete_operation(wo1_op["operation_id"], "COMPLETED")
    wo4_op = mock_mgr.start_turn("sess-001", "QA server", work_order_id="WO-004", agent_id="gemma")
    mock_mgr.complete_operation(
        wo4_op["operation_id"], "BLOCKED",
        result={
            "status": "blocked",
            "summary": "QA syntax checks complete: - src/server.js: node --check ✅ (passed exit 0)",
            "blockers": ["General verification gate blocked on environment setup"],
        },
    )

    res = supervisor.advance(state)

    # WO-001 must NOT be routed as a defect rework target because src/server.js passed!
    assert state.qa_rework_targets.get("WO-004") is None
    rework_ops = [
        op for op in mock_mgr.list_operations()
        if op.get("work_order_id") == "WO-001" and op["operation_id"] != wo1_op["operation_id"]
    ]
    assert len(rework_ops) == 0
    assert "WO-001" in state.completed_wo_ids


@pytest.mark.v1_legacy
def test_qa_verdict_contradictory_pass_with_failed_criteria_routed_as_defect(tmp_path: Path) -> None:
    """A QA review JSON with verdict: PASS but criteria.outcome: FAIL must be routed as a defect."""
    _write_worker_yaml(tmp_path, "WO-001", "codex", "src/server.js")
    _write_worker_yaml(tmp_path, "WO-004", "gemma", "tests/test_api.py")

    review_dir = tmp_path / ".sync" / "reviews" / "qa"
    review_dir.mkdir(parents=True, exist_ok=True)
    verdict_payload = {
        "work_order_id": "WO-001",
        "verdict": "PASS",
        "reviewer": "gemma",
        "criteria": [
            {"id": "syntax", "description": "Syntax check src/server.js", "outcome": "FAIL", "evidence": "Unexpected token"}
        ],
        "findings": [],
    }
    (review_dir / "WO-001.json").write_text(json.dumps(verdict_payload), encoding="utf-8")

    supervisor, mock_mgr, state = _make_state(tmp_path, ["WO-004", "WO-001"])
    state.completed_wo_ids = ["WO-001"]
    wo1_op = mock_mgr.start_turn("sess-001", "Build server", work_order_id="WO-001", agent_id="codex")
    mock_mgr.complete_operation(wo1_op["operation_id"], "COMPLETED")
    wo4_op = mock_mgr.start_turn("sess-001", "QA server", work_order_id="WO-004", agent_id="gemma")
    mock_mgr.complete_operation(wo4_op["operation_id"], "BLOCKED", result={"status": "blocked", "blockers": ["Syntax check failed"]})

    res = supervisor.advance(state)

    # Must identify WO-001 as a defect rework target despite verdict: PASS because criteria outcome was FAIL
    assert state.qa_rework_targets.get("WO-004") == ["WO-001"]


def test_published_wo_ids_sync_for_newly_discovered_wos(tmp_path: Path) -> None:
    """Newly added active worker work orders must sync into published_wo_ids so they are never skipped."""
    _write_worker_yaml(tmp_path, "WO-090", "codex", "src/auth.ts")
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "auth.ts").write_text("export const auth = true;\n", encoding="utf-8")

    supervisor, mock_mgr, state = _make_state(tmp_path, ["WO-090"])
    state.published_wo_ids = ["WO-001"]  # Stale published snapshot without WO-090

    # Simulate completed codex operation for WO-090
    op = mock_mgr.start_turn("sess-001", "Build auth", work_order_id="WO-090", agent_id="codex")
    mock_mgr.complete_operation(op["operation_id"], "COMPLETED", result={"status": "completed"})

    supervisor._advance_executing(state)

    # WO-090 must have been synced into published_wo_ids and not skipped
    assert "WO-090" in state.published_wo_ids


def test_dynamic_completion_record_for_legacy_completed_prerequisite(tmp_path: Path) -> None:
    """A legacy COMPLETED work order without a completion dict is dynamically satisfied when deliverable exists."""
    from validators.kernel.daemon.supervisor.dependencies import evaluate_dependencies, DependencyStatus

    # Create completed WO-040 without completion dict
    comp_dir = tmp_path / ".sync" / "work-orders" / "COMPLETED"
    comp_dir.mkdir(parents=True, exist_ok=True)
    wo40 = {
        "id": "WO-040",
        "status": "COMPLETED",
        "revision": 1,
        "dependencies": [],
        "deliverable": {"path": "src/schema.ts", "type": "code"},
    }
    (comp_dir / "WO-040.yaml").write_text(yaml.safe_dump(wo40), encoding="utf-8")
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "schema.ts").write_text("export const schema = {};\n", encoding="utf-8")

    # Create active WO-096 depending on WO-040
    active_dir = tmp_path / ".sync" / "work-orders" / "ACTIVE"
    active_dir.mkdir(parents=True, exist_ok=True)
    wo96 = {
        "id": "WO-096",
        "status": "ACTIVE",
        "dependencies": ["WO-040"],
        "deliverable": {"path": "src/migration.sql", "type": "code"},
    }
    (active_dir / "WO-096.yaml").write_text(yaml.safe_dump(wo96), encoding="utf-8")

    dep_res = evaluate_dependencies(tmp_path, "WO-096", completed_ids=["WO-040"])
    assert dep_res.status == DependencyStatus.SATISFIED


def test_delegate_task_resolves_architecture_alias(tmp_path: Path) -> None:
    """Delegating to 'architecture' or 'architect' must write to claude inbox."""
    from validators.kernel.tools import ToolGateway
    from validators.kernel.sandbox import ProcessSandbox
    from validators.kernel.boundary import RuntimeBoundary
    from validators.kernel.operations import OperationJournal
    from validators.kernel.identity import get_role_policy
    from validators.kernel.contract import AgentContract
    from validators.kernel.workspace import ScratchWorkspace

    ws = ScratchWorkspace.create(tmp_path, "test-wo-delegation")
    contract = AgentContract(
        agent_id="claude",
        work_order="WO-000",
        allow=("workspace/**",),
        deny=(),
        write_mode="read-write",
    ).freeze()
    policy = get_role_policy("claude")
    boundary = RuntimeBoundary(OperationJournal())

    gw = ToolGateway(
        workspace=ws,
        boundary=boundary,
        contract=contract,
        policy=policy,
        session_id="test-session",
        attempt_id="test-attempt",
        actor_id="claude",
        provider_id="custom",
    )
    res = gw.delegate_task("architecture", "Please inspect schema", ["src/schema.ts"])
    assert res.get("status") == "delegated"
    claude_inbox = ws.root / ".sync" / "inbox" / "claude"
    assert claude_inbox.is_dir()
    delegation_files = list(claude_inbox.glob("*_delegation.md"))
    assert len(delegation_files) == 1
    content = delegation_files[0].read_text(encoding="utf-8")
    assert "To:** claude" in content


def test_authoring_readiness_ignores_cancelled_and_superseded_work_orders(tmp_path: Path):
    """Verify that cancelled and superseded work orders without contracts do not fail readiness."""
    from validators.harness.authoring_readiness import validate_authoring_readiness
    import yaml

    active_dir = tmp_path / ".sync" / "work-orders" / "ACTIVE"
    cancelled_dir = tmp_path / ".sync" / "work-orders" / "CANCELLED"
    contracts_dir = tmp_path / ".sync" / "contracts"
    active_dir.mkdir(parents=True, exist_ok=True)
    cancelled_dir.mkdir(parents=True, exist_ok=True)
    contracts_dir.mkdir(parents=True, exist_ok=True)

    # WO-001 is active and has a contract
    (active_dir / "WO-001.yaml").write_text(yaml.safe_dump({
        "id": "WO-001", "type": "FEATURE", "status": "ACTIVE", "assigned_agents": ["codex"], "deliverable": {"type": "code", "path": "src/a.ts"}
    }), encoding="utf-8")
    (contracts_dir / "WO-001.yaml").write_text(yaml.safe_dump({
        "schema_version": 1, "work_order": "WO-001", "agent_id": "codex", "scope": {"allow": [{"module": "src/a.ts"}], "deny": [], "write": "read-write"}
    }), encoding="utf-8")

    # WO-087 is in CANCELLED/ and also has a zombie copy in ACTIVE/, with NO contract
    (cancelled_dir / "WO-087.yaml").write_text(yaml.safe_dump({
        "id": "WO-087", "type": "FEATURE", "status": "CANCELLED", "assigned_agents": ["codex"], "deliverable": {"type": "code", "path": "src/b.ts"}
    }), encoding="utf-8")
    (active_dir / "WO-087.yaml").write_text(yaml.safe_dump({
        "id": "WO-087", "type": "FEATURE", "status": "ACTIVE", "assigned_agents": ["codex"], "deliverable": {"type": "code", "path": "src/b.ts"}
    }), encoding="utf-8")

    res = validate_authoring_readiness(tmp_path, planning_wo_id="WO-000", superseded_wo_ids=["WO-087"])
    missing_contracts = [i for i in res.issues if i.code == "MISSING_CONTRACT"]
    assert len(missing_contracts) == 0, f"Expected no MISSING_CONTRACT issues, got: {missing_contracts}"


def test_unblock_in_flight_work_orders_purges_zombie_cancelled_active_copies(tmp_path: Path):
    """Verify that unblock_in_flight_work_orders unlinks zombie active copies and excludes them from worker_wo_ids."""
    from validators.kernel.daemon.supervisor.controls import _ControlsMixin
    from validators.kernel.daemon.supervisor.models import RunState, Phase
    import yaml

    active_dir = tmp_path / ".sync" / "work-orders" / "ACTIVE"
    cancelled_dir = tmp_path / ".sync" / "work-orders" / "CANCELLED"
    active_dir.mkdir(parents=True, exist_ok=True)
    cancelled_dir.mkdir(parents=True, exist_ok=True)

    # WO-087 exists in CANCELLED/ and as a zombie in ACTIVE/
    (cancelled_dir / "WO-087.yaml").write_text(yaml.safe_dump({"id": "WO-087", "status": "CANCELLED"}), encoding="utf-8")
    (active_dir / "WO-087.yaml").write_text(yaml.safe_dump({"id": "WO-087", "status": "ACTIVE"}), encoding="utf-8")

    class DummySupervisor(_ControlsMixin):
        def _unarchive_work_order(self, ws, wo_id):
            pass

    sup = DummySupervisor()
    state = RunState(
        run_id="run-test",
        product_goal="Goal",
        workspace=str(tmp_path),
        session_id="sess-test",
        phase=Phase.WAITING_FOR_HUMAN,
        worker_wo_ids=["WO-087", "WO-001"],
        superseded_wo_ids=["WO-087"],
    )

    sup.unblock_in_flight_work_orders(state)
    assert not (active_dir / "WO-087.yaml").is_file(), "Zombie active WO-087 copy should have been unlinked"
    assert "WO-087" not in state.worker_wo_ids, "WO-087 should not be in worker_wo_ids"




