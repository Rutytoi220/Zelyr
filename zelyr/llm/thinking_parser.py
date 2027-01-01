"""Shared, zero-dependency, streaming-safe adaptive reasoning/thinking parser."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Sequence


@dataclass(frozen=True)
class ThinkingTagSpec:
    """Specification for an inline reasoning/thinking delimiter pair."""

    name: str
    open_tag: str
    close_tag: str
    case_insensitive: bool = True
    start_of_turn_only: bool = False
    strip_leading_newline: bool = True
    suppress_empty: bool = True
    extra_close_tags: tuple[str, ...] = ()
    structural: bool = True


DEFAULT_THINKING_SPECS: tuple[ThinkingTagSpec, ...] = (
    ThinkingTagSpec("xml_think", "<think>", "</think>"),
    ThinkingTagSpec("xml_thought", "<thought>", "</thought>"),
    ThinkingTagSpec("xml_reasoning", "<reasoning>", "</reasoning>"),
    ThinkingTagSpec("xml_reflection", "<reflection>", "</reflection>"),
    ThinkingTagSpec("bracket_think", "[THINK]", "[/THINK]", case_insensitive=True),
    ThinkingTagSpec(
        "gemma4_channel",
        "<|channel>thought",
        "<channel|>",
        case_insensitive=False,
    ),
    ThinkingTagSpec(
        "harmony_analysis",
        "<|channel|>analysis<|message|>",
        "<|end|>",
        case_insensitive=False,
        extra_close_tags=("<|call|>", "<|return|>"),
    ),
    ThinkingTagSpec(
        "paren_think",
        "(think)",
        "(/think)",
        start_of_turn_only=True,
    ),
    ThinkingTagSpec(
        "paren_thought",
        "(thought)",
        "(/thought)",
        start_of_turn_only=True,
    ),
)

_HARMONY_FINAL_WRAPPER = "<|channel|>final<|message|>"


def normalize_custom_thinking_tags(raw: object) -> list[list[str]]:
    """Validate custom thinking tag pairs into [[open, close], ...]."""
    if not isinstance(raw, list):
        return []
    cleaned: list[list[str]] = []
    for item in raw:
        if (
            isinstance(item, (list, tuple))
            and len(item) == 2
            and isinstance(item[0], str)
            and isinstance(item[1], str)
        ):
            open_tag = item[0].strip()
            close_tag = item[1].strip()
            if open_tag and close_tag:
                cleaned.append([open_tag, close_tag])
    return cleaned


class AdaptiveThinkingParser:
    """Streaming-safe parser for multi-format inline reasoning blocks."""

    def __init__(
        self,
        specs: Sequence[ThinkingTagSpec] | None = None,
        custom_tags: Iterable[Sequence[str]] | None = None,
    ) -> None:
        base_specs = list(specs if specs is not None else DEFAULT_THINKING_SPECS)
        for idx, pair in enumerate(normalize_custom_thinking_tags(list(custom_tags or []))):
            base_specs.append(
                ThinkingTagSpec(
                    name=f"custom_{idx}",
                    open_tag=pair[0],
                    close_tag=pair[1],
                    case_insensitive=False,
                )
            )
        self.specs: tuple[ThinkingTagSpec, ...] = tuple(base_specs)
        self._buf = ""
        self._active_spec: ThinkingTagSpec | None = None
        self._just_opened = False
        self._seen_non_ws_content = False
        self._in_fenced_code = False
        self._in_inline_code = False

    def _find_tag(self, haystack: str, needle: str, case_insensitive: bool) -> int:
        if case_insensitive:
            return haystack.lower().find(needle.lower())
        return haystack.find(needle)

    def _is_prefix_of_any(self, tail: str, candidates: Iterable[tuple[str, bool]]) -> bool:
        tail_lower = tail.lower()
        for cand, ci in candidates:
            if len(tail) >= len(cand):
                continue
            if ci:
                if cand.lower().startswith(tail_lower):
                    return True
            elif cand.startswith(tail):
                return True
        return False

    def _update_code_state(self, text: str) -> None:
        i = 0
        n = len(text)
        while i < n:
            if not self._in_inline_code and text.startswith("```", i):
                self._in_fenced_code = not self._in_fenced_code
                i += 3
                continue
            if not self._in_fenced_code and text[i] == "`":
                self._in_inline_code = not self._in_inline_code
            i += 1

    def _emit_content(self, out: list[tuple[str, str]], text: str) -> None:
        if not text:
            return
        if text.strip():
            self._seen_non_ws_content = True
        self._update_code_state(text)
        if out and out[-1][0] == "content":
            out[-1] = ("content", out[-1][1] + text)
        else:
            out.append(("content", text))

    def _emit_thinking(self, out: list[tuple[str, str]], text: str) -> None:
        if not text:
            return
        if self._just_opened and self._active_spec and self._active_spec.strip_leading_newline:
            if text.startswith("\r\n"):
                text = text[2:]
            elif text.startswith("\n"):
                text = text[1:]
            self._just_opened = False
        if not text:
            return
        if out and out[-1][0] == "thinking":
            out[-1] = ("thinking", out[-1][1] + text)
        else:
            out.append(("thinking", text))

    def _outside_candidates(self) -> list[tuple[str, bool]]:
        cands: list[tuple[str, bool]] = [(_HARMONY_FINAL_WRAPPER, False), ("```", False)]
        for spec in self.specs:
            cands.append((spec.open_tag, spec.case_insensitive))
            if spec.structural:
                cands.append((spec.close_tag, spec.case_insensitive))
                for extra in spec.extra_close_tags:
                    cands.append((extra, spec.case_insensitive))
        return cands

    def _inside_candidates(self, spec: ThinkingTagSpec) -> list[tuple[str, bool]]:
        cands: list[tuple[str, bool]] = [(spec.close_tag, spec.case_insensitive)]
        for extra in spec.extra_close_tags:
            cands.append((extra, spec.case_insensitive))
        return cands

    def _hold_len(self, buf: str, candidates: Iterable[tuple[str, bool]]) -> int:
        max_tag = max((len(c) for c, _ in candidates), default=1)
        max_check = min(len(buf), max_tag - 1)
        for k in range(max_check, 0, -1):
            if self._is_prefix_of_any(buf[-k:], candidates):
                return k
        return 0

    def feed(self, chunk: str) -> list[tuple[str, str]]:
        """Consume a streamed chunk and return ('thinking'|'content', text) segments."""
        if not chunk:
            return []
        self._buf += chunk
        out: list[tuple[str, str]] = []

        while self._buf:
            if self._active_spec is not None:
                spec = self._active_spec
                close_cands = self._inside_candidates(spec)
                best_idx = -1
                best_len = 0
                for c_tag, ci in close_cands:
                    idx = self._find_tag(self._buf, c_tag, ci)
                    if idx != -1 and (best_idx == -1 or idx < best_idx):
                        best_idx = idx
                        best_len = len(c_tag)
                if best_idx != -1:
                    if best_idx > 0:
                        self._emit_thinking(out, self._buf[:best_idx])
                    self._buf = self._buf[best_idx + best_len :]
                    self._active_spec = None
                    self._just_opened = False
                    continue

                hold = self._hold_len(self._buf, close_cands)
                emit_len = len(self._buf) - hold
                if emit_len > 0:
                    self._emit_thinking(out, self._buf[:emit_len])
                    self._buf = self._buf[emit_len:]
                break

            # Outside an active thinking block: if inside code, pass through
            # while still watching for closing ``` / `.
            if self._in_fenced_code or self._in_inline_code:
                hold = 2 if (self._in_fenced_code and self._buf.endswith(("`", "``"))) else 0
                emit_len = len(self._buf) - hold
                if emit_len > 0:
                    self._emit_content(out, self._buf[:emit_len])
                    self._buf = self._buf[emit_len:]
                break

            # Find earliest open tag, Harmony final wrapper, or orphan structural close tag.
            best_idx = -1
            best_len = 0
            best_kind = ""
            best_spec: ThinkingTagSpec | None = None

            wrap_idx = self._find_tag(self._buf, _HARMONY_FINAL_WRAPPER, False)
            if wrap_idx != -1:
                best_idx = wrap_idx
                best_len = len(_HARMONY_FINAL_WRAPPER)
                best_kind = "strip"

            for spec in self.specs:
                idx = self._find_tag(self._buf, spec.open_tag, spec.case_insensitive)
                if idx != -1 and (best_idx == -1 or idx < best_idx):
                    if spec.start_of_turn_only and (
                        self._seen_non_ws_content or self._buf[:idx].strip() != ""
                    ):
                        continue
                    best_idx = idx
                    best_len = len(spec.open_tag)
                    best_kind = "open"
                    best_spec = spec

                if spec.structural:
                    for c_tag in (spec.close_tag, *spec.extra_close_tags):
                        c_idx = self._find_tag(self._buf, c_tag, spec.case_insensitive)
                        if c_idx != -1 and (best_idx == -1 or c_idx < best_idx):
                            best_idx = c_idx
                            best_len = len(c_tag)
                            best_kind = "strip"

            if best_idx != -1:
                if best_idx > 0:
                    self._emit_content(out, self._buf[:best_idx])
                self._buf = self._buf[best_idx + best_len :]
                if best_kind == "open" and best_spec is not None:
                    self._active_spec = best_spec
                    self._just_opened = True
                continue

            cands = self._outside_candidates()
            hold = self._hold_len(self._buf, cands)
            emit_len = len(self._buf) - hold
            if emit_len > 0:
                self._emit_content(out, self._buf[:emit_len])
                self._buf = self._buf[emit_len:]
            break

        return out

    def flush(self) -> list[tuple[str, str]]:
        """Flush any remaining buffered characters at end of stream."""
        if not self._buf:
            return []
        out: list[tuple[str, str]] = []
        if self._active_spec is not None:
            self._emit_thinking(out, self._buf)
        else:
            self._emit_content(out, self._buf)
        self._buf = ""
        return out


def split_thinking_text(
    text: str,
    specs: Sequence[ThinkingTagSpec] | None = None,
    custom_tags: Iterable[Sequence[str]] | None = None,
) -> tuple[str, str]:
    """Split a complete response into (thinking_text, visible_content)."""
    parser = AdaptiveThinkingParser(specs=specs, custom_tags=custom_tags)
    thinking: list[str] = []
    content: list[str] = []
    for kind, seg in [*parser.feed(text), *parser.flush()]:
        if kind == "thinking":
            thinking.append(seg)
        else:
            content.append(seg)
    return "".join(thinking), "".join(content)
