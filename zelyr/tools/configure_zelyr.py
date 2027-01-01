"""Ultra-compact, weak-model-friendly tool for event wiring and safe settings."""

from __future__ import annotations

from typing import Any, Dict

from zelyr.engine import wiring
from zelyr.tools.core import BaseTool, ToolResult

TOOL_SCHEMA: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "configure_zelyr",
        "description": (
            "Wire any app event to any action or edit non-security settings. "
            "Events: ui.send.clicked, task.completed, task.failed, message.received (or custom). "
            "Actions: play_sound, notify, log, set_setting. "
            "Security/privacy/permission/token settings are immutable."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "op": {
                    "type": "string",
                    "enum": [
                        "wire",
                        "unwire",
                        "list_wires",
                        "emit",
                        "get_setting",
                        "set_setting",
                        "list_settings",
                    ],
                    "description": "Operation to perform.",
                },
                "event": {"type": "string", "description": "Event name (e.g. ui.send.clicked)."},
                "action": {"type": "string", "description": "Action name (play_sound, notify, log, set_setting)."},
                "value": {"type": "string", "description": "Sound file path, message text, or setting value."},
                "key": {"type": "string", "description": "Setting key name (for get_setting/set_setting)."},
                "id": {"type": "string", "description": "Rule ID (for unwire)."},
            },
            "required": ["op"],
        },
    },
}


class ConfigureZelyrTool(BaseTool):
    """Minimal self-customization tool for declarative wiring and safe settings."""

    def __init__(self) -> None:
        super().__init__(
            tool_id="configure_zelyr",
            name="configure_zelyr",
            description=TOOL_SCHEMA["function"]["description"],
            tier=1,
        )

    def get_schema(self) -> Dict[str, Any]:
        return TOOL_SCHEMA

    async def execute(self, **kwargs: Any) -> ToolResult:
        op = str(kwargs.get("op") or "").strip().lower()
        event = str(kwargs.get("event") or "").strip()
        action = str(kwargs.get("action") or "").strip()
        value = kwargs.get("value")
        key = str(kwargs.get("key") or "").strip()
        rule_id = str(kwargs.get("id") or "").strip()

        if op == "wire":
            res = wiring.add_rule(event=event, action=action, value="" if value is None else str(value), rule_id=rule_id or None)
            return ToolResult(bool(res.get("ok")), output=res if res.get("ok") else None, error=None if res.get("ok") else res.get("error"))
        if op == "unwire":
            res = wiring.remove_rule(rule_id)
            return ToolResult(bool(res.get("ok")), output=res if res.get("ok") else None, error=None if res.get("ok") else res.get("error"))
        if op == "list_wires":
            return ToolResult(True, output={"rules": wiring.list_rules(event=event or None), "known_events": list(wiring.KNOWN_EVENTS), "actions": list(wiring.SUPPORTED_ACTIONS)})
        if op == "emit":
            if not event:
                return ToolResult(False, error='Missing event. Example: {"op": "emit", "event": "ui.send.clicked"}')
            res = wiring.emit(event)
            return ToolResult(True, output=res)
        if op == "get_setting":
            res = wiring.get_setting(key)
            return ToolResult(bool(res.get("ok")), output=res if res.get("ok") else None, error=None if res.get("ok") else res.get("error"))
        if op == "set_setting":
            res = wiring.set_setting(key, value)
            return ToolResult(bool(res.get("ok")), output=res if res.get("ok") else None, error=None if res.get("ok") else res.get("error"))
        if op == "list_settings":
            return ToolResult(True, output={"settings": wiring.list_settings()})

        return ToolResult(
            False,
            error=(
                f"Unsupported op {op!r}. Use wire, unwire, list_wires, emit, get_setting, set_setting, or list_settings. "
                'Example: {"op": "wire", "event": "ui.send.clicked", "action": "play_sound", "value": "/path/to/sound.wav"}'
            ),
        )
