"""Unit tests for provenance-labeled memory and budget-8k zero-bloat gating."""

from __future__ import annotations

from pathlib import Path

import pytest

from zelyr.memory.provenance import ProvenanceMemoryStore


def test_provenance_priority_and_overwrite_protection(tmp_path: Path) -> None:
    store = ProvenanceMemoryStore(tmp_path / "memory.db")
    assert store.put("project_name", "zelyr-core", "observed_source", source_ref="pyproject.toml") is True
    assert store.put("preferred_model", "qwen3:1.7b", "user_confirmed") is True
    assert store.put("old_note", "from backup", "transcript_imported") is True
    assert store.put("guess_key", "maybe port 9000", "model_inferred") is True

    # Lower-priority model_inferred must NOT overwrite observed_source or user_confirmed.
    assert store.put("project_name", "wrong-guess", "model_inferred") is False
    assert store.put("preferred_model", "other-model", "observed_source") is False
    assert store.get("project_name").value == "zelyr-core"
    assert store.get("preferred_model").value == "qwen3:1.7b"

    # Higher-priority user_confirmed DOES override model_inferred.
    assert store.put("guess_key", "port 41146", "user_confirmed") is True
    assert store.get("guess_key").provenance == "user_confirmed"

    ranked = store.list_ranked()
    priorities = [e.priority for e in ranked]
    assert priorities == sorted(priorities, reverse=True)

    with pytest.raises(ValueError):
        store.put("bad", "x", "unknown_origin")


def test_budget_8k_format_zero_bloat_and_labels_inferred(tmp_path: Path) -> None:
    store = ProvenanceMemoryStore(tmp_path / "memory.db")
    store.put("project_name", "zelyr-core", "observed_source")
    store.put("port_guess", "maybe 9999", "model_inferred")

    # Zero prompt bloat on greetings and plain chat.
    assert store.format_for_budget_8k("hi") == ""
    assert store.format_for_budget_8k("What is 17 + 25? Reply with just the number.") == ""

    rendered = store.format_for_budget_8k("Remember the project_name and port_guess config")
    assert "[observed_source] project_name: zelyr-core" in rendered
    assert "[unverified guess | model_inferred] port_guess: maybe 9999" in rendered
