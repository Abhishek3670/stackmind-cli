"""Composed lifecycle supervisor.

Behaviour lives in focused mixin modules; this module assembles them into the public
``LifecycleSupervisor``.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import os
import sys
import threading
import time
import uuid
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
    _budget_lock_for,
    bind_operation_reservation,
    evaluate_retry_budget,
    release_operation_turn,
    reserve_operation_turn,
    start_attempt,
)
from .controls import _ControlsMixin
from .execution import _ExecutionMixin
from .gitops import _GitopsMixin
try:
    from enum import Enum
    yaml.SafeDumper.add_multi_representer(
        Enum,
        lambda dumper, data: dumper.represent_str(str(data.value if hasattr(data, "value") else data)),
    )
except Exception:
    pass

from .models import (
    _OPERATION_TERMINAL,
    DEFAULT_TIMEOUTS,
    EXIT_BUDGET_EXHAUSTED,
    EXIT_FAILURE,
    EXIT_HEADLESS_TIMEOUT,
    EXIT_INTEGRITY_VIOLATION,
    EXIT_PLAN_REJECTED,
    EXIT_RETRIES_EXHAUSTED,
    EXIT_SUCCESS,
    AdvanceResult,
    BudgetExhaustedError,
    OperationContentionError,
    Phase,
    RunState,
    SupervisorOutcome,
    SupervisorStateManager,
    classify_supervisor_outcome,
)
from .phases import _PhasesMixin
from .recovery import _RecoveryMixin
from .release import (
    archive_blocked_work_orders,
)
from .review import _ReviewMixin
from .status import _StatusMixin

logger = logging.getLogger("stackmind.supervisor")

class LifecycleSupervisor(
    _PhasesMixin,
    _ExecutionMixin,
    _ReviewMixin,
    _RecoveryMixin,
    _GitopsMixin,
    _StatusMixin,
    _ControlsMixin,
):
    """Deterministic lifecycle driver using SessionManager as execution substrate.

    Usage::

        supervisor = LifecycleSupervisor(session_manager)
        run_state = supervisor.start_run("run-001", "Create a login page", workspace, session_id)
        while True:
            result = supervisor.advance(run_state)
            if result in (AdvanceResult.COMPLETE, AdvanceResult.FAILED, AdvanceResult.BLOCKED):
                break
            if result == AdvanceResult.WAITING_FOR_HUMAN:
                # present plan to user, wait for approve_plan() / reject_plan()
                break
            if result == AdvanceResult.WAITING_FOR_OPERATION:
                # poll or wait for operation completion event
                time.sleep(2)
    """

    def __init__(
        self,
        manager: Any,
        max_contention_retries: int = 50,
        state_manager: SupervisorStateManager | None = None,
        reaper: Any | None = None,
        timeouts: dict[Any, float] | None = None,
        ci_wait_timeout: float | None = None,
        ci_run_timeout: float | None = None,
        headless: bool | None = None,
    ) -> None:
        """Initialise with a SessionManager (or compatible mock)."""
        self.manager = manager
        self.max_contention_retries = max_contention_retries
        self.state_manager = state_manager or SupervisorStateManager()
        self._current_state: RunState | None = None
        if reaper is not None:
            self.reaper = reaper
        else:
            try:
                from validators.kernel.process_reaper import get_global_reaper
                self.reaper = get_global_reaper()
            except Exception:
                self.reaper = None

        self.timeouts = dict(DEFAULT_TIMEOUTS)
        self._has_explicit_timeouts = bool(timeouts)
        if timeouts:
            self.timeouts.update(timeouts)
        self.ci_wait_timeout = float(
            ci_wait_timeout
            if ci_wait_timeout is not None
            else os.environ.get("SUPERVISOR_CI_WAIT_TIMEOUT", self.timeouts.get("ci_wait_timeout", 60.0))
        )
        self._ci_run_timeout_explicit = (
            ci_run_timeout is not None or "SUPERVISOR_CI_RUN_TIMEOUT" in os.environ
        )
        self.ci_run_timeout = float(
            ci_run_timeout
            if ci_run_timeout is not None
            else os.environ.get("SUPERVISOR_CI_RUN_TIMEOUT", self.timeouts.get("ci_run_timeout", 1800.0))
        )
        self.headless = (
            headless
            if headless is not None
            else (os.environ.get("SUPERVISOR_HEADLESS", os.environ.get("CI", "0")).lower() in ("1", "true"))
        )
        self._wrap_manager_for_budget()

    def get_timeout_for_phase(self, phase: Phase | str) -> float:
        """Retrieve the configured timeout for a given phase (0.0 disables deadline)."""
        base_to: float | None = None
        env_key: str | None = None
        if isinstance(phase, Phase):
            env_key = f"SUPERVISOR_TIMEOUT_{phase.name.upper()}"
        elif isinstance(phase, str):
            env_key = f"SUPERVISOR_TIMEOUT_{phase.upper()}"
        has_env_override = bool(env_key and env_key in os.environ)

        if self._has_explicit_timeouts and phase in self.timeouts:
            base_to = float(self.timeouts[phase])
        elif has_env_override and env_key is not None:
            try:
                base_to = float(os.environ[env_key])
            except ValueError:
                pass
        if base_to is None:
            if phase in self.timeouts:
                base_to = float(self.timeouts[phase])
            elif isinstance(phase, Phase):
                if phase.value in self.timeouts:
                    base_to = float(self.timeouts[phase.value])
                elif phase.name.lower() in self.timeouts:
                    base_to = float(self.timeouts[phase.name.lower()])
            elif isinstance(phase, str):
                for k, v in self.timeouts.items():
                    if isinstance(k, Phase) and (k.value == phase or k.name.lower() == phase.lower()):
                        base_to = float(v)
                        break
                    if isinstance(k, str) and k.lower() == phase.lower():
                        base_to = float(v)
                        break
        if base_to is None:
            base_to = float(DEFAULT_TIMEOUTS.get(phase, 3600.0))

        # Honor settings.json client_timeout (0 disables interactive turn deadline unless explicitly overridden)
        try:
            from validators.kernel.settings import find_settings_file, load_settings

            ws_path = getattr(self.manager, "workspace", None) or (
                getattr(self, "_current_state", None) and getattr(self._current_state, "workspace", None)
            )
            if ws_path:
                has_settings = find_settings_file(ws_path) is not None
                s_obj = load_settings(ws_path)
                configured_to = int(getattr(s_obj, "client_timeout", 0) or 0)
                if configured_to > 0:
                    base_to = max(base_to, float(configured_to))
                elif (
                    has_settings
                    and configured_to <= 0
                    and not self._has_explicit_timeouts
                    and not self.headless
                    and not has_env_override
                ):
                    return 0.0
        except Exception:
            pass

        return base_to

    def handle_rejection_without_reworkable(
        self,
        state: RunState,
        rejecting_role: str,
        reason: str,
        affected_paths: list[str] | None = None,
        diagnostics: dict[str, Any] | None = None,
    ) -> AdvanceResult:
        """Route QA/GitOps rejection with empty reworkable to ARCHITECT_RECOVERY with structured diagnostic context."""
        state.repair_context = {
            "source_phase": state.phase.value,
            "rejecting_role": rejecting_role,
            "error": "UNIDENTIFIABLE_REWORKABLE_WO",
            "reason": reason,
            "affected_paths": list(affected_paths or []),
            "diagnostics": dict(diagnostics or {}),
            "timestamp": _now(),
        }
        wo_id = "SYSTEM_UNIDENTIFIABLE"
        state.recovery_wo_id = wo_id
        attempts = state.recovery_attempts.get(wo_id, 0) + 1
        state.recovery_attempts[wo_id] = attempts
        if attempts >= state.max_retries:
            state.error = f"MAX_RECOVERY_ATTEMPTS_EXHAUSTED: Unidentifiable rejection cap reached ({attempts}/{state.max_retries})"
            state.exit_code = EXIT_RETRIES_EXHAUSTED
            self._transition(state, Phase.WAITING_FOR_HUMAN)
            return AdvanceResult.WAITING_FOR_HUMAN
        self._transition(state, Phase.ARCHITECT_RECOVERY_DECISION)
        return AdvanceResult.TRANSITIONED

    def handle_invalid_turn_output(
        self,
        state: RunState,
        role: str,
        wo_id: str | None = None,
        raw_output: str | None = None,
        error_type: str = "EMPTY_OUTPUT",
    ) -> AdvanceResult:
        """Handle empty, malformed, or schema-invalid agent output as an explicit failure outcome."""
        state.global_turn_budget = max(0, state.global_turn_budget - 1)
        self._sync_budget_file(state)

        if state.global_turn_budget <= 0:
            state.budget_exhausted = True
            state.error = f"BUDGET_EXHAUSTED: Invalid output ({error_type}) exhausted global budget."
            state.exit_code = EXIT_BUDGET_EXHAUSTED
            self._transition(state, Phase.WAITING_FOR_HUMAN)
            return AdvanceResult.WAITING_FOR_HUMAN

        role_lower = str(role).lower()
        if role_lower in ("backend", "frontend", "worker") or state.phase == Phase.EXECUTING:
            wid = wo_id or (state.worker_wo_ids[0] if state.worker_wo_ids else "WO-001")
            retries = state.worker_retries.get(wid, 0) + 1
            state.worker_retries[wid] = retries
            worker_decision = evaluate_retry_budget(
                state,
                RetryContext(
                    budget=BudgetKey.WORKER_TASK,
                    scope=wid,
                    failure_class=FailureClass.TRANSIENT,
                    failure_code=f"WORKER_INVALID_OUTPUT:{error_type}",
                ),
            )
            if retries >= state.max_worker_retries or worker_decision.outcome is RetryOutcome.BUDGET_EXHAUSTED:
                self.escalate_wo_to_recovery(state, wid, reason=f"Worker returned {error_type}")
                self._transition(state, Phase.ARCHITECT_RECOVERY_DECISION)
            else:
                state.error = f"WORKER_INVALID_OUTPUT: {error_type} on {wid} (retry {retries}/{state.max_worker_retries})"
            return AdvanceResult.TRANSITIONED

        elif role_lower == "qa" or state.phase in (
            Phase.INTEGRATION_REVIEW, Phase.QA_REVIEW, Phase.FINAL_REVIEW
        ):
            wid = wo_id or (state.worker_wo_ids[0] if state.worker_wo_ids else "WO-001")
            reworks = state.qa_reworks.get(wid, 0) + 1
            state.qa_reworks[wid] = reworks
            qa_decision = evaluate_retry_budget(
                state,
                RetryContext(
                    budget=BudgetKey.QA_REWORK,
                    scope=wid,
                    failure_class=FailureClass.TRANSIENT,
                    failure_code=f"QA_INVALID_OUTPUT:{error_type}",
                ),
            )
            if reworks >= state.max_qa_reworks or qa_decision.outcome is RetryOutcome.BUDGET_EXHAUSTED:
                self.escalate_wo_to_recovery(state, wid, reason=f"QA returned {error_type}")
                self._transition(state, Phase.ARCHITECT_RECOVERY_DECISION)
            else:
                state.error = f"QA_INVALID_OUTPUT: {error_type} on {wid} (round {reworks}/{state.max_qa_reworks})"
            return AdvanceResult.TRANSITIONED

        elif role_lower == "gitops" or state.phase == Phase.GITOPS:
            state.gitops_retries += 1
            gitops_decision = evaluate_retry_budget(
                state,
                RetryContext(
                    budget=BudgetKey.GITOPS,
                    scope="RUN",
                    failure_class=FailureClass.TRANSIENT,
                    failure_code=f"GITOPS_INVALID_OUTPUT:{error_type}",
                ),
            )
            if state.gitops_retries >= state.max_gitops_retries or gitops_decision.outcome is RetryOutcome.BUDGET_EXHAUSTED:
                state.error = f"MAX_GITOPS_RETRIES_EXHAUSTED: GitOps returned {error_type}"
                state.exit_code = EXIT_RETRIES_EXHAUSTED
                self._transition(state, Phase.WAITING_FOR_HUMAN)
                return AdvanceResult.WAITING_FOR_HUMAN
            else:
                state.error = f"GITOPS_INVALID_OUTPUT: {error_type} (retry {state.gitops_retries}/{state.max_gitops_retries})"
            return AdvanceResult.TRANSITIONED

        elif role_lower in ("architecture", "architect", "lead_architect") or state.phase in (Phase.AUTHORING, Phase.ARCHITECT_REPAIR):
            err_blob = f"{error_type} {raw_output or ''}".lower()
            transient_attempts = int(state.repair_context.get("transient_error_attempts", 0))
            if "degraded function" in err_blob and transient_attempts < 5:
                state.repair_context["transient_error_attempts"] = transient_attempts + 1
                state.error = f"TRANSIENT_PROVIDER_ERROR: {error_type} in {state.phase.value}"
                return AdvanceResult.TRANSITIONED
            state.authoring_repair_attempts += 1
            authoring_decision = evaluate_retry_budget(
                state,
                RetryContext(
                    budget=BudgetKey.AUTHORING_REPAIR,
                    scope="RUN",
                    failure_class=FailureClass.TRANSIENT,
                    failure_code=f"ARCHITECTURE_INVALID_OUTPUT:{error_type}",
                ),
            )
            if state.authoring_repair_attempts >= state.max_authoring_repairs or authoring_decision.outcome is RetryOutcome.BUDGET_EXHAUSTED:
                state.error = f"MAX_AUTHORING_REPAIRS_EXHAUSTED: Architecture returned {error_type}"
                state.exit_code = EXIT_RETRIES_EXHAUSTED
                self._transition(state, Phase.WAITING_FOR_HUMAN)
                return AdvanceResult.WAITING_FOR_HUMAN
            else:
                state.error = f"ARCHITECTURE_INVALID_OUTPUT: {error_type} in {state.phase.value}"
            return AdvanceResult.TRANSITIONED

        elif state.phase == Phase.PLANNING:
            state.planning_retries += 1
            planning_decision = evaluate_retry_budget(
                state,
                RetryContext(
                    budget=BudgetKey.PLANNING_REPAIR,
                    scope="RUN",
                    failure_class=FailureClass.TRANSIENT,
                    failure_code=f"PLANNING_INVALID_OUTPUT:{error_type}",
                ),
            )
            if state.planning_retries >= state.max_planning_retries or planning_decision.outcome is RetryOutcome.BUDGET_EXHAUSTED:
                state.error = f"MAX_PLANNING_RETRIES_EXHAUSTED: Planning returned {error_type}"
                state.exit_code = EXIT_RETRIES_EXHAUSTED
                self._transition(state, Phase.WAITING_FOR_HUMAN)
                return AdvanceResult.WAITING_FOR_HUMAN
            else:
                state.error = f"PLANNING_INVALID_OUTPUT: {error_type} (retry {state.planning_retries}/{state.max_planning_retries})"
            return AdvanceResult.TRANSITIONED

        elif state.phase == Phase.ARCHITECT_RECOVERY_DECISION:
            wo_id = str(state.recovery_wo_id or "SYSTEM_UNIDENTIFIABLE")
            attempts = state.recovery_attempts.get(wo_id, 0) + 1
            state.recovery_attempts[wo_id] = attempts
            recovery_decision = evaluate_retry_budget(
                state,
                RetryContext(
                    budget=BudgetKey.ARCHITECT_RECOVERY,
                    scope=wo_id,
                    failure_class=FailureClass.RECOVERY_REQUIRED,
                    failure_code=f"RECOVERY_INVALID_OUTPUT:{error_type}",
                ),
            )
            if attempts >= state.max_retries or recovery_decision.outcome is RetryOutcome.BUDGET_EXHAUSTED:
                state.error = f"MAX_RECOVERY_ATTEMPTS_EXHAUSTED: Recovery decision for {wo_id} returned {error_type}"
                state.exit_code = EXIT_RETRIES_EXHAUSTED
                self._transition(state, Phase.WAITING_FOR_HUMAN)
                return AdvanceResult.WAITING_FOR_HUMAN
            else:
                state.error = f"RECOVERY_INVALID_OUTPUT: {error_type} in {wo_id} (attempt {attempts}/{state.max_retries})"
            return AdvanceResult.TRANSITIONED

        else:
            state.error = f"INVALID_OUTPUT: {error_type} in phase {state.phase.value}"
            state.exit_code = EXIT_RETRIES_EXHAUSTED
            self._transition(state, Phase.WAITING_FOR_HUMAN)
            return AdvanceResult.WAITING_FOR_HUMAN

    def _handle_turn_timeout(self, state: RunState) -> AdvanceResult:
        """Supervisor monotonic deadline expired: terminate process tree, consume counter, and transition."""
        if self.reaper is not None:
            try:
                self.reaper.reap_all()
            except Exception:
                pass

        timeout_phase = state.phase
        timeout_val = self.get_timeout_for_phase(timeout_phase)
        state.turn_deadline = None
        state.turn_started_at = None

        if hasattr(self, "manager") and self.manager is not None:
            try:
                if hasattr(self.manager, "force_clear_active_operation"):
                    self.manager.force_clear_active_operation(
                        state.session_id,
                        status="BLOCKED",
                        reason=f"BLOCKED_TIMEOUT: Turn timed out after {timeout_val:.1f}s",
                    )
                else:
                    sess = getattr(self.manager, "_sessions", {}).get(state.session_id)
                    if sess:
                        active_op = sess.get("active_operation")
                        if active_op:
                            try:
                                self.manager.cancel_operation(active_op)
                            except Exception:
                                pass
                            if hasattr(self.manager, "_active"):
                                self.manager._active.pop(active_op, None)
                            sess["active_operation"] = None
            except Exception:
                pass

        # Note: self._wrap_manager_for_budget already decrements global_turn_budget upon turn dispatch.
        # No duplicate decrement here to avoid double-charging (Item 4).

        if timeout_phase == Phase.EXECUTING:
            wo_id = state.executing_wo_id or (state.worker_wo_ids[0] if state.worker_wo_ids else "WO-001")
            retries = state.worker_retries.get(wo_id, 0) + 1
            state.worker_retries[wo_id] = retries
            timeout_worker_decision = evaluate_retry_budget(
                state,
                RetryContext(
                    budget=BudgetKey.WORKER_TASK,
                    scope=wo_id,
                    failure_class=FailureClass.TRANSIENT,
                    failure_code="WORKER_TIMEOUT",
                ),
            )
            if retries >= state.max_worker_retries or timeout_worker_decision.outcome is RetryOutcome.BUDGET_EXHAUSTED:
                self.escalate_wo_to_recovery(
                    state,
                    wo_id,
                    reason=f"BLOCKED_TIMEOUT: Worker turn timed out after {timeout_val:.1f}s",
                    failure_code="WORKER_TIMEOUT",
                )
                self._transition(state, Phase.ARCHITECT_RECOVERY_DECISION)
            else:
                state.error = f"WORKER_TIMEOUT: Turn timed out after {timeout_val:.1f}s (retry {retries}/{state.max_worker_retries})"
            return AdvanceResult.TRANSITIONED

        elif timeout_phase in (Phase.INTEGRATION_REVIEW, Phase.QA_REVIEW):
            wo_id = state.integration_wo_id or (state.worker_wo_ids[0] if state.worker_wo_ids else "WO-001")
            reworks = state.qa_reworks.get(wo_id, 0) + 1
            state.qa_reworks[wo_id] = reworks
            timeout_qa_decision = evaluate_retry_budget(
                state,
                RetryContext(
                    budget=BudgetKey.QA_REWORK,
                    scope=wo_id,
                    failure_class=FailureClass.TRANSIENT,
                    failure_code="QA_TIMEOUT",
                ),
            )
            if reworks >= state.max_qa_reworks or timeout_qa_decision.outcome is RetryOutcome.BUDGET_EXHAUSTED:
                self.escalate_wo_to_recovery(
                    state,
                    wo_id,
                    reason=f"BLOCKED_TIMEOUT: QA review timed out after {timeout_val:.1f}s",
                    failure_code="QA_TIMEOUT",
                )
                self._transition(state, Phase.ARCHITECT_RECOVERY_DECISION)
            else:
                state.error = f"QA_TIMEOUT: Review timed out after {timeout_val:.1f}s (round {reworks}/{state.max_qa_reworks})"
            return AdvanceResult.TRANSITIONED

        elif timeout_phase == Phase.FINAL_REVIEW:
            timeout_fr_decision = evaluate_retry_budget(
                state,
                RetryContext(
                    budget=BudgetKey.FINAL_REVIEW,
                    scope="RUN",
                    failure_class=FailureClass.TRANSIENT,
                    failure_code="FINAL_REVIEW_TIMEOUT",
                ),
            )
            if state.final_review_rounds >= state.max_final_review_rounds or timeout_fr_decision.outcome is RetryOutcome.BUDGET_EXHAUSTED:
                prior = str(state.error or "").strip()
                suffix = f" ({prior})" if prior and "FINAL_REVIEW_BUDGET_EXHAUSTED" not in prior else ""
                state.error = (
                    f"FINAL_REVIEW_BUDGET_EXHAUSTED: Final review turn timed out after {timeout_val:.1f}s "
                    f"({state.final_review_rounds}/{state.max_final_review_rounds} rounds used){suffix}"
                )
                state.exit_code = EXIT_RETRIES_EXHAUSTED
                self._transition(state, Phase.WAITING_FOR_HUMAN)
                return AdvanceResult.WAITING_FOR_HUMAN
            state.final_review_rounds += 1
            state.error = f"FINAL_REVIEW_TIMEOUT: Final review turn timed out after {timeout_val:.1f}s (round {state.final_review_rounds}/{state.max_final_review_rounds})"
            return AdvanceResult.TRANSITIONED

        elif timeout_phase == Phase.GITOPS:
            timeout_gitops_decision = evaluate_retry_budget(
                state,
                RetryContext(
                    budget=BudgetKey.GITOPS,
                    scope="RUN",
                    failure_class=FailureClass.TRANSIENT,
                    failure_code="GITOPS_TIMEOUT",
                ),
            )
            if state.gitops_retries >= state.max_gitops_retries or timeout_gitops_decision.outcome is RetryOutcome.BUDGET_EXHAUSTED:
                state.error = f"MAX_GITOPS_RETRIES_EXHAUSTED: GitOps release timed out after {timeout_val:.1f}s"
                state.exit_code = EXIT_RETRIES_EXHAUSTED
                self._transition(state, Phase.WAITING_FOR_HUMAN)
                return AdvanceResult.WAITING_FOR_HUMAN
            state.gitops_retries += 1
            state.error = f"GITOPS_TIMEOUT: Release timed out after {timeout_val:.1f}s (retry {state.gitops_retries}/{state.max_gitops_retries})"
            return AdvanceResult.TRANSITIONED

        elif timeout_phase == Phase.PLANNING:
            state.planning_retries += 1
            timeout_planning_decision = evaluate_retry_budget(
                state,
                RetryContext(
                    budget=BudgetKey.PLANNING_REPAIR,
                    scope="RUN",
                    failure_class=FailureClass.TRANSIENT,
                    failure_code="PLANNING_TIMEOUT",
                ),
            )
            if state.planning_retries >= state.max_planning_retries or timeout_planning_decision.outcome is RetryOutcome.BUDGET_EXHAUSTED:
                state.error = f"MAX_PLANNING_RETRIES_EXHAUSTED: Planning turn timed out after {timeout_val:.1f}s"
                state.exit_code = EXIT_RETRIES_EXHAUSTED
                self._transition(state, Phase.WAITING_FOR_HUMAN)
                return AdvanceResult.WAITING_FOR_HUMAN
            else:
                state.error = f"PLANNING_TIMEOUT: Planning timed out after {timeout_val:.1f}s (retry {state.planning_retries}/{state.max_planning_retries})"
            return AdvanceResult.TRANSITIONED

        elif timeout_phase in (Phase.AUTHORING, Phase.ARCHITECT_REPAIR):
            state.authoring_repair_attempts += 1
            timeout_authoring_decision = evaluate_retry_budget(
                state,
                RetryContext(
                    budget=BudgetKey.AUTHORING_REPAIR,
                    scope="RUN",
                    failure_class=FailureClass.TRANSIENT,
                    failure_code="ARCHITECTURE_TIMEOUT",
                ),
            )
            if state.authoring_repair_attempts >= state.max_authoring_repairs or timeout_authoring_decision.outcome is RetryOutcome.BUDGET_EXHAUSTED:
                state.error = f"MAX_AUTHORING_REPAIRS_EXHAUSTED: Authoring state {timeout_phase.value} timed out after {timeout_val:.1f}s"
                state.exit_code = EXIT_RETRIES_EXHAUSTED
                self._transition(state, Phase.WAITING_FOR_HUMAN)
                return AdvanceResult.WAITING_FOR_HUMAN
            else:
                state.error = f"ARCHITECTURE_TIMEOUT: {timeout_phase.value} timed out after {timeout_val:.1f}s"
            return AdvanceResult.TRANSITIONED

        elif timeout_phase == Phase.ARCHITECT_RECOVERY_DECISION:
            wo_id = str(state.recovery_wo_id or "SYSTEM_UNIDENTIFIABLE")
            attempts = state.recovery_attempts.get(wo_id, 0) + 1
            state.recovery_attempts[wo_id] = attempts
            timeout_recovery_decision = evaluate_retry_budget(
                state,
                RetryContext(
                    budget=BudgetKey.ARCHITECT_RECOVERY,
                    scope=wo_id,
                    failure_class=FailureClass.RECOVERY_REQUIRED,
                    failure_code="RECOVERY_TIMEOUT",
                ),
            )
            if attempts >= state.max_retries or timeout_recovery_decision.outcome is RetryOutcome.BUDGET_EXHAUSTED:
                # Before halting in WAITING_FOR_HUMAN, let Decision Specialist (Laya) formulate a safe fallback
                try:
                    from validators.routing.laya_adapter import LayaDecisionAdapter
                    laya = LayaDecisionAdapter()
                    evidence = state.worker_blockers.get(wo_id, {})
                    f_code = evidence.get("failure_code") or "RECOVERY_TIMEOUT"
                    final_decision = laya.decide_recovery_action(
                        wo_id=wo_id,
                        error_message=f"Recovery decision timed out after {timeout_val:.1f}s",
                        failure_code=f_code,
                        evidence=evidence,
                    )
                    advance, apply_error = self._apply_recovery_decision(state, Path(state.workspace), wo_id, final_decision)
                    if apply_error is None:
                        logger.info("Decision Specialist (Laya) rescued recovery timeout for %s: %s", wo_id, final_decision.get("action"))
                        return advance if advance is not None else AdvanceResult.WAITING_FOR_OPERATION
                except Exception as exc:
                    logger.warning("Laya timeout recovery rescue failed: %s", exc)

                state.error = f"MAX_RECOVERY_ATTEMPTS_EXHAUSTED: Recovery decision for {wo_id} timed out after {timeout_val:.1f}s"
                state.exit_code = EXIT_RETRIES_EXHAUSTED
                self._transition(state, Phase.WAITING_FOR_HUMAN)
                return AdvanceResult.WAITING_FOR_HUMAN
            else:
                state.error = f"RECOVERY_TIMEOUT: Recovery timed out after {timeout_val:.1f}s (attempt {attempts}/{state.max_retries})"
            return AdvanceResult.TRANSITIONED

        elif timeout_phase == Phase.AUTHORING_READINESS_GATE:
            state.error = f"GATE_TIMEOUT: Authoring readiness gate timed out after {timeout_val:.1f}s"
            self._transition(state, Phase.ARCHITECT_REPAIR)
            return AdvanceResult.TRANSITIONED

        elif timeout_phase == Phase.DISPATCHING:
            state.error = f"DISPATCH_TIMEOUT: Dispatching timed out after {timeout_val:.1f}s"
            self._transition(state, Phase.BLOCKED)
            return AdvanceResult.BLOCKED

        else:
            state.error = f"STATE_TIMEOUT: Phase {timeout_phase.value} timed out after {timeout_val:.1f}s"
            state.exit_code = EXIT_RETRIES_EXHAUSTED
            self._transition(state, Phase.WAITING_FOR_HUMAN)
            return AdvanceResult.WAITING_FOR_HUMAN

    def _handle_ci_timeout(self, state: RunState, reason: str | None = None) -> AdvanceResult:
        """Headless CI run abort on timeout: write crash bundle and rescue ref, terminate FAILED (137)."""
        err_msg = reason or f"HEADLESS_CI_TIMEOUT: Timeout exceeded {self.ci_wait_timeout}s."
        state.exit_code = EXIT_HEADLESS_TIMEOUT  # 137
        state.error = err_msg
        self._transition(state, Phase.FAILED)
        return AdvanceResult.FAILED

    def _resolve_state_for_turn(self, *args: Any, **kwargs: Any) -> RunState | None:
        """Resolve the RunState governing this turn without leaking state across sessions or new goals."""
        if kwargs.get("is_goal") and not kwargs.get("run_id"):
            return None
        call_run_id = str(kwargs.get("run_id") or "").strip()
        call_session_id = str(kwargs.get("session_id") or (args[0] if args else "") or "").strip()

        active_runs = getattr(self.manager, "_active_runs", None)
        if isinstance(active_runs, dict) and active_runs:
            if call_run_id and call_run_id in active_runs:
                cand = active_runs[call_run_id]
                if not call_session_id or getattr(cand, "session_id", None) == call_session_id:
                    return cand
            if call_session_id:
                for cand in reversed(list(active_runs.values())):
                    if (
                        getattr(cand, "session_id", None) == call_session_id
                        and getattr(cand, "phase", None) not in (Phase.COMPLETE, Phase.FAILED)
                    ):
                        return cand

        cur = self._current_state
        if cur is None:
            return None
        if call_run_id and getattr(cur, "run_id", None) != call_run_id:
            return None
        if call_session_id and getattr(cur, "session_id", None) != call_session_id:
            return None
        if (
            getattr(cur, "phase", None) in (Phase.COMPLETE, Phase.FAILED)
            and not call_run_id
            and not kwargs.get("work_order_id")
        ):
            return None
        return cur

    def _wrap_manager_for_budget(self) -> None:
        """Intercept manager.start_turn to enforce global turn budget decrement."""
        original_start_turn = getattr(self.manager, "start_turn", None)
        if original_start_turn is None:
            return

        def hooked_start_turn(*args: Any, **kwargs: Any) -> Any:
            state = self._resolve_state_for_turn(*args, **kwargs)
            role_low = str(kwargs.get("role") or "").lower()
            is_verification = False
            stage = "implementation"
            if state is not None:
                if role_low in ("qa", "gitops") or state.phase in (
                    Phase.QA_REVIEW,
                    Phase.INTEGRATION_REVIEW,
                    Phase.FINAL_REVIEW,
                    Phase.GITOPS,
                ):
                    is_verification = True
                    stage = "verification_reserve"
                elif state.phase in (
                    Phase.INIT,
                    Phase.PLANNING,
                    Phase.AUTHORING,
                    Phase.AWAITING_APPROVAL,
                    Phase.AUTHORING_READINESS_GATE,
                    Phase.ARCHITECT_REPAIR,
                ):
                    stage = "planning"

                pending_token: str | None = None
                if "idempotency_key" not in kwargs or not kwargs.get("idempotency_key"):
                    prompt_arg = kwargs.get("prompt") if "prompt" in kwargs else (args[1] if len(args) > 1 else "")
                    wo_key = str(kwargs.get("work_order_id") or "-")
                    attempt_hint = (
                        int(state.attempt_counts.get(wo_key, 0) or 0)
                        + int(state.retry_counts.get(wo_key, 0) or 0)
                        + int(state.qa_review_attempts.get(wo_key, 0) or 0)
                        + len(getattr(state, "transitions", []) or [])
                    )
                    p_digest = hashlib.sha256(str(prompt_arg or "").encode("utf-8")).hexdigest()[:10]
                    gen_idem = f"{state.run_id}:{state.phase.value}:{wo_key}:{role_low}:{attempt_hint}:{p_digest}"
                    try:
                        sig = inspect.signature(original_start_turn)
                        accepts_kw = any(
                            p.kind == inspect.Parameter.VAR_KEYWORD or p_name == "idempotency_key"
                            for p_name, p in sig.parameters.items()
                        )
                    except (TypeError, ValueError):
                        accepts_kw = False
                    if accepts_kw:
                        kwargs["idempotency_key"] = gen_idem
                active_idem_key = kwargs.get("idempotency_key")
                with _budget_lock_for(state):
                    is_known_replay = False
                    if isinstance(active_idem_key, str) and active_idem_key.strip() and hasattr(self.manager, "get_session"):
                        try:
                            sess_rec = self.manager.get_session(state.session_id) or {}
                            for jrec in reversed(sess_rec.get("journal", []) or []):
                                jmeta = jrec.get("metadata") if isinstance(jrec, dict) and isinstance(jrec.get("metadata"), dict) else {}
                                if jmeta.get("idempotency_key") == active_idem_key and str(jrec.get("status") or "").upper() not in ("CANCELLED", "CANCELED"):
                                    is_known_replay = True
                                    break
                        except Exception:
                            is_known_replay = False
                    if not is_known_replay:
                        candidate_token = f"pending:{uuid.uuid4().hex}"
                        try:
                            reserve_operation_turn(
                                state,
                                candidate_token,
                                role=role_low,
                                stage=stage,
                                idempotent_replay=False,
                            )
                            pending_token = candidate_token
                        except BudgetExhaustedError as exc:
                            state.budget_exhausted = state.global_turn_budget <= 0
                            state.error = str(exc)
                            state.exit_code = EXIT_BUDGET_EXHAUSTED
                            self._transition(state, Phase.WAITING_FOR_HUMAN)
                            self._sync_budget_file(state)
                            if hasattr(self, "manager") and hasattr(self.manager, "events"):
                                self.manager.events.publish(
                                    "run.phase",
                                    state.session_id,
                                    run_id=state.run_id,
                                    phase=state.phase.value,
                                    goal=state.product_goal,
                                    error=state.error,
                                )
                            if state.workspace:
                                try:
                                    self.save_run_state(state, Path(state.workspace))
                                except Exception:
                                    pass
                            raise

                try:
                    result = original_start_turn(*args, **kwargs)
                except Exception:
                    if pending_token:
                        with _budget_lock_for(state):
                            release_operation_turn(state, pending_token)
                            if isinstance(getattr(state, "reserved_operations", None), dict):
                                state.reserved_operations.pop(pending_token, None)
                            self._sync_budget_file(state)
                    raise

                with _budget_lock_for(state):
                    op_id = result.get("operation_id") if isinstance(result, dict) else None
                    replay = bool(isinstance(result, dict) and result.get("_idempotent_replay"))
                    if pending_token:
                        if replay:
                            release_operation_turn(state, pending_token)
                            if isinstance(getattr(state, "reserved_operations", None), dict):
                                state.reserved_operations.pop(pending_token, None)
                        elif op_id:
                            bind_operation_reservation(state, pending_token, str(op_id))
                    elif op_id and not replay:
                        reserve_operation_turn(
                            state,
                            op_id,
                            role=role_low,
                            stage=stage,
                            idempotent_replay=False,
                        )
                    if op_id and hasattr(self.manager, "update_operation_handoff"):
                        reservation = (getattr(state, "reserved_operations", None) or {}).get(str(op_id))
                        if reservation is not None:
                            try:
                                self.manager.update_operation_handoff(
                                    str(op_id),
                                    budget_reservation=dict(reservation),
                                )
                            except Exception:
                                pass
                    self._sync_budget_file(state)
                if getattr(state, "workspace", None):
                    self.sync_tree_state(state)
                return result

            return original_start_turn(*args, **kwargs)

        self.manager.start_turn = hooked_start_turn

    def _sync_budget_file(self, state: RunState) -> None:
        """Persist remaining and initial turn budget to external checkpoint and shadow file."""
        with _budget_lock_for(state):
            if hasattr(self, "state_manager") and self.state_manager is not None:
                try:
                    self.state_manager.create_checkpoint(state, workspace=state.workspace)
                except Exception:
                    pass
            try:
                from validators.kernel.io import durable_write_text

                ws = Path(state.workspace)
                b_file = ws / ".sync" / "runtime" / "supervisor" / "budget.json"
                b_data = {
                    "_comment": "SHADOW READ-ONLY COPY -- NOT AN INPUT TO SUPERVISOR ADVANCE LOOP",
                    "remaining_turn_budget": state.global_turn_budget,
                    "initial_turn_budget": state.initial_turn_budget,
                    "budget_cap": getattr(state, "budget_cap", 0),
                    "protected_verification_reserve": getattr(state, "protected_verification_reserve", 0),
                    "stage_allocations": dict(getattr(state, "stage_allocations", {}) or {}),
                    "stage_remaining": dict(getattr(state, "stage_remaining", {}) or {}),
                    "budget_estimate": dict(getattr(state, "budget_estimate", {}) or {}),
                    "budget_exhausted": bool(state.budget_exhausted),
                    "updated_at": _now(),
                }
                durable_write_text(b_file, json.dumps(b_data, indent=2))
            except Exception:
                logger.exception("Failed to persist budget projection for run_id=%s workspace=%s", state.run_id, state.workspace)

    # ── Lifecycle entry point ─────────────────────────────────────────

    def start_run(
        self,
        run_id: str,
        product_goal: str,
        workspace: str | Path,
        session_id: str,
        bootstrap_mode: bool = False,
    ) -> RunState:
        """Create a new lifecycle run and transition to PLANNING."""
        now = _now()
        from validators.kernel.settings import load_settings
        try:
            profile_val = load_settings(Path(workspace)).execution_profile
        except Exception:
            profile_val = "medium"
        try:
            archive_blocked_work_orders(Path(workspace))
        except Exception:
            pass
        # Resolve any work-order mutation that was interrupted before its audit
        # record landed. Starting a run must not silently build on an unknown
        # revision: unresolved records stay pending and block consequential work.
        try:
            from validators.kernel.work_order_ops import mark_dependents_stale, reconcile_operations

            def _repair(record: dict[str, Any]) -> bool:
                result = mark_dependents_stale(
                    Path(workspace),
                    upstream_id=str(record.get("work_order") or ""),
                    upstream_revision=int(record.get("target_revision") or 0),
                    reason=str(record.get("reason") or "recovered amendment"),
                    fields=[str(f) for f in record.get("changed_fields") or []],
                    actor="runtime-recovery",
                )
                return not result["failed"]

            reconcile_operations(Path(workspace), apply_stale=_repair)
        except Exception:
            pass
        env_budget = os.environ.get("STACKMIND_TURN_BUDGET")
        try:
            initial_budget = int(env_budget) if env_budget else (18 + 5 * 1)
        except ValueError:
            initial_budget = 18 + 5 * 1
        cap_env = os.environ.get("STACKMIND_RUN_BUDGET_CAP")
        try:
            cap_val = int(cap_env) if cap_env else max(initial_budget, 500)
        except ValueError:
            cap_val = max(initial_budget, 500)
        state = RunState(
            run_id=run_id,
            product_goal=product_goal,
            workspace=str(workspace),
            session_id=session_id,
            phase=Phase.INIT,
            bootstrap_mode=bootstrap_mode,
            execution_profile=profile_val,
            global_turn_budget=initial_budget,
            initial_turn_budget=initial_budget,
            budget_cap=max(initial_budget, cap_val),
            stage_allocations={
                "planning": min(initial_budget, 4),
                "implementation": max(0, initial_budget - 8),
                "verification_reserve": min(4, initial_budget),
                "transport": 0,
            },
            stage_remaining={
                "planning": min(initial_budget, 4),
                "implementation": max(0, initial_budget - 8),
                "verification_reserve": min(4, initial_budget),
                "transport": 0,
            },
            created_at=now,
            updated_at=now,
        )
        if hasattr(self, "state_manager") and self.state_manager is not None:
            self.state_manager.register_state(run_id, state)
        state.run_started_at = time.monotonic()
        self._current_state = state
        self._sync_budget_file(state)
        self._transition(state, Phase.PLANNING)
        return state

    # ── Core advance loop ─────────────────────────────────────────────

    def advance(self, state: RunState) -> AdvanceResult:
        """Evaluate the current phase and advance to the next valid state.

        This is the core deterministic dispatch function.  It reads disk and
        session state, determines the next action, and either dispatches it
        or returns a wait/terminal result.

        Each call makes AT MOST one state transition to keep the loop
        predictable and auditable.
        """
        self._current_state = state
        now_mono = time.monotonic()

        # 0. Attempt-ledger reconciliation: close STARTED records whose
        # operations reached terminal state (or were lost) after restart.
        # Idempotent per record; creates no usage and no new attempts.
        try:
            from .attempts import reconcile_attempts_after_restart
            reconcile_attempts_after_restart(state, self._get_operation)
        except Exception:
            pass

        # 1. Monotonic human wait timeout for headless runs
        if self.headless and state.phase == Phase.WAITING_FOR_HUMAN:
            entered_at = state.waiting_for_human_entered_at or state.run_started_at or now_mono
            if (now_mono - entered_at) > self.ci_wait_timeout:
                return self._handle_ci_timeout(
                    state,
                    reason=f"HEADLESS_CI_TIMEOUT: Human wait timeout exceeded {self.ci_wait_timeout}s.",
                )

        # 2. Monotonic total run wall-clock timeout check
        effective_ci_run_timeout = self.ci_run_timeout
        if not getattr(self, "_ci_run_timeout_explicit", False):
            # Derive from the actual budget x largest turn timeout, not a hard-coded 40
            budget = getattr(state, "initial_turn_budget", None) or getattr(state, "global_turn_budget", None) or 50
            turn_timeouts = [
                v for k, v in self.timeouts.items()
                if k not in ("ci_wait_timeout", "ci_run_timeout", "gate") and isinstance(v, (int, float))
            ]
            largest_turn_timeout = max(turn_timeouts) if turn_timeouts else 600.0
            effective_ci_run_timeout = float(budget * largest_turn_timeout)

        if self.headless and state.run_started_at is not None and (now_mono - state.run_started_at) > effective_ci_run_timeout:
            return self._handle_ci_timeout(
                state,
                reason=f"HEADLESS_RUN_TIMEOUT: Total run wall-clock time exceeded {effective_ci_run_timeout}s.",
            )

        # 2. Monotonic turn deadline check
        if state.turn_deadline is not None and now_mono > state.turn_deadline:
            return self._handle_turn_timeout(state)

        if hasattr(self, "state_manager") and self.state_manager is not None:
            if not self.state_manager.is_run_attested(state.run_id) and state.phase not in (
                Phase.COMPLETE, Phase.FAILED, Phase.BLOCKED, Phase.WAITING_FOR_HUMAN
            ):
                if not state.transitions and state.run_id not in getattr(self.state_manager, "_in_memory_states", {}):
                    self.state_manager.register_state(state.run_id, state)
                else:
                    state.error = (
                        "DAEMON_RESTART_FAIL_CLOSED: In-memory session key lost on daemon restart. "
                        "Human re-attestation required."
                    )
                    state.exit_code = EXIT_INTEGRITY_VIOLATION
                    self._transition(state, Phase.WAITING_FOR_HUMAN)
                    return AdvanceResult.WAITING_FOR_HUMAN

        if state.global_turn_budget <= 0 and state.phase not in (Phase.COMPLETE, Phase.FAILED, Phase.WAITING_FOR_HUMAN):
            state.budget_exhausted = True
            state.error = "BUDGET_EXHAUSTED: Global turn budget (B) reached 0."
            state.exit_code = EXIT_BUDGET_EXHAUSTED
            self._transition(state, Phase.WAITING_FOR_HUMAN)
            return AdvanceResult.WAITING_FOR_HUMAN

        terminal_or_waiting = (
            Phase.COMPLETE,
            Phase.FAILED,
            Phase.BLOCKED,
            Phase.WAITING_FOR_HUMAN,
            Phase.AWAITING_APPROVAL,
        )
        if state.turn_deadline is None and state.phase not in terminal_or_waiting:
            timeout = self.get_timeout_for_phase(state.phase)
            if timeout > 0:
                state.turn_deadline = now_mono + timeout
                state.turn_started_at = now_mono

        handler = {
            Phase.INIT: self._advance_init,
            Phase.PLANNING: self._advance_planning,
            Phase.AWAITING_APPROVAL: self._advance_awaiting_approval,
            Phase.AUTHORING: self._advance_authoring,
            Phase.AUTHORING_READINESS_GATE: self._advance_authoring_readiness_gate,
            Phase.ARCHITECT_REPAIR: self._advance_architect_repair,
            Phase.DISPATCHING: self._advance_dispatching,
            Phase.EXECUTING: self._advance_executing,
            Phase.ARCHITECT_RECOVERY_DECISION: self._advance_recovery_decision,
            Phase.QA_REVIEW: self._advance_integration_review,
            Phase.INTEGRATION_REVIEW: self._advance_integration_review,
            Phase.FINAL_REVIEW: self._advance_final_review,
            Phase.PRODUCT_READY: self._advance_product_ready,
            Phase.GITOPS: self._advance_gitops,
            Phase.WAITING_FOR_HUMAN: lambda _s: AdvanceResult.WAITING_FOR_HUMAN,
            Phase.COMPLETE: self._advance_complete,
            Phase.FAILED: lambda _s: AdvanceResult.FAILED,
            Phase.BLOCKED: lambda _s: AdvanceResult.BLOCKED,
        }.get(state.phase)
        if handler is None:
            return AdvanceResult.FAILED
        # An Architect may reopen a completed work order mid-run; run state must
        # not keep treating it as completed (or its old result as authoritative).
        self.reconcile_reopened_work_orders(state)
        old_phase = state.phase
        old_budget = state.global_turn_budget

        def _finish(result_val: AdvanceResult) -> AdvanceResult:
            state.last_outcome = classify_supervisor_outcome(state, result_val).value
            return result_val

        try:
            res = handler(state)
            state.contention_count = 0

            # Generalized C_stall: Check non-terminal, non-waiting phases for stalled progress
            terminal_or_waiting = (
                Phase.COMPLETE,
                Phase.FAILED,
                Phase.BLOCKED,
                Phase.WAITING_FOR_HUMAN,
                Phase.AWAITING_APPROVAL,
            )
            if state.phase not in terminal_or_waiting:
                phase_changed = (state.phase != old_phase)
                turn_dispatched = (state.global_turn_budget < old_budget)
                active_op = self._has_active_operations(state)

                if turn_dispatched or active_op:
                    state.stall_ticks = 0
                    state.zero_turn_phase_count = 0
                elif phase_changed:
                    # Track zero-turn phase transitions to detect cyclic oscillations
                    count = state.zero_turn_phase_count + 1
                    state.zero_turn_phase_count = count
                    if count >= 12:
                        recent_edges = [
                            f"{t.get('from')}->{t.get('to')}"
                            for t in (state.transitions or [])[-8:]
                            if isinstance(t, dict)
                        ]
                        trace_str = ", ".join(recent_edges) if recent_edges else "none"
                        last_disp = getattr(state, "last_dispatch_decision", None) or {}
                        state.error = (
                            f"PHASE_OSCILLATION_LOOP: Supervisor transitioned phases "
                            f"{count} times without dispatching any agent turns "
                            f"or active operations (trace=[{trace_str}], "
                            f"last_dispatch={last_disp}). Halting at WAITING_FOR_HUMAN."
                        )
                        state.exit_code = EXIT_RETRIES_EXHAUSTED
                        state.zero_turn_phase_count = 0
                        self._transition(state, Phase.WAITING_FOR_HUMAN)
                        return _finish(AdvanceResult.WAITING_FOR_HUMAN)
                else:
                    state.stall_ticks += 1
                    state.zero_turn_phase_count = 0
                    if state.stall_ticks >= state.max_stall_ticks:
                        if (
                            state.phase == Phase.ARCHITECT_REPAIR
                            and not state.repair_context.get("stalled_phase_recheck")
                            and state.global_turn_budget > 0
                            and state.authoring_repair_attempts < state.max_authoring_repairs
                        ):
                            # A lost/finished repair operation must not strand the run.
                            # Revalidate the repaired artifacts once before asking for a
                            # human; this can clear a transient provider failure without
                            # spending another model turn when the files already pass.
                            state.repair_context["stalled_phase_recheck"] = True
                            state.architect_repair_operation_id = None
                            state.stall_ticks = 0
                            retry_result = handler(state)
                            if self._has_active_operations(state):
                                state.repair_context.pop("stalled_phase_recheck", None)
                            return _finish(retry_result)

                        # Attempt autonomous Architect recovery escalation if retry budget remains
                        recovery_attempts = state.recovery_attempts.get("IDLE_STALL", 0)
                        if (
                            state.phase in (
                                Phase.EXECUTING,
                                Phase.DISPATCHING,
                                Phase.INTEGRATION_REVIEW,
                                Phase.FINAL_REVIEW,
                            )
                            and recovery_attempts < state.max_retries
                            and state.global_turn_budget > 0
                        ):
                            stall_res = self._escalate_idle_stall_to_recovery(state)
                            if stall_res is not None:
                                return _finish(stall_res)

                        state.error = (
                            f"IDLE_STALL (C_stall): Phase {state.phase.value} stalled for "
                            f"{state.stall_ticks} consecutive ticks with no active operations "
                            "and no eligible transitions. Stalled awaiting human intervention."
                        )
                        state.exit_code = EXIT_RETRIES_EXHAUSTED
                        self._transition(state, Phase.WAITING_FOR_HUMAN)
                        return _finish(AdvanceResult.WAITING_FOR_HUMAN)
            else:
                state.stall_ticks = 0

            return _finish(res)
        except BudgetExhaustedError as exc:
            state.budget_exhausted = True
            state.stall_ticks = 0
            state.error = f"BUDGET_EXHAUSTED: {exc}"
            state.exit_code = EXIT_BUDGET_EXHAUSTED
            self._transition(state, Phase.WAITING_FOR_HUMAN)
            return _finish(AdvanceResult.WAITING_FOR_HUMAN)
        except OperationContentionError as exc:
            state.stall_ticks = 0
            threads_alive = False
            if hasattr(self.manager, "_turn_threads"):
                threads_alive = any(t.is_alive() for t in getattr(self.manager, "_turn_threads", {}).values())
            if threads_alive:
                state.contention_count = 0
                return AdvanceResult.WAITING_FOR_OPERATION

            state.contention_count += 1
            if state.contention_count >= self.max_contention_retries:
                state.error = (
                    f"Session operation contention timeout: session remained busy after "
                    f"{state.contention_count} consecutive attempts ({exc})"
                )
                self._transition(state, Phase.BLOCKED)
                return AdvanceResult.BLOCKED
            return AdvanceResult.WAITING_FOR_OPERATION
        except ValueError as exc:
            # Fallback for mock session managers or unmigrated call sites
            err_str = str(exc).lower()
            if "running root operation" in err_str or "active operation" in err_str:
                state.stall_ticks = 0
                threads_alive = False
                if hasattr(self.manager, "_turn_threads"):
                    threads_alive = any(t.is_alive() for t in getattr(self.manager, "_turn_threads", {}).values())
                if threads_alive:
                    state.contention_count = 0
                    return AdvanceResult.WAITING_FOR_OPERATION

                state.contention_count += 1
                if state.contention_count >= self.max_contention_retries:
                    state.error = (
                        f"Session operation contention timeout: session remained busy after "
                        f"{state.contention_count} consecutive attempts ({exc})"
                    )
                    self._transition(state, Phase.BLOCKED)
                    return AdvanceResult.BLOCKED
                return AdvanceResult.WAITING_FOR_OPERATION
            state.error = f"{type(exc).__name__}: {exc}"
            self._transition(state, Phase.FAILED)
            return AdvanceResult.FAILED
        except Exception as exc:
            state.error = f"{type(exc).__name__}: {exc}"
            self._transition(state, Phase.FAILED)
            return AdvanceResult.FAILED
        finally:
            if getattr(state, "workspace", None):
                self.sync_tree_state(state)

    def drive(
        self,
        state: RunState,
        max_steps: int = 100,
        poll_interval: float = 0.5,
        max_wait_seconds: float = 1800.0,
        on_transition: Any = None,
    ) -> AdvanceResult:
        """Continuously drive the lifecycle until a pause or terminal phase is reached.

        Halts when:
        - WAITING_FOR_HUMAN (e.g. plan proposed and awaiting operator approval)
        - COMPLETE (GitOps finished and lifecycle complete)
        - BLOCKED (work order or gate blocked)
        - FAILED (terminal error or retries exhausted)

        Waits and polls when WAITING_FOR_OPERATION.
        """
        step = 0
        start_time = time.monotonic()
        while step < max_steps:
            step += 1
            old_phase = state.phase
            result = self.advance(state)
            if on_transition and state.phase != old_phase:
                on_transition(state, old_phase, state.phase)

            if result in (
                AdvanceResult.WAITING_FOR_HUMAN,
                AdvanceResult.COMPLETE,
                AdvanceResult.BLOCKED,
                AdvanceResult.FAILED,
            ):
                return result

            if result == AdvanceResult.WAITING_FOR_OPERATION:
                if time.monotonic() - start_time > max_wait_seconds:
                    state.error = f"Timed out waiting for operations after {max_wait_seconds}s"
                    self._transition(state, Phase.BLOCKED)
                    return AdvanceResult.BLOCKED
                time.sleep(poll_interval)
                continue

            # TRANSITIONED: continue immediately to the next advance step
            continue

        state.error = f"Exceeded max advance steps ({max_steps})"
        return AdvanceResult.BLOCKED

    def _live_manager_operations(self, state: RunState) -> list[dict[str, Any]] | None:
        """Return active non-batch operations tracked by the session manager."""
        manager = getattr(self, "manager", None)
        if manager is None or not hasattr(manager, "list_operations"):
            return getattr(state, "_live_operations_snapshot", None)
        try:
            ops = manager.list_operations(state.session_id)
        except Exception as exc:
            setattr(state, "_live_operations_lookup_error", str(exc) or type(exc).__name__)
            logger.warning(
                "Failed to list live operations for session %s (run %s): %s; preserving last snapshot",
                state.session_id,
                getattr(state, "run_id", "?"),
                exc,
            )
            return getattr(state, "_live_operations_snapshot", None)
        if not isinstance(ops, list):
            setattr(state, "_live_operations_lookup_error", f"invalid_response:{type(ops).__name__}")
            logger.warning(
                "Invalid live operation listing (%s) for session %s (run %s); preserving last snapshot",
                type(ops).__name__,
                state.session_id,
                getattr(state, "run_id", "?"),
            )
            return getattr(state, "_live_operations_snapshot", None)
        ignored = set(getattr(state, "ignored_operation_ids", []) or [])
        batch_id = getattr(state, "batch_operation_id", None)
        live: list[dict[str, Any]] = []
        for op in ops:
            if not isinstance(op, dict):
                continue
            op_id = op.get("operation_id")
            if op_id and (op_id == batch_id or op_id in ignored):
                continue
            if str(op.get("status") or "").upper() in _OPERATION_TERMINAL:
                continue
            live.append(op)
        setattr(state, "_live_operations_snapshot", [dict(op) for op in live])
        setattr(state, "_live_operations_snapshot_at", time.monotonic())
        setattr(state, "_live_operations_lookup_error", None)
        return live

    def _resolve_slot_owner_op_id(self, state: RunState) -> str | None:
        """Return the operation_id currently owning the session execution slot, if any."""
        manager = getattr(self, "manager", None)
        if manager is not None and hasattr(manager, "get_slot_owner_operation"):
            try:
                owner = manager.get_slot_owner_operation(state.session_id)
                if isinstance(owner, dict) and owner.get("operation_id"):
                    return str(owner["operation_id"])
            except Exception:
                pass
        live = self._live_manager_operations(state) or []
        for op in live:
            if isinstance(op, dict) and op.get("operation_id"):
                return str(op["operation_id"])
        return None

    def _record_contention_deferral(
        self,
        state: RunState,
        *,
        subsystem: str,
        action: str,
        budget_key: BudgetKey | str,
        scope: str,
        work_order_id: str | None = None,
        fallback_operation_id: str | None = None,
        reason: str = "slot busy; waiting on active owner",
    ) -> None:
        """Record a contention deferral deduplicated by the active slot owner's operation_id."""
        from .attempts import record_deferral

        slot_owner_id = self._resolve_slot_owner_op_id(state) or fallback_operation_id
        record_deferral(
            state,
            subsystem=subsystem,
            action=action,
            deferral=FailureClass.CONTENTION,
            budget_key=budget_key,
            scope=scope,
            operation_id=slot_owner_id,
            work_order_id=work_order_id,
            reason=reason,
        )

    @staticmethod
    def _live_operation_freshness(state: Any) -> tuple[float | None, str | None]:
        """Return (snapshot_age_seconds, lookup_error) for bounded TREE freshness checks."""
        snapshot_at = getattr(state, "_live_operations_snapshot_at", None)
        snapshot_age = (
            max(0.0, time.monotonic() - float(snapshot_at))
            if isinstance(snapshot_at, (int, float))
            else None
        )
        lookup_error = getattr(state, "_live_operations_lookup_error", None)
        return snapshot_age, (str(lookup_error) if lookup_error else None)

    def sync_tree_state(self, state: RunState) -> bool:
        """Project RunState plus live manager operations onto workspace TREE.yaml."""
        if not getattr(state, "workspace", None):
            return True
        from .release import sync_tree_from_run_state

        live_ops = self._live_manager_operations(state)
        snapshot_age, lookup_error = self._live_operation_freshness(state)
        return sync_tree_from_run_state(
            state.workspace,
            state,
            live_operations=live_ops,
            snapshot_age_seconds=snapshot_age,
            lookup_error=lookup_error,
        )

    def _transition(
        self,
        state: RunState,
        new_phase: Phase,
        authorized_override: bool = False,
        auth_context: Any = None,
    ) -> None:
        """Record a phase transition in the run state, governed by 008D/HF2 evaluator."""
        from ..state_store import StateIntegrityError
        from .control_plane import (
            BlockerSubsystem,
            BlockerType,
            WaitType,
            create_blocker,
            create_wait,
            evaluate_supervisor_state,
            record_lifecycle_event,
        )

        # Stage 1: Authoritative invariant evaluation BEFORE ANY SIDE EFFECTS (HF2-F)
        decision = evaluate_supervisor_state(
            state=state,
            requested_phase=new_phase,
            manager=getattr(self, "manager", None),
            ws=Path(state.workspace) if state.workspace else None,
            authorized_override=authorized_override,
            auth_context=auth_context,
        )

        # Stage 2: Reject — log and attempt recovery instead of hard crash
        if not decision.is_valid:
            record_lifecycle_event(
                state=state,
                event_type="STATE_TRANSITION_REJECTED",
                entity_id=state.run_id,
                actor="supervisor",
                previous_state=state.phase.value,
                new_state=new_phase.value,
                reason_code=decision.decision_reason,
                evidence_refs={"violations": decision.violations},
            )
            # Instead of crashing with StateIntegrityError, attempt to
            # enter ARCHITECT_REPAIR if the transition was to a terminal
            # or blocked phase. This lets the Architect clean up cascading
            # failures (e.g. duplicate work orders, conflicting scopes)
            # instead of killing the entire run.
            if new_phase in (Phase.BLOCKED, Phase.FAILED):
                import logging
                logging.getLogger(__name__).warning(
                    "Supervisor transition rejected (%s -> %s): %s. "
                    "Entering recovery mode instead of crashing.",
                    state.phase.value, new_phase.value,
                    decision.decision_reason,
                )
                state.error = (
                    f"Transition rejected ({state.phase.value} -> {new_phase.value}): "
                    f"{decision.decision_reason}"
                )
                return  # Allow caller to handle gracefully
            raise StateIntegrityError(
                f"Supervisor transition rejected ({state.phase.value} -> {new_phase.value}): "
                f"{decision.decision_reason}"
            )

        # Stage 3: Transition is authorized and valid - commit lifecycle records
        if new_phase == Phase.BLOCKED:
            if not getattr(state, "blocker_registry", None):
                state.blocker_registry = {}
            if not state.blocker_registry and (state.error or state.blocked_wo_ids):
                wo_id = state.blocked_wo_ids[0] if state.blocked_wo_ids else None
                create_blocker(
                    state=state,
                    blocker_type=BlockerType.WORKER_FAILURE,
                    owner_subsystem=BlockerSubsystem.EXECUTION,
                    work_order_id=wo_id,
                    failure_code="SUPERVISOR_BLOCKED",
                    resolution_condition=state.error or "Blocker requires resolution",
                )
        elif new_phase in (Phase.AWAITING_APPROVAL, Phase.WAITING_FOR_HUMAN):
            if not getattr(state, "wait_registry", None):
                state.wait_registry = {}
            w_type = WaitType.HUMAN_APPROVAL
            create_wait(
                state=state,
                wait_type=w_type,
                owner_subsystem=BlockerSubsystem.APPROVAL,
                subject_entity=state.run_id,
                resolution_predicate="Human approval or operator resume required",
            )

        # Record accepted transition in lifecycle audit events
        record_lifecycle_event(
            state=state,
            event_type="STATE_TRANSITION_COMMITTED",
            entity_id=state.run_id,
            actor="supervisor",
            previous_state=state.phase.value,
            new_state=new_phase.value,
            reason_code=decision.decision_reason,
            evidence_refs={"fingerprint": decision.state_fingerprint},
        )

        state.turn_deadline = None
        state.turn_started_at = None
        now = _now()
        if new_phase == Phase.WAITING_FOR_HUMAN and state.phase != Phase.WAITING_FOR_HUMAN:
            state.interrupted_phase = state.phase.value
            state.waiting_for_human_entered_at = time.monotonic()
            halt_reason = state.error or decision.decision_reason or "Human intervention required"
            self._notify_waiting_for_human(state, halt_reason)
        elif new_phase != Phase.WAITING_FOR_HUMAN:
            state.waiting_for_human_entered_at = None
        if new_phase not in (Phase.FAILED, Phase.BLOCKED, Phase.WAITING_FOR_HUMAN):
            state.exit_code = 0
        if new_phase in (Phase.INIT, Phase.DISPATCHING, Phase.EXECUTING, Phase.PLANNING):
            state.error = None
        state.transitions.append({
            "from": state.phase.value,
            "to": new_phase.value,
            "at": now,
        })
        state.phase = new_phase
        if new_phase == Phase.FAILED:
            if not state.exit_code:
                state.exit_code = 1
            self._capture_terminal_crash_bundle(state)
        state.updated_at = now

        # When the run terminates, mark all in-flight work orders on disk
        # so that rebind and other policy guards don't see stale ACTIVE WOs.
        if new_phase in (Phase.FAILED, Phase.BLOCKED):
            self._finalize_in_flight_work_orders(state, new_phase.value)

        if getattr(state, "workspace", None):
            self.sync_tree_state(state)
        if new_phase == Phase.WAITING_FOR_HUMAN:
            if state.global_turn_budget <= 0:
                state.budget_exhausted = True
            self._sync_budget_file(state)

    def _notify_waiting_for_human(self, state: RunState, reason: str) -> None:
        """Active multi-channel notification and state reconciliation when supervisor halts."""
        ws = Path(state.workspace).resolve() if getattr(state, "workspace", None) else None

        # 1. Reconcile and prune completed work orders from state
        completed_set = set(getattr(state, "completed_wo_ids", []) or [])
        if ws:
            comp_dir = ws / ".sync" / "work-orders" / "COMPLETED"
            if comp_dir.is_dir():
                for f in comp_dir.glob("*.yaml"):
                    completed_set.add(f.stem)
        if completed_set:
            if hasattr(state, "worker_wo_ids") and state.worker_wo_ids:
                state.worker_wo_ids = [w for w in state.worker_wo_ids if w not in completed_set]
            if hasattr(state, "blocked_wo_ids") and state.blocked_wo_ids:
                state.blocked_wo_ids = [w for w in state.blocked_wo_ids if w not in completed_set]

        # 2. Write ALERT.md into .sync/inbox/human and .sync/inbox/CEO
        if ws:
            now_iso = _now()
            interrupted = getattr(state, "interrupted_phase", None) or state.phase.value
            active_wos = getattr(state, "worker_wo_ids", [])
            blocked_wos = getattr(state, "blocked_wo_ids", [])
            alert_content = (
                "# ⚠️ SUPERVISOR HALTED: WAITING FOR HUMAN\n\n"
                f"- **Run ID**: `{state.run_id}`\n"
                f"- **Interrupted Phase**: `{interrupted}`\n"
                f"- **Halted At**: `{now_iso}`\n"
                f"- **Reason**: {reason}\n\n"
                "## Working Set Status\n"
                f"- **Active/Worker Work Orders**: `{active_wos}`\n"
                f"- **Blocked Work Orders**: `{blocked_wos}`\n"
                f"- **Completed Work Orders**: {len(completed_set)} completed\n\n"
                "## Resume Instructions\n"
                "To unblock and resume execution:\n"
                "1. Address the blocker or review the state above.\n"
                "2. Run from workspace root:\n"
                "   ```bash\n"
                "   stackmind resume\n"
                "   ```\n"
                "   Or in the interactive TUI prompt, enter:\n"
                "   ```text\n"
                "   :resume\n"
                "   ```\n"
            )
            for inbox_name in ("human", "CEO"):
                inbox_dir = ws / ".sync" / "inbox" / inbox_name
                try:
                    inbox_dir.mkdir(parents=True, exist_ok=True)
                    (inbox_dir / "ALERT.md").write_text(alert_content, encoding="utf-8")
                except Exception:
                    pass

        # 3. Passive human contact: ring terminal bell / beep only when human
        # approval, scope/registry decision, ambiguous recovery, or budget
        # extension is genuinely required (never on duplicate/passive polls).
        sig = (state.phase.value, str(reason or "").strip()[:160])
        needs_human_chime = any(
            kw in str(reason or "").lower()
            for kw in (
                "budget",
                "approval",
                "awaiting_approval",
                "ambiguous",
                "conflict",
                "fail_closed",
                "re-attest",
                "exhausted",
                "human",
            )
        )
        already_chime = getattr(state, "_last_human_alert_sig", None) == sig
        state._last_human_alert_sig = sig
        ring = "\a" if (needs_human_chime and not already_chime) else ""
        banner = (
            f"\n"
            f"╔══════════════════════════════════════════════════════════════════╗\n"
            f"║ 🚨 [STACKMIND ALERT] Supervisor WAITING FOR HUMAN               ║\n"
            f"║ Run ID: {state.run_id:<48} ║\n"
            f"║ Interrupted: {getattr(state, 'interrupted_phase', 'UNKNOWN'):<43} ║\n"
            f"║ Reason: {reason[:48]:<48} ║\n"
            f"║ To resume: 'stackmind resume' or ':resume'                       ║\n"
            f"╚══════════════════════════════════════════════════════════════════╝\n"
        )
        try:
            sys.stderr.write(ring + banner)
            sys.stderr.flush()
        except Exception:
            pass

        # 4. OS-level non-blocking beep on Windows only for real human decisions
        if sys.platform == "win32" and needs_human_chime and not already_chime:
            def _safe_beep() -> None:
                try:
                    import winsound
                    winsound.Beep(1000, 400)
                except Exception:
                    pass

            try:
                threading.Thread(target=_safe_beep, daemon=True).start()
            except Exception:
                pass

    # ── Persistence ───────────────────────────────────────────────────

    class _SaveRunStateDescriptor:
        """Bind save_run_state to instance (live manager ops) or class cleanly."""

        def __get__(self, instance: Any, owner: Any) -> Any:
            def _save(
                state: RunState,
                ws: Path,
                state_manager: SupervisorStateManager | None = None,
            ) -> Path:
                if state_manager is not None:
                    state_manager.register_state(state.run_id, state)
                    state_manager.create_checkpoint(state, workspace=ws)

                state_dir = ws / ".sync" / "runtime" / "supervisor"
                state_dir.mkdir(parents=True, exist_ok=True)
                path = state_dir / f"{state.run_id}.yaml"
                header = (
                    "# =====================================================================\n"
                    "# SHADOW TELEMETRY COPY ONLY -- NOT AN INPUT TO SUPERVISOR ADVANCE LOOP\n"
                    "# Authoritative state is maintained in supervisor memory with HMAC chain.\n"
                    "# Any edits made here by agents or child processes will be ignored.\n"
                    "# =====================================================================\n"
                )
                path.write_text(
                    header + yaml.safe_dump(state.to_dict(), sort_keys=False),
                    encoding="utf-8",
                )
                if instance is not None:
                    instance.sync_tree_state(state)
                else:
                    from .release import sync_tree_from_run_state

                    snapshot_age, lookup_error = LifecycleSupervisor._live_operation_freshness(state)
                    sync_tree_from_run_state(
                        ws,
                        state,
                        live_operations=getattr(state, "_live_operations_snapshot", None),
                        snapshot_age_seconds=snapshot_age,
                        lookup_error=lookup_error,
                    )
                return path

            return _save

    save_run_state = _SaveRunStateDescriptor()

    @classmethod
    def load_run_state(
        cls,
        run_id: str,
        ws: Path | None = None,
        state_manager: SupervisorStateManager | None = None,
    ) -> RunState | None:
        """Load authoritative run state from supervisor memory.

        Per Amendment A: Workspace copies are never inputs. Authoritative state lives strictly
        in supervisor memory or signed external checkpoints.
        """
        sm = state_manager or getattr(cls, "state_manager", None)
        if sm is not None:
            s = sm.get_state(run_id)
            if s is not None:
                return s
        if ws is not None:
            state_file = Path(ws) / ".sync" / "runtime" / "supervisor" / f"{run_id}.yaml"
            if state_file.is_file():
                try:
                    data = yaml.safe_load(state_file.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        state = RunState.from_dict(data)
                        if sm is not None:
                            sm.register_state(run_id, state)
                        return state
                except Exception:
                    pass
        return None

    @staticmethod
    def list_runs(ws: Path) -> list[str]:
        """List all run IDs with persisted state."""
        state_dir = ws / ".sync" / "runtime" / "supervisor"
        if not state_dir.is_dir():
            return []
        return sorted(f.stem for f in state_dir.glob("*.yaml"))

    def get_exit_code(self, state: RunState, is_headless_abort: bool = False) -> int:
        """Map current run state to standard StackMind exit code table."""
        if is_headless_abort:
            return EXIT_HEADLESS_TIMEOUT  # 137
        if state.exit_code == EXIT_INTEGRITY_VIOLATION or any(
            kw in str(state.error).lower() for kw in ("daemon_restart", "replay", "integrity", "tamper")
        ):
            return EXIT_INTEGRITY_VIOLATION  # 5
        if state.phase == Phase.COMPLETE:
            return EXIT_SUCCESS  # 0
        if state.phase == Phase.FAILED:
            return EXIT_FAILURE  # 1
        if state.phase in (Phase.WAITING_FOR_HUMAN, Phase.BLOCKED):
            if state.exit_code in (EXIT_BUDGET_EXHAUSTED, EXIT_RETRIES_EXHAUSTED, EXIT_PLAN_REJECTED, EXIT_INTEGRITY_VIOLATION):
                return state.exit_code
            if state.budget_exhausted or state.global_turn_budget <= 0:
                return EXIT_BUDGET_EXHAUSTED  # 2
            if state.gitops_retries >= state.max_gitops_retries:
                return EXIT_RETRIES_EXHAUSTED  # 3
            for w, r in state.qa_reworks.items():
                if r >= state.max_qa_reworks:
                    return EXIT_RETRIES_EXHAUSTED  # 3
            for w, r in state.worker_retries.items():
                if r >= state.max_worker_retries:
                    return EXIT_RETRIES_EXHAUSTED  # 3
            if state.phase == Phase.AWAITING_APPROVAL or "plan" in str(state.error).lower():
                return EXIT_PLAN_REJECTED  # 4
            return state.exit_code or EXIT_FAILURE
        if state.phase == Phase.AWAITING_APPROVAL:
            return EXIT_PLAN_REJECTED  # 4
        return state.exit_code
