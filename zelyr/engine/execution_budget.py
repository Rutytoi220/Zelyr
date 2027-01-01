"""Adaptive ReAct execution budgets and trusted budget resolution.

Provides a single, coherent budget model separating:
- Orchestration turns (`max_orchestration_turns`)
- Tool-call budget (`max_tool_calls`)
- Recovery attempt budget (`max_recovery_attempts`)
- Task wall-clock timeout (`task_timeout_seconds`)
- Per-turn model generation cap (`max_generation_chars_per_turn`)

Extended budgets (> complex tier) require explicit trusted authorization
(`authorize_extended_budget=True`) and are never granted solely from
model-generated claims of task complexity.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import logging
from typing import Any, Dict, Optional

from zelyr.compat import get_env

logger = logging.getLogger(__name__)


class ExecutionBudgetTier(str, Enum):
    """Canonical execution budget tiers."""

    NORMAL = "normal"
    COMPLEX = "complex"
    EXTENDED = "extended"


DEFAULT_NORMAL_MAX_TURNS = 15
DEFAULT_COMPLEX_MAX_TURNS = 30
DEFAULT_EXTENDED_MAX_TURNS = 50

DEFAULT_NORMAL_MAX_TOOL_CALLS = 25
DEFAULT_COMPLEX_MAX_TOOL_CALLS = 60
DEFAULT_EXTENDED_MAX_TOOL_CALLS = 100

DEFAULT_NORMAL_MAX_RECOVERY_ATTEMPTS = 6
DEFAULT_COMPLEX_MAX_RECOVERY_ATTEMPTS = 12
DEFAULT_EXTENDED_MAX_RECOVERY_ATTEMPTS = 20

DEFAULT_TASK_TIMEOUT_SECONDS = 300.0
DEFAULT_MAX_GENERATION_CHARS_PER_TURN = 65536


def _parse_positive_int(val: Any, *, min_val: int = 1, max_val: int = 500) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    try:
        parsed = int(val)
    except (TypeError, ValueError):
        return None
    if parsed < min_val:
        return None
    return min(parsed, max_val)


def _parse_positive_float(val: Any, *, min_val: float = 0.05, max_val: float = 86400.0) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        parsed = float(val)
    except (TypeError, ValueError):
        return None
    if parsed < min_val:
        return None
    return min(parsed, max_val)


def _normalize_tier(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    if isinstance(raw, ExecutionBudgetTier):
        return raw.value
    cleaned = str(raw).strip().lower()
    if cleaned in (
        ExecutionBudgetTier.NORMAL.value,
        ExecutionBudgetTier.COMPLEX.value,
        ExecutionBudgetTier.EXTENDED.value,
    ):
        return cleaned
    return None


@dataclass(frozen=True)
class ExecutionBudget:
    """Resolved execution budget for a single autonomous orchestration run."""

    tier: str = ExecutionBudgetTier.NORMAL.value
    max_orchestration_turns: int = DEFAULT_NORMAL_MAX_TURNS
    max_tool_calls: int = DEFAULT_NORMAL_MAX_TOOL_CALLS
    task_timeout_seconds: float = DEFAULT_TASK_TIMEOUT_SECONDS
    max_recovery_attempts: int = DEFAULT_NORMAL_MAX_RECOVERY_ATTEMPTS
    max_generation_chars_per_turn: int = DEFAULT_MAX_GENERATION_CHARS_PER_TURN
    extended_authorized: bool = False
    budget_clamped: bool = False
    budget_clamped_reason: Optional[str] = None
    source: str = "default"
    tool_calls_explicit: bool = False

    def to_dict(self) -> Dict[str, Any]:
        """Serialize configured execution limits for ledgers and reports."""
        return {
            "tier": self.tier,
            "max_orchestration_turns": int(self.max_orchestration_turns),
            "max_tool_calls": int(self.max_tool_calls),
            "task_timeout_seconds": float(self.task_timeout_seconds),
            "max_recovery_attempts": int(self.max_recovery_attempts),
            "max_generation_chars_per_turn": int(self.max_generation_chars_per_turn),
            "extended_authorized": bool(self.extended_authorized),
            "budget_clamped": bool(self.budget_clamped),
            "budget_clamped_reason": self.budget_clamped_reason,
            "source": self.source,
        }


def resolve_execution_budget(
    *,
    config: Optional[Any] = None,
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
) -> ExecutionBudget:
    """Resolve an immutable ExecutionBudget with strict trusted precedence.

    Precedence (highest to lowest):
      1. Explicit caller / CLI / payload parameters
      2. Environment variables (`ZELYR_REACT_*` / `ZELYR_MAX_STEPS`)
      3. `ZelyrConfig` trusted settings
      4. System defaults (15 normal / 30 complex / 50 extended)

    Authorization guardrails:
      - Normal tasks start at `react_normal_max_turns` (default 15).
      - Complex tier (`30`) requires `budget_tier='complex'` or `allow_complex_budget=True`.
      - Extended tier (`50`) or explicit turn requests above `complex_max` require
        `authorize_extended_budget=True`; otherwise they are clamped down and annotated.
    """
    normal_turns = (
        _parse_positive_int(get_env("REACT_NORMAL_MAX_TURNS"))
        or _parse_positive_int(getattr(config, "react_normal_max_turns", None))
        or DEFAULT_NORMAL_MAX_TURNS
    )
    complex_turns = (
        _parse_positive_int(get_env("REACT_COMPLEX_MAX_TURNS"))
        or _parse_positive_int(getattr(config, "react_complex_max_turns", None))
        or DEFAULT_COMPLEX_MAX_TURNS
    )
    extended_turns = (
        _parse_positive_int(get_env("REACT_EXTENDED_MAX_TURNS"))
        or _parse_positive_int(getattr(config, "react_extended_max_turns", None))
        or DEFAULT_EXTENDED_MAX_TURNS
    )
    if complex_turns < normal_turns:
        complex_turns = normal_turns
    if extended_turns < complex_turns:
        extended_turns = complex_turns

    req_tier = (
        _normalize_tier(budget_tier)
        or _normalize_tier(get_env("REACT_BUDGET_TIER"))
        or (ExecutionBudgetTier.COMPLEX.value if allow_complex_budget else ExecutionBudgetTier.NORMAL.value)
    )
    if authorize_extended_budget and req_tier == ExecutionBudgetTier.NORMAL.value and budget_tier is None:
        # Explicit extended authorization without explicit tier stays at caller tier unless extended requested.
        pass

    budget_clamped = False
    budget_clamped_reason: Optional[str] = None
    eff_tier = req_tier

    if eff_tier == ExecutionBudgetTier.EXTENDED.value and not authorize_extended_budget:
        budget_clamped = True
        budget_clamped_reason = "extended_budget_requires_explicit_authorization"
        eff_tier = (
            ExecutionBudgetTier.COMPLEX.value
            if allow_complex_budget
            else ExecutionBudgetTier.NORMAL.value
        )

    tier_turn_defaults = {
        ExecutionBudgetTier.NORMAL.value: normal_turns,
        ExecutionBudgetTier.COMPLEX.value: complex_turns,
        ExecutionBudgetTier.EXTENDED.value: extended_turns,
    }
    tier_tool_defaults = {
        ExecutionBudgetTier.NORMAL.value: DEFAULT_NORMAL_MAX_TOOL_CALLS,
        ExecutionBudgetTier.COMPLEX.value: DEFAULT_COMPLEX_MAX_TOOL_CALLS,
        ExecutionBudgetTier.EXTENDED.value: DEFAULT_EXTENDED_MAX_TOOL_CALLS,
    }
    tier_recovery_defaults = {
        ExecutionBudgetTier.NORMAL.value: DEFAULT_NORMAL_MAX_RECOVERY_ATTEMPTS,
        ExecutionBudgetTier.COMPLEX.value: DEFAULT_COMPLEX_MAX_RECOVERY_ATTEMPTS,
        ExecutionBudgetTier.EXTENDED.value: DEFAULT_EXTENDED_MAX_RECOVERY_ATTEMPTS,
    }

    # Resolve requested orchestration turn ceiling
    source = "default"
    explicit_turns = (
        _parse_positive_int(max_orchestration_turns)
        or _parse_positive_int(max_depth)
        or _parse_positive_int(max_steps)
    )
    env_turns = _parse_positive_int(get_env("REACT_MAX_TURNS")) or _parse_positive_int(get_env("MAX_STEPS"))

    if explicit_turns is not None:
        eff_turns = explicit_turns
        source = "caller"
    elif env_turns is not None:
        eff_turns = env_turns
        source = "env"
    else:
        eff_turns = tier_turn_defaults[eff_tier]
        source = "tier" if eff_tier != ExecutionBudgetTier.NORMAL.value else (
            "config" if getattr(config, "react_normal_max_turns", None) is not None else "default"
        )

    # Enforce hard authorization ceiling: never silently grant > complex_turns without authorization
    max_permitted_turns = extended_turns if authorize_extended_budget else complex_turns
    if eff_turns > max_permitted_turns:
        budget_clamped = True
        budget_clamped_reason = (
            "extended_budget_requires_explicit_authorization"
            if not authorize_extended_budget
            else "exceeded_configured_extended_maximum"
        )
        eff_turns = max_permitted_turns

    # Resolve separate tool-call budget
    explicit_tool_calls = _parse_positive_int(max_tool_calls)
    env_tool_calls = _parse_positive_int(get_env("REACT_MAX_TOOL_CALLS"))
    cfg_tool_calls = _parse_positive_int(getattr(config, "react_max_tool_calls", None))
    parsed_max_steps = _parse_positive_int(max_steps)

    tool_calls_explicit = explicit_tool_calls is not None
    if explicit_tool_calls is not None:
        eff_tool_calls = explicit_tool_calls
    elif parsed_max_steps is not None and max_orchestration_turns is None:
        # Backward compatibility: callers passing explicit max_steps=N (e.g. orch.max_steps = 1
        # with max_depth=5) historically used max_steps as the tool-call ceiling as well.
        eff_tool_calls = min(parsed_max_steps, max_permitted_turns)
    elif env_tool_calls is not None:
        eff_tool_calls = env_tool_calls
    elif eff_tier == ExecutionBudgetTier.NORMAL.value and cfg_tool_calls is not None:
        eff_tool_calls = cfg_tool_calls
    else:
        eff_tool_calls = max(tier_tool_defaults[eff_tier], eff_turns)

    # Resolve task wall-clock timeout
    eff_timeout = (
        _parse_positive_float(task_timeout_seconds)
        or _parse_positive_float(get_env("REACT_TASK_TIMEOUT_SECONDS"))
        or _parse_positive_float(getattr(config, "react_task_timeout_seconds", None))
        or DEFAULT_TASK_TIMEOUT_SECONDS
    )

    # Resolve recovery attempt ceiling
    eff_recovery = (
        _parse_positive_int(max_recovery_attempts, min_val=0, max_val=100)
        if max_recovery_attempts is not None
        else (
            _parse_positive_int(get_env("REACT_MAX_RECOVERY_ATTEMPTS"), min_val=0, max_val=100)
            if get_env("REACT_MAX_RECOVERY_ATTEMPTS") is not None
            else (
                _parse_positive_int(getattr(config, "react_max_recovery_attempts", None), min_val=0, max_val=100)
                if eff_tier == ExecutionBudgetTier.NORMAL.value and getattr(config, "react_max_recovery_attempts", None) is not None
                else tier_recovery_defaults[eff_tier]
            )
        )
    )
    if eff_recovery is None:
        eff_recovery = tier_recovery_defaults[eff_tier]

    eff_gen_chars = (
        _parse_positive_int(max_generation_chars_per_turn, min_val=256, max_val=2_000_000)
        or _parse_positive_int(get_env("REACT_MAX_GENERATION_CHARS"), min_val=256, max_val=2_000_000)
        or _parse_positive_int(getattr(config, "react_max_generation_chars_per_turn", None), min_val=256, max_val=2_000_000)
        or DEFAULT_MAX_GENERATION_CHARS_PER_TURN
    )

    return ExecutionBudget(
        tier=eff_tier,
        max_orchestration_turns=int(eff_turns),
        max_tool_calls=int(eff_tool_calls),
        task_timeout_seconds=float(eff_timeout),
        max_recovery_attempts=int(eff_recovery),
        max_generation_chars_per_turn=int(eff_gen_chars),
        extended_authorized=bool(authorize_extended_budget),
        budget_clamped=budget_clamped,
        budget_clamped_reason=budget_clamped_reason,
        source=source,
        tool_calls_explicit=tool_calls_explicit,
    )
