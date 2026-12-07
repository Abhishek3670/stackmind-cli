"""Authoring Readiness Gate — atomic publication validation for governed artifacts.

Pure deterministic validator invoked by the lifecycle supervisor between
AUTHORING and DISPATCHING.  It verifies that the set of Architect-authored
Work Orders and Contracts is complete, mutually consistent, and safe to
publish before any worker dispatch can begin (CONTRACT-01, HARNESS-01).

The gate is fail-closed: any issue prevents publication and routes the run
to ARCHITECT_REPAIR with structured evidence instead of dispatching a
partially authored artifact set.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from fnmatch import fnmatch
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from typing import Any, Sequence
import yaml

from validators.harness.authoring_gate import AuthoringGate
from validators.harness.authoring_policy import (
    MILESTONE_ID_FIELD,
    QA_VERDICT_CHANNEL,
    QA_VERDICT_PROBE_PATH,
    TEST_PLAN_FIELD,
    repair_action as policy_repair_action,
)

# Roles that may be assigned implementation work.  The architect role is
# excluded: implementation milestones must be dispatched to workers.
PERMITTED_WORKER_ROLES = ("codex", "gemini", "gemma", "local-llm")

_PLANNING_WO_IDS = {"WO-000"}
_WO_ID_PATTERN = re.compile(r"^WO-[0-9]{3,}$")


def _parse_wo_index(wo_id: str | None) -> int | None:
    if not wo_id:
        return None
    m = re.match(r"^WO-([0-9]+)$", str(wo_id).strip())
    return int(m.group(1)) if m else None


@dataclass(frozen=True)
class ReadinessIssue:
    """One structured readiness failure with a stable, machine-readable code.

    Beyond the legacy fields, every issue carries actionable remediation
    (``required_action``) and the canonical policy rule it derives from, so a
    repair turn never has to infer the fix from an opaque error code.
    """

    code: str
    category: str
    message: str
    work_order_id: str | None = None
    artifact_path: str | None = None
    why: str | None = None
    actual_state: str | None = None
    expected_state: str | None = None
    required_action: str | None = None
    canonical_rule: str | None = None
    affected_artifacts: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "category": self.category,
            "message": self.message,
            "work_order_id": self.work_order_id,
            "artifact_path": self.artifact_path,
            "why": self.why,
            "actual_state": self.actual_state,
            "expected_state": self.expected_state,
            "required_action": self.required_action,
            "canonical_rule": self.canonical_rule,
            "affected_artifacts": list(self.affected_artifacts),
        }

    def affected(self) -> tuple[str, ...]:
        """All artifact paths this issue implicates (explicit + derived)."""
        paths = set(self.affected_artifacts)
        if self.artifact_path:
            paths.add(self.artifact_path)
        return tuple(sorted(paths))


@dataclass(frozen=True)
class AuthoringReadinessResult:
    """Structured result returned by the readiness gate (never an exception)."""

    ready: bool
    plan_id: str
    artifact_paths: tuple[str, ...] = ()
    issues: tuple[ReadinessIssue, ...] = field(default_factory=tuple)
    warnings: tuple[str, ...] = ()

    def issue_codes(self) -> tuple[str, ...]:
        return tuple(sorted({issue.code for issue in self.issues}))


@dataclass
class _WorkOrderArtifact:
    wo_id: str
    path: str
    data: dict[str, Any]


@dataclass
class _ContractArtifact:
    path: str
    data: dict[str, Any]
    work_order: str | None
    agent_id: str | None


def _issue(issues: list[ReadinessIssue], code: str, category: str, message: str, **kw: Any) -> None:
    issues.append(ReadinessIssue(code, category, message, **kw))


_TITLE_STOP_WORDS = {
    "and", "the", "for", "of", "a", "an", "to", "in", "with", "on", "by", "at", "as", "via"
}

_ACTION_PREFIX_VERBS = {
    "implement", "implementation", "create", "creating", "build", "building",
    "add", "adding", "develop", "development", "setup", "set", "author", "authoring",
    "perform", "execute"
}

_SYNONYM_CLUSTERS = (
    {"qa", "quality", "assurance"},
    {"test", "testing", "tests", "validation", "validate", "verify", "verification"},
    {"release", "gitops", "packaging", "package", "versioning", "version", "deployment", "deploy", "finalization"},
    {"engine", "logic", "core"},
    {"scaffolding", "scaffold", "setup", "init", "initialize", "initialization", "structure"},
    {"ui", "frontend", "interface"},
    {"api", "backend", "endpoint", "service"},
    {"calc", "calculate", "calculation", "calculator"},
)


def _stem(word: str) -> str:
    w = word.lower()
    for sfx in ("ing", "tion", "tions", "ment", "es", "s"):
        if len(w) > len(sfx) + 2 and w.endswith(sfx):
            return w[:-len(sfx)]
    return w


def _expand_tokens(tokens: set[str]) -> set[str]:
    expanded = set(tokens)
    for t in list(tokens):
        st = _stem(t)
        expanded.add(st)
        for cluster in _SYNONYM_CLUSTERS:
            if t in cluster or st in {_stem(c) for c in cluster}:
                expanded.update(cluster)
                expanded.update(_stem(c) for c in cluster)
    return expanded


def _title_tokens(value: Any) -> set[str]:
    return {
        t for t in re.sub(r"[^a-z0-9 ]+", " ", str(value or "").lower()).split()
        if t not in _TITLE_STOP_WORDS
    }


def _title_token_list(value: Any) -> list[str]:
    return [
        t for t in re.sub(r"[^a-z0-9 ]+", " ", str(value or "").lower()).split()
        if t not in _TITLE_STOP_WORDS
    ]


def _contains_contiguous(haystack: list[str], needle: list[str]) -> bool:
    """True when `needle` appears as a contiguous run of tokens inside `haystack`."""
    n = len(needle)
    if n == 0 or n > len(haystack):
        return False
    return any(haystack[i : i + n] == needle for i in range(len(haystack) - n + 1))


def milestone_matches(milestone: str, wo_title: str) -> bool:
    """Deterministic lenient matcher: containment, synonym expansion, or token overlap.

    Containment is checked in the ORIGINAL token order (so a work order titled
    "Frontend Scaffolding" matches the plan milestone "Frontend Scaffolding
    (Agent: gemini)") as well as on the legacy sorted-token text; the sorted
    variant alone silently rejected titles whose trailing annotations sorted
    between the title's own words.
    Also handles domain synonyms (e.g. QA <-> Quality Assurance, Testing <-> Validation,
    Release <-> Packaging/Versioning), action verb stripping, and stemming.
    """
    m_tokens = _title_tokens(milestone)
    w_tokens = _title_tokens(wo_title)
    if not m_tokens or not w_tokens:
        return False
    if m_tokens == w_tokens:
        return True
    m_list = _title_token_list(milestone)
    w_list = _title_token_list(wo_title)
    if _contains_contiguous(m_list, w_list) or _contains_contiguous(w_list, m_list):
        return True
    m_text = " ".join(sorted(m_tokens))
    w_text = " ".join(sorted(w_tokens))
    if m_text == w_text or m_text in w_text or w_text in m_text:
        return True
    overlap = len(m_tokens & w_tokens) / max(len(m_tokens), len(w_tokens))
    if overlap >= 0.6:
        return True

    # Semantic & synonym-expanded matching
    m_core = m_tokens - _ACTION_PREFIX_VERBS
    w_core = w_tokens - _ACTION_PREFIX_VERBS
    if not m_core or not w_core:
        return False
    if m_core == w_core:
        return True

    raw_overlap = len(m_core & w_core) / max(len(m_core), len(w_core))
    if raw_overlap >= 0.6 or (raw_overlap >= 0.5 and len(m_core & w_core) >= 2):
        return True

    m_exp = _expand_tokens(m_core)
    w_exp = _expand_tokens(w_core)
    inter = m_exp & w_exp
    if not inter:
        return False

    m_core_matched = sum(
        1 for t in m_core
        if t in w_exp or _stem(t) in w_exp or any(t in c and bool(w_exp & c) for c in _SYNONYM_CLUSTERS)
    )
    w_core_matched = sum(
        1 for t in w_core
        if t in m_exp or _stem(t) in m_exp or any(t in c and bool(m_exp & c) for c in _SYNONYM_CLUSTERS)
    )
    if m_core_matched >= 2 and w_core_matched >= 2:
        return True
    if len(m_core) == 1 and len(w_core) == 1 and m_core_matched == 1 and w_core_matched == 1:
        return True
    if (m_core_matched / len(m_core) >= 0.6) and (w_core_matched / len(w_core) >= 0.6):
        return True

    return False


def load_expected_milestones(workspace: Path | str) -> list[str] | None:
    """Parse PLAN.md milestone titles; returns None when the plan is unparseable.

    The supervisor passes these to the readiness gate so that every expected
    implementation milestone must be covered by exactly one authored work order.
    Prefer :func:`load_plan_milestones` for structured (id + agent) references.
    """
    refs = load_plan_milestones(workspace)
    if refs is None:
        return None
    titles = [
        ref["title"] for ref in refs
        if ref["title"]
        and not _is_architecture_or_meta_milestone(ref)
        and str(ref.get("status") or "").upper() != "COMPLETED"
    ]
    return titles or None


def load_plan_milestones(workspace: Path | str) -> list[dict[str, Any]] | None:
    """Parse PLAN.md into structured milestone references.

    Returns [{"id": ..., "title": ..., "agent": ...}, ...] with the semantic
    title separated from any trailing "(Agent: <id>)" annotation, or None when
    the plan is missing/unparseable/empty.
    """
    from validators.harness.plan import resolve_playbook_file
    plan_file = resolve_playbook_file(workspace, "PLAN.md")
    if not plan_file.is_file():
        return None
    try:
        content = plan_file.read_text(encoding="utf-8")
    except Exception:
        return None
    refs: list[dict[str, Any]] = []
    try:
        from validators.harness.plan import parse_plan

        parsed = parse_plan(content)
        for m in parsed.milestones:
            if m.title:
                refs.append({
                    "id": m.id,
                    "title": m.title,
                    "agent": m.agent,
                    "tasks": list(getattr(m, "tasks", []) or []),
                    "status": getattr(m, "status", "PENDING"),
                })
    except Exception:
        pass

    # Also parse explicit Work Orders markdown table if present (e.g. ## Work Orders / ## Tasks)
    try:
        wo_table_match = re.search(
            r"^##\s+[^\n]*(?:Work Orders|Tasks|Work-Orders)[^\n]*\n(.*?)(?=^##\s+|\Z)",
            content,
            re.MULTILINE | re.DOTALL | re.IGNORECASE,
        )
        if wo_table_match:
            lines = [l.strip() for l in wo_table_match.group(1).splitlines() if l.strip().startswith("|")]
            if len(lines) >= 3:
                headers = [h.strip().lower() for h in lines[0].split("|")[1:-1]]
                id_idx = next((i for i, h in enumerate(headers) if h in ("id", "wo", "wo id", "wo-id", "work order")), None)
                title_idx = next((i for i, h in enumerate(headers) if h in ("title", "name", "task", "description")), None)
                agent_idx = next((i for i, h in enumerate(headers) if h in ("agent", "assigned", "assigned agent", "role")), None)
                for line in lines[2:]:
                    cols = [c.strip() for c in line.split("|")[1:-1]]
                    row_id = cols[id_idx] if id_idx is not None and id_idx < len(cols) else ""
                    row_title = cols[title_idx] if title_idx is not None and title_idx < len(cols) else ""
                    row_agent = cols[agent_idx] if agent_idx is not None and agent_idx < len(cols) else ""
                    row_id = re.sub(r"[`*]", "", row_id).strip()
                    row_title = re.sub(r"[`*]", "", row_title).strip()
                    row_agent = re.sub(r"[`*]", "", row_agent).strip().lower()
                    # Ignore markdown table separator rows (e.g. | ------- | ------- |)
                    has_valid_id = bool(re.match(r"^WO-\d+$", row_id))
                    has_alnum_title = bool(re.search(r"[A-Za-z0-9]", row_title))
                    if not has_valid_id:
                        row_id = ""
                    if has_valid_id or has_alnum_title:
                        if not row_id or not any(r.get("id") == row_id for r in refs):
                            refs.append({
                                "id": row_id or f"WO-{len(refs)+1:03d}",
                                "title": row_title or row_id,
                                "agent": row_agent or "codex",
                                "tasks": [],
                                "status": "PENDING",
                            })
    except Exception:
        pass

    return refs or None


_FILE_CANDIDATE_PATTERN = re.compile(
    r"(?:[`\"'\s(\[{<]|^)([a-zA-Z0-9_\-\.\/]+\.[a-zA-Z0-9]{1,6})(?=[`\"'\s)\]}>,;:]|$)"
)


def _extract_paths_from_text(text: str) -> set[str]:
    if not text:
        return set()
    found = set()
    for m in _FILE_CANDIDATE_PATTERN.findall(text):
        clean = m.strip().strip("`\"'.,()").replace("\\", "/").lstrip("/").lower()
        if any(clean.endswith(ext) for ext in (
            ".txt", ".py", ".html", ".js", ".jsx", ".ts", ".tsx", ".css", ".md",
            ".json", ".yaml", ".yml", ".sql", ".db", ".sqlite", ".go", ".rs", ".vue", ".svelte",
        )):
            if not clean.startswith(".sync") and not clean.startswith(".git") and clean not in ("plan.md", "architecture.md", "design.md"):
                found.add(clean)
    for mf in ("package.json", "requirements.txt", "pyproject.toml", "cargo.toml", "go.mod", "version.md", "changelog.md"):
        if mf in text.lower():
            found.add(mf)
    return found


def load_superseded_wos(workspace: Path | str, surviving_ids: set[str]) -> list[dict[str, Any]]:
    """Return CANCELLED work-order payloads whose ``superseded_by`` resolves to a surviving WO."""
    cancelled_dir = Path(workspace) / ".sync" / "work-orders" / "CANCELLED"
    if not cancelled_dir.is_dir():
        return []
    superseded: list[dict[str, Any]] = []
    for cf in sorted(cancelled_dir.glob("*.yaml")):
        try:
            data = yaml.safe_load(cf.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        sup = str(data.get("superseded_by") or "").strip()
        if sup and sup in surviving_ids:
            superseded.append(data)
    return superseded


def superseded_milestone_is_covered(
    ref: dict[str, Any], superseded_wos: Sequence[dict[str, Any]]
) -> bool:
    """True when a plan milestone row was merged/superseded into an active or completed WO."""
    return any(_wo_matches_milestone(cw, ref) for cw in superseded_wos)


def _wo_matches_milestone(data: dict[str, Any], ref: dict[str, Any]) -> bool:
    """Match an authored work order to a plan milestone reference.

    Stable ``milestone_id`` equality is the primary identity; lexical title
    similarity and agent alignment are the backward-compatible fallback for
    artifacts that predate compiler-injected ids.
    """
    wo_id_val = str(data.get("id") or "").strip().lower()
    wo_mid = str(data.get(MILESTONE_ID_FIELD) or "").strip()
    ref_id = str(ref.get("id") or "").strip()
    if wo_id_val and ref_id and wo_id_val == ref_id.lower():
        return True
    if (
        re.fullmatch(r"wo-\d+", wo_id_val)
        and re.fullmatch(r"wo-\d+", ref_id.lower())
        and wo_id_val != ref_id.lower()
    ):
        return False
    if wo_mid and ref_id:
        if wo_mid.lower() == ref_id.lower():
            return True
        m_wo = re.search(r"(\d+)", wo_mid)
        m_ref = re.search(r"(\d+)", ref_id)
        if m_wo and m_ref:
            if m_wo.group(1) == m_ref.group(1):
                return True
            # Explicit distinct milestone numbers (e.g. Milestone 2 vs Milestone 1)
            # unless the plan table row uses a WO-### ID (handled above).
            if not ref_id.upper().startswith("WO-"):
                return False

    if milestone_matches(str(ref.get("title") or ""), str(data.get("title", ""))):
        return True

    ref_agent = str(ref.get("agent") or "").strip().lower()
    wo_assigned = data.get("assigned_agents")
    wo_agents = [
        str(a).strip().lower()
        for a in (wo_assigned if isinstance(wo_assigned, list) else [wo_assigned])
        if a
    ]
    if ref_agent:
        if ref_agent in wo_agents:
            m_tokens = _title_tokens(ref.get("title")) - _ACTION_PREFIX_VERBS
            w_tokens = _title_tokens(data.get("title")) - _ACTION_PREFIX_VERBS
            if m_tokens and w_tokens:
                m_exp = _expand_tokens(m_tokens)
                w_exp = _expand_tokens(w_tokens)
                shared_exact = m_tokens & w_tokens
                shared_exp = m_exp & w_exp
                m_matched = sum(1 for t in m_tokens if t in w_exp or _stem(t) in w_exp or any(t in c and bool(w_exp & c) for c in _SYNONYM_CLUSTERS))
                w_matched = sum(1 for t in w_tokens if t in m_exp or _stem(t) in m_exp or any(t in c and bool(m_exp & c) for c in _SYNONYM_CLUSTERS))
                if m_matched >= 2 and w_matched >= 2:
                    return True
                if len(m_tokens) == 1 and len(w_tokens) == 1 and m_matched == 1 and w_matched == 1:
                    return True
                if (m_matched / len(m_tokens) >= 0.6) and (w_matched / len(w_tokens) >= 0.6):
                    return True

    # Path / Deliverable overlap check: If work order deliverables or touched files overlap
    # with the files declared in ref's tasks or title, and assigned agents are compatible.
    if not (ref_agent and wo_agents and ref_agent not in wo_agents):
        ref_paths: set[str] = set()
        for t in ref.get("tasks") or []:
            ref_paths.update(_extract_paths_from_text(str(t)))
        ref_paths.update(_extract_paths_from_text(str(ref.get("title") or "")))

        if ref_paths:
            wo_paths: set[str] = set()
            deliv = data.get("deliverable") or {}
            if deliv.get("path"):
                wo_paths.add(str(deliv["path"]).strip().replace("\\", "/").lstrip("/").lower())
            for d in data.get("deliverables") or []:
                if isinstance(d, dict) and d.get("path"):
                    wo_paths.add(str(d.get("path")).strip().replace("\\", "/").lstrip("/").lower())
            impl = data.get("implementation_estimate") or {}
            for ef in impl.get("expected_files") or []:
                if ef:
                    wo_paths.add(str(ef).strip().replace("\\", "/").lstrip("/").lower())
            wo_paths.update(_extract_paths_from_text(str(data.get("description") or "")))
            wo_paths.update(_extract_paths_from_text(str(data.get("title") or "")))

            if wo_paths & ref_paths:
                return True

    return False


def _is_meta_work_order(data: dict[str, Any]) -> bool:
    """Identify supervisor meta-orders (planning, integration review) not subject to worker checks."""
    wo_id = str(data.get("id") or "").upper()
    if wo_id == "WO-000":
        return True
    wo_type = str(data.get("type") or "").upper()
    title = str(data.get("title") or "").lower()
    if wo_type in ("VALIDATION", "QA", "TEST", "AUDIT") and "integration review" in title:
        return True
    if wo_type in ("AUDIT", "PHASE"):
        return True
    if "integration review" in title:
        return True
    if wo_type in ("RESEARCH", "PHASE") and ("architecture" in title or "planning" in title or "enhancement" in title):
        return True
    assigned = data.get("assigned_agents") or []
    if isinstance(assigned, list) and assigned and all(str(a).lower() in ("claude", "architecture") for a in assigned):
        deliv = _extract_deliverable(data) or {}
        deliv_path = str(deliv.get("path") or "").lower()
        if "plan.md" in deliv_path or not deliv_path:
            return True
    return False


def _is_architecture_or_meta_milestone(ref: dict[str, Any] | Any) -> bool:
    """Identify architecture / planning / meta milestones not subject to worker work orders.

    Milestone 0 or milestones assigned to the Lead Architect ('claude' or 'architecture')
    are governance/scaffolding deliverables already produced by the Lead Architect via
    WO-000 and PLAN.md. They must not require a worker work order or be synthesized
    as worker tasks.
    """
    if hasattr(ref, "id") and hasattr(ref, "agent"):
        m_id = str(getattr(ref, "id", "") or "").strip().lower()
        agent = str(getattr(ref, "agent", "") or "").strip().lower()
        title = str(getattr(ref, "title", "") or "").strip().lower()
    elif isinstance(ref, dict):
        m_id = str(ref.get("id") or "").strip().lower()
        agent = str(ref.get("agent") or "").strip().lower()
        title = str(ref.get("title") or "").strip().lower()
    else:
        m_id = ""
        agent = ""
        title = str(ref).strip().lower()

    if m_id in ("m0", "milestone 0", "0"):
        return True
    if agent in ("claude", "architecture"):
        return True
    if "architecture" in title and ("scaffolding" in title or "work-order" in title or "wo-000" in title):
        return True
    return False


def _path_matches_rule(norm_path: str, pattern: str) -> bool:
    p_norm = pattern.replace("\\", "/")
    if p_norm.startswith("./"):
        p_norm = p_norm[2:]
    p_norm = p_norm.lstrip("/")
    base = p_norm.rstrip("/")
    return (
        norm_path == p_norm
        or fnmatch(norm_path, p_norm)
        or fnmatch(norm_path, base + "/*")
        or fnmatch(norm_path, base + "/**")
        or norm_path.startswith(base + "/")
    )


_CODE_EXTENSIONS = (
    ".py", ".ts", ".js", ".go", ".rs", ".dart", ".jsx", ".tsx", ".c", ".cpp", ".java", ".rb", ".php"
)
_DOC_EXTENSIONS = (".md", ".txt", ".json", ".yaml", ".yml")
_NON_CODE_EXTENSIONS = (
    ".md", ".txt", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg",
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico", ".bmp",
    ".woff", ".woff2", ".ttf", ".eot", ".otf",
    ".mp4", ".webm", ".mp3", ".wav",
    ".css", ".scss", ".sass", ".less",
    ".lock", ".map",
)


def _is_test_artifact(path: str) -> bool:
    norm = str(path).replace("\\", "/").strip().lstrip("/")
    if norm.startswith("./"):
        norm = norm[2:]
    if not norm:
        return False
    parts = norm.lower().split("/")
    if parts[0] in ("tests", "test"):
        return True
    stem = Path(norm).stem.lower()
    return stem.startswith("test_") or stem.endswith("_test")


def _is_code_deliverable(deliv_type: str, deliv_path: str) -> bool:
    """Mirror the D024 gate's code classification for companion-test planning."""
    norm = (deliv_path or "").replace("\\", "/").strip().lstrip("/")
    if norm.startswith("./"):
        norm = norm[2:]
    if not norm or norm.endswith("/") or not Path(norm).suffix:
        return False
    lower = norm.lower()
    if any(lower.endswith(ext) for ext in _NON_CODE_EXTENSIONS):
        return False
    if deliv_type == "code":
        return True
    return any(lower.endswith(ext) for ext in _CODE_EXTENSIONS)


_TEST_PATH_PATTERN = re.compile(
    r"(?:\b|[\s`\"'(\[])(?:tests?/)?(?:[A-Za-z0-9_\-/]*test_[A-Za-z0-9_\-]+|[A-Za-z0-9_\-/]+(?:_test|\.test|\.spec))\.(?:py|js|ts|mjs|cjs|jsx|tsx)"
)


def _extract_deliverable(data: dict[str, Any]) -> dict[str, Any] | None:
    """Extract primary deliverable spec, falling back to first item of deliverables list."""
    deliv = data.get("deliverable")
    if isinstance(deliv, dict) and deliv.get("type"):
        return deliv
    delivs = data.get("deliverables")
    if isinstance(delivs, list) and delivs:
        first = delivs[0]
        if isinstance(first, dict) and first.get("type"):
            return first
    if isinstance(deliv, dict):
        return deliv
    return None


def _planned_test_paths(data: dict[str, Any]) -> list[str]:
    """Collect the test artifact paths a work order plans to produce."""
    planned: list[str] = []
    deliverable = _extract_deliverable(data)
    if isinstance(deliverable, dict):
        p = str(deliverable.get("path") or "").replace("\\", "/").strip().lstrip("/")
        if p and _is_test_artifact(p):
            planned.append(p)
    estimate = data.get("implementation_estimate")
    if isinstance(estimate, dict):
        for f in estimate.get("expected_files") or []:
            norm = str(f).replace("\\", "/").strip().lstrip("/")
            if norm and _is_test_artifact(norm) and norm not in planned:
                planned.append(norm)
    text = f"{data.get('title', '')}\n{data.get('description', '')}"
    for match in _TEST_PATH_PATTERN.findall(text):
        norm = match.strip().strip("`\"'(),[]").replace("\\", "/").lstrip("./")
        if norm and _is_test_artifact(norm) and norm not in planned:
            planned.append(norm)
    return planned


def _declared_test_plan_entries(data: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
    """Parse and validate a work order's declared ``test_plan`` field.

    Returns (normalized entries, error).  Each normalized entry is
    {"sources": [str, ...], "tests": [str, ...]} with clean relative paths.
    An explicit test_plan is the authoritative coverage declaration: per-file
    or consolidated mappings are both supported by policy.
    """
    raw = data.get(TEST_PLAN_FIELD)
    if raw is None:
        return [], None
    if not isinstance(raw, list):
        return [], "test_plan must be a list of {source|sources, tests} mappings"
    entries: list[dict[str, Any]] = []
    for index, entry in enumerate(raw):
        if not isinstance(entry, dict):
            return [], f"test_plan[{index}] must be a mapping with 'tests' and 'source'/'sources'"
        raw_sources = entry.get("sources")
        if raw_sources is None:
            raw_sources = [entry["source"]] if entry.get("source") else []
        if isinstance(raw_sources, str):
            raw_sources = [raw_sources]
        raw_tests = entry.get("tests")
        if isinstance(raw_tests, str):
            raw_tests = [raw_tests]
        if not isinstance(raw_sources, list) or not isinstance(raw_tests, list):
            return [], f"test_plan[{index}] 'sources' and 'tests' must be lists of paths"
        sources = [_normalize_rel_path(s) for s in raw_sources if _normalize_rel_path(s)]
        tests = [_normalize_rel_path(t) for t in raw_tests if _normalize_rel_path(t)]
        if not sources or not tests:
            return [], f"test_plan[{index}] must declare at least one source and one test path"
        for t in tests:
            if not _is_test_artifact(t):
                return [], (
                    f"test_plan[{index}] test path '{t}' is not a test artifact "
                    "(must live under tests/ or follow the test_* naming convention)"
                )
        entries.append({"sources": sources, "tests": tests})
    return entries, None


def _normalize_rel_path(path_str: Any) -> str:
    v = str(path_str or "").replace("\\", "/").strip().lstrip("/")
    return v[2:] if v.startswith("./") else v


def _covers_stem(test_path: str, stem: str) -> bool:
    name = Path(str(test_path).replace("\\", "/")).stem.lower()
    return name.startswith(f"test_{stem}") or name.endswith(f"{stem}_test") or f"_{stem}_" in f"_{name}_"


def _scope_allows(contract_data: dict[str, Any], rel_path: str) -> bool:
    scope = contract_data.get("scope")
    if not isinstance(scope, dict):
        return False
    allow_rules = scope.get("allow")
    norm = rel_path.replace("\\", "/").lstrip("/")
    # Check explicit deny rules first
    for rule in scope.get("deny", []) or []:
        pat = rule.get("module") or rule.get("path") if isinstance(rule, dict) else str(rule)
        if pat and _path_matches_rule(norm, str(pat)):
            return False
    # If allow rules are omitted or empty, specialized workers are free to write own files
    if not allow_rules:
        return True
    for rule in allow_rules:
        if isinstance(rule, dict):
            pattern = rule.get("module") or rule.get("path") or rule.get("target")
        elif isinstance(rule, str):
            pattern = rule
        else:
            pattern = None
        if pattern and _path_matches_rule(norm, str(pattern)):
            return True
    return False


def _wo_writable_scope_patterns(data: dict[str, Any], contract_data: dict[str, Any] | None) -> list[str]:
    """Collect normalized deliverable, expected_files, and concrete writable scope.allow patterns."""
    from validators.kernel.work_order_ops import normalize_deliverable_path

    patterns: list[str] = []
    assigned = data.get("assigned_agents")
    first_owner = (
        str(assigned[0]).lower().strip()
        if isinstance(assigned, list) and assigned
        else str(assigned or "").lower().strip()
    )
    is_qa = first_owner == "gemma" or str(data.get("type", "")).upper() == "VALIDATION"

    def _add(raw: Any, *, from_scope_allow: bool = False) -> None:
        norm = normalize_deliverable_path(raw)
        if not norm:
            return
        if from_scope_allow:
            # Ignore catch-all repo wildcards, top-level role sandboxes (e.g. src/**, public/**, tests/**),
            # coordination channels (.sync/**), and PLAN.md read/reference entries.
            if norm in ("*", "**", "./*", "./**", "plan.md") or norm.startswith(".sync/") or norm == ".sync":
                return
            if "*" in norm or "?" in norm:
                prefix = _writable_pattern_base(norm)
                if not prefix or "/" not in prefix:
                    return
            # QA orders own test suites under tests/, not source modules allowed for test execution.
            if is_qa and not _is_test_artifact(norm):
                return
        if norm not in patterns:
            patterns.append(norm)

    deliv = _extract_deliverable(data)
    if isinstance(deliv, dict) and deliv.get("path"):
        _add(deliv["path"])
    for extra in data.get("deliverables") or ():
        if isinstance(extra, dict) and extra.get("path"):
            _add(extra["path"])
        elif isinstance(extra, str) and extra.strip():
            _add(extra)
    est = data.get("implementation_estimate")
    if isinstance(est, dict):
        for ef in est.get("expected_files") or ():
            _add(ef)
    if isinstance(contract_data, dict):
        scope = contract_data.get("scope")
        if isinstance(scope, dict) and str(scope.get("write") or "read-write").lower() != "read-only":
            for rule in scope.get("allow") or ():
                pat = (
                    rule.get("module") or rule.get("path") or rule.get("target")
                    if isinstance(rule, dict)
                    else (rule if isinstance(rule, str) else None)
                )
                if pat:
                    _add(pat, from_scope_allow=True)
    return patterns


def _writable_pattern_base(pattern: str) -> str:
    """Reduce a normalized path or glob pattern to its static directory/file prefix."""
    p = str(pattern or "").replace("\\", "/").strip("/")
    for marker in ("/**", "/*", "*"):
        if marker in p:
            p = p.split(marker, 1)[0].rstrip("/")
    return p


def _writable_patterns_overlap(left: str, right: str) -> bool:
    """Return True if two normalized deliverable or writable scope patterns can collide."""
    from validators.kernel.work_order_ops import deliverable_paths_overlap

    if deliverable_paths_overlap(left, right):
        return True
    if ("*" in left or "*" in right or "?" in left or "?" in right):
        base_a = _writable_pattern_base(left)
        base_b = _writable_pattern_base(right)
        return bool(base_a and base_b and deliverable_paths_overlap(base_a, base_b))
    return False


def validate_authoring_readiness(
    workspace: Path | str,
    plan_id: str = "",
    expected_milestones: Sequence[str] | None = None,
    planning_wo_id: str = "WO-000",
    completed_wo_ids: Sequence[str] | None = None,
    superseded_wo_ids: Sequence[str] | None = None,
    require_acceptance_criteria: bool = False,
) -> AuthoringReadinessResult:
    """Validate the authored artifact set for atomic publication.

    Returns a structured :class:`AuthoringReadinessResult`; never raises for
    validation findings.  Only unexpected I/O problems degrade gracefully.
    """
    ws = Path(workspace)
    try:
        from validators.kernel.work_order_ops import heal_work_order_graph
        heal_work_order_graph(ws)
    except Exception:
        pass
    issues: list[ReadinessIssue] = []
    warnings: list[str] = []
    artifact_paths: list[str] = []
    skip_ids = _PLANNING_WO_IDS | ({planning_wo_id} if planning_wo_id else set())
    superseded_set = set(superseded_wo_ids or ())

    gate = AuthoringGate(project_root=ws)

    # ── 1. Discover and parse artifacts ─────────────────────────────
    active_dir = ws / ".sync" / "work-orders" / "ACTIVE"
    completed_dir = ws / ".sync" / "work-orders" / "COMPLETED"
    cancelled_dir = ws / ".sync" / "work-orders" / "CANCELLED"
    contracts_dir = ws / ".sync" / "contracts"

    wo_files: dict[str, tuple[str, dict[str, Any]]] = {}
    completed_wo_files: dict[str, tuple[str, dict[str, Any]]] = {}
    duplicate_ids: set[str] = set()
    p_idx = _parse_wo_index(planning_wo_id)
    if active_dir.is_dir():
        for f in sorted(active_dir.glob("*.yaml")):
            rel = f.relative_to(ws).as_posix()
            data = _load_yaml(f, issues, rel)
            if data is None:
                continue
            wo_id = str(data.get("id") or f.stem)
            if wo_id in skip_ids or wo_id in superseded_set:
                continue
            status = str(data.get("status", "")).upper()
            if status in ("COMPLETED", "CANCELLED", "FAILED", "SUPERSEDED") or data.get("completion"):
                if data.get("completion"):
                    completed_wo_files[wo_id] = (rel, data)
                continue
            if (completed_dir / f"{wo_id}.yaml").is_file() or (cancelled_dir / f"{wo_id}.yaml").is_file():
                continue
            if p_idx is not None and (_parse_wo_index(wo_id) or 0) <= p_idx:
                continue
            if _is_meta_work_order(data):
                continue
            artifact_paths.append(rel)
            if wo_id in wo_files:
                duplicate_ids.add(wo_id)
                _issue(issues, "DUPLICATE_WORK_ORDER", "coverage", f"Work order '{wo_id}' is defined by more than one artifact " f"('{wo_files[wo_id][0]}' and '{rel}')", work_order_id=wo_id, artifact_path=rel)
                continue
            wo_files[wo_id] = (rel, data)
    else:
        _issue(issues, "NO_WORK_ORDERS", "coverage", f"Active work order directory '{active_dir.name}' does not exist; nothing authored", artifact_path=".sync/work-orders/ACTIVE")

    if completed_dir.is_dir():
        for f in sorted(completed_dir.glob("*.yaml")):
            rel = f.relative_to(ws).as_posix()
            data = _load_yaml(f, issues, rel)
            if data is None:
                continue
            wo_id = str(data.get("id") or f.stem)
            if wo_id in skip_ids or _is_meta_work_order(data):
                continue
            completed_wo_files[wo_id] = (rel, data)

    contracts: dict[str, _ContractArtifact] = {}
    if contracts_dir.is_dir():
        for f in sorted(contracts_dir.glob("*.yaml")):
            rel = f.relative_to(ws).as_posix()
            data = _load_yaml(f, issues, rel)
            if data is None:
                continue
            wo_ref = str(data.get("work_order") or f.stem)
            if wo_ref in skip_ids:
                continue
            if p_idx is not None and (_parse_wo_index(wo_ref) or 0) <= p_idx:
                continue
            if _is_meta_work_order(data):
                continue
            is_arch_agent = str(data.get("agent_id") or "").lower() in ("claude", "architecture")
            is_recovery = str(data.get("synthesized_by") or "").startswith("recovery-repair")
            if is_arch_agent and not is_recovery:
                continue
            if (completed_dir / f"{wo_ref}.yaml").is_file() or (cancelled_dir / f"{wo_ref}.yaml").is_file() or (wo_ref in superseded_set):
                continue
            cand = ws / ".sync" / "work-orders" / "ACTIVE" / f"{wo_ref}.yaml"
            if cand.is_file():
                try:
                    c_data = yaml.safe_load(cand.read_text(encoding="utf-8")) or {}
                    if str(c_data.get("status", "")).upper() in ("COMPLETED", "CANCELLED", "FAILED") or c_data.get("completion"):
                        continue
                except Exception:
                    pass
            artifact_paths.append(rel)
            contracts[wo_ref or f.stem] = _ContractArtifact(
                path=rel, data=data, work_order=wo_ref or None, agent_id=data.get("agent_id")
            )
    else:
        _issue(issues, "NO_CONTRACTS", "coverage", f"Contracts directory does not exist; no contracts authored", artifact_path=".sync/contracts")

    if not wo_files and not any(i.category == "yaml" for i in issues):
        # Only surface NO_WORK_ORDERS once even if both directories are missing
        if not any(i.code == "NO_WORK_ORDERS" for i in issues):
            _issue(issues, "NO_WORK_ORDERS", "coverage", "No authored worker work orders found for the current authoring revision")

    for wo_id in duplicate_ids:
        wo_files.pop(wo_id, None)

    # ── 2. Per-artifact schema/semantic validation (reuse AuthoringGate) ──
    for wo_id, (rel, data) in wo_files.items():
        content = _read_text(ws / rel)
        if content is not None:
            decision = gate.validate_artifact_content(rel, content, agent=None, project_root=ws)
            for err in decision.errors:
                _issue(issues, _issue_code_from_gate_error(err, "WORK_ORDER_INVALID"), "schema", err, work_order_id=wo_id, artifact_path=rel)

    for wo_ref, contract in contracts.items():
        content = _read_text(ws / contract.path)
        if content is not None:
            decision = gate.validate_artifact_content(contract.path, content, agent=None, project_root=ws)
            for err in decision.errors:
                _issue(issues, _issue_code_from_gate_error(err, "CONTRACT_INVALID"), "schema", err, work_order_id=wo_ref or None, artifact_path=contract.path)

    # ── 3. Coverage: every WO has exactly one matching contract ─────
    for wo_id, (rel, data) in sorted(wo_files.items()):
        if wo_id not in contracts:
            _issue(issues, "MISSING_CONTRACT", "coverage", f"Work order '{wo_id}' has no matching contract at .sync/contracts/{wo_id}.yaml", work_order_id=wo_id, artifact_path=rel)

    for wo_ref, contract in sorted(contracts.items()):
        if wo_ref in wo_files or wo_ref in completed_wo_files:
            continue
        # Supervisor-synthesized recovery-repair authorizations are bookkeeping,
        # not architect artifacts: a transitional contract for a superseded
        # work order (split recovery) is retired by the supervisor and is not
        # an orphaned architect-authored artifact.
        if str(contract.data.get("synthesized_by") or "").startswith("recovery-repair"):
            continue
        # Prior-run contracts or contracts for excluded/non-active work orders are not orphans of this run
        if wo_ref in skip_ids or (p_idx is not None and (_parse_wo_index(wo_ref) or 0) <= p_idx):
            continue
        if _is_meta_work_order(contract.data) or str(contract.data.get("agent_id") or "").lower() in ("claude", "architecture"):
            continue
        is_archived_or_terminal = False
        for folder in ("BLOCKED", "COMPLETED", "ACTIVE"):
            cand = ws / ".sync" / "work-orders" / folder / f"{wo_ref}.yaml"
            if cand.is_file():
                try:
                    c_data = yaml.safe_load(cand.read_text(encoding="utf-8")) or {}
                    st = str(c_data.get("status", "")).upper()
                    if folder in ("BLOCKED", "COMPLETED") or st in ("COMPLETED", "BLOCKED", "FAILED", "CANCELLED") or c_data.get("completion"):
                        is_archived_or_terminal = True
                        break
                except Exception:
                    pass
        if not is_archived_or_terminal:
            archive_dir = ws / ".sync" / "archive"
            if archive_dir.is_dir():
                for af in archive_dir.rglob("*.yaml"):
                    if wo_ref in af.name:
                        is_archived_or_terminal = True
                        break
        if is_archived_or_terminal:
            continue
        _issue(issues, "ORPHAN_CONTRACT", "coverage", f"Contract '{contract.path}' references work order '{wo_ref}' " f"which is not an active authored work order", work_order_id=wo_ref, artifact_path=contract.path)

    # ── 4. Milestone coverage ───────────────────────────────────────
    if expected_milestones:
        p_idx = _parse_wo_index(planning_wo_id)
        if completed_wo_ids is not None:
            valid_completed = set(completed_wo_ids)
            plan_completed_wos = {
                wid: item for wid, item in completed_wo_files.items()
                if wid in valid_completed
            }
        elif p_idx is not None:
            plan_completed_wos = {
                wid: item for wid, item in completed_wo_files.items()
                if (_parse_wo_index(wid) or 0) > p_idx
            }
        else:
            plan_completed_wos = dict(completed_wo_files)
        all_known_wos = {**plan_completed_wos, **wo_files}
        superseded_wos = load_superseded_wos(ws, set(all_known_wos.keys()))
        refs: list[dict[str, Any]] = []
        for entry in expected_milestones:
            if isinstance(entry, dict):
                refs.append(
                    {
                        "id": str(entry.get("id") or "").strip(),
                        "title": str(entry.get("title") or ""),
                        "agent": entry.get("agent"),
                    }
                )
            else:
                refs.append({"id": "", "title": str(entry), "agent": None})
        for ref in refs:
            if _is_architecture_or_meta_milestone(ref) or str(ref.get("status") or "").upper() == "COMPLETED":
                continue
            matched = [
                wo_id for wo_id, (_rel, data) in all_known_wos.items()
                if _wo_matches_milestone(data, ref)
            ]
            if len(matched) == 1:
                continue
            elif len(matched) == 0:
                if superseded_milestone_is_covered(ref, superseded_wos):
                    continue
                _issue(
                    issues,
                    "MILESTONE_UNCOVERED",
                    "coverage",
                    f"Expected implementation milestone '{ref['title']}' has no authored work order",
                    why=(
                        "Every approved plan milestone must map to at least one authored "
                        "work order before dispatch."
                    ),
                    actual_state=f"no authored work order matches milestone '{ref['title']}'",
                    expected_state=(
                        "one work order with milestone_id "
                        f"'{ref['id']}' (or an equivalent title)"
                    ),
                    required_action=policy_repair_action("milestone.identity"),
                    canonical_rule="milestone.identity",
                )
            else:
                ref_id_str = str(ref.get("id") or "").strip().lower()
                explicit_matches = [
                    wo_id for wo_id in matched
                    if ref_id_str and str(all_known_wos[wo_id][1].get(MILESTONE_ID_FIELD) or "").strip().lower() == ref_id_str
                ]
                # If they matched solely via heuristic title matching without explicit
                # milestone_ids, surface the ambiguity. Explicit milestone_id linkage
                # signals intentional 1:N milestone decomposition.
                if len(explicit_matches) != len(matched):
                    _issue(
                        issues,
                        "MILESTONE_AMBIGUOUS",
                        "coverage",
                        f"Expected implementation milestone '{ref['title']}' is covered by multiple "
                        f"work orders ({', '.join(sorted(matched))}); split milestones via a "
                        "recovery decision instead",
                        why="Ambiguous coverage makes dispatch responsibility undefined.",
                        actual_state=f"work orders {', '.join(sorted(matched))} all match",
                        expected_state="exactly one matching work order per milestone",
                        required_action=(
                            "Re-title or re-scope the overlapping work orders so each plan "
                            "milestone has one owner; use a recovery decision to split "
                            "milestones when both work orders are genuinely required."
                        ),
                        canonical_rule="milestone.identity",
                        affected_artifacts=tuple(sorted(matched)),
                    )

    # ── 5. Contract binding, roles, deliverables, deps, budget, scope ──
    for wo_id, (rel, data) in sorted(wo_files.items()):
        if _is_meta_work_order(data):
            continue
        contract = contracts.get(wo_id)

        assigned = data.get("assigned_agents")
        primary_agent: str | None = None
        distinct_owners: list[str] = []
        if isinstance(assigned, list):
            for raw_agent in assigned:
                cand = str(raw_agent or "").lower().strip()
                if cand and cand not in distinct_owners:
                    distinct_owners.append(cand)
            if distinct_owners:
                primary_agent = distinct_owners[0]
        elif isinstance(assigned, str) and assigned.strip():
            primary_agent = assigned.lower().strip()
            distinct_owners = [primary_agent]
        if len(distinct_owners) > 1:
            _issue(
                issues,
                "MULTIPLE_WORK_ORDER_OWNERS",
                "coverage",
                f"Work order '{wo_id}' lists multiple owners ({', '.join(distinct_owners)}); each work order must have a single accountable owner",
                work_order_id=wo_id,
                artifact_path=rel,
            )
        if not primary_agent:
            _issue(issues, "WORKER_ROLE_UNASSIGNED", "coverage", f"Work order '{wo_id}' has no assigned worker role", work_order_id=wo_id, artifact_path=rel)
        elif primary_agent not in PERMITTED_WORKER_ROLES:
            _issue(issues, "WORKER_ROLE_NOT_PERMITTED", "coverage", f"Work order '{wo_id}' assigns '{primary_agent}' which is not a permitted " f"worker role ({', '.join(PERMITTED_WORKER_ROLES)})", work_order_id=wo_id, artifact_path=rel)
            primary_agent = None

        raw_verifier = data.get("verifier") if "verifier" in data else data.get("reviewer")
        if raw_verifier is not None:
            permitted_verifiers = set(PERMITTED_WORKER_ROLES) | {"claude", "architect"}
            verifier_ok = isinstance(raw_verifier, str) and raw_verifier.strip().lower() in permitted_verifiers
            if not verifier_ok:
                _issue(
                    issues,
                    "INVALID_VERIFIER",
                    "coverage",
                    f"Work order '{wo_id}' declares invalid verifier {raw_verifier!r}",
                    work_order_id=wo_id,
                    artifact_path=rel,
                )

        if contract is not None:
            if str(contract.data.get("work_order") or "") != wo_id:
                _issue(issues, "CONTRACT_WO_MISMATCH", "schema", f"Contract '{contract.path}' declares work_order " f"'{contract.data.get('work_order')}' but is bound to '{wo_id}'", work_order_id=wo_id, artifact_path=contract.path)
            is_recovery_contract = str(contract.data.get("synthesized_by") or "").startswith("recovery-repair")
            if not is_recovery_contract and primary_agent and str(contract.agent_id or "").lower().strip() != primary_agent:
                _issue(issues, "CONTRACT_AGENT_MISMATCH", "schema", f"Contract '{contract.path}' agent_id '{contract.agent_id}' does not match " f"work order assignee '{primary_agent}'", work_order_id=wo_id, artifact_path=contract.path)

            # Budget: explicitly present and positive
            budget = contract.data.get("budget")
            if not isinstance(budget, dict) or "max_files_touched" not in budget:
                _issue(issues, "BUDGET_MISSING", "budget", f"Contract '{contract.path}' must declare an explicit budget with " f"'max_files_touched'", work_order_id=wo_id, artifact_path=contract.path)
            else:
                max_files = budget.get("max_files_touched")
                if not isinstance(max_files, int) or isinstance(max_files, bool) or max_files < 1:
                    _issue(issues, "BUDGET_INVALID", "budget", f"Contract '{contract.path}' budget max_files_touched={max_files!r} " f"must be a positive integer", work_order_id=wo_id, artifact_path=contract.path)
                else:
                    estimate = data.get("implementation_estimate")
                    if isinstance(estimate, dict):
                        expected_files = estimate.get("expected_files")
                        if isinstance(expected_files, list) and len(expected_files) > max_files:
                            _issue(issues, "BUDGET_UNDER_ESTIMATE", "budget", f"Contract '{contract.path}' budget max_files_touched=" f"{max_files} is smaller than the work order's " f"implementation_estimate of {len(expected_files)} expected files; " f"split the work order instead of under-budgeting it", work_order_id=wo_id, artifact_path=contract.path)

        # Deliverable path/type
        deliverable = _extract_deliverable(data)
        deliv_path: str | None = None
        if not isinstance(deliverable, dict) or not deliverable.get("type"):
            _issue(issues, "DELIVERABLE_INCOMPLETE", "coverage", f"Work order '{wo_id}' must declare a deliverable type", work_order_id=wo_id, artifact_path=rel)
        else:
            deliv_type = str(deliverable.get("type", "")).lower()
            raw_path = deliverable.get("path")
            deliv_path = str(raw_path).replace("\\", "/").strip().lstrip("/") if raw_path else None
            if deliv_type in ("code", "config", "module") and not deliv_path:
                _issue(issues, "DELIVERABLE_PATH_MISSING", "coverage", f"Work order '{wo_id}' declares a '{deliv_type}' deliverable without a path", work_order_id=wo_id, artifact_path=rel)

        # QA work orders must deliver an executable test suite, not a sign-off
        # document: D024 demands a companion test file for every code deliverable.
        if primary_agent == "gemma":
            is_review_order = (
                str(data.get("type", "")).upper() == "VALIDATION"
                and deliv_path
                and (".sync/reviews/" in deliv_path or ".sync/inbox/" in deliv_path or deliv_type == "doc")
            )
            qa_ok = (
                is_review_order or (
                    isinstance(deliverable, dict)
                    and str(deliverable.get("type", "")).lower() == "code"
                    and bool(deliv_path)
                    and _is_test_artifact(deliv_path)
                )
            )
            if not qa_ok:
                _issue(
                    issues,
                    "QA_DELIVERABLE_NOT_EXECUTABLE",
                    "coverage",
                    f"QA work order '{wo_id}' must declare a code deliverable under tests/ " f"(the test suite its worker will author and execute), got " f"type '{deliverable.get('type') if isinstance(deliverable, dict) else '?'}' " f"path '{deliv_path or 'none'}'",
                    why="D024 requires an executed companion test suite before GitOps.",
                    actual_state=f"deliverable type '{deliverable.get('type') if isinstance(deliverable, dict) else '?'}' path '{deliv_path or 'none'}'",
                    expected_state="a code deliverable whose path is a test artifact under tests/",
                    required_action=(
                        "Change the deliverable to the test suite this QA worker will "
                        "author and execute (e.g. tests/test_<stem>.py)."
                    ),
                    canonical_rule="test.companion_coverage",
                    work_order_id=wo_id,
                    artifact_path=rel,
                )
            # The QA verdict channel must be authorized: gemma delivers its
            # verdict to the Architect's inbox, and the dispatch prompt
            # instructs exactly that write.  The contract compiler injects
            # this authorization automatically; a residual failure here means
            # the contract could not be normalized.
            if contract is not None and not _scope_allows(contract.data, QA_VERDICT_PROBE_PATH):
                _issue(
                    issues,
                    "QA_VERDICT_CHANNEL_MISSING",
                    "scope",
                    f"Contract '{contract.path}' does not authorize the QA verdict channel " f"'.sync/inbox/claude/**' — the QA worker is instructed to deliver its " f"verdict there and the write would be blocked",
                    why="QA must publish its verdict to the architect channel.",
                    actual_state=f"contract '{contract.path}' does not grant {QA_VERDICT_CHANNEL}",
                    expected_state="contract scope.allow includes the canonical QA verdict destination",
                    required_action=policy_repair_action("qa.verdict_channel"),
                    canonical_rule="qa.verdict_channel",
                    work_order_id=wo_id,
                    artifact_path=contract.path,
                    affected_artifacts=(contract.path,),
                )

        # Contract scope must authorize the deliverable path
        if contract is not None and deliv_path:
            if not _scope_allows(contract.data, deliv_path):
                _issue(issues, "DELIVERABLE_OUTSIDE_SCOPE", "scope", f"Contract '{contract.path}' scope does not authorize deliverable path " f"'{deliv_path}'", work_order_id=wo_id, artifact_path=contract.path)

        # Acceptance criteria: enforce non-empty criteria whenever explicitly
        # declared or when strict acceptance checking is enabled.
        raw_ac = data.get("acceptance_criteria")
        non_empty_ac = (
            [str(item).strip() for item in raw_ac if str(item or "").strip()]
            if isinstance(raw_ac, list)
            else ([raw_ac.strip()] if isinstance(raw_ac, str) and raw_ac.strip() else [])
        )
        if ("acceptance_criteria" in data or require_acceptance_criteria) and not non_empty_ac:
            _issue(
                issues,
                "ACCEPTANCE_CRITERIA_MISSING",
                "coverage",
                f"Work order '{wo_id}' declares empty or invalid acceptance_criteria; machine-checkable criteria are required",
                why="Every work order must declare concrete acceptance criteria so QA and repair stay bounded.",
                actual_state=f"acceptance_criteria={raw_ac!r}",
                expected_state="non-empty list of concrete acceptance_criteria statements",
                work_order_id=wo_id,
                artifact_path=rel,
            )
        elif not non_empty_ac:
            warnings.append(
                f"Work order '{wo_id}' declares no acceptance_criteria; QA verifies "
                "against machine-checkable statements — author them during the next "
                "amend or authoring pass"
            )

        # Dependencies exist (DAG validation)
        is_current_gitops = AuthoringGate.is_gitops_work_order(data)
        deps = data.get("dependencies")
        if isinstance(deps, list):
            for dep in deps:
                dep_str = str(dep).strip()
                if not dep_str:
                    continue
                if dep_str == wo_id:
                    _issue(
                        issues,
                        "SELF_DEPENDENCY",
                        "dependency",
                        f"Work order '{wo_id}' cannot depend on itself",
                        why="A work order depending on itself causes an immediate cycle deadlock.",
                        actual_state=f"work order '{wo_id}' lists itself in dependencies",
                        expected_state="dependencies must reference distinct prerequisite work orders",
                        required_action=policy_repair_action("dependency.dag"),
                        canonical_rule="dependency.dag",
                        work_order_id=wo_id,
                        artifact_path=rel,
                        affected_artifacts=(rel,),
                    )
                    continue

                if not is_current_gitops:
                    target_wo_data = None
                    if dep_str in wo_files:
                        target_wo_data = wo_files[dep_str][1]
                    elif dep_str in completed_wo_files:
                        target_wo_data = completed_wo_files[dep_str][1]

                    if target_wo_data is not None and AuthoringGate.is_gitops_work_order(target_wo_data):
                        _issue(
                            issues,
                            "INVERTED_GITOPS_DEPENDENCY",
                            "dependency",
                            f"Worker work order '{wo_id}' cannot depend on GitOps release work order '{dep_str}' (GitOps executes after workers; inverted dependencies cause mutual deadlock)",
                            why="Workers must complete before GitOps. A worker depending on GitOps creates an inverted dependency deadlock.",
                            actual_state=f"worker work order '{wo_id}' lists GitOps work order '{dep_str}' in dependencies",
                            expected_state="worker dependencies only reference prerequisite feature or backend work orders, never GitOps",
                            required_action=policy_repair_action("dependency.dag"),
                            canonical_rule="dependency.dag",
                            work_order_id=wo_id,
                            artifact_path=rel,
                            affected_artifacts=(rel,),
                        )

                if dep_str in wo_files or dep_str in completed_wo_files or dep_str in skip_ids or dep_str in superseded_set:
                    continue
                _issue(
                    issues,
                    "DEPENDENCY_MISSING",
                    "dependency",
                    f"Work order '{wo_id}' depends on '{dep_str}' which is not an authored active or completed work order",
                    why="Dispatched tasks cannot proceed when referencing non-existent prerequisite work orders.",
                    actual_state=f"prerequisite work order '{dep_str}' does not exist",
                    expected_state="all declared dependencies must exist in active or completed work orders",
                    required_action=f"Author prerequisite '{dep_str}' or remove it from dependencies in {rel}.",
                    canonical_rule="dependency.dag",
                    work_order_id=wo_id,
                    artifact_path=rel,
                    affected_artifacts=(rel,),
                )
        elif deps not in (None, []):
            _issue(issues, "DEPENDENCIES_MALFORMED", "dependency", f"Work order '{wo_id}' dependencies must be a list", work_order_id=wo_id, artifact_path=rel)

    # ── 5b. Companion-test coverage planning (D024 shift-left) ──────
    # Every code deliverable must be covered by a test artifact planned
    # somewhere in the authored set — via an explicit `test_plan` mapping
    # (per-file or consolidated), in its own footprint, a QA work order, or
    # its task text — otherwise the run deterministically dead-ends at the
    # GitOps D024 gate.
    declared_source_map: dict[str, list[str]] = {}
    declared_tests: list[str] = []
    for _wo_id, (rel, data) in sorted(wo_files.items()):
        entries, test_plan_error = _declared_test_plan_entries(data)
        if test_plan_error:
            _issue(
                issues,
                "TEST_PLAN_INVALID",
                "coverage",
                f"Work order '{_wo_id}' declares an invalid test_plan: {test_plan_error}",
                why="Declared test coverage must be machine-checkable.",
                actual_state=test_plan_error,
                expected_state="each test_plan entry maps source deliverable(s) to test artifact paths",
                required_action=(
                    "Fix the test_plan mapping: every entry needs 'tests' (list of "
                    "test artifact paths under tests/) and 'source' or 'sources'."
                ),
                canonical_rule="test.companion_coverage",
                work_order_id=_wo_id,
                artifact_path=rel,
                affected_artifacts=(rel,),
            )
            continue
        for entry in entries:
            for test_path in entry["tests"]:
                if test_path not in declared_tests:
                    declared_tests.append(test_path)
            for source_path in entry["sources"]:
                bucket = declared_source_map.setdefault(source_path, [])
                bucket.extend(t for t in entry["tests"] if t not in bucket)

    planned_tests: list[str] = list(declared_tests)
    for _wo_id, (_rel, data) in wo_files.items():
        for planned in _planned_test_paths(data):
            if planned not in planned_tests:
                planned_tests.append(planned)
    for _wo_id, (_rel, data) in completed_wo_files.items():
        for planned in _planned_test_paths(data):
            if planned not in planned_tests:
                planned_tests.append(planned)
    for _wo_id, (_rel, data) in wo_files.items():
        deliverable = _extract_deliverable(data)
        deliv_path_str = ""
        deliv_type_str = ""
        if isinstance(deliverable, dict):
            deliv_path_str = str(deliverable.get("path") or "").replace("\\", "/").strip().lstrip("/")
            deliv_type_str = str(deliverable.get("type") or "").lower()
        if not deliv_path_str or not _is_code_deliverable(deliv_type_str, deliv_path_str):
            continue
        if _is_test_artifact(deliv_path_str):
            continue  # the WO delivers a test itself
        if declared_source_map.get(deliv_path_str):
            continue  # explicitly declared coverage (per-file or consolidated)
        stem = Path(deliv_path_str).stem.lower()
        if stem in ("app", "main", "index", "__init__") or bool(planned_tests):
            covered = bool(planned_tests)
        else:
            covered = any(_covers_stem(t, stem) for t in planned_tests)
        if not covered:
            _issue(
                issues,
                "TEST_COVERAGE_UNPLANNED",
                "coverage",
                f"No test artifact is planned for code deliverable '{deliv_path_str}'; " f"plan a companion test (e.g. tests/test_{stem}.py) in this work order's " f"tasks or a dedicated QA work order — D024 blocks GitOps without one",
                why="D024 blocks GitOps progression without an executed companion test.",
                actual_state=f"no test_plan entry or planned test artifact covers '{deliv_path_str}'",
                expected_state=(
                    f"a test_plan mapping '{deliv_path_str}' to test artifact(s), "
                    f"or a companion test following tests/test_{stem}.py"
                ),
                required_action=policy_repair_action("test.companion_coverage"),
                canonical_rule="test.companion_coverage",
                work_order_id=_wo_id,
                artifact_path=_rel,
                affected_artifacts=(_rel,),
            )

    # ── 6. Dependency graph acyclicity ──────────────────────────────
    cycle = _find_dependency_cycle(wo_files, skip_ids)
    if cycle:
        cycle_str = " -> ".join(cycle)
        _issue(
            issues,
            "DEPENDENCY_CYCLE",
            "dependency",
            f"Work order dependency graph contains a cycle: {cycle_str}",
            why="Cycles in the dependency graph cause execution deadlocks where no task can ever become eligible.",
            actual_state=f"dependency cycle detected: {cycle_str}",
            expected_state="dependency graph must be a strict directed acyclic graph (DAG)",
            required_action=policy_repair_action("dependency.dag"),
            canonical_rule="dependency.dag",
            artifact_path=", ".join(cycle),
            affected_artifacts=tuple(cycle),
        )

    # ── 7. Overlapping file ownership between parallel work orders ─────
    deps_map: dict[str, set[str]] = {
        wo_id: {str(d).strip() for d in (data.get("dependencies") or []) if str(d).strip() in wo_files}
        if isinstance(data.get("dependencies"), list) else set()
        for wo_id, (_rel, data) in wo_files.items()
    }

    def _is_descendant(target: str, source: str) -> bool:
        visited = set()
        queue = list(deps_map.get(source, set()))
        while queue:
            curr = queue.pop(0)
            if curr == target:
                return True
            if curr not in visited:
                visited.add(curr)
                queue.extend(deps_map.get(curr, set()))
        return False

    paths_by_wo: dict[str, list[tuple[str, str]]] = {}
    for wo_id, (rel, data) in sorted(wo_files.items()):
        contract = contracts.get(wo_id)
        for pat in _wo_writable_scope_patterns(data, contract.data if contract else None):
            paths_by_wo.setdefault(wo_id, []).append((pat, rel))

    order_ids = sorted(paths_by_wo)
    for i, wo_a in enumerate(order_ids):
        for wo_b in order_ids[i + 1:]:
            if _is_descendant(wo_b, wo_a) or _is_descendant(wo_a, wo_b):
                continue
            for path_a, rel_a in paths_by_wo[wo_a]:
                for path_b, rel_b in paths_by_wo[wo_b]:
                    if _writable_patterns_overlap(path_a, path_b):
                        _issue(
                            issues,
                            "OVERLAPPING_FILE_OWNERSHIP",
                            "coverage",
                            f"Overlapping file ownership: parallel work orders '{wo_a}' and '{wo_b}' "
                            f"claim overlapping deliverables '{path_a}' and '{path_b}' without dependency ordering",
                            why="Parallel work orders claiming overlapping paths cause write contention and overwrites.",
                            actual_state=f"work orders '{wo_a}' own '{path_a}' and '{wo_b}' owns '{path_b}' in parallel",
                            expected_state="disjoint file ownership between parallel work orders or sequential dependency ordering",
                            required_action=f"Add a dependency between '{wo_a}' and '{wo_b}', or assign distinct deliverable paths",
                            canonical_rule="work_order.ownership",
                            affected_artifacts=(rel_a, rel_b),
                            work_order_id=wo_a,
                            artifact_path=rel_a,
                        )

    return AuthoringReadinessResult(
        ready=not issues,
        plan_id=plan_id,
        artifact_paths=tuple(sorted(set(artifact_paths))),
        issues=tuple(issues),
        warnings=tuple(warnings),
    )


def _load_yaml(path: Path, issues: list[ReadinessIssue], rel: str) -> dict[str, Any] | None:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        _issue(issues, "YAML_PARSE_ERROR", "yaml", f"Artifact '{rel}' failed YAML parsing: {exc}", artifact_path=rel)
        return None
    except Exception as exc:  # unreadable file
        _issue(issues, "ARTIFACT_UNREADABLE", "yaml", f"Artifact '{rel}' could not be read: {exc}", artifact_path=rel)
        return None
    if not isinstance(data, dict):
        _issue(issues, "YAML_STRUCTURE_INVALID", "yaml", f"Artifact '{rel}' root must be a mapping, got {type(data).__name__}", artifact_path=rel)
        return None
    return data


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except Exception:
        return None


def _issue_code_from_gate_error(error: str, fallback: str) -> str:
    lowered = error.lower()
    if "does not match pattern" in lowered and "id" in lowered:
        return "WORK_ORDER_ID_INVALID"
    if "schema error" in lowered:
        return "SCHEMA_VIOLATION"
    if "overwrite conflict" in lowered:
        return "OVERWRITE_CONFLICT"
    if "deliverable" in lowered:
        return "DELIVERABLE_INVALID"
    if "scope" in lowered and "allow" in lowered:
        return "SCOPE_RULES_INVALID"
    if "budget" in lowered:
        return "BUDGET_INVALID"
    return fallback


def _find_dependency_cycle(
    wo_files: dict[str, tuple[str, dict[str, Any]]], skip_ids: set[str]
) -> list[str] | None:
    """Return one cycle path when the dependency graph is cyclic."""
    graph = {
        wo_id: [d for d in map(str.strip, map(str, data.get("dependencies") or [])) if d in wo_files]
        if isinstance(data.get("dependencies"), list) else []
        for wo_id, (_rel, data) in wo_files.items()
    }
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as exc:
        return list(exc.args[1])
    return None


__all__ = [
    "AuthoringReadinessResult",
    "PERMITTED_WORKER_ROLES",
    "ReadinessIssue",
    "load_expected_milestones",
    "milestone_matches",
    "validate_authoring_readiness",
]
