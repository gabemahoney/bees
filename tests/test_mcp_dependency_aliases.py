"""Dependency write names at the registered MCP boundary, including no-write refusals."""

import pytest
from fastmcp import Client

from src.mcp_server import mcp
from tests.helpers import tree_snapshot, write_ticket_file


@pytest.fixture
def dependency_hive(isolated_bees_env):
    """A real hive with independent tickets for dependency and reciprocal-link checks."""
    hive = isolated_bees_env.create_hive("backend")
    isolated_bees_env.write_config()
    for ticket_id in ("b.one", "b.two", "b.new", "b.tgt"):
        write_ticket_file(hive, ticket_id)
    return hive


async def call(client, hive_path, name, **arguments):
    return await client.call_tool(name, {"repo_root": str(hive_path.parent), **arguments}, raise_on_error=False)


async def shown(client, hive, ticket_id):
    result = await call(client, hive, "show_ticket", ticket_ids=[ticket_id])
    assert result.data["status"] == "success"
    return result.data["tickets"][0]


@pytest.mark.parametrize("up_name", ["up_deps", "up_dependencies"])
@pytest.mark.parametrize("down_name", ["down_deps", "down_dependencies"])
@pytest.mark.parametrize("clear", [[], None, "null"], ids=["empty", "null", "null-text"])
async def test_create_update_and_clear(dependency_hive, up_name, down_name, clear):
    """Either spelling, including mixed spellings, stores and syncs the same fields."""
    hive = dependency_hive
    async with Client(mcp) as client:
        result = await call(client, hive, "create_ticket", ticket_type="bee", title="New", hive="backend",
                            **{up_name: ["b.one"], down_name: ["b.two"]})
        assert not result.is_error and result.data["status"] == "success"
        target = result.data["ticket_id"]
        ticket = await shown(client, hive, target)
        assert ticket["up_dependencies"] == ["b.one"]
        assert ticket["down_dependencies"] == ["b.two"]
        assert (await shown(client, hive, "b.one"))["down_dependencies"] == [target]
        assert (await shown(client, hive, "b.two"))["up_dependencies"] == [target]

        result = await call(client, hive, "update_ticket", ticket_ids=target,
                            **{up_name: ["b.new"], down_name: ["b.one"]})
        assert not result.is_error and result.data["status"] == "success"
        result = await call(client, hive, "update_ticket", ticket_ids=target, title="Renamed")
        assert result.data["status"] == "success"
        ticket = await shown(client, hive, target)
        assert ticket["up_dependencies"] == ["b.new"]  # omission keeps dependencies
        assert ticket["down_dependencies"] == ["b.one"]
        assert (await shown(client, hive, "b.one"))["down_dependencies"] == []
        assert (await shown(client, hive, "b.one"))["up_dependencies"] == [target]
        assert (await shown(client, hive, "b.two"))["up_dependencies"] == []
        assert (await shown(client, hive, "b.new"))["down_dependencies"] == [target]

        result = await call(client, hive, "update_ticket", ticket_ids=target, **{up_name: clear, down_name: clear})
        assert not result.is_error, result.content
        assert result.data["status"] == "success"
        assert (await shown(client, hive, target))["up_dependencies"] == []
        assert (await shown(client, hive, target))["down_dependencies"] == []
        assert (await shown(client, hive, "b.new"))["down_dependencies"] == []
        assert (await shown(client, hive, "b.one"))["up_dependencies"] == []


@pytest.mark.parametrize("mode", ["create", "update", "batch"])
@pytest.mark.parametrize("direction", ["up", "down"])
@pytest.mark.parametrize("short,long", [([], []), (None, None), (["b.one"], ["b.one"]),
                                        (["b.one"], []), (None, []), ("null", "null")])
async def test_both_forms_refused_without_writes(dependency_hive, mode, direction, short, long):
    """Presence of both forms is an error even for equal, empty or null values."""
    hive = dependency_hive
    arguments = {f"{direction}_deps": short, f"{direction}_dependencies": long}
    if mode == "create":
        tool = "create_ticket"
        arguments.update(ticket_type="bee", title="Must not exist", hive="backend")
        other_direction = "down" if direction == "up" else "up"
        arguments[f"{other_direction}_deps"] = ["b.new"]  # no other relationship may be written
    else:
        tool = "update_ticket"
        arguments.update(ticket_ids=["b.tgt", "b.two"] if mode == "batch" else "b.tgt", status="changed")
    before = tree_snapshot(hive)
    async with Client(mcp) as client:
        result = await call(client, hive, tool, **arguments)
    assert result.is_error
    message = " ".join(content.text for content in result.content if content.type == "text")
    assert f"{direction}_deps" in message and f"{direction}_dependencies" in message
    assert "mutually exclusive" in message
    assert tree_snapshot(hive) == before


@pytest.mark.parametrize("up_name", ["up_deps", "up_dependencies"])
@pytest.mark.parametrize("down_name", ["down_deps", "down_dependencies"])
@pytest.mark.parametrize("value", [[], None, "null"], ids=["empty", "null", "null-text"])
async def test_create_without_dependencies(dependency_hive, up_name, down_name, value):
    """Both directions accept null, exact null text and [] with every spelling combination."""
    async with Client(mcp) as client:
        result = await call(client, dependency_hive, "create_ticket", ticket_type="bee", title="No deps",
                            hive="backend", **{up_name: value, down_name: value})
        assert not result.is_error, result.content
        assert result.data["status"] == "success"
        ticket = await shown(client, dependency_hive, result.data["ticket_id"])
    assert ticket["up_dependencies"] == ticket["down_dependencies"] == []


@pytest.mark.parametrize("field", ["up_deps", "down_deps", "up_dependencies", "down_dependencies"])
@pytest.mark.parametrize("tool", ["create_ticket", "update_ticket"])
@pytest.mark.parametrize("value", ['["b.x"]', "[]", "Null", " null", '"null"', [1]],
                         ids=["stringified-list", "stringified-empty", "capitalized-null", "padded-null",
                              "quoted-null", "non-string-item"])
async def test_invalid_dependency_input_without_writes(dependency_hive, field, tool, value):
    hive = dependency_hive
    arguments = ({"ticket_type": "bee", "title": "Invalid", "hive": "backend"}
                 if tool == "create_ticket" else {"ticket_ids": "b.tgt", "status": "changed"})
    before = tree_snapshot(hive)
    async with Client(mcp) as client:
        result = await call(client, hive, tool, **arguments, **{field: value})
    assert result.is_error
    assert tree_snapshot(hive) == before


@pytest.mark.parametrize("field", ["up_deps", "down_deps", "up_dependencies", "down_dependencies"])
@pytest.mark.parametrize("value", [["b.one"], "null"], ids=["list", "null-text"])
async def test_batch_dependency_fields_still_refused(dependency_hive, field, value):
    hive = dependency_hive
    before = tree_snapshot(hive)
    async with Client(mcp) as client:
        result = await call(client, hive, "update_ticket", ticket_ids=["b.tgt", "b.two"],
                            status="changed", **{field: value})
    assert not result.is_error, result.content
    assert result.data["error_type"] == "invalid_field"
    assert tree_snapshot(hive) == before


@pytest.mark.parametrize("tool_name", ["create_ticket", "update_ticket"])
async def test_dependency_schema(tool_name):
    async with Client(mcp) as client:
        tool = next(tool for tool in await client.list_tools() if tool.name == tool_name)
    for name in ("up_deps", "down_deps", "up_dependencies", "down_dependencies"):
        schema = tool.inputSchema["properties"][name]
        assert name not in tool.inputSchema.get("required", [])
        assert "default" not in schema  # an omitted value must remain distinguishable from null
        assert schema["anyOf"] == [{"items": {"type": "string"}, "type": "array"}, {"type": "null"}]
        alias = (name.replace("_deps", "_dependencies") if name.endswith("_deps")
                 else name.replace("_dependencies", "_deps"))
        # Newer FastMCP moves Args documentation into individual schema properties.
        assert alias in schema.get("description", "") or (name in tool.description and alias in tool.description)
