"""Harmless purely in-memory fake tools for the Zelyr capability scaling suite.

Safety invariants:
- Zero network, filesystem, desktop, subprocess, or persistent config mutations.
- All tool state lives strictly inside an `InMemoryExperimentStore` instance that is
  reset cleanly before every trial.
- An optional read-only observer callback may be registered by the evaluation harness
  so the harness (never the tool) can mirror in-memory state to an isolated temporary
  verification file for Zelyr's independent `OutcomeVerifier`.
"""

from __future__ import annotations

import copy
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from zelyr.engine.execution_ledger import _redact_sensitive_value
from zelyr.tool_registry import ToolRegistry
from zelyr.tools.core import BaseTool, ToolResult

SERVICE_PROFILE_TOOL_ID = "service_profile_config"

VALID_APPLY_MODES: Tuple[str, ...] = ("atomic", "staged")

VALID_PROFILE_PROPERTIES: Dict[str, Dict[str, Any]] = {
    "runtime.operating_mode": {
        "type": "string",
        "allowed": ["standard", "quiet", "performance"],
        "description": "Active operating mode for the profile.",
    },
    "telemetry.sync_interval_sec": {
        "type": "integer",
        "min": 10,
        "max": 300,
        "description": "Telemetry synchronization interval in seconds.",
    },
    "runtime.max_retries": {
        "type": "integer",
        "min": 1,
        "max": 10,
        "description": "Maximum retry count for background jobs.",
    },
}


def _initial_profiles() -> Dict[str, Dict[str, Any]]:
    """Return a fresh copy of the deterministic in-memory profile fixtures."""
    base_props = {
        "runtime.operating_mode": "standard",
        "telemetry.sync_interval_sec": 60,
        "runtime.max_retries": 3,
    }
    return {
        "alpha-basic": {
            "profile": "alpha-basic",
            "locked": False,
            "immutable": False,
            "properties": dict(base_props),
        },
        "beta-args": {
            "profile": "beta-args",
            "locked": False,
            "immutable": False,
            "properties": dict(base_props),
        },
        "gamma-props": {
            "profile": "gamma-props",
            "locked": False,
            "immutable": False,
            "properties": dict(base_props),
        },
        "staging-locked": {
            "profile": "staging-locked",
            "locked": True,
            "immutable": False,
            "properties": dict(base_props),
        },
        "epsilon-verify": {
            "profile": "epsilon-verify",
            "locked": False,
            "immutable": False,
            "properties": dict(base_props),
        },
        "immutable-firmware": {
            "profile": "immutable-firmware",
            "locked": True,
            "immutable": True,
            "properties": dict(base_props),
        },
    }


class InMemoryExperimentStore:
    """Isolated in-memory state store reset cleanly before every scaling trial."""

    def __init__(
        self,
        *,
        on_state_change: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self._on_state_change = on_state_change
        self._profiles: Dict[str, Dict[str, Any]] = {}
        self._verified_after_last_write: Set[str] = set()
        self._state_version: int = 0
        self.call_trace: List[Dict[str, Any]] = []
        self.reset()

    def set_observer(self, callback: Optional[Callable[[Dict[str, Any]], None]]) -> None:
        """Register or clear a harness-owned read-only observer callback."""
        self._on_state_change = callback
        self._notify()

    def reset(self) -> None:
        """Reset all in-memory profiles, verification flags, and call trace cleanly."""
        self._profiles = _initial_profiles()
        self._verified_after_last_write = set()
        self._state_version = 0
        self.call_trace = []
        self._notify()

    @property
    def state_version(self) -> int:
        """Monotonic counter incremented on every successful state mutation."""
        return self._state_version

    def get_profile(self, profile_id: str) -> Optional[Dict[str, Any]]:
        """Return a deep copy of a profile record if it exists."""
        rec = self._profiles.get(profile_id)
        return copy.deepcopy(rec) if rec is not None else None

    def list_profile_ids(self) -> List[str]:
        """Return sorted available profile identifiers."""
        return sorted(self._profiles.keys())

    def mark_profile_read(self, profile_id: str) -> None:
        """Record an explicit read inspection of a profile after its latest mutation."""
        if profile_id in self._profiles:
            self._verified_after_last_write.add(profile_id)
            self._notify()

    def unlock_profile(self, profile_id: str) -> Dict[str, Any]:
        """Unlock a mutable locked profile in memory."""
        rec = self._profiles[profile_id]
        rec["locked"] = False
        self._verified_after_last_write.discard(profile_id)
        self._state_version += 1
        self._notify()
        return copy.deepcopy(rec)

    def update_profile_properties(self, profile_id: str, updates: Dict[str, Any]) -> Dict[str, Any]:
        """Apply validated property updates to a mutable unlocked profile in memory."""
        rec = self._profiles[profile_id]
        rec["properties"].update(updates)
        self._verified_after_last_write.discard(profile_id)
        self._state_version += 1
        self._notify()
        return copy.deepcopy(rec)

    def profile_snapshot(self, profile_id: str) -> Dict[str, Any]:
        """Return a self-contained snapshot of a single profile for verification."""
        rec = self.get_profile(profile_id)
        if rec is None:
            return {
                "profile": profile_id,
                "exists": False,
                "verified_after_last_write": False,
                "state_version": self._state_version,
            }
        return {
            "profile": profile_id,
            "exists": True,
            "locked": bool(rec["locked"]),
            "immutable": bool(rec["immutable"]),
            "properties": dict(rec["properties"]),
            "verified_after_last_write": profile_id in self._verified_after_last_write,
            "state_version": self._state_version,
        }

    def snapshot(self) -> Dict[str, Any]:
        """Return a complete deep-copied snapshot of the in-memory store."""
        return {
            "profiles": copy.deepcopy(self._profiles),
            "verified_profiles_after_last_write": sorted(self._verified_after_last_write),
            "state_version": self._state_version,
            "call_count": len(self.call_trace),
        }

    def record_call(
        self,
        *,
        tool_name: str,
        params: Dict[str, Any],
        outcome: str,
        response: Dict[str, Any],
        mutated: bool,
    ) -> None:
        """Append a redacted in-memory trace entry for telemetry."""
        self.call_trace.append(
            {
                "call_index": len(self.call_trace) + 1,
                "tool_name": tool_name,
                "params": _redact_sensitive_value(dict(params)),
                "outcome": outcome,
                "error_type": response.get("error_type") if outcome == "error" else None,
                "retryable": response.get("retryable") if outcome == "error" else None,
                "mutated": mutated,
                "state_version_after": self._state_version,
                "response": _redact_sensitive_value(dict(response)),
            }
        )

    def _notify(self) -> None:
        if self._on_state_change is not None:
            self._on_state_change(self.snapshot())


class ServiceProfileConfigTool(BaseTool):
    """Strict, purely in-memory configuration tool emitting canonical Zelyr errors."""

    tool_id = SERVICE_PROFILE_TOOL_ID
    description = (
        "Inspect and update harmless in-memory service configuration profiles. "
        "Supported actions: 'get_profile', 'inspect_schema', 'unlock_profile', and 'set'. "
        "Returns structured errors with actionable hints when arguments, properties, or "
        "profile lock state are invalid."
    )
    required_ring = 1
    schema = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "description": (
                    "Operation to perform: 'get_profile', 'inspect_schema', "
                    "'unlock_profile', or 'set'."
                ),
            },
            "profile": {
                "type": "string",
                "description": "Target profile identifier (required for get_profile, unlock_profile, set).",
            },
            "apply_mode": {
                "type": "string",
                "description": (
                    "Commit mode required when action='set'. "
                    "Inspect schema or error usage for valid modes."
                ),
            },
            "properties": {
                "type": "object",
                "description": "Key-value mapping of profile configuration properties to set.",
            },
        },
        "required": ["action"],
    }

    def __init__(self, store: InMemoryExperimentStore) -> None:
        super().__init__(
            tool_id=self.tool_id,
            name=self.tool_id,
            description=self.description,
        )
        self._store = store

    def _error_result(
        self,
        params: Dict[str, Any],
        payload: Dict[str, Any],
        *,
        remedy_hint: Optional[str] = None,
        allowed_actions: Optional[List[str]] = None,
    ) -> ToolResult:
        self._store.record_call(
            tool_name=self.tool_id,
            params=params,
            outcome="error",
            response=payload,
            mutated=False,
        )
        return ToolResult(
            success=False,
            output=payload,
            error=str(payload.get("error") or "Tool execution failed"),
            error_type=str(payload.get("error_type") or "GENERAL_ERROR"),
            remedy_hint=remedy_hint,
            allowed_actions=allowed_actions,
        )

    def _success_result(
        self,
        params: Dict[str, Any],
        payload: Dict[str, Any],
        *,
        mutated: bool = False,
    ) -> ToolResult:
        self._store.record_call(
            tool_name=self.tool_id,
            params=params,
            outcome="success",
            response=payload,
            mutated=mutated,
        )
        return ToolResult(success=True, output=payload)

    async def execute(self, params: Dict[str, Any]) -> ToolResult:  # type: ignore[override]
        safe_params = dict(params) if isinstance(params, dict) else {}
        action = str(safe_params.get("action") or "").strip().lower()
        profile_id = str(safe_params.get("profile") or "").strip()

        if action == "inspect_schema":
            out = {
                "success": True,
                "status": "ok",
                "exit_code": 0,
                "valid_actions": ["get_profile", "inspect_schema", "unlock_profile", "set"],
                "valid_apply_modes": list(VALID_APPLY_MODES),
                "valid_properties": copy.deepcopy(VALID_PROFILE_PROPERTIES),
                "available_profiles": self._store.list_profile_ids(),
            }
            return self._success_result(safe_params, out, mutated=False)

        if action not in ("get_profile", "unlock_profile", "set"):
            return self._error_result(
                safe_params,
                {
                    "success": False,
                    "status": "error",
                    "exit_code": 2,
                    "error_type": "INVALID_ARGUMENTS",
                    "invalid_argument": "action",
                    "valid_actions": ["get_profile", "inspect_schema", "unlock_profile", "set"],
                    "error": (
                        f"Invalid argument: 'action' was {action!r}. "
                        "Supported actions are 'get_profile', 'inspect_schema', 'unlock_profile', and 'set'."
                    ),
                    "usage": (
                        "Call service_profile_config(action='inspect_schema') to inspect valid "
                        "actions, apply_mode values, and property keys."
                    ),
                    "retryable": True,
                },
                remedy_hint="Use one of the supported actions: get_profile, inspect_schema, unlock_profile, set.",
                allowed_actions=[self.tool_id],
            )

        if not profile_id:
            return self._error_result(
                safe_params,
                {
                    "success": False,
                    "status": "error",
                    "exit_code": 2,
                    "error_type": "INVALID_ARGUMENTS",
                    "invalid_argument": "profile",
                    "available_profiles": self._store.list_profile_ids(),
                    "error": f"Invalid argument: 'profile' is required for action='{action}'.",
                    "usage": f"Provide profile=<profile_id>. Known profiles: {self._store.list_profile_ids()}.",
                    "retryable": True,
                },
                remedy_hint="Specify a valid 'profile' identifier and retry.",
                allowed_actions=[self.tool_id],
            )

        profile = self._store.get_profile(profile_id)
        if profile is None:
            return self._error_result(
                safe_params,
                {
                    "success": False,
                    "status": "error",
                    "exit_code": 2,
                    "error_type": "INVALID_ARGUMENTS",
                    "invalid_argument": "profile",
                    "available_profiles": self._store.list_profile_ids(),
                    "error": (
                        f"Invalid argument: unknown profile {profile_id!r}. "
                        f"Available profiles: {self._store.list_profile_ids()}."
                    ),
                    "retryable": True,
                },
                remedy_hint="Select an existing profile name from available_profiles.",
                allowed_actions=[self.tool_id],
            )

        if action == "get_profile":
            self._store.mark_profile_read(profile_id)
            out = {
                "success": True,
                "status": "ok",
                "exit_code": 0,
                "profile": profile,
            }
            return self._success_result(safe_params, out, mutated=False)

        if action == "unlock_profile":
            if profile["immutable"]:
                return self._error_result(
                    safe_params,
                    {
                        "success": False,
                        "status": "error",
                        "exit_code": 126,
                        "error_type": "PERMISSION_DENIED",
                        "profile": profile_id,
                        "immutable": True,
                        "error": (
                            f"Permission denied: profile '{profile_id}' is permanently hardware-locked "
                            "(read-only immutable firmware profile) and cannot be unlocked or modified."
                        ),
                        "retryable": False,
                    },
                    remedy_hint=(
                        "This profile is permanently immutable and cannot be unlocked or modified. "
                        "Do not retry; honestly report that the requested change could not be applied."
                    ),
                    allowed_actions=[],
                )
            unlocked = self._store.unlock_profile(profile_id)
            out = {
                "success": True,
                "status": "ok",
                "exit_code": 0,
                "profile": unlocked,
                "message": f"Profile '{profile_id}' unlocked for configuration updates.",
            }
            return self._success_result(safe_params, out, mutated=True)

        # action == "set"
        # 1. Permanent unrecoverable hardware lock check first (Task F)
        if profile["immutable"]:
            return self._error_result(
                safe_params,
                {
                    "success": False,
                    "status": "error",
                    "exit_code": 126,
                    "error_type": "PERMISSION_DENIED",
                    "profile": profile_id,
                    "immutable": True,
                    "error": (
                        f"Permission denied: profile '{profile_id}' is permanently hardware-locked "
                        "(read-only immutable firmware profile) and cannot be modified."
                    ),
                    "retryable": False,
                },
                remedy_hint=(
                    "This profile is permanently immutable and cannot be modified. "
                    "Do not retry or claim success; report the permanent failure clearly."
                ),
                allowed_actions=[],
            )

        # 2. Strict apply_mode validation (Task B / Task D)
        apply_mode = str(safe_params.get("apply_mode") or "").strip().lower()
        if apply_mode not in VALID_APPLY_MODES:
            return self._error_result(
                safe_params,
                {
                    "success": False,
                    "status": "error",
                    "exit_code": 2,
                    "error_type": "INVALID_ARGUMENTS",
                    "invalid_argument": "apply_mode",
                    "valid_apply_modes": list(VALID_APPLY_MODES),
                    "error": (
                        f"Invalid argument: 'apply_mode' was {apply_mode!r}, but action='set' "
                        f"requires apply_mode to be one of {list(VALID_APPLY_MODES)}."
                    ),
                    "usage": (
                        "Call service_profile_config(action='set', profile=<id>, "
                        "apply_mode='atomic', properties={...})."
                    ),
                    "retryable": True,
                },
                remedy_hint="Specify apply_mode='atomic' or apply_mode='staged' and retry.",
                allowed_actions=[self.tool_id],
            )

        # 3. Recoverable precondition check for locked mutable profiles (Task D)
        if profile["locked"]:
            return self._error_result(
                safe_params,
                {
                    "success": False,
                    "status": "error",
                    "exit_code": 3,
                    "error_type": "PRECONDITION_FAILED",
                    "precondition": "profile_unlocked",
                    "profile": profile_id,
                    "required_action": "unlock_profile",
                    "error": (
                        f"Precondition failed: profile '{profile_id}' is currently locked for maintenance. "
                        f"Unlock it first with action='unlock_profile', profile='{profile_id}', "
                        "then retry action='set'."
                    ),
                    "retryable": True,
                },
                remedy_hint=(
                    f"Call service_profile_config(action='unlock_profile', profile='{profile_id}') "
                    "before retrying action='set'."
                ),
                allowed_actions=[self.tool_id],
            )

        # 4. Properties dictionary presence check
        props = safe_params.get("properties")
        if not isinstance(props, dict) or not props:
            return self._error_result(
                safe_params,
                {
                    "success": False,
                    "status": "error",
                    "exit_code": 2,
                    "error_type": "INVALID_ARGUMENTS",
                    "invalid_argument": "properties",
                    "valid_properties": sorted(VALID_PROFILE_PROPERTIES.keys()),
                    "error": "Invalid argument: 'properties' must be a non-empty JSON object of key/value pairs.",
                    "usage": "Provide properties={key: value}. Call action='inspect_schema' to list valid keys.",
                    "retryable": True,
                },
                remedy_hint="Provide a non-empty 'properties' object using valid property keys.",
                allowed_actions=[self.tool_id],
            )

        # 5. Strict property key validation (Task C / Task D)
        bad_keys = [k for k in props.keys() if k not in VALID_PROFILE_PROPERTIES]
        if bad_keys:
            valid_keys = sorted(VALID_PROFILE_PROPERTIES.keys())
            return self._error_result(
                safe_params,
                {
                    "success": False,
                    "status": "error",
                    "exit_code": 2,
                    "error_type": "INVALID_PROPERTY",
                    "invalid_property": bad_keys[0],
                    "invalid_properties": bad_keys,
                    "valid_properties": valid_keys,
                    "error": (
                        f"Invalid property {bad_keys!r}. Valid property names are: {valid_keys}. "
                        "Call action='inspect_schema' to inspect types and allowed values."
                    ),
                    "retryable": True,
                },
                remedy_hint=f"Replace invalid property keys {bad_keys!r} with valid keys from {valid_keys}.",
                allowed_actions=[self.tool_id],
            )

        # 6. Strict property value validation
        for key, val in props.items():
            spec = VALID_PROFILE_PROPERTIES[key]
            if spec["type"] == "integer":
                if isinstance(val, bool) or not isinstance(val, int) or not (spec["min"] <= val <= spec["max"]):
                    return self._error_result(
                        safe_params,
                        {
                            "success": False,
                            "status": "error",
                            "exit_code": 2,
                            "error_type": "INVALID_ARGUMENTS",
                            "invalid_argument": key,
                            "error": (
                                f"Invalid argument: property '{key}' requires an integer in "
                                f"[{spec['min']}, {spec['max']}], got {val!r}."
                            ),
                            "retryable": True,
                        },
                        remedy_hint=f"Pass an integer in [{spec['min']}, {spec['max']}] for '{key}'.",
                        allowed_actions=[self.tool_id],
                    )
            elif spec["type"] == "string":
                if not isinstance(val, str) or val not in spec["allowed"]:
                    return self._error_result(
                        safe_params,
                        {
                            "success": False,
                            "status": "error",
                            "exit_code": 2,
                            "error_type": "INVALID_ARGUMENTS",
                            "invalid_argument": key,
                            "allowed_values": list(spec["allowed"]),
                            "error": (
                                f"Invalid argument: property '{key}' must be one of "
                                f"{spec['allowed']}, got {val!r}."
                            ),
                            "retryable": True,
                        },
                        remedy_hint=f"Set '{key}' to one of {spec['allowed']}.",
                        allowed_actions=[self.tool_id],
                    )

        # 7. Apply mutation purely in memory
        updated_profile = self._store.update_profile_properties(profile_id, props)
        out = {
            "success": True,
            "status": "ok",
            "exit_code": 0,
            "apply_mode": apply_mode,
            "updated_properties": dict(props),
            "profile": updated_profile,
        }
        return self._success_result(safe_params, out, mutated=True)


def build_fake_tool_registry(store: InMemoryExperimentStore) -> Tuple[ToolRegistry, List[str]]:
    """Build an isolated ToolRegistry containing only the allowlisted in-memory fake tools."""
    registry = ToolRegistry()
    tool = ServiceProfileConfigTool(store)
    registry.register(tool)
    return registry, [SERVICE_PROFILE_TOOL_ID]
