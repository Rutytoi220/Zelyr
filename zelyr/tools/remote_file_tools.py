"""Sandboxed remote file discovery & attachment tools for gateway/remote turns.

Both tools operate strictly inside the per-turn ``RemoteFileTurnContext`` bound by
:func:`zelyr.engine.remote_files.bind_remote_file_context` and fail closed on
dotfiles, secrets, traversal, symlink escapes, and oversized files.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Optional

from zelyr.engine.remote_files import run_find_shareable_files_tool, run_send_file_tool
from zelyr.tools.core import BaseTool, ToolResult

_FIND_QUERY_ALIASES = (
    "query",
    "file_pattern",
    "pattern",
    "filename",
    "file_name",
    "name",
    "search",
)
_SEND_PATH_ALIASES = (
    "path",
    "file_path",
    "filename",
    "file_name",
    "file",
    "query",
    "target",
)


def _strip_glob_wildcards(raw: str) -> str:
    """Remove simple glob wildcards like `*.pdf` so fuzzy filename search works."""
    cleaned = str(raw or "").strip()
    cleaned = cleaned.replace("*", " ").replace("?", " ")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _pick_first_str(primary: str, kw: Dict[str, Any], aliases: tuple[str, ...]) -> str:
    if primary and str(primary).strip():
        return str(primary).strip()
    for key in aliases:
        val = kw.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return ""


class FindShareableFilesTool(BaseTool):
    """Fuzzy-search allowed remote download folders (Documents, Downloads, Desktop)."""

    tool_id = "find_shareable_files"
    name = "find_shareable_files"
    description = (
        "Fuzzy-search the user's safe shareable folders (Documents, Downloads, Desktop) "
        "for a file. Pass a plain filename keyword in `query` (not a glob pattern)."
    )
    schema: Dict[str, Any] = {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Filename keyword to search for (fuzzy, case-insensitive; not a glob pattern).",
            },
            "folder": {
                "type": "string",
                "description": "Optional folder hint: Documents, Downloads, or Desktop.",
            },
        },
        "required": ["query"],
    }

    async def execute(self, query: str = "", folder: Optional[str] = None, **kw: Any) -> ToolResult:
        raw_q = _pick_first_str(query, kw, _FIND_QUERY_ALIASES)
        cleaned_q = _strip_glob_wildcards(raw_q)
        eff_folder = folder or kw.get("root") or kw.get("directory") or kw.get("dir")
        res = run_find_shareable_files_tool(query=cleaned_q, folder=str(eff_folder) if eff_folder else None)
        return ToolResult(success=bool(res.get("ok")), output=res)


class SendFileTool(BaseTool):
    """Validate and attach a shareable file from allowed folders to the remote reply."""

    tool_id = "send_file"
    name = "send_file"
    description = (
        "Attach a safe file from Documents, Downloads, or Desktop so the user can download "
        "it directly in the chat UI. Call find_shareable_files first if the exact path is unsure."
    )
    schema: Dict[str, Any] = {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Relative path inside the root (or full path inside allowed folders).",
            },
            "root": {
                "type": "string",
                "description": "Optional folder root name: Documents, Downloads, or Desktop.",
            },
        },
        "required": ["path"],
    }

    async def execute(self, path: str = "", root: Optional[str] = None, **kw: Any) -> ToolResult:
        eff_path = _pick_first_str(path, kw, _SEND_PATH_ALIASES)
        eff_root = root or kw.get("folder") or kw.get("directory")
        res = run_send_file_tool(path=eff_path, root=str(eff_root) if eff_root else None)
        return ToolResult(
            success=bool(res.get("ok")),
            output=res,
            error=None if res.get("ok") else str(res.get("error") or "File rejected."),
        )


def register_remote_file_tools(registry: Any) -> None:
    """Register `find_shareable_files` and `send_file` on a ToolRegistry if absent."""
    if registry is None:
        return
    for tool in (FindShareableFilesTool(), SendFileTool()):
        try:
            existing = registry.get_tool(tool.tool_id) if hasattr(registry, "get_tool") else None
        except Exception:
            existing = None
        if existing is None and hasattr(registry, "register"):
            registry.register(tool)


__all__ = [
    "FindShareableFilesTool",
    "SendFileTool",
    "register_remote_file_tools",
]
