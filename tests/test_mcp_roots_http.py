"""Root negotiation at the registered MCP boundary with raw HTTP and SDK clients."""

import asyncio
from contextlib import asynccontextmanager

import httpx
import pytest
from fastmcp import Client

from src.mcp_server import mcp
from tests.helpers import tree_snapshot


@asynccontextmanager
async def raw_http_client():
    """Initialize HTTP without roots support or a server-request responder."""
    app = mcp.http_app(json_response=True)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1",
            headers={"Accept": "application/json, text/event-stream"},
        ) as client:
            response = await asyncio.wait_for(client.post("/mcp", json={
                "jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                    "protocolVersion": "2024-11-05", "capabilities": {},
                    "clientInfo": {"name": "raw-roots-regression", "version": "1"},
                },
            }), timeout=2)
            response.raise_for_status()
            client.headers["mcp-session-id"] = response.headers["mcp-session-id"]
            response = await asyncio.wait_for(client.post("/mcp", json={
                "jsonrpc": "2.0", "method": "notifications/initialized",
            }), timeout=2)
            response.raise_for_status()
            yield client


async def raw_call(client, tool, arguments):
    """Bound the entire ASGI call: httpx's network timeout does not apply here."""
    response = await asyncio.wait_for(client.post("/mcp", json={
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }), timeout=2)
    response.raise_for_status()
    return response.json()["result"]


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_root", [False, True], ids=["missing-root", "explicit-root"])
@pytest.mark.parametrize("deps", [None, []], ids=["null", "empty"])
async def test_raw_http_without_roots(hive_env, explicit_root, deps):
    """An incapable client gets an error or a completed write without roots/list."""
    root, hive, name = hive_env
    before = tree_snapshot(hive)
    arguments = {"ticket_type": "bee", "title": "Raw HTTP", "hive": name,
                 "up_deps": deps, "down_deps": deps}
    if explicit_root:
        arguments["repo_root"] = str(root)

    async with raw_http_client() as client:
        result = await raw_call(client, "create_ticket", arguments)
        if explicit_root:
            assert not result.get("isError"), result
            created = result["structuredContent"]
            assert created["status"] == "success", created
            shown = await raw_call(client, "show_ticket", {
                "repo_root": str(root), "ticket_ids": [created["ticket_id"]],
            })
            assert not shown.get("isError"), shown
            ticket = shown["structuredContent"]["tickets"][0]
            assert ticket["up_dependencies"] == ticket["down_dependencies"] == []
        else:
            assert result["isError"], result
            assert "Please provide repo_root parameter" in str(result)
            assert tree_snapshot(hive) == before

    if not explicit_root:
        assert tree_snapshot(hive) == before


@pytest.mark.asyncio
async def test_capable_client_roots_take_precedence(hive_env):
    """Advertised roots still win over a conflicting explicit repo_root."""
    root, _, name = hive_env
    async with Client(mcp, roots=[root.as_uri()]) as client:
        result = await asyncio.wait_for(client.call_tool("create_ticket", {
            "ticket_type": "bee", "title": "Roots first", "hive": name,
            "repo_root": str(root / "wrong-scope"),
        }), timeout=2)
        assert result.data["status"] == "success", result.data
        shown = await client.call_tool("show_ticket", {"ticket_ids": [result.data["ticket_id"]]})
        assert shown.data["tickets"][0]["title"] == "Roots first"
