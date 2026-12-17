"""Append archive hints through CLI/MCP, including empty chunks and live failures.

Scope/preflight/worker budgets are shared in test_write_archive_hints_scopes.py;
ordinary chunk/file semantics stay in test_cli_append_ticket_body.py.
"""

import pytest

from src import mcp_ticket_ops
from src.constants import GUID_LENGTH
from src.reader import read_ticket
from tests import archive_helpers
from tests.archive_helpers import (
    assert_hint,
    assert_no_archive_io,
    write_live,
)
from tests.helpers import backdate, tree_snapshot

archive_io = archive_helpers.archive_io
write_both = archive_helpers.write_both
write_call = archive_helpers.write_call
write_case = archive_helpers.write_case


@pytest.mark.parametrize("specimen", [0, 1], ids=["bee", "child"])
@pytest.mark.parametrize("form", ["short", "long", "guid"])
@pytest.mark.parametrize("named", [False, True], ids=["all_hives", "named_hive"])
@pytest.mark.parametrize("line", [False, True], ids=["default", "line"])
def test_report_slots(write_case, write_both, specimen, form, named, line):
    _, hive, name, specimens = write_case
    short, guid, path = specimens[specimen]
    target = {"short": short, "long": f"{short.split('.')[0]}.{guid}", "guid": guid}[form]
    result = write_both("append_ticket_body", target, [hive], hive=name if named else None,
                        chunk=" More", line=line, exit_code=1)
    (hint,) = result.pop("archive_hints")
    assert_hint(hint, target, [(name, path)])
    message = (f"Ticket does not exist: {target}" if named and form == "short"
               else f"Ticket not found in any configured hive: {target}")
    assert result == {"status": "error", "error_type": "ticket_not_found", "message": message}


@pytest.mark.parametrize("target", ["b.xyz", "b.abc", "b.zzz", "b.zz!", "z" * GUID_LENGTH],
                         ids=["live", "reused_live", "missing", "malformed", "unowned_guid"])
@pytest.mark.parametrize("named", [False, True], ids=["all_hives", "named_hive"])
@pytest.mark.parametrize("line", [False, True], ids=["default", "line"])
def test_controls_preserve_answers(write_case, write_both, archive_io, target, named, line):
    _, hive, name, _ = write_case
    live = target in {"b.xyz", "b.abc"}

    def prepare():
        if live:
            write_live(hive, target)

    def check(result):
        if live:
            assert read_ticket(target, file_path=hive / target / f"{target}.md").body == (
                "Live body\n More" if line else "Live body More"
            )

    result = write_both("append_ticket_body", target, [hive], hive=name if named else None,
                        chunk=" More", line=line, exit_code=0 if live else 1, prepare=prepare, check=check)
    if live:
        assert result == {"status": "success", "appended": [target], "not_found": [], "failed": []}
        assert_no_archive_io(archive_io)
    else:
        message = (f"Ticket does not exist: {target}" if named and target == "b.zzz"
                   else f"Ticket not found in any configured hive: {target}")
        assert result == {"status": "error", "error_type": "ticket_not_found", "message": message}
        if target == "b.zz!":
            assert_no_archive_io(archive_io)


@pytest.mark.parametrize("live", [False, True], ids=["archived_miss", "live_noop"])
@pytest.mark.parametrize("line", [False, True], ids=["default", "line"])
def test_empty_chunk_still_checks_existence(write_case, write_both, archive_io, live, line):
    _, hive, name, specimens = write_case
    if live:
        path = write_live(hive, "b.abc")
        stamp = backdate(path)
        before = path.read_bytes()

    def check(result):
        if live:
            assert path.read_bytes() == before and path.stat().st_mtime_ns == stamp

    result = write_both("append_ticket_body", "b.abc", [hive], chunk="", line=line,
                        exit_code=0 if live else 1, check=check)
    if live:
        assert result == {"status": "success", "appended": ["b.abc"], "not_found": [], "failed": []}
        assert_no_archive_io(archive_io)
    else:
        assert_hint(result["archive_hints"][0], "b.abc", [(name, specimens[0][2])])
        assert result["error_type"] == "ticket_not_found" and result["status"] == "error"


@pytest.mark.parametrize("target", ["b.abc", "b.zzz"], ids=["archived", "missing"])
@pytest.mark.parametrize("chunk", ["new line", ""], ids=["nonempty", "empty"])
def test_line_file_misses(write_case, write_both, tmp_path, target, chunk):
    _, hive, name, specimens = write_case
    path = tmp_path / "chunk.txt"
    path.write_text(chunk, encoding="utf-8")
    result = write_both("append_ticket_body", target, [hive], hive=name,
                        chunk_file=str(path), line=True, exit_code=1)
    assert result["error_type"] == "ticket_not_found"
    if target == "b.abc":
        assert_hint(result["archive_hints"][0], target, [(name, specimens[0][2])])
    else:
        assert "archive_hints" not in result


@pytest.mark.parametrize("failure", ["vanished", "read", "write"])
def test_resolved_live_failure_never_becomes_an_archive_miss(
    write_case, write_both, archive_io, monkeypatch, failure,
):
    _, hive, name, _ = write_case
    write_live(hive, "b.abc")
    before = tree_snapshot(hive)

    def fail(*args, **kwargs):
        raise (FileNotFoundError if failure == "vanished" else OSError)("live operation failed")

    monkeypatch.setattr(mcp_ticket_ops, "write_ticket_file" if failure == "write" else "read_ticket", fail)
    result = write_both("append_ticket_body", "b.abc", [hive], hive=name, chunk=" More", exit_code=1)
    assert result["status"] == "error"
    expected_error = {"vanished": "ticket_not_found", "read": "read_error", "write": "write_error"}[failure]
    assert result["error_type"] == expected_error
    assert "archive_hints" not in result
    assert tree_snapshot(hive) == before
    assert_no_archive_io(archive_io)
