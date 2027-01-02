import asyncio
import json
import logging
import os
from typing import Any, Dict, List, Optional, Tuple
from anthropic import AsyncAnthropic

from zelyr.compat import config_file
from zelyr.engine.budget_mgr import TokenBudgetManager

logger = logging.getLogger(__name__)

class HybridFederationClient:
    """Unified client for Tier 3 Cloud Federation (Anthropic Claude)."""
    
    def __init__(self):
        self.budget_mgr = TokenBudgetManager()
        self._client = None
        self._init_anthropic()

    def _init_anthropic(self):
        # Read API key from keys.json if available
        keys_path = str(config_file("keys.json"))
        api_key = os.environ.get('ANTHROPIC_API_KEY')
        
        if not api_key and os.path.exists(keys_path):
            try:
                with open(keys_path, 'r') as f:
                    keys = json.load(f)
                    api_key = keys.get('anthropic_api_key')
            except Exception as e:
                logger.warning(f"Failed to load keys.json: {e}")
                
        if api_key:
            self._client = AsyncAnthropic(api_key=api_key)

    @property
    def is_configured(self) -> bool:
        return self._client is not None

    async def chat_async(self, messages: List[Dict[str, Any]], **kwargs) -> Any:
        """Execute a chat completion via Anthropic asynchronously."""
        if not self.is_configured:
            raise ValueError("Anthropic API key is not configured.")
            
        model = kwargs.get('model', 'claude-3-5-sonnet-20241022')
        if not model.startswith('claude-3-5'):
            model = 'claude-3-5-sonnet-20241022'
            
        # Format messages for Anthropic
        system_prompt = ""
        anthropic_messages = []
        
        for m in messages:
            role = m.get('role', 'user')
            content = m.get('content', '')
            
            if role == 'system':
                system_prompt += str(content) + "\n"
            else:
                anthropic_messages.append({
                    "role": role if role in ('user', 'assistant') else 'user',
                    "content": str(content)
                })
                
        stream = kwargs.get('stream', False)
        
        if stream:
            async def _stream_generator():
                async with self._client.messages.stream(
                    max_tokens=kwargs.get('max_tokens', 4096),
                    messages=anthropic_messages,
                    system=system_prompt,
                    model=model,
                ) as anthropic_stream:
                    async for event in anthropic_stream:
                        if event.type == "content_block_delta":
                            # Mimic litellm chunk structure
                            class Delta:
                                content = event.delta.text
                            class Choice:
                                delta = Delta()
                            class Chunk:
                                choices = [Choice()]
                            yield Chunk()
                            
                    # Log usage at end of stream
                    msg = await anthropic_stream.get_final_message()
                    self.budget_mgr.log_usage(
                        provider="anthropic",
                        model=model,
                        prompt_tokens=msg.usage.input_tokens,
                        completion_tokens=msg.usage.output_tokens
                    )
            return _stream_generator()
        else:
            response = await self._client.messages.create(
                max_tokens=kwargs.get('max_tokens', 4096),
                messages=anthropic_messages,
                system=system_prompt,
                model=model,
            )
            
            # Log usage
            self.budget_mgr.log_usage(
                provider="anthropic",
                model=model,
                prompt_tokens=response.usage.input_tokens,
                completion_tokens=response.usage.output_tokens
            )
            
            return response.content[0].text

    @staticmethod
    def _to_anthropic_tools(tool_schemas: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Map OpenAI/Zelyr tool schemas to Anthropic ``tools`` definitions."""
        out: List[Dict[str, Any]] = []
        for schema in tool_schemas or []:
            if not isinstance(schema, dict):
                continue
            fn = schema.get("function") if isinstance(schema.get("function"), dict) else schema
            name = str(fn.get("name") or "").strip()
            if not name:
                continue
            params = fn.get("parameters") or fn.get("input_schema") or {"type": "object", "properties": {}}
            out.append(
                {
                    "name": name,
                    "description": str(fn.get("description") or ""),
                    "input_schema": params if isinstance(params, dict) else {"type": "object", "properties": {}},
                }
            )
        return out

    @staticmethod
    def _to_anthropic_messages(messages: List[Dict[str, Any]]) -> Tuple[str, List[Dict[str, Any]]]:
        """Convert OpenAI-style messages (including ``tool_calls`` and ``tool``) to Anthropic format."""
        system_prompt = ""
        anthropic_messages: List[Dict[str, Any]] = []

        for m in messages or []:
            if not isinstance(m, dict):
                continue
            role = str(m.get("role") or "user")
            content = m.get("content", "")

            if role == "system":
                system_prompt += str(content) + "\n"
                continue

            if role == "tool":
                tool_block = {
                    "type": "tool_result",
                    "tool_use_id": str(m.get("tool_call_id") or m.get("id") or "tool_call"),
                    "content": str(content),
                }
                if (
                    anthropic_messages
                    and anthropic_messages[-1]["role"] == "user"
                    and isinstance(anthropic_messages[-1]["content"], list)
                ):
                    anthropic_messages[-1]["content"].append(tool_block)
                else:
                    anthropic_messages.append({"role": "user", "content": [tool_block]})
                continue

            tool_calls = m.get("tool_calls")
            if role == "assistant" and isinstance(tool_calls, list) and tool_calls:
                blocks: List[Dict[str, Any]] = []
                if content:
                    blocks.append({"type": "text", "text": str(content)})
                for idx, tc in enumerate(tool_calls):
                    if not isinstance(tc, dict):
                        continue
                    fn = tc.get("function") if isinstance(tc.get("function"), dict) else tc
                    name = str(fn.get("name") or "").strip()
                    raw_args = fn.get("arguments", {})
                    if isinstance(raw_args, str):
                        try:
                            args_obj = json.loads(raw_args)
                        except json.JSONDecodeError:
                            args_obj = {}
                    elif isinstance(raw_args, dict):
                        args_obj = raw_args
                    else:
                        args_obj = {}
                    if name:
                        blocks.append(
                            {
                                "type": "tool_use",
                                "id": str(tc.get("id") or f"call_{idx}"),
                                "name": name,
                                "input": args_obj if isinstance(args_obj, dict) else {},
                            }
                        )
                anthropic_messages.append({"role": "assistant", "content": blocks or str(content)})
                continue

            anthropic_messages.append(
                {
                    "role": role if role in ("user", "assistant") else "user",
                    "content": str(content),
                }
            )

        return system_prompt, anthropic_messages

    @staticmethod
    def _parse_anthropic_tool_response(response: Any) -> Dict[str, Any]:
        """Parse Anthropic message content blocks into Zelyr/OpenAI-style response dict."""
        text_parts: List[str] = []
        tool_calls: List[Dict[str, Any]] = []
        blocks = getattr(response, "content", None) or []
        if not isinstance(blocks, list):
            return {"content": "", "tool_calls": [], "stop_reason": getattr(response, "stop_reason", None)}
        for idx, block in enumerate(blocks):
            btype = getattr(block, "type", None) or (block.get("type") if isinstance(block, dict) else None)
            if btype == "text":
                txt = getattr(block, "text", None) if not isinstance(block, dict) else block.get("text")
                if isinstance(txt, str):
                    text_parts.append(txt)
            elif btype == "tool_use":
                call_id = (
                    getattr(block, "id", None) if not isinstance(block, dict) else block.get("id")
                ) or f"call_{idx}"
                name = getattr(block, "name", None) if not isinstance(block, dict) else block.get("name")
                inp = getattr(block, "input", None) if not isinstance(block, dict) else block.get("input")
                if not name:
                    continue
                if not isinstance(inp, dict):
                    inp = {}
                tool_calls.append(
                    {
                        "id": str(call_id),
                        "type": "function",
                        "function": {
                            "name": str(name),
                            "arguments": json.dumps(inp, ensure_ascii=False),
                        },
                    }
                )
        return {
            "content": "\n".join(text_parts).strip(),
            "tool_calls": tool_calls,
            "stop_reason": getattr(response, "stop_reason", None),
        }

    async def chat_with_tools_async(
        self,
        messages: List[Dict[str, Any]],
        tool_schemas: List[Dict[str, Any]],
        **kwargs,
    ) -> Dict[str, Any]:
        """Execute an Anthropic tool-calling completion asynchronously."""
        if not self.is_configured:
            raise ValueError("Anthropic API key is not configured.")

        model = str(kwargs.get("model") or "claude-3-5-sonnet-20241022")
        if not model.startswith("claude-3-5"):
            model = "claude-3-5-sonnet-20241022"

        system_prompt, anthropic_messages = self._to_anthropic_messages(messages)
        anthropic_tools = self._to_anthropic_tools(tool_schemas)
        req_kwargs: Dict[str, Any] = {
            "max_tokens": kwargs.get("max_tokens", 4096),
            "messages": anthropic_messages,
            "system": system_prompt,
            "model": model,
        }
        if anthropic_tools:
            req_kwargs["tools"] = anthropic_tools

        response = await self._client.messages.create(**req_kwargs)
        usage = getattr(response, "usage", None)
        if usage is not None:
            self.budget_mgr.log_usage(
                provider="anthropic",
                model=model,
                prompt_tokens=int(getattr(usage, "input_tokens", 0) or 0),
                completion_tokens=int(getattr(usage, "output_tokens", 0) or 0),
            )
        return self._parse_anthropic_tool_response(response)

    def chat(self, messages: List[Dict[str, Any]], **kwargs) -> Any:
        """Synchronous wrapper for chat."""
        loop = asyncio.get_event_loop()
        return loop.run_until_complete(self.chat_async(messages, **kwargs))

    def chat_with_tools(
        self,
        messages: List[Dict[str, Any]],
        tool_schemas: List[Dict[str, Any]],
        **kwargs,
    ) -> Dict[str, Any]:
        """Synchronous wrapper for Anthropic tool calling."""
        try:
            loop = asyncio.get_event_loop()
        except RuntimeError:
            return asyncio.run(self.chat_with_tools_async(messages, tool_schemas, **kwargs))
        if loop.is_running():
            raise RuntimeError("Use chat_with_tools_async() inside a running event loop.")
        return loop.run_until_complete(self.chat_with_tools_async(messages, tool_schemas, **kwargs))
