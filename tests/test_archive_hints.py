"""Shared Archive Lookup matching, failures, scan budget, freshness and result contract.

Uses real discovery and parsing; direct walker/reader contracts live in
test_archive_paths.py and test_cache.py. Command wiring and CLI/MCP parity are
outside this module's scope.
"""

import logging
import os
from dataclasses import FrozenInstanceError
from pathlib import Path
from unittest.mock import call, patch

import pytest

import src.archive_hints as archive_hints
from src import cache
from src.archive_hints import lookup_archive_hints
from src.config import ConfigLoadError
from src.constants import GUID_LENGTH
from src.reader import read_ticket
from tests.conftest import write_multi_scope_config, write_scoped_config
from tests.helpers import write_ticket_file

pytestmark = pytest.mark.parametrize("multi_hive_config", ["two_hives_isolated"], indirect=True)


@pytest.fixture
def archives(multi_hive_config):
    """Two real registered hives, in configuration order, with isolated cache/config."""
    _, _, config = multi_hive_config
    return [(name, Path(hive["path"])) for name, hive in config["hives"].items()]


def write_archive(hive, ticket_id, guid, layout="long", parents=(), **fields):
    """Write a ticket with an explicit GUID and apply the requested archive rename."""
    tier = ticket_id.split(".", 1)[0]
    path = write_ticket_file(
        (hive / "cemetery").joinpath(*parents), ticket_id,
        type=fields.pop("type", "bee" if tier == "b" else tier), guid=guid, **fields,
    )
    long_name = f"{tier}.{guid}"
    if layout != "short":
        path = path.rename(path.with_name(f"{long_name}.md"))
    if layout == "long":
        directory = path.parent.rename(path.parent.with_name(long_name))
        path = directory / path.name
    return path


@pytest.mark.parametrize("ticket_id", ["b.abc", "t1.abc.de"], ids=["bee", "child"])
@pytest.mark.parametrize(
    "layout,parents",
    [
        pytest.param("short", (), id="skipped_rename"),
        pytest.param("long", (), id="complete_rename"),
        pytest.param("partial", ("b.pqr",), id="file_only_short_parent"),
        pytest.param("partial", ("b." + "pqr".ljust(GUID_LENGTH, "x"),), id="file_only_long_parent"),
    ],
)
def test_matching_table_all_id_forms(archives, ticket_id, layout, parents):
    name, hive = archives[0]
    tier, short = ticket_id.split(".", 1)
    guid = short.replace(".", "").ljust(GUID_LENGTH, "x")
    path = write_archive(hive, ticket_id, guid, layout, parents)
    targets = [ticket_id, f"{tier}.{guid}", guid]

    result = lookup_archive_hints(targets, archives)

    assert [hint["id"] for hint in result.archive_hints] == targets
    assert [hint["matches"] for hint in result.archive_hints] == [[{"hive": name, "path": str(path)}]] * 3
    assert result.non_bee_ids == (frozenset(targets) if tier != "b" else frozenset())


@pytest.mark.parametrize("ticket_id,wrong_tier_id", [("b.abc", "t1.abc.de"), ("t1.abc.de", "b.abc")])
@pytest.mark.parametrize("layout", ["short", "long"], ids=["guid_confirmation", "name_only"])
def test_wrong_tier_and_guid_prefix_are_not_matches(archives, ticket_id, wrong_tier_id, layout):
    _, hive = archives[0]
    # Both tiers' short IDs prefix this GUID, so only the tier/GUID equality rules reject them.
    guid = "abcde".ljust(GUID_LENGTH, "x")
    wrong_guid = "abcde".ljust(GUID_LENGTH, "y")
    write_archive(hive, ticket_id, guid, layout)
    tier = ticket_id.split(".")[0]
    wrong_tier = wrong_tier_id.split(".")[0]

    result = lookup_archive_hints(
        [wrong_tier_id, f"{wrong_tier}.{guid}", f"{tier}.{wrong_guid}", wrong_guid], archives,
    )

    assert result.archive_hints == []
    assert result.non_bee_ids == frozenset()


@pytest.mark.parametrize("ticket_id,stored_type", [("b.abc", "t2"), ("t1.abc.de", "bee")])
def test_filename_controls_matching_and_child_metadata(archives, ticket_id, stored_type):
    name, hive = archives[0]
    tier, short = ticket_id.split(".", 1)
    guid = short.replace(".", "").ljust(GUID_LENGTH, "x")
    path = write_archive(
        hive, ticket_id, guid, "short", ("b.zzz",), type=stored_type, raw_fields={"id": "b.zzz"},
    )
    targets = [ticket_id, f"{tier}.{guid}", guid]

    result = lookup_archive_hints([*targets, "b.zzz"], archives)

    assert [hint["id"] for hint in result.archive_hints] == targets
    assert all(hint["matches"] == [{"hive": name, "path": str(path)}] for hint in result.archive_hints)
    assert result.non_bee_ids == (frozenset(targets) if tier != "b" else frozenset())


def test_reads_only_short_name_confirmation_candidates(archives):
    _, hive = archives[0]
    guid = "abc".ljust(GUID_LENGTH, "x")
    short = write_archive(hive, "b.abc", guid, "short")
    other_guid = "xyz".ljust(GUID_LENGTH, "x")
    write_archive(hive, "b.xyz", other_guid)
    # Even identical frontmatter GUIDs cannot bypass the filename-prefix condition.
    write_archive(hive, "b.zzz", guid, "short")
    targets = ["b.abc", guid, f"b.{guid}", "b.xyz", other_guid]

    with patch("src.archive_hints.read_ticket", wraps=read_ticket) as reader:
        result = lookup_archive_hints(targets, archives)

    reader.assert_called_once_with("b.abc", file_path=short, use_cache=False)
    assert [hint["id"] for hint in result.archive_hints] == targets
    assert all(len(hint["matches"]) == 1 for hint in result.archive_hints)


@pytest.mark.parametrize("layout", ["short", "long"], ids=["short_name", "long_name"])
def test_name_only_matches_need_no_read(archives, layout):
    name, hive = archives[0]
    guid = "abc".ljust(GUID_LENGTH, "x")
    path = write_archive(hive, "b.abc", guid, layout)
    path.write_text("not a readable ticket")
    targets = ["b.abc"] if layout == "short" else ["b.abc", f"b.{guid}", guid]

    with patch("src.archive_hints.read_ticket", side_effect=AssertionError("unexpected read")):
        result = lookup_archive_hints(targets, archives)

    assert [hint["id"] for hint in result.archive_hints] == targets
    assert all(hint["matches"] == [{"hive": name, "path": str(path)}] for hint in result.archive_hints)


@pytest.mark.parametrize("failure", ["parse", "validation", "unreadable", "oserror"])
def test_confirmation_failure_keeps_name_and_other_matches(archives, monkeypatch, caplog, failure):
    name, hive = archives[0]
    guid = "abc".ljust(GUID_LENGTH, "x")
    bad = write_archive(hive, "b.abc", guid, "short")
    renamed = write_archive(hive, "b.abc", guid, "long", ("b.pqr",))
    other = write_archive(hive, "b.xyz", "xyz".ljust(GUID_LENGTH, "x"))
    if failure == "parse":
        bad.write_text("---\ntitle: [\n---\n")
    elif failure == "validation":
        bad.write_text("---\nid: b.abc\ntitle: No schema\ntype: bee\n---\n")
    elif failure == "unreadable":
        real_read = Path.read_text

        def read_text(path, *args, **kwargs):
            if path == bad:
                raise PermissionError("injected unreadable archive")
            return real_read(path, *args, **kwargs)

        monkeypatch.setattr("src.parser.Path.read_text", read_text)
    else:
        # A file disappearing between listing and reading is a raw OSError from read_ticket.
        def disappear(ticket_id, *, file_path, use_cache):
            file_path.unlink()
            return read_ticket(ticket_id, file_path=file_path, use_cache=use_cache)

        monkeypatch.setattr("src.archive_hints.read_ticket", disappear)
    targets = ["b.abc", f"b.{guid}", guid, "b.xyz"]

    with caplog.at_level(logging.WARNING, logger="src.archive_hints"):
        result = lookup_archive_hints(targets, archives)

    assert [hint["id"] for hint in result.archive_hints] == targets
    assert [hint["matches"] for hint in result.archive_hints] == [
        [{"hive": name, "path": str(path)} for path in sorted([bad, renamed])],
        [{"hive": name, "path": str(renamed)}],
        [{"hive": name, "path": str(renamed)}],
        [{"hive": name, "path": str(other)}],
    ]
    assert any(record.levelno == logging.WARNING and str(bad) in record.message for record in caplog.records)


@pytest.mark.parametrize("direct_exists", [False, True], ids=["absent_cemetery", "direct_cemetery"])
def test_only_direct_cemetery_of_supplied_hives_is_searched(archives, direct_exists):
    name, hive = archives[0]
    guid = "abc".ljust(GUID_LENGTH, "x")
    write_ticket_file(hive, "b.abc", guid=guid)
    write_archive(hive / "elsewhere", "b.abc", guid)
    write_archive(archives[1][1], "b.abc", guid)
    expected = []
    if direct_exists:
        path = write_archive(hive, "b.abc", guid)
        expected = [{"hive": name, "path": str(path)}]

    result = lookup_archive_hints(["b.abc"], [archives[0]])

    assert [hint["matches"] for hint in result.archive_hints] == ([expected] if expected else [])


@pytest.mark.parametrize("boundary", ["marker", "registered", "other_scope", "enclosing_hive"])
def test_cemetery_in_another_hive_is_skipped(archives, mock_global_bees_dir, monkeypatch, boundary):
    name, hive = archives[0]
    write_archive(hive, "b.abc", "abc".ljust(GUID_LENGTH, "x"))
    cemetery = hive / "cemetery"
    nested = {"nested": {"path": str(cemetery), "display_name": "Nested"}}
    if boundary == "marker":
        (cemetery / ".hive").mkdir()
    elif boundary == "registered":
        write_scoped_config(mock_global_bees_dir, hive.parent, {"hives": nested})
    elif boundary == "other_scope":
        write_multi_scope_config(mock_global_bees_dir, {"/elsewhere/**": {"hives": nested}})
    else:
        # The lookup must also honor an enclosing ancestor returned by its guard.
        monkeypatch.setattr("src.archive_hints.find_enclosing_hive_root", lambda *_: hive / "another_hive")

    with patch("src.archive_hints.iter_archive_ticket_files", side_effect=AssertionError("nested hive scanned")):
        result = lookup_archive_hints(["b.abc"], [(name, hive)])

    assert result.archive_hints == []
    assert result.non_bee_ids == frozenset()


@pytest.mark.parametrize("stage", ["walk", "enclosing_check"])
@pytest.mark.parametrize("error_type", [OSError, ValueError, ConfigLoadError], ids=["oserror", "valueerror", "config"])
def test_failed_hive_discards_partial_matches_and_metadata(archives, monkeypatch, caplog, stage, error_type):
    _, failed_hive = archives[0]
    good_name, good_hive = archives[1]
    guid = "abcde".ljust(GUID_LENGTH, "x")
    child = write_archive(failed_hive, "t1.abc.de", guid)
    good = write_archive(good_hive, "b.abc", guid)
    error = ConfigLoadError(failed_hive, "injected") if error_type is ConfigLoadError else error_type("injected")
    yielded = []
    real_walk = archive_hints.iter_archive_ticket_files
    real_check = archive_hints.find_enclosing_hive_root

    def walk(cemetery):
        for path in real_walk(cemetery):
            yield path
            if cemetery == failed_hive / "cemetery":
                yielded.append(path)
                raise error

    def check(hive, cemetery):
        if hive == failed_hive:
            raise error
        return real_check(hive, cemetery)

    monkeypatch.setattr(
        archive_hints, "iter_archive_ticket_files" if stage == "walk" else "find_enclosing_hive_root",
        walk if stage == "walk" else check,
    )
    with caplog.at_level(logging.WARNING, logger="src.archive_hints"):
        result = lookup_archive_hints(["t1.abc.de", guid, "b.abc"], archives)

    assert [hint["id"] for hint in result.archive_hints] == [guid, "b.abc"]
    assert all(hint["matches"] == [{"hive": good_name, "path": str(good)}] for hint in result.archive_hints)
    assert result.non_bee_ids == frozenset()
    assert yielded == ([child] if stage == "walk" else [])
    assert any(record.levelno == logging.WARNING for record in caplog.records)


@pytest.mark.parametrize("targets", [[], ["", "b.zz!", "../b.abc", "/tmp/b.abc", "B.abc"]], ids=["empty", "other_only"])
def test_ineligible_batches_do_not_walk(archives, targets):
    write_archive(archives[0][1], "b.abc", "abc".ljust(GUID_LENGTH, "x"))
    with patch("src.archive_hints.iter_archive_ticket_files", side_effect=AssertionError("ineligible scan")):
        result = lookup_archive_hints(targets, archives)
    assert result.archive_hints == []
    assert result.non_bee_ids == frozenset()


def test_mixed_repeated_targets_walk_each_hive_once(archives):
    guid = "abc".ljust(GUID_LENGTH, "x")
    paths = [write_archive(hive, "b.abc", guid) for _, hive in archives]
    targets = ["b.abc", f"b.{guid}", guid]
    with patch("src.archive_hints.iter_archive_ticket_files", wraps=archive_hints.iter_archive_ticket_files) as walker:
        result = lookup_archive_hints(
            iter([*targets, "../b.abc", str(paths[0]), "b.zz!", *targets, "b.zzz"]), iter(archives),
        )
    assert walker.call_args_list == [call(hive / "cemetery") for _, hive in archives]
    assert [hint["id"] for hint in result.archive_hints] == targets
    assert all(len(hint["matches"]) == 2 for hint in result.archive_hints)


def test_successive_calls_see_new_changed_renamed_and_removed_files(archives):
    _, hive = archives[0]
    guid = "abc".ljust(GUID_LENGTH, "x")
    changed_guid = "abc".ljust(GUID_LENGTH, "y")
    assert lookup_archive_hints([guid], archives).archive_hints == []
    path = write_archive(hive, "b.abc", guid, "short")
    assert lookup_archive_hints([guid], archives).archive_hints[0]["matches"][0]["path"] == str(path)

    before = path.stat()
    path.write_text(path.read_text().replace(guid, changed_guid))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert [hint["id"] for hint in lookup_archive_hints([guid, changed_guid], archives).archive_hints] == [changed_guid]

    path = path.rename(path.with_name(f"b.{changed_guid}.md"))
    assert lookup_archive_hints([changed_guid], archives).archive_hints[0]["matches"][0]["path"] == str(path)
    path.unlink()
    assert lookup_archive_hints([changed_guid], archives).archive_hints == []


def test_guid_confirmation_never_exposes_archive_to_id_only_read(archives):
    _, hive = archives[0]
    guid = "abc".ljust(GUID_LENGTH, "x")
    write_archive(hive, "b.abc", guid, "short")
    assert cache.get("b.abc") is None

    result = lookup_archive_hints([guid], archives)

    assert [hint["id"] for hint in result.archive_hints] == [guid]
    # No clear/reset between the real GUID read and the ID-only lookup.
    with pytest.raises(FileNotFoundError):
        read_ticket("b.abc")
    assert cache.get("b.abc") is None


def test_result_order_wire_fields_messages_and_immutability(archives):
    first_name, first_hive = archives[1]
    second_name, second_hive = archives[0]
    guid = "abcde".ljust(GUID_LENGTH, "x")
    child = write_archive(first_hive, "t1.abc.de", guid, title="Hidden title", body="Hidden body")
    first = write_archive(first_hive, "b.abc", guid)
    # Create the lexically later path first to distinguish sorting from filesystem order.
    later = write_archive(second_hive, "b.abc", "abcde".ljust(GUID_LENGTH, "y"))
    second = write_archive(second_hive, "b.abc", guid)

    result = lookup_archive_hints([guid, "t1.abc.de", "b.abc", guid, "b.zzz", "b.abc"], reversed(archives))

    assert result.archive_hints == [
        {
            "id": guid,
            "message": (
                f"{guid} matches 3 archived tickets: hive '{first_name}': {first}; "
                f"hive '{first_name}': {child}; hive '{second_name}': {second}. "
                "bees does not read archived tickets; open the files directly."
            ),
            "matches": [
                {"hive": first_name, "path": str(first)}, {"hive": first_name, "path": str(child)},
                {"hive": second_name, "path": str(second)},
            ],
        },
        {
            "id": "t1.abc.de",
            "message": (
                f"t1.abc.de is an archived ticket in hive '{first_name}': {child}. "
                "bees does not read archived tickets; open the file directly."
            ),
            "matches": [{"hive": first_name, "path": str(child)}],
        },
        {
            "id": "b.abc",
            "message": (
                f"b.abc matches 3 archived tickets: hive '{first_name}': {first}; "
                f"hive '{second_name}': {second}; hive '{second_name}': {later}. "
                "bees does not read archived tickets; open the files directly."
            ),
            "matches": [
                {"hive": first_name, "path": str(first)}, {"hive": second_name, "path": str(second)},
                {"hive": second_name, "path": str(later)},
            ],
        },
    ]
    assert all(Path(match["path"]).is_absolute() for hint in result.archive_hints for match in hint["matches"])
    assert result.non_bee_ids == frozenset({guid, "t1.abc.de"})
    for field, replacement in (("archive_hints", []), ("non_bee_ids", frozenset())):
        with pytest.raises(FrozenInstanceError):
            setattr(result, field, replacement)
