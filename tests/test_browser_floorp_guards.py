"""Regression tests for Floorp window focus authorization, BROWSER_UNAVAILABLE fallback hint, and goal substitution."""

from __future__ import annotations

import pytest

from zelyr.agents.actuator_arbiter import ActuatorArbiter
from zelyr.agents.completion_guard import (
    apply_goal_substitution_guard,
    is_external_message_delivery_prompt,
)
from zelyr.engine.error_classifier import classify_tool_error


class TestWindowFocusAuthorization:
    def test_explicit_floorp_window_prompt_allows_focus(self) -> None:
        prompt = 'then send "zelyr is working normally (at least it should)" to gemini on my floorp window'
        res_floorp = ActuatorArbiter.check_desktop_intent_guard(
            "manage_desktop_window",
            {"action": "focus", "target": "floorp"},
            user_prompt=prompt,
        )
        assert res_floorp is None

        res_gemini = ActuatorArbiter.check_desktop_intent_guard(
            "manage_desktop_window",
            {"action": "focus", "target": "gemini"},
            user_prompt=prompt,
        )
        assert res_gemini is None

    def test_unrelated_window_focus_still_blocked(self) -> None:
        res = ActuatorArbiter.check_desktop_intent_guard(
            "manage_desktop_window",
            {"action": "focus", "target": "Zen Browser"},
            user_prompt="Summarize README.md and check pytest",
        )
        assert res is not None
        assert res[0] == "unrequested_window_focus"


class TestBrowserUnavailableFallbackHint:
    def test_tier3_available_mentions_floorp_and_gui_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ZELYR_USE_SPOTLESS_ARMS", raising=False)
        monkeypatch.setattr("shutil.which", lambda exe: "/usr/bin/ydotool" if exe == "ydotool" else None)
        cls = classify_tool_error(
            "interact_with_browser",
            error="No browser extension connected",
            error_type="BROWSER_UNAVAILABLE",
        )
        assert cls.error_type == "BROWSER_UNAVAILABLE"
        assert "Floorp" in cls.remedy_hint
        assert "41144" in cls.remedy_hint
        assert "Tier 3 fallback" in cls.remedy_hint
        assert "desktop_control" in cls.allowed_actions

    def test_no_tier3_available_forbids_notification_workaround(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ZELYR_USE_SPOTLESS_ARMS", raising=False)
        monkeypatch.setattr("shutil.which", lambda _exe: None)
        cls = classify_tool_error(
            "interact_with_browser",
            error="No browser extension connected",
            error_type="BROWSER_UNAVAILABLE",
        )
        assert "stop and report the blocker plainly" in cls.remedy_hint
        assert "send_desktop_notification" in cls.remedy_hint


class TestGoalSubstitutionGuard:
    def test_notification_after_browser_unavailable_does_not_claim_success(self) -> None:
        prompt = 'then send "zelyr is working normally (at least it should)" to gemini on my floorp window'
        assert is_external_message_delivery_prompt(prompt) is True

        tool_calls = [
            {
                "name": "interact_with_browser",
                "status": "error",
                "error_type": "BROWSER_UNAVAILABLE",
                "error": "No browser extension connected",
            },
            {
                "name": "send_desktop_notification",
                "status": "ok",
                "success": True,
            },
        ]
        updated, triggered = apply_goal_substitution_guard(
            prompt,
            "Done! I sent your message to Gemini.",
            tool_calls,
        )
        assert triggered is True
        assert "incomplete" in updated.lower()
        assert "BROWSER_UNAVAILABLE" in updated
        assert "send_desktop_notification" in updated

    def test_real_delivery_tool_success_allows_completion(self) -> None:
        prompt = 'send "hi" to gemini on my floorp window'
        tool_calls = [
            {"name": "interact_with_browser", "status": "ok", "success": True},
        ]
        updated, triggered = apply_goal_substitution_guard(prompt, "Sent!", tool_calls)
        assert triggered is False
        assert updated == "Sent!"
