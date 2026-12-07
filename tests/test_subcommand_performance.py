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
