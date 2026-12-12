from __future__ import annotations

import json

import click
import pytest
from click.testing import CliRunner

import cli.main as main_module
import cli.tui_startup as startup
from cli.init import init
from cli.main import cli


def _disable_graph_build(monkeypatch):
    monkeypatch.setattr(startup, "graph_needs_build", lambda _workspace: True)
    monkeypatch.setattr(startup, "build_knowledge_graph", lambda _workspace: None)


def test_empty_project_is_initialized_validated_and_graph_prepared(tmp_path, monkeypatch):
    _disable_graph_build(monkeypatch)
    startup.prepare_project(tmp_path, yes=False, interactive=False)
    assert (tmp_path / ".sync" / "runtime" / "TREE.yaml").is_file()
    # AGENTS.md is internal runtime metadata, not in product root
    assert not (tmp_path / "AGENTS.md").is_file()
    assert not (tmp_path / "README.md").is_file()
    assert (tmp_path / ".gitignore").is_file()


def test_adoption_preserves_existing_project_files_and_is_idempotent(tmp_path, monkeypatch):
    originals = {
        "README.md": "# User README\nOriginal content.\n",
        "CHANGELOG.md": "# Changelog\nHistorical entry.\n",
        "PLAN.md": "# Project plan\nPrivate roadmap.\n",
        "VERSION": "release-channel: canary\n",
        ".gitignore": "build/\n*.local\n",
    }
    for name, contents in originals.items():
        (tmp_path / name).write_text(contents, encoding="utf-8")

    _disable_graph_build(monkeypatch)
    startup.prepare_project(tmp_path, yes=True, interactive=False)

    # AGENTS.md is not created in product root (it's internal)
    assert not (tmp_path / "AGENTS.md").is_file()
    for name in ("CHANGELOG.md", "PLAN.md", "VERSION", "README.md"):
        assert (tmp_path / name).read_text(encoding="utf-8") == originals[name]
    ignore = (tmp_path / ".gitignore").read_text(encoding="utf-8")
    assert "build/" in ignore and "*.local" in ignore
    assert ignore.count(".sync/") == 1
    assert ignore.count("graphify-out/") == 1


def test_noninteractive_adoption_requires_explicit_confirmation(tmp_path):
    (tmp_path / "README.md").write_text("# Existing", encoding="utf-8")
    with pytest.raises(click.ClickException, match="--yes"):
        startup.prepare_project(tmp_path, yes=False, interactive=False)
    assert not (tmp_path / ".sync").exists()


def test_orphaned_stackmind_marker_is_not_treated_as_empty(tmp_path, monkeypatch):
    (tmp_path / ".sync-ref").write_text("abc123\n", encoding="utf-8")
    monkeypatch.setattr(
        startup, "build_knowledge_graph", lambda _workspace: pytest.fail("must not build")
    )
    with pytest.raises(click.ClickException, match="not treated as empty"):
        startup.prepare_project(tmp_path, yes=True, interactive=False)
    assert not (tmp_path / ".sync").exists()


def test_existing_runtime_validation_failure_gates_graph_and_launch(tmp_path, monkeypatch):
    init(tmp_path, no_git=True)
    tree = tmp_path / ".sync" / "runtime" / "TREE.yaml"
    tree.unlink()
    monkeypatch.setattr(
        startup, "build_knowledge_graph", lambda _workspace: pytest.fail("must not build")
    )
    with pytest.raises(click.ClickException, match="validation failed"):
        startup.prepare_project(tmp_path, yes=False, interactive=False)


def test_existing_runtime_repairs_only_safe_missing_generated_markers(tmp_path, monkeypatch):
    init(tmp_path, no_git=True)
    marker = tmp_path / ".sync" / "runtime" / "drafts" / ".gitkeep"
    marker.unlink()
    _disable_graph_build(monkeypatch)
    startup.prepare_project(tmp_path, yes=False, interactive=False)
    assert marker.is_file()


def test_graph_is_current_when_persisted_ir_matches_source(tmp_path, monkeypatch):
    init(tmp_path, no_git=True)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "example.py").write_text(
        "def hello():\n    return 'hi'\n", encoding="utf-8"
    )
    assert startup.graph_needs_build(tmp_path)
    startup.build_knowledge_graph(tmp_path)
    assert not startup.graph_needs_build(tmp_path)
    (tmp_path / "src" / "example.py").write_text(
        "def hello():\n    return 'changed'\n", encoding="utf-8"
    )
    assert startup.graph_needs_build(tmp_path)


def test_invalid_derived_graph_node_is_rebuilt_from_source(tmp_path, monkeypatch):
    from validators.knowledge.storage import knowledge_root

    init(tmp_path, no_git=True)
    (tmp_path / "app.py").write_text("def hello():\n    return 1\n", encoding="utf-8")
    startup.build_knowledge_graph(tmp_path)
    node = next((knowledge_root(tmp_path) / "nodes").rglob("*.json"))
    node.write_text("{broken", encoding="utf-8")
    startup.prepare_project(tmp_path, yes=False, interactive=False)
    assert json.loads(node.read_text(encoding="utf-8"))


def test_cli_orders_readiness_before_existing_tui_launch(tmp_path, monkeypatch):
    order = []
    monkeypatch.setattr(
        main_module, "prepare_project", lambda *args, **kwargs: order.append("project")
    )
    monkeypatch.setattr(
        main_module, "check_provider_configuration", lambda *_: order.append("provider")
    )
    monkeypatch.setattr(
        main_module,
        "ensure_daemon",
        lambda *_args, **_kwargs: (order.append("daemon") or None, "http://localhost:9999"),
    )
    monkeypatch.setattr(
        main_module,
        "tui_app",
        click.Command("fake-tui", callback=lambda **kwargs: order.append("tui")),
    )
    result = CliRunner().invoke(cli, ["tui", "--workspace", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert order == ["project", "daemon", "provider", "tui"]
    assert "Launching StackMind TUI" in result.output


def test_cli_runs_real_project_preparation_before_launch(tmp_path, monkeypatch):
    init(tmp_path, no_git=True)
    (tmp_path / "app.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
    startup.build_knowledge_graph(tmp_path)
    order = []
    monkeypatch.setattr(
        main_module, "ensure_daemon", lambda *_args, **_kwargs: (None, "http://local")
    )
    monkeypatch.setattr(
        main_module, "check_provider_configuration", lambda *_: order.append("provider")
    )
    monkeypatch.setattr(
        main_module, "tui_app", click.Command("fake-tui", callback=lambda **_: order.append("tui"))
    )
    result = CliRunner().invoke(cli, ["tui", "--workspace", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert "Validating StackMind project" in result.output
    assert "Knowledge graph is current" in result.output
    assert order == ["provider", "tui"]


def test_graph_build_failure_prevents_daemon_and_tui_launch(tmp_path, monkeypatch):
    monkeypatch.setattr(
        startup,
        "build_knowledge_graph",
        lambda _workspace: (_ for _ in ()).throw(RuntimeError("build failed")),
    )
    monkeypatch.setattr(
        main_module, "ensure_daemon", lambda *_args, **_kwargs: pytest.fail("must not start daemon")
    )
    result = CliRunner().invoke(cli, ["tui", "--workspace", str(tmp_path)])
    assert result.exit_code != 0
    assert "graph preparation failed" in result.output.lower()
    assert "TUI was not launched" in result.output


def test_provider_failure_cleans_owned_daemon_and_gates_tui(tmp_path, monkeypatch):
    stopped = []
    daemon = type("OwnedDaemon", (), {"stop": lambda self: stopped.append(True)})()
    monkeypatch.setattr(main_module, "prepare_project", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        main_module, "ensure_daemon", lambda *_args, **_kwargs: (daemon, "http://local")
    )
    monkeypatch.setattr(
        main_module,
        "check_provider_configuration",
        lambda *_: (_ for _ in ()).throw(click.ClickException("provider missing")),
    )
    monkeypatch.setattr(
        main_module,
        "tui_app",
        click.Command("fake-tui", callback=lambda **_: pytest.fail("must not launch")),
    )
    result = CliRunner().invoke(cli, ["tui", "--workspace", str(tmp_path)])
    assert result.exit_code != 0
    assert "provider missing" in result.output
    assert stopped == [True]


def test_provider_configuration_error_is_distinct_from_availability(tmp_path):
    from validators.kernel.settings import get_default_settings

    settings = get_default_settings()
    settings.roles["architecture"] = {"provider": "openai", "model": "gpt-4o"}
    path = tmp_path / ".sync" / "settings.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(settings.to_dict()), encoding="utf-8")
    with pytest.raises(click.ClickException, match="separate from provider or model availability"):
        startup.check_provider_configuration(tmp_path)


def test_provider_auto_enables_when_role_is_bound_with_credentials(tmp_path):
    from validators.kernel.settings import get_default_settings

    settings = get_default_settings()
    settings.providers["custom"].enabled = False
    settings.providers["custom"].api_key = "test-key"
    settings.providers["custom"].models = ["test-model"]
    settings.roles["architecture"] = {"provider": "custom", "model": "test-model"}
    path = tmp_path / ".sync" / "settings.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(settings.to_dict()), encoding="utf-8")

    startup.check_provider_configuration(tmp_path)
    updated = json.loads(path.read_text(encoding="utf-8"))
    assert updated["providers"]["custom"]["enabled"] is True


def test_provider_defaults_are_checked_without_creating_configuration(tmp_path):
    startup.check_provider_configuration(tmp_path)
    assert not (tmp_path / ".sync" / "settings.json").exists()
    assert not (tmp_path / "settings.json").exists()


def test_daemon_reuses_healthy_endpoint_without_starting(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(startup, "_wait_for_health", lambda url, timeout: calls.append(url) or True)
    monkeypatch.setattr("cli.daemon.daemon_trust_status", lambda _url: {"hardened": True})
    daemon, url = startup.ensure_daemon(tmp_path, "http://daemon.test")
    assert daemon is None
    assert url == "http://daemon.test"
    assert calls == ["http://daemon.test"]


def test_daemon_starts_on_ephemeral_port_after_port_conflict(tmp_path, monkeypatch):
    from validators.kernel import daemon as daemon_module

    started = []

    class FakeDaemon:
        def __init__(self, _state, port):
            self.port = port
            self.address = ("127.0.0.1", 43210)
            self.url = "http://127.0.0.1:43210"

        def start(self):
            started.append(self.port)
            if self.port != 0:
                raise OSError("port conflict")
            return self

        def stop(self):
            pass

    monkeypatch.setattr(daemon_module, "LocalDaemon", FakeDaemon)
    monkeypatch.setattr(startup, "_wait_for_health", lambda _url, _timeout: True)
    monkeypatch.setattr("cli.daemon.daemon_health", lambda _url: None)
    daemon, url = startup.ensure_daemon(tmp_path, None)
    assert daemon is not None
    assert url == "http://127.0.0.1:43210"
    assert started == [8765, 0]


def test_daemon_readiness_timeout_stops_owned_process_and_clears_pid(tmp_path, monkeypatch):
    from cli.daemon import read_daemon_pid
    from validators.kernel import daemon as daemon_module

    class FakeDaemon:
        address = ("127.0.0.1", 43211)
        url = "http://127.0.0.1:43211"
        stopped = False

        def __init__(self, *_args, **_kwargs):
            pass

        def start(self):
            return self

        def stop(self):
            self.stopped = True

    fake = FakeDaemon()
    monkeypatch.setattr(daemon_module, "LocalDaemon", lambda *_args, **_kwargs: fake)
    monkeypatch.setattr("cli.daemon.daemon_health", lambda _url: None)
    monkeypatch.setattr(startup, "_wait_for_health", lambda _url, _timeout: False)
    with pytest.raises(click.ClickException, match="did not report healthy"):
        startup.ensure_daemon(tmp_path, None, timeout=0.01)
    assert fake.stopped
    assert read_daemon_pid(tmp_path)[0] is None


def test_daemon_startup_failure_is_actionable(tmp_path, monkeypatch):
    from validators.kernel import daemon as daemon_module

    class BrokenDaemon:
        def __init__(self, *_args, **_kwargs):
            pass

        def start(self):
            raise RuntimeError("listener failed")

    monkeypatch.setattr(daemon_module, "LocalDaemon", BrokenDaemon)
    monkeypatch.setattr("cli.daemon.daemon_health", lambda _url: None)
    with pytest.raises(click.ClickException, match="Could not start StackMind daemon"):
        startup.ensure_daemon(tmp_path, None)


def test_unhealthy_explicit_daemon_is_not_replaced(tmp_path, monkeypatch):
    from validators.kernel import daemon as daemon_module

    monkeypatch.setattr("cli.daemon.daemon_health", lambda _url: None)
    monkeypatch.setattr(startup, "_wait_for_health", lambda _url, _timeout: False)
    monkeypatch.setattr(
        daemon_module,
        "LocalDaemon",
        lambda *_args, **_kwargs: pytest.fail("explicit daemon URL must not start another daemon"),
    )
    with pytest.raises(click.ClickException, match="did not become healthy"):
        startup.ensure_daemon(tmp_path, "http://external", timeout=0.01)


def test_keyboard_interrupt_still_cleans_up_owned_daemon(tmp_path, monkeypatch):
    stopped = []
    daemon = type("OwnedDaemon", (), {"stop": lambda self: stopped.append(True)})()
    monkeypatch.setattr(main_module, "prepare_project", lambda *args, **kwargs: None)
    monkeypatch.setattr(main_module, "check_provider_configuration", lambda *_: None)
    monkeypatch.setattr(
        main_module, "ensure_daemon", lambda *_args, **_kwargs: (daemon, "http://local")
    )
    monkeypatch.setattr(
        main_module,
        "tui_app",
        click.Command("fake-tui", callback=lambda **_: (_ for _ in ()).throw(KeyboardInterrupt())),
    )
    result = CliRunner().invoke(cli, ["tui", "--workspace", str(tmp_path)])
    assert result.exit_code != 0
    assert stopped == [True]


def test_keyboard_interrupt_during_health_wait_stops_daemon_and_clears_pid(tmp_path, monkeypatch):
    from cli.daemon import read_daemon_pid
    from validators.kernel import daemon as daemon_module

    class FakeDaemon:
        address = ("127.0.0.1", 43212)
        url = "http://127.0.0.1:43212"
        stopped = False

        def __init__(self, *_args, **_kwargs):
            pass

        def start(self):
            return self

        def stop(self):
            self.stopped = True

    fake = FakeDaemon()
    monkeypatch.setattr(daemon_module, "LocalDaemon", lambda *_args, **_kwargs: fake)
    monkeypatch.setattr("cli.daemon.daemon_health", lambda _url: None)
    monkeypatch.setattr(
        startup,
        "_wait_for_health",
        lambda _url, _timeout: (_ for _ in ()).throw(KeyboardInterrupt()),
    )
    with pytest.raises(KeyboardInterrupt):
        startup.ensure_daemon(tmp_path, None, timeout=0.01)
    assert fake.stopped
    assert read_daemon_pid(tmp_path)[0] is None


def test_workspace_argument_rejects_a_file(tmp_path):
    target = tmp_path / "notadir.txt"
    target.write_text("x", encoding="utf-8")
    result = CliRunner().invoke(cli, ["tui", "--workspace", str(target)])
    assert result.exit_code == 2
    assert "Directory" in result.output


# ── Git initialization contract ──────────────────────────────────


def _git(args: list[str], cwd) -> tuple[int, str]:
    import subprocess

    completed = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        env={
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null",
            "HOME": str(cwd),
        },
    )
    return completed.returncode, completed.stdout.strip()


def test_empty_project_tui_creates_git_repo_with_initial_commit(tmp_path, monkeypatch):
    _disable_graph_build(monkeypatch)
    startup.prepare_project(tmp_path, yes=False, interactive=False)

    assert (tmp_path / ".git").is_dir()
    code, log = _git(["log", "--oneline"], tmp_path)
    assert code == 0
    assert log.endswith("Initial stackmind runtime")
    code, files = _git(["show", "--name-only", "--format="], tmp_path)
    committed = set(files.splitlines())
    assert ".gitignore" in committed
    assert "README.md" not in committed
    assert "CHANGELOG.md" not in committed
    assert "VERSION" not in committed
    # .sync has its own repository and is never tracked by the outer one
    assert not any(name.startswith(".sync/") for name in committed)
    assert (_git(["-C", ".sync", "log", "--oneline"], tmp_path)[0]) == 0


def test_repeated_tui_runs_do_not_create_redundant_commits(tmp_path, monkeypatch):
    _disable_graph_build(monkeypatch)
    startup.prepare_project(tmp_path, yes=False, interactive=False)
    first_count = int(_git(["rev-list", "--count", "HEAD"], tmp_path)[1])

    (tmp_path / "user_note.txt").write_text("mine\n", encoding="utf-8")
    startup.prepare_project(tmp_path, yes=False, interactive=False)

    assert int(_git(["rev-list", "--count", "HEAD"], tmp_path)[1]) == first_count
    status = _git(["status", "--porcelain"], tmp_path)[1]
    assert "?? user_note.txt" in status  # user files never staged


def test_adoption_with_existing_history_never_adds_commits_or_stages(tmp_path, monkeypatch):
    import subprocess

    (tmp_path / "README.md").write_text("# Mine\n", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=str(tmp_path), check=True, capture_output=True)
    subprocess.run(["git", "add", "README.md"], cwd=str(tmp_path), check=True)
    subprocess.run(
        ["git", "-c", "user.name=u", "-c", "user.email=u@u", "commit", "-m", "user history"],
        cwd=str(tmp_path), check=True, capture_output=True,
    )
    (tmp_path / "dirty.txt").write_text("unstaged work\n", encoding="utf-8")

    _disable_graph_build(monkeypatch)
    startup.prepare_project(tmp_path, yes=True, interactive=False)

    code, log = _git(["log", "--oneline"], tmp_path)
    assert code == 0
    assert log.count("\n") == 0 and log.endswith("user history")
    assert "?? dirty.txt" in _git(["status", "--porcelain"], tmp_path)[1]
    readme = (tmp_path / "README.md").read_text(encoding="utf-8")
    assert readme.startswith("# Mine\n")  # original content preserved
    assert "<!-- stackmind-runtime:start -->" not in readme


def test_adoption_into_non_repo_directory_touches_no_git(tmp_path, monkeypatch):
    (tmp_path / "README.md").write_text("# Mine\n", encoding="utf-8")
    _disable_graph_build(monkeypatch)
    startup.prepare_project(tmp_path, yes=True, interactive=False)
    assert not (tmp_path / ".git").exists()
    assert (tmp_path / ".sync").is_dir()


def test_init_git_stages_only_stackmind_files_not_user_changes(tmp_path, monkeypatch):
    from cli.init import init_git

    (tmp_path / "user_file.txt").write_text("precious\n", encoding="utf-8")
    (tmp_path / ".gitignore").write_text(".sync/\n", encoding="utf-8")
    (tmp_path / "PLAN.md").write_text("# stackmind\n", encoding="utf-8")

    assert init_git(tmp_path) is True

    code, files = _git(["show", "--name-only", "--format="], tmp_path)
    assert code == 0
    assert set(files.splitlines()) == {".gitignore", "PLAN.md"}
    assert "?? user_file.txt" in _git(["status", "--porcelain"], tmp_path)[1]


def test_init_git_skips_commit_when_history_exists(tmp_path, monkeypatch):
    import subprocess

    subprocess.run(["git", "init"], cwd=str(tmp_path), check=True, capture_output=True)
    (tmp_path / "seed.txt").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "add", "seed.txt"], cwd=str(tmp_path), check=True)
    subprocess.run(
        ["git", "-c", "user.name=u", "-c", "user.email=u@u", "commit", "-m", "seed"],
        cwd=str(tmp_path), check=True, capture_output=True,
    )
    (tmp_path / "PLAN.md").write_text("# stackmind\n", encoding="utf-8")

    from cli.init import init_git

    assert init_git(tmp_path) is True
    code, log = _git(["log", "--oneline"], tmp_path)
    assert log.count("\n") == 0 and log.endswith("seed")
    # the new stackmind file was not staged either
    assert "?? PLAN.md" in _git(["status", "--porcelain"], tmp_path)[1]


def test_init_git_commit_failure_returns_false_not_raise(tmp_path, monkeypatch):
    from cli.init import init as _unused
    import cli.init as init_module
    from cli.init import init_git

    # A git wrapper that fails `git commit` simulates hook/identity failure.
    (tmp_path / "PLAN.md").write_text("# stackmind\n", encoding="utf-8")
    calls = {"committed": False}

    real_run = init_module.subprocess.run

    def failing_commit(args, **kwargs):
        if args[:2] == ["git", "commit"]:
            calls["committed"] = True
            raise init_module.subprocess.CalledProcessError(1, args)
        return real_run(args, **kwargs)

    monkeypatch.setattr(init_module.subprocess, "run", failing_commit)
    assert init_git(tmp_path) is False
    assert calls["committed"]
    # repo exists and file remains on disk: recoverable, nothing destroyed
    assert (tmp_path / ".git").is_dir()
    assert (tmp_path / "PLAN.md").read_text(encoding="utf-8") == "# stackmind\n"


def test_init_git_paths_with_spaces(tmp_path, monkeypatch):
    project = tmp_path / "my spaced project"
    project.mkdir()
    _disable_graph_build(monkeypatch)
    startup.prepare_project(project, yes=False, interactive=False)
    code, log = _git(["log", "--oneline"], project)
    assert code == 0
    assert log.endswith("Initial stackmind runtime")
