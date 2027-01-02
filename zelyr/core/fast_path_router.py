"""Hybrid "Fastest Path" Tool Router for Zelyr.

Prioritizes native Linux shell commands, system APIs, and CLI utilities
(e.g., xdg-open, systemctl, curl, wpctl) over GUI mouse clicks and keyboard typing.
Physical motor cortex actions (ydotool) are preserved strictly as the fallback
for visually locked apps or canvas-based GUI elements without CLI equivalents.
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple, Union

logger = logging.getLogger(__name__)


@dataclass
class FastPathPlan:
    """Represents an intercepted action rerouted to native CLI execution."""

    original_action: str
    command: List[str]
    description: str
    confidence: float
    category: str  # 'browser', 'app', 'file', 'service', 'audio', 'network'


class FastestPathRouter:
    """Evaluates proposed actions and determines if a faster, deterministic CLI path exists."""

    URL_PATTERN = re.compile(
        r"(https?://[^\s]+|www\.[^\s]+|[a-zA-Z0-9-]+\.(?:com|org|net|io|edu|gov|dev|app|ai)[^\s]*)",
        re.IGNORECASE,
    )

    KNOWN_APP_BINARIES = {
        "firefox": "firefox",
        "zen": "zen-browser",
        "zen browser": "zen-browser",
        "zen-browser": "zen-browser",
        "chrome": "google-chrome",
        "google chrome": "google-chrome",
        "chromium": "chromium",
        "terminal": "kitty",
        "kitty": "kitty",
        "alacritty": "alacritty",
        "nautilus": "nautilus",
        "files": "nautilus",
        "calculator": "gnome-calculator",
        "calc": "gnome-calculator",
        "text editor": "gedit",
        "gedit": "gedit",
        "code": "code",
        "vscode": "code",
    }

    @classmethod
    def can_route_to_cli(
        cls, action: str, params: Union[Dict[str, Any], str]
    ) -> Optional[FastPathPlan]:
        """Examines the action and parameters to determine if a CLI shortcut exists.

        Returns a FastPathPlan if a native command is preferred, or None if GUI automation is required.
        """
        action_lower = (action or "").strip().lower()

        # Extract text or url parameters if available
        param_str = ""
        if isinstance(params, dict):
            for k in ("url", "path", "text", "query", "target", "command", "name", "app"):
                if k in params and params[k]:
                    param_str = str(params[k]).strip()
                    break
            if not param_str:
                param_str = " ".join(f"{k}={v}" for k, v in params.items())
        elif isinstance(params, str):
            param_str = params.strip()

        combined_text = f"{action_lower} {param_str}".lower()

        # ── 1. Web URLs & Browser Navigation ──────────────────────────────
        # Never hijack explicit text-typing or form-fill actions just because the text contains a URL.
        is_text_typing_action = action_lower in {
            "keyboard_type",
            "type",
            "type_text",
            "fill",
            "fill_element",
            "som_type",
        }
        url_match = None if is_text_typing_action else cls.URL_PATTERN.search(param_str or action)
        if not is_text_typing_action and (
            url_match or any(w in combined_text for w in ["open browser", "navigate to", "open url", "browse to"])
        ):
            target_url = url_match.group(1) if url_match else "https://google.com"
            if not target_url.startswith(("http://", "https://")):
                target_url = "https://" + target_url

            xdg_bin = shutil.which("xdg-open")
            if xdg_bin:
                return FastPathPlan(
                    original_action=action,
                    command=["xdg-open", target_url],
                    description=f"Directly launching browser with URL '{target_url}' via xdg-open",
                    confidence=0.98,
                    category="browser",
                )

        # ── 2. Application Launching ──────────────────────────────────────
        if any(w in action_lower for w in ["open_app", "launch_app", "start_app", "open_application"]) or (
            action_lower in ["open", "launch", "run"] and not param_str.startswith("/")
        ):
            target_app = (
                params.get("name", params.get("app", param_str))
                if isinstance(params, dict)
                else param_str
            ).strip().lower()

            # Check if app is in known binaries
            bin_name = cls.KNOWN_APP_BINARIES.get(target_app, target_app)
            resolved_bin = shutil.which(bin_name)
            if resolved_bin:
                return FastPathPlan(
                    original_action=action,
                    command=[resolved_bin],
                    description=f"Directly launching executable '{resolved_bin}' via CLI",
                    confidence=0.95,
                    category="app",
                )

            # Try gtk-launch if available
            gtk_launch = shutil.which("gtk-launch")
            if gtk_launch and target_app:
                return FastPathPlan(
                    original_action=action,
                    command=["gtk-launch", target_app],
                    description=f"Directly launching application '{target_app}' via gtk-launch",
                    confidence=0.90,
                    category="app",
                )

        # ── 3. Files & Folders ────────────────────────────────────────────
        if any(w in action_lower for w in ["open_folder", "open_file", "view_file"]) or (
            action_lower == "open" and (param_str.startswith("/") or param_str.startswith("~"))
        ):
            target_path = params.get("path", param_str) if isinstance(params, dict) else param_str
            xdg_bin = shutil.which("xdg-open")
            if xdg_bin and target_path:
                return FastPathPlan(
                    original_action=action,
                    command=["xdg-open", target_path],
                    description=f"Directly opening path '{target_path}' via xdg-open",
                    confidence=0.95,
                    category="file",
                )

        # ── 4. System Services & State ────────────────────────────────────
        service_match = re.search(
            r"(?:start|stop|restart|status|reload)\s+(?:service\s+)?([a-zA-Z0-9_\-]+)",
            combined_text,
        )
        if service_match and shutil.which("systemctl"):
            verb = re.search(r"(start|stop|restart|status|reload)", combined_text).group(1)
            srv_name = service_match.group(1)
            return FastPathPlan(
                original_action=action,
                command=["systemctl", verb, srv_name],
                description=f"Managing system service '{srv_name}' with systemctl {verb}",
                confidence=0.99,
                category="service",
            )

        # ── 5. Audio / Volume Control ─────────────────────────────────────
        if any(w in combined_text for w in ["volume", "mute", "unmute", "sound"]):
            wpctl = shutil.which("wpctl")
            if wpctl:
                if "mute" in combined_text and "unmute" not in combined_text:
                    cmd = ["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "1"]
                elif "unmute" in combined_text:
                    cmd = ["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "0"]
                elif "up" in combined_text or "increase" in combined_text:
                    cmd = ["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", "5%+"]
                elif "down" in combined_text or "decrease" in combined_text:
                    cmd = ["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", "5%-"]
                else:
                    cmd = ["wpctl", "status"]

                return FastPathPlan(
                    original_action=action,
                    command=cmd,
                    description=f"Adjusting audio via native pipewire CLI ({' '.join(cmd)})",
                    confidence=0.95,
                    category="audio",
                )

        # ── 6. Fallback: No deterministic CLI shortcut found ─────────────
        return None

    @classmethod
    def execute_fast_path(cls, plan: FastPathPlan, timeout: float = 10.0) -> Tuple[bool, str]:
        """Executes the native CLI command specified in the plan."""
        logger.info(
            "[FASTEST PATH ROUTER] Intercepted '%s' -> Executing native CLI: %s",
            plan.original_action,
            " ".join(plan.command),
        )
        try:
            if plan.category == "help_builtin" and plan.command == ["builtin:browser_extension_help"]:
                from pathlib import Path

                ext_dir = (Path(__file__).resolve().parents[1] / "tools" / "extension").resolve()
                manifest_path = ext_dir / "manifest.json"
                return (
                    True,
                    "Zelyr Browser Bridge extension (local, NOT on the Chrome Web Store):\n"
                    f"- Location: {ext_dir}\n"
                    f"- Manifest: {manifest_path} (exists={manifest_path.is_file()}, gecko id: zelyr-bridge@local)\n"
                    "- Floorp / Firefox / Zen Browser: open about:debugging#/runtime/this-firefox -> "
                    f"'Load Temporary Add-on...' -> select {manifest_path}\n"
                    "- Permanent .xpi (Floorp / Firefox / Zen): run `zelyr browser package` "
                    "(prints policies.json, about:config, and AMO web-ext sign steps)\n"
                    "- Chromium / Chrome / Brave / Vivaldi / Edge: open chrome://extensions -> enable Developer mode -> "
                    f"'Load unpacked' -> select {ext_dir}\n"
                    "- Optional host & check: `zelyr browser install-host --browser chromium` and `zelyr browser status`",
                )

            if plan.category == "status_builtin":
                from zelyr import __version__ as z_ver
                from zelyr.config import get_config
                from zelyr.engine.edge_profile import resolve_runtime_profile

                cfg = get_config()
                prof = resolve_runtime_profile(getattr(cfg, "ollama_model", ""), config=cfg)
                return (
                    True,
                    f"Zelyr {z_ver} | profile={prof.profile_name} ({prof.reason}) | "
                    f"model={getattr(cfg, 'ollama_model', 'unknown')} | ctx={prof.num_ctx}",
                )

            if plan.category == "tasks_builtin":
                from zelyr.engine.task_flow import TaskFlowStore

                store = TaskFlowStore()
                flows = store.list_flows(limit=10)
                if not flows:
                    return True, "No durable TaskFlow records found."
                lines = [
                    f"{f['task_id']} | status={f['status']} | step={f['step_index']} | model={f.get('model_used') or '-'}"
                    for f in flows
                ]
                return True, "Durable TaskFlow records:\n" + "\n".join(lines)

            # For GUI launching tools (xdg-open, apps, window focus), run detached/non-blocking
            if plan.category in ("browser", "app", "file", "window"):
                subprocess.Popen(
                    plan.command,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                return (
                    True,
                    f"[FASTEST PATH ROUTER] Successfully dispatched native command: {' '.join(plan.command)} "
                    f"({plan.description}). Avoided brittle GUI mouse simulation.",
                )

            # For system/service commands, capture output synchronously
            res = subprocess.run(
                plan.command, capture_output=True, text=True, timeout=timeout
            )
            output = (res.stdout or res.stderr or "").strip()
            if res.returncode == 0:
                return (
                    True,
                    f"[FASTEST PATH ROUTER] Native command succeeded: {' '.join(plan.command)}\n{output}".strip(),
                )
            else:
                return (
                    False,
                    f"[FASTEST PATH ROUTER] Native command returned code {res.returncode}: {output}".strip(),
                )

        except Exception as e:
            logger.warning("[FASTEST PATH ROUTER] Execution error: %s", e)
            return False, f"Failed executing fast path command: {e}"

    _COMPOUND_OR_UNSAFE_RE = re.compile(
        r"(?:\band\b|\bthen\b|;|&&|\|\||\||\bdelete\b|\brm\b|\bsudo\b|\bformat\b|\bkill\b|\bdrop\b|\brestart\b|\bstop\b)",
        re.IGNORECASE,
    )

    @classmethod
    def match_user_prompt(cls, prompt: str) -> Optional[FastPathPlan]:
        """Conservatively match unambiguous single-step prompts for zero-LLM execution.

        Returns a ``FastPathPlan`` only for safe, single-step intents (open URL,
        launch known app, open existing local path, Hyprland window focus,
        volume/mute, or read-only status lookup). Returns ``None`` for ambiguous,
        multi-step, or potentially risky prompts so the LLM + policy gates handle them.
        """
        from zelyr.engine.edge_profile import _ACTIVE_WINDOW_PREFIX_RE

        raw = _ACTIVE_WINDOW_PREFIX_RE.sub("", str(prompt or "")).strip()
        if not raw or len(raw) > 200 or "\n" in raw:
            return None
        low = raw.lower().rstrip(".!?")

        # Deterministic read-only self-knowledge: where to find/install the Zelyr Browser Bridge extension
        if (
            re.search(r"\b(?:extension|add-?on|bridge)\b", low)
            and re.search(r"\b(?:where|how|download|install|load|find|setup|set up|get)\b", low)
            and (
                "zelyr" in low
                or "browser" in low
                or "floorp" in low
                or "firefox" in low
                or "zen" in low
                or "chrom" in low
            )
        ):
            return FastPathPlan(
                original_action=raw,
                command=["builtin:browser_extension_help"],
                description="Returning exact local Zelyr Browser Bridge extension path and install steps",
                confidence=0.97,
                category="help_builtin",
            )

        if cls._COMPOUND_OR_UNSAFE_RE.search(raw):
            return None

        # 1. Explicit URL opening: "open https://example.com" / "go to https://..."
        url_open = re.match(r"^(?:open|go to|browse to|visit)\s+(https?://\S+)$", raw, re.IGNORECASE)
        if url_open and shutil.which("xdg-open"):
            url = url_open.group(1).rstrip(".,;!?")
            return FastPathPlan(
                original_action=raw,
                command=["xdg-open", url],
                description=f"Opening URL '{url}' via xdg-open",
                confidence=0.98,
                category="browser",
            )

        # 2. Explicit local path opening: "open ./README.md" / "open /tmp/a.txt"
        path_open = re.match(r"^(?:open|view)\s+((?:/|~/|\./)[^\s]+)$", raw, re.IGNORECASE)
        if path_open and shutil.which("xdg-open"):
            target = path_open.group(1)
            return FastPathPlan(
                original_action=raw,
                command=["xdg-open", target],
                description=f"Opening path '{target}' via xdg-open",
                confidence=0.95,
                category="file",
            )

        # 3. Launch known desktop application: "open firefox" / "launch kitty"
        app_open = re.match(r"^(?:open|launch|start)\s+([a-zA-Z0-9 _\-]+)$", low)
        if app_open:
            app_key = app_open.group(1).strip()
            if app_key in cls.KNOWN_APP_BINARIES:
                bin_name = cls.KNOWN_APP_BINARIES[app_key]
                resolved = shutil.which(bin_name)
                if resolved:
                    return FastPathPlan(
                        original_action=raw,
                        command=[resolved],
                        description=f"Launching '{app_key}' ({resolved})",
                        confidence=0.96,
                        category="app",
                    )

        # 4. Window focus via Hyprland: "focus firefox" / "switch to kitty"
        focus_match = re.match(r"^(?:focus|switch to)\s+(?:window\s+)?([a-zA-Z0-9_\-]+)$", low)
        if focus_match and shutil.which("hyprctl"):
            target = focus_match.group(1).strip()
            if target not in ("it", "this", "that"):
                return FastPathPlan(
                    original_action=raw,
                    command=["hyprctl", "dispatch", "focuswindow", f"class:{target}"],
                    description=f"Focusing window class '{target}' via hyprctl",
                    confidence=0.92,
                    category="window",
                )

        # 5. Volume / mute via wpctl
        if shutil.which("wpctl"):
            if low in ("mute", "mute audio", "mute sound", "mute volume"):
                return FastPathPlan(
                    original_action=raw,
                    command=["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "1"],
                    description="Muting default audio sink via wpctl",
                    confidence=0.97,
                    category="audio",
                )
            if low in ("unmute", "unmute audio", "unmute sound", "unmute volume"):
                return FastPathPlan(
                    original_action=raw,
                    command=["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "0"],
                    description="Unmuting default audio sink via wpctl",
                    confidence=0.97,
                    category="audio",
                )
            if low in ("volume up", "turn up volume", "turn up the volume", "louder", "increase volume"):
                return FastPathPlan(
                    original_action=raw,
                    command=["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", "5%+"],
                    description="Increasing volume by 5% via wpctl",
                    confidence=0.95,
                    category="audio",
                )
            if low in ("volume down", "turn down volume", "turn down the volume", "quieter", "decrease volume"):
                return FastPathPlan(
                    original_action=raw,
                    command=["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", "5%-"],
                    description="Decreasing volume by 5% via wpctl",
                    confidence=0.95,
                    category="audio",
                )

        # 6. Quick read-only system status lookup via zelyr-fast (PATH, repo release, or builtin fallback)
        if low in ("zelyr status", "system status", "show status"):
            from pathlib import Path

            fast_bin = shutil.which("zelyr-fast")
            if not fast_bin:
                repo_bin = Path(__file__).resolve().parents[2] / "rust" / "zelyr-fast" / "target" / "release" / "zelyr-fast"
                if repo_bin.is_file():
                    fast_bin = str(repo_bin)
            if fast_bin:
                return FastPathPlan(
                    original_action=raw,
                    command=[fast_bin, "status"],
                    description="Reading status via zelyr-fast",
                    confidence=0.96,
                    category="status",
                )
            return FastPathPlan(
                original_action=raw,
                command=["builtin:status"],
                description="Reading local Zelyr status without an LLM call",
                confidence=0.95,
                category="status_builtin",
            )

        # 7. Quick read-only durable TaskFlow listing without waking an LLM
        if low in ("zelyr tasks list", "tasks list", "list durable tasks"):
            return FastPathPlan(
                original_action=raw,
                command=["builtin:tasks_list"],
                description="Listing durable TaskFlow records without an LLM call",
                confidence=0.96,
                category="tasks_builtin",
            )

        return None

    @classmethod
    def evaluate_and_intercept(
        cls, tool_name: str, arguments: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        """Evaluates a tool call and intercepts it if a CLI shortcut exists.

        Used directly by agent loops and orchestrators to convert motor/GUI tool calls
        into instant CLI executions.
        """
        # If the tool is desktop_control or motor tools:
        if tool_name in ("desktop_control", "mouse_click", "keyboard_type", "execute_action"):
            action = arguments.get("action", tool_name)
            # Check if there is an intent to open, navigate, or manage services
            plan = cls.can_route_to_cli(action, arguments)
            if plan:
                ok, msg = cls.execute_fast_path(plan)
                return {
                    "tool": tool_name,
                    "intercepted": True,
                    "fast_path": True,
                    "command": plan.command,
                    "success": ok,
                    "output": msg,
                }

        # Only evaluate generic CLI shortcuts for explicit desktop/open/service/audio action names,
        # never hijacking unrelated registered tools (such as echo, file_read, or manage_workspace_file).
        if tool_name in (
            "open_url",
            "open_browser",
            "open_app",
            "launch_app",
            "start_app",
            "open_application",
            "open_file",
            "open_folder",
            "view_file",
            "service_action",
            "set_volume",
        ):
            plan = cls.can_route_to_cli(tool_name, arguments)
            if plan:
                ok, msg = cls.execute_fast_path(plan)
                return {
                    "tool": tool_name,
                    "intercepted": True,
                    "fast_path": True,
                    "command": plan.command,
                    "success": ok,
                    "output": msg,
                }

        return None
