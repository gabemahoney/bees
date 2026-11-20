"""show-ticket archive wiring through the CLI and actual MCP tool function.

Covers transport parity, existing report slots/live payloads, selected scopes,
explicit unresolved targets and the asynchronous lookup budget. Matching and
cache isolation belong to test_archive_hints.py; Undertaker runs in Docker CI.
"""

import asyncio
import json
import threading
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

import src.archive_hints as archive_hints
import src.mcp_ticket_ops as ticket_ops
from src.config import load_bees_config
from src.constants import GUID_LENGTH
from src.mcp_server import show_ticket
from src.repo_context import get_repo_root
from tests.conftest import write_multi_scope_config, write_queen_repos_config
from tests.helpers import break_config_with_trailing_comma, tree_snapshot, write_ticket_file


def write_archive(hive, ticket_id, guid, parent=None):
    """Build a renamed archive file, optionally inside an archived bee directory."""
    tier = ticket_id.split(".")[0]
    directory = hive / "cemetery"
    if parent:
        directory /= parent
    path = write_ticket_file(
        directory, ticket_id, guid=guid, type="bee" if tier == "b" else tier,
        title="ARCHIVE_TITLE_SENTINEL", body="ARCHIVE_BODY_SENTINEL",
        tags=["ARCHIVE_TAG_SENTINEL"],
    )
    long_id = f"{tier}.{guid}"
    path = path.rename(path.with_name(f"{long_id}.md"))
    return path.parent.rename(path.parent.with_name(long_id)) / path.name


def write_live(hive, ticket_id="b.xyz"):
    return write_ticket_file(
        hive, ticket_id, title="Live title", body="Live body", priority=2,
        guid=ticket_id[2:].ljust(GUID_LENGTH, "s"),
    )


def cemetery_snapshot(hives):
    """Include file locations, bytes and nanosecond mtimes, including hidden files."""
    snapshots = {}
    for hive in hives:
        root = hive / "cemetery"
        tree = tree_snapshot(root)
        mtimes = {name: (root / name).stat().st_mtime_ns for name, data in tree.items() if data is not None}
        snapshots[str(root)] = (tree, mtimes)
    return snapshots


@pytest.fixture
def archive_case(hive_env):
    """A real archived bee/child tree and a live bee in the isolated backend hive."""
    root, hive, name = hive_env
    bee_guid = "abc".ljust(GUID_LENGTH, "x")
    child_guid = "abcde".ljust(GUID_LENGTH, "y")
    bee = write_archive(hive, "b.abc", bee_guid)
    child = write_archive(hive, "t1.abc.de", child_guid, parent=bee.parent.name)
    write_live(hive)
    return root, hive, name, [("b.abc", bee_guid, bee), ("t1.abc.de", child_guid, child)]


@pytest.fixture
def show_both(cli_runner):
    """Compare complete CLI/MCP answers and enforce read-only, content-free archives."""
    def run(ids, hives, exit_code=0):
        before = cemetery_snapshot(hives)
        stdout, code = cli_runner(["show-ticket", "--ids", *ids])
        assert code == exit_code
        cli = json.loads(stdout)
        assert cemetery_snapshot(hives) == before
        mcp = asyncio.run(show_ticket(ticket_ids=ids))
        assert cemetery_snapshot(hives) == before
        assert cli == mcp
        assert "non_bee_ids" not in cli
        for marker in ("ARCHIVE_TITLE_SENTINEL", "ARCHIVE_BODY_SENTINEL", "ARCHIVE_TAG_SENTINEL"):
            assert marker not in json.dumps(cli)
        return cli
    return run


def assert_hint(hint, target, matches):
    assert set(hint) == {"id", "message", "matches"}
    assert hint["id"] == target
    assert hint["matches"] == [{"hive": name, "path": str(path)} for name, path in matches]
    message = hint["message"].lower()
    assert target in hint["message"]
    assert "archived" in message and "open" in message and "directly" in message
    assert "does not read" in message
    for match in hint["matches"]:
        assert set(match) == {"hive", "path"}
        assert match["hive"] in hint["message"] and match["path"] in hint["message"]
        assert Path(match["path"]).is_absolute() and Path(match["path"]).is_file()


def assert_live(ticket, ticket_id="b.xyz"):
    assert ticket == {
        "ticket_id": ticket_id, "ticket_type": "bee", "title": "Live title", "body": "Live body",
        "tags": [], "parent": None, "children": [], "up_dependencies": [], "down_dependencies": [],
        "ticket_status": "open", "created_at": "2024-01-01T00:00:00+00:00", "schema_version": "0.1",
        "reference_materials": None, "guid": ticket_id[2:].ljust(GUID_LENGTH, "s"), "priority": 2,
    }


@pytest.mark.parametrize("specimen", [0, 1], ids=["bee", "child"])
@pytest.mark.parametrize("form", ["short", "long", "guid"])
@pytest.mark.parametrize("mixed", [False, True], ids=["alone", "with_live"])
def test_archived_id_forms_keep_report_slots(archive_case, show_both, specimen, form, mixed):
    _, hive, name, specimens = archive_case
    short_id, guid, path = specimens[specimen]
    target = {"short": short_id, "long": f"{short_id.split('.')[0]}.{guid}", "guid": guid}[form]

    result = show_both((["b.xyz"] if mixed else []) + [target], [hive])

    assert set(result) == {"status", "tickets", "not_found", "errors", "archive_hints"}
    assert result["status"] == "success"
    (hint,) = result["archive_hints"]
    assert_hint(hint, target, [(name, path)])
    assert result["not_found"] == ([target] if form == "short" else [])
    assert result["errors"] == ([] if form == "short" else [{
        "id": target, "error_type": "archived_ticket", "reason": hint["message"],
    }])
    assert len(result["tickets"]) == int(mixed)
    if mixed:
        assert_live(result["tickets"][0])


def test_interleaved_duplicates_preserve_hint_and_report_order(archive_case, show_both):
    _, hive, name, specimens = archive_case
    bee, bee_guid, bee_path = specimens[0]
    child, child_guid, child_path = specimens[1]
    long_child = f"t1.{child_guid}"
    unowned = "z" * GUID_LENGTH
    ids = [long_child, bee, "b.xyz", child_guid, "b.zzz", long_child, "b.zz!", bee_guid, child, bee, unowned]

    result = show_both(ids, [hive])

    assert result["status"] == "success"
    assert len(result["tickets"]) == 1
    assert_live(result["tickets"][0])
    assert result["not_found"] == [bee, "b.zzz", child, bee]
    expected = [(long_child, child_path), (bee, bee_path), (child_guid, child_path),
                (bee_guid, bee_path), (child, child_path)]
    assert [hint["id"] for hint in result["archive_hints"]] == [target for target, _ in expected]
    for hint, (target, path) in zip(result["archive_hints"], expected, strict=True):
        assert_hint(hint, target, [(name, path)])
    messages = {hint["id"]: hint["message"] for hint in result["archive_hints"]}
    assert result["errors"] == [
        {"id": target, "error_type": "archived_ticket", "reason": messages[target]}
        if target in messages else
        {"id": target, "error_type": "invalid_ticket_id", "reason": "Invalid ticket ID format"}
        for target in [long_child, child_guid, long_child, "b.zz!", bee_guid, unowned]
    ]


@pytest.mark.parametrize("ids,missing,invalid", [
    pytest.param(["b.zzz"], ["b.zzz"], [], id="missing"),
    pytest.param(["b.zz!"], [], ["b.zz!"], id="malformed"),
    pytest.param(["z" * GUID_LENGTH], [], ["z" * GUID_LENGTH], id="unowned_guid"),
    pytest.param(["", "  ", "b.zz!"], ["", "  "], ["b.zz!"], id="blank_and_malformed"),
])
def test_no_matches_omit_hint_fields(archive_case, show_both, ids, missing, invalid):
    _, hive, _, _ = archive_case
    result = show_both(ids, [hive])
    assert result == {
        "status": "success", "tickets": [], "not_found": missing,
        "errors": [{"id": target, "reason": "Invalid ticket ID format", "error_type": "invalid_ticket_id"}
                   for target in invalid],
    }


def test_empty_mcp_request_skips_lookup(archive_case):
    _, hive, _, _ = archive_case
    before = cemetery_snapshot([hive])
    with patch.object(ticket_ops, "lookup_archive_hints", wraps=archive_hints.lookup_archive_hints) as lookup:
        assert asyncio.run(show_ticket(ticket_ids=[])) == {
            "status": "success", "tickets": [], "not_found": [], "errors": [],
        }
    lookup.assert_not_called()
    assert cemetery_snapshot([hive]) == before


def test_all_live_and_reused_short_id_never_walk_cemetery(archive_case, show_both):
    _, hive, _, _ = archive_case
    write_live(hive, "b.abc")
    with patch.object(
        archive_hints, "iter_archive_ticket_files", wraps=archive_hints.iter_archive_ticket_files,
    ) as walk:
        result = show_both(["b.xyz", "b.abc", "b.xyz"], [hive])
    walk.assert_not_called()
    assert set(result) == {"status", "tickets", "not_found", "errors"}
    assert result["status"] == "success" and result["not_found"] == result["errors"] == []
    assert [ticket["ticket_id"] for ticket in result["tickets"]] == ["b.xyz", "b.abc", "b.xyz"]
    for ticket in result["tickets"]:
        assert_live(ticket, ticket["ticket_id"])


def test_global_config_failure_precedes_archive_lookup(archive_case, show_both, mock_global_bees_dir):
    _, hive, _, _ = archive_case
    config = mock_global_bees_dir / "config.json"
    damaged = break_config_with_trailing_comma(config)
    with patch.object(ticket_ops, "lookup_archive_hints", wraps=archive_hints.lookup_archive_hints) as lookup:
        result = show_both(["b.abc"], [hive], exit_code=1)
    lookup.assert_not_called()
    assert set(result) == {"status", "error_type", "message", "path"}
    assert result["status"] == "error" and result["error_type"] == "config_load_error"
    assert result["path"] == str(config) and str(config) in result["message"]
    assert config.read_bytes() == damaged


@pytest.mark.parametrize("queen", [False, True], ids=["matching_scopes", "queen_all_scopes"])
def test_scope_selection_retains_all_ordered_matches(
    hive_env, show_both, mock_global_bees_dir, tmp_path, queen,
):
    root, local_hive, _ = hive_env
    shared, foreign = tmp_path / "shared", tmp_path / "foreign"
    guid = "abc".ljust(GUID_LENGTH, "x")
    # Insertion order is deliberately different from the archive filenames' sort order.
    later = write_archive(shared, "b.abc", "abc".ljust(GUID_LENGTH, "y"))
    first = write_archive(shared, "b.abc", guid)
    local = write_archive(local_hive, "b.abc", guid)
    outside = write_archive(foreign, "b.abc", guid)
    hidden = write_archive(foreign, "b.hid", "hid".ljust(GUID_LENGTH, "z"))
    write_multi_scope_config(mock_global_bees_dir, {
        str(root.parent / "*"): {"hives": {"shared": {"path": str(shared)}}},
        str(root): {"hives": {"local": {"path": str(local_hive)}}},
        str(root / "elsewhere"): {"hives": {"shared": {"path": str(foreign)}}},
    })
    if queen:
        write_queen_repos_config(mock_global_bees_dir, [(str(root), False)])

    result = show_both(["b.abc", "b.hid"], [shared, local_hive, foreign])

    matches = [("shared", first), ("shared", later), ("local", local)]
    if queen:
        matches.append(("shared", outside))
    assert result["status"] == "success" and result["tickets"] == result["errors"] == []
    assert result["not_found"] == ["b.abc", "b.hid"]
    assert len(result["archive_hints"]) == (2 if queen else 1)
    assert_hint(result["archive_hints"][0], "b.abc", matches)
    if queen:
        assert_hint(result["archive_hints"][1], "b.hid", [("shared", hidden)])
    else:
        assert str(foreign) not in json.dumps(result)


@pytest.mark.parametrize("failure", ["parse", "os_error", "vanished", "value_error", "reference"])
def test_resolved_live_path_failure_cannot_become_archive_target(archive_case, show_both, monkeypatch, failure):
    _, hive, _, _ = archive_case
    path = write_live(hive, "b.abc")
    if failure == "parse":
        path.write_text(path.read_text().replace("title: Live title", "title: - x"))
    elif failure == "reference":
        monkeypatch.setattr(
            "src.mcp_reference_ops._resolve_references", AsyncMock(side_effect=RuntimeError("resolver failed")),
        )
    else:
        real_read = ticket_ops.read_ticket
        error = {"os_error": OSError, "vanished": FileNotFoundError, "value_error": ValueError}[failure]

        def failed_read(ticket_id, **kwargs):
            if ticket_id == "b.abc":
                raise error("injected live read failure")
            return real_read(ticket_id, **kwargs)

        monkeypatch.setattr(ticket_ops, "read_ticket", failed_read)

    with patch.object(
        archive_hints, "iter_archive_ticket_files", wraps=archive_hints.iter_archive_ticket_files,
    ) as walk:
        result = show_both(["b.abc"], [hive])
    walk.assert_not_called()
    assert set(result) == {"status", "tickets", "not_found", "errors"}
    assert result["status"] == "success"
    assert result["not_found"] == (["b.abc"] if failure in {"vanished", "value_error"} else [])
    assert len(result["tickets"]) == int(failure == "reference")
    if failure == "reference":
        assert_live(result["tickets"][0], "b.abc")
    if failure in {"parse", "os_error", "reference"}:
        (error_entry,) = result["errors"]
        assert set(error_entry) == {"id", "reason"} and error_entry["id"] == "b.abc"
        assert ("resolver failed" if failure == "reference" else "Failed to read ticket") in error_entry["reason"]
    else:
        assert result["errors"] == []


def test_one_awaited_worker_lookup_batches_only_explicit_unresolved_targets(archive_case, show_both, monkeypatch):
    root, hive, name, specimens = archive_case
    child_id, child_guid, _ = specimens[1]
    bee_id, bee_guid, _ = specimens[0]
    write_ticket_file(
        hive, "b.xyz", children=[child_id], parent="b.par", up_dependencies=["b.dep"],
        down_dependencies=["b.dwn"], reference_materials=[{"value": bee_guid}],
    )
    main_thread = threading.get_ident()
    observed = []
    real_lookup = archive_hints.lookup_archive_hints

    def observe(targets, searched_hives):
        assert threading.get_ident() != main_thread
        with pytest.raises(RuntimeError, match="no running event loop"):
            asyncio.get_running_loop()
        assert get_repo_root() == root
        assert list(load_bees_config().hives) == [name]
        observed.append((list(targets), list(searched_hives)))
        return real_lookup(targets, searched_hives)

    monkeypatch.setattr(ticket_ops, "lookup_archive_hints", observe)
    ids = ["b.xyz", child_guid, "b.zz!", "", bee_id, f"b.{bee_guid}", child_guid, "b.zzz"]
    expected_targets = [child_guid, bee_id, f"b.{bee_guid}", child_guid, "b.zzz"]
    with patch.object(ticket_ops.asyncio, "to_thread", wraps=asyncio.to_thread) as threaded:
        result = show_both(ids, [hive])
    assert observed == [(expected_targets, [(name, str(hive))])] * 2
    assert threaded.call_count == 2  # One awaited lookup for each public interface invocation.
    for invocation in threaded.call_args_list:
        assert invocation.args == (observe, expected_targets, [(name, str(hive))])
    assert [hint["id"] for hint in result["archive_hints"]] == [child_guid, bee_id, f"b.{bee_guid}"]
