"""Exact body edits over CLI and MCP: matching, literal text, caps and safe failures.

General writer filesystem behavior is in test_writer_factory.py; queen routing
is in test_queen_cross_scope_ticket_writes.py. Use real files for edit outcomes.
"""

import asyncio
import json
import threading
from dataclasses import asdict

import pytest
from fastmcp import Client

from src import mcp_server, writer
from src.constants import BODY_MAX_LENGTH
from src.reader import read_ticket
from tests.helpers import write_ticket_file


@pytest.fixture(params=["cli", "mcp"])
def edit(request, cli_runner):
    def call(old, new, *, replace_all=False, ticket_id="b.abc", hive=None):
        if request.param == "mcp":
            return asyncio.run(mcp_server.edit_ticket_body(
                ticket_id, old, new, replace_all=replace_all, hive=hive,
            ))
        argv = ["edit-ticket-body", "--ticket-id", ticket_id, "--old", old, "--new", new]
        if replace_all:
            argv.append("--replace-all")
        if hive is not None:
            argv += ["--hive", hive]
        stdout, code = cli_runner(argv)
        result = json.loads(stdout)
        assert code == (0 if result["status"] == "success" else 1)
        return result
    return call


@pytest.mark.parametrize("body,old,new,all_matches,expected,count", [
    pytest.param("## Decisions\n- agreed\n## Notes\nkeep", "- agreed", "- agreed\n- added", False,
                 "## Decisions\n- agreed\n- added\n## Notes\nkeep", 1, id="section-insert"),
    pytest.param("before line after", "line", "edited", False, "before edited after", 1, id="replace"),
    pytest.param("delete me", "delete me", "", False, "", 1, id="explicit-delete"),
    pytest.param("x / x", "x", "☃", True, "☃ / ☃", 2, id="all"),
    pytest.param("aaa", "aa", "b", False, "ba", 1, id="non-overlapping"),
    pytest.param("  \\n\n\\t \n", "\\n\n\\t", "\\t\n\\n", False,
                 "  \\t\n\\n \n", 1, id="literal-backslashes-whitespace"),
    pytest.param("☃" * BODY_MAX_LENGTH, "☃" * BODY_MAX_LENGTH, "a" * BODY_MAX_LENGTH,
                 False, "a" * BODY_MAX_LENGTH, 1, id="unicode-at-cap"),
    pytest.param("prefix " * 2000 + "target", "target", "new", False,
                 "prefix " * 2000 + "new", 1, id="long-total-body"),
])
def test_edit_body(edit, make_hive, body, old, new, all_matches, expected, count):
    hive = make_hive()
    path = write_ticket_file(hive, "b.abc", body=body, tags=["keep"], priority=2)
    # The hand-written-layout helper has no separator/final newline framing.
    # Seed through the production writer to retain a body's final newline too.
    fields = asdict(read_ticket("b.abc", file_path=path))
    fields.pop("body")
    writer.write_ticket_file("b.abc", "bee", fields, body, file_path=path)
    before = asdict(read_ticket("b.abc", file_path=path))
    result = edit(old, new, replace_all=all_matches, hive="Test Hive")
    assert result == {"status": "success", "updated": ["b.abc"], "replacements": count,
                      "not_found": [], "failed": []}
    after = asdict(read_ticket("b.abc", file_path=path))
    assert after.pop("body") == expected
    before.pop("body")
    assert after == before


@pytest.mark.parametrize("body,old,new,replace_all", [
    pytest.param("abc", "missing", "new", False, id="missing"),
    pytest.param("abc", "missing", "new", True, id="missing-with-all"),
    pytest.param("x x", "x", "new", False, id="ambiguous"),
    pytest.param("abc", "", "new", False, id="empty-old"),
    pytest.param("", "x", "new", False, id="empty-body"),
    pytest.param("abc", "a" * (BODY_MAX_LENGTH + 1), "new", False, id="old-over-cap"),
    pytest.param("abc", "a", "a" * (BODY_MAX_LENGTH + 1), False, id="new-over-cap"),
])
def test_invalid_edit_never_writes(edit, make_hive, body, old, new, replace_all):
    path = write_ticket_file(make_hive(), "b.abc", body=body)
    before = path.read_bytes(), path.stat().st_mtime_ns
    result = edit(old, new, replace_all=replace_all)
    assert result["status"] == "error"
    assert result["error_type"] == "invalid_argument"
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert not list(path.parent.glob(".*.tmp"))


@pytest.mark.parametrize("ticket_id,hive,error", [
    pytest.param("b.xyz", None, "ticket_not_found", id="missing-id"),
    pytest.param("bad", "test_hive", "ticket_not_found", id="malformed-id"),
    pytest.param("b.abc", "unknown", "hive_not_found", id="unknown-hive"),
])
def test_missing_targets(edit, make_hive, ticket_id, hive, error):
    path = write_ticket_file(make_hive(), "b.abc", body="original")
    before = path.read_bytes()
    assert edit("original", "new", ticket_id=ticket_id, hive=hive)["error_type"] == error
    assert path.read_bytes() == before


def test_child_edit_preserves_parent(edit, make_hive):
    parent = write_ticket_file(make_hive(), "b.abc", children=["t1.abc.de"])
    path = write_ticket_file(parent.parent, "t1.abc.de", type="t1", parent="b.abc", body="original")
    before = parent.read_bytes()
    assert edit("original", "edited", ticket_id="t1.abc.de")["status"] == "success"
    ticket = read_ticket("t1.abc.de", file_path=path)
    assert ticket.body == "edited"
    assert ticket.parent == "b.abc"
    assert parent.read_bytes() == before


def test_archived_ticket_is_unchanged(edit, make_hive):
    path = write_ticket_file(make_hive() / "cemetery", "b.xyz", body="original")
    before = path.read_bytes(), path.stat().st_mtime_ns
    assert edit("original", "edited", ticket_id="b.xyz")["error_type"] == "ticket_not_found"
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


def test_identical_replacement_is_noop(edit, make_hive):
    path = write_ticket_file(make_hive(), "b.abc", body="keep")
    before = path.read_bytes(), path.stat().st_mtime_ns
    assert edit("keep", "keep")["status"] == "success"
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


@pytest.mark.parametrize("change", ["body", "metadata", "delete"])
def test_concurrent_change_is_preserved(edit, make_hive, monkeypatch, change):
    path = write_ticket_file(make_hive(), "b.abc", body="original")
    original_serializer = writer.serialize_frontmatter
    competing_bytes = None

    def serialize_after_competing_write(data):
        nonlocal competing_bytes
        monkeypatch.setattr(writer, "serialize_frontmatter", original_serializer)
        if change == "delete":
            path.unlink()
        else:
            ticket = read_ticket("b.abc", file_path=path)
            fields = asdict(ticket)
            body = fields.pop("body")
            if change == "metadata":
                fields["title"] = "Another writer's title"
            else:
                body = "Another writer's body"
            writer.write_ticket_file("b.abc", "bee", fields, body, file_path=path)
            competing_bytes = path.read_bytes()
        return original_serializer(data)

    monkeypatch.setattr(writer, "serialize_frontmatter", serialize_after_competing_write)
    result = edit("original", "my edit")
    assert result["error_type"] == "concurrent_modification"
    assert (path.read_bytes() if path.exists() else None) == competing_bytes
    assert not list(path.parent.glob(".*.tmp"))


@pytest.mark.parametrize("failure", ["read", "write"])
def test_io_failure_is_structured(edit, make_hive, monkeypatch, failure):
    path = write_ticket_file(make_hive(), "b.abc", body="original")
    before = path.read_bytes()

    def fail(*args, **kwargs):
        raise OSError("injected I/O failure")

    if failure == "read":
        monkeypatch.setattr("src.mcp_ticket_ops.read_ticket", fail)
    else:
        monkeypatch.setattr(writer.os, "rename", fail)
    result = edit("original", "new")
    assert result["error_type"] == f"{failure}_error"
    assert path.read_bytes() == before
    assert not list(path.parent.glob(".*.tmp"))


@pytest.mark.asyncio
async def test_edit_read_does_not_block_event_loop(make_hive, monkeypatch):
    path = write_ticket_file(make_hive(), "b.abc", body="original")
    entered, release = threading.Event(), threading.Event()
    original_read = read_ticket

    def blocked_read(*args, **kwargs):
        entered.set()
        if not release.wait(5):
            raise TimeoutError("event loop did not release the blocked reader")
        return original_read(*args, **kwargs)

    monkeypatch.setattr("src.mcp_ticket_ops.read_ticket", blocked_read)
    task = asyncio.create_task(mcp_server.edit_ticket_body("b.abc", "original", "edited"))
    try:
        assert await asyncio.wait_for(asyncio.to_thread(entered.wait, 5), timeout=6)
        assert not task.done(), "the event loop must run while the read is blocked"
    finally:
        release.set()
        result = await task
    assert result["status"] == "success"
    assert read_ticket("b.abc", file_path=path).body == "edited"


@pytest.mark.asyncio
async def test_registered_mcp_tool(make_hive):
    path = write_ticket_file(make_hive(), "b.abc", body="original")
    async with Client(mcp_server.mcp, roots=[path.parents[2].as_uri()]) as client:
        tools = await client.list_tools()
        tool = next(tool for tool in tools if tool.name == "edit_ticket_body")
        assert {"ticket_id", "old", "new"} <= set(tool.inputSchema["required"])
        for name in ("old", "new"):
            assert tool.inputSchema["properties"][name]["maxLength"] == BODY_MAX_LENGTH
        result = await client.call_tool("edit_ticket_body", {"ticket_id": "b.abc", "old": "original", "new": "changed"})
        assert not result.is_error
        invalid = await client.call_tool("edit_ticket_body", {"ticket_id": "b.abc", "old": "absent", "new": ""})
        assert not invalid.is_error
        assert json.loads(invalid.content[0].text)["error_type"] == "invalid_argument"
        before = path.read_bytes(), path.stat().st_mtime_ns
        for kwargs in ({"old": None}, {"new": None}, {"old": 1}, {"new": True},
                       {"old": "x" * (BODY_MAX_LENGTH + 1)}, {"new": "x" * (BODY_MAX_LENGTH + 1)},
                       {"replace_all": "false"}):
            invalid = await client.call_tool(
                "edit_ticket_body", {"ticket_id": "b.abc", "old": "changed", "new": "new", **kwargs},
            )
            assert not invalid.is_error
            assert json.loads(invalid.content[0].text)["error_type"] == "invalid_argument"
            assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert read_ticket("b.abc", file_path=path).body == "changed"


def test_help(cli_runner):
    text, code = cli_runner(["edit-ticket-body", "--help"])
    assert code == 0
    for term in ("--old", "--new", "--replace-all", "10000", "literal", "invalid_argument"):
        assert term in text
