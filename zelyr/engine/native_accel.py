"""Optional Rust-accelerated hot paths with pure-Python fallbacks.

When the compiled ``zelyr_native`` PyO3 extension is installed, these helpers
delegate to native Rust implementations. Otherwise, they fall back cleanly to
equivalent pure-Python implementations with zero external dependencies.
"""

from __future__ import annotations

import hashlib
import re

try:  # pragma: no cover - exercised only when maturin wheel is installed
    import zelyr_native as _native

    HAS_RUST_ACCEL = True
except ImportError:  # pragma: no cover - pure-Python fallback is default in dev/CI
    _native = None
    HAS_RUST_ACCEL = False

_FLAG_SECRET_RE = re.compile(
    r"(--(?:password|token|secret|api-key|apikey)\s+)(\S+)",
    re.IGNORECASE,
)
_FLAG_EQ_SECRET_RE = re.compile(
    r"(--(?:password|token|secret|api-key|apikey)=)(\S+)",
    re.IGNORECASE,
)
_ASSIGN_SECRET_RE = re.compile(
    r"\b(PASSWORD|TOKEN|SECRET|API_KEY)=([^\s\"']+|\"[^\"]*\"|'[^']*')",
    re.IGNORECASE,
)
_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ESC_SINGLE_RE = re.compile(r"\x1b[A-Za-z0-9=>]")
_TOKEN_RE = re.compile(r"[a-z0-9]+")


def redact_secret_text(text: str) -> str:
    """Redact common secret flags and assignments from text."""
    if HAS_RUST_ACCEL and _native is not None:
        return str(_native.redact_secret_text(text))
    redacted = _FLAG_SECRET_RE.sub(r"\1[REDACTED]", text)
    redacted = _FLAG_EQ_SECRET_RE.sub(r"\1[REDACTED]", redacted)
    redacted = _ASSIGN_SECRET_RE.sub(r"\1=[REDACTED]", redacted)
    return redacted


def strip_ansi_sequences(text: str) -> str:
    """Strip VT100/ANSI CSI and OSC escape sequences from terminal text."""
    if HAS_RUST_ACCEL and _native is not None:
        return str(_native.strip_ansi_sequences(text))
    cleaned = _OSC_RE.sub("", text)
    cleaned = _CSI_RE.sub("", cleaned)
    cleaned = _ESC_SINGLE_RE.sub("", cleaned)
    return cleaned


def score_skill_match(query: str, name: str, description: str, body: str) -> int:
    """Score a SKILL.md playbook against a query using deterministic token overlap."""
    if HAS_RUST_ACCEL and _native is not None:
        return int(_native.score_skill_match(query, name, description, body))
    query_tokens = {tok for tok in _TOKEN_RE.findall(query.lower()) if len(tok) >= 2}
    if not query_tokens:
        return 0
    name_tokens = set(_TOKEN_RE.findall(name.lower()))
    desc_tokens = set(_TOKEN_RE.findall(description.lower()))
    body_tokens = set(_TOKEN_RE.findall(body.lower()))
    score = 0
    for tok in query_tokens:
        if tok in name_tokens:
            score += 5
        if tok in desc_tokens:
            score += 3
        if tok in body_tokens:
            score += 1
    return score


def kv_prefix_hash(prefix: str) -> str:
    """Return the 12-char SHA-256 hex digest for KV-cache prefix stability checks."""
    if HAS_RUST_ACCEL and _native is not None:
        return str(_native.kv_prefix_hash(prefix))
    if not prefix:
        return ""
    return hashlib.sha256(prefix.encode("utf-8")).hexdigest()[:12]


__all__ = [
    "HAS_RUST_ACCEL",
    "kv_prefix_hash",
    "redact_secret_text",
    "score_skill_match",
    "strip_ansi_sequences",
]
