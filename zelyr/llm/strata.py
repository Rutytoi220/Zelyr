"""Lightweight first-class client for the Strata local OpenAI-compatible backend.

Supports ``Niko1221/Strata`` (default ``http://127.0.0.1:8080/v1``) without
requiring an API key. Reuses Zelyr's standard OpenAI-style streaming chunk
contract so ``NativeOrchestrator`` can execute tool calls directly.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, AsyncGenerator, Dict, List, Optional

import httpx

DEFAULT_STRATA_BASE_URL = "http://127.0.0.1:8080/v1"
STRATA_PROVIDER_NAME = "strata"


def normalize_strata_base_url(url: Optional[str]) -> str:
    """Normalize a Strata base URL to include ``/v1`` with no trailing slash."""
    raw = str(url or "").strip().rstrip("/")
    if not raw:
        return DEFAULT_STRATA_BASE_URL
    if "://" not in raw:
        raw = f"http://{raw}"
    raw = raw.replace("://localhost", "://127.0.0.1").rstrip("/")
    if not raw.endswith("/v1"):
        raw = f"{raw}/v1"
    return raw


def get_strata_base_url(override: Optional[str] = None) -> str:
    """Resolve effective Strata base URL: override -> STRATA_BASE_URL -> default."""
    if override and str(override).strip():
        return normalize_strata_base_url(override)
    env_url = os.environ.get("STRATA_BASE_URL", "").strip()
    if env_url:
        return normalize_strata_base_url(env_url)
    return DEFAULT_STRATA_BASE_URL


def is_strata_model(model_name: Optional[str]) -> bool:
    """Return True if a model selector targets the Strata provider."""
    norm = str(model_name or "").strip().lower()
    return norm == STRATA_PROVIDER_NAME or norm.startswith(f"{STRATA_PROVIDER_NAME}/")


def strip_strata_prefix(model_name: Optional[str]) -> str:
    """Strip ``strata/`` prefix from a model selector."""
    raw = str(model_name or "").strip()
    if raw.lower() == STRATA_PROVIDER_NAME:
        return ""
    if raw.lower().startswith(f"{STRATA_PROVIDER_NAME}/"):
        return raw[len(STRATA_PROVIDER_NAME) + 1 :].strip()
    return raw


def _build_headers() -> Dict[str, str]:
    headers = {"Content-Type": "application/json"}
    api_key = os.environ.get("STRATA_API_KEY", "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _offline_error(base_url: str, detail: str = "") -> str:
    suffix = f" ({detail})" if detail else ""
    return (
        f"Strata server is not reachable at {base_url}{suffix}. "
        "Start it with `strata launch` or set STRATA_BASE_URL."
    )


def probe_strata_models(
    base_url: Optional[str] = None,
    timeout: float = 2.0,
) -> Dict[str, Any]:
    """Synchronously probe ``GET <base_url>/models`` on a Strata server."""
    url = get_strata_base_url(base_url)
    endpoint = f"{url}/models"
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.get(endpoint, headers=_build_headers())
        resp.raise_for_status()
        payload = resp.json()
    except Exception as exc:
        return {
            "ok": False,
            "provider": STRATA_PROVIDER_NAME,
            "base_url": url,
            "models": [],
            "active_model": None,
            "error": _offline_error(url, str(exc)),
        }

    data = payload.get("data") if isinstance(payload, dict) else None
    raw_models = [m for m in (data or []) if isinstance(m, dict) and m.get("id")]
    ids = [str(m["id"]) for m in raw_models]
    loaded = [
        str(m["id"])
        for m in raw_models
        if isinstance(m.get("status"), dict) and str(m["status"].get("value", "")).lower() == "loaded"
    ]
    active = loaded[0] if loaded else (ids[0] if ids else None)
    return {
        "ok": True,
        "provider": STRATA_PROVIDER_NAME,
        "base_url": url,
        "models": ids,
        "active_model": active,
        "raw_models": raw_models,
    }


def resolve_strata_model(
    requested_model: Optional[str] = None,
    base_url: Optional[str] = None,
    timeout: float = 2.0,
) -> tuple[str, str]:
    """Resolve ``(model_id, base_url)`` for Strata, probing ``/v1/models`` if needed."""
    url = get_strata_base_url(base_url)
    stripped = strip_strata_prefix(requested_model)
    probe = probe_strata_models(base_url=url, timeout=timeout)
    if not probe.get("ok"):
        raise RuntimeError(str(probe.get("error") or _offline_error(url)))
    if stripped and stripped.lower() != "auto":
        return stripped, url
    active = probe.get("active_model")
    if not active:
        raise RuntimeError(
            f"Strata server at {url} returned no loaded models. "
            "Load a model with `strata launch`."
        )
    return str(active), url


def _normalize_openai_messages(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Ensure assistant tool_calls.function.arguments are JSON strings for OpenAI /v1."""
    out: List[Dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        m = dict(msg)
        if isinstance(m.get("content"), str) and "<think>" in m["content"]:
            m["content"] = re.sub(r"<think>.*?(?:</think>|$)", "", m["content"], flags=re.DOTALL).strip()
        if m.get("role") == "assistant" and isinstance(m.get("tool_calls"), list):
            tcs = []
            for tc in m["tool_calls"]:
                if isinstance(tc, dict) and isinstance(tc.get("function"), dict):
                    tc_copy = dict(tc)
                    fn_copy = dict(tc["function"])
                    args = fn_copy.get("arguments", {})
                    if isinstance(args, dict):
                        fn_copy["arguments"] = json.dumps(args)
                    elif args is None:
                        fn_copy["arguments"] = "{}"
                    tc_copy["function"] = fn_copy
                    tcs.append(tc_copy)
                else:
                    tcs.append(tc)
            m["tool_calls"] = tcs
        out.append(m)
    return out


async def stream_strata_chat(
    payload: Dict[str, Any],
    *,
    base_url: Optional[str] = None,
    timeout: float = 300.0,
) -> AsyncGenerator[Dict[str, Any], None]:
    """Stream completions from Strata's OpenAI-compatible ``/v1/chat/completions`` endpoint."""
    url = get_strata_base_url(base_url)
    endpoint = f"{url}/chat/completions"

    wire: Dict[str, Any] = {
        "model": strip_strata_prefix(payload.get("model")) or str(payload.get("model") or ""),
        "messages": _normalize_openai_messages(list(payload.get("messages") or [])),
        "stream": True,
    }
    if payload.get("tools"):
        wire["tools"] = payload["tools"]
    if payload.get("tool_choice") is not None:
        wire["tool_choice"] = payload["tool_choice"]
    if payload.get("temperature") is not None:
        wire["temperature"] = payload["temperature"]
    if payload.get("max_tokens") is not None:
        wire["max_tokens"] = payload["max_tokens"]

    httpx_timeout = httpx.Timeout(connect=10.0, read=timeout, write=20.0, pool=20.0)
    try:
        async with httpx.AsyncClient(timeout=httpx_timeout) as client:
            async with client.stream("POST", endpoint, json=wire, headers=_build_headers()) as resp:
                if resp.status_code >= 400:
                    body = (await resp.aread()).decode("utf-8", errors="replace").strip()
                    raise RuntimeError(f"Strata API error HTTP {resp.status_code} at {endpoint}: {body[:300]}")
                async for line in resp.aiter_lines():
                    raw = line.strip()
                    if not raw or not raw.startswith("data:"):
                        continue
                    data_str = raw[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(chunk, dict):
                        yield chunk
    except httpx.HTTPError as exc:
        raise RuntimeError(_offline_error(url, str(exc))) from exc
