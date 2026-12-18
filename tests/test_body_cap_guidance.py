"""b.qmw: actionable oversize refusals, unchanged error shapes and MCP schemas.

Cross-tool contracts live here; individual body/file/edit behavior stays in its
existing suites. The schema fixture was captured from real bees registration at
6f5b9541daa7ce06491b0b5077dbe88a73cfa12c with fastmcp 3.0.2/pydantic 2.12.5.
"""

import json
from pathlib import Path

import pytest
from fastmcp import Client

from src import mcp_server
from src.constants import BODY_MAX_LENGTH
from src.reader import read_ticket
from tests.helpers import run_cli_capture_both, tree_snapshot, write_ticket_file


@pytest.fixture
def cap_target(hive_env):
    root, hive, name = hive_env
    path = write_ticket_file(hive, "b.abc", body="original")
    return root, name, path


def assert_guidance(message, field, file_route, append_route=None):
    assert field in message
    assert "10001" in message
    assert "10000" in message
    assert "cap" in message
    assert file_route in message
    if append_route:
        assert message.index(file_route) < message.index(append_route)
        assert "stub" in message
    elif field in ("old", "new"):
        assert "split" in message.lower()
        assert "shorter unique" in message
        assert "update-ticket --body-file" in message
        assert "update_ticket body_file" in message
    else:
        assert "split" in message.lower()


@pytest.mark.parametrize("command,flag", [
    pytest.param("create-ticket", "--body", id="create-body"),
    pytest.param("update-ticket", "--body", id="update-body"),
    pytest.param("append-ticket-body", "--chunk", id="append-chunk"),
    *[pytest.param("edit-ticket-body", flag, id=f"edit-{flag[2:]}")
      for flag in ("--old", "--new", "--old-file", "--new-file")],
])
def test_cli_oversize_guidance(cap_target, tmp_path, capsys, mock_global_bees_dir, command, flag):
    root, hive, _ = cap_target
    big = "☃" * (BODY_MAX_LENGTH + 1)
    if flag.endswith("-file"):
        source = tmp_path / "oversize.txt"
        source.write_text(big, encoding="utf-8")
        value = str(source)
    else:
        value = big
    if command == "create-ticket":
        argv = [command, "--ticket-type", "bee", "--title", "refused", "--hive", hive, flag, value]
    elif command == "update-ticket":
        argv = [command, "--ids", "b.abc", flag, value]
    elif command == "append-ticket-body":
        argv = [command, "--ticket-id", "b.abc", flag, value]
    else:
        other = ["--new", "replacement"] if "old" in flag else ["--old", "original"]
        argv = [command, "--ticket-id", "b.abc", flag, value, *other]
    before = tree_snapshot(root), tree_snapshot(mock_global_bees_dir)
    capsys.readouterr()
    stdout, stderr, code = run_cli_capture_both(argv, capsys)
    assert code == 1
    assert (tree_snapshot(root), tree_snapshot(mock_global_bees_dir)) == before
    if command == "edit-ticket-body":
        assert stderr == ""
        result = json.loads(stdout)
        assert result["status"] == "error"
        assert result["error_type"] == "invalid_argument"
        assert_guidance(result["message"], "old" if "old" in flag else "new", "update-ticket --body-file")
    else:
        assert stdout == ""
        assert stderr.startswith("Error: ")
        assert len(stderr.splitlines()) == 1
        assert_guidance(stderr, flag, "--body-file" if flag == "--body" else "--chunk-file",
                        "append-ticket-body" if flag == "--body" else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,field", [
    pytest.param("create_ticket", "body", id="create-body"),
    pytest.param("update_ticket", "body", id="update-body"),
    pytest.param("append_ticket_body", "chunk", id="append-chunk"),
    pytest.param("edit_ticket_body", "old", id="edit-old"),
    pytest.param("edit_ticket_body", "new", id="edit-new"),
])
async def test_mcp_oversize_guidance(cap_target, mock_global_bees_dir, tool, field):
    root, hive, _ = cap_target
    arguments = {"repo_root": str(root)}
    if tool == "create_ticket":
        arguments.update(ticket_type="bee", title="refused", hive=hive)
    elif tool == "update_ticket":
        arguments.update(ticket_ids="b.abc")
    else:
        arguments.update(ticket_id="b.abc")
        if tool == "edit_ticket_body":
            arguments.update(old="original", new="replacement")
    arguments[field] = "☃" * (BODY_MAX_LENGTH + 1)
    before = tree_snapshot(root), tree_snapshot(mock_global_bees_dir)
    async with Client(mcp_server.mcp, roots=[root.as_uri()]) as client:
        result = await client.call_tool(tool, arguments, raise_on_error=False)
    assert (tree_snapshot(root), tree_snapshot(mock_global_bees_dir)) == before
    message = result.content[0].text
    if tool == "edit_ticket_body":
        assert not result.is_error
        error = json.loads(message)
        assert error["status"] == "error"
        assert error["error_type"] == "invalid_argument"
        assert_guidance(error["message"], field, "update_ticket body_file")
    else:
        assert result.is_error
        assert "type=string_too_long" in message
        assert "literal_error" not in message
        assert_guidance(message, field, "body_file" if field == "body" else "chunk_file",
                        "append_ticket_body" if field == "body" else None)


@pytest.mark.asyncio
async def test_all_advertised_mcp_input_schemas_match_main():
    async with Client(mcp_server.mcp) as client:
        schemas = {tool.name: tool.inputSchema for tool in await client.list_tools()}
    actual = (json.dumps(schemas, sort_keys=True, separators=(",", ":")) + "\n").encode()
    baseline = Path(__file__).with_name("fixtures") / "mcp_input_schemas_6f5b954.json"
    assert actual == baseline.read_bytes()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["create_ticket", "update_ticket", "append_ticket_body"])
async def test_registered_mcp_at_cap_passes(cap_target, tool):
    root, hive, path = cap_target
    body = "☃" * BODY_MAX_LENGTH
    arguments = {"repo_root": str(root)}
    if tool == "create_ticket":
        arguments.update(ticket_type="bee", title="at cap", hive=hive, body=body)
    elif tool == "update_ticket":
        arguments.update(ticket_ids="b.abc", body=body)
    else:
        arguments.update(ticket_id="b.abc", chunk=body)
    async with Client(mcp_server.mcp, roots=[root.as_uri()]) as client:
        result = await client.call_tool(tool, arguments)
        assert not result.is_error
        data = json.loads(result.content[0].text)
        assert data["status"] == "success"
        if tool == "create_ticket":
            shown = await client.call_tool("show_ticket", {"ticket_ids": [data["ticket_id"]], "repo_root": str(root)})
            assert json.loads(shown.content[0].text)["tickets"][0]["body"] == body
        else:
            expected = "original" + body if tool == "append_ticket_body" else body
            assert read_ticket("b.abc", file_path=path).body == expected
