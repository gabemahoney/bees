"""Update archive report slots, public transport parity and initial-live eligibility.

Shared scope/worker budgets live in test_write_archive_hints_scopes.py; archive
matching, messages and cache isolation remain in test_archive_hints.py.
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
from tests.helpers import tree_snapshot

archive_io = archive_helpers.archive_io
write_both = archive_helpers.write_both
write_call = archive_helpers.write_call
write_case = archive_helpers.write_case


@pytest.mark.parametrize("specimen", [0, 1], ids=["bee", "child"])
@pytest.mark.parametrize("form", ["short", "long", "guid"])
@pytest.mark.parametrize("named", [False, True], ids=["all_hives", "named_hive"])
@pytest.mark.parametrize("batch", [False, True], ids=["single", "batch"])
def test_report_slots_and_replacements(write_case, write_both, specimen, form, named, batch):
    _, hive, name, specimens = write_case
    short, guid, path = specimens[specimen]
    target = {"short": short, "long": f"{short.split('.')[0]}.{guid}", "guid": guid}[form]
    targets = ["b.xyz", target, "b.zzz", "b.zz!", "z" * GUID_LENGTH] if batch else target

    def check(result):
        assert read_ticket("b.xyz", file_path=hive / "b.xyz/b.xyz.md").priority == (7 if batch else 2)

    result = write_both(
        "update_ticket", targets, [hive], hive=name if named else None, priority=7,
        exit_code=0 if batch else 1, prepare=lambda: write_live(hive), check=check,
    )

    (hint,) = result.pop("archive_hints")
    assert_hint(hint, target, [(name, path)])
    if not batch:
        message = (f"Ticket does not exist: {target}" if named and form == "short"
                   else f"Ticket not found in any configured hive: {target}")
        assert result == {"status": "error", "error_type": "ticket_not_found", "message": message}
    elif not named:
        assert result == {"status": "success", "updated": ["b.xyz"], "not_found": targets[1:], "failed": []}
    else:
        reason = f"Ticket does not exist: {target}" if form == "short" else hint["message"]
        assert result == {
            "status": "success", "updated": ["b.xyz"], "not_found": [],
            "failed": [{"id": target, "reason": reason},
                       {"id": "b.zzz", "reason": "Ticket does not exist: b.zzz"},
                       {"id": "b.zz!", "reason": "malformed ticket ID"},
                       {"id": "z" * GUID_LENGTH, "reason": "malformed ticket ID"}],
        }


@pytest.mark.parametrize("named", [False, True], ids=["all_hives", "named_hive"])
@pytest.mark.parametrize("form", ["short", "long", "guid"])
@pytest.mark.parametrize("specimen", [0, 1], ids=["bee", "child"])
def test_one_item_mcp_list_keeps_batch_shape(write_case, write_call, named, form, specimen):
    _, hive, name, specimens = write_case
    short, guid, path = specimens[specimen]
    target = {"short": short, "long": f"{short.split('.')[0]}.{guid}", "guid": guid}[form]
    result = write_call("update_ticket", [target], [hive], via="mcp", hive=name if named else None, priority=7)
    (hint,) = result.pop("archive_hints")
    assert_hint(hint, target, [(name, path)])
    reason = f"Ticket does not exist: {target}" if form == "short" else hint["message"]
    assert result == {
        "status": "success", "updated": [], "not_found": [] if named else [target],
        "failed": [{"id": target, "reason": reason}] if named else [],
    }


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
            assert read_ticket(target, file_path=hive / target / f"{target}.md").priority == 7

    result = write_both("update_ticket", target, [hive], hive=name if named else None,
                        priority=7, exit_code=0 if live else 1, prepare=prepare, check=check)
    if live:
        assert result == {"status": "success", "updated": [target], "not_found": [], "failed": []}
        assert_no_archive_io(archive_io)
    else:
        message = (f"Ticket does not exist: {target}" if named and target == "b.zzz"
                   else f"Ticket not found in any configured hive: {target}")
        assert result == {"status": "error", "error_type": "ticket_not_found", "message": message}
        if target == "b.zz!":
            assert_no_archive_io(archive_io)


@pytest.mark.parametrize("via", ["cli", "mcp"])
@pytest.mark.parametrize("batch", [False, True], ids=["single", "batch"])
def test_invalid_priority_with_archive_witness(write_case, write_call, archive_io, via, batch):
    _, hive, _, _ = write_case
    before = tree_snapshot(hive)
    result = write_call("update_ticket", ["b.xyz", "b.abc"] if batch else "b.abc", [hive],
                        via=via, priority="bad", exit_code=1)
    assert result["status"] == "error" and result["error_type"] == "invalid_priority"
    assert "archive_hints" not in result
    assert tree_snapshot(hive) == before
    assert_no_archive_io(archive_io)


def test_non_batchable_field_precedes_lookup(write_case, write_both, archive_io):
    _, hive, _, _ = write_case
    before = tree_snapshot(hive)
    result = write_both("update_ticket", ["b.xyz", "b.abc"], [hive], title="Cannot batch", exit_code=1)
    assert result["status"] == "error" and result["error_type"] == "invalid_field"
    assert "archive_hints" not in result
    assert tree_snapshot(hive) == before
    assert_no_archive_io(archive_io)


@pytest.mark.parametrize("failure", ["vanished", "read", "validation", "write"])
def test_resolved_live_failures_never_gain_hints(write_case, write_both, archive_io, monkeypatch, failure):
    _, hive, name, _ = write_case
    path = write_live(hive, "b.abc")
    before = tree_snapshot(hive)
    kwargs = {"priority": 7}
    targets = "b.abc"
    if failure in {"vanished", "read"}:
        def fail_read(*args, **kwargs):
            raise (FileNotFoundError if failure == "vanished" else OSError)("live read failed")
        monkeypatch.setattr(mcp_ticket_ops, "read_ticket", fail_read)
    elif failure == "validation":
        kwargs = {"title": ""}
    else:
        targets = ["b.abc", "b.xyz"]
        def fail_write(*args, **kwargs):
            raise OSError("live write failed")
        monkeypatch.setattr(mcp_ticket_ops, "write_ticket_file", fail_write)

    result = write_both("update_ticket", targets, [hive], hive=name,
                        exit_code=0 if failure == "write" else 1, **kwargs)
    assert "archive_hints" not in result
    if failure == "write":
        assert result == {"status": "success", "updated": [], "not_found": [],
                          "failed": [{"id": tid, "reason": "live write failed"} for tid in targets]}
    else:
        assert result["status"] == "error"
        assert result["error_type"] == {"vanished": "ticket_not_found", "read": "read_error",
                                        "validation": "invalid_title"}[failure]
    assert path.is_file() and tree_snapshot(hive) == before
    assert_no_archive_io(archive_io)


def test_archived_dependency_is_not_a_target(write_case, write_both, archive_io):
    _, hive, _, _ = write_case
    before = tree_snapshot(hive)
    result = write_both("update_ticket", "b.xyz", [hive], up_deps=["b.abc"], exit_code=1)
    assert result["status"] == "error" and result["error_type"] == "invalid_dependency"
    assert "archive_hints" not in result
    assert tree_snapshot(hive) == before
    assert_no_archive_io(archive_io)
