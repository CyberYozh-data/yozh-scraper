import logging
import os
import asyncio
import time
from collections.abc import Collection
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi_mcp import FastApiMCP
from mcp.types import CallToolRequest, ServerResult, ToolAnnotations

from src.api import prem_proxies
from src.api.router import router
from src.presets.store import FilePresetStore
from src.queue.broker import broker
from src.queue.store import get_job_store, init_job_store
from src.sessions.store import get_session_store, init_session_store
from src.settings import settings, setup_logging
from src.utils.redaction import redact_url

log = logging.getLogger(__name__)

_LEGACY_ENVS = ("JOBS_ENABLED", "JOB_RESULT_MAX", "JOB_TIMEOUT_MS")


@asynccontextmanager
async def lifespan(app: FastAPI):
    for legacy in _LEGACY_ENVS:
        if os.environ.get(legacy):
            log.warning("env %s is no longer used after the taskiq migration", legacy)

    init_job_store()
    init_session_store(get_job_store().client)  # configured from settings inside
    FilePresetStore().warn_if_not_writable()
    if not broker.is_worker_process:
        await broker.startup()

    # Stale-pending reclaim now runs as the `reclaim_stale` scheduled task,
    # driven by the taskiq scheduler process — not an in-process loop here.
    background = [asyncio.create_task(_sessions_gc_loop())]
    log.info("api up: redis=%s queue_maxsize=%d", redact_url(settings.redis_url), settings.queue_maxsize)

    yield

    for task in background:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    if not broker.is_worker_process:
        await broker.shutdown()


async def _sessions_gc_loop() -> None:
    while True:
        try:
            await asyncio.sleep(60)
            await get_session_store().sweep_expired()
        except asyncio.CancelledError:
            return
        except Exception:  # pylint: disable=broad-except
            log.exception("sessions GC sweep failed")


# Every operation the (unauthenticated) MCP transport advertises as an agent
# tool. An ALLOWLIST, not a denylist, and the difference is not stylistic.
#
# The denylist this replaces filtered on `route.operation_id`. The eight
# `/api/v2/prem-proxies/*` routes declare no explicit id, so FastAPI generated
# names like `sub_users_api_v2_prem_proxies_sub_users_get` — names no
# hand-written exclusion could have matched even if someone had tried. They
# were live, anonymously callable agent tools while this module's docstring
# promised that nothing could drift onto the surface, and CI was green
# throughout. Generated ids are path-derived and therefore unstable too:
# renaming a handler silently renames its tool.
#
# A denylist fails by silently EXPOSING something new. An allowlist fails by a
# MISSING tool — visible, harmless, one line to fix. Only one of those is the
# right direction to be wrong in.
#
# Contents: everything advertised before this change, minus the eight
# prem-proxies operations. No existing MCP consumer loses a tool it had.
# Note this is not access control — these routes stay anonymous over REST
# either way; it decides only what is offered to agents.
MCP_TOOLS: tuple[str, ...] = (
    "health",
    "get_queue_stats",
    "run_scrape_page",
    "run_scrape_pages",
    "get_job_status",
    "get_job_result",
    "cancel_scrape_job",
    "run_scrape_preset_page",
    "run_scrape_preset_pages",
    "run_search",
    "fetch_contents",
    "list_presets",
    "get_preset",
    "create_preset",
    "update_preset",
    "delete_preset",
    "generate_preset",
    "test_preset",
    "preview_preset",
    "list_llm_models",
    # `list_available_proxies` is NOT here: it is gated behind SERVICE_TOKEN
    # (HIGH-03 — it enumerates the purchased proxies on the account), and the
    # MCP transport carries no such header. `list_proxy_countries` stays: a
    # static country list with nothing account-specific in it.
    "list_proxy_countries",
)


# /mcp/agent: the surface to hand an agent that should read the web. /mcp
# offers over 100 KB of tool schema -- job ids to poll, preset CRUD, LLM spend,
# every proxy and fingerprint knob -- which an agent carries in its context on
# every turn. Here: tools that answer in the call, each named by its route's
# summary, described by its docstring and taking only the fields listed below --
# any other is refused before the route runs, so a page the agent reads cannot
# talk it into `scrape: true, limit: 50` over a chosen proxy; a client that
# needs those uses /mcp. Same allowlist rules as MCP_TOOLS, and only tools that
# read the web belong here: each is marked read-only.
AGENT_MCP_PATH = "/mcp/agent"
AGENT_MCP_TOOLS: dict[str, tuple[str, ...]] = {
    "fetch_contents": ("urls", "content", "max_characters", "timeout_s"),
    "run_search": ("query", "engine", "locale", "limit"),
}


def _operations(app: FastAPI) -> dict[str, dict]:
    """The app's OpenAPI operations by operationId."""
    return {
        operation["operationId"]: operation
        for path in app.openapi()["paths"].values()
        for operation in path.values()
        if isinstance(operation, dict) and "operationId" in operation
    }


def _assert_mcp_allowlist_resolves(app: FastAPI, names: Collection[str], label: str) -> None:
    """Fail startup rather than advertise a surface nobody meant.

    Two distinct failures, both silent without this:

    * An empty allowlist. `fastapi_mcp` prunes its `operation_map` only when
      the filtered list is non-empty, so an allowlist that matches nothing
      advertises zero tools while leaving EVERY operation callable by name
      through `tools/call` — strictly worse than the denylist it replaced.
    * A name that no longer exists. Renaming a handler or dropping a route
      would quietly shrink the surface, and a tool that vanished is only
      obvious to whoever was using it.
    """
    if not names:
        raise RuntimeError(
            f"{label} is empty: fastapi-mcp would leave every operation "
            "callable while advertising none"
        )
    missing = sorted(set(names) - set(_operations(app)))
    if missing:
        raise RuntimeError(f"{label} names operations that do not exist: {missing}")


def _let_nullable_fields_be_null(mcp: FastApiMCP) -> None:
    """Drop the top-level `type` fastapi-mcp 0.4 puts beside a field's `anyOf`.

    It copies the first branch's type up, so `max_characters` reads
    `{"anyOf": [integer, null], "type": "integer"}`, and the MCP server, which
    validates every call against the tool's schema, refused an explicit null
    -- the documented way to ask for whole pages -- before the route saw it.
    The `anyOf` already says everything the field accepts.
    """
    for tool in mcp.tools:
        for field in tool.inputSchema.get("properties", {}).values():
            if "anyOf" in field:
                field.pop("type", None)


def _shape_agent_tools(mcp: FastApiMCP, app: FastAPI) -> None:
    """Cut each agent tool down to AGENT_MCP_TOOLS and describe it for agents.

    fastapi-mcp describes a tool by its summary plus an example response and
    shows every request field; it sets no title or annotations. A shown field
    that no longer exists, a required field left out, or a route without a
    docstring fails startup: each would hand agents a tool they cannot use as
    described.
    """
    operations = _operations(app)
    for tool in mcp.tools:
        fields = AGENT_MCP_TOOLS[tool.name]
        operation = operations[tool.name]
        properties = tool.inputSchema["properties"]
        problems = [f"no field {field!r}" for field in fields if field not in properties]
        problems += [
            f"required field {field!r} hidden"
            for field in tool.inputSchema.get("required", []) if field not in fields
        ]
        if not operation.get("description"):
            problems.append("no docstring")
        if problems:
            raise RuntimeError(f"agent tool {tool.name}: {'; '.join(problems)}")
        tool.inputSchema = {
            **tool.inputSchema,
            "properties": {field: properties[field] for field in fields},
            # The MCP server validates every call against this schema.
            "additionalProperties": False,
        }
        tool.description = operation["description"]
        # title for current clients, annotations.title for those that predate it.
        tool.title = operation["summary"]
        # Read-only makes the destructive and idempotent hints moot; an
        # agent-side retry still re-runs the scrape, so claim nothing about it.
        tool.annotations = ToolAnnotations(title=tool.title, readOnlyHint=True, openWorldHint=True)


def _log_tool_calls(mcp: FastApiMCP, surface: str) -> None:
    """One `mcp.tool_call` event per tools/call on this server -- refused ones
    too (a field the schema forbids, an unknown tool), which never reach a
    route: the surface, the tool, the outcome and the time. Of what the caller
    wrote, the line carries only a tool name this server knows."""
    handlers = mcp.server.request_handlers
    call = handlers[CallToolRequest]

    async def logged(request: CallToolRequest) -> ServerResult:
        started = time.perf_counter()
        outcome = "aborted"  # cancelled, or raised past the handler
        try:
            result = await call(request)
            outcome = "error" if getattr(result.root, "isError", False) else "ok"
            return result
        finally:
            name = request.params.name
            log.info(
                "mcp tool call surface=%s tool=%s outcome=%s took_ms=%d",
                # The map the server calls by: a name it would refuse is "unknown".
                surface, name if name in mcp.operation_map else "unknown", outcome,
                int((time.perf_counter() - started) * 1000), extra={"event": "mcp.tool_call"},
            )

    handlers[CallToolRequest] = logged


def create_app() -> FastAPI:
    setup_logging(settings.log_level, tag="M")

    app = FastAPI(
        title="Open Scraper",
        version="0.2.0",
        lifespan=lifespan,
    )
    app.include_router(router)
    app.include_router(prem_proxies.router)

    # Mount last: adding routes drops FastAPI's cached OpenAPI schema, which
    # every step before this reads -- regenerating it costs ~150 ms a build.
    _assert_mcp_allowlist_resolves(app, MCP_TOOLS, "MCP_TOOLS")
    _assert_mcp_allowlist_resolves(app, AGENT_MCP_TOOLS, "AGENT_MCP_TOOLS")
    mcp = FastApiMCP(app, include_operations=list(MCP_TOOLS))
    agent_mcp = FastApiMCP(app, name="Open Scraper for agents", include_operations=list(AGENT_MCP_TOOLS))
    for server in (mcp, agent_mcp):
        _let_nullable_fields_be_null(server)
    _shape_agent_tools(agent_mcp, app)
    for server, path in ((mcp, "/mcp"), (agent_mcp, AGENT_MCP_PATH)):
        _log_tool_calls(server, path)
        server.mount_http(mount_path=path)

    return app
