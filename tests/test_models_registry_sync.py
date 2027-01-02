"""Headless unit tests for remote catalog sync, local /api/show probing, and provenance priority."""

from __future__ import annotations

import stat
from pathlib import Path
from typing import Any, Dict, List

import httpx

from zelyr.engine.models_registry import (
    _is_private_or_custom_model,
    fetch_remote_catalog,
    parse_models_md,
    probe_ollama_model_local,
    sync_models_registry,
)
from zelyr.engine.smart_router import DiscoveredModel


class _FakeResponse:
    def __init__(self, status_code: int, body: Any = None, headers: Dict[str, str] | None = None, text: str = "") -> None:
        self.status_code = status_code
        self._body = body
        self.headers = headers or {}
        self.text = text

    def json(self) -> Any:
        return self._body

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("err", request=httpx.Request("GET", "https://zelyr.org/models.json"), response=httpx.Response(self.status_code))


class _FakeHttpClient:
    def __init__(self, responses: Dict[str, Any]) -> None:
        self.responses = responses
        self.requests: List[Dict[str, Any]] = []

    def get(self, url: str, headers: Dict[str, str] | None = None, timeout: float = 5.0) -> _FakeResponse:
        self.requests.append({"method": "GET", "url": url, "headers": headers or {}, "timeout": timeout})
        val = self.responses.get(url)
        if isinstance(val, Exception):
            raise val
        return val

    def post(self, url: str, json: Dict[str, Any] | None = None, timeout: float = 2.0) -> _FakeResponse:
        self.requests.append({"method": "POST", "url": url, "json": json or {}, "timeout": timeout})
        val = self.responses.get(url)
        if isinstance(val, Exception):
            raise val
        return val


def test_remote_catalog_200_304_timeout_and_validation(tmp_path: Path) -> None:
    cache_path = tmp_path / "models_catalog_cache.json"
    url = "https://zelyr.org/models.json"

    # Reject unsafe URL schemes.
    bad_entries, bad_status = fetch_remote_catalog(catalog_url="file:///etc/passwd", cache_path=cache_path)
    assert bad_entries == {}
    assert bad_status == "invalid_url"

    # 200 OK with one valid entry (with unsafe chars in notes) and one invalid entry.
    client_200 = _FakeHttpClient(
        {
            url: _FakeResponse(
                200,
                body={
                    "models": [
                        {
                            "provider": "ollama",
                            "name": "qwen3:4b",
                            "size_gb": 2.5,
                            "tier": "small",
                            "domains": ["casual", "coding", "not_a_real_domain"],
                            "vision": False,
                            "tools": True,
                            "max_complexity": 0.55,
                            "notes": "curated|safe; $(rm -rf /)",
                        },
                        {"name": "bad-tier", "tier": "godmode", "domains": ["casual"]},
                    ]
                },
                headers={"ETag": '"etag-v1"'},
            )
        }
    )
    entries, status = fetch_remote_catalog(catalog_url=url, cache_path=cache_path, http_client=client_200)
    assert status == "updated"
    assert "ollama/qwen3:4b" in entries
    assert "ollama/bad-tier" not in entries
    m = entries["ollama/qwen3:4b"]
    assert m.provenance == "remote_curated"
    assert m.domains == ("casual", "coding")
    assert "|" not in m.notes and ";" not in m.notes and "$" not in m.notes
    assert stat.S_IMODE(cache_path.stat().st_mode) == 0o600

    # 304 Not Modified reuses cache and sends If-None-Match.
    client_304 = _FakeHttpClient({url: _FakeResponse(304)})
    entries_304, status_304 = fetch_remote_catalog(catalog_url=url, cache_path=cache_path, http_client=client_304)
    assert status_304 == "not_modified"
    assert client_304.requests[0]["headers"].get("If-None-Match") == '"etag-v1"'
    assert "ollama/qwen3:4b" in entries_304

    # Network timeout falls back gracefully to cached catalog.
    client_timeout = _FakeHttpClient({url: httpx.ReadTimeout("timed out")})
    entries_fb, status_fb = fetch_remote_catalog(catalog_url=url, cache_path=cache_path, http_client=client_timeout)
    assert status_fb == "cache_fallback"
    assert "ollama/qwen3:4b" in entries_fb

    # Timeout with no cache returns offline_fallback without crashing.
    entries_off, status_off = fetch_remote_catalog(
        catalog_url=url,
        cache_path=tmp_path / "missing_cache.json",
        http_client=client_timeout,
    )
    assert status_off == "offline_fallback"
    assert entries_off == {}


def test_unknown_model_local_api_show_probe(tmp_path: Path) -> None:
    show_url = "http://127.0.0.1:11434/api/show"
    client = _FakeHttpClient(
        {
            show_url: _FakeResponse(
                200,
                body={
                    "details": {
                        "family": "qwen3",
                        "parameter_size": "8.0B",
                        "quantization_level": "Q4_K_M",
                    },
                    "model_info": {
                        "general.architecture": "qwen3",
                        "qwen3.context_length": 40960,
                    },
                    "capabilities": ["completion", "tools", "thinking"],
                },
            )
        }
    )
    probed = probe_ollama_model_local("mystery:8b", http_client=client)
    assert probed is not None
    assert probed.provenance == "local_probed"
    assert probed.tier == "medium"
    assert probed.tools is True
    assert probed.vision is False
    assert "reasoning" in probed.domains
    assert "arch=qwen3" in probed.notes
    assert "params=8B" in probed.notes
    assert "quant=Q4_K_M" in probed.notes
    assert "ctx=40960" in probed.notes


def test_provenance_priority_and_opt_in_web_enrichment(tmp_path: Path) -> None:
    md_path = tmp_path / "MODELS.md"
    cache_path = tmp_path / "cache.json"
    url = "https://zelyr.org/models.json"

    # Seed MODELS.md with a user_override entry.
    md_path.write_text(
        "\n".join(
            [
                "# Zelyr Model Registry (`MODELS.md`)",
                "",
                "| selector | provider | name | size_gb | tier | domains | vision | tools | max_complexity | installed | enabled | notes |",
                "|---|---|---|---:|---|---|---|---:|---:|---|---|---|",
                "| ollama/pinned:4b | ollama | pinned:4b | 2.50 | large | coding,reasoning | no | yes | 0.99 | yes | no | pinned by user |",
                "",
            ]
        ),
        encoding="utf-8",
    )

    client = _FakeHttpClient(
        {
            url: _FakeResponse(
                200,
                body={
                    "models": [
                        {
                            "provider": "ollama",
                            "name": "pinned:4b",
                            "tier": "tiny",
                            "domains": ["casual"],
                            "vision": False,
                            "tools": False,
                            "max_complexity": 0.2,
                            "notes": "remote should not override",
                        },
                        {
                            "provider": "ollama",
                            "name": "curated:7b",
                            "tier": "medium",
                            "domains": ["casual", "coding", "reasoning"],
                            "vision": False,
                            "tools": True,
                            "max_complexity": 0.8,
                            "notes": "curated benchmark entry",
                        },
                    ]
                },
            ),
            "http://127.0.0.1:11434/api/show": _FakeResponse(
                200,
                body={
                    "details": {"family": "llama", "parameter_size": "3.0B", "quantization_level": "Q4_K_M"},
                    "model_info": {"general.architecture": "llama", "llama.context_length": 8192},
                    "capabilities": ["completion"],
                },
            ),
        }
    )

    web_calls: List[str] = []

    def _fake_web(name: str) -> Dict[str, Any]:
        web_calls.append(name)
        return {"notes": f"public benchmark note for {name}"}

    discovered = [
        DiscoveredModel(provider="ollama", name="pinned:4b", size_gb=2.5),
        DiscoveredModel(provider="ollama", name="curated:7b", size_gb=4.7),
        DiscoveredModel(provider="ollama", name="zelyr-qwen3:1.7b-v5", size_gb=1.1),
        DiscoveredModel(provider="ollama", name="localhost:5000/test/foo", size_gb=2.0),
        DiscoveredModel(provider="ollama", name="public-new:3b", size_gb=1.9),
    ]

    # Default enrich_web=False must NEVER call web_enrich_fn.
    summary = sync_models_registry(
        path=md_path,
        discovered=discovered,
        remote=True,
        catalog_url=url,
        cache_path=cache_path,
        probe_unknown=True,
        enrich_web=False,
        http_client=client,
        web_enrich_fn=_fake_web,
    )
    assert summary.remote_status == "updated"
    assert web_calls == []
    by_sel = {m.selector: m for m in parse_models_md(md_path)}

    # user_override is untouched.
    assert by_sel["ollama/pinned:4b"].tier == "large"
    assert by_sel["ollama/pinned:4b"].enabled is False
    assert by_sel["ollama/pinned:4b"].provenance == "user_override"

    # remote_curated wins for curated:7b.
    assert by_sel["ollama/curated:7b"].provenance == "remote_curated"
    assert by_sel["ollama/curated:7b"].tier == "medium"

    # Unknown model gets local_probed provenance.
    assert by_sel["ollama/public-new:3b"].provenance == "local_probed"

    # Opt-in enrich_web=True skips private/custom/localhost names and never overwrites user/remote.
    assert _is_private_or_custom_model("zelyr-qwen3:1.7b-v5") is True
    assert _is_private_or_custom_model("localhost:5000/test/foo") is True
    summary2 = sync_models_registry(
        path=md_path,
        discovered=discovered,
        remote=True,
        catalog_url=url,
        cache_path=cache_path,
        probe_unknown=False,
        enrich_web=True,
        http_client=client,
        web_enrich_fn=_fake_web,
    )
    assert "zelyr-qwen3:1.7b-v5" not in web_calls
    assert "localhost:5000/test/foo" not in web_calls
    assert "pinned:4b" not in web_calls
    assert "curated:7b" not in web_calls
    assert web_calls == ["public-new:3b"]
    # Existing local_probed specs are preserved (not overwritten by web_inferred).
    by_sel2 = {m.selector: m for m in parse_models_md(md_path)}
    assert by_sel2["ollama/public-new:3b"].provenance == "local_probed"
    assert summary2.web_enriched == ()


def test_tagless_large_latest_model_infers_large_tier() -> None:
    from zelyr.engine.models_registry import _infer_domains_and_caps

    qwen4 = DiscoveredModel(provider="ollama", name="qwen4:latest", size_gb=36.0)
    tier, domains, _vis, _tools, max_c = _infer_domains_and_caps(qwen4)
    assert tier == "large"
    assert max_c == 1.0
    assert "coding" in domains
    assert "reasoning" in domains

    # Explicit parameter count in tag still takes precedence over size_gb.
    small_named = DiscoveredModel(provider="ollama", name="qwen3:4b", size_gb=20.0)
    tier_named, _d2, _v2, _t2, max_c2 = _infer_domains_and_caps(small_named)
    assert tier_named == "small"
    assert max_c2 == 0.55
