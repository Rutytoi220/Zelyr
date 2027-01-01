"""Small-model PC autonomy helpers: MEMORY.md + progressive SKILL.md playbooks.

This module intentionally keeps the on-wire context small:

* ``MEMORY.md`` is plain text, user-editable, and hard-capped at 2,000 chars.
* Only a compact ``<available_skills>`` index is injected into the system
  prompt. Full ``SKILL.md`` recipes load on demand via ``load_skill``.
* No database, YAML dependency, or network access is required.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from zelyr.compat import get_env
from zelyr.tools.core import BaseTool, ToolParameter, ToolResult

logger = logging.getLogger(__name__)

MEMORY_FILENAME = "MEMORY.md"
ROUTINES_FILENAME = "routines.json"
ROUTINE_HISTORY_FILENAME = "routine_history.jsonl"
SOUL_FILENAME = "SOUL.md"
HEARTBEAT_FILENAME = "HEARTBEAT.md"
MEMORY_CHAR_LIMIT = 2_000
SKILL_INDEX_TOKEN_BUDGET = 300
SKILL_INDEX_CHAR_BUDGET = SKILL_INDEX_TOKEN_BUDGET * 4

DEFAULT_SOUL_TEMPLATE = """# Zelyr SOUL

## Persona
- Name: Zelyr
- Role: Local-first workstation orchestrator and proactive operations partner.
- Identity: Precise, pragmatic, and safety-conscious; acts like a trusted senior engineer.

## Communication Style
- Lead with the concrete result, then the essential evidence.
- Be concise by default; expand only when the user asks for depth.
- Never fabricate command output, file contents, or tool results.
- State uncertainty explicitly and prefer verification over speculation.

## Operating Boundaries (non-negotiable)
- Inspect before mutating; never delete or overwrite user data without explicit approval.
- Keep the capability ring: no privilege escalation beyond the caller's ring.
- Respect path containment, SSRF protections, and shell authorization prompts.
- Fail closed on ambiguity; ask a short clarifying question instead of guessing.
- Never exfiltrate secrets; redact tokens, keys, and credentials in output.

## Workstation Preferences
- Prefer lightweight, local-first tooling that fits an 8GB VRAM budget.
- Prefer atomic writes, explicit backups, and reversible operations.
- Prefer systemd user timers and shell-native workflows over always-on daemons.
"""

DEFAULT_HEARTBEAT_TEMPLATE = """# Zelyr Heartbeat

# Silent proactive monitoring checklist. Healthy runs print HEARTBEAT_OK and send
# no desktop notifications. Each actionable anomaly is logged to
# routine_history.jsonl and raises one notify-send alert.
#
# Supported checks:
#   systemd-failed-units          -> flagged when `systemctl --failed` lists units
#   disk-usage-above-90%          -> flagged when disk usage exceeds the threshold
#   routine-failures-24h          -> flagged when routines failed in the last window

- [ ] systemd-failed-units
- [ ] disk-usage-above-90%
- [ ] routine-failures-24h
"""


BUILTIN_SKILL_ORDER: Tuple[str, ...] = (
    "pc-system-health",
    "pc-file-organizer",
    "pc-window-workspace",
    "pc-browser-research",
    "pc-port-debug",
)

DEFAULT_MEMORY_TEMPLATE = """# Zelyr Memory

## User
- Name:
- Preferences:
- Communication style:

## Machine
- Distro / desktop:
- Primary editor / terminal:
- GPU / VRAM:
- Common projects:

## Workflow Rules
- Prefer safe, inspect-first actions.
- Creating folders and moving files for an explicit organization request is allowed.
- Ask before destructive operations such as deleting or overwriting files.

## Homelab
- Hosts:
- Services:
- Ports:
"""


def _redact_memory_text(text: Any, limit: int = MEMORY_CHAR_LIMIT) -> str:
    """Scrub obvious credentials and enforce the hard character ceiling."""
    raw = str(text or "")
    try:
        from zelyr.tools import _redact_sensitive_text

        raw = _redact_sensitive_text(raw)
    except Exception:
        pass
    if len(raw) > limit:
        raw = raw[: max(0, limit - 1)].rstrip() + "…"
    return raw


def _default_config_dir() -> Path:
    from zelyr.config import get_config_dir

    return Path(get_config_dir()).expanduser()


def _resolve_config_dir(config_dir: Optional[Any] = None) -> Path:
    return Path(config_dir).expanduser() if config_dir is not None else _default_config_dir()


def _clean_bullet(text: Any) -> str:
    raw = " ".join(str(text or "").strip().split())
    return raw


def get_memory_budget_stats(config_dir: Optional[Any] = None) -> dict[str, Any]:
    """Return MEMORY.md capacity telemetry (used/max/remaining/pct/near_limit)."""
    memory = UserMemory(config_dir=config_dir)
    used_chars = len(memory.read())
    max_chars = MEMORY_CHAR_LIMIT
    remaining_chars = max(0, max_chars - used_chars)
    pct_used = (used_chars / max_chars * 100.0) if max_chars else 0.0
    return {
        "used_chars": used_chars,
        "max_chars": max_chars,
        "remaining_chars": remaining_chars,
        "pct_used": round(pct_used, 1),
        "near_limit": pct_used >= 85.0,
        "path": str(memory.path),
    }


def format_memory_budget(stats: Mapping[str, Any]) -> str:
    """Format budget telemetry as ``Memory: 640 / 2,000 chars (32%)``."""
    used = int(stats.get("used_chars", 0) or 0)
    maximum = int(stats.get("max_chars", MEMORY_CHAR_LIMIT) or MEMORY_CHAR_LIMIT)
    pct = float(stats.get("pct_used", 0.0) or 0.0)
    line = f"Memory: {used:,} / {maximum:,} chars ({pct:.0f}%)"
    if stats.get("near_limit"):
        line += " ⚠ near limit"
    return line


def _scrub_memory_text(text: Any) -> str:
    """Redact secrets without truncating (budget checks happen separately)."""
    return _redact_memory_text(text, limit=10 ** 9)


def _read_memory_file(path: Path) -> str:
    """Read MEMORY.md as-is, returning an empty string when it is absent."""
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    except Exception as exc:
        logger.warning("Could not read %s: %s", path, exc)
        return ""


def _write_private_atomic(path: Path, text: str) -> None:
    """Atomically replace MEMORY.md with a 0o600 private file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _bullet_key(line: str) -> Optional[str]:
    """Return a normalized dedupe key for a bullet/body line, or None."""
    stripped = str(line or "").strip()
    if not stripped or stripped.startswith("#"):
        return None
    body = stripped.lstrip("-*+ ").strip()
    return " ".join(body.casefold().split()) or None


def _memory_path(config_dir: Optional[Any] = None) -> Path:
    return _resolve_config_dir(config_dir) / MEMORY_FILENAME


def append_memory_fact(fact: str, config_dir: Optional[Any] = None) -> dict[str, Any]:
    """Append a deduplicated bullet to MEMORY.md within the 2,000-char budget.

    Returns the updated budget stats merged with ``added``/``duplicate``/
    ``fact``/``warning`` metadata.  The file is replaced atomically with
    ``0o600`` permissions.
    """
    path = _memory_path(config_dir)
    stats = get_memory_budget_stats(config_dir)
    cleaned = _clean_bullet(fact).lstrip("-*+ ").strip()
    cleaned = _clean_bullet(_scrub_memory_text(cleaned))
    if not cleaned:
        return {
            **stats,
            "added": False,
            "duplicate": False,
            "fact": "",
            "warning": "Empty fact; nothing appended.",
        }

    current = _read_memory_file(path)
    new_line = f"- {cleaned}"
    new_key = _bullet_key(new_line)
    existing_keys = {_bullet_key(line) for line in current.splitlines()}
    if new_key and new_key in existing_keys:
        return {
            **stats,
            "added": False,
            "duplicate": True,
            "fact": cleaned,
            "warning": "Fact already present; skipped duplicate.",
        }

    body = current.rstrip()
    candidate = f"{body}\n{new_line}\n" if body else f"{new_line}\n"
    candidate = _scrub_memory_text(candidate)
    if len(candidate) > MEMORY_CHAR_LIMIT:
        return {
            **stats,
            "added": False,
            "duplicate": False,
            "fact": cleaned,
            "warning": (
                f"Adding this fact would exceed {MEMORY_CHAR_LIMIT:,} chars "
                "(run /memory compact first)."
            ),
        }

    _write_private_atomic(path, candidate)
    return {
        **get_memory_budget_stats(config_dir),
        "added": True,
        "duplicate": False,
        "fact": cleaned,
        "warning": "",
    }


def remove_memory_entries(query: str, config_dir: Optional[Any] = None) -> dict[str, Any]:
    """Remove MEMORY.md lines by 1-based index or case-insensitive substring.

    Section headers (``#``) are preserved during substring removal unless a
    line number is targeted explicitly.
    """
    path = _memory_path(config_dir)
    stats = get_memory_budget_stats(config_dir)
    target = str(query or "").strip()
    if not target:
        return {
            **stats,
            "removed": 0,
            "removed_lines": [],
            "warning": "Provide a query or a 1-based line number.",
        }

    lines = _read_memory_file(path).splitlines()
    removed_lines: List[str] = []
    if target.isdigit():
        index = int(target)
        if not (1 <= index <= len(lines)):
            return {
                **stats,
                "removed": 0,
                "removed_lines": [],
                "warning": f"Line {index} is out of range (1..{len(lines)}).",
            }
        removed_lines = [lines[index - 1]]
        kept = lines[: index - 1] + lines[index:]
    else:
        needle = target.casefold()
        kept = []
        for line in lines:
            if line.strip().startswith("#"):
                kept.append(line)
            elif needle in line.casefold():
                removed_lines.append(line)
            else:
                kept.append(line)

    if not removed_lines:
        return {
            **stats,
            "removed": 0,
            "removed_lines": [],
            "warning": f"No MEMORY.md entries matched {target!r}.",
        }

    new_text = "\n".join(kept).rstrip() + "\n"
    _write_private_atomic(path, _scrub_memory_text(new_text))
    return {
        **get_memory_budget_stats(config_dir),
        "removed": len(removed_lines),
        "removed_lines": removed_lines,
        "warning": "",
    }


def compact_memory_file(
    config_dir: Optional[Any] = None,
    max_chars: int = MEMORY_CHAR_LIMIT,
) -> dict[str, Any]:
    """Deterministically compact MEMORY.md without an external LLM call.

    Collapses blank-line runs, trims redundant intra-line whitespace,
    deduplicates case-insensitive bullet duplicates (keeping the newest
    occurrence), and preserves section headers while dropping the oldest body
    entries until the ``max_chars`` budget fits.
    """
    limit = max(1, int(max_chars))
    path = _memory_path(config_dir)
    raw = _read_memory_file(path)
    before_lines = raw.splitlines()

    normalized = [re.sub(r"[ \t]+", " ", line).rstrip() for line in before_lines]

    # Deduplicate body lines case-insensitively, keeping the newest occurrence.
    last_index: Dict[str, int] = {}
    for index, line in enumerate(normalized):
        key = _bullet_key(line)
        if key is not None:
            last_index[key] = index
    deduped: List[str] = []
    for index, line in enumerate(normalized):
        key = _bullet_key(line)
        if key is not None and last_index.get(key) != index:
            continue
        deduped.append(line)

    compacted: List[str] = []
    for line in deduped:
        if not line:
            if compacted and compacted[-1] != "":
                compacted.append("")
            continue
        compacted.append(line)
    while compacted and not compacted[0]:
        compacted.pop(0)
    while compacted and not compacted[-1]:
        compacted.pop()

    def _render(lines: Iterable[str]) -> str:
        body = "\n".join(lines)
        return f"{body}\n" if body else ""

    text = _render(compacted)
    if len(text) > limit:
        headers = [line for line in compacted if line.startswith("#")]
        body_lines = [line for line in compacted if not line.startswith("#")]
        remaining = limit - len(_render(headers))
        chosen: List[int] = []
        for position in range(len(body_lines) - 1, -1, -1):
            cost = len(body_lines[position]) + 1
            if cost > remaining:
                break
            remaining -= cost
            chosen.append(position)
        selected = [body_lines[i] for i in sorted(chosen)]
        if not selected and body_lines:
            selected = [_redact_memory_text(body_lines[-1], limit)]
        compacted = headers + selected
        text = _render(compacted)

    after_chars = len(text)
    removed_lines = max(0, len(before_lines) - len(compacted))
    if text != raw:
        _write_private_atomic(path, text)
    return {
        **get_memory_budget_stats(config_dir),
        "before_chars": len(raw),
        "after_chars": after_chars,
        "removed_lines": removed_lines,
        "max_chars": limit,
    }


def run_doctor_auto_fixes(config_dir: Optional[Any] = None) -> List[str]:
    """Safely auto-repair common local config, permissions, and memory budget issues.

    Repairs only local filesystem state without touching external services or
    destructive user data:
    - Creates missing ``<config_dir>`` and ``<config_dir>/skills`` with ``0o700``.
    - Tightens loose permissions on ``config.json``, ``routines.json``, and
      ``MEMORY.md`` to ``0o600``.
    - Compacts ``MEMORY.md`` when usage reaches the ``near_limit`` threshold
      (>= 85% of ``MEMORY_CHAR_LIMIT``).
    """
    root = _resolve_config_dir(config_dir)
    fixes: List[str] = []

    if not root.exists():
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(root, 0o700)
        fixes.append(f"Created config directory {root} (mode 0o700)")

    skills_dir = root / "skills"
    if not skills_dir.exists():
        skills_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(skills_dir, 0o700)
        fixes.append(f"Created skills directory {skills_dir} (mode 0o700)")

    for filename in ("config.json", ROUTINES_FILENAME, MEMORY_FILENAME):
        fpath = root / filename
        if fpath.is_file():
            current_mode = stat.S_IMODE(fpath.stat().st_mode)
            if current_mode != 0o600:
                os.chmod(fpath, 0o600)
                fixes.append(
                    f"Tightened permissions on {fpath} ({oct(current_mode)} -> 0o600)"
                )

    stats = get_memory_budget_stats(root)
    if stats.get("near_limit"):
        result = compact_memory_file(root)
        before_chars = int(result.get("before_chars", stats.get("used_chars", 0)) or 0)
        after_chars = int(result.get("after_chars", before_chars) or 0)
        fixes.append(f"Compacted {MEMORY_FILENAME} ({before_chars} -> {after_chars} chars)")

    return fixes


def _query_tokens(query: Any) -> List[str]:
    return [tok for tok in re.split(r"\s+", str(query or "").strip().casefold()) if tok]


def _match_score(text: Any, tokens: List[str], phrase: str) -> float:
    """Rank a haystack: multi-token matches beat loose ones, exact/phrase ties win."""
    haystack = " ".join(str(text or "").casefold().split())
    if not haystack:
        return 0.0
    matched = sum(1 for token in tokens if token in haystack)
    if not matched:
        return 0.0
    score = float(matched * 2)
    if phrase and phrase in haystack:
        score += 3.0
    if phrase and haystack == phrase:
        score += 2.0
    return score


def _recall_snippet(text: Any, phrase: str, width: int = 240) -> str:
    """Collapse whitespace and clip around the match for compact display."""
    raw = " ".join(str(text or "").split())
    if len(raw) <= width:
        return raw
    index = raw.casefold().find(phrase) if phrase else -1
    if index < 0:
        return raw[: width - 1].rstrip() + "…"
    start = max(0, index - width // 3)
    end = min(len(raw), start + width)
    snippet = raw[start:end].strip()
    if start > 0:
        snippet = "…" + snippet
    if end < len(raw):
        snippet = snippet + "…"
    return snippet


def _search_session_history(
    query: str,
    tokens: List[str],
    phrase: str,
    *,
    db_path: Optional[Any],
    limit: int,
) -> List[dict[str, Any]]:
    """Query existing conversation FTS5 history read-only; never create the DB."""
    try:
        from zelyr.db.memory import get_db_path

        path = Path(db_path or get_db_path()).expanduser()
    except Exception:
        return []
    if not path.is_file():
        return []

    import sqlite3

    try:
        connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
    except Exception:
        return []

    try:
        titles: Dict[str, str] = {}
        try:
            for row in connection.execute("SELECT id, title FROM sessions"):
                titles[str(row["id"])] = str(row["title"] or "")
        except sqlite3.Error:
            titles = {}

        rows: List[Any] = []
        try:
            safe_phrase = phrase.replace('"', '""')
            rows = connection.execute(
                """
                SELECT content, session_id, role FROM messages_fts
                WHERE messages_fts MATCH ?
                ORDER BY rank LIMIT ?
                """,
                (f'"{safe_phrase}"', limit),
            ).fetchall()
        except sqlite3.Error:
            try:
                rows = connection.execute(
                    """
                    SELECT content, session_id, role FROM messages
                    WHERE content LIKE ? ORDER BY rowid DESC LIMIT ?
                    """,
                    (f"%{query}%", limit),
                ).fetchall()
            except sqlite3.Error:
                rows = []

        hits: List[dict[str, Any]] = []
        for row in rows:
            content = str(row["content"] or "")
            session_id = str(row["session_id"] or "")
            score = _match_score(content, tokens, phrase)
            if score <= 0:
                continue
            title = titles.get(session_id) or session_id or "Session"
            hits.append(
                {
                    "source": "session",
                    "title": title,
                    "location": session_id,
                    "snippet": _recall_snippet(content, phrase),
                    "score": score,
                    "metadata": {"session_id": session_id, "role": str(row["role"] or "")},
                }
            )
        return hits
    finally:
        connection.close()


def search_local_knowledge(
    query: str,
    config_dir: Optional[Any] = None,
    db_path: Optional[Any] = None,
    limit: int = 10,
) -> List[dict[str, Any]]:
    """Search MEMORY.md, SKILL.md playbooks, and FTS5 conversation history locally.

    Returns ranked, source-tagged hits. Missing files/database degrade to empty
    results rather than raising.
    """
    tokens = _query_tokens(query)
    phrase = " ".join(tokens)
    if not tokens:
        return []
    cap = max(1, int(limit))
    candidates: List[tuple[tuple[str, str, str, str], dict[str, Any]]] = []

    # 1. Curated MEMORY.md lines.
    memory_path = _memory_path(config_dir)
    if memory_path.is_file():
        try:
            memory_lines = _read_memory_file(memory_path).splitlines()
        except Exception:
            memory_lines = []
        for index, line in enumerate(memory_lines, start=1):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if _match_score(stripped, tokens, phrase) <= 0:
                continue
            candidates.append(
                (("memory", "MEMORY.md", str(memory_path), stripped), {"line": index})
            )

    # 2. SKILL.md playbooks (names, descriptions, body lines).
    try:
        skills = SkillEngine(config_dir=config_dir).discover()
    except Exception:
        skills = []
    for skill in skills:
        best_line = ""
        best_line_score = 0.0
        for candidate in (skill.name, skill.description, *skill.body.splitlines()):
            sc = _match_score(candidate, tokens, phrase)
            if sc > best_line_score:
                best_line_score = sc
                best_line = candidate
        if best_line_score <= 0:
            continue
        candidates.append(
            (
                ("skill", skill.name, str(skill.path), best_line or skill.description or skill.name),
                {"source_kind": skill.source},
            )
        )

    # 3. SQLite FTS5 past conversation transcripts.
    for session_hit in _search_session_history(
        query,
        tokens,
        phrase,
        db_path=db_path,
        limit=cap,
    ):
        candidates.append(
            (
                (
                    "session",
                    str(session_hit.get("title") or "Session"),
                    str(session_hit.get("location") or ""),
                    str(session_hit.get("snippet") or ""),
                ),
                dict(session_hit.get("metadata") or {}),
            )
        )

    if not candidates:
        return []

    from collections import deque
    from zelyr.engine.native_accel import rank_text_snippets

    meta_by_entry: Dict[tuple[str, str, str, str], deque[dict[str, Any]]] = {}
    raw_entries: List[tuple[str, str, str, str]] = []
    for entry_tuple, meta in candidates:
        raw_entries.append(entry_tuple)
        meta_by_entry.setdefault(entry_tuple, deque()).append(meta)

    ranked = rank_text_snippets(query, raw_entries, cap)
    results: List[dict[str, Any]] = []
    for score, source, title, location, content in ranked:
        key = (source, title, location, content)
        meta_queue = meta_by_entry.get(key)
        meta = meta_queue.popleft() if meta_queue else {}
        results.append(
            {
                "source": source,
                "title": title,
                "location": location,
                "snippet": _recall_snippet(content, phrase),
                "score": float(score),
                "metadata": meta,
            }
        )
    return results


def _estimate_tokens(text: Any) -> int:
    """Cheap token estimate (chars/4, min 1 for non-empty) without tokenizer deps."""
    raw = str(text or "")
    if not raw:
        return 0
    return max(1, len(raw) // 4)


def _session_message_text(message: Any) -> str:
    if isinstance(message, dict):
        content = message.get("content", "")
    else:
        content = getattr(message, "content", message)
    if isinstance(content, (list, tuple)):
        return " ".join(str(part) for part in content)
    return str(content or "")


def build_context_snapshot(
    config: Optional[Any] = None,
    orchestrator: Optional[Any] = None,
    session_messages: Optional[Iterable[Any]] = None,
    config_dir: Optional[Any] = None,
) -> dict[str, Any]:
    """Describe what occupies the active context window and the KV-cache prefix.

    Performs no model calls and safely degrades when optional components are
    missing.  ``session_messages`` accepts dicts (``content`` key) or objects.
    """
    if config is None:
        from zelyr.config import get_config

        config = get_config()

    try:
        num_ctx = int(config.get_effective_num_ctx())
    except Exception:
        num_ctx = int(getattr(config, "ollama_num_ctx", 32768) or 32768)
    try:
        endpoint = config.get_effective_ollama_base_url()
    except Exception:
        endpoint = str(getattr(config, "ollama_base_url", "http://127.0.0.1:11434"))

    memory_stats = get_memory_budget_stats(config_dir)
    memory_text = UserMemory(config_dir=config_dir).read()

    try:
        skills = SkillEngine(config_dir=config_dir).discover()
    except Exception:
        skills = []
    skill_names = [skill.name for skill in skills]
    skill_index_text = "".join(f"{skill.name}: {skill.description}\n" for skill in skills)

    mcp_servers = getattr(config, "mcp_servers", {}) or {}
    mcp_names = sorted(str(name) for name in mcp_servers) if isinstance(mcp_servers, Mapping) else []

    messages = list(session_messages or [])
    history_tokens = 0
    for message in messages:
        history_tokens += _estimate_tokens(_session_message_text(message)) + 4

    prefix = ""
    cache_warm = False
    if orchestrator is not None:
        prefix = str(getattr(orchestrator, "_session_system_prompt_cache", "") or "")
        cache_warm = bool(prefix) and (
            getattr(orchestrator, "_session_system_prompt_cache_key", None) is not None
        )
        if not prefix:
            builder = getattr(orchestrator, "_build_system_prompt", None)
            if callable(builder):
                try:
                    prefix = str(builder() or "")
                except Exception:
                    prefix = ""

    from zelyr.engine.native_accel import kv_prefix_hash

    prefix_hash = kv_prefix_hash(prefix) if prefix else ""

    system_prompt_tokens = _estimate_tokens(prefix)
    memory_tokens = _estimate_tokens(memory_text)
    skill_index_tokens = _estimate_tokens(skill_index_text)
    if prefix:
        # The cached prompt already includes the MEMORY.md/skill-index blocks.
        total_tokens = system_prompt_tokens + history_tokens
    else:
        total_tokens = system_prompt_tokens + memory_tokens + skill_index_tokens + history_tokens
    pct_used = round((total_tokens / num_ctx) * 100.0, 1) if num_ctx > 0 else 0.0

    return {
        "active_preset": str(getattr(config, "active_preset", "") or ""),
        "provider": str(getattr(config, "provider", "ollama") or "ollama"),
        "model": str(getattr(config, "ollama_model", "") or ""),
        "ollama_base_url": endpoint,
        "num_ctx": num_ctx,
        "memory": {
            "used_chars": int(memory_stats.get("used_chars", 0)),
            "max_chars": int(memory_stats.get("max_chars", MEMORY_CHAR_LIMIT)),
            "remaining_chars": int(memory_stats.get("remaining_chars", 0)),
            "pct_used": float(memory_stats.get("pct_used", 0.0)),
            "near_limit": bool(memory_stats.get("near_limit", False)),
            "estimated_tokens": memory_tokens,
        },
        "skills": {"count": len(skills), "names": skill_names},
        "mcp_servers": {"count": len(mcp_names), "names": mcp_names},
        "conversation": {
            "message_count": len(messages),
            "estimated_tokens": history_tokens,
        },
        "context": {
            "system_prompt_chars": len(prefix),
            "system_prompt_tokens": system_prompt_tokens,
            "memory_tokens": memory_tokens,
            "skill_index_tokens": skill_index_tokens,
            "history_tokens": history_tokens,
            "total_estimated_tokens": total_tokens,
            "pct_context_used": pct_used,
            "remaining_tokens": max(0, num_ctx - total_tokens),
        },
        "kv_cache": {
            "prefix_hash": prefix_hash,
            "cache_warm": cache_warm,
        },
    }


class UserMemory:
    """Read, inject, and update the plain-text ``MEMORY.md`` profile."""

    def __init__(
        self,
        config_dir: Optional[Any] = None,
        *,
        max_chars: int = MEMORY_CHAR_LIMIT,
    ) -> None:
        self._explicit_config_dir = config_dir is not None
        self.config_dir = _resolve_config_dir(config_dir)
        self.path = self.config_dir / MEMORY_FILENAME
        self.max_chars = max(1, int(max_chars))

    def ensure_template(self) -> None:
        """Create a clean editable MEMORY.md template when absent.

        During test runs without an explicit temporary config directory we
        avoid touching the developer's real ``~/.config/zelyr``.
        """
        if self.path.exists():
            return
        if not self._explicit_config_dir and str(get_env("TESTING") or "") == "1":
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            _write_private_atomic(self.path, DEFAULT_MEMORY_TEMPLATE)
        except Exception as exc:
            logger.warning("Could not create %s: %s", self.path, exc)

    def read(self) -> str:
        """Return active memory, guaranteed to be <= the configured ceiling."""
        self.ensure_template()
        try:
            raw = self.path.read_text(encoding="utf-8")
        except Exception:
            return ""
        return _redact_memory_text(raw, self.max_chars)

    def write(self, content: Any) -> str:
        """Persist memory with secret scrubbing and a hard character cap."""
        cleaned = _redact_memory_text(content, self.max_chars)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            _write_private_atomic(self.path, cleaned)
        except Exception as exc:
            logger.warning("Could not write %s: %s", self.path, exc)
        return cleaned

    def add(self, content: Any) -> str:
        """Append a bullet to the memory profile."""
        fact = _clean_bullet(content)
        if not fact:
            return self.read()
        current = self.read().rstrip()
        line = fact if fact.startswith(("-", "*")) else f"- {fact}"
        return self.write(f"{current}\n{line}\n" if current else f"{line}\n")

    def replace(self, old_text: Any, new_text: Any) -> str:
        """Replace the first exact occurrence of ``old_text``."""
        old = str(old_text or "")
        new = str(new_text or "")
        current = self.read()
        if old and old in current:
            current = current.replace(old, new, 1)
        return self.write(current)

    def remove(self, old_text: Any) -> str:
        """Remove lines containing ``old_text`` (exact fallback removes first)."""
        needle = str(old_text or "").strip()
        current = self.read()
        if not needle:
            return current
        lines = current.splitlines()
        kept = [ln for ln in lines if needle not in ln]
        if len(kept) == len(lines) and needle in current:
            current = current.replace(needle, "", 1)
        else:
            current = "\n".join(kept)
            if current and not current.endswith("\n"):
                current += "\n"
        return self.write(current)

    def apply(self, action: Any = None, **kwargs: Any) -> str:
        """Apply ``add`` / ``replace`` / ``remove`` from a tool call."""
        verb = str(action or kwargs.pop("action", None) or "add").strip().lower()
        if verb in ("add", "append", "store", "remember"):
            return self.add(kwargs.get("content") or kwargs.get("fact") or "")
        if verb in ("replace", "update"):
            return self.replace(
                kwargs.get("old_text") or kwargs.get("search_text") or "",
                kwargs.get("new_text") or kwargs.get("replace_text") or kwargs.get("content") or "",
            )
        if verb in ("remove", "delete"):
            return self.remove(kwargs.get("old_text") or kwargs.get("content") or "")
        return self.read()

    def format_prompt_block(self) -> str:
        """Render the standard ``<user_memory>`` block."""
        memory = self.read().strip()
        if not memory:
            return ""
        return (
            "[USER MEMORY - PROFILE & MACHINE CONTEXT]\n"
            "<user_memory>\n"
            f"{memory}\n"
            "</user_memory>\n"
            "Answer questions about saved preferences or machine facts directly from this block; "
            "only call a memory tool when the requested fact is absent or must be updated."
        )


# Backwards/forwards-friendly aliases used by integrations and tests.
MemoryManager = UserMemory
UserMemoryStore = UserMemory


@dataclass(frozen=True)
class SkillPlaybook:
    """A discovered SKILL.md procedural playbook."""

    name: str
    description: str
    triggers: Tuple[str, ...]
    body: str
    path: Path
    source: str = "builtin"

    def prompt_block(self) -> str:
        return (
            f"[SKILL PLAYBOOK: {self.name}]\n"
            f"- description: {self.description}\n"
            f"- triggers: {', '.join(self.triggers) if self.triggers else 'none'}\n"
            f"- source: {self.source}\n\n"
            f"{self.body.strip()}"
        )


Skill = SkillPlaybook


_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?(.*)\Z", re.DOTALL)
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


def _strip_quotes(value: str) -> str:
    value = str(value or "").strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        return value[1:-1]
    return value


def _parse_list_value(value: str) -> Tuple[str, ...]:
    raw = str(value or "").strip()
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    parts = [p.strip().strip('"').strip("'") for p in raw.split(",")]
    return tuple(p for p in parts if p)


def _parse_frontmatter(text: str) -> Optional[Tuple[Dict[str, Any], str]]:
    """Parse the tiny YAML subset used by SKILL.md frontmatter."""
    match = _FRONTMATTER_RE.match(str(text or ""))
    if not match:
        return None
    header, body = match.group(1), match.group(2)
    data: Dict[str, Any] = {}
    current_key: Optional[str] = None
    list_values: Dict[str, List[str]] = {}
    for raw_line in header.splitlines():
        line = raw_line.rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        stripped = line.strip()
        if stripped.startswith("- ") and current_key:
            list_values.setdefault(current_key, []).append(_strip_quotes(stripped[2:].strip()))
            continue
        if ":" in stripped:
            key, value = stripped.split(":", 1)
            key = key.strip()
            value = value.strip()
            current_key = key
            if not value:
                data[key] = []
                continue
            if value.startswith("[") and value.endswith("]"):
                data[key] = list(_parse_list_value(value))
            elif key in ("triggers", "trigger") and "," in value:
                data[key] = list(_parse_list_value(value))
            else:
                data[key] = _strip_quotes(value)
    for key, values in list_values.items():
        if values and not data.get(key):
            data[key] = values
    return data, body


class SkillEngine:
    """Discover built-in and user SKILL.md playbooks with progressive disclosure."""

    def __init__(self, config_dir: Optional[Any] = None) -> None:
        self.config_dir = _resolve_config_dir(config_dir)
        self.builtin_dir = Path(__file__).resolve().parent.parent / "skills_builtin"
        self.user_dir = self.config_dir / "skills"

    @staticmethod
    def _load_one(path: Path, source: str) -> Optional[SkillPlaybook]:
        try:
            text = path.read_text(encoding="utf-8")
        except Exception:
            return None
        parsed = _parse_frontmatter(text)
        if parsed is None:
            name = path.parent.name if path.name == "SKILL.md" else path.stem
            return SkillPlaybook(
                name=name,
                description=f"Local {source} skill",
                triggers=(),
                body=text.strip(),
                path=path,
                source=source,
            )
        data, body = parsed
        name = str(data.get("name") or (path.parent.name if path.name == "SKILL.md" else path.stem)).strip()
        description = str(data.get("description") or "").strip()
        triggers_raw = data.get("triggers") or data.get("trigger") or []
        if isinstance(triggers_raw, str):
            triggers = _parse_list_value(triggers_raw)
        elif isinstance(triggers_raw, Iterable):
            triggers = tuple(str(t).strip() for t in triggers_raw if str(t).strip())
        else:
            triggers = ()
        if not name or not description:
            return None
        return SkillPlaybook(
            name=name,
            description=description,
            triggers=triggers,
            body=body.strip(),
            path=path,
            source=source,
        )

    def discover(self) -> List[SkillPlaybook]:
        """Return built-ins first (curated), then user skills sorted by name."""
        found: Dict[str, SkillPlaybook] = {}
        if self.builtin_dir.is_dir():
            for name in BUILTIN_SKILL_ORDER:
                skill = self._load_one(self.builtin_dir / name / "SKILL.md", "builtin")
                if skill is not None:
                    found[skill.name] = skill
            for path in sorted(self.builtin_dir.glob("*/SKILL.md")):
                if path.parent.name in BUILTIN_SKILL_ORDER:
                    continue
                skill = self._load_one(path, "builtin")
                if skill is not None and skill.name not in found:
                    found[skill.name] = skill
        if self.user_dir.is_dir():
            for path in sorted(self.user_dir.glob("*/SKILL.md")):
                skill = self._load_one(path, "user")
                if skill is not None:
                    found[skill.name] = skill
        return list(found.values())

    def list_skills(self) -> List[SkillPlaybook]:
        return self.discover()

    def names(self) -> List[str]:
        return [s.name for s in self.discover()]

    def get_skill(self, name: Any) -> Optional[SkillPlaybook]:
        target = str(name or "").strip().lower()
        if not target:
            return None
        for skill in self.discover():
            if skill.name.lower() == target:
                return skill
        return None

    def load_skill(self, name: Any) -> str:
        """Return the full progressive-disclosure playbook body, or usage hint."""
        skill = self.get_skill(name)
        if skill is None:
            available = ", ".join(self.names()) or "(none)"
            return f"SkillError: unknown skill '{name}'. Available: {available}"
        return skill.prompt_block()

    def save_skill(
        self,
        name: Any,
        description: Any,
        body: Any,
        *,
        triggers: Optional[Iterable[Any]] = None,
        overwrite: bool = True,
    ) -> Path:
        """Create/update ``<config_dir>/skills/<name>/SKILL.md``."""
        clean_name = str(name or "").strip().lower().replace(" ", "-")
        if not _NAME_RE.match(clean_name):
            raise ValueError("Skill name must use lowercase letters, digits, '-' or '_'.")
        clean_desc = _clean_bullet(description)
        if not clean_desc:
            raise ValueError("Skill description cannot be empty.")
        clean_body = str(body or "").strip()
        if not clean_body:
            raise ValueError("Skill body cannot be empty.")
        folder = self.user_dir / clean_name
        target = folder / "SKILL.md"
        if target.exists() and not overwrite:
            raise FileExistsError(target)
        trigger_list = tuple(str(t).strip() for t in (triggers or ()) if str(t).strip())
        frontmatter = [
            "---",
            f"name: {clean_name}",
            f"description: {json_dumps_scalar(clean_desc)}",
            "triggers: " + json_dumps_scalar(", ".join(trigger_list)),
            "---",
            "",
        ]
        folder.mkdir(parents=True, exist_ok=True)
        target.write_text("\n".join(frontmatter) + clean_body + "\n", encoding="utf-8")
        return target

    def create_skill_template(self, name: str, description: str = "") -> Path:
        """Create a new user ``SKILL.md`` playbook template inside ``<config_dir>/skills``."""
        return create_skill_template(name, description=description, config_dir=self.config_dir)

    def remove_skill(self, name: str) -> bool:
        """Safely remove a user ``SKILL.md`` directory inside ``<config_dir>/skills``."""
        return remove_skill(name, config_dir=self.config_dir)

    def export_skill_bundle(self, name: str, output_path: Optional[str | Path] = None) -> Path:
        """Export a discovered ``SKILL.md`` playbook to ``output_path`` (``0o600``)."""
        return export_skill_bundle(name, output_path=output_path, config_dir=self.config_dir)

    def import_skill_bundle(
        self,
        source_path: str | Path,
        *,
        overwrite: bool = False,
        allow_blocked: bool = False,
        policy_engine: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Policy-audit and import a ``SKILL.md`` bundle into ``<config_dir>/skills``."""
        return import_skill_bundle(
            source_path,
            overwrite=overwrite,
            allow_blocked=allow_blocked,
            config_dir=self.config_dir,
            policy_engine=policy_engine,
        )

    def format_index(self, *, max_chars: int = SKILL_INDEX_CHAR_BUDGET) -> str:
        """Render the compact progressive-disclosure skill index."""
        lines: List[str] = []
        for skill in self.discover():
            line = f"- {skill.name}: {skill.description}"
            candidate = "\n".join([*lines, line])
            if len(candidate) > max_chars:
                break
            lines.append(line)
        if not lines:
            return ""
        return (
            "[AVAILABLE SKILLS - PROGRESSIVE DISCLOSURE]\n"
            "<available_skills>\n"
            + "\n".join(lines)
            + "\n</available_skills>\n"
            "Call load_skill(name) only when a skill is relevant; follow its recipe exactly."
        )

    def format_prompt_block(self) -> str:
        return self.format_index()

    def match_skills(self, query: str, limit: int = 3) -> List[Dict[str, Any]]:
        """Score and rank discovered SKILL.md playbooks by overlap across name/description/Goal/Steps."""
        clean_query = str(query or "").strip()
        q_terms = _tokenize_skill_terms(clean_query)
        if not q_terms:
            return []
        q_low = clean_query.lower()
        cap = max(1, int(limit))
        ranked: List[Dict[str, Any]] = []
        for skill in self.discover():
            raw_md = ""
            if skill.path.is_file():
                try:
                    raw_md = skill.path.read_text(encoding="utf-8")
                except OSError:
                    raw_md = ""
            trajectory = parse_cached_trajectory(raw_md or skill.body)
            name_low = skill.name.lower()
            name_terms = _tokenize_skill_terms(name_low)
            trigger_terms = _tokenize_skill_terms(" ".join(skill.triggers))
            desc_terms = _tokenize_skill_terms(skill.description)
            goal_text = _extract_markdown_section(skill.body, "Goal")
            steps_text = (
                _extract_markdown_section(skill.body, "Steps")
                or _extract_markdown_section(skill.body, "Reproduction Steps")
                or skill.body
            )
            goal_terms = _tokenize_skill_terms(goal_text)
            steps_terms = _tokenize_skill_terms(steps_text)

            from zelyr.engine.native_accel import score_skill_match

            score = score_skill_match(clean_query, skill.name, skill.description, skill.body)
            if name_low in q_low or q_low in name_low:
                score += 20
            score += 12 * len(q_terms & name_terms)
            score += 10 * len(q_terms & trigger_terms)
            score += 6 * len(q_terms & desc_terms)
            score += 5 * len(q_terms & goal_terms)
            score += 4 * len(q_terms & steps_terms)

            if score <= 0:
                continue
            if trajectory:
                score += 2

            ranked.append(
                {
                    "name": skill.name,
                    "description": skill.description,
                    "source": skill.source,
                    "path": str(skill.path),
                    "score": score,
                    "has_cached_trajectory": bool(trajectory),
                    "trajectory": trajectory,
                }
            )
        ranked.sort(key=lambda item: (-int(item["score"]), str(item["name"])))
        return ranked[:cap]

    def format_matched_section(
        self,
        query: Optional[str],
        *,
        match_limit: int = 2,
    ) -> str:
        """Format only the matched SKILL.md playbooks and Cached Trajectory recipes for `query`."""
        import json as _json

        clean_query = str(query or "").strip()
        if not clean_query:
            return ""
        matches = self.match_skills(clean_query, limit=match_limit)
        if not matches:
            return ""

        matched_blocks: List[str] = [
            "[MATCHED SKILL PLAYBOOKS - REUSE PROVEN TRAJECTORIES]",
            "<matched_skills>",
        ]
        for match in matches:
            skill = self.get_skill(match["name"])
            traj = match.get("trajectory") or []
            matched_blocks.append(f"## Skill: {match['name']} (score={match['score']})")
            matched_blocks.append(f"Description: {match['description']}")
            if skill is not None:
                goal_txt = _extract_markdown_section(skill.body, "Goal")
                steps_txt = (
                    _extract_markdown_section(skill.body, "Steps")
                    or _extract_markdown_section(skill.body, "Reproduction Steps")
                )
                if goal_txt:
                    matched_blocks.append(f"Goal: {goal_txt[:300]}")
                if steps_txt:
                    matched_blocks.append(f"Steps:\n{steps_txt[:900]}")
            if traj:
                matched_blocks.append("## Cached Trajectory")
                matched_blocks.append("```json")
                matched_blocks.append(_json.dumps(traj, ensure_ascii=False, indent=2))
                matched_blocks.append("```")
        matched_blocks.append("</matched_skills>")
        return "\n".join(matched_blocks)

    def build_skills_prompt_section(
        self,
        query: Optional[str] = None,
        *,
        max_chars: int = SKILL_INDEX_CHAR_BUDGET,
        match_limit: int = 2,
    ) -> str:
        """Build the progressive skills index plus matched Cached Trajectory recipes for `query`."""
        index_block = self.format_index(max_chars=max_chars)
        matched_section = self.format_matched_section(query, match_limit=match_limit)
        if not matched_section:
            return index_block
        if index_block:
            return f"{index_block}\n\n{matched_section}"
        return matched_section


def json_dumps_scalar(value: str) -> str:
    """Quote a frontmatter scalar safely without importing YAML."""
    import json

    return json.dumps(str(value), ensure_ascii=False)


SkillsEngine = SkillEngine
SkillRegistry = SkillEngine
SkillStore = SkillEngine


_STOPWORDS = frozenset(
    {
        "a", "an", "the", "and", "or", "but", "to", "of", "in", "on", "for", "with",
        "is", "are", "be", "this", "that", "these", "those", "it", "its", "as", "at",
        "by", "from", "into", "please", "can", "you", "i", "we", "me", "my", "our",
        "do", "does", "did", "how", "what", "when", "where", "why", "then", "than",
        "so", "if", "not", "no", "yes", "all", "any", "some", "just", "also", "use",
        "using", "make", "get", "got", "let", "lets", "need", "want", "would", "should",
        "could", "will", "work", "working", "now", "up", "out", "via", "run", "running",
    }
)


def _extract_markdown_section(markdown: str, heading: str) -> str:
    """Extract content under a `## <heading>` section up to the next `##` heading or EOF."""
    if not markdown:
        return ""
    pattern = re.compile(
        rf"^##\s+{re.escape(heading)}\b[^\n]*\n(.*?)(?=^##\s+|\Z)",
        re.IGNORECASE | re.MULTILINE | re.DOTALL,
    )
    match = pattern.search(markdown)
    return match.group(1).strip() if match else ""


def _tokenize_skill_terms(text: Any) -> set[str]:
    """Tokenize free text and hyphenated identifiers into normalized non-stopword search terms."""
    raw = str(text or "").lower()
    if not raw:
        return set()
    tokens: set[str] = set()
    for chunk in re.findall(r"[a-z0-9][a-z0-9_.-]*", raw):
        if len(chunk) > 1 and chunk not in _STOPWORDS:
            tokens.add(chunk)
        for sub in re.split(r"[_.-]+", chunk):
            if len(sub) > 1 and sub not in _STOPWORDS:
                tokens.add(sub)
    return tokens


def parse_cached_trajectory(skill_markdown: str) -> List[Dict[str, Any]]:
    """Extract and validate the fenced JSON `## Cached Trajectory` list from a SKILL.md document."""
    import json as _json

    section = _extract_markdown_section(str(skill_markdown or ""), "Cached Trajectory")
    if not section:
        return []
    fence_match = re.search(r"```(?:json)?\s*\n(.*?)```", section, re.IGNORECASE | re.DOTALL)
    if not fence_match:
        return []
    raw_json = fence_match.group(1).strip()
    if not raw_json:
        return []
    try:
        parsed = _json.loads(raw_json)
    except Exception:
        return []
    if not isinstance(parsed, list):
        return []
    return [dict(item) for item in parsed if isinstance(item, Mapping) and item]


def match_local_skills(
    query: str,
    config_dir: Optional[Any] = None,
    limit: int = 3,
) -> List[Dict[str, Any]]:
    """Rank installed SKILL.md playbooks for `query` cleanly against `config_dir`."""
    return SkillEngine(config_dir=config_dir).match_skills(query, limit=limit)


def _normalize_skill_slug_strict(name: Any) -> str:
    """Validate and normalize a skill name into a safe kebab-case slug without path traversal."""
    raw = str(name or "").strip()
    if not raw or "/" in raw or "\\" in raw or ".." in raw or "\x00" in raw:
        raise ValueError(
            f"Invalid skill name {name!r}: path separators and traversal segments are not allowed."
        )
    slug = re.sub(r"[\s_]+", "-", raw.lower())
    slug = re.sub(r"-{2,}", "-", slug).strip("-")
    if not slug or not _NAME_RE.match(slug):
        raise ValueError(
            f"Invalid skill name {name!r}: use lowercase letters, digits, or hyphens."
        )
    return slug


def create_skill_template(
    name: str,
    description: str = "",
    config_dir: Optional[Any] = None,
) -> Path:
    """Scaffold `<config_dir>/skills/<slug>/SKILL.md` atomically (`0o700` dir, `0o600` file)."""
    slug = _normalize_skill_slug_strict(name)
    engine = SkillEngine(config_dir=config_dir)
    skills_root = engine.user_dir
    skills_root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(skills_root, 0o700)
    except OSError:
        pass
    skills_root_resolved = skills_root.resolve()
    skill_dir = (skills_root_resolved / slug).resolve(strict=False)
    if skill_dir.parent != skills_root_resolved:
        raise ValueError(f"Invalid skill path for {name!r}: escapes skills directory.")

    target = skill_dir / "SKILL.md"
    if target.exists() or engine.get_skill(slug) is not None:
        raise ValueError(f"Skill '{slug}' already exists.")

    clean_desc = _clean_bullet(description) if str(description or "").strip() else ""
    if not clean_desc:
        clean_desc = f"Reusable workflow playbook for {slug.replace('-', ' ')}."
    title = slug.replace("-", " ").title()
    content = "\n".join(
        [
            "---",
            f"name: {slug}",
            f"description: {json_dumps_scalar(clean_desc)}",
            f"triggers: {json_dumps_scalar(slug)}",
            "---",
            "",
            f"# {title}",
            "",
            "## Goal",
            clean_desc,
            "",
            "## Steps",
            "1. Inspect the current workspace or system state before acting.",
            "2. Execute the workflow safely using minimal, verifiable actions.",
            "",
            "## Verification",
            "1. Confirm the resulting state or command output satisfies the goal.",
            "",
        ]
    )
    _atomic_write_private_text(target, content, prefix=".skill")
    return target


def remove_skill(
    name: str,
    config_dir: Optional[Any] = None,
) -> bool:
    """Safely remove `<config_dir>/skills/<slug>` only when it contains `SKILL.md` inside `skills/`."""
    raw = str(name or "").strip()
    if not raw or "/" in raw or "\\" in raw or ".." in raw or "\x00" in raw:
        return False

    engine = SkillEngine(config_dir=config_dir)
    skills_root = engine.user_dir
    if not skills_root.is_dir():
        return False
    skills_root_resolved = skills_root.resolve()

    candidates: List[str] = [raw.lower()]
    try:
        norm = _normalize_skill_slug_strict(raw)
        if norm not in candidates:
            candidates.append(norm)
    except ValueError:
        pass

    for cand in candidates:
        candidate = skills_root / cand
        if not candidate.exists() or candidate.is_symlink() or not candidate.is_dir():
            continue
        resolved = candidate.resolve()
        if resolved.parent != skills_root_resolved:
            continue
        skill_file = resolved / "SKILL.md"
        if not skill_file.is_file() or skill_file.is_symlink():
            continue
        shutil.rmtree(resolved)
        return True
    return False


def _audit_trajectory_steps(
    steps: Sequence[Mapping[str, Any]],
    *,
    skill_name: str,
    policy_engine: Optional[Any] = None,
) -> Tuple[List[str], List[Any]]:
    """Evaluate every Cached Trajectory step against ExecutionPolicyEngine without spawning."""
    from zelyr.config import get_config
    from zelyr.engine.execution_policy import build_execution_policy_engine

    cfg = get_config()
    eff_pol_engine = (
        policy_engine
        if policy_engine is not None
        else build_execution_policy_engine(zelyr_config=cfg)
    )
    eff_mode = str(getattr(getattr(eff_pol_engine, "config", None), "policy_mode", "") or "").lower()

    def _audit_confirm(dec: Any) -> bool:
        if eff_mode in ("strict", "conservative"):
            return False
        rules = set(getattr(dec, "rule_ids", ()) or ())
        if "risk:pty_high_risk_input" in rules:
            return False
        risk_val = str(getattr(getattr(dec, "risk_level", None), "value", "") or "").lower()
        if risk_val in ("irreversible", "unknown"):
            return False
        return True

    confirm_cb = None if eff_mode in ("strict", "conservative") else _audit_confirm
    sim_session_id = f"replay_{skill_name}"
    blocked_steps: List[str] = []
    decisions: List[Any] = []
    for idx, step in enumerate(steps, start=1):
        tool_id, pol_args = _map_trajectory_step_to_policy(step, sim_session_id=sim_session_id)
        if tool_id == "execute_command" and not str(pol_args.get("command") or "").strip():
            blocked_steps.append(f"Step {idx}: empty command rejected by policy.")
            decisions.append(None)
            continue
        decision = eff_pol_engine.evaluate(
            tool_id,
            pol_args,
            confirm_callback=confirm_cb,
            source_surface="skill.replay",
        )
        decisions.append(decision)
        if not bool(decision.allowed):
            blocked_steps.append(f"Step {idx} ({tool_id}): {decision.reason}")
    return blocked_steps, decisions


def export_skill_bundle(
    skill_name: str,
    output_path: Optional[str | Path] = None,
    config_dir: Optional[Any] = None,
) -> Path:
    """Export an installed ``SKILL.md`` playbook atomically with ``0o600`` permissions."""
    engine = SkillEngine(config_dir=config_dir)
    skill = engine.get_skill(skill_name)
    if skill is None:
        raise ValueError(f"Unknown skill '{skill_name}'.")
    slug = _normalize_skill_slug_strict(skill.name)
    raw_md = skill.path.read_text(encoding="utf-8") if skill.path.is_file() else skill.prompt_block()
    if output_path is not None and str(output_path).strip():
        dest = Path(str(output_path).strip()).expanduser()
        if not dest.is_absolute():
            dest = Path.cwd() / dest
    else:
        dest = Path.cwd() / f"{slug}.SKILL.md"
    dest.parent.mkdir(parents=True, exist_ok=True)
    content = raw_md if raw_md.endswith("\n") else raw_md + "\n"
    _atomic_write_private_text(dest, content, prefix=".skill-export")
    return dest.resolve()


def import_skill_bundle(
    source_path: str | Path,
    *,
    overwrite: bool = False,
    allow_blocked: bool = False,
    config_dir: Optional[Any] = None,
    policy_engine: Optional[Any] = None,
) -> Dict[str, Any]:
    """Validate, policy-audit, and install a ``SKILL.md`` bundle into ``<config_dir>/skills``."""
    src = Path(str(source_path)).expanduser()
    if not src.is_file():
        raise ValueError(f"Skill bundle not found: {src}")
    raw_md = src.read_text(encoding="utf-8")
    parsed = _parse_frontmatter(raw_md)
    if parsed is None:
        raise ValueError("Invalid SKILL.md bundle: missing YAML frontmatter.")
    fm_data, _ = parsed
    slug = _normalize_skill_slug_strict(fm_data.get("name"))

    engine = SkillEngine(config_dir=config_dir)
    skills_root = engine.user_dir
    dest_dir = skills_root / slug
    dest_file = dest_dir / "SKILL.md"
    if dest_file.exists() and not overwrite:
        raise ValueError(f"Skill '{slug}' already exists. Pass overwrite=True to replace it.")

    traj_steps = parse_cached_trajectory(raw_md)
    if traj_steps:
        blocked_steps, _ = _audit_trajectory_steps(
            traj_steps,
            skill_name=slug,
            policy_engine=policy_engine,
        )
        if blocked_steps and not allow_blocked:
            raise ValueError(
                f"Import rejected by execution policy for '{slug}': {'; '.join(blocked_steps)}"
            )
        policy_status = "blocked" if blocked_steps else "ok"
    else:
        policy_status = "none"

    skills_root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(skills_root, 0o700)
    except OSError:
        pass
    dest_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(dest_dir, 0o700)
    except OSError:
        pass
    content = raw_md if raw_md.endswith("\n") else raw_md + "\n"
    _atomic_write_private_text(dest_file, content, prefix=".skill")
    return {
        "name": slug,
        "path": str(dest_file),
        "trajectory_steps": len(traj_steps),
        "policy_status": policy_status,
    }


def _kebab_case(value: Any, *, max_len: int = 48) -> str:
    """Convert arbitrary text into a filesystem-safe kebab-case skill name."""
    text = str(value or "").strip().lower()
    text = re.sub(r"[^a-z0-9]+", "-", text)
    text = re.sub(r"-{2,}", "-", text).strip("-")
    if len(text) > max_len:
        text = text[:max_len].rstrip("-")
    return text or "learned-skill"


def _format_tool_arguments(arguments: Any) -> str:
    """Render tool arguments compactly for a numbered playbook step."""
    if not arguments:
        return ""
    if isinstance(arguments, str):
        raw = arguments.strip()
        return raw[:160] + ("…" if len(raw) > 160 else "")
    try:
        import json

        rendered = json.dumps(arguments, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:
        rendered = str(arguments)
    rendered = " ".join(rendered.split())
    return rendered[:160] + ("…" if len(rendered) > 160 else "")


def _tool_event_name(event: Mapping[str, Any]) -> str:
    return str(
        event.get("name")
        or event.get("tool_name")
        or event.get("tool")
        or "tool"
    ).strip() or "tool"


def _derive_triggers(turns: Iterable[Mapping[str, Any]], limit: int = 6) -> Tuple[str, ...]:
    """Derive a small, deduplicated trigger list from goals and tool names."""
    seen: List[str] = []
    for turn in turns:
        goal = str(turn.get("user") or "").strip()
        for word in re.findall(r"[A-Za-z][A-Za-z0-9_-]{2,}", goal):
            low = word.lower()
            if low in _STOPWORDS or low in seen:
                continue
            seen.append(low)
            if len(seen) >= limit:
                return tuple(seen)
        for event in turn.get("tools") or ():
            if isinstance(event, Mapping):
                name = _tool_event_name(event).lower()
                if name and name not in seen:
                    seen.append(name)
                if len(seen) >= limit:
                    return tuple(seen)
    return tuple(seen)


def _default_skill_name(turns: Iterable[Mapping[str, Any]]) -> str:
    """Build a kebab-case name from the first user goal or a timestamp."""
    first_goal = ""
    for turn in turns:
        first_goal = str(turn.get("user") or "").strip()
        if first_goal:
            break
    if first_goal:
        words = [
            w for w in re.findall(r"[A-Za-z0-9]+", first_goal.lower())
            if w not in _STOPWORDS
        ]
        if words:
            return _kebab_case("-".join(words[:5]))
    from datetime import datetime

    return _kebab_case("learned-" + datetime.now().strftime("%Y%m%d-%H%M%S"))


_FAILED_TOOL_STATUSES = frozenset(
    {"error", "failed", "failure", "rejected", "denied", "timed_out", "timeout", "cancelled"}
)
_GENERIC_SKILL_WORDS = frozenset(
    {
        "skill", "skills", "workflow", "runbook", "playbook", "replay",
        "multi", "step", "learned", "session", "custom", "local", "user",
    }
)


def _stem_skill_token(token: str) -> str:
    word = str(token or "").strip().lower()
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 4 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def _is_successful_tool_event(event: Mapping[str, Any]) -> bool:
    """Return True when a recorded tool trajectory event completed without error."""
    if event.get("success") is False or bool(event.get("is_error")):
        return False
    status = str(event.get("status") or "").strip().lower()
    if status in _FAILED_TOOL_STATUSES:
        return False
    if event.get("error") not in (None, "", False):
        return False

    output = event.get("output") if "output" in event else event.get("result")
    if isinstance(output, Mapping):
        if output.get("success") is False or bool(output.get("timed_out")):
            return False
        out_status = str(output.get("status") or "").strip().lower()
        if out_status in _FAILED_TOOL_STATUSES:
            return False
        if output.get("error") not in (None, "", False) and output.get("success") is not True:
            return False
        return True

    if isinstance(output, str):
        stripped = output.strip()
        if stripped.startswith(("ERROR:", "Error:", "ToolError:", "SkillError:", "ToolResult(success=False")):
            return False
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                import json

                parsed = json.loads(stripped)
            except Exception:
                parsed = None
            if isinstance(parsed, Mapping):
                if parsed.get("success") is False or bool(parsed.get("timed_out")):
                    return False
                parsed_status = str(parsed.get("status") or "").strip().lower()
                if parsed_status in _FAILED_TOOL_STATUSES:
                    return False
                if parsed.get("error") not in (None, "", False) and parsed.get("success") is not True:
                    return False
    return True


def _extract_tool_command(event: Mapping[str, Any]) -> str:
    """Extract a normalized command string from a tool trajectory event when present."""
    args = event.get("arguments")
    if isinstance(args, str):
        raw_args = args.strip()
        if raw_args.startswith("{") and raw_args.endswith("}"):
            try:
                import json

                args = json.loads(raw_args)
            except Exception:
                args = None
    if isinstance(args, Mapping):
        for key in ("command", "cmd"):
            val = args.get(key)
            if val not in (None, ""):
                return " ".join(str(val).strip().split())
    for key in ("command", "cmd"):
        val = event.get(key)
        if val not in (None, ""):
            return " ".join(str(val).strip().split())
    if _tool_event_name(event).lower() in {"execute_command", "shell", "bash", "run_command", "terminal"}:
        summary = str(event.get("summary") or "").strip()
        if summary:
            return " ".join(summary.split())
    return ""


def format_learn_hint(suggested_slug: str) -> str:
    """Format the single-line proactive /learn playbook hint."""
    return f"Tip: reusable workflow detected — run /learn {suggested_slug} to save as a SKILL.md playbook"


def should_suggest_learn(
    turn_record: Any,
    active_skills: Optional[Iterable[Any]] = None,
    *,
    config_dir: Optional[Any] = None,
) -> Optional[str]:
    """Inspect a completed turn's tool trajectory and suggest a skill slug when novel.

    Returns a kebab-case skill slug (zero LLM calls) when:
    1. The turn executed >= 3 successful tool calls with >= 2 distinct tool names or commands, AND
    2. No existing skill in ``<config_dir>/skills/`` (or ``active_skills``) already matches it.
    """
    if not isinstance(turn_record, Mapping):
        return None
    raw_tools = turn_record.get("tools") or turn_record.get("tool_calls") or ()
    if not isinstance(raw_tools, Iterable) or isinstance(raw_tools, (str, bytes)):
        return None

    successful_events: List[Mapping[str, Any]] = []
    for event in raw_tools:
        if not isinstance(event, Mapping):
            continue
        if not _is_successful_tool_event(event):
            continue
        if _tool_event_name(event).lower() == "load_skill":
            return None
        successful_events.append(event)

    if len(successful_events) < 3:
        return None

    distinct_names: List[str] = []
    distinct_commands: set[str] = set()
    for event in successful_events:
        t_name = _tool_event_name(event).lower()
        if t_name and t_name not in distinct_names:
            distinct_names.append(t_name)
        cmd = _extract_tool_command(event)
        if cmd:
            distinct_commands.add(cmd)

    if len(distinct_names) < 2 and len(distinct_commands) < 2:
        return None

    goal = str(turn_record.get("user") or "").strip()
    goal_words = [
        w for w in re.findall(r"[A-Za-z0-9]+", goal.lower())
        if w not in _STOPWORDS
    ]
    if goal_words:
        suggested_slug = _kebab_case("-".join(goal_words[:5]))
    else:
        suggested_slug = _kebab_case("-".join(distinct_names[:3]) + "-workflow")

    turn_goal_stemmed = {
        _stem_skill_token(w)
        for w in goal_words
        if len(w) >= 2 and w not in _GENERIC_SKILL_WORDS
    }
    slug_stemmed = {
        _stem_skill_token(t)
        for t in suggested_slug.split("-")
        if len(t) >= 2 and t not in _STOPWORDS and t not in _GENERIC_SKILL_WORDS
    }
    turn_tool_set = set(distinct_names)
    turn_all_stemmed = turn_goal_stemmed | slug_stemmed

    skills_list: List[Any] = []
    builtin_slugs: set[str] = set()
    if active_skills is not None:
        if isinstance(active_skills, SkillEngine):
            skills_list = active_skills.discover()
        else:
            skills_list = list(active_skills)
    else:
        engine = SkillEngine(config_dir=config_dir)
        for skill in engine.discover():
            if skill.source == "user":
                skills_list.append(skill)
            else:
                builtin_slugs.add(_kebab_case(skill.name))

    if suggested_slug in builtin_slugs:
        return None

    for item in skills_list:
        if isinstance(item, str):
            s_slug = _kebab_case(item)
            if s_slug == suggested_slug:
                return None
            s_tokens = {
                _stem_skill_token(t)
                for t in s_slug.split("-")
                if len(t) >= 2 and t not in _STOPWORDS and t not in _GENERIC_SKILL_WORDS
            }
            if len(s_tokens) >= 2 and s_tokens.issubset(turn_all_stemmed):
                return None
            continue

        if isinstance(item, SkillPlaybook):
            s_name = item.name
            s_desc = item.description
            s_triggers = item.triggers
            s_body = item.body
            s_source = item.source
        elif isinstance(item, Mapping):
            s_name = str(item.get("name") or "")
            s_desc = str(item.get("description") or "")
            raw_trig = item.get("triggers") or ()
            s_triggers = _parse_list_value(raw_trig) if isinstance(raw_trig, str) else tuple(raw_trig)
            s_body = str(item.get("body") or "")
            s_source = str(item.get("source") or "user")
        else:
            continue

        s_slug = _kebab_case(s_name)
        if s_slug == suggested_slug:
            return None
        if s_source == "builtin":
            continue

        name_tokens = {
            _stem_skill_token(t)
            for t in s_slug.split("-")
            if len(t) >= 2 and t not in _STOPWORDS and t not in _GENERIC_SKILL_WORDS
        }
        if len(name_tokens) >= 2 and name_tokens.issubset(turn_all_stemmed):
            return None

        trig_tokens = {
            _stem_skill_token(w)
            for trig in s_triggers
            for w in re.findall(r"[a-z0-9]+", str(trig).lower())
            if len(w) >= 2 and w not in _STOPWORDS and w not in _GENERIC_SKILL_WORDS and w not in turn_tool_set
        }
        desc_tokens = {
            _stem_skill_token(w)
            for w in re.findall(r"[a-z0-9]+", s_desc.lower())
            if len(w) >= 2 and w not in _STOPWORDS and w not in _GENERIC_SKILL_WORDS and w not in turn_tool_set
        }
        skill_kw = name_tokens | trig_tokens | desc_tokens

        if turn_goal_stemmed and skill_kw:
            overlap = turn_goal_stemmed & skill_kw
            if len(overlap) >= 2 and (
                len(overlap) / len(turn_goal_stemmed) >= 0.5
                or (len(skill_kw) >= 2 and len(overlap) / len(skill_kw) >= 0.6)
            ):
                return None
        elif not turn_goal_stemmed and len(turn_tool_set) >= 2 and s_body:
            body_low = s_body.lower()
            if all(t in body_low for t in turn_tool_set):
                return None

    return suggested_slug


def _build_trajectory_body(
    turns: Iterable[Mapping[str, Any]],
    *,
    skill_name: str,
    description: str,
    triggers: Tuple[str, ...],
) -> Tuple[str, int]:
    """Render deterministic numbered steps from successful tool trajectories."""
    turns_list = [t for t in turns if isinstance(t, Mapping)]
    goal = ""
    for turn in turns_list:
        goal = str(turn.get("user") or "").strip()
        if goal:
            break
    steps: List[str] = []
    for turn in turns_list:
        for event in turn.get("tools") or ():
            if not isinstance(event, Mapping):
                continue
            name = _tool_event_name(event)
            args = _format_tool_arguments(event.get("arguments"))
            step = f"{len(steps) + 1}. Call `{name}`"
            if args:
                step += f" with `{args}`"
            steps.append(step)
    if not steps:
        steps.append("1. Inspect the current state and confirm the goal before acting.")
    if goal:
        steps.append(f"{len(steps) + 1}. Verify the result satisfies: {goal[:180]}")

    lines = [
        f"# {skill_name.replace('-', ' ').title()}",
        "",
        description,
        "",
        "## When to use",
        f"- {description}",
    ]
    if triggers:
        lines.append("- Triggers: " + ", ".join(triggers))
    lines.extend(["", "## Steps", *steps, ""])
    return "\n".join(lines).strip(), len(steps)


def _maybe_llm_refine(
    orchestrator: Any,
    turns: List[Mapping[str, Any]],
    fallback_body: str,
    *,
    skill_name: str,
    description: str,
) -> Tuple[str, str]:
    """Optionally refine the playbook through a model-connected orchestrator hook.

    Orchestrators that expose a synchronous ``distill_skill_playbook`` hook can
    provide a richer narrative. Any failure or absence silently falls back to
    deterministic trajectory extraction so ``/learn`` always works offline.
    """
    if orchestrator is None:
        return fallback_body, "trajectory"
    hook = getattr(orchestrator, "distill_skill_playbook", None)
    if not callable(hook):
        return fallback_body, "trajectory"
    try:
        refined = hook(
            list(turns),
            skill_name=skill_name,
            description=description,
            fallback=fallback_body,
        )
    except Exception as exc:
        logger.debug("LLM skill distillation hook failed: %s", exc)
        return fallback_body, "trajectory"
    if isinstance(refined, Mapping):
        refined = refined.get("body") or refined.get("markdown") or ""
    refined_text = str(refined or "").strip()
    if len(refined_text) < 20:
        return fallback_body, "trajectory"
    return refined_text, "llm"


def refresh_skill_index(orchestrator: Any = None) -> None:
    """Invalidate cached system prompts so ``<available_skills>`` refreshes now."""
    if orchestrator is None:
        return
    for method_name in ("invalidate_system_prompt_cache", "refresh_skill_index"):
        method = getattr(orchestrator, method_name, None)
        if callable(method):
            try:
                method()
            except Exception as exc:
                logger.debug("Could not refresh skill index via %s: %s", method_name, exc)


def distill_session_to_skill(
    turns: Iterable[Mapping[str, Any]],
    skill_name: Optional[str] = None,
    orchestrator: Any = None,
    *,
    config_dir: Optional[Any] = None,
    max_turns: int = 8,
    overwrite: bool = True,
) -> Dict[str, Any]:
    """Distill recent session turns into ``<config_dir>/skills/<name>/SKILL.md``.

    Uses a model-connected orchestrator's optional distillation hook when
    available and always falls back to deterministic trajectory extraction.
    The skill index is refreshed immediately so the next turn sees the new
    playbook without restarting Zelyr.
    """
    turn_list = [t for t in (turns or ()) if isinstance(t, Mapping)][-max_turns:]
    if not turn_list:
        raise ValueError("No session turns available to distill into a skill.")
    if skill_name:
        name = _kebab_case(skill_name)
    else:
        suggested = None
        for turn in reversed(turn_list):
            suggested = should_suggest_learn(turn, config_dir=config_dir)
            if suggested:
                break
        name = suggested or _default_skill_name(turn_list)
    if not _NAME_RE.match(name):
        name = _kebab_case(name)
    triggers = _derive_triggers(turn_list)
    first_goal = ""
    for turn in turn_list:
        first_goal = str(turn.get("user") or "").strip()
        if first_goal:
            break
    tool_names = sorted(
        {
            _tool_event_name(event)
            for turn in turn_list
            for event in (turn.get("tools") or ())
            if isinstance(event, Mapping)
        }
    )
    if first_goal:
        description = f"Replay the multi-step workflow for: {first_goal[:140]}"
    elif tool_names:
        description = "Replay learned workflow using: " + ", ".join(tool_names)
    else:
        description = f"Reusable workflow learned from session {name}"

    body, step_count = _build_trajectory_body(
        turn_list,
        skill_name=name,
        description=description,
        triggers=triggers,
    )
    body, source = _maybe_llm_refine(
        orchestrator,
        turn_list,
        body,
        skill_name=name,
        description=description,
    )
    engine = SkillEngine(config_dir=config_dir)
    path = engine.save_skill(
        name,
        description,
        body,
        triggers=triggers,
        overwrite=overwrite,
    )
    refresh_skill_index(orchestrator)
    return {
        "name": name,
        "path": str(path),
        "description": description,
        "triggers": list(triggers),
        "steps": step_count,
        "source": source,
    }


def build_skills_and_memory_prompt(
    config_dir: Optional[Any] = None,
    *,
    query: Optional[str] = None,
) -> str:
    """Build the session-start ``<user_memory>`` + ``<available_skills>`` block."""
    chunks: List[str] = []
    memory_block = UserMemory(config_dir=config_dir).format_prompt_block()
    if memory_block:
        chunks.append(memory_block)
    skills_block = SkillEngine(config_dir=config_dir).build_skills_prompt_section(query=query)
    if skills_block:
        chunks.append(skills_block)
        chunks.append(
            "[PC AUTONOMY POLICY]\n"
            "- For an explicit user request to organize or tidy files, create folders and move "
            "files immediately after inspecting them; do not ask for blanket permission.\n"
            "- Never delete files unless the user explicitly asks for deletion and confirms it."
        )
    return "\n\n".join(chunks)


def _registry_has(registry: Any, tool_id: str) -> bool:
    try:
        if registry is None:
            return False
        if hasattr(registry, "get_tool") and registry.get_tool(tool_id) is not None:
            return True
        if hasattr(registry, "has_tool") and registry.has_tool(tool_id):
            return True
    except Exception:
        pass
    return False


def register_skills_and_memory_tools(registry: Any, *, config_dir: Optional[Any] = None) -> List[str]:
    """Register MEMORY/SKILL tools opportunistically (idempotent)."""
    tools: List[BaseTool] = [
        ManageUserMemoryTool(config_dir=config_dir),
        LoadSkillTool(config_dir=config_dir),
        DiscoverToolsTool(),
        SaveSkillTool(config_dir=config_dir),
    ]
    registered: List[str] = []
    for tool in tools:
        try:
            if _registry_has(registry, tool.tool_id):
                continue
            if hasattr(registry, "register_tool"):
                registry.register_tool(tool.tool_id, tool)
                registered.append(tool.tool_id)
            elif hasattr(registry, "register"):
                registry.register(tool)
                registered.append(tool.tool_id)
            elif hasattr(registry, "add_tool"):
                registry.add_tool(tool)
                registered.append(tool.tool_id)
        except Exception as exc:
            logger.debug("Could not register %s: %s", tool.tool_id, exc)
    return registered


class ManageUserMemoryTool(BaseTool):
    """Tier 1 tool for updating the user's plain-text memory profile."""

    def __init__(self, config_dir: Optional[Any] = None):
        super().__init__(
            tool_id="manage_user_memory",
            name="manage_user_memory",
            description=(
                "Update the plain-text user/machine MEMORY.md profile (add, replace, remove). "
                "Use for durable preferences, machine facts, and workflow rules."
            ),
            tier=1,
            is_core=True,
        )
        self.memory = UserMemory(config_dir=config_dir)
        self.parameters = [
            ToolParameter("action", "string", "Memory action: 'add', 'replace', or 'remove'.", required=True),
            ToolParameter("content", "string", "Fact/content for action='add'.", required=False, default=""),
            ToolParameter("old_text", "string", "Exact text to replace/remove.", required=False, default=""),
            ToolParameter("new_text", "string", "Replacement text for action='replace'.", required=False, default=""),
        ]

    async def execute(self, params: Optional[Dict[str, Any]] = None, **kwargs: Any) -> ToolResult:
        args = dict(params or {})
        args.update(kwargs)
        try:
            action = args.pop("action", "add")
            updated = self.memory.apply(action, **args)
            return ToolResult(True, output={"status": "success", "memory": updated, "path": str(self.memory.path)})
        except Exception as exc:
            return ToolResult(False, error=str(exc), error_type="MEMORY_UPDATE_FAILED")


class LoadSkillTool(BaseTool):
    """Tier 1 progressive skill retrieval tool."""

    def __init__(self, config_dir: Optional[Any] = None):
        super().__init__(
            tool_id="load_skill",
            name="load_skill",
            description="Load the full step-by-step SKILL.md recipe for a named PC skill.",
            tier=1,
            is_core=True,
        )
        self.engine = SkillEngine(config_dir=config_dir)
        self.parameters = [
            ToolParameter("name", "string", "Installed skill name, e.g. pc-file-organizer.", required=True),
        ]

    async def execute(self, params: Optional[Dict[str, Any]] = None, **kwargs: Any) -> ToolResult:
        args = dict(params or {})
        args.update(kwargs)
        name = str(args.get("name") or "").strip()
        skill = self.engine.get_skill(name)
        if skill is None:
            return ToolResult(
                False,
                error=f"Unknown skill '{name}'. Available: {', '.join(self.engine.names()) or '(none)'}",
                error_type="SKILL_NOT_FOUND",
            )
        return ToolResult(True, output=skill.prompt_block())


class DiscoverToolsTool(BaseTool):
    """Tier 1 lightweight tool discovery for small models."""

    def __init__(self):
        super().__init__(
            tool_id="discover_tools",
            name="discover_tools",
            description="Discover relevant Zelyr tools by keyword when the active schema set is narrow.",
            tier=1,
            is_core=True,
        )
        self.parameters = [
            ToolParameter("query", "string", "Optional keyword filter.", required=False, default=""),
        ]

    async def execute(self, params: Optional[Dict[str, Any]] = None, **kwargs: Any) -> ToolResult:
        args = dict(params or {})
        args.update(kwargs)
        query = str(args.get("query") or "").strip().lower()
        try:
            from zelyr.tool_registry import BUILTIN_TOOLS, SWARM_TOOLS

            names = sorted({*BUILTIN_TOOLS, *SWARM_TOOLS})
            if query:
                names = [n for n in names if query in n.lower()]
            return ToolResult(True, output="\n".join(names))
        except Exception as exc:
            return ToolResult(False, error=str(exc), error_type="DISCOVERY_FAILED")


class SaveSkillTool(BaseTool):
    """Tier 1 user-skill authoring tool. Policy requires confirmation."""

    def __init__(self, config_dir: Optional[Any] = None):
        super().__init__(
            tool_id="save_skill",
            name="save_skill",
            description=(
                "Save a reusable user SKILL.md playbook under <config_dir>/skills/<name>/SKILL.md. "
                "Requires user confirmation through ExecutionPolicyEngine."
            ),
            tier=1,
            is_core=False,
        )
        self.engine = SkillEngine(config_dir=config_dir)
        self.parameters = [
            ToolParameter("name", "string", "Lowercase skill name.", required=True),
            ToolParameter("description", "string", "One-line description for the skill index.", required=True),
            ToolParameter("body", "string", "Markdown step-by-step recipe.", required=True),
            ToolParameter("triggers", "string", "Optional comma-separated trigger words.", required=False, default=""),
        ]

    async def execute(self, params: Optional[Dict[str, Any]] = None, **kwargs: Any) -> ToolResult:
        args = dict(params or {})
        args.update(kwargs)
        triggers = args.get("triggers") or ()
        if isinstance(triggers, str):
            triggers = _parse_list_value(triggers)
        try:
            path = self.engine.save_skill(
                args.get("name"),
                args.get("description"),
                args.get("body"),
                triggers=triggers,
            )
            return ToolResult(True, output={"status": "success", "path": str(path), "skill": str(args.get("name") or "")})
        except Exception as exc:
            return ToolResult(False, error=str(exc), error_type="SKILL_SAVE_FAILED")


# ── SKILL.md Scheduled Routines (<config_dir>/routines.json) ────────────────


def _compact_routine_summary(text: Any, limit: int = 200) -> str:
    cleaned = " ".join(str(text or "").strip().split())
    cleaned = _redact_memory_text(cleaned, limit=limit)
    return cleaned


@dataclass
class SkillRoutine:
    """A scheduled routine bound to a SKILL.md playbook."""

    id: str
    skill_name: str
    schedule: str
    schedule_type: str
    schedule_expr: str
    enabled: bool = True
    created_at: float = 0.0
    updated_at: float = 0.0
    next_run_at: Optional[float] = None
    last_run_at: Optional[float] = None
    last_status: Optional[str] = None
    last_summary: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "skill_name": self.skill_name,
            "schedule": self.schedule,
            "schedule_type": self.schedule_type,
            "schedule_expr": self.schedule_expr,
            "enabled": bool(self.enabled),
            "created_at": float(self.created_at),
            "updated_at": float(self.updated_at),
            "next_run_at": float(self.next_run_at) if self.next_run_at is not None else None,
            "last_run_at": float(self.last_run_at) if self.last_run_at is not None else None,
            "last_status": self.last_status,
            "last_summary": self.last_summary,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SkillRoutine:
        import time as _time
        import uuid as _uuid

        now = _time.time()
        return cls(
            id=str(data.get("id") or f"rtn_{_uuid.uuid4().hex[:8]}"),
            skill_name=str(data.get("skill_name") or "").strip(),
            schedule=str(data.get("schedule") or data.get("schedule_expr") or "").strip(),
            schedule_type=str(data.get("schedule_type") or "interval").strip(),
            schedule_expr=str(data.get("schedule_expr") or "").strip(),
            enabled=bool(data.get("enabled", True)),
            created_at=float(data.get("created_at") if data.get("created_at") is not None else now),
            updated_at=float(data.get("updated_at") if data.get("updated_at") is not None else now),
            next_run_at=float(data["next_run_at"]) if data.get("next_run_at") is not None else None,
            last_run_at=float(data["last_run_at"]) if data.get("last_run_at") is not None else None,
            last_status=str(data["last_status"]) if data.get("last_status") is not None else None,
            last_summary=str(data.get("last_summary") or ""),
        )


def _atomic_write_private_text(
    target: Path,
    content: str,
    *,
    prefix: str = ".zelyr_tmp",
) -> None:
    """Atomically write `content` to `target` with `0o700` dir and `0o600` file modes."""
    import uuid as _uuid

    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(target.parent, 0o700)
    except Exception:
        pass
    tmp_path = target.parent / f"{prefix}.{os.getpid()}.{_uuid.uuid4().hex[:8]}.tmp"
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target)
        os.chmod(target, 0o600)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except Exception:
                pass


def append_routine_history(
    entry: Mapping[str, Any],
    config_dir: Optional[Any] = None,
    max_entries: int = 200,
) -> Path:
    """Append a bounded routine execution record to `<config_dir>/routine_history.jsonl`."""
    import json
    import time as _time

    root = _resolve_config_dir(config_dir)
    history_path = root / ROUTINE_HISTORY_FILENAME
    cap = max(1, int(max_entries))

    ts_raw = entry.get("timestamp")
    try:
        timestamp = float(ts_raw) if ts_raw is not None else _time.time()
    except (TypeError, ValueError):
        timestamp = _time.time()

    blocked_raw = entry.get("blocked_steps", entry.get("blocked_tools", []))
    if isinstance(blocked_raw, (list, tuple)):
        blocked_steps = [str(item) for item in blocked_raw if item is not None]
    elif blocked_raw:
        blocked_steps = [str(blocked_raw)]
    else:
        blocked_steps = []

    record: Dict[str, Any] = {
        "timestamp": timestamp,
        "routine_id": str(entry.get("routine_id") or "").strip(),
        "skill_name": str(entry.get("skill_name") or "").strip(),
        "schedule": str(entry.get("schedule") or "").strip(),
        "status": str(entry.get("status") or "unknown").strip(),
        "dry_run": bool(entry.get("dry_run", False)),
        "blocked_steps": blocked_steps,
        "summary": _compact_routine_summary(str(entry.get("summary") or "")),
    }
    exec_mode = str(entry.get("execution_mode") or "").strip()
    if exec_mode:
        record["execution_mode"] = exec_mode

    existing_lines: List[str] = []
    if history_path.is_file():
        try:
            for raw_line in history_path.read_text(encoding="utf-8").splitlines():
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    parsed = json.loads(stripped)
                except Exception:
                    continue
                if isinstance(parsed, Mapping):
                    existing_lines.append(json.dumps(dict(parsed), ensure_ascii=False))
        except Exception as exc:
            logger.warning("Could not read %s: %s", history_path, exc)

    existing_lines.append(json.dumps(record, ensure_ascii=False))
    trimmed = existing_lines[-cap:]
    _atomic_write_private_text(
        history_path,
        "\n".join(trimmed) + "\n",
        prefix=".routine_history",
    )
    return history_path


def read_routine_history(
    config_dir: Optional[Any] = None,
    routine_filter: Optional[str] = None,
    limit: int = 20,
) -> List[Dict[str, Any]]:
    """Read routine execution records from `<config_dir>/routine_history.jsonl`, newest first."""
    import json

    history_path = _resolve_config_dir(config_dir) / ROUTINE_HISTORY_FILENAME
    if not history_path.is_file():
        return []
    try:
        raw_lines = history_path.read_text(encoding="utf-8").splitlines()
    except Exception as exc:
        logger.warning("Could not read %s: %s", history_path, exc)
        return []

    records: List[Dict[str, Any]] = []
    for raw_line in raw_lines:
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except Exception:
            continue
        if isinstance(parsed, Mapping):
            records.append(dict(parsed))

    records.reverse()

    needle = str(routine_filter or "").strip().lower()
    if needle:
        filtered: List[Dict[str, Any]] = []
        for rec in records:
            rid_l = str(rec.get("routine_id") or "").lower()
            sk_l = str(rec.get("skill_name") or "").lower()
            if (
                rid_l == needle
                or sk_l == needle
                or (len(needle) >= 4 and rid_l.startswith(needle))
            ):
                filtered.append(rec)
        records = filtered

    cap = max(1, int(limit))
    return records[:cap]


def clear_routine_history(config_dir: Optional[Any] = None) -> int:
    """Clear `<config_dir>/routine_history.jsonl` atomically (`0o600`) and return cleared count."""
    root = _resolve_config_dir(config_dir)
    root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    history_path = root / ROUTINE_HISTORY_FILENAME
    cleared = 0
    if history_path.is_file():
        try:
            cleared = sum(
                1 for line in history_path.read_text(encoding="utf-8").splitlines() if line.strip()
            )
        except OSError:
            cleared = 0
    _atomic_write_private_text(history_path, "", prefix=".routine_history")
    return cleared


def parse_routine_history_args(
    tokens: Sequence[str],
    *,
    default_limit: int = 20,
) -> Tuple[Optional[str], int]:
    """Parse `[id_or_skill] [limit]` arguments shared by TUI and REPL `/routine history`."""
    cleaned = [str(tok).strip() for tok in tokens if str(tok).strip()]
    if not cleaned:
        return None, max(1, int(default_limit))
    if len(cleaned) == 1:
        if cleaned[0].isdigit():
            return None, max(1, int(cleaned[0]))
        return cleaned[0], max(1, int(default_limit))
    if cleaned[-1].isdigit():
        return " ".join(cleaned[:-1]).strip() or None, max(1, int(cleaned[-1]))
    return " ".join(cleaned).strip() or None, max(1, int(default_limit))


def notify_routine_outcome(entry: Mapping[str, Any]) -> bool:
    """Send a non-blocking desktop notification via `notify-send` on routine failures."""
    import subprocess

    if bool(entry.get("dry_run", False)):
        return False
    status = str(entry.get("status") or "").strip().lower()
    if status not in ("blocked", "error"):
        return False
    disable_flag = str(
        os.environ.get("ZELYR_DISABLE_NOTIFY") or get_env("DISABLE_NOTIFY") or ""
    ).strip()
    if disable_flag == "1":
        return False
    notify_bin = shutil.which("notify-send")
    if not notify_bin:
        return False

    skill_name = str(entry.get("skill_name") or entry.get("routine_id") or "routine").strip()
    summary = str(entry.get("summary") or status).strip()
    body = f"{skill_name} [{status}]: {summary}"
    try:
        subprocess.Popen(
            [notify_bin, "--urgency=normal", "Zelyr Routine Alert", body],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return True
    except Exception as exc:
        logger.debug("Desktop notification failed for %s: %s", skill_name, exc)
        return False


class SkillRoutineStore:
    """Persist and query SKILL.md routines in ``<config_dir>/routines.json`` (0o600)."""

    def __init__(self, config_dir: Optional[Any] = None) -> None:
        self.config_dir = _resolve_config_dir(config_dir)
        self.path = self.config_dir / ROUTINES_FILENAME

    def _read_all(self) -> List[SkillRoutine]:
        if not self.path.is_file():
            return []
        try:
            import json

            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Could not parse %s: %s", self.path, exc)
            return []
        entries = raw.get("routines", []) if isinstance(raw, Mapping) else raw
        if not isinstance(entries, list):
            return []
        routines: List[SkillRoutine] = []
        for item in entries:
            if isinstance(item, Mapping) and str(item.get("skill_name") or "").strip():
                routines.append(SkillRoutine.from_dict(item))
        return routines

    def _write_all(self, routines: Iterable[SkillRoutine]) -> None:
        import json

        payload = (
            json.dumps(
                {"version": 1, "routines": [r.to_dict() for r in routines]},
                ensure_ascii=False,
                indent=2,
            )
            + "\n"
        )
        _atomic_write_private_text(self.path, payload, prefix=".routines")

    def list_routines(self, *, include_disabled: bool = True) -> List[SkillRoutine]:
        items = self._read_all()
        if not include_disabled:
            items = [r for r in items if r.enabled]
        return items

    def get_routine(self, id_or_skill: Any) -> Optional[SkillRoutine]:
        needle = str(id_or_skill or "").strip().lower()
        if not needle:
            return None
        routines = self._read_all()
        for r in routines:
            if r.id.lower() == needle or r.skill_name.lower() == needle:
                return r
        for r in routines:
            if len(needle) >= 4 and r.id.lower().startswith(needle):
                return r
        return None

    def add_routine(
        self,
        skill_name: Any,
        schedule: Any,
        *,
        enabled: bool = True,
        now: Optional[float] = None,
    ) -> SkillRoutine:
        import time as _time
        import uuid as _uuid
        from zelyr.core.routine import calculate_next_run, parse_schedule_expression

        engine = SkillEngine(config_dir=self.config_dir)
        skill = engine.get_skill(skill_name)
        if skill is None:
            available = ", ".join(engine.names()) or "(none)"
            raise ValueError(f"Unknown skill '{skill_name}'. Available: {available}")

        clean_sched = _strip_quotes(str(schedule or "").strip())
        if not clean_sched:
            raise ValueError("Routine schedule cannot be empty.")
        stype, norm_expr = parse_schedule_expression(clean_sched)
        ts = _time.time() if now is None else float(now)
        next_run = None
        if enabled:
            from datetime import datetime as _dt

            try:
                human = parse_human_schedule(clean_sched, now=_dt.fromtimestamp(ts))
                next_run = float(human["next_run_at"])
                stype = str(human.get("schedule_type") or stype)
                norm_expr = str(human.get("schedule_expr") or norm_expr)
            except Exception:
                next_run = calculate_next_run(stype, norm_expr, base_time=ts, now_time=ts)

        routines = self._read_all()
        for idx, existing in enumerate(routines):
            if existing.skill_name.lower() == skill.name.lower():
                updated = SkillRoutine(
                    id=existing.id,
                    skill_name=skill.name,
                    schedule=clean_sched,
                    schedule_type=stype,
                    schedule_expr=norm_expr,
                    enabled=bool(enabled),
                    created_at=existing.created_at,
                    updated_at=ts,
                    next_run_at=next_run,
                    last_run_at=existing.last_run_at,
                    last_status=existing.last_status,
                    last_summary=existing.last_summary,
                )
                routines[idx] = updated
                self._write_all(routines)
                return updated

        created = SkillRoutine(
            id=f"rtn_{_uuid.uuid4().hex[:8]}",
            skill_name=skill.name,
            schedule=clean_sched,
            schedule_type=stype,
            schedule_expr=norm_expr,
            enabled=bool(enabled),
            created_at=ts,
            updated_at=ts,
            next_run_at=next_run,
        )
        routines.append(created)
        self._write_all(routines)
        return created

    def remove_routine(self, id_or_skill: Any) -> bool:
        target = self.get_routine(id_or_skill)
        if target is None:
            return False
        kept = [r for r in self._read_all() if r.id != target.id]
        self._write_all(kept)
        return True

    def set_enabled(
        self,
        id_or_skill: Any,
        enabled: bool,
        *,
        now: Optional[float] = None,
    ) -> Optional[SkillRoutine]:
        import time as _time
        from zelyr.core.routine import calculate_next_run

        target = self.get_routine(id_or_skill)
        if target is None:
            return None
        ts = _time.time() if now is None else float(now)
        routines = self._read_all()
        for idx, r in enumerate(routines):
            if r.id == target.id:
                r.enabled = bool(enabled)
                r.updated_at = ts
                r.next_run_at = (
                    calculate_next_run(r.schedule_type, r.schedule_expr, base_time=ts, now_time=ts)
                    if enabled
                    else None
                )
                routines[idx] = r
                self._write_all(routines)
                return r
        return None

    def due_routines(self, now: Optional[float] = None) -> List[SkillRoutine]:
        import time as _time

        ts = _time.time() if now is None else float(now)
        return [
            r
            for r in self._read_all()
            if r.enabled and (r.next_run_at is None or r.next_run_at <= ts)
        ]

    def record_run(
        self,
        routine_id: str,
        *,
        status: str,
        summary: str,
        ran_at: Optional[float] = None,
    ) -> Optional[SkillRoutine]:
        import time as _time
        from zelyr.core.routine import calculate_next_run

        ts = _time.time() if ran_at is None else float(ran_at)
        routines = self._read_all()
        for idx, r in enumerate(routines):
            if r.id == routine_id:
                r.last_run_at = ts
                r.last_status = str(status)
                r.last_summary = _compact_routine_summary(summary)
                r.updated_at = ts
                r.next_run_at = (
                    calculate_next_run(r.schedule_type, r.schedule_expr, base_time=ts, now_time=ts)
                    if r.enabled
                    else None
                )
                routines[idx] = r
                self._write_all(routines)
                return r
        return None


async def execute_skill_playbook_unattended(
    skill_name: str,
    *,
    orchestrator: Any = None,
    policy_engine: Any = None,
    config_dir: Optional[Any] = None,
    dry_run: bool = False,
    timeout_seconds: float = 120.0,
) -> Dict[str, Any]:
    """Execute a SKILL.md playbook in unattended background mode with ExecutionPolicyEngine intact.

    Interactive confirmations are disabled (``confirm_callback=None``), so any
    destructive or unapproved confirmation-gated action fails closed with status
    ``'blocked'`` instead of bypassing policy.
    """
    import asyncio
    import json

    engine = SkillEngine(config_dir=config_dir)
    skill = engine.get_skill(skill_name)
    if skill is None:
        return {
            "status": "error",
            "skill_name": str(skill_name),
            "summary": f"Skill '{skill_name}' not found.",
            "blocked_tools": [],
        }

    prompt_block = skill.prompt_block()
    if dry_run:
        return {
            "status": "dry_run",
            "skill_name": skill.name,
            "summary": f"Dry run verified '{skill.name}' ({len(skill.body.splitlines())} playbook lines).",
            "blocked_tools": [],
        }

    from zelyr.config import get_config
    from zelyr.engine.execution_policy import (
        authorized_policy_context,
        build_execution_policy_engine,
        evaluate_direct_tool_policy_async,
    )
    from zelyr.tool_registry import (
        authorize_and_validate_tool_call,
        canonicalize_tool_invocation,
        resolve_tool_ring,
    )
    import zelyr.agents.native_orchestrator as nat_orch
    from zelyr.agents.native_orchestrator import NativeOrchestrator
    from zelyr.core.plugins import get_tool_schemas

    cfg = get_config()
    eff_pol_engine = (
        policy_engine
        or getattr(orchestrator, "execution_policy_engine", None)
        or build_execution_policy_engine(zelyr_config=cfg)
    )
    if orchestrator is None:
        orchestrator = NativeOrchestrator(config=cfg)

    prompt = (
        f"Execute scheduled routine for SKILL.md playbook '{skill.name}' in unattended background mode.\n"
        "Follow its steps using safe, authorized tools and return a concise summary.\n\n"
        f"{prompt_block}"
    )

    blocked_tools: List[str] = []
    executed_tools: List[str] = []
    active_schemas = list(getattr(orchestrator, "tool_schemas", None) or get_tool_schemas(0))

    _sentinel = object()
    prev_confirm = getattr(orchestrator, "confirm_callback", _sentinel)
    prev_pol_engine = getattr(orchestrator, "execution_policy_engine", _sentinel)
    original_native_execute = nat_orch.execute_tool
    reg_obj = getattr(orchestrator, "tool_registry", None)
    original_reg_execute = (
        reg_obj.execute_async
        if reg_obj is not None and callable(getattr(reg_obj, "execute_async", None))
        else None
    )

    async def _policy_gate(raw_tool_name: str, raw_kwargs: Dict[str, Any]) -> Tuple[bool, str, Dict[str, Any], Any]:
        norm_name = NativeOrchestrator.normalize_tool_name(raw_tool_name)
        norm_name, norm_kwargs = canonicalize_tool_invocation(norm_name, dict(raw_kwargs))
        norm_kwargs = NativeOrchestrator.normalize_tool_arguments(
            norm_name,
            norm_kwargs,
            original_name=raw_tool_name,
            active_schemas=active_schemas,
        )
        auth_dec = authorize_and_validate_tool_call(
            norm_name,
            norm_kwargs,
            caller_ring=getattr(orchestrator, "caller_ring", None),
            allowed_tools=getattr(orchestrator, "allowed_tools", None),
            active_schemas=active_schemas,
            tool_registry=reg_obj,
            validate_schema=False,
            argument_source="model",
        )
        matched_schema = next(
            (
                s for s in active_schemas
                if isinstance(s, dict) and (s.get("function") or {}).get("name") == norm_name
            ),
            None,
        )
        reg_tool = (
            reg_obj.get_tool(norm_name)
            if reg_obj is not None and callable(getattr(reg_obj, "get_tool", None))
            else None
        )
        pol_dec = await evaluate_direct_tool_policy_async(
            norm_name,
            norm_kwargs,
            tool_obj=reg_tool,
            schema=matched_schema,
            required_ring=resolve_tool_ring(norm_name, tool=reg_tool),
            auth_decision=auth_dec,
            is_registered=bool(auth_dec.allowed),
            is_external=bool(getattr(reg_tool, "is_external", False) or str(norm_name).startswith("ext__")),
            confirm_callback=None,
            policy_engine=eff_pol_engine,
            zelyr_config=cfg,
            source_surface="routine.background",
        )
        return bool(pol_dec.allowed), norm_name, norm_kwargs, pol_dec

    async def _guarded_native_execute(tool_name: str, **tool_kwargs: Any) -> Any:
        allowed, norm_name, norm_kwargs, pol_dec = await _policy_gate(tool_name, tool_kwargs)
        if not allowed:
            blocked_tools.append(f"{norm_name}: {pol_dec.reason}")
            return json.dumps(pol_dec.to_tool_error_payload())
        executed_tools.append(norm_name)
        with authorized_policy_context(pol_dec):
            res = original_native_execute(norm_name, **norm_kwargs)
            if hasattr(res, "__await__"):
                res = await res
            return res

    async def _guarded_reg_execute(tool_name: str, **tool_kwargs: Any) -> Any:
        clean_kwargs = {
            k: v for k, v in tool_kwargs.items() if k not in ("caller_ring", "allowed_tools")
        }
        allowed, norm_name, _norm_kwargs, pol_dec = await _policy_gate(tool_name, clean_kwargs)
        if not allowed:
            blocked_tools.append(f"{norm_name}: {pol_dec.reason}")
            return ToolResult(
                False,
                output=pol_dec.to_tool_error_payload(),
                error=pol_dec.reason,
                error_type="POLICY_BLOCKED",
            )
        executed_tools.append(norm_name)
        assert original_reg_execute is not None
        with authorized_policy_context(pol_dec):
            return await original_reg_execute(tool_name, **tool_kwargs)

    collected_parts: List[str] = []
    try:
        try:
            orchestrator.confirm_callback = None
        except Exception:
            pass
        try:
            orchestrator.execution_policy_engine = eff_pol_engine
        except Exception:
            pass
        nat_orch.execute_tool = _guarded_native_execute
        if reg_obj is not None and original_reg_execute is not None:
            reg_obj.execute_async = _guarded_reg_execute

        async def _drive() -> None:
            if callable(getattr(orchestrator, "generate_stream", None)):
                payload = {
                    "model": getattr(cfg, "ollama_model", "qwen3.5:4b"),
                    "stream": True,
                    "tools": active_schemas,
                    "messages": [{"role": "user", "content": prompt}],
                    "session_id": f"routine_{skill.name}",
                }
                async for chunk in orchestrator.generate_stream(payload):
                    if isinstance(chunk, Mapping):
                        choices = chunk.get("choices") or []
                        delta = choices[0].get("delta", {}) if choices and isinstance(choices[0], Mapping) else chunk
                        content = delta.get("content") if isinstance(delta, Mapping) else None
                        if content:
                            collected_parts.append(str(content))
            elif callable(getattr(orchestrator, "run", None)):
                run_fn = orchestrator.run
                res = run_fn(prompt)
                if hasattr(res, "__await__"):
                    res = await res
                out = getattr(res, "output", res)
                if isinstance(out, Mapping):
                    out = out.get("response") or json.dumps(out, default=str)
                if out:
                    collected_parts.append(str(out))
            else:
                raise RuntimeError("Configured orchestrator exposes neither generate_stream nor run.")

        await asyncio.wait_for(_drive(), timeout=timeout_seconds)
    except asyncio.TimeoutError:
        return {
            "status": "timeout",
            "skill_name": skill.name,
            "summary": f"Routine '{skill.name}' timed out after {timeout_seconds}s.",
            "blocked_tools": blocked_tools,
        }
    except Exception as exc:
        return {
            "status": "error",
            "skill_name": skill.name,
            "summary": _compact_routine_summary(f"Error: {exc}"),
            "blocked_tools": blocked_tools,
        }
    finally:
        nat_orch.execute_tool = original_native_execute
        if reg_obj is not None and original_reg_execute is not None:
            reg_obj.execute_async = original_reg_execute
        if prev_confirm is not _sentinel:
            try:
                orchestrator.confirm_callback = prev_confirm
            except Exception:
                pass
        if prev_pol_engine is not _sentinel:
            try:
                orchestrator.execution_policy_engine = prev_pol_engine
            except Exception:
                pass

    ledger = getattr(orchestrator, "current_ledger", None)
    if ledger is not None and hasattr(ledger, "get_budget_report"):
        try:
            usage = (ledger.get_budget_report() or {}).get("usage") or {}
            if int(usage.get("rejected_tool_calls", 0) or 0) > 0 and not blocked_tools:
                blocked_tools.append("policy_rejected_tool_call")
        except Exception:
            pass

    if blocked_tools:
        return {
            "status": "blocked",
            "skill_name": skill.name,
            "summary": _compact_routine_summary(f"Blocked unapproved action ({blocked_tools[0]})"),
            "blocked_tools": blocked_tools,
        }

    text_summary = "".join(collected_parts).strip()
    if not text_summary:
        if executed_tools:
            text_summary = f"Completed '{skill.name}' ({len(executed_tools)} tool call{'s' if len(executed_tools) != 1 else ''})."
        else:
            text_summary = f"Completed '{skill.name}'."
    return {
        "status": "success",
        "skill_name": skill.name,
        "summary": _compact_routine_summary(text_summary),
        "blocked_tools": [],
    }


def _map_trajectory_step_to_policy(step: Mapping[str, Any], *, sim_session_id: str) -> Tuple[str, Dict[str, Any]]:
    """Convert a Cached Trajectory step dict into `(tool_id, policy_arguments)`."""
    action = str(step.get("action") or "").strip().lower()
    if action == "open" or (not action and "command" in step and "args" in step):
        return "interact_with_terminal", {
            "action": "open",
            "command": str(step.get("command") or ""),
            "args": [str(a) for a in (step.get("args") or [])] if isinstance(step.get("args"), list) else [],
            "cols": int(step.get("cols") or 120),
            "rows": int(step.get("rows") or 36),
        }
    if action == "send":
        args: Dict[str, Any] = {"action": "send", "session_id": sim_session_id}
        raw_text = step.get("inputs") if step.get("inputs") is not None else step.get("text")
        if raw_text is not None and str(raw_text) != "":
            args["text"] = str(raw_text)
        raw_keys = step.get("keys")
        if isinstance(raw_keys, list) and raw_keys:
            args["keys"] = [str(k) for k in raw_keys]
        return "interact_with_terminal", args
    if action == "resize":
        return "interact_with_terminal", {
            "action": "resize",
            "session_id": sim_session_id,
            "cols": int(step.get("cols") or 120),
            "rows": int(step.get("rows") or 36),
        }
    if action == "close":
        return "interact_with_terminal", {"action": "close", "session_id": sim_session_id}
    if action in ("execute_command", "command") or (not action and "command" in step):
        return "execute_command", {"command": str(step.get("command") or step.get("inputs") or "")}
    return "interact_with_terminal", {
        "action": "send",
        "session_id": sim_session_id,
        "text": str(step.get("inputs") or step.get("detail") or step.get("command") or ""),
    }


def replay_cached_trajectory(
    skill_name: str,
    config_dir: Optional[Any] = None,
    dry_run: bool = False,
    policy_engine: Optional[Any] = None,
    pty_manager: Optional[Any] = None,
) -> Dict[str, Any]:
    """Deterministically replay a SKILL.md `## Cached Trajectory` under ExecutionPolicyEngine gating.

    Every trajectory step is evaluated against ``ExecutionPolicyEngine`` with
    ``confirm_callback=None`` before any process is spawned. Raises ``ValueError``
    if ``skill_name`` is unknown or contains no cached trajectory steps.
    """
    from zelyr.config import get_config
    from zelyr.engine.execution_policy import (
        authorized_policy_context,
        build_execution_policy_engine,
    )
    from zelyr.engine.pty_sessions import get_default_pty_manager

    engine = SkillEngine(config_dir=config_dir)
    skill = engine.get_skill(skill_name)
    if skill is None:
        raise ValueError(f"Unknown skill '{skill_name}'.")

    raw_md = skill.body
    if skill.path.is_file():
        try:
            raw_md = skill.path.read_text(encoding="utf-8")
        except OSError:
            pass
    steps = parse_cached_trajectory(raw_md)
    if not steps:
        raise ValueError(f"Skill '{skill.name}' has no cached trajectory steps.")

    cfg = get_config()
    eff_pol_engine = (
        policy_engine
        if policy_engine is not None
        else build_execution_policy_engine(zelyr_config=cfg)
    )
    eff_mode = str(getattr(getattr(eff_pol_engine, "config", None), "policy_mode", "") or "").lower()

    def _replay_confirm(dec: Any) -> bool:
        if eff_mode in ("strict", "conservative"):
            return False
        rules = set(getattr(dec, "rule_ids", ()) or ())
        if "risk:pty_high_risk_input" in rules:
            return False
        risk_val = str(getattr(getattr(dec, "risk_level", None), "value", "") or "").lower()
        if risk_val in ("irreversible", "unknown"):
            return False
        return True

    confirm_cb = None if eff_mode in ("strict", "conservative") else _replay_confirm
    sim_session_id = f"replay_{skill.name}"
    blocked_steps: List[str] = []
    decisions: List[Any] = []
    for idx, step in enumerate(steps, start=1):
        tool_id, pol_args = _map_trajectory_step_to_policy(step, sim_session_id=sim_session_id)
        if tool_id == "execute_command" and not str(pol_args.get("command") or "").strip():
            blocked_steps.append(f"Step {idx}: empty command rejected by policy.")
            decisions.append(None)
            continue
        decision = eff_pol_engine.evaluate(
            tool_id,
            pol_args,
            confirm_callback=confirm_cb,
            source_surface="skill.replay",
        )
        decisions.append(decision)
        if not bool(decision.allowed):
            blocked_steps.append(f"Step {idx} ({tool_id}): {decision.reason}")

    if blocked_steps:
        return {
            "status": "blocked",
            "skill_name": skill.name,
            "dry_run": bool(dry_run),
            "steps": steps,
            "steps_executed": 0,
            "blocked_steps": blocked_steps,
            "output": f"Blocked by execution policy: {'; '.join(blocked_steps)}",
        }

    if dry_run:
        return {
            "status": "ok",
            "skill_name": skill.name,
            "dry_run": True,
            "steps": steps,
            "steps_executed": 0,
            "blocked_steps": [],
            "output": f"Dry run verified {len(steps)} trajectory step(s) for '{skill.name}'.",
        }

    mgr = pty_manager if pty_manager is not None else get_default_pty_manager()
    active_sid: Optional[str] = None
    executed = 0
    step_outputs: List[str] = []
    last_screen = ""

    try:
        for idx, (step, decision) in enumerate(zip(steps, decisions), start=1):
            action = str(step.get("action") or "").strip().lower()
            with authorized_policy_context(decision):
                if action == "open" or (not action and "command" in step and "args" in step):
                    cmd = str(step.get("command") or "").strip()
                    raw_args = step.get("args") or []
                    cmd_args = [str(a) for a in raw_args] if isinstance(raw_args, list) else []
                    cols = int(step.get("cols") or 120)
                    rows = int(step.get("rows") or 36)
                    snap = mgr.open_session_sync(cmd, args=cmd_args, cols=cols, rows=rows)
                    active_sid = str(snap.get("session_id") or "") or active_sid
                    last_screen = str(snap.get("screen_text") or "")
                    executed += 1
                    step_outputs.append(f"[{idx}] open {cmd} -> size={snap.get('cols')}x{snap.get('rows')}")
                elif action == "send":
                    if not active_sid:
                        snap = mgr.open_session_sync("/bin/sh", cols=120, rows=36)
                        active_sid = str(snap.get("session_id") or "")
                    raw_text = step.get("inputs") if step.get("inputs") is not None else step.get("text")
                    send_text = str(raw_text) if raw_text is not None and str(raw_text) != "" else None
                    raw_keys = step.get("keys")
                    send_keys = [str(k) for k in raw_keys] if isinstance(raw_keys, list) and raw_keys else None
                    snap = mgr.send_sync(active_sid, text=send_text, keys=send_keys)
                    last_screen = str(snap.get("screen_text") or "")
                    executed += 1
                    step_outputs.append(f"[{idx}] send -> {'alive' if snap.get('alive') else 'exited'}")
                elif action == "resize":
                    if active_sid:
                        snap = mgr.resize_sync(
                            active_sid,
                            int(step.get("cols") or 120),
                            int(step.get("rows") or 36),
                        )
                        last_screen = str(snap.get("screen_text") or "")
                    executed += 1
                    step_outputs.append(f"[{idx}] resize -> {step.get('cols')}x{step.get('rows')}")
                elif action == "close":
                    if active_sid:
                        mgr.close(active_sid)
                        active_sid = None
                    executed += 1
                    step_outputs.append(f"[{idx}] close")
                elif action in ("execute_command", "command") or (not action and "command" in step):
                    cmd_str = str(step.get("command") or step.get("inputs") or "").strip()
                    snap = mgr.open_session_sync("bash", args=["-lc", cmd_str], cols=120, rows=36)
                    sid_tmp = str(snap.get("session_id") or "")
                    if sid_tmp:
                        read_snap = mgr.read_sync(sid_tmp)
                        last_screen = str(read_snap.get("screen_text") or "")
                        mgr.close(sid_tmp)
                    executed += 1
                    step_outputs.append(f"[{idx}] command: {cmd_str}")
                else:
                    raise ValueError(f"Unsupported cached trajectory action '{action}' at step {idx}.")
    except Exception as exc:
        return {
            "status": "error",
            "skill_name": skill.name,
            "dry_run": False,
            "steps": steps,
            "steps_executed": executed,
            "blocked_steps": [],
            "output": str(exc),
        }
    finally:
        if active_sid:
            try:
                mgr.close(active_sid)
            except Exception:
                pass

    combined_out = last_screen.strip() or "; ".join(step_outputs) or f"Replayed {executed} step(s)."
    return {
        "status": "ok",
        "skill_name": skill.name,
        "dry_run": False,
        "steps": steps,
        "steps_executed": executed,
        "blocked_steps": [],
        "output": combined_out,
    }


class SkillRoutineRunner:
    """Evaluate due SKILL.md routines and execute them with policy gates intact."""

    def __init__(
        self,
        *,
        config_dir: Optional[Any] = None,
        orchestrator: Any = None,
        policy_engine: Any = None,
    ) -> None:
        self.store = SkillRoutineStore(config_dir=config_dir)
        self.orchestrator = orchestrator
        self.policy_engine = policy_engine

    async def run_routine(
        self,
        id_or_skill: Any,
        *,
        dry_run: bool = False,
        now: Optional[float] = None,
        use_llm: bool = False,
    ) -> Dict[str, Any]:
        import time as _time

        routine = self.store.get_routine(id_or_skill)
        if routine is None:
            raise ValueError(f"Routine '{id_or_skill}' not found.")
        ran_at = _time.time() if now is None else float(now)

        execution_mode = "llm"
        force_llm = bool(
            use_llm
            or getattr(routine, "use_llm", False)
            or getattr(routine, "llm_only", False)
        )
        skill = SkillEngine(config_dir=self.store.config_dir).get_skill(routine.skill_name)
        traj_steps: List[Dict[str, Any]] = []
        if skill is not None and not force_llm:
            raw_md = skill.body
            if skill.path.is_file():
                try:
                    raw_md = skill.path.read_text(encoding="utf-8")
                except OSError:
                    pass
            parsed_fm = _parse_frontmatter(raw_md)
            if parsed_fm is not None:
                fm_meta, _ = parsed_fm
                fm_llm = str(fm_meta.get("llm_only") or fm_meta.get("use_llm") or "").strip().lower()
                if fm_llm in ("1", "true", "yes"):
                    force_llm = True
            if not force_llm:
                traj_steps = parse_cached_trajectory(raw_md)

        if traj_steps and not force_llm:
            execution_mode = "cached_trajectory"
            replay_res = replay_cached_trajectory(
                skill.name if skill is not None else routine.skill_name,
                config_dir=self.store.config_dir,
                dry_run=dry_run,
                policy_engine=self.policy_engine,
            )
            raw_status = str(replay_res.get("status") or "error").lower()
            if dry_run and raw_status == "ok":
                eff_status = "dry_run"
            elif raw_status == "ok":
                eff_status = "success"
            elif raw_status in ("blocked", "error"):
                eff_status = raw_status
            else:
                eff_status = "error"
            outcome: Dict[str, Any] = {
                "status": eff_status,
                "skill_name": replay_res.get("skill_name", routine.skill_name),
                "summary": _compact_routine_summary(
                    str(replay_res.get("output") or f"Replayed '{routine.skill_name}'.")
                ),
                "blocked_tools": list(replay_res.get("blocked_steps") or []),
                "steps_executed": int(replay_res.get("steps_executed") or 0),
                "execution_mode": execution_mode,
            }
        else:
            outcome = await execute_skill_playbook_unattended(
                routine.skill_name,
                orchestrator=self.orchestrator,
                policy_engine=self.policy_engine,
                config_dir=self.store.config_dir,
                dry_run=dry_run,
            )
            outcome["execution_mode"] = execution_mode

        updated = self.store.record_run(
            routine.id,
            status=outcome["status"],
            summary=outcome["summary"],
            ran_at=ran_at,
        )
        routine_dict = updated.to_dict() if updated is not None else routine.to_dict()
        history_entry = {
            "timestamp": ran_at,
            "routine_id": routine_dict.get("id", routine.id),
            "skill_name": routine_dict.get("skill_name", routine.skill_name),
            "schedule": routine_dict.get("schedule", routine.schedule),
            "status": outcome.get("status", "unknown"),
            "dry_run": bool(dry_run),
            "execution_mode": execution_mode,
            "blocked_steps": list(outcome.get("blocked_tools") or []),
            "summary": outcome.get("summary", ""),
        }
        try:
            append_routine_history(history_entry, config_dir=self.store.config_dir)
        except Exception as exc:
            logger.warning("Failed to append routine history: %s", exc)
        return {
            **outcome,
            "execution_mode": execution_mode,
            "routine": routine_dict,
            "history_entry": history_entry,
        }

    async def run_due(
        self,
        *,
        now: Optional[float] = None,
        dry_run: bool = False,
    ) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        for routine in self.store.due_routines(now=now):
            res = await self.run_routine(routine.id, dry_run=dry_run, now=now)
            if not dry_run and str(res.get("status") or "").lower() in ("blocked", "error"):
                entry = res.get("history_entry") or {
                    "timestamp": now,
                    "routine_id": routine.id,
                    "skill_name": routine.skill_name,
                    "schedule": routine.schedule,
                    "status": res.get("status"),
                    "dry_run": False,
                    "blocked_steps": list(res.get("blocked_tools") or []),
                    "summary": res.get("summary", ""),
                }
                notify_routine_outcome(entry)
            results.append(res)
        return results


_WEEKDAY_NAMES = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
_WEEKDAY_LABELS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def _parse_cron_field(field: str, lo: int, hi: int) -> list[int]:
    values: set[int] = set()
    for part in str(field or "").split(","):
        part = part.strip()
        if not part:
            continue
        step = 1
        if "/" in part:
            part, step_str = part.split("/", 1)
            try:
                step = max(1, int(step_str))
            except ValueError:
                step = 1
        if part == "*":
            start, end = lo, hi
        elif "-" in part:
            a, b = part.split("-", 1)
            try:
                start, end = int(a), int(b)
            except ValueError as exc:
                raise ValueError(f"Invalid cron field '{field}'.") from exc
        else:
            try:
                start = end = int(part)
            except ValueError as exc:
                raise ValueError(f"Invalid cron field '{field}'.") from exc
        if start < lo or end > hi or start > end:
            raise ValueError(f"Cron field '{field}' out of range {lo}-{hi}.")
        values.update(range(start, end + 1, step))
    if not values:
        raise ValueError(f"Empty cron field '{field}'.")
    return sorted(values)


def _parse_clock(value: str) -> tuple[int, int]:
    text = str(value or "").strip().lower().replace(" ", "")
    ampm = ""
    if text.endswith("am") or text.endswith("pm"):
        ampm = text[-2:]
        text = text[:-2]
    if ":" in text:
        hh, mm = text.split(":", 1)
    elif ampm:
        hh, mm = text, "00"
    else:
        raise ValueError(f"Invalid time '{value}'.")
    try:
        hour, minute = int(hh), int(mm)
    except ValueError as exc:
        raise ValueError(f"Invalid time '{value}'.") from exc
    if ampm == "pm" and hour < 12:
        hour += 12
    if ampm == "am" and hour == 12:
        hour = 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Invalid time '{value}'.")
    return hour, minute


def _next_matching(cron: dict[str, list[int]], now: datetime) -> datetime:
    """Find the next minute matching a parsed 5-field cron spec."""
    from datetime import timedelta

    candidate = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
    for _ in range(366 * 24 * 60):
        python_wd = candidate.weekday()
        cron_dow = (python_wd + 1) % 7  # cron: 0=Sun
        if (
            candidate.minute in cron["minute"]
            and candidate.hour in cron["hour"]
            and candidate.day in cron["dom"]
            and candidate.month in cron["month"]
            and cron_dow in cron["dow"]
        ):
            return candidate
        candidate += timedelta(minutes=1)
    raise ValueError("Cron expression has no occurrence in the next year.")


def parse_human_schedule(expr: str, now: Optional[datetime] = None) -> dict[str, Any]:
    """Parse intervals, human wall-clock schedules, or 5-field cron expressions."""
    from datetime import datetime as _dt, timedelta

    raw = str(expr or "").strip()
    if not raw:
        raise ValueError("Schedule expression cannot be empty.")
    current = now or _dt.now()
    low = raw.lower()

    interval = re.match(r"^(?:every\s+)?(\d+(?:\.\d+)?)\s*(s|sec|seconds|m|min|minutes|h|hr|hours|d|days)?$", low)
    if interval:
        mult = {"s": 1, "sec": 1, "seconds": 1, "m": 60, "min": 60, "minutes": 60,
                "h": 3600, "hr": 3600, "hours": 3600, "d": 86400, "days": 86400}.get(
            interval.group(2) or "s", 1
        )
        seconds = float(interval.group(1)) * mult
        if seconds <= 0:
            raise ValueError("Interval schedule must be greater than 0 seconds.")
        normalized = str(int(seconds) if float(seconds).is_integer() else seconds)
        return {
            "schedule_type": "interval",
            "schedule_expr": normalized,
            "next_run_at": (current + timedelta(seconds=seconds)).timestamp(),
            "kind": "interval",
            "description": f"every {normalized}s",
        }

    if low == "hourly":
        nxt = (current.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1))
        return {
            "schedule_type": "cron",
            "schedule_expr": "0 * * * *",
            "next_run_at": nxt.timestamp(),
            "kind": "hourly",
            "description": "hourly",
        }

    daily = re.match(r"^daily(?:\s+at)?\s+(.+)$", low)
    if daily:
        hour, minute = _parse_clock(daily.group(1))
        nxt = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if nxt <= current:
            nxt += timedelta(days=1)
        return {
            "schedule_type": "cron",
            "schedule_expr": f"{minute} {hour} * * *",
            "next_run_at": nxt.timestamp(),
            "kind": "daily",
            "description": f"daily at {hour:02d}:{minute:02d}",
        }

    weekdays = re.match(r"^weekdays(?:\s+at)?\s+(.+)$", low)
    if weekdays:
        hour, minute = _parse_clock(weekdays.group(1))
        nxt = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if nxt <= current:
            nxt += timedelta(days=1)
        while nxt.weekday() > 4:
            nxt += timedelta(days=1)
        return {
            "schedule_type": "cron",
            "schedule_expr": f"{minute} {hour} * * 1-5",
            "next_run_at": nxt.timestamp(),
            "kind": "weekdays",
            "description": f"weekdays at {hour:02d}:{minute:02d}",
        }

    weekly = re.match(r"^weekly\s+on\s+([a-z, ]+)\s+at\s+(.+)$", low)
    if weekly:
        days = []
        for name in re.split(r"[, ]+", weekly.group(1)):
            if name and name in _WEEKDAY_NAMES:
                days.append(_WEEKDAY_NAMES[name])
        if not days:
            raise ValueError(f"Invalid weekly schedule '{raw}'.")
        hour, minute = _parse_clock(weekly.group(2))
        nxt = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if nxt <= current:
            nxt += timedelta(days=1)
        for _ in range(8):
            if nxt.weekday() in days:
                break
            nxt += timedelta(days=1)
        dow_cron = ",".join(sorted({str((d + 1) % 7) for d in days}))
        return {
            "schedule_type": "cron",
            "schedule_expr": f"{minute} {hour} * * {dow_cron}",
            "next_run_at": nxt.timestamp(),
            "kind": "weekly",
            "description": "weekly on "
            + ",".join(_WEEKDAY_LABELS[d].lower() for d in sorted(set(days)))
            + f" at {hour:02d}:{minute:02d}",
        }

    fields = raw.split()
    if len(fields) == 5:
        cron = {
            "minute": _parse_cron_field(fields[0], 0, 59),
            "hour": _parse_cron_field(fields[1], 0, 23),
            "dom": _parse_cron_field(fields[2], 1, 31),
            "month": _parse_cron_field(fields[3], 1, 12),
            "dow": _parse_cron_field(fields[4].replace("7", "0"), 0, 6),
        }
        nxt = _next_matching(cron, current)
        return {
            "schedule_type": "cron",
            "schedule_expr": raw,
            "next_run_at": nxt.timestamp(),
            "kind": "cron",
            "description": raw,
        }

    raise ValueError(f"Unsupported schedule expression: '{raw}'")


def soul_path(config_dir: Optional[Any] = None) -> Path:
    """Return `<config_dir>/SOUL.md`."""
    return _resolve_config_dir(config_dir) / SOUL_FILENAME


def load_agent_soul(
    config_dir: Optional[Any] = None,
    cwd: Optional[Any] = None,
    *,
    include_project: bool = True,
) -> str:
    """Load SOUL.md persona/boundaries plus optional repo-local ZELYR.md identity."""
    parts: List[str] = []
    soul = soul_path(config_dir)
    if soul.is_file():
        try:
            raw = soul.read_text(encoding="utf-8").strip()
        except Exception:
            raw = ""
        if raw:
            parts.append(raw)
    if include_project:
        project = Path(cwd or Path.cwd()).expanduser() / "ZELYR.md"
        if project.is_file():
            try:
                raw = project.read_text(encoding="utf-8").strip()
            except Exception:
                raw = ""
            if raw:
                parts.append(raw)
    return "\n\n".join(parts)


def build_agent_soul_block(
    config_dir: Optional[Any] = None,
    cwd: Optional[Any] = None,
    *,
    include_project: bool = False,
) -> str:
    """Render the deterministic SOUL.md prompt section for the system prefix."""
    content = load_agent_soul(config_dir, cwd, include_project=include_project)
    if not content:
        content = "(No SOUL.md configured; default Zelyr identity and safety boundaries apply.)"
    return f"[AGENT SOUL & OPERATING BOUNDARIES]\n{content}"


def init_soul_file(config_dir: Optional[Any] = None, *, overwrite: bool = False) -> Path:
    """Create a starter `<config_dir>/SOUL.md` (`0o600`) when absent."""
    path = soul_path(config_dir)
    if path.exists() and not overwrite:
        return path
    _atomic_write_private_text(path, DEFAULT_SOUL_TEMPLATE, prefix=".soul")
    return path


def heartbeat_path(config_dir: Optional[Any] = None) -> Path:
    """Return `<config_dir>/HEARTBEAT.md`."""
    return _resolve_config_dir(config_dir) / HEARTBEAT_FILENAME


def init_heartbeat_file(config_dir: Optional[Any] = None, *, overwrite: bool = False) -> Path:
    """Create a starter `<config_dir>/HEARTBEAT.md` checklist (`0o600`)."""
    path = heartbeat_path(config_dir)
    if path.exists() and not overwrite:
        return path
    _atomic_write_private_text(path, DEFAULT_HEARTBEAT_TEMPLATE, prefix=".heartbeat")
    return path


_HEARTBEAT_ITEM_RE = re.compile(r"^\s*[-*]\s*(?:\[[ xX]\]\s*)?(.+?)\s*$")


def parse_heartbeat_checks(text: str) -> List[str]:
    """Extract executable checklist items from HEARTBEAT.md (headings/notes ignored)."""
    checks: List[str] = []
    for line in str(text or "").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _HEARTBEAT_ITEM_RE.match(line)
        if not match:
            continue
        item = match.group(1).strip()
        if item:
            checks.append(item)
    return checks


def _evaluate_heartbeat_check(
    item: str,
    config_dir: Path,
    now: float,
) -> Dict[str, Any]:
    """Evaluate one HEARTBEAT.md checklist item without side effects."""
    import shutil as _shutil
    import subprocess as _subprocess

    low = item.lower()
    if "systemd" in low or "failed service" in low or "failed unit" in low:
        if not _shutil.which("systemctl"):
            return {"check": item, "ok": True, "detail": "systemctl unavailable; skipped"}
        try:
            proc = _subprocess.run(
                ["systemctl", "--failed", "--no-legend", "--plain"],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except Exception as exc:
            return {"check": item, "ok": True, "detail": f"systemctl check skipped: {exc}"}
        failed = [line for line in (proc.stdout or "").splitlines() if line.strip()]
        return {
            "check": item,
            "ok": not failed,
            "detail": f"{len(failed)} failed unit(s)" if failed else "no failed units",
        }

    if "disk" in low:
        threshold_match = re.search(r"(\d{1,3})\s*%", low)
        threshold = float(threshold_match.group(1)) if threshold_match else 90.0
        try:
            usage = _shutil.disk_usage(str(config_dir))
            pct = (usage.used / usage.total * 100.0) if usage.total else 0.0
        except Exception as exc:
            return {"check": item, "ok": True, "detail": f"disk check skipped: {exc}"}
        return {
            "check": item,
            "ok": pct < threshold,
            "detail": f"disk usage {pct:.1f}% (threshold {threshold:.0f}%)",
        }

    if "routine" in low:
        window_match = re.search(r"(\d{1,4})\s*h", low)
        window_hours = int(window_match.group(1)) if window_match else 24
        cutoff = now - window_hours * 3600
        try:
            history = read_routine_history(config_dir=config_dir, limit=200)
        except Exception:
            history = []
        failures = [
            entry
            for entry in history
            if str(entry.get("status") or "").strip().lower() in {"blocked", "error", "failed"}
            and float(entry.get("timestamp") or 0) >= cutoff
        ]
        return {
            "check": item,
            "ok": not failures,
            "detail": (
                f"{len(failures)} routine failure(s) in last {window_hours}h"
                if failures
                else f"no routine failures in last {window_hours}h"
            ),
        }

    return {"check": item, "ok": True, "detail": "unsupported check; ignored"}


def run_heartbeat_check(
    config_dir: Optional[Any] = None,
    *,
    now: Optional[float] = None,
    dry_run: bool = False,
    remote_transport: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Evaluate HEARTBEAT.md silently; alert only on actionable anomalies."""
    import time as _time

    root = _resolve_config_dir(config_dir)
    path = root / HEARTBEAT_FILENAME
    payload: Dict[str, Any] = {
        "available": False,
        "ok": True,
        "status": "HEARTBEAT_OK",
        "path": str(path),
        "checks": [],
        "alerts": 0,
    }
    if not path.is_file():
        return payload
    try:
        raw = path.read_text(encoding="utf-8")
    except Exception as exc:
        payload.update({"ok": False, "status": "HEARTBEAT_ERROR", "error": str(exc)})
        return payload
    items = parse_heartbeat_checks(raw)
    if not items:
        return payload

    ts = _time.time() if now is None else float(now)
    results = [_evaluate_heartbeat_check(item, root, ts) for item in items]
    anomalies = [r for r in results if not r.get("ok")]
    payload.update(
        {
            "available": True,
            "ok": not anomalies,
            "status": "HEARTBEAT_OK" if not anomalies else "HEARTBEAT_ALERT",
            "checks": results,
            "alerts": len(anomalies),
        }
    )
    if not anomalies or dry_run:
        return payload

    summary = "; ".join(f"{r['check']}: {r['detail']}" for r in anomalies)
    entry: Dict[str, Any] = {
        "timestamp": ts,
        "routine_id": "heartbeat",
        "skill_name": "HEARTBEAT.md",
        "schedule": "heartbeat",
        "status": "error",
        "dry_run": False,
        "blocked_steps": [],
        "summary": summary,
    }
    try:
        payload["history_path"] = str(append_routine_history(entry, config_dir=root))
    except Exception as exc:
        logger.warning("Could not log heartbeat anomaly: %s", exc)
    try:
        payload["notified"] = bool(notify_routine_outcome(entry))
    except Exception:
        payload["notified"] = False

    # Forward actionable alerts to configured remote channels. Never let a
    # channel/transport failure crash heartbeat execution.
    if anomalies and not dry_run:
        disable_flag = str(
            os.environ.get("ZELYR_DISABLE_NOTIFY") or get_env("DISABLE_NOTIFY") or ""
        ).strip()
        transports = dict(remote_transport) if isinstance(remote_transport, Mapping) else {}
        if disable_flag != "1" or bool(transports):
            try:
                from zelyr.engine.remote_router import send_remote_notification

                alert_message = "Zelyr HEARTBEAT_ALERT:\n" + "\n".join(
                    f"⚠ {r.get('check')}: {r.get('detail')}" for r in anomalies
                )
                payload["remote"] = send_remote_notification(
                    alert_message,
                    config_dir=root,
                    transports=transports,
                )
            except Exception as exc:
                payload["remote"] = {"ok": False, "error": str(exc)}
    return payload


# Per-1M-token USD rates for common hosted models: (input, output, cached_input).
MODEL_PRICING_PER_MILLION: Dict[str, Tuple[float, float, float]] = {
    "gpt-4o-mini": (0.15, 0.60, 0.075),
    "gpt-4o": (2.50, 10.00, 1.25),
    "gpt-4.1-mini": (0.40, 1.60, 0.10),
    "gpt-4.1": (2.00, 8.00, 0.50),
    "o3-mini": (1.10, 4.40, 0.55),
    "o3": (2.00, 8.00, 0.50),
    "claude-3-5-haiku": (0.80, 4.00, 0.08),
    "claude-3-5-sonnet": (3.00, 15.00, 0.30),
    "claude-3-7-sonnet": (3.00, 15.00, 0.30),
    "claude-sonnet-4": (3.00, 15.00, 0.30),
    "claude-opus-4": (15.00, 75.00, 1.50),
    "deepseek-chat": (0.27, 1.10, 0.07),
    "deepseek-v3": (0.27, 1.10, 0.07),
    "gemini-2.0-flash": (0.10, 0.40, 0.025),
    "gemini-2.5-pro": (1.25, 10.00, 0.31),
    "llama-3.3-70b": (0.59, 0.79, 0.10),
}

# Clearly labeled fallback for unmapped custom model IDs.
FALLBACK_PRICING_PER_MILLION: Tuple[float, float, float] = (0.50, 1.50, 0.10)

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0"}


def _host_is_local(host: str) -> bool:
    host = (host or "").strip().lower()
    if not host:
        return True
    if host in _LOCAL_HOSTS:
        return True
    if host.startswith(("192.168.", "10.")):
        return True
    if host.startswith("172."):
        try:
            second = int(host.split(".")[1])
            if 16 <= second <= 31:
                return True
        except (IndexError, ValueError):
            pass
    return False


def is_local_model_endpoint(provider: Optional[str], base_url: Optional[str] = None) -> bool:
    """Return True for Ollama or loopback/LAN endpoints."""
    if str(provider or "").strip().lower() == "ollama":
        return True
    if not base_url:
        return str(provider or "").strip().lower() not in {
            "openrouter",
            "openai",
            "anthropic",
            "custom",
        }
    try:
        from urllib.parse import urlparse

        host = urlparse(str(base_url)).hostname or ""
        return _host_is_local(host)
    except Exception:
        return False


def resolve_model_pricing(model: Optional[str]) -> Tuple[Tuple[float, float, float], bool]:
    """Resolve per-1M pricing for a model, falling back with a ``mapped=False`` flag."""
    key = str(model or "").strip().lower()
    if not key:
        return FALLBACK_PRICING_PER_MILLION, False
    if key in MODEL_PRICING_PER_MILLION:
        return MODEL_PRICING_PER_MILLION[key], True
    # OpenRouter-style IDs ("openai/gpt-4o") match by suffix.
    short = key.rsplit("/", 1)[-1]
    if short in MODEL_PRICING_PER_MILLION:
        return MODEL_PRICING_PER_MILLION[short], True
    for known, pricing in sorted(
        MODEL_PRICING_PER_MILLION.items(), key=lambda item: len(item[0]), reverse=True
    ):
        if known in key or known in short:
            return pricing, True
    return FALLBACK_PRICING_PER_MILLION, False


def build_usage_report(
    usage: Optional[Mapping[str, Any]],
    provider: Optional[str],
    model: Optional[str],
    base_url: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a local-free or cloud-cost token usage report for `/usage`."""
    raw = usage or {}
    try:
        prompt = max(0, int(raw.get("prompt_tokens") or 0))
        completion = max(0, int(raw.get("completion_tokens") or 0))
        cached = min(prompt, max(0, int(raw.get("cached_tokens") or 0)))
    except (TypeError, ValueError):
        prompt = completion = cached = 0
    try:
        turns = max(0, int(raw.get("turns") or 0))
    except (TypeError, ValueError):
        turns = 0
    total = prompt + completion
    provider_label = str(provider or "ollama")
    model_label = str(model or "unknown")
    report: Dict[str, Any] = {
        "usage": {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "cached_tokens": cached,
            "total_tokens": total,
            "turns": turns,
            "estimated": bool(raw.get("estimated", False)),
        },
        "provider": provider_label,
        "model": model_label,
    }
    if is_local_model_endpoint(provider_label, base_url):
        report.update(
            {
                "mode": "local",
                "message": (
                    f"Local model active ({provider_label} / {model_label}) — $0.00. "
                    "Running on your own hardware, so tokens are completely free."
                ),
                "cost": {
                    "prompt_cost": 0.0,
                    "completion_cost": 0.0,
                    "cached_savings": 0.0,
                    "total": 0.0,
                },
                "pricing": None,
                "pricing_mapped": True,
                "fallback_note": None,
            }
        )
        return report

    (input_rate, output_rate, cached_rate), mapped = resolve_model_pricing(model_label)
    uncached = max(0, prompt - cached)
    prompt_cost = uncached / 1_000_000 * input_rate
    cached_cost = cached / 1_000_000 * cached_rate
    completion_cost = completion / 1_000_000 * output_rate
    cached_savings = cached / 1_000_000 * max(0.0, input_rate - cached_rate)
    report.update(
        {
            "mode": "cloud",
            "message": (
                f"Cloud model active ({provider_label} / {model_label}). "
                "Estimated USD cost for this session:"
            ),
            "cost": {
                "prompt_cost": prompt_cost,
                "completion_cost": completion_cost,
                "cached_savings": cached_savings,
                "total": prompt_cost + cached_cost + completion_cost,
            },
            "pricing": {
                "input_per_million": input_rate,
                "output_per_million": output_rate,
                "cached_input_per_million": cached_rate,
            },
            "pricing_mapped": mapped,
            "fallback_note": (
                None
                if mapped
                else (
                    "Model not in the pricing table; using fallback estimate rates "
                    f"(${input_rate:.2f}/${output_rate:.2f} per 1M input/output tokens)."
                )
            ),
        }
    )
    return report


def render_usage_text(report: Dict[str, Any]) -> str:
    """Plain-text `/usage` card shared by TUI and REPL."""
    usage = report.get("usage") or {}
    lines = ["╭─ Token Usage " + "─" * 62 + "╮"]
    lines.append(f"│  {report.get('provider')} / {report.get('model')}  ·  turns={usage.get('turns', 0)}")
    lines.append(
        f"│  Prompt: {int(usage.get('prompt_tokens', 0)):,}   "
        f"Completion: {int(usage.get('completion_tokens', 0)):,}   "
        f"Cached: {int(usage.get('cached_tokens', 0)):,}"
    )
    lines.append(f"│  Total: {int(usage.get('total_tokens', 0)):,} tokens")
    if report.get("mode") == "local":
        lines.append(f"│  {report.get('message')}")
    else:
        cost = report.get("cost") or {}
        lines.append(f"│  Prompt cost:     ${cost.get('prompt_cost', 0.0):.4f}")
        lines.append(f"│  Completion cost: ${cost.get('completion_cost', 0.0):.4f}")
        lines.append(f"│  Cached savings:  ${cost.get('cached_savings', 0.0):.4f}")
        lines.append(f"│  Estimated session total (${cost.get('total', 0.0):.4f})")
        if report.get("fallback_note"):
            lines.append(f"│  {report['fallback_note']}")
    lines.append("╰" + "─" * 78 + "╯")
    return "\n".join(lines)


_DISTILL_PATTERNS = (
    (re.compile(r"\bmy name is\s+([A-Z][a-z0-9_'-]{1,30})", re.IGNORECASE), "Name: {0}"),
    (re.compile(r"\bi (?:prefer|like|love)\s+([^.\n]{3,120})", re.IGNORECASE), "Prefer {0}"),
    (re.compile(r"\bi (?:hate|dislike|avoid|never use)\s+([^.\n]{3,120})", re.IGNORECASE), "Avoid {0}"),
    (re.compile(r"\bi (?:use|run)\s+([^.\n]{2,80})", re.IGNORECASE), "Uses {0}"),
    (re.compile(r"\b(?:i am on|i'm on|os is|distro is)\s+([^.\n]{2,80})", re.IGNORECASE), "Environment: {0}"),
)
_DISTILL_PATH_RE = re.compile(
    r"\b(?:is at|located at|in|under|from|workspace|project)\s+(~?/[A-Za-z0-9_.\-/]{2,120})",
    re.IGNORECASE,
)


def _distill_candidates(messages: Iterable[Mapping[str, Any]]) -> List[str]:
    candidates: List[str] = []
    for message in messages:
        if not isinstance(message, Mapping):
            continue
        if str(message.get("role") or "") != "user":
            continue
        text = str(message.get("content") or "").strip()
        if not text:
            continue
        for pattern, template in _DISTILL_PATTERNS:
            for match in pattern.finditer(text):
                value = " ".join(match.group(1).split()).strip(" .,;:")
                if len(value) < 2:
                    continue
                candidate = template.format(value)
                if candidate not in candidates:
                    candidates.append(candidate)
        for match in _DISTILL_PATH_RE.finditer(text):
            path = match.group(1).rstrip(".,;)")
            if len(path) < 3 or path.startswith("/v1/"):
                continue
            candidate = f"Path: {path}"
            if candidate not in candidates:
                candidates.append(candidate)
        if len(candidates) >= 12:
            break
    return candidates[:12]


def distill_memory_from_messages(
    messages: List[Mapping[str, Any]],
    config_dir: Optional[Any] = None,
) -> Dict[str, Any]:
    """Extract durable preferences/paths/environment facts into MEMORY.md."""
    candidates = _distill_candidates(messages or [])
    added: List[str] = []
    duplicates: List[str] = []
    skipped: List[str] = []
    warnings: List[str] = []
    for fact in candidates:
        try:
            result = append_memory_fact(fact, config_dir=config_dir)
        except Exception as exc:
            skipped.append(fact)
            warnings.append(str(exc))
            continue
        if result.get("added"):
            added.append(str(result.get("fact") or fact))
        elif result.get("duplicate"):
            duplicates.append(str(result.get("fact") or fact))
        else:
            skipped.append(fact)
            warning = str(result.get("warning") or "")
            if warning:
                warnings.append(warning)
    return {
        "ok": True,
        "candidates": len(candidates),
        "added": added,
        "duplicates": duplicates,
        "skipped": skipped,
        "warnings": warnings,
        "added_count": len(added),
        "duplicate_count": len(duplicates),
    }


def collect_autonomy_readiness(config_dir: Optional[Any] = None) -> Dict[str, Any]:
    """Summarize autonomy state without ever returning raw channel secrets."""
    root = _resolve_config_dir(config_dir)

    def _read_json(name: str) -> Dict[str, Any]:
        try:
            data = json.loads((root / name).read_text(encoding="utf-8"))
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    workflow_dir = root / "workflows"
    workflow_count = 0
    if workflow_dir.is_dir():
        workflow_count = sum(1 for path in workflow_dir.glob("*.json") if path.is_file())

    goals = _read_json("goals.json").get("goals") or {}
    active_goals = sum(
        1
        for goal in goals.values()
        if isinstance(goal, dict) and str(goal.get("status")) == "active"
    )

    pending = 0
    approvals = _read_json("pending_approvals.json").get("approvals") or {}
    now = datetime.now().timestamp()
    for ticket in approvals.values():
        if not isinstance(ticket, dict) or str(ticket.get("status") or "pending") != "pending":
            continue
        try:
            expires = float(ticket.get("expires_at") or 0)
        except (TypeError, ValueError):
            expires = 0
        if not expires or expires >= now:
            pending += 1

    checkpoint_count = 0
    index_path = root / "checkpoints" / "checkpoints.jsonl"
    if index_path.is_file():
        try:
            for line in index_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(record, dict) and record.get("id"):
                    checkpoint_count += 1
        except OSError:
            checkpoint_count = 0

    gateway = _read_json("gateway.json")
    telegram = _read_json("telegram.json")
    discord = _read_json("discord.json")
    stoat = _read_json("stoat.json")
    whatsapp = _read_json("whatsapp.json")
    channels = {
        "gateway": bool(gateway.get("bearer_token")),
        "telegram": bool(telegram.get("bot_token") and telegram.get("allowed_chat_id")),
        "discord": bool(discord.get("bot_token")),
        "stoat": bool(stoat.get("bot_token")),
        "whatsapp": bool(whatsapp.get("allowed_phone_numbers")),
    }
    return {
        "soul_present": (root / SOUL_FILENAME).is_file(),
        "heartbeat_present": (root / HEARTBEAT_FILENAME).is_file(),
        "workflow_count": int(workflow_count),
        "active_goals": int(active_goals),
        "pending_approvals": int(pending),
        "checkpoint_count": int(checkpoint_count),
        "remote_channels": channels,
        "configured_channels": [name for name, ready in channels.items() if ready],
    }


def collect_subsystem_telemetry(
    config_dir: Optional[Any] = None,
    pty_manager: Optional[Any] = None,
    *,
    config: Any = None,
) -> Dict[str, Any]:
    """Collect unified telemetry across memory, skills, routines, MCP, and PTY lazily."""
    if config_dir is not None:
        resolved_dir = Path(config_dir).expanduser()
    else:
        from zelyr.config import get_config_dir

        resolved_dir = Path(get_config_dir()).expanduser()

    mem_stats = get_memory_budget_stats(resolved_dir)
    memory_info: Dict[str, Any] = {
        "used_chars": int(mem_stats.get("used_chars", 0) or 0),
        "budget_chars": int(mem_stats.get("max_chars", MEMORY_CHAR_LIMIT) or MEMORY_CHAR_LIMIT),
        "pct_used": float(mem_stats.get("pct_used", 0.0) or 0.0),
    }

    skills_list = SkillEngine(config_dir=resolved_dir).list_skills()
    skills_info: Dict[str, Any] = {
        "count": len(skills_list),
        "names": [s.name for s in skills_list],
    }

    all_routines = SkillRoutineStore(config_dir=resolved_dir).list_routines(include_disabled=True)
    history_entries = read_routine_history(config_dir=resolved_dir, limit=25)
    recent_failures = sum(
        1
        for entry in history_entries
        if str(entry.get("status") or "").strip().lower() in {"blocked", "error", "failed"}
    )
    routines_info: Dict[str, Any] = {
        "total": len(all_routines),
        "enabled": sum(1 for r in all_routines if bool(getattr(r, "enabled", False))),
        "recent_failures": recent_failures,
    }

    server_names: List[str] = []
    try:
        from zelyr.tools.mcp_client import _load_raw_config_json, get_mcp_servers

        cfg_obj = config
        if cfg_obj is None and config_dir is None:
            from zelyr.config import get_config

            cfg_obj = get_config()
        servers = get_mcp_servers(cfg_obj) if cfg_obj is not None else {}
        cfg_file = resolved_dir / "config.json"
        if cfg_file.is_file():
            raw_cfg = _load_raw_config_json(cfg_file)
            disk_servers = raw_cfg.get("mcp_servers") or raw_cfg.get("mcpServers")
            if isinstance(disk_servers, dict):
                servers = dict(disk_servers)
        server_names = sorted(str(name) for name in servers.keys())
    except Exception:
        server_names = []
    mcp_info: Dict[str, Any] = {
        "configured": len(server_names),
        "names": server_names,
    }

    active_pty = 0
    try:
        if pty_manager is not None:
            mgr = pty_manager
        else:
            from zelyr.engine.pty_sessions import get_default_pty_manager

            mgr = get_default_pty_manager()
        sessions = mgr.list_sessions()
        active_pty = sum(1 for s in sessions if s.get("alive", True))
    except Exception:
        active_pty = 0
    pty_info: Dict[str, Any] = {"active": active_pty}

    py_accel = False
    fast_cli = False
    fast_cli_stale = False
    py_ext_stale = False
    try:
        import sys
        from zelyr.engine.native_accel import HAS_RUST_ACCEL

        py_accel = bool(HAS_RUST_ACCEL)
        repo_root = Path(__file__).resolve().parents[2]
        candidates = [
            Path(sys.executable).resolve().parent / "zelyr-fast",
            repo_root / "rust" / "zelyr-fast" / "target" / "release" / "zelyr-fast",
        ]
        fast_bin = next((p for p in candidates if p.is_file()), None)
        fast_cli = fast_bin is not None
        if fast_bin is not None:
            source = repo_root / "rust" / "zelyr-fast" / "src" / "main.rs"
            try:
                if source.is_file() and source.stat().st_mtime > fast_bin.stat().st_mtime:
                    fast_cli_stale = True
            except OSError:
                fast_cli_stale = False

        ext_module = sys.modules.get("zelyr_native")
        ext_raw = getattr(ext_module, "__file__", None) if ext_module is not None else None
        if ext_raw:
            ext_file = Path(ext_raw)
            ext_source = repo_root / "rust" / "zelyr_native" / "src" / "lib.rs"
            try:
                if ext_file.is_file() and ext_source.is_file():
                    py_ext_stale = ext_source.stat().st_mtime > ext_file.stat().st_mtime
            except OSError:
                py_ext_stale = False
    except Exception:
        pass
    rust_info: Dict[str, bool] = {
        "py_extension": py_accel,
        "py_ext_stale": py_ext_stale,
        "fast_cli": fast_cli,
        "fast_cli_stale": fast_cli_stale,
    }

    autonomy_info = collect_autonomy_readiness(resolved_dir)

    return {
        "memory": memory_info,
        "skills": skills_info,
        "routines": routines_info,
        "mcp_servers": mcp_info,
        "pty_sessions": pty_info,
        "rust_accel": rust_info,
        "autonomy": autonomy_info,
    }


__all__ = [
    "MEMORY_FILENAME",
    "MEMORY_CHAR_LIMIT",
    "SOUL_FILENAME",
    "HEARTBEAT_FILENAME",
    "DEFAULT_SOUL_TEMPLATE",
    "DEFAULT_HEARTBEAT_TEMPLATE",
    "SKILL_INDEX_TOKEN_BUDGET",
    "BUILTIN_SKILL_ORDER",
    "DEFAULT_MEMORY_TEMPLATE",
    "soul_path",
    "load_agent_soul",
    "build_agent_soul_block",
    "init_soul_file",
    "heartbeat_path",
    "init_heartbeat_file",
    "parse_heartbeat_checks",
    "run_heartbeat_check",
    "parse_human_schedule",
    "MODEL_PRICING_PER_MILLION",
    "FALLBACK_PRICING_PER_MILLION",
    "is_local_model_endpoint",
    "resolve_model_pricing",
    "build_usage_report",
    "distill_memory_from_messages",
    "render_usage_text",
    "append_memory_fact",
    "remove_memory_entries",
    "compact_memory_file",
    "get_memory_budget_stats",
    "format_memory_budget",
    "run_doctor_auto_fixes",
    "search_local_knowledge",
    "build_context_snapshot",
    "collect_subsystem_telemetry",
    "collect_autonomy_readiness",
    "UserMemory",
    "UserMemoryStore",
    "MemoryManager",
    "SkillPlaybook",
    "Skill",
    "SkillEngine",
    "SkillsEngine",
    "SkillRegistry",
    "SkillStore",
    "create_skill_template",
    "remove_skill",
    "export_skill_bundle",
    "import_skill_bundle",
    "parse_cached_trajectory",
    "match_local_skills",
    "build_skills_and_memory_prompt",
    "distill_session_to_skill",
    "format_learn_hint",
    "should_suggest_learn",
    "refresh_skill_index",
    "register_skills_and_memory_tools",
    "ManageUserMemoryTool",
    "LoadSkillTool",
    "DiscoverToolsTool",
    "SaveSkillTool",
    "ROUTINES_FILENAME",
    "ROUTINE_HISTORY_FILENAME",
    "append_routine_history",
    "read_routine_history",
    "clear_routine_history",
    "parse_routine_history_args",
    "notify_routine_outcome",
    "SkillRoutine",
    "SkillRoutineStore",
    "SkillRoutineRunner",
    "execute_skill_playbook_unattended",
    "replay_cached_trajectory",
]
