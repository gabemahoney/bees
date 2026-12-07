"""Section selection through CLI, MCP functions and the MCP transport."""

import asyncio
import json

import pytest
from fastmcp import Client

from src import mcp_server
from tests.helpers import write_ticket_file


@pytest.fixture(params=["cli", "mcp"])
def show(request, cli_runner):
    def call(ids, sections=None):
        if request.param == "mcp":
            return asyncio.run(mcp_server.show_ticket(ticket_ids=ids, sections=sections))
        argv = ["show-ticket", "--ids", *ids]
        if sections:
            argv += ["--sections", *sections]
        stdout, code = cli_runner(argv)
        result = json.loads(stdout)
        assert code == (0 if result["status"] == "success" else 1)
        return result
    return call


@pytest.mark.parametrize("body,sections,expected", [
    pytest.param("intro\n## A\nfirst\n### nested\nkeep\n## B\nlast", ["A"],
                 "## A\nfirst\n### nested\nkeep\n", id="nested-and-preamble"),
    pytest.param("## A\none\n## B\ntwo\n## C\nthree", ["C", "A", "A"],
                 "## A\none\n## C\nthree", id="body-order-no-duplicates"),
    pytest.param("## A\none\n## B\ntwo\n## A\nthree", ["A"],
                 "## A\none\n## A\nthree", id="repeated-heading"),
    pytest.param("## A\n## B\n", ["A"], "## A\n", id="empty-section"),
    pytest.param("## Décisions\n☃\n## Other\nno", ["Décisions"],
                 "## Décisions\n☃\n", id="unicode"),
    pytest.param("## A\n" + "x" * 72000 + "\n## B\nsmall", ["B"],
                 "## B\nsmall", id="long-body"),
    pytest.param("## A\n```md\n## B\n```\n~~~\n## B\n~~~\n## C\nend", ["A"],
                 "## A\n```md\n## B\n```\n~~~\n## B\n~~~\n", id="fenced-headings"),
    pytest.param("## A\nkeep\n## B\nend", [], "## A\nkeep\n## B\nend", id="empty-selection"),
])
def test_selected_body(show, make_hive, body, sections, expected):
    path = write_ticket_file(make_hive(), "b.abc", body=body, tags=["keep"], priority=3)
    before = path.read_bytes(), path.stat().st_mtime_ns
    full = show(["b.abc"])["tickets"][0]
    result = show(["b.abc"], sections)
    assert result == {"status": "success", "tickets": [{**full, "body": expected}],
                      "not_found": [], "errors": []}
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert show(["b.abc"])["tickets"][0] == full


@pytest.mark.parametrize("body,sections,missing", [
    ("## A\nyes", ["a"], "a"),
    ("## A\nyes", ["A", "Absent"], "Absent"),
    ("no headings", ["A"], "A"),
    ("", ["A"], "A"),
    ("```\n## A\n```", ["A"], "A"),
    ("### A\ntext\n## Abc\ntext", ["A"], "A"),
])
def test_missing_heading_is_per_ticket_error(show, make_hive, body, sections, missing):
    hive = make_hive()
    write_ticket_file(hive, "b.abc", body=body)
    write_ticket_file(hive, "b.def", body="\n".join(f"## {s}\nfound" for s in sections))
    result = show(["b.abc", "b.def", "b.xyz", "bad"], sections)
    assert result["status"] == "success"
    assert [ticket["ticket_id"] for ticket in result["tickets"]] == ["b.def"]
    assert result["not_found"] == ["b.xyz"]
    error = next(error for error in result["errors"] if error["id"] == "b.abc")
    assert error["error_type"] == "invalid_argument"
    assert missing in error["reason"]
    assert "matched 0 times" in error["reason"]


@pytest.mark.parametrize("sections", ["A", 1, {}, [1], [None], [""]])
async def test_invalid_section_arguments(sections, tmp_path):
    async with Client(mcp_server.mcp, roots=[tmp_path.as_uri()]) as client:
        result = await client.call_tool(
            "show_ticket", {"ticket_ids": [], "sections": sections}, raise_on_error=False,
        )
        assert not result.is_error
        assert result.data["status"] == "error"
        assert result.data["error_type"] == "invalid_argument"


@pytest.mark.parametrize("sections", [None, []])
async def test_registered_mcp_accepts_no_selection(sections, tmp_path):
    async with Client(mcp_server.mcp, roots=[tmp_path.as_uri()]) as client:
        result = await client.call_tool("show_ticket", {"ticket_ids": [], "sections": sections})
        assert not result.is_error
        assert result.data == {"status": "success", "tickets": [], "not_found": [], "errors": []}


async def test_mcp_sections_schema_and_transport(make_hive):
    path = write_ticket_file(make_hive(), "b.abc", body="## A\nkeep\n## B\nomit")
    async with Client(mcp_server.mcp, roots=[path.parents[2].as_uri()]) as client:
        tools = await client.list_tools()
        tool = next(tool for tool in tools if tool.name == "show_ticket")
        schema = tool.inputSchema["properties"]["sections"]
        assert {"type": "array", "items": {"type": "string"}} in schema["anyOf"]
        assert {"type": "null"} in schema["anyOf"]
        assert "sections" not in tool.inputSchema["required"]
        assert "sections" in tool.description
        result = await client.call_tool("show_ticket", {"ticket_ids": ["b.abc"], "sections": ["A"]})
        assert result.data["tickets"][0]["body"] == "## A\nkeep\n"


def test_cli_repeated_sections_flag(cli_runner, make_hive):
    write_ticket_file(make_hive(), "b.abc", body="## A\nkeep\n## B\nalso\n## C\nomit")
    stdout, code = cli_runner(["show-ticket", "--ids", "b.abc", "--sections", "B", "--sections", "A"])
    assert code == 0
    assert json.loads(stdout)["tickets"][0]["body"] == "## A\nkeep\n## B\nalso\n"
