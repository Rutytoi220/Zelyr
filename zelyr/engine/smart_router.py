"""SmartRouter v1 — local model discovery, profile catalog, and prompt-aware routing.

Reuses ``classify_goal_buckets()`` and ``should_use_compact_mode()`` from
``zelyr.engine.tool_diet``, ``probe_strata_models()`` from ``zelyr.llm.strata``,
and settings storage from ``zelyr.engine.wiring``.
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import httpx

from zelyr.engine import wiring
from zelyr.engine.tool_diet import classify_goal_buckets, should_use_compact_mode
from zelyr.llm.strata import probe_strata_models

logger = logging.getLogger(__name__)

_TIER_ORDER: Dict[str, int] = {
    "tiny": 1,
    "small": 2,
    "medium": 3,
    "large": 4,
}

_SIZE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(GB|MB|KB|B)\b", re.IGNORECASE)
_PARAM_RE = re.compile(r"(?:^|[:\-_/])(\d+(?:\.\d+)?)b(?=$|[:\-_/\s])", re.IGNORECASE)

DEFAULT_ROUTER_SETTINGS: Dict[str, Any] = {
    "mode": "auto",
    "manual_model": None,
    "manual_provider": None,
    "preferred_by_bucket": {},
    "catalog_url": None,
}

# Built-in profiles ordered from more-specific patterns to family wildcards.
BUILTIN_MODEL_PROFILES: tuple[Dict[str, Any], ...] = (
    {
        "pattern": "qwen4-*",
        "quality_tier": "large",
        "best_for": ["coding", "browser", "desktop", "wiring", "general"],
        "strengths": ["strong tool calling", "multi-step planning", "cross-domain reliability"],
        "weaknesses": ["higher memory footprint"],
    },
    {
        "pattern": "qwen3:0.6b*",
        "quality_tier": "tiny",
        "best_for": ["fast"],
        "strengths": ["ultra-fast", "minimal RAM"],
        "weaknesses": ["weak tool calling", "prone to malformed JSON"],
    },
    {
        "pattern": "qwen3:1.7b*",
        "quality_tier": "tiny",
        "best_for": ["fast", "wiring"],
        "strengths": ["very fast", "handles simple 1-step compact tool calls"],
        "weaknesses": ["limited multi-step reasoning"],
    },
    {
        "pattern": "qwen3:4b*",
        "quality_tier": "small",
        "best_for": ["fast", "wiring", "general"],
        "strengths": ["good speed/quality balance", "compact RAM"],
        "weaknesses": ["less reliable on long multi-app workflows"],
    },
    {
        "pattern": "qwen3:8b*",
        "quality_tier": "medium",
        "best_for": ["coding", "wiring", "general"],
        "strengths": ["balanced reasoning", "solid local tool use"],
        "weaknesses": ["slower than tiny models on CPU"],
    },
    {
        "pattern": "qwen3*",
        "quality_tier": "medium",
        "best_for": ["coding", "wiring", "general"],
        "strengths": ["general reasoning", "tool calling"],
        "weaknesses": ["varies by parameter size"],
    },
    {
        "pattern": "qwen2.5-coder*",
        "quality_tier": "medium",
        "best_for": ["coding", "wiring"],
        "strengths": ["strong code generation", "reliable syntax and patching"],
        "weaknesses": ["weaker on GUI/browser navigation than larger models"],
    },
    {
        "pattern": "deepseek-coder*",
        "quality_tier": "medium",
        "best_for": ["coding"],
        "strengths": ["strong code editing and debugging"],
        "weaknesses": ["less tuned for desktop/browser orchestration"],
    },
    {
        "pattern": "llama3.2:1b*",
        "quality_tier": "tiny",
        "best_for": ["fast"],
        "strengths": ["very low latency", "tiny footprint"],
        "weaknesses": ["weak tool calling", "struggles with complex schemas"],
    },
    {
        "pattern": "llama3.2*",
        "quality_tier": "small",
        "best_for": ["fast", "general"],
        "strengths": ["responsive local chat", "low RAM"],
        "weaknesses": ["modest coding and multi-step tool reliability"],
    },
    {
        "pattern": "laguna*",
        "quality_tier": "medium",
        "best_for": ["browser", "desktop", "coding", "general"],
        "strengths": ["versatile local agentic model"],
        "weaknesses": ["less specialized than dedicated coder models"],
    },
)


@dataclass(frozen=True)
class DiscoveredModel:
    provider: str
    name: str
    size_gb: Optional[float] = None
    capabilities: tuple[str, ...] = ()

    @property
    def selector(self) -> str:
        return f"{self.provider}/{self.name}"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "provider": self.provider,
            "name": self.name,
            "selector": self.selector,
            "size_gb": self.size_gb,
            "capabilities": list(self.capabilities),
        }


@dataclass(frozen=True)
class ModelProfile:
    pattern: str
    quality_tier: str
    best_for: tuple[str, ...]
    strengths: tuple[str, ...]
    weaknesses: tuple[str, ...]
    source: str = "builtin"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RouteDecision:
    provider: str
    model: str
    bucket: str
    reason: str
    compact_recommended: bool
    mode: str = "auto"

    def format_line(self) -> str:
        return (
            f"[router] mode={self.mode} bucket={self.bucket} -> "
            f"{self.provider}/{self.model} ({self.reason})"
        )

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def get_router_settings() -> Dict[str, Any]:
    """Return effective router settings merged with defaults (no secrets stored)."""
    all_settings = wiring.list_settings()
    raw = all_settings.get("router")
    merged = dict(DEFAULT_ROUTER_SETTINGS)
    merged["preferred_by_bucket"] = {}
    if isinstance(raw, dict):
        if raw.get("mode") in ("auto", "manual"):
            merged["mode"] = raw["mode"]
        if isinstance(raw.get("manual_model"), str) and raw["manual_model"].strip():
            merged["manual_model"] = raw["manual_model"].strip()
        if isinstance(raw.get("manual_provider"), str) and raw["manual_provider"].strip():
            merged["manual_provider"] = raw["manual_provider"].strip().lower()
        if isinstance(raw.get("preferred_by_bucket"), dict):
            merged["preferred_by_bucket"] = {
                str(k): str(v)
                for k, v in raw["preferred_by_bucket"].items()
                if isinstance(k, str) and isinstance(v, str) and v.strip()
            }
        if isinstance(raw.get("catalog_url"), str) and raw["catalog_url"].strip():
            merged["catalog_url"] = raw["catalog_url"].strip()
    return merged


def get_catalog_cache_path() -> Path:
    return wiring.get_settings_path().parent / "model_catalog.json"


def _normalize_profile_list(raw: Any, source: str) -> List[Dict[str, Any]]:
    items: Any = raw
    if isinstance(raw, dict):
        items = raw.get("profiles") or raw.get("models") or []
    if not isinstance(items, list):
        return []
    out: List[Dict[str, Any]] = []
    for entry in items:
        if not isinstance(entry, dict):
            continue
        pattern = str(entry.get("pattern") or entry.get("name") or "").strip()
        tier = str(entry.get("quality_tier") or "medium").strip().lower()
        if not pattern:
            continue
        if tier not in _TIER_ORDER:
            tier = "medium"
        out.append({
            "pattern": pattern,
            "quality_tier": tier,
            "best_for": [str(x).strip().lower() for x in (entry.get("best_for") or []) if str(x).strip()],
            "strengths": [str(x).strip() for x in (entry.get("strengths") or []) if str(x).strip()],
            "weaknesses": [str(x).strip() for x in (entry.get("weaknesses") or []) if str(x).strip()],
            "source": source,
        })
    return out


def load_model_catalog(
    *,
    catalog_url: Optional[str] = None,
    timeout: float = 1.5,
) -> List[Dict[str, Any]]:
    """Load model profiles from optional remote URL (cached locally) + built-in defaults.

    Fails silently back to local cache and built-in catalog when offline.
    """
    settings = get_router_settings()
    url = catalog_url if catalog_url is not None else settings.get("catalog_url")
    cache_path = get_catalog_cache_path()
    remote_profiles: List[Dict[str, Any]] = []

    if isinstance(url, str) and url.strip().startswith(("http://", "https://")):
        try:
            with httpx.Client(timeout=timeout) as client:
                resp = client.get(url.strip())
            resp.raise_for_status()
            parsed = _normalize_profile_list(resp.json(), source="remote")
            if parsed:
                remote_profiles = parsed
                try:
                    wiring._atomic_write_json(cache_path, {"profiles": parsed})
                except OSError:
                    pass
        except Exception as exc:
            logger.debug("[smart_router] Catalog fetch failed for %s: %s", url, exc)

    if not remote_profiles and cache_path.is_file():
        cached = wiring._read_json_file(cache_path, None)
        remote_profiles = _normalize_profile_list(cached, source="cache")

    builtin = _normalize_profile_list(list(BUILTIN_MODEL_PROFILES), source="builtin")
    return [*remote_profiles, *builtin]


def infer_profile(
    model_name: str,
    catalog: Optional[Sequence[Dict[str, Any]]] = None,
) -> ModelProfile:
    """Resolve a profile for ``model_name`` via catalog patterns or heuristic fallback."""
    clean = str(model_name or "").strip()
    low = clean.lower()
    entries = list(catalog) if catalog is not None else load_model_catalog()

    for entry in entries:
        pat = str(entry.get("pattern") or "").strip().lower()
        if pat and (low == pat or fnmatch(low, pat)):
            return ModelProfile(
                pattern=str(entry["pattern"]),
                quality_tier=str(entry.get("quality_tier") or "medium"),
                best_for=tuple(entry.get("best_for") or ()),
                strengths=tuple(entry.get("strengths") or ()),
                weaknesses=tuple(entry.get("weaknesses") or ()),
                source=str(entry.get("source") or "builtin"),
            )

    # Heuristic fallback for unknown model names.
    params_b: Optional[float] = None
    m = _PARAM_RE.search(low)
    if m:
        try:
            params_b = float(m.group(1))
        except ValueError:
            params_b = None

    if params_b is not None:
        if params_b <= 2.0:
            tier = "tiny"
        elif params_b <= 4.5:
            tier = "small"
        elif params_b <= 16.0:
            tier = "medium"
        else:
            tier = "large"
    else:
        tier = "medium"

    is_coder = "coder" in low or "code" in low
    if is_coder:
        best_for = ("coding", "wiring", "general")
        strengths = ("code-focused naming heuristic",)
        weaknesses = ("unknown profile; verify tool-calling reliability",)
    elif tier == "tiny":
        best_for = ("fast",)
        strengths = ("small parameter footprint",)
        weaknesses = ("likely weak on multi-step tool calling",)
    elif tier == "large":
        best_for = ("coding", "browser", "desktop", "wiring", "general")
        strengths = ("large parameter capacity",)
        weaknesses = ("unknown profile; verify local speed",)
    else:
        best_for = ("general", "wiring")
        strengths = ("general-purpose heuristic",)
        weaknesses = ("unknown profile; fallback metadata",)

    return ModelProfile(
        pattern=clean or "unknown",
        quality_tier=tier,
        best_for=best_for,
        strengths=strengths,
        weaknesses=weaknesses,
        source="heuristic",
    )


def _parse_size_gb(text: str) -> Optional[float]:
    m = _SIZE_RE.search(text or "")
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2).upper()
    if unit == "GB":
        return round(val, 2)
    if unit == "MB":
        return round(val / 1024.0, 3)
    if unit == "KB":
        return round(val / (1024.0 * 1024.0), 6)
    return round(val / (1024.0 ** 3), 9)


def parse_ollama_list(output: str) -> List[DiscoveredModel]:
    """Parse ``ollama list`` stdout into normalized ``DiscoveredModel`` entries."""
    models: List[DiscoveredModel] = []
    for raw_line in (output or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        upper = line.upper()
        if upper.startswith("NAME ") or upper == "NAME":
            continue
        parts = re.split(r"\s{2,}", line)
        if not parts:
            continue
        name = parts[0].strip()
        if not name:
            continue
        size_gb = _parse_size_gb(parts[2]) if len(parts) >= 3 else _parse_size_gb(line)
        caps = ("coding",) if "coder" in name.lower() else ()
        models.append(DiscoveredModel(provider="ollama", name=name, size_gb=size_gb, capabilities=caps))
    return models


def discover_ollama_models(timeout: float = 2.0) -> List[DiscoveredModel]:
    """Query local Ollama models via ``ollama list`` with a short timeout."""
    ollama_bin = shutil.which("ollama")
    if not ollama_bin:
        return []
    try:
        proc = subprocess.run(
            [ollama_bin, "list"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if proc.returncode != 0:
            return []
        return parse_ollama_list(proc.stdout)
    except Exception as exc:
        logger.debug("[smart_router] ollama list failed: %s", exc)
        return []


def parse_strata_models_json(payload: Dict[str, Any]) -> List[DiscoveredModel]:
    """Parse a Strata/OpenAI ``/v1/models`` JSON payload into ``DiscoveredModel`` entries."""
    data = payload.get("data") if isinstance(payload, dict) else None
    out: List[DiscoveredModel] = []
    for entry in data or []:
        if not isinstance(entry, dict) or not entry.get("id"):
            continue
        model_id = str(entry["id"]).strip()
        if not model_id:
            continue
        caps: List[str] = ["openai-compatible", "tool-calling"]
        if "coder" in model_id.lower():
            caps.append("coding")
        size_gb: Optional[float] = None
        if isinstance(entry.get("size"), (int, float)) and entry["size"] > 0:
            size_gb = round(float(entry["size"]) / (1024.0 ** 3), 2)
        out.append(
            DiscoveredModel(
                provider="strata",
                name=model_id,
                size_gb=size_gb,
                capabilities=tuple(caps),
            )
        )
    return out


def discover_strata_models(
    base_url: Optional[str] = None,
    timeout: float = 1.5,
) -> List[DiscoveredModel]:
    """Query Strata ``/v1/models`` (with optional ``strata list`` fallback)."""
    probe = probe_strata_models(base_url=base_url, timeout=timeout)
    if probe.get("ok"):
        raw_models = probe.get("raw_models") or [{"id": m} for m in (probe.get("models") or [])]
        return parse_strata_models_json({"data": raw_models})

    strata_bin = shutil.which("strata")
    if not strata_bin:
        return []
    try:
        proc = subprocess.run(
            [strata_bin, "list"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if proc.returncode != 0:
            return []
        models: List[DiscoveredModel] = []
        for raw_line in (proc.stdout or "").splitlines():
            line = raw_line.strip()
            if not line or line.lower().startswith(("name", "model", "id ", "---")):
                continue
            token = line.split()[0].strip()
            if token and not token.startswith("["):
                models.append(
                    DiscoveredModel(
                        provider="strata",
                        name=token,
                        size_gb=_parse_size_gb(line),
                        capabilities=("openai-compatible", "tool-calling"),
                    )
                )
        return models
    except Exception as exc:
        logger.debug("[smart_router] strata list failed: %s", exc)
        return []


def discover_models(
    *,
    strata_base_url: Optional[str] = None,
    ollama_timeout: float = 2.0,
    strata_timeout: float = 1.5,
) -> List[DiscoveredModel]:
    """Discover all currently reachable local models across Strata and Ollama."""
    strata = discover_strata_models(base_url=strata_base_url, timeout=strata_timeout)
    ollama = discover_ollama_models(timeout=ollama_timeout)
    return [*strata, *ollama]


def _score_model(
    model: DiscoveredModel,
    profile: ModelProfile,
    buckets: Sequence[str],
    preferred_selector: Optional[str] = None,
) -> float:
    tier_score = _TIER_ORDER.get(profile.quality_tier, 2)
    score = float(tier_score * 10)

    primary = buckets[0] if buckets else "general"
    is_cross_domain = len(buckets) > 1

    if primary in profile.best_for:
        score += 18.0
    for extra in buckets[1:]:
        if extra in profile.best_for:
            score += 8.0

    if primary == "coding":
        if "coder" in model.name.lower() or "coding" in model.capabilities:
            score += 14.0
        # Larger models still win if they are also strong at coding.
        if tier_score == 1:
            score -= 20.0
    elif primary in ("browser", "desktop") or is_cross_domain:
        # Strongly favor larger, multi-step capable models for GUI/browser tasks.
        score += tier_score * 6.0
        if tier_score == 1:
            score -= 30.0
    else:
        if tier_score == 1:
            score -= 15.0

    # Mild tie-breaker for known profiles over heuristic guesses and larger weights.
    if profile.source != "heuristic":
        score += 2.0
    if model.size_gb is not None:
        score += min(model.size_gb, 40.0) * 0.1

    if model.provider == "strata":
        score += 0.5

    if preferred_selector:
        pref_low = preferred_selector.strip().lower()
        if pref_low in (model.selector.lower(), model.name.lower()):
            score += 50.0

    return score


def _split_manual_selector(
    model_ref: Optional[str],
    provider_ref: Optional[str],
) -> tuple[str, str]:
    raw_model = str(model_ref or "").strip()
    raw_provider = str(provider_ref or "").strip().lower()
    if "/" in raw_model and not raw_provider:
        prefix, rest = raw_model.split("/", 1)
        if prefix.lower() in ("ollama", "strata"):
            return prefix.lower(), rest.strip()
    if raw_model.lower().startswith("strata/"):
        return "strata", raw_model[len("strata/") :].strip()
    if raw_model.lower().startswith("ollama/"):
        return "ollama", raw_model[len("ollama/") :].strip()
    return raw_provider or "ollama", raw_model


def route_prompt(
    goal: str,
    *,
    mode: Optional[str] = None,
    manual_model: Optional[str] = None,
    manual_provider: Optional[str] = None,
    discovered: Optional[Sequence[DiscoveredModel]] = None,
    catalog: Optional[Sequence[Dict[str, Any]]] = None,
) -> RouteDecision:
    """Choose the best local ``(provider, model)`` for ``goal``."""
    settings = get_router_settings()
    buckets = classify_goal_buckets(goal)
    primary_bucket = buckets[0] if buckets else "general"
    effective_mode = (mode or settings.get("mode") or "auto").strip().lower()
    if effective_mode not in ("auto", "manual"):
        effective_mode = "auto"

    # Explicit override or manual mode always wins.
    eff_manual_model = manual_model if manual_model is not None else settings.get("manual_model")
    eff_manual_provider = manual_provider if manual_provider is not None else settings.get("manual_provider")

    if manual_model or (manual_provider and manual_provider.strip().lower() != "auto") or effective_mode == "manual":
        if eff_manual_model:
            prov, mod = _split_manual_selector(eff_manual_model, eff_manual_provider)
            if not mod and prov == "strata":
                mod = "auto"
            return RouteDecision(
                provider=prov,
                model=mod,
                bucket=primary_bucket,
                reason="manual override",
                compact_recommended=should_use_compact_mode(mod),
                mode="manual",
            )
        if eff_manual_provider and eff_manual_provider.strip().lower() == "strata":
            return RouteDecision(
                provider="strata",
                model="auto",
                bucket=primary_bucket,
                reason="manual provider override",
                compact_recommended=False,
                mode="manual",
            )

    candidates = list(discovered) if discovered is not None else discover_models()
    if not candidates:
        fallback_model = "qwen2.5-coder:7b"
        return RouteDecision(
            provider="ollama",
            model=fallback_model,
            bucket=primary_bucket,
            reason="no local models discovered; using default fallback",
            compact_recommended=should_use_compact_mode(fallback_model),
            mode="auto",
        )

    active_catalog = list(catalog) if catalog is not None else load_model_catalog()
    preferred_map = settings.get("preferred_by_bucket") or {}
    preferred = preferred_map.get(primary_bucket)

    best_model: Optional[DiscoveredModel] = None
    best_profile: Optional[ModelProfile] = None
    best_score = float("-inf")
    for cand in candidates:
        prof = infer_profile(cand.name, catalog=active_catalog)
        sc = _score_model(cand, prof, buckets, preferred_selector=preferred)
        if sc > best_score:
            best_score = sc
            best_model = cand
            best_profile = prof

    assert best_model is not None and best_profile is not None
    if preferred and preferred.strip().lower() in (best_model.selector.lower(), best_model.name.lower()):
        reason = f"preferred for {primary_bucket}"
    elif len(buckets) > 1:
        reason = f"best available for {'+'.join(buckets[:2])} ({best_profile.quality_tier})"
    else:
        reason = f"best available for {primary_bucket} ({best_profile.quality_tier})"

    return RouteDecision(
        provider=best_model.provider,
        model=best_model.name,
        bucket=primary_bucket,
        reason=reason,
        compact_recommended=should_use_compact_mode(best_model.name),
        mode="auto",
    )


def get_router_status(
    *,
    sample_goal: Optional[str] = None,
    discovered: Optional[Sequence[DiscoveredModel]] = None,
) -> Dict[str, Any]:
    """Return a structured snapshot of router settings, discovered models, and profiles."""
    settings = get_router_settings()
    catalog = load_model_catalog()
    models = list(discovered) if discovered is not None else discover_models()
    entries = []
    for m in models:
        prof = infer_profile(m.name, catalog=catalog)
        entries.append({
            **m.to_dict(),
            "quality_tier": prof.quality_tier,
            "best_for": list(prof.best_for),
            "strengths": list(prof.strengths),
            "weaknesses": list(prof.weaknesses),
            "profile_source": prof.source,
        })
    result: Dict[str, Any] = {
        "settings": settings,
        "catalog_count": len(catalog),
        "discovered_count": len(entries),
        "models": entries,
    }
    if sample_goal:
        result["sample_route"] = route_prompt(
            sample_goal,
            discovered=models,
            catalog=catalog,
        ).to_dict()
    return result
