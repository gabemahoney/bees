"""Edit archive hints over CLI/MCP; shared scope rules live in the scopes suite."""

import asyncio
import json

import pytest

from src import mcp_server, mcp_ticket_ops
from src.constants import GUID_LENGTH
from src.reader import read_ticket
from tests import archive_helpers
from tests.archive_helpers import assert_hint, assert_no_archive_io, write_live
from tests.helpers import tree_snapshot

archive_io = archive_helpers.archive_io
write_both = archive_helpers.write_both
write_call = archive_helpers.write_call
write_case = archive_helpers.write_case


@pytest.mark.parametrize("specimen", [0, 1], ids=["bee", "child"])
@pytest.mark.parametrize("form", ["short", "long", "guid"])
@pytest.mark.parametrize("named", [False, True], ids=["all_hives", "named_hive"])
def test_archived_edit_target(write_case, write_both, specimen, form, named):
    _, hive, name, specimens = write_case
    short, guid, path = specimens[specimen]
    target = {"short": short, "long": f"{short.split('.')[0]}.{guid}", "guid": guid}[form]
    result = write_both("edit_ticket_body", target, [hive], hive=name if named else None,
                        old="ARCHIVE_BODY_SENTINEL", new="changed", exit_code=1)
    hint, = result.pop("archive_hints")
    assert_hint(hint, target, [(name, path)])
    assert result == {"status": "error", "error_type": "ticket_not_found",
                      "message": f"Ticket not found in any configured hive: {target}"}


@pytest.mark.parametrize("target", ["b.xyz", "b.abc", "b.zzz", "b.zz!", "z" * GUID_LENGTH],
                         ids=["live", "reused_live", "missing", "malformed", "unowned_guid"])
@pytest.mark.parametrize("named", [False, True], ids=["all_hives", "named_hive"])
def test_controls_preserve_answers(write_case, write_both, archive_io, target, named):
    _, hive, name, _ = write_case
    live = target in {"b.xyz", "b.abc"}

    def prepare():
        if live:
            write_live(hive, target)

    def check(result):
        if live:
            assert read_ticket(target, file_path=hive / target / f"{target}.md").body == "Edited body"

    result = write_both("edit_ticket_body", target, [hive], hive=name if named else None,
                        old="Live", new="Edited", exit_code=0 if live else 1, prepare=prepare, check=check)
    if live:
        assert result == {"status": "success", "updated": [target], "replacements": 1,
                          "not_found": [], "failed": []}
        assert_no_archive_io(archive_io)
    else:
        assert result == {"status": "error", "error_type": "ticket_not_found",
                          "message": f"Ticket not found in any configured hive: {target}"}
        if target == "b.zz!":
            assert_no_archive_io(archive_io)


@pytest.mark.parametrize("failure", ["vanished", "read", "write"])
def test_live_failure_gets_no_hint(write_case, write_both, archive_io, monkeypatch, failure):
    _, hive, name, _ = write_case
    write_live(hive, "b.abc")
    before = tree_snapshot(hive)

    def fail(*args, **kwargs):
        raise (FileNotFoundError if failure == "vanished" else OSError)("live operation failed")

    monkeypatch.setattr(mcp_ticket_ops, "write_ticket_file" if failure == "write" else "read_ticket", fail)
    result = write_both("edit_ticket_body", "b.abc", [hive], hive=name, old="Live", new="Edited", exit_code=1)
    assert result["error_type"] == {"vanished": "ticket_not_found", "read": "read_error",
                                    "write": "write_error"}[failure]
    assert "archive_hints" not in result
    assert tree_snapshot(hive) == before
    assert_no_archive_io(archive_io)


@pytest.mark.parametrize("relationship", ["parent", "up-deps"])
@pytest.mark.parametrize("via", ["cli", "mcp"])
def test_archived_relationship_gets_no_hint(write_case, cli_runner, write_call, archive_io, relationship, via):
    _, hive, name, _ = write_case
    before = tree_snapshot(hive)
    if relationship == "parent":
        if via == "cli":
            stdout, code = cli_runner(["create-ticket", "--ticket-type", "t1", "--title", "Child",
                                       "--hive", name, "--parent", "b.abc"])
            result = json.loads(stdout)
            assert code == 1
        else:
            result = asyncio.run(mcp_server.create_ticket(ticket_type="t1", title="Child", hive=name, parent="b.abc"))
    else:
        result = write_call("update_ticket", "b.xyz", [hive], via=via, up_deps=["b.abc"], exit_code=1)
    assert result["error_type"] == {"parent": "invalid_parent", "up-deps": "invalid_dependency"}[relationship]
    assert "archive_hints" not in result
    assert tree_snapshot(hive) == before
    assert_no_archive_io(archive_io)


@pytest.mark.parametrize("kwargs", [{"old": ""}, {"old": "x" * 10001}, {"new": "x" * 10001}])
def test_invalid_payload_prevents_archive_lookup(write_case, write_both, archive_io, kwargs):
    _, hive, _, _ = write_case
    result = write_both("edit_ticket_body", "b.abc", [hive], exit_code=1,
                        **({"old": "Live", "new": "Edited"} | kwargs))
    assert result["error_type"] == "invalid_argument" and "archive_hints" not in result
    assert_no_archive_io(archive_io)
