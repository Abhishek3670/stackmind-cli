"""Tests for the registered zero-bypass terminal client command."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from click.testing import CliRunner

from cli.main import cli
from validators.kernel.daemon import LocalDaemon
from validators.kernel.tui.adapter import StackMindTuiAdapter


class _RecordingClient:
    def __init__(self) -> None:
        self.turns: list[tuple[str, str]] = []
        self.pauses: list[str] = []
        self.resumes: list[str] = []
        self.cancels: list[str] = []
        self.approvals: list[tuple[str, bool, str]] = []
        self.turn_calls: list[dict[str, Any]] = []
        self.sessions: dict[str, dict[str, Any]] = {
            "session-1": {
                "session_id": "session-1",
                "state": "RUNNING",
                "provider": "daemon",
                "agent": "codex",
                "workspace": ".",
                "contract": {"allow": ["src/*"], "deny": ["boot/*"], "write_mode": "governed"},
            }
        }
        self.events_list: list[dict[str, Any]] = [
            {"sequence": 1, "name": "session.started", "payload": {}},
            {"sequence": 2, "name": "tool_call.read", "payload": {"path": "src/main.py"}},
        ]

    def turn(self, session_id: str, prompt: str, **params: object) -> dict[str, object]:
        self.turns.append((session_id, prompt))
        self.turn_calls.append({"session_id": session_id, "prompt": prompt, "params": params})
        return {"operation_id": "operation-1"}

    def get_session(self, session_id: str) -> dict[str, Any]:
        return self.sessions.get(session_id, {"session_id": session_id, "state": "RUNNING", "provider": "daemon"})

    def pause(self, session_id: str) -> dict[str, Any]:
        self.pauses.append(session_id)
        return {"session_id": session_id, "state": "PAUSED", "provider": "daemon"}

    def resume(self, session_id: str) -> dict[str, Any]:
        self.resumes.append(session_id)
        return {"session_id": session_id, "state": "RUNNING", "provider": "daemon"}

    def run_resume(self, session_id: str, run_id: str | None = None) -> dict[str, Any]:
        self.resumes.append(session_id)
        return {"run_id": run_id or "run-1", "phase": "EXECUTING"}

    def cancel(self, session_id: str) -> dict[str, Any]:
        self.cancels.append(session_id)
        return {"session_id": session_id, "state": "CANCELLED", "provider": "daemon"}

    def approve(self, session_id: str, approved: bool, reason: str = "") -> dict[str, Any]:
        self.approvals.append((session_id, approved, reason))
        return {"session_id": session_id, "approved": approved, "reason": reason}

    def events(self, session_id: str, after: int = 0) -> list[dict[str, Any]]:
        del session_id
        return [e for e in self.events_list if e["sequence"] > after]


def test_tui_command_is_registered_and_has_help():
    result = CliRunner().invoke(cli, ["tui", "--help"])

    assert result.exit_code == 0
    assert "--daemon-url" in result.output
    assert "--agent" in result.output
    assert "-a" in result.output
    assert "--workspace" in result.output
    assert "-w" in result.output
    assert "--demo" in result.output


def test_tui_demo_starts_and_stops_its_managed_daemon(tmp_path: Path):
    result = CliRunner().invoke(cli, ["tui", "--demo", "--workspace", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "StackMind TUI demo" in result.output
    assert "Session" in result.output
    assert "Verification:" in result.output
    assert "Diff:" in result.output


def test_adapter_routes_all_interactive_commands():
    client = _RecordingClient()
    adapter = StackMindTuiAdapter(client)  # type: ignore[arg-type]

    # Turns
    adapter.command("hello runtime", session_id="session-1")
    adapter.command(":prompt approved prompt", session_id="session-1")
    adapter.command(":goal Build user authentication", session_id="session-1")
    assert client.turns == [
        ("session-1", "hello runtime"),
        ("session-1", "approved prompt"),
        ("session-1", "Build user authentication"),
    ]
    raw_call = client.turn_calls[0]
    assert raw_call["params"]["role"] == "architecture"
    assert raw_call["params"]["agent_id"] == "claude"

    prompt_call = client.turn_calls[1]
    assert prompt_call["params"]["role"] == "architecture"
    assert prompt_call["params"]["agent_id"] == "claude"

    goal_call = client.turn_calls[2]
    assert goal_call["params"]["role"] == "architecture"
    assert goal_call["params"]["agent_id"] == "claude"

    # Empty :goal raises ValueError
    import pytest
    with pytest.raises(ValueError, match="goal description required"):
        adapter.command(":goal", session_id="session-1")

    # Status
    status = adapter.command(":status", session_id="session-1")
    assert status["session_id"] == "session-1"

    # Pause / Resume / Cancel
    paused = adapter.command(":pause", session_id="session-1")
    assert paused["state"] == "PAUSED"
    assert client.pauses == ["session-1"]

    resumed = adapter.command(":resume", session_id="session-1")
    assert resumed["state"] == "RUNNING"
    assert client.resumes == ["session-1"]

    cancelled = adapter.command(":cancel", session_id="session-1")
    assert cancelled["state"] == "CANCELLED"
    assert client.cancels == ["session-1"]

    # Diff & Matrix
    diff = adapter.command(":diff", session_id="session-1")
    assert "No staged daemon diff" in diff

    matrix = adapter.command(":matrix", session_id="session-1")
    assert "Scope: PASS" in matrix

    # Approve & Reject
    adapter.command(":approve verified changes", session_id="session-1")
    assert client.approvals[-1] == ("session-1", True, "verified changes")

    adapter.command(":reject out of scope", session_id="session-1")
    assert client.approvals[-1] == ("session-1", False, "out of scope")

    # Events
    events = adapter.command(":events", session_id="session-1")
    assert len(events) == 2


def test_tui_repl_interactive_session_execution(tmp_path: Path):
    user_inputs = "\n".join([
        ":help",
        ":goal",
        ":status",
        ":contract",
        ":matrix",
        ":diff",
        ":events",
        ":approve ready to ship",
        ":reject needs work",
        ":pause",
        ":resume",
        ":goal build a secure login feature",
        "do something safe",
        ":cancel",
        ":exit",
    ]) + "\n"

    with LocalDaemon(tmp_path / "daemon", port=0) as daemon:
        result = CliRunner().invoke(
            cli,
            ["tui", "--daemon-url", daemon.url, "--workspace", str(tmp_path), "--yes"],
            input=user_inputs,
        )

    assert result.exit_code == 0, result.output
    assert "Available commands:" in result.output
    assert ":goal <request>" in result.output
    assert "Usage: :goal <product goal or feature request>" in result.output
    assert "[CONTRACT BOUNDARY HUD]" in result.output
    assert "Scope: PASS" in result.output
    assert "Approval recorded." in result.output
    assert "Rejection recorded." in result.output
    assert "Session PAUSED" in result.output
    assert "Session RUNNING" in result.output
    assert "Turn submitted to the governed daemon" in result.output


def test_tui_with_explicit_daemon_url(tmp_path: Path):
    with LocalDaemon(tmp_path / "daemon", port=0) as daemon:
        user_inputs = ":status\n:exit\n"
        result = CliRunner().invoke(
            cli,
            ["tui", "--daemon-url", daemon.url, "--workspace", str(tmp_path), "--yes"],
            input=user_inputs,
        )
        assert result.exit_code == 0, result.output
        assert "Session" in result.output


def test_dispatch_delivery_command_routes_colon_commands_to_conversation_viewport():
    """Verify colon commands append user message and system response to state.messages (WO-055)."""
    from cli.tui.app import dispatch_delivery_command
    from cli.tui.state import AutonomousDeliveryState, RoleStatus, WorkOrderItem

    client = _RecordingClient()
    adapter = StackMindTuiAdapter(client)  # type: ignore[arg-type]
    session = {"session_id": "session-1", "workspace": ".", "contract": {"allow": ["src/*"]}}
    state = AutonomousDeliveryState(session_id="session-1")
    state.roles["Backend"] = RoleStatus("Backend", "Codex", state="ACTIVE")
    state.work_orders.append(WorkOrderItem(id="WO-055", title="TUI Fixes", status="ACTIVE"))

    # 1. Test :help
    dispatch_delivery_command(adapter, client, session, ":help", state)
    assert state.messages[-2].role == "user"
    assert state.messages[-2].content == ":help"
    assert state.messages[-1].role == "system"
    assert "Available commands:" in state.messages[-1].content

    # 2. Test :roles
    dispatch_delivery_command(adapter, client, session, ":roles", state)
    assert state.messages[-2].role == "user"
    assert state.messages[-2].content == ":roles"
    assert state.messages[-1].role == "system"
    assert "AGENT ROLES" in state.messages[-1].content
    assert "Backend" in state.messages[-1].content

    # 3. Test :status
    dispatch_delivery_command(adapter, client, session, ":status", state)
    assert state.messages[-2].role == "user"
    assert state.messages[-2].content == ":status"
    assert state.messages[-1].role == "system"
    assert "session-1" in state.messages[-1].content
    assert "CONTRACT BOUNDARY HUD" not in state.messages[-1].content
    assert "AGENTS" not in state.messages[-1].content
    assert "WORK ORDERS" not in state.messages[-1].content
    assert "ACTIVITY" not in state.messages[-1].content

    # 4. Test :contract
    dispatch_delivery_command(adapter, client, session, ":contract", state)
    assert state.messages[-2].role == "user"
    assert state.messages[-2].content == ":contract"
    assert state.messages[-1].role == "system"
    assert "CONTRACT BOUNDARY HUD" in state.messages[-1].content

    # 5. Test :wo
    dispatch_delivery_command(adapter, client, session, ":wo", state)
    assert state.messages[-2].role == "user"
    assert state.messages[-2].content == ":wo"
    assert state.messages[-1].role == "system"
    assert "WORK ORDERS" in state.messages[-1].content
    assert "WO-055" in state.messages[-1].content

    # 6. Test :matrix
    dispatch_delivery_command(adapter, client, session, ":matrix", state)
    assert state.messages[-2].role == "user"
    assert state.messages[-2].content == ":matrix"
    assert state.messages[-1].role == "system"
    assert "VERIFICATION MATRIX" in state.messages[-1].content or "Scope:" in state.messages[-1].content

    # 7. Test :diff
    dispatch_delivery_command(adapter, client, session, ":diff", state)
    assert state.messages[-2].role == "user"
    assert state.messages[-2].content == ":diff"
    assert state.messages[-1].role == "system"

    # 8. Test :tree
    dispatch_delivery_command(adapter, client, session, ":tree", state)
    assert state.messages[-2].role == "user"
    assert state.messages[-2].content == ":tree"
    assert state.messages[-1].role == "system"
    assert "Architecture" in state.messages[-1].content


def test_colon_commands_suppress_stdout_echo_in_tty_mode(monkeypatch):
    """Verify that when sys.stdout.isatty() is True, raw click.echo is suppressed to keep layout intact (WO-055)."""
    import sys
    from cli.tui.app import dispatch_delivery_command
    from cli.tui.state import AutonomousDeliveryState

    client = _RecordingClient()
    adapter = StackMindTuiAdapter(client)  # type: ignore[arg-type]
    session = {"session_id": "session-1", "workspace": "."}
    state = AutonomousDeliveryState(session_id="session-1")

    # Simulate TTY environment
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    echoed: list[str] = []
    monkeypatch.setattr("click.echo", lambda *args, **kwargs: echoed.append(str(args)))

    dispatch_delivery_command(adapter, client, session, ":roles", state)
    # Output must be stored in state.messages
    assert len(state.messages) == 2
    assert state.messages[0].content == ":roles"
    assert "AGENT ROLES" in state.messages[1].content
    # But click.echo must NOT have been called in TTY mode
    assert len(echoed) == 0


def test_continue_in_autonomous_execution_routes_to_resume():
    """Verify entering 'continue' during autonomous execution routes to :resume instead of a chat turn."""
    from cli.tui.app import dispatch_delivery_command
    from cli.tui.state import AutonomousDeliveryState, ProjectPhase, WorkOrderItem

    client = _RecordingClient()
    adapter = StackMindTuiAdapter(client)  # type: ignore[arg-type]
    session = {"session_id": "session-1", "workspace": "."}
    state = AutonomousDeliveryState(session_id="session-1")
    state.phase = ProjectPhase.AUTONOMOUS_EXECUTION
    state.work_orders.append(WorkOrderItem(id="WO-005", title="QA Fixes", status="ACTIVE"))

    dispatch_delivery_command(adapter, client, session, "continue", state)
    assert len(client.resumes) > 0
    assert state.messages[-2].content == ":resume"
    assert "Session RUNNING" in state.messages[-1].content


def test_tui_harden_mode_flag_fails_closed_when_insecure_or_docker_unavailable(tmp_path: Path, monkeypatch):
    """stackmind tui --harden-mode rejects STACKMIND_INSECURE_NO_SANDBOX=1 and missing Docker Linux engine."""
    from validators.kernel.sandbox import DockerSandbox, HostBoundaryError

    help_res = CliRunner().invoke(cli, ["tui", "--help"])
    assert help_res.exit_code == 0
    assert "--harden-mode" in help_res.output

    monkeypatch.setenv("STACKMIND_INSECURE_NO_SANDBOX", "1")
    res_insecure = CliRunner().invoke(cli, ["tui", "--harden-mode", "--workspace", str(tmp_path), "--yes"])
    assert res_insecure.exit_code != 0
    assert "STACKMIND_INSECURE_NO_SANDBOX=1" in res_insecure.output

    monkeypatch.delenv("STACKMIND_INSECURE_NO_SANDBOX", raising=False)
    monkeypatch.delenv("STACKMIND_SANDBOX_BACKEND", raising=False)
    monkeypatch.delenv("STACKMIND_CONTROL_STORE_V2", raising=False)

    def _fail_ready(*, insecure_no_sandbox: bool = False):
        raise HostBoundaryError("Sandbox backend unavailable: start Docker Desktop")

    monkeypatch.setattr(DockerSandbox, "ensure_ready", staticmethod(_fail_ready))
    res_no_docker = CliRunner().invoke(cli, ["tui", "--harden-mode", "--workspace", str(tmp_path), "--yes"])
    assert res_no_docker.exit_code != 0
    assert "start Docker Desktop" in res_no_docker.output
    # Env must be restored cleanly after fail-closed exit.
    assert "STACKMIND_SANDBOX_BACKEND" not in os.environ
    assert "STACKMIND_CONTROL_STORE_V2" not in os.environ


def test_tui_harden_mode_enforces_flags_migrates_and_rejects_unhardened_daemon(tmp_path: Path, monkeypatch):
    """--harden-mode enables docker+v2, migrates ControlStore, and refuses unhardened daemon reuse."""
    from cli.daemon import daemon_health, daemon_trust_status
    from validators.kernel.control_store import ControlStore
    from validators.kernel.sandbox import DockerSandbox

    monkeypatch.setenv("STACKMIND_HOME", str(tmp_path / "sm_home"))
    monkeypatch.delenv("STACKMIND_INSECURE_NO_SANDBOX", raising=False)
    monkeypatch.setattr(DockerSandbox, "ensure_ready", staticmethod(lambda *, insecure_no_sandbox=False: None))

    # Pre-seed a v1 contract in .sync so we verify automatic migration under --harden-mode.
    (tmp_path / ".sync" / "contracts").mkdir(parents=True)
    (tmp_path / ".sync" / "contracts" / "WO-001.yaml").write_text("work_order: WO-001\n", encoding="utf-8")

    # 1. Start an unhardened daemon (default process/v1) and verify --daemon-url refuses it.
    monkeypatch.setenv("STACKMIND_SANDBOX_BACKEND", "process")
    monkeypatch.setenv("STACKMIND_CONTROL_STORE_V2", "0")
    with LocalDaemon(tmp_path / "unhardened_daemon", port=0) as unhardened:
        assert daemon_health(unhardened.url) == {"status": "ok", "sessions": 0}
        trust_off = daemon_trust_status(unhardened.url)
        assert trust_off is not None and trust_off["hardened"] is False

        monkeypatch.setattr("cli.main.prepare_project", lambda *_a, **_k: None)
        res_bad_url = CliRunner().invoke(
            cli,
            ["tui", "--harden-mode", "--daemon-url", unhardened.url, "--workspace", str(tmp_path), "--yes"],
            input=":exit\n",
        )
        assert res_bad_url.exit_code != 0
        assert "not running in hardened mode" in res_bad_url.output

        # 2. Without --daemon-url when DEFAULT_DAEMON_PORT holds an unhardened daemon,
        #    --harden-mode ignores it, starts a dedicated hardened daemon, and enables both flags.
        monkeypatch.setattr("cli.daemon.DEFAULT_DAEMON_PORT", unhardened.address[1])
        seen: dict[str, object] = {}

        def fake_tui_app(*_args, **kwargs):
            seen["daemon_url"] = kwargs["daemon_url"]
            seen["sandbox_env"] = os.environ.get("STACKMIND_SANDBOX_BACKEND")
            seen["v2_env"] = os.environ.get("STACKMIND_CONTROL_STORE_V2")
            seen["trust"] = daemon_trust_status(kwargs["daemon_url"])

        monkeypatch.setattr("cli.main.tui_app", fake_tui_app)
        monkeypatch.setattr("cli.main.check_provider_configuration", lambda *_a, **_k: None)

        res_ok = CliRunner().invoke(
            cli,
            ["tui", "--harden-mode", "--workspace", str(tmp_path), "--yes"],
        )
        assert res_ok.exit_code == 0, res_ok.output
        assert "Hardened mode enabled" in res_ok.output
        assert seen["daemon_url"] != unhardened.url
        assert seen["sandbox_env"] == "docker"
        assert seen["v2_env"] == "1"
        assert isinstance(seen["trust"], dict) and seen["trust"]["hardened"] is True
        # Existing .sync contracts were migrated to ControlStore.
        assert "WO-001" in ControlStore.for_project(tmp_path).read_control_text("contracts/WO-001.yaml")
