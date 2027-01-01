"""Unified browser + desktop observation and stale-observation guard.

Captures one bounded snapshot of the live UI (Hyprland active window + window list,
active browser tab URL/title + bounded interactive DOM summary, optional screenshot
reference), records it as the "latest observation", and lets coordinate-based pointer
actions verify that the UI has not changed since the model last looked.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional

from zelyr.tools.core import ToolResult

DEFAULT_MAX_AGE_S = 30.0
MAX_WINDOWS = 12
MAX_DOM_CHARS = 1200
BROWSER_PROBE_TIMEOUT_S = 3.0

STALE_OBSERVATION = "STALE_OBSERVATION"
OBSERVE_REMEDY_HINT = (
    "Capture a fresh observation first: call manage_desktop_window(action='observe') "
    "(it also summarizes the active browser tab), then retry the coordinate click."
)

BrowserProbe = Callable[[bool], Awaitable[Optional[Dict[str, Any]]]]


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]


def _window_identity(win: Optional[Dict[str, Any]]) -> str:
    """Stable identity of a window: address when present, else class + title."""
    if not isinstance(win, dict) or not win:
        return ""
    addr = str(win.get("address") or "").strip()
    if addr:
        return addr
    return f"{win.get('class') or ''}|{win.get('title') or ''}"


@dataclass(frozen=True)
class UnifiedObservation:
    """Immutable bounded snapshot of desktop + browser state."""

    observation_id: str
    state_hash: str
    captured_at: float
    active_window: Dict[str, Any]
    windows: List[Dict[str, Any]]
    window_count: int
    tab_url: str = ""
    tab_title: str = ""
    dom_summary: str = ""
    dom_digest: str = ""
    element_count: int = 0
    browser_backend: str = ""
    screenshot_path: str = ""
    notes: List[str] = field(default_factory=list)

    @property
    def active_window_id(self) -> str:
        return _window_identity(self.active_window)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "observation_id": self.observation_id,
            "state_hash": self.state_hash,
            "captured_at": self.captured_at,
            "active_window": self.active_window,
            "windows": self.windows,
            "window_count": self.window_count,
            "browser": {
                "tab_url": self.tab_url,
                "tab_title": self.tab_title,
                "dom_summary": self.dom_summary,
                "dom_digest": self.dom_digest,
                "element_count": self.element_count,
                "backend": self.browser_backend,
            },
            "screenshot_path": self.screenshot_path,
            "notes": list(self.notes),
        }


_lock = threading.Lock()
_latest: Optional[UnifiedObservation] = None
_latest_delta: Optional[Dict[str, Any]] = None


def compute_state_delta(
    before: Optional[UnifiedObservation],
    after: UnifiedObservation,
    *,
    action: str = "",
    action_result: Any = None,
) -> Dict[str, Any]:
    """Compute a compact structured before -> after UI state delta."""
    before_win = dict(before.active_window) if before is not None else {}
    after_win = dict(after.active_window)
    before_url = before.tab_url if before is not None else ""
    before_dom = before.dom_digest if before is not None else ""
    delta: Dict[str, Any] = {
        "action": action or "observe",
        "before": {
            "observation_id": before.observation_id if before is not None else None,
            "active_window": before_win,
            "tab_url": before_url,
            "tab_title": before.tab_title if before is not None else "",
            "dom_digest": before_dom,
        },
        "after": {
            "observation_id": after.observation_id,
            "active_window": after_win,
            "tab_url": after.tab_url,
            "tab_title": after.tab_title,
            "dom_digest": after.dom_digest,
        },
        "changed": {
            "window_changed": _window_identity(before_win) != _window_identity(after_win),
            "url_changed": before_url != after.tab_url,
            "dom_changed": before_dom != after.dom_digest,
        },
    }
    if action_result is not None:
        delta["action_result"] = action_result
    return delta


def get_latest_observation() -> Optional[UnifiedObservation]:
    with _lock:
        return _latest


def get_latest_state_delta() -> Optional[Dict[str, Any]]:
    with _lock:
        return dict(_latest_delta) if _latest_delta is not None else None


def record_state_delta(delta: Dict[str, Any]) -> Dict[str, Any]:
    global _latest_delta
    with _lock:
        _latest_delta = dict(delta)
    return delta


def record_observation(obs: UnifiedObservation, *, action: str = "observe", action_result: Any = None) -> UnifiedObservation:
    global _latest, _latest_delta
    with _lock:
        prev = _latest
        _latest = obs
        _latest_delta = compute_state_delta(prev, obs, action=action, action_result=action_result)
    return obs


def clear_latest_observation() -> None:
    global _latest, _latest_delta
    with _lock:
        _latest = None
        _latest_delta = None


def _max_age_s() -> float:
    raw = os.environ.get("ZELYR_OBSERVATION_MAX_AGE_S")
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_MAX_AGE_S


async def _default_browser_probe(want_dom: bool) -> Optional[Dict[str, Any]]:
    """Best-effort bounded probe of the active browser tab via Native Messaging, WS bridge, then CDP."""
    try:
        from zelyr.tools.browser_native_host import NativeBrowserClient

        nm = NativeBrowserClient()
        if await nm.is_available(timeout=0.5):
            action = "get_page_snapshot" if want_dom else "get_active_tab"
            res = await nm.send_command(action, timeout=BROWSER_PROBE_TIMEOUT_S)
            if isinstance(res, dict) and res.get("success", True) is not False:
                tab = res.get("tab") if isinstance(res.get("tab"), dict) else {}
                summary = res.get("summary") or res.get("snapshot") or ""
                if not isinstance(summary, str):
                    summary = json.dumps(summary, default=str)
                return {
                    "url": str(res.get("url") or tab.get("url") or ""),
                    "title": str(res.get("title") or tab.get("title") or ""),
                    "dom_summary": summary if want_dom else "",
                    "element_count": int(res.get("count") or res.get("element_count") or 0),
                    "backend": "native_messaging",
                }
    except Exception:
        pass

    try:
        from zelyr.tools.browser_extension import get_bridge

        bridge = get_bridge()
        if bridge.is_connected():
            action = "get_page_snapshot" if want_dom else "get_active_tab"
            res = await bridge.send_command(action, timeout=BROWSER_PROBE_TIMEOUT_S)
            if isinstance(res, dict) and res.get("success", True) is not False:
                tab = res.get("tab") if isinstance(res.get("tab"), dict) else {}
                summary = res.get("summary") or res.get("snapshot") or ""
                if not isinstance(summary, str):
                    summary = json.dumps(summary, default=str)
                return {
                    "url": str(res.get("url") or tab.get("url") or ""),
                    "title": str(res.get("title") or tab.get("title") or ""),
                    "dom_summary": summary if want_dom else "",
                    "element_count": int(res.get("element_count") or 0),
                    "backend": "extension",
                }
    except Exception:
        pass

    try:
        from zelyr.engine.browser_cdp import CDPBrowserClient

        cdp = CDPBrowserClient()
        if await cdp.is_available():
            if want_dom:
                snap = await cdp.get_page_snapshot()
                if snap.get("status") == "success":
                    return {
                        "url": str(snap.get("url") or ""),
                        "title": str(snap.get("title") or ""),
                        "dom_summary": str(snap.get("snapshot") or ""),
                        "element_count": int(snap.get("element_count") or 0),
                        "backend": "cdp",
                    }
            tabs = await cdp.list_tabs()
            if tabs:
                return {
                    "url": str(tabs[0].get("url") or ""),
                    "title": str(tabs[0].get("title") or ""),
                    "dom_summary": "",
                    "element_count": 0,
                    "backend": "cdp",
                }
    except Exception:
        pass
    return None


async def _probe_browser(probe: Optional[BrowserProbe], want_dom: bool) -> Optional[Dict[str, Any]]:
    fn = probe or _default_browser_probe
    try:
        return await asyncio.wait_for(fn(want_dom), timeout=BROWSER_PROBE_TIMEOUT_S + 1.0)
    except Exception:
        return None


def _compact_window(c: Dict[str, Any]) -> Dict[str, Any]:
    ws = c.get("workspace", {})
    return {
        "address": c.get("address"),
        "class": c.get("class"),
        "title": str(c.get("title") or "")[:80],
        "workspace": ws.get("name") if isinstance(ws, dict) else ws,
    }


async def _read_desktop(hypr_client: Any) -> tuple[Dict[str, Any], List[Dict[str, Any]], List[str]]:
    notes: List[str] = []
    if hypr_client is None:
        from zelyr.engine.hyprland_ipc import HyprlandIPCClient

        hypr_client = HyprlandIPCClient()
    try:
        if not hypr_client.can_connect():
            return {}, [], ["desktop_unavailable"]
        active = await hypr_client.get_active_window()
        clients = await hypr_client.get_clients()
    except Exception as exc:
        return {}, [], [f"desktop_error:{type(exc).__name__}"]
    active_c = _compact_window(active) if isinstance(active, dict) and active else {}
    wins = [_compact_window(c) for c in (clients or []) if isinstance(c, dict)]
    return active_c, wins, notes


async def capture_unified_observation(
    *,
    include_dom: bool = True,
    screenshot_path: Optional[str] = None,
    hypr_client: Any = None,
    browser_probe: Optional[BrowserProbe] = None,
    record: bool = True,
    now: Optional[float] = None,
) -> UnifiedObservation:
    """Capture a bounded unified snapshot and (by default) record it as the latest observation."""
    active, wins, notes = await _read_desktop(hypr_client)
    browser = await _probe_browser(browser_probe, include_dom)

    tab_url = tab_title = dom_summary = backend = ""
    element_count = 0
    if browser:
        tab_url = str(browser.get("url") or "")
        tab_title = str(browser.get("title") or "")[:120]
        dom_summary = str(browser.get("dom_summary") or "")[:MAX_DOM_CHARS]
        element_count = int(browser.get("element_count") or 0)
        backend = str(browser.get("backend") or "")
    else:
        notes.append("browser_unavailable")

    ts = float(now if now is not None else time.time())
    dom_digest = _sha(dom_summary) if dom_summary else ""
    state_hash = _sha(json.dumps(
        {"w": _window_identity(active), "u": tab_url, "d": dom_digest, "t": round(ts, 3)},
        sort_keys=True,
    ))
    obs = UnifiedObservation(
        observation_id=f"obs_{state_hash}",
        state_hash=state_hash,
        captured_at=ts,
        active_window=active,
        windows=wins[:MAX_WINDOWS],
        window_count=len(wins),
        tab_url=tab_url,
        tab_title=tab_title,
        dom_summary=dom_summary,
        dom_digest=dom_digest,
        element_count=element_count,
        browser_backend=backend,
        screenshot_path=str(screenshot_path or ""),
        notes=notes,
    )
    return record_observation(obs) if record else obs


def _stale(reason: str, last: Optional[UnifiedObservation], **detail: Any) -> ToolResult:
    return ToolResult(
        False,
        output={
            "status": "error",
            "error_type": STALE_OBSERVATION,
            "reason": reason,
            "last_observation_id": last.observation_id if last else None,
            **detail,
        },
        error=f"Stale observation: {reason}. Refusing coordinate click on outdated UI state.",
        error_type=STALE_OBSERVATION,
        remedy_hint=OBSERVE_REMEDY_HINT,
        allowed_actions=["manage_desktop_window"],
    )


async def check_observation_fresh(
    *,
    max_age_s: Optional[float] = None,
    hypr_client: Any = None,
    browser_probe: Optional[BrowserProbe] = None,
    now: Optional[float] = None,
) -> Optional[ToolResult]:
    """Return None if the latest observation still matches live state, else a STALE_OBSERVATION result."""
    last = get_latest_observation()
    if last is None:
        return _stale("no observation has been captured", None)

    age = float(now if now is not None else time.time()) - last.captured_at
    limit = max_age_s if max_age_s is not None else _max_age_s()
    if age > limit:
        return _stale(f"last observation is {age:.0f}s old (max {limit:.0f}s)", last, age_s=round(age, 1))

    live_active, _wins, _notes = await _read_desktop(hypr_client)
    if _window_identity(live_active) != last.active_window_id:
        return _stale(
            "active window changed since the last observation",
            last,
            observed_window=last.active_window_id,
            live_window=_window_identity(live_active),
        )

    if last.tab_url:
        live_tab = await _probe_browser(browser_probe, False)
        live_url = str((live_tab or {}).get("url") or "")
        if live_url != last.tab_url:
            return _stale(
                "active browser tab URL changed since the last observation",
                last,
                observed_url=last.tab_url,
                live_url=live_url,
            )
    return None


def _run_sync(coro: Awaitable[Any]) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)  # type: ignore[arg-type]
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def check_observation_fresh_sync(**kwargs: Any) -> Optional[ToolResult]:
    """Synchronous wrapper for non-async callers (e.g. os_input tools)."""
    return _run_sync(check_observation_fresh(**kwargs))


__all__ = [
    "STALE_OBSERVATION",
    "UnifiedObservation",
    "capture_unified_observation",
    "check_observation_fresh",
    "check_observation_fresh_sync",
    "clear_latest_observation",
    "compute_state_delta",
    "get_latest_observation",
    "get_latest_state_delta",
    "record_observation",
    "record_state_delta",
]
