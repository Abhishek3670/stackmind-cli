"""Tests for WorkOrderGraph and self-healing DAG orchestration."""

from pathlib import Path
import pytest
import yaml

from validators.kernel.work_order_ops import (
    WorkOrderGraph,
    WorkOrderNode,
    heal_work_order_graph,
)
from validators.kernel.io import durable_write_yaml


@pytest.fixture
def wo_workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    for bucket in ("ACTIVE", "BLOCKED", "COMPLETED", "CANCELLED"):
        (ws / ".sync" / "work-orders" / bucket).mkdir(parents=True, exist_ok=True)
    (ws / ".sync" / "contracts").mkdir(parents=True, exist_ok=True)
    return ws


def test_graph_loading_across_buckets(wo_workspace: Path) -> None:
    # WO-000: COMPLETED
    durable_write_yaml(
        wo_workspace / ".sync" / "work-orders" / "COMPLETED" / "WO-000.yaml",
        {
            "id": "WO-000",
            "status": "COMPLETED",
            "title": "Architecture Plan",
            "assigned_agents": ["claude"],
            "deliverable": {"type": "doc", "path": "PLAN.md"},
            "dependencies": [],
            "completion": {"verified": True},
        },
    )
    # WO-001: ACTIVE
    durable_write_yaml(
        wo_workspace / ".sync" / "work-orders" / "ACTIVE" / "WO-001.yaml",
        {
            "id": "WO-001",
            "status": "ACTIVE",
            "title": "Backend API",
            "assigned_agents": ["codex"],
            "deliverable": {"type": "code", "path": "src/api.py"},
            "dependencies": ["WO-000"],
        },
    )
    # WO-002: BLOCKED
    durable_write_yaml(
        wo_workspace / ".sync" / "work-orders" / "BLOCKED" / "WO-002.yaml",
        {
            "id": "WO-002",
            "status": "BLOCKED",
            "title": "Frontend UI",
            "assigned_agents": ["gemini"],
            "deliverable": {"type": "code", "path": "src/ui.js"},
            "dependencies": ["WO-001"],
        },
    )
    # WO-003: CANCELLED
    durable_write_yaml(
        wo_workspace / ".sync" / "work-orders" / "CANCELLED" / "WO-003.yaml",
        {
            "id": "WO-003",
            "status": "CANCELLED",
            "title": "Legacy CSS",
            "assigned_agents": ["gemini"],
            "cancellation_reason": "Redundant deliverable",
        },
    )

    graph = WorkOrderGraph.load(wo_workspace)
    assert len(graph.nodes) == 4
    assert graph.nodes["WO-000"].is_completed
    assert graph.nodes["WO-001"].bucket == "ACTIVE"
    assert graph.nodes["WO-002"].bucket == "BLOCKED"
    assert graph.nodes["WO-003"].is_cancelled

    # Out-edges
    assert "WO-001" in graph.nodes["WO-000"].dependents
    assert "WO-002" in graph.nodes["WO-001"].dependents


def test_ready_nodes(wo_workspace: Path) -> None:
    durable_write_yaml(
        wo_workspace / ".sync" / "work-orders" / "COMPLETED" / "WO-000.yaml",
        {
            "id": "WO-000",
            "status": "COMPLETED",
            "completion": {"verified": True},
        },
    )
    durable_write_yaml(
        wo_workspace / ".sync" / "work-orders" / "ACTIVE" / "WO-001.yaml",
        {
            "id": "WO-001",
            "status": "ACTIVE",
            "dependencies": ["WO-000"],
        },
    )
    durable_write_yaml(
        wo_workspace / ".sync" / "work-orders" / "ACTIVE" / "WO-002.yaml",
        {
            "id": "WO-002",
            "status": "ACTIVE",
            "dependencies": ["WO-001"],
        },
    )

    graph = WorkOrderGraph.load(wo_workspace)
    ready = graph.ready_nodes()
    # WO-001 dependencies (WO-000) are completed -> ready
    # WO-002 dependencies (WO-001) are active -> not ready
    assert ready == ["WO-001"]


def test_self_healing_prunes_cancelled_dependencies(wo_workspace: Path) -> None:
    # WO-002 is cancelled without replacement
    durable_write_yaml(
        wo_workspace / ".sync" / "work-orders" / "CANCELLED" / "WO-002.yaml",
        {
            "id": "WO-002",
            "status": "CANCELLED",
            "cancellation_reason": "Cancelled by operator",
        },
    )
    # WO-003 depends on cancelled WO-002
    durable_write_yaml(
        wo_workspace / ".sync" / "work-orders" / "ACTIVE" / "WO-003.yaml",
        {
            "id": "WO-003",
            "status": "ACTIVE",
            "title": "Task 3",
            "assigned_agents": ["gemini"],
            "dependencies": ["WO-002"],
            "revision": 1,
        },
    )

    healed = heal_work_order_graph(wo_workspace)
    assert "WO-003" in healed

    # Check updated on disk
    wo3_data = yaml.safe_load((wo_workspace / ".sync" / "work-orders" / "ACTIVE" / "WO-003.yaml").read_text())
    assert wo3_data["dependencies"] == []
    assert wo3_data["revision"] == 2
    assert any("Self-heal" in a.get("reason", "") for a in wo3_data.get("amendments", []))


def test_self_healing_rewires_superseded_dependency(wo_workspace: Path) -> None:
    # WO-002 cancelled and superseded by WO-004
    durable_write_yaml(
        wo_workspace / ".sync" / "work-orders" / "CANCELLED" / "WO-002.yaml",
        {
            "id": "WO-002",
            "status": "CANCELLED",
            "superseded_by": "WO-004",
            "cancellation_reason": "Superseded by WO-004",
        },
    )
    # WO-004 is active
    durable_write_yaml(
        wo_workspace / ".sync" / "work-orders" / "ACTIVE" / "WO-004.yaml",
        {
            "id": "WO-004",
            "status": "ACTIVE",
            "title": "Combined Scaffolding",
            "assigned_agents": ["codex"],
            "dependencies": [],
        },
    )
    # WO-005 depends on cancelled WO-002
    durable_write_yaml(
        wo_workspace / ".sync" / "work-orders" / "ACTIVE" / "WO-005.yaml",
        {
            "id": "WO-005",
            "status": "ACTIVE",
            "title": "UI Feature",
            "assigned_agents": ["gemini"],
            "dependencies": ["WO-002"],
        },
    )

    healed = heal_work_order_graph(wo_workspace)
    assert "WO-005" in healed

    wo5_data = yaml.safe_load((wo_workspace / ".sync" / "work-orders" / "ACTIVE" / "WO-005.yaml").read_text())
    assert wo5_data["dependencies"] == ["WO-004"]


def test_self_healing_prunes_self_dependency(wo_workspace: Path) -> None:
    durable_write_yaml(
        wo_workspace / ".sync" / "work-orders" / "ACTIVE" / "WO-001.yaml",
        {
            "id": "WO-001",
            "status": "ACTIVE",
            "title": "Task 1",
            "assigned_agents": ["codex"],
            "dependencies": ["WO-001"],  # Self-dependency
        },
    )

    healed = heal_work_order_graph(wo_workspace)
    assert "WO-001" in healed
    wo1_data = yaml.safe_load((wo_workspace / ".sync" / "work-orders" / "ACTIVE" / "WO-001.yaml").read_text())
    assert wo1_data["dependencies"] == []


def test_self_healing_avoids_cycle_during_rewiring(wo_workspace: Path) -> None:
    # WO-002 is cancelled and declares superseded_by: WO-001
    durable_write_yaml(
        wo_workspace / ".sync" / "work-orders" / "CANCELLED" / "WO-002.yaml",
        {
            "id": "WO-002",
            "status": "CANCELLED",
            "superseded_by": "WO-001",
        },
    )
    # WO-001 depends on WO-003
    durable_write_yaml(
        wo_workspace / ".sync" / "work-orders" / "ACTIVE" / "WO-001.yaml",
        {
            "id": "WO-001",
            "status": "ACTIVE",
            "dependencies": ["WO-003"],
        },
    )
    # WO-003 depends on cancelled WO-002
    # If WO-003 rewired to WO-001, it would create WO-001 -> WO-003 -> WO-001 cycle!
    # So healing should prune WO-002 instead of creating a cycle!
    durable_write_yaml(
        wo_workspace / ".sync" / "work-orders" / "ACTIVE" / "WO-003.yaml",
        {
            "id": "WO-003",
            "status": "ACTIVE",
            "dependencies": ["WO-002"],
        },
    )

    healed = heal_work_order_graph(wo_workspace)
    assert "WO-003" in healed
    wo3_data = yaml.safe_load((wo_workspace / ".sync" / "work-orders" / "ACTIVE" / "WO-003.yaml").read_text())
    # Cannot rewire to WO-001 because it would create a cycle, so pruned cleanly
    assert wo3_data["dependencies"] == []


def test_self_healing_synchronizes_index_yaml(wo_workspace: Path) -> None:
    index_path = wo_workspace / ".sync" / "work-orders" / "INDEX.yaml"
    durable_write_yaml(
        index_path,
        {
            "orders": [
                {"id": "WO-001", "status": "ACTIVE", "dependencies": ["WO-002"]},
                {"id": "WO-002", "status": "CANCELLED", "dependencies": []},
            ],
            "total_active": 1,
            "total_completed": 0,
            "total_blocked": 0,
        },
    )
    durable_write_yaml(
        wo_workspace / ".sync" / "work-orders" / "CANCELLED" / "WO-002.yaml",
        {
            "id": "WO-002",
            "status": "CANCELLED",
            "cancellation_reason": "Cancelled",
        },
    )
    durable_write_yaml(
        wo_workspace / ".sync" / "work-orders" / "ACTIVE" / "WO-001.yaml",
        {
            "id": "WO-001",
            "status": "ACTIVE",
            "dependencies": ["WO-002"],
        },
    )

    heal_work_order_graph(wo_workspace)

    index_data = yaml.safe_load(index_path.read_text())
    orders_map = {o["id"]: o for o in index_data["orders"]}
    assert orders_map["WO-001"]["dependencies"] == []
    assert index_data["total_active"] == 1


def test_to_ascii_tree(wo_workspace: Path) -> None:
    durable_write_yaml(
        wo_workspace / ".sync" / "work-orders" / "COMPLETED" / "WO-000.yaml",
        {
            "id": "WO-000",
            "status": "COMPLETED",
            "title": "System Plan",
            "assigned_agents": ["claude"],
            "deliverable": {"path": "PLAN.md"},
            "dependencies": [],
            "completion": {"verified": True},
        },
    )
    durable_write_yaml(
        wo_workspace / ".sync" / "work-orders" / "ACTIVE" / "WO-001.yaml",
        {
            "id": "WO-001",
            "status": "ACTIVE",
            "title": "Core Module",
            "assigned_agents": ["codex"],
            "deliverable": {"path": "src/core.py"},
            "dependencies": ["WO-000"],
        },
    )

    graph = WorkOrderGraph.load(wo_workspace)
    tree_str = graph.to_ascii_tree()
    assert "Work Order DAG:" in tree_str
    assert "WO-000: System Plan" in tree_str
    assert "WO-001: Core Module" in tree_str
    assert "depends on: WO-000" in tree_str


def test_authoring_readiness_auto_heals_cancelled_dependency(wo_workspace: Path) -> None:
    from validators.harness.authoring_readiness import validate_authoring_readiness

    # WO-002 is CANCELLED
    durable_write_yaml(
        wo_workspace / ".sync" / "work-orders" / "CANCELLED" / "WO-002.yaml",
        {
            "id": "WO-002",
            "status": "CANCELLED",
            "title": "Cancelled Task",
            "cancellation_reason": "Duplicate",
        },
    )
    # WO-003 is ACTIVE and points to cancelled WO-002
    durable_write_yaml(
        wo_workspace / ".sync" / "work-orders" / "ACTIVE" / "WO-003.yaml",
        {
            "id": "WO-003",
            "status": "ACTIVE",
            "title": "Valid Module",
            "assigned_agents": ["codex"],
            "deliverable": {"type": "code", "path": "src/module.py"},
            "test_plan": [{"sources": ["src/module.py"], "tests": ["tests/test_module.py"]}],
            "dependencies": ["WO-002"],
            "implementation_estimate": {
                "expected_files": ["src/module.py"],
                "max_files_touched": 5,
            },
        },
    )
    durable_write_yaml(
        wo_workspace / ".sync" / "contracts" / "WO-003.yaml",
        {
            "schema_version": 1,
            "work_order": "WO-003",
            "agent_id": "codex",
            "identity": {"role": "Backend Developer", "reports_to": "Lead Architect"},
            "scope": {
                "allow": [{"module": "src/module.py"}, {"module": "tests/test_module.py"}],
                "deny": [],
                "write": "read-write",
            },
            "budget": {"max_files_touched": 5, "max_tokens": 50000},
        },
    )

    # Calling validate_authoring_readiness should auto-heal WO-003's dependency on cancelled WO-002
    result = validate_authoring_readiness(wo_workspace, planning_wo_id="WO-000")
    issue_codes = result.issue_codes()
    assert "DEPENDENCY_MISSING" not in issue_codes


def test_graph_caching_and_invalidation(wo_workspace: Path) -> None:
    f_path = wo_workspace / ".sync" / "work-orders" / "ACTIVE" / "WO-001.yaml"
    durable_write_yaml(
        f_path,
        {
            "id": "WO-001",
            "status": "ACTIVE",
            "title": "Initial Title",
            "dependencies": [],
        },
    )

    # First load primes cache
    g1 = WorkOrderGraph.load(wo_workspace)
    assert g1.nodes["WO-001"].title == "Initial Title"

    # Second load hits in-memory cache
    g2 = WorkOrderGraph.load(wo_workspace)
    assert g2.nodes["WO-001"].title == "Initial Title"

    # Mutating file updates on next load due to mtime change
    import time
    time.sleep(0.01)
    durable_write_yaml(
        f_path,
        {
            "id": "WO-001",
            "status": "ACTIVE",
            "title": "Updated Title",
            "dependencies": [],
        },
    )
    g3 = WorkOrderGraph.load(wo_workspace)
    assert g3.nodes["WO-001"].title == "Updated Title"

    # Explicit invalidation
    WorkOrderGraph.invalidate_cache(wo_workspace)
    g4 = WorkOrderGraph.load(wo_workspace)
    assert g4.nodes["WO-001"].title == "Updated Title"

