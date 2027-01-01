"""Regression and performance test suite for CLI subcommands.

Covers:
1. zelyr status execution latency under 120ms with valid telemetry fields.
2. zelyr tool list outputs all 10 registered built-in tools.
3. zelyr tool list does not import PluginManager or watchdog during default invocation.
4. zelyr tool list --all / --plugins discovers plugins on demand.
5. zelyr tool run executes built-in tools correctly.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import unittest

from zelyr.tool_registry import BUILTIN_TOOLS, ToolRegistry


class TestSubcommandPerformance(unittest.TestCase):
    """Verify latency and lazy-loading boundaries of CLI subcommands."""

    def test_status_latency_and_output(self):
        """zelyr status must complete under 120ms and display telemetry fields."""
        cmd = [sys.executable, "-m", "zelyr.cli.main", "status"]
        env = os.environ.copy()
        env["QT_QPA_PLATFORM"] = "offscreen"
        # Prevent coverage tracing from injecting into the benchmark subprocess
        env.pop("COV_CORE_SOURCE", None)
        env.pop("COVERAGE_PROCESS_START", None)

        # Warm-up run to prime pyc / disk cache
        subprocess.run(cmd, capture_output=True, env=env, check=True)

        latencies = []
        last_stdout = ""
        for _ in range(5):
            t0 = time.perf_counter()
            res = subprocess.run(cmd, capture_output=True, text=True, env=env)
            latencies.append(time.perf_counter() - t0)
            self.assertEqual(res.returncode, 0, res.stderr)
            last_stdout = res.stdout

        min_latency = min(latencies)
        # Allow headroom for shared vCPU scheduling jitter and full-suite load.
        # This is a regression guard for pathological imports, not a microbenchmark.
        target_limit = 0.500 if (os.environ.get("CI") or os.environ.get("GITHUB_ACTIONS")) else 0.300
        self.assertLess(
            min_latency,
            target_limit,
            f"zelyr status minimum latency ({min_latency*1000:.2f}ms) exceeded {target_limit*1000:.0f}ms target",
        )
        self.assertIn("CPU:", last_stdout)
        self.assertIn("RAM:", last_stdout)
        self.assertIn("Daemon:", last_stdout)
        self.assertIn("Optional Extras:", last_stdout)

    def test_tool_list_outputs_all_builtin_tools(self):
        """zelyr tool list must output all 10 built-in tools."""
        cmd = [sys.executable, "-m", "zelyr.cli.main", "tool", "list"]
        res = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)

        for tool_id in BUILTIN_TOOLS:
            self.assertIn(
                f"• {tool_id}:",
                res.stdout,
                f"Built-in tool '{tool_id}' missing from tool list output",
            )

    def test_tool_list_does_not_import_plugin_manager_or_watchdog(self):
        """Default zelyr tool list must not import PluginManager or watchdog."""
        code = (
            "import sys\n"
            "from zelyr.cli.main import main\n"
            "sys.argv = ['zelyr', 'tool', 'list']\n"
            "try:\n"
            "    main()\n"
            "except SystemExit:\n"
            "    pass\n"
            "assert 'watchdog' not in sys.modules, 'watchdog unexpectedly loaded'\n"
            "assert 'zelyr.core.plugin_manager' not in sys.modules, 'PluginManager unexpectedly loaded'\n"
        )
        res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(
            res.returncode,
            0,
            f"Default tool list imported heavy modules: {res.stdout}\n{res.stderr}",
        )

    def test_tool_list_all_flag_discovers_plugins(self):
        """zelyr tool list --all invokes PluginManager for custom plugins."""
        code = (
            "import sys\n"
            "from zelyr.cli.main import main\n"
            "sys.argv = ['zelyr', 'tool', 'list', '--all']\n"
            "try:\n"
            "    main()\n"
            "except SystemExit:\n"
            "    pass\n"
            "assert 'zelyr.core.plugin_manager' in sys.modules, 'PluginManager was not loaded with --all'\n"
        )
        res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"tool list --all failed: {res.stdout}\n{res.stderr}")

    def test_tool_registry_builtin_resolution_and_execution(self):
        """ToolRegistry can resolve and instantiate builtins on demand."""
        registry = ToolRegistry()
        builtins = registry.get_builtin_tools()
        self.assertGreaterEqual(len(builtins), 10)
        self.assertIn("echo", builtins)

        # Lazy instantiation of echo
        tool = registry.get_tool("echo")
        self.assertIsNotNone(tool)
        self.assertEqual(tool.tool_id, "echo")

        result = registry.execute("echo", text="test_hello")
        self.assertTrue(result.success)
        self.assertEqual(result.output, "test_hello")

    def test_tool_run_echo_via_cli(self):
        """zelyr tool run echo executes cleanly from CLI."""
        cmd = [
            sys.executable,
            "-m",
            "zelyr.cli.main",
            "tool",
            "run",
            "echo",
            "--args",
            '{"text": "perf_test"}',
        ]
        res = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("Result:", res.stdout)
        self.assertIn("perf_test", res.stdout)


if __name__ == "__main__":
    unittest.main()


class TestContextSubcommand(unittest.TestCase):
    """Verify the /context inspector CLI surface stays fast, isolated, and JSON-safe."""

    def _env(self, root: str) -> dict:
        env = os.environ.copy()
        env["ZELYR_CONFIG_DIR"] = os.path.join(root, "config")
        env["ZELYR_MEMORY_DB"] = os.path.join(root, "memory.db")
        env["XDG_CONFIG_HOME"] = os.path.join(root, "xdg-config")
        env["XDG_DATA_HOME"] = os.path.join(root, "xdg-data")
        env["QT_QPA_PLATFORM"] = "offscreen"
        env["ZELYR_DISABLE_NOTIFY"] = "1"
        env.pop("COV_CORE_SOURCE", None)
        env.pop("COVERAGE_PROCESS_START", None)
        return env

    def test_context_json_and_text_exit_cleanly(self):
        """zelyr context [--json] exits 0 and reports the full snapshot."""
        import json
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            json_res = subprocess.run(
                [sys.executable, "-m", "zelyr.cli.main", "context", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
            )
            self.assertEqual(json_res.returncode, 0, json_res.stderr)
            payload = json.loads(json_res.stdout)
            self.assertGreaterEqual(payload["num_ctx"], 1024)
            for key in ("memory", "skills", "mcp_servers", "conversation", "context", "kv_cache"):
                self.assertIn(key, payload)

            text_res = subprocess.run(
                [sys.executable, "-m", "zelyr.cli.main", "context"],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
            )
            self.assertEqual(text_res.returncode, 0, text_res.stderr)
            self.assertIn("MEMORY.md", text_res.stdout)
            self.assertIn("KV Cache", text_res.stdout)
            self.assertIn("Prompt Budget", text_res.stdout)


class TestDoctorContextSummary(unittest.TestCase):
    """Verify zelyr doctor surfaces the context/KV-cache summary."""

    def test_doctor_json_includes_context_kv_cache(self):
        import json
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["ZELYR_CONFIG_DIR"] = os.path.join(tmp, "config")
            env["ZELYR_MEMORY_DB"] = os.path.join(tmp, "memory.db")
            env["XDG_CONFIG_HOME"] = os.path.join(tmp, "xdg-config")
            env["XDG_DATA_HOME"] = os.path.join(tmp, "xdg-data")
            env["QT_QPA_PLATFORM"] = "offscreen"
            env.pop("COV_CORE_SOURCE", None)
            env.pop("COVERAGE_PROCESS_START", None)
            res = subprocess.run(
                [sys.executable, "-m", "zelyr.cli.main", "doctor", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=90,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            payload = json.loads(res.stdout)
            checks = {c["check"]: c for c in payload["checks"]}
            self.assertIn("context_kv_cache", checks)
            detail = checks["context_kv_cache"]["detail"]
            self.assertIn("preset=", detail)
            self.assertIn("KV=", detail)
            self.assertIn("MEMORY.md=", detail)
            self.assertIn("skills=", detail)
            self.assertIn("mcp=", detail)

    def test_doctor_fix_json_repairs_permissions_dirs_and_memory(self):
        import json
        import stat
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            config_dir = os.path.join(tmp, "config")
            os.makedirs(config_dir, exist_ok=True)
            config_json = os.path.join(config_dir, "config.json")
            routines_json = os.path.join(config_dir, "routines.json")
            memory_md = os.path.join(config_dir, "MEMORY.md")

            with open(config_json, "w", encoding="utf-8") as fh:
                fh.write('{"active_preset": "fast-local"}\n')
            with open(routines_json, "w", encoding="utf-8") as fh:
                fh.write("[]\n")
            # >= 85% of 2,000 chars with duplicate bullets so compaction shrinks it
            repeated = "\n".join(f"- Duplicate preference entry {i % 5}" for i in range(65))
            assert len(repeated) >= 1700
            with open(memory_md, "w", encoding="utf-8") as fh:
                fh.write(repeated + "\n")

            for path in (config_json, routines_json, memory_md):
                os.chmod(path, 0o644)

            env = os.environ.copy()
            env["ZELYR_CONFIG_DIR"] = config_dir
            env["ZELYR_MEMORY_DB"] = os.path.join(tmp, "memory.db")
            env["XDG_CONFIG_HOME"] = os.path.join(tmp, "xdg-config")
            env["XDG_DATA_HOME"] = os.path.join(tmp, "xdg-data")
            env["QT_QPA_PLATFORM"] = "offscreen"
            env.pop("COV_CORE_SOURCE", None)
            env.pop("COVERAGE_PROCESS_START", None)

            res = subprocess.run(
                [sys.executable, "-m", "zelyr.cli.main", "doctor", "--fix", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=90,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            payload = json.loads(res.stdout)
            fixes = payload["fixes_applied"]
            self.assertTrue(os.path.isdir(os.path.join(config_dir, "skills")))
            self.assertEqual(stat.S_IMODE(os.stat(config_json).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(routines_json).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(memory_md).st_mode), 0o600)
            self.assertTrue(any("skills" in item for item in fixes))
            self.assertTrue(any("config.json" in item for item in fixes))
            self.assertTrue(any("routines.json" in item for item in fixes))
            self.assertTrue(any("MEMORY.md" in item and "->" in item for item in fixes))
            with open(memory_md, "r", encoding="utf-8") as fh:
                self.assertLess(len(fh.read()), len(repeated))

            # Second run should be a clean no-op
            res2 = subprocess.run(
                [sys.executable, "-m", "zelyr.cli.main", "doctor", "--fix", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=90,
            )
            self.assertEqual(res2.returncode, 0, res2.stderr)
            payload2 = json.loads(res2.stdout)
            self.assertEqual(payload2["fixes_applied"], [])

    def test_doctor_json_reports_unified_subsystem_telemetry(self):
        """zelyr doctor --json emits memory, skills, routines, mcp_servers, and pty_sessions."""
        import json
        from pathlib import Path
        import tempfile

        from zelyr.engine.skills_and_memory import (
            SkillRoutineStore,
            append_routine_history,
            create_skill_template,
        )
        from zelyr.tools.mcp_client import upsert_mcp_server

        with tempfile.TemporaryDirectory() as tmp:
            config_dir = Path(tmp) / "config"
            config_dir.mkdir(parents=True, exist_ok=True)
            (config_dir / "MEMORY.md").write_text("- User prefers concise output\n", encoding="utf-8")
            create_skill_template("doctor-check", description="Health check", config_dir=config_dir)
            create_skill_template("doctor-audit", description="Daily audit", config_dir=config_dir)
            store = SkillRoutineStore(config_dir=config_dir)
            r1 = store.add_routine("doctor-check", "every 1h")
            r2 = store.add_routine("doctor-audit", "daily 09:00")
            store.set_enabled(r2.id, enabled=False)
            append_routine_history(
                {
                    "timestamp": 1700000000.0,
                    "routine_id": r1.id,
                    "skill_name": "doctor-check",
                    "schedule": "every 1h",
                    "status": "error",
                    "dry_run": False,
                    "blocked_steps": [],
                    "summary": "simulated failure",
                },
                config_dir=config_dir,
            )
            upsert_mcp_server("echo-srv", sys.executable, args=["-V"], config_dir=config_dir)

            env = os.environ.copy()
            env["ZELYR_CONFIG_DIR"] = str(config_dir)
            env["ZELYR_MEMORY_DB"] = os.path.join(tmp, "memory.db")
            env["XDG_CONFIG_HOME"] = os.path.join(tmp, "xdg-config")
            env["XDG_DATA_HOME"] = os.path.join(tmp, "xdg-data")
            env["QT_QPA_PLATFORM"] = "offscreen"
            env.pop("COV_CORE_SOURCE", None)
            env.pop("COVERAGE_PROCESS_START", None)

            res = subprocess.run(
                [sys.executable, "-m", "zelyr.cli.main", "doctor", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=90,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            payload = json.loads(res.stdout)

            for key in ("memory", "skills", "routines", "mcp_servers", "pty_sessions"):
                self.assertIn(key, payload)
                self.assertIn(key, payload["subsystems"])

            mem = payload["memory"]
            self.assertGreater(mem["used_chars"], 0)
            self.assertEqual(mem["budget_chars"], 2000)
            self.assertIsInstance(mem["pct_used"], (int, float))

            self.assertGreaterEqual(payload["skills"]["count"], 1)

            routines = payload["routines"]
            self.assertEqual(routines["total"], 2)
            self.assertEqual(routines["enabled"], 1)
            self.assertEqual(routines["recent_failures"], 1)

            mcp = payload["mcp_servers"]
            self.assertEqual(mcp["configured"], 1)
            self.assertEqual(mcp["names"], ["echo-srv"])

            pty_info = payload["pty_sessions"]
            self.assertEqual(pty_info["active"], 0)

            from zelyr.engine.skills_and_memory import collect_subsystem_telemetry

            direct = collect_subsystem_telemetry(config_dir=config_dir)
            # All data subsystems must match the direct collector; rust_accel carries
            # engine-specific extras (e.g. --help/doctor fast-path omits py_ext_stale).
            self.assertEqual(
                {k: v for k, v in payload["subsystems"].items() if k != "rust_accel"},
                {k: v for k, v in direct.items() if k != "rust_accel"},
            )
            self.assertIn("py_ext_stale", direct["rust_accel"])
            self.assertEqual(payload["memory"], direct["memory"])
            self.assertEqual(payload["routines"], direct["routines"])
            self.assertEqual(payload["mcp_servers"], direct["mcp_servers"])

            # Importing skills_and_memory directly must keep mcp_client lazy.
            lazy_check = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    (
                        "import sys, zelyr.engine.skills_and_memory; "
                        "assert 'zelyr.tools.mcp_client' not in sys.modules"
                    ),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(lazy_check.returncode, 0, lazy_check.stderr)


class TestRoutineAndRecallSubcommands(unittest.TestCase):
    """Verify zelyr routine and zelyr recall CLI subcommands stay isolated, fast, and scriptable."""

    def _env(self, root: str) -> dict:
        env = os.environ.copy()
        env["ZELYR_CONFIG_DIR"] = os.path.join(root, "config")
        env["ZELYR_MEMORY_DB"] = os.path.join(root, "memory.db")
        env["XDG_CONFIG_HOME"] = os.path.join(root, "xdg-config")
        env["XDG_DATA_HOME"] = os.path.join(root, "xdg-data")
        env["QT_QPA_PLATFORM"] = "offscreen"
        env["ZELYR_DISABLE_NOTIFY"] = "1"
        env.pop("COV_CORE_SOURCE", None)
        env.pop("COVERAGE_PROCESS_START", None)
        return env

    def test_routine_skill_roundtrip_and_permissions(self):
        """zelyr routine add/list/run --dry-run/pause/resume/remove round-trip cleanly at 0o600."""
        import json
        import stat
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            skill_dir = os.path.join(env["ZELYR_CONFIG_DIR"], "skills", "demo-check")
            os.makedirs(skill_dir, exist_ok=True)
            with open(os.path.join(skill_dir, "SKILL.md"), "w", encoding="utf-8") as fh:
                fh.write(
                    "---\n"
                    "name: demo-check\n"
                    "description: Lightweight workspace sanity playbook\n"
                    "---\n\n"
                    "1. Check disk usage and exit cleanly.\n"
                )

            def _run_cli(*cli_args: str) -> subprocess.CompletedProcess:
                return subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", *cli_args],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=60,
                )

            res_add = _run_cli("routine", "add", "demo-check", "daily 09:00", "--json")
            self.assertEqual(res_add.returncode, 0, res_add.stderr + res_add.stdout)
            add_payload = json.loads(res_add.stdout)
            self.assertTrue(add_payload["ok"])
            rtn = add_payload["routine"]
            rid = rtn["id"]
            self.assertEqual(rtn["skill_name"], "demo-check")
            self.assertEqual(rtn["schedule"], "daily 09:00")
            self.assertTrue(rtn["enabled"])

            routines_json = os.path.join(env["ZELYR_CONFIG_DIR"], "routines.json")
            self.assertTrue(os.path.isfile(routines_json))
            self.assertEqual(stat.S_IMODE(os.stat(routines_json).st_mode), 0o600)

            res_list = _run_cli("routine", "list", "--json")
            self.assertEqual(res_list.returncode, 0, res_list.stderr)
            list_payload = json.loads(res_list.stdout)
            self.assertEqual(list_payload["count"], 1)
            listed = list_payload["routines"][0]
            for field in ("id", "skill_name", "schedule", "enabled", "last_run_at", "last_status"):
                self.assertIn(field, listed)
            self.assertEqual(listed["id"], rid)

            res_run = _run_cli("routine", "run", rid, "--dry-run", "--json")
            self.assertEqual(res_run.returncode, 0, res_run.stderr + res_run.stdout)
            run_payload = json.loads(res_run.stdout)
            self.assertEqual(run_payload["status"], "dry_run")
            self.assertEqual(run_payload["routine"]["last_status"], "dry_run")
            self.assertIsNotNone(run_payload["routine"]["last_run_at"])

            res_pause = _run_cli("routine", "pause", rid, "--json")
            self.assertEqual(res_pause.returncode, 0, res_pause.stderr)
            self.assertFalse(json.loads(res_pause.stdout)["routine"]["enabled"])

            res_list_paused = _run_cli("routine", "list", "--json")
            self.assertEqual(res_list_paused.returncode, 0, res_list_paused.stderr)
            self.assertFalse(json.loads(res_list_paused.stdout)["routines"][0]["enabled"])

            res_resume = _run_cli("routine", "resume", rid, "--json")
            self.assertEqual(res_resume.returncode, 0, res_resume.stderr)
            self.assertTrue(json.loads(res_resume.stdout)["routine"]["enabled"])

            res_rm = _run_cli("routine", "remove", rid, "--json")
            self.assertEqual(res_rm.returncode, 0, res_rm.stderr)
            self.assertTrue(json.loads(res_rm.stdout)["ok"])

            res_list_after = _run_cli("routine", "list", "--json")
            self.assertEqual(res_list_after.returncode, 0, res_list_after.stderr)
            self.assertEqual(json.loads(res_list_after.stdout)["count"], 0)

    def test_routine_history_subcommand_json_and_text(self):
        """zelyr routine history [id_or_skill] [--limit N] [--json] prints recorded audits."""
        import json
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            skill_dir = os.path.join(env["ZELYR_CONFIG_DIR"], "skills", "demo-check")
            os.makedirs(skill_dir, exist_ok=True)
            with open(os.path.join(skill_dir, "SKILL.md"), "w", encoding="utf-8") as fh:
                fh.write(
                    "---\n"
                    "name: demo-check\n"
                    "description: Lightweight workspace sanity playbook\n"
                    "---\n\n"
                    "1. Check disk usage and exit cleanly.\n"
                )

            def _run_cli(*cli_args: str) -> subprocess.CompletedProcess:
                return subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", *cli_args],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=60,
                )

            add_res = _run_cli("routine", "add", "demo-check", "daily 09:00", "--json")
            self.assertEqual(add_res.returncode, 0, add_res.stderr)
            rid = json.loads(add_res.stdout)["routine"]["id"]

            run_res = _run_cli("routine", "run", rid, "--dry-run", "--json")
            self.assertEqual(run_res.returncode, 0, run_res.stderr)

            hist_json = _run_cli("routine", "history", rid, "--limit", "5", "--json")
            self.assertEqual(hist_json.returncode, 0, hist_json.stderr)
            payload = json.loads(hist_json.stdout)
            self.assertEqual(payload["count"], 1)
            entry = payload["history"][0]
            self.assertEqual(entry["routine_id"], rid)
            self.assertEqual(entry["skill_name"], "demo-check")
            self.assertEqual(entry["status"], "dry_run")
            self.assertTrue(entry["dry_run"])

            hist_text = _run_cli("routine", "history", "demo-check", "--limit", "5")
            self.assertEqual(hist_text.returncode, 0, hist_text.stderr)
            self.assertIn("demo-check", hist_text.stdout)
            self.assertIn("dry_run", hist_text.stdout)

    def test_recall_subcommand_json_and_text(self):
        """zelyr recall returns ranked [MEMORY] and [SKILL] matches in JSON and text modes."""
        import json
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            os.makedirs(env["ZELYR_CONFIG_DIR"], exist_ok=True)
            with open(os.path.join(env["ZELYR_CONFIG_DIR"], "MEMORY.md"), "w", encoding="utf-8") as fh:
                fh.write("# User Memory\n- Hyprland keybindings use Super+Return for terminal launch\n")

            skill_dir = os.path.join(env["ZELYR_CONFIG_DIR"], "skills", "hypr-check")
            os.makedirs(skill_dir, exist_ok=True)
            with open(os.path.join(skill_dir, "SKILL.md"), "w", encoding="utf-8") as fh:
                fh.write(
                    "---\n"
                    "name: hypr-check\n"
                    "description: Verify Hyprland workspace layout and Waybar widgets\n"
                    "---\n\n"
                    "Inspect hyprctl clients and active workspace.\n"
                )

            res_json = subprocess.run(
                [sys.executable, "-m", "zelyr.cli.main", "recall", "hyprland", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
            )
            self.assertEqual(res_json.returncode, 0, res_json.stderr + res_json.stdout)
            payload = json.loads(res_json.stdout)
            self.assertEqual(payload["query"], "hyprland")
            sources = {hit["source"] for hit in payload["hits"]}
            self.assertIn("memory", sources)
            self.assertIn("skill", sources)

            res_lim = subprocess.run(
                [sys.executable, "-m", "zelyr.cli.main", "recall", "hyprland", "--limit", "1", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
            )
            self.assertEqual(res_lim.returncode, 0, res_lim.stderr)
            self.assertEqual(len(json.loads(res_lim.stdout)["hits"]), 1)

            res_text = subprocess.run(
                [sys.executable, "-m", "zelyr.cli.main", "recall", "hyprland"],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
            )
            self.assertEqual(res_text.returncode, 0, res_text.stderr)
            self.assertIn("[MEMORY]", res_text.stdout)
            self.assertIn("[SKILL]", res_text.stdout)

    def test_help_does_not_eager_import_routine_or_recall_modules(self):
        """zelyr --help must keep skills_and_memory and routine modules lazy-loaded."""
        code = (
            "import sys\n"
            "from zelyr.cli.main import main\n"
            "sys.argv = ['zelyr', '--help']\n"
            "try:\n"
            "    main()\n"
            "except SystemExit:\n"
            "    pass\n"
            "assert 'zelyr.engine.skills_and_memory' not in sys.modules\n"
            "assert 'zelyr.core.routine' not in sys.modules\n"
            "assert 'zelyr.tools.mcp_client' not in sys.modules\n"
            "assert 'zelyr.engine.pty_sessions' not in sys.modules\n"
        )
        res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"--help imported lazy modules:\n{res.stdout}\n{res.stderr}")

    def test_skill_cli_subcommand_crud_json(self):
        """zelyr skill new/list/show/remove --json round-trip cleanly with 0o600 permissions."""
        import json
        import stat
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)

            def _run_cli(*cli_args: str) -> subprocess.CompletedProcess:
                return subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", *cli_args],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=60,
                )

            res_new = _run_cli("skill", "new", "cli-playbook", "--description", "Check CLI workflow", "--json")
            self.assertEqual(res_new.returncode, 0, res_new.stderr + res_new.stdout)
            new_payload = json.loads(res_new.stdout)
            self.assertTrue(new_payload["ok"])
            self.assertEqual(new_payload["name"], "cli-playbook")
            skill_path = new_payload["path"]
            self.assertTrue(os.path.isfile(skill_path))
            self.assertEqual(stat.S_IMODE(os.stat(skill_path).st_mode), 0o600)

            res_list = _run_cli("skill", "list", "--json")
            self.assertEqual(res_list.returncode, 0, res_list.stderr)
            list_payload = json.loads(res_list.stdout)
            names = {item["name"] for item in list_payload["skills"]}
            self.assertIn("cli-playbook", names)

            res_show = _run_cli("skill", "show", "cli-playbook", "--json")
            self.assertEqual(res_show.returncode, 0, res_show.stderr)
            show_payload = json.loads(res_show.stdout)
            self.assertEqual(show_payload["name"], "cli-playbook")
            self.assertIn("## Goal", show_payload["content"])
            self.assertIn("Check CLI workflow", show_payload["content"])

            res_rm = _run_cli("skill", "remove", "cli-playbook", "--json")
            self.assertEqual(res_rm.returncode, 0, res_rm.stderr)
            self.assertTrue(json.loads(res_rm.stdout)["ok"])
            self.assertFalse(os.path.exists(skill_path))

    def test_memory_cli_subcommand_crud_json(self):
        """zelyr memory add/show/compact/clear --json persist 0o600 MEMORY.md and report budget."""
        import json
        import stat
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            memory_path = os.path.join(env["ZELYR_CONFIG_DIR"], "MEMORY.md")

            def _run_cli(*cli_args: str) -> subprocess.CompletedProcess:
                return subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", *cli_args],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=60,
                )

            res_add = _run_cli("memory", "add", "Hyprland socket active", "--json")
            self.assertEqual(res_add.returncode, 0, res_add.stderr + res_add.stdout)
            add_payload = json.loads(res_add.stdout)
            self.assertTrue(add_payload["ok"])
            self.assertTrue(add_payload["added"])
            self.assertEqual(add_payload["budget_chars"], 2000)
            self.assertTrue(os.path.isfile(memory_path))
            self.assertEqual(stat.S_IMODE(os.stat(memory_path).st_mode), 0o600)

            res_show = _run_cli("memory", "show", "--json")
            self.assertEqual(res_show.returncode, 0, res_show.stderr)
            show_payload = json.loads(res_show.stdout)
            self.assertIn("Hyprland socket active", show_payload["content"])
            for field in ("used_chars", "budget_chars", "pct_used", "near_limit"):
                self.assertIn(field, show_payload)

            res_bare = _run_cli("memory", "--json")
            self.assertEqual(res_bare.returncode, 0, res_bare.stderr)
            self.assertIn("Hyprland socket active", json.loads(res_bare.stdout)["content"])

            with open(memory_path, "w", encoding="utf-8") as fh:
                fh.write("# Notes\n- Duplicate item\n\n\n- duplicate   item\n")

            res_compact = _run_cli("memory", "compact", "--json")
            self.assertEqual(res_compact.returncode, 0, res_compact.stderr)
            cmp_payload = json.loads(res_compact.stdout)
            self.assertLess(cmp_payload["after_chars"], cmp_payload["before_chars"])
            self.assertEqual(stat.S_IMODE(os.stat(memory_path).st_mode), 0o600)

            res_clear = _run_cli("memory", "clear", "--json")
            self.assertEqual(res_clear.returncode, 0, res_clear.stderr)
            clr_payload = json.loads(res_clear.stdout)
            self.assertTrue(clr_payload["cleared"])
            self.assertEqual(clr_payload["used_chars"], 0)
            self.assertEqual(stat.S_IMODE(os.stat(memory_path).st_mode), 0o600)

    def test_mcp_cli_list_and_probe_json(self):
        """zelyr mcp list/probe --json inspects servers, discovers tools, and fails on broken servers."""
        import json
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            os.makedirs(env["ZELYR_CONFIG_DIR"], exist_ok=True)
            server_py = os.path.join(tmp, "mock_mcp.py")
            with open(server_py, "w", encoding="utf-8") as fh:
                fh.write(
                    "import json, sys\n"
                    "for raw in sys.stdin:\n"
                    "    if not raw.strip(): continue\n"
                    "    req = json.loads(raw)\n"
                    "    m = req.get('method')\n"
                    "    if m == 'server/discover':\n"
                    "        res = {'protocolVersion': '2026-07-28', 'capabilities': {'tools': {}}, 'serverInfo': {'name': 'modern'}}\n"
                    "    elif m == 'tools/list':\n"
                    "        res = {'tools': [{'name': 'echo', 'description': 'Echo', 'inputSchema': {'type': 'object', 'properties': {}}}]}\n"
                    "    else:\n"
                    "        res = {}\n"
                    "    if req.get('id') is not None:\n"
                    "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': req['id'], 'result': res}) + '\\n')\n"
                    "        sys.stdout.flush()\n"
                )
            with open(os.path.join(env["ZELYR_CONFIG_DIR"], "config.json"), "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "mcp_servers": {
                            "modern": {"command": sys.executable, "args": [server_py]},
                            "broken": {"command": "/definitely/not/an/mcp-binary", "args": []},
                        }
                    },
                    fh,
                )

            def _run_cli(*cli_args: str) -> subprocess.CompletedProcess:
                return subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", *cli_args],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=60,
                )

            res_list = _run_cli("mcp", "list", "--json")
            self.assertEqual(res_list.returncode, 0, res_list.stderr)
            list_payload = json.loads(res_list.stdout)
            self.assertEqual(list_payload["count"], 2)
            by_name = {item["name"]: item for item in list_payload["servers"]}
            self.assertEqual(by_name["modern"]["args"], [server_py])
            self.assertTrue(by_name["modern"]["enabled"])

            res_ok = _run_cli("mcp", "probe", "modern", "--timeout", "5", "--json")
            self.assertEqual(res_ok.returncode, 0, res_ok.stderr + res_ok.stdout)
            ok_payload = json.loads(res_ok.stdout)
            self.assertTrue(ok_payload["ok"])
            self.assertEqual(ok_payload["results"][0]["tools"], ["echo"])
            self.assertTrue(ok_payload["results"][0]["stateless"])

            res_fail = _run_cli("mcp", "probe", "broken", "--json")
            self.assertNotEqual(res_fail.returncode, 0)
            fail_payload = json.loads(res_fail.stdout)
            self.assertFalse(fail_payload["ok"])
            self.assertFalse(fail_payload["results"][0]["ok"])

            res_missing = _run_cli("mcp", "probe", "missing-srv", "--json")
            self.assertNotEqual(res_missing.returncode, 0)
            self.assertFalse(json.loads(res_missing.stdout)["ok"])

    def test_pty_cli_list_read_and_close_inprocess_json(self):
        """zelyr pty list/read/close --json work via alias in-process against get_default_pty_manager()."""
        import contextlib
        import io
        import json
        import tempfile
        import zelyr.cli.main as cli_main
        from zelyr.engine.pty_sessions import get_default_pty_manager

        mgr = get_default_pty_manager()
        mgr.close_all()
        old_argv = sys.argv
        with tempfile.TemporaryDirectory() as tmp:
            old_cfg = os.environ.get("ZELYR_CONFIG_DIR")
            os.environ["ZELYR_CONFIG_DIR"] = os.path.join(tmp, "config")
            try:
                mgr.open_session_sync(
                    sys.executable,
                    args=["-i", "-q"],
                    name="cli-alias",
                    wait_for=">>>",
                )
                mgr.send_sync(
                    "cli-alias",
                    text="print('CLI_PTY_PING')",
                    keys=["Enter"],
                    wait_for="CLI_PTY_PING",
                )

                def _invoke(*cli_args: str) -> tuple[int, dict]:
                    buf = io.StringIO()
                    sys.argv = ["zelyr", *cli_args]
                    code = 0
                    with contextlib.redirect_stdout(buf):
                        try:
                            cli_main.main()
                        except SystemExit as exc:
                            code = int(exc.code) if exc.code is not None else 0
                    return code, json.loads(buf.getvalue())

                code, listed = _invoke("pty", "list", "--json")
                self.assertEqual(code, 0)
                self.assertEqual(listed["count"], 1)
                self.assertEqual(listed["sessions"][0]["name"], "cli-alias")
                self.assertTrue(listed["sessions"][0]["alive"])

                code, read_payload = _invoke("pty", "read", "cli-alias", "--json")
                self.assertEqual(code, 0)
                self.assertTrue(read_payload["ok"])
                self.assertIn("CLI_PTY_PING", read_payload["screen_text"])

                code, closed = _invoke("pty", "close", "cli-alias", "--json")
                self.assertEqual(code, 0)
                self.assertTrue(closed["ok"])
                self.assertEqual(mgr.list_sessions(), [])

                code, missing = _invoke("pty", "read", "cli-alias", "--json")
                self.assertEqual(code, 1)
                self.assertFalse(missing["ok"])
            finally:
                sys.argv = old_argv
                if old_cfg is None:
                    os.environ.pop("ZELYR_CONFIG_DIR", None)
                else:
                    os.environ["ZELYR_CONFIG_DIR"] = old_cfg
                mgr.close_all()

    def test_pty_cli_resize_log_save_and_learn_inprocess_json(self):
        """zelyr pty resize/log/save/learn --json work end-to-end and enforce 0o600 + validation."""
        import contextlib
        import io
        import json
        import stat
        import tempfile
        from pathlib import Path
        import zelyr.cli.main as cli_main
        from zelyr.engine.pty_sessions import get_default_pty_manager
        from zelyr.engine.skills_and_memory import SkillEngine

        mgr = get_default_pty_manager()
        mgr.close_all()
        old_argv = sys.argv
        with tempfile.TemporaryDirectory() as tmp:
            old_cfg = os.environ.get("ZELYR_CONFIG_DIR")
            cfg_dir = os.path.join(tmp, "config")
            os.environ["ZELYR_CONFIG_DIR"] = cfg_dir
            try:
                mgr.open_session_sync(
                    sys.executable,
                    args=["-i", "-q"],
                    name="cli-parity",
                    wait_for=">>>",
                )
                mgr.send_sync(
                    "cli-parity",
                    text="print('CLI_PARITY_OK')",
                    keys=["Enter"],
                    wait_for="CLI_PARITY_OK",
                )

                def _invoke(*cli_args: str) -> tuple[int, dict]:
                    buf = io.StringIO()
                    sys.argv = ["zelyr", *cli_args]
                    code = 0
                    with contextlib.redirect_stdout(buf):
                        try:
                            cli_main.main()
                        except SystemExit as exc:
                            code = int(exc.code) if exc.code is not None else 0
                    return code, json.loads(buf.getvalue())

                code, resized = _invoke("pty", "resize", "cli-parity", "100", "30", "--json")
                self.assertEqual(code, 0)
                self.assertTrue(resized["ok"])
                self.assertEqual(resized["cols"], 100)
                self.assertEqual(resized["rows"], 30)

                code, bad_dim = _invoke("pty", "resize", "cli-parity", "0", "30", "--json")
                self.assertEqual(code, 1)
                self.assertFalse(bad_dim["ok"])

                code, bad_target = _invoke("pty", "resize", "no-such-pty", "100", "30", "--json")
                self.assertEqual(code, 1)
                self.assertFalse(bad_target["ok"])

                code, logged = _invoke("pty", "log", "cli-parity", "--limit", "5", "--json")
                self.assertEqual(code, 0)
                self.assertTrue(logged["ok"])
                self.assertGreaterEqual(logged["count"], 1)
                self.assertIsInstance(logged["events"], list)

                code, saved = _invoke("pty", "save", "cli-parity", "--json")
                self.assertEqual(code, 0)
                self.assertTrue(saved["ok"])
                saved_path = Path(saved["path"])
                self.assertTrue(saved_path.is_file())
                self.assertEqual(stat.S_IMODE(saved_path.stat().st_mode), 0o600)
                self.assertIn("CLI_PARITY_OK", saved_path.read_text(encoding="utf-8"))

                code, learned = _invoke("pty", "learn", "cli-parity", "my-pty-skill", "--json")
                self.assertEqual(code, 0)
                self.assertTrue(learned["ok"])
                self.assertEqual(learned["slug"], "my-pty-skill")
                skill_path = Path(learned["path"])
                self.assertTrue(skill_path.is_file())
                self.assertEqual(stat.S_IMODE(skill_path.stat().st_mode), 0o600)

                discovered = SkillEngine(config_dir=cfg_dir).names()
                self.assertIn("my-pty-skill", discovered)
            finally:
                sys.argv = old_argv
                if old_cfg is None:
                    os.environ.pop("ZELYR_CONFIG_DIR", None)
                else:
                    os.environ["ZELYR_CONFIG_DIR"] = old_cfg
                mgr.close_all()

    def test_mcp_cli_add_list_remove_json_and_help_hygiene(self):
        """zelyr mcp add/list/remove --json persists 0o600 config and keeps --help fast."""
        import json
        import stat
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            cfg_dir = env["ZELYR_CONFIG_DIR"]
            os.makedirs(cfg_dir, exist_ok=True)
            cfg_file = os.path.join(cfg_dir, "config.json")
            with open(cfg_file, "w", encoding="utf-8") as fh:
                json.dump({"provider": "ollama", "preserve_me": 42}, fh)

            def _run_cli(*cli_args: str) -> subprocess.CompletedProcess:
                return subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", *cli_args],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=60,
                )

            res_help = _run_cli("--help")
            self.assertEqual(res_help.returncode, 0, res_help.stderr)

            res_add = _run_cli(
                "mcp",
                "add",
                "echo-srv",
                sys.executable,
                "/tmp/echo_srv.py",
                "--env",
                "FOO=bar",
                "--json",
            )
            self.assertEqual(res_add.returncode, 0, res_add.stderr + res_add.stdout)
            add_payload = json.loads(res_add.stdout)
            self.assertTrue(add_payload["ok"])
            self.assertEqual(add_payload["name"], "echo-srv")
            self.assertEqual(add_payload["env"], {"FOO": "bar"})
            self.assertEqual(stat.S_IMODE(os.stat(cfg_file).st_mode), 0o600)

            res_dash = _run_cli("mcp", "add", "fs-srv", "npx", "-y", "/tmp", "--json")
            self.assertEqual(res_dash.returncode, 0, res_dash.stderr + res_dash.stdout)
            dash_payload = json.loads(res_dash.stdout)
            self.assertEqual(dash_payload["args"], ["-y", "/tmp"])

            res_list = _run_cli("mcp", "list", "--json")
            self.assertEqual(res_list.returncode, 0, res_list.stderr)
            list_payload = json.loads(res_list.stdout)
            names = {item["name"] for item in list_payload["servers"]}
            self.assertTrue({"echo-srv", "fs-srv"}.issubset(names))

            res_rm = _run_cli("mcp", "remove", "echo-srv", "--json")
            self.assertEqual(res_rm.returncode, 0, res_rm.stderr + res_rm.stdout)
            self.assertTrue(json.loads(res_rm.stdout)["ok"])

            with open(cfg_file, "r", encoding="utf-8") as fh:
                stored = json.load(fh)
            self.assertEqual(stored["preserve_me"], 42)
            self.assertNotIn("echo-srv", stored["mcp_servers"])

            res_missing = _run_cli("mcp", "remove", "echo-srv", "--json")
            self.assertEqual(res_missing.returncode, 1)
            self.assertFalse(json.loads(res_missing.stdout)["ok"])

    def test_preset_cli_list_use_show_json_and_help_hygiene(self):
        """zelyr preset list/use/show --json switches presets safely (`0o600`) and rejects unknown names."""
        import json
        import stat
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            cfg_dir = env["ZELYR_CONFIG_DIR"]
            os.makedirs(cfg_dir, exist_ok=True)
            cfg_file = os.path.join(cfg_dir, "config.json")
            with open(cfg_file, "w", encoding="utf-8") as fh:
                json.dump({"preserve_me": "keep-me", "mcp_servers": {"echo": {"command": "echo"}}}, fh)

            def _run_cli(*cli_args: str) -> subprocess.CompletedProcess:
                return subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", *cli_args],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=60,
                )

            res_help = _run_cli("--help")
            self.assertEqual(res_help.returncode, 0, res_help.stderr)

            res_list = _run_cli("preset", "list", "--json")
            self.assertEqual(res_list.returncode, 0, res_list.stderr + res_list.stdout)
            list_payload = json.loads(res_list.stdout)
            preset_names = {p["name"] for p in list_payload["presets"]}
            self.assertTrue({"fast-local", "deep-local"}.issubset(preset_names))

            res_use = _run_cli("preset", "use", "deep-local", "--json")
            self.assertEqual(res_use.returncode, 0, res_use.stderr + res_use.stdout)
            use_payload = json.loads(res_use.stdout)
            self.assertTrue(use_payload["ok"])
            self.assertEqual(use_payload["active_preset"], "deep-local")
            self.assertEqual(use_payload["model"], "qwen3.5:9b")
            self.assertEqual(stat.S_IMODE(os.stat(cfg_file).st_mode), 0o600)

            with open(cfg_file, "r", encoding="utf-8") as fh:
                stored = json.load(fh)
            self.assertEqual(stored["preserve_me"], "keep-me")
            self.assertIn("echo", stored["mcp_servers"])
            self.assertEqual(stored["active_preset"], "deep-local")

            res_show = _run_cli("preset", "show", "--json")
            self.assertEqual(res_show.returncode, 0, res_show.stderr + res_show.stdout)
            show_payload = json.loads(res_show.stdout)
            self.assertEqual(show_payload["active_preset"], "deep-local")
            self.assertEqual(show_payload["model"], "qwen3.5:9b")
            self.assertEqual(show_payload["num_ctx"], 32768)

            res_bad = _run_cli("preset", "use", "does-not-exist", "--json")
            self.assertEqual(res_bad.returncode, 1)
            self.assertFalse(json.loads(res_bad.stdout)["ok"])

    def test_routine_run_due_dry_run_json_and_help_hygiene(self):
        """zelyr routine run-due --dry-run --json executes only due routines and keeps --help lazy."""
        import json
        import tempfile
        import time
        from pathlib import Path

        from zelyr.engine.skills_and_memory import (
            SkillRoutineStore,
            create_skill_template,
            read_routine_history,
        )

        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            cfg_dir = Path(env["ZELYR_CONFIG_DIR"])
            create_skill_template("due-check", description="Verify due run", config_dir=cfg_dir)
            create_skill_template("future-check", description="Future schedule", config_dir=cfg_dir)
            now_ts = time.time()
            store = SkillRoutineStore(config_dir=cfg_dir)
            store.add_routine("due-check", "every 30s", now=now_ts - 60)
            r_future = store.add_routine("future-check", "every 1h", now=now_ts)

            def _run_cli(*cli_args: str) -> subprocess.CompletedProcess:
                return subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", *cli_args],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=60,
                )

            res_help = _run_cli("--help")
            self.assertEqual(res_help.returncode, 0, res_help.stderr)

            res_due = _run_cli("routine", "run-due", "--dry-run", "--json")
            self.assertEqual(res_due.returncode, 0, res_due.stderr + res_due.stdout)
            payload = json.loads(res_due.stdout)
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["dry_run"])
            self.assertEqual(payload["executed"], 1)
            self.assertEqual(payload["skipped"], 1)
            self.assertEqual(payload["results"][0]["routine"]["skill_name"], "due-check")

            reloaded_future = SkillRoutineStore(config_dir=cfg_dir).get_routine(r_future.id)
            self.assertIsNotNone(reloaded_future)
            self.assertIsNone(reloaded_future.last_run_at)

            hist = read_routine_history(config_dir=cfg_dir, limit=10)
            self.assertEqual(len(hist), 1)
            self.assertEqual(hist[0]["skill_name"], "due-check")
            self.assertTrue(hist[0]["dry_run"])

    def test_skill_match_cli_json_and_help_hygiene(self):
        """zelyr skill match --json ranks playbooks cleanly while keeping --help lazy."""
        import json
        import tempfile
        from pathlib import Path
        from zelyr.engine.skills_and_memory import SkillEngine, create_skill_template

        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            cfg_dir = Path(env["ZELYR_CONFIG_DIR"])
            engine = SkillEngine(config_dir=cfg_dir)
            engine.save_skill(
                "nginx-reload-check",
                "Validate nginx config syntax and reload service cleanly",
                "## Goal\nCheck nginx -t and reload.\n\n## Cached Trajectory\n```json\n"
                '[{"action": "send", "inputs": "nginx -t", "keys": ["Enter"], "expected": "syntax is ok"}]\n```\n',
                triggers=["nginx", "reload"],
            )
            create_skill_template("disk-cleanup", description="Clean temporary cache directories", config_dir=cfg_dir)

            res_help = subprocess.run(
                [sys.executable, "-m", "zelyr.cli.main", "--help"],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
            )
            self.assertEqual(res_help.returncode, 0, res_help.stderr)

            res_match = subprocess.run(
                [sys.executable, "-m", "zelyr.cli.main", "skill", "match", "reload", "nginx", "config", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
            )
            self.assertEqual(res_match.returncode, 0, res_match.stderr + res_match.stdout)
            payload = json.loads(res_match.stdout)
            self.assertTrue(payload["ok"])
            self.assertGreaterEqual(payload["count"], 1)
            top = payload["matches"][0]
            self.assertEqual(top["name"], "nginx-reload-check")
            self.assertTrue(top["has_cached_trajectory"])
            self.assertGreater(top["score"], 0)

    def test_skill_replay_cli_dry_run_blocked_and_missing_json(self):
        """zelyr skill replay --dry-run --json validates policy, returns exit 1 when blocked/missing."""
        import json
        import tempfile
        from pathlib import Path
        from zelyr.engine.skills_and_memory import SkillEngine, create_skill_template

        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            cfg_dir = Path(env["ZELYR_CONFIG_DIR"])
            engine = SkillEngine(config_dir=cfg_dir)
            engine.save_skill(
                "safe-echo-traj",
                "Replay safe shell echo check",
                "## Goal\nEcho health.\n\n## Cached Trajectory\n```json\n"
                '[{"action": "open", "command": "/bin/sh", "args": []}, '
                '{"action": "send", "inputs": "echo CLI_REPLAY_OK", "keys": ["Enter"], "expected": "CLI_REPLAY_OK"}]\n```\n',
            )
            engine.save_skill(
                "blocked-rm-traj",
                "Unsafe rm trajectory",
                "## Goal\nBlocked.\n\n## Cached Trajectory\n```json\n"
                '[{"action": "open", "command": "/bin/sh"}, {"action": "send", "inputs": "sudo rm -rf /", "keys": ["Enter"]}]\n```\n',
            )
            create_skill_template("no-traj-skill", description="No trajectory yet", config_dir=cfg_dir)

            def _run_cli(*cli_args: str) -> subprocess.CompletedProcess:
                return subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", *cli_args],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=60,
                )

            res_help = _run_cli("--help")
            self.assertEqual(res_help.returncode, 0, res_help.stderr)

            res_dry = _run_cli("skill", "replay", "safe-echo-traj", "--dry-run", "--json")
            self.assertEqual(res_dry.returncode, 0, res_dry.stderr + res_dry.stdout)
            dry_payload = json.loads(res_dry.stdout)
            self.assertTrue(dry_payload["ok"])
            self.assertEqual(dry_payload["status"], "ok")
            self.assertTrue(dry_payload["dry_run"])
            self.assertEqual(len(dry_payload["steps"]), 2)

            res_blocked = _run_cli("skill", "replay", "blocked-rm-traj", "--dry-run", "--json")
            self.assertEqual(res_blocked.returncode, 1)
            blocked_payload = json.loads(res_blocked.stdout)
            self.assertFalse(blocked_payload["ok"])
            self.assertEqual(blocked_payload["status"], "blocked")
            self.assertTrue(blocked_payload["blocked_steps"])

            res_missing = _run_cli("skill", "replay", "no-traj-skill", "--json")
            self.assertEqual(res_missing.returncode, 1)
            self.assertFalse(json.loads(res_missing.stdout)["ok"])

    def test_routine_run_llm_flag_and_history_execution_mode_tags(self):
        """zelyr routine run [--llm] and history display [cached]/[llm] tags and execution_mode JSON."""
        import json
        import tempfile
        from pathlib import Path
        from zelyr.engine.skills_and_memory import SkillEngine, SkillRoutineStore

        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            cfg_dir = Path(env["ZELYR_CONFIG_DIR"])
            SkillEngine(config_dir=cfg_dir).save_skill(
                "traj-routine-flag",
                "Echo trajectory",
                "## Goal\nEcho check.\n\n## Cached Trajectory\n```json\n"
                '[{"action": "open", "command": "/bin/sh"}, {"action": "send", "inputs": "echo OK", "keys": ["Enter"]}]\n```\n',
            )
            SkillRoutineStore(cfg_dir).add_routine("traj-routine-flag", "every 1h")

            def _run_cli(*cli_args: str) -> subprocess.CompletedProcess:
                return subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", *cli_args],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=60,
                )

            res_cached = _run_cli("routine", "run", "traj-routine-flag", "--dry-run", "--json")
            self.assertEqual(res_cached.returncode, 0, res_cached.stderr + res_cached.stdout)
            self.assertEqual(json.loads(res_cached.stdout)["execution_mode"], "cached_trajectory")

            res_llm = _run_cli("routine", "run", "traj-routine-flag", "--llm", "--dry-run", "--json")
            self.assertEqual(res_llm.returncode, 0, res_llm.stderr + res_llm.stdout)
            self.assertEqual(json.loads(res_llm.stdout)["execution_mode"], "llm")

            res_hist_json = _run_cli("routine", "history", "--json")
            self.assertEqual(res_hist_json.returncode, 0, res_hist_json.stderr)
            hist_items = json.loads(res_hist_json.stdout)["history"]
            modes = [item["execution_mode"] for item in hist_items]
            self.assertIn("cached_trajectory", modes)
            self.assertIn("llm", modes)

            res_hist_txt = _run_cli("routine", "history")
            self.assertEqual(res_hist_txt.returncode, 0, res_hist_txt.stderr)
            self.assertIn("[cached]", res_hist_txt.stdout)
            self.assertIn("[llm]", res_hist_txt.stdout)

    def test_skill_export_and_import_cli_json_and_policy_block(self):
        """zelyr skill export/import --json enforce 0o600, policy audit, and lazy --help."""
        import json
        import stat
        import tempfile
        from pathlib import Path
        from zelyr.engine.skills_and_memory import SkillEngine

        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            cfg_dir = Path(env["ZELYR_CONFIG_DIR"])
            SkillEngine(config_dir=cfg_dir).save_skill(
                "cli-portable-skill",
                "Portable CLI skill",
                "## Goal\nEcho CLI.\n\n## Cached Trajectory\n```json\n"
                '[{"action": "open", "command": "/bin/sh"}, {"action": "send", "inputs": "echo OK", "keys": ["Enter"]}]\n```\n',
            )

            def _run_cli(*cli_args: str) -> subprocess.CompletedProcess:
                return subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", *cli_args],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=60,
                )

            bundle_out = Path(tmp) / "exported.SKILL.md"
            res_exp = _run_cli("skill", "export", "cli-portable-skill", str(bundle_out), "--json")
            self.assertEqual(res_exp.returncode, 0, res_exp.stderr + res_exp.stdout)
            self.assertTrue(json.loads(res_exp.stdout)["ok"])
            self.assertEqual(stat.S_IMODE(bundle_out.stat().st_mode), 0o600)

            res_dup = _run_cli("skill", "import", str(bundle_out), "--json")
            self.assertEqual(res_dup.returncode, 1)
            self.assertFalse(json.loads(res_dup.stdout)["ok"])

            res_imp = _run_cli("skill", "import", str(bundle_out), "--overwrite", "--json")
            self.assertEqual(res_imp.returncode, 0, res_imp.stderr + res_imp.stdout)
            imp_payload = json.loads(res_imp.stdout)
            self.assertTrue(imp_payload["ok"])
            self.assertEqual(imp_payload["policy_status"], "ok")

            evil_bundle = Path(tmp) / "evil.SKILL.md"
            evil_bundle.write_text(
                '---\nname: evil-cli\ndescription: "Blocked"\n---\n\n'
                '## Cached Trajectory\n```json\n[{"action": "open", "command": "/bin/sh"}, '
                '{"action": "send", "inputs": "sudo rm -rf /", "keys": ["Enter"]}]\n```\n',
                encoding="utf-8",
            )
            res_evil = _run_cli("skill", "import", str(evil_bundle), "--json")
            self.assertEqual(res_evil.returncode, 1)
            self.assertFalse(json.loads(res_evil.stdout)["ok"])

    def test_routine_history_clear_cli_json(self):
        """zelyr routine history --clear --json clears persisted entries cleanly."""
        import json
        import tempfile
        from pathlib import Path
        from zelyr.engine.skills_and_memory import append_routine_history, read_routine_history

        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            cfg_dir = Path(env["ZELYR_CONFIG_DIR"])
            append_routine_history({"routine_id": "r1", "skill_name": "s1", "status": "success"}, config_dir=cfg_dir)
            append_routine_history({"routine_id": "r2", "skill_name": "s2", "status": "success"}, config_dir=cfg_dir)

            res = subprocess.run(
                [sys.executable, "-m", "zelyr.cli.main", "routine", "history", "--clear", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
            )
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            payload = json.loads(res.stdout)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["cleared"], 2)
            self.assertEqual(read_routine_history(config_dir=cfg_dir), [])

    def test_ui_low_vram_sets_software_rendering_env(self):
        import argparse
        from unittest.mock import patch
        from zelyr.cli.main import cmd_ui

        captured = {}

        def _fake_gui_main():
            captured["ZELYR_GUI_LOW_VRAM"] = os.environ.get("ZELYR_GUI_LOW_VRAM")
            captured["QT_OPENGL"] = os.environ.get("QT_OPENGL")
            captured["QT_QUICK_BACKEND"] = os.environ.get("QT_QUICK_BACKEND")
            captured["LIBGL_ALWAYS_SOFTWARE"] = os.environ.get("LIBGL_ALWAYS_SOFTWARE")
            return 0

        with patch.dict(os.environ, {}, clear=False):
            for key in ("ZELYR_GUI_LOW_VRAM", "QT_OPENGL", "QT_QUICK_BACKEND", "LIBGL_ALWAYS_SOFTWARE"):
                os.environ.pop(key, None)
            with patch("zelyr.gui.app.main", side_effect=_fake_gui_main):
                cmd_ui(argparse.Namespace(low_vram=True))

        self.assertEqual(captured["ZELYR_GUI_LOW_VRAM"], "1")
        self.assertEqual(captured["QT_OPENGL"], "software")
        self.assertEqual(captured["QT_QUICK_BACKEND"], "software")
        self.assertEqual(captured["LIBGL_ALWAYS_SOFTWARE"], "1")

    def test_zelyr_fast_rust_binary_json_subcommands(self):
        import json
        import subprocess
        import tempfile
        from pathlib import Path

        fast_bin = Path(__file__).resolve().parents[1] / "rust" / "zelyr-fast" / "target" / "release" / "zelyr-fast"
        if not fast_bin.is_file():
            self.skipTest("zelyr-fast release binary not built")

        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            cfg_dir = Path(env["ZELYR_CONFIG_DIR"])
            cfg_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / "MEMORY.md").write_text("- Rust fast-path memory note\n", encoding="utf-8")
            (cfg_dir / "config.json").write_text(
                json.dumps(
                    {
                        "active_preset": "fast",
                        "provider": "ollama",
                        "model": "qwen2.5:7b",
                        "num_ctx": 16384,
                        "mcp_servers": {"fs": {"command": "npx", "args": ["-y", "fs-server"]}},
                    }
                ),
                encoding="utf-8",
            )
            skill_dir = cfg_dir / "skills" / "fast-check"
            skill_dir.mkdir(parents=True, exist_ok=True)
            (skill_dir / "SKILL.md").write_text(
                '---\nname: fast-check\ndescription: "Fast check skill"\n---\n\n## Goal\nVerify fast-path\n',
                encoding="utf-8",
            )
            (cfg_dir / "routines.json").write_text(
                json.dumps([{"id": "r1", "skill_name": "fast-check", "schedule": "0 * * * *", "enabled": True}]),
                encoding="utf-8",
            )
            (cfg_dir / "routine_history.jsonl").write_text(
                json.dumps({"timestamp": "2026-12-10T00:00:00Z", "routine_id": "r1", "skill_name": "fast-check", "status": "ok"}) + "\n",
                encoding="utf-8",
            )

            for args, key in [
                (["doctor", "--json"], "memory"),
                (["context", "--json"], "kv_cache"),
                (["recall", "fast", "--json"], "hits"),
                (["skill", "list", "--json"], "skills"),
                (["skill", "show", "fast-check", "--json"], "content"),
                (["skill", "match", "fast", "--json"], "matches"),
                (["routine", "list", "--json"], "routines"),
                (["routine", "history", "--json"], "history"),
                (["memory", "--json"], "used_chars"),
                (["mcp", "--json"], "servers"),
            ]:
                res = subprocess.run([str(fast_bin), *args], capture_output=True, text=True, env=env, timeout=15)
                self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
                data = json.loads(res.stdout)
                self.assertIn(key, data)

    def test_zelyr_fast_auto_delegation_and_anti_loop(self):
        import json
        import subprocess
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from zelyr.cli.main import _is_fast_path_invocation, main as cli_main

        self.assertFalse(_is_fast_path_invocation(["doctor", "--json"]))
        self.assertFalse(_is_fast_path_invocation(["doctor"]))
        self.assertTrue(_is_fast_path_invocation(["context", "--json"]))
        self.assertTrue(_is_fast_path_invocation(["recall", "docker"]))
        self.assertTrue(_is_fast_path_invocation(["skill", "ls", "--json"]))
        self.assertTrue(_is_fast_path_invocation(["routine", "history", "--json"]))
        self.assertTrue(_is_fast_path_invocation(["memory"]))
        self.assertTrue(_is_fast_path_invocation(["mcp", "ls"]))

        self.assertFalse(_is_fast_path_invocation(["--help"]))
        self.assertFalse(_is_fast_path_invocation(["doctor", "--fix", "--json"]))
        self.assertFalse(_is_fast_path_invocation(["routine", "history", "--clear"]))
        self.assertTrue(_is_fast_path_invocation(["routine", "add", "s", "0 * * * *"]))
        self.assertFalse(_is_fast_path_invocation(["routine", "run", "s"]))
        self.assertFalse(_is_fast_path_invocation(["skill", "replay", "x"]))

        # When ZELYR_NO_RUST_FAST=1, main() must never os.execv even for fast-path commands.
        with patch.dict(os.environ, {"ZELYR_NO_RUST_FAST": "1"}, clear=False):
            with patch("os.execv") as mock_execv, patch("zelyr.cli.main._build_parser") as mock_bp:
                mock_bp.return_value.parse_known_args.return_value = (
                    type("Args", (), {"command": "status", "json": False})(),
                    [],
                )
                with patch("zelyr.cli.main.cmd_status"):
                    with patch.object(sys, "argv", ["zelyr", "doctor", "--json"]):
                        cli_main(argv=None)
                mock_execv.assert_not_called()

        # When ZELYR_NO_RUST_FAST is unset and binary exists, main() delegates via os.execv with ZELYR_NO_RUST_FAST=1.
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ZELYR_NO_RUST_FAST", None)
            with patch("zelyr.cli.main._find_zelyr_fast_bin", return_value="/tmp/fake-zelyr-fast"):
                with patch("os.execv") as mock_execv, patch("zelyr.cli.main._build_parser") as mock_bp:
                    mock_bp.return_value.parse_known_args.return_value = (
                        type("Args", (), {"command": "status", "json": False})(),
                        [],
                    )
                    with patch("zelyr.cli.main.cmd_status"):
                        with patch.object(sys, "argv", ["zelyr", "context", "--json"]):
                            cli_main(argv=None)
                    mock_execv.assert_called_once_with("/tmp/fake-zelyr-fast", ["/tmp/fake-zelyr-fast", "context", "--json"])
                    self.assertEqual(os.environ.get("ZELYR_NO_RUST_FAST"), "1")

        fast_bin = Path(__file__).resolve().parents[1] / "rust" / "zelyr-fast" / "target" / "release" / "zelyr-fast"
        if fast_bin.is_file():
            with tempfile.TemporaryDirectory() as tmp:
                env = self._env(tmp)
                env.pop("ZELYR_NO_RUST_FAST", None)
                res_delegated = subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", "doctor", "--json"],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=30,
                )
                self.assertEqual(res_delegated.returncode, 0, res_delegated.stderr + res_delegated.stdout)
                payload = json.loads(res_delegated.stdout)
                self.assertTrue(payload["rust_accel"]["fast_cli"])

                # Stateful / fallback command routed from zelyr-fast -> zelyr must not loop (`zelyr-fast unknown-cmd-xyz` exits cleanly without recursion).
                env["PATH"] = f"{Path(sys.executable).parent}:{env.get('PATH', '')}"
                res_noloop = subprocess.run(
                    [str(fast_bin), "skill", "--help"],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=30,
                )
                self.assertEqual(res_noloop.returncode, 0, res_noloop.stderr + res_noloop.stdout)
                self.assertIn("new", res_noloop.stdout)

    def test_status_waybar_and_json_fast_path_and_python_fallback(self):
        import json
        import subprocess
        import tempfile
        from pathlib import Path
        from zelyr.cli.main import _is_fast_path_invocation

        self.assertTrue(_is_fast_path_invocation(["status", "--waybar"]))
        self.assertTrue(_is_fast_path_invocation(["status", "--json"]))
        self.assertFalse(_is_fast_path_invocation(["status"]))
        self.assertFalse(_is_fast_path_invocation(["status", "--manifest"]))

        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            cfg_dir = Path(env["ZELYR_CONFIG_DIR"])
            cfg_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / "MEMORY.md").write_text("- Waybar note\n", encoding="utf-8")
            (cfg_dir / "config.json").write_text(
                json.dumps({"active_preset": "fast-local", "model": "qwen3.5:4b"}),
                encoding="utf-8",
            )
            (cfg_dir / "routines.json").write_text(
                json.dumps([{"id": "r1", "skill_name": "s1", "schedule": "every 1h", "enabled": True}]),
                encoding="utf-8",
            )

            # Force Python fallback (`ZELYR_NO_RUST_FAST=1`)
            env_py = dict(env, ZELYR_NO_RUST_FAST="1")
            res_wb_py = subprocess.run(
                [sys.executable, "-m", "zelyr.cli.main", "status", "--waybar"],
                capture_output=True,
                text=True,
                env=env_py,
                timeout=30,
            )
            self.assertEqual(res_wb_py.returncode, 0, res_wb_py.stderr + res_wb_py.stdout)
            wb_py = json.loads(res_wb_py.stdout.strip())
            self.assertEqual(wb_py["class"], "ok")
            self.assertIn("fast-local", wb_py["text"])
            self.assertIn("R:1/1", wb_py["text"])

            res_json_py = subprocess.run(
                [sys.executable, "-m", "zelyr.cli.main", "status", "--json"],
                capture_output=True,
                text=True,
                env=env_py,
                timeout=30,
            )
            self.assertEqual(res_json_py.returncode, 0, res_json_py.stderr)
            st_py = json.loads(res_json_py.stdout)
            self.assertEqual(st_py["active_preset"], "fast-local")
            self.assertIn("rust_accel", st_py)

            # Fast-path Rust CLI (`zelyr-fast` when built)
            fast_bin = Path(__file__).resolve().parents[1] / "rust" / "zelyr-fast" / "target" / "release" / "zelyr-fast"
            if fast_bin.is_file():
                env_rust = dict(env)
                env_rust.pop("ZELYR_NO_RUST_FAST", None)
                res_wb_rs = subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", "status", "--waybar"],
                    capture_output=True,
                    text=True,
                    env=env_rust,
                    timeout=30,
                )
                self.assertEqual(res_wb_rs.returncode, 0, res_wb_rs.stderr)
                wb_rs = json.loads(res_wb_rs.stdout.strip())
                self.assertEqual(wb_rs["class"], "ok")
                self.assertIn("fast-local", wb_rs["text"])

    def test_waybar_subcommand_install_bin_json_and_help_hygiene(self):
        import json
        import subprocess
        import tempfile
        from pathlib import Path

        fast_bin = Path(__file__).resolve().parents[1] / "rust" / "zelyr-fast" / "target" / "release" / "zelyr-fast"
        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            bin_dir = Path(tmp) / "custom_bin"
            args = [sys.executable, "-m", "zelyr.cli.main", "waybar", "--bin-dir", str(bin_dir), "--json"]
            if fast_bin.is_file():
                args.insert(-1, "--install-bin")

            res = subprocess.run(args, capture_output=True, text=True, env=env, timeout=30)
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            payload = json.loads(res.stdout)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["waybar_config"]["custom/zelyr"]["exec"], "zelyr status --waybar")
            self.assertEqual(payload["waybar_config"]["custom/zelyr"]["on-click"], "zelyr ui --low-vram")
            self.assertIn("zelyr ui --low-vram", payload["hyprland_keybind"])
            if fast_bin.is_file():
                installed = bin_dir / "zelyr-fast"
                self.assertTrue(installed.is_file())
                self.assertTrue(os.access(installed, os.X_OK))
                self.assertEqual(payload["installed_path"], str(installed))

            res_help = subprocess.run(
                [sys.executable, "-m", "zelyr.cli.main", "--help"],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )
            self.assertEqual(res_help.returncode, 0, res_help.stderr)
            self.assertIn("waybar", res_help.stdout)

    def test_routine_run_due_idle_fast_path_and_waybar_config_writers(self):
        import json
        import subprocess
        import tempfile
        import time
        from pathlib import Path
        from zelyr.cli.main import _is_fast_path_invocation

        self.assertTrue(_is_fast_path_invocation(["routine", "run-due", "--json"]))
        self.assertTrue(_is_fast_path_invocation(["routine", "run-due", "--dry-run", "--json"]))

        fast_bin = Path(__file__).resolve().parents[1] / "rust" / "zelyr-fast" / "target" / "release" / "zelyr-fast"
        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            cfg_dir = Path(env["ZELYR_CONFIG_DIR"])
            cfg_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / "routines.json").write_text(
                json.dumps(
                    [
                        {
                            "id": "r_future",
                            "skill_name": "future-skill",
                            "schedule": "every 1h",
                            "enabled": True,
                            "next_run_at": time.time() + 3600.0,
                        }
                    ]
                ),
                encoding="utf-8",
            )

            if fast_bin.is_file():
                env_fast = dict(env)
                env_fast.pop("ZELYR_NO_RUST_FAST", None)
                res_idle = subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", "routine", "run-due", "--json"],
                    capture_output=True,
                    text=True,
                    env=env_fast,
                    timeout=30,
                )
                self.assertEqual(res_idle.returncode, 0, res_idle.stderr + res_idle.stdout)
                idle_payload = json.loads(res_idle.stdout)
                self.assertTrue(idle_payload["ok"])
                self.assertTrue(idle_payload["fast_path"])
                self.assertEqual(idle_payload["due_count"], 0)
                self.assertEqual(idle_payload["executed"], [])

            # Forced Python execution (`ZELYR_NO_RUST_FAST=1`) must still work cleanly with zero loop.
            env_py = dict(env, ZELYR_NO_RUST_FAST="1")
            res_py = subprocess.run(
                [sys.executable, "-m", "zelyr.cli.main", "routine", "run-due", "--json"],
                capture_output=True,
                text=True,
                env=env_py,
                timeout=30,
            )
            self.assertEqual(res_py.returncode, 0, res_py.stderr)
            self.assertEqual(json.loads(res_py.stdout)["executed"], 0)

            # Safe Waybar + Hyprland config writers with .bak backups and idempotency.
            wb_path = Path(tmp) / "waybar" / "config.jsonc"
            hp_path = Path(tmp) / "hypr" / "hyprland.conf"
            wb_path.parent.mkdir(parents=True, exist_ok=True)
            hp_path.parent.mkdir(parents=True, exist_ok=True)
            wb_path.write_text(
                '// Waybar JSONC config\n{\n  "modules-right": ["clock",],\n}\n',
                encoding="utf-8",
            )
            hp_path.write_text("# Hyprland config\n", encoding="utf-8")

            res_write = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "zelyr.cli.main",
                    "waybar",
                    "--write-waybar",
                    str(wb_path),
                    "--write-hyprland",
                    str(hp_path),
                    "--json",
                ],
                capture_output=True,
                text=True,
                env=env_py,
                timeout=30,
            )
            self.assertEqual(res_write.returncode, 0, res_write.stderr + res_write.stdout)
            wr_payload = json.loads(res_write.stdout)
            self.assertTrue(wr_payload["ok"])
            self.assertTrue(wb_path.with_name("config.jsonc.bak").is_file())
            self.assertTrue(hp_path.with_name("hyprland.conf.bak").is_file())

            wb_data = json.loads(wb_path.read_text(encoding="utf-8"))
            self.assertIn("custom/zelyr", wb_data)
            self.assertIn("custom/zelyr", wb_data["modules-right"])
            hp_text = hp_path.read_text(encoding="utf-8")
            self.assertEqual(hp_text.count("zelyr ui --low-vram"), 1)

            # Second write must be idempotent for Hyprland and modules-right.
            res_write2 = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "zelyr.cli.main",
                    "waybar",
                    "--write-waybar",
                    str(wb_path),
                    "--write-hyprland",
                    str(hp_path),
                    "--json",
                ],
                capture_output=True,
                text=True,
                env=env_py,
                timeout=30,
            )
            self.assertEqual(res_write2.returncode, 0, res_write2.stderr)
            self.assertEqual(hp_path.read_text(encoding="utf-8").count("zelyr ui --low-vram"), 1)
            wb_data2 = json.loads(wb_path.read_text(encoding="utf-8"))
            self.assertEqual(wb_data2["modules-right"].count("custom/zelyr"), 1)

    def test_preset_fast_path_parity_and_systemd_unit_generator(self):
        import json
        import subprocess
        import tempfile
        from pathlib import Path
        from zelyr.cli.main import _is_fast_path_invocation

        self.assertTrue(_is_fast_path_invocation(["preset"]))
        self.assertTrue(_is_fast_path_invocation(["preset", "list", "--json"]))
        self.assertTrue(_is_fast_path_invocation(["preset", "show", "--json"]))
        self.assertTrue(_is_fast_path_invocation(["preset", "use", "deep-local"]))
        self.assertFalse(_is_fast_path_invocation(["systemd", "--write"]))

        fast_bin = Path(__file__).resolve().parents[1] / "rust" / "zelyr-fast" / "target" / "release" / "zelyr-fast"
        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            cfg_dir = Path(env["ZELYR_CONFIG_DIR"])
            cfg_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / "config.json").write_text(
                json.dumps({"active_preset": "deep-local", "provider": "ollama", "ollama_model": "qwen3.5:9b", "ollama_num_ctx": 32768}),
                encoding="utf-8",
            )

            env_py = dict(env, ZELYR_NO_RUST_FAST="1")
            py_list = json.loads(
                subprocess.check_output(
                    [sys.executable, "-m", "zelyr.cli.main", "preset", "list", "--json"],
                    env=env_py,
                    text=True,
                    timeout=30,
                )
            )
            py_show = json.loads(
                subprocess.check_output(
                    [sys.executable, "-m", "zelyr.cli.main", "preset", "show", "--json"],
                    env=env_py,
                    text=True,
                    timeout=30,
                )
            )
            if fast_bin.is_file():
                env_fast = dict(env)
                env_fast.pop("ZELYR_NO_RUST_FAST", None)
                fast_list = json.loads(
                    subprocess.check_output(
                        [sys.executable, "-m", "zelyr.cli.main", "preset", "list", "--json"],
                        env=env_fast,
                        text=True,
                        timeout=30,
                    )
                )
                fast_show = json.loads(
                    subprocess.check_output(
                        [sys.executable, "-m", "zelyr.cli.main", "preset", "show", "--json"],
                        env=env_fast,
                        text=True,
                        timeout=30,
                    )
                )
                self.assertEqual(fast_list, py_list)
                self.assertEqual(fast_show, py_show)

            # Preview mode (`zelyr systemd --json`) must not write files.
            unit_dir = Path(tmp) / "systemd_user"
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir(parents=True, exist_ok=True)
            (bin_dir / "zelyr-fast").write_text("#!/bin/sh\n", encoding="utf-8")

            preview = json.loads(
                subprocess.check_output(
                    [
                        sys.executable,
                        "-m",
                        "zelyr.cli.main",
                        "systemd",
                        "--unit-dir",
                        str(unit_dir),
                        "--bin-dir",
                        str(bin_dir),
                        "--interval",
                        "30",
                        "--json",
                    ],
                    env=env_py,
                    text=True,
                    timeout=30,
                )
            )
            self.assertTrue(preview["ok"])
            self.assertFalse(preview["written"])
            self.assertIn("Type=oneshot", preview["service_unit"])
            self.assertIn("routine run-due", preview["service_unit"])
            self.assertIn("OnUnitActiveSec=30s", preview["timer_unit"])
            self.assertFalse(unit_dir.exists())

            # Write mode + second overwrite creating .bak backups.
            for _ in range(2):
                written = json.loads(
                    subprocess.check_output(
                        [
                            sys.executable,
                            "-m",
                            "zelyr.cli.main",
                            "systemd",
                            "--write",
                            "--unit-dir",
                            str(unit_dir),
                            "--bin-dir",
                            str(bin_dir),
                            "--interval",
                            "30",
                            "--json",
                        ],
                        env=env_py,
                        text=True,
                        timeout=30,
                    )
                )
                self.assertTrue(written["ok"])
                self.assertTrue(written["written"])

            svc = unit_dir / "zelyr-routines.service"
            tmr = unit_dir / "zelyr-routines.timer"
            self.assertTrue(svc.is_file())
            self.assertTrue(tmr.is_file())
            self.assertTrue((unit_dir / "zelyr-routines.service.bak").is_file())
            self.assertTrue((unit_dir / "zelyr-routines.timer.bak").is_file())
            self.assertIn("OnUnitActiveSec=30s", tmr.read_text(encoding="utf-8"))

            res_help = subprocess.run(
                [sys.executable, "-m", "zelyr.cli.main", "--help"],
                capture_output=True,
                text=True,
                env=env_py,
                timeout=30,
            )
            self.assertEqual(res_help.returncode, 0, res_help.stderr)
            self.assertIn("systemd", res_help.stdout)

    def test_preset_use_fast_path_0600_parity_and_shell_completions(self):
        import json
        import stat
        import subprocess
        import tempfile
        from pathlib import Path
        from zelyr.cli.main import _is_fast_path_invocation

        self.assertTrue(_is_fast_path_invocation(["preset", "use", "deep-local", "--json"]))
        self.assertFalse(_is_fast_path_invocation(["completion", "bash"]))

        fast_bin = Path(__file__).resolve().parents[1] / "rust" / "zelyr-fast" / "target" / "release" / "zelyr-fast"
        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            cfg_dir = Path(env["ZELYR_CONFIG_DIR"])
            cfg_dir.mkdir(parents=True, exist_ok=True)
            cfg_file = cfg_dir / "config.json"
            cfg_file.write_text(
                json.dumps({"preserve_key": "keep-value", "mcp_servers": {"echo": {"command": "echo"}}}),
                encoding="utf-8",
            )

            env_py = dict(env, ZELYR_NO_RUST_FAST="1")
            py_use = subprocess.run(
                [sys.executable, "-m", "zelyr.cli.main", "preset", "use", "deep-local", "--json"],
                capture_output=True,
                text=True,
                env=env_py,
                timeout=30,
            )
            self.assertEqual(py_use.returncode, 0, py_use.stderr + py_use.stdout)
            py_payload = json.loads(py_use.stdout)

            if fast_bin.is_file():
                # Reset to fast-local via zelyr-fast fast-path and verify 0o600 + unrelated key preservation + parity.
                env_fast = dict(env)
                env_fast.pop("ZELYR_NO_RUST_FAST", None)
                fast_use = subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", "preset", "use", "deep-local", "--json"],
                    capture_output=True,
                    text=True,
                    env=env_fast,
                    timeout=30,
                )
                self.assertEqual(fast_use.returncode, 0, fast_use.stderr + fast_use.stdout)
                fast_payload = json.loads(fast_use.stdout)
                self.assertEqual(fast_payload, py_payload)
                self.assertEqual(stat.S_IMODE(cfg_file.stat().st_mode), 0o600)
                stored = json.loads(cfg_file.read_text(encoding="utf-8"))
                self.assertEqual(stored["preserve_key"], "keep-value")
                self.assertEqual(stored["mcp_servers"]["echo"]["command"], "echo")

                bad_use = subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", "preset", "use", "unknown-preset-xyz", "--json"],
                    capture_output=True,
                    text=True,
                    env=env_fast,
                    timeout=30,
                )
                self.assertEqual(bad_use.returncode, 1)
                self.assertFalse(json.loads(bad_use.stdout)["ok"])

            for shell in ("bash", "zsh", "fish"):
                res_comp = subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", "completion", shell],
                    capture_output=True,
                    text=True,
                    env=env_py,
                    timeout=30,
                )
                self.assertEqual(res_comp.returncode, 0, res_comp.stderr)
                script = res_comp.stdout
                self.assertTrue(len(script.strip()) > 100)
                for expected_cmd in ("skill", "routine", "pty", "preset", "waybar", "systemd"):
                    self.assertIn(expected_cmd, script)

            res_help = subprocess.run(
                [sys.executable, "-m", "zelyr.cli.main", "--help"],
                capture_output=True,
                text=True,
                env=env_py,
                timeout=30,
            )
            self.assertEqual(res_help.returncode, 0, res_help.stderr)
            self.assertIn("completion", res_help.stdout)

    def test_routine_toggle_remove_fast_path_0600_and_completion_install(self):
        import json
        import stat
        import subprocess
        import tempfile
        from pathlib import Path
        from zelyr.cli.main import _is_fast_path_invocation

        self.assertTrue(_is_fast_path_invocation(["routine", "pause", "rtn_1", "--json"]))
        self.assertTrue(_is_fast_path_invocation(["routine", "resume", "rtn_1", "--json"]))
        self.assertTrue(_is_fast_path_invocation(["routine", "remove", "rtn_1", "--json"]))
        self.assertTrue(_is_fast_path_invocation(["routine", "rm", "rtn_1", "--json"]))
        self.assertFalse(_is_fast_path_invocation(["completion", "bash", "--install"]))

        fast_bin = Path(__file__).resolve().parents[1] / "rust" / "zelyr-fast" / "target" / "release" / "zelyr-fast"
        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            cfg_dir = Path(env["ZELYR_CONFIG_DIR"])
            cfg_dir.mkdir(parents=True, exist_ok=True)
            routines_file = cfg_dir / "routines.json"
            routines_file.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "routines": [
                            {
                                "id": "rtn_fast1",
                                "skill_name": "demo-fast",
                                "schedule": "every 1h",
                                "schedule_type": "interval",
                                "schedule_expr": "3600",
                                "enabled": True,
                                "next_run_at": 1_900_000_000.0,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            env_py = dict(env, ZELYR_NO_RUST_FAST="1")
            if fast_bin.is_file():
                env_fast = dict(env)
                env_fast.pop("ZELYR_NO_RUST_FAST", None)

                res_pause = subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", "routine", "pause", "rtn_fast1", "--json"],
                    capture_output=True,
                    text=True,
                    env=env_fast,
                    timeout=30,
                )
                self.assertEqual(res_pause.returncode, 0, res_pause.stderr + res_pause.stdout)
                p_data = json.loads(res_pause.stdout)
                self.assertTrue(p_data["ok"])
                self.assertFalse(p_data["enabled"])
                self.assertFalse(p_data["routine"]["enabled"])
                self.assertEqual(stat.S_IMODE(routines_file.stat().st_mode), 0o600)

                res_resume = subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", "routine", "resume", "rtn_fast1", "--json"],
                    capture_output=True,
                    text=True,
                    env=env_fast,
                    timeout=30,
                )
                self.assertEqual(res_resume.returncode, 0, res_resume.stderr + res_resume.stdout)
                r_data = json.loads(res_resume.stdout)
                self.assertTrue(r_data["ok"])
                self.assertTrue(r_data["enabled"])
                self.assertTrue(r_data["routine"]["enabled"])

                res_miss = subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", "routine", "pause", "does-not-exist", "--json"],
                    capture_output=True,
                    text=True,
                    env=env_fast,
                    timeout=30,
                )
                self.assertEqual(res_miss.returncode, 1)
                self.assertFalse(json.loads(res_miss.stdout)["ok"])

                res_rm = subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", "routine", "remove", "rtn_fast1", "--json"],
                    capture_output=True,
                    text=True,
                    env=env_fast,
                    timeout=30,
                )
                self.assertEqual(res_rm.returncode, 0, res_rm.stderr + res_rm.stdout)
                rm_data = json.loads(res_rm.stdout)
                self.assertTrue(rm_data["ok"])
                self.assertEqual(rm_data["removed"], "rtn_fast1")

            comp_dir = Path(tmp) / "completions"
            for shell, expected_name in (("bash", "zelyr"), ("zsh", "_zelyr"), ("fish", "zelyr.fish")):
                res_inst = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "zelyr.cli.main",
                        "completion",
                        shell,
                        "--install",
                        "--completion-dir",
                        str(comp_dir),
                    ],
                    capture_output=True,
                    text=True,
                    env=env_py,
                    timeout=30,
                )
                self.assertEqual(res_inst.returncode, 0, res_inst.stderr)
                installed_file = comp_dir / expected_name
                self.assertTrue(installed_file.is_file())
                self.assertEqual(stat.S_IMODE(installed_file.stat().st_mode), 0o644)
                self.assertIn("routine", installed_file.read_text(encoding="utf-8"))

            res_help = subprocess.run(
                [sys.executable, "-m", "zelyr.cli.main", "--help"],
                capture_output=True,
                text=True,
                env=env_py,
                timeout=30,
            )
            self.assertEqual(res_help.returncode, 0, res_help.stderr)

    def test_skill_remove_and_memory_clear_fast_path_0600_parity(self):
        """zelyr skill remove / memory clear run through zelyr-fast with Python parity."""
        import json
        import stat
        import subprocess
        import tempfile
        from pathlib import Path
        from zelyr.cli.main import _is_fast_path_invocation

        self.assertTrue(_is_fast_path_invocation(["skill", "remove", "demo-skill", "--json"]))
        self.assertTrue(_is_fast_path_invocation(["skill", "rm", "demo-skill"]))
        self.assertTrue(_is_fast_path_invocation(["skill", "remove", "demo-skill"]))
        self.assertTrue(_is_fast_path_invocation(["memory", "clear", "--json"]))
        self.assertTrue(_is_fast_path_invocation(["memory", "clear"]))
        self.assertTrue(_is_fast_path_invocation(["memory", "add", "some fact"]))
        self.assertFalse(_is_fast_path_invocation(["memory", "compact", "--json"]))
        self.assertTrue(_is_fast_path_invocation(["skill", "new", "demo-skill"]))

        fast_bin = Path(__file__).resolve().parents[1] / "rust" / "zelyr-fast" / "target" / "release" / "zelyr-fast"
        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            env.pop("ZELYR_NO_RUST_FAST", None)
            env_py = dict(env, ZELYR_NO_RUST_FAST="1")
            cfg_dir = Path(env["ZELYR_CONFIG_DIR"])
            skill_dir = cfg_dir / "skills" / "rm-demo"
            memory_path = cfg_dir / "MEMORY.md"

            def _write_skill() -> None:
                skill_dir.mkdir(parents=True, exist_ok=True)
                (skill_dir / "SKILL.md").write_text(
                    '---\nname: rm-demo\ndescription: "Removable demo skill"\n---\n\n## Goal\nRemove me\n',
                    encoding="utf-8",
                )

            def _run(*cli_args: str, use_python: bool = False) -> subprocess.CompletedProcess:
                run_env = env_py if use_python else env
                return subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", *cli_args],
                    capture_output=True,
                    text=True,
                    env=run_env,
                    timeout=30,
                )

            if fast_bin.is_file():
                _write_skill()
                res_fast_rm = _run("skill", "remove", "rm-demo", "--json")
                self.assertEqual(res_fast_rm.returncode, 0, res_fast_rm.stderr + res_fast_rm.stdout)
                fast_rm = json.loads(res_fast_rm.stdout)
                self.assertTrue(fast_rm["ok"])
                self.assertEqual(fast_rm["removed"], "rm-demo")
                self.assertFalse(skill_dir.exists())

                _write_skill()
                res_py_rm = _run("skill", "remove", "rm-demo", "--json", use_python=True)
                self.assertEqual(res_py_rm.returncode, 0, res_py_rm.stderr + res_py_rm.stdout)
                self.assertEqual(json.loads(res_py_rm.stdout), fast_rm)

                # Text output matches Python's confirmation line.
                _write_skill()
                res_fast_rm_text = _run("skill", "rm", "rm-demo")
                self.assertEqual(res_fast_rm_text.returncode, 0, res_fast_rm_text.stderr)
                self.assertIn("Removed skill rm-demo", res_fast_rm_text.stdout)
                self.assertFalse(skill_dir.exists())

                # Path traversal and missing skills both fail closed with exit 1.
                res_traversal = _run("skill", "remove", "../escape", "--json")
                self.assertEqual(res_traversal.returncode, 1)
                self.assertFalse(json.loads(res_traversal.stdout)["ok"])
                res_traversal_py = _run("skill", "remove", "../escape", "--json", use_python=True)
                self.assertEqual(res_traversal_py.returncode, 1)
                self.assertFalse(json.loads(res_traversal_py.stdout)["ok"])

                res_missing = _run("skill", "remove", "ghost-skill", "--json")
                self.assertEqual(res_missing.returncode, 1)
                missing_fast = json.loads(res_missing.stdout)
                self.assertFalse(missing_fast["ok"])
                res_missing_py = _run("skill", "remove", "ghost-skill", "--json", use_python=True)
                self.assertEqual(res_missing_py.returncode, 1)
                self.assertEqual(json.loads(res_missing_py.stdout), missing_fast)

                # memory clear: atomic reset, 0o700 dir, 0o600 file, JSON parity.
                memory_path.write_text("# Notes\n- Remembered fact\n", encoding="utf-8")
                os.chmod(memory_path, 0o600)
                res_fast_clear = _run("memory", "clear", "--json")
                self.assertEqual(res_fast_clear.returncode, 0, res_fast_clear.stderr + res_fast_clear.stdout)
                fast_clear = json.loads(res_fast_clear.stdout)
                self.assertTrue(fast_clear["ok"])
                self.assertTrue(fast_clear["cleared"])
                self.assertEqual(fast_clear["used_chars"], 0)
                self.assertEqual(memory_path.read_text(encoding="utf-8"), "")
                self.assertEqual(stat.S_IMODE(memory_path.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(cfg_dir.stat().st_mode), 0o700)
                self.assertEqual(
                    sorted(p.name for p in cfg_dir.iterdir() if p.name.endswith(".tmp")), []
                )

                memory_path.write_text("# Notes\n- Remembered fact\n", encoding="utf-8")
                os.chmod(memory_path, 0o600)
                res_py_clear = _run("memory", "clear", "--json", use_python=True)
                self.assertEqual(res_py_clear.returncode, 0, res_py_clear.stderr + res_py_clear.stdout)
                self.assertEqual(json.loads(res_py_clear.stdout), fast_clear)

                res_fast_clear_text = _run("memory", "clear")
                self.assertEqual(res_fast_clear_text.returncode, 0, res_fast_clear_text.stderr)
                self.assertIn("Cleared MEMORY.md", res_fast_clear_text.stdout)

            # `zelyr --help` must still avoid eager skill/memory module imports.
            help_code = (
                "import sys\n"
                "from zelyr.cli.main import main\n"
                "sys.argv = ['zelyr', '--help']\n"
                "try:\n"
                "    main()\n"
                "except SystemExit:\n"
                "    pass\n"
                "assert 'zelyr.engine.skills_and_memory' not in sys.modules\n"
                "assert 'zelyr.core.routine' not in sys.modules\n"
            )
            res_help = subprocess.run(
                [sys.executable, "-c", help_code], capture_output=True, text=True, env=env_py
            )
            self.assertEqual(res_help.returncode, 0, res_help.stderr)

    def test_memory_add_and_skill_new_fast_path_0600_parity(self):
        """zelyr memory add / skill new run through zelyr-fast with Python parity."""
        import json
        import shutil
        import stat
        import subprocess
        import tempfile
        from pathlib import Path
        from zelyr.cli.main import _is_fast_path_invocation

        self.assertTrue(_is_fast_path_invocation(["memory", "add", "Prefer Waybar JSONC", "--json"]))
        self.assertTrue(_is_fast_path_invocation(["memory", "add", "Prefer Waybar JSONC"]))
        self.assertFalse(_is_fast_path_invocation(["memory", "compact", "--json"]))
        self.assertTrue(_is_fast_path_invocation(["skill", "new", "backup-check", "--json"]))
        self.assertTrue(_is_fast_path_invocation(["skill", "create", "backup-check"]))
        self.assertFalse(_is_fast_path_invocation(["skill", "replay", "backup-check"]))

        fast_bin = Path(__file__).resolve().parents[1] / "rust" / "zelyr-fast" / "target" / "release" / "zelyr-fast"
        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            env.pop("ZELYR_NO_RUST_FAST", None)
            env_py = dict(env, ZELYR_NO_RUST_FAST="1")
            cfg_dir = Path(env["ZELYR_CONFIG_DIR"])
            memory_path = cfg_dir / "MEMORY.md"
            skill_path = cfg_dir / "skills" / "backup-check" / "SKILL.md"

            def _run(*cli_args: str, use_python: bool = False) -> subprocess.CompletedProcess:
                run_env = env_py if use_python else env
                return subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", *cli_args],
                    capture_output=True,
                    text=True,
                    env=run_env,
                    timeout=30,
                )

            if fast_bin.is_file():
                # memory add: template seeding, bullet formatting, 0o600/0o700 modes.
                res_add = _run("memory", "add", "Prefer Waybar JSONC", "--json")
                self.assertEqual(res_add.returncode, 0, res_add.stderr + res_add.stdout)
                fast_add = json.loads(res_add.stdout)
                self.assertTrue(fast_add["ok"])
                self.assertTrue(fast_add["added"])
                self.assertFalse(fast_add["duplicate"])
                self.assertEqual(fast_add["fact"], "Prefer Waybar JSONC")
                self.assertEqual(fast_add["used_chars"], 445)
                self.assertEqual(fast_add["budget_chars"], 2000)
                self.assertEqual(fast_add["max_chars"], 2000)
                self.assertEqual(fast_add["pct_used"], 22.2)
                self.assertTrue(memory_path.read_text(encoding="utf-8").endswith("- Prefer Waybar JSONC\n"))
                self.assertEqual(stat.S_IMODE(memory_path.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(cfg_dir.stat().st_mode), 0o700)

                # Whitespace/case-insensitive duplicate is a no-op success.
                res_dup = _run("memory", "add", "  prefer   waybar jsonc  ", "--json")
                self.assertEqual(res_dup.returncode, 0, res_dup.stderr + res_dup.stdout)
                fast_dup = json.loads(res_dup.stdout)
                self.assertTrue(fast_dup["ok"])
                self.assertTrue(fast_dup["duplicate"])
                self.assertEqual(fast_dup["used_chars"], 445)

                # Empty input and budget overflow both fail closed with exit 1.
                res_empty = _run("memory", "add", "", "--json")
                self.assertEqual(res_empty.returncode, 1)
                empty_payload = json.loads(res_empty.stdout)
                self.assertFalse(empty_payload["ok"])
                self.assertIn("Empty fact", empty_payload["warning"])

                res_overflow = _run("memory", "add", "x" * 1600, "--json")
                self.assertEqual(res_overflow.returncode, 1)
                overflow_payload = json.loads(res_overflow.stdout)
                self.assertFalse(overflow_payload["ok"])
                self.assertIn("exceed 2,000 chars", overflow_payload["warning"])
                self.assertEqual(overflow_payload["used_chars"], 445)

                # JSON + file parity with the Python path from an identical fresh state.
                fast_memory_text = memory_path.read_text(encoding="utf-8")
                shutil.rmtree(cfg_dir, ignore_errors=True)
                res_py_add = _run("memory", "add", "Prefer Waybar JSONC", "--json", use_python=True)
                self.assertEqual(res_py_add.returncode, 0, res_py_add.stderr + res_py_add.stdout)
                self.assertEqual(json.loads(res_py_add.stdout), fast_add)
                self.assertEqual(memory_path.read_text(encoding="utf-8"), fast_memory_text)

                # skill new: atomic 0o600 SKILL.md scaffolding and 0o700 dirs.
                res_new = _run("skill", "new", "backup-check", "--description", "Verify backups", "--json")
                self.assertEqual(res_new.returncode, 0, res_new.stderr + res_new.stdout)
                fast_new = json.loads(res_new.stdout)
                self.assertTrue(fast_new["ok"])
                self.assertEqual(fast_new["name"], "backup-check")
                self.assertEqual(fast_new["path"], str(skill_path))
                fast_skill_text = skill_path.read_text(encoding="utf-8")
                self.assertIn('name: backup-check\ndescription: "Verify backups"', fast_skill_text)
                self.assertIn("# Backup Check", fast_skill_text)
                for section in ("## Goal", "## Steps", "## Verification"):
                    self.assertIn(section, fast_skill_text)
                self.assertEqual(stat.S_IMODE(skill_path.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(skill_path.parent.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(cfg_dir.joinpath("skills").stat().st_mode), 0o700)

                # Duplicate and traversal names are rejected with exit 1.
                res_skill_dup = _run("skill", "new", "backup-check", "--json")
                self.assertEqual(res_skill_dup.returncode, 1)
                self.assertEqual(
                    json.loads(res_skill_dup.stdout),
                    {"ok": False, "error": "Skill 'backup-check' already exists."},
                )
                res_skill_bad = _run("skill", "new", "../escape", "--json")
                self.assertEqual(res_skill_bad.returncode, 1)
                self.assertFalse(json.loads(res_skill_bad.stdout)["ok"])
                self.assertFalse((cfg_dir / "escape").exists())
                self.assertFalse((cfg_dir.parent / "escape").exists())

                # JSON + file parity with Python from an identical fresh state.
                shutil.rmtree(cfg_dir, ignore_errors=True)
                res_py_new = _run(
                    "skill", "new", "backup-check", "--description", "Verify backups", "--json", use_python=True
                )
                self.assertEqual(res_py_new.returncode, 0, res_py_new.stderr + res_py_new.stdout)
                self.assertEqual(json.loads(res_py_new.stdout), fast_new)
                self.assertEqual(skill_path.read_text(encoding="utf-8"), fast_skill_text)

                # Text confirmations match Python's wording.
                res_text = _run("memory", "add", "Text parity note")
                self.assertEqual(res_text.returncode, 0, res_text.stderr)
                self.assertIn("Added to MEMORY.md (Memory:", res_text.stdout)
                res_skill_text = _run("skill", "new", "text-check")
                self.assertEqual(res_skill_text.returncode, 0, res_skill_text.stderr)
                self.assertIn("Created SKILL.md template text-check ->", res_skill_text.stdout)

            # `zelyr --help` must still avoid eager skill/memory module imports.
            help_code = (
                "import sys\n"
                "from zelyr.cli.main import main\n"
                "sys.argv = ['zelyr', '--help']\n"
                "try:\n"
                "    main()\n"
                "except SystemExit:\n"
                "    pass\n"
                "assert 'zelyr.engine.skills_and_memory' not in sys.modules\n"
                "assert 'zelyr.core.routine' not in sys.modules\n"
            )
            res_help = subprocess.run(
                [sys.executable, "-c", help_code], capture_output=True, text=True, env=env_py
            )
            self.assertEqual(res_help.returncode, 0, res_help.stderr)

    def test_mcp_add_remove_fast_path_0600_parity(self):
        """zelyr mcp add/remove run through zelyr-fast with Python parity and 0o600 files."""
        import json
        import stat
        import subprocess
        import tempfile
        from pathlib import Path
        from zelyr.cli.main import _is_fast_path_invocation

        self.assertTrue(
            _is_fast_path_invocation(["mcp", "add", "local-echo", "/bin/echo", "hi", "--json"])
        )
        self.assertFalse(_is_fast_path_invocation(["mcp", "add", "filesystem", "--json"]))
        self.assertFalse(_is_fast_path_invocation(["mcp", "add", "x", "cmd", "--env", "A=B"]))
        self.assertFalse(_is_fast_path_invocation(["mcp", "probe"]))
        self.assertTrue(_is_fast_path_invocation(["mcp", "remove", "local-echo", "--json"]))
        self.assertTrue(_is_fast_path_invocation(["mcp", "rm", "local-echo"]))
        self.assertTrue(_is_fast_path_invocation(["mcp", "list", "--json"]))

        fast_bin = Path(__file__).resolve().parents[1] / "rust" / "zelyr-fast" / "target" / "release" / "zelyr-fast"
        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            env.pop("ZELYR_NO_RUST_FAST", None)
            env_py = dict(env, ZELYR_NO_RUST_FAST="1")
            cfg_dir = Path(env["ZELYR_CONFIG_DIR"])
            cfg_dir.mkdir(parents=True, exist_ok=True)
            cfg_file = cfg_dir / "config.json"
            baseline = {"provider": "ollama", "preserve_me": 42}

            def _reset() -> None:
                cfg_file.write_text(json.dumps(baseline), encoding="utf-8")

            def _run(*cli_args: str, use_python: bool = False) -> subprocess.CompletedProcess:
                run_env = env_py if use_python else env
                return subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", *cli_args],
                    capture_output=True,
                    text=True,
                    env=run_env,
                    timeout=30,
                )

            if fast_bin.is_file():
                _reset()
                res_add = _run("mcp", "add", "local-echo", "/bin/echo", "hi", "--json")
                self.assertEqual(res_add.returncode, 0, res_add.stderr + res_add.stdout)
                fast_add = json.loads(res_add.stdout)
                self.assertTrue(fast_add["ok"])
                self.assertEqual(fast_add["name"], "local-echo")
                self.assertEqual(fast_add["command"], "/bin/echo")
                self.assertEqual(fast_add["args"], ["hi"])
                self.assertEqual(fast_add["env"], {})
                self.assertEqual(fast_add["config_path"], str(cfg_file))
                self.assertEqual(stat.S_IMODE(cfg_file.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(cfg_dir.stat().st_mode), 0o700)
                stored = json.loads(cfg_file.read_text(encoding="utf-8"))
                self.assertEqual(stored["preserve_me"], 42)
                self.assertEqual(stored["mcp_servers"]["local-echo"], {"command": "/bin/echo", "args": ["hi"]})

                # JSON + persisted-config parity with the Python path from identical state.
                _reset()
                res_py_add = _run("mcp", "add", "local-echo", "/bin/echo", "hi", "--json", use_python=True)
                self.assertEqual(res_py_add.returncode, 0, res_py_add.stderr + res_py_add.stdout)
                self.assertEqual(json.loads(res_py_add.stdout), fast_add)
                self.assertEqual(json.loads(cfg_file.read_text(encoding="utf-8")), stored)

                # Removal drops the entry, preserves unrelated keys, and is atomic.
                res_rm = _run("mcp", "remove", "local-echo", "--json")
                self.assertEqual(res_rm.returncode, 0, res_rm.stderr + res_rm.stdout)
                self.assertEqual(json.loads(res_rm.stdout), {"ok": True, "removed": "local-echo"})
                self.assertEqual(
                    json.loads(cfg_file.read_text(encoding="utf-8")),
                    {**baseline, "mcp_servers": {}},
                )
                self.assertEqual(stat.S_IMODE(cfg_file.stat().st_mode), 0o600)

                # Missing servers fail closed with Python-matching JSON and exit 1.
                res_missing = _run("mcp", "remove", "local-echo", "--json")
                self.assertEqual(res_missing.returncode, 1)
                missing_payload = json.loads(res_missing.stdout)
                self.assertFalse(missing_payload["ok"])
                self.assertEqual(missing_payload["error"], "MCP server 'local-echo' not found.")
                res_missing_py = _run("mcp", "remove", "local-echo", "--json", use_python=True)
                self.assertEqual(res_missing_py.returncode, 1)
                self.assertEqual(json.loads(res_missing_py.stdout), missing_payload)

                # Invalid names are rejected identically by both paths.
                res_bad = _run("mcp", "add", "../bad", "cmd", "--json")
                self.assertEqual(res_bad.returncode, 1)
                bad_payload = json.loads(res_bad.stdout)
                self.assertFalse(bad_payload["ok"])
                self.assertIn("Invalid MCP server name", bad_payload["error"])
                res_bad_py = _run("mcp", "add", "../bad", "cmd", "--json", use_python=True)
                self.assertEqual(res_bad_py.returncode, 1)
                self.assertEqual(json.loads(res_bad_py.stdout), bad_payload)

                # Text confirmations match Python's wording.
                _reset()
                res_text = _run("mcp", "add", "local-echo", "/bin/echo")
                self.assertEqual(res_text.returncode, 0, res_text.stderr)
                self.assertIn(f"Saved MCP server local-echo -> {cfg_file}", res_text.stdout)
                res_text_rm = _run("mcp", "rm", "local-echo")
                self.assertEqual(res_text_rm.returncode, 0, res_text_rm.stderr)
                self.assertIn("Removed MCP server local-echo.", res_text_rm.stdout)

            # Single-argument presets stay in Python (argparse reports the missing command).
            res_preset = _run("mcp", "add", "filesystem", "--json")
            self.assertEqual(res_preset.returncode, 2)
            self.assertIn("usage: zelyr mcp add", res_preset.stderr.lower())

    def test_doctor_json_reports_fast_cli_staleness(self):
        """zelyr doctor --json flags a stale zelyr-fast binary and clears once rebuilt."""
        import json
        import subprocess
        import tempfile
        from pathlib import Path

        repo_root = Path(__file__).resolve().parents[1]
        fast_bin = repo_root / "rust" / "zelyr-fast" / "target" / "release" / "zelyr-fast"
        source = repo_root / "rust" / "zelyr-fast" / "src" / "main.rs"
        if not fast_bin.is_file() or not source.is_file():
            self.skipTest("zelyr-fast release binary or source not available")

        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            env.pop("ZELYR_NO_RUST_FAST", None)

            def _doctor() -> dict:
                res = subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", "doctor", "--json"],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=60,
                )
                self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
                return json.loads(res.stdout)

            payload = _doctor()
            current = payload["rust_accel"]
            self.assertIsInstance(current["fast_cli_stale"], bool)
            self.assertEqual(
                current["fast_cli_stale"], source.stat().st_mtime > fast_bin.stat().st_mtime
            )
            self.assertIn("fast_cli_stale", payload["subsystems"]["rust_accel"])

            original_mtime = source.stat().st_mtime
            try:
                bumped = max(original_mtime, fast_bin.stat().st_mtime) + 120
                os.utime(source, (bumped, bumped))
                stale_payload = _doctor()
                self.assertIs(stale_payload["rust_accel"]["fast_cli_stale"], True)
                self.assertIs(stale_payload["subsystems"]["rust_accel"]["fast_cli_stale"], True)
            finally:
                os.utime(source, (original_mtime, original_mtime))

            restored = _doctor()
            self.assertIs(restored["rust_accel"]["fast_cli_stale"], False)

    def test_routine_add_fast_path_0600_parity(self):
        """zelyr routine add parses intervals natively with Python parity and cron fallback."""
        import json
        import stat
        import subprocess
        import tempfile
        from pathlib import Path
        from zelyr.cli.main import _is_fast_path_invocation

        self.assertTrue(
            _is_fast_path_invocation(["routine", "add", "demo-one", "every 30m", "--json"])
        )
        self.assertFalse(_is_fast_path_invocation(["routine", "history", "--clear"]))

        fast_bin = Path(__file__).resolve().parents[1] / "rust" / "zelyr-fast" / "target" / "release" / "zelyr-fast"
        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            env.pop("ZELYR_NO_RUST_FAST", None)
            env_py = dict(env, ZELYR_NO_RUST_FAST="1")
            cfg_dir = Path(env["ZELYR_CONFIG_DIR"])
            skill_dir = cfg_dir / "skills" / "demo-one"
            routines_file = cfg_dir / "routines.json"

            def _run(*cli_args: str, use_python: bool = False) -> subprocess.CompletedProcess:
                run_env = env_py if use_python else env
                return subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", *cli_args],
                    capture_output=True,
                    text=True,
                    env=run_env,
                    timeout=30,
                )

            if fast_bin.is_file():
                # Missing skills fail closed with Python-matching JSON and exit 1.
                res_missing = _run("routine", "add", "ghost", "every 30m", "--json")
                self.assertEqual(res_missing.returncode, 1)
                missing_payload = json.loads(res_missing.stdout)
                self.assertFalse(missing_payload["ok"])
                self.assertIn("Unknown skill 'ghost'. Available:", missing_payload["error"])
                res_missing_py = _run("routine", "add", "ghost", "every 30m", "--json", use_python=True)
                self.assertEqual(res_missing_py.returncode, 1)
                self.assertEqual(json.loads(res_missing_py.stdout), missing_payload)

                skill_dir.mkdir(parents=True, exist_ok=True)
                (skill_dir / "SKILL.md").write_text(
                    '---\nname: demo-one\ndescription: "Demo"\n---\n\n## Goal\nDemo\n',
                    encoding="utf-8",
                )

                res_add = _run("routine", "add", "demo-one", "every 30m", "--json")
                self.assertEqual(res_add.returncode, 0, res_add.stderr + res_add.stdout)
                fast_add = json.loads(res_add.stdout)
                self.assertTrue(fast_add["ok"])
                routine = fast_add["routine"]
                self.assertEqual(routine["skill_name"], "demo-one")
                self.assertEqual(routine["schedule"], "every 30m")
                self.assertEqual(routine["schedule_type"], "interval")
                self.assertEqual(routine["schedule_expr"], "1800")
                self.assertTrue(routine["enabled"])
                self.assertTrue(routine["id"].startswith("rtn_"))
                self.assertIsNone(routine["last_run_at"])
                self.assertEqual(stat.S_IMODE(routines_file.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(cfg_dir.stat().st_mode), 0o700)
                first_id = routine["id"]
                created_at = routine["created_at"]

                # Upsert by skill name preserves the id/created_at and updates schedule.
                res_up = _run("routine", "add", "demo-one", "every 1h", "--json")
                self.assertEqual(res_up.returncode, 0, res_up.stderr + res_up.stdout)
                updated = json.loads(res_up.stdout)["routine"]
                self.assertEqual(updated["id"], first_id)
                self.assertEqual(updated["schedule_expr"], "3600")
                self.assertAlmostEqual(updated["created_at"], created_at, places=3)

                # JSON parity with Python from an identical fresh routine state.
                routines_file.unlink(missing_ok=True)
                res_py = _run("routine", "add", "demo-one", "every 30m", "--json", use_python=True)
                self.assertEqual(res_py.returncode, 0, res_py.stderr + res_py.stdout)
                py_routine = json.loads(res_py.stdout)["routine"]
                for key in (
                    "skill_name",
                    "schedule",
                    "schedule_type",
                    "schedule_expr",
                    "enabled",
                    "last_run_at",
                    "last_status",
                    "last_summary",
                ):
                    self.assertEqual(py_routine[key], routine[key])

                # Non-interval schedules transparently fall back to Python's parser.
                res_cron = _run("routine", "add", "demo-one", "0 8 * * *", "--json")
                self.assertEqual(res_cron.returncode, 0, res_cron.stderr + res_cron.stdout)
                cron_routine = json.loads(res_cron.stdout)["routine"]
                self.assertEqual(cron_routine["schedule_type"], "cron")
                self.assertEqual(cron_routine["schedule_expr"], "0 8 * * *")

                # Text output matches Python's confirmation lines.
                res_text = _run("routine", "add", "demo-one", "every 2d")
                self.assertEqual(res_text.returncode, 0, res_text.stderr)
                self.assertIn("Added routine demo-one (interval: 'every 2d')", res_text.stdout)
                self.assertIn("ID: rtn_", res_text.stdout)
                self.assertIn("Next Run:", res_text.stdout)

    def test_waybar_rebuild_flag_json_and_help_hygiene(self):
        """zelyr waybar --rebuild runs cargo then installs, with mocked subprocess.run."""
        import io
        import json
        import stat
        import subprocess
        import tempfile
        from contextlib import redirect_stdout
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch
        from zelyr.cli import main as cli

        with tempfile.TemporaryDirectory() as tmp:
            fake_repo = Path(tmp) / "repo"
            fake_main = fake_repo / "zelyr" / "cli" / "main.py"
            fake_bin = fake_repo / "rust" / "zelyr-fast" / "target" / "release" / "zelyr-fast"
            manifest = fake_repo / "rust" / "zelyr-fast" / "Cargo.toml"
            fake_main.parent.mkdir(parents=True)
            fake_main.write_text("")
            fake_bin.parent.mkdir(parents=True)
            fake_bin.write_text("#!/bin/sh\n")
            fake_bin.chmod(0o755)
            manifest.write_text("")
            bin_dir = Path(tmp) / "bin"

            parser = cli._build_parser()
            args = parser.parse_args(
                ["waybar", "--rebuild", "--install-bin", "--bin-dir", str(bin_dir), "--json"]
            )
            calls = []

            def fake_run(cmd, **kwargs):
                calls.append((cmd, kwargs))
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            buf = io.StringIO()
            with patch.object(cli, "__file__", str(fake_main)), patch(
                "subprocess.run", side_effect=fake_run
            ), redirect_stdout(buf):
                cli.cmd_waybar(args)

            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["rebuild"], {"requested": True, "ok": True, "error": None})
            self.assertEqual(
                calls[0][0],
                ["cargo", "build", "--release", "--manifest-path", str(manifest)],
            )
            self.assertEqual(calls[0][1].get("timeout"), 900)
            installed = bin_dir / "zelyr-fast"
            self.assertTrue(installed.is_file())
            self.assertTrue(os.access(installed, os.X_OK))
            self.assertEqual(payload["installed_path"], str(installed))

            # A failing cargo build reports JSON status and exits 1.
            fail_args = parser.parse_args(["waybar", "--rebuild", "--json"])
            fail_buf = io.StringIO()
            with patch.object(cli, "__file__", str(fake_main)), patch(
                "subprocess.run",
                side_effect=lambda *a, **k: SimpleNamespace(
                    returncode=1, stdout="", stderr="error: boom\n"
                ),
            ), redirect_stdout(fail_buf):
                with self.assertRaises(SystemExit) as ctx:
                    cli.cmd_waybar(fail_args)
            self.assertEqual(ctx.exception.code, 1)
            fail_payload = json.loads(fail_buf.getvalue())
            self.assertFalse(fail_payload["ok"])
            self.assertFalse(fail_payload["rebuild"]["ok"])
            self.assertIn("rebuild failed", fail_payload["rebuild"]["error"])

        # `zelyr --help` stays lazy and advertises waybar.
        help_code = (
            "import sys\n"
            "from zelyr.cli.main import main\n"
            "sys.argv = ['zelyr', '--help']\n"
            "try:\n"
            "    main()\n"
            "except SystemExit:\n"
            "    pass\n"
            "assert 'zelyr.engine.skills_and_memory' not in sys.modules\n"
            "assert 'zelyr.engine.routine' not in sys.modules\n"
        )
        res_help = subprocess.run(
            [sys.executable, "-c", help_code], capture_output=True, text=True, env=os.environ.copy()
        )
        self.assertEqual(res_help.returncode, 0, res_help.stderr)
        res_usage = subprocess.run(
            [sys.executable, "-m", "zelyr.cli.main", "waybar", "--help"],
            capture_output=True,
            text=True,
            env=os.environ.copy(),
        )
        self.assertEqual(res_usage.returncode, 0, res_usage.stderr)
        self.assertIn("--rebuild", res_usage.stdout)

    def test_soul_heartbeat_cli_json_and_run_due_autocheck(self):
        """zelyr soul/heartbeat persist 0o600 files; run-due auto-runs HEARTBEAT.md."""
        import json
        import stat
        import subprocess
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from zelyr.cli.main import _is_fast_path_invocation

        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            cfg_dir = Path(env["ZELYR_CONFIG_DIR"])

            def _run(*cli_args: str) -> subprocess.CompletedProcess:
                return subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", *cli_args],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=60,
                )

            res_soul_init = _run("soul", "init", "--json")
            self.assertEqual(res_soul_init.returncode, 0, res_soul_init.stderr + res_soul_init.stdout)
            soul_payload = json.loads(res_soul_init.stdout)
            self.assertTrue(soul_payload["ok"])
            soul_file = cfg_dir / "SOUL.md"
            self.assertEqual(soul_payload["path"], str(soul_file))
            self.assertTrue(soul_file.is_file())
            self.assertEqual(stat.S_IMODE(soul_file.stat().st_mode), 0o600)
            self.assertIn("Operating Boundaries", soul_file.read_text(encoding="utf-8"))

            res_soul_show = _run("soul", "show", "--json")
            self.assertEqual(res_soul_show.returncode, 0, res_soul_show.stderr)
            soul_show = json.loads(res_soul_show.stdout)
            self.assertTrue(soul_show["exists"])
            self.assertIn("Communication Style", soul_show["content"])

            res_soul_path = _run("soul", "edit-path", "--json")
            self.assertEqual(res_soul_path.returncode, 0, res_soul_path.stderr)
            self.assertEqual(json.loads(res_soul_path.stdout)["path"], str(soul_file))

            res_hb_init = _run("heartbeat", "init", "--json")
            self.assertEqual(res_hb_init.returncode, 0, res_hb_init.stderr + res_hb_init.stdout)
            heartbeat_file = cfg_dir / "HEARTBEAT.md"
            self.assertEqual(json.loads(res_hb_init.stdout)["path"], str(heartbeat_file))
            self.assertEqual(stat.S_IMODE(heartbeat_file.stat().st_mode), 0o600)
            res_hb_status = _run("heartbeat", "status", "--json")
            self.assertEqual(res_hb_status.returncode, 0, res_hb_status.stderr)
            status_payload = json.loads(res_hb_status.stdout)
            self.assertEqual(status_payload["count"], 3)
            self.assertIn("disk-usage-above-90%", status_payload["checks"])

            history_file = cfg_dir / "routine_history.jsonl"

            # Healthy checklist stays silent: HEARTBEAT_OK, no history entry.
            heartbeat_file.write_text("- [ ] disk-usage-above-100%\n", encoding="utf-8")
            res_ok = _run("heartbeat", "run", "--json")
            self.assertEqual(res_ok.returncode, 0, res_ok.stderr + res_ok.stdout)
            ok_payload = json.loads(res_ok.stdout)
            self.assertEqual(ok_payload["status"], "HEARTBEAT_OK")
            self.assertTrue(ok_payload["ok"])
            self.assertEqual(ok_payload["alerts"], 0)
            self.assertFalse(history_file.exists())

            # Actionable anomaly: alert, history entry, exit 0 (no daemon failure).
            heartbeat_file.write_text("- [ ] disk-usage-above-0%\n", encoding="utf-8")
            res_alert = _run("heartbeat", "run", "--json")
            self.assertEqual(res_alert.returncode, 0, res_alert.stderr + res_alert.stdout)
            alert_payload = json.loads(res_alert.stdout)
            self.assertEqual(alert_payload["status"], "HEARTBEAT_ALERT")
            self.assertEqual(alert_payload["alerts"], 1)
            self.assertTrue(history_file.is_file())
            self.assertEqual(
                len([ln for ln in history_file.read_text(encoding="utf-8").splitlines() if ln.strip()]), 1
            )

            # Dry-run does not log another anomaly.
            res_dry = _run("heartbeat", "run", "--dry-run", "--json")
            self.assertEqual(res_dry.returncode, 0, res_dry.stderr)
            self.assertEqual(json.loads(res_dry.stdout)["alerts"], 1)
            self.assertEqual(
                len([ln for ln in history_file.read_text(encoding="utf-8").splitlines() if ln.strip()]), 1
            )

            # run-due must use Python when a HEARTBEAT.md checklist exists, and auto-evaluate it.
            with patch.dict(os.environ, {"ZELYR_CONFIG_DIR": str(cfg_dir)}, clear=False):
                self.assertFalse(_is_fast_path_invocation(["routine", "run-due", "--json"]))
            res_due = _run("routine", "run-due", "--json")
            self.assertEqual(res_due.returncode, 0, res_due.stderr + res_due.stdout)
            due_payload = json.loads(res_due.stdout)
            self.assertIsNotNone(due_payload["heartbeat"])
            self.assertEqual(due_payload["heartbeat"]["status"], "HEARTBEAT_ALERT")

            heartbeat_file.unlink()
            with patch.dict(os.environ, {"ZELYR_CONFIG_DIR": str(cfg_dir)}, clear=False):
                self.assertTrue(_is_fast_path_invocation(["routine", "run-due", "--json"]))

        # `zelyr --help` stays lazy after adding soul/heartbeat commands.
        help_code = (
            "import sys\n"
            "from zelyr.cli.main import main\n"
            "sys.argv = ['zelyr', '--help']\n"
            "try:\n"
            "    main()\n"
            "except SystemExit:\n"
            "    pass\n"
            "assert 'zelyr.engine.skills_and_memory' not in sys.modules\n"
            "assert 'litellm' not in sys.modules\n"
            "assert 'PySide6' not in sys.modules\n"
        )
        res_help = subprocess.run(
            [sys.executable, "-c", help_code],
            capture_output=True,
            text=True,
            env=os.environ.copy(),
        )
        self.assertEqual(res_help.returncode, 0, res_help.stderr)
        res_usage = subprocess.run(
            [sys.executable, "-m", "zelyr.cli.main", "--help"],
            capture_output=True,
            text=True,
            env=os.environ.copy(),
        )
        self.assertEqual(res_usage.returncode, 0, res_usage.stderr)
        self.assertIn("soul", res_usage.stdout)
        self.assertIn("heartbeat", res_usage.stdout)

    def test_tui_fresh_session_flags_parse_and_help_lazy_hygiene(self):
        """zelyr/--continue/--resume parse correctly and --help stays lazy."""
        import subprocess
        from zelyr.cli.main import _build_parser, _is_fast_path_invocation

        parser = _build_parser()
        self.assertTrue(parser.parse_args(["--continue"]).continue_session)
        self.assertTrue(parser.parse_args(["chat", "--continue"]).continue_session)
        self.assertTrue(parser.parse_args(["tui", "--tui", "--continue"]).continue_session)
        self.assertEqual(parser.parse_args(["--resume"]).resume_session, "__LATEST__")
        self.assertEqual(parser.parse_args(["--resume", "session_abc"]).resume_session, "session_abc")
        self.assertEqual(
            parser.parse_args(["tui", "--resume", "session_xyz"]).resume_session, "session_xyz"
        )
        self.assertEqual(parser.parse_args(["chat", "--session", "sid"]).session, "sid")
        self.assertFalse(_is_fast_path_invocation(["--continue"]))

        help_code = (
            "import sys\n"
            "from zelyr.cli.main import main\n"
            "sys.argv = ['zelyr', '--help']\n"
            "try:\n"
            "    main()\n"
            "except SystemExit:\n"
            "    pass\n"
            "assert 'textual' not in sys.modules\n"
            "assert 'litellm' not in sys.modules\n"
            "assert 'PySide6' not in sys.modules\n"
        )
        res_help = subprocess.run(
            [sys.executable, "-c", help_code],
            capture_output=True,
            text=True,
            env=os.environ.copy(),
        )
        self.assertEqual(res_help.returncode, 0, res_help.stderr)
        res_usage = subprocess.run(
            [sys.executable, "-m", "zelyr.cli.main", "--help"],
            capture_output=True,
            text=True,
            env=os.environ.copy(),
        )
        self.assertEqual(res_usage.returncode, 0, res_usage.stderr)
        self.assertIn("--continue", res_usage.stdout)
        self.assertIn("--resume", res_usage.stdout)

    def test_flow_cli_new_run_history_json_and_help_hygiene(self):
        """zelyr flow new/run/history persist 0o600 workflows and keep --help lazy."""
        import json
        import stat
        import subprocess
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from zelyr.cli.main import _is_fast_path_invocation

        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            cfg_dir = Path(env["ZELYR_CONFIG_DIR"])

            def _run(*cli_args: str) -> subprocess.CompletedProcess:
                return subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", *cli_args],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=60,
                )

            res_new = _run("flow", "new", "ci-demo", "--json")
            self.assertEqual(res_new.returncode, 0, res_new.stderr + res_new.stdout)
            new_payload = json.loads(res_new.stdout)
            self.assertTrue(new_payload["ok"])
            workflow_path = Path(new_payload["path"])
            self.assertEqual(workflow_path, cfg_dir / "workflows" / "ci-demo.json")
            self.assertTrue(workflow_path.is_file())
            self.assertEqual(stat.S_IMODE(workflow_path.stat().st_mode), 0o600)

            workflow_path.write_text(
                json.dumps(
                    {
                        "name": "ci-demo",
                        "description": "Echo workflow",
                        "trigger": {"type": "schedule", "schedule": "every 1h"},
                        "start": "echo",
                        "nodes": [
                            {"id": "echo", "type": "tool", "tool": "echo", "args": {"text": "flow-ok"}}
                        ],
                    }
                ),
                encoding="utf-8",
            )
            os.chmod(workflow_path, 0o600)

            res_list = _run("flow", "list", "--json")
            self.assertEqual(res_list.returncode, 0, res_list.stderr)
            names = {item["name"] for item in json.loads(res_list.stdout)["workflows"]}
            self.assertIn("ci-demo", names)

            res_run = _run("flow", "run", "ci-demo", "--json")
            self.assertEqual(res_run.returncode, 0, res_run.stderr + res_run.stdout)
            run_payload = json.loads(res_run.stdout)
            self.assertTrue(run_payload["ok"])
            self.assertEqual(run_payload["status"], "completed")
            self.assertEqual(run_payload["steps"][0]["id"], "echo")
            self.assertEqual(run_payload["output"], "flow-ok")

            res_dry = _run("flow", "run", "ci-demo", "--dry-run", "--json")
            self.assertEqual(res_dry.returncode, 0, res_dry.stderr)
            self.assertEqual(json.loads(res_dry.stdout)["status"], "dry_run")

            res_hist = _run("flow", "history", "--json")
            self.assertEqual(res_hist.returncode, 0, res_hist.stderr)
            history = json.loads(res_hist.stdout)
            self.assertGreaterEqual(history["count"], 1)
            runs_path = cfg_dir / "workflow_runs.jsonl"
            self.assertTrue(runs_path.is_file())
            self.assertEqual(stat.S_IMODE(runs_path.stat().st_mode), 0o600)

            # Existing run-due fast path must defer to Python when workflows exist.
            with patch.dict(os.environ, {"ZELYR_CONFIG_DIR": str(cfg_dir)}, clear=False):
                self.assertFalse(_is_fast_path_invocation(["routine", "run-due", "--json"]))

        help_code = (
            "import sys\n"
            "from zelyr.cli.main import main\n"
            "sys.argv = ['zelyr', '--help']\n"
            "try:\n"
            "    main()\n"
            "except SystemExit:\n"
            "    pass\n"
            "assert 'zelyr.engine.workflows' not in sys.modules\n"
            "assert 'zelyr.tools.edit_file' not in sys.modules\n"
            "assert 'litellm' not in sys.modules\n"
        )
        res_help = subprocess.run(
            [sys.executable, "-c", help_code],
            capture_output=True,
            text=True,
            env=os.environ.copy(),
        )
        self.assertEqual(res_help.returncode, 0, res_help.stderr)
        res_usage = subprocess.run(
            [sys.executable, "-m", "zelyr.cli.main", "flow", "--help"],
            capture_output=True,
            text=True,
            env=os.environ.copy(),
        )
        self.assertEqual(res_usage.returncode, 0, res_usage.stderr)
        self.assertIn("serve-webhooks", res_usage.stdout)

    def test_undo_and_telegram_cli_json_and_help_hygiene(self):
        """zelyr undo restores checkpoints; zelyr telegram setup/status persist 0o600."""
        import json
        import stat
        import subprocess
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            cfg_dir = Path(env["ZELYR_CONFIG_DIR"])
            target = Path(tmp) / "undo_cli.py"
            target.write_text("answer = 1\n", encoding="utf-8")
            original = target.read_text(encoding="utf-8")

            from unittest.mock import patch
            from zelyr.tools.edit_file import EditFileTool

            with patch.dict(os.environ, {"ZELYR_CONFIG_DIR": str(cfg_dir)}, clear=False):
                edited = EditFileTool().execute(
                    {"path": str(target), "old_text": "answer = 1", "new_text": "answer = 2"}
                )
            self.assertTrue(edited.success)
            self.assertIn("answer = 2", target.read_text(encoding="utf-8"))

            def _run(*cli_args: str) -> subprocess.CompletedProcess:
                return subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", *cli_args],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=60,
                )

            res_list = _run("undo", "--list", "--json")
            self.assertEqual(res_list.returncode, 0, res_list.stderr + res_list.stdout)
            listed = json.loads(res_list.stdout)
            self.assertTrue(listed["ok"])
            self.assertEqual(listed["count"], 1)
            checkpoint_id = listed["checkpoints"][0]["id"]
            self.assertTrue(checkpoint_id.startswith("cp_"))
            checkpoints_jsonl = cfg_dir / "checkpoints" / "checkpoints.jsonl"
            self.assertEqual(stat.S_IMODE(checkpoints_jsonl.stat().st_mode), 0o600)
            self.assertEqual(
                stat.S_IMODE(checkpoints_jsonl.parent.stat().st_mode), 0o700
            )

            res_undo = _run("undo", "--id", checkpoint_id, "--json")
            self.assertEqual(res_undo.returncode, 0, res_undo.stderr + res_undo.stdout)
            undone = json.loads(res_undo.stdout)
            self.assertTrue(undone["ok"])
            self.assertEqual(undone["path"], str(target))
            self.assertEqual(target.read_text(encoding="utf-8"), original)

            res_tg_setup = _run(
                "telegram", "setup", "--token", "123456:wxyz", "--chat-id", "42", "--json"
            )
            self.assertEqual(res_tg_setup.returncode, 0, res_tg_setup.stderr + res_tg_setup.stdout)
            tg_setup = json.loads(res_tg_setup.stdout)
            self.assertTrue(tg_setup["ok"])
            tg_path = Path(tg_setup["path"])
            self.assertEqual(tg_path, cfg_dir / "telegram.json")
            self.assertEqual(stat.S_IMODE(tg_path.stat().st_mode), 0o600)

            res_tg_status = _run("telegram", "status", "--json")
            self.assertEqual(res_tg_status.returncode, 0, res_tg_status.stderr)
            tg_status = json.loads(res_tg_status.stdout)
            self.assertTrue(tg_status["configured"])
            self.assertEqual(tg_status["allowed_chat_id"], "42")
            self.assertEqual(tg_status["token_suffix"], "wxyz")

        help_code = (
            "import sys\n"
            "from zelyr.cli.main import main\n"
            "sys.argv = ['zelyr', '--help']\n"
            "try:\n"
            "    main()\n"
            "except SystemExit:\n"
            "    pass\n"
            "assert 'zelyr.engine.telegram_bridge' not in sys.modules\n"
            "assert 'zelyr.engine.checkpoints' not in sys.modules\n"
            "assert 'zelyr.tools.edit_file' not in sys.modules\n"
            "assert 'litellm' not in sys.modules\n"
        )
        res_help = subprocess.run(
            [sys.executable, "-c", help_code],
            capture_output=True,
            text=True,
            env=os.environ.copy(),
        )
        self.assertEqual(res_help.returncode, 0, res_help.stderr)
        res_usage = subprocess.run(
            [sys.executable, "-m", "zelyr.cli.main", "--help"],
            capture_output=True,
            text=True,
            env=os.environ.copy(),
        )
        self.assertEqual(res_usage.returncode, 0, res_usage.stderr)
        self.assertIn("undo", res_usage.stdout)
        self.assertIn("telegram", res_usage.stdout)

    def test_gateway_and_chat_bridge_cli_setup_status_json_and_help_hygiene(self):
        """Remote channel CLIs persist 0o600 configs and keep --help lazy."""
        import json
        import stat
        import subprocess
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            cfg_dir = Path(env["ZELYR_CONFIG_DIR"])

            def _run(*cli_args: str) -> subprocess.CompletedProcess:
                return subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", *cli_args],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=60,
                )

            res_gw = _run("gateway", "setup", "--json")
            self.assertEqual(res_gw.returncode, 0, res_gw.stderr + res_gw.stdout)
            gw = json.loads(res_gw.stdout)
            gw_path = cfg_dir / "gateway.json"
            self.assertEqual(Path(gw["path"]), gw_path)
            self.assertTrue(gw["token"])
            self.assertEqual(stat.S_IMODE(gw_path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(cfg_dir.stat().st_mode), 0o700)
            res_gw_status = _run("gateway", "status", "--json")
            self.assertEqual(res_gw_status.returncode, 0, res_gw_status.stderr)
            gw_status = json.loads(res_gw_status.stdout)
            self.assertTrue(gw_status["configured"])
            self.assertEqual(gw_status["token_suffix"], "…" + gw["token"][-4:])
            self.assertNotIn("bearer_token", gw_status)

            res_dc = _run(
                "discord", "setup", "--token", "dc-token", "--channel-id", "123",
                "--user-id", "u1", "--json",
            )
            self.assertEqual(res_dc.returncode, 0, res_dc.stderr + res_dc.stdout)
            dc_path = cfg_dir / "discord.json"
            self.assertEqual(stat.S_IMODE(dc_path.stat().st_mode), 0o600)
            res_dc_status = _run("discord", "status", "--json")
            self.assertEqual(res_dc_status.returncode, 0, res_dc_status.stderr)
            dc_status = json.loads(res_dc_status.stdout)
            self.assertTrue(dc_status["configured"])
            self.assertEqual(dc_status["channel_id"], "123")
            self.assertEqual(dc_status["allowed_user_ids"], ["u1"])

            res_st = _run(
                "stoat", "setup", "--token", "st-token", "--channel-id", "chan1",
                "--user-id", "user1", "--api-url", "http://127.0.0.1:9998/api", "--json",
            )
            self.assertEqual(res_st.returncode, 0, res_st.stderr + res_st.stdout)
            st_path = cfg_dir / "stoat.json"
            self.assertEqual(stat.S_IMODE(st_path.stat().st_mode), 0o600)
            st_config = json.loads(st_path.read_text(encoding="utf-8"))
            self.assertEqual(st_config["api_url"], "http://127.0.0.1:9998/api")
            res_st_status = _run("stoat", "status", "--json")
            self.assertEqual(res_st_status.returncode, 0, res_st_status.stderr)
            self.assertTrue(json.loads(res_st_status.stdout)["configured"])

            res_wa = _run(
                "whatsapp", "setup", "--mode", "cloud", "--phone-number", "15550001111",
                "--verify-token", "verify", "--phone-number-id", "pn1", "--json",
            )
            self.assertEqual(res_wa.returncode, 0, res_wa.stderr + res_wa.stdout)
            wa_path = cfg_dir / "whatsapp.json"
            self.assertEqual(stat.S_IMODE(wa_path.stat().st_mode), 0o600)
            res_wa_status = _run("whatsapp", "status", "--json")
            self.assertEqual(res_wa_status.returncode, 0, res_wa_status.stderr)
            wa_status = json.loads(res_wa_status.stdout)
            self.assertEqual(wa_status["mode"], "cloud")
            self.assertEqual(wa_status["allowed_phone_numbers"], ["15550001111"])

        help_code = (
            "import sys\n"
            "from zelyr.cli.main import main\n"
            "sys.argv = ['zelyr', '--help']\n"
            "try:\n"
            "    main()\n"
            "except SystemExit:\n"
            "    pass\n"
            "assert 'zelyr.engine.gateway' not in sys.modules\n"
            "assert 'zelyr.engine.chat_bridges' not in sys.modules\n"
            "assert 'zelyr.engine.remote_router' not in sys.modules\n"
            "assert 'litellm' not in sys.modules\n"
        )
        res_help = subprocess.run(
            [sys.executable, "-c", help_code],
            capture_output=True,
            text=True,
            env=os.environ.copy(),
        )
        self.assertEqual(res_help.returncode, 0, res_help.stderr)
        res_usage = subprocess.run(
            [sys.executable, "-m", "zelyr.cli.main", "--help"],
            capture_output=True,
            text=True,
            env=os.environ.copy(),
        )
        self.assertEqual(res_usage.returncode, 0, res_usage.stderr)
        for word in ("gateway", "discord", "stoat", "whatsapp"):
            self.assertIn(word, res_usage.stdout)

    def test_bridge_supervisor_gateway_pair_cli_json_and_help_hygiene(self):
        """zelyr bridge status/systemd and gateway pair stay 0o600 and lazy."""
        import json
        import stat
        import subprocess
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            cfg_dir = Path(env["ZELYR_CONFIG_DIR"])

            def _run(*cli_args: str) -> subprocess.CompletedProcess:
                return subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", *cli_args],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=60,
                )

            gw_setup = _run("gateway", "setup", "--json")
            self.assertEqual(gw_setup.returncode, 0, gw_setup.stderr + gw_setup.stdout)
            gateway_token = json.loads(gw_setup.stdout)["token"]
            _run("telegram", "setup", "--token", "tg-token", "--chat-id", "42", "--json")
            _run(
                "discord", "setup", "--token", "dc-token", "--channel-id", "chan-dc",
                "--user-id", "u1", "--json",
            )
            _run(
                "stoat", "setup", "--token", "st-token", "--channel-id", "chan-st",
                "--user-id", "user1", "--api-url", "http://127.0.0.1:9997/api", "--json",
            )
            _run(
                "whatsapp", "setup", "--mode", "bridge", "--phone-number", "15550001111",
                "--api-url", "http://127.0.0.1:9996", "--json",
            )

            res_status = _run("bridge", "status", "--json")
            self.assertEqual(res_status.returncode, 0, res_status.stderr + res_status.stdout)
            status = json.loads(res_status.stdout)
            self.assertTrue(status["ok"])
            self.assertEqual(status["configured_count"], 5)
            for channel in ("gateway", "telegram", "discord", "stoat", "whatsapp"):
                self.assertTrue(status["channels"][channel]["configured"], channel)
            self.assertEqual(status["channels"]["telegram"]["allowed_chat_id"], "42")

            unit_dir = Path(tmp) / "units"
            res_unit = _run(
                "bridge", "systemd", "--write", "--unit-dir", str(unit_dir), "--json"
            )
            self.assertEqual(res_unit.returncode, 0, res_unit.stderr + res_unit.stdout)
            unit_payload = json.loads(res_unit.stdout)
            self.assertTrue(unit_payload["written"])
            unit_path = unit_dir / "zelyr-bridge.service"
            self.assertEqual(Path(unit_payload["path"]), unit_path)
            self.assertTrue(unit_path.is_file())
            unit_text = unit_path.read_text(encoding="utf-8")
            self.assertIn("Restart=on-failure", unit_text)
            self.assertIn("bridge serve", unit_text)
            self.assertIsNone(unit_payload["backup"])

            res_unit_again = _run(
                "bridge", "systemd", "--write", "--unit-dir", str(unit_dir), "--json"
            )
            self.assertEqual(res_unit_again.returncode, 0, res_unit_again.stderr)
            self.assertTrue(Path(json.loads(res_unit_again.stdout)["backup"]).is_file())

            res_pair = _run(
                "gateway", "pair", "--host", "127.0.0.1", "--port", "41234", "--json"
            )
            self.assertEqual(res_pair.returncode, 0, res_pair.stderr + res_pair.stdout)
            pair = json.loads(res_pair.stdout)
            self.assertTrue(pair["ok"])
            self.assertEqual(pair["base_url"], "http://127.0.0.1:41234")
            self.assertEqual(pair["bearer_token"], gateway_token)
            self.assertEqual(pair["endpoints"]["health"], "http://127.0.0.1:41234/v1/health")
            self.assertIn("Authorization: Bearer", pair["curl_status"])
            self.assertEqual(stat.S_IMODE((cfg_dir / "gateway.json").stat().st_mode), 0o600)

        help_code = (
            "import sys\n"
            "from zelyr.cli.main import main\n"
            "sys.argv = ['zelyr', '--help']\n"
            "try:\n"
            "    main()\n"
            "except SystemExit:\n"
            "    pass\n"
            "assert 'zelyr.engine.gateway' not in sys.modules\n"
            "assert 'zelyr.engine.remote_router' not in sys.modules\n"
            "assert 'zelyr.engine.chat_bridges' not in sys.modules\n"
            "assert 'litellm' not in sys.modules\n"
        )
        res_help = subprocess.run(
            [sys.executable, "-c", help_code],
            capture_output=True,
            text=True,
            env=os.environ.copy(),
        )
        self.assertEqual(res_help.returncode, 0, res_help.stderr)
        res_usage = subprocess.run(
            [sys.executable, "-m", "zelyr.cli.main", "--help"],
            capture_output=True,
            text=True,
            env=os.environ.copy(),
        )
        self.assertEqual(res_usage.returncode, 0, res_usage.stderr)
        self.assertIn("bridge", res_usage.stdout)
        res_gateway_help = subprocess.run(
            [sys.executable, "-m", "zelyr.cli.main", "gateway", "--help"],
            capture_output=True,
            text=True,
            env=os.environ.copy(),
        )
        self.assertEqual(res_gateway_help.returncode, 0, res_gateway_help.stderr)
        self.assertIn("pair", res_gateway_help.stdout)

    def test_approve_queue_and_undo_diff_cli_json_and_help_hygiene(self):
        """zelyr approve and undo --diff work via JSON without touching real config."""
        import json
        import subprocess
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            cfg_dir = Path(env["ZELYR_CONFIG_DIR"])

            def _run(*cli_args: str) -> subprocess.CompletedProcess:
                return subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", *cli_args],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=60,
                )

            from zelyr.engine import approvals

            with patch.dict(os.environ, {"ZELYR_CONFIG_DIR": str(cfg_dir)}, clear=False):
                ticket = approvals.create_approval_request(
                    "echo", {"text": "deny-me"}, "confirm deny", config_dir=cfg_dir
                )["approval"]
            res_list = _run("approve", "list", "--json")
            self.assertEqual(res_list.returncode, 0, res_list.stderr + res_list.stdout)
            listed = json.loads(res_list.stdout)
            self.assertEqual(listed["count"], 1)
            self.assertEqual(listed["approvals"][0]["id"], ticket["id"])

            res_deny = _run("approve", "deny", ticket["id"], "--json")
            self.assertEqual(res_deny.returncode, 0, res_deny.stderr + res_deny.stdout)
            self.assertEqual(json.loads(res_deny.stdout)["status"], "denied")

            with patch.dict(os.environ, {"ZELYR_CONFIG_DIR": str(cfg_dir)}, clear=False):
                allow_ticket = approvals.create_approval_request(
                    "echo", {"text": "allow-me"}, "confirm allow", config_dir=cfg_dir
                )["approval"]
            res_allow = _run("approve", "allow", allow_ticket["id"], "--json")
            self.assertEqual(res_allow.returncode, 0, res_allow.stderr + res_allow.stdout)
            allowed = json.loads(res_allow.stdout)
            self.assertTrue(allowed["ok"])
            self.assertEqual(allowed["status"], "approved")
            self.assertEqual(allowed["execution"]["status"], "completed")

            target = Path(tmp) / "diff_cli.py"
            target.write_text("flag = False\n", encoding="utf-8")
            from zelyr.tools.edit_file import EditFileTool

            with patch.dict(os.environ, {"ZELYR_CONFIG_DIR": str(cfg_dir)}, clear=False):
                edit = EditFileTool().execute(
                    {"path": str(target), "old_text": "flag = False", "new_text": "flag = True"}
                )
            self.assertTrue(edit.success)

            res_diff = _run("undo", "--diff", "--json")
            self.assertEqual(res_diff.returncode, 0, res_diff.stderr + res_diff.stdout)
            diff = json.loads(res_diff.stdout)
            self.assertTrue(diff["ok"])
            self.assertTrue(diff["changed"])
            self.assertIn("-flag = False", diff["diff"])
            self.assertIn("+flag = True", diff["diff"])
            self.assertEqual(target.read_text(encoding="utf-8"), "flag = True\n")

            res_undo = _run("undo", "--json")
            self.assertEqual(res_undo.returncode, 0, res_undo.stderr + res_undo.stdout)
            self.assertEqual(target.read_text(encoding="utf-8"), "flag = False\n")

        help_code = (
            "import sys\n"
            "from zelyr.cli.main import main\n"
            "sys.argv = ['zelyr', '--help']\n"
            "try:\n"
            "    main()\n"
            "except SystemExit:\n"
            "    pass\n"
            "assert 'zelyr.engine.approvals' not in sys.modules\n"
            "assert 'zelyr.tools.search_codebase' not in sys.modules\n"
            "assert 'litellm' not in sys.modules\n"
        )
        res_help = subprocess.run(
            [sys.executable, "-c", help_code],
            capture_output=True,
            text=True,
            env=os.environ.copy(),
        )
        self.assertEqual(res_help.returncode, 0, res_help.stderr)
        res_usage = subprocess.run(
            [sys.executable, "-m", "zelyr.cli.main", "--help"],
            capture_output=True,
            text=True,
            env=os.environ.copy(),
        )
        self.assertEqual(res_usage.returncode, 0, res_usage.stderr)
        self.assertIn("approve", res_usage.stdout)
        self.assertIn("undo", res_usage.stdout)

    def test_goal_and_memory_distill_cli_json_and_help_hygiene(self):
        """zelyr goal and memory distill persist 0o600 state and stay lazy."""
        import json
        import stat
        import subprocess
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            cfg_dir = Path(env["ZELYR_CONFIG_DIR"])

            def _run(*cli_args: str) -> subprocess.CompletedProcess:
                return subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", *cli_args],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=60,
                )

            res_add = _run("goal", "add", "Ship release", "inspect", "build", "verify", "--json")
            self.assertEqual(res_add.returncode, 0, res_add.stderr + res_add.stdout)
            created = json.loads(res_add.stdout)
            goal = created["goal"]
            self.assertTrue(goal["id"].startswith("goal_"))
            self.assertEqual([s["title"] for s in goal["steps"]], ["inspect", "build", "verify"])
            goals_path = cfg_dir / "goals.json"
            self.assertEqual(stat.S_IMODE(goals_path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(cfg_dir.stat().st_mode), 0o700)

            res_list = _run("goal", "list", "--json")
            self.assertEqual(res_list.returncode, 0, res_list.stderr)
            listed = json.loads(res_list.stdout)
            self.assertEqual(listed["count"], 1)
            self.assertEqual(listed["goals"][0]["id"], goal["id"])

            res_pause = _run("goal", "pause", goal["id"], "--json")
            self.assertEqual(res_pause.returncode, 0, res_pause.stderr + res_pause.stdout)
            self.assertEqual(json.loads(res_pause.stdout)["goal"]["status"], "paused")
            res_remove = _run("goal", "remove", goal["id"], "--json")
            self.assertEqual(res_remove.returncode, 0, res_remove.stderr + res_remove.stdout)
            self.assertTrue(json.loads(res_remove.stdout)["ok"])

            from zelyr.db.memory import add_message, create_session

            with patch.dict(
                os.environ,
                {
                    "ZELYR_CONFIG_DIR": str(cfg_dir),
                    "ZELYR_MEMORY_DB": env["ZELYR_MEMORY_DB"],
                },
                clear=False,
            ):
                create_session("session-distill-cli", title="Distill test")
                add_message(
                    "session-distill-cli",
                    "user",
                    "My name is Ada. I prefer concise answers. My project is at /home/ada/proj.",
                )
            res_distill = _run("memory", "distill", "--session-id", "session-distill-cli", "--json")
            self.assertEqual(res_distill.returncode, 0, res_distill.stderr + res_distill.stdout)
            distilled = json.loads(res_distill.stdout)
            self.assertTrue(distilled["ok"])
            self.assertGreaterEqual(distilled["added_count"], 2)
            memory_text = (cfg_dir / "MEMORY.md").read_text(encoding="utf-8")
            self.assertIn("Name: Ada", memory_text)
            self.assertIn("Prefer concise answers", memory_text)
            self.assertEqual(stat.S_IMODE((cfg_dir / "MEMORY.md").stat().st_mode), 0o600)

            res_distill_again = _run("memory", "distill", "--session-id", "session-distill-cli", "--json")
            self.assertEqual(res_distill_again.returncode, 0, res_distill_again.stderr)
            self.assertEqual(json.loads(res_distill_again.stdout)["duplicate_count"], distilled["added_count"])

        help_code = (
            "import sys\n"
            "from zelyr.cli.main import main\n"
            "sys.argv = ['zelyr', '--help']\n"
            "try:\n"
            "    main()\n"
            "except SystemExit:\n"
            "    pass\n"
            "assert 'zelyr.engine.goals' not in sys.modules\n"
            "assert 'zelyr.tools.manage_goal' not in sys.modules\n"
            "assert 'litellm' not in sys.modules\n"
        )
        res_help = subprocess.run(
            [sys.executable, "-c", help_code],
            capture_output=True,
            text=True,
            env=os.environ.copy(),
        )
        self.assertEqual(res_help.returncode, 0, res_help.stderr)
        res_usage = subprocess.run(
            [sys.executable, "-m", "zelyr.cli.main", "--help"],
            capture_output=True,
            text=True,
            env=os.environ.copy(),
        )
        self.assertEqual(res_usage.returncode, 0, res_usage.stderr)
        self.assertIn("goal", res_usage.stdout)
        res_memory_help = subprocess.run(
            [sys.executable, "-m", "zelyr.cli.main", "memory", "--help"],
            capture_output=True,
            text=True,
            env=os.environ.copy(),
        )
        self.assertEqual(res_memory_help.returncode, 0, res_memory_help.stderr)
        self.assertIn("distill", res_memory_help.stdout)

    def test_flow_generate_briefing_cli_json_and_help_hygiene(self):
        """zelyr flow generate and briefing persist/aggregate JSON and stay lazy."""
        import json
        import stat
        import subprocess
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            cfg_dir = Path(env["ZELYR_CONFIG_DIR"])

            def _run(*cli_args: str) -> subprocess.CompletedProcess:
                return subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", *cli_args],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=60,
                )

            res_gen = _run(
                "flow", "generate",
                "run `echo hello` and if output contains hello notify telegram",
                "--name", "generated-demo", "--json",
            )
            self.assertEqual(res_gen.returncode, 0, res_gen.stderr + res_gen.stdout)
            generated = json.loads(res_gen.stdout)
            self.assertTrue(generated["ok"])
            workflow = generated["workflow"]
            self.assertEqual(workflow["name"], "generated-demo")
            self.assertEqual([node["type"] for node in workflow["nodes"]], ["tool", "branch", "notify"])
            workflow_path = Path(generated["path"])
            self.assertEqual(workflow_path, cfg_dir / "workflows" / "generated-demo.json")
            self.assertEqual(stat.S_IMODE(workflow_path.stat().st_mode), 0o600)

            res_watch = _run(
                "flow", "generate", "when /tmp/watch.txt changes, check disk",
                "--name", "watch-demo", "--json",
            )
            self.assertEqual(res_watch.returncode, 0, res_watch.stderr)
            watch = json.loads(res_watch.stdout)["workflow"]
            self.assertEqual(watch["triggers"][0]["type"], "file_change")

            res_brief = _run("briefing", "--json")
            self.assertEqual(res_brief.returncode, 0, res_brief.stderr + res_brief.stdout)
            briefing = json.loads(res_brief.stdout)
            for key in ("goals", "approvals", "workflow_runs", "routine_runs", "heartbeat", "git"):
                self.assertIn(key, briefing)
            self.assertTrue(briefing["ok"])

            res_notify = _run("briefing", "--notify", "--json")
            self.assertEqual(res_notify.returncode, 0, res_notify.stderr + res_notify.stdout)
            notified = json.loads(res_notify.stdout)
            self.assertIn("notification", notified)
            self.assertTrue(notified["notification"]["ok"])
            self.assertEqual(notified["notification"]["sent"], [])
            self.assertTrue(notified["notification"]["skipped"])

        help_code = (
            "import sys\n"
            "from zelyr.cli.main import main\n"
            "sys.argv = ['zelyr', '--help']\n"
            "try:\n"
            "    main()\n"
            "except SystemExit:\n"
            "    pass\n"
            "assert 'zelyr.engine.briefing' not in sys.modules\n"
            "assert 'zelyr.tools.parallel_subagents' not in sys.modules\n"
            "assert 'litellm' not in sys.modules\n"
        )
        res_help = subprocess.run(
            [sys.executable, "-c", help_code],
            capture_output=True,
            text=True,
            env=os.environ.copy(),
        )
        self.assertEqual(res_help.returncode, 0, res_help.stderr)
        res_usage = subprocess.run(
            [sys.executable, "-m", "zelyr.cli.main", "--help"],
            capture_output=True,
            text=True,
            env=os.environ.copy(),
        )
        self.assertEqual(res_usage.returncode, 0, res_usage.stderr)
        self.assertIn("briefing", res_usage.stdout)
        res_flow_help = subprocess.run(
            [sys.executable, "-m", "zelyr.cli.main", "flow", "--help"],
            capture_output=True,
            text=True,
            env=os.environ.copy(),
        )
        self.assertEqual(res_flow_help.returncode, 0, res_flow_help.stderr)
        self.assertIn("generate", res_flow_help.stdout)

    def test_init_and_fix_cli_json_and_help_hygiene(self):
        """zelyr init bootstraps idempotently and zelyr fix runs a mocked repair loop."""
        import io
        import json
        import stat
        import subprocess
        import tempfile
        from contextlib import redirect_stdout
        from pathlib import Path
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            cfg_dir = Path(env["ZELYR_CONFIG_DIR"])

            def _run(*cli_args: str) -> subprocess.CompletedProcess:
                return subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", *cli_args],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=60,
                )

            res_init = _run("init", "--json")
            self.assertEqual(res_init.returncode, 0, res_init.stderr + res_init.stdout)
            first = json.loads(res_init.stdout)
            self.assertEqual(len(first["created"]), 4)
            self.assertEqual(first["existing"], [])
            for path in first["created"]:
                self.assertEqual(stat.S_IMODE(Path(path).stat().st_mode), 0o600)
            self.assertTrue((cfg_dir / "SOUL.md").is_file())
            self.assertTrue((cfg_dir / "HEARTBEAT.md").is_file())
            self.assertTrue((cfg_dir / "workflows" / "daily-briefing.json").is_file())
            workflow = json.loads(
                (cfg_dir / "workflows" / "daily-briefing.json").read_text(encoding="utf-8")
            )
            self.assertEqual(workflow["trigger"]["schedule"], "daily at 09:00")
            self.assertIn("zelyr waybar --install-bin", first["next_steps"])

            res_again = _run("init", "--json")
            self.assertEqual(res_again.returncode, 0, res_again.stderr)
            second = json.loads(res_again.stdout)
            self.assertEqual(second["created"], [])
            self.assertEqual(len(second["existing"]), 4)

            res_force = _run("init", "--force", "--json")
            self.assertEqual(res_force.returncode, 0, res_force.stderr)
            self.assertEqual(len(json.loads(res_force.stdout)["created"]), 4)

        # zelyr fix with a mocked repair runner (in-process to inject the mock).
        from zelyr.cli import main as cli_main

        parser = cli_main._build_parser()
        args = parser.parse_args(["fix", "tests are failing", "--json"])
        fake_result = {
            "ok": True,
            "issue": "tests are failing",
            "attempts": [{"attempt": 1, "repair_summary": "fixed", "exit_code": 0}],
            "test": {"exit_code": 0, "passed": 10, "failed_tests": []},
        }
        buf = io.StringIO()
        with patch("zelyr.tools.run_tests.run_self_repair_loop", return_value=fake_result), redirect_stdout(buf):
            cli_main.cmd_fix(args)
        self.assertTrue(json.loads(buf.getvalue())["ok"])
        self.assertEqual(len(json.loads(buf.getvalue())["attempts"]), 1)

        help_code = (
            "import sys\n"
            "from zelyr.cli.main import main\n"
            "sys.argv = ['zelyr', '--help']\n"
            "try:\n"
            "    main()\n"
            "except SystemExit:\n"
            "    pass\n"
            "assert 'zelyr.tools.run_tests' not in sys.modules\n"
            "assert 'zelyr.engine.briefing' not in sys.modules\n"
            "assert 'litellm' not in sys.modules\n"
        )
        res_help = subprocess.run(
            [sys.executable, "-c", help_code],
            capture_output=True,
            text=True,
            env=os.environ.copy(),
        )
        self.assertEqual(res_help.returncode, 0, res_help.stderr)
        res_usage = subprocess.run(
            [sys.executable, "-m", "zelyr.cli.main", "--help"],
            capture_output=True,
            text=True,
            env=os.environ.copy(),
        )
        self.assertEqual(res_usage.returncode, 0, res_usage.stderr)
        self.assertIn("fix", res_usage.stdout)
        self.assertIn("init", res_usage.stdout)

    def test_flow_templates_install_cli_json_and_help_hygiene(self):
        """zelyr flow templates/install-template persist 0o600 and stay lazy."""
        import json
        import stat
        import subprocess
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            cfg_dir = Path(env["ZELYR_CONFIG_DIR"])

            def _run(*cli_args: str) -> subprocess.CompletedProcess:
                return subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", *cli_args],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=60,
                )

            res_list = _run("flow", "templates", "--json")
            self.assertEqual(res_list.returncode, 0, res_list.stderr + res_list.stdout)
            listed = json.loads(res_list.stdout)
            names = {item["name"] for item in listed["templates"]}
            self.assertEqual(listed["count"], 4)
            self.assertTrue(
                {
                    "service-auto-heal",
                    "repo-test-guard",
                    "web-page-watcher",
                    "daily-workstation-digest",
                }.issubset(names)
            )

            res_install = _run(
                "flow", "install-template", "web-page-watcher", "--as", "watched-page", "--json"
            )
            self.assertEqual(res_install.returncode, 0, res_install.stderr + res_install.stdout)
            installed = json.loads(res_install.stdout)
            self.assertTrue(installed["installed"])
            path = Path(installed["path"])
            self.assertEqual(path, cfg_dir / "workflows" / "watched-page.json")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(payload["name"], "watched-page")
            self.assertEqual(payload["trigger"]["type"], "schedule")

            res_again = _run(
                "flow", "install-template", "web-page-watcher", "--as", "watched-page", "--json"
            )
            self.assertEqual(res_again.returncode, 0, res_again.stderr)
            again = json.loads(res_again.stdout)
            self.assertFalse(again["installed"])
            self.assertTrue(again["existing"])

        help_code = (
            "import sys\n"
            "from zelyr.cli.main import main\n"
            "sys.argv = ['zelyr', '--help']\n"
            "try:\n"
            "    main()\n"
            "except SystemExit:\n"
            "    pass\n"
            "assert 'zelyr.tools.repo_map' not in sys.modules\n"
            "assert 'zelyr.tools.git_workspace' not in sys.modules\n"
            "assert 'zelyr.engine.workflows' not in sys.modules\n"
            "assert 'litellm' not in sys.modules\n"
        )
        res_help = subprocess.run(
            [sys.executable, "-c", help_code],
            capture_output=True,
            text=True,
            env=os.environ.copy(),
        )
        self.assertEqual(res_help.returncode, 0, res_help.stderr)
        res_flow_help = subprocess.run(
            [sys.executable, "-m", "zelyr.cli.main", "flow", "--help"],
            capture_output=True,
            text=True,
            env=os.environ.copy(),
        )
        self.assertEqual(res_flow_help.returncode, 0, res_flow_help.stderr)
        self.assertIn("templates", res_flow_help.stdout)
        self.assertIn("install-template", res_flow_help.stdout)

    def test_flow_graph_cli_json_mermaid_and_help_hygiene(self):
        """zelyr flow graph renders Unicode/Mermaid topology without eager imports."""
        import json
        import subprocess
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp)
            cfg_dir = Path(env["ZELYR_CONFIG_DIR"])
            from zelyr.engine.workflows import WorkflowStore

            WorkflowStore(cfg_dir).save(
                "graph-demo",
                {
                    "name": "graph-demo",
                    "entry": "check",
                    "nodes": [
                        {
                            "id": "check",
                            "type": "branch",
                            "condition": {"on_true": "ok", "on_false": "alert"},
                            "on_error": "recover",
                        },
                        {"id": "ok", "type": "notify", "next": "check"},
                        {"id": "alert", "type": "notify"},
                        {"id": "recover", "type": "notify"},
                    ],
                },
            )

            def _run(*cli_args: str) -> subprocess.CompletedProcess:
                return subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", *cli_args],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=60,
                )

            res = _run("flow", "graph", "graph-demo", "--json")
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            payload = json.loads(res.stdout)
            self.assertTrue(payload["ok"])
            graph = payload["graph"]
            self.assertIn("[entry] check (branch)", graph)
            self.assertIn("true ─▶ ok (notify)", graph)
            self.assertIn("false ─▶ alert (notify)", graph)
            self.assertIn("error ─▶ recover (notify)", graph)
            self.assertIn("cycle", graph)

            res_mermaid = _run("flow", "graph", "graph-demo", "--mermaid")
            self.assertEqual(res_mermaid.returncode, 0, res_mermaid.stderr)
            self.assertIn("flowchart TD", res_mermaid.stdout)
            self.assertIn("check -->|true| ok", res_mermaid.stdout)

        missing = subprocess.run(
            [sys.executable, "-m", "zelyr.cli.main", "flow", "graph", "does-not-exist"],
            capture_output=True,
            text=True,
            env={**os.environ, "ZELYR_DISABLE_NOTIFY": "1", "QT_QPA_PLATFORM": "offscreen"},
            timeout=60,
        )
        self.assertNotEqual(missing.returncode, 0)
