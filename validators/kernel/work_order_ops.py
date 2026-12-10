"""Work-order dependency freshness and durable operation journaling.

Two responsibilities live here, both deliberately independent of the tool
gateway so they can be exercised directly:

1. **Dependency freshness.** The authoritative dependency model is the
   ``dependencies`` list on each work-order YAML record. When an upstream work
   order is amended or reopened, every work order that reaches it through that
   edge - directly or transitively - has its *current* evidence invalidated while
   its historical completion record is preserved verbatim.

2. **Recoverable operation journal.** A consequential work-order mutation
   records its intent (stable ``op_id``, expected revision, target revision,
   payload hash) durably *before* the authoritative write. The append-only JSONL
   audit is then written after the mutation. A pending journal record therefore
   means "either the mutation did not land, or it landed and the audit did not" -
   both are reconcilable after a restart, and neither is silently treated as
   applied.

What this is not: true multi-file atomic transactions. The work order file, the
INDEX/TREE copies, the audit log, and dependent records are separate files. The
protocol below bounds the window in which they can disagree and makes every such
window observable and repairable; it does not make the set atomic.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import posixpath
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

import yaml

from validators.kernel.io import durable_write_text, durable_write_yaml

logger = logging.getLogger("stackmind.work_order_ops")

WORK_ORDER_BUCKETS = ("ACTIVE", "BLOCKED", "COMPLETED")
ALL_WORK_ORDER_BUCKETS = ("ACTIVE", "BLOCKED", "COMPLETED", "CANCELLED")
AUDIT_REL = Path(".sync") / "reports" / "work_order_amendments.jsonl"
JOURNAL_REL = Path(".sync") / "runtime" / "work-order-ops"

#: Bounds keep recovery cheap and observable even if a journal grows unbounded
#: through repeated crashes. The JSONL audit is the unbounded history.
MAX_JOURNAL_RECORDS = 500
JOURNAL_KEEP_FINALIZED = 200
MAX_AUDIT_SCAN_BYTES = 8 * 1024 * 1024

#: Fields whose change means a downstream implementation may need rework, not
#: merely re-verification.
CODE_AFFECTING_FIELDS = frozenset({
    "deliverable",
    "deliverables",
    "dependencies",
    "scope",
    "implementation_estimate",
    "requirement_refs",
    "constraints",
    "instructions",
    "gate_conditions",
    # Requirement statements, not verification metadata: a change here can
    # demand behaviour the dependent's existing tests never exercise, so
    # re-verification alone cannot establish compatibility.
    "description",
    "acceptance_criteria",
})

#: Evidence-invalidating fields whose change only alters which checks exist.
#: Re-running the declared checks is sufficient (revalidation), because the
#: runtime executes the test plan rather than trusting a caller's claim.
REVALIDATION_SAFE_FIELDS = frozenset({"test_plan"})

_RESOLVED_STATUSES = frozenset({"applied", "abandoned", "superseded", "rejected"})
_PENDING_STATUSES = frozenset({"pending"})


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clip(value: Any, limit: int = 500) -> str:
    text = str(value if value is not None else "")
    return text.replace("\r", " ").replace("\n", " ").strip()[:limit]


def _normalize_newlines(payload: bytes) -> bytes:
    # Text-mode writes translate \\n to \\r\\n on Windows; hashes must be
    # comparable across platforms and write paths.
    return payload.replace(b"\r\n", b"\n")


def sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(_normalize_newlines(payload)).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def sha256_file(path: Path) -> str | None:
    try:
        return sha256_bytes(Path(path).read_bytes())
    except OSError:
        return None


@dataclass(frozen=True)
class WorkOrderRef:
    wo_id: str
    bucket: str
    revision: int
    dependencies: tuple[str, ...]
    data: dict[str, Any]
    path: Path


@dataclass(frozen=True)
class Dependent:
    wo_id: str
    bucket: str
    depth: int
    via: str


# ── Work-order discovery ─────────────────────────────────────────────────


def _wo_path(root: Path, wo_id: str, bucket: str) -> Path:
    return Path(root) / ".sync" / "work-orders" / bucket / f"{wo_id}.yaml"


def load_work_order(root: Path, wo_id: str) -> WorkOrderRef | None:
    """Return the single on-disk record for ``wo_id`` from the canonical buckets."""
    for bucket in WORK_ORDER_BUCKETS:
        path = _wo_path(root, wo_id, bucket)
        if not path.is_file():
            continue
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        revision = data.get("revision", 1)
        if not isinstance(revision, int) or revision < 1:
            revision = 1
        deps = data.get("dependencies")
        dependencies = tuple(
            str(d).strip() for d in deps if str(d).strip()
        ) if isinstance(deps, list) else ()
        return WorkOrderRef(
            wo_id=wo_id,
            bucket=bucket,
            revision=revision,
            dependencies=dependencies,
            data=dict(data),
            path=path,
        )
    return None


def load_all_work_orders(root: Path) -> dict[str, WorkOrderRef]:
    """Deterministic snapshot of every work order across all buckets."""
    records: dict[str, WorkOrderRef] = {}
    seen: set[str] = set()
    for bucket in WORK_ORDER_BUCKETS:
        bucket_dir = Path(root) / ".sync" / "work-orders" / bucket
        if not bucket_dir.is_dir():
            continue
        for wo_file in sorted(bucket_dir.glob("*.yaml")):
            wo_id = wo_file.stem
            if wo_id in seen:
                continue
            ref = load_work_order(root, wo_id)
            if ref is None:
                continue
            seen.add(wo_id)
            records[wo_id] = ref
    return records


def dependency_graph(root: Path) -> dict[str, tuple[str, ...]]:
    """Reverse-indexed dependency graph using only the declared dependency model."""
    return {wo_id: ref.dependencies for wo_id, ref in load_all_work_orders(root).items()}


def transitive_dependents(
    root: Path, wo_id: str, *, max_nodes: int = 500,
) -> list[Dependent]:
    """Every work order that transitively depends on ``wo_id``.

    Traversal is breadth-first over reverse edges, with a deterministic
    ``(depth, id)`` ordering and cycle protection. ``via`` names the immediate
    upstream that first reached the dependent, which is what the audit records.
    """
    records = load_all_work_orders(root)
    reverse: dict[str, list[str]] = {}
    for dependent_id, ref in records.items():
        for dep in ref.dependencies:
            if dep in records and dep != dependent_id:
                reverse.setdefault(dep, []).append(dependent_id)
    for values in reverse.values():
        values.sort()

    results: list[Dependent] = []
    visited: set[str] = {wo_id}
    queue: list[tuple[str, int]] = [(wo_id, 0)]
    index = 0
    while index < len(queue) and len(results) < max_nodes:
        current, depth = queue[index]
        index += 1
        for dependent_id in reverse.get(current, ()):
            if dependent_id in visited:
                continue
            visited.add(dependent_id)
            ref = records[dependent_id]
            results.append(
                Dependent(
                    wo_id=dependent_id,
                    bucket=ref.bucket,
                    depth=depth + 1,
                    via=current,
                )
            )
            queue.append((dependent_id, depth + 1))
    results.sort(key=lambda item: (item.depth, item.wo_id))
    return results


# ── Evidence invalidation ────────────────────────────────────────────────


def _marker_sources(existing: Any) -> list[dict[str, Any]]:
    if not isinstance(existing, dict):
        return []
    raw = existing.get("sources")
    if not isinstance(raw, list):
        return []
    return [dict(item) for item in raw if isinstance(item, dict)]


def _source_key(source: dict[str, Any]) -> tuple[str, int]:
    upstream = source.get("upstream_work_order")
    revision = source.get("upstream_revision")
    return (
        str(upstream) if upstream is not None else "",
        int(revision) if isinstance(revision, int) else 0,
    )


def mark_dependents_stale(
    root: Path,
    *,
    upstream_id: str,
    upstream_revision: int,
    reason: str,
    fields: Iterable[str],
    actor: str,
    upstream_contract_revision: int | None = None,
) -> dict[str, list[str]]:
    """Invalidate current evidence for every transitive dependent.

    Historical completion records are preserved untouched (``status``,
    ``completed_at`` and ``completion`` are never modified). Only the separate
    ``evidence_stale`` marker is written, and markers accumulate per upstream
    revision so repeated invalidations cannot erase earlier provenance.
    """
    changed_fields = sorted({str(f) for f in fields if str(f).strip()})
    requires_rework = bool(set(changed_fields) & CODE_AFFECTING_FIELDS)
    now = utc_now()
    marked: list[str] = []
    completed: list[str] = []
    failed: list[str] = []

    for dependent in transitive_dependents(root, upstream_id):
        target = _wo_path(root, dependent.wo_id, dependent.bucket)
        try:
            data = yaml.safe_load(target.read_text(encoding="utf-8"))
        except Exception:
            failed.append(dependent.wo_id)
            continue
        if not isinstance(data, dict):
            failed.append(dependent.wo_id)
            continue

        existing = data.get("evidence_stale")
        sources = _marker_sources(existing)
        new_source = {
            "upstream_work_order": upstream_id,
            "upstream_revision": upstream_revision,
            "upstream_contract_revision": upstream_contract_revision,
            "via": dependent.via,
            "depth": dependent.depth,
            "fields": changed_fields,
            "reason": _clip(reason),
            "invalidated_at": now,
            "requires_rework": requires_rework,
        }
        key = _source_key(new_source)
        sources = [source for source in sources if _source_key(source) != key]
        sources.append(new_source)

        merged_fields: list[str] = []
        for source in sources:
            for field in source.get("fields") or []:
                token = f"upstream:{field}"
                if token not in merged_fields:
                    merged_fields.append(token)
        dependency_token = f"dependency:{upstream_id}"
        if dependency_token not in merged_fields:
            merged_fields.insert(0, dependency_token)

        revision = data.get("revision", 1)
        if not isinstance(revision, int) or revision < 1:
            revision = 1
        data["evidence_stale"] = {
            "invalidated_at": now,
            "invalidated_by": actor,
            "revision": revision,
            "reason": (
                f"upstream {upstream_id} r{upstream_revision} changed: "
                "dependencies/acceptance assumptions invalidated"
            ),
            "fields": merged_fields,
            "dependents": (
                list(existing.get("dependents") or [])
                if isinstance(existing, dict) and isinstance(existing.get("dependents"), list)
                else []
            ),
            "sources": sources,
            "requires_revalidation": True,
            "requires_rework": requires_rework
            or any(bool(source.get("requires_rework")) for source in sources),
        }
        try:
            durable_write_yaml(target, data, default_flow_style=False)
        except Exception:
            failed.append(dependent.wo_id)
            continue
        marked.append(dependent.wo_id)
        if dependent.bucket == "COMPLETED":
            completed.append(dependent.wo_id)
    return {"marked": marked, "completed": completed, "failed": failed}


def contract_revision(root: Path, wo_id: str) -> int | None:
    """Contract revision currently in force for a work order, if one exists."""
    contract_file = Path(root) / ".sync" / "contracts" / f"{wo_id}.yaml"
    if not contract_file.is_file():
        return None
    try:
        data = yaml.safe_load(contract_file.read_text(encoding="utf-8")) or {}
    except Exception:
        return None
    revision = data.get("contract_revision") if isinstance(data, dict) else None
    return revision if isinstance(revision, int) else None


def stale_sources_resolved(root: Path, stale: Any) -> tuple[bool, str]:
    """Whether every recorded upstream invalidation is still current.

    A source is resolved when the upstream exists and is still at the revision
    that caused the invalidation. If the upstream has advanced again, the
    dependent is stale for a newer reason and may not be cleared. Unknown or
    unreadable upstreams fail closed.
    """
    if not isinstance(stale, dict) or not stale:
        return True, ""
    sources = _marker_sources(stale)
    # Only the newest recorded revision per upstream is binding: a later
    # invalidation from the same upstream supersedes the earlier one, but the
    # earlier record is still kept for audit.
    latest: dict[str, int] = {}
    for source in sources:
        upstream_id = str(source.get("upstream_work_order") or "")
        recorded = source.get("upstream_revision")
        if not upstream_id or not isinstance(recorded, int):
            return False, "invalidation source is malformed"
        latest[upstream_id] = max(recorded, latest.get(upstream_id, recorded))
    for upstream_id, recorded in sorted(latest.items()):
        ref = load_work_order(root, upstream_id)
        if ref is None:
            return False, f"upstream {upstream_id} no longer exists"
        if ref.revision != recorded:
            return (
                False,
                f"upstream {upstream_id} advanced from r{recorded} to r{ref.revision}",
            )
        recorded_contract = None
        for source in sources:
            if (
                str(source.get("upstream_work_order")) == upstream_id
                and source.get("upstream_revision") == recorded
            ):
                recorded_contract = source.get("upstream_contract_revision")
        if isinstance(recorded_contract, int):
            current_contract = contract_revision(root, upstream_id)
            if current_contract != recorded_contract:
                return (
                    False,
                    f"upstream {upstream_id} contract revision changed from "
                    f"{recorded_contract} to {current_contract}",
                )
    return True, ""


def stale_requires_rework(stale: Any) -> bool:
    if not isinstance(stale, dict):
        return False
    if stale.get("requires_rework"):
        return True
    return any(bool(source.get("requires_rework")) for source in _marker_sources(stale))


def stale_sources(stale: Any) -> list[dict[str, Any]]:
    return _marker_sources(stale)


# ── Operation journal ────────────────────────────────────────────────────


def journal_dir(root: Path) -> Path:
    return Path(root) / JOURNAL_REL


def new_operation_id() -> str:
    return f"woop-{uuid.uuid4().hex}"


def _journal_path(root: Path, op_id: str) -> Path:
    return journal_dir(root) / f"{op_id}.json"


def record_pending(
    root: Path,
    *,
    kind: str,
    work_order: str,
    expected_revision: int,
    target_revision: int,
    reason: str,
    actor: str,
    changed_fields: Iterable[str] = (),
    intended_dependents: Iterable[str] = (),
    previous_sha256: str | None = None,
    expected_sha256: str | None = None,
    session_id: str | None = None,
    attempt_id: str | None = None,
    op_id: str | None = None,
) -> dict[str, Any]:
    """Durably record intent *before* the authoritative mutation.

    Raises ``OSError`` if the record cannot be persisted; callers must treat that
    as a hard failure before touching the work order.
    """
    record = {
        "op_id": op_id or new_operation_id(),
        "kind": kind,
        "work_order": work_order,
        "expected_revision": expected_revision,
        "target_revision": target_revision,
        "reason": _clip(reason),
        "actor": actor,
        "session_id": session_id,
        "attempt_id": attempt_id,
        "changed_fields": sorted({str(f) for f in changed_fields if str(f).strip()}),
        "intended_dependents": list(dict.fromkeys(intended_dependents)),
        "previous_sha256": previous_sha256,
        "expected_sha256": expected_sha256,
        "status": "pending",
        "created_at": utc_now(),
        "updated_at": utc_now(),
    }
    directory = journal_dir(root)
    directory.mkdir(parents=True, exist_ok=True)
    durable_write_text(
        _journal_path(root, record["op_id"]),
        json.dumps(record, indent=2, sort_keys=True) + "\n",
    )
    return record


def load_operations(root: Path, status: str | None = None) -> list[dict[str, Any]]:
    """Bounded, deterministic read of journal records.

    Unreadable records are surfaced with ``status: "unreadable"`` rather than
    skipped, so a corrupt journal blocks consequential mutation instead of
    silently disappearing.
    """
    directory = journal_dir(root)
    if not directory.is_dir():
        return []
    files = sorted(directory.glob("woop-*.json"))
    if len(files) > MAX_JOURNAL_RECORDS:
        files = files[-MAX_JOURNAL_RECORDS:]
    records: list[dict[str, Any]] = []
    for path in files:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            record = {"op_id": path.stem, "status": "unreadable"}
        if not isinstance(record, dict):
            record = {"op_id": path.stem, "status": "unreadable"}
        record.setdefault("op_id", path.stem)
        record.setdefault("status", "pending")
        if status is None or record.get("status") == status:
            records.append(record)
    records.sort(key=lambda r: (str(r.get("created_at") or ""), str(r["op_id"])))
    return records


def finalize_operation(
    root: Path, op_id: str, status: str, **extra: Any,
) -> bool:
    """Atomically move a journal record to a terminal status."""
    path = _journal_path(root, op_id)
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return False
    if not isinstance(record, dict):
        return False
    record.update(extra)
    record["status"] = status
    record["updated_at"] = utc_now()
    try:
        durable_write_text(path, json.dumps(record, indent=2, sort_keys=True) + "\n")
        return True
    except OSError:
        return False


def append_audit(
    root: Path,
    entry: dict[str, Any],
    *,
    actor: str | None = None,
    session_id: str | None = None,
    attempt_id: str | None = None,
    dedupe: bool = True,
) -> bool:
    """Append one audit record, idempotently when ``op_id`` is present.

    The JSONL log is never truncated or rewritten; the bounded ``amendments``
    list inside the work-order YAML is a rendering convenience only.
    """
    payload = {
        "timestamp": utc_now(),
        "actor": actor,
        "session_id": session_id,
        "attempt_id": attempt_id,
        **entry,
    }
    op_id = payload.get("op_id")
    outcome = payload.get("outcome")
    audit_path = Path(root) / AUDIT_REL
    if dedupe and op_id and _audit_has_entry(audit_path, str(op_id), str(outcome)):
        return True
    try:
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        with audit_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        return True
    except OSError:
        return False


def _audit_has_entry(audit_path: Path, op_id: str, outcome: str) -> bool:
    if not audit_path.is_file():
        return False
    try:
        size = audit_path.stat().st_size
        with audit_path.open("rb") as handle:
            if size > MAX_AUDIT_SCAN_BYTES:
                handle.seek(size - MAX_AUDIT_SCAN_BYTES)
            data = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return False
    for line in data.splitlines():
        if op_id not in line:
            continue
        try:
            record = json.loads(line)
        except Exception:
            continue
        if record.get("op_id") == op_id and record.get("outcome") == outcome:
            return True
    return False


def read_audit(root: Path) -> list[dict[str, Any]]:
    audit_path = Path(root) / AUDIT_REL
    if not audit_path.is_file():
        return []
    entries: list[dict[str, Any]] = []
    for line in audit_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except Exception:
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


def prune_journal(root: Path, keep_finalized: int = JOURNAL_KEEP_FINALIZED) -> int:
    """Delete the oldest finalized records; pending and unreadable stay forever."""
    records = load_operations(root)
    finalized = [
        record for record in records
        if record.get("status") in _RESOLVED_STATUSES
    ]
    if len(finalized) <= keep_finalized:
        return 0
    removed = 0
    for record in finalized[: len(finalized) - keep_finalized]:
        try:
            _journal_path(root, str(record["op_id"])).unlink(missing_ok=True)
            removed += 1
        except OSError:
            pass
    return removed


def _current_sha(path: Path) -> str | None:
    return sha256_file(path)


def reconcile_operations(
    root: Path,
    *,
    apply_stale: Callable[[dict[str, Any]], bool] | None = None,
    prune: bool = True,
) -> dict[str, list[dict[str, Any]]]:
    """Resolve pending journal records without ever applying a mutation twice.

    Outcomes:

    * ``recovered`` - the mutation is on disk (payload hash matches) but the
      audit append never completed. The audit is written, then the record is
      finalized as ``applied``.
    * ``abandoned`` - the work order is unchanged at the expected revision, so
      the mutation never landed. Nothing is rolled back; the intent is audited.
    * ``superseded`` - a newer revision exists. Recovery never overwrites it.
    * unresolved - state is ambiguous (missing file, unexpected hash, or a
      partially applied dependency invalidation with no repair callable). The
      record stays ``pending`` and blocks consequential mutation and release.
    """
    summary: dict[str, list[dict[str, Any]]] = {
        "recovered": [],
        "abandoned": [],
        "superseded": [],
        "unresolved": [],
    }
    for record in load_operations(root, status="pending") + [
        item for item in load_operations(root) if item.get("status") == "unreadable"
    ]:
        op_id = str(record.get("op_id") or "")
        if record.get("status") == "unreadable":
            summary["unresolved"].append({
                "op_id": op_id,
                "reason": "journal record is unreadable",
            })
            continue
        wo_id = str(record.get("work_order") or "")
        ref = load_work_order(root, wo_id)
        if ref is None:
            summary["unresolved"].append({
                "op_id": op_id,
                "work_order": wo_id,
                "reason": "work order not found in ACTIVE/BLOCKED/COMPLETED",
            })
            continue

        current_sha = _current_sha(_wo_path(root, wo_id, ref.bucket))
        expected_sha = record.get("expected_sha256")
        previous_sha = record.get("previous_sha256")
        target = record.get("target_revision")
        expected = record.get("expected_revision")

        if expected_sha and current_sha == expected_sha:
            pending_dependents = [
                dependent_id
                for dependent_id in record.get("intended_dependents") or []
                if _dependent_needs_invalidation(root, dependent_id, wo_id, target)
            ]
            if pending_dependents:
                if apply_stale is None:
                    summary["unresolved"].append({
                        "op_id": op_id,
                        "work_order": wo_id,
                        "reason": (
                            "dependent evidence invalidation is incomplete for "
                            + ", ".join(sorted(pending_dependents))
                        ),
                    })
                    continue
                if not apply_stale(record):
                    summary["unresolved"].append({
                        "op_id": op_id,
                        "work_order": wo_id,
                        "reason": "dependent evidence invalidation could not be repaired",
                    })
                    continue
            ok = append_audit(
                root,
                {
                    "op_id": op_id,
                    "work_order": wo_id,
                    "outcome": "recovered",
                    "kind": record.get("kind"),
                    "expected_revision": expected,
                    "previous_revision": expected,
                    "revision": ref.revision,
                    "reason": record.get("reason"),
                    "changed_fields": record.get("changed_fields") or [],
                    "dependents": record.get("intended_dependents") or [],
                    "recovery": "mutation was durable; audit was completed by reconciliation",
                },
                actor=record.get("actor"),
                session_id=record.get("session_id"),
                attempt_id=record.get("attempt_id"),
            )
            if not ok:
                summary["unresolved"].append({
                    "op_id": op_id,
                    "work_order": wo_id,
                    "reason": "audit append failed during recovery",
                })
                continue
            finalize_operation(root, op_id, "applied", recovered=True)
            summary["recovered"].append({
                "op_id": op_id, "work_order": wo_id, "revision": ref.revision,
            })
            continue

        if (
            isinstance(target, int) and isinstance(expected, int) and ref.revision > target
        ):
            append_audit(
                root,
                {
                    "op_id": op_id,
                    "work_order": wo_id,
                    "outcome": "superseded",
                    "kind": record.get("kind"),
                    "expected_revision": expected,
                    "revision": ref.revision,
                    "reason": record.get("reason"),
                    "changed_fields": record.get("changed_fields") or [],
                    "recovery": "a newer revision exists; recovery did not overwrite it",
                },
                actor=record.get("actor"),
                session_id=record.get("session_id"),
                attempt_id=record.get("attempt_id"),
            )
            finalize_operation(root, op_id, "superseded")
            summary["superseded"].append({
                "op_id": op_id, "work_order": wo_id, "revision": ref.revision,
            })
            continue

        if (
            previous_sha
            and current_sha == previous_sha
            and isinstance(expected, int)
            and ref.revision == expected
        ):
            append_audit(
                root,
                {
                    "op_id": op_id,
                    "work_order": wo_id,
                    "outcome": "abandoned",
                    "kind": record.get("kind"),
                    "expected_revision": expected,
                    "revision": ref.revision,
                    "reason": record.get("reason"),
                    "changed_fields": record.get("changed_fields") or [],
                    "recovery": "interrupted before the mutation landed; nothing to roll back",
                },
                actor=record.get("actor"),
                session_id=record.get("session_id"),
                attempt_id=record.get("attempt_id"),
            )
            finalize_operation(root, op_id, "abandoned")
            summary["abandoned"].append({
                "op_id": op_id, "work_order": wo_id, "revision": ref.revision,
            })
            continue

        summary["unresolved"].append({
            "op_id": op_id,
            "work_order": wo_id,
            "reason": (
                "state is ambiguous: revision r"
                f"{ref.revision} matches neither the expected r{expected} nor the "
                f"target r{target} payload"
            ),
        })

    if prune:
        prune_journal(root)
    return summary


def _dependent_needs_invalidation(
    root: Path, dependent_id: str, upstream_id: str, upstream_revision: Any,
) -> bool:
    """True when the dependent has no marker for this upstream revision yet."""
    ref = load_work_order(root, dependent_id)
    if ref is None:
        return False
    stale = ref.data.get("evidence_stale")
    if not isinstance(stale, dict):
        return True
    for source in _marker_sources(stale):
        if (
            str(source.get("upstream_work_order")) == upstream_id
            and source.get("upstream_revision") == upstream_revision
        ):
            return False
    return True


def unresolved_operations(root: Path) -> list[dict[str, Any]]:
    """Pending or unreadable records after a reconciliation pass."""
    reconcile_operations(root, apply_stale=None, prune=False)
    blocking: list[dict[str, Any]] = []
    for record in load_operations(root):
        status = record.get("status")
        if status in _PENDING_STATUSES or status == "unreadable":
            blocking.append(record)
    return blocking


def blocking_operation_for(root: Path, wo_id: str) -> dict[str, Any] | None:
    for record in unresolved_operations(root):
        if record.get("work_order") == wo_id or record.get("status") == "unreadable":
            return record
    return None


def _parse_wo_index(wo_id: str | None) -> int | None:
    if not wo_id:
        return None
    m = re.match(r"^WO-([0-9]+)$", str(wo_id).strip())
    return int(m.group(1)) if m else None


@dataclass
class WorkOrderNode:
    """A node in the WorkOrderGraph representing a single governed work order."""

    wo_id: str
    bucket: str  # "ACTIVE", "BLOCKED", "COMPLETED", "CANCELLED"
    status: str
    title: str = ""
    role: str = ""
    assigned_agents: list[str] = field(default_factory=list)
    dependencies: list[str] = field(default_factory=list)
    dependents: list[str] = field(default_factory=list)
    deliverable_path: str | None = None
    deliverable_type: str | None = None
    revision: int = 1
    data: dict[str, Any] = field(default_factory=dict)
    path: Path = field(default_factory=Path)

    @property
    def is_completed(self) -> bool:
        return (
            self.status.upper() == "COMPLETED"
            or self.bucket == "COMPLETED"
            or bool(self.data.get("completion"))
        )

    @property
    def is_cancelled(self) -> bool:
        return (
            self.status.upper() in ("CANCELLED", "SUPERSEDED")
            or self.bucket == "CANCELLED"
            or bool(self.data.get("cancellation_reason"))
        )

    @property
    def is_terminal(self) -> bool:
        return self.is_completed or self.is_cancelled or self.status.upper() in ("FAILED",)


_WO_FILE_CACHE: dict[str, tuple[int, dict[str, Any]]] = {}
_GRAPH_CACHE: dict[str, tuple[tuple[tuple[str, int], ...], WorkOrderGraph]] = {}


def _cached_load_yaml(path: Path) -> dict[str, Any] | None:
    """Load YAML with mtime-based in-memory caching to eliminate redundant parsing."""
    try:
        p_str = str(path)
        mtime = path.stat().st_mtime_ns
        if p_str in _WO_FILE_CACHE:
            cached_mtime, data = _WO_FILE_CACHE[p_str]
            if cached_mtime == mtime:
                return data
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            _WO_FILE_CACHE[p_str] = (mtime, data)
            return data
    except Exception:
        pass
    return None


class WorkOrderGraph:
    """Authoritative in-memory DAG for work orders across all state buckets.

    Provides topological traversal, dependency resolution, cycle detection,
    and automatic self-healing (pruning dead dependencies, rewiring superseded ones,
    and synchronizing INDEX.yaml / on-disk YAMLs).
    """

    def __init__(self, root: Path, nodes: dict[str, WorkOrderNode] | None = None):
        self.root = Path(root).resolve()
        self.nodes: dict[str, WorkOrderNode] = nodes or {}

    def clone(self) -> WorkOrderGraph:
        """Create a detached shallow clone of the graph and its nodes."""
        new_nodes = {
            wid: WorkOrderNode(
                wo_id=n.wo_id,
                bucket=n.bucket,
                status=n.status,
                title=n.title,
                role=n.role,
                assigned_agents=list(n.assigned_agents),
                dependencies=list(n.dependencies),
                dependents=list(n.dependents),
                deliverable_path=n.deliverable_path,
                deliverable_type=n.deliverable_type,
                revision=n.revision,
                data=dict(n.data),
                path=n.path,
            )
            for wid, n in self.nodes.items()
        }
        return WorkOrderGraph(self.root, new_nodes)

    @classmethod
    def invalidate_cache(cls, root: Path | str | None = None) -> None:
        """Clear cached graph and parsed YAML states for a workspace or globally."""
        if root is not None:
            ws_key = str(Path(root).resolve())
            _GRAPH_CACHE.pop(ws_key, None)
            keys = [k for k in _WO_FILE_CACHE if k.startswith(ws_key)]
            for k in keys:
                _WO_FILE_CACHE.pop(k, None)
        else:
            _GRAPH_CACHE.clear()
            _WO_FILE_CACHE.clear()

    @classmethod
    def load(cls, root: Path | str, force_reload: bool = False) -> WorkOrderGraph:
        """Scan all work order buckets (ACTIVE, BLOCKED, COMPLETED, CANCELLED) and build the graph.

        Uses directory signature mtime caching to return immediate in-memory clones
        when underlying YAML files have not changed.
        """
        ws = Path(root).resolve()
        ws_key = str(ws)
        buckets = ("ACTIVE", "BLOCKED", "COMPLETED", "CANCELLED")

        sig_items: list[tuple[str, int]] = []
        bucket_files: list[tuple[str, Path]] = []
        for b in buckets:
            b_dir = ws / ".sync" / "work-orders" / b
            if b_dir.is_dir():
                try:
                    for f in sorted(b_dir.glob("*.yaml")):
                        try:
                            mtime = f.stat().st_mtime_ns
                            sig_items.append((f"{b}/{f.name}", mtime))
                            bucket_files.append((b, f))
                        except OSError:
                            pass
                except OSError:
                    pass

        sig_tuple = tuple(sig_items)
        if not force_reload and ws_key in _GRAPH_CACHE:
            cached_sig, cached_graph = _GRAPH_CACHE[ws_key]
            if cached_sig == sig_tuple:
                return cached_graph.clone()

        graph = cls(ws)
        for b, f in bucket_files:
            data = _cached_load_yaml(f)
            if not isinstance(data, dict):
                continue

            wo_id = str(data.get("id") or f.stem).strip()
            status = str(data.get("status") or b).strip().upper()
            title = str(data.get("title") or "")
            agents = [str(a).strip() for a in (data.get("assigned_agents") or []) if str(a).strip()]
            role = str(agents[0]) if agents else ""

            raw_deps = data.get("dependencies")
            deps = [str(d).strip() for d in raw_deps if str(d).strip()] if isinstance(raw_deps, list) else []

            # ponytail: compact deliverable spec extraction
            deliv = data.get("deliverable") or (data.get("deliverables") or [None])[0]
            deliv_path = deliv.get("path") if isinstance(deliv, dict) else None
            deliv_type = deliv.get("type") if isinstance(deliv, dict) else None

            try:
                rev = int(data.get("revision", 1))
            except (ValueError, TypeError):
                rev = 1

            # If already exists from higher-precedence bucket (e.g. COMPLETED vs ACTIVE), COMPLETED wins
            if wo_id in graph.nodes:
                existing = graph.nodes[wo_id]
                if existing.bucket == "COMPLETED" and b != "COMPLETED":
                    continue
                if b != "COMPLETED" and existing.bucket == "ACTIVE" and b == "CANCELLED":
                    continue

            graph.nodes[wo_id] = WorkOrderNode(
                wo_id=wo_id,
                bucket=b,
                status=status,
                title=title,
                role=role,
                assigned_agents=agents,
                dependencies=deps,
                dependents=[],
                deliverable_path=deliv_path,
                deliverable_type=deliv_type,
                revision=rev,
                data=data,
                path=f,
            )

        # Build dependents (out-edges)
        for wo_id, node in graph.nodes.items():
            for dep_id in node.dependencies:
                if dep_id in graph.nodes and wo_id not in graph.nodes[dep_id].dependents:
                    graph.nodes[dep_id].dependents.append(wo_id)

        _GRAPH_CACHE[ws_key] = (sig_tuple, graph)
        return graph.clone()

    def ready_nodes(self) -> list[str]:
        """Return active/blocked work orders whose dependencies are all completed."""
        # ponytail: single-pass generator filtering ready nodes
        return [
            wo_id for wo_id, node in sorted(self.nodes.items())
            if node.bucket in ("ACTIVE", "BLOCKED") and not node.is_terminal
            and all(self.nodes.get(d) and self.nodes[d].is_completed for d in node.dependencies)
        ]

    def find_superseder(self, cancelled_id: str) -> str | None:
        """Find the superseding work order if declared or discoverable."""
        node = self.nodes.get(cancelled_id)
        if not node:
            return None
        cand = str(node.data.get("superseded_by") or "").strip().upper()
        if cand and cand in self.nodes:
            return cand
        reason = str(node.data.get("cancellation_reason") or node.data.get("error") or "")
        m = re.search(r'(?:superseded|replaced)\s+by\s+(?:completed\s+)?(WO-\d+)', reason, re.I)
        return m.group(1).upper() if m and m.group(1).upper() in self.nodes else None

    def would_create_cycle(self, src: str, candidate: str) -> bool:
        """Check if adding edge src -> candidate creates a cycle in current dependencies."""
        if src == candidate:
            return True
        visited = set()
        q = [candidate]
        while q:
            curr = q.pop(0)
            if curr == src:
                return True
            if curr in visited:
                continue
            visited.add(curr)
            curr_node = self.nodes.get(curr)
            if curr_node:
                for d in curr_node.dependencies:
                    if d not in visited:
                        q.append(d)
        return False

    def heal(self) -> list[str]:
        """Self-heal the graph:
        1. Prune missing or cancelled dependencies from active/blocked nodes.
        2. Rewire superseded dependencies to their replacements.
        3. Eliminate self-dependencies and detected cycles.
        4. Persist healed YAML files atomically.
        5. Synchronize .sync/work-orders/INDEX.yaml if it exists.

        Returns list of healed work order IDs.
        """
        healed_ids: list[str] = []

        for wo_id, node in sorted(self.nodes.items()):
            if node.bucket not in ("ACTIVE", "BLOCKED") or node.is_terminal:
                continue

            changed = False

            # Sanitize amendments to strictly conform to work-order.schema.json
            ALLOWED_AMENDMENT_KEYS = {"revision", "agent", "date", "reason", "changed_fields"}
            if "amendments" in node.data and isinstance(node.data["amendments"], list):
                for a in node.data["amendments"]:
                    if isinstance(a, dict):
                        if "timestamp" in a and "date" not in a:
                            a["date"] = str(a.pop("timestamp"))[:10]
                            changed = True
                        for k in list(a.keys()):
                            if k not in ALLOWED_AMENDMENT_KEYS:
                                a.pop(k, None)
                                changed = True

            new_deps: list[str] = []
            deps_changed = False
            node_agents = [a.lower() for a in node.assigned_agents]
            is_gitops = any(a in ("local-llm", "gitops") for a in node_agents)

            for dep_id in node.dependencies:
                dep_id = dep_id.strip()
                if not dep_id:
                    deps_changed = True
                    continue

                # 1. Self dependency
                if dep_id == wo_id:
                    deps_changed = True
                    continue

                # 2. Check if dependency exists in graph
                dep_node = self.nodes.get(dep_id)
                if not dep_node:
                    # Missing entirely from all buckets -> unauthored reference,
                    # not a cancelled node. Leave it for readiness gate to flag DEPENDENCY_MISSING.
                    if dep_id not in new_deps:
                        new_deps.append(dep_id)
                    continue

                # 3. Check if dependency is cancelled or superseded
                if dep_node.is_cancelled:
                    superseder = self.find_superseder(dep_id)
                    if superseder and superseder != wo_id and superseder in self.nodes:
                        # Rewire to superseder if not cyclical
                        if not self.would_create_cycle(wo_id, superseder):
                            if superseder not in new_deps:
                                new_deps.append(superseder)
                            deps_changed = True
                            continue
                    # No valid superseder -> prune cancelled dependency
                    deps_changed = True
                    continue

                # 4. Inverted GitOps dependency: worker cannot depend on GitOps
                dep_agents = [a.lower() for a in dep_node.assigned_agents]
                is_dep_gitops = any(a in ("local-llm", "gitops") for a in dep_agents)
                if not is_gitops and is_dep_gitops:
                    deps_changed = True
                    continue

                if dep_id not in new_deps:
                    new_deps.append(dep_id)
                else:
                    deps_changed = True

            if deps_changed:
                node.dependencies = new_deps
                node.data["dependencies"] = new_deps
                # Increment revision if healing modified work order dependencies
                rev = node.revision
                try:
                    rev = int(node.data.get("revision", rev)) + 1
                except (ValueError, TypeError):
                    rev = rev + 1
                node.revision = rev
                node.data["revision"] = rev
                amendments = node.data.setdefault("amendments", [])
                if isinstance(amendments, list):
                    amendments.append({
                        "revision": rev,
                        "reason": "Self-heal work order graph: pruned dead/cancelled dependencies",
                        "date": utc_now()[:10],
                    })
                changed = True

            if changed:
                durable_write_yaml(node.path, node.data)
                healed_ids.append(wo_id)

        # ponytail: skip disk and index updates if graph is already clean
        if not healed_ids:
            return []

        # Re-link dependents
        for wo_id, node in self.nodes.items():
            node.dependents = []
        for wo_id, node in self.nodes.items():
            for dep_id in node.dependencies:
                if dep_id in self.nodes:
                    if wo_id not in self.nodes[dep_id].dependents:
                        self.nodes[dep_id].dependents.append(wo_id)

        # Synchronize INDEX.yaml if it exists
        index_path = self.root / ".sync" / "work-orders" / "INDEX.yaml"
        if index_path.is_file():
            try:
                index_data = yaml.safe_load(index_path.read_text(encoding="utf-8"))
                if isinstance(index_data, dict) and isinstance(index_data.get("orders"), list):
                    for order in index_data["orders"]:
                        if not isinstance(order, dict):
                            continue
                        o_id = str(order.get("id", ""))
                        if o_id in self.nodes:
                            n = self.nodes[o_id]
                            order["status"] = n.status
                            order["dependencies"] = list(n.dependencies)
                    sync_work_order_index_counts(self.root, index_data)
                    index_data["last_updated"] = utc_now()
                    durable_write_yaml(index_path, index_data)
            except Exception:
                pass

        if healed_ids:
            WorkOrderGraph.invalidate_cache(self.root)

        return healed_ids

    def to_ascii_tree(self) -> str:
        """Render an ASCII DAG hierarchy representation for agent turn prompts."""
        lines = ["Work Order DAG:"]
        sorted_nodes = sorted(
            self.nodes.values(),
            key=lambda n: (_parse_wo_index(n.wo_id) or 0, n.wo_id),
        )
        for idx, node in enumerate(sorted_nodes):
            is_last = (idx == len(sorted_nodes) - 1)
            prefix = "└── " if is_last else "├── "
            deliv_info = f", deliv: {node.deliverable_path}" if node.deliverable_path else ""
            agent_info = f", agent: {node.role}" if node.role else ""
            status_tag = f"[{node.status}]".ljust(12)
            lines.append(f"{prefix}{status_tag} {node.wo_id}: {node.title}{agent_info}{deliv_info}")
            if node.dependencies:
                dep_prefix = "    └── " if is_last else "│   └── "
                lines.append(f"{dep_prefix}depends on: {', '.join(node.dependencies)}")
        return "\n".join(lines)


def heal_work_order_graph(root: Path | str) -> list[str]:
    """Load, self-heal, and synchronize the work order graph for a workspace."""
    ws = Path(root).resolve()
    graph = WorkOrderGraph.load(ws)
    return graph.heal()


def cancel_work_order(
    root: Path,
    wo_id: str,
    reason: str = "Cancelled by operator",
    actor: str = "supervisor",
    session_id: str | None = None,
    op_id: str | None = None,
) -> Path | None:
    """Transition a work order to CANCELLED on disk, updating INDEX.yaml and audit log."""
    ref = load_work_order(root, wo_id)
    if not ref:
        return None
    # Never cancel a work order that is already completed or archived in COMPLETED
    if str(ref.data.get("status", "")).upper() == "COMPLETED" or ref.path.parent.name == "COMPLETED":
        return None
    now_str = utc_now()
    data = dict(ref.data)
    data["status"] = "CANCELLED"
    data["cancellation_reason"] = reason
    data["updated"] = now_str

    # Persist updated work order
    durable_write_yaml(ref.path, data)

    # Update INDEX.yaml
    index_path = Path(root) / ".sync" / "work-orders" / "INDEX.yaml"
    if index_path.is_file():
        try:
            index_data = yaml.safe_load(index_path.read_text(encoding="utf-8"))
            if isinstance(index_data, dict) and isinstance(index_data.get("orders"), list):
                updated_any = False
                for order in index_data["orders"]:
                    if isinstance(order, dict) and order.get("id") == wo_id:
                        order["status"] = "CANCELLED"
                        updated_any = True
                if updated_any:
                    index_data["last_updated"] = now_str
                    durable_write_yaml(index_path, index_data)
        except Exception:
            pass

    # Audit the cancellation
    append_audit(
        root,
        {
            "action": "cancel_work_order",
            "work_order": wo_id,
            "status": "CANCELLED",
            "reason": reason,
            "op_id": op_id,
        },
        actor=actor,
        session_id=session_id,
    )

    # Self-heal graph: prune cancelled wo_id from any dependent nodes
    try:
        WorkOrderGraph.invalidate_cache(root)
        heal_work_order_graph(root)
    except Exception:
        pass

    return ref.path


def cleanup_cancelled_operation(
    root: Path,
    operation_id: str | None = None,
    work_order_id: str | None = None,
    reason: str = "Cancelled by operator",
    actor: str = "operator",
    session_id: str | None = None,
) -> dict[str, Any]:
    """Execute clean end-state cleanup for a cancelled turn or operation.

    1. Transition on-disk work order to CANCELLED if specified.
    2. Reset uncommitted git index/staging changes so workspace remains clean.
    """
    import subprocess
    ws = Path(root).resolve()
    result: dict[str, Any] = {
        "operation_id": operation_id,
        "work_order_id": work_order_id,
        "cancelled_wo_path": None,
        "git_reset": False,
    }

    if work_order_id:
        wo_path = cancel_work_order(
            ws,
            work_order_id,
            reason=reason,
            actor=actor,
            session_id=session_id,
            op_id=operation_id,
        )
        if wo_path:
            result["cancelled_wo_path"] = str(wo_path)

    # Clean uncommitted staged changes in git index
    if (ws / ".git").is_dir():
        try:
            reset_proc = subprocess.run(
                ["git", "reset", "HEAD"],
                cwd=str(ws),
                check=False,
                capture_output=True,
                text=True,
            )
            result["git_reset"] = reset_proc.returncode == 0
        except Exception:
            pass

    return result


def block_work_order_timeout(
    root: Path,
    wo_id: str,
    reason: str = "Turn timed out",
    actor: str = "supervisor",
    session_id: str | None = None,
    op_id: str | None = None,
) -> Path | None:
    """Transition an active work order to timeout-tagged BLOCKED without cancelling or pruning dependencies."""
    ref = load_work_order(root, wo_id)
    if not ref:
        return None
    if str(ref.data.get("status", "")).upper() == "COMPLETED" or ref.path.parent.name == "COMPLETED":
        return None
    now_str = utc_now()
    tagged_reason = reason if "BLOCKED_TIMEOUT" in str(reason).upper() else f"BLOCKED_TIMEOUT: {reason}"
    data = dict(ref.data)
    data["status"] = "BLOCKED"
    data["blocked_reason"] = tagged_reason
    data.pop("cancellation_reason", None)
    data["updated"] = now_str
    durable_write_yaml(ref.path, data)

    index_path = Path(root) / ".sync" / "work-orders" / "INDEX.yaml"
    if index_path.is_file():
        try:
            index_data = yaml.safe_load(index_path.read_text(encoding="utf-8"))
            if isinstance(index_data, dict) and isinstance(index_data.get("orders"), list):
                updated_any = False
                for order in index_data["orders"]:
                    if isinstance(order, dict) and order.get("id") == wo_id:
                        order["status"] = "BLOCKED"
                        updated_any = True
                if updated_any:
                    index_data["last_updated"] = now_str
                    durable_write_yaml(index_path, index_data)
        except Exception:
            pass

    append_audit(
        root,
        {
            "action": "block_work_order_timeout",
            "work_order": wo_id,
            "status": "BLOCKED",
            "reason": tagged_reason,
            "op_id": op_id,
        },
        actor=actor,
        session_id=session_id,
    )
    try:
        WorkOrderGraph.invalidate_cache(root)
    except Exception:
        pass
    return ref.path


def normalize_deliverable_path(raw: Any) -> str:
    """Normalize a deliverable path safely (resolving ./.. and applying host case rules)."""
    text = str(raw or "").replace("\\", "/").strip()
    if not text:
        return ""
    if text.startswith("/"):
        text = text.lstrip("/")
    norm = posixpath.normpath(text)
    if norm in ("", "."):
        return ""
    return os.path.normcase(norm).replace("\\", "/")


def deliverable_paths_overlap(left: Any, right: Any) -> bool:
    """Return whether two deliverables share a file or directory subtree."""
    a = normalize_deliverable_path(left)
    b = normalize_deliverable_path(right)
    return bool(a and b and (a == b or a.startswith(f"{b}/") or b.startswith(f"{a}/")))


def _normalized_deliverables_for_data(data: dict[str, Any]) -> tuple[str, ...]:
    paths: list[str] = []
    deliv = data.get("deliverable")
    if isinstance(deliv, dict) and deliv.get("path"):
        p = normalize_deliverable_path(deliv["path"])
        if p:
            paths.append(p)
    elif isinstance(deliv, str) and deliv.strip():
        p = normalize_deliverable_path(deliv)
        if p:
            paths.append(p)
    for extra in data.get("deliverables") or ():
        raw_p = extra.get("path") if isinstance(extra, dict) else extra
        if raw_p:
            p = normalize_deliverable_path(raw_p)
            if p and p not in paths:
                paths.append(p)
    return tuple(paths)


@dataclass(frozen=True)
class CanonicalWorkOrderRegistry:
    """Canonical bucket snapshot enforcing single-owner identity across all buckets."""

    records: dict[str, WorkOrderRef]
    duplicates: dict[str, tuple[str, ...]]
    bucket_counts: dict[str, int]
    deliverable_owners: dict[str, tuple[str, ...]]
    contracts: frozenset[str]
    mismatches: dict[str, tuple[str, ...]] = field(default_factory=dict)

    @property
    def all_ids(self) -> frozenset[str]:
        return frozenset(self.records.keys())

    @property
    def active_ids(self) -> tuple[str, ...]:
        return tuple(wid for wid, ref in self.records.items() if ref.bucket == "ACTIVE")

    @property
    def blocked_ids(self) -> tuple[str, ...]:
        return tuple(wid for wid, ref in self.records.items() if ref.bucket == "BLOCKED")

    @property
    def completed_ids(self) -> tuple[str, ...]:
        return tuple(wid for wid, ref in self.records.items() if ref.bucket == "COMPLETED")

    @property
    def cancelled_ids(self) -> tuple[str, ...]:
        return tuple(wid for wid, ref in self.records.items() if ref.bucket == "CANCELLED")

    def has_canonical_record(self, wo_id: str) -> bool:
        return wo_id in self.records

    def status_of(self, wo_id: str) -> str | None:
        ref = self.records.get(wo_id)
        return ref.bucket if ref is not None else None

    def is_terminal(self, wo_id: str) -> bool:
        return self.status_of(wo_id) in ("COMPLETED", "CANCELLED")

    def is_dispatchable(self, wo_id: str) -> bool:
        return (
            self.status_of(wo_id) == "ACTIVE"
            and wo_id in self.contracts
            and wo_id not in self.duplicates
            and wo_id not in self.mismatches
        )


def scan_canonical_work_orders(root: Path | str) -> CanonicalWorkOrderRegistry:
    """Scan all four canonical buckets and contracts cleanly without masking duplicates."""
    ws = Path(root)
    wo_root = ws / ".sync" / "work-orders"
    seen_paths: dict[str, list[tuple[str, Path, WorkOrderRef | None]]] = {}
    bucket_counts = {b: 0 for b in ALL_WORK_ORDER_BUCKETS}
    deliverable_map: dict[str, list[str]] = {}
    mismatch_map: dict[str, list[str]] = {}

    for bucket in ALL_WORK_ORDER_BUCKETS:
        b_dir = wo_root / bucket
        if not b_dir.is_dir():
            continue
        for wo_file in sorted(b_dir.glob("*.yaml")):
            stem_id = wo_file.stem
            wo_id = stem_id
            bucket_counts[bucket] += 1
            ref: WorkOrderRef | None = None
            mismatched = False
            try:
                raw = yaml.safe_load(wo_file.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    raw_id_val = str(raw.get("id") or "").strip()
                    if raw_id_val and raw_id_val != stem_id:
                        mismatched = True
                        mismatch_map.setdefault(stem_id, []).append(
                            f"{bucket}:{wo_file} declares id={raw_id_val!r} != filename={stem_id!r}"
                        )
                    else:
                        wo_id = raw_id_val or stem_id
                        revision = raw.get("revision", 1)
                        if not isinstance(revision, int) or revision < 1:
                            revision = 1
                        deps = tuple(str(d) for d in (raw.get("dependencies") or []) if d)
                        ref = WorkOrderRef(
                            wo_id=wo_id,
                            bucket=bucket,
                            revision=revision,
                            dependencies=deps,
                            data=dict(raw),
                            path=wo_file,
                        )
                        if bucket in ("ACTIVE", "BLOCKED", "COMPLETED"):
                            for dp in _normalized_deliverables_for_data(raw):
                                deliverable_map.setdefault(dp, [])
                                if wo_id not in deliverable_map[dp]:
                                    deliverable_map[dp].append(wo_id)
            except Exception as exc:
                logger.warning("Failed to parse work order %s in %s: %s", wo_file, bucket, exc)
            if not mismatched:
                seen_paths.setdefault(wo_id, []).append((bucket, wo_file, ref))

    records: dict[str, WorkOrderRef] = {}
    duplicates: dict[str, tuple[str, ...]] = {}
    for wo_id, entries in sorted(seen_paths.items()):
        if len(entries) > 1:
            duplicates[wo_id] = tuple(f"{b}:{p}" for b, p, _ in entries)
        first_ref = next((r for _, _, r in entries if r is not None), None)
        if first_ref is not None:
            records[wo_id] = first_ref

    contracts_dir = ws / ".sync" / "contracts"
    contracts = frozenset(p.stem for p in contracts_dir.glob("*.yaml")) if contracts_dir.is_dir() else frozenset()

    return CanonicalWorkOrderRegistry(
        records=records,
        duplicates=duplicates,
        bucket_counts=bucket_counts,
        deliverable_owners={k: tuple(v) for k, v in deliverable_map.items()},
        contracts=contracts,
        mismatches={k: tuple(v) for k, v in mismatch_map.items()},
    )


def sync_work_order_index_counts(root: Path | str, index_data: dict[str, Any]) -> dict[str, int]:
    """Keep INDEX totals aligned with canonical bucket membership, including PENDING orders in ACTIVE."""
    counts = scan_canonical_work_orders(root).bucket_counts
    for field, bucket in (
        ("total_active", "ACTIVE"),
        ("total_blocked", "BLOCKED"),
        ("total_completed", "COMPLETED"),
        ("total_cancelled", "CANCELLED"),
    ):
        index_data[field] = counts[bucket]
    return counts


def reconcile_run_state_work_orders(ws: Path | str, state: Any) -> dict[str, Any]:
    """Deterministically reconcile RunState IDs against canonical buckets before dispatch/recovery."""
    root = Path(ws)
    reg = scan_canonical_work_orders(root)
    conflicts: list[str] = []
    removed_orphans: list[str] = []
    terminal_synced: list[str] = []

    for dup_id, paths in sorted(reg.duplicates.items()):
        conflicts.append(f"Duplicate work order {dup_id} across buckets: {', '.join(paths)}")
    for stem_id, msgs in sorted(reg.mismatches.items()):
        for msg in msgs:
            conflicts.append(f"Work order filename/ID mismatch ({stem_id}): {msg}")

    # Map which canonical ACTIVE/BLOCKED work orders depend on each ID
    active_dependents: dict[str, list[str]] = {}
    for wid, ref in reg.records.items():
        if ref.bucket in ("ACTIVE", "BLOCKED"):
            for dep in ref.dependencies:
                active_dependents.setdefault(dep, []).append(wid)

    worker_wo_ids = list(getattr(state, "worker_wo_ids", []) or [])
    completed_wo_ids = list(getattr(state, "completed_wo_ids", []) or [])
    blocked_wo_ids = list(getattr(state, "blocked_wo_ids", []) or [])
    failed_wo_ids = list(getattr(state, "failed_wo_ids", []) or [])
    superseded_wo_ids = list(getattr(state, "superseded_wo_ids", []) or [])
    worker_blockers = getattr(state, "worker_blockers", None) or {}
    dep_waits = getattr(state, "dependency_waits", None) or {}
    qa_review_ops = getattr(state, "qa_review_operations", None) or {}
    recovery_wo_id = getattr(state, "recovery_wo_id", None)
    executing_wo_id = getattr(state, "executing_wo_id", None)

    ownership_conflicts: list[str] = []
    live_worker_ids = [
        str(wid) for wid in worker_wo_ids
        if str(wid) not in set(superseded_wo_ids)
        and reg.status_of(str(wid)) in ("ACTIVE", "BLOCKED")
        and str(wid) in reg.records
    ]

    def _depends_on(source_id: str, target_id: str) -> bool:
        pending = list(reg.records[source_id].dependencies)
        visited: set[str] = set()
        while pending:
            dep_id = pending.pop()
            if dep_id == target_id:
                return True
            if dep_id not in visited:
                visited.add(dep_id)
                dep_ref = reg.records.get(dep_id)
                if dep_ref is not None:
                    pending.extend(dep_ref.dependencies)
        return False

    for index, left_id in enumerate(live_worker_ids):
        left = reg.records[left_id]
        left_paths = _normalized_deliverables_for_data(left.data)
        for right_id in live_worker_ids[index + 1:]:
            if _depends_on(left_id, right_id) or _depends_on(right_id, left_id):
                continue
            right = reg.records[right_id]
            for left_path in left_paths:
                for right_path in _normalized_deliverables_for_data(right.data):
                    if deliverable_paths_overlap(left_path, right_path):
                        msg = (
                            f"Overlapping active deliverable ownership: {left_id} owns '{left_path}' and "
                            f"{right_id} owns '{right_path}' without dependency ordering"
                        )
                        ownership_conflicts.append(msg)
                        conflicts.append(msg)

    known_state_ids = list(
        dict.fromkeys(
            [str(w) for w in worker_wo_ids + blocked_wo_ids + failed_wo_ids]
            + [str(w) for w in completed_wo_ids]
            + ([str(getattr(state, "gitops_wo_id", None))] if getattr(state, "gitops_wo_id", None) else [])
            + ([str(recovery_wo_id)] if recovery_wo_id else [])
            + ([str(executing_wo_id)] if executing_wo_id else [])
            + [str(w) for w in worker_blockers.keys()]
            + [str(w) for w in qa_review_ops.keys()]
        )
    )

    has_wo_store = bool(
        reg.records
        or reg.duplicates
        or reg.mismatches
        or reg.contracts
        or (root / ".sync" / "runtime" / "authoring-batches.json").is_file()
    )
    for wid in known_state_ids:
        status = reg.status_of(wid)
        if status == "COMPLETED":
            if wid not in completed_wo_ids:
                completed_wo_ids.append(wid)
            for lst in (worker_wo_ids, blocked_wo_ids, failed_wo_ids):
                while wid in lst:
                    lst.remove(wid)
            worker_blockers.pop(wid, None)
            dep_waits.pop(wid, None)
            qa_review_ops.pop(wid, None)
            if recovery_wo_id == wid:
                recovery_wo_id = None
            if executing_wo_id == wid:
                executing_wo_id = None
            terminal_synced.append(f"{wid}:COMPLETED")
        elif status == "CANCELLED":
            if wid not in superseded_wo_ids:
                superseded_wo_ids.append(wid)
            for lst in (worker_wo_ids, blocked_wo_ids, failed_wo_ids):
                while wid in lst:
                    lst.remove(wid)
            worker_blockers.pop(wid, None)
            dep_waits.pop(wid, None)
            qa_review_ops.pop(wid, None)
            if recovery_wo_id == wid:
                recovery_wo_id = None
            if executing_wo_id == wid:
                executing_wo_id = None
            terminal_synced.append(f"{wid}:CANCELLED")
        elif has_wo_store and status is None and (
            wid in completed_wo_ids
            or wid == getattr(state, "gitops_wo_id", None)
            or wid not in reg.contracts
        ):
            # Synthesized integration/plan-deviation/bootstrap tokens remain owned by review flow unless missing regular WO
            if str(wid).startswith(("PLAN_DEV_", "WO-000")):
                continue
            if wid in completed_wo_ids or wid == getattr(state, "gitops_wo_id", None):
                conflicts.append(
                    f"Terminal work order {wid} is recorded in RunState but has no canonical work-order record"
                )
                continue
            deps_on_orphan = active_dependents.get(wid, [])
            if deps_on_orphan:
                conflicts.append(
                    f"Phantom work order {wid} has no canonical file/contract but is referenced by active orders: {', '.join(deps_on_orphan)}"
                )
            else:
                for lst in (worker_wo_ids, blocked_wo_ids, failed_wo_ids):
                    while wid in lst:
                        lst.remove(wid)
                worker_blockers.pop(wid, None)
                dep_waits.pop(wid, None)
                qa_review_ops.pop(wid, None)
                if recovery_wo_id == wid:
                    recovery_wo_id = None
                if executing_wo_id == wid:
                    executing_wo_id = None
                removed_orphans.append(wid)
                append_audit(
                    root,
                    {"action": "reconcile_orphan_wo", "work_order": wid, "reason": "no canonical bucket file or contract"},
                    actor="supervisor",
                )

    state.worker_wo_ids = worker_wo_ids
    state.completed_wo_ids = completed_wo_ids
    state.blocked_wo_ids = blocked_wo_ids
    state.failed_wo_ids = failed_wo_ids
    state.superseded_wo_ids = superseded_wo_ids
    state.recovery_wo_id = recovery_wo_id
    state.executing_wo_id = executing_wo_id
    return {
        "registry": reg,
        "conflicts": conflicts,
        "ownership_conflicts": ownership_conflicts,
        "removed_orphans": removed_orphans,
        "terminal_synced": terminal_synced,
    }


__all__ = [
    "ALL_WORK_ORDER_BUCKETS",
    "AUDIT_REL",
    "CanonicalWorkOrderRegistry",
    "CODE_AFFECTING_FIELDS",
    "Dependent",
    "JOURNAL_REL",
    "WORK_ORDER_BUCKETS",
    "WorkOrderGraph",
    "WorkOrderNode",
    "WorkOrderRef",
    "append_audit",
    "block_work_order_timeout",
    "blocking_operation_for",
    "cancel_work_order",
    "cleanup_cancelled_operation",
    "contract_revision",
    "dependency_graph",
    "deliverable_paths_overlap",
    "finalize_operation",
    "heal_work_order_graph",
    "journal_dir",
    "load_all_work_orders",
    "load_operations",
    "load_work_order",
    "mark_dependents_stale",
    "new_operation_id",
    "normalize_deliverable_path",
    "prune_journal",
    "read_audit",
    "record_pending",
    "REVALIDATION_SAFE_FIELDS",
    "reconcile_operations",
    "reconcile_run_state_work_orders",
    "scan_canonical_work_orders",
    "sync_work_order_index_counts",
    "sha256_bytes",
    "sha256_file",
    "sha256_text",
    "stale_requires_rework",
    "stale_sources",
    "stale_sources_resolved",
    "transitive_dependents",
    "unresolved_operations",
    "utc_now",
]
