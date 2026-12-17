"""Whole-line append semantics through CLI and the registered MCP tool.

Default append/file behavior is also covered by test_body_file_verbatim.py;
archive misses stay in test_append_ticket_archive_hints.py.
"""

import asyncio
import io
import json
from dataclasses import asdict
from pathlib import Path

import pytest
from fastmcp import Client

from src import mcp_server, writer
from src.paths import compute_ticket_path
from src.reader import read_ticket
from src.sting import _CLI_REFERENCE
from tests.helpers import make_ticket


@pytest.fixture(params=["cli", "mcp"])
def append(request, cli_runner):
    async def call_mcp(kwargs):
        async with Client(mcp_server.mcp, roots=[Path.cwd().as_uri()]) as client:
            result = await client.call_tool("append_ticket_body", kwargs)
            assert not result.is_error
            return json.loads(result.content[0].text)

    def call(**kwargs):
        if request.param == "mcp":
            return asyncio.run(call_mcp(kwargs))
        argv = ["append-ticket-body", "--ticket-id", kwargs.pop("ticket_id")]
        if kwargs.pop("line", False):
            argv.append("--line")
        for key, value in kwargs.items():
            argv += ["--" + key.replace("_", "-"), value]
        stdout, code = cli_runner(argv)
        assert code == 0, stdout
        return json.loads(stdout)
    return call


@pytest.mark.parametrize("line", [False, True], ids=["default", "line"])
@pytest.mark.parametrize("source", ["inline", "file"])
@pytest.mark.parametrize("body,chunk,expected", [
    pytest.param("x", "- a", "x\n- a", id="missing-newline"),
    pytest.param("x\n", "- a", "x\n- a", id="existing-newline"),
    pytest.param("", "- a", "- a", id="empty-body"),
    pytest.param("x", "", "x", id="empty-chunk"),
    pytest.param("x\n\n", "  a\n", "x\n\n  a\n", id="keep-whitespace"),
    pytest.param("x", "\na\n", "x\n\na\n", id="keep-leading-newline"),
])
def test_append_line(append, make_hive, tmp_path, source, line, body, chunk, expected):
    hive = make_hive()
    fields = asdict(make_ticket(tags=["keep"], priority=2))
    fields.pop("body")
    writer.write_ticket_file("b.abc", "bee", fields, body, hive_name="test_hive")
    path = compute_ticket_path("b.abc", hive)
    before = path.read_bytes(), path.stat().st_mtime_ns
    if source == "inline":
        args = {"chunk": chunk}
    else:
        file = tmp_path / "chunk.txt"
        file.write_text(chunk, encoding="utf-8")
        args = {"chunk_file": str(file)}
    result = append(ticket_id="b.abc", **args, **({"line": True} if line else {}))
    assert result == {"status": "success", "appended": ["b.abc"], "not_found": [], "failed": []}
    ticket = read_ticket("b.abc", file_path=path)
    assert ticket.body == (expected if line else body + chunk)
    assert ticket.tags == ["keep"] and ticket.priority == 2
    if not chunk:
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before


def test_successive_lines_then_continue_line(append, make_hive):
    hive = make_hive()
    fields = asdict(make_ticket())
    fields.pop("body")
    writer.write_ticket_file("b.abc", "bee", fields, "x", hive_name="test_hive")
    for chunk in ("- a", "- b"):
        append(ticket_id="b.abc", chunk=chunk, line=True)
    append(ticket_id="b.abc", chunk=" continued", line=False)
    assert read_ticket("b.abc", file_path=compute_ticket_path("b.abc", hive)).body == "x\n- a\n- b continued"


def test_line_from_stdin(cli_runner, make_hive, monkeypatch):
    hive = make_hive()
    fields = asdict(make_ticket())
    fields.pop("body")
    writer.write_ticket_file("b.abc", "bee", fields, "x", hive_name="test_hive")
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(b"literal \\n\n")))
    stdout, code = cli_runner(["append-ticket-body", "--ids", "b.abc", "--chunk-file", "-", "--line"])
    assert code == 0, stdout
    assert read_ticket("b.abc", file_path=compute_ticket_path("b.abc", hive)).body == "x\nliteral \\n\n"


@pytest.mark.parametrize("source", ["inline", "file"])
def test_line_keeps_source_escape_rules(append, make_hive, tmp_path, source):
    hive = make_hive()
    fields = asdict(make_ticket())
    fields.pop("body")
    writer.write_ticket_file("b.abc", "bee", fields, "x", hive_name="test_hive")
    chunk = "a\\n\\tb"
    if source == "file":
        file = tmp_path / "chunk.txt"
        file.write_text(chunk, encoding="utf-8")
        args = {"chunk_file": str(file)}
    else:
        args = {"chunk": chunk}
    append(ticket_id="b.abc", line=True, **args)
    expected = "x\na\\n\\tb" if source == "file" else "x\na\n\tb"
    assert read_ticket("b.abc", file_path=compute_ticket_path("b.abc", hive)).body == expected


@pytest.mark.asyncio
async def test_public_help(cli_runner):
    text, code = cli_runner(["append-ticket-body", "--help"])
    assert code == 0
    for term in ("--line", "without --line", "show-ticket", "edit-ticket-body"):
        assert term in text
    assert "--line" in _CLI_REFERENCE
    async with Client(mcp_server.mcp) as client:
        tool = next(tool for tool in await client.list_tools() if tool.name == "append_ticket_body")
    assert tool.inputSchema["properties"]["line"] == {"type": "boolean", "default": False}
    for term in ("line: true", "show_ticket", "edit_ticket_body", "earlier chunk"):
        assert term in tool.description
