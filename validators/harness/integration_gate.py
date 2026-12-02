"""Integration Review Gate: Deterministic evidence-based validation before release progression.

Ensures integration approval depends on deterministic, inspectable evidence:
1. All declared deliverables pass content verification and content hashes match current disk state (no stale evidence).
2. Mandatory test executions are recorded and exit codes are 0 (no failed tests allowed, no fabrication).
3. Mandatory build steps are recorded when project defines build configuration (no build failures).
4. Cross-artifact route / API contracts are consistent between frontend and backend.
5. Inapplicable checks are explicitly recorded as skipped with rationale rather than falsely marked as passed.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shlex
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from validators.harness.deliverable_verifier import verify_work_order_deliverables
from validators.kernel.work_order_ops import unresolved_operations


def content_hash_16(path: Path) -> str | None:
    """Deliverable-verifier compatible freshness hash (raw bytes, 16 hex chars)."""
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:16]
    except OSError:
        return None


# In-memory route and source file analysis cache: (path_str, mtime_ns, size_bytes) -> dict
_ROUTE_ANALYSIS_CACHE: dict[tuple[str, int, int], dict[str, Any]] = {}


def _get_cached_route_analysis(path: Path) -> dict[str, Any] | None:
    """Retrieve cached route/endpoint analysis if file on disk has not changed."""
    try:
        st = path.stat()
        return _ROUTE_ANALYSIS_CACHE.get((str(path), st.st_mtime_ns, st.st_size))
    except OSError:
        return None


def _set_cached_route_analysis(path: Path, data: dict[str, Any]) -> None:
    """Store route/endpoint analysis in in-memory cache keyed by path and mtime."""
    try:
        st = path.stat()
        _ROUTE_ANALYSIS_CACHE[(str(path), st.st_mtime_ns, st.st_size)] = data
    except OSError:
        pass


def _extract_python_routes_ast(text: str, rel_f: str) -> list[dict[str, Any]]:
    """Extract FastAPI, Flask, Starlette routes via AST, resolving APIRouter and Blueprint prefixes."""
    routes: list[dict[str, Any]] = []
    try:
        tree = ast.parse(text)
    except Exception:
        return []

    # Map variable names to prefixes: router = APIRouter(prefix="/auth")
    router_prefixes: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            target_names = [t.id for t in node.targets if isinstance(t, ast.Name)]
            if isinstance(node.value, ast.Call):
                func_name = ""
                if isinstance(node.value.func, ast.Name):
                    func_name = node.value.func.id
                elif isinstance(node.value.func, ast.Attribute):
                    func_name = node.value.func.attr
                if func_name in ("APIRouter", "Blueprint"):
                    prefix = ""
                    for kw in node.value.keywords:
                        if kw.arg in ("prefix", "url_prefix") and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                            prefix = kw.value.value
                    if prefix:
                        for name in target_names:
                            router_prefixes[name] = prefix

    # Find functions decorated with route definitions
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                if not isinstance(dec, ast.Call) or not isinstance(dec.func, ast.Attribute):
                    continue
                caller_obj = dec.func.value
                caller_name = caller_obj.id if isinstance(caller_obj, ast.Name) else ""
                method_attr = dec.func.attr.lower()

                path_val = None
                if dec.args and isinstance(dec.args[0], ast.Constant) and isinstance(dec.args[0].value, str):
                    path_val = dec.args[0].value
                if not path_val:
                    for kw in dec.keywords:
                        if kw.arg in ("path", "rule") and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                            path_val = kw.value.value

                if not path_val or not isinstance(path_val, str) or not path_val.startswith("/"):
                    continue

                prefix = router_prefixes.get(caller_name, "")
                if prefix:
                    p_clean = prefix.rstrip("/")
                    r_clean = path_val.lstrip("/")
                    full_path = f"{p_clean}/{r_clean}" if p_clean else f"/{r_clean}"
                    if not full_path.startswith("/"):
                        full_path = "/" + full_path
                else:
                    full_path = path_val

                methods: set[str] = set()
                if method_attr in ("get", "post", "put", "delete", "patch", "options", "head"):
                    methods.add(method_attr.upper())
                elif method_attr == "route":
                    for kw in dec.keywords:
                        if kw.arg == "methods" and isinstance(kw.value, (ast.List, ast.Tuple, ast.Set)):
                            for elt in kw.value.elts:
                                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                                    methods.add(elt.value.upper())
                    if not methods:
                        methods.add("GET")
                else:
                    continue

                norm_p = str(full_path).strip().split("?")[0].split("#")[0].rstrip("/")
                if not norm_p.startswith("/"):
                    norm_p = "/" + norm_p
                routes.append({
                    "path": norm_p,
                    "methods": methods,
                    "file": rel_f,
                    "raw_route": full_path,
                })

    return routes


def _detect_reverse_proxies_and_orchestration(workspace: Path) -> list[str]:
    """Detect reverse proxy configs, bundler dev server proxies, and container topologies."""
    detected: list[str] = []

    # 1. Bundler dev server proxies
    bundler_files = [
        "vite.config.js", "vite.config.ts", "vite.config.mjs", "vite.config.cjs",
        "webpack.config.js", "webpack.config.ts", "vue.config.js",
        "setupProxy.js", "setupProxy.ts", "next.config.js", "next.config.mjs", "nuxt.config.ts",
    ]
    for b_name in bundler_files:
        b_path = workspace / b_name
        if b_path.is_file():
            try:
                b_text = b_path.read_text(encoding="utf-8", errors="replace")
                if any(k in b_text for k in ("proxy", "devServer", "rewrites")):
                    detected.append(f"{b_name} (bundler proxy)")
            except Exception:
                pass

    # 2. Reverse proxies (Nginx, Caddy, HAProxy)
    proxy_names = ["nginx.conf", "Caddyfile", "haproxy.cfg"]
    for p_name in proxy_names:
        p_path = workspace / p_name
        if p_path.is_file():
            try:
                p_text = p_path.read_text(encoding="utf-8", errors="replace")
                if any(k in p_text for k in ("proxy_pass", "reverse_proxy", "backend", "location")):
                    detected.append(f"{p_name} (reverse proxy)")
            except Exception:
                pass

    for conf_dir in (workspace / "nginx", workspace / "conf.d"):
        if conf_dir.is_dir():
            for conf_f in conf_dir.glob("*.conf"):
                try:
                    c_text = conf_f.read_text(encoding="utf-8", errors="replace")
                    if "proxy_pass" in c_text or "location" in c_text:
                        rel = conf_f.relative_to(workspace).as_posix()
                        detected.append(f"{rel} (reverse proxy)")
                        break
                except Exception:
                    pass

    # 3. Multi-container Compose & process managers
    compose_names = ["docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml", "Procfile"]
    for c_name in compose_names:
        c_path = workspace / c_name
        if c_path.is_file():
            try:
                c_text = c_path.read_text(encoding="utf-8", errors="replace")
                if c_name == "Procfile":
                    if any(proc in c_text for proc in ("web:", "api:", "server:")):
                        detected.append(f"{c_name} (process manager)")
                else:
                    c_data = yaml.safe_load(c_text)
                    if isinstance(c_data, dict) and isinstance(c_data.get("services"), dict) and len(c_data["services"]) >= 1:
                        detected.append(f"{c_name} (container topology)")
            except Exception:
                pass

    return detected


def detect_build_requirement(workspace: Path) -> dict[str, Any] | None:
    """The build the workspace declares, or ``None`` when it declares none.

    Work-order contracts do not carry a build command: a project declares a
    required build through its build manifest (``package.json`` ``scripts.build``
    or a ``Makefile`` ``build`` target). The release gate and runtime
    revalidation both read the declaration from here, so revalidation cannot
    assume "no build is needed" for a project whose release requires one.
    """
    workspace = Path(workspace)
    pkg_json = workspace / "package.json"
    if pkg_json.is_file():
        try:
            pkg_data = json.loads(pkg_json.read_text(encoding="utf-8"))
        except Exception:
            pkg_data = None
        if isinstance(pkg_data, dict):
            scripts = pkg_data.get("scripts")
            if isinstance(scripts, dict) and "build" in scripts:
                return {
                    "manifest": "package.json",
                    "path": str(pkg_json),
                    "command": ["npm", "run", "build"],
                    "script": scripts.get("build") if isinstance(scripts.get("build"), str) else None,
                }

    makefile = workspace / "Makefile"
    if makefile.is_file():
        try:
            content = makefile.read_text(encoding="utf-8")
        except Exception:
            content = ""
        if re.search(r"(?m)^build\s*:", content):
            return {
                "manifest": "Makefile",
                "path": str(makefile),
                "command": ["make", "build"],
                "script": None,
            }
    return None


@dataclass(frozen=True)
class IntegrationCheck:
    """Result of a single deterministic integration check."""

    name: str
    passed: bool
    status: str  # "passed", "failed", "skipped"
    message: str
    reason: str | None = None
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "passed": self.passed,
            "status": self.status,
            "message": self.message,
            "reason": self.reason,
            "evidence": self.evidence,
        }


@dataclass(frozen=True)
class IntegrationGateDecision:
    """Overall outcome of the deterministic integration gate."""

    passed: bool
    issues: tuple[str, ...] = ()
    blocker_details: tuple[dict[str, str], ...] = ()
    checks: tuple[IntegrationCheck, ...] = ()
    evidence: dict[str, Any] = field(default_factory=dict)
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "issues": list(self.issues),
            "blocker_details": list(self.blocker_details),
            "checks": [c.to_dict() for c in self.checks],
            "evidence": self.evidence,
            "timestamp": self.timestamp,
        }


class IntegrationGate:
    """Deterministic integration review gate evaluating empirical telemetry and artifacts."""

    def __init__(self, workspace: Path):
        self.workspace = Path(workspace)

    def evaluate(
        self,
        state: Any = None,
        integration_op: dict[str, Any] | None = None,
        extra_telemetry: list[dict[str, Any]] | None = None,
    ) -> IntegrationGateDecision:
        """Run all deterministic integration checks.

        Returns an IntegrationGateDecision indicating whether the project satisfies
        all mandatory evidence requirements for release readiness.
        """
        checks: list[IntegrationCheck] = []
        issues: list[str] = []
        blocker_details: list[dict[str, str]] = []
        evidence_dict: dict[str, Any] = {
            "workspace": str(self.workspace),
            "evaluated_at": datetime.now(timezone.utc).isoformat(),
        }

        # 1. Artifact Verification & Freshness
        art_check, art_issues, art_blockers, art_evidence = self._check_artifacts_and_freshness(
            state, integration_op, extra_telemetry
        )
        checks.append(art_check)
        issues.extend(art_issues)
        blocker_details.extend(art_blockers)
        evidence_dict["artifacts"] = art_evidence

        # 2. Test Execution & Result Integrity
        test_check, test_issues, test_blockers, test_evidence = self._check_test_execution_integrity(
            state, integration_op, extra_telemetry
        )
        checks.append(test_check)
        issues.extend(test_issues)
        blocker_details.extend(test_blockers)
        evidence_dict["tests"] = test_evidence

        # 3. Build Execution Integrity
        build_check, build_issues, build_blockers, build_evidence = self._check_build_execution_integrity(
            state, integration_op, extra_telemetry
        )
        checks.append(build_check)
        issues.extend(build_issues)
        blocker_details.extend(build_blockers)
        evidence_dict["build"] = build_evidence

        # 4. Cross-Artifact Route / API Contract Consistency
        route_check, route_issues, route_blockers, route_evidence = self._check_route_api_consistency()
        checks.append(route_check)
        issues.extend(route_issues)
        blocker_details.extend(route_blockers)
        evidence_dict["routes"] = route_evidence

        # 4b. Full-Stack Unified Entrypoint Integrity
        entrypoint_check, entrypoint_issues, entrypoint_blockers, entrypoint_evidence = (
            self._check_fullstack_entrypoint_integrity(route_evidence)
        )
        checks.append(entrypoint_check)
        issues.extend(entrypoint_issues)
        blocker_details.extend(entrypoint_blockers)
        evidence_dict["entrypoint"] = entrypoint_evidence

        # 4c. Strict Full-Stack Runtime Gates (manifest/deps, HTML/JS imports, HTTP boot probe)
        from validators.harness.strict_runtime_gate import evaluate_strict_runtime_checks

        strict_res = evaluate_strict_runtime_checks(self.workspace, state=state)
        strict_mode = strict_res["mode"]
        shadow_findings: list[dict[str, Any]] = list(strict_res["findings"])
        for sc in strict_res["results"]:
            if not sc.passed and strict_mode == "enforce":
                issues.extend(sc.findings)
                for msg in sc.findings:
                    blocker_details.append({
                        "finding": msg,
                        "remediation": "Resolve manifest dependencies, missing imports/assets, and server boot errors before integration approval",
                        "path": str((sc.evidence or {}).get("entrypoint") or "package.json"),
                    })
                checks.append(IntegrationCheck(
                    name=sc.name,
                    passed=False,
                    status="failed",
                    message=sc.message,
                    evidence=dict(sc.evidence),
                ))
            else:
                checks.append(IntegrationCheck(
                    name=sc.name,
                    passed=True,
                    status="shadow_failed" if not sc.passed else sc.status,
                    message=sc.message if sc.passed else f"[SHADOW] {sc.message}",
                    evidence=dict(sc.evidence),
                ))

        # 5. Anti-Fabrication Rule: LLM claim vs Deterministic reality
        op_res = (integration_op or {}).get("result") or {}
        llm_claimed_completed = str(op_res.get("status", "")).lower() == "completed"
        deterministic_failed = any(not c.passed and c.status == "failed" for c in checks)

        if llm_claimed_completed and deterministic_failed:
            fab_msg = "Fabricated LLM review claim: review reported completed status, but mandatory deterministic checks failed"
            issues.append(fab_msg)
            blocker_details.append({
                "finding": fab_msg,
                "remediation": "Resolve all deterministic build, test, and route failures before approval",
                "path": "PLAN.md",
            })
            checks.append(IntegrationCheck(
                name="anti_fabrication",
                passed=False,
                status="failed",
                message=fab_msg,
                reason="LLM claimed completed despite deterministic gate failures",
            ))
        else:
            checks.append(IntegrationCheck(
                name="anti_fabrication",
                passed=True,
                status="passed",
                message="Review claims conform to deterministic evidence",
            ))

        overall_passed = not any(not c.passed and c.status == "failed" for c in checks)
        evidence_dict["passed"] = overall_passed
        evidence_dict["issues_count"] = len(issues)
        evidence_dict["skipped_checks"] = [c.to_dict() for c in checks if c.status == "skipped"]
        evidence_dict["strict_gates_mode"] = strict_mode
        if "test_execution_missing_returncode" in (evidence_dict.get("tests") or {}):
            for mr in evidence_dict["tests"]["test_execution_missing_returncode"]:
                shadow_findings.append({
                    "check": "test_execution_missing_returncode",
                    "mode": strict_mode,
                    "message": f"Recorded test command '{mr}' lacked an explicit returncode/status",
                    "evidence": {"command": mr},
                })
        evidence_dict["strict_shadow_findings"] = shadow_findings

        return IntegrationGateDecision(
            passed=overall_passed,
            issues=tuple(issues),
            blocker_details=tuple(blocker_details),
            checks=tuple(checks),
            evidence=evidence_dict,
        )

    # ── Sub-checks ────────────────────────────────────────────────────────────

    def _check_artifacts_and_freshness(
        self,
        state: Any,
        integration_op: dict[str, Any] | None,
        extra_telemetry: list[dict[str, Any]] | None,
    ) -> tuple[IntegrationCheck, list[str], list[dict[str, str]], dict[str, Any]]:
        """Verify all declared deliverables exist, pass content verification, and hashes match."""
        issues: list[str] = []
        blockers: list[dict[str, str]] = []
        deliverables_evidence: list[dict[str, Any]] = []

        # Discover all work orders in COMPLETED or ACTIVE, avoiding duplicates
        wo_map: dict[str, Path] = {}
        for sub in ("COMPLETED", "ACTIVE"):
            d = self.workspace / ".sync" / "work-orders" / sub
            if d.is_dir():
                for p in sorted(d.glob("*.yaml")):
                    wo_map.setdefault(p.stem, p)

        wo_files = list(wo_map.values())

        if not wo_files:
            return (
                IntegrationCheck(
                    name="artifacts_verification",
                    passed=True,
                    status="skipped",
                    message="No work orders found in workspace",
                    reason="Empty workspace",
                ),
                [],
                [],
                {"deliverables": []},
            )

        excluded_ids = {"WO-000"}
        if state:
            for attr in ("planning_wo_id", "integration_wo_id", "gitops_wo_id"):
                v = getattr(state, attr, None)
                if v:
                    excluded_ids.add(v)
            for s_id in getattr(state, "superseded_wo_ids", []):
                excluded_ids.add(s_id)

        # Collect baseline evidence hashes from telemetry
        recorded_hashes: dict[str, str] = {}
        telemetry_pool: list[dict[str, Any]] = []
        if integration_op and isinstance(integration_op.get("result"), dict):
            telemetry_pool.append(integration_op["result"])
        if extra_telemetry:
            telemetry_pool.extend(extra_telemetry)

        for tel in telemetry_pool:
            v_ev = tel.get("verification_evidence") or {}
            for res in v_ev.get("results") or []:
                rel_p = res.get("relative_path")
                c_hash = res.get("content_hash")
                if rel_p and c_hash:
                    recorded_hashes[rel_p.replace("\\", "/")] = c_hash
            # Also inspect recorded deliverable_hashes if explicitly provided
            deliv_hashes = tel.get("deliverable_hashes") or {}
            for rel_p, c_hash in deliv_hashes.items():
                if rel_p and c_hash:
                    recorded_hashes[str(rel_p).replace("\\", "/")] = str(c_hash)

        all_verified = True
        checked_count = 0

        for wo_file in wo_files:
            try:
                wo_data = yaml.safe_load(wo_file.read_text(encoding="utf-8")) or {}
            except Exception:
                continue

            wo_id = wo_data.get("id", wo_file.stem)
            if wo_id in excluded_ids:
                continue

            wo_status = str(wo_data.get("status") or "").upper()
            if wo_status in ("CANCELLED", "SUPERSEDED"):
                continue
            # Active, pending, or uncompleted work orders have not finalized their deliverables yet
            if wo_status in ("ACTIVE", "READY", "PENDING", "BLOCKED", "FAILED"):
                continue

            # An amendment or reopen invalidated this work order's evidence;
            # it cannot be release-ready until re-verification clears the mark.
            stale = wo_data.get("evidence_stale")
            if isinstance(stale, dict) and stale:
                all_verified = False
                sources = [
                    source for source in (stale.get("sources") or [])
                    if isinstance(source, dict)
                ]
                upstreams = sorted({
                    f"{source.get('upstream_work_order')} r{source.get('upstream_revision')}"
                    for source in sources
                    if source.get("upstream_work_order")
                })
                stale_evidence_msg = (
                    f"Stale evidence for {wo_id}: revision {stale.get('revision')} was "
                    f"invalidated ({stale.get('reason')})"
                    + (f" by upstream {', '.join(upstreams)}" if upstreams else "")
                    + "; re-verification is required before this work can be "
                    "considered release-ready"
                )
                issues.append(stale_evidence_msg)
                if stale.get("requires_rework"):
                    remediation = (
                        f"Reopen {wo_id} through the lifecycle and complete the required "
                        "rework; re-verification alone does not satisfy this invalidation"
                    )
                else:
                    remediation = (
                        f"Re-run the required verification for {wo_id} against the current "
                        "upstream revision, then clear the marker with revalidate_work_order"
                    )
                blockers.append({
                    "finding": stale_evidence_msg,
                    "remediation": remediation,
                    "path": str((wo_data.get("deliverable") or {}).get("path") or ""),
                })
                continue

            # Skip pure sign-off doc deliverables without declared files
            deliv = wo_data.get("deliverable") or {}
            delivs = wo_data.get("deliverables") or []
            if not deliv.get("path") and not any(d.get("path") for d in delivs if isinstance(d, dict)):
                continue

            # Skip internal governance / metadata files in .sync or schemas
            deliv_p = str(deliv.get("path") or "").replace("\\", "/").strip().lstrip("/")
            if deliv_p.startswith(".sync/") or deliv_p.startswith("schemas/") or deliv_p.startswith(".git/"):
                continue

            # Skip release packaging manifests governed by GitOps in the release phase
            assigned = [str(a).lower() for a in (wo_data.get("assigned_agents") or [])]
            is_gitops_role = any(r in assigned for r in ("gitops", "local-llm"))
            is_packaging_doc = deliv_p in ("version.md", "version", "changelog.md") or deliv_p.endswith(("/version.md", "/changelog.md"))
            if is_gitops_role or is_packaging_doc:
                # If file doesn't exist yet, it will be finalized during GITOPS phase; do not fail pre-release integration gate
                target_file = self.workspace / deliv_p
                if not target_file.is_file():
                    continue

            passed, errs, ev = verify_work_order_deliverables(self.workspace, wo_data)
            checked_count += 1

            if not passed:
                all_verified = False
                for err in errs:
                    issues.append(f"{wo_id}: {err}")
                    blockers.append({
                        "finding": f"Deliverable verification failed: {err}",
                        "remediation": "Re-author deliverable to satisfy existence and content verification",
                        "path": str(deliv.get("path") or ""),
                    })

            # A revalidation binds the exact artifacts it verified. If one of
            # them changes afterwards the revalidated evidence is stale again.
            history = wo_data.get("revalidation_history")
            if isinstance(history, list) and history:
                latest = history[-1] if isinstance(history[-1], dict) else {}
                for rel_p, c_hash in (latest.get("artifact_hashes") or {}).items():
                    if rel_p and c_hash:
                        recorded_hashes[str(rel_p).replace("\\", "/")] = str(c_hash)

            # Check freshness against recorded hashes
            for item in ev.get("results") or []:
                rel_path = item.get("relative_path")
                curr_hash = item.get("content_hash")
                deliverables_evidence.append({
                    "work_order_id": wo_id,
                    "path": rel_path,
                    "passed": item.get("passed", False),
                    "content_hash": curr_hash,
                })
                norm_p = str(rel_path).replace("\\", "/")
                if norm_p in recorded_hashes and curr_hash:
                    rec_hash = str(recorded_hashes[norm_p])
                    hashes_match = (
                        rec_hash == curr_hash
                        or (len(curr_hash) == 16 and rec_hash.startswith(curr_hash))
                        or (len(rec_hash) == 16 and curr_hash.startswith(rec_hash))
                    )
                    if not hashes_match:
                        all_verified = False
                        stale_msg = (
                            f"Stale evidence for '{rel_path}': file was modified after test/review evidence "
                            f"was recorded (recorded hash {rec_hash}, current hash {curr_hash})"
                        )
                        issues.append(stale_msg)
                        blockers.append({
                            "finding": stale_msg,
                            "remediation": f"Re-execute tests and verification against updated {rel_path}",
                            "path": rel_path,
                        })

        # An interrupted work-order mutation left a pending journal record (or the
        # audit append never completed). Release is not eligible until the durable
        # journal is reconciled: an unresolved operation is exactly the state in
        # which "applied" and "not applied" cannot be told apart.
        unresolved = unresolved_operations(self.workspace)
        if unresolved:
            all_verified = False
            for record in unresolved[:10]:
                reason = record.get("reason") or "journal state is not consistent"
                unresolved_msg = (
                    f"Unreconciled work-order operation {record.get('op_id')} "
                    f"({record.get('kind')} {record.get('work_order')}, status "
                    f"'{record.get('status')}'): {reason}"
                )
                issues.append(unresolved_msg)
                blockers.append({
                    "finding": unresolved_msg,
                    "remediation": (
                        "Reconcile the work-order audit journal "
                        "(.sync/runtime/work-order-ops) before release"
                    ),
                    "path": ".sync/runtime/work-order-ops",
                })

        if not all_verified:
            return (
                IntegrationCheck(
                    name="artifacts_verification",
                    passed=False,
                    status="failed",
                    message=f"Artifact verification failed: {len(issues)} issue(s) detected",
                    evidence={"checked_count": checked_count, "deliverables": deliverables_evidence},
                ),
                issues,
                blockers,
                {"checked_count": checked_count, "deliverables": deliverables_evidence},
            )

        return (
            IntegrationCheck(
                name="artifacts_verification",
                passed=True,
                status="passed",
                message=f"All {checked_count} deliverable artifact(s) verified and fresh",
                evidence={"checked_count": checked_count, "deliverables": deliverables_evidence},
            ),
            [],
            [],
            {"checked_count": checked_count, "deliverables": deliverables_evidence},
        )

    def _check_test_execution_integrity(
        self,
        state: Any,
        integration_op: dict[str, Any] | None,
        extra_telemetry: list[dict[str, Any]] | None,
    ) -> tuple[IntegrationCheck, list[str], list[dict[str, str]], dict[str, Any]]:
        """Verify that required test suites have recorded successful test executions."""
        issues: list[str] = []
        blockers: list[dict[str, str]] = []

        # Find test files
        test_files: list[Path] = []
        tests_dir = self.workspace / "tests"
        if tests_dir.is_dir():
            test_files.extend([p for p in tests_dir.rglob("*.py") if p.is_file()])
            test_files.extend([p for p in tests_dir.rglob("*.test.*") if p.is_file()])
            test_files.extend([p for p in tests_dir.rglob("*.spec.*") if p.is_file()])

        test_dir_alt = self.workspace / "test"
        if test_dir_alt.is_dir():
            test_files.extend([p for p in test_dir_alt.rglob("*.py") if p.is_file()])

        # Also search workspace root for test files
        for ext in ("*.py", "*.test.js", "*.test.ts"):
            test_files.extend([p for p in self.workspace.glob(f"test_{ext}") if p.is_file()])

        # Deduplicate
        unique_test_files = sorted(set(test_files))

        if not unique_test_files:
            return (
                IntegrationCheck(
                    name="test_execution",
                    passed=True,
                    status="skipped",
                    message="No test suites detected in workspace",
                    reason="No test files found",
                ),
                [],
                [],
                {"test_files": [], "runs": []},
            )

        # Collect command audits from integration op and telemetry
        audit_entries: list[dict[str, Any]] = []
        if integration_op and isinstance(integration_op.get("result"), dict):
            for cmd in integration_op["result"].get("commands_audit") or []:
                if isinstance(cmd, dict):
                    audit_entries.append(cmd)
            for call in integration_op["result"].get("tool_calls_audit") or []:
                if isinstance(call, dict):
                    audit_entries.append(call)
        if extra_telemetry:
            for tel in extra_telemetry:
                for cmd in tel.get("commands_audit") or []:
                    if isinstance(cmd, dict):
                        audit_entries.append(cmd)
                for call in tel.get("tool_calls_audit") or []:
                    if isinstance(call, dict):
                        audit_entries.append(call)

        # Check for test execution records using anchored command parsing
        test_runs: list[dict[str, Any]] = []

        # Also honor verified test execution evidence stored in state
        if state is not None:
            integ_ev = getattr(state, "integration_evidence", {}) or {}
            if isinstance(integ_ev, dict):
                prior_tests = integ_ev.get("evidence", {}).get("tests", {}) if isinstance(integ_ev.get("evidence"), dict) else {}
                for run in prior_tests.get("runs") or []:
                    if isinstance(run, dict) and run.get("returncode") == 0:
                        test_runs.append(run)

        # Also honor verified test evidence from passing QA verdicts on disk
        if not test_runs:
            qa_dir = self.workspace / ".sync" / "reviews" / "qa"
            if qa_dir.is_dir():
                for qa_file in qa_dir.glob("WO-*.json"):
                    try:
                        qa_data = json.loads(qa_file.read_text(encoding="utf-8"))
                        for ev in qa_data.get("evidence") or []:
                            if isinstance(ev, dict) and ev.get("passed") is True:
                                cmd_str = str(ev.get("command") or "")
                                tokens = self._parse_command_tokens(cmd_str)
                                if self._is_test_command(tokens) or ev.get("kind") == "test":
                                    test_runs.append({"command": cmd_str, "tokens": tokens, "returncode": 0})
                    except Exception:
                        pass
        for entry in audit_entries:
            cmd_str, rc = self._extract_command_info(entry)
            tokens = self._parse_command_tokens(cmd_str)
            tool_name = entry.get("tool") or entry.get("name")
            if self._is_test_command(tokens) or tool_name in ("run_tests", "pytest", "test"):
                test_runs.append({
                    "command": cmd_str or str(tool_name),
                    "tokens": tokens,
                    "returncode": rc,
                    "missing_returncode": not self._has_explicit_returncode(entry),
                })

        rel_test_paths = [p.relative_to(self.workspace).as_posix() for p in unique_test_files]

        if not test_runs:
            msg = f"Missing mandatory test execution evidence: test suite(s) exist ({', '.join(rel_test_paths[:3])}) but no test execution was recorded"
            issues.append(msg)
            blockers.append({
                "finding": msg,
                "remediation": "Execute test suite using run_tests or pytest and capture telemetry",
                "path": rel_test_paths[0],
            })
            return (
                IntegrationCheck(
                    name="test_execution",
                    passed=False,
                    status="failed",
                    message=msg,
                    evidence={"test_files": rel_test_paths, "runs": []},
                ),
                issues,
                blockers,
                {"test_files": rel_test_paths, "runs": []},
            )

        # Retain the latest execution for each distinct test suite/command so that
        # successful rework re-executions supersede earlier failed attempts without
        # dropping distinct test suites that all must pass.
        latest_runs: dict[str, dict[str, Any]] = {}
        for r in test_runs:
            norm_key = " ".join(r["tokens"]) if r["tokens"] else r["command"]
            latest_runs[norm_key] = r

        evaluated_runs = list(latest_runs.values())
        from validators.harness.strict_runtime_gate import strict_gates_mode

        strict_mode = strict_gates_mode()
        missing_rc_cmds = [r.get("command") for r in evaluated_runs if r.get("missing_returncode")]
        if missing_rc_cmds and strict_mode == "enforce":
            failed_runs = [r for r in evaluated_runs if r.get("missing_returncode") or r.get("returncode", 0) != 0]
        else:
            failed_runs = [r for r in evaluated_runs if r.get("returncode", 0) != 0]
        if failed_runs:
            for r in failed_runs:
                if r.get("missing_returncode") and strict_mode == "enforce":
                    msg = f"Deterministic test failure: command '{r.get('command')}' did not record an explicit exit code"
                else:
                    msg = f"Deterministic test failure: command '{r.get('command')}' failed with exit code {r.get('returncode')}"
                issues.append(msg)
                blockers.append({
                    "finding": msg,
                    "remediation": "Fix failing tests or code under test",
                    "path": rel_test_paths[0],
                })
            return (
                IntegrationCheck(
                    name="test_execution",
                    passed=False,
                    status="failed",
                    message=f"Test execution failed: {len(failed_runs)} command(s) returned non-zero exit code",
                    evidence={"test_files": rel_test_paths, "runs": evaluated_runs},
                ),
                issues,
                blockers,
                {"test_files": rel_test_paths, "runs": evaluated_runs},
            )

        test_ev = {"test_files": rel_test_paths, "runs": evaluated_runs}
        if missing_rc_cmds:
            test_ev["test_execution_missing_returncode"] = missing_rc_cmds
        if missing_rc_cmds and state is not None:
            shadow_list = list(getattr(state, "strict_gate_shadow_findings", []) or [])
            for mr in missing_rc_cmds:
                shadow_list.append({
                    "check": "test_execution_missing_returncode",
                    "mode": strict_mode,
                    "message": f"Recorded test command '{mr}' lacked an explicit returncode/status",
                    "evidence": {"command": mr},
                })
            state.strict_gate_shadow_findings = shadow_list[-50:]

        return (
            IntegrationCheck(
                name="test_execution",
                passed=True,
                status="passed",
                message=f"Recorded {len(evaluated_runs)} successful test execution(s) with exit code 0",
                evidence=test_ev,
            ),
            [],
            [],
            test_ev,
        )

    def _check_build_execution_integrity(
        self,
        state: Any,
        integration_op: dict[str, Any] | None,
        extra_telemetry: list[dict[str, Any]] | None,
    ) -> tuple[IntegrationCheck, list[str], list[dict[str, str]], dict[str, Any]]:
        """Verify that mandatory build commands succeeded when project defines build configuration."""
        issues: list[str] = []
        blockers: list[dict[str, str]] = []

        # Detect build requirements. Contracts carry no build command; the
        # manifest is the single declaration both this gate and revalidation use.
        requirement = detect_build_requirement(self.workspace)
        build_manifest: str | None = requirement["manifest"] if requirement else None
        has_build_script = requirement is not None

        if not has_build_script:
            return (
                IntegrationCheck(
                    name="build_execution",
                    passed=True,
                    status="skipped",
                    message="No build configuration or build script detected in project",
                    reason="No build manifest or build script declared",
                ),
                [],
                [],
                {"has_build_script": False},
            )

        # A work order whose stale evidence was cleared by revalidation must
        # still hold the build evidence it recorded: the build command that ran,
        # the manifest it ran against, and the artifacts it produced.
        excluded_ids = {"WO-000"}
        if state:
            for attr in ("planning_wo_id", "integration_wo_id", "gitops_wo_id"):
                value = getattr(state, attr, None)
                if value:
                    excluded_ids.add(value)
            for wo_id in getattr(state, "superseded_wo_ids", []):
                excluded_ids.add(wo_id)
        binding_issues, binding_blockers, binding_evidence = (
            self._check_revalidation_build_binding(requirement, excluded_ids)
        )
        if binding_issues:
            return (
                IntegrationCheck(
                    name="build_execution",
                    passed=False,
                    status="failed",
                    message="Revalidated build evidence is missing or stale",
                    evidence=binding_evidence,
                ),
                binding_issues,
                binding_blockers,
                binding_evidence,
            )

        # Collect command audits
        audit_entries: list[dict[str, Any]] = []
        if integration_op and isinstance(integration_op.get("result"), dict):
            for cmd in integration_op["result"].get("commands_audit") or []:
                if isinstance(cmd, dict):
                    audit_entries.append(cmd)
            for call in integration_op["result"].get("tool_calls_audit") or []:
                if isinstance(call, dict):
                    audit_entries.append(call)
        if extra_telemetry:
            for tel in extra_telemetry:
                for cmd in tel.get("commands_audit") or []:
                    if isinstance(cmd, dict):
                        audit_entries.append(cmd)
                for call in tel.get("tool_calls_audit") or []:
                    if isinstance(call, dict):
                        audit_entries.append(call)

        build_runs: list[dict[str, Any]] = []
        for entry in audit_entries:
            cmd_str, rc = self._extract_command_info(entry)
            tokens = self._parse_command_tokens(cmd_str)
            if self._is_build_command(tokens):
                build_runs.append({"command": cmd_str, "tokens": tokens, "returncode": rc})

        if not build_runs:
            is_node = build_manifest == "package.json"
            node_modules_present = (self.workspace / "node_modules").is_dir() if is_node else False

            has_command_permission = False
            contracts_dir = self.workspace / ".sync" / "contracts"
            if contracts_dir.is_dir():
                for c_file in contracts_dir.glob("*.yaml"):
                    try:
                        c_data = yaml.safe_load(c_file.read_text(encoding="utf-8"))
                        if isinstance(c_data, dict):
                            allow_mods = [r.get("module") for r in c_data.get("scope", {}).get("allow", []) if isinstance(r, dict)]
                            if "workspace/command" in allow_mods or "workspace/**" in allow_mods or "*" in allow_mods:
                                has_command_permission = True
                                break
                    except Exception:
                        pass

            if is_node and not node_modules_present:
                return (
                    IntegrationCheck(
                        name="build_execution",
                        passed=True,
                        status="skipped",
                        message="Dependencies not installed in workspace (node_modules absent); static verification applied",
                        reason="Uninstalled dependencies in workspace",
                        evidence={"manifest": build_manifest, "runs": [], "node_modules_present": False},
                    ),
                    [],
                    [],
                    {"manifest": build_manifest, "runs": [], "node_modules_present": False},
                )

            # A detected build requirement is never optional. Missing command
            # authorization, an unavailable build tool, or absent telemetry
            # explains why no evidence exists; each is a release blocker, not a
            # reason to skip the check. Only a workspace that declares no build
            # at all (handled above) is exempt.
            build_command = [str(part) for part in (requirement.get("command") or [])]
            build_tool = build_command[0] if build_command else ""

            if not has_command_permission:
                msg = (
                    f"Missing mandatory build evidence: project defines build in "
                    f"{build_manifest} but no work-order contract grants "
                    "'workspace/command', so the declared build cannot be executed "
                    "and no build execution was recorded"
                )
                issues.append(msg)
                blockers.append({
                    "finding": msg,
                    "remediation": (
                        "Grant workspace/command to the work order that runs the "
                        f"build and record '{' '.join(build_command)}' in telemetry"
                    ),
                    "path": build_manifest,
                })
                return (
                    IntegrationCheck(
                        name="build_execution",
                        passed=False,
                        status="failed",
                        message=msg,
                        evidence={
                            "manifest": build_manifest,
                            "runs": [],
                            "command_permission": False,
                            "build_command": build_command,
                        },
                    ),
                    issues,
                    blockers,
                    {
                        "manifest": build_manifest,
                        "runs": [],
                        "command_permission": False,
                        "build_command": build_command,
                    },
                )

            if build_tool and shutil.which(build_tool) is None:
                msg = (
                    f"Missing mandatory build evidence: project defines build in "
                    f"{build_manifest} but '{build_tool}' is not installed, so the "
                    "declared build cannot be executed and no build execution was "
                    "recorded"
                )
                issues.append(msg)
                blockers.append({
                    "finding": msg,
                    "remediation": (
                        f"Install '{build_tool}' or record the build execution "
                        f"'{' '.join(build_command)}' in telemetry"
                    ),
                    "path": build_manifest,
                })
                return (
                    IntegrationCheck(
                        name="build_execution",
                        passed=False,
                        status="failed",
                        message=msg,
                        evidence={
                            "manifest": build_manifest,
                            "runs": [],
                            "build_tool": build_tool,
                            "build_tool_available": False,
                            "build_command": build_command,
                        },
                    ),
                    issues,
                    blockers,
                    {
                        "manifest": build_manifest,
                        "runs": [],
                        "build_tool": build_tool,
                        "build_tool_available": False,
                        "build_command": build_command,
                    },
                )

            msg = f"Missing mandatory build evidence: project defines build in {build_manifest} but no build execution was recorded"
            issues.append(msg)
            blockers.append({
                "finding": msg,
                "remediation": (
                    f"Execute '{' '.join(build_command) or build_manifest}' (declared in "
                    f"{build_manifest}) and record telemetry"
                ),
                "path": build_manifest,
            })
            return (
                IntegrationCheck(
                    name="build_execution",
                    passed=False,
                    status="failed",
                    message=msg,
                    evidence={"manifest": build_manifest, "runs": []},
                ),
                issues,
                blockers,
                {"manifest": build_manifest, "runs": []},
            )

        latest_builds: dict[str, dict[str, Any]] = {}
        for r in build_runs:
            norm_key = " ".join(r["tokens"]) if r["tokens"] else r["command"]
            latest_builds[norm_key] = r

        evaluated_builds = list(latest_builds.values())
        failed_builds = [r for r in evaluated_builds if r.get("returncode", 0) != 0]
        if failed_builds:
            for r in failed_builds:
                msg = f"Deterministic build failure: command '{r.get('command')}' failed with exit code {r.get('returncode')}"
                issues.append(msg)
                blockers.append({
                    "finding": msg,
                    "remediation": "Fix compilation or bundling errors in build",
                    "path": build_manifest,
                })
            return (
                IntegrationCheck(
                    name="build_execution",
                    passed=False,
                    status="failed",
                    message=f"Build execution failed: {len(failed_builds)} command(s) returned non-zero exit code",
                    evidence={"manifest": build_manifest, "runs": evaluated_builds},
                ),
                issues,
                blockers,
                {"manifest": build_manifest, "runs": evaluated_builds},
            )

        return (
            IntegrationCheck(
                name="build_execution",
                passed=True,
                status="passed",
                message=f"Recorded successful build execution with exit code 0",
                evidence={"manifest": build_manifest, "runs": evaluated_builds},
            ),
            [],
            [],
            {"manifest": build_manifest, "runs": evaluated_builds},
        )

    def _check_revalidation_build_binding(
        self,
        requirement: dict[str, Any] | None,
        excluded_ids: set[str] | None = None,
    ) -> tuple[list[str], list[dict[str, str]], dict[str, Any]]:
        """Hold a revalidated work order to the build evidence it recorded.

        Revalidation runs the declared build and stores the command, the manifest
        hash and the artifact hashes it built. Release is refused when that
        record is missing, failed, or no longer matches the workspace: a build
        that ran against superseded inputs proves nothing about the bytes being
        released.
        """
        issues: list[str] = []
        blockers: list[dict[str, str]] = []
        manifest_name = requirement["manifest"] if requirement else None
        evidence: dict[str, Any] = {
            "manifest": manifest_name,
            "revalidated": [],
        }
        skip_ids = set(excluded_ids or ())

        wo_files: list[Path] = []
        for sub in ("COMPLETED", "ACTIVE"):
            bucket = self.workspace / ".sync" / "work-orders" / sub
            if bucket.is_dir():
                wo_files.extend(sorted(bucket.glob("*.yaml")))

        for wo_file in wo_files:
            try:
                wo_data = yaml.safe_load(wo_file.read_text(encoding="utf-8")) or {}
            except Exception:
                continue
            history = wo_data.get("revalidation_history")
            if not isinstance(history, list) or not history:
                continue
            wo_id = wo_data.get("id", wo_file.stem)
            if wo_id in skip_ids:
                continue
            if str(wo_data.get("status") or "").upper() in ("CANCELLED", "SUPERSEDED"):
                continue
            latest = history[-1] if isinstance(history[-1], dict) else {}
            build = latest.get("build")
            record = {
                "work_order_id": wo_id,
                "revision": latest.get("revision"),
                "contract_revision": latest.get("contract_revision"),
                "build": build if isinstance(build, dict) else None,
            }
            evidence["revalidated"].append(record)

            if not isinstance(build, dict):
                if requirement is None:
                    continue
                msg = (
                    f"Revalidation of {wo_id} recorded no build evidence although "
                    f"{manifest_name} declares a build"
                )
                issues.append(msg)
                blockers.append({
                    "finding": msg,
                    "remediation": (
                        f"Re-run revalidate_work_order on {wo_id} so the declared "
                        "build executes and its evidence is recorded"
                    ),
                    "path": str(manifest_name),
                })
                continue

            if build.get("returncode") != 0:
                msg = (
                    f"Revalidated build evidence for {wo_id} is not a success "
                    f"(command '{build.get('command')}' returned "
                    f"{build.get('returncode')})"
                )
                issues.append(msg)
                blockers.append({
                    "finding": msg,
                    "remediation": f"Fix the build and revalidate {wo_id}",
                    "path": str(build.get("manifest") or manifest_name or ""),
                })

            recorded_manifest = build.get("manifest")
            recorded_manifest_hash = build.get("manifest_sha256")
            if recorded_manifest and recorded_manifest_hash:
                current_manifest_hash = content_hash_16(
                    self.workspace / str(recorded_manifest)
                )
                if current_manifest_hash != recorded_manifest_hash:
                    msg = (
                        f"Build evidence for {wo_id} was recorded against a different "
                        f"{recorded_manifest} (recorded hash {recorded_manifest_hash}, "
                        f"current hash {current_manifest_hash}); the build command may "
                        "have changed since it was executed"
                    )
                    issues.append(msg)
                    blockers.append({
                        "finding": msg,
                        "remediation": (
                            f"Re-run the declared build and revalidate {wo_id} against "
                            "the current manifest"
                        ),
                        "path": str(recorded_manifest),
                    })

            for rel_path, recorded_hash in (build.get("artifact_hashes") or {}).items():
                norm_rel = str(rel_path).replace("\\", "/")
                current_hash = content_hash_16(self.workspace / norm_rel)
                if current_hash is None:
                    msg = (
                        f"Build evidence for {wo_id} covers '{norm_rel}', which no "
                        "longer exists"
                    )
                elif str(recorded_hash) != current_hash:
                    msg = (
                        f"Stale build evidence for '{norm_rel}' on {wo_id}: the artifact "
                        f"changed after the build was recorded (recorded hash "
                        f"{recorded_hash}, current hash {current_hash})"
                    )
                else:
                    continue
                issues.append(msg)
                blockers.append({
                    "finding": msg,
                    "remediation": (
                        f"Re-run the declared build and revalidate {wo_id} against the "
                        "current artifacts"
                    ),
                    "path": norm_rel,
                })

        return issues, blockers, evidence

    def _check_route_api_consistency(
        self,
    ) -> tuple[IntegrationCheck, list[str], list[dict[str, str]], dict[str, Any]]:
        """Verify that frontend API calls match declared backend routes, including HTTP methods."""
        issues: list[str] = []
        blockers: list[dict[str, str]] = []

        backend_routes: list[dict[str, Any]] = []
        frontend_calls: list[dict[str, Any]] = []

        # 1. Scan backend routes
        for p in self.workspace.rglob("*.py"):
            if any(part in p.parts for part in (".git", ".sync", "__pycache__", "tests", "test", ".venv", "venv")):
                continue
            cached = _get_cached_route_analysis(p)
            if cached and "backend_routes" in cached:
                backend_routes.extend(cached["backend_routes"])
                continue
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
                rel_f = p.relative_to(self.workspace).as_posix()
                file_routes: list[dict[str, Any]] = []

                # AST extraction first (resolves APIRouter and Blueprint prefixes)
                ast_routes = _extract_python_routes_ast(text, rel_f)
                file_routes.extend(ast_routes)
                seen_routes = {(r["path"], tuple(sorted(r["methods"]))) for r in ast_routes}

                # Specific HTTP method decorators: @app.get('/path'), @router.post('/path')
                method_matches = re.findall(
                    r"""@(?:app|router)\.(get|post|put|delete|patch)\s*\(\s*['"](/[^'"]*)['"]""",
                    text,
                    re.IGNORECASE,
                )
                for meth, path in method_matches:
                    norm = self._normalize_route(path)
                    if (norm, (meth.upper(),)) not in seen_routes:
                        file_routes.append({
                            "path": norm,
                            "methods": {meth.upper()},
                            "file": rel_f,
                            "raw_route": path,
                        })

                # Flask @app.route('/path', methods=['GET', 'POST'])
                route_matches = re.finditer(
                    r"""@(?:app|router)\.route\s*\(\s*['"](/[^'"]*)['"]([^)]*)\)""",
                    text,
                )
                for rm in route_matches:
                    path = rm.group(1)
                    args = rm.group(2)
                    methods = {"GET"}
                    meth_arg = re.search(r"""methods\s*=\s*\[([^\]]*)\]""", args, re.IGNORECASE)
                    if meth_arg:
                        found_methods = re.findall(r"""['"]([a-zA-Z]+)['"]""", meth_arg.group(1))
                        if found_methods:
                            methods = {m.upper() for m in found_methods}
                    norm = self._normalize_route(path)
                    if (norm, tuple(sorted(methods))) not in seen_routes:
                        file_routes.append({
                            "path": norm,
                            "methods": methods,
                            "file": rel_f,
                            "raw_route": path,
                        })

                # Flask-RESTful api.add_resource(ResourceClass, '/path')
                restful_matches = re.findall(
                    r"""api\.add_resource\s*\(\s*[a-zA-Z0-9_]+\s*,\s*['"](/[^'"]*)['"]""",
                    text,
                )
                for path in restful_matches:
                    file_routes.append({
                        "path": self._normalize_route(path),
                        "methods": {"*"},
                        "file": rel_f,
                        "raw_route": path,
                    })

                _set_cached_route_analysis(p, {"backend_routes": file_routes})
                backend_routes.extend(file_routes)
            except Exception:
                pass

        # Also scan JS/TS backend files
        for p in list(self.workspace.rglob("*.js")) + list(self.workspace.rglob("*.ts")):
            if any(part in p.parts for part in (".git", ".sync", "node_modules", "tests", "test", "public", "static", "dist")):
                continue
            cached = _get_cached_route_analysis(p)
            if cached and "backend_routes" in cached:
                backend_routes.extend(cached["backend_routes"])
                continue
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
                rel_f = p.relative_to(self.workspace).as_posix()
                file_routes = []

                # app.get('/path'), router.post('/path')
                matches = re.findall(
                    r"""(?:app|router)\.(get|post|put|delete|patch)\s*\(\s*['"](/[^'"]*)['"]""",
                    text,
                    re.IGNORECASE,
                )
                for meth, path in matches:
                    file_routes.append({
                        "path": self._normalize_route(path),
                        "methods": {meth.upper()},
                        "file": rel_f,
                        "raw_route": path,
                    })

                # app.all('/path'), app.use('/path')
                wildcard_matches = re.findall(
                    r"""(?:app|router)\.(all|use)\s*\(\s*['"](/[^'"]*)['"]""",
                    text,
                    re.IGNORECASE,
                )
                for _, path in wildcard_matches:
                    file_routes.append({
                        "path": self._normalize_route(path),
                        "methods": {"*"},
                        "file": rel_f,
                        "raw_route": path,
                    })
                _set_cached_route_analysis(p, {"backend_routes": file_routes})
                backend_routes.extend(file_routes)
            except Exception:
                pass

        # 2. Scan frontend API calls
        fe_exts = ("*.html", "*.htm", "*.js", "*.jsx", "*.ts", "*.tsx")
        for ext in fe_exts:
            for p in self.workspace.rglob(ext):
                if any(part in p.parts for part in (".git", ".sync", "node_modules", "tests", "test", "__pycache__")):
                    continue
                cached = _get_cached_route_analysis(p)
                if cached and "frontend_calls" in cached:
                    frontend_calls.extend(cached["frontend_calls"])
                    continue
                try:
                    text = p.read_text(encoding="utf-8", errors="replace")
                    rel_f = p.relative_to(self.workspace).as_posix()
                    file_calls = []

                    # axios.get('/api/...'), axios.post('/api/...')
                    axios_meth = re.findall(
                        r"""axios\.(get|post|put|delete|patch)\s*\(\s*['"`](/api/[^'"`?#\s$]+)""",
                        text,
                        re.IGNORECASE,
                    )
                    for meth, path in axios_meth:
                        file_calls.append({
                            "path": self._normalize_route(path),
                            "method": meth.upper(),
                            "file": rel_f,
                            "raw_endpoint": path,
                        })

                    # $.get('/api/...'), $.post('/api/...')
                    jq_meth = re.findall(
                        r"""\$\.(get|post)\s*\(\s*['"`](/api/[^'"`?#\s$]+)""",
                        text,
                        re.IGNORECASE,
                    )
                    for meth, path in jq_meth:
                        file_calls.append({
                            "path": self._normalize_route(path),
                            "method": meth.upper(),
                            "file": rel_f,
                            "raw_endpoint": path,
                        })

                    # Form action="/api/..."
                    for form_match in re.finditer(r"""<form([^>]+action\s*=\s*['"](/api/[^'"?#\s]+)['"][^>]*)>""", text, re.IGNORECASE):
                        attrs = form_match.group(1)
                        path = form_match.group(2)
                        meth = "GET"
                        m = re.search(r"""method\s*=\s*['"]([a-zA-Z]+)['"]""", attrs, re.IGNORECASE)
                        if m:
                            meth = m.group(1).upper()
                        file_calls.append({
                            "path": self._normalize_route(path),
                            "method": meth,
                            "file": rel_f,
                            "raw_endpoint": path,
                        })

                    # fetch('/api/...', { method: 'POST' }) or fetch('/api/...')
                    for fetch_match in re.finditer(
                        r"""fetch\s*\(\s*['"`](/api/[^'"`?#\s$]+)['"`](?:\s*,\s*\{([^}]*)\})?""",
                        text,
                    ):
                        path = fetch_match.group(1)
                        opts = fetch_match.group(2) or ""
                        meth = "GET"
                        m = re.search(r"""method\s*:\s*['"]([a-zA-Z]+)['"]""", opts, re.IGNORECASE)
                        if m:
                            meth = m.group(1).upper()
                        file_calls.append({
                            "path": self._normalize_route(path),
                            "method": meth,
                            "file": rel_f,
                            "raw_endpoint": path,
                        })

                    # axios('/api/...') generic or $.ajax({url: '/api/...'})
                    generic_axios = re.findall(
                        r"""axios\s*\(\s*['"`](/api/[^'"`?#\s$]+)['"`]""",
                        text,
                    )
                    for path in generic_axios:
                        file_calls.append({
                            "path": self._normalize_route(path),
                            "method": "*",
                            "file": rel_f,
                            "raw_endpoint": path,
                        })
                    _set_cached_route_analysis(p, {"frontend_calls": file_calls})
                    frontend_calls.extend(file_calls)
                except Exception:
                    pass

        if not frontend_calls or not backend_routes:
            return (
                IntegrationCheck(
                    name="route_consistency",
                    passed=True,
                    status="skipped",
                    message="No cross-artifact frontend-to-backend API routes detected",
                    reason="No route pair detected in workspace",
                ),
                [],
                [],
                {"backend_routes": [r["raw_route"] for r in backend_routes], "frontend_calls": []},
            )

        # Match each frontend call against backend routes
        for fe in frontend_calls:
            matching_backend = [
                be for be in backend_routes
                if self._route_matches(fe["path"], [be["path"]])
            ]
            if not matching_backend:
                msg = f"Route contract mismatch: frontend '{fe['file']}' calls endpoint '{fe['raw_endpoint']}', but backend does not declare a matching route"
                issues.append(msg)
                blockers.append({
                    "finding": msg,
                    "remediation": f"Declare endpoint '{fe['raw_endpoint']}' in backend route definitions or update frontend call in {fe['file']}",
                    "path": fe["file"],
                })
            else:
                # Check method compatibility
                all_supported_methods: set[str] = set()
                for be in matching_backend:
                    all_supported_methods.update(be["methods"])

                fe_meth = fe["method"]
                if fe_meth != "*" and "*" not in all_supported_methods and fe_meth not in all_supported_methods:
                    sorted_methods = sorted(all_supported_methods)
                    msg = (
                        f"Route method mismatch: frontend '{fe['file']}' calls {fe_meth} '{fe['raw_endpoint']}', "
                        f"but backend route only supports {sorted_methods}"
                    )
                    issues.append(msg)
                    blockers.append({
                        "finding": msg,
                        "remediation": f"Add {fe_meth} handler for '{fe['raw_endpoint']}' in backend or adjust frontend request method in {fe['file']}",
                        "path": fe["file"],
                    })

        if issues:
            return (
                IntegrationCheck(
                    name="route_consistency",
                    passed=False,
                    status="failed",
                    message=f"Route contract consistency check failed: {len(issues)} issue(s) detected",
                    evidence={
                        "backend_routes": [f"{sorted(r['methods'])} {r['path']}" for r in backend_routes],
                        "frontend_calls": [f"{c['method']} {c['raw_endpoint']}" for c in frontend_calls],
                        "issues": issues,
                    },
                ),
                issues,
                blockers,
                {
                    "backend_routes": [f"{sorted(r['methods'])} {r['path']}" for r in backend_routes],
                    "frontend_calls": [f"{c['method']} {c['raw_endpoint']}" for c in frontend_calls],
                    "issues": issues,
                },
            )

        return (
            IntegrationCheck(
                name="route_consistency",
                passed=True,
                status="passed",
                message=f"All {len(frontend_calls)} frontend API call(s) match declared backend routes and methods",
                evidence={
                    "backend_routes": [f"{sorted(r['methods'])} {r['path']}" for r in backend_routes],
                    "matched_calls": [f"{c['method']} {c['raw_endpoint']}" for c in frontend_calls],
                },
            ),
            [],
            [],
            {
                "backend_routes": [f"{sorted(r['methods'])} {r['path']}" for r in backend_routes],
                "matched_calls": [f"{c['method']} {c['raw_endpoint']}" for c in frontend_calls],
            },
        )

    def _check_fullstack_entrypoint_integrity(
        self, route_evidence: dict[str, Any]
    ) -> tuple[IntegrationCheck, list[str], list[dict[str, str]], dict[str, Any]]:
        """Verify that multi-tier applications declaring frontend API calls provide a unified entrypoint or static mount."""
        matched_calls = route_evidence.get("matched_calls") or []
        frontend_calls = route_evidence.get("frontend_calls") or []
        fe_calls = matched_calls or frontend_calls
        backend_routes = route_evidence.get("backend_routes") or []

        # If not a full-stack project with frontend calls to backend routes, skip
        if not fe_calls or not backend_routes:
            return (
                IntegrationCheck(
                    name="fullstack_entrypoint",
                    passed=True,
                    status="skipped",
                    message="Not a multi-tier project requiring unified entrypoint hosting",
                    reason="No cross-tier frontend-to-backend route pair detected",
                ),
                [],
                [],
                {"is_fullstack": False},
            )

        # Fast direct check: standard root and first-tier folder locations (O(1) checks, 0 tree walks)
        entrypoint_names = {
            "run_app.py", "run.py", "serve.py", "server.py", "app.py", "main.py", "api.py",
            "server.js", "index.js", "app.js", "index.html", "Procfile", "docker-compose.yml",
            "start.sh", "run.sh",
        }
        candidate_paths = [self.workspace / name for name in entrypoint_names] + [
            self.workspace / sub / name
            for sub in ("src", "backend", "frontend", "client", "ui", "app")
            for name in entrypoint_names
        ]
        found_entrypoints = [
            p.relative_to(self.workspace).as_posix()
            for p in candidate_paths
            if p.is_file()
        ]

        # Check package.json for start scripts
        pkg_json = self.workspace / "package.json"
        has_pkg_start = False
        if pkg_json.is_file():
            try:
                pkg_data = json.loads(pkg_json.read_text(encoding="utf-8"))
                has_pkg_start = any(s in (pkg_data.get("scripts") or {}) for s in ("start", "dev", "serve"))
            except Exception:
                pass

        has_static_mount = False
        has_cors = False
        server_files: list[str] = []

        # Only walk the filesystem if an entrypoint wasn't directly found in standard locations
        if not (found_entrypoints or has_pkg_start):
            import os
            skip_parts = {".git", ".sync", "node_modules", "__pycache__", ".venv", "venv", "dist", "build"}
            code_exts = {".py", ".js", ".ts"}
            for root, dirs, files in os.walk(self.workspace):
                dirs[:] = [d for d in dirs if d not in skip_parts and not d.startswith(".")]
                root_path = Path(root)
                for f in files:
                    ext = "." + f.rsplit(".", 1)[-1].lower() if "." in f else ""
                    if ext in code_exts:
                        p = root_path / f
                        if f in entrypoint_names:
                            found_entrypoints.append(p.relative_to(self.workspace).as_posix())
                        try:
                            text = p.read_text(encoding="utf-8", errors="replace")
                            rel_f = p.relative_to(self.workspace).as_posix()
                            if any(pat in text for pat in ("StaticFiles", "mount(", "express.static", "send_from_directory", "sendFile")):
                                has_static_mount = True
                                server_files.append(rel_f)
                            if any(pat in text for pat in ("CORSMiddleware", "allow_origins", "cors(", "CORS(", "flask_cors")):
                                has_cors = True
                        except Exception:
                            pass

        # Check reverse proxies (Nginx, Caddy, HAProxy), bundler dev server proxies, and container topologies
        proxy_configs = _detect_reverse_proxies_and_orchestration(self.workspace)
        if proxy_configs:
            found_entrypoints.extend(proxy_configs)

        has_entrypoint = bool(found_entrypoints or has_static_mount or has_pkg_start)

        evidence = {
            "is_fullstack": True,
            "found_entrypoints": found_entrypoints,
            "has_static_mount": has_static_mount,
            "has_cors": has_cors,
            "has_pkg_start": has_pkg_start,
            "proxy_orchestrations": proxy_configs,
            "mount_files": server_files,
        }

        issues: list[str] = []
        blockers: list[dict[str, str]] = []

        if not has_entrypoint:
            msg = (
                "Full-stack entrypoint missing: workspace contains frontend UI calls and backend API routes, "
                "but lacks a unified application entrypoint (run_app.py, server.py, or static files mount). "
                "Frontend relative API calls will fail when opened directly in a browser without hosting."
            )
            issues.append(msg)
            blockers.append({
                "finding": msg,
                "remediation": "Provide a runnable entrypoint (e.g., run_app.py or server.py) that mounts frontend assets and serves backend API routes under a unified origin.",
                "path": "run_app.py",
            })
            return (
                IntegrationCheck(
                    name="fullstack_entrypoint",
                    passed=False,
                    status="failed",
                    message=msg,
                    evidence=evidence,
                ),
                issues,
                blockers,
                evidence,
            )

        return (
            IntegrationCheck(
                name="fullstack_entrypoint",
                passed=True,
                status="passed",
                message="Unified entrypoint or static file hosting verified for full-stack application",
                evidence=evidence,
            ),
            [],
            [],
            evidence,
        )

    @staticmethod
    def _normalize_route(route: str) -> str:
        """Normalize endpoint route path for consistent comparison."""
        r = str(route).strip().split("?")[0].split("#")[0].rstrip("/")
        if not r.startswith("/"):
            r = "/" + r
        # Replace variable segments <param>, {param}, :param with wildcard segment
        r = re.sub(r"/<[^>]+>", "/{param}", r)
        r = re.sub(r"/\{[^}]+\}", "/{param}", r)
        r = re.sub(r"/:[a-zA-Z0-9_]+", "/{param}", r)
        return r

    @staticmethod
    def _route_matches(call: str, declared_routes: list[str]) -> bool:
        """Check if a normalized frontend call matches any declared backend route pattern."""
        call_parts = [p for p in call.split("/") if p]
        for declared in declared_routes:
            decl_parts = [p for p in declared.split("/") if p]
            if len(call_parts) != len(decl_parts):
                continue
            match = True
            for cp, dp in zip(call_parts, decl_parts):
                if dp == "{param}":
                    continue
                if cp != dp:
                    match = False
                    break
            if match:
                return True
        return False

    @staticmethod
    def _parse_command_tokens(cmd: str | list[str]) -> list[str]:
        """Parse command string or list into normalized token list, stripping leading env vars and wrappers."""
        if isinstance(cmd, list):
            tokens = [str(t) for t in cmd]
        elif isinstance(cmd, str):
            cmd_clean = cmd.strip()
            if not cmd_clean:
                return []
            try:
                tokens = shlex.split(cmd_clean, posix=False)
            except Exception:
                tokens = cmd_clean.split()
            tokens = [t.strip("\"'") for t in tokens if t.strip("\"'")]
        else:
            return []

        # Strip leading environment variable assignments (e.g. CI=1, FOO=bar) and env wrappers
        idx = 0
        while idx < len(tokens):
            tok = tokens[idx]
            if "=" in tok and not tok.startswith("-"):
                idx += 1
                continue
            if tok.lower() in ("env", "nohup", "time") and idx + 1 < len(tokens):
                idx += 1
                continue
            break
        tokens = tokens[idx:]

        # Handle shell wrappers: cmd.exe /c, powershell -c / -Command
        if tokens:
            exe_stem = Path(tokens[0]).stem.lower()
            if exe_stem in ("cmd",):
                sub = [t for t in tokens[1:] if t.lower() not in ("/c", "/k", "/q")]
                if sub:
                    if len(sub) == 1 and " " in sub[0]:
                        return IntegrationGate._parse_command_tokens(sub[0])
                    tokens = sub
            elif exe_stem in ("powershell", "pwsh"):
                sub = [t for t in tokens[1:] if t.lower() not in ("-c", "-command", "-noprofile", "-noninteractive")]
                if sub:
                    if len(sub) == 1 and " " in sub[0]:
                        return IntegrationGate._parse_command_tokens(sub[0])
                    tokens = sub

        return tokens

    @staticmethod
    def _is_test_command(tokens: list[str] | str) -> bool:
        """Anchored check whether command tokens represent a test execution invocation."""
        if isinstance(tokens, str):
            tokens = IntegrationGate._parse_command_tokens(tokens)
        if not tokens:
            return False

        first_tok = Path(tokens[0]).stem.lower()

        # Direct test runner binaries
        direct_runners = {
            "pytest",
            "jest",
            "vitest",
            "mocha",
            "karma",
            "ava",
            "tap",
            "playwright",
            "cypress",
            "run_tests",
            "ctest",
        }
        if first_tok in direct_runners:
            return True

        # Node.js test runner: node --test, node --test tests/..., or node running test files
        if first_tok == "node":
            for tok in tokens[1:]:
                t_lower = tok.lower()
                if t_lower == "--test" or t_lower.startswith("--test=") or t_lower.startswith("--test-name-pattern"):
                    return True
                if any(t_lower.endswith(sfx) for sfx in (".test.js", ".test.mjs", ".test.cjs", ".spec.js", ".spec.mjs")):
                    return True
            return False

        # Python test module invocations: python -m pytest / unittest
        if first_tok in ("python", "python3", "py"):
            for i in range(1, len(tokens) - 1):
                if tokens[i] == "-m" and tokens[i + 1].lower() in ("pytest", "unittest", "trial"):
                    return True
            return False

        # Package manager test commands: npm test, pnpm test, yarn test, bun test
        if first_tok in ("npm", "pnpm", "yarn", "bun"):
            if len(tokens) > 1:
                sub = tokens[1].lower()
                if sub in ("test", "t"):
                    return True
                if sub == "run" and len(tokens) > 2 and tokens[2].lower().startswith("test"):
                    return True
            return False

        # npx / pnpx / bunx test runner invocation: npx jest, npx vitest, npx mocha, npx playwright test
        if first_tok in ("npx", "pnpx", "bunx"):
            if len(tokens) > 1:
                sub = Path(tokens[1]).stem.lower()
                if sub in direct_runners:
                    return True
            return False

        # Language specific test tools: cargo test, go test, dotnet test
        if first_tok in ("cargo", "go", "dotnet") and len(tokens) > 1 and tokens[1].lower() == "test":
            return True

        return False

    @staticmethod
    def _is_build_command(tokens: list[str]) -> bool:
        """Anchored check whether command tokens represent a build execution invocation."""
        if not tokens:
            return False

        first_tok = Path(tokens[0]).stem.lower()

        # Direct build tools
        direct_builders = {
            "webpack",
            "vite",
            "esbuild",
            "rollup",
            "tsc",
            "parcel",
            "turbo",
        }
        if first_tok in direct_builders:
            return True

        # Make
        if first_tok == "make":
            if len(tokens) == 1 or any(t.lower() in ("build", "all", "compile") for t in tokens[1:]):
                return True
            return False

        # Package managers: npm run build, pnpm build, yarn build, bun run build
        if first_tok in ("npm", "pnpm", "yarn", "bun"):
            if len(tokens) > 1:
                sub = tokens[1].lower()
                if sub == "build":
                    return True
                if sub == "run" and len(tokens) > 2 and tokens[2].lower().startswith("build"):
                    return True
            return False

        # npx / pnpx / bunx build invocation
        if first_tok in ("npx", "pnpx", "bunx") and len(tokens) > 1:
            sub = Path(tokens[1]).stem.lower()
            if sub in direct_builders:
                return True
            if sub == "vite" and len(tokens) > 2 and tokens[2].lower() == "build":
                return True
            return False

        # Language specific: cargo build, go build, dotnet build
        if first_tok in ("cargo", "go", "dotnet") and len(tokens) > 1 and tokens[1].lower() == "build":
            return True

        # Python build module: python -m build, python setup.py build
        if first_tok in ("python", "python3", "py"):
            if len(tokens) > 2 and tokens[1] == "-m" and tokens[2].lower() == "build":
                return True
            if len(tokens) > 2 and "setup.py" in tokens[1].lower() and tokens[2].lower() == "build":
                return True
            return False

        return False

    @staticmethod
    def _has_explicit_returncode(entry: dict[str, Any]) -> bool:
        """Return True only if the audit entry carries an explicit exit code or terminal status."""
        tool_name = entry.get("tool") or entry.get("name")
        if "command" in entry or "CommandLine" in entry:
            return "returncode" in entry or "exit_code" in entry
        if tool_name in ("run_command", "bash", "execute_command"):
            res = entry.get("result") or {}
            return (
                isinstance(res, dict) and ("returncode" in res or "exit_code" in res)
            ) or "returncode" in entry or "exit_code" in entry
        if tool_name in ("run_tests", "pytest", "test"):
            return any(k in entry for k in ("returncode", "exit_code", "status", "passed", "failed"))
        return "returncode" in entry or "exit_code" in entry

    @staticmethod
    def _extract_command_info(entry: dict[str, Any]) -> tuple[str, int]:
        """Extract command string and returncode from a command audit or tool call entry."""
        cmd = ""
        rc = 0
        tool_name = entry.get("tool") or entry.get("name")
        if "command" in entry:
            cmd = str(entry["command"])
            rc = int(entry.get("returncode", entry.get("exit_code", 0)))
        elif "CommandLine" in entry:
            cmd = str(entry["CommandLine"])
            rc = int(entry.get("returncode", entry.get("exit_code", 0)))
        elif tool_name in ("run_command", "bash", "execute_command"):
            args = entry.get("args") or entry.get("arguments") or {}
            if isinstance(args, dict):
                cmd = str(args.get("CommandLine") or args.get("command") or "")
            res = entry.get("result") or {}
            if isinstance(res, dict):
                rc = int(res.get("returncode", res.get("exit_code", 0)))
        elif tool_name in ("run_tests", "pytest", "test"):
            cmd = "run_tests"
            rc = 0 if entry.get("status") != "error" and not entry.get("failed") else 1
        return cmd, rc


__all__ = [
    "IntegrationCheck",
    "IntegrationGateDecision",
    "IntegrationGate",
]
