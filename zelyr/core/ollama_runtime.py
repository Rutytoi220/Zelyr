"""Cross-platform, zero-Qt Ollama detection, auto-start, and explicit install helper.

Shared by the CLI REPL, the Qt health monitor, the HTTP gateway, and the
native orchestrator so headless/Tauri/Windows setups never import ``PySide6``
just to detect or start Ollama.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
_DOWNLOAD_URLS: Dict[str, str] = {
    "linux": "https://ollama.com/download/linux",
    "darwin": "https://ollama.com/download/mac",
    "win32": "https://ollama.com/download/windows",
}


def _clean_base_url(base_url: Optional[str]) -> str:
    return (base_url or DEFAULT_OLLAMA_URL).rstrip("/")


def is_local_ollama_url(base_url: Optional[str]) -> bool:
    """Return True when *base_url* targets localhost on the default Ollama port."""
    try:
        parsed = urlparse(_clean_base_url(base_url))
        host = (parsed.hostname or "").lower()
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        return host in ("127.0.0.1", "localhost", "::1") and port == 11434
    except Exception:
        return False


def _platform_key() -> str:
    plat = sys.platform.lower()
    if plat.startswith("win"):
        return "win32"
    if plat == "darwin":
        return "darwin"
    return "linux"


def find_ollama_binary() -> Optional[str]:
    """Locate the Ollama executable on PATH or standard Windows install directories."""
    found = shutil.which("ollama")
    if found:
        return found
    if _platform_key() == "win32":
        local_app = os.environ.get("LOCALAPPDATA", "")
        candidates = []
        if local_app:
            base = Path(local_app) / "Programs" / "Ollama"
            candidates.extend([base / "ollama.exe", base / "ollama app.exe"])
        prog_files = os.environ.get("PROGRAMFILES", "")
        if prog_files:
            base = Path(prog_files) / "Ollama"
            candidates.extend([base / "ollama.exe", base / "ollama app.exe"])
        for candidate in candidates:
            if candidate.is_file():
                return str(candidate)
    return None


def _ping_ollama(base_url: str, timeout_s: float = 1.0) -> bool:
    try:
        req = urllib.request.Request(f"{_clean_base_url(base_url)}/api/version", method="GET")
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return getattr(resp, "status", 0) == 200
    except Exception:
        return False


def _install_hint() -> str:
    plat = _platform_key()
    if plat == "win32":
        return "Install Ollama via 'winget install --id Ollama.Ollama -e' or https://ollama.com/download/windows"
    if plat == "darwin":
        return "Install Ollama via 'brew install ollama' or https://ollama.com/download/mac"
    return "Install Ollama via 'curl -fsSL https://ollama.com/install.sh | sh' or https://ollama.com/download/linux"


def get_ollama_status(base_url: Optional[str] = None) -> Dict[str, Any]:
    """Return structured status for local Ollama without starting or installing anything."""
    clean_url = _clean_base_url(base_url)
    binary = find_ollama_binary()
    running = _ping_ollama(clean_url, timeout_s=1.0)
    plat = _platform_key()
    return {
        "installed": bool(binary),
        "running": bool(running),
        "binary_path": binary,
        "base_url": clean_url,
        "download_url": _DOWNLOAD_URLS.get(plat, "https://ollama.com/download"),
        "install_hint": _install_hint(),
    }


def spawn_ollama_service(binary_path: Optional[str] = None) -> bool:
    """Spawn the Ollama daemon non-blockingly using platform-appropriate flags."""
    plat = _platform_key()
    binary = binary_path or find_ollama_binary()

    if plat == "linux":
        try:
            res = subprocess.run(
                ["systemctl", "--user", "is-enabled", "ollama"],
                capture_output=True,
                text=True,
                timeout=3.0,
            )
            if "enabled" in (res.stdout or "") or "disabled" in (res.stdout or ""):
                subprocess.run(
                    ["systemctl", "--user", "start", "ollama"],
                    check=False,
                    timeout=5.0,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return True
        except (FileNotFoundError, OSError, subprocess.SubprocessError):
            pass

        if not binary:
            return False
        try:
            subprocess.Popen(
                [binary, "serve"],
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        except Exception as exc:
            logger.error("Failed to spawn ollama serve on Linux: %s", exc)
            return False

    if plat == "darwin":
        try:
            if Path("/Applications/Ollama.app").exists():
                subprocess.Popen(
                    ["open", "-a", "Ollama"],
                    start_new_session=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return True
        except Exception as exc:
            logger.debug("open -a Ollama failed: %s", exc)
        if not binary:
            return False
        try:
            subprocess.Popen(
                [binary, "serve"],
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        except Exception as exc:
            logger.error("Failed to spawn ollama serve on macOS: %s", exc)
            return False

    # Windows: detached process group without POSIX start_new_session.
    if not binary:
        return False
    creationflags = (
        getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    )
    try:
        subprocess.Popen(
            [binary, "serve"],
            creationflags=creationflags,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except Exception as exc:
        logger.error("Failed to spawn ollama serve on Windows: %s", exc)
        return False


def ensure_ollama_running(
    base_url: str = DEFAULT_OLLAMA_URL,
    timeout_s: float = 8.0,
) -> bool:
    """Check if Ollama is responsive; if not and installed, spawn it and wait up to *timeout_s*."""
    clean_url = _clean_base_url(base_url)
    if _ping_ollama(clean_url, timeout_s=1.0):
        return True
    binary = find_ollama_binary()
    if not binary:
        return False
    if not spawn_ollama_service(binary):
        return False

    deadline = time.monotonic() + max(0.5, float(timeout_s))
    while time.monotonic() < deadline:
        time.sleep(0.5)
        if _ping_ollama(clean_url, timeout_s=1.0):
            return True
    return False


def install_ollama() -> Dict[str, Any]:
    """Explicitly install Ollama when triggered by the user. Never called silently on startup."""
    import webbrowser

    plat = _platform_key()
    download_url = _DOWNLOAD_URLS.get(plat, "https://ollama.com/download")

    if find_ollama_binary():
        return {
            "ok": True,
            "installed": True,
            "message": "Ollama is already installed.",
            "download_url": download_url,
        }

    if plat == "linux":
        curl = shutil.which("curl")
        sh = shutil.which("sh")
        if not curl or not sh:
            return {
                "ok": False,
                "installed": False,
                "error": "missing_prerequisites",
                "message": "curl and sh are required to install Ollama automatically.",
                "download_url": download_url,
            }
        try:
            proc = subprocess.run(
                [sh, "-c", "curl -fsSL https://ollama.com/install.sh | sh"],
                capture_output=True,
                text=True,
                timeout=300,
                stdin=subprocess.DEVNULL,
            )
            if proc.returncode == 0 and find_ollama_binary():
                return {
                    "ok": True,
                    "installed": True,
                    "message": "Ollama installed successfully.",
                    "download_url": download_url,
                }
            err_tail = ((proc.stderr or "") + (proc.stdout or "")).strip()[-300:]
            if "sudo" in err_tail.lower() or "password" in err_tail.lower():
                return {
                    "ok": False,
                    "installed": False,
                    "error": "sudo_required",
                    "message": (
                        "Automatic install needs sudo access. Run "
                        "'curl -fsSL https://ollama.com/install.sh | sh' in your terminal."
                    ),
                    "download_url": download_url,
                }
            return {
                "ok": False,
                "installed": False,
                "error": "install_failed",
                "message": err_tail or f"Ollama installer exited with code {proc.returncode}.",
                "download_url": download_url,
            }
        except Exception as exc:
            return {
                "ok": False,
                "installed": False,
                "error": "install_error",
                "message": f"Failed to run Ollama installer: {exc}",
                "download_url": download_url,
            }

    if plat == "darwin":
        brew = shutil.which("brew")
        if brew:
            try:
                proc = subprocess.run(
                    [brew, "install", "ollama"],
                    capture_output=True,
                    text=True,
                    timeout=300,
                    stdin=subprocess.DEVNULL,
                )
                if proc.returncode == 0:
                    return {
                        "ok": True,
                        "installed": True,
                        "message": "Ollama installed via Homebrew.",
                        "download_url": download_url,
                    }
            except Exception as exc:
                logger.warning("brew install ollama failed: %s", exc)
        try:
            webbrowser.open(download_url)
        except Exception:
            pass
        return {
            "ok": False,
            "installed": False,
            "error": "manual_download_opened",
            "message": f"Opened {download_url} to install Ollama manually.",
            "download_url": download_url,
        }

    # Windows
    winget = shutil.which("winget")
    if winget:
        try:
            proc = subprocess.run(
                [
                    winget,
                    "install",
                    "--id",
                    "Ollama.Ollama",
                    "-e",
                    "--silent",
                    "--accept-package-agreements",
                    "--accept-source-agreements",
                ],
                capture_output=True,
                text=True,
                timeout=300,
                stdin=subprocess.DEVNULL,
            )
            if proc.returncode == 0:
                return {
                    "ok": True,
                    "installed": True,
                    "message": "Ollama installed via winget.",
                    "download_url": download_url,
                }
        except Exception as exc:
            logger.warning("winget install Ollama failed: %s", exc)
    try:
        webbrowser.open(download_url)
    except Exception:
        pass
    return {
        "ok": False,
        "installed": False,
        "error": "manual_download_opened",
        "message": f"Opened {download_url} to install Ollama manually.",
        "download_url": download_url,
    }


__all__ = [
    "DEFAULT_OLLAMA_URL",
    "ensure_ollama_running",
    "find_ollama_binary",
    "get_ollama_status",
    "install_ollama",
    "is_local_ollama_url",
    "spawn_ollama_service",
]
