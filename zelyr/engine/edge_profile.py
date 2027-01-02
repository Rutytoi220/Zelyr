"""Unified runtime profile resolver (budget-8k / standard-32k / auto) with hardware detection."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

# Fixed token ceilings for the first-class budget-8k runtime profile.
BUDGET_8K_MAX_CTX = 8192
BUDGET_8K_MAX_SYSTEM_AND_TOOLS_TOKENS = 900
BUDGET_8K_MAX_ACTIVE_CONTEXT_TOKENS = 300
BUDGET_8K_MAX_HISTORY_TOKENS = 3000
BUDGET_8K_RESPONSE_RESERVE_TOKENS = 768
BUDGET_8K_MIN_HEADROOM_TOKENS = 2000

# Hardware auto-detection thresholds for defaulting `auto` into `budget-8k`.
LOW_VRAM_THRESHOLD_GB = 6.0
LOW_RAM_THRESHOLD_GB = 12.0

VALID_RUNTIME_PROFILES = ("auto", "budget-8k", "standard-32k")


@dataclass(frozen=True)
class EdgeProfile:
    """Resolved runtime profile for budget-8k (1B / low-VRAM) or standard-32k execution."""

    is_edge: bool
    use_native_tools: bool
    num_ctx: int
    max_tools: int
    max_observation_chars: int
    max_history_turns: int
    param_billions: Optional[float] = None
    reason: str = "standard"
    think: bool = False
    profile_name: str = "standard-32k"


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


def _probe_nvidia_vram_gb() -> Optional[float]:
    if not shutil.which("nvidia-smi"):
        return None
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if proc.returncode != 0:
            return None
        vals: List[float] = []
        for line in proc.stdout.splitlines():
            raw = line.strip().split()[0] if line.strip() else ""
            if raw.replace(".", "", 1).isdigit():
                vals.append(float(raw) / 1024.0)
        return max(vals) if vals else None
    except Exception:
        return None


def _probe_sysfs_drm_vram_gb() -> Optional[float]:
    drm = Path("/sys/class/drm")
    if not drm.is_dir():
        return None
    vals: List[float] = []
    try:
        for path in drm.glob("card*/device/mem_info_vram_total"):
            raw = path.read_text(encoding="utf-8", errors="ignore").strip()
            if raw.isdigit():
                vals.append(int(raw) / (1024.0 ** 3))
    except Exception:
        return None
    return max(vals) if vals else None


def detect_hardware_limits() -> Dict[str, Optional[float]]:
    """Detect host RAM and GPU VRAM in GB (best-effort, never raises)."""
    ram_gb: Optional[float] = None
    try:
        import psutil

        ram_gb = float(psutil.virtual_memory().total) / (1024.0 ** 3)
    except Exception:
        ram_gb = None

    vram_gb = _probe_nvidia_vram_gb()
    if vram_gb is None:
        vram_gb = _probe_sysfs_drm_vram_gb()

    return {"ram_gb": ram_gb, "vram_gb": vram_gb}


def _normalize_profile_name(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    val = str(raw).strip().lower().replace("_", "-")
    if val in ("budget-8k", "budget8k", "budget", "edge", "1b", "on"):
        return "budget-8k"
    if val in ("standard-32k", "standard32k", "standard", "32k", "full", "off"):
        return "standard-32k"
    if val in ("auto", ""):
        return "auto"
    return None


def resolve_runtime_profile(
    model_name: str,
    metadata: Optional[Dict[str, Any]] = None,
    config: Optional[Any] = None,
    hardware_info: Optional[Dict[str, Optional[float]]] = None,
) -> EdgeProfile:
    """Resolve the active runtime profile (``budget-8k`` or ``standard-32k``).

    Precedence:
    1. ``ZELYR_RUNTIME_PROFILE`` environment variable (``budget-8k`` | ``standard-32k`` | ``auto``)
    2. ``config.runtime_profile`` (when explicitly set to ``budget-8k`` or ``standard-32k``)
    3. Legacy alias ``config.edge_mode`` (``on`` | ``off`` | ``auto``)
    4. Auto-detection: ``budget-8k`` when param size <= 2.2B, missing ``tools`` cap,
       VRAM < 6 GB, or RAM < 12 GB.
    """
    env_raw = _normalize_profile_name(os.environ.get("ZELYR_RUNTIME_PROFILE"))
    cfg_profile = _normalize_profile_name(getattr(config, "runtime_profile", None))
    edge_mode = str(getattr(config, "edge_mode", "auto") or "auto").strip().lower()
    if edge_mode not in ("auto", "on", "off"):
        edge_mode = "auto"

    num_ctx = max(1024, min(BUDGET_8K_MAX_CTX, int(getattr(config, "edge_num_ctx", 3072) or 3072)))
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

    if env_raw in ("budget-8k", "standard-32k"):
        requested = env_raw
        req_source = f"ZELYR_RUNTIME_PROFILE={env_raw}"
    elif cfg_profile in ("budget-8k", "standard-32k"):
        requested = cfg_profile
        req_source = f"runtime_profile={cfg_profile}"
    elif edge_mode == "on":
        requested = "budget-8k"
        req_source = "edge_mode=on"
    elif edge_mode == "off":
        requested = "standard-32k"
        req_source = "edge_mode=off"
    else:
        requested = "auto"
        req_source = "auto"

    if requested == "standard-32k":
        return EdgeProfile(
            is_edge=False,
            use_native_tools=True if native_override is None else bool(native_override),
            num_ctx=int(getattr(config, "ollama_num_ctx", 32768) or 32768),
            max_tools=max_tools,
            max_observation_chars=max_obs,
            max_history_turns=max_hist,
            param_billions=param_b,
            reason=req_source,
            profile_name="standard-32k",
        )

    missing_tools_cap = caps is not None and "tools" not in caps
    small_param = param_b is not None and param_b <= 2.2

    hw_reason: Optional[str] = None
    if requested == "auto" and not (small_param or missing_tools_cap):
        hw = hardware_info if hardware_info is not None else detect_hardware_limits()
        vram_gb = hw.get("vram_gb") if isinstance(hw, dict) else None
        ram_gb = hw.get("ram_gb") if isinstance(hw, dict) else None
        if vram_gb is not None and vram_gb < LOW_VRAM_THRESHOLD_GB:
            hw_reason = f"low_vram={vram_gb:.1f}GB"
        elif ram_gb is not None and ram_gb < LOW_RAM_THRESHOLD_GB:
            hw_reason = f"low_ram={ram_gb:.1f}GB"

    is_budget = requested == "budget-8k" or small_param or missing_tools_cap or hw_reason is not None
    if not is_budget:
        return EdgeProfile(
            is_edge=False,
            use_native_tools=True if native_override is None else bool(native_override),
            num_ctx=int(getattr(config, "ollama_num_ctx", 32768) or 32768),
            max_tools=max_tools,
            max_observation_chars=max_obs,
            max_history_turns=max_hist,
            param_billions=param_b,
            reason="standard",
            profile_name="standard-32k",
        )

    if native_override is not None:
        use_native = bool(native_override)
    elif missing_tools_cap:
        use_native = False
    else:
        use_native = True

    if requested == "budget-8k":
        reason = req_source
    elif missing_tools_cap:
        reason = "no_tools_cap"
    elif small_param:
        reason = f"param_b={param_b}"
    else:
        reason = hw_reason or "budget-8k"

    # Hardware-constrained auto-fallback on larger models can use up to 8192 tokens;
    # 1B/2B models stay capped at config.edge_num_ctx (default 3072).
    if hw_reason is not None and not small_param and not missing_tools_cap and requested == "auto":
        effective_budget_ctx = BUDGET_8K_MAX_CTX
    else:
        effective_budget_ctx = num_ctx

    edge_think = bool(getattr(config, "edge_think", False))
    if param_b is not None and param_b <= 1.5 and getattr(config, "edge_think", None) is None:
        edge_think = False

    return EdgeProfile(
        is_edge=True,
        use_native_tools=use_native,
        num_ctx=effective_budget_ctx,
        max_tools=max_tools,
        max_observation_chars=max_obs,
        max_history_turns=max_hist,
        param_billions=param_b,
        reason=reason,
        think=edge_think,
        profile_name="budget-8k",
    )


def resolve_edge_profile(
    model_name: str,
    metadata: Optional[Dict[str, Any]] = None,
    config: Optional[Any] = None,
) -> EdgeProfile:
    """Backwards-compatible alias for :func:`resolve_runtime_profile`."""
    return resolve_runtime_profile(model_name, metadata=metadata, config=config)


_NON_TOOL_GREETING_RE = re.compile(
    r"^\s*(?:hi|hello|hey|yo|sup|thanks|thank you|ok|okay|ping|pong)[!?.]*\s*$",
    re.IGNORECASE,
)
_TEXT_ONLY_DIRECTIVE_RE = re.compile(
    r"(?:^\s*(?:reply|respond|answer|say|output|print)\s+(?:with\s+)?(?:only|just)\b"
    r"|\b(?:reply|respond|answer)\s+with\s+just\s+(?:the\s+)?(?:number|word|answer|result)\b)",
    re.IGNORECASE,
)
_CODE_SNIPPET_ONLY_RE = re.compile(
    r"^\s*(?:write|show|give|provide)\s+(?:me\s+)?(?:a|an|one)\s+"
    r"(?:single[- ]line\s+|one[- ]line\s+|short\s+|simple\s+)?"
    r"(?:python|bash|shell|js|javascript|typescript|sql|regex|rust|go|list\s+comprehension|function|snippet|one[- ]liner)\b",
    re.IGNORECASE,
)
_TOOL_ACTION_HINT_RE = re.compile(
    r"(?:"
    r"\.[a-z0-9]{1,5}\b"  # file extensions like .md, .py, .txt, .json, .toml
    r"|(?<!\d)/(?!\d)|\./"  # paths (excluding division like 4/2)
    r"|\b(?:file|files|directory|dir|folder|repo|repository|git|branch|commit"
    r"|shell|bash|cmd|command|terminal|script|pytest|test|tests|build|install"
    r"|web|url|http|https|search|browse|fetch|network|dns|ping|port|ip"
    r"|window|desktop|clipboard|notification|media|memory|process|journal|log|logs|system"
    r"|screen|screenshot|ui|gui|page|tab|browser|button|layout|display|render|visual|menu|modal"
    r"|broken|clipped|overlap|misaligned|bug|error|crash|glitch"
    r"|list|read|write|create|edit|delete|remove|run|exec|execute|check|inspect"
    r"|find|open|close|fix|debug|save|remember|launch)\b"
    r")",
    re.IGNORECASE,
)


_ACTIVE_WINDOW_PREFIX_RE = re.compile(
    r"^(?:\[(?:Workspace CWD|Active Window|Clipboard|System|Recent Files|Browser Tab|Excerpt)[^\]]*\]\s*\n)+",
    re.IGNORECASE,
)


def edge_should_attach_tools(query: str) -> bool:
    """Return True if a budget-8k prompt has tool/workspace/web/system intent."""
    q = _ACTIVE_WINDOW_PREFIX_RE.sub("", str(query or "")).strip()
    if not q:
        return False
    if _NON_TOOL_GREETING_RE.match(q) or _TEXT_ONLY_DIRECTIVE_RE.search(q):
        return False
    if _CODE_SNIPPET_ONLY_RE.match(q) and not re.search(r"\.[a-z0-9]{1,5}\b|(?<!\d)/(?!\d)|\./", q, re.IGNORECASE):
        return False
    return bool(_TOOL_ACTION_HINT_RE.search(q))


_VISUAL_UI_RE = re.compile(
    r"\b(?:screen|screenshot|ui|gui|layout|display|render|visual|button|clipped|overlap|misaligned|page|tab)\b",
    re.IGNORECASE,
)


def select_edge_tools(
    query: str,
    all_schemas: Sequence[Dict[str, Any]],
    max_tools: int = 3,
) -> List[Dict[str, Any]]:
    """Select the top-K most relevant registered tool schemas for a budget-8k turn."""
    q = str(query or "").lower()
    is_web = bool(
        re.search(
            r"(?:search\s+web|web\s+search|https?://|\burl\b|\bbrowse\b|\bonline\b|\bnews\b|\blatest\b)",
            q,
        )
    )
    is_desktop = any(
        w in q
        for w in ("window", "desktop", "focus", "launch app", "open app", "workspace", "monitor", "minimize", "maximize")
    )
    is_visual_ui = bool(_VISUAL_UI_RE.search(q))
    is_system = any(
        w in q
        for w in ("disk", "memory", "ram", "cpu", "uptime", "system info", "os info", "hardware", "gpu", "battery")
    )
    is_file = any(
        w in q
        for w in (
            "file", "folder", "dir", "read", "write", "create", "edit", "patch", "fix", "bug",
            "grep", "code", "repo", "script", "open", "find", ".py", ".txt", ".md", ".json", ".toml",
        )
    )

    preferred_order: tuple[str, ...]
    if is_web and not is_desktop:
        preferred_order = (
            "web_search",
            "fetch_web_page",
            "shell",
            "file_read",
            "manage_workspace_file",
            "execute_command",
            "read_file",
        )
    elif is_desktop:
        preferred_order = (
            "manage_desktop_window",
            "app_launcher",
            "shell",
            "system_info",
            "file_search",
            "execute_command",
        )
    elif is_visual_ui:
        preferred_order = (
            "capture_screen",
            "interact_with_browser",
            "interact_with_ui",
            "manage_workspace_file",
            "search_code",
            "file_search",
            "shell",
            "execute_command",
        )
    elif is_system:
        preferred_order = (
            "system_info",
            "shell",
            "file_read",
            "execute_command",
            "read_file",
        )
    elif is_file:
        preferred_order = (
            "file_read",
            "file_search",
            "shell",
            "manage_workspace_file",
            "execute_command",
            "edit_file",
            "search_code",
            "app_launcher",
            "read_file",
            "search_codebase",
        )
    else:
        preferred_order = (
            "shell",
            "file_read",
            "file_search",
            "system_info",
            "manage_workspace_file",
            "search_code",
            "execute_command",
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
    has_active_context: bool = False,
) -> str:
    """Build a compact (<280 tokens) system prompt for budget-8k / 1B models."""
    lines = []
    if no_think:
        lines.append("/no_think")
    if not include_tools:
        lines.append("Local assistant. Answer directly and concisely. Never guess filenames.")
        if has_active_context or str(memory_snippet or "").strip():
            lines.append("Use [Recent Files], [Excerpt], and [Active Window] context directly.")
        return "\n".join(lines)
    lines.append("Local Linux assistant. Be concise. One tool call per step. Never guess filenames.")
    if has_active_context or str(memory_snippet or "").strip():
        lines.append("If [Recent Files] or [Excerpt] is provided, use it directly.")
    lines.append(
        "Observe first: for vague or visual/layout reports in any language, inspect actual state (screen, DOM, logs, or files) before diagnosing or fixing."
    )
    priority_names: list[str] = [
        str(
            ((sc.get("function") if isinstance(sc.get("function"), dict) else {}) or {}).get("name")
            or sc.get("name")
            or ""
        ).strip()
        for sc in tools
    ]
    priority_names = [n for n in priority_names if n]

    # Emit tool definitions in deterministic sorted order BEFORE volatile cwd/context
    # so llama.cpp / Ollama KV-cache prefix reuse survives across turns.
    sorted_tools = sorted(
        tools,
        key=lambda sc: str(
            ((sc.get("function") if isinstance(sc.get("function"), dict) else {}) or {}).get("name")
            or sc.get("name")
            or ""
        ),
    )
    tool_names: list[str] = []
    for schema in sorted_tools:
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
    if "shell" in tool_names:
        lines.append("Shell: shell with a one-shot command (never start an interactive REPL).")
    elif "execute_command" in tool_names:
        lines.append("Shell: execute_command with a one-shot command (never start an interactive REPL).")
    if "app_launcher" in tool_names:
        lines.append("Apps: app_launcher to open an application or URL.")
    if "manage_desktop_window" in tool_names:
        lines.append("Windows: manage_desktop_window to focus, move, or list desktop windows.")
    lines.append("When done, reply with only the final answer.")

    if not use_native_tools and priority_names:
        lines.append(
            "When a tool is needed, output ONLY the XML tool tag on its own line; never list tools in prose."
        )
        examples = []
        for t in priority_names[:2]:
            if t in ("shell", "execute_command"):
                examples.append("<shell>ls -la</shell>")
            elif t == "manage_workspace_file":
                examples.append('<manage_workspace_file>{"action": "read", "path": "data.txt"}</manage_workspace_file>')
            elif t in ("file_read", "read_file"):
                examples.append("<file_read>README.md</file_read>")
            elif t == "file_search":
                examples.append('<file_search>{"query": "*.py"}</file_search>')
            elif t == "app_launcher":
                examples.append('<app_launcher>{"app": "firefox"}</app_launcher>')
            elif t == "manage_desktop_window":
                examples.append('<manage_desktop_window>{"action": "list"}</manage_desktop_window>')
            elif t == "system_info":
                examples.append("<system_info>{}</system_info>")
            elif t == "web_search":
                examples.append("<web_search>python release</web_search>")
            else:
                examples.append(f'<{t}>{{"query": "..."}}</{t}>')
        lines.append("Examples: " + " | ".join(examples))

    # Volatile context goes strictly LAST to preserve KV-cache prefix stability.
    if cwd:
        lines.append(f"CWD: {cwd} (use relative paths).")
    mem = str(memory_snippet or "").strip()
    if mem:
        lines.append(f"Context: {mem[:250]}")
    return "\n".join(lines)


def _estimate_text_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def _estimate_msg_tokens(msg: Dict[str, Any]) -> int:
    content = msg.get("content")
    if isinstance(content, str):
        body = content
    elif content is None:
        body = ""
    else:
        body = json.dumps(content, ensure_ascii=False)
    extra = json.dumps(msg.get("tool_calls"), ensure_ascii=False) if msg.get("tool_calls") else ""
    return _estimate_text_tokens(body) + _estimate_text_tokens(extra) + 4


def _truncate_to_tokens(text: str, max_tokens: int) -> str:
    if max_tokens <= 0:
        return ""
    max_chars = max_tokens * 4
    if len(text) <= max_chars:
        return text
    if max_chars <= 48:
        return text[:max_chars]
    omitted_est = len(text) - max_chars
    marker = f"\n...[truncated {omitted_est} chars]\n"
    if len(marker) >= max_chars:
        return text[:max_chars]
    half = (max_chars - len(marker)) // 2
    head = text[:half].rstrip()
    tail = text[-half:].lstrip() if half > 0 else ""
    out = f"{head}{marker}{tail}"
    return out[:max_chars]


def enforce_budget_8k(
    messages: Sequence[Dict[str, Any]],
    tools: Sequence[Dict[str, Any]],
    *,
    active_context: str = "",
    max_ctx: int = BUDGET_8K_MAX_CTX,
    max_system_and_tools: int = BUDGET_8K_MAX_SYSTEM_AND_TOOLS_TOKENS,
    max_active_context: int = BUDGET_8K_MAX_ACTIVE_CONTEXT_TOKENS,
    max_history: int = BUDGET_8K_MAX_HISTORY_TOKENS,
    response_reserve: int = BUDGET_8K_RESPONSE_RESERVE_TOKENS,
    min_headroom: int = BUDGET_8K_MIN_HEADROOM_TOKENS,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, int]]:
    """Deterministically enforce the fixed 8K token budget.

    Trimming order when over budget:
    1. Cap active context slot (<= 300 tokens).
    2. Drop lowest-priority tools, then shorten tool descriptions/system prompt (<= 900 tokens combined).
    3. Drop oldest history turns, then compact long tool outputs (<= 3,000 tokens).
    4. Guarantee total ``system + tools + active_context + history + response_reserve <= max_ctx - min_headroom``.
    """
    msgs = [dict(m) for m in messages if isinstance(m, dict)]
    sys_msg: Optional[Dict[str, Any]] = None
    history: List[Dict[str, Any]] = []
    for i, m in enumerate(msgs):
        if i == 0 and m.get("role") == "system":
            sys_msg = m
        else:
            history.append(m)

    if sys_msg is None:
        sys_msg = {"role": "system", "content": "Local Linux assistant. Be concise."}

    # 1. Active context slot (capped <= max_active_context).
    capped_ctx = _truncate_to_tokens(str(active_context or "").strip(), max_active_context)
    ctx_tokens = _estimate_text_tokens(capped_ctx)

    # 2. System prompt + tools (capped <= max_system_and_tools).
    trimmed_tools = [dict(t) for t in (tools or ()) if isinstance(t, dict)]

    def _sys_tools_tokens() -> int:
        t_tok = _estimate_text_tokens(json.dumps(trimmed_tools, ensure_ascii=False)) if trimmed_tools else 0
        return _estimate_msg_tokens(sys_msg) + t_tok

    while trimmed_tools and _sys_tools_tokens() > max_system_and_tools:
        trimmed_tools.pop()

    if _sys_tools_tokens() > max_system_and_tools:
        t_tok = _estimate_text_tokens(json.dumps(trimmed_tools, ensure_ascii=False)) if trimmed_tools else 0
        allowed_sys = max(24, max_system_and_tools - t_tok - 4)
        sys_msg["content"] = _truncate_to_tokens(str(sys_msg.get("content") or ""), allowed_sys)

    # 3. History (capped <= max_history): drop oldest non-anchor messages first, then compact contents.
    def _history_tokens() -> int:
        return sum(_estimate_msg_tokens(m) for m in history)

    def _active_user_anchor_idx() -> Optional[int]:
        for idx in range(len(history) - 1, -1, -1):
            m = history[idx]
            if isinstance(m, dict) and m.get("role") == "user" and not str(m.get("content", "")).startswith("[SYSTEM"):
                return idx
        return None

    def _drop_oldest_history() -> bool:
        if len(history) <= 1:
            return False
        anchor = _active_user_anchor_idx()
        drop_idx = 1 if anchor == 0 else 0
        if drop_idx < len(history):
            history.pop(drop_idx)
            return True
        return False

    while len(history) > 1 and _history_tokens() > max_history:
        if not _drop_oldest_history():
            break

    if _history_tokens() > max_history:
        # Compact tool outputs first, then the remaining messages proportionally.
        per_msg = max(32, (max_history // max(1, len(history))) - 4)
        for m in history:
            if isinstance(m.get("content"), str) and _estimate_text_tokens(m["content"]) > per_msg:
                m["content"] = _truncate_to_tokens(m["content"], per_msg)

    # 4. Enforce global ceiling leaving response_reserve + min_headroom inside max_ctx.
    total_budget = max(256, max_ctx - response_reserve - min_headroom)
    while len(history) > 1 and (_sys_tools_tokens() + ctx_tokens + _history_tokens()) > total_budget:
        if not _drop_oldest_history():
            break
    while trimmed_tools and (_sys_tools_tokens() + ctx_tokens + _history_tokens()) > total_budget:
        trimmed_tools.pop()
    if (_sys_tools_tokens() + ctx_tokens + _history_tokens()) > total_budget and history:
        remaining = max(32, total_budget - _sys_tools_tokens() - ctx_tokens - 4)
        if isinstance(history[-1].get("content"), str):
            history[-1]["content"] = _truncate_to_tokens(history[-1]["content"], remaining)

    tools_tokens = _estimate_text_tokens(json.dumps(trimmed_tools, ensure_ascii=False)) if trimmed_tools else 0
    sys_tokens = _estimate_msg_tokens(sys_msg)
    hist_tokens = _history_tokens()
    total_used = sys_tokens + tools_tokens + ctx_tokens + hist_tokens

    # Rebuild message list, merging active_context into the single system message so
    # chat templates that ignore secondary system messages (e.g. qwen3) always see it.
    if capped_ctx:
        wire_sys_msg = {
            **sys_msg,
            "content": f"{str(sys_msg.get('content') or '').rstrip()}\n\n{capped_ctx}",
        }
    else:
        wire_sys_msg = sys_msg
    out_messages: List[Dict[str, Any]] = [wire_sys_msg]
    out_messages.extend(history)

    report = {
        "max_ctx": max_ctx,
        "system_tokens": sys_tokens,
        "tools_tokens": tools_tokens,
        "system_and_tools_tokens": sys_tokens + tools_tokens,
        "active_context_tokens": ctx_tokens,
        "history_tokens": hist_tokens,
        "response_reserve_tokens": response_reserve,
        "total_prompt_tokens": total_used,
        "headroom_tokens": max_ctx - total_used - response_reserve,
        "tool_count": len(trimmed_tools),
    }
    return out_messages, trimmed_tools, report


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
