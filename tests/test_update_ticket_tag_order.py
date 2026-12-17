"""b.syj: CLI and registered MCP updates replace tags, remove, then add.

Cover overlap with present/absent tags, both CLI flag orders, string/list MCP
IDs, mixed-state batches, and full replacement before incremental operations.
Core tag-operation pins remain in test_mcp_server.py and test_mcp_ticket_ops.py.
"""

import asyncio
import json

import pytest
from fastmcp import Client

from src.mcp_server import mcp
from tests.helpers import cli_success, write_ticket_file


async def test_update_ticket_served_description_states_tag_order():
    """MCP tools/list tells callers the tag operation order and overlap result."""
    async with Client(mcp) as client:
        tools = await client.list_tools()
    tool = next(tool for tool in tools if tool.name == "update_ticket")
    description = " ".join(tool.description.split())
    assert "Per ticket: `tags` full replace first, then `remove_tags`, then `add_tags`." in description
    assert "A tag in both `add_tags` and `remove_tags` ends up present." in description


async def _mcp_call(root, tool, **arguments):
    """Call the registered tool with real argument validation and explicit scope."""
    async with Client(mcp) as client:
        result = await client.call_tool(tool, {"repo_root": str(root), **arguments})
    assert not result.is_error
    assert result.data["status"] == "success"
    return result.data


@pytest.mark.parametrize("via,shape,present,remove_first,replace", [
    pytest.param(via, shape, present, remove_first, replace, id=f"{name}-{suffix}")
    for via, shape, present, remove_first, name in [
        ("cli", "single", True, True, "cli-single-remove-add"),
        ("cli", "single", True, False, "cli-single-add-remove"),
        ("cli", "single", False, True, "cli-single-absent"),
        ("cli", "batch", True, True, "cli-batch"),
        ("mcp", "string", True, True, "mcp-single-string"),
        ("mcp", "list", False, True, "mcp-single-list-absent"),
        ("mcp", "batch", True, True, "mcp-batch"),
    ]
    for replace, suffix in [(False, "existing-tags"), (True, "full-replace")]
    if not replace or shape in {"single", "string"}  # Full replacement is single mode only.
])
def test_update_ticket_keeps_tag_in_both_lists(
    hive_env, cli_runner, via, shape, present, remove_first, replace,
):
    """Additions win, unrelated tags survive, and removal still removes other tags."""
    root, hive, _ = hive_env
    tag = "thinking_level:medium"
    ids = ["b.abc", "b.xyz"] if shape == "batch" else ["b.abc"]
    for index, ticket_id in enumerate(ids):
        tags = ["approved:yes", "priority:1", "drop"]
        if present and index == 0:
            tags.append(tag)
        write_ticket_file(hive, ticket_id, tags=tags)

    fields = {"remove_tags": [tag, "drop"], "add_tags": [tag, "new", "new"]}
    if replace:
        fields["tags"] = ["replacement", "drop", tag]
    if via == "cli":
        names = ["remove_tags", "add_tags"] if remove_first else ["add_tags", "remove_tags"]
        if replace:
            names.append("tags")  # Flag order does not override the operation order.
        flags = [arg for name in names for arg in (f"--{name.replace('_', '-')}", json.dumps(fields[name]))]
        result = cli_success(cli_runner, "update-ticket", "--ids", *ids, *flags)
        shown = cli_success(cli_runner, "show-ticket", "--ids", *ids)
    else:
        targets = ids[0] if shape == "string" else ids
        result = asyncio.run(_mcp_call(root, "update_ticket", ticket_ids=targets, **fields))
        shown = asyncio.run(_mcp_call(root, "show_ticket", ticket_ids=ids))

    assert set(result["updated"]) == set(ids)
    assert result["not_found"] == []
    assert result["failed"] == []
    assert {ticket["ticket_id"] for ticket in shown["tickets"]} == set(ids)
    expected = (["replacement"] if replace else ["approved:yes", "priority:1"]) + [tag, "new"]
    for ticket in shown["tickets"]:
        assert ticket["tags"] == expected
