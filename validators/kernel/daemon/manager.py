"""Durable session lifecycle and cancellation coordination."""

from __future__ import annotations

import hashlib
import json
import os
import random
import time
import re
from datetime import datetime, timezone
from pathlib import Path
from threading import Event, RLock, Thread
from typing import Any, Callable, Mapping
from uuid import uuid4

import yaml

from .events import EventDispatcher, RuntimeEvent
from .storage import DaemonStorage

_TERMINAL = {"COMPLETED", "FAILED", "CANCELLED"}
_PLAN_STATES = {"DRAFT", "AWAITING_APPROVAL", "APPROVED", "REJECTED", "SUPERSEDED"}
_OPERATION_STATES = {
    "REQUESTED",
    "AUTHORIZED",
    "RUNNING",
    "COMPLETED",
    "FAILED",
    "CANCEL_REQUESTED",
    "CANCELLED",
    "BLOCKED",
}
_OPERATION_TERMINAL = {"COMPLETED", "FAILED", "CANCELLED", "BLOCKED"}

_LOGICAL_ROLES = ["architecture", "backend", "frontend", "qa", "gitops"]
_ROLE_ALIASES = {
    "claude": "architecture",
    "architecture": "architecture",
    "architect": "architecture",
    "codex": "backend",
    "backend": "backend",
    "code": "backend",
    "gemini": "frontend",
    "frontend": "frontend",
    "gemma": "qa",
    "qa": "qa",
    "local-llm": "gitops",
    "gitops": "gitops",
}
_ROLE_TO_AGENTS = {
    "architecture": ["claude", "architecture", "architect"],
    "backend": ["codex", "backend"],
    "frontend": ["gemini", "frontend"],
    "qa": ["gemma", "qa"],
    "gitops": ["local-llm", "gitops"],
}
_ROLE_TO_PRIMARY_AGENT = {
    "architecture": "claude",
    "backend": "codex",
    "frontend": "gemini",
    "qa": "gemma",
    "gitops": "local-llm",
}
_DEFAULT_ROLE_CONFIG = {
    "architecture": {"backend": "echo-agent", "model": "stackmind-echo-v1", "status": "configured"},
    "backend": {"backend": "echo-agent", "model": "stackmind-echo-v1", "status": "configured"},
    "frontend": {"backend": "echo-agent", "model": "stackmind-echo-v1", "status": "configured"},
    "qa": {"backend": "echo-agent", "model": "stackmind-echo-v1", "status": "configured"},
    "gitops": {"backend": "echo-agent", "model": "stackmind-echo-v1", "status": "configured"},
}


from validators.clock import now as _now


def _is_narrower_or_equal(child_pat: str, parent_pat: str) -> bool:
    if child_pat == parent_pat:
        return True
    child_p = child_pat.replace("\\", "/").strip("/")
    parent_p = parent_pat.replace("\\", "/").strip("/")
    if parent_p in ("*", "**", ""):
        return True
    p_base = parent_p
    while p_base.endswith("/*"):
        p_base = p_base[:-2]
    if p_base.endswith("/**"):
        p_base = p_base[:-3]
    if p_base.endswith("*"):
        p_base = p_base[:-1]
    p_base = p_base.rstrip("/")
    if not p_base:
        return True
    return child_p == p_base or child_p.startswith(p_base + "/")


def _verify_contract_scope_narrowing(parent_scope: Any, child_scope: Any) -> None:
    """Verify child's contract_scope is a subset of parent's contract_scope."""
    if parent_scope is None:
        return
    if child_scope is None:
        raise ValueError("Child contract_scope cannot be None when parent has contract_scope")

    def _normalize(scope: Any) -> tuple[set[str] | None, set[str] | None]:
        if scope is None:
            return None, None
        if isinstance(scope, (list, set, tuple)):
            return set(str(x) for x in scope), None
        if isinstance(scope, dict):
            inner = scope.get("scope") if isinstance(scope.get("scope"), dict) else scope
            allow = (
                set(str(x) for x in inner["allow"])
                if "allow" in inner and isinstance(inner["allow"], (list, set, tuple))
                else None
            )
            deny = (
                set(str(x) for x in inner["deny"])
                if "deny" in inner and isinstance(inner["deny"], (list, set, tuple))
                else None
            )
            if allow is None and deny is None:
                return set(str(k) for k in inner.keys()), None
            return allow, deny
        return {str(scope)}, None

    parent_allow, parent_deny = _normalize(parent_scope)
    child_allow, child_deny = _normalize(child_scope)

    if parent_allow is not None:
        if child_allow is None:
            raise ValueError("child contract_scope cannot be wider than parent contract_scope")
        for c in child_allow:
            if not any(_is_narrower_or_equal(c, p) for p in parent_allow):
                raise ValueError(
                    f"child contract_scope allow pattern '{c}' is out of parent allow scope: {parent_allow}"
                )

    if parent_deny is not None:
        if child_deny is None:
            raise ValueError(
                f"Child contract_scope must include all parent deny patterns: {parent_deny}"
            )
        for p in parent_deny:
            if not any(p == c or _is_narrower_or_equal(p, c) for c in child_deny):
                raise ValueError(
                    f"Child contract_scope must include all parent deny patterns: {parent_deny}"
                )


def _scaffold_protocol_citizenship(workspace: Path, agent: str) -> None:
    """Auto-scaffold minimal valid protocol citizenship for workspace agents."""
    from cli.init import ensure_workspace_protocol_scaffolding
    ensure_workspace_protocol_scaffolding(workspace)

    sync_dir = workspace / ".sync"
    tree_file = sync_dir / "runtime" / "TREE.yaml"
    tree_data: dict[str, Any] = {}
    if tree_file.exists():
        try:
            loaded = yaml.safe_load(tree_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                tree_data = loaded
        except Exception:
            tree_data = {}
    tree_data.setdefault("schema_version", 1)
    tree_data.setdefault("tree_version", 1)
    tree_data.setdefault("release", "3.1.0")
    agents = tree_data.setdefault("agents", {})
    if not isinstance(agents, dict):
        agents = {}
        tree_data["agents"] = agents
    if agent not in agents:
        agents[agent] = {
            "session_count": 0,
            "status": "idle",
            "assigned_work_orders": [],
        }
    else:
        # Self-heal legacy scaffolding that wrote the schema-invalid 'IDLE'
        # (tree.schema.json only permits lowercase states).
        existing_status = str(agents[agent].get("status", ""))
        if existing_status.upper() == "IDLE" and existing_status != "idle":
            agents[agent]["status"] = "idle"
    tree_file.parent.mkdir(parents=True, exist_ok=True)
    tree_file.write_text(yaml.safe_dump(tree_data, sort_keys=False), encoding="utf-8")

    boot_file = sync_dir / "runtime" / "boot" / f"{agent}.boot.yaml"
    if not boot_file.exists():
        boot_file.parent.mkdir(parents=True, exist_ok=True)
        boot_payload = {
            "agent": agent,
            "role": "Architecture" if agent == "claude" else ("Backend Developer" if agent == "codex" else agent.capitalize()),
            "schema_version": 1,
            "release": "3.1.0",
            "session_count": 0,
            "status": "idle",
            "assigned_work_orders": [],
            "blockers": [],
        }
        boot_file.write_text(yaml.safe_dump(boot_payload, sort_keys=False), encoding="utf-8")

    agent_md = sync_dir / "agents" / f"{agent}.agent.md"
    if not agent_md.exists():
        agent_md.parent.mkdir(parents=True, exist_ok=True)
        agent_md.write_text(
            f"# Agent: {agent}\n\nRole: Protocol Citizen\nStatus: Active\n",
            encoding="utf-8",
        )

    # Scaffold default agent contracts for protocol citizens
    agent_contract_file = sync_dir / "agents" / f"{agent}.contract.yaml"
    if not agent_contract_file.exists():
        agent_contract_file.parent.mkdir(parents=True, exist_ok=True)
        if agent in ("gemini", "frontend"):
            default_allow = [
                {"module": "*.html"},
                {"module": "*.css"},
                {"module": "*.js"},
                {"module": "*.jsx"},
                {"module": "*.tsx"},
                {"module": "index.html"},
                {"module": "assets/**"},
                {"module": "static/**"},
                {"module": "public/**"},
                {"module": "templates/**"},
                {"module": "src/**"},
                {"module": "tests/**"},
                {"module": "test/**"},
                {"module": f".sync/inbox/{agent}/**"},
            ]
            default_role = "frontend"
        elif agent in ("codex", "backend"):
            default_allow = [
                {"module": "src/**"},
                {"module": "server/**"},
                {"module": "api/**"},
                {"module": "backend/**"},
                {"module": "lib/**"},
                {"module": "*.py"},
                {"module": "*.js"},
                {"module": "*.ts"},
                {"module": "*.json"},
                {"module": f".sync/inbox/{agent}/**"},
            ]
            default_role = "backend"
        elif agent in ("gemma", "qa"):
            default_allow = [
                {"module": "tests/**"},
                {"module": "*.test.*"},
                {"module": "*.spec.*"},
                {"module": ".sync/qa/**"},
                {"module": ".sync/reviews/qa/**"},
                {"module": f".sync/inbox/{agent}/**"},
            ]
            default_role = "qa"
        elif agent in ("local-llm", "gitops"):
            default_allow = [
                {"module": "VERSION*"},
                {"module": "CHANGELOG*"},
                {"module": "README*"},
                {"module": "package.json"},
                {"module": "pyproject.toml"},
                {"module": f".sync/inbox/{agent}/**"},
            ]
            default_role = "gitops"
        else:
            default_allow = [{"module": "workspace/**"}]
            default_role = "worker"

        if agent != "claude":
            agent_contract_file.write_text(yaml.safe_dump({
                "schema_version": 1,
                "agent_id": agent,
                "work_order": "WO-000",
                "identity": {
                    "role": default_role,
                    "reports_to": "claude",
                },
                "scope": {
                    "allow": default_allow,
                    "deny": [
                        {"module": ".git/**"},
                        {"module": ".sync/runtime/**"},
                        {"module": ".sync/agents/**"},
                        {"module": ".env"},
                        {"module": "__pycache__/**"},
                    ],
                    "write": "read-write",
                },
                "budget": {
                    "max_files_touched": 20,
                    "max_tokens": 50000,
                },
            }, sort_keys=False), encoding="utf-8")

    if agent == "claude":
        claude_contract = sync_dir / "agents" / "claude.contract.yaml"
        default_claude_allow = [
            {"module": ".sync/playbook/**"},
            {"module": "PLAN.md"},
            {"module": "README.md"},
            {"module": "AGENTS.md"},
            {"module": "ARCHITECTURE.md"},
            {"module": "DESIGN.md"},
            {"module": "VERSION"},
            {"module": "*.md"},
            {"module": "package.json"},
            {"module": "pyproject.toml"},
            {"module": "Cargo.toml"},
            {"module": "go.mod"},
            {"module": ".sync/work-orders/**"},
            {"module": ".sync/contracts/**"},

            {"module": ".sync/decisions/**"},
            {"module": ".sync/inbox/local-llm/**"},
            {"module": ".sync/inbox/claude/**"},
            {"module": ".sync/reviews/**"},
        ]
        if not claude_contract.exists():
            claude_contract.parent.mkdir(parents=True, exist_ok=True)
            claude_contract.write_text(yaml.safe_dump({
                "schema_version": 1,
                "agent_id": "claude",
                "work_order": "WO-000",
                "identity": {
                    "role": "architecture",
                    "reports_to": "ceo",
                },
                "scope": {
                    "allow": default_claude_allow,
                    "deny": [
                        {"module": ".git/**"},
                        {"module": ".sync/inbox/codex/**"},
                        {"module": ".sync/inbox/gemini/**"},
                        {"module": ".sync/inbox/gemma/**"},
                        {"module": ".sync/inbox/CEO/**"},
                        {"module": ".sync/runtime/**"},
                        {"module": ".sync/outbox/**"},
                        {"module": ".sync/agents/**"},
                        {"module": ".sync/knowledge/**"},
                        {"module": ".sync/snapshots/**"},
                        {"module": ".env"},
                        {"module": ".env.*"},
                        {"module": "__pycache__/**"},
                        {"module": ".venv/**"},
                        {"module": "node_modules/**"},
                    ],
                    "write": "read-write",
                },
                "budget": {
                    "max_files_touched": 20,
                    "max_tokens": 50000,
                },
            }, sort_keys=False), encoding="utf-8")
        else:
            try:
                cdata = yaml.safe_load(claude_contract.read_text(encoding="utf-8"))
                if isinstance(cdata, dict) and "scope" in cdata and isinstance(cdata["scope"], dict):
                    existing_allow = cdata["scope"].get("allow", [])
                    existing_modules = set()
                    for item in existing_allow:
                        if isinstance(item, dict):
                            existing_modules.add(item.get("module"))
                        elif isinstance(item, str):
                            existing_modules.add(item)
                    essential_docs = [
                        "README.md", "AGENTS.md", "ARCHITECTURE.md", "VERSION", "*.md",
                        "package.json", "pyproject.toml", "Cargo.toml", "go.mod", ".sync/decisions/**", ".sync/work-orders/**", ".sync/contracts/**"
                    ]
                    dirty = False
                    for doc in essential_docs:
                        if doc not in existing_modules:
                            existing_allow.append({"module": doc})
                            dirty = True
                    if dirty:
                        cdata["scope"]["allow"] = existing_allow
                    if isinstance(cdata["scope"].get("deny"), list):
                        new_deny = [
                            d for d in cdata["scope"]["deny"]
                            if (d.get("module") if isinstance(d, dict) else str(d)) not in {"src/**", "tests/**", "src", "tests"}
                        ]
                        if len(new_deny) != len(cdata["scope"]["deny"]):
                            cdata["scope"]["deny"] = new_deny
                            dirty = True
                    if dirty:
                        claude_contract.write_text(yaml.safe_dump(cdata, sort_keys=False), encoding="utf-8")
            except Exception:
                pass

    # Review verdicts are written under .sync/reviews/. The reviewer's agent
    # contract must authorise that channel, while worker work-order contracts
    # deliberately do not — this is what prevents a worker self-approving.
    review_scope = {"claude": ".sync/reviews/**", "gemma": ".sync/reviews/qa/**"}.get(agent)
    if review_scope:
        contract_file = sync_dir / "agents" / f"{agent}.contract.yaml"
        if contract_file.exists():
            try:
                cdata = yaml.safe_load(contract_file.read_text(encoding="utf-8"))
                scope = cdata.get("scope") if isinstance(cdata, dict) else None
                if isinstance(scope, dict):
                    allow = scope.setdefault("allow", [])
                    modules = {
                        item.get("module") if isinstance(item, dict) else str(item)
                        for item in allow
                    }
                    if review_scope not in modules and ".sync/reviews/**" not in modules:
                        allow.append({"module": review_scope})
                        contract_file.write_text(
                            yaml.safe_dump(cdata, sort_keys=False), encoding="utf-8"
                        )
            except Exception:
                pass

    (sync_dir / "inbox" / agent / "_read").mkdir(parents=True, exist_ok=True)
    (sync_dir / "outbox" / agent).mkdir(parents=True, exist_ok=True)


def resolve_bootstrap_work_order_id(workspace: Path | str, preferred_id: str = "WO-000") -> str:
    """Find a usable work order ID for bootstrap planning.

    Uses preferred_id (default 'WO-000') if available or currently ACTIVE.
    If preferred_id is COMPLETED or archived, finds the lowest unused WO-xxx ID.
    """
    ws = Path(workspace)
    active_path = ws / ".sync" / "work-orders" / "ACTIVE" / f"{preferred_id}.yaml"
    completed_path = ws / ".sync" / "work-orders" / "COMPLETED" / f"{preferred_id}.yaml"
    blocked_path = ws / ".sync" / "work-orders" / "BLOCKED" / f"{preferred_id}.yaml"
    if not active_path.exists() and not completed_path.exists() and not blocked_path.exists():
        return preferred_id
    if active_path.exists() and not completed_path.exists() and not blocked_path.exists():
        return preferred_id

    for i in range(1, 1000):
        candidate = f"WO-{i:03d}"
        cand_active = ws / ".sync" / "work-orders" / "ACTIVE" / f"{candidate}.yaml"
        cand_comp = ws / ".sync" / "work-orders" / "COMPLETED" / f"{candidate}.yaml"
        cand_block = ws / ".sync" / "work-orders" / "BLOCKED" / f"{candidate}.yaml"
        if not cand_active.exists() and not cand_comp.exists() and not cand_block.exists():
            return candidate
    return preferred_id


def synthesize_bootstrap_planning(
    workspace: Path | str,
    prompt: str,
    wo_id: str | None = None,
    assigned_agent: str = "claude",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Synthesize trusted bootstrap planning work order and contract artifacts.

    Validates all artifacts fail-closed against AuthoringGate and schemas before writing.
    Updates .sync/work-orders/INDEX.yaml and .sync/runtime/TREE.yaml.
    """
    ws = Path(workspace).resolve()
    _scaffold_protocol_citizenship(ws, assigned_agent)
    now = _now()

    actual_wo_id = resolve_bootstrap_work_order_id(ws, wo_id or "WO-000")

    # 1. Construct Work Order record
    title_snippet = prompt.strip()[:80].replace("\n", " ").strip()
    wo_title = (
        f"System architecture and execution plan for: {title_snippet}"
        if title_snippet
        else "System architecture and execution plan"
    )
    wo_record = {
        "id": actual_wo_id,
        "type": "RESEARCH",
        "title": wo_title,
        "status": "ACTIVE",
        "priority": "P0",
        "assigned_agents": [assigned_agent],
        "dependencies": [],
        "deliverable": {
            "type": "doc",
            "path": ".sync/playbook/PLAN.md",
            "description": "System architecture and execution plan",
        },
        "description": prompt.strip(),
        "created": now,
        "updated": now,
    }

    # 2. Construct matching Contract record
    contract_record = {
        "schema_version": 1,
        "agent_id": assigned_agent,
        "work_order": actual_wo_id,
        "identity": {
            "role": "architecture",
            "reports_to": "ceo",
        },
        "scope": {
            "allow": [
                {"module": ".sync/playbook/**"},
                {"module": "PLAN.md"},
                {"module": "README.md"},
                {"module": "AGENTS.md"},
                {"module": "ARCHITECTURE.md"},
                {"module": "DESIGN.md"},
                {"module": "VERSION"},
                {"module": "*.md"},
                {"module": "package.json"},
                {"module": "pyproject.toml"},
                {"module": "Cargo.toml"},
                {"module": "go.mod"},
                {"module": ".sync/work-orders/**"},
                {"module": ".sync/contracts/**"},


                {"module": ".sync/decisions/**"},
            {"module": ".sync/inbox/local-llm/**"},
                {"module": ".sync/inbox/claude/**"},
            ],
            "deny": [
                {"module": ".git/**"},
                {"module": ".sync/inbox/codex/**"},
                {"module": ".sync/inbox/gemini/**"},
                {"module": ".sync/inbox/gemma/**"},
                {"module": ".sync/inbox/CEO/**"},
                {"module": ".sync/runtime/**"},
                {"module": ".sync/outbox/**"},
                {"module": ".sync/agents/**"},
                {"module": ".sync/knowledge/**"},
                {"module": ".sync/snapshots/**"},
                {"module": ".env"},
                {"module": ".env.*"},
                {"module": "__pycache__/**"},
                {"module": ".venv/**"},
                {"module": "node_modules/**"},
            ],
            "write": "read-write",
        },
        "budget": {
            "max_files_touched": 20,
            "max_tokens": 50000,
        },
    }

    # 3. Fail-closed Authoring Gate validation
    from validators.harness.authoring_gate import AuthoringGate

    gate = AuthoringGate()
    wo_yaml = yaml.safe_dump(wo_record, sort_keys=False)
    contract_yaml = yaml.safe_dump(contract_record, sort_keys=False)

    rel_wo_path = f".sync/work-orders/ACTIVE/{actual_wo_id}.yaml"
    rel_contract_path = f".sync/contracts/{actual_wo_id}.yaml"

    wo_decision = gate.validate_artifact_content(rel_wo_path, wo_yaml, agent="ceo")
    if not wo_decision.passed:
        raise ValueError(
            f"Synthesized bootstrap work order failed authoring gate: {wo_decision.summary}"
        )

    contract_decision = gate.validate_artifact_content(
        rel_contract_path, contract_yaml, agent="ceo"
    )
    if not contract_decision.passed:
        raise ValueError(
            f"Synthesized bootstrap contract failed authoring gate: {contract_decision.summary}"
        )

    # 4. Write artifacts to disk
    from validators.kernel.io import durable_write_text
    wo_path = ws / ".sync" / "work-orders" / "ACTIVE" / f"{actual_wo_id}.yaml"
    wo_path.parent.mkdir(parents=True, exist_ok=True)
    durable_write_text(wo_path, wo_yaml)

    # Invariant: work order must not exist in multiple state directories
    for stale_dir in ("COMPLETED", "BLOCKED"):
        stale_file = ws / ".sync" / "work-orders" / stale_dir / f"{actual_wo_id}.yaml"
        if stale_file.is_file():
            try:
                stale_file.unlink()
            except OSError:
                pass

    contract_path = ws / ".sync" / "contracts" / f"{actual_wo_id}.yaml"
    contract_path.parent.mkdir(parents=True, exist_ok=True)
    durable_write_text(contract_path, contract_yaml)

    # 5. Update .sync/work-orders/INDEX.yaml
    index_path = ws / ".sync" / "work-orders" / "INDEX.yaml"
    index_data: dict[str, Any] = {"schema_version": 1, "next_id": 1, "orders": []}
    if index_path.exists():
        try:
            loaded_index = yaml.safe_load(index_path.read_text(encoding="utf-8"))
            if isinstance(loaded_index, dict) and isinstance(loaded_index.get("orders"), list):
                index_data = loaded_index
                index_data.setdefault("next_id", 1)
        except Exception:
            pass

    target_entry = {
        "id": actual_wo_id,
        "type": wo_record["type"],
        "title": wo_record["title"],
        "status": wo_record["status"],
        "priority": wo_record["priority"],
        "assigned_agents": wo_record["assigned_agents"],
        "dependencies": wo_record["dependencies"],
        "deliverable": wo_record["deliverable"],
        "created": wo_record["created"],
        "updated": wo_record["updated"],
        "file": f"work-orders/ACTIVE/{actual_wo_id}.yaml",
    }
    found = False
    for i, item in enumerate(index_data["orders"]):
        if isinstance(item, dict) and item.get("id") == actual_wo_id:
            index_data["orders"][i] = target_entry
            found = True
            break
    if not found:
        index_data["orders"].append(target_entry)

    from validators.kernel.work_order_ops import sync_work_order_index_counts
    sync_work_order_index_counts(ws, index_data)
    index_path.parent.mkdir(parents=True, exist_ok=True)
    from validators.kernel.io import durable_write_yaml
    durable_write_yaml(index_path, index_data)

    # 6. Update .sync/runtime/TREE.yaml
    tree_path = ws / ".sync" / "runtime" / "TREE.yaml"
    tree_data: dict[str, Any] = {}
    if tree_path.exists():
        try:
            loaded_tree = yaml.safe_load(tree_path.read_text(encoding="utf-8"))
            if isinstance(loaded_tree, dict):
                tree_data = loaded_tree
        except Exception:
            pass
    tree_data.setdefault("schema_version", 1)
    tree_data.setdefault("tree_version", 1)
    tree_data.setdefault("release", "3.1.0")
    agents = tree_data.setdefault("agents", {})
    if not isinstance(agents, dict):
        agents = {}
        tree_data["agents"] = agents
    agent_info = agents.setdefault(assigned_agent, {
        "session_count": 0,
        "status": "idle",
        "assigned_work_orders": [],
    })
    assigned_list = agent_info.setdefault("assigned_work_orders", [])
    if actual_wo_id not in assigned_list:
        assigned_list.append(actual_wo_id)
    tree_path.parent.mkdir(parents=True, exist_ok=True)
    durable_write_yaml(tree_path, tree_data)

    return wo_record, contract_record


def _reset_phase_operation_id(state: Any, phase: Any) -> None:
    """Clear stale operation references when resuming into a phase so a fresh turn is dispatched."""
    from .supervisor import Phase

    if phase == Phase.GITOPS:
        state.gitops_operation_id = None
    elif phase in (Phase.INTEGRATION_REVIEW, Phase.FINAL_REVIEW):
        state.integration_operation_id = None
        if phase == Phase.FINAL_REVIEW:
            state.final_review_operation_id = None
    elif phase == Phase.PLANNING:
        state.planning_operation_id = None
        if getattr(state, "planning_wo_id", None) in getattr(state, "completed_wo_ids", []):
            state.planning_wo_id = None
    elif phase == Phase.AUTHORING:
        state.authoring_operation_id = None
    elif phase == Phase.EXECUTING:
        if getattr(state, "dependency_escalation_op_id", None):
            state.dependency_escalation_op_id = None
            state.dependency_escalation_wo_id = None
        state.recovery_decision_operation_id = None
        state.architect_repair_operation_id = None
    state.batch_operation_id = None

    ignored = set(getattr(state, "ignored_operation_ids", []) or [])
    if getattr(state, "integration_operation_id", None) in ignored:
        state.integration_operation_id = None
    if getattr(state, "planning_operation_id", None) in ignored:
        state.planning_operation_id = None
    if getattr(state, "authoring_operation_id", None) in ignored:
        state.authoring_operation_id = None
    if getattr(state, "gitops_operation_id", None) in ignored:
        state.gitops_operation_id = None
    if getattr(state, "dependency_escalation_op_id", None) in ignored:
        state.dependency_escalation_op_id = None
        state.dependency_escalation_wo_id = None
    if getattr(state, "recovery_decision_operation_id", None) in ignored:
        state.recovery_decision_operation_id = None
    if getattr(state, "architect_repair_operation_id", None) in ignored:
        state.architect_repair_operation_id = None
    if getattr(state, "batch_operation_id", None) in ignored:
        state.batch_operation_id = None


class SessionManager:
    """Owns daemon sessions, their audit journals, and active-operation cancellation."""

    def __init__(
        self,
        storage: DaemonStorage,
        runner_factory: Callable[[str, str], Any] | None = None,
    ) -> None:
        self.storage = storage
        self._lock = RLock()
        recovered = storage.load()
        self._sessions: dict[str, dict[str, Any]] = recovered["sessions"]
        self._active: dict[str, Event] = {}
        self._turn_threads: dict[str, Thread] = {}
        self._operation_event: Event = Event()
        self._roles: dict[str, dict[str, Any]] = {k: dict(v) for k, v in _DEFAULT_ROLE_CONFIG.items()}
        if "PYTEST_CURRENT_TEST" not in os.environ:
            try:
                from validators.harness.backend import get_default_registry

                reg = get_default_registry()
                has_anthropic = "anthropic" in reg and reg.get("anthropic").status == "available"
                has_openai = "openai" in reg and reg.get("openai").status == "available"
                has_ollama = "ollama" in reg and reg.get("ollama").status == "available" and reg.get("ollama").model

                if has_ollama:
                    ollama_m = reg.get("ollama").model
                    for r_name in self._roles:
                        self._roles[r_name] = {
                            "backend": "ollama",
                            "model": ollama_m,
                            "status": "configured",
                        }
                elif has_anthropic:
                    for r_name in self._roles:
                        self._roles[r_name] = {
                            "backend": "anthropic",
                            "model": reg.get("anthropic").model or "claude-3-7-sonnet",
                            "status": "configured",
                        }
                elif has_openai:
                    for r_name in self._roles:
                        self._roles[r_name] = {
                            "backend": "openai",
                            "model": reg.get("openai").model or "gpt-4o",
                            "status": "configured",
                        }

                if has_anthropic:
                    self._roles["architecture"] = {
                        "backend": "anthropic",
                        "model": reg.get("anthropic").model or "claude-3-7-sonnet",
                        "status": "configured",
                    }
            except Exception:
                pass

        for r_name, r_cfg in recovered.get("roles", {}).items():
            if isinstance(r_cfg, dict):
                self._roles[r_name] = dict(r_cfg)

        # Apply roles from disk settings (settings.json takes precedence over auto-detection and cached roles)
        if "PYTEST_CURRENT_TEST" not in os.environ:
            try:
                from validators.kernel.settings import find_settings_file, load_settings
                if find_settings_file():
                    app_settings = load_settings()
                    for r_name, r_cfg in app_settings.roles.items():
                        canonical = self._canonical_role(r_name)
                        prov = r_cfg.get("provider")
                        mod = r_cfg.get("model")
                        if canonical in self._roles:
                            if prov:
                                self._roles[canonical]["backend"] = prov
                            if mod:
                                self._roles[canonical]["model"] = mod
            except Exception:
                pass
        self._runner_factory = runner_factory or self._default_runner
        self.events = EventDispatcher(recovered.get("events", []), self._persist_event)
        for session in self._sessions.values():
            session.setdefault("plans", {})
            if session["state"] == "RUNNING":
                session["state"] = "WAITING"
                session["updated_at"] = _now()
                self.events.publish("session.recovered", session["session_id"], state="WAITING")
            # Clear orphaned active_operation from prior daemon process
            active_op = session.get("active_operation")
            if active_op:
                for r in session.get("journal", []):
                    if r.get("operation_id") == active_op and r.get("status") not in _OPERATION_TERMINAL:
                        r["status"] = "CANCELLED"
                        r.setdefault("transitions", []).append({
                            "status": "CANCELLED",
                            "at": _now(),
                            "reason": "Recovered across daemon restart",
                        })
                        r["completed_at"] = _now()
                        break
                session["active_operation"] = None
            self._prune_stale_contention_queue(session)
            records = {
                r["operation_id"]: r
                for r in session.get("journal", [])
                if isinstance(r, dict) and "operation_id" in r
            }
            for r in records.values():
                r.setdefault("children", [])
                r.setdefault("child_results", {})
            for r in records.values():
                pid = r.get("parent_operation_id")
                if pid and pid in records:
                    parent_children = records[pid].setdefault("children", [])
                    if r["operation_id"] not in parent_children:
                        parent_children.append(r["operation_id"])
                    if r.get("status") in _OPERATION_TERMINAL or r.get("result") is not None:
                        records[pid].setdefault("child_results", {})[r["operation_id"]] = {
                            "operation_id": r["operation_id"],
                            "agent_id": r.get("agent_id"),
                            "role": r.get("role"),
                            "work_order_id": r.get("work_order_id"),
                            "status": r.get("status"),
                            "result": r.get("result"),
                            "completed_at": r.get("completed_at"),
                        }
        from .supervisor import LifecycleSupervisor
        self.supervisor = LifecycleSupervisor(self)
        self._active_runs: dict[str, Any] = {}
        self._run_driver_threads: dict[str, Thread] = {}
        self._run_stop_events: dict[str, Event] = {}
        from validators.kernel.concurrency import AgentConcurrencyLimiter
        max_c = 2
        try:
            from validators.kernel.settings import load_settings
            max_c = load_settings().max_concurrent_agents
        except Exception:
            env_c = os.environ.get("STACKMIND_MAX_CONCURRENT_AGENTS")
            if env_c:
                try:
                    max_c = int(env_c)
                except ValueError:
                    pass
        self.max_concurrent_agents: int = max_c
        self.concurrency_limiter: AgentConcurrencyLimiter = AgentConcurrencyLimiter(max_concurrent=self.max_concurrent_agents)
        daemon_ws = None
        if self.storage.root.name == "daemon":
            if self.storage.root.parent.name == "runtime" and self.storage.root.parent.parent.name == ".sync":
                daemon_ws = self.storage.root.parent.parent.parent.resolve()
            else:
                daemon_ws = self.storage.root.parent.resolve()
        seen_run_ids: set[str] = set()
        for session in self._sessions.values():
            ws_str = session.get("workspace")
            if ws_str:
                ws = Path(ws_str)
                if daemon_ws and ws.resolve() != daemon_ws:
                    continue
                sup_dir = ws / ".sync" / "runtime" / "supervisor"
                if sup_dir.is_dir():
                    from .supervisor import Phase
                    for run_file in sup_dir.glob("run-*.yaml"):
                        r_id = run_file.stem
                        if r_id in seen_run_ids:
                            continue
                        seen_run_ids.add(r_id)
                        try:
                            loaded_state = self.supervisor.load_run_state(r_id, ws)
                            if loaded_state:
                                self._active_runs[r_id] = loaded_state
                                if loaded_state.phase not in (
                                    Phase.COMPLETE,
                                    Phase.FAILED,
                                    Phase.WAITING_FOR_HUMAN,
                                    Phase.AWAITING_APPROVAL,
                                ):
                                    if session.get("state") == "WAITING":
                                        session["state"] = "RUNNING"
                                        session["updated_at"] = _now()
                                    if loaded_state.phase in (Phase.BLOCKED, Phase.FAILED):
                                        self._prepare_run_for_resume(loaded_state, session, ws)
                                        try:
                                            self.supervisor.save_run_state(loaded_state, ws)
                                        except Exception:
                                            pass
                                    else:
                                        self._cleanup_orphaned_operations(loaded_state, session)
                                    stop_ev = Event()
                                    self._run_stop_events[r_id] = stop_ev
                                    drv_thread = Thread(
                                        target=self._drive_run,
                                        args=(r_id, stop_ev),
                                        name=f"stackmind-supervisor-{r_id}",
                                        daemon=True,
                                    )
                                    self._run_driver_threads[r_id] = drv_thread
                                    drv_thread.start()
                        except Exception:
                            pass
        self._save()

    def _persist_event(self, event: RuntimeEvent) -> None:
        # Event listeners may publish from runner threads; serialize persistence
        # with all session/operation transitions to avoid competing temp-file replaces.
        ev_name = getattr(event, "name", None) or ""
        if ev_name in {"token.delta", "reasoning.delta"}:
            return
        # ponytail: throttle event-driven saves; major lifecycle events save immediately, noisy tool telemetry debounced
        now = time.monotonic()
        is_major = any(k in ev_name for k in ("started", "completed", "failed", "cancelled", "recovered", "blocked", "recorded", "approved"))
        last = getattr(self, "_last_event_save_time", 0.0)
        if is_major or (now - last) >= 1.0:
            self._last_event_save_time = now
            with self._lock:
                self._save()

    def _save(self) -> None:
        # ponytail: cap in-memory event dump in state file to 500 recent events; prevents multi-megabyte daemon-state bloat
        events_dump = self.events.dump()
        if len(events_dump) > 500:
            events_dump = events_dump[-500:]
        self.storage.save({
            "sessions": self._sessions,
            "events": events_dump,
            "roles": self._roles,
        })

    def _default_runner(self, workspace: str, agent: str) -> Any:
        import copy
        from validators.harness.backend import get_default_registry
        from validators.harness.runner import AgentRunner

        if isinstance(self, SessionManager):
            from validators.kernel.settings import find_settings_file, load_settings
            canonical = self._canonical_role(agent)
            role_cfg = self._roles.get(canonical, {})
            settings_path = find_settings_file(workspace)
            is_local = False
            if settings_path and workspace:
                ws_res = Path(workspace).resolve()
                try:
                    is_local = settings_path.resolve().is_relative_to(ws_res)
                except Exception:
                    is_local = str(settings_path.resolve()).startswith(str(ws_res))
            has_disk_settings = is_local or ("PYTEST_CURRENT_TEST" not in os.environ and settings_path is not None)
            app_settings = load_settings(workspace) if has_disk_settings else None

            role_settings = app_settings.roles.get(canonical, {}) if app_settings else {}
            configured_provider = role_settings.get("provider")
            configured_model = role_settings.get("model")

            if configured_provider:
                backend_id = configured_provider
                model_name = configured_model or role_cfg.get("model")
            elif role_cfg.get("backend") and role_cfg.get("backend") != "echo-agent":
                backend_id = role_cfg["backend"]
                model_name = role_cfg.get("model")
            else:
                backend_id = "echo-agent"
                model_name = role_cfg.get("model")

            if canonical in self._roles:
                self._roles[canonical]["backend"] = backend_id
                if model_name:
                    self._roles[canonical]["model"] = model_name

            registry = get_default_registry()
            backend = registry.get(backend_id) if backend_id in registry else None
            if backend is not None:
                backend = copy.copy(backend)
                if model_name:
                    backend.model = model_name
                    backend.model_name = model_name
            elif backend_id and backend_id != "echo-agent":
                from validators.harness.backend import ModelExecutionBackend
                backend = ModelExecutionBackend(
                    backend_id=backend_id,
                    model=model_name or "default",
                    available=True,
                )

            provider_adapter = None
            prov_cfg = (app_settings.providers.get(backend_id) if app_settings else None) or load_settings().providers.get(backend_id)

            if backend_id == "ollama":
                from validators.kernel.providers.adapter import OllamaAdapter
                from validators.kernel.settings import sanitize_model_name

                endpoint = (prov_cfg.base_url if prov_cfg else None) or getattr(backend, "endpoint", None) or os.getenv("OLLAMA_HOST", "http://localhost:11434")
                if endpoint and not endpoint.startswith("http"):
                    endpoint = f"http://{endpoint}"
                m = model_name or (prov_cfg.default_model if prov_cfg else None) or getattr(backend, "model", "ornith-1.5-16k:latest") or "ornith-1.5-16k:latest"
                m = sanitize_model_name(m, "ollama")
                t_val = role_cfg.get("timeout") or getattr(backend, "timeout", None)
                provider_adapter = OllamaAdapter(endpoint=endpoint, model=m, default_timeout=float(t_val) if t_val else None)

            elif backend_id in ("anthropic", "claude"):
                from validators.kernel.providers.adapter import AnthropicAdapter

                base_url = (prov_cfg.base_url if prov_cfg else None) or "https://api.anthropic.com"
                api_key = (prov_cfg.api_key if prov_cfg else None) or getattr(backend, "api_key", None) or os.getenv("ANTHROPIC_API_KEY", "")
                m = model_name or (prov_cfg.default_model if prov_cfg else None) or getattr(backend, "model", "claude-3-7-sonnet-20250219") or "claude-3-7-sonnet-20250219"
                t_val = role_cfg.get("timeout") or getattr(backend, "timeout", None)
                provider_adapter = AnthropicAdapter(base_url=base_url, api_key=api_key, model=m, default_timeout=float(t_val) if t_val else None)

            elif backend_id in ("openai", "openai-compatible", "openrouter", "custom") or (prov_cfg and prov_cfg.base_url and backend_id not in ("gemini", "google")):
                from validators.kernel.providers.adapter import OpenAICompatibleAdapter
                from validators.kernel.settings import sanitize_model_name

                default_url = "https://openrouter.ai/api/v1" if backend_id == "openrouter" else ("http://localhost:20128/v1" if backend_id == "custom" else "https://api.openai.com/v1")
                base_url = (prov_cfg.base_url if prov_cfg else None) or getattr(backend, "base_url", None) or default_url
                default_env_key = "OPENROUTER_API_KEY" if backend_id == "openrouter" else ("CUSTOM_API_KEY" if backend_id == "custom" else "OPENAI_API_KEY")
                api_key = (prov_cfg.api_key if prov_cfg else None) or getattr(backend, "api_key", None) or os.getenv(default_env_key, "")
                default_m = "anthropic/claude-3.7-sonnet" if backend_id == "openrouter" else ("default" if backend_id == "custom" else "gpt-4o")
                m = model_name or (prov_cfg.default_model if prov_cfg else None) or getattr(backend, "model", default_m) or default_m
                m = sanitize_model_name(m, backend_id)
                t_val = role_cfg.get("timeout") or getattr(backend, "timeout", None)
                provider_adapter = OpenAICompatibleAdapter(base_url=base_url, api_key=api_key, model=m, provider_name=backend_id, default_timeout=float(t_val) if t_val else None)

            elif backend_id in ("gemini", "google"):
                from validators.kernel.providers.adapter import GeminiAdapter

                base_url = (prov_cfg.base_url if prov_cfg else None) or "https://generativelanguage.googleapis.com/v1beta"
                api_key = (prov_cfg.api_key if prov_cfg else None) or getattr(backend, "api_key", None) or os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY", "")
                m = model_name or (prov_cfg.default_model if prov_cfg else None) or getattr(backend, "model", "gemini-2.0-flash") or "gemini-2.0-flash"
                t_val = role_cfg.get("timeout") or getattr(backend, "timeout", None)
                provider_adapter = GeminiAdapter(base_url=base_url, api_key=api_key, model=m, default_timeout=float(t_val) if t_val else None)

            exec_prof = getattr(app_settings, 'execution_profile', 'medium') if app_settings else 'medium'
            return AgentRunner(
                Path(workspace),
                agent,
                backend=backend,
                provider_adapter=provider_adapter,
                execution_profile=exec_prof,
                turn_timeout=(float(app_settings.provider_turn_timeout) if app_settings else None),
            )
        return AgentRunner(Path(workspace), agent, execution_profile='medium')

    def get_settings(self, workspace: str | None = None) -> dict[str, Any]:
        """Fetch current settings from workspace settings.json."""
        from validators.kernel.settings import load_settings
        ws = Path(workspace) if workspace else None
        return load_settings(ws).to_dict()

    def get_concurrency_status(self) -> dict[str, Any]:
        """Inspect the current global agent concurrency status."""
        return {
            "max_concurrent": self.concurrency_limiter.max_concurrent,
            "active_count": self.concurrency_limiter.active_count(),
            "available_slots": self.concurrency_limiter.available_slots(),
            "active_agents": self.concurrency_limiter.active_agents(),
            "active_operations": self.concurrency_limiter.active_operations(),
        }

    def update_settings(self, settings_data: dict[str, Any], workspace: str | None = None) -> dict[str, Any]:
        """Save settings updates to settings.json and apply to running daemon."""
        from validators.kernel.settings import StackMindSettings, save_settings
        ws = Path(workspace) if workspace else None
        settings_obj = StackMindSettings.from_dict(settings_data)
        saved_path = save_settings(settings_obj, ws)

        # Apply updated role mappings to current daemon roles
        for r_name, r_cfg in settings_obj.roles.items():
            canonical = self._canonical_role(r_name)
            prov = r_cfg.get("provider")
            mod = r_cfg.get("model")
            if prov and canonical in self._roles:
                self._roles[canonical]["backend"] = prov
                if mod:
                    self._roles[canonical]["model"] = mod

        return settings_obj.to_dict()

    def list_backends(self) -> list[dict[str, Any]]:
        from validators.harness.backend import get_default_registry

        return get_default_registry().list_backends()

    def list_roles(self) -> list[dict[str, Any]]:
        with self._lock:
            result = []
            for role_name, config in self._roles.items():
                entry: dict[str, Any] = {
                    "role": role_name,
                    "backend": config.get("backend", "echo-agent"),
                    "model": config.get("model"),
                    "status": config.get("status", "configured"),
                }
                if config.get("credential_ref"):
                    entry["credentialRef"] = config["credential_ref"]
                result.append(entry)
            return result

    def _canonical_role(self, role: str) -> str:
        role_lower = str(role or "").lower().strip()
        return _ROLE_ALIASES.get(role_lower, role_lower)

    def _role_target_identifiers(self, role: str) -> set[str]:
        canonical = self._canonical_role(role)
        agents = set(_ROLE_TO_AGENTS.get(canonical, [canonical]))
        agents.add(str(role).lower().strip())
        agents.add(canonical)
        return agents

    def configure_role_backend(
        self,
        role: str,
        backend: str,
        model: str | None = None,
        credential_ref: str | None = None,
    ) -> dict[str, Any]:
        """Configure the execution backend for an agent role.

        Strict Rebinding Guard:
        Must be rejected (raises ValueError) if target role has any non-terminal
        Work Order in flight or active operation. Rebinding is permitted only
        between assignments when the role has zero non-terminal work orders.
        """
        if not isinstance(role, str) or not role.strip():
            raise ValueError("role is required")
        if not isinstance(backend, str) or not backend.strip():
            raise ValueError("backend is required")

        if model:
            from validators.kernel.settings import sanitize_model_name
            model = sanitize_model_name(model, backend)

        canonical = self._canonical_role(role)
        target_ids = self._role_target_identifiers(role)

        with self._lock:
            for session in self._sessions.values():
                sess_agent = str(session.get("agent", "")).lower().strip()
                is_target_role = sess_agent in target_ids

                # 1. Active operation in session belonging to target role
                if is_target_role:
                    if session.get("active_operation") is not None and session.get("state") == "RUNNING":
                        raise ValueError(
                            f"Cannot rebind role '{role}': session '{session['session_id']}' has an active operation in flight"
                        )
                    for rec in session.get("journal", []):
                        if rec.get("status") not in _OPERATION_TERMINAL:
                            raise ValueError(
                                f"Cannot rebind role '{role}': operation '{rec.get('operation_id')}' is currently in flight ({rec.get('status')})"
                            )

                # 2. Any active operations explicitly tagged with target agent / role
                for rec in session.get("journal", []):
                    if rec.get("status") not in _OPERATION_TERMINAL:
                        op_agent = str(
                            rec.get("role")
                            or rec.get("agent_id")
                            or rec.get("metadata", {}).get("agent", sess_agent)
                        ).lower().strip()
                        if op_agent in target_ids:
                            raise ValueError(
                                f"Cannot rebind role '{role}': active operation '{rec.get('operation_id')}' belongs to role '{role}'"
                            )

                # 3. Created work orders in proposed / approved plans
                for plan in session.get("plans", {}).values():
                    for wo in plan.get("created_work_orders", []):
                        wo_status = str(wo.get("status", "ACTIVE")).upper()
                        if wo_status not in {"COMPLETED", "CANCELLED", "FAILED"}:
                            assigned = [str(a).lower().strip() for a in wo.get("assigned_agents", [])]
                            if any(a in target_ids for a in assigned):
                                raise ValueError(
                                    f"Cannot rebind role '{role}': in-flight non-terminal work order '{wo.get('id')}' assigned to role"
                                )

                # 4. Check workspace disk work orders
                workspace_str = session.get("workspace")
                if workspace_str:
                    active_wos_dir = Path(workspace_str) / ".sync" / "work-orders" / "ACTIVE"
                    if active_wos_dir.is_dir():
                        for wo_file in active_wos_dir.glob("*.yaml"):
                            try:
                                data = yaml.safe_load(wo_file.read_text(encoding="utf-8"))
                                if isinstance(data, dict):
                                    status = str(data.get("status", "ACTIVE")).upper()
                                    if status not in {"COMPLETED", "CANCELLED", "FAILED"}:
                                        assigned = [str(a).lower().strip() for a in data.get("assigned_agents", [])]
                                        if any(a in target_ids for a in assigned):
                                            raise ValueError(
                                                f"Cannot rebind role '{role}': in-flight non-terminal work order '{data.get('id', wo_file.stem)}' assigned to role"
                                            )
                            except ValueError:
                                raise
                            except Exception:
                                pass

            # Rebinding is permitted between assignments
            now = _now()
            entry: dict[str, Any] = {
                "backend": backend,
                "model": model,
                "status": "configured",
                "credential_ref": credential_ref,
                "updated_at": now,
            }
            self._roles[canonical] = entry
            self.events.publish(
                "role.backend_configured",
                "daemon",
                role=canonical,
                backend=backend,
                model=model,
                credential_ref=credential_ref,
            )
            self._save()
            return {
                "role": canonical,
                "backend": backend,
                "model": model,
                "appliedAt": now,
            }

    @staticmethod
    def _view(session: dict[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in session.items() if key != "active_operation"}

    def create_session(
        self,
        agent: str,
        provider: str,
        contract: dict[str, Any],
        workspace: str,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        if not all(isinstance(value, str) and value for value in (agent, provider, workspace)):
            raise ValueError("agent, provider, and workspace are required")
        if not isinstance(contract, dict):
            raise ValueError("contract must be an object")
        _scaffold_protocol_citizenship(Path(workspace), agent)
        with self._lock:
            identifier = session_id or str(uuid4())
            if identifier in self._sessions:
                raise ValueError("session already exists")
            session = {
                "session_id": identifier,
                "agent": agent,
                "provider": provider,
                "contract": contract,
                "workspace": workspace,
                "state": "RUNNING",
                "created_at": _now(),
                "updated_at": _now(),
                "journal": [],
                "plans": {},
                "active_operation": None,
            }
            self._sessions[identifier] = session
            self.events.publish("session.started", identifier, agent=agent, provider=provider)
            self.events.publish("attempt.started", identifier)
            self.events.publish("contract.loaded", identifier)
            self._save()
            return self._view(session)

    def get_session(self, session_id: str) -> dict[str, Any]:
        self._reconcile_stopped_operations(session_id)
        with self._lock:
            try:
                view = self._view(self._sessions[session_id])
                latest_run = self.get_active_run(session_id) or self.get_latest_run(session_id)
                if latest_run:
                    view["run"] = latest_run
                    view["phase"] = latest_run.get("phase")
                    if latest_run.get("error"):
                        view["error"] = latest_run.get("error")
                    elif str(latest_run.get("phase", "")).upper() == "COMPLETE":
                        view["error"] = None
                return view
            except KeyError as error:
                raise KeyError("unknown session") from error

    def list_sessions(self) -> list[dict[str, Any]]:
        with self._lock:
            s_ids = list(self._sessions.keys())
        for s_id in s_ids:
            self._reconcile_stopped_operations(s_id)
        with self._lock:
            return [self._view(session) for session in self._sessions.values()]

    def session_history(self, session_id: str) -> list[dict[str, Any]]:
        """Return the durable audit journal for one session."""
        with self._lock:
            try:
                return [dict(record) for record in self._sessions[session_id]["journal"]]
            except KeyError as error:
                raise KeyError("unknown session") from error

    def close_session(self, session_id: str) -> dict[str, Any]:
        """Explicitly close a session without conflating it with operation cancellation."""
        with self._lock:
            return self._set_state(session_id, "COMPLETED", "session.completed")

    def _set_state(self, session_id: str, state: str, event: str, allow_terminal: bool = False) -> dict[str, Any]:
        session = self._sessions.get(session_id)
        if not session:
            raise KeyError("unknown session")
        if not allow_terminal and session["state"] in _TERMINAL:
            raise ValueError("session is terminal")
        session["state"] = state
        session["updated_at"] = _now()
        self.events.publish(event, session_id, state=state)
        self._save()
        return self._view(session)

    def pause_session(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            return self._set_state(session_id, "PAUSED", "session.paused")

    def resume_session(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            session = self._sessions.get(session_id)
            if not session or (session["state"] not in {"PAUSED", "WAITING", "CANCELLED", "BLOCKED", "FAILED"} and session["state"] != "RUNNING"):
                raise ValueError("only paused or waiting sessions can be resumed")
            return self._set_state(session_id, "RUNNING", "session.resumed", allow_terminal=True)

    def propose_plan(
        self,
        session_id: str,
        plan_id: str,
        title: str,
        content: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Propose an architectural plan, placing it in AWAITING_APPROVAL state."""
        if not isinstance(plan_id, str) or not plan_id:
            raise ValueError("plan_id is required")
        if not isinstance(title, str) or not title:
            raise ValueError("title is required")
        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                raise KeyError("unknown session")
            if session["state"] in _TERMINAL:
                raise ValueError("session is terminal")

            plans = session.setdefault("plans", {})
            now = _now()
            meta = metadata or {}
            work_orders = meta.get("work_orders", [])

            # Save authoritative plan directly as PLAN.v{N}.md under central ~/.stackmindcli/projects/<slug>/
            workspace = session.get("workspace")
            if workspace and content:
                try:
                    from validators.kernel.home import save_authoritative_plan
                    auth_path, auth_ver = save_authoritative_plan(workspace, content)
                    meta["authoritative_plan_file"] = str(auth_path)
                    meta["version"] = auth_ver
                except Exception:
                    pass

            if plan_id in plans:
                existing = plans[plan_id]
                if existing.get("state") == "APPROVED":
                    raise ValueError(f"Plan '{plan_id}' is already APPROVED")
                # Revision of existing plan
                revisions = existing.setdefault("revisions", [])
                revisions.append({
                    "title": existing.get("title"),
                    "content": existing.get("content"),
                    "state": existing.get("state"),
                    "feedback": existing.get("feedback"),
                    "updated_at": existing.get("updated_at"),
                })
                existing.update(
                    title=title,
                    content=content,
                    metadata=meta,
                    work_orders=work_orders,
                    state="AWAITING_APPROVAL",
                    feedback=None,
                    updated_at=now,
                )
                plan_record = existing
            else:
                plan_record = {
                    "plan_id": plan_id,
                    "session_id": session_id,
                    "title": title,
                    "content": content,
                    "metadata": meta,
                    "work_orders": work_orders,
                    "state": "AWAITING_APPROVAL",
                    "feedback": None,
                    "created_at": now,
                    "updated_at": now,
                }
                plans[plan_id] = plan_record

            self.events.publish(
                "plan.proposed",
                session_id,
                plan_id=plan_id,
                title=title,
                content=content,
                metadata=meta,
                state="AWAITING_APPROVAL",
            )
            self._save()
            return dict(plan_record)

    def get_plan(self, session_id: str, plan_id: str | None = None) -> dict[str, Any]:
        """Return the specified plan or the latest plan for the session."""
        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                raise KeyError("unknown session")
            plans = session.get("plans", {})
            if plan_id is not None:
                if plan_id not in plans:
                    raise KeyError(f"plan '{plan_id}' not found in session")
                return dict(plans[plan_id])
            if not plans:
                raise KeyError(f"no plans found in session '{session_id}'")
            return dict(list(plans.values())[-1])

    def list_plans(self, session_id: str) -> list[dict[str, Any]]:
        """Return all plans proposed in the session."""
        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                raise KeyError("unknown session")
            return [dict(p) for p in session.get("plans", {}).values()]

    def get_next_plan_id(self, session_id: str) -> str:
        """Generate the next monotonically increasing plan ID for a session (e.g. PLAN-001, PLAN-002)."""
        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                return "PLAN-001"
            plans = session.get("plans", {})
            max_num = 0
            for pid in plans.keys():
                m = re.match(r"^PLAN-(\d+)$", str(pid))
                if m:
                    max_num = max(max_num, int(m.group(1)))
            return f"PLAN-{max_num + 1:03d}"

    def approve_plan(
        self, session_id: str, plan_id: str, reason: str = ""
    ) -> list[dict[str, Any]]:
        """Approve a proposed plan and create its persistent Work Orders."""
        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                raise KeyError("unknown session")
            plans = session.get("plans", {})
            if plan_id not in plans:
                raise KeyError(f"plan '{plan_id}' not found in session")

            plan = plans[plan_id]
            if plan.get("state") != "AWAITING_APPROVAL":
                from validators.kernel.daemon.supervisor import Phase
                has_active_post_approval_run = any(
                    r.session_id == session_id and r.phase not in (Phase.INIT, Phase.PLANNING, Phase.AWAITING_APPROVAL)
                    for r in self._active_runs.values()
                )
                if str(plan.get("state", "")).upper() == "APPROVED" and not has_active_post_approval_run:
                    return plan.get("created_work_orders", [])
                raise ValueError("Plan is not in AWAITING_APPROVAL state")

            now = _now()
            plan["state"] = "APPROVED"
            plan["updated_at"] = now
            plan["approval_reason"] = reason

            # Copy approved golden plan to workspace PLAN.md
            try:
                from validators.kernel.home import copy_approved_plan_to_workspace, save_authoritative_plan
                ver = plan.get("metadata", {}).get("version")
                if not ver and plan.get("content"):
                    _, ver = save_authoritative_plan(session["workspace"], plan["content"])
                    plan.setdefault("metadata", {})["version"] = ver
                copy_approved_plan_to_workspace(session["workspace"], version=ver)
            except Exception:
                pass

            created_work_orders: list[dict[str, Any]] = []
            proposed_wos = plan.get("metadata", {}).get("work_orders", [])
            workspace = Path(session["workspace"])
            wo_dir = workspace / ".sync" / "work-orders" / "ACTIVE"
            is_goal_plan = bool(plan.get("metadata", {}).get("is_goal"))

            if is_goal_plan and (workspace / ".sync").exists():
                try:
                    from .authoring import synthesize_child_work_orders, reconcile_active_work_orders_with_plan
                    synthesized = synthesize_child_work_orders(workspace, plan, session_id=session_id)
                    if synthesized:
                        created_work_orders = synthesized
                    reconcile_active_work_orders_with_plan(workspace)
                except Exception:
                    pass
            else:
                for item in proposed_wos:
                    if isinstance(item, dict):
                        wo_id = str(item.get("id") or item.get("wo_id"))
                        wo_record = {
                            "id": wo_id,
                            "title": item.get("title", f"Work order {wo_id}"),
                            "type": item.get("type", "FEATURE"),
                            "status": "ACTIVE",
                            "priority": item.get("priority", "P0"),
                            "assigned_agents": item.get("assigned_agents", [session["agent"]]),
                            "description": item.get("description", ""),
                            "created": now,
                            "updated": now,
                        }
                        for k, v in item.items():
                            if k not in wo_record:
                                wo_record[k] = v
                    else:
                        wo_id = str(item)
                        wo_record = {
                            "id": wo_id,
                            "title": f"Work order {wo_id}",
                            "type": "FEATURE",
                            "status": "ACTIVE",
                            "priority": "P0",
                            "assigned_agents": [session["agent"]],
                            "description": "",
                            "created": now,
                            "updated": now,
                        }

                    created_work_orders.append(wo_record)
                    if (workspace / ".sync").exists():
                        try:
                            wo_dir.mkdir(parents=True, exist_ok=True)
                            wo_path = wo_dir / f"{wo_id}.yaml"
                            with wo_path.open("w", encoding="utf-8") as handle:
                                yaml.safe_dump(wo_record, handle, sort_keys=False)
                        except Exception:
                            pass
                        index_path = workspace / ".sync" / "work-orders" / "INDEX.yaml"
                        if index_path.exists():
                            try:
                                index_data = yaml.safe_load(index_path.read_text(encoding="utf-8"))
                                if isinstance(index_data, dict) and "orders" in index_data:
                                    existing_ids = {
                                        o.get("id")
                                        for o in index_data["orders"]
                                        if isinstance(o, dict)
                                    }
                                    if wo_id not in existing_ids:
                                        index_data["orders"].append({
                                            "id": wo_id,
                                            "type": wo_record.get("type", "FEATURE"),
                                            "title": wo_record.get("title", f"Work order {wo_id}"),
                                            "status": wo_record.get("status", "ACTIVE"),
                                            "priority": wo_record.get("priority", "P0"),
                                            "assigned_agents": wo_record.get("assigned_agents", [session["agent"]]),
                                            "dependencies": wo_record.get("dependencies", []),
                                            "deliverable": wo_record.get("deliverable"),
                                            "created": wo_record.get("created"),
                                            "updated": wo_record.get("updated"),
                                            "file": f"work-orders/ACTIVE/{wo_id}.yaml",
                                        })
                                        with index_path.open("w", encoding="utf-8") as handle:
                                            yaml.safe_dump(index_data, handle, sort_keys=False)
                            except Exception:
                                pass

            plan["created_work_orders"] = created_work_orders
            self.events.publish(
                "plan.approved",
                session_id,
                plan_id=plan_id,
                reason=reason,
                work_orders=[w["id"] for w in created_work_orders],
                created_records=created_work_orders,
            )
            self._save()

            # For bootstrap goal plans, dispatch Turn 2: Architecture authors child WOs and Contracts
            if is_goal_plan:
                already_authoring = False
                for r in session.get("journal", []):
                    if r.get("metadata", {}).get("is_authoring") and r.get("status") not in _OPERATION_TERMINAL:
                        already_authoring = True
                        break
                if not already_authoring:
                    allocated_ids = [
                        str(w.get("id"))
                        for w in created_work_orders
                        if isinstance(w, dict) and w.get("id")
                    ]
                    if not allocated_ids:
                        try:
                            from .authoring import get_next_work_order_int
                            start_wo_idx = get_next_work_order_int(workspace)
                            allocated_ids = [f"WO-{start_wo_idx + i:03d}" for i in range(len(proposed_wos) or 1)]
                        except Exception:
                            allocated_ids = ["WO-001"]

                    example_id = allocated_ids[0] if allocated_ids else "WO-001"
                    allocated_list_str = ", ".join(allocated_ids)
                    allocated_mapping_lines = []
                    if created_work_orders:
                        for i, w in enumerate(created_work_orders):
                            if isinstance(w, dict) and w.get("id"):
                                m_id = w.get("milestone_id") or f"Milestone {i+1}"
                                allocated_mapping_lines.append(f"  - {m_id}: {w['id']} ('{w.get('title', '')}')")
                    elif proposed_wos:
                        for i, w in enumerate(proposed_wos):
                            wo_id = allocated_ids[i] if i < len(allocated_ids) else f"WO-{i+1:03d}"
                            t = w.get("title", "") if isinstance(w, dict) else str(w)
                            allocated_mapping_lines.append(f"  - Milestone {i+1}: {wo_id} ('{t}')")

                    allocated_already_on_disk = [
                        wid for wid in allocated_ids
                        if (workspace / ".sync" / "work-orders" / "ACTIVE" / f"{wid}.yaml").is_file()
                        and (workspace / ".sync" / "contracts" / f"{wid}.yaml").is_file()
                    ]
                    if allocated_already_on_disk and len(allocated_already_on_disk) == len(allocated_ids):
                        status_guidance = (
                            f"\nEXISTING AUTHORING RECOGNIZED: All approved milestones already have corresponding Work Orders and Contracts on disk ({', '.join(allocated_already_on_disk)}).\n"
                            "Inspect them if needed. If any require refinement, use update_work_order or write_file; otherwise return your final HarnessDecision JSON declaring status 'completed'."
                        )
                    elif allocated_already_on_disk:
                        status_guidance = (
                            f"\nPARTIAL AUTHORING DETECTED: The following work orders and contracts are already on disk: {', '.join(allocated_already_on_disk)}.\n"
                            f"Please ensure the remaining allocated work orders are authored using write_file or batch_write_files."
                        )
                    else:
                        status_guidance = (
                            "Call write_file or batch_write_files to write each Work Order YAML to .sync/work-orders/ACTIVE/<WO-ID>.yaml "
                            "and each Contract YAML to .sync/contracts/<WO-ID>.yaml conforming to the provided schemas."
                        )

                    allocated_block = ""
                    if allocated_mapping_lines:
                        allocated_block = (
                            f"\nAllocated Work Order IDs for approved milestones:\n"
                            + "\n".join(allocated_mapping_lines)
                            + f"\n\nCRITICAL ANTI-COLLISION RULE: You MUST author using ONLY the allocated IDs above ({allocated_list_str}). "
                            f"Do NOT reuse completed Work Order IDs.\n"
                        )

                    authoring_prompt = (
                        f"The architecture plan '{plan_id}' has been approved by the operator (reason: {reason or 'Approved by operator'}).\n\n"
                        "Your task now as Senior Architect is to finalize the implementation Work Orders and Contracts for the tasks in PLAN.md:\n"
                        f"{allocated_block}\n"
                        f"{status_guidance}\n\n"
                        "1. Review PLAN.md for the approved milestones and tasks.\n"
                        f"2. Ensure each allocated task has a valid Work Order YAML in .sync/work-orders/ACTIVE/<WO-ID>.yaml "
                        f"(e.g. {example_id}.yaml) conforming to schemas/work-order.schema.json.\n"
                        f"3. Ensure each Work Order has a corresponding Contract YAML in .sync/contracts/<WO-ID>.yaml "
                        f"(e.g. {example_id}.yaml) conforming to schemas/contract.schema.json.\n"
                        "4. Do NOT explicitly specify or force TDD companion test deliverables on Backend or Frontend work orders. "
                        "Let Backend and Frontend focus on their assigned deliverables according to their work orders (they are permitted to author "
                        "unit tests if they wish to self-verify). QA/verification Work Orders (assigned to gemma) MUST declare an "
                        "executable code deliverable under tests/ — when QA's turn arrives, QA will inspect the deliverables and any "
                        "existing unit tests, then author an independent end-to-end test suite for comprehensive code quality and verification.\n"
                        "5. When all work orders and contracts are finalized, return the final HarnessDecision JSON declaring status 'completed' "
                        "and modified_files listing all authored files."
                    )
                    turn_wo_id = plan.get("metadata", {}).get("work_order_id") or "WO-000"
                    if turn_wo_id == "WO-000" and not (workspace / ".sync" / "work-orders" / "ACTIVE" / "WO-000.yaml").exists() and not (workspace / ".sync" / "work-orders" / "COMPLETED" / "WO-000.yaml").exists():
                        try:
                            synthesize_bootstrap_planning(
                                workspace,
                                plan.get("title", "Architecture Planning"),
                                wo_id="WO-000",
                                assigned_agent="claude",
                            )
                        except Exception:
                            pass
                    turn_op = self.start_turn(
                        session_id,
                        authoring_prompt,
                        role="architecture",
                        agent_id="claude",
                        work_order_id=turn_wo_id,
                        is_authoring=True,
                    )
                    from .supervisor import Phase
                    has_active_run = any(
                        r.session_id == session_id and r.phase not in (Phase.COMPLETE, Phase.FAILED, Phase.BLOCKED)
                        for r in self._active_runs.values()
                    )
                    if not has_active_run and (workspace / ".sync").exists():
                        try:
                            run_id = f"run-{uuid4().hex[:8]}"
                            run_state = self.supervisor.start_run(
                                run_id,
                                plan.get("title") or "Goal Execution",
                                workspace,
                                session_id,
                                bootstrap_mode=True,
                            )
                            run_state.plan_id = plan_id
                            run_state.phase = Phase.AUTHORING
                            if turn_op and isinstance(turn_op, dict) and turn_op.get("operation_id"):
                                run_state.authoring_operation_id = turn_op["operation_id"]
                            self._active_runs[run_id] = run_state
                            stop_event = Event()
                            self._run_stop_events[run_id] = stop_event
                            driver_thread = Thread(
                                target=self._drive_run,
                                args=(run_id, stop_event),
                                name=f"stackmind-supervisor-{run_id}",
                                daemon=True,
                            )
                            self._run_driver_threads[run_id] = driver_thread
                            driver_thread.start()
                        except Exception:
                            pass

            self._operation_event.set()
            return [dict(w) for w in created_work_orders]

    def reject_plan(
        self, session_id: str, plan_id: str, reason: str = ""
    ) -> dict[str, Any]:
        """Reject a proposed plan with operator feedback, creating zero Work Orders."""
        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                raise KeyError("unknown session")
            plans = session.get("plans", {})
            if plan_id not in plans:
                raise KeyError(f"plan '{plan_id}' not found in session")

            plan = plans[plan_id]
            if plan.get("state") != "AWAITING_APPROVAL":
                raise ValueError("Plan is not in AWAITING_APPROVAL state")

            now = _now()
            plan["state"] = "REJECTED"
            plan["feedback"] = reason
            plan["reason"] = reason
            plan["updated_at"] = now
            plan["created_work_orders"] = []

            self.events.publish(
                "plan.rejected",
                session_id,
                plan_id=plan_id,
                reason=reason,
            )
            self._save()
            return dict(plan)

    def approve_run(self, session_id: str, reason: str = "") -> dict[str, Any]:
        """Approve an active supervisor run awaiting operator approval."""
        with self._lock:
            active_run = None
            for state in self._active_runs.values():
                if state.session_id == session_id:
                    active_run = state
                    break
            if not active_run:
                raise KeyError("no active supervisor run for session")

            # Route through approve_plan to unify the approval path
            if not active_run.plan_id:
                session_obj = self._sessions.get(session_id, {})
                for p_id, p_obj in reversed(list(session_obj.get("plans", {}).items())):
                    if str(p_obj.get("state", "")).upper() in ("AWAITING_APPROVAL", "PROPOSED", "DRAFT"):
                        active_run.plan_id = p_id
                        break

            if active_run.plan_id:
                try:
                    self.approve_plan(session_id, active_run.plan_id, reason=reason)
                except Exception:
                    pass

            self.events.publish(
                "run.approved",
                session_id,
                run_id=active_run.run_id,
                reason=reason,
            )
            self._save()
            return active_run.to_dict()

    def reject_run(self, session_id: str, reason: str = "") -> dict[str, Any]:
        """Reject an active supervisor run awaiting operator approval."""
        with self._lock:
            active_run = None
            for state in self._active_runs.values():
                if state.session_id == session_id:
                    active_run = state
                    break
            if not active_run:
                raise KeyError("no active supervisor run for session")

            # Route through reject_plan to unify the rejection path
            if active_run.plan_id:
                self.reject_plan(session_id, active_run.plan_id, reason=reason)

            self.events.publish(
                "run.rejected",
                session_id,
                run_id=active_run.run_id,
                reason=reason,
            )
            self._save()
            return active_run.to_dict()

    _FP_VOLATILE_KEYS = frozenset({
        "updated",
        "updated_at",
        "last_updated",
        "synced_at",
        "completed_at",
        "reverified_at",
        "timestamp",
        "at",
        "last_checked",
    })

    @classmethod
    def _strip_volatile_fp_fields(cls, obj: Any) -> Any:
        if isinstance(obj, dict):
            return {
                k: cls._strip_volatile_fp_fields(v)
                for k, v in obj.items()
                if k not in cls._FP_VOLATILE_KEYS
            }
        if isinstance(obj, list):
            return [cls._strip_volatile_fp_fields(v) for v in obj]
        return obj

    def _compute_resume_fingerprint(self, state: Any, ws: Path) -> str:
        """Hash normalized workspace work-orders, contracts, and manifests (content-based, mtime-independent)."""
        import hashlib
        import json

        h = hashlib.sha256()
        h.update(str(sorted(getattr(state, "completed_wo_ids", []) or [])).encode("utf-8"))
        h.update(str(sorted(getattr(state, "worker_wo_ids", []) or [])).encode("utf-8"))
        for sub in (
            ws / ".sync" / "PLAN.md",
            ws / ".sync" / "playbook" / "PLAN.md",
            ws / "package.json",
            ws / "package-lock.json",
            ws / "pyproject.toml",
            ws / "requirements.txt",
        ):
            if sub.is_file():
                try:
                    raw = sub.read_bytes()
                    h.update(f"{sub.name}:".encode("utf-8"))
                    h.update(hashlib.sha256(raw).digest())
                except OSError:
                    pass
        for folder in (
            ws / ".sync" / "work-orders" / "ACTIVE",
            ws / ".sync" / "work-orders" / "COMPLETED",
            ws / ".sync" / "work-orders" / "CANCELLED",
            ws / ".sync" / "contracts",
        ):
            if folder.is_dir():
                for item in sorted(folder.glob("*.yaml")):
                    try:
                        raw_text = item.read_text(encoding="utf-8", errors="ignore")
                        parsed = yaml.safe_load(raw_text)
                        cleaned = self._strip_volatile_fp_fields(parsed)
                        canonical = json.dumps(cleaned, sort_keys=True, default=str).encode("utf-8")
                        h.update(f"{folder.name}/{item.name}:".encode("utf-8"))
                        h.update(hashlib.sha256(canonical).digest())
                    except (OSError, yaml.YAMLError, TypeError, ValueError):
                        try:
                            h.update(f"{folder.name}/{item.name}:".encode("utf-8"))
                            h.update(hashlib.sha256(item.read_bytes()).digest())
                        except OSError:
                            pass
        return h.hexdigest()

    def _prepare_run_for_resume(
        self,
        state: Any,
        session: dict[str, Any],
        ws: Path,
        *,
        preserve_counters: bool = False,
        reset_transient_qa: bool = False,
    ) -> Any:
        """Reset failed/blocked run state, unblock work orders on disk, and invalidate stale operations."""
        from .supervisor import Phase

        qa_retry_scopes = []
        if reset_transient_qa and not preserve_counters:
            completed = set(getattr(state, "completed_wo_ids", []) or [])
            for wo_id, blocker in (getattr(state, "worker_blockers", {}) or {}).items():
                if wo_id in completed or not isinstance(blocker, dict):
                    continue
                if str(blocker.get("failure_code") or "").upper() in {
                    "QA_VERDICT_MISSING",
                    "QA_REVIEW_BUDGET_EXHAUSTED",
                }:
                    qa_retry_scopes.append(str(wo_id))

        state.contention_count = 0
        state.batch_operation_id = None
        state.recovery_wo_id = None
        state.recovery_decision_operation_id = None
        state.stall_ticks = 0
        state.turn_deadline = None
        state.waiting_for_human_entered_at = None

        if not preserve_counters:
            state.error = None
            state.blocked_wo_ids.clear()
            state.failed_wo_ids.clear()
            state.retry_counts.clear()
            state.recovery_attempts.clear()
            state.worker_retries.clear()
            state.qa_reworks.clear()
            if isinstance(getattr(state, "repair_transactions", None), dict):
                state.repair_transactions.clear()
            state.gitops_retries = 0
            state.planning_retries = 0
            state.daemon_restarts = 0
            state.budget_exhausted = False
            env_budget_str = os.environ.get("STACKMIND_TURN_BUDGET")
            try:
                default_grant = int(env_budget_str) if env_budget_str else 500
            except ValueError:
                default_grant = 500
            if not preserve_counters and getattr(state, "global_turn_budget", 0) <= 50:
                state.global_turn_budget = max(getattr(state, "initial_turn_budget", 0) or 100, default_grant)
            state.human_resumes_used = 0
            state.max_human_resumes = max(getattr(state, "max_human_resumes", 2), 100)
            state.max_daemon_restarts = max(getattr(state, "max_daemon_restarts", 3), 50)
            state.run_started_at = time.monotonic()
            state.dependency_escalation_retries.clear()
            state.integration_retries = 0
            state.worker_blockers.clear()
            state.integration_blockers.clear()
            state.integration_rework_rounds = 0
            state.authoring_repair_attempts = 0
            state.final_prerequisite_rounds = 0
            state.final_review_rounds = 0
            state.gitops_retries = 0
            if hasattr(state, "final_review_history"):
                state.final_review_history.clear()
            if hasattr(state, "budget_usage") and isinstance(state.budget_usage, dict):
                for k in ("FINAL_REVIEW", "final_review", "GITOPS", "gitops"):
                    state.budget_usage.pop(k, None)
        for wo_id in qa_retry_scopes:
            from .supervisor.attempts import BudgetKey, renew_budget

            renew_budget(
                state,
                BudgetKey.QA_REVIEW,
                wo_id,
                reason="explicit resume after QA review failed without a valid verdict",
                renewal_kind="human_resume",
                allow_unchanged_input=True,
            )
            state.qa_feedback_packets.pop(wo_id, None)
            state.qa_review_operations.pop(wo_id, None)
        if session.get("state") != "COMPLETED":
            session["state"] = "RUNNING"
            session["updated_at"] = _now()
        if hasattr(self, "_sessions"):
            real_sess = self._sessions.get(state.session_id)
            if real_sess and real_sess.get("state") != "COMPLETED":
                real_sess["state"] = "RUNNING"
                real_sess["updated_at"] = _now()
        if not getattr(state, "plan_id", None):
            try:
                plans = self.list_plans(state.session_id)
                if plans:
                    state.plan_id = plans[-1].get("plan_id") or "PLAN-001"
            except Exception:
                pass
            if not getattr(state, "plan_id", None) and ((ws / ".sync" / "playbook" / "PLAN.md").is_file() or (ws / "PLAN.md").is_file()):
                state.plan_id = "PLAN-001"
        # Held-back QA re-dispatch is likewise released: the fresh QA turn
        # re-evaluates the deliverables and re-routes defects if they persist.
        if hasattr(state, "qa_rework_targets"):
            state.qa_rework_targets.clear()

        # Archive any pre-existing unconsumed QA verdicts so freshly resumed worker turns
        # are not immediately failed by obsolete findings from prior sessions.
        # Completed work orders must preserve their authoritative passing QA verdicts.
        completed_wos = set(getattr(state, "completed_wo_ids", []))
        for wo in getattr(state, "worker_wo_ids", []):
            if wo in completed_wos:
                continue
            try:
                self.supervisor._archive_verdicts_for_wo(wo, ws)
            except Exception:
                pass

        # Invalidate any existing non-completed operations in the session journal
        # so the supervisor does not immediately re-block on stale historical failures.
        completed_set = set(state.completed_wo_ids)
        if not hasattr(state, "ignored_operation_ids"):
            state.ignored_operation_ids = []
        for op in session.get("journal", []):
            op_wo = op.get("work_order_id")
            op_id = op.get("operation_id")
            op_status = str(op.get("status", "")).upper()
            if op_id and (op_status in ("FAILED", "BLOCKED", "CANCELLED") or op_wo is None or op_wo not in completed_set):
                if op_status == "COMPLETED":
                    continue
                if op_id not in state.ignored_operation_ids:
                    state.ignored_operation_ids.append(op_id)
                if op_status not in _OPERATION_TERMINAL:
                    t = self._turn_threads.get(op_id)
                    if t is None or not t.is_alive():
                        op["status"] = "CANCELLED"
                        op.setdefault("transitions", []).append({
                            "status": "CANCELLED",
                            "at": _now(),
                            "reason": "invalidated_on_resume",
                        })
                        c_event = self._active.get(op_id)
                        if c_event:
                            c_event.set()

        # Clear session active_operation if it was pointing to an invalidated or dead operation
        active_op_id = session.get("active_operation")
        if active_op_id:
            if active_op_id in state.ignored_operation_ids:
                session["active_operation"] = None
            else:
                t = self._turn_threads.get(active_op_id)
                if t is None or not t.is_alive():
                    session["active_operation"] = None
        if not session.get("active_operation"):
            self._prune_stale_contention_queue(session)

        # Clean up any stale active duplicates for work orders that are already completed
        # and populate state.completed_wo_ids from disk before unblocking in-flight work orders
        active_dir = ws / ".sync" / "work-orders" / "ACTIVE"
        completed_dir = ws / ".sync" / "work-orders" / "COMPLETED"
        if active_dir.is_dir() and completed_dir.is_dir():
            for comp_file in completed_dir.glob("*.yaml"):
                act_file = active_dir / comp_file.name
                if act_file.is_file():
                    try:
                        act_file.unlink()
                    except OSError:
                        pass
                if comp_file.stem not in getattr(state, "completed_wo_ids", []):
                    state.completed_wo_ids.append(comp_file.stem)
                if state.planning_wo_id == comp_file.stem:
                    state.planning_wo_id = None

        # Check ACTIVE directory for work orders that already completed
        active_dir = ws / ".sync" / "work-orders" / "ACTIVE"
        if active_dir.is_dir():
            for act_file in list(active_dir.glob("*.yaml")):
                try:
                    adata = yaml.safe_load(act_file.read_text(encoding="utf-8"))
                    if isinstance(adata, dict) and adata.get("completion") and isinstance(adata["completion"], dict):
                        comp = adata["completion"]
                        from validators.harness.review_gate import _is_path_like
                        if isinstance(comp.get("missing_deliverables"), list):
                            comp["missing_deliverables"] = [
                                m for m in comp["missing_deliverables"]
                                if _is_path_like(str(m))
                            ]
                            if not comp["missing_deliverables"]:
                                comp.pop("missing_deliverables", None)
                        if comp.get("deliverable_hashes") and not comp.get("missing_deliverables"):
                            adata["status"] = "COMPLETED"
                            adata.pop("error", None)
                            adata.pop("blocked_reason", None)
                            adata.pop("cancellation_reason", None)
                            dest = completed_dir / act_file.name
                            dest.write_text(yaml.safe_dump(adata, sort_keys=False), encoding="utf-8")
                            act_file.unlink(missing_ok=True)
                            if act_file.stem not in getattr(state, "completed_wo_ids", []):
                                state.completed_wo_ids.append(act_file.stem)
                except Exception:
                    pass

        # Unblock non-completed work orders on disk (resetting status to ACTIVE and clearing errors)
        self.supervisor.unblock_in_flight_work_orders(state, preserve_counters=preserve_counters)

        # Synchronize INDEX.yaml and TREE.yaml with the unblocked work orders
        try:
            if hasattr(self.supervisor, "_reconcile_stranded_review_orders"):
                self.supervisor._reconcile_stranded_review_orders(ws, state)
        except Exception:
            pass
        try:
            from validators.harness.delivery_integrity import revalidate_stale_deliverables
            revalidate_stale_deliverables(ws, state)
        except Exception:
            pass
        try:
            from validators.harness.runner import HarnessRunner
            HarnessRunner._sync_index_and_tree_yaml(ws)
        except Exception:
            pass

        # Ensure project configuration exists in .sync/config.yaml
        cfg_path = ws / ".sync" / "config.yaml"
        if not cfg_path.is_file():
            try:
                cfg_path.write_text(
                    yaml.safe_dump({"environment": "development"}, sort_keys=False),
                    encoding="utf-8",
                )
            except Exception:
                pass

        # Reconcile active work orders with PLAN.md
        try:
            from .authoring import reconcile_active_work_orders_with_plan
            reconcile_active_work_orders_with_plan(ws)
        except Exception:
            pass

        if not preserve_counters:
            # Reset exhausted authoring repair, recovery, and retry counters so explicit human resumes have a fresh chance
            state.authoring_repair_attempts = 0
            state.authoring_operation_failed = False
            if hasattr(state, "dependency_escalation_retries") and isinstance(state.dependency_escalation_retries, dict):
                state.dependency_escalation_retries.clear()
            if hasattr(state, "recovery_attempts") and isinstance(state.recovery_attempts, dict):
                state.recovery_attempts.clear()
            if hasattr(state, "worker_retries") and isinstance(state.worker_retries, dict):
                state.worker_retries.clear()
            if hasattr(state, "worker_blockers") and isinstance(state.worker_blockers, dict):
                state.worker_blockers.clear()
            if hasattr(state, "dispatch_failures") and isinstance(state.dispatch_failures, dict):
                state.dispatch_failures.clear()
            state.recovery_wo_id = None
            state.recovery_decision_operation_id = None
            state.integration_retries = 0
            if state.error and ("exhausted" in state.error or "blocked" in state.error.lower() or "failed" in state.error.lower()):
                state.error = None

        # Prune stale dependency waits for non-active or completed work orders
        if hasattr(state, "dependency_waits") and isinstance(state.dependency_waits, dict):
            active_stems = {p.stem for p in active_dir.glob("*.yaml")} if active_dir.is_dir() else set()
            for wid in list(state.dependency_waits.keys()):
                if wid not in active_stems or wid in getattr(state, "completed_wo_ids", []):
                    state.dependency_waits.pop(wid, None)

        # Clean up stale superseded_wo_ids: any work order that is active or completed on disk is not superseded
        if hasattr(state, "superseded_wo_ids") and isinstance(state.superseded_wo_ids, list):
            state.superseded_wo_ids = [
                wid for wid in state.superseded_wo_ids
                if wid not in getattr(state, "completed_wo_ids", [])
                and not (active_dir / f"{wid}.yaml").is_file()
            ]

        self.supervisor._discover_worker_wos(state)

        # Restore missing contracts for active worker work orders
        contracts_dir = ws / ".sync" / "contracts"
        contracts_dir.mkdir(parents=True, exist_ok=True)
        for wo_id in getattr(state, "worker_wo_ids", []):
            wo_contract_path = contracts_dir / f"{wo_id}.yaml"
            if not wo_contract_path.is_file():
                restored = self.supervisor._find_latest_contract_for_wo(ws, state.run_id, wo_id)
                if restored:
                    wo_contract_path.write_text(yaml.safe_dump(restored, sort_keys=False), encoding="utf-8")
                else:
                    wo_file = ws / ".sync" / "work-orders" / "ACTIVE" / f"{wo_id}.yaml"
                    if wo_file.is_file():
                        try:
                            wo_data = yaml.safe_load(wo_file.read_text(encoding="utf-8")) or {}
                            agents = wo_data.get("assigned_agents") or []
                            agent = str(agents[0]) if agents else "backend"
                            from .authoring import build_child_contract
                            deliv_spec = wo_data.get("deliverable")
                            deliv_path = deliv_spec.get("path", "") if isinstance(deliv_spec, dict) else ""
                            est = (
                                wo_data.get("implementation_estimate")
                                if isinstance(wo_data.get("implementation_estimate"), dict)
                                else {}
                            )
                            max_files = est.get("max_files_touched")
                            contract_data = build_child_contract(
                                wo_id=wo_id,
                                agent_id=agent,
                                role=self.supervisor._role_for_agent(agent),
                                deliverable_path=deliv_path or None,
                                max_files_touched=max_files if isinstance(max_files, int) else 5,
                                title=wo_data.get("title", ""),
                                description=wo_data.get("description"),
                            )
                            contract_data["work_order"] = wo_id
                            contract_data["contract_revision"] = 1
                            wo_contract_path.write_text(
                                yaml.safe_dump(contract_data, sort_keys=False),
                                encoding="utf-8",
                            )
                        except Exception:
                            pass

        # Ensure active worker work orders have a viable file budget on resume to prevent immediate re-blocking
        for wo_id in getattr(state, "worker_wo_ids", []):
            wo_contract_path = contracts_dir / f"{wo_id}.yaml"
            if wo_contract_path.is_file():
                try:
                    cdata = yaml.safe_load(wo_contract_path.read_text(encoding="utf-8"))
                    if isinstance(cdata, dict) and isinstance(cdata.get("budget"), dict):
                        b_val = cdata["budget"].get("max_files_touched")
                        if isinstance(b_val, int) and b_val <= 1:
                            cdata["budget"]["max_files_touched"] = 5
                            wo_contract_path.write_text(yaml.safe_dump(cdata, sort_keys=False), encoding="utf-8")
                            wo_file = ws / ".sync" / "work-orders" / "ACTIVE" / f"{wo_id}.yaml"
                            if wo_file.is_file():
                                w_raw = yaml.safe_load(wo_file.read_text(encoding="utf-8"))
                                if isinstance(w_raw, dict) and isinstance(w_raw.get("implementation_estimate"), dict):
                                    w_raw["implementation_estimate"]["max_files_touched"] = 5
                                    wo_file.write_text(yaml.safe_dump(w_raw, sort_keys=False), encoding="utf-8")
                except Exception:
                    pass

        # Compile authoring artifacts to inject deliverable paths and normalize invariants
        try:
            from validators.harness.authoring_compiler import compile_authoring_artifacts
            from validators.harness.authoring_readiness import load_plan_milestones
            compile_authoring_artifacts(ws, load_plan_milestones(ws), planning_wo_id=state.planning_wo_id)
        except Exception:
            pass

        # Check if active work orders now pass readiness
        target_phase = None
        try:
            from validators.harness.authoring_readiness import validate_authoring_readiness
            readiness = validate_authoring_readiness(
                ws,
                plan_id=state.plan_id or "",
                planning_wo_id=state.planning_wo_id,
                completed_wo_ids=state.completed_wo_ids,
            )
            if readiness.ready and state.worker_wo_ids:
                state.published_wo_ids = sorted(state.worker_wo_ids)
                state.readiness_issues = []
                target_phase = Phase.DISPATCHING
        except Exception:
            pass

        if target_phase is None:
            prev_phase = None
            if state.transitions:
                for t in reversed(state.transitions):
                    p_from = t.get("from")
                    try:
                        candidate = Phase(p_from) if p_from else None
                    except ValueError:
                        candidate = None
                    if candidate and candidate not in (
                        Phase.FAILED,
                        Phase.BLOCKED,
                        Phase.ARCHITECT_REPAIR,
                        Phase.ARCHITECT_RECOVERY_DECISION,
                        Phase.WAITING_FOR_HUMAN,
                        Phase.INIT,
                    ):
                        if getattr(state, "completed_wo_ids", None) and candidate in (Phase.PLANNING, Phase.AUTHORING, Phase.AUTHORING_READINESS_GATE):
                            continue
                        prev_phase = candidate
                        break

            pending_workers = [
                wid for wid in getattr(state, "worker_wo_ids", [])
                if wid not in getattr(state, "completed_wo_ids", [])
                and wid != getattr(state, "gitops_wo_id", None)
            ]
            if pending_workers and prev_phase in (Phase.FINAL_REVIEW, Phase.GITOPS, Phase.INTEGRATION_REVIEW):
                target_phase = Phase.DISPATCHING
            elif prev_phase:
                target_phase = prev_phase
            else:
                non_gitops_workers = [
                    wid for wid in getattr(state, "worker_wo_ids", [])
                    if wid != getattr(state, "gitops_wo_id", None)
                ]
                if hasattr(self.supervisor, "_role_for_agent") and hasattr(self.supervisor, "_agent_for_wo"):
                    non_gitops_workers = [
                        wid for wid in non_gitops_workers
                        if self.supervisor._role_for_agent(self.supervisor._agent_for_wo(wid, ws)) != "gitops"
                    ]

                all_workers_done = bool(non_gitops_workers and all(wid in getattr(state, "completed_wo_ids", []) for wid in non_gitops_workers))

                if all_workers_done:
                    int_wo = getattr(state, "integration_wo_id", None)
                    if int_wo and int_wo in getattr(state, "completed_wo_ids", []):
                        target_phase = Phase.GITOPS
                    else:
                        target_phase = Phase.INTEGRATION_REVIEW
                else:
                    from .supervisor.models import resolve_next_execution_phase
                    target_phase = resolve_next_execution_phase(state)

        if target_phase == Phase.EXECUTING:
            has_live_op = False
            if hasattr(self, "list_operations"):
                try:
                    for op in self.list_operations(state.session_id):
                        st = str(op.get("status", "")).upper()
                        if st not in _OPERATION_TERMINAL and st not in ("CANCELLED", "CANCEL_REQUESTED"):
                            has_live_op = True
                            break
                except Exception:
                    pass
            if not has_live_op:
                from .supervisor.models import resolve_next_execution_phase
                target_phase = resolve_next_execution_phase(state)

        state.error = None
        state.interrupted_phase = None
        _reset_phase_operation_id(state, target_phase)
        self.supervisor._transition(state, target_phase, authorized_override=True)
        return target_phase

    def _cleanup_orphaned_operations(self, state: Any, session: dict[str, Any]) -> None:
        """Mark orphaned non-terminal operations as CANCELLED and clear phase operation IDs."""
        state.contention_count = 0
        completed_set = set(getattr(state, "completed_wo_ids", []))
        if not hasattr(state, "ignored_operation_ids"):
            state.ignored_operation_ids = []
        for op in session.get("journal", []):
            op_wo = op.get("work_order_id")
            op_id = op.get("operation_id")
            op_status = str(op.get("status", "")).upper()
            if op_id and (op_status in ("FAILED", "BLOCKED", "CANCELLED") or op_wo is None or op_wo not in completed_set):
                if op_status == "COMPLETED":
                    continue
                if op_status not in _OPERATION_TERMINAL:
                    t = self._turn_threads.get(op_id)
                    if t is None or not t.is_alive():
                        op["status"] = "CANCELLED"
                        op.setdefault("transitions", []).append({
                            "status": "CANCELLED",
                            "at": _now(),
                            "reason": "cleaned_up_on_resume",
                        })
                        c_event = self._active.get(op_id)
                        if c_event:
                            c_event.set()
                        if op_id not in state.ignored_operation_ids:
                            state.ignored_operation_ids.append(op_id)

        active_op_id = session.get("active_operation")
        if active_op_id:
            if active_op_id in state.ignored_operation_ids:
                session["active_operation"] = None
            else:
                t = self._turn_threads.get(active_op_id)
                if t is None or not t.is_alive():
                    session["active_operation"] = None
        if not session.get("active_operation"):
            self._prune_stale_contention_queue(session)

        # Only clear phase operation ID if it is dead or ignored, never if actively running
        for attr in (
            "planning_operation_id",
            "authoring_operation_id",
            "integration_operation_id",
            "gitops_operation_id",
            "batch_operation_id",
            "dependency_escalation_op_id",
            "recovery_decision_operation_id",
            "architect_repair_operation_id",
        ):
            phase_op_id = getattr(state, attr, None)
            if phase_op_id:
                if phase_op_id in getattr(state, "ignored_operation_ids", []):
                    setattr(state, attr, None)
                    if attr == "dependency_escalation_op_id":
                        state.dependency_escalation_wo_id = None
                else:
                    t = self._turn_threads.get(phase_op_id)
                    if t is None or not t.is_alive():
                        setattr(state, attr, None)
                        if attr == "dependency_escalation_op_id":
                            state.dependency_escalation_wo_id = None

    def resume_run(self, session_id: str, run_id: str | None = None) -> dict[str, Any]:
        """Resume an active, paused, or failed supervisor run."""
        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                raise KeyError("unknown session")
            ws = Path(session.get("workspace", ""))
            try:
                from cli.init import ensure_workspace_protocol_scaffolding
                ensure_workspace_protocol_scaffolding(ws)
            except Exception:
                pass
            try:
                from .authoring import reconcile_active_work_orders_with_plan
                reconcile_active_work_orders_with_plan(ws)
            except Exception:
                pass
            target_run_id = run_id
            if not target_run_id:
                sup_dir = ws / ".sync" / "runtime" / "supervisor"
                if sup_dir.is_dir():
                    run_files = sorted(sup_dir.glob("run-*.yaml"), key=os.path.getmtime, reverse=True)
                    if run_files:
                        target_run_id = run_files[0].stem
            if not target_run_id:
                raise KeyError("no supervisor run found to resume")

            state = self._active_runs.get(target_run_id)
            if state is None:
                state = self.supervisor.load_run_state(target_run_id, ws)
            if state is None:
                raise KeyError(f"run '{target_run_id}' not found")

            if session.get("state") in {"PAUSED", "WAITING", "CANCELLED", "BLOCKED", "FAILED"}:
                session["state"] = "RUNNING"
                session["updated_at"] = _now()
                self.events.publish("session.resumed", session_id)

            from .supervisor import Phase
            self._save()
            if state.session_id != session_id:
                state.session_id = session_id
                try:
                    self.supervisor.save_run_state(state, ws)
                except Exception:
                    pass
            try:
                if hasattr(self.supervisor, "_reconcile_stranded_review_orders"):
                    self.supervisor._reconcile_stranded_review_orders(ws, state)
            except Exception:
                pass
            # If active work orders exist on disk, populate worker_wo_ids before re-attest
            active_dir = ws / ".sync" / "work-orders" / "ACTIVE"
            completed_dir = ws / ".sync" / "work-orders" / "COMPLETED"
            if active_dir.is_dir():
                for wo_file in sorted(active_dir.glob("*.yaml")):
                    wo_id = wo_file.stem
                    try:
                        wdata = yaml.safe_load(wo_file.read_text(encoding="utf-8")) or {}
                        if str(wdata.get("status") or "").upper() in ("CANCELLED", "SUPERSEDED"):
                            continue
                    except Exception:
                        pass
                    if completed_dir.is_dir() and (completed_dir / wo_file.name).is_file():
                        try:
                            wo_file.unlink()
                        except OSError:
                            pass
                        continue
                    if wo_id in state.completed_wo_ids:
                        state.completed_wo_ids.remove(wo_id)
                    if wo_id not in state.worker_wo_ids:
                        state.worker_wo_ids.append(wo_id)

            registry_conflicts: list[str] = []
            try:
                from validators.kernel.work_order_ops import reconcile_run_state_work_orders
                registry_result = reconcile_run_state_work_orders(ws, state)
                registry_conflicts = list(registry_result.get("conflicts") or [])
            except Exception as exc:
                registry_conflicts = [f"Canonical work-order reconciliation failed: {exc}"]

            if registry_conflicts:
                state.phase = Phase.WAITING_FOR_HUMAN
                state.exit_code = 3
                state.error = "WORK_ORDER_REGISTRY_CONFLICT: " + "; ".join(registry_conflicts)
                session["state"] = "WAITING"
                session["updated_at"] = _now()
            if state.phase == Phase.COMPLETE and state.worker_wo_ids:
                state.phase = Phase.DISPATCHING
                state.exit_code = 0
                state.error = None
            elif state.phase == Phase.COMPLETE and not state.worker_wo_ids:
                state.exit_code = 0
                state.error = None

            target_phase = None
            if registry_conflicts:
                self._cleanup_orphaned_operations(state, session)
            elif state.phase != Phase.COMPLETE:
                target_phase = self._prepare_run_for_resume(
                    state, session, ws, reset_transient_qa=True
                )
            else:
                self._cleanup_orphaned_operations(state, session)

            if hasattr(self.supervisor, "re_attest_run"):
                try:
                    self.supervisor.re_attest_run(
                        state,
                        human_signature="operator",
                        confirmed_budget=state.global_turn_budget or 500,
                        target_phase=target_phase,
                    )
                except Exception:
                    pass
            elif hasattr(self.supervisor, "state_manager") and self.supervisor.state_manager is not None:
                try:
                    self.supervisor.state_manager.register_state(state.run_id, state)
                    self.supervisor.state_manager.re_attest_run(state.run_id, "Human re-attestation by operator")
                except Exception:
                    pass

            self._active_runs[target_run_id] = state
            try:
                self.supervisor.save_run_state(state, ws)
            except Exception:
                pass
            existing_thread = self._run_driver_threads.get(target_run_id)
            if not registry_conflicts and (existing_thread is None or not existing_thread.is_alive()):
                stop_event = Event()
                self._run_stop_events[target_run_id] = stop_event
                driver_thread = Thread(
                    target=self._drive_run,
                    args=(target_run_id, stop_event),
                    name=f"stackmind-supervisor-{target_run_id}",
                    daemon=True,
                )
                self._run_driver_threads[target_run_id] = driver_thread
                driver_thread.start()

            self.events.publish(
                "run.resumed",
                session_id,
                run_id=target_run_id,
                phase=state.phase.value,
            )
            self._save()
            self._operation_event.set()
            return state.to_dict()

    def re_attest_run(
        self,
        session_id: str,
        human_signature: str,
        confirmed_budget: int = 50,
        confirmed_counters: dict[str, Any] | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        """Re-attest and resume a halted supervisor run after daemon restart."""
        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                raise KeyError("unknown session")
            ws = Path(session.get("workspace", ""))
            target_run_id = run_id
            if not target_run_id:
                sup_dir = ws / ".sync" / "runtime" / "supervisor"
                if sup_dir.is_dir():
                    run_files = sorted(sup_dir.glob("run-*.yaml"), key=os.path.getmtime, reverse=True)
                    if run_files:
                        target_run_id = run_files[0].stem
            if not target_run_id:
                raise KeyError("no supervisor run found to re-attest")

            state = self._active_runs.get(target_run_id)
            if state is None:
                state = self.supervisor.load_run_state(target_run_id, ws)
            if state is None:
                raise KeyError(f"run '{target_run_id}' not found")

            self.supervisor.re_attest_run(
                state,
                human_signature=human_signature,
                confirmed_budget=confirmed_budget,
                confirmed_counters=confirmed_counters,
            )
            self._active_runs[target_run_id] = state
            self.events.publish(
                "run.re_attested",
                session_id,
                run_id=target_run_id,
                phase=state.phase.value,
            )
            self._save()
            return state.to_dict()

    def synthesize_bootstrap_planning(
        self,
        workspace: Path | str,
        prompt: str,
        wo_id: str | None = None,
        assigned_agent: str = "claude",
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Synthesize bootstrap planning work order and contract as trusted daemon bookkeeping."""
        return synthesize_bootstrap_planning(
            workspace, prompt, wo_id=wo_id, assigned_agent=assigned_agent
        )

    def begin_operation(
        self,
        session_id: str,
        operation_name: str,
        metadata: dict[str, Any] | None = None,
        *,
        parent_operation_id: str | None = None,
        work_order_id: str | None = None,
        contract_scope: Any = None,
        role: str | None = None,
        agent_id: str | None = None,
    ) -> tuple[Event, str]:
        with self._lock:
            session = self._sessions.get(session_id)
            if not session or session.get("state") not in {"RUNNING", "WAITING"}:
                raise ValueError("session is not running")
            if session.get("state") == "WAITING":
                session["state"] = "RUNNING"
                session["updated_at"] = _now()
                self.events.publish("session.resumed", session_id)

            parent_record = None
            if parent_operation_id is not None:
                for r in session.get("journal", []):
                    if r.get("operation_id") == parent_operation_id:
                        parent_record = r
                        break
                if parent_record is None:
                    raise KeyError(f"parent operation '{parent_operation_id}' not found in session")
                if parent_record.get("status") in _OPERATION_TERMINAL:
                    raise ValueError(
                        f"parent operation '{parent_operation_id}' is terminal ({parent_record.get('status')})"
                    )
                if contract_scope == "inherit":
                    contract_scope = parent_record.get("contract_scope")
                _verify_contract_scope_narrowing(parent_record.get("contract_scope"), contract_scope)
            else:
                active_op_id = session.get("active_operation")
                if active_op_id:
                    is_thread_alive = (
                        active_op_id in self._turn_threads
                        and self._turn_threads[active_op_id].is_alive()
                    )
                    active_rec = None
                    for r in session.get("journal", []):
                        if r.get("operation_id") == active_op_id:
                            active_rec = r
                            break

                    try:
                        grace = float(os.environ.get("STALE_OPERATION_GRACE_SECONDS", "15"))
                    except ValueError:
                        grace = 15.0

                    now_dt = datetime.now(timezone.utc)
                    op_age = 999.0
                    if active_rec:
                        try:
                            started_dt = datetime.fromisoformat(str(active_rec.get("started_at")))
                            if started_dt.tzinfo is None:
                                started_dt = started_dt.replace(tzinfo=timezone.utc)
                            op_age = (now_dt - started_dt).total_seconds()
                        except (TypeError, ValueError, AttributeError):
                            op_age = grace

                    is_terminal = active_rec and active_rec.get("status") in _OPERATION_TERMINAL
                    is_cancel_req = active_rec and active_rec.get("status") == "CANCEL_REQUESTED"
                    is_truly_orphaned = not is_thread_alive and op_age >= grace

                    if active_rec is None or is_terminal or is_cancel_req or is_truly_orphaned:
                        if active_rec and not is_terminal:
                            self.complete_operation(
                                session_id,
                                active_op_id,
                                {"reason": "Orphaned operation cleaned up on new turn"},
                                status="CANCELLED" if is_cancel_req else "FAILED",
                            )
                        session["active_operation"] = None
                        self._prune_stale_contention_queue(session, cleared_op_id=active_op_id)
                    else:
                        slot_owner = active_rec or {}
                        owner_wo = slot_owner.get("work_order_id")
                        queue = session.setdefault("contention_queue", [])
                        req_role = self._canonical_role(
                            role or agent_id or (session.get("agent") if parent_operation_id is None else "backend")
                        )
                        req_agent = str(agent_id or role or req_role).lower().strip()
                        q_key = f"{work_order_id or operation_name}:{req_role}:{req_agent}"
                        existing_pos = next(
                            (idx for idx, entry in enumerate(queue) if entry.get("queue_key") == q_key),
                            None,
                        )
                        if existing_pos is None:
                            queue.append({
                                "queue_key": q_key,
                                "work_order_id": work_order_id,
                                "role": req_role,
                                "agent_id": req_agent,
                                "operation": operation_name,
                                "enqueued_at": _now(),
                                "slot_owner_operation_id": active_op_id,
                            })
                            existing_pos = len(queue) - 1
                        session["contention_state"] = {
                            "slot_owner_operation_id": active_op_id,
                            "slot_owner_wo_id": owner_wo,
                            "queue_length": len(queue),
                        }
                        self._save()
                        from .supervisor import OperationContentionError
                        raise OperationContentionError(
                            f"session already has an active operation (owner={active_op_id}, queue_pos={existing_pos})"
                        )

            if parent_operation_id is None:
                self._prune_stale_contention_queue(session)
            queue = session.setdefault("contention_queue", [])
            req_role = self._canonical_role(
                role or agent_id or (session.get("agent") if parent_operation_id is None else "backend")
            )
            req_agent = str(agent_id or role or req_role).lower().strip()
            q_key = f"{work_order_id or operation_name}:{req_role}:{req_agent}"
            if parent_operation_id is None and queue:
                queued_keys = {entry.get("queue_key") for entry in queue if isinstance(entry, dict)}
                head = queue[0] if isinstance(queue[0], dict) else None
                if head and head.get("queue_key") == q_key:
                    queue.pop(0)
                elif q_key in queued_keys and head:
                    pos = next(
                        (idx for idx, entry in enumerate(queue) if entry.get("queue_key") == q_key),
                        0,
                    )
                    from .supervisor import OperationContentionError
                    raise OperationContentionError(
                        f"session contention FIFO wait (head={head.get('queue_key')}, queue_pos={pos})"
                    )

            operation_id = str(uuid4())
            cancel = Event()
            now = _now()
            effective_role = self._canonical_role(
                role or agent_id or (session.get("agent") if parent_operation_id is None else "backend")
            )
            effective_agent_id = agent_id or role or effective_role
            canonical_for_rec = self._canonical_role(effective_role)
            role_cfg_for_rec = self._roles.get(canonical_for_rec, {})
            b_id_for_rec = (metadata or {}).get("backend") or (metadata or {}).get("provider") or role_cfg_for_rec.get("backend") or session.get("provider")
            m_id_for_rec = (metadata or {}).get("model") or role_cfg_for_rec.get("model") or session.get("model")
            meta_dict = dict(metadata or {})
            prompt_str = str(meta_dict.get("prompt") or "")
            handoff_run_id = meta_dict.get("run_id")
            if not handoff_run_id:
                for run_id_cand, r_state in self._active_runs.items():
                    if getattr(r_state, "session_id", None) == session_id:
                        handoff_run_id = run_id_cand
                        break
            contract_rev = meta_dict.get("contract_revision")
            expected_art = meta_dict.get("expected_artifact")
            handoff_envelope = {
                "operation_id": operation_id,
                "run_id": handoff_run_id,
                "work_order_id": work_order_id,
                "agent_id": effective_agent_id,
                "role": effective_role,
                "contract_revision": contract_rev,
                "expected_artifact": expected_art,
                "budget_reservation": meta_dict.get("budget_reservation"),
                "progress_timestamp": now,
                "evidence": dict(meta_dict.get("evidence") or {}) if isinstance(meta_dict.get("evidence"), dict) else {},
                "queued_user_prompt_id": meta_dict.get("queued_user_prompt_id") or meta_dict.get("idempotency_key"),
                "user_queue_position": meta_dict.get("user_queue_position"),
            }
            handoff_envelope["input_hash"] = meta_dict.get("input_hash") or hashlib.sha256(
                json.dumps(
                    {
                        "prompt": prompt_str,
                        "work_order_id": work_order_id,
                        "role": effective_role,
                        "agent_id": effective_agent_id,
                        "contract_revision": contract_rev,
                        "expected_artifact": expected_art,
                    },
                    sort_keys=True,
                ).encode("utf-8")
            ).hexdigest()
            record = {
                "operation_id": operation_id,
                "parent_operation_id": parent_operation_id,
                "children": [],
                "child_results": {},
                "operation": operation_name,
                "metadata": meta_dict,
                "work_order_id": work_order_id,
                "contract_scope": contract_scope,
                "role": effective_role,
                "agent_id": effective_agent_id,
                "backend": b_id_for_rec,
                "backend_id": b_id_for_rec,
                "model": m_id_for_rec,
                "handoff_envelope": handoff_envelope,
                "status": "RUNNING",
                "started_at": now,
                "transitions": [
                    {"status": "REQUESTED", "at": now},
                    {"status": "AUTHORIZED", "at": now},
                    {"status": "RUNNING", "at": now},
                ],
            }
            if parent_record is not None:
                parent_record.setdefault("children", []).append(operation_id)
            else:
                session["active_operation"] = operation_id

            if work_order_id:
                try:
                    ws_dir = Path(session.get("workspace", "."))
                    c_path = ws_dir / ".sync" / "contracts" / f"{work_order_id}.yaml"
                    if c_path.exists():
                        loaded_contract = yaml.safe_load(c_path.read_text(encoding="utf-8"))
                        if isinstance(loaded_contract, dict):
                            session["contract"] = loaded_contract
                            self.events.publish("contract.loaded", session_id, contract=loaded_contract)
                            if not contract_rev:
                                raw_contract_txt = c_path.read_text(encoding="utf-8")
                                rev_val = loaded_contract.get("revision") or loaded_contract.get("contract_revision")
                                handoff_envelope["contract_revision"] = (
                                    str(rev_val)
                                    if rev_val is not None
                                    else hashlib.sha256(raw_contract_txt.encode("utf-8")).hexdigest()[:16]
                                )
                            if not role and not agent_id:
                                c_agent = loaded_contract.get("agent_id")
                                c_role = loaded_contract.get("identity", {}).get("role")
                                if c_agent:
                                    effective_agent_id = str(c_agent).lower().strip()
                                    effective_role = self._canonical_role(c_role or effective_agent_id)
                                    record["role"] = effective_role
                                    record["agent_id"] = effective_agent_id
                                    handoff_envelope["role"] = effective_role
                                    handoff_envelope["agent_id"] = effective_agent_id
                    if not expected_art or (not role and not agent_id and effective_agent_id in {session.get("agent"), "claude", "architecture"}):
                        for sub in ("ACTIVE", "BLOCKED", "COMPLETED"):
                            wo_file = ws_dir / ".sync" / "work-orders" / sub / f"{work_order_id}.yaml"
                            if wo_file.exists():
                                wo_data = yaml.safe_load(wo_file.read_text(encoding="utf-8"))
                                if isinstance(wo_data, dict):
                                    if not handoff_envelope.get("expected_artifact"):
                                        deliv = wo_data.get("deliverable")
                                        d_path = deliv.get("path") if isinstance(deliv, dict) else deliv
                                        if d_path:
                                            handoff_envelope["expected_artifact"] = str(d_path)
                                    if not role and not agent_id:
                                        assigned = wo_data.get("assigned_agents", [])
                                        if isinstance(assigned, list) and assigned:
                                            effective_agent_id = str(assigned[0]).lower().strip()
                                            effective_role = self._canonical_role(effective_agent_id)
                                            record["role"] = effective_role
                                            record["agent_id"] = effective_agent_id
                                            handoff_envelope["role"] = effective_role
                                            handoff_envelope["agent_id"] = effective_agent_id
                                    break
                except Exception:
                    pass

            self._active[operation_id] = cancel
            session["journal"].append(record)
            payload = {
                "operation_id": operation_id,
                "operation": operation_name,
                "parent_operation_id": parent_operation_id,
                "metadata": metadata or {},
                "work_order_id": work_order_id,
                "contract_scope": contract_scope,
                "role": effective_role,
                "agent_id": effective_agent_id,
                "handoff_envelope": handoff_envelope,
            }
            self.events.publish("operation.requested", session_id, **payload)
            self.events.publish("operation.authorized", session_id, operation_id=operation_id)
            self.events.publish("operation.started", session_id, operation_id=operation_id)
            if parent_operation_id is not None:
                canonical = self._canonical_role(effective_role)
                role_cfg = self._roles.get(canonical, {})
                role_backend = role_cfg.get("backend")
                role_model = role_cfg.get("model")
                sess_prov = session.get("provider")
                if sess_prov and str(sess_prov).lower() == "daemon":
                    sess_prov = None
                backend = (
                    (metadata or {}).get("backend")
                    or (metadata or {}).get("provider")
                    or (role_backend if role_backend and str(role_backend).lower() != "daemon" else None)
                    or sess_prov
                    or "ollama"
                )
                model = (metadata or {}).get("model") or role_model or session.get("model")
                self.events.publish(
                    "event.agentSpawned",
                    session_id,
                    agent_id=effective_agent_id,
                    role=effective_role,
                    operation_id=operation_id,
                    parent_operation_id=parent_operation_id,
                    work_order_id=work_order_id,
                    backend=backend,
                    model=model,
                )
            self._save()
            return cancel, operation_id

    def get_slot_owner_operation(self, session_id: str) -> dict[str, Any] | None:
        """Return the operation currently holding the exclusive session slot, if any."""
        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                return None
            active_id = session.get("active_operation")
            if not active_id:
                return None
            for rec in reversed(session.get("journal", [])):
                if rec.get("operation_id") == active_id:
                    return dict(rec)
            return {"operation_id": active_id}

    def _prune_stale_contention_queue(
        self,
        session: dict[str, Any],
        *,
        cleared_op_id: str | None = None,
        clear_all: bool = False,
    ) -> int:
        """Drop stale contention_queue entries whose slot owner is no longer active."""
        queue = session.get("contention_queue")
        if not isinstance(queue, list) or not queue:
            if not session.get("active_operation"):
                session.pop("contention_state", None)
            return 0
        if clear_all:
            removed = len(queue)
            session["contention_queue"] = []
            session.pop("contention_state", None)
            return removed

        active_op_id = session.get("active_operation")
        terminal_ops = {
            r.get("operation_id")
            for r in session.get("journal", [])
            if isinstance(r, dict) and r.get("status") in _OPERATION_TERMINAL
        }
        kept = [
            entry
            for entry in queue
            if isinstance(entry, dict)
            and (owner_id := entry.get("slot_owner_operation_id"))
            and owner_id != cleared_op_id
            and owner_id not in terminal_ops
            and owner_id == active_op_id
        ]
        removed = len(queue) - len(kept)
        if removed:
            session["contention_queue"] = kept
            if not kept:
                session.pop("contention_state", None)
        elif not active_op_id and not kept:
            session.pop("contention_state", None)
        return removed

    def get_contention_queue(self, session_id: str) -> list[dict[str, Any]]:
        """Return a snapshot of queued contenders waiting on the session slot in FIFO order."""
        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                return []
            return [dict(item) for item in (session.get("contention_queue") or [])]

    def update_operation_handoff(self, operation_id: str, **updates: Any) -> bool:
        """Update bounded handoff envelope metadata on an existing operation record."""
        with self._lock:
            try:
                _, rec = self._operation(operation_id)
            except KeyError:
                return False
            env = rec.setdefault("handoff_envelope", {"operation_id": operation_id})
            for k, v in updates.items():
                if v is not None:
                    env[k] = v
            env["progress_timestamp"] = _now()
            self._save()
            return True

    def _operation(self, operation_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        for session in self._sessions.values():
            for record in session["journal"]:
                if record.get("operation_id") == operation_id:
                    return session, record
        raise KeyError("unknown operation")

    def get_operation(self, operation_id: str) -> dict[str, Any] | None:
        with self._lock:
            try:
                _, record = self._operation(operation_id)
                return dict(record)
            except KeyError:
                return None

    def list_children(self, operation_id: str) -> list[dict[str, Any]]:
        with self._lock:
            try:
                _, record = self._operation(operation_id)
            except KeyError:
                return []
            children_ids = record.get("children", [])
            children = []
            for child_id in children_ids:
                child = self.get_operation(child_id)
                if child is not None:
                    children.append(child)
            return children

    def list_operations(self, session_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            sessions = (
                [self._sessions[session_id]] if session_id is not None else self._sessions.values()
            )
            return [
                dict(record)
                for session in sessions
                for record in session["journal"]
                if "operation_id" in record
            ]

    @staticmethod
    def _transition(record: dict[str, Any], status: str) -> None:
        if status not in _OPERATION_STATES:
            raise ValueError("invalid operation status")
        record["status"] = status
        record.setdefault("transitions", []).append({"status": status, "at": _now()})

    def cancel_operation(self, operation_id: str, cascade: bool = True) -> dict[str, Any]:
        """Request cooperative cancellation without changing the session lifecycle."""
        with self._lock:
            session, record = self._operation(operation_id)
            is_thread_alive = (
                operation_id in self._turn_threads
                and self._turn_threads[operation_id].is_alive()
            )
            already_cancel_requested = record["status"] == "CANCEL_REQUESTED"
            if record["status"] not in _OPERATION_TERMINAL:
                if not is_thread_alive or already_cancel_requested:
                    return self.complete_operation(
                        session["session_id"], operation_id, status="CANCELLED"
                    )
                self._transition(record, "CANCEL_REQUESTED")
                cancel = self._active.get(operation_id)
                if cancel:
                    cancel.set()
                self.events.publish(
                    "operation.cancel_requested",
                    session["session_id"],
                    operation_id=operation_id,
                    cascade=cascade,
                )
            if cascade:
                for child_id in list(record.get("children", [])):
                    try:
                        self.cancel_operation(child_id, cascade=True)
                    except KeyError:
                        pass
            self._save()
            return dict(record)

    def complete_operation(
        self,
        session_id: str | None = None,
        operation_id: str | None = None,
        result: Any = None,
        status: str = "COMPLETED",
    ) -> dict[str, Any]:
        with self._lock:
            if operation_id is None:
                target_op_id = session_id
                target_session_id = None
            else:
                target_op_id = operation_id
                target_session_id = session_id

            if not target_op_id:
                raise KeyError("operation_id is required")

            found_session, record = self._operation(target_op_id)
            if target_session_id is not None and found_session["session_id"] != target_session_id:
                raise KeyError("unknown operation in session")
            session = found_session

            if record["status"] in _OPERATION_TERMINAL:
                return dict(record)
            cancel = self._active.get(target_op_id)
            final_status = (
                "CANCELLED"
                if record["status"] == "CANCEL_REQUESTED" or (cancel is not None and cancel.is_set())
                else status
            )
            if final_status not in _OPERATION_TERMINAL:
                raise ValueError("operation completion status must be terminal")

            if final_status == "COMPLETED":
                children_ids = record.get("children", [])
                for child_id in children_ids:
                    _, child_record = self._operation(child_id)
                    if child_record.get("status") not in _OPERATION_TERMINAL:
                        raise ValueError(
                            f"cannot complete operation '{target_op_id}': child operation '{child_id}' is active ({child_record.get('status')})"
                        )
                    if child_record.get("status") == "FAILED":
                        raise ValueError(
                            f"cannot complete operation '{target_op_id}' as COMPLETED: child operation '{child_id}' failed"
                        )

            self._transition(record, final_status)
            record.update(completed_at=_now(), result=result)

            # Record operation span in WorkOrderTracer (Item C.6)
            if record.get("work_order_id") or record.get("work_order"):
                try:
                    from validators.kernel.tracing import record_operation_span
                    ws_path = Path(session.get("workspace", "."))
                    record_operation_span(ws_path, session, record)
                except Exception:
                    pass

            if final_status == "CANCELLED":
                ws_path = Path(session.get("workspace", "."))
                wo_id = record.get("work_order_id") or record.get("work_order")
                is_internal_cleanup = any(
                    kw in str((result or {}).get("reason") or "").lower()
                    for kw in ("contention", "cleared by supervisor", "cleared by orchestrator", "turn reset", "operation cleared", "invalidated_on_resume")
                ) if isinstance(result, Mapping) else False
                if not is_internal_cleanup:
                    try:
                        from validators.kernel.work_order_ops import cleanup_cancelled_operation
                        cleanup_cancelled_operation(
                            ws_path,
                            operation_id=target_op_id,
                            work_order_id=wo_id,
                            reason=str((result or {}).get("reason") or "Cancelled by operator") if isinstance(result, Mapping) else "Cancelled by operator",
                            actor=record.get("role") or session.get("role") or "operator",
                            session_id=session.get("session_id"),
                        )
                    except Exception:
                        pass
            elif final_status == "BLOCKED" and isinstance(result, Mapping) and (
                result.get("wo_status") == "BLOCKED_TIMEOUT"
                or "blocked_timeout" in str(result.get("reason") or "").lower()
            ):
                ws_path = Path(session.get("workspace", "."))
                wo_id = record.get("work_order_id") or record.get("work_order")
                if wo_id:
                    try:
                        from validators.kernel.work_order_ops import block_work_order_timeout
                        block_work_order_timeout(
                            ws_path,
                            str(wo_id),
                            reason=str(result.get("reason") or "Turn timed out"),
                            actor=str(record.get("role") or session.get("role") or "supervisor"),
                            session_id=session.get("session_id"),
                            op_id=target_op_id,
                        )
                    except Exception:
                        pass
            if final_status in ("FAILED", "BLOCKED") and not record.get("error"):
                if isinstance(result, Mapping):
                    raw_e = result.get("error") or result.get("reason") or result.get("message")
                    if isinstance(raw_e, Mapping):
                        raw_e = raw_e.get("message") or raw_e.get("error") or raw_e.get("reason")
                    if raw_e:
                        record["error"] = str(raw_e)
            parent_id = record.get("parent_operation_id")
            if parent_id:
                try:
                    _, parent_record = self._operation(parent_id)
                    parent_record.setdefault("child_results", {})[target_op_id] = {
                        "operation_id": target_op_id,
                        "agent_id": record.get("agent_id"),
                        "role": record.get("role"),
                        "work_order_id": record.get("work_order_id"),
                        "status": final_status,
                        "result": result,
                        "completed_at": record.get("completed_at"),
                    }
                    # S6 Concurrency: auto-reconcile parallel_dispatch container operations
                    # when all its registered children have reached terminal state.
                    if (
                        parent_record.get("operation") == "parallel_dispatch"
                        and parent_record.get("status") not in _OPERATION_TERMINAL
                    ):
                        children_ids = parent_record.get("children", [])
                        if children_ids:
                            all_term = True
                            any_fail = False
                            for cid in children_ids:
                                try:
                                    _, crec = self._operation(cid)
                                    if crec.get("status") not in _OPERATION_TERMINAL:
                                        all_term = False
                                        break
                                    if crec.get("status") == "FAILED":
                                        any_fail = True
                                except KeyError:
                                    pass
                            if all_term:
                                parent_status = "FAILED" if any_fail else "COMPLETED"
                                self._transition(parent_record, parent_status)
                                parent_record.update(
                                    completed_at=_now(),
                                    result={
                                        "status": parent_status.lower(),
                                        "child_results": parent_record.get("child_results", {}),
                                        "aggregated_results": list(parent_record.get("child_results", {}).values()),
                                    },
                                )
                                self._active.pop(parent_id, None)
                                if session.get("active_operation") == parent_id:
                                    session["active_operation"] = None
                                    session.pop("contention_state", None)
                                self._prune_stale_contention_queue(session, cleared_op_id=parent_id)
                                parent_event = "operation.failed" if parent_status == "FAILED" else "operation.completed"
                                self.events.publish(
                                    parent_event,
                                    session["session_id"],
                                    operation_id=parent_id,
                                    status=parent_status,
                                    result=parent_record["result"],
                                )
                except KeyError:
                    pass
            if record.get("child_results"):
                if isinstance(record.get("result"), dict):
                    record["result"].setdefault("child_results", record["child_results"])
                    record["result"].setdefault(
                        "aggregated_results", list(record["child_results"].values())
                    )
                elif record.get("result") is None:
                    record["result"] = {
                        "child_results": record["child_results"],
                        "aggregated_results": list(record["child_results"].values()),
                    }
            self._active.pop(target_op_id, None)
            if session.get("active_operation") == target_op_id:
                session["active_operation"] = None
                session.pop("contention_state", None)
            self._prune_stale_contention_queue(session, cleared_op_id=target_op_id)
            if isinstance(record.get("handoff_envelope"), dict):
                record["handoff_envelope"]["progress_timestamp"] = _now()
                if isinstance(record.get("result"), dict):
                    record["handoff_envelope"]["evidence"] = {
                        k: record["result"].get(k)
                        for k in ("status", "test_command", "test_exit_code", "summary", "modified_files")
                        if record["result"].get(k) is not None
                    }
            event = (
                "operation.cancelled" if final_status == "CANCELLED"
                else "operation.failed" if final_status == "FAILED"
                else "operation.blocked" if final_status == "BLOCKED"
                else "operation.completed"
            )
            op_role = record.get("role") or session.get("role")
            op_agent = record.get("agent_id") or session.get("agent_id")
            op_wo = record.get("work_order_id") or session.get("work_order_id")
            op_name = record.get("operation") or "operation"
            op_err = record.get("error")
            self.events.publish(
                event,
                session["session_id"],
                operation_id=target_op_id,
                status=final_status,
                role=op_role,
                agent_id=op_agent,
                work_order_id=op_wo,
                operation=op_name,
                error=op_err,
                result=record.get("result"),
            )
            self._save()
            self._operation_event.set()
            return dict(record)

    def force_clear_active_operation(
        self,
        session_id: str,
        status: str = "CANCELLED",
        reason: str = "Operation cleared by supervisor",
    ) -> dict[str, Any] | None:
        """Forcibly cancel and clean up any in-flight active operation on a session.

        Guarantees that session['active_operation'] is cleared, the operation
        record is marked terminal, and any background cancellation token is set.
        """
        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                return None
            active_op_id = session.get("active_operation")
            if not active_op_id:
                if self._prune_stale_contention_queue(session, clear_all=True):
                    self._save()
                return None
            cancel = self._active.pop(active_op_id, None)
            if cancel:
                cancel.set()
            active_rec = None
            for r in session.get("journal", []):
                if r.get("operation_id") == active_op_id:
                    active_rec = r
                    break
            if active_rec and active_rec.get("status") not in _OPERATION_TERMINAL:
                self.complete_operation(
                    session_id,
                    active_op_id,
                    {"reason": reason},
                    status=status,
                )
            session["active_operation"] = None
            self._prune_stale_contention_queue(session, clear_all=True)
            self._save()
            return active_rec

    def cancel_session(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                raise KeyError("unknown session")
            operation_id = session.get("active_operation")
            if operation_id:
                self.cancel_operation(operation_id)
                try:
                    _, record = self._operation(operation_id)
                    if record.get("status") not in _OPERATION_TERMINAL:
                        self.complete_operation(session_id, operation_id, {"reason": "Session cancelled"}, status="CANCELLED")
                        session["active_operation"] = None
                except KeyError:
                    session["active_operation"] = None
                self._prune_stale_contention_queue(session, clear_all=True)
                self._save()
                return self._view(session)
            return self._set_state(session_id, "CANCELLED", "session.cancelled")

    def start_turn(self, session_id: str, prompt: str, **params: Any) -> dict[str, Any]:
        """Start a governed turn in a background runner without holding the manager lock."""
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("prompt is required")
        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                raise KeyError("unknown session")
            idem_key = params.get("idempotency_key")
            if isinstance(idem_key, str) and idem_key.strip():
                for rec in reversed(session.get("journal", [])):
                    if not isinstance(rec, dict) or not rec.get("operation_id"):
                        continue
                    meta = rec.get("metadata") if isinstance(rec.get("metadata"), dict) else {}
                    if meta.get("idempotency_key") == idem_key and str(rec.get("status") or "").upper() not in ("CANCELLED", "CANCELED"):
                        replay = dict(rec)
                        replay["_idempotent_replay"] = True
                        return replay
            wo_id = params.get("work_order_id")
            if wo_id and not params.get("role") and not params.get("agent_id"):
                ws_path = Path(session.get("workspace", "."))
                c_path = ws_path / ".sync" / "contracts" / f"{wo_id}.yaml"
                resolved_agent = None
                resolved_role = None
                if c_path.exists():
                    try:
                        c_data = yaml.safe_load(c_path.read_text(encoding="utf-8"))
                        if isinstance(c_data, dict):
                            resolved_agent = c_data.get("agent_id")
                            resolved_role = c_data.get("identity", {}).get("role")
                    except Exception:
                        pass
                if not resolved_agent:
                    for sub in ("ACTIVE", "BLOCKED", "COMPLETED"):
                        wo_file = ws_path / ".sync" / "work-orders" / sub / f"{wo_id}.yaml"
                        if wo_file.exists():
                            try:
                                wo_data = yaml.safe_load(wo_file.read_text(encoding="utf-8"))
                                if isinstance(wo_data, dict):
                                    assigned = wo_data.get("assigned_agents", [])
                                    if isinstance(assigned, list) and assigned:
                                        resolved_agent = str(assigned[0]).lower().strip()
                                        break
                            except Exception:
                                pass
                if resolved_agent:
                    params["agent_id"] = str(resolved_agent).lower().strip()
                    params["role"] = str(resolved_role).lower().strip() if resolved_role else self._canonical_role(resolved_agent)

            role_param = str(params.get("role") or params.get("agent_id") or session.get("agent") or "").lower().strip()
            if self._canonical_role(role_param) == "gitops" and params.get("work_order_id"):
                ws_path = Path(session["workspace"])
                if (ws_path / ".sync" / "work-orders").is_dir():
                    from validators.harness.d024_gate import D024Gate, D024ViolationError
                    d024_decision = D024Gate().evaluate_work_order(ws_path, str(params["work_order_id"]))
                    if not d024_decision.passed:
                        raise D024ViolationError(f"D024 QA Gate Blocked: {d024_decision.reason}")

            is_goal = bool(params.get("is_goal"))
            created_run_id = None
            if is_goal:
                if "role" not in params:
                    params["role"] = "architecture"
                if "agent_id" not in params:
                    params["agent_id"] = "claude"
                role_param = str(params["role"]).lower().strip()
                canonical_role = self._canonical_role(role_param)
                effective_agent = _ROLE_TO_PRIMARY_AGENT.get(
                    str(params.get("agent_id") or canonical_role).lower().strip(),
                    "claude",
                )
                ws_path = Path(session["workspace"])
                wo_rec, _ = synthesize_bootstrap_planning(
                    ws_path,
                    prompt,
                    wo_id=str(params.get("work_order_id")) if params.get("work_order_id") else None,
                    assigned_agent=effective_agent,
                )
                params["work_order_id"] = wo_rec["id"]

                existing_run_id = params.get("run_id")
                if not existing_run_id:
                    # S1 Wiring: register run with supervisor and launch background driver
                    created_run_id = f"run-{uuid4().hex[:8]}"
                    from .supervisor import Phase
                    # An operator-dispatched goal is the explicit bootstrap-mode
                    # approval: deterministic child-WO synthesis stays available
                    # for this run but is never triggered by an authoring failure.
                    run_state = self.supervisor.start_run(
                        created_run_id,
                        prompt,
                        ws_path,
                        session_id,
                        bootstrap_mode=bool(params.get("bootstrap_mode", True)),
                    )
                    run_state.planning_wo_id = wo_rec["id"]
                    self._active_runs[created_run_id] = run_state
                    stop_event = Event()
                    self._run_stop_events[created_run_id] = stop_event
                    params["run_id"] = created_run_id
                else:
                    params["run_id"] = existing_run_id
            elif "run_id" not in params:
                for r_id_cand, r_state in self._active_runs.items():
                    if getattr(r_state, "session_id", None) == session_id:
                        params["run_id"] = r_id_cand
                        break

            cancel_event, operation_id = self.begin_operation(
                session_id,
                "turn",
                {"prompt": prompt, **params},
                parent_operation_id=params.get("parent_operation_id"),
                work_order_id=params.get("work_order_id"),
                contract_scope=params.get("contract_scope"),
                role=params.get("role"),
                agent_id=params.get("agent_id"),
            )
            if created_run_id and created_run_id in self._active_runs:
                r_state = self._active_runs[created_run_id]
                r_state.planning_operation_id = operation_id
                r_state.phase = Phase.PLANNING
                driver_thread = Thread(
                    target=self._drive_run,
                    args=(created_run_id, self._run_stop_events[created_run_id]),
                    name=f"stackmind-supervisor-{created_run_id}",
                    daemon=True,
                )
                self._run_driver_threads[created_run_id] = driver_thread
                driver_thread.start()

            canonical_role = self._canonical_role(role_param or "architecture")
            agent_id_param = str(params.get("agent_id") or params.get("role") or canonical_role)
            self.events.publish(
                "turn.started",
                session_id,
                operation_id=operation_id,
                prompt=prompt,
                role=canonical_role,
                agent_id=agent_id_param,
                work_order_id=params.get("work_order_id"),
                run_id=created_run_id,
                attempt=params.get("attempt"),
                max_attempts=params.get("max_attempts"),
                retry=params.get("retry"),
                max_retries=params.get("max_retries"),
            )
            thread = Thread(
                target=self._run_turn,
                args=(session_id, operation_id, cancel_event, prompt),
                name=f"stackmind-turn-{operation_id}",
                daemon=True,
            )
            self._turn_threads[operation_id] = thread
            self._save()
        thread.start()
        turn_op = self.get_operation(operation_id)
        if created_run_id:
            turn_op["run_id"] = created_run_id
        return turn_op

    def execute_work_order(
        self, session_id: str, work_order_id: str, prompt: str | None = None, **params: Any
    ) -> dict[str, Any]:
        """Start a turn to execute an assigned work order via the AgentRunner harness."""
        p = prompt or f"Execute work order {work_order_id}"
        return self.start_turn(session_id, p, work_order_id=work_order_id, **params)

    def _reconcile_stopped_operations(self, session_id: str) -> bool:
        """Fail non-terminal turn operations whose worker thread is gone.

        The supervisor only waits on operations something is executing. A
        thread that died without recording a terminal status (unhandled
        ``BaseException``, killed thread, lost worker) would otherwise leave the
        run waiting forever, so the operation is failed with a specific reason
        and the run can progress to a terminal or recoverable state.
        """
        try:
            grace = float(os.environ.get("STALE_OPERATION_GRACE_SECONDS", "15"))
        except ValueError:
            grace = 15.0
        now = datetime.now(timezone.utc)
        stale: list[tuple[str, str]] = []
        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                return False
            for record in session.get("journal", []):
                if record.get("operation") != "turn":
                    continue
                if record.get("status") in _OPERATION_TERMINAL:
                    continue
                op_id = record.get("operation_id")
                if not op_id:
                    continue
                thread = self._turn_threads.get(op_id)
                if thread is not None and thread.is_alive():
                    continue
                try:
                    started = datetime.fromisoformat(str(record.get("started_at")))
                    age = (now - started).total_seconds()
                except (TypeError, ValueError):
                    age = grace
                # A turn registered but not yet started is still owned by a
                # live caller; only fail it once the grace period has passed.
                if age < grace:
                    continue
                stale.append((op_id, str(record.get("status") or "RUNNING")))

        for op_id, status in stale:
            reason = (
                f"Operation thread exited without a terminal state (status {status}); "
                "the provider turn produced no completion, error, timeout or cancellation"
            )
            try:
                self.complete_operation(
                    session_id,
                    op_id,
                    {"reason": reason, "error": reason, "status": "failed"},
                    status="FAILED",
                )
            except (KeyError, ValueError):
                continue
        return bool(stale)

    def _drive_run(
        self,
        run_id: str,
        stop_event: Event,
        max_wait_seconds: float | None = None,
    ) -> None:
        """Background driver loop continuously advancing the supervisor run until completion."""
        import time
        from .supervisor import AdvanceResult, Phase

        if max_wait_seconds is None:
            max_wait_seconds = float(os.environ.get("SUPERVISOR_OPERATION_TIMEOUT", 3600.0))

        state = self._active_runs.get(run_id)
        if not state:
            return
        ws = Path(state.workspace)
        waiting_operation_started_at: float | None = None

        try:
            while not stop_event.is_set() and state.phase not in (Phase.COMPLETE, Phase.FAILED):
                prev_phase = state.phase
                try:
                    result = self.supervisor.advance(state)
                except Exception as exc:
                    state.error = f"Supervisor advance exception: {exc}"
                    self.supervisor._transition(state, Phase.FAILED)
                    result = AdvanceResult.FAILED

                if state.phase != prev_phase:
                    waiting_operation_started_at = None
                    self.events.publish(
                        "run.phase",
                        state.session_id,
                        run_id=run_id,
                        phase=state.phase.value,
                        goal=state.product_goal,
                        error=state.error,
                    )
                    try:
                        self.supervisor.save_run_state(state, ws)
                    except Exception:
                        pass

                if result == AdvanceResult.WAITING_FOR_OPERATION:
                    # Never wait on an operation that nothing is executing. A
                    # worker thread that exited without recording a terminal
                    # status would otherwise hold the run open indefinitely.
                    if self._reconcile_stopped_operations(state.session_id):
                        continue

                    has_alive_threads = False
                    with self._lock:
                        has_alive_threads = any(t.is_alive() for t in self._turn_threads.values())

                    if has_alive_threads:
                        # As long as worker threads are actively executing, supervisor stays alive
                        # and never times out (vital for slow local quantized models).
                        waiting_operation_started_at = None
                        self._operation_event.wait(timeout=0.5)
                        self._operation_event.clear()
                        continue

                    # If timeout is disabled (max_wait_seconds <= 0), wait indefinitely for event
                    if max_wait_seconds <= 0:
                        self._operation_event.wait(timeout=0.5)
                        self._operation_event.clear()
                        continue

                    # No threads are alive; track whether an orphaned/stuck operation has timed out
                    now_mono = time.monotonic()
                    if waiting_operation_started_at is None:
                        waiting_operation_started_at = now_mono
                    elif now_mono - waiting_operation_started_at > max_wait_seconds:
                        state.error = (
                            f"Timed out waiting for operations in phase {state.phase.value} "
                            f"after {max_wait_seconds:.0f}s"
                        )
                        self.supervisor._transition(state, Phase.BLOCKED)
                        result = AdvanceResult.BLOCKED
                        try:
                            self.supervisor.save_run_state(state, ws)
                        except Exception:
                            pass
                        self.events.publish(
                            "run.blocked",
                            state.session_id,
                            run_id=run_id,
                            phase=state.phase.value,
                            error=state.error,
                        )
                        break

                    self._operation_event.wait(timeout=0.2)
                    self._operation_event.clear()
                    continue
                if (result in (AdvanceResult.BLOCKED, AdvanceResult.WAITING_FOR_HUMAN) or state.phase in (Phase.BLOCKED, Phase.WAITING_FOR_HUMAN)):
                    from .supervisor.models import SupervisorOutcome, classify_supervisor_outcome

                    outcome = classify_supervisor_outcome(state, result)
                    state.last_outcome = outcome.value
                    current_fp = self._compute_resume_fingerprint(state, ws)
                    prev_fp = getattr(state, "last_auto_resume_fingerprint", None)
                    auto_resumes = getattr(state, "auto_resumes_used", 0)
                    max_auto_resumes = int(os.environ.get("STACKMIND_MAX_AUTO_RESUMES", 20))
                    unchanged_resumes = getattr(state, "unchanged_transient_resumes", 0)
                    max_transient_unchanged = int(os.environ.get("STACKMIND_MAX_TRANSIENT_AUTO_RESUMES", 2))

                    # Never auto-resume WAITING_FOR_HUMAN, AWAITING_APPROVAL, BUDGET_EXHAUSTED, or TERMINAL.
                    # Only bounded RETRY_TRANSIENT (provider/daemon) or verified-progress REPAIR_REQUIRED
                    # may auto-resume autonomously.
                    can_resume = False
                    if (
                        not stop_event.is_set()
                        and state.phase not in (Phase.WAITING_FOR_HUMAN, Phase.AWAITING_APPROVAL, Phase.COMPLETE, Phase.FAILED)
                        and not getattr(state, "budget_exhausted", False)
                        and getattr(state, "global_turn_budget", 1) > 0
                        and auto_resumes < max_auto_resumes
                    ):
                        if outcome == SupervisorOutcome.RETRY_TRANSIENT:
                            can_resume = (current_fp != prev_fp) or (unchanged_resumes < max_transient_unchanged)
                        elif outcome == SupervisorOutcome.REPAIR_REQUIRED and getattr(state, "verified_recovery_progress", False):
                            can_resume = True

                    if can_resume:
                        state.auto_resumes_used = auto_resumes + 1
                        state.unchanged_transient_resumes = (unchanged_resumes + 1) if current_fp == prev_fp else 0
                        if outcome == SupervisorOutcome.REPAIR_REQUIRED:
                            state.verified_recovery_progress = False
                        state.last_auto_resume_fingerprint = current_fp
                        prev_err = state.error or state.phase.value
                        base_backoff = min(1.0 * (2 ** auto_resumes), 30.0)
                        backoff = base_backoff + random.uniform(0.0, min(1.0, base_backoff * 0.25))
                        time.sleep(backoff)

                        # Autonomous self-healing actions on workspace
                        try:
                            from validators.kernel.work_order_ops import heal_work_order_graph
                            heal_work_order_graph(ws)
                        except Exception:
                            pass
                        try:
                            from cli.init import ensure_canonical_tree, ensure_workspace_protocol_scaffolding
                            ensure_workspace_protocol_scaffolding(ws)
                            ensure_canonical_tree(ws)
                        except Exception:
                            pass
                        try:
                            from .authoring import reconcile_active_work_orders_with_plan
                            reconcile_active_work_orders_with_plan(ws)
                        except Exception:
                            pass

                        state.contention_count = 0
                        state.exit_code = 0

                        session = self._sessions.get(state.session_id) or {}
                        if session.get("state") in {"PAUSED", "WAITING", "CANCELLED", "BLOCKED", "FAILED"}:
                            session["state"] = "RUNNING"
                            session["updated_at"] = _now()

                        target_phase = self._prepare_run_for_resume(
                            state, session, ws, preserve_counters=True
                        )
                        state.last_auto_resume_fingerprint = self._compute_resume_fingerprint(state, ws)
                        state._terminal_blocked_emitted_key = None
                        self.events.publish(
                            "run.auto_resumed",
                            state.session_id,
                            run_id=run_id,
                            phase=state.phase.value,
                            outcome=outcome.value,
                            previous_error=prev_err,
                            attempt=state.auto_resumes_used,
                            max_attempts=max_auto_resumes,
                            fingerprint=current_fp[:12],
                        )
                        try:
                            self.supervisor.save_run_state(state, ws)
                        except Exception:
                            pass
                        continue
                    term_key = (state.phase.value, outcome.value, current_fp)
                    if getattr(state, "_terminal_blocked_emitted_key", None) != term_key:
                        state._terminal_blocked_emitted_key = term_key
                        self.events.publish(
                            "run.blocked_terminal",
                            state.session_id,
                            run_id=run_id,
                            phase=state.phase.value,
                            outcome=outcome.value,
                            reason=f"Halted cleanly with outcome {outcome.value}",
                            error=state.error,
                            fingerprint=current_fp[:12],
                        )

                    # Halt cleanly on terminal BLOCKED or WAITING_FOR_HUMAN once unchanged,
                    # hard-limited, or auto-resume budget exhausted (resume_run spawns a fresh driver).
                    if (
                        result in (AdvanceResult.BLOCKED, AdvanceResult.WAITING_FOR_HUMAN)
                        or state.phase in (Phase.BLOCKED, Phase.WAITING_FOR_HUMAN)
                    ):
                        try:
                            self.supervisor.save_run_state(state, ws)
                        except Exception:
                            pass
                        break

                if result in (AdvanceResult.COMPLETE, AdvanceResult.FAILED, AdvanceResult.BLOCKED):
                    if (
                        result == AdvanceResult.COMPLETE
                        and state.phase == Phase.COMPLETE
                        and not getattr(state, "delivery_status_delivered", False)
                    ):
                        state.delivery_status_delivered = True
                        try:
                            try:
                                self.supervisor._ensure_release_documentation(ws, state)
                            except Exception:
                                pass
                            delivery_prompt = self.supervisor.format_delivery_status_prompt(state)
                            op = self.start_turn(
                                state.session_id,
                                delivery_prompt,
                                role="architecture",
                                agent_id="claude",
                                is_delivery_status=True,
                                run_id=run_id,
                            )
                            op_id = op.get("operation_id")
                            if op_id:
                                state.delivery_status_operation_id = op_id
                                while not stop_event.is_set():
                                    try:
                                        op_rec = self.get_operation(op_id)
                                    except Exception:
                                        op_rec = {}
                                    st = str(op_rec.get("status", "")).upper()
                                    if st in ("COMPLETED", "FAILED", "BLOCKED", "CANCELLED"):
                                        res = op_rec.get("result") or {}
                                        state.delivery_status_summary = (
                                            res.get("summary") or res.get("report_markdown")
                                        )
                                        if not state.delivery_status_summary:
                                            try:
                                                state.delivery_status_summary = self.supervisor.generate_delivery_status_report(state)
                                            except Exception:
                                                pass
                                        break
                                    self._operation_event.wait(timeout=0.5)
                                    self._operation_event.clear()
                        except Exception:
                            try:
                                state.delivery_status_summary = self.supervisor.generate_delivery_status_report(state)
                            except Exception:
                                pass
                    try:
                        self.supervisor.save_run_state(state, ws)
                    except Exception:
                        pass
                    self.events.publish(
                        f"run.{state.phase.value.lower()}",
                        state.session_id,
                        run_id=run_id,
                        phase=state.phase.value,
                        error=state.error,
                        delivery_status_summary=state.delivery_status_summary,
                    )
                    break
        finally:
            stop_event.set()
            terminal_session_state = {
                Phase.FAILED: "FAILED",
                Phase.BLOCKED: "BLOCKED",
                Phase.WAITING_FOR_HUMAN: "WAITING",
            }.get(state.phase)
            if terminal_session_state:
                with self._lock:
                    session = self._sessions.get(state.session_id)
                    if session and session.get("state") != terminal_session_state:
                        try:
                            self._set_state(
                                state.session_id,
                                terminal_session_state,
                                f"session.{terminal_session_state.lower()}",
                                allow_terminal=True,
                            )
                        except Exception:
                            pass

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        """Get the state dictionary for an active or persisted run."""
        state = self._active_runs.get(run_id)
        if state is not None:
            return state.to_dict()
        for session in self._sessions.values():
            ws = Path(session.get("workspace", ""))
            persisted = self.supervisor.load_run_state(run_id, ws)
            if persisted is not None:
                return persisted.to_dict()
        return None

    def get_active_run(self, session_id: str) -> dict[str, Any] | None:
        """Get the currently active run for a session, if any."""
        from .supervisor import Phase
        for state in self._active_runs.values():
            if state.session_id == session_id and state.phase != Phase.COMPLETE:
                return state.to_dict()
        session = self._sessions.get(session_id)
        if session:
            ws = Path(session.get("workspace", ""))
            sup_dir = ws / ".sync" / "runtime" / "supervisor"
            if sup_dir.is_dir():
                run_files = sorted(sup_dir.glob("run-*.yaml"), key=os.path.getmtime, reverse=True)
                for rf in run_files:
                    persisted = self.supervisor.load_run_state(rf.stem, ws)
                    if persisted and persisted.session_id == session_id and persisted.phase != Phase.COMPLETE:
                        self._active_runs[rf.stem] = persisted
                        return persisted.to_dict()
        return None

    def get_latest_run(self, session_id: str) -> dict[str, Any] | None:
        """Get the latest run state for a session, including completed runs."""
        for state in self._active_runs.values():
            if state.session_id == session_id:
                return state.to_dict()
        session = self._sessions.get(session_id)
        if session:
            ws = Path(session.get("workspace", ""))
            sup_dir = ws / ".sync" / "runtime" / "supervisor"
            if sup_dir.is_dir():
                run_files = sorted(sup_dir.glob("run-*.yaml"), key=os.path.getmtime, reverse=True)
                for rf in run_files:
                    persisted = self.supervisor.load_run_state(rf.stem, ws)
                    if persisted and persisted.session_id == session_id:
                        self._active_runs[rf.stem] = persisted
                        return persisted.to_dict()
        return None

    def get_run_reviews(self, session_id: str, run_id: str | None = None) -> dict[str, Any]:
        """Authoritative review state (QA gate + Architect final acceptance).

        Reads persisted verdicts on disk, so the answer is identical before and
        after a daemon restart and never depends on TUI-local state.
        """
        from validators.harness import review_gate

        state = self._active_runs.get(run_id) if run_id else None
        if state is None:
            for candidate in self._active_runs.values():
                if candidate.session_id == session_id:
                    state = candidate
                    break
        if state is None:
            session = self._sessions.get(session_id)
            if session:
                ws = Path(session.get("workspace", ""))
                sup_dir = ws / ".sync" / "runtime" / "supervisor"
                if sup_dir.is_dir():
                    run_files = sorted(
                        sup_dir.glob("run-*.yaml"), key=os.path.getmtime, reverse=True
                    )
                    for rf in run_files:
                        persisted = self.supervisor.load_run_state(rf.stem, ws)
                        if persisted and persisted.session_id == session_id:
                            state = persisted
                            self._active_runs[rf.stem] = persisted
                            break
        if state is None:
            raise KeyError(f"no run for session {session_id}")
        return review_gate.review_status(state, Path(state.workspace))

    def _run_turn(
        self, session_id: str, operation_id: str, cancel_event: Event, prompt: str
    ) -> None:
        """Run outside the manager lock; terminal state is resolved under it."""
        with self._lock:
            session = self._sessions[session_id]
            workspace = str(session["workspace"])
            _, op_rec = self._operation(operation_id)
            raw_agent = str(op_rec.get("agent_id") or op_rec.get("role") or session.get("agent") or "claude").lower().strip()
            agent = _ROLE_TO_PRIMARY_AGENT.get(raw_agent, raw_agent)
            op_role = op_rec.get("role") or self._canonical_role(agent)
        tool_name = "harness.run_once"
        self.events.tool_call(
            session_id, tool_name, operation_id, {"prompt": prompt}, operation_id,
            role=op_role, agent_id=agent,
        )
        acquired_slot = False
        try:
            while not cancel_event.is_set():
                if self.concurrency_limiter.acquire(agent, operation_id, timeout=0.1):
                    acquired_slot = True
                    break

            if cancel_event.is_set() or not acquired_slot:
                self.complete_operation(
                    session_id,
                    operation_id,
                    {"reason": "Operation cancelled while queued for concurrency slot"},
                    status="CANCELLED",
                )
                return

            ws_path = Path(workspace)
            _scaffold_protocol_citizenship(ws_path, agent)
            runner = self._runner_factory(workspace, agent)
            runner.on_token = lambda text: self.events.publish("token.delta", session_id, delta=text, operation_id=operation_id)
            runner.on_tool_call = lambda name, args, call_id=None: self.events.tool_call(
                session_id, name, call_id or f"call-{uuid4().hex[:8]}", args, operation_id,
                role=op_role, agent_id=agent,
            )
            runner.on_tool_result = lambda name, call_id, status, res=None, err=None: self.events.tool_result(
                session_id, name, call_id, status, operation_id=operation_id,
                result=res, error=err, role=op_role, agent_id=agent,
            )
            runner.on_thinking = lambda think_text: self.events.publish(
                "reasoning.delta", session_id, text=think_text, operation_id=operation_id,
                role=op_role, agent_id=agent,
            )
            runner.on_usage = lambda usage: self.events.publish(
                "token.usage", session_id,
                prompt_tokens=getattr(usage, "prompt_tokens", 0),
                completion_tokens=getattr(usage, "completion_tokens", 0),
                total_tokens=getattr(usage, "total_tokens", 0),
                operation_id=operation_id,
                role=op_role, agent_id=agent,
            )
            with self._lock:
                try:
                    _, op_rec = self._operation(operation_id)
                    b_id = getattr(runner, "backend_id", None)
                    if isinstance(b_id, str) and b_id != "echo":
                        op_rec["backend_id"] = b_id
                    b_mod = getattr(runner, "backend_model", None)
                    if isinstance(b_mod, str) and b_mod != "stackmind-echo-v1":
                        op_rec["model"] = b_mod
                except KeyError:
                    pass
            wo_id_param = op_rec.get("work_order_id")
            is_authoring_param = bool(op_rec.get("metadata", {}).get("is_authoring"))
            is_delivery_status_param = bool(op_rec.get("metadata", {}).get("is_delivery_status"))
            is_final_review_param = bool(op_rec.get("metadata", {}).get("is_final_review"))
            is_qa_review_param = bool(op_rec.get("metadata", {}).get("is_qa_review"))
            final_review_path_param = op_rec.get("metadata", {}).get("final_review_path")
            session_history: list[dict[str, str]] = []
            if not wo_id_param and not is_authoring_param and not is_qa_review_param:
                # Conversational / ad-hoc turn: inherit chat history
                client_hist = (op_rec.get("metadata") or {}).get("chat_history") or (op_rec.get("metadata") or {}).get("session_history")
                if isinstance(client_hist, list) and client_hist:
                    for h in client_hist:
                        if isinstance(h, dict) and "role" in h and "content" in h:
                            h_content = str(h["content"]).strip()
                            if h_content and not h_content.startswith(":"):
                                if not (h_content.startswith(("✗ ", "⊘ ", "[ERROR]", "Operation failed:")) or "Add usage credits" in h_content):
                                    session_history.append({"role": str(h["role"]).lower(), "content": h_content})
                else:
                    with self._lock:
                        for r in session.get("journal", []):
                            if r.get("operation_id") == operation_id:
                                continue
                            if r.get("operation") == "turn" and not r.get("work_order_id") and not (r.get("metadata") or {}).get("is_authoring"):
                                u_p = (r.get("metadata") or {}).get("prompt") or r.get("prompt")
                                res = r.get("result") or {}
                                a_r = res.get("summary") or res.get("report_markdown")
                                if u_p and a_r and isinstance(a_r, str) and a_r.strip():
                                    u_clean = str(u_p).strip()
                                    a_clean = str(a_r).strip()
                                    if not u_clean.startswith(":") and not (a_clean.startswith(("✗ ", "⊘ ", "[ERROR]", "Operation failed:")) or "Add usage credits" in a_clean):
                                        session_history.append({"role": "user", "content": u_clean})
                                        session_history.append({"role": "assistant", "content": a_clean})
            elif wo_id_param:
                # Governed work order turn: isolate context to prevent cross-role/cross-WO contamination
                client_hist = (op_rec.get("metadata") or {}).get("chat_history") or (op_rec.get("metadata") or {}).get("session_history")
                if isinstance(client_hist, list) and client_hist:
                    for h in client_hist:
                        if isinstance(h, dict) and str(h.get("work_order_id", "")) == str(wo_id_param):
                            h_content = str(h.get("content", "")).strip()
                            if h_content and not h_content.startswith(":"):
                                session_history.append({"role": str(h.get("role", "user")).lower(), "content": h_content})

            if len(session_history) > 12:
                session_history = session_history[-12:]
            try:
                result = runner.run_once(
                    cancel_event=cancel_event,
                    operation_id=operation_id,
                    prompt=prompt,
                    work_order_id=wo_id_param,
                    is_authoring=is_authoring_param,
                    is_delivery_status=is_delivery_status_param,
                    is_final_review=is_final_review_param,
                    is_qa_review=is_qa_review_param,
                    final_review_path=final_review_path_param,
                    session_history=session_history,
                )
            except TypeError:
                try:
                    result = runner.run_once(
                        cancel_event=cancel_event,
                        operation_id=operation_id,
                        prompt=prompt,
                        work_order_id=wo_id_param,
                    )
                except TypeError:
                    try:
                        result = runner.run_once(cancel_event=cancel_event, operation_id=operation_id, prompt=prompt)
                    except TypeError:
                        result = runner.run_once(cancel_event=cancel_event, operation_id=operation_id)
            b_id = getattr(runner, "backend_id", None)
            b_mod = getattr(runner, "backend_model", None)
            res_meta = getattr(result, "meta", None) or {}
            res_payload = getattr(result, "payload", None) or {}
            res_reason = getattr(result, "reason", None) or res_payload.get("reason")
            res_status = getattr(result, "status", None) or res_payload.get("status") or "completed"
            blocker_list = res_meta.get("blockers") or res_payload.get("blockers") or ([res_reason] if res_reason else [])
            if res_status in {"completed", "idle"} and not res_reason and not blocker_list:
                computed_err = None
            else:
                computed_err = (
                    res_reason
                    or ("; ".join(str(b) for b in blocker_list) if blocker_list else None)
                    or (res_status if str(res_status).lower() not in {"completed", "idle"} else None)
                )
            summary_text = (
                res_meta.get("summary")
                or res_payload.get("summary")
                or res_meta.get("report_markdown")
                or res_payload.get("report_markdown")
            )
            report_text = (
                res_meta.get("report_markdown")
                or res_payload.get("report_markdown")
                or summary_text
            )
            result_data = {
                "status": res_status,
                "persisted": getattr(result, "persisted", False),
                "task_id": getattr(result, "task_id", None),
                "reason": res_reason,
                "error": computed_err,
                "report_path": str(result.report_path) if getattr(result, "report_path", None) else None,
                "summary": summary_text,
                "report_markdown": report_text,
                "blockers": blocker_list,
                "backend_id": b_id if isinstance(b_id, str) else None,
                "model": b_mod if isinstance(b_mod, str) else None,
            }
            if res_meta.get("thinking"):
                result_data["thinking"] = res_meta.get("thinking")
            # Durable worker-blocker evidence packet (failure_code, observed files…)
            failure_packet = res_meta.get("failure")
            if isinstance(failure_packet, dict) and failure_packet.get("failure_code"):
                result_data["failure"] = failure_packet
                result_data["failure_code"] = failure_packet.get("failure_code")
            # Execution telemetry for supervisor acceptance checks (QA evidence).
            # Keys are attached only when the runner actually reported them so
            # legacy/mock runners without telemetry keep legacy semantics.
            if "commands_audit" in res_meta:
                result_data["commands_audit"] = res_meta.get("commands_audit") or []
            if "tool_calls_audit" in res_meta:
                result_data["tool_calls_audit"] = res_meta.get("tool_calls_audit") or []
            if "scope_evidence" in res_meta:
                result_data["scope_evidence"] = res_meta.get("scope_evidence")
            if "verification_evidence" in res_meta:
                result_data["verification_evidence"] = res_meta.get("verification_evidence")
            if res_meta.get("blocker_details"):
                result_data["blocker_details"] = res_meta.get("blocker_details")
            if "execution_profile" in res_meta:
                result_data["execution_profile"] = res_meta.get("execution_profile")
            if "telemetry" in res_meta:
                result_data["telemetry"] = res_meta.get("telemetry")
                self.events.publish(
                    "cycle.telemetry",
                    session_id,
                    operation_id=operation_id,
                    role=op_role,
                    agent_id=agent,
                    telemetry=res_meta.get("telemetry"),
                    execution_profile=res_meta.get("execution_profile"),
                )
            if res_status == "cancelled" or cancel_event.is_set():
                self.events.tool_result(
                    session_id, tool_name, operation_id, "cancelled", operation_id=operation_id,
                    role=op_role, agent_id=agent,
                )
                self.complete_operation(session_id, operation_id, result_data, status="CANCELLED")
            elif res_status in {"completed", "idle"}:
                # Check if this was a Turn 1 planning turn that generated a valid PLAN.md
                is_goal_turn = bool((op_rec.get("metadata") or {}).get("is_goal"))
                is_authoring_turn = bool((op_rec.get("metadata") or {}).get("is_authoring"))
                plan_repair_turn = bool((op_rec.get("metadata") or {}).get("plan_repair_attempt"))
                from validators.harness.plan import resolve_playbook_file
                plan_file = resolve_playbook_file(ws_path, "PLAN.md")
                mod_files = [str(f).replace("\\", "/").strip().lstrip("/") for f in (res_meta.get("modified_files") or [])]
                plan_written_this_turn = any(f.endswith("PLAN.md") or "playbook" in f for f in mod_files)
                if (is_goal_turn or plan_written_this_turn) and (not is_authoring_turn or plan_repair_turn) and plan_file.is_file():
                    try:
                        from validators.harness.plan import validate_plan_structure, parse_plan
                        plan_content = plan_file.read_text(encoding="utf-8")
                        is_valid, _ = validate_plan_structure(plan_content)
                        if is_valid:
                            parsed_plan = parse_plan(plan_content, project_path=ws_path)
                            from .authoring import determine_assigned_agent, extract_deliverable_spec
                            from validators.harness.authoring_readiness import _wo_matches_milestone, _parse_wo_index

                            # Harmonize with existing active work orders authored by Architect (e.g. via LLM batch write)
                            active_dir = ws_path / ".sync" / "work-orders" / "ACTIVE"
                            existing_active_wos: list[dict[str, Any]] = []
                            if active_dir.is_dir():
                                for f in sorted(active_dir.glob("*.yaml")):
                                    try:
                                        data = yaml.safe_load(f.read_text(encoding="utf-8"))
                                        if isinstance(data, dict) and data.get("id"):
                                            st = str(data.get("status", "")).upper()
                                            wo_id_str = str(data.get("id", "")).upper()
                                            op_wo_id = str(op_rec.get("work_order_id") or "").upper()
                                            if (
                                                st not in ("CANCELLED", "CANCELED")
                                                and wo_id_str != "WO-000"
                                                and (not op_wo_id or wo_id_str != op_wo_id)
                                            ):
                                                existing_active_wos.append(data)
                                    except Exception:
                                        pass

                            all_taken_indices: set[int] = set()
                            for sub in ("COMPLETED", "BLOCKED"):
                                d = ws_path / ".sync" / "work-orders" / sub
                                if d.is_dir():
                                    for f in d.glob("*.yaml"):
                                        idx_val = _parse_wo_index(f.stem)
                                        if idx_val:
                                            all_taken_indices.add(idx_val)
                            for w in existing_active_wos:
                                idx_val = _parse_wo_index(str(w.get("id", "")))
                                if idx_val:
                                    all_taken_indices.add(idx_val)

                            def _get_next_free_wo_id(current_free: int) -> tuple[str, int]:
                                while current_free in all_taken_indices:
                                    current_free += 1
                                all_taken_indices.add(current_free)
                                return f"WO-{current_free:03d}", current_free + 1

                            claimed_wo_ids: set[str] = set()
                            proposed_wos = []
                            allocated_idx = 1
                            for offset, m in enumerate(parsed_plan.milestones):
                                # Check if an existing active work order authored by the architect matches this milestone
                                m_ref = m.to_dict() if hasattr(m, "to_dict") else m
                                matched_wo = next(
                                    (
                                        w for w in existing_active_wos
                                        if str(w.get("id")) not in claimed_wo_ids and _wo_matches_milestone(w, m_ref)
                                    ),
                                    None
                                )
                                if matched_wo is not None:
                                    wo_id = str(matched_wo["id"])
                                    claimed_wo_ids.add(wo_id)
                                    agent_id = (matched_wo.get("assigned_agents") or ["codex"])[0]
                                    deliv = matched_wo.get("deliverable") or extract_deliverable_spec(m.title, m.tasks, agent_id, stack=parsed_plan.tech_stack, project_path=ws_path)
                                    prev_id = proposed_wos[-1]["id"] if proposed_wos else None
                                    deps = matched_wo.get("dependencies") or ([prev_id] if prev_id else [])
                                    proposed_wos.append({
                                        "id": wo_id,
                                        "title": matched_wo.get("title") or m.title,
                                        "type": matched_wo.get("type", "FEATURE"),
                                        "priority": matched_wo.get("priority", "P1" if offset > 0 else "P0"),
                                        "assigned_agents": matched_wo.get("assigned_agents") or [agent_id],
                                        "dependencies": deps,
                                        "deliverable": deliv,
                                        "description": matched_wo.get("description") or ("\n".join(m.tasks) if m.tasks else m.title),
                                        "milestone_id": matched_wo.get("milestone_id") or m.id,
                                    })
                                else:
                                    wo_id, allocated_idx = _get_next_free_wo_id(allocated_idx)
                                    agent_id, role = determine_assigned_agent(m.title, m.tasks, agent_hint=m.agent)
                                    deliv = extract_deliverable_spec(m.title, m.tasks, role, stack=parsed_plan.tech_stack, project_path=ws_path)
                                    prev_id = proposed_wos[-1]["id"] if proposed_wos else None
                                    proposed_wos.append({
                                        "id": wo_id,
                                        "title": m.title,
                                        "type": "FEATURE",
                                        "priority": "P1" if offset > 0 else "P0",
                                        "assigned_agents": [agent_id],
                                        "dependencies": [prev_id] if prev_id else [],
                                        "deliverable": deliv,
                                        "description": "\n".join(m.tasks) if m.tasks else m.title,
                                        "milestone_id": m.id,
                                    })
                            plan_meta = {
                                "work_orders": proposed_wos,
                                "plan_structure": parsed_plan.to_dict(),
                                "prompt": prompt,
                                "operation_id": operation_id,
                                "is_goal": True,
                                "work_order_id": op_rec.get("work_order_id"),
                            }
                            existing_plans = self.list_plans(session_id)
                            if existing_plans and str(existing_plans[-1].get("state", "")).upper() == "REJECTED":
                                plan_id = existing_plans[-1].get("plan_id")
                            else:
                                plan_id = self.get_next_plan_id(session_id)

                            self.propose_plan(
                                session_id=session_id,
                                plan_id=plan_id,
                                title=parsed_plan.title or f"Plan for: {prompt[:60]}",
                                content=plan_content,
                                metadata=plan_meta,
                            )
                    except Exception as plan_exc:
                        self.events.publish(
                            "plan.proposal_from_artifact_failed",
                            session_id,
                            operation_id=operation_id,
                            plan_path=str(plan_file),
                            error=str(plan_exc),
                        )

                # Selectively trigger incremental knowledge graph update if code files were modified
                try:
                    obs = res_meta.get("observed_changes", {})
                    changed_files = list(
                        set(obs.get("added", []))
                        | set(obs.get("modified", []))
                        | set(obs.get("deleted", []))
                    )
                    if not changed_files and res_meta.get("modified_files"):
                        changed_files = list(res_meta.get("modified_files"))
                    code_changes = [
                        str(f).replace("\\", "/").strip().lstrip("/")
                        for f in changed_files
                        if not str(f).replace("\\", "/").strip().lstrip("/").startswith((".sync", ".git"))
                    ]
                    if code_changes:
                        from validators.knowledge.compiler.incremental import incremental_update
                        incremental_update(ws_path, agent=agent, changed_paths=tuple(code_changes))
                except Exception:
                    pass

                self.events.tool_result(
                    session_id, tool_name, operation_id, "success", operation_id=operation_id,
                    result=result_data, role=op_role, agent_id=agent,
                )
                self.complete_operation(session_id, operation_id, result_data)

                # Autonomous Multi-Agent Dispatch: only the coordinator/architect
                # may spawn new goals or delegated tasks; workers cannot self-delegate.
                is_coordinator = (
                    op_role in ("architecture", "supervisor")
                    or str(agent or "").lower().strip() == "claude"
                ) and not op_rec.get("delegated_from")
                triggered_goal = res_meta.get("triggered_goal") or res_payload.get("triggered_goal")
                delegated_tasks = res_meta.get("delegated_tasks") or res_payload.get("delegated_tasks") or []
                if isinstance(delegated_tasks, dict):
                    delegated_tasks = [delegated_tasks]
                if not is_coordinator and (triggered_goal or delegated_tasks):
                    self.events.publish(
                        "delegation.rejected",
                        session_id,
                        operation_id=operation_id,
                        role=op_role,
                        agent_id=agent,
                        reason="Workers cannot delegate tasks outside their own work order without coordinator approval",
                    )
                    triggered_goal = None
                    delegated_tasks = []
                if triggered_goal and isinstance(triggered_goal, dict):
                    goal_text = str(triggered_goal.get("goal") or "").strip()
                    if not goal_text:
                        goal_text = "Deliver approved work orders"
                    self.events.publish(
                        "goal.auto_triggered",
                        session_id,
                        goal=goal_text,
                        parent_operation_id=operation_id,
                        triggered_by=agent,
                    )
                    try:
                        self.start_turn(session_id, f":goal {goal_text}", is_goal=True)
                    except Exception as e:
                        self.events.publish("error", session_id, message=f"Failed to auto-trigger goal: {e}")

                for d_task in delegated_tasks:
                    if isinstance(d_task, dict) and d_task.get("agent") and d_task.get("instructions"):
                        target_agent = str(d_task["agent"]).lower().strip()
                        target_role = str(d_task.get("role") or self._canonical_role(target_agent))
                        target_instr = str(d_task["instructions"]).strip()
                        target_files = d_task.get("target_files") or []
                        target_wo_id = d_task.get("work_order_id")
                        self.events.publish(
                            "task.auto_delegated",
                            session_id,
                            agent_id=target_agent,
                            role=target_role,
                            instructions=target_instr,
                            target_files=target_files,
                            work_order_id=target_wo_id,
                            parent_operation_id=operation_id,
                        )
                        files_str = "\n".join(f"- {f}" for f in target_files) if target_files else ""
                        worker_prompt = (
                            f"{target_instr}\n\nTarget files:\n{files_str}\n\nNote: When authoring files, invoke write_file with path and content."
                            if files_str
                            else target_instr
                        )
                        # Ensure target files are explicitly authorized in the agent's contract
                        delegated_scope = None
                        if target_files:
                            ws_path = Path(session["workspace"])
                            agent_contract_file = ws_path / ".sync" / "agents" / f"{target_agent}.contract.yaml"
                            if agent_contract_file.is_file():
                                try:
                                    c_data = yaml.safe_load(agent_contract_file.read_text(encoding="utf-8"))
                                    if isinstance(c_data, dict) and "scope" in c_data:
                                        s_allow = c_data["scope"].setdefault("allow", [])
                                        existing_mods = {r.get("module") for r in s_allow if isinstance(r, dict)}
                                        c_updated = False
                                        for tf in target_files:
                                            norm_tf = str(tf).replace("\\", "/").strip().lstrip("/")
                                            if norm_tf not in existing_mods:
                                                s_allow.append({"module": norm_tf})
                                                c_updated = True
                                        c_budget = c_data.setdefault("budget", {})
                                        needed_budget = max(int(c_budget.get("max_files_touched") or 5), len(target_files) + 5)
                                        if c_budget.get("max_files_touched") != needed_budget:
                                            c_budget["max_files_touched"] = needed_budget
                                            c_updated = True
                                        if c_updated:
                                            agent_contract_file.write_text(yaml.safe_dump(c_data, sort_keys=False), encoding="utf-8")
                                except Exception:
                                    pass
                            if not target_wo_id:
                                delegated_scope = {
                                    "allow": [{"module": str(f).replace("\\", "/").strip().lstrip("/")} for f in target_files],
                                    "write": "read-write",
                                }
                        try:
                            self.start_turn(
                                session_id,
                                worker_prompt,
                                role=target_role,
                                agent_id=target_agent,
                                delegated_from=operation_id,
                                contract_scope=delegated_scope,
                                work_order_id=target_wo_id,
                            )
                        except Exception as e:
                            self.events.publish("error", session_id, message=f"Failed to auto-dispatch delegated task: {e}")
            elif res_status == "blocked":
                err_text = str(computed_err or "")
                wo_id_str = str(op_rec.get("work_order_id") or "")
                is_plan_gate_failure = (
                    ("PLAN.md" in err_text or wo_id_str == "WO-000")
                    and any(k in err_text.lower() for k in ("verification gate failed", "declared deliverable", "without authoring", "not added or modified"))
                )
                retry_count = int((op_rec.get("metadata") or {}).get("plan_repair_attempt", 0))
                is_wo_gate_failure = (
                    any(k in err_text.lower() for k in ("work-orders", "contracts", "index.yaml"))
                    and any(k in err_text.lower() for k in ("staged stackmind validate failed", "authoring validation failed", "schema error", "is not one of"))
                )
                wo_retry_count = int((op_rec.get("metadata") or {}).get("wo_repair_attempt", 0))
                if is_plan_gate_failure and retry_count < 2:
                    self.events.publish(
                        "plan.auto_repair_requested",
                        session_id,
                        attempt=retry_count + 1,
                        errors=computed_err,
                        operation_id=operation_id,
                    )
                    try:
                        repair_plan_path = plan_file.relative_to(ws_path).as_posix()
                    except ValueError:
                        repair_plan_path = "PLAN.md"
                    repair_prompt = (
                        "Repair the rejected project plan using the original goal and constraints from the "
                        "planning task. The staged change was rejected for these exact reasons:\n"
                        f"{computed_err}\n\n"
                        f"Write only the canonical plan file at `{repair_plan_path}`. Do not edit, replace, "
                        "or re-create any existing work order, contract, INDEX.yaml, or other `.sync` file; "
                        "WO-000 is planning input and must remain unchanged. Preserve the requested scope and "
                        "explicit constraints. Do not add irrelevant architecture sections (for example a "
                        "frontend for a CLI project). Include an architecture summary and actionable, ordered "
                        "milestones with concrete deliverables and acceptance checks. Then finish the planning "
                        "turn so the Harness can validate the canonical plan artifact."
                    )
                    self.complete_operation(session_id, operation_id, result_data, status="BLOCKED")
                    self.events.tool_result(
                        session_id, tool_name, operation_id, "blocked", operation_id=operation_id,
                        result=result_data, role=op_role, agent_id=agent,
                    )
                    try:
                        self.start_turn(
                            session_id,
                            repair_prompt,
                            role=op_role,
                            agent_id=agent,
                            is_authoring=True,
                            plan_repair_attempt=retry_count + 1,
                        )
                        for r in self._active_runs.values():
                            if getattr(r, "session_id", None) == session_id:
                                r.plan_repair_attempt = retry_count + 1
                                break
                        return
                    except Exception as repair_exc:
                        self.events.publish("error", session_id, message=f"Failed to auto-revert plan to architect: {repair_exc}")
                        return
                elif is_wo_gate_failure and wo_retry_count < 2:
                    has_supervisor = any(
                        getattr(r, "session_id", None) == session_id
                        for r in self._active_runs.values()
                    )
                    if not has_supervisor:
                        self.events.publish(
                            "work_order.auto_repair_requested",
                            session_id,
                            attempt=wo_retry_count + 1,
                            errors=computed_err,
                            operation_id=operation_id,
                        )
                        wo_repair_prompt = (
                            f"CRITICAL ARCHITECTURE INSTRUCTION: Your authored Work Order, Contract, or Index YAML was REJECTED by StackMind runtime validation with the following errors:\n"
                            f"{computed_err}\n\n"
                            f"Please immediately repair and re-author the offending YAML file(s) in .sync/work-orders/ or .sync/contracts/ using write_file conforming to StackMind schemas:\n"
                            f"1. Allowed 'type' enums for Work Orders and INDEX.yaml:\n"
                            f"   ['PHASE', 'FEATURE', 'BUGFIX', 'HOTFIX', 'REFACTOR', 'RESEARCH', 'AUDIT', 'VALIDATION', 'FIX']\n"
                            f"   *GUIDANCE: For QA/verification tasks, declare type: 'VALIDATION' (NEVER 'QA' or 'TEST'). QA is an assigned agent/role, not a work-order type.*\n"
                            f"2. Allowed 'deliverable.type' enums for Work Orders:\n"
                            f"   ['code', 'doc', 'config', 'module']\n"
                            f"   *GUIDANCE: For test suites use deliverable.type: 'code' (with path under tests/); for reviews/reports use deliverable.type: 'doc'.*\n"
                            f"3. Priorities and Statuses:\n"
                            f"   - priority must be 'P0', 'P1', 'P2', or 'P3'\n"
                            f"   - status must be 'ACTIVE', 'PENDING', 'READY', 'BLOCKED', or 'COMPLETED'\n"
                            f"4. Dependencies: list of existing WO IDs, e.g. ['WO-001'] or []\n"
                            f"5. All entries in .sync/work-orders/INDEX.yaml must match the corresponding .sync/work-orders/ACTIVE/<WO-ID>.yaml files.\n\n"
                            f"Re-author the valid YAML file(s) now."
                        )
                        self.complete_operation(session_id, operation_id, result_data, status="BLOCKED")
                        self.events.tool_result(
                            session_id, tool_name, operation_id, "blocked", operation_id=operation_id,
                            result=result_data, role=op_role, agent_id=agent,
                        )
                        try:
                            self.start_turn(
                                session_id,
                                wo_repair_prompt,
                                role="architecture",
                                agent_id="claude",
                                is_authoring=True,
                                wo_repair_attempt=wo_retry_count + 1,
                            )
                            return
                        except Exception as repair_exc:
                            self.events.publish("error", session_id, message=f"Failed to auto-revert work order repair to architect: {repair_exc}")
                            return
                    else:
                        self.events.tool_result(
                            session_id, tool_name, operation_id, "blocked", operation_id=operation_id,
                            result=result_data, role=op_role, agent_id=agent,
                        )
                        self.complete_operation(session_id, operation_id, result_data, status="BLOCKED")
                else:
                    self.events.tool_result(
                        session_id, tool_name, operation_id, "blocked", operation_id=operation_id,
                        result=result_data, role=op_role, agent_id=agent,
                    )
                    self.complete_operation(session_id, operation_id, result_data, status="BLOCKED")
            else:
                self.events.tool_result(
                    session_id, tool_name, operation_id, "failure", operation_id=operation_id,
                    error=result_data, role=op_role, agent_id=agent,
                )
                self.complete_operation(session_id, operation_id, result_data, status="FAILED")
        except Exception as error:
            err_dict = {
                "type": type(error).__name__,
                "message": str(error),
                "error": str(error) or type(error).__name__,
            }
            self.events.tool_result(
                session_id, tool_name, operation_id, "failure", operation_id=operation_id,
                error=err_dict, role=op_role, agent_id=agent,
            )
            self.complete_operation(
                session_id, operation_id, err_dict, status="FAILED"
            )
        finally:
            if acquired_slot:
                self.concurrency_limiter.release(operation_id)
            with self._lock:
                self._turn_threads.pop(operation_id, None)

    def record_verification(self, session_id: str, result: Any) -> None:
        with self._lock:
            self.events.publish("verification.started", session_id)
            self.events.publish("verification.completed", session_id, result=result)

    def record_experience(self, session_id: str, experience_id: str) -> None:
        with self._lock:
            self.events.publish("experience.recorded", session_id, experience_id=experience_id)

    def record_approval(self, session_id: str, approved: bool, reason: str = "") -> None:
        """Persist a human decision; the UI may request this, never make it itself."""
        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                raise KeyError("unknown session")
            decision = "APPROVED" if approved else "REJECTED"
            session["journal"].append(
                {
                    "operation": "human.approval",
                    "status": decision,
                    "reason": reason,
                    "completed_at": _now(),
                }
            )
            self.events.publish("approval.recorded", session_id, approved=approved, reason=reason)
            self._save()

    def dispatch_subagent(
        self,
        session_id: str,
        parent_operation_id: str,
        role: str,
        work_order_id: str,
        contract_scope: Any = None,
        agent_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Dispatch a specialized subagent operation under a parent operation."""
        canonical_role = self._canonical_role(role)
        if canonical_role not in _LOGICAL_ROLES:
            raise ValueError(f"Unknown role '{role}'; must be one of {_LOGICAL_ROLES}")
        with self._lock:
            parent_session, parent_record = self._operation(parent_operation_id)
            if parent_session["session_id"] != session_id:
                raise KeyError(
                    f"parent operation '{parent_operation_id}' does not belong to session '{session_id}'"
                )
            effective_scope = (
                parent_record.get("contract_scope")
                if contract_scope is None or contract_scope == "inherit"
                else contract_scope
            )
            _verify_contract_scope_narrowing(parent_record.get("contract_scope"), effective_scope)

            if canonical_role == "gitops" and work_order_id:
                ws_path = Path(parent_session["workspace"])
                if (ws_path / ".sync" / "work-orders").is_dir():
                    from validators.harness.d024_gate import D024Gate, D024ViolationError
                    gate = D024Gate()
                    if gate.find_work_order_file(ws_path, work_order_id):
                        d024_decision = gate.evaluate_work_order(ws_path, work_order_id)
                        if not d024_decision.passed:
                            raise D024ViolationError(f"D024 QA Gate Blocked: {d024_decision.reason}")
        _, op_id = self.begin_operation(
            session_id,
            f"execute.{canonical_role}",
            metadata=metadata,
            parent_operation_id=parent_operation_id,
            work_order_id=work_order_id,
            contract_scope=effective_scope,
            role=canonical_role,
            agent_id=agent_id or canonical_role,
        )
        return self.get_operation(op_id)

    def _resolve_agent_operation(
        self, agent_identifier: str, session_id: str | None = None
    ) -> dict[str, Any] | None:
        """Find the most relevant operation for an agent identifier or operation_id."""
        target_id = str(agent_identifier).strip()
        sessions = (
            [self._sessions[session_id]]
            if session_id is not None and session_id in self._sessions
            else list(self._sessions.values())
        )
        # 1. Exact operation_id match
        for session in sessions:
            for r in session.get("journal", []):
                if r.get("operation_id") == target_id:
                    return r
        # 2. Match by agent_id or role
        candidates: list[dict[str, Any]] = []
        target_canonical = self._canonical_role(target_id)
        for session in sessions:
            for r in session.get("journal", []):
                if "operation_id" not in r:
                    continue
                aid = str(r.get("agent_id", "")).lower()
                role = str(r.get("role", "")).lower()
                if (
                    aid == target_id.lower()
                    or role == target_id.lower()
                    or role == target_canonical
                    or self._canonical_role(aid) == target_canonical
                ):
                    candidates.append(r)
        if not candidates:
            return None
        active_candidates = [c for c in candidates if c.get("status") not in _OPERATION_TERMINAL]
        if active_candidates:
            active_ids = {x["operation_id"] for x in active_candidates}
            roots = [c for c in active_candidates if c.get("parent_operation_id") not in active_ids]
            return roots[-1] if roots else active_candidates[0]
        candidate_ids = {x["operation_id"] for x in candidates}
        roots = [c for c in candidates if c.get("parent_operation_id") not in candidate_ids]
        return roots[-1] if roots else candidates[-1]

    def list_agents(
        self, session_id: str | None = None, operation_id: str | None = None
    ) -> list[dict[str, Any]]:
        with self._lock:
            sessions = (
                [self._sessions[session_id]]
                if session_id is not None and session_id in self._sessions
                else list(self._sessions.values())
            )
            agents: list[dict[str, Any]] = []
            seen_ops: set[str] = set()

            for session in sessions:
                records = [r for r in session.get("journal", []) if "operation_id" in r]
                if operation_id is not None:
                    records = [
                        r for r in records
                        if r["operation_id"] == operation_id or r.get("parent_operation_id") == operation_id
                    ]
                for r in records:
                    op_id = r["operation_id"]
                    if op_id in seen_ops:
                        continue
                    seen_ops.add(op_id)
                    role = r.get("role") or self._canonical_role(
                        r.get("agent_id") or session.get("agent", "backend")
                    )
                    agent_id = r.get("agent_id") or role or session.get("agent", "agent")
                    entry = {
                        "agentId": agent_id,
                        "agent_id": agent_id,
                        "role": role,
                        "state": r.get("status", "UNKNOWN"),
                        "status": r.get("status", "UNKNOWN"),
                        "workOrderId": r.get("work_order_id"),
                        "work_order_id": r.get("work_order_id"),
                        "operationId": op_id,
                        "operation_id": op_id,
                        "parentOperationId": r.get("parent_operation_id"),
                        "parent_operation_id": r.get("parent_operation_id"),
                        "contractScope": r.get("contract_scope"),
                        "contract_scope": r.get("contract_scope"),
                        "sessionId": session.get("session_id"),
                        "session_id": session.get("session_id"),
                    }
                    if r.get("backend_id"):
                        entry["backend"] = r["backend_id"]
                    if r.get("model"):
                        entry["model"] = r["model"]
                    agents.append(entry)
            return agents

    def cancel_agent(
        self,
        agent_identifier: str,
        session_id: str | None = None,
        reason: str = "user_cancelled",
        cascade: bool = True,
    ) -> dict[str, Any]:
        """Cancel an agent's operation subtree without affecting parent or siblings."""
        with self._lock:
            op_record = self._resolve_agent_operation(agent_identifier, session_id=session_id)
            if op_record is None:
                raise KeyError(f"agent '{agent_identifier}' not found")
            op_id = op_record["operation_id"]
            cancelled_record = self.cancel_operation(op_id, cascade=cascade)
            return {
                "agentId": op_record.get("agent_id", agent_identifier),
                "agent_id": op_record.get("agent_id", agent_identifier),
                "role": op_record.get("role"),
                "operationId": op_id,
                "operation_id": op_id,
                "canceled": True,
                "cancelled": True,
                "reason": reason,
                "state": cancelled_record.get("status"),
            }

    def inspect_agent(
        self,
        agent_identifier: str,
        session_id: str | None = None,
        after: int = 0,
    ) -> dict[str, Any]:
        with self._lock:
            op_record = self._resolve_agent_operation(agent_identifier, session_id=session_id)
            if op_record is None:
                raise KeyError(f"agent '{agent_identifier}' not found")
            op_id = op_record["operation_id"]
            sess_id = session_id
            if sess_id is None:
                for s in self._sessions.values():
                    if any(r.get("operation_id") == op_id for r in s.get("journal", [])):
                        sess_id = s.get("session_id")
                        break

            all_events = self.events.events(session_id=sess_id, after=after)
            agent_events = [
                e
                for e in all_events
                if e.payload.get("operation_id") == op_id
                or e.payload.get("agent_id") == op_record.get("agent_id")
                or (e.payload.get("parent_operation_id") == op_id)
            ]
            cursor = max((e.sequence for e in agent_events), default=after)
            role = op_record.get("role") or self._canonical_role(op_record.get("agent_id", "architecture"))
            agent_id = op_record.get("agent_id") or role
            return {
                "agentId": agent_id,
                "agent_id": agent_id,
                "role": role,
                "operationId": op_id,
                "operation_id": op_id,
                "workOrderId": op_record.get("work_order_id"),
                "work_order_id": op_record.get("work_order_id"),
                "state": op_record.get("status"),
                "status": op_record.get("status"),
                "contractScope": op_record.get("contract_scope"),
                "contract_scope": op_record.get("contract_scope"),
                "parentOperationId": op_record.get("parent_operation_id"),
                "parent_operation_id": op_record.get("parent_operation_id"),
                "children": list(op_record.get("children", [])),
                "transitions": list(op_record.get("transitions", [])),
                "result": op_record.get("result"),
                "childResults": op_record.get("child_results", {}),
                "child_results": op_record.get("child_results", {}),
                "events": [e.as_dict() for e in agent_events],
                "cursor": cursor,
            }
