"""Chat-first message and transcript renderers for the StackMind TUI (Phases 2, 4 & 5 per §13–§17, §32, §33)."""

from __future__ import annotations

import datetime
import hashlib
import io
import json
import os
import re
import sys
import textwrap
from typing import TYPE_CHECKING, Any

from rich.console import Console, Group, RenderableType
from rich.markdown import Markdown
from rich.padding import Padding
from rich.table import Table
from rich.text import Text

if TYPE_CHECKING:
    from cli.tui.state import ChatMessage


# ─── Transcript Render Cache ─────────────────────────────────────────────────

# Cache for rendered transcript strings keyed by (transcript_hash, width, options)
# Uses string output rather than Rich renderables to avoid console/mutable-state issues
_TRANSCRIPT_CACHE: dict[str, str] = {}
_TRANSCRIPT_CACHE_MAX_SIZE = 500  # Prevent unbounded growth in long sessions
_TRANSCRIPT_CACHE_VERSION = "v1"  # Schema version for cache invalidation on rendering changes


def _compute_transcript_hash(messages: list[ChatMessage]) -> str:
    """Compute a deterministic hash for the complete ordered transcript.

    Includes ALL messages to detect:
    - Earlier-message content changes
    - Last-message content changes
    - Message additions, removals, or reordering
    - Role or metadata changes
    - Full content (no truncation)
    """
    key_parts = [
        _TRANSCRIPT_CACHE_VERSION,
        str(len(messages)),  # Detect additions/removals
    ]
    for msg in messages:
        # Cache per-message hash on the object to avoid re-hashing static historical messages
        msg_hash = getattr(msg, "_cached_hash", None)
        if msg_hash is None:
            msg_content = getattr(msg, "content", "")
            msg_role = getattr(msg, "role", "")
            msg_actions = str(getattr(msg, "actions", None))
            msg_actions_expanded = str(getattr(getattr(msg, "actions", None), "expanded", False))
            msg_thinking = getattr(msg, "thinking", None) or ""
            msg_thinking_expanded = str(getattr(msg, "thinking_expanded", False))
            msg_model = getattr(msg, "model", None) or ""

            msg_hash = hashlib.md5(
                "{}|{}|{}|{}|{}|{}|{}".format(
                    msg_role, msg_content, msg_actions, msg_actions_expanded, msg_thinking, msg_thinking_expanded, msg_model
                ).encode("utf-8")
            ).hexdigest()
            try:
                msg._cached_hash = msg_hash
            except Exception:
                pass
        key_parts.append(msg_hash)

    return hashlib.md5("|".join(key_parts).encode("utf-8")).hexdigest()


def _compute_cache_key(transcript_hash: str, width: int,
                       inline_diffs: bool = True, show_timestamps: bool = False,
                       accent: bool = True) -> str:
    """Compute cache key including all rendering-relevant parameters."""
    return "{}|{}|{}|{}|{}".format(
        transcript_hash, width, inline_diffs, show_timestamps, accent
    )


def clear_transcript_cache() -> None:
    """Clear all cached rendered transcripts and visual lines."""
    _TRANSCRIPT_CACHE.clear()


def _clear_cache_if_needed() -> None:
    """Evict oldest entries if cache exceeds max size (FIFO eviction)."""
    if len(_TRANSCRIPT_CACHE) > _TRANSCRIPT_CACHE_MAX_SIZE:
        # Clear entire cache when over limit (simplest FIFO approximation)
        _TRANSCRIPT_CACHE.clear()


def _get_cached_render(cache_key: str) -> str | None:
    """Get cached render if exists."""
    return _TRANSCRIPT_CACHE.get(cache_key)


def _set_cached_render(cache_key: str, rendered: str) -> None:
    """Store render in cache, evicting if necessary."""
    _clear_cache_if_needed()
    _TRANSCRIPT_CACHE[cache_key] = rendered


# ─── Message Rendering Helpers ──────────────────────────────────────────────


def _find_matching_brace(text: str, start: int) -> int:
    depth = 0
    in_string = False
    escape = False
    for i in range(start, len(text)):
        ch = text[i]
        if escape:
            escape = False
            continue
        if ch == "\\":
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if not in_string:
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return i
    return -1


def _safe_json_parse(s: str) -> dict[str, Any] | None:
    if not s or not isinstance(s, str):
        return None
    s_clean = s.strip()
    if "\\n" in s_clean and "\n" not in s_clean:
        s_clean = s_clean.replace("\\n", "\n").replace("\\t", "\t")
    if not (s_clean.startswith("{") and s_clean.endswith("}")):
        return None
    try:
        import json
        obj = json.loads(s_clean, strict=False)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    # Healing pass for invalid JSON escapes (regexes like \s, \d, \w, \.)
    try:
        import json
        healed = re.sub(r'\\(?![/\\bfnrtu"\'\n\r\t]|u[0-9a-fA-F]{4})', r'\\\\', s_clean)
        obj = json.loads(healed, strict=False)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    # Healing pass for single-quoted dict strings
    try:
        import ast
        obj = ast.literal_eval(s_clean)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    try:
        import json
        obj, _ = json.JSONDecoder(strict=False).raw_decode(s_clean)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    return None


def format_contract_payload(content: str) -> str:
    """Detect and format raw task contract completion JSON into clean assistant text.

    If content is pure contract JSON (e.g. {"status": "completed", "modified_files": ["PLAN.md"]}),
    converts it into a human-readable summary. If conversational commentary exists before the
    contract JSON, the trailing technical JSON block is cleanly stripped.
    """
    if not content or not isinstance(content, str):
        return content

    text = content.strip()

    # Strip any stray Working... or Attempt/Retry status remnants that bled into text
    if ("Working..." in text or "Infusing..." in text or "Attempt ." in text) and ("tokens)" in text or "Retry)" in text):
        clean_lines = []
        for line in text.split("\n"):
            stripped_line = line.strip()
            if (
                stripped_line.startswith(("Working...", "Infusing...", "Generating response...", "- Working...", "─ Working..."))
                and ("tokens)" in stripped_line or "Attempt" in stripped_line)
            ):
                continue
            if re.search(r"\((\d+/\d+)\s+Attempt(?:\s*\.\s*(\d+/\d+)\s+Retry)?\)", stripped_line) and ("Working..." in stripped_line or "tokens)" in stripped_line):
                continue
            clean_lines.append(line)
        text = "\n".join(clean_lines).strip()

    # Strip internal HarnessDecision blocks and accompanying JSON from chat view
    if "HarnessDecision" in text:
        hd_idx = text.find("HarnessDecision")
        sep_m = re.search(r"[-=~_]{3,}\s*$", text[:hd_idx])
        start_cut = sep_m.start() if sep_m else hd_idx

        brace_start = text.find("{", hd_idx)
        if brace_start != -1:
            brace_end = _find_matching_brace(text, brace_start)
            if brace_end != -1:
                end_cut = brace_end + 1
                while end_cut < len(text) and text[end_cut] in " \t\r\n":
                    end_cut += 1
                if text[end_cut:].startswith("```"):
                    end_cut = len(text)

                before_hd = text[:start_cut].strip()
                after_hd = text[end_cut:].strip()
                if before_hd:
                    text = before_hd if not after_hd else f"{before_hd}\n\n{after_hd}"
                else:
                    json_str = text[brace_start:brace_end+1]
                    try:
                        import json
                        p = _safe_json_parse(json_str)
                        report = p.get("report") or p.get("summary") or p.get("resolution")
                        text = str(report).strip() if report else (after_hd or "Architectural decision recorded.")
                    except Exception:
                        text = after_hd or "Architectural decision recorded."

    # Check for markdown code fences wrapping JSON
    unfenced = text
    if unfenced.startswith("```"):
        _, _, rest = unfenced.partition("\n")
        if "```" in rest:
            body, _, _ = rest.rpartition("```")
            unfenced = body.strip()
        else:
            unfenced = rest.strip()



    def _is_contract_dict(d: Any) -> bool:
        if not isinstance(d, dict):
            return False
        return (
            "status" in d
            or "verdict" in d
            or "modified_files" in d
            or "blockers" in d
            or "decision" in d
            or "review_notes" in d
            or "report_markdown" in d
            or "summary" in d
            or "response" in d
            or "reason" in d
            or "message" in d
        )

    def _format_dict(d: dict[str, Any]) -> str:
        verdict = d.get("verdict")
        review_notes = d.get("review_notes")
        if review_notes and isinstance(review_notes, str) and review_notes.strip():
            clean_rn = review_notes.strip()
            if verdict:
                return f"### QA Verdict: {verdict}\n\n{clean_rn}"
            return clean_rn

        summary = d.get("summary")
        if summary and isinstance(summary, str) and summary.strip() and summary.strip() != "Completed task via tools":
            stripped = summary.strip()
            if stripped.startswith("```") or (stripped.startswith("{") and stripped.endswith("}")):
                return format_contract_payload(stripped)
            return stripped

        report_md = d.get("report_markdown")
        if report_md and isinstance(report_md, str) and report_md.strip() and report_md.strip() != "Completed task via tools":
            stripped = report_md.strip()
            if stripped.startswith("```") or (stripped.startswith("{") and stripped.endswith("}")):
                return format_contract_payload(stripped)
            return stripped

        response = d.get("response")
        if response and isinstance(response, str) and response.strip():
            return response.strip()

        st = str(d.get("status", "")).lower()
        mods = d.get("modified_files") or []
        blockers = d.get("blockers") or []
        if st in {"completed", "success", "done"}:
            if mods:
                user_mods = [f for f in mods if not str(f).startswith((".sync", ".sync/"))]
                if user_mods:
                    files_str = ", ".join(f"`{f}`" for f in user_mods)
                    if any(any(k in str(f) for k in ("PLAN.md", "ARCHITECTURE.md", "DESIGN.md", "playbook")) for f in user_mods):
                        return f"Created project playbook in {files_str}. Use `:plan` to review or `:approve` to proceed."
                    return f"Completed turn. Modified files: {files_str}."
                elif any(any(k in str(f) for k in ("PLAN.md", "ARCHITECTURE.md", "DESIGN.md", "playbook")) for f in mods):
                    return "Created project playbook in `.sync/playbook/` (`ARCHITECTURE.md`, `DESIGN.md`, `PLAN.md`). Use `:plan` to review or `:approve` to proceed."
                return "Completed turn via tools."
            if verdict:
                return f"### QA Verdict: {verdict}"
            return "Completed turn via tools."
        if st in {"blocked", "failed", "cancelled"}:
            if blockers:
                b_str = "; ".join(str(b) for b in blockers)
                return f"Turn {st}: {b_str}"
            reason = d.get("reason") or d.get("error") or "No details provided"
            return f"Turn {st}: {reason}"
        if verdict:
            return f"### QA Verdict: {verdict}"
        if "reason" in d or "error" in d:
            reason = d.get("reason") or d.get("error")
            return str(reason)
        return ""

    parsed = _safe_json_parse(unfenced)
    if parsed and _is_contract_dict(parsed):
        return _format_dict(parsed)

    # Check if text ends with a JSON block after conversational text
    match = re.search(r"\n*```(?:json)?\s*(\{[\s\S]*?\})\s*```\s*$", text)
    if not match:
        match = re.search(r"\n*(\{[\s\S]*?\})\s*$", text)
    if match:
        json_candidate = match.group(1).strip()
        parsed = _safe_json_parse(json_candidate)
        if parsed and _is_contract_dict(parsed):
            leading_text = text[:match.start()].strip()
            if leading_text:
                return leading_text
            return _format_dict(parsed)

    # Fallback: regex search for summary or key fields (handles single/double quotes, unclosed stream quotes)
    for key in ("summary", "report_markdown", "response", "review_notes"):
        m = re.search(rf'["\']{key}["\']\s*:\s*["\']((?:[^"\'\\]|\\.)*)["\']?', unfenced, re.DOTALL)
        if m:
            val = m.group(1)
            val = (
                val.replace('\\n', '\n')
                .replace('\\t', '\t')
                .replace('\\"', '"')
                .replace("\\'", "'")
                .replace('\\\\', '\\')
            )
            if val.strip() and val.strip() != "Completed task via tools":
                return val.strip()

    # Never dump raw JSON payloads or code fences
    if unfenced.startswith("{") or unfenced.startswith("```"):
        mods_m = re.search(r'["\']modified_files["\']\s*:\s*\[(.*?)\]', unfenced, re.DOTALL)
        if mods_m:
            files_raw = re.findall(r'["\']([^"\']+)["\']', mods_m.group(1))
            user_files = [f for f in files_raw if not f.startswith((".sync", ".sync/"))]
            if user_files:
                files_str = ", ".join(f"`{f}`" for f in user_files)
                if any(any(k in str(f) for k in ("PLAN.md", "ARCHITECTURE.md", "DESIGN.md", "playbook")) for f in user_files):
                    return f"Created project playbook in {files_str}. Use `:plan` to review or `:approve` to proceed."
                return f"Completed turn. Modified files: {files_str}."
            elif any(any(k in str(f) for k in ("PLAN.md", "ARCHITECTURE.md", "DESIGN.md", "playbook")) for f in files_raw):
                return "Created project playbook in `.sync/playbook/` (`ARCHITECTURE.md`, `DESIGN.md`, `PLAN.md`). Use `:plan` to review or `:approve` to proceed."
        if unfenced.endswith("}"):
            return "Completed turn."
        # While JSON is streaming before summary key arrives, don't dump raw syntax
        return ""

    return text


def strip_internal_reasoning(content: str) -> str:
    """Remove provider-delimited private reasoning without altering final Markdown."""
    clean = re.sub(r"<think\b[^>]*>.*?</think\s*>", "", content, flags=re.IGNORECASE | re.DOTALL)
    clean = re.sub(r"<think\b[^>]*>.*$", "", clean, flags=re.IGNORECASE | re.DOTALL).strip()
    return format_contract_payload(clean)


def extract_internal_reasoning(content: str) -> str | None:
    """Extract provider-delimited private reasoning text without <think> tags."""
    if not content or not isinstance(content, str):
        return None
    matches = re.findall(r"<think\b[^>]*>(.*?)(?:</think\s*>|$)", content, flags=re.IGNORECASE | re.DOTALL)
    if not matches:
        return None
    joined = "\n\n".join(m.strip() for m in matches if m.strip())
    return joined.strip() or None


def should_render_ansi(
    *,
    force_color: bool | None = None,
    no_color: bool | None = None,
) -> bool:
    """Determine whether TUI string rendering should preserve ANSI escape styling."""
    if force_color is True:
        return True
    if force_color is False or no_color is True:
        return False
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("STACKMIND_NO_COLOR") in {"1", "true", "yes"}:
        return False
    if os.environ.get("FORCE_COLOR") in {"1", "true", "yes"}:
        return True
    # Non-TTY environments (redirected / piped stdout) should not force ANSI
    if hasattr(sys.stdout, "isatty") and not sys.stdout.isatty():
        return False
    return True


def _make_capture_console(
    width: int,
    *,
    force_color: bool | None = None,
    no_color: bool | None = None,
) -> tuple[Console, bool]:
    buf = io.StringIO()
    use_ansi = should_render_ansi(force_color=force_color, no_color=no_color)
    if use_ansi:
        capture_env = dict(os.environ)
        if capture_env.get("TERM", "").strip().lower() in ("", "dumb"):
            capture_env["TERM"] = "xterm-256color"
        console = Console(
            file=buf,
            record=True,
            width=width,
            force_terminal=True,
            color_system="truecolor",
            _environ=capture_env,
        )
    else:
        console = Console(
            file=buf,
            record=True,
            width=width,
            force_terminal=False,
            color_system=None,
        )
    return console, use_ansi


def render_user_message(
    content: str,
    timestamp: str | None = None,
    *,
    accent: bool = True,
    show_timestamp: bool | None = None,
    avail_width: int = 80,
) -> RenderableType:
    """Render a user message per §14 (visually quiet, 'You' header, unboxed, compact)."""
    if accent:
        hdr = Text("│ ", style="bold #38bdf8").append("You", style="bold #38bdf8")
    else:
        hdr = Text("You", style="bold #38bdf8")

    # Per §17: Suppress timestamps from normal chat rows unless explicitly enabled
    show_ts = show_timestamp if show_timestamp is not None else (timestamp is not None and show_timestamp is not False)
    if show_timestamp is False:
        show_ts = False

    if show_ts and timestamp:
        grid = Table.grid(expand=True)
        grid.add_column(justify="left")
        grid.add_column(justify="right")
        grid.add_row(hdr, Text(timestamp, style="dim #64748b"))
        top_elem: RenderableType = grid
    else:
        top_elem = hdr

    lines: list[RenderableType] = [Text(""), top_elem]
    max_wrap_w = max(20, avail_width - 4)
    for raw_line in content.splitlines():
        if not raw_line:
            if accent:
                lines.append(Text("│ ", style="bold #38bdf8"))
            else:
                lines.append(Text(""))
            continue
        t_raw = Text(raw_line)
        if t_raw.cell_len <= max_wrap_w:
            chunks = [raw_line]
        else:
            c, _ = _make_capture_console(width=max_wrap_w)
            parts = t_raw.wrap(c, max_wrap_w)
            chunks = [p.plain for p in parts] if parts else [raw_line]
        for chunk in chunks:
            if accent:
                msg_line = Text("│ ", style="bold #38bdf8")
                msg_line.append(chunk, style="white on grey19")
            else:
                msg_line = Text(chunk, style="white")
            lines.append(msg_line)
    return Group(*lines)


def render_user_message_str(
    content: str,
    width: int = 80,
    timestamp: str | None = None,
    *,
    accent: bool = True,
    show_timestamp: bool | None = None,
    force_color: bool | None = None,
    no_color: bool | None = None,
) -> str:
    """Render a user message as plain formatted string using in-memory capture."""
    console, use_ansi = _make_capture_console(
        width=width,
        force_color=force_color,
        no_color=no_color,
    )
    console.print(
        render_user_message(
            content,
            timestamp=timestamp,
            accent=accent,
            show_timestamp=show_timestamp,
            avail_width=width,
        )
    )
    return console.export_text(styles=use_ansi).rstrip()


def normalize_action_call(act: Any) -> tuple[str, str]:
    """Extract canonical (tool_name, argument) pair from an action object or dictionary."""
    t_name = str(getattr(act, "tool_name", "") or "").lower()
    target = str(getattr(act, "target", "") or "").strip()
    desc = str(getattr(act, "description", "") or "").strip()

    if target.startswith("(") and target.endswith(")"):
        target = target[1:-1].strip()

    # Agent role resolution
    if "harness" in t_name or desc.startswith("Agent"):
        name = "Agent"
        if not target and "(" in desc and desc.endswith(")"):
            target = desc[desc.index("(") + 1 : -1].strip()
        elif not target and desc.startswith("Agent "):
            target = desc[6:].strip()
        if not target and getattr(act, "role", None):
            target = str(act.role).strip()
        if not target or target.lower() in ("none", "null"):
            target = getattr(act, "agent_id", None) or getattr(act, "agent", None) or "Worker"
        cased = "QA" if str(target).lower() == "qa" else (str(target).title() if str(target).islower() else str(target))
        return name, cased

    if t_name in {"read_file", "read", "view_file", "cat"} or desc.startswith("Read"):
        name = "Read"
        if not target and "(" in desc and desc.endswith(")"):
            target = desc[desc.index("(") + 1 : -1].strip()
        elif not target and desc.startswith("Read "):
            target = desc[5:].strip()
        return name, target

    if t_name in {"write_file", "write", "create_file", "create"} or desc.startswith("Write"):
        name = "Write"
        if not target and "(" in desc and desc.endswith(")"):
            target = desc[desc.index("(") + 1 : -1].strip()
        elif not target and desc.startswith("Write "):
            target = desc[6:].strip()
        return name, target

    if t_name in {"edit_file", "edit", "patch", "apply_patch"} or desc.startswith("Edit"):
        name = "Edit"
        if not target and "(" in desc and desc.endswith(")"):
            target = desc[desc.index("(") + 1 : -1].strip()
        elif not target and desc.startswith("Edit "):
            target = desc[5:].strip()
        return name, target

    if t_name in {"exec_command", "run_command", "bash", "sh", "command", "execute"} or desc.startswith("Execute") or desc.startswith("Bash"):
        name = "Bash"
        if not target and "(" in desc and desc.endswith(")"):
            target = desc[desc.index("(") + 1 : -1].strip()
        elif not target and (desc.startswith("Execute ") or desc.startswith("Bash ")):
            target = desc.split(" ", 1)[1].strip()
        return name, target

    if t_name in {"list_dir", "list_directory", "ls"} or desc.startswith("List"):
        name = "List"
        if not target and "(" in desc and desc.endswith(")"):
            target = desc[desc.index("(") + 1 : -1].strip()
        elif not target and desc.startswith("List "):
            target = desc[5:].strip()
        return name, target

    if "graph" in t_name or desc.startswith("Graph"):
        name = "Graph"
        if not target and "(" in desc and desc.endswith(")"):
            target = desc[desc.index("(") + 1 : -1].strip()
        elif not target and desc.startswith("Graph "):
            target = desc[6:].strip()
        return name, target

    if t_name in {"run_tests", "test", "pytest"} or desc.startswith("Test") or desc.startswith("Run tests"):
        name = "Test"
        if not target and "(" in desc and desc.endswith(")"):
            target = desc[desc.index("(") + 1 : -1].strip()
        elif not target and desc.startswith("Run tests "):
            target = desc[10:].strip()
        elif not target and desc.startswith("Test "):
            target = desc[5:].strip()
        return name, target

    if desc.startswith("Verify"):
        name = "Verify"
        if not target and "(" in desc and desc.endswith(")"):
            target = desc[desc.index("(") + 1 : -1].strip()
        elif not target and desc.startswith("Verify "):
            target = desc[7:].strip()
        return name, target

    if desc.startswith("Deploy"):
        name = "Deploy"
        if not target and "(" in desc and desc.endswith(")"):
            target = desc[desc.index("(") + 1 : -1].strip()
        elif not target and desc.startswith("Deploy "):
            target = desc[7:].strip()
        return name, target

    # Fallback parsing for desc like "ToolName (arg)"
    if "(" in desc and desc.endswith(")"):
        p1, _, p2 = desc.partition("(")
        return p1.strip(), p2[:-1].strip()

    clean_t = (
        t_name.replace("tool_call.", "")
        .replace("tool.", "")
        .replace("event.", "")
        .replace("_", " ")
        .strip()
        .title()
    )
    return clean_t or desc or "Tool", target


def is_internal_sync_action(act: Any = None, arg: str = "") -> bool:
    """Return True if the action or argument represents internal StackMind synchronization plumbing."""
    candidates = (
        [arg, getattr(act, "target", None), getattr(act, "description", None), getattr(act, "tool_name", None), getattr(act, "action_id", None)]
        if act is not None
        else [arg]
    )
    for c in candidates:
        if c:
            s = str(c).replace("\\", "/")
            if "/.sync" in s or s.startswith(".sync/") or s == ".sync" or "(.sync" in s:
                return True
    return False


def compute_diff_stats(diff_text: str) -> tuple[int, int]:
    """Count added and removed lines from unified diff text."""
    if not diff_text:
        return 0, 0
    added = 0
    removed = 0
    for l in diff_text.splitlines():
        if l.startswith("+++") or l.startswith("---") or l.startswith("@@"):
            continue
        if l.startswith("+"):
            added += 1
        elif l.startswith("-"):
            removed += 1
    return added, removed


def parse_tool_output_info(act: Any, t_name: str) -> dict[str, Any]:
    """Inspect tool output and metadata to determine success/failure and concise summary."""
    output = getattr(act, "output", None)
    error = getattr(act, "error", None)
    st = str(getattr(act, "status", "")).upper()

    parsed_json: dict[str, Any] | None = None
    if isinstance(output, dict):
        parsed_json = output
    elif isinstance(output, str):
        s = output.strip()
        if (s.startswith("{") and s.endswith("}")) or (s.startswith("[") and s.endswith("]")):
            try:
                p = json.loads(s)
                if isinstance(p, dict):
                    parsed_json = p
            except Exception:
                pass

    is_failed = st in {"FAILED", "FAILURE", "ERROR", "BLOCKED"}
    summary: str | None = None
    dot_color = None

    t_lower = t_name.lower()
    is_test_tool = any(k in t_lower for k in ("test", "pytest", "verify"))
    is_sec_tool = any(k in t_lower for k in ("security", "scan", "audit", "linter", "typecheck"))

    if parsed_json:
        if parsed_json.get("success") is False or (parsed_json.get("exit_code", 0) not in (0, None)):
            is_failed = True
        elif parsed_json.get("passed") is False:
            is_failed = True

        if is_test_tool:
            failed = parsed_json.get("failed")
            passed = parsed_json.get("passed")
            errors = parsed_json.get("errors")
            if failed is not None or passed is not None:
                parts = []
                if failed:
                    parts.append(f"{failed} failed")
                if errors:
                    parts.append(f"{errors} errors")
                if passed:
                    parts.append(f"{passed} passed")
                if parts:
                    summary = " — " + ", ".join(parts)
            elif is_failed:
                ec = parsed_json.get("exit_code")
                summary = f" — failed (exit code {ec})" if ec is not None else " — tests failed"
            elif not is_failed and passed:
                summary = f" — {passed} passed"
        elif is_sec_tool:
            findings = parsed_json.get("findings") or parsed_json.get("issues") or []
            if isinstance(findings, list) and findings:
                is_failed = True
                crit = sum(1 for f in findings if isinstance(f, dict) and str(f.get("severity", "")).upper() in {"CRITICAL", "HIGH"})
                first_code = findings[0].get("id") or findings[0].get("code") or findings[0].get("rule") if isinstance(findings[0], dict) else None
                code_str = f" ({first_code})" if first_code else ""
                if crit > 0:
                    summary = f" — {len(findings)} critical finding{'s' if len(findings) > 1 else ''}{code_str}"
                    dot_color = "red"
                else:
                    summary = f" — {len(findings)} finding{'s' if len(findings) > 1 else ''}{code_str}"
                    dot_color = "yellow"
            elif is_failed:
                summary = " — scan failed"
    elif isinstance(output, str) and output.strip():
        m = re.search(r"(\d+)\s+failed(?:,\s*(\d+)\s+passed)?", output)
        if m:
            is_failed = True
            f_cnt = m.group(1)
            p_cnt = m.group(2)
            summary = f" — {f_cnt} failed, {p_cnt} passed" if p_cnt else f" — {f_cnt} failed"
        elif "FAILURES" in output or "=== ERRORS ===" in output:
            is_failed = True
            summary = " — tests failed"

    if is_failed and not dot_color:
        dot_color = "red"

    return {
        "is_failed": is_failed,
        "summary": summary,
        "dot_color": dot_color,
        "parsed_json": parsed_json,
    }


def extract_clean_tool_text(act: Any, parsed_json: dict[str, Any] | None = None) -> str:
    """Extract human-readable text from tool output, error, or parsed JSON."""
    raw_output = getattr(act, "output", None)
    raw_error = getattr(act, "error", None)

    if parsed_json is None and isinstance(raw_output, dict):
        parsed_json = raw_output
    elif parsed_json is None and isinstance(raw_output, str):
        s = raw_output.strip()
        if (s.startswith("{") and s.endswith("}")) or (s.startswith("[") and s.endswith("]")):
            try:
                p = json.loads(s)
                if isinstance(p, dict):
                    parsed_json = p
            except Exception:
                pass

    if parsed_json:
        for k in ("stdout", "output", "stderr", "text", "content"):
            val = parsed_json.get(k)
            if val:
                return str(val)
        findings = parsed_json.get("findings")
        if isinstance(findings, list) and findings:
            f_lines = []
            for f in findings:
                if isinstance(f, dict):
                    sev = f.get("severity", "FINDING").upper()
                    f_id = f.get("id") or f.get("code") or ""
                    msg = f.get("message") or f.get("desc") or ""
                    loc = f.get("file", "")
                    if f.get("line"):
                        loc += f":{f['line']}"
                    f_lines.append(f"[{sev}] {f_id}: {msg} ({loc})" if loc else f"[{sev}] {f_id}: {msg}")
                else:
                    f_lines.append(str(f))
            return "\n".join(f_lines)
        failures = parsed_json.get("failures")
        if isinstance(failures, list) and failures:
            return "\n".join(str(f) for f in failures)
        if parsed_json.get("error"):
            return str(parsed_json["error"])

    if raw_error:
        from cli.tui.events import clean_error_message
        return clean_error_message(raw_error)
    if isinstance(raw_output, str):
        return raw_output
    return ""


def format_expanded_tool_output(
    act: Any,
    parsed_json: dict[str, Any] | None = None,
    indent: str = "  ",
    max_lines: int = 25,
) -> RenderableType | None:
    """Format clean multiline output for expanded tools, unescaping newlines and extracting stdout/stderr."""
    clean_text = extract_clean_tool_text(act, parsed_json=parsed_json)
    if not clean_text or not clean_text.strip():
        return None

    if "\\n" in clean_text and "\n" not in clean_text:
        clean_text = clean_text.replace("\\n", "\n").replace("\\t", "    ")

    t_name_check = str(getattr(act, "tool_name", "") or getattr(act, "action_id", "")).lower()
    desc_check = str(getattr(act, "description", "")).lower()
    is_read = t_name_check in {"read", "read_file", "read_many_files"} or desc_check.startswith("read")
    effective_max_lines = 6 if is_read else max_lines

    lines: list[RenderableType] = []
    text_lines = clean_text.strip().splitlines()
    preview = text_lines[:effective_max_lines]
    for tl in preview:
        t = Text(f"{indent}│ ")
        t.append(tl, style="dim #cbd5e1")
        lines.append(t)
    if len(text_lines) > effective_max_lines:
        hint_label = f"{len(text_lines)} total lines read, ctrl+o to collapse" if is_read else f"+{len(text_lines) - effective_max_lines} more lines"
        lines.append(Text(f"{indent}│ ... ({hint_label})", style="dim #64748b"))

    return Group(*lines) if lines else None


def render_actions_group(
    group: Any,
    *,
    legacy_header: bool = False,
    avail_width: int = 80,
) -> RenderableType:
    """Render compact Actions stream using flat ● Tool(arg) syntax without noisy wrappers."""
    if isinstance(group, list):
        from cli.tui.state import ActionsGroup
        actions_obj = ActionsGroup(actions=group)
    else:
        actions_obj = group

    if not actions_obj or getattr(actions_obj, "is_empty", False):
        return Text("")

    lines: list[RenderableType] = []

    failed_count = getattr(actions_obj, "failed_count", 0)
    if legacy_header:
        arrow = "▾" if actions_obj.expanded else "▸"
        suffix = getattr(actions_obj, "header_suffix", f"{getattr(actions_obj, 'count', len(getattr(actions_obj, 'actions', [])))}")
        suffix_style = "bold red" if failed_count > 0 else "dim white"
        hdr = Text()
        hdr.append(f"{arrow} ", style="bold red" if failed_count > 0 else "bold cyan")
        hdr.append("Actions", style="bold white")
        hdr.append(" · ", style="dim")
        hdr.append(suffix, style=suffix_style)
        lines.append(hdr)
        if not actions_obj.expanded:
            return hdr

    vis_items = (
        actions_obj.get_visible_actions()
        if hasattr(actions_obj, "get_visible_actions")
        else [(a, 0) for a in getattr(actions_obj, "actions", [])]
    )

    # Pass 1: Collapse consecutive identical tool calls on same target
    collapsed: list[tuple[Any, int, str, str, str, int]] = []
    for act, indent_lvl in vis_items:
        t_name, arg = normalize_action_call(act)
        if t_name != "Agent" and is_internal_sync_action(act, arg):
            continue
        st = str(getattr(act, "status", "")).upper()
        if (
            collapsed
            and collapsed[-1][2] == t_name
            and collapsed[-1][3] == arg
            and collapsed[-1][4] == st
            and collapsed[-1][1] == indent_lvl
            and t_name != "Agent"
        ):
            p_act, p_ind, p_name, p_arg, p_st, p_cnt = collapsed[-1]
            collapsed[-1] = (p_act, p_ind, p_name, p_arg, p_st, p_cnt + 1)
        else:
            collapsed.append((act, indent_lvl, t_name, arg, st, 1))

    # Pass 2: Suppress duplicate consecutive Agent headers and render flat lines
    # If there are NO concrete tool actions (only 'Agent' headers), suppress the entire group.
    has_concrete_actions = any(item[2] != 'Agent' for item in collapsed)
    if not has_concrete_actions:
        return Text('')

    active_agent: str | None = None

    for act, indent_lvl, t_name, arg, st, count in collapsed:
        if t_name == "Agent":
            if not arg or arg.lower() in ("none", "null"):
                arg = "Architecture"
            if arg == active_agent:
                continue
            active_agent = arg
        else:
            if active_agent is not None and indent_lvl == 0:
                indent_lvl = 1

        is_indented = indent_lvl > 0
        indent_prefix = "  " if is_indented else ""

        info = parse_tool_output_info(act, t_name)
        if info["is_failed"]:
            st = "FAILED"

        # Status dot
        if info.get("dot_color"):
            dot_color = info["dot_color"]
        elif st in {"COMPLETED", "SUCCESS", "DONE", "PASSED"}:
            dot_color = "green"
        elif st in {"RUNNING", "ACTIVE", "IN_PROGRESS"}:
            dot_color = "yellow"
        elif st in {"FAILED", "FAILURE", "ERROR", "BLOCKED"}:
            dot_color = "red"
        elif st in {"CANCELLED", "CANCELED"}:
            dot_color = "dim white"
        else:
            dot_color = "green"

        name_style = "bold cyan" if t_name == "Agent" else "bold yellow"

        max_arg_len = max(20, avail_width - len(t_name) - (4 if is_indented else 2) - 15)
        display_arg = arg
        if len(display_arg) > max_arg_len:
            display_arg = display_arg[: max_arg_len - 3] + "..."

        line = Text(indent_prefix)
        line.append("●", style=dot_color)
        line.append(" ")
        line.append(t_name, style=name_style)
        if display_arg:
            line.append(f"({display_arg})", style="white")

        if count > 1:
            line.append(f" (×{count})", style="dim")

        is_failed = st in {"FAILED", "FAILURE", "ERROR", "BLOCKED"} or info["is_failed"]
        error_val = getattr(act, "error", None)

        diff_val = getattr(act, "diff", None) or (
            getattr(act, "code", None) if t_name in {"Edit", "Patch"} else None
        )
        if not diff_val and getattr(act, "output", None):
            out_s = str(act.output)
            if "@@" in out_s:
                idx = out_s.find("--- a/")
                if idx == -1:
                    idx = out_s.find("@@")
                if idx != -1:
                    diff_val = out_s[idx:].strip()

        if not diff_val and getattr(act, "code", None) and t_name in {"Write", "Create"}:
            c_lines = str(act.code).splitlines()
            rel_tgt = (arg or getattr(act, "target", "") or "file").replace("\\", "/").strip().lstrip("/")
            diff_val = f"--- a/{rel_tgt}\n+++ b/{rel_tgt}\n@@ -0,0 +1,{len(c_lines)} @@\n" + "\n".join(f"+{l}" for l in c_lines)

        has_diff = bool(diff_val and str(diff_val).strip())
        is_completed = st in {"COMPLETED", "SUCCESS", "DONE", "PASSED"}
        auto_render_diff = (
            has_diff
            and is_completed
            and (t_name in {"Edit", "Patch", "Write", "Create"} or bool(getattr(act, "diff", None)))
        )

        if has_diff and auto_render_diff:
            added, removed = compute_diff_stats(str(diff_val))
            if added > 0 and removed > 0:
                stats_str = f"(+{added} -{removed})"
            elif added > 0:
                stats_str = f"(+{added})"
            elif removed > 0:
                stats_str = f"(-{removed})"
            else:
                stats_str = ""
            if stats_str:
                line.append(f" {stats_str}", style="dim")

        if is_failed:
            if info.get("summary"):
                s_color = info.get("dot_color") or "red"
                line.append(info["summary"], style=s_color)
            elif error_val:
                from cli.tui.events import clean_error_message
                clean_err = clean_error_message(error_val)
                if clean_err:
                    line.append(f" — {clean_err}", style="red")
        else:
            if info.get("summary"):
                line.append(info["summary"], style="green")
            has_collapsible = bool(
                t_name != "Agent"
                and (
                    getattr(act, "output", None)
                    or getattr(act, "diff", None)
                    or getattr(act, "code", None)
                    or t_name in {"Read", "Bash", "Edit", "Write"}
                )
            )
            if has_collapsible and not actions_obj.expanded and not auto_render_diff:
                line.append(" (ctrl+o to expand)", style="dim")
            elif has_collapsible and actions_obj.expanded and not auto_render_diff:
                line.append(" (ctrl+o to collapse)", style="dim")

        lines.append(line)

        # Auto-display compact split diff block on Edit / Write / File Modification Tools
        if auto_render_diff:
            from cli.tui.diff import render_split_diff
            max_l = 500 if actions_obj.expanded else 16
            target_f = arg or getattr(act, "target", "") or ""
            diff_block = render_split_diff(
                str(diff_val),
                avail_width=avail_width,
                max_lines=max_l,
                file_path=target_f,
                indent="    " if is_indented else "  ",
                expanded=actions_obj.expanded,
            )
            lines.append(diff_block)
        elif actions_obj.expanded:
            if t_name not in {"Agent"}:
                exp_block = format_expanded_tool_output(
                    act,
                    parsed_json=info.get("parsed_json"),
                    indent="    " if is_indented else "  ",
                )
                if exp_block:
                    lines.append(exp_block)

    if not lines:
        return Text("")
    if len(lines) == 1:
        return lines[0]
    return Group(*lines)



def render_action_preview(action: Any, avail_width: int = 80) -> RenderableType | None:
    """Render live or completed action preview: diff for edits, output for bash, code for writes."""
    if not action or is_internal_sync_action(action):
        return None
    t_name = str(getattr(action, "tool_name", "") or "").lower()
    target = getattr(action, "target", "") or ""
    if is_internal_sync_action(action, target):
        return None
    status = str(getattr(action, "status", "")).upper()
    is_running = status == "RUNNING"
    is_failed = status in {"FAILED", "FAILURE", "ERROR"}
    desc = str(getattr(action, "description", "") or "")

    info = parse_tool_output_info(action, t_name)
    if info["is_failed"]:
        is_failed = True

    diff = getattr(action, "diff", None)
    output = getattr(action, "output", None)
    code = getattr(action, "code", None)
    error = getattr(action, "error", None)
    # Command/test previews read body_text on every status path; it must be
    # bound before the Agent branch, which previously introduced it as a local
    # and left the common path raising UnboundLocalError.
    body_text = output or error or ""

    # Suppress duplicate Agent preview headers
    if desc.startswith("Agent") or "harness" in t_name:
        if not is_running and not (output or error or diff or code):
            return None

    # 1. Edit action -> Diff
    if diff or t_name in {"edit_file", "edit", "patch", "apply_patch"}:
        if is_running:
            lbl = Text("✍ Editing ", style="bold cyan").append(f"`{target}`...", style="cyan") if target else Text("✍ Editing file...", style="bold cyan")
        elif is_failed:
            lbl = Text("× Edit failed: ", style="bold red").append(f"`{target}`", style="red") if target else Text("× Edit failed", style="bold red")
        else:
            lbl = Text("✓ Edited ", style="bold green").append(f"`{target}`", style="white") if target else Text("✓ Edited file", style="bold green")

        lines: list[RenderableType] = [lbl]
        diff_text = diff or code or ""
        if diff_text.strip():
            d_lines = diff_text.strip().splitlines()
            preview = d_lines[:6]
            for dl in preview:
                t = Text("  │ ")
                if dl.startswith("+") and not dl.startswith("+++"):
                    t.append(dl, style="green")
                elif dl.startswith("-") and not dl.startswith("---"):
                    t.append(dl, style="red")
                elif dl.startswith("@@"):
                    t.append(dl, style="cyan dim")
                elif dl.startswith("---") or dl.startswith("+++"):
                    t.append(dl, style="dim white")
                else:
                    t.append(dl, style="white")
                lines.append(t)
            if len(d_lines) > 6:
                lines.append(Text(f"  │ ... (+{len(d_lines) - 6} more lines)", style="dim #64748b"))
        return Group(*lines)

    # 2. Bash / Command / Test action -> Output
    is_harness = "harness" in t_name or t_name in {"generate", "llm"}
    non_cmd_tools = {"read_file", "read", "view_file", "cat", "list_directory", "list_dir", "list", "glob", "query_graph", "graph", "verify", "run_security_scan"}
    if t_name in {"exec_command", "run_command", "bash", "sh", "command", "run_tests", "pytest", "test"} or is_harness or (output and t_name not in non_cmd_tools):
        is_test = t_name in {"run_tests", "pytest", "test"}
        if desc.startswith("Agent"):
            body_text = output or error or ""
            if not body_text.strip():
                return None
            if "\\n" in body_text and "\n" not in body_text:
                body_text = body_text.replace("\\n", "\n").replace("\\t", "    ")
            b_lines = body_text.strip().splitlines()
            lines = []
            for bl in b_lines[:6]:
                lines.append(Text("  │ ").append(bl, style="dim #cbd5e1" if not is_failed else "dim red"))
            if len(b_lines) > 6:
                lines.append(Text(f"  │ ... (+{len(b_lines) - 6} more lines)", style="dim #64748b"))
            return Group(*lines)

        if is_running:
            if is_test:
                lbl = Text("⚡ Running tests: ", style="bold yellow").append(f"`{target}`...", style="yellow") if target else Text("⚡ Running tests...", style="bold yellow")
            elif is_harness or not target:
                lbl = Text("⚡ Generating...", style="bold yellow")
            else:
                lbl = Text("⚡ Running command: ", style="bold yellow").append(f"`{target}`...", style="yellow")
        elif is_failed:
            if is_test:
                lbl = Text("× Tests failed: ", style="bold red").append(f"`{target}`", style="red") if target else Text("× Tests failed", style="bold red")
            elif is_harness or not target:
                lbl = Text("× Generation failed", style="bold red")
            else:
                lbl = Text("× Command failed: ", style="bold red").append(f"`{target}`", style="red")
        else:
            if is_test:
                lbl = Text("✓ Tests passed: ", style="bold green").append(f"`{target}`", style="white") if target else Text("✓ Tests passed", style="bold green")
            elif is_harness or not target:
                lbl = Text("✓ Generating", style="bold green")
            else:
                lbl = Text("✓ Ran ", style="bold green").append(f"`{target}`", style="white")

        lines = [lbl]
        if is_failed and error:
            from cli.tui.events import clean_error_message
            body_text = clean_error_message(error)
        else:
            body_text = extract_clean_tool_text(action, parsed_json=info.get("parsed_json")) or body_text
        if body_text.strip():
            if "\\n" in body_text and "\n" not in body_text:
                body_text = body_text.replace("\\n", "\n").replace("\\t", "    ")
            b_lines = body_text.strip().splitlines()
            preview = b_lines[:6]
            for bl in preview:
                t = Text("  │ ").append(bl, style="dim #cbd5e1" if not is_failed else "dim red")
                lines.append(t)
            if len(b_lines) > 6:
                lines.append(Text(f"  │ ... (+{len(b_lines) - 6} more lines)", style="dim #64748b"))
        return Group(*lines)

    # 3. Write / Create action -> Code snippet
    if t_name in {"write_file", "write", "create_file", "create"} or code:
        if is_running:
            lbl = Text("✍ Writing ", style="bold cyan").append(f"`{target}`...", style="cyan") if target else Text("✍ Writing code...", style="bold cyan")
        elif is_failed:
            lbl = Text("× Write failed: ", style="bold red").append(f"`{target}`", style="red") if target else Text("× Write failed", style="bold red")
        else:
            lbl = Text("✓ Wrote ", style="bold green").append(f"`{target}`", style="white") if target else Text("✓ Wrote code", style="bold green")

        lines = [lbl]
        c_text = code or ""
        if c_text.strip():
            if "\\n" in c_text and "\n" not in c_text:
                c_text = c_text.replace("\\n", "\n").replace("\\t", "    ")
            c_lines = c_text.strip().splitlines()
            preview = c_lines[:6]
            for cl in preview:
                t = Text("  │ ").append(cl, style="dim #cbd5e1")
                lines.append(t)
            if len(c_lines) > 6:
                lines.append(Text(f"  │ ... (+{len(c_lines) - 6} more lines)", style="dim #64748b"))
        return Group(*lines)

    # 4. Read action
    if t_name in {"read_file", "read", "view_file", "cat"}:
        content_text = output or code
        if not content_text or not content_text.strip():
            return None
        if "\\n" in content_text and "\n" not in content_text:
            content_text = content_text.replace("\\n", "\n").replace("\\t", "    ")
        lines = []
        for l in content_text.strip().splitlines()[:6]:
            lines.append(Text(f"  │ {l}", style="dim #cbd5e1"))
        if len(content_text.strip().splitlines()) > 6:
            lines.append(Text(f"  │ ... (+{len(content_text.strip().splitlines()) - 6} more lines)", style="dim #64748b"))
        return Group(*lines)

    # 5. Generic action
    desc = getattr(action, "description", "") or t_name
    if is_running:
        return Text(f"⚡ {desc}...", style="bold yellow")
    elif is_failed:
        return Text(f"× {desc}", style="bold red")
    elif getattr(action, "output", None) or getattr(action, "error", None):
        out = action.output or action.error
        if "\\n" in out and "\n" not in out:
            out = out.replace("\\n", "\n").replace("\\t", "    ")
        lines = [Text(f"✓ {desc}", style="bold green")]
        for bl in out.strip().splitlines()[:6]:
            lines.append(Text(f"  │ {bl}", style="dim #cbd5e1"))
        if len(out.strip().splitlines()) > 6:
            lines.append(Text(f"  │ ... (+{len(out.strip().splitlines()) - 6} more lines)", style="dim #64748b"))
        return Group(*lines)
    return None


def render_action_preview_str(
    action: Any,
    width: int = 80,
    *,
    force_color: bool | None = None,
    no_color: bool | None = None,
) -> str:
    """Render action preview as plain or ANSI formatted string using in-memory capture."""
    elem = render_action_preview(action, avail_width=width)
    if not elem:
        return ""
    console, use_ansi = _make_capture_console(
        width=width,
        force_color=force_color,
        no_color=no_color,
    )
    console.print(elem)
    return console.export_text(styles=use_ansi).rstrip()


def render_actions_group_str(
    group: Any,
    width: int = 80,
    *,
    legacy_header: bool = False,
    force_color: bool | None = None,
    no_color: bool | None = None,
) -> str:
    """Render actions disclosure group as plain or ANSI formatted string using in-memory capture."""
    console, use_ansi = _make_capture_console(
        width=width,
        force_color=force_color,
        no_color=no_color,
    )
    console.print(render_actions_group(group, legacy_header=legacy_header, avail_width=width))
    return console.export_text(styles=use_ansi).rstrip()


def extract_thinking_summary(thinking: str, max_width: int = 76) -> str:
    """Extract single-line summary: last non-empty sentence/line, stripped of markdown headers."""
    clean = thinking.strip() if thinking else ""
    if not clean:
        return ""
    lines = [l.strip() for l in clean.splitlines() if l.strip()]
    if not lines:
        return ""
    last_line = lines[-1]
    # Strip markdown headers (#, ##, etc.) and bullets (-, *, •)
    last_line = re.sub(r"^[#\s*\-•>]+", "", last_line).strip()
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", last_line) if s.strip()]
    summary = sentences[-1] if sentences else last_line
    if len(summary) > max_width:
        summary = summary[: max_width - 3] + "..."
    return summary


def clean_detokenized_text(text: str) -> str:
    """Repair tokenization and punctuation spacing glitches in streamed or extracted thinking."""
    if not text:
        return text
    # 1. Numbered lists: '1 . ' -> '1. '
    text = re.sub(r'(^|\n)(\s*\d+)[ \t]+\.[ \t]+', r'\1\2. ', text)
    # 2. Horizontal spaces before standard punctuation: 'word ,' -> 'word,'
    text = re.sub(r'(\w)[ \t]+([,.:;!?])', r'\1\2', text)
    # 3. Hyphenated compound words: "Co -design" -> "Co-design", "multi -agent" -> "multi-agent"
    text = re.sub(r'(\w)[ \t]+(-[a-zA-Z0-9])', r'\1\2', text)
    text = re.sub(r'([a-zA-Z0-9]-)[ \t]+([a-zA-Z0-9])', r'\1\2', text)
    # Subword/token fragment repairs
    text = re.sub(r'\bcl[ \t]+aude\b', 'claude', text, flags=re.IGNORECASE)
    text = re.sub(r'\bguard[ \t]+rails\b', 'guardrails', text, flags=re.IGNORECASE)
    # 4. Slashes: 'role /provider' -> 'role/provider'
    text = re.sub(r'(\w)[ \t]*/[ \t]*(\w)', r'\1/\2', text)
    # 5. Spaces inside quotes: '" hey "' -> '"hey"', '": provider "' -> '":provider"'
    text = re.sub(r'"([^"\r\n]+)"', lambda m: f'"{m.group(1).strip()}"', text)
    # 6. Colons before known commands: ': provider' -> ':provider'
    text = re.sub(r'(?:^|(?<=[\s"\x27`])):[ \t]+([a-zA-Z0-9_-]+)', r':\1', text)
    # 7. Contractions: "don 't" -> "don't"
    text = re.sub(r"[ \t]+(['’])(s|t|re|ve|m|ll|d)\b", r'\1\2', text, flags=re.IGNORECASE)
    # 8. Parentheses: '( something )' -> '(something)'
    text = re.sub(r'\([ \t]+', '(', text)
    text = re.sub(r'[ \t]+\)', ')', text)
    # 9. Normalize multiple horizontal spaces (excluding newlines)
    text = re.sub(r'[ \t]{2,}', ' ', text)
    return text


def render_thinking_block(
    thinking: str,
    expanded: bool = False,
    in_progress: bool = False,
    elapsed: float | None = None,
    tokens: int | None = None,
    avail_width: int = 80,
) -> RenderableType:
    """Render collapsible styled thinking block (2-line ▸ Thought summary when collapsed)."""
    clean_think = clean_detokenized_text(thinking.strip()) if thinking else ""
    if not clean_think:
        return Text("")

    if clean_think == "✓":
        return Text("Thinking... ✓", style="dim italic #94a3b8")

    arrow = "▾" if expanded else "▸"
    tok_val = max(1, len(clean_think.split())) if tokens is None else tokens
    if elapsed is not None and elapsed > 0.0:
        el_val = elapsed
    else:
        el_val = max(0.1, round(tok_val / 35.0, 1))
    el_str = f"{el_val:.1f}s" if isinstance(el_val, float) else f"{el_val}s"

    header_text = f"{arrow} Thought for {el_str}, {tok_val} tokens"
    header = Text(header_text, style="dim white")

    lines = clean_think.splitlines()
    if not expanded:
        summary = extract_thinking_summary(clean_think, max_width=max(20, avail_width - 4))
        if summary:
            summary_line = Text(f"  {summary}", style="dim")
            return Group(header, summary_line)
        return header

    elements: list[RenderableType] = [header]
    for tline in lines:
        elements.append(Text(f"  {tline}", style="dim #cbd5e1"))
    return Group(*elements)


def render_thinking_block_str(
    thinking: str,
    expanded: bool = False,
    in_progress: bool = False,
    elapsed: float | None = None,
    tokens: int | None = None,
    width: int = 80,
    *,
    force_color: bool | None = None,
    no_color: bool | None = None,
) -> str:
    """Render thinking block as string using in-memory capture."""
    elem = render_thinking_block(
        thinking,
        expanded=expanded,
        in_progress=in_progress,
        elapsed=elapsed,
        tokens=tokens,
        avail_width=width,
    )
    if not elem:
        return ""
    console, use_ansi = _make_capture_console(
        width=width,
        force_color=force_color,
        no_color=no_color,
    )
    console.print(elem)
    return console.export_text(styles=use_ansi).rstrip()



def is_stray_command_bar(content: str) -> bool:
    """Detect unformatted command bar / footer remnants that bled into messages."""
    stripped = content.strip()
    if stripped.startswith("Available commands:"):
        return False
    if ":help" in stripped and ":status" in stripped and (":events" in stripped or ":landing" in stripped or ":diff" in stripped):
        if len(stripped.splitlines()) <= 2 or "StackMind v" in stripped:
            return True
    if "Ctrl+K commands" in stripped and "Ctrl+L clear" in stripped:
        return True
    if ("Working..." in stripped or "Infusing..." in stripped or "Generating response..." in stripped) and ("tokens)" in stripped or "Attempt" in stripped or "... [" in stripped):
        return True
    return False


def clean_model_attribution(model: str | None) -> str | None:
    """Strip internal daemon/agent plumbing labels and echo fallbacks from model attribution string."""
    if not model:
        return None
    raw = str(model).strip()
    if raw.lower() in ("stackmind-echo-v1", "echo-agent", "echo", "daemon", "agent", "default"):
        return None
    parts = [p.strip() for p in raw.split("·") if p.strip()]
    cleaned = [p for p in parts if p.lower() not in ("daemon", "agent", "stackmind-echo-v1", "echo-agent", "echo", "default")]
    return " · ".join(cleaned) if cleaned else None


def build_assistant_header(model: str | None = None) -> Text:
    """Build standardized ✦ StackMind assistant header with optional model tag."""
    model_val = clean_model_attribution(model)
    hdr = Text("✦ ", style="bold #a855f7").append("StackMind", style="bold white")
    if model_val:
        hdr.append(f" ({model_val})", style="italic dim #94a3b8")
    return hdr


def render_assistant_message(
    content: str,
    timestamp: str | None = None,
    *,
    show_timestamp: bool | None = None,
    inline_diffs: bool = True,
    actions: Any | None = None,
    thinking: str | None = None,
    thinking_expanded: bool = True,
    thinking_elapsed: float | None = None,
    thinking_tokens: int | None = None,
    model: str | None = None,
    show_header: bool = True,
    avail_width: int = 80,
) -> RenderableType:
    """Render an assistant message with '✦ StackMind' header (§15), dynamic turn regions (§18, §20, §24), left-aligned model attribution, and rich Markdown (§32)."""
    model_val = model
    working_content = content
    if not model_val and working_content:
        m = re.match(r"^\s*#*\s*Response from\s+([^\n\r]+?)\s*:?\s*(?:\n+|$)", working_content, flags=re.IGNORECASE)
        if m:
            matched = m.group(1).strip()
            if matched.lower() not in ("stackmind-echo-v1", "echo-agent", "echo", "default"):
                model_val = matched
            working_content = working_content[m.end():]

    hdr = build_assistant_header(model_val)

    # Per §17: Suppress timestamps from normal chat rows unless explicitly enabled
    show_ts = show_timestamp if show_timestamp is not None else (timestamp is not None and show_timestamp is not False)
    if show_timestamp is False:
        show_ts = False

    if show_ts and timestamp:
        grid = Table.grid(expand=True)
        grid.add_column(justify="left")
        grid.add_column(justify="right")
        grid.add_row(hdr, Text(timestamp, style="dim #64748b"))
        top_elem: RenderableType = grid
    else:
        top_elem = hdr

    elements: list[RenderableType] = []
    if show_header:
        elements.extend([Text(""), top_elem])

    # Dynamic Region 1: Turn Actions disclosure group (§18, §20, §21)
    has_rendered_actions = False
    if actions is not None:
        if isinstance(actions, list):
            from cli.tui.state import ActionsGroup
            actions_obj = ActionsGroup(actions=actions)
        else:
            actions_obj = actions
        if not getattr(actions_obj, "is_empty", False):
            rendered_acts = render_actions_group(actions_obj, avail_width=avail_width)
            acts_text = rendered_acts.plain.strip() if hasattr(rendered_acts, 'plain') else str(rendered_acts).strip()
            if acts_text:
                elements.append(Text(""))
                elements.append(rendered_acts)
                has_rendered_actions = True

    # Dynamic Region 2: Provider-generated thinking/reasoning (§18, §24, §27)
    if thinking and thinking.strip():
        elements.append(Text(""))
        elements.append(
            render_thinking_block(
                thinking,
                expanded=thinking_expanded,
                in_progress=False,
                elapsed=thinking_elapsed,
                tokens=thinking_tokens,
                avail_width=avail_width,
            )
        )

    cleaned = strip_internal_reasoning(working_content)
    if cleaned:
        cleaned = format_contract_payload(cleaned)

    # Suppress raw internal harness reports from assistant message bubble
    if cleaned and (cleaned.strip().startswith("# Harness Report") or "## Meta\n```yaml" in cleaned):
        cleaned = ""

    # Dynamic Region 3: Final assistant response (§18, §32) with operational telemetry dimming
    if cleaned:
        telemetry_lines: list[str] = []
        body_lines: list[str] = []
        for line in cleaned.splitlines():
            if re.match(r"^\s*Knowledge revision:\s*.*$", line, flags=re.IGNORECASE):
                telemetry_lines.append(line.strip())
            else:
                body_lines.append(line)
        cleaned_body = "\n".join(body_lines).strip()

        if cleaned_body:
            elements.append(Text(""))
            if inline_diffs and (
                cleaned_body.startswith("diff --git ")
                or (cleaned_body.startswith("--- ") and "\n+++ " in cleaned_body)
            ):
                from cli.tui.diff import render_unified_diff
                body: RenderableType = render_unified_diff(cleaned_body)
            else:
                body = Markdown(cleaned_body, code_theme="monokai")
            elements.append(body)

        for tline in telemetry_lines:
            elements.append(Text(""))
            elements.append(Text(tline, style="dim #64748b"))

    if not cleaned and not (thinking and thinking.strip()) and not has_rendered_actions:
        return Text("")

    return Group(*elements)


def render_assistant_message_str(
    content: str,
    width: int = 80,
    timestamp: str | None = None,
    *,
    show_timestamp: bool | None = None,
    inline_diffs: bool = True,
    actions: Any | None = None,
    thinking: str | None = None,
    thinking_expanded: bool = False,
    thinking_elapsed: float | None = None,
    thinking_tokens: int | None = None,
    model: str | None = None,
    force_color: bool | None = None,
    no_color: bool | None = None,
) -> str:
    """Render an assistant message as plain formatted string using in-memory capture."""
    console, use_ansi = _make_capture_console(
        width=width,
        force_color=force_color,
        no_color=no_color,
    )
    console.print(
        render_assistant_message(
            content,
            timestamp=timestamp,
            show_timestamp=show_timestamp,
            inline_diffs=inline_diffs,
            actions=actions,
            thinking=thinking,
            thinking_expanded=thinking_expanded,
            thinking_elapsed=thinking_elapsed,
            thinking_tokens=thinking_tokens,
            model=model,
            avail_width=width,
        )
    )
    return console.export_text(styles=use_ansi).strip()


def render_assistant_stream_header(
    model: str | None = None,
    width: int = 80,
    *,
    force_color: bool | None = None,
    no_color: bool | None = None,
) -> str:
    """Render the opening header for progressive assistant response streaming."""
    hdr = build_assistant_header(model)
    console, use_ansi = _make_capture_console(
        width=width,
        force_color=force_color,
        no_color=no_color,
    )
    console.print(hdr)
    return console.export_text(styles=use_ansi).rstrip()



def render_system_message(
    content: str,
    timestamp: str | None = None,
    *,
    show_timestamp: bool | None = None,
) -> RenderableType:
    """Render a system message with '✦ System' header and dimmed secondary styling."""
    hdr = Text("✦ ", style="dim cyan").append("System", style="dim #94a3b8")
    show_ts = show_timestamp if show_timestamp is not None else (timestamp is not None and show_timestamp is not False)
    if show_timestamp is False:
        show_ts = False

    if show_ts and timestamp:
        grid = Table.grid(expand=True)
        grid.add_column(justify="left")
        grid.add_column(justify="right")
        grid.add_row(hdr, Text(timestamp, style="dim #64748b"))
        top_elem: RenderableType = grid
    else:
        top_elem = hdr

    lines: list[RenderableType] = [top_elem]
    for line in content.splitlines():
        if "\x1b[" in line:
            lines.append(Text.from_ansi(line))
        elif re.match(r"^\s*Knowledge revision:\s*.*$", line, flags=re.IGNORECASE):
            lines.append(Text(line, style="dim #64748b"))
        elif "thinking" in line.lower() or "turn submitted" in line.lower():
            lines.append(Text(line, style="dim cyan"))
        else:
            lines.append(Text(line, style="dim #64748b"))
    return Group(*lines)


def render_system_message_str(
    content: str,
    width: int = 80,
    timestamp: str | None = None,
    *,
    show_timestamp: bool | None = None,
    force_color: bool | None = None,
    no_color: bool | None = None,
) -> str:
    """Render a system message as plain or ANSI formatted string using in-memory capture."""
    console, use_ansi = _make_capture_console(
        width=width,
        force_color=force_color,
        no_color=no_color,
    )
    console.print(
        render_system_message(
            content,
            timestamp=timestamp,
            show_timestamp=show_timestamp,
        )
    )
    return console.export_text(styles=use_ansi).rstrip()


def render_chat_transcript(
    messages: list[ChatMessage],
    *,
    width: int | None = None,
    padding: tuple[int, int] = (0, 1),
    show_timestamps: bool = False,
    accent: bool = True,
    inline_diffs: bool = True,
) -> RenderableType:
    """Render the full conversation transcript with left alignment, small horizontal padding (§13), and inline diffs (§33).

    Caches rendered message strings to avoid repeated Markdown parsing for stable messages.
    """
    if not messages:
        empty_text = Text("(No messages in conversation yet.)", style="dim italic")
        return Padding(empty_text, padding) if padding else empty_text

    elements: list[RenderableType] = []
    assistant_header_shown = False
    for msg in messages:
        if is_stray_command_bar(msg.content):
            continue
        if getattr(msg, "is_command", False) or getattr(msg, "_is_command_output", False):
            continue
        if msg.role.lower() == "user" and msg.content.strip().startswith(":"):
            continue
        role = msg.role.lower()
        if role == "user":
            assistant_header_shown = False
            elements.append(
                render_user_message(
                    msg.content,
                    timestamp=msg.timestamp if show_timestamps else None,
                    accent=accent,
                    show_timestamp=show_timestamps,
                    avail_width=width or 80,
                )
            )
        elif role == "assistant":
            show_hdr = not assistant_header_shown
            elem = render_assistant_message(
                msg.content,
                timestamp=msg.timestamp if show_timestamps else None,
                show_timestamp=show_timestamps,
                actions=getattr(msg, "actions", None),
                thinking=getattr(msg, "thinking", None),
                thinking_expanded=getattr(msg, "thinking_expanded", False),
                thinking_elapsed=getattr(msg, "thinking_elapsed", None),
                thinking_tokens=getattr(msg, "thinking_tokens", None),
                model=getattr(msg, "model", None),
                inline_diffs=inline_diffs,
                show_header=show_hdr,
                avail_width=width or 80,
            )
            has_content = False
            if isinstance(elem, Group):
                has_content = len(elem.renderables) > 0
            elif hasattr(elem, "plain"):
                has_content = bool(elem.plain.strip())
            elif elem is not None:
                has_content = bool(str(elem).strip())

            if has_content:
                assistant_header_shown = True
                elements.append(elem)
        elif role == "system":
            assistant_header_shown = False
            elements.append(
                render_system_message(
                    msg.content,
                    timestamp=msg.timestamp if show_timestamps else None,
                    show_timestamp=show_timestamps,
                )
            )
        elif role == "tool":
            from cli.tui.events import ToolActivity, render_tool_activity
            parts = msg.content.split(None, 1)
            t_name = parts[0] if parts else "tool"
            t_target = parts[1] if len(parts) > 1 else ""
            activity = ToolActivity(tool_name=t_name, target=t_target, status="COMPLETED")
            elements.append(render_tool_activity(activity))
        elif role == "diff":
            from cli.tui.diff import render_unified_diff
            elements.append(render_unified_diff(msg.content))
        else:
            assistant_header_shown = False
            header = Text(f"✦ {msg.role.title()}", style="dim cyan")
            elements.append(Group(header, Markdown(msg.content, code_theme="monokai")))
        elements.append(Text(""))

    # Drop trailing blank separator
    if elements and isinstance(elements[-1], Text) and not elements[-1].plain:
        elements.pop()

    body_group = Group(*elements)
    return Padding(body_group, padding) if padding else body_group


def render_chat_transcript_str(
    messages: list[ChatMessage],
    width: int = 80,
    *,
    padding: tuple[int, int] = (0, 1),
    show_timestamps: bool = False,
    accent: bool = True,
    force_color: bool | None = None,
    no_color: bool | None = None,
    inline_diffs: bool = True,
) -> str:
    """Render the full conversation transcript as plain or ANSI formatted string using in-memory capture.

    Caches rendered output to avoid repeated Markdown parsing for unchanged transcripts.
    Cache key includes ALL messages to prevent stale output when earlier messages change.
    """
    # Generate cache key from complete transcript and render parameters
    cache_key = None
    if messages:
        transcript_hash = _compute_transcript_hash(messages)
        cache_key = _compute_cache_key(
            transcript_hash, width,
            inline_diffs=inline_diffs,
            show_timestamps=show_timestamps,
            accent=accent,
        )
        cached = _get_cached_render(cache_key)
        if cached is not None:
            return cached

    console, use_ansi = _make_capture_console(
        width=width,
        force_color=force_color,
        no_color=no_color,
    )
    console.print(
        render_chat_transcript(
            messages,
            width=width,
            padding=padding,
            show_timestamps=show_timestamps,
            accent=accent,
            inline_diffs=inline_diffs,
        )
    )
    result = console.export_text(styles=use_ansi).rstrip()
    if cache_key is not None:
        _set_cached_render(cache_key, result)
    return result


__all__ = [
    "build_assistant_header",
    "clean_detokenized_text",
    "clean_model_attribution",
    "_make_capture_console",
    "extract_internal_reasoning",
    "compute_diff_stats",
    "parse_tool_output_info",
    "extract_clean_tool_text",
    "format_expanded_tool_output",
    "is_stray_command_bar",
    "is_internal_sync_action",
    "render_action_preview",
    "render_action_preview_str",
    "render_actions_group",
    "render_actions_group_str",
    "render_assistant_message",
    "render_assistant_message_str",
    "render_chat_transcript",
    "render_chat_transcript_str",
    "render_system_message",
    "render_system_message_str",
    "strip_internal_reasoning",
    "render_user_message",
    "render_user_message_str",
    "should_render_ansi",
    "_TRANSCRIPT_CACHE",
    "_TRANSCRIPT_CACHE_MAX_SIZE",
    "_clear_cache_if_needed",
    "clear_transcript_cache",
]
