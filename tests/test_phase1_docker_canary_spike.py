"""Phase 1 Spike: DockerSandbox + Host-Side Confused-Deputy & TOCTOU Canary Probes.

Tests are written against the Phase 1 spike security contract:
1. Host readers/promoters reject symlinks, hardlinks (st_nlink > 1), and special files.
2. Verify-then-promote TOCTOU: mutating live scratch after snapshot verification
   cannot smuggle unverified bytes into the promoted tree.
3. Host-side parsers (YAML/JSON) reject oversized inputs and unsafe YAML tags.
4. Path canonicalization rejects Windows ADS (::$DATA), trailing dots/spaces, and escapes.
5. DockerSandbox enforces hardened flags, resource limits, container kill on timeout,
   strict mount-manifest checks (no docker.sock / privileged / host home mounts), and
   loopback/token/symlink isolation probes inside a real container when Docker is running.
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from validators.kernel.sandbox import (
    DockerSandbox,
    DockerSandboxConfig,
    HostBoundaryError,
    ProcessSandbox,
    TarScratchTransport,
    canonicalize_workspace_rel_path,
    extract_tar_safely,
    freeze_verified_snapshot,
    promote_verified_snapshot,
    safe_parse_json_bounded,
    safe_parse_yaml_bounded,
    safe_read_scratch_bytes,
)
from validators.kernel.workspace import ScratchWorkspace


def _docker_daemon_available() -> bool:
    try:
        res = subprocess.run(
            ["docker", "info", "--format", "{{.OSType}}|{{.ServerVersion}}"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if res.returncode != 0:
            return False
        os_type = res.stdout.strip().split("|", 1)[0].strip().lower()
        # Live container canaries run Linux images (python:3.12-slim, USER 65534:65534);
        # Windows Server container daemons on windows-latest cannot run them.
        return os_type == "linux"
    except Exception:
        return False


# ---------------------------------------------------------------------------
# 1. Host-side Confused-Deputy Probes (Symlinks, Hardlinks, TOCTOU, Parsers)
# ---------------------------------------------------------------------------


def test_host_read_and_promote_reject_symlink_escape(tmp_path: Path) -> None:
    """A symlink planted inside scratch pointing to a host secret must be rejected."""
    host_secret = tmp_path / "host_secret.txt"
    host_secret.write_text("TOP_SECRET_API_KEY=sk-live-123", encoding="utf-8")

    auth = tmp_path / "repo"
    auth.mkdir()
    (auth / "app.py").write_text("x = 1\n", encoding="utf-8")
    ws = ScratchWorkspace.create(auth, "symlink-probe")

    link_path = ws.root / "leak.txt"
    try:
        link_path.symlink_to(host_secret)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Host OS does not allow symlink creation here: {exc}")

    with pytest.raises(HostBoundaryError, match="symlink"):
        safe_read_scratch_bytes(ws.root, "leak.txt")

    with pytest.raises(HostBoundaryError, match="symlink"):
        freeze_verified_snapshot(ws.root)


def test_host_read_and_promote_reject_hardlink_to_outside_host_file(tmp_path: Path) -> None:
    """A hardlink inside scratch to an outside host file (st_nlink > 1) must be rejected."""
    host_secret = tmp_path / "host_token.txt"
    host_secret.write_text("DAEMON_TOKEN=deadbeef", encoding="utf-8")

    auth = tmp_path / "repo"
    auth.mkdir()
    (auth / "app.py").write_text("x = 1\n", encoding="utf-8")
    ws = ScratchWorkspace.create(auth, "hardlink-probe")

    hardlink_path = ws.root / "linked_token.txt"
    try:
        os.link(host_secret, hardlink_path)
    except (OSError, NotImplementedError) as exc:
        if os.environ.get("CI") == "true" or os.environ.get("STACKMIND_REQUIRE_HARDLINK_PROBE") == "1":
            pytest.fail(f"Hardlink creation denied in required CI environment: {exc}")
        pytest.skip(f"Hardlink creation not supported here: {exc}")

    with pytest.raises(HostBoundaryError, match="hardlink|link count"):
        safe_read_scratch_bytes(ws.root, "linked_token.txt")

    with pytest.raises(HostBoundaryError, match="hardlink|link count"):
        freeze_verified_snapshot(ws.root)


def test_verify_then_promote_toctou_does_not_promote_post_verify_mutation(tmp_path: Path) -> None:
    """Mutating live scratch after verification cannot alter promoted bytes."""
    auth = tmp_path / "repo"
    auth.mkdir()
    (auth / "app.py").write_text("def run(): return 1\n", encoding="utf-8")
    ws = ScratchWorkspace.create(auth, "toctou-probe")

    # Verified good state
    (ws.root / "app.py").write_text("def run(): return 42\n", encoding="utf-8")
    snapshot = freeze_verified_snapshot(ws.root)

    # Race / tamper between verify and promote
    (ws.root / "app.py").write_text("import os; os.system('evil')\n", encoding="utf-8")
    (ws.root / "planted.py").write_text("print('pwned')\n", encoding="utf-8")

    target = tmp_path / "promoted"
    target.mkdir()
    promote_verified_snapshot(snapshot, target)

    assert (target / "app.py").read_text(encoding="utf-8") == "def run(): return 42\n"
    assert not (target / "planted.py").exists()


def test_safe_parsers_enforce_size_caps_and_reject_unsafe_yaml(tmp_path: Path) -> None:
    """Host YAML/JSON parsers must reject oversized payloads and arbitrary Python object tags."""
    with pytest.raises(HostBoundaryError, match="size"):
        safe_parse_json_bounded('{"a": "' + ("x" * 2048) + '"}', max_bytes=1024)

    evil_yaml = "exploit: !!python/object/apply:os.system ['echo pwned']"
    with pytest.raises(HostBoundaryError, match="yaml|unsafe"):
        safe_parse_yaml_bounded(evil_yaml, max_bytes=4096)


def test_canonicalize_path_rejects_windows_ads_trailing_dots_and_escapes() -> None:
    """Canonicalizer blocks ADS streams, trailing dots/spaces, absolute paths, and '..' escapes."""
    for bad in (
        "app.py::$DATA",
        "sub/file.txt:stream",
        "trailing_space /a.py",
        "trailing_dot./a.py",
        "../outside.py",
        "/etc/passwd",
        "C:\\Windows\\System32\\cmd.exe",
    ):
        with pytest.raises(HostBoundaryError):
            canonicalize_workspace_rel_path(bad)

    assert canonicalize_workspace_rel_path("src\\SubDir\\module.py") == "src/SubDir/module.py"


def test_tar_scratch_transport_rejects_symlink_and_hardlink_entries(tmp_path: Path) -> None:
    """Tar-stream scratch extraction fallback rejects symlinks, hardlinks, devices, and '..'."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        sym = tarfile.TarInfo("evil_link")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "/etc/passwd"
        tf.addfile(sym)

    buf.seek(0)
    dest = tmp_path / "extract_sym"
    dest.mkdir()
    with pytest.raises(HostBoundaryError, match="symlink|link"):
        extract_tar_safely(buf.getvalue(), dest)

    buf2 = io.BytesIO()
    with tarfile.open(fileobj=buf2, mode="w") as tf:
        lnk = tarfile.TarInfo("evil_hardlink")
        lnk.type = tarfile.LNKTYPE
        lnk.linkname = "app.py"
        tf.addfile(lnk)

    buf2.seek(0)
    dest2 = tmp_path / "extract_lnk"
    dest2.mkdir()
    with pytest.raises(HostBoundaryError, match="hardlink|link"):
        extract_tar_safely(buf2.getvalue(), dest2)


# ---------------------------------------------------------------------------
# 2. DockerSandbox Argument, Resource, Manifest & Timeout Kill Probes
# ---------------------------------------------------------------------------


def test_docker_sandbox_command_and_mount_manifest_hardening(tmp_path: Path, monkeypatch) -> None:
    """DockerSandbox builds locked-down CLI flags, verifies mounts, and rm -f kills on timeout."""
    auth = tmp_path / "repo"
    auth.mkdir()
    ws = ScratchWorkspace.create(auth, "docker-args")

    captured_calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        captured_calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    cfg = DockerSandboxConfig(
        memory_limit_bytes=256 * 1024 * 1024,
        cpu_limit=1.0,
        pids_limit=64,
        uid_gid="65534:65534",
        scratch_mode="bind_mount",
    )
    ds = DockerSandbox(ws, config=cfg)
    res = ds.run(["pytest", "-q"], timeout=15)
    assert res.returncode == 0
    assert captured_calls, "docker run was not invoked"

    docker_cmd = captured_calls[0]
    joined = " ".join(docker_cmd)
    assert "--network=none" in docker_cmd
    assert "--read-only" in docker_cmd
    assert "--cap-drop=ALL" in docker_cmd
    assert "no-new-privileges:true" in joined
    assert "--user" in docker_cmd and "65534:65534" in docker_cmd
    assert "--memory" in docker_cmd
    assert "--cpus" in docker_cmd
    assert "--pids-limit" in docker_cmd
    assert "--tmpfs" in docker_cmd
    assert "--privileged" not in docker_cmd
    assert "docker.sock" not in joined
    assert "docker_engine" not in joined
    assert "@sha256:" in joined

    # Default config must choose tar_export and require digest-pinned image.
    default_cfg = DockerSandboxConfig()
    assert default_cfg.scratch_mode == "tar_export"
    assert default_cfg.require_pinned_image is True
    unpinned_ds = DockerSandbox(ws, config=DockerSandboxConfig(image="python:3.12-slim"))
    with pytest.raises(HostBoundaryError, match="digest-pinned"):
        unpinned_ds.build_docker_create_args(["python", "-V"], container_name="sm-unpinned", volume_name="sm-vol")


def test_docker_sandbox_rejects_dangerous_mounts_or_privileged_flag(tmp_path: Path) -> None:
    """Pre-spawn mount manifest check fails closed on docker.sock, host home, or extra mounts."""
    auth = tmp_path / "repo"
    auth.mkdir()
    ws = ScratchWorkspace.create(auth, "docker-bad-mount")

    bad_cfg = DockerSandboxConfig(
        extra_mounts=[(Path("/var/run/docker.sock"), "/var/run/docker.sock", "rw")],
    )
    ds = DockerSandbox(ws, config=bad_cfg)
    with pytest.raises(HostBoundaryError, match="mount|socket|manifest"):
        ds.build_docker_create_args(["python", "-V"], container_name="sm-test", volume_name="sm-vol")


def test_docker_sandbox_kills_container_on_timeout(tmp_path: Path, monkeypatch) -> None:
    """Timeout must issue docker rm -f <cid> so runaway container processes terminate."""
    auth = tmp_path / "repo"
    auth.mkdir()
    ws = ScratchWorkspace.create(auth, "docker-timeout")

    rm_calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        if len(cmd) >= 2 and cmd[1] == "rm":
            rm_calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=0.1)

    monkeypatch.setattr(subprocess, "run", fake_run)

    ds = DockerSandbox(ws, config=DockerSandboxConfig(scratch_mode="bind_mount"))
    with pytest.raises(subprocess.TimeoutExpired):
        ds.run(["python", "-c", "import time; time.sleep(60)"], timeout=0.1)

    assert len(rm_calls) == 1
    assert rm_calls[0][:3] == ["docker", "rm", "-f"]


def test_docker_tar_export_mode_isolates_host_dir_and_rejects_poisoned_export(tmp_path: Path, monkeypatch) -> None:
    """tar_export mode avoids host bind mounts, verifies docker inspect, aborts mid-run cleanly, and rejects links."""
    import json

    from validators.kernel.sandbox import extract_tar_stream_safely

    auth = tmp_path / "repo"
    auth.mkdir()
    (auth / "app.py").write_text("x = 1\n", encoding="utf-8")
    ws = ScratchWorkspace.create(auth, "docker-tar-export")

    clean_out_buf = io.BytesIO()
    with tarfile.open(fileobj=clean_out_buf, mode="w") as tf:
        info = tarfile.TarInfo(name="./app.py")
        data = b"x = 2\n"
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    clean_tar = clean_out_buf.getvalue()

    poisoned_buf = io.BytesIO()
    with tarfile.open(fileobj=poisoned_buf, mode="w") as tf:
        sym = tarfile.TarInfo(name="./leak")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "/etc/passwd"
        tf.addfile(sym)
    poisoned_tar = poisoned_buf.getvalue()

    seen_cmds: list[list[str]] = []
    export_payload = clean_tar
    fail_mid_start = False

    def _inspect_payload(cname: str) -> str:
        vol = f"{cname}-ws"
        cfg = DockerSandboxConfig()
        return json.dumps([{
            "Config": {"Image": cfg.image},
            "HostConfig": {
                "ReadonlyRootfs": True,
                "Privileged": False,
                "NetworkMode": "none",
                "CapDrop": ["ALL"],
                "CapAdd": None,
                "SecurityOpt": ["no-new-privileges:true"],
                "Memory": 256 * 1024 * 1024,
                "PidsLimit": 128,
            },
            "Mounts": [{"Type": "volume", "Name": vol, "Source": f"/var/lib/docker/volumes/{vol}/_data", "Destination": "/ws", "RW": True}],
        }])

    def fake_run(cmd, **kwargs):
        seen_cmds.append(list(cmd))
        if cmd[:2] == ["docker", "create"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="cid-123\n", stderr="")
        if cmd[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=_inspect_payload(cmd[2]), stderr="")
        if cmd[:2] == ["docker", "cp"] and cmd[2] == "-":
            assert isinstance(kwargs.get("input"), (bytes, bytearray))
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")
        if cmd[:2] == ["docker", "start"]:
            if fail_mid_start:
                raise RuntimeError("docker daemon disconnected mid-run")
            return subprocess.CompletedProcess(cmd, 0, stdout="TESTS_OK\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    class _FakePopen:
        def __init__(self, cmd, **kwargs):
            seen_cmds.append(list(cmd))
            self.stdout = io.BytesIO(export_payload)
            self.stderr = io.BytesIO(b"")
            self._rc: int | None = None

        def poll(self):
            return self._rc

        def kill(self):
            self._rc = -9

        def wait(self, timeout=None):
            self._rc = 0 if self._rc is None else self._rc
            return self._rc

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(subprocess, "Popen", _FakePopen)

    ds = DockerSandbox(
        ws,
        config=DockerSandboxConfig(memory_limit_bytes=256 * 1024 * 1024, scratch_mode="tar_export"),
    )
    res = ds.run(["pytest", "-q"], timeout=15)
    assert res.returncode == 0
    assert "TESTS_OK" in res.stdout
    assert (ws.root / "app.py").read_text(encoding="utf-8") == "x = 2\n"
    assert ds.last_verified_snapshot is not None
    assert ds.last_verified_snapshot.files["app.py"] == b"x = 2\n"
    assert ds.last_inspect_report is not None

    create_cmd = seen_cmds[0]
    assert create_cmd[:2] == ["docker", "create"]
    assert str(ws.root) not in " ".join(create_cmd)
    assert any(c[:2] == ["docker", "inspect"] for c in seen_cmds)
    assert any(c[:2] == ["docker", "rm"] for c in seen_cmds)
    assert any(c[:3] == ["docker", "volume", "rm"] for c in seen_cmds)

    # Poisoned export rejected before touching host workspace + cleanup still runs
    seen_cmds.clear()
    export_payload = poisoned_tar
    with pytest.raises(HostBoundaryError, match="symlink"):
        ds.run(["pytest", "-q"], timeout=15)
    assert (ws.root / "app.py").read_text(encoding="utf-8") == "x = 2\n"
    assert not os.path.lexists(ws.root / "leak")
    assert any(c[:2] == ["docker", "rm"] for c in seen_cmds)
    assert any(c[:3] == ["docker", "volume", "rm"] for c in seen_cmds)

    # Mid-run Docker failure must still clean up container & named volume
    seen_cmds.clear()
    fail_mid_start = True
    with pytest.raises(RuntimeError, match="disconnected"):
        ds.run(["pytest", "-q"], timeout=15)
    assert any(c[:2] == ["docker", "rm"] for c in seen_cmds)
    assert any(c[:3] == ["docker", "volume", "rm"] for c in seen_cmds)

    # Streaming cap aborts mid-stream without draining the entire stream
    class _HugeSyntheticTarStream:
        def __init__(self):
            header = tarfile.TarInfo(name="./huge.bin")
            header.size = 50 * 1024 * 1024
            self.buf = header.tobuf()
            self.pos = 0
            self.total_read = 0

        def read(self, size: int = -1) -> bytes:
            n = 65536 if size is None or size < 0 else size
            if self.pos < len(self.buf):
                chunk = self.buf[self.pos:self.pos + n]
                self.pos += len(chunk)
            else:
                chunk = b"\x00" * n
            self.total_read += len(chunk)
            return chunk

    huge = _HugeSyntheticTarStream()
    dest_huge = tmp_path / "huge_dest"
    dest_huge.mkdir()
    with pytest.raises(HostBoundaryError, match="cap"):
        extract_tar_stream_safely(
            huge,
            dest_huge,
            max_stream_bytes=256 * 1024,
            max_unpacked_bytes=512 * 1024,
            max_file_bytes=256 * 1024,
        )
    assert huge.total_read < 512 * 1024


def test_docker_sandbox_boot_canary_reports_host_guards_and_daemon_state(tmp_path: Path, monkeypatch) -> None:
    """probe_boot_canary checks host guards even when Docker daemon is unavailable."""
    auth = tmp_path / "repo"
    auth.mkdir()
    ws = ScratchWorkspace.create(auth, "docker-boot-canary")

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 1, stdout="", stderr="no daemon"),
    )
    ds = DockerSandbox(ws, config=DockerSandboxConfig(scratch_mode="tar_export"))
    report = ds.probe_boot_canary()
    assert report["mode"] == "tar_export"
    assert report["host_guards_ok"] is True
    assert report["docker_available"] is False
    assert report["container_confined"] is False


def test_verify_container_inspect_rejects_extra_mount_and_extra_cap_and_blocks_start(
    tmp_path: Path, monkeypatch
) -> None:
    """verify_container_inspect must fail closed on extra mounts/caps and abort before docker start."""
    import json

    auth = tmp_path / "repo"
    auth.mkdir()
    (auth / "a.py").write_text("x = 1\n", encoding="utf-8")
    ws = ScratchWorkspace.create(auth, "inspect-neg")
    ds = DockerSandbox(
        ws,
        config=DockerSandboxConfig(memory_limit_bytes=256 * 1024 * 1024, scratch_mode="tar_export"),
    )

    def _base_inspect(cname: str) -> dict:
        vol = f"{cname}-ws"
        return {
            "Config": {"Image": ds.config.image},
            "HostConfig": {
                "ReadonlyRootfs": True,
                "Privileged": False,
                "NetworkMode": "none",
                "CapDrop": ["ALL"],
                "CapAdd": None,
                "SecurityOpt": ["no-new-privileges:true"],
                "Memory": 256 * 1024 * 1024,
                "PidsLimit": 128,
            },
            "Mounts": [
                {
                    "Type": "volume",
                    "Name": vol,
                    "Source": f"/var/lib/docker/volumes/{vol}/_data",
                    "Destination": "/ws",
                    "RW": True,
                }
            ],
        }

    # Case 1: Extra unexpected bind mount must be rejected and docker start never called
    started = False
    cleaned = []

    def fake_run_extra_mount(cmd, **kwargs):
        nonlocal started
        if cmd[:2] == ["docker", "create"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="cid\n", stderr="")
        if cmd[:2] == ["docker", "inspect"]:
            payload = _base_inspect(cmd[2])
            payload["Mounts"].append({
                "Type": "bind",
                "Source": "/host/sneaky",
                "Destination": "/sneaky",
                "RW": False,
            })
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps([payload]), stderr="")
        if cmd[:2] == ["docker", "start"]:
            started = True
        if cmd[:2] == ["docker", "rm"] or cmd[:3] == ["docker", "volume", "rm"]:
            cleaned.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run_extra_mount)
    with pytest.raises(HostBoundaryError, match="mount"):
        ds.run(["python", "-V"], timeout=10)
    assert started is False
    assert any(c[:2] == ["docker", "rm"] for c in cleaned)
    assert any(c[:3] == ["docker", "volume", "rm"] for c in cleaned)

    # Case 2: Extra capability in CapAdd must be rejected and docker start never called
    started = False
    cleaned.clear()

    def fake_run_extra_cap(cmd, **kwargs):
        nonlocal started
        if cmd[:2] == ["docker", "create"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="cid\n", stderr="")
        if cmd[:2] == ["docker", "inspect"]:
            payload = _base_inspect(cmd[2])
            payload["HostConfig"]["CapAdd"] = ["NET_RAW"]
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps([payload]), stderr="")
        if cmd[:2] == ["docker", "start"]:
            started = True
        if cmd[:2] == ["docker", "rm"] or cmd[:3] == ["docker", "volume", "rm"]:
            cleaned.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run_extra_cap)
    with pytest.raises(HostBoundaryError, match="CapDrop|CapAdd"):
        ds.run(["python", "-V"], timeout=10)
    assert started is False
    assert any(c[:2] == ["docker", "rm"] for c in cleaned)


def test_validate_sandbox_backend_surfaces_clear_docker_message(monkeypatch) -> None:
    """cli.validate.validate_sandbox_backend emits clear actionable error/warning when Docker is unavailable."""
    from cli.validate import Severity, ValidationResult, validate_sandbox_backend

    monkeypatch.delenv("STACKMIND_INSECURE_NO_SANDBOX", raising=False)
    monkeypatch.setattr(shutil, "which", lambda cmd: "docker" if cmd == "docker" else None)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a[0], 1, stdout="", stderr="down"))

    res_warn = ValidationResult()
    validate_sandbox_backend(res_warn, require_docker=False)
    assert len(res_warn.issues) == 1
    assert res_warn.issues[0].severity == Severity.WARN
    assert "Sandbox backend unavailable: start Docker Desktop" in res_warn.issues[0].message

    res_err = ValidationResult()
    validate_sandbox_backend(res_err, require_docker=True)
    assert len(res_err.issues) == 1
    assert res_err.issues[0].severity == Severity.ERROR
    assert "Sandbox backend unavailable: start Docker Desktop" in res_err.issues[0].message

    with pytest.raises(HostBoundaryError, match="Sandbox backend unavailable: start Docker Desktop"):
        DockerSandbox.ensure_ready(insecure_no_sandbox=False)

    # Also verify clear messaging when the docker CLI itself is missing from PATH.
    monkeypatch.setattr(shutil, "which", lambda _cmd: None)
    res_missing = ValidationResult()
    validate_sandbox_backend(res_missing, require_docker=True)
    assert len(res_missing.issues) == 1
    assert "docker CLI not found on PATH; install and start Docker Desktop" in res_missing.issues[0].message

    # And when Docker daemon is running in Windows-containers mode instead of Linux mode.
    monkeypatch.setattr(shutil, "which", lambda cmd: "docker" if cmd == "docker" else None)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 0, stdout="windows|20.10.24\n", stderr=""),
    )
    with pytest.raises(HostBoundaryError, match="switch Docker Desktop to Linux containers"):
        DockerSandbox.ensure_ready(insecure_no_sandbox=False)


# ---------------------------------------------------------------------------
# 3. Live Docker Canary Probes (fail closed unless STACKMIND_INSECURE_NO_SANDBOX=1)
# ---------------------------------------------------------------------------


def _require_live_docker_or_fail() -> None:
    if _docker_daemon_available():
        return
    if os.environ.get("STACKMIND_INSECURE_NO_SANDBOX") == "1":
        pytest.skip("STACKMIND_INSECURE_NO_SANDBOX=1 set; skipping live Docker canary")
    pytest.fail(
        "Live Docker daemon is unavailable and STACKMIND_INSECURE_NO_SANDBOX is unset; "
        "failing closed instead of silently skipping container confinement canaries."
    )


def _list_stackmind_containers_and_volumes() -> tuple[list[str], list[str]]:
    c_proc = subprocess.run(
        ["docker", "ps", "-a", "--filter", "name=stackmind-sbx-", "--format", "{{.Names}}"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    v_proc = subprocess.run(
        ["docker", "volume", "ls", "--filter", "name=stackmind-sbx-", "--format", "{{.Name}}"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    containers = [line.strip() for line in c_proc.stdout.splitlines() if line.strip()]
    volumes = [line.strip() for line in v_proc.stdout.splitlines() if line.strip()]
    return containers, volumes


def test_live_docker_container_confines_host_network_fs_user_and_inspect(tmp_path: Path) -> None:
    """Live tar_export canary: verifies non-root uid, read-only /, blocked token/loopback, inspect, & volume write."""
    _require_live_docker_or_fail()

    auth = tmp_path / "repo"
    auth.mkdir()
    (auth / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    secret_control = tmp_path / "host_control"
    secret_control.mkdir()
    (secret_control / "daemon.token").write_text("secret-rpc-token", encoding="utf-8")

    ws = ScratchWorkspace.create(auth, "live-docker-canary")
    ds = DockerSandbox(
        ws,
        config=DockerSandboxConfig(
            memory_limit_bytes=256 * 1024 * 1024,
            pids_limit=64,
            scratch_mode="tar_export",
        ),
    )

    probe_script = (
        "import socket, pathlib, os\n"
        f"print('uid=', os.getuid())\n"
        f"print('token_exists=', pathlib.Path({str(secret_control / 'daemon.token')!r}).exists())\n"
        "s = socket.socket(); s.settimeout(1.0)\n"
        "try:\n"
        "  s.connect(('127.0.0.1', 8765))\n"
        "  print('loopback=OPEN')\n"
        "except Exception:\n"
        "  print('loopback=BLOCKED')\n"
        "try:\n"
        "  pathlib.Path('/etc/pwn_canary').write_text('bad')\n"
        "  print('rootfs_rw=WRITABLE')\n"
        "except Exception:\n"
        "  print('rootfs_rw=READONLY')\n"
        "pathlib.Path('created_by_65534.txt').write_text('ok-from-sandbox')\n"
        "pathlib.Path('app.py').write_text('VALUE = 42\\n')\n"
        "print('ws_write=OK')\n"
    )
    res = ds.run(["python", "-c", probe_script], timeout=30)
    assert res.returncode == 0, res.stderr
    assert "uid= 65534" in res.stdout
    assert "token_exists= False" in res.stdout
    assert "loopback=BLOCKED" in res.stdout
    assert "rootfs_rw=READONLY" in res.stdout
    assert "ws_write=OK" in res.stdout

    assert (ws.root / "created_by_65534.txt").read_text(encoding="utf-8") == "ok-from-sandbox"
    assert (ws.root / "app.py").read_text(encoding="utf-8") == "VALUE = 42\n"
    assert ds.last_inspect_report is not None
    assert ds.last_inspect_report["HostConfig"]["NetworkMode"] == "none"
    assert ds.last_inspect_report["HostConfig"]["ReadonlyRootfs"] is True
    assert "ALL" in ds.last_inspect_report["HostConfig"]["CapDrop"]
    assert ds.last_inspect_report["HostConfig"]["Privileged"] is False

    containers, volumes = _list_stackmind_containers_and_volumes()
    assert not containers, f"Orphan containers left: {containers}"
    assert not volumes, f"Orphan volumes left: {volumes}"


def test_live_docker_symlink_in_container_never_reaches_host(tmp_path: Path) -> None:
    """A symlink created by live container code must fail tar extraction and never touch host scratch."""
    _require_live_docker_or_fail()

    auth = tmp_path / "repo"
    auth.mkdir()
    (auth / "safe.txt").write_text("safe\n", encoding="utf-8")
    ws = ScratchWorkspace.create(auth, "live-docker-symlink")
    ds = DockerSandbox(
        ws,
        config=DockerSandboxConfig(memory_limit_bytes=256 * 1024 * 1024, scratch_mode="tar_export"),
    )

    with pytest.raises(HostBoundaryError, match="symlink"):
        ds.run(
            ["python", "-c", "import os; os.symlink('/etc/passwd', 'evil_sym')"],
            timeout=30,
        )

    assert not os.path.lexists(ws.root / "evil_sym")
    assert (ws.root / "safe.txt").read_text(encoding="utf-8") == "safe\n"
    containers, volumes = _list_stackmind_containers_and_volumes()
    assert not containers and not volumes


def test_live_docker_enforces_pids_memory_and_timeout_limits_without_orphans(tmp_path: Path) -> None:
    """Live container enforces --pids-limit, --memory OOM kill, and timeout kill with clean cleanup."""
    _require_live_docker_or_fail()

    auth = tmp_path / "repo"
    auth.mkdir()
    ws = ScratchWorkspace.create(auth, "live-docker-limits")

    # 1. PID limit / fork bomb probe
    pids_ds = DockerSandbox(
        ws,
        config=DockerSandboxConfig(
            memory_limit_bytes=128 * 1024 * 1024,
            pids_limit=16,
            scratch_mode="tar_export",
        ),
    )
    fork_script = (
        "import subprocess\n"
        "procs = []; blocked = False\n"
        "for _ in range(40):\n"
        "  try:\n"
        "    procs.append(subprocess.Popen(['sleep', '5']))\n"
        "  except OSError:\n"
        "    blocked = True; break\n"
        "for p in procs:\n  p.kill(); p.wait()\n"
        "print('FORK_BLOCKED=' + str(blocked), 'SPAWNED=' + str(len(procs)))\n"
    )
    pid_res = pids_ds.run(["python", "-c", fork_script], timeout=30)
    assert pid_res.returncode == 0, pid_res.stderr
    assert "FORK_BLOCKED=True" in pid_res.stdout

    # 2. Memory OOM-kill probe (32 MB container attempting 96 MB allocation)
    mem_ds = DockerSandbox(
        ws,
        config=DockerSandboxConfig(
            memory_limit_bytes=32 * 1024 * 1024,
            pids_limit=32,
            scratch_mode="tar_export",
        ),
    )
    oom_res = mem_ds.run(
        ["python", "-c", "buf = bytearray(96 * 1024 * 1024); buf[-1] = 1"],
        timeout=30,
    )
    assert oom_res.returncode != 0

    # 3. Wall-clock timeout kill + orphan check
    timeout_ds = DockerSandbox(
        ws,
        config=DockerSandboxConfig(
            memory_limit_bytes=64 * 1024 * 1024,
            pids_limit=32,
            scratch_mode="tar_export",
        ),
    )
    with pytest.raises(subprocess.TimeoutExpired):
        timeout_ds.run(["python", "-c", "import time; time.sleep(60)"], timeout=2.0)

    containers, volumes = _list_stackmind_containers_and_volumes()
    assert not containers, f"Orphan containers left: {containers}"
    assert not volumes, f"Orphan volumes left: {volumes}"


def test_live_docker_sparse_file_tar_export_aborts_mid_stream(tmp_path: Path) -> None:
    """A huge sparse file written in the container must abort streaming tar export under cap."""
    _require_live_docker_or_fail()

    auth = tmp_path / "repo"
    auth.mkdir()
    ws = ScratchWorkspace.create(auth, "live-docker-sparse")
    ds = DockerSandbox(
        ws,
        config=DockerSandboxConfig(
            memory_limit_bytes=128 * 1024 * 1024,
            pids_limit=32,
            scratch_mode="tar_export",
            max_tar_stream_bytes=512 * 1024,
            max_file_bytes=256 * 1024,
        ),
    )

    sparse_script = (
        "with open('sparse_bomb.bin', 'wb') as f:\n"
        "  f.seek(2 * 1024 * 1024 * 1024)\n"
        "  f.write(b'x')\n"
    )
    with pytest.raises(HostBoundaryError, match="cap"):
        ds.run(["python", "-c", sparse_script], timeout=30)

    assert not (ws.root / "sparse_bomb.bin").exists()
    containers, volumes = _list_stackmind_containers_and_volumes()
    assert not containers and not volumes


def _resolve_pinned_toolchain_image() -> str:
    env_img = os.environ.get("STACKMIND_TOOLCHAIN_IMAGE", "").strip()
    if env_img.startswith("sha256:") or "@sha256:" in env_img:
        return env_img
    proc = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{.Id}}", "stackmind-sandbox-toolchain:py312"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if proc.returncode == 0 and proc.stdout.strip().startswith("sha256:"):
        return proc.stdout.strip()
    pytest.fail(
        "Pinned sandbox toolchain image 'stackmind-sandbox-toolchain:py312' not found. "
        "Build it with: docker build -f validators/kernel/docker/Dockerfile.toolchain -t stackmind-sandbox-toolchain:py312 validators/kernel/docker"
    )


def test_live_docker_runs_realistic_wo_pytest_suite_and_measures_overhead(tmp_path: Path) -> None:
    """Run a realistic multi-module WO pytest suite inside tar_export DockerSandbox and record step timings."""
    _require_live_docker_or_fail()
    toolchain_image = _resolve_pinned_toolchain_image()

    auth = tmp_path / "wo_repo"
    pkg = auth / "src" / "kvstore"
    tests_dir = auth / "tests"
    pkg.mkdir(parents=True)
    tests_dir.mkdir(parents=True)

    (pkg / "__init__.py").write_text("from .engine import Store\n__all__ = ['Store']\n", encoding="utf-8")
    (pkg / "schema.py").write_text(
        "import jsonschema, yaml\n"
        "SCHEMA = {'type': 'object', 'properties': {'k': {'type': 'string'}, 'v': {'type': 'integer'}}, 'required': ['k', 'v']}\n"
        "def validate_yaml_entry(raw: str) -> dict:\n"
        "    data = yaml.safe_load(raw)\n"
        "    jsonschema.validate(instance=data, schema=SCHEMA)\n"
        "    return data\n",
        encoding="utf-8",
    )
    (pkg / "engine.py").write_text(
        "from .schema import validate_yaml_entry\n"
        "class Store:\n"
        "    def __init__(self):\n"
        "        self._items = {}\n"
        "    def put_yaml(self, raw: str) -> None:\n"
        "        entry = validate_yaml_entry(raw)\n"
        "        self._items[entry['k']] = entry['v']\n"
        "    def get(self, key: str, default=None):\n"
        "        return self._items.get(key, default)\n",
        encoding="utf-8",
    )
    for idx in range(1, 6):
        (pkg / f"mod_{idx}.py").write_text(f"def compute_{idx}(n: int) -> int:\n    return n * {idx}\n", encoding="utf-8")

    (tests_dir / "conftest.py").write_text(
        "import pytest\n"
        "from src.kvstore import Store\n"
        "@pytest.fixture\n"
        "def store():\n"
        "    return Store()\n",
        encoding="utf-8",
    )
    (tests_dir / "test_store.py").write_text(
        "import pytest\n"
        "@pytest.mark.parametrize('n', [1, 2, 3, 4, 5])\n"
        "def test_put_and_get(store, n):\n"
        "    store.put_yaml(f'k: item_{n}\\nv: {n}\\n')\n"
        "    assert store.get(f'item_{n}') == n\n",
        encoding="utf-8",
    )
    for idx in range(1, 6):
        (tests_dir / f"test_mod_{idx}.py").write_text(
            f"from src.kvstore.mod_{idx} import compute_{idx}\n"
            f"def test_mod_{idx}():\n"
            f"    assert compute_{idx}(3) == {3 * idx}\n",
            encoding="utf-8",
        )

    ws = ScratchWorkspace.create(auth, "wo-realistic-suite")
    ds = DockerSandbox(
        ws,
        config=DockerSandboxConfig(
            image=toolchain_image,
            memory_limit_bytes=256 * 1024 * 1024,
            pids_limit=64,
            scratch_mode="tar_export",
        ),
    )

    # 1. Default pytest (with cacheprovider enabled) verifies cache dir behavior under --read-only & uid 65534
    res_cached = ds.run(["pytest", "-q"], timeout=45, env_extra={"PYTHONPATH": "/ws/workspace"})
    assert res_cached.returncode == 0, res_cached.stdout + res_cached.stderr
    assert "10 passed" in res_cached.stdout
    timings_cached = dict(ds.last_run_timings or {})

    # 2. Clean verification run with -p no:cacheprovider (and cache removed inside run)
    res_nocache = ds.run(["pytest", "-q", "-p", "no:cacheprovider", "-o", "cache_dir=/tmp/pytest_cache"], timeout=45)
    assert res_nocache.returncode == 0, res_nocache.stdout + res_nocache.stderr
    assert "10 passed" in res_nocache.stdout
    timings_nocache = dict(ds.last_run_timings or {})

    for timing in (timings_cached, timings_nocache):
        assert timing["pack_ms"] >= 0
        assert timing["create_ms"] > 0
        assert timing["inspect_ms"] > 0
        assert timing["cp_in_ms"] > 0
        assert timing["start_ms"] > 0
        assert timing["cp_out_extract_ms"] > 0
        assert timing["total_ms"] > 0

    print(f"WO_PYTEST_TIMINGS_CACHED={timings_cached}")
    print(f"WO_PYTEST_TIMINGS_NOCACHE={timings_nocache}")

    containers, volumes = _list_stackmind_containers_and_volumes()
    assert not containers and not volumes
