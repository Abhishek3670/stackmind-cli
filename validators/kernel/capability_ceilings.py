"""Structured Role/WO-Type/Phase Capability Ceilings, Restricted Glob Grammar & Promotion Triage.

Phase 4 trust-boundary primitives:
1. Decidable restricted glob grammar built on Phase 1 canonicalize_workspace_rel_path().
2. Capability ceilings keyed strictly on (role, work_order.type, phase) — never prose.
3. Grant-diff escalation payloads routing unauthorized widening to WAITING_FOR_HUMAN.
4. Deterministic promotion triage: auto-drop cache junk, auto-reject out-of-scope diffs,
   escalate only on explicit widening requests.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from validators.kernel.sandbox import HostBoundaryError, VerifiedSnapshot, canonicalize_workspace_rel_path

ALWAYS_DENIED_PREFIXES: tuple[str, ...] = (".git/**", ".sync/**", ".env")

PROMOTION_JUNK_DIRS: frozenset[str] = frozenset({
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    ".stackmind_qa_overlay",
})

PROMOTION_JUNK_GLOBS: tuple[str, ...] = (
    "*.pyc",
    "*.pyo",
    "*.tmp",
)

PROMOTION_JUNK_NAMES: frozenset[str] = frozenset({
    ".coverage",
    ".DS_Store",
    "Thumbs.db",
})

EXECUTION_BEARING_NAMES: frozenset[str] = frozenset({
    "conftest.py",
    "setup.py",
    "setup.cfg",
    "pyproject.toml",
    "sitecustomize.py",
    "usercustomize.py",
    "tox.ini",
    "noxfile.py",
    ".pre-commit-config.yaml",
    ".envrc",
    ".gitattributes",
    "dockerfile",
})

EXECUTION_BEARING_EXTS: tuple[str, ...] = (".pth", ".dockerfile")
EXECUTION_BEARING_PREFIXES: tuple[str, ...] = (".github/workflows/", ".git/hooks/")
EXECUTION_BEARING_EXACT: frozenset[str] = frozenset({".vscode/tasks.json"})

_EXT_RE = re.compile(r"^[A-Za-z0-9_]+$")
_SHORT_83_SEGMENT_RE = re.compile(r"^[^/]*~\d+(?:\.[^/]*)?$")

_ROLE_ALIASES: dict[str, str] = {
    "claude": "architect",
    "architecture": "architect",
    "architect": "architect",
    "gemini": "frontend",
    "frontend": "frontend",
    "codex": "backend",
    "backend": "backend",
    "gemma": "qa",
    "qa": "qa",
    "quality": "qa",
    "local-llm": "gitops",
    "gitops": "gitops",
}

_FRONTEND_CEILING: tuple[str, ...] = (
    "frontend/**",
    "assets/**",
    "static/**",
    "templates/**",
    "public/**",
    "src/frontend/**",
    "src/ui/**",
    "src/**/*.html",
    "src/**/*.css",
    "src/**/*.js",
    "src/**/*.jsx",
    "src/**/*.ts",
    "src/**/*.tsx",
    "tests/frontend/**",
    "tests/**",
    "*.html",
    "*.css",
    "*.js",
    "*.jsx",
    "*.ts",
    "*.tsx",
)

_BACKEND_CEILING: tuple[str, ...] = (
    "src/**",
    "app/**",
    "backend/**",
    "api/**",
    "db/**",
    "tests/**",
    "docs/**",
    "*.py",
    "pyproject.toml",
    "requirements.txt",
    "setup.py",
    "package.json",
    "README.md",
)

_QA_EXEC_CEILING: tuple[str, ...] = ("tests/**", "tests_qa/**")

_GITOPS_CEILING: tuple[str, ...] = ("VERSION.md", "CHANGELOG.md", "README.md", "pyproject.toml")


class RestrictedGlobError(ValueError):
    """Raised when a glob rule falls outside the decidable restricted grammar or fails canonicalization."""


class ScopeCeilingEscalationError(PermissionError):
    """Raised when an amendment or promotion requires human approval via a structured grant diff."""

    def __init__(
        self,
        message: str,
        *,
        grant_diff: dict[str, Any],
        escalation_path: Path | None = None,
    ) -> None:
        super().__init__(message)
        self.grant_diff = grant_diff
        self.escalation_path = escalation_path
        self.phase = "WAITING_FOR_HUMAN"


@dataclass(frozen=True)
class RestrictedGlob:
    """Canonical representation of a decidable workspace path/glob pattern.

    Supported forms only:
      - ``exact``:       ``src/app.py``
      - ``ext``:         ``*.html``
      - ``dir``:         ``assets/*``
      - ``dir_ext``:     ``assets/*.css``
      - ``subtree``:     ``tests/**``
      - ``subtree_ext``: ``tests/**/*.py``
    """

    raw: str
    kind: str
    prefix: str
    ext: str = ""

    @property
    def prefix_lower(self) -> str:
        return self.prefix.lower()

    @property
    def ext_lower(self) -> str:
        return self.ext.lower()


def _validate_prefix(prefix: str) -> str:
    """Validate directory/file prefix using Phase 1 canonicalize_workspace_rel_path + 8.3 short-name guard."""
    try:
        canon = canonicalize_workspace_rel_path(prefix)
    except HostBoundaryError as exc:
        raise RestrictedGlobError(str(exc)) from exc
    for seg in canon.split("/"):
        if _SHORT_83_SEGMENT_RE.match(seg):
            raise RestrictedGlobError(f"Windows 8.3 short-name style segment forbidden in rule: {prefix!r}")
    return canon


def parse_restricted_glob(pattern: str) -> RestrictedGlob:
    """Parse and canonicalize a restricted glob rule or raise RestrictedGlobError."""
    if not isinstance(pattern, str) or not pattern.strip():
        raise RestrictedGlobError("Glob rule must be a non-empty string")
    raw = pattern.strip().replace("\\", "/")
    while raw.startswith("./"):
        raw = raw[2:]
    raw = raw.rstrip("/")
    if not raw or raw in ("*", "**"):
        raise RestrictedGlobError(f"Unbounded root wildcard forbidden: {pattern!r}")
    if any(ch in raw for ch in ("?", "[", "]", "{", "}", ":")):
        raise RestrictedGlobError(f"Unsupported wildcard/drive syntax in restricted glob: {pattern!r}")

    # Root extension glob: *.ext
    if raw.startswith("*."):
        ext_body = raw[2:]
        if "/" in ext_body or not _EXT_RE.match(ext_body):
            raise RestrictedGlobError(f"Invalid extension pattern: {pattern!r}")
        return RestrictedGlob(raw=raw, kind="ext", prefix="", ext=f".{ext_body}")

    # Subtree extension glob: <dir>/**/*.<ext>
    if "/**/*." in raw:
        dir_part, ext_body = raw.split("/**/*.", 1)
        if not dir_part or "/" in ext_body or "*" in dir_part or not _EXT_RE.match(ext_body):
            raise RestrictedGlobError(f"Invalid subtree extension glob: {pattern!r}")
        return RestrictedGlob(raw=raw, kind="subtree_ext", prefix=_validate_prefix(dir_part), ext=f".{ext_body}")

    # Subtree recursive glob: <dir>/**
    if raw.endswith("/**"):
        dir_part = raw[:-3]
        if not dir_part or "*" in dir_part:
            raise RestrictedGlobError(f"Invalid subtree glob: {pattern!r}")
        return RestrictedGlob(raw=raw, kind="subtree", prefix=_validate_prefix(dir_part))

    # Direct child extension glob: <dir>/*.<ext>
    if "/*." in raw:
        dir_part, ext_body = raw.split("/*.", 1)
        if not dir_part or "/" in ext_body or "*" in dir_part or not _EXT_RE.match(ext_body):
            raise RestrictedGlobError(f"Invalid directory extension glob: {pattern!r}")
        return RestrictedGlob(raw=raw, kind="dir_ext", prefix=_validate_prefix(dir_part), ext=f".{ext_body}")

    # Direct child wildcard: <dir>/*
    if raw.endswith("/*"):
        dir_part = raw[:-2]
        if not dir_part or "*" in dir_part:
            raise RestrictedGlobError(f"Invalid directory wildcard glob: {pattern!r}")
        return RestrictedGlob(raw=raw, kind="dir", prefix=_validate_prefix(dir_part))

    # Reject any remaining wildcard stars
    if "*" in raw:
        raise RestrictedGlobError(f"Wildcard position outside restricted grammar: {pattern!r}")

    return RestrictedGlob(raw=raw, kind="exact", prefix=_validate_prefix(raw))


def _dir_of(canon_path: str) -> str:
    return canon_path.rsplit("/", 1)[0] if "/" in canon_path else ""


def _under_subtree(candidate_prefix: str, root_prefix: str) -> bool:
    return candidate_prefix == root_prefix or candidate_prefix.startswith(root_prefix + "/")


def is_glob_subset(child: str | RestrictedGlob, parent: str | RestrictedGlob) -> bool:
    """Decide mathematically whether every path matched by `child` is also matched by `parent`."""
    c = child if isinstance(child, RestrictedGlob) else parse_restricted_glob(child)
    p = parent if isinstance(parent, RestrictedGlob) else parse_restricted_glob(parent)

    cp, pe = c.prefix_lower, p.prefix_lower
    ce, pext = c.ext_lower, p.ext_lower

    if p.kind == "exact":
        return c.kind == "exact" and cp == pe

    if p.kind == "dir":
        if c.kind == "exact":
            return _dir_of(cp) == pe
        return c.kind in ("dir", "dir_ext") and cp == pe

    if p.kind == "dir_ext":
        if c.kind == "exact":
            return _dir_of(cp) == pe and cp.endswith(pext)
        return c.kind == "dir_ext" and cp == pe and ce == pext

    if p.kind == "subtree":
        if c.kind in ("ext",):
            return False  # root *.ext matches files outside subtree <pe>/
        return _under_subtree(cp, pe)

    if p.kind == "subtree_ext":
        if c.kind == "exact":
            return _under_subtree(cp, pe) and cp.endswith(pext)
        if c.kind in ("dir_ext", "subtree_ext"):
            return _under_subtree(cp, pe) and ce == pext
        return False

    if p.kind == "ext":
        if c.kind == "exact":
            return cp.endswith(pext)
        if c.kind in ("ext", "dir_ext", "subtree_ext"):
            return ce == pext
        return False

    return False


def matches_restricted_glob(rel_path: str, rule: str | RestrictedGlob) -> bool:
    """Match a concrete canonical workspace path against a restricted glob."""
    canon = _validate_prefix(rel_path)
    return is_glob_subset(RestrictedGlob(raw=canon, kind="exact", prefix=canon), rule)


def normalize_role(role: str | None) -> str:
    key = str(role or "").strip().lower()
    return _ROLE_ALIASES.get(key, key or "unknown")


@dataclass(frozen=True)
class RoleCapabilityCeiling:
    role: str
    wo_type: str
    phase: str
    allow: tuple[str, ...]
    deny: tuple[str, ...]
    write_mode: str


def capability_ceiling_for(*, role: str, wo_type: str, phase: str) -> RoleCapabilityCeiling:
    """Compute the hard capability ceiling from (role, work_order.type, phase) — never from prose."""
    norm_role = normalize_role(role)
    norm_type = str(wo_type or "FEATURE").strip().upper() or "FEATURE"
    norm_phase = str(phase or "executing").strip().lower() or "executing"

    if norm_type in ("AUDIT", "RESEARCH") and norm_role != "architect":
        return RoleCapabilityCeiling(
            role=norm_role,
            wo_type=norm_type,
            phase=norm_phase,
            allow=(),
            deny=ALWAYS_DENIED_PREFIXES,
            write_mode="read-only",
        )

    if norm_role == "qa":
        if norm_phase in ("qa_review", "final_review", "planning", "gitops"):
            return RoleCapabilityCeiling(
                role="qa",
                wo_type=norm_type,
                phase=norm_phase,
                allow=(),
                deny=ALWAYS_DENIED_PREFIXES,
                write_mode="read-only",
            )
        return RoleCapabilityCeiling(
            role="qa",
            wo_type=norm_type,
            phase=norm_phase,
            allow=_QA_EXEC_CEILING,
            deny=ALWAYS_DENIED_PREFIXES,
            write_mode="read-write",
        )

    if norm_role == "frontend":
        if norm_phase in ("qa_review", "final_review", "planning", "gitops"):
            return RoleCapabilityCeiling(
                role="frontend",
                wo_type=norm_type,
                phase=norm_phase,
                allow=(),
                deny=ALWAYS_DENIED_PREFIXES,
                write_mode="read-only",
            )
        return RoleCapabilityCeiling(
            role="frontend",
            wo_type=norm_type,
            phase=norm_phase,
            allow=_FRONTEND_CEILING,
            deny=ALWAYS_DENIED_PREFIXES,
            write_mode="read-write",
        )

    if norm_role == "backend":
        if norm_phase in ("qa_review", "final_review", "planning", "gitops"):
            return RoleCapabilityCeiling(
                role="backend",
                wo_type=norm_type,
                phase=norm_phase,
                allow=(),
                deny=ALWAYS_DENIED_PREFIXES,
                write_mode="read-only",
            )
        return RoleCapabilityCeiling(
            role="backend",
            wo_type=norm_type,
            phase=norm_phase,
            allow=_BACKEND_CEILING,
            deny=ALWAYS_DENIED_PREFIXES,
            write_mode="read-write",
        )

    if norm_role == "gitops":
        if norm_phase in ("qa_review", "planning"):
            return RoleCapabilityCeiling(
                role="gitops",
                wo_type=norm_type,
                phase=norm_phase,
                allow=(),
                deny=ALWAYS_DENIED_PREFIXES,
                write_mode="read-only",
            )
        return RoleCapabilityCeiling(
            role="gitops",
            wo_type=norm_type,
            phase=norm_phase,
            allow=_GITOPS_CEILING,
            deny=ALWAYS_DENIED_PREFIXES,
            write_mode="read-write",
        )

    if norm_role == "architect":
        if norm_phase == "planning":
            return RoleCapabilityCeiling(
                role="architect",
                wo_type=norm_type,
                phase=norm_phase,
                allow=(".sync/playbook/*.md", "PLAN.md", "ARCHITECTURE.md", "README.md"),
                deny=(".git/**", ".env"),
                write_mode="read-write",
            )
        return RoleCapabilityCeiling(
            role="architect",
            wo_type=norm_type,
            phase=norm_phase,
            allow=("PLAN.md", "ARCHITECTURE.md", "README.md", ".sync/decisions/**"),
            deny=(".git/**", ".env"),
            write_mode="read-write",
        )

    # Unknown role fails closed.
    return RoleCapabilityCeiling(
        role=norm_role,
        wo_type=norm_type,
        phase=norm_phase,
        allow=(),
        deny=ALWAYS_DENIED_PREFIXES,
        write_mode="read-only",
    )


@dataclass(frozen=True)
class CeilingCheckResult:
    allowed: bool
    ceiling: RoleCapabilityCeiling
    violations: tuple[str, ...]
    reasons: tuple[str, ...]


def check_contract_against_ceiling(
    *,
    allow_rules: Sequence[str],
    role: str,
    wo_type: str,
    phase: str,
    wo_description: str | None = None,
) -> CeilingCheckResult:
    """Verify every allow rule sits within the structured capability ceiling (prose is explicitly discarded)."""
    _ = wo_description  # Prose MUST NEVER influence capability ceilings.
    ceiling = capability_ceiling_for(role=role, wo_type=wo_type, phase=phase)
    violations: list[str] = []
    reasons: list[str] = []

    for rule in allow_rules:
        rule_str = str(rule or "").strip()
        if not rule_str:
            violations.append(rule_str)
            reasons.append("empty allow rule rejected")
            continue
        try:
            parsed = parse_restricted_glob(rule_str)
        except RestrictedGlobError as exc:
            violations.append(rule_str)
            reasons.append(f"{rule_str}: invalid restricted glob ({exc})")
            continue

        # Enforce mandatory deny ceiling (never allow .sync/**, .git/**, .env*)
        denied_hit = any(is_glob_subset(parsed, d) for d in ceiling.deny) or _hits_secret_dotfile(parsed.prefix_lower)
        if denied_hit:
            violations.append(rule_str)
            reasons.append(f"{rule_str}: hits hard-denied boundary {ceiling.deny}")
            continue

        if not any(is_glob_subset(parsed, c_rule) for c_rule in ceiling.allow):
            violations.append(rule_str)
            reasons.append(
                f"{rule_str}: exceeds ({ceiling.role}, {ceiling.wo_type}, {ceiling.phase}) ceiling {ceiling.allow}"
            )

    return CeilingCheckResult(
        allowed=not violations,
        ceiling=ceiling,
        violations=tuple(violations),
        reasons=tuple(reasons),
    )


def compute_grant_diff_sha256(grant_diff: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 over immutable grant-diff fields so approvals bind to the exact displayed diff."""
    import hashlib

    canonical_body = {
        "wo_id": str(grant_diff.get("wo_id") or ""),
        "role": str(grant_diff.get("role") or ""),
        "wo_type": str(grant_diff.get("wo_type") or ""),
        "phase": str(grant_diff.get("phase") or ""),
        "current_allow": list(grant_diff.get("current_allow") or ()),
        "requested_allow": list(grant_diff.get("requested_allow") or ()),
        "violations": list(grant_diff.get("violations") or ()),
        "execution_bearing_paths": list(grant_diff.get("execution_bearing_paths") or ()),
    }
    raw = json.dumps(canonical_body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def build_grant_diff(
    *,
    wo_id: str,
    role: str,
    wo_type: str,
    phase: str,
    current_allow: Sequence[str],
    requested_allow: Sequence[str],
    reason: str,
    violations: Sequence[str] = (),
    ceiling_allow: Sequence[str] = (),
    execution_bearing_paths: Sequence[str] = (),
) -> dict[str, Any]:
    """Construct an auditable grant diff payload with content hash for WAITING_FOR_HUMAN approval."""
    cur = list(dict.fromkeys(str(x) for x in current_allow if str(x).strip()))
    req = list(dict.fromkeys(str(x) for x in requested_allow if str(x).strip()))
    cur_set = set(cur)
    req_set = set(req)
    diff: dict[str, Any] = {
        "wo_id": wo_id,
        "role": normalize_role(role),
        "wo_type": str(wo_type).upper(),
        "phase": str(phase).lower(),
        "status": "WAITING_FOR_HUMAN",
        "reason": str(reason).strip(),
        "current_allow": cur,
        "requested_allow": req,
        "added_grants": [r for r in req if r not in cur_set],
        "removed_grants": [c for c in cur if c not in req_set],
        "violations": list(violations),
        "ceiling_allow": list(ceiling_allow),
        "execution_bearing_paths": list(execution_bearing_paths),
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    }
    diff["grant_diff_sha256"] = compute_grant_diff_sha256(diff)
    return diff


def record_grant_diff_escalation(store: Any, grant_diff: Mapping[str, Any]) -> Path:
    """Persist a WAITING_FOR_HUMAN grant diff record inside ControlStore recovery/."""
    wo_id = os.path.basename(str(grant_diff.get("wo_id") or "unknown")).replace(".yaml", "").strip()
    rel = f"recovery/grant_diff_{wo_id}.json"
    return store.write_control_text(rel, json.dumps(dict(grant_diff), indent=2))


def escalate_grant_diff_to_human(state: Any, grant_diff: Mapping[str, Any]) -> None:
    """Transition a supervisor RunState object to Phase.WAITING_FOR_HUMAN carrying the exact grant diff."""
    from validators.kernel.daemon.supervisor.phases import Phase

    state.phase = Phase.WAITING_FOR_HUMAN
    setattr(state, "pending_grant_diff", dict(grant_diff))
    added = ", ".join(str(x) for x in (grant_diff.get("added_grants") or ()))
    setattr(
        state,
        "blocker_reason",
        f"Scope widening requires human approval (grant diff: +{added})",
    )


def _hits_secret_dotfile(path_or_prefix_lower: str) -> bool:
    p = path_or_prefix_lower.strip("/")
    return p == ".env" or p.startswith(".env.") or p.endswith("/.env") or "/.env." in p


def _is_promotion_junk(rel_path: str) -> bool:
    canon = canonicalize_workspace_rel_path(rel_path)
    parts = canon.split("/")
    base = parts[-1]
    if any(seg in PROMOTION_JUNK_DIRS for seg in parts[:-1]):
        return True
    if base in PROMOTION_JUNK_NAMES or base.startswith(".coverage."):
        return True
    for pat in PROMOTION_JUNK_GLOBS:
        try:
            if matches_restricted_glob(canon, pat):
                return True
        except RestrictedGlobError:
            continue
    return False


def is_execution_bearing_path(canon_path: str) -> bool:
    """Return True for files that execute code automatically on import, pytest, setup, or tooling load."""
    low = str(canon_path or "").replace("\\", "/").strip().lstrip("/").lower()
    if not low:
        return False
    base = low.rsplit("/", 1)[-1]
    if base in EXECUTION_BEARING_NAMES:
        return True
    if low in EXECUTION_BEARING_EXACT:
        return True
    if any(low.startswith(pref) for pref in EXECUTION_BEARING_PREFIXES):
        return True
    if any(base.endswith(ext) for ext in EXECUTION_BEARING_EXTS):
        return True
    return False


def _rule_matches_path_safe(canon_path: str, rule: str) -> bool:
    try:
        return matches_restricted_glob(canon_path, rule)
    except RestrictedGlobError:
        return False


@dataclass(frozen=True)
class PromotionTriageResult:
    promotable: tuple[str, ...]
    dropped_junk: tuple[str, ...]
    rejected_out_of_scope: tuple[str, ...]
    escalate_paths: tuple[str, ...]
    requires_human_escalation: bool
    grant_diff: dict[str, Any] | None = None


def triage_promotion_snapshot(
    snapshot: VerifiedSnapshot,
    *,
    contract: Any,
    explicit_widening_requests: Sequence[str] = (),
    approved_execution_paths: Sequence[str] = (),
    reason: str = "Explicit scope widening or execution-bearing deliverable requires human approval",
) -> PromotionTriageResult:
    """Classify snapshot files into auto-dropped junk, promotable, auto-rejected out-of-scope, or human escalation."""
    snapshot.verify_integrity()
    widening_norm: list[str] = []
    for item in explicit_widening_requests:
        try:
            widening_norm.append(canonicalize_workspace_rel_path(str(item)))
        except HostBoundaryError:
            widening_norm.append(str(item).replace("\\", "/").strip().lstrip("/"))
    widening_set = set(widening_norm)
    approved_exec_set = {
        str(p).replace("\\", "/").strip().lstrip("/").lower()
        for p in approved_execution_paths
        if str(p).strip()
    }

    allow_rules = tuple(getattr(contract, "allow", ()) or ())
    deny_rules = tuple(getattr(contract, "deny", ()) or ()) + ALWAYS_DENIED_PREFIXES

    promotable: list[str] = []
    dropped_junk: list[str] = []
    rejected_out_of_scope: list[str] = []
    escalate_paths: list[str] = []
    exec_bearing_hits: list[str] = []

    for raw_rel in sorted(snapshot.files):
        canon = canonicalize_workspace_rel_path(raw_rel)
        if _is_promotion_junk(canon):
            dropped_junk.append(canon)
            continue

        in_allow = any(_rule_matches_path_safe(canon, r) for r in allow_rules)
        in_deny = any(_rule_matches_path_safe(canon, d) for d in deny_rules) or _hits_secret_dotfile(canon.lower())
        if in_allow and not in_deny:
            if is_execution_bearing_path(canon) and canon.lower() not in approved_exec_set:
                escalate_paths.append(canon)
                exec_bearing_hits.append(canon)
            else:
                promotable.append(canon)
        elif canon in widening_set:
            escalate_paths.append(canon)
        else:
            rejected_out_of_scope.append(canon)

    # Also include explicit widening requests not yet present in snapshot as escalation items
    for w_path in widening_norm:
        if w_path not in escalate_paths and w_path not in promotable:
            in_allow = any(_rule_matches_path_safe(w_path, r) for r in allow_rules)
            in_deny = any(_rule_matches_path_safe(w_path, d) for d in deny_rules) or _hits_secret_dotfile(w_path.lower())
            if not (in_allow and not in_deny):
                escalate_paths.append(w_path)

    requires_escalation = bool(escalate_paths)
    grant_diff: dict[str, Any] | None = None
    if requires_escalation:
        grant_diff = build_grant_diff(
            wo_id=str(getattr(contract, "work_order", "UNKNOWN")),
            role=str(getattr(contract, "agent_id", "unknown")),
            wo_type="PROMOTION",
            phase="executing",
            current_allow=allow_rules,
            requested_allow=[*allow_rules, *escalate_paths],
            reason=reason,
            violations=escalate_paths,
            execution_bearing_paths=exec_bearing_hits,
        )

    return PromotionTriageResult(
        promotable=tuple(promotable),
        dropped_junk=tuple(dropped_junk),
        rejected_out_of_scope=tuple(rejected_out_of_scope),
        escalate_paths=tuple(escalate_paths),
        requires_human_escalation=requires_escalation,
        grant_diff=grant_diff,
    )


__all__ = [
    "ALWAYS_DENIED_PREFIXES",
    "CeilingCheckResult",
    "PROMOTION_JUNK_GLOBS",
    "PROMOTION_JUNK_NAMES",
    "PromotionTriageResult",
    "RestrictedGlob",
    "RestrictedGlobError",
    "RoleCapabilityCeiling",
    "ScopeCeilingEscalationError",
    "build_grant_diff",
    "capability_ceiling_for",
    "check_contract_against_ceiling",
    "compute_grant_diff_sha256",
    "escalate_grant_diff_to_human",
    "is_execution_bearing_path",
    "is_glob_subset",
    "matches_restricted_glob",
    "normalize_role",
    "parse_restricted_glob",
    "record_grant_diff_escalation",
    "triage_promotion_snapshot",
]
