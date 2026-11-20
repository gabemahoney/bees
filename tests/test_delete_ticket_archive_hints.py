"""Delete archive hints: list/string reports, initial-state snapshots and safety.

Ordinary deletion/cleanup matrices remain in test_delete_ticket.py; shared
scope and async lookup checks live in test_write_archive_hints_scopes.py.
"""

import pytest

from src.constants import GUID_LENGTH
from tests import archive_helpers
from tests.archive_helpers import (
    assert_hint,
    assert_no_archive_io,
    write_live,
)
from tests.conftest import write_global_settings
from tests.helpers import tree_snapshot

archive_io = archive_helpers.archive_io
write_both = archive_helpers.write_both
write_call = archive_helpers.write_call
write_case = archive_helpers.write_case


@pytest.mark.parametrize("specimen", [0, 1], ids=["bee", "child"])
@pytest.mark.parametrize("form", ["short", "long", "guid"])
@pytest.mark.parametrize("named", [False, True], ids=["all_hives", "named_hive"])
def test_batch_report_slots_with_live_and_other_ids(write_case, write_both, specimen, form, named):
    _, hive, name, specimens = write_case
    short, guid, path = specimens[specimen]
    target = {"short": short, "long": f"{short.split('.')[0]}.{guid}", "guid": guid}[form]
    ids = ["b.xyz", target, "b.zzz", "b.zz!", "z" * GUID_LENGTH]

    def check(result):
        assert not (hive / "b.xyz").exists()

    result = write_both("delete_ticket", ids, [hive], hive=name if named else None,
                        prepare=lambda: write_live(hive), check=check)
    (hint,) = result.pop("archive_hints")
    assert_hint(hint, target, [(name, path)])
    # Delete sorts ticket tiers; unparseable bare GUIDs follow the child tier.
    missing = ["b.zzz", "b.zz!", target, "z" * GUID_LENGTH] if specimen == 1 and form != "guid" else ids[1:]
    if form == "guid":
        missing = ["b.zzz", "b.zz!", target, "z" * GUID_LENGTH]
    assert result == {"status": "success", "deleted": ["b.xyz"], "not_found": missing, "failed": []}


@pytest.mark.parametrize("specimen", [0, 1], ids=["bee", "child"])
@pytest.mark.parametrize("form", ["short", "long", "guid"])
@pytest.mark.parametrize("named", [False, True], ids=["all_hives", "named_hive"])
def test_mcp_string_delete_retains_its_distinct_error(write_case, write_call, specimen, form, named):
    _, hive, name, specimens = write_case
    short, guid, path = specimens[specimen]
    target = {"short": short, "long": f"{short.split('.')[0]}.{guid}", "guid": guid}[form]
    result = write_call("delete_ticket", target, [hive], via="mcp", hive=name if named else None)
    (hint,) = result.pop("archive_hints")
    assert_hint(hint, target, [(name, path)])
    message = (hint["message"] if form == "guid" else f"Ticket does not exist: {target}") if named else (
        f"Ticket not found in any configured hive: {target}")
    assert result == {"status": "error", "error_type": "delete_failed" if named else "ticket_not_found",
                      "message": message}


@pytest.mark.parametrize("specimen", [0, 1], ids=["bee", "child"])
@pytest.mark.parametrize("form", ["short", "long", "guid"])
@pytest.mark.parametrize("named", [False, True], ids=["all_hives", "named_hive"])
def test_cli_single_id_is_still_a_list(write_case, write_both, specimen, form, named):
    _, hive, name, specimens = write_case
    short, guid, path = specimens[specimen]
    target = {"short": short, "long": f"{short.split('.')[0]}.{guid}", "guid": guid}[form]
    result = write_both("delete_ticket", [target], [hive], hive=name if named else None, exit_code=0)
    (hint,) = result.pop("archive_hints")
    assert_hint(hint, target, [(name, path)])
    assert result == {"status": "success", "deleted": [], "not_found": [target], "failed": []}


@pytest.mark.parametrize("target", ["b.xyz", "b.abc", "b.zzz", "b.zz!", "z" * GUID_LENGTH],
                         ids=["live", "reused_live", "missing", "malformed", "unowned_guid"])
@pytest.mark.parametrize("named", [False, True], ids=["all_hives", "named_hive"])
def test_controls_preserve_batch_answers(write_case, write_both, archive_io, target, named):
    _, hive, name, _ = write_case
    live = target in {"b.xyz", "b.abc"}

    def prepare():
        if live:
            write_live(hive, target)

    def check(result):
        if live:
            assert not (hive / target).exists()

    result = write_both("delete_ticket", [target], [hive], hive=name if named else None,
                        prepare=prepare, check=check)
    assert result == {"status": "success", "deleted": [target] if live else [],
                      "not_found": [] if live else [target], "failed": []}
    if live or target == "b.zz!":
        assert_no_archive_io(archive_io)


@pytest.mark.parametrize("named", [False, True], ids=["all_hives", "named_hive"])
def test_live_mcp_string_success_shape(write_case, write_call, archive_io, named):
    _, hive, name, _ = write_case
    write_live(hive, "b.abc")
    result = write_call("delete_ticket", "b.abc", [hive], via="mcp", hive=name if named else None)
    assert result == {"status": "success", "ticket_id": "b.abc", "ticket_type": "bee",
                      "message": "Successfully deleted ticket b.abc"}
    assert not (hive / "b.abc").exists()
    assert_no_archive_io(archive_io)


@pytest.mark.parametrize("target", ["b.zzz", "b.zz!", "z" * GUID_LENGTH],
                         ids=["missing", "malformed", "unowned_guid"])
@pytest.mark.parametrize("named", [False, True], ids=["all_hives", "named_hive"])
def test_mcp_string_unmatched_controls(write_case, write_call, target, named):
    _, hive, name, _ = write_case
    result = write_call("delete_ticket", target, [hive], via="mcp", hive=name if named else None)
    if not named:
        message = f"Ticket not found in any configured hive: {target}"
    elif target == "z" * GUID_LENGTH:
        message = f"Malformed ticket ID (no dot separator): '{target}'"
    else:
        message = f"Ticket does not exist: {target}"
    assert result == {"status": "error", "error_type": "delete_failed" if named else "ticket_not_found",
                      "message": message}


@pytest.mark.parametrize("named", [False, True], ids=["all_hives", "named_hive"])
@pytest.mark.parametrize("cleanup", [False, True], ids=["no_cleanup", "dependency_cleanup"])
@pytest.mark.parametrize("child_first", [False, True], ids=["parent_first", "child_first"])
def test_cascade_removed_live_child_never_looks_in_cemetery(
    write_case, write_both, archive_io, mock_global_bees_dir, named, cleanup, child_first,
):
    _, hive, name, _ = write_case
    write_global_settings(mock_global_bees_dir, delete_with_dependencies=cleanup)
    ids = ["b.abc", "t1.abc.de"]
    if child_first:
        ids.reverse()

    def prepare():
        write_live(hive, "b.abc", children=["t1.abc.de"])
        write_live(hive / "b.abc", "t1.abc.de", parent="b.abc")

    def check(result):
        assert not (hive / "b.abc").exists()

    result = write_both("delete_ticket", ids, [hive], hive=name if named else None,
                        prepare=prepare, check=check)
    assert result == {"status": "success", "deleted": ["b.abc"], "not_found": ["t1.abc.de"], "failed": []}
    assert_no_archive_io(archive_io)


@pytest.mark.parametrize("single", [False, True], ids=["batch", "mcp_string"])
def test_live_nested_hive_refusal_never_becomes_archive_hint(write_case, write_call, archive_io, single):
    _, hive, name, _ = write_case
    write_live(hive, "b.abc")
    (hive / "b.abc" / "nested" / ".hive").mkdir(parents=True)
    before = tree_snapshot(hive)
    for via in (["mcp"] if single else ["cli", "mcp"]):
        result = write_call("delete_ticket", "b.abc" if single else ["b.abc"], [hive], via=via, hive=name)
        assert "archive_hints" not in result
        if single:
            assert result["status"] == "error" and result["error_type"] == "delete_failed"
        else:
            assert result["status"] == "success" and result["deleted"] == result["not_found"] == []
            assert [entry["id"] for entry in result["failed"]] == ["b.abc"]
        assert tree_snapshot(hive) == before
    assert_no_archive_io(archive_io)
