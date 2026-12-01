# Yozh Scraper by CyberYozh

![ScrapingYozh](scraper-tester/public/ScrapingYozh.png)

A two-service scraping stack built on **Playwright**, with an optional Web
tester and MCP exposure on both services.

Project site: **[data.cyberyozh.pro](https://data.cyberyozh.pro)** — what each
service does, in prose, plus the managed proxy pools this stack can use:
[Yozh Scraper](https://data.cyberyozh.pro/software/yozh-scraper/) ·
[Yozh Crawler](https://data.cyberyozh.pro/software/yozh-crawler/).

| Service | Port | Docs | What it does |
|---|---|---|---|
| **Scraper** ([`src/`](src/README.md)) | `8000` | [src/README.md](src/README.md) | Async job API — renders a URL in a real browser, returns extracted fields / raw HTML / full-page screenshot. Built-in CyberYozh proxy integration. |
| **Crawler** ([`yozh-crawler/`](yozh-crawler/README.md)) | `8001` | [yozh-crawler/README.md](yozh-crawler/README.md) | Walks a site from a seed URL; fetches every page through the scraper over HTTP; streams results via SSE. Dedup, scope, rate-limiting, retries. |
| **Tester** ([`scraper-tester/`](scraper-tester/README.md)) | `7000` | [scraper-tester/README.md](scraper-tester/README.md) | Node.js + vanilla HTML UI for both services — every knob as a form, live progress, MCP explorer. |

Both API services mount an **MCP endpoint** at `/mcp` (Streamable HTTP) and
publish their OpenAPI at `/docs`.

Behind the scraper API, jobs run on a durable **taskiq + Redis** queue: the
`web-scraper` container only enqueues page tasks and reads results, while one
or more **`scraper-worker`** containers consume the stream and drive
Playwright. Redis also holds job state and sessions, so the API survives
restarts without losing jobs and the browser fleet scales horizontally:

```bash
docker compose up -d --scale scraper-worker=4
```

Live queue depth / in-flight / consumers: `GET /api/v1/queue/stats`.

## Quick start

```bash
cp .env.example .env          # edit CYBERYOZH_API_KEY if using proxies
docker compose up --build
```

That brings up the scraper (`:8000`) and the crawler (`:8001`). Verify both:

```bash
curl http://localhost:8000/api/v1/health
# {"status":"ok","workers":2}

curl http://localhost:8001/api/v1/health
# {"status":"ok","workers":2,"scraper_reachable":true,...}
```

Full scraper smoke test:

```bash
python3 scripts/e2e_smoke.py
```

### Individual services

- **Scraper only**: `docker compose up --build web-scraper`
- **Crawler only**: `docker compose up --build open-crawler`
  (depends on `web-scraper`; compose starts it too)

### Visual tester

The [tester](scraper-tester/README.md) is not part of the compose stack —
run it separately:

```bash
cd scraper-tester
npm install
node server.js
# → http://localhost:7000
```

It has tabs for Scrape Page, Batch Scrape, **Crawler** (with SSE live updates
and a site-map tree), Jobs, and MCP (with a target dropdown for scraper vs
crawler). Active tab and form state persist across page refreshes.

## Proxy support (CyberYozh App)

**For reliable web scraping, using proxies is essential.** Most modern sites
(search engines, e-commerce, social media) have anti-bot protection that
blocks direct scraping — proxies help you avoid IP bans, bypass
geo-restrictions, and appear as real users from different locations.

The scraper integrates with **CyberYozh Proxy Service** (residential, mobile
LTE, and datacenter proxies). The crawler forwards proxy config to the
scraper as-is — no duplication.

1. Get an API key: https://app.cyberyozh.com/api-access/
2. Drop it into `.env` as `CYBERYOZH_API_KEY=...`
3. Restart the scraper container.
4. Use any `proxy_type` in a scrape / crawl request.

Available types (full details, GEO targeting, CyberYozh category mapping
and discovery endpoints in [src/README.md](src/README.md#proxy-support)):

| `proxy_type`     | What it is |
|------------------|------------|
| `res_rotating`   | Residential rotating — recommended default |
| `res_static`     | Residential static (dedicated IP)          |
| `mobile`         | Mobile / LTE, dedicated                    |
| `mobile_shared`  | Mobile / LTE, shared pool                  |
| `dc_static`      | Datacenter static                          |
| `none`           | Direct connection, no proxy                |

The tester lists purchased proxies in each dropdown via
`GET /api/v1/proxies/available?proxy_type=...` — no manual pool-id hunting.

## Browser engine & fingerprint

Scrapes render in a real browser; a few knobs pick the engine and how human the
fingerprint looks (anti-bot systems cross-check these signals).

**Engine** — set `browser_engine` per request:

| `browser_engine`     | Engine | When |
|----------------------|--------|------|
| `chromium` (default) | Playwright Chromium, or **real Google Chrome** if `CHROME_CHANNEL=chrome` | general scraping |
| `camoufox`           | anti-detect Firefox (engine-level fingerprint spoofing) | hostile anti-bot targets (Yandex, ServicePipe) — most consistent; canvas OS not detectable |

**Real Chrome** — set `CHROME_CHANNEL=chrome` in `.env` to drive a real Google
Chrome (bundled in the image) instead of Playwright's Chromium: real
branding/codecs, a populated `navigator.plugins`, and a newer engine. Unset
(default) = bundled Chromium.

**Launch mode** — set `headless` per request to override the server's `HEADLESS`
default:

| `headless`        | Launch mode | When |
|-------------------|-------------|------|
| unset (default)   | the server's `HEADLESS` setting | almost always |
| `true`            | forces headless | speed; the target doesn't check |
| `false`           | forces headful (needs an X display — the image runs Xvfb) | targets that fingerprint headless Chromium |

Only the server default stays warm. Asking for the *other* mode launches a
throwaway browser for that request — ~1-2s extra and no idle RAM, the same
trade-off `camoufox` makes. Independent of `warmup`, which controls session
warm-up rather than how the browser launches.

**Resolution** — `viewport: {width, height}` per request (default **1920×1080**);
`window.screen` is set to match. Sessions pin it, so a session's login and every
scrape on it share one screen size.

**Automatic alignment** — the UA version tracks the real engine build, navigator
getters stay native (no stealth-patch tells), and for residential rotating
proxies without a pinned country `DEFAULT_PROXY_COUNTRY` (default `US`) pins the
exit so the exit country and the browser timezone/locale stay aligned. Pin a
different country with `proxy_geo.country_code`.

**Camoufox fingerprint profile** — Camoufox regenerates its fingerprint on every
launch and draws whatever nobody pinned from its own corpus: the OS uniformly
from windows/macos/linux, the GPU and thread count from a weighted table. Each
result is a machine that could exist, but none of them is *this* machine, and
what Camoufox does not spoof still comes from the real one. Set
`fingerprint_profile` per request (or in a preset's `request_defaults`) to
choose how close to the host it sits:

| `fingerprint_profile` | OS | GPU |
|---|---|---|
| unset / `auto`     | whatever `CAMOUFOX_FINGERPRINT_PROFILE` names (ships `windows_on_host`) | |
| `windows_on_host`  | Windows | the host's vendor |
| `host`             | the host's own OS | the host's vendor |
| `random`           | Camoufox's uniform draw | Camoufox's |
| `windows` / `macos` / `linux` | as named | Camoufox's |

A profile pins the OS and the GPU pair, and nothing else. Measured on
`yandex_search`, 20 runs per arm, counting retries (each retry is a blocked
attempt that had to rotate the exit): a **Windows** claim cost 1 and 8 retries
where a **Linux** one cost 15 and 23 — so claiming this Linux host honestly is
the worst option, not the safest, because desktop Linux is rare enough to be a
signal on its own. Pinning `navigator.hardwareConcurrency` to the host's real
count was in the first draft and made things worse in both arms (1 → 8 on
Windows); removing it brought the Windows arm level with an unpinned control,
3 retries against 3. It hid nothing either — Camoufox already spoofs that
value.

The bare OS names are exactly what `spoof_os` does, and that field still works —
given together the two must name the same OS or the request is rejected. On any
engine other than `camoufox` the field is a no-op.

Host detection reads `platform.system()` and the CPU vendor from
`/proc/cpuinfo`, which is the GPU vendor on integrated graphics and wrong on a
discrete card — override it with `HOST_GPU_VENDOR`
(`amd`/`intel`/`nvidia`/`apple`). `meta.applied_fingerprint` reports what a
scrape actually ran with, including when a profile degraded because Camoufox's
GPU table had no row for the detected vendor.

The same setting also picks the GPU **Chromium** claims through its stealth
WebGL override, so one host does not describe itself as two different machines
depending on which engine served the request. Chromium's table only holds
Chrome-shaped strings for `amd` and `intel`; `nvidia` and `apple` fall back to
the Intel claim there and log a warning, while Camoufox still claims them — on
such a host the engines diverge again, and the log line is how you see it.
Chromium's claim is not reported in `meta.applied_fingerprint` today; it is in
the worker log as `chromium webgl claim: …`.

The [visual tester](#visual-tester) exposes engine, resolution, device, stealth,
the Camoufox fingerprint profile and proxy country in the scrape form. See
[`.env.example`](.env.example) for all env vars.

## Presets & sessions

Two higher-level features layer on raw scraping — both fully documented in
[src/README.md](src/README.md):

**[Presets](src/README.md#presets)** — a named bundle of request profile +
URL template + parsing recipe, so you scrape a site by name instead of
hand-assembling a request. Built-ins ship for Amazon, Google, eBay, Walmart,
YouTube and LinkedIn; you can also build your own (deterministic CSS/XPath
or AI-generated). Scrape an Amazon product by `asin`, with optional LLM
self-heal:

```bash
curl -X POST http://localhost:8000/api/v1/scrape/preset/page \
  -H 'Content-Type: application/json' \
  -d '{
    "source": "amazon_product_chromium",
    "preset_params": {"asin": "B0CRTYZG5C"},
    "locale": "us",
    "llm": {"model": "openai/gpt-5.4-mini"}
  }'
# → {"job_id": "..."}  then GET /api/v1/scrape/<job_id>/results
```

Every built-in ships twice, once per browser engine: `<name>_chromium` and
`<name>_camoufox`. `GET /api/v1/presets` lists both, and each one's
`description` carries three trailing paragraphs: an `ENGINE:` clause naming the
browser engine and explaining its fingerprint identity — the chosen profile and
rationale for Camoufox, the host-aligned WebGL claim (or why it does not apply)
for Chromium — followed by TWO `MEASURED` paragraphs, one per audit round,
stating that variant's own verdict from the runs recorded in
`research/preset_audit_dual_engine_2026_08_27.json` and
`research/preset_audit_dual_engine_2026_08_28.json` (the same twenty presets
re-run through the same harness after the fixes), including where a variant
loses to its twin, where neither is recommended, and which defects the retest
left open.

The `_camoufox` variants reject `session_id`, `cookies` and `render=false` with
HTTP 400 (the Camoufox runner accepts and silently ignores all three), so
anything authenticated runs on the `_chromium` variant.

`llm` is optional — without it the deterministic parser runs alone; with it,
selectors self-heal when a required field comes back empty. LLM provider
keys are server-side: set `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` /
`GEMINI_API_KEY` / `OPENROUTER_API_KEY` (or a custom OpenAI-compatible
endpoint) in `.env` — see [`.env.example`](.env.example) for all LLM
settings and `DEFAULT_LLM_MODEL`.

**[Sessions](src/README.md#sessions)** — server-managed authenticated
sessions: create a session, log in once (declarative login script or
injected cookies), then pass its `session_id` to any scrape so pages are
fetched with the stored cookies + storage state. Required for logged-in
targets such as the `linkedin_profile_chromium` preset.

## MCP integration

Both services speak [Model Context Protocol](https://modelcontextprotocol.io/)
over Streamable HTTP:

- **Scraper** → `http://localhost:8000/mcp` — the tools are exactly
  `MCP_TOOLS` in [`src/app.py`](src/app.py) (21 today: the scrape and job
  operations, the preset CRUD and generation, `run_search`, `fetch_contents`,
  the proxy catalogue, `health`, `get_queue_stats`). That tuple is an **allowlist**: a
  route is not a tool until it is named there. Session operations and
  `resolve_proxy` and the whole `/api/v2/prem-proxies` catalog are gated
  behind `SERVICE_TOKEN` and never advertised.

  **The `/mcp` endpoint itself carries no authentication** — anything on this
  list is callable by any client that can reach the port. That is why the list
  is explicit rather than "everything except a few".
- **Scraper, for agents** → `http://localhost:8000/mcp/agent` — two tools,
  `run_search` and `fetch_contents`, both answering in the call, with the
  schemas cut to what an agent decides: a few KB against `/mcp`'s 100+. See
  [src/README.md](src/README.md#for-agents-mcpagent).
- **Crawler** → `http://localhost:8001/mcp` — tools: `create_crawl`,
  `get_crawl`, `get_crawl_results`, `cancel_crawl`, `health` (the SSE
  `events` stream is excluded — streams don't fit the MCP tool model).

### Claude Code / Claude Desktop

Add both servers to `~/.claude/settings.json`:

```json
{
  "mcpServers": {
    "yozh-scraper": {
      "type": "http",
      "url": "http://localhost:8000/mcp"
    },
    "open-crawler": {
      "type": "http",
      "url": "http://localhost:8001/mcp"
    }
  }
}
```

Restart Claude. Both sets of tools appear automatically — you can just ask:
*"Scrape https://example.com and tell me what's on the page"* or
*"Crawl app.cyberyozh.com, scope same-domain, depth 2, up to 50 pages"*.

### LangChain agent

```bash
pip install langchain-anthropic langchain-mcp-adapters langgraph
export ANTHROPIC_API_KEY=sk-ant-...
python examples/agent.py
```

See [`examples/agent.py`](examples/agent.py) — chat agent that handles the
full scraper job lifecycle (submit → poll → fetch → summarize). Same
`langchain-mcp-adapters` pattern works for the crawler endpoint — point at
`http://localhost:8001/mcp`.

### n8n

n8n has a native **MCP Client Tool** node (or the community
`n8n-nodes-mcp` package for older versions). Add it to an **AI Agent**
workflow:

1. Drop an *AI Agent* node.
2. Add a *MCP Client Tool* node connected to the Agent's **Tools** input.
3. Configure:
   - **SSE Endpoint / Server URL**: `http://localhost:8000/mcp` (scraper)
     or `http://localhost:8001/mcp` (crawler). If n8n runs in Docker too,
     use the container's network name instead of `localhost`.
   - **Transport**: Streamable HTTP.
4. The agent can now call any scraper/crawler tool by name. Repeat the
   node to wire both services into one agent.

### Debug UI (MCP Inspector)

```bash
npx @modelcontextprotocol/inspector http://localhost:8000/mcp
# or
npx @modelcontextprotocol/inspector http://localhost:8001/mcp
# Opens at http://localhost:6274 — list + invoke tools visually
```

The Web tester's **MCP** tab does the same thing in-app, with a target
dropdown to switch between scraper and crawler.

## Documentation map

- **[src/README.md](src/README.md)** — scraper service: full REST API
  reference with 14 curl examples, request/response schema, ExtractRule
  details, CyberYozh proxy integration (all 5 types + GEO targeting + proxy
  discovery endpoints), presets (built-in + AI-generated) and authenticated
  sessions, MCP tools, proxy-type → CyberYozh category mapping, tests.
- **[yozh-crawler/README.md](yozh-crawler/README.md)** — crawler service:
  features, API reference, configuration env vars, `enable_scraping` toggle
  semantics, MCP tools, architecture diagram, known limitations, running
  without Docker.
- **[scraper-tester/README.md](scraper-tester/README.md)** — tester UI:
  per-tab features, how the cancel buttons / site map / custom selects /
  state persistence work.

## Top-level layout

```
yozh-scraper/
├── src/                      # scraper service
├── yozh-crawler/             # crawler service
├── scraper-tester/           # Web UI (Node.js)
├── examples/                 # Python examples (incl. MCP agent)
├── scripts/                  # e2e_smoke.py etc.
├── tests/                    # scraper pytest suite
├── docker-compose.yml        # scraper + crawler
├── Dockerfile                # scraper image (Playwright base)
└── .env.example              # scraper env template
```

## License

Released under the [MIT License](LICENSE). Copyright (c) 2026 CyberYozh.
