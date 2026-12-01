"""Harness Integration & Contract Gate (PLANv3 §1.4)."""

from __future__ import annotations

import fnmatch
import hashlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from validators.knowledge.contract import (
    AgentContract,
    ContractAccessDenied,
    ContractExpiredError,
    path_to_module,
    module_matches,
)
from validators.knowledge.api import KnowledgeAPI, ContextBundle
from validators.harness.authoring_role import (
    architecture_contract_repair_exempt,
    is_sync_deny_pattern,
)

# Stable failure codes for governed post-execution blocks.  These codes travel
# in the durable evidence packet and drive the supervisor's recovery routing.
CONTRACT_FAILURE_CODES = {
    "CONTRACT_EXPIRED": "Contract expired before write-back",
    "CONTRACT_READ_ONLY_VIOLATION": "Files modified under a read-only contract",
    "CONTRACT_FILE_BUDGET_EXCEEDED": "Observed changed files exceeded the contract file budget",
    "CONTRACT_SCOPE_DENIED": "Modification explicitly denied by a contract deny rule",
    "CONTRACT_SCOPE_VIOLATION": "Modification outside the contract allow scope",
    "CONTRACT_VALIDATION_ERROR": "Post-execution contract validation error",
}


from validators.harness.contract_hash import _contract_file_sha256


def build_contract_failure_evidence(
    project_path: Path,
    agent: str,
    task: Any,  # HarnessTask
    exc: Exception,
    *,
    observed_files: Any | None = None,
    decision: Any | None = None,
    operation_id: str | None = None,
    contract: AgentContract | None = None,
) -> dict[str, Any]:
    """Build the durable worker-blocker evidence packet for a contract failure.

    The packet preserves the exact observed file set (not just a count), the
    declaration mismatch, the file budget, the contract hash/revision, and a
    stable ``failure_code`` — persisted before the scratch workspace is
    discarded so the Architect and operator can inspect the real evidence.
    """
    message = str(exc)
    lowered = message.lower()
    if isinstance(exc, ContractExpiredError):
        failure_code = "CONTRACT_EXPIRED"
    elif "is read-only but" in lowered:
        failure_code = "CONTRACT_READ_ONLY_VIOLATION"
    elif "exceeding budget max_files_touched" in lowered:
        failure_code = "CONTRACT_FILE_BUDGET_EXCEEDED"
    elif "explicitly denied by rule" in lowered:
        failure_code = "CONTRACT_SCOPE_DENIED"
    elif "outside allowed contract scope" in lowered:
        failure_code = "CONTRACT_SCOPE_VIOLATION"
    else:
        failure_code = "CONTRACT_VALIDATION_ERROR"

    work_order_id = getattr(task, "work_order_id", None)
    if contract is None:
        contract = load_harness_contract(project_path, agent, work_order_id)
    file_budget: int | None = None
    contract_hash = _contract_file_sha256(project_path, work_order_id)
    contract_revision = 1
    if contract is not None:
        budget = contract.budget or {}
        candidate = budget.get("max_files_touched")
        if isinstance(candidate, int) and not isinstance(candidate, bool):
            file_budget = candidate
        try:
            contract_revision = int(contract.data.get("revision", 1) or 1)
        except Exception:
            contract_revision = 1

    def _norm(paths: Any) -> list[str]:
        return sorted({
            str(f).replace("\\", "/").lstrip("/")
            for f in (paths or [])
            if str(f).strip()
        })

    observed = _norm(observed_files)
    declared = _norm(getattr(decision, "modified_files", None) or []) if decision is not None else []
    declaration_mismatch = None
    if declared or observed:
        declaration_mismatch = {
            "undeclared": [f for f in observed if f not in declared],
            "missing": [f for f in declared if f not in observed],
        }
    commands = [str(c) for c in (getattr(decision, "commands", None) or ())] if decision is not None else []

    canonical_message = f"{failure_code}: {message}"

    return {
        "failure_code": failure_code,
        "canonical_message": canonical_message,
        "raw_reason": message,
        "work_order_id": work_order_id,
        "agent": agent,
        "operation_id": operation_id,
        "observed_files": observed,
        "observed_file_count": len(observed),
        "declared_modified_files": declared,
        "declaration_mismatch": declaration_mismatch,
        "file_budget": file_budget,
        "contract_hash": contract_hash,
        "contract_revision": contract_revision,
        "commands": commands,
        "validation_diagnostics": [message],
        "blocked_at": datetime.now(timezone.utc).isoformat(),
    }


def persist_blocker_evidence(project_path: Path, evidence: dict[str, Any]) -> str | None:
    """Persist the evidence packet under the governed reports path before cleanup."""
    try:
        work_order_id = str(evidence.get("work_order_id") or "unknown")
        operation_id = str(evidence.get("operation_id") or "no-op")
        blockers_dir = Path(project_path) / ".sync" / "reports" / "blockers"
        blockers_dir.mkdir(parents=True, exist_ok=True)
        path = blockers_dir / f"{work_order_id}-{operation_id}.json"
        import json
        path.write_text(json.dumps(evidence, indent=2, sort_keys=True), encoding="utf-8")
        return str(path)
    except Exception:
        return None

def load_harness_contract(project_path: Path, agent: str, work_order_id: str | None) -> AgentContract | None:
    """Attempt to locate and load a structured contract for the current harness task."""
    arch_aliases = ("claude", "architecture", "architect")
    norm_agent = str(agent or "").lower().strip()
    is_arch_agent = norm_agent in arch_aliases

    # 1. Search for work order contract (e.g. .sync/contracts/WO-142.yaml)
    if work_order_id:
        try:
            from cli.contract import find_contract
            c_path = find_contract(work_order_id, project_path)
            if c_path.exists():
                c = AgentContract.load(c_path, project_path)
                c_agent = str(getattr(c, "agent_id", "") or "").lower().strip()
                is_c_arch = c_agent in arch_aliases
                if not norm_agent or not c_agent or norm_agent == c_agent or (is_arch_agent and is_c_arch):
                    return c
        except (FileNotFoundError, Exception):
            pass

    # 2. Search for agent contract (e.g. .sync/agents/codex.contract.yaml)
    candidate_agents = [agent]
    if is_arch_agent and agent != "claude":
        candidate_agents.append("claude")
    for cand in candidate_agents:
        agent_contract_path = project_path / ".sync" / "agents" / f"{cand}.contract.yaml"
        if agent_contract_path.exists():
            try:
                contract = AgentContract.load(agent_contract_path, project_path)
                if work_order_id:
                    contract.work_order = work_order_id
                    contract.data["work_order"] = work_order_id
                return contract
            except Exception:
                pass

    return None

def verify_pre_execution(
    project_path: Path,
    agent: str,
    task: Any,  # HarnessTask
    context: ContextBundle,
    contract: AgentContract | None = None,
) -> None:
    """Pre-execution validation: verify contract is valid, not expired, and D024 compliant for GitOps."""
    # D024 QA Gate: Programmatic enforcement preventing GitOps progression without QA approval
    if getattr(task, "work_order_id", None) and str(agent).lower().strip() in ("local-llm", "gitops"):
        from validators.harness.d024_gate import D024Gate
        D024Gate().verify_gitops_preconditions(project_path, task.work_order_id)

    if contract is None:
        contract = load_harness_contract(project_path, agent, task.work_order_id)
    if contract is None:
        return
        
    # Check expiration
    if contract.is_expired():
        raise ContractExpiredError(f"Contract {contract.work_order} has expired")
        
    # Verify work order ID matching
    if task.work_order_id and task.work_order_id != contract.work_order:
        if contract.work_order == "WO-000":
            contract.work_order = task.work_order_id
            contract.data["work_order"] = task.work_order_id
        else:
            raise ContractAccessDenied(
                f"Task work order {task.work_order_id} does not match contract work order {contract.work_order}"
            )

def _collect_peer_owned_deliverables(
    project_path: Path, own_wo_id: str | None, current_agent: str
) -> dict[str, tuple[str, str]]:
    """Map normalized file path -> (work_order_id, assigned_agent) for files owned by other workers."""
    owned: dict[str, tuple[str, str]] = {}
    base = Path(project_path) / ".sync" / "work-orders"
    if not base.is_dir():
        return owned
    norm_agent = str(current_agent or "").lower().strip()
    if norm_agent in ("claude", "architecture"):
        return owned
    import yaml
    # Only ACTIVE work orders lock deliverables from concurrent peer writes;
    # completed work orders belong to baseline workspace state and may be modified
    # by subsequent dependent work orders whose contracts allow them.
    for bucket in ("ACTIVE",):
        b_dir = base / bucket
        if not b_dir.is_dir():
            continue
        for wo_file in b_dir.glob("*.yaml"):
            if wo_file.stem == own_wo_id or wo_file.stem in ("WO-000", ".gitkeep"):
                continue
            try:
                data = yaml.safe_load(wo_file.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            if str(data.get("status", "")).upper() in ("CANCELLED", "FAILED", "COMPLETED", "SUPERSEDED"):
                continue
            assigned = data.get("assigned_agents") or []
            if isinstance(assigned, str):
                assigned = [assigned]
            assigned_norm = [str(a).lower().strip() for a in assigned]
            if norm_agent and norm_agent in assigned_norm:
                continue
            peer_agent = assigned_norm[0] if assigned_norm else "unknown"
            deliv = data.get("deliverable")
            if isinstance(deliv, dict) and deliv.get("path"):
                p = str(deliv["path"]).replace("\\", "/").strip().lstrip("/")
                if p and not _is_ephemeral_test_file(p) and not p.endswith("/") and not (project_path / p).is_dir():
                    owned[p] = (wo_file.stem, peer_agent)
            for extra in data.get("deliverables") or []:
                if isinstance(extra, dict) and extra.get("path"):
                    p = str(extra["path"]).replace("\\", "/").strip().lstrip("/")
                    if p and not _is_ephemeral_test_file(p) and not p.endswith("/") and not (project_path / p).is_dir():
                        owned[p] = (wo_file.stem, peer_agent)
                elif isinstance(extra, str) and extra.strip():
                    p = extra.replace("\\", "/").strip().lstrip("/")
                    if p and not _is_ephemeral_test_file(p) and not p.endswith("/") and not (project_path / p).is_dir():
                        owned[p] = (wo_file.stem, peer_agent)
    return owned


def _is_ephemeral_test_file(path_str: str) -> bool:
    """Return True if path is a scratch log, smoke log, or temporary test output."""
    p = path_str.replace("\\", "/").lstrip("/")
    name = p.rsplit("/", 1)[-1].lower()
    if any(pat in name for pat in ("_tmp_", "_selfcheck", ".tmp.", ".temp.", "smoke_log", "_smoke", "_test_log")):
        return True
    if name.endswith((".log", ".tmp")):
        return True
    if p.startswith("tests/") and (name.startswith("_") or name.endswith("_log.txt")):
        return True
    if any(p.startswith(prefix) for prefix in (".pytest_cache/", ".nyc_output/", "coverage/", "__pycache__/")):
        return True
    return False

def _implied_parent_dirs(paths: Any) -> set[str]:
    """Return normalized parent directory paths implied by child entries in paths."""
    parents: set[str] = set()
    for raw in paths or ():
        norm = str(raw).replace("\\", "/").lstrip("/")
        if norm.startswith("./"):
            norm = norm[2:]
        norm = norm.rstrip("/")
        while "/" in norm:
            norm = norm.rsplit("/", 1)[0]
            if norm:
                parents.add(norm)
    return parents


def verify_post_execution(
    project_path: Path,
    agent: str,
    task: Any,  # HarnessTask
    decision: Any,  # HarnessDecision
    observed_files: Any | None = None,  # Sequence[str] | None
    contract: AgentContract | None = None,
) -> None:
    """Post-execution validation: verify decision output and observed changes against contract."""
    if contract is None:
        contract = load_harness_contract(project_path, agent, task.work_order_id)
    if contract is None:
        return
        
    # Check expiration
    if contract.is_expired():
        raise ContractExpiredError(f"Contract {contract.work_order} has expired")
        
    # Authoritative change set: prefer runner-observed changes over LLM claims
    if observed_files is not None:
        files_to_check = tuple(str(f) for f in observed_files)
    else:
        files_to_check = tuple(str(f) for f in decision.modified_files)
    implied_parents = _implied_parent_dirs(files_to_check)

    # 1. Check write mode (read-only vs read-write)
    if files_to_check:
        if contract.write_mode == "read-only":
            raise ContractAccessDenied(
                f"Contract {contract.work_order} is read-only but {len(files_to_check)} file(s) were modified"
            )
            
    # 2. Check files touched budget (excluding internal bookkeeping/protocol files under .sync/ and ephemeral test logs)
    max_files = contract.budget.get("max_files_touched")
    project_files_to_check = tuple(
        f for f in files_to_check
        if not str(f).replace("\\", "/").startswith(".sync/")
        and str(f).replace("\\", "/").lstrip("/").removeprefix("./").rstrip("/") not in implied_parents
        and not any(str(f).replace("\\", "/").lstrip("/").startswith(p) for p in ("node_modules/", ".next/", ".turbo/", "dist/", "build/"))
        and not _is_ephemeral_test_file(str(f))
    )
    if max_files is not None and len(project_files_to_check) > max_files:
        raise ContractAccessDenied(
            f"{len(project_files_to_check)} project file(s) modified, exceeding budget max_files_touched limit of {max_files}"
        )
        
    # 3. Check scope allowed/denied for each modified file
    api = KnowledgeAPI(project_path)
    peer_owned = _collect_peer_owned_deliverables(project_path, getattr(task, "work_order_id", None), agent)
    norm_agent = str(agent or "").lower().strip()
    is_validation = (
        norm_agent in ("gemma", "qa", "validation")
        or getattr(task, "is_validation", False)
        or getattr(task, "is_qa_review", False)
        or getattr(task, "role", "") in ("qa", "validation")
    )
    dec_modified = {
        str(f).replace("\\", "/").lstrip("/")
        for f in (getattr(decision, "modified_files", []) or [])
        if f
    }
    for file_path in files_to_check:
        norm_fp = file_path.replace("\\", "/").lstrip("/")
        if norm_fp.startswith("./"):
            norm_fp = norm_fp[2:]
        if any(norm_fp.startswith(p) for p in ("node_modules/", ".next/", ".turbo/", "dist/", "build/")):
            continue
        if _is_ephemeral_test_file(norm_fp):
            continue
        # For validation / QA review tasks, process side-effects from test runners
        # (e.g. database/store mutations, coverage, cache) that are NOT claimed
        # by the agent in decision.modified_files and NOT review artifacts
        # should not be treated as contract scope violations.
        if is_validation and norm_fp not in dec_modified and not norm_fp.startswith((".sync/reviews/", ".sync/inbox/")):
            continue

        # Ignore directory paths in cross-worker file modification check
        # (creating/touching parent directories when writing allowed files is permitted)
        if (
            norm_fp.endswith("/")
            or norm_fp.rstrip("/") in implied_parents
            or (project_path / norm_fp).is_dir()
        ):
            continue

        # Cross-worker modification guard: workers cannot modify each other's work
        if norm_fp in peer_owned:
            peer_wo, peer_agent = peer_owned[norm_fp]
            raise ContractAccessDenied(
                f"Modification to file '{file_path}' is rejected: owned by another work order "
                f"('{peer_wo}' assigned to '{peer_agent}'). Workers cannot modify each other's work; "
                "inter-worker needs must be coordinated through Architecture."
            )
        # Normalize file path for comparison
        norm_fp = file_path.replace("\\", "/").lstrip("/")
        if norm_fp.startswith("./"):
            norm_fp = norm_fp[2:]
        if any(norm_fp.startswith(p) for p in ("node_modules/", ".next/", ".turbo/", "dist/", "build/")):
            continue
        if _is_ephemeral_test_file(norm_fp):
            continue
        mod = path_to_module(norm_fp)
        if norm_fp.startswith("./"):
            norm_fp = norm_fp[2:]
        elif norm_fp.startswith("/"):
            norm_fp = norm_fp[1:]
        
        # Deny check
        for deny_rule in contract.deny_rules:
            pattern = deny_rule.get("module") or deny_rule.get("path") or deny_rule.get("target")
            if pattern:
                p_norm = pattern.replace("\\", "/")
                if p_norm.startswith("./"):
                    p_norm = p_norm[2:]
                # SDP-FIX-009A-HF1: the `.sync/**` deny exemption requires trusted
                # Architecture role authorization, an authorized contract-repair
                # task with supervisor provenance, and an exact `.sync/contracts/`
                # path. Authoring flags and agent-name strings are never enough.
                if is_sync_deny_pattern(p_norm) and (norm_fp.startswith((".sync/decisions/", "decisions/")) or architecture_contract_repair_exempt(
                    project_path, agent, task, contract, norm_fp)
                ):
                    continue
                if (
                    module_matches(mod, pattern)
                    or fnmatch.fnmatch(norm_fp, p_norm)
                    or fnmatch.fnmatch(norm_fp, p_norm.rstrip("/") + "/*")
                    or fnmatch.fnmatch(norm_fp, p_norm.rstrip("/") + "/**")
                    or norm_fp == p_norm
                    or norm_fp.startswith(p_norm.rstrip("/") + "/")
                ):
                    p_clean = p_norm.rstrip("/*").rstrip("/")
                    overridden = False
                    for allow_rule in contract.allow_rules:
                        a_pat = allow_rule.get("module") or allow_rule.get("path") or allow_rule.get("target")
                        if a_pat:
                            a_norm = a_pat.replace("\\", "/")
                            if a_norm.startswith("./"):
                                a_norm = a_norm[2:]
                            a_clean = a_norm.rstrip("/*").rstrip("/")
                            matches_allow = (
                                norm_fp == a_norm
                                or norm_fp.startswith(a_clean + "/")
                                or fnmatch.fnmatch(norm_fp, a_norm)
                                or module_matches(mod, a_pat)
                            )
                            if matches_allow:
                                is_exact_allow = (norm_fp == a_norm)
                                is_exact_deny = (norm_fp == p_norm)
                                if is_exact_allow and not is_exact_deny:
                                    overridden = True
                                    break
                                a_is_sub = (
                                    a_clean.startswith(p_clean + "/")
                                    or fnmatch.fnmatch(a_clean, p_norm)
                                    or module_matches(path_to_module(a_clean), pattern)
                                )
                                p_is_sub = (
                                    p_clean.startswith(a_clean + "/")
                                    or fnmatch.fnmatch(p_clean, a_norm)
                                )
                                if a_is_sub and not p_is_sub:
                                    overridden = True
                                    break
                    if not overridden:
                        raise ContractAccessDenied(
                            f"Modification to file {file_path} is explicitly denied by rule: {pattern}"
                        )
                
        # Allow check
        allowed = False
        module_nodes = [s for s in api.ir.symbols if path_to_module(s.path) == mod]
        if module_nodes:
            allowed = any(contract.is_node_in_scope(s.node_id, api.ir) for s in module_nodes)
        if not contract.allow_rules:
            # Specialized workers are free to write own files without microscopic scope.allow
            allowed = True
        elif not allowed:
            # File might be new or not resolved in IR, check module pattern match directly
            for allow_rule in contract.allow_rules:
                pattern = allow_rule.get("module") or allow_rule.get("path") or allow_rule.get("target")
                if pattern:
                    p_norm = pattern.replace("\\", "/")
                    if p_norm.startswith("./"):
                        p_norm = p_norm[2:]
                    p_clean = p_norm.rstrip("/*").rstrip("/")
                    if (
                        module_matches(mod, pattern)
                        or fnmatch.fnmatch(norm_fp, p_norm)
                        or fnmatch.fnmatch(norm_fp, p_clean + "/*")
                        or fnmatch.fnmatch(norm_fp, p_clean + "/**")
                        or norm_fp == p_norm
                        or norm_fp == p_clean
                        or norm_fp.startswith(p_clean + "/")
                    ):
                        allowed = True
                        break
        if not allowed and not (norm_fp.startswith((".sync/decisions/", "decisions/")) or "/.sync/decisions/" in norm_fp or (str(agent).lower().strip() in ("claude", "architecture", "architect") and (norm_fp.startswith((".sync/work-orders/", "work-orders/", ".sync/contracts/", "contracts/", ".sync/agents/", ".sync/playbook/", "playbook/")) or norm_fp in ("plan.md", "architecture.md", "design.md", "index.yaml")))):
            raise ContractAccessDenied(
                f"Modification to file {file_path} is outside allowed contract scope"
            )
            
    # 4. Check D025 Destructive Operations in commands
    if hasattr(decision, "commands") and decision.commands:
        from validators.harness.d025_gate import D025Gate, D025ViolationError
        gate = D025Gate()
        gate_decision = gate.evaluate_sequence(decision.commands)
        gate.log_decision(project_path, agent, gate_decision, task_id=getattr(task, "identifier", None))
        if not gate_decision.passed:
            raise D025ViolationError(
                f"Command sequence triggered D025 Destructive Operations Safeguard: {gate_decision.reason}"
            )

    # 5. Check D024 QA Gate for GitOps progression
    if getattr(task, "work_order_id", None) and str(agent).lower().strip() in ("local-llm", "gitops"):
        from validators.harness.d024_gate import D024Gate
        D024Gate().verify_gitops_preconditions(project_path, task.work_order_id)
