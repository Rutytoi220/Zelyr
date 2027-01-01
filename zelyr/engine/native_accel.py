"""Optional Rust-accelerated hot paths with pure-Python fallbacks.

When the compiled ``zelyr_native`` PyO3 extension is installed, these helpers
delegate to native Rust implementations. Otherwise, they fall back cleanly to
equivalent pure-Python implementations with zero external dependencies.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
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


def is_path_within_root(candidate_path: str, allowed_root: str) -> bool:
    """Return True iff candidate_path resolves strictly inside allowed_root."""
    if HAS_RUST_ACCEL and _native is not None:
        return bool(_native.is_path_within_root(candidate_path, allowed_root))
    cand_raw = str(candidate_path or "").strip()
    root_raw = str(allowed_root or "").strip()
    if not cand_raw or not root_raw or "\x00" in cand_raw or "\x00" in root_raw:
        return False
    try:
        cand = Path(cand_raw).resolve()
        root = Path(root_raw).resolve()
        return cand.is_relative_to(root)
    except OSError:
        return False


def rank_text_snippets(
    query: str,
    entries: list[tuple[str, str, str, str]],
    limit: int = 10,
) -> list[tuple[int, str, str, str, str]]:
    """Rank (source_type, title, path, content) entries by token overlap."""
    if HAS_RUST_ACCEL and _native is not None:
        return [
            (int(s), str(src), str(t), str(p), str(c))
            for s, src, t, p, c in _native.rank_text_snippets(query, entries, max(1, int(limit)))
        ]
    q_words = [w for w in str(query or "").strip().lower().split() if w]
    if not q_words or limit <= 0:
        return []
    phrase = " ".join(q_words)
    priority = {"memory": 0, "skill": 1, "session": 2}
    scored: list[tuple[int, str, str, str, str]] = []
    for source_type, title, path, content in entries:
        title_low = str(title or "").lower()
        content_low = str(content or "").lower()
        content_overlap = sum(1 for w in q_words if w in content_low)
        title_overlap = sum(1 for w in q_words if w in title_low)
        if content_overlap == 0 and title_overlap == 0:
            continue
        score = content_overlap * 4 + title_overlap * 6
        if phrase and phrase in content_low:
            score += 10
        if phrase and phrase in title_low:
            score += 8
        if score > 0:
            scored.append((score, str(source_type), str(title), str(path), str(content)))
    scored.sort(
        key=lambda item: (
            -item[0],
            priority.get(item[1].lower(), 9),
            item[2].lower(),
            item[3].lower(),
        )
    )
    return scored[: max(1, int(limit))]


def audit_command_safety(command: str) -> tuple[bool, str]:
    """Audit raw shell/PTY commands for catastrophic destructive patterns."""
    if HAS_RUST_ACCEL and _native is not None:
        safe, reason = _native.audit_command_safety(command)
        return bool(safe), str(reason)

    trimmed = str(command or "").strip()
    if not trimmed:
        return True, "ok"

    compact = "".join(trimmed.split())
    if ":(){:|:&};:" in compact or "(){:|:&};:" in compact:
        return False, "blocked shell fork bomb pattern"

    if re.search(
        r"\b(?:curl|wget)\b[^|]*\|\s*(?:sudo\s+)?(?:/[^\s]+/)?(?:sh|bash|zsh|dash|ksh)\b",
        trimmed,
        re.IGNORECASE,
    ):
        return False, "blocked remote pipe-to-shell execution (curl/wget | sh/bash)"

    if re.search(r">\s*/dev/(?:sd|nvme|hd|vd)\S*", trimmed, re.IGNORECASE):
        return False, "blocked raw block-device redirection target"

    for seg in re.split(r"[;\n]|&&|\|\||\|", trimmed):
        tokens = seg.strip().split()
        if not tokens:
            continue
        idx = 1 if tokens[0] in ("sudo", "env") and len(tokens) > 1 else 0
        bin_base = tokens[idx].rsplit("/", 1)[-1]
        rest = tokens[idx + 1 :]

        if bin_base.startswith("mkfs"):
            return False, "blocked filesystem formatter command (mkfs)"
        if bin_base == "dd" and any(arg.lower().startswith("if=") for arg in rest):
            return False, "blocked raw disk copy command (dd if=)"
        if bin_base == "rm":
            has_r = False
            has_f = False
            targets: list[str] = []
            for arg in rest:
                if arg == "--recursive":
                    has_r = True
                elif arg == "--force":
                    has_f = True
                elif arg.startswith("-") and arg not in ("-", "--") and not arg.startswith("--"):
                    has_r = has_r or ("r" in arg[1:] or "R" in arg[1:])
                    has_f = has_f or ("f" in arg[1:])
                elif arg != "--":
                    targets.append(arg.strip().strip("'\""))
            if has_r and has_f:
                for tgt in targets:
                    if tgt in ("/", "/*", "~", "~/", "$HOME", "${HOME}", "$HOME/", "${HOME}/") or (
                        tgt == ".."
                        or tgt.startswith("../")
                        or "/../" in tgt
                        or tgt.endswith("/..")
                        or tgt.startswith("..\\")
                        or "\\..\\" in tgt
                    ):
                        return (
                            False,
                            "blocked destructive recursive forced rm targeting root/home/traversal",
                        )
        if bin_base == "chmod":
            has_r = any(a == "--recursive" or (a.startswith("-") and "R" in a[1:]) for a in rest)
            has_777 = any(a in ("777", "0777") for a in rest)
            targets_root = any(a in ("/", "/*") for a in rest)
            if has_r and has_777 and targets_root:
                return False, "blocked recursive root permission wipe (chmod -R 777 /)"

    return True, "ok"


__all__ = [
    "HAS_RUST_ACCEL",
    "audit_command_safety",
    "is_path_within_root",
    "kv_prefix_hash",
    "rank_text_snippets",
    "redact_secret_text",
    "score_skill_match",
    "strip_ansi_sequences",
]
