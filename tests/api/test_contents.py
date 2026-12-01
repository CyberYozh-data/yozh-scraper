"""POST /api/v1/contents: the text of a few URLs in one synchronous call."""
from __future__ import annotations

import pytest
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient

from src.api import contents as contents_mod
from src.api.contents import build_contents
from src.app import create_app
from src.schemas import CONTENTS_MAX_URLS, CONTENTS_MAX_WAIT_S, ContentsRequest, ScrapeMeta, ScrapeResponse
from src.scrape_service import QueueFull
from src.settings import Settings
from tests.yozh_markers import YOZH_WARNING_MARKERS

ONE = "https://a.example/one"
TWO = "https://b.example/two"


def _page(url=ONE, *, markdown="", fit_markdown=None, ok=True, status=200, error=None, warnings=None, request_id="req_1"):
    return ScrapeResponse(
        request_id=request_id, took_ms=12,
        meta=ScrapeMeta(url=url, final_url=url + "#final", status_code=status, device="desktop",
                        proxy_type="none", fetch_ok=ok),
        markdown=markdown, fit_markdown=fit_markdown, error=error, warnings=warnings or [],
    )


class _Runner:
    """Fake run_job: answers from a script and records the pages it was given."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.pages = None

    async def __call__(self, pages):
        self.pages = pages
        return self.answers


async def _read(answers, **req):
    run = _Runner(*answers)
    res = await build_contents(ContentsRequest(**{"urls": [ONE], **req}), run_job=run)
    return res, run


async def _read_one(page, **req):
    res, _ = await _read([page], **req)
    return res.results[0]


def _refused_at(exc_info, *loc):
    errors = exc_info.value.errors()
    assert [tuple(e["loc"]) for e in errors][:1] == [("body", "scrape_options", *loc)], errors
    return errors[0]["msg"]



class TestResults:
    pytestmark = pytest.mark.asyncio

    async def test_each_url_comes_back_in_order_with_its_markdown_and_status(self):
        res, run = await _read([_page(ONE, markdown="# One"), _page(TWO, markdown="# Two", request_id="req_2")],
                               urls=[ONE, TWO])
        assert [(r.url, r.content, r.status, r.request_id) for r in res.results] == [
            (ONE, "# One", "ok", "req_1"), (TWO, "# Two", "ok", "req_2")]
        assert res.results[0].status_code == 200 and res.results[0].final_url == ONE + "#final"
        assert all(p.formats == ["markdown"] for p in run.pages), "markdown without the caller saying so"

    async def test_fit_markdown_can_be_asked_for_instead_and_prunes_without_a_warning(self):
        res, run = await _read([_page(markdown="# long", fit_markdown="# fit")], content="fit_markdown")
        assert res.results[0].content == "# fit"
        assert run.pages[0].formats == ["fit_markdown"]
        assert run.pages[0].markdown_options.content_filter == "pruning", (
            "unset, the markdown build warns 'using pruning' on every page"
        )

    async def test_markdown_options_without_a_filter_still_get_pruning_for_fit(self):
        _, run = await _read([_page(fit_markdown="# fit")], content="fit_markdown",
                             scrape_options={"markdown_options": {"only_main_content": True}})
        options = run.pages[0].markdown_options
        assert options.content_filter == "pruning" and options.only_main_content is True

    async def test_a_chosen_content_filter_is_left_alone(self):
        _, run = await _read([_page(fit_markdown="# fit")], content="fit_markdown",
                             scrape_options={"markdown_options": {"content_filter": "llm", "only_main_content": True}})
        options = run.pages[0].markdown_options
        assert options.content_filter == "llm" and options.only_main_content is True

    @pytest.mark.parametrize("length, cap, content_len, truncated", [
        (50, 20, 20, True), (20, 20, 20, False), (21, 20, 20, True), (50, None, 50, False),
    ])
    async def test_the_cap_cuts_only_what_is_over_it_and_says_so(self, length, cap, content_len, truncated):
        page = await _read_one(_page(markdown="x" * length), max_characters=cap)
        assert (len(page.content), page.truncated, page.characters) == (content_len, truncated, length)

    async def test_a_page_the_wait_gave_up_on_is_unfinished_not_empty(self):
        res, _ = await _read([_page(markdown="# One"), None], urls=[ONE, TWO])
        second = res.results[1]
        assert second.status == "unfinished" and second.content is None and second.error
        assert res.warnings == ["contents_incomplete: 1 of 2 pages finished within the wait"]
        for text in [*res.warnings, second.error]:
            assert not [w for w in YOZH_WARNING_MARKERS if w in text.lower()], text

    @pytest.mark.parametrize("answers, level, counts", [
        ([_page(ONE, markdown="# One"), _page(TWO, ok=False, error="boom")], "INFO", "ok=1 failed=1 unfinished=0"),
        ([_page(ONE, markdown="# One"), None], "WARNING", "ok=1 failed=0 unfinished=1"),
        ([_page(ONE, ok=False, error="boom"), _page(TWO, ok=False, error="boom")], "WARNING",
         "ok=0 failed=2 unfinished=0"),
    ], ids=["all-finished", "one-unfinished", "none-read"])
    async def test_every_call_leaves_one_line_in_the_log(self, caplog, answers, level, counts):
        """Review on this PR: only an incomplete result was logged, so nobody
        could tell from the logs whether /contents worked at all."""
        with caplog.at_level("INFO", logger="src.api.contents"):
            await _read(answers, urls=[ONE, TWO])
        [record] = [r for r in caplog.records if r.name == "src.api.contents"]
        assert record.event == "contents.served" and record.levelname == level
        assert f"contents served urls=2 hosts=2 content=markdown {counts}" in record.getMessage()

    async def test_a_full_queue_is_logged_before_it_is_refused(self, caplog):
        async def full(pages):
            raise QueueFull("depth")

        with caplog.at_level("INFO", logger="src.api.contents"), pytest.raises(QueueFull):
            await build_contents(ContentsRequest(urls=[ONE, TWO]), run_job=full)
        [record] = [r for r in caplog.records if r.name == "src.api.contents"]
        assert record.event == "contents.queue_full" and "urls=2" in record.getMessage()

    async def test_a_short_answer_list_marks_the_missing_pages_unfinished(self):
        """run_and_wait answers [] when the job's page specs cannot be read."""
        res, _ = await _read([], urls=[ONE, TWO])
        assert [r.status for r in res.results] == ["unfinished", "unfinished"]


class TestFailures:
    pytestmark = pytest.mark.asyncio

    async def test_a_page_that_did_not_load_names_its_first_warning(self):
        """Seen live: a failed navigation comes back with error=None and the
        reason only in warnings -- a `failed` with no why."""
        page = await _read_one(_page(ok=False, status=None,
                                     warnings=["PlaywrightError: net::ERR_HTTP_RESPONSE_CODE_FAILURE", "other"]))
        assert page.status == "failed" and page.content is None
        assert page.error == "PlaywrightError: net::ERR_HTTP_RESPONSE_CODE_FAILURE"
        assert page.warnings == ["PlaywrightError: net::ERR_HTTP_RESPONSE_CODE_FAILURE", "other"]

    async def test_a_crashed_task_keeps_its_own_error(self):
        page = await _read_one(_page(ok=False, status=None, error="page task exceeded 120s",
                                     warnings=["page task exceeded 120s"]))
        assert page.status == "failed" and page.error == "page task exceeded 120s"

    async def test_an_http_error_page_fails_but_says_what_it_said(self):
        """Review on this PR: a 404 rendered fine and came back `ok`. It is a
        failure now, and the error page's text still comes back."""
        page = await _read_one(_page(markdown="# Not Found", status=404, warnings=["unrelated note"]))
        assert page.status == "failed" and page.error == "HTTP 404" and page.content == "# Not Found"

    @pytest.mark.parametrize("status", [403, 429, 503])
    async def test_an_error_page_the_scrape_marked_failed_still_says_what_it_said(self, status):
        """Codex on this PR: for 401/403/429/5xx the scrape sets fetch_ok=False
        although the body arrived and was converted, and the text was hidden."""
        page = await _read_one(_page(markdown="# Service Unavailable", ok=False, status=status,
                                     warnings=[f"status_code={status}"]))
        assert page.status == "failed" and page.error == f"status_code={status}"
        assert page.content == "# Service Unavailable" and page.characters == len("# Service Unavailable")

    async def test_a_page_whose_markdown_was_never_built_is_not_ok(self):
        """Review on this PR: the markdown stage is best-effort; cut short it
        leaves the text unset, and that read as an empty but fine page."""
        page = await _read_one(_page(markdown=None, warnings=["warmup_failed: net::ERR_TIMED_OUT",
                                                              "markdown rendering skipped: no budget left"]))
        assert page.status == "failed" and page.error == "markdown rendering skipped: no budget left"
        silent = await _read_one(_page(markdown=None))
        assert silent.status == "failed" and silent.error == "no markdown was produced for this page"

    @pytest.mark.parametrize("text", ["", "  \n "])
    async def test_a_page_with_no_text_is_not_ok(self, text):
        """Re-review on this PR: an empty page came back `ok` while the docs
        said a page that produced no text fails."""
        page = await _read_one(_page(markdown=text))
        assert page.status == "failed" and page.error == "the page has no text" and page.content is None

    async def test_an_ok_page_does_not_promote_a_warning_to_an_error(self):
        page = await _read_one(_page(markdown="# x", warnings=["serp_query_mismatch: ..."]))
        assert page.status == "ok" and page.error is None


class TestScrapeOptions:
    pytestmark = pytest.mark.asyncio

    async def test_the_allowed_options_reach_every_page(self):
        _, run = await _read([_page(), _page(TWO)], urls=[ONE, TWO],
                             scrape_options={"device": "mobile", "render": False, "proxy_type": "none",
                                             "markdown_options": {"only_main_content": True}})
        for page in run.pages:
            assert page.device == "mobile" and page.render is False
            assert page.markdown_options.only_main_content is True and page.formats == ["markdown"]

    @pytest.mark.parametrize("key, value, reason", [
        ("formats", ["links"], "use /api/v1/scrape/page"),
        ("raw_html", True, "use /api/v1/scrape/page"),
        ("screenshot", True, "use /api/v1/scrape/page"),
        ("extract", {"fields": {}}, "use /api/v1/scrape/page"),
        ("element_selector", "#x", "use /api/v1/scrape/page"),
        ("resolve_redirects", ["links"], "use /api/v1/scrape/page"),
        ("url", "https://evil.example/", "`urls`"),
        ("session_id", "s1", "use /api/v1/scrape/pages"),
        ("preset_meta", None, "internal"),
        ("parser_plan", {}, "internal"),
        ("not_a_field", 1, "unknown option"),
        ("wait_untl", "load", "did you mean `wait_until`?"),
    ])
    async def test_anything_but_fetching_and_text_options_is_refused_before_queueing(self, key, value, reason):
        """Review on this PR: output options were computed, stored and thrown
        away, and a malformed `formats` crashed the merge with a 500."""
        run = _Runner()
        with pytest.raises(RequestValidationError) as exc:
            await build_contents(ContentsRequest(urls=[ONE], scrape_options={key: value}), run_job=run)
        assert reason in _refused_at(exc, key)
        assert run.pages is None

    async def test_citations_are_refused_the_references_would_be_lost(self):
        with pytest.raises(RequestValidationError) as exc:
            await _read([], scrape_options={"markdown_options": {"citations": True}})
        assert "references" in _refused_at(exc, "markdown_options", "citations")

    @pytest.mark.parametrize("options, loc", [
        ({"device": "legacy_wap"}, ()),  # model validator: legacy_wap needs render false
        ({"markdown_options": 5}, ("markdown_options",)),
        ({"max_retries": "many"}, ("max_retries",)),
    ])
    async def test_an_invalid_option_is_a_422_that_points_at_it(self, options, loc):
        with pytest.raises(RequestValidationError) as exc:
            await _read([], scrape_options=options)
        _refused_at(exc, *loc)

    @pytest.mark.parametrize("options, loc", [
        ({"headers": {"Authorization": "Bearer t"}}, ("headers",)),
        ({"cookies": [{"name": "sid", "value": "1", "domain": "a.example"}, {"name": "x", "value": "2"}]},
         ("cookies", 1)),
        ({"cookies": [{"name": "x", "value": "2", "domain": ""}]}, ("cookies", 0)),
    ], ids=["headers", "cookie-without-domain", "cookie-with-an-empty-domain"])
    async def test_credentials_are_refused_when_they_would_reach_another_host(self, options, loc):
        """Review on this PR: options apply to every page, so one site's
        Authorization header or session cookie went to all the others."""
        run = _Runner()
        with pytest.raises(RequestValidationError) as exc:
            await build_contents(ContentsRequest(urls=[ONE, TWO], scrape_options=options), run_job=run)
        assert "own call" in _refused_at(exc, *loc)
        assert run.pages is None

    async def test_a_malformed_cookie_list_across_hosts_is_a_422_not_a_crash(self):
        """Simplify on this PR: the check read the raw option before it was
        validated, and `cookies: 5` with two hosts raised a TypeError -- a 500."""
        with pytest.raises(RequestValidationError) as exc:
            await _read([], urls=[ONE, TWO], scrape_options={"cookies": 5})
        _refused_at(exc, "cookies")

    @pytest.mark.parametrize("urls, options", [
        ([ONE, "https://a.example/two"], {"headers": {"Authorization": "Bearer t"}}),
        ([ONE, "https://a.example/two"], {"cookies": [{"name": "sid", "value": "1"}]}),
        ([ONE, TWO], {"cookies": [{"name": "sid", "value": "1", "domain": "a.example"}]}),
        ([ONE, TWO], {"headers": {}}),
    ], ids=["headers-one-host", "cookie-one-host", "scoped-cookie-two-hosts", "no-headers-two-hosts"])
    async def test_credentials_that_stay_on_their_host_are_accepted(self, urls, options):
        _, run = await _read([_page(url) for url in urls], urls=urls, scrape_options=options)
        assert len(run.pages) == len(urls)


class TestContentsRequest:
    def test_needs_at_least_one_url(self):
        with pytest.raises(ValueError):
            ContentsRequest(urls=[])

    def test_caps_the_url_count(self):
        ContentsRequest(urls=[f"https://a.example/{i}" for i in range(CONTENTS_MAX_URLS)])
        with pytest.raises(ValueError):
            ContentsRequest(urls=[f"https://a.example/{i}" for i in range(CONTENTS_MAX_URLS + 1)])

    def test_rejects_a_non_http_url(self):
        with pytest.raises(ValueError):
            ContentsRequest(urls=["file:///etc/passwd"])

    def test_waits_no_longer_than_search_does(self):
        """Review on this PR: a 600 s wait widened the window in which a front
        proxy answers 502 while the pages run on for nobody."""
        ContentsRequest(urls=[ONE], timeout_s=CONTENTS_MAX_WAIT_S)
        with pytest.raises(ValueError):
            ContentsRequest(urls=[ONE], timeout_s=CONTENTS_MAX_WAIT_S + 1)

    def test_the_longest_wait_is_the_one_search_waits_as_shipped(self):
        """run_and_wait's default: the page-task ceiling plus 60 s of queue
        slack. If the shipped ceiling moves, this cap must be looked at."""
        assert CONTENTS_MAX_WAIT_S == Settings.model_fields["page_task_timeout_s"].default + 60


class TestRoute:
    @pytest.fixture
    def waits(self, monkeypatch):
        seen = []

        async def run_and_wait(pages, **kw):
            seen.append(kw)
            return [_page(str(p.url), markdown="# hi") for p in pages]

        monkeypatch.setattr(contents_mod.scrape_service, "run_and_wait", run_and_wait)
        return seen

    def test_the_route_waits_on_the_queue_with_the_callers_wait(self, waits):
        with TestClient(create_app()) as client:
            r = client.post("/api/v1/contents", json={"urls": [ONE], "timeout_s": 30})
        assert r.status_code == 200
        body = r.json()
        assert body["results"][0]["content"] == "# hi" and body["results"][0]["status"] == "ok"
        assert isinstance(body["took_ms"], int) and waits == [{"timeout_s": 30}]

    def test_without_a_wait_the_route_waits_the_longest_it_may(self, waits):
        with TestClient(create_app()) as client:
            r = client.post("/api/v1/contents", json={"urls": [ONE]})
        assert r.status_code == 200 and waits == [{"timeout_s": CONTENTS_MAX_WAIT_S}]

    def test_a_refused_option_is_a_422_shaped_like_fastapis_own(self, waits):
        with TestClient(create_app()) as client:
            r = client.post("/api/v1/contents", json={"urls": [ONE], "scrape_options": {"formats": 5}})
        assert r.status_code == 422 and waits == []
        assert r.json()["detail"][0]["loc"] == ["body", "scrape_options", "formats"]

    def test_a_cross_field_422_shows_what_the_caller_sent(self, waits):
        """Re-review on this PR: a model-level error echoed the request the
        endpoint built, `formats` and `url` included."""
        with TestClient(create_app()) as client:
            r = client.post("/api/v1/contents", json={"urls": [ONE], "scrape_options": {"device": "legacy_wap"}})
        assert r.status_code == 422 and waits == []
        assert r.json()["detail"][0]["input"] == {"device": "legacy_wap"}

    def test_a_full_queue_is_503(self, monkeypatch):
        async def full(pages, **_kw):
            raise QueueFull("depth")

        monkeypatch.setattr(contents_mod.scrape_service, "run_and_wait", full)
        with TestClient(create_app()) as client:
            r = client.post("/api/v1/contents", json={"urls": [ONE]})
        assert r.status_code == 503 and r.json()["detail"] == "queue_full"
