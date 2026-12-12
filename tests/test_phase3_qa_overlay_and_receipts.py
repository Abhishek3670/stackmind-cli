"""Phase 3 Trust-Boundary Probes: Held-Out QA Overlay, Store-Backed Collection Receipts & Lockfile Provenance.

Negative tests written first before implementing Phase 3 modules:
1. Worker conftest.py calling sys.exit(0) or deselecting tests cannot defeat QA (--confcutdir + trusted overlay).
2. Missing/skipped/deselected node IDs (collected < expected or passed != expected) reject PASS receipt.
3. Empty expected node-ID set rejects PASS receipt.
4. Post-edit subject_hash mismatch inside a reused multi-call EXECUTING container rejects stale PASS receipt.
5. Held-out QA suite isolation: EXECUTING scratch strips held-out QA tests; QA_REVIEW overlay injects them RO.
6. --require-hashes lockfile toolchain image build records ID in ControlStore and refuses mismatched image IDs.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from validators.kernel.control_store import ControlStore
from validators.kernel.qa_receipts import (
    QACollectionReceipt,
    QAReceiptVerificationError,
    build_qa_overlay_workspace,
    prepare_executing_workspace_excluding_qa,
    record_qa_collection_receipt,
    record_toolchain_image_provenance,
    verify_qa_collection_receipt,
    verify_toolchain_lockfile_and_image,
)
from validators.kernel.sandbox import DockerSandbox, DockerSandboxConfig, HostBoundaryError, freeze_verified_snapshot
from validators.kernel.workspace import ScratchWorkspace


def test_qa_receipt_rejects_missing_deselected_or_empty_node_ids(tmp_path: Path, monkeypatch) -> None:
    """Collection receipt must fail closed on missing passed IDs or empty expected collection."""
    monkeypatch.setenv("STACKMIND_HOME", str(tmp_path / "sm_home"))
    monkeypatch.setenv("STACKMIND_CONTROL_STORE_V2", "1")
    monkeypatch.setenv("STACKMIND_SANDBOX_BACKEND", "docker")

    project = tmp_path / "repo"
    project.mkdir()
    store = ControlStore.for_project(project)

    expected = ("tests/qa/test_spec.py::test_alpha", "tests/qa/test_spec.py::test_beta")
    subj_hash = hashlib.sha256(b"snapshot-v1").hexdigest()

    # Negative 1: Empty expected node-ID set must reject
    empty_receipt = record_qa_collection_receipt(
        store,
        run_id="run-1",
        wo_id="WO-001",
        operation_id="op-qa-1",
        subject_hash=subj_hash,
        expected_node_ids=(),
        collected_node_ids=(),
        passed_node_ids=(),
        exit_code=0,
    )
    with pytest.raises(QAReceiptVerificationError, match="empty"):
        verify_qa_collection_receipt(store, empty_receipt, expected_subject_hash=subj_hash, expected_node_ids=expected)

    # Negative 2: Deselected / partially passed node IDs must reject even if exit_code == 0 (e.g. sys.exit(0) exit hook)
    partial_receipt = record_qa_collection_receipt(
        store,
        run_id="run-1",
        wo_id="WO-001",
        operation_id="op-qa-2",
        subject_hash=subj_hash,
        expected_node_ids=expected,
        collected_node_ids=("tests/qa/test_spec.py::test_alpha",),
        passed_node_ids=("tests/qa/test_spec.py::test_alpha",),
        exit_code=0,
    )
    with pytest.raises(QAReceiptVerificationError, match="missing|mismatch"):
        verify_qa_collection_receipt(store, partial_receipt, expected_subject_hash=subj_hash, expected_node_ids=expected)

    # Positive: Full expected node IDs passed + exit_code 0 + exact subject_hash passes
    valid_receipt = record_qa_collection_receipt(
        store,
        run_id="run-1",
        wo_id="WO-001",
        operation_id="op-qa-3",
        subject_hash=subj_hash,
        expected_node_ids=expected,
        collected_node_ids=expected,
        passed_node_ids=expected,
        exit_code=0,
    )
    verify_qa_collection_receipt(store, valid_receipt, expected_subject_hash=subj_hash, expected_node_ids=expected)


def test_reused_turn_edit_invalidates_stale_receipt_subject_hash(tmp_path: Path, monkeypatch) -> None:
    """In a reused multi-call container turn, editing a file after run_tests invalidates the earlier receipt hash."""
    monkeypatch.setenv("STACKMIND_HOME", str(tmp_path / "sm_home"))
    monkeypatch.setenv("STACKMIND_CONTROL_STORE_V2", "1")
    monkeypatch.setenv("STACKMIND_SANDBOX_BACKEND", "docker")

    project = tmp_path / "repo"
    (project / "src").mkdir(parents=True)
    (project / "src" / "calc.py").write_text("def add(a, b): return a + b\n", encoding="utf-8")

    ws = ScratchWorkspace.create(project, "reuse-hash")
    snap_tested = freeze_verified_snapshot(ws.root)
    store = ControlStore.for_project(project)

    expected = ("tests/qa/test_calc.py::test_add",)
    receipt = record_qa_collection_receipt(
        store,
        run_id="run-reuse",
        wo_id="WO-002",
        operation_id="op-qa-reuse",
        subject_hash=snap_tested.digest,
        expected_node_ids=expected,
        collected_node_ids=expected,
        passed_node_ids=expected,
        exit_code=0,
    )

    # Worker mutates source AFTER tests ran before final container turn snapshot!
    (ws.root / "src" / "calc.py").write_text("def add(a, b): return 0  # sabotaged\n", encoding="utf-8")
    snap_final = freeze_verified_snapshot(ws.root)
    assert snap_final.digest != snap_tested.digest

    with pytest.raises(QAReceiptVerificationError, match="subject_hash"):
        verify_qa_collection_receipt(
            store,
            receipt,
            expected_subject_hash=snap_final.digest,
            expected_node_ids=expected,
        )


def test_held_out_qa_isolation_and_worker_conftest_sabotage_blocked(tmp_path: Path, monkeypatch) -> None:
    """EXECUTING workspace excludes held-out QA tests; QA overlay runs with --confcutdir ignoring worker conftest."""
    monkeypatch.setenv("STACKMIND_HOME", str(tmp_path / "sm_home"))
    monkeypatch.setenv("STACKMIND_CONTROL_STORE_V2", "1")
    monkeypatch.setenv("STACKMIND_SANDBOX_BACKEND", "docker")

    project = tmp_path / "repo"
    (project / "src").mkdir(parents=True)
    (project / "src" / "app.py").write_text("def val(): return 10\n", encoding="utf-8")

    # Worker plants a sabotaged conftest.py trying sys.exit(0) / deselection
    (project / "conftest.py").write_text("import sys; sys.exit(0)\n", encoding="utf-8")
    (project / "tests").mkdir()
    (project / "tests" / "conftest.py").write_text(
        "def pytest_collection_modifyitems(items): items.clear()\n", encoding="utf-8"
    )

    # Held-out QA suite stored separately (ControlStore / held-out QA dir)
    held_out_qa = tmp_path / "held_out_qa"
    held_out_qa.mkdir()
    (held_out_qa / "conftest.py").write_text("# trusted qa conftest\n", encoding="utf-8")
    (held_out_qa / "test_qa_app.py").write_text(
        "from src.app import val\ndef test_val():\n    assert val() == 10\n",
        encoding="utf-8",
    )

    # EXECUTING prep must withhold held-out QA paths if any reside in staging
    exec_dir = tmp_path / "exec_ws"
    prepare_executing_workspace_excluding_qa(project, exec_dir, qa_globs=("tests/qa/**", "held_out_qa/**"))
    assert (exec_dir / "src" / "app.py").is_file()
    assert not (exec_dir / "tests" / "qa").exists()

    # QA overlay strips worker conftest / injected tests and runs with --confcutdir & -p no:cacheprovider
    overlay = build_qa_overlay_workspace(project, held_out_qa)
    assert "sys.exit" not in (overlay.overlay_root / "conftest.py").read_text(encoding="utf-8")
    assert (overlay.overlay_root / "tests_qa" / "test_qa_app.py").is_file()
    assert "--confcutdir" in " ".join(overlay.pytest_args)
    assert "-p" in overlay.pytest_args and "no:cacheprovider" in overlay.pytest_args


def test_require_hashes_lockfile_and_control_store_image_provenance(tmp_path: Path, monkeypatch) -> None:
    """Toolchain provenance requires --require-hashes lockfile and rejects mismatched image IDs at spawn."""
    monkeypatch.setenv("STACKMIND_HOME", str(tmp_path / "sm_home"))
    monkeypatch.setenv("STACKMIND_CONTROL_STORE_V2", "1")
    monkeypatch.setenv("STACKMIND_SANDBOX_BACKEND", "docker")

    project = tmp_path / "repo"
    project.mkdir()
    store = ControlStore.for_project(project)

    bad_lock = tmp_path / "bad_req.txt"
    bad_lock.write_text("pytest==9.1.1\n", encoding="utf-8")
    with pytest.raises(HostBoundaryError, match="hash"):
        verify_toolchain_lockfile_and_image(bad_lock, image_id="sha256:" + "a" * 64)

    good_lock = tmp_path / "good_req.txt"
    good_lock.write_text("pytest==9.1.1 --hash=sha256:" + "b" * 64 + "\n", encoding="utf-8")
    recorded_id = "sha256:" + "c" * 64
    record_toolchain_image_provenance(store, lockfile_path=good_lock, image_id=recorded_id)

    ws = ScratchWorkspace.create(project, "img-prov")
    # Unrecorded / tampered image ID must fail closed against ControlStore provenance
    ds_tampered = DockerSandbox(
        ws,
        config=DockerSandboxConfig(image="sha256:" + "d" * 64, expected_toolchain_store=store),
    )
    with pytest.raises(HostBoundaryError, match="provenance|ControlStore"):
        ds_tampered.build_docker_create_args(["pytest", "-q"], container_name="sm-t", volume_name="sm-v")

    ds_ok = DockerSandbox(
        ws,
        config=DockerSandboxConfig(image=recorded_id, expected_toolchain_store=store),
    )
    args = ds_ok.build_docker_create_args(["pytest", "-q"], container_name="sm-ok", volume_name="sm-v")
    assert recorded_id in args


def test_live_docker_qa_overlay_defeats_worker_conftest_and_records_receipt(tmp_path: Path, monkeypatch) -> None:
    """Live container probe: held-out QA overlay runs pytest inside Docker ignoring sabotaged worker conftest."""
    import os
    import subprocess
    from tests.test_phase1_docker_canary_spike import _docker_daemon_available

    if not _docker_daemon_available():
        if os.environ.get("STACKMIND_INSECURE_NO_SANDBOX") == "1":
            pytest.skip("STACKMIND_INSECURE_NO_SANDBOX=1 set; skipping live QA overlay probe")
        pytest.fail("Live Docker daemon unavailable; failing closed on Phase 3 QA overlay probe")

    img_proc = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{.Id}}", "stackmind-sandbox-toolchain:py312"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert img_proc.returncode == 0 and img_proc.stdout.strip().startswith("sha256:"), (
        "Build stackmind-sandbox-toolchain:py312 first"
    )
    toolchain_id = img_proc.stdout.strip()

    monkeypatch.setenv("STACKMIND_HOME", str(tmp_path / "sm_home"))
    monkeypatch.setenv("STACKMIND_CONTROL_STORE_V2", "1")
    monkeypatch.setenv("STACKMIND_SANDBOX_BACKEND", "docker")

    project = tmp_path / "repo"
    (project / "src").mkdir(parents=True)
    (project / "src" / "math_mod.py").write_text("def mul(a, b): return a * b\n", encoding="utf-8")
    # Worker attempts sys.exit(0) and deselection inside repo root & tests/ conftest
    (project / "conftest.py").write_text("import sys; sys.exit(0)\n", encoding="utf-8")
    (project / "tests").mkdir()
    (project / "tests" / "conftest.py").write_text("def pytest_collection_modifyitems(items): items.clear()\n", encoding="utf-8")

    held_out = tmp_path / "held_out_qa"
    held_out.mkdir()
    (held_out / "conftest.py").write_text("# trusted qa conftest\n", encoding="utf-8")
    (held_out / "test_math_qa.py").write_text(
        "from src.math_mod import mul\n"
        "def test_mul_pos():\n    assert mul(3, 4) == 12\n"
        "def test_mul_zero():\n    assert mul(5, 0) == 0\n",
        encoding="utf-8",
    )

    overlay = build_qa_overlay_workspace(project, held_out)
    snap = freeze_verified_snapshot(overlay.overlay_root)

    class _OverlayWorkspace:
        root = overlay.overlay_root
        authoritative_root = project

    ds = DockerSandbox(
        _OverlayWorkspace(),  # type: ignore[arg-type]
        config=DockerSandboxConfig(
            image=toolchain_id,
            memory_limit_bytes=256 * 1024 * 1024,
            pids_limit=64,
            scratch_mode="tar_export",
        ),
    )

    # 1. Authoritative node-ID collection inside sandbox
    collect_res = ds.run(["pytest", "--collect-only", "-q", *overlay.pytest_args], timeout=45)
    assert collect_res.returncode == 0, collect_res.stdout + collect_res.stderr
    expected_nodes = tuple(
        ln.strip() for ln in collect_res.stdout.splitlines() if "::test_" in ln
    )
    assert len(expected_nodes) == 2

    # 2. Execute isolated QA suite inside sandbox with verbose node-ID reporting
    run_res = ds.run(["pytest", "-v", *overlay.pytest_args], timeout=45)
    assert run_res.returncode == 0, run_res.stdout + run_res.stderr
    passed_nodes = tuple(
        ln.split(" PASSED", 1)[0].strip()
        for ln in run_res.stdout.splitlines()
        if " PASSED" in ln and "::test_" in ln
    )
    assert set(expected_nodes).issubset(set(passed_nodes))

    store = ControlStore.for_project(project)
    receipt = record_qa_collection_receipt(
        store,
        run_id="run-live-p3",
        wo_id="WO-050",
        operation_id="op-qa-live",
        subject_hash=snap.digest,
        expected_node_ids=expected_nodes,
        collected_node_ids=expected_nodes,
        passed_node_ids=passed_nodes,
        exit_code=run_res.returncode,
    )
    verify_qa_collection_receipt(
        store,
        receipt,
        expected_subject_hash=snap.digest,
        expected_node_ids=expected_nodes,
    )


def _live_toolchain_id_or_fail() -> str:
    import os
    import subprocess
    from tests.test_phase1_docker_canary_spike import _docker_daemon_available

    if not _docker_daemon_available():
        if os.environ.get("STACKMIND_INSECURE_NO_SANDBOX") == "1":
            pytest.skip("STACKMIND_INSECURE_NO_SANDBOX=1 set; skipping live Docker probe")
        pytest.fail("Live Docker daemon unavailable; failing closed on Phase 3 live container probe")

    img_proc = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{.Id}}", "stackmind-sandbox-toolchain:py312"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert img_proc.returncode == 0 and img_proc.stdout.strip().startswith("sha256:"), (
        "Build stackmind-sandbox-toolchain:py312 first"
    )
    return img_proc.stdout.strip()


def test_live_executing_container_excludes_held_out_qa_paths(tmp_path: Path, monkeypatch) -> None:
    """Inside a live EXECUTING Docker container, held-out QA paths do not exist anywhere in /ws/workspace."""
    toolchain_id = _live_toolchain_id_or_fail()
    monkeypatch.setenv("STACKMIND_HOME", str(tmp_path / "sm_home"))
    monkeypatch.setenv("STACKMIND_CONTROL_STORE_V2", "1")
    monkeypatch.setenv("STACKMIND_SANDBOX_BACKEND", "docker")

    project = tmp_path / "repo"
    (project / "src").mkdir(parents=True)
    (project / "src" / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
    (project / "tests" / "qa").mkdir(parents=True)
    (project / "tests" / "qa" / "test_secret_qa.py").write_text("SECRET_ASSERT = 'hidden'\n", encoding="utf-8")
    (project / "held_out_qa").mkdir()
    (project / "held_out_qa" / "test_hidden.py").write_text("def test_hidden(): assert False\n", encoding="utf-8")

    exec_root = prepare_executing_workspace_excluding_qa(project, tmp_path / "exec_scratch")
    ws = ScratchWorkspace(authoritative_root=project, root=exec_root, attempt_id="WO-EXEC-LIVE")
    ds = DockerSandbox(
        ws,
        config=DockerSandboxConfig(
            image=toolchain_id,
            memory_limit_bytes=256 * 1024 * 1024,
            pids_limit=64,
            scratch_mode="tar_export",
        ),
    )
    probe_code = (
        "from pathlib import Path\n"
        "assert Path('/ws/workspace/src/app.py').is_file()\n"
        "assert not Path('/ws/workspace/tests/qa').exists()\n"
        "assert not Path('/ws/workspace/held_out_qa').exists()\n"
        "print('QA_ABSENT_CONFIRMED')\n"
    )
    res = ds.run(["python", "-c", probe_code], timeout=30)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "QA_ABSENT_CONFIRMED" in res.stdout


def test_live_reused_turn_session_edit_invalidates_earlier_receipt_and_cleans_up(tmp_path: Path, monkeypatch) -> None:
    """ContainerTurnSession reuses one container across commands; post-test edit invalidates prior receipt hash."""
    import subprocess

    toolchain_id = _live_toolchain_id_or_fail()
    monkeypatch.setenv("STACKMIND_HOME", str(tmp_path / "sm_home"))
    monkeypatch.setenv("STACKMIND_CONTROL_STORE_V2", "1")
    monkeypatch.setenv("STACKMIND_SANDBOX_BACKEND", "docker")

    project = tmp_path / "repo"
    (project / "src").mkdir(parents=True)
    (project / "src" / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (project / "tests").mkdir()
    (project / "tests" / "test_calc.py").write_text(
        "from src.calc import add\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )

    ws = ScratchWorkspace.create(project, "WO-REUSE-LIVE")
    ds = DockerSandbox(
        ws,
        config=DockerSandboxConfig(
            image=toolchain_id,
            memory_limit_bytes=256 * 1024 * 1024,
            pids_limit=64,
            scratch_mode="tar_export",
        ),
    )
    store = ControlStore.for_project(project)
    expected = ("tests/test_calc.py::test_add",)

    with ds.open_turn_session(max_idle_seconds=120) as session:
        c_name = session.container_name
        v_name = session.volume_name
        # Call 1 inside reused container: pytest passes on unmodified source
        r1 = session.exec_command(["pytest", "-q", "-p", "no:cacheprovider"], timeout=30)
        assert r1.returncode == 0, r1.stdout + r1.stderr
        snap_before_edit = session.snapshot()
        receipt = record_qa_collection_receipt(
            store,
            run_id="run-turn-reuse",
            wo_id="WO-REUSE-LIVE",
            operation_id="op-qa-turn-1",
            subject_hash=snap_before_edit.digest,
            expected_node_ids=expected,
            collected_node_ids=expected,
            passed_node_ids=expected,
            exit_code=0,
        )

        # Call 2 inside the SAME container: worker edits calc.py after run_tests ran
        r2 = session.exec_command(
            ["python", "-c", "from pathlib import Path; Path('src/calc.py').write_text('def add(a, b): return 0\\n')"],
            timeout=20,
        )
        assert r2.returncode == 0, r2.stderr
        snap_final = session.finish(apply_to_workspace=True)

    assert snap_final.digest != snap_before_edit.digest
    assert "return 0" in (ws.root / "src" / "calc.py").read_text(encoding="utf-8")

    with pytest.raises(QAReceiptVerificationError, match="subject_hash"):
        verify_qa_collection_receipt(
            store,
            receipt,
            expected_subject_hash=snap_final.digest,
            expected_node_ids=expected,
        )

    ps_out = subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}"], capture_output=True, text=True, timeout=10)
    vol_out = subprocess.run(["docker", "volume", "ls", "--format", "{{.Name}}"], capture_output=True, text=True, timeout=10)
    assert c_name not in ps_out.stdout.splitlines()
    assert v_name not in vol_out.stdout.splitlines()


def test_qa_suite_authorship_provenance_and_strict_independence_gate(tmp_path: Path, monkeypatch) -> None:
    """QA authorship provenance flags shared-model suites and fails closed when strict_independent_qa=True."""
    from validators.kernel.qa_receipts import record_qa_suite_authorship, verify_qa_authorship_independence

    monkeypatch.setenv("STACKMIND_HOME", str(tmp_path / "sm_home"))
    monkeypatch.setenv("STACKMIND_CONTROL_STORE_V2", "1")
    monkeypatch.setenv("STACKMIND_SANDBOX_BACKEND", "docker")

    project = tmp_path / "repo"
    project.mkdir()
    store = ControlStore.for_project(project)

    record_qa_suite_authorship(
        store,
        wo_id="WO-SAME",
        author_agent="gemma",
        author_model="codex-mini",
        builder_model="codex-mini",
    )
    info = verify_qa_authorship_independence(store, wo_id="WO-SAME", strict_independent_qa=False)
    assert info["shared_model_residual_risk"] is True
    assert info["provenance_recorded"] is True

    with pytest.raises(QAReceiptVerificationError, match="strict_independent_qa"):
        verify_qa_authorship_independence(store, wo_id="WO-SAME", strict_independent_qa=True)

    record_qa_suite_authorship(
        store,
        wo_id="WO-DIFF",
        author_agent="gemma",
        author_model="claude-sonnet",
        builder_model="codex-mini",
    )
    ok_info = verify_qa_authorship_independence(store, wo_id="WO-DIFF", strict_independent_qa=True)
    assert ok_info["shared_model_residual_risk"] is False


def test_gate_verifiers_route_syntax_and_probe_env_through_sandbox(tmp_path: Path, monkeypatch) -> None:
    """review_gate & deliverable_verifier run JS syntax checks in ProcessSandbox, and strict_runtime_gate scrubs env."""
    from validators.harness import deliverable_verifier, review_gate
    from validators.kernel import sandbox as sandbox_mod

    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret-host-key-must-never-leak")
    captured_cmds: list[list[str]] = []
    captured_envs: list[dict[str, str]] = []

    def _fake_run(self, command, timeout=30):
        captured_cmds.append([str(c) for c in command])
        captured_envs.append(self._child_env())
        return sandbox_mod.CommandResult(0, "", "")

    monkeypatch.setattr(sandbox_mod.ProcessSandbox, "run", _fake_run)
    monkeypatch.setattr(deliverable_verifier.shutil, "which", lambda _name: "node")

    project = tmp_path / "repo"
    (project / "src").mkdir(parents=True)
    (project / "src" / "app.js").write_text("export const x = 1;\n", encoding="utf-8")

    ok, _msg, _ev = review_gate.run_stack_appropriate_verifier(
        project,
        "WO-JS",
        data={"id": "WO-JS", "deliverables": [{"path": "src/app.js", "type": "code"}]},
    )
    assert ok is True
    assert any(cmd[:2] == ["node", "--check"] for cmd in captured_cmds)
    assert all("ANTHROPIC_API_KEY" not in env for env in captured_envs)

    captured_cmds.clear()
    verifier = deliverable_verifier.DeliverableVerifier()
    verifier._check_syntax_and_format(project / "src" / "app.js", "export const x = 1;\n")
    assert any("node" in cmd[0] and "--check" in cmd for cmd in captured_cmds)

    # Confirm strict_runtime_gate's _child_env call scrubs secrets before Popen
    scrubbed = sandbox_mod.ProcessSandbox(ScratchWorkspace(project, project, "http-probe"))._child_env(
        extra={"PORT": "8080", "HOST": "127.0.0.1"}
    )
    assert "ANTHROPIC_API_KEY" not in scrubbed
    assert scrubbed["PORT"] == "8080"
