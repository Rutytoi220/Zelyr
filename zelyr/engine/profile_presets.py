"""User-facing runtime profile presets (``minimal``, ``balanced``, ``power``).

Stores only the selected preset in ``<config_dir>/profile.json`` (0o600) so user
overrides in ``MODELS.md``, ``HEARTBEAT.md``, ``SOUL.md``, and ``config.json``
are always preserved when switching profiles.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from zelyr.compat import config_dir


@dataclass(frozen=True)
class ProfilePreset:
    name: str
    description: str
    runtime_profile: str
    max_tools: int
    heartbeat_enabled: bool
    router_mode: str
    router_threshold: float

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


PROFILE_PRESETS: Dict[str, ProfilePreset] = {
    "minimal": ProfilePreset(
        name="minimal",
        description="Lowest RAM/VRAM footprint for 1B-2B models (budget-8k, strict 2-tool diet).",
        runtime_profile="budget-8k",
        max_tools=2,
        heartbeat_enabled=False,
        router_mode="auto",
        router_threshold=0.55,
    ),
    "balanced": ProfilePreset(
        name="balanced",
        description="Auto hardware detection, classifier routing, and safe read-only heartbeat.",
        runtime_profile="auto",
        max_tools=3,
        heartbeat_enabled=True,
        router_mode="classifier",
        router_threshold=0.45,
    ),
    "power": ProfilePreset(
        name="power",
        description="Full 32K context and broader tool subset for 9B-35B local or remote models.",
        runtime_profile="standard-32k",
        max_tools=6,
        heartbeat_enabled=True,
        router_mode="classifier",
        router_threshold=0.35,
    ),
}

DEFAULT_PROFILE_NAME = "balanced"


def _resolve_profile_path(cfg_dir: Optional[Path] = None) -> Path:
    if cfg_dir is not None:
        base = Path(cfg_dir).expanduser()
    else:
        override = os.environ.get("ZELYR_CONFIG_DIR", "").strip()
        base = Path(os.path.expanduser(override)) if override else config_dir()
    base.mkdir(parents=True, exist_ok=True)
    return base / "profile.json"


def list_profile_presets() -> List[ProfilePreset]:
    return [PROFILE_PRESETS[k] for k in ("minimal", "balanced", "power")]


def get_active_profile(cfg_dir: Optional[Path] = None) -> ProfilePreset:
    """Return the persisted active profile preset, falling back to ``balanced``."""
    path = _resolve_profile_path(cfg_dir)
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            name = str(data.get("active_profile") or "").strip().lower()
            if name in PROFILE_PRESETS:
                return PROFILE_PRESETS[name]
        except Exception:
            pass
    return PROFILE_PRESETS[DEFAULT_PROFILE_NAME]


def set_active_profile(name: str, cfg_dir: Optional[Path] = None) -> ProfilePreset:
    """Validate and atomically persist the active profile preset (0o600)."""
    key = str(name or "").strip().lower()
    if key not in PROFILE_PRESETS:
        valid = ", ".join(PROFILE_PRESETS.keys())
        raise ValueError(f"Unknown profile {name!r}; expected one of: {valid}")
    preset = PROFILE_PRESETS[key]
    path = _resolve_profile_path(cfg_dir)
    payload = {"active_profile": preset.name, "settings": preset.to_dict()}
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".profile.")
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return preset
