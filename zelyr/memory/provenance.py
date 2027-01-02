"""Provenance-labeled memory layer preventing inferred guesses from masquerading as facts.

Every stored entry is tagged with one of 4 explicit origins ordered by trust:
- ``user_confirmed`` (priority 4)
- ``observed_source`` (priority 3)
- ``transcript_imported`` (priority 2)
- ``model_inferred`` (priority 1)
"""

from __future__ import annotations

import os
import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

from zelyr.compat import config_dir

PROVENANCE_PRIORITY: Dict[str, int] = {
    "user_confirmed": 4,
    "observed_source": 3,
    "transcript_imported": 2,
    "model_inferred": 1,
}

VALID_PROVENANCES: tuple[str, ...] = tuple(PROVENANCE_PRIORITY.keys())

_PLAIN_GREETING_RE = re.compile(
    r"^\s*(?:hi|hello|hey|yo|sup|thanks|thank you|ok|okay|ping|pong|good\s+(?:morning|night))[!?.]*\s*$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ProvenanceMemoryEntry:
    key: str
    value: str
    provenance: str
    priority: int
    source_ref: str
    updated_at: float

    def format_line(self) -> str:
        if self.provenance == "model_inferred":
            return f"- [unverified guess | model_inferred] {self.key}: {self.value}"
        return f"- [{self.provenance}] {self.key}: {self.value}"


def default_provenance_db_path() -> Path:
    override = os.environ.get("ZELYR_CONFIG_DIR", "").strip()
    base = Path(os.path.expanduser(override)) if override else config_dir()
    base.mkdir(parents=True, exist_ok=True)
    return base / "memory.db"


class ProvenanceMemoryStore:
    """SQLite store enforcing origin tracking and read-time trust priority."""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else default_provenance_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS memory_provenance (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    provenance TEXT NOT NULL,
                    priority INTEGER NOT NULL,
                    source_ref TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL
                )
                """
            )

    def put(
        self,
        key: str,
        value: str,
        provenance: str,
        *,
        source_ref: str = "",
        force: bool = False,
    ) -> bool:
        """Store a provenance-labeled fact.

        Refuses to overwrite a higher-priority entry (e.g., ``user_confirmed`` or
        ``observed_source``) with a lower-priority entry (e.g., ``model_inferred``)
        unless ``force=True``. Returns ``True`` if written, ``False`` if rejected.
        """
        prov = str(provenance or "").strip().lower()
        if prov not in PROVENANCE_PRIORITY:
            raise ValueError(f"Unknown provenance {provenance!r}; expected one of {VALID_PROVENANCES}")
        new_prio = PROVENANCE_PRIORITY[prov]
        now = time.time()
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT priority FROM memory_provenance WHERE key = ?",
                (str(key),),
            ).fetchone()
            if existing is not None and not force and int(existing["priority"]) > new_prio:
                return False
            conn.execute(
                """
                INSERT INTO memory_provenance (key, value, provenance, priority, source_ref, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    provenance = excluded.provenance,
                    priority = excluded.priority,
                    source_ref = excluded.source_ref,
                    updated_at = excluded.updated_at
                """,
                (str(key), str(value), prov, new_prio, str(source_ref), now),
            )
        return True

    def get(self, key: str) -> Optional[ProvenanceMemoryEntry]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM memory_provenance WHERE key = ?", (str(key),)).fetchone()
        if row is None:
            return None
        return ProvenanceMemoryEntry(
            key=row["key"],
            value=row["value"],
            provenance=row["provenance"],
            priority=int(row["priority"]),
            source_ref=row["source_ref"],
            updated_at=float(row["updated_at"]),
        )

    def list_ranked(self, *, query: str = "", limit: int = 8) -> List[ProvenanceMemoryEntry]:
        """Return entries sorted by ``priority DESC, updated_at DESC``."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM memory_provenance ORDER BY priority DESC, updated_at DESC"
            ).fetchall()
        entries = [
            ProvenanceMemoryEntry(
                key=r["key"],
                value=r["value"],
                provenance=r["provenance"],
                priority=int(r["priority"]),
                source_ref=r["source_ref"],
                updated_at=float(r["updated_at"]),
            )
            for r in rows
        ]
        q = str(query or "").strip().lower()
        if q:
            tokens = [t for t in re.findall(r"[a-z0-9_]+", q) if len(t) >= 3]
            if tokens:
                matched = [
                    e for e in entries
                    if any(t in e.key.lower() or t in e.value.lower() for t in tokens)
                ]
                if matched:
                    entries = matched
        return entries[: max(1, int(limit))]

    def format_for_budget_8k(
        self,
        query: str,
        *,
        max_tokens: int = 150,
        limit: int = 5,
    ) -> str:
        """Render high-priority provenance memories for ``budget-8k`` prompts.

        Returns ``""`` (zero prompt bloat) on idle greetings and plain-chat turns
        that do not reference tools, workspace state, or memory keywords.
        """
        q = str(query or "").strip()
        if not q or _PLAIN_GREETING_RE.match(q):
            return ""
        from zelyr.engine.edge_profile import edge_should_attach_tools

        mentions_memory = bool(re.search(r"\b(?:remember|memory|prefer|setting|fact|config|earlier|previous)\b", q, re.IGNORECASE))
        if not edge_should_attach_tools(q) and not mentions_memory:
            return ""
        entries = self.list_ranked(query=q, limit=limit)
        if not entries:
            return ""
        max_chars = max(40, int(max_tokens) * 4)
        lines = ["[Memory (by trust priority)]"]
        used = len(lines[0])
        for entry in entries:
            line = entry.format_line()
            if used + len(line) + 1 > max_chars:
                break
            lines.append(line)
            used += len(line) + 1
        return "\n".join(lines) if len(lines) > 1 else ""
