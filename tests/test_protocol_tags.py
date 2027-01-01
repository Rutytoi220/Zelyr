"""Tests for zelyr.llm.protocol_tags and FallbackToolParser multi-dialect extraction."""

from __future__ import annotations

from zelyr.agents.fallback_parser import FallbackToolParser
from zelyr.llm.protocol_tags import (
    DEFAULT_CONTROL_TOKENS,
    DEFAULT_TOOL_TAG_ALIASES,
    ProtocolStreamFilter,
    parse_protocol_tool_calls,
    strip_control_tokens,
)

KNOWN_TOOLS = {
    "execute_command",
    "web_search",
    "fetch_web_page",
    "interact_with_browser",
    "search_codebase",
    "repo_map",
    "git_workspace",
}


def test_direct_tool_tags_xml_bracket_and_paren_boundary() -> None:
    calls = FallbackToolParser.parse_tool_calls(
        "<websearch>rust async</websearch>", known_tools=KNOWN_TOOLS
    )
    assert len(calls) == 1
    assert calls[0].name == "web_search"
    assert calls[0].arguments == {"query": "rust async"}

    calls = FallbackToolParser.parse_tool_calls(
        "[shell]ls -la[/shell]", known_tools=KNOWN_TOOLS
    )
    assert len(calls) == 1
    assert calls[0].name == "execute_command"
    assert calls[0].arguments == {"command": "ls -la"}

    calls = FallbackToolParser.parse_tool_calls(
        '<browser>{"action": "list_tabs"}</browser>', known_tools=KNOWN_TOOLS
    )
    assert len(calls) == 1
    assert calls[0].name == "interact_with_browser"
    assert calls[0].arguments == {"action": "list_tabs"}

    # Start-of-turn (shell) extracted, mid-sentence (shell) ignored.
    calls = FallbackToolParser.parse_tool_calls(
        "(shell)uname -a(/shell)", known_tools=KNOWN_TOOLS
    )
    assert len(calls) == 1
    assert calls[0].name == "execute_command"
    assert calls[0].arguments == {"command": "uname -a"}

    prose = "You can run it in a (shell)uname -a(/shell) later."
    assert FallbackToolParser.parse_tool_calls(prose, known_tools=KNOWN_TOOLS) == []


def test_unknown_and_code_fenced_tags_are_never_executed() -> None:
    assert (
        FallbackToolParser.parse_tool_calls(
            "<unknown_fake_tool>rm -rf /</unknown_fake_tool>", known_tools=KNOWN_TOOLS
        )
        == []
    )
    assert (
        FallbackToolParser.parse_tool_calls(
            "Use `<shell>rm -rf /</shell>` carefully.", known_tools=KNOWN_TOOLS
        )
        == []
    )
    assert (
        FallbackToolParser.parse_tool_calls(
            "```xml\n<shell>rm -rf /</shell>\n```", known_tools=KNOWN_TOOLS
        )
        == []
    )


def test_qwen3_coder_gemma4_mistral_deepseek_harmony_and_liquid() -> None:
    # Qwen 3.5 / Qwen3-Coder XML
    qwen = "<tool_call><function=execute_command><parameter=command>uptime</parameter></function></tool_call>"
    calls = FallbackToolParser.parse_tool_calls(qwen, known_tools=KNOWN_TOOLS)
    assert len(calls) == 1
    assert calls[0].name == "execute_command"
    assert calls[0].arguments == {"command": "uptime"}

    # Gemma 4 with <|"|> string delimiters containing commas and quotes
    gemma = '<|tool_call>call:web_search{query:<|"|>Paris, FR "weather"<|"|>,num_results:3}<tool_call|>'
    calls = FallbackToolParser.parse_tool_calls(gemma, known_tools=KNOWN_TOOLS)
    assert len(calls) == 1
    assert calls[0].name == "web_search"
    assert calls[0].arguments == {"query": 'Paris, FR "weather"', "num_results": 3}

    # Mistral [TOOL_CALLS]
    mistral = '[TOOL_CALLS] [{"name": "execute_command", "arguments": {"command": "id"}}]'
    calls = FallbackToolParser.parse_tool_calls(mistral, known_tools=KNOWN_TOOLS)
    assert len(calls) == 1
    assert calls[0].name == "execute_command"
    assert calls[0].arguments == {"command": "id"}

    # DeepSeek V3/R1
    ds = '<｜tool▁call▁begin｜>function<｜tool▁sep｜>execute_command\n```json\n{"command": "pwd"}\n```<｜tool▁call▁end｜>'
    calls = FallbackToolParser.parse_tool_calls(ds, known_tools=KNOWN_TOOLS)
    assert len(calls) == 1
    assert calls[0].name == "execute_command"
    assert calls[0].arguments == {"command": "pwd"}

    # Harmony
    harmony = '<|channel|>commentary to=functions.web_search <|constrain|>json<|message|>{"query": "zelyr"}<|call|>'
    calls = FallbackToolParser.parse_tool_calls(harmony, known_tools=KNOWN_TOOLS)
    assert len(calls) == 1
    assert calls[0].name == "web_search"
    assert calls[0].arguments == {"query": "zelyr"}

    # Liquid Pythonic
    liquid = '<|tool_call_start|>[web_search(query="hyprland")]<|tool_call_end|>'
    calls = FallbackToolParser.parse_tool_calls(liquid, known_tools=KNOWN_TOOLS)
    assert len(calls) == 1
    assert calls[0].name == "web_search"
    assert calls[0].arguments == {"query": "hyprland"}


def test_control_tokens_stripped_outside_code_and_no_zwsp() -> None:
    assert strip_control_tokens("Hello<|im_end|><|eot_id|> world") == "Hello world"
    assert strip_control_tokens("`<|im_end|>`") == "`<|im_end|>`"
    for tok in DEFAULT_CONTROL_TOKENS:
        assert "\u200b" not in tok
    for k, v in DEFAULT_TOOL_TAG_ALIASES.items():
        assert "\u200b" not in k
        assert "\u200b" not in v


def test_protocol_stream_filter_routes_thinking_and_strips_control() -> None:
    flt = ProtocolStreamFilter()
    segs = [*flt.feed("<think>plan</think>hi<|im_end|>"), *flt.flush()]
    assert segs == [("thinking", "plan"), ("content", "hi")]
    assert parse_protocol_tool_calls("") == []

    # 1-char streaming of control tokens must not leak partial prefixes.
    flt2 = ProtocolStreamFilter()
    out: list[str] = []
    for ch in "hello <|im_end|> world<|channel|>final<|message|>!":
        for kind, seg in flt2.feed(ch):
            if kind == "content":
                out.append(seg)
    for kind, seg in flt2.flush():
        if kind == "content":
            out.append(seg)
    assert "".join(out) == "hello  world!"


def test_custom_tool_aliases_wired_into_fallback_parser(monkeypatch) -> None:
    from types import SimpleNamespace

    import zelyr.config as cfg_mod

    monkeypatch.setattr(
        cfg_mod,
        "get_config",
        lambda: SimpleNamespace(custom_tool_aliases={"lookup": "web_search"}),
    )
    calls = FallbackToolParser.parse_tool_calls(
        "<lookup>python 3.14</lookup>", known_tools=KNOWN_TOOLS
    )
    assert len(calls) == 1
    assert calls[0].name == "web_search"
    assert calls[0].arguments == {"query": "python 3.14"}
