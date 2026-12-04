"""Autonomous Delivery TUI & Control Plane Integration (Milestone P7-4).

Implements the user-facing control plane for the StackMind governed runtime:
- Project Delivery View (Phase Status Banner, Agent Roles panel, Work Orders panel,
  Hierarchical Operation Tree, Live Activity Stream)
- Plan Approval Surface & Governance Controls (:plan, :approve, :reject, revision history)
- Role/Backend Surface (:roles)
- Hierarchical Operation Tree (:tree, :agents)
- Work Orders View (:wo)
- Project Completion Handover Surface (:completion)
- Reactive SSE Event Integration updating state on agent spawn & operation progress.

Modular architecture:
- cli.tui.views: pure delivery panel and surface rendering
- cli.tui.terminal: screen buffer, chrome, cursor, and interactive input
- cli.tui.commands: command dispatcher, execution loop, and status helpers
- cli.tui.app: daemon resolution, application lifecycle, and CLI entry point
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from collections.abc import Mapping
from typing import Any

import click

from cli.daemon import DEFAULT_DAEMON_PORT, clear_daemon_pid, daemon_health, write_daemon_pid
from cli.tui.chat import clear_transcript_cache
from cli.tui.commands import (
    _build_in_progress_turn_content,
    _compute_blocker,
    _compute_next_action,
    _compute_progress,
    _compute_run_state,
    _dispatch_command,
    _show_status,
    _stream_turn_execution,
    dispatch_delivery_command,
    drain_pending_user_queue,
    get_help_str,
    get_status_str,
    reconnect_and_sync,
    resolve_turn_model_attribution,
)
from cli.tui.events import recover_transcript_from_events
from cli.tui.keyboard import raw_prompt_input
from cli.tui.landing import render_landing_block_str
from cli.tui.layout import (
    compute_composer_cursor_row,
    compute_layout,
    compute_viewport_height,
    render_workspace_layout_str,
)
from cli.tui.state import (
    ActivityEntry,
    AutonomousDeliveryState,
    ChatMessage,
    OperationNode,
    PlanRevision,
    ProjectPhase,
    RoleStatus,
    WorkOrderItem,
)
from cli.tui.terminal import (
    _compute_cursor_col,
    _ensure_utf8,
    _get_version,
    _sigwinch_handler,
    _wrap_text_to_width,
    check_terminal_resize,
    disable_mouse_reporting,
    enable_mouse_reporting,
    enter_alternate_screen,
    exit_alternate_screen,
    format_session_header,
    install_resize_handler,
    preserve_composer_buffer,
    prompt_composer_input,
    redraw_full_screen,
    render_bottom_footer_bar,
    render_bottom_footer_bar_str,
    render_composer_bottom_border,
    render_composer_bottom_border_str,
    render_composer_box,
    render_composer_box_str,
    render_composer_top_border,
    render_composer_top_border_str,
    render_top_header_bar,
    render_top_header_bar_str,
    restore_composer_focus,
    restore_terminal_state,
)
from cli.tui.views import (
    render_activity_stream,
    render_completion_surface,
    render_operation_tree,
    render_phase_banner,
    render_plan_surface,
    render_project_delivery_view,
    render_roles_panel,
    render_work_orders_panel,
)
from validators.kernel.daemon import LocalDaemon
from validators.kernel.tui import DaemonClient, StackMindTuiAdapter
from validators.kernel.tui.views import diff_viewer, verification_matrix

_terminal_resized: bool = False


def create_tui_adapter(daemon_url: str, auth_token: str | None = None) -> StackMindTuiAdapter:
    """Create a presentation adapter; all actions remain daemon RPC calls."""
    return StackMindTuiAdapter(DaemonClient(daemon_url, auth_token=auth_token))


def resolve_tui_daemon(workspace: Path) -> tuple[LocalDaemon | None, str, bool]:
    """Attach to the default daemon, or start one owned by this TUI instance.

    Returns ``(daemon, url, is_attached)``. A daemon object is returned only
    when this TUI started it and is therefore responsible for stopping it.
    """
    default_url = f"http://127.0.0.1:{DEFAULT_DAEMON_PORT}"
    if daemon_health(default_url) is not None:
        return None, default_url, True

    state_dir = workspace.resolve() / ".sync" / "runtime" / "daemon"
    state_dir.mkdir(parents=True, exist_ok=True)
    try:
        daemon = LocalDaemon(str(state_dir), port=DEFAULT_DAEMON_PORT).start()
    except OSError:
        click.echo(
            f"StackMind daemon port {DEFAULT_DAEMON_PORT} is occupied by a non-daemon service; "
            "using an ephemeral local daemon.",
            err=True,
        )
        daemon = LocalDaemon(str(state_dir), port=0).start()
    write_daemon_pid(workspace, daemon.address[1])
    return daemon, daemon.url, False


def _default_contract() -> dict[str, Any]:
    return {"allow": [], "deny": [], "write_mode": "governed"}


def _run_demo(client: DaemonClient, session: dict[str, Any]) -> None:
    """Render a deterministic walkthrough demonstrating Milestone P7-4 surfaces."""
    click.echo("StackMind TUI demo")
    state = AutonomousDeliveryState(project_name="my-project", session_id=session["session_id"])
    state.update_from_session(session)

    # 1. Show Session & Legacy HUD for backward compatibility
    _show_status(session, state=None)
    click.echo(
        "Verification: "
        + verification_matrix(
            {
                "scope": True,
                "state": True,
                "ast": True,
                "behavioral": True,
                "security": True,
                "outcome": True,
            }
        )
    )
    click.echo("Diff: " + diff_viewer("No staged daemon diff has been published."))

    # 2. Simulate Plan Proposal
    state.process_event(
        {
            "name": "plan.proposed",
            "payload": {
                "plan_id": "PLAN-001",
                "title": "Autonomous Delivery Foundation",
                "metadata": {
                    "work_orders": [
                        {
                            "id": "WO-001",
                            "title": "Architecture & Orchestration",
                            "role": "Architecture",
                        },
                        {"id": "WO-002", "title": "Backend API & Services", "role": "Backend"},
                        {"id": "WO-003", "title": "Frontend Client & Views", "role": "Frontend"},
                        {"id": "WO-004", "title": "Q/A Verification Suite", "role": "Q/A"},
                        {"id": "WO-005", "title": "GitOps Release & Hygiene", "role": "GitOps"},
                    ]
                },
            },
        }
    )

    # 3. Simulate Plan Approval
    state.process_event(
        {
            "name": "plan.approved",
            "payload": {
                "plan_id": "PLAN-001",
                "reason": "Operator approved delivery architecture",
                "created_records": [
                    {
                        "id": "WO-001",
                        "title": "Architecture & Orchestration",
                        "assigned_agents": ["claude"],
                    },
                    {
                        "id": "WO-002",
                        "title": "Backend API & Services",
                        "assigned_agents": ["codex"],
                    },
                    {
                        "id": "WO-003",
                        "title": "Frontend Client & Views",
                        "assigned_agents": ["gemini"],
                    },
                    {
                        "id": "WO-004",
                        "title": "Q/A Verification Suite",
                        "assigned_agents": ["gemma"],
                    },
                    {
                        "id": "WO-005",
                        "title": "GitOps Release & Hygiene",
                        "assigned_agents": ["local-llm"],
                    },
                ],
            },
        }
    )

    # 4. Simulate Subagent Spawns & Activity
    state.process_event(
        {
            "name": "event.agentSpawned",
            "payload": {
                "agent_id": "codex-sub-1",
                "role": "Backend",
                "backend": "Codex",
                "work_order_id": "WO-002",
            },
        }
    )
    state.process_event(
        {
            "name": "event.agentSpawned",
            "payload": {
                "agent_id": "gemini-sub-1",
                "role": "Frontend",
                "backend": "AGY",
                "work_order_id": "WO-003",
            },
        }
    )
    state.process_event(
        {"name": "tool_call.read", "payload": {"role": "Backend", "path": "auth/service.py"}}
    )
    state.process_event(
        {"name": "tool_call.edit", "payload": {"role": "Backend", "path": "auth/service.py"}}
    )
    state.process_event(
        {"name": "tool_call.create", "payload": {"role": "Frontend", "path": "LoginPage.tsx"}}
    )
    state.process_event(
        {"name": "tool_call.test", "payload": {"role": "Backend", "command": "pytest"}}
    )

    # 5. Render Primary Autonomous Delivery View
    click.echo("\n" + render_project_delivery_view(state))


class _ActiveOperationDetected(Exception):
    """Internal control-flow exception raised when an active operation is detected on session sync."""

    def __init__(self, operation_id: str) -> None:
        self.operation_id = operation_id
        super().__init__(operation_id)


class _PendingQueueReady(Exception):
    """Internal control-flow exception raised when the daemon is idle and queued prompts await retry."""


@click.command("tui")
@click.option("--daemon-url", default=None, help="URL of an existing local daemon.")
@click.option("--agent", "-a", "agent", default="claude", show_default=True)
@click.option("--workspace", "-w", "workspace", type=click.Path(path_type=Path), default=Path("."))
@click.option(
    "--session-id",
    "-s",
    "target_session_id",
    default=None,
    help="Attach to a specific daemon session ID.",
)
@click.option("--demo", is_flag=True, help="Run the automated daemon-backed walkthrough.")
@click.option(
    "--timeout",
    "client_timeout",
    type=float,
    default=0,
    show_default=True,
    help="Turn operation wait timeout in seconds (0=no timeout).",
)
def tui(
    daemon_url: str | None,
    agent: str,
    workspace: Path,
    demo: bool,
    client_timeout: float = 0.0,
    target_session_id: str | None = None,
) -> None:
    """Start the governed Python-native terminal control plane."""
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    if hasattr(sys.stderr, "reconfigure"):
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    temporary_state: tempfile.TemporaryDirectory[str] | None = None
    daemon: LocalDaemon | None = None
    is_attached = daemon_url is not None
    live_ws: Any | None = None
    if daemon_url is None:
        daemon, daemon_url, is_attached = resolve_tui_daemon(workspace)

    daemon_auth_token: str | None = None
    if daemon and getattr(daemon, "auth_token", None):
        daemon_auth_token = daemon.auth_token
    else:
        state_dir = workspace.resolve() / ".sync" / "runtime" / "daemon"
        token_file = state_dir / ".daemon_token"
        if token_file.is_file():
            try:
                daemon_auth_token = token_file.read_text(encoding="utf-8").strip()
            except Exception:
                pass

    try:
        try:
            client = DaemonClient(daemon_url, auth_token=daemon_auth_token)
        except TypeError:
            client = DaemonClient(daemon_url)
        adapter = StackMindTuiAdapter(client)

        session = None
        if target_session_id:
            try:
                session = client.get_session(target_session_id)
            except Exception as err:
                click.echo(
                    f"Warning: could not attach to session '{target_session_id}': {err}", err=True
                )

        if session is None:
            try:
                all_sessions = client.list_sessions()
                ws_resolved_posix = workspace.resolve().as_posix().lower()
                matching = [
                    s
                    for s in all_sessions
                    if Path(s.get("workspace", "")).resolve().as_posix().lower()
                    == ws_resolved_posix
                ]
                active_matching = [
                    s
                    for s in matching
                    if str(s.get("state", "")).upper() not in {"COMPLETED", "CANCELLED", "FAILED"}
                ]
                candidate = active_matching[-1] if active_matching else None
                if candidate and "session_id" in candidate:
                    session = client.get_session(candidate["session_id"])
            except Exception:
                session = None

        if session is None:
            session = client.create_session(
                agent=agent,
                provider="daemon",
                contract=_default_contract(),
                workspace=str(workspace.resolve()),
            )
        state = AutonomousDeliveryState(
            project_name=workspace.resolve().name,
            session_id=session["session_id"],
            work_orders=[],
            workspace=workspace.resolve(),
        )
        state.client_timeout = client_timeout
        state.update_from_session(session)
        state.populate_from_runtime(client=client, session=session, workspace=workspace.resolve())

        # Recover any pre-existing events/transcript from daemon session
        try:
            init_events = client.events(session["session_id"], after=0)
            if init_events:
                recover_transcript_from_events(init_events, state, workspace=workspace.resolve())
        except Exception:
            pass

        _ensure_utf8()

        if demo:
            _run_demo(client, session)
            return

        is_tty = False
        try:
            is_tty = sys.stdout.isatty()
        except Exception:
            pass

        install_resize_handler()

        # The TUI owns the terminal while it is in the alternate screen.
        # Do not start Rich.Live here: Live and the raw msvcrt/termios composer
        # both move the cursor, so running them concurrently causes cursor
        # races, duplicate frames and broken composer placement. The workspace
        # is already a fixed-height frame and is redrawn atomically instead.
        live_ws = None

        if is_tty:
            _ensure_utf8()
            enter_alternate_screen()
            if getattr(state, "mouse_reporting_enabled", True):
                enable_mouse_reporting()
            else:
                disable_mouse_reporting()
            term_size = shutil.get_terminal_size(fallback=(80, 24))
            current_cols = term_size.columns
            current_lines = term_size.lines
            layout_info = compute_layout(current_cols, state=state)
            comp_width = layout_info.conversation_width if layout_info.show_runtime else max(10, current_cols - 1)
            redraw_full_screen(
                session,
                state,
                width=current_cols,
                height=current_lines,
                clear=True,
                include_composer=True,
                composer_is_active=True,
            )
            c_row = compute_composer_cursor_row(current_lines, state=state, width=comp_width)
            # WO-022: fixed column — layout is flush at column 0 across all tiers.
            sys.stdout.write(f"\x1b[{c_row};5H")
            sys.stdout.flush()
        else:
            term_cols = shutil.get_terminal_size(fallback=(80, 24)).columns
            click.echo(
                render_top_header_bar_str(
                    session,
                    width=term_cols,
                    context_meter=(state.context_meter_text, state.context_warning_level),
                )
            )

            layout = compute_layout(term_cols, state=state)
            if layout.show_runtime:
                landing_str = render_landing_block_str(
                    session=session,
                    status=state.connection_status,
                    width=layout.conversation_width,
                )
                click.echo(
                    render_workspace_layout_str(
                        landing_str,
                        width=term_cols,
                        state=state,
                        scroll=state.scroll,
                        conversation_scroll=state.conversation_scroll,
                    )
                )
            else:
                click.echo(
                    render_landing_block_str(
                        session=session,
                        status=state.connection_status,
                        width=term_cols,
                    )
                )

        term_size = shutil.get_terminal_size(fallback=(80, 24))
        current_cols, current_lines = term_size.columns, term_size.lines
        last_idle_poll_time = 0.0
        last_disk_sync_time = 0.0
        while True:
            try:
                resized, new_cols, new_lines = check_terminal_resize(current_cols, current_lines)
                if resized:
                    current_cols, current_lines = new_cols, new_lines
                    clear_transcript_cache()
                    if live_ws is not None and getattr(live_ws, "is_active", False):
                        live_ws.handle_resize(new_cols, new_lines)
                    elif is_tty:
                        redraw_full_screen(
                            session,
                            state,
                            width=new_cols,
                            height=new_lines,
                            clear=True,
                            include_composer=True,
                            composer_is_active=True,
                            composer_content=getattr(state, "composer_buffer", ""),
                            live_manager=live_ws,
                        )
                pending_input = getattr(state, "pending_submitted_input", None)
                if pending_input is not None:
                    state.pending_submitted_input = None
                    session.pop("active_operation", None)
                    state.scroll_conversation_to_bottom()
                    session, should_exit = dispatch_delivery_command(
                        adapter,
                        client,
                        session,
                        pending_input,
                        state,
                        client_timeout=getattr(state, "client_timeout", client_timeout),
                        live_manager=live_ws,
                    )
                    if should_exit:
                        if live_ws is not None:
                            live_ws.stop()
                        break
                    continue

                term_cols = current_cols
                layout_info = compute_layout(term_cols, state=state)
                conv_width = (
                    layout_info.conversation_width if layout_info.show_runtime else term_cols
                )
                comp_width = conv_width if layout_info.show_runtime else term_cols

                # Auto-attach to in-flight daemon operation if active
                sid = session.get("session_id")
                if client is not None and sid:
                    try:
                        fresh = client.get_session(sid)
                        if isinstance(fresh, Mapping):
                            session = dict(fresh)
                            state.update_from_session(session)
                    except Exception:
                        pass

                active_op = session.get("active_operation")
                if active_op:
                    cur_op = state.get_current_operation() or {}
                    active_role = cur_op.get("role") or session.get("active_role") or "Agent"
                    model_label = resolve_turn_model_attribution(state, session, role=active_role) or active_role
                    session, should_exit = _stream_turn_execution(
                        adapter,
                        client,
                        session,
                        state,
                        op_id=active_op,
                        is_tty=is_tty,
                        live_manager=live_ws,
                        model_name=model_label,
                        initial_activity_desc=f"{active_role} running",
                    )
                    if should_exit:
                        if live_ws is not None:
                            live_ws.stop()
                        break
                    continue

                def _handle_ctrl_k() -> None:
                    out = get_help_str()
                    state.add_message("user", ":help")
                    state.add_message("system", out)
                    if is_tty:
                        redraw_full_screen(
                            session, state, clear=True, include_composer=False, live_manager=live_ws
                        )
                    else:
                        click.echo(out)

                def _handle_ctrl_l(editor: Any = None) -> None:
                    term_lines = shutil.get_terminal_size(fallback=(80, current_lines)).lines
                    if is_tty:
                        current_text = (
                            "".join(editor.buffer)
                            if (
                                editor is not None
                                and isinstance(getattr(editor, "buffer", None), list)
                            )
                            else None
                        )
                        conv_content = None
                        has_in_progress = getattr(state, "has_in_progress_turn", False)
                        if has_in_progress:
                            layout_info = compute_layout(current_cols, state=state)
                            cur_op = state.get_current_operation() or {}
                            active_role = cur_op.get("role") or session.get("active_role") or "Agent"
                            model_label = resolve_turn_model_attribution(state, session, role=active_role) or active_role
                            conv_content = _build_in_progress_turn_content(
                                state,
                                model_name=model_label,
                                streamed_chunks=[],
                                latest_act_desc="",
                                start_time=time.time(),
                                max_wait=0.0,
                                layout_width=layout_info.conversation_width,
                            )
                        redraw_full_screen(
                            session,
                            state,
                            clear=True,
                            include_composer=True,
                            composer_is_active=True,
                            composer_content=current_text,
                            conversation_content=conv_content,
                            live_manager=live_ws,
                        )
                        cursor_col = _compute_cursor_col(editor)
                        cursor_line = getattr(editor, "current_visible_line_index", None) if editor else None
                        c_row = compute_composer_cursor_row(
                            term_lines,
                            state=state,
                            composer_content=current_text,
                            cursor_line=cursor_line,
                            width=comp_width,
                        )
                        sys.stdout.write(f"\x1b[{c_row};{cursor_col}H")
                        sys.stdout.flush()
                    else:
                        click.echo(
                            render_top_header_bar_str(
                                session,
                                width=term_cols,
                                context_meter=(
                                    state.context_meter_text,
                                    state.context_warning_level,
                                ),
                            )
                        )
                        l_layout = compute_layout(term_cols, state=state)
                        if l_layout.show_runtime:
                            l_str = render_landing_block_str(
                                session=session,
                                status=state.connection_status,
                                width=l_layout.conversation_width,
                            )
                            click.echo(
                                render_workspace_layout_str(
                                    l_str,
                                    width=term_cols,
                                    state=state,
                                    scroll=state.scroll,
                                    conversation_scroll=state.conversation_scroll,
                                    height=compute_viewport_height(term_lines, state=state),
                                )
                            )
                        else:
                            click.echo(
                                render_landing_block_str(
                                    session=session,
                                    status=state.connection_status,
                                    width=term_cols,
                                )
                            )
                    if editor is not None and hasattr(editor, "redraw_line"):
                        editor.redraw_line()

                def _handle_ctrl_o(editor: Any = None) -> None:
                    """Toggle thinking block and actions disclosure expansion (§22)."""
                    if hasattr(state, "toggle_disclosures"):
                        state.toggle_disclosures()
                    else:
                        state.toggle_thinking()
                        state.toggle_actions()
                    clear_transcript_cache()
                    if is_tty:
                        current_text = (
                            "".join(editor.buffer)
                            if (
                                editor is not None
                                and isinstance(getattr(editor, "buffer", None), list)
                            )
                            else None
                        )
                        term_lines = shutil.get_terminal_size(fallback=(80, current_lines)).lines
                        redraw_full_screen(
                            session,
                            state,
                            clear=False,
                            include_composer=True,
                            composer_is_active=True,
                            composer_content=current_text,
                            live_manager=live_ws,
                        )
                        cursor_col = _compute_cursor_col(editor)
                        cursor_line = getattr(editor, "current_visible_line_index", None) if editor else None
                        c_row = compute_composer_cursor_row(
                            term_lines,
                            state=state,
                            composer_content=current_text,
                            cursor_line=cursor_line,
                            width=comp_width,
                        )
                        sys.stdout.write(f"\x1b[{c_row};{cursor_col}H")
                        sys.stdout.flush()
                    if editor is not None and hasattr(editor, "redraw_line"):
                        editor.redraw_line()

                def _handle_ctrl_b(editor: Any = None) -> None:
                    """Toggle runtime sidebar visibility (full-width conversation toggle)."""
                    nonlocal comp_width, layout_info
                    state.toggle_runtime_panel()
                    layout_info = compute_layout(term_cols, state=state)
                    comp_width = layout_info.conversation_width if layout_info.show_runtime else max(10, term_cols - 1)
                    if editor is not None:
                        editor.width = comp_width
                    if is_tty:
                        current_text = (
                            "".join(editor.buffer)
                            if (
                                editor is not None
                                and isinstance(getattr(editor, "buffer", None), list)
                            )
                            else None
                        )
                        term_lines = shutil.get_terminal_size(fallback=(80, current_lines)).lines
                        clear_transcript_cache()
                        redraw_full_screen(
                            session,
                            state,
                            clear=True,
                            include_composer=True,
                            composer_is_active=True,
                            composer_content=current_text,
                            live_manager=live_ws,
                        )
                        cursor_col = _compute_cursor_col(editor)
                        cursor_line = getattr(editor, "current_visible_line_index", None) if editor else None
                        c_row = compute_composer_cursor_row(
                            term_lines,
                            state=state,
                            composer_content=current_text,
                            cursor_line=cursor_line,
                            width=comp_width,
                        )
                        sys.stdout.write(f"\x1b[{c_row};{cursor_col}H")
                        sys.stdout.flush()
                    if editor is not None and hasattr(editor, "redraw_line"):
                        editor.redraw_line()

                def _handle_height_change(editor: Any = None, clear: bool = False) -> None:
                    """Dynamically redraw full screen when composer content height changes or viewport scrolls."""
                    if not is_tty:
                        return
                    if editor is not None:
                        editor.width = comp_width
                    current_text = (
                        "".join(editor.buffer)
                        if (
                            editor is not None
                            and isinstance(getattr(editor, "buffer", None), list)
                        )
                        else None
                    )
                    term_size = shutil.get_terminal_size(fallback=(current_cols, current_lines))
                    term_cols = term_size.columns
                    term_lines = term_size.lines
                    conv_content = None
                    has_in_progress = getattr(state, "has_in_progress_turn", False)
                    if has_in_progress:
                        layout_info = compute_layout(term_cols, state=state)
                        cur_op = state.get_current_operation() or {}
                        active_role = cur_op.get("role") or session.get("active_role") or "Agent"
                        model_label = resolve_turn_model_attribution(state, session, role=active_role) or active_role
                        conv_content = _build_in_progress_turn_content(
                            state,
                            model_name=model_label,
                            streamed_chunks=[],
                            latest_act_desc="",
                            start_time=time.time(),
                            max_wait=0.0,
                            layout_width=layout_info.conversation_width,
                        )
                    redraw_full_screen(
                        session,
                        state,
                        width=term_cols,
                        height=term_lines,
                        clear=clear,
                        include_composer=True,
                        composer_is_active=True,
                        composer_content=current_text,
                        conversation_content=conv_content,
                        live_manager=live_ws,
                    )
                    cursor_col = _compute_cursor_col(editor)
                    cursor_line = getattr(editor, "current_visible_line_index", None) if editor else None
                    c_row = compute_composer_cursor_row(
                        term_lines,
                        state=state,
                        composer_content=current_text,
                        cursor_line=cursor_line,
                        width=comp_width,
                    )
                    sys.stdout.write(f"\x1b[{c_row};{cursor_col}H")
                    sys.stdout.flush()
                    if editor is not None and hasattr(editor, "redraw_line"):
                        try:
                            editor.redraw_line()
                        except Exception:
                            pass

                def _handle_page_up(editor: Any = None) -> None:
                    """Scroll conversation viewport, work orders, or command dialog up by half a page."""
                    term_lines = shutil.get_terminal_size(fallback=(80, current_lines)).lines
                    if state is not None and getattr(state, "command_dialog_open", False):
                        state.scroll_command_dialog_up(4)
                    elif state is not None and getattr(state, "scroll_focus", "conversation") == "work_orders":
                        state.scroll_runtime_up(4)
                    else:
                        vp_height = compute_viewport_height(term_lines, state=state)
                        state.scroll_conversation_up(max(1, vp_height // 2))
                    _handle_height_change(editor)

                def _handle_page_down(editor: Any = None) -> None:
                    """Scroll conversation viewport, work orders, or command dialog down by half a page."""
                    term_lines = shutil.get_terminal_size(fallback=(80, current_lines)).lines
                    if state is not None and getattr(state, "command_dialog_open", False):
                        state.scroll_command_dialog_down(4)
                    elif state is not None and getattr(state, "scroll_focus", "conversation") == "work_orders":
                        state.scroll_runtime_down(4)
                    else:
                        vp_height = compute_viewport_height(term_lines, state=state)
                        state.scroll_conversation_down(max(1, vp_height // 2))
                    _handle_height_change(editor)

                def _handle_wheel_up(editor: Any = None) -> None:
                    """Scroll conversation or runtime viewport up by wheel step (3 lines)."""
                    term_size = shutil.get_terminal_size(fallback=(80, current_lines))
                    term_cols, term_lines = term_size.columns, term_size.lines
                    layout = compute_layout(
                        term_cols,
                        term_lines,
                        show_runtime=getattr(state, "runtime_panel_visible", False),
                    )
                    last_col = getattr(editor, "last_mouse_col", None)
                    if layout.show_runtime and isinstance(last_col, int) and last_col > layout.conversation_width:
                        state.scroll_runtime_up(2)
                    elif state is not None and getattr(state, "scroll_focus", "conversation") == "work_orders":
                        state.scroll_runtime_up(2)
                    else:
                        state.scroll_conversation_up(3)
                    _handle_height_change(editor)

                def _handle_wheel_down(editor: Any = None) -> None:
                    """Scroll conversation or runtime viewport down by wheel step (3 lines)."""
                    term_size = shutil.get_terminal_size(fallback=(80, current_lines))
                    term_cols, term_lines = term_size.columns, term_size.lines
                    layout = compute_layout(
                        term_cols,
                        term_lines,
                        show_runtime=getattr(state, "runtime_panel_visible", False),
                    )
                    last_col = getattr(editor, "last_mouse_col", None)
                    if layout.show_runtime and isinstance(last_col, int) and last_col > layout.conversation_width:
                        state.scroll_runtime_down(2)
                    elif state is not None and getattr(state, "scroll_focus", "conversation") == "work_orders":
                        state.scroll_runtime_down(2)
                    else:
                        state.scroll_conversation_down(3)
                    _handle_height_change(editor)

                def _handle_resize(new_cols: int, new_lines: int, editor: Any = None) -> None:
                    nonlocal current_cols, current_lines, term_cols, comp_width, layout_info
                    current_cols, current_lines = new_cols, new_lines
                    term_cols = new_cols
                    layout_info = compute_layout(new_cols, state=state)
                    conv_width = (
                        layout_info.conversation_width if layout_info.show_runtime else new_cols
                    )
                    comp_width = conv_width if layout_info.show_runtime else new_cols

                    clear_transcript_cache()
                    if editor is not None:
                        editor.width = comp_width

                    if live_ws is not None and getattr(live_ws, "is_active", False):
                        try:
                            live_ws.handle_resize(new_cols, new_lines)
                        except Exception:
                            pass

                    if is_tty:
                        current_text = (
                            "".join(editor.buffer)
                            if (
                                editor is not None
                                and isinstance(getattr(editor, "buffer", None), list)
                            )
                            else getattr(state, "composer_buffer", "")
                        )
                        redraw_full_screen(
                            session,
                            state,
                            width=new_cols,
                            height=new_lines,
                            clear=True,
                            include_composer=True,
                            composer_is_active=True,
                            composer_content=current_text,
                            live_manager=live_ws,
                        )
                        cursor_col = _compute_cursor_col(editor) if editor else 5
                        cursor_line = getattr(editor, "current_visible_line_index", None) if editor else None
                        c_row = compute_composer_cursor_row(
                            new_lines,
                            state=state,
                            composer_content=current_text,
                            cursor_line=cursor_line,
                            width=comp_width,
                        )
                        sys.stdout.write(f"\x1b[{c_row};{cursor_col}H")
                        sys.stdout.flush()

                    if editor is not None and hasattr(editor, "redraw_line"):
                        try:
                            editor.redraw_line()
                        except Exception:
                            pass

                def _handle_idle(editor: Any = None) -> None:
                    if not is_tty:
                        return
                    term_size = shutil.get_terminal_size(fallback=(80, 24))
                    if (term_size.columns, term_size.lines) != (current_cols, current_lines):
                        _handle_resize(term_size.columns, term_size.lines, editor)
                        return
                    if client is None:
                        return
                    sid = session.get("session_id")
                    if not sid:
                        return
                    nonlocal last_idle_poll_time, last_disk_sync_time
                    now = time.monotonic()
                    # ponytail: while user is actively typing, back off polling to eliminate input lag
                    has_typed_buffer = bool(editor is not None and hasattr(editor, "buffer") and editor.buffer)
                    idle_interval = 0.8 if has_typed_buffer else 0.4
                    if now - last_idle_poll_time < idle_interval:
                        return
                    last_idle_poll_time = now
                    try:
                        missed = client.events(sid, after=state.last_sequence)
                        did_update = False
                        if missed:
                            recover_transcript_from_events(
                                missed, state, workspace=workspace.resolve()
                            )
                            did_update = True
                        # ponytail: only sync full work orders from disk if events arrived or every 2.0s
                        if workspace and (missed or (now - last_disk_sync_time) >= 2.0):
                            last_disk_sync_time = now
                            prev_wos = [(w.id, w.status) for w in state.work_orders]
                            state.sync_work_orders_from_disk(workspace.resolve())
                            new_wos = [(w.id, w.status) for w in state.work_orders]
                            if prev_wos != new_wos:
                                did_update = True
                        if did_update:
                            _handle_height_change(editor)
                        if client is not None and not has_typed_buffer:
                            try:
                                fresh_sess = client.get_session(sid)
                                if isinstance(fresh_sess, Mapping):
                                    session.update(fresh_sess)
                                    active_op_cand = fresh_sess.get("active_operation")
                                    if active_op_cand:
                                        is_truly_active = True
                                        if hasattr(client, "operation_get"):
                                            try:
                                                op_rec = client.operation_get(active_op_cand)
                                                if isinstance(op_rec, Mapping):
                                                    st = str(op_rec.get("status", "")).upper()
                                                    if st in ("COMPLETED", "FAILED", "CANCELLED", "BLOCKED"):
                                                        is_truly_active = False
                                                else:
                                                    is_truly_active = False
                                            except Exception:
                                                is_truly_active = False
                                        if not is_truly_active:
                                            session["active_operation"] = None
                                        elif editor is not None and hasattr(editor, "buffer") and editor.buffer:
                                            # User is actively typing into the composer! Do not pause/interrupt the text box
                                            pass
                                        else:
                                            if editor is not None and hasattr(editor, "buffer"):
                                                preserve_composer_buffer(state, "".join(editor.buffer))
                                            raise _ActiveOperationDetected(active_op_cand)
                                    elif (
                                        not session.get("active_operation")
                                        and getattr(state, "pending_user_queue", None)
                                        and (now - getattr(state, "_last_queue_drain_attempt_at", 0.0)) >= 2.0
                                    ):
                                        if editor is not None and hasattr(editor, "buffer"):
                                            preserve_composer_buffer(state, "".join(editor.buffer))
                                        raise _PendingQueueReady()
                            except (_ActiveOperationDetected, _PendingQueueReady):
                                raise
                            except Exception:
                                pass
                    except (_ActiveOperationDetected, _PendingQueueReady):
                        raise
                    except Exception:
                        pass

                def _handle_mouse_click(col: int, row: int, button: int, editor: Any = None) -> None:
                    """Handle mouse clicks: clicking on the scrollbar track, collapsing the runtime sidebar, or dragging to scroll."""
                    if button not in (0, 1, 32):
                        return
                    term_size = shutil.get_terminal_size(fallback=(80, current_lines))
                    term_cols, term_lines = term_size.columns, term_size.lines
                    layout = compute_layout(
                        term_cols,
                        term_lines,
                        show_runtime=getattr(state, "runtime_panel_visible", False),
                    )

                    scrollbar_col = layout.conversation_width
                    header_h = 1

                    # Click on collapsed top badge bar (row 0 or 1) -> expand runtime panel
                    if not layout.show_runtime and layout.show_runtime_badge and row <= 1:
                        _handle_ctrl_b(editor)
                        return

                    # Click on runtime panel header row (row <= 2) -> collapse runtime panel
                    if layout.show_runtime and col > scrollbar_col + 2 and row <= 2:
                        _handle_ctrl_b(editor)
                        return

                    if scrollbar_col - 2 <= col <= scrollbar_col + 2:
                        active_scroll = state.conversation_scroll
                        tot_l = getattr(active_scroll, "total_lines", None)
                        vp_h = getattr(active_scroll, "viewport_height", None) or max(1, term_lines - 6)
                        cur_off = getattr(active_scroll, "scroll_offset", 0)

                        if vp_h and tot_l and tot_l > vp_h:
                            thumb_size = max(1, int(round(vp_h * (vp_h / tot_l))))
                            thumb_size = min(thumb_size, vp_h)
                            max_off = tot_l - vp_h
                            start_idx = max_off - cur_off
                            thumb_top = int(round((start_idx / max_off) * (vp_h - thumb_size)))
                            click_r = max(0, min(vp_h - 1, row - header_h))

                            if button == 32:
                                # Continuous drag tracking: thumb position follows cursor directly
                                travel_height = max(1, vp_h - thumb_size)
                                thumb_pos = max(0, min(click_r, travel_height))
                                ratio = thumb_pos / travel_height
                                target_start = int(round(ratio * max_off))
                                target_off = max(0, min(max_off, max_off - target_start))
                                state.set_conversation_scroll_offset(target_off)
                            elif click_r < thumb_top:
                                state.scroll_conversation_up(max(1, vp_h // 2))
                            elif click_r > thumb_top + thumb_size:
                                state.scroll_conversation_down(max(1, vp_h // 2))
                            else:
                                travel_height = max(1, vp_h - thumb_size)
                                thumb_pos = max(0, min(click_r, travel_height))
                                ratio = thumb_pos / travel_height
                                target_start = int(round(ratio * max_off))
                                target_off = max(0, min(max_off, max_off - target_start))
                                state.set_conversation_scroll_offset(target_off)

                            _handle_height_change(editor)
                        else:
                            # Click on divider when no scrollbar is needed -> toggle sidebar collapse
                            _handle_ctrl_b(editor)
                            return
                    elif layout.show_runtime and col > scrollbar_col + 2:
                        total_wo = len(getattr(state, "work_orders", []))
                        cap = getattr(state.scroll, "viewport_height", 8) or 8
                        if total_wo > cap:
                            if row < 12:
                                state.scroll_runtime_up(3)
                            elif row > 24:
                                state.scroll_runtime_down(3)
                            else:
                                state.scroll_focus = "work_orders"
                        else:
                            state.scroll_focus = "work_orders"
                        _handle_height_change(editor)
                    elif col < scrollbar_col - 2:
                        state.scroll_focus = "conversation"
                        _handle_height_change(editor)

                def _handle_mouse_release(start_col: int, start_row: int, end_col: int, end_row: int, editor: Any = None) -> None:
                    """Handle mouse drag release: extract conversation text cleanly and copy to clipboard."""
                    term_size = shutil.get_terminal_size(fallback=(80, current_lines))
                    term_cols, term_lines = term_size.columns, term_size.lines
                    layout = compute_layout(
                        term_cols,
                        term_lines,
                        show_runtime=getattr(state, "runtime_panel_visible", False),
                    )
                    scrollbar_col = layout.conversation_width

                    # If drag was inside the sidebar or scrollbar track, do not copy
                    if start_col >= scrollbar_col - 1 and end_col >= scrollbar_col - 1:
                        return

                    # Verify that an actual drag occurred (different rows or moved >= 3 columns)
                    if start_row == end_row and abs(end_col - start_col) < 3:
                        return

                    # Clamp columns to conversation pane boundary (exclude divider and sidebar)
                    max_c = max(1, scrollbar_col - 2)
                    s_col = max(0, min(max_c, start_col - 1))
                    e_col = max(0, min(max_c, end_col - 1))

                    header_h = 1 if (not layout.show_runtime and layout.show_runtime_badge) else 0
                    vp_h = compute_viewport_height(term_lines, state=state)
                    r1 = max(0, min(vp_h - 1, start_row - 1 - header_h))
                    r2 = max(0, min(vp_h - 1, end_row - 1 - header_h))

                    visible_lines = getattr(state, "visible_conversation_lines", [])
                    if not visible_lines:
                        # Fallback: compute from state messages
                        from rich.text import Text
                        from cli.tui.chat import render_chat_transcript_str
                        from cli.tui.layout import slice_conversation_viewport
                        active_scroll = getattr(state, "conversation_scroll", None)
                        conv_text = render_chat_transcript_str(getattr(state, "messages", []), width=layout.conversation_width)
                        sliced = slice_conversation_viewport(
                            conv_text,
                            viewport_height=vp_h,
                            scroll=active_scroll,
                            pad=False,
                            avail_width=layout.conversation_width,
                        )
                        visible_lines = [Text.from_ansi(l).plain if "\x1b[" in l else l for l in sliced.split("\n")]

                    if not visible_lines:
                        return

                    min_r = min(r1, r2)
                    max_r = min(len(visible_lines) - 1, max(r1, r2))

                    if min_r == max_r:
                        line = visible_lines[min_r] if min_r < len(visible_lines) else ""
                        c_start = min(s_col, e_col)
                        c_end = max(s_col, e_col)
                        leading_sp = len(line) - len(line.lstrip(" "))
                        if c_start <= max(4, leading_sp + 2):
                            selected_text = line[:c_end].rstrip()
                        else:
                            selected_text = line[c_start:c_end].rstrip()
                    else:
                        extracted = []
                        is_forward = (start_row < end_row) or (start_row == end_row and start_col <= end_col)
                        first_col = s_col if is_forward else e_col
                        last_col = e_col if is_forward else s_col

                        for r in range(min_r, max_r + 1):
                            if r >= len(visible_lines):
                                break
                            line = visible_lines[r]
                            if not line.strip():
                                extracted.append("")
                                continue

                            leading_spaces = len(line) - len(line.lstrip(" "))
                            if r == min_r:
                                if first_col <= max(4, leading_spaces + 2):
                                    extracted.append(line.rstrip())
                                else:
                                    extracted.append(line[first_col:].rstrip())
                            elif r == max_r:
                                content_len = len(line.rstrip())
                                if last_col >= content_len - 2 or last_col >= max_c - 4 or last_col >= 20:
                                    extracted.append(line.rstrip())
                                else:
                                    extracted.append(line[:last_col].rstrip())
                            else:
                                extracted.append(line.rstrip())

                        # If all non-empty lines have at least 1 common leading space (from Padding((0, 1))),
                        # strip 1 leading space so top-level text is flush and lists keep relative indentation
                        non_empty = [l for l in extracted if l]
                        if non_empty and all(l.startswith(" ") for l in non_empty):
                            extracted = [l[1:] if l.startswith(" ") else l for l in extracted]

                        selected_text = "\n".join(extracted).strip("\r\n")

                    if selected_text:
                        from cli.tui.clipboard import set_clipboard_text
                        ok = set_clipboard_text(selected_text)
                        if ok:
                            lines_cnt = len(selected_text.splitlines())
                            chars_cnt = len(selected_text)
                            u = "line" if lines_cnt == 1 else "lines"
                            alert = f"[CLIPBOARD] Copied {lines_cnt} {u} ({chars_cnt:,} chars) to system clipboard."
                            if editor is not None:
                                editor.alert = alert
                                if hasattr(editor, "on_alert") and editor.on_alert:
                                    try:
                                        editor.on_alert(alert)
                                    except Exception:
                                        pass
                                if hasattr(editor, "bottom_border_renderer") and editor.has_borders:
                                    editor.redraw_line()
                            elif state is not None:
                                state.composer_alert = alert

                active_op = session.get("active_operation")
                is_awaiting_plan = (
                    getattr(state, "phase", None) == ProjectPhase.AWAITING_APPROVAL
                    or (getattr(state, "plan", None) and state.plan.get("state") == "AWAITING_APPROVAL")
                )
                if active_op:
                    cur_op = state.get_current_operation() or {}
                    active_role = cur_op.get("role") or session.get("active_role") or "Agent"
                    comp_placeholder = f"⚡ {active_role} is working... (:cancel to abort)"
                elif is_awaiting_plan:
                    comp_placeholder = (
                        "Plan ready: type :approve or 'continue' to execute..."
                    )
                else:
                    comp_placeholder = "Type a message..."

                term_size = shutil.get_terminal_size(fallback=(80, 24))
                term_cols = term_size.columns
                current_lines = term_size.lines
                layout_info = compute_layout(term_cols, state=state)
                comp_width = layout_info.conversation_width if layout_info.show_runtime else max(10, term_cols - 1)

                text = prompt_composer_input(
                    placeholder=comp_placeholder,
                    width=comp_width,
                    terminal_width=term_cols,
                    terminal_height=current_lines,
                    state=state,
                    session=session,
                    on_ctrl_k=_handle_ctrl_k,
                    on_ctrl_l=_handle_ctrl_l,
                    on_ctrl_o=_handle_ctrl_o,
                    on_ctrl_b=_handle_ctrl_b,
                    on_page_up=_handle_page_up,
                    on_page_down=_handle_page_down,
                    on_wheel_up=_handle_wheel_up,
                    on_wheel_down=_handle_wheel_down,
                    on_mouse_click=_handle_mouse_click,
                    on_mouse_release=_handle_mouse_release,
                    on_height_change=_handle_height_change,
                    on_idle=_handle_idle,
                    on_resize=_handle_resize,
                    show_footer=True,
                    live_manager=live_ws,
                    full_screen=is_tty,
                )
            except _ActiveOperationDetected as aod:
                cur_op = state.get_current_operation() or {}
                active_role = cur_op.get("role") or session.get("active_role") or "Agent"
                model_label = resolve_turn_model_attribution(state, session, role=active_role) or active_role
                session, should_exit = _stream_turn_execution(
                    adapter,
                    client,
                    session,
                    state,
                    op_id=aod.operation_id,
                    is_tty=is_tty,
                    live_manager=live_ws,
                    model_name=model_label,
                    initial_activity_desc=f"{active_role} running",
                )
                try:
                    from cli.tui.keyboard import drain_console_input
                    drain_console_input()
                except Exception:
                    pass
                if should_exit:
                    if live_ws is not None:
                        live_ws.stop()
                    break
                if not session.get("active_operation") and getattr(state, "pending_user_queue", None):
                    session, should_exit = drain_pending_user_queue(
                        adapter,
                        client,
                        session,
                        state,
                        client_timeout=state.client_timeout,
                        live_manager=live_ws,
                    )
                    if should_exit:
                        if live_ws is not None:
                            live_ws.stop()
                        break
                continue
            except _PendingQueueReady:
                session, should_exit = drain_pending_user_queue(
                    adapter,
                    client,
                    session,
                    state,
                    client_timeout=state.client_timeout,
                    live_manager=live_ws,
                )
                if should_exit:
                    if live_ws is not None:
                        live_ws.stop()
                    break
                continue
            except (EOFError, KeyboardInterrupt):
                if live_ws is not None:
                    live_ws.stop()
                if not is_tty:
                    click.echo()
                break
            try:
                state.scroll_conversation_to_bottom()
                session, should_exit = dispatch_delivery_command(
                    adapter,
                    client,
                    session,
                    text,
                    state,
                    client_timeout=state.client_timeout,
                    live_manager=live_ws,
                )
                try:
                    from cli.tui.keyboard import drain_console_input
                    drain_console_input()
                except Exception:
                    pass
                if should_exit:
                    if live_ws is not None:
                        live_ws.stop()
                    break
                if not session.get("active_operation") and getattr(state, "pending_user_queue", None) and (
                    time.monotonic() - getattr(state, "_last_queue_drain_attempt_at", 0.0)
                ) >= 0.5:
                    prev_len = len(state.pending_user_queue)
                    session, should_exit = drain_pending_user_queue(
                        adapter,
                        client,
                        session,
                        state,
                        client_timeout=state.client_timeout,
                        live_manager=live_ws,
                    )
                    if should_exit:
                        if live_ws is not None:
                            live_ws.stop()
                        break
                    if len(state.pending_user_queue) == prev_len:
                        state.composer_alert = state.composer_alert or (
                            f"Retained queued prompt (1/{prev_len}): dispatch pending"
                        )
            except KeyboardInterrupt:
                if not is_tty:
                    click.echo()
                continue
            if is_tty:
                term_size = shutil.get_terminal_size(fallback=(80, 24))
                term_cols = term_size.columns
                current_lines = term_size.lines
                layout_info = compute_layout(term_cols, state=state)
                comp_width = layout_info.conversation_width if layout_info.show_runtime else max(10, term_cols - 1)
                redraw_full_screen(
                    session,
                    state,
                    width=term_cols,
                    height=current_lines,
                    clear=False,
                    include_composer=True,
                    composer_is_active=True,
                    live_manager=live_ws,
                )
                c_row = compute_composer_cursor_row(current_lines, state=state, width=comp_width)
                sys.stdout.write(f"\x1b[{c_row};5H")
                sys.stdout.flush()
    finally:
        try:
            disable_mouse_reporting()
        except Exception:
            pass
        if live_ws is not None:
            try:
                live_ws.stop()
            except Exception:
                pass
            live_ws = None
        try:
            restore_terminal_state()
        except Exception:
            pass
        if daemon is not None and not is_attached:
            try:
                daemon.stop()
            except Exception:
                pass
            try:
                clear_daemon_pid(workspace.resolve(), os.getpid())
            except Exception:
                pass
            daemon = None
        if temporary_state is not None:
            try:
                temporary_state.cleanup()
            except Exception:
                pass
            temporary_state = None


__all__ = [
    "ActivityEntry",
    "AutonomousDeliveryState",
    "ChatMessage",
    "OperationNode",
    "PlanRevision",
    "ProjectPhase",
    "RoleStatus",
    "WorkOrderItem",
    "_build_in_progress_turn_content",
    "_compute_blocker",
    "_compute_cursor_col",
    "_compute_next_action",
    "_compute_progress",
    "_compute_run_state",
    "_default_contract",
    "_dispatch_command",
    "_ensure_utf8",
    "_get_version",
    "_run_demo",
    "_show_status",
    "_sigwinch_handler",
    "_wrap_text_to_width",
    "check_terminal_resize",
    "create_tui_adapter",
    "disable_mouse_reporting",
    "dispatch_delivery_command",
    "enable_mouse_reporting",
    "enter_alternate_screen",
    "exit_alternate_screen",
    "format_session_header",
    "get_help_str",
    "get_status_str",
    "install_resize_handler",
    "preserve_composer_buffer",
    "prompt_composer_input",
    "raw_prompt_input",
    "reconnect_and_sync",
    "redraw_full_screen",
    "render_activity_stream",
    "render_bottom_footer_bar",
    "render_bottom_footer_bar_str",
    "render_completion_surface",
    "render_composer_bottom_border",
    "render_composer_bottom_border_str",
    "render_composer_box",
    "render_composer_box_str",
    "render_composer_top_border",
    "render_composer_top_border_str",
    "render_operation_tree",
    "render_phase_banner",
    "render_plan_surface",
    "render_project_delivery_view",
    "render_roles_panel",
    "render_top_header_bar",
    "render_top_header_bar_str",
    "render_work_orders_panel",
    "resolve_tui_daemon",
    "restore_composer_focus",
    "restore_terminal_state",
    "tui",
    "_ActiveOperationDetected",
]
