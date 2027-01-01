import os
import sys
import logging
from zelyr.sdk.plugin import tool
from zelyr.tools.input_controller import WaylandInputController

logger = logging.getLogger(__name__)

_controller = None

def _get_ctrl() -> WaylandInputController:
    global _controller
    if _controller is None:
        _controller = WaylandInputController()
    return _controller

def _is_linux() -> bool:
    """Check if the current OS is Linux."""
    return sys.platform.startswith("linux")

def _authorize_os_input(tool_name: str, args: dict) -> tuple[bool, str, object]:
    """Fail-closed ExecutionPolicyEngine check so legacy os_input tools cannot bypass policy."""
    try:
        from zelyr.engine.execution_policy import evaluate_direct_tool_policy
        decision = evaluate_direct_tool_policy(
            tool_name,
            args,
            required_ring=0,
            is_registered=True,
            source_surface="os_input",
        )
        if not decision.allowed:
            return False, decision.reason or f"Policy denied '{tool_name}'.", decision
        return True, "", decision
    except Exception as exc:
        return False, f"Policy evaluation failed closed for '{tool_name}': {exc}", None


def _stale_observation_guard(tool_name: str):
    """Return a JSON STALE_OBSERVATION error string when UI state changed since the last observation."""
    import json

    from zelyr.perception.unified_observer import check_observation_fresh_sync

    try:
        stale = check_observation_fresh_sync()
    except Exception as exc:
        logger.warning("Observation freshness check failed closed for %s: %s", tool_name, exc)
        return json.dumps({
            "success": False,
            "error_type": "STALE_OBSERVATION",
            "error": f"Observation freshness check failed: {exc}",
            "remedy_hint": "Call manage_desktop_window(action='observe') then retry the click.",
        })
    if stale is None:
        return None
    return json.dumps({
        "success": False,
        "error_type": stale.error_type,
        "error": stale.error,
        "remedy_hint": stale.remedy_hint,
        "details": stale.output,
    })


@tool(
    name="move_mouse",
    description="Moves the mouse cursor to the specified absolute (x, y) coordinates on the screen."
)
def move_mouse(x: int, y: int) -> str:
    """Moves the mouse cursor to absolute (x, y)."""
    allowed, reason, _dec = _authorize_os_input("move_mouse", {"x": x, "y": y})
    if not allowed:
        return f"Policy denied move_mouse: {reason}"
    if _is_linux():
        try:
            _get_ctrl().mouse_move(x, y)
            return f"Mouse moved to ({x}, {y}) via ydotool."
        except Exception as e:
            return f"Error executing ydotool mouse_move: {e}"
    else:
        try:
            import pyautogui
            pyautogui.moveTo(x, y)
            return f"Mouse moved to ({x}, {y}) via pyautogui."
        except ImportError:
            return "Error: 'pyautogui' is required on this platform for mouse control. Please install it."
        except Exception as e:
            return f"Error moving mouse: {str(e)}"

@tool(
    name="click_mouse",
    description="Clicks the mouse. button can be 'left', 'right', or 'middle'."
)
def click_mouse(button: str = 'left') -> str:
    """Clicks the mouse."""
    allowed, reason, _dec = _authorize_os_input("click_mouse", {"button": button})
    if not allowed:
        return f"Policy denied click_mouse: {reason}"
    stale_err = _stale_observation_guard("click_mouse")
    if stale_err is not None:
        return stale_err
    if _is_linux():
        try:
            _get_ctrl().mouse_click(button)
            return f"Clicked {button} mouse button via ydotool."
        except Exception as e:
            return f"Error executing ydotool click: {e}"
    else:
        try:
            import pyautogui
            pyautogui.click(button=button)
            return f"Clicked {button} mouse button via pyautogui."
        except ImportError:
            return "Error: 'pyautogui' is required on this platform for mouse control. Please install it."
        except Exception as e:
            return f"Error clicking mouse: {str(e)}"

@tool(
    name="type_text",
    description="Types the given string of text on the keyboard as if it were typed manually."
)
def type_text(text: str) -> str:
    """Types text on the keyboard."""
    allowed, reason, _dec = _authorize_os_input("type_text", {"text": text})
    if not allowed:
        return f"Policy denied type_text: {reason}"
    if _is_linux():
        try:
            _get_ctrl().keyboard_type(text)
            return "Text typed successfully via ydotool."
        except Exception as e:
            return f"Error executing ydotool type: {e}"
    else:
        try:
            import pyautogui
            pyautogui.write(text)
            return "Text typed successfully via pyautogui."
        except ImportError:
            return "Error: 'pyautogui' is required on this platform for keyboard control. Please install it."
        except Exception as e:
            return f"Error typing text: {str(e)}"

@tool(
    name="press_key",
    description="Presses a single key or key combination (e.g., 'enter', 'tab', 'super', 'ctrl+c')."
)
def press_key(key: str) -> str:
    """Presses a key on the keyboard."""
    allowed, reason, _dec = _authorize_os_input("press_key", {"key": key})
    if not allowed:
        return f"Policy denied press_key: {reason}"
    if _is_linux():
        try:
            _get_ctrl().keyboard_press(key)
            return f"Pressed key '{key}' via ydotool."
        except Exception as e:
            return f"Error executing ydotool key press: {e}"
    else:
        try:
            import pyautogui
            pyautogui.press(key)
            return f"Pressed key '{key}' via pyautogui."
        except ImportError:
            return "Error: 'pyautogui' is required on this platform. Please install it."
        except Exception as e:
            return f"Error pressing key: {str(e)}"
