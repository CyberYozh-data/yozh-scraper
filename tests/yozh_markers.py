"""The substrings yozh-law-checker reads in a scrape's `warnings`
(backend/app/worker/tasks.py): the first four publish the scan as blocked, the
next two re-crawl it with another wait strategy, and the last degrades its
SERP collector. A warning the scraper writes for any other reason must carry
none of them. One list, so a marker yozh adds is added once."""

YOZH_WARNING_MARKERS = (
    "captcha", "block detected", "anti-bot", "antibot", "timeout", "goto", "serp_unavailable",
)
