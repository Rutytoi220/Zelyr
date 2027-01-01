"""Human-editable ``MODELS.md`` auto-registry and extensible model discovery adapters.

Discovers installed models from Ollama and Strata / OpenAI-compatible ``/v1/models``
endpoints, merges newly discovered entries into ``MODELS.md`` while preserving any
manual user edits (``enabled``, ``tier``, ``domains``, ``max_complexity``, ``notes``),
and returns a structured new-model detection summary.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol, Sequence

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
        }


@dataclass(frozen=True)
class RegistrySyncSummary:
    """Summary of changes detected when syncing ``MODELS.md``."""

    path: Path
    added: tuple[str, ...]
    removed: tuple[str, ...]
    unchanged: tuple[str, ...]
    total: int

    def format_summary(self) -> str:
        parts = [f"{self.total} tracked"]
        if self.added:
            parts.append(f"+{len(self.added)} new ({', '.join(self.added[:5])})")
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
) -> RegistrySyncSummary:
    """Discover models, merge with existing ``MODELS.md`` preserving manual edits, and write back."""
    target = path or default_models_md_path()
    existing = {m.selector: m for m in parse_models_md(target)}

    if discovered is not None:
        live_list = list(discovered)
    else:
        live_list = []
        for adapter in (adapters if adapters is not None else default_discovery_adapters()):
            try:
                live_list.extend(adapter.discover(timeout=timeout))
            except Exception as exc:
                logger.debug("[models_registry] Adapter %s failed: %s", getattr(adapter, "name", "?"), exc)

    live_by_sel: Dict[str, DiscoveredModel] = {}
    for m in live_list:
        live_by_sel[m.selector] = m

    merged: List[RegistryModel] = []
    added: List[str] = []
    removed: List[str] = []
    unchanged: List[str] = []

    for sel, dm in sorted(live_by_sel.items()):
        if sel in existing:
            prev = existing[sel]
            merged.append(replace(prev, size_gb=dm.size_gb if dm.size_gb is not None else prev.size_gb, installed=True))
            unchanged.append(sel)
        else:
            merged.append(_from_discovered(dm))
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
    )
