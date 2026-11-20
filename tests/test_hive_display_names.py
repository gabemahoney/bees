"""Regression b.rzt: CLI and MCP hive options accept display and normalized names."""

import json

import pytest
from fastmcp import Client

from src.mcp_server import mcp
from src.reader import read_ticket
from tests.helpers import write_ticket_file


@pytest.fixture
def named_hive(isolated_bees_env):
    """Two target bees and a foreign bee matching the same undertaker query."""
    env = isolated_bees_env
    hive = env.create_hive("back_end", "Back End")
    other = env.create_hive("other", "Other")
    env.write_config()
    for ticket_id in ("b.abc", "b.def"):
        write_ticket_file(hive, ticket_id, body="original")
    write_ticket_file(other, "b.xyz", body="foreign")
    return hive, other


def assert_effect(operation, result, named_hive):
    """Check persisted effects, including undertaker's normalized-hive filter."""
    hive, other = named_hive
    assert result["status"] == "success", result
    if operation.startswith("update"):
        targets = ["b.abc", "b.def"] if operation == "update_batch" else ["b.abc"]
        if operation == "update_batch":
            assert result["updated"] == targets
            assert result["failed"] == result["not_found"] == []
        for ticket_id in targets:
            ticket = read_ticket(ticket_id, file_path=hive / ticket_id / f"{ticket_id}.md")
            assert ticket.tags == ["changed"]
    elif operation == "append":
        ticket = read_ticket("b.abc", file_path=hive / "b.abc" / "b.abc.md")
        assert ticket.body == "originalmore"
    elif operation.startswith("delete"):
        targets = ["b.abc", "b.def"] if operation == "delete_batch" else ["b.abc"]
        for ticket_id in targets:
            assert not (hive / ticket_id).exists()
        if operation == "delete_batch":
            assert set(result["deleted"]) == set(targets)
            assert result["failed"] == result["not_found"] == []
    else:
        assert result["archived_count"] == 2
        for ticket_id in ("b.abc", "b.def"):
            assert not (hive / ticket_id).exists()
        for guid in result["archived_guids"]:
            assert (hive / "cemetery" / f"b.{guid}" / f"b.{guid}.md").is_file()
    assert read_ticket("b.xyz", file_path=other / "b.xyz" / "b.xyz.md").body == "foreign"


@pytest.mark.parametrize("hive_name", ["Back End", "back_end"], ids=["display", "normalized"])
@pytest.mark.parametrize("operation", ["update_single", "update_batch", "append", "delete_batch", "undertaker"])
def test_cli_hive_name(operation, hive_name, named_hive, cli_runner):
    """Exercise actual CLI parsing, including single-ID update and list-only delete."""
    arguments = {
        "update_single": ["update-ticket", "--ids", "b.abc", "--add-tags", '["changed"]'],
        "update_batch": ["update-ticket", "--ids", "b.abc", "b.def", "--add-tags", '["changed"]'],
        "append": ["append-ticket-body", "--ticket-id", "b.abc", "--chunk", "more"],
        "delete_batch": ["delete-ticket", "--ids", "b.abc", "b.def"],
        "undertaker": ["undertaker", "--query-yaml", "{stages: [[type=bee]]}"],
    }
    stdout, exit_code = cli_runner([*arguments[operation], "--hive", hive_name])
    assert exit_code == 0, stdout
    assert_effect(operation, json.loads(stdout), named_hive)


@pytest.mark.parametrize("hive_name", ["Back End", "back_end"], ids=["display", "normalized"])
@pytest.mark.parametrize(
    "operation", ["update_single", "update_batch", "append", "delete_single", "delete_batch", "undertaker"]
)
async def test_mcp_hive_name(operation, hive_name, named_hive):
    """Call registered MCP tools, retaining string/list ID shapes through validation."""
    calls = {
        "update_single": ("update_ticket", {"ticket_ids": "b.abc", "add_tags": ["changed"]}),
        "update_batch": ("update_ticket", {"ticket_ids": ["b.abc", "b.def"], "add_tags": ["changed"]}),
        "append": ("append_ticket_body", {"ticket_id": "b.abc", "chunk": "more"}),
        "delete_single": ("delete_ticket", {"ticket_ids": "b.abc"}),
        "delete_batch": ("delete_ticket", {"ticket_ids": ["b.abc", "b.def"]}),
        "undertaker": ("undertaker", {"query_yaml": "{stages: [[type=bee]]}"}),
    }
    tool, arguments = calls[operation]
    async with Client(mcp) as client:
        result = await client.call_tool(
            tool, {"repo_root": str(named_hive[0].parent), "hive": hive_name, **arguments}, raise_on_error=False
        )
    assert not result.is_error, result
    assert_effect(operation, result.data, named_hive)
