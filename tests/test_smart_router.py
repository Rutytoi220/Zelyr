"""Unit tests for SmartRouter v1 (discovery, profiles, routing, offline catalog fallback)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from zelyr.engine import smart_router as sr
from zelyr.engine import wiring


def test_parse_ollama_list():
    raw = """\
NAME                    ID              SIZE      MODIFIED
qwen3:0.6b              abc123          522 MB    2 days ago
qwen2.5-coder:7b        def456          4.7 GB    1 week ago
llama3.2:1b             ghi789          1.3 GB    3 weeks ago
"""
    models = sr.parse_ollama_list(raw)
    assert [m.name for m in models] == ["qwen3:0.6b", "qwen2.5-coder:7b", "llama3.2:1b"]
    assert all(m.provider == "ollama" for m in models)
    assert models[0].size_gb == round(522 / 1024.0, 3)
    assert models[1].size_gb == 4.7
    assert "coding" in models[1].capabilities


def test_parse_strata_models_json():
    payload = {
        "data": [
            {"id": "qwen4-35b-a3b-compact", "object": "model", "size": 21 * (1024 ** 3)},
            {"id": "deepseek-coder-v2", "object": "model"},
        ]
    }
    models = sr.parse_strata_models_json(payload)
    assert [m.selector for m in models] == [
        "strata/qwen4-35b-a3b-compact",
        "strata/deepseek-coder-v2",
    ]
    assert models[0].size_gb == 21.0
    assert "coding" in models[1].capabilities


def test_auto_route_coding_prefers_coder_when_similar_tier():
    discovered = [
        sr.DiscoveredModel(provider="ollama", name="qwen3:0.6b", size_gb=0.5),
        sr.DiscoveredModel(provider="ollama", name="llama3.2:3b", size_gb=2.0),
        sr.DiscoveredModel(provider="ollama", name="qwen2.5-coder:7b", size_gb=4.7, capabilities=("coding",)),
        sr.DiscoveredModel(provider="ollama", name="qwen3:8b", size_gb=5.2),
    ]
    decision = sr.route_prompt("Fix the bug in server.py and run pytest", discovered=discovered, mode="auto")
    assert decision.provider == "ollama"
    assert decision.model == "qwen2.5-coder:7b"
    assert decision.bucket == "coding"
    assert decision.compact_recommended is False
    assert decision.format_line().startswith("[router] mode=auto bucket=coding -> ollama/qwen2.5-coder:7b")


def test_auto_route_browser_desktop_prefers_larger_stronger_model():
    discovered = [
        sr.DiscoveredModel(provider="ollama", name="qwen3:1.7b", size_gb=1.1),
        sr.DiscoveredModel(provider="ollama", name="qwen2.5-coder:7b", size_gb=4.7, capabilities=("coding",)),
        sr.DiscoveredModel(provider="strata", name="qwen4-35b-a3b-compact", size_gb=20.0),
    ]
    decision = sr.route_prompt(
        "Open the browser tab, inspect the DOM snapshot, and focus the Hyprland desktop window",
        discovered=discovered,
        mode="auto",
    )
    assert decision.provider == "strata"
    assert decision.model == "qwen4-35b-a3b-compact"
    assert decision.bucket in ("browser", "desktop")
    assert decision.compact_recommended is False


def test_auto_route_single_backend_fallback():
    only_ollama = [sr.DiscoveredModel(provider="ollama", name="qwen3:1.7b", size_gb=1.1)]
    decision = sr.route_prompt("Wire ui.send.clicked to play firework.wav", discovered=only_ollama, mode="auto")
    assert decision.provider == "ollama"
    assert decision.model == "qwen3:1.7b"
    assert decision.compact_recommended is True


def test_auto_route_no_models_discovered_fallback():
    decision = sr.route_prompt("Read hello.txt", discovered=[], mode="auto")
    assert decision.provider == "ollama"
    assert decision.model == "qwen2.5-coder:7b"
    assert "fallback" in decision.reason


def test_manual_mode_and_explicit_override_always_win(tmp_path, monkeypatch):
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path))
    wiring.set_setting(
        "router",
        {
            "mode": "manual",
            "manual_provider": "ollama",
            "manual_model": "qwen3:1.7b",
            "preferred_by_bucket": {},
            "catalog_url": None,
        },
    )
    discovered = [sr.DiscoveredModel(provider="strata", name="qwen4-35b-a3b-compact", size_gb=20.0)]
    dec_cfg = sr.route_prompt("Complex browser task", discovered=discovered)
    assert dec_cfg.mode == "manual"
    assert dec_cfg.provider == "ollama"
    assert dec_cfg.model == "qwen3:1.7b"

    dec_explicit = sr.route_prompt(
        "Complex browser task",
        manual_model="strata/qwen4-35b-a3b-compact",
        discovered=discovered,
    )
    assert dec_explicit.mode == "manual"
    assert dec_explicit.provider == "strata"
    assert dec_explicit.model == "qwen4-35b-a3b-compact"


def test_unknown_model_heuristic_profile():
    tiny = sr.infer_profile("mystery-llm:1.5b")
    assert tiny.source == "heuristic"
    assert tiny.quality_tier == "tiny"
    assert "fast" in tiny.best_for

    coder = sr.infer_profile("super-coder-14b")
    assert coder.source == "heuristic"
    assert coder.quality_tier == "medium"
    assert "coding" in coder.best_for

    large = sr.infer_profile("nova-70b-instruct")
    assert large.source == "heuristic"
    assert large.quality_tier == "large"


def test_offline_catalog_url_falls_back_cleanly(tmp_path, monkeypatch):
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path))
    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.get.side_effect = RuntimeError("network unreachable")

    with patch("zelyr.engine.smart_router.httpx.Client", return_value=mock_client):
        catalog = sr.load_model_catalog(catalog_url="https://example.invalid/model-list", timeout=0.1)

    assert len(catalog) == len(sr.BUILTIN_MODEL_PROFILES)
    assert all(entry["source"] == "builtin" for entry in catalog)
