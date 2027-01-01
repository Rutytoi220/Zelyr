"""Unified protocol tag adapter for thinking, tool calls, and control tokens."""

from __future__ import annotations

import ast
import json
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from zelyr.llm.thinking_parser import (
    AdaptiveThinkingParser,
    normalize_custom_thinking_tags,
)

DEFAULT_TOOL_TAG_ALIASES: Dict[str, str] = {
    # Shell family
    "shell": "execute_command",
    "bash": "execute_command",
    "sh": "execute_command",
    "terminal": "execute_command",
    "cmd": "execute_command",
    "command": "execute_command",
    "exec": "execute_command",
    "run_command": "execute_command",
    # Web search family
    "web_search": "web_search",
    "websearch": "web_search",
    "search_web": "web_search",
    "google_search": "web_search",
    "google": "web_search",
    "internet_search": "web_search",
    "duckduckgo": "web_search",
    "searxng": "web_search",
    # Web fetch family
    "fetch": "fetch_web_page",
    "fetch_page": "fetch_web_page",
    "fetch_web_page": "fetch_web_page",
    "open_url": "fetch_web_page",
    "browse_url": "fetch_web_page",
    "curl": "fetch_web_page",
    "webpage": "fetch_web_page",
    # Browser family
    "browser": "interact_with_browser",
    "browse": "interact_with_browser",
    "web_browser": "interact_with_browser",
    "dom": "interact_with_browser",
    "chrome": "interact_with_browser",
    "firefox": "interact_with_browser",
    "browser_action": "interact_with_browser",
    # Code / repo / git
    "grep": "search_codebase",
    "ripgrep": "search_codebase",
    "repomap": "repo_map",
    "git": "git_workspace",
}

TOOL_PRIMARY_ARG_KEYS: Dict[str, str] = {
    "execute_command": "command",
    "web_search": "query",
    "fetch_web_page": "url",
}

DEFAULT_CONTROL_TOKENS: Tuple[str, ...] = (
    "<|im_end|>",
    "<|im_start|>assistant",
    "<|eot_id|>",
    "<|eom_id|>",
    "<|end|>",
    "<|return|>",
    "<|call|>",
    "<|turn>model",
    "<turn|>",
    "<|channel|>final<|message|>",
    "<|channel|>commentary<|message|>",
    "<channel|>",
    "<|tool_response>",
)


def normalize_custom_tool_aliases(raw: object) -> Dict[str, str]:
    """Validate custom tool alias mappings {alias: canonical_tool}."""
    if not isinstance(raw, dict):
        return {}
    cleaned: Dict[str, str] = {}
    for k, v in raw.items():
        if isinstance(k, str) and isinstance(v, str):
            ks = k.strip().lower()
            vs = v.strip()
            if ks and vs:
                cleaned[ks] = vs
    return cleaned


def _code_spans(text: str) -> List[Tuple[int, int]]:
    """Return (start, end) spans of Markdown fenced code blocks and inline code."""
    spans: List[Tuple[int, int]] = []
    for m in re.finditer(r"```[\s\S]*?```", text):
        spans.append(m.span())
    for m in re.finditer(r"`[^`\n]+`", text):
        s, e = m.span()
        if not any(fs <= s and e <= fe for fs, fe in spans):
            spans.append((s, e))
    return spans


def _in_code(span: Tuple[int, int], code_spans: List[Tuple[int, int]]) -> bool:
    s, e = span
    return any(cs <= s and e <= ce for cs, ce in code_spans)


def strip_control_tokens(text: str) -> str:
    """Remove stray model control/channel tokens outside code blocks."""
    if not text:
        return text
    code_spans = _code_spans(text)
    if not code_spans:
        out = text
        for tok in DEFAULT_CONTROL_TOKENS:
            out = out.replace(tok, "")
        return out

    # Replace only outside code spans.
    parts: List[str] = []
    cursor = 0
    for cs, ce in sorted(code_spans):
        seg = text[cursor:cs]
        for tok in DEFAULT_CONTROL_TOKENS:
            seg = seg.replace(tok, "")
        parts.append(seg)
        parts.append(text[cs:ce])
        cursor = ce
    tail = text[cursor:]
    for tok in DEFAULT_CONTROL_TOKENS:
        tail = tail.replace(tok, "")
    parts.append(tail)
    return "".join(parts)


def _coerce_param_value(raw: str) -> Any:
    val = raw.strip()
    if val in ("true", "True"):
        return True
    if val in ("false", "False"):
        return False
    if val in ("null", "None"):
        return None
    if val and (val[0] in "{[" or re.fullmatch(r"-?\d+(?:\.\d+)?", val)):
        try:
            return json.loads(val)
        except Exception:
            pass
    return raw.strip()


def _parse_gemma4_object(body: str) -> Dict[str, Any]:
    """Parse Gemma 4 `{key:val, ...}` with `<|"|>...<|"|>` string delimiters."""
    s = body.strip()
    if s.startswith("{") and s.endswith("}"):
        s = s[1:-1].strip()
    if not s:
        return {}

    result: Dict[str, Any] = {}
    i = 0
    n = len(s)

    def _skip_ws() -> None:
        nonlocal i
        while i < n and s[i] in " \t\r\n,":
            i += 1

    def _read_value() -> Any:
        nonlocal i
        while i < n and s[i] in " \t\r\n":
            i += 1
        if i >= n:
            return ""
        if s.startswith('<|"|>', i):
            i += 5
            end = s.find('<|"|>', i)
            if end == -1:
                val = s[i:]
                i = n
                return val
            val = s[i:end]
            i = end + 5
            return val
        if s[i] in ('"', "'"):
            q = s[i]
            i += 1
            buf: List[str] = []
            while i < n and s[i] != q:
                if s[i] == "\\" and i + 1 < n:
                    buf.append(s[i + 1])
                    i += 2
                else:
                    buf.append(s[i])
                    i += 1
            if i < n:
                i += 1
            return "".join(buf)
        if s[i] in "{[":
            open_c = s[i]
            close_c = "}" if open_c == "{" else "]"
            depth = 0
            start = i
            while i < n:
                if s.startswith('<|"|>', i):
                    i += 5
                    end = s.find('<|"|>', i)
                    i = n if end == -1 else end + 5
                    continue
                if s[i] == open_c:
                    depth += 1
                elif s[i] == close_c:
                    depth -= 1
                    if depth == 0:
                        i += 1
                        break
                i += 1
            raw_nested = s[start:i]
            if open_c == "{":
                return _parse_gemma4_object(raw_nested)
            try:
                return json.loads(raw_nested.replace('<|"|>', '"'))
            except Exception:
                return raw_nested
        start = i
        while i < n and s[i] not in ",}":
            i += 1
        return _coerce_param_value(s[start:i])

    while i < n:
        _skip_ws()
        if i >= n:
            break
        k_start = i
        while i < n and s[i] not in ": \t\r\n":
            i += 1
        key = s[k_start:i].strip().strip('"\'')
        while i < n and s[i] in " \t\r\n":
            i += 1
        if i < n and s[i] == ":":
            i += 1
        if key:
            result[key] = _read_value()
    return result


def _parse_direct_body(canonical: str, body: str) -> Optional[Dict[str, Any]]:
    raw = body.strip()
    if not raw:
        return None
    if raw.startswith("{") and raw.endswith("}"):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    # <parameter=k>v</parameter>
    param_matches = re.findall(r"<parameter=([^>\s]+)>([\s\S]*?)</parameter>", raw)
    if param_matches:
        return {k.strip(): _coerce_param_value(v) for k, v in param_matches}
    # key="value" pairs
    kv_matches = re.findall(r'([A-Za-z_][A-Za-z0-9_]*)\s*=\s*"([^"]*)"', raw)
    if kv_matches:
        return {k: _coerce_param_value(v) for k, v in kv_matches}
    primary = TOOL_PRIMARY_ARG_KEYS.get(canonical)
    if primary:
        return {primary: raw}
    return None


def parse_protocol_tool_calls(
    text: str,
    alias_map: Optional[Dict[str, str]] = None,
) -> List[Tuple[Tuple[int, int], Dict[str, Any]]]:
    """Extract multi-dialect tool call payloads with spans, ignoring code blocks."""
    if not text or not text.strip():
        return []

    merged_aliases = {**DEFAULT_TOOL_TAG_ALIASES, **(alias_map or {})}
    code_spans = _code_spans(text)
    candidates: List[Tuple[Tuple[int, int], Dict[str, Any]]] = []
    covered: List[Tuple[int, int]] = []

    def _add(span: Tuple[int, int], payload: Dict[str, Any]) -> None:
        if _in_code(span, code_spans):
            return
        if any(cs <= span[0] and span[1] <= ce for cs, ce in covered):
            return
        candidates.append((span, payload))
        covered.append(span)

    # 1. Qwen 3.5 / Qwen3-Coder XML: <tool_call><function=NAME>...</function></tool_call>
    qwen_re = re.compile(
        r"(?:<tool_call>\s*)?<function=([A-Za-z0-9_.-]+)>([\s\S]*?)</function>(?:\s*</tool_call>)?",
        re.IGNORECASE,
    )
    for m in qwen_re.finditer(text):
        params = {
            k.strip(): _coerce_param_value(v)
            for k, v in re.findall(r"<parameter=([^>\s]+)>([\s\S]*?)</parameter>", m.group(2))
        }
        _add(m.span(), {"name": m.group(1).strip(), "arguments": params})

    # 2. Gemma 4: <|tool_call>call:NAME{...}<tool_call|>
    gemma_re = re.compile(r"<\|tool_call>call:([A-Za-z0-9_.-]+)(\{[\s\S]*?\})<tool_call\|>")
    for m in gemma_re.finditer(text):
        _add(m.span(), {"name": m.group(1).strip(), "arguments": _parse_gemma4_object(m.group(2))})

    # 3. Mistral / Magistral: [TOOL_CALLS] [...] or [TOOL_CALLS]NAME{...}
    for m in re.finditer(r"\[TOOL_CALLS\]\s*(\[[\s\S]*?\])", text):
        try:
            arr = json.loads(m.group(1))
            if isinstance(arr, list):
                for item in arr:
                    if isinstance(item, dict) and item.get("name"):
                        _add(m.span(), item)
        except Exception:
            pass
    for m in re.finditer(r"\[TOOL_CALLS\]\s*([A-Za-z0-9_.-]+)\s*(\{[\s\S]*?\})", text):
        try:
            args = json.loads(m.group(2))
            if isinstance(args, dict):
                _add(m.span(), {"name": m.group(1).strip(), "arguments": args})
        except Exception:
            pass

    # 4. DeepSeek V3/R1 & DSML / Anthropic <function_calls><invoke name="...">
    ds_re = re.compile(
        r"<｜tool▁call▁begin｜>function<｜tool▁sep｜>([A-Za-z0-9_.-]+)\s*(?:```json\s*)?(\{[\s\S]*?\})(?:\s*```)?\s*<｜tool▁call▁end｜>"
    )
    for m in ds_re.finditer(text):
        try:
            args = json.loads(m.group(2))
            if isinstance(args, dict):
                _add(m.span(), {"name": m.group(1).strip(), "arguments": args})
        except Exception:
            pass

    invoke_re = re.compile(
        r"<(?:｜DSML｜)?invoke\s+name=[\"']([^\"']+)[\"']\s*>([\s\S]*?)</(?:｜DSML｜)?invoke>"
    )
    for m in invoke_re.finditer(text):
        params = {
            k.strip(): _coerce_param_value(v)
            for k, v in re.findall(
                r"<(?:｜DSML｜)?parameter\s+name=[\"']([^\"']+)[\"']\s*>([\s\S]*?)</(?:｜DSML｜)?parameter>",
                m.group(2),
            )
        }
        _add(m.span(), {"name": m.group(1).strip(), "arguments": params})

    # 5. OpenAI gpt-oss Harmony: <|channel|>commentary to=functions.NAME <|message|>{...}<|call|>
    harmony_re = re.compile(
        r"<\|channel\|>(?:commentary|analysis)\s+to=functions\.([A-Za-z0-9_.-]+)(?:\s*<\|constrain\|>\w+)?\s*<\|message\|>([\s\S]*?)<\|call\|>"
    )
    for m in harmony_re.finditer(text):
        try:
            args = json.loads(m.group(2).strip())
            if isinstance(args, dict):
                _add(m.span(), {"name": m.group(1).strip(), "arguments": args})
        except Exception:
            pass

    # 6. Liquid / Pythonic: <|tool_call_start|>[NAME(k="v")]<|tool_call_end|>
    liq_re = re.compile(r"<\|tool_call_start\|>\s*\[([\s\S]*?)\]\s*<\|tool_call_end\|>")
    for m in liq_re.finditer(text):
        try:
            node = ast.parse(m.group(1).strip(), mode="eval").body
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                args = {
                    kw.arg: ast.literal_eval(kw.value)
                    for kw in node.keywords
                    if kw.arg is not None
                }
                _add(m.span(), {"name": node.func.id, "arguments": args})
        except Exception:
            pass

    # 7. Direct tool-named tags (XML <tag>...</tag>, Bracket [tag]...[/tag],
    #    and boundary-guarded Paren (tag)...(/tag))
    direct_patterns = (
        re.compile(r"<([A-Za-z][A-Za-z0-9_-]*)>([\s\S]*?)</\1>", re.IGNORECASE),
        re.compile(r"\[([A-Za-z][A-Za-z0-9_-]*)\]([\s\S]*?)\[/\1\]", re.IGNORECASE),
        re.compile(r"(?:^|\n)[ \t]*\(([A-Za-z][A-Za-z0-9_-]*)\)([\s\S]*?)\(/\1\)", re.IGNORECASE),
    )
    for pat in direct_patterns:
        for m in pat.finditer(text):
            raw_tag = m.group(1).strip().lower()
            canonical = merged_aliases.get(raw_tag)
            if not canonical:
                continue
            parsed_args = _parse_direct_body(canonical, m.group(2))
            if parsed_args is not None:
                _add(m.span(), {"name": canonical, "arguments": parsed_args})

    candidates.sort(key=lambda item: item[0][0])
    return candidates


class ProtocolStreamFilter:
    """Streaming filter combining AdaptiveThinkingParser with buffered control-token stripping."""

    def __init__(
        self,
        custom_thinking_tags: Iterable[Sequence[str]] | None = None,
        custom_tool_tags: Iterable[Sequence[str]] | None = None,
    ) -> None:
        self._think_parser = AdaptiveThinkingParser(
            custom_tags=normalize_custom_thinking_tags(list(custom_thinking_tags or []))
        )
        self._custom_tool_tags = list(custom_tool_tags or [])
        self._content_buf = ""
        self._max_ctrl_len = max((len(t) for t in DEFAULT_CONTROL_TOKENS), default=1)

    def _drain_content(self, final: bool = False) -> str:
        if not self._content_buf:
            return ""
        cleaned = strip_control_tokens(self._content_buf)
        if final:
            self._content_buf = ""
            return cleaned
        # Hold back only a trailing prefix that could still complete a control token.
        hold = 0
        max_check = min(len(cleaned), self._max_ctrl_len - 1)
        for k in range(max_check, 0, -1):
            tail = cleaned[-k:]
            if any(tok.startswith(tail) for tok in DEFAULT_CONTROL_TOKENS if len(tok) > k):
                hold = k
                break
        if hold:
            self._content_buf = cleaned[-hold:]
            return cleaned[:-hold]
        self._content_buf = ""
        return cleaned

    def feed(self, chunk: str) -> list[tuple[str, str]]:
        """Consume a streamed chunk and return ('thinking'|'content', text) segments."""
        out: list[tuple[str, str]] = []
        for kind, seg in self._think_parser.feed(chunk):
            if kind == "content":
                self._content_buf += seg
                emitted = self._drain_content(final=False)
                if emitted:
                    out.append(("content", emitted))
            else:
                flushed = self._drain_content(final=True)
                if flushed:
                    out.append(("content", flushed))
                out.append((kind, seg))
        return out

    def flush(self) -> list[tuple[str, str]]:
        """Flush remaining buffered characters at end of stream."""
        out: list[tuple[str, str]] = []
        for kind, seg in self._think_parser.flush():
            if kind == "content":
                self._content_buf += seg
            else:
                flushed = self._drain_content(final=True)
                if flushed:
                    out.append(("content", flushed))
                out.append((kind, seg))
        tail = self._drain_content(final=True)
        if tail:
            out.append(("content", tail))
        return out
