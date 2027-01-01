"""Tests for zelyr.llm.thinking_parser.AdaptiveThinkingParser."""

from __future__ import annotations

import pytest

from zelyr.llm.thinking_parser import (
    DEFAULT_THINKING_SPECS,
    AdaptiveThinkingParser,
    split_thinking_text,
)


def _stream_1char(text: str, custom_tags=None) -> tuple[str, str]:
    parser = AdaptiveThinkingParser(custom_tags=custom_tags)
    thinking: list[str] = []
    content: list[str] = []
    for ch in text:
        for kind, seg in parser.feed(ch):
            if kind == "thinking":
                thinking.append(seg)
            else:
                content.append(seg)
    for kind, seg in parser.flush():
        if kind == "thinking":
            thinking.append(seg)
        else:
            content.append(seg)
    return "".join(thinking), "".join(content)


@pytest.mark.parametrize(
    "raw,expected_think,expected_content",
    [
        ("<think>\nstep 1\n</think>final", "step 1\n", "final"),
        ("<thought>deep</thought>reply", "deep", "reply"),
        ("<reasoning>why</reasoning>ok", "why", "ok"),
        ("<reflection>check</reflection>done", "check", "done"),
        ("[THINK]plan[/THINK]answer", "plan", "answer"),
        ("[think]lower[/think]answer", "lower", "answer"),
        ("<|channel>thought\nplan\n<channel|>hello", "plan\n", "hello"),
        ("<|channel>thought\n<channel|>hello", "", "hello"),
        (
            "<|channel|>analysis<|message|>inspect<|end|><|channel|>final<|message|>done",
            "inspect",
            "done",
        ),
        ("(think)start(/think)rest", "start", "rest"),
        ("Wait (think about it) ok", "", "Wait (think about it) ok"),
    ],
)
def test_adaptive_parser_all_formats_1char_streaming(
    raw: str, expected_think: str, expected_content: str
) -> None:
    think_whole, content_whole = split_thinking_text(raw)
    assert think_whole == expected_think
    assert content_whole == expected_content

    think_1ch, content_1ch = _stream_1char(raw)
    assert think_1ch == expected_think
    assert content_1ch == expected_content


def test_adaptive_parser_custom_tags() -> None:
    think, content = _stream_1char(
        "<<PLAN>>secret<</PLAN>>public",
        custom_tags=[["<<PLAN>>", "<</PLAN>>"]],
    )
    assert think == "secret"
    assert content == "public"


def test_adaptive_parser_mismatched_close_tag_does_not_close_early() -> None:
    think, content = _stream_1char("<think>foo [/THINK] bar</think>ok")
    assert think == "foo [/THINK] bar"
    assert content == "ok"


def test_adaptive_parser_code_blocks_and_inline_code_untouched() -> None:
    inline = "Use `<think>` in XML."
    assert _stream_1char(inline) == ("", inline)

    fenced = "Example:\n```xml\n<think>literal</think>\n```\nDone."
    assert _stream_1char(fenced) == ("", fenced)


def test_adaptive_parser_orphan_close_tags_suppressed() -> None:
    assert _stream_1char("hi</think>there") == ("", "hithere")
    assert _stream_1char("hi<channel|>there") == ("", "hithere")


def test_adaptive_parser_unclosed_block_flushes_as_thinking() -> None:
    think, content = _stream_1char("<think>unfinished")
    assert think == "unfinished"
    assert content == ""


def test_no_zero_width_space_in_default_specs() -> None:
    for spec in DEFAULT_THINKING_SPECS:
        assert "\u200b" not in spec.open_tag
        assert "\u200b" not in spec.close_tag
