"""Turn execution: dispatch, run driving, and the per-agent turn.

Split verbatim out of ``manager`` (same pattern as ``supervisor/``): the mixin
holds the method bodies unchanged and ``SessionManager`` composes it, so the
import surface of ``validators.kernel.daemon.manager`` is unchanged.

This module must not import ``manager`` at module scope - ``manager`` imports
this module. The four names owned by ``manager`` that the bodies need
(``_OPERATION_TERMINAL``, ``_ROLE_TO_PRIMARY_AGENT``,
``synthesize_bootstrap_planning``, ``_scaffold_protocol_citizenship``) are
imported inside the methods instead.

shortcut: shared manager-level helpers are imported per call; move them to a
constants module if a third consumer appears.
"""

from __future__ import annotations

import os
import random
import time
from datetime import datetime, timezone
from pathlib import Path
from threading import Event, Thread
from typing import Any
from uuid import uuid4

import yaml

from validators.clock import now as _now


class _TurnMixin:
    """Turn dispatch and execution, composed into ``SessionManager``."""

    def start_turn(self, session_id: str, prompt: str, **params: Any) -> dict[str, Any]:
        """Start a governed turn in a background runner without holding the manager lock."""
        from .manager import _ROLE_TO_PRIMARY_AGENT, synthesize_bootstrap_planning

        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("prompt is required")
        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                raise KeyError("unknown session")
            idem_key = params.get("idempotency_key")
            if isinstance(idem_key, str) and idem_key.strip():
                for rec in reversed(session.get("journal", [])):
                    if not isinstance(rec, dict) or not rec.get("operation_id"):
                        continue
                    meta = rec.get("metadata") if isinstance(rec.get("metadata"), dict) else {}
                    if meta.get("idempotency_key") == idem_key and str(rec.get("status") or "").upper() not in ("CANCELLED", "CANCELED"):
                        replay = dict(rec)
                        replay["_idempotent_replay"] = True
                        return replay
            wo_id = params.get("work_order_id")
            if wo_id and not params.get("role") and not params.get("agent_id"):
                ws_path = Path(session.get("workspace", "."))
                c_path = ws_path / ".sync" / "contracts" / f"{wo_id}.yaml"
                resolved_agent = None
                resolved_role = None
                if c_path.exists():
                    try:
                        c_data = yaml.safe_load(c_path.read_text(encoding="utf-8"))
                        if isinstance(c_data, dict):
                            resolved_agent = c_data.get("agent_id")
                            resolved_role = c_data.get("identity", {}).get("role")
                    except Exception:
                        pass
                if not resolved_agent:
                    for sub in ("ACTIVE", "BLOCKED", "COMPLETED"):
                        wo_file = ws_path / ".sync" / "work-orders" / sub / f"{wo_id}.yaml"
                        if wo_file.exists():
                            try:
                                wo_data = yaml.safe_load(wo_file.read_text(encoding="utf-8"))
                                if isinstance(wo_data, dict):
                                    assigned = wo_data.get("assigned_agents", [])
                                    if isinstance(assigned, list) and assigned:
                                        resolved_agent = str(assigned[0]).lower().strip()
                                        break
                            except Exception:
                                pass
                if resolved_agent:
                    params["agent_id"] = str(resolved_agent).lower().strip()
                    params["role"] = str(resolved_role).lower().strip() if resolved_role else self._canonical_role(resolved_agent)

            role_param = str(params.get("role") or params.get("agent_id") or session.get("agent") or "").lower().strip()
            if self._canonical_role(role_param) == "gitops" and params.get("work_order_id"):
                ws_path = Path(session["workspace"])
                if (ws_path / ".sync" / "work-orders").is_dir():
                    from validators.harness.d024_gate import D024Gate, D024ViolationError
                    d024_decision = D024Gate().evaluate_work_order(ws_path, str(params["work_order_id"]))
                    if not d024_decision.passed:
                        raise D024ViolationError(f"D024 QA Gate Blocked: {d024_decision.reason}")

            is_goal = bool(params.get("is_goal"))
            created_run_id = None
            if is_goal:
                if "role" not in params:
                    params["role"] = "architecture"
                if "agent_id" not in params:
                    params["agent_id"] = "claude"
                role_param = str(params["role"]).lower().strip()
                canonical_role = self._canonical_role(role_param)
                effective_agent = _ROLE_TO_PRIMARY_AGENT.get(
                    str(params.get("agent_id") or canonical_role).lower().strip(),
                    "claude",
                )
                ws_path = Path(session["workspace"])
                wo_rec, _ = synthesize_bootstrap_planning(
                    ws_path,
                    prompt,
                    wo_id=str(params.get("work_order_id")) if params.get("work_order_id") else None,
                    assigned_agent=effective_agent,
                )
                params["work_order_id"] = wo_rec["id"]

                existing_run_id = params.get("run_id")
                if not existing_run_id:
                    # S1 Wiring: register run with supervisor and launch background driver
                    created_run_id = f"run-{uuid4().hex[:8]}"
                    from .supervisor import Phase
                    # An operator-dispatched goal is the explicit bootstrap-mode
                    # approval: deterministic child-WO synthesis stays available
                    # for this run but is never triggered by an authoring failure.
                    run_state = self.supervisor.start_run(
                        created_run_id,
                        prompt,
                        ws_path,
                        session_id,
                        bootstrap_mode=bool(params.get("bootstrap_mode", True)),
                    )
                    run_state.planning_wo_id = wo_rec["id"]
                    self._active_runs[created_run_id] = run_state
                    stop_event = Event()
                    self._run_stop_events[created_run_id] = stop_event
                    params["run_id"] = created_run_id
                else:
                    params["run_id"] = existing_run_id
            elif "run_id" not in params:
                for r_id_cand, r_state in self._active_runs.items():
                    if getattr(r_state, "session_id", None) == session_id:
                        params["run_id"] = r_id_cand
                        break

            cancel_event, operation_id = self.begin_operation(
                session_id,
                "turn",
                {"prompt": prompt, **params},
                parent_operation_id=params.get("parent_operation_id"),
                work_order_id=params.get("work_order_id"),
                contract_scope=params.get("contract_scope"),
                role=params.get("role"),
                agent_id=params.get("agent_id"),
            )
            if created_run_id and created_run_id in self._active_runs:
                r_state = self._active_runs[created_run_id]
                r_state.planning_operation_id = operation_id
                r_state.phase = Phase.PLANNING
                driver_thread = Thread(
                    target=self._drive_run,
                    args=(created_run_id, self._run_stop_events[created_run_id]),
                    name=f"stackmind-supervisor-{created_run_id}",
                    daemon=True,
                )
                self._run_driver_threads[created_run_id] = driver_thread
                driver_thread.start()

            canonical_role = self._canonical_role(role_param or "architecture")
            agent_id_param = str(params.get("agent_id") or params.get("role") or canonical_role)
            self.events.publish(
                "turn.started",
                session_id,
                operation_id=operation_id,
                prompt=prompt,
                role=canonical_role,
                agent_id=agent_id_param,
                work_order_id=params.get("work_order_id"),
                run_id=created_run_id,
                attempt=params.get("attempt"),
                max_attempts=params.get("max_attempts"),
                retry=params.get("retry"),
                max_retries=params.get("max_retries"),
            )
            thread = Thread(
                target=self._run_turn,
                args=(session_id, operation_id, cancel_event, prompt),
                name=f"stackmind-turn-{operation_id}",
                daemon=True,
            )
            self._turn_threads[operation_id] = thread
            self._save()
        thread.start()
        turn_op = self.get_operation(operation_id)
        if created_run_id:
            turn_op["run_id"] = created_run_id
        return turn_op

    def execute_work_order(
        self, session_id: str, work_order_id: str, prompt: str | None = None, **params: Any
    ) -> dict[str, Any]:
        """Start a turn to execute an assigned work order via the AgentRunner harness."""
        p = prompt or f"Execute work order {work_order_id}"
        return self.start_turn(session_id, p, work_order_id=work_order_id, **params)

    def _reconcile_stopped_operations(self, session_id: str) -> bool:
        """Fail non-terminal turn operations whose worker thread is gone.

        The supervisor only waits on operations something is executing. A
        thread that died without recording a terminal status (unhandled
        ``BaseException``, killed thread, lost worker) would otherwise leave the
        run waiting forever, so the operation is failed with a specific reason
        and the run can progress to a terminal or recoverable state.
        """
        from .manager import _OPERATION_TERMINAL

        try:
            grace = float(os.environ.get("STALE_OPERATION_GRACE_SECONDS", "15"))
        except ValueError:
            grace = 15.0
        now = datetime.now(timezone.utc)
        stale: list[tuple[str, str]] = []
        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                return False
            for record in session.get("journal", []):
                if record.get("operation") != "turn":
                    continue
                if record.get("status") in _OPERATION_TERMINAL:
                    continue
                op_id = record.get("operation_id")
                if not op_id:
                    continue
                thread = self._turn_threads.get(op_id)
                if thread is not None and thread.is_alive():
                    continue
                try:
                    started = datetime.fromisoformat(str(record.get("started_at")))
                    age = (now - started).total_seconds()
                except (TypeError, ValueError):
                    age = grace
                # A turn registered but not yet started is still owned by a
                # live caller; only fail it once the grace period has passed.
                if age < grace:
                    continue
                stale.append((op_id, str(record.get("status") or "RUNNING")))

        for op_id, status in stale:
            reason = (
                f"Operation thread exited without a terminal state (status {status}); "
                "the provider turn produced no completion, error, timeout or cancellation"
            )
            try:
                self.complete_operation(
                    session_id,
                    op_id,
                    {"reason": reason, "error": reason, "status": "failed"},
                    status="FAILED",
                )
            except (KeyError, ValueError):
                continue
        return bool(stale)

    def _drive_run(
        self,
        run_id: str,
        stop_event: Event,
        max_wait_seconds: float | None = None,
    ) -> None:
        """Background driver loop continuously advancing the supervisor run until completion."""
        from .supervisor import AdvanceResult, Phase

        if max_wait_seconds is None:
            max_wait_seconds = float(os.environ.get("SUPERVISOR_OPERATION_TIMEOUT", 3600.0))

        state = self._active_runs.get(run_id)
        if not state:
            return
        ws = Path(state.workspace)
        waiting_operation_started_at: float | None = None

        try:
            while not stop_event.is_set() and state.phase not in (Phase.COMPLETE, Phase.FAILED):
                prev_phase = state.phase
                try:
                    result = self.supervisor.advance(state)
                except Exception as exc:
                    state.error = f"Supervisor advance exception: {exc}"
                    self.supervisor._transition(state, Phase.FAILED)
                    result = AdvanceResult.FAILED

                if state.phase != prev_phase:
                    waiting_operation_started_at = None
                    self.events.publish(
                        "run.phase",
                        state.session_id,
                        run_id=run_id,
                        phase=state.phase.value,
                        goal=state.product_goal,
                        error=state.error,
                    )
                    try:
                        self.supervisor.save_run_state(state, ws)
                    except Exception:
                        pass

                if result == AdvanceResult.WAITING_FOR_OPERATION:
                    # Never wait on an operation that nothing is executing. A
                    # worker thread that exited without recording a terminal
                    # status would otherwise hold the run open indefinitely.
                    if self._reconcile_stopped_operations(state.session_id):
                        continue

                    has_alive_threads = False
                    with self._lock:
                        has_alive_threads = any(t.is_alive() for t in self._turn_threads.values())

                    if has_alive_threads:
                        # As long as worker threads are actively executing, supervisor stays alive
                        # and never times out (vital for slow local quantized models).
                        waiting_operation_started_at = None
                        self._operation_event.wait(timeout=0.5)
                        self._operation_event.clear()
                        continue

                    # If timeout is disabled (max_wait_seconds <= 0), wait indefinitely for event
                    if max_wait_seconds <= 0:
                        self._operation_event.wait(timeout=0.5)
                        self._operation_event.clear()
                        continue

                    # No threads are alive; track whether an orphaned/stuck operation has timed out
                    now_mono = time.monotonic()
                    if waiting_operation_started_at is None:
                        waiting_operation_started_at = now_mono
                    elif now_mono - waiting_operation_started_at > max_wait_seconds:
                        state.error = (
                            f"Timed out waiting for operations in phase {state.phase.value} "
                            f"after {max_wait_seconds:.0f}s"
                        )
                        self.supervisor._transition(state, Phase.BLOCKED)
                        result = AdvanceResult.BLOCKED
                        try:
                            self.supervisor.save_run_state(state, ws)
                        except Exception:
                            pass
                        self.events.publish(
                            "run.blocked",
                            state.session_id,
                            run_id=run_id,
                            phase=state.phase.value,
                            error=state.error,
                        )
                        break

                    self._operation_event.wait(timeout=0.2)
                    self._operation_event.clear()
                    continue
                if (result in (AdvanceResult.BLOCKED, AdvanceResult.WAITING_FOR_HUMAN) or state.phase in (Phase.BLOCKED, Phase.WAITING_FOR_HUMAN)):
                    from .supervisor.models import SupervisorOutcome, classify_supervisor_outcome

                    outcome = classify_supervisor_outcome(state, result)
                    state.last_outcome = outcome.value
                    current_fp = self._compute_resume_fingerprint(state, ws)
                    prev_fp = getattr(state, "last_auto_resume_fingerprint", None)
                    auto_resumes = getattr(state, "auto_resumes_used", 0)
                    max_auto_resumes = int(os.environ.get("STACKMIND_MAX_AUTO_RESUMES", 20))
                    unchanged_resumes = getattr(state, "unchanged_transient_resumes", 0)
                    max_transient_unchanged = int(os.environ.get("STACKMIND_MAX_TRANSIENT_AUTO_RESUMES", 2))

                    # Never auto-resume WAITING_FOR_HUMAN, AWAITING_APPROVAL, BUDGET_EXHAUSTED, or TERMINAL.
                    # Only bounded RETRY_TRANSIENT (provider/daemon) or verified-progress REPAIR_REQUIRED
                    # may auto-resume autonomously.
                    can_resume = False
                    if (
                        not stop_event.is_set()
                        and state.phase not in (Phase.WAITING_FOR_HUMAN, Phase.AWAITING_APPROVAL, Phase.COMPLETE, Phase.FAILED)
                        and not getattr(state, "budget_exhausted", False)
                        and getattr(state, "global_turn_budget", 1) > 0
                        and auto_resumes < max_auto_resumes
                    ):
                        if outcome == SupervisorOutcome.RETRY_TRANSIENT:
                            can_resume = (current_fp != prev_fp) or (unchanged_resumes < max_transient_unchanged)
                        elif outcome == SupervisorOutcome.REPAIR_REQUIRED and getattr(state, "verified_recovery_progress", False):
                            can_resume = True

                    if can_resume:
                        state.auto_resumes_used = auto_resumes + 1
                        state.unchanged_transient_resumes = (unchanged_resumes + 1) if current_fp == prev_fp else 0
                        if outcome == SupervisorOutcome.REPAIR_REQUIRED:
                            state.verified_recovery_progress = False
                        state.last_auto_resume_fingerprint = current_fp
                        prev_err = state.error or state.phase.value
                        base_backoff = min(1.0 * (2 ** auto_resumes), 30.0)
                        backoff = base_backoff + random.uniform(0.0, min(1.0, base_backoff * 0.25))
                        time.sleep(backoff)

                        # Autonomous self-healing actions on workspace
                        try:
                            from validators.kernel.work_order_ops import heal_work_order_graph
                            heal_work_order_graph(ws)
                        except Exception:
                            pass
                        try:
                            from cli.init import ensure_canonical_tree, ensure_workspace_protocol_scaffolding
                            ensure_workspace_protocol_scaffolding(ws)
                            ensure_canonical_tree(ws)
                        except Exception:
                            pass
                        try:
                            from .authoring import reconcile_active_work_orders_with_plan
                            reconcile_active_work_orders_with_plan(ws)
                        except Exception:
                            pass

                        state.contention_count = 0
                        state.exit_code = 0

                        session = self._sessions.get(state.session_id) or {}
                        if session.get("state") in {"PAUSED", "WAITING", "CANCELLED", "BLOCKED", "FAILED"}:
                            session["state"] = "RUNNING"
                            session["updated_at"] = _now()

                        target_phase = self._prepare_run_for_resume(
                            state, session, ws, preserve_counters=True
                        )
                        state.last_auto_resume_fingerprint = self._compute_resume_fingerprint(state, ws)
                        state._terminal_blocked_emitted_key = None
                        self.events.publish(
                            "run.auto_resumed",
                            state.session_id,
                            run_id=run_id,
                            phase=state.phase.value,
                            outcome=outcome.value,
                            previous_error=prev_err,
                            attempt=state.auto_resumes_used,
                            max_attempts=max_auto_resumes,
                            fingerprint=current_fp[:12],
                        )
                        try:
                            self.supervisor.save_run_state(state, ws)
                        except Exception:
                            pass
                        continue
                    term_key = (state.phase.value, outcome.value, current_fp)
                    if getattr(state, "_terminal_blocked_emitted_key", None) != term_key:
                        state._terminal_blocked_emitted_key = term_key
                        self.events.publish(
                            "run.blocked_terminal",
                            state.session_id,
                            run_id=run_id,
                            phase=state.phase.value,
                            outcome=outcome.value,
                            reason=f"Halted cleanly with outcome {outcome.value}",
                            error=state.error,
                            fingerprint=current_fp[:12],
                        )

                    # Halt cleanly on terminal BLOCKED or WAITING_FOR_HUMAN once unchanged,
                    # hard-limited, or auto-resume budget exhausted (resume_run spawns a fresh driver).
                    if (
                        result in (AdvanceResult.BLOCKED, AdvanceResult.WAITING_FOR_HUMAN)
                        or state.phase in (Phase.BLOCKED, Phase.WAITING_FOR_HUMAN)
                    ):
                        try:
                            self.supervisor.save_run_state(state, ws)
                        except Exception:
                            pass
                        break

                if result in (AdvanceResult.COMPLETE, AdvanceResult.FAILED, AdvanceResult.BLOCKED):
                    if (
                        result == AdvanceResult.COMPLETE
                        and state.phase == Phase.COMPLETE
                        and not getattr(state, "delivery_status_delivered", False)
                    ):
                        state.delivery_status_delivered = True
                        try:
                            try:
                                self.supervisor._ensure_release_documentation(ws, state)
                            except Exception:
                                pass
                            delivery_prompt = self.supervisor.format_delivery_status_prompt(state)
                            op = self.start_turn(
                                state.session_id,
                                delivery_prompt,
                                role="architecture",
                                agent_id="claude",
                                is_delivery_status=True,
                                run_id=run_id,
                            )
                            op_id = op.get("operation_id")
                            if op_id:
                                state.delivery_status_operation_id = op_id
                                while not stop_event.is_set():
                                    try:
                                        op_rec = self.get_operation(op_id)
                                    except Exception:
                                        op_rec = {}
                                    st = str(op_rec.get("status", "")).upper()
                                    if st in ("COMPLETED", "FAILED", "BLOCKED", "CANCELLED"):
                                        res = op_rec.get("result") or {}
                                        state.delivery_status_summary = (
                                            res.get("summary") or res.get("report_markdown")
                                        )
                                        if not state.delivery_status_summary:
                                            try:
                                                state.delivery_status_summary = self.supervisor.generate_delivery_status_report(state)
                                            except Exception:
                                                pass
                                        break
                                    self._operation_event.wait(timeout=0.5)
                                    self._operation_event.clear()
                        except Exception:
                            try:
                                state.delivery_status_summary = self.supervisor.generate_delivery_status_report(state)
                            except Exception:
                                pass
                    try:
                        self.supervisor.save_run_state(state, ws)
                    except Exception:
                        pass
                    self.events.publish(
                        f"run.{state.phase.value.lower()}",
                        state.session_id,
                        run_id=run_id,
                        phase=state.phase.value,
                        error=state.error,
                        delivery_status_summary=state.delivery_status_summary,
                    )
                    break
        finally:
            stop_event.set()
            terminal_session_state = {
                Phase.FAILED: "FAILED",
                Phase.BLOCKED: "BLOCKED",
                Phase.WAITING_FOR_HUMAN: "WAITING",
            }.get(state.phase)
            if terminal_session_state:
                with self._lock:
                    session = self._sessions.get(state.session_id)
                    if session and session.get("state") != terminal_session_state:
                        try:
                            self._set_state(
                                state.session_id,
                                terminal_session_state,
                                f"session.{terminal_session_state.lower()}",
                                allow_terminal=True,
                            )
                        except Exception:
                            pass

    def _run_turn(
        self, session_id: str, operation_id: str, cancel_event: Event, prompt: str
    ) -> None:
        """Run outside the manager lock; terminal state is resolved under it."""
        from .manager import _ROLE_TO_PRIMARY_AGENT, _scaffold_protocol_citizenship

        with self._lock:
            session = self._sessions[session_id]
            workspace = str(session["workspace"])
            _, op_rec = self._operation(operation_id)
            raw_agent = str(op_rec.get("agent_id") or op_rec.get("role") or session.get("agent") or "claude").lower().strip()
            agent = _ROLE_TO_PRIMARY_AGENT.get(raw_agent, raw_agent)
            op_role = op_rec.get("role") or self._canonical_role(agent)
        tool_name = "harness.run_once"
        self.events.tool_call(
            session_id, tool_name, operation_id, {"prompt": prompt}, operation_id,
            role=op_role, agent_id=agent,
        )
        acquired_slot = False
        try:
            while not cancel_event.is_set():
                if self.concurrency_limiter.acquire(agent, operation_id, timeout=0.1):
                    acquired_slot = True
                    break

            if cancel_event.is_set() or not acquired_slot:
                self.complete_operation(
                    session_id,
                    operation_id,
                    {"reason": "Operation cancelled while queued for concurrency slot"},
                    status="CANCELLED",
                )
                return

            ws_path = Path(workspace)
            _scaffold_protocol_citizenship(ws_path, agent)
            runner = self._runner_factory(workspace, agent)
            runner.on_token = lambda text: self.events.publish("token.delta", session_id, delta=text, operation_id=operation_id)
            runner.on_tool_call = lambda name, args, call_id=None: self.events.tool_call(
                session_id, name, call_id or f"call-{uuid4().hex[:8]}", args, operation_id,
                role=op_role, agent_id=agent,
            )
            runner.on_tool_result = lambda name, call_id, status, res=None, err=None: self.events.tool_result(
                session_id, name, call_id, status, operation_id=operation_id,
                result=res, error=err, role=op_role, agent_id=agent,
            )
            runner.on_thinking = lambda think_text: self.events.publish(
                "reasoning.delta", session_id, text=think_text, operation_id=operation_id,
                role=op_role, agent_id=agent,
            )
            runner.on_usage = lambda usage: self.events.publish(
                "token.usage", session_id,
                prompt_tokens=getattr(usage, "prompt_tokens", 0),
                completion_tokens=getattr(usage, "completion_tokens", 0),
                total_tokens=getattr(usage, "total_tokens", 0),
                operation_id=operation_id,
                role=op_role, agent_id=agent,
            )
            with self._lock:
                try:
                    _, op_rec = self._operation(operation_id)
                    b_id = getattr(runner, "backend_id", None)
                    if isinstance(b_id, str) and b_id != "echo":
                        op_rec["backend_id"] = b_id
                    b_mod = getattr(runner, "backend_model", None)
                    if isinstance(b_mod, str) and b_mod != "stackmind-echo-v1":
                        op_rec["model"] = b_mod
                except KeyError:
                    pass
            wo_id_param = op_rec.get("work_order_id")
            is_authoring_param = bool(op_rec.get("metadata", {}).get("is_authoring"))
            is_delivery_status_param = bool(op_rec.get("metadata", {}).get("is_delivery_status"))
            is_final_review_param = bool(op_rec.get("metadata", {}).get("is_final_review"))
            is_qa_review_param = bool(op_rec.get("metadata", {}).get("is_qa_review"))
            final_review_path_param = op_rec.get("metadata", {}).get("final_review_path")
            session_history: list[dict[str, str]] = []
            if not wo_id_param and not is_authoring_param and not is_qa_review_param:
                # Conversational / ad-hoc turn: inherit chat history
                client_hist = (op_rec.get("metadata") or {}).get("chat_history") or (op_rec.get("metadata") or {}).get("session_history")
                if isinstance(client_hist, list) and client_hist:
                    for h in client_hist:
                        if isinstance(h, dict) and "role" in h and "content" in h:
                            h_content = str(h["content"]).strip()
                            if h_content and not h_content.startswith(":"):
                                if not (h_content.startswith(("✗ ", "⊘ ", "[ERROR]", "Operation failed:")) or "Add usage credits" in h_content):
                                    session_history.append({"role": str(h["role"]).lower(), "content": h_content})
                else:
                    with self._lock:
                        for r in session.get("journal", []):
                            if r.get("operation_id") == operation_id:
                                continue
                            if r.get("operation") == "turn" and not r.get("work_order_id") and not (r.get("metadata") or {}).get("is_authoring"):
                                u_p = (r.get("metadata") or {}).get("prompt") or r.get("prompt")
                                res = r.get("result") or {}
                                a_r = res.get("summary") or res.get("report_markdown")
                                if u_p and a_r and isinstance(a_r, str) and a_r.strip():
                                    u_clean = str(u_p).strip()
                                    a_clean = str(a_r).strip()
                                    if not u_clean.startswith(":") and not (a_clean.startswith(("✗ ", "⊘ ", "[ERROR]", "Operation failed:")) or "Add usage credits" in a_clean):
                                        session_history.append({"role": "user", "content": u_clean})
                                        session_history.append({"role": "assistant", "content": a_clean})
            elif wo_id_param:
                # Governed work order turn: isolate context to prevent cross-role/cross-WO contamination
                client_hist = (op_rec.get("metadata") or {}).get("chat_history") or (op_rec.get("metadata") or {}).get("session_history")
                if isinstance(client_hist, list) and client_hist:
                    for h in client_hist:
                        if isinstance(h, dict) and str(h.get("work_order_id", "")) == str(wo_id_param):
                            h_content = str(h.get("content", "")).strip()
                            if h_content and not h_content.startswith(":"):
                                session_history.append({"role": str(h.get("role", "user")).lower(), "content": h_content})

            if len(session_history) > 12:
                session_history = session_history[-12:]
            try:
                result = runner.run_once(
                    cancel_event=cancel_event,
                    operation_id=operation_id,
                    prompt=prompt,
                    work_order_id=wo_id_param,
                    is_authoring=is_authoring_param,
                    is_delivery_status=is_delivery_status_param,
                    is_final_review=is_final_review_param,
                    is_qa_review=is_qa_review_param,
                    final_review_path=final_review_path_param,
                    session_history=session_history,
                )
            except TypeError:
                try:
                    result = runner.run_once(
                        cancel_event=cancel_event,
                        operation_id=operation_id,
                        prompt=prompt,
                        work_order_id=wo_id_param,
                    )
                except TypeError:
                    try:
                        result = runner.run_once(cancel_event=cancel_event, operation_id=operation_id, prompt=prompt)
                    except TypeError:
                        result = runner.run_once(cancel_event=cancel_event, operation_id=operation_id)
            b_id = getattr(runner, "backend_id", None)
            b_mod = getattr(runner, "backend_model", None)
            res_meta = getattr(result, "meta", None) or {}
            res_payload = getattr(result, "payload", None) or {}
            res_reason = getattr(result, "reason", None) or res_payload.get("reason")
            res_status = getattr(result, "status", None) or res_payload.get("status") or "completed"
            blocker_list = res_meta.get("blockers") or res_payload.get("blockers") or ([res_reason] if res_reason else [])
            if res_status in {"completed", "idle"} and not res_reason and not blocker_list:
                computed_err = None
            else:
                computed_err = (
                    res_reason
                    or ("; ".join(str(b) for b in blocker_list) if blocker_list else None)
                    or (res_status if str(res_status).lower() not in {"completed", "idle"} else None)
                )
            summary_text = (
                res_meta.get("summary")
                or res_payload.get("summary")
                or res_meta.get("report_markdown")
                or res_payload.get("report_markdown")
            )
            report_text = (
                res_meta.get("report_markdown")
                or res_payload.get("report_markdown")
                or summary_text
            )
            result_data = {
                "status": res_status,
                "persisted": getattr(result, "persisted", False),
                "task_id": getattr(result, "task_id", None),
                "reason": res_reason,
                "error": computed_err,
                "report_path": str(result.report_path) if getattr(result, "report_path", None) else None,
                "summary": summary_text,
                "report_markdown": report_text,
                "blockers": blocker_list,
                "backend_id": b_id if isinstance(b_id, str) else None,
                "model": b_mod if isinstance(b_mod, str) else None,
            }
            if res_meta.get("thinking"):
                result_data["thinking"] = res_meta.get("thinking")
            # Durable worker-blocker evidence packet (failure_code, observed files…)
            failure_packet = res_meta.get("failure")
            if isinstance(failure_packet, dict) and failure_packet.get("failure_code"):
                result_data["failure"] = failure_packet
                result_data["failure_code"] = failure_packet.get("failure_code")
            # Execution telemetry for supervisor acceptance checks (QA evidence).
            # Keys are attached only when the runner actually reported them so
            # legacy/mock runners without telemetry keep legacy semantics.
            if "commands_audit" in res_meta:
                result_data["commands_audit"] = res_meta.get("commands_audit") or []
            if "tool_calls_audit" in res_meta:
                result_data["tool_calls_audit"] = res_meta.get("tool_calls_audit") or []
            if "scope_evidence" in res_meta:
                result_data["scope_evidence"] = res_meta.get("scope_evidence")
            if "verification_evidence" in res_meta:
                result_data["verification_evidence"] = res_meta.get("verification_evidence")
            if res_meta.get("blocker_details"):
                result_data["blocker_details"] = res_meta.get("blocker_details")
            if "execution_profile" in res_meta:
                result_data["execution_profile"] = res_meta.get("execution_profile")
            if "telemetry" in res_meta:
                result_data["telemetry"] = res_meta.get("telemetry")
                self.events.publish(
                    "cycle.telemetry",
                    session_id,
                    operation_id=operation_id,
                    role=op_role,
                    agent_id=agent,
                    telemetry=res_meta.get("telemetry"),
                    execution_profile=res_meta.get("execution_profile"),
                )
            if res_status == "cancelled" or cancel_event.is_set():
                self.events.tool_result(
                    session_id, tool_name, operation_id, "cancelled", operation_id=operation_id,
                    role=op_role, agent_id=agent,
                )
                self.complete_operation(session_id, operation_id, result_data, status="CANCELLED")
            elif res_status in {"completed", "idle"}:
                # Check if this was a Turn 1 planning turn that generated a valid PLAN.md
                is_goal_turn = bool((op_rec.get("metadata") or {}).get("is_goal"))
                is_authoring_turn = bool((op_rec.get("metadata") or {}).get("is_authoring"))
                plan_repair_turn = bool((op_rec.get("metadata") or {}).get("plan_repair_attempt"))
                from validators.harness.plan import resolve_playbook_file
                plan_file = resolve_playbook_file(ws_path, "PLAN.md")
                mod_files = [str(f).replace("\\", "/").strip().lstrip("/") for f in (res_meta.get("modified_files") or [])]
                plan_written_this_turn = any(f.endswith("PLAN.md") or "playbook" in f for f in mod_files)
                if (is_goal_turn or plan_written_this_turn) and (not is_authoring_turn or plan_repair_turn) and plan_file.is_file():
                    try:
                        from validators.harness.plan import validate_plan_structure, parse_plan
                        plan_content = plan_file.read_text(encoding="utf-8")
                        is_valid, _ = validate_plan_structure(plan_content)
                        if is_valid:
                            parsed_plan = parse_plan(plan_content, project_path=ws_path)
                            from .authoring import determine_assigned_agent, extract_deliverable_spec
                            from validators.harness.authoring_readiness import _wo_matches_milestone, _parse_wo_index

                            # Harmonize with existing active work orders authored by Architect (e.g. via LLM batch write)
                            active_dir = ws_path / ".sync" / "work-orders" / "ACTIVE"
                            existing_active_wos: list[dict[str, Any]] = []
                            if active_dir.is_dir():
                                for f in sorted(active_dir.glob("*.yaml")):
                                    try:
                                        data = yaml.safe_load(f.read_text(encoding="utf-8"))
                                        if isinstance(data, dict) and data.get("id"):
                                            st = str(data.get("status", "")).upper()
                                            wo_id_str = str(data.get("id", "")).upper()
                                            op_wo_id = str(op_rec.get("work_order_id") or "").upper()
                                            if (
                                                st not in ("CANCELLED", "CANCELED")
                                                and wo_id_str != "WO-000"
                                                and (not op_wo_id or wo_id_str != op_wo_id)
                                            ):
                                                existing_active_wos.append(data)
                                    except Exception:
                                        pass

                            all_taken_indices: set[int] = set()
                            for sub in ("COMPLETED", "BLOCKED"):
                                d = ws_path / ".sync" / "work-orders" / sub
                                if d.is_dir():
                                    for f in d.glob("*.yaml"):
                                        idx_val = _parse_wo_index(f.stem)
                                        if idx_val:
                                            all_taken_indices.add(idx_val)
                            for w in existing_active_wos:
                                idx_val = _parse_wo_index(str(w.get("id", "")))
                                if idx_val:
                                    all_taken_indices.add(idx_val)

                            def _get_next_free_wo_id(current_free: int) -> tuple[str, int]:
                                while current_free in all_taken_indices:
                                    current_free += 1
                                all_taken_indices.add(current_free)
                                return f"WO-{current_free:03d}", current_free + 1

                            claimed_wo_ids: set[str] = set()
                            proposed_wos = []
                            allocated_idx = 1
                            for offset, m in enumerate(parsed_plan.milestones):
                                # Check if an existing active work order authored by the architect matches this milestone
                                m_ref = m.to_dict() if hasattr(m, "to_dict") else m
                                matched_wo = next(
                                    (
                                        w for w in existing_active_wos
                                        if str(w.get("id")) not in claimed_wo_ids and _wo_matches_milestone(w, m_ref)
                                    ),
                                    None
                                )
                                if matched_wo is not None:
                                    wo_id = str(matched_wo["id"])
                                    claimed_wo_ids.add(wo_id)
                                    agent_id = (matched_wo.get("assigned_agents") or ["codex"])[0]
                                    deliv = matched_wo.get("deliverable") or extract_deliverable_spec(m.title, m.tasks, agent_id, stack=parsed_plan.tech_stack, project_path=ws_path)
                                    prev_id = proposed_wos[-1]["id"] if proposed_wos else None
                                    deps = matched_wo.get("dependencies") or ([prev_id] if prev_id else [])
                                    proposed_wos.append({
                                        "id": wo_id,
                                        "title": matched_wo.get("title") or m.title,
                                        "type": matched_wo.get("type", "FEATURE"),
                                        "priority": matched_wo.get("priority", "P1" if offset > 0 else "P0"),
                                        "assigned_agents": matched_wo.get("assigned_agents") or [agent_id],
                                        "dependencies": deps,
                                        "deliverable": deliv,
                                        "description": matched_wo.get("description") or ("\n".join(m.tasks) if m.tasks else m.title),
                                        "milestone_id": matched_wo.get("milestone_id") or m.id,
                                    })
                                else:
                                    wo_id, allocated_idx = _get_next_free_wo_id(allocated_idx)
                                    agent_id, role = determine_assigned_agent(m.title, m.tasks, agent_hint=m.agent)
                                    deliv = extract_deliverable_spec(m.title, m.tasks, role, stack=parsed_plan.tech_stack, project_path=ws_path)
                                    prev_id = proposed_wos[-1]["id"] if proposed_wos else None
                                    proposed_wos.append({
                                        "id": wo_id,
                                        "title": m.title,
                                        "type": "FEATURE",
                                        "priority": "P1" if offset > 0 else "P0",
                                        "assigned_agents": [agent_id],
                                        "dependencies": [prev_id] if prev_id else [],
                                        "deliverable": deliv,
                                        "description": "\n".join(m.tasks) if m.tasks else m.title,
                                        "milestone_id": m.id,
                                    })
                            plan_meta = {
                                "work_orders": proposed_wos,
                                "plan_structure": parsed_plan.to_dict(),
                                "prompt": prompt,
                                "operation_id": operation_id,
                                "is_goal": True,
                                "work_order_id": op_rec.get("work_order_id"),
                            }
                            existing_plans = self.list_plans(session_id)
                            if existing_plans and str(existing_plans[-1].get("state", "")).upper() == "REJECTED":
                                plan_id = existing_plans[-1].get("plan_id")
                            else:
                                plan_id = self.get_next_plan_id(session_id)

                            self.propose_plan(
                                session_id=session_id,
                                plan_id=plan_id,
                                title=parsed_plan.title or f"Plan for: {prompt[:60]}",
                                content=plan_content,
                                metadata=plan_meta,
                            )
                    except Exception as plan_exc:
                        self.events.publish(
                            "plan.proposal_from_artifact_failed",
                            session_id,
                            operation_id=operation_id,
                            plan_path=str(plan_file),
                            error=str(plan_exc),
                        )

                # Selectively trigger incremental knowledge graph update if code files were modified
                try:
                    obs = res_meta.get("observed_changes", {})
                    changed_files = list(
                        set(obs.get("added", []))
                        | set(obs.get("modified", []))
                        | set(obs.get("deleted", []))
                    )
                    if not changed_files and res_meta.get("modified_files"):
                        changed_files = list(res_meta.get("modified_files"))
                    code_changes = [
                        str(f).replace("\\", "/").strip().lstrip("/")
                        for f in changed_files
                        if not str(f).replace("\\", "/").strip().lstrip("/").startswith((".sync", ".git"))
                    ]
                    if code_changes:
                        from validators.knowledge.compiler.incremental import incremental_update
                        incremental_update(ws_path, agent=agent, changed_paths=tuple(code_changes))
                except Exception:
                    pass

                self.events.tool_result(
                    session_id, tool_name, operation_id, "success", operation_id=operation_id,
                    result=result_data, role=op_role, agent_id=agent,
                )
                self.complete_operation(session_id, operation_id, result_data)

                # Autonomous Multi-Agent Dispatch: only the coordinator/architect
                # may spawn new goals or delegated tasks; workers cannot self-delegate.
                is_coordinator = (
                    op_role in ("architecture", "supervisor")
                    or str(agent or "").lower().strip() == "claude"
                ) and not op_rec.get("delegated_from")
                triggered_goal = res_meta.get("triggered_goal") or res_payload.get("triggered_goal")
                delegated_tasks = res_meta.get("delegated_tasks") or res_payload.get("delegated_tasks") or []
                if isinstance(delegated_tasks, dict):
                    delegated_tasks = [delegated_tasks]
                if not is_coordinator and (triggered_goal or delegated_tasks):
                    self.events.publish(
                        "delegation.rejected",
                        session_id,
                        operation_id=operation_id,
                        role=op_role,
                        agent_id=agent,
                        reason="Workers cannot delegate tasks outside their own work order without coordinator approval",
                    )
                    triggered_goal = None
                    delegated_tasks = []
                if triggered_goal and isinstance(triggered_goal, dict):
                    goal_text = str(triggered_goal.get("goal") or "").strip()
                    if not goal_text:
                        goal_text = "Deliver approved work orders"
                    self.events.publish(
                        "goal.auto_triggered",
                        session_id,
                        goal=goal_text,
                        parent_operation_id=operation_id,
                        triggered_by=agent,
                    )
                    try:
                        self.start_turn(session_id, f":goal {goal_text}", is_goal=True)
                    except Exception as e:
                        self.events.publish("error", session_id, message=f"Failed to auto-trigger goal: {e}")

                for d_task in delegated_tasks:
                    if isinstance(d_task, dict) and d_task.get("agent") and d_task.get("instructions"):
                        target_agent = str(d_task["agent"]).lower().strip()
                        target_role = str(d_task.get("role") or self._canonical_role(target_agent))
                        target_instr = str(d_task["instructions"]).strip()
                        target_files = d_task.get("target_files") or []
                        target_wo_id = d_task.get("work_order_id")
                        self.events.publish(
                            "task.auto_delegated",
                            session_id,
                            agent_id=target_agent,
                            role=target_role,
                            instructions=target_instr,
                            target_files=target_files,
                            work_order_id=target_wo_id,
                            parent_operation_id=operation_id,
                        )
                        files_str = "\n".join(f"- {f}" for f in target_files) if target_files else ""
                        worker_prompt = (
                            f"{target_instr}\n\nTarget files:\n{files_str}\n\nNote: When authoring files, invoke write_file with path and content."
                            if files_str
                            else target_instr
                        )
                        # Ensure target files are explicitly authorized in the agent's contract
                        delegated_scope = None
                        if target_files:
                            ws_path = Path(session["workspace"])
                            agent_contract_file = ws_path / ".sync" / "agents" / f"{target_agent}.contract.yaml"
                            if agent_contract_file.is_file():
                                try:
                                    c_data = yaml.safe_load(agent_contract_file.read_text(encoding="utf-8"))
                                    if isinstance(c_data, dict) and "scope" in c_data:
                                        s_allow = c_data["scope"].setdefault("allow", [])
                                        existing_mods = {r.get("module") for r in s_allow if isinstance(r, dict)}
                                        c_updated = False
                                        for tf in target_files:
                                            norm_tf = str(tf).replace("\\", "/").strip().lstrip("/")
                                            if norm_tf not in existing_mods:
                                                s_allow.append({"module": norm_tf})
                                                c_updated = True
                                        c_budget = c_data.setdefault("budget", {})
                                        needed_budget = max(int(c_budget.get("max_files_touched") or 5), len(target_files) + 5)
                                        if c_budget.get("max_files_touched") != needed_budget:
                                            c_budget["max_files_touched"] = needed_budget
                                            c_updated = True
                                        if c_updated:
                                            agent_contract_file.write_text(yaml.safe_dump(c_data, sort_keys=False), encoding="utf-8")
                                except Exception:
                                    pass
                            if not target_wo_id:
                                delegated_scope = {
                                    "allow": [{"module": str(f).replace("\\", "/").strip().lstrip("/")} for f in target_files],
                                    "write": "read-write",
                                }
                        try:
                            self.start_turn(
                                session_id,
                                worker_prompt,
                                role=target_role,
                                agent_id=target_agent,
                                delegated_from=operation_id,
                                contract_scope=delegated_scope,
                                work_order_id=target_wo_id,
                            )
                        except Exception as e:
                            self.events.publish("error", session_id, message=f"Failed to auto-dispatch delegated task: {e}")
            elif res_status == "blocked":
                err_text = str(computed_err or "")
                wo_id_str = str(op_rec.get("work_order_id") or "")
                is_plan_gate_failure = (
                    ("PLAN.md" in err_text or wo_id_str == "WO-000")
                    and any(k in err_text.lower() for k in ("verification gate failed", "declared deliverable", "without authoring", "not added or modified"))
                )
                retry_count = int((op_rec.get("metadata") or {}).get("plan_repair_attempt", 0))
                is_wo_gate_failure = (
                    any(k in err_text.lower() for k in ("work-orders", "contracts", "index.yaml"))
                    and any(k in err_text.lower() for k in ("staged stackmind validate failed", "authoring validation failed", "schema error", "is not one of"))
                )
                wo_retry_count = int((op_rec.get("metadata") or {}).get("wo_repair_attempt", 0))
                if is_plan_gate_failure and retry_count < 2:
                    self.events.publish(
                        "plan.auto_repair_requested",
                        session_id,
                        attempt=retry_count + 1,
                        errors=computed_err,
                        operation_id=operation_id,
                    )
                    try:
                        repair_plan_path = plan_file.relative_to(ws_path).as_posix()
                    except ValueError:
                        repair_plan_path = "PLAN.md"
                    repair_prompt = (
                        "Repair the rejected project plan using the original goal and constraints from the "
                        "planning task. The staged change was rejected for these exact reasons:\n"
                        f"{computed_err}\n\n"
                        f"Write only the canonical plan file at `{repair_plan_path}`. Do not edit, replace, "
                        "or re-create any existing work order, contract, INDEX.yaml, or other `.sync` file; "
                        "WO-000 is planning input and must remain unchanged. Preserve the requested scope and "
                        "explicit constraints. Do not add irrelevant architecture sections (for example a "
                        "frontend for a CLI project). Include an architecture summary and actionable, ordered "
                        "milestones with concrete deliverables and acceptance checks. Then finish the planning "
                        "turn so the Harness can validate the canonical plan artifact."
                    )
                    self.complete_operation(session_id, operation_id, result_data, status="BLOCKED")
                    self.events.tool_result(
                        session_id, tool_name, operation_id, "blocked", operation_id=operation_id,
                        result=result_data, role=op_role, agent_id=agent,
                    )
                    try:
                        self.start_turn(
                            session_id,
                            repair_prompt,
                            role=op_role,
                            agent_id=agent,
                            is_authoring=True,
                            plan_repair_attempt=retry_count + 1,
                        )
                        for r in self._active_runs.values():
                            if getattr(r, "session_id", None) == session_id:
                                r.plan_repair_attempt = retry_count + 1
                                break
                        return
                    except Exception as repair_exc:
                        self.events.publish("error", session_id, message=f"Failed to auto-revert plan to architect: {repair_exc}")
                        return
                elif is_wo_gate_failure and wo_retry_count < 2:
                    has_supervisor = any(
                        getattr(r, "session_id", None) == session_id
                        for r in self._active_runs.values()
                    )
                    if not has_supervisor:
                        self.events.publish(
                            "work_order.auto_repair_requested",
                            session_id,
                            attempt=wo_retry_count + 1,
                            errors=computed_err,
                            operation_id=operation_id,
                        )
                        wo_repair_prompt = (
                            f"CRITICAL ARCHITECTURE INSTRUCTION: Your authored Work Order, Contract, or Index YAML was REJECTED by StackMind runtime validation with the following errors:\n"
                            f"{computed_err}\n\n"
                            f"Please immediately repair and re-author the offending YAML file(s) in .sync/work-orders/ or .sync/contracts/ using write_file conforming to StackMind schemas:\n"
                            f"1. Allowed 'type' enums for Work Orders and INDEX.yaml:\n"
                            f"   ['PHASE', 'FEATURE', 'BUGFIX', 'HOTFIX', 'REFACTOR', 'RESEARCH', 'AUDIT', 'VALIDATION', 'FIX']\n"
                            f"   *GUIDANCE: For QA/verification tasks, declare type: 'VALIDATION' (NEVER 'QA' or 'TEST'). QA is an assigned agent/role, not a work-order type.*\n"
                            f"2. Allowed 'deliverable.type' enums for Work Orders:\n"
                            f"   ['code', 'doc', 'config', 'module']\n"
                            f"   *GUIDANCE: For test suites use deliverable.type: 'code' (with path under tests/); for reviews/reports use deliverable.type: 'doc'.*\n"
                            f"3. Priorities and Statuses:\n"
                            f"   - priority must be 'P0', 'P1', 'P2', or 'P3'\n"
                            f"   - status must be 'ACTIVE', 'PENDING', 'READY', 'BLOCKED', or 'COMPLETED'\n"
                            f"4. Dependencies: list of existing WO IDs, e.g. ['WO-001'] or []\n"
                            f"5. All entries in .sync/work-orders/INDEX.yaml must match the corresponding .sync/work-orders/ACTIVE/<WO-ID>.yaml files.\n\n"
                            f"Re-author the valid YAML file(s) now."
                        )
                        self.complete_operation(session_id, operation_id, result_data, status="BLOCKED")
                        self.events.tool_result(
                            session_id, tool_name, operation_id, "blocked", operation_id=operation_id,
                            result=result_data, role=op_role, agent_id=agent,
                        )
                        try:
                            self.start_turn(
                                session_id,
                                wo_repair_prompt,
                                role="architecture",
                                agent_id="claude",
                                is_authoring=True,
                                wo_repair_attempt=wo_retry_count + 1,
                            )
                            return
                        except Exception as repair_exc:
                            self.events.publish("error", session_id, message=f"Failed to auto-revert work order repair to architect: {repair_exc}")
                            return
                    else:
                        self.events.tool_result(
                            session_id, tool_name, operation_id, "blocked", operation_id=operation_id,
                            result=result_data, role=op_role, agent_id=agent,
                        )
                        self.complete_operation(session_id, operation_id, result_data, status="BLOCKED")
                else:
                    self.events.tool_result(
                        session_id, tool_name, operation_id, "blocked", operation_id=operation_id,
                        result=result_data, role=op_role, agent_id=agent,
                    )
                    self.complete_operation(session_id, operation_id, result_data, status="BLOCKED")
            else:
                self.events.tool_result(
                    session_id, tool_name, operation_id, "failure", operation_id=operation_id,
                    error=result_data, role=op_role, agent_id=agent,
                )
                self.complete_operation(session_id, operation_id, result_data, status="FAILED")
        except Exception as error:
            err_dict = {
                "type": type(error).__name__,
                "message": str(error),
                "error": str(error) or type(error).__name__,
            }
            self.events.tool_result(
                session_id, tool_name, operation_id, "failure", operation_id=operation_id,
                error=err_dict, role=op_role, agent_id=agent,
            )
            self.complete_operation(
                session_id, operation_id, err_dict, status="FAILED"
            )
        finally:
            if acquired_slot:
                self.concurrency_limiter.release(operation_id)
            with self._lock:
                self._turn_threads.pop(operation_id, None)
