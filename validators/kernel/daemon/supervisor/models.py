"""Data model and shared constants for the lifecycle supervisor.

Pure data: phases, results, errors, exit codes, run state and module-level constants.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum, StrEnum
from typing import Any

from ..state_store import (  # noqa: F401  (re-exported for the historical module surface)
    DaemonRestartFailClosedError,
    ReplayAttackError,
    StateIntegrityError,
    SupervisorStateManager,
)

def _strip_code_fences(text: str) -> str:
    """Strip markdown code fences from model output used in run-state messages."""
    return re.sub(r"```[a-zA-Z]*\n?", "", str(text or "")).strip()

def _extract_op_error(op: Any) -> str | None:
    """Extract a concise human-readable error or reason from an operation record."""
    if not isinstance(op, Mapping):
        return None
    res = op.get("result")
    candidates = []
    if isinstance(res, Mapping):
        candidates.extend([res.get("error"), res.get("reason"), res.get("message"), res.get("summary")])
    candidates.extend([op.get("error"), op.get("reason")])
    for c in candidates:
        if c:
            if isinstance(c, Mapping):
                msg = c.get("message") or c.get("error") or c.get("reason")
                if msg:
                    return str(msg).strip()
            elif isinstance(c, str) and c.strip():
                s = c.strip()
                if s.lower() not in {"failed", "blocked", "completed", "cancelled", "unknown"}:
                    return s
    return None

logger = logging.getLogger("stackmind.supervisor")

class Phase(StrEnum):
    """Deterministic lifecycle phases for a product delivery run."""
    INIT = "INIT"
    PLANNING = "PLANNING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    AUTHORING = "AUTHORING"
    AUTHORING_READINESS_GATE = "AUTHORING_READINESS_GATE"
    ARCHITECT_REPAIR = "ARCHITECT_REPAIR"
    DISPATCHING = "DISPATCHING"
    EXECUTING = "EXECUTING"
    QA_REVIEW = "QA_REVIEW"
    ARCHITECT_RECOVERY_DECISION = "ARCHITECT_RECOVERY_DECISION"
    INTEGRATION_REVIEW = "INTEGRATION_REVIEW"
    FINAL_REVIEW = "FINAL_REVIEW"
    PRODUCT_READY = "PRODUCT_READY"
    GITOPS = "GITOPS"
    WAITING_FOR_HUMAN = "WAITING_FOR_HUMAN"
    COMPLETE = "COMPLETE"
    FAILED = "FAILED"
    BLOCKED = "BLOCKED"

class AdvanceResult(StrEnum):
    """Outcome of a single advance() call."""
    TRANSITIONED = "TRANSITIONED"
    WAITING_FOR_OPERATION = "WAITING_FOR_OPERATION"
    WAITING_FOR_HUMAN = "WAITING_FOR_HUMAN"
    COMPLETE = "COMPLETE"
    BLOCKED = "BLOCKED"
    FAILED = "FAILED"


class SupervisorOutcome(StrEnum):
    """Typed boundary disposition agreed between phase handlers and daemon driver."""
    RETRY_TRANSIENT = "RETRY_TRANSIENT"
    REPAIR_REQUIRED = "REPAIR_REQUIRED"
    WAIT_FOR_OPERATION = "WAIT_FOR_OPERATION"
    WAIT_FOR_HUMAN = "WAIT_FOR_HUMAN"
    BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"
    TERMINAL = "TERMINAL"

class OperationContentionError(ValueError):
    """Raised when an operation cannot be started because another root operation is active."""
    pass

class BudgetExhaustedError(Exception):
    """Raised when the global turn budget reaches 0 and no further turns can be dispatched."""
    pass

EXIT_SUCCESS = 0
EXIT_FAILURE = 1
EXIT_BUDGET_EXHAUSTED = 2
EXIT_RETRIES_EXHAUSTED = 3
EXIT_PLAN_REJECTED = 4
EXIT_INTEGRITY_VIOLATION = 5
EXIT_HEADLESS_TIMEOUT = 137

DEFAULT_TIMEOUTS: dict[Any, float] = {
    Phase.PLANNING: 3600.0,
    Phase.AUTHORING: 3600.0,
    Phase.AUTHORING_READINESS_GATE: 600.0,
    Phase.DISPATCHING: 600.0,
    Phase.EXECUTING: 3600.0,
    Phase.QA_REVIEW: 3600.0,
    Phase.INTEGRATION_REVIEW: 3600.0,
    Phase.FINAL_REVIEW: 3600.0,
    Phase.ARCHITECT_REPAIR: 3600.0,
    Phase.ARCHITECT_RECOVERY_DECISION: 3600.0,
    Phase.GITOPS: 3600.0,
    "gate": 600.0,
    "ci_wait_timeout": 60.0,
    "ci_run_timeout": 1800.0,
}

def _sanitize_for_yaml(obj: Any) -> Any:
    if isinstance(obj, Enum):
        return obj.value if hasattr(obj, "value") else str(obj)
    if isinstance(obj, dict):
        return {str(k): _sanitize_for_yaml(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_sanitize_for_yaml(item) for item in obj]
    return obj

@dataclass
class RunState:
    """Serialisable lifecycle state for one product delivery run."""
    run_id: str
    product_goal: str
    workspace: str
    session_id: str
    phase: Phase = Phase.INIT
    planning_wo_id: str | None = "WO-000"
    planning_operation_id: str | None = None
    authoring_operation_id: str | None = None
    plan_id: str | None = None
    plan_repair_attempt: int | None = None
    worker_wo_ids: list[str] = field(default_factory=list)
    completed_wo_ids: list[str] = field(default_factory=list)
    failed_wo_ids: list[str] = field(default_factory=list)
    blocked_wo_ids: list[str] = field(default_factory=list)
    retry_counts: dict[str, int] = field(default_factory=dict)
    attempt_counts: dict[str, int] = field(default_factory=dict)
    contention_count: int = 0
    integration_operation_id: str | None = None
    integration_wo_id: str | None = None
    integration_blockers: list[str] = field(default_factory=list)
    integration_evidence: dict[str, Any] = field(default_factory=dict)
    batch_operation_id: str | None = None
    gitops_wo_id: str | None = None
    gitops_operation_id: str | None = None
    error: str | None = None
    created_at: str = ""
    updated_at: str = ""
    release_commit_sha: str | None = None
    transitions: list[dict[str, str]] = field(default_factory=list)
    max_retries: int = 10
    max_attempts: int = 10
    ignored_operation_ids: list[str] = field(default_factory=list)
    dependency_escalation_op_id: str | None = None
    dependency_escalation_wo_id: str | None = None
    dependency_escalation_retries: dict[str, int] = field(default_factory=dict)
    # ── Authoring readiness / architect recovery (fail-closed lifecycle) ──
    # Explicit operator-approved bootstrap mode: the only condition under which
    # deterministic child-WO synthesis may run, and never after an Architect
    # authoring failure.
    bootstrap_mode: bool = False
    authoring_revision: int = 1
    max_authoring_repairs: int = 2
    authoring_repair_attempts: int = 0
    authoring_operation_failed: bool = False
    # Work-order IDs belonging to the latest publishable authoring revision.
    published_wo_ids: list[str] = field(default_factory=list)
    readiness_issues: list[dict[str, Any]] = field(default_factory=list)
    architect_repair_operation_id: str | None = None
    repair_context: dict[str, Any] = field(default_factory=dict)
    # Per-WO durable worker-blocker evidence packets (failure_code, observed files…)
    worker_blockers: dict[str, dict[str, Any]] = field(default_factory=dict)
    recovery_decision_operation_id: str | None = None
    recovery_wo_id: str | None = None
    recovery_attempts: dict[str, int] = field(default_factory=dict)
    error_fingerprints: dict[str, int] = field(default_factory=dict)
    recovery_decisions: list[dict[str, Any]] = field(default_factory=list)
    superseded_wo_ids: list[str] = field(default_factory=list)
    milestone_exemptions: list[str] = field(default_factory=list)
    contract_revisions: dict[str, int] = field(default_factory=dict)
    integration_rework_rounds: int = 0
    # QA defect routing: QA work order → developer work order IDs whose
    # rework must re-complete before the QA work order may be re-dispatched.
    qa_rework_targets: dict[str, list[str]] = field(default_factory=dict)
    # Mandatory QA review gate: work order ID → in-flight QA review operation ID.
    qa_review_operations: dict[str, str] = field(default_factory=dict)
    # Completed passing QA review operation IDs (retained across GITOPS/release gate checks).
    completed_qa_operations: dict[str, str] = field(default_factory=dict)
    qa_review_attempts: dict[str, int] = field(default_factory=dict)
    max_qa_review_attempts: int = 2
    # Architect final acceptance gate (runs against the approved plan).
    final_review_operation_id: str | None = None
    final_review_rounds: int = 0
    max_final_review_rounds: int = 2
    final_review_history: list[dict[str, Any]] = field(default_factory=list)
    # Bounds the prerequisite bounce between FINAL_REVIEW and EXECUTING so a
    # permanently unsatisfiable prerequisite cannot loop forever.
    final_prerequisite_rounds: int = 0
    execution_profile: str = "medium"
    gitops_feedback: str | None = None
    # ── P0-5 Counters and Global Turn Budget ─────────────────────────────
    worker_retries: dict[str, int] = field(default_factory=dict)
    qa_reworks: dict[str, int] = field(default_factory=dict)
    integration_retries: int = 0
    max_integration_retries: int = 2
    gitops_retries: int = 0
    max_gitops_retries: int = 2
    max_worker_retries: int = 2
    max_qa_reworks: int = 2
    infra_retries: dict[str, int] = field(default_factory=dict)
    max_infra_retries: int = 3
    global_turn_budget: int = 50
    initial_turn_budget: int = 50
    budget_exhausted: bool = False
    human_resumes_used: int = 0
    max_human_resumes: int = 2
    human_override_logs: list[dict[str, Any]] = field(default_factory=list)
    blocked_by_escalation: dict[str, str] = field(default_factory=dict)
    wo_dependencies: dict[str, list[str]] = field(default_factory=dict)
    exit_code: int = 0
    stall_ticks: int = 0
    max_stall_ticks: int = 3
    interrupted_phase: str | None = None
    daemon_restarts: int = 0
    max_daemon_restarts: int = 3
    executing_wo_id: str | None = None
    planning_retries: int = 0
    max_planning_retries: int = 2
    delivery_status_delivered: bool = False
    delivery_status_summary: str | None = None
    delivery_status_operation_id: str | None = None
    delivery_blockers: list[dict[str, Any]] = field(default_factory=list)
    delivery_evidence_sha256: str | None = None
    delivery_decision_passed: bool | None = None
    delivery_evaluated_at: str | None = None
    # In-memory only monotonic deadlines for state timeouts (never persisted to disk)
    turn_deadline: float | None = None
    turn_started_at: float | None = None
    run_started_at: float | None = None
    waiting_for_human_entered_at: float | None = None
    # Last dispatch failure diagnostic (set by _architect_turn on failure)
    last_dispatch_error: str | None = None
    # ── Dispatch failure classification (SDP-FIX-008A) ───────────────────
    # Durable, auditable per-work-order dispatch failure record: failure class,
    # diagnostics, attempts consumed and the resolution route.  It bounds
    # redispatch of transient failures and is cleared only by a successful
    # dispatch or a resolved recovery — never by an unrelated counter reset.
    dispatch_failures: dict[str, dict[str, Any]] = field(default_factory=dict)
    max_dispatch_attempts: int = 3
    # ── Dependency integrity (SDP-FIX-008B) ──────────────────────────────
    # Durable WAITING/INVALID dependency records with the blocking prerequisite,
    # its observed state/revision, the expected resolution and its owner.
    dependency_waits: dict[str, dict[str, Any]] = field(default_factory=dict)
    dependency_graph_fingerprint: str | None = None
    # ── Unified attempt accounting (SDP-FIX-008C) ────────────────────────
    # Append-only attempt ledger with stable per-run identities, scoped
    # budget-usage map governed by the authoritative retry-policy engine,
    # and explicit budget-renewal history.  Legacy counters above keep their
    # validated semantics; the engine reconciles usage from them (monotone).
    attempt_ledger: list[dict[str, Any]] = field(default_factory=list)
    attempt_ledger_seq: int = 0
    ledger_truncated: int = 0
    attempt_op_index: dict[str, str] = field(default_factory=dict)
    budget_usage: dict[str, dict[str, int]] = field(default_factory=dict)
    budget_renewals: list[dict[str, Any]] = field(default_factory=list)
    budget_renewal_fingerprints: dict[str, str] = field(default_factory=dict)
    # ── Unified control plane, blocker & wait registry (SDP-FIX-008D) ────
    blocker_registry: dict[str, dict[str, Any]] = field(default_factory=dict)
    blocker_history: list[dict[str, Any]] = field(default_factory=list)
    wait_registry: dict[str, dict[str, Any]] = field(default_factory=dict)
    wait_history: list[dict[str, Any]] = field(default_factory=list)
    lifecycle_events: list[dict[str, Any]] = field(default_factory=list)
    lifecycle_event_seq: int = 0
    last_progress_fingerprint: str | None = None
    consecutive_no_progress_ticks: int = 0
    deadlock_reports: list[dict[str, Any]] = field(default_factory=list)
    reconciliation_history: list[dict[str, Any]] = field(default_factory=list)
    last_auto_resume_fingerprint: str | None = None
    strict_gate_shadow_findings: list[dict[str, Any]] = field(default_factory=list)
    # ── P0-A / P0-C Typed Outcome, Auto-Resume & Dispatch Trace ──────────
    last_outcome: str | None = None
    auto_resumes_used: int = 0
    unchanged_transient_resumes: int = 0
    zero_turn_phase_count: int = 0
    last_dispatch_decision: dict[str, Any] = field(default_factory=dict)
    verified_recovery_progress: bool = False
    qa_feedback_packets: dict[str, dict[str, Any]] = field(default_factory=dict)
    repair_transactions: dict[str, dict[str, Any]] = field(default_factory=dict)
    budget_estimate: dict[str, int] = field(default_factory=dict)
    stage_allocations: dict[str, int] = field(default_factory=dict)
    stage_remaining: dict[str, int] = field(default_factory=dict)
    protected_verification_reserve: int = 0
    budget_cap: int = 0
    budget_tranches: list[dict[str, Any]] = field(default_factory=list)
    reserved_operations: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def _auto_resumes_used(self) -> int:
        return self.auto_resumes_used

    @_auto_resumes_used.setter
    def _auto_resumes_used(self, value: int) -> None:
        self.auto_resumes_used = int(value or 0)

    @property
    def _unchanged_transient_resumes(self) -> int:
        return self.unchanged_transient_resumes

    @_unchanged_transient_resumes.setter
    def _unchanged_transient_resumes(self, value: int) -> None:
        self.unchanged_transient_resumes = int(value or 0)

    @property
    def _zero_turn_phase_count(self) -> int:
        return self.zero_turn_phase_count

    @_zero_turn_phase_count.setter
    def _zero_turn_phase_count(self, value: int) -> None:
        self.zero_turn_phase_count = int(value or 0)

    @property
    def blockers(self) -> dict[str, dict[str, Any]]:
        return self.blocker_registry

    @property
    def wait_conditions(self) -> dict[str, dict[str, Any]]:
        return self.wait_registry

    def to_dict(self) -> dict[str, Any]:
        raw = {
            "run_id": self.run_id,
            "product_goal": self.product_goal,
            "workspace": self.workspace,
            "session_id": self.session_id,
            "phase": self.phase.value,
            "planning_wo_id": self.planning_wo_id,
            "planning_operation_id": self.planning_operation_id,
            "authoring_operation_id": self.authoring_operation_id,
            "plan_id": self.plan_id,
            "plan_repair_attempt": self.plan_repair_attempt,
            "worker_wo_ids": list(self.worker_wo_ids),
            "completed_wo_ids": list(self.completed_wo_ids),
            "failed_wo_ids": list(self.failed_wo_ids),
            "blocked_wo_ids": list(self.blocked_wo_ids),
            "retry_counts": dict(self.retry_counts),
            "attempt_counts": dict(self.attempt_counts),
            "contention_count": self.contention_count,
            "integration_operation_id": self.integration_operation_id,
            "integration_wo_id": self.integration_wo_id,
            "integration_blockers": list(self.integration_blockers),
            "integration_evidence": dict(self.integration_evidence),
            "batch_operation_id": self.batch_operation_id,
            "gitops_wo_id": self.gitops_wo_id,
            "gitops_operation_id": self.gitops_operation_id,
            "release_commit_sha": self.release_commit_sha,
            "error": self.error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "transitions": list(self.transitions),
            "max_retries": self.max_retries,
            "max_attempts": self.max_attempts,
            "ignored_operation_ids": list(self.ignored_operation_ids),
            "dependency_escalation_op_id": self.dependency_escalation_op_id,
            "dependency_escalation_wo_id": self.dependency_escalation_wo_id,
            "dependency_escalation_retries": dict(self.dependency_escalation_retries),
            "bootstrap_mode": bool(self.bootstrap_mode),
            "authoring_revision": self.authoring_revision,
            "max_authoring_repairs": self.max_authoring_repairs,
            "authoring_repair_attempts": self.authoring_repair_attempts,
            "authoring_operation_failed": bool(self.authoring_operation_failed),
            "published_wo_ids": list(self.published_wo_ids),
            "readiness_issues": list(self.readiness_issues),
            "architect_repair_operation_id": self.architect_repair_operation_id,
            "repair_context": dict(self.repair_context),
            "worker_blockers": dict(self.worker_blockers),
            "recovery_decision_operation_id": self.recovery_decision_operation_id,
            "recovery_wo_id": self.recovery_wo_id,
            "recovery_attempts": dict(self.recovery_attempts),
            "error_fingerprints": dict(self.error_fingerprints),
            "recovery_decisions": list(self.recovery_decisions),
            "superseded_wo_ids": list(self.superseded_wo_ids),
            "milestone_exemptions": list(self.milestone_exemptions),
            "contract_revisions": dict(self.contract_revisions),
            "integration_rework_rounds": self.integration_rework_rounds,
            "qa_rework_targets": dict(self.qa_rework_targets),
            "qa_review_operations": dict(self.qa_review_operations),
            "completed_qa_operations": dict(self.completed_qa_operations),
            "qa_review_attempts": dict(self.qa_review_attempts),
            "max_qa_review_attempts": self.max_qa_review_attempts,
            "final_review_operation_id": self.final_review_operation_id,
            "final_review_rounds": self.final_review_rounds,
            "max_final_review_rounds": self.max_final_review_rounds,
            "final_review_history": list(self.final_review_history),
            "final_prerequisite_rounds": self.final_prerequisite_rounds,
            "execution_profile": self.execution_profile,
            "gitops_feedback": self.gitops_feedback,
            "worker_retries": dict(self.worker_retries),
            "qa_reworks": dict(self.qa_reworks),
            "integration_retries": self.integration_retries,
            "max_integration_retries": self.max_integration_retries,
            "gitops_retries": self.gitops_retries,
            "max_gitops_retries": self.max_gitops_retries,
            "max_worker_retries": self.max_worker_retries,
            "max_qa_reworks": self.max_qa_reworks,
            "global_turn_budget": self.global_turn_budget,
            "initial_turn_budget": self.initial_turn_budget,
            "budget_exhausted": bool(self.budget_exhausted),
            "human_resumes_used": self.human_resumes_used,
            "max_human_resumes": self.max_human_resumes,
            "human_override_logs": list(self.human_override_logs),
            "blocked_by_escalation": dict(self.blocked_by_escalation),
            "wo_dependencies": {k: list(v) for k, v in self.wo_dependencies.items()},
            "exit_code": self.exit_code,
            "stall_ticks": self.stall_ticks,
            "max_stall_ticks": self.max_stall_ticks,
            "interrupted_phase": self.interrupted_phase,
            "daemon_restarts": self.daemon_restarts,
            "max_daemon_restarts": self.max_daemon_restarts,
            "executing_wo_id": self.executing_wo_id,
            "planning_retries": self.planning_retries,
            "max_planning_retries": self.max_planning_retries,
            "delivery_status_delivered": bool(self.delivery_status_delivered),
            "delivery_status_summary": self.delivery_status_summary,
            "delivery_status_operation_id": self.delivery_status_operation_id,
            "delivery_blockers": [dict(b) for b in self.delivery_blockers],
            "delivery_evidence_sha256": self.delivery_evidence_sha256,
            "delivery_decision_passed": self.delivery_decision_passed,
            "delivery_evaluated_at": self.delivery_evaluated_at,
            "last_dispatch_error": self.last_dispatch_error,
            "dispatch_failures": {k: dict(v) for k, v in self.dispatch_failures.items()},
            "max_dispatch_attempts": self.max_dispatch_attempts,
            "dependency_waits": {k: dict(v) for k, v in self.dependency_waits.items()},
            "dependency_graph_fingerprint": self.dependency_graph_fingerprint,
            "attempt_ledger": [dict(r) for r in self.attempt_ledger],
            "attempt_ledger_seq": self.attempt_ledger_seq,
            "ledger_truncated": self.ledger_truncated,
            "attempt_op_index": dict(self.attempt_op_index),
            "budget_usage": {k: dict(v) for k, v in self.budget_usage.items()},
            "budget_renewals": [dict(r) for r in self.budget_renewals],
            "budget_renewal_fingerprints": dict(self.budget_renewal_fingerprints),
            "blocker_registry": {k: dict(v) for k, v in self.blocker_registry.items()},
            "blocker_history": [dict(r) for r in self.blocker_history],
            "wait_registry": {k: dict(v) for k, v in self.wait_registry.items()},
            "wait_history": [dict(r) for r in self.wait_history],
            "lifecycle_events": [dict(e) for e in self.lifecycle_events],
            "lifecycle_event_seq": self.lifecycle_event_seq,
            "last_progress_fingerprint": self.last_progress_fingerprint,
            "consecutive_no_progress_ticks": self.consecutive_no_progress_ticks,
            "deadlock_reports": [dict(d) for d in self.deadlock_reports],
            "reconciliation_history": [dict(rh) for rh in self.reconciliation_history],
            "last_auto_resume_fingerprint": self.last_auto_resume_fingerprint,
            "strict_gate_shadow_findings": [dict(f) for f in self.strict_gate_shadow_findings],
            "last_outcome": self.last_outcome,
            "auto_resumes_used": self.auto_resumes_used,
            "unchanged_transient_resumes": self.unchanged_transient_resumes,
            "zero_turn_phase_count": self.zero_turn_phase_count,
            "last_dispatch_decision": dict(self.last_dispatch_decision),
            "verified_recovery_progress": bool(self.verified_recovery_progress),
            "qa_feedback_packets": {k: dict(v) for k, v in self.qa_feedback_packets.items()},
            "repair_transactions": {k: dict(v) for k, v in self.repair_transactions.items()},
            "budget_estimate": {str(k): int(v) for k, v in self.budget_estimate.items()},
            "stage_allocations": {str(k): int(v) for k, v in self.stage_allocations.items()},
            "stage_remaining": {str(k): int(v) for k, v in self.stage_remaining.items()},
            "protected_verification_reserve": int(self.protected_verification_reserve),
            "budget_cap": int(self.budget_cap),
            "budget_tranches": [dict(t) for t in self.budget_tranches],
            "reserved_operations": {str(k): dict(v) for k, v in self.reserved_operations.items()},
        }
        return _sanitize_for_yaml(raw)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RunState":
        state = cls(
            run_id=data["run_id"],
            product_goal=data["product_goal"],
            workspace=data["workspace"],
            session_id=data["session_id"],
            phase=Phase(data.get("phase", "INIT")),
            planning_wo_id=data.get("planning_wo_id", "WO-000"),
            planning_operation_id=data.get("planning_operation_id"),
            authoring_operation_id=data.get("authoring_operation_id"),
            plan_id=data.get("plan_id"),
            plan_repair_attempt=data.get("plan_repair_attempt"),
            worker_wo_ids=data.get("worker_wo_ids", []),
            completed_wo_ids=data.get("completed_wo_ids", []),
            failed_wo_ids=data.get("failed_wo_ids", []),
            blocked_wo_ids=data.get("blocked_wo_ids", []),
            retry_counts=data.get("retry_counts", {}),
            attempt_counts=data.get("attempt_counts", {}),
            contention_count=data.get("contention_count", 0),
            integration_operation_id=data.get("integration_operation_id"),
            integration_wo_id=data.get("integration_wo_id"),
            integration_blockers=data.get("integration_blockers", []),
            integration_evidence=dict(data.get("integration_evidence", {}) or {}),
            batch_operation_id=data.get("batch_operation_id"),
            gitops_wo_id=data.get("gitops_wo_id"),
            gitops_operation_id=data.get("gitops_operation_id"),
            release_commit_sha=data.get("release_commit_sha"),
            error=data.get("error"),
            created_at=data.get("created_at", ""),
            updated_at=data.get("updated_at", ""),
            transitions=data.get("transitions", []),
            max_retries=data.get("max_retries", 10),
            max_attempts=data.get("max_attempts", 10),
            ignored_operation_ids=list(data.get("ignored_operation_ids", [])),
            dependency_escalation_op_id=data.get("dependency_escalation_op_id"),
            dependency_escalation_wo_id=data.get("dependency_escalation_wo_id"),
            dependency_escalation_retries=data.get("dependency_escalation_retries", {}),
            bootstrap_mode=bool(data.get("bootstrap_mode", False)),
            authoring_revision=int(data.get("authoring_revision", 1)),
            max_authoring_repairs=int(data.get("max_authoring_repairs", 2)),
            authoring_repair_attempts=int(data.get("authoring_repair_attempts", 0)),
            authoring_operation_failed=bool(data.get("authoring_operation_failed", False)),
            published_wo_ids=list(data.get("published_wo_ids", [])),
            readiness_issues=list(data.get("readiness_issues", [])),
            architect_repair_operation_id=data.get("architect_repair_operation_id"),
            repair_context=dict(data.get("repair_context", {}) or {}),
            worker_blockers=dict(data.get("worker_blockers", {}) or {}),
            recovery_decision_operation_id=data.get("recovery_decision_operation_id"),
            recovery_wo_id=data.get("recovery_wo_id"),
            recovery_attempts=dict(data.get("recovery_attempts", {}) or {}),
            error_fingerprints=dict(data.get("error_fingerprints", {}) or {}),
            recovery_decisions=list(data.get("recovery_decisions", [])),
            superseded_wo_ids=list(data.get("superseded_wo_ids", [])),
            milestone_exemptions=list(data.get("milestone_exemptions", [])),
            contract_revisions=dict(data.get("contract_revisions", {}) or {}),
            integration_rework_rounds=int(data.get("integration_rework_rounds", 0)),
            qa_rework_targets=dict(data.get("qa_rework_targets", {}) or {}),
            qa_review_operations=dict(data.get("qa_review_operations", {}) or {}),
            completed_qa_operations=dict(data.get("completed_qa_operations", {}) or {}),
            qa_review_attempts=dict(data.get("qa_review_attempts", {}) or {}),
            max_qa_review_attempts=int(data.get("max_qa_review_attempts", 2)),
            final_review_operation_id=data.get("final_review_operation_id"),
            final_review_rounds=int(data.get("final_review_rounds", 0)),
            max_final_review_rounds=int(data.get("max_final_review_rounds", 2)),
            final_review_history=list(data.get("final_review_history", []) or []),
            final_prerequisite_rounds=int(data.get("final_prerequisite_rounds", 0)),
            execution_profile=str(data.get("execution_profile", "medium")),
            gitops_feedback=data.get("gitops_feedback"),
            worker_retries=dict(data.get("worker_retries", {}) or {}),
            qa_reworks=dict(data.get("qa_reworks", {}) or {}),
            integration_retries=int(data.get("integration_retries", 0)),
            max_integration_retries=int(data.get("max_integration_retries", 2)),
            gitops_retries=int(data.get("gitops_retries", 0)),
            max_gitops_retries=int(data.get("max_gitops_retries", 2)),
            max_worker_retries=int(data.get("max_worker_retries", 2)),
            max_qa_reworks=int(data.get("max_qa_reworks", 2)),
            global_turn_budget=int(data.get("global_turn_budget", 50)),
            initial_turn_budget=int(data.get("initial_turn_budget", 50)),
            budget_exhausted=bool(data.get("budget_exhausted", False)),
            human_resumes_used=int(data.get("human_resumes_used", 0)),
            max_human_resumes=int(data.get("max_human_resumes", 2)),
            human_override_logs=list(data.get("human_override_logs", []) or []),
            blocked_by_escalation=dict(data.get("blocked_by_escalation", {}) or {}),
            wo_dependencies=dict(data.get("wo_dependencies", {}) or {}),
            exit_code=int(data.get("exit_code", 0)),
            stall_ticks=int(data.get("stall_ticks", 0)),
            max_stall_ticks=int(data.get("max_stall_ticks", 3)),
            interrupted_phase=data.get("interrupted_phase"),
            daemon_restarts=int(data.get("daemon_restarts", 0)),
            max_daemon_restarts=int(data.get("max_daemon_restarts", 3)),
            executing_wo_id=data.get("executing_wo_id"),
            planning_retries=int(data.get("planning_retries", 0)),
            max_planning_retries=int(data.get("max_planning_retries", 2)),
            delivery_status_delivered=bool(data.get("delivery_status_delivered", False)),
            delivery_status_summary=data.get("delivery_status_summary"),
            delivery_status_operation_id=data.get("delivery_status_operation_id"),
            delivery_blockers=list(data.get("delivery_blockers", []) or []),
            delivery_evidence_sha256=data.get("delivery_evidence_sha256"),
            delivery_decision_passed=data.get("delivery_decision_passed"),
            delivery_evaluated_at=data.get("delivery_evaluated_at"),
            last_dispatch_error=data.get("last_dispatch_error"),
            dispatch_failures=dict(data.get("dispatch_failures", {}) or {}),
            max_dispatch_attempts=int(data.get("max_dispatch_attempts", 3)),
            dependency_waits=dict(data.get("dependency_waits", {}) or {}),
            dependency_graph_fingerprint=data.get("dependency_graph_fingerprint"),
            attempt_ledger=list(data.get("attempt_ledger", []) or []),
            attempt_ledger_seq=int(data.get("attempt_ledger_seq", 0) or 0),
            ledger_truncated=int(data.get("ledger_truncated", 0) or 0),
            attempt_op_index=dict(data.get("attempt_op_index", {}) or {}),
            budget_usage={
                str(k): {str(sk): int(sv) for sk, sv in scopes.items()}
                for k, scopes in (data.get("budget_usage", {}) or {}).items()
            },
            budget_renewals=list(data.get("budget_renewals", []) or []),
            budget_renewal_fingerprints=dict(data.get("budget_renewal_fingerprints", {}) or {}),
            blocker_registry=dict(data.get("blocker_registry", {}) or {}),
            blocker_history=list(data.get("blocker_history", []) or []),
            wait_registry=dict(data.get("wait_registry", {}) or {}),
            wait_history=list(data.get("wait_history", []) or []),
            lifecycle_events=list(data.get("lifecycle_events", []) or []),
            lifecycle_event_seq=int(data.get("lifecycle_event_seq", 0) or 0),
            last_progress_fingerprint=data.get("last_progress_fingerprint"),
            consecutive_no_progress_ticks=int(data.get("consecutive_no_progress_ticks", 0) or 0),
            deadlock_reports=list(data.get("deadlock_reports", []) or []),
            reconciliation_history=list(data.get("reconciliation_history", []) or []),
            last_auto_resume_fingerprint=data.get("last_auto_resume_fingerprint"),
            strict_gate_shadow_findings=list(data.get("strict_gate_shadow_findings", []) or []),
            last_outcome=data.get("last_outcome"),
            auto_resumes_used=int(data.get("auto_resumes_used", 0) or 0),
            unchanged_transient_resumes=int(data.get("unchanged_transient_resumes", 0) or 0),
            zero_turn_phase_count=int(data.get("zero_turn_phase_count", 0) or 0),
            last_dispatch_decision=dict(data.get("last_dispatch_decision", {}) or {}),
            verified_recovery_progress=bool(data.get("verified_recovery_progress", False)),
            qa_feedback_packets={
                str(k): dict(v)
                for k, v in (data.get("qa_feedback_packets", {}) or {}).items()
                if isinstance(v, dict)
            },
            repair_transactions={
                str(k): dict(v)
                for k, v in (data.get("repair_transactions", {}) or {}).items()
                if isinstance(v, dict)
            },
            budget_estimate={str(k): int(v) for k, v in (data.get("budget_estimate", {}) or {}).items()},
            stage_allocations={str(k): int(v) for k, v in (data.get("stage_allocations", {}) or {}).items()},
            stage_remaining={str(k): int(v) for k, v in (data.get("stage_remaining", {}) or {}).items()},
            protected_verification_reserve=int(data.get("protected_verification_reserve", 0) or 0),
            budget_cap=int(data.get("budget_cap", 0) or 0),
            budget_tranches=list(data.get("budget_tranches", []) or []),
            reserved_operations={
                str(k): dict(v)
                for k, v in (data.get("reserved_operations", {}) or {}).items()
                if isinstance(v, dict)
            },
        )
        # SDP-FIX-008C: fail closed on corrupted authoritative accounting
        # state, and migrate pre-008C counters deterministically/idempotently
        # with explicit legacy provenance.
        from .attempts import migrate_legacy_run_state, validate_ledger

        migrated_ledger, migrated_usage, migrated_renewals = migrate_legacy_run_state(data)
        if not state.attempt_ledger:
            state.attempt_ledger = migrated_ledger
        if not state.budget_usage:
            state.budget_usage = migrated_usage
        if not state.budget_renewals:
            state.budget_renewals = migrated_renewals
        validate_ledger(state)
        # SDP-FIX-008D: migrate legacy blockers and waits if missing
        from .control_plane import migrate_legacy_blockers_and_waits

        migrate_legacy_blockers_and_waits(state)
        return state

_OPERATION_TERMINAL = {"COMPLETED", "FAILED", "CANCELLED", "BLOCKED"}

# Governance failure codes (from harness evidence packets) that must route to
# an Architect recovery decision instead of an automatic same-contract retry.
GOVERNANCE_FAILURE_CODES = {
    "CONTRACT_FILE_BUDGET_EXCEEDED",
    "CONTRACT_SCOPE_VIOLATION",
    "CONTRACT_SCOPE_DENIED",
    "CONTRACT_READ_ONLY_VIOLATION",
    "CONTRACT_EXPIRED",
    "CONTRACT_VALIDATION_ERROR",
    "D024_QA_GATE_BLOCKED",
    "D025_DESTRUCTIVE_OPERATION",
    "STAGED_VALIDATION_FAILED",
    "QA_EVIDENCE_MISSING",
}

# Failure classes for which retrying the worker with an unchanged contract is
# permissible — exclusively transient execution problems, never scope/budget/
# schema governance failures.
TRANSIENT_RETRYABLE_CODES = {
    "OUTCOME_NOT_VERIFIED",
    "CODE_NOT_VERIFIED",
    "STATE_NOT_VERIFIED",
    "SECURITY_NOT_VERIFIED",
    "VERIFICATION_GATE_FAILED",
    "IMPORT_SATISFIABILITY_FAILED",
    "TOOL_LOOP_HALTED",
    "HARNESS_DECISION_INVALID",
    "DELIVERABLE_NOT_WRITTEN",
    "WORKER_BLOCKED",
    "LOOP_GUARD_TRIPPED",
    "TEST_EXECUTION_FAILED",
    "EXECUTION_ERROR",
    "PROCESS_FAILED",
    "DEPENDENCY_ERROR",
}

# Role-mapping constants (duplicated from manager to avoid circular concerns)
_ROLE_TO_PRIMARY_AGENT = {
    "architecture": "claude",
    "backend": "codex",
    "frontend": "gemini",
    "qa": "gemma",
    "gitops": "local-llm",
}

_AGENT_ROLE_KEYWORDS = {
    "gemini": ("ui", "frontend", "view", "component", "screen", "css", "html", "react", "client"),
    "gemma": ("qa", "test", "verification", "audit", "review"),
    "local-llm": ("release", "git", "deploy", "packaging", "version", "gitops"),
}


def resolve_next_execution_phase(state: Any) -> Phase:
    """Determine whether to dispatch remaining worker WOs or advance to review/planning."""
    worker_wos = getattr(state, "worker_wo_ids", None) or []
    completed_wos = getattr(state, "completed_wo_ids", None) or []
    gitops_wo = getattr(state, "gitops_wo_id", None)
    non_gitops_workers = [wid for wid in worker_wos if wid != gitops_wo]

    pending_workers = [wid for wid in non_gitops_workers if wid not in completed_wos]
    if pending_workers:
        return Phase.DISPATCHING

    if completed_wos:
        int_wo = getattr(state, "integration_wo_id", None)
        if int_wo and int_wo in completed_wos:
            return Phase.FINAL_REVIEW
        return Phase.INTEGRATION_REVIEW

    if getattr(state, "plan_id", None):
        return Phase.AUTHORING

    return Phase.PLANNING


_TRANSIENT_PROVIDER_PHRASES = (
    "429",
    "too many requests",
    "rate limit",
    "reset after",
    "502",
    "503",
    "504",
    "overloaded",
    "service unavailable",
    "degraded function",
    "produced no output",
    "provider_no_output",
    "provider_timeout",
    "provider_rate_limited",
    "provider_unavailable",
    "connection reset",
    "connection aborted",
    "timed out",
)

_HARD_NON_TRANSIENT_PHRASES = (
    "budget_exhausted",
    "recovery attempts",
    "repair attempts",
    "exhausted",
    "deterministic policy halt",
    "human intervention required",
    "operator intervention required",
    "phase_oscillation_loop",
    "dispatch_no_executable_work",
    "work_order_registry_conflict",
    "registry conflict",
    "no_progress_loop",
    "daily usage",
    "daily limit",
    "insufficient_quota",
    "quota_exceeded",
    "exceeded your current quota",
    "credit limit",
    "billing",
    "prompt_exceeds_quota",
    "invalid_api_key",
    "unauthorized",
    "permanent_failure",
)


def classify_supervisor_outcome(
    state: RunState,
    result: AdvanceResult | str | None = None,
) -> SupervisorOutcome:
    """Classify the current supervisor boundary into one typed outcome."""
    from .attempts import FailureClass, classify_failure

    if state.phase in (Phase.COMPLETE, Phase.FAILED) or result in (
        AdvanceResult.COMPLETE,
        AdvanceResult.FAILED,
    ):
        return SupervisorOutcome.TERMINAL

    if result == AdvanceResult.WAITING_FOR_OPERATION:
        return SupervisorOutcome.WAIT_FOR_OPERATION

    err_text = str(getattr(state, "error", None) or "").strip()
    err_lower = err_text.lower()

    # Check structured failure codes first (leading CODE: prefix or registries)
    candidate_codes: list[str] = []
    if err_text and ":" in err_text:
        prefix = err_text.split(":", 1)[0].strip().split()[0].upper()
        if prefix.replace("_", "").isalnum():
            candidate_codes.append(prefix)
    for reg_map in (
        getattr(state, "blocker_registry", None) or {},
        getattr(state, "dispatch_failures", None) or {},
        getattr(state, "worker_blockers", None) or {},
    ):
        if isinstance(reg_map, dict):
            for rec in reg_map.values():
                if isinstance(rec, dict) and rec.get("active", True):
                    code = str(rec.get("failure_code") or rec.get("code") or "").strip().upper()
                    if code:
                        candidate_codes.append(code)

    classified_classes = [classify_failure(code) for code in candidate_codes if code]

    if (
        getattr(state, "budget_exhausted", False)
        or getattr(state, "global_turn_budget", 1) <= 0
        or FailureClass.BUDGET_EXHAUSTED in classified_classes
        or "budget_exhausted" in err_lower
    ):
        return SupervisorOutcome.BUDGET_EXHAUSTED

    if (
        state.phase in (Phase.WAITING_FOR_HUMAN, Phase.AWAITING_APPROVAL)
        or result == AdvanceResult.WAITING_FOR_HUMAN
        or FailureClass.HUMAN_APPROVAL_WAIT in classified_classes
    ):
        return SupervisorOutcome.WAIT_FOR_HUMAN

    if state.phase == Phase.BLOCKED or result == AdvanceResult.BLOCKED:
        if any(p in err_lower for p in _HARD_NON_TRANSIENT_PHRASES):
            return SupervisorOutcome.TERMINAL
        # Explicitly transient provider/daemon errors are eligible for bounded retry
        has_transient_code = (
            candidate_codes
            and candidate_codes[0] in (
                "TRANSIENT_PROVIDER_FAILURE",
                "DISPATCH_TIMEOUT",
                "PROVIDER_NO_OUTPUT",
                "PROVIDER_STREAM_INTERRUPTED",
                "PROVIDER_TIMEOUT",
                "PROVIDER_RATE_LIMITED",
                "PROVIDER_UNAVAILABLE",
                "DEPENDENCY_ERROR",
            )
        )
        if has_transient_code or any(p in err_lower for p in _TRANSIENT_PROVIDER_PHRASES):
            return SupervisorOutcome.RETRY_TRANSIENT
        if getattr(state, "verified_recovery_progress", False):
            return SupervisorOutcome.REPAIR_REQUIRED
        return SupervisorOutcome.TERMINAL

    if result == AdvanceResult.TRANSITIONED and state.phase in (
        Phase.ARCHITECT_REPAIR,
        Phase.ARCHITECT_RECOVERY_DECISION,
    ):
        return SupervisorOutcome.REPAIR_REQUIRED

    return SupervisorOutcome.WAIT_FOR_OPERATION

