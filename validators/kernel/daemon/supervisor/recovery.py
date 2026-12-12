"""Architect repair loop, recovery decisions, escalation channels and recovery bookkeeping.

Part of the :mod:`validators.kernel.daemon.supervisor` package.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import yaml

from validators.clock import now as _now
from validators.kernel.identity import is_architect_writable_path

from .attempts import (
    BudgetKey,
    FailureClass,
    RetryContext,
    RetryOutcome,
    evaluate_retry_budget,
)
from .models import (
    _OPERATION_TERMINAL,
    TRANSIENT_RETRYABLE_CODES,
    AdvanceResult,
    OperationContentionError,
    Phase,
    RunState,
    _extract_op_error,
    resolve_next_execution_phase,
)

logger = logging.getLogger("stackmind.supervisor")


def _is_valid_completed_wo(
    wo_data: Any,
    *,
    deliv_on_disk: bool | None = None,
    has_declared_deliverables: bool = False,
) -> bool:
    """Return True only when completion evidence has no missing deliverables."""
    if not isinstance(wo_data, dict):
        return False
    comp = wo_data.get("completion")
    if isinstance(comp, dict) and comp.get("missing_deliverables"):
        return False
    status_completed = str(wo_data.get("status", "")).upper() == "COMPLETED"
    has_valid_comp = isinstance(comp, dict) and (
        bool(comp.get("deliverable_hashes")) or not has_declared_deliverables
    )
    if not (status_completed or has_valid_comp):
        return False
    if has_declared_deliverables and deliv_on_disk is False:
        return False
    return True


def _compute_error_fingerprint(wo_id: str, evidence: dict[str, Any] | None, state_error: str | None = None) -> str:
    """Compute a deterministic, sanitized fingerprint for an error to detect cross-turn retry loops."""
    ev = evidence or {}
    fail_code = str(ev.get("failure_code") or "")
    msg = str(ev.get("canonical_message") or ev.get("raw_reason") or ev.get("error") or ev.get("description") or state_error or "")
    clean_msg = re.sub(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", "<UUID>", msg, flags=re.I)
    clean_msg = re.sub(r"(?:[a-zA-Z]:)?[\\/](?:[^\\/\s:]+[\\/])*AppData[\\/]Local[\\/]Temp[\\/][^\\/\s:]+", "<TEMP>", clean_msg)
    clean_msg = re.sub(r"\s+", " ", clean_msg).strip()
    return f"{wo_id}:{fail_code}:{clean_msg[:120]}"


def _can_close_repaired_wo(
    ws: Path,
    wo_str: str,
    wo_data: Any,
    *,
    deliv_on_disk: bool,
    check_passed: bool,
    unmet_deps: list[Any],
    is_already_completed: bool,
) -> tuple[bool, bool]:
    """Return (can_close_as_completed, needs_qa_only).

    Never allows QA-required or QA-FAIL work orders to enter COMPLETED/ directly
    from repair; when the deliverable already exists and passes static checks,
    signals ``needs_qa_only=True`` so QA runs immediately without re-running the worker.
    """
    eligible = (deliv_on_disk and check_passed and not unmet_deps) or is_already_completed
    if not eligible:
        return False, False
    from validators.harness import review_gate

    verdict = review_gate.load_qa_verdict(ws, wo_str)
    qa_is_fail = (
        isinstance(verdict, dict)
        and str(verdict.get("verdict", "")).upper() == review_gate.QA_FAIL
    )
    if qa_is_fail:
        return False, False
    if review_gate.requires_qa(ws, wo_str, wo_data if isinstance(wo_data, dict) else None):
        qa_dec = review_gate.evaluate_qa_gate(ws, wo_str)
        if not qa_dec.passed:
            return False, bool(deliv_on_disk and check_passed and not unmet_deps)
    return True, False


class _RecoveryMixin:
    """Architect repair loop, recovery decisions, escalation channels and recovery bookkeeping."""

    def _has_live_turn_thread(self) -> bool:
        """True when at least one worker/agent turn thread is still actively running."""
        threads = getattr(self.manager, "_turn_threads", None)
        if not isinstance(threads, dict):
            return False
        return any(
            t is not None and hasattr(t, "is_alive") and t.is_alive()
            for t in list(threads.values())
        )

    def _finish_repaired_wo_closure(
        self,
        state: RunState,
        ws: Path,
        wo_id: str,
        *,
        needs_qa_only: bool = False,
    ) -> AdvanceResult:
        """Complete a repaired WO or route it cleanly to QA when deliverables already verify."""
        wo_str = str(wo_id)
        self._archive_recovery_artifact(ws, state.run_id, f".sync/decisions/recovery/{wo_str}.decision.json")
        state.repair_context = {}
        state.error = None
        state.architect_repair_operation_id = None
        state.authoring_repair_attempts = 0
        if needs_qa_only:
            from validators.harness import review_gate

            self._mark_wo_status_on_disk(ws, wo_str, "ACTIVE", clear_error=True)
            self._clear_worker_blocker(state, ws, wo_str, redispatch=False)
            self._reconcile_satisfied_blocked_wos(state, ws)
            qa_dec = review_gate.evaluate_qa_gate(ws, wo_str)
            qa_out = self._handle_qa_gate_pending(state, ws, wo_str, qa_dec)
            if qa_out is not None:
                return qa_out
            self._transition(state, Phase.EXECUTING, authorized_override=True)
            return AdvanceResult.WAITING_FOR_OPERATION

        self._mark_wo_status_on_disk(ws, wo_str, "COMPLETED", clear_error=True)
        if wo_str not in state.completed_wo_ids:
            state.completed_wo_ids.append(wo_str)
        if wo_str in state.failed_wo_ids:
            state.failed_wo_ids.remove(wo_str)
        if wo_str in state.blocked_wo_ids:
            state.blocked_wo_ids.remove(wo_str)
        self._clear_worker_blocker(state, ws, wo_str, redispatch=False)
        self._reconcile_satisfied_blocked_wos(state, ws)
        dest = resolve_next_execution_phase(state)
        self._transition(state, dest, authorized_override=True)
        return AdvanceResult.TRANSITIONED

    def _advance_architect_repair(self, state: RunState) -> AdvanceResult:
        """ARCHITECT_REPAIR: wait for the bounded Architect repair turn, then revalidate."""
        if not state.architect_repair_operation_id and state.authoring_repair_attempts >= state.max_authoring_repairs:
            state.error = (
                f"Architect repair attempts exhausted "
                f"({state.authoring_repair_attempts}/{state.max_authoring_repairs}); "
                f"operator intervention required"
            )
            state.exit_code = 3
            self._transition(state, Phase.WAITING_FOR_HUMAN)
            return AdvanceResult.WAITING_FOR_HUMAN

        if state.architect_repair_operation_id:
            op = self._get_operation(state.architect_repair_operation_id)
            if op is None:
                state.architect_repair_operation_id = None
                return self._advance_architect_repair(state)
            status = str(op.get("status", "")).upper()
            if status not in _OPERATION_TERMINAL:
                return AdvanceResult.WAITING_FOR_OPERATION

            result = op.get("result", {}) or {}
            op_failed = status in ("FAILED", "BLOCKED") or (
                isinstance(result, dict)
                and str(result.get("status", "")).lower() in ("blocked", "failed")
            )
            ws = Path(state.workspace)
            source = str(state.repair_context.get("source", "authoring"))
            wo_id = state.repair_context.get("work_order")
            action = state.repair_context.get("action")

            if op_failed:
                try:
                    from validators.kernel.work_order_ops import heal_work_order_graph
                    heal_work_order_graph(ws)
                except Exception:
                    pass
                err_cause = _extract_op_error(op)
                is_transient = any(
                    kw in str(err_cause).lower()
                    for kw in (
                        "429",
                        "too many requests",
                        "rate limit",
                        "reset after",
                        "insufficient_quota",
                        "prompt_exceeds_quota",
                        "capacity",
                        "overloaded",
                        "service unavailable",
                        "503",
                        "502",
                        "degraded function",
                        "degraded function cannot be invoked",
                        "staged stackmind validate failed",
                        "validation failed",
                        "schema error",
                        "additional properties are not allowed",
                    )
                )
                transient_attempts = int(state.repair_context.get("transient_error_attempts", 0))
                if is_transient and transient_attempts < 5:
                    transient_attempts += 1
                    state.repair_context["transient_error_attempts"] = transient_attempts
                else:
                    is_transient = False
                    state.authoring_repair_attempts += 1
                if state.authoring_repair_attempts >= state.max_authoring_repairs:
                    detail = f" [{err_cause}]" if err_cause else f" ({status})"
                    state.error = (
                        f"Architect repair turn failed{detail} and repair attempts are exhausted "
                        f"({state.authoring_repair_attempts}/{state.max_authoring_repairs}); "
                        f"operator intervention required"
                    )
                    self._transition(state, Phase.BLOCKED)
                    return AdvanceResult.BLOCKED
                elif is_transient:
                    m = re.search(r"reset after\s+(\d+(?:\.\d+)?)\s*s", str(err_cause), re.IGNORECASE)
                    backoff = float(m.group(1)) + 1.0 if m else 5.0 * transient_attempts
                    time.sleep(min(max(backoff, 1.0), 30.0))
                state.repair_context["post_check_error"] = str(err_cause)
                state.architect_repair_operation_id = None
                new_op = self._dispatch_repair_turn(state, ws)
                if new_op is None:
                    if self._has_live_turn_thread():
                        return AdvanceResult.WAITING_FOR_OPERATION
                    state.error = (
                        f"Architect repair turn could not be re-dispatched: "
                        f"{getattr(state, 'last_dispatch_error', None) or 'unknown precondition failure'}"
                    )
                    self._transition(state, Phase.BLOCKED)
                    return AdvanceResult.BLOCKED
                state.architect_repair_operation_id = new_op.get("operation_id")
                return AdvanceResult.WAITING_FOR_OPERATION

            state.repair_context.pop("transient_error_attempts", None)
            # Repair turn completed — verify action-specific expectations.
            post_check_error = self._verify_repair_outcome(state, ws, action, wo_id)
            if post_check_error:
                state.authoring_repair_attempts += 1
                if state.authoring_repair_attempts > state.max_authoring_repairs:
                    state.error = (
                        f"Architect repair outcome invalid ({post_check_error}) and repair attempts "
                        f"are exhausted; operator intervention required"
                    )
                    state.exit_code = 3
                    self._transition(state, Phase.WAITING_FOR_HUMAN)
                    return AdvanceResult.WAITING_FOR_HUMAN
                state.repair_context["post_check_error"] = post_check_error
                state.architect_repair_operation_id = None
                new_op = self._dispatch_repair_turn(state, ws)
                if new_op is None:
                    state.error = (
                        f"Architect repair turn could not be re-dispatched: {post_check_error} "
                        f"(dispatch: {getattr(state, 'last_dispatch_error', None) or 'unknown'})"
                    )
                    self._transition(state, Phase.BLOCKED)
                    return AdvanceResult.BLOCKED
                state.architect_repair_operation_id = new_op.get("operation_id")
                return AdvanceResult.WAITING_FOR_OPERATION

            if source == "recovery" and action == "amend_plan":
                state.repair_context = {}
                state.architect_repair_operation_id = None
                state.authoring_repair_attempts = 0
                state.error = None
                self._transition(state, Phase.AWAITING_APPROVAL)
                return AdvanceResult.WAITING_FOR_HUMAN

            if source == "recovery" and action in ("architect_fix", "resolve_blocker"):
                is_deadlock = (
                    state.repair_context.get("is_dependency_deadlock")
                    or (state.worker_blockers.get(str(wo_id)) or {}).get("failure_code") == "DEPENDENCY_DEADLOCK"
                )
                if is_deadlock:
                    state.repair_context = {}
                    state.error = None
                    state.architect_repair_operation_id = None
                    state.authoring_repair_attempts = 0
                    return self._clear_worker_blocker(state, ws, str(wo_id), redispatch=True)

                wo_str = str(wo_id)
                from validators.harness import review_gate
                wo_data = review_gate.load_wo(ws, wo_str)
                deliv_path = state.repair_context.get("deliverable_path") or self._get_wo_deliverable_path(wo_str, ws)

                # 1. Dependency check: cannot close order if prerequisite dependencies are not completed
                disk_deps = wo_data.get("dependencies")
                if disk_deps is not None:
                    declared_deps = list(disk_deps)
                    state.wo_dependencies[wo_str] = list(disk_deps)
                else:
                    declared_deps = list(state.wo_dependencies.get(wo_str) or [])
                unmet_deps = [
                    d for d in declared_deps
                    if str(d) not in state.completed_wo_ids or str(d) in state.blocked_wo_ids or str(d) in state.failed_wo_ids
                ]

                # 2. Harness-recorded hash of declared deliverables
                deliv_paths = review_gate.wo_deliverable_paths(wo_data) or ([deliv_path] if deliv_path else [])
                deliv_hashes: dict[str, str] = {}
                missing_delivs: list[str] = []
                for dp in deliv_paths:
                    tf = ws / dp
                    if tf.is_file() and tf.stat().st_size > 0:
                        h = review_gate.file_sha256(tf)
                        if h:
                            deliv_hashes[dp] = h
                        else:
                            missing_delivs.append(dp)
                    elif tf.is_dir() and any(subf.is_file() for subf in tf.rglob("*")):
                        deliv_hashes[dp] = "directory"
                    else:
                        missing_delivs.append(dp)

                deliv_on_disk = bool(deliv_hashes and not missing_delivs)

                # 3. Passing verification check (stack verifier)
                check_passed = False
                if deliv_on_disk:
                    check_passed, check_msg, _ = review_gate.run_stack_appropriate_verifier(ws, wo_str, wo_data)
                    if not check_passed:
                        state.repair_context["post_check_error"] = f"Verification check failed: {check_msg}"

                is_already_completed = _is_valid_completed_wo(
                    wo_data,
                    deliv_on_disk=deliv_on_disk,
                    has_declared_deliverables=bool(deliv_paths),
                )
                can_close, needs_qa_only = _can_close_repaired_wo(
                    ws,
                    wo_str,
                    wo_data,
                    deliv_on_disk=deliv_on_disk,
                    check_passed=check_passed,
                    unmet_deps=unmet_deps,
                    is_already_completed=is_already_completed,
                )

                if can_close or needs_qa_only:
                    return self._finish_repaired_wo_closure(
                        state,
                        ws,
                        str(wo_id),
                        needs_qa_only=needs_qa_only,
                    )
                else:
                    # Deliverable was not directly authored on disk (e.g. delegated to worker or work order amended)
                    # Reconcile surviving work orders (pruning cancelled dependencies) and rediscover
                    try:
                        from ..authoring import reconcile_active_work_orders_with_plan
                        reconcile_active_work_orders_with_plan(ws)
                    except Exception:
                        pass
                    self._discover_worker_wos(state)
                    gate_result = self._run_readiness_gate(state, ws)
                    relevant_wos = {str(wo_id)} | set(str(w) for w in state.repair_context.get("replacement_work_orders") or ())
                    recovery_issues = [
                        i for i in gate_result.issues
                        if getattr(i, "work_order_id", None) in relevant_wos
                        or any(rw in (getattr(i, "artifact_path", "") or "") for rw in relevant_wos)
                    ]
                    if not gate_result.ready and recovery_issues:
                        state.authoring_repair_attempts += 1
                        if state.authoring_repair_attempts > state.max_authoring_repairs:
                            issue_summary = "; ".join(f"{issue.code}: {issue.message}" for issue in recovery_issues[:5])
                            state.error = f"Authoring readiness gate failed after recovery ({issue_summary}) and repair attempts exhausted"
                            state.exit_code = 3
                            self._transition(state, Phase.WAITING_FOR_HUMAN)
                            return AdvanceResult.WAITING_FOR_HUMAN
                        issue_summary = "; ".join(f"{issue.code}: {issue.message}" for issue in recovery_issues[:5])
                        state.repair_context["post_check_error"] = f"Authoring readiness gate failed: {issue_summary}"
                        state.architect_repair_operation_id = None
                        new_op = self._dispatch_repair_turn(state, ws)
                        if new_op is None:
                            if self._has_live_turn_thread():
                                return AdvanceResult.WAITING_FOR_OPERATION
                            state.error = f"Authoring readiness gate failed after recovery: {issue_summary}"
                            self._transition(state, Phase.BLOCKED)
                            return AdvanceResult.BLOCKED
                        state.architect_repair_operation_id = new_op.get("operation_id")
                        return AdvanceResult.WAITING_FOR_OPERATION

                    state.repair_context = {}
                    state.error = None
                    state.architect_repair_operation_id = None
                    state.authoring_repair_attempts = 0
                    self._clear_worker_blocker(state, ws, str(wo_id), redispatch=True)
                    self._reconcile_satisfied_blocked_wos(state, ws)
                    dest = resolve_next_execution_phase(state)
                    self._transition(state, dest, authorized_override=True)
                    return AdvanceResult.TRANSITIONED

            # Revalidate the complete artifact set with the readiness gate.
            try:
                from ..authoring import reconcile_active_work_orders_with_plan
                reconcile_active_work_orders_with_plan(ws)
            except Exception:
                pass
            self._discover_worker_wos(state)
            gate_result = self._run_readiness_gate(state, ws)
            blocking_issues = gate_result.issues
            if source == "recovery" and wo_id:
                relevant_wos = {str(wo_id)} | set(str(w) for w in state.repair_context.get("replacement_work_orders") or ())
                blocking_issues = [
                    i for i in gate_result.issues
                    if getattr(i, "work_order_id", None) in relevant_wos
                    or any(rw in (getattr(i, "artifact_path", "") or "") for rw in relevant_wos)
                ]
            if not gate_result.ready and blocking_issues:
                issue_summary = "; ".join(
                    f"{issue.code}: {issue.message}" for issue in blocking_issues[:5]
                )
                self._archive_rejected_artifacts(state, ws, blocking_issues)
                state.authoring_repair_attempts += 1
                if state.authoring_repair_attempts > state.max_authoring_repairs:
                    state.error = (
                        f"Authoring readiness gate still failing after repair "
                        f"({issue_summary}); repair attempts exhausted, operator intervention required"
                    )
                    state.exit_code = 3
                    self._transition(state, Phase.WAITING_FOR_HUMAN)
                    return AdvanceResult.WAITING_FOR_HUMAN
                state.readiness_issues = [i.to_dict() for i in blocking_issues]
                state.architect_repair_operation_id = None
                new_op = self._dispatch_repair_turn(state, ws)
                if new_op is None:
                    state.error = (
                        f"Readiness still failing ({issue_summary}) and repair could not be re-dispatched: "
                        f"{getattr(state, 'last_dispatch_error', None) or 'unknown'}"
                    )
                    self._transition(state, Phase.BLOCKED)
                    return AdvanceResult.BLOCKED
                state.architect_repair_operation_id = new_op.get("operation_id")
                return AdvanceResult.WAITING_FOR_OPERATION

            # Repair succeeded — publish the revision and route by repair source.
            state.published_wo_ids = sorted(
                w for w in state.worker_wo_ids if w not in state.superseded_wo_ids
            )
            state.readiness_issues = []
            state.error = None
            state.architect_repair_operation_id = None
            state.authoring_repair_attempts = 0
            if source == "recovery" and wo_id:
                action = str(action or "")
                if action in ("architect_fix", "resolve_blocker"):
                    is_deadlock = (
                        state.repair_context.get("is_dependency_deadlock")
                        or (state.worker_blockers.get(str(wo_id)) or {}).get("failure_code") in ("DEPENDENCY_DEADLOCK", "INVALID_DEPENDENCY")
                        or (state.worker_blockers.get(str(wo_id)) or {}).get("dependency_code") == "SUPERSEDED_DEPENDENCY"
                    )
                    if is_deadlock:
                        state.repair_context = {}
                        return self._clear_worker_blocker(state, ws, str(wo_id), redispatch=True)
                    wo_str = str(wo_id)
                    from validators.harness import review_gate
                    wo_data = review_gate.load_wo(ws, wo_str)
                    deliv_path = state.repair_context.get("deliverable_path") or self._get_wo_deliverable_path(wo_str, ws)

                    # 1. Dependency check: cannot close order if prerequisite dependencies are not completed
                    declared_deps = list(state.wo_dependencies.get(wo_str) or wo_data.get("dependencies") or [])
                    unmet_deps = [
                        d for d in declared_deps
                        if str(d) not in state.completed_wo_ids or str(d) in state.blocked_wo_ids or str(d) in state.failed_wo_ids
                    ]

                    # 2. Harness-recorded hash of declared deliverables
                    deliv_paths = review_gate.wo_deliverable_paths(wo_data) or ([deliv_path] if deliv_path else [])
                    deliv_hashes: dict[str, str] = {}
                    missing_delivs: list[str] = []
                    for dp in deliv_paths:
                        tf = ws / dp
                        if tf.is_file() and tf.stat().st_size > 0:
                            h = review_gate.file_sha256(tf)
                            if h:
                                deliv_hashes[dp] = h
                            else:
                                missing_delivs.append(dp)
                        elif tf.is_dir() and any(subf.is_file() for subf in tf.rglob("*")):
                            deliv_hashes[dp] = "directory"
                        else:
                            missing_delivs.append(dp)

                    deliv_on_disk = bool(deliv_hashes and not missing_delivs)

                    # 3. Passing verification check (stack verifier)
                    check_passed = False
                    if deliv_on_disk:
                        check_passed, check_msg, _ = review_gate.run_stack_appropriate_verifier(ws, wo_str, wo_data)
                        if not check_passed:
                            state.repair_context["post_check_error"] = f"Verification check failed: {check_msg}"

                    is_already_completed = _is_valid_completed_wo(
                        wo_data,
                        deliv_on_disk=deliv_on_disk,
                        has_declared_deliverables=bool(deliv_paths),
                    )
                    can_close, needs_qa_only = _can_close_repaired_wo(
                        ws,
                        wo_str,
                        wo_data,
                        deliv_on_disk=deliv_on_disk,
                        check_passed=check_passed,
                        unmet_deps=unmet_deps,
                        is_already_completed=is_already_completed,
                    )

                    if can_close or needs_qa_only:
                        return self._finish_repaired_wo_closure(
                            state,
                            ws,
                            str(wo_id),
                            needs_qa_only=needs_qa_only,
                        )
                    else:
                        # ponytail: ensure leftover recovery decision is archived so it cannot loop
                        self._archive_recovery_artifact(ws, state.run_id, f".sync/decisions/recovery/{wo_id}.decision.json")
                        state.repair_context = {}
                        self._clear_worker_blocker(state, ws, str(wo_id), redispatch=True)
                        self._discover_worker_wos(state)
                        dest = resolve_next_execution_phase(state)
                        self._transition(state, dest, authorized_override=True)
                        return AdvanceResult.TRANSITIONED
                if action == "split_work_order":
                    # The blocked WO is superseded by its children; they join the
                    # normal execution loop instead of re-dispatching the original.
                    # The transitional repair-authorization contract is retired
                    # with the superseded work order (archived for audit).
                    self._archive_recovery_artifact(
                        ws, state.run_id, f".sync/contracts/{wo_id}.yaml"
                    )
                    state.repair_context = {}
                    self._clear_worker_blocker(state, ws, str(wo_id), redispatch=False)
                    dest = resolve_next_execution_phase(state)
                    self._transition(state, dest, authorized_override=True)
                    return AdvanceResult.TRANSITIONED
                if action == "create_dependency_work_order":
                    for dep in state.repair_context.get("replacement_work_orders") or []:
                        self._add_work_order_dependency(ws, str(wo_id), str(dep))
                    state.repair_context = {}
                    return self._clear_worker_blocker(state, ws, str(wo_id), redispatch=True)
                if action == "amend_plan":
                    state.repair_context = {}
                    self._transition(state, Phase.AWAITING_APPROVAL)
                    return AdvanceResult.WAITING_FOR_HUMAN
                state.repair_context = {}
                return self._clear_worker_blocker(state, ws, str(wo_id), redispatch=True)
            state.repair_context = {}
            self._transition(state, Phase.DISPATCHING)
            return AdvanceResult.TRANSITIONED

        # Repair operation lost (crash/resume) — re-dispatch from stored evidence.
        ws = Path(state.workspace)
        if not state.repair_context or not state.repair_context.get("work_order_id"):
            if state.recovery_wo_id:
                state.repair_context = {"work_order_id": state.recovery_wo_id}
            elif state.worker_blockers:
                unresolved = [
                    w for w in state.worker_blockers.keys()
                    if w not in getattr(state, "completed_wo_ids", [])
                    and w not in getattr(state, "superseded_wo_ids", [])
                ]
                if unresolved:
                    state.repair_context = {"work_order_id": unresolved[0]}
            else:
                blocked_dir = ws / ".sync" / "work-orders" / "BLOCKED"
                if blocked_dir.exists():
                    blocked_files = [f.stem for f in blocked_dir.glob("*.yaml") if f.stem.startswith("WO-")]
                    if blocked_files:
                        state.repair_context = {"work_order_id": sorted(blocked_files)[0]}
        new_op = self._dispatch_repair_turn(state, ws)
        if new_op is None:
            if self._has_live_turn_thread():
                return AdvanceResult.WAITING_FOR_OPERATION
            state.error = (
                f"Architect repair operation was lost and could not be re-dispatched: "
                f"{getattr(state, 'last_dispatch_error', None) or 'unknown precondition failure'}"
            )
            self._transition(state, Phase.BLOCKED)
            return AdvanceResult.BLOCKED
        state.architect_repair_operation_id = new_op.get("operation_id")
        return AdvanceResult.WAITING_FOR_OPERATION

    def _can_enter_recovery(
        self,
        state: RunState,
        ws: Path,
        wo_id: str | None,
        *,
        failure_code: str | None = None,
        reason: str = "",
        require_recorded_blocker: bool = False,
    ) -> tuple[bool, str]:
        """Verify all P0-A recovery preconditions before dispatching an Architect recovery turn."""
        from .attempts import classify_failure
        from validators.kernel.work_order_ops import scan_canonical_work_orders

        if not wo_id or not str(wo_id).strip():
            return False, "Missing recovery target work order"
        wo_key = str(wo_id).strip()
        if wo_key != "SYSTEM_UNIDENTIFIABLE" and not wo_key.startswith(("PLAN_DEV_", "WO-000")):
            reg = scan_canonical_work_orders(ws)
            if reg.duplicates or reg.mismatches:
                conflict_parts = [f"duplicate {k}" for k in sorted(reg.duplicates)] + [
                    f"mismatch {k}" for k in sorted(reg.mismatches)
                ]
                return False, f"WORK_ORDER_REGISTRY_CONFLICT: {'; '.join(conflict_parts[:3])}"
            has_store = bool(reg.records or reg.duplicates or reg.contracts)
            if reg.is_terminal(wo_key) or (has_store and not reg.has_canonical_record(wo_key)):
                return False, f"Invalid or terminal recovery target {wo_key}"

        attempts = state.recovery_attempts.get(wo_key, 0)
        if attempts >= state.max_retries:
            return (
                False,
                f"Architect recovery attempts for {wo_key} exhausted ({attempts}/{state.max_retries}); human intervention required",
            )

        ev = (getattr(state, "worker_blockers", None) or {}).get(wo_key) or {}
        disp = (getattr(state, "dispatch_failures", None) or {}).get(wo_key) or {}
        if require_recorded_blocker and not ev and not disp:
            return False, f"No matching recorded blocker for {wo_key}"

        f_code = failure_code or ev.get("failure_code") or disp.get("failure_code")
        if require_recorded_blocker and not ev and not f_code and not reason:
            return False, f"No matching blocker reason or failure code for {wo_key}"

        if str(f_code or "").upper() in {
            "QA_VERDICT_MISSING",
            "QA_REVIEW_BUDGET_EXHAUSTED",
            "QA_DISPATCH_FAILED",
        }:
            return False, (
                f"Deterministic policy halt for {wo_key} ({f_code}): QA could not provide "
                "valid verification evidence; human intervention is required"
            )

        f_class = classify_failure(f_code)
        if f_class in (FailureClass.HUMAN_APPROVAL_WAIT, FailureClass.BUDGET_EXHAUSTED):
            return (
                False,
                f"Deterministic policy halt for {wo_key} ({f_code or f_class.value}): non-retryable human/budget gate",
            )
        if str(f_code or "").upper() == "NO_PROGRESS_LOOP" and attempts >= 1:
            return (
                False,
                f"Deterministic policy halt for {wo_key} (NO_PROGRESS_LOOP): repeated no-progress loop requires human review",
            )
        if ev:
            ev_key = self._recovery_evidence_digest(state, ws, wo_key, f_code, ev)
            already_tried = any(
                isinstance(entry, dict)
                and entry.get("applied") is True
                and entry.get("evidence_key") == ev_key
                for entry in state.recovery_decisions
            )
            if already_tried:
                return (
                    False,
                    f"Deterministic policy halt for {wo_key} ({f_code or f_class.value}): repeated failure evidence requires human review",
                )
        return True, ""

    def _advance_recovery_decision(self, state: RunState) -> AdvanceResult:
        """ARCHITECT_RECOVERY_DECISION: validate and apply the Architect's decision.

        The supervisor validates the machine-readable decision against
        schemas/recovery-decision.schema.json and enforces policy; it never
        infers a decision on the Architect's behalf.
        """
        ws = Path(state.workspace)
        from validators.kernel.work_order_ops import reconcile_run_state_work_orders

        recon = reconcile_run_state_work_orders(ws, state)
        if recon["conflicts"]:
            state.error = "; ".join(recon["conflicts"])
            state.exit_code = 3
            self._transition(state, Phase.WAITING_FOR_HUMAN)
            return AdvanceResult.WAITING_FOR_HUMAN
        reg = recon["registry"]

        wo_id = state.recovery_wo_id
        # Target removed as orphan or closed as terminal during deterministic reconciliation:
        # advance without touching terminal records or invoking an LLM recovery turn.
        if not wo_id and (recon["removed_orphans"] or recon["terminal_synced"]):
            state.error = None
            dest = resolve_next_execution_phase(state)
            self._transition(state, dest, authorized_override=True)
            return AdvanceResult.TRANSITIONED

        has_wo_store = bool(
            reg.records
            or reg.duplicates
            or reg.contracts
            or (ws / ".sync" / "runtime" / "authoring-batches.json").is_file()
        )
        if wo_id and not str(wo_id).startswith(("PLAN_DEV_", "WO-000")):
            if reg.is_terminal(str(wo_id)) or (has_wo_store and not reg.has_canonical_record(str(wo_id))):
                if reg.status_of(str(wo_id)) == "COMPLETED" and str(wo_id) not in state.completed_wo_ids:
                    state.completed_wo_ids.append(str(wo_id))
                elif reg.status_of(str(wo_id)) == "CANCELLED" and str(wo_id) not in state.superseded_wo_ids:
                    state.superseded_wo_ids.append(str(wo_id))
                self._clear_worker_blocker(state, ws, str(wo_id), redispatch=False)
                state.recovery_wo_id = None
                state.recovery_decision_operation_id = None
                dest = resolve_next_execution_phase(state)
                self._transition(state, dest, authorized_override=True)
                return AdvanceResult.TRANSITIONED

        attempts = state.recovery_attempts.get(str(wo_id), 0)
        if attempts >= state.max_retries:
            state.error = (
                f"Architect recovery attempts for {wo_id} exhausted "
                f"({attempts}/{state.max_retries}); operator intervention required"
            )
            state.exit_code = 3
            self._transition(state, Phase.WAITING_FOR_HUMAN)
            return AdvanceResult.WAITING_FOR_HUMAN

        self._current_recovery_failure_code = (state.worker_blockers.get(str(wo_id)) or {}).get("failure_code")

        # Deterministic policy pre-route before dispatching an Architect LLM turn:
        # require canonical nonterminal target, matching blocker, retryable/recovery-required class,
        # unseen evidence fingerprint, and remaining attempts.
        if wo_id and not state.recovery_decision_operation_id:
            can_recover, deny_reason = self._can_enter_recovery(state, ws, str(wo_id))
            if not can_recover:
                state.error = deny_reason
                state.exit_code = 3
                self._transition(state, Phase.WAITING_FOR_HUMAN)
                return AdvanceResult.WAITING_FOR_HUMAN

        if state.recovery_decision_operation_id:
            op = self._get_operation(state.recovery_decision_operation_id)
            if op is None:
                state.recovery_decision_operation_id = None
                return self._advance_recovery_decision(state)
            status = str(op.get("status", "")).upper()
            if status not in _OPERATION_TERMINAL:
                return AdvanceResult.WAITING_FOR_OPERATION

            result = op.get("result", {}) or {}
            op_failed = status in ("FAILED", "BLOCKED") or (
                isinstance(result, dict)
                and str(result.get("status", "")).lower() in ("blocked", "failed")
            )

            decision, decision_error = self._load_recovery_decision(
                ws, str(wo_id), result if isinstance(result, dict) else {}, state=state
            )

            if op_failed and decision is None:
                # Decision Specialist (Laya) autonomous fallback
                try:
                    from validators.routing.laya_adapter import LayaDecisionAdapter
                    laya = LayaDecisionAdapter()
                    evidence = state.worker_blockers.get(str(wo_id), {})
                    f_code = evidence.get("failure_code") or getattr(state, "error", "")
                    err_msg = str(evidence.get("canonical_message") or evidence.get("raw_reason") or state.error or f"turn failed ({status})")
                    decision = laya.decide_recovery_action(
                        wo_id=str(wo_id),
                        error_message=err_msg,
                        failure_code=f_code,
                        evidence=evidence,
                    )
                    decision_error = None
                    logger.info(
                        "Decision Specialist (Laya) formulated autonomous recovery decision for %s: %s",
                        wo_id,
                        decision.get("action"),
                    )
                except Exception as laya_exc:
                    logger.warning("Laya decision specialist fallback failed: %s", laya_exc)
                    decision, decision_error = None, f"recovery decision turn failed ({status})"
            elif op_failed and decision is not None:
                decision_error = None

            if decision_error is None:
                advance, apply_error = self._apply_recovery_decision(
                    state, ws, str(wo_id), decision or {}
                )
                if apply_error is None:
                    return advance if advance is not None else AdvanceResult.WAITING_FOR_OPERATION
                decision_error = apply_error

            # Invalid/failed decision — bounded re-dispatch with corrective feedback.
            attempts = state.recovery_attempts.get(str(wo_id), 0)
            re_dispatch_decision = evaluate_retry_budget(
                state,
                RetryContext(
                    budget=BudgetKey.ARCHITECT_RECOVERY,
                    scope=str(wo_id),
                    failure_class=FailureClass.RECOVERY_REQUIRED,
                    failure_code="RECOVERY_DECISION_INVALID",
                ),
            )
            if attempts >= state.max_retries or re_dispatch_decision.outcome is RetryOutcome.BUDGET_EXHAUSTED:
                # Before halting in BLOCKED, try Decision Specialist (Laya) for autonomous resolution
                try:
                    from validators.routing.laya_adapter import LayaDecisionAdapter
                    laya = LayaDecisionAdapter()
                    evidence = state.worker_blockers.get(str(wo_id), {})
                    f_code = evidence.get("failure_code") or getattr(state, "error", "")
                    err_msg = str(evidence.get("canonical_message") or evidence.get("raw_reason") or state.error or "")
                    final_decision = laya.decide_recovery_action(
                        wo_id=str(wo_id),
                        error_message=err_msg,
                        failure_code=f_code,
                        evidence=evidence,
                    )
                    advance, apply_error = self._apply_recovery_decision(state, ws, str(wo_id), final_decision)
                    if apply_error is None:
                        logger.info("Decision Specialist (Laya) applied fallback decision for %s: %s", wo_id, final_decision.get("action"))
                        return advance if advance is not None else AdvanceResult.WAITING_FOR_OPERATION
                except Exception as laya_exc:
                    logger.warning("Final Laya recovery decision fallback failed: %s", laya_exc)

                state.error = (
                    f"Architect recovery decision for {wo_id} could not be obtained "
                    f"({decision_error}); recovery attempts exhausted with evidence retained"
                )
                state.exit_code = 3
                self._transition(state, Phase.WAITING_FOR_HUMAN)
                return AdvanceResult.WAITING_FOR_HUMAN
            state.recovery_attempts[str(wo_id)] = attempts + 1
            state.recovery_decision_operation_id = None
            new_op = self._dispatch_recovery_decision(state, ws, str(wo_id), decision_error)
            if new_op is None:
                state.error = (
                    f"Architect recovery decision for {wo_id} failed ({decision_error}) "
                    f"and the decision turn could not be re-dispatched"
                )
                state.exit_code = 3
                self._transition(state, Phase.WAITING_FOR_HUMAN)
                return AdvanceResult.WAITING_FOR_HUMAN
            state.recovery_decision_operation_id = new_op.get("operation_id")
            return AdvanceResult.WAITING_FOR_OPERATION

        # Decision operation lost (crash/resume) — check if decision file already exists on disk,
        # otherwise re-dispatch from stored evidence.
        if not wo_id:
            if state.repair_context and state.repair_context.get("work_order_id"):
                wo_id = str(state.repair_context["work_order_id"])
                state.recovery_wo_id = wo_id
            elif state.worker_blockers:
                unresolved = [
                    w for w in state.worker_blockers.keys()
                    if w not in getattr(state, "completed_wo_ids", [])
                    and w not in getattr(state, "superseded_wo_ids", [])
                ]
                if unresolved:
                    wo_id = unresolved[0]
                    state.recovery_wo_id = wo_id
            else:
                blocked_dir = ws / ".sync" / "work-orders" / "BLOCKED"
                if blocked_dir.exists():
                    blocked_files = [f.stem for f in blocked_dir.glob("*.yaml") if f.stem.startswith("WO-")]
                    if blocked_files:
                        wo_id = sorted(blocked_files)[0]
                        state.recovery_wo_id = wo_id

        if not wo_id:
            # Check if pending ineligible worker WOs remain without any runnable path; halt immediately instead of bouncing.
            pending_wo_ids = [
                wid for wid in getattr(state, "worker_wo_ids", [])
                if wid not in getattr(state, "completed_wo_ids", [])
                and wid not in getattr(state, "failed_wo_ids", [])
                and wid not in getattr(state, "superseded_wo_ids", [])
                and wid != getattr(state, "gitops_wo_id", None)
            ]
            if not pending_wo_ids:
                state.error = None
                self._transition(state, Phase.INTEGRATION_REVIEW)
                return AdvanceResult.TRANSITIONED
            has_runnable = any(
                self._dispatch_block_reason(state, wid) is None
                for wid in pending_wo_ids
            ) if hasattr(self, "_dispatch_block_reason") else True
            if has_runnable:
                state.error = None
                self._transition(state, Phase.DISPATCHING)
                return AdvanceResult.TRANSITIONED
            state.error = (
                "DISPATCH_NO_EXECUTABLE_WORK: no recovery target exists and no pending work order "
                f"is eligible for execution ({pending_wo_ids})"
            )
            state.exit_code = 3
            self._transition(state, Phase.WAITING_FOR_HUMAN)
            return AdvanceResult.WAITING_FOR_HUMAN

        if wo_id:
            decision, decision_error = self._load_recovery_decision(ws, str(wo_id), {})
            if decision and decision_error is None:
                advance, apply_error = self._apply_recovery_decision(
                    state, ws, str(wo_id), decision
                )
                if apply_error is None:
                    return advance if advance is not None else AdvanceResult.WAITING_FOR_OPERATION
            new_op = self._dispatch_recovery_decision(state, ws, str(wo_id), None)
            if new_op is not None:
                state.recovery_decision_operation_id = new_op.get("operation_id")
                return AdvanceResult.WAITING_FOR_OPERATION
            if self._has_live_turn_thread():
                return AdvanceResult.WAITING_FOR_OPERATION
            # Clean contention fallback: clear session active_operation and retry once before failing
            fallback_err: str | None = getattr(state, "last_dispatch_error", None)
            try:
                if hasattr(self.manager, "force_clear_active_operation"):
                    self.manager.force_clear_active_operation(
                        state.session_id,
                        status="CANCELLED",
                        reason="Recovery decision contention cleanup",
                    )
                else:
                    sess = getattr(self.manager, "_sessions", {}).get(state.session_id)
                    if sess:
                        act_op = sess.get("active_operation")
                        if act_op:
                            try:
                                self.manager.cancel_operation(act_op)
                            except Exception:
                                pass
                            if hasattr(self.manager, "_active"):
                                self.manager._active.pop(act_op, None)
                            sess["active_operation"] = None
                        sess["contention_queue"] = []
                        sess.pop("contention_state", None)
                new_op = self._dispatch_recovery_decision(state, ws, str(wo_id), None)
                if new_op is not None:
                    state.recovery_decision_operation_id = new_op.get("operation_id")
                    return AdvanceResult.WAITING_FOR_OPERATION
                fallback_err = getattr(state, "last_dispatch_error", None) or fallback_err
            except Exception as exc:
                fallback_err = f"{type(exc).__name__}: {exc}"
                state.last_dispatch_error = fallback_err
            detail = getattr(state, "last_dispatch_error", None) or fallback_err
        else:
            detail = getattr(state, "last_dispatch_error", None)
        if detail and "OperationContentionError" in str(detail):
            state.error = (
                f"Recovery decision for {wo_id} could not be dispatched due to session contention: {detail}"
            )
        elif detail:
            state.error = f"Recovery decision operation was lost and could not be re-dispatched ({detail})"
        else:
            state.error = "Recovery decision operation was lost and could not be re-dispatched"
        self._transition(state, Phase.BLOCKED)
        return AdvanceResult.BLOCKED

    def _enter_architect_repair(
        self,
        state: RunState,
        reason: str,
        issues: Any = None,
        archive_failed_artifacts: bool = False,
        source: str = "authoring",
    ) -> AdvanceResult:
        """Transition to ARCHITECT_REPAIR and dispatch a bounded repair turn.

        At the retry limit the run transitions to terminal BLOCKED with the
        stored evidence packet instead of looping forever.
        """
        if state.authoring_repair_attempts >= state.max_authoring_repairs:
            state.error = (
                f"{reason} — architect repair attempts exhausted "
                f"({state.authoring_repair_attempts}/{state.max_authoring_repairs}); "
                f"operator intervention required"
            )
            state.exit_code = 3
            self._transition(state, Phase.WAITING_FOR_HUMAN)
            return AdvanceResult.WAITING_FOR_HUMAN
        state.error = reason
        if issues is not None:
            state.readiness_issues = [
                i.to_dict() if hasattr(i, "to_dict") else dict(i) for i in issues
            ]
        state.repair_context = {"source": source}
        ws = Path(state.workspace)
        self._transition(state, Phase.ARCHITECT_REPAIR)
        state.authoring_revision += 1
        affected = self._archive_rejected_artifacts(state, ws) if archive_failed_artifacts else []
        state.repair_context["affected_artifacts"] = affected
        state.authoring_repair_attempts += 1
        op = self._dispatch_repair_turn(state, ws)
        if op is None:
            if self._has_live_turn_thread():
                state.authoring_repair_attempts = max(0, state.authoring_repair_attempts - 1)
                return AdvanceResult.WAITING_FOR_OPERATION
            state.error = (
                f"{reason} — failed to dispatch the Architect repair turn: "
                f"{getattr(state, 'last_dispatch_error', None) or 'unknown'}"
            )
            self._transition(state, Phase.BLOCKED)
            return AdvanceResult.BLOCKED
        state.architect_repair_operation_id = op.get("operation_id")
        try:
            self.save_run_state(state, ws)
        except Exception:
            pass
        return AdvanceResult.WAITING_FOR_OPERATION

    def _dispatch_repair_turn(self, state: RunState, ws: Path) -> dict[str, Any] | None:
        """Dispatch the dedicated Architect repair turn with bounded diagnostics."""
        source = str(state.repair_context.get("source", "authoring"))
        if source == "recovery":
            wo_id = state.repair_context.get("work_order")
            action = state.repair_context.get("action")
            if wo_id:
                contract_file = ws / ".sync" / "contracts" / f"{wo_id}.yaml"
                needs_auth = not contract_file.is_file()
                if not needs_auth and action == "amend_contract":
                    try:
                        c_data = yaml.safe_load(contract_file.read_text(encoding="utf-8")) or {}
                        if c_data.get("synthesized_by") != "recovery-repair" or c_data.get("agent_id") != "claude":
                            needs_auth = True
                    except Exception:
                        needs_auth = True
                if needs_auth:
                    self._write_recovery_repair_authorization(
                        ws,
                        str(wo_id),
                        str(action or ""),
                        state.repair_context.get("original_contract") or {},
                        state=state,
                    )
            prompt = self._recovery_repair_prompt(state)
        else:
            prompt = self._authoring_repair_prompt(state)
        wo_id = state.repair_context.get("work_order") or state.planning_wo_id or "WO-000"
        return self._architect_turn(
            state, prompt, wo_id, is_repair=True,
        )

    def _recovery_repair_prompt(self, state: RunState) -> str:
        """Bounded repair prompt for an approved recovery decision (amend/split/create)."""
        from validators.kernel.prompt_framing import frame_untrusted_payload

        ctx = state.repair_context
        wo_id = ctx.get("work_order")
        action = ctx.get("action")
        decision_lines = frame_untrusted_payload(
            "RECOVERY_DECISION",
            yaml.safe_dump(ctx.get("decision") or {}, sort_keys=False).strip(),
            max_chars=4000,
        )
        child_ids = ctx.get("replacement_work_orders") or []
        children_lines = "\n".join(f"- {c}" for c in child_ids) if child_ids else "- (none declared)"
        post_check_error = ctx.get("post_check_error")
        framed_post_err = (
            frame_untrusted_payload("RECOVERY_ERROR", str(post_check_error), max_chars=2000)
            if post_check_error
            else "none yet (first application pass)"
        )
        framed_evidence = frame_untrusted_payload(
            "RECOVERY_EVIDENCE",
            yaml.safe_dump(ctx.get("evidence") or {}, sort_keys=False).strip(),
            max_chars=4000,
        )
        orig = ctx.get("original_contract") or {}
        orig_allow = [
            r.get("module") for r in (orig.get("scope", {}).get("allow") or [])
            if isinstance(r, dict) and r.get("module")
        ]
        orig_agent = orig.get("agent_id") or "worker"
        existing_rules_str = (
            f"\nExisting allowed modules for {orig_agent} on {wo_id}:\n"
            + "".join(f"  - {m}\n" for m in orig_allow)
            if orig_allow else ""
        )
        return (
            f"ARCHITECT RECOVERY REPAIR for work order {wo_id} (approved action: {action}).\n\n"
            f"Recovery decision:\n{decision_lines}\n\n"
            f"Post-repair validation error: {framed_post_err}\n\n"
            "Apply the decision by authoring governed artifacts with write_file:\n"
            + (
                f"- architect_fix: You are Lead Architect directly resolving the blocker on {wo_id}.\n"
                f"Blocker details:\n{framed_evidence}\n"
                + (
                    "CRITICAL: The blocker is a DEPENDENCY_DEADLOCK. Directly edit the work order YAML in "
                    f".sync/work-orders/ACTIVE/{wo_id}.yaml and update .sync/work-orders/INDEX.yaml using write_file "
                    "to remove or fix the deadlocked dependency, unblocking the worker execution.\n"
                    if (ctx.get("is_dependency_deadlock") or (ctx.get("evidence") or {}).get("failure_code") == "DEPENDENCY_DEADLOCK")
                    else (
                        "CRITICAL: The blocker is an INVALID_DEPENDENCY / SUPERSEDED_DEPENDENCY. "
                        f"Work order '{wo_id}' (or related work orders) depends on a superseded/cancelled work order. "
                        "Directly edit the active work order YAML in .sync/work-orders/ACTIVE/ using write_file "
                        "to rewire the dependencies onto their authoritative replacements or remove the obsolete dependency.\n"
                        if (
                            (ctx.get("evidence") or {}).get("failure_code") == "INVALID_DEPENDENCY"
                            or (ctx.get("evidence") or {}).get("dependency_code") == "SUPERSEDED_DEPENDENCY"
                        )
                        else (
                            f"Target deliverable: {ctx.get('deliverable_path') or 'declared deliverables'}\nDirectly repair the deliverable and any related workspace files with write_file so that all requirements and tests pass.\n"
                            if is_architect_writable_path(str(ctx.get("deliverable_path") or ""))
                            else (
                                f"Target deliverable: {ctx.get('deliverable_path') or 'declared deliverables'}\n"
                                "Under StackMind governance invariants, you cannot directly write application source or test files. "
                                "To resolve this blocker, either amend the work order, contract, or dependencies in .sync/work-orders/ACTIVE/ or .sync/contracts/, "
                                "or delegate the deliverable authoring to the assigned specialist agent (Frontend, Backend, or QA) via "
                                f"`delegate_task(target_agent=..., work_order_id='{wo_id}', instructions=..., target_files=[...])`.\n"
                                "ASYNC DELEGATION RULE: `delegate_task` only updates the work order on disk — the worker executes asynchronously AFTER this repair turn ends. "
                                "NEVER wait or call `read_file`/`list_directory` repeatedly to check whether a delegated worker has written files yet. Once your work order/contract update or delegation is complete, return your final JSON response immediately.\n"
                                "CRITICAL IMMUTABILITY RULE: Work order files in .sync/work-orders/COMPLETED/ are terminal and immutable. NEVER attempt to write directly to .sync/work-orders/COMPLETED/. Author active work orders in .sync/work-orders/ACTIVE/ only.\n"
                                "AUTOMATIC INDEX RECONCILIATION: Do not edit or rewrite .sync/work-orders/INDEX.yaml or .sync/runtime/TREE.yaml. The system automatically maintains and syncs INDEX.yaml and TREE.yaml from the work order files.\n"
                            )
                        )
                    )
                )
                if action in ("architect_fix", "resolve_blocker") else ""
            )
            + (
                f"- amend_contract: write the amended contract to .sync/contracts/<WO-ID>.yaml "
                f"conforming to schemas/contract.schema.json. The budget must be explicitly sized "
                f"from the task's real file footprint (ensure max_files_touched is at least 5 or sized to accommodate all files touched plus test/db fixtures). "
                f"Preserve existing allowed paths (including the work order deliverable) and append the new path requested by the recovery decision.{existing_rules_str}"
                f"Contract schema requirements: schema_version: 1 (integer), agent_id, work_order, identity: {{role: ..., reports_to: ...}}, "
                f"scope: allow must be a list of rule mappings (e.g. - module: 'tests/**'), deny must be a list of rule mappings (e.g. - module: 'gacche.db'), "
                f"write must be the string 'read-write', budget: {{max_files_touched: 10, max_tokens: 50000}}. Optional: contract_revision, guidelines. "
                f"A transitional repair contract is already in place at that path — overwrite it with the amended contract; do not delete it.\n"
                if action == "amend_contract" else ""
            )
            + (
                "- split_work_order: write each replacement child Work Order to "
                ".sync/work-orders/ACTIVE/<WO-ID>.yaml and its contract to .sync/contracts/<WO-ID>.yaml. "
                "Child 1 inherits the original dependencies; each following child depends on the "
                "previous one. Never assign an unbounded file budget — split further instead.\n"
                f"Replacement children:\n{children_lines}\n"
                if action == "split_work_order" else ""
            )
            + (
                "- create_dependency_work_order: write the new prerequisite Work Order and contract "
                "conforming to the schemas. The supervisor will rewire dependents afterwards.\n"
                f"New prerequisite work orders:\n{children_lines}\n"
                if action == "create_dependency_work_order" else ""
            )
            + ("\nDo not modify unrelated work orders or contracts.\n" if action in ("architect_fix", "resolve_blocker") else "\nDo not modify unrelated work orders, contracts, or application code.\n")
            + "Return your final completion verdict as a JSON object directly in your response text (e.g. {\"status\": \"completed\", \"modified_files\": [...]}). Do not call write_file to save the decision."
        )

    def _authoring_repair_prompt(self, state: RunState) -> str:
        """Bounded authoring-repair prompt from the persisted readiness diagnostics.

        Every diagnostic carries its required_action, and the affected-artifact
        list is derived from ALL issue attachments — relational findings
        (milestone coverage, QA channel, test planning) name their artifacts
        here, so the prompt never claims "affected: none" while demanding fixes.
        """
        issues = [i for i in state.readiness_issues[:8] if isinstance(i, dict)]
        if state.repair_context.get("source") == "dispatch_ownership":
            rejection_context = (
                "The canonical work-order set failed a pre-dispatch ownership check. "
                "Do not create another work order to solve this. Re-scope or cancel the redundant order, "
                "or add an explicit dependency only when the writes must be sequential. Preserve any "
                "completed work and keep all remaining deliverables non-overlapping.\n"
            )
        else:
            rejection_context = (
                f"The previous authoring attempt for plan '{state.plan_id or 'PLAN-001'}' was "
                "rejected fail-closed and was NOT dispatched to any worker.\n"
            )
        issue_lines = "\n".join(
            f"- [{i.get('code')}] {i.get('message')}"
            + (f"\n    required_action: {i.get('required_action')}" if i.get("required_action") else "")
            for i in issues
        )
        affected: list[str] = []
        for i in state.readiness_issues:
            if not isinstance(i, dict):
                continue
            paths = list(i.get("affected_artifacts") or [])
            if i.get("artifact_path"):
                paths.append(i["artifact_path"])
            for p in paths:
                if p and p not in affected:
                    affected.append(str(p))
        if affected:
            affected_intro = "Artifacts named by the diagnostics (correct these; do not touch others):"
            affected_lines = "\n".join(f"- {p}" for p in sorted(affected))
        else:
            affected_intro = "No individual artifact is named; re-author per the diagnostics above:"
            affected_lines = "- (the failure is artifact-set-wide, e.g. the plan or the full authored set)"
        milestone_table_block = ""
        try:
            from validators.harness.authoring_readiness import load_plan_milestones

            plan_milestones = load_plan_milestones(Path(state.workspace))
            if plan_milestones:
                milestone_table = "\n".join(
                    f"  - {ref['id']}: '{ref['title']}'"
                    + (f" (agent: {ref['agent']})" if ref.get("agent") else "")
                    for ref in plan_milestones
                )
                milestone_table_block = (
                    "Approved plan milestones (set `milestone_id` on each work "
                    f"order to the matching id):\n{milestone_table}\n\n"
                )
        except Exception:
            pass

        dag_tree_block = ""
        existing_work_order_block = ""
        allocated_repair_wo_id = ""
        try:
            from validators.kernel.work_order_ops import WorkOrderGraph

            graph = WorkOrderGraph.load(Path(state.workspace))
            dag_tree = graph.to_ascii_tree()
            if dag_tree:
                dag_tree_block = f"{dag_tree}\n\n"
        except Exception:
            pass

        # Give the repair turn a compact inventory and one safe ID for the
        # exceptional case where a plan milestone is genuinely uncovered.
        # Without this, weak models tend to clone the whole batch under new IDs.
        try:
            ws = Path(state.workspace)
            from ..authoring import get_next_work_order_int
            from validators.kernel.work_order_ops import scan_canonical_work_orders

            allocated_repair_wo_id = f"WO-{get_next_work_order_int(ws):03d}"
            inventory: list[str] = []
            registry = scan_canonical_work_orders(ws)
            for wo_id, ref in sorted(registry.records.items()):
                data = ref.data
                deliverable = data.get("deliverable")
                deliverable_path = deliverable.get("path") if isinstance(deliverable, dict) else "(unset)"
                inventory.append(
                    f"- {wo_id} [{ref.bucket}]: {data.get('title', '(untitled)')}"
                    f"; milestone={data.get('milestone_id') or '(unset)'}"
                    f"; deliverable={deliverable_path or '(unset)'}"
                )
            if inventory:
                existing_work_order_block = (
                    "Current canonical work-order inventory across all buckets (do not clone ACTIVE or COMPLETED orders):\n"
                    + "\n".join(inventory[:40])
                    + "\n\n"
                )
        except Exception:
            pass

        collision_directive = ""
        is_collision = False
        if state.error and ("multiple state directories" in state.error or "does not match INDEX.yaml" in state.error or "exists in multiple" in state.error):
            is_collision = True
        for issue in getattr(state, "readiness_issues", []):
            if isinstance(issue, dict) and any(kw in str(issue.get("message", "")) for kw in ("multiple state directories", "does not match INDEX.yaml", "exists in multiple")):
                is_collision = True
                break
        if is_collision:
            collision_directive = (
                "CRITICAL ANTI-COLLISION DIRECTIVE:\n"
                "The previous authoring attempt wrote Work Order IDs that collide with completed work orders (e.g. WO-001).\n"
                "Work Order IDs must be globally unique across ALL state directories. Use the allocated IDs matching your approved milestones.\n\n"
            )

        ownership_directive = ""
        is_overlapping_ownership = False
        if state.error and any(kw in state.error for kw in ("OVERLAPPING_FILE_OWNERSHIP", "Overlapping file ownership", "claim the same deliverable")):
            is_overlapping_ownership = True
        for issue in getattr(state, "readiness_issues", []):
            if isinstance(issue, dict) and (
                issue.get("code") == "OVERLAPPING_FILE_OWNERSHIP"
                or any(kw in str(issue.get("message", "")) for kw in ("OVERLAPPING_FILE_OWNERSHIP", "Overlapping file ownership", "claim the same deliverable"))
            ):
                is_overlapping_ownership = True
                break
        if is_overlapping_ownership:
            ownership_directive = (
                "CRITICAL DELIVERABLE OWNERSHIP DIRECTIVE (OVERLAPPING_FILE_OWNERSHIP):\n"
                "Multiple parallel work orders claim the same deliverable file without sequential dependency ordering.\n"
                "To resolve this, follow these rules strictly:\n"
                "1. If a QA, verification, or audit work order inspects application deliverables (e.g. index.html), "
                "its deliverable MUST be the test suite or verification report (e.g. tests/test_*.py or .sync/reviews/*.md), "
                "NOT the application source files. Application source files belong exclusively to Frontend or Backend work orders.\n"
                "2. If two work orders legitimately modify the same file in succession, they MUST declare sequential "
                "dependency ordering: add the earlier work order ID into the later work order's `dependencies` list (e.g. dependencies: ['WO-001']).\n"
                "3. Ensure the `deliverables` array on each work order only contains files that agent actually writes.\n\n"
            )

        return (
            f"ARCHITECT AUTHORING REPAIR (revision {state.authoring_revision}, "
            f"attempt {state.authoring_repair_attempts}/{state.max_authoring_repairs}).\n\n"
            f"{rejection_context}"
            f"Failure: {state.error}\n\n"
            f"{collision_directive}"
            f"{ownership_directive}"
            f"{milestone_table_block}"
            f"{existing_work_order_block}"
            f"{dag_tree_block}"
            f"Readiness diagnostics (bounded):\n{issue_lines or '- (operation-level failure; no artifact diagnostics)'}\n\n"
            f"{affected_intro}\n{affected_lines}\n\n"
            f"CRITICAL REVISION & SCHEMA SHAPES (follow exactly):\n"
            f"- Set `revision: {state.authoring_revision}` on every rewritten Work Order, and append an amendments entry:\n"
            f"    revision: {state.authoring_revision}\n"
            f"    amendments:\n"
            f"      - revision: {state.authoring_revision}\n"
            f"        reason: \"Address authoring readiness gate findings\"\n"
            f"- Set `contract_revision: {state.authoring_revision}` on every rewritten Contract.\n"
            f"- Work Order `test_plan` MUST be an array of objects mapping sources to tests:\n"
            f"    test_plan:\n"
            f"      - sources:\n"
            f"          - <code_deliverable_path>\n"
            f"        tests:\n"
            f"          - tests/test_<stem>.py\n"
            f"- Work Order `implementation_estimate` MUST declare expected_files and max_files_touched:\n"
            f"    implementation_estimate:\n"
            f"      expected_files:\n"
            f"        - <file1>\n"
            f"        - <file2>\n"
            f"      max_files_touched: <int >= count of expected_files>\n"
            f"- Contract `budget` MUST cover the estimate:\n"
            f"    budget:\n"
            f"      max_files_touched: <int >= implementation_estimate.max_files_touched>\n"
            f"      max_tokens: 60000\n\n"
            f"Correct each diagnostic by following its required_action:\n"
            f"1. Re-write each affected Work Order YAML to .sync/work-orders/ACTIVE/<WO-ID>.yaml "
            f"conforming to schemas/work-order.schema.json (ensure `milestone_id` is set to the matching approved milestone ID and revision={state.authoring_revision}).\n"
            f"2. Re-write each affected or missing Contract YAML to .sync/contracts/<WO-ID>.yaml "
            f"conforming to schemas/contract.schema.json (ensure contract_revision={state.authoring_revision}).\n"
            f"3. Explicitly size every contract budget: declare implementation_estimate "
            f"(expected_files, max_files_touched) in the work order and set the contract "
            f"max_files_touched to cover it.\n"
            f"4. Every code deliverable must declare a `test_plan` mapping it to test "
            f"artifact(s) (e.g. tests/test_<stem>.py, or a consolidated suite listing "
            f"the sources it covers).\n"
            f"5. MINIMAL REPAIR ONLY: Do not re-author the batch, duplicate a milestone, or create a new work order to resolve a file-ownership overlap. Amend only the exact affected ACTIVE work orders/contracts named above; preserve every unaffected order. For a genuinely uncovered approved milestone, create exactly one work order and contract using ID {allocated_repair_wo_id or 'the next globally unused WO-NNN ID'}, and verify no existing ACTIVE or terminal order already covers that milestone.\n"
            f"6. Return your final completion verdict as a JSON object directly in your response text (e.g. {{\"status\": \"completed\", \"modified_files\": [...]}}). Do not call write_file to save the decision."
        )

    def _architect_turn(
        self, state: RunState, prompt: str, wo_id: str, **flags: Any,
    ) -> dict[str, Any] | None:
        """Start a governed Architect authoring turn; None when it cannot start.

        Records the concrete dispatch failure reason on *state* so that callers
        can surface an actionable diagnostic instead of a generic "could not be
        dispatched" message.
        """
        if hasattr(self.manager, "_sessions"):
            sess = getattr(self.manager, "_sessions", {}).get(state.session_id)
            if sess and sess.get("state") in {"CANCELLED", "PAUSED", "WAITING", "BLOCKED", "FAILED"}:
                sess["state"] = "RUNNING"
                sess["updated_at"] = _now()
                if hasattr(self.manager, "_save"):
                    try:
                        self.manager._save()
                    except Exception:
                        pass
        try:
            return self.manager.start_turn(
                state.session_id,
                prompt,
                role="architecture",
                agent_id="claude",
                work_order_id=wo_id,
                is_authoring=True,
                **flags,
            )
        except Exception as first_exc:
            first_reason = f"{type(first_exc).__name__}: {first_exc}"
            if isinstance(first_exc, OperationContentionError) and self._has_live_turn_thread():
                # Keep live sibling worker threads alive; callers wait for turn completion.
                state.last_dispatch_error = first_reason
                return None
            # Operation contention or session lock - clear any orphaned/stale active operation and retry once
            try:
                sess = getattr(self.manager, "_sessions", {}).get(state.session_id)
                if sess is None and hasattr(self.manager, "get_session"):
                    try:
                        sess = self.manager.get_session(state.session_id)
                    except Exception:
                        sess = None
                if sess and sess.get("state") in {"CANCELLED", "PAUSED", "WAITING", "BLOCKED", "FAILED"}:
                    sess["state"] = "RUNNING"
                    sess["updated_at"] = _now()
                if hasattr(self.manager, "force_clear_active_operation"):
                    self.manager.force_clear_active_operation(
                        state.session_id,
                        status="CANCELLED",
                        reason="Architect turn contention cleanup",
                    )
                else:
                    if sess:
                        act_op = sess.get("active_operation")
                        if act_op:
                            try:
                                self.manager.cancel_operation(act_op)
                            except Exception:
                                pass
                            if hasattr(self.manager, "_active"):
                                self.manager._active.pop(act_op, None)
                            sess["active_operation"] = None
                        sess["contention_queue"] = []
                        sess.pop("contention_state", None)
                return self.manager.start_turn(
                    state.session_id,
                    prompt,
                    role="architecture",
                    agent_id="claude",
                    work_order_id=wo_id,
                    is_authoring=True,
                    **flags,
                )
            except Exception as retry_exc:
                first_reason = (
                    f"{type(first_exc).__name__}: {first_exc}; "
                    f"retry failed: {type(retry_exc).__name__}: {retry_exc}"
                )
            # Preserve actionable diagnostic on state for the caller
            state.last_dispatch_error = first_reason
            return None

    def _verify_repair_outcome(
        self, state: RunState, ws: Path, action: Any, wo_id: Any,
    ) -> str | None:
        """Enforce action-specific expectations after a recovery repair turn."""
        if not action or not wo_id:
            return None  # plain authoring repair — readiness gate is the arbiter
        wo_id = str(wo_id)
        if action in ("architect_fix", "resolve_blocker"):
            is_deadlock = (
                state.repair_context.get("is_dependency_deadlock")
                or (state.worker_blockers.get(wo_id) or {}).get("failure_code") == "DEPENDENCY_DEADLOCK"
            )
            if is_deadlock:
                from validators.harness import review_gate
                wo_file = review_gate.find_wo_file(ws, wo_id)
                if not wo_file.is_file():
                    return f"architect_fix expected work order '{wo_id}.yaml' to exist in .sync/work-orders/"
                return None
            deliv_path = state.repair_context.get("deliverable_path") or self._get_wo_deliverable_path(wo_id, ws)
            if deliv_path:
                target_file = ws / deliv_path
                if target_file.is_dir() and any(f.is_file() for f in target_file.rglob("*")):
                    return None
                if target_file.is_file() and target_file.stat().st_size > 0:
                    from validators.harness import review_gate
                    ok, msg, _ = review_gate.run_stack_appropriate_verifier(ws, wo_id)
                    if not ok:
                        return f"architect_fix deliverable '{deliv_path}' failed verification: {msg}"
                    return None

            # If deliverable is not on disk yet, check if the Architect delegated the task,
            # created replacement/child work orders, or amended the work order/contract for worker execution.
            active_dir = ws / ".sync" / "work-orders" / "ACTIVE"
            wo_file = active_dir / f"{wo_id}.yaml"

            # 1. Did the Architect create delegated work orders (e.g. via delegate_task)?
            if active_dir.is_dir():
                for f in active_dir.glob("*.yaml"):
                    try:
                        data = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
                        if data.get("synthesized_by") == "architect_delegation":
                            return None
                    except Exception:
                        pass

            # 2. Is the work order assigned to a worker role (not the Architect)?
            assigned_agent = self._agent_for_wo(wo_id, ws)
            is_worker_wo = assigned_agent and str(assigned_agent).lower().strip() not in ("claude", "architecture", "architect")
            if is_worker_wo and wo_file.is_file():
                # Architect cannot directly write worker source code; amending/unblocking the work order
                # for worker re-dispatch is the authorized outcome.
                return None

            if not deliv_path:
                return None

            return f"architect_fix expected deliverable '{deliv_path}' to exist on disk or be delegated to a worker agent" 
        if action == "amend_contract":
            expected_revision = state.repair_context.get("decision", {}).get("contract_revision")
            current_hash = self._sha256_file(ws / ".sync" / "contracts" / f"{wo_id}.yaml")
            if current_hash is None:
                return f"amended contract for {wo_id} is missing"
            original_hash = (state.worker_blockers.get(wo_id) or {}).get("contract_hash")
            if original_hash and current_hash == original_hash:
                return (
                    f"amend_contract produced an unchanged contract for {wo_id}; "
                    f"a new contract revision (currently {expected_revision or 'N/A'}) is required"
                )
            return None
        if action in ("split_work_order", "create_dependency_work_order"):
            children = state.repair_context.get("replacement_work_orders") or []
            for child in children:
                child = str(child)
                if not (ws / ".sync" / "work-orders" / "ACTIVE" / f"{child}.yaml").is_file():
                    return f"replacement work order {child} was not authored"
                if not (ws / ".sync" / "contracts" / f"{child}.yaml").is_file():
                    return f"contract for replacement work order {child} is missing"
            return None
        return None

    def _ensure_recovery_decision_channel(self, ws: Path, wo_id: str) -> None:
        """Grant the recovery decision channel (.sync/decisions/**) on the contract.

        Deterministic supervisor bookkeeping so the Architect can persist the
        machine-readable decision file; never a worker-performed edit.
        """
        target_files = [ws / ".sync" / "contracts" / f"{wo_id}.yaml", ws / ".sync" / "agents" / "claude.contract.yaml"]
        for contract_file in target_files:
            if not contract_file.is_file():
                continue
            try:
                data = yaml.safe_load(contract_file.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    continue
                scope = data.setdefault("scope", {})
                allow_list = scope.setdefault("allow", [])
                existing = {
                    r.get("module") for r in allow_list if isinstance(r, dict)
                }
                needed = [".sync/decisions/**", ".sync/decisions/*"]
                updated = False
                for n in needed:
                    if n not in existing:
                        allow_list.append({"module": n})
                        updated = True
                deny_list = scope.get("deny") or []
                filtered_deny = [
                    r for r in deny_list
                    if not (
                        (isinstance(r, dict) and r.get("module") in (".sync/**", ".sync/*", ".sync", ".sync/decisions/**", ".sync/decisions/*"))
                        or (isinstance(r, str) and r in (".sync/**", ".sync/*", ".sync", ".sync/decisions/**", ".sync/decisions/*"))
                    )
                ]
                if len(filtered_deny) != len(deny_list):
                    scope["deny"] = filtered_deny
                    updated = True
                if updated:
                    contract_file.write_text(
                        yaml.safe_dump(data, sort_keys=False), encoding="utf-8"
                    )
            except Exception:
                pass

    def _ensure_dependency_escalation_channel(self, ws: Path, wo_id: str) -> None:
        """Grant dependency manifest and inbox channels on the contract for architecture escalation.

        Deterministic supervisor bookkeeping so Architecture (Claude) can update
        requirements.txt / pyproject.toml or direct the worker via .sync/inbox/.
        """
        contract_file = ws / ".sync" / "contracts" / f"{wo_id}.yaml"
        if not contract_file.is_file():
            return
        try:
            data = yaml.safe_load(contract_file.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return
            scope = data.setdefault("scope", {})
            allow_list = scope.setdefault("allow", [])
            existing_allow = {
                r.get("module") for r in allow_list if isinstance(r, dict)
            }
            deny_list = scope.get("deny") or []
            blocked_deny = {
                "requirements.txt", "pyproject.toml",
                ".sync/**", ".sync/*", ".sync",
                ".sync/inbox/**", ".sync/inbox/*",
            }
            filtered_deny = [
                r for r in deny_list
                if not (isinstance(r, dict) and r.get("module") in blocked_deny)
                and not (isinstance(r, str) and r in blocked_deny)
            ]
            scope["deny"] = filtered_deny
            needed = ["requirements.txt", "pyproject.toml", ".sync/inbox/**"]
            updated = False
            for n in needed:
                if n not in existing_allow:
                    allow_list.append({"module": n})
                    updated = True
            if updated or len(filtered_deny) != len(deny_list):
                contract_file.write_text(
                    yaml.safe_dump(data, sort_keys=False), encoding="utf-8"
                )
        except Exception:
            pass

    def _dispatch_recovery_decision(
        self, state: RunState, ws: Path, wo_id: str, corrective: str | None = None,
    ) -> dict[str, Any] | None:
        """Dispatch the Architect turn that produces the machine-readable recovery decision."""
        evidence = state.worker_blockers.get(wo_id, {})
        self._ensure_recovery_decision_channel(ws, wo_id)
        # Archive any leftover decision file from an earlier failure so it cannot be loaded as stale
        old_decision = ws / ".sync" / "decisions" / "recovery" / f"{wo_id}.decision.json"
        if old_decision.is_file():
            self._archive_recovery_artifact(ws, state.run_id, f".sync/decisions/recovery/{wo_id}.decision.json")
        # The decision-channel grant is deterministic supervisor bookkeeping;
        # re-baseline the contract hash AFTER it so retry/amend verification
        # measures only Architect-made changes.
        if isinstance(evidence, dict) and evidence:
            fresh_hash = self._sha256_file(ws / ".sync" / "contracts" / f"{wo_id}.yaml")
            if fresh_hash:
                evidence["contract_hash"] = fresh_hash
        prompt = self._recovery_decision_prompt(state, wo_id, evidence, corrective)
        return self._architect_turn(state, prompt, wo_id, is_recovery_decision=True)

    def _recovery_decision_prompt(
        self, state: RunState, wo_id: str, evidence: dict[str, Any], corrective: str | None,
    ) -> str:
        """Bounded decision prompt with the evidence packet and permitted actions."""
        observed = [str(p) for p in (evidence.get("observed_files") or [])]
        preview = observed[:20]
        more = (
            f"\n  ... and {len(observed) - len(preview)} more (full list retained in the run evidence)"
            if len(observed) > len(preview) else ""
        )
        current_rev = state.contract_revisions.get(wo_id, 1)
        is_deadlock = (evidence.get("failure_code") in ("DEPENDENCY_DEADLOCK", "INVALID_DEPENDENCY"))
        deadlock_note = (
            "\nCRITICAL: A DEPENDENCY DEFECT or DEADLOCK occurred. As Senior Architect you can:\n"
            "- cancel_work_order: Return action 'cancel_work_order' if this work order is obsolete, duplicate, or superseded.\n"
            "- architect_fix or resolve_blocker: Update .sync/work-orders/ACTIVE/ to prune or correct missing dependency references directly.\n"
            "- NEVER author new child work orders to cancel or patch existing work orders.\n\n"
            if is_deadlock else ""
        )
        findings_list = (
            evidence.get("qa_findings")
            or evidence.get("findings")
            or evidence.get("critical_errors")
            or evidence.get("deliverable_failures")
            or ([evidence.get("error")] if evidence.get("error") else [])
        )
        fp = _compute_error_fingerprint(str(wo_id), evidence, getattr(state, "error", None))
        fp_count = state.error_fingerprints.get(fp, 0) + 1
        state.error_fingerprints[fp] = fp_count
        cb_warning = ""
        if fp_count >= 2:
            cb_warning = (
                f"\n⚠️ CIRCUIT BREAKER ACTIVE: The exact failure signature has occurred {fp_count} times on {wo_id} across recovery passes:\n"
                f"Fingerprint: {fp}\n"
                f"Error: '{evidence.get('canonical_message') or evidence.get('raw_reason') or evidence.get('error') or getattr(state, 'error', None) or 'unspecified'}'\n"
                "Because this failure repeated without resolution, you CANNOT select 'retry_unchanged' or set 'transient: true'. "
                "You MUST structurally resolve the failure: amend the contract scope, correct the deliverable path, or re-assign/split the work order.\n\n"
            )

        failure_code_val = str(
            evidence.get("failure_code")
            or getattr(self, "_classify_failure_code", lambda r: "WORKER_FAILURE")(
                evidence.get("canonical_message") or evidence.get("raw_reason") or state.error or ""
            )
        )
        timeout_note = ""
        if failure_code_val.upper() in ("WORKER_TIMEOUT", "QA_TIMEOUT", "BLOCKED_TIMEOUT") or "timed out" in str(
            evidence.get("canonical_message") or evidence.get("raw_reason") or ""
        ).lower():
            timeout_note = (
                "\n⏱️ TIMEOUT RECOVERY POLICY: Timed-out work orders enter BLOCKED_TIMEOUT (never CANCELLED). "
                "Do NOT cancel required application deliverables on timeout. Choose 'split_work_order' to divide large tasks, "
                "'amend_contract' to expand limits/tighten scope, or 'architect_fix' to unblock cleanly.\n\n"
            )

        return (
            f"ARCHITECT RECOVERY DECISION required for work order {wo_id}.\n\n"
            + deadlock_note
            + timeout_note
            + cb_warning
            + "A governed worker execution was blocked. "
            "Bounded evidence packet:\n"
            f"- failure_code: {evidence.get('failure_code') or getattr(self, '_classify_failure_code', lambda r: 'WORKER_FAILURE')(evidence.get('canonical_message') or evidence.get('raw_reason') or state.error or '')}\n"
            f"- failure: {evidence.get('canonical_message') or evidence.get('raw_reason') or 'unspecified'}\n"
            f"- current contract revision: {current_rev} "
            f"(hash {str(evidence.get('contract_hash') or '')[:12]})\n"
            f"- file budget: {evidence.get('file_budget')} ; observed changed files: "
            f"{evidence.get('observed_file_count', len(observed))}\n"
            f"- observed files:\n" + "".join(f"  - {p}\n" for p in preview) + more + "\n\n"
            + ("- QA / Verification findings:\n" + "".join(f"  * {f}\n" for f in findings_list) + "\n" if findings_list else "")
            + ("- Required corrective actions:\n" + "".join(f"  * {a}\n" for a in (evidence.get("qa_required_actions") or evidence.get("required_actions") or [])) + "\n" if (evidence.get("qa_required_actions") or evidence.get("required_actions")) else "")
            + (f"- Full verification report:\n{evidence.get('qa_report') or evidence.get('report')}\n\n" if (evidence.get("qa_report") or evidence.get("report")) else "")
            + (f"Your previous decision was rejected: {corrective}\n\n" if corrective else "")
            + "As Senior Architect you must decide how to recover:\n"
            "1. Write your decision as a JSON file to "
            f".sync/decisions/recovery/{wo_id}.decision.json conforming to "
            "schemas/recovery-decision.schema.json (fields: work_order, action, reason, plus "
            "failure_code/transient/replacement_work_orders/contract_revision as applicable).\n"
            "2. Permitted actions: architect_fix (for structural defects or to prepare a work order for its owning worker to retry; the Architect resolves it in the follow-up repair turn by authoring governed artifacts only (work orders, contract amendments, acceptance criteria, decisions), and cannot write application source or test files), "
            f"retry_unchanged (ONLY for transient failures with an unchanged contract), "
            f"amend_contract (set contract_revision to {current_rev + 1} or higher; current revision is {current_rev}; the amended contract is authored in the follow-up repair turn), "
            "split_work_order (list replacement_work_orders child IDs), create_dependency_work_order (list new prerequisite WO IDs), "
            "cancel_work_order (cancel invalid or orphaned work order), escalate_human, "
            "terminal_block (CRITICAL: Permanently aborts the run; use only when the goal or work order is irrecoverably invalid, never for missing QA evidence, provider failures, or ordinary repair work).\n"
            "Never mark a work order COMPLETED or claim that QA passed. Keep it ACTIVE until the supervisor validates current deliverable evidence, required QA, and dependencies. If QA cannot produce a valid verdict, escalate for human intervention; do not treat that as an application-code defect.\n"
            "3. Budget, scope, and schema failures must NOT use retry_unchanged.\n"
            "4. Declare the decision file path in modified_files and return the final "
            "HarnessDecision JSON with status 'completed'."
        )

    def _load_recovery_decision(
        self, ws: Path, wo_id: str, result: dict[str, Any], state: RunState | None = None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Load and schema-validate the recovery decision (file first, summary fallback, Laya fallback)."""
        import json as _json

        from jsonschema import Draft7Validator

        from validators.harness.authoring_gate import AuthoringGate

        schema = AuthoringGate(project_root=ws).get_schema("recovery-decision.schema.json")
        validator = Draft7Validator(schema) if schema else None

        def _validate(decision: dict[str, Any]) -> str | None:
            # Sanitize null fields that LLMs commonly emit when no replacements/revisions apply
            if decision.get("replacement_work_orders") is None:
                decision.pop("replacement_work_orders", None)
            if decision.get("contract_revision") is None:
                decision.pop("contract_revision", None)
            if validator is not None:
                errors = sorted(validator.iter_errors(decision), key=lambda e: str(e.path))
                if errors:
                    return "; ".join(
                        f"{'.'.join(str(p) for p in e.path) or 'root'}: {e.message}"
                        for e in errors[:3]
                    )
            if str(decision.get("work_order", "")) != wo_id:
                return f"decision work_order {decision.get('work_order')!r} does not match {wo_id}"
            if state is not None:
                evidence = state.worker_blockers.get(str(wo_id)) or {}
                fp = _compute_error_fingerprint(str(wo_id), evidence, getattr(state, "error", None))
                if state.error_fingerprints.get(fp, 0) >= 2:
                    if decision.get("action") == "retry_unchanged" or decision.get("transient") is True:
                        return (
                            f"Circuit breaker tripped for {wo_id} ({state.error_fingerprints[fp]} identical failures). "
                            f"Action '{decision.get('action')}' with transient={decision.get('transient')} is forbidden; "
                            "structural repair (amend_contract, split_work_order, or architect_fix modifying artifacts) is required."
                        )
            return None

        decision_file = ws / ".sync" / "decisions" / "recovery" / f"{wo_id}.decision.json"
        if decision_file.is_file():
            try:
                data = _json.loads(decision_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    err = _validate(data)
                    if err is None:
                        return data, None
                    return None, f"recovery decision file rejected: {err}"
            except Exception as exc:
                return None, f"recovery decision file unreadable: {exc}"

        # Fallback: parse the decision from the turn's final summary JSON.
        summary = str(result.get("summary") or "")
        if summary.strip():
            candidate_text = summary.strip()
            if candidate_text.startswith("```"):
                candidate_text = re.sub(r"^```[a-zA-Z0-9]*\n?", "", candidate_text).rstrip("`").strip()
            parsed: dict[str, Any] | None = None
            try:
                loaded = _json.loads(candidate_text)
                if isinstance(loaded, dict):
                    parsed = loaded
            except Exception:
                decoder = _json.JSONDecoder()
                for idx, ch in enumerate(candidate_text):
                    if ch == "{":
                        try:
                            obj, _end = decoder.raw_decode(candidate_text, idx)
                            if isinstance(obj, dict) and "action" in obj:
                                parsed = obj
                                break
                        except Exception:
                            continue
            if parsed is not None:
                err = _validate(parsed)
                if err is None:
                    return parsed, None
                return None, f"recovery decision from summary rejected: {err}"

        # Autonomous Decision Specialist (Laya) Fallback:
        # If neither the decision file nor valid summary JSON was produced, invoke the
        # decision specialist to formulate a valid recovery decision instead of hard-blocking.
        if state is not None:
            try:
                from validators.routing.laya_adapter import LayaDecisionAdapter
                laya = LayaDecisionAdapter()
                evidence = state.worker_blockers.get(wo_id, {})
                f_code = evidence.get("failure_code") or getattr(state, "error", "")
                err_msg = str(evidence.get("canonical_message") or evidence.get("raw_reason") or state.error or "")
                decision = laya.decide_recovery_action(
                    wo_id=wo_id,
                    error_message=err_msg,
                    failure_code=f_code,
                    evidence=evidence,
                )
                err = _validate(decision)
                if err is None:
                    logger.info(
                        "Decision Specialist (Laya) synthesized autonomous recovery decision for %s: %s (%s)",
                        wo_id,
                        decision.get("action"),
                        decision.get("reason"),
                    )
                    return decision, None
            except Exception as laya_exc:
                logger.debug("Laya decision fallback failed: %s", laya_exc)

        return None, f"no recovery decision found for {wo_id} (expected {decision_file.name} or decision JSON in the turn summary)"

    def _recovery_evidence_digest(
        self,
        state: RunState,
        ws: Path,
        wo_id: str,
        failure_code: str | None,
        evidence: dict[str, Any],
    ) -> str:
        """Compute deterministic digest tying recovery decisions to immutable failure evidence."""
        subj_hash = evidence.get("subject_hash")
        if not subj_hash:
            try:
                from validators.harness.review_gate import subject_hash

                subj_hash = subject_hash(ws, wo_id)
            except Exception:
                subj_hash = ""
        payload = {
            "run_id": state.run_id,
            "wo_id": wo_id,
            "contract_revision": state.contract_revisions.get(wo_id, 1),
            "failure_code": str(failure_code or "").strip(),
            "subject_hash": str(subj_hash or ""),
            "contract_hash": str(evidence.get("contract_hash") or ""),
            "canonical_message": str(evidence.get("canonical_message") or evidence.get("reason") or ""),
            "artifact_hashes": evidence.get("artifact_hashes") or {},
        }
        raw = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:16]

    def _apply_recovery_decision(
        self, state: RunState, ws: Path, wo_id: str, decision: dict[str, Any],
    ) -> tuple[AdvanceResult | None, str | None]:
        """Validate and apply a recovery decision. Returns (advance, error)."""
        action = str(decision.get("action", ""))
        reason = str(decision.get("reason", ""))
        evidence = state.worker_blockers.get(wo_id, {})
        failure_code = evidence.get("failure_code") or decision.get("failure_code")

        # ponytail: archive the consumed recovery decision immediately so it is never re-applied from disk in a loop
        self._archive_recovery_artifact(ws, state.run_id, f".sync/decisions/recovery/{wo_id}.decision.json")

        # ponytail: contract amendments cannot resolve work-order dependency issues (SUPERSEDED_DEPENDENCY / INVALID_DEPENDENCY / DEPENDENCY_DEADLOCK)
        # normalize to architect_fix so the architect is instructed and authorized to rewire .sync/work-orders/ACTIVE/
        if action == "amend_contract" and (
            failure_code in ("INVALID_DEPENDENCY", "SUPERSEDED_DEPENDENCY", "DEPENDENCY_DEADLOCK")
            or (evidence.get("dependency_code") == "SUPERSEDED_DEPENDENCY")
        ):
            action = "architect_fix"
            decision["action"] = "architect_fix"

        evidence_key = self._recovery_evidence_digest(state, ws, wo_id, failure_code, evidence)
        record: dict[str, Any] = {
            "work_order": wo_id,
            "action": action,
            "reason": reason,
            "evidence_key": evidence_key,
            "decided_at": _now(),
            **{k: v for k, v in decision.items() if k not in ("work_order", "action", "reason", "evidence_key")},
        }

        completed_wo_file = ws / ".sync" / "work-orders" / "COMPLETED" / f"{wo_id}.yaml"
        from validators.kernel.work_order_ops import reconcile_run_state_work_orders, scan_canonical_work_orders

        reg = scan_canonical_work_orders(ws)
        if reg.duplicates or reg.mismatches:
            conflict_parts = [f"{k}: {', '.join(v)}" for k, v in sorted(reg.duplicates.items())]
            conflict_parts.extend(f"{k}: {', '.join(v)}" for k, v in sorted(reg.mismatches.items()))
            conflict_msg = "; ".join(conflict_parts)
            state.recovery_decisions.append({
                **record,
                "applied": False,
                "rejected_reason": f"canonical work order registry conflict: {conflict_msg}",
            })
            state.error = f"Canonical work order registry conflict: {conflict_msg}"
            state.exit_code = 3
            self._transition(state, Phase.WAITING_FOR_HUMAN)
            return AdvanceResult.WAITING_FOR_HUMAN, None

        has_wo_store = bool(
            reg.records
            or reg.duplicates
            or reg.contracts
            or (ws / ".sync" / "runtime" / "authoring-batches.json").is_file()
        )
        if not str(wo_id).startswith(("PLAN_DEV_", "WO-000")):
            if reg.is_terminal(str(wo_id)):
                state.recovery_decisions.append({
                    **record,
                    "applied": False,
                    "rejected_reason": f"target {wo_id} is terminal ({reg.status_of(str(wo_id))})",
                })
                reconcile_run_state_work_orders(ws, state)
                state.repair_context = {}
                state.recovery_wo_id = None
                dest = resolve_next_execution_phase(state)
                self._transition(state, dest, authorized_override=True)
                return AdvanceResult.TRANSITIONED, None
            if has_wo_store and not reg.has_canonical_record(str(wo_id)):
                recon = reconcile_run_state_work_orders(ws, state)
                state.recovery_decisions.append({
                    **record,
                    "applied": False,
                    "rejected_reason": f"phantom target {wo_id} has no canonical work order record",
                })
                state.repair_context = {}
                if recon["conflicts"]:
                    state.error = "; ".join(recon["conflicts"])
                    state.exit_code = 3
                    self._transition(state, Phase.WAITING_FOR_HUMAN)
                    return AdvanceResult.WAITING_FOR_HUMAN, None
                state.recovery_wo_id = None
                dest = resolve_next_execution_phase(state)
                self._transition(state, dest, authorized_override=True)
                return AdvanceResult.TRANSITIONED, None

        # Enforce fan-out bounds, run-wide expansion cap, and recursive-validation guard
        max_fanout = int(os.environ.get("STACKMIND_MAX_RECOVERY_FANOUT", 3))
        max_expansions = int(os.environ.get("STACKMIND_MAX_RUN_EXPANSIONS", max(3, state.max_retries)))
        expansion_actions = ("add_work_order", "decompose_work_orders", "split_work_order", "create_dependency_work_order")
        if action in expansion_actions:
            prior_expansions = sum(
                1 for d in state.recovery_decisions
                if isinstance(d, dict) and d.get("applied") is True and d.get("action") in expansion_actions
            )
            if prior_expansions >= max_expansions:
                state.recovery_decisions.append({
                    **record, "applied": False,
                    "rejected_reason": f"run-wide recovery expansion limit reached ({prior_expansions}/{max_expansions})",
                })
                state.error = f"Recovery expansion budget exhausted ({prior_expansions}/{max_expansions}) on {wo_id}"
                state.exit_code = 3
                self._transition(state, Phase.WAITING_FOR_HUMAN)
                return AdvanceResult.WAITING_FOR_HUMAN, None

            proposed_children = list(decision.get("replacement_work_orders") or decision.get("new_work_orders") or [])
            if len(proposed_children) > max_fanout:
                state.recovery_decisions.append({
                    **record, "applied": False,
                    "rejected_reason": f"expansion fan-out {len(proposed_children)} exceeds limit {max_fanout}",
                })
                return None, f"{action} requested {len(proposed_children)} work orders, exceeding fan-out limit {max_fanout}"

            parent_ref = reg.records.get(str(wo_id))
            parent_type = str(parent_ref.data.get("type") or "").upper() if parent_ref else ""
            if parent_type in ("VALIDATION", "QA") and not decision.get("allow_validation_split"):
                state.recovery_decisions.append({
                    **record, "applied": False,
                    "rejected_reason": "validation work order cannot recursively spawn additional validation/child work orders",
                })
                return None, f"{action} rejected: validation work order {wo_id} cannot recursively spawn child work orders"

        repeatable_actions = (
            "architect_fix",
            "resolve_blocker",
            "add_work_order",
            "decompose_work_orders",
            "amend_plan",
            "retry_unchanged",
            "amend_contract",
            "split_work_order",
        )
        if (
            action in repeatable_actions
            and not (action in ("architect_fix", "resolve_blocker") and completed_wo_file.is_file())
            and any(
                isinstance(entry, dict)
                and entry.get("applied") is True
                and entry.get("evidence_key") == evidence_key
                for entry in state.recovery_decisions
            )
        ):
            state.recovery_decisions.append({
                **record,
                "applied": False,
                "deduplicated": True,
                "rejected_reason": "duplicate recovery evidence replayed",
            })
            state.error = (
                f"Duplicate recovery evidence detected for {wo_id} "
                f"({failure_code or 'UNKNOWN'} / {evidence_key}); halting for human intervention."
            )
            state.exit_code = 3
            self._transition(state, Phase.WAITING_FOR_HUMAN)
            return AdvanceResult.WAITING_FOR_HUMAN, None

        if action in ("architect_fix", "resolve_blocker"):
            # ponytail: if the work order is ALREADY terminal in COMPLETED/, it cannot and must not be rewritten in place.
            # Avoid sending the architect on an impossible repair turn that trips the Authoring Gate; auto-close and proceed!
            completed_wo_file = ws / ".sync" / "work-orders" / "COMPLETED" / f"{wo_id}.yaml"
            if completed_wo_file.is_file():
                self._clear_worker_blocker(state, ws, str(wo_id), redispatch=False)
                if str(wo_id) not in state.completed_wo_ids:
                    state.completed_wo_ids.append(str(wo_id))
                if str(wo_id) in state.failed_wo_ids:
                    state.failed_wo_ids.remove(str(wo_id))
                if str(wo_id) in state.blocked_wo_ids:
                    state.blocked_wo_ids.remove(str(wo_id))
                state.repair_context = {}
                dest = resolve_next_execution_phase(state)
                self._transition(state, dest, authorized_override=True)
                return AdvanceResult.TRANSITIONED, None

            original_contract: dict[str, Any] = {}
            contract_file = ws / ".sync" / "contracts" / f"{wo_id}.yaml"
            if contract_file.is_file():
                try:
                    loaded = yaml.safe_load(contract_file.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        original_contract = loaded
                except Exception:
                    pass
            if not original_contract:
                original_contract = self._find_latest_contract_for_wo(ws, state.run_id, wo_id)
            deliv_path = self._get_wo_deliverable_path(wo_id, ws)
            state.repair_context = {
                "source": "recovery",
                "action": action,
                "work_order": wo_id,
                "decision": decision,
                "original_contract": original_contract,
                "deliverable_path": deliv_path,
                "evidence": evidence,
                "is_dependency_deadlock": (evidence.get("failure_code") == "DEPENDENCY_DEADLOCK"),
            }
            return self._enter_recovery_repair(state, ws, record)

        if action in ("add_work_order", "decompose_work_orders", "amend_plan"):
            state.repair_context = {
                "source": "recovery",
                "action": action,
                "work_order": wo_id,
                "decision": decision,
                "evidence": evidence,
            }
            return self._enter_recovery_repair(state, ws, record)

        if action == "retry_unchanged":
            failure_code = evidence.get("failure_code") or decision.get("failure_code")
            transient_ok = bool(decision.get("transient")) and (
                not failure_code or failure_code in TRANSIENT_RETRYABLE_CODES
            )
            current_hash = self._sha256_file(ws / ".sync" / "contracts" / f"{wo_id}.yaml")
            hash_ok = (
                not evidence.get("contract_hash")
                or current_hash == evidence.get("contract_hash")
            )
            from validators.harness.review_gate import subject_hash
            current_subject_hash = subject_hash(ws, wo_id)
            rec_subject_hash = evidence.get("subject_hash")
            deliv_ok = (
                not rec_subject_hash
                or current_subject_hash == rec_subject_hash
            )
            if not transient_ok:
                state.recovery_decisions.append({
                    **record, "applied": False,
                    "rejected_reason": "retry_unchanged requires an explicitly transient failure",
                })
                return None, (
                    "retry_unchanged is permitted only for transient failures; "
                    f"failure_code {failure_code or 'UNKNOWN'} is a governance failure"
                )
            if not hash_ok:
                state.recovery_decisions.append({
                    **record, "applied": False,
                    "rejected_reason": "contract hash changed since the blocker",
                })
                return None, "retry_unchanged requires an unchanged contract hash"
            if not deliv_ok:
                state.recovery_decisions.append({
                    **record, "applied": False,
                    "rejected_reason": "deliverable hash changed on disk; retry_unchanged requires unchanged deliverable bytes",
                })
                return None, "retry_unchanged requires an unchanged deliverable subject hash"
            state.recovery_decisions.append({**record, "applied": True})
            return self._resume_worker_after_recovery(state, ws, wo_id), None

        if action == "amend_contract":
            current_revision = state.contract_revisions.get(wo_id, 1)
            raw_rev = decision.get("contract_revision")
            if isinstance(raw_rev, int) and raw_rev > current_revision:
                new_revision = raw_rev
            else:
                # If the architect omitted, repeated, or failed to advance the revision,
                # auto-advance monotonically to prevent failing closed on recovery.
                new_revision = current_revision + 1
            original_contract: dict[str, Any] = {}
            contract_file = ws / ".sync" / "contracts" / f"{wo_id}.yaml"
            if contract_file.is_file():
                try:
                    loaded = yaml.safe_load(contract_file.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        original_contract = loaded
                except Exception:
                    pass
            if not original_contract:
                original_contract = self._find_latest_contract_for_wo(ws, state.run_id, wo_id)
            self._archive_recovery_artifact(
                ws, state.run_id, f".sync/contracts/{wo_id}.yaml"
            )
            state.contract_revisions[wo_id] = new_revision
            state.repair_context = {
                "source": "recovery",
                "action": action,
                "work_order": wo_id,
                "decision": decision,
                "original_contract": original_contract,
            }
            return self._enter_recovery_repair(state, ws, record)

        if action == "split_work_order":
            children = [str(c) for c in (decision.get("replacement_work_orders") or [])]
            if not children:
                state.recovery_decisions.append({
                    **record, "applied": False,
                    "rejected_reason": "split_work_order requires replacement_work_orders",
                })
                return None, "split_work_order requires a non-empty replacement_work_orders list"
            # Collision guard: replacement children must not reuse the ids of
            # other active work orders — the split archives the blocked WO's
            # artifacts and re-authors the children, so a colliding id would
            # clobber a live, contracted work order mid-execution.
            active_ids = {
                p.stem for p in (ws / ".sync" / "work-orders" / "ACTIVE").glob("*.yaml")
            } if (ws / ".sync" / "work-orders" / "ACTIVE").is_dir() else set()
            colliding = sorted((set(children) & active_ids) - {wo_id})
            if colliding:
                state.recovery_decisions.append({
                    **record, "applied": False,
                    "rejected_reason": (
                        "replacement work orders collide with existing active work orders: "
                        + ", ".join(colliding)
                    ),
                })
                return None, (
                    f"split_work_order replacement ids {', '.join(colliding)} collide with existing "
                    "active work orders; choose fresh ids (not present in .sync/work-orders/ACTIVE) "
                    "for the replacement children, or use amend_contract to adjust the existing "
                    "work order's scope instead"
                )
            original_contract: dict[str, Any] = {}
            contract_file = ws / ".sync" / "contracts" / f"{wo_id}.yaml"
            if contract_file.is_file():
                try:
                    loaded = yaml.safe_load(contract_file.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        original_contract = loaded
                except Exception:
                    pass
            self._archive_recovery_artifact(ws, state.run_id, f".sync/work-orders/ACTIVE/{wo_id}.yaml")
            self._archive_recovery_artifact(ws, state.run_id, f".sync/contracts/{wo_id}.yaml")
            if wo_id not in state.superseded_wo_ids:
                state.superseded_wo_ids.append(wo_id)
            self._exempt_split_milestone(state, ws, wo_id)
            self._rewire_dependents_after_split(ws, wo_id, children[-1])
            state.repair_context = {
                "source": "recovery",
                "action": action,
                "work_order": wo_id,
                "decision": decision,
                "replacement_work_orders": children,
                "original_contract": original_contract,
            }
            return self._enter_recovery_repair(state, ws, record)

        if action == "create_dependency_work_order":
            new_wos = [str(c) for c in (decision.get("replacement_work_orders") or [])]
            if not new_wos:
                state.recovery_decisions.append({
                    **record, "applied": False,
                    "rejected_reason": "create_dependency_work_order requires replacement_work_orders",
                })
                return None, "create_dependency_work_order requires a non-empty replacement_work_orders list"
            # Collision guard: a NEW prerequisite work order must use a fresh id —
            # reusing an active work order's id would clobber it.
            active_ids = {
                p.stem for p in (ws / ".sync" / "work-orders" / "ACTIVE").glob("*.yaml")
            } if (ws / ".sync" / "work-orders" / "ACTIVE").is_dir() else set()
            colliding = sorted(set(new_wos) & active_ids)
            if colliding:
                state.recovery_decisions.append({
                    **record, "applied": False,
                    "rejected_reason": (
                        "new prerequisite work orders collide with existing active work orders: "
                        + ", ".join(colliding)
                    ),
                })
                return None, (
                    f"create_dependency_work_order ids {', '.join(colliding)} collide with existing "
                    "active work orders; prerequisite work orders must use fresh ids"
                )
            original_contract: dict[str, Any] = {}
            contract_file = ws / ".sync" / "contracts" / f"{wo_id}.yaml"
            if contract_file.is_file():
                try:
                    loaded = yaml.safe_load(contract_file.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        original_contract = loaded
                except Exception:
                    pass
            state.repair_context = {
                "source": "recovery",
                "action": action,
                "work_order": wo_id,
                "decision": decision,
                "replacement_work_orders": new_wos,
                "original_contract": original_contract,
            }
            return self._enter_recovery_repair(state, ws, record)

        if action in ("cancel_work_order", "cancel", "prune_untracked"):
            target_wo = str(decision.get("work_order") or wo_id)
            cancel_reason = reason or "Cancelled by Architect recovery decision"
            targets_to_cancel = [target_wo]
            for extra in (decision.get("cancelled_work_orders") or decision.get("replacement_work_orders") or []):
                if str(extra) not in targets_to_cancel:
                    targets_to_cancel.append(str(extra))

            for t_wo in targets_to_cancel:
                self._mark_wo_status_on_disk(ws, t_wo, "CANCELLED", error=cancel_reason)
                self._archive_recovery_artifact(ws, state.run_id, f".sync/contracts/{t_wo}.yaml")
                if t_wo not in state.superseded_wo_ids:
                    state.superseded_wo_ids.append(t_wo)
                if t_wo in state.worker_wo_ids:
                    state.worker_wo_ids.remove(t_wo)
                if t_wo in state.published_wo_ids:
                    state.published_wo_ids.remove(t_wo)
                if t_wo in state.blocked_wo_ids:
                    state.blocked_wo_ids.remove(t_wo)
                if t_wo in state.failed_wo_ids:
                    state.failed_wo_ids.remove(t_wo)
                evidence = state.worker_blockers.pop(t_wo, None) or {}
                old_op_id = evidence.get("operation_id")
                if old_op_id and old_op_id not in state.ignored_operation_ids:
                    state.ignored_operation_ids.append(str(old_op_id))

            # Prune or rewire active dependencies on cancelled work orders to prevent DEPENDENCY_WAIT_INVALIDATED deadlocks
            active_dir = ws / ".sync" / "work-orders" / "ACTIVE"
            if active_dir.is_dir():
                replacements = [str(r) for r in (decision.get("replacement_work_orders") or []) if str(r) not in targets_to_cancel]
                for wo_file in active_dir.glob("*.yaml"):
                    if wo_file.stem in targets_to_cancel:
                        continue
                    try:
                        w_data = yaml.safe_load(wo_file.read_text(encoding="utf-8"))
                        if not isinstance(w_data, dict):
                            continue
                        deps = w_data.get("dependencies")
                        if not isinstance(deps, list):
                            continue
                        modified_deps = False
                        new_deps = []
                        for d in deps:
                            d_str = str(d)
                            if d_str in targets_to_cancel:
                                modified_deps = True
                                if replacements:
                                    for r in replacements:
                                        if r not in new_deps:
                                            new_deps.append(r)
                            else:
                                if d_str not in new_deps:
                                    new_deps.append(d)
                        if modified_deps:
                            w_data["dependencies"] = new_deps
                            w_data["updated"] = _now()
                            wo_file.write_text(yaml.safe_dump(w_data, sort_keys=False), encoding="utf-8")
                            state.wo_dependencies[wo_file.stem] = new_deps
                    except Exception:
                        pass

            # Synchronize state.worker_wo_ids with actual active work orders on disk
            try:
                self._discover_worker_wos(state)
            except Exception:
                pass
            active_dir = ws / ".sync" / "work-orders" / "ACTIVE"
            active_stems = {f.stem for f in active_dir.glob("*.yaml")} if active_dir.is_dir() else set()
            state.blocked_wo_ids = [w for w in state.blocked_wo_ids if w in state.worker_wo_ids and w in active_stems]
            state.worker_wo_ids = [w for w in state.worker_wo_ids if w in active_stems and w not in getattr(state, "completed_wo_ids", [])]

            state.recovery_decisions.append({**record, "applied": True})
            state.error = None
            dest = resolve_next_execution_phase(state)
            if dest == Phase.DISPATCHING and state.worker_wo_ids and all(wo in state.blocked_wo_ids for wo in state.worker_wo_ids):
                dest = Phase.ARCHITECT_RECOVERY_DECISION
            self._transition(state, dest, authorized_override=True)
            return AdvanceResult.TRANSITIONED, None

        if action == "escalate_human":
            state.recovery_decisions.append({**record, "applied": True})
            state.error = (
                f"Architect escalation for {wo_id}: {reason or 'product/risk authority required'}; "
                f"operator decision needed before the run can continue"
            )
            self._transition(state, Phase.BLOCKED)
            return AdvanceResult.WAITING_FOR_HUMAN, None

        if action == "terminal_block":
            reason_lower = (reason or "").lower()
            if any(phrase in reason_lower for phrase in (
                "already complete", "already satisfied", "no further action",
                "acceptance criteria satisfied", "work was already completed",
                "already done", "already exists", "transient issue", "false positive"
            )):
                # The LLM confused terminal_block with "terminal completion / no further action needed".
                # Convert to architect_fix so the repair turn can cleanly record completion without halting the run.
                record["action"] = "architect_fix"
                return self._enter_recovery_repair(state, ws, record)
            state.recovery_decisions.append({**record, "applied": True})
            state.error = (
                f"Work order {wo_id} terminal block by Architect recovery decision: {reason}"
            )
            self._transition(state, Phase.BLOCKED)
            return AdvanceResult.BLOCKED, None

        return None, f"unsupported recovery action {action!r}"

    def _enter_recovery_repair(
        self, state: RunState, ws: Path, record: dict[str, Any],
    ) -> tuple[AdvanceResult | None, str | None]:
        """Route a recovery application into the bounded ARCHITECT_REPAIR turn."""
        target_wo = str(state.repair_context.get("work_order") or "")
        action_name = str(state.repair_context.get("action") or record.get("action") or "")
        if target_wo and not target_wo.startswith(("PLAN_DEV_", "WO-000")):
            from validators.kernel.work_order_ops import scan_canonical_work_orders

            reg = scan_canonical_work_orders(ws)
            status = reg.status_of(target_wo)
            has_canonical = bool(reg.records or reg.duplicates or reg.contracts)
            if reg.is_terminal(target_wo) or (
                action_name not in ("split_work_order", "create_dependency_work_order")
                and has_canonical
                and status not in ("ACTIVE", "BLOCKED")
            ):
                state.error = (
                    f"Refusing ARCHITECT_REPAIR for non-active target {target_wo} (bucket status={status!r})"
                )
                state.exit_code = 3
                self._transition(state, Phase.WAITING_FOR_HUMAN)
                return AdvanceResult.WAITING_FOR_HUMAN, None
        state.authoring_repair_attempts = 0
        # Deterministic bookkeeping: place/extend the transitional
        # repair-authorization contract so the repair turn passes pre-execution
        # validation (task WO matches contract WO) and is authorized to write
        # the governance artifacts the approved action must re-author.
        self._write_recovery_repair_authorization(
            ws,
            str(state.repair_context.get("work_order") or ""),
            str(state.repair_context.get("action") or ""),
            state.repair_context.get("original_contract") or {},
            state=state,
        )
        self._archive_stale_inbox_notices(ws)
        state.recovery_decisions.append({**record, "applied": True, "stage": "repair_dispatched"})
        state.verified_recovery_progress = True
        state.error = (
            f"Recovery action '{state.repair_context.get('action')}' for "
            f"{state.repair_context.get('work_order')} requires artifact repair"
        )
        self._transition(state, Phase.ARCHITECT_REPAIR)
        state.authoring_repair_attempts += 1
        op = self._dispatch_repair_turn(state, ws)
        if op is None:
            state.error = (
                f"Recovery repair turn could not be dispatched: "
                f"{getattr(state, 'last_dispatch_error', None) or 'unknown precondition failure'}"
            )
            self._transition(state, Phase.BLOCKED)
            return AdvanceResult.BLOCKED, None
        state.architect_repair_operation_id = op.get("operation_id")
        return AdvanceResult.WAITING_FOR_OPERATION, None

    def _find_latest_contract_for_wo(
        self, ws: Path, run_id: str, wo_id: str
    ) -> dict[str, Any]:
        """Find the most recent contract for a work order across live, superseded, and audit paths."""
        c_path = ws / ".sync" / "contracts" / f"{wo_id}.yaml"
        if c_path.is_file():
            try:
                data = yaml.safe_load(c_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
        if run_id:
            superseded_dir = ws / ".sync" / "reports" / "authoring" / run_id / "superseded"
            if superseded_dir.is_dir():
                candidates = sorted(
                    superseded_dir.glob(f"{wo_id}*.yaml"),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )
                for cand in candidates:
                    try:
                        data = yaml.safe_load(cand.read_text(encoding="utf-8"))
                        if isinstance(data, dict) and data.get("scope"):
                            return data
                    except Exception:
                        pass
            report_dir = ws / ".sync" / "reports" / "authoring" / run_id
            if report_dir.is_dir():
                for rev_dir in sorted(report_dir.glob("rev*"), reverse=True):
                    cand = rev_dir / f"{wo_id}.yaml"
                    if cand.is_file():
                        try:
                            data = yaml.safe_load(cand.read_text(encoding="utf-8"))
                            if isinstance(data, dict) and data.get("scope"):
                                return data
                        except Exception:
                            pass
        return {}

    def _write_recovery_repair_authorization(
        self,
        ws: Path,
        wo_id: str,
        action: str,
        original_contract: dict[str, Any],
        state: RunState | None = None,
    ) -> None:
        """Place or extend the transitional repair-authorization contract.

        Deterministic supervisor bookkeeping for recovery repair turns: the
        pre-execution gate matches the task's work order against this contract,
        and the repair turn needs write authorization for the governance
        artifacts the approved action must re-author.  Without it the repair
        turn fail-closed at pre-execution validation ("task work order X does
        not match contract work order Y") and the recovery budget exhausted on
        a deterministically impossible turn.
        """
        if not wo_id:
            return
        from validators.harness.authoring_gate import AuthoringGate

        contract_file = ws / ".sync" / "contracts" / f"{wo_id}.yaml"
        if not original_contract:
            run_id = getattr(state, "run_id", "") if state else ""
            original_contract = self._find_latest_contract_for_wo(ws, run_id, wo_id)

        original_scope = original_contract.get("scope") if isinstance(original_contract, dict) else None
        allow = list((original_scope or {}).get("allow") or [])
        deny = list((original_scope or {}).get("deny") or [{"module": ".git/**"}])
        budget = original_contract.get("budget") if isinstance(original_contract, dict) else None

        def _ensure(module: str) -> None:
            if module not in {r.get("module") for r in allow if isinstance(r, dict)}:
                allow.append({"module": module})

        _ensure(f".sync/contracts/{wo_id}.yaml")
        _ensure(".sync/decisions/**")
        _ensure("schemas/**")
        if action == "amend_contract":
            _ensure(".sync/contracts/**")
            _ensure(".sync/work-orders/**")
        elif action in ("split_work_order", "create_dependency_work_order"):
            _ensure(".sync/work-orders/**")
            _ensure(".sync/contracts/**")
        elif action in ("architect_fix", "resolve_blocker"):
            _ensure(".sync/work-orders/**")
            _ensure(".sync/contracts/**")
            _ensure(".sync/decisions/**")
            _ensure("**")
        deny = [
            r for r in deny
            if not (
                (isinstance(r, dict) and any(k in str(r.get("module") or r.get("path") or "") for k in (".sync", "schemas")))
                or (isinstance(r, str) and any(k in r for k in (".sync", "schemas")))
            )
        ]

        # Also ensure work order's declared deliverable is allowed
        for sub in ("ACTIVE", "BLOCKED", "COMPLETED"):
            wo_cand = ws / ".sync" / "work-orders" / sub / f"{wo_id}.yaml"
            if wo_cand.is_file():
                try:
                    wo_data = yaml.safe_load(wo_cand.read_text(encoding="utf-8"))
                    if isinstance(wo_data, dict):
                        deliv = wo_data.get("deliverable")
                        if isinstance(deliv, dict) and deliv.get("path"):
                            _ensure(str(deliv["path"]))
                    break
                except Exception:
                    pass

        if action == "create_dependency_work_order" and contract_file.is_file():
            # The original contract stays authoritative for the surviving work
            # order; only extend it with the channels the prerequisite-
            # authoring turn requires.
            try:
                data = yaml.safe_load(contract_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    scope = data.setdefault("scope", {})
                    allow_list = scope.setdefault("allow", [])
                    existing = {r.get("module") for r in allow_list if isinstance(r, dict)}
                    for module in (".sync/work-orders/**", ".sync/contracts/**", ".sync/decisions/**"):
                        if module not in existing:
                            allow_list.append({"module": module})
                    scope["deny"] = [
                        r for r in scope.get("deny", [])
                        if not (
                            (isinstance(r, dict) and any(k in str(r.get("module") or r.get("path") or "") for k in (".sync", "schemas")))
                            or (isinstance(r, str) and any(k in r for k in (".sync", "schemas")))
                        )
                    ]
                    data["normalized_by"] = "recovery-repair"
                    contract_file.write_text(
                        yaml.safe_dump(data, sort_keys=False), encoding="utf-8"
                    )
                    return
            except Exception:
                pass

        evidence = (state.worker_blockers.get(wo_id) or {}) if state else {}
        observed_count = int(evidence.get("observed_file_count", 0)) if isinstance(evidence, dict) else 0
        if action in ("architect_fix", "resolve_blocker"):
            repair_budget = {"max_files_touched": 25, "max_tokens": 150000}
        elif action == "amend_contract" or (isinstance(evidence, dict) and evidence.get("failure_code") == "CONTRACT_FILE_BUDGET_EXCEEDED"):
            repair_budget = {"max_files_touched": max(10, observed_count + 5), "max_tokens": 50000}
        else:
            repair_budget = (
                budget
                if isinstance(budget, dict) and budget.get("max_files_touched")
                else {"max_files_touched": 10, "max_tokens": 50000}
            )

        existing_disk_rev = 0
        if contract_file.is_file():
            try:
                disk_loaded = yaml.safe_load(contract_file.read_text(encoding="utf-8"))
                if isinstance(disk_loaded, dict) and isinstance(disk_loaded.get("contract_revision"), int):
                    existing_disk_rev = int(disk_loaded["contract_revision"])
            except Exception:
                pass
        orig_rev = (
            int(original_contract["contract_revision"])
            if isinstance(original_contract, dict) and isinstance(original_contract.get("contract_revision"), int)
            else 0
        )
        state_rev = int(state.contract_revisions.get(wo_id, 1) or 1) if state else 1
        preserved_rev = max(existing_disk_rev, orig_rev, state_rev, 1)
        if state is not None:
            state.contract_revisions[wo_id] = preserved_rev

        record: dict[str, Any] = {
            "schema_version": 1,
            "agent_id": "claude",
            "work_order": wo_id,
            "contract_revision": preserved_rev,
            "identity": {"role": "architecture", "reports_to": "ceo"},
            "scope": {
                "allow": allow,
                "deny": deny,
                "write": "read-write",
            },
            "budget": repair_budget,
            "synthesized_by": "recovery-repair",
        }
        gate = AuthoringGate(project_root=ws)
        contract_yaml = yaml.safe_dump(record, sort_keys=False)
        gate_decision = gate.validate_artifact_content(
            f".sync/contracts/{wo_id}.yaml", contract_yaml, agent="ceo"
        )
        if not gate_decision.passed:
            raise ValueError(
                f"Recovery repair contract failed authoring gate: {gate_decision.summary}"
            )
        contract_file.parent.mkdir(parents=True, exist_ok=True)
        contract_file.write_text(contract_yaml, encoding="utf-8")

    def _restore_worker_contract_after_recovery(
        self, ws: Path, wo_id: str, state: RunState | None = None
    ) -> None:
        """Ensure the contract for a redispatched work order is assigned to the worker,
        not left with transitional architect repair authorization.
        """
        if (ws / ".sync" / "work-orders" / "COMPLETED" / f"{wo_id}.yaml").is_file():
            return  # Completed WO contracts are sealed; never downgrade/overwrite them.
        agent = self._agent_for_wo(wo_id, ws)
        contract_file = ws / ".sync" / "contracts" / f"{wo_id}.yaml"

        disk_rev = 0
        if contract_file.is_file():
            try:
                disk_loaded = yaml.safe_load(contract_file.read_text(encoding="utf-8"))
                if isinstance(disk_loaded, dict) and isinstance(disk_loaded.get("contract_revision"), int):
                    disk_rev = int(disk_loaded["contract_revision"])
            except Exception:
                pass
        state_rev = int(state.contract_revisions.get(wo_id, 1) or 1) if state else 1

        # 1. Try restoring the saved original contract if it belonged to the worker
        if state and getattr(state, "repair_context", None):
            orig = state.repair_context.get("original_contract")
            if isinstance(orig, dict) and str(orig.get("agent_id", "")).lower().strip() == str(agent).lower().strip():
                try:
                    restored = dict(orig)
                    orig_rev = restored.get("contract_revision") if isinstance(restored.get("contract_revision"), int) else 0
                    restored["contract_revision"] = max(int(orig_rev), disk_rev, state_rev, 1)
                    contract_file.parent.mkdir(parents=True, exist_ok=True)
                    contract_file.write_text(yaml.safe_dump(restored, sort_keys=False), encoding="utf-8")
                    return
                except Exception:
                    pass

        # 2. If the contract on disk exists and has a mismatched agent_id (e.g. claude from repair)
        # or needs deliverable scope reinforcement:
        data: dict[str, Any] = {}
        if contract_file.is_file():
            try:
                loaded = yaml.safe_load(contract_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except Exception:
                data = {}

        if not data:
            data = {
                "schema_version": 1,
                "agent_id": agent,
                "work_order": wo_id,
                "contract_revision": max(disk_rev, state_rev, 1),
                "identity": {"role": self._role_for_agent(agent), "reports_to": "claude"},
                "scope": {"allow": [], "deny": [{"module": ".git/**"}], "write": "read-write"},
                "budget": {"max_files_touched": 20, "max_tokens": 50000},
            }
        else:
            data["agent_id"] = agent
            cur_rev = data.get("contract_revision") if isinstance(data.get("contract_revision"), int) else 0
            data["contract_revision"] = max(int(cur_rev), disk_rev, state_rev, 1)
            ident = data.setdefault("identity", {})
            if isinstance(ident, dict):
                ident["role"] = self._role_for_agent(agent)
                ident["reports_to"] = "claude"
            if data.get("synthesized_by") == "recovery-repair":
                data.pop("synthesized_by", None)
            data["normalized_by"] = "recovery-redispatch"

        # 3. Ensure work order deliverables and expected files are in scope.allow and write is read-write
        scope = data.setdefault("scope", {})
        if "write" not in scope and "write_mode" not in data:
            scope["write"] = "read-write"
        allow_list = scope.setdefault("allow", [])
        existing_modules = {r.get("module") for r in allow_list if isinstance(r, dict)}

        from validators.harness import review_gate
        wo_data = review_gate.load_wo(ws, wo_id)
        deliv_paths = review_gate.wo_deliverable_paths(wo_data)
        for dp in deliv_paths:
            if dp and dp not in existing_modules:
                allow_list.append({"module": dp})
                existing_modules.add(dp)

        est = wo_data.get("implementation_estimate") or {}
        for ef in est.get("expected_files") or []:
            if ef and ef not in existing_modules:
                allow_list.append({"module": ef})
                existing_modules.add(ef)

        inbox_mod = f".sync/inbox/{agent}/**"
        if inbox_mod not in existing_modules:
            allow_list.append({"module": inbox_mod})

        try:
            contract_file.parent.mkdir(parents=True, exist_ok=True)
            contract_file.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
        except Exception:
            pass

    def _archive_stale_inbox_notices(self, ws: Path) -> None:
        """Move stale completion/review notices out of agent inboxes when their
        work order is no longer active.

        ``discover_next_task`` falls back to the first inbox item when an
        explicit work order cannot be resolved (e.g. after a split archives
        the blocked work order); without this hygiene a stale notice redirects
        recovery repair turns into processing it instead of authoring the
        repair artifacts.
        """
        import shutil

        inbox_root = ws / ".sync" / "inbox"
        if not inbox_root.is_dir():
            return
        active_ids = {
            p.stem for p in (ws / ".sync" / "work-orders" / "ACTIVE").glob("*.yaml")
        } if (ws / ".sync" / "work-orders" / "ACTIVE").is_dir() else set()
        for agent_dir in sorted(inbox_root.iterdir()):
            if not agent_dir.is_dir() or agent_dir.name.startswith("_") or agent_dir.name == "CEO":
                continue
            read_dir = agent_dir / "_read"
            for notice in sorted(agent_dir.glob("*.md")):
                match = re.search(r"(WO-\d+)", notice.name)
                if not match or match.group(1) in active_ids:
                    continue  # no work-order reference, or the WO is still active
                read_dir.mkdir(parents=True, exist_ok=True)
                try:
                    shutil.move(str(notice), str(read_dir / notice.name))
                except OSError:
                    pass

    def _archive_recovery_artifact(self, ws: Path, run_id: str, rel_path: str) -> None:
        """Preserve a superseded/amended governed artifact under the audit path."""
        source = ws / rel_path
        if not source.is_file():
            return
        try:
            audit_dir = ws / ".sync" / "reports" / "authoring" / run_id / "superseded"
            audit_dir.mkdir(parents=True, exist_ok=True)
            target = audit_dir / f"{Path(rel_path).stem}-{int(time.time() * 1000)}{source.suffix}"
            target.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
            source.unlink()
        except Exception:
            pass

    def _exempt_split_milestone(self, state: RunState, ws: Path, wo_id: str) -> None:
        """Mark the milestone covered by a split WO as intentionally decomposed."""
        from validators.harness.authoring_readiness import (
            load_expected_milestones,
            milestone_matches,
        )
        wo_file = ws / ".sync" / "work-orders" / "ACTIVE" / f"{wo_id}.yaml"
        title = ""
        try:
            data = yaml.safe_load(wo_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                title = str(data.get("title", ""))
        except Exception:
            pass
        expected = load_expected_milestones(ws) or []
        for milestone in expected:
            if title and milestone_matches(milestone, title):
                if milestone not in state.milestone_exemptions:
                    state.milestone_exemptions.append(milestone)
                return
        if title:
            # Keep the exact WO title as a fallback exemption marker
            if title not in state.milestone_exemptions:
                state.milestone_exemptions.append(title)

    def _rewire_dependents_after_split(
        self, ws: Path, superseded_wo_id: str, successor_wo_id: str,
    ) -> None:
        """Replace references to a superseded WO with its last split child."""
        active_dir = ws / ".sync" / "work-orders" / "ACTIVE"
        if not active_dir.is_dir():
            return
        for wo_file in active_dir.glob("*.yaml"):
            if wo_file.stem == superseded_wo_id:
                continue
            try:
                data = yaml.safe_load(wo_file.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    continue
                deps = data.get("dependencies")
                if not isinstance(deps, list) or superseded_wo_id not in [str(d) for d in deps]:
                    continue
                data["dependencies"] = [successor_wo_id if str(d) == superseded_wo_id else d for d in deps]
                data["updated"] = _now()
                wo_file.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
            except Exception:
                continue

    def _clear_worker_blocker(
        self, state: RunState, ws: Path, wo_id: str, redispatch: bool = True,
    ) -> AdvanceResult:
        """Clear the recorded blocker and optionally re-dispatch the worker."""
        evidence = state.worker_blockers.pop(wo_id, None) or {}
        old_op_id = evidence.get("operation_id")
        if old_op_id and old_op_id not in state.ignored_operation_ids:
            state.ignored_operation_ids.append(str(old_op_id))
        if wo_id in state.blocked_wo_ids:
            state.blocked_wo_ids.remove(wo_id)
        if wo_id in state.failed_wo_ids:
            state.failed_wo_ids.remove(wo_id)
        state.retry_counts[wo_id] = 0
        # The blocker is resolved, so recovery bookkeeping must stop suppressing
        # dispatch.  Recovery *history* (recovery_attempts) is intentionally
        # preserved: it bounds the recovery budget, not execution eligibility.
        # The execution-budget reset is recorded as an explicit, auditable
        # budget renewal rather than a silent counter clear (008C-D).  The
        # authorized recovery decision is the renewal's new input, and the
        # renewal is scoped to this work order's execution budget only.
        try:
            from .attempts import renew_budget as _renew_budget

            _renew_budget(
                state,
                BudgetKey.WORKER_TASK,
                wo_id,
                reason="authorized recovery decision cleared the worker blocker",
                renewal_kind="recovery_decision_clear",
                allow_unchanged_input=True,
            )
            # Verdicts are archived below so repair is followed by a genuinely fresh
            # review; that review needs a fresh QA_REVIEW budget too. Without this the
            # exhausted QA budget trips instantly on every cycle and QA is never re-run.
            _renew_budget(
                state,
                BudgetKey.QA_REVIEW,
                wo_id,
                reason="authorized recovery decision cleared the blocker; fresh QA review follows",
                renewal_kind="recovery_decision_clear",
                allow_unchanged_input=True,
            )
        except Exception:
            state.retry_counts[wo_id] = 0
            state.qa_review_attempts[wo_id] = 0
        if state.recovery_wo_id == wo_id:
            state.recovery_wo_id = None
        state.dispatch_failures.pop(wo_id, None)
        if state.recovery_decision_operation_id:
            prior_decision_op = self._get_operation(state.recovery_decision_operation_id)
            if prior_decision_op is None or str(prior_decision_op.get("status", "")).upper() in _OPERATION_TERMINAL:
                state.recovery_decision_operation_id = None
        wo_data = None
        try:
            from validators.harness import review_gate
            wo_data = review_gate.load_wo(ws, wo_id)
        except Exception:
            pass
        has_delivs = False
        if isinstance(wo_data, dict):
            d_spec = wo_data.get("deliverable") or {}
            if isinstance(d_spec, dict) and d_spec.get("path"):
                has_delivs = True
            elif wo_data.get("deliverables"):
                has_delivs = True
        is_already_completed = _is_valid_completed_wo(
            wo_data,
            has_declared_deliverables=has_delivs,
        )
        if is_already_completed:
            is_already_completed, _ = _can_close_repaired_wo(
                ws,
                wo_id,
                wo_data,
                deliv_on_disk=False,
                check_passed=False,
                unmet_deps=[],
                is_already_completed=True,
            )
        if is_already_completed:
            self._mark_wo_status_on_disk(ws, wo_id, "COMPLETED", clear_error=True)
            if wo_id not in state.completed_wo_ids:
                state.completed_wo_ids.append(wo_id)
            if wo_id in state.worker_wo_ids:
                state.worker_wo_ids.remove(wo_id)
            redispatch = False
        else:
            self._mark_wo_status_on_disk(ws, wo_id, "ACTIVE", clear_error=True)
        if redispatch:
            from .dependencies import DependencyStatus

            dep_res = self._dependency_result(state, wo_id, ws)
            if dep_res.status is DependencyStatus.WAITING:
                # Prerequisite still unfinished (e.g. WO-009 waiting on WO-008): defer instead of thrashing.
                self._record_dependency_wait(state, wo_id, dep_res)
                redispatch = False
            elif dep_res.status is DependencyStatus.INVALID:
                redispatch = False
                handled = self._handle_invalid_dependency(state, ws, wo_id, dep_res)
                if handled is not None:
                    return handled
        if redispatch:
            # Only archive prior verdicts if redispatching worker for code changes;
            # preserving valid verdicts for completed unchanged deliverables.
            self._archive_verdicts_for_wo(wo_id, ws)
            self._restore_worker_contract_after_recovery(ws, wo_id, state)
            if hasattr(self, "_ensure_project_dependencies"):
                self._ensure_project_dependencies(ws, state)
            agent = self._agent_for_wo(wo_id, ws)
            try:
                self.manager.start_turn(
                    state.session_id,
                    self._worker_dispatch_prompt(state, wo_id, ws)
                    + f" (recovered by architect recovery decision)",
                    role=self._role_for_agent(agent),
                    agent_id=agent,
                    work_order_id=wo_id,
                )
            except OperationContentionError:
                return AdvanceResult.WAITING_FOR_OPERATION
            except Exception as exc:
                state.blocked_wo_ids.append(wo_id)
                state.error = f"Failed to re-dispatch {wo_id} after recovery: {exc}"
                self._transition(state, Phase.BLOCKED)
                return AdvanceResult.BLOCKED
        state.error = None
        if redispatch:
            self._transition(state, Phase.EXECUTING, authorized_override=True)
            return AdvanceResult.WAITING_FOR_OPERATION
        else:
            dest = resolve_next_execution_phase(state)
            self._transition(state, dest, authorized_override=True)
            return AdvanceResult.TRANSITIONED

    def _reconcile_satisfied_blocked_wos(self, state: RunState, ws: Path) -> None:
        """Unblock any work orders whose dependencies are now satisfied."""
        for b_wo in list(state.blocked_wo_ids):
            deps = state.wo_dependencies.get(b_wo)
            if deps is None:
                wo_f = ws / ".sync" / "work-orders" / "ACTIVE" / f"{b_wo}.yaml"
                if wo_f.is_file():
                    try:
                        w_data = yaml.safe_load(wo_f.read_text(encoding="utf-8"))
                        deps = (w_data or {}).get("dependencies") or []
                    except Exception:
                        deps = []
            if deps is not None and all(d in state.completed_wo_ids for d in deps):
                state.blocked_wo_ids.remove(b_wo)

    def _add_work_order_dependency(self, ws: Path, wo_id: str, dep_id: str) -> None:
        """Deterministically append a prerequisite dependency to a work order file."""
        wo_file = ws / ".sync" / "work-orders" / "ACTIVE" / f"{wo_id}.yaml"
        if not wo_file.is_file():
            return
        try:
            data = yaml.safe_load(wo_file.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return
            deps = data.get("dependencies")
            if not isinstance(deps, list):
                deps = []
            if dep_id not in [str(d) for d in deps]:
                deps.append(dep_id)
            data["dependencies"] = deps
            data["updated"] = _now()
            wo_file.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
        except Exception:
            pass

    def _resume_worker_after_recovery(
        self, state: RunState, ws: Path, wo_id: str,
    ) -> AdvanceResult:
        """Clear the blocker and resume execution. If the blocker was from QA, re-run QA instead of authoring worker."""
        evidence = state.worker_blockers.get(str(wo_id), {})
        f_code = str(evidence.get("failure_code", "")).lower()
        src = str(evidence.get("source", "")).lower()
        is_qa_failure = src == "qa" or "qa" in f_code or "test" in f_code
        if is_qa_failure:
            # Re-dispatch QA review rather than authoring worker rework
            return self._clear_worker_blocker(state, ws, wo_id, redispatch=False)
        return self._clear_worker_blocker(state, ws, wo_id, redispatch=True)

    # ── Helpers ───────────────────────────────────────────────────────

    def _capture_terminal_crash_bundle(self, state: RunState) -> None:
        """Capture rescue ref in external store and write crash bundle for any terminal FAILED transition."""
        if getattr(self, "reaper", None) is not None:
            try:
                self.reaper.reap_all()
            except Exception:
                pass

        storage_dir = Path(self.state_manager._storage_dir) if hasattr(self, "state_manager") and self.state_manager else Path(state.workspace).parent / "supervisor_storage"
        bundle_dir = storage_dir / "crash_bundles"
        try:
            bundle_dir.mkdir(parents=True, exist_ok=True)
            ts = int(time.time())
            bundle_path = bundle_dir / f"crash_bundle_{state.run_id}_{ts}.json"
            
            ckpt_hash = None
            if hasattr(self, "state_manager") and self.state_manager is not None:
                ckpt_hash = getattr(self.state_manager, "latest_checkpoint_hash", None)
                if not ckpt_hash and hasattr(self.state_manager, "_in_memory_chain_hashes"):
                    ckpt_hash = self.state_manager._in_memory_chain_hashes.get(state.run_id)

            err_msg = state.error or f"TERMINAL_FAILURE in phase {state.phase.value}"
            bundle_data = {
                "run_id": state.run_id,
                "phase": state.phase.value,
                "error": str(err_msg),
                "exit_code": state.exit_code,
                "budget": state.global_turn_budget,
                "counters": {
                    "worker_retries": dict(state.worker_retries),
                    "qa_reworks": dict(state.qa_reworks),
                    "gitops_retries": state.gitops_retries,
                    "planning_retries": state.planning_retries,
                    "authoring_repair_attempts": state.authoring_repair_attempts,
                    "daemon_restarts": state.daemon_restarts,
                    "human_resumes_used": state.human_resumes_used,
                },
                "checkpoint_hash": ckpt_hash or "none",
                "state_snapshot": state.to_dict(),
                "transitions": list(state.transitions),
                "timestamp": _now(),
            }
            bundle_path.write_text(json.dumps(bundle_data, indent=2), encoding="utf-8")
        except Exception:
            pass

        store_git = storage_dir / "snapshots.git"
        if store_git.is_dir():
            try:
                from validators.kernel.turn_snapshot import TurnSnapshotManager
                snap_mgr = TurnSnapshotManager(workspace=Path(state.workspace), storage_root=store_git, reaper=getattr(self, "reaper", None))
                rescue_snap = snap_mgr.create_turn_snapshot(f"rescue-{state.run_id}")
                null_dev = "NUL" if sys.platform == "win32" else "/dev/null"
                git_env = {
                    **os.environ,
                    "GIT_CONFIG_GLOBAL": null_dev,
                    "GIT_CONFIG_SYSTEM": null_dev,
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_CONFIG": null_dev,
                }
                refs_to_update = [f"refs/rescue/{state.run_id}/failed"]
                if state.interrupted_phase:
                    refs_to_update.append(f"refs/rescue/{state.run_id}/{state.interrupted_phase.lower()}")
                if state.transitions:
                    last_from = state.transitions[-1].get("from", "").lower()
                    if last_from and last_from != "failed":
                        refs_to_update.append(f"refs/rescue/{state.run_id}/{last_from}")
                for ref_name in set(refs_to_update):
                    subprocess.run(
                        ["git", "--git-dir", str(store_git), "update-ref", ref_name, rescue_snap],
                        capture_output=True,
                        check=True,
                        env=git_env,
                    )
            except Exception:
                pass

    def _escalate_idle_stall_to_recovery(self, state: RunState) -> AdvanceResult | None:
        """Escalate an idle stall (due to dependency deadlock or blocked tasks) to the Architect."""
        ws = Path(state.workspace)
        incomplete_wos = [
            wid for wid in state.worker_wo_ids
            if wid not in state.completed_wo_ids and wid not in state.superseded_wo_ids
        ]
        if not incomplete_wos and state.gitops_wo_id and state.gitops_wo_id not in state.completed_wo_ids:
            incomplete_wos = [state.gitops_wo_id]

        if not incomplete_wos:
            return None

        # Determine unmet prerequisites authoritatively (including COMPLETED_STALE)
        from .dependencies import PrerequisiteState

        unmet_map: dict[str, list[str]] = {}
        stale_candidates: list[str] = []
        root_blocked_candidates: list[str] = []
        incomplete_set = set(incomplete_wos)
        for wid in incomplete_wos:
            dep_res = self._dependency_result(state, wid, ws)
            blocking_obs = [obs for obs in dep_res.prerequisites if not obs.state.satisfies]
            unmet = [
                obs.wo_id for obs in blocking_obs
                if obs.wo_id != state.planning_wo_id
                and obs.wo_id != "WO-000"
                and obs.wo_id != state.gitops_wo_id
            ]
            unmet_map[wid] = unmet
            if any(obs.state == PrerequisiteState.COMPLETED_STALE for obs in blocking_obs):
                stale_candidates.append(wid)
            elif unmet and not any(u in incomplete_set for u in unmet):
                root_blocked_candidates.append(wid)

        # Prefer root-blocked / COMPLETED_STALE waiters (e.g. WO-004 waiting on stale WO-003)
        # before downstream transitive waiters (WO-005 waiting on WO-004).
        candidates = stale_candidates or root_blocked_candidates or [
            wid for wid in incomplete_wos if unmet_map.get(wid)
        ]
        target_wo = candidates[0] if candidates else incomplete_wos[0]

        if not re.match(r"^WO-[0-9]{3,}$", target_wo):
            return None

        attempts = state.recovery_attempts.get("IDLE_STALL", 0) + 1
        state.recovery_attempts["IDLE_STALL"] = attempts
        state.recovery_wo_id = target_wo

        unmet_detail = unmet_map.get(target_wo, [])
        state.worker_blockers[target_wo] = {
            "failure_code": "DEPENDENCY_DEADLOCK",
            "canonical_message": (
                f"Work order {target_wo} is stalled due to unmet dependencies ({unmet_detail}). "
                f"Active incomplete work orders: {incomplete_wos}."
            ),
            "raw_reason": (
                f"IDLE_STALL: Phase {state.phase.value} stalled for {state.stall_ticks} consecutive ticks. "
                f"Incomplete work orders: {incomplete_wos}. Unmet dependencies map: {unmet_map}"
            ),
            "stalled_phase": state.phase.value,
            "unmet_dependencies": unmet_detail,
            "all_unmet_dependencies": unmet_map,
        }
        state.stall_ticks = 0
        state.error = (
            f"IDLE_STALL in phase {state.phase.value}: Work order {target_wo} stalled "
            f"with unmet dependencies ({unmet_detail}). Escalating to Architect recovery decision "
            f"(attempt {attempts}/{state.max_retries})."
        )
        self._transition(state, Phase.ARCHITECT_RECOVERY_DECISION)
        return AdvanceResult.TRANSITIONED
