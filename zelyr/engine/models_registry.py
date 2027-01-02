"""Human-editable ``MODELS.md`` auto-registry and extensible model discovery adapters.

Discovers installed models from Ollama and Strata / OpenAI-compatible ``/v1/models``
endpoints, merges newly discovered entries into ``MODELS.md`` while preserving any
manual user edits (``enabled``, ``tier``, ``domains``, ``max_complexity``, ``notes``),
and returns a structured new-model detection summary.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Protocol, Sequence, Tuple
from urllib.parse import urlparse

import httpx

from zelyr.engine.edge_profile import parse_parameter_billions
from zelyr.engine.smart_router import (
    DiscoveredModel,
    discover_ollama_models,
    discover_strata_models,
    infer_profile,
    parse_strata_models_json,
)

logger = logging.getLogger(__name__)

VALID_DOMAINS: tuple[str, ...] = (
    "casual",
    "file_lookup",
    "sysadmin",
    "coding",
    "reasoning",
    "vision",
)

TIER_MAX_COMPLEXITY: Dict[str, float] = {
    "tiny": 0.35,
    "small": 0.55,
    "medium": 0.80,
    "large": 1.00,
}

DEFAULT_REMOTE_CATALOG_URL = "https://zelyr.org/models.json"
REMOTE_FETCH_TIMEOUT_S = 5.0
PROVENANCE_PRIORITY: Dict[str, int] = {
    "auto-discovered": 0,
    "web_inferred": 1,
    "local_probed": 2,
    "remote_curated": 3,
    "user_override": 4,
}
_SAFE_TEXT_RE = re.compile(r"[\x00-\x1f\x7f|`$;<>]")
_PRIVATE_MODEL_RE = re.compile(
    r"^(?:localhost:|127\.0\.0\.1:|0\.0\.0\.0:|\[::1\]:|\d+\.\d+\.\d+\.\d+:|"
    r"zelyr-|custom/|private/|internal/|local/|test/|zz\d+)",
    re.IGNORECASE,
)


def _sanitize_text(raw: Any, max_len: int = 120) -> str:
    """Bound length and strip control/markdown-pipe/shell-metacharacters."""
    s = _SAFE_TEXT_RE.sub(" ", str(raw or "")).strip()
    s = re.sub(r"\s+", " ", s)
    return s[:max_len]


def _classify_provenance(notes: str) -> str:
    """Infer entry provenance from ``MODELS.md`` notes cell."""
    low = (notes or "").strip().lower()
    if not low or low == "auto-discovered":
        return "auto-discovered"
    if low.startswith("web_inferred"):
        return "web_inferred"
    if low.startswith("local_probed"):
        return "local_probed"
    if low.startswith("remote_curated"):
        return "remote_curated"
    if low.startswith("user_override"):
        return "user_override"
    # Any custom human note is treated as a protected user override.
    return "user_override"


def _is_private_or_custom_model(name: str) -> bool:
    """Return True if a model name looks private, local-only, or custom."""
    return bool(_PRIVATE_MODEL_RE.search(str(name or "").strip()))


def _is_allowed_catalog_url(url: str) -> bool:
    """Allow HTTPS URLs (and HTTP strictly for loopback test endpoints)."""
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    if parsed.scheme == "https" and bool(parsed.netloc):
        return True
    if parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost", "::1"):
        return True
    return False


def _default_catalog_cache_path() -> Path:
    return Path.home() / ".cache" / "zelyr" / "models_catalog_cache.json"


def _validate_catalog_entry(raw: Any) -> Optional[RegistryModel]:
    """Strictly validate a single remote catalog JSON object into a ``RegistryModel``."""
    if not isinstance(raw, dict):
        return None
    name = _sanitize_text(raw.get("name"), max_len=96)
    if not name:
        return None
    provider = _sanitize_text(raw.get("provider") or "ollama", max_len=24).lower()
    if not re.fullmatch(r"[a-z0-9_\-]+", provider):
        provider = "ollama"
    selector = _sanitize_text(raw.get("selector") or f"{provider}/{name}", max_len=128)
    tier = _sanitize_text(raw.get("tier") or "medium", max_len=16).lower()
    if tier not in TIER_MAX_COMPLEXITY:
        return None

    raw_domains = raw.get("domains")
    if isinstance(raw_domains, str):
        raw_domains = [d.strip() for d in raw_domains.split(",")]
    if not isinstance(raw_domains, (list, tuple)):
        return None
    domains = tuple(
        d for d in (str(x).strip().lower() for x in raw_domains) if d in VALID_DOMAINS
    )
    if not domains:
        domains = ("casual",)

    vision = bool(raw.get("vision", False))
    tools = bool(raw.get("tools", True))
    try:
        max_c = float(raw.get("max_complexity", TIER_MAX_COMPLEXITY[tier]))
    except (TypeError, ValueError):
        return None
    max_c = max(0.0, min(1.0, max_c))
    size_raw = raw.get("size_gb")
    try:
        size_gb = float(size_raw) if size_raw is not None else None
    except (TypeError, ValueError):
        size_gb = None

    note_suffix = _sanitize_text(raw.get("notes") or "", max_len=80)
    notes = f"remote_curated: {note_suffix}" if note_suffix else "remote_curated"
    return RegistryModel(
        selector=selector,
        provider=provider,
        name=name,
        size_gb=size_gb,
        tier=tier,
        domains=domains,
        vision=vision,
        tools=tools,
        max_complexity=max_c,
        installed=False,
        enabled=True,
        notes=notes,
    )


def fetch_remote_catalog(
    *,
    catalog_url: Optional[str] = None,
    cache_path: Optional[Path] = None,
    timeout: float = REMOTE_FETCH_TIMEOUT_S,
    http_client: Optional[httpx.Client] = None,
) -> Tuple[Dict[str, RegistryModel], str]:
    """Fetch curated remote catalog (JSON or raw ``MODELS.md``) with ETag caching & offline fallback.

    Returns ``(entries_by_selector, status)`` where status is one of:
    ``"updated"``, ``"not_modified"``, ``"cache_fallback"``, ``"offline_fallback"``, ``"invalid_url"``.
    """
    url = (catalog_url or os.environ.get("ZELYR_MODELS_CATALOG_URL") or DEFAULT_REMOTE_CATALOG_URL).strip()
    if not _is_allowed_catalog_url(url):
        return {}, "invalid_url"

    cpath = cache_path or _default_catalog_cache_path()
    cached_etag: Optional[str] = None
    cached_models: Dict[str, RegistryModel] = {}
    if cpath.is_file():
        try:
            cache_obj = json.loads(cpath.read_text(encoding="utf-8"))
            if isinstance(cache_obj, dict) and cache_obj.get("url") == url:
                cached_etag = str(cache_obj.get("etag") or "").strip() or None
                for item in cache_obj.get("models") or ():
                    vm = _validate_catalog_entry(item)
                    if vm is not None:
                        cached_models[vm.selector] = vm
        except Exception:
            cached_etag = None
            cached_models = {}

    headers: Dict[str, str] = {"Accept": "application/json, text/plain"}
    if cached_etag:
        headers["If-None-Match"] = cached_etag

    try:
        if http_client is not None:
            resp = http_client.get(url, headers=headers, timeout=timeout)
        else:
            with httpx.Client(timeout=timeout, follow_redirects=True) as client:
                resp = client.get(url, headers=headers)

        if resp.status_code == 304 and cached_models:
            return cached_models, "not_modified"
        resp.raise_for_status()

        parsed_entries: List[RegistryModel] = []
        raw_cache_items: List[Dict[str, Any]] = []
        if url.lower().endswith(".md"):
            # Parse raw MODELS.md table strictly via the same sanitizer/validator.
            for line in resp.text.splitlines():
                s = line.strip()
                if not s.startswith("|") or s.startswith("|---") or s.startswith("| selector "):
                    continue
                cells = [c.strip() for c in s.strip("|").split("|")]
                if len(cells) < 12:
                    continue
                vm = _validate_catalog_entry(
                    {
                        "selector": cells[0],
                        "provider": cells[1],
                        "name": cells[2],
                        "size_gb": None if cells[3] in ("", "-") else cells[3],
                        "tier": cells[4],
                        "domains": cells[5],
                        "vision": _parse_bool(cells[6], False),
                        "tools": _parse_bool(cells[7], True),
                        "max_complexity": cells[8],
                        "notes": cells[11],
                    }
                )
                if vm is not None:
                    parsed_entries.append(vm)
                    raw_cache_items.append(vm.to_dict())
        else:
            payload = resp.json()
            raw_list = payload.get("models") if isinstance(payload, dict) else payload
            if isinstance(raw_list, list):
                for item in raw_list:
                    vm = _validate_catalog_entry(item)
                    if vm is not None:
                        parsed_entries.append(vm)
                        raw_cache_items.append(vm.to_dict())

        by_sel = {m.selector: m for m in parsed_entries}
        if by_sel:
            try:
                cpath.parent.mkdir(parents=True, exist_ok=True)
                new_etag = (resp.headers.get("ETag") or "").strip() or None
                cache_payload = {
                    "url": url,
                    "etag": new_etag,
                    "fetched_at": datetime.now(timezone.utc).isoformat(),
                    "models": raw_cache_items,
                }
                cpath.write_text(json.dumps(cache_payload, indent=2) + "\n", encoding="utf-8")
                os.chmod(cpath, 0o600)
            except Exception as exc:
                logger.debug("[models_registry] Failed writing catalog cache: %s", exc)
            return by_sel, "updated"
        if cached_models:
            return cached_models, "cache_fallback"
        return {}, "offline_fallback"
    except Exception as exc:
        logger.debug("[models_registry] Remote catalog fetch failed (%s): %s", url, exc)
        if cached_models:
            return cached_models, "cache_fallback"
        return {}, "offline_fallback"


def probe_ollama_model_local(
    model_name: str,
    *,
    base_url: str = "http://127.0.0.1:11434",
    timeout: float = 2.0,
    http_client: Optional[httpx.Client] = None,
) -> Optional[RegistryModel]:
    """Probe an unknown local Ollama model via ``/api/show`` (strictly local, zero web egress)."""
    url = f"{base_url.rstrip('/')}/api/show"
    try:
        if http_client is not None:
            resp = http_client.post(url, json={"model": model_name}, timeout=timeout)
        else:
            with httpx.Client(timeout=timeout) as client:
                resp = client.post(url, json={"model": model_name})
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict):
            return None
    except Exception as exc:
        logger.debug("[models_registry] Local /api/show probe failed for %s: %s", model_name, exc)
        return None

    details = data.get("details") if isinstance(data.get("details"), dict) else {}
    model_info = data.get("model_info") if isinstance(data.get("model_info"), dict) else {}
    arch = _sanitize_text(model_info.get("general.architecture") or details.get("family") or "unknown", max_len=24)
    quant = _sanitize_text(details.get("quantization_level") or "", max_len=16)
    ctx_len = model_info.get(f"{arch}.context_length") or model_info.get("context_length")
    try:
        ctx_int = int(ctx_len) if ctx_len is not None else None
    except (TypeError, ValueError):
        ctx_int = None

    param_b = parse_parameter_billions(model_name, data)
    caps_raw = data.get("capabilities")
    caps = {str(c).strip().lower() for c in caps_raw if str(c).strip()} if isinstance(caps_raw, (list, tuple, set)) else set()
    vision = "vision" in caps
    tools = "tools" in caps
    thinking = "thinking" in caps

    # Conservative tier derived strictly from verified local parameter count.
    if param_b is not None:
        if param_b <= 2.2:
            tier = "tiny"
        elif param_b <= 4.5:
            tier = "small"
        elif param_b <= 16.0:
            tier = "medium"
        else:
            tier = "large"
    else:
        tier = "small"

    domains: List[str] = ["casual", "file_lookup"]
    if tier in ("medium", "large"):
        domains.append("sysadmin")
    if tools or tier in ("small", "medium", "large"):
        domains.append("coding")
    if thinking or tier in ("medium", "large"):
        domains.append("reasoning")
    if vision:
        domains.append("vision")
    ordered_domains = tuple(d for d in VALID_DOMAINS if d in domains)

    meta_parts = [f"arch={arch}"]
    if param_b is not None:
        meta_parts.append(f"params={param_b:g}B")
    if quant:
        meta_parts.append(f"quant={quant}")
    if ctx_int:
        meta_parts.append(f"ctx={ctx_int}")
    if caps:
        meta_parts.append(f"caps={','.join(sorted(caps))}")

    return RegistryModel(
        selector=f"ollama/{model_name}",
        provider="ollama",
        name=model_name,
        size_gb=None,
        tier=tier,
        domains=ordered_domains,
        vision=vision,
        tools=tools,
        max_complexity=TIER_MAX_COMPLEXITY[tier],
        installed=True,
        enabled=True,
        notes=_sanitize_text(f"local_probed: {' '.join(meta_parts)}", max_len=120),
    )

_TABLE_HEADER = (
    "| selector | provider | name | size_gb | tier | domains | vision | tools | "
    "max_complexity | installed | enabled | notes |"
)
_TABLE_SEP = "|---|---|---|---:|---|---|---|---:|---:|---|---|---|"

_VISION_NAME_RE = re.compile(
    r"(?:vision|llava|vl\b|minicpm|gemma4|qwen3\.5|bakllava|moondream|internvl|pixtral|qwen2-vl)",
    re.IGNORECASE,
)
_REASONING_NAME_RE = re.compile(
    r"(?:r1\b|reason|think|qwen3|gemma4|qwen4|bonsai|opus|o1|o3|35b|27b|12b|14b|15b)",
    re.IGNORECASE,
)
_CODING_NAME_RE = re.compile(
    r"(?:coder|code|codellama|deepseek-coder|starcoder|qwen2\.5|qwen3|qwen4|35b)",
    re.IGNORECASE,
)


class ModelDiscoveryAdapter(Protocol):
    """Extensible backend adapter returning currently reachable ``DiscoveredModel`` entries."""

    name: str

    def discover(self, timeout: float = 2.0) -> List[DiscoveredModel]:
        """Return all models reachable from this backend."""


class OllamaDiscoveryAdapter:
    """Discovers locally installed Ollama models via ``ollama list``."""

    name = "ollama"

    def discover(self, timeout: float = 2.0) -> List[DiscoveredModel]:
        return discover_ollama_models(timeout=timeout)


class OpenAICompatibleDiscoveryAdapter:
    """Discovers models from Strata or any OpenAI-compatible ``/v1/models`` endpoint."""

    def __init__(
        self,
        *,
        provider: str = "strata",
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
    ) -> None:
        self.name = provider.strip().lower() or "openai"
        self.base_url = base_url.strip().rstrip("/") if base_url else None
        self.api_key = api_key

    def discover(self, timeout: float = 1.5) -> List[DiscoveredModel]:
        if self.name == "strata":
            return discover_strata_models(base_url=self.base_url, timeout=timeout)
        if not self.base_url:
            return []
        url = self.base_url if self.base_url.endswith("/models") else f"{self.base_url}/models"
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        try:
            with httpx.Client(timeout=timeout) as client:
                resp = client.get(url, headers=headers)
            resp.raise_for_status()
            parsed = parse_strata_models_json(resp.json())
            return [
                DiscoveredModel(
                    provider=self.name,
                    name=m.name,
                    size_gb=m.size_gb,
                    capabilities=m.capabilities,
                )
                for m in parsed
            ]
        except Exception as exc:
            logger.debug("[models_registry] Discovery failed for %s (%s): %s", self.name, url, exc)
            return []


@dataclass(frozen=True)
class RegistryModel:
    """Single model entry stored in ``MODELS.md``."""

    selector: str
    provider: str
    name: str
    size_gb: Optional[float]
    tier: str
    domains: tuple[str, ...]
    vision: bool
    tools: bool
    max_complexity: float
    installed: bool = True
    enabled: bool = True
    notes: str = ""

    @property
    def provenance(self) -> str:
        return _classify_provenance(self.notes)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "selector": self.selector,
            "provider": self.provider,
            "name": self.name,
            "size_gb": self.size_gb,
            "tier": self.tier,
            "domains": list(self.domains),
            "vision": self.vision,
            "tools": self.tools,
            "max_complexity": self.max_complexity,
            "installed": self.installed,
            "enabled": self.enabled,
            "notes": self.notes,
            "provenance": self.provenance,
        }


@dataclass(frozen=True)
class RegistrySyncSummary:
    """Summary of changes detected when syncing ``MODELS.md``."""

    path: Path
    added: tuple[str, ...]
    removed: tuple[str, ...]
    unchanged: tuple[str, ...]
    total: int
    remote_status: str = "skipped"
    probed_local: tuple[str, ...] = ()
    web_enriched: tuple[str, ...] = ()

    def format_summary(self) -> str:
        parts = [f"{self.total} tracked"]
        if self.remote_status != "skipped":
            parts.append(f"remote={self.remote_status}")
        if self.added:
            parts.append(f"+{len(self.added)} new ({', '.join(self.added[:5])})")
        if self.probed_local:
            parts.append(f"probed={len(self.probed_local)}")
        if self.web_enriched:
            parts.append(f"web_inferred={len(self.web_enriched)}")
        if self.removed:
            parts.append(f"-{len(self.removed)} missing ({', '.join(self.removed[:5])})")
        if not self.added and not self.removed:
            parts.append("no changes")
        return f"MODELS.md: {' | '.join(parts)}"


def _infer_domains_and_caps(model: DiscoveredModel) -> tuple[str, tuple[str, ...], bool, bool, float]:
    prof = infer_profile(model.name)
    param_b = parse_parameter_billions(model.name)
    tier = prof.quality_tier
    if tier == "medium" and param_b is not None:
        if param_b <= 2.2:
            tier = "tiny"
        elif param_b <= 4.5:
            tier = "small"
        elif param_b <= 16.0:
            tier = "medium"
        else:
            tier = "large"
    elif tier == "medium" and param_b is None and model.size_gb is not None and model.size_gb >= 18.0:
        tier = "large"

    caps_low = {c.lower() for c in model.capabilities}
    vision = "vision" in caps_low or bool(_VISION_NAME_RE.search(model.name))
    tools = "tool-calling" in caps_low or (param_b is None or param_b >= 0.6)

    domains: List[str] = ["casual"]
    if tier in ("tiny", "small"):
        domains.append("file_lookup")
    else:
        domains.extend(["file_lookup", "sysadmin"])

    if "coding" in caps_low or "coding" in prof.best_for or _CODING_NAME_RE.search(model.name):
        if "coding" not in domains:
            domains.append("coding")
    if tier in ("medium", "large") or _REASONING_NAME_RE.search(model.name):
        if "reasoning" not in domains:
            domains.append("reasoning")
    if tier in ("medium", "large") and "sysadmin" not in domains:
        domains.append("sysadmin")
    if vision:
        domains.append("vision")

    ordered_domains = tuple(d for d in VALID_DOMAINS if d in domains)
    max_comp = TIER_MAX_COMPLEXITY.get(tier, 0.80)
    return tier, ordered_domains, vision, tools, max_comp


def _from_discovered(model: DiscoveredModel) -> RegistryModel:
    tier, domains, vision, tools, max_comp = _infer_domains_and_caps(model)
    return RegistryModel(
        selector=model.selector,
        provider=model.provider,
        name=model.name,
        size_gb=model.size_gb,
        tier=tier,
        domains=domains,
        vision=vision,
        tools=tools,
        max_complexity=max_comp,
        installed=True,
        enabled=True,
        notes="auto-discovered",
    )


def _parse_bool(raw: str, default: bool = False) -> bool:
    val = (raw or "").strip().lower()
    if val in ("yes", "true", "1", "y", "on"):
        return True
    if val in ("no", "false", "0", "n", "off"):
        return False
    return default


def parse_models_md(path: Path) -> List[RegistryModel]:
    """Parse an existing ``MODELS.md`` table into ``RegistryModel`` entries."""
    if not path.is_file():
        return []
    entries: List[RegistryModel] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line.startswith("|") or line.startswith("|---") or line.startswith("| selector "):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) < 12:
            continue
        selector, provider, name, size_s, tier, domains_s, vis_s, tools_s, max_c_s, inst_s, en_s, notes = cells[:12]
        if not selector or not name:
            continue
        try:
            size_gb = float(size_s) if size_s and size_s != "-" else None
        except ValueError:
            size_gb = None
        try:
            max_complexity = max(0.0, min(1.0, float(max_c_s)))
        except ValueError:
            max_complexity = TIER_MAX_COMPLEXITY.get(tier.lower(), 0.80)
        domains = tuple(
            d.strip().lower()
            for d in domains_s.split(",")
            if d.strip() and d.strip().lower() in VALID_DOMAINS
        ) or ("casual",)
        entries.append(
            RegistryModel(
                selector=selector,
                provider=provider.lower() or "ollama",
                name=name,
                size_gb=size_gb,
                tier=tier.lower() if tier.lower() in TIER_MAX_COMPLEXITY else "medium",
                domains=domains,
                vision=_parse_bool(vis_s, default=False),
                tools=_parse_bool(tools_s, default=True),
                max_complexity=max_complexity,
                installed=_parse_bool(inst_s, default=True),
                enabled=_parse_bool(en_s, default=True),
                notes=notes,
            )
        )
    return entries


def render_models_md(models: Sequence[RegistryModel], *, updated_at: Optional[str] = None) -> str:
    """Render ``RegistryModel`` entries into a clean, human-editable ``MODELS.md``."""
    ts = updated_at or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        "# Zelyr Model Registry (`MODELS.md`)",
        "",
        "> Auto-managed by `zelyr.engine.models_registry`. Manual edits to `tier`, `domains`,",
        "> `vision`, `tools`, `max_complexity`, `enabled`, and `notes` are preserved on re-sync.",
        f"> Last synced: `{ts}`",
        "",
        _TABLE_HEADER,
        _TABLE_SEP,
    ]
    for m in sorted(models, key=lambda x: (not x.installed, x.provider, x.name.lower())):
        size_s = f"{m.size_gb:.2f}" if m.size_gb is not None else "-"
        domains_s = ",".join(m.domains)
        notes = m.notes.replace("|", "/")
        lines.append(
            f"| {m.selector} | {m.provider} | {m.name} | {size_s} | {m.tier} | {domains_s} | "
            f"{'yes' if m.vision else 'no'} | {'yes' if m.tools else 'no'} | {m.max_complexity:.2f} | "
            f"{'yes' if m.installed else 'no'} | {'yes' if m.enabled else 'no'} | {notes} |"
        )
    lines.append("")
    return "\n".join(lines)


def default_discovery_adapters(
    *,
    extra_endpoints: Optional[Sequence[Dict[str, str]]] = None,
) -> List[ModelDiscoveryAdapter]:
    """Return default Ollama + Strata adapters plus any configured OpenAI-compatible endpoints."""
    adapters: List[ModelDiscoveryAdapter] = [
        OllamaDiscoveryAdapter(),
        OpenAICompatibleDiscoveryAdapter(provider="strata"),
    ]
    for ep in extra_endpoints or ():
        if isinstance(ep, dict) and ep.get("base_url"):
            adapters.append(
                OpenAICompatibleDiscoveryAdapter(
                    provider=str(ep.get("provider") or "openai"),
                    base_url=str(ep["base_url"]),
                    api_key=ep.get("api_key"),
                )
            )
    return adapters


def default_models_md_path() -> Path:
    """Return the default ``MODELS.md`` path inside the repository root."""
    return Path(__file__).resolve().parents[2] / "MODELS.md"


def sync_models_registry(
    path: Optional[Path] = None,
    *,
    adapters: Optional[Sequence[ModelDiscoveryAdapter]] = None,
    discovered: Optional[Sequence[DiscoveredModel]] = None,
    timeout: float = 2.0,
    remote: bool = False,
    catalog_url: Optional[str] = None,
    cache_path: Optional[Path] = None,
    probe_unknown: bool = True,
    enrich_web: bool = False,
    http_client: Optional[httpx.Client] = None,
    web_enrich_fn: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None,
) -> RegistrySyncSummary:
    """Discover models, optionally sync curated remote catalog, probe unknown local models, and merge into ``MODELS.md``.

    Priority hierarchy (highest -> lowest):
    ``user_override`` > ``remote_curated`` > ``local_probed`` > ``web_inferred`` > ``auto-discovered``.
    """
    target = path or default_models_md_path()
    existing = {m.selector: m for m in parse_models_md(target)}

    remote_catalog: Dict[str, RegistryModel] = {}
    remote_status = "skipped"
    if remote:
        remote_catalog, remote_status = fetch_remote_catalog(
            catalog_url=catalog_url,
            cache_path=cache_path,
            timeout=REMOTE_FETCH_TIMEOUT_S,
            http_client=http_client,
        )

    if discovered is not None:
        live_list = list(discovered)
    else:
        live_list = []
        for adapter in (adapters if adapters is not None else default_discovery_adapters()):
            try:
                live_list.extend(adapter.discover(timeout=timeout))
            except Exception as exc:
                logger.debug("[models_registry] Adapter %s failed: %s", getattr(adapter, "name", "?"), exc)

    live_by_sel: Dict[str, DiscoveredModel] = {m.selector: m for m in live_list}

    merged: List[RegistryModel] = []
    added: List[str] = []
    removed: List[str] = []
    unchanged: List[str] = []
    probed_local: List[str] = []
    web_enriched: List[str] = []

    for sel, dm in sorted(live_by_sel.items()):
        prev = existing.get(sel)
        prev_prio = PROVENANCE_PRIORITY.get(prev.provenance, 0) if prev is not None else -1

        # Protected user override always wins.
        if prev is not None and prev.provenance == "user_override":
            merged.append(replace(prev, size_gb=dm.size_gb if dm.size_gb is not None else prev.size_gb, installed=True))
            unchanged.append(sel)
            continue

        curated = remote_catalog.get(sel)
        chosen: Optional[RegistryModel] = None
        if curated is not None and PROVENANCE_PRIORITY["remote_curated"] >= prev_prio:
            chosen = replace(
                curated,
                size_gb=dm.size_gb if dm.size_gb is not None else curated.size_gb,
                installed=True,
                enabled=prev.enabled if prev is not None else True,
            )
        elif prev is not None and prev_prio >= PROVENANCE_PRIORITY["local_probed"]:
            chosen = replace(prev, size_gb=dm.size_gb if dm.size_gb is not None else prev.size_gb, installed=True)
        else:
            # Offline-first local /api/show probe for unknown Ollama models.
            if probe_unknown and dm.provider == "ollama":
                probed = probe_ollama_model_local(dm.name, timeout=timeout, http_client=http_client)
                if probed is not None:
                    chosen = replace(
                        probed,
                        size_gb=dm.size_gb,
                        installed=True,
                        enabled=prev.enabled if prev is not None else True,
                    )
                    probed_local.append(sel)

            if chosen is None:
                chosen = (
                    replace(prev, size_gb=dm.size_gb if dm.size_gb is not None else prev.size_gb, installed=True)
                    if prev is not None
                    else _from_discovered(dm)
                )

        # Strictly opt-in web enrichment; skips private/custom names & never overrides user/remote.
        if (
            enrich_web
            and web_enrich_fn is not None
            and not _is_private_or_custom_model(dm.name)
            and chosen.provenance not in ("user_override", "remote_curated")
        ):
            try:
                web_info = web_enrich_fn(dm.name)
                if isinstance(web_info, dict) and web_info.get("notes"):
                    note = _sanitize_text(web_info["notes"], max_len=90)
                    # Preserve local_probed specs when adding web_inferred hint unless lower priority.
                    if chosen.provenance == "local_probed":
                        # Do not overwrite local_probed capabilities with web_inferred.
                        pass
                    else:
                        chosen = replace(chosen, notes=f"web_inferred: {note}")
                        web_enriched.append(sel)
            except Exception as exc:
                logger.debug("[models_registry] Web enrich failed for %s: %s", dm.name, exc)

        merged.append(chosen)
        if prev is not None:
            unchanged.append(sel)
        else:
            added.append(sel)

    for sel, prev in sorted(existing.items()):
        if sel not in live_by_sel:
            merged.append(replace(prev, installed=False))
            removed.append(sel)

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_models_md(merged), encoding="utf-8")

    return RegistrySyncSummary(
        path=target,
        added=tuple(added),
        removed=tuple(removed),
        unchanged=tuple(unchanged),
        total=len(merged),
        remote_status=remote_status,
        probed_local=tuple(probed_local),
        web_enriched=tuple(web_enriched),
    )
