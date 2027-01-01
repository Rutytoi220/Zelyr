"""Zelyr Configuration module."""
from dataclasses import dataclass, field
import logging
import os
import re
from enum import Enum
from pathlib import Path
from typing import Any, Optional, Union

from zelyr.compat import config_dir, config_file, data_dir, get_env

logger = logging.getLogger(__name__)

DEFAULT_NUM_CTX = 32768
MIN_NUM_CTX = 1024
MAX_NUM_CTX = 2_097_152

COPY_MODE_RESPONSE = 'response'
COPY_MODE_ALL = 'all'


def normalize_copy_mode(value: Any) -> str:
    """Normalize a copy mode to the persisted ``response`` or ``all`` value."""
    text = str(value or '').strip().lower()
    if text in {
        'all',
        'everything',
        'full',
        'tools',
        'everything (incl. tools)',
        'everything (including tools)',
    }:
        return COPY_MODE_ALL
    return COPY_MODE_RESPONSE


def _upgrade_legacy_num_ctx_payload(data: dict) -> None:
    """Upgrade the legacy in-memory 8K config ceiling unless env pins 8192.

    Older releases wrote ``num_ctx``/``ollama_num_ctx`` as 8192 to persist the
    historic hardcoded default. Treat that value as a legacy ceiling and lift it
    to 32K, while still honoring an explicit ``ZELYR_NUM_CTX=8192`` selection.
    """
    env_val = get_env("NUM_CTX")
    if env_val is not None and str(env_val).strip() == "8192":
        return
    for key in ("ollama_num_ctx", "num_ctx", "max_context_tokens"):
        if key not in data or isinstance(data[key], bool):
            continue
        try:
            if int(data[key]) == 8192:
                data[key] = DEFAULT_NUM_CTX
        except (TypeError, ValueError):
            continue


def parse_num_ctx_value(value: Any) -> Optional[int]:
    """Parse a context size from ints or shorthand strings such as ``32k``.

    Returns ``None`` for booleans, non-numeric values, zero/negatives, and
    out-of-range sizes so slash-command callers can show usage instead of
    silently mutating configuration.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        parsed = int(value)
    else:
        raw = str(value).strip().lower().replace(",", "").replace("_", "")
        if not raw:
            return None
        multiplier = 1
        for suffix, factor in (("k", 1024), ("m", 1024 * 1024)):
            if raw.endswith(suffix):
                raw = raw[: -len(suffix)].strip()
                multiplier = factor
                break
        try:
            parsed = int(float(raw) * multiplier)
        except (TypeError, ValueError):
            return None
    if parsed < MIN_NUM_CTX or parsed > MAX_NUM_CTX:
        return None
    return parsed


def format_num_ctx(tokens: Any) -> str:
    """Format a context size as ``32,768 tokens (32k)``."""
    try:
        value = int(tokens)
    except (TypeError, ValueError):
        return "unknown"
    if value % 1024 == 0:
        short = f"{value // 1024}k"
    else:
        short = f"{value / 1024:.1f}".rstrip("0").rstrip(".") + "k"
    return f"{value:,} tokens ({short})"


def format_num_ctx_short(tokens: Any) -> str:
    """Format a context size compactly as ``32k`` for TUI status chrome."""
    try:
        value = int(tokens)
    except (TypeError, ValueError):
        return "?"
    if value % 1024 == 0:
        return f"{value // 1024}k"
    return f"{value / 1024:.1f}".rstrip("0").rstrip(".") + "k"


def get_config_dir() -> Path:
    """Return the config directory, preferring Zelyr and reading legacy AXIOM."""
    return config_dir()

CONFIG_DIR = get_config_dir()

def get_data_dir() -> Path:
    """Return the XDG data directory, preferring Zelyr and reading legacy AXIOM."""
    return data_dir()

DATA_DIR = get_data_dir()

def initialize_directories(config_dir: Optional[Path] = None) -> None:
    """Ensure all required first-run Zelyr directories exist cleanly with parents=True, exist_ok=True."""
    base = config_dir or get_config_dir()
    tools_dir = base / "tools.d"
    plugins_dir = base / "plugins"
    sessions_dir = base / "sessions"
    logs_dir = base / "logs"
    models_dir = base / "models"

    for d in (base, tools_dir, plugins_dir, sessions_dir, logs_dir, models_dir):
        try:
            d.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            logger.warning(f"Could not create directory {d}: {e}")

# Automatically initialize directories on module load
initialize_directories()

def validate_and_clamp_num_ctx(val: Any) -> int:
    """Validate the context length while honoring any explicit user size.

    Valid range: 1024 to 2,097,152 tokens. Invalid values log a warning and
    fall back to the 32K system default; valid explicit values such as 8192,
    16384, 65536, or 131072 are preserved exactly.
    """
    if val is None:
        return DEFAULT_NUM_CTX
    try:
        if isinstance(val, bool):
            logger.warning(f"Invalid context length boolean: {val}. Falling back to {DEFAULT_NUM_CTX}.")
            return DEFAULT_NUM_CTX
        int_val = int(val)
    except (ValueError, TypeError):
        logger.warning(f"Invalid context length value: {val}. Falling back to {DEFAULT_NUM_CTX}.")
        return DEFAULT_NUM_CTX

    if int_val < MIN_NUM_CTX or int_val > MAX_NUM_CTX:
        logger.warning(
            f"Context length {int_val} out of valid range "
            f"[{MIN_NUM_CTX}, {MAX_NUM_CTX}]. Falling back to {DEFAULT_NUM_CTX}."
        )
        return DEFAULT_NUM_CTX

    return int_val


def validate_ollama_base_url(val: Any) -> str:
    """Normalize an Ollama endpoint URL while preserving localhost-to-IPv4 canonicalization."""
    if not isinstance(val, str):
        return 'http://127.0.0.1:11434'
    cleaned = val.strip().rstrip('/')
    if not cleaned:
        return 'http://127.0.0.1:11434'
    if '://' not in cleaned:
        cleaned = f'http://{cleaned}'
    return cleaned.replace('localhost', '127.0.0.1').rstrip('/')


# ---------------------------------------------------------------------------
# One-command inference profiles (``/preset``)
# ---------------------------------------------------------------------------

MODEL_PRESET_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

# Built-in profiles are merged into every loaded config only when the user has
# not defined a preset with the same name, so customised entries always win.
DEFAULT_MODEL_PRESETS: dict[str, dict[str, Any]] = {
    "fast-local": {
        "provider": "ollama",
        "model": "qwen3.5:4b",
        "ollama_base_url": "http://127.0.0.1:11434",
        "ollama_num_ctx": 32768,
    },
    "deep-local": {
        "provider": "ollama",
        "model": "qwen3.5:9b",
        "ollama_base_url": "http://127.0.0.1:11434",
        "ollama_num_ctx": 32768,
    },
}


def normalize_model_preset_name(name: Any) -> str:
    """Validate and normalize a preset name to lowercase kebab/alphanumeric form."""
    text = str(name or "").strip().lower()
    if not MODEL_PRESET_NAME_PATTERN.fullmatch(text):
        raise ValueError(
            "Preset names must be 1-64 characters using letters, digits, '-' or '_'."
        )
    return text


def coerce_model_preset(raw: Any) -> Optional[dict[str, Any]]:
    """Coerce a persisted preset payload into a canonical provider/model/URL/context dict."""
    if not isinstance(raw, dict):
        return None
    model = str(raw.get("model") or raw.get("ollama_model") or "").strip()
    if not model:
        return None
    num_ctx = parse_num_ctx_value(raw.get("ollama_num_ctx", raw.get("num_ctx")))
    return {
        "provider": str(raw.get("provider") or "ollama").strip().lower() or "ollama",
        "model": model,
        "ollama_base_url": validate_ollama_base_url(
            raw.get("ollama_base_url") or raw.get("base_url")
        ),
        "ollama_num_ctx": num_ctx if num_ctx is not None else DEFAULT_NUM_CTX,
    }

class AuthMode(Enum):
    STRICT = 'strict'
    BASIC = 'basic'
    AUTOPILOT = 'autopilot'

@dataclass
class BehaviorConfig:
    """Auto-generated docstring.

"""
    profile: str = 'default'

TUI_SPINNER_PRESETS: dict[str, tuple[str, list[str]]] = {
    "braille": ("⚙", ["⣾", "⣽", "⣻", "⢿", "⡿", "⣟", "⣯", "⣷"]),
    "bolt": ("⚡", ["◐", "◓", "◑", "◒"]),
    "wrench": ("🔧", ["◐", "◓", "◑", "◒"]),
    "pulse": ("⚙", ["·", "∙", "●", "∙"]),
    "minimal": ("›", ["·", "··", "···", "··"]),
}


@dataclass
class TuiConfig:
    """Declarative [tui] customization settings with zero-config defaults."""

    spinner: str = "braille"
    spinner_icon: Optional[str] = None
    spinner_frames: Optional[list[str]] = None
    spinner_text: str = "Zelyr is spinning up compute node..."
    prompt: str = "❯"
    accent: str = "#a78bfa"
    thinking_default: str = "expanded"
    composer_max_height: int = 6
    transparent: bool = True

    def __post_init__(self) -> None:
        if self.spinner not in TUI_SPINNER_PRESETS:
            self.spinner = "braille"
        if not isinstance(self.spinner_text, str) or not self.spinner_text.strip():
            self.spinner_text = "Zelyr is spinning up compute node..."
        if not isinstance(self.prompt, str) or not self.prompt.strip() or "\n" in self.prompt:
            self.prompt = "❯"
        if not isinstance(self.accent, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", self.accent.strip()):
            self.accent = "#a78bfa"
        else:
            self.accent = self.accent.strip().lower()
        if str(self.thinking_default).lower() not in ("expanded", "collapsed"):
            self.thinking_default = "expanded"
        else:
            self.thinking_default = str(self.thinking_default).lower()
        try:
            h = int(self.composer_max_height)
        except (TypeError, ValueError):
            h = 6
        self.composer_max_height = max(2, min(12, h))


def _is_width_safe_glyph(glyph: str) -> bool:
    if not glyph or "\n" in glyph:
        return False
    try:
        import wcwidth
        from prompt_toolkit.utils import get_cwidth

        for ch in glyph:
            cw = get_cwidth(ch)
            ww = wcwidth.wcswidth(ch)
            if cw != ww or cw not in (1, 2):
                return False
        return True
    except Exception:
        return True


def resolve_tui_spinner(cfg: Any) -> tuple[str, list[str], str]:
    """Return width-safe (icon, frames, text) for the TUI loading spinner."""
    tui_cfg = getattr(cfg, "tui", None)
    if not isinstance(tui_cfg, TuiConfig):
        tui_cfg = TuiConfig()
    preset_icon, preset_frames = TUI_SPINNER_PRESETS.get(
        tui_cfg.spinner, TUI_SPINNER_PRESETS["braille"]
    )
    icon = preset_icon
    if isinstance(tui_cfg.spinner_icon, str) and tui_cfg.spinner_icon.strip():
        cand = tui_cfg.spinner_icon.strip()
        if _is_width_safe_glyph(cand):
            icon = cand

    frames = list(preset_frames)
    if isinstance(tui_cfg.spinner_frames, list) and tui_cfg.spinner_frames:
        valid = [f for f in tui_cfg.spinner_frames if isinstance(f, str) and _is_width_safe_glyph(f)]
        if len(valid) == len(tui_cfg.spinner_frames):
            frames = valid

    return icon, frames, tui_cfg.spinner_text


@dataclass
class ZelyrConfig:
    """Zelyr system configuration."""
    auth_mode: AuthMode = AuthMode.BASIC
    behavior: BehaviorConfig | None = None
    debug: bool = False
    log_level: str = 'INFO'
    proactive_kernel: bool = False
    allow_cloud_fallback: bool = False
    monitor_window_focus: bool = False
    monitor_clipboard: bool = False
    allow_third_party_plugins: bool = False

    def __post_init__(self):
        """Auto-generated docstring.


Returns:
    Return value.
"""
        if self.behavior is None:
            self.behavior = BehaviorConfig()
        self.copy_mode = normalize_copy_mode(getattr(self, 'copy_mode', 'response'))
        self.model_presets = self._normalize_model_presets(
            getattr(self, 'model_presets', None)
        )
        self.active_preset = str(getattr(self, 'active_preset', '') or '').strip().lower()
        if self.active_preset and self.active_preset not in self.model_presets:
            self.active_preset = ''
        from zelyr.llm.protocol_tags import normalize_custom_tool_aliases
        from zelyr.llm.thinking_parser import normalize_custom_thinking_tags

        self.custom_thinking_tags = normalize_custom_thinking_tags(
            getattr(self, 'custom_thinking_tags', None)
        )
        self.custom_tool_tags = normalize_custom_thinking_tags(
            getattr(self, 'custom_tool_tags', None)
        )
        self.custom_tool_aliases = normalize_custom_tool_aliases(
            getattr(self, 'custom_tool_aliases', None)
        )
        raw_tui = getattr(self, 'tui', None)
        if isinstance(raw_tui, dict):
            known = {f.name for f in TuiConfig.__dataclass_fields__.values()}
            self.tui = TuiConfig(**{k: v for k, v in raw_tui.items() if k in known})
        elif not isinstance(raw_tui, TuiConfig):
            self.tui = TuiConfig()
    ollama_base_url: str = 'http://127.0.0.1:11434'
    provider: str = 'ollama'
    # Saved one-command inference profiles and the currently applied profile.
    model_presets: dict[str, dict[str, Any]] = field(default_factory=dict)
    active_preset: str = ''
    vim_mode: bool = True
    # Clipboard transcript scope: 'response' (clean assistant reply) or 'all'
    # (entire turn including tool calls and shell commands).
    copy_mode: str = 'response'
    provider_base_url: str = ''
    api_keys: dict = field(default_factory=dict)
    ollama_model: str = 'qwen3:8b'
    ollama_num_ctx: int = DEFAULT_NUM_CTX
    ollama_keep_alive: str = '10m'
    ollama_read_timeout: float = 300.0
    power_saving_model: str = 'qwen2.5:1.5b'
    embedding_model: str = 'nomic-embed-text'
    # Opt-in local tier routing derived from empirical scaling results.
    # Defaults stay untouched so existing installs keep their selected ollama_model.
    auto_route_local_models: bool = False
    local_fast_model: str = 'qwen3.5:2b'
    local_balanced_model: str = 'qwen3.5:4b'
    local_heavy_model: str = 'qwen3:8b'
    ollama_temperature: float = 0.7
    # None = auto-enable for small local models / <=32K contexts.
    small_model_schema_narrowing: Optional[bool] = None
    db_path: str = 'zelyr.db'
    max_history: int = 1000
    max_agents: int = 10
    max_tools: int = 100
    event_history_limit: int = 1000
    sandbox_mode: bool = True
    allow_system_tools: bool = True
    max_vector_memories: int = 5000
    show_thinking: bool = True
    custom_thinking_tags: list[list[str]] = field(default_factory=list)
    custom_tool_tags: list[list[str]] = field(default_factory=list)
    custom_tool_aliases: dict[str, str] = field(default_factory=dict)
    tui: TuiConfig = field(default_factory=TuiConfig)
    edge_mode: str = "auto"
    edge_num_ctx: int = 3072
    edge_max_tools: int = 3
    edge_max_observation_chars: int = 600
    edge_max_history_turns: int = 4
    edge_native_tools: Optional[bool] = None
    edge_think: bool = False
    
    # UI / GUI Settings
    first_launch: bool = True
    oobe_completed: bool = False
    vision_model: str = ''
    theme: str = 'minimalist'  # 'minimalist', 'cyberpunk', 'nothing'
    theme_mode: str = 'dark'  # 'system', 'dark', 'light'
    ui_profile_level: str = 'standard' # 'standard', 'advanced', 'developer'
    persona: dict = field(default_factory=dict)
    persona_key: str = 'default'
    active_persona: str = 'zelyr_core'
    llm_complexity: str = 'detailed'
    auto_ollama_start: bool = True
    model_selection_mode: str = 'auto'  # 'auto', 'manual'
    auto_index_watchdog: bool = False
    monitored_paths: list[str] = field(default_factory=lambda: [str(Path.home() / 'Documents')])

    # Swarm Compute
    swarm_enabled: bool = False
    remote_endpoints: list[str] = field(default_factory=list)
    offload_strategy: str = 'thermal_trigger'

    engine_mode: str = 'local'  # 'local', 'remote', 'fastapi'
    remote_server_ip: str = '127.0.0.1:9412'

    # Plugins
    disabled_plugins: list[str] = field(default_factory=list)
    model_usage_counts: dict = field(default_factory=dict)

    # Optional lightweight stdio MCP bridge servers:
    # {"server_name": {"command": ["python3", "server.py"], "args": []}}
    mcp_servers: dict = field(default_factory=dict)

    # Verification-Driven Graph Recovery Policy (trusted application configuration)
    graph_recovery_max_attempts: int = 2
    graph_recovery_backoff_base_seconds: float = 0.05
    graph_recovery_backoff_max_seconds: float = 2.0
    graph_recovery_deadline_seconds: float = 120.0

    # Unified Execution Policy & Risk-Aware Approval (trusted application configuration)
    execution_policy_mode: Optional[str] = None
    execution_policy_risk_defaults: dict = field(default_factory=dict)
    execution_policy_tool_overrides: dict = field(default_factory=dict)
    execution_policy_resource_restrictions: dict = field(default_factory=dict)
    execution_policy_confirmation_ttl_seconds: float = 300.0
    execution_policy_max_confirmation_lifetime_seconds: float = 900.0

    # Adaptive ReAct Execution Budgets (trusted application configuration)
    react_normal_max_turns: int = 15
    react_complex_max_turns: int = 30
    react_extended_max_turns: int = 50
    react_max_tool_calls: int = 25
    react_task_timeout_seconds: float = 300.0
    react_max_recovery_attempts: int = 6
    react_max_generation_chars_per_turn: int = 65536
    _explicit_fields: set[str] = field(default_factory=set, repr=False, compare=False)
    _config_source_path: Optional[str] = field(default=None, repr=False, compare=False)
    _unknown_keys: list[str] = field(default_factory=list, repr=False, compare=False)
    _migrated_keys: list[str] = field(default_factory=list, repr=False, compare=False)

    @classmethod
    def from_dict(cls, config_dict: dict) -> 'ZelyrConfig':
        """Create config from dictionary."""
        legacy_migration_keys = {
            'persona_tone',
            'persona_complexity',
            'special_instructions',
            'num_ctx',
        }
        source = dict(config_dict)
        if 'num_ctx' in source and 'ollama_num_ctx' not in source:
            source['ollama_num_ctx'] = source['num_ctx']
        filtered = {
            k: v
            for k, v in source.items()
            if k in cls.__dataclass_fields__ and not str(k).startswith("_")
        }
        explicit_fields = set(filtered.keys())
        unknown_keys = sorted(
            str(k)
            for k in config_dict.keys()
            if k not in cls.__dataclass_fields__
            and not str(k).startswith("_")
            and k not in legacy_migration_keys
        )
        migrated_keys = sorted(
            str(k) for k in config_dict.keys() if k in legacy_migration_keys
        )
        
        # Migrate legacy loose persona strings to new dict structure
        if 'persona' not in filtered:
            filtered['persona'] = {}
            if 'persona_tone' in config_dict:
                filtered['persona']['communication'] = {'tone': config_dict['persona_tone'], 'verbosity': config_dict.get('persona_complexity', 'standard')}
            if 'special_instructions' in config_dict and config_dict['special_instructions']:
                filtered['persona']['directives'] = [config_dict['special_instructions']]
                
        if 'ollama_base_url' in filtered and isinstance(filtered['ollama_base_url'], str):
            filtered['ollama_base_url'] = validate_ollama_base_url(filtered['ollama_base_url'])

        if 'ollama_num_ctx' in filtered:
            filtered['ollama_num_ctx'] = validate_and_clamp_num_ctx(filtered['ollama_num_ctx'])

        if 'mcp_servers' in filtered and not isinstance(filtered['mcp_servers'], dict):
            filtered['mcp_servers'] = {}

        if 'small_model_schema_narrowing' in filtered:
            raw_narrow = filtered['small_model_schema_narrowing']
            if raw_narrow is None:
                pass
            elif isinstance(raw_narrow, bool):
                filtered['small_model_schema_narrowing'] = raw_narrow
            elif isinstance(raw_narrow, str) and raw_narrow.strip().lower() in ("1", "true", "yes", "on"):
                filtered['small_model_schema_narrowing'] = True
            elif isinstance(raw_narrow, str) and raw_narrow.strip().lower() in ("0", "false", "no", "off"):
                filtered['small_model_schema_narrowing'] = False
            else:
                filtered['small_model_schema_narrowing'] = None

        if 'auth_mode' in filtered and isinstance(filtered['auth_mode'], str):
            try:
                filtered['auth_mode'] = AuthMode(filtered['auth_mode'])
            except ValueError:
                filtered['auth_mode'] = AuthMode.BASIC

        if 'execution_policy_mode' in filtered and filtered['execution_policy_mode'] is not None:
            mode_val = str(filtered['execution_policy_mode']).strip().lower()
            if mode_val in ('conservative', 'strict', 'balanced', 'basic', 'autopilot'):
                filtered['execution_policy_mode'] = mode_val
            else:
                logger.warning(f"Invalid execution_policy_mode {filtered['execution_policy_mode']!r}; falling back to 'conservative'.")
                filtered['execution_policy_mode'] = 'conservative'

        if 'copy_mode' in filtered:
            filtered['copy_mode'] = normalize_copy_mode(filtered['copy_mode'])

        for dict_key in (
            'execution_policy_risk_defaults',
            'execution_policy_tool_overrides',
            'execution_policy_resource_restrictions',
        ):
            if dict_key in filtered and not isinstance(filtered[dict_key], dict):
                filtered[dict_key] = {}

        if 'execution_policy_confirmation_ttl_seconds' in filtered:
            try:
                ttl_val = float(filtered['execution_policy_confirmation_ttl_seconds'])
                filtered['execution_policy_confirmation_ttl_seconds'] = max(1.0, min(ttl_val, 86400.0))
            except (TypeError, ValueError):
                filtered['execution_policy_confirmation_ttl_seconds'] = 300.0

        if 'execution_policy_max_confirmation_lifetime_seconds' in filtered:
            try:
                max_val = float(filtered['execution_policy_max_confirmation_lifetime_seconds'])
                ttl_floor = float(filtered.get('execution_policy_confirmation_ttl_seconds', 300.0))
                filtered['execution_policy_max_confirmation_lifetime_seconds'] = max(ttl_floor, min(max_val, 86400.0))
            except (TypeError, ValueError):
                filtered['execution_policy_max_confirmation_lifetime_seconds'] = 900.0

        for int_key, default_v, min_v, max_v in (
            ('react_normal_max_turns', 15, 1, 500),
            ('react_complex_max_turns', 30, 1, 500),
            ('react_extended_max_turns', 50, 1, 500),
            ('react_max_tool_calls', 25, 1, 1000),
            ('react_max_recovery_attempts', 6, 0, 100),
            ('react_max_generation_chars_per_turn', 65536, 256, 2_000_000),
        ):
            if int_key in filtered:
                raw_iv = filtered[int_key]
                try:
                    if isinstance(raw_iv, bool):
                        raise ValueError("bool not allowed")
                    parsed_iv = int(raw_iv)
                    filtered[int_key] = max(min_v, min(parsed_iv, max_v))
                except (TypeError, ValueError):
                    filtered[int_key] = default_v

        if 'react_task_timeout_seconds' in filtered:
            raw_tv = filtered['react_task_timeout_seconds']
            try:
                if isinstance(raw_tv, bool):
                    raise ValueError("bool not allowed")
                filtered['react_task_timeout_seconds'] = max(0.05, min(float(raw_tv), 86400.0))
            except (TypeError, ValueError):
                filtered['react_task_timeout_seconds'] = 300.0
        filtered['_explicit_fields'] = explicit_fields
        filtered['_unknown_keys'] = unknown_keys
        filtered['_migrated_keys'] = migrated_keys
        return cls(**filtered)

    def to_dict(self) -> dict:
        """Convert config to dictionary."""
        return {
            'auth_mode': self.auth_mode.value, 
            'debug': self.debug, 
            'log_level': self.log_level, 
            'proactive_kernel': self.proactive_kernel, 
            'ollama_base_url': self.ollama_base_url, 
            'provider': self.provider,
            'model_presets': {
                name: dict(entry) for name, entry in (self.model_presets or {}).items()
            },
            'active_preset': self.active_preset,
            'vim_mode': self.vim_mode,
            'copy_mode': normalize_copy_mode(self.copy_mode),
            'provider_base_url': self.provider_base_url,
            'api_keys': self.api_keys,
            'ollama_model': self.ollama_model,
            'auto_route_local_models': self.auto_route_local_models,
            'local_fast_model': self.local_fast_model,
            'local_balanced_model': self.local_balanced_model,
            'local_heavy_model': self.local_heavy_model,
            'ollama_num_ctx': self.ollama_num_ctx,
            'ollama_keep_alive': self.ollama_keep_alive,
            'ollama_read_timeout': self.ollama_read_timeout,
            'embedding_model': self.embedding_model, 
            'ollama_temperature': self.ollama_temperature, 
            'small_model_schema_narrowing': self.small_model_schema_narrowing,
            'db_path': self.db_path, 
            'max_history': self.max_history, 
            'max_agents': self.max_agents, 
            'max_tools': self.max_tools, 
            'event_history_limit': self.event_history_limit, 
            'sandbox_mode': self.sandbox_mode, 
            'allow_system_tools': self.allow_system_tools,
            'max_vector_memories': self.max_vector_memories,
            'allow_cloud_fallback': self.allow_cloud_fallback, 
            'monitor_window_focus': self.monitor_window_focus, 
            'monitor_clipboard': self.monitor_clipboard,
            'allow_third_party_plugins': self.allow_third_party_plugins,
            'first_launch': self.first_launch,
            'oobe_completed': self.oobe_completed,
            'vision_model': self.vision_model,
            'theme': self.theme,
            'theme_mode': self.theme_mode,
            'ui_profile_level': self.ui_profile_level,
            'persona': self.persona,
            'persona_key': self.persona_key,
            'active_persona': self.active_persona,
            'llm_complexity': self.llm_complexity,
            'auto_ollama_start': self.auto_ollama_start,
            'model_selection_mode': self.model_selection_mode,
            'auto_index_watchdog': self.auto_index_watchdog,
            'monitored_paths': self.monitored_paths,
            'swarm_enabled': self.swarm_enabled,
            'remote_endpoints': self.remote_endpoints,
            'offload_strategy': self.offload_strategy,
            'engine_mode': self.engine_mode,
            'remote_server_ip': self.remote_server_ip,
            'disabled_plugins': self.disabled_plugins,
            'model_usage_counts': self.model_usage_counts,
            'mcp_servers': self.mcp_servers,
            'show_thinking': self.show_thinking,
            'graph_recovery_max_attempts': self.graph_recovery_max_attempts,
            'graph_recovery_backoff_base_seconds': self.graph_recovery_backoff_base_seconds,
            'graph_recovery_backoff_max_seconds': self.graph_recovery_backoff_max_seconds,
            'graph_recovery_deadline_seconds': self.graph_recovery_deadline_seconds,
            'execution_policy_mode': self.execution_policy_mode,
            'execution_policy_risk_defaults': self.execution_policy_risk_defaults,
            'execution_policy_tool_overrides': self.execution_policy_tool_overrides,
            'execution_policy_resource_restrictions': self.execution_policy_resource_restrictions,
            'execution_policy_confirmation_ttl_seconds': self.execution_policy_confirmation_ttl_seconds,
            'execution_policy_max_confirmation_lifetime_seconds': self.execution_policy_max_confirmation_lifetime_seconds,
            'react_normal_max_turns': self.react_normal_max_turns,
            'react_complex_max_turns': self.react_complex_max_turns,
            'react_extended_max_turns': self.react_extended_max_turns,
            'react_max_tool_calls': self.react_max_tool_calls,
            'react_task_timeout_seconds': self.react_task_timeout_seconds,
            'react_max_recovery_attempts': self.react_max_recovery_attempts,
            'react_max_generation_chars_per_turn': self.react_max_generation_chars_per_turn,
        }

    @staticmethod
    def _normalize_model_presets(raw: Any) -> dict[str, dict[str, Any]]:
        """Merge user presets over built-in defaults without overriding them."""
        presets: dict[str, dict[str, Any]] = {}
        if isinstance(raw, dict):
            for name, entry in raw.items():
                try:
                    key = normalize_model_preset_name(name)
                except ValueError:
                    continue
                coerced = coerce_model_preset(entry)
                if coerced is not None:
                    presets[key] = coerced
        for key, entry in DEFAULT_MODEL_PRESETS.items():
            presets.setdefault(key, coerce_model_preset(entry) or dict(entry))
        return presets

    def save_model_preset(
        self,
        name: Any,
        *,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        ollama_base_url: Optional[str] = None,
        ollama_num_ctx: Optional[Any] = None,
        persist: bool = True,
    ) -> dict[str, Any]:
        """Snapshot inference settings under ``name`` and make it the active preset.

        Omitted arguments are snapshotted from the current configuration so
        ``/preset save <name>`` captures exactly what the user is running now.
        """
        key = normalize_model_preset_name(name)
        preset = {
            "provider": str(provider or self.provider or "ollama").strip().lower() or "ollama",
            "model": str(model or self.ollama_model or "").strip(),
            "ollama_base_url": validate_ollama_base_url(
                ollama_base_url if ollama_base_url is not None else self.ollama_base_url
            ),
            "ollama_num_ctx": validate_and_clamp_num_ctx(
                ollama_num_ctx if ollama_num_ctx is not None else self.ollama_num_ctx
            ),
        }
        if not preset["model"]:
            raise ValueError("Cannot save a preset without a model name.")
        self.model_presets[key] = preset
        self.active_preset = key
        if persist:
            self.save()
        return dict(preset)

    def apply_model_preset(self, name: Any, persist: bool = True) -> dict[str, Any]:
        """Atomically activate a saved preset (provider, model, endpoint, context)."""
        key = normalize_model_preset_name(name)
        preset = self.model_presets.get(key)
        if not isinstance(preset, dict):
            raise KeyError(f"Unknown preset '{key}'.")
        coerced = coerce_model_preset(preset)
        if coerced is None:
            raise KeyError(f"Preset '{key}' has no usable model.")
        self.provider = coerced["provider"]
        self.ollama_model = coerced["model"]
        self.ollama_base_url = coerced["ollama_base_url"]
        self.ollama_num_ctx = coerced["ollama_num_ctx"]
        self.active_preset = key
        if persist:
            self.save()
        return dict(coerced)

    def delete_model_preset(self, name: Any, persist: bool = True) -> bool:
        """Delete a custom preset; built-in defaults are protected."""
        key = normalize_model_preset_name(name)
        if key in DEFAULT_MODEL_PRESETS:
            raise ValueError(f"Built-in preset '{key}' cannot be removed.")
        if key not in self.model_presets:
            raise KeyError(f"Unknown preset '{key}'.")
        del self.model_presets[key]
        if self.active_preset == key:
            self.active_preset = ""
        if persist:
            self.save()
        return True

    def get_effective_num_ctx(self, caller_override: Optional[Any] = None) -> int:
        """Resolve effective Ollama context length with strict precedence:
        1. Caller/Task override (explicitly passed options in payload)
        2. Environment variable ZELYR_NUM_CTX (parsed as int, clamped)
        3. Config file setting 'ollama_num_ctx' in ~/.config/zelyr/config.json
        4. System default: 32768
        """
        if caller_override is not None:
            return validate_and_clamp_num_ctx(caller_override)

        env_val = get_env("NUM_CTX")
        if env_val is not None:
            return validate_and_clamp_num_ctx(env_val)

        if hasattr(self, "ollama_num_ctx") and self.ollama_num_ctx is not None:
            base_ctx = validate_and_clamp_num_ctx(self.ollama_num_ctx)
        else:
            base_ctx = DEFAULT_NUM_CTX

        try:
            from zelyr.engine.edge_profile import resolve_edge_profile

            prof = resolve_edge_profile(getattr(self, "ollama_model", ""), config=self)
            if prof.is_edge:
                return min(base_ctx, prof.num_ctx)
        except Exception:
            pass
        return base_ctx

    def resolve_local_model(self, tier: Any) -> str:
        """Resolve an opt-in local model for a routing tier.

        When ``auto_route_local_models`` is False (the default), always return
        ``ollama_model`` so existing installs and explicit user model selection
        are never changed. When enabled, map fast/balanced/heavy tier aliases to
        the empirically selected 2B/4B/8B local models.
        """
        if not bool(getattr(self, "auto_route_local_models", False)):
            return str(getattr(self, "ollama_model", "") or "")
        norm = str(tier or "").strip().lower().replace("-", "_")
        fast_aliases = {"fast", "tier1", "tier1_ipc", "tier_1", "tier_1_ipc", "1", "small"}
        balanced_aliases = {
            "balanced", "tier2", "tier2_browser", "tier_2", "tier_2_browser", "2", "medium"
        }
        heavy_aliases = {
            "heavy", "tier3", "tier3_vision", "tier_3", "tier_3_vision",
            "3", "large", "complex", "extended",
        }
        if norm in fast_aliases:
            return str(getattr(self, "local_fast_model", "qwen3.5:2b") or "")
        if norm in balanced_aliases:
            return str(getattr(self, "local_balanced_model", "qwen3.5:4b") or "")
        if norm in heavy_aliases:
            return str(getattr(self, "local_heavy_model", "qwen3:8b") or "")
        return str(getattr(self, "ollama_model", "") or "")

    def get_effective_ollama_base_url(self, caller_override: Optional[Any] = None) -> str:
        """Resolve effective Ollama base URL with explicit precedence:
        1. Caller/Task override
        2. ZELYR_OLLAMA_BASE_URL / AXIOM_OLLAMA_BASE_URL
        3. OLLAMA_HOST environment variable
        4. Config setting 'ollama_base_url'
        5. System default: 'http://127.0.0.1:11434'
        """
        if isinstance(caller_override, str) and caller_override.strip():
            return validate_ollama_base_url(caller_override)

        env_url = get_env("OLLAMA_BASE_URL")
        if isinstance(env_url, str) and env_url.strip():
            return validate_ollama_base_url(env_url)

        ollama_host = os.environ.get("OLLAMA_HOST")
        if isinstance(ollama_host, str) and ollama_host.strip():
            return validate_ollama_base_url(ollama_host)

        if hasattr(self, "ollama_base_url") and isinstance(self.ollama_base_url, str) and self.ollama_base_url.strip():
            return validate_ollama_base_url(self.ollama_base_url)

        return 'http://127.0.0.1:11434'

    def get_effective_keep_alive(self, caller_override: Optional[Any] = None) -> Any:
        """Resolve bounded Ollama keep_alive setting (preserving explicit 0 to unload)."""
        if caller_override is not None and caller_override != "":
            return caller_override

        env_ka = get_env("OLLAMA_KEEP_ALIVE")
        if env_ka is not None and env_ka.strip():
            cleaned = env_ka.strip()
            return 0 if cleaned == "0" else cleaned

        cfg_ka = getattr(self, "ollama_keep_alive", None)
        if cfg_ka is not None and cfg_ka != "":
            return cfg_ka

        return "10m"

    def get_effective_read_timeout(self, caller_override: Optional[Any] = None) -> float:
        """Resolve Ollama HTTP stream read timeout (seconds) with fallback to 300.0."""
        def _parse_timeout(val: Any) -> Optional[float]:
            if val is None or isinstance(val, bool):
                return None
            try:
                parsed = float(val)
            except (TypeError, ValueError):
                return None
            return parsed if parsed >= 5.0 else None

        override_val = _parse_timeout(caller_override)
        if override_val is not None:
            return override_val

        env_val = _parse_timeout(get_env("OLLAMA_READ_TIMEOUT"))
        if env_val is not None:
            return env_val

        cfg_val = _parse_timeout(getattr(self, "ollama_read_timeout", None))
        if cfg_val is not None:
            return cfg_val

        return 300.0

    def get_effective_execution_budget(
        self,
        *,
        budget_tier: Optional[str] = None,
        allow_complex_budget: bool = False,
        authorize_extended_budget: bool = False,
        max_orchestration_turns: Optional[int] = None,
        max_steps: Optional[int] = None,
        max_depth: Optional[int] = None,
        max_tool_calls: Optional[int] = None,
        task_timeout_seconds: Optional[float] = None,
        max_recovery_attempts: Optional[int] = None,
        max_generation_chars_per_turn: Optional[int] = None,
    ) -> Any:
        """Resolve an immutable ExecutionBudget using strict trusted precedence."""
        from zelyr.engine.execution_budget import resolve_execution_budget

        return resolve_execution_budget(
            config=self,
            budget_tier=budget_tier,
            allow_complex_budget=allow_complex_budget,
            authorize_extended_budget=authorize_extended_budget,
            max_orchestration_turns=max_orchestration_turns,
            max_steps=max_steps,
            max_depth=max_depth,
            max_tool_calls=max_tool_calls,
            task_timeout_seconds=task_timeout_seconds,
            max_recovery_attempts=max_recovery_attempts,
            max_generation_chars_per_turn=max_generation_chars_per_turn,
        )

    def save(self, path: Optional[Union[str, Path]] = None) -> None:
        """Save configuration to an explicit path or ~/.config/zelyr/config.json."""
        import json

        data = self.to_dict()
        if path is not None:
            paths = [Path(path).expanduser()]
        else:
            base_dir = get_config_dir()
            paths = [
                base_dir / "config.json",
            ]
        for p in paths:
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
                with open(p, 'w', encoding='utf-8') as f:
                    json.dump(data, f, indent=4)
                try:
                    os.chmod(p, 0o600)
                except OSError:
                    pass
                self._config_source_path = str(p)
            except Exception as e:
                print(f"Failed to save Zelyr config to {p}: {e}")

    @classmethod
    def load(cls, path: Optional[Union[str, Path]] = None) -> 'ZelyrConfig':
        """Load configuration from an explicit path, Zelyr config file, or legacy AXIOM paths."""
        import json

        if path is not None:
            config_path = Path(path).expanduser()
            with open(config_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError(f"Expected JSON object in config file '{config_path}'")
            _upgrade_legacy_num_ctx_payload(data)
            cfg = cls.from_dict(data)
            cfg._config_source_path = str(config_path)
            return cfg

        base_dir = get_config_dir()
        paths = [
            config_file("config.json"),
            base_dir / "config.json",
            config_dir() / "config.json",
            Path.home() / ".config" / "axiom" / "config.json",
            Path.home() / ".config" / "ChienGPT" / "config.json",
        ]
        for config_path in dict.fromkeys(paths):
            if config_path.exists():
                try:
                    with open(config_path, 'r', encoding='utf-8') as f:
                        data = json.load(f)
                    if 'oobe_completed' not in data:
                        legacy_ui_config = config_path.parent / "ui_config.json"
                        data['oobe_completed'] = legacy_ui_config.exists()
                    _upgrade_legacy_num_ctx_payload(data)
                    cfg = cls.from_dict(data)
                    cfg._config_source_path = str(config_path)
                    return cfg
                except Exception as e:
                    print(f"Failed to load Zelyr config from {config_path}: {e}")
        return cls()

# Backwards-compatible public class name for existing AXIOM integrations.
AxiomConfig = ZelyrConfig

_config = ZelyrConfig.load()

def normalize_ollama_url(raw: str) -> str:
    """Normalize ``local``/host[:port] into a full Ollama HTTP endpoint."""
    value = str(raw or "").strip()
    if not value or value.lower() in {"local", "localhost", "127.0.0.1"}:
        return "http://127.0.0.1:11434"
    if "://" not in value:
        value = "http://" + value
    parsed = __import__("urllib.parse", fromlist=["urlparse"]).urlparse(value)
    scheme = parsed.scheme or "http"
    host = parsed.hostname or ""
    port = parsed.port or 11434
    path = parsed.path.rstrip("/")
    return f"{scheme}://{host}:{port}{path}"


def mask_secret(value: str) -> str:
    """Mask API keys without exposing their raw value."""
    text = str(value or "")
    if not text:
        return "(not set)"
    if len(text) <= 8:
        return "••••"
    return f"{text[:3]}…{text[-4:]}"


def get_config() -> ZelyrConfig:
    """Get global Zelyr configuration."""
    return _config

def set_config(config: ZelyrConfig) -> None:
    """Set global Zelyr configuration."""
    global _config
    _config = config


def sync_orchestrator_to_config(
    orchestrator: Any,
    config: Optional[ZelyrConfig] = None,
) -> bool:
    """Push active provider/model/endpoint/context to a live orchestrator.

    Also drops the session-stable system prompt cache so the next turn rebuilds
    the KV-cacheable prefix for the newly selected profile instead of reusing a
    prefix compiled for the previous model/context.
    """
    if orchestrator is None:
        return False
    cfg = config if config is not None else get_config()
    try:
        orchestrator.ollama_base_url = cfg.get_effective_ollama_base_url()
        orchestrator.model = cfg.ollama_model
        orchestrator.max_context_tokens = cfg.get_effective_num_ctx()
        invalidate = getattr(orchestrator, "invalidate_system_prompt_cache", None)
        if callable(invalidate):
            invalidate()
        return True
    except Exception:
        logger.debug("Could not sync orchestrator to config", exc_info=True)
        return False

def get_effective_num_ctx(caller_override: Optional[Any] = None) -> int:
    """Resolve effective Ollama context length using global config."""
    return get_config().get_effective_num_ctx(caller_override)
try:
    from core.settings_registry import SettingCategory, SettingMetadata, SettingsRegistry, get_settings_registry
except ImportError:
    pass

