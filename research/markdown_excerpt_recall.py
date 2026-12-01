"""How much of a page's content survives each of our markdown modes, measured
on exa-labs' WebCode citation set.

The set (github.com/exa-labs/benchmarks, MIT) pairs a documentation URL with a
passage quoted from that page: 250 rows in data/highlights, 307 in data/rag.
That makes an LLM-free check of whether our markdown keeps what the page says:
fetch the page once, build every markdown mode from the SAME html, and measure
how much of the quoted passage each mode still contains.

    fetch    POST /api/v1/scrape/page {url, raw_html: true} for every URL through
             a running scraper (BASE), rendered like any caller's page, and
             cache the html under CACHE. Runs on the host (stdlib only).
    score    Offline over the cache, inside the scraper image (it imports
             src.extract.markdown): full markdown, only_main_content and fit
             (prune_html) -- the helpers src/markdown_build.py calls -- each
             scored against the excerpt. Writes OUT; CODE labels the code run.
    compare  Two score records, A then B: per mode, the rows whose recall fell
             and the rows whose output grew with no recall to show for it.

    python3 research/markdown_excerpt_recall.py fetch
    docker run --rm -v "$PWD":/app -v "$CACHE":/cache -w /app -e CACHE=/cache \\
        -e OUT=<record>.json -e CODE=<what is being scored> \\
        open-scraper-clone-web-scraper:latest \\
        python research/markdown_excerpt_recall.py score
    python3 research/markdown_excerpt_recall.py compare A.json B.json

Nothing third-party is committed: the dataset is downloaded at run time from a
pinned commit, the pages stay in CACHE, and a record holds ids, URLs and
numbers -- never an excerpt or page text.

METRIC: token 5-gram recall. Excerpts carry markdown syntax and some are
flattened table rows, so both sides are reduced to lowercase alphanumeric
tokens and the share of the excerpt's 5-grams found in the output is taken
(excerpts shorter than five tokens use single tokens). A row COUNTS only when
the excerpt is on the fetched page at all -- its recall against the page's own
visible text (the baseline, read both with and without a space between
elements, since cells and blocks often sit flush) is at least BASELINE_MIN --
because a JS-only, moved or edited page says nothing about our conversion.
Recall alone cannot see a cleaner that stops cleaning, so compare also reports
the rows whose output grew (GROWTH_RATIO and GROWTH_TOKENS both exceeded)
without gaining recall.
"""
from __future__ import annotations

import concurrent.futures as cf
import hashlib
import http.client
import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path

BASE = os.environ.get("BASE", "http://localhost:18000/api/v1")
CACHE = Path(os.environ.get("CACHE", "/tmp/markdown_excerpt_recall_cache"))
# A basename, so a run cannot write outside research/.
OUT = Path(__file__).parent / Path(os.environ.get("OUT", "markdown_excerpt_recall.json")).name
CONCURRENCY = int(os.environ.get("CONCURRENCY", "2"))
LIMIT = int(os.environ.get("LIMIT", "0")) or None
POLL_TIMEOUT_S = int(os.environ.get("POLL_TIMEOUT_S", "240"))
TOKEN = os.environ.get("SERVICE_TOKEN", "")
BASELINE_MIN = 0.8
LOSS_DROP = 0.5
FELL_BY = 0.05
GROWTH_RATIO, GROWTH_TOKENS = 2.0, 1000
NGRAM = 5
MODES = ("full", "main", "fit")

DATASET_SHA = "c096f1aa3d4eb452568c588ee3ad4887e25060fa"
_RAW = f"https://raw.githubusercontent.com/exa-labs/benchmarks/{DATASET_SHA}/webcode-benchmark/data"
# (file, the field holding the page URL)
DATASETS = (
    (f"{_RAW}/highlights/code_highlights.jsonl", "citation_url"),
    (f"{_RAW}/rag/code_rag.jsonl", "source_url"),
)

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def load_rows() -> list[dict]:
    """[{id, url, excerpt}] from the pinned dataset, cached beside the pages."""
    rows: list[dict] = []
    for url, url_field in DATASETS:
        local = CACHE / "dataset" / DATASET_SHA[:12] / url.rsplit("/", 1)[1]
        if not local.exists():
            local.parent.mkdir(parents=True, exist_ok=True)
            with urllib.request.urlopen(url, timeout=60) as resp:
                local.write_bytes(resp.read())
        for line in local.read_text(encoding="utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                rows.append({"id": row["id"], "url": row[url_field], "excerpt": row["citation_excerpt"]})
    return rows[:LIMIT]


def _cache_paths(url: str) -> tuple[Path, Path]:
    """(meta, html) for a URL -- the one place fetch and score agree on."""
    key = hashlib.sha1(url.encode()).hexdigest()[:16]
    return CACHE / "meta" / f"{key}.json", CACHE / "html" / f"{key}.html"


# ------------------------------------------------------------------ fetch --

def _call(method: str, path: str, body: dict | None = None) -> dict:
    headers = {"Content-Type": "application/json"}
    if TOKEN:
        headers["X-Service-Token"] = TOKEN
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"{BASE}{path}", data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read())


def _fetch_one(url: str) -> dict:
    """Scrape one URL through the API and cache its html; returns the meta.

    Only a job that reached a terminal status is cached: a transport failure
    or a wait that ran out is retried on the next run instead of excluding
    the URL for good.
    """
    meta_path, html_path = _cache_paths(url)
    if meta_path.exists():
        return json.loads(meta_path.read_text(encoding="utf-8"))
    meta: dict = {"url": url}
    try:
        job_id = _call("POST", "/scrape/page", {"url": url, "raw_html": True})["job_id"]
        deadline = time.monotonic() + POLL_TIMEOUT_S
        status = None
        while time.monotonic() < deadline:
            status = _call("GET", f"/scrape/{job_id}").get("status")
            if status in ("done", "failed", "cancelled"):
                break
            time.sleep(2)
        else:
            return {**meta, "error": f"not finished within {POLL_TIMEOUT_S}s (last status {status})"}
        result = (_call("GET", f"/scrape/{job_id}/results").get("results") or [None])[0] or {}
        page = result.get("meta") or {}
        meta.update(
            final_url=page.get("final_url"), status_code=page.get("status_code"),
            fetch_ok=page.get("fetch_ok"), took_ms=result.get("took_ms"),
            error=result.get("error"), warnings=[w[:200] for w in (result.get("warnings") or [])[:3]],
        )
        if (result.get("raw_html") or "").strip():
            html_path.parent.mkdir(parents=True, exist_ok=True)
            html_path.write_text(result["raw_html"], encoding="utf-8")
    # OSError covers URLError and timeouts; a dropped connection surfaces as
    # http.client's RemoteDisconnected or IncompleteRead instead.
    except (OSError, http.client.HTTPException, ValueError, KeyError) as exc:
        return {**meta, "error": f"{type(exc).__name__}: {exc}"}
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    return meta


def fetch() -> None:
    urls = list(dict.fromkeys(row["url"] for row in load_rows()))
    print(f"{len(urls)} unique URLs -> {CACHE} (concurrency {CONCURRENCY})", flush=True)
    with cf.ThreadPoolExecutor(CONCURRENCY) as pool:
        for done, meta in enumerate(pool.map(_fetch_one, urls), 1):
            if done % 25 == 0 or done == len(urls):
                print(f"{done}/{len(urls)} last={meta.get('status_code')} {meta['url'][:70]}", flush=True)


# ------------------------------------------------------------------ score --

def tokens(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.lower())


def recall(excerpt_tokens: list[str], output_tokens: list[str]) -> float:
    """Share of the excerpt's n-grams found in the output."""
    n = NGRAM if len(excerpt_tokens) >= NGRAM else 1
    wanted = {tuple(excerpt_tokens[i:i + n]) for i in range(len(excerpt_tokens) - n + 1)}
    if not wanted:
        return 0.0
    have = {tuple(output_tokens[i:i + n]) for i in range(len(output_tokens) - n + 1)}
    return len(wanted & have) / len(wanted)


def _baseline(excerpt: list[str], html: str) -> float:
    """The excerpt's recall against the page's visible text, read both flush
    and with a space between elements: flush joins words across table cells
    and blocks, spaced splits a word that inline markup cut in two. Kept apart
    from src.extract.markdown on purpose, so changing a cleaner never changes
    which rows count."""
    from lxml import html as lxml_html  # pylint: disable=import-outside-toplevel
    doc = lxml_html.fromstring(html)
    for bad in doc.xpath("//script|//style|//noscript|//template"):
        bad.drop_tree()
    return max(recall(excerpt, tokens(doc.text_content())), recall(excerpt, tokens(" ".join(doc.itertext()))))


def score() -> None:
    # The same helpers src/markdown_build.py calls: markdown from main_html
    # (only_main_content when asked), fit from prune_html on the FULL html.
    from src.extract.markdown import (  # pylint: disable=import-outside-toplevel
        html_to_markdown, only_main_content, prune_html,
    )
    cleaners = {"full": lambda html: html, "main": only_main_content, "fit": prune_html}
    # Seconds spent cleaning the html and converting the result, apart: the
    # conversion scales with what the cleaner kept and would hide its cost.
    clean_s = dict.fromkeys(MODES, 0.0)
    convert_s = dict.fromkeys(MODES, 0.0)
    per_row: list[dict] = []
    for row in load_rows():
        record: dict = {"id": row["id"], "url": row["url"]}
        meta_path, html_path = _cache_paths(row["url"])
        meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
        if not html_path.exists():
            reason = (meta.get("error") or (meta.get("warnings") or [None])[0]
                      or ("the scrape returned no html" if meta else "not fetched"))
            per_row.append({**record, "outcome": "unfetched", "status_code": meta.get("status_code"),
                            "error": reason[:160]})
            continue
        html = html_path.read_text(encoding="utf-8")
        base = meta.get("final_url") or row["url"]
        excerpt = tokens(row["excerpt"])
        record["baseline"] = round(_baseline(excerpt, html), 3)
        for mode, clean in cleaners.items():
            started = time.perf_counter()
            cleaned = clean(html)
            converted = time.perf_counter()
            out = tokens(html_to_markdown(cleaned, base_url=base))
            clean_s[mode] += converted - started
            convert_s[mode] += time.perf_counter() - converted
            record[mode] = round(recall(excerpt, out), 3)
            record[f"{mode}_tokens"] = len(out)
        record["outcome"] = "counted" if record["baseline"] >= BASELINE_MIN else "excerpt_not_on_page"
        per_row.append(record)

    counted = [r for r in per_row if r["outcome"] == "counted"]
    full_tokens = sum(r["full_tokens"] for r in counted) or 1
    summary: dict = {
        "rows": len(per_row),
        "outcomes": {o: sum(1 for r in per_row if r["outcome"] == o) for o in
                     ("counted", "excerpt_not_on_page", "unfetched")},
    }
    for mode in MODES:
        summary[mode] = {
            "mean_recall": round(sum(r[mode] for r in counted) / max(len(counted), 1), 3),
            "tokens_vs_full": round(sum(r[f"{mode}_tokens"] for r in counted) / full_tokens, 3),
            "empty_pages": sum(1 for r in counted if r[f"{mode}_tokens"] == 0),
            "clean_seconds": round(clean_s[mode], 1),
            "convert_seconds": round(convert_s[mode], 1),
        }
        if mode != "full":
            summary[mode]["lost_vs_full"] = sorted(
                r["id"] for r in counted if r["full"] - r[mode] >= LOSS_DROP
            )
    OUT.write_text(json.dumps({
        "code": os.environ.get("CODE") or None,
        "dataset": f"exa-labs/benchmarks@{DATASET_SHA} webcode-benchmark highlights + rag",
        "metric": f"token {NGRAM}-gram recall of the excerpt; counted when baseline >= {BASELINE_MIN}",
        "summary": summary,
        "rows": per_row,
    }, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=1))


# ---------------------------------------------------------------- compare --

def compare(path_a: str, path_b: str) -> None:
    """Per mode: rows whose recall fell from A to B, and rows whose output
    grew by GROWTH_RATIO and GROWTH_TOKENS with no recall gain -- a cleaner
    that stopped cleaning shows only in the second list."""
    rows_a, rows_b = (
        {r["id"]: r for r in json.loads(Path(p).read_text(encoding="utf-8"))["rows"] if r.get("outcome") == "counted"}
        for p in (path_a, path_b)
    )
    both = sorted(rows_a.keys() & rows_b.keys())
    report: dict = {"rows_in_both": len(both)}
    for mode in MODES:
        fell, grew = [], []
        for rid in both:
            a, b = rows_a[rid], rows_b[rid]
            if b[mode] < a[mode] - FELL_BY:
                fell.append((rid, a[mode], b[mode]))
            ta, tb = a[f"{mode}_tokens"], b[f"{mode}_tokens"]
            if tb > ta * GROWTH_RATIO and tb - ta > GROWTH_TOKENS and b[mode] <= a[mode]:
                grew.append((rid, ta, tb))
        report[mode] = {"recall_fell": fell, "grew_without_recall": grew}
    print(json.dumps(report, indent=1))


if __name__ == "__main__":
    COMMANDS = {"fetch": fetch, "score": score, "compare": compare}
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS:
        sys.exit(f"usage: {sys.argv[0]} fetch | score | compare A.json B.json")
    COMMANDS[sys.argv[1]](*sys.argv[2:])
