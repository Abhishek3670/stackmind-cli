"""Deterministic full-stack manifest, static link/import, and HTTP boot probe checks.

Supports shadow mode (`STACKMIND_STRICT_GATES_MODE=shadow`, default) where failures are
recorded in structured telemetry without blocking runs, and `enforce` mode where failures
block integration/final acceptance. Compatible with Python >=3.10.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any


_SKIP_DIRS = frozenset({
    ".git",
    ".sync",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    "dist",
    "build",
    ".next",
    ".turbo",
    ".pytest_cache",
})

_NODE_BUILTINS = frozenset({
    "assert", "async_hooks", "buffer", "child_process", "cluster", "console",
    "constants", "crypto", "dgram", "diagnostics_channel", "dns", "domain",
    "events", "fs", "http", "http2", "https", "inspector", "module", "net",
    "os", "path", "perf_hooks", "process", "punycode", "querystring", "readline",
    "repl", "sqlite", "stream", "string_decoder", "sys", "test", "timers",
    "tls", "trace_events", "tty", "url", "util", "v8", "vm", "wasi",
    "worker_threads", "zlib",
})

_JS_IMPORT_RE = re.compile(
    r"""(?:import\s+(?:[^'"]*\s+from\s+)?|export\s+[^'"]*\s+from\s+|import\s*\(\s*|require\s*\(\s*)['"]([^'"]+)['"]"""
)
_SW_REG_RE = re.compile(r"""serviceWorker\.register\s*\(\s*['"]([^'"]+)['"]""")


def strict_gates_mode() -> str:
    """Return 'shadow' (default) or 'enforce' from STACKMIND_STRICT_GATES_MODE."""
    raw = os.environ.get("STACKMIND_STRICT_GATES_MODE", "shadow").strip().lower()
    return "enforce" if raw == "enforce" else "shadow"


@dataclass(frozen=True)
class StrictCheckResult:
    name: str
    passed: bool
    status: str  # "passed" | "failed" | "skipped"
    message: str
    findings: tuple[str, ...] = ()
    evidence: dict[str, Any] = field(default_factory=dict)


def _pkg_root(spec: str) -> str | None:
    if not spec or spec.startswith((".", "/", "http://", "https://", "data:", "node:")):
        return None
    parts = spec.split("/")
    if spec.startswith("@") and len(parts) >= 2:
        return f"{parts[0]}/{parts[1]}"
    return parts[0]


def _iter_source_files(ws: Path, suffixes: tuple[str, ...], *, skip_tests: bool = False) -> list[Path]:
    found: list[Path] = []
    for root, dirs, files in os.walk(ws):
        dirs[:] = sorted(
            d for d in dirs
            if d not in _SKIP_DIRS and not d.startswith(".") and not (skip_tests and d in ("tests", "__tests__"))
        )
        for fname in sorted(files):
            if fname.endswith(suffixes):
                found.append(Path(root) / fname)
    return found


def check_manifest_and_dependencies(ws: Path) -> StrictCheckResult:
    """Verify package.json deps exist on disk and third-party JS/TS imports are declared."""
    pkg_json = ws / "package.json"
    if not pkg_json.is_file():
        return StrictCheckResult(
            name="strict_manifest_dependencies",
            passed=True,
            status="skipped",
            message="No package.json in workspace",
        )
    try:
        pkg_data = json.loads(pkg_json.read_text(encoding="utf-8"))
    except Exception as exc:
        return StrictCheckResult(
            name="strict_manifest_dependencies",
            passed=False,
            status="failed",
            message=f"Invalid package.json: {exc}",
            findings=(f"Invalid package.json: {exc}",),
        )

    declared_deps: set[str] = set()
    for section in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
        sec_map = pkg_data.get(section)
        if isinstance(sec_map, dict):
            declared_deps.update(str(k) for k in sec_map)

    findings: list[str] = []
    nm_dir = ws / "node_modules"
    missing_installed: list[str] = []
    if declared_deps:
        if not nm_dir.is_dir():
            findings.append("package.json declares dependencies, but node_modules directory is missing")
        else:
            for dep in sorted(declared_deps):
                if not (nm_dir / dep / "package.json").is_file():
                    missing_installed.append(dep)
            if missing_installed:
                findings.append(
                    f"node_modules is missing installed package manifests for: {', '.join(missing_installed[:10])}"
                )

    undeclared: dict[str, list[str]] = {}
    for src_file in _iter_source_files(ws, (".js", ".mjs", ".cjs", ".ts", ".tsx"), skip_tests=True):
        try:
            text = src_file.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        rel = src_file.relative_to(ws).as_posix()
        for match in _JS_IMPORT_RE.finditer(text):
            pkg = _pkg_root(match.group(1).strip())
            if pkg and pkg not in _NODE_BUILTINS and pkg not in declared_deps:
                undeclared.setdefault(pkg, []).append(rel)

    if undeclared:
        summary = "; ".join(f"{pkg} (imported by {', '.join(sorted(set(files))[:3])})" for pkg, files in sorted(undeclared.items()))
        findings.append(f"Undeclared Node package import(s) missing from package.json: {summary}")

    return StrictCheckResult(
        name="strict_manifest_dependencies",
        passed=not findings,
        status="passed" if not findings else "failed",
        message="Package manifest and dependencies verified" if not findings else "; ".join(findings),
        findings=tuple(findings),
        evidence={"missing_installed": missing_installed, "undeclared_imports": sorted(undeclared)},
    )


class _AssetLinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.refs: list[tuple[str, str]] = []
        self.inline_scripts: list[str] = []
        self._in_module_script = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()
        if t == "script":
            src = attr_map.get("src", "").strip()
            if src:
                self.refs.append(("script", src))
            elif attr_map.get("type", "").strip().lower() == "module":
                self._in_module_script = True
        elif t == "link":
            rel = attr_map.get("rel", "").lower()
            href = attr_map.get("href", "").strip()
            if href and any(tok in rel for tok in ("stylesheet", "manifest", "icon")):
                self.refs.append(("link", href))

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script":
            self._in_module_script = False

    def handle_data(self, data: str) -> None:
        if self._in_module_script and data:
            self.inline_scripts.append(data)


def _resolve_local_ref(ws: Path, source_file: Path, raw_ref: str) -> Path | None:
    ref = raw_ref.split("?", 1)[0].split("#", 1)[0].strip()
    if not ref or ref.startswith(("http://", "https://", "data:", "blob:", "mailto:", "//")):
        return None
    if ref.startswith("/"):
        return ws / ref.lstrip("/")
    if ref.startswith("."):
        return (source_file.parent / ref).resolve()
    return None


def _target_exists_for_ref(ws: Path, source_file: Path, raw_ref: str) -> bool:
    candidate = _resolve_local_ref(ws, source_file, raw_ref)
    if candidate is None:
        return True
    if candidate.is_file():
        return True
    if candidate.suffix == "" and any(candidate.with_suffix(ext).is_file() for ext in (".js", ".mjs", ".ts", ".tsx")):
        return True
    dist_candidate = ws / "dist" / raw_ref.lstrip("/").split("?", 1)[0]
    if dist_candidate.is_file():
        return True
    # vite-plugin-pwa generates /manifest.webmanifest and /sw.js during `vite build` when configured.
    ref_clean = raw_ref.split("?", 1)[0].strip()
    if ref_clean in ("/manifest.webmanifest", "/sw.js") and (ws / "vite.config.js").is_file() and (ws / "dist").is_dir():
        return True
    return False


def check_frontend_imports_and_assets(ws: Path) -> StrictCheckResult:
    """Verify local HTML <script>/<link>/SW references and JS/TS relative/root imports exist."""
    html_files = _iter_source_files(ws, (".html", ".htm"), skip_tests=True)
    js_files = _iter_source_files(ws, (".js", ".mjs", ".ts", ".tsx"), skip_tests=True)
    if not html_files and not js_files:
        return StrictCheckResult(
            name="strict_frontend_imports",
            passed=True,
            status="skipped",
            message="No HTML or JS/TS source files to validate",
        )

    missing_refs: list[str] = []
    for html_file in html_files:
        try:
            text = html_file.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        rel_html = html_file.relative_to(ws).as_posix()
        parser = _AssetLinkParser()
        try:
            parser.feed(text)
        except Exception:
            continue
        for kind, ref in parser.refs:
            if not _target_exists_for_ref(ws, html_file, ref):
                missing_refs.append(f"{rel_html} ({kind} '{ref}')")
        inline_blob = "\n".join(parser.inline_scripts)
        for m in _JS_IMPORT_RE.finditer(inline_blob):
            spec = m.group(1).strip()
            if spec.startswith(("/", ".")) and not _target_exists_for_ref(ws, html_file, spec):
                missing_refs.append(f"{rel_html} (module import '{spec}')")
        for m in _SW_REG_RE.finditer(text):
            sw_ref = m.group(1).strip()
            if sw_ref.startswith(("/", ".")) and not _target_exists_for_ref(ws, html_file, sw_ref):
                missing_refs.append(f"{rel_html} (serviceWorker '{sw_ref}')")

    for js_file in js_files:
        try:
            text = js_file.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        rel_js = js_file.relative_to(ws).as_posix()
        for m in _JS_IMPORT_RE.finditer(text):
            spec = m.group(1).strip()
            if spec.startswith(".") and not _target_exists_for_ref(ws, js_file, spec):
                missing_refs.append(f"{rel_js} (import '{spec}')")

    findings: tuple[str, ...] = ()
    if missing_refs:
        deduped = sorted(set(missing_refs))
        findings = (f"Unresolved local asset/module references: {', '.join(deduped[:12])}",)
    return StrictCheckResult(
        name="strict_frontend_imports",
        passed=not findings,
        status="passed" if not findings else "failed",
        message="All local HTML/JS imports and asset links resolve on disk" if not findings else findings[0],
        findings=findings,
        evidence={"missing_references": sorted(set(missing_refs))},
    )


def _find_node_entrypoint(ws: Path) -> Path | None:
    pkg_json = ws / "package.json"
    candidates: list[str] = []
    if pkg_json.is_file():
        try:
            pkg = json.loads(pkg_json.read_text(encoding="utf-8"))
            if isinstance(pkg.get("main"), str):
                candidates.append(pkg["main"])
            start_cmd = str((pkg.get("scripts") or {}).get("start") or "")
            m = re.search(r"\bnode\s+([^\s\"']+\.(?:js|mjs|cjs))", start_cmd)
            if m:
                candidates.append(m.group(1))
        except Exception:
            pass
    candidates.extend(["src/server.js", "src/backend/server.js", "server.js", "index.js"])
    for rel in candidates:
        p = ws / rel
        if p.is_file():
            return p
    return None


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def check_http_boot_probe(ws: Path, *, timeout_seconds: float = 4.0) -> StrictCheckResult:
    """Spawn runnable Node web entrypoint briefly on an ephemeral port and probe /api/health & /."""
    entry = _find_node_entrypoint(ws)
    if entry is None or not (ws / "node_modules").is_dir():
        return StrictCheckResult(
            name="strict_http_boot_probe",
            passed=True,
            status="skipped",
            message="No runnable Node web server + node_modules to probe",
        )

    port = _pick_free_port()
    from validators.kernel.workspace import safe_temp_dir

    findings: list[str] = []
    evidence: dict[str, Any] = {"entrypoint": entry.relative_to(ws).as_posix(), "port": port}
    with safe_temp_dir(prefix="stackmind-probe-") as tmp_dir:
        notes_tmp = str(Path(tmp_dir) / "probe-notes.json")
        from validators.kernel.sandbox import ProcessSandbox
        from validators.kernel.workspace import ScratchWorkspace

        env = ProcessSandbox(ScratchWorkspace(ws, ws, "http-probe"))._child_env(
            extra={
                "PORT": str(port),
                "HOST": "127.0.0.1",
                "NODE_ENV": "test",
                "NOTES_FILE_PATH": notes_tmp,
            }
        )
        proc = subprocess.Popen(
            ["node", str(entry)],
            cwd=str(ws),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + timeout_seconds
            probe_statuses: dict[str, int] = {}
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            ready = False
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    break
                try:
                    with opener.open(f"http://127.0.0.1:{port}/api/health", timeout=1.0) as resp:
                        probe_statuses["/api/health"] = resp.status
                        ready = True
                        break
                except urllib.error.HTTPError as herr:
                    probe_statuses["/api/health"] = herr.code
                    ready = True
                    break
                except Exception:
                    time.sleep(0.15)

            if proc.poll() is not None and not ready:
                _out, err = proc.communicate(timeout=2)
                tail = (err or _out or "").strip()[-400:]
                findings.append(f"Server entrypoint exited during boot (rc={proc.returncode}): {tail}")
            elif not ready:
                findings.append(f"Server entrypoint did not respond on 127.0.0.1:{port} within {timeout_seconds}s")
            else:
                evidence["probe_statuses"] = probe_statuses
                health_code = probe_statuses.get("/api/health", 0)
                if health_code >= 400:
                    findings.append(f"GET /api/health returned HTTP {health_code}")
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)

    return StrictCheckResult(
        name="strict_http_boot_probe",
        passed=not findings,
        status="passed" if not findings else "failed",
        message="Server boot & /api/health probe passed" if not findings else "; ".join(findings),
        findings=tuple(findings),
        evidence=evidence,
    )


def evaluate_strict_runtime_checks(
    ws: Path,
    state: Any = None,
    *,
    run_boot_probe: bool = True,
) -> dict[str, Any]:
    """Run deterministic strict runtime checks in 'shadow' or 'enforce' mode."""
    mode = strict_gates_mode()
    raw_results = [
        check_manifest_and_dependencies(ws),
        check_frontend_imports_and_assets(ws),
    ]
    if run_boot_probe:
        raw_results.append(check_http_boot_probe(ws))

    findings: list[dict[str, Any]] = []
    for item in raw_results:
        if not item.passed:
            for msg in item.findings:
                findings.append({
                    "check": item.name,
                    "mode": mode,
                    "message": msg,
                    "evidence": dict(item.evidence),
                })

    if state is not None and findings:
        existing = list(getattr(state, "strict_gate_shadow_findings", []) or [])
        seen = {(f.get("check"), f.get("message")) for f in existing if isinstance(f, dict)}
        for f in findings:
            key = (f["check"], f["message"])
            if key not in seen:
                existing.append(f)
                seen.add(key)
        state.strict_gate_shadow_findings = existing[-50:]

    return {
        "mode": mode,
        "results": raw_results,
        "findings": findings,
        "would_block": bool(findings),
        "enforced_block": mode == "enforce" and bool(findings),
    }
