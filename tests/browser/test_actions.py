"""Per-scrape page actions: dispatch, soft/hard semantics, runner wiring.

The soft/hard split mirrors the `wait_for_selector` precedent (see
tests/browser/test_selector_timeout_classification.py): a deadline is
soft when the action is optional, everything else is hard. On top of
that, every failure string here must stay needle-free —
`looks_like_proxy_failure` must never classify a missed banner as a
burned exit, or an unreachable selector would rotate proxies forever.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, Mock, patch

import pytest
from playwright.async_api import Error as PWError
from playwright.async_api import TimeoutError as PWTimeoutError

from src.browser.actions import (
    ActionFailure,
    run_actions,
)
from src.browser.camoufox_runner import CamoufoxRunner
from src.browser.runner import SELECTOR_MISS_PREFIX, PlaywrightRunner
from src.queue.scrape_runner import looks_like_proxy_failure, should_rotate_for

URL = "https://example.com/"

# The double must be the class Playwright actually raises, so an
# over-broad `except PWError` in the executor cannot launder a deadline
# into the hard arm — the same trap the selector-timeout tests guard.
_TIMEOUT = PWTimeoutError


def _page(**overrides):
    page = AsyncMock()
    page.url = URL
    # Real Playwright locator() is sync; AsyncMock would make it a
    # coroutine and the scroll-with-selector path would explode on the
    # double rather than in the code under test.
    page.locator = Mock(return_value=AsyncMock())
    # Also sync in Playwright; an AsyncMock coroutine would be truthy and
    # route every PWError down the page-closed arm.
    page.is_closed = Mock(return_value=False)
    for name, value in overrides.items():
        setattr(page, name, value)
    return page


class TestDispatch:
    @pytest.mark.asyncio
    async def test_every_op_reaches_the_right_playwright_call(self):
        page = _page()
        warnings = await run_actions(page, [
            {"op": "click", "selector": "#a"},
            {"op": "fill", "selector": "#b", "value": "query"},
            {"op": "type_text", "selector": "#c", "value": "keys"},
            {"op": "press_key", "selector": "#d", "key": "Enter"},
            {"op": "hover", "selector": "#e"},
            {"op": "check", "selector": "#f"},
            {"op": "select_option", "selector": "#g", "value": "opt1"},
            {"op": "wait_for_selector", "selector": "#h"},
            {"op": "wait_for_timeout", "ms": 250},
            {"op": "scroll", "count": 2},
        ])
        assert warnings == []
        page.click.assert_awaited_once_with("#a", timeout=5000)
        page.fill.assert_awaited_once_with("#b", "query", timeout=5000)
        page.type.assert_awaited_once_with("#c", "keys", timeout=5000)
        page.press.assert_awaited_once_with("#d", "Enter", timeout=5000)
        page.hover.assert_awaited_once_with("#e", timeout=5000)
        page.check.assert_awaited_once_with("#f", timeout=5000)
        page.select_option.assert_awaited_once_with("#g", "opt1", timeout=5000)
        page.wait_for_selector.assert_awaited_once_with("#h", timeout=5000)
        page.wait_for_timeout.assert_any_call(250)
        assert page.mouse.wheel.await_count == 2
        page.mouse.wheel.assert_any_call(0, 800)

    @pytest.mark.asyncio
    async def test_explicit_timeout_ms_is_what_the_call_gets(self):
        page = _page()
        await run_actions(
            page, [{"op": "click", "selector": "#a", "timeout_ms": 1500}],
        )
        page.click.assert_awaited_once_with("#a", timeout=1500)

    @pytest.mark.asyncio
    async def test_scroll_defaults_to_three_wheel_steps(self):
        page = _page()
        await run_actions(page, [{"op": "scroll"}])
        assert page.mouse.wheel.await_count == 3
        # default dwell between steps
        page.wait_for_timeout.assert_any_call(150)

    @pytest.mark.asyncio
    async def test_scroll_with_selector_uses_scroll_into_view(self):
        page = _page()
        await run_actions(page, [{"op": "scroll", "selector": "#list"}])
        page.locator.assert_called_once_with("#list")
        # `.first`, so several matches act on the first like every page.* op
        # instead of raising a strict-mode violation.
        page.locator.return_value.first.scroll_into_view_if_needed\
            .assert_awaited_once_with(timeout=5000)


class TestSoftAndHardFailures:
    @pytest.mark.asyncio
    async def test_optional_deadline_is_a_warning_and_the_rest_still_runs(self):
        page = _page()
        page.click = AsyncMock(side_effect=_TIMEOUT("Page.click: Timeout"))
        warnings = await run_actions(page, [
            {"op": "click", "selector": "#banner", "timeout_ms": 1000},
            {"op": "hover", "selector": "#x"},
        ])
        assert warnings == [
            "action_skipped[0] click: selector not found or not actionable within 1000ms"
        ]
        page.hover.assert_awaited_once_with("#x", timeout=5000)

    @pytest.mark.asyncio
    async def test_required_deadline_fails_hard(self):
        page = _page()
        page.click = AsyncMock(side_effect=_TIMEOUT("Page.click: Timeout"))
        with pytest.raises(ActionFailure) as excinfo:
            await run_actions(
                page, [{"op": "click", "selector": "#load-more", "optional": False}],
            )
        assert str(excinfo.value) == (
            "action_failed[0] click: selector not found or not actionable within 5000ms"
        )

    @pytest.mark.asyncio
    async def test_non_deadline_error_fails_hard_even_when_optional(self):
        page = _page()
        page.click = AsyncMock(side_effect=PWError("Unknown engine"))
        with pytest.raises(ActionFailure) as excinfo:
            await run_actions(page, [{"op": "click", "selector": "#<<<"}])
        assert str(excinfo.value) == (
            "action_failed[0] click: invalid selector or element does not support this op"
        )

    @pytest.mark.asyncio
    async def test_a_closed_page_is_not_reported_as_the_callers_selector(self):
        """Teardown or a dead browser surfaces as a PWError too; wrapping it
        would blame the selector and end the retries on a fault that is not
        the caller's."""
        page = _page()
        page.click = AsyncMock(side_effect=PWError("Target page, context or browser has been closed"))
        page.is_closed = Mock(return_value=True)
        with pytest.raises(PWError) as excinfo:
            await run_actions(page, [{"op": "click", "selector": "#a"}])
        assert not isinstance(excinfo.value, ActionFailure)

    @pytest.mark.asyncio
    async def test_schema_drift_fails_hard(self):
        """The job spec comes back from Redis as dicts; one that no longer
        validates is drift, not a soft miss."""
        page = _page()
        with pytest.raises(ActionFailure) as excinfo:
            await run_actions(page, [{"op": "goto", "url": "https://x/"}])
        assert str(excinfo.value).startswith(
            "action_failed[0] goto: action no longer validates"
        )

    @pytest.mark.asyncio
    async def test_every_failure_string_is_needle_free(self):
        """`looks_like_proxy_failure` must not read an action failure as a
        transport fault, or a missing banner rotates exits to exhaustion."""
        messages = [
            "action_failed[0] click: selector not found or not actionable within 5000ms",
            "action_failed[0] click: invalid selector or element does not support this op",
            "action_failed[0] goto: action no longer validates against the schema",
            "action_skipped[0] click: selector not found or not actionable within 5000ms",
        ]
        for message in messages:
            assert looks_like_proxy_failure(None, message) is False, message


class _FetchResultStub:
    """The slice of FetchResult `should_rotate_for` reads."""

    def __init__(self, error: str):
        self.blocked = False
        self.status_code = None
        self.error = error


class TestRunnerIntegration:
    """The wiring in PlaywrightRunner.fetch / CamoufoxRunner.fetch."""

    @staticmethod
    def _rendered_page() -> AsyncMock:
        page = AsyncMock()
        page.goto = AsyncMock(
            return_value=Mock(status=200, request=Mock(redirected_from=None))
        )
        page.content = AsyncMock(return_value="<html><body>ok</body></html>")
        page.url = URL
        page.evaluate = AsyncMock(return_value={
            "ua": "ua", "locale": "en", "tz": "UTC", "al": "en",
        })
        return page

    @staticmethod
    async def _playwright_fetch(page, **overrides):
        runner = PlaywrightRunner(headless=True, block_assets=False, timeout_ms=30000)
        runner._browser = AsyncMock()
        context = AsyncMock()
        context.new_page = AsyncMock(return_value=page)
        kwargs = dict(
            url=URL, device="desktop", proxy=None, headers=None,
            wait_until="domcontentloaded", wait_for_selector=None,
            timeout_ms=30000, screenshot=False,
        )
        kwargs.update(overrides)
        with patch.object(runner, "_new_context", return_value=context):
            return await runner.fetch(**kwargs)

    @pytest.mark.asyncio
    async def test_soft_warnings_reach_fetch_result(self):
        page = self._rendered_page()
        page.click = AsyncMock(side_effect=_TIMEOUT("Page.click: Timeout"))
        result = await self._playwright_fetch(
            page,
            actions=[{"op": "click", "selector": "#banner"}],
        )
        assert result.ok, result.error
        assert result.action_warnings == [
            "action_skipped[0] click: selector not found or not actionable within 5000ms"
        ]

    @pytest.mark.asyncio
    async def test_successful_actions_leave_no_warnings(self):
        page = self._rendered_page()
        result = await self._playwright_fetch(
            page,
            actions=[{"op": "hover", "selector": "#x"}],
        )
        assert result.ok, result.error
        assert result.action_warnings == []

    @pytest.mark.asyncio
    async def test_hard_failure_returns_not_ok_without_rotating(self):
        page = self._rendered_page()
        page.click = AsyncMock(side_effect=_TIMEOUT("Page.click: Timeout"))
        result = await self._playwright_fetch(
            page,
            actions=[{"op": "click", "selector": "#gone", "optional": False}],
        )
        assert result.ok is False
        assert (result.error or "").startswith("action_failed[0] click:")
        assert result.html == ""
        assert should_rotate_for(result) is False

    @pytest.mark.asyncio
    async def test_a_required_action_on_a_blocked_page_reports_the_block(self):
        """The action failed BECAUSE the target served a block; reporting
        `action_failed` instead would end the retries on a burned exit."""
        page = self._rendered_page()
        page.goto = AsyncMock(
            return_value=Mock(status=403, request=Mock(redirected_from=None))
        )
        page.click = AsyncMock(side_effect=_TIMEOUT("Page.click: Timeout"))
        result = await self._playwright_fetch(
            page,
            actions=[{"op": "click", "selector": "#load-more", "optional": False}],
        )
        assert result.ok is False
        assert result.blocked is True
        assert not (result.error or "").startswith("action_failed")
        assert should_rotate_for(result) is True

    @pytest.mark.asyncio
    async def test_a_selector_miss_skips_the_actions(self):
        """The page never grew the selector, so it is not the page the
        actions were written for: running them only burns their budgets
        and could replace the rotatable selector miss with a terminal
        action failure."""
        page = self._rendered_page()
        page.wait_for_selector = AsyncMock(side_effect=_TIMEOUT("Timeout"))
        result = await self._playwright_fetch(
            page,
            wait_for_selector="#results",
            actions=[{"op": "click", "selector": "#load-more", "optional": False}],
        )
        page.click.assert_not_awaited()
        assert (result.error or "").startswith(SELECTOR_MISS_PREFIX)
        assert should_rotate_for(result) is True

    @staticmethod
    async def _camoufox_fetch(page, actions):
        browser = AsyncMock()
        browser.new_page = AsyncMock(return_value=page)
        acm = Mock()
        acm.__aenter__ = AsyncMock(return_value=browser)
        acm.__aexit__ = AsyncMock(return_value=False)
        with patch(
            "src.browser.camoufox_runner.AsyncCamoufox", return_value=acm
        ):
            return await CamoufoxRunner(timeout_ms=30000).fetch(
                url=URL, device="desktop", proxy=None, headers=None,
                wait_until="domcontentloaded", wait_for_selector=None,
                timeout_ms=30000, screenshot=False,
                actions=actions,
            )

    @pytest.mark.asyncio
    async def test_camoufox_path_carries_action_warnings(self):
        page = self._rendered_page()
        page.click = AsyncMock(side_effect=_TIMEOUT("Page.click: Timeout"))
        result = await self._camoufox_fetch(
            page, [{"op": "click", "selector": "#banner"}],
        )
        assert result.ok, result.error
        assert result.action_warnings == [
            "action_skipped[0] click: selector not found or not actionable within 5000ms"
        ]

    @pytest.mark.asyncio
    async def test_camoufox_hard_failure_on_a_clean_page(self):
        page = self._rendered_page()
        page.click = AsyncMock(side_effect=_TIMEOUT("Page.click: Timeout"))
        result = await self._camoufox_fetch(
            page, [{"op": "click", "selector": "#gone", "optional": False}],
        )
        assert result.ok is False
        assert (result.error or "").startswith("action_failed[0] click:")
        assert result.html == ""

    @pytest.mark.asyncio
    async def test_camoufox_required_action_on_a_blocked_page_reports_the_block(self):
        page = self._rendered_page()
        page.goto = AsyncMock(
            return_value=Mock(status=403, request=Mock(redirected_from=None))
        )
        page.click = AsyncMock(side_effect=_TIMEOUT("Page.click: Timeout"))
        result = await self._camoufox_fetch(
            page, [{"op": "click", "selector": "#load-more", "optional": False}],
        )
        assert result.blocked is True
        assert should_rotate_for(result) is True

    def test_stub_rotation_contract(self):
        """Documented for the integration tests above: the error strings the
        executor produces never rotate an exit."""
        assert should_rotate_for(
            _FetchResultStub("action_failed[0] click: selector not found or not actionable within 5000ms")
        ) is False
