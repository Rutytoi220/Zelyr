"""Test suite for 32K Ollama context window expansion and tier-aware tool schema pruning."""

import asyncio
import json
import unittest
from unittest.mock import patch, MagicMock

import httpx

from zelyr.agents.native_orchestrator import NativeOrchestrator
from zelyr.core.plugins import get_tool_schemas, filter_tool_schemas_by_tier, load_plugins


class TestContextBudgetFix(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        load_plugins()
        self.orchestrator = NativeOrchestrator(max_context_tokens=8192)
        self.all_schemas = get_tool_schemas(0)

    def test_max_context_tokens_explicit_override(self):
        """NativeOrchestrator should preserve an explicit 8192 override."""
        self.assertEqual(self.orchestrator.max_context_tokens, 8192)

    def test_tier1_tool_filtering(self):
        """Tier 1 queries should only include core tools and Tier 1 OS/desktop tools."""
        query = "Send a desktop notification saying task completed"
        tier = self.orchestrator.route_tier(query)
        self.assertEqual(tier, "tier1_ipc")

        filtered = filter_tool_schemas_by_tier(self.all_schemas, tier)
        filtered_names = {s["function"]["name"] for s in filtered}

        # Should be strictly smaller than the full registry (13 Tier 1 tools under pytest).
        self.assertLess(len(filtered), len(self.all_schemas))
        self.assertEqual(len(filtered), 13, f"filtered={sorted(filtered_names)}")

        # Must include core and Tier 1 tools
        expected_tier1 = {
            "configure_zelyr",
            "execute_command",
            "git_workspace",
            "manage_desktop_window",
            "manage_system_process",
            "manage_system_clipboard",
            "query_system_journal",
            "manage_media_playback",
            "manage_workspace_file",
            "search_code",
            "manage_dev_server",
            "send_desktop_notification",
            "inspect_network",
        }
        self.assertEqual(filtered_names, expected_tier1)
        self.assertNotIn("interact_with_browser", filtered_names)

    def test_tier2_tool_filtering(self):
        """Tier 2 queries should only include core tools and interact_with_browser."""
        query = "Scroll down in browser to read the web page"
        tier = self.orchestrator.route_tier(query)
        self.assertEqual(tier, "tier2_browser")

        filtered = filter_tool_schemas_by_tier(self.all_schemas, tier)
        filtered_names = {s["function"]["name"] for s in filtered}

        self.assertEqual(len(filtered), 5)
        expected_tier2 = {
            "execute_command",
            "manage_desktop_window",
            "interact_with_browser",
            "web_search",
            "fetch_web_page",
        }
        self.assertEqual(filtered_names, expected_tier2)
        self.assertNotIn("send_desktop_notification", filtered_names)
        self.assertNotIn("manage_media_playback", filtered_names)
        self.assertNotIn("manage_system_process", filtered_names)

    def test_tier3_full_registry_fallback(self):
        """Tier 3 or general canvas queries should preserve the full registry."""
        query = "Click the canvas pixel in the retro game with no dom"
        tier = self.orchestrator.route_tier(query)
        self.assertEqual(tier, "tier3_vision")

        filtered = filter_tool_schemas_by_tier(self.all_schemas, tier)
        self.assertEqual(len(filtered), len(self.all_schemas))

    async def test_simulated_dispatch_num_ctx_and_options_preservation(self):
        """Verify outgoing payload includes num_ctx: 8192, preserves options, and filters tools."""
        captured_requests = []

        class MockStreamResponse:
            def __init__(self):
                self.status_code = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc_val, exc_tb):
                pass

            async def aiter_lines(self):
                # Emit a streaming response chunk with a tool call
                chunk = {
                    "choices": [{
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "id": "call_123",
                                "type": "function",
                                "function": {
                                    "name": "send_desktop_notification",
                                    "arguments": json.dumps({"title": "Test", "message": "Done"}),
                                }
                            }]
                        }
                    }]
                }
                yield f"data: {json.dumps(chunk)}"
                yield "data: [DONE]"

            async def aread(self):
                return b""

        class MockAsyncClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc_val, exc_tb):
                pass

            async def post(self, url, **kwargs):
                captured_requests.append(("POST", url, kwargs))
                mock_resp = MagicMock()
                mock_resp.status_code = 200
                return mock_resp

            def stream(self, method, url, **kwargs):
                captured_requests.append((method, url, kwargs))
                return MockStreamResponse()

        payload = {
            "messages": [
                {"role": "user", "content": "Send a desktop notification saying hello"}
            ],
            "options": {
                "temperature": 0.3,
                "top_p": 0.85,
            },
        }

        with patch("httpx.AsyncClient", MockAsyncClient):
            chunks = []
            async for chunk in self.orchestrator.generate_stream(payload):
                chunks.append(chunk)

            # Check that streaming succeeded and emitted tool call
            self.assertGreater(len(chunks), 0)

            # Find the chat dispatch request (uses Ollama /api/chat so options.num_ctx=8192 is honored)
            comp_req = next(r for r in captured_requests if "/api/chat" in r[1])
            req_body = comp_req[2]["json"]

            # 1. num_ctx must be 8192
            self.assertEqual(req_body["options"]["num_ctx"], 8192)

            # 2. Existing temperature and top_p must be preserved
            self.assertEqual(req_body["options"]["temperature"], 0.3)
            self.assertEqual(req_body["options"]["top_p"], 0.85)

            # 3. Small-model schema narrowing caps the Tier 1 surface at six tools.
            self.assertEqual(len(req_body["tools"]), 6)
            tool_names = [t["function"]["name"] for t in req_body["tools"]]
            self.assertEqual(
                set(tool_names),
                {
                    "execute_command",
                    "manage_desktop_window",
                    "manage_workspace_file",
                    "manage_dev_server",
                    "send_desktop_notification",
                    "inspect_network",
                },
            )
            self.assertIn("send_desktop_notification", tool_names)
            self.assertNotIn("interact_with_browser", tool_names)

    async def test_api_chat_endpoint_ndjson_and_dict_tool_arguments(self):
        """Verify live Ollama path uses /api/chat (honoring num_ctx=8192), sends dict arguments, and decodes NDJSON."""
        captured_requests = []

        class MockNdjsonResponse:
            def __init__(self, turn_idx: int):
                self.status_code = 200
                self.turn_idx = turn_idx

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc_val, exc_tb):
                pass

            async def aiter_lines(self):
                if self.turn_idx == 1:
                    yield json.dumps({
                        "model": "qwen3:4b",
                        "message": {"role": "assistant", "content": "", "thinking": "Checking tools."},
                        "done": False,
                    })
                    yield json.dumps({
                        "model": "qwen3:4b",
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [{
                                "id": "call_ndjson_1",
                                "function": {
                                    "index": 0,
                                    "name": "send_desktop_notification",
                                    "arguments": {"title": "Hi", "message": "World"},
                                },
                            }],
                        },
                        "done": False,
                    })
                    yield json.dumps({
                        "model": "qwen3:4b",
                        "message": {"role": "assistant", "content": ""},
                        "done": True,
                        "done_reason": "stop",
                    })
                else:
                    yield json.dumps({
                        "model": "qwen3:4b",
                        "message": {"role": "assistant", "content": "Notification sent cleanly."},
                        "done": False,
                    })
                    yield json.dumps({
                        "model": "qwen3:4b",
                        "message": {"role": "assistant", "content": ""},
                        "done": True,
                        "done_reason": "stop",
                    })

            async def aread(self):
                return b""

        class MockAsyncClient:
            turn_counter = 0

            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc_val, exc_tb):
                pass

            async def post(self, url, **kwargs):
                captured_requests.append(("POST", url, kwargs))
                mock_resp = MagicMock()
                mock_resp.status_code = 200
                return mock_resp

            def stream(self, method, url, **kwargs):
                MockAsyncClient.turn_counter += 1
                captured_requests.append((method, url, json.loads(json.dumps(kwargs))))
                return MockNdjsonResponse(MockAsyncClient.turn_counter)

        executed = []

        async def mock_exec(name: str, args: dict) -> str:
            executed.append((name, args))
            return json.dumps({"status": "ok", "delivered": True})

        self.orchestrator.tool_executor = mock_exec
        self.orchestrator._execute_tool = mock_exec
        self.orchestrator.max_depth = 3

        payload = {
            "messages": [{"role": "user", "content": "Send a desktop notification saying World"}],
        }

        with patch("httpx.AsyncClient", MockAsyncClient):
            chunks = []
            async for chunk in self.orchestrator.generate_stream(payload):
                chunks.append(chunk)

        stream_reqs = [r for r in captured_requests if r[0] == "POST" and "/api/generate" not in r[1]]
        self.assertGreaterEqual(len(stream_reqs), 2)
        for _, url, kw in stream_reqs:
            self.assertIn("/api/chat", url)
            self.assertNotIn("/v1/chat/completions", url)
            self.assertEqual(kw["json"]["options"]["num_ctx"], 8192)

        turn2_messages = stream_reqs[1][2]["json"]["messages"]
        assistant_msg = next(m for m in turn2_messages if m.get("role") == "assistant" and m.get("tool_calls"))
        tc_args = assistant_msg["tool_calls"][0]["function"]["arguments"]
        self.assertIsInstance(tc_args, dict)
        self.assertEqual(tc_args, {"title": "Hi", "message": "World"})
        self.assertEqual(executed, [("send_desktop_notification", {"title": "Hi", "message": "World"})])
        rendered = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks if c.get("choices"))
        self.assertIn("Notification sent cleanly.", rendered)


if __name__ == "__main__":
    unittest.main()
