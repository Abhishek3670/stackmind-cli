"""Authoritative External Control Store (Phase 2) & One-Way Operator Mirror.

Moves mutable governance truth (work orders, contracts, QA verdicts,
recovery decisions, receipts, inbox directives, and daemon.token) out of the
shared project ``.sync/`` tree into ``~/.stackmindcli/projects/<slug>/control/``.

When ``STACKMIND_CONTROL_STORE_V2=1``:
- Supervisor reads strictly from ``ControlStore``, never from ``.sync/``.
- ``sync_operator_mirror()`` writes read-only mirrored snapshots back to
  ``.sync/`` one-way so human operators, TUI views, and ``stackmind validate``
  remain inspectable without exposing a writable control input to workers.
- Setting ``STACKMIND_CONTROL_STORE_V2=0`` rolls back cleanly because the
  mirrored ``.sync/`` tree stays synchronized.
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from .home import get_stackmind_home

CONTROL_STORE_V2_ENV = "STACKMIND_CONTROL_STORE_V2"

_SLUG_CLEAN_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_CONTROL_SUBDIRS = (
    "work-orders/ACTIVE",
    "work-orders/COMPLETED",
    "work-orders/BLOCKED",
    "contracts",
    "verdicts",
    "reviews/qa",
    "recovery",
    "receipts",
    "inbox",
    "playbook",
    "decisions",
    "toolchain",
)


def is_control_store_v2_enabled() -> bool:
    """Return True when externalized Control Store v2 is enabled."""
    return os.environ.get(CONTROL_STORE_V2_ENV, "").strip().lower() in ("1", "true", "yes")


def validate_security_flag_combination() -> tuple[bool, str]:
    """Ensure Control Store v2 is paired with Docker confinement unless explicitly overridden."""
    if not is_control_store_v2_enabled():
        return True, "Control Store v1 mode"
    from .sandbox import is_docker_sandbox_enabled

    if is_docker_sandbox_enabled():
        return True, "Control Store v2 + DockerSandbox confinement active"
    if os.environ.get("STACKMIND_INSECURE_NO_SANDBOX", "").strip() == "1":
        return True, "Control Store v2 with explicit STACKMIND_INSECURE_NO_SANDBOX=1 override"
    return (
        False,
        "Insecure flag combination: STACKMIND_CONTROL_STORE_V2=1 requires "
        "STACKMIND_SANDBOX_BACKEND=docker (or explicit STACKMIND_INSECURE_NO_SANDBOX=1)",
    )


def ensure_safe_flag_combination() -> None:
    """Fail closed when Control Store v2 is enabled without Docker container confinement."""
    ok, msg = validate_security_flag_combination()
    if not ok:
        from .sandbox import HostBoundaryError

        raise HostBoundaryError(msg)


def _project_slug(project_root: Path) -> str:
    resolved = str(project_root.resolve())
    digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:10]
    base = _SLUG_CLEAN_RE.sub("-", project_root.name).strip("-").lower() or "project"
    return f"{base}-{digest}"


def _canonical_control_rel(rel_path: str) -> str:
    norm = rel_path.replace("\\", "/").strip().lstrip("/")
    if not norm or "\x00" in norm or ":" in norm:
        raise PermissionError(f"Invalid control path: {rel_path!r}")
    parts = [p for p in norm.split("/") if p]
    if any(p in (".", "..") for p in parts):
        raise PermissionError(f"Control path traversal forbidden: {rel_path!r}")
    return posixpath.normpath("/".join(parts))


def _copy_regular_tree(src_dir: Path, dst_dir: Path, inventory: dict[str, str]) -> int:
    copied = 0
    if not src_dir.is_dir():
        return copied
    for root, dirs, files in os.walk(src_dir, followlinks=False):
        root_p = Path(root)
        # Skip symlinks/junctions cleanly
        dirs[:] = [d for d in dirs if not (root_p / d).is_symlink()]
        rel_sub = root_p.relative_to(src_dir)
        target_parent = dst_dir / rel_sub
        target_parent.mkdir(parents=True, exist_ok=True)
        for fname in files:
            src_file = root_p / fname
            if src_file.is_symlink() or os.path.islink(src_file):
                continue
            dst_file = target_parent / fname
            payload = src_file.read_bytes()
            dst_file.write_bytes(payload)
            rel_key = (dst_dir.name / rel_sub / fname).as_posix() if str(rel_sub) != "." else f"{dst_dir.name}/{fname}"
            inventory[rel_key] = hashlib.sha256(payload).hexdigest()
            copied += 1
    return copied


class ControlStore:
    """Host-owned authoritative store at ~/.stackmindcli/projects/<slug>/control/."""

    def __init__(self, project_root: Path | str, control_root: Path) -> None:
        self.project_root = Path(project_root).resolve()
        self.sync_root = self.project_root / ".sync"
        self.control_root = control_root.resolve()
        for sub in _CONTROL_SUBDIRS:
            (self.control_root / sub).mkdir(parents=True, exist_ok=True)

    @classmethod
    def for_project(cls, project_root: Path | str) -> ControlStore:
        proj = Path(project_root).resolve()
        slug = _project_slug(proj)
        control_root = get_stackmind_home() / "projects" / slug / "control"
        return cls(proj, control_root)

    def resolve_path(self, rel_path: str) -> Path:
        canon = _canonical_control_rel(rel_path)
        target = (self.control_root / canon).resolve()
        try:
            target.relative_to(self.control_root)
        except ValueError as exc:
            raise PermissionError(f"Control store path escape: {rel_path!r}") from exc
        return target

    def read_control_text(self, rel_path: str) -> str:
        target = self.resolve_path(rel_path)
        if os.path.islink(target) or target.is_symlink():
            raise PermissionError(f"Refusing symlink in control store: {rel_path!r}")
        return target.read_text(encoding="utf-8")

    def write_control_text(self, rel_path: str, content: str) -> Path:
        target = self.resolve_path(rel_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        if os.path.lexists(target) and (os.path.islink(target) or target.is_symlink()):
            raise PermissionError(f"Refusing overwrite of symlink in control store: {rel_path!r}")
        target.write_text(content, encoding="utf-8")
        return target

    def migrate_from_sync(self, *, force: bool = False) -> dict[str, Any]:
        """Idempotently migrate legacy .sync/ control artifacts into control_root without deleting .sync/."""
        manifest_path = self.control_root / "migration.json"
        if manifest_path.is_file() and not force:
            try:
                existing = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(existing, dict) and existing.get("status") == "migrated":
                    return existing
            except Exception:
                pass

        inventory: dict[str, str] = {}
        count = 0
        mappings = (
            (self.sync_root / "work-orders", self.control_root / "work-orders"),
            (self.sync_root / "contracts", self.control_root / "contracts"),
            (self.sync_root / "qa" / "verdicts", self.control_root / "verdicts"),
            (self.sync_root / "reviews" / "qa", self.control_root / "reviews" / "qa"),
            (self.sync_root / "inbox", self.control_root / "inbox"),
            (self.sync_root / "runtime" / "receipts", self.control_root / "receipts"),
            (self.sync_root / "playbook", self.control_root / "playbook"),
            (self.sync_root / "decisions", self.control_root / "decisions"),
        )
        for src, dst in mappings:
            count += _copy_regular_tree(src, dst, inventory)

        for token_candidate in (
            self.sync_root / "runtime" / ".daemon_token",
            self.sync_root / ".daemon_token",
        ):
            if token_candidate.is_file() and not token_candidate.is_symlink():
                tok_bytes = token_candidate.read_bytes()
                dst_tok = self.control_root / "daemon.token"
                dst_tok.write_bytes(tok_bytes)
                inventory["daemon.token"] = hashlib.sha256(tok_bytes).hexdigest()
                count += 1
                break

        record = {
            "status": "migrated",
            "migrated_at": datetime.now(timezone.utc).isoformat(),
            "source_sync": str(self.sync_root),
            "migrated_count": count,
            "inventory": inventory,
            "legacy_read_items": self._collect_legacy_read_items(),
        }
        manifest_path.write_text(json.dumps(record, indent=2), encoding="utf-8")
        return record

    def sync_operator_mirror(self) -> list[str]:
        """One-way mirror of authoritative control artifacts into .sync/ for read-only inspection & rollback."""
        mirrored: list[str] = []
        mappings = (
            (self.control_root / "work-orders", self.sync_root / "work-orders"),
            (self.control_root / "contracts", self.sync_root / "contracts"),
            (self.control_root / "verdicts", self.sync_root / "qa" / "verdicts"),
            (self.control_root / "reviews" / "qa", self.sync_root / "reviews" / "qa"),
            (self.control_root / "inbox", self.sync_root / "inbox"),
            (self.control_root / "receipts", self.sync_root / "runtime" / "receipts"),
            (self.control_root / "playbook", self.sync_root / "playbook"),
            (self.control_root / "decisions", self.sync_root / "decisions"),
        )
        for src, dst in mappings:
            if not src.is_dir():
                continue
            for root, dirs, files in os.walk(src, followlinks=False):
                root_p = Path(root)
                dirs[:] = [d for d in dirs if not (root_p / d).is_symlink()]
                rel_sub = root_p.relative_to(src)
                target_parent = dst / rel_sub
                target_parent.mkdir(parents=True, exist_ok=True)
                for fname in files:
                    src_file = root_p / fname
                    if src_file.is_symlink():
                        continue
                    dst_file = target_parent / fname
                    shutil.copyfile(src_file, dst_file)
                    mirrored.append(dst_file.relative_to(self.project_root).as_posix())
        return mirrored

    def load_active_work_order_and_contract(
        self,
        wo_id: str,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Load work order and contract strictly from authoritative control store (never .sync/ mirror)."""
        clean_id = os.path.basename(wo_id).replace(".yaml", "").strip()
        wo_data: dict[str, Any] | None = None
        for bucket in ("ACTIVE", "BLOCKED", "COMPLETED"):
            p = self.resolve_path(f"work-orders/{bucket}/{clean_id}.yaml")
            if p.is_file() and not p.is_symlink():
                parsed = yaml.safe_load(p.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    wo_data = parsed
                    break

        contract_data: dict[str, Any] | None = None
        cp = self.resolve_path(f"contracts/{clean_id}.yaml")
        if cp.is_file() and not cp.is_symlink():
            parsed_c = yaml.safe_load(cp.read_text(encoding="utf-8"))
            if isinstance(parsed_c, dict):
                contract_data = parsed_c
        return wo_data, contract_data

    def _collect_legacy_read_items(self) -> dict[str, dict[str, str]]:
        """Record pre-v2 inbox/<agent>/_read/ regular files (excluding .gitkeep) with SHA-256 digests."""
        legacy: dict[str, dict[str, str]] = {}
        inbox_dir = self.sync_root / "inbox"
        if not inbox_dir.is_dir():
            return legacy
        for agent_dir in sorted(inbox_dir.iterdir()):
            if not agent_dir.is_dir() or agent_dir.name in ("_read", "_deferred"):
                continue
            read_dir = agent_dir / "_read"
            if not read_dir.is_dir():
                continue
            entries: dict[str, str] = {}
            for item in sorted(read_dir.iterdir()):
                if not item.is_file() or item.is_symlink() or item.name == ".gitkeep":
                    continue
                try:
                    entries[item.name] = hashlib.sha256(item.read_bytes()).hexdigest()
                except OSError:
                    continue
            if entries:
                legacy[agent_dir.name] = entries
        return legacy

    def is_legacy_read_item(self, agent: str, item_name: str, entry_path: Path) -> bool:
        """Return True iff entry existed at migration time and its SHA-256 digest is unchanged."""
        manifest_path = self.control_root / "migration.json"
        if not manifest_path.is_file() or not entry_path.is_file() or entry_path.is_symlink():
            return False
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:
            return False
        recorded = (manifest.get("legacy_read_items") or {}).get(agent, {}).get(item_name)
        if not recorded:
            return False
        try:
            actual = hashlib.sha256(entry_path.read_bytes()).hexdigest()
        except OSError:
            return False
        return actual == recorded

    def write_kernel_receipt(
        self,
        agent: str,
        item_name: str,
        outcome: str,
        *,
        notes: str = "",
        content_sha256: str = "",
        reason_code: str = "ack",
        artifact_path: str = "",
    ) -> Path:
        """Write an authoritative kernel-issued inbox acknowledgement receipt."""
        clean_agent = os.path.basename(agent).strip()
        clean_item = os.path.basename(item_name).strip()
        payload = {
            "written_by": "kernel",
            "receipt_source": "kernel_tool",
            "agent": clean_agent,
            "item_name": clean_item,
            "outcome": outcome,
            "reason_code": reason_code,
            "artifact_path": artifact_path,
            "notes": notes,
            "content_sha256": content_sha256,
            "recorded_at": datetime.now(timezone.utc).isoformat(),
        }
        rel = f"receipts/{clean_agent}_{clean_item}.receipt.yaml"
        text = yaml.safe_dump(payload, sort_keys=False)
        receipt_path = self.write_control_text(rel, text)
        mirror_path = self.sync_root / "runtime" / "receipts" / f"{clean_agent}_{clean_item}.receipt.yaml"
        mirror_path.parent.mkdir(parents=True, exist_ok=True)
        mirror_path.write_text(text, encoding="utf-8")
        return receipt_path

    def has_valid_kernel_receipt(self, agent: str, item_name: str) -> bool:
        """Return True iff a kernel-authored receipt exists for (agent, item_name) in control_root."""
        clean_agent = os.path.basename(agent).strip()
        clean_item = os.path.basename(item_name).strip()
        p = self.resolve_path(f"receipts/{clean_agent}_{clean_item}.receipt.yaml")
        if not p.is_file() or p.is_symlink():
            return False
        try:
            data = yaml.safe_load(p.read_text(encoding="utf-8"))
        except Exception:
            return False
        return (
            isinstance(data, dict)
            and data.get("written_by") == "kernel"
            and data.get("receipt_source") == "kernel_tool"
            and data.get("agent") == clean_agent
            and data.get("item_name") == clean_item
        )

    def write_toolchain_provenance(self, *, lockfile_sha256: str, image_id: str) -> Path:
        """Persist the --require-hashes lockfile SHA-256 and built image ID into control_root."""
        payload = {
            "lockfile_sha256": lockfile_sha256,
            "image_id": image_id,
            "recorded_at": datetime.now(timezone.utc).isoformat(),
        }
        return self.write_control_text("toolchain/image.json", json.dumps(payload, indent=2))

    def expected_toolchain_image_id(self) -> str | None:
        """Return the recorded immutable toolchain image ID from ControlStore if configured."""
        p = self.resolve_path("toolchain/image.json")
        if not p.is_file() or p.is_symlink():
            return None
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None
        img = str(data.get("image_id") or "").strip()
        return img or None
