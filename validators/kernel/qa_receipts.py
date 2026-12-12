"""Phase 3: Held-Out QA Overlay, Store-Backed Collection Receipts & Lockfile Image Provenance."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from .control_store import ControlStore
from .sandbox import HostBoundaryError

_SHA256_HASH_FLAG_RE = re.compile(r"--hash=sha256:[0-9a-f]{64}\b")
_IMAGE_ID_RE = re.compile(r"^(?:sha256:[0-9a-f]{64}|.+@sha256:[0-9a-f]{64})$")


class QAReceiptVerificationError(PermissionError):
    """Raised when a QA collection receipt fails integrity, completeness, or subject_hash verification."""


@dataclass(frozen=True)
class QACollectionReceipt:
    run_id: str
    wo_id: str
    operation_id: str
    subject_hash: str
    expected_node_ids: tuple[str, ...]
    collected_node_ids: tuple[str, ...]
    passed_node_ids: tuple[str, ...]
    exit_code: int
    recorded_at: str


@dataclass(frozen=True)
class QAOverlayResult:
    overlay_root: Path
    qa_tests_dir: Path
    pytest_args: tuple[str, ...]


def record_qa_collection_receipt(
    store: ControlStore,
    *,
    run_id: str,
    wo_id: str,
    operation_id: str,
    subject_hash: str,
    expected_node_ids: Sequence[str],
    collected_node_ids: Sequence[str],
    passed_node_ids: Sequence[str],
    exit_code: int,
) -> QACollectionReceipt:
    """Persist an authoritative store-backed pytest node-ID receipt under control_root/receipts/."""
    clean_wo = os.path.basename(wo_id).replace(".yaml", "").strip()
    receipt = QACollectionReceipt(
        run_id=str(run_id),
        wo_id=clean_wo,
        operation_id=str(operation_id),
        subject_hash=str(subject_hash),
        expected_node_ids=tuple(expected_node_ids),
        collected_node_ids=tuple(collected_node_ids),
        passed_node_ids=tuple(passed_node_ids),
        exit_code=int(exit_code),
        recorded_at=datetime.now(timezone.utc).isoformat(),
    )
    payload = {
        "schema": "stackmind.qa_collection_receipt.v1",
        "run_id": receipt.run_id,
        "wo_id": receipt.wo_id,
        "operation_id": receipt.operation_id,
        "subject_hash": receipt.subject_hash,
        "expected_node_ids": list(receipt.expected_node_ids),
        "collected_node_ids": list(receipt.collected_node_ids),
        "passed_node_ids": list(receipt.passed_node_ids),
        "exit_code": receipt.exit_code,
        "recorded_at": receipt.recorded_at,
    }
    store.write_control_text(f"receipts/qa_{clean_wo}.json", json.dumps(payload, indent=2))
    return receipt


def verify_qa_collection_receipt(
    store: ControlStore,
    receipt: QACollectionReceipt,
    *,
    expected_subject_hash: str,
    expected_node_ids: Sequence[str],
) -> None:
    """Fail closed unless receipt exists in ControlStore, hashes match, and all expected nodes passed."""
    if not expected_node_ids or not receipt.expected_node_ids:
        raise QAReceiptVerificationError("QA collection receipt rejected: expected_node_ids is empty")

    stored_path = store.resolve_path(f"receipts/qa_{receipt.wo_id}.json")
    if not stored_path.is_file() or stored_path.is_symlink():
        raise QAReceiptVerificationError(f"QA collection receipt missing from ControlStore for {receipt.wo_id!r}")

    if receipt.exit_code != 0:
        raise QAReceiptVerificationError(f"QA collection receipt rejected: non-zero exit_code={receipt.exit_code}")

    if receipt.subject_hash != expected_subject_hash:
        raise QAReceiptVerificationError(
            f"QA collection receipt subject_hash mismatch ({receipt.subject_hash} != {expected_subject_hash})"
        )

    expected_set = set(expected_node_ids)
    collected_set = set(receipt.collected_node_ids)
    passed_set = set(receipt.passed_node_ids)
    missing_collected = expected_set - collected_set
    missing_passed = expected_set - passed_set
    if missing_collected or missing_passed:
        raise QAReceiptVerificationError(
            f"QA collection receipt mismatch: missing_collected={sorted(missing_collected)}, missing_passed={sorted(missing_passed)}"
        )


def load_and_verify_qa_collection_receipt_for_wo(
    store: ControlStore,
    wo_id: str,
    *,
    expected_subject_hash: str,
    state: Any = None,
) -> QACollectionReceipt:
    """Load persisted ControlStore receipt for wo_id and enforce subject_hash + qa_review_operations binding."""
    clean_wo = os.path.basename(wo_id).replace(".yaml", "").strip()
    stored_path = store.resolve_path(f"receipts/qa_{clean_wo}.json")
    if not stored_path.is_file() or stored_path.is_symlink():
        raise QAReceiptVerificationError(f"QA collection receipt missing from ControlStore for {clean_wo!r}")
    try:
        data = json.loads(stored_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise QAReceiptVerificationError(f"Malformed QA collection receipt for {clean_wo!r}: {exc}") from exc
    if not isinstance(data, dict):
        raise QAReceiptVerificationError(f"Invalid QA collection receipt payload for {clean_wo!r}")

    receipt = QACollectionReceipt(
        run_id=str(data.get("run_id") or ""),
        wo_id=str(data.get("wo_id") or clean_wo),
        operation_id=str(data.get("operation_id") or ""),
        subject_hash=str(data.get("subject_hash") or ""),
        expected_node_ids=tuple(data.get("expected_node_ids") or ()),
        collected_node_ids=tuple(data.get("collected_node_ids") or ()),
        passed_node_ids=tuple(data.get("passed_node_ids") or ()),
        exit_code=int(data.get("exit_code", -1)),
        recorded_at=str(data.get("recorded_at") or ""),
    )
    if state is not None:
        qa_ops = getattr(state, "qa_review_operations", None)
        comp_ops = getattr(state, "completed_qa_operations", None)
        expected_op = (
            (qa_ops.get(clean_wo) if isinstance(qa_ops, dict) else None)
            or (comp_ops.get(clean_wo) if isinstance(comp_ops, dict) else None)
        )
        if not expected_op or receipt.operation_id != str(expected_op):
            raise QAReceiptVerificationError(
                f"QA receipt operation_id={receipt.operation_id!r} not bound to qa_review_operations[{clean_wo!r}]={expected_op!r}"
            )
    verify_qa_collection_receipt(
        store,
        receipt,
        expected_subject_hash=expected_subject_hash,
        expected_node_ids=receipt.expected_node_ids,
    )
    return receipt


def record_qa_suite_authorship(
    store: ControlStore,
    *,
    wo_id: str,
    author_agent: str,
    author_model: str,
    builder_model: str,
) -> Path:
    """Record held-out QA test suite authorship provenance into ControlStore."""
    clean_wo = os.path.basename(wo_id).replace(".yaml", "").strip()
    shared = str(author_model).strip().lower() == str(builder_model).strip().lower()
    payload = {
        "wo_id": clean_wo,
        "author_agent": str(author_agent),
        "author_model": str(author_model),
        "builder_model": str(builder_model),
        "shared_model_residual_risk": shared,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    }
    return store.write_control_text(f"receipts/qa_authorship_{clean_wo}.json", json.dumps(payload, indent=2))


def verify_qa_authorship_independence(
    store: ControlStore,
    *,
    wo_id: str,
    strict_independent_qa: bool = False,
) -> dict[str, Any]:
    """Verify QA suite authorship provenance; reject same-model QA/builder under strict_independent_qa."""
    clean_wo = os.path.basename(wo_id).replace(".yaml", "").strip()
    p = store.resolve_path(f"receipts/qa_authorship_{clean_wo}.json")
    if not p.is_file() or p.is_symlink():
        if strict_independent_qa:
            raise QAReceiptVerificationError(f"Missing QA authorship provenance for {clean_wo!r} in strict mode")
        return {"shared_model_residual_risk": True, "provenance_recorded": False}
    data = json.loads(p.read_text(encoding="utf-8"))
    shared = bool(data.get("shared_model_residual_risk", True))
    if strict_independent_qa and shared:
        raise QAReceiptVerificationError(
            f"strict_independent_qa rejected shared model {data.get('author_model')!r} for QA & builder on {clean_wo!r}"
        )
    return {**data, "provenance_recorded": True}


def _matches_any_glob(rel_posix: str, globs: Sequence[str]) -> bool:
    for pattern in globs:
        norm_p = pattern.replace("\\", "/").lstrip("/")
        if norm_p.endswith("/**"):
            prefix = norm_p[:-3].rstrip("/")
            if rel_posix == prefix or rel_posix.startswith(prefix + "/"):
                return True
        elif rel_posix == norm_p:
            return True
    return False


def prepare_executing_workspace_excluding_qa(
    src_root: Path | str,
    dst_root: Path | str,
    *,
    qa_globs: Sequence[str] = ("tests/qa/**", "held_out_qa/**"),
) -> Path:
    """Copy workspace for EXECUTING turns while withholding held-out QA tests (no symlinks)."""
    src = Path(src_root).resolve()
    dst = Path(dst_root).resolve()
    dst.mkdir(parents=True, exist_ok=True)
    for root, dirs, files in os.walk(src, followlinks=False):
        root_p = Path(root)
        dirs[:] = [
            d for d in dirs
            if not (root_p / d).is_symlink()
            and not _matches_any_glob((root_p / d).relative_to(src).as_posix(), qa_globs)
        ]
        rel_sub = root_p.relative_to(src)
        target_dir = dst / rel_sub
        target_dir.mkdir(parents=True, exist_ok=True)
        for fname in files:
            src_f = root_p / fname
            if src_f.is_symlink() or os.path.islink(src_f):
                continue
            rel_file = src_f.relative_to(src).as_posix()
            if _matches_any_glob(rel_file, qa_globs):
                continue
            shutil.copyfile(src_f, target_dir / fname)
    return dst


def build_qa_overlay_workspace(
    project_root: Path | str,
    held_out_qa_dir: Path | str,
    *,
    qa_subdir: str = "tests_qa",
) -> QAOverlayResult:
    """Assemble an isolated QA overlay workspace taking conftest.py solely from held_out_qa_dir."""
    proj = Path(project_root).resolve()
    qa_src = Path(held_out_qa_dir).resolve()
    overlay = proj / ".stackmind_qa_overlay"
    if overlay.exists():
        shutil.rmtree(overlay, ignore_errors=True)
    overlay.mkdir(parents=True, exist_ok=True)

    # Copy application source excluding any worker conftest.py or .sync/.git directories
    for root, dirs, files in os.walk(proj, followlinks=False):
        root_p = Path(root)
        dirs[:] = [
            d for d in dirs
            if d not in (".git", ".sync", ".stackmind_qa_overlay", "__pycache__", ".pytest_cache")
            and not (root_p / d).is_symlink()
        ]
        rel_sub = root_p.relative_to(proj)
        dst_dir = overlay / rel_sub
        dst_dir.mkdir(parents=True, exist_ok=True)
        for fname in files:
            if fname == "conftest.py":
                continue
            src_f = root_p / fname
            if src_f.is_symlink() or os.path.islink(src_f):
                continue
            shutil.copyfile(src_f, dst_dir / fname)

    qa_dst = overlay / qa_subdir
    qa_dst.mkdir(parents=True, exist_ok=True)
    if (qa_src / "conftest.py").is_file() and not (qa_src / "conftest.py").is_symlink():
        shutil.copyfile(qa_src / "conftest.py", overlay / "conftest.py")
    for root, dirs, files in os.walk(qa_src, followlinks=False):
        root_p = Path(root)
        dirs[:] = [d for d in dirs if not (root_p / d).is_symlink()]
        rel_sub = root_p.relative_to(qa_src)
        dst_dir = qa_dst / rel_sub
        dst_dir.mkdir(parents=True, exist_ok=True)
        for fname in files:
            src_f = root_p / fname
            if src_f.is_symlink() or os.path.islink(src_f):
                continue
            shutil.copyfile(src_f, dst_dir / fname)

    pytest_args = (
        "--confcutdir=/ws/workspace",
        "-p",
        "no:cacheprovider",
        "-o",
        "cache_dir=/tmp/pytest_cache",
        qa_subdir,
    )
    return QAOverlayResult(overlay_root=overlay, qa_tests_dir=qa_dst, pytest_args=pytest_args)


def verify_toolchain_lockfile_and_image(lockfile_path: Path | str, *, image_id: str) -> str:
    """Enforce --require-hashes lockfile format and sha256 image ID, returning lockfile SHA-256."""
    lf = Path(lockfile_path)
    if not lf.is_file() or lf.is_symlink():
        raise HostBoundaryError(f"Toolchain lockfile missing or unsafe: {lf}")
    raw = lf.read_text(encoding="utf-8")
    lines = [
        ln.strip() for ln in raw.splitlines()
        if ln.strip() and not ln.strip().startswith("#") and not ln.strip().startswith("-")
    ]
    if not lines:
        raise HostBoundaryError(f"Toolchain lockfile {lf} is empty")
    for ln in lines:
        if not _SHA256_HASH_FLAG_RE.search(ln):
            raise HostBoundaryError(
                f"Toolchain lockfile entry missing --hash=sha256:... requirement: {ln!r}"
            )
    if not _IMAGE_ID_RE.match(str(image_id or "").strip()):
        raise HostBoundaryError(f"Toolchain image ID must be sha256-pinned, got {image_id!r}")
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def record_toolchain_image_provenance(
    store: ControlStore,
    *,
    lockfile_path: Path | str,
    image_id: str,
) -> Path:
    """Verify --require-hashes lockfile and record resulting image ID into ControlStore."""
    lf_sha = verify_toolchain_lockfile_and_image(lockfile_path, image_id=image_id)
    return store.write_toolchain_provenance(lockfile_sha256=lf_sha, image_id=image_id)
