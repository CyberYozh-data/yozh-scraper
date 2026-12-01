"""What the (unauthenticated) MCP transport advertises as agent tools.

The denylist this replaces could not do its job: `mcp_excluded_operations()`
filtered on `route.operation_id`, and the eight `/api/v2/prem-proxies/*` routes
declare none, so FastAPI generated ids like
`sub_users_api_v2_prem_proxies_sub_users_get` that no hand-written entry could
ever name. They were live tools, anonymously callable, while the docstring
promised nothing could drift onto the surface. Green CI throughout.

A denylist fails by silently exposing; an allowlist fails by a missing tool.
Only one of those is safe to get wrong.
"""
from __future__ import annotations

import asyncio
import inspect
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from mcp.types import CallToolRequest, CallToolRequestParams

import src.app as app_mod
from src.api import contents as contents_mod
from src.api import search as search_mod
from src.app import AGENT_MCP_PATH, AGENT_MCP_TOOLS, MCP_TOOLS, create_app
from src.schemas import ScrapeMeta, ScrapeResponse


def _build_and_capture() -> tuple[object, dict]:
    """Return the app AND the MCP servers `create_app` itself mounted, by path.

    Deliberately NOT `FastApiMCP(app, include_operations=list(MCP_TOOLS))`:
    that would construct a second, correct instance and assert about it,
    passing even if `create_app` still shipped the old `exclude_operations`
    call. The wiring is the thing under test, so spy on the real one -- keyed
    by where it is mounted, since /mcp and /mcp/agent are two servers.
    """
    mounted: dict = {}
    real = app_mod.FastApiMCP

    class _Spy(real):  # type: ignore[misc, valid-type]
        def mount_http(self, router=None, mount_path="/mcp"):
            mounted[mount_path] = self
            return super().mount_http(router, mount_path)

    app_mod.FastApiMCP = _Spy
    try:
        app = create_app()
    finally:
        app_mod.FastApiMCP = real
    assert "/mcp" in mounted, "create_app did not mount an MCP server at /mcp"
    return app, mounted


def _advertised() -> set[str]:
    return {tool.name for tool in _build_and_capture()[1]["/mcp"].tools}


def test_advertised_tools_are_exactly_the_allowlist():
    assert _advertised() == set(MCP_TOOLS)


def test_the_full_surface_offers_every_agent_tool_too():
    """/mcp stays the superset: a client on it loses nothing /mcp/agent has."""
    assert set(AGENT_MCP_TOOLS) <= _advertised()


def test_prem_proxy_operations_are_not_advertised():
    """Red at HEAD before this change: all eight were live tools."""
    assert not [name for name in _advertised() if "prem_proxies" in name]


def test_session_ops_and_resolve_proxy_are_not_advertised():
    """Replaces the old test, which recomputed the implementation's own
    comprehension and therefore could not see drift."""
    advertised = _advertised()
    for name in (
        "resolve_proxy",
        "create_session",
        "list_sessions",
        "get_session",
        "delete_session",
        "inject_session_cookies",
        "login_session",
    ):
        assert name not in advertised, name


def test_every_allowlisted_name_exists_in_the_openapi():
    """A typo in MCP_TOOLS must not silently shrink the surface."""
    app = create_app()
    known = {
        operation.get("operationId")
        for path in app.openapi()["paths"].values()
        for operation in path.values()
        if isinstance(operation, dict)
    }
    missing = sorted(set(MCP_TOOLS) - known)
    assert not missing, f"MCP_TOOLS names operations that do not exist: {missing}"


def test_startup_rejects_an_allowlist_naming_an_unknown_operation(monkeypatch):
    import src.app as app_mod

    monkeypatch.setattr(app_mod, "MCP_TOOLS", ("health", "no_such_operation"))
    with pytest.raises(RuntimeError, match="no_such_operation"):
        app_mod.create_app()


def test_startup_rejects_an_empty_allowlist(monkeypatch):
    """fastapi-mcp prunes `operation_map` only when the filtered list is
    non-empty, so an allowlist matching nothing advertises zero tools while
    leaving every operation callable by name through `tools/call`. That is a
    fail-open, and it must not be reachable by editing one tuple."""
    import src.app as app_mod

    monkeypatch.setattr(app_mod, "MCP_TOOLS", ())
    with pytest.raises(RuntimeError):
        app_mod.create_app()


def test_no_anonymously_gated_operation_is_advertised(monkeypatch):
    """An independent oracle: ask the running app which operations refuse an
    anonymous caller, and assert none of them is an agent tool.

    It does not read MCP_TOOLS to decide what *should* be gated — it probes —
    so it keeps biting after a future endpoint is put behind the service token
    and its author forgets the MCP half.

    The upstream client is stubbed out. Without that, probing the prem-proxy
    routes made FOUR live calls to the paid vendor API on every run: 8.6
    seconds, real account data written into the module cache, and four tokens
    of the very budget this change introduces to protect that quota. CI was
    green only because CI has no API key — and ci.yml states as an invariant
    that no test in the fast gate needs network egress.
    """
    from unittest.mock import patch

    from src.api import prem_proxies

    prem_proxies.reset_relay_state()
    app, mounted = _build_and_capture()
    advertised = {tool.name for mcp in mounted.values() for tool in mcp.tools}
    spec = app.openapi()

    gated: list[str] = []
    with patch("src.api.prem_proxies.proxy_resolver") as resolver:
        # None, not an AsyncMock: every prem route short-circuits to its
        # unconfigured shape, so the probe exercises the AUTH decision without
        # inventing upstream data or touching the vendor.
        resolver._client_v2 = None
        with TestClient(app) as client:
            for path, operations in spec["paths"].items():
                get_op = operations.get("get")
                if not get_op or "{" in path:
                    continue
                operation_id = get_op.get("operationId")
                if not operation_id:
                    continue
                # Required params get a plausible value rather than being
                # skipped: skipping them hid HALF the routes in this very file
                # (the four geo endpoints all require country_code), so the
                # oracle could not see the surface it exists to watch.
                params = {
                    p["name"]: "DE"
                    for p in get_op.get("parameters", []) or []
                    if p.get("required")
                }
                if client.get(path, params=params).status_code in (401, 403, 503):
                    gated.append(operation_id)
    prem_proxies.reset_relay_state()

    leaked = sorted(set(gated) & advertised)
    assert not leaked, f"gated operations advertised as MCP tools: {leaked}"


# ---------------------------------------------------------------- /mcp/agent --

_RPC_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@pytest.fixture(scope="module")
def client():
    """One app and one client for the module: the transport keeps its task
    group on the event loop of the first request, and a build costs ~0.5 s."""
    with TestClient(create_app()) as test_client:
        yield test_client


def _rpc(client, method: str, params: dict, path: str = AGENT_MCP_PATH) -> dict:
    """One MCP request over Streamable HTTP, as a client makes it: what an
    agent sees, not fastapi-mcp's internal tool objects."""
    init = client.post(path, headers=_RPC_HEADERS, json={
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                   "clientInfo": {"name": "test", "version": "1"}},
    })
    headers = {**_RPC_HEADERS, "mcp-session-id": init.headers["mcp-session-id"]}
    client.post(path, headers=headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    reply = client.post(path, headers=headers, json={"jsonrpc": "2.0", "id": 2, "method": method, "params": params})
    return reply.json()["result"]


@pytest.fixture(scope="module")
def agent_tools(client) -> dict:
    return {tool["name"]: tool for tool in _rpc(client, "tools/list", {})["tools"]}


def _call(client, name: str, arguments: dict, path: str = AGENT_MCP_PATH) -> dict:
    return _rpc(client, "tools/call", {"name": name, "arguments": arguments}, path)


class TestAgentSurface:
    def test_it_advertises_exactly_its_allowlist(self, agent_tools):
        assert set(agent_tools) == set(AGENT_MCP_TOOLS)

    def test_each_tool_takes_only_the_fields_an_agent_decides(self, agent_tools):
        for name, tool in agent_tools.items():
            assert list(tool["inputSchema"]["properties"]) == list(AGENT_MCP_TOOLS[name]), name
            assert set(tool["inputSchema"]["required"]) <= set(AGENT_MCP_TOOLS[name]), name
            assert tool["inputSchema"]["additionalProperties"] is False, name

    def test_each_tool_is_described_by_its_route_docstring(self, agent_tools):
        """fastapi-mcp's own description is the summary plus an example
        response: nothing an agent can act on."""
        routes = {"fetch_contents": contents_mod.fetch_contents, "run_search": search_mod.run_search}
        for name, tool in agent_tools.items():
            assert tool["description"] == inspect.getdoc(routes[name]), name

    def test_each_tool_is_titled_and_marked_read_only(self, agent_tools):
        assert {name: tool["title"] for name, tool in agent_tools.items()} == {
            "fetch_contents": "Read web pages", "run_search": "Search the web"}
        for tool in agent_tools.values():
            assert tool["annotations"]["readOnlyHint"] is True and tool["annotations"]["openWorldHint"] is True

    def test_it_stays_small(self, agent_tools):
        """/mcp is over 100 KB; this is what an agent carries on every turn."""
        assert len(json.dumps(list(agent_tools.values()))) < 6_000

    @pytest.fixture
    def pages(self, monkeypatch) -> dict:
        """The queue, faked: every page answers "# Hello"; records what came."""
        seen: dict = {}

        async def run_and_wait(pages, *, timeout_s=None):
            seen.update(urls=[str(p.url) for p in pages], timeout_s=timeout_s)
            return [ScrapeResponse(
                request_id="req_1", took_ms=5, markdown="# Hello",
                meta=ScrapeMeta(url=str(p.url), status_code=200, device="desktop",
                                proxy_type="none", fetch_ok=True),
            ) for p in pages]

        monkeypatch.setattr(contents_mod.scrape_service, "run_and_wait", run_and_wait)
        return seen

    def test_a_call_reaches_the_route_and_returns_its_answer(self, client, pages):
        result = _call(client, "fetch_contents", {"urls": ["https://a.example/"]})
        assert result["isError"] is False
        answer = json.loads(result["content"][0]["text"])
        assert pages["urls"] == ["https://a.example/"]
        assert [(r["status"], r["content"]) for r in answer["results"]] == [("ok", "# Hello")]

    @pytest.mark.parametrize("path", ["/mcp", AGENT_MCP_PATH])
    def test_an_explicit_null_reaches_the_route(self, client, pages, path):
        """Codex on this PR: fastapi-mcp gives a nullable field a top-level
        `type` beside its `anyOf`, so the MCP server refused `max_characters:
        null` -- the documented way to ask for whole pages -- before the route
        saw it."""
        result = _call(client, "fetch_contents",
                       {"urls": ["https://a.example/"], "max_characters": None, "timeout_s": None}, path)
        assert result["isError"] is False, result["content"][0]["text"]
        assert json.loads(result["content"][0]["text"])["results"][0]["truncated"] is False

    @pytest.mark.parametrize("path", ["/mcp", AGENT_MCP_PATH])
    def test_no_field_on_either_surface_contradicts_its_own_anyof(self, client, path):
        """The same contradiction on every other tool refused its nulls too
        (proxy_geo, session_id, ... on run_scrape_page)."""
        contradicted = [
            (tool["name"], name)
            for tool in _rpc(client, "tools/list", {}, path)["tools"]
            for name, field in tool["inputSchema"].get("properties", {}).items()
            if "anyOf" in field and "type" in field
        ]
        assert not contradicted

    @pytest.mark.parametrize("name, arguments", [
        ("run_search", {"query": "x", "scrape": True, "limit": 50, "proxy_type": "res_rotating"}),
        ("fetch_contents", {"urls": ["https://a.example/"], "scrape_options": {"proxy_type": "res_rotating"}}),
    ], ids=["search-with-scrape", "fetch-with-options"])
    def test_a_field_it_does_not_take_is_refused_before_the_route(self, client, pages, name, arguments):
        """Review on this PR: the trimmed schema did not forbid other fields,
        so a page an agent read could talk it into a 50-page browser search
        over a chosen proxy -- through a tool marked read-only."""
        result = _call(client, name, arguments)
        assert result["isError"] is True
        assert "Additional properties are not allowed" in result["content"][0]["text"]
        assert not pages, "the route ran"

    @pytest.mark.parametrize("path, name, arguments, logged", [
        ("/mcp", "fetch_contents", {"urls": ["https://a.example/"]}, "tool=fetch_contents outcome=ok"),
        (AGENT_MCP_PATH, "fetch_contents", {"urls": ["https://a.example/"]}, "tool=fetch_contents outcome=ok"),
        (AGENT_MCP_PATH, "run_search", {"query": "x", "scrape": True}, "tool=run_search outcome=error"),
        (AGENT_MCP_PATH, "no_such_tool\n2026-10-01 | INFO | forged", {}, "tool=unknown outcome=error"),
    ], ids=["full-surface", "agent-surface", "refused-by-schema", "unknown-tool"])
    def test_every_call_names_its_surface_and_outcome_in_the_log(self, client, pages, caplog, path, name,
                                                               arguments, logged):
        """Review on this PR: the route's own log cannot tell an agent's call
        from any other, and a refused call never reaches a route. Nothing the
        caller wrote reaches the line but a known tool name."""
        with caplog.at_level("INFO", logger="src.app"):
            _call(client, name, arguments, path)
        [record] = [r for r in caplog.records if getattr(r, "event", None) == "mcp.tool_call"]
        message = record.getMessage()
        assert message.startswith(f"mcp tool call surface={path} {logged} took_ms=") and "\n" not in message

    def test_a_tool_of_the_full_surface_cannot_be_called_here(self, client):
        """The allowlist decides what is callable, not only what is listed:
        fastapi-mcp keeps every operation callable when its filter is empty."""
        result = _call(client, "run_scrape_page", {"url": "https://a.example/"})
        assert result["isError"] is True
        assert "Unknown tool" in result["content"][0]["text"]


@pytest.mark.asyncio
async def test_a_call_cut_short_is_logged_as_aborted(caplog):
    """A client's cancel, or the session ending, raises past the MCP handler:
    the call is still logged, and the cancellation goes on to the caller as
    raised. Awaited directly -- a task boundary would raise a fresh one."""
    cancelled = asyncio.CancelledError()

    async def handler(request):
        raise cancelled

    server = SimpleNamespace(server=SimpleNamespace(request_handlers={CallToolRequest: handler}),
                             operation_map={"fetch_contents": {}})
    app_mod._log_tool_calls(server, AGENT_MCP_PATH)
    request = CallToolRequest(params=CallToolRequestParams(name="fetch_contents"))
    with caplog.at_level("INFO", logger="src.app"), pytest.raises(asyncio.CancelledError) as raised:
        await server.server.request_handlers[CallToolRequest](request)
    assert raised.value is cancelled
    [record] = [r for r in caplog.records if getattr(r, "event", None) == "mcp.tool_call"]
    assert "tool=fetch_contents outcome=aborted took_ms=" in record.getMessage()


@pytest.mark.parametrize("tools, refusal", [
    ({"run_search": ("query", "no_such_field")}, "no field 'no_such_field'"),
    ({"run_search": ("engine",)}, "required field 'query' hidden"),
    # get_job_status has no docstring: its tool would be described as "Get Job Status".
    ({"get_job_status": ("job_id",)}, "no docstring"),
    ({}, "AGENT_MCP_TOOLS is empty"),
    ({"no_such_operation": ()}, "no_such_operation"),
], ids=["unknown-field", "hidden-required", "no-docstring", "empty", "unknown-operation"])
def test_startup_refuses_an_agent_tool_it_cannot_describe(monkeypatch, tools, refusal):
    """Each would hand agents a tool they cannot use as described."""
    monkeypatch.setattr(app_mod, "AGENT_MCP_TOOLS", tools)
    with pytest.raises(RuntimeError, match=refusal):
        create_app()
