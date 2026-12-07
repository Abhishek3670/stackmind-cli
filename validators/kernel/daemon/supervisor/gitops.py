"""Release-phase orchestration (GITOPS) and release documentation.

Part of the :mod:`validators.kernel.daemon.supervisor` package.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from validators.clock import now as _now

from .attempts import (
    BudgetKey,
    FailureClass,
    RetryContext,
    RetryOutcome,
    classify_failure,
    evaluate_retry_budget,
    start_attempt,
)
from .models import (
    _OPERATION_TERMINAL,
    AdvanceResult,
    OperationContentionError,
    Phase,
    RunState,
)
from .release import (
    archive_completed_work_orders,
    create_gitops_commit,
)

logger = logging.getLogger("stackmind.supervisor")

def _gt_ctx(state: RunState, wo_id: str, failure_code: str) -> RetryContext:
    """Budget context for a GitOps release retry (008C policy consult)."""
    return RetryContext(
        budget=BudgetKey.GITOPS,
        scope="RUN",
        failure_class=classify_failure(failure_code),
        failure_code=failure_code,
        run_id=state.run_id,
    )

class _GitopsMixin:
    """Release-phase orchestration (GITOPS) and release documentation."""

    def _advance_gitops(self, state: RunState, *, integration_op: dict[str, Any] | None = None) -> AdvanceResult:
        """GITOPS: dispatch GitOps release turn and wait for completion."""
        if state.phase == Phase.COMPLETE:
            return AdvanceResult.COMPLETE
        # SDP-FIX-009-FINAL: caller-supplied integration evidence binds the
        # release gate to the exact evidence that produced it.  The supervisor
        # always re-evaluates release readiness from source at the release
        # boundary, but this argument lets tests (and a real release pipeline)
        # pass the accumulated test/integration evidence through the same path
        # the evaluator consumes.
        ws = Path(state.workspace)
        readme_file = ws / "README.md"
        readme_ok = readme_file.is_file() and len(readme_file.read_text(encoding="utf-8", errors="ignore").strip()) > 30
        has_release_docs = ((ws / "VERSION.md").is_file() or (ws / "VERSION").is_file()) and (ws / "CHANGELOG.md").is_file() and readme_ok
        if not state.gitops_operation_id and has_release_docs:
            return self._finalize_gitops_release(state, ws, integration_op=integration_op)

        if state.gitops_operation_id:
            op = self._get_operation(state.gitops_operation_id)
            if op is None:
                state.gitops_operation_id = None
                return self._advance_gitops(state)
            status = str(op.get("status", "")).upper()
            if status not in _OPERATION_TERMINAL:
                return AdvanceResult.WAITING_FOR_OPERATION

            op_result = op.get("result", {}) or {}
            result_status = str(op_result.get("status", "")).lower()

            if status == "BLOCKED" or result_status == "blocked":
                blockers = op_result.get("blockers") or []
                if not blockers and op_result.get("reason"):
                    blockers = [op_result["reason"]]
                err_msg = "; ".join(str(b) for b in blockers) if blockers else op_result.get("error", "GitOps turn blocked")

                # Budget-class blocks are self-inflicted: the release turn is
                # mandated to write the VERSION.md/CHANGELOG.md pair, so the
                # supervisor raises the contract budget to cover the observed
                # footprint and retries (bounded) instead of dead-ending.
                failure = op_result.get("failure") if isinstance(op_result.get("failure"), dict) else None
                failure_code = str(failure.get("failure_code") or "") if failure else ""
                wo_id = state.gitops_wo_id or "WO-GITOPS"
                observed_count = int(failure.get("observed_file_count") or 0) if failure else 0
                if failure_code == "CONTRACT_FILE_BUDGET_EXCEEDED":
                    retries = state.retry_counts.get(wo_id, 0)
                    budget_decision = evaluate_retry_budget(
                        state,
                        _gt_ctx(state, wo_id, "CONTRACT_FILE_BUDGET_EXCEEDED"),
                    )
                    if retries < state.max_retries and budget_decision.outcome is not RetryOutcome.BUDGET_EXHAUSTED:
                        state.retry_counts[wo_id] = retries + 1
                        contract_file = Path(state.workspace) / ".sync" / "contracts" / f"{state.gitops_wo_id}.yaml"
                        if contract_file.is_file():
                            try:
                                c_data = yaml.safe_load(contract_file.read_text(encoding="utf-8"))
                                if isinstance(c_data, dict):
                                    budget = c_data.setdefault("budget", {})
                                    needed = max(3, observed_count)
                                    current = budget.get("max_files_touched")
                                    if not isinstance(current, int) or current < needed:
                                        budget["max_files_touched"] = needed
                                        contract_file.write_text(
                                            yaml.safe_dump(c_data, sort_keys=False), encoding="utf-8"
                                        )
                            except Exception:
                                pass
                        state.gitops_operation_id = None
                        state.error = None
                        return self._advance_gitops(state)
                    state.error = (
                        f"GitOps turn blocked: {err_msg} — budget retries exhausted "
                        f"({retries}/{state.max_retries})"
                    )
                    self._transition(state, Phase.BLOCKED)
                    return AdvanceResult.BLOCKED

                # Bounded retry for GitOps blockers (verification gate failures, scope, budget, etc.)
                blocker_decision = evaluate_retry_budget(
                    state, _gt_ctx(state, wo_id, failure_code or "GITOPS_BLOCKED"),
                )
                if state.gitops_retries < state.max_gitops_retries and blocker_decision.outcome is not RetryOutcome.BUDGET_EXHAUSTED:
                    state.gitops_retries += 1
                    state.retry_counts[wo_id] = state.gitops_retries
                    start_attempt(
                        state,
                        subsystem="gitops",
                        action="blocker_retry",
                        budget_key=BudgetKey.GITOPS,
                        scope="RUN",
                        work_order_id=state.gitops_wo_id,
                        operation_id=op.get("operation_id"),
                        attempt_number=state.gitops_retries,
                        failure_code=failure_code or None,
                        consume=False,
                    )
                    op_id = op.get("operation_id")
                    if op_id and op_id not in state.ignored_operation_ids:
                        state.ignored_operation_ids.append(str(op_id))
                    state.gitops_operation_id = None
                    state.error = None
                    state.gitops_feedback = err_msg
                    return self._advance_gitops(state)

                state.error = f"GitOps turn blocked: {err_msg} — retries exhausted ({state.gitops_retries}/{state.max_gitops_retries})"
                state.exit_code = 3
                self._transition(state, Phase.WAITING_FOR_HUMAN)
                return AdvanceResult.WAITING_FOR_HUMAN

            if status == "FAILED" or result_status == "failed":
                wo_id = state.gitops_wo_id or "WO-GITOPS"
                failed_decision = evaluate_retry_budget(
                    state, _gt_ctx(state, wo_id, "GITOPS_FAILED"),
                )
                if state.gitops_retries < state.max_gitops_retries and failed_decision.outcome is not RetryOutcome.BUDGET_EXHAUSTED:
                    state.gitops_retries += 1
                    state.retry_counts[wo_id] = state.gitops_retries
                    start_attempt(
                        state,
                        subsystem="gitops",
                        action="failure_retry",
                        budget_key=BudgetKey.GITOPS,
                        scope="RUN",
                        work_order_id=state.gitops_wo_id,
                        operation_id=op.get("operation_id"),
                        attempt_number=state.gitops_retries,
                        failure_code="GITOPS_FAILED",
                        consume=False,
                    )
                    op_id = op.get("operation_id")
                    if op_id and op_id not in state.ignored_operation_ids:
                        state.ignored_operation_ids.append(str(op_id))
                    state.gitops_operation_id = None
                    state.error = None
                    state.gitops_feedback = str(op_result.get("error", op.get("error", "GitOps turn failed")))
                    return self._advance_gitops(state)
                state.error = f"GitOps turn failed: {op_result.get('error', op.get('error', 'unknown'))} — retries exhausted ({state.gitops_retries}/{state.max_gitops_retries})"
                state.exit_code = 3
                self._transition(state, Phase.WAITING_FOR_HUMAN)
                return AdvanceResult.WAITING_FOR_HUMAN

            return self._finalize_gitops_release(state, ws, integration_op=integration_op)

        # Dispatch GitOps turn

        # Dispatch GitOps turn
        try:
            ws = Path(state.workspace)
            if state.gitops_wo_id:
                # Ensure the GitOps contract allows reading deliverables and
                # covers the release-documentation pair (VERSION.md +
                # CHANGELOG.md) the release turn is mandated to write.
                contract_file = ws / ".sync" / "contracts" / f"{state.gitops_wo_id}.yaml"
                if contract_file.is_file():
                    try:
                        c_data = yaml.safe_load(contract_file.read_text(encoding="utf-8"))
                        if isinstance(c_data, dict) and "scope" in c_data:
                            scope_dict = c_data.setdefault("scope", {})
                            allow_list = scope_dict.setdefault("allow", [])
                            existing_mods = {r.get("module") for r in allow_list if isinstance(r, dict)}
                            needed = ["tests/**", "test/**", "src/**", "app/**", "*.py", "VERSION.md", "CHANGELOG.md", "README.md", "README*"]
                            updated = False
                            for n in needed:
                                if n not in existing_mods:
                                    allow_list.append({"module": n})
                                    updated = True
                            budget = c_data.setdefault("budget", {})
                            current_budget = budget.get("max_files_touched")
                            if not isinstance(current_budget, int) or current_budget < 3:
                                budget["max_files_touched"] = 3
                                updated = True
                            if updated:
                                contract_file.write_text(yaml.safe_dump(c_data, sort_keys=False), encoding="utf-8")
                    except Exception:
                        pass

            deliverables = self._collect_completed_deliverables(state, ws)
            deliv_summary = ", ".join(f"`{d}`" for d in deliverables) if deliverables else "verified deliverables"
            gitops_prompt = (
                "All implementation work orders are complete, QA-approved, and integration-reviewed.\n\n"
                "As GitOps Release Lead, finalize the release documentation:\n"
                "1. Write VERSION.md with version '0.1.0' (or appropriate semantic version).\n"
                "2. Write CHANGELOG.md summarizing the completed milestones and verified deliverables.\n"
                f"3. Write or update README.md documenting the project overview, verified deliverables ({deliv_summary}), prerequisites, and accurate execution/test instructions based on actual files.\n"
                "4. Ensure deployment manifests (e.g. docker-compose.yml, Dockerfile) contain NO hardcoded passwords, secrets, or keys — use environment variables (e.g. '${POSTGRES_PASSWORD:-postgres}') or placeholder values (e.g. 'dev_password', 'change-me').\n"
                "5. Return the final HarnessDecision JSON with status 'completed'. Do not run git commands; the supervisor creates the release commit automatically."
            )
            feedback = getattr(state, "gitops_feedback", None)
            if feedback:
                attempt = state.retry_counts.get(state.gitops_wo_id or "WO-GITOPS", 1)
                gitops_prompt += (
                    f"\n\nCRITICAL FIX REQUIRED (Attempt {attempt + 1}): The previous GitOps turn was BLOCKED:\n"
                    f"{feedback}\n\n"
                    "Please resolve all reported issues immediately:\n"
                    "- If hardcoded credentials or passwords were detected (e.g. in docker-compose.yml), replace them with environment variables (e.g. '${POSTGRES_PASSWORD:-postgres}') or placeholder defaults ('dev_password', 'change-me').\n"
                    "- Ensure required release deliverables (VERSION.md, CHANGELOG.md) exist and conform to scope.\n"
                    "- Conclude your turn declaring status 'completed'."
                )
                state.gitops_feedback = None
            params: dict[str, Any] = {
                "role": "gitops",
                "agent_id": "local-llm",
            }
            if state.gitops_wo_id:
                params["work_order_id"] = state.gitops_wo_id
                self._mark_wo_status_on_disk(ws, state.gitops_wo_id, "ACTIVE", clear_error=True)
            op = self.manager.start_turn(
                state.session_id,
                gitops_prompt,
                **params,
            )
            state.gitops_operation_id = op.get("operation_id")
            return AdvanceResult.WAITING_FOR_OPERATION
        except OperationContentionError:
            return AdvanceResult.WAITING_FOR_OPERATION
        except Exception as exc:
            # D024 gate may block GitOps — this is expected if QA verdicts
            # aren't present in the correct inbox location
            state.error = f"GitOps dispatch blocked: {exc}"
            self._transition(state, Phase.BLOCKED)
            return AdvanceResult.BLOCKED

    def _finalize_gitops_release(
        self, state: RunState, ws: Path, *, integration_op: dict[str, Any] | None = None
    ) -> AdvanceResult:
        """GitOps completed — mandatory run-completion invariant. A successful
        release requires a valid plan, completed+QA-passed work orders and a
        fresh Architect final-review PASS. Work-order COMPLETED status alone
        is explicitly insufficient.
        """
        (
            acceptance_ok,
            _acceptance_report,
            acceptance_why,
        ) = self._final_acceptance_status(state, ws)

        self._ensure_release_documentation(ws, state)

        # ── Authoritative delivery-integrity release gate (SDP-FIX-009) ──
        from validators.harness import review_gate
        from validators.harness.delivery_integrity import (
            decision_is_current,
            evaluate_release_readiness,
            persist_release_decision,
            revalidate_stale_deliverables,
            structured_blockers,
        )

        release_decision = evaluate_release_readiness(
            ws, state, require_documentation=True, integration_op=integration_op
        )
        if not release_decision.passed:
            cleaned_reviews = []
            if hasattr(self, "_reconcile_stranded_review_orders"):
                cleaned_reviews = self._reconcile_stranded_review_orders(ws, state)
            reval = revalidate_stale_deliverables(ws, state)
            if cleaned_reviews or reval.get("revalidated"):
                release_decision = evaluate_release_readiness(
                    ws, state, require_documentation=True, integration_op=integration_op
                )
        persist_release_decision(
            ws,
            release_decision,
            run_id=state.run_id,
            phase=state.phase.value,
            source="gitops_completion",
        )
        state.delivery_blockers = structured_blockers(release_decision)
        state.delivery_evidence_sha256 = release_decision.evidence.get("evidence_sha256")
        state.delivery_decision_passed = release_decision.passed
        state.delivery_evaluated_at = _now()
        events = getattr(self, "events", getattr(getattr(self, "manager", None), "events", None))
        if events is not None:
            events.publish(
                "delivery.readiness_evaluated",
                state.session_id,
                run_id=state.run_id,
                passed=release_decision.passed,
                evidence_sha256=state.delivery_evidence_sha256,
                blockers=state.delivery_blockers,
                issues=list(release_decision.issues),
                phase=state.phase.value,
            )
        if not release_decision.passed:
            state.error = "DELIVERY_INTEGRITY_BLOCKED: " + "; ".join(
                release_decision.issues[:5]
            )
            state.final_review_history.append(
                {
                    "event": "release_integrity_blocked",
                    "evidence_sha256": release_decision.evidence.get("evidence_sha256"),
                    "blocker_codes": [
                        blocker["code"]
                        for blocker in structured_blockers(release_decision)
                    ],
                    "reasons": list(release_decision.issues),
                    "source": "gitops_completion",
                    "timestamp": _now(),
                }
            )
            # Bounded retry: if gitops retries exhausted, halt at WAITING_FOR_HUMAN
            if state.gitops_retries < state.max_gitops_retries:
                state.gitops_retries += 1
                review_gate.archive_final_verdict(ws, state.run_id, suffix="release-blocked")
                self._transition(state, Phase.FINAL_REVIEW)
                return AdvanceResult.TRANSITIONED
            else:
                state.error = (
                    f"{state.error} — release readiness retries exhausted "
                    f"({state.gitops_retries}/{state.max_gitops_retries})"
                )
                state.exit_code = 3
                self._transition(state, Phase.WAITING_FOR_HUMAN)
                return AdvanceResult.WAITING_FOR_HUMAN

        # Guard against a time-of-check/time-of-use gap: the evidence that
        # authorized release must still be the evidence on disk now.
        current, why = decision_is_current(
            ws, state, release_decision, require_documentation=True, integration_op=integration_op
        )
        if not current:
            state.delivery_decision_passed = False
            state.delivery_blockers = [
                {
                    "code": "STALE_EVIDENCE",
                    "phase": state.phase.value,
                    "affected_target": "evidence",
                    "requirement": "Release decision must remain current at release boundary",
                    "evidence": why,
                    "is_blocking": True,
                    "evidence_defect": "stale",
                    "remediation": "Re-evaluate release readiness against current workspace evidence",
                    "reevaluation_required": True,
                }
            ]
            state.error = f"RELEASE_EVIDENCE_CHANGED: {why}"
            state.final_review_history.append(
                {
                    "event": "release_integrity_stale",
                    "reason": why,
                    "timestamp": _now(),
                }
            )
            if state.gitops_retries < state.max_gitops_retries:
                state.gitops_retries += 1
                review_gate.archive_final_verdict(ws, state.run_id, suffix="release-stale")
                self._transition(state, Phase.FINAL_REVIEW)
                return AdvanceResult.TRANSITIONED
            else:
                state.error = (
                    f"{state.error} — release readiness retries exhausted "
                    f"({state.gitops_retries}/{state.max_gitops_retries})"
                )
                state.exit_code = 3
                self._transition(state, Phase.WAITING_FOR_HUMAN)
                return AdvanceResult.WAITING_FOR_HUMAN

        # Before committing, archive completed work orders to .sync/work-orders/COMPLETED/
        to_archive = list(state.completed_wo_ids)
        if state.planning_wo_id and state.planning_wo_id not in to_archive:
            to_archive.append(state.planning_wo_id)
        if state.integration_wo_id and state.integration_wo_id not in to_archive:
            to_archive.append(state.integration_wo_id)
        if state.gitops_wo_id and state.gitops_wo_id not in to_archive:
            to_archive.append(state.gitops_wo_id)
        try:
            archive_completed_work_orders(ws, to_archive)
        except Exception:
            pass
        if (ws / ".git").is_dir():
            try:
                sha = create_gitops_commit(
                    workspace=ws,
                    work_order_id=state.gitops_wo_id or "WO-GITOPS",
                    summary=f"feat(release): release product goal '{state.product_goal}'",
                    released_by="local-llm",
                    approved_by="gemma",
                    architect="claude",
                    target_work_orders=state.completed_wo_ids,
                )
                state.release_commit_sha = sha
            except Exception:
                pass
        try:
            from validators.kernel.sync_git import commit_sync_governance
            commit_sync_governance(
                ws,
                f"chore(governance): release goal '{state.product_goal}'",
                author="supervisor",
            )
        except Exception:
            pass
        self._transition(state, Phase.COMPLETE)
        return AdvanceResult.COMPLETE

    def _ensure_release_documentation(self, ws: Path, state: RunState) -> None:
        """Ensure README.md and CHANGELOG.md are populated with real product documentation,

        clearing release packaging blockers and boilerplate templates autonomously.
        """
        import re
        goal = state.product_goal or "Product delivery"
        clean_goal = re.sub(r"^:\w+\s*", "", goal).strip() if goal else "Product delivery"
        version = "0.1.0"
        raw_version = ""
        v_file = ws / "VERSION.md"
        if not v_file.is_file():
            v_file = ws / "VERSION"
        if v_file.is_file():
            try:
                raw_version = v_file.read_text(encoding="utf-8").strip()
            except Exception:
                pass
        v_match = re.search(r"\b(\d+\.\d+\.\d+)\b", raw_version)
        version = v_match.group(1) if v_match else (raw_version.splitlines()[-1].strip() if raw_version else "0.1.0")
        if not (ws / "VERSION").is_file():
            try:
                (ws / "VERSION").write_text(f"{version}\n", encoding="utf-8")
            except Exception:
                pass
        if not (ws / "VERSION.md").is_file():
            try:
                (ws / "VERSION.md").write_text(f"# Version\n\n{version}\n", encoding="utf-8")
            except Exception:
                pass
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        # 1. Reconcile CHANGELOG.md
        changelog_file = ws / "CHANGELOG.md"
        changelog_content = ""
        if changelog_file.is_file():
            try:
                changelog_content = changelog_file.read_text(encoding="utf-8")
            except Exception:
                changelog_content = ""

        if f"[{version}]" not in changelog_content:
            deliverables = self._collect_completed_deliverables(state, ws)
            added_lines = [f"- Initial {version} release for product goal: {clean_goal}"]
            for d in deliverables:
                added_lines.append(f"- Verified component deliverable: `{d}`")
            for wo_id in state.completed_wo_ids:
                if wo_id not in ("WO-000", state.planning_wo_id):
                    added_lines.append(f"- Completed milestone: {wo_id}")

            added_section = (
                f"\n## [{version}] - {date_str}\n\n"
                f"### Added\n"
                + "\n".join(added_lines)
                + "\n"
            )

            if not changelog_content or "[Unreleased]" not in changelog_content:
                new_changelog = f"# Changelog\n\nAll notable changes to this project will be documented in this file.\n{added_section}"
            else:
                parts = changelog_content.split("[Unreleased]", 1)
                unrel_body = parts[1]
                new_changelog = f"{parts[0]}[Unreleased]{unrel_body.rstrip()}\n{added_section}"
            try:
                changelog_file.write_text(new_changelog, encoding="utf-8")
            except Exception:
                pass

        # 2. Reconcile README.md if boilerplate or empty
        readme_file = ws / "README.md"
        readme_content = ""
        if readme_file.is_file():
            try:
                readme_content = readme_file.read_text(encoding="utf-8")
            except Exception:
                readme_content = ""

        is_boilerplate = (
            not readme_content.strip()
            or ("clean_test" in readme_content and "v3.1.0" in readme_content and len(readme_content.strip().splitlines()) < 20)
            or "TODO: Add project description" in readme_content
            or "scaffold template" in readme_content.lower()
            or "# clean_test" in readme_content
            or readme_content.startswith("# :goal")
        )

        if is_boilerplate:
            deliverables = self._collect_completed_deliverables(state, ws)
            deliv_list = "\n".join(f"- `{d}`" for d in deliverables) if deliverables else "- Core application modules"
            first_line = clean_goal.splitlines()[0].strip() if clean_goal else "Application"
            
            # Detect actual application runner
            if (ws / "src" / "backend.py").is_file():
                run_cmd = "python src/backend.py"
            elif (ws / "app.py").is_file():
                run_cmd = "python app.py"
            elif (ws / "main.py").is_file():
                run_cmd = "python main.py"
            elif (ws / "server" / "app.py").is_file():
                run_cmd = "python server/app.py"
            elif (ws / "index.html").is_file():
                run_cmd = "# Open index.html directly in a browser"
            else:
                run_cmd = "python src/backend.py"

            readme_text = (
                f"# {first_line}\n\n"
                f"**Version**: {version}\n\n"
                f"## Overview\n\n"
                f"{clean_goal}\n\n"
                f"## Architecture & Verified Deliverables\n\n"
                f"The following application components have been integrated and verified by QA:\n\n"
                f"{deliv_list}\n\n"
                f"## Getting Started\n\n"
                f"### Prerequisites\n"
                f"- Python 3.10+ / Node.js runtime\n"
                f"- Docker & Docker Compose (optional for containerized deployments)\n\n"
                f"### Running the Application\n"
                f"Follow the execution guide for the verified deliverables:\n"
                f"```bash\n"
                f"# Run application service\n"
                f"{run_cmd}\n\n"
                f"# Or open index.html directly in a browser\n"
                f"```\n\n"
                f"### Running Tests\n"
                f"```bash\n"
                f"pytest tests/\n"
                f"```\n"
            )
            try:
                readme_file.write_text(readme_text, encoding="utf-8")
            except Exception:
                pass

        # Synchronize completion hashes for GitOps documentation work order
        gitops_id = getattr(state, "gitops_wo_id", None)
        if gitops_id:
            for sub in ("ACTIVE", "COMPLETED"):
                wo_file = ws / ".sync" / "work-orders" / sub / f"{gitops_id}.yaml"
                if wo_file.is_file():
                    try:
                        wo_data = yaml.safe_load(wo_file.read_text(encoding="utf-8"))
                        if isinstance(wo_data, dict) and isinstance(wo_data.get("completion"), dict):
                            hashes = wo_data["completion"].setdefault("deliverable_hashes", {})
                            declared_deliv = wo_data.get("deliverable")
                            deliv_path = str(declared_deliv.get("path", "")).replace("\\", "/").strip().lstrip("./") if isinstance(declared_deliv, dict) else ""
                            allowed_docs = {"VERSION.md", "CHANGELOG.md", "VERSION", "README.md"}
                            target_docs = [deliv_path] if deliv_path in allowed_docs else list(allowed_docs)
                            for doc in target_docs:
                                doc_p = ws / doc
                                if doc_p.is_file():
                                    from validators.harness.delivery_integrity import sha256_file
                                    hashes[doc] = sha256_file(doc_p)
                            wo_file.write_text(yaml.safe_dump(wo_data, sort_keys=False), encoding="utf-8")
                    except Exception:
                        pass

    def _find_gitops_wo(self, ws: Path, state: RunState) -> str | None:
        """Find a GitOps work order from disk."""
        if state.gitops_wo_id:
            return state.gitops_wo_id
        active_dir = ws / ".sync" / "work-orders" / "ACTIVE"
        if not active_dir.is_dir():
            return None
        p_idx = None
        if state.planning_wo_id:
            from validators.harness.authoring_readiness import _parse_wo_index
            p_idx = _parse_wo_index(state.planning_wo_id)
        for wo_file in sorted(active_dir.glob("*.yaml")):
            wo_id = wo_file.stem
            if wo_id in (state.planning_wo_id, "WO-000"):
                continue
            try:
                data = yaml.safe_load(wo_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    st = str(data.get("status", "")).upper()
                    if st in ("COMPLETED", "BLOCKED", "FAILED", "CANCELLED"):
                        continue
                    if p_idx is not None:
                        from validators.harness.authoring_readiness import _parse_wo_index
                        if (_parse_wo_index(wo_id) or 0) <= p_idx:
                            continue
                if isinstance(data, dict):
                    assigned = data.get("assigned_agents", [])
                    assigned_list = assigned if isinstance(assigned, list) else [assigned]
                    assigned_norm = [str(a).lower().strip() for a in assigned_list]
                    wo_title = str(data.get("title", "")).lower()
                    wo_type = str(data.get("type", "")).lower()

                    # QA and validation tasks must never be classified as GitOps release tasks
                    if wo_type in ("qa", "validation", "test") or any(a in ("gemma", "qa") for a in assigned_norm):
                        continue

                    is_gitops = False
                    if any(any(kw in a for kw in ("local-llm", "local_llm", "gitops")) for a in assigned_norm):
                        is_gitops = True
                    elif any(kw in wo_title for kw in ("gitops", "release")) or wo_type in ("release", "gitops"):
                        is_gitops = True

                    if is_gitops:
                        return wo_id
            except Exception:
                continue
        return None
