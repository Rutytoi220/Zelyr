"""Event-driven multi-step workflow engine for Zelyr.

Declarative pipelines live in ``<config_dir>/workflows/<name>.json`` (0o600) and
support four node types:

* ``tool``       – deterministic tool call gated by ``ExecutionPolicyEngine``
* ``trajectory`` – zero-LLM replay of a cached SKILL.md trajectory
* ``llm``        – focused reasoning step over prior node outputs
* ``branch``     – deterministic condition routing (contains/equals/regex/exit_code)

Runs are appended to ``<config_dir>/workflow_runs.jsonl`` (0o600) for inspection.
Triggers: ``schedule``, ``file_change`` (mtime+sha256 polling) and ``webhook``
(loopback HTTP with a 0o600 token).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional

WORKFLOWS_DIRNAME = "workflows"
WORKFLOW_RUNS_FILENAME = "workflow_runs.jsonl"
WORKFLOW_STATE_FILENAME = "workflow_state.json"
WEBHOOK_TOKEN_FILENAME = "webhook_token"

_TEMPLATE_RE = re.compile(r"\{\{\s*([^}]+?)\s*\}\}")
_MAX_NODE_STEPS = 40


def _resolve_root(config_dir: Optional[Any] = None) -> Path:
    if config_dir is not None:
        return Path(config_dir).expanduser()
    from zelyr.compat import config_dir as _cfg_dir

    return Path(_cfg_dir()).expanduser()


def _write_private_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        import os

        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        import os

        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(path)
    try:
        import os

        os.chmod(path, 0o600)
    except OSError:
        pass


def _append_private_jsonl(path: Path, record: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        import os

        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(dict(record), ensure_ascii=False) + "\n")
    try:
        import os

        os.chmod(path, 0o600)
    except OSError:
        pass


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


class WorkflowStore:
    """Read/write declarative workflow definitions and run history."""

    def __init__(self, config_dir: Optional[Any] = None) -> None:
        self.config_dir = _resolve_root(config_dir)
        self.dir = self.config_dir / WORKFLOWS_DIRNAME
        self.runs_path = self.config_dir / WORKFLOW_RUNS_FILENAME
        self.state_path = self.config_dir / WORKFLOW_STATE_FILENAME

    def names(self) -> List[str]:
        if not self.dir.is_dir():
            return []
        return sorted(p.stem for p in self.dir.glob("*.json") if p.is_file())

    def path_for(self, name: str) -> Path:
        clean = str(name or "").strip()
        if not clean or "/" in clean or "\\" in clean or ".." in clean or "\x00" in clean:
            raise ValueError(f"Invalid workflow name {name!r}.")
        return self.dir / f"{clean}.json"

    def load(self, name: str) -> Dict[str, Any]:
        path = self.path_for(name)
        data = _read_json(path, None)
        if not isinstance(data, dict):
            raise ValueError(f"Workflow '{name}' not found or invalid.")
        data.setdefault("name", path.stem)
        return data

    def save(self, name: str, data: Mapping[str, Any]) -> Path:
        path = self.path_for(name)
        payload = dict(data)
        payload["name"] = path.stem
        _write_private_json(path, payload)
        return path

    def create(self, name: str, data: Optional[Mapping[str, Any]] = None, *, overwrite: bool = False) -> Path:
        path = self.path_for(name)
        if path.exists() and not overwrite:
            return path
        if data is None:
            data = {
                "name": path.stem,
                "description": "Describe what this workflow does.",
                "trigger": {"type": "schedule", "schedule": "every 1h"},
                "nodes": [
                    {
                        "id": "check",
                        "type": "tool",
                        "tool": "execute_command",
                        "args": {"command": "echo workflow-ready"},
                    }
                ],
                "start": "check",
            }
        return self.save(path.stem, data)

    def history(self, limit: int = 20) -> List[Dict[str, Any]]:
        if not self.runs_path.is_file():
            return []
        records: List[Dict[str, Any]] = []
        try:
            for line in self.runs_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    parsed = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    records.append(parsed)
        except OSError:
            return []
        return records[-max(1, int(limit)) :]

    def append_run(self, record: Mapping[str, Any]) -> None:
        _append_private_jsonl(self.runs_path, record)

    def read_state(self) -> Dict[str, Any]:
        data = _read_json(self.state_path, {})
        return data if isinstance(data, dict) else {}

    def write_state(self, state: Mapping[str, Any]) -> None:
        _write_private_json(self.state_path, dict(state))


def interpolate(value: Any, steps: Mapping[str, Mapping[str, Any]], extra: Optional[Mapping[str, Any]] = None) -> Any:
    """Recursively expand ``{{steps.<id>.<field>}}`` / ``{{<key>}}`` templates."""
    context: Dict[str, str] = {}
    for step_id, result in steps.items():
        out = result.get("output", "")
        context[f"steps.{step_id}.output"] = out if isinstance(out, str) else json.dumps(out)
        context[f"steps.{step_id}.status"] = str(result.get("status", ""))
        context[f"steps.{step_id}.exit_code"] = str(result.get("exit_code", ""))
        context[f"steps.{step_id}.json"] = (
            out if isinstance(out, str) else json.dumps(out)
        )
    for key, val in (extra or {}).items():
        context[str(key)] = val if isinstance(val, str) else json.dumps(val)

    def _expand(text: str) -> str:
        def repl(match: re.Match[str]) -> str:
            key = match.group(1).strip()
            return str(context.get(key, ""))

        return _TEMPLATE_RE.sub(repl, text)

    if isinstance(value, str):
        return _expand(value)
    if isinstance(value, list):
        return [interpolate(item, steps, extra) for item in value]
    if isinstance(value, dict):
        return {k: interpolate(v, steps, extra) for k, v in value.items()}
    return value


def _parse_args_result(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    text = str(raw or "")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, dict):
        inner = parsed.get("result")
        if isinstance(inner, dict):
            metadata = inner.get("metadata")
            metadata = metadata if isinstance(metadata, dict) else {}
            return {
                "success": bool(parsed.get("success", True)),
                "output": inner.get("output"),
                "error": inner.get("error") or parsed.get("error"),
                "exit_code": metadata.get("exit_code"),
                "metadata": metadata,
            }
        return parsed
    return {"output": text}


async def _default_llm_runner(prompt: str) -> str:
    from zelyr.agents.native_orchestrator import NativeOrchestrator

    orchestrator = NativeOrchestrator(max_steps=2)
    payload = {
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are a workflow step. Answer concisely using the supplied step outputs. "
                    "Do not call tools."
                ),
            },
            {"role": "user", "content": prompt},
        ]
    }
    parts: List[str] = []
    async for chunk in orchestrator.generate_stream(payload):
        if isinstance(chunk, str):
            parts.append(chunk)
            continue
        if not isinstance(chunk, dict):
            continue
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            if isinstance(delta, dict) and isinstance(delta.get("content"), str):
                parts.append(delta["content"])
    return "".join(parts).strip()


def _evaluate_branch(condition: Mapping[str, Any], steps: Mapping[str, Mapping[str, Any]]) -> bool:
    resolved = interpolate(dict(condition), steps)
    left = str(resolved.get("left", resolved.get("source", "")) or "")
    op = str(resolved.get("op", "contains") or "contains").strip().lower()
    value = str(resolved.get("value", "") or "")
    if op in ("contains", "includes"):
        return value in left
    if op in ("not_contains", "excludes"):
        return value not in left
    if op == "equals":
        return left.strip() == value.strip()
    if op in ("not_equals",):
        return left.strip() != value.strip()
    if op == "regex":
        try:
            return re.search(value, left) is not None
        except re.error:
            return False
    if op in ("exit_code == 0", "exit_code_is_zero", "success"):
        try:
            return int(float(left)) == 0
        except (TypeError, ValueError):
            return False
    if op in ("exit_code != 0", "failure"):
        try:
            return int(float(left)) != 0
        except (TypeError, ValueError):
            return False
    return False


async def run_workflow(
    workflow: Any,
    *,
    config_dir: Optional[Any] = None,
    dry_run: bool = False,
    workspace_root: Optional[Any] = None,
    policy_engine: Optional[Any] = None,
    llm_runner: Optional[Callable[[str], Any]] = None,
    notification_transports: Optional[Dict[str, Callable[..., Any]]] = None,
    trigger: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Execute a workflow definition (dict or stored name) and persist run state."""
    store = WorkflowStore(config_dir)
    if isinstance(workflow, Mapping):
        data = dict(workflow)
        name = str(data.get("name") or "inline")
    else:
        name = str(workflow)
        data = store.load(name)
    name = str(data.get("name") or name)
    nodes_list = data.get("nodes") or []
    if not isinstance(nodes_list, list) or not nodes_list:
        raise ValueError(f"Workflow '{name}' has no nodes.")
    nodes: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    for idx, node in enumerate(nodes_list):
        if not isinstance(node, Mapping):
            continue
        node_id = str(node.get("id") or f"step{idx + 1}")
        entry = dict(node)
        entry["id"] = node_id
        nodes[node_id] = entry
        order.append(node_id)
    if not nodes:
        raise ValueError(f"Workflow '{name}' has no valid nodes.")

    def _next_node(current_id: str) -> Optional[str]:
        explicit = nodes[current_id].get("next")
        if explicit:
            return str(explicit)
        try:
            pos = order.index(current_id)
        except ValueError:
            return None
        return order[pos + 1] if pos + 1 < len(order) else None

    from zelyr.config import get_config
    from zelyr.engine.execution_policy import (
        build_execution_policy_engine,
        evaluate_direct_tool_policy,
    )

    cfg = get_config()
    pol_engine = policy_engine or build_execution_policy_engine(zelyr_config=cfg)
    run_id = f"wfr_{secrets.token_hex(6)}"
    started = time.time()
    steps: Dict[str, Dict[str, Any]] = {}
    results: List[Dict[str, Any]] = []
    status = "completed"
    error_text = ""
    current: Optional[str] = str(data.get("start") or order[0])
    visited = 0
    last_output = ""
    after_branch_jump = False

    while current and visited < _MAX_NODE_STEPS:
        visited += 1
        node = nodes.get(current)
        if node is None:
            status = "failed"
            error_text = f"Unknown node '{current}'."
            break
        node_id = current
        node_type = str(node.get("type") or "tool").strip().lower()
        try:
            retries = max(0, min(int(node.get("retries") or 0), 3))
        except (TypeError, ValueError):
            retries = 0
        try:
            retry_delay_ms = float(node.get("retry_delay_ms", 0 if (os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("ZELYR_TESTING") == "1") else 250))
        except (TypeError, ValueError):
            retry_delay_ms = 0.0
        retry_delay = max(0.0, retry_delay_ms) / 1000.0
        attempts_allowed = retries + 1
        result: Optional[Dict[str, Any]] = None
        for attempt in range(1, attempts_allowed + 1):
            step_started = time.time()
            result: Dict[str, Any] = {
                "id": node_id,
                "type": node_type,
                "status": "ok",
                "output": "",
                "error": "",
                "started_at": step_started,
            }
            branch_next: Optional[str] = None
            try:
                    if dry_run:
                        result["status"] = "dry_run"
                        result["output"] = f"validated {node_type} node '{node_id}'"
                    elif node_type == "tool":
                        tool_id = str(node.get("tool") or "").strip()
                        if not tool_id:
                            raise ValueError(f"Tool node '{node_id}' is missing 'tool'.")
                        args = interpolate(node.get("args") or {}, steps, {"workflow.name": name})
                        if not isinstance(args, Mapping):
                            raise ValueError(f"Tool node '{node_id}' args must be an object.")
                        decision = evaluate_direct_tool_policy(
                            tool_id,
                            dict(args),
                            workspace_root=workspace_root,
                            policy_engine=pol_engine,
                            zelyr_config=cfg,
                            source_surface="workflow.tool",
                        )
                        if not bool(getattr(decision, "allowed", False)):
                            result.update(
                                {
                                    "status": "blocked",
                                    "error": f"Blocked by execution policy: {getattr(decision, 'reason', 'denied')}",
                                }
                            )
                        else:
                            from zelyr.core.plugins import execute_tool

                            raw = await execute_tool(tool_id, **dict(args))
                            parsed = _parse_args_result(raw)
                            result["output"] = str(parsed.get("output", raw))
                            result["exit_code"] = parsed.get("exit_code")
                            if parsed.get("success") is False or parsed.get("status") in ("error", "blocked", "failed"):
                                result["status"] = "failed"
                                result["error"] = str(parsed.get("error") or parsed.get("output") or "tool failed")
                    elif node_type == "trajectory":
                        from zelyr.engine.skills_and_memory import replay_cached_trajectory

                        skill = str(node.get("skill") or "").strip()
                        if not skill:
                            raise ValueError(f"Trajectory node '{node_id}' is missing 'skill'.")
                        replay = replay_cached_trajectory(
                            skill,
                            config_dir=config_dir,
                            dry_run=False,
                            policy_engine=pol_engine,
                        )
                        result["status"] = "ok" if replay.get("status") == "ok" else str(replay.get("status") or "failed")
                        result["output"] = str(replay.get("output", ""))
                        if replay.get("status") not in ("ok",):
                            result["error"] = result["output"] or "trajectory replay failed"
                    elif node_type == "notify":
                        message_template = str(node.get("message") or "").strip()
                        if not message_template:
                            raise ValueError(f"Notify node '{node_id}' requires a 'message'.")
                        message = str(
                            interpolate(message_template, steps, {"workflow.name": name})
                        )
                        channel = str(node.get("channel") or "all").strip().lower()
                        channels = None if channel in ("all", "*", "") else [channel]
                        from zelyr.engine.remote_router import send_remote_notification

                        summary = send_remote_notification(
                            message,
                            channels=channels,
                            config_dir=config_dir,
                            transports=dict(notification_transports or {}),
                        )
                        result["output"] = json.dumps(summary, default=str)
                        if summary.get("errors"):
                            result["status"] = "failed"
                            result["error"] = "; ".join(
                                f"{err.get('channel')}: {err.get('error')}"
                                for err in summary.get("errors") or []
                            )
                    elif node_type == "llm":
                        prompt_template = str(node.get("prompt") or "")
                        if not prompt_template:
                            prompt_template = (
                                "Summarize the prior workflow step outputs for workflow "
                                f"'{name}'.\n" + json.dumps({k: v.get("output") for k, v in steps.items()})
                            )
                        prompt = str(interpolate(prompt_template, steps, {"workflow.name": name}))
                        runner = llm_runner or _default_llm_runner
                        llm_out = runner(prompt)
                        if hasattr(llm_out, "__await__"):
                            llm_out = await llm_out
                        result["output"] = str(llm_out).strip()
                    elif node_type == "branch":
                        condition = node.get("condition") or {}
                        if not isinstance(condition, Mapping):
                            raise ValueError(f"Branch node '{node_id}' requires a condition object.")
                        truthy = _evaluate_branch(condition, steps)
                        resolved = interpolate(dict(condition), steps)
                        result["output"] = "true" if truthy else "false"
                        result["condition"] = truthy
                        branch_next = str(
                            resolved.get("on_true" if truthy else "on_false")
                            or node.get("on_true" if truthy else "on_false")
                            or ""
                        ) or None
                    else:
                        raise ValueError(f"Unsupported node type '{node_type}'.")
            except Exception as exc:  # node isolation: failures do not crash the run
                result["status"] = "failed"
                result["error"] = str(exc)
            result["ended_at"] = time.time()
            result["attempt"] = attempt
            if result["status"] not in ("failed", "blocked") or attempt >= attempts_allowed:
                break
            if retry_delay > 0:
                await asyncio.sleep(retry_delay)

        steps[node_id] = result
        results.append(result)
        last_output = str(result.get("output") or "")
        if result["status"] in ("failed", "blocked"):
            on_error_target = str(node.get("on_error") or "").strip()
            if on_error_target and on_error_target in nodes:
                current = on_error_target
                after_branch_jump = False
                continue
            status = "blocked" if result["status"] == "blocked" else "failed"
            error_text = str(result.get("error") or "")
            break
        if branch_next:
            current = branch_next
            after_branch_jump = True
        else:
            explicit_next = node.get("next")
            if explicit_next:
                current = str(explicit_next)
                after_branch_jump = False
            elif after_branch_jump:
                # Branch targets are terminal unless they declare an explicit next.
                current = None
            else:
                current = _next_node(node_id)

    if dry_run and status == "completed":
        status = "dry_run"
    record = {
        "run_id": run_id,
        "workflow": name,
        "status": status,
        "dry_run": bool(dry_run),
        "started_at": started,
        "ended_at": time.time(),
        "trigger": dict(trigger or {}),
        "steps": results,
        "output": last_output,
        "error": error_text,
    }
    try:
        store.append_run(record)
    except OSError:
        pass
    return {
        "ok": status in ("completed", "dry_run"),
        "workflow": name,
        "run_id": run_id,
        "status": status,
        "dry_run": bool(dry_run),
        "steps": results,
        "output": last_output,
        "error": error_text,
    }


def _file_signature(path: Path) -> str:
    try:
        data = path.read_bytes()
    except OSError:
        return ""
    return hashlib.sha256(data).hexdigest()


def _interval_seconds(expr: str) -> float:
    text = str(expr or "").strip().lower()
    match = re.match(r"^(?:every\s+)?(\d+(?:\.\d+)?)\s*(s|m|h|d)?$", text)
    if not match:
        return 0.0
    mult = {"s": 1, "m": 60, "h": 3600, "d": 86400}.get(match.group(2) or "s", 1)
    return float(match.group(1)) * mult


async def check_event_triggers(
    config_dir: Optional[Any] = None,
    *,
    now: Optional[float] = None,
    force: bool = False,
) -> List[Dict[str, Any]]:
    """Evaluate schedule/file_change triggers and run matching workflows."""
    store = WorkflowStore(config_dir)
    state = store.read_state()
    ts = time.time() if now is None else float(now)
    fired: List[Dict[str, Any]] = []
    for name in store.names():
        try:
            data = store.load(name)
        except Exception:
            continue
        trigger = data.get("trigger") or {}
        if not isinstance(trigger, Mapping):
            triggers = data.get("triggers")
            trigger = triggers[0] if isinstance(triggers, list) and triggers else {}
        if not isinstance(trigger, Mapping):
            continue
        ttype = str(trigger.get("type") or "").strip().lower()
        wf_state = state.get(name)
        if not isinstance(wf_state, dict):
            wf_state = {}
        if ttype == "file_change":
            paths = trigger.get("paths") or trigger.get("path") or []
            if isinstance(paths, str):
                paths = [paths]
            seen: Dict[str, str] = dict(wf_state.get("files") or {})
            changed = False
            for raw_path in paths:
                path = Path(str(raw_path)).expanduser()
                digest = _file_signature(path)
                previous = seen.get(str(path))
                if previous is not None and digest != previous:
                    changed = True
                seen[str(path)] = digest
            wf_state["files"] = seen
            if changed or (force and paths):
                result = await run_workflow(
                    name, config_dir=config_dir, trigger={"type": "file_change"}
                )
                fired.append({"workflow": name, "trigger": "file_change", "run": result})
        elif ttype == "schedule":
            from datetime import datetime as _dt

            from zelyr.engine.skills_and_memory import parse_human_schedule

            schedule_expr = str(trigger.get("schedule") or trigger.get("cron") or "")
            last = float(wf_state.get("last_schedule_run") or 0.0)
            baseline = last if last > 0 else ts
            next_run_at = 0.0
            try:
                parsed_schedule = parse_human_schedule(
                    schedule_expr, now=_dt.fromtimestamp(baseline)
                )
                next_run_at = float(parsed_schedule["next_run_at"])
                wf_state["schedule_next_run_at"] = next_run_at
            except Exception:
                interval = _interval_seconds(schedule_expr)
                if interval > 0:
                    next_run_at = baseline + interval
                    wf_state["schedule_next_run_at"] = next_run_at
            due = last > 0 and next_run_at > 0 and ts >= next_run_at
            if due:
                wf_state["last_schedule_run"] = ts
                try:
                    parsed_after = parse_human_schedule(
                        schedule_expr, now=_dt.fromtimestamp(ts)
                    )
                    wf_state["schedule_next_run_at"] = float(parsed_after["next_run_at"])
                except Exception:
                    wf_state["schedule_next_run_at"] = ts + (_interval_seconds(schedule_expr) or 3600)
                result = await run_workflow(
                    name, config_dir=config_dir, trigger={"type": "schedule"}
                )
                fired.append({"workflow": name, "trigger": "schedule", "run": result})
        state[name] = wf_state
    store.write_state(state)
    return fired


def workflow_webhook_token(config_dir: Optional[Any] = None) -> str:
    """Return (creating if needed) the loopback webhook token at 0o600."""
    root = _resolve_root(config_dir)
    path = root / WEBHOOK_TOKEN_FILENAME
    if path.is_file():
        try:
            token = path.read_text(encoding="utf-8").strip()
        except OSError:
            token = ""
        if token:
            return token
    token = secrets.token_urlsafe(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(token + "\n", encoding="utf-8")
    try:
        import os

        os.chmod(path, 0o600)
    except OSError:
        pass
    return token


async def handle_webhook(
    name: str,
    token: str,
    *,
    payload: Optional[Mapping[str, Any]] = None,
    config_dir: Optional[Any] = None,
) -> Dict[str, Any]:
    """Validate a webhook token and run the matching workflow."""
    expected = workflow_webhook_token(config_dir)
    if not token or not secrets.compare_digest(str(token), expected):
        return {"ok": False, "status": "unauthorized", "error": "Invalid webhook token."}
    store = WorkflowStore(config_dir)
    try:
        data = store.load(name)
    except ValueError as exc:
        return {"ok": False, "status": "not_found", "error": str(exc)}
    trigger = data.get("trigger") or {}
    if str((trigger or {}).get("type") or "").lower() != "webhook":
        return {
            "ok": False,
            "status": "not_found",
            "error": f"Workflow '{name}' is not webhook-triggered.",
        }
    return await run_workflow(
        data,
        config_dir=config_dir,
        trigger={"type": "webhook", "payload": dict(payload or {})},
    )


def create_webhook_server(
    port: int = 41145,
    *,
    config_dir: Optional[Any] = None,
) -> Any:
    """Create a loopback-only token-authenticated webhook HTTP server."""
    import asyncio
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import parse_qs, urlparse

    class _Handler(BaseHTTPRequestHandler):
        server_version = "ZelyrWebhook/1.0"

        def log_message(self, _format: str, *_args: Any) -> None:  # quiet
            return

        def _reply(self, status: int, payload: Mapping[str, Any]) -> None:
            body = json.dumps(dict(payload), default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _is_loopback(self) -> bool:
            return str(self.client_address[0]) in ("127.0.0.1", "::1", "localhost")

        def do_POST(self) -> None:  # noqa: N802
            if not self._is_loopback():
                self._reply(403, {"ok": False, "error": "Loopback only."})
                return
            parsed = urlparse(self.path)
            parts = [p for p in parsed.path.split("/") if p]
            if len(parts) != 2 or parts[0] != "hook":
                self._reply(404, {"ok": False, "error": "Use /hook/<workflow>."})
                return
            name = parts[1]
            token = (
                self.headers.get("X-Zelyr-Token")
                or (parse_qs(parsed.query).get("token") or [""])[0]
            )
            length = 0
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            payload: Dict[str, Any] = {}
            if length > 0:
                try:
                    parsed_body = json.loads(self.rfile.read(length).decode("utf-8"))
                    if isinstance(parsed_body, dict):
                        payload = parsed_body
                except Exception:
                    payload = {}
            result = asyncio.run(handle_webhook(name, token, payload=payload, config_dir=config_dir))
            self._reply(200 if result.get("ok") else 401 if result.get("status") == "unauthorized" else 404, result)

        def do_GET(self) -> None:  # noqa: N802
            self._reply(405, {"ok": False, "error": "POST /hook/<workflow> with X-Zelyr-Token."})

    return ThreadingHTTPServer(("127.0.0.1", int(port)), _Handler)


_WORKFLOW_NODE_TYPES = {"tool", "branch", "notify", "llm", "trajectory"}
_MAX_GENERATED_NODES = 20
_READONLY_COMMANDS = {
    "df -h": "disk",
    "free -h": "memory",
    "uptime": "uptime",
    "systemctl --failed": "services",
    "journalctl -p err -n 50": "logs",
    "git status --short": "git",
    "docker ps": "docker",
}


def _slugify(value: str, fallback: str = "workflow") -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(value or "").lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    return slug[:48] or fallback


def _validate_generated_workflow(data: Mapping[str, Any]) -> Dict[str, Any]:
    if not isinstance(data, Mapping):
        raise ValueError("Workflow must be a JSON object.")
    nodes_list = data.get("nodes")
    if not isinstance(nodes_list, list) or not nodes_list:
        raise ValueError("Workflow requires a non-empty 'nodes' list.")
    if len(nodes_list) > _MAX_GENERATED_NODES:
        raise ValueError(f"Workflow exceeds {_MAX_GENERATED_NODES} nodes.")
    ids = set()
    cleaned_nodes = []
    for idx, node in enumerate(nodes_list):
        if not isinstance(node, Mapping):
            raise ValueError(f"Node {idx} must be an object.")
        node_id = str(node.get("id") or f"step{idx + 1}").strip()
        if not node_id or node_id in ids:
            raise ValueError(f"Node id '{node_id}' is empty or duplicated.")
        ntype = str(node.get("type") or "").strip().lower()
        if ntype not in _WORKFLOW_NODE_TYPES:
            raise ValueError(f"Node '{node_id}' has invalid type '{ntype}'.")
        entry = dict(node)
        entry["id"] = node_id
        entry["type"] = ntype
        cleaned_nodes.append(entry)
        ids.add(node_id)
    targets: List[tuple[str, str]] = []
    for node in cleaned_nodes:
        for key in ("next", "on_true", "on_false"):
            target = node.get(key)
            if target:
                targets.append((node["id"], str(target)))
        condition = node.get("condition")
        if isinstance(condition, Mapping):
            for key in ("on_true", "on_false"):
                target = condition.get(key)
                if target:
                    targets.append((node["id"], str(target)))
    for source, target in targets:
        if target not in ids:
            raise ValueError(f"Node '{source}' references unknown target '{target}'.")
    entry_id = str(data.get("entry") or data.get("start") or cleaned_nodes[0]["id"])
    if entry_id not in ids:
        raise ValueError(f"Workflow entry '{entry_id}' does not exist.")
    triggers = data.get("triggers")
    if not isinstance(triggers, list) or not triggers:
        triggers = [data.get("trigger") or {"type": "manual"}]
    result = {
        "name": _slugify(str(data.get("name") or "workflow")),
        "description": str(data.get("description") or ""),
        "triggers": [dict(t) if isinstance(t, Mapping) else {"type": str(t)} for t in triggers],
        "entry": entry_id,
        "start": entry_id,
        "trigger": dict(triggers[0]) if isinstance(triggers[0], Mapping) else {"type": "manual"},
        "nodes": cleaned_nodes,
    }
    return result


def _deterministic_workflow(prompt: str, name: Optional[str] = None) -> Dict[str, Any]:
    text = str(prompt or "").strip()
    low = text.lower()
    if not text:
        raise ValueError("Prompt must be non-empty.")

    # Trigger detection.
    triggers: List[Dict[str, Any]] = []
    watch_match = re.search(
        r"when\s+([~/.\w\-]+)\s+(?:changes|is modified|updates?)", text, re.IGNORECASE
    )
    if watch_match:
        triggers.append({"type": "file_change", "paths": [watch_match.group(1)]})
    every_match = re.search(r"\bevery\s+\d+\s*(?:s|m|h|d)\b", low)
    if every_match:
        triggers.append({"type": "schedule", "schedule": every_match.group(0)})
    if "webhook" in low:
        triggers.append({"type": "webhook"})
    if not triggers:
        triggers.append({"type": "manual"})

    # Command detection.
    command = ""
    backtick = re.search(r"`([^`]+)`", text)
    if backtick:
        command = backtick.group(1).strip()
    else:
        for candidate, keyword in _READONLY_COMMANDS.items():
            if keyword in low:
                command = candidate
                break
    if not command:
        trailing = re.search(r"\b(?:run|exec(?:ute)?|check)\s+([a-z][a-z0-9 .\-]{0,80})", low)
        if trailing and any(word in trailing.group(1) for word in ("disk", "memory", "uptime", "service", "log", "git", "docker")):
            command = _READONLY_COMMANDS.get(trailing.group(1).strip().rstrip("."), "")
    if not command:
        command = f'echo "{text[:80].replace(chr(34), chr(39))}"'

    nodes: List[Dict[str, Any]] = [
        {
            "id": "check",
            "type": "tool",
            "tool": "execute_command",
            "args": {"command": command},
        }
    ]

    # Conditional alert detection.
    notify_match = re.search(
        r"notify\s+(all|telegram|discord|stoat|whatsapp)\b", low
    )
    condition_match = re.search(r"\bif\s+(.+?)\s+notify\b", text, re.IGNORECASE)
    channel = notify_match.group(1).lower() if notify_match else ""
    if channel and condition_match:
        condition_text = condition_match.group(1).lower()
        value_match = re.search(r"(?:contains|includes|matches|equals)\s+[\"']?([^\"']+)[\"']?", condition_text)
        if re.search(r"\b(fail(?:s|ed)?|error|non[- ]?zero|exit code)\b", condition_text):
            condition = {
                "left": "{{steps.check.exit_code}}",
                "op": "exit_code != 0",
                "on_true": "alert",
            }
        else:
            condition = {
                "left": "{{steps.check.output}}",
                "op": "contains",
                "value": (value_match.group(1).strip() if value_match else "error"),
                "on_true": "alert",
            }
        nodes[0]["next"] = "condition"
        nodes.append({"id": "condition", "type": "branch", "condition": condition})
        nodes.append(
            {
                "id": "alert",
                "type": "notify",
                "channel": channel,
                "message": f"Alert for workflow {{{{workflow.name}}}}: {{{{steps.check.output}}}}",
            }
        )
        if re.search(r"\b(summari[sz]e|summary|report)\b", low):
            nodes[len(nodes) - 1]["next"] = "summary"
            nodes.append(
                {
                    "id": "summary",
                    "type": "llm",
                    "prompt": "Summarize the automation result: {{steps.check.output}}",
                }
            )
    elif re.search(r"\b(summari[sz]e|summary|report)\b", low):
        nodes[0]["next"] = "summary"
        nodes.append(
            {
                "id": "summary",
                "type": "llm",
                "prompt": "Summarize the automation result: {{steps.check.output}}",
            }
        )

    replay_match = re.search(r"\breplay\s+(?:skill\s+)?([a-z0-9][a-z0-9\-]{1,40})", low)
    if replay_match and not channel:
        nodes.append(
            {
                "id": "trajectory",
                "type": "trajectory",
                "skill": replay_match.group(1),
                "next": None,
            }
        )
        nodes[0]["next"] = "trajectory"

    workflow_name = name or _slugify(text.split(".")[0][:40])
    return {
        "name": workflow_name,
        "description": text[:240],
        "triggers": triggers,
        "entry": "check",
        "nodes": nodes,
    }


def generate_workflow_from_prompt(
    prompt: str,
    *,
    name: Optional[str] = None,
    llm_generator: Optional[Callable[[str], Any]] = None,
    config_dir: Optional[Any] = None,
) -> Dict[str, Any]:
    """Compile a plain-English automation request into a validated saved workflow."""
    store = WorkflowStore(config_dir)
    generator = "deterministic"
    data: Any = None
    if llm_generator is not None:
        try:
            raw = llm_generator(str(prompt))
            if hasattr(raw, "__await__"):
                raw = asyncio.run(raw)
            if isinstance(raw, str):
                raw = json.loads(raw)
            if isinstance(raw, Mapping):
                data = _validate_generated_workflow(dict(raw))
                generator = "llm"
        except Exception:
            data = None
            generator = "deterministic"
    if data is None:
        data = _deterministic_workflow(prompt, name=name)
    workflow = _validate_generated_workflow(data)
    if name:
        workflow["name"] = _slugify(name)
    base_name = workflow["name"]
    candidate = base_name
    counter = 2
    while store.path_for(candidate).exists() and candidate != base_name:
        candidate = f"{base_name}-{counter}"
        counter += 1
    if store.path_for(candidate).exists():
        candidate = f"{base_name}-{int(time.time()) % 100000}"
    path = store.save(candidate, workflow)
    workflow["name"] = candidate
    return {
        "ok": True,
        "workflow": workflow,
        "path": str(path),
        "generator": generator,
    }


WORKFLOW_TEMPLATES: Dict[str, Dict[str, Any]] = {
    "service-auto-heal": {
        "name": "service-auto-heal",
        "description": "Check failed systemd units and alert remote channels.",
        "trigger": {"type": "schedule", "schedule": "every 6h"},
        "triggers": [{"type": "schedule", "schedule": "every 6h"}],
        "entry": "check",
        "start": "check",
        "nodes": [
            {"id": "check", "type": "tool", "tool": "execute_command",
             "args": {"command": "systemctl --failed --no-legend --plain"}, "next": "branch"},
            {"id": "branch", "type": "branch",
             "condition": {"left": "{{steps.check.output}}", "op": "contains",
                           "value": "failed", "on_true": "notify"}},
            {"id": "notify", "type": "notify", "channel": "all",
             "message": "Failed systemd services: {{steps.check.output}}"},
        ],
    },
    "repo-test-guard": {
        "name": "repo-test-guard",
        "description": "Run the test suite when workspace sources change and alert on failure.",
        "trigger": {"type": "file_change", "paths": ["."]},
        "triggers": [{"type": "file_change", "paths": ["."]}],
        "entry": "tests",
        "start": "tests",
        "nodes": [
            {"id": "tests", "type": "tool", "tool": "run_tests",
             "args": {"path": "."}, "next": "branch"},
            {"id": "branch", "type": "branch",
             "condition": {"left": "{{steps.tests.exit_code}}", "op": "exit_code != 0",
                           "on_true": "notify"}},
            {"id": "notify", "type": "notify", "channel": "all",
             "message": "Repo tests failed: {{steps.tests.output}}"},
        ],
    },
    "web-page-watcher": {
        "name": "web-page-watcher",
        "description": "Watch a web page for expected content and alert on change.",
        "trigger": {"type": "schedule", "schedule": "every 1h"},
        "triggers": [{"type": "schedule", "schedule": "every 1h"}],
        "entry": "fetch",
        "start": "fetch",
        "nodes": [
            {"id": "fetch", "type": "tool", "tool": "fetch_web_page",
             "args": {"url": "https://example.com"}, "next": "branch"},
            {"id": "branch", "type": "branch",
             "condition": {"left": "{{steps.fetch.output}}", "op": "contains",
                           "value": "Example Domain", "on_true": "ok", "on_false": "alert"}},
            {"id": "ok", "type": "notify", "channel": "all",
             "message": "Web page unchanged."},
            {"id": "alert", "type": "notify", "channel": "all",
             "message": "Web page changed: {{steps.fetch.output}}"},
        ],
    },
    "daily-workstation-digest": {
        "name": "daily-workstation-digest",
        "description": "Daily 09:00 workstation briefing and health summary.",
        "trigger": {"type": "schedule", "schedule": "daily at 09:00"},
        "triggers": [{"type": "schedule", "schedule": "daily at 09:00"}],
        "entry": "check",
        "start": "check",
        "nodes": [
            {"id": "check", "type": "tool", "tool": "execute_command",
             "args": {"command": "uptime"}, "next": "summarize"},
            {"id": "summarize", "type": "llm",
             "prompt": "Write a concise morning workstation briefing from: {{steps.check.output}}",
             "next": "notify"},
            {"id": "notify", "type": "notify", "channel": "all",
             "message": "Daily briefing: {{steps.summarize.output}}"},
        ],
    },
}


def list_workflow_templates() -> List[Dict[str, Any]]:
    """Return curated starter workflow templates."""
    return [
        {
            "name": name,
            "description": str(template.get("description") or ""),
            "trigger": str((template.get("trigger") or {}).get("type") or "manual"),
            "nodes": len(template.get("nodes") or []),
        }
        for name, template in WORKFLOW_TEMPLATES.items()
    ]


def install_workflow_template(
    name: str,
    *,
    custom_name: Optional[str] = None,
    config_dir: Optional[Any] = None,
) -> Dict[str, Any]:
    """Install a curated template into the workflow store at 0o600 (idempotent)."""
    template_name = str(name or "").strip()
    if template_name not in WORKFLOW_TEMPLATES:
        raise ValueError(
            f"Unknown workflow template '{template_name}'. Available: "
            + ", ".join(sorted(WORKFLOW_TEMPLATES))
        )
    target_name = _slugify(custom_name or template_name)
    store = WorkflowStore(config_dir)
    target = store.path_for(target_name)
    if target.is_file():
        return {
            "ok": True,
            "installed": False,
            "existing": True,
            "name": target_name,
            "path": str(target),
        }
    data = _validate_generated_workflow(dict(WORKFLOW_TEMPLATES[template_name]))
    data["name"] = target_name
    path = store.save(target_name, data)
    return {
        "ok": True,
        "installed": True,
        "existing": False,
        "name": target_name,
        "path": str(path),
        "workflow": data,
    }


def render_workflow_graph(workflow: Mapping[str, Any], *, mermaid: bool = False) -> str:
    """Render a workflow topology as Unicode flow tree or Mermaid ``flowchart TD``."""
    nodes = {}
    order: List[str] = []
    for idx, node in enumerate(workflow.get("nodes") or []):
        if not isinstance(node, Mapping):
            continue
        node_id = str(node.get("id") or f"step{idx + 1}")
        nodes[node_id] = dict(node)
        order.append(node_id)
    if not nodes:
        return "flowchart TD\n  empty[\"empty workflow\"]" if mermaid else "[empty workflow]"
    entry = str(workflow.get("entry") or workflow.get("start") or order[0])
    if entry not in nodes:
        entry = order[0]

    def _edges(node: Mapping[str, Any]) -> List[tuple[str, str]]:
        edges: List[tuple[str, str]] = []
        if str(node.get("type") or "").lower() == "branch":
            condition = node.get("condition") if isinstance(node.get("condition"), Mapping) else {}
            on_true = node.get("on_true") or condition.get("on_true")
            on_false = node.get("on_false") or condition.get("on_false")
            if on_true:
                edges.append(("true", str(on_true)))
            if on_false:
                edges.append(("false", str(on_false)))
        elif node.get("next"):
            edges.append(("next", str(node["next"])))
        if node.get("on_error"):
            edges.append(("error", str(node["on_error"])))
        return edges

    if mermaid:
        lines = ["flowchart TD"]
        for node_id in order:
            node = nodes[node_id]
            label = f"{node_id} ({node.get('type') or 'tool'})".replace('"', "'")
            lines.append(f'  {node_id}["{label}"]')
        for node_id in order:
            for edge_label, target in _edges(nodes[node_id]):
                if target in nodes:
                    lines.append(f"  {node_id} -->|{edge_label}| {target}")
        return "\n".join(lines)

    lines = [f"[entry] {entry} ({nodes[entry].get('type') or 'tool'})"]
    visited: set[str] = {entry}

    def _walk(node_id: str, prefix: str) -> None:
        edges = _edges(nodes[node_id])
        for index, (edge_label, target) in enumerate(edges):
            last = index == len(edges) - 1
            connector = "└──" if last else "├──"
            if target not in nodes:
                lines.append(f"{prefix}{connector} {edge_label} ─▶ {target} (missing)")
                continue
            node_type = nodes[target].get("type") or "tool"
            if target in visited:
                lines.append(f"{prefix}{connector} {edge_label} ─▶ {target} ({node_type}, cycle)")
                continue
            lines.append(f"{prefix}{connector} {edge_label} ─▶ {target} ({node_type})")
            visited.add(target)
            _walk(target, prefix + ("    " if last else "│   "))

    _walk(entry, "")
    # Include unreachable nodes so the full pipeline stays visible.
    for node_id in order:
        if node_id not in visited:
            lines.append(f"[unlinked] {node_id} ({nodes[node_id].get('type') or 'tool'})")
    return "\n".join(lines)


__all__ = [
    "WorkflowStore",
    "run_workflow",
    "check_event_triggers",
    "handle_webhook",
    "workflow_webhook_token",
    "create_webhook_server",
    "interpolate",
    "generate_workflow_from_prompt",
    "list_workflow_templates",
    "install_workflow_template",
    "render_workflow_graph",
    "WORKFLOW_TEMPLATES",
]
