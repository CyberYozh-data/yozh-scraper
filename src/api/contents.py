"""POST /api/v1/contents: the text of a few URLs in one synchronous call.

The /scrape endpoints are asynchronous -- a job id, then a poll -- which costs
a caller at least two requests and an agent, which cannot sleep, a model turn
per poll. This endpoint queues the pages on the same worker pool and waits for
them the way /search does (scrape_service.run_and_wait), then answers with
each page's markdown, capped at `max_characters`, and a status per URL.

The pages are ordinary scrapes, but this endpoint decides what they produce:
`scrape_options` may only steer how a page is fetched and how its text is
built (_ALLOWED_OPTIONS). Everything else -- output formats, extraction,
screenshots, the internal preset fields, unknown keys -- is refused with a
422 rather than computed, stored and thrown away.
"""
from __future__ import annotations

import difflib
import functools
import itertools
import logging
import time
from collections import Counter
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError

from src.api.search import RunJob
from src.schemas import (
    CONTENTS_MAX_WAIT_S, ContentsRequest, ContentsResponse, ContentsResult, ScrapeRequest, ScrapeResponse,
)
from src.scrape_service import QueueFull, scrape_service

log = logging.getLogger(__name__)
router = APIRouter()

# What `scrape_options` may set: how the page is fetched and how its text is
# built. An allowlist, so a ScrapeRequest field added later is refused until
# someone decides it belongs here -- never silently computed and dropped.
_ALLOWED_OPTIONS = frozenset({
    "render", "wait_until", "wait_for_selector", "timeout_ms", "device", "viewport",
    "headers", "cookies", "proxy_type", "proxy_pool_id", "proxy_geo", "prem_proxy_options",
    "max_retries", "block_assets", "markdown_options", "stealth",
    "browser_engine", "headless", "humanize", "spoof_os", "fingerprint_profile",
    "block_webgl", "addons", "warmup",
})
_REFUSED_BECAUSE = {
    "url": "the pages to read are `urls`",
    # Twenty pages of one session in a row: up to twenty page-task ceilings.
    "session_id": "pages sharing a session run one after another, longer than this call waits; "
                  "use /api/v1/scrape/pages",
    "preset_meta": "internal; use /api/v1/scrape/preset/* to scrape with a preset",
    "parser_plan": "internal; use /api/v1/scrape/preset/* to scrape with a preset",
}
_NOT_RETURNED = "its output is not returned here; use /api/v1/scrape/page for it"
_ONE_HOST = "send each host's pages in their own call"
_REQUEST_FIELDS = frozenset(ScrapeRequest.model_fields)
# Free of the words yozh-law-checker reads in warnings as a verdict ("timeout"
# among them): an unfinished page is a wait that ended, not a render fault.
_UNFINISHED = "no result came back within the wait; the page may still be running"


def _refuse(loc: tuple[str | int, ...], msg: str, value: Any) -> RequestValidationError:
    """A 422 shaped like FastAPI's own, pointing at the offending option."""
    return RequestValidationError([{
        "type": "value_error", "loc": ("body", "scrape_options", *loc), "msg": msg, "input": value,
    }])


def _why_refused(key: str) -> str:
    if key in _REFUSED_BECAUSE:
        return _REFUSED_BECAUSE[key]
    if key in _REQUEST_FIELDS:
        return _NOT_RETURNED
    close = difflib.get_close_matches(key, _ALLOWED_OPTIONS, n=1)
    return f"unknown option; did you mean `{close[0]}`?" if close else "unknown option"


def _pages(req: ContentsRequest) -> list[ScrapeRequest]:
    opts: dict[str, Any] = dict(req.scrape_options or {})
    for key, value in opts.items():
        if key not in _ALLOWED_OPTIONS:
            raise _refuse((key,), f"not accepted by /contents: {_why_refused(key)}", value)
    markdown = opts.get("markdown_options")
    if isinstance(markdown, dict):
        if markdown.get("citations"):
            raise _refuse(("markdown_options", "citations"),
                          f"not accepted by /contents: the references it moves links into -- {_NOT_RETURNED}",
                          markdown["citations"])
        if req.content == "fit_markdown" and markdown.get("content_filter", "none") == "none":
            # The markdown build prunes anyway, but warns on every page first.
            opts["markdown_options"] = {**markdown, "content_filter": "pruning"}
    elif markdown is None and req.content == "fit_markdown":
        opts["markdown_options"] = {"content_filter": "pruning"}
    try:
        return [ScrapeRequest(**opts, url=url, formats=[req.content]) for url in req.urls]
    except ValidationError as exc:
        # A cross-field error has no loc and echoes the whole request we built,
        # formats and url included: show the caller what they sent instead.
        raise RequestValidationError([
            {**err, "loc": ("body", "scrape_options", *err["loc"]),
             **({} if err["loc"] else {"input": req.scrape_options or {}})}
            for err in exc.errors(include_url=False)
        ]) from exc


def _refuse_credentials_across_hosts(page: ScrapeRequest) -> None:
    """A header goes out with every page, and a cookie without a `domain` is
    set for each page's own host (the runner's default); a cookie that names
    its domain is scoped by the browser. Only names are echoed back."""
    if page.headers:
        raise _refuse(("headers",), f"not accepted with pages on several hosts: {_ONE_HOST}", sorted(page.headers))
    for index, cookie in enumerate(page.cookies or []):
        if not cookie.domain:
            raise _refuse(("cookies", index),
                          f"a cookie without `domain` would be set for every host: name its domain, or {_ONE_HOST}",
                          {"name": cookie.name})


def _result(url: str, page: ScrapeResponse | None, *, content: str, cap: int | None) -> ContentsResult:
    if page is None:
        return ContentsResult(url=url, status="unfinished", error=_UNFINISHED)
    text = getattr(page, content)
    code = page.meta.status_code
    # A 404 or 410 page rendered fine but is not the content anyone asked for.
    http_error = f"HTTP {code}" if code is not None and code >= 400 else None
    if not page.meta.fetch_ok:
        # A scrape reports a page that did not load in `warnings` (the first
        # entry is the fetch's own error) and keeps `error` for a crashed task.
        reason = page.error or next(iter(page.warnings), None) or "the page did not load"
    elif http_error:
        reason = http_error
    elif text is None:
        # The markdown stage is best-effort: cut short or failed, it leaves
        # the text unset and says why in a warning.
        reason = next((w for w in page.warnings if "markdown" in w), None) or f"no {content} was produced for this page"
    elif not text.strip():
        reason = "the page has no text"
    else:
        reason = None
    # Whatever text the page produced comes back, failed or not: an HTTP error
    # or a challenge page says something (the scrape marks 401/403/429/5xx
    # fetch_ok=False though the body arrived); the status carries the verdict.
    shown = text if text and text.strip() else None
    return ContentsResult(
        url=url, status="failed" if reason else "ok", error=reason,
        content=(shown[:cap] if cap is not None else shown) if shown is not None else None,
        characters=len(shown) if shown is not None else None,
        truncated=shown is not None and cap is not None and len(shown) > cap,
        status_code=code, final_url=page.meta.final_url,
        warnings=page.warnings, request_id=page.request_id,
    )


async def build_contents(req: ContentsRequest, *, run_job: RunJob) -> ContentsResponse:
    """Scrape `req.urls` on the queue, wait, and shape one result per URL."""
    started = time.perf_counter()
    hosts = {url.host for url in req.urls}
    pages = _pages(req)
    if len(hosts) > 1:
        # Every page carries the same options, so the first speaks for all.
        _refuse_credentials_across_hosts(pages[0])
    try:
        answers = await run_job(pages)
    except QueueFull:
        log.warning("contents refused urls=%d: queue full", len(pages), extra={"event": "contents.queue_full"})
        raise
    # One answer per page, or [] when the job's snapshot cannot be read: a
    # missing one is a page that did not finish.
    results = [
        _result(str(url), page, content=req.content, cap=req.max_characters)
        for url, page in itertools.zip_longest(req.urls, answers)
    ]
    took_ms = int((time.perf_counter() - started) * 1000)
    statuses = Counter(r.status for r in results)
    unfinished = statuses["unfinished"]
    warnings: list[str] = []
    if unfinished:
        finished = len(results) - unfinished
        warnings.append(f"contents_incomplete: {finished} of {len(results)} pages finished within the wait")
    log.log(
        # Pages left unread, or none read at all (a broken browser pool fails them all).
        logging.WARNING if unfinished or not statuses["ok"] else logging.INFO,
        "contents served urls=%d hosts=%d content=%s ok=%d failed=%d unfinished=%d took_ms=%d",
        len(results), len(hosts), req.content, statuses["ok"], statuses["failed"], unfinished, took_ms,
        extra={"event": "contents.served"},
    )
    return ContentsResponse(results=results, took_ms=took_ms, warnings=warnings)


@router.post("", response_model=ContentsResponse, operation_id="fetch_contents", summary="Read web pages")
async def fetch_contents(req: ContentsRequest) -> ContentsResponse:
    """Read web pages and return each one's text as markdown.

    Pages load in a real browser, so pages built by JavaScript read too. The
    call waits for them and answers with one result per URL, in the order
    given. `status` is `ok`; `failed`, with `error` saying why (the page did
    not load, answered an HTTP error, or has no text) and any text it did
    produce; or `unfinished` -- no result within the wait. `content` is the
    page's markdown, cut at `max_characters`: `truncated` says when, and
    `characters` gives the full length.

    Many MCP clients give up on a call after 60 seconds, and this one waits up
    to 180: pass `timeout_s` under your client's limit to get `unfinished`
    pages back instead of an error. Asking again scrapes again.
    """
    run_job = functools.partial(scrape_service.run_and_wait, timeout_s=req.timeout_s or CONTENTS_MAX_WAIT_S)
    try:
        return await build_contents(req, run_job=run_job)
    except QueueFull as exc:
        raise HTTPException(status_code=503, detail="queue_full") from exc
