"""Zelyr Tool Capability Indexer & Reconciliation Engine.

Auto-indexes all registered tools into persistent MemoryStore under category 'capability',
keyed by 'tool.<tool_name>'. Automatically supersedes older entries when tool schemas
or descriptions change, and reconciles capability memory when tools are removed or uninstalled.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from zelyr.db.memory import MemoryStore, get_db_path

logger = logging.getLogger(__name__)

# In-process fingerprint cache keyed by (resolved_db_path, resolved_tools_dir).
# Only used for automatic startup/background calls (store=None and schemas=None).
_LAST_INDEXED_FINGERPRINT: Dict[Tuple[str, str], str] = {}


def _compute_schemas_fingerprint(
    schemas: List[Dict[str, Any]],
    tools_dir: Optional[Path] = None,
) -> str:
    """Compute a lightweight SHA-256 fingerprint of tool names, descriptions, and plugin mtimes."""
    entries: List[Tuple[str, str]] = []
    for s in schemas:
        fn = s.get("function", {})
        name = str(fn.get("name") or s.get("name") or "").strip()
        if not name:
            continue
        desc = str(fn.get("description") or "").strip()
        entries.append((name, desc))
    entries.sort()
    mtimes: List[Tuple[str, int]] = []
    if tools_dir is not None and tools_dir.is_dir():
        try:
            for p in sorted(tools_dir.glob("*.py")):
                try:
                    mtimes.append((p.name, p.stat().st_mtime_ns))
                except OSError:
                    pass
        except OSError:
            pass
    payload = json.dumps({"schemas": entries, "mtimes": mtimes}, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _sync_disk_unlinked_tools(tools_dir: Optional[Path] = None) -> None:
    """Detect dynamic tools whose files have been removed from disk and unregister them."""
    try:
        from zelyr.core.plugins import get_plugin_file_paths, unregister_plugin
        for name, p in get_plugin_file_paths().items():
            if not p.exists():
                unregister_plugin(name)
    except Exception as e:
        logger.debug("Failed checking tracked plugin file paths: %s", e)

    # Check sys.modules for any loaded dynamic tools
    for mod_name in list(sys.modules.keys()):
        if mod_name.startswith("zelyr.dynamic_tools."):
            tool_name = mod_name[len("zelyr.dynamic_tools."):]
            mod = sys.modules.get(mod_name)
            file_path = getattr(mod, "__file__", None)
            if file_path and not Path(file_path).exists():
                try:
                    from zelyr.core.plugins import unregister_plugin
                    unregister_plugin(tool_name)
                except Exception:
                    pass


def reconcile_tool_capabilities(
    store: Optional[MemoryStore] = None,
    schemas: Optional[List[Dict[str, Any]]] = None,
    tools_dir: Optional[Path] = None,
) -> Dict[str, int]:
    """Reconcile capability records in MemoryStore with registered active tools.

    - Unregisters any tools whose files were unlinked from disk.
    - Gathers currently valid registered tool names from get_tool_schemas(0).
    - Queries MemoryStore for active records where category = 'capability' AND is_active = 1 AND key LIKE 'tool.%'.
    - Deactivates any capability records whose tool name is not in the active tool names set.
    - Strictly preserves records in all other categories (preference, environment, homelab, workflow).

    Returns a dict with counts, e.g. {"deactivated": count}.
    """
    mem_store = store or MemoryStore()

    _sync_disk_unlinked_tools(tools_dir=tools_dir)

    if schemas is None:
        try:
            from zelyr.core.plugins import get_tool_schemas
            schemas = get_tool_schemas(0)
        except Exception as e:
            logger.warning("Could not load tool schemas for capability reconciliation: %s", e)
            schemas = []

    active_tool_names = set()
    for s in schemas:
        fn = s.get("function", {})
        name = fn.get("name") or s.get("name")
        if name:
            active_tool_names.add(name)

    deactivated_count = 0
    now = time.time()

    with mem_store._write_lock:
        with mem_store._get_conn() as conn:
            cursor = conn.execute(
                """
                SELECT id, key, content FROM memories
                WHERE category = 'capability' AND is_active = 1 AND key LIKE 'tool.%'
                """
            )
            rows = cursor.fetchall()
            for row in rows:
                key = row["key"] or ""
                if key.startswith("tool."):
                    tool_name = key[len("tool."):]
                    if tool_name not in active_tool_names:
                        conn.execute(
                            "UPDATE memories SET is_active = 0, updated_at = ? WHERE id = ?",
                            (now, row["id"]),
                        )
                        deactivated_count += 1
            if deactivated_count > 0:
                conn.commit()

    return {"deactivated": deactivated_count}


def index_tool_capabilities(
    store: Optional[MemoryStore] = None,
    schemas: Optional[List[Dict[str, Any]]] = None,
    tools_dir: Optional[Path] = None,
) -> int:
    """Index registered tool capabilities and reconcile deleted capabilities into MemoryStore.

    All reads, deactivations, superseding updates, and inserts run inside a single SQLite
    transaction (at most 1 commit total; 0 commits when nothing changed).

    Returns the number of newly indexed or updated tools.
    """
    use_cache = store is None and schemas is None
    _sync_disk_unlinked_tools(tools_dir=tools_dir)

    if schemas is None:
        try:
            from zelyr.core.plugins import get_tool_schemas
            schemas = get_tool_schemas(0)
        except Exception as e:
            logger.warning("Could not load tool schemas for capability indexing: %s", e)
            schemas = []

    db_key = str(store.db_path) if store is not None else str(get_db_path())
    cache_key = (db_key, str(tools_dir) if tools_dir is not None else "")
    fingerprint = _compute_schemas_fingerprint(schemas, tools_dir=tools_dir) if use_cache else ""
    if use_cache and _LAST_INDEXED_FINGERPRINT.get(cache_key) == fingerprint:
        return 0

    mem_store = store or MemoryStore()

    desired: Dict[str, str] = {}
    for s in schemas:
        try:
            fn = s.get("function", {})
            name = fn.get("name") or s.get("name")
            if not name:
                continue
            desc = (fn.get("description") or "").strip()
            key = f"tool.{name}"
            desired[key] = f"{name}: {desc}" if desc else f"{name}"
        except Exception as err:
            logger.warning("Failed to parse capability for schema %s: %s", s, err)

    indexed_count = 0
    mutated = False
    now = time.time()

    with mem_store._write_lock:
        with mem_store._get_conn() as conn:
            rows = conn.execute(
                """
                SELECT id, key, content FROM memories
                WHERE category = 'capability' AND is_active = 1 AND key LIKE 'tool.%'
                ORDER BY id DESC
                """
            ).fetchall()

            active_by_key: Dict[str, List[Tuple[int, str]]] = {}
            for row in rows:
                k = row["key"] or ""
                active_by_key.setdefault(k, []).append((int(row["id"]), row["content"] or ""))

            # 1. Reconcile removed/unlinked tools in the same transaction
            for k, id_contents in active_by_key.items():
                if k not in desired:
                    for row_id, _ in id_contents:
                        conn.execute(
                            "UPDATE memories SET is_active = 0, updated_at = ? WHERE id = ?",
                            (now, row_id),
                        )
                        mutated = True

            # 2. Insert new or updated tool capabilities (superseding older active rows)
            for key, content in desired.items():
                existing = active_by_key.get(key)
                if existing and existing[0][1] == content:
                    continue
                cur = conn.execute(
                    """
                    INSERT INTO memories (category, key, content, confidence, is_active, created_at, updated_at, access_count)
                    VALUES ('capability', ?, ?, 1.0, 1, ?, ?, 0)
                    """,
                    (key, content, now, now),
                )
                new_id = cur.lastrowid
                if existing:
                    for old_id, _ in existing:
                        conn.execute(
                            "UPDATE memories SET is_active = 0, superseded_by = ?, updated_at = ? WHERE id = ?",
                            (new_id, now, old_id),
                        )
                indexed_count += 1
                mutated = True

            if mutated:
                conn.commit()

    if use_cache:
        _LAST_INDEXED_FINGERPRINT[cache_key] = fingerprint

    return indexed_count
