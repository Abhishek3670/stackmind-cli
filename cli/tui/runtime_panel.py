"""StackMind Runtime Panel — Dynamic Live State Display (Phase 4 / WO-044).

Renders the persistent right-side StackMind Runtime panel populated dynamically
from live project and daemon state per IMPLEMENTATION_PLAN_TUI.md §7-§10, §37:
- AGENTS section: Dynamic agent hierarchy from actual runtime/project data.
  Tree formatting: '◉ Architecture orchestrating', '  ├─ ● Backend running', etc.
  Standard symbols: ◉ orchestrating, ● running, ✓ completed, ○ waiting/idle,
  × failed, ⊘ cancelled, ! blocked. Never hard-codes the agent roster.
- WORK ORDERS section: Active and queued work orders from AutonomousDeliveryState.
- CURRENT OPERATION section: Compact display showing active operation, role, backend.
- Independent vertical scroll with '↓ New runtime activity' indicator.
- Event-driven updates without synthetic animation or fake intermediate states.
"""

from __future__ import annotations

import io
import textwrap
from dataclasses import dataclass, field
from typing import Any, Mapping

from rich import box
from rich.console import Console, Group, RenderableType
from rich.panel import Panel
from rich.rule import Rule
from rich.text import Text

# ── Panel Constants ──────────────────────────────────────────────────────────

RUNTIME_HEADING = "StackMind Runtime"
RUNTIME_SECTIONS = ("AGENTS", "WORK ORDERS", "CURRENT OPERATION", "THINKING")

# Standard symbols and color styles per §8
STATUS_SYMBOLS: dict[str, tuple[str, str, str]] = {
    "orchestrating": ("◉", "bold #38bdf8", "orchestrating"),
    "running": ("●", "bold #22c55e", "running"),
    "implementing": ("●", "bold #22c55e", "implementing"),
    "active": ("●", "bold #22c55e", "running"),
    "in_progress": ("●", "bold #22c55e", "running"),
    "completed": ("✓", "bold #10b981", "completed"),
    "done": ("✓", "bold #10b981", "completed"),
    "verified": ("✓", "bold #10b981", "completed"),
    "success": ("✓", "bold #10b981", "completed"),
    "waiting": ("○", "dim #94a3b8", "waiting"),
    "queued": ("○", "dim #94a3b8", "queued"),
    "pending": ("○", "dim #94a3b8", "pending"),
    "idle": ("○", "dim #64748b", "idle"),
    "configured": ("○", "dim #64748b", "idle"),
    "failed": ("×", "bold #ef4444", "failed"),
    "error": ("×", "bold #ef4444", "failed"),
    "cancelled": ("⊘", "dim #f87171", "cancelled"),
    "canceled": ("⊘", "dim #f87171", "cancelled"),
    "blocked": ("!", "bold #eab308", "blocked"),
}


def get_status_symbol(raw_status: str | None) -> tuple[str, str, str]:
    """Resolve a raw status string to (symbol, rich_style, display_label)."""
    if not raw_status:
        return ("○", "dim #64748b", "idle")
    normalized = str(raw_status).lower().strip().replace(" ", "_")
    if normalized in STATUS_SYMBOLS:
        return STATUS_SYMBOLS[normalized]
    # Fallback heuristic
    if "run" in normalized or "prog" in normalized or "exec" in normalized:
        return ("●", "bold #22c55e", normalized)
    if "comp" in normalized or "done" in normalized or "pass" in normalized:
        return ("✓", "bold #10b981", normalized)
    if "fail" in normalized or "err" in normalized:
        return ("×", "bold #ef4444", normalized)
    if "cancel" in normalized:
        return ("⊘", "dim #f87171", normalized)
    if "block" in normalized:
        return ("!", "bold #eab308", normalized)
    return ("○", "dim #94a3b8", normalized)


# ── Independent Scroll State ─────────────────────────────────────────────────

@dataclass
class RuntimePanelScroll:
    """Manages independent vertical scroll position and activity tracking per §10."""

    scroll_offset: int = 0
    viewport_height: int | None = None
    has_new_activity: bool = False
    follow_bottom: bool = True
    max_offset: int | None = None
    total_lines: int | None = None

    def scroll_up(self, lines: int = 1) -> None:
        """Scroll view upward, detaching from live-following."""
        self.scroll_offset += max(1, lines)
        if self.max_offset is not None and self.max_offset > 0:
            self.scroll_offset = min(self.scroll_offset, self.max_offset)
        self.follow_bottom = False

    def scroll_down(self, lines: int = 1) -> None:
        """Scroll view downward towards bottom."""
        self.scroll_offset = max(0, self.scroll_offset - max(1, lines))
        if self.scroll_offset == 0:
            self.follow_bottom = True
            self.has_new_activity = False

    def scroll_to_bottom(self) -> None:
        """Jump to the bottom and resume live-following."""
        self.scroll_offset = 0
        self.follow_bottom = True
        self.has_new_activity = False

    def set_scroll_offset(self, offset: int) -> None:
        """Set absolute scroll offset directly (e.g. from mouse drag or jump)."""
        max_limit = self.max_offset if (self.max_offset is not None and self.max_offset > 0) else None
        if max_limit is not None:
            self.scroll_offset = max(0, min(offset, max_limit))
        else:
            self.scroll_offset = max(0, offset)
        if self.scroll_offset == 0:
            self.follow_bottom = True
            self.has_new_activity = False
        else:
            self.follow_bottom = False

    def notify_activity(self) -> None:
        """Notify that new runtime state arrived outside current viewport."""
        if not self.follow_bottom and self.scroll_offset > 0:
            self.has_new_activity = True


# ── Formatting Helpers ───────────────────────────────────────────────────────

def format_model_badge(
    backend: str | None = None,
    model: str | None = None,
    quantization: str | None = None,
) -> str:
    """Format a compact model and quantization badge for an agent role.

    Examples:
    - backend='ollama', model='qwen2.5-coder:7b', quantization='q4_k_m' -> 'ollama/qwen2.5-coder:7b (q4_k_m)'
    - backend='ollama', model='qwen2.5-coder:7b' -> 'ollama/qwen2.5-coder:7b'
    - backend='openai', model='gpt-4o' -> 'openai/gpt-4o'
    - backend='Claude', model='claude-3-5-sonnet' -> 'Claude/claude-3-5-sonnet'
    - backend='Codex', model=None -> 'Codex'
    """
    b = str(backend).strip() if backend else ""
    if b.lower() == "daemon":
        b = ""
    m = str(model).strip() if model else ""
    q = str(quantization).strip() if quantization else ""

    if m:
        if b and not m.lower().startswith(f"{b.lower()}/"):
            main_id = f"{b}/{m}"
        else:
            main_id = m
    elif b:
        main_id = b
    else:
        main_id = ""

    if not main_id:
        return ""

    if q and q.lower() not in main_id.lower():
        return f"{main_id} ({q})"
    return main_id


def format_agent_tree(
    agents: list[dict[str, Any]] | list[Any],
    width: int | None = None,
) -> list[Text]:
    """Format agent hierarchy dynamically into tree lines with model badges.

    Outputs:
    ◉ Architecture    orchestrating
        [Claude/claude-3-5-sonnet]
      ├─ ● Backend    running
      │   [ollama/qwen2.5-coder:7b (q4_k_m)]
      ├─ ○ Frontend   waiting
      └─ ○ GitOps     waiting
    """
    if not agents:
        return [Text("  No agents", style="dim #475569")]

    # Normalize agents into dictionaries
    normalized: list[dict[str, Any]] = []
    for a in agents:
        if isinstance(a, Mapping):
            normalized.append(dict(a))
        elif hasattr(a, "role"):
            normalized.append({
                "name": getattr(a, "role", "Worker"),
                "status": getattr(a, "display_state", getattr(a, "state", "idle")),
                "role": getattr(a, "role", "Worker"),
                "backend": getattr(a, "backend", ""),
                "model": getattr(a, "model", None),
                "quantization": getattr(a, "quantization", None),
            })
        else:
            normalized.append({"name": str(a), "status": "idle"})

    # Check if a root / architecture agent exists
    root_idx = -1
    for i, a in enumerate(normalized):
        role_name = str(a.get("role") or a.get("name") or "").lower()
        if "arch" in role_name or a.get("is_root") or a.get("status") == "orchestrating":
            root_idx = i
            break

    # If no explicit architecture role found and multiple agents, pick first as root if orchestrating
    if root_idx == -1 and len(normalized) > 1 and normalized[0].get("status") == "orchestrating":
        root_idx = 0

    lines: list[Text] = []

    # Case 1: Root agent + children tree
    if root_idx != -1:
        root = normalized[root_idx]
        children = [a for i, a in enumerate(normalized) if i != root_idx]

        r_name = str(root.get("name") or root.get("role") or "Architecture")
        r_status = str(root.get("status") or "orchestrating")
        sym, style, disp = get_status_symbol(r_status)

        inner_w = max(10, (width or 36) - 4)

        root_line = Text()
        root_line.append(f"{sym} ", style=style)
        root_line.append(r_name, style="bold white")
        pad = max(1, inner_w - 2 - len(r_name) - len(disp))
        root_line.append(" " * pad + disp, style="dim #94a3b8")
        lines.append(root_line)

        # Render model/quantization badge for active role or configured model
        r_badge = format_model_badge(
            root.get("backend"),
            root.get("model"),
            root.get("quantization"),
        )
        is_active_root = r_status.lower() in {"orchestrating", "running", "implementing", "active", "in_progress"}
        if r_badge and (root.get("model") or is_active_root):
            max_badge_len = max(10, inner_w - 6)
            trunc_badge = textwrap.shorten(r_badge, width=max_badge_len, placeholder="…")
            badge_line = Text()
            badge_line.append("    ")
            badge_line.append(f"[{trunc_badge}]", style="dim #a855f7")
            lines.append(badge_line)

        seen_child_roles: set[str] = set()
        deduped_children: list[dict[str, Any]] = []
        for child in children:
            c_name = str(child.get("name") or child.get("role") or "Worker").strip().lower()
            if c_name not in seen_child_roles:
                seen_child_roles.add(c_name)
                deduped_children.append(child)
        children = deduped_children

        for j, child in enumerate(children):
            is_last = (j == len(children) - 1)
            prefix = "  └─ " if is_last else "  ├─ "
            c_name = str(child.get("name") or child.get("role") or "Worker")
            c_status = str(child.get("status") or "waiting")
            csym, cstyle, cdisp = get_status_symbol(c_status)

            child_line = Text()
            child_line.append(prefix, style="dim #475569")
            child_line.append(f"{csym} ", style=cstyle)
            child_line.append(c_name, style="white")
            c_pad = max(1, inner_w - 5 - 2 - len(c_name) - len(cdisp))
            child_line.append(" " * c_pad + cdisp, style="dim #94a3b8")
            lines.append(child_line)

            c_badge = format_model_badge(
                child.get("backend"),
                child.get("model"),
                child.get("quantization"),
            )
            is_active_child = c_status.lower() in {"orchestrating", "running", "implementing", "active", "in_progress"}
            if c_badge and (child.get("model") or is_active_child):
                b_prefix = "      " if is_last else "  │   "
                max_badge_len = max(10, inner_w - len(b_prefix) - 2)
                trunc_badge = textwrap.shorten(c_badge, width=max_badge_len, placeholder="…")
                badge_line = Text()
                badge_line.append(b_prefix, style="dim #475569")
                badge_line.append(f"[{trunc_badge}]", style="dim #a855f7")
                lines.append(badge_line)

    # Case 2: Flat list with symbols or simple dicts
    else:
        inner_w = max(10, (width or 36) - 4)
        for item in normalized:
            name = str(item.get("name") or item.get("role") or "Worker")
            status = str(item.get("status") or "idle")
            sym, style, disp = get_status_symbol(status)

            line = Text()
            line.append("  ")
            line.append(f"{sym} ", style=style)
            line.append(f"{name}: ", style="dim white")
            line.append(f"{status}", style="dim #94a3b8")
            lines.append(line)

            f_badge = format_model_badge(
                item.get("backend"),
                item.get("model"),
                item.get("quantization"),
            )
            is_active_item = status.lower() in {"orchestrating", "running", "implementing", "active", "in_progress"}
            if f_badge and (item.get("model") or is_active_item):
                max_badge_len = max(10, inner_w - 6)
                trunc_badge = textwrap.shorten(f_badge, width=max_badge_len, placeholder="…")
                badge_line = Text()
                badge_line.append("    ")
                badge_line.append(f"[{trunc_badge}]", style="dim #a855f7")
                lines.append(badge_line)

    return lines


def format_work_orders(
    work_orders: list[dict[str, Any]] | list[Any] | None,
    width: int | None = None,
    max_items: int | None = None,
    scroll: RuntimePanelScroll | None = None,
) -> list[Text]:
    """Format work orders section into clean status lines with responsive windowing and scrolling."""
    if not work_orders:
        return [Text("  No active orders", style="dim #475569")]

    # Filter out cancelled / superseded orders from active runtime panel view to avoid confusing duplicates
    effective_work_orders = [
        wo for wo in work_orders
        if str(wo.get("status", "") if isinstance(wo, Mapping) else getattr(wo, "status", "")).upper() not in {"CANCELLED", "CANCELED", "SUPERSEDED"}
    ]
    if not effective_work_orders:
        effective_work_orders = list(work_orders)

    total_count = len(effective_work_orders)
    inner_w = max(10, (width or 36) - 4)

    earlier_count = 0
    later_count = 0
    start_idx = 0
    end_idx = total_count

    if max_items is not None and max_items > 0 and total_count > max_items:
        capacity = max(1, max_items - 2)
        max_offset = max(0, total_count - capacity)

        if scroll is not None:
            scroll.total_lines, scroll.viewport_height, scroll.max_offset = total_count, capacity, max_offset
            scroll.scroll_offset = max(0, min(scroll.scroll_offset, max_offset))

        if scroll is not None and not scroll.follow_bottom and scroll.scroll_offset > 0:
            end_idx = max(capacity, total_count - min(scroll.scroll_offset, max_offset))
            start_idx = max(0, end_idx - capacity)
        else:
            active = next((i for i, w in reversed(list(enumerate(effective_work_orders))) if str(w.get("status", "") if isinstance(w, Mapping) else getattr(w, "status", "")).upper() in {"RUNNING", "ACTIVE", "IN_PROGRESS", "BLOCKED"}), None)
            if active is not None:
                end_idx = min(total_count, max(capacity, active + max(1, capacity // 2) + 1))
                start_idx = max(0, end_idx - capacity)
            else:
                start_idx, end_idx = max(0, total_count - capacity), total_count

        display_orders = effective_work_orders[start_idx:end_idx]
        earlier_count, later_count = start_idx, total_count - end_idx
    else:
        display_orders = effective_work_orders

    lines: list[Text] = []

    has_scrollbar = total_count > len(display_orders)
    H = len(display_orders)
    if has_scrollbar and H > 0:
        thumb_size = max(1, min(H, int(round(H * (len(display_orders) / total_count)))))
        thumb_top = min(H - thumb_size, int(round((start_idx / max(1, total_count - len(display_orders))) * (H - thumb_size))))
        thumb_rows = set(range(thumb_top, thumb_top + thumb_size))
    else:
        thumb_rows = set()

    if earlier_count > 0:
        summary_line = Text()
        summary_line.append("  ")
        summary_line.append("▲ … ", style="dim #60a5fa")
        summary_line.append(f"({earlier_count} earlier completed)", style="dim #64748b")
        lines.append(summary_line)

    for r_idx, wo in enumerate(display_orders):
        if isinstance(wo, Mapping):
            wo_id = str(wo.get("id") or wo.get("wo_id") or "—")
            title = str(wo.get("title", ""))
            status = str(wo.get("status", "WAITING"))
        elif hasattr(wo, "id"):
            wo_id = getattr(wo, "id", "—")
            title = getattr(wo, "title", "")
            status = getattr(wo, "status", "WAITING")
        else:
            wo_id = str(wo)
            title = ""
            status = "WAITING"

        sym, style, _ = get_status_symbol(status)

        scroll_margin = 2 if has_scrollbar else 0
        prefix_len = 2 + 2 + len(wo_id)
        max_title_len = max(4, inner_w - prefix_len - 2 - scroll_margin)
        trunc_title = textwrap.shorten(title, width=max_title_len, placeholder="…") if title else ""
        line = Text()
        line.append("  ")
        line.append(f"{sym} ", style=style)
        line.append(f"{wo_id}", style="bold #60a5fa")
        if trunc_title:
            line.append(f": {trunc_title}", style="dim white")

        if has_scrollbar:
            pad = max(0, inner_w - 1 - len(line.plain))
            line.append(" " * pad + ("▐" if r_idx in thumb_rows else "│"), style="bold #60a5fa" if r_idx in thumb_rows else "dim #334155")

        lines.append(line)

    if later_count > 0:
        summary_line = Text()
        summary_line.append("  ")
        summary_line.append("▼ … ", style="dim #60a5fa")
        summary_line.append(f"({later_count} upcoming orders)", style="dim #64748b")
        lines.append(summary_line)

    return lines


def format_current_operation(
    current_operation: dict[str, Any] | Any | None,
    width: int | None = None,
    state: Any | None = None,
) -> list[Text]:
    """Format current operation section into compact display."""
    if not current_operation:
        err = getattr(state, "error", None) if state is not None else None
        if state is not None and (
            getattr(state, "phase", None) in ("BLOCKED", "FAILED", "WAITING_FOR_HUMAN")
            or getattr(state, "budget_exhausted", False)
        ):
            st_phase = getattr(state, "phase")
            phase_val = st_phase.value if hasattr(st_phase, "value") else str(st_phase)
            phase_upper = phase_val.upper()
            if phase_upper == "FAILED":
                st_text = "Failed"
                st_color = "#f43f5e"
            elif phase_upper == "WAITING_FOR_HUMAN" or getattr(state, "budget_exhausted", False):
                st_text = "Waiting for Human"
                st_color = "#f59e0b"
            else:
                st_text = "Blocked"
                st_color = "#f59e0b"

            res_lines = [Text(f"  ⊘ {st_text}", style=f"bold {st_color}")]
            if getattr(state, "budget_exhausted", False):
                res_lines.append(Text("    Global turn budget exhausted", style="dim #ef4444"))
            elif err:
                from cli.tui.events import clean_error_message
                short_err = clean_error_message(err)
                max_len = max((width - 4), 20) if width else 35
                if len(short_err) > max_len:
                    short_err = short_err[:max_len - 1] + "…"
                res_lines.append(Text(f"    {short_err}", style="dim #ef4444"))
            if phase_upper == "BLOCKED":
                res_lines.append(Text("    Run :resume to retry", style="dim #fbbf24"))
            elif phase_upper == "FAILED":
                res_lines.append(Text("    Run :resume to recover", style="dim #fbbf24"))
            else:
                res_lines.append(Text("    Run :resume to continue", style="dim #fbbf24"))
            return res_lines

        if state is not None:
            phase_val = state.phase.value if hasattr(getattr(state, "phase", None), "value") else str(getattr(state, "phase", "") or "")
            plan_obj = getattr(state, "plan", None) or {}
            plan_state = str(plan_obj.get("state", "")).upper()
            if phase_val in ("AWAITING_APPROVAL", "PLAN_PROPOSED") or plan_state == "AWAITING_APPROVAL":
                plan_id = plan_obj.get("plan_id") or plan_obj.get("id") or "PLAN"
                return [
                    Text(f"  ◐ Plan Ready ({plan_id})", style="bold #f59e0b"),
                    Text("    Run :approve to execute", style="dim #fbbf24"),
                ]

        from cli.tui.state import ProjectPhase
        if err and state is not None and getattr(state, "phase", None) not in ("PROJECT_COMPLETE", ProjectPhase.PROJECT_COMPLETE) and not getattr(state, "is_complete", False):
            from cli.tui.events import clean_error_message
            short_err = clean_error_message(err)
            max_len = max((width - 4), 20) if width else 35
            if len(short_err) > max_len:
                short_err = short_err[:max_len - 1] + "…"
            return [
                Text("  ⊘ Idle (Error)", style="bold #f43f5e"),
                Text(f"    {short_err}", style="dim #ef4444"),
                Text("    Run :resume to continue", style="dim #fbbf24"),
            ]

        if state is not None:
            phase = getattr(state, "phase", None)
            phase_val = phase.value if hasattr(phase, "value") else str(phase or "")
            plan_obj = getattr(state, "plan", None) or {}
            plan_state = str(plan_obj.get("state", "")).upper()
            if phase_val in ("AWAITING_APPROVAL", "PLAN_PROPOSED") or plan_state == "AWAITING_APPROVAL":
                plan_id = plan_obj.get("plan_id") or plan_obj.get("id") or "PLAN"
                return [
                    Text(f"  ◐ Plan Ready ({plan_id})", style="bold #f59e0b"),
                    Text("    Run :approve to execute", style="dim #fbbf24"),
                ]

        return [Text("  ○ Idle", style="dim #475569")]

    if isinstance(current_operation, Mapping):
        op_name = str(current_operation.get("name") or current_operation.get("operation") or "—")
        op_id = current_operation.get("operation_id")
        op_status = str(current_operation.get("status") or "running")
        role = current_operation.get("role")
        backend = current_operation.get("backend")
        elapsed_s = current_operation.get("elapsed_seconds")
        last_step = current_operation.get("last_completed_step")
    elif hasattr(current_operation, "name"):
        op_name = getattr(current_operation, "name", "—")
        op_id = getattr(current_operation, "operation_id", None)
        op_status = getattr(current_operation, "status", "running")
        role = getattr(current_operation, "role", None)
        backend = getattr(current_operation, "backend", None)
        elapsed_s = getattr(current_operation, "elapsed_seconds", None)
        last_step = getattr(current_operation, "last_completed_step", None)
    else:
        op_name = str(current_operation)
        op_id = None
        op_status = "running"
        role = None
        backend = None
        elapsed_s = None
        last_step = None

    sym, style, disp = get_status_symbol(op_status)
    lines: list[Text] = []

    header = Text()
    header.append("  ")
    header.append(f"{sym} ", style=style)
    if role:
        header.append(f"{role}", style="bold white")
        if backend:
            header.append(f" · {backend}", style="dim #a855f7")
    else:
        header.append(f"{op_name}", style="bold white")
    if isinstance(elapsed_s, (int, float)):
        secs = max(0, int(elapsed_s))
        age_str = f"{secs // 60}m{secs % 60:02d}s" if secs >= 60 else f"{secs}s"
        header.append(f" · {age_str}", style="dim #94a3b8")
    lines.append(header)

    sub = Text()
    sub.append("    ")
    if op_name and op_name != "—":
        sub.append(f"{op_name} ", style="dim white")
    if op_id and str(op_id) != op_name:
        sub.append(f"[{op_id}] ", style="dim #94a3b8")
    sub.append(f"({disp})", style="dim #64748b")
    lines.append(sub)

    max_len = max((width - 6), 20) if width else 45
    if last_step:
        step_txt = str(last_step).strip()
        if len(step_txt) > max_len - 6:
            step_txt = step_txt[: max_len - 7] + "…"
        lines.append(Text(f"    Last: {step_txt}", style="dim #94a3b8"))

    # Surface one deduplicated blocker summary (with WO ID when present)
    op_err = None
    if isinstance(current_operation, Mapping):
        op_err = current_operation.get("error")
    elif hasattr(current_operation, "error"):
        op_err = getattr(current_operation, "error", None)
    if not op_err and state is not None:
        op_err = getattr(state, "error", None)

    if op_err and str(op_status).upper() in {"FAILED", "BLOCKED", "ERROR"}:
        from cli.tui.state import canonical_blocker_text

        clean_err = canonical_blocker_text(op_err)
        blocked_wos = [
            str(getattr(w, "id", "")) for w in (getattr(state, "work_orders", None) or [])
            if str(getattr(w, "status", "")).upper() == "BLOCKED" and getattr(w, "id", None)
        ] if state is not None else []
        if blocked_wos and blocked_wos[0] not in clean_err:
            clean_err = f"[{blocked_wos[0]}] {clean_err}"
        if len(clean_err) > max_len:
            clean_err = clean_err[:max_len - 1] + "…"
        if clean_err:
            lines.append(Text(f"    {clean_err}", style="dim #ef4444"))

    pending_q = getattr(state, "pending_user_queue", None) if state is not None else None
    if pending_q:
        lines.append(Text(f"    Queued: {len(pending_q)} follow-up(s)", style="dim #fbbf24"))

    return lines


# ── Main Runtime Panel Renderer ──────────────────────────────────────────────

def render_runtime_panel(
    width: int | None = None,
    height: int | None = None,
    *,
    agents: list[dict[str, Any]] | list[Any] | None = None,
    work_orders: list[dict[str, Any]] | list[Any] | None = None,
    current_operation: dict[str, Any] | Any | None = None,
    state: Any | None = None,
    scroll: RuntimePanelScroll | None = None,
) -> RenderableType:
    """Render the persistent StackMind Runtime panel (right column).

    Populates live data per §7-§10:
    - AGENTS: dynamic agent hierarchy
    - WORK ORDERS: active and queued orders
    - CURRENT OPERATION: compact active operation
    - Independent scroll with '↓ New runtime activity' indicator
    """
    # Extract data from state if provided
    if state is not None:
        if agents is None:
            if hasattr(state, "get_agent_hierarchy"):
                raw_agents = state.get_agent_hierarchy()
                agents = []
                roles_map = getattr(state, "roles", {}) or {}
                for a in raw_agents:
                    if isinstance(a, Mapping):
                        ad = dict(a)
                        r_name = ad.get("role") or ad.get("name")
                        r_obj = roles_map.get(r_name)
                        if r_obj:
                            if not ad.get("model"):
                                ad["model"] = getattr(r_obj, "model", None)
                            if not ad.get("quantization"):
                                ad["quantization"] = getattr(r_obj, "quantization", None)
                        agents.append(ad)
                    else:
                        agents.append(a)
            elif hasattr(state, "roles"):
                agents = list(state.roles.values())
        if work_orders is None:
            if hasattr(state, "work_orders"):
                work_orders = list(getattr(state, "work_orders"))
        if current_operation is None:
            if hasattr(state, "get_current_operation"):
                current_operation = state.get_current_operation()
            elif hasattr(state, "operations"):
                running = [op for op in state.operations.values() if getattr(op, "status", "").upper() in {"RUNNING", "ACTIVE"}]
                if running:
                    current_operation = running[-1]
        if scroll is None and hasattr(state, "scroll"):
            scroll = getattr(state, "scroll")

    items: list[RenderableType] = []

    # 1. Heading
    hdr_text = Text(justify="center")
    hdr_text.append(RUNTIME_HEADING, style="bold dim white")
    hdr_text.append("  [–]", style="bold dim cyan")
    items.append(hdr_text)
    items.append(Text(""))

    # 2. Section: AGENTS
    items.append(Text("AGENTS", style="bold #38bdf8"))
    agent_lines = format_agent_tree(agents or [], width=width)
    for agent_line in agent_lines:
        items.append(agent_line)
    items.append(Text(""))

    # 3. Divider
    items.append(Rule(style="dim #334155"))
    items.append(Text(""))

    # Pre-render CURRENT OPERATION to budget height accurately
    op_lines = format_current_operation(current_operation, width=width, state=state)

    # Budget work orders height so CURRENT OPERATION is never clipped
    eff_h = height
    if eff_h is None or eff_h <= 0:
        import shutil
        eff_h = max(12, shutil.get_terminal_size(fallback=(80, 24)).lines - 4)
    fixed_lines = 2 + (len(agent_lines) + 2) + 2 + 2 + 2 + (len(op_lines) + 2) + 2
    if scroll is not None and scroll.has_new_activity:
        fixed_lines += 2
    avail = eff_h - fixed_lines
    max_wo_items = max(3, avail)

    # 4. Section: WORK ORDERS
    is_focused = state is not None and getattr(state, "scroll_focus", "") == "work_orders"
    wo_title = Text("WORK ORDERS", style="bold #38bdf8" if is_focused else "bold #60a5fa")
    eff_wos = [
        wo for wo in (work_orders or [])
        if str(wo.get("status", "") if isinstance(wo, Mapping) else getattr(wo, "status", "")).upper() not in {"CANCELLED", "CANCELED", "SUPERSEDED"}
    ]
    if not eff_wos and work_orders:
        eff_wos = list(work_orders)
    if eff_wos and max_wo_items is not None and len(eff_wos) > max_wo_items:
        wo_title.append(f" ({len(eff_wos)})", style="dim #64748b")
        if is_focused:
            wo_title.append(" [scroll active]", style="bold #38bdf8")
    items.append(wo_title)
    for wo_line in format_work_orders(work_orders, width=width, max_items=max_wo_items, scroll=scroll):
        items.append(wo_line)
    items.append(Text(""))

    # 5. Divider
    items.append(Rule(style="dim #334155"))
    items.append(Text(""))

    # 6. Section: CURRENT OPERATION
    items.append(Text("CURRENT OPERATION", style="bold #a855f7"))
    for op_line in op_lines:
        items.append(op_line)
    if state is not None and (getattr(state, "initial_turn_budget", 0) or getattr(state, "global_turn_budget", 0)):
        rem_b = int(getattr(state, "global_turn_budget", 0) or 0)
        init_b = int(getattr(state, "initial_turn_budget", 0) or 0)
        res_b = int(getattr(state, "protected_verification_reserve", 0) or 0)
        cap_b = int(getattr(state, "budget_cap", 0) or 0)
        b_line = Text("  Budget: ", style="dim #94a3b8")
        b_line.append(f"{rem_b}/{init_b}", style="bold #e2e8f0")
        if res_b > 0:
            b_line.append(f" (qa_reserve={res_b}", style="dim #38bdf8")
            if cap_b > 0:
                b_line.append(f", cap={cap_b})", style="dim #38bdf8")
            else:
                b_line.append(")", style="dim #38bdf8")
        elif cap_b > 0:
            b_line.append(f" (cap={cap_b})", style="dim #94a3b8")
        items.append(b_line)
    items.append(Text(""))

    # 7. Independent scroll indicator (§10)
    if scroll is not None and scroll.has_new_activity:
        items.append(Text(""))
        items.append(Text("↓ New runtime activity", style="bold #38bdf8", justify="center"))

    return Panel(
        Group(*items),
        box=box.SIMPLE,
        border_style="dim #334155",
        padding=(0, 1),
        width=width,
        height=height,
        expand=True,
    )


def render_runtime_panel_str(
    width: int = 30,
    height: int | None = None,
    *,
    agents: list[dict[str, Any]] | list[Any] | None = None,
    work_orders: list[dict[str, Any]] | list[Any] | None = None,
    current_operation: dict[str, Any] | Any | None = None,
    state: Any | None = None,
    scroll: RuntimePanelScroll | None = None,
) -> str:
    """Render the runtime panel as plain formatted string using in-memory capture."""
    buf = io.StringIO()
    console = Console(
        file=buf, record=True, width=width, force_terminal=False, color_system=None
    )
    console.print(
        render_runtime_panel(
            width=width,
            height=height,
            agents=agents,
            work_orders=work_orders,
            current_operation=current_operation,
            state=state,
            scroll=scroll,
        )
    )
    return console.export_text().rstrip()


__all__ = [
    "RUNTIME_HEADING",
    "RUNTIME_SECTIONS",
    "STATUS_SYMBOLS",
    "RuntimePanelScroll",
    "format_agent_tree",
    "format_current_operation",
    "format_model_badge",
    "format_work_orders",
    "get_status_symbol",
    "render_runtime_panel",
    "render_runtime_panel_str",
]
