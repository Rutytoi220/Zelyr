"""Zelyr agents module for task execution and delegation."""

from __future__ import annotations

import importlib
from typing import Any

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "BaseAgent": ("zelyr.agents.base", "BaseAgent"),
    "AgentResult": ("zelyr.agents.base", "AgentResult"),
    "SimpleBaseAgent": ("zelyr.agents.simple_base", "SimpleBaseAgent"),
    "EchoAgent": ("zelyr.agents.echo_agent", "EchoAgent"),
    "RegexRouter": ("zelyr.agents.regex_router", "RegexRouter"),
    "OrchestratorAgent": ("zelyr.agents.orchestrator_agent", "OrchestratorAgent"),
    "ShellAgent": ("zelyr.agents.shell_agent", "ShellAgent"),
}

__all__ = list(_LAZY_EXPORTS.keys())


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_path, attr_name = target
    value = getattr(importlib.import_module(module_path), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(list(globals().keys()) + list(_LAZY_EXPORTS.keys()))
