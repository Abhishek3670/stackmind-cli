"""Contained process execution rooted in a ScratchWorkspace."""

from __future__ import annotations

import hashlib
import io
import json
import os
import posixpath
import re
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import Any, Literal, Mapping, Sequence

from .workspace import ScratchWorkspace, WorkspaceEscapeError

# Environment variables copied into sandboxed children. Everything else in the
# daemon environment (API keys, tokens, cloud credentials, service URLs) is
# dropped: a sandboxed command must never be able to read the parent's secrets
# via os.environ.
#
# Justification per entry:
# - PATH: executable resolution for bare commands (pytest, git, npm) and venv
#   continuation (.venv/Scripts is on the parent's PATH).
# - HOME / USERPROFILE / HOMEDRIVE / HOMEPATH: user config lookup for git/npm.
# - TEMP / TMP / TMPDIR: temp-file locations used by most toolchains.
# - LANG / LC_ALL / LANGUAGE: locale; some tools crash without them.
# - Windows runtime essentials: python.exe fails to initialize without
#   SystemRoot; npm/git/MSVC tooling expects SYSTEMDRIVE, WINDIR, COMSPEC,
#   PATHEXT, APPDATA, LOCALAPPDATA, PROGRAMFILES, ALLUSERSPROFILE, PUBLIC.
DEFAULT_ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH",
    "PYTHONPATH",
    "HOME",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "TEMP",
    "TMP",
    "TMPDIR",
    "LANG",
    "LC_ALL",
    "LANGUAGE",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "ALLUSERSPROFILE",
    "PUBLIC",
)

# Resource limit defaults (Phase 3).
def _default_memory_limit_bytes() -> int:
    raw = os.environ.get("STACKMIND_SANDBOX_MEMORY_MB", "").strip()
    if raw:
        try:
            mb = int(raw)
            if mb > 0:
                return mb * 1024 * 1024
        except ValueError:
            pass
    # 4 GB prevents runaway bombs while giving Node/npm/Vite/Vitest sufficient arena headroom.
    return 4096 * 1024 * 1024


DEFAULT_MEMORY_LIMIT_BYTES: int = _default_memory_limit_bytes()
# CPU time limit: 60s CPU execution time prevents runaway loops from spinning cores indefinitely.
DEFAULT_CPU_LIMIT_SECONDS: float = 60.0

_SENTINEL = object()

# POSIX limits are applied by a tiny compiled C shim that is exec'd BEFORE the
# real command: it applies setrlimit() and then execvp()s the actual argv. This
# keeps every post-fork/pre-exec operation a libc syscall sequence with no
# Python code running between fork and exec, which eliminates the documented
# preexec_fn deadlock class in multi-threaded parents (CPython runs
# PyObject_Call in the forked child for preexec_fn, holding a forked copy of
# every lock another parent thread held at fork time; it also disables vfork
# when preexec_fn is set). The shim's own syscalls (getenv/setrlimit/execvp)
# are async-signal-safe and do not malloc or take locks in glibc.
_SHIM_SOURCE = r'''#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <sys/types.h>
#include <unistd.h>
int main(int argc, char **argv) {
    const char *mem = getenv("STACKMIND_RLIMIT_BYTES");
    const char *cpu = getenv("STACKMIND_RLIMIT_CPU");
    struct rlimit rl;
    if (mem) {
        rl.rlim_cur = rl.rlim_max = (rlim_t)strtoull(mem, 0, 10);
        setrlimit(RLIMIT_AS, &rl);
        setrlimit(RLIMIT_DATA, &rl);
    }
    if (cpu) {
        int secs = atoi(cpu);
        rl.rlim_cur = (rlim_t)secs;
        rl.rlim_max = (rlim_t)(secs + 1);
        setrlimit(RLIMIT_CPU, &rl);
    }
    /* Strip wrapper-only env vars before handing off to the sandboxed child. */
    unsetenv("STACKMIND_RLIMIT_BYTES");
    unsetenv("STACKMIND_RLIMIT_CPU");
    if (argc < 2) return 125;
    execvp(argv[1], &argv[1]);
    int saved_errno = errno;
    if (saved_errno == ENOENT) {
        fprintf(stderr, "Command execution '%s' failed: executable or file not found.\n", argv[1]);
    } else {
        fprintf(stderr, "Command execution '%s' failed: %s.\n", argv[1], strerror(saved_errno));
    }
    return 127;
}
'''
_SHIM_PATH = Path(tempfile.gettempdir()) / "stackmind-rlimit-shim"


def _ensure_posix_shim() -> str | None:
    """Compile (once) and return the path of the setrlimit exec shim.

    Returns None when the shim cannot be built or on non-POSIX platforms; the
    caller then falls back to running the command directly without limits
    (graceful degradation, same policy as the previous implementation).
    """
    if sys.platform == "win32":
        return None
    source_path = _SHIM_PATH.with_suffix(".c")
    binary = str(_SHIM_PATH)
    try:
        if _SHIM_PATH.exists():
            # Trust the cached binary ONLY if the on-disk source matches the
            # current template and was not updated after the binary was built.
            if (
                source_path.exists()
                and source_path.read_text(encoding="utf-8") == _SHIM_SOURCE
                and _SHIM_PATH.stat().st_mtime >= source_path.stat().st_mtime
            ):
                return binary
        source_path.write_text(_SHIM_SOURCE, encoding="utf-8")
        subprocess.run(
            ["cc", "-O2", "-o", binary, str(source_path)],
            check=True,
            capture_output=True,
            timeout=30,
        )
        return binary
    except Exception:
        return None


# Win32 process creation flag (CREATE_SUSPENDED = 0x00000004).
# Defined unconditionally at module scope for cross-platform import integrity
# so dependent modules (e.g. process.py) can import it safely on Linux/POSIX.
# Only passed to creationflags on win32 when attaching a Windows Job Object.
_CREATE_SUSPENDED = 0x00000004

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryLimit", ctypes.c_size_t),
            ("PeakJobMemoryLimit", ctypes.c_size_t),
        ]

    _JOB_OBJECT_LIMIT_PROCESS_TIME = 0x00000002
    _JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
    _JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    _JobObjectExtendedLimitInformation = 9


def _setup_windows_job(
    memory_limit_bytes: int | None,
    cpu_time_limit_seconds: float | None,
) -> int | None:
    if sys.platform != "win32":
        return None
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        limit_flags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE

        if memory_limit_bytes is not None and memory_limit_bytes > 0:
            limit_flags |= (_JOB_OBJECT_LIMIT_PROCESS_MEMORY | _JOB_OBJECT_LIMIT_JOB_MEMORY)
            info.ProcessMemoryLimit = memory_limit_bytes
            info.JobMemoryLimit = memory_limit_bytes

        if cpu_time_limit_seconds is not None and cpu_time_limit_seconds > 0:
            limit_flags |= _JOB_OBJECT_LIMIT_PROCESS_TIME
            # Win32 time limit is specified in 100-nanosecond ticks (1s = 10,000,000 ticks)
            info.BasicLimitInformation.PerProcessUserTimeLimit = int(
                cpu_time_limit_seconds * 10_000_000
            )

        info.BasicLimitInformation.LimitFlags = limit_flags
        success = kernel32.SetInformationJobObject(
            job,
            _JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not success:
            kernel32.CloseHandle(job)
            return None
        return job
    except Exception:
        return None


def _resume_windows_main_thread(kernel32, pid: int) -> bool:
    """Resume the initial (main) thread of a CREATE_SUSPENDED child.

    CPython's Popen does not expose the child's thread handle, so locate it
    via the toolhelp snapshot: the first thread owned by the child process is
    the one CREATE_SUSPENDED paused.
    """
    TH32CS_SNAPTHREAD = 0x00000004
    THREAD_SUSPEND_RESUME = 0x0002

    class THREADENTRY32(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ThreadID", wintypes.DWORD),
            ("th32OwnerProcessID", wintypes.DWORD),
            ("tpBasePri", ctypes.c_long),
            ("tpDeltaPri", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
        ]

    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.Thread32First.argtypes = [wintypes.HANDLE, ctypes.POINTER(THREADENTRY32)]
    kernel32.Thread32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(THREADENTRY32)]
    kernel32.OpenThread.restype = wintypes.HANDLE
    kernel32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.ResumeThread.restype = wintypes.DWORD
    kernel32.ResumeThread.argtypes = [wintypes.HANDLE]

    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0)
    if not snapshot:
        return False
    entry = THREADENTRY32()
    entry.dwSize = ctypes.sizeof(THREADENTRY32)
    thread_id = None
    listed = kernel32.Thread32First(snapshot, ctypes.byref(entry))
    while listed:
        if entry.th32OwnerProcessID == pid:
            thread_id = entry.th32ThreadID
            break
        listed = kernel32.Thread32Next(snapshot, ctypes.byref(entry))
    kernel32.CloseHandle(snapshot)
    if thread_id is None:
        return False
    thread = kernel32.OpenThread(THREAD_SUSPEND_RESUME, False, thread_id)
    if not thread:
        return False
    try:
        return kernel32.ResumeThread(thread) != 0xFFFFFFFF  # (DWORD)-1 == error
    finally:
        kernel32.CloseHandle(thread)


def _assign_windows_job(job: int | None, proc: subprocess.Popen) -> bool:
    """Assign a SUSPENDED child to the job, then resume its main thread.

    The child is created with CREATE_SUSPENDED by the caller, so assignment
    happens strictly before any user instruction executes: there is no window
    in which the process can allocate memory or burn CPU outside the limits.

    Returns True only if the child was attached AND its main thread resumed.
    On any failure the caller must kill the child and fail closed: an
    unresumed child would hang, an unattached child would run without limits.
    """
    if sys.platform != "win32" or not job:
        return True
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        if not kernel32.AssignProcessToJobObject(job, int(proc._handle)):
            return False
        return _resume_windows_main_thread(kernel32, proc.pid)
    except Exception:
        return False


def _close_windows_job(job: int | None) -> None:
    if sys.platform != "win32" or not job:
        return
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CloseHandle(job)
    except Exception:
        pass


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str

    @property
    def exit_code(self) -> int:
        return self.returncode

    @property
    def is_resource_limit_failure(self) -> bool:
        """Check whether the command execution failed due to memory or CPU limits."""
        if "MemoryError" in self.stderr or "out of memory" in self.stderr.lower():
            return True
        if self.returncode in (3221225540, -1073741756, 0xC0000044):
            return True
        if self.returncode in (3221225495, -1073741801, 0xC0000017):
            return True
        if self.returncode in (-24, 128 + 24):
            return True
        return False


class ProcessSandbox:
    def __init__(
        self,
        workspace: ScratchWorkspace,
        *,
        env_allowlist: Sequence[str] | None = None,
        memory_limit_bytes: int | None = DEFAULT_MEMORY_LIMIT_BYTES,
        cpu_time_limit_seconds: float | None = DEFAULT_CPU_LIMIT_SECONDS,
    ) -> None:
        self.workspace = workspace
        self._custom_allowlist = env_allowlist is not None
        self.env_allowlist = tuple(
            env_allowlist if env_allowlist is not None else DEFAULT_ENV_ALLOWLIST
        )
        self.memory_limit_bytes = memory_limit_bytes
        self.cpu_time_limit_seconds = cpu_time_limit_seconds

    def _child_env(self, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        """Build the scrubbed child environment.

        Only allowlisted variables are inherited from the parent; Windows env
        names are case-insensitive, so matching is done case-insensitively and
        the parent's original casing is preserved. Explicit extras are merged
        last and win over inherited values.
        """
        allowed = {name.upper() for name in self.env_allowlist}
        env: dict[str, str] = {}
        seen: set[str] = set()
        for key, value in os.environ.items():
            marker = key.upper()
            if marker in allowed and marker not in seen:
                env[key] = value
                seen.add(marker)
        for key, value in (extra or {}).items():
            env[key] = value

        # Ensure venv Scripts directory and authoritative node_modules/.bin are on PATH
        path_key = "PATH"
        for k in env:
            if k.upper() == "PATH":
                path_key = k
                break
        existing_path = env.get(path_key, "")
        prepend_bins: list[str] = []
        if sys.executable:
            venv_bin = os.path.dirname(sys.executable)
            if venv_bin and venv_bin.lower() not in existing_path.lower():
                prepend_bins.append(venv_bin)
        auth_root = getattr(self.workspace, "authoritative_root", None)
        if auth_root is not None:
            auth_nm = Path(auth_root) / "node_modules"
            if auth_nm.is_dir():
                nm_bin = auth_nm / ".bin"
                if nm_bin.is_dir():
                    nm_bin_str = str(nm_bin)
                    if nm_bin_str.lower() not in existing_path.lower():
                        prepend_bins.append(nm_bin_str)
                auth_nm_str = str(auth_nm)
                existing_np = env.get("NODE_PATH", "")
                if auth_nm_str.lower() not in existing_np.lower():
                    env["NODE_PATH"] = f"{auth_nm_str}{os.pathsep}{existing_np}" if existing_np else auth_nm_str
        if prepend_bins:
            prefix = os.pathsep.join(prepend_bins)
            env[path_key] = f"{prefix}{os.pathsep}{existing_path}" if existing_path else prefix

        # Ensure workspace root is in PYTHONPATH so project packages/modules (e.g. src) resolve
        if "PYTHONPATH" in allowed or (extra and any(k.upper() == "PYTHONPATH" for k in extra)):
            pp_key = "PYTHONPATH"
            for k in env:
                if k.upper() == "PYTHONPATH":
                    pp_key = k
                    break
            existing_pp = env.get(pp_key, "")
            ws_root = str(self.workspace.root)
            if ws_root.lower() not in existing_pp.lower():
                env[pp_key] = f"{ws_root}{os.pathsep}{existing_pp}" if existing_pp else ws_root

        # Ensure non-interactive execution for package tools only under the
        # default sandbox allowlist; custom allowlists remain strict.
        if not self._custom_allowlist:
            env["CI"] = "true"
            env["npm_config_yes"] = "true"
            env["NONINTERACTIVE"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUTF8"] = "1"
        return env

    @staticmethod
    def _validate(command: Sequence[str]) -> None:
        if not command or not all(isinstance(part, str) and part for part in command):
            raise ValueError("Commands must be a non-empty string sequence")
        for argument in command[1:]:
            path = PurePath(argument.replace("\\", "/"))
            if path.is_absolute() or ".." in path.parts:
                raise WorkspaceEscapeError("Command contains an out-of-workspace path")

    def run(
        self,
        command: Sequence[str],
        timeout: float = 30,
        *,
        env_extra: Mapping[str, str] | None = None,
        memory_limit_bytes: int | None | object = _SENTINEL,
        cpu_time_limit_seconds: float | None | object = _SENTINEL,
    ) -> CommandResult:
        self._validate(command)

        effective_timeout = timeout
        if effective_timeout == 30:
            cmd0 = str(command[0]).lower() if command else ""
            cmd_joined = " ".join(str(c).lower() for c in command)
            long_running_bins = {
                "npm", "pnpm", "yarn", "npx", "pip", "pip3", "cargo",
                "pytest", "vitest", "playwright", "tsc", "dotnet", "mvn", "gradle",
            }
            long_running_subcmds = {
                "install", "update", "add", "build", "compile", "test",
                "generate", "migrate", "db:generate", "seed", "ci",
            }
            bin_name = Path(cmd0).stem.lower()
            if bin_name in long_running_bins or any(sub in cmd_joined for sub in long_running_subcmds):
                effective_timeout = 300.0

        mem_limit = (
            self.memory_limit_bytes
            if memory_limit_bytes is _SENTINEL
            else memory_limit_bytes
        )
        cpu_limit = (
            self.cpu_time_limit_seconds
            if cpu_time_limit_seconds is _SENTINEL
            else cpu_time_limit_seconds
        )

        job = None
        shim: str | None = None
        if sys.platform == "win32":
            job = _setup_windows_job(mem_limit, cpu_limit)
        else:
            if (mem_limit is not None and mem_limit > 0) or (
                cpu_limit is not None and cpu_limit > 0
            ):
                shim = _ensure_posix_shim()

        # Limits travel to the shim via the environment; the child's own env
        # is rebuilt from the allowlist, so these variables are injected into
        # that already-scrubbed environment (they are not inherited secrets).
        limit_env = self._child_env(env_extra)
        if shim is not None:
            if mem_limit is not None and mem_limit > 0:
                limit_env["STACKMIND_RLIMIT_BYTES"] = str(int(mem_limit))
            if cpu_limit is not None and cpu_limit > 0:
                limit_env["STACKMIND_RLIMIT_CPU"] = str(int(max(1, cpu_limit)))

        argv = [shim, *command] if shim is not None else list(command)

        # Windows: resolve executable through PATH/PATHEXT (e.g. npm -> npm.cmd) when not explicit
        if sys.platform == "win32" and argv:
            exe0 = argv[0]
            has_ext = os.path.splitext(exe0)[1].lower() in (".exe", ".cmd", ".bat", ".com")
            if not (os.path.isabs(exe0) and has_ext):
                resolved = shutil.which(exe0)
                if resolved:
                    argv = [resolved] + list(argv[1:])

        # Windows: create the child SUSPENDED so the Job Object (with its
        # memory/CPU limits) is attached before the first instruction runs.
        # POSIX: start_new_session gives the child its own process group
        # (setsid in libc, no Python post-fork hook) so the timeout path can
        # kill the whole tree via killpg.
        creationflags = _CREATE_SUSPENDED if (sys.platform == "win32" and job is not None) else 0

        proc = None
        try:
            try:
                if argv and argv[0] in ("python", "python3") and sys.executable:
                    argv = [sys.executable] + list(argv[1:])
                proc = subprocess.Popen(
                    argv,
                    cwd=self.workspace.root,
                    env=limit_env,
                    shell=False,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=(sys.platform != "win32"),
                    creationflags=creationflags,
                )
            except FileNotFoundError:
                exe = argv[0] if argv else "command"
                if sys.platform == "win32":
                    msg = (
                        f"Command execution '{exe}' failed: executable or file not found. "
                        f"Host OS is Windows (win32). '{exe}' is not a native Windows binary. "
                        "Use StackMind built-in tools (list_directory, read_file, grep, write_file) "
                        "or native Windows executables (pytest, python, git)."
                    )
                else:
                    msg = f"Command execution '{exe}' failed: executable or file not found."
                return CommandResult(127, "", msg)
            if job is not None and not _assign_windows_job(job, proc):
                # Fail closed: never execute a command whose limits could not
                # be attached before its first instruction.
                proc.kill()
                raise RuntimeError(
                    "sandbox: could not attach child to Job Object; limits "
                    "cannot be guaranteed, command refused"
                )

            try:
                stdout, stderr = proc.communicate(timeout=effective_timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                if sys.platform != "win32":
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except (ProcessLookupError, OSError):
                        pass
                stdout, stderr = proc.communicate()
                raise

            returncode = proc.poll() if proc.poll() is not None else 0
            return CommandResult(returncode, stdout, stderr)
        finally:
            if job is not None:
                _close_windows_job(job)


# ---------------------------------------------------------------------------
# Phase 1 Hardening Spike: Host Scratch Guards, Safe Parsers & DockerSandbox
# ---------------------------------------------------------------------------

class HostBoundaryError(PermissionError):
    """Raised when sandboxed output or container configuration violates host trust boundaries."""


_WIN_REPARSE_POINT_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
_UNSAFE_YAML_TAG_RE = re.compile(r"(?:^|\s)![!a-zA-Z0-9_./:-]+")
_IMAGE_DIGEST_RE = re.compile(r"(?:^|@)sha256:[0-9a-f]{64}$")
_FORBIDDEN_CONTAINER_TOKENS = (
    "--privileged",
    "--cap-add",
    "docker.sock",
    "docker_engine",
    ".daemon_token",
    "daemon.token",
    ".stackmindcli",
)


def _is_digest_pinned_image(image: str) -> bool:
    return bool(isinstance(image, str) and _IMAGE_DIGEST_RE.search(image.strip()))


def _parse_uid_gid(uid_gid: str) -> tuple[int, int]:
    parts = uid_gid.split(":")
    if len(parts) != 2:
        return 65534, 65534
    try:
        return int(parts[0]), int(parts[1])
    except ValueError:
        return 65534, 65534


def canonicalize_workspace_rel_path(rel_path: str) -> str:
    """Canonicalize and validate a relative workspace path across POSIX and Windows.

    Rejects NUL/control characters, Windows ADS/drive colons (``::$DATA``),
    absolute prefixes, ``..``/``.`` segments, and trailing dots or spaces on
    any path component.
    """
    if not isinstance(rel_path, str) or not rel_path.strip():
        raise HostBoundaryError("Path must be a non-empty relative string")
    if "\x00" in rel_path or any(ord(ch) < 32 for ch in rel_path):
        raise HostBoundaryError("Path contains forbidden control characters")

    normalized = rel_path.replace("\\", "/")
    if normalized.startswith("/") or ":" in normalized:
        raise HostBoundaryError(f"Absolute paths, drive letters, and ADS streams are forbidden: {rel_path!r}")

    parts = normalized.split("/")
    clean_parts: list[str] = []
    for part in parts:
        if not part or part in (".", ".."):
            raise HostBoundaryError(f"Empty or traversal path segment forbidden: {rel_path!r}")
        if part.endswith((" ", ".")) or any(ch in '<>"|?*' for ch in part):
            raise HostBoundaryError(f"Illegal Windows filename segment {part!r} in {rel_path!r}")
        clean_parts.append(part)

    return posixpath.normpath("/".join(clean_parts))


def _reject_unsafe_stat(target: Path, *, allow_dir: bool = False) -> os.stat_result:
    """Inspect a path without following symlinks/junctions and reject links or special files."""
    try:
        st = os.lstat(target)
    except OSError as exc:
        raise HostBoundaryError(f"Cannot lstat scratch path {target}: {exc}") from exc

    if stat.S_ISLNK(st.st_mode):
        raise HostBoundaryError(f"Refusing symlink in scratch: {target}")

    win_attrs = getattr(st, "st_file_attributes", 0)
    if win_attrs & _WIN_REPARSE_POINT_ATTR:
        raise HostBoundaryError(f"Refusing reparse point / junction symlink in scratch: {target}")

    if stat.S_ISDIR(st.st_mode):
        if not allow_dir:
            raise HostBoundaryError(f"Expected regular file, found directory: {target}")
        return st

    if not stat.S_ISREG(st.st_mode):
        raise HostBoundaryError(f"Refusing non-regular file (FIFO/device/socket) in scratch: {target}")

    if st.st_nlink > 1:
        raise HostBoundaryError(f"Refusing hardlink (link count={st.st_nlink} > 1) in scratch: {target}")

    return st


def _resolve_verified_scratch_entry(root: Path, rel_path: str) -> tuple[Path, str]:
    canon = canonicalize_workspace_rel_path(rel_path)
    root_abs = Path(os.path.abspath(root))
    _reject_unsafe_stat(root_abs, allow_dir=True)

    cur = root_abs
    parts = canon.split("/")
    for idx, part in enumerate(parts):
        cur = cur / part
        is_last = idx == len(parts) - 1
        _reject_unsafe_stat(cur, allow_dir=not is_last)
    return cur, canon


def safe_read_scratch_bytes(
    scratch_root: Path | str,
    rel_path: str,
    *,
    max_bytes: int = 16 * 1024 * 1024,
) -> bytes:
    """Read a regular scratch file without following symlinks, junctions, or hardlinks."""
    target, _ = _resolve_verified_scratch_entry(Path(scratch_root), rel_path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(target, flags)
    except OSError as exc:
        raise HostBoundaryError(f"Failed safe open (O_NOFOLLOW) for {rel_path!r}: {exc}") from exc

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise HostBoundaryError(f"Refusing non-regular open fd for {rel_path!r}")
        if st.st_nlink > 1:
            raise HostBoundaryError(f"Refusing hardlink (link count={st.st_nlink} > 1) for {rel_path!r}")
        if st.st_size > max_bytes:
            raise HostBoundaryError(f"Scratch file {rel_path!r} exceeds size cap ({st.st_size} > {max_bytes})")
        with os.fdopen(fd, "rb", closefd=True) as handle:
            fd = -1
            data = handle.read(max_bytes + 1)
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass

    if len(data) > max_bytes:
        raise HostBoundaryError(f"Scratch file {rel_path!r} exceeds size cap ({max_bytes} bytes)")
    return data


def safe_parse_json_bounded(raw_text: str | bytes, *, max_bytes: int = 1024 * 1024) -> Any:
    """Decode and parse JSON with a strict byte size limit."""
    raw_bytes = raw_text.encode("utf-8") if isinstance(raw_text, str) else bytes(raw_text)
    if len(raw_bytes) > max_bytes:
        raise HostBoundaryError(f"JSON payload exceeds max size ({len(raw_bytes)} > {max_bytes})")
    try:
        return json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HostBoundaryError(f"Invalid JSON payload: {exc}") from exc


def safe_parse_yaml_bounded(raw_text: str | bytes, *, max_bytes: int = 1024 * 1024) -> Any:
    """Parse YAML safely with a byte cap and explicit rejection of custom/Python tags."""
    import yaml

    raw_bytes = raw_text.encode("utf-8") if isinstance(raw_text, str) else bytes(raw_text)
    if len(raw_bytes) > max_bytes:
        raise HostBoundaryError(f"YAML payload exceeds max size ({len(raw_bytes)} > {max_bytes})")
    text = raw_bytes.decode("utf-8", errors="strict")
    for line in text.splitlines():
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        if "!!python" in stripped or _UNSAFE_YAML_TAG_RE.search(stripped):
            raise HostBoundaryError(f"Refusing unsafe YAML tag in sandbox output: {stripped[:120]!r}")
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise HostBoundaryError(f"Invalid or unsafe YAML payload: {exc}") from exc


@dataclass(frozen=True)
class VerifiedSnapshot:
    """Immutable, SHA-256-sealed snapshot frozen from scratch prior to promotion."""

    files: Mapping[str, bytes]
    hashes: Mapping[str, str]
    digest: str

    def verify_integrity(self) -> None:
        hasher = hashlib.sha256()
        for rel_path in sorted(self.files):
            content = self.files[rel_path]
            actual = hashlib.sha256(content).hexdigest()
            if actual != self.hashes.get(rel_path):
                raise HostBoundaryError(f"Snapshot hash mismatch for {rel_path!r}")
            hasher.update(f"{rel_path}\0{actual}\n".encode("utf-8"))
        if hasher.hexdigest() != self.digest:
            raise HostBoundaryError("Snapshot manifest digest verification failed")


def freeze_verified_snapshot(
    scratch_root: Path | str,
    *,
    max_file_bytes: int = 16 * 1024 * 1024,
    max_total_bytes: int = 64 * 1024 * 1024,
) -> VerifiedSnapshot:
    """Freeze and hash a symlink/hardlink-free snapshot from scratch into immutable memory."""
    root = Path(os.path.abspath(scratch_root))
    _reject_unsafe_stat(root, allow_dir=True)

    files: dict[str, bytes] = {}
    hashes: dict[str, str] = {}
    total_bytes = 0

    def _walk_dir(current: Path, rel_prefix: str) -> None:
        nonlocal total_bytes
        _reject_unsafe_stat(current, allow_dir=True)
        with os.scandir(current) as entries:
            sorted_entries = sorted(entries, key=lambda e: e.name)
        for entry in sorted_entries:
            child_rel = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
            canon = canonicalize_workspace_rel_path(child_rel)
            child_path = current / entry.name
            if entry.is_symlink():
                raise HostBoundaryError(f"Refusing symlink in scratch: {canon!r}")
            st = _reject_unsafe_stat(child_path, allow_dir=entry.is_dir(follow_symlinks=False))
            if stat.S_ISDIR(st.st_mode):
                _walk_dir(child_path, canon)
                continue
            data = safe_read_scratch_bytes(root, canon, max_bytes=max_file_bytes)
            total_bytes += len(data)
            if total_bytes > max_total_bytes:
                raise HostBoundaryError(f"Scratch snapshot exceeds total size cap ({max_total_bytes} bytes)")
            files[canon] = data
            hashes[canon] = hashlib.sha256(data).hexdigest()

    _walk_dir(root, "")

    manifest = hashlib.sha256()
    for rel_path in sorted(hashes):
        manifest.update(f"{rel_path}\0{hashes[rel_path]}\n".encode("utf-8"))

    return VerifiedSnapshot(files=files, hashes=hashes, digest=manifest.hexdigest())


def promote_verified_snapshot(
    snapshot: VerifiedSnapshot,
    target_root: Path | str,
    *,
    allowed_paths: set[str] | None = None,
    contract: Any = None,
    explicit_widening_requests: Sequence[str] = (),
    approved_execution_paths: Sequence[str] = (),
) -> list[str]:
    """Promote exact bytes from a frozen VerifiedSnapshot into target_root without re-reading scratch.

    When ``contract`` is provided, applies Phase 4 deterministic promotion triage:
    auto-drops cache/temp junk, auto-rejects unrequested out-of-scope paths, and
    escalates via ``ScopeCeilingEscalationError`` (``WAITING_FOR_HUMAN``) on
    explicit widening requests or unapproved execution-bearing deliverables.
    """
    snapshot.verify_integrity()
    effective_allowed = set(allowed_paths) if allowed_paths is not None else None
    if contract is not None:
        from validators.kernel.capability_ceilings import (
            ScopeCeilingEscalationError,
            triage_promotion_snapshot,
        )

        triage = triage_promotion_snapshot(
            snapshot,
            contract=contract,
            explicit_widening_requests=explicit_widening_requests,
            approved_execution_paths=approved_execution_paths,
        )
        if triage.requires_human_escalation and triage.grant_diff is not None:
            raise ScopeCeilingEscalationError(
                f"Promotion for {triage.grant_diff.get('wo_id')} escalated to WAITING_FOR_HUMAN due to explicit widening request",
                grant_diff=triage.grant_diff,
            )
        triage_allowed = set(triage.promotable)
        effective_allowed = (
            triage_allowed if effective_allowed is None else (effective_allowed & triage_allowed)
        )

    dest_root = Path(os.path.abspath(target_root))
    _reject_unsafe_stat(dest_root, allow_dir=True)

    promoted: list[str] = []
    for rel_path in sorted(snapshot.files):
        canon = canonicalize_workspace_rel_path(rel_path)
        if effective_allowed is not None and canon not in effective_allowed:
            continue
        parts = canon.split("/")
        cur = dest_root
        for parent_part in parts[:-1]:
            cur = cur / parent_part
            if cur.exists() or os.path.lexists(cur):
                _reject_unsafe_stat(cur, allow_dir=True)
            else:
                cur.mkdir(exist_ok=True)
        dest_file = cur / parts[-1]
        if dest_file.exists() or os.path.lexists(dest_file):
            _reject_unsafe_stat(dest_file, allow_dir=False)
        dest_file.write_bytes(snapshot.files[rel_path])
        promoted.append(canon)
    return promoted


class _BoundedStreamReader:
    """Wrap a binary stream and fail closed as soon as read bytes exceed max_bytes."""

    def __init__(self, stream: Any, *, max_bytes: int) -> None:
        self._stream = stream
        self._max_bytes = max_bytes
        self.bytes_read = 0

    def read(self, size: int = -1) -> bytes:
        chunk = self._stream.read(size)
        if not chunk:
            return b""
        self.bytes_read += len(chunk)
        if self.bytes_read > self._max_bytes:
            raise HostBoundaryError(
                f"Tar stream exceeded streaming byte cap ({self.bytes_read} > {self._max_bytes})"
            )
        return chunk


def extract_tar_stream_safely(
    stream: Any,
    dest_root: Path | str,
    *,
    max_stream_bytes: int = 64 * 1024 * 1024,
    max_unpacked_bytes: int = 64 * 1024 * 1024,
    max_file_bytes: int = 16 * 1024 * 1024,
    max_entries: int = 5000,
) -> dict[str, bytes]:
    """Stream-extract a tar archive rejecting links, devices, path escapes, and oversized streams mid-transfer."""
    dest = Path(os.path.abspath(dest_root))
    _reject_unsafe_stat(dest, allow_dir=True)
    extracted: dict[str, bytes] = {}
    total_unpacked = 0
    entry_count = 0
    bounded = _BoundedStreamReader(stream, max_bytes=max_stream_bytes)

    try:
        tf = tarfile.open(fileobj=bounded, mode="r|*", bufsize=65536)
    except tarfile.TarError as exc:
        raise HostBoundaryError(f"Invalid tar stream: {exc}") from exc

    try:
        with tf:
            for member in tf:
                entry_count += 1
                if entry_count > max_entries:
                    raise HostBoundaryError(f"Tar stream exceeds max entries ({entry_count} > {max_entries})")
                if member.issym():
                    raise HostBoundaryError(f"Refusing symlink entry in tar stream: {member.name!r}")
                if member.islnk():
                    raise HostBoundaryError(f"Refusing hardlink entry in tar stream: {member.name!r}")
                if not (member.isreg() or member.isdir()):
                    raise HostBoundaryError(f"Refusing special/device entry in tar stream: {member.name!r}")

                raw_name = member.name.rstrip("/")
                if raw_name.startswith("./"):
                    raw_name = raw_name[2:]
                if not raw_name or raw_name == ".":
                    continue
                canon = canonicalize_workspace_rel_path(raw_name)
                parts = canon.split("/")
                cur = dest
                for parent_part in parts[:-1]:
                    cur = cur / parent_part
                    if cur.exists() or os.path.lexists(cur):
                        _reject_unsafe_stat(cur, allow_dir=True)
                    else:
                        cur.mkdir(exist_ok=True)
                target = cur / parts[-1]
                if member.isdir():
                    if target.exists() or os.path.lexists(target):
                        _reject_unsafe_stat(target, allow_dir=True)
                    else:
                        target.mkdir(exist_ok=True)
                    continue

                if member.size < 0 or member.size > max_file_bytes:
                    raise HostBoundaryError(f"Tar entry {canon!r} exceeds per-file byte cap ({member.size} > {max_file_bytes})")
                if total_unpacked + member.size > max_unpacked_bytes:
                    raise HostBoundaryError(f"Tar entry {canon!r} exceeds extraction byte cap")

                reader = tf.extractfile(member)
                if reader is None:
                    raise HostBoundaryError(f"Missing payload for regular file {canon!r}")
                chunks: list[bytes] = []
                member_read = 0
                while True:
                    chunk = reader.read(min(65536, max_file_bytes - member_read + 1))
                    if not chunk:
                        break
                    member_read += len(chunk)
                    if member_read > member.size or total_unpacked + member_read > max_unpacked_bytes:
                        raise HostBoundaryError(f"Truncated/oversized tar member {canon!r}")
                    chunks.append(chunk)
                payload = b"".join(chunks)
                if len(payload) != member.size:
                    raise HostBoundaryError(f"Truncated tar member {canon!r} ({len(payload)} != {member.size})")
                total_unpacked += len(payload)
                if target.exists() or os.path.lexists(target):
                    _reject_unsafe_stat(target, allow_dir=False)
                target.write_bytes(payload)
                extracted[canon] = payload
    except tarfile.TarError as exc:
        raise HostBoundaryError(f"Invalid tar stream: {exc}") from exc

    return extracted


def extract_tar_safely(
    tar_bytes: bytes,
    dest_root: Path | str,
    *,
    max_bytes: int = 64 * 1024 * 1024,
    max_entries: int = 5000,
    max_file_bytes: int = 16 * 1024 * 1024,
) -> dict[str, bytes]:
    """Extract an in-memory tar stream rejecting symlinks, hardlinks, devices, and path escapes."""
    if len(tar_bytes) > max_bytes:
        raise HostBoundaryError(f"Tar stream exceeds size limit ({len(tar_bytes)} > {max_bytes})")
    return extract_tar_stream_safely(
        io.BytesIO(tar_bytes),
        dest_root,
        max_stream_bytes=max_bytes,
        max_unpacked_bytes=max_bytes,
        max_file_bytes=max_file_bytes,
        max_entries=max_entries,
    )


class TarScratchTransport:
    """Tar-stream scratch export/import helper for container-private scratch isolation."""

    @staticmethod
    def pack_directory(
        src_root: Path | str,
        *,
        max_bytes: int = 64 * 1024 * 1024,
        max_entries: int = 5000,
        max_file_bytes: int = 16 * 1024 * 1024,
        uid: int = 65534,
        gid: int = 65534,
        root_subdir: str | None = None,
    ) -> bytes:
        snap = freeze_verified_snapshot(src_root, max_file_bytes=max_file_bytes, max_total_bytes=max_bytes)
        if len(snap.files) > max_entries:
            raise HostBoundaryError(f"Workspace exceeds tar entry cap ({len(snap.files)} > {max_entries})")

        buf = io.BytesIO()
        emitted_dirs: set[str] = set()
        prefix = f"{root_subdir.strip('/')}/" if root_subdir else ""
        with tarfile.open(fileobj=buf, mode="w") as tf:
            root_dir_name = root_subdir.strip("/") if root_subdir else "."
            root_dir = tarfile.TarInfo(name=root_dir_name)
            root_dir.type = tarfile.DIRTYPE
            root_dir.mode = 0o755
            root_dir.uid = uid
            root_dir.gid = gid
            tf.addfile(root_dir)

            for rel_path, content in sorted(snap.files.items()):
                parts = rel_path.split("/")
                for depth in range(1, len(parts)):
                    dir_rel = prefix + "/".join(parts[:depth])
                    if dir_rel not in emitted_dirs:
                        emitted_dirs.add(dir_rel)
                        d_info = tarfile.TarInfo(name=dir_rel)
                        d_info.type = tarfile.DIRTYPE
                        d_info.mode = 0o755
                        d_info.uid = uid
                        d_info.gid = gid
                        tf.addfile(d_info)

                info = tarfile.TarInfo(name=f"{prefix}{rel_path}")
                info.size = len(content)
                info.mode = 0o644
                info.uid = uid
                info.gid = gid
                tf.addfile(info, io.BytesIO(content))

        tar_bytes = buf.getvalue()
        if len(tar_bytes) > max_bytes:
            raise HostBoundaryError(f"Inbound tar stream exceeds byte cap ({len(tar_bytes)} > {max_bytes})")
        return tar_bytes

    @staticmethod
    def unpack_to_directory(
        tar_bytes: bytes,
        dest_root: Path | str,
        *,
        max_bytes: int = 64 * 1024 * 1024,
        max_entries: int = 5000,
    ) -> dict[str, bytes]:
        return extract_tar_safely(tar_bytes, dest_root, max_bytes=max_bytes, max_entries=max_entries)


@dataclass(frozen=True)
class DockerSandboxConfig:
    """Locked-down container configuration for DockerSandbox."""

    image: str = "python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016"
    memory_limit_bytes: int = field(default_factory=_default_memory_limit_bytes)
    cpu_limit: float = 2.0
    pids_limit: int = 128
    uid_gid: str = "65534:65534"
    tmpfs_spec: str = "/tmp:rw,noexec,nosuid,size=256m"
    container_workdir: str = "/workspace"
    scratch_mode: Literal["bind_mount", "tar_export"] = "tar_export"
    extra_mounts: tuple[tuple[Path, str, str], ...] = ()
    allow_loopback: bool = False
    require_pinned_image: bool = True
    max_tar_stream_bytes: int = 64 * 1024 * 1024
    max_tar_entries: int = 5000
    max_file_bytes: int = 16 * 1024 * 1024
    expected_toolchain_store: Any = None


class DockerSandbox:
    """Execute untrusted workspace commands inside an isolated non-root --network=none container."""

    def __init__(
        self,
        workspace: ScratchWorkspace,
        *,
        config: DockerSandboxConfig | None = None,
        env_allowlist: Sequence[str] | None = None,
    ) -> None:
        self.workspace = workspace
        self.config = config or DockerSandboxConfig()
        if self.config.scratch_mode not in ("bind_mount", "tar_export"):
            raise ValueError(f"Unsupported DockerSandbox scratch_mode: {self.config.scratch_mode!r}")
        self.env_allowlist = tuple(env_allowlist) if env_allowlist is not None else ("PATH", "PYTHONPATH", "LANG")
        self.last_verified_snapshot: VerifiedSnapshot | None = None
        self.last_inspect_report: dict[str, Any] | None = None
        self.last_run_timings: dict[str, float] | None = None

    @staticmethod
    def check_readiness(*, insecure_no_sandbox: bool = False) -> tuple[bool, str]:
        """Return (ready, message) for the Docker sandbox backend."""
        if shutil.which("docker") is None:
            if insecure_no_sandbox:
                return True, "Sandbox backend bypassed (insecure_no_sandbox=True; docker not on PATH)"
            return (
                False,
                "Sandbox backend unavailable: docker CLI not found on PATH; install and start Docker Desktop",
            )
        try:
            proc = subprocess.run(
                ["docker", "info", "--format", "{{.OSType}}|{{.ServerVersion}}"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            info_text = proc.stdout.strip()
            if proc.returncode == 0 and info_text:
                if "|" in info_text:
                    os_type, server_ver = (part.strip() for part in info_text.split("|", 1))
                    if os_type.lower() == "linux" and server_ver:
                        return True, f"Docker sandbox ready (server {server_ver})"
                    if os_type and os_type.lower() != "linux":
                        if insecure_no_sandbox:
                            return True, (
                                f"Sandbox backend bypassed (insecure_no_sandbox=True; "
                                f"Docker daemon OSType={os_type!r}, Linux containers required)"
                            )
                        return False, (
                            f"Sandbox backend unavailable: Docker daemon is in {os_type}-containers "
                            "mode; switch Docker Desktop to Linux containers"
                        )
                else:
                    return True, f"Docker sandbox ready (server {info_text})"
        except Exception as exc:
            if insecure_no_sandbox:
                return True, f"Sandbox backend bypassed (insecure_no_sandbox=True): {exc}"
            return (
                False,
                f"Sandbox backend unavailable: start Docker Desktop ({exc})",
            )
        if insecure_no_sandbox:
            return True, "Sandbox backend bypassed (insecure_no_sandbox=True; Docker Desktop not running)"
        return False, "Sandbox backend unavailable: start Docker Desktop (docker daemon unreachable)"

    @classmethod
    def ensure_ready(cls, *, insecure_no_sandbox: bool = False) -> None:
        """Fail closed with a clear operator message when Docker Desktop is required but unavailable."""
        ok, msg = cls.check_readiness(insecure_no_sandbox=insecure_no_sandbox)
        if not ok:
            raise HostBoundaryError(msg)
    def validate_mount_manifest(
        self,
        args: Sequence[str],
        *,
        expected_volume: str | None = None,
    ) -> None:
        """Fail closed before spawn if mounts, image digest, or caps escape the expected sandbox manifest."""
        if self.config.require_pinned_image and not _is_digest_pinned_image(self.config.image):
            raise HostBoundaryError(
                f"Docker image must be digest-pinned (@sha256:...), got {self.config.image!r}"
            )
        if self.config.expected_toolchain_store is not None:
            expected_id = self.config.expected_toolchain_store.expected_toolchain_image_id()
            if expected_id and self.config.image != expected_id:
                raise HostBoundaryError(
                    f"Docker image {self.config.image!r} does not match ControlStore provenance {expected_id!r}"
                )

        try:
            img_idx = list(args).index(self.config.image)
            docker_flags = list(args)[: img_idx + 1]
        except ValueError:
            docker_flags = list(args)

        joined = " ".join(str(a) for a in docker_flags)
        joined_lower = joined.lower()
        for bad in _FORBIDDEN_CONTAINER_TOKENS:
            if bad in joined_lower:
                raise HostBoundaryError(f"Docker manifest rejected forbidden token {bad!r}")

        if not self.config.allow_loopback and "--network=none" not in args:
            raise HostBoundaryError("Docker manifest requires --network=none")

        scratch_abs = os.path.abspath(self.workspace.root)
        volume_mount = "/ws"
        expected_rw = (
            f"{expected_volume}:{volume_mount}:rw"
            if expected_volume is not None
            else f"{scratch_abs}:{self.config.container_workdir}:rw"
        )
        if expected_volume is not None and any(ch in expected_volume for ch in ("/", "\\", ":", "..")):
            raise HostBoundaryError(f"Docker manifest rejected unsafe volume name {expected_volume!r}")

        idx = 0
        arg_list = docker_flags
        while idx < len(arg_list):
            if arg_list[idx] == "-v" and idx + 1 < len(arg_list):
                mount_spec = arg_list[idx + 1]
                if mount_spec == expected_rw:
                    idx += 2
                    continue
                if not mount_spec.endswith(":ro"):
                    raise HostBoundaryError(f"Docker manifest rejected non-RO extra mount: {mount_spec!r}")
                host_part = mount_spec.rsplit(":", 2)[0].lower()
                if any(tok in host_part for tok in ("docker.sock", "docker_engine", ".stackmindcli", ".ssh")):
                    raise HostBoundaryError(f"Docker manifest rejected sensitive host mount: {mount_spec!r}")
                idx += 2
                continue
            idx += 1

    def verify_container_inspect(
        self,
        container_name: str,
        *,
        expected_volume: str | None = None,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        """Inspect the actual Docker container object and fail closed if runtime security drifts."""
        proc = subprocess.run(
            ["docker", "inspect", container_name],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        if proc.returncode != 0:
            raise HostBoundaryError(f"docker inspect failed for {container_name!r}: {proc.stderr}")

        parsed = safe_parse_json_bounded(proc.stdout, max_bytes=2 * 1024 * 1024)
        if not isinstance(parsed, list) or not parsed or not isinstance(parsed[0], dict):
            raise HostBoundaryError(f"Unexpected docker inspect output for {container_name!r}")

        info = parsed[0]
        host_cfg = info.get("HostConfig") or {}
        if not host_cfg.get("ReadonlyRootfs"):
            raise HostBoundaryError("docker inspect failed check: ReadonlyRootfs is not enabled")
        if host_cfg.get("Privileged"):
            raise HostBoundaryError("docker inspect failed check: Privileged must be False")
        if not self.config.allow_loopback and host_cfg.get("NetworkMode") != "none":
            raise HostBoundaryError(f"docker inspect failed check: NetworkMode={host_cfg.get('NetworkMode')!r}")
        cap_drop = host_cfg.get("CapDrop") or []
        cap_add = host_cfg.get("CapAdd") or []
        if "ALL" not in cap_drop or cap_add:
            raise HostBoundaryError(f"docker inspect failed check: CapDrop={cap_drop!r}, CapAdd={cap_add!r}")
        sec_opt = host_cfg.get("SecurityOpt") or []
        if not any("no-new-privileges" in str(opt) for opt in sec_opt):
            raise HostBoundaryError(f"docker inspect failed check: missing no-new-privileges in {sec_opt!r}")

        expected_mem = max(32, int(self.config.memory_limit_bytes // (1024 * 1024))) * 1024 * 1024
        actual_mem = host_cfg.get("Memory")
        if actual_mem != expected_mem:
            raise HostBoundaryError(f"docker inspect failed check: Memory={actual_mem} != {expected_mem}")
        actual_pids = host_cfg.get("PidsLimit")
        if actual_pids != self.config.pids_limit:
            raise HostBoundaryError(f"docker inspect failed check: PidsLimit={actual_pids} != {self.config.pids_limit}")

        mounts = info.get("Mounts") or []
        expected_mount_set: set[tuple[str, str, str, bool]] = set()
        if expected_volume is not None:
            expected_mount_set.add(("volume", "/ws", expected_volume, True))
        else:
            expected_mount_set.add(("bind", self.config.container_workdir, os.path.abspath(self.workspace.root), True))
        for host_path, guest_path, mode in self.config.extra_mounts:
            if mode != "ro":
                raise HostBoundaryError(f"docker inspect configured with non-RO extra mount: {guest_path!r}")
            expected_mount_set.add(("bind", guest_path, os.path.abspath(host_path), False))

        actual_mount_entries: list[tuple[str, str, str, bool]] = []
        for m in mounts:
            dst = str(m.get("Destination") or "")
            mtype = str(m.get("Type") or "")
            rw = bool(m.get("RW"))
            src = str(m.get("Source") or "")
            src_lower = src.lower()
            if any(tok in src_lower for tok in ("docker.sock", "docker_engine", ".stackmindcli", ".ssh", "daemon.token")):
                raise HostBoundaryError(f"docker inspect rejected sensitive mount: {src!r}")
            ident = str(m.get("Name") or "") if mtype == "volume" else (os.path.abspath(src) if src else "")
            entry = (mtype, dst, ident, rw)
            if entry not in expected_mount_set:
                raise HostBoundaryError(f"docker inspect rejected unexpected or mismatched mount: {m!r}")
            actual_mount_entries.append(entry)

        if len(actual_mount_entries) != len(expected_mount_set) or set(actual_mount_entries) != expected_mount_set:
            raise HostBoundaryError(
                f"docker inspect mount set mismatch: actual={actual_mount_entries!r} expected={sorted(expected_mount_set)!r}"
            )

        if self.config.require_pinned_image:
            cfg_image = str((info.get("Config") or {}).get("Image") or "")
            if cfg_image != self.config.image or not _is_digest_pinned_image(cfg_image):
                raise HostBoundaryError(f"docker inspect image provenance mismatch: {cfg_image!r}")

        self.last_inspect_report = info
        return info

    def _base_container_flags(
        self,
        *,
        container_name: str,
        workspace_source: str,
        mount_dst: str,
        workdir: str,
        env_extra: Mapping[str, str] | None = None,
    ) -> list[str]:
        mem_mb = max(32, int(self.config.memory_limit_bytes // (1024 * 1024)))
        flags: list[str] = [
            "--init",
            "--name",
            container_name,
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt",
            "no-new-privileges:true",
            "--user",
            self.config.uid_gid,
            "--memory",
            f"{mem_mb}m",
            "--cpus",
            f"{self.config.cpu_limit}",
            "--pids-limit",
            f"{self.config.pids_limit}",
            "--tmpfs",
            self.config.tmpfs_spec,
            "-w",
            workdir,
            "-v",
            f"{workspace_source}:{mount_dst}:rw",
            "-e",
            "HOME=/tmp",
            "-e",
            "TMPDIR=/tmp",
            "-e",
            f"PYTHONPATH={workdir}",
            "-e",
            "PYTHONDONTWRITEBYTECODE=1",
        ]
        for host_path, guest_path, mode in self.config.extra_mounts:
            flags.extend(["-v", f"{os.path.abspath(host_path)}:{guest_path}:{mode}"])
        for key, val in (env_extra or {}).items():
            flags.extend(["-e", f"{key}={val}"])
        return flags

    def build_docker_run_args(
        self,
        command: Sequence[str],
        *,
        container_name: str,
        env_extra: Mapping[str, str] | None = None,
    ) -> list[str]:
        ProcessSandbox._validate(command)
        scratch_abs = os.path.abspath(self.workspace.root)
        args = [
            "docker",
            "run",
            "--rm",
            *self._base_container_flags(
                container_name=container_name,
                workspace_source=scratch_abs,
                mount_dst=self.config.container_workdir,
                workdir=self.config.container_workdir,
                env_extra=env_extra,
            ),
            self.config.image,
            *(str(c) for c in command),
        ]
        self.validate_mount_manifest(args)
        return args

    def build_docker_create_args(
        self,
        command: Sequence[str],
        *,
        container_name: str,
        volume_name: str,
        env_extra: Mapping[str, str] | None = None,
    ) -> list[str]:
        ProcessSandbox._validate(command)
        args = [
            "docker",
            "create",
            *self._base_container_flags(
                container_name=container_name,
                workspace_source=volume_name,
                mount_dst="/ws",
                workdir="/ws/workspace",
                env_extra=env_extra,
            ),
            self.config.image,
            *(str(c) for c in command),
        ]
        self.validate_mount_manifest(args, expected_volume=volume_name)
        return args

    def _apply_extracted_tar_to_workspace(self, extracted: Mapping[str, bytes]) -> None:
        """Sync verified extracted regular files back into workspace.root without TOCTOU."""
        root = Path(os.path.abspath(self.workspace.root))
        _reject_unsafe_stat(root, allow_dir=True)

        existing: set[str] = set()
        for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
            rel_dir = os.path.relpath(dirpath, root)
            prefix = "" if rel_dir == "." else rel_dir.replace("\\", "/") + "/"
            for fname in filenames:
                existing.add(f"{prefix}{fname}")

        for stale in sorted(existing - set(extracted.keys())):
            stale_norm = stale.replace("\\", "/").lstrip("/")
            if stale_norm == ".sync" or stale_norm.startswith(".sync/"):
                continue  # Never delete host-governed .sync control/verdict files via container export
            stale_path = root / stale
            if os.path.lexists(stale_path):
                _reject_unsafe_stat(stale_path, allow_dir=False)
                stale_path.unlink()

        for rel_path, content in sorted(extracted.items()):
            canon = canonicalize_workspace_rel_path(rel_path)
            if canon == ".sync" or canon.startswith(".sync/"):
                continue  # Never overwrite host-governed .sync files from container tar export
            parts = canon.split("/")
            cur = root
            for parent_part in parts[:-1]:
                cur = cur / parent_part
                if cur.exists() or os.path.lexists(cur):
                    _reject_unsafe_stat(cur, allow_dir=True)
                else:
                    cur.mkdir(exist_ok=True)
            dest_file = cur / parts[-1]
            if dest_file.exists() or os.path.lexists(dest_file):
                _reject_unsafe_stat(dest_file, allow_dir=False)
            dest_file.write_bytes(content)

    def _prepare_tar_container(
        self,
        command: Sequence[str],
        *,
        container_name: str,
        vol_name: str,
        timeout: float,
        env_extra: Mapping[str, str] | None,
        timings: dict[str, float],
    ) -> CommandResult | None:
        uid, gid = _parse_uid_gid(self.config.uid_gid)
        t0 = time.monotonic()
        tar_in = TarScratchTransport.pack_directory(
            self.workspace.root,
            max_bytes=self.config.max_tar_stream_bytes,
            max_entries=self.config.max_tar_entries,
            max_file_bytes=self.config.max_file_bytes,
            uid=uid,
            gid=gid,
            root_subdir="workspace",
        )
        timings["pack_ms"] = round((time.monotonic() - t0) * 1000.0, 2)
        create_argv = self.build_docker_create_args(
            command,
            container_name=container_name,
            volume_name=vol_name,
            env_extra=env_extra,
        )
        t0 = time.monotonic()
        try:
            c_proc = subprocess.run(
                create_argv,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=min(30.0, timeout),
            )
        except FileNotFoundError:
            return CommandResult(127, "", "docker executable not found on PATH")
        timings["create_ms"] = round((time.monotonic() - t0) * 1000.0, 2)
        if c_proc.returncode != 0:
            return CommandResult(c_proc.returncode, c_proc.stdout, c_proc.stderr)

        try:
            t0 = time.monotonic()
            self.verify_container_inspect(container_name, expected_volume=vol_name, timeout=min(10.0, timeout))
            timings["inspect_ms"] = round((time.monotonic() - t0) * 1000.0, 2)

            t0 = time.monotonic()
            cp_in = subprocess.run(
                ["docker", "cp", "-", f"{container_name}:/ws"],
                input=tar_in,
                capture_output=True,
                timeout=min(30.0, timeout),
            )
            timings["cp_in_ms"] = round((time.monotonic() - t0) * 1000.0, 2)
            if cp_in.returncode != 0:
                err_msg = cp_in.stderr.decode("utf-8", errors="replace") if isinstance(cp_in.stderr, bytes) else str(cp_in.stderr)
                raise HostBoundaryError(f"Failed importing scratch tar into container: {err_msg}")
        except Exception:
            self._cleanup_container_and_volume(container_name, vol_name)
            raise
        return None

    def _export_and_freeze_tar(
        self,
        *,
        container_name: str,
        timeout: float,
        apply_to_workspace: bool = True,
    ) -> VerifiedSnapshot:
        cp_out_proc = subprocess.Popen(
            ["docker", "cp", f"{container_name}:/ws/workspace/.", "-"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        extracted: dict[str, bytes]
        try:
            assert cp_out_proc.stdout is not None
            with tempfile.TemporaryDirectory(prefix="stackmind-tarexport-") as staging_dir:
                extracted = extract_tar_stream_safely(
                    cp_out_proc.stdout,
                    staging_dir,
                    max_stream_bytes=self.config.max_tar_stream_bytes,
                    max_unpacked_bytes=self.config.max_tar_stream_bytes,
                    max_file_bytes=self.config.max_file_bytes,
                    max_entries=self.config.max_tar_entries,
                )
                snap = freeze_verified_snapshot(
                    staging_dir,
                    max_file_bytes=self.config.max_file_bytes,
                    max_total_bytes=self.config.max_tar_stream_bytes,
                )
                self.last_verified_snapshot = snap
            rc = cp_out_proc.wait(timeout=min(30.0, timeout))
            if rc != 0:
                err_bytes = cp_out_proc.stderr.read() if cp_out_proc.stderr else b""
                raise HostBoundaryError(
                    f"Failed exporting scratch tar from container: {err_bytes.decode('utf-8', errors='replace')}"
                )
        except Exception:
            for pipe in (cp_out_proc.stdout, cp_out_proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass
            if cp_out_proc.poll() is None:
                cp_out_proc.kill()
                try:
                    cp_out_proc.wait(timeout=5)
                except Exception:
                    pass
            raise

        if apply_to_workspace:
            self._apply_extracted_tar_to_workspace(extracted)
        return snap

    def _run_tar_export(
        self,
        command: Sequence[str],
        *,
        container_name: str,
        timeout: float,
        env_extra: Mapping[str, str] | None,
    ) -> CommandResult:
        t_start = time.monotonic()
        timings: dict[str, float] = {}
        vol_name = f"{container_name}-ws"
        created = False
        try:
            prep_err = self._prepare_tar_container(
                command,
                container_name=container_name,
                vol_name=vol_name,
                timeout=timeout,
                env_extra=env_extra,
                timings=timings,
            )
            if prep_err is not None:
                created = prep_err.returncode != 0 and "create_ms" in timings
                return prep_err
            created = True

            t0 = time.monotonic()
            start_proc = subprocess.run(
                ["docker", "start", "-a", container_name],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
            timings["start_ms"] = round((time.monotonic() - t0) * 1000.0, 2)

            t0 = time.monotonic()
            self._export_and_freeze_tar(
                container_name=container_name,
                timeout=timeout,
                apply_to_workspace=True,
            )
            timings["cp_out_extract_ms"] = round((time.monotonic() - t0) * 1000.0, 2)
            return CommandResult(start_proc.returncode, start_proc.stdout, start_proc.stderr)
        finally:
            if created:
                t_clean = time.monotonic()
                self._cleanup_container_and_volume(container_name, vol_name)
                timings["cleanup_ms"] = round((time.monotonic() - t_clean) * 1000.0, 2)
            timings["total_ms"] = round((time.monotonic() - t_start) * 1000.0, 2)
            self.last_run_timings = timings

    @staticmethod
    def _cleanup_container_and_volume(container_name: str, vol_name: str | None = None) -> None:
        cmds: list[list[str]] = [["docker", "rm", "-f", "-v", container_name]]
        if vol_name:
            cmds.append(["docker", "volume", "rm", "-f", vol_name])
        for cleanup_cmd in cmds:
            for attempt in range(4):
                try:
                    proc = subprocess.run(cleanup_cmd, capture_output=True, text=True, timeout=10)
                    if proc.returncode == 0 or "No such" in (proc.stderr or ""):
                        break
                except Exception:
                    pass
                if attempt < 3:
                    time.sleep(0.25 * (attempt + 1))

    def probe_boot_canary(self, *, timeout: float = 20.0) -> dict[str, Any]:
        """Run a lightweight startup canary verifying host guards and container confinement."""
        host_guards_ok = False
        with tempfile.TemporaryDirectory(prefix="stackmind-boot-canary-") as probe_dir:
            probe_path = Path(probe_dir)
            (probe_path / "ok.txt").write_text("canary", encoding="utf-8")
            snap = freeze_verified_snapshot(probe_path)
            host_guards_ok = snap.files.get("ok.txt") == b"canary"

        try:
            info_proc = subprocess.run(
                ["docker", "info"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
            )
            docker_available = info_proc.returncode == 0
        except Exception:
            docker_available = False

        if not docker_available:
            return {
                "mode": self.config.scratch_mode,
                "host_guards_ok": host_guards_ok,
                "docker_available": False,
                "container_confined": False,
                "reason": "docker daemon unavailable",
            }

        res = self.run(
            [
                "python",
                "-c",
                (
                    "import socket; s=socket.socket(); s.settimeout(0.5)\n"
                    "try:\n s.connect(('127.0.0.1', 8765)); print('LOOPBACK_OPEN')\n"
                    "except Exception:\n print('LOOPBACK_BLOCKED')"
                ),
            ],
            timeout=timeout,
        )
        confined = res.returncode == 0 and "LOOPBACK_BLOCKED" in res.stdout
        return {
            "mode": self.config.scratch_mode,
            "host_guards_ok": host_guards_ok,
            "docker_available": True,
            "container_confined": confined,
            "reason": "ok" if confined else (res.stderr or res.stdout),
        }

    def run(
        self,
        command: Sequence[str],
        timeout: float = 30,
        *,
        env_extra: Mapping[str, str] | None = None,
    ) -> CommandResult:
        container_name = f"stackmind-sbx-{uuid.uuid4().hex[:12]}"
        if self.config.scratch_mode == "tar_export":
            return self._run_tar_export(
                command,
                container_name=container_name,
                timeout=timeout,
                env_extra=env_extra,
            )
        argv = self.build_docker_run_args(command, container_name=container_name, env_extra=env_extra)
        try:
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
            return CommandResult(proc.returncode, proc.stdout, proc.stderr)
        except FileNotFoundError:
            return CommandResult(127, "", "docker executable not found on PATH")
        except subprocess.TimeoutExpired:
            try:
                subprocess.run(
                    ["docker", "rm", "-f", container_name],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
            except Exception:
                pass
            raise


    def open_turn_session(
        self,
        *,
        max_idle_seconds: int = 600,
        setup_timeout: float = 30.0,
        env_extra: Mapping[str, str] | None = None,
    ) -> "ContainerTurnSession":
        """Open a single confined container session reused across multiple commands in one turn."""
        if self.config.scratch_mode != "tar_export":
            raise HostBoundaryError("ContainerTurnSession requires scratch_mode='tar_export'")
        return ContainerTurnSession(
            self,
            max_idle_seconds=max_idle_seconds,
            setup_timeout=setup_timeout,
            env_extra=env_extra,
        )


class ContainerTurnSession:
    """Reusable per-turn confined Docker container that freezes one verified snapshot at turn end."""

    def __init__(
        self,
        sandbox: DockerSandbox,
        *,
        max_idle_seconds: int = 600,
        setup_timeout: float = 30.0,
        env_extra: Mapping[str, str] | None = None,
    ) -> None:
        self.sandbox = sandbox
        self.max_idle_seconds = max(1, int(max_idle_seconds))
        self.setup_timeout = float(setup_timeout)
        self.env_extra = dict(env_extra or {})
        self.container_name = f"stackmind-turn-{uuid.uuid4().hex[:12]}"
        self.volume_name = f"{self.container_name}-ws"
        self.started = False
        self.closed = False
        self.final_snapshot: VerifiedSnapshot | None = None
        self.timings: dict[str, float] = {}

    def start(self) -> "ContainerTurnSession":
        if self.started or self.closed:
            raise HostBoundaryError("ContainerTurnSession cannot be restarted")
        prep_err = self.sandbox._prepare_tar_container(
            ["sleep", str(self.max_idle_seconds)],
            container_name=self.container_name,
            vol_name=self.volume_name,
            timeout=self.setup_timeout,
            env_extra=self.env_extra or None,
            timings=self.timings,
        )
        if prep_err is not None:
            if "create_ms" in self.timings:
                self.sandbox._cleanup_container_and_volume(self.container_name, self.volume_name)
            raise HostBoundaryError(f"Failed creating turn container: {prep_err.stderr or prep_err.stdout}")
        try:
            s_proc = subprocess.run(
                ["docker", "start", self.container_name],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=min(30.0, self.setup_timeout),
            )
            if s_proc.returncode != 0:
                raise HostBoundaryError(f"Failed starting turn container: {s_proc.stderr or s_proc.stdout}")
            self.started = True
        except Exception:
            self.sandbox._cleanup_container_and_volume(self.container_name, self.volume_name)
            self.closed = True
            raise
        return self

    def exec_command(
        self,
        command: Sequence[str],
        *,
        timeout: float = 60.0,
        env_extra: Mapping[str, str] | None = None,
    ) -> CommandResult:
        if not self.started or self.closed:
            raise HostBoundaryError("ContainerTurnSession is not active")
        ProcessSandbox._validate(command)
        argv = [
            "docker",
            "exec",
            "-u",
            self.sandbox.config.uid_gid,
            "-w",
            "/ws/workspace",
        ]
        for key, val in (env_extra or {}).items():
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(key)):
                raise HostBoundaryError(f"Invalid env var name for docker exec: {key!r}")
            sval = str(val)
            if "\x00" in sval or "\n" in sval or "\r" in sval:
                raise HostBoundaryError(f"Unsafe control character in env var {key!r}")
            argv.extend(["-e", f"{key}={sval}"])
        argv.append(self.container_name)
        argv.extend(str(c) for c in command)
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return CommandResult(proc.returncode, proc.stdout, proc.stderr)

    def snapshot(self, *, timeout: float = 30.0) -> VerifiedSnapshot:
        """Export and freeze a read-only hash of the current container workspace without closing."""
        if not self.started or self.closed:
            raise HostBoundaryError("ContainerTurnSession is not active")
        return self.sandbox._export_and_freeze_tar(
            container_name=self.container_name,
            timeout=timeout,
            apply_to_workspace=False,
        )

    def finish(self, *, apply_to_workspace: bool = True, timeout: float = 30.0) -> VerifiedSnapshot:
        """Stop the turn container, stream tar_export through link-rejecting extractor, freeze final hash, and clean up."""
        if self.closed and self.final_snapshot is not None:
            return self.final_snapshot
        if not self.started:
            raise HostBoundaryError("ContainerTurnSession was never started")
        try:
            subprocess.run(
                ["docker", "stop", "-t", "1", self.container_name],
                capture_output=True,
                text=True,
                timeout=min(15.0, timeout),
            )
            snap = self.sandbox._export_and_freeze_tar(
                container_name=self.container_name,
                timeout=timeout,
                apply_to_workspace=apply_to_workspace,
            )
            self.final_snapshot = snap
            return snap
        finally:
            self.closed = True
            self.sandbox._cleanup_container_and_volume(self.container_name, self.volume_name)

    def __enter__(self) -> "ContainerTurnSession":
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self.closed:
            return
        try:
            if self.started and exc_type is None:
                self.finish(apply_to_workspace=True)
        finally:
            if not self.closed:
                self.closed = True
                self.sandbox._cleanup_container_and_volume(self.container_name, self.volume_name)


SANDBOX_BACKEND_ENV = "STACKMIND_SANDBOX_BACKEND"


def is_docker_sandbox_enabled() -> bool:
    """Return True when STACKMIND_SANDBOX_BACKEND requests Docker container confinement."""
    return os.environ.get(SANDBOX_BACKEND_ENV, "process").strip().lower() == "docker"


def create_execution_sandbox(
    workspace: ScratchWorkspace,
    *,
    docker_config: DockerSandboxConfig | None = None,
    process_kwargs: Mapping[str, Any] | None = None,
) -> ProcessSandbox | DockerSandbox:
    """Instantiate the configured execution sandbox and enforce Control Store v2 confinement."""
    from .control_store import ensure_safe_flag_combination

    ensure_safe_flag_combination()
    if is_docker_sandbox_enabled():
        return DockerSandbox(workspace, config=docker_config)
    return ProcessSandbox(workspace, **dict(process_kwargs or {}))

