"""Per-scrape page actions: the runner's `wait_for_selector`, generalized.

Runs a caller-supplied list of interactions (click a cookie banner away,
scroll lazy content into view, click "load more") on the rendered page
AFTER `wait_for_selector` and BEFORE the html read, so extraction,
markdown, screenshots and `final_url` all see the post-action page.

Deliberately the same shape as the login DSL (src/sessions/models.py):
plain dicts in (the job spec is read back from Redis as dicts, same as
`warmup`), normalized through `ScrapeAction`, dispatched to public
Playwright input APIs only. No `page.evaluate` — arbitrary JS is a
different security stance than the login runner takes, and this is the
same surface.

Failure semantics (mirrors the `wait_for_selector` precedent in
PlaywrightRunner.fetch):

- A `PWTimeoutError` is soft when the action is `optional` (default:
  "banner that may not exist") and hard otherwise. Playwright retries
  actionability (attached, visible, stable, enabled, receives pointer
  events) until the deadline, so this one class covers both "no such
  element" and "element present but hidden / covered / disabled" — the
  wording says so rather than claiming the selector never appeared.
- Any other `PWError` — malformed selector, an op the element does not
  support (`check` on a non-checkbox, `select_option` on a non-select) —
  is ALWAYS hard: the request can never succeed, so retrying spends the
  rotation budget on it.
- Except when the page itself is gone (closed context or browser, the
  fetch's own teardown): that is not a property of the selector, so it is
  re-raised for the runner to report as what it is.

Every reason string here is fixed wording that contains none of the
needles `looks_like_proxy_failure` scans for (timeout, proxy, dns, ...),
so an action failure is never classified as a transport fault and never
rotates an exit.
"""
from __future__ import annotations

import logging
from typing import Any

from playwright.async_api import Error as PWError
from playwright.async_api import TimeoutError as PWTimeoutError
from pydantic import ValidationError

from src.schemas import ScrapeAction

log = logging.getLogger(__name__)

DEFAULT_ACTION_TIMEOUT_MS = 5_000
DEFAULT_SCROLL_STEPS = 3
SCROLL_STEP_PX = 800
SCROLL_DWELL_MS = 150


class ActionFailure(Exception):
    """A required action could not run. `str(exc)` is the caller-visible
    error: `action_failed[<index>] <op>: <reason>`."""

    def __init__(self, index: int, op: str, reason: str) -> None:
        self.index = index
        self.op = op
        self.reason = reason
        super().__init__(f"action_failed[{index}] {op}: {reason}")


def _timeout_ms(action: ScrapeAction) -> int:
    return action.timeout_ms or DEFAULT_ACTION_TIMEOUT_MS


def _scroll_steps(action: ScrapeAction) -> int:
    return action.count or DEFAULT_SCROLL_STEPS


def _scroll_dwell_ms(action: ScrapeAction) -> int:
    return SCROLL_DWELL_MS if action.ms is None else action.ms


def worst_case_ms(action: ScrapeAction) -> int:
    """The longest `_run_one` can spend on this action, in ms.

    Built from the same helpers the executor runs on, so the attempt
    budget (src/queue/scrape_runner.py) cannot drift from what executes.
    """
    if action.op == "wait_for_timeout":
        return action.ms or 0
    if action.op == "scroll" and action.selector is None:
        return _scroll_steps(action) * _scroll_dwell_ms(action)
    # Every selector op — scroll-into-view included — is bounded by its
    # per-action deadline.
    return _timeout_ms(action)


def actions_budget_ms(actions: list[dict[str, Any]] | None) -> int:
    """Worst-case wall time the whole list can add to an attempt, in ms."""
    total = 0
    for raw in actions or ():
        try:
            action = ScrapeAction.model_validate(raw)
        except ValidationError:
            # `run_actions` stops at the first entry that no longer
            # validates, so nothing from here on can cost anything.
            break
        total += worst_case_ms(action)
    return total


async def _run_one(page: Any, action: ScrapeAction, index: int) -> str | None:
    """Dispatch one action. Returns a warning string when the action was
    skipped (optional miss), None when it ran; raises ActionFailure when
    it must fail the scrape.

    Required fields are guaranteed by `ScrapeAction`'s per-op validator,
    so the dispatch reads them directly.
    """
    timeout = _timeout_ms(action)
    op = action.op
    selector = action.selector
    try:
        if op == "click":
            await page.click(selector, timeout=timeout)
        elif op == "fill":
            await page.fill(selector, action.value, timeout=timeout)
        elif op == "type_text":
            await page.type(selector, action.value, timeout=timeout)
        elif op == "press_key":
            await page.press(selector, action.key, timeout=timeout)
        elif op == "hover":
            await page.hover(selector, timeout=timeout)
        elif op == "check":
            await page.check(selector, timeout=timeout)
        elif op == "select_option":
            await page.select_option(selector, action.value, timeout=timeout)
        elif op == "wait_for_selector":
            await page.wait_for_selector(selector, timeout=timeout)
        elif op == "wait_for_timeout":
            await page.wait_for_timeout(action.ms or 0)
        elif op == "scroll":
            if selector is not None:
                # `.first`: a bare locator is strict and raises on several
                # matches, while every page.* op above acts on the first —
                # one selector must not mean two things across ops.
                await page.locator(selector).first.scroll_into_view_if_needed(
                    timeout=timeout
                )
            else:
                dwell = _scroll_dwell_ms(action)
                for _ in range(_scroll_steps(action)):
                    await page.mouse.wheel(0, SCROLL_STEP_PX)
                    await page.wait_for_timeout(dwell)
        else:  # pragma: no cover - ScrapeActionOp is a closed Literal
            raise ActionFailure(index, op, "unknown op")
    except PWTimeoutError:
        # Fixed wording, no needles: `looks_like_proxy_failure` must not
        # read a missed banner as a burned exit.
        reason = f"selector not found or not actionable within {timeout}ms"
        if action.optional:
            return f"action_skipped[{index}] {op}: {reason}"
        raise ActionFailure(index, op, reason) from None
    except PWError:
        if page.is_closed():
            # The page went away under us — teardown or a dead browser, not
            # the selector. Wrapping it would misdiagnose it as the caller's
            # mistake and end the retries on a fault that is not theirs.
            raise
        # Malformed selector / op the element does not support: hard even
        # when optional — the request can never succeed, so retrying
        # spends proxies on it.
        raise ActionFailure(
            index, op, "invalid selector or element does not support this op"
        ) from None
    return None


async def run_actions(page: Any, actions: list[dict[str, Any]]) -> list[str]:
    """Run every action in order; return the soft-failure warnings.

    Raises ActionFailure on the first hard failure; the raw Playwright
    text never enters the message (it can carry the page's own URL, which
    `error` must not — same rule as `summarise_error`).
    """
    warnings: list[str] = []
    for index, raw in enumerate(actions):
        try:
            action = ScrapeAction.model_validate(raw)
        except ValidationError as exc:
            # The request validated at ingress; dicts that no longer do are
            # drift between the API schema and the Redis copy of the spec.
            op = raw.get("op", "?") if isinstance(raw, dict) else "?"
            log.warning("scrape action %d failed validation: %s", index, exc)
            raise ActionFailure(
                index, str(op), "action no longer validates against the schema"
            ) from exc
        warning = await _run_one(page, action, index)
        if warning is not None:
            warnings.append(warning)
    return warnings
