"""Work-order dispatch, worker retry, QA gate handling and operation tracking during EXECUTING.

Part of the :mod:`validators.kernel.daemon.supervisor` package.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from validators.clock import now as _now

from .attempts import (
    AttemptStatus,
    BudgetKey,
    FailureClass,
    RetryContext,
    RetryOutcome,
    classify_failure,
    compute_input_fingerprint,
    evaluate_retry_budget,
    record_deferral,
    start_attempt,
)
from .dependencies import (
    DependencyResult,
    DependencyStatus,
    evaluate_dependencies,
)
from .models import (
    _OPERATION_TERMINAL,
    EXIT_BUDGET_EXHAUSTED,
    EXIT_RETRIES_EXHAUSTED,
    GOVERNANCE_FAILURE_CODES,
    TRANSIENT_RETRYABLE_CODES,
    AdvanceResult,
    BudgetExhaustedError,
    OperationContentionError,
    Phase,
    RunState,
)
from .release import (
    archive_blocked_work_orders,
    _current_contract_revision,
    archive_completed_work_orders,
    completion_record_for,
    hash_deliverable_path,
)

logger = logging.getLogger("stackmind.supervisor")

# Exception types whose failed dispatch is a transient provider/network problem:
# the same input may succeed once the previous operation is terminal.
_TRANSIENT_DISPATCH_ERRORS: tuple[type[BaseException], ...] = (
    ConnectionError,
    TimeoutError,
    InterruptedError,
)


def _is_schema_validation_error(exc: BaseException) -> bool:
    """True for contract/schema validation failures (jsonschema or pydantic)."""
    for cls in type(exc).__mro__:
        if cls.__name__ == "ValidationError" and cls.__module__.split(".")[0] in {
            "jsonschema",
            "pydantic",
        }:
            return True
    return False

# ── Worker briefing contract ──────────────────────────────────────────────
# A brief is any file the supervisor injects into a worker's dispatch prompt.
# The producer (validators/kernel/tools.py ``delegate_task``) writes
# ``{ts}_{actor}_delegation.md`` into the target agent's inbox; QA writes
# verdict/review reports. Both sides must agree on where briefs live and how
# they are named, so the contract is defined once, here, and shared.
WORKER_BRIEF_NAME_KEYWORDS = ("verdict", "review", "delegation")
# Only these names carry a verdict, so only these are allowed to set a work
# order's QA status. A delegation notice is a briefing, not a judgement.
WORKER_VERDICT_NAME_KEYWORDS = ("verdict", "review")


def worker_brief_dirs(ws: Path) -> list[Path]:
    """Inbox/review locations that may hold a brief for a work order's worker."""
    return [
        ws / ".sync" / "inbox" / "claude",
        ws / ".sync" / "inbox" / "claude" / "_read",
        ws / ".sync" / "inbox" / "codex",
        ws / ".sync" / "inbox" / "gemini",
        ws / ".sync" / "reviews",
        ws / ".sync" / "reviews" / "qa",
        ws / ".sync" / "qa" / "verdicts",
    ]


def _is_verdict_file(p: Path) -> bool:
    """True if file is an authoritative QA verdict or review document."""
    name_lower = p.name.lower()
    if any(k in name_lower for k in ("-stale-", "-invalidated-", "-superseded-", "-rejected-")):
        return False
    if any(k in name_lower for k in WORKER_VERDICT_NAME_KEYWORDS):
        return True
    parts_lower = [part.lower() for part in p.parts]
    if any(k in parts_lower for k in ("reviews", "verdicts", "qa")) and p.suffix.lower() in (".md", ".json"):
        return True
    return False


def _format_json_qa_verdict(v: dict[str, Any]) -> str:
    """Format structured QA verdict JSON into human-readable Markdown feedback."""
    wo_id = v.get("work_order_id", "Unknown")
    verdict = v.get("verdict", "FAIL")
    reviewer = v.get("reviewer", "qa")
    lines = [
        f"# QA Review Verdict: {verdict}",
        f"**Work Order:** {wo_id} | **Reviewer:** {reviewer}",
        "",
    ]
    summary = v.get("summary") or v.get("detail")
    if summary:
        lines.extend([f"**Summary:** {summary}", ""])

    findings = v.get("findings") or []
    if findings:
        lines.append("## Findings")
        for f in findings:
            if isinstance(f, dict):
                sev = f.get("severity", "issue")
                detail = f.get("detail", "")
                repro = f.get("reproduce")
                repro_str = f" (Repro: `{repro}`)" if repro else ""
                lines.append(f"- [{sev}] {detail}{repro_str}")
            else:
                lines.append(f"- {f}")
        lines.append("")

    criteria = v.get("criteria") or []
    failing_criteria = [c for c in criteria if isinstance(c, dict) and str(c.get("outcome", "")).upper() == "FAIL"]
    if failing_criteria:
        lines.append("## Failing Criteria")
        for c in failing_criteria:
            cid = c.get("id", "")
            desc = c.get("description", "")
            ev = c.get("evidence", "")
            ev_str = f" — {ev}" if ev else ""
            lines.append(f"- **{cid}**: {desc}{ev_str}")
        lines.append("")

    req_actions = v.get("required_actions") or []
    if req_actions:
        lines.append("## Required Corrective Actions")
        for a in req_actions:
            lines.append(f"- {a}")
        lines.append("")

    evidence = v.get("evidence") or []
    failing_ev = [e for e in evidence if isinstance(e, dict) and not e.get("passed", True)]
    if failing_ev:
        lines.append("## Test Evidence")
        for e in failing_ev:
            cmd = e.get("command") or e.get("kind", "evidence")
            res = e.get("result", "")
            lines.append(f"- `{cmd}`: {res}")
        lines.append("")

    return "\n".join(lines).strip()


def worker_brief_candidates(ws: Path) -> list[Path]:
    """All brief files in the workspace, most authoritative first.

    A QA verdict/review is derived from executing the deliverable, so it
    outranks a hand-written delegation notice even when the notice is newer.
    Within each class the newest file wins.
    """
    candidates: list[Path] = []
    seen: set[Path] = set()
    for d in worker_brief_dirs(ws):
        if not d.is_dir():
            continue
        is_review_dir = any(k in [part.lower() for part in d.parts] for k in ("reviews", "verdicts", "qa"))
        for f in d.iterdir():
            if not f.is_file() or f in seen:
                continue
            if is_review_dir and f.suffix.lower() in (".md", ".json"):
                candidates.append(f)
                seen.add(f)
            elif any(k in f.name.lower() for k in WORKER_BRIEF_NAME_KEYWORDS):
                candidates.append(f)
                seen.add(f)

    def _rank(p: Path) -> tuple[int, float]:
        is_verdict = _is_verdict_file(p)
        return (0 if is_verdict else 1, -p.stat().st_mtime if p.exists() else 0.0)

    candidates.sort(key=_rank)
    return candidates


class _ExecutionMixin:
    """Work-order dispatch, worker retry, QA gate handling and operation tracking during EXECUTING."""

    def _poll_dependency_escalation(self, state: RunState, ws: Path) -> AdvanceResult | None:
        """Resolve an active dependency-escalation turn; None means keep executing."""
        esc_op = self._get_operation(state.dependency_escalation_op_id)
        if esc_op is None:
            state.dependency_escalation_op_id = None
            state.dependency_escalation_wo_id = None
            return None
        esc_status = str(esc_op.get("status", "")).upper()
        if esc_status not in _OPERATION_TERMINAL:
            return AdvanceResult.WAITING_FOR_OPERATION

        esc_result = esc_op.get("result", {}) or {}
        esc_run_status = str(esc_result.get("status", "")).lower()
        target_wo = state.dependency_escalation_wo_id
        state.dependency_escalation_op_id = None
        state.dependency_escalation_wo_id = None

        if esc_status == "COMPLETED" or esc_run_status == "completed":
            if target_wo:
                if target_wo in state.blocked_wo_ids:
                    state.blocked_wo_ids.remove(target_wo)
                self._mark_wo_status_on_disk(ws, target_wo, "ACTIVE", clear_error=True)
            state.error = None
        else:
            err_detail = esc_result.get("error") or esc_result.get("reason") or "turn failed"
            state.error = f"Architecture escalation failed to resolve dependency for {target_wo}: {err_detail}"
            logger.warning(
                "Architecture dependency escalation failed for %s (%s); escalating to autonomous recovery decision",
                target_wo,
                err_detail,
            )
            if target_wo:
                self.escalate_wo_to_recovery(state, target_wo, reason=state.error)
                self._transition(state, Phase.ARCHITECT_RECOVERY_DECISION)
                return AdvanceResult.TRANSITIONED
            self._transition(state, Phase.BLOCKED)
            return AdvanceResult.BLOCKED
        return None

    def _handle_blocked_wo(
        self, state: RunState, ws: Path, wo_id: str, op: dict[str, Any], result: dict[str, Any],
    ) -> AdvanceResult | None:
        """Route a BLOCKED worker operation.

        Returns the AdvanceResult to hand back to the caller, or None when a
        transient-failure retry turn was dispatched and execution should continue.
        """
        blockers = result.get("blockers") or []
        blocker_text = " ".join(str(b) for b in blockers) if isinstance(blockers, list) else str(blockers)
        summary_text = str(result.get("summary") or "")
        raw_error = str(result.get("error") or "")
        raw_reason = str(result.get("reason") or "")

        # Durable evidence packet from the harness contract gate, if present.
        evidence = result.get("failure") if isinstance(result.get("failure"), dict) else None
        if evidence and evidence.get("failure_code"):
            packet = dict(evidence)
            packet.setdefault("work_order_id", wo_id)
            packet.setdefault("operation_id", op.get("operation_id"))
            state.worker_blockers[wo_id] = packet

        # One canonical message; the raw fields stay nested in the
        # evidence packet and operation result instead of being joined
        # into repeated display strings.
        evidence_msg = str(evidence.get("canonical_message")) if evidence else ""
        detailed_parts = [p for p in (raw_error, raw_reason, blocker_text, summary_text) if p and p.strip().lower() != "blocked"]
        err_msg = (
            evidence_msg
            or (detailed_parts[0] if detailed_parts else "")
            or raw_error or raw_reason or "governance gate blocked"
        )

        # Verification-dimension failures (outcome_verified / scope_verified)
        # block without a contract-gate evidence packet.  Synthesize one so the
        # classification below treats them as bounded transient failures and
        # escalates to the Architect recovery decision on budget exhaustion
        # instead of hard-blocking the whole run.
        if evidence is None and "verification gate failed" in err_msg.lower():
            code = "OUTCOME_NOT_VERIFIED"
            if "code_verified" in err_msg.lower():
                code = "CODE_NOT_VERIFIED"
            elif "state_verified" in err_msg.lower():
                code = "STATE_NOT_VERIFIED"
            elif "security_verified" in err_msg.lower():
                code = "SECURITY_NOT_VERIFIED"
            evidence = {
                "failure_code": code,
                "work_order_id": wo_id,
                "operation_id": op.get("operation_id"),
                "canonical_message": err_msg,
                "scope_evidence": result.get("scope_evidence") or {},
                "contract_revision": state.contract_revisions.get(wo_id, 1),
                "contract_hash": self._sha256_file(ws / ".sync" / "contracts" / f"{wo_id}.yaml"),
            }
            result["failure"] = evidence
            state.worker_blockers[wo_id] = dict(evidence)
        elif evidence is None or not evidence.get("failure_code"):
            code = "WORKER_BLOCKED"
            err_lower = err_msg.lower()
            raw_lower = (raw_reason or raw_error or "").lower()
            if any(k in err_lower or k in raw_lower for k in ("permission denied", "outside assigned scope", "permissionerror")):
                code = "CONTRACT_SCOPE_DENIED"
            elif "verification gate failed" in err_lower or "outcome_verified" in err_lower:
                code = "OUTCOME_NOT_VERIFIED"
            elif "loop" in err_lower or "halted" in err_lower or "noprogresslooperror" in err_lower:
                code = "LOOP_GUARD_TRIPPED"
            elif "pytest" in err_lower or "test" in err_lower:
                code = "TEST_EXECUTION_FAILED"
            elif "modulenotfounderror" in err_lower or "importerror" in err_lower or "dependency" in err_lower:
                code = "DEPENDENCY_ERROR"
            elif "decision validation failed" in err_lower or "invalid harness output" in err_lower:
                code = "HARNESS_DECISION_INVALID"
            evidence = {
                "failure_code": code,
                "work_order_id": wo_id,
                "operation_id": op.get("operation_id"),
                "canonical_message": err_msg,
                "scope_evidence": result.get("scope_evidence") or {},
                "raw_reason": raw_reason or raw_error or err_msg,
                "contract_revision": state.contract_revisions.get(wo_id, 1),
                "contract_hash": self._sha256_file(ws / ".sync" / "contracts" / f"{wo_id}.yaml"),
            }
            result["failure"] = evidence
            state.worker_blockers[wo_id] = dict(evidence)

        # A QA turn that blocks on failing tests is usually a legitimate defect
        # finding against another work order's deliverable, not a QA failure:
        # the QA contract forbids fixing application code, so retrying QA on
        # the same failing suite can only trip the loop guard again. Route the
        # defect back to the developer who owns the failing deliverable.
        failure_code = str(evidence.get("failure_code")) if evidence else ""
        sec_events = (
            list(result.get("security_events") or [])
            or list((evidence or {}).get("security_events") or [])
        )
        is_security_probe = bool(
            failure_code == "SECURITY_BOUNDARY_PROBE"
            or result.get("security_boundary_probe")
            or sec_events
        )
        if not is_security_probe:
            try:
                from validators.kernel.incidents import get_recent_incidents, should_trip_human_alert
                recent_incs = get_recent_incidents(ws, limit=5)
                op_id_cur = str(op.get("operation_id") or "")
                matching_high = [
                    inc for inc in recent_incs
                    if should_trip_human_alert([inc]) and (not op_id_cur or str(inc.get("operation_id") or op_id_cur) == op_id_cur)
                ]
                # Check persisted security_events ledger matching this operation or recent high probes
                if matching_high and "boundary" in err_msg.lower():
                    is_security_probe = True
                    sec_events = matching_high
            except Exception:
                pass
        if is_security_probe:
            events = getattr(self, "events", getattr(getattr(self, "manager", None), "events", None))
            if events is not None:
                events.publish(
                    "security.boundary_probe",
                    state.session_id,
                    run_id=state.run_id,
                    work_order_id=wo_id,
                    operation_id=op.get("operation_id"),
                    reason=err_msg,
                    incidents=sec_events,
                )
            state.worker_blockers[wo_id] = {
                "failure_code": "SECURITY_BOUNDARY_PROBE",
                "work_order_id": wo_id,
                "operation_id": op.get("operation_id"),
                "canonical_message": err_msg or "High-severity security boundary probe triggered WAITING_FOR_HUMAN",
                "security_events": sec_events,
            }
            state.error = f"Security boundary probe detected on {wo_id}: {err_msg}"
            state.exit_code = 3
            self._transition(state, Phase.WAITING_FOR_HUMAN)
            return AdvanceResult.WAITING_FOR_HUMAN

        if (
            self._agent_for_wo(wo_id, ws) == "gemma"
            and failure_code not in GOVERNANCE_FAILURE_CODES
        ):
            routed = self._route_qa_defect_to_developers(
                state, ws, wo_id, op, err_msg, blocker_text,
            )
            if routed is not None:
                return routed

        # Route verified governance failures to an Architect recovery
        # decision — never to an automatic same-contract worker retry.
        # Transient failures keep the bounded auto-retry path until the
        # retry budget is exhausted, then also escalate to the Architect.
        transient_exhausted = (
            (failure_code in TRANSIENT_RETRYABLE_CODES or bool(failure_code))
            and state.retry_counts.get(wo_id, 0) >= state.max_retries
        )
        if failure_code in GOVERNANCE_FAILURE_CODES or transient_exhausted:
            attempts = state.recovery_attempts.get(wo_id, 0)
            decision = evaluate_retry_budget(
                state,
                RetryContext(
                    budget=BudgetKey.ARCHITECT_RECOVERY,
                    scope=wo_id,
                    failure_class=FailureClass.RECOVERY_REQUIRED,
                    failure_code=failure_code or None,
                ),
            )
            if decision.outcome is RetryOutcome.BUDGET_EXHAUSTED:
                state.error = (
                    f"Work order {wo_id} blocked: {err_msg} — recovery decision "
                    f"attempts exhausted ({attempts}/{state.max_retries})"
                )
                self._transition(state, Phase.BLOCKED)
                return AdvanceResult.BLOCKED
            state.recovery_attempts[wo_id] = attempts + 1
            start_attempt(
                state,
                subsystem="recovery",
                action="escalate_recovery",
                budget_key=BudgetKey.ARCHITECT_RECOVERY,
                scope=wo_id,
                work_order_id=wo_id,
                status=AttemptStatus.ESCALATED,
                failure_class=FailureClass.RECOVERY_REQUIRED,
                failure_code=failure_code or None,
                attempt_number=attempts + 1,
                consume=False,
            )
            state.recovery_wo_id = wo_id
            recovery_op = self._dispatch_recovery_decision(state, ws, wo_id)
            if recovery_op is not None:
                state.recovery_decision_operation_id = recovery_op.get("operation_id")
                self._transition(state, Phase.ARCHITECT_RECOVERY_DECISION)
                return AdvanceResult.WAITING_FOR_OPERATION
            state.error = (
                f"Work order {wo_id} blocked: {err_msg} — recovery decision turn "
                f"could not be dispatched"
            )
            self._transition(state, Phase.BLOCKED)
            return AdvanceResult.BLOCKED

        # Check if this blockage is caused by an undeclared third-party dependency
        dep_info = self._parse_undeclared_dependency_error(err_msg, result)
        if dep_info:
            # If the specialist worker's contract permits writing dependency manifests,
            # this is a transient authoring omission. Nudge the worker directly with the
            # exact requirement instead of halting or escalating to Architecture.
            if dep_info.get("manifest_permitted") is True:
                retries = state.retry_counts.get(wo_id, 0)
                retry_decision = evaluate_retry_budget(
                    state,
                    RetryContext(
                        budget=BudgetKey.WORKER_TASK,
                        scope=wo_id,
                        failure_class=FailureClass.TRANSIENT,
                        failure_code=failure_code or "DEPENDENCY_ERROR",
                    ),
                )
                if retries < state.max_retries and retry_decision.allowed:
                    state.retry_counts[wo_id] = retries + 1
                    op_id = op.get("operation_id")
                    if op_id and op_id not in state.ignored_operation_ids:
                        state.ignored_operation_ids.append(str(op_id))
                    if wo_id in state.blocked_wo_ids:
                        state.blocked_wo_ids.remove(wo_id)
                    self._mark_wo_status_on_disk(ws, wo_id, "ACTIVE", clear_error=True)
                    state.error = None
                    agent = self._agent_for_wo(wo_id, ws)
                    modules = dep_info.get("modules") or []
                    modules_str = ", ".join(modules) if modules else "the imported external module(s)"
                    deliv = dep_info.get("deliverable") or self._get_wo_deliverable_path(wo_id, ws) or "your deliverable"
                    nudge = (
                        f"Retry work order {wo_id} (attempt {retries + 2}): Your deliverable '{deliv}' imports external module(s) [{modules_str}], "
                        f"but no dependency manifest was found in the project. Your contract explicitly permits writing dependency manifests. "
                        f"You MUST use write_file to create requirements.txt (or pyproject.toml / package.json) declaring these dependencies, "
                        f"alongside '{deliv}'."
                    )
                    try:
                        self.manager.start_turn(
                            state.session_id,
                            nudge,
                            role=self._role_for_agent(agent),
                            agent_id=agent,
                            work_order_id=wo_id,
                        )
                        return None  # retry dispatched — keep executing
                    except OperationContentionError:
                        state.retry_counts[wo_id] = retries
                        raise
                    except Exception as e:
                        logger.error(f"Failed to retry {wo_id} for manifest: {e}", exc_info=True)

            esc_retries = state.dependency_escalation_retries.get(wo_id, 0)
            if esc_retries < state.max_retries:
                state.dependency_escalation_retries[wo_id] = esc_retries + 1

                # Ignore the blocked worker operation so it won't re-block the supervisor
                op_id = op.get("operation_id")
                if op_id and op_id not in state.ignored_operation_ids:
                    state.ignored_operation_ids.append(str(op_id))

                esc_op = self._dispatch_dependency_escalation(state, wo_id, dep_info, ws)
                if esc_op:
                    state.dependency_escalation_op_id = esc_op.get("operation_id")
                    state.dependency_escalation_wo_id = wo_id
                    return AdvanceResult.WAITING_FOR_OPERATION
            else:
                state.error = (
                    f"Work order {wo_id} blocked: {err_msg} — dependency escalation "
                    f"retries exhausted ({esc_retries}/{state.max_retries})"
                )
                self.escalate_wo_to_recovery(state, wo_id, reason=state.error)
                self._transition(state, Phase.ARCHITECT_RECOVERY_DECISION)
                return AdvanceResult.TRANSITIONED

        # A turn that declared writes but produced none is a lazy model turn:
        # bounded retry with an explicit write instruction instead of a
        # terminal block. (The block's scope_evidence carries declared vs
        # observed; observed == [] means no tool was ever invoked.)
        scope_evidence = result.get("scope_evidence") if isinstance(result.get("scope_evidence"), dict) else None
        if scope_evidence and scope_evidence.get("observed") == []:
            retries = state.retry_counts.get(wo_id, 0)
            retry_decision = evaluate_retry_budget(
                state,
                RetryContext(
                    budget=BudgetKey.WORKER_TASK,
                    scope=wo_id,
                    failure_class=FailureClass.TRANSIENT,
                    failure_code=failure_code or None,
                ),
            )
            if retries < state.max_retries and retry_decision.allowed:
                state.retry_counts[wo_id] = retries + 1
                op_id = op.get("operation_id")
                if op_id and op_id not in state.ignored_operation_ids:
                    state.ignored_operation_ids.append(str(op_id))
                if wo_id in state.blocked_wo_ids:
                    state.blocked_wo_ids.remove(wo_id)
                self._mark_wo_status_on_disk(ws, wo_id, "ACTIVE", clear_error=True)
                state.error = None
                agent = self._agent_for_wo(wo_id, ws)
                declared = list(scope_evidence.get("declared") or [])
                deliv_path = self._get_wo_deliverable_path(wo_id, ws) or (declared[0] if declared else "the declared deliverable")
                deliv_path = ((deliv_path if not (agent == "codex" and deliv_path and any(str(deliv_path).endswith(ext) for ext in (".html", ".htm", ".css"))) else ("package.json" if (ws / "package.json").is_file() else "src/backend.py")
                )
                # check role deliverable compatibility
                    # disambiguate backend deliverable
                )
                if agent == "gemma":
                    nudge = (
                        f"QA work order {wo_id} (attempt {retries + 2}): your previous turn "
                        f"declared '{deliv_path}' but invoked NO tools, so nothing was written. "
                        f"You MUST invoke the write_file tool to create '{deliv_path}' with the "
                        f"full test-suite content, then execute it end-to-end with the run_tests "
                        f"tool (pytest), run the run_security_scan tool over the deliverables, and "
                        f"only then return your final decision declaring the suite in modified_files."
                    )
                else:
                    nudge = (
                        f"Retry work order {wo_id} (attempt {retries + 2}): your previous turn declared {declared} but invoked NO tools, so nothing was written. Your assigned deliverable is '{deliv_path}'. "
                        f"You MUST invoke the write_file tool to create or update '{deliv_path}' with complete content. "
                        f"Stay strictly within your role ({self._role_for_agent(agent)}) "
                        f"and do NOT modify files belonging to peer work orders."
                    )
                try:
                    self.manager.start_turn(
                        state.session_id,
                        nudge,
                        role=self._role_for_agent(agent),
                        agent_id=agent,
                        work_order_id=wo_id,
                    )
                except OperationContentionError:
                    # Parallel sibling turns share the session: the nudge cannot
                    # start while a sibling operation is running.  Roll the
                    # retry budget back and let advance() wait — the work order
                    # stays ACTIVE and is re-dispatched once the session frees,
                    # without consuming retry budget on a turn that never ran.
                    state.retry_counts[wo_id] = retries
                    slot_op_id = (
                        self._resolve_slot_owner_op_id(state)
                        if hasattr(self, "_resolve_slot_owner_op_id")
                        else op.get("operation_id")
                    )
                    record_deferral(
                        state,
                        subsystem="dispatch",
                        action="nudge_retry",
                        deferral=FailureClass.CONTENTION,
                        budget_key=BudgetKey.WORKER_TASK,
                        scope=wo_id,
                        operation_id=slot_op_id or op.get("operation_id"),
                        work_order_id=wo_id,
                        reason="sibling turn active; retry budget rolled back, not consumed",
                    )
                    raise
                except Exception as e:
                    logger.error(f"Failed to nudge-retry {wo_id}: {e}", exc_info=True)
                return None  # retry dispatched — keep executing

        # Check if this blockage is a transient outcome_verified, unwritten deliverable, or tool loop halt
        err_lower = err_msg.lower()
        is_transient_blockage = (
            "outcome_verified" in err_lower
            or "security_verified" in err_lower
            or "state_verified" in err_lower
            or ("code_verified" in err_lower and "scope_verified" not in err_lower)
            or "declared deliverable" in err_lower
            or "unfulfilled deliverable" in err_lower
            or "governed tool loop halted" in err_lower
            or "pathological loop" in err_lower
            or "tool loop exhausted" in err_lower
            or "consecutive tool failures" in err_lower
            or "timed out" in err_lower
            or "noprogresslooperror" in err_lower
            or "loop guard" in err_lower
            or "execution error" in err_lower
            or "test" in err_lower
            or "process_status" in err_lower
            or "process_output" in err_lower
            or "modulenotfounderror" in err_lower
            or "importerror" in err_lower
            or "decision validation failed" in err_lower
            or "invalid harness output" in err_lower
            or "harness decision validation failed" in err_lower
            or "release_target is required" in err_lower
        )
        if is_transient_blockage:
            retries = state.retry_counts.get(wo_id, 0)
            retry_decision = evaluate_retry_budget(
                state,
                RetryContext(
                    budget=BudgetKey.WORKER_TASK,
                    scope=wo_id,
                    failure_class=FailureClass.TRANSIENT,
                    failure_code=failure_code or None,
                ),
            )
            if retries < state.max_retries and retry_decision.allowed:
                state.retry_counts[wo_id] = retries + 1
                start_attempt(
                    state,
                    subsystem="worker",
                    action="transient_retry",
                    budget_key=BudgetKey.WORKER_TASK,
                    scope=wo_id,
                    work_order_id=wo_id,
                    operation_id=op.get("operation_id"),
                    attempt_number=retries + 1,
                    status=AttemptStatus.STARTED,
                    failure_class=FailureClass.TRANSIENT,
                    failure_code=failure_code or None,
                    consume=False,
                )
                op_id = op.get("operation_id")
                if op_id and op_id not in state.ignored_operation_ids:
                    state.ignored_operation_ids.append(str(op_id))
                if wo_id in state.blocked_wo_ids:
                    state.blocked_wo_ids.remove(wo_id)
                self._mark_wo_status_on_disk(ws, wo_id, "ACTIVE", clear_error=True)
                state.error = None
                agent = self._agent_for_wo(wo_id, ws)
                deliv_path = self._get_wo_deliverable_path(wo_id, ws)
                # check role deliverable compatibility
                    # disambiguate backend deliverable
                target_str = f" '{deliv_path}'" if deliv_path else ""
                # Targeted feedback: the scope evidence tells the model exactly
                # which declarations were not written — a blind "author the
                # deliverable" retry converges poorly with small local models.
                evidence_lines = ""
                if isinstance(scope_evidence, dict):
                    declared_list = sorted(scope_evidence.get("declared") or [])
                    observed_list = sorted(scope_evidence.get("observed") or [])
                    mismatch_reason = scope_evidence.get("mismatch_reason")
                    evidence_lines = (
                        f" You declared these files: {declared_list}. "
                        f"You actually wrote: {observed_list}."
                    )
                    if mismatch_reason:
                        evidence_lines += f" Mismatch: {mismatch_reason}."
                try:
                    self.manager.start_turn(
                        state.session_id,
                        (
                            f"Retry work order {wo_id}: previous attempt failed or halted ({err_msg})."
                            f"{evidence_lines} "
                            + (
                                " CRITICAL FIX: Remote image URLs returned 404. Do NOT guess Unsplash/external URLs; use inline SVGs, CSS placeholder containers, or local assets."
                                if ("Remote media asset does not exist" in str(err_msg) or "404 Not Found" in str(err_msg))
                                else ""
                            )
                            + (
                                " CRITICAL FIX: Remove prohibited 'stackmind' references from product files (README, CHANGELOG)."
                                if "Clean delivery gate failed" in str(err_msg)
                                else ""
                            )
                            + " "
                            f"You MUST resolve any reported issues, invoke write_file to author the deliverable{target_str} "
                            "at EXACTLY that path — no renamed or extra-nested folders — and "
                            "declare in modified_files ONLY files you actually wrote with "
                            f"write_file this turn (attempt {retries + 2})"
                        ),
                        role=self._role_for_agent(agent),
                        agent_id=agent,
                        work_order_id=wo_id,
                    )
                    return None
                except OperationContentionError:
                    # Parallel sibling turns share the session: roll the retry
                    # budget back and let advance() wait — the work order stays
                    # ACTIVE and is re-dispatched once the session frees.
                    state.retry_counts[wo_id] = retries
                    slot_op_id = (
                        self._resolve_slot_owner_op_id(state)
                        if hasattr(self, "_resolve_slot_owner_op_id")
                        else op.get("operation_id")
                    )
                    record_deferral(
                        state,
                        subsystem="worker",
                        action="transient_retry",
                        deferral=FailureClass.CONTENTION,
                        budget_key=BudgetKey.WORKER_TASK,
                        scope=wo_id,
                        operation_id=slot_op_id or op.get("operation_id"),
                        work_order_id=wo_id,
                        reason="sibling turn active; retry budget rolled back, not consumed",
                    )
                    raise
                except Exception as e:
                    logger.error(f"Failed to retry {wo_id}: {e}", exc_info=True)

        if wo_id not in state.blocked_wo_ids:
            state.blocked_wo_ids.append(wo_id)
        state.error = f"Work order {wo_id} blocked: {err_msg}"
        attempts = state.recovery_attempts.get(wo_id, 0)
        if attempts < state.max_retries:
            logger.info("Autonomous recovery escalation for blocked work order %s: %s", wo_id, err_msg)
            self.escalate_wo_to_recovery(state, wo_id, reason=err_msg)
            self._transition(state, Phase.ARCHITECT_RECOVERY_DECISION)
            return AdvanceResult.TRANSITIONED
        self._transition(state, Phase.BLOCKED)
        return AdvanceResult.BLOCKED

    def _dispatch_block_reason(self, state: RunState, wo_id: str) -> str | None:
        """Authoritative reason a work order must not be dispatched right now.

        Recovery *history* (``recovery_attempts``) is deliberately not
        consulted: it bounds the recovery budget, it never decides dispatch
        eligibility.  Only live state — durable blockers, in-flight operations,
        escalation/QA waits — can hold a work order back.
        """
        if wo_id in state.blocked_by_escalation:
            return f"BLOCKED_BY_ESCALATION:{state.blocked_by_escalation[wo_id]}"
        if wo_id in state.blocked_wo_ids:
            return "WORK_ORDER_BLOCKED"
        terminal, reason = self._dispatch_failure_is_terminal(state, wo_id)
        if terminal:
            return reason or "DISPATCH_FAILED"
        if self._is_wo_running(state, wo_id):
            return "OPERATION_ACTIVE"
        if state.recovery_wo_id == wo_id:
            # Recovery is unresolved for this work order.  Every resolution path
            # (retry_unchanged, architect_fix repair, cancel, split) clears
            # `recovery_wo_id` through `_clear_worker_blocker`, so this is a
            # live blocker rather than a permanent one.
            return "RECOVERY_IN_PROGRESS"
        return None

    def _classify_dispatch_failure(self, exc: BaseException) -> dict[str, Any]:
        """Classify a dispatch exception by *type* into a required behaviour.

        Dispatch happens before an operation exists, so harness evidence
        packets are unavailable.  ``retryable`` is derived from exception type
        only — never from error-message substring matching.
        """
        code = "DISPATCH_FAILED_UNKNOWN"
        retryable = False
        human_required = True
        resolution = (
            "Inspect the recorded diagnostic evidence, correct the dispatch "
            "precondition, then resume with an explicit human decision"
        )

        if isinstance(exc, OperationContentionError):
            code = "OPERATION_CONTENTION"
            retryable = True
            human_required = False
            resolution = (
                "Wait for the existing active operation to reach a terminal "
                "state, then redispatch (consumes no retry)"
            )
        elif isinstance(exc, BudgetExhaustedError):
            code = "BUDGET_EXHAUSTED"
            resolution = "Grant additional turn budget through an authorized human resume"
        elif isinstance(exc, PermissionError):
            code = "PERMISSION_DENIED"
            resolution = (
                "Obtain authorization for the denied resource; never retry under "
                "the same unauthorized conditions"
            )
        elif isinstance(exc, (FileNotFoundError, KeyError)):
            code = "PROVIDER_CONFIG_MISSING"
            resolution = "Configure the missing provider/agent/contract artifact, then resume"
        elif _is_schema_validation_error(exc):
            code = "CONTRACT_INVALID"
            resolution = "Route to contract repair; an unchanged contract cannot succeed"
        elif isinstance(exc, _TRANSIENT_DISPATCH_ERRORS):
            code = "TRANSIENT_PROVIDER_FAILURE"
            retryable = True
            human_required = False
            resolution = "Bounded retry once the previous operation is terminal"
        elif isinstance(exc, (ValueError, TypeError)):
            code = "INVALID_DISPATCH_INPUT"
            resolution = "Route to input/contract repair; the same input cannot succeed"

        return {
            "code": code,
            "retryable": retryable,
            "human_required": human_required,
            "resolution": resolution,
            "exception_type": type(exc).__name__,
            "message": str(exc),
            "failure_class": classify_failure(code).value,
        }

    def _record_dispatch_failure(
        self, state: RunState, wo_id: str, exc: BaseException, *, phase: str,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Persist the classified dispatch failure before any state transition.

        Returns ``(record, classification)``.  The record keeps the exception
        type, message, phase, attempt count and a bounded history so the
        failure stays auditable across restart.
        """
        info = self._classify_dispatch_failure(exc)
        canonical_class = classify_failure(info["code"])
        rec = dict(state.dispatch_failures.get(wo_id) or {})
        rec["attempts"] = int(rec.get("attempts", 0)) + 1
        rec["failure_class"] = info["code"]
        rec["exception_type"] = info["exception_type"]
        rec["last_message"] = info["message"]
        rec["last_phase"] = phase
        rec["last_attempt_at"] = _now()
        rec["work_order_id"] = wo_id
        rec["retryable"] = bool(info["retryable"])
        rec["human_required"] = bool(info["human_required"])
        rec["resolution"] = info["resolution"]
        history = list(rec.get("history") or [])
        history.append(
            {
                "failure_class": info["code"],
                "exception_type": info["exception_type"],
                "message": info["message"],
                "phase": phase,
                "at": rec["last_attempt_at"],
            }
        )
        rec["history"] = history[-10:]
        rec["canonical_failure_class"] = canonical_class.value
        rec["input_fingerprint"] = compute_input_fingerprint(
            state, scope_kind="dispatch", wo_id=wo_id
        )
        state.dispatch_failures[wo_id] = rec
        # Ledger: this dispatch attempt failed with a canonical class.
        start_attempt(
            state,
            subsystem="dispatch",
            action="dispatch",
            budget_key=BudgetKey.DISPATCH,
            scope=wo_id,
            work_order_id=wo_id,
            status=AttemptStatus.FAILED,
            failure_class=canonical_class,
            failure_code=info["code"],
            input_fingerprint=rec["input_fingerprint"],
            metadata={
                "phase": phase,
                "exception_type": info["exception_type"],
                "attempts": rec["attempts"],
            },
            consume=False,
        )
        return rec, info

    def _dispatch_failure_is_terminal(
        self, state: RunState, wo_id: str,
    ) -> tuple[bool, str | None]:
        """Whether recorded dispatch failures have exhausted their route."""
        rec = state.dispatch_failures.get(wo_id) or {}
        if not rec:
            return False, None
        label = f"{rec.get('failure_class') or 'DISPATCH_FAILED'} for {wo_id}"
        if rec.get("human_required"):
            return True, f"{label}: {rec.get('last_message')} — {rec.get('resolution')}"
        if not rec.get("retryable"):
            return True, f"{label}: {rec.get('last_message')} — {rec.get('resolution')}"
        attempts = int(rec.get("attempts", 0))
        if attempts >= state.max_dispatch_attempts:
            return True, (
                f"{label}: dispatch attempts exhausted "
                f"({attempts}/{state.max_dispatch_attempts}) — {rec.get('resolution')}"
            )
        return False, None

    def _retry_worker(
        self,
        state: RunState,
        ws: Path,
        wo_id: str,
        make_prompt: Callable[[int, str], str],
        *,
        idempotency_key: str | None = None,
    ) -> bool:
        """Bounded worker retry: two-tier attempt and retry mechanism.

        Attempts count up to max_attempts (default 10). When attempts are exhausted,
        it counts as 1 retry (1/10 Retry) and resets attempts for the next retry round.
        Exhaustion of both attempts and retries marks the work order failed.
        """
        attempts = state.attempt_counts.get(wo_id, 0) + 1
        retries = state.retry_counts.get(wo_id, 0)

        # Authoritative policy consult before starting the next governed
        # worker attempt (SDP-FIX-008C-C).  The engine reads the same legacy
        # two-tier counters, so nothing is double-counted.
        policy_decision = evaluate_retry_budget(
            state,
            RetryContext(
                budget=BudgetKey.WORKER_TASK,
                scope=wo_id,
                failure_class=FailureClass.TRANSIENT,
            ),
        )
        if policy_decision.outcome is RetryOutcome.BUDGET_EXHAUSTED:
            state.failed_wo_ids.append(wo_id)
            return False

        if retries >= state.max_retries:
            state.failed_wo_ids.append(wo_id)
            return False

        if attempts > state.max_attempts:
            retries += 1
            state.retry_counts[wo_id] = retries
            attempts = 1
            if retries >= state.max_retries:
                state.failed_wo_ids.append(wo_id)
                return False
        elif attempts == state.max_attempts and retries == 0:
            retries = 1
            state.retry_counts[wo_id] = retries

        state.attempt_counts[wo_id] = attempts

        agent = self._agent_for_wo(wo_id, ws)
        turn_kwargs: dict[str, Any] = {
            "role": self._role_for_agent(agent),
            "agent_id": agent,
            "work_order_id": wo_id,
            "parent_operation_id": state.batch_operation_id,
            "attempt": attempts,
            "max_attempts": state.max_attempts,
            "retry": retries,
            "max_retries": state.max_retries,
        }
        if idempotency_key:
            try:
                sig = inspect.signature(self.manager.start_turn)
                if any(
                    p.kind == inspect.Parameter.VAR_KEYWORD or p_name == "idempotency_key"
                    for p_name, p in sig.parameters.items()
                ):
                    turn_kwargs["idempotency_key"] = idempotency_key
            except (TypeError, ValueError):
                pass
        self._last_dispatched_op_id = None
        try:
            op = self.manager.start_turn(
                state.session_id,
                make_prompt(attempts + 1, agent),
                **turn_kwargs,
            )
            # Attempt boundary reached: the worker turn actually started.
            op_id = op.get("operation_id") if isinstance(op, dict) else None
            self._last_dispatched_op_id = str(op_id) if op_id else None
            start_attempt(
                state,
                subsystem="worker",
                action="execute",
                budget_key=BudgetKey.WORKER_TASK,
                scope=wo_id,
                work_order_id=wo_id,
                operation_id=str(op_id) if op_id else None,
                attempt_number=attempts,
                metadata={"retry_round": retries},
                consume=False,
            )
        except OperationContentionError:
            state.attempt_counts[wo_id] = max(0, attempts - 1)
            slot_op_id = (
                self._resolve_slot_owner_op_id(state)
                if hasattr(self, "_resolve_slot_owner_op_id")
                else None
            )
            record_deferral(
                state,
                subsystem="worker",
                action="execute",
                deferral=FailureClass.CONTENTION,
                budget_key=BudgetKey.WORKER_TASK,
                scope=wo_id,
                operation_id=slot_op_id,
                work_order_id=wo_id,
                reason="sibling turn active; attempt rolled back, not consumed",
            )
            raise
        except Exception:
            state.failed_wo_ids.append(wo_id)
            return False
        return True

    def _close_batch_operation(self, state: RunState, status: str) -> None:
        batch_id = state.batch_operation_id
        if batch_id:
            if hasattr(self.manager, "complete_operation"):
                try:
                    self.manager.complete_operation(operation_id=batch_id, status=status)
                except Exception:
                    try:
                        self.manager.complete_operation(operation_id=batch_id, status="FAILED")
                    except Exception:
                        pass
            if hasattr(self.manager, "_sessions"):
                sess = getattr(self.manager, "_sessions", {}).get(state.session_id)
                if sess and sess.get("active_operation") == batch_id:
                    sess["active_operation"] = None
            state.batch_operation_id = None

    # ── Authoring readiness & architect recovery helpers ──────────────

    def _worker_dispatch_prompt(self, state: RunState, wo_id: str, ws: Path) -> str:
        """Build the worker dispatch prompt.

        QA workers get explicit author→execute→verdict instructions so a QA
        turn cannot be satisfied by a bare sign-off: the declared test suite
        must be written and actually executed end-to-end.
        """
        agent = self._agent_for_wo(wo_id, ws)
        deliv_path = self._get_wo_deliverable_path(wo_id, ws)
        if agent == "gemma" and deliv_path:
            import sys
            from validators.harness import review_gate
            wo_data = review_gate.load_wo(ws, wo_id)
            criteria = wo_data.get("acceptance_criteria") or wo_data.get("test_plan") or []
            criteria_str = "\n".join(f"- {c}" for c in criteria) if criteria else ""
            criteria_section = f"\nDeclared Acceptance Criteria:\n{criteria_str}\n" if criteria_str else ""
            os_note = (
                "\nHost OS: Windows. Use list_directory and read_file to inspect application deliverables (server/, src/, index.html); "
                "do NOT run Unix shell commands like 'ls -la'."
                if sys.platform == "win32" else ""
            )
            return (
                f"Execute work order {wo_id} as the QA worker.\n"
                f"1. Inspect existing workspace deliverables (e.g. server/, src/, index.html) with read_file and list_directory to ground your test assertions.{os_note}\n"
                f"   CRITICAL INTERFACE CONTRACT INVARIANT: Your test assertions MUST strictly verify against the actual exported public signatures, function return types, error return conventions, and DOM hooks as implemented in the deliverables under test and specified in .sync/playbook/ and .sync/contracts/. Do not invent contradictory return shapes, token types, or incompatible signatures.\n"
                f"2. PACKAGE & DEPENDENCY INTEGRITY (Testing Prerequisite): Verify that project dependencies install and resolve cleanly. Ensure package manifests (e.g. package.json) do not include broken, unused, or failing native C++ dependencies that crash on the host environment (such as better-sqlite3 when @libsql/client is used), and verify all imported modules are properly declared in dependencies. If package issues exist, report them as blockers naming package.json so the manifest can be amended.\n"
                f"3. Author the declared test suite '{deliv_path}' with write_file — thorough "
                f"semantic end-to-end coverage of the deliverables produced by the other work orders, verifying user-requested content and element IDs.{criteria_section}\n"
                f"4. Execute the suite end-to-end with the run_tests tool (pytest) and review the results.\n"
                f"5. Run the run_security_scan tool over the deliverables and triage the output; "
                f"report every unresolved finding as a blocker.\n"
                f"6. Do not modify application code; if the suite or the scan exposes defects, report them as blockers.\n"
                f"7. Do not write verdict or inbox files. If a correct test exposes an application defect, return a blocked HarnessDecision naming the failing assertion and deliverable; the supervisor owns verdict routing. Declare in modified_files ONLY files you actually wrote with write_file.\n"
                "Review against the security checklist: no hardcoded secrets or env-fallback defaults, "
                "debug flags disabled, authentication logic free of obvious flaws, and forms protected "
                "against CSRF/replay where applicable."
            )
        feedback = self._get_qa_feedback(wo_id, ws)
        if feedback:
            return f"Execute work order {wo_id} after QA feedback:\n{feedback}"
        if getattr(state, "integration_blockers", None):
            blockers_str = "\n".join(f"- {b}" for b in state.integration_blockers)
            return (
                f"Execute work order {wo_id} to resolve integration review blockers:\n"
                f"{blockers_str}"
            )
        deps_note = ""
        nm = ws / "node_modules"
        has_deps = False
        if nm.is_dir():
            try:
                has_deps = any(nm.iterdir())
            except Exception:
                has_deps = True
        if has_deps and not (wo_id in ("WO-001", "WO-000")):
            deps_note = "\nEnvironment note: Dependencies are already installed in node_modules. Do not run 'npm install'. Focus directly on authoring and verifying your declared deliverable."
        return f"Execute work order {wo_id}{deps_note}"

    def _ensure_project_dependencies(self, ws: Path, state: Any = None) -> bool:
        """Pre-flight check: if package.json has dependencies but node_modules is missing or empty,
        install them once at the supervisor level before downstream workers run."""
        pkg_json = ws / "package.json"
        nm = ws / "node_modules"
        has_deps = False
        if nm.is_dir():
            try:
                has_deps = any(nm.iterdir())
            except Exception:
                has_deps = True
        if pkg_json.is_file() and not has_deps:
            try:
                import json
                data = json.loads(pkg_json.read_text(encoding="utf-8"))
                if data.get("dependencies") or data.get("devDependencies"):
                    from types import SimpleNamespace
                    from validators.kernel.sandbox import ProcessSandbox
                    sandbox = ProcessSandbox(SimpleNamespace(root=Path(ws).resolve()))
                    res = sandbox.run(["npm", "install", "--prefer-offline", "--no-audit"], timeout=300.0)
                    if res.returncode != 0:
                        if state is not None:
                            setattr(state, "last_package_error", (res.stderr or res.stdout or "").strip())
                        return False
                    return True
            except Exception as exc:
                if state is not None:
                    setattr(state, "last_package_error", str(exc))
                return False
        return True

    def _qa_execution_evidence_gap(self, wo_id: str, op: dict[str, Any], ws: Path) -> str | None:
        """Detect a QA turn that completed without authoring/running its test suite.

        Enforcement only applies when the runner reported execution telemetry
        (commands_audit / tool_calls_audit); runners without telemetry keep
        legacy compatibility.
        """
        result = op.get("result") or {}
        if not isinstance(result, dict):
            return None
        if ("commands_audit" not in result) and ("tool_calls_audit" not in result):
            return None  # no execution telemetry reported — legacy provider
        deliv_path = self._get_wo_deliverable_path(wo_id, ws)
        if not deliv_path:
            return None  # sign-off style QA work order — nothing executable declared
        target = ws / deliv_path
        try:
            if target.is_dir():
                if not any(f.is_file() for f in target.rglob("*")):
                    return f"declared test suite '{deliv_path}' was not authored"
            elif not target.is_file() or target.stat().st_size == 0:
                return f"declared test suite '{deliv_path}' was not authored"
        except OSError:
            return f"declared test suite '{deliv_path}' was not authored"
        audit_entries = list(result.get("commands_audit") or []) + list(result.get("tool_calls_audit") or [])

        def _is_test_exec(entry: Any) -> bool:
            try:
                text = (
                    json.dumps(entry, default=str).lower()
                    if not isinstance(entry, str) else entry.lower()
                )
            except Exception:
                text = str(entry).lower()
            return (
                "run_tests" in text
                or "pytest" in text
                or ("run_command" in text and "test" in text)
            )

        if not any(_is_test_exec(e) for e in audit_entries):
            return (
                f"no test execution was recorded for '{deliv_path}' "
                f"(run_tests/pytest absent from the turn audit)"
            )

        # QA must also run the deterministic security scan — the report-class
        # findings (hardcoded secret fallbacks, debug flags) that a model
        # reviewer routinely misses.
        def _is_security_scan(entry: Any) -> bool:
            try:
                text = (
                    json.dumps(entry, default=str).lower()
                    if not isinstance(entry, str) else entry.lower()
                )
            except Exception:
                text = str(entry).lower()
            return (
                "run_security_scan" in text
                or "security_scan" in text
                or "bandit" in text
                or "semgrep" in text
                or "pip-audit" in text
            )

        if not any(_is_security_scan(e) for e in audit_entries):
            return (
                f"no security scan was recorded (run_security_scan absent from "
                f"the turn audit); run it over the deliverables and report any "
                f"finding as a blocker"
            )
        return None

    def _handle_qa_evidence_gap(
        self, state: RunState, ws: Path, wo_id: str, op: dict[str, Any], gap: str,
    ) -> AdvanceResult | None:
        """Bounded retry for a QA evidence gap; exhaustion routes to the Architect."""
        retries = state.retry_counts.get(wo_id, 0)
        gap_decision = evaluate_retry_budget(
            state,
            RetryContext(
                budget=BudgetKey.WORKER_TASK,
                scope=wo_id,
                failure_class=FailureClass.TRANSIENT,
                failure_code="QA_EVIDENCE_MISSING",
            ),
        )
        if retries < state.max_retries and gap_decision.allowed:
            state.retry_counts[wo_id] = retries + 1
            start_attempt(
                state,
                subsystem="qa",
                action="evidence_gap_retry",
                budget_key=BudgetKey.WORKER_TASK,
                scope=wo_id,
                work_order_id=wo_id,
                operation_id=op.get("operation_id"),
                attempt_number=retries + 1,
                failure_class=FailureClass.TRANSIENT,
                failure_code="QA_EVIDENCE_MISSING",
                consume=False,
            )
            op_id = op.get("operation_id")
            if op_id and op_id not in state.ignored_operation_ids:
                state.ignored_operation_ids.append(str(op_id))
            deliv_path = self._get_wo_deliverable_path(wo_id, ws) or "the declared test suite"
            try:
                self.manager.start_turn(
                    state.session_id,
                    (
                        f"QA work order {wo_id} (attempt {retries + 2}): {gap}. You MUST author "
                        f"the test suite '{deliv_path}' with write_file using standard Python "
                        f"(pytest, html.parser, re, pathlib; do NOT import external browser drivers like playwright/selenium), "
                        f"execute it end-to-end with the run_tests tool (pytest), and IMMEDIATELY after run_tests — "
                        f"whatever its outcome — run the run_security_scan tool over the "
                        f"deliverables; never defer or skip the scan because tests failed. "
                        f"If the tests fail because an application deliverable is defective "
                        f"(the test itself is correct), do NOT rewrite or re-run the suite "
                        f"more than once: do not write a verdict or inbox file; name the "
                        f"defective deliverable and failing assertion in the blocked HarnessDecision, then finalize declaring status 'blocked' "
                        f"with a blocker naming that deliverable path — the supervisor "
                        f"routes the fix to the developer. Declare in modified_files ONLY "
                        f"files you actually wrote with write_file."
                    ),
                    role=self._role_for_agent("gemma"),
                    agent_id="gemma",
                    work_order_id=wo_id,
                )
                return AdvanceResult.WAITING_FOR_OPERATION
            except OperationContentionError:
                # Parallel sibling turn (e.g. developer rework) is active on the session.
                # Roll back retry count and ignored op so advance() waits without consuming a retry.
                state.retry_counts[wo_id] = retries
                if op_id and str(op_id) in state.ignored_operation_ids:
                    state.ignored_operation_ids.remove(str(op_id))
                record_deferral(
                    state,
                    subsystem="qa",
                    action="evidence_gap_retry",
                    deferral=FailureClass.CONTENTION,
                    budget_key=BudgetKey.WORKER_TASK,
                    scope=wo_id,
                    operation_id=op.get("operation_id"),
                    work_order_id=wo_id,
                    reason="sibling turn active; retry budget rolled back, not consumed",
                )
                return AdvanceResult.WAITING_FOR_OPERATION
            except Exception as exc:
                logger.error(f"Failed to retry QA work order {wo_id}: {exc}", exc_info=True)
                # The retry turn never ran: roll back the consumed retry and
                # classify instead of silently failing the work order.  No
                # operation exists, so WAITING_FOR_OPERATION would be a lie.
                state.retry_counts[wo_id] = retries
                _rec, info = self._record_dispatch_failure(
                    state, wo_id, exc, phase="QA_EVIDENCE_RETRY"
                )
                state.worker_blockers[wo_id] = {
                    "failure_code": "QA_DISPATCH_FAILED",
                    "work_order_id": wo_id,
                    "operation_id": None,
                    "canonical_message": (
                        f"QA_DISPATCH_FAILED: {info['code']} while retrying QA "
                        f"{wo_id}: {info['message']}"
                    ),
                    "dispatch_failure_class": info["code"],
                    "dispatch_attempts": _rec.get("attempts"),
                    "resolution": info["resolution"],
                    "retryable": bool(info["retryable"]),
                    "timestamp": _now(),
                }
                state.error = state.worker_blockers[wo_id]["canonical_message"]
                self.escalate_wo_to_recovery(state, wo_id, reason=state.error)
                self._transition(state, Phase.ARCHITECT_RECOVERY_DECISION)
                return AdvanceResult.TRANSITIONED
        # Retries exhausted — route to the Architect with durable evidence.
        start_attempt(
            state,
            subsystem="qa",
            action="evidence_gap_retry",
            budget_key=BudgetKey.WORKER_TASK,
            scope=wo_id,
            work_order_id=wo_id,
            operation_id=op.get("operation_id"),
            status=AttemptStatus.ESCALATED,
            failure_class=FailureClass.RECOVERY_REQUIRED,
            failure_code="QA_EVIDENCE_MISSING",
            consume=False,
        )
        state.worker_blockers[wo_id] = {
            "failure_code": "QA_EVIDENCE_MISSING",
            "canonical_message": f"QA_EVIDENCE_MISSING: work order {wo_id}: {gap}",
            "raw_reason": gap,
            "work_order_id": wo_id,
            "operation_id": str(op.get("operation_id")),
            "observed_files": [],
            "contract_hash": self._sha256_file(ws / ".sync" / "contracts" / f"{wo_id}.yaml"),
            "contract_revision": state.contract_revisions.get(wo_id, 1),
        }
        attempts = state.recovery_attempts.get(wo_id, 0)
        if attempts >= state.max_retries:
            state.error = f"Work order {wo_id}: {gap} — recovery decision attempts exhausted"
            self._transition(state, Phase.BLOCKED)
            return AdvanceResult.BLOCKED
        state.recovery_attempts[wo_id] = attempts + 1
        state.recovery_wo_id = wo_id
        recovery_op = self._dispatch_recovery_decision(state, ws, wo_id)
        if recovery_op is None:
            state.error = f"Work order {wo_id}: {gap} — recovery decision turn could not be dispatched"
            self._transition(state, Phase.BLOCKED)
            return AdvanceResult.BLOCKED
        state.recovery_decision_operation_id = recovery_op.get("operation_id")
        self._transition(state, Phase.ARCHITECT_RECOVERY_DECISION)
        return AdvanceResult.WAITING_FOR_OPERATION

    # ── Work-order disk cleanup ───────────────────────────────────────

    @staticmethod
    def _mark_wo_status_on_disk(
        ws: Path, wo_id: str, target_status: str, error: str | None = None, clear_error: bool = False,
    ) -> bool:
        """Update a single work order YAML file's status on disk.

        Returns True if the file was updated, False if it was not found or
        was already in a terminal state.
        """
        if target_status == "COMPLETED":
            archived = archive_completed_work_orders(ws, [wo_id])
            if archived:
                return True
            completed_file = ws / ".sync" / "work-orders" / "COMPLETED" / f"{wo_id}.yaml"
            return completed_file.is_file()

        _WO_TERMINAL = {"COMPLETED", "CANCELLED", "FAILED"}
        wo_file = ws / ".sync" / "work-orders" / "ACTIVE" / f"{wo_id}.yaml"
        if not wo_file.is_file():
            if target_status == "ACTIVE":
                blocked_cand = ws / ".sync" / "work-orders" / "BLOCKED" / f"{wo_id}.yaml"
                if blocked_cand.is_file():
                    try:
                        b_data = yaml.safe_load(blocked_cand.read_text(encoding="utf-8"))
                        if not isinstance(b_data, dict):
                            return False
                        b_data["status"] = "ACTIVE"
                        b_data["updated"] = _now()
                        if clear_error:
                            b_data.pop("error", None)
                            b_data.pop("blocked_reason", None)
                        elif error:
                            b_data["error"] = str(error)
                        wo_file.parent.mkdir(parents=True, exist_ok=True)
                        from validators.kernel.io import durable_write_yaml
                        durable_write_yaml(wo_file, b_data, default_flow_style=False)
                        try:
                            blocked_cand.unlink()
                        except OSError:
                            pass
                        data = b_data
                    except Exception:
                        return False
                else:
                    return False
            else:
                return False
        else:
            try:
                data = yaml.safe_load(wo_file.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    return False
                current = str(data.get("status", "")).upper()
                if current in _WO_TERMINAL and target_status != "ACTIVE":
                    return False  # Already terminal — don't overwrite
                data["status"] = target_status
                data["updated"] = _now()
                if error:
                    data["error"] = str(error)
                    data["blocked_reason"] = str(error)
                elif clear_error:
                    data.pop("error", None)
                    data.pop("blocked_reason", None)
                from validators.kernel.io import durable_write_yaml
                durable_write_yaml(wo_file, data, default_flow_style=False)
            except Exception:
                return False

        # Also keep INDEX.yaml synchronized if present
        index_file = ws / ".sync" / "work-orders" / "INDEX.yaml"
        if index_file.is_file():
            try:
                idx_data = yaml.safe_load(index_file.read_text(encoding="utf-8")) or {}
                orders = idx_data.get("orders", [])
                for o in orders:
                    if isinstance(o, dict) and o.get("id") == wo_id:
                        o["status"] = target_status
                        o["file"] = f"work-orders/ACTIVE/{wo_id}.yaml"
                        o["updated"] = data["updated"]
                from validators.kernel.work_order_ops import sync_work_order_index_counts
                sync_work_order_index_counts(ws, idx_data)
                idx_data["last_updated"] = data["updated"]
                durable_write_yaml(index_file, idx_data)
                tree_file = ws / ".sync" / "runtime" / "TREE.yaml"
                try:
                    from cli.init import ensure_canonical_tree
                    tree_data = ensure_canonical_tree(ws)
                    if "work_orders" in tree_data and isinstance(tree_data["work_orders"], dict):
                        tree_data["work_orders"]["total_active"] = idx_data.get("total_active", 0)
                        tree_data["work_orders"]["total_completed"] = idx_data.get("total_completed", 0)
                        tree_data["work_orders"]["total_blocked"] = idx_data.get("total_blocked", 0)
                        durable_write_yaml(tree_file, tree_data)
                except Exception:
                    pass
            except Exception:
                pass
        return True

    def _finalize_in_flight_work_orders(
        self, state: RunState, target_status: str,
    ) -> None:
        """Mark all non-terminal work orders associated with this run as
        *target_status* on disk.  Called when the lifecycle reaches FAILED
        or BLOCKED so that downstream policy guards (e.g. :rebind) don't
        see stale ACTIVE records."""
        ws = Path(state.workspace)
        error = state.error

        # Collect every WO ID the run knows about
        candidate_ids: list[str] = []
        if state.planning_wo_id:
            candidate_ids.append(state.planning_wo_id)
        candidate_ids.extend(state.worker_wo_ids)
        if state.integration_wo_id:
            candidate_ids.append(state.integration_wo_id)
        if state.gitops_wo_id:
            candidate_ids.append(state.gitops_wo_id)

        # De-duplicate while preserving order, skip already-completed
        seen: set[str] = set(state.completed_wo_ids)
        for wo_id in candidate_ids:
            if wo_id in seen:
                continue
            seen.add(wo_id)
            self._mark_wo_status_on_disk(ws, wo_id, target_status, error=error)

        # Status-only ACTIVE files make canonical bucket counts lie after a
        # terminal run. Move every run-owned failed/blocked order into the
        # BLOCKED bucket so INDEX and TREE agree with the durable file layout.
        if target_status in ("BLOCKED", "FAILED"):
            completed_set = set(state.completed_wo_ids)
            uncompleted_ids = [w for w in candidate_ids if w not in completed_set]
            archive_blocked_work_orders(ws, uncompleted_ids)

    def _get_operation(self, operation_id: str) -> dict[str, Any] | None:
        """Safe operation lookup that returns None instead of raising."""
        try:
            return self.manager.get_operation(operation_id)
        except (KeyError, ValueError):
            return None

    def _find_latest_wo_operation(
        self, state: RunState, wo_id: str
    ) -> dict[str, Any] | None:
        """Find the most recent operation for a given work order ID."""
        try:
            ops = self.manager.list_operations(state.session_id)
        except (KeyError, ValueError):
            return None
        ws = Path(state.workspace)
        expected_agent = self._agent_for_wo(wo_id, ws)
        ignored = set(getattr(state, "ignored_operation_ids", []) or [])
        candidates = [
            op for op in ops
            if op.get("work_order_id") == wo_id
            and op.get("operation_id") != state.planning_operation_id
            and op.get("operation_id") != state.authoring_operation_id
            and op.get("operation_id") != state.integration_operation_id
            and op.get("operation_id") != state.batch_operation_id
            and op.get("operation_id") != getattr(state, "dependency_escalation_op_id", None)
            and op.get("operation_id") not in set(getattr(state, "qa_review_operations", {}).values())
            and op.get("operation_id") != getattr(state, "final_review_operation_id", None)
            and not (
                expected_agent != "claude"
                and (
                    str(op.get("agent_id", "")).lower() == "claude"
                    or str(op.get("role", "")).lower() == "architecture"
                )
            )
            and op.get("operation_id") not in ignored
        ]
        if not candidates:
            return None
        # Prefer the latest one
        return candidates[-1]

    def _is_wo_running(self, state: RunState, wo_id: str) -> bool:
        """Check if there's a non-terminal operation for this WO."""
        op = self._find_latest_wo_operation(state, wo_id)
        if op is None:
            return False
        return str(op.get("status", "")).upper() not in _OPERATION_TERMINAL

    def _has_active_operations(self, state: RunState) -> bool:
        """Check if any asynchronous operation or worker thread is actively in-flight."""
        # 1. Active worker threads
        if hasattr(self.manager, "_turn_threads"):
            if any(t.is_alive() for t in getattr(self.manager, "_turn_threads", {}).values()):
                return True

        # 2. Tracked state operation IDs
        tracked_op_ids = [
            state.planning_operation_id,
            state.authoring_operation_id,
            state.architect_repair_operation_id,
            state.recovery_decision_operation_id,
            state.integration_operation_id,
            state.gitops_operation_id,
            state.dependency_escalation_op_id,
            state.batch_operation_id,
        ]
        for op_id in tracked_op_ids:
            if op_id:
                op = self._get_operation(op_id)
                if op and str(op.get("status", "")).upper() not in _OPERATION_TERMINAL:
                    return True

        # 3. Work order running operations
        for wo_id in state.worker_wo_ids:
            if self._is_wo_running(state, wo_id):
                return True

        # 4. Session-level active operation
        if hasattr(self.manager, "_sessions"):
            sess = getattr(self.manager, "_sessions", {}).get(state.session_id)
            if sess and sess.get("active_operation"):
                act_op = self._get_operation(sess.get("active_operation"))
                if act_op and str(act_op.get("status", "")).upper() not in _OPERATION_TERMINAL:
                    return True

        return False

    def _discover_worker_wos(self, state: RunState) -> None:
        """Read .sync/work-orders/ACTIVE/ to find all worker WOs (excluding WO-000)."""
        ws = Path(state.workspace)
        active_dir = ws / ".sync" / "work-orders" / "ACTIVE"
        if not active_dir.is_dir():
            return
        wo_ids: list[str] = []
        p_idx = None
        if state.planning_wo_id:
            from validators.harness.authoring_readiness import _parse_wo_index
            p_idx = _parse_wo_index(state.planning_wo_id)
        for wo_file in sorted(active_dir.glob("*.yaml")):
            wo_id = wo_file.stem
            if wo_id in (state.planning_wo_id, "WO-000"):
                continue  # Skip the planning WO
            try:
                data = yaml.safe_load(wo_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    st = str(data.get("status", "")).upper()
                    if st in ("COMPLETED", "BLOCKED", "FAILED", "CANCELLED", "SUPERSEDED"):
                        continue
                    if (ws / ".sync" / "work-orders" / "CANCELLED" / wo_file.name).is_file():
                        continue
                    if wo_id in getattr(state, "superseded_wo_ids", []):
                        continue
                    if p_idx is not None:
                        from validators.harness.authoring_readiness import _parse_wo_index
                        if (_parse_wo_index(wo_id) or 0) <= p_idx:
                            continue
                    assigned = data.get("assigned_agents", [])
                    if isinstance(assigned, list):
                        assigned_norm = [str(a).lower().strip() for a in assigned]
                    elif isinstance(assigned, str):
                        assigned_norm = [assigned.lower().strip()]
                    else:
                        assigned_norm = []
                    # Architecture-assigned work orders (integration review)
                    # are supervisor-orchestrated, never worker dispatches.
                    if any(a in ("claude", "architecture") for a in assigned_norm):
                        continue
                    is_gitops = any(
                        any(kw in a for kw in ("local-llm", "local_llm", "gitops", "release"))
                        for a in assigned_norm
                    )

                    wo_title = str(data.get("title", "")).lower()
                    wo_type = str(data.get("type", "")).lower()
                    if any(kw in wo_title for kw in ("gitops", "release")) or wo_type in ("release", "gitops"):
                        is_gitops = True

                    if is_gitops:
                        state.gitops_wo_id = wo_id
                    else:
                        wo_ids.append(wo_id)
            except Exception:
                wo_ids.append(wo_id)
        state.worker_wo_ids = [w for w in wo_ids if w not in getattr(state, "completed_wo_ids", [])]
        if getattr(state, "published_wo_ids", None):
            for w in state.worker_wo_ids:
                if w not in state.published_wo_ids:
                    state.published_wo_ids.append(w)

    def _dependency_result(self, state: RunState, wo_id: str, ws: Path) -> DependencyResult:
        """Authoritative, fail-closed dependency evaluation for one work order."""
        return evaluate_dependencies(
            ws,
            wo_id,
            completed_ids=state.completed_wo_ids,
            blocked_ids=state.blocked_wo_ids,
            failed_ids=state.failed_wo_ids,
            superseded_ids=state.superseded_wo_ids,
            plan_id=state.plan_id,
            evaluated_at=_now(),
        )

    def _dependencies_met(self, state: RunState, wo_id: str, ws: Path) -> bool:
        """Compatibility view of the dependency result: True only for SATISFIED.

        Kept as a thin projection so no caller can reintroduce a boolean
        fail-open path; dispatch decisions use `_dependency_result` directly.
        """
        return self._dependency_result(state, wo_id, ws).status is DependencyStatus.SATISFIED

    def _record_dependency_wait(
        self, state: RunState, wo_id: str, result: DependencyResult,
    ) -> None:
        """Persist the WAITING/INVALID dependency record with its resolution route."""
        record = result.to_wait_record(timestamp=result.evaluated_at or _now())
        new_wait = wo_id not in state.dependency_waits or (
            state.dependency_waits[wo_id].get("graph_fingerprint") != record.get("graph_fingerprint")
        )
        state.dependency_waits[wo_id] = record
        state.dependency_graph_fingerprint = result.fingerprint
        if new_wait:
            # A dependency wait is a deferral, never a consumption (008C-C/E).
            record_deferral(
                state,
                subsystem="dependencies",
                action="dependency_wait",
                deferral=FailureClass.DEPENDENCY_WAIT,
                budget_key=BudgetKey.WORKER_TASK,
                scope=wo_id,
                work_order_id=wo_id,
                failure_code=result.code or "WAITING_FOR_DEPENDENCY",
                reason=record.get("expected_resolution_actions") or result.detail,
            )

    def _refresh_completed_completion_record(
        self, ws: Path, dep_id: str, comp_file: Path, dep_data: dict[str, Any],
    ) -> bool:
        """Refresh completion hashes in COMPLETED/{dep_id}.yaml when static/QA verification passes."""
        from validators.harness import review_gate
        from validators.kernel.io import durable_write_yaml

        passed, _msg, _ev = review_gate.run_stack_appropriate_verifier(ws, dep_id, dep_data)
        if not passed:
            return False
        ts = _now()
        updated_comp = completion_record_for(ws, dep_id, dep_data, ts)
        if updated_comp.get("missing_deliverables"):
            return False
        dep_data["updated"] = ts
        dep_data["completion"] = updated_comp
        durable_write_yaml(comp_file, dep_data)
        return True

    def _resolve_stale_completed_deps(
        self, state: RunState, ws: Path, dependency: DependencyResult,
    ) -> tuple[bool, AdvanceResult | None]:
        """Resolve root COMPLETED_STALE prerequisites without skipping QA for code edits.

        Config-only manifests (and code deliverables with already-passing QA) refresh
        completion hashes in place; stale code deliverables trigger a single QA review
        through ``_handle_qa_gate_pending`` rather than freezing dependents indefinitely.
        """
        from validators.harness import review_gate
        from validators.kernel.daemon.supervisor.dependencies import (
            PrerequisiteState,
            _completion_invalidation_reason,
            contract_revision,
            load_all_work_orders,
            read_dependency_declaration,
        )

        queue = [
            obs.wo_id for obs in dependency.prerequisites
            if obs.state == PrerequisiteState.COMPLETED_STALE
        ]
        if not queue:
            return False, None

        records = load_all_work_orders(ws)
        visited: set[str] = set()
        revalidated = False

        while queue and len(visited) < 64:
            dep_id = queue.pop(0)
            if dep_id in visited:
                continue
            visited.add(dep_id)

            ref = records.get(dep_id)
            if ref is None or ref.bucket != "COMPLETED":
                continue

            own_stale = _completion_invalidation_reason(
                ws, ref.data, ref.revision, contract_revision(ws, dep_id)
            )
            if own_stale is None:
                # Local completion is valid; walk upstream to find the root stale ancestor.
                decl = read_dependency_declaration(ws, dep_id)
                for parent_id in decl.dependencies:
                    if parent_id not in visited:
                        queue.append(parent_id)
                continue

            active_file = ws / ".sync" / "work-orders" / "ACTIVE" / f"{dep_id}.yaml"
            comp_file = ws / ".sync" / "work-orders" / "COMPLETED" / f"{dep_id}.yaml"
            if active_file.is_file() or not comp_file.is_file():
                continue
            dep_data = dict(ref.data) if isinstance(ref.data, dict) else None
            if not dep_data or str(dep_data.get("status", "")).upper() != "COMPLETED":
                continue
            if dep_data.get("evidence_stale"):
                continue

            raw_comp = dep_data.get("completion")
            comp: dict[str, Any] = raw_comp if isinstance(raw_comp, dict) else {}
            verified_contract_rev = comp.get("verified_at_contract_revision")
            disk_contract_rev = _current_contract_revision(ws, dep_id)
            if isinstance(verified_contract_rev, int) and disk_contract_rev != verified_contract_rev:
                # Forward contract amendments stay blocked; only heal monotonic
                # downward drift when deliverables still match recorded completion hashes.
                recorded_hashes = comp.get("deliverable_hashes") if isinstance(comp.get("deliverable_hashes"), dict) else {}
                hashes_intact = bool(recorded_hashes) and all(
                    hash_deliverable_path(ws, str(rp)) == hv for rp, hv in recorded_hashes.items()
                )
                if not (0 < disk_contract_rev < verified_contract_rev and hashes_intact):
                    continue
            verified_rev = comp.get("verified_at_revision")
            wo_rev = dep_data.get("revision")
            if verified_rev is not None and wo_rev is not None and verified_rev != wo_rev:
                continue

            verdict = review_gate.load_qa_verdict(ws, dep_id)
            if isinstance(verdict, dict) and str(verdict.get("verdict", "")).upper() == review_gate.QA_FAIL:
                continue

            deliv = dep_data.get("deliverable")
            is_config_only = (
                isinstance(deliv, dict)
                and str(deliv.get("type", "")).strip().lower() == "config"
                and not dep_data.get("deliverables")
            )
            if is_config_only or not review_gate.requires_qa(ws, dep_id, dep_data):
                if self._refresh_completed_completion_record(ws, dep_id, comp_file, dep_data):
                    revalidated = True
                continue

            # Code deliverable requiring QA: confirm static syntax before requesting QA,
            # so broken syntax isn't verified as clean without a worker fix.
            static_ok, _msg, _ev = review_gate.run_stack_appropriate_verifier(ws, dep_id, dep_data)
            if not static_ok:
                continue

            cur_subject = review_gate.subject_hash(ws, dep_id, dep_data)
            has_fresh_qa = (
                isinstance(verdict, dict)
                and str(verdict.get("verdict", "")).upper() == review_gate.QA_PASS
                and verdict.get("subject_hash") == cur_subject
            )
            if not has_fresh_qa:
                qa_dec = review_gate.evaluate_qa_gate(ws, dep_id)
                if qa_dec.passed:
                    # Do not let the stale completion record in COMPLETED/ bypass fresh QA.
                    qa_dec = review_gate.GateDecision(
                        passed=False,
                        subject_id=dep_id,
                        reason="Deliverable modified after completion",
                        detail=f"stale completion for {dep_id}",
                        verdict=verdict,
                    )
                outcome = self._handle_qa_gate_pending(state, ws, dep_id, qa_dec)
                if outcome is not None:
                    return revalidated, outcome
                refreshed = review_gate.load_qa_verdict(ws, dep_id)
                has_fresh_qa = (
                    isinstance(refreshed, dict)
                    and str(refreshed.get("verdict", "")).upper() == review_gate.QA_PASS
                    and refreshed.get("subject_hash") == cur_subject
                )
            if has_fresh_qa and self._refresh_completed_completion_record(ws, dep_id, comp_file, dep_data):
                revalidated = True

        return revalidated, None

    def _reevaluate_dependency_waits(
        self, state: RunState, ws: Path, published: set[str], superseded: set[str],
    ) -> AdvanceResult | None:
        """Reevaluate all persisted dependency waits against current authoritative state.

        Wait lifecycle:
        - RESOLVED: prerequisite is COMPLETED_VALID with fresh evidence -> remove wait, allow dispatch
        - ACTIONABLE: prerequisite is actively progressing (ACTIVE operation, recovery in flight) -> keep wait
        - DORMANT_VALID: prerequisite is not executing but has authorized next action (eligible upstream awaiting dispatch) -> keep wait
        - INVALID_ABANDONED: prerequisite is MISSING, INVALID, SUPERSEDED without replacement, FAILED without recovery -> invalidate wait, route to blocker/recovery
        """
        from validators.kernel.daemon.supervisor.dependencies import PrerequisiteState

        to_remove: list[str] = []
        to_invalidate: list[str] = []

        active_dir = ws / ".sync" / "work-orders" / "ACTIVE"
        active_wos = {p.stem for p in active_dir.glob("*.yaml")} if active_dir.is_dir() else set()

        for wo_id, wait_record in list(state.dependency_waits.items()):
            if wo_id not in active_wos or wo_id in superseded or wo_id in getattr(state, "completed_wo_ids", []):
                to_remove.append(wo_id)
                continue
            if published and wo_id not in published:
                continue  # pending authoring revision

            # Reevaluate the dependency against current state
            dependency = self._dependency_result(state, wo_id, ws)

            if any(obs.state == PrerequisiteState.COMPLETED_STALE for obs in dependency.prerequisites):
                revalidated, outcome = self._resolve_stale_completed_deps(state, ws, dependency)
                if outcome is not None:
                    return outcome
                if revalidated:
                    dependency = self._dependency_result(state, wo_id, ws)

            if dependency.status is DependencyStatus.SATISFIED:
                # Prerequisite completed with fresh evidence -- wait is resolved
                to_remove.append(wo_id)
                continue

            if dependency.status is DependencyStatus.INVALID:
                # Dependency became invalid -- wait is abandoned, route to blocker/recovery
                to_invalidate.append(wo_id)
                continue

            # WAITING: check if the wait is still valid (has a resolution path)
            blocking = [obs for obs in dependency.prerequisites if not obs.state.satisfies]
            if not blocking:
                # No blocking prerequisites but still WAITING -- should not happen, but treat as resolved
                to_remove.append(wo_id)
                continue

            # Check each blocking prerequisite for a live resolution path
            has_resolution_path = False
            for obs in blocking:
                if obs.state in (PrerequisiteState.ACTIVE, PrerequisiteState.BLOCKED):
                    # Prerequisite has an active operation or is blocked with recovery path
                    has_resolution_path = True
                    break
                if obs.state == PrerequisiteState.COMPLETED_STALE:
                    # Stale completion may be revalidated -- Architect recovery can resolve
                    has_resolution_path = True
                    break
                if obs.state == PrerequisiteState.REOPENED:
                    # Reopened prerequisite is being worked on
                    has_resolution_path = True
                    break
                if obs.state == PrerequisiteState.MISSING:
                    # Missing prerequisite -- check if an eligible upstream WO exists
                    # that could author it (handled by graph validation as INVALID)
                    # This wait is invalid/abandoned
                    pass

            if not has_resolution_path:
                # No observable resolution path -- invalidate the wait
                to_invalidate.append(wo_id)
            # else: valid wait (ACTIONABLE or DORMANT_VALID), keep it

        for wo_id in to_remove:
            state.dependency_waits.pop(wo_id, None)
            state.worker_blockers.pop(wo_id, None)
            if wo_id in state.blocked_wo_ids:
                state.blocked_wo_ids.remove(wo_id)

        for wo_id in to_invalidate:
            wait_record = state.dependency_waits.pop(wo_id, None)
            if wait_record:
                # Convert to explicit blocker for recovery routing
                blocking_ids = wait_record.get("blocking_dependency_ids", [])
                state.worker_blockers[wo_id] = {
                    "failure_code": "DEPENDENCY_WAIT_INVALIDATED",
                    "work_order_id": wo_id,
                    "canonical_message": (
                        f"Dependency wait invalidated for {wo_id}: "
                        f"no resolution path for {blocking_ids}"
                    ),
                    "resolution_owner": "architect",
                    "expected_action": "repair the dependency declaration or prerequisite",
                    "graph_fingerprint": wait_record.get("graph_fingerprint", ""),
                    "detected_at": _now(),
                }
                if wo_id not in state.blocked_wo_ids:
                    state.blocked_wo_ids.append(wo_id)

    def _has_valid_dependency_wait(self, state: RunState) -> bool:
        """Check if any dependency wait has a valid resolution path (ACTIONABLE or DORMANT_VALID).

        A mere record in ``dependency_waits`` does *not* constitute a valid wait:
        the prerequisite state, its revision, and the current graph fingerprint must
        all still describe a live resolution path.
        """
        from validators.kernel.daemon.supervisor.dependencies import DependencyStatus

        if not state.dependency_waits:
            return False

        ws = Path(state.workspace)

        for wo_id, wait_record in state.dependency_waits.items():
            # A wait recorded against a different graph revision is stale metadata:
            # ``_reevaluate_dependency_waits`` refreshes it, so it is not a wait
            # condition that can keep the supervisor idling on its own.
            fingerprint = wait_record.get("graph_fingerprint") or ""
            if (
                state.dependency_graph_fingerprint
                and fingerprint
                and fingerprint != state.dependency_graph_fingerprint
            ):
                continue

            dependency = self._dependency_result(state, wo_id, ws)
            if dependency.status is DependencyStatus.SATISFIED:
                return True
            if dependency.status is DependencyStatus.INVALID:
                continue

            blocking = [obs for obs in dependency.prerequisites if not obs.state.satisfies]
            if not blocking:
                return True

            if self._dependency_wait_has_resolution(wo_id, wait_record, blocking, dependency):
                return True

        return False

    def _dependency_wait_has_resolution(
        self,
        wo_id: str,
        wait_record: dict[str, Any],
        blocking: list[Any],
        dependency: DependencyResult,
    ) -> bool:
        """True when a dependency wait has an identifiable, authorized resolution path.

        Distinguishes ACTIONABLE and DORMANT_VALID waits from INVALID or indefinite
        waits that would otherwise be mistaken for ``DISPATCH_NO_EXECUTABLE_WORK``.
        """
        from validators.kernel.daemon.supervisor.dependencies import (
            PrerequisiteState,
        )

        for obs in blocking:
            if obs.state in (PrerequisiteState.ACTIVE, PrerequisiteState.BLOCKED):
                return True
            if obs.state == PrerequisiteState.COMPLETED_STALE:
                return True
            if obs.state == PrerequisiteState.REOPENED:
                return True
            if obs.state == PrerequisiteState.MISSING:
                pass

        return False



    def _handle_invalid_dependency(
        self, state: RunState, ws: Path, wo_id: str, result: DependencyResult,
    ) -> AdvanceResult | None:
        """Block the dependent and route the defect to authorized repair.

        Returns the advance result for the caller, or None when the dependency
        escalation is already in flight and the caller should just stop
        dispatching this work order (no duplicate recovery turn, no retry burn).
        """
        # Auto-rewire superseded dependencies or auto-heal missing dependencies
        from validators.kernel.daemon.supervisor.dependencies import _successor_for, load_all_work_orders
        ws = Path(ws)
        records = load_all_work_orders(ws)
        rewired_any = False
        active_dir = ws / ".sync" / "work-orders" / "ACTIVE"

        # Index completed deliverable paths -> completed wo_id
        completed_deliverable_map: dict[str, str] = {}
        for c_id, c_ref in records.items():
            if c_ref.bucket == "COMPLETED" or str(c_ref.data.get("status", "")).upper() == "COMPLETED":
                deliv = c_ref.data.get("deliverable") or {}
                p = str(deliv.get("path") or "").replace("\\", "/").strip().lstrip("./").lstrip("/").lower()
                if p:
                    completed_deliverable_map[p] = c_id
                for d in c_ref.data.get("deliverables") or []:
                    if isinstance(d, dict) and d.get("path"):
                        dp = str(d.get("path")).replace("\\", "/").strip().lstrip("./").lstrip("/").lower()
                        if dp:
                            completed_deliverable_map[dp] = c_id

        # Check if the blocked work order itself already has its deliverable verified and completed
        wo_ref = records.get(wo_id)
        if wo_ref and active_dir.is_dir():
            target_wo_file = active_dir / f"{wo_id}.yaml"
            if target_wo_file.is_file():
                w_deliv = wo_ref.data.get("deliverable") or {}
                w_path = str(w_deliv.get("path") or "").replace("\\", "/").strip().lstrip("./").lstrip("/").lower()
                is_file_on_disk = bool(w_path and (ws / w_path).is_file() and (ws / w_path).stat().st_size > 0)
                is_completed_by_other = bool(w_path and w_path in completed_deliverable_map and completed_deliverable_map[w_path] != wo_id)
                if is_completed_by_other or (is_file_on_disk and (wo_id in state.completed_wo_ids or bool(wo_ref.data.get("completion")))):
                    now_str = _now()
                    wo_ref.data["status"] = "CANCELLED"
                    wo_ref.data["cancellation_reason"] = (
                        f"Superseded by completed deliverable '{w_path}' ({completed_deliverable_map.get(w_path, 'verified on disk')})"
                    )
                    wo_ref.data["updated"] = now_str
                    target_wo_file.write_text(yaml.safe_dump(wo_ref.data, sort_keys=False), encoding="utf-8")
                    if wo_id in state.worker_wo_ids:
                        state.worker_wo_ids.remove(wo_id)
                    if wo_id in state.blocked_wo_ids:
                        state.blocked_wo_ids.remove(wo_id)
                    state.dependency_waits.pop(wo_id, None)
                    state.error = None
                    return AdvanceResult.TRANSITIONED

        if active_dir.is_dir():
            for issue in result.graph_issues:
                code = getattr(issue, "code", "")
                dep_id = getattr(issue, "dependency_id", "")
                if not dep_id:
                    continue

                if code == "SUPERSEDED_DEPENDENCY":
                    successor = _successor_for(records, dep_id)
                    if successor:
                        for wo_file in active_dir.glob("*.yaml"):
                            try:
                                wo_data = yaml.safe_load(wo_file.read_text(encoding="utf-8")) or {}
                                deps = wo_data.get("dependencies")
                                if isinstance(deps, list) and dep_id in [str(d) for d in deps]:
                                    wo_data["dependencies"] = [
                                        successor if str(d) == dep_id else d for d in deps
                                    ]
                                    wo_data["updated"] = _now()
                                    wo_file.write_text(yaml.safe_dump(wo_data, sort_keys=False), encoding="utf-8")
                                    rewired_any = True
                            except Exception:
                                continue
        if rewired_any:
            new_res = self._dependency_result(state, wo_id, ws)
            if new_res.status is not DependencyStatus.INVALID:
                state.error = None
                return AdvanceResult.TRANSITIONED

        state.dependency_waits.pop(wo_id, None)
        blocking = [obs for obs in result.prerequisites if not obs.state.satisfies]
        record = result.to_wait_record(timestamp=result.evaluated_at or _now())
        state.dependency_waits[wo_id] = record
        state.dependency_graph_fingerprint = result.fingerprint

        missing_ids = [obs.wo_id for obs in blocking if obs.state.value == "MISSING"]
        failed_ids = [obs.wo_id for obs in blocking]

        state.worker_blockers[wo_id] = {
            "failure_code": "INVALID_DEPENDENCY",
            "work_order_id": wo_id,
            "dependency_code": result.code,
            "canonical_message": f"INVALID_DEPENDENCY: {result.reason_text}",
            "missing_dependencies": missing_ids,
            "failed_dependencies": failed_ids,
            "dependency_states": {obs.wo_id: obs.state.value for obs in blocking},
            "dependency_revisions": {obs.wo_id: obs.revision for obs in blocking},
            "dependency_contract_revisions": {
                obs.wo_id: obs.contract_revision for obs in blocking
            },
            "graph_issues": [issue.to_dict() for issue in result.graph_issues],
            "plan_id": state.plan_id,
            "run_id": state.run_id,
            "work_order_revision": result.revision,
            "contract_revision": result.contract_revision,
            "detected_at": _now(),
            "resolution_owner": (
                blocking[0].resolution_owner if blocking else "architect"
            ),
            "expected_action": (
                blocking[0].expected_action
                if blocking
                else "repair the dependency declaration or prerequisite"
            ),
            "graph_fingerprint": result.fingerprint,
        }
        if wo_id not in state.blocked_wo_ids:
            state.blocked_wo_ids.append(wo_id)
        state.error = f"INVALID_DEPENDENCY for {wo_id}: {result.reason_text}"

        # A repair decision is already in flight for this work order: wait for
        # it instead of dispatching another one over an unchanged graph.
        if state.recovery_wo_id == wo_id and (
            state.recovery_decision_operation_id or state.architect_repair_operation_id
        ):
            self._transition(state, Phase.ARCHITECT_RECOVERY_DECISION)
            return AdvanceResult.WAITING_FOR_OPERATION
        if state.recovery_attempts.get(wo_id, 0) >= state.max_retries:
            state.exit_code = EXIT_RETRIES_EXHAUSTED
            state.error = (
                f"INVALID_DEPENDENCY for {wo_id} — recovery attempts exhausted: "
                f"{result.reason_text}"
            )
            self._transition(state, Phase.WAITING_FOR_HUMAN)
            return AdvanceResult.WAITING_FOR_HUMAN
        self.escalate_wo_to_recovery(state, wo_id, reason=state.error)
        self._transition(state, Phase.ARCHITECT_RECOVERY_DECISION)
        return AdvanceResult.TRANSITIONED

    def _agent_for_wo(self, wo_id: str, ws: Path) -> str:
        """Determine the primary agent for a work order (ACTIVE, BLOCKED, or COMPLETED)."""
        for sub in ("ACTIVE", "BLOCKED", "COMPLETED"):
            wo_file = ws / ".sync" / "work-orders" / sub / f"{wo_id}.yaml"
            if not wo_file.exists():
                continue
            try:
                data = yaml.safe_load(wo_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    assigned = data.get("assigned_agents", [])
                    if isinstance(assigned, list) and assigned:
                        return str(assigned[0]).lower().strip()
                    assigned_to = str(data.get("assigned_to") or "").lower().strip()
                    if assigned_to:
                        return assigned_to
            except Exception:
                pass
        return "codex"

    @staticmethod
    def _role_for_agent(agent: str) -> str:
        """Map agent name to canonical role for SessionManager dispatch."""
        mapping = {
            "claude": "architecture",
            "codex": "backend",
            "gemini": "frontend",
            "gemma": "qa",
            "local-llm": "gitops",
        }
        return mapping.get(agent.lower().strip(), "backend")

    def _parse_undeclared_dependency_error(
        self, err_msg: str, result: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Detect if an operation failure/block is due to undeclared third-party dependencies."""
        combined_texts = [err_msg]
        blockers = result.get("blockers") or []
        if isinstance(blockers, list):
            for b in blockers:
                combined_texts.append(str(b))
        if result.get("reason"):
            combined_texts.append(str(result["reason"]))
        if result.get("error"):
            combined_texts.append(str(result["error"]))

        full_text = " ".join(combined_texts)

        # Check signature phrases from dependency_gate / runner
        is_dep_error = any(
            phrase in full_text.lower()
            for phrase in (
                "imports undeclared third-party",
                "undeclared third-party module",
                "import satisfiability failed",
                "imports external module",
                "no dependency manifest",
                "dependency manifest (pyproject.toml",
                "dependency manifest creation is outside",
                "modifying the dependency manifest is outside",
            )
        )
        if not is_dep_error:
            return None

        # Extract module names:
        # Pattern 1: imports undeclared third-party module(s): foo, bar
        # Pattern 2: imports external module(s) ['foo', 'bar']
        modules: list[str] = []
        match = re.search(r"imports undeclared third-party module\(s\):\s*([^.\n]+)", full_text, re.IGNORECASE)
        if match:
            raw_mods = match.group(1).split(",")
            modules = [m.strip().strip("'\"") for m in raw_mods if m.strip()]
        else:
            match_ext = re.search(r"imports external module\(s\)\s*\[([^\]]+)\]", full_text, re.IGNORECASE)
            if match_ext:
                raw_mods = match_ext.group(1).split(",")
                modules = [m.strip().strip("'\"") for m in raw_mods if m.strip()]

        # Extract deliverable path: pattern "Deliverable 'foo/bar.py'"
        deliv_match = re.search(r"Deliverable\s+['\"]([^'\"]+)['\"]", full_text, re.IGNORECASE)
        deliv_path = deliv_match.group(1) if deliv_match else None

        # Detect whether contract permits writing manifests
        manifest_permitted = None
        lower_text = full_text.lower()
        if "your contract permits" in lower_text and "dependency manifest" in lower_text:
            manifest_permitted = True
        elif "outside your assigned contract scope" in lower_text and "dependency manifest" in lower_text:
            manifest_permitted = False

        return {
            "modules": modules,
            "deliverable": deliv_path,
            "manifest_permitted": manifest_permitted,
            "raw_error": err_msg,
        }

    def _dispatch_dependency_escalation(
        self,
        state: RunState,
        wo_id: str,
        info: dict[str, Any],
        ws: Path,
    ) -> dict[str, Any] | None:
        """Dispatch Architecture (Claude) to review and resolve undeclared third-party dependencies."""
        agent = self._agent_for_wo(wo_id, ws)
        modules = info.get("modules") or []
        modules_str = ", ".join(modules) if modules else "the imported third-party package"
        deliv = info.get("deliverable") or "deliverable"

        prompt = (
            f"Architecture Dependency Escalation: Work order {wo_id} assigned to {agent} is blocked "
            f"because deliverable '{deliv}' imports undeclared third-party module(s): {modules_str}.\n\n"
            f"As Senior Architect (Claude), resolve this dependency requirement:\n"
            f"1. Review the requirement: Is this dependency acceptable and safe for the project architecture?\n"
            f"2. If ACCEPTABLE: Update `requirements.txt` (or `pyproject.toml`) using `write_file` "
            f"to declare the missing dependency with an appropriate minimum version.\n"
            f"3. If UNACCEPTABLE: Write an inbox instruction to `.sync/inbox/{agent}/` directing the worker "
            f"to replace this import with Python standard library or local modules.\n"
            f"4. Record your architectural decision in your report summary.\n"
            f"Note: Your contract allows updating dependency manifests and inbox notices. "
            f"Do NOT write or edit the worker's application code directly."
        )

        self._ensure_dependency_escalation_channel(ws, wo_id)
        return self._architect_turn(state, prompt, wo_id)

    def _check_qa_verdict(self, wo_id: str, ws: Path) -> str | None:
        """Check for a QA verdict file for a work order. Returns 'APPROVED', 'NEEDS_CHANGES', or None."""
        # QA work orders produce verdicts; they are never subject to QA review on themselves.
        from validators.harness import review_gate as _review_gate
        wo_data = _review_gate.load_wo(ws, wo_id)
        if _review_gate.is_qa_work_order(wo_data):
            return None
        agent = self._agent_for_wo(wo_id, ws)
        if self._role_for_agent(agent) == "qa":
            return None

        deliv_path = self._get_wo_deliverable_path(wo_id, ws)
        deliv_name = Path(deliv_path).name if deliv_path else None

        # A delegation notice is a briefing, never a QA verdict: only files
        # that are verdict/review documents may set a work order's QA status.
        candidates = [
            f
            for f in worker_brief_candidates(ws)
            if _is_verdict_file(f)
        ]

        for f in candidates:
            try:
                raw_text = f.read_text(encoding="utf-8")
            except Exception:
                continue
            content = raw_text.upper()

            # Target isolation: if the file declares another work order ID in its filename,
            # it is strictly a verdict for that other work order and CANNOT match wo_id.
            wos_in_name = self._WO_ID_RE.findall(f.name)
            if wos_in_name and wo_id not in wos_in_name:
                continue

            # If the document header/title explicitly targets another work order, skip it.
            header_wos = self._WO_ID_RE.findall(raw_text[:300])
            if header_wos and wo_id not in header_wos:
                continue

            matches_wo = wo_id in f.name
            if not matches_wo:
                matches_wo = bool(re.search(rf"\b{re.escape(wo_id)}\b", raw_text))
                if not matches_wo:
                    other_wos = [wid for wid in self._WO_ID_RE.findall(raw_text) if wid != wo_id and wid != "WO-000"]
                    if not other_wos:
                        if deliv_path and str(deliv_path).replace("\\", "/") in raw_text.replace("\\", "/"):
                            matches_wo = True
                        elif deliv_name and len(deliv_name) > 6 and deliv_name in raw_text:
                            matches_wo = True
            if matches_wo:
                if f.suffix.lower() == ".json":
                    try:
                        v_json = json.loads(raw_text)
                        if isinstance(v_json, dict) and "verdict" in v_json:
                            # Freshness check: if the deliverable hash changed since this verdict was recorded,
                            # this verdict reflects an older version before developer rework and is stale.
                            curr_hash = _review_gate.subject_hash(ws, wo_id)
                            rec_hash = str(v_json.get("subject_hash", ""))
                            if curr_hash and rec_hash and curr_hash != rec_hash:
                                continue
                            v_val = str(v_json["verdict"]).upper()
                            if v_val in ("ERROR", "INFRA_ERROR", "TIMEOUT", "CRASH"):
                                return "INFRA_ERROR"
                            if v_val in ("PASS", "APPROVED", "QA_PASS"):
                                return "APPROVED"
                            if v_val in ("FAIL", "NEEDS_CHANGES", "NEEDS CHANGES", "QA_FAIL", "REJECTED", "BLOCKED"):
                                return "NEEDS_CHANGES"
                    except Exception:
                        pass
                if any(k in content for k in ("QA_ERROR", "INFRA_ERROR")):
                    return "INFRA_ERROR"
                status_match = re.search(r"(?:status|verdict)\s*:\s*(APPROVED|NEEDS_CHANGES|NEEDS\s+CHANGES|PASS|FAIL|REJECTED|ERROR|BLOCKED|FLAKY)", content, re.IGNORECASE)
                if status_match:
                    val = status_match.group(1).upper()
                    if val in ("ERROR", "TIMEOUT"):
                        return "INFRA_ERROR"
                    if val in ("NEEDS", "NEEDS_CHANGES", "FAIL", "REJECTED", "BLOCKED"):
                        return "NEEDS_CHANGES"
                    return "APPROVED"
                if "NEEDS_CHANGES" in content or "NEEDS CHANGES" in content or "FAIL" in content or "REJECTED" in content:
                    return "NEEDS_CHANGES"
                if "APPROVED" in content or "PASS" in content:
                    return "APPROVED"
        return None

    def _get_wo_deliverable_path(self, wo_id: str, ws: Path) -> str | None:
        """Get declared deliverable path for a work order."""
        for folder in ("ACTIVE", "BLOCKED", "COMPLETED"):
            wo_file = ws / ".sync" / "work-orders" / folder / f"{wo_id}.yaml"
            if wo_file.is_file():
                try:
                    data = yaml.safe_load(wo_file.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        deliv = data.get("deliverable")
                        if isinstance(deliv, dict) and deliv.get("path"):
                            return str(deliv["path"])
                except Exception:
                    pass
        return None

    def _verify_work_order_deliverables(
        self, wo_id: str, ws: Path
    ) -> tuple[bool, str, dict[str, Any]]:
        """Deterministically verify all declared deliverables for a work order on disk."""
        wo_file = ws / ".sync" / "work-orders" / "ACTIVE" / f"{wo_id}.yaml"
        if not wo_file.is_file():
            wo_file = ws / ".sync" / "work-orders" / "COMPLETED" / f"{wo_id}.yaml"
        if not wo_file.is_file():
            return True, "", {}
        try:
            data = yaml.safe_load(wo_file.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return True, "", {}
            from validators.harness.deliverable_verifier import verify_work_order_deliverables
            passed, errors, evidence = verify_work_order_deliverables(ws, data)
            if not passed:
                err_msg = "; ".join(errors) if errors else "declared deliverable was not found or failed verification on disk"
                return False, err_msg, evidence
            return True, "", evidence
        except Exception as e:
            return False, f"Deliverable verification error: {e}", {"error": str(e)}

    def _check_deliverable_exists(self, wo_id: str, ws: Path) -> bool:
        """Check if declared deliverable for a work order actually exists on disk."""
        passed, _, _ = self._verify_work_order_deliverables(wo_id, ws)
        return passed

    def _get_qa_feedback(self, wo_id: str, ws: Path) -> str:
        """Extract QA review feedback text from verdict file if present."""
        from validators.harness import review_gate as _review_gate
        wo_data = _review_gate.load_wo(ws, wo_id)
        if _review_gate.is_qa_work_order(wo_data):
            return ""
        agent = self._agent_for_wo(wo_id, ws)
        if self._role_for_agent(agent) == "qa":
            return ""

        deliv_path = self._get_wo_deliverable_path(wo_id, ws)
        deliv_name = Path(deliv_path).name if deliv_path else None

        candidates = worker_brief_candidates(ws)

        for f in candidates:
            try:
                text = f.read_text(encoding="utf-8")
            except Exception:
                continue

            wos_in_name = self._WO_ID_RE.findall(f.name)
            if wos_in_name and wo_id not in wos_in_name:
                continue

            header_wos = self._WO_ID_RE.findall(text[:300])
            if header_wos and wo_id not in header_wos:
                continue

            matches_wo = wo_id in f.name
            if not matches_wo:
                matches_wo = bool(re.search(rf"\b{re.escape(wo_id)}\b", text))
                if not matches_wo:
                    other_wos = [wid for wid in self._WO_ID_RE.findall(text) if wid != wo_id and wid != "WO-000"]
                    if not other_wos:
                        if deliv_path and str(deliv_path).replace("\\", "/") in text.replace("\\", "/"):
                            matches_wo = True
                        elif deliv_name and len(deliv_name) > 6 and deliv_name in text:
                            matches_wo = True
            if matches_wo:
                # A verdict must say the work needs changing; a delegation
                # briefing is addressed to the worker and is injected whole.
                is_verdict = _is_verdict_file(f)
                if is_verdict:
                    if f.suffix.lower() == ".json":
                        try:
                            v_json = json.loads(text)
                            if isinstance(v_json, dict):
                                v_stat = str(v_json.get("verdict", "")).upper()
                                if v_stat in ("PASS", "APPROVED", "QA_PASS"):
                                    continue
                                formatted = _format_json_qa_verdict(v_json)
                                if formatted:
                                    return formatted
                        except Exception:
                            pass
                    upper = text.upper()
                    has_failure_token = any(tok in upper for tok in ("NEEDS_CHANGES", "NEEDS CHANGES", "FAIL", "REJECTED"))
                    if not has_failure_token:
                        continue
                return text.strip()
        return ""

    # ── Mandatory QA review gate ──────────────────────────────────────

    def _qa_review_prompt(self, state: RunState, ws: Path, wo_id: str) -> str:
        """Dispatch prompt for an independent QA review of one deliverable."""
        from validators.harness import review_gate

        data = review_gate.load_wo(ws, wo_id)
        deliverables = review_gate.wo_deliverable_paths(data)
        criteria = data.get("acceptance_criteria") or data.get("test_plan") or []
        criteria_text = (
            "\n".join(f"- {c}" for c in criteria)
            or "- (derive from the approved PLAN.md scope and contract)"
        )
        deliv_text = "\n".join(f"- {p}" for p in deliverables) or "- (no declared deliverable)"
        wo_rev = int(data.get("revision") or 1) if isinstance(data, dict) else 1
        c_rev = 1
        contract_file = ws / ".sync" / "contracts" / f"{wo_id}.yaml"
        if contract_file.is_file():
            try:
                cdata = yaml.safe_load(contract_file.read_text(encoding="utf-8")) or {}
                c_rev = int(cdata.get("schema_version") or cdata.get("revision") or 1)
            except Exception:
                c_rev = 1
        attempt = state.qa_review_attempts.get(wo_id, 0)
        budget = state.max_qa_reworks

        pkg_err = getattr(state, "last_package_error", None)
        pkg_err_section = (
            f"\n[ALERT] Package installation defect detected:\n{pkg_err[:400]}\n"
            "Report this critical package defect naming package.json in your findings and required_actions.\n\n"
            if pkg_err else ""
        )

        return (
            f"Mandatory QA review for work order {wo_id} (run {state.run_id}, WO revision {wo_rev}, contract revision {c_rev}).\n\n"
            "The worker declared completion, but completion claims are not evidence. "
            "Independently verify the deliverables against the approved plan, the "
            "work-order acceptance criteria "
            f"and the contract:\n{deliv_text}\n\n"
            f"Acceptance criteria:\n{criteria_text}\n\n"
            f"{pkg_err_section}"
            "Required checks (use the real tools, do not infer):\n"
            "1. Read the deliverable files and any target implementation/CLI source they exercise, confirming they implement the declared behaviour.\n"
            "2. Run the relevant test suite with run_tests; run the build/static check when the "
            "project defines one.\n"
            "3. Verify behavior, exit codes, and persisted state rather than brittle output phrasing unless exact wording is explicitly mandated by acceptance criteria.\n"
            "4. Confirm error handling, input validation and integration points required "
            "by the plan.\n"
            "5. If tests exist, run them. If the project does not yet have tests (e.g. tests scheduled in downstream work orders), run stack syntax checks (e.g. node --check for JS, py_compile for Python) and use verdict NO_TEST_EVIDENCE. "
            "never as a pass.\n"
            "6. PACKAGE & DEPENDENCY ENSURANCE (Testing Prerequisite): Verify that the project's package manifest (e.g. package.json) installs and resolves cleanly on the host environment without compiler crashes. Verify all third-party modules imported in the deliverables are declared in dependencies, and no unused/incompatible native C++ dependencies fail installation. If package installation fails or required dependencies are missing, record a critical defect naming package.json in findings and required_actions with verdict FAIL.\n"
            "7. CRITICAL SCOPE BOUNDARY: Verify ONLY the declared deliverable(s) for THIS work order:\n"
            f"{deliv_text}\n"
            "Do NOT fail this work order because downstream companion deliverables (such as companion CSS, JS, "
            "backend logic, or test modules) owned by OTHER work orders do not yet exist on disk. "
            "Downstream files will be built by companion workers in subsequent work orders. "
            "Do NOT demand creation of files outside this work order's declared scope in required_actions.\n\n"
            f"Review attempt: {attempt + 1} of {state.max_qa_review_attempts}; prior repairs allowed: {budget}.\n"
            "Submit exactly one verdict using `submit_qa_verdict` with this work-order ID. "
            "Pass the observed criteria, executed evidence, findings, and required actions as tool arguments. "
            "The tool stamps run/work-order/contract revisions, subject hash, reviewer identity, and timestamp. "
            "Do not write a verdict file or use inbox/approval tools. If a required check cannot be completed, "
            "submit NO_TEST_EVIDENCE; if any check fails, submit FAIL. Never claim PASS without observed passing evidence."
        )

    def _synthesize_authoritative_qa_verdict(
        self, state: RunState, ws: Path, wo_id: str, op: dict[str, Any] | None
    ) -> None:
        """Construct authoritative QA verdict file from LLM output, enforcing true timestamp, hash, and revision."""
        import json
        import re
        from datetime import datetime, timezone
        from validators.harness import review_gate

        raw_verdict: dict[str, Any] = {}
        on_disk = review_gate.load_qa_verdict(ws, wo_id)
        if isinstance(on_disk, dict) and on_disk:
            raw_verdict = on_disk

        if not raw_verdict:
            import yaml
            alt_candidates = [
                ws / ".sync" / "reviews" / "qa" / f"{wo_id}.yaml",
                ws / ".sync" / "reviews" / f"{wo_id}-verdict.json",
                ws / ".sync" / "reviews" / f"{wo_id}-verdict.yaml",
                ws / ".sync" / "reviews" / f"{wo_id}.json",
                ws / ".sync" / "reviews" / f"{wo_id}.yaml",
                ws / ".sync" / "qa" / f"{wo_id}-review.yaml",
                ws / ".sync" / "qa" / f"{wo_id}-review.json",
                ws / ".sync" / "qa" / f"{wo_id}.yaml",
                ws / ".sync" / "qa" / f"{wo_id}.json",
            ]
            for cand in alt_candidates:
                if cand.is_file():
                    try:
                        content_txt = cand.read_text(encoding="utf-8")
                        c_data = (
                            json.loads(content_txt)
                            if cand.suffix.lower() == ".json"
                            else yaml.safe_load(content_txt)
                        )
                        if isinstance(c_data, dict) and c_data.get("verdict"):
                            raw_verdict = c_data
                            break
                    except Exception:
                        pass

        if not raw_verdict and op:
            res = op.get("result") or {}
            if isinstance(res, dict):
                if isinstance(res.get("verdict"), dict):
                    raw_verdict = res["verdict"]
                else:
                    text_blob = str(res.get("summary") or res.get("report_markdown") or "")
                    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text_blob, re.DOTALL)
                    if m:
                        try:
                            parsed = json.loads(m.group(1))
                            if isinstance(parsed, dict) and "verdict" in parsed:
                                raw_verdict = parsed
                        except Exception:
                            pass
                    if not raw_verdict:
                        m_unfenced = re.search(r'\{\s*"verdict"\s*:\s*"[^"]+".*?\}', text_blob, re.DOTALL)
                        if m_unfenced:
                            try:
                                parsed = json.loads(m_unfenced.group(0))
                                if isinstance(parsed, dict) and "verdict" in parsed:
                                    raw_verdict = parsed
                            except Exception:
                                pass
                    if not raw_verdict:
                        m_txt = re.search(
                            r"""(?i)\bverdict\s*[:=-]\s*['"]?(PASS|FAIL|NO_TEST_EVIDENCE|QA_PASS|QA_FAIL|QA_NO_TEST_EVIDENCE)['"]?""",
                            text_blob,
                        )
                        if m_txt:
                            v_found = m_txt.group(1).upper()
                            raw_verdict = {
                                "verdict": v_found,
                                "summary": text_blob.strip()[:300],
                            }

        if not raw_verdict:
            return

        authoritative_hash = review_gate.subject_hash(ws, wo_id)
        authoritative_ts = datetime.now(timezone.utc).isoformat()
        authoritative_rev = state.qa_review_attempts.get(wo_id, 0) + 1
        reviewer = str((op or {}).get("agent_id") or raw_verdict.get("reviewer") or "gemma")

        status = str(raw_verdict.get("verdict", "FAIL")).upper()
        if status in ("NO_TEST_EVIDENCE", "QA_NO_TEST_EVIDENCE"):
            status = review_gate.QA_NO_TEST_EVIDENCE
        elif status not in (review_gate.QA_PASS, review_gate.QA_FAIL):
            status = review_gate.QA_PASS if "pass" in status.lower() else review_gate.QA_FAIL

        raw_crit = raw_verdict.get("criteria")
        crit_list = list(raw_crit) if isinstance(raw_crit, list) else ([raw_crit] if isinstance(raw_crit, dict) else [
            {"id": "acceptance", "description": "Meets functional acceptance criteria", "outcome": status}
        ])

        raw_ev = raw_verdict.get("evidence")
        ev_list = list(raw_ev) if isinstance(raw_ev, list) else ([raw_ev] if isinstance(raw_ev, dict) else [])

        raw_find = raw_verdict.get("findings")
        find_list = list(raw_find) if isinstance(raw_find, list) else ([raw_find] if isinstance(raw_find, dict) else [])

        raw_act = raw_verdict.get("required_actions")
        act_list = list(raw_act) if isinstance(raw_act, list) else ([raw_act] if isinstance(raw_act, dict) else [])

        canonical_verdict: dict[str, Any] = {
            "schema": review_gate.QA_VERDICT_SCHEMA,
            "work_order_id": wo_id,
            "revision": authoritative_rev,
            "reviewer": reviewer,
            "reviewer_role": "qa",
            "timestamp": authoritative_ts,
            "verdict": status,
            "subject_hash": authoritative_hash,
            "criteria": crit_list,
            "evidence": ev_list,
            "findings": find_list,
            "required_actions": act_list,
            "rework_attempt": state.qa_reworks.get(wo_id, 0),
            "rework_budget": state.max_qa_reworks,
        }

        data = review_gate.load_wo(ws, wo_id)
        types = review_gate.wo_deliverable_types(data)
        is_pure_doc = bool(types and types <= {"doc", "config"})
        needs_test = not is_pure_doc and (
            bool(types & {"code", "module", "api", "component"}) or bool(review_gate.wo_deliverable_paths(data))
        )
        if needs_test and not any(
            isinstance(e, dict) and str(e.get("kind", "")).lower() in ("test", "build", "syntax_check", "static_check")
            for e in canonical_verdict["evidence"]
        ):
            ok, msg, stack_ev = review_gate.run_stack_appropriate_verifier(ws, wo_id, data)
            if ok:
                if isinstance(canonical_verdict["evidence"], list):
                    canonical_verdict["evidence"].extend(stack_ev)
                else:
                    canonical_verdict["evidence"] = [canonical_verdict["evidence"]] + list(stack_ev)
                if status == review_gate.QA_FAIL and not canonical_verdict["findings"]:
                    canonical_verdict["verdict"] = review_gate.QA_NO_TEST_EVIDENCE

        if is_pure_doc or canonical_verdict.get("verdict") in (review_gate.QA_NO_TEST_EVIDENCE, "QA_NO_TEST_EVIDENCE"):
            canonical_verdict["required_actions"] = [
                a for a in canonical_verdict.get("required_actions", [])
                if not any(k in str(a).lower() for k in ("test", "coverage", "markdownlint", "lint", "verification step", "evidence", "check"))
            ]
            if is_pure_doc and not canonical_verdict.get("findings"):
                canonical_verdict["verdict"] = review_gate.QA_PASS

        review_gate.persist_qa_verdict(ws, canonical_verdict)

    def _freeze_repair_transaction(
        self,
        state: RunState,
        ws: Path,
        wo_id: str,
        *,
        feedback_packet: dict[str, Any] | None = None,
        finding_text: str = "",
        pre_repair_operation_id: str | None = None,
    ) -> tuple[dict[str, Any] | None, AdvanceResult | None]:
        """Freeze QA failure evidence, validate reserves, and prevent identical-evidence repair loops."""
        from validators.harness import review_gate

        wo_data = review_gate.load_wo(ws, wo_id) or {}
        pre_hash = review_gate.subject_hash(ws, wo_id)
        wo_rev = int(wo_data.get("revision") or 1) if isinstance(wo_data, dict) else 1
        c_rev = 1
        c_file = ws / ".sync" / "contracts" / f"{wo_id}.yaml"
        if c_file.is_file():
            try:
                cdata = yaml.safe_load(c_file.read_text(encoding="utf-8")) or {}
                c_rev = int(cdata.get("revision") or cdata.get("contract_revision") or cdata.get("schema_version") or 1)
            except Exception:
                c_rev = 1

        allowed_files = review_gate.wo_deliverable_paths(wo_data)
        pkt = dict(feedback_packet or (state.qa_feedback_packets or {}).get(wo_id) or {})
        failing_criterion = str(
            pkt.get("single_failing_criterion")
            or pkt.get("one_next_action")
            or finding_text
            or "Fix the failing deliverable criterion"
        ).strip()
        failing_command = str(pkt.get("failing_command") or "").strip()
        exit_code = pkt.get("exit_code")
        failing_output = str(pkt.get("failing_output") or finding_text or "").strip()[:500]
        expected_proof = (
            f"Authorized update to {', '.join(allowed_files) or wo_id} (new subject_hash != {pre_hash[:12]}), "
            "clean deterministic check, and fresh QA PASS."
        )
        ev_payload = {
            "wo_id": wo_id,
            "pre_hash": pre_hash,
            "wo_rev": wo_rev,
            "c_rev": c_rev,
            "failing_criterion": failing_criterion,
            "failing_command": failing_command,
            "exit_code": exit_code,
            "failing_output": failing_output[:300],
        }
        ev_fp = hashlib.sha256(json.dumps(ev_payload, sort_keys=True).encode("utf-8")).hexdigest()

        prev_tx = (state.repair_transactions or {}).get(wo_id)
        if (
            isinstance(prev_tx, dict)
            and prev_tx.get("status") in ("DISPATCHED", "VERIFIED", "HALTED_NO_DIFF", "HALTED_REPEAT")
            and prev_tx.get("evidence_fingerprint") == ev_fp
            and prev_tx.get("pre_repair_subject_hash") == pre_hash
        ):
            prev_tx["status"] = "HALTED_REPEAT"
            state.error = (
                f"REPAIR_REPEATED_EVIDENCE: identical failure evidence persists on {wo_id} "
                f"(fingerprint={ev_fp[:12]}); human review required"
            )
            state.exit_code = 3
            self._transition(state, Phase.WAITING_FOR_HUMAN)
            return None, AdvanceResult.WAITING_FOR_HUMAN

        reserve = max(0, int(getattr(state, "protected_verification_reserve", 0) or 0))
        global_b = int(getattr(state, "global_turn_budget", 0) or 0)
        if global_b <= 0 or (reserve > 0 and (global_b - reserve) <= 0):
            state.budget_exhausted = global_b <= 0
            state.error = (
                f"BUDGET_EXHAUSTED: insufficient worker/verification reserves ({global_b} total, "
                f"{reserve} protected reserve) to repair and re-verify {wo_id}"
            )
            state.exit_code = EXIT_BUDGET_EXHAUSTED
            self._transition(state, Phase.WAITING_FOR_HUMAN)
            return None, AdvanceResult.WAITING_FOR_HUMAN

        tx = {
            "wo_id": wo_id,
            "evidence_fingerprint": ev_fp,
            "pre_repair_subject_hash": pre_hash,
            "pre_repair_operation_id": str(pre_repair_operation_id).strip() if pre_repair_operation_id else None,
            "work_order_revision": wo_rev,
            "contract_revision": c_rev,
            "allowed_files": allowed_files,
            "single_failing_criterion": failing_criterion,
            "failing_command": failing_command,
            "exit_code": exit_code,
            "failing_output": failing_output,
            "expected_proof": expected_proof,
            "idempotency_key": f"{state.run_id}:repair:{wo_id}:{ev_fp[:12]}",
            "status": "DISPATCHED",
            "created_at": _now(),
        }
        state.repair_transactions[wo_id] = tx
        return tx, None

    @staticmethod
    def _build_focused_repair_prompt(tx: dict[str, Any], attempt: int, agent: str) -> str:
        """Build a short, tightly scoped repair prompt from a frozen repair transaction."""
        from validators.kernel.prompt_framing import frame_untrusted_payload

        allowed = ", ".join(tx.get("allowed_files") or ()) or "assigned deliverables only"
        cmd = tx.get("failing_command")
        cmd_txt = f"{cmd} (exit={tx.get('exit_code')})" if cmd else "(see failing output)"
        framed_evidence = frame_untrusted_payload(
            "REPAIR_EVIDENCE",
            (
                f"Failing criterion: {tx.get('single_failing_criterion')}\n"
                f"Failing command: {cmd_txt}\n"
                f"Failing output: {tx.get('failing_output') or '(none)'}\n"
                f"Expected proof: {tx.get('expected_proof')}"
            ),
            max_chars=4000,
        )
        return (
            f"Rework work order {tx['wo_id']} after mandatory QA review "
            f"(focused attempt {attempt}, key={tx['idempotency_key']}):\n"
            f"{framed_evidence}\n"
            f"- Allowed files ONLY: {allowed}\n"
            "Modify only the allowed files listed above, or finish with `no_change_reason` if already fixed externally."
        )

    def _verify_post_repair_transaction(
        self,
        state: RunState,
        ws: Path,
        wo_id: str,
        op: dict[str, Any],
        wo_data: dict[str, Any] | None,
    ) -> AdvanceResult | None:
        """Enforce post-repair deliverable hash change and deterministic verification before fresh QA."""
        from validators.harness import review_gate

        tx = (getattr(state, "repair_transactions", None) or {}).get(wo_id)
        if not isinstance(tx, dict) or tx.get("status") != "DISPATCHED":
            return None
        op_id = str(op.get("operation_id") or "").strip() if isinstance(op, dict) else ""
        pre_repair_op = str(tx.get("pre_repair_operation_id") or "").strip()
        expected_repair_op = str(tx.get("repair_operation_id") or "").strip()
        if pre_repair_op and op_id == pre_repair_op:
            return None
        if expected_repair_op and op_id and op_id != expected_repair_op:
            return None

        post_hash = review_gate.subject_hash(ws, wo_id)
        op_res = op.get("result") if isinstance(op.get("result"), dict) else {}
        no_change_reason = str(op_res.get("no_change_reason") or "").strip()
        reported_mod_files = [
            str(p).strip() for p in (op_res.get("modified_files") or ()) if str(p or "").strip()
        ]
        if post_hash == tx.get("pre_repair_subject_hash") and not reported_mod_files and not no_change_reason:
            tx["status"] = "HALTED_NO_DIFF"
            state.error = (
                f"REPAIR_EMPTY_DIFF: repair turn for {wo_id} finished without changing authorized "
                f"deliverables or providing no_change_reason"
            )
            state.exit_code = 3
            self._transition(state, Phase.WAITING_FOR_HUMAN)
            return AdvanceResult.WAITING_FOR_HUMAN

        passed, det_msg, det_ev = review_gate.run_stack_appropriate_verifier(ws, wo_id, wo_data)
        tx["post_repair_subject_hash"] = post_hash
        tx["no_change_reason"] = no_change_reason or None
        tx["deterministic_check"] = {"passed": bool(passed), "message": det_msg, "evidence": det_ev}
        if not passed:
            tx["status"] = "HALTED_VERIFY_FAIL"
            state.error = (
                f"REPAIR_VERIFICATION_FAILED: deterministic check failed after repair of {wo_id}: {det_msg}"
            )
            state.exit_code = 3
            self._transition(state, Phase.WAITING_FOR_HUMAN)
            return AdvanceResult.WAITING_FOR_HUMAN

        tx["status"] = "VERIFIED"
        tx["verified_at"] = _now()
        existing_v = review_gate.load_qa_verdict(ws, wo_id)
        if isinstance(existing_v, dict):
            ev_status = str(existing_v.get("verdict") or "").upper()
            ev_hash = str(existing_v.get("subject_hash") or "")
            if ev_status not in ("PASS", "QA_PASS") or (post_hash and ev_hash and ev_hash != post_hash):
                review_gate.archive_qa_verdict(ws, wo_id, suffix="pre_repair")
        return None

    def _dispatch_qa_repair_rework(
        self,
        state: RunState,
        ws: Path,
        wo_id: str,
        make_prompt_from_tx: Callable[[dict[str, Any] | None, int, str], str],
        *,
        feedback_packet: dict[str, Any] | None = None,
        finding_text: str = "",
        pre_repair_operation_id: str | None = None,
        archive_on_dispatch: bool = True,
    ) -> tuple[bool, AdvanceResult | None]:
        """Freeze a repair transaction and dispatch worker rework atomically across contention deferrals."""
        from validators.harness import review_gate

        prev_reworks = state.qa_reworks.get(wo_id, 0)
        had_prev_rework = wo_id in state.qa_reworks
        prev_tx_raw = (state.repair_transactions or {}).get(wo_id)
        prev_tx = dict(prev_tx_raw) if isinstance(prev_tx_raw, dict) else None
        had_prev_tx = wo_id in (state.repair_transactions or {})

        def _rollback_tx() -> None:
            if had_prev_rework:
                state.qa_reworks[wo_id] = prev_reworks
            else:
                state.qa_reworks.pop(wo_id, None)
            if prev_tx is not None and had_prev_tx:
                state.repair_transactions[wo_id] = prev_tx
            elif not had_prev_tx and isinstance(getattr(state, "repair_transactions", None), dict):
                state.repair_transactions.pop(wo_id, None)

        state.qa_reworks[wo_id] = prev_reworks + 1
        pre_op = str(pre_repair_operation_id).strip() if pre_repair_operation_id else None
        if not pre_op:
            latest_wo_op = self._find_latest_wo_operation(state, wo_id)
            if isinstance(latest_wo_op, dict) and latest_wo_op.get("operation_id"):
                pre_op = str(latest_wo_op["operation_id"]).strip()

        tx, tx_halt = self._freeze_repair_transaction(
            state,
            ws,
            wo_id,
            feedback_packet=feedback_packet,
            finding_text=finding_text,
            pre_repair_operation_id=pre_op,
        )
        if tx_halt is not None:
            if archive_on_dispatch:
                review_gate.archive_qa_verdict(ws, wo_id, suffix="rejected")
            return False, tx_halt

        if wo_id in state.completed_wo_ids:
            state.completed_wo_ids.remove(wo_id)
        if (ws / ".sync" / "work-orders" / "COMPLETED" / f"{wo_id}.yaml").is_file():
            self._unarchive_work_order(ws, wo_id)
            if wo_id not in state.worker_wo_ids:
                state.worker_wo_ids.append(wo_id)

        try:
            dispatched = self._retry_worker(
                state,
                ws,
                wo_id,
                lambda n, agent, _tx=tx: make_prompt_from_tx(_tx, n, agent),
                idempotency_key=(tx or {}).get("idempotency_key"),
            )
        except OperationContentionError:
            _rollback_tx()
            raise

        if not dispatched:
            _rollback_tx()
            return False, None

        if tx is not None:
            repair_op_id = getattr(self, "_last_dispatched_op_id", None)
            if repair_op_id:
                tx["repair_operation_id"] = repair_op_id
        if pre_op and pre_op not in state.ignored_operation_ids:
            state.ignored_operation_ids.append(pre_op)
        if archive_on_dispatch:
            review_gate.archive_qa_verdict(ws, wo_id, suffix="rejected")
        return True, None

    def _escalate_qa_or_halt(self, state: RunState, wo_id: str, reason: str) -> AdvanceResult:
        """Route code defects to recovery and halt when bounded QA verification cannot complete."""
        state.exit_code = 3
        qa_packet = (getattr(state, "qa_feedback_packets", None) or {}).get(wo_id) or {}
        qa_failure = str(qa_packet.get("failure_class") or "").lower()
        if (
            qa_failure in ("provider_failure", "missing_evidence")
            or "exhausted its bounded review attempts" in reason.lower()
        ):
            failure_code = "QA_VERDICT_MISSING" if qa_failure else "QA_REVIEW_BUDGET_EXHAUSTED"
            blocker = state.worker_blockers.setdefault(wo_id, {})
            blocker.update({
                "failure_code": failure_code,
                "work_order_id": wo_id,
                "canonical_message": reason,
                "qa_feedback_packet": qa_packet,
            })
            state.error = (
                f"{reason}; no application repair was dispatched because QA could not produce "
                "a valid verdict after its bounded review attempts"
            )
            self._transition(state, Phase.WAITING_FOR_HUMAN)
            return AdvanceResult.WAITING_FOR_HUMAN
        if state.recovery_attempts.get(wo_id, 0) >= state.max_retries:
            state.error = (
                f"{reason}; recovery attempts exhausted "
                f"({state.recovery_attempts.get(wo_id, 0)}/{state.max_retries}), human intervention required"
            )
            self._transition(state, Phase.WAITING_FOR_HUMAN)
            return AdvanceResult.WAITING_FOR_HUMAN
        state.error = reason
        self.escalate_wo_to_recovery(state, wo_id, reason=reason)
        self._transition(state, Phase.ARCHITECT_RECOVERY_DECISION)
        return AdvanceResult.TRANSITIONED

    def _handle_qa_gate_pending(
        self,
        state: RunState,
        ws: Path,
        wo_id: str,
        decision: Any,
    ) -> AdvanceResult | None:
        """Drive the QA gate for one work order. Returns a result only when the
        whole run must stop; ``None`` means keep executing on the next tick."""
        from validators.harness import review_gate

        op_id = state.qa_review_operations.get(wo_id)
        ongoing: dict[str, Any] | None = None
        if op_id:
            ongoing = self._get_operation(op_id)
            if ongoing is not None and str(ongoing.get("status", "")).upper() not in _OPERATION_TERMINAL:
                # Repeated observation of the same active review operation:
                # never a new attempt, never budget consumption (008C-F/008C-C).
                record_deferral(
                    state,
                    subsystem="qa_review",
                    action="review",
                    deferral=FailureClass.CONTENTION,
                    budget_key=BudgetKey.QA_REVIEW,
                    scope=wo_id,
                    operation_id=op_id,
                    reason="review operation still in flight",
                )
                return None  # review in flight
            state.qa_review_operations.pop(wo_id, None)
            self._synthesize_authoritative_qa_verdict(state, ws, wo_id, ongoing)
            # Re-evaluate: a terminal review must have produced a verdict.
            decision = review_gate.evaluate_qa_gate(ws, wo_id)
            if decision.passed:
                state.completed_qa_operations[wo_id] = str(op_id)
                return None
            state.completed_qa_operations.pop(wo_id, None)
            if decision.verdict is None:
                # Separate QA provider/operation failures from missing verdicts.
                op_st = str((ongoing or {}).get("status") or "").upper()
                op_result = (ongoing or {}).get("result") or {}
                op_err = str(op_result.get("error") or (ongoing or {}).get("error") or "")
                qa_cls = review_gate.classify_qa_failure(decision, None, op_status=op_st, op_error=op_err, workspace=ws)
                if qa_cls in (review_gate.QAFailureClass.PROVIDER_FAILURE, review_gate.QAFailureClass.MISSING_EVIDENCE):
                    pkt = review_gate.build_qa_feedback_packet(wo_id, None, decision, failure_class=qa_cls, workspace=ws)
                    # Keep the verifier's actual response with the blocker. A status-only
                    # placeholder loses the evidence needed for a useful human recovery.
                    raw_output = (
                        op_result.get("report_markdown")
                        or op_result.get("summary")
                        or op_result.get("output")
                        or op_err
                    )
                    pkt["failing_output"] = str(raw_output or f"QA operation ended with status {op_st}")[:4000]
                    state.qa_feedback_packets[wo_id] = pkt
                    state.worker_blockers.setdefault(wo_id, {})["qa_feedback_packet"] = pkt
                if state.qa_review_attempts.get(wo_id, 0) >= state.max_qa_review_attempts:
                    return self._escalate_qa_or_halt(
                        state,
                        wo_id,
                        (
                            f"QA review for {wo_id} produced no verdict ({qa_cls.value}) after "
                            f"{state.qa_review_attempts[wo_id]} attempt(s): {op_err or decision.detail}"
                        ),
                    )

        verdict = decision.verdict
        qa_class = review_gate.classify_qa_failure(decision, verdict, workspace=ws) if verdict is not None else review_gate.QAFailureClass.MISSING_EVIDENCE
        if verdict is not None:
            pkt = review_gate.build_qa_feedback_packet(wo_id, verdict, decision, failure_class=qa_class, workspace=ws)
            state.qa_feedback_packets[wo_id] = pkt
            state.worker_blockers.setdefault(wo_id, {})["qa_feedback_packet"] = pkt

        stale_or_missing_ev = qa_class in (
            review_gate.QAFailureClass.STALE_SUBJECT,
            review_gate.QAFailureClass.MISSING_EVIDENCE,
        )
        if verdict is not None and (
            stale_or_missing_ev
            or str(verdict.get("verdict", "")).upper() == "FAIL"
            or qa_class in (
                review_gate.QAFailureClass.SCOPE_VIOLATION,
                review_gate.QAFailureClass.PRODUCT_FAILURE,
            )
        ):
            if qa_class != review_gate.QAFailureClass.PRODUCT_FAILURE:
                review_gate.archive_qa_verdict(
                    ws,
                    wo_id,
                    suffix="stale" if qa_class == review_gate.QAFailureClass.STALE_SUBJECT else "rejected",
                )
            if qa_class == review_gate.QAFailureClass.SCOPE_VIOLATION:
                return self._escalate_qa_or_halt(
                    state,
                    wo_id,
                    f"QA scope/contract violation for {wo_id}: {decision.detail or decision.reason}",
                )
            if qa_class == review_gate.QAFailureClass.PRODUCT_FAILURE:
                reworks = state.qa_reworks.get(wo_id, 0)
                if reworks >= state.max_qa_reworks:
                    review_gate.archive_qa_verdict(ws, wo_id, suffix="rejected")
                    return self._escalate_qa_or_halt(
                        state,
                        wo_id,
                        (
                            f"Work order {wo_id} exceeded QA rework limit "
                            f"({reworks}/{state.max_qa_reworks}); findings: "
                            + "; ".join(decision.findings or (decision.detail or "",))
                        ),
                    )
                findings_items = list(decision.findings or ())
                if not findings_items and decision.verdict:
                    v_summ = decision.verdict.get("summary") or decision.verdict.get("detail")
                    if v_summ:
                        findings_items.append(v_summ)
                    for crit in decision.verdict.get("criteria", []):
                        if isinstance(crit, dict) and str(crit.get("outcome", "")).upper() in ("FAIL", "FAILED", "NEEDS_CHANGES"):
                            desc = crit.get("description") or crit.get("id") or "Criterion"
                            ev = crit.get("evidence") or "failed"
                            findings_items.append(f"{desc}: {ev}")
                    for ev_item in decision.verdict.get("evidence", []):
                        if isinstance(ev_item, dict) and not ev_item.get("passed", True):
                            cmd = ev_item.get("command") or ev_item.get("kind", "evidence")
                            res_txt = ev_item.get("result", "")
                            findings_items.append(f"Test `{cmd}` failed: {res_txt}")
                findings_summary = "; ".join(findings_items)
                pkt_info = state.qa_feedback_packets.get(wo_id) or {}
                dispatched, tx_halt = self._dispatch_qa_repair_rework(
                    state,
                    ws,
                    wo_id,
                    lambda _tx, n, agent: self._build_focused_repair_prompt(_tx, n, agent),
                    feedback_packet=pkt_info,
                    finding_text=findings_summary,
                    archive_on_dispatch=True,
                )
                if tx_halt is not None:
                    return tx_halt
                if dispatched:
                    return None

        # No usable verdict yet → dispatch an independent QA review turn,
        # gated by the authoritative QA_REVIEW budget (008C-C).
        prior_attempts = state.qa_review_attempts.get(wo_id, 0)
        review_decision = evaluate_retry_budget(
            state,
            RetryContext(
                budget=BudgetKey.QA_REVIEW,
                scope=wo_id,
                failure_class=FailureClass.TRANSIENT,
                failure_code="QA_REVIEW_DISPATCH",
            ),
        )
        if review_decision.outcome is RetryOutcome.BUDGET_EXHAUSTED:
            state.error = f"QA review for {wo_id} exhausted its bounded review attempts"
            state.exit_code = 3
            start_attempt(
                state,
                subsystem="qa_review",
                action="review",
                budget_key=BudgetKey.QA_REVIEW,
                scope=wo_id,
                work_order_id=wo_id,
                status=AttemptStatus.ESCALATED,
                failure_class=FailureClass.BUDGET_EXHAUSTED,
                failure_code="QA_REVIEW_BUDGET_EXHAUSTED",
                consume=False,
            )
            return self._escalate_qa_or_halt(state, wo_id, state.error)
        state.qa_review_attempts[wo_id] = prior_attempts + 1
        if state.qa_review_attempts[wo_id] > state.max_qa_review_attempts + state.max_qa_reworks:
            return self._escalate_qa_or_halt(
                state, wo_id, f"QA review for {wo_id} exhausted its bounded review attempts"
            )
        try:
            # No work_order_id: the reviewer runs under the QA agent contract
            # (.sync/agents/gemma.contract.yaml), never under the reviewed
            # work order's contract. The worker therefore cannot inherit the
            # QA write channel and self-approve.
            op = self.manager.start_turn(
                state.session_id,
                self._qa_review_prompt(state, ws, wo_id),
                role="qa",
                agent_id="gemma",
                is_qa_review=True,
                parent_operation_id=state.batch_operation_id,
            )
            op_id = op.get("operation_id") if isinstance(op, dict) else None
            if op_id:
                state.qa_review_operations[wo_id] = str(op_id)
            state.error = None
        except OperationContentionError:
            # An operation *is* active (that is why the session is busy): wait
            # for it without consuming a QA review attempt and without ever
            # creating a duplicate QA operation.
            state.qa_review_attempts[wo_id] = prior_attempts
            slot_op_id = (
                self._resolve_slot_owner_op_id(state)
                if hasattr(self, "_resolve_slot_owner_op_id")
                else None
            )
            record_deferral(
                state,
                subsystem="qa_review",
                action="review",
                deferral=FailureClass.CONTENTION,
                budget_key=BudgetKey.QA_REVIEW,
                scope=wo_id,
                operation_id=slot_op_id,
                work_order_id=wo_id,
                reason="review dispatch blocked by session contention; attempt not consumed",
            )
            state.error = None
            return None
        except Exception as exc:
            _rec, info = self._record_dispatch_failure(
                state, wo_id, exc, phase="QA_REVIEW"
            )
            state.worker_blockers[wo_id] = {
                "failure_code": "QA_DISPATCH_FAILED",
                "work_order_id": wo_id,
                "operation_id": None,
                "canonical_message": (
                    f"QA_DISPATCH_FAILED: {info['code']} while dispatching QA "
                    f"review for {wo_id}: {info['message']}"
                ),
                "dispatch_failure_class": info["code"],
                "dispatch_attempts": _rec.get("attempts"),
                "resolution": info["resolution"],
                "retryable": bool(info["retryable"]),
                "timestamp": _now(),
            }
            state.error = state.worker_blockers[wo_id]["canonical_message"]
            terminal, _reason = self._dispatch_failure_is_terminal(state, wo_id)
            if info["retryable"] and not terminal:
                # Bounded retry on a later tick; nothing was dispatched, so the
                # caller must not be told an operation is pending.
                state.qa_review_attempts[wo_id] = prior_attempts
                return None
            # Deterministic QA dispatch failure: record it and escalate through
            # the Architect recovery route instead of stranding the work order.
            self.escalate_wo_to_recovery(state, wo_id, reason=state.error)
            self._transition(state, Phase.ARCHITECT_RECOVERY_DECISION)
            return AdvanceResult.TRANSITIONED
        return None
