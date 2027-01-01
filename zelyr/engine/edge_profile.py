"""Automatic 1B / edge runtime profile for low-compute & mobile-class models."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence


@dataclass(frozen=True)
class EdgeProfile:
    """Resolved runtime profile for 1B / edge-class models."""

    is_edge: bool
    use_native_tools: bool
    num_ctx: int
    max_tools: int
    max_observation_chars: int
    max_history_turns: int
    param_billions: Optional[float] = None
    reason: str = "standard"
    think: bool = False


_PARAM_SIZE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([bm])\b", re.IGNORECASE)
_MODEL_TAG_PARAM_RE = re.compile(
    r"(?:^|[:\-_/])(?:e)?(\d+(?:\.\d+)?)\s*([bm])(?=$|[:\-_/\s])",
    re.IGNORECASE,
)


def parse_parameter_billions(
    model_name: str, metadata: Optional[Dict[str, Any]] = None
) -> Optional[float]:
    """Parse parameter count in billions from Ollama /api/show metadata or model name."""
    if isinstance(metadata, dict):
        details = metadata.get("details")
        if isinstance(details, dict):
            raw_ps = str(details.get("parameter_size") or "").strip()
            m = _PARAM_SIZE_RE.search(raw_ps)
            if m:
                val = float(m.group(1))
                return val / 1000.0 if m.group(2).lower() == "m" else val

    m2 = _MODEL_TAG_PARAM_RE.search(str(model_name or "").strip())
    if m2:
        val = float(m2.group(1))
        return val / 1000.0 if m2.group(2).lower() == "m" else val
    return None


def resolve_edge_profile(
    model_name: str,
    metadata: Optional[Dict[str, Any]] = None,
    config: Optional[Any] = None,
) -> EdgeProfile:
    """Resolve whether 1B / edge mode is active for the given model and config."""
    edge_mode = str(getattr(config, "edge_mode", "auto") or "auto").strip().lower()
    if edge_mode not in ("auto", "on", "off"):
        edge_mode = "auto"

    num_ctx = max(1024, min(8192, int(getattr(config, "edge_num_ctx", 3072) or 3072)))
    max_tools = max(1, min(6, int(getattr(config, "edge_max_tools", 3) or 3)))
    max_obs = max(
        200, min(2000, int(getattr(config, "edge_max_observation_chars", 600) or 600))
    )
    max_hist = max(2, min(10, int(getattr(config, "edge_max_history_turns", 4) or 4)))
    native_override = getattr(config, "edge_native_tools", None)

    param_b = parse_parameter_billions(model_name, metadata)
    caps_raw = metadata.get("capabilities") if isinstance(metadata, dict) else None
    caps: Optional[set[str]] = (
        {str(c).strip().lower() for c in caps_raw if str(c).strip()}
        if isinstance(caps_raw, (list, tuple, set))
        else None
    )

    if edge_mode == "off":
        return EdgeProfile(
            is_edge=False,
            use_native_tools=True if native_override is None else bool(native_override),
            num_ctx=int(getattr(config, "ollama_num_ctx", 32768) or 32768),
            max_tools=max_tools,
            max_observation_chars=max_obs,
            max_history_turns=max_hist,
            param_billions=param_b,
            reason="edge_mode=off",
        )

    missing_tools_cap = caps is not None and "tools" not in caps
    small_param = param_b is not None and param_b <= 2.2
    is_edge = edge_mode == "on" or (edge_mode == "auto" and (small_param or missing_tools_cap))

    if not is_edge:
        return EdgeProfile(
            is_edge=False,
            use_native_tools=True if native_override is None else bool(native_override),
            num_ctx=int(getattr(config, "ollama_num_ctx", 32768) or 32768),
            max_tools=max_tools,
            max_observation_chars=max_obs,
            max_history_turns=max_hist,
            param_billions=param_b,
            reason="standard",
        )

    if native_override is not None:
        use_native = bool(native_override)
    elif missing_tools_cap:
        use_native = False
    else:
        use_native = True

    reason = "edge_mode=on" if edge_mode == "on" else (
        "no_tools_cap" if missing_tools_cap else f"param_b={param_b}"
    )
    edge_think = bool(getattr(config, "edge_think", False))
    if param_b is not None and param_b <= 1.5 and getattr(config, "edge_think", None) is None:
        edge_think = False
    return EdgeProfile(
        is_edge=True,
        use_native_tools=use_native,
        num_ctx=num_ctx,
        max_tools=max_tools,
        max_observation_chars=max_obs,
        max_history_turns=max_hist,
        param_billions=param_b,
        reason=reason,
        think=edge_think,
    )


_NON_TOOL_GREETING_RE = re.compile(
    r"^\s*(?:hi|hello|hey|yo|sup|thanks|thank you|ok|okay|ping|pong)[!?.]*\s*$",
    re.IGNORECASE,
)
_TEXT_ONLY_DIRECTIVE_RE = re.compile(
    r"^\s*(?:reply|respond|answer|say|output|print)\s+(?:with\s+)?only\b",
    re.IGNORECASE,
)
_TOOL_ACTION_HINT_RE = re.compile(
    r"(?:"
    r"\.[a-z0-9]{1,5}\b"  # file extensions like .md, .py, .txt, .json, .toml
    r"|(?<!\d)/(?!\d)|\./"  # paths (excluding division like 4/2)
    r"|\b(?:file|files|directory|dir|folder|repo|repository|git|branch|commit"
    r"|shell|bash|cmd|command|terminal|script|pytest|test|tests|build|install"
    r"|web|url|http|https|search|browse|fetch|network|dns|ping|port|ip"
    r"|window|desktop|clipboard|notification|media|memory|process|journal|log"
    r"|list|read|write|create|edit|delete|remove|run|exec|execute|check|inspect"
    r"|find|open|close|fix|debug|save|remember)\b"
    r")",
    re.IGNORECASE,
)


_ACTIVE_WINDOW_PREFIX_RE = re.compile(
    r"^(?:\[(?:Active Window|Clipboard|System)[^\]]*\]\s*\n)+",
    re.IGNORECASE,
)


def edge_should_attach_tools(query: str) -> bool:
    """Return True if a 1B edge prompt has tool/workspace/web/system intent."""
    q = _ACTIVE_WINDOW_PREFIX_RE.sub("", str(query or "")).strip()
    if not q:
        return False
    if _NON_TOOL_GREETING_RE.match(q) or _TEXT_ONLY_DIRECTIVE_RE.match(q):
        return False
    return bool(_TOOL_ACTION_HINT_RE.search(q))


def select_edge_tools(
    query: str,
    all_schemas: Sequence[Dict[str, Any]],
    max_tools: int = 3,
) -> List[Dict[str, Any]]:
    """Select the top-K most relevant tool schemas for a 1B edge turn."""
    q = str(query or "").lower()
    is_web = any(w in q for w in ("search web", "web search", "http://", "https://", "url", "browse", "online", "news", "latest"))
    is_file = any(
        w in q
        for w in (
            "file", "read", "write", "create", "edit", "patch", "fix", "bug",
            "grep", "code", "repo", "script", ".py", ".txt", ".md", ".json", ".toml",
        )
    )

    preferred_order: tuple[str, ...]
    if is_web:
        preferred_order = ("web_search", "fetch_web_page", "execute_command", "manage_workspace_file", "read_file")
    elif is_file:
        preferred_order = (
            "manage_workspace_file",
            "execute_command",
            "search_code",
            "read_file",
            "edit_file",
            "search_codebase",
        )
    else:
        preferred_order = (
            "execute_command",
            "manage_workspace_file",
            "search_code",
            "read_file",
            "search_codebase",
            "web_search",
        )

    def _score(schema: Dict[str, Any]) -> tuple[int, str]:
        fn = schema.get("function") if isinstance(schema.get("function"), dict) else {}
        name = str(fn.get("name") or schema.get("name") or "")
        if name in preferred_order:
            return (preferred_order.index(name), name)
        return (len(preferred_order) + 1, name)

    ranked = sorted(all_schemas, key=_score)
    return list(ranked[: max(1, int(max_tools))])


def build_micro_system_prompt(
    tools: Sequence[Dict[str, Any]],
    use_native_tools: bool,
    memory_snippet: str = "",
    no_think: bool = False,
    include_tools: bool = True,
    cwd: Optional[str] = None,
) -> str:
    """Build a compact (<280 tokens) system prompt for 1B / edge models."""
    lines = []
    if no_think:
        lines.append("/no_think")
    if not include_tools:
        lines.append("Local assistant. Answer directly and concisely.")
        return "\n".join(lines)
    lines.append("Local Linux assistant. Be concise. One tool call per step.")
    if cwd:
        lines.append(f"CWD: {cwd} (use relative paths).")
    tool_names: list[str] = []
    for schema in tools:
        fn = schema.get("function") if isinstance(schema.get("function"), dict) else {}
        name = str(fn.get("name") or schema.get("name") or "").strip()
        if not name:
            continue
        tool_names.append(name)
        params = fn.get("parameters") if isinstance(fn.get("parameters"), dict) else {}
        props = params.get("properties") if isinstance(params.get("properties"), dict) else {}
        arg_list = ", ".join(list(props.keys())[:4])
        desc = str(fn.get("description") or "").strip().split(".")[0][:60]
        lines.append(f"- {name}({arg_list}): {desc}")

    if "manage_workspace_file" in tool_names:
        lines.append(
            'File ops: manage_workspace_file with {"action": "read"|"write"|"patch", "path": "<file>", "content": "<text>"}.'
        )
    if "execute_command" in tool_names:
        lines.append(
            "Shell: execute_command with a one-shot command (never start an interactive REPL)."
        )
    lines.append("When done, reply with only the final answer.")

    if not use_native_tools and tool_names:
        lines.append(
            "When a tool is needed, output ONLY the XML tool tag on its own line; never list tools in prose."
        )
        examples = []
        for t in tool_names[:2]:
            if t == "execute_command":
                examples.append("<shell>ls -la</shell>")
            elif t == "manage_workspace_file":
                examples.append('<manage_workspace_file>{"action": "read", "path": "data.txt"}</manage_workspace_file>')
            elif t == "read_file":
                examples.append("<file_read>README.md</file_read>")
            elif t == "web_search":
                examples.append("<web_search>python release</web_search>")
            else:
                examples.append(f'<{t}>{{"query": "..."}}</{t}>')
        lines.append("Examples: " + " | ".join(examples))

    mem = str(memory_snippet or "").strip()
    if mem:
        lines.append(f"Context: {mem[:250]}")
    return "\n".join(lines)


def compact_edge_observation(
    tool_name: str,
    raw_output: Any,
    is_error: bool = False,
    max_chars: int = 600,
) -> str:
    """Compact a tool observation into high-signal lines within max_chars."""
    if isinstance(raw_output, (dict, list)):
        text = json.dumps(raw_output, ensure_ascii=False)
    else:
        text = str(raw_output or "")

    text = re.sub(r"[│┌┐└┘─━]+", " ", text)
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in text.splitlines() if ln.strip()]
    joined = "\n".join(lines)

    if is_error:
        reason = joined[:200] or "command failed"
        hint = "check arguments or path and retry once"
        return f"[error] {tool_name}: {reason}. Fix: {hint}"[:max_chars]

    if len(joined) <= max_chars:
        return joined

    head = joined[: max_chars // 2].rstrip()
    tail = joined[-(max_chars // 2 - 12) :].lstrip()
    return f"{head}\n...[truncated]\n{tail}"[:max_chars]
