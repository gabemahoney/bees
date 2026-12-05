"""Report corrupt parent links without moving tickets or repairing those links (b.gww)."""

import re

import pytest

from src.linter import Linter
from src.paths import compute_ticket_path
from src.reader import read_ticket
from tests.helpers import tree_snapshot, write_ticket_file


@pytest.mark.parametrize("auto_fix", [False, True], ids=["validation", "auto_fix"])
@pytest.mark.parametrize(
    "ticket_id,ticket_type,parent,encoded_parent,already_moved,expected_errors",
    [
        pytest.param(
            "t1.abc.aa", "t1", "b.def", "b.abc", False, {"parent_id_mismatch"}, id="another_bee_parent"
        ),
        pytest.param("b.abc", "bee", "b.def", None, False, {"bee_has_parent"}, id="bee_with_parent"),
        pytest.param(
            "t1.abc.aa", "t1", "t1.def.bb", "b.abc", False,
            {"parent_id_mismatch", "invalid_tier_parent"}, id="another_bees_t1_parent",
        ),
        pytest.param(
            "t1.abc.aa", "t1", "b.def", "b.abc", True, {"parent_id_mismatch"}, id="already_moved_off_id_path"
        ),
        pytest.param(
            "t2.abc.aa.cc", "t2", "t1.def.bb", "t1.abc.aa", False,
            {"parent_id_mismatch"}, id="t2_with_other_t1_parent",
        ),
        pytest.param(
            "t1.abc.aa", "t1", None, "b.abc", False,
            {"parent_id_mismatch"}, id="t1_parent_null",
        ),
        pytest.param(
            "t1.abc.aa", "t1", "", "b.abc", False,
            {"parent_id_mismatch"}, id="t1_parent_empty",
        ),
        pytest.param(
            "t2.abc.aa.cc", "t2", None, "t1.abc.aa", False,
            {"parent_id_mismatch"}, id="t2_parent_null",
        ),
    ],
)
def test_corrupt_parent_is_reported_on_every_run_without_repair(
    make_hive, auto_fix, ticket_id, ticket_type, parent, encoded_parent, already_moved, expected_errors
):
    """Every run reports the corruption and preserves both the ticket and the unclaimed parent."""
    hive = make_hive()
    other_bee = write_ticket_file(
        hive, "b.def", children=["t1.def.bb"] if parent == "t1.def.bb" else []
    )
    if parent == "t1.def.bb":
        write_ticket_file(other_bee.parent, parent, type="t1", parent="b.def")
    if ticket_type != "bee":
        write_ticket_file(hive, "b.abc", children=[encoded_parent if ticket_type == "t2" else ticket_id])
    if ticket_type == "t2":
        write_ticket_file(hive / "b.abc", encoded_parent, type="t1", parent="b.abc", children=[ticket_id])

    location = hive if ticket_type == "bee" else hive / ("b.def" if already_moved else "b.abc")
    if ticket_type == "t2":
        location /= encoded_parent
    ticket_path = write_ticket_file(
        location, ticket_id, type=ticket_type, parent=parent or None, body="Keep my edit.\n",
        raw_fields={"parent": "null" if parent is None else '\"\"'} if not parent else None,
    )
    assert read_ticket(ticket_id, file_path=ticket_path).parent == parent
    before = tree_snapshot(hive)

    for run_number in (1, 2):
        report = Linter(str(hive), hive_name="test_hive", auto_fix=auto_fix).run()
        errors = report.get_errors(ticket_id=ticket_id, severity="error")
        assert expected_errors <= {error.error_type for error in errors}, (run_number, report.to_dict())
        for error in errors:
            if error.error_type == "parent_id_mismatch":
                assert all(value in error.message for value in (ticket_id, encoded_parent))
                if parent:
                    assert parent in error.message
                assert re.search(
                    rf"\bset\b[^\n]*\bparent:\s*{re.escape(encoded_parent)}(?![\w.])",
                    error.message, re.IGNORECASE,
                )
                if already_moved:
                    expected_path = compute_ticket_path(ticket_id, hive)
                    assert ticket_path != expected_path
                    assert all(str(path) in error.message for path in (ticket_path, expected_path))
                    assert re.search(r"\boff\b[^.\n]*\bpath\b", error.message, re.IGNORECASE)

        assert not [fix for fix in report.fixes if fix.fix_type in {"move_directory", "add_child"}]
        assert ticket_path.is_file()
        assert read_ticket(ticket_id, file_path=ticket_path).parent == parent
        assert tree_snapshot(hive) == before, f"Run {run_number} changed a corrupt parent link or its tree"
