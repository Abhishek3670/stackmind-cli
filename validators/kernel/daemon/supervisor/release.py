"""Release-commit provenance and work-order archiving helpers.

Module-level helpers used by the GITOPS phase; re-exported from the package root.
"""

from __future__ import annotations

import logging
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from validators.kernel.work_order_ops import scan_canonical_work_orders

logger = logging.getLogger("stackmind.supervisor")

LIVE_OP_LOOKUP_TTL_SECONDS = 30.0
PROJECTION_VERSION = 2


def _live_op_ttl_seconds() -> float:
    raw = os.environ.get("STACKMIND_LIVE_OP_TTL_SECONDS", "").strip()
    if not raw:
        return LIVE_OP_LOOKUP_TTL_SECONDS
    try:
        return max(0.0, float(raw))
    except ValueError:
        return LIVE_OP_LOOKUP_TTL_SECONDS

def format_release_commit_message(
    summary: str,
    work_order_id: str,
    released_by: str = "local-llm",
    approved_by: str = "gemma",
    architect: str = "claude",
    target_work_orders: list[str] | None = None,
) -> str:
    """Format a release commit message with standard provenance trailers.

    Conforms to Git trailer conventions:
    Work-Order: <id>
    Released-By: <agent>
    Approved-By: <agent>
    Architect: <agent>
    Target-Work-Orders: <ids>
    """
    clean_summary = summary.strip()
    trailers = [
        f"Work-Order: {work_order_id}",
        f"Released-By: {released_by}",
        f"Approved-By: {approved_by}",
        f"Architect: {architect}",
    ]
    if target_work_orders:
        trailers.append(f"Target-Work-Orders: {', '.join(target_work_orders)}")
    return f"{clean_summary}\n\n" + "\n".join(trailers) + "\n"

def create_gitops_commit(
    workspace: Path | str,
    work_order_id: str,
    summary: str = "feat(release): product release",
    released_by: str = "local-llm",
    approved_by: str = "gemma",
    architect: str = "claude",
    target_work_orders: list[str] | None = None,
) -> str:
    """Create a governed GitOps release commit with standard provenance trailers.

    Stages files adhering to .gitignore and commits with trailers.
    Returns the created commit SHA.
    """
    ws = Path(workspace).resolve()
    commit_msg = format_release_commit_message(
        summary=summary,
        work_order_id=work_order_id,
        released_by=released_by,
        approved_by=approved_by,
        architect=architect,
        target_work_orders=target_work_orders,
    )
    # 1. Idempotency check: if HEAD was already created for this release commit
    # (e.g. process crashed mid-turn after git commit and before checkpoint/state saving),
    # return the existing HEAD commit SHA instead of creating a duplicate commit.
    head_log = subprocess.run(
        ["git", "log", "-1", "--pretty=%B"],
        cwd=str(ws),
        capture_output=True,
        text=True,
    )
    if head_log.returncode == 0 and f"Work-Order: {work_order_id}" in head_log.stdout:
        head_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(ws),
            capture_output=True,
            text=True,
        ).stdout.strip()
        if head_sha:
            return head_sha

    subprocess.run(["git", "add", "."], cwd=str(ws), check=True, capture_output=True)

    # 2. If index is clean, return current HEAD SHA without failing or duplicating
    diff_cached = subprocess.run(
        ["git", "diff", "--cached", "--quiet"],
        cwd=str(ws),
        check=False,
    )
    if diff_cached.returncode == 0:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(ws),
            capture_output=True,
            text=True,
        ).stdout.strip()

    subprocess.run(
        ["git", "commit", "-m", commit_msg],
        cwd=str(ws),
        check=True,
        capture_output=True,
        text=True,
    )
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(ws),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    return sha

def _declared_deliverable_paths(wo_data: Any) -> list[str]:
    """Declared deliverable paths from the authoritative work-order record."""
    if not isinstance(wo_data, dict):
        return []
    from validators.harness.review_gate import _is_path_like
    entries: list[Any] = [wo_data.get("deliverable")]
    extra = wo_data.get("deliverables")
    if isinstance(extra, list):
        entries.extend(extra)
    paths: list[str] = []
    for entry in entries:
        raw = entry.get("path") if isinstance(entry, dict) else entry
        if not isinstance(raw, str) or not _is_path_like(raw):
            continue
        rel = raw.strip().replace("\\", "/")
        if rel and rel not in paths:
            paths.append(rel)
    return paths


def _contained_deliverable_file(ws: Path, rel_path: str, *, allow_dir: bool = False) -> Path | None:
    """Resolve *rel_path* inside *ws*, refusing traversal outside the workspace."""
    try:
        ws_resolved = Path(ws).resolve()
        candidate = (ws_resolved / rel_path).resolve()
        candidate.relative_to(ws_resolved)
    except (OSError, ValueError):
        return None
    if candidate.is_file() or (allow_dir and candidate.is_dir()):
        return candidate
    return None


def commit_feature_deliverable(
    workspace: Path | str,
    wo_id: str,
    wo_data: dict[str, Any],
) -> str | None:
    """Stage and commit completed product deliverable files into the product git repository.

    Ensures the product repository has an incremental, verifiable commit history
    reflecting each completed work order, rather than leaving deliverables untracked.
    """
    ws = Path(workspace).resolve()
    git_dir = ws / ".git"
    if not git_dir.exists():
        return None

    declared = _declared_deliverable_paths(wo_data)
    target_files: list[str] = []
    for rel_path in declared:
        target = _contained_deliverable_file(ws, rel_path)
        if target is not None and target.is_file():
            try:
                rel = str(target.relative_to(ws)).replace("\\", "/")
                target_files.append(rel)
            except ValueError:
                continue

    if not target_files:
        return None

    # Stage the deliverable files
    subprocess.run(
        ["git", "add", "--", *target_files],
        cwd=str(ws),
        check=False,
        capture_output=True,
    )

    # Check if there are staged changes relative to index
    status_proc = subprocess.run(
        ["git", "diff", "--cached", "--quiet"],
        cwd=str(ws),
        check=False,
        capture_output=True,
    )
    if status_proc.returncode == 0:
        return None

    title = str(wo_data.get("title", "")).strip() or f"complete {wo_id}"
    assigned = wo_data.get("assigned_agents") or []
    agent = str(assigned[0]) if assigned else "worker"
    milestone_id = str(wo_data.get("milestone_id", "")).strip()

    trailers = [
        f"Work-Order: {wo_id}",
        f"Delivered-By: {agent}",
    ]
    if milestone_id:
        trailers.append(f"Milestone: {milestone_id}")

    commit_msg = f"feat({wo_id}): {title}\n\n" + "\n".join(trailers) + "\n"

    env = dict(os.environ)
    env["GIT_AUTHOR_NAME"] = f"StackMind [{agent}]"
    env["GIT_AUTHOR_EMAIL"] = f"{agent}@stackmind.dev"
    env["GIT_COMMITTER_NAME"] = "StackMind Supervisor"
    env["GIT_COMMITTER_EMAIL"] = "supervisor@stackmind.dev"

    commit_proc = subprocess.run(
        ["git", "commit", "-m", commit_msg],
        cwd=str(ws),
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    if commit_proc.returncode != 0:
        return None

    sha_proc = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(ws),
        check=False,
        capture_output=True,
        text=True,
    )
    return sha_proc.stdout.strip() if sha_proc.returncode == 0 else None


def _current_contract_revision(ws: Path, wo_id: str) -> int:
    """Authoritative contract revision bound to *wo_id* (0 when none exists)."""
    contract_file = ws / ".sync" / "contracts" / f"{wo_id}.yaml"
    if not contract_file.is_file():
        return 0
    try:
        data = yaml.safe_load(contract_file.read_text(encoding="utf-8")) or {}
    except Exception:
        return 0
    rev = data.get("contract_revision") if isinstance(data, dict) else None
    return rev if isinstance(rev, int) else 0


def hash_deliverable_path(ws: Path, rel_path: str) -> str | None:
    """Return a deterministic SHA-256 digest for a non-empty file or directory deliverable inside *ws*."""
    resolved = _contained_deliverable_file(ws, rel_path, allow_dir=True)
    if resolved is None:
        return None
    from validators.kernel.work_order_ops import sha256_file

    if resolved.is_dir():
        dir_files = sorted(
            p for p in resolved.rglob("*")
            if p.is_file() and p.stat().st_size > 0
        )
        if not dir_files:
            return None
        import hashlib

        dir_h = hashlib.sha256()
        for df in dir_files:
            dir_h.update(df.relative_to(resolved).as_posix().encode("utf-8"))
            dir_h.update((sha256_file(df) or "").encode("utf-8"))
        return dir_h.hexdigest()
    if not resolved.is_file() or resolved.stat().st_size == 0:
        return None
    return sha256_file(resolved)


def completion_record_for(
    ws: Path, wo_id: str, wo_data: Any, timestamp: str,
) -> dict[str, Any]:
    """Build the authoritative completion record written at the archive boundary.

    The supervisor owns this record: it binds the completion to the exact work
    order revision and contract revision that ran, and records the trusted hash
    of every declared deliverable as it exists at completion time. A worker can
    never author this record, so downstream dependency evaluation can trust it.
    """
    existing = wo_data.get("completion") if isinstance(wo_data, dict) else None
    record: dict[str, Any] = dict(existing) if isinstance(existing, dict) else {
        "work_order_id": wo_id,
    }

    revision = wo_data.get("revision") if isinstance(wo_data, dict) else None
    record["work_order_id"] = wo_id
    record["verified_at_revision"] = revision if isinstance(revision, int) else 1
    record["verified_at_contract_revision"] = _current_contract_revision(ws, wo_id)

    hashes: dict[str, str] = {}
    missing_deliverables: list[str] = []
    for rel_path in _declared_deliverable_paths(wo_data):
        digest = hash_deliverable_path(ws, rel_path)
        if digest:
            hashes[rel_path] = digest
        else:
            missing_deliverables.append(rel_path)

    if missing_deliverables:
        record["missing_deliverables"] = missing_deliverables
    record["deliverable_hashes"] = hashes
    record["completed_at"] = timestamp
    return record


def archive_completed_work_orders(
    workspace: Path | str,
    completed_wo_ids: list[str] | None = None,
) -> list[str]:
    """Archive completed work orders from ACTIVE to COMPLETED and update INDEX.yaml/TREE.yaml.

    Returns the list of work order IDs that were successfully archived.
    """
    ws = Path(workspace).resolve()
    sync_dir = ws / ".sync"
    active_dir = sync_dir / "work-orders" / "ACTIVE"
    completed_dir = sync_dir / "work-orders" / "COMPLETED"
    index_file = sync_dir / "work-orders" / "INDEX.yaml"
    tree_file = sync_dir / "runtime" / "TREE.yaml"

    if not active_dir.is_dir():
        return []

    completed_dir.mkdir(parents=True, exist_ok=True)
    target_ids = set(completed_wo_ids or [])

    archived: list[str] = []
    now_iso = datetime.now(timezone.utc).isoformat()

    for wo_file in sorted(active_dir.glob("*.yaml")):
        wo_id = wo_file.stem
        try:
            wo_data = yaml.safe_load(wo_file.read_text(encoding="utf-8")) or {}
        except Exception:
            wo_data = {}

        is_completed = (
            wo_id in target_ids
            or str(wo_data.get("status", "")).upper() == "COMPLETED"
        )
        if not is_completed:
            continue

        wo_data["status"] = "COMPLETED"
        wo_data["updated"] = now_iso
        # Bind this completion to the revision that actually ran, and keep the
        # amendment that invalidated earlier evidence visible in the record
        # instead of letting a stale verification silently look current.
        stale = wo_data.get("evidence_stale")
        if isinstance(stale, dict) and stale:
            completion = wo_data.get("completion")
            if not isinstance(completion, dict):
                completion = {}
            completion["prior_evidence_invalidated"] = stale
            completion["verified_at_revision"] = wo_data.get("revision")
            contract_file = sync_dir / "contracts" / f"{wo_id}.yaml"
            if contract_file.is_file():
                try:
                    contract_data = yaml.safe_load(
                        contract_file.read_text(encoding="utf-8")
                    ) or {}
                    completion["verified_at_contract_revision"] = (
                        contract_data.get("contract_revision")
                        if isinstance(contract_data, dict) else None
                    )
                except Exception:
                    completion["verified_at_contract_revision"] = None
            completion["reverified_at"] = now_iso
            wo_data["completion"] = completion
            from validators.kernel.work_order_ops import (
                stale_requires_rework,
                stale_sources_resolved,
            )

            resolved, unresolved_reason = stale_sources_resolved(ws, stale)
            if resolved and stale_requires_rework(stale):
                # A rework-class invalidation (acceptance criteria, description,
                # deliverable, scope) is not satisfied by re-running the old
                # checks: it needs a lifecycle reopen. Archiving must not clear
                # it, or release would accept evidence the marker already
                # rejected.
                wo_data["evidence_stale"] = {
                    **stale,
                    "revalidation_blocked_reason": (
                        "invalidation may require code changes; reopen the work "
                        "order and complete the required rework"
                    ),
                }
            elif resolved:
                # Evidence is fresh for this revision again; the invalidation
                # stays visible in the completion record and the durable audit.
                wo_data.pop("evidence_stale", None)
            else:
                # An upstream advanced again while this work order was in
                # flight. Archiving must not bless evidence that no longer
                # applies: the marker survives, so release stays blocked until
                # the dependent is re-verified (or reopened) against it.
                wo_data["evidence_stale"] = {
                    **stale,
                    "revalidation_blocked_reason": unresolved_reason,
                }
        # Mandatory authoritative completion evidence: bound to this revision
        # and to the current deliverable bytes. Dependents are only satisfied
        # by a completion record carrying both.
        if not isinstance(wo_data.get("revision"), int):
            # The archive boundary is authoritative for the revision it
            # verified; a completion must never be bound to an absent revision.
            wo_data["revision"] = 1
        wo_data["completion"] = completion_record_for(ws, wo_id, wo_data, now_iso)

        target_file = completed_dir / wo_file.name
        from validators.kernel.io import durable_write_yaml
        durable_write_yaml(target_file, wo_data)
        try:
            wo_file.unlink()
        except OSError:
            pass
        archived.append(wo_id)

        # Create product repository commit for this completed deliverable
        try:
            commit_sha = commit_feature_deliverable(ws, wo_id, wo_data)
            if commit_sha:
                completion = wo_data.get("completion")
                if isinstance(completion, dict):
                    completion["product_commit_sha"] = commit_sha
                    durable_write_yaml(target_file, wo_data)
        except Exception:
            pass

    # Also include any target_ids that are already in completed_dir
    for target_id in target_ids:
        if (completed_dir / f"{target_id}.yaml").is_file() and target_id not in archived:
            archived.append(target_id)

    if not archived:
        return []

    # Update INDEX.yaml
    index_data: dict[str, Any] = {}
    if index_file.is_file():
        try:
            index_data = yaml.safe_load(index_file.read_text(encoding="utf-8")) or {}
            orders = index_data.get("orders", [])
            for o in orders:
                if isinstance(o, dict) and o.get("id") in archived:
                    o["status"] = "COMPLETED"
                    o["file"] = f"work-orders/COMPLETED/{o.get('id')}.yaml"
                    o["updated"] = now_iso
            index_data["total_active"] = sum(
                1 for o in orders if isinstance(o, dict) and str(o.get("status", "")).upper() == "ACTIVE"
            )
            index_data["total_completed"] = sum(
                1 for o in orders if isinstance(o, dict) and str(o.get("status", "")).upper() == "COMPLETED"
            )
            index_data["total_blocked"] = sum(
                1 for o in orders if isinstance(o, dict) and str(o.get("status", "")).upper() == "BLOCKED"
            )
            index_data["last_updated"] = now_iso
            durable_write_yaml(index_file, index_data)
        except Exception:
            pass

    # Update TREE.yaml
    try:
        from cli.init import ensure_canonical_tree
        tree_data = ensure_canonical_tree(ws)
        if "work_orders" in tree_data and isinstance(tree_data["work_orders"], dict):
            if index_file.is_file():
                tree_data["work_orders"]["total_active"] = index_data.get("total_active", 0)
                tree_data["work_orders"]["total_completed"] = index_data.get("total_completed", 0)
                tree_data["work_orders"]["total_blocked"] = index_data.get("total_blocked", 0)
        if "agents" in tree_data and isinstance(tree_data["agents"], dict):
            archived_set = set(archived)
            for _agent_name, agent_info in tree_data["agents"].items():
                if isinstance(agent_info, dict) and "assigned_work_orders" in agent_info:
                    assigned = agent_info["assigned_work_orders"]
                    if isinstance(assigned, list):
                        agent_info["assigned_work_orders"] = [
                            w for w in assigned if w not in archived_set
                        ]
        tree_data["last_updated"] = now_iso
        durable_write_yaml(tree_file, tree_data)
    except Exception:
        pass

    try:
        from validators.harness.runner import HarnessRunner
        HarnessRunner._sync_index_and_tree_yaml(ws)
    except Exception:
        pass

    if archived:
        try:
            from validators.kernel.sync_git import commit_sync_governance
            commit_sync_governance(
                ws,
                f"chore(governance): archive completed work orders: {', '.join(archived)}",
                author="supervisor",
            )
        except Exception:
            pass

    return archived

def archive_blocked_work_orders(
    workspace: Path | str,
    blocked_wo_ids: list[str] | None = None,
) -> list[str]:
    """Archive blocked/failed/terminal work orders from ACTIVE to BLOCKED and update INDEX.yaml/TREE.yaml.

    Returns the list of work order IDs that were successfully archived.
    """
    ws = Path(workspace).resolve()
    sync_dir = ws / ".sync"
    active_dir = sync_dir / "work-orders" / "ACTIVE"
    blocked_dir = sync_dir / "work-orders" / "BLOCKED"
    index_file = sync_dir / "work-orders" / "INDEX.yaml"
    tree_file = sync_dir / "runtime" / "TREE.yaml"

    if not active_dir.is_dir():
        return []

    blocked_dir.mkdir(parents=True, exist_ok=True)
    target_ids = set(blocked_wo_ids or [])

    archived: list[str] = []
    now_iso = datetime.now(timezone.utc).isoformat()

    archived_status_map: dict[str, str] = {}
    for wo_file in sorted(active_dir.glob("*.yaml")):
        wo_id = wo_file.stem
        try:
            wo_data = yaml.safe_load(wo_file.read_text(encoding="utf-8")) or {}
        except Exception:
            wo_data = {}

        st = str(wo_data.get("status", "")).upper()
        is_blocked = (
            wo_id in target_ids
            or st in ("BLOCKED", "FAILED", "CANCELLED")
        )
        if not is_blocked:
            continue

        if not wo_data.get("status") or str(wo_data.get("status", "")).upper() == "ACTIVE":
            wo_data["status"] = "BLOCKED"
        archived_status_map[wo_id] = str(wo_data.get("status") or "BLOCKED").upper()
        wo_data["updated"] = now_iso
        target_file = blocked_dir / wo_file.name
        from validators.kernel.io import durable_write_yaml
        durable_write_yaml(target_file, wo_data)
        try:
            wo_file.unlink()
        except OSError:
            pass
        archived.append(wo_id)

    for target_id in target_ids:
        b_target = blocked_dir / f"{target_id}.yaml"
        if b_target.is_file():
            if target_id not in archived:
                archived.append(target_id)
            if target_id not in archived_status_map:
                try:
                    b_data = yaml.safe_load(b_target.read_text(encoding="utf-8")) or {}
                    archived_status_map[target_id] = str(b_data.get("status") or "BLOCKED").upper()
                except Exception:
                    archived_status_map[target_id] = "BLOCKED"

    if not archived:
        return []

    # Update INDEX.yaml
    index_data: dict[str, Any] = {}
    if index_file.is_file():
        try:
            index_data = yaml.safe_load(index_file.read_text(encoding="utf-8")) or {}
            orders = index_data.get("orders", [])
            for o in orders:
                if isinstance(o, dict) and o.get("id") in archived:
                    o["status"] = archived_status_map.get(o.get("id"), "BLOCKED")
                    o["file"] = f"work-orders/BLOCKED/{o.get('id')}.yaml"
                    o["updated"] = now_iso
            index_data["total_active"] = sum(
                1 for o in orders if isinstance(o, dict) and str(o.get("status", "")).upper() == "ACTIVE"
            )
            index_data["total_completed"] = sum(
                1 for o in orders if isinstance(o, dict) and str(o.get("status", "")).upper() == "COMPLETED"
            )
            index_data["total_blocked"] = sum(
                1 for o in orders if isinstance(o, dict) and str(o.get("status", "")).upper() == "BLOCKED"
            )
            index_data["last_updated"] = now_iso
            durable_write_yaml(index_file, index_data)
        except Exception:
            pass

    # Update TREE.yaml
    try:
        from cli.init import ensure_canonical_tree
        tree_data = ensure_canonical_tree(ws)
        if "work_orders" in tree_data and isinstance(tree_data["work_orders"], dict):
            if index_file.is_file():
                tree_data["work_orders"]["total_active"] = index_data.get("total_active", 0)
                tree_data["work_orders"]["total_completed"] = index_data.get("total_completed", 0)
                tree_data["work_orders"]["total_blocked"] = index_data.get("total_blocked", 0)
        if "agents" in tree_data and isinstance(tree_data["agents"], dict):
            archived_set = set(archived)
            for _agent_name, agent_info in tree_data["agents"].items():
                if isinstance(agent_info, dict) and "assigned_work_orders" in agent_info:
                    assigned = agent_info["assigned_work_orders"]
                    if isinstance(assigned, list):
                        agent_info["assigned_work_orders"] = [
                            w for w in assigned if w not in archived_set
                        ]
        tree_data["last_updated"] = now_iso
        durable_write_yaml(tree_file, tree_data)
    except Exception:
        pass

    try:
        from validators.harness.runner import HarnessRunner
        HarnessRunner._sync_index_and_tree_yaml(ws)
    except Exception:
        pass

    return archived


def _agent_for_operation(
    op: dict[str, Any], wo_agent_map: dict[str, str],
) -> str | None:
    """Resolve canonical lowercase TREE agent key for a live operation record."""
    ag = str(op.get("agent_id") or "").strip().lower()
    if ag:
        return ag
    wo = str(op.get("work_order_id") or "").strip()
    if wo and wo in wo_agent_map:
        return wo_agent_map[wo]
    role = str(op.get("role") or "").strip().lower()
    if not role:
        return None
    if role in ("architecture", "architect", "claude"):
        return "claude"
    if role in ("qa", "q/a", "validation", "gemma"):
        return "gemma"
    if role in ("gitops", "release", "local-llm"):
        return "local-llm"
    if role in ("opencode", "agy"):
        return role
    if role in ("backend", "frontend", "developer", "codex", "engineer", "worker"):
        return "codex"
    return None


def validate_projection_invariants(
    workspace: Path | str,
    state: Any,
    tree_data: dict[str, Any] | None = None,
    *,
    registry: Any | None = None,
    index_counts: dict[str, int] | None = None,
    live_operations: list[dict[str, Any]] | None = None,
    lookup_error: str | None = None,
    snapshot_age_seconds: float | None = None,
    ttl_seconds: float | None = None,
) -> dict[str, Any]:
    """Validate TREE/RunState/INDEX consistency against canonical work-order buckets."""
    ws = Path(workspace).resolve()
    wo_dir = ws / ".sync" / "work-orders"
    tree_file = ws / ".sync" / "runtime" / "TREE.yaml"
    index_file = wo_dir / "INDEX.yaml"

    reg = registry if registry is not None else scan_canonical_work_orders(ws)
    if tree_data is None and tree_file.is_file():
        try:
            loaded_tree = yaml.safe_load(tree_file.read_text(encoding="utf-8"))
            tree_data = loaded_tree if isinstance(loaded_tree, dict) else {}
        except Exception as exc:
            tree_data = {}
            logger.debug("Unreadable TREE.yaml during invariant check (%s): %s", tree_file, exc)
    tree_dict = tree_data if isinstance(tree_data, dict) else {}

    idx_map = dict(index_counts or {})
    if not idx_map and index_file.is_file():
        try:
            loaded_idx = yaml.safe_load(index_file.read_text(encoding="utf-8"))
            if isinstance(loaded_idx, dict):
                for key in ("total_active", "total_completed", "total_blocked", "total_cancelled"):
                    if isinstance(loaded_idx.get(key), int):
                        idx_map[key] = loaded_idx[key]
        except Exception:
            pass

    violations: list[str] = []
    warnings: list[str] = []

    if reg.duplicates:
        dup_desc = {k: sorted(v) for k, v in sorted(reg.duplicates.items())}
        violations.append(f"cross_bucket_duplicates:{dup_desc}")
    if getattr(reg, "mismatches", None):
        mm_desc = {k: list(v) for k, v in sorted(reg.mismatches.items())}
        violations.append(f"filename_id_mismatches:{mm_desc}")

    agents_sec = tree_dict.get("agents") or {}
    if isinstance(agents_sec, dict):
        for ag_name, ag_info in agents_sec.items():
            if not isinstance(ag_info, dict):
                continue
            for wid in (ag_info.get("assigned_work_orders") or []):
                wo_id = str(wid)
                if reg.is_terminal(wo_id):
                    violations.append(f"terminal_wo_assigned:{ag_name}:{wo_id}")
                elif reg.all_ids and wo_id not in reg.all_ids:
                    violations.append(f"phantom_wo_assigned:{ag_name}:{wo_id}")

    op_wo_claims: dict[str, set[str]] = {}
    for op in (live_operations or []):
        if not isinstance(op, dict):
            continue
        if str(op.get("status") or "").upper() in {
            "COMPLETED",
            "FAILED",
            "CANCELLED",
            "CANCELED",
            "TIMED_OUT",
            "BLOCKED",
        }:
            continue
        wo_id = str(op.get("work_order_id") or "").strip()
        op_id = str(op.get("operation_id") or "").strip()
        if wo_id and reg.is_terminal(wo_id):
            violations.append(f"terminal_wo_live_op:{op_id or '?'}:{wo_id}")
        if op_id and wo_id:
            op_wo_claims.setdefault(op_id, set()).add(wo_id)
    for op_id, claimed in sorted(op_wo_claims.items()):
        if len(claimed) > 1:
            violations.append(f"multi_wo_live_op:{op_id}:{sorted(claimed)}")

    for wid in (getattr(state, "worker_wo_ids", None) or []):
        wo_id = str(wid)
        if reg.is_terminal(wo_id):
            warnings.append(f"terminal_worker_wo_in_run_state:{wo_id}")
        elif reg.all_ids and wo_id not in reg.all_ids:
            warnings.append(f"phantom_worker_wo_in_run_state:{wo_id}")

    bucket_map = (
        ("total_active", "ACTIVE"),
        ("total_completed", "COMPLETED"),
        ("total_blocked", "BLOCKED"),
    )
    wo_sec = tree_dict.get("work_orders") or {}
    for key, bucket in bucket_map:
        if not (wo_dir / bucket).is_dir():
            continue
        canonical_count = reg.bucket_counts.get(bucket, 0)
        if key in idx_map and idx_map[key] != canonical_count:
            warnings.append(f"index_mismatch:{key}:index={idx_map[key]}!=bucket={canonical_count}")
        if (
            (canonical_count > 0 or bucket == "ACTIVE")
            and isinstance(wo_sec, dict)
            and key in wo_sec
            and wo_sec[key] != canonical_count
        ):
            violations.append(f"tree_bucket_mismatch:{key}:tree={wo_sec[key]}!=bucket={canonical_count}")

    effective_ttl = ttl_seconds if ttl_seconds is not None else _live_op_ttl_seconds()
    if lookup_error:
        within_ttl = snapshot_age_seconds is not None and snapshot_age_seconds <= effective_ttl
        tag = "cached_live_operation_lookup" if within_ttl else "stale_live_operation_lookup"
        warnings.append(f"{tag}:{lookup_error}")

    return {
        "ok": len(violations) == 0,
        "projection_version": PROJECTION_VERSION,
        "violations": violations,
        "warnings": warnings,
        "index_mismatch": any(w.startswith("index_mismatch:") for w in warnings),
        "cross_bucket_duplicates": {k: list(v) for k, v in sorted(reg.duplicates.items())},
        "bucket_counts": dict(reg.bucket_counts),
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


def sync_tree_from_run_state(
    workspace: Path | str,
    state: Any,
    *,
    active_op: dict[str, Any] | None = None,
    live_operations: list[dict[str, Any]] | None = None,
    snapshot_age_seconds: float | None = None,
    lookup_error: str | None = None,
) -> bool:
    """Project authoritative RunState phase, canonical bucket counts, and blockers onto TREE.yaml."""
    if state is None:
        return True
    ws = Path(workspace).resolve()
    wo_dir = ws / ".sync" / "work-orders"
    tree_file = ws / ".sync" / "runtime" / "TREE.yaml"
    index_file = wo_dir / "INDEX.yaml"
    run_id = getattr(state, "run_id", "?")
    try:
        from cli.init import ensure_canonical_tree
        from validators.kernel.io import durable_write_yaml

        tree_data = ensure_canonical_tree(ws)
        reg = scan_canonical_work_orders(ws)
        now_iso = datetime.now(timezone.utc).isoformat()
        phase_obj = getattr(state, "phase", None)
        phase_val = phase_obj.value if hasattr(phase_obj, "value") else str(phase_obj or "ACTIVE")
        phase_upper = phase_val.upper()

        tree_data["current_phase"] = phase_val
        if phase_upper in ("BLOCKED", "FAILED", "WAITING_FOR_HUMAN"):
            tree_data["phase_status"] = "BLOCKED"
        elif phase_upper in ("COMPLETE", "COMPLETED", "PROJECT_COMPLETE"):
            tree_data["phase_status"] = "COMPLETE"
        elif phase_upper in ("PLANNING", "PLAN_PROPOSED", "AWAITING_APPROVAL"):
            tree_data["phase_status"] = "PLANNING"
        elif phase_upper == "INIT":
            tree_data["phase_status"] = "INIT"
        else:
            tree_data["phase_status"] = "ACTIVE"
        tree_data["last_updated"] = now_iso

        has_active_dir = (wo_dir / "ACTIVE").is_dir()
        has_completed_dir = (wo_dir / "COMPLETED").is_dir()
        has_blocked_dir = (wo_dir / "BLOCKED").is_dir()
        has_cancelled_dir = (wo_dir / "CANCELLED").is_dir()

        terminal_ids = set(reg.completed_ids) | set(reg.cancelled_ids)
        has_completed_files = reg.bucket_counts.get("COMPLETED", 0) > 0
        has_blocked_files = reg.bucket_counts.get("BLOCKED", 0) > 0
        state_completed = [
            str(w) for w in (getattr(state, "completed_wo_ids", None) or [])
            if reg.status_of(str(w)) not in ("ACTIVE", "BLOCKED", "CANCELLED")
        ]
        completed_ids = (
            list(reg.completed_ids)
            if has_completed_files
            else list(dict.fromkeys([*reg.completed_ids, *state_completed]))
        )
        completed_or_terminal = set(completed_ids) | terminal_ids
        state_blocked = [
            str(w) for w in dict.fromkeys(str(w) for w in (getattr(state, "blocked_wo_ids", None) or []))
            if w not in completed_or_terminal
        ]
        blocked_ids = (
            [str(w) for w in reg.blocked_ids if str(w) not in completed_or_terminal]
            if has_blocked_files
            else state_blocked
        )

        idx_counts: dict[str, int] = {}
        if index_file.is_file():
            try:
                loaded_idx = yaml.safe_load(index_file.read_text(encoding="utf-8"))
                if isinstance(loaded_idx, dict):
                    for key in ("total_active", "total_completed", "total_blocked", "total_cancelled"):
                        if isinstance(loaded_idx.get(key), int):
                            idx_counts[key] = loaded_idx[key]
            except Exception as exc:
                logger.warning(
                    "TREE projection INDEX read warning run_id=%s path=%s projection_version=%s cause=%s",
                    run_id,
                    index_file,
                    PROJECTION_VERSION,
                    exc,
                )

        wo_sec = tree_data.setdefault("work_orders", {})
        if isinstance(wo_sec, dict):
            worker_ids = [
                str(w) for w in (getattr(state, "worker_wo_ids", None) or [])
                if str(w) not in completed_or_terminal
            ]
            # Canonical bucket counts are authoritative when bucket files/dirs exist (never max() stale INDEX.yaml).
            wo_sec["total_active"] = reg.bucket_counts["ACTIVE"] if has_active_dir else len(worker_ids)
            wo_sec["total_completed"] = reg.bucket_counts["COMPLETED"] if has_completed_files else len(completed_ids)
            wo_sec["total_blocked"] = reg.bucket_counts["BLOCKED"] if has_blocked_files else len(blocked_ids)
            if has_cancelled_dir or reg.bucket_counts.get("CANCELLED", 0):
                wo_sec["total_cancelled"] = reg.bucket_counts["CANCELLED"]

        ttl = _live_op_ttl_seconds()
        lookup_failed = bool(lookup_error)
        snapshot_within_ttl = snapshot_age_seconds is not None and snapshot_age_seconds <= ttl
        lookup_expired = lookup_failed and not snapshot_within_ttl

        agents_sec = tree_data.setdefault("agents", {})
        if isinstance(agents_sec, dict):
            running_by_agent: dict[str, list[str]] = {}
            wo_agent_map: dict[str, str] = {}
            for bucket in ("ACTIVE", "BLOCKED", "COMPLETED", "CANCELLED"):
                b_dir = wo_dir / bucket
                if b_dir.is_dir():
                    for wf in b_dir.glob("*.yaml"):
                        try:
                            wdata = yaml.safe_load(wf.read_text(encoding="utf-8")) or {}
                            if isinstance(wdata, dict):
                                wid = str(wdata.get("id") or wf.stem)
                                ags = wdata.get("assigned_agents") or []
                                if isinstance(ags, list) and ags:
                                    wo_agent_map[wid] = str(ags[0]).strip().lower()
                        except Exception as exc:
                            logger.debug("Skipping unreadable work order %s during TREE projection: %s", wf, exc)

            exec_wo = getattr(state, "executing_wo_id", None)
            if exec_wo and str(exec_wo) not in completed_or_terminal:
                ag = wo_agent_map.get(str(exec_wo), "codex")
                running_by_agent.setdefault(ag, []).append(str(exec_wo))
            for qa_wo in (getattr(state, "qa_review_operations", None) or {}):
                if str(qa_wo) not in completed_or_terminal:
                    running_by_agent.setdefault("gemma", []).append(str(qa_wo))
            if getattr(state, "gitops_operation_id", None) and getattr(state, "gitops_wo_id", None):
                git_wo = str(state.gitops_wo_id)
                if git_wo not in completed_or_terminal:
                    running_by_agent.setdefault("local-llm", []).append(git_wo)
            live_active_agents: set[str] = set()
            ops_to_project: list[dict[str, Any]] = []
            if not lookup_expired and isinstance(live_operations, list):
                ops_to_project.extend(op for op in live_operations if isinstance(op, dict))
            if not lookup_expired and isinstance(active_op, dict):
                ops_to_project.append(active_op)
            terminal_op_states = {"COMPLETED", "FAILED", "CANCELLED", "CANCELED", "TIMED_OUT", "BLOCKED"}
            for op in ops_to_project:
                if str(op.get("status") or "").upper() in terminal_op_states:
                    continue
                wo = str(op.get("work_order_id") or "").strip()
                if wo and wo in completed_or_terminal:
                    continue
                ag = _agent_for_operation(op, wo_agent_map)
                if not ag:
                    continue
                live_active_agents.add(ag)
                running_by_agent.setdefault(ag, [])
                if wo and wo not in running_by_agent[ag]:
                    running_by_agent[ag].append(wo)

            arch_running = (
                phase_upper in (
                    "PLANNING",
                    "AUTHORING",
                    "ARCHITECT_REPAIR",
                    "ARCHITECT_RECOVERY_DECISION",
                    "FINAL_REVIEW",
                )
                or any(
                    bool(getattr(state, attr, None))
                    for attr in (
                        "planning_operation_id",
                        "authoring_operation_id",
                        "architect_repair_operation_id",
                        "recovery_decision_operation_id",
                        "final_review_operation_id",
                    )
                )
            )

            worker_blockers = getattr(state, "worker_blockers", None) or {}
            if not isinstance(worker_blockers, dict):
                worker_blockers = {}
            canonical_blockers: list[str] = []
            blockers_by_agent: dict[str, list[str]] = {}
            for b_wo in blocked_ids:
                ev = worker_blockers.get(b_wo, {})
                msg = ""
                if isinstance(ev, dict):
                    code = str(ev.get("failure_code") or "").strip()
                    detail = str(ev.get("canonical_message") or ev.get("reason") or "").strip()
                    msg = f"{b_wo}: {code} {detail}".strip() if code or detail else b_wo
                else:
                    msg = f"{b_wo}: {ev}".strip() if ev else b_wo
                if msg and msg not in canonical_blockers:
                    canonical_blockers.append(msg[:200])
                owner_ag = wo_agent_map.get(b_wo, "codex")
                blockers_by_agent.setdefault(owner_ag, []).append(msg[:200])

            for ag_name, ag_info in agents_sec.items():
                if not isinstance(ag_info, dict):
                    continue
                ag_low = str(ag_name).lower()
                was_active = str(ag_info.get("status") or "").lower() == "active"
                active_wos = list(running_by_agent.get(ag_low, []))
                preserve_stale_cached = (
                    lookup_failed
                    and snapshot_within_ttl
                    and was_active
                )
                if preserve_stale_cached and not active_wos:
                    active_wos = [
                        str(w) for w in (ag_info.get("assigned_work_orders") or [])
                        if str(w) not in completed_or_terminal
                    ]
                ag_info["assigned_work_orders"] = list(active_wos)
                if ag_low in ("claude", "architecture"):
                    ag_info["blockers"] = list(canonical_blockers)
                else:
                    ag_info["blockers"] = list(blockers_by_agent.get(ag_low, []))

                if active_wos:
                    ag_info["status"] = "active"
                    ag_info["last_task"] = f"Executing {', '.join(active_wos)}"
                    ag_info["freshness"] = "cached_stale" if lookup_failed else "live"
                elif ag_low in live_active_agents or preserve_stale_cached:
                    ag_info["status"] = "active"
                    if not str(ag_info.get("last_task") or "").startswith("Executing "):
                        ag_info["last_task"] = f"Executing in phase {phase_val}"
                    ag_info["freshness"] = "cached_stale" if lookup_failed else "live"
                elif ag_low in ("claude", "architecture") and arch_running:
                    ag_info["status"] = "active"
                    ag_info["last_task"] = f"Phase {phase_val}"
                    ag_info["freshness"] = "live"
                elif lookup_expired and was_active:
                    ag_info["status"] = "idle"
                    ag_info["assigned_work_orders"] = []
                    ag_info["freshness"] = "stale_unknown"
                    ag_info["last_task"] = "unknown/stale (live operation lookup expired)"
                elif ag_info["blockers"] and (ag_low in blockers_by_agent or phase_upper in ("BLOCKED", "FAILED", "WAITING_FOR_HUMAN")):
                    ag_info["status"] = "blocked"
                    ag_info["last_task"] = f"Phase {phase_val} ({len(completed_ids)} completed, {len(blocked_ids)} blocked)"
                    ag_info["freshness"] = "live"
                elif ag_low in ("claude", "architecture") and phase_upper in ("BLOCKED", "FAILED", "WAITING_FOR_HUMAN"):
                    ag_info["status"] = "blocked"
                    ag_info["last_task"] = f"Phase {phase_val} ({len(completed_ids)} completed, {len(blocked_ids)} blocked)"
                    ag_info["freshness"] = "live"
                else:
                    was_running = str(ag_info.get("status") or "").lower() in ("active", "running") or str(ag_info.get("last_task") or "").startswith("Executing ")
                    ag_info["status"] = "idle"
                    ag_info["freshness"] = "live"
                    if completed_ids or blocked_ids or was_running or phase_upper in ("COMPLETE", "COMPLETED", "PROJECT_COMPLETE"):
                        ag_info["last_task"] = f"Phase {phase_val} ({len(completed_ids)} completed, {len(blocked_ids)} blocked)"

        health = validate_projection_invariants(
            ws,
            state,
            tree_data,
            registry=reg,
            index_counts=idx_counts,
            live_operations=None if lookup_expired else live_operations,
            lookup_error=lookup_error,
            snapshot_age_seconds=snapshot_age_seconds,
            ttl_seconds=ttl,
        )
        primary_blocker: dict[str, Any] | None = None
        wb_map = getattr(state, "worker_blockers", None) or {}
        if not isinstance(wb_map, dict):
            wb_map = {}
        agent_owner_lookup = wo_agent_map if isinstance(agents_sec, dict) else {}
        if blocked_ids:
            b_wo = blocked_ids[0]
            ev = wb_map.get(b_wo, {}) if isinstance(wb_map.get(b_wo), dict) else {}
            live_for_wo = next(
                (op for op in (live_operations or ()) if isinstance(op, dict) and str(op.get("work_order_id") or "") == b_wo),
                None,
            )
            primary_blocker = {
                "owner": agent_owner_lookup.get(b_wo, "codex"),
                "wo_id": b_wo,
                "operation_id": ev.get("operation_id") or (live_for_wo.get("operation_id") if live_for_wo else None),
                "age": snapshot_age_seconds if snapshot_age_seconds is not None else 0.0,
                "next_action": ev.get("resolution") or "Run Architect recovery or unblock work order",
                "failure_code": ev.get("failure_code") or "WORK_ORDER_BLOCKED",
            }
        elif getattr(state, "error", None) or phase_upper in ("BLOCKED", "FAILED", "WAITING_FOR_HUMAN", "AWAITING_APPROVAL"):
            primary_blocker = {
                "owner": "architecture" if phase_upper in ("AWAITING_APPROVAL", "WAITING_FOR_HUMAN") else "supervisor",
                "wo_id": getattr(state, "recovery_wo_id", None) or getattr(state, "planning_wo_id", None) or "-",
                "operation_id": next((op.get("operation_id") for op in (live_operations or ()) if isinstance(op, dict) and op.get("operation_id")), None),
                "age": snapshot_age_seconds if snapshot_age_seconds is not None else 0.0,
                "next_action": ":resume" if phase_upper in ("BLOCKED", "WAITING_FOR_HUMAN") else (":approve" if phase_upper == "AWAITING_APPROVAL" else "Inspect state.error"),
                "failure_code": phase_upper,
            }
        tree_data["canonical_blocker"] = primary_blocker
        tree_data["progress"] = {
            "phase": phase_val,
            "completed_count": int(wo_sec.get("total_completed", len(completed_ids))),
            "active_count": int(wo_sec.get("total_active", len(worker_ids))),
            "blocked_count": int(wo_sec.get("total_blocked", len(blocked_ids))),
            "pending_user_prompts": len(getattr(state, "pending_user_queue", []) or []),
        }
        tree_data["budget"] = {
            "remaining": int(getattr(state, "global_turn_budget", 0) or 0),
            "initial": int(getattr(state, "initial_turn_budget", 0) or 0),
            "cap": int(getattr(state, "budget_cap", 0) or 0),
            "protected_verification_reserve": int(getattr(state, "protected_verification_reserve", 0) or 0),
            "stage_allocations": dict(getattr(state, "stage_allocations", {}) or {}),
            "stage_remaining": dict(getattr(state, "stage_remaining", {}) or {}),
            "estimate": dict(getattr(state, "budget_estimate", {}) or {}),
            "exhausted": bool(getattr(state, "budget_exhausted", False)),
        }
        tree_data["projection_version"] = PROJECTION_VERSION
        tree_data["projection_health"] = health
        for cause in [*health.get("violations", []), *health.get("warnings", [])]:
            logger.warning(
                "TREE projection diagnostic run_id=%s path=%s projection_version=%s cause=%s",
                run_id,
                tree_file,
                PROJECTION_VERSION,
                cause,
            )

        durable_write_yaml(tree_file, tree_data)
        return True
    except Exception as exc:
        logger.warning(
            "Failed to project RunState run_id=%s path=%s projection_version=%s cause=%s",
            run_id,
            tree_file,
            PROJECTION_VERSION,
            exc,
            exc_info=True,
        )
        return False


__all__ = [
    "LIVE_OP_LOOKUP_TTL_SECONDS",
    "PROJECTION_VERSION",
    "archive_blocked_work_orders",
    "archive_completed_work_orders",
    "commit_feature_deliverable",
    "create_gitops_commit",
    "format_release_commit_message",
    "sync_tree_from_run_state",
    "validate_projection_invariants",
]
