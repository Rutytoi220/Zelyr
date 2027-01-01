import os
import re
import shlex
import shutil
import signal
import logging
import asyncio
from dataclasses import dataclass, field
from typing import List, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

_SANDBOX_SENSITIVE_ENV_RE = re.compile(
    r"(?:API_KEY|SECRET|TOKEN|PASSWORD|PASSWD|PRIVATE_KEY|CREDENTIAL|AUTH_HEADER|SESSION_KEY|AWS_ACCESS_KEY_ID|AWS_SECRET_ACCESS_KEY|OPENAI_API_KEY|ANTHROPIC_API_KEY|GEMINI_API_KEY|HF_TOKEN|GITHUB_TOKEN|GH_TOKEN|NPM_TOKEN|PYPI_TOKEN|BEARER)",
    re.IGNORECASE,
)


def _sanitized_sandbox_env() -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not _SANDBOX_SENSITIVE_ENV_RE.search(k)}
    env.setdefault("PAGER", "cat")
    env["TERM"] = "dumb"
    env.setdefault("DEBIAN_FRONTEND", "noninteractive")
    env.setdefault("CI", "1")
    env.setdefault("PYTHONUNBUFFERED", "1")
    return env


@dataclass
class SandboxPolicy:
    """Defines the execution boundaries for an untrusted payload."""
    workspace_dir: str = "/tmp/zelyr_sandbox"
    require_network: bool = False
    allow_home_read: bool = False
    bind_paths: List[str] = field(default_factory=list)
    timeout_seconds: int = 300
    max_output_bytes: int = 256 * 1024

class SandboxRunner:
    """A clean abstraction for safely executing commands within a bwrap boundary."""
    
    def __init__(self, policy: SandboxPolicy):
        self.policy = policy
        self._has_bwrap = shutil.which("bwrap") is not None
        self.last_truncated: bool = False
        self.last_timed_out: bool = False

    def _build_command(self, command: str, args: List[str]) -> List[str]:
        os.makedirs(self.policy.workspace_dir, exist_ok=True)
        if not self._has_bwrap:
            logger.warning("DEGRADED_SECURITY: bwrap is missing. Falling back to native execution.")
            try:
                from zelyr.core.events import EventBus
                # Optionally warn via bus if initialized somewhere else
            except ImportError:
                pass
            return [command] + args

        bwrap_cmd = [
            "bwrap",
            "--ro-bind", "/", "/",
            "--dev", "/dev",
            "--proc", "/proc",
            "--die-with-parent",
            "--chdir", self.policy.workspace_dir,
            "--bind", self.policy.workspace_dir, self.policy.workspace_dir
        ]

        if not self.policy.require_network:
            bwrap_cmd.append("--unshare-net")
            
        for path in self.policy.bind_paths:
            # Blindly bind mounting provided paths; caller must validate them.
            bwrap_cmd.extend(["--bind", path, path])

        if self.policy.allow_home_read:
            home = str(os.path.expanduser("~"))
            bwrap_cmd.extend(["--ro-bind", home, home])

        bwrap_cmd.extend(["--", command] + args)
        return bwrap_cmd

    async def run_async(self, command: str, *args: str) -> Tuple[int, str, str]:
        """
        Executes the command asynchronously under the defined SandboxPolicy.
        Returns (exit_code, stdout, stderr).
        """
        self.last_truncated = False
        self.last_timed_out = False
        full_args = list(args)
        cmd_list = self._build_command(command, full_args)
        safe_env = _sanitized_sandbox_env()
        start_new_session = hasattr(os, "setsid")
        max_bytes = max(4096, int(getattr(self.policy, "max_output_bytes", 256 * 1024) or (256 * 1024)))

        if len(args) == 0 and " " in command and not self._has_bwrap:
            proc = await asyncio.create_subprocess_shell(
                command,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self.policy.workspace_dir,
                env=safe_env,
                start_new_session=start_new_session,
            )
        else:
            proc = await asyncio.create_subprocess_exec(
                *cmd_list,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self.policy.workspace_dir if not self._has_bwrap else None,
                env=safe_env,
                start_new_session=start_new_session,
            )

        out_buf = bytearray()
        err_buf = bytearray()
        trunc_flags = {"out": False, "err": False}

        async def _read_bounded(
            stream: Optional[asyncio.StreamReader],
            buf: bytearray,
            flag_key: str,
        ) -> None:
            if stream is None:
                return
            try:
                while True:
                    chunk = await stream.read(65536)
                    if not chunk:
                        break
                    if len(buf) < max_bytes:
                        remaining = max_bytes - len(buf)
                        if len(chunk) > remaining:
                            trunc_flags[flag_key] = True
                        buf.extend(chunk[:remaining])
                    else:
                        trunc_flags[flag_key] = True
            except (asyncio.CancelledError, Exception):
                pass

        async def _reap_proc() -> None:
            has_pg = hasattr(os, "killpg") and hasattr(os, "getpgid")
            try:
                if has_pg:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                else:
                    proc.terminate()
            except (OSError, ProcessLookupError):
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=1.5)
            except (asyncio.TimeoutError, TimeoutError):
                try:
                    if has_pg:
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    else:
                        proc.kill()
                except (OSError, ProcessLookupError):
                    pass
                try:
                    await proc.wait()
                except Exception:
                    pass

        stdout_task = asyncio.create_task(_read_bounded(proc.stdout, out_buf, "out"))
        stderr_task = asyncio.create_task(_read_bounded(proc.stderr, err_buf, "err"))
        wait_task = asyncio.create_task(proc.wait())
        try:
            # Wait for the direct subprocess to exit (bounded by timeout_seconds).
            # If a backgrounded child (e.g. `waybar &`) inherited stdout/stderr pipes,
            # give the readers a short drain grace period instead of blocking until timeout.
            await asyncio.wait_for(asyncio.shield(wait_task), timeout=self.policy.timeout_seconds)
            _done, pending = await asyncio.wait({stdout_task, stderr_task}, timeout=0.25)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
                # Close inherited pipe transports so asyncio does not complain on loop shutdown.
                transport = getattr(proc, "_transport", None)
                if transport is not None:
                    try:
                        for fd in (1, 2):
                            pipe = transport.get_pipe_transport(fd)
                            if pipe is not None:
                                pipe.close()
                    except Exception:
                        pass

            self.last_truncated = bool(trunc_flags["out"] or trunc_flags["err"])
            return (
                proc.returncode if proc.returncode is not None else -1,
                bytes(out_buf).decode(errors="replace"),
                bytes(err_buf).decode(errors="replace"),
            )
        except asyncio.TimeoutError:
            self.last_timed_out = True
            for task in (wait_task, stdout_task, stderr_task):
                task.cancel()
            await asyncio.gather(wait_task, stdout_task, stderr_task, return_exceptions=True)
            await _reap_proc()
            return -1, "", f"Execution timed out after {self.policy.timeout_seconds} seconds."
        except asyncio.CancelledError:
            for task in (wait_task, stdout_task, stderr_task):
                task.cancel()
            await asyncio.gather(wait_task, stdout_task, stderr_task, return_exceptions=True)
            await _reap_proc()
            raise

    def run_bash_script(self, script_body: str) -> str:
        """Helper backward-compatibility wrapper used for converting string commands."""
        # For legacy `wrap_bash_command` compatibility if still needed
        cmd_list = self._build_command("bash", ["-c", script_body])
        return " ".join(shlex.quote(a) for a in cmd_list)

# Backward compatibility wrapper for old references
def wrap_bash_command(command: str, require_network: bool = False, workspace_dir: str = "/tmp/zelyr_sandbox") -> str:
    policy = SandboxPolicy(workspace_dir=workspace_dir, require_network=require_network)
    runner = SandboxRunner(policy)
    return runner.run_bash_script(command)
