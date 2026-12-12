"""Unit tests for TUI Keyboard Engine, Dynamic Composer State & Glyph Table.

Covers:
1. Low-level key decoding, buffer mutation, backspace, and history recall.
2. Real Ctrl+K (command palette) and Ctrl+L (screen clear) dispatching.
3. Cooperative Ctrl+C cancellation and Ctrl+D EOF handling.
4. Dynamic composer placeholder swapping (empty vs. populated state).
5. Glyph selection and automatic ASCII fallback for legacy consoles.
6. Terminal mode restoration in finally blocks.

Reference: PLAN_TUI_BUGFIX_ROUND2.md §3 & WO-052.
"""

from __future__ import annotations

import io
import os
import sys
from typing import Iterator
from unittest.mock import MagicMock, patch

import pytest

from cli.tui.app import (
    _compute_cursor_col,
    render_composer_box,
    render_composer_box_str,
    render_composer_top_border,
    render_composer_top_border_str,
    render_top_header_bar_str,
)
from cli.tui.glyphs import (
    ASCII_GLYPHS,
    UNICODE_GLYPHS,
    disclosure_glyph,
    get_glyph,
    get_glyphs,
    is_ascii_mode,
    sanitize_text,
    set_glyph_mode,
    status_glyph,
    tree_branch,
)
from cli.tui.keyboard import (
    DEFAULT_COMMANDS,
    Key,
    RawLineEditor,
    TerminalStateRestorer,
    format_dropdown_lines,
    raw_prompt_input,
)


# ─── 1. GLYPHS AND FALLBACK TABLE TESTS ──────────────────────────────────────


def test_glyph_selection_unicode_mode():
    """Verify standard Unicode glyphs returned when ASCII mode is disabled."""
    set_glyph_mode(False)
    try:
        assert status_glyph("completed") == "✓"
        assert status_glyph("done") == "✓"
        assert status_glyph("running") == "●"
        assert status_glyph("active") == "●"
        assert status_glyph("failed") == "✗"
        assert status_glyph("error") == "✗"
        assert status_glyph("waiting") == "○"
        assert status_glyph("orchestrating") == "●"

        assert tree_branch(is_last=False) == "├─ "
        assert tree_branch(is_last=True) == "└─ "

        assert disclosure_glyph(expanded=False) == "▸"
        assert disclosure_glyph(expanded=True) == "▾"

        assert get_glyph("TOOL") == "⚒"
        assert get_glyph("SPARKLE") == "✦"
    finally:
        set_glyph_mode(None)


def test_glyph_selection_ascii_fallback_mode():
    """Verify deterministic ASCII fallback glyphs for legacy consoles."""
    set_glyph_mode(True)
    try:
        assert status_glyph("completed") == "[OK]"
        assert status_glyph("done") == "[OK]"
        assert status_glyph("running") == "*"
        assert status_glyph("active") == "*"
        assert status_glyph("failed") == "[FAIL]"
        assert status_glyph("error") == "[FAIL]"
        assert status_glyph("waiting") == "o"
        assert status_glyph("orchestrating") == "@"

        assert tree_branch(is_last=False) == "|- "
        assert tree_branch(is_last=True) == "`- "

        assert disclosure_glyph(expanded=False) == ">"
        assert disclosure_glyph(expanded=True) == "v"

        assert get_glyph("TOOL") == "[TOOL]"
        assert get_glyph("SPARKLE") == "*"
    finally:
        set_glyph_mode(None)


def test_is_ascii_mode_environment_variables(monkeypatch: pytest.MonkeyPatch):
    """Verify environment variables force ASCII mode deterministically."""
    set_glyph_mode(None)

    monkeypatch.setenv("STACKMIND_ASCII_GLYPHS", "1")
    assert is_ascii_mode() is True

    monkeypatch.setenv("STACKMIND_ASCII_GLYPHS", "0")
    monkeypatch.setenv("NO_UNICODE", "1")
    assert is_ascii_mode() is True

    monkeypatch.delenv("NO_UNICODE", raising=False)
    monkeypatch.setenv("STACKMIND_ASCII_GLYPHS", "false")
    monkeypatch.setenv("WT_SESSION", "test-guid-1234")
    assert is_ascii_mode() is False


def test_sanitize_text_utility():
    """Verify sanitize_text replaces Unicode characters with ASCII equivalents."""
    raw = "● running | ├─ subtask | ✓ completed | ⚒ build"
    assert sanitize_text(raw, fallback=False) == raw

    sanitized = sanitize_text(raw, fallback=True)
    assert "●" not in sanitized
    assert "✓" not in sanitized
    assert "⚒" not in sanitized
    assert "*" in sanitized
    assert "[OK]" in sanitized
    assert "[TOOL]" in sanitized


def test_top_header_bar_glyph_fallback():
    """Verify render_top_header_bar respects active glyph mode."""
    session = {"session_id": "b49209fd", "agent": "codex", "provider": "daemon"}

    set_glyph_mode(False)
    try:
        unicode_header = render_top_header_bar_str(session, width=90)
        assert "● online" in unicode_header
    finally:
        set_glyph_mode(None)

    set_glyph_mode(True)
    try:
        ascii_header = render_top_header_bar_str(session, width=90)
        assert "* online" in ascii_header
    finally:
        set_glyph_mode(None)


# ─── 2. DYNAMIC COMPOSER CHROME TESTS ────────────────────────────────────────


def test_composer_top_border_empty_state():
    """Verify empty composer displays 'Type a message...' placeholder."""
    top_empty = render_composer_top_border_str(width=80, has_content=False, shortcuts="Ctrl+K commands | Ctrl+L clear")
    assert "Type a message..." in top_empty
    assert "[Active Input]" not in top_empty
    assert "Ctrl+K commands | Ctrl+L clear" in top_empty
    assert len(top_empty) == 80


def test_composer_top_border_populated_state():
    """Verify composer with content dynamically swaps placeholder to '[Active Input]'."""
    top_active = render_composer_top_border_str(width=80, has_content=True, shortcuts="Ctrl+K commands | Ctrl+L clear")
    assert "[Active Input]" in top_active
    assert "Type a message..." not in top_active
    assert "Ctrl+K commands | Ctrl+L clear" in top_active
    assert len(top_active) == 80


def test_composer_box_empty_vs_populated():
    """Verify render_composer_box hides placeholder when content is supplied."""
    empty_box = render_composer_box_str(width=80)
    assert "Type a message..." in empty_box

    populated_box = render_composer_box_str(width=80, content="git status")
    assert "git status" in populated_box
    assert "Type a message..." not in populated_box


def test_composer_top_border_empty_placeholder():
    """Verify top border renders cleanly when placeholder is empty."""
    border = render_composer_top_border_str(placeholder="", width=80, shortcuts="Ctrl+K commands | Ctrl+L clear")
    assert "Ctrl+K commands | Ctrl+L clear" in border
    assert len(border) == 80


# ─── 3. RAW LINE EDITOR MUTATION & BUFFER TESTS ─────────────────────────────


def test_editor_insert_and_enter():
    """Verify printable characters insert sequentially and Enter finishes."""
    editor = RawLineEditor()
    for ch in "hello":
        done = editor.handle_key(ch)
        assert done is False

    assert editor.text == "hello"
    assert editor.cursor == 5

    done = editor.handle_key(Key.ENTER)
    assert done is True


def test_editor_backspace_and_delete():
    """Verify backspace removes previous character and delete removes next character."""
    editor = RawLineEditor(initial_text="abcde")
    assert editor.cursor == 5

    # Backspace 'e'
    editor.handle_key(Key.BACKSPACE)
    assert editor.text == "abcd"
    assert editor.cursor == 4

    # Move left to between 'b' and 'c' (cursor index 2)
    editor.handle_key(Key.LEFT)
    editor.handle_key(Key.LEFT)
    assert editor.cursor == 2

    # Delete 'c'
    editor.handle_key(Key.DELETE)
    assert editor.text == "abd"
    assert editor.cursor == 2


def test_editor_home_end_navigation():
    """Verify Home and End move cursor to line boundaries."""
    editor = RawLineEditor(initial_text="stackmind")
    assert editor.cursor == 9

    editor.handle_key(Key.HOME)
    assert editor.cursor == 0

    editor.handle_key("X")
    assert editor.text == "Xstackmind"
    assert editor.cursor == 1

    editor.handle_key(Key.END)
    assert editor.cursor == 10
    editor.handle_key("Y")
    assert editor.text == "XstackmindY"


def test_editor_history_navigation():
    """Verify Arrow Up/Down recalls previous entries."""
    history = ["cmd-one", "cmd-two", "cmd-three"]
    editor = RawLineEditor(history=history)

    # Press UP: should recall last history item
    editor.handle_key(Key.UP)
    assert editor.text == "cmd-three"

    # Press UP: recalls previous
    editor.handle_key(Key.UP)
    assert editor.text == "cmd-two"

    # Press UP: recalls oldest
    editor.handle_key(Key.UP)
    assert editor.text == "cmd-one"

    # Press DOWN: advances toward newest
    editor.handle_key(Key.DOWN)
    assert editor.text == "cmd-two"

    editor.handle_key(Key.DOWN)
    assert editor.text == "cmd-three"

    # Press DOWN past newest restores initial input (empty)
    editor.handle_key(Key.DOWN)
    assert editor.text == ""


def test_editor_ctrl_c_and_ctrl_d():
    """Verify Ctrl+C double-press alert behavior and Ctrl+D EOFError when empty."""
    editor = RawLineEditor()

    # First Ctrl+C: sets alert, does NOT raise
    done = editor.handle_key(Key.CTRL_C)
    assert done is False
    assert editor.alert == "press ctrl + C again"

    # Second Ctrl+C within threshold: confirms exit with KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        editor.handle_key(Key.CTRL_C)

    # Reset behavior: first Ctrl+C sets alert, another key clears it
    editor = RawLineEditor()
    editor.handle_key(Key.CTRL_C)
    assert editor.alert == "press ctrl + C again"
    editor.handle_key("a")
    assert editor.alert is None
    assert editor.text == "a"

    # Empty buffer Ctrl+D raises EOFError
    editor_empty = RawLineEditor()
    with pytest.raises(EOFError):
        editor_empty.handle_key(Key.CTRL_D)

    # Non-empty buffer: Ctrl+D acts like Delete forward
    editor = RawLineEditor(initial_text="test")
    editor.handle_key(Key.HOME)
    editor.handle_key(Key.CTRL_D)
    assert editor.text == "est"


# ─── 4. CTRL+K AND CTRL+L DISPATCHING TESTS ─────────────────────────────────


def test_ctrl_k_command_palette_callback():
    """Verify pressing Ctrl+K executes on_ctrl_k callback without submitting line."""
    k_mock = MagicMock()
    editor = RawLineEditor(on_ctrl_k=k_mock)

    done = editor.handle_key(Key.CTRL_K)
    assert done is False
    k_mock.assert_called_once()


def test_ctrl_l_screen_clear_callback():
    """Verify pressing Ctrl+L executes on_ctrl_l callback without submitting line."""
    l_mock = MagicMock()
    editor = RawLineEditor(on_ctrl_l=l_mock)

    done = editor.handle_key(Key.CTRL_L)
    assert done is False
    l_mock.assert_called_once()


def test_editor_transition_callback():
    """Verify on_transition callback is notified when buffer goes from empty to non-empty."""
    transition_mock = MagicMock()
    editor = RawLineEditor(on_transition=transition_mock)

    # First character typed -> transition to True
    editor.handle_key("a")
    transition_mock.assert_called_with(True)

    # Second character typed -> no transition
    transition_mock.reset_mock()
    editor.handle_key("b")
    transition_mock.assert_not_called()

    # Backspace 'b' -> still has 'a', no transition
    editor.handle_key(Key.BACKSPACE)
    transition_mock.assert_not_called()

    # Backspace 'a' -> buffer emptied, transition to False
    editor.handle_key(Key.BACKSPACE)
    transition_mock.assert_called_with(False)


# ─── 5. RAW PROMPT INPUT END-TO-END SIMULATION ──────────────────────────────


def test_raw_prompt_input_key_stream_simulation():
    """Verify raw_prompt_input executes a stream of mock keystrokes and returns submitted text."""
    keys: Iterator[str] = iter(["s", "t", "a", "t", "u", "s", Key.ENTER])
    result = raw_prompt_input(width=80, key_stream=keys)
    assert result == "status"


def test_raw_prompt_input_with_backspace_and_unicode():
    """Verify raw_prompt_input handles editing and Unicode in simulated session."""
    keys: Iterator[str] = iter(["h", "e", "l", "p", Key.BACKSPACE, "l", "o", " ", "✦", Key.ENTER])
    result = raw_prompt_input(width=80, key_stream=keys)
    assert result == "hello ✦"


def test_raw_prompt_input_invokes_ctrl_k_and_ctrl_l():
    """Verify Ctrl+K and Ctrl+L can be invoked during a prompt session."""
    k_called = False
    l_called = False

    def on_k():
        nonlocal k_called
        k_called = True

    def on_l():
        nonlocal l_called
        l_called = True

    keys: Iterator[str] = iter([Key.CTRL_K, "o", "k", Key.CTRL_L, Key.ENTER])
    result = raw_prompt_input(width=80, key_stream=keys, on_ctrl_k=on_k, on_ctrl_l=on_l)
    assert result == "ok"
    assert k_called is True
    assert l_called is True


# ─── 6. TERMINAL STATE RESTORATION ──────────────────────────────────────────


def test_terminal_state_restorer_clean_exit():
    """Verify TerminalStateRestorer exits safely without crashing."""
    with TerminalStateRestorer():
        pass


# ─── 7. PAGE UP / PAGE DOWN CONVERSATION SCROLL BINDINGS ────────────────────


def test_page_up_page_down_callbacks_in_editor():
    """Verify pressing Page Up/Down executes on_page_up/on_page_down callbacks without submitting."""
    up_mock = MagicMock()
    down_mock = MagicMock()
    editor = RawLineEditor(on_page_up=up_mock, on_page_down=down_mock)

    done_up = editor.handle_key(Key.PAGE_UP)
    assert done_up is False
    up_mock.assert_called_once()

    done_down = editor.handle_key(Key.PAGE_DOWN)
    assert done_down is False
    down_mock.assert_called_once()


def test_raw_prompt_input_invokes_page_up_and_page_down():
    """Verify Page Up and Page Down can be invoked during a prompt session."""
    up_called = 0
    down_called = 0

    def on_up():
        nonlocal up_called
        up_called += 1

    def on_down():
        nonlocal down_called
        down_called += 1

    keys: Iterator[str] = iter([Key.PAGE_UP, "h", "i", Key.PAGE_DOWN, Key.ENTER])
    result = raw_prompt_input(
        width=80,
        key_stream=keys,
        on_page_up=on_up,
        on_page_down=on_down,
    )
    assert result == "hi"
    assert up_called == 1
    assert down_called == 1


def test_keyboard_decodes_page_up_and_page_down():
    """Verify raw key decoding for Page Up and Page Down on Windows and POSIX."""
    from cli.tui.keyboard import _read_raw_key_posix, _read_raw_key_windows
    from unittest.mock import patch

    # Windows: \xe0 followed by 'I' (Page Up) and 'Q' (Page Down)
    import sys
    import types

    fake_msvcrt = types.SimpleNamespace(getwch=lambda: None)
    with patch.dict(sys.modules, {"msvcrt": fake_msvcrt}):
        with patch("msvcrt.getwch", side_effect=["\xe0", "I"]):
            assert _read_raw_key_windows() == Key.PAGE_UP

        with patch("msvcrt.getwch", side_effect=["\xe0", "Q"]):
            assert _read_raw_key_windows() == Key.PAGE_DOWN

    # POSIX: \x1b followed by '[5~' (Page Up) and '[6~' (Page Down)
    with patch("os.read", side_effect=[b"\x1b", b"[5~"]):
        with patch("select.select", return_value=([0], [], [])):
            assert _read_raw_key_posix(fd=0) == Key.PAGE_UP

    with patch("os.read", side_effect=[b"\x1b", b"[6~"]):
        with patch("select.select", return_value=([0], [], [])):
            assert _read_raw_key_posix(fd=0) == Key.PAGE_DOWN


def test_debugkeys_logging_mode(tmp_path, monkeypatch):
    """Verify set_debug_keys enables logging to file without affecting editor input."""
    import cli.tui.keyboard as kb

    log_file = tmp_path / "test_keys.log"
    monkeypatch.setattr(kb, "DEBUG_LOG_FILE", str(log_file))
    kb.set_debug_keys(True)

    try:
        keys: Iterator[str] = iter(["a", Key.PAGE_UP, Key.ENTER])
        res = kb.raw_prompt_input(width=80, key_stream=keys)
        assert res == "a"
        assert log_file.exists()
        content = log_file.read_text(encoding="utf-8")
        assert "DEBUG KEYS LOGGING ENABLED" in content
        assert "PAGE_UP" in content
    finally:
        kb.set_debug_keys(False)


# ─── 8. MOUSE WHEEL SCROLL & SGR ESCAPE SEQUENCE TESTS ──────────────────────


def test_sgr_and_x10_mouse_wheel_parsing():
    """Verify SGR (<64 / <65) and X10 mouse sequences parse into MOUSE_WHEEL_UP/DOWN."""
    from cli.tui.keyboard import _parse_escape_sequence

    # SGR format: [<Cb;Cx;CyM (press) or [<Cb;Cx;Cym (release)
    # Button 64 = Wheel Up, 65 = Wheel Down
    assert _parse_escape_sequence("[<64;15;25M") == Key.MOUSE_WHEEL_UP
    assert _parse_escape_sequence("[<64;15;25m") == Key.MOUSE_WHEEL_UP
    assert _parse_escape_sequence("[<65;15;25M") == Key.MOUSE_WHEEL_DOWN
    assert _parse_escape_sequence("[<65;15;25m") == Key.MOUSE_WHEEL_DOWN

    # Non-wheel mouse clicks must NOT parse as wheel keys
    click_res = _parse_escape_sequence("[<0;15;25M")
    assert click_res == "<MOUSE_0_15_25_M>"
    assert click_res.startswith("<MOUSE_")

    # Legacy X10 format: [M<btn+32><col+32><row+32>
    x10_up = f"[M{chr(64 + 32)}{chr(10 + 32)}{chr(20 + 32)}"
    assert _parse_escape_sequence(x10_up) == Key.MOUSE_WHEEL_UP

    x10_down = f"[M{chr(65 + 32)}{chr(10 + 32)}{chr(20 + 32)}"
    assert _parse_escape_sequence(x10_down) == Key.MOUSE_WHEEL_DOWN

    x10_click = f"[M{chr(0 + 32)}{chr(10 + 32)}{chr(20 + 32)}"
    assert _parse_escape_sequence(x10_click) == "<MOUSE_X10_0_10_20>"


def test_mouse_wheel_callbacks_in_editor():
    """Verify mouse wheel events invoke on_wheel_up and on_wheel_down callbacks without submitting."""
    up_mock = MagicMock()
    down_mock = MagicMock()
    editor = RawLineEditor(on_wheel_up=up_mock, on_wheel_down=down_mock)

    done_up = editor.handle_key(Key.MOUSE_WHEEL_UP)
    assert done_up is False
    up_mock.assert_called_once()

    done_down = editor.handle_key(Key.MOUSE_WHEEL_DOWN)
    assert done_down is False
    down_mock.assert_called_once()


def test_mouse_wheel_fallback_to_page_callbacks():
    """Verify mouse wheel falls back to on_page_up/on_page_down if on_wheel_* not provided."""
    up_mock = MagicMock()
    down_mock = MagicMock()
    editor = RawLineEditor(on_page_up=up_mock, on_page_down=down_mock)

    editor.handle_key(Key.MOUSE_WHEEL_UP)
    up_mock.assert_called_once()

    editor.handle_key(Key.MOUSE_WHEEL_DOWN)
    down_mock.assert_called_once()


def test_non_wheel_mouse_events_filtered_from_buffer():
    """Verify mouse clicks and motion (<MOUSE_...) never leak characters into composer buffer."""
    editor = RawLineEditor()
    editor.insert_char("a")

    # Normal clicks and drag events must be silently swallowed
    assert editor.handle_key("<MOUSE_0_10_20_M>") is False
    assert editor.handle_key("<MOUSE_0_10_20_m>") is False
    assert editor.handle_key("<MOUSE_X10_0_10_20>") is False

    # Buffer must remain strictly "a"
    assert editor.text == "a"


def test_raw_prompt_input_mouse_wheel():
    """Verify raw_prompt_input forwards mouse wheel events to callbacks."""
    wheel_up_count = 0
    wheel_down_count = 0

    def on_wup():
        nonlocal wheel_up_count
        wheel_up_count += 1

    def on_wdown():
        nonlocal wheel_down_count
        wheel_down_count += 1

    keys: Iterator[str] = iter([Key.MOUSE_WHEEL_UP, "g", "o", Key.MOUSE_WHEEL_DOWN, Key.ENTER])
    result = raw_prompt_input(
        width=80,
        key_stream=keys,
        on_wheel_up=on_wup,
        on_wheel_down=on_wdown,
    )
    assert result == "go"
    assert wheel_up_count == 1
    assert wheel_down_count == 1


def test_terminal_state_restorer_disables_mouse():
    """Verify TerminalStateRestorer exits with mouse reporting disabled."""
    from cli.tui.keyboard import DISABLE_MOUSE_REPORTING_SEQ

    buf = io.StringIO()
    with patch("sys.stdout", buf):
        with TerminalStateRestorer():
            pass
    assert DISABLE_MOUSE_REPORTING_SEQ in buf.getvalue()


# ─── 9. WIN32 DIRECT INPUT RECORD READER TESTS (PHASE 1) ────────────────────


def _make_key_record(char: str = "\x00", vk: int = 0, down: bool = True, repeat: int = 1, ctrl_state: int = 0):
    from cli.tui.keyboard import INPUT_RECORD
    rec = INPUT_RECORD()
    rec.EventType = 0x0001
    rec.Event.KeyEvent.bKeyDown = 1 if down else 0
    rec.Event.KeyEvent.wRepeatCount = repeat
    rec.Event.KeyEvent.wVirtualKeyCode = vk
    rec.Event.KeyEvent.wVirtualScanCode = 0
    rec.Event.KeyEvent.UnicodeChar = char
    rec.Event.KeyEvent.dwControlKeyState = ctrl_state
    return rec


def _make_mouse_record(event_flags: int = 0, button_state: int = 0, x: int = 0, y: int = 0):
    from cli.tui.keyboard import INPUT_RECORD
    rec = INPUT_RECORD()
    rec.EventType = 0x0002
    rec.Event.MouseEvent.dwMousePosition.X = x
    rec.Event.MouseEvent.dwMousePosition.Y = y
    rec.Event.MouseEvent.dwButtonState = button_state
    rec.Event.MouseEvent.dwControlKeyState = 0
    rec.Event.MouseEvent.dwEventFlags = event_flags
    return rec


def test_win32_reader_mouse_wheel():
    """Verify Win32ConsoleReader parses MOUSE_WHEELED records into MOUSE_WHEEL_UP/DOWN and motion into drags."""
    from cli.tui.keyboard import Key, Win32ConsoleReader

    reader = Win32ConsoleReader(handle=1)

    # Mouse Wheel Up: dwEventFlags = 0x0004 (MOUSE_WHEELED), high word of dwButtonState = +120 (0x00780000)
    wheel_up_rec = _make_mouse_record(event_flags=0x0004, button_state=0x00780000)
    assert reader.parse_input_record(wheel_up_rec) == Key.MOUSE_WHEEL_UP

    # Mouse Wheel Down: dwEventFlags = 0x0004 (MOUSE_WHEELED), high word of dwButtonState = -120 (0xFF880000)
    wheel_down_rec = _make_mouse_record(event_flags=0x0004, button_state=0xFF880000)
    assert reader.parse_input_record(wheel_down_rec) == Key.MOUSE_WHEEL_DOWN

    # Non-wheel click event (left click = 1) -> must NOT parse as wheel key
    click_rec = _make_mouse_record(event_flags=0x0000, button_state=0x0001, x=10, y=5)
    parsed_click = reader.parse_input_record(click_rec)
    assert parsed_click == "<MOUSE_1_10_5>"
    assert parsed_click.startswith("<MOUSE_")

    # Left drag event (event_flags = 0x0001 MOUSE_MOVED, button_state = 0x0001) -> reports btn=32
    drag_rec = _make_mouse_record(event_flags=0x0001, button_state=0x0001, x=10, y=5)
    assert reader.parse_input_record(drag_rec) == "<MOUSE_32_10_5>"


def test_win32_reader_keyboard_events():
    """Verify Win32ConsoleReader parses standard key down, control keys (including Ctrl+O), and ignores key up."""
    from cli.tui.keyboard import Key, Win32ConsoleReader

    reader = Win32ConsoleReader(handle=1)

    # Standard keydown
    assert reader.parse_input_record(_make_key_record(char="a", vk=0x41, down=True)) == "a"

    # Key up (bKeyDown=False) must be ignored (returns None)
    assert reader.parse_input_record(_make_key_record(char="a", vk=0x41, down=False)) is None

    # Control keys with null UnicodeChar (common in ConHost / Windows Terminal)
    assert reader.parse_input_record(_make_key_record(char="\x00", vk=0x4F, ctrl_state=0x0008)) == Key.CTRL_O
    assert reader.parse_input_record(_make_key_record(char="\x00", vk=0x4B, ctrl_state=0x0008)) == Key.CTRL_K
    assert reader.parse_input_record(_make_key_record(char="\x00", vk=0x4C, ctrl_state=0x0008)) == Key.CTRL_L
    assert reader.parse_input_record(_make_key_record(char="\x00", vk=0x43, ctrl_state=0x0008)) == Key.CTRL_C
    assert reader.parse_input_record(_make_key_record(char="\x00", vk=0x44, ctrl_state=0x0008)) == Key.CTRL_D
    assert reader.parse_input_record(_make_key_record(char="\x00", vk=0x56, ctrl_state=0x0008)) == Key.CTRL_V

    # Control keys with letter or ASCII char
    assert reader.parse_input_record(_make_key_record(char="o", vk=0x4F, ctrl_state=0x0004)) == Key.CTRL_O
    assert reader.parse_input_record(_make_key_record(char=Key.CTRL_C, vk=0x43, down=True)) == Key.CTRL_C
    assert reader.parse_input_record(_make_key_record(char=Key.CTRL_K, vk=0x4B, down=True)) == Key.CTRL_K
    assert reader.parse_input_record(_make_key_record(char=Key.CTRL_L, vk=0x4C, down=True)) == Key.CTRL_L
    assert reader.parse_input_record(_make_key_record(char="\r", vk=0x0D, down=True)) == "\r"
    assert reader.parse_input_record(_make_key_record(char="\x08", vk=0x08, down=True)) == "\x08"


def test_win32_reader_virtual_keys():
    """Verify Win32ConsoleReader maps virtual key codes when UnicodeChar is null."""
    from cli.tui.keyboard import Key, Win32ConsoleReader

    reader = Win32ConsoleReader(handle=1)

    assert reader.parse_input_record(_make_key_record(char="\x00", vk=0x21)) == Key.PAGE_UP
    assert reader.parse_input_record(_make_key_record(char="\x00", vk=0x22)) == Key.PAGE_DOWN
    assert reader.parse_input_record(_make_key_record(char="\x00", vk=0x26)) == Key.UP
    assert reader.parse_input_record(_make_key_record(char="\x00", vk=0x28)) == Key.DOWN
    assert reader.parse_input_record(_make_key_record(char="\x00", vk=0x25)) == Key.LEFT
    assert reader.parse_input_record(_make_key_record(char="\x00", vk=0x27)) == Key.RIGHT
    assert reader.parse_input_record(_make_key_record(char="\x00", vk=0x24)) == Key.HOME
    assert reader.parse_input_record(_make_key_record(char="\x00", vk=0x23)) == Key.END
    assert reader.parse_input_record(_make_key_record(char="\x00", vk=0x2E)) == Key.DELETE


def test_win32_reader_unicode_surrogate_pairs():
    """Verify UTF-16 surrogate pairs split across two separate KEY_EVENT records combine into a single character."""
    from cli.tui.keyboard import Win32ConsoleReader

    reader = Win32ConsoleReader(handle=1)

    # Crab emoji: U+1F980 -> UTF-16 surrogate pair 0xD83E (high), 0xDD80 (low)
    high_rec = _make_key_record(char="\ud83e")
    low_rec = _make_key_record(char="\udd80")

    # Record 1 (high surrogate) must buffer and return None
    res1 = reader.parse_input_record(high_rec)
    assert res1 is None
    assert reader._surrogate_high == "\ud83e"

    # Record 2 (low surrogate) must combine with buffered high surrogate to yield the single full codepoint
    res2 = reader.parse_input_record(low_rec)
    assert res2 == "\U0001f980"
    assert ord(res2) == 0x1F980
    assert len(res2) == 1
    assert reader._surrogate_high is None

    # Incomplete surrogate followed by regular key must recover cleanly
    reader.parse_input_record(_make_key_record(char="\ud83e"))
    assert reader._surrogate_high == "\ud83e"
    regular = reader.parse_input_record(_make_key_record(char="b"))
    assert regular == "b"
    assert reader._surrogate_high is None


def test_win32_reader_repeat_count():
    """Verify wRepeatCount > 1 buffers repeated characters in pending queue."""
    from cli.tui.keyboard import Win32ConsoleReader

    reader = Win32ConsoleReader(handle=1)
    repeat_rec = _make_key_record(char="k", repeat=3)

    first = reader.parse_input_record(repeat_rec)
    assert first == "k"
    assert len(reader._pending_keys) == 2
    assert reader.read_key() == "k"
    assert reader.read_key() == "k"
    assert len(reader._pending_keys) == 0


def test_win32_reader_escape_sequences():
    """Verify Win32ConsoleReader buffers and decodes escape sequences from KEY_EVENT records."""
    import ctypes
    from cli.tui.keyboard import Key, Win32ConsoleReader, _parse_escape_sequence

    reader = Win32ConsoleReader(handle=1)

    def make_mocks(chars):
        char_list = list(chars)
        def _mock_events(h, cnt):
            cnt._obj.value = len(char_list)
            return 1

        def _mock_read(h, rec_ptr, length, count_ptr):
            if not char_list:
                count_ptr._obj.value = 0
                return 1
            c = char_list.pop(0)
            rec = rec_ptr._obj
            rec.EventType = 0x0001
            rec.Event.KeyEvent.bKeyDown = 1
            rec.Event.KeyEvent.UnicodeChar = c
            count_ptr._obj.value = 1
            return 1
        return _mock_events, _mock_read

    # 1. SGR Mouse Wheel Up: \x1b followed by [<64;10;20M
    mock_events, mock_read = make_mocks("[<64;10;20M")
    with patch("ctypes.WinDLL", create=True) as mock_dll:
        instance = mock_dll.return_value
        instance.GetNumberOfConsoleInputEvents.side_effect = mock_events
        instance.ReadConsoleInputW.side_effect = mock_read
        seq = reader._read_escape_sequence(h=1)
        assert seq == "[<64;10;20M"
        assert _parse_escape_sequence(seq) == Key.MOUSE_WHEEL_UP

    # 2. SGR Mouse Wheel Down: \x1b followed by [<65;10;20M
    mock_events, mock_read = make_mocks("[<65;10;20M")
    with patch("ctypes.WinDLL", create=True) as mock_dll:
        instance = mock_dll.return_value
        instance.GetNumberOfConsoleInputEvents.side_effect = mock_events
        instance.ReadConsoleInputW.side_effect = mock_read
        seq = reader._read_escape_sequence(h=1)
        assert seq == "[<65;10;20M"
        assert _parse_escape_sequence(seq) == Key.MOUSE_WHEEL_DOWN

    # 3. Arrow Up: \x1b followed by [A
    mock_events, mock_read = make_mocks("[A")
    with patch("ctypes.WinDLL", create=True) as mock_dll:
        instance = mock_dll.return_value
        instance.GetNumberOfConsoleInputEvents.side_effect = mock_events
        instance.ReadConsoleInputW.side_effect = mock_read
        seq = reader._read_escape_sequence(h=1)
        assert seq == "[A"
        assert _parse_escape_sequence(seq) == Key.UP

    # 4. Page Up: \x1b followed by [5~
    mock_events, mock_read = make_mocks("[5~")
    with patch("ctypes.WinDLL", create=True) as mock_dll:
        instance = mock_dll.return_value
        instance.GetNumberOfConsoleInputEvents.side_effect = mock_events
        instance.ReadConsoleInputW.side_effect = mock_read
        seq = reader._read_escape_sequence(h=1)
        assert seq == "[5~"
        assert _parse_escape_sequence(seq) == Key.PAGE_UP


def test_win32_reader_default_and_opt_in_flag():
    """Verify read_next_key defaults to Win32 reader on NT when console available, with graceful fallback and opt-out."""
    import os
    from unittest.mock import MagicMock, patch
    from cli.tui.keyboard import read_next_key

    with patch("os.name", "nt"):
        # 1. Default on interactive console: calls _read_raw_key_windows_v2
        with patch.dict(os.environ, {}, clear=True), \
             patch("cli.tui.keyboard._win32_reader._get_input_handle", return_value=123), \
             patch("ctypes.WinDLL", create=True) as mock_windll, \
             patch("cli.tui.keyboard._read_raw_key_windows_v2", return_value="v2_key") as mock_v2, \
             patch("cli.tui.keyboard._read_raw_key_windows", return_value="legacy_key") as mock_legacy:
            mock_windll.return_value.GetConsoleMode.return_value = 1
            assert read_next_key() == "v2_key"
            mock_v2.assert_called_once()
            mock_legacy.assert_not_called()

        # 2. Explicit opt-out: STACKMIND_WIN32_INPUT=0 forces legacy msvcrt reader
        with patch.dict(os.environ, {"STACKMIND_WIN32_INPUT": "0"}), \
             patch("cli.tui.keyboard._read_raw_key_windows_v2", return_value="v2_key") as mock_v2, \
             patch("cli.tui.keyboard._read_raw_key_windows", return_value="legacy_key") as mock_legacy:
            assert read_next_key() == "legacy_key"
            mock_legacy.assert_called_once()
            mock_v2.assert_not_called()

        # 3. Fallback when console handle unavailable: calls _read_raw_key_windows
        with patch.dict(os.environ, {}, clear=True), \
             patch("cli.tui.keyboard._win32_reader._get_input_handle", return_value=None), \
             patch("cli.tui.keyboard._read_raw_key_windows_v2", return_value="v2_key") as mock_v2, \
             patch("cli.tui.keyboard._read_raw_key_windows", return_value="legacy_key") as mock_legacy:
            assert read_next_key() == "legacy_key"
            mock_legacy.assert_called_once()
            mock_v2.assert_not_called()

        # 4. Explicit opt-in: STACKMIND_WIN32_INPUT=1 calls _read_raw_key_windows_v2
        with patch.dict(os.environ, {"STACKMIND_WIN32_INPUT": "1"}), \
             patch("cli.tui.keyboard._read_raw_key_windows_v2", return_value="v2_key") as mock_v2, \
             patch("cli.tui.keyboard._read_raw_key_windows", return_value="legacy_key") as mock_legacy:
            assert read_next_key() == "v2_key"
            mock_v2.assert_called_once()
            mock_legacy.assert_not_called()


# ─── 8. RESPONSIVE INPUT FIELD & VIEWPORT SCROLLING TESTS ───────────────────


def test_raw_line_editor_text_wrapping_no_ellipsis():
    """Verify RawLineEditor wraps lines without '...' ellipsis when text exceeds inner width."""
    # prompt_prefix "│ > " (4 chars visible), right_border " │" (2 chars visible)
    # width=20 -> wrap_width = 14
    editor = RawLineEditor(
        prompt_prefix="│ > ",
        width=20,
        right_border=" │",
    )

    out = io.StringIO()
    # 1. Type short text that fits
    for ch in "short":
        editor.handle_key(ch)
    editor.redraw_line(out=out)
    output = out.getvalue()
    assert "│ > short" in output
    assert output.endswith(" │\x1b[10G")
    assert editor.displayed_cursor == 5
    assert _compute_cursor_col(editor) == 4 + 5 + 1

    # 2. Type text that exceeds inner_available (14 chars)
    # Total typed: "short text that is very long" (28 chars)
    for ch in " text that is very long":
        editor.handle_key(ch)

    out = io.StringIO()
    editor.redraw_line(out=out)
    output = out.getvalue()
    # Text must wrap across visual lines instead of displaying "..."
    assert "..." not in output
    v_lines, _, c_line, c_col = editor._get_visual_lines()
    assert len(v_lines) == 3
    assert v_lines[0] == "short text "
    assert v_lines[1] == "that is very "
    assert v_lines[2] == "long"
    assert c_line == 2

    # 3. Press HOME key: moves cursor to 0, start of first visual line
    editor.handle_key(Key.HOME)
    out = io.StringIO()
    editor.redraw_line(out=out)
    output = out.getvalue()
    assert editor.cursor == 0
    assert editor.displayed_cursor == 0
    assert "..." not in output
    assert "short text " in output

    # 4. Press END key: moves cursor back to end of buffer
    editor.handle_key(Key.END)
    out = io.StringIO()
    editor.redraw_line(out=out)
    output = out.getvalue()
    assert editor.cursor == len(editor.buffer)
    assert "..." not in output
    assert "long" in output


def test_raw_line_editor_narrow_width_graceful_clamping():
    """Verify RawLineEditor handles very narrow widths (<= 6 chars) without throwing."""
    # width=6, prefix "│ > "(4), right " │"(2) -> inner_available = 0
    editor = RawLineEditor(
        prompt_prefix="│ > ",
        width=6,
        right_border=" │",
    )
    for ch in "abcde":
        editor.handle_key(ch)
    out = io.StringIO()
    editor.redraw_line(out=out)
    # Must not raise exception
    assert editor.displayed_cursor >= 0


def test_composer_top_border_responsive_widths():
    """Verify render_composer_top_border gracefully degrades shortcuts and preserves exact width."""
    # Test across a wide range of terminal widths
    test_widths = [20, 30, 45, 60, 80, 120]
    for w in test_widths:
        border_empty = render_composer_top_border_str(width=w, has_content=False)
        assert len(border_empty) == w, f"Border length {len(border_empty)} != {w} at width {w}"

        border_active = render_composer_top_border_str(width=w, has_content=True)
        assert len(border_active) == w, f"Border length {len(border_active)} != {w} at width {w}"

    # At 80 columns: full shortcuts fit
    b80 = render_composer_top_border_str(width=80, shortcuts="Ctrl+K commands | Ctrl+L clear | PgUp/PgDn scroll")
    assert "Ctrl+K commands | Ctrl+L clear" in b80

    # At 40 columns: shortcuts gracefully degrade or drop to preserve border
    b40 = render_composer_top_border_str(width=40, shortcuts="Ctrl+K commands | Ctrl+L clear | PgUp/PgDn scroll")
    assert len(b40) == 40
    assert b40.startswith("╭")
    assert b40.endswith("╮")


def test_composer_box_responsive_content_and_shortcuts():
    """Verify render_composer_box preserves user content while responsively adjusting shortcuts."""
    # Narrow width (50 cols): short content keeps commands
    box_50 = render_composer_box_str(width=50, content="hi", shortcuts="Ctrl+K commands | Ctrl+L clear | PgUp/PgDn scroll")
    assert "hi" in box_50
    assert "Ctrl+K commands | Ctrl+L clear" in box_50

    # 40 cols with longer text: degrades to minimal shortcuts
    box_40 = render_composer_box_str(width=40, content="def compute():", shortcuts="Ctrl+K commands | Ctrl+L clear | PgUp/PgDn scroll")
    assert "def compute():" in box_40
    assert "Ctrl+K | Ctrl+L" in box_40

    # 80 cols: long content stays intact without premature truncation
    func_text = "def calculate_statistics(data, threshold=10):"
    box_long = render_composer_box_str(width=80, content=func_text)
    assert "calculate_statistics" in box_long


# ─── 8. AUTOFILL DROPDOWN MENU FOR ':' TESTS ─────────────────────────────────


def test_dropdown_activation_on_colon():
    """Verify typing ':' activates the command autofill dropdown with :resume at the top."""
    editor = RawLineEditor()
    editor.handle_key(":")
    assert editor.dropdown_active is True
    assert len(editor.dropdown_matches) == len(DEFAULT_COMMANDS)
    assert editor.dropdown_matches[0][0] == ":resume"
    assert editor.dropdown_index == 0


def test_dropdown_arrow_navigation():
    """Verify Arrow Down/Up navigates through dropdown commands."""
    editor = RawLineEditor()
    editor.handle_key(":")

    # Initial selection: 0 (:resume)
    assert editor.dropdown_index == 0
    # Down arrow -> 1 (:status)
    editor.handle_key(Key.DOWN)
    assert editor.dropdown_index == 1
    assert editor.dropdown_matches[1][0] == ":status"

    # Down arrow -> 2 (:plan)
    editor.handle_key(Key.DOWN)
    assert editor.dropdown_index == 2
    assert editor.dropdown_matches[2][0] == ":plan"

    # Up arrow -> back to 1 (:status)
    editor.handle_key(Key.UP)
    assert editor.dropdown_index == 1

    # Up arrow -> back to 0 (:resume)
    editor.handle_key(Key.UP)
    assert editor.dropdown_index == 0

    # Up arrow wraps to last item
    editor.handle_key(Key.UP)
    assert editor.dropdown_index == len(editor.dropdown_matches) - 1


def test_dropdown_enter_selection():
    """Verify Enter on selected command autofills and submits immediate commands or prepares args."""
    # 1. Immediate command (:resume)
    editor = RawLineEditor()
    editor.handle_key(":")
    assert editor.dropdown_index == 0
    submitted = editor.handle_key(Key.ENTER)
    assert submitted is True
    assert editor.text == ":resume"
    assert editor.dropdown_active is False

    # 2. Command with args (:goal)
    editor2 = RawLineEditor()
    editor2.handle_key(":")
    editor2.handle_key("g")  # filters to :goal
    assert editor2.dropdown_matches[0][0] == ":goal"
    submitted2 = editor2.handle_key(Key.ENTER)
    assert submitted2 is False  # allows user to type goal argument
    assert editor2.text == ":goal "
    assert editor2.dropdown_active is False


def test_dropdown_tab_selection():
    """Verify Tab autofills the highlighted command without immediate submission."""
    editor = RawLineEditor()
    editor.handle_key(":")
    editor.handle_key("w")  # matches :wo
    assert [m[0] for m in editor.dropdown_matches] == [":wo"]
    submitted = editor.handle_key(Key.TAB)
    assert submitted is False
    assert editor.text == ":wo"
    assert editor.dropdown_active is False


def test_dropdown_filtering():
    """Verify dropdown filters dynamically as user types prefix."""
    editor = RawLineEditor()
    editor.handle_key(":")
    editor.handle_key("p")
    matches = [m[0] for m in editor.dropdown_matches]
    assert ":plan" in matches
    assert ":pause" in matches
    assert ":resume" not in matches

    # Down arrow moves to :pause
    editor.handle_key(Key.DOWN)
    assert editor.dropdown_matches[editor.dropdown_index][0] == ":pause"
    submitted = editor.handle_key(Key.ENTER)
    assert submitted is True
    assert editor.text == ":pause"


def test_dropdown_dismiss_escape():
    """Verify Escape dismisses the dropdown without altering text."""
    editor = RawLineEditor()
    editor.handle_key(":")
    assert editor.dropdown_active is True
    editor.handle_key(Key.ESCAPE)
    assert editor.dropdown_active is False
    assert editor.text == ":"


def test_dropdown_backspace():
    """Verify Backspace closing the ':' prefix deactivates the dropdown."""
    editor = RawLineEditor()
    editor.handle_key(":")
    assert editor.dropdown_active is True
    editor.handle_key(Key.BACKSPACE)
    assert editor.dropdown_active is False
    assert editor.text == ""


def test_raw_prompt_input_autofill_simulation():
    """Verify raw_prompt_input works end-to-end with simulated key stream for ':' autofill."""
    # 1. Type ':' and press Enter -> selects default top choice ':resume'
    keys1 = iter([":", Key.ENTER])
    res1 = raw_prompt_input(width=80, key_stream=keys1)
    assert res1 == ":resume"

    # 2. Type ':', press Down, press Enter -> selects ':status'
    keys2 = iter([":", Key.DOWN, Key.ENTER])
    res2 = raw_prompt_input(width=80, key_stream=keys2)
    assert res2 == ":status"

    # 3. Type ':w' and press Enter -> selects ':wo'
    keys3 = iter([":", "w", Key.ENTER])
    res3 = raw_prompt_input(width=80, key_stream=keys3)
    assert res3 == ":wo"


def test_format_dropdown_lines_structure():
    """Verify format_dropdown_lines produces valid bordered boxes with selection markers."""
    lines = format_dropdown_lines(DEFAULT_COMMANDS, selected_index=0, width=80)
    assert len(lines) >= 3
    # Top border
    assert "Commands" in lines[0]
    # Selected first item has '> '
    assert "> " in lines[1]
    assert ":resume" in lines[1]
    # Second item has no selection marker
    assert "  " in lines[2]
    assert ":status" in lines[2]
    # Bottom border has pagination info
    assert f"(1/{len(DEFAULT_COMMANDS)})" in lines[-1]


def test_format_dropdown_lines_stretches_flexible_width():
    """Verify dropdown stretches wide and flexible matching composer width."""
    import re

    ansi_re = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")
    for w in (60, 80, 100, 120, 140, 160):
        lines = format_dropdown_lines(DEFAULT_COMMANDS, selected_index=0, width=w)
        assert len(lines) >= 3
        for line in lines:
            assert len(ansi_re.sub("", line)) == w


def test_dropdown_height_shrink_clears_excess_top_lines():
    """Verify typing prefix that narrows command matches clears excess top lines from taller dropdown."""
    import io
    import re

    out = io.StringIO()
    test_commands = [
        (":plan", "desc", False),
        (":pause", "desc", False),
        (":providers", "desc", False),
        (":projects", "desc", False),
        (":status", "desc", False),
        (":resume", "desc", False),
        (":wo", "desc", False),
    ]
    editor = RawLineEditor(width=80, out=out, commands=test_commands)

    # 1. Type ':' (many matches -> max_visible 6 items -> 8 total lines)
    editor.handle_key(":")
    editor.redraw_line()
    assert editor._last_dropdown_lines_count == 8

    # 2. Type 'p' (matches: :plan, :pause, :providers, :projects -> 4 items -> 6 total lines)
    out.seek(0)
    out.truncate(0)
    editor.handle_key("p")
    editor.redraw_line()
    step_p = out.getvalue()
    assert editor._last_dropdown_lines_count == 6
    # Must have moved up to row of old 8-line dropdown (8 + 1 border = 9)
    assert "\x1b[9A" in step_p
    # Must have cleared the 2 excess lines (8 - 6 = 2) with \x1b[2K
    assert len(re.findall(r"\x1b\[2K", step_p)) == 2

    # 3. Type 'l' (matches: :plan -> 1 item -> 3 total lines)
    out.seek(0)
    out.truncate(0)
    editor.handle_key("l")
    editor.redraw_line()
    step_pl = out.getvalue()
    assert editor._last_dropdown_lines_count == 3
    # Must have moved up to row of old 6-line dropdown (6 + 1 border = 7)
    assert "\x1b[7A" in step_pl
    # Must have cleared the 3 excess lines (6 - 3 = 3) with \x1b[2K
    assert len(re.findall(r"\x1b\[2K", step_pl)) == 3


def test_dropdown_height_shrink_clears_excess_top_lines_with_state():
    """Verify typing prefix that narrows command matches clears excess top lines in full-screen state mode."""
    import io
    import re
    from cli.tui.state import AutonomousDeliveryState

    out = io.StringIO()
    state = AutonomousDeliveryState()
    test_commands = [
        (":plan", "desc", False),
        (":pause", "desc", False),
        (":providers", "desc", False),
        (":projects", "desc", False),
        (":status", "desc", False),
        (":resume", "desc", False),
        (":wo", "desc", False),
    ]
    editor = RawLineEditor(width=80, out=out, state=state, commands=test_commands)

    # 1. Type ':' (many matches -> max_visible 6 items -> 8 total lines)
    editor.handle_key(":")
    editor.redraw_line()
    assert editor._last_dropdown_lines_count == 8

    # 2. Type 'p' (matches: :plan, :pause, :providers, :projects -> 4 items -> 6 total lines)
    out.seek(0)
    out.truncate(0)
    editor.handle_key("p")
    editor.redraw_line()
    step_p = out.getvalue()
    assert editor._last_dropdown_lines_count == 6
    # In state mode (c_row=22, top_border_row=21), excess rows are 21-8=13 and 21-7=14 (2 excess lines)
    assert "\x1b[13;1H\x1b[2K" in step_p
    assert "\x1b[14;1H\x1b[2K" in step_p

    # 3. Type 'l' (matches: :plan -> 1 item -> 3 total lines)
    out.seek(0)
    out.truncate(0)
    editor.handle_key("l")
    editor.redraw_line()
    step_pl = out.getvalue()
    assert editor._last_dropdown_lines_count == 3
    # 6 -> 3 total lines (excess lines 15, 16, 17)
    assert "\x1b[15;1H\x1b[2K" in step_pl
    assert "\x1b[16;1H\x1b[2K" in step_pl
    assert "\x1b[17;1H\x1b[2K" in step_pl


def test_dropdown_height_shrink_triggers_clear_callback_with_state():
    """Verify on_clear_dropdown is called on dropdown shrink in full-screen state mode."""
    import io
    from cli.tui.state import AutonomousDeliveryState

    out = io.StringIO()
    state = AutonomousDeliveryState()
    clears = []

    def mock_clear(target=None):
        clears.append(True)
        return True

    editor = RawLineEditor(
        width=80, out=out, state=state, on_clear_dropdown=mock_clear
    )

    editor.handle_key(":")
    editor.redraw_line()
    assert editor._last_dropdown_lines_count == 8

    editor.handle_key("p")
    editor.redraw_line()
    assert editor._last_dropdown_lines_count == 8  # 6 matches for :p still 8 lines

    # Typing 'r' narrows to 3 matches (:provider, :providers, :projects) -> 5 lines
    editor.handle_key("r")
    editor.redraw_line()
    assert editor._last_dropdown_lines_count == 5
    assert len(clears) == 1


def test_dropdown_dismiss_clears_all_lines():
    """Verify Escape dismisses dropdown and clears all active dropdown lines."""
    import io
    import re

    out = io.StringIO()
    editor = RawLineEditor(width=80, out=out)

    editor.handle_key(":")
    editor.redraw_line()
    assert editor._last_dropdown_lines_count == 8

    out.seek(0)
    out.truncate(0)
    editor.handle_key(Key.ESCAPE)
    editor.redraw_line()
    step_esc = out.getvalue()
    assert editor._last_dropdown_lines_count == 0
    # Must have cleared all 8 lines with \x1b[2K
    assert len(re.findall(r"\x1b\[2K", step_esc)) == 8


def test_render_composer_bottom_border_with_alert():
    """Verify render_composer_bottom_border embeds alert text on the border."""
    from cli.tui.terminal import render_composer_bottom_border_str

    border_no_alert = render_composer_bottom_border_str(width=80, alert=None)
    assert "press ctrl + C again" not in border_no_alert

    border_with_alert = render_composer_bottom_border_str(width=80, alert="press ctrl + C again")
    assert "press ctrl + C again" in border_with_alert
    assert "╰─" in border_with_alert
    assert "─╯" in border_with_alert


def test_raw_line_editor_redraw_renders_bottom_border_alert():
    """Verify RawLineEditor redraws bottom border with alert on Ctrl+C."""
    import io

    out = io.StringIO()
    renderer_called_with = []

    def mock_border_renderer(alert_text):
        renderer_called_with.append(alert_text)
        return f"╰─ [{alert_text}] ─╯" if alert_text else "╰──────╯"

    editor = RawLineEditor(
        width=80,
        out=out,
        bottom_border_renderer=mock_border_renderer,
    )

    # First Ctrl+C
    done = editor.handle_key(Key.CTRL_C)
    assert done is False
    assert editor.alert == "press ctrl + C again"

    editor.redraw_line()
    output = out.getvalue()
    assert "\x1b[s\x1b[1B\r╰─ [press ctrl + C again] ─╯\x1b[u" in output
    assert "press ctrl + C again" in renderer_called_with


def test_raw_prompt_input_ctrl_c_double_press_and_alert():
    """Verify raw_prompt_input alerts on first Ctrl+C and exits on second Ctrl+C."""
    alerts = []
    keys = iter([Key.CTRL_C, Key.CTRL_C])

    with pytest.raises(KeyboardInterrupt):
        raw_prompt_input(
            width=80,
            key_stream=keys,
            on_alert=lambda a: alerts.append(a),
        )

    assert "press ctrl + C again" in alerts


def test_raw_prompt_input_ctrl_c_alert_reset_on_typing():
    """Verify typing any key after first Ctrl+C resets alert and proceeds with input."""
    alerts = []
    keys = iter([Key.CTRL_C, "h", "e", "l", "l", "o", Key.ENTER])

    result = raw_prompt_input(
        width=80,
        key_stream=keys,
        on_alert=lambda a: alerts.append(a),
    )

    assert result == "hello"
    assert "press ctrl + C again" in alerts
    # Last alert notification was None (cleared)
    assert alerts[-1] is None


def test_raw_prompt_input_async_keyboard_interrupt_double_press():
    """Verify raw_prompt_input catches OS-level KeyboardInterrupt and requires a second press to exit."""
    alerts = []

    def failing_stream():
        # First press: simulates OS signal KeyboardInterrupt
        yield from ()
        raise KeyboardInterrupt()

    class SignalKeyStream:
        def __init__(self):
            self.calls = 0

        def __iter__(self):
            return self

        def __next__(self):
            self.calls += 1
            if self.calls == 1:
                raise KeyboardInterrupt()
            elif self.calls == 2:
                raise KeyboardInterrupt()
            return Key.ENTER

    key_stream = SignalKeyStream()

    with pytest.raises(KeyboardInterrupt):
        raw_prompt_input(
            width=80,
            key_stream=key_stream,
            on_alert=lambda a: alerts.append(a),
        )

    # First KeyboardInterrupt caught and set alert; second confirmed exit
    assert key_stream.calls == 2
    assert "press ctrl + C again" in alerts


def test_raw_prompt_input_async_keyboard_interrupt_reset_on_typing():
    """Verify first OS-level KeyboardInterrupt warns, then typing characters succeeds."""
    alerts = []

    class SignalThenTypeStream:
        def __init__(self):
            self.calls = 0
            self.chars = ["a", "b", Key.ENTER]

        def __iter__(self):
            return self

        def __next__(self):
            self.calls += 1
            if self.calls == 1:
                # First press: raises KeyboardInterrupt (warning)
                raise KeyboardInterrupt()
            # Followed by normal typing
            return self.chars.pop(0)

    key_stream = SignalThenTypeStream()

    result = raw_prompt_input(
        width=80,
        key_stream=key_stream,
        on_alert=lambda a: alerts.append(a),
    )

    assert result == "ab"
    assert "press ctrl + C again" in alerts
    assert alerts[-1] is None


def test_two_tier_retry_and_attempt_state():
    """Verify AutonomousDeliveryState two-tier attempt and retry counting logic."""
    from cli.tui.state import AutonomousDeliveryState

    state = AutonomousDeliveryState()
    assert state.attempt_count == 0
    assert state.max_attempts == 10
    assert state.retry_count == 0
    assert state.max_retries == 10
    assert state.retry_status_display is None

    # Step through 9 attempts: retry_count remains 0
    for i in range(1, 10):
        disp = state.record_attempt()
        assert state.attempt_count == i
        assert state.retry_count == 0
        assert disp == f"({i}/10 Attempt . 0/10 Retry)"

    # 10th attempt: attempts exhausted -> counts as 1/10 Retry
    disp10 = state.record_attempt()
    assert state.attempt_count == 10
    assert state.retry_count == 1
    assert disp10 == "(10/10 Attempt . 1/10 Retry)"
    assert state.retry_status_display == "(10/10 Attempt . 1/10 Retry)"

    # 11th attempt: resets attempt to 1 for the next retry round
    disp11 = state.record_attempt()
    assert state.attempt_count == 1
    assert state.retry_count == 1
    assert disp11 == "(1/10 Attempt . 1/10 Retry)"

    # Reset
    state.reset_attempts_and_retries()
    assert state.attempt_count == 0
    assert state.retry_count == 0
    assert state.retry_status_display is None


def test_composer_border_renders_retry_status_top_right():
    """Verify composer box and top border render (10/10 Attempt . 1/10 Retry) on top-right."""
    status_str = "(10/10 Attempt . 1/10 Retry)"

    # 1. Box with retry_status only
    box_out = render_composer_box_str(width=70, retry_status=status_str)
    top_line = box_out.splitlines()[0]
    assert status_str in top_line
    # Top-right positioning: status appears in the right half of the line
    assert top_line.rfind(status_str) > len(top_line) // 2

    # 2. Box with both working status (left) and retry_status (right)
    box_working = render_composer_box_str(width=80, title="Working...", retry_status=status_str)
    working_top = box_working.splitlines()[0]
    assert "Working..." in working_top
    assert status_str in working_top
    assert working_top.find("Working...") < working_top.find(status_str)

    # 3. Interactive top border
    border_out = render_composer_top_border_str(width=70, retry_status=status_str)
    assert status_str in border_out
    assert border_out.rfind(status_str) > len(border_out) // 2


def test_layout_workspace_and_process_event_retry_display():
    """Verify process_event updates retry status and layout reflects it in composer."""
    from cli.tui.layout import render_full_screen_workspace
    from cli.tui.state import AutonomousDeliveryState

    state = AutonomousDeliveryState()
    # Ingest event with attempt/retry payload
    state.process_event({
        "name": "turn.started",
        "payload": {
            "work_order_id": "WO-001",
            "attempt": 10,
            "max_attempts": 10,
            "retry": 1,
            "max_retries": 10,
        },
    })
    assert state.retry_status_display == "(10/10 Attempt . 1/10 Retry)"

    session = {"session_id": "sess-1", "agent": "claude", "state": "RUNNING"}
    rendered = render_full_screen_workspace(session, state, width=80, height=24)
    assert "(10/10 Attempt . 1/10 Retry)" in rendered


def test_composer_box_preserves_working_status_when_retry_status_present_in_narrow_width():
    """Verify Working... status is NEVER dropped even when retry_status is present and width is tight."""
    from cli.tui.terminal import render_composer_box_str

    working = "Working... [12.4s] (1.2k tokens)"
    retry = "(2/10 Attempt . 0/10 Retry)"

    # At 80 columns: both visible
    out_80 = render_composer_box_str(width=80, title=working, retry_status=retry)
    top_80 = out_80.splitlines()[0]
    assert "Working... [12.4s]" in top_80
    assert "2/10" in top_80

    # At 55 columns (narrow split panel): working is preserved, retry is compacted or dropped
    out_55 = render_composer_box_str(width=55, title=working, retry_status=retry)
    top_55 = out_55.splitlines()[0]
    assert "Working... [12.4s]" in top_55

    # At 40 columns (very narrow): working is preserved (truncated if needed)
    out_40 = render_composer_box_str(width=40, title=working, retry_status=retry)
    top_40 = out_40.splitlines()[0]
    assert "Working..." in top_40


def test_agent_spawned_preserves_configured_model_and_backend():
    """Verify event.agentSpawned does not wipe out configured provider/model with [Codex]."""
    from cli.tui.state import AutonomousDeliveryState, RoleStatus

    state = AutonomousDeliveryState()
    state.roles["Backend"] = RoleStatus("Backend", backend="ollama", model="gemma4:31b-cloud")

    # Ingest agentSpawned without backend
    state.process_event({
        "name": "event.agentSpawned",
        "payload": {
            "role": "Backend",
            "agent_id": "agent-backend-1",
            "work_order_id": "WO-002",
        },
    })

    assert state.roles["Backend"].backend == "ollama"
    assert state.roles["Backend"].model == "gemma4:31b-cloud"


def test_agent_action_renders_role_badge_never_bare_agent():
    """Verify TurnAction for agent resolves role and renders badge, never bare ● Agent."""
    from cli.tui.chat import render_actions_group_str
    from cli.tui.state import ActionsGroup, TurnAction

    # 1. Action with explicit role
    act1 = TurnAction("h1", "Agent", status="RUNNING", tool_name="harness.run_once", role="Backend")
    act1.sub_actions = [TurnAction("s1", "Read", status="COMPLETED", tool_name="read_file", target="file.py")]
    group1 = ActionsGroup(actions=[act1])
    out1 = render_actions_group_str(group1, width=80)
    assert "● Agent(Backend)" in out1 or "● Agent (Backend)" in out1

    # 2. Action without explicit role falls back to Worker
    act2 = TurnAction("h2", "Agent", status="RUNNING", tool_name="harness.run_once")
    act2.sub_actions = [TurnAction("s2", "Read", status="COMPLETED", tool_name="read_file", target="file.py")]
    group2 = ActionsGroup(actions=[act2])
    out2 = render_actions_group_str(group2, width=80)
    assert "● Agent(Worker)" in out2 or "● Agent (Worker)" in out2
    assert "● Agent (ctrl+o to expand)" not in out2


def test_raw_line_editor_with_state_anchors_cursor_absolutely_and_never_emits_newline_on_enter():
    """Verify RawLineEditor with state uses absolute cursor row anchoring and raw_prompt_input never emits newline on Enter in full screen."""
    import io
    from cli.tui.keyboard import RawLineEditor, raw_prompt_input, Key
    from cli.tui.state import AutonomousDeliveryState

    state = AutonomousDeliveryState()
    buf = io.StringIO()
    editor = RawLineEditor(width=80, height=24, initial_text="test", state=state, out=buf)
    editor.redraw_line()
    out = buf.getvalue()

    # Must anchor to absolute line c_row=22, column 1 first, then cursor at col 9
    assert "\x1b[22;1H" in out
    assert "\x1b[22;9H" in out

    # Test bottom border alert anchoring directly to c_row + 1 (23) and back to (22, 9)
    buf.seek(0)
    buf.truncate(0)
    editor.bottom_border_renderer = lambda alert, atts=None: f"╰─ [{alert}] ─╯"
    editor.alert = "press ctrl + C again"
    editor._update_bottom_border(buf, 9, force=True)
    b_out = buf.getvalue()
    assert "\x1b[23;1H" in b_out
    assert "╰─ [press ctrl + C again] ─╯" in b_out
    assert "\x1b[22;9H" in b_out

    # Test raw_prompt_input with state does NOT emit \n on Enter
    key_stream = iter([Key.ENTER])
    captured_stdout = io.StringIO()
    import sys
    orig_stdout = sys.stdout
    sys.stdout = captured_stdout
    try:
        res = raw_prompt_input(width=80, height=24, state=state, key_stream=key_stream, initial_text="hello")
    finally:
        sys.stdout = orig_stdout
    assert res == "hello"
    assert "\n" not in captured_stdout.getvalue()


def test_ctrl_u_clears_buffer():
    """Verify Key.CTRL_U clears the editor buffer and resets cursor position."""
    import io
    from cli.tui.keyboard import Key, RawLineEditor

    buf = io.StringIO()
    editor = RawLineEditor(width=80, initial_text="some corrupted ^[[<35;175;51M input", out=buf)
    assert len(editor.buffer) > 0
    assert editor.cursor > 0

    editor.handle_key(Key.CTRL_U)
    assert editor.buffer == []
    assert editor.cursor == 0
    assert editor.text == ""













