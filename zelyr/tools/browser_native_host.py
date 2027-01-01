"""Chromium/Chrome Native Messaging host and UNIX IPC client for Zelyr.

Provides a least-privilege, user-scoped Native Messaging host (``ai.zelyr.browser_host``)
over Chromium's 4-byte length-prefixed stdin/stdout stdio channel paired with a
user-private ``AF_UNIX`` socket (``0600``, UID-checked) for local Zelyr tool dispatch.

Security boundaries:
- No unrestricted HTTP control server or TCP listener is opened.
- Validates caller extension origin (``chrome-extension://<32-char-id>/``) against
  explicitly configured ``allowed_origins``.
- Enforces bounded message framing, action allowlists (disabling ``evaluate_script``
  by default unless explicitly opted in), URL scheme checks (``http``, ``https``,
  ``about:blank`` only), cloud-metadata blocking, and host allowlist/denylist rules.
"""

from __future__ import annotations

import asyncio
from collections import deque
import hashlib
import ipaddress
import json
import logging
import os
import re
import shlex
import socket
import stat
import struct
import sys
import threading
import urllib.parse
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Deque, Dict, Iterable, List, Optional, Sequence, Set, Tuple

logger = logging.getLogger(__name__)

NATIVE_HOST_NAME = "ai.zelyr.browser_host"
LAUNCHER_OWNERSHIP_MARKER = "# ZELYR-MANAGED-NATIVE-HOST-LAUNCHER"
MAX_NATIVE_MESSAGE_BYTES = 1024 * 1024  # 1 MiB strict frame limit
MAX_SELECTOR_LEN = 1024
MAX_TEXT_LEN = 64 * 1024
MAX_URL_LEN = 4096
MAX_COMPLETED_IDS = 512

EXTENSION_ID_RE = re.compile(r"^[a-p]{32}$")
EXTENSION_ORIGIN_RE = re.compile(r"^chrome-extension://([a-p]{32})/?$")
FIREFOX_EXTENSION_ID = "zelyr-bridge@local"
FIREFOX_EXTENSION_ID_RE = re.compile(
    r"^(?:[A-Za-z0-9_.-]+@[A-Za-z0-9_.-]+|\{[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\})$"
)
VALID_SCHEMES = frozenset({"http", "https"})

SUPPORTED_CHROMIUM_BROWSERS: Dict[str, Tuple[str, ...]] = {
    "chromium": ("chromium", "NativeMessagingHosts"),
    "chrome": ("google-chrome", "NativeMessagingHosts"),
    "brave": ("BraveSoftware", "Brave-Browser", "NativeMessagingHosts"),
    "vivaldi": ("vivaldi", "NativeMessagingHosts"),
    "edge": ("microsoft-edge", "NativeMessagingHosts"),
}

SUPPORTED_GECKO_BROWSERS: Dict[str, Tuple[str, ...]] = {
    "firefox": (".mozilla", "native-messaging-hosts"),
    "zen": (".zen", "native-messaging-hosts"),
}

ALLOWED_NATIVE_ACTIONS = frozenset({
    "ping",
    "get_active_tab",
    "list_tabs",
    "tabs",
    "switch_tab",
    "switch",
    "open_tab",
    "new_tab",
    "navigate_url",
    "navigate",
    "close_tab",
    "extract_page_content",
    "get_dom",
    "get_content",
    "content",
    "get_page_snapshot",
    "snapshot",
    "click",
    "click_element",
    "type",
    "fill_element",
    "scroll_page",
    "scroll",
    "capture_tab_screenshot",
    "screenshot",
    "reload_tab",
    "duplicate_tab",
    "pin_tab",
    "manage_browser_tabs",
    "verify_dom_state",
    "wait_for_selector",
    "wait_for_navigation",
})

VALID_DOM_VERIFICATION_MODES = frozenset({
    "url",
    "origin",
    "title",
    "element_present",
    "element_absent",
    "visible_text",
    "element_state",
    "field_value",
    "snapshot",
})

_FORBIDDEN_VERIFY_SELECTOR_RE = re.compile(
    r"(?:document\.cookie|localstorage|sessionstorage|indexeddb|chrome\.cookies|javascript:|window\.|eval\s*\(|new\s+function)",
    flags=re.IGNORECASE,
)

METADATA_HOSTS = frozenset({
    "169.254.169.254",
    "metadata.google.internal",
    "metadata.internal",
    "metadata",
    "instance-data",
})


@dataclass
class NativeBrowserResult:
    """Structured result returned by ``NativeBrowserClient.send_command``."""

    success: bool
    output: Dict[str, Any]
    error: Optional[str] = None
    remedy_hint: Optional[str] = None
    allowed_actions: Optional[List[str]] = None

    def get(self, key: str, default: Any = None) -> Any:
        return self.output.get(key, default)

    def __contains__(self, key: str) -> bool:
        return key in self.output

    def __getitem__(self, key: str) -> Any:
        return self.output[key]


def default_extension_dir() -> Path:
    """Return path to Zelyr's bundled MV3 WebExtension directory."""
    return Path(__file__).resolve().parent / "extension"


def compute_unpacked_extension_id(extension_dir: Optional[Path] = None) -> str:
    """Compute Chromium's deterministic 32-char unpacked extension ID from path."""
    target = Path(extension_dir) if extension_dir is not None else default_extension_dir()
    real_path = os.path.realpath(str(target))
    digest = hashlib.sha256(real_path.encode("utf-8")).digest()[:16]
    return "".join(chr(ord("a") + (b >> 4)) + chr(ord("a") + (b & 0x0F)) for b in digest)


def default_native_socket_path() -> Path:
    """Return the user-private AF_UNIX socket path for the native messaging host."""
    override = os.environ.get("ZELYR_BROWSER_NATIVE_SOCKET", "").strip()
    if override:
        return Path(os.path.expanduser(override))
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if runtime_dir:
        return Path(runtime_dir) / "zelyr" / "browser_native_host.sock"
    data_home = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(os.path.expanduser(data_home)) if data_home else Path.home() / ".local" / "share"
    return base / "zelyr" / "run" / "browser_native_host.sock"


def normalize_browser_name(browser: Optional[str] = None) -> str:
    """Validate and normalize a supported Chromium-family browser identifier."""
    raw = (browser or "chromium").strip().lower()
    aliases = {
        "google-chrome": "chrome",
        "google-chrome-stable": "chrome",
        "chromium-browser": "chromium",
        "brave-browser": "brave",
        "microsoft-edge": "edge",
    }
    canonical = aliases.get(raw, raw)
    if canonical not in SUPPORTED_CHROMIUM_BROWSERS:
        supported = ", ".join(sorted(SUPPORTED_CHROMIUM_BROWSERS))
        raise ValueError(f"Unsupported browser '{browser}'. Supported browsers: {supported}.")
    return canonical


def default_browser_hosts_dir(
    browser: str = "chromium",
    user_data_dir: Optional[Path] = None,
) -> Path:
    """Return NativeMessagingHosts directory for a specific Chromium-based browser or profile."""
    if user_data_dir is not None:
        return Path(user_data_dir).expanduser() / "NativeMessagingHosts"
    canon = normalize_browser_name(browser)
    xdg_cfg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    cfg_base = Path(os.path.expanduser(xdg_cfg)) if xdg_cfg else Path.home() / ".config"
    return cfg_base.joinpath(*SUPPORTED_CHROMIUM_BROWSERS[canon])


def default_chromium_hosts_dir(user_data_dir: Optional[Path] = None) -> Path:
    """Return Chromium's NativeMessagingHosts directory for current user or profile."""
    return default_browser_hosts_dir("chromium", user_data_dir=user_data_dir)


def default_host_wrapper_path() -> Path:
    """Return path to executable launcher script referenced by Chromium's host manifest."""
    data_home = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(os.path.expanduser(data_home)) if data_home else Path.home() / ".local" / "share"
    return base / "zelyr" / "bin" / "zelyr-browser-host"


def _reject_symlink(path: Path, label: str = "path") -> None:
    """Fail closed if the path itself is a symlink."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise PermissionError(f"Refusing to follow symlink at {label}: {path}")


def _ensure_private_directory(path: Path, *, mode: int = 0o700, tighten: bool = True) -> None:
    """Safely create directory without traversing symlinks at managed leaf components."""
    # Check existing ancestors up to the leaf for unexpected symlinks on managed tail
    _reject_symlink(path, label="directory")
    if path.exists():
        if not path.is_dir():
            raise ValueError(f"Expected directory but found non-directory: {path}")
    else:
        # Ensure parent chain has no symlink at immediate parent
        if path.parent != path:
            _reject_symlink(path.parent, label="parent directory")
        path.mkdir(parents=True, exist_ok=True)
    if tighten:
        try:
            os.chmod(path, mode)
        except OSError:
            pass


def _atomic_write_private_file(target: Path, content: str, *, mode: int) -> None:
    """Atomically write a regular file with restrictive permissions without following symlinks."""
    _reject_symlink(target.parent, label="parent directory")
    _reject_symlink(target, label="target file")
    if target.exists() and not target.is_file():
        raise ValueError(f"Refusing to overwrite non-regular file: {target}")

    tmp_path = target.parent / f".{target.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(tmp_path), flags, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, mode)
        # Re-check target immediately before atomic rename
        _reject_symlink(target, label="target file")
        os.replace(tmp_path, target)
        os.chmod(target, mode)
    except Exception:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def _snapshot_file(path: Path) -> Tuple[bool, Optional[bytes], Optional[int]]:
    """Capture prior file existence, bytes, and mode for rollback safety."""
    _reject_symlink(path, label="existing file")
    if not path.exists():
        return False, None, None
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"Refusing to overwrite non-regular file: {path}")
    return True, path.read_bytes(), stat.S_IMODE(st.st_mode)


def _restore_file_snapshot(path: Path, existed: bool, data: Optional[bytes], mode: Optional[int]) -> None:
    """Restore a previously snapshotted file or unlink a newly created file on rollback."""
    try:
        if not existed:
            if path.exists() and not path.is_symlink():
                path.unlink()
            return
        if data is not None:
            _atomic_write_private_file(path, data.decode("utf-8", errors="surrogateescape"), mode=mode or 0o600)
    except Exception as exc:
        logger.warning("Rollback failed for %s: %s", path, exc)


def _normalize_origin(origin: str) -> str:
    m = EXTENSION_ORIGIN_RE.match(origin.strip())
    if not m:
        return ""
    return f"chrome-extension://{m.group(1)}/"


def _host_matches_pattern(hostname: str, pattern: str) -> bool:
    host = hostname.strip().lower().rstrip(".")
    pat = pattern.strip().lower().rstrip(".")
    if not pat:
        return False
    if pat.startswith("*."):
        suffix = pat[1:]  # '.example.com'
        return host == pat[2:] or host.endswith(suffix)
    if pat.startswith("."):
        return host == pat[1:] or host.endswith(pat)
    return host == pat


def _parse_env_host_list(var_name: str) -> List[str]:
    raw = os.environ.get(var_name, "").strip()
    if not raw:
        return []
    return [part.strip().lower() for part in raw.split(",") if part.strip()]


def load_manifest_allowed_origins(manifest_path: Optional[Path] = None) -> List[str]:
    """Load allowed chrome-extension origins from Chromium host manifest and env."""
    origins: List[str] = []
    env_origins = os.environ.get("ZELYR_BROWSER_ALLOWED_ORIGINS", "").strip()
    if env_origins:
        for item in env_origins.split(","):
            norm = _normalize_origin(item)
            if norm and norm not in origins:
                origins.append(norm)
    env_ids = os.environ.get("ZELYR_BROWSER_ALLOWED_EXTENSION_IDS", "").strip()
    if env_ids:
        for ext_id in env_ids.split(","):
            norm = _normalize_origin(f"chrome-extension://{ext_id.strip()}/")
            if norm and norm not in origins:
                origins.append(norm)

    candidate_paths: List[Path] = []
    if manifest_path is not None:
        candidate_paths.append(Path(manifest_path))
    else:
        env_manifest = os.environ.get("ZELYR_BROWSER_NATIVE_MANIFEST", "").strip()
        if env_manifest:
            candidate_paths.append(Path(os.path.expanduser(env_manifest)))
        for bname in SUPPORTED_CHROMIUM_BROWSERS:
            candidate_paths.append(default_browser_hosts_dir(bname) / f"{NATIVE_HOST_NAME}.json")
        candidate_paths.append(Path("/etc/chromium/native-messaging-hosts") / f"{NATIVE_HOST_NAME}.json")

    for cand in candidate_paths:
        if cand.is_file():
            try:
                data = json.loads(cand.read_text(encoding="utf-8"))
                for item in data.get("allowed_origins") or []:
                    if isinstance(item, str):
                        norm = _normalize_origin(item)
                        if norm and norm not in origins:
                            origins.append(norm)
            except Exception as exc:
                logger.warning("Failed reading native messaging manifest %s: %s", cand, exc)
    return origins


def validate_extension_origin(
    origin: Optional[str],
    allowed_origins: Optional[Iterable[str]] = None,
) -> Tuple[bool, str]:
    """Validate Chrome extension caller origin against format rules and allowlist."""
    if not origin or not isinstance(origin, str):
        return False, "Missing Chrome extension origin argument."
    normalized = _normalize_origin(origin)
    if not normalized:
        return False, f"Malformed extension origin '{origin}'. Expected chrome-extension://<32-char-id>/."

    if allowed_origins is None:
        allowed_list = load_manifest_allowed_origins()
    else:
        allowed_list = [norm for norm in (_normalize_origin(str(o)) for o in allowed_origins) if norm]

    if not allowed_list:
        return False, "No allowed extension origins configured (fail closed)."
    if normalized not in allowed_list:
        return False, f"Extension origin '{normalized}' is not in allowed_origins."
    return True, normalized


def validate_browser_url(
    url: str,
    allowed_hosts: Optional[Iterable[str]] = None,
    denied_hosts: Optional[Iterable[str]] = None,
) -> Tuple[bool, str]:
    """Validate URL scheme and host against metadata, denylist, and allowlist policies."""
    raw = str(url or "").strip()
    if not raw:
        return False, "Empty URL is not allowed."
    if len(raw) > MAX_URL_LEN:
        return False, f"URL exceeds maximum length ({MAX_URL_LEN} chars)."
    if any(ord(ch) < 32 for ch in raw):
        return False, "URL contains illegal control characters."
    if raw.lower() == "about:blank":
        return True, raw

    candidate = raw if "://" in raw else f"https://{raw}"
    # Catch explicit non-http schemes like javascript: or data: without '://'
    scheme_prefix = raw.split(":", 1)[0].lower() if ":" in raw else ""
    if scheme_prefix and "://" not in raw and not raw.split(":", 1)[1].startswith("//"):
        if scheme_prefix not in VALID_SCHEMES:
            return False, f"Blocked URL scheme '{scheme_prefix}:'. Only http://, https://, and about:blank are allowed."

    parsed = urllib.parse.urlparse(candidate)
    if parsed.scheme.lower() not in VALID_SCHEMES:
        return False, f"Blocked URL scheme '{parsed.scheme}'. Only http and https are allowed."

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        return False, f"URL '{raw}' is missing a valid hostname."

    if hostname in METADATA_HOSTS or hostname.endswith(".google.internal"):
        return False, f"Blocked cloud metadata host '{hostname}'."
    try:
        ip_obj = ipaddress.ip_address(hostname.strip("[]"))
        if ip_obj.is_link_local:
            return False, f"Blocked link-local metadata IP '{ip_obj}'."
    except ValueError:
        pass

    eff_denied = (
        [str(h).strip().lower() for h in denied_hosts if str(h).strip()]
        if denied_hosts is not None
        else _parse_env_host_list("ZELYR_BROWSER_DENIED_HOSTS")
    )
    for pat in eff_denied:
        if _host_matches_pattern(hostname, pat):
            return False, f"HOST_DENIED: Host '{hostname}' matches denied_hosts policy '{pat}'."

    eff_allowed = (
        [str(h).strip().lower() for h in allowed_hosts if str(h).strip()]
        if allowed_hosts is not None
        else _parse_env_host_list("ZELYR_BROWSER_ALLOWED_HOSTS")
    )
    if eff_allowed and not any(_host_matches_pattern(hostname, pat) for pat in eff_allowed):
        return False, f"HOST_NOT_ALLOWED: Host '{hostname}' is not in allowed_hosts."

    return True, candidate


def validate_browser_command(
    msg: Any,
    allowed_hosts: Optional[Iterable[str]] = None,
    denied_hosts: Optional[Iterable[str]] = None,
    allow_evaluate_script: Optional[bool] = None,
) -> Tuple[bool, str]:
    """Validate structured browser command payload before forwarding to extension."""
    if not isinstance(msg, dict):
        return False, "Browser command payload must be a JSON object."

    try:
        serialized = json.dumps(msg).encode("utf-8")
    except (TypeError, ValueError) as exc:
        return False, f"Browser command is not JSON-serializable: {exc}"
    if len(serialized) > MAX_NATIVE_MESSAGE_BYTES:
        return False, f"Browser command exceeds {MAX_NATIVE_MESSAGE_BYTES} byte limit."

    cmd_id = msg.get("id")
    if not isinstance(cmd_id, str) or not cmd_id.strip() or len(cmd_id) > 128:
        return False, "Browser command missing valid string 'id'."

    raw_action = msg.get("action")
    if not isinstance(raw_action, str) or not raw_action.strip():
        return False, "Browser command missing valid string 'action'."
    action = raw_action.strip().lower()

    if allow_evaluate_script is None:
        allow_eval = os.environ.get("ZELYR_BROWSER_ALLOW_EVALUATE_SCRIPT", "").strip() == "1"
    else:
        allow_eval = bool(allow_evaluate_script)

    permitted = set(ALLOWED_NATIVE_ACTIONS)
    if allow_eval:
        permitted.add("evaluate_script")
    if action not in permitted:
        return False, f"Action '{action}' is not permitted by native host policy."

    if action in ("open_tab", "new_tab", "navigate_url", "navigate"):
        target_url = msg.get("url") or msg.get("query") or msg.get("target")
        if action in ("open_tab", "new_tab") and not target_url:
            target_url = "about:blank"
        if not isinstance(target_url, str) or not target_url.strip():
            return False, f"Action '{action}' requires a valid 'url' parameter."
        ok_url, url_err = validate_browser_url(target_url, allowed_hosts=allowed_hosts, denied_hosts=denied_hosts)
        if not ok_url:
            return False, url_err

    if action == "manage_browser_tabs" and msg.get("url"):
        ok_url, url_err = validate_browser_url(str(msg["url"]), allowed_hosts=allowed_hosts, denied_hosts=denied_hosts)
        if not ok_url:
            return False, url_err

    if action in ("click", "type", "wait_for_selector"):
        sel = msg.get("selector")
        if not isinstance(sel, str) or not sel.strip():
            return False, f"Action '{action}' requires a non-empty string 'selector'."
        if len(sel) > MAX_SELECTOR_LEN:
            return False, f"Selector exceeds {MAX_SELECTOR_LEN} char limit."

    if action == "wait_for_navigation":
        for url_key in ("expected_url", "url", "url_prefix"):
            uval = msg.get(url_key)
            if uval is not None and str(uval).strip():
                ok_u, u_err = validate_browser_url(
                    str(uval), allowed_hosts=allowed_hosts, denied_hosts=denied_hosts
                )
                if not ok_u:
                    return False, f"Invalid '{url_key}': {u_err}"

    if action in ("wait_for_selector", "wait_for_navigation"):
        raw_wait = msg.get("wait_timeout_ms")
        if raw_wait is not None:
            try:
                parsed_wait = int(raw_wait)
                if parsed_wait < 50 or parsed_wait > 30000:
                    return False, "wait_timeout_ms must be an integer between 50 and 30000."
            except (TypeError, ValueError):
                return False, "wait_timeout_ms must be an integer."

    if action in ("click_element", "fill_element"):
        elem_id = msg.get("element_id")
        try:
            parsed_id = int(elem_id)
            if parsed_id < 0:
                return False, "element_id must be a non-negative integer."
        except (TypeError, ValueError):
            return False, f"Action '{action}' requires an integer 'element_id'."

    if "text" in msg and msg["text"] is not None:
        if not isinstance(msg["text"], str) or len(msg["text"]) > MAX_TEXT_LEN:
            return False, f"'text' parameter must be a string <= {MAX_TEXT_LEN} chars."

    if action == "verify_dom_state":
        mode = str(msg.get("mode") or "snapshot").strip().lower()
        if mode not in VALID_DOM_VERIFICATION_MODES:
            return False, f"Invalid verification mode '{mode}' for verify_dom_state."
        tab_id = msg.get("tab_id")
        if tab_id is not None and tab_id != "":
            try:
                if int(tab_id) < 1:
                    return False, "verify_dom_state 'tab_id' must be a positive integer."
            except (TypeError, ValueError):
                return False, "verify_dom_state 'tab_id' must be an integer."
        sel = msg.get("selector")
        selector_modes = {"element_present", "element_absent", "visible_text", "element_state", "field_value"}
        if mode in selector_modes:
            if not isinstance(sel, str) or not sel.strip():
                return False, f"verify_dom_state mode '{mode}' requires a non-empty 'selector'."
        if sel is not None:
            if not isinstance(sel, str):
                return False, "verify_dom_state 'selector' must be a string."
            if len(sel) > MAX_SELECTOR_LEN:
                return False, f"Selector exceeds {MAX_SELECTOR_LEN} char limit."
            if any(ord(ch) < 32 for ch in sel):
                return False, "Selector contains illegal control characters."
            if _FORBIDDEN_VERIFY_SELECTOR_RE.search(sel):
                return False, "Selector references forbidden cookie/storage/script interface."
        for url_key in ("expected_url", "expected_origin", "url_prefix"):
            uval = msg.get(url_key)
            if uval is not None and str(uval).strip():
                ok_u, u_err = validate_browser_url(
                    str(uval), allowed_hosts=allowed_hosts, denied_hosts=denied_hosts
                )
                if not ok_u:
                    return False, f"Invalid '{url_key}': {u_err}"

    return True, "ok"


def read_native_message(stream: BinaryIO, max_bytes: int = MAX_NATIVE_MESSAGE_BYTES) -> Optional[Dict[str, Any]]:
    """Read one 4-byte little-endian length-prefixed JSON message from Native Messaging stream."""
    header = stream.read(4)
    if not header:
        return None
    if len(header) < 4:
        raise ValueError("Truncated Native Messaging header.")
    (length,) = struct.unpack("<I", header)
    if length == 0 or length > max_bytes:
        raise ValueError(f"Invalid Native Messaging frame size: {length} bytes (limit={max_bytes}).")
    body = stream.read(length)
    if len(body) < length:
        raise ValueError("Truncated Native Messaging body.")
    parsed = json.loads(body.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("Native Messaging payload must decode to a JSON object.")
    return parsed


def write_native_message(stream: BinaryIO, payload: Dict[str, Any], max_bytes: int = MAX_NATIVE_MESSAGE_BYTES) -> None:
    """Write one 4-byte little-endian length-prefixed JSON message to Native Messaging stream."""
    encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    if len(encoded) > max_bytes:
        raise ValueError(f"Outgoing Native Messaging payload exceeds {max_bytes} byte limit.")
    stream.write(struct.pack("<I", len(encoded)))
    stream.write(encoded)
    stream.flush()


def validate_native_host_manifest(manifest_path: Path) -> Dict[str, Any]:
    """Validate an installed Native Messaging manifest and its referenced launcher."""
    errors: List[str] = []
    manifest_file = Path(manifest_path)

    try:
        st = os.lstat(manifest_file)
    except FileNotFoundError:
        return {
            "state": "missing",
            "valid": False,
            "errors": [],
            "manifest": None,
            "launcher_path": None,
            "launcher_executable": False,
            "allowed_origins": [],
            "permissions_ok": True,
        }

    if stat.S_ISLNK(st.st_mode):
        return {
            "state": "invalid",
            "valid": False,
            "errors": [f"Manifest path is a symlink: {manifest_file}"],
            "manifest": None,
            "launcher_path": None,
            "launcher_executable": False,
            "allowed_origins": [],
            "permissions_ok": False,
        }
    if not stat.S_ISREG(st.st_mode):
        return {
            "state": "invalid",
            "valid": False,
            "errors": [f"Manifest path is not a regular file: {manifest_file}"],
            "manifest": None,
            "launcher_path": None,
            "launcher_executable": False,
            "allowed_origins": [],
            "permissions_ok": False,
        }

    mode = stat.S_IMODE(st.st_mode)
    permissions_ok = (mode & 0o022) == 0
    if not permissions_ok:
        errors.append(f"Manifest has overly permissive write bits ({oct(mode)}): {manifest_file}")

    try:
        data = json.loads(manifest_file.read_text(encoding="utf-8"))
    except Exception as exc:
        return {
            "state": "invalid",
            "valid": False,
            "errors": [f"Manifest is not valid JSON: {exc}"],
            "manifest": None,
            "launcher_path": None,
            "launcher_executable": False,
            "allowed_origins": [],
            "permissions_ok": permissions_ok,
        }

    if not isinstance(data, dict):
        return {
            "state": "invalid",
            "valid": False,
            "errors": ["Manifest root must be a JSON object."],
            "manifest": None,
            "launcher_path": None,
            "launcher_executable": False,
            "allowed_origins": [],
            "permissions_ok": permissions_ok,
        }

    if data.get("name") != NATIVE_HOST_NAME:
        errors.append(f"Manifest 'name' is {data.get('name')!r}, expected {NATIVE_HOST_NAME!r}.")
    if data.get("type") != "stdio":
        errors.append(f"Manifest 'type' is {data.get('type')!r}, expected 'stdio'.")

    raw_path = data.get("path")
    launcher_executable = False
    launcher_path_str: Optional[str] = None
    if not isinstance(raw_path, str) or not raw_path.strip():
        errors.append("Manifest missing non-empty string 'path'.")
    elif not os.path.isabs(raw_path):
        errors.append(f"Manifest 'path' must be an absolute path: {raw_path!r}.")
    else:
        launcher_path_str = raw_path
        lp = Path(raw_path)
        try:
            lst = os.lstat(lp)
            if stat.S_ISLNK(lst.st_mode):
                errors.append(f"Launcher path is a symlink: {lp}")
            elif not stat.S_ISREG(lst.st_mode):
                errors.append(f"Launcher path is not a regular file: {lp}")
            else:
                if (stat.S_IMODE(lst.st_mode) & 0o022) != 0:
                    errors.append(f"Launcher has group/world write permissions ({oct(stat.S_IMODE(lst.st_mode))}): {lp}")
                launcher_executable = os.access(lp, os.X_OK)
                if not launcher_executable:
                    errors.append(f"Launcher is not executable: {lp}")
        except FileNotFoundError:
            errors.append(f"Launcher executable missing: {lp}")

    raw_origins = data.get("allowed_origins")
    valid_origins: List[str] = []
    if not isinstance(raw_origins, list) or not raw_origins:
        errors.append("Manifest 'allowed_origins' must be a non-empty list.")
    else:
        for item in raw_origins:
            if not isinstance(item, str):
                errors.append(f"Invalid non-string origin entry: {item!r}")
                continue
            norm = _normalize_origin(item)
            if not norm:
                errors.append(f"Malformed extension origin in manifest: {item!r}")
            elif norm not in valid_origins:
                valid_origins.append(norm)

    is_valid = len(errors) == 0
    return {
        "state": "installed" if is_valid else "invalid",
        "valid": is_valid,
        "errors": errors,
        "manifest": data,
        "launcher_path": launcher_path_str,
        "launcher_executable": launcher_executable,
        "allowed_origins": valid_origins,
        "permissions_ok": permissions_ok,
    }


def _is_zelyr_owned_launcher(launcher_path: Path) -> bool:
    """Return True only when launcher_path is a regular file clearly managed by Zelyr."""
    try:
        st = os.lstat(launcher_path)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return False
    try:
        text = launcher_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return (
        LAUNCHER_OWNERSHIP_MARKER in text
        or "-m zelyr.tools.browser_native_host" in text
    )


def install_native_messaging_host(
    *,
    extension_dir: Optional[Path] = None,
    extension_id: Optional[str] = None,
    allowed_origins: Optional[Sequence[str]] = None,
    browser: str = "chromium",
    hosts_dir: Optional[Path] = None,
    user_data_dir: Optional[Path] = None,
    wrapper_path: Optional[Path] = None,
    allowed_hosts: Optional[Sequence[str]] = None,
    python_executable: Optional[str] = None,
) -> Dict[str, Any]:
    """Atomically install user-scoped Chromium-family NativeMessagingHosts manifest & launcher."""
    canon_browser = normalize_browser_name(browser)
    ext_dir = Path(extension_dir) if extension_dir is not None else default_extension_dir()
    if not ext_dir.is_dir() or not (ext_dir / "manifest.json").is_file():
        raise ValueError(f"Extension directory is missing or invalid (no manifest.json): {ext_dir}")

    if extension_id is not None:
        ext_id = str(extension_id).strip().lower()
        if not EXTENSION_ID_RE.match(ext_id):
            raise ValueError(
                f"Invalid Chromium extension ID '{extension_id}'. Expected 32 lowercase characters [a-p]."
            )
    else:
        ext_id = compute_unpacked_extension_id(ext_dir)

    if allowed_origins is not None:
        origins: List[str] = []
        for raw_o in allowed_origins:
            norm = _normalize_origin(str(raw_o))
            if not norm:
                raise ValueError(
                    f"Invalid allowed origin '{raw_o}'. Expected 'chrome-extension://<32-char a-p>/'."
                )
            if norm not in origins:
                origins.append(norm)
    else:
        origins = [f"chrome-extension://{ext_id}/"]

    if not origins:
        raise ValueError("At least one valid chrome-extension://<id>/ origin is required.")

    py_exe = str(python_executable or sys.executable).strip()
    if not py_exe or not os.path.isabs(py_exe):
        raise ValueError(f"Python executable must be an absolute path: {py_exe!r}")
    py_path = Path(py_exe)
    if not py_path.is_file() or not os.access(py_path, os.X_OK):
        raise ValueError(f"Python executable does not exist or is not executable: {py_exe}")

    target_hosts_dir = (
        Path(hosts_dir).expanduser()
        if hosts_dir is not None
        else default_browser_hosts_dir(canon_browser, user_data_dir=user_data_dir)
    )
    launcher = Path(wrapper_path).expanduser() if wrapper_path is not None else default_host_wrapper_path()
    if not target_hosts_dir.is_absolute():
        target_hosts_dir = target_hosts_dir.resolve()
    if not launcher.is_absolute():
        launcher = launcher.resolve()
    manifest_file = target_hosts_dir / f"{NATIVE_HOST_NAME}.json"

    # Reject symlinks BEFORE mutating anything
    _reject_symlink(target_hosts_dir, label="NativeMessagingHosts directory")
    _reject_symlink(manifest_file, label="native host manifest")
    _reject_symlink(launcher.parent, label="launcher directory")
    _reject_symlink(launcher, label="launcher executable")

    _ensure_private_directory(target_hosts_dir, mode=0o700, tighten=True)
    _ensure_private_directory(launcher.parent, mode=0o700, tighten=True)

    repo_root = str(Path(__file__).resolve().parents[2])
    env_exports = [
        f"export PYTHONPATH={shlex.quote(repo_root)}" + '${PYTHONPATH:+:$PYTHONPATH}',
        f"export ZELYR_BROWSER_NATIVE_MANIFEST={shlex.quote(str(manifest_file))}",
    ]
    if allowed_hosts:
        joined = ",".join(str(h).strip().lower() for h in allowed_hosts if str(h).strip())
        if joined:
            env_exports.append(f"export ZELYR_BROWSER_ALLOWED_HOSTS={shlex.quote(joined)}")

    script_lines = [
        "#!/bin/sh",
        LAUNCHER_OWNERSHIP_MARKER,
        f"# host={NATIVE_HOST_NAME}",
        *env_exports,
        f'exec {shlex.quote(py_exe)} -m zelyr.tools.browser_native_host "$@"',
        "",
    ]
    launcher_content = "\n".join(script_lines)

    manifest_data = {
        "name": NATIVE_HOST_NAME,
        "description": "Zelyr Local Browser Native Messaging Host",
        "path": str(launcher),
        "type": "stdio",
        "allowed_origins": origins,
    }
    manifest_content = json.dumps(manifest_data, indent=2) + "\n"

    # Snapshot prior files so any partial failure rolls back cleanly
    prev_launcher = _snapshot_file(launcher)
    prev_manifest = _snapshot_file(manifest_file)

    try:
        _atomic_write_private_file(launcher, launcher_content, mode=0o700)
        _atomic_write_private_file(manifest_file, manifest_content, mode=0o600)
        validation = validate_native_host_manifest(manifest_file)
        if not validation["valid"]:
            raise RuntimeError(f"Post-install manifest validation failed: {'; '.join(validation['errors'])}")
    except Exception:
        _restore_file_snapshot(manifest_file, *prev_manifest)
        _restore_file_snapshot(launcher, *prev_launcher)
        raise

    return {
        "host_name": NATIVE_HOST_NAME,
        "browser": canon_browser,
        "extension_dir": str(ext_dir),
        "extension_id": ext_id,
        "allowed_origins": origins,
        "manifest_path": str(manifest_file),
        "launcher_path": str(launcher),
        "manifest_mode": oct(stat.S_IMODE(os.lstat(manifest_file).st_mode)),
        "launcher_mode": oct(stat.S_IMODE(os.lstat(launcher).st_mode)),
        "state": "installed",
    }


def default_gecko_hosts_dir(browser: str = "firefox", *, home_dir: Optional[Path] = None) -> Path:
    """Return the NativeMessagingHosts directory for a Gecko/Firefox-family browser."""
    canon = str(browser or "firefox").strip().lower()
    if canon not in SUPPORTED_GECKO_BROWSERS:
        supported = ", ".join(sorted(SUPPORTED_GECKO_BROWSERS))
        raise ValueError(f"Unsupported Gecko browser '{browser}'. Supported: {supported}")
    base = Path(home_dir).expanduser() if home_dir is not None else Path.home()
    return base.joinpath(*SUPPORTED_GECKO_BROWSERS[canon])


def validate_firefox_host_manifest(manifest_path: Path) -> Dict[str, Any]:
    """Validate a Firefox/Gecko Native Messaging host manifest."""
    path = Path(manifest_path).expanduser()
    errors: List[str] = []
    valid_exts: List[str] = []

    if not path.exists():
        return {"valid": False, "errors": [f"Manifest does not exist: {path}"], "allowed_extensions": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"valid": False, "errors": [f"Invalid manifest JSON: {exc}"], "allowed_extensions": []}

    if data.get("name") != NATIVE_HOST_NAME:
        errors.append(f"Manifest 'name' must be '{NATIVE_HOST_NAME}'.")
    if data.get("type") != "stdio":
        errors.append("Manifest 'type' must be 'stdio'.")
    if not data.get("path"):
        errors.append("Manifest 'path' is required.")
    if "allowed_origins" in data:
        errors.append("Firefox manifest must use 'allowed_extensions', not 'allowed_origins'.")

    raw_exts = data.get("allowed_extensions")
    if not isinstance(raw_exts, list) or not raw_exts:
        errors.append("Manifest 'allowed_extensions' must be a non-empty list.")
    else:
        for item in raw_exts:
            ext_id = str(item or "").strip()
            if FIREFOX_EXTENSION_ID_RE.match(ext_id):
                valid_exts.append(ext_id)
            else:
                errors.append(f"Invalid Gecko extension ID: {item!r}")

    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "allowed_extensions": valid_exts,
        "manifest_path": str(path),
        "launcher_path": str(data.get("path") or ""),
    }


def install_firefox_native_host(
    *,
    browser: str = "firefox",
    hosts_dir: Optional[Path] = None,
    home_dir: Optional[Path] = None,
    wrapper_path: Optional[Path] = None,
    allowed_extensions: Optional[Sequence[str]] = None,
    python_executable: Optional[str] = None,
    socket_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Install the shared Zelyr Native Messaging host manifest for Firefox/Gecko."""
    canon_browser = str(browser or "firefox").strip().lower()
    if canon_browser not in SUPPORTED_GECKO_BROWSERS:
        supported = ", ".join(sorted(SUPPORTED_GECKO_BROWSERS))
        raise ValueError(f"Unsupported Gecko browser '{browser}'. Supported: {supported}")

    target_hosts_dir = (
        Path(hosts_dir).expanduser()
        if hosts_dir is not None
        else default_gecko_hosts_dir(canon_browser, home_dir=home_dir)
    )
    target_hosts_dir.mkdir(parents=True, exist_ok=True)
    launcher = (
        Path(wrapper_path).expanduser()
        if wrapper_path is not None
        else default_host_wrapper_path()
    )
    manifest_file = target_hosts_dir / f"{NATIVE_HOST_NAME}.json"
    _reject_symlink(target_hosts_dir, label="NativeMessagingHosts directory")
    _reject_symlink(manifest_file, label="native host manifest")
    _reject_symlink(launcher.parent, label="launcher directory")
    _reject_symlink(launcher, label="launcher executable")
    _ensure_private_directory(target_hosts_dir, mode=0o700, tighten=True)
    _ensure_private_directory(launcher.parent, mode=0o700, tighten=True)

    raw_exts = list(allowed_extensions) if allowed_extensions is not None else [FIREFOX_EXTENSION_ID]
    exts = [str(e).strip() for e in raw_exts if str(e).strip()]
    if not exts or any(not FIREFOX_EXTENSION_ID_RE.match(e) for e in exts):
        raise ValueError(f"Invalid allowed_extensions list: {raw_exts!r}")

    py_exe = python_executable or sys.executable
    env_exports: List[str] = []
    if socket_path is not None:
        env_exports.append(f"export ZELYR_BROWSER_NATIVE_SOCKET={shlex.quote(str(socket_path))}")

    script_lines = [
        "#!/bin/sh",
        LAUNCHER_OWNERSHIP_MARKER,
        f"# host={NATIVE_HOST_NAME}",
        *env_exports,
        f'exec {shlex.quote(py_exe)} -m zelyr.tools.browser_native_host "$@"',
        "",
    ]
    launcher_content = "\n".join(script_lines)

    manifest_data = {
        "name": NATIVE_HOST_NAME,
        "description": "Zelyr Local Browser Native Messaging Host",
        "path": str(launcher),
        "type": "stdio",
        "allowed_extensions": exts,
    }
    manifest_content = json.dumps(manifest_data, indent=2) + "\n"

    prev_launcher = _snapshot_file(launcher)
    prev_manifest = _snapshot_file(manifest_file)
    try:
        _atomic_write_private_file(launcher, launcher_content, mode=0o700)
        _atomic_write_private_file(manifest_file, manifest_content, mode=0o600)
        validation = validate_firefox_host_manifest(manifest_file)
        if not validation["valid"]:
            raise RuntimeError(f"Post-install Firefox manifest validation failed: {'; '.join(validation['errors'])}")
    except Exception:
        _restore_file_snapshot(manifest_file, *prev_manifest)
        _restore_file_snapshot(launcher, *prev_launcher)
        raise

    return {
        "host_name": NATIVE_HOST_NAME,
        "browser": canon_browser,
        "allowed_extensions": exts,
        "manifest_path": str(manifest_file),
        "launcher_path": str(launcher),
        "manifest_mode": oct(stat.S_IMODE(os.lstat(manifest_file).st_mode)),
        "launcher_mode": oct(stat.S_IMODE(os.lstat(launcher).st_mode)),
        "state": "installed",
    }


def uninstall_native_messaging_host(
    *,
    browser: str = "chromium",
    hosts_dir: Optional[Path] = None,
    user_data_dir: Optional[Path] = None,
    wrapper_path: Optional[Path] = None,
    remove_launcher: bool = True,
) -> Dict[str, Any]:
    """Safely uninstall only Zelyr-owned Native Messaging manifest and launcher files."""
    canon_browser = normalize_browser_name(browser)
    target_hosts_dir = (
        Path(hosts_dir).expanduser()
        if hosts_dir is not None
        else default_browser_hosts_dir(canon_browser, user_data_dir=user_data_dir)
    )
    manifest_file = target_hosts_dir / f"{NATIVE_HOST_NAME}.json"
    explicit_launcher = Path(wrapper_path).expanduser() if wrapper_path is not None else None

    _reject_symlink(target_hosts_dir, label="NativeMessagingHosts directory")
    _reject_symlink(manifest_file, label="native host manifest")

    removed_manifest = False
    removed_launcher = False
    referenced_launcher: Optional[Path] = explicit_launcher

    if manifest_file.exists():
        st = os.lstat(manifest_file)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Refusing to remove non-regular manifest file: {manifest_file}")
        try:
            data = json.loads(manifest_file.read_text(encoding="utf-8"))
        except Exception as exc:
            raise PermissionError(
                f"Refusing to remove manifest that is not valid Zelyr JSON ({manifest_file}): {exc}"
            ) from exc
        if not isinstance(data, dict) or data.get("name") != NATIVE_HOST_NAME:
            raise PermissionError(
                f"Refusing to remove manifest not owned by '{NATIVE_HOST_NAME}': {manifest_file}"
            )
        if referenced_launcher is None and isinstance(data.get("path"), str) and os.path.isabs(data["path"]):
            referenced_launcher = Path(data["path"])
        manifest_file.unlink()
        removed_manifest = True

    if remove_launcher:
        cand_launcher = referenced_launcher or default_host_wrapper_path()
        _reject_symlink(cand_launcher, label="launcher executable")
        if cand_launcher.exists():
            if not _is_zelyr_owned_launcher(cand_launcher):
                raise PermissionError(
                    f"Refusing to remove launcher not owned by Zelyr: {cand_launcher}"
                )
            # Keep shared launcher if another installed browser manifest still points to it
            still_referenced = False
            if hosts_dir is None and user_data_dir is None:
                for other_browser in SUPPORTED_CHROMIUM_BROWSERS:
                    other_manifest = default_browser_hosts_dir(other_browser) / f"{NATIVE_HOST_NAME}.json"
                    if other_manifest == manifest_file or not other_manifest.is_file() or other_manifest.is_symlink():
                        continue
                    try:
                        odata = json.loads(other_manifest.read_text(encoding="utf-8"))
                        if isinstance(odata, dict) and odata.get("path") == str(cand_launcher):
                            still_referenced = True
                            break
                    except Exception:
                        continue
            if not still_referenced:
                cand_launcher.unlink()
                removed_launcher = True

    return {
        "host_name": NATIVE_HOST_NAME,
        "browser": canon_browser,
        "manifest_path": str(manifest_file),
        "launcher_path": str(referenced_launcher or default_host_wrapper_path()),
        "removed_manifest": removed_manifest,
        "removed_launcher": removed_launcher,
        "status": "uninstalled" if (removed_manifest or removed_launcher) else "not_installed",
    }


def get_native_host_status(
    *,
    browser: str = "chromium",
    hosts_dir: Optional[Path] = None,
    user_data_dir: Optional[Path] = None,
    socket_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Inspect bundled extension, installed manifest validation, and native socket state."""
    canon_browser = normalize_browser_name(browser)
    ext_dir = default_extension_dir()
    ext_manifest_ok = (ext_dir / "manifest.json").is_file()
    ext_id = compute_unpacked_extension_id(ext_dir)
    target_hosts_dir = (
        Path(hosts_dir).expanduser()
        if hosts_dir is not None
        else default_browser_hosts_dir(canon_browser, user_data_dir=user_data_dir)
    )
    manifest_path = target_hosts_dir / f"{NATIVE_HOST_NAME}.json"
    validation = validate_native_host_manifest(manifest_path)

    sock = Path(socket_path) if socket_path is not None else default_native_socket_path()
    try:
        sock_st = os.lstat(sock)
        socket_present = stat.S_ISSOCK(sock_st.st_mode)
    except OSError:
        socket_present = False

    install_state = validation["state"]
    if install_state == "missing":
        repair_hint = f"Run 'zelyr browser install-host --browser {canon_browser}' to install the Native Messaging host."
    elif install_state == "invalid":
        repair_hint = (
            f"Manifest is invalid ({'; '.join(validation['errors'])}). "
            f"Run 'zelyr browser install-host --browser {canon_browser}' to repair it."
        )
    else:
        repair_hint = (
            f"Load unpacked extension from {ext_dir} in {canon_browser} (chrome://extensions) "
            "or reload the extension to connect."
        )

    return {
        "host_name": NATIVE_HOST_NAME,
        "browser": canon_browser,
        "extension_dir": str(ext_dir),
        "extension_exists": ext_dir.is_dir() and ext_manifest_ok,
        "extension_id": ext_id,
        "manifest_path": str(manifest_path),
        "manifest_installed": install_state == "installed",
        "manifest_valid": validation["valid"],
        "install_state": install_state,
        "validation_errors": list(validation["errors"]),
        "launcher_path": validation["launcher_path"],
        "launcher_executable": validation["launcher_executable"],
        "allowed_origins": list(validation["allowed_origins"]),
        "socket_path": str(sock),
        "socket_present": socket_present,
        "connection_state": "disconnected",
        "connected_transport": None,
        "connected_origin": None,
        "connected_extension_id": None,
        "connected_extension_version": None,
        "tabs_count": None,
        "repair_hint": repair_hint,
        "uninstall_hint": f"Run 'zelyr browser uninstall-host --browser {canon_browser}' to remove the host manifest.",
    }


async def get_live_browser_status(
    *,
    browser: str = "chromium",
    hosts_dir: Optional[Path] = None,
    user_data_dir: Optional[Path] = None,
    socket_path: Optional[Path] = None,
    timeout: float = 1.5,
) -> Dict[str, Any]:
    """Inspect static installation state and probe live Native Messaging / WS connection."""
    status = get_native_host_status(
        browser=browser,
        hosts_dir=hosts_dir,
        user_data_dir=user_data_dir,
        socket_path=socket_path,
    )
    client = NativeBrowserClient(socket_path=Path(status["socket_path"]))
    if client.is_socket_present():
        ping_res = await client.send_command("ping", timeout=timeout)
        if ping_res.success:
            status["connection_state"] = "connected"
            status["connected_transport"] = "native_messaging"
            status["connected_origin"] = ping_res.get("host_origin")
            status["connected_extension_id"] = ping_res.get("extension_id")
            status["connected_extension_version"] = ping_res.get("extension_version")
            tabs_res = await client.send_command("list_tabs", timeout=timeout)
            if tabs_res.success and isinstance(tabs_res.get("tabs"), list):
                status["tabs_count"] = len(tabs_res.get("tabs"))
            return status

    try:
        from zelyr.tools.browser_extension import get_bridge
        bridge = get_bridge()
        if bridge.is_connected():
            ping_res = await bridge.send_command("ping", timeout=timeout)
            if ping_res.success:
                status["connection_state"] = "connected"
                status["connected_transport"] = "websocket"
                status["connected_origin"] = getattr(bridge, "connected_origin", None)
                status["connected_extension_id"] = ping_res.get("extension_id")
                status["connected_extension_version"] = ping_res.get("extension_version")
                tabs_res = await bridge.send_command("list_tabs", timeout=timeout)
                if tabs_res.success and isinstance(tabs_res.get("tabs"), list):
                    status["tabs_count"] = len(tabs_res.get("tabs"))
    except Exception:
        pass
    return status


async def list_connected_browser_tabs(
    *,
    socket_path: Optional[Path] = None,
    timeout: float = 3.0,
) -> Dict[str, Any]:
    """List open tabs from the active Native Messaging host (or connected WS bridge)."""
    client = NativeBrowserClient(socket_path=socket_path)
    if client.is_socket_present():
        res = await client.send_command("list_tabs", timeout=timeout)
        if res.success:
            return {
                "success": True,
                "transport": "native_messaging",
                "tabs": res.get("tabs") if isinstance(res.get("tabs"), list) else [],
            }
        return {
            "success": False,
            "transport": "native_messaging",
            "error": res.error or "Failed listing tabs via Native Messaging host.",
            "tabs": [],
        }

    try:
        from zelyr.tools.browser_extension import get_bridge
        bridge = get_bridge()
        if bridge.is_connected():
            res = await bridge.send_command("list_tabs", timeout=timeout)
            if res.success:
                return {
                    "success": True,
                    "transport": "websocket",
                    "tabs": res.get("tabs") if isinstance(res.get("tabs"), list) else [],
                }
            return {
                "success": False,
                "transport": "websocket",
                "error": res.error or "Failed listing tabs via browser bridge.",
                "tabs": [],
            }
    except Exception:
        pass

    return {
        "success": False,
        "transport": None,
        "error": "No browser extension is currently connected.",
        "tabs": [],
    }


class NativeBrowserClient:
    """Async AF_UNIX client connecting Zelyr tools to a live BrowserNativeHost process."""

    def __init__(self, socket_path: Optional[Path] = None):
        self.socket_path = Path(socket_path) if socket_path is not None else default_native_socket_path()

    def is_socket_present(self) -> bool:
        """Fast filesystem check for active AF_UNIX socket."""
        try:
            st = self.socket_path.stat()
            return stat.S_ISSOCK(st.st_mode)
        except OSError:
            return False

    async def is_available(self, timeout: float = 0.5) -> bool:
        """Verify live responsiveness of the BrowserNativeHost over AF_UNIX."""
        if not self.is_socket_present():
            return False
        try:
            res = await self.send_command("ping", timeout=timeout)
            return bool(res.success)
        except Exception:
            return False

    async def send_command(
        self,
        action: str,
        timeout: float = 10.0,
        **params: Any,
    ) -> NativeBrowserResult:
        """Send one validated browser action over AF_UNIX to BrowserNativeHost."""
        if not self.is_socket_present():
            return NativeBrowserResult(
                success=False,
                output={
                    "status": "error",
                    "error_type": "BROWSER_DISCONNECTED",
                    "error": f"Native browser socket not found: {self.socket_path}",
                },
                error=f"Native browser socket not found: {self.socket_path}",
            )

        req_id = f"native_{uuid.uuid4().hex[:12]}"
        payload: Dict[str, Any] = {"id": req_id, "action": action, **params}

        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(str(self.socket_path)),
                timeout=min(timeout, 2.0),
            )
        except Exception as exc:
            err_msg = f"Failed to connect native browser socket: {exc}"
            return NativeBrowserResult(
                success=False,
                output={"status": "error", "error_type": "BROWSER_DISCONNECTED", "error": err_msg},
                error=err_msg,
            )

        try:
            writer.write((json.dumps(payload) + "\n").encode("utf-8"))
            await writer.drain()
            raw_line = await asyncio.wait_for(reader.readline(), timeout=timeout)
            if not raw_line:
                err_msg = "Native browser host closed connection without reply."
                return NativeBrowserResult(
                    success=False,
                    output={"status": "error", "error_type": "BROWSER_DISCONNECTED", "error": err_msg},
                    error=err_msg,
                )
            resp = json.loads(raw_line.decode("utf-8"))
            if not isinstance(resp, dict):
                err = f"Native browser host returned malformed non-object reply for '{action}'."
                return NativeBrowserResult(success=False, output={"status": "error", "error": err}, error=err)
            resp_id = resp.get("id")
            if resp_id is not None and str(resp_id) != req_id:
                err = f"Stale or mismatched native browser response id '{resp_id}' (expected '{req_id}')."
                return NativeBrowserResult(
                    success=False,
                    output={"status": "error", "error_type": "STALE_RESPONSE", "error": err},
                    error=err,
                )
            ok = bool(resp.get("success", resp.get("status") != "error" and not resp.get("error")))
            return NativeBrowserResult(
                success=ok,
                output=resp,
                error=resp.get("error"),
                remedy_hint=resp.get("remedy_hint"),
                allowed_actions=resp.get("allowed_actions"),
            )
        except asyncio.TimeoutError:
            err = f"Native browser command '{action}' timed out after {timeout}s."
            return NativeBrowserResult(
                success=False,
                output={"status": "error", "error_type": "TIMEOUT", "timed_out": True, "error": err},
                error=err,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            err = f"Native browser IPC failure for '{action}': {exc}"
            return NativeBrowserResult(
                success=False,
                output={"status": "error", "error_type": "BROWSER_DISCONNECTED", "error": err},
                error=err,
            )
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


class BrowserNativeHost:
    """Chromium Native Messaging host process bridging stdio frames to user-private AF_UNIX."""

    def __init__(
        self,
        *,
        origin: str,
        allowed_origins: Optional[Iterable[str]] = None,
        socket_path: Optional[Path] = None,
        allowed_hosts: Optional[Iterable[str]] = None,
        denied_hosts: Optional[Iterable[str]] = None,
        allow_evaluate_script: Optional[bool] = None,
        stdin_stream: Optional[BinaryIO] = None,
        stdout_stream: Optional[BinaryIO] = None,
    ) -> None:
        ok, detail = validate_extension_origin(origin, allowed_origins=allowed_origins)
        if not ok:
            raise PermissionError(detail)
        self.origin = detail
        self.socket_path = Path(socket_path) if socket_path is not None else default_native_socket_path()
        self.allowed_hosts = list(allowed_hosts) if allowed_hosts is not None else None
        self.denied_hosts = list(denied_hosts) if denied_hosts is not None else None
        self.allow_evaluate_script = allow_evaluate_script
        self._stdin: BinaryIO = stdin_stream or sys.stdin.buffer
        self._stdout: BinaryIO = stdout_stream or sys.stdout.buffer
        self._write_lock = threading.Lock()
        self._pending: Dict[str, asyncio.Future] = {}
        self._completed_ids: Set[str] = set()
        self._completed_order: Deque[str] = deque()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._server: Optional[asyncio.AbstractServer] = None
        self._shutdown_event: Optional[asyncio.Event] = None

    def _record_completed_id(self, cmd_id: str) -> None:
        if cmd_id in self._completed_ids:
            return
        self._completed_ids.add(cmd_id)
        self._completed_order.append(cmd_id)
        while len(self._completed_order) > MAX_COMPLETED_IDS:
            oldest = self._completed_order.popleft()
            self._completed_ids.discard(oldest)

    def _send_to_browser(self, payload: Dict[str, Any]) -> None:
        with self._write_lock:
            write_native_message(self._stdout, payload)

    def _stdin_reader_worker(self) -> None:
        try:
            while True:
                msg = read_native_message(self._stdin)
                if msg is None:
                    break
                if self._loop is None:
                    continue
                if msg.get("type") == "ping" or (msg.get("action") == "ping" and msg.get("id") not in self._pending):
                    try:
                        self._send_to_browser({"id": msg.get("id", "ping"), "action": "pong", "success": True})
                    except Exception:
                        pass
                    continue
                msg_id = str(msg.get("id") or "")
                self._loop.call_soon_threadsafe(self._resolve_pending, msg_id, msg)
        except Exception as exc:
            logger.debug("Native stdin reader terminated: %s", exc)
        finally:
            if self._loop is not None and self._shutdown_event is not None:
                self._loop.call_soon_threadsafe(self._shutdown_event.set)

    def _resolve_pending(self, msg_id: str, msg: Dict[str, Any]) -> None:
        if not msg_id or not isinstance(msg, dict):
            return
        if msg_id in self._completed_ids:
            # Ignore replayed or stale response for an already-completed request
            return
        fut = self._pending.pop(msg_id, None)
        if fut is not None and not fut.done():
            self._record_completed_id(msg_id)
            fut.set_result(msg)

    async def handle_local_request(self, req: Dict[str, Any]) -> Dict[str, Any]:
        """Validate one local AF_UNIX request and dispatch to the connected Chromium extension."""
        ok, reason = validate_browser_command(
            req,
            allowed_hosts=self.allowed_hosts,
            denied_hosts=self.denied_hosts,
            allow_evaluate_script=self.allow_evaluate_script,
        )
        if not ok:
            return {
                "id": str(req.get("id") or ""),
                "success": False,
                "status": "error",
                "error_type": "POLICY_DENIED",
                "error": reason,
            }

        cmd_id = str(req["id"])
        if cmd_id in self._pending or cmd_id in self._completed_ids:
            return {
                "id": cmd_id,
                "success": False,
                "status": "error",
                "error_type": "REPLAY_REJECTED",
                "error": f"Duplicate or replayed browser request id '{cmd_id}' rejected.",
            }
        try:
            req_timeout = max(1.0, min(float(req.get("timeout", 15.0)), 60.0))
        except (TypeError, ValueError):
            req_timeout = 15.0
        assert self._loop is not None
        fut = self._loop.create_future()
        self._pending[cmd_id] = fut
        try:
            self._send_to_browser(req)
            reply = await asyncio.wait_for(fut, timeout=req_timeout)
            if isinstance(reply, dict) and str(req.get("action") or "").strip().lower() == "ping":
                reply = {
                    **reply,
                    "host_origin": self.origin,
                    "host_pid": os.getpid(),
                    "transport": "native_messaging",
                }
            return reply
        except asyncio.TimeoutError:
            self._record_completed_id(cmd_id)
            return {
                "id": cmd_id,
                "success": False,
                "status": "error",
                "error_type": "TIMEOUT",
                "timed_out": True,
                "error": f"Timed out awaiting extension response for '{req.get('action')}'.",
            }
        except asyncio.CancelledError:
            self._record_completed_id(cmd_id)
            raise
        except Exception as exc:
            self._record_completed_id(cmd_id)
            return {
                "id": cmd_id,
                "success": False,
                "status": "error",
                "error_type": "BROWSER_DISCONNECTED",
                "error": f"Failed forwarding command to browser extension: {exc}",
            }
        finally:
            self._pending.pop(cmd_id, None)

    @staticmethod
    def _verify_peer_uid(writer: asyncio.StreamWriter) -> bool:
        """Verify connecting AF_UNIX peer shares current OS user UID (Linux SO_PEERCRED)."""
        sock = writer.get_extra_info("socket")
        if sock is None or not hasattr(socket, "SO_PEERCRED"):
            return True
        try:
            creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            _, uid, _ = struct.unpack("3i", creds)
            return uid == os.getuid()
        except Exception:
            return False

    async def _handle_unix_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            if not self._verify_peer_uid(writer):
                err = {"success": False, "status": "error", "error": "Peer UID verification failed."}
                writer.write((json.dumps(err) + "\n").encode("utf-8"))
                await writer.drain()
                return

            raw_line = await asyncio.wait_for(reader.readline(), timeout=5.0)
            if not raw_line:
                return
            if len(raw_line) > MAX_NATIVE_MESSAGE_BYTES:
                err = {"success": False, "status": "error", "error": "Command exceeds 1 MiB frame cap."}
                writer.write((json.dumps(err) + "\n").encode("utf-8"))
                await writer.drain()
                return
            req = json.loads(raw_line.decode("utf-8"))
            resp = await self.handle_local_request(req)
            writer.write((json.dumps(resp) + "\n").encode("utf-8"))
            await writer.drain()
        except Exception as exc:
            try:
                err = {"success": False, "status": "error", "error": f"Malformed local browser IPC request: {exc}"}
                writer.write((json.dumps(err) + "\n").encode("utf-8"))
                await writer.drain()
            except Exception:
                pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    async def run(self) -> None:
        """Start AF_UNIX listener and stdio Native Messaging relay until stdin EOF."""
        self._loop = asyncio.get_running_loop()
        self._shutdown_event = asyncio.Event()

        _ensure_private_directory(self.socket_path.parent, mode=0o700, tighten=True)
        _reject_symlink(self.socket_path, label="native socket path")
        if self.socket_path.exists():
            st_sock = os.lstat(self.socket_path)
            if not stat.S_ISSOCK(st_sock.st_mode):
                raise PermissionError(f"Refusing to remove non-socket file at {self.socket_path}")
            self.socket_path.unlink()

        old_umask = os.umask(0o077)
        try:
            self._server = await asyncio.start_unix_server(
                self._handle_unix_client,
                path=str(self.socket_path),
            )
            os.chmod(self.socket_path, 0o600)
        finally:
            os.umask(old_umask)

        reader_thread = threading.Thread(target=self._stdin_reader_worker, daemon=True)
        reader_thread.start()

        try:
            await self._shutdown_event.wait()
        finally:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(ConnectionResetError("Native messaging host shutting down."))
            self._pending.clear()
            if self._server is not None:
                self._server.close()
                await self._server.wait_closed()
            if self.socket_path.exists():
                try:
                    self.socket_path.unlink()
                except OSError:
                    pass


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Entry point invoked directly by Chromium/Chrome Native Messaging."""
    args = list(sys.argv[1:] if argv is None else argv)
    origin = args[0] if args else os.environ.get("ZELYR_NATIVE_ORIGIN", "")
    try:
        host = BrowserNativeHost(origin=origin)
    except PermissionError as exc:
        sys.stderr.write(f"Native host origin denied: {exc}\n")
        return 2

    try:
        asyncio.run(host.run())
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        sys.stderr.write(f"Native host error: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
