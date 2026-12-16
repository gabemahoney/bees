"""Plain-text regex reads through CLI, MCP functions and the registered transport."""

import asyncio
import json
from dataclasses import asdict

import pytest
from fastmcp import Client

from src import mcp_server, writer
from src.reader import read_ticket
from tests.helpers import write_ticket_file


@pytest.fixture(params=["cli", "mcp"])
def show(request, cli_runner):
    def call(ids, match=None):
        if request.param == "mcp":
            return asyncio.run(mcp_server.show_ticket(ticket_ids=ids, match=match))
        argv = ["show-ticket", "--ids", *ids]
        if match is not None:
            argv += ["--match", match]
        stdout, code = cli_runner(argv)
        result = json.loads(stdout)
        assert code == (0 if result["status"] == "success" else 1)
        return result
    return call


@pytest.mark.parametrize("body,pattern,expected", [
    pytest.param("before red=1 blue=2 red=3 after", r"(red|blue)=\d", ["red=1", "blue=2", "red=3"],
                 id="all-full-matches-in-body-order"),
    pytest.param("before\nBEGIN\nfirst\nsecond\nEND\nafter", r"^BEGIN.*?END$",
                 ["BEGIN\nfirst\nsecond\nEND"], id="dotall-multiline"),
    pytest.param("one\ntwo\nthree", r"^\w+$", ["one", "two", "three"], id="line-anchors"),
    pytest.param("a\nb", r"(?-s:.)", ["a", "b"], id="disable-dotall"),
    pytest.param("a\nb\nc", r"(?-m:^b)|^c", ["c"], id="disable-multiline"),
    pytest.param("banana", "ana", ["ana"], id="non-overlapping"),
    pytest.param("Décisions ☃ Décisions", "Décisions|☃", ["Décisions", "☃", "Décisions"], id="unicode"),
    pytest.param("intro\n```\n## A\n```\n## A", r"^## A$", ["## A", "## A"], id="markup-is-plain-text"),
    pytest.param("x" * 72000 + "\nneedle\nend", "needle", ["needle"], id="long-body"),
    pytest.param("a a", r"(?=a)|a", ["a", "a"], id="skip-empty-matches"),
    pytest.param("a b", " ", [" "], id="whitespace-pattern"),
])
def test_matches_replace_only_body(show, make_hive, tmp_path, body, pattern, expected):
    reference = tmp_path / "spec.txt"
    reference.write_text("specification")
    path = write_ticket_file(make_hive(), "b.abc", body=body, tags=["keep"], priority=3,
                             reference_materials=[{"value": str(reference)}])
    before = path.read_bytes(), path.stat().st_mtime_ns
    full = show(["b.abc"])["tickets"][0]
    assert full["reference_materials"][0]["resolved"]["status"] == "success"
    result = show(["b.abc"], pattern)
    fields = {key: value for key, value in full.items() if key != "body"}
    assert result == {"status": "success", "tickets": [{**fields, "matches": expected}],
                      "not_found": [], "errors": []}
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert show(["b.abc"])["tickets"][0] == full


@pytest.mark.parametrize("body,pattern", [
    pytest.param("no match", "needle", id="absent-text"),
    pytest.param("", ".+", id="empty-body"),
    pytest.param("abc", "^|$", id="zero-width-anchors"),
    pytest.param("aaa", "(?=a)", id="zero-width-lookahead"),
    pytest.param("Needle", "needle", id="case-sensitive"),
])
def test_no_nonempty_match_is_per_ticket_error(show, make_hive, body, pattern):
    hive = make_hive()
    path = write_ticket_file(hive, "b.abc", body=body)
    fields = asdict(read_ticket("b.abc", file_path=path))
    fields.pop("body")
    writer.write_ticket_file("b.abc", "bee", fields, body, file_path=path)
    result = show(["b.abc", "b.xyz", "bad"], pattern)
    assert result["status"] == "success"
    assert result["tickets"] == []
    assert result["not_found"] == ["b.xyz"]
    error = next(error for error in result["errors"] if error["id"] == "b.abc")
    assert error["error_type"] == "invalid_argument"
    assert repr(pattern) in error["reason"]
    assert "no non-empty matches" in error["reason"]
    assert any(error["error_type"] == "invalid_ticket_id" for error in result["errors"])


def test_mixed_batch_keeps_matching_tickets(show, make_hive):
    hive = make_hive()
    write_ticket_file(hive, "b.abc", body="x=1 x=2")
    write_ticket_file(hive, "b.def", body="absent")
    write_ticket_file(hive, "b.ghi", body="x=3")
    result = show(["b.abc", "b.def", "b.ghi"], r"x=\d")
    assert [ticket["matches"] for ticket in result["tickets"]] == [["x=1", "x=2"], ["x=3"]]
    assert [error["id"] for error in result["errors"]] == ["b.def"]


@pytest.mark.parametrize("pattern,body,expected", [
    pytest.param("(?-s:^#+ .*$)", "intro\n# Alpha\nfirst\n## Beta\nsecond\n### Gamma\nlast",
                 ["# Alpha", "## Beta", "### Gamma"], id="heading-lines"),
    pytest.param(r"^## Progress.*?(?=^## |\Z)", "intro\n## Progress\nfirst\nsecond\n## Next\nomit",
                 ["## Progress\nfirst\nsecond\n"], id="lazy-to-next-line"),
    pytest.param(r"^## Progress.*?(?=^## |\Z)", "intro\n## Progress\nfirst\nsecond",
                 ["## Progress\nfirst\nsecond"], id="lazy-to-body-end"),
])
def test_body_patterns_from_help(show, make_hive, cli_runner, pattern, body, expected):
    help_text, code = cli_runner(["show-ticket", "--help"])
    assert code == 0
    assert pattern in help_text
    write_ticket_file(make_hive(), "b.abc", body=body)
    result = show(["b.abc"], pattern)
    assert result["tickets"][0]["matches"] == expected


@pytest.mark.parametrize("pattern", [
    pytest.param("", id="empty-pattern"),
    pytest.param("[", id="unterminated-character-class"),
    pytest.param("(?z)", id="unknown-flag"),
    pytest.param("(?P<x>a)(?P<x>b)", id="duplicate-group-name"),
    pytest.param("a{99999999999999999999}", id="oversized-repeat"),
    pytest.param("(" * 500, id="unterminated-nested-pattern"),
])
def test_invalid_pattern_fails_request(show, make_hive, pattern):
    write_ticket_file(make_hive(), "b.abc", body="text")
    result = show(["b.abc", "b.xyz"], pattern)
    assert result["status"] == "error"
    assert result["error_type"] == "invalid_argument"
    assert "match" in result["message"]
    assert "tickets" not in result


@pytest.mark.parametrize("pattern", [
    pytest.param(1, id="integer"),
    pytest.param(True, id="boolean"),
    pytest.param({}, id="object"),
    pytest.param([], id="empty-list"),
    pytest.param(["text"], id="string-list"),
    pytest.param("", id="empty-pattern"),
    pytest.param("[", id="unterminated-character-class"),
    pytest.param("a{99999999999999999999}", id="oversized-repeat"),
    pytest.param("(" * 500, id="unterminated-nested-pattern"),
])
async def test_registered_mcp_invalid_arguments_are_structured(pattern, tmp_path):
    async with Client(mcp_server.mcp, roots=[tmp_path.as_uri()]) as client:
        result = await client.call_tool("show_ticket", {"ticket_ids": [], "match": pattern}, raise_on_error=False)
        assert not result.is_error
        assert result.data["status"] == "error"
        assert result.data["error_type"] == "invalid_argument"


@pytest.mark.parametrize("options", [
    pytest.param({}, id="omitted"),
    pytest.param({"match": None}, id="null"),
])
async def test_registered_mcp_omitted_or_null_returns_full_body(options, make_hive):
    path = write_ticket_file(make_hive(), "b.abc", body="plain text\nnext line")
    async with Client(mcp_server.mcp, roots=[path.parents[2].as_uri()]) as client:
        result = await client.call_tool("show_ticket", {"ticket_ids": ["b.abc"], **options})
        assert not result.is_error
        assert result.data["tickets"][0]["body"] == "plain text\nnext line"
        assert "matches" not in result.data["tickets"][0]


async def test_mcp_match_schema_and_transport(make_hive):
    path = write_ticket_file(make_hive(), "b.abc", body="BEGIN\nkeep\nEND omit BEGIN again END")
    async with Client(mcp_server.mcp, roots=[path.parents[2].as_uri()]) as client:
        tools = await client.list_tools()
        tool = next(tool for tool in tools if tool.name == "show_ticket")
        schema = tool.inputSchema["properties"]["match"]
        assert {"type": "string"} in schema["anyOf"]
        assert {"type": "null"} in schema["anyOf"]
        assert "(?-s:^#+ .*$)" in schema["description"]
        assert "(?-s)" in schema["description"]
        assert r"^## Progress.*?(?=^## |\Z)" in schema["description"]
        assert "match" not in tool.inputSchema["required"]
        assert "sections" not in tool.inputSchema["properties"]
        assert "match" in tool.description
        result = await client.call_tool("show_ticket", {"ticket_ids": ["b.abc"], "match": "BEGIN.*?END"})
        assert result.data["tickets"][0]["matches"] == ["BEGIN\nkeep\nEND", "BEGIN again END"]
        assert "body" not in result.data["tickets"][0]


def test_cli_help_and_single_pattern(cli_runner):
    stdout, code = cli_runner(["show-ticket", "--help"])
    assert code == 0
    assert "--match REGEX" in stdout
    assert "(?-s)" in stdout
    assert "--sections" not in stdout
    _, code = cli_runner(["show-ticket", "--ids", "b.abc", "--match", "one", "two"])
    assert code == 2
