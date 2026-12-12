"""Phase 5 Prompt Framing: Per-Call Cryptographic Nonce Delimiters & Safe Verdict Quoting.

Provides defense-in-depth framing for untrusted inter-agent text (work-order
descriptions, inbox briefs, QA verdict prose) without rejecting valid QA quotes
that contain control-like substrings.
"""

from __future__ import annotations

import re
import secrets
from typing import Any

_CONTROL_LIKE_RE = re.compile(
    r"(?:<\s*/?\s*(?:system|assistant|developer|tool_call)\s*>|<<<|>>>|\bHarnessDecision\b|\b(?:STATUS|VERDICT)\s*:\s*PASS\b)",
    re.IGNORECASE,
)


def sanitize_untrusted_text(text: Any) -> str:
    """Neutralize outer nonce delimiter markers and strip NULs inside untrusted text."""
    s = str(text or "").replace("\x00", "")
    return s.replace("<<<", "[[[").replace(">>>", "]]]")


def frame_untrusted_payload(
    label: str,
    text: Any,
    *,
    nonce: str | None = None,
    max_chars: int = 8000,
) -> str:
    """Wrap untrusted inter-agent text in fresh per-call cryptographic nonce delimiters."""
    clean_label = re.sub(r"[^A-Za-z0-9_]+", "_", str(label or "DATA").strip()).strip("_").upper() or "DATA"
    tok = nonce if (isinstance(nonce, str) and re.fullmatch(r"[0-9a-fA-F]{12,64}", nonce)) else secrets.token_hex(12)

    body = sanitize_untrusted_text(text)
    limit = max(64, int(max_chars))
    if len(body) > limit:
        suffix = f" ... [truncated {len(body) - limit} chars]"
        keep = max(16, limit - len(suffix))
        body = body[:keep] + suffix

    return (
        f"<<<UNTRUSTED_DATA:{clean_label}:{tok}>>>\n"
        f"{body}\n"
        f"<<<END_UNTRUSTED_DATA:{clean_label}:{tok}>>>"
    )


def quote_and_cap_verdict_prose(
    text: Any,
    *,
    max_chars: int = 4000,
    nonce: str | None = None,
) -> dict[str, Any]:
    """Quote and length-cap QA verdict prose containing arbitrary tool/test output without false rejection."""
    raw = str(text or "")
    tok = nonce if (isinstance(nonce, str) and re.fullmatch(r"[0-9a-fA-F]{12,64}", nonce)) else secrets.token_hex(12)
    contains_control = bool(_CONTROL_LIKE_RE.search(raw))
    truncated = len(raw) > max(64, int(max_chars))
    quoted = frame_untrusted_payload(
        "QA_VERDICT_PROSE",
        raw,
        nonce=tok,
        max_chars=max_chars,
    )
    return {
        "quoted": quoted,
        "truncated": truncated,
        "nonce": tok,
        "contains_control_like_tokens": contains_control,
    }


__all__ = [
    "frame_untrusted_payload",
    "quote_and_cap_verdict_prose",
    "sanitize_untrusted_text",
]
