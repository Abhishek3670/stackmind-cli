"""Minimal JSON-RPC 2.0 protocol for the local daemon."""

from __future__ import annotations

from typing import Any

import logging
from cli import __version__

logger = logging.getLogger(__name__)

from .manager import SessionManager


_PROTOCOL_VERSION = 1
_CAPABILITIES = [
    "session",
    "operation",
    "events",
    "cooperative_cancellation",
    "executionBackends",
    "subagents",
]


class _RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


class JsonRpcProtocol:
    ADMIN_METHODS = {
        "run.resume",
        "run.re_attest",
        "run.approve",
        "run.approve_grant_diff",
        "run.reject",
        "session.pause",
        "session.cancel",
    }

    def __init__(self, manager: SessionManager, auth_token: str | None = None) -> None:
        self.manager = manager
        self.auth_token = auth_token

    def handle(self, request: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(request, dict):
            return self._error(None, -32600, "Invalid Request")
        request_id = request.get("id")
        if request.get("jsonrpc") != "2.0" or not isinstance(request.get("method"), str):
            return self._error(request_id, -32600, "Invalid Request")
        params = request.get("params", {})
        if not isinstance(params, dict):
            return self._error(request_id, -32602, "params must be an object")
        try:
            result = self._dispatch(request["method"], params)
        except _RpcError as error:
            return self._error(request_id, error.code, error.message)
        except KeyError as error:
            message = str(error).lower()
            if "operation" in message:
                return self._error(request_id, -32002, "Operation not found")
            if "agent" in message:
                return self._error(request_id, -32002, "Agent not found")
            return self._error(request_id, -32001, "Session not found")
        except PermissionError:
            return self._error(request_id, -32003, "Policy denied")
        except InterruptedError:
            return self._error(request_id, -32005, "Request cancelled")
        except (TypeError, ValueError) as error:
            err_msg = str(error).strip()
            if "active operation" in err_msg.lower() or "contention" in err_msg.lower():
                return self._error(request_id, -32002, err_msg)
            if "budget" in err_msg.lower() and "exhaust" in err_msg.lower():
                return self._error(request_id, -32002, f"Global turn budget exhausted: {err_msg}. Run :resume to continue.")
            if isinstance(error, TypeError):
                return self._error(request_id, -32602, "Invalid params")
            if err_msg and not any(k in err_msg.lower() for k in ("missing", "required", "positional", "unexpected")):
                return self._error(request_id, -32602, err_msg)
            return self._error(request_id, -32602, "Invalid params")
        except RuntimeError as error:
            err_msg = str(error).strip()
            if "budget" in err_msg.lower() and "exhaust" in err_msg.lower():
                return self._error(request_id, -32002, f"Global turn budget exhausted: {err_msg}. Run :resume to continue.")
            return self._error(request_id, -32002, err_msg or "Runtime error")
        except Exception as error:  # pragma: no cover - defensive protocol boundary
            err_str = str(error).strip()
            if "budget" in err_str.lower() and "exhaust" in err_str.lower():
                return self._error(request_id, -32002, f"Global turn budget exhausted: {err_str}. Run :resume to continue.")
            logger.exception("Internal error executing JSON-RPC method '%s'", request.get("method"))
            return self._error(request_id, -32603, f"Internal error: {error}" if err_str else "Internal error")
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    @staticmethod
    def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}

    def confirm_on_console(self, prompt_msg: str) -> bool:
        """Prompt operator on daemon's console for administrative confirmation.
        
        Headless behavior:
        In headless mode (CI or non-interactive environment), interactive console confirmation
        is strictly disabled and fails closed immediately, rejecting the unauthenticated admin call.

        Console Injection Defense (P0-6 Items 7 & 8):
        On Windows, detects if any child process has attached to the console via AttachConsole.
        Suspends the SERVICE job (not just the turn job) before prompting, checks GetConsoleProcessList
        against both turn reaper PIDs and service job PIDs, flushes the console input buffer, and
        resumes the service job in finally:. If any untrusted process is attached, fails closed immediately.
        """
        import os, sys
        if os.environ.get("SUPERVISOR_HEADLESS", os.environ.get("CI", "0")).lower() in ("1", "true"):
            return False
        if not hasattr(sys.stdin, "isatty") or not sys.stdin.isatty():
            return False

        reaper = getattr(self.manager, "reaper", None)
        service_mgr = getattr(self.manager, "service_manager", None) or getattr(self.manager, "service_job_manager", None)
        
        # Suspend persistent services during console prompt to prevent injection attempts
        suspended_by_prompt = False
        if service_mgr and hasattr(service_mgr, "suspend_all"):
            try:
                service_mgr.suspend_all()
                suspended_by_prompt = True
            except Exception:
                pass

        try:
            if sys.platform == "win32":
                try:
                    import ctypes
                    from ctypes import wintypes
                    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                    
                    # Check for unauthorized processes attached to daemon's console
                    pids = (wintypes.DWORD * 64)()
                    num_pids = kernel32.GetConsoleProcessList(pids, 64)
                    attached = set(pids[:num_pids])
                    
                    # Collect all suspect child PIDs from turn reaper AND service job manager
                    suspect_pids = set()
                    if reaper and hasattr(reaper, "_registered_pids"):
                        suspect_pids.update(reaper._registered_pids)
                    if service_mgr and hasattr(service_mgr, "_get_all_service_pids"):
                        suspect_pids.update(service_mgr._get_all_service_pids())
                    
                    for child_pid in suspect_pids:
                        if child_pid in attached:
                            return False  # Console intrusion detected: child or service attached to daemon console!

                    # Flush any keystrokes injected into console input buffer prior to prompt
                    h_in = kernel32.GetStdHandle(-10)  # STD_INPUT_HANDLE
                    kernel32.FlushConsoleInputBuffer(h_in)
                except Exception:
                    pass

            try:
                ans = input(prompt_msg).strip().lower()
                return ans in ("y", "yes")
            except Exception:
                return False
        finally:
            if suspended_by_prompt and service_mgr and hasattr(service_mgr, "resume_all"):
                try:
                    service_mgr.resume_all()
                except Exception:
                    pass

    def _dispatch(self, method: str, params: dict[str, Any]) -> Any:
        if method in self.ADMIN_METHODS:
            provided = params.get("auth_token") if self.auth_token else None
            import hmac
            authorized = bool(provided and self.auth_token and hmac.compare_digest(str(provided), self.auth_token))
            if not authorized:
                if not self.confirm_on_console(f"Confirm administrative method '{method}'? (y/N): "):
                    raise PermissionError("Policy denied: Authentication required for administrative method (console confirmation denied or headless)")

        if method == "health.version":
            requested = params.get("protocol_version")
            if requested is not None and requested != _PROTOCOL_VERSION:
                raise _RpcError(-32004, "Protocol mismatch")
            return {
                "package_version": __version__,
                "protocol_version": _PROTOCOL_VERSION,
                "capabilities": _CAPABILITIES,
            }
        if method == "session.create":
            return self.manager.create_session(**params)
        if method in {"session.get", "session.attach"}:
            return self.manager.get_session(params["session_id"])
        if method == "session.list":
            return self.manager.list_sessions()
        if method == "session.history":
            return self.manager.session_history(params["session_id"])
        if method == "session.pause":
            return self.manager.pause_session(params["session_id"])
        if method == "session.resume":
            return self.manager.resume_session(params["session_id"])
        if method == "session.cancel":
            return self.manager.cancel_session(params["session_id"])
        if method == "session.close":
            return self.manager.close_session(params["session_id"])
        if method in {"session.turn", "operation.turn"}:
            turn_params = {
                key: value for key, value in params.items() if key not in {"session_id", "prompt"}
            }
            return self.manager.start_turn(params["session_id"], params["prompt"], **turn_params)
        if method == "operation.begin":
            operation_name = params.get("operation", params.get("operation_name"))
            if not isinstance(operation_name, str) or not operation_name:
                raise ValueError("operation is required")
            cancel, operation_id = self.manager.begin_operation(
                params["session_id"],
                operation_name,
                params.get("metadata"),
                parent_operation_id=params.get("parent_operation_id") or params.get("parentOperationId"),
                work_order_id=params.get("work_order_id") or params.get("workOrderId"),
                contract_scope=params.get("contract_scope") or params.get("contractScope"),
                role=params.get("role"),
                agent_id=params.get("agent_id") or params.get("agentId"),
            )
            del cancel
            return self.manager.get_operation(operation_id)
        if method == "operation.get":
            return self.manager.get_operation(params["operation_id"])
        if method == "operation.children":
            return self.manager.list_children(params["operation_id"])
        if method == "operation.list":
            return self.manager.list_operations(params.get("session_id"))
        if method == "operation.cancel":
            return self.manager.cancel_operation(
                params["operation_id"], bool(params.get("cascade", True))
            )
        if method == "plan.propose":
            plan_id = params.get("plan_id")
            title = params.get("title")
            if not isinstance(plan_id, str) or not plan_id:
                raise ValueError("plan_id is required")
            if not isinstance(title, str) or not title:
                raise ValueError("title is required")
            return self.manager.propose_plan(
                params["session_id"],
                plan_id,
                title,
                content=params.get("content", ""),
                metadata=params.get("metadata"),
            )
        if method == "plan.get":
            try:
                return self.manager.get_plan(params["session_id"], params.get("plan_id"))
            except KeyError as error:
                if "plan" in str(error).lower():
                    raise _RpcError(-32002, str(error)) from error
                raise
        if method == "plan.approve":
            try:
                return self.manager.approve_plan(
                    params["session_id"], params["plan_id"], reason=str(params.get("reason", ""))
                )
            except ValueError as error:
                raise _RpcError(-32003, str(error)) from error
        if method == "plan.reject":
            try:
                return self.manager.reject_plan(
                    params["session_id"], params["plan_id"], reason=str(params.get("reason", ""))
                )
            except ValueError as error:
                raise _RpcError(-32003, str(error)) from error
        if method == "run.get":
            return self.manager.get_active_run(params["session_id"])
        if method == "run.reviews":
            try:
                return self.manager.get_run_reviews(
                    params["session_id"], run_id=params.get("run_id")
                )
            except KeyError as error:
                raise _RpcError(-32002, str(error)) from error
        if method == "run.approve":
            try:
                return self.manager.approve_run(
                    params["session_id"], reason=str(params.get("reason", ""))
                )
            except (KeyError, ValueError) as error:
                raise _RpcError(-32003, str(error)) from error
        if method == "run.approve_grant_diff":
            try:
                return self.manager.approve_grant_diff(
                    params["session_id"],
                    params["wo_id"],
                    approved=bool(params.get("approved", True)),
                    reason=str(params.get("reason", "")),
                    expected_grant_diff_sha256=params.get("expected_grant_diff_sha256"),
                )
            except (KeyError, ValueError, FileNotFoundError) as error:
                raise _RpcError(-32003, str(error)) from error
        if method == "run.reject":
            try:
                return self.manager.reject_run(
                    params["session_id"], reason=str(params.get("reason", ""))
                )
            except (KeyError, ValueError) as error:
                raise _RpcError(-32003, str(error)) from error
        if method == "run.resume":
            try:
                return self.manager.resume_run(
                    params["session_id"], run_id=params.get("run_id")
                )
            except (KeyError, ValueError) as error:
                raise _RpcError(-32003, str(error)) from error
        if method == "run.re_attest":
            try:
                sig = str(params.get("human_signature", "operator"))
                budget = int(params.get("confirmed_budget", 50))
                counters = params.get("confirmed_counters")
                return self.manager.re_attest_run(
                    params["session_id"],
                    human_signature=sig,
                    confirmed_budget=budget,
                    confirmed_counters=counters,
                    run_id=params.get("run_id"),
                )
            except (KeyError, ValueError) as error:
                raise _RpcError(-32003, str(error)) from error
        if method == "work_order.execute":
            turn_params = {
                key: value for key, value in params.items() if key not in {"session_id", "prompt", "work_order_id"}
            }
            prompt = params.get("prompt", f"Execute work order {params['work_order_id']}")
            return self.manager.start_turn(
                params["session_id"], prompt, work_order_id=params["work_order_id"], **turn_params
            )
        if method == "session.approval":
            self.manager.record_approval(
                params["session_id"], bool(params["approved"]), str(params.get("reason", ""))
            )
            return self.manager.get_session(params["session_id"])
        if method == "backend.list":
            return {"backends": self.manager.list_backends()}
        if method == "role.list":
            return {"roles": self.manager.list_roles()}
        if method == "settings.get":
            return {"settings": self.manager.get_settings(params.get("workspace"))}
        if method == "settings.update":
            return {"settings": self.manager.update_settings(params.get("settings", {}), params.get("workspace"))}
        if method == "role.configureBackend":
            role = params.get("role")
            backend = params.get("backend")
            model = params.get("model")
            credential_ref = params.get("credentialRef") or params.get("credential_ref")
            if not role or not backend:
                raise ValueError("role and backend are required")
            try:
                return self.manager.configure_role_backend(
                    role=role,
                    backend=backend,
                    model=model,
                    credential_ref=credential_ref,
                )
            except ValueError as error:
                raise _RpcError(-32003, f"Policy denied: {error}") from error
        if method == "event.list":
            events = self.manager.events.events(
                params.get("session_id"), int(params.get("after", 0))
            )
            limit = params.get("limit")
            if limit is not None:
                try:
                    limit_int = int(limit)
                    if limit_int > 0:
                        events = events[:limit_int]
                except (ValueError, TypeError):
                    pass
            return [event.as_dict() for event in events]
        if method == "agent.list":
            session_id = params.get("sessionId") or params.get("session_id")
            operation_id = params.get("operationId") or params.get("operation_id")
            return {"agents": self.manager.list_agents(session_id=session_id, operation_id=operation_id)}
        if method == "agent.cancel":
            agent_id = (
                params.get("agentId")
                or params.get("agent_id")
                or params.get("operationId")
                or params.get("operation_id")
            )
            if not agent_id:
                raise ValueError("agentId or operationId is required")
            session_id = params.get("sessionId") or params.get("session_id")
            reason = str(params.get("reason", "user_cancelled"))
            cascade = bool(params.get("cascade", True))
            try:
                return self.manager.cancel_agent(
                    agent_id, session_id=session_id, reason=reason, cascade=cascade
                )
            except KeyError as error:
                raise _RpcError(-32002, str(error)) from error
        if method == "agent.inspect":
            agent_id = (
                params.get("agentId")
                or params.get("agent_id")
                or params.get("operationId")
                or params.get("operation_id")
            )
            if not agent_id:
                raise ValueError("agentId or operationId is required")
            session_id = params.get("sessionId") or params.get("session_id")
            after = int(params.get("after", 0))
            try:
                return self.manager.inspect_agent(agent_id, session_id=session_id, after=after)
            except KeyError as error:
                raise _RpcError(-32002, str(error)) from error
        raise _RpcError(-32601, "Method not found")
