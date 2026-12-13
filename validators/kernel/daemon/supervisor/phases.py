"""Linear phase handlers (INIT through PRODUCT_READY) of the delivery state machine.

Part of the :mod:`validators.kernel.daemon.supervisor` package.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

from validators.clock import now as _now

from .dependencies import DependencyStatus
from .attempts import (
    AttemptStatus,
    BudgetKey,
    FailureClass,
    RetryContext,
    RetryOutcome,
    evaluate_retry_budget,
    start_attempt,
)
from .models import (
    _OPERATION_TERMINAL,
    EXIT_BUDGET_EXHAUSTED,
    AdvanceResult,
    BudgetExhaustedError,
    OperationContentionError,
    Phase,
    RunState,
    _extract_op_error,
)
from .release import (
    archive_completed_work_orders,
)

logger = logging.getLogger("stackmind.supervisor")

class _PhasesMixin:
    """Linear phase handlers (INIT through PRODUCT_READY) of the delivery state machine."""

    # ── Phase handlers ────────────────────────────────────────────────

    def _advance_init(self, state: RunState) -> AdvanceResult:
        """INIT → PLANNING: synthesise bootstrap WO and dispatch Architecture."""
        self._transition(state, Phase.PLANNING)
        return self._advance_planning(state)

    def _find_plan_repair_op(self, state: RunState) -> dict[str, Any] | None:
        """Find the plan-repair continuation op spawned after a plan-gate failure.

        The user_turn handler in the manager responds to a failed plan-gate turn
        by dispatching an Architecture repair turn with
        ``metadata['plan_repair_attempt']`` (no work_order_id). Return the newest
        such op so _advance_planning can wait for it instead of stranding the
        run in FAILED while the honest re-authoring of PLAN.md is still in
        flight.
        """
        ignored = set(getattr(state, "ignored_operation_ids", []))
        planning_op = state.planning_operation_id
        try:
            ops = self.manager.list_operations(state.session_id)
        except Exception:
            return None
        repair: dict[str, Any] | None = None
        for op in ops:
            op_id = op.get("operation_id")
            if not op_id or op_id in ignored or op_id == planning_op:
                continue
            repair_meta = (op.get("metadata") or {}).get("plan_repair_attempt")
            if repair_meta is None:
                continue
            if str(op.get("status", "")).upper() not in _OPERATION_TERMINAL:
                # In-flight repair continuation: wait for it regardless of how
                # many earlier repair attempts already terminated.
                try:
                    state.plan_repair_attempt = int(repair_meta)
                except Exception:
                    state.plan_repair_attempt = 1
                return op
            repair = op
        if repair is not None:
            try:
                state.plan_repair_attempt = int((repair.get("metadata") or {}).get("plan_repair_attempt", 1))
            except Exception:
                state.plan_repair_attempt = 1
        return repair

    def _advance_planning(self, state: RunState) -> AdvanceResult:
        """PLANNING: dispatch Architecture planning turn if not already running."""
        # Wait for an already-dispatched planning turn to finish before jumping
        # to readiness checks on partially authored work orders.
        if state.planning_operation_id and not (
            hasattr(state, "ignored_operation_ids")
            and state.planning_operation_id in state.ignored_operation_ids
        ):
            op_in_flight = self._get_operation(state.planning_operation_id)
            if op_in_flight is not None:
                in_flight_status = str(op_in_flight.get("status", "")).upper()
                if in_flight_status not in _OPERATION_TERMINAL:
                    return AdvanceResult.WAITING_FOR_OPERATION

        # Existing work orders still need the readiness and budget gates before dispatch.
        ws_path = Path(state.workspace)
        active_wos = [
            f.stem for f in (ws_path / ".sync" / "work-orders" / "ACTIVE").glob("*.yaml")
            if f.stem not in ("WO-000", getattr(state, "planning_wo_id", None)) and f.name != ".gitkeep"
        ] if (ws_path / ".sync" / "work-orders" / "ACTIVE").is_dir() else []
        if state.worker_wo_ids or active_wos:
            if not state.worker_wo_ids and active_wos:
                state.worker_wo_ids = sorted(active_wos)
            self._transition(state, Phase.AUTHORING_READINESS_GATE)
            return AdvanceResult.TRANSITIONED

        if not state.planning_operation_id:
            # S8 Crash recovery check: if operation was already started before a crash,
            # discover it from session operations rather than re-dispatching a duplicate turn.
            try:
                for op in reversed(self.manager.list_operations(state.session_id)):
                    op_id = op.get("operation_id")
                    if op_id and op_id in getattr(state, "ignored_operation_ids", []):
                        continue
                    if op.get("work_order_id") == state.planning_wo_id and str(op.get("status", "")).upper() not in _OPERATION_TERMINAL:
                        state.planning_operation_id = op_id
                        break
            except Exception:
                pass

        if state.planning_operation_id:
            if hasattr(state, "ignored_operation_ids") and state.planning_operation_id in state.ignored_operation_ids:
                state.planning_operation_id = None
                return self._advance_planning(state)
            op = self._get_operation(state.planning_operation_id)
            if op is None:
                # Operation record lost — re-dispatch
                state.planning_operation_id = None
                return self._advance_planning(state)
            status = str(op.get("status", "")).upper()
            planning_op_id = state.planning_operation_id
            if status not in _OPERATION_TERMINAL:
                return AdvanceResult.WAITING_FOR_OPERATION
            if status in ("FAILED", "BLOCKED", "CANCELLED"):
                # A failed plan-gate attempt is not necessarily fatal: the
                # user_turn handler responds by dispatching an Architecture
                # repair turn (is_authoring with
                # metadata['plan_repair_attempt']). The supervisor must wait for
                # that continuation instead of stranding the run in FAILED
                # while the honest re-authoring of PLAN.md is still in flight.
                repair = self._find_plan_repair_op(state)
                if repair is not None:
                    repair_status = str(repair.get("status", "")).upper()
                    if repair_status not in _OPERATION_TERMINAL:
                        return AdvanceResult.WAITING_FOR_OPERATION
                    if repair_status == "COMPLETED":
                        # Re-enter the normal plan path. A repair can write a
                        # valid PLAN.md without producing a plan record; that
                        # path validates and proposes the artifact below.
                        state.ignored_operation_ids.append(planning_op_id)
                        state.planning_operation_id = repair.get("operation_id")
                        state.plan_repair_attempt = None
                        return self._advance_planning(state)
                    # Repair itself terminated non-successfully: fail the run
                    # with the original planning error evidence.
                    state.plan_repair_attempt = None
                err_detail = _extract_op_error(op) or op.get("error") or "unknown"
                result = op.get("result") or {}
                failure = result.get("failure") if isinstance(result, dict) else None
                failure_code = (
                    (failure.get("failure_code") if isinstance(failure, dict) else None)
                    or (result.get("failure_code") if isinstance(result, dict) else None)
                )
                if str(failure_code or "").upper() == "PROVIDER_STREAM_INTERRUPTED":
                    retry = evaluate_retry_budget(
                        state,
                        RetryContext(
                            budget=BudgetKey.PLANNING_REPAIR,
                            scope="RUN",
                            failure_class=FailureClass.TRANSIENT,
                            failure_code="PROVIDER_STREAM_INTERRUPTED",
                            operation_id=planning_op_id,
                            run_id=state.run_id,
                            metadata={"subsystem": "planning", "reason": "incomplete_provider_stream"},
                        ),
                        reserve=True,
                    )
                    if retry.outcome is RetryOutcome.ALLOW_ATTEMPT:
                        state.ignored_operation_ids.append(planning_op_id)
                        state.planning_operation_id = None
                        state.error = (
                            f"PROVIDER_STREAM_INTERRUPTED: retrying planning "
                            f"({retry.usage}/{retry.limit}); prior output was incomplete and discarded"
                        )
                        logger.warning(
                            "Retrying planning after incomplete provider stream",
                            extra={
                                "run_id": state.run_id,
                                "operation_id": planning_op_id,
                                "retry": retry.usage,
                                "retry_limit": retry.limit,
                            },
                        )
                        self._transition(state, Phase.BLOCKED)
                        return AdvanceResult.BLOCKED
                    state.error = (
                        f"MAX_PLANNING_RETRIES_EXHAUSTED: Provider stream remained incomplete "
                        f"({retry.usage}/{retry.limit}); {err_detail}"
                    )
                    state.exit_code = EXIT_RETRIES_EXHAUSTED
                    self._transition(state, Phase.WAITING_FOR_HUMAN)
                    return AdvanceResult.WAITING_FOR_HUMAN
                state.error = f"Planning turn failed ({status.lower()}): {err_detail}"
                self._transition(state, Phase.FAILED)
                return AdvanceResult.FAILED
            # Planning completed — check if a plan was proposed for this turn
            plans = self.manager.list_plans(state.session_id)
            matching_plan = None
            if state.planning_operation_id:
                for p in reversed(plans):
                    if p.get("metadata", {}).get("operation_id") == state.planning_operation_id:
                        matching_plan = p
                        break
            if matching_plan is None and plans:
                if str(plans[-1].get("state", "")).upper() == "AWAITING_APPROVAL":
                    matching_plan = plans[-1]

            if matching_plan:
                state.plan_id = matching_plan.get("plan_id")
                state.error = None
                from validators.harness.plan import resolve_playbook_file
                ws_path = Path(state.workspace)
                plan_file = resolve_playbook_file(ws_path, "PLAN.md")
                if not plan_file.is_file() or plan_file.stat().st_size == 0:
                    plan_content = matching_plan.get("content") or matching_plan.get("title") or getattr(state, "product_goal", None)
                    if plan_content:
                        from validators.kernel.control_store import ControlStore, is_control_store_v2_enabled
                        rendered_p = f"# {plan_content}\n\n"
                        if is_control_store_v2_enabled():
                            _cs = ControlStore.for_project(ws_path)
                            _cs.write_control_text("playbook/PLAN.md", rendered_p)
                            _cs.sync_operator_mirror()
                        else:
                            plan_file.parent.mkdir(parents=True, exist_ok=True)
                            plan_file.write_text(rendered_p, encoding="utf-8")

                if state.planning_wo_id and state.planning_wo_id not in state.completed_wo_ids:
                    state.completed_wo_ids.append(state.planning_wo_id)
                    archive_completed_work_orders(ws_path, [state.planning_wo_id])
                plan_state = str(matching_plan.get("state", "")).upper()
                if plan_state == "AWAITING_APPROVAL":
                    self._transition(state, Phase.AWAITING_APPROVAL)
                    return AdvanceResult.WAITING_FOR_HUMAN
                if plan_state == "APPROVED":
                    self._transition(state, Phase.AUTHORING)
                    return AdvanceResult.TRANSITIONED
            # Check if PLAN.md exists on disk
            from validators.harness.plan import resolve_playbook_file, validate_plan_structure, parse_plan
            plan_file = resolve_playbook_file(ws_path, "PLAN.md")
            is_plan_repair_turn = bool((op.get("metadata") or {}).get("plan_repair_attempt"))
            if plan_file.is_file() and plan_file.stat().st_size > 0:
                plan_text = plan_file.read_text(encoding="utf-8")
                valid, plan_errors = validate_plan_structure(plan_text)
                if valid:
                    p_obj = parse_plan(plan_text, project_path=ws_path)
                    plan_id = self.manager.get_next_plan_id(state.session_id)
                    self.manager.propose_plan(
                        session_id=state.session_id,
                        plan_id=plan_id,
                        title=p_obj.title or f"Plan for: {getattr(state, 'product_goal', '')[:60]}",
                        content=plan_text,
                    )
                    state.plan_id = plan_id
                    state.error = None
                    self._transition(state, Phase.AWAITING_APPROVAL)
                    return AdvanceResult.WAITING_FOR_HUMAN
            else:
                plan_errors = [f"Canonical plan file is missing or empty: {plan_file}"]

            if is_plan_repair_turn:
                state.error = "PLAN_REPAIR_INVALID: " + "; ".join(plan_errors)
                state.exit_code = 3
                self._transition(state, Phase.WAITING_FOR_HUMAN)
                return AdvanceResult.WAITING_FOR_HUMAN

            # No plan proposed but turn completed — consultative/conversational turn.
            # Architect judged that requirements / conversation are ongoing before building.
            state.planning_operation_id = None
            state.interrupted_phase = state.phase.value
            self._transition(state, Phase.WAITING_FOR_HUMAN)
            return AdvanceResult.WAITING_FOR_HUMAN

        # Dispatch planning turn
        op = self.manager.start_turn(
            state.session_id,
            state.product_goal,
            is_goal=True,
            role="architecture",
            agent_id="claude",
            work_order_id=state.planning_wo_id,
            run_id=state.run_id,
        )
        state.planning_operation_id = op.get("operation_id")
        state.planning_wo_id = op.get("work_order_id") or state.planning_wo_id or "WO-000"
        return AdvanceResult.WAITING_FOR_OPERATION

    def _advance_awaiting_approval(self, state: RunState) -> AdvanceResult:
        """AWAITING_APPROVAL: check if the plan has been approved or rejected."""
        if not state.plan_id:
            plans = self.manager.list_plans(state.session_id)
            for p in reversed(plans):
                if str(p.get("state", "")).upper() == "AWAITING_APPROVAL":
                    state.plan_id = p.get("plan_id")
                    break
        if not state.plan_id:
            state.error = "No plan_id recorded"
            self._transition(state, Phase.FAILED)
            return AdvanceResult.FAILED

        plan = self.manager.get_plan(state.session_id, state.plan_id)
        plan_state = str(plan.get("state", "")).upper()

        if plan_state == "APPROVED":
            self._transition(state, Phase.AUTHORING)
            return AdvanceResult.TRANSITIONED
        if plan_state == "REJECTED":
            # Re-dispatch planning with feedback
            feedback = plan.get("feedback") or plan.get("reason") or ""
            state.planning_operation_id = None  # reset to re-dispatch
            state.planning_wo_id = None  # reset so next planning turn allocates a fresh WO ID
            self._transition(state, Phase.PLANNING)
            # Update product goal with feedback for re-planning
            if feedback:
                state.product_goal = (
                    f"{state.product_goal}\n\n"
                    f"PREVIOUS PLAN REJECTED. Feedback: {feedback}\n"
                    f"Please revise the plan addressing this feedback."
                )
            return AdvanceResult.TRANSITIONED
        # Still awaiting
        return AdvanceResult.WAITING_FOR_HUMAN

    def _advance_authoring(self, state: RunState) -> AdvanceResult:
        """AUTHORING: wait for Architecture Turn 2 (WO/Contract authoring) to complete.

        Fail-closed semantics: a failed or blocked authoring operation, or an
        artifact set that never materialises, routes to ARCHITECT_REPAIR with
        structured evidence.  The supervisor never synthesizes replacement
        business work orders in response to an Architect authoring failure;
        deterministic synthesis is permitted only in explicit operator-approved
        bootstrap mode when the authoring turn merely produced no artifacts.
        """
        if state.authoring_operation_id:
            op = self._get_operation(state.authoring_operation_id)
            if op is None:
                state.authoring_operation_id = None
                return self._advance_authoring(state)
            status = str(op.get("status", "")).upper()
            if status not in _OPERATION_TERMINAL:
                return AdvanceResult.WAITING_FOR_OPERATION

            result = op.get("result", {}) or {}
            authoring_failed = (status in ("FAILED", "BLOCKED")) or (
                isinstance(result, dict)
                and str(result.get("status", "")).lower() in ("blocked", "failed")
            )

            if authoring_failed:
                # Fail closed: never synthesize child WOs after an Architect failure.
                state.authoring_operation_failed = True
                err_detail = (
                    result.get("error")
                    or result.get("reason")
                    or f"authoring operation ended in status {status}"
                )
                state.readiness_issues = [{
                    "code": "AUTHORING_OPERATION_FAILED",
                    "category": "schema",
                    "message": str(err_detail),
                    "work_order_id": None,
                    "artifact_path": None,
                }]
                return self._enter_architect_repair(
                    state,
                    reason=f"Authoring operation failed: {err_detail}",
                )

            # Authoring completed — discover authored artifacts from disk only.
            self._discover_worker_wos(state)
            if not state.worker_wo_ids:
                # Deterministic synthesis is permitted ONLY in explicit bootstrap
                # mode (operator-approved goal dispatch) and never after an
                # authoring failure.
                if state.bootstrap_mode and not state.authoring_operation_failed:
                    from ..authoring import synthesize_child_work_orders
                    synthesis_error: str | None = None
                    try:
                        plan = (
                            self.manager.get_plan(state.session_id, state.plan_id)
                            if state.plan_id else {}
                        )
                        synthesize_child_work_orders(
                            Path(state.workspace), plan, session_id=state.session_id
                        )
                    except Exception as exc:
                        synthesis_error = str(exc)
                    if synthesis_error is None:
                        self._discover_worker_wos(state)
                    else:
                        state.readiness_issues = [{
                            "code": "BOOTSTRAP_SYNTHESIS_FAILED",
                            "category": "coverage",
                            "message": f"Bootstrap synthesis failed: {synthesis_error}",
                            "work_order_id": None,
                            "artifact_path": None,
                        }]
                        return self._enter_architect_repair(
                            state,
                            reason=f"Bootstrap synthesis failed: {synthesis_error}",
                        )
                else:
                    state.readiness_issues = [{
                        "code": "NO_WORK_ORDERS_AUTHORED",
                        "category": "coverage",
                        "message": (
                            "Authoring turn completed without authoring any worker work orders"
                        ),
                        "work_order_id": None,
                        "artifact_path": None,
                    }]
                    return self._enter_architect_repair(
                        state,
                        reason=(
                            "Authoring turn completed without authoring any worker work orders; "
                            "dispatch the Architect to author them"
                        ),
                    )

            # Atomic publication: the artifact set must pass the readiness gate
            # before anything can be dispatched.
            self._transition(state, Phase.AUTHORING_READINESS_GATE)
            return AdvanceResult.TRANSITIONED

        # Check if already running or previously dispatched
        ops = self.manager.list_operations(state.session_id)
        for op in reversed(ops):
            op_id = op.get("operation_id")
            if op_id and op_id in getattr(state, "ignored_operation_ids", []):
                continue
            metadata = op.get("metadata", {})
            if (
                metadata.get("is_authoring")
                and not metadata.get("is_repair")
                and not metadata.get("is_recovery_decision")
                and str(op.get("status", "")).upper() not in _OPERATION_TERMINAL
            ):
                state.authoring_operation_id = op_id
                return self._advance_authoring(state)

        ws = Path(state.workspace)
        try:
            from ..authoring import get_next_work_order_int
            start_wo_idx = get_next_work_order_int(ws)
            example_wo = f"WO-{start_wo_idx:03d}"
        except Exception:
            start_wo_idx = 1
            example_wo = "WO-001"

        # Supervisor directly dispatches Turn 2 (Authoring child WOs and Contracts)
        authoring_prompt = (
            f"The architecture plan '{state.plan_id or 'PLAN-001'}' has been approved by the operator.\n\n"
            "Your task now as Senior Architect is to author the implementation Work Orders and Contracts for the tasks in PLAN.md:\n"
            "1. Review PLAN.md for the approved milestones and tasks.\n"
            f"2. For each task, call author_work_order_batch (preferred) or write_file to write a Work Order YAML file to .sync/work-orders/ACTIVE/<WO-ID>.yaml "
            f"(e.g. {example_wo}.yaml) conforming to schemas/work-order.schema.json.\n"
            f"3. For each Work Order, call write_file to write a corresponding Contract YAML file to .sync/contracts/<WO-ID>.yaml "
            f"(e.g. {example_wo}.yaml) conforming to schemas/contract.schema.json.\n"
            "4. Size each contract budget from the task's expected file set: declare an implementation_estimate "
            "(expected_files and max_files_touched) in the work order and set the contract budget "
            "max_files_touched to cover it.\n"
            "4b. Populate `acceptance_criteria` in each Work Order with machine-checkable statements "
            "(e.g. \"average([]) returns 0\", \"letter_grade(95) returns 'A'\") — QA verifies the "
            "delivery against them, so keep them objective and testable.\n"
            "5. Do NOT mandate or explicitly specify TDD companion test deliverables for Backend or Frontend work orders. "
            "Let Backend and Frontend focus on their assigned deliverables according to their work orders (they are permitted to author "
            "unit tests to self-verify if they choose). QA/verification Work Orders (assigned to gemma) MUST declare an executable code "
            "deliverable under tests/ — when QA's turn arrives, QA will examine existing deliverables and any developer unit tests, "
            "then author an independent end-to-end test suite for further code quality and verification. "
            "Tests must use standard Python and pytest (never require external browser automation like playwright or selenium unless explicitly scaffolded).\n"
            "6. When all work orders and contracts are written, return the final HarnessDecision JSON declaring status 'completed' "
            "and modified_files listing all authored files."
        )
        # Canonical authoring policy digest + approved milestone table: the
        # architect authors against the same policy the readiness gate
        # enforces, and knows the stable milestone ids to reference.
        try:
            from validators.harness.authoring_policy import authoring_prompt_digest
            from validators.harness.authoring_readiness import load_plan_milestones

            authoring_prompt += "\n\n" + authoring_prompt_digest()
            plan_milestones = load_plan_milestones(Path(state.workspace))
            if plan_milestones:
                active_ids = [f"WO-{start_wo_idx + i:03d}" for i in range(len(plan_milestones))]
                milestone_table_lines = []
                for idx, ref in enumerate(plan_milestones):
                    line = f"  - {ref['id']}: '{ref['title']}'"
                    if ref.get("agent"):
                        line += f" (agent: {ref['agent']})"
                    if idx < len(active_ids):
                        line += f" -> ALLOCATED WORK ORDER ID: {active_ids[idx]}"
                    milestone_table_lines.append(line)
                milestone_table = "\n".join(milestone_table_lines)
                authoring_prompt += (
                    "\n\nApproved plan milestones (set `milestone_id` on each work "
                    f"order to the matching id):\n{milestone_table}\n"
                    f"\nCRITICAL ANTI-COLLISION RULE: You MUST use the allocated Work Order IDs ({', '.join(active_ids)}). "
                    "Do NOT reuse earlier or completed Work Order IDs (e.g. WO-001)."
                )
        except Exception:
            pass
        plan = {}
        if state.plan_id:
            try:
                plan = self.manager.get_plan(state.session_id, state.plan_id)
            except Exception:
                pass
        turn_wo_id = plan.get("metadata", {}).get("work_order_id") or "WO-000"
        op = self.manager.start_turn(
            state.session_id,
            authoring_prompt,
            role="architecture",
            agent_id="claude",
            work_order_id=turn_wo_id,
            is_authoring=True,
        )
        state.authoring_operation_id = op.get("operation_id")
        return AdvanceResult.WAITING_FOR_OPERATION

    def _advance_authoring_readiness_gate(self, state: RunState) -> AdvanceResult:
        """AUTHORING_READINESS_GATE: validate the authored artifact set before dispatch.

        Only a fully ready revision is publishable; failures route to
        ARCHITECT_REPAIR with structured evidence persisted for audit.
        """
        ws = Path(state.workspace)
        try:
            from ..authoring import reconcile_active_work_orders_with_plan
            reconcile_active_work_orders_with_plan(ws)
        except Exception:
            pass
        self._discover_worker_wos(state)
        gate_result = self._run_readiness_gate(state, ws)
        if gate_result.ready:
            state.published_wo_ids = sorted(state.worker_wo_ids)
            state.readiness_issues = []
            state.error = None
            # Reconcile planning WO-000 to COMPLETED upon publishing worker orders
            from validators.harness.plan import resolve_playbook_file
            plan_file = resolve_playbook_file(ws, "PLAN.md")
            if not plan_file.is_file() or plan_file.stat().st_size == 0:
                if state.plan_id:
                    for p in reversed(self.manager.list_plans(state.session_id)):
                        if p.get("plan_id") == state.plan_id and p.get("content"):
                            plan_file.parent.mkdir(parents=True, exist_ok=True)
                            plan_file.write_text(str(p["content"]), encoding="utf-8")
                            break
                elif getattr(state, "product_goal", None) or getattr(state, "goal", None):
                    # In synthetic/test setups that jump straight to authoring, synthesize PLAN.md
                    goal_val = getattr(state, "product_goal", None) or getattr(state, "goal", None)
                    plan_file.parent.mkdir(parents=True, exist_ok=True)
                    plan_file.write_text(f"# Delivery Plan\n\nGoal: {goal_val}\n", encoding="utf-8")

            if plan_file.is_file() and plan_file.stat().st_size > 0:
                for p_id in (state.planning_wo_id, "WO-000"):
                    if p_id:
                        if p_id not in state.completed_wo_ids:
                            state.completed_wo_ids.insert(0, p_id)
                        self._mark_wo_status_on_disk(ws, p_id, "COMPLETED")
                archive_completed_work_orders(ws, [state.planning_wo_id or "WO-000", "WO-000"])
            else:
                from validators.harness.authoring_readiness import AuthoringReadinessResult, ReadinessIssue
                gate_result = AuthoringReadinessResult(
                    ready=False,
                    plan_id=state.plan_id or "",
                    issues=(ReadinessIssue(
                        code="MISSING_PLAN_DELIVERABLE",
                        category="coverage",
                        message=f"Planning deliverable PLAN.md is missing or empty at {plan_file}. Workers cannot be dispatched without approved PLAN.md on disk.",
                        artifact_path="PLAN.md",
                        work_order_id=state.planning_wo_id or "WO-000",
                    ),),
                )
                self._persist_readiness_report(state, ws, gate_result)
                state.readiness_issues = list(gate_result.issues)
                return gate_result
            # Deterministic work-graph budget estimation & pre-publish funding check
            from .attempts import allocate_work_graph_budget

            funded, budget_report = allocate_work_graph_budget(state, ws)
            if not funded:
                state.error = (
                    f"BUDGET_FUNDING_INSUFFICIENT: estimated work-graph requirement "
                    f"({budget_report['needed']} turns, including {budget_report['protected_verification_reserve']} "
                    f"verification reserve) exceeds run cap ({budget_report['cap']})"
                )
                state.exit_code = EXIT_BUDGET_EXHAUSTED
                self._sync_budget_file(state)
                self._transition(state, Phase.WAITING_FOR_HUMAN)
                return AdvanceResult.WAITING_FOR_HUMAN
            state.max_human_resumes = max(getattr(state, "max_human_resumes", 2), 100)
            state.max_daemon_restarts = max(getattr(state, "max_daemon_restarts", 3), 50)
            self._sync_budget_file(state)
            self._transition(state, Phase.DISPATCHING)
            return AdvanceResult.TRANSITIONED
        issue_summary = "; ".join(
            f"{issue.code}: {issue.message}" for issue in gate_result.issues[:5]
        )
        return self._enter_architect_repair(
            state,
            reason=f"Authoring readiness gate failed: {issue_summary}",
            issues=gate_result.issues,
            archive_failed_artifacts=True,
        )

    def _advance_dispatching(self, state: RunState) -> AdvanceResult:
        """DISPATCHING: dispatch eligible worker WOs, then transition to EXECUTING.

        Only work orders belonging to the latest publishable authoring revision
        are dispatchable (atomic publication); superseded WOs are never sent.
        """
        ws = Path(state.workspace)
        dispatched_any = False

        if not state.worker_wo_ids:
            self._discover_worker_wos(state)

        from validators.kernel.work_order_ops import reconcile_run_state_work_orders

        recon = reconcile_run_state_work_orders(ws, state)
        if recon["conflicts"]:
            state.error = "; ".join(recon["conflicts"])
            ownership_conflicts = list(recon.get("ownership_conflicts") or [])
            other_conflicts = [
                conflict for conflict in recon["conflicts"]
                if conflict not in ownership_conflicts
            ]
            if ownership_conflicts and not other_conflicts:
                issues = [
                    {
                        "code": "OVERLAPPING_FILE_OWNERSHIP",
                        "category": "scope",
                        "message": conflict,
                        "affected_artifacts": tuple(
                            f".sync/work-orders/ACTIVE/{wid}.yaml" for wid in state.worker_wo_ids
                        ),
                        "required_action": (
                            "Re-scope or cancel the redundant work order, or add an explicit dependency "
                            "if the writes are intentionally sequential. Do not dispatch overlapping owners."
                        ),
                    }
                    for conflict in ownership_conflicts
                ]
                return self._enter_architect_repair(
                    state,
                    reason=f"Pre-dispatch deliverable ownership conflict: {'; '.join(ownership_conflicts)}",
                    issues=issues,
                    source="dispatch_ownership",
                )
            state.exit_code = 3
            self._transition(state, Phase.WAITING_FOR_HUMAN)
            return AdvanceResult.WAITING_FOR_HUMAN
        reg = recon["registry"]

        if state.published_wo_ids:
            for wid in state.worker_wo_ids:
                if wid not in state.published_wo_ids:
                    state.published_wo_ids.append(wid)

        published = set(state.published_wo_ids)
        superseded = set(state.superseded_wo_ids)

        # 0. Refresh persisted dependency waits before deciding what is dispatchable:
        # a wait whose prerequisite has since completed must not keep its dependent
        # out of this dispatch pass, and a wait with no resolution path must be
        # converted into an explicit blocker here.
        self._reevaluate_dependency_waits(state, ws, published, superseded)

        # 1. Discover all eligible work orders whose dependencies are satisfied
        # Dependency evaluation is fail-closed: only SATISFIED is dispatchable,
        # INVALID is routed to authorized repair, WAITING is recorded and held.
        eligible_wos = []
        invalid_dependencies: list[tuple[str, Any]] = []
        contracts_enforced = bool(reg.contracts) or (ws / ".sync" / "contracts").is_dir()
        for wo_id in state.worker_wo_ids:
            if wo_id in superseded:
                continue
            if reg.is_terminal(wo_id) or wo_id in reg.duplicates:
                continue
            if reg.has_canonical_record(wo_id) and reg.status_of(wo_id) != "ACTIVE":
                continue
            if contracts_enforced and not reg.is_dispatchable(wo_id):
                continue
            if published and wo_id not in published:
                continue  # pending authoring revision — not publishable yet
            if wo_id == state.gitops_wo_id or self._role_for_agent(self._agent_for_wo(wo_id, ws)) == "gitops":
                if not state.gitops_wo_id:
                    state.gitops_wo_id = wo_id
                continue
            if wo_id in state.completed_wo_ids or wo_id in state.failed_wo_ids:
                continue
            dependency = self._dependency_result(state, wo_id, ws)
            if dependency.status is DependencyStatus.INVALID:
                invalid_dependencies.append((wo_id, dependency))
                continue
            if dependency.status is DependencyStatus.WAITING:
                self._record_dependency_wait(state, wo_id, dependency)
                continue
            state.dependency_waits.pop(wo_id, None)
            wave_wait = self._wave_barrier_reason(state, ws, wo_id)
            if wave_wait:
                continue
            b_reason = self._dispatch_block_reason(state, wo_id)
            if b_reason:
                if b_reason == "OPERATION_ACTIVE":
                    dispatched_any = True
                continue
            eligible_wos.append(wo_id)

        # Concurrency Cap (Item D.3): Limit parallel dispatches to max_concurrent_agents
        max_concurrent = getattr(self.manager, "max_concurrent_agents", 2)
        if len(eligible_wos) > max_concurrent:
            eligible_wos = eligible_wos[:max_concurrent]

        # 2. S6 Concurrency: When multiple sibling work orders are eligible in this pass,
        # open a parent batch operation so SessionManager.begin_operation does not force them sequential.
        if state.batch_operation_id:
            batch_op = self._get_operation(state.batch_operation_id)
            if batch_op is None or batch_op.get("status") in _OPERATION_TERMINAL:
                state.batch_operation_id = None
        parent_op_id = state.batch_operation_id
        if len(eligible_wos) > 1 and not parent_op_id and hasattr(self.manager, "begin_operation"):
            try:
                _, parent_op_id = self.manager.begin_operation(
                    state.session_id,
                    "parallel_dispatch",
                    {"work_orders": eligible_wos},
                    role="supervisor",
                )
                state.batch_operation_id = parent_op_id
            except Exception:
                parent_op_id = None

        # 3. Dispatch each eligible work order (sharing parent_op_id if batch)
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
        contention_waited = False
        transient_waited = False
        for wo_id in eligible_wos:
            agent = self._agent_for_wo(wo_id, ws)
            try:
                op = self.manager.start_turn(
                    state.session_id,
                    self._worker_dispatch_prompt(state, wo_id, ws),
                    role=self._role_for_agent(agent),
                    agent_id=agent,
                    work_order_id=wo_id,
                    parent_operation_id=parent_op_id,
                )
                dispatched_any = True
                # Ledger: the dispatch attempt completed at the moment the
                # worker turn started; bind it to the operation so restart
                # reconciliation maps attempt→operation (008C-F).
                op_id = op.get("operation_id") if isinstance(op, dict) else None
                start_attempt(
                    state,
                    subsystem="dispatch",
                    action="dispatch",
                    budget_key=BudgetKey.DISPATCH,
                    scope=wo_id,
                    work_order_id=wo_id,
                    operation_id=str(op_id) if op_id else None,
                    status=AttemptStatus.SUCCEEDED,
                    consume=False,
                )
                # A successful dispatch resolves any prior dispatch failure.
                state.dispatch_failures.pop(wo_id, None)
            except OperationContentionError:
                # Session is occupied by an existing operation: wait for it.
                # Contention is not a work-order failure and consumes no retry.
                if hasattr(self, "_record_contention_deferral"):
                    self._record_contention_deferral(
                        state,
                        subsystem="dispatch",
                        action="dispatch",
                        budget_key=BudgetKey.DISPATCH,
                        scope=wo_id,
                        work_order_id=wo_id,
                        reason="session slot busy; queued FIFO behind active owner",
                    )
                contention_waited = True
            except BudgetExhaustedError:
                raise
            except Exception as exc:
                # Classify the failure instead of treating every dispatch
                # exception as an equivalent permanent work-order blocker.
                _rec, info = self._record_dispatch_failure(
                    state, wo_id, exc, phase=Phase.DISPATCHING.value
                )
                terminal, reason = self._dispatch_failure_is_terminal(state, wo_id)
                if terminal or not info["retryable"]:
                    if wo_id not in state.blocked_wo_ids:
                        state.blocked_wo_ids.append(wo_id)
                    state.error = reason or f"Dispatch failed for {wo_id}: {exc}"
                else:
                    # Transient: remain eligible for a bounded redispatch.
                    state.error = (
                        f"Transient dispatch failure for {wo_id} "
                        f"({info['code']}): {exc}"
                    )
                    transient_waited = True

        if invalid_dependencies:
            wo_id, dependency = invalid_dependencies[0]
            outcome = self._handle_invalid_dependency(state, ws, wo_id, dependency)
            if outcome is not None:
                return outcome

        pending = self._pending_worker_wos(state, ws, published, superseded)

        # Valid wait conditions include active dependency waits with a live resolution path
        valid_dependency_wait = self._has_valid_dependency_wait(state)
        valid_wait = bool(
            contention_waited
            or transient_waited
            or state.batch_operation_id
            or state.dependency_escalation_op_id
            or state.recovery_decision_operation_id
            or state.architect_repair_operation_id
            or self._has_active_operations(state)
            or valid_dependency_wait
        )
        blocked_reasons: dict[str, str] = {}
        for p_wo in pending:
            b_why = self._dispatch_block_reason(state, p_wo)
            if b_why:
                blocked_reasons[p_wo] = b_why
        state.last_dispatch_decision = {
            "dispatched": [] if not dispatched_any else ["batch"],
            "pending": list(pending),
            "valid_wait": valid_wait,
            "blocked_reasons": blocked_reasons,
            "contention": contention_waited,
            "transient_wait": transient_waited,
        }
        if not pending:
            non_gitops_wos = [
                wid for wid in state.worker_wo_ids
                if wid not in superseded and (not published or wid in published) and wid != state.gitops_wo_id
            ]
            if non_gitops_wos and all(wid in state.completed_wo_ids for wid in non_gitops_wos):
                self._transition(state, Phase.INTEGRATION_REVIEW)
                return AdvanceResult.TRANSITIONED
            if dispatched_any or self._has_active_operations(state):
                self._transition(state, Phase.EXECUTING)
                return AdvanceResult.WAITING_FOR_OPERATION
            return AdvanceResult.WAITING_FOR_OPERATION
        if dispatched_any or (valid_wait and self._has_active_operations(state)):
            self._transition(state, Phase.EXECUTING)
            return AdvanceResult.WAITING_FOR_OPERATION
        if valid_wait:
            return AdvanceResult.WAITING_FOR_OPERATION
        # No worker was dispatched, no operation is awaiting, and work remains:
        # Escalate ONLY if a pending work order is recoverable (not already
        # blocked/non-retryable by terminal dispatch policy) and passes all
        # Architect recovery preconditions.
        for p_wo in pending:
            disp_info = (getattr(state, "dispatch_failures", None) or {}).get(p_wo) or {}
            is_terminal_dispatch_block = (
                p_wo in (getattr(state, "blocked_wo_ids", None) or [])
                or blocked_reasons.get(p_wo) == "WO_BLOCKED"
                or disp_info.get("retryable") is False
            )
            if is_terminal_dispatch_block and not (getattr(state, "worker_blockers", None) or {}).get(p_wo):
                continue
            if hasattr(self, "_can_enter_recovery"):
                can_recover, _ = self._can_enter_recovery(
                    state, ws, p_wo, reason=blocked_reasons.get(p_wo, ""), require_recorded_blocker=True
                )
            else:
                can_recover = state.recovery_attempts.get(p_wo, 0) < state.max_retries
            if can_recover:
                logger.info("Autonomous recovery escalation for stalled dispatch on work order %s", p_wo)
                self.escalate_wo_to_recovery(
                    state, p_wo, reason=blocked_reasons.get(p_wo) or f"Dispatch stalled for {p_wo}"
                )
                self._transition(state, Phase.ARCHITECT_RECOVERY_DECISION)
                return AdvanceResult.TRANSITIONED

        # Stop immediately instead of alternating between DISPATCHING and ARCHITECT_RECOVERY_DECISION.
        state.error = (
            "DISPATCH_NO_EXECUTABLE_WORK: no worker operation is active and no "
            f"valid wait condition exists for pending work orders {pending}"
            + (f" ({blocked_reasons})" if blocked_reasons else "")
        )
        self._transition(state, Phase.BLOCKED)
        return AdvanceResult.BLOCKED

    def _wave_barrier_reason(self, state: RunState, ws: Path, wo_id: str) -> str | None:
        """Hold dependent wave work orders while upstream wave orders are incomplete or in rework."""
        from validators.harness import review_gate

        wo_data = review_gate.load_wo(ws, wo_id) or {}
        deps = [str(d).strip() for d in (wo_data.get("dependencies") or ()) if str(d).strip()]
        if not deps:
            return None
        rework_targets = {
            str(t)
            for targets in (getattr(state, "qa_rework_targets", None) or {}).values()
            for t in (targets or ())
        }
        for dep in deps:
            if dep in rework_targets:
                return f"Wave barrier: dependency {dep} undergoing QA rework"
            if (ws / ".sync" / "work-orders" / "ACTIVE" / f"{dep}.yaml").is_file():
                return f"Wave barrier: dependency {dep} still active"
            if (ws / ".sync" / "work-orders" / "BLOCKED" / f"{dep}.yaml").is_file():
                return f"Wave barrier: dependency {dep} is blocked"
        return None

    def _pending_worker_wos(
        self, state: RunState, ws: Path, published: set[str], superseded: set[str],
    ) -> list[str]:
        """Work orders that still require execution (mirrors dispatch filters)."""
        pending: list[str] = []
        for wo_id in state.worker_wo_ids:
            if wo_id in superseded:
                continue
            if published and wo_id not in published:
                continue
            if wo_id == state.gitops_wo_id or self._role_for_agent(self._agent_for_wo(wo_id, ws)) == "gitops":
                continue
            if wo_id in state.completed_wo_ids or wo_id in state.failed_wo_ids:
                continue
            pending.append(wo_id)
        return pending

    def _advance_executing(self, state: RunState) -> AdvanceResult:
        """EXECUTING: monitor worker operations and QA flow."""
        ws = Path(state.workspace)
        all_done = True
        turns_dispatched = 0
        active_in_flight_ops = 0

        # Check turn threads on manager if available
        if hasattr(self.manager, "_turn_threads"):
            active_in_flight_ops += sum(1 for t in getattr(self.manager, "_turn_threads", {}).values() if t.is_alive())

        # S6 Concurrency: Reconcile batch operation if one is tracked.
        # If all its child operations have reached terminal state, finalize the container
        # operation so the session active operation is cleared before subsequent dispatches.
        if state.batch_operation_id:
            batch_op = self._get_operation(state.batch_operation_id)
            if batch_op is None or batch_op.get("status") in _OPERATION_TERMINAL:
                state.batch_operation_id = None
            else:
                children = batch_op.get("children", [])
                if children:
                    all_term = True
                    any_fail = False
                    for cid in children:
                        cop = self._get_operation(cid)
                        if cop is None or cop.get("status") not in _OPERATION_TERMINAL:
                            all_term = False
                            break
                        if cop.get("status") == "FAILED":
                            any_fail = True
                    if all_term:
                        self._close_batch_operation(state, "FAILED" if any_fail else "COMPLETED")

        if state.dependency_escalation_op_id:
            escalation = self._poll_dependency_escalation(state, ws)
            if escalation is not None:
                return escalation
            if state.dependency_escalation_op_id:
                active_in_flight_ops += 1

        if not state.worker_wo_ids:
            self._discover_worker_wos(state)

        # Ensure any uncompleted QA rework targets are tracked as worker WOs
        # and unarchived on disk if they were completed previously.
        for qa_id, targets in list(state.qa_rework_targets.items()):
            for target_id in targets:
                if target_id not in state.completed_wo_ids:
                    if target_id not in state.worker_wo_ids:
                        state.worker_wo_ids.append(target_id)
                    if state.published_wo_ids and target_id not in state.published_wo_ids:
                        state.published_wo_ids.append(target_id)
                    self._unarchive_work_order(ws, target_id)

        if state.published_wo_ids:
            for wid in state.worker_wo_ids:
                if wid not in state.published_wo_ids:
                    state.published_wo_ids.append(wid)

        published = set(state.published_wo_ids)
        superseded = set(state.superseded_wo_ids)

        # Reevaluate dependency waits: resolve satisfied, invalidate stale/obsolete
        wait_outcome = self._reevaluate_dependency_waits(state, ws, published, superseded)
        if wait_outcome is not None:
            return wait_outcome

        for wo_id in state.worker_wo_ids:
            if wo_id in superseded:
                continue
            if published and wo_id not in published:
                continue  # pending authoring revision — not publishable yet
            if wo_id == state.gitops_wo_id or self._role_for_agent(self._agent_for_wo(wo_id, ws)) == "gitops":
                if not state.gitops_wo_id:
                    state.gitops_wo_id = wo_id
                continue
            if wo_id in state.completed_wo_ids or wo_id in state.failed_wo_ids:
                continue

            # Check if this WO's operation has completed
            op = self._find_latest_wo_operation(state, wo_id)
            if op is None:
                # Not dispatched yet — check deps and dispatch
                # Dispatch eligibility is decided from authoritative blocker /
                # operation / recovery state.  Recovery *history* never
                # suppresses dispatch of a work order whose blockers resolved.
                if self._dispatch_block_reason(state, wo_id) is not None:
                    all_done = False
                    continue
                pending_rework = state.qa_rework_targets.get(wo_id)
                if pending_rework:
                    if all(t in state.completed_wo_ids for t in pending_rework):
                        # Developer rework landed — the QA work order may
                        # re-run against the fixed deliverables.
                        state.qa_rework_targets.pop(wo_id, None)
                    else:
                        # QA defect rework still in flight: re-running QA on
                        # the unfixed deliverables would just re-find the bug.
                        all_done = False
                        continue
                dependency = self._dependency_result(state, wo_id, ws)
                if dependency.status is DependencyStatus.INVALID:
                    all_done = False
                    outcome = self._handle_invalid_dependency(state, ws, wo_id, dependency)
                    if outcome is not None:
                        return outcome
                    continue
                if dependency.status is DependencyStatus.WAITING:
                    self._record_dependency_wait(state, wo_id, dependency)
                    all_done = False
                    continue
                state.dependency_waits.pop(wo_id, None)
                if self._wave_barrier_reason(state, ws, wo_id):
                    all_done = False
                    continue
                if dependency.status is DependencyStatus.SATISFIED:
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
                    if wo_id not in state.blocked_wo_ids:
                        max_c = getattr(self.manager, "max_concurrent_agents", 2)
                        if active_in_flight_ops > 0 and not state.batch_operation_id:
                            all_done = False
                            continue
                        if active_in_flight_ops >= max_c:
                            all_done = False
                            continue
                        if wo_id not in ("WO-001", "WO-000", getattr(state, "planning_wo_id", None)):
                            self._ensure_project_dependencies(ws, state)
                        agent = self._agent_for_wo(wo_id, ws)
                        try:
                            op = self.manager.start_turn(
                                state.session_id,
                                self._worker_dispatch_prompt(state, wo_id, ws),
                                role=self._role_for_agent(agent),
                                agent_id=agent,
                                work_order_id=wo_id,
                                parent_operation_id=state.batch_operation_id,
                            )
                            turns_dispatched += 1
                            # Ledger: bind the completed dispatch attempt to the
                            # operation for restart reconciliation (008C-F).
                            op_id = op.get("operation_id") if isinstance(op, dict) else None
                            start_attempt(
                                state,
                                subsystem="dispatch",
                                action="dispatch",
                                budget_key=BudgetKey.DISPATCH,
                                scope=wo_id,
                                work_order_id=wo_id,
                                operation_id=str(op_id) if op_id else None,
                                status=AttemptStatus.SUCCEEDED,
                                consume=False,
                            )
                            state.dispatch_failures.pop(wo_id, None)
                        except OperationContentionError:
                            if hasattr(self, "_record_contention_deferral"):
                                self._record_contention_deferral(
                                    state,
                                    subsystem="dispatch",
                                    action="dispatch",
                                    budget_key=BudgetKey.DISPATCH,
                                    scope=wo_id,
                                    work_order_id=wo_id,
                                    reason="session slot busy during executing; queued FIFO",
                                )
                            all_done = False
                            continue
                        except Exception as exc:
                            _rec, info = self._record_dispatch_failure(
                                state, wo_id, exc, phase=Phase.EXECUTING.value
                            )
                            terminal, reason = self._dispatch_failure_is_terminal(state, wo_id)
                            if terminal or not info["retryable"]:
                                if wo_id not in state.blocked_wo_ids:
                                    state.blocked_wo_ids.append(wo_id)
                                state.error = reason or f"Dispatch failed for {wo_id}: {exc}"
                            else:
                                state.error = (
                                    f"Transient dispatch failure for {wo_id} "
                                    f"({info['code']}): {exc}"
                                )
                all_done = False
                continue

            status = str(op.get("status", "")).upper()
            if status not in _OPERATION_TERMINAL:
                active_in_flight_ops += 1
                all_done = False
                continue

            result = op.get("result", {}) or {}
            run_status = str(result.get("status", "")).lower()

            if status == "BLOCKED" or run_status == "blocked":
                outcome = self._handle_blocked_wo(state, ws, wo_id, op, result)
                if outcome is not None:
                    return outcome
                all_done = False  # retry turn dispatched
                continue

            if status == "FAILED":
                retries = state.worker_retries.get(wo_id, 0)
                if retries >= state.max_worker_retries:
                    state.error = f"Work order {wo_id} exceeded worker retries ({retries}/{state.max_worker_retries})"
                    state.exit_code = 3
                    self.escalate_wo_to_recovery(state, wo_id, reason=state.error)
                    self._transition(state, Phase.ARCHITECT_RECOVERY_DECISION)
                    return AdvanceResult.TRANSITIONED
                state.worker_retries[wo_id] = retries + 1
                if self._retry_worker(state, ws, wo_id, lambda n, a: f"Retry work order {wo_id} (attempt {n})"):
                    turns_dispatched += 1
                    all_done = False
                continue

            # Verify declared deliverable exists and is valid on disk (S3)
            deliv_passed, deliv_err, deliv_evidence = self._verify_work_order_deliverables(wo_id, ws)
            if not deliv_passed:
                if deliv_evidence:
                    state.worker_blockers[wo_id] = {
                        "failure_code": "DELIVERABLE_VERIFICATION_FAILED",
                        "work_order_id": wo_id,
                        "canonical_message": deliv_err,
                        "evidence": deliv_evidence,
                    }
                deliv_attempts = state.attempt_counts.get(wo_id, 0)
                max_deliv_attempts = getattr(state, "max_worker_retries", 2)
                if deliv_attempts >= max_deliv_attempts:
                    state.error = f"Work order {wo_id} deliverable verification failed ({deliv_err}) and retry budget exceeded ({deliv_attempts}/{max_deliv_attempts})"
                    state.exit_code = 3
                    self.escalate_wo_to_recovery(state, wo_id, reason=state.error)
                    self._transition(state, Phase.ARCHITECT_RECOVERY_DECISION)
                    return AdvanceResult.TRANSITIONED
                def _missing_prompt(n: int, agent: str) -> str:
                    prompt = f"Retry work order {wo_id}: {deliv_err} (attempt {n})"
                    if agent == "gemma":
                        deliv_path = self._get_wo_deliverable_path(wo_id, ws) or "the declared test suite"
                        prompt += (
                            f". You MUST author the test suite '{deliv_path}' with write_file using standard Python "
                            f"(pytest, html.parser, re, pathlib; do NOT import external browser drivers like playwright/selenium), "
                            f"asserting semantic goal requirements (user text, IDs, classes) rather than superficial file existence, "
                            f"execute it end-to-end with the run_tests tool (pytest), and immediately "
                            f"after run_tests run the run_security_scan tool over the deliverables. "
                            f"If the tests fail because an application deliverable is defective, do NOT "
                            f"rewrite the suite repeatedly: do not write a verdict or inbox file; name the defective "
                            f"deliverable and failing assertion in the blocked HarnessDecision, then finalize declaring status 'blocked' with a blocker "
                            f"naming that deliverable path"
                        )
                    return prompt

                if self._retry_worker(state, ws, wo_id, _missing_prompt):
                    turns_dispatched += 1
                    all_done = False
                continue

            # Completed with deliverable on disk — QA work orders must also show
            # real execution evidence (authored suite + a recorded test run).
            if self._agent_for_wo(wo_id, ws) == "gemma":
                gap = self._qa_execution_evidence_gap(wo_id, op, ws)
                if gap:
                    handled = self._handle_qa_evidence_gap(state, ws, wo_id, op, gap)
                    if handled is not None:
                        return handled

                # If QA authored defect verdicts targeting other deliverables,
                # route rework to the owning developers even if the turn was
                # finalized as 'completed'.
                verdict_hits = self._find_qa_defect_verdicts(ws, wo_id, state=state)
                if verdict_hits:
                    res = op.get("result", {}) or {}
                    qa_err = str(res.get("report_markdown") or res.get("summary") or "")
                    qa_blockers = "\n".join(res.get("blockers", [])) if isinstance(res.get("blockers"), list) else str(res.get("blockers") or "")
                    routed = self._route_qa_defect_to_developers(
                        state, ws, wo_id, op, qa_err, qa_blockers,
                    )
                    if routed is not None:
                        return routed

            # Completed with deliverable on disk — enforce post-repair diff & deterministic check before QA.
            from validators.harness import review_gate as _review_gate
            wo_data = _review_gate.load_wo(ws, wo_id)
            if hasattr(self, "_verify_post_repair_transaction"):
                repair_halt = self._verify_post_repair_transaction(state, ws, wo_id, op, wo_data)
                if repair_halt is not None:
                    return repair_halt

            # Check QA verdict (developer work orders only;
            # QA work orders produce verdicts and are never subject to QA review on themselves).
            # Never act on a verdict file while the active QA review turn is still running:
            # dispatching rework early triggers OperationContentionError against the in-flight QA op.
            qa_op_id = (getattr(state, "qa_review_operations", None) or {}).get(wo_id)
            qa_op_rec = self._get_operation(qa_op_id) if qa_op_id else None
            qa_op_inflight = bool(
                qa_op_rec is not None
                and str(qa_op_rec.get("status", "")).upper() not in _OPERATION_TERMINAL
            )
            if (
                not qa_op_inflight
                and _review_gate.requires_qa(ws, wo_id, wo_data)
                and not _review_gate.is_qa_work_order(wo_data)
                and self._role_for_agent(self._agent_for_wo(wo_id, ws)) != "qa"
                and self._check_qa_verdict(wo_id, ws) == "NEEDS_CHANGES"
            ):
                reworks = state.qa_reworks.get(wo_id, 0)
                if reworks >= state.max_qa_reworks:
                    state.error = f"Work order {wo_id} exceeded QA rework limit ({reworks}/{state.max_qa_reworks})"
                    state.exit_code = 3
                    self.escalate_wo_to_recovery(state, wo_id, reason=state.error)
                    self._transition(state, Phase.ARCHITECT_RECOVERY_DECISION)
                    return AdvanceResult.TRANSITIONED

                feedback = self._get_qa_feedback(wo_id, ws)
                if hasattr(self, "_dispatch_qa_repair_rework"):
                    def _rework_prompt_from_tx(_tx: dict[str, Any] | None, n: int, agent: str, _fb: str = feedback) -> str:
                        if _tx is not None and hasattr(self, "_build_focused_repair_prompt"):
                            return self._build_focused_repair_prompt(_tx, n, agent)
                        head = f"Rework work order {wo_id} after QA feedback (attempt {n})"
                        return f"{head}:\n{_fb}" if _fb else head

                    dispatched, tx_halt = self._dispatch_qa_repair_rework(
                        state,
                        ws,
                        wo_id,
                        _rework_prompt_from_tx,
                        finding_text=feedback,
                        pre_repair_operation_id=op.get("operation_id"),
                        archive_on_dispatch=True,
                    )
                    if tx_halt is not None:
                        return tx_halt
                    if dispatched:
                        turns_dispatched += 1
                        all_done = False
                else:
                    state.qa_reworks[wo_id] = reworks + 1
                    head = f"Rework work order {wo_id} after QA feedback"
                    if self._retry_worker(state, ws, wo_id, lambda n, _a, _h=head, _fb=feedback: f"{_h} (attempt {n}):\n{_fb}" if _fb else f"{_h} (attempt {n})"):
                        turns_dispatched += 1
                        all_done = False
                        _review_gate.archive_qa_verdict(ws, wo_id, suffix="rejected")
                continue

            if (
                not qa_op_inflight
                and _review_gate.requires_qa(ws, wo_id, wo_data)
                and not _review_gate.is_qa_work_order(wo_data)
                and self._role_for_agent(self._agent_for_wo(wo_id, ws)) != "qa"
                and self._check_qa_verdict(wo_id, ws) == "INFRA_ERROR"
            ):
                # Environment or harness failure (test runner crash, OOM, runner timeout):
                retries = state.infra_retries.get(wo_id, 0)
                max_infra = getattr(state, "max_infra_retries", 3)
                if retries >= max_infra:
                    state.error = (
                        f"QA infrastructure / test harness failure on {wo_id} exceeded retry limit "
                        f"({retries}/{max_infra}); human intervention required"
                    )
                    state.exit_code = 3
                    self._transition(state, Phase.WAITING_FOR_HUMAN)
                    return AdvanceResult.WAITING_FOR_HUMAN
                state.infra_retries[wo_id] = retries + 1
                _review_gate.archive_qa_verdict(ws, wo_id, suffix="infra_retry")
                all_done = False
                continue

            # ── Mandatory QA review gate ──────────────────────────────────
            # A backend/frontend deliverable that produces application code or
            # user-facing behaviour is NEVER accepted on the worker's completion
            # claim alone.  The persisted, revision-bound QA verdict is
            # authoritative; the worker cannot write it (its contract does not
            # authorise the review channel).
            from validators.harness import review_gate as _review_gate
            if (
                _review_gate.requires_qa(ws, wo_id)
                and self._role_for_agent(self._agent_for_wo(wo_id, ws)) != "qa"
            ):
                qa_decision = _review_gate.evaluate_qa_gate(ws, wo_id)
                if not qa_decision.passed:
                    qa_outcome = self._handle_qa_gate_pending(state, ws, wo_id, qa_decision)
                    if qa_outcome is not None:
                        return qa_outcome
                    all_done = False
                    continue

            # QA gate passed (or not applicable): the verified deliverable
            # completes the work order.
            if wo_id not in state.completed_wo_ids:
                state.completed_wo_ids.append(wo_id)
                self._mark_wo_status_on_disk(ws, wo_id, "COMPLETED")
            popped_qa_op = state.qa_review_operations.pop(wo_id, None)
            if popped_qa_op:
                state.completed_qa_operations[wo_id] = str(popped_qa_op)
            state.worker_blockers.pop(wo_id, None)

        # Check for fatal failures among worker WOs
        non_gitops_failed = [
            wid for wid in state.failed_wo_ids
            if wid != state.gitops_wo_id
        ]
        if non_gitops_failed:
            self._close_batch_operation(state, "FAILED")
            state.error = f"Work orders failed after max retries: {non_gitops_failed}"
            self._transition(state, Phase.FAILED)
            return AdvanceResult.FAILED

        if all_done:
            self._close_batch_operation(state, "COMPLETED")
            # Reconcile planning WO-000 to COMPLETED before entering INTEGRATION_REVIEW
            for p_id in (state.planning_wo_id, "WO-000"):
                if p_id:
                    if p_id not in state.completed_wo_ids:
                        state.completed_wo_ids.insert(0, p_id)
                    self._mark_wo_status_on_disk(ws, p_id, "COMPLETED")
            archive_completed_work_orders(ws, [state.planning_wo_id or "WO-000", "WO-000"])
            self._transition(state, Phase.INTEGRATION_REVIEW)
            return AdvanceResult.TRANSITIONED

        # Idle stall condition (C_stall):
        # When all remaining work orders are blocked or waiting on unmet dependencies with no turns
        # in progress, return WAITING_FOR_OPERATION so the generalized C_stall in advance() tracks
        # consecutive ticks and transitions to WAITING_FOR_HUMAN upon reaching max_stall_ticks.
        if not all_done and turns_dispatched == 0 and active_in_flight_ops == 0 and not state.dependency_escalation_op_id:
            return AdvanceResult.WAITING_FOR_OPERATION

        return AdvanceResult.WAITING_FOR_OPERATION

    def _advance_complete(self, state: RunState, *, integration_op: dict[str, Any] | None = None) -> AdvanceResult:
        """COMPLETE is a terminal state only while the full delivery invariant holds.

        Enforced at the authoritative completion boundary rather than in a
        reporting layer: final acceptance plus the complete delivery-integrity
        evidence set (planning, artifacts, revision-bound QA, integration,
        blockers, documentation) is re-evaluated from source. A terminal run is
        never implicitly revived: a violation fails closed and is surfaced for
        an explicitly authorized human resume instead of re-entering FINAL_REVIEW.
        """
        if state.phase == Phase.COMPLETE and state.delivery_decision_passed:
            return AdvanceResult.COMPLETE
        ws = Path(state.workspace)
        from validators.harness.delivery_integrity import (
            evaluate_release_readiness,
            persist_release_decision,
            structured_blockers,
        )

        ok, _report, why = self._final_acceptance_status(state, ws)
        release = evaluate_release_readiness(
            ws, state, require_documentation=True, integration_op=integration_op
        )
        persist_release_decision(
            ws,
            release,
            run_id=state.run_id,
            phase=state.phase.value,
            source="complete_boundary",
        )
        state.delivery_blockers = structured_blockers(release)
        state.delivery_evidence_sha256 = release.evidence.get("evidence_sha256")
        state.delivery_decision_passed = bool(ok and release.passed)
        state.delivery_evaluated_at = _now()
        events = getattr(self, "events", getattr(getattr(self, "manager", None), "events", None))
        if events is not None:
            events.publish(
                "delivery.readiness_evaluated",
                state.session_id,
                run_id=state.run_id,
                passed=state.delivery_decision_passed,
                evidence_sha256=state.delivery_evidence_sha256,
                blockers=state.delivery_blockers,
                issues=list(release.issues),
                phase=state.phase.value,
            )
        if ok and release.passed:
            return AdvanceResult.COMPLETE

        reasons = ([why] if not ok else []) + list(release.issues)
        state.error = "DELIVERY_INTEGRITY_VIOLATION: " + "; ".join(reasons[:6])
        state.final_review_history.append(
            {
                "event": "complete_invariant_violation",
                "reason": "; ".join(reasons),
                "evidence_sha256": release.evidence.get("evidence_sha256"),
                "blocker_codes": [b["code"] for b in structured_blockers(release)],
                "phase": Phase.COMPLETE.value,
                "timestamp": _now(),
            }
        )
        # Terminal-state invariant: no ordinary scheduling exit from COMPLETE.
        # Mark the run failed closed rather than silently reviving it.
        try:
            self._transition(state, Phase.FAILED)
        except Exception:
            pass
        return AdvanceResult.FAILED

    def _advance_product_ready(self, state: RunState) -> AdvanceResult:
        """PRODUCT_READY: discover or create GitOps WO and dispatch."""
        ws = Path(state.workspace)
        self._ensure_release_documentation(ws, state)

        ok, _report, why = self._final_acceptance_status(state, ws)
        if not ok:
            state.error = f"FINAL_ACCEPTANCE_NOT_PASSED: {why}"
            self._transition(state, Phase.FINAL_REVIEW)
            return AdvanceResult.TRANSITIONED

        # Find the GitOps WO
        gitops_wo = self._find_gitops_wo(ws, state)
        if gitops_wo:
            state.gitops_wo_id = gitops_wo
            self._transition(state, Phase.GITOPS)
            return AdvanceResult.TRANSITIONED

        # No GitOps WO exists — architecture should have created one.
        # Transition anyway and let GITOPS handle dispatching without a WO.
        self._transition(state, Phase.GITOPS)
        return AdvanceResult.TRANSITIONED
