"""Decoupled external MCP / Unix-socket plugin bridge for ``Rutytoi220/spotless`` (Path A).

Keeps Python environments strictly isolated (never imports torch/spotless directly
into Zelyr's runtime). Talks to ``$XDG_RUNTIME_DIR/spotless.sock`` using Spotless's
newline-delimited JSON protocol (``{"cmd": "...", "args": {...}}``) or exposes the
``spotless serve-mcp`` command spec with ``SPOTLESS_DRY_RUN=1`` enforced by default.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

SPOTLESS_SAFE_VRAM_LIMIT_GB = 7.2
DEFAULT_SPOTLESS_PLUGINS = "arms"


def default_spotless_socket_path() -> Path:
    """Resolve the Spotless warm Unix-socket path."""
    override = os.environ.get("SPOTLESS_SOCKET", "").strip()
    if override:
        return Path(os.path.expanduser(override))
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if runtime_dir:
        return Path(runtime_dir) / "spotless.sock"
    return Path("/tmp/spotless.sock")


def is_dry_run_enforced(explicit_dry_run: Optional[bool] = None) -> bool:
    """Return True whenever dry-run safety mode must be enforced (default: True)."""
    env_val = os.environ.get("SPOTLESS_DRY_RUN", "1").strip().lower()
    env_dry = env_val not in ("0", "false", "no", "off")
    if env_dry:
        return True
    if explicit_dry_run is None:
        return True
    return bool(explicit_dry_run)


def build_spotless_mcp_command(
    *,
    spotless_dir: Optional[str] = None,
    plugins: str = DEFAULT_SPOTLESS_PLUGINS,
    dry_run: bool = True,
) -> Dict[str, Any]:
    """Build an isolated ``spotless serve-mcp`` invocation spec (never merges venvs)."""
    eff_dry = "1" if is_dry_run_enforced(dry_run) else "0"
    env = {
        "SPOTLESS_PLUGINS": str(plugins or DEFAULT_SPOTLESS_PLUGINS).strip() or DEFAULT_SPOTLESS_PLUGINS,
        "SPOTLESS_DRY_RUN": eff_dry,
    }
    target_dir = spotless_dir or str(Path.home() / "Projects" / "spotless")
    if shutil.which("spotless"):
        cmd = ["spotless", "serve-mcp"]
    else:
        cmd = ["uv", "run", "--directory", target_dir, "--extra", "mcp", "spotless", "serve-mcp"]
    return {"command": cmd, "env": env}


def auto_select_spotless_tier(vram_gb: Optional[float] = None) -> str:
    """Select the recommended Spotless grounding tier for available GPU VRAM."""
    detected = vram_gb
    if detected is None:
        detected = _detect_total_vram_gb()
    if detected is None or detected < 6.0:
        return "at-spi2-tiny"
    if detected <= 10.0:
        return "4b-nf4"
    return "large"


def _detect_total_vram_gb() -> Optional[float]:
    nvidia_smi = shutil.which("nvidia-smi")
    if not nvidia_smi:
        return None
    try:
        proc = subprocess.run(
            [nvidia_smi, "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if proc.returncode != 0:
            return None
        first = (proc.stdout or "").strip().splitlines()[0].strip()
        return round(float(first) / 1024.0, 2)
    except Exception:
        return None


def _detect_used_vram_gb() -> Optional[float]:
    nvidia_smi = shutil.which("nvidia-smi")
    if not nvidia_smi:
        return None
    try:
        proc = subprocess.run(
            [nvidia_smi, "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if proc.returncode != 0:
            return None
        first = (proc.stdout or "").strip().splitlines()[0].strip()
        return round(float(first) / 1024.0, 2)
    except Exception:
        return None


def check_vram_safety(
    *,
    used_vram_gb: Optional[float] = None,
    estimated_spotless_gb: float = 2.0,
    limit_gb: float = SPOTLESS_SAFE_VRAM_LIMIT_GB,
    active_local_model: Optional[str] = None,
) -> Dict[str, Any]:
    """Check whether invoking Spotless risks exceeding the safe 8 GB VRAM envelope."""
    used = used_vram_gb if used_vram_gb is not None else _detect_used_vram_gb()
    if used is None:
        return {"safe": True, "used_vram_gb": None, "warning": None}
    projected = round(used + max(0.0, estimated_spotless_gb), 2)
    if projected > limit_gb:
        model_note = f" while '{active_local_model}' is resident" if active_local_model else ""
        return {
            "safe": False,
            "used_vram_gb": used,
            "projected_vram_gb": projected,
            "limit_gb": limit_gb,
            "warning": (
                f"VRAM pressure warning: {used:.2f} GB used{model_note} "
                f"(projected {projected:.2f} GB > {limit_gb:.2f} GB safe limit). "
                "Consider stopping idle Spotless daemon or unloading the local GPU model."
            ),
        }
    return {
        "safe": True,
        "used_vram_gb": used,
        "projected_vram_gb": projected,
        "limit_gb": limit_gb,
        "warning": None,
    }


def evict_spotless_daemon(pid: Optional[int]) -> bool:
    """Send SIGTERM to an idle Spotless daemon PID to free VRAM cleanly."""
    if pid is None or pid <= 0:
        return False
    try:
        os.kill(int(pid), signal.SIGTERM)
        return True
    except OSError:
        return False


def format_latent_summary_if_enabled(
    latent_state: Optional[Dict[str, Any]],
    *,
    enable_translator: bool = False,
) -> Optional[str]:
    """Optional disabled-by-default hook for plain-English latent state summaries.

    Note: ``~/Projects/spotless-latent-engine`` currently contains only the 6.43M-param
    ``best_latent_adapter.pt`` refiner/verbalizer bridge (no standalone ~600M translator
    checkpoint), so this returns a clear metadata note when enabled.
    """
    if not enable_translator or not latent_state:
        return None
    if isinstance(latent_state.get("summary"), str) and latent_state["summary"].strip():
        return latent_state["summary"].strip()
    return "Latent translator disabled/unavailable (no standalone ~600M translator checkpoint installed)."


@dataclass
class SpotlessClient:
    """Thin Unix-socket JSON-lines client for Spotless ``daemon.py``."""

    socket_path: Optional[Path] = None
    timeout: float = 10.0
    dry_run: bool = True
    enable_latent_translator: bool = False

    def _effective_socket(self) -> Path:
        return Path(self.socket_path) if self.socket_path is not None else default_spotless_socket_path()

    def request(self, cmd: str, args: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        sock_path = self._effective_socket()
        if not sock_path.exists():
            return {
                "ok": False,
                "error_type": "SPOTLESS_DAEMON_DOWN",
                "error": (
                    f"Spotless socket not found at {sock_path}. "
                    "Start it with `SPOTLESS_PLUGINS=arms SPOTLESS_DRY_RUN=1 spotless daemon`."
                ),
            }
        if not hasattr(socket, "AF_UNIX"):
            return {"ok": False, "error": "AF_UNIX sockets are not supported on this platform."}
        payload = (json.dumps({"cmd": cmd, "args": args or {}}) + "\n").encode("utf-8")
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as cli:
                cli.settimeout(self.timeout)
                cli.connect(str(sock_path))
                cli.sendall(payload)
                chunks: list[bytes] = []
                while True:
                    buf = cli.recv(65536)
                    if not buf:
                        break
                    chunks.append(buf)
                    if b"\n" in buf:
                        break
            raw = b"".join(chunks).decode("utf-8").strip()
            if not raw:
                return {"ok": False, "error": "Spotless daemon closed connection without replying."}
            return json.loads(raw)
        except Exception as exc:
            return {
                "ok": False,
                "error_type": "SPOTLESS_IPC_ERROR",
                "error": f"Failed communicating with Spotless daemon at {sock_path}: {exc}",
            }

    def capture_frame(
        self,
        *,
        save_path: Optional[str] = None,
        region: Optional[Dict[str, int]] = None,
    ) -> Dict[str, Any]:
        """Expose ``spotless_capture_frame`` via the warm Unix socket."""
        args: Dict[str, Any] = {}
        if save_path:
            args["save_path"] = save_path
        if region is not None:
            args["region"] = region
        return self.request("capture", args)

    def locate(self, target_prompt: str) -> Dict[str, Any]:
        """Expose ``spotless_locate``, highlighting AT-SPI2 ``source`` metadata when present."""
        res = self.request("locate", {"target_prompt": str(target_prompt or "")})
        if res.get("ok") and isinstance(res.get("source"), str):
            res = {**res, "preferred_source": res["source"]}
        summary = format_latent_summary_if_enabled(
            res.get("latent_state") if isinstance(res.get("latent_state"), dict) else None,
            enable_translator=self.enable_latent_translator,
        )
        if summary:
            res = {**res, "latent_summary": summary}
        return res

    def act(
        self,
        x: float,
        y: float,
        action: str = "click",
        *,
        dry_run: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Expose ``spotless_act`` with ``SPOTLESS_DRY_RUN=1`` enforced by default."""
        eff_dry = is_dry_run_enforced(self.dry_run if dry_run is None else dry_run)
        if not eff_dry:
            return {
                "ok": False,
                "error_type": "DRY_RUN_ENFORCED",
                "error": (
                    "Autonomous live clicking is blocked while SPOTLESS_DRY_RUN=1. "
                    "Use dry_run=True to generate a preview PNG."
                ),
            }
        return self.request(
            "act",
            {"x": float(x), "y": float(y), "action": str(action or "click"), "dry_run": True},
        )
