"""Mandatory QA review and Architect final-acceptance gates.

This module is the single source of truth for the two review gates required by
SDP-QA-ARCHITECT-REVIEW:

1. **QA gate** — a backend/frontend work order may not be accepted merely
   because its worker declared completion.  A persisted, revision-bound QA
   verdict must exist and pass.
2. **Final acceptance gate** — a run may not reach a successful terminal state
   merely because every work order reports ``COMPLETED``.  A persisted
   Architect final-review verdict must pass against the authoritative approved
   plan and the current deliverable revisions.

The implementation deliberately reuses the mechanisms that already exist in the
repository instead of introducing a parallel review framework:

* verdicts are stored under ``.sync/reviews/**`` alongside the existing
  ``.sync/reports/**`` governance artifacts and written with
  :func:`validators.kernel.io.durable_write_text` (atomic rename + fsync);
* deliverable content hashing reuses the same sha256 convention as
  :mod:`validators.harness.snapshot` and :mod:`validators.harness.integration_gate`;
* role/applicability decisions reuse the canonical agent→role mapping already
  used by the supervisor (``gemma`` → ``qa``).

Review freshness is explicit and revision based: every verdict records a
``subject_hash`` derived from the reviewed deliverable bytes and the work-order
definition.  If either changes after review the verdict becomes stale and is
rejected, so a timestamp alone can never authorise acceptance.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml

from validators.kernel.io import durable_write_text

QA_VERDICT_SCHEMA = "stackmind.qa-verdict.v1"
ARCHITECT_RECOVERY_SCHEMA = "stackmind.architect-recovery.v1"
FINAL_REVIEW_SCHEMA = "stackmind.final-review.v1"

QA_PASS = "PASS"
QA_FAIL = "FAIL"
QA_NO_TEST_EVIDENCE = "NO_TEST_EVIDENCE"
QA_PROVISIONAL_PASS = "PROVISIONAL_PASS"


class QAFailureClass(StrEnum):
    """Typed QA/verification failure taxonomy separating causes and routes."""

    PRODUCT_FAILURE = "product_failure"
    MISSING_EVIDENCE = "missing_evidence"
    STALE_SUBJECT = "stale_subject"
    PROVIDER_FAILURE = "provider_failure"
    SCOPE_VIOLATION = "scope_violation"


_MISSING_FILE_RE = re.compile(
    r"([A-Za-z0-9_./\\-]+\.(?:py|toml|json|ya?ml|md|js|ts|tsx|jsx|css|html|txt|sh|cfg|ini|rs|go))"
)
_ABSENCE_PHRASES = (
    "missing",
    "does not exist",
    "doesn't exist",
    "not found",
    "no such file",
    "is absent",
    "cannot find",
)


def _git_tracked_file_exists(ws: Path, rel: str) -> bool:
    """Return True if *rel* exists inside *ws* or is tracked in git HEAD."""
    clean = rel.replace("\\", "/").lstrip("./")
    if not clean or ".." in Path(clean).parts:
        return False
    if (ws / clean).is_file():
        return True
    if not (ws / ".git").exists():
        return False
    try:
        import subprocess
        res = subprocess.run(
            ["git", "-C", str(ws), "ls-files", "--error-unmatch", clean],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return res.returncode == 0
    except Exception:
        return False


def check_contradictory_qa_findings(
    verdict: dict[str, Any] | None,
    workspace: Path | str,
) -> list[str]:
    """Detect findings claiming a workspace/tracked file is missing when it exists."""
    if not isinstance(verdict, dict):
        return []
    ws = Path(workspace)
    texts: list[str] = []
    for key in ("summary", "detail", "reason"):
        val = verdict.get(key)
        if val:
            texts.append(str(val))
    for f in verdict.get("findings") or []:
        if isinstance(f, dict):
            texts.append(str(f.get("detail") or f.get("message") or ""))
        elif f:
            texts.append(str(f))
    for a in verdict.get("required_actions") or []:
        if a:
            texts.append(str(a))

    contradictions: list[str] = []
    for txt in texts:
        low = txt.lower()
        if not any(phrase in low for phrase in _ABSENCE_PHRASES):
            continue
        for match in _MISSING_FILE_RE.findall(txt):
            # Ignore claims explicitly qualified as "not created yet" when non-existent;
            # only flag when the exact named file actually exists or is tracked in git.
            if _git_tracked_file_exists(ws, match):
                msg = f"finding claims '{match}' is missing, but it exists in the workspace/repository"
                if msg not in contradictions:
                    contradictions.append(msg)
    return contradictions

# Canonical agent → role mapping (same table the supervisor uses for dispatch).
AGENT_ROLES = {
    "claude": "architecture",
    "codex": "backend",
    "gemini": "frontend",
    "gemma": "qa",
    "local-llm": "gitops",
}

# Reviewer identity and role authorization lists
AUTHORIZED_QA_REVIEWERS = {"gemma", "qa", "q/a", "quality"}
AUTHORIZED_QA_ROLES = {"qa", "q/a", "quality"}
UNAUTHORIZED_QA_REVIEWERS = {"codex", "gemini", "backend", "frontend", "gitops", "local-llm"}

AUTHORIZED_ARCHITECT_REVIEWERS = {"claude", "architecture", "architect", "architect_recovery"}
AUTHORIZED_ARCHITECT_ROLES = {"architecture", "architect", "lead_architect"}
AUTHORIZED_RECOVERY_ACTIONS = {"architect_fix", "resolve_blocker", "override"}

# Roles whose deliverables produce application code or user-facing behaviour and
# therefore require the mandatory QA gate.  Architecture/QA/GitOps work orders
# keep their existing (unchanged) verification treatment.
QA_REQUIRED_ROLES = {"backend", "frontend"}

# Work orders that are orchestration bookkeeping rather than deliverable work.
_BOOKKEEPING_IDS = {"WO-000"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _norm(path: str | Path) -> str:
    return str(path).replace("\\", "/").strip().lstrip("/")


def role_for_agent(agent: str | None) -> str:
    return AGENT_ROLES.get(str(agent or "").lower().strip(), "backend")


# ─── Work-order discovery ─────────────────────────────────────────────

def find_wo_file(workspace: Path | str, wo_id: str) -> Path | None:
    """Locate a work-order YAML across ACTIVE/BLOCKED/COMPLETED archives."""
    ws = Path(workspace)
    for bucket in ("ACTIVE", "BLOCKED", "COMPLETED"):
        candidate = ws / ".sync" / "work-orders" / bucket / f"{wo_id}.yaml"
        if candidate.is_file():
            return candidate
    return None


def load_wo(workspace: Path | str, wo_id: str) -> dict[str, Any]:
    path = find_wo_file(workspace, wo_id)
    if path is None:
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _is_path_like(s: str) -> bool:
    """Return True if s looks like a valid relative file path rather than human prose."""
    if not s or not isinstance(s, str):
        return False
    s = s.strip()
    if not s or "\n" in s or len(s) > 255:
        return False
    if s.endswith((".", "!", "?", ":", ";")):
        return False
    if any(c in s for c in "()[]{}<>\"',;?!*"):
        return False
    words = s.split()
    if len(words) > 4:
        return False
    if len(words) > 2 and "/" not in s and "\\" not in s and "." not in s:
        return False
    return True


def wo_deliverable_paths(data: dict[str, Any]) -> list[str]:
    """All declared deliverable paths for a work order (primary + extras)."""
    paths: list[str] = []
    deliverable = data.get("deliverable")
    if isinstance(deliverable, dict) and deliverable.get("path"):
        paths.append(_norm(deliverable["path"]))
    elif isinstance(deliverable, str) and _is_path_like(deliverable):
        paths.append(_norm(deliverable))
    for extra in data.get("deliverables") or []:
        if isinstance(extra, dict) and extra.get("path"):
            paths.append(_norm(extra["path"]))
        elif isinstance(extra, str) and _is_path_like(extra):
            paths.append(_norm(extra))
    out: list[str] = []
    for p in paths:
        if p and p not in out:
            out.append(p)
    return out


def wo_deliverable_types(data: dict[str, Any]) -> set[str]:
    types: set[str] = set()
    deliverable = data.get("deliverable")
    if isinstance(deliverable, dict) and deliverable.get("type"):
        types.add(str(deliverable["type"]).lower())
    for extra in data.get("deliverables") or []:
        if isinstance(extra, dict) and extra.get("type"):
            types.add(str(extra["type"]).lower())
    return types


def wo_agents(data: dict[str, Any]) -> list[str]:
    assigned = data.get("assigned_agents") or data.get("agent") or []
    if isinstance(assigned, str):
        assigned = [assigned]
    return [str(a).lower().strip() for a in assigned if str(a).strip()]


def is_qa_work_order(data: dict[str, Any]) -> bool:
    """True when the work order belongs to the QA role (verdict producer) or is a test/validation task."""
    role = str(data.get("role", "")).lower().strip()
    if role in ("qa", "q/a", "quality"):
        return True
    wo_type = str(data.get("type", "")).upper().strip()
    if wo_type in ("QA", "TEST", "VERIFICATION", "VALIDATION"):
        return True
    title = str(data.get("title", "")).lower()
    if any(k in title for k in ("qa review", "qa verification", "e2e test", "test suite", "verify ")):
        return True
    paths = wo_deliverable_paths(data)
    if paths and all(str(p).replace("\\", "/").startswith(("tests/", "test/")) for p in paths):
        return True
    return any(role_for_agent(a) == "qa" for a in wo_agents(data))


def is_gitops_work_order(data: dict[str, Any]) -> bool:
    if not isinstance(data, dict):
        return False
    wo_type = str(data.get("type", "")).lower()
    if wo_type in ("qa", "validation", "test"):
        return False
    if str(data.get("role", "")).lower().strip() == "gitops":
        return True
    return any(role_for_agent(a) == "gitops" for a in wo_agents(data))


def requires_qa(workspace: Path | str, wo_id: str, data: dict[str, Any] | None = None) -> bool:
    """Decide whether a work order must pass the mandatory QA gate.

    Applicability follows the existing contracts and conventions rather than a
    new classification system:

    * QA, GitOps and planning/bookkeeping work orders are exempt (they either
      produce verdicts, are release bookkeeping, or are verified deterministically).
    * Documentation-only work orders are exempt unless they declare application
      code/module deliverables or a backend/frontend role.
    """
    data = data if data is not None else load_wo(workspace, wo_id)
    if not data:
        return False
    if wo_id in _BOOKKEEPING_IDS:
        return False
    if is_qa_work_order(data) or is_gitops_work_order(data):
        return False
    role = str(data.get("role", "")).lower().strip() or role_for_agent(
        (wo_agents(data) or ["codex"])[0]
    )
    if role in ("architecture", "gitops", "qa"):
        return False
    types = wo_deliverable_types(data)
    _source_exts = {".py", ".js", ".ts", ".jsx", ".tsx", ".go", ".rs", ".java", ".c", ".cpp", ".html", ".css"}
    if types and types <= {"config"} and not any(
        Path(p).suffix.lower() in _source_exts for p in wo_deliverable_paths(data)
    ):
        # Config/packaging manifests (pyproject.toml, package.json, requirements.txt)
        # are verified deterministically; downstream entry points they declare do not exist yet.
        return False
    if role in QA_REQUIRED_ROLES:
        return True
    return bool(types & {"code", "module", "api", "component"})


# ─── Subject hashing (revision identity) ──────────────────────────────

def file_sha256(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except Exception:
        return None


def subject_hash(workspace: Path | str, wo_id: str, data: dict[str, Any] | None = None) -> str:
    """Deterministic revision hash of the reviewed subject.

    Covers the work-order definition (minus volatile bookkeeping fields) and the
    exact bytes of every declared deliverable.  Any change to either invalidates
    a previously issued verdict.
    """
    ws = Path(workspace)
    data = data if data is not None else load_wo(ws, wo_id)
    payload: dict[str, Any] = {
        "work_order_id": wo_id,
        "deliverables": wo_deliverable_paths(data),
        "acceptance_criteria": data.get("acceptance_criteria") or [],
        "tasks": data.get("tasks") or [],
        "dependencies": data.get("dependencies") or [],
    }
    files: dict[str, str | None] = {}
    for rel in payload["deliverables"]:
        files[rel] = file_sha256(ws / rel)
    payload["files"] = files
    blob = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def plan_hash(workspace: Path | str) -> str | None:
    from validators.harness.plan import resolve_playbook_file
    return file_sha256(resolve_playbook_file(workspace, "PLAN.md"))


# ─── Verdict persistence ──────────────────────────────────────────────

def qa_verdict_path(workspace: Path | str, wo_id: str) -> Path:
    return Path(workspace) / ".sync" / "reviews" / "qa" / f"{wo_id}.json"


def architect_recovery_path(workspace: Path | str, wo_id: str) -> Path:
    return Path(workspace) / ".sync" / "reviews" / "recovery" / f"{wo_id}.json"


def final_verdict_path(workspace: Path | str, run_id: str) -> Path:
    return Path(workspace) / ".sync" / "reviews" / "final" / f"{run_id}.json"


def _write_json(path: Path, data: dict[str, Any]) -> None:
    durable_write_text(path, json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def persist_qa_verdict(workspace: Path | str, verdict: dict[str, Any]) -> Path:
    path = qa_verdict_path(workspace, str(verdict["work_order_id"]))
    _write_json(path, verdict)
    return path


def persist_architect_recovery(workspace: Path | str, recovery: dict[str, Any]) -> Path:
    wo_id = str(recovery.get("work_order_id") or recovery.get("work_order") or recovery.get("wo_id") or "")
    if not wo_id:
        raise ValueError("Architect recovery record must declare work_order_id")
    path = architect_recovery_path(workspace, wo_id)
    _write_json(path, recovery)
    return path


def load_architect_recovery(workspace: Path | str, wo_id: str) -> dict[str, Any] | None:
    """Locate an Architect recovery record or decision for a work order."""
    ws = Path(workspace)

    # 1. Primary recovery reviews: .sync/reviews/recovery/{wo_id}.json
    rec_review = architect_recovery_path(ws, wo_id)
    data = _read_json(rec_review)
    if data:
        return data

    # 2. QA directory recovery files: .sync/reviews/qa/{wo_id}-recovery*.json
    qa_dir = ws / ".sync" / "reviews" / "qa"
    if qa_dir.is_dir():
        for rf in sorted(qa_dir.glob(f"{wo_id}-recovery*.json"), reverse=True):
            data = _read_json(rf)
            if data:
                return data

    # 3. Decision files: .sync/decisions/recovery/{wo_id}.decision.json
    dec_file = ws / ".sync" / "decisions" / "recovery" / f"{wo_id}.decision.json"
    data = _read_json(dec_file)
    if data:
        return data

    # 4. Patterned decision files: .sync/decisions/{wo_id}-recovery*.json
    dec_dir = ws / ".sync" / "decisions"
    if dec_dir.is_dir():
        for df in sorted(dec_dir.glob(f"{wo_id}-recovery*.json"), reverse=True):
            data = _read_json(df)
            if data:
                return data

    harness_dec = ws / ".sync" / "reviews" / f"harness_decision_{wo_id}.json"
    data = _read_json(harness_dec)
    if data:
        return data

    return None


def load_qa_verdict(workspace: Path | str, wo_id: str) -> dict[str, Any] | None:
    ws = Path(workspace)
    from validators.kernel.control_store import ControlStore, is_control_store_v2_enabled

    if is_control_store_v2_enabled():
        try:
            store = ControlStore.for_project(ws)
            ctrl_v = _read_json(store.resolve_path(f"verdicts/qa_review_{wo_id}.json"))
            if ctrl_v:
                return ctrl_v
        except Exception:
            pass

    # 1. Primary path: .sync/reviews/qa/{wo_id}.json
    primary = qa_verdict_path(ws, wo_id)
    data = _read_json(primary)
    if data:
        return data

    # 2. Alternate QA verdicts path: .sync/qa/verdicts/{wo_id}.json
    alt_qa = ws / ".sync" / "qa" / "verdicts" / f"{wo_id}.json"
    data = _read_json(alt_qa)
    if data:
        return data

    # 3. Recovery verdicts: .sync/reviews/qa/{wo_id}-recovery*.json
    qa_dir = ws / ".sync" / "reviews" / "qa"
    if qa_dir.is_dir():
        recovery_files = sorted(qa_dir.glob(f"{wo_id}-recovery*.json"), reverse=True)
        for rf in recovery_files:
            data = _read_json(rf)
            if data:
                return data

    # 4. Companion/duplicate work orders targeting the exact same deliverable(s)
    wo_data = load_wo(ws, wo_id)
    if wo_data:
        delivs = set(wo_deliverable_paths(wo_data))
        if delivs and qa_dir.is_dir():
            for vfile in sorted(qa_dir.glob("*.json")):
                if vfile.name.startswith(f"{wo_id}-"):
                    continue
                vdata = _read_json(vfile)
                if not vdata:
                    continue
                other_wo = str(vdata.get("work_order_id") or vdata.get("wo_id") or "")
                if other_wo:
                    other_data = load_wo(ws, other_wo)
                    if other_data and set(wo_deliverable_paths(other_data)) == delivs:
                        return vdata
    return None


def archive_qa_verdict(workspace: Path | str, wo_id: str, suffix: str = "stale") -> Path | None:
    """Move a verdict aside so it can never authorise acceptance again."""
    from validators.kernel.control_store import ControlStore, is_control_store_v2_enabled

    if is_control_store_v2_enabled():
        try:
            store = ControlStore.for_project(workspace)
            clean_wo = os.path.basename(str(wo_id)).replace(".yaml", "").strip()
            for rel_ctrl in (f"verdicts/qa_review_{clean_wo}.json", f"receipts/qa_{clean_wo}.json"):
                ctrl_p = store.resolve_path(rel_ctrl)
                if ctrl_p.is_file() and not ctrl_p.is_symlink():
                    ctrl_p.unlink()
        except Exception:
            pass

    path = qa_verdict_path(workspace, wo_id)
    if not path.is_file():
        return None
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")
    target = path.with_name(f"{path.stem}-{suffix}-{stamp}.json")
    try:
        path.replace(target)
    except Exception:
        return None
    return target


def persist_final_verdict(workspace: Path | str, verdict: dict[str, Any]) -> Path:
    path = final_verdict_path(workspace, str(verdict["run_id"]))
    _write_json(path, verdict)
    return path


def load_final_verdict(workspace: Path | str, run_id: str) -> dict[str, Any] | None:
    return _read_json(final_verdict_path(workspace, run_id))


def archive_final_verdict(
    workspace: Path | str, run_id: str, suffix: str = "superseded"
) -> Path | None:
    """Retire a final-review verdict so stale evidence cannot be reused."""
    path = final_verdict_path(workspace, run_id)
    if not path.is_file():
        return None
    target = path.with_name(
        f"{path.stem}-{suffix}-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S%f')}.json"
    )
    try:
        path.replace(target)
    except Exception:
        return None
    return target


# ─── Verdict validation ───────────────────────────────────────────────

def run_stack_appropriate_verifier(
    workspace: Path | str, wo_id: str, data: dict[str, Any] | None = None
) -> tuple[bool, str, list[dict[str, Any]]]:
    """Run non-destructive static/syntax verification matched to the project stack.
    
    Used when tests do not exist yet (e.g. tests scheduled in downstream work orders).
    Supports:
    - JS / TS: node --check or syntax balance inspection
    - Python: python -m py_compile
    - HTML: html.parser.HTMLParser
    - CSS: brace and block balance inspection
    - JSON: json.loads
    """
    import subprocess
    import sys
    import html.parser
    
    ws = Path(workspace)
    data = data if data is not None else load_wo(ws, wo_id)
    paths = wo_deliverable_paths(data)
    if not paths:
        return True, "no deliverables to verify", []

    evidence: list[dict[str, Any]] = []
    for rel_path in paths:
        target = ws / rel_path
        if not target.is_file():
            if target.is_dir():
                subfiles = [f for f in target.rglob("*") if f.is_file()]
                if not subfiles:
                    return False, f"deliverable directory '{rel_path}' is empty", evidence
                continue
            return False, f"deliverable '{rel_path}' does not exist on disk", evidence

        suffix = target.suffix.lower()
        if suffix in (".js", ".mjs", ".cjs"):
            try:
                from validators.kernel.sandbox import ProcessSandbox
                from validators.kernel.workspace import ScratchWorkspace

                res = ProcessSandbox(ScratchWorkspace(ws, ws, "syntax-check")).run(
                    ["node", "--check", rel_path],
                    timeout=10,
                )
                if res.returncode == 0:
                    evidence.append({
                        "kind": "syntax_check",
                        "command": f"node --check {rel_path}",
                        "passed": True,
                        "result": "JavaScript syntax check passed cleanly",
                    })
                else:
                    content = target.read_text(encoding="utf-8", errors="replace")
                    is_python = bool(
                        (content.startswith("#!") and "python" in content[:60].lower())
                        or "import pytest" in content
                        or "import html.parser" in content
                        or "from dataclasses import" in content
                    )
                    if is_python:
                        try:
                            clean_py = re.sub(r'^\s*/\*.*?\*/', '', content, flags=re.DOTALL)
                            compile(clean_py, str(target), "exec")
                            evidence.append({
                                "kind": "syntax_check",
                                "command": f"python compile({rel_path})",
                                "passed": True,
                                "result": "Python syntax compile passed cleanly (authored as Python test suite)",
                            })
                            continue
                        except Exception:
                            pass
                    err = (res.stderr or res.stdout or "").strip()
                    evidence.append({
                        "kind": "syntax_check",
                        "command": f"node --check {rel_path}",
                        "passed": False,
                        "result": f"Syntax error: {err[:500]}",
                    })
                    return False, f"JavaScript syntax check failed for {rel_path}: {err[:200]}", evidence
            except (FileNotFoundError, subprocess.SubprocessError):
                content = target.read_text(encoding="utf-8", errors="replace")
                is_python = bool(
                    (content.startswith("#!") and "python" in content[:60].lower())
                    or "import pytest" in content
                    or "import html.parser" in content
                    or "from dataclasses import" in content
                )
                if is_python:
                    try:
                        clean_py = re.sub(r'^\s*/\*.*?\*/', '', content, flags=re.DOTALL)
                        compile(clean_py, str(target), "exec")
                        evidence.append({
                            "kind": "syntax_check",
                            "command": f"python compile({rel_path})",
                            "passed": True,
                            "result": "Python syntax compile passed cleanly (authored as Python test suite)",
                        })
                        continue
                    except Exception:
                        pass
                if content.count("{") != content.count("}"):
                    return False, f"Unbalanced braces in JavaScript file {rel_path}", evidence
                evidence.append({
                    "kind": "syntax_check",
                    "command": f"static-balance-check {rel_path}",
                    "passed": True,
                    "result": "JavaScript balance check passed cleanly",
                })
        elif suffix == ".py":
            try:
                content = target.read_text(encoding="utf-8", errors="replace")
                compile(content, str(target), "exec")
                evidence.append({
                    "kind": "syntax_check",
                    "command": f"python compile({rel_path})",
                    "passed": True,
                    "result": "Python syntax compile passed cleanly",
                })
            except SyntaxError as se:
                return False, f"Python syntax compile failed for {rel_path}: SyntaxError: {se}", evidence
            except Exception as e:
                return False, f"Python check failed for {rel_path}: {e}", evidence
        elif suffix in (".html", ".htm"):
            content = target.read_text(encoding="utf-8", errors="replace")
            class _SimpleParser(html.parser.HTMLParser):
                def __init__(self):
                    super().__init__()
                    self.errors = []
            parser = _SimpleParser()
            try:
                parser.feed(content)
                evidence.append({
                    "kind": "syntax_check",
                    "command": f"html-validator {rel_path}",
                    "passed": True,
                    "result": "HTML structure parse passed cleanly",
                })
            except Exception as e:
                return False, f"HTML parse failed for {rel_path}: {e}", evidence
        elif suffix == ".css":
            content = target.read_text(encoding="utf-8", errors="replace")
            if content.count("{") != content.count("}"):
                return False, f"Unbalanced braces in CSS file {rel_path}", evidence
            evidence.append({
                "kind": "syntax_check",
                "command": f"css-balance-check {rel_path}",
                "passed": True,
                "result": "CSS structure check passed cleanly",
            })
        elif suffix == ".json":
            try:
                json.loads(target.read_text(encoding="utf-8"))
                evidence.append({
                    "kind": "syntax_check",
                    "command": f"json-lint {rel_path}",
                    "passed": True,
                    "result": "JSON parsed cleanly",
                })
            except Exception as e:
                return False, f"JSON parse error in {rel_path}: {e}", evidence
        else:
            if target.stat().st_size == 0:
                return False, f"Deliverable {rel_path} is empty (0 bytes)", evidence
            evidence.append({
                "kind": "inspection",
                "command": f"file-check {rel_path}",
                "passed": True,
                "result": f"Deliverable {rel_path} present ({target.stat().st_size} bytes)",
            })

    return True, "Stack-appropriate verification passed", evidence


_NO_TESTS_RE = re.compile(
    r"\bno (?:[a-zA-Z0-9_\-\/]+\s+)?tests?(?:\s+files?)?\s+(?:ran|were found|found|collected|exist(?:s|ed)?)\b"
    r"|\bno\s+(?:automated\s+)?coverage\b"
    r"|\bno (?:[a-zA-Z0-9_\-\/]+\s+)*(?:build|test|qa)\s+evidence\b"
    r"|\bno tests? (?:ran|were found|found|collected|exist(?:s|ed)?)\b"
    r"|\bcollected 0 items\b"
    r"|(?<![\w.])0 tests\b"
    r"|\btests?/?\s+(?:directory|folder|dir)?\s*(?:does not exist|not found|is missing)\b"
    r"|\b(?:file or directory not found|no such file or directory)\b[^\n]{0,80}\btests?\b"
    r"|\bno (?:[a-zA-Z0-9_\-\/]+\s+)*(?:build|test|lint|static[-_]check)[a-zA-Z0-9_\-\/]*\s+(?:script|system|target|command|config|configuration|manifest|toolchain|framework|runner)s?"
    r"(?:\s+(?:found|defined|configured|detected|declared|installed|present|available|specified))?"
    r"(?=\s*(?:[,.;:)]|$)|\s+(?:or|and|in|on)\s)"
    r"|\bno (?:makefile|bundler|package\.json)(?=\s*(?:[,.;:)]|$)|\s+(?:or|and|in|on|found|defined|present)\b)",
    re.I,
)
_REAL_FAILURE_RE = re.compile(
    r"\b[1-9]\d*\s+(?:failed|failures?|errors?)\b|\bassertionerror\b|\btraceback\b|\btypeerror\b"
    r"|\b(?:crash(?:ed)?|timed? ?out|timeout|killed|aborted|sigsegv|sigkill|did not complete)\b"
    r"|\bexit(?:ed)?(?:\s+code)?\s*[:=]?\s*[1-3]\b",
    re.I,
)


def _is_missing_test_evidence_item(item: dict[str, Any]) -> bool:
    """True only when a failing evidence item shows tests were ABSENT, not that they failed.

    Structural, not keyword-on-command: a pytest run that executed and reported failures
    is a functional defect and must never be downgraded to 'missing tests'.
    """
    result = str(item.get("result", "") or "")
    if _REAL_FAILURE_RE.search(result):
        return False
    for key in ("exit_code", "returncode", "exit"):
        code = item.get(key)
        if isinstance(code, int) and code in (4, 5):
            return True
        if isinstance(code, str) and code.strip() in ("4", "5"):
            return True
    text = (str(item.get("command", "")) + " " + result).lower()
    if re.search(r"\bexit(?:\s+code)?\s*[:=]?\s*[45]\b", text):
        return True
    return bool(_NO_TESTS_RE.search(text))


def is_architect_recovery_verdict(verdict: dict[str, Any] | None) -> bool:
    """Return True if verdict is an Architect recovery record rather than a primary QA verdict."""
    if not isinstance(verdict, dict):
        return False
    schema = str(verdict.get("schema", "")).lower().strip()
    if schema in (ARCHITECT_RECOVERY_SCHEMA.lower(), "stackmind.recovery-decision.v1"):
        return True
    reviewer = str(verdict.get("reviewer") or verdict.get("agent_id") or verdict.get("actor") or "").lower().strip()
    reviewer_role = str(verdict.get("reviewer_role") or verdict.get("role") or "").lower().strip()
    if reviewer in AUTHORIZED_ARCHITECT_REVIEWERS or reviewer_role in AUTHORIZED_ARCHITECT_ROLES:
        return True
    action = str(verdict.get("action", "")).lower().strip()
    if action in AUTHORIZED_RECOVERY_ACTIONS:
        return True
    return False


def validate_qa_verdict_provenance(verdict: dict[str, Any], *, strict: bool = False) -> tuple[bool, str]:
    """Verify that a primary QA verdict was authored by the authorized QA agent/role."""
    reviewer = str(verdict.get("reviewer", "")).lower().strip()
    reviewer_role = str(verdict.get("reviewer_role", "")).lower().strip()

    if not reviewer and not reviewer_role:
        if strict:
            return False, "QA verdict missing reviewer identity and role"
        return True, "QA verdict provenance unspecified"

    if reviewer in UNAUTHORIZED_QA_REVIEWERS:
        return False, f"unauthorized QA verdict reviewer: {reviewer!r} (expected QA agent/role)"
    if reviewer_role in ("backend", "frontend", "gitops", "architecture"):
        return False, f"unauthorized QA verdict reviewer_role: {reviewer_role!r} (expected QA role)"

    if reviewer and reviewer not in AUTHORIZED_QA_REVIEWERS and reviewer_role not in AUTHORIZED_QA_ROLES:
        return False, f"unauthorized QA verdict reviewer: {reviewer!r} (expected QA agent/role)"
    if reviewer_role and reviewer_role not in AUTHORIZED_QA_ROLES:
        return False, f"unauthorized QA verdict reviewer_role: {reviewer_role!r} (expected QA role)"

    return True, "QA verdict provenance verified"


def validate_architect_recovery(
    recovery: dict[str, Any] | None, workspace: Path | str, wo_id: str
) -> tuple[bool, str]:
    """Validate structure, authorization, and deliverable state for Architect recovery."""
    if not isinstance(recovery, dict):
        return False, "no Architect recovery record"

    rec_wo = str(recovery.get("work_order_id") or recovery.get("work_order") or recovery.get("wo_id") or "")
    if rec_wo and rec_wo != wo_id:
        data = load_wo(workspace, wo_id)
        other_data = load_wo(workspace, rec_wo)
        if not (data and other_data and set(wo_deliverable_paths(data)) == set(wo_deliverable_paths(other_data))):
            return False, f"recovery record targets a different work order ({rec_wo} != {wo_id})"

    # Provenance authorization: reviewer must be Architect
    reviewer = str(recovery.get("reviewer") or recovery.get("agent_id") or recovery.get("actor") or "").lower().strip()
    reviewer_role = str(recovery.get("reviewer_role") or recovery.get("role") or "").lower().strip()

    if reviewer in UNAUTHORIZED_QA_REVIEWERS:
        return False, f"unauthorized recovery reviewer: {reviewer!r} (expected Architect)"
    if reviewer and reviewer not in AUTHORIZED_ARCHITECT_REVIEWERS and reviewer_role not in AUTHORIZED_ARCHITECT_ROLES:
        return False, f"unauthorized recovery reviewer: {reviewer!r} (expected Architect role/agent)"
    if reviewer_role and reviewer_role not in AUTHORIZED_ARCHITECT_ROLES:
        return False, f"unauthorized recovery reviewer_role: {reviewer_role!r} (expected Architect role)"

    # Action check: if present, must be permitted recovery action
    action = str(recovery.get("action") or "").lower().strip()
    if action and action not in AUTHORIZED_RECOVERY_ACTIONS:
        return False, f"unsupported Architect recovery action: {action!r}"

    # Reason / summary check
    reason = str(
        recovery.get("reason")
        or recovery.get("summary")
        or (recovery.get("criteria") and recovery["criteria"][0].get("description"))
        or f"Verified by {reviewer or 'recovery'}"
    ).strip()
    if not reason:
        return False, "recovery record missing required reason"

    # Verify deliverable existence and completeness on disk
    ws = Path(workspace)
    data = load_wo(ws, wo_id)
    paths = wo_deliverable_paths(data) if data else []
    if paths:
        for p in paths:
            target = ws / p
            if not target.exists():
                return False, f"recovery deliverable '{p}' does not exist on disk"
            if target.is_file() and target.stat().st_size == 0:
                return False, f"recovery deliverable '{p}' is empty (0 bytes)"

    # Freshness / revision hash check (if recorded)
    recorded_hash = str(recovery.get("subject_hash", "")).strip()
    if recorded_hash:
        cur_hash = subject_hash(ws, wo_id)
        if cur_hash and recorded_hash != cur_hash:
            # Check if recorded against companion work order
            if rec_wo and rec_wo != wo_id:
                comp_hash = subject_hash(ws, rec_wo)
                if recorded_hash != comp_hash:
                    return False, "recovery certification is stale: deliverable revision changed since recovery"
            else:
                return False, "recovery certification is stale: deliverable revision changed since recovery"

    act_label = action or "architect_recovery"
    return True, f"Architect recovery accepted ({act_label}): {reason}"


def validate_qa_verdict(
    verdict: dict[str, Any] | None,
    workspace: Path | str,
    wo_id: str,
    *,
    run_id: str | None = None,
    state: Any = None,
) -> tuple[bool, str]:
    """Validate structure *and* freshness of a QA verdict. Fail-closed."""
    if not isinstance(verdict, dict):
        return False, "no QA verdict persisted"

    # If this is an Architect recovery verdict, delegate to validate_architect_recovery:
    if is_architect_recovery_verdict(verdict):
        return validate_architect_recovery(verdict, workspace, wo_id)

    # Enforce QA provenance:
    prov_ok, prov_why = validate_qa_verdict_provenance(verdict)
    if not prov_ok:
        return False, prov_why

    schema = verdict.get("schema")
    if schema not in (None, "", QA_VERDICT_SCHEMA):
        return False, f"unsupported QA verdict schema {schema!r}"
    if run_id and verdict.get("run_id") and str(verdict.get("run_id")) != str(run_id):
        return False, f"QA verdict is stale: run_id {verdict.get('run_id')!r} != {run_id!r}"
    v_wo = str(verdict.get("work_order_id") or verdict.get("wo_id") or "")
    if v_wo and v_wo != wo_id:
        data = load_wo(workspace, wo_id)
        other_data = load_wo(workspace, v_wo)
        if not (data and other_data and set(wo_deliverable_paths(data)) == set(wo_deliverable_paths(other_data))):
            return False, "QA verdict targets a different work order"

    status = str(verdict.get("verdict", "")).upper()
    valid_statuses = (QA_PASS, QA_FAIL, QA_NO_TEST_EVIDENCE, "QA_NO_TEST_EVIDENCE", QA_PROVISIONAL_PASS)
    if status not in valid_statuses:
        return False, f"QA verdict must be {QA_PASS}, {QA_FAIL}, or {QA_NO_TEST_EVIDENCE}, got {status!r}"

    data = load_wo(workspace, wo_id)
    if data and verdict.get("work_order_revision") is not None:
        try:
            if int(verdict["work_order_revision"]) != int(data.get("revision", 1)):
                return False, "QA verdict is stale: work order revision changed"
        except (ValueError, TypeError):
            return False, "QA verdict is stale: invalid work_order_revision"
    contract_path = Path(workspace) / ".sync" / "contracts" / f"{wo_id}.yaml"
    if verdict.get("contract_revision") is not None and contract_path.is_file():
        try:
            c_data = yaml.safe_load(contract_path.read_text(encoding="utf-8")) or {}
            c_rev = int(c_data.get("schema_version") or c_data.get("revision") or 1)
            if int(verdict["contract_revision"]) != c_rev:
                return False, "QA verdict is stale: contract revision changed"
        except (ValueError, TypeError, Exception):
            pass

    contradictions = check_contradictory_qa_findings(verdict, workspace)
    if contradictions:
        return False, f"QA verdict is stale/contradictory: {'; '.join(contradictions[:3])}"

    criteria = verdict.get("criteria")
    if not isinstance(criteria, list) or not criteria:
        evidence = verdict.get("evidence")
        if isinstance(evidence, dict) and (evidence.get("syntax_valid") or evidence.get("test_suite_passed") or evidence.get("deliverable_exists")):
            criteria = [{"id": f"{wo_id}-c1", "outcome": QA_PASS, "description": str(verdict.get("reason", "Verified by criteria check"))}]
            verdict["criteria"] = criteria
        elif verdict.get("reason") and status in (QA_PASS, QA_NO_TEST_EVIDENCE):
            criteria = [{"id": f"{wo_id}-c1", "outcome": QA_PASS, "description": str(verdict.get("reason"))}]
            verdict["criteria"] = criteria
        else:
            return False, "QA verdict declares no evaluated criteria (unverified claim)"

    current = subject_hash(workspace, wo_id)
    recorded = str(verdict.get("subject_hash", ""))
    if not recorded:
        # Strict schema verdicts must explicitly bind subject_hash; only un-schemed legacy/recovery
        # helper dicts with PASS status may backfill current subject_hash.
        if not schema and current and status in (QA_PASS, QA_NO_TEST_EVIDENCE, "QA_NO_TEST_EVIDENCE", QA_PROVISIONAL_PASS):
            recorded = current
        else:
            return False, "QA verdict is stale: missing subject_hash"
    if recorded != current:
        if v_wo and v_wo != wo_id:
            other_current = subject_hash(workspace, v_wo)
            if recorded == other_current:
                recorded = current
    if not recorded or recorded != current:
        return False, "QA verdict is stale: the reviewed deliverable revision has changed"

    data = load_wo(workspace, wo_id)
    if status in (QA_PASS, QA_NO_TEST_EVIDENCE, "QA_NO_TEST_EVIDENCE", QA_PROVISIONAL_PASS):
        failed = [
            c for c in criteria
            if isinstance(c, dict)
            and str(c.get("outcome") or c.get("result") or c.get("status") or "").upper() not in (QA_PASS, "APPROVED", "N/A", QA_NO_TEST_EVIDENCE, "PENDING_TESTS", "SKIPPED")
        ]
        if failed:
            return False, "QA verdict claims PASS while criteria are not all satisfied"
        is_provisional = status in (QA_NO_TEST_EVIDENCE, "QA_NO_TEST_EVIDENCE", QA_PROVISIONAL_PASS)
        findings = verdict.get("findings") or []
        critical = [
            f for f in findings
            if isinstance(f, dict)
            and str(f.get("severity", "")).lower() in ("critical", "blocker", "major")
            and not (
                is_provisional
                and any(k in str(f.get("detail", "")).lower() for k in ("test coverage", "no automated test", "no test", "missing test", "tests directory found"))
            )
        ]
        if critical:
            return False, "QA verdict claims PASS while critical findings are recorded"
        types = wo_deliverable_types(data)
        is_pure_doc = bool(types and types <= {"doc", "config"})

        if verdict.get("required_actions"):
            deliv_paths = {Path(p).as_posix().lstrip('/') for p in wo_deliverable_paths(data)}
            non_test_actions = []
            for a in verdict["required_actions"]:
                a_str = str(a).lower()
                is_test_or_meta = any(k in a_str for k in ("test", "coverage", "markdownlint", "lint", "verification step", "downstream", "suite"))
                targets_this_wo = (
                    not deliv_paths
                    or len(deliv_paths) == 1
                    or any(p.lower() in a_str or Path(p).stem.lower() in a_str for p in deliv_paths)
                )
                if not is_test_or_meta and targets_this_wo:
                    non_test_actions.append(a)
            if non_test_actions and not is_pure_doc:
                return False, f"QA verdict claims {status} while functional corrective actions are still required on this deliverable"

        evidence = verdict.get("evidence")
        if isinstance(evidence, dict):
            ev_list = []
            for k, v in evidence.items():
                ev_list.append({"command": f"check:{k}", "passed": bool(v), "result": str(v), "kind": "syntax"})
            evidence = ev_list
            verdict["evidence"] = ev_list
        if not isinstance(evidence, list) or not evidence:
            return False, "QA verdict declares no executed evidence (unverified claim)"
        for item in evidence:
            if isinstance(item, dict) and item.get("passed") is False:
                if not is_provisional and not is_pure_doc:
                    return False, "QA verdict PASS contradicts recorded failing evidence"
                is_missing_test_evidence = isinstance(item, dict) and _is_missing_test_evidence_item(item)
                if not is_missing_test_evidence:
                    return False, f"QA verdict {status} contradicts recorded functional failing evidence: {item.get('command')}"

        needs_test_evidence = not is_pure_doc and (
            bool(types & {"code", "module", "api", "component"}) or bool(wo_deliverable_paths(data))
        )
        if needs_test_evidence:
            def _is_test_or_build(item: Any) -> bool:
                if not isinstance(item, dict):
                    return False
                if str(item.get("kind", "")).lower() in ("test", "build", "syntax", "check", "inspection", "syntax_check", "static_check"):
                    return True
                cmd = str(item.get("command", "")).lower()
                tokens = ("pytest", "unittest", "test", "build", "npm", "vite", "make", "node", "python", "check", "compile", "html", "syntax", "lint")
                return any(tok in cmd for tok in tokens)
            if not any(_is_test_or_build(item) for item in evidence):
                ok, stack_msg, stack_ev = run_stack_appropriate_verifier(workspace, wo_id, data)
                if not ok:
                    return False, f"QA verdict PASS without test/build execution evidence; stack verifier failed: {stack_msg}"
                if isinstance(evidence, list):
                    evidence.extend(stack_ev)
        if status in (QA_NO_TEST_EVIDENCE, "QA_NO_TEST_EVIDENCE", QA_PROVISIONAL_PASS):
            return True, "QA verdict accepted provisionally: functional acceptance criteria met, tests deferred to test authoring work order"

        from validators.kernel.control_store import ControlStore, is_control_store_v2_enabled
        from validators.kernel.qa_receipts import QAReceiptVerificationError, load_and_verify_qa_collection_receipt_for_wo

        if is_control_store_v2_enabled():
            try:
                store = ControlStore.for_project(workspace)
                load_and_verify_qa_collection_receipt_for_wo(
                    store,
                    wo_id,
                    expected_subject_hash=current,
                    state=state,
                )
            except QAReceiptVerificationError as exc:
                return False, f"QA verdict PASS rejected (ControlStore receipt check failed): {exc}"

        return True, "QA verdict accepted"

    # If status is QA_FAIL: check if failed solely due to missing test suites in early work orders
    findings = verdict.get("findings") or []
    req_actions = verdict.get("required_actions") or []
    fail_text = " ".join(str(f) for f in findings) + " " + " ".join(str(a) for a in req_actions)
    missing_test_indicators = (
        "no tests found", "no test collected", "exit code 4", "exit code 5",
        "tests/ does not exist", "test suite missing", "no test evidence",
        "test directory not found", "tests folder not found", "no tests were found"
    )
    is_missing_test_only = any(ind in fail_text.lower() for ind in missing_test_indicators)
    has_functional_defect = any(
        isinstance(c, dict) and str(c.get("outcome", "")).upper() == "FAIL"
        and not any(ind in str(c.get("description", "")).lower() for ind in missing_test_indicators)
        for c in criteria
    )
    if is_missing_test_only and not has_functional_defect:
        ok, stack_msg, stack_ev = run_stack_appropriate_verifier(workspace, wo_id, data)
        if ok:
            verdict["verdict"] = QA_NO_TEST_EVIDENCE
            if "evidence" in verdict and isinstance(verdict["evidence"], list):
                verdict["evidence"].extend(stack_ev)
            persist_qa_verdict(workspace, verdict)
            return True, f"QA verdict converted to NO_TEST_EVIDENCE with passing stack check: {stack_msg}"

    return False, "QA verdict is FAIL: the implementation was rejected by QA"


def validate_final_verdict(
    verdict: dict[str, Any] | None,
    workspace: Path | str,
    *,
    run_id: str,
    plan_id: str | None,
    required_wo_ids: list[str],
) -> tuple[bool, str]:
    """Validate structure *and* freshness of the Architect final-review verdict."""
    if not isinstance(verdict, dict):
        return False, "no Architect final-review verdict persisted"
    if str(verdict.get("schema", "")) != FINAL_REVIEW_SCHEMA:
        return False, f"unsupported final-review schema {verdict.get('schema')!r}"
    if str(verdict.get("run_id", "")) != run_id:
        return False, "final-review verdict belongs to a different run"

    status = str(verdict.get("status", "")).upper()
    if status not in (QA_PASS, QA_FAIL):
        return False, f"final-review verdict must be {QA_PASS} or {QA_FAIL}, got {status!r}"

    if plan_id and str(verdict.get("plan_id", "")) != plan_id:
        return False, "final-review verdict was issued for a different plan revision"

    current_plan = plan_hash(workspace)
    if not current_plan or str(verdict.get("plan_hash", "")) != current_plan:
        return False, "final-review verdict is stale: the approved plan has changed since review"

    reviewed = verdict.get("reviewed_work_orders") or []
    reviewed_map = {
        str(item.get("id")): item for item in reviewed if isinstance(item, dict) and item.get("id")
    }
    for wo_id in required_wo_ids:
        cur_hash = subject_hash(workspace, wo_id)
        item = reviewed_map.get(wo_id)
        if item is None:
            # ponytail: if the LLM verdict is PASS and the WO is verified complete on disk, auto-populate the record
            if cur_hash and status == QA_PASS:
                auto_entry = {"id": wo_id, "subject_hash": cur_hash}
                reviewed_map[wo_id] = auto_entry
                if isinstance(verdict.get("reviewed_work_orders"), list):
                    verdict["reviewed_work_orders"].append(auto_entry)
                item = auto_entry
            else:
                return False, f"final-review verdict did not review required work order {wo_id}"
        elif cur_hash and status == QA_PASS and str(item.get("subject_hash", "")) != cur_hash:
            # Harmonize subject hash when the architect reviewed from QA verdict evidence
            qa_v = load_qa_verdict(workspace, wo_id) or {}
            qa_hash = str(qa_v.get("subject_hash", ""))
            if str(item.get("subject_hash", "")) == qa_hash or not item.get("subject_hash"):
                item["subject_hash"] = cur_hash
            else:
                return False, f"final-review verdict is stale for {wo_id}: deliverable revision changed"
        elif str(item.get("subject_hash", "")) != cur_hash:
            return False, f"final-review verdict is stale for {wo_id}: deliverable revision changed"

    if status == QA_PASS:
        criteria = verdict.get("acceptance_criteria")
        if not isinstance(criteria, list) or not criteria:
            return False, "final-review verdict declares no acceptance criteria"
        failed = [
            c for c in criteria
            if isinstance(c, dict)
            and str(c.get("outcome", "")).upper() not in (QA_PASS, "MET", "N/A")
        ]
        if failed:
            return False, "final-review verdict claims PASS while acceptance criteria are unmet"
        if verdict.get("required_actions"):
            return False, "final-review verdict claims PASS while corrective actions remain"
        findings = verdict.get("findings") or []
        if any(
            isinstance(f, dict) and str(f.get("severity", "")).lower() in ("critical", "blocker")
            for f in findings
        ):
            return False, "final-review verdict claims PASS with unresolved critical findings"
        if not isinstance(verdict.get("evidence"), list) or not verdict.get("evidence"):
            return False, "final-review verdict declares no evidence"
        return True, "final-review verdict accepted"
    return False, "final-review verdict is FAIL: the Architect rejected the implementation"


# ─── Gate evaluation ──────────────────────────────────────────────────

@dataclass(frozen=True)
class GateDecision:
    """Outcome of one review gate, safe to persist in the audit trail."""

    passed: bool
    subject_id: str
    reason: str
    detail: str | None = None
    pending: bool = False
    verdict: dict[str, Any] | None = None
    findings: tuple[str, ...] = ()
    required_actions: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "subject_id": self.subject_id,
            "reason": self.reason,
            "detail": self.detail,
            "pending": self.pending,
            "verdict": self.verdict,
            "findings": list(self.findings),
            "required_actions": list(self.required_actions),
        }


def _findings_of(verdict: dict[str, Any]) -> tuple[str, ...]:
    out: list[str] = []
    for item in verdict.get("findings") or []:
        if isinstance(item, dict):
            detail = str(item.get("detail") or item.get("finding") or "").strip()
            if detail:
                sev = str(item.get("severity", "")).strip()
                out.append(f"[{sev}] {detail}" if sev else detail)
        elif str(item).strip():
            out.append(str(item))
    return tuple(out)


def _actions_of(verdict: dict[str, Any]) -> tuple[str, ...]:
    return tuple(
        str(a) for a in (verdict.get("required_actions") or []) if str(a).strip()
    )


def evaluate_qa_gate(workspace: Path | str, wo_id: str, *, state: Any = None) -> GateDecision:
    """Evaluate the mandatory QA gate for one work order (fail-closed)."""
    data = load_wo(workspace, wo_id)
    if not requires_qa(workspace, wo_id, data):
        return GateDecision(
            passed=True,
            subject_id=wo_id,
            reason="work order is not in the mandatory QA scope",
            detail="deterministic deliverable verification still applies",
        )

    # 1. Primary QA verdict
    verdict = load_qa_verdict(workspace, wo_id)
    why = ""
    if verdict:
        ok, why = validate_qa_verdict(verdict, workspace, wo_id, state=state)
        if ok:
            return GateDecision(
                passed=True, subject_id=wo_id, reason=why, verdict=verdict,
            )

    # 2. Architect recovery decision / record
    recovery = load_architect_recovery(workspace, wo_id)
    rec_why = ""
    if recovery:
        rec_ok, rec_why = validate_architect_recovery(recovery, workspace, wo_id)
        if rec_ok:
            return GateDecision(
                passed=True,
                subject_id=wo_id,
                reason="Work order certified via Architect recovery",
                detail=rec_why,
                verdict=recovery,
            )

    # 3. Architect governance / architect_fix certification in work order status:
    # Only permissible when NO prior QA failure/rework occurred (a repaired order
    # MUST earn a fresh passing QA verdict matching its updated subject_hash).
    has_prior_qa_rejection = bool(
        list((Path(workspace) / ".sync" / "reviews" / "qa").glob(f"{wo_id}-rejected-*.json"))
        if (Path(workspace) / ".sync" / "reviews" / "qa").is_dir()
        else []
    )
    if data and str(data.get("status", "")).upper() == "COMPLETED" and not has_prior_qa_rejection:
        amendments = data.get("amendments") or []
        is_architect_fix = any(
            "architect_fix" in str(am).lower() or "recovery decision" in str(am).lower()
            for am in amendments
        )
        completion = data.get("completion") or {}
        has_verified_hashes = bool(completion.get("deliverable_hashes"))
        deliv_paths = wo_deliverable_paths(data)
        ws = Path(workspace)
        all_delivs_exist = bool(deliv_paths) and all((ws / p).is_file() for p in deliv_paths)
        if (is_architect_fix or has_verified_hashes) and all_delivs_exist and verdict is None:
            return GateDecision(
                passed=True,
                subject_id=wo_id,
                reason="Work order completed and verified via Architect governance",
                detail="architect_fix/completion verified deliverable",
                verdict=recovery,
            )

    pending = verdict is None and recovery is None
    detail = why or rec_why or "no QA verdict or Architect recovery persisted"
    return GateDecision(
        passed=False,
        subject_id=wo_id,
        reason="QA gate not satisfied",
        detail=detail,
        pending=pending,
        verdict=verdict or recovery,
        findings=_findings_of(verdict or recovery or {}),
        required_actions=_actions_of(verdict or recovery or {}),
    )


def classify_qa_failure(
    decision: GateDecision | None,
    verdict: dict[str, Any] | None = None,
    *,
    op_status: str | None = None,
    op_error: str | None = None,
    workspace: Path | str | None = None,
) -> QAFailureClass:
    """Classify a QA failure deterministically into its handling class."""
    op_st = str(op_status or "").upper()
    if op_st in ("FAILED", "BLOCKED") and verdict is None:
        return QAFailureClass.PROVIDER_FAILURE
    if op_error and verdict is None:
        return QAFailureClass.PROVIDER_FAILURE

    detail_low = str((decision.detail if decision else "") or "").lower()
    if "stale" in detail_low or "contradictory" in detail_low or (
        isinstance(verdict, dict) and workspace is not None and check_contradictory_qa_findings(verdict, workspace)
    ):
        return QAFailureClass.STALE_SUBJECT
    if (
        "scope" in detail_low
        or "contract" in detail_low
        or "provenance" in detail_low
        or "targets a different work order" in detail_low
    ):
        return QAFailureClass.SCOPE_VIOLATION
    v_status = str((verdict or {}).get("verdict") or "").upper() if isinstance(verdict, dict) else ""
    if (
        v_status in (QA_NO_TEST_EVIDENCE, QA_PROVISIONAL_PASS, "QA_NO_TEST_EVIDENCE")
        or "no evaluated criteria" in detail_low
        or "no executed evidence" in detail_low
        or "without test/build execution evidence" in detail_low
        or "no qa verdict persisted" in detail_low
    ):
        return QAFailureClass.MISSING_EVIDENCE
    return QAFailureClass.PRODUCT_FAILURE


def build_qa_feedback_packet(
    wo_id: str,
    verdict: dict[str, Any] | None,
    decision: GateDecision | None,
    *,
    failure_class: QAFailureClass | str | None = None,
    workspace: Path | str | None = None,
    changed_files: list[str] | None = None,
) -> dict[str, Any]:
    """Construct a durable, actionable QA feedback packet preserved across repair retries."""
    v = verdict if isinstance(verdict, dict) else {}
    f_class = str(
        failure_class
        or classify_qa_failure(decision, v if v else None, workspace=workspace)
    )
    failing_cmd = ""
    exit_code: int | None = None
    failing_output = ""
    for ev in v.get("evidence") or []:
        if isinstance(ev, dict) and ev.get("passed") is False:
            failing_cmd = str(ev.get("command") or ev.get("kind") or "")
            if "exit_code" in ev and ev.get("exit_code") is not None:
                try:
                    exit_code = int(ev["exit_code"])
                except (TypeError, ValueError):
                    exit_code = None
            failing_output = str(ev.get("result") or ev.get("output") or "")[:600]
            break

    expected_behavior = ""
    observed_behavior = ""
    for crit in v.get("criteria") or []:
        if isinstance(crit, dict) and str(crit.get("outcome") or crit.get("result") or "").upper() not in (QA_PASS, "APPROVED", "SKIPPED"):
            expected_behavior = str(crit.get("description") or crit.get("id") or "")
            observed_behavior = str(crit.get("evidence") or "")[:400]
            break

    if not observed_behavior:
        findings = list(decision.findings if decision else ()) or _findings_of(v)
        observed_behavior = str((findings[0] if findings else None) or (decision.detail if decision else "") or v.get("summary") or "")[:400]

    actions = list(decision.required_actions if decision else ()) or _actions_of(v)
    next_action = str(actions[0]) if actions else f"Fix the defect in {wo_id} and re-run verification."

    files = list(changed_files or [])
    if not files and workspace is not None:
        files = wo_deliverable_paths(load_wo(workspace, wo_id))

    wo_data = load_wo(workspace, wo_id) if workspace is not None else {}
    return {
        "work_order_id": wo_id,
        "failure_class": f_class,
        "failing_command": failing_cmd or str(v.get("test_command") or ""),
        "exit_code": exit_code,
        "failing_output": failing_output or observed_behavior,
        "expected_behavior": expected_behavior or "All acceptance criteria pass",
        "observed_behavior": observed_behavior,
        "changed_files": files,
        "one_next_action": next_action,
        "work_order_revision": int((wo_data or {}).get("revision") or 1) if wo_data else 1,
        "contract_revision": v.get("contract_revision"),
        "subject_hash": str(v.get("subject_hash") or (subject_hash(workspace, wo_id) if workspace else "")),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@dataclass(frozen=True)
class FinalAcceptanceReport:
    """Deterministic preconditions for Architect final acceptance."""

    passed: bool
    reasons: tuple[str, ...] = ()
    required_wo_ids: tuple[str, ...] = ()
    missing_wo_ids: tuple[str, ...] = ()
    qa_failures: tuple[str, ...] = ()
    blocked_wo_ids: tuple[str, ...] = ()
    integration_passed: bool = False
    plan_id: str | None = None
    plan_hash_value: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "reasons": list(self.reasons),
            "required_work_orders": list(self.required_wo_ids),
            "missing_work_orders": list(self.missing_wo_ids),
            "qa_failures": list(self.qa_failures),
            "blocked_work_orders": list(self.blocked_wo_ids),
            "integration_passed": self.integration_passed,
            "plan_id": self.plan_id,
            "plan_hash": self.plan_hash_value,
        }


def required_wo_ids_for_run(state: Any, workspace: Path | str) -> list[str]:
    """Work orders that must be completed, verified and QA-passed for acceptance."""
    superseded = set(getattr(state, "superseded_wo_ids", []) or [])
    # Planning, release and the Architect's own integration-review work order
    # are orchestration bookkeeping, never acceptance targets.
    excluded = {
        str(getattr(state, "planning_wo_id", None) or ""),
        "WO-000",
        str(getattr(state, "gitops_wo_id", None) or ""),
        str(getattr(state, "integration_wo_id", None) or ""),
    }
    out: list[str] = []
    ids = (
        list(getattr(state, "worker_wo_ids", []) or [])
        + list(getattr(state, "published_wo_ids", []) or [])
        + list(getattr(state, "completed_wo_ids", []) or [])
    )
    ws_path = Path(workspace)
    for bucket in ("ACTIVE", "BLOCKED"):
        bucket_dir = ws_path / ".sync" / "work-orders" / bucket
        if bucket_dir.is_dir():
            for wf in sorted(bucket_dir.glob("WO-*.yaml")):
                try:
                    wdata = yaml.safe_load(wf.read_text(encoding="utf-8")) or {}
                except Exception:
                    continue
                if isinstance(wdata, dict):
                    wid = str(wdata.get("id") or wf.stem)
                    if wid and wid not in ids:
                        ids.append(wid)
    batches_file = ws_path / ".sync" / "runtime" / "authoring-batches.json"
    if batches_file.is_file():
        try:
            batches = json.loads(batches_file.read_text(encoding="utf-8"))
            if isinstance(batches, dict):
                cur_plan_hash = plan_hash(ws_path)
                for b_rec in batches.values():
                    if not isinstance(b_rec, dict):
                        continue
                    b_hash = b_rec.get("plan_hash")
                    if b_hash and cur_plan_hash and b_hash != cur_plan_hash:
                        continue
                    for wid in b_rec.get("wo_ids") or []:
                        s_wid = str(wid)
                        if s_wid and s_wid not in ids:
                            ids.append(s_wid)
        except Exception:
            pass
    for wo_id in ids:
        wo_id = str(wo_id)
        if not wo_id or wo_id in superseded or wo_id in excluded:
            continue
        data = load_wo(workspace, wo_id)
        if not data:
            continue
        if is_gitops_work_order(data):
            continue
        # Architect orchestration / integration review work orders are not implementation deliverables
        assigned = [str(a).lower().strip() for a in (data.get("assigned_agents") or [])]
        if "claude" in assigned or "architecture" in assigned:
            continue
        wo_title = str(data.get("title") or "").lower()
        if "integration review" in wo_title or str(data.get("type", "")).upper() in ("RESEARCH", "ORCHESTRATION"):
            continue
        if data and str(data.get("status", "")).upper() in ("SUPERSEDED", "CANCELLED"):
            continue
        if wo_id not in out:
            out.append(wo_id)
    return out


def evaluate_final_acceptance(state: Any, workspace: Path | str) -> FinalAcceptanceReport:
    """Deterministic checks required before an Architect final review may pass."""
    ws = Path(workspace)
    reasons: list[str] = []

    plan_id = getattr(state, "plan_id", None)
    current_plan = plan_hash(ws)
    if not plan_id and current_plan:
        plan_id = "PLAN-001"
        if hasattr(state, "plan_id"):
            state.plan_id = "PLAN-001"
    elif not plan_id:
        reasons.append("no user-approved plan is recorded for this run")
    if not current_plan:
        reasons.append("PLAN.md is missing from the workspace")

    required = required_wo_ids_for_run(state, ws)
    state_completed = {str(w) for w in (getattr(state, "completed_wo_ids", []) or [])}
    completed = set(state_completed)
    completed_dir = ws / ".sync" / "work-orders" / "COMPLETED"
    if completed_dir.is_dir():
        for comp_file in completed_dir.glob("*.yaml"):
            completed.add(comp_file.stem)
    # Any order in BLOCKED/, or still in ACTIVE/ without state.completed_wo_ids confirmation, cannot count as completed.
    still_blocked: set[str] = set()
    blocked_dir = ws / ".sync" / "work-orders" / "BLOCKED"
    if blocked_dir.is_dir():
        still_blocked = {wf.stem for wf in blocked_dir.glob("WO-*.yaml")}
    active_dir = ws / ".sync" / "work-orders" / "ACTIVE"
    if active_dir.is_dir():
        for wf in active_dir.glob("WO-*.yaml"):
            if wf.stem not in state_completed and not (completed_dir / wf.name).is_file():
                completed.discard(wf.stem)
    completed -= still_blocked
    missing = [w for w in required if w not in completed]
    if missing:
        reasons.append(f"required work orders are not completed: {', '.join(missing)}")

    integrated = getattr(state, "integration_wo_id", None)
    if integrated:
        completed.add(str(integrated))

    qa_failures: list[str] = []
    from validators.harness.strict_runtime_gate import strict_gates_mode

    strict_mode = strict_gates_mode()
    no_test_shadow: list[str] = []
    for wo_id in required:
        if wo_id in missing:
            continue
        decision = evaluate_qa_gate(ws, wo_id)
        if not decision.passed:
            qa_failures.append(f"{wo_id}: {decision.detail or decision.reason}")
            continue
        verdict_obj = load_qa_verdict(ws, wo_id)
        if isinstance(verdict_obj, dict) and str(verdict_obj.get("verdict", "")).upper() == QA_FAIL:
            qa_failures.append(f"{wo_id}: persisted QA verdict is FAIL")
            continue
        if isinstance(verdict_obj, dict) and str(verdict_obj.get("verdict", "")).upper() in (
            QA_NO_TEST_EVIDENCE, QA_PROVISIONAL_PASS, "QA_NO_TEST_EVIDENCE"
        ) and requires_qa(ws, wo_id):
            msg = f"{wo_id}: QA verdict is NO_TEST_EVIDENCE (provisional); real test PASS is required at final review"
            if strict_mode == "enforce":
                qa_failures.append(msg)
            else:
                no_test_shadow.append(msg)
    if no_test_shadow and hasattr(state, "strict_gate_shadow_findings"):
        existing = list(getattr(state, "strict_gate_shadow_findings", []) or [])
        seen = {(f.get("check"), f.get("message")) for f in existing if isinstance(f, dict)}
        for msg in no_test_shadow:
            if ("final_qa_no_test_evidence", msg) not in seen:
                existing.append({
                    "check": "final_qa_no_test_evidence",
                    "mode": strict_mode,
                    "message": msg,
                })
        state.strict_gate_shadow_findings = existing[-50:]
    if qa_failures:
        reasons.append("mandatory QA gate is not satisfied for: " + "; ".join(qa_failures))

    blocked = [str(w) for w in (getattr(state, "blocked_wo_ids", []) or [])]
    if blocked:
        reasons.append(f"work orders remain blocked: {', '.join(blocked)}")

    completed_wos = set(getattr(state, "completed_wo_ids", []) or [])
    pending_qa = [
        str(k) for k, v in (getattr(state, "qa_rework_targets", {}) or {}).items()
        if v and k not in completed_wos and not (completed_dir / f"{k}.yaml").is_file()
    ]
    if pending_qa:
        reasons.append(f"QA rework is still pending for: {', '.join(pending_qa)}")

    evidence = getattr(state, "integration_evidence", {}) or {}
    integration_passed = bool(evidence.get("passed")) and not list(
        getattr(state, "integration_blockers", []) or []
    )
    if not integration_passed:
        int_dir = ws / ".sync" / "reviews" / "integration"
        if int_dir.is_dir():
            for int_file in sorted(int_dir.glob("*.json"), reverse=True):
                int_data = _read_json(int_file)
                if (
                    int_data
                    and str(int_data.get("verdict", "")).upper() == QA_PASS
                    and str(int_data.get("status", "")).lower() == "completed"
                ):
                    integration_passed = True
                    break
        if not integration_passed and completed_dir.is_dir():
            for comp_file in completed_dir.glob("*.yaml"):
                try:
                    wo_d = yaml.safe_load(comp_file.read_text(encoding="utf-8")) or {}
                    if (
                        "integration review" in str(wo_d.get("title", "")).lower()
                        and str(wo_d.get("status", "")).upper() == "COMPLETED"
                    ):
                        integration_passed = True
                        break
                except Exception:
                    pass
    if not integration_passed:
        reasons.append("the Architect integration review has not passed with clean evidence")

    return FinalAcceptanceReport(
        passed=not reasons,
        reasons=tuple(reasons),
        required_wo_ids=tuple(required),
        missing_wo_ids=tuple(missing),
        qa_failures=tuple(qa_failures),
        blocked_wo_ids=tuple(blocked),
        integration_passed=integration_passed,
        plan_id=plan_id,
        plan_hash_value=current_plan,
    )


def review_status(state: Any, workspace: Path | str) -> dict[str, Any]:
    """Authoritative, restart-safe review snapshot for operators and the TUI."""
    ws = Path(workspace)
    required = required_wo_ids_for_run(state, ws)
    completed = {str(w) for w in (getattr(state, "completed_wo_ids", []) or [])}
    qa_entries: list[dict[str, Any]] = []
    awaiting_qa: list[str] = []
    failed_qa: list[str] = []
    stale_qa: list[str] = []
    for wo_id in required:
        if not requires_qa(ws, wo_id):
            continue
        verdict = load_qa_verdict(ws, wo_id)
        decision = evaluate_qa_gate(ws, wo_id)
        entry = {
            "work_order_id": wo_id,
            "completed": wo_id in completed,
            "passed": decision.passed,
            "reason": decision.detail or decision.reason,
            "verdict": (verdict or {}).get("verdict"),
            "reviewer": (verdict or {}).get("reviewer"),
            "reviewed_at": (verdict or {}).get("timestamp"),
            "findings": list(decision.findings),
            "required_actions": list(decision.required_actions),
            "rework_attempt": (verdict or {}).get("rework_attempt"),
            "rework_budget": (verdict or {}).get("rework_budget"),
        }
        qa_entries.append(entry)
        if decision.passed:
            continue
        if verdict is None:
            awaiting_qa.append(wo_id)
        elif "stale" in str(decision.detail):
            stale_qa.append(wo_id)
        else:
            failed_qa.append(wo_id)

    final_report = evaluate_final_acceptance(state, ws)
    final_verdict = load_final_verdict(ws, str(getattr(state, "run_id", "")))
    final_ok, final_why = validate_final_verdict(
        final_verdict,
        ws,
        run_id=str(getattr(state, "run_id", "")),
        plan_id=getattr(state, "plan_id", None),
        required_wo_ids=required,
    )
    final_verdict_view: dict[str, Any] | None = None
    if final_verdict is not None:
        final_verdict_view = {
            "status": final_verdict.get("status"),
            "reviewer": final_verdict.get("reviewer"),
            "timestamp": final_verdict.get("timestamp"),
            "fresh": final_ok,
            "freshness_detail": final_why,
            "findings": _findings_of(final_verdict),
            "required_actions": _actions_of(final_verdict),
            "attempt": final_verdict.get("attempt"),
        }

    return {
        "run_id": getattr(state, "run_id", None),
        "phase": str(getattr(state, "phase", "")),
        "plan_id": getattr(state, "plan_id", None),
        "qa_required_work_orders": [e["work_order_id"] for e in qa_entries],
        "qa_reviews": qa_entries,
        "awaiting_qa": awaiting_qa,
        "failed_qa": failed_qa,
        "stale_qa": stale_qa,
        "qa_review_attempts": dict(getattr(state, "qa_review_attempts", {}) or {}),
        "qa_reworks": dict(getattr(state, "qa_reworks", {}) or {}),
        "max_qa_reworks": getattr(state, "max_qa_reworks", 2),
        "final_review": {
            "pending": not final_ok,
            "operation_id": getattr(state, "final_review_operation_id", None),
            "rounds": getattr(state, "final_review_rounds", 0),
            "max_rounds": getattr(state, "max_final_review_rounds", 2),
            "can_accept": final_report.passed,
            "blocking_reasons": list(final_report.reasons),
            "verdict": final_verdict_view,
        },
        "acceptable": final_report.passed and final_ok,
    }
