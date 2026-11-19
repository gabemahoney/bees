"""b.g27: single update/append malformed-ID errors across core, CLI and MCP.

Kept together here because the general ticket-operation test modules already
exceed the test guide's file-size limit.
"""

import json

import pytest
from fastmcp import Client

from src.mcp_ticket_ops import _append_ticket_body, _update_ticket
from tests.helpers import tree_snapshot, write_ticket_file


@pytest.mark.parametrize("bad_id", [
    pytest.param("nodot", id="no_dot"),
    pytest.param("x.abc", id="unknown_prefix"),
    pytest.param("tq.abc", id="non_numeric_tier"),
])
@pytest.mark.parametrize("operation", ["update", "append"])
class TestSingleTicketMalformedIds:
    """An explicit hive must return the same ticket_not_found JSON as no hive."""

    @pytest.fixture
    def hive(self, isolated_bees_env):
        hive_dir = isolated_bees_env.create_hive("test")
        isolated_bees_env.write_config()
        write_ticket_file(hive_dir, "b.abc", body="Keep this body")
        return hive_dir

    async def test_core_matches_no_hive(self, hive, bad_id, operation):
        """The string-ID core path returns a structured error without writes."""
        before = tree_snapshot(hive)
        if operation == "update":
            async def call(**kwargs):
                return await _update_ticket(ticket_ids=bad_id, add_tags=["x"], **kwargs)
        else:
            async def call(**kwargs):
                return await _append_ticket_body(ticket_id=bad_id, chunk="more", **kwargs)

        expected = await call()
        assert expected["status"] == "error"
        assert expected["error_type"] == "ticket_not_found"
        assert await call(hive_name="test") == expected
        assert tree_snapshot(hive) == before

    def test_cli_matches_no_hive(self, hive, cli_runner, bad_id, operation):
        """CLI errors remain JSON on stdout with exit 1 and no writes."""
        before = tree_snapshot(hive)
        args = (
            ["update-ticket", "--ids", bad_id, "--add-tags", '["x"]']
            if operation == "update"
            else ["append-ticket-body", "--ticket-id", bad_id, "--chunk", "more"]
        )
        stdout, exit_code = cli_runner(args)
        expected = json.loads(stdout)
        assert exit_code == 1
        assert expected["error_type"] == "ticket_not_found"

        stdout, exit_code = cli_runner([*args, "--hive", "test"])

        assert exit_code == 1
        assert json.loads(stdout) == expected
        assert tree_snapshot(hive) == before

    async def test_mcp_matches_no_hive(self, hive, bad_id, operation):
        """MCP returns application error JSON rather than a tool exception."""
        from src.mcp_server import mcp

        before = tree_snapshot(hive)
        tool, arguments = (
            ("update_ticket", {"ticket_ids": bad_id, "add_tags": ["x"]})
            if operation == "update"
            else ("append_ticket_body", {"ticket_id": bad_id, "chunk": "more"})
        )
        arguments["repo_root"] = str(hive.parent)
        async with Client(mcp) as client:
            expected = await client.call_tool(tool, arguments, raise_on_error=False)
            result = await client.call_tool(tool, {**arguments, "hive": "test"}, raise_on_error=False)

        assert not expected.is_error
        assert expected.data["status"] == "error"
        assert expected.data["error_type"] == "ticket_not_found"
        assert not result.is_error
        assert result.data == expected.data
        assert tree_snapshot(hive) == before
