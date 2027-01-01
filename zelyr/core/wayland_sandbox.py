"""Opt-in isolated headless Wayland sandbox for safe GUI testing/automation.

Spawns a private headless compositor (preferring ``Hyprland``, then ``cage``,
then ``weston``) inside an isolated ``0o700`` ``XDG_RUNTIME_DIR`` so actions
never collide with the user's live desktop or ``waybar.service``.

Never falls back to X11 / ``Xvfb`` / ``noVNC``. Fails closed with a structured
error when no supported headless Wayland compositor is installed.
"""

from __future__ import annotations

import logging
import os
import shutil
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from zelyr.core.sandbox import _sanitized_sandbox_env

logger = logging.getLogger(__name__)

BACKEND_PRIORITY: Tuple[str, ...] = ("weston", "cage", "Hyprland")
_MINIMAL_HYPRLAND_CONFIG = (
    "# Isolated headless Zelyr sandbox config (do not exec user startup apps).\n"
    "monitor=,1280x720@60,0x0,1\n"
    "misc {\n"
    "  disable_hyprland_logo = true\n"
    "  disable_splash_rendering = true\n"
    "}\n"
)


class HeadlessWaylandError(RuntimeError):
    """Structured error raised when an isolated headless Wayland session cannot start."""

    def __init__(self, code: str, message: str, *, install_hint: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.install_hint = install_hint

    def to_dict(self) -> Dict[str, str]:
        return {
            "code": self.code,
            "message": self.message,
            "install_hint": self.install_hint,
        }


def detect_headless_backends(
    preferred: Optional[Sequence[str]] = None,
) -> List[Tuple[str, str]]:
    """Return all installed ``(backend_name, executable_path)`` pairs in priority order."""
    candidates = tuple(preferred) if preferred is not None else BACKEND_PRIORITY
    found: List[Tuple[str, str]] = []
    for name in candidates:
        path = shutil.which(name)
        if path:
            found.append((name, path))
    return found


def detect_headless_backend(
    preferred: Optional[Sequence[str]] = None,
) -> Optional[Tuple[str, str]]:
    """Return ``(backend_name, executable_path)`` for the first installed compositor."""
    found = detect_headless_backends(preferred)
    return found[0] if found else None


def _build_compositor_cmd(backend: str, executable: str, runtime_dir: Path) -> List[str]:
    if backend == "Hyprland":
        cfg_path = runtime_dir / "hyprland.conf"
        cfg_path.write_text(_MINIMAL_HYPRLAND_CONFIG, encoding="utf-8")
        try:
            os.chmod(cfg_path, 0o600)
        except OSError:
            pass
        return [executable, "-c", str(cfg_path)]
    if backend == "weston":
        return [executable, "--backend=headless-backend.so", "--no-config"]
    if backend == "cage":
        return [executable, "--", "sleep", "3600"]
    raise HeadlessWaylandError(
        "unsupported_backend",
        f"Unsupported headless Wayland backend: {backend!r}",
    )


def _find_wayland_socket(runtime_dir: Path) -> Optional[str]:
    """Return the first ``wayland-*`` socket filename created inside *runtime_dir*."""
    try:
        for entry in sorted(runtime_dir.iterdir()):
            name = entry.name
            if name.startswith("wayland-") and not name.endswith(".lock"):
                return name
    except OSError:
        pass
    return None


def _find_hyprland_signature(runtime_dir: Path) -> Optional[str]:
    """Discover an isolated ``HYPRLAND_INSTANCE_SIGNATURE`` under *runtime_dir*."""
    hypr_dir = runtime_dir / "hypr"
    if not hypr_dir.is_dir():
        return None
    try:
        for entry in sorted(hypr_dir.iterdir()):
            if entry.is_dir() and (entry / ".socket.sock").exists():
                return entry.name
    except OSError:
        pass
    return None


def _build_isolated_env(runtime_dir: Path) -> Dict[str, str]:
    """Construct a sanitized environment completely decoupled from the live desktop."""
    env = _sanitized_sandbox_env()
    for inherited in ("WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE", "DISPLAY"):
        env.pop(inherited, None)
    env["XDG_RUNTIME_DIR"] = str(runtime_dir)
    env["WLR_BACKENDS"] = "headless"
    env["WLR_LIBINPUT_NO_DEVICES"] = "1"
    env["WLR_RENDERER_ALLOW_SOFTWARE"] = "1"
    # Aquamarine-based Hyprland ignores WLR_BACKENDS; set AQ_BACKENDS as well.
    env["AQ_BACKENDS"] = "headless"
    return env


@dataclass
class HeadlessWaylandSession:
    """Context-managed isolated headless Wayland compositor session."""

    backend: Optional[str] = None
    startup_timeout: float = 8.0
    shutdown_timeout: float = 2.0
    _proc: Optional[subprocess.Popen[bytes]] = field(default=None, init=False, repr=False)
    _runtime_dir: Optional[Path] = field(default=None, init=False)
    _wayland_display: Optional[str] = field(default=None, init=False)
    _hyprland_sig: Optional[str] = field(default=None, init=False)
    _active_backend: Optional[str] = field(default=None, init=False)

    @property
    def runtime_dir(self) -> Optional[Path]:
        return self._runtime_dir

    @property
    def wayland_display(self) -> Optional[str]:
        return self._wayland_display

    @property
    def hyprland_signature(self) -> Optional[str]:
        return self._hyprland_sig

    @property
    def active_backend(self) -> Optional[str]:
        return self._active_backend

    def env_overrides(self) -> Dict[str, str]:
        """Return isolated env vars for child GUI processes targeting this sandbox."""
        if self._runtime_dir is None or self._wayland_display is None:
            raise HeadlessWaylandError(
                "not_running",
                "Headless Wayland session is not running.",
            )
        overrides: Dict[str, str] = {
            "XDG_RUNTIME_DIR": str(self._runtime_dir),
            "WAYLAND_DISPLAY": self._wayland_display,
        }
        if self._hyprland_sig:
            overrides["HYPRLAND_INSTANCE_SIGNATURE"] = self._hyprland_sig
        return overrides

    def _start_single(self, backend_name: str, executable: str) -> None:
        self._active_backend = backend_name
        tmp_dir = Path(tempfile.mkdtemp(prefix="zelyr-wl-"))
        os.chmod(tmp_dir, 0o700)
        self._runtime_dir = tmp_dir

        try:
            cmd = _build_compositor_cmd(backend_name, executable, tmp_dir)
            env = _build_isolated_env(tmp_dir)
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
                start_new_session=True,
            )

            deadline = time.monotonic() + max(0.5, float(self.startup_timeout))
            while time.monotonic() < deadline:
                if self._proc.poll() is not None:
                    raise HeadlessWaylandError(
                        "compositor_exited",
                        f"Headless {backend_name} exited early with code {self._proc.returncode}.",
                    )
                sock = _find_wayland_socket(tmp_dir)
                if sock:
                    self._wayland_display = sock
                    if backend_name == "Hyprland":
                        # Give Hyprland a brief window to publish its isolated IPC socket.
                        sig_deadline = min(deadline, time.monotonic() + 1.0)
                        while time.monotonic() < sig_deadline:
                            sig = _find_hyprland_signature(tmp_dir)
                            if sig:
                                self._hyprland_sig = sig
                                break
                            time.sleep(0.05)
                    return
                time.sleep(0.05)

            raise HeadlessWaylandError(
                "startup_timeout",
                f"Timed out waiting for headless {backend_name} Wayland socket in {tmp_dir}.",
            )
        except Exception:
            self.stop()
            raise

    def start(self) -> "HeadlessWaylandSession":
        if self._proc is not None and self._proc.poll() is None:
            return self

        preferred = (self.backend,) if self.backend else BACKEND_PRIORITY
        candidates = detect_headless_backends(preferred)
        if not candidates:
            names = ", ".join(preferred)
            raise HeadlessWaylandError(
                "no_backend",
                f"No supported headless Wayland compositor found ({names}). "
                "Refusing to fall back to X11/Xvfb/noVNC.",
                install_hint=(
                    "Install one of: weston, cage, or hyprland "
                    "(e.g. 'sudo pacman -S weston' or 'sudo apt install weston')."
                ),
            )

        errors: List[Tuple[str, HeadlessWaylandError]] = []
        for backend_name, executable in candidates:
            try:
                self._start_single(backend_name, executable)
                return self
            except HeadlessWaylandError as exc:
                errors.append((backend_name, exc))
                # Explicit backend requested: fail closed with no silent fallback.
                if self.backend or exc.code not in ("compositor_exited", "startup_timeout"):
                    raise

        summary = "; ".join(f"{name}: {err.message}" for name, err in errors)
        last_code = errors[-1][1].code if errors else "startup_failed"
        raise HeadlessWaylandError(
            last_code,
            f"All headless Wayland backends failed ({summary}).",
            install_hint="Install weston or cage for reliable nested headless execution.",
        )

    def stop(self) -> None:
        """Terminate the compositor process group and delete the temp runtime directory."""
        proc = self._proc
        self._proc = None
        if proc is not None:
            has_pg = hasattr(os, "killpg") and hasattr(os, "getpgid")
            try:
                if proc.poll() is None:
                    if has_pg:
                        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                    else:
                        proc.terminate()
                    try:
                        proc.wait(timeout=max(0.1, float(self.shutdown_timeout)))
                    except subprocess.TimeoutExpired:
                        if has_pg:
                            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                        else:
                            proc.kill()
                        proc.wait(timeout=2.0)
            except (OSError, ProcessLookupError):
                pass
            except Exception as exc:
                logger.debug("Error stopping headless Wayland compositor: %s", exc)

        if self._runtime_dir is not None:
            try:
                shutil.rmtree(self._runtime_dir, ignore_errors=True)
            finally:
                self._runtime_dir = None
        self._wayland_display = None
        self._hyprland_sig = None

    def __enter__(self) -> "HeadlessWaylandSession":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()


__all__ = [
    "BACKEND_PRIORITY",
    "HeadlessWaylandError",
    "HeadlessWaylandSession",
    "detect_headless_backend",
    "detect_headless_backends",
]
