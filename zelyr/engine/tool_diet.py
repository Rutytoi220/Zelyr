"""Intent-based tool subsetting, schema compaction, and 1-line validation hints for tiny models."""

from __future__ import annotations

import copy
import json
import os
import re
from typing import Any, Dict, List, Optional, Sequence

TINY_MODEL_RE = re.compile(r"(?:^|[:\-_/])(?:0\.6b|1b|1\.5b|1\.7b|2b)(?=$|[:\-_/\s])", re.IGNORECASE)

TOOL_BUCKETS: Dict[str, tuple[str, ...]] = {
    "coding": (
        "shell",
        "file_read",
        "file_search",
        "edit_file",
        "file_write",
        "manage_workspace_file",
        "execute_command",
        "search_code",
        "git_workspace",
        "run_tests",
    ),
    "files": (
        "shell",
        "file_search",
        "file_read",
        "file_write",
        "manage_workspace_file",
        "execute_command",
        "search_code",
    ),
    "browser": (
        "interact_with_browser",
        "web_search",
        "fetch_web_page",
        "shell",
        "execute_command",
    ),
    "desktop": (
        "manage_desktop_window",
        "desktop_control",
        "capture_screen",
        "shell",
        "execute_command",
    ),
    "wiring": (
        "configure_zelyr",
        "shell",
        "execute_command",
    ),
    "general": (
        "shell",
        "file_read",
        "file_search",
        "file_write",
        "manage_workspace_file",
        "execute_command",
        "search_code",
        "system_info",
    ),
}

BUCKET_KEYWORDS: Dict[str, tuple[str, ...]] = {
    "wiring": (
        "wire", "wiring", "unwire", "configure", "setting", "settings", "sound",
        "firework", "button click", "ui.send.clicked", "task.completed", "notify",
    ),
    "browser": (
        "browser", "chromium", "chrome", "firefox", "tab", "webpage", "web page",
        "url", "http://", "https://", "dom", "snapshot", "submit", "selector", "web",
    ),
    "desktop": (
        "desktop", "window", "hyprland", "screenshot", "capture_screen", "cursor",
        "mouse", "click button", "monitor", "dp-1", "edp-1", "focus",
    ),
    "files": (
        "folder", "directory", "downloads", "pdf", "essay", "find", "where",
        "locate", "move", "organize", "sort", "delete", "junk", "log", "crash",
        "file", "files", "backup", "disk", "clean", "exists",
        ".toml", ".yaml", ".yml", ".md", ".txt", ".cfg", ".ini", ".sh",
    ),
    "coding": (
        "code", "repo", "repository", "git", "test", "pytest", "unittest",
        "bug", "fix", "patch", "edit", "script", ".py", ".js", ".html", ".json",
        "server", "write", "read", "create",
    ),
}


def should_use_compact_mode(
    model_name: Optional[str],
    *,
    explicit: Optional[bool] = None,
    config: Optional[Any] = None,
) -> bool:
    """Return True when compact tool diet mode should be enabled.

    Defers to :func:`zelyr.engine.edge_profile.resolve_runtime_profile` when
    ``explicit`` and ``ZELYR_COMPACT_TOOLS`` are unset so runtime profile
    selection has a single source of truth.
    """
    if explicit is True:
        return True
    if explicit is False:
        return False
    env_raw = os.environ.get("ZELYR_COMPACT_TOOLS", "").strip().lower()
    if env_raw in ("1", "true", "yes", "on"):
        return True
    if env_raw in ("0", "false", "no", "off"):
        return False
    try:
        from zelyr.engine.edge_profile import resolve_runtime_profile

        prof = resolve_runtime_profile(str(model_name or ""), config=config)
        if prof.is_edge:
            return True
    except Exception:
        pass
    return bool(TINY_MODEL_RE.search(str(model_name or "").strip()))


def _schema_name(schema: Dict[str, Any]) -> str:
    fn = schema.get("function") if isinstance(schema.get("function"), dict) else schema
    return str(fn.get("name") or "")


def _one_line(text: str, max_len: int) -> str:
    clean = " ".join(str(text or "").strip().split())
    if not clean:
        return ""
    first = clean.split(". ", 1)[0].rstrip(".")
    out = first + "." if first else clean
    if len(out) > max_len:
        return out[: max_len - 1].rstrip() + "…"
    return out


def compact_tool_schema(schema: Dict[str, Any]) -> Dict[str, Any]:
    """Return a compact copy of a tool schema with 1-line descriptions."""
    out = copy.deepcopy(schema)
    fn = out.get("function") if isinstance(out.get("function"), dict) else out
    if isinstance(fn.get("description"), str):
        fn["description"] = _one_line(fn["description"], 100)
    params = fn.get("parameters")
    if isinstance(params, dict):
        props = params.get("properties")
        if isinstance(props, dict):
            for _k, spec in props.items():
                if isinstance(spec, dict) and isinstance(spec.get("description"), str):
                    spec["description"] = _one_line(spec["description"], 60)
    return out


def classify_goal_buckets(goal: str) -> List[str]:
    """Return ordered list of matching domain buckets (supports cross-domain prompts)."""
    low = str(goal or "").lower()
    scores: List[tuple[int, str]] = []
    for bucket, keywords in BUCKET_KEYWORDS.items():
        hits = sum(1 for kw in keywords if kw in low)
        if hits > 0:
            scores.append((hits, bucket))
    if not scores:
        return ["general"]
    scores.sort(key=lambda x: (-x[0], x[1]))
    return [b for _, b in scores]


def select_tools_for_goal(
    goal: str,
    schemas: Sequence[Dict[str, Any]],
    *,
    max_tools: int = 6,
    compact: bool = True,
) -> List[Dict[str, Any]]:
    """Select a focused subset of <= max_tools schemas for the given goal."""
    by_name: Dict[str, Dict[str, Any]] = {}
    for s in schemas or ():
        if isinstance(s, dict):
            name = _schema_name(s)
            if name and name not in by_name:
                by_name[name] = s
    if not by_name:
        return []

    cap = max(1, int(max_tools))
    buckets = classify_goal_buckets(goal)
    chosen: List[str] = []

    # Round-robin across matching buckets so cross-domain goals get balanced coverage.
    max_len = max(len(TOOL_BUCKETS.get(b, ())) for b in buckets)
    for idx in range(max_len):
        for bucket in buckets:
            bucket_tools = TOOL_BUCKETS.get(bucket, ())
            if idx < len(bucket_tools):
                tname = bucket_tools[idx]
                if tname in by_name and tname not in chosen:
                    chosen.append(tname)
                    if len(chosen) >= cap:
                        break
        if len(chosen) >= cap:
            break

    if not chosen:
        chosen = list(by_name.keys())[:cap]

    result = [by_name[name] for name in chosen[:cap]]
    return [compact_tool_schema(s) for s in result] if compact else result


def format_missing_arg_hint(
    tool_name: str,
    missing_fields: Sequence[str],
    schema: Optional[Dict[str, Any]] = None,
) -> str:
    """Return a concise 1-line corrective hint for missing required tool arguments."""
    fields = [str(f).strip() for f in (missing_fields or ()) if str(f).strip()]
    if not fields:
        return f"Tool '{tool_name}' requires valid JSON arguments matching its schema."

    fn = (schema.get("function") if isinstance(schema, dict) and isinstance(schema.get("function"), dict) else schema) or {}
    props = (fn.get("parameters") or {}).get("properties") if isinstance(fn.get("parameters"), dict) else {}
    example: Dict[str, Any] = {}
    for f in fields:
        spec = props.get(f) if isinstance(props, dict) else None
        if isinstance(spec, dict) and isinstance(spec.get("enum"), list) and spec["enum"]:
            example[f] = spec["enum"][0]
        elif isinstance(spec, dict) and spec.get("type") == "integer":
            example[f] = 0
        elif isinstance(spec, dict) and spec.get("type") == "boolean":
            example[f] = True
        else:
            example[f] = f"<{f}>"
    return f"Missing required field(s) {', '.join(fields)} for '{tool_name}'. Example: {json.dumps(example)}"
