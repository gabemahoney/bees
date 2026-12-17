"""Exact body edits over CLI and MCP: matching, literal text, caps and safe failures.

General writer filesystem behavior is in test_writer_factory.py; queen routing
is in test_queen_cross_scope_ticket_writes.py. Use real files for edit outcomes.
"""

import asyncio
import io
import json
import sys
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
    for term in ("--old", "--new", "--old-file", "--new-file", "stdin", "10000", "literal", "invalid_argument"):
        assert term in text


@pytest.mark.parametrize("sources", [("file", "file"), ("stdin", "file"), ("file", "stdin"),
                                      ("inline", "file"), ("file", "inline")])
def test_file_edit_verbatim(cli_runner, make_hive, tmp_path, monkeypatch, sources):
    old = "## Notes\n`code` $(touch nope) $HOME 'quoted' \\\\n ☃"
    new = '  ## Notes\n"replacement" `code` $HOME \\\\t\n\n'
    path = write_ticket_file(make_hive(), "b.abc", body=old + "\nkeep")
    argv = ["edit-ticket-body", "--ticket-id", "b.abc", "--hive", "test_hive"]
    for name, text, source in zip(("old", "new"), (old, new), sources, strict=True):
        if source == "inline":
            argv += [f"--{name}", text]
        else:
            source_path = tmp_path / f"{name} $HOME ' ` literal.md"
            source_path.write_text(text, encoding="utf-8")
            if source == "stdin":
                monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(text.encode("utf-8"))))
            argv += [f"--{name}-file", "-" if source == "stdin" else str(source_path)]
    stdout, code = cli_runner(argv)
    assert code == 0
    assert json.loads(stdout)["replacements"] == 1
    assert read_ticket("b.abc", file_path=path).body == new + "\nkeep"
    assert not (tmp_path / "nope").exists()


@pytest.mark.parametrize("name", ["old", "new"])
@pytest.mark.parametrize("source", ["file", "stdin"])
@pytest.mark.parametrize("text", ["", " \t\n", "☃" * (BODY_MAX_LENGTH + 1)])
def test_invalid_file_text_never_writes(cli_runner, make_hive, tmp_path, monkeypatch, name, source, text):
    path = write_ticket_file(make_hive(), "b.abc", body="original")
    before = path.read_bytes(), path.stat().st_mtime_ns
    source_path = tmp_path / "input.md"
    source_path.write_text(text, encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(text.encode("utf-8"))))
    argv = {"old": ["--old", "original"], "new": ["--new", "changed"]}
    argv[name] = [f"--{name}-file", "-" if source == "stdin" else str(source_path)]
    stdout, code = cli_runner(["edit-ticket-body", "--ticket-id", "b.abc", *argv["old"], *argv["new"]])
    assert code == 1
    assert json.loads(stdout)["error_type"] == "invalid_argument"
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


@pytest.mark.parametrize("name", ["old", "new"])
@pytest.mark.parametrize("failure", ["missing", "directory", "unreadable", "bad-utf8", "unexpanded"])
def test_file_read_failure_never_writes(make_hive, tmp_path, monkeypatch, capsys, name, failure):
    from src.cli import main

    path = write_ticket_file(make_hive(), "b.abc", body="original")
    before = path.read_bytes(), path.stat().st_mtime_ns
    source = tmp_path / "input.md"
    if failure == "directory":
        source.mkdir()
    elif failure == "unexpanded":
        source = "~/missing-$HOME-*.md"
    elif failure in ("unreadable", "bad-utf8"):
        source.write_bytes(b"private file contents\xff")
    if failure == "unreadable":
        import builtins

        original_open = builtins.open

        def deny_source(file, *args, **kwargs):
            if str(file) == str(source):
                raise PermissionError("injected permission denial")
            return original_open(file, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", deny_source)
    argv = {"old": ["--old", "original"], "new": ["--new", "changed"]}
    argv[name] = [f"--{name}-file", str(source)]
    monkeypatch.setattr(sys, "argv", ["bees", "edit-ticket-body", "--ticket-id", "b.abc",
                                      *argv["old"], *argv["new"]])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert captured.err == ""
    error = json.loads(captured.out)
    assert error["status"] == "error"
    assert error["error_type"] == "invalid_argument"
    assert f"--{name}-file" in error["message"]
    assert "private file contents" not in captured.out
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


@pytest.mark.parametrize("argv,code", [
    (["--old", "original", "--old-file", "-", "--new", "new"], 2),
    (["--old", "original", "--new", "new", "--new-file", "-"], 2),
    (["--new", "new"], 2),
    (["--old", "original"], 2),
    (["--old-file", "-", "--new-file", "-"], 1),
])
def test_invalid_file_flags_do_not_read_stdin(cli_runner, make_hive, monkeypatch, argv, code):
    path = write_ticket_file(make_hive(), "b.abc", body="original")
    before = path.read_bytes(), path.stat().st_mtime_ns

    class UnreadableStdin:
        def read(self):
            pytest.fail("invalid flags must be rejected before reading stdin")

    monkeypatch.setattr(sys, "stdin", UnreadableStdin())
    assert cli_runner(["edit-ticket-body", "--ticket-id", "b.abc", *argv])[1] == code
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


@pytest.mark.parametrize("replacement", ["", "☃" * BODY_MAX_LENGTH], ids=["explicit-delete", "new-file-at-cap"])
def test_file_edit_at_cap(cli_runner, make_hive, tmp_path, replacement):
    text = "☃" * BODY_MAX_LENGTH
    path = write_ticket_file(make_hive(), "b.abc", body=text + "/" + text)
    source = tmp_path / "old.md"
    source.write_text(text, encoding="utf-8")
    new_source = tmp_path / "new.md"
    new_source.write_text(replacement, encoding="utf-8")
    new_args = ["--new-file", str(new_source)] if replacement else ["--new", ""]
    stdout, code = cli_runner(["edit-ticket-body", "--ticket-id", "b.abc", "--old-file", str(source),
                               *new_args, "--replace-all"])
    assert code == 0
    assert json.loads(stdout)["replacements"] == 2
    assert read_ticket("b.abc", file_path=path).body == replacement + "/" + replacement
