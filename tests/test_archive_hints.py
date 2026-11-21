"""Shared Archive Lookup matching, resolved ownership, failures and freshness.

Uses real discovery and parsing; direct walker/reader contracts live in
test_archive_paths.py and test_cache.py. Command wiring and CLI/MCP parity are
outside this module's scope.
"""

import errno
import logging
import os
import stat
from dataclasses import FrozenInstanceError
from pathlib import Path
from unittest.mock import call, patch

import pytest

import src.archive_hints as archive_hints
from src import cache
from src.archive_hints import lookup_archive_hints
from src.config import ConfigLoadError, load_global_config
from src.constants import GUID_LENGTH
from src.reader import read_ticket
from tests.archive_helpers import cemetery_snapshot
from tests.conftest import write_multi_scope_config, write_scoped_config
from tests.helpers import write_ticket_file

pytestmark = pytest.mark.parametrize("multi_hive_config", ["two_hives_isolated"], indirect=True)


@pytest.fixture
def archives(multi_hive_config):
    """Two real registered hives, in configuration order, with isolated cache/config."""
    _, _, config = multi_hive_config
    return [(name, Path(hive["path"])) for name, hive in config["hives"].items()]


@pytest.fixture(params=["marker", "registered", "registered_alias"])
def foreign_hive(archives, tmp_path, mock_global_bees_dir, request):
    """A separate owner, marked only or registered only outside the caller's scope."""
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    if request.param == "marker":
        (foreign / ".hive").mkdir()
    else:
        registered = foreign
        if request.param == "registered_alias":
            registered = tmp_path / "foreign_alias"
            registered.symlink_to(foreign, target_is_directory=True)
        write_multi_scope_config(mock_global_bees_dir, {
            **load_global_config()["scopes"],
            "/elsewhere/**": {"hives": {"foreign": {"path": str(registered)}}},
        })
    return foreign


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


@pytest.mark.parametrize("boundary", ["marker", "registered", "other_scope"])
def test_cemetery_in_another_hive_is_skipped(archives, mock_global_bees_dir, boundary):
    name, hive = archives[0]
    write_archive(hive, "b.abc", "abc".ljust(GUID_LENGTH, "x"))
    cemetery = hive / "cemetery"
    nested = {"nested": {"path": str(cemetery), "display_name": "Nested"}}
    if boundary == "marker":
        (cemetery / ".hive").mkdir()
    elif boundary == "registered":
        write_scoped_config(mock_global_bees_dir, hive.parent, {"hives": nested})
    else:
        write_multi_scope_config(mock_global_bees_dir, {"/elsewhere/**": {"hives": nested}})

    with patch("src.archive_hints.iter_archive_ticket_files", side_effect=AssertionError("nested hive scanned")):
        result = lookup_archive_hints(["b.abc"], [(name, hive)])

    assert result.archive_hints == []
    assert result.non_bee_ids == frozenset()


@pytest.mark.parametrize("stage", ["walk", "ownership_check"])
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
    real_check = archive_hints.ArchiveHiveBoundary.is_foreign

    def walk(cemetery):
        for path in real_walk(cemetery):
            yield path
            if cemetery == failed_hive / "cemetery":
                yielded.append(path)
                raise error

    def check(boundary, path, *, is_file=False):
        if boundary.hive_root == failed_hive:
            raise error
        return real_check(boundary, path, is_file=is_file)

    if stage == "walk":
        monkeypatch.setattr(archive_hints, "iter_archive_ticket_files", walk)
    else:
        monkeypatch.setattr(archive_hints.ArchiveHiveBoundary, "is_foreign", check)
    with caplog.at_level(logging.WARNING, logger="src.archive_hints"):
        result = lookup_archive_hints(["t1.abc.de", guid, "b.abc"], archives)

    assert [hint["id"] for hint in result.archive_hints] == [guid, "b.abc"]
    assert all(hint["matches"] == [{"hive": good_name, "path": str(good)}] for hint in result.archive_hints)
    assert result.non_bee_ids == frozenset()
    assert yielded == ([child] if stage == "walk" else [])
    assert any(record.levelno == logging.WARNING for record in caplog.records)


@pytest.mark.parametrize("destination", ["root", "cemetery", "interior"])
def test_foreign_cemetery_link_is_rejected_before_walk(archives, foreign_hive, destination):
    _, hive = archives[0]
    child = write_archive(foreign_hive, "t1.abc.de", "abcde".ljust(GUID_LENGTH, "x"))
    target = foreign_hive if destination == "root" else foreign_hive / destination
    target.mkdir(exist_ok=True)
    if destination != "cemetery":
        child.parent.rename(target / child.parent.name)
    (hive / "cemetery").symlink_to(target, target_is_directory=True)

    with patch.object(archive_hints, "iter_archive_ticket_files", side_effect=AssertionError("foreign walk")):
        result = lookup_archive_hints(["t1.abc.de"], [archives[0]])

    assert result.archive_hints == []
    assert result.non_bee_ids == frozenset()


@pytest.mark.parametrize("arrangement", ["registered_alias", "nested_hive", "unowned_cemetery"])
def test_supported_roots_keep_lexical_hint_paths(archives, tmp_path, mock_global_bees_dir, arrangement):
    name, hive = archives[0]
    searched = hive
    if arrangement == "registered_alias":
        searched = tmp_path / "own_alias"
        searched.symlink_to(hive, target_is_directory=True)
        write_scoped_config(mock_global_bees_dir, hive.parent, {"hives": {name: {"path": str(searched)}}})
    elif arrangement == "nested_hive":
        # An unmarked searched root must win over its marked and registered outer hive.
        searched = hive / "nested"
    guid = "abc".ljust(GUID_LENGTH, "x")
    path = write_archive(searched, "b.abc", guid, "short")
    if arrangement == "unowned_cemetery":
        unowned = tmp_path / "unowned"
        (hive / "cemetery").rename(unowned)
        (hive / "cemetery").symlink_to(unowned, target_is_directory=True)

    result = lookup_archive_hints(["b.abc", guid], [(name, searched)])

    assert [hint["id"] for hint in result.archive_hints] == ["b.abc", guid]
    assert all(hint["matches"] == [{"hive": name, "path": str(path)}] for hint in result.archive_hints)
    assert result.non_bee_ids == frozenset()


@pytest.mark.parametrize("layout", ["long", "short"], ids=["name_only", "guid_confirmation"])
def test_foreign_file_link_is_never_matched_or_read(archives, foreign_hive, layout):
    name, hive = archives[0]
    guid = "abcde".ljust(GUID_LENGTH, "x")
    foreign = write_archive(foreign_hive, "t1.abc.de", guid, layout)
    link = write_archive(hive, "t1.abc.de", guid, layout)
    link.unlink()
    link.symlink_to(foreign)
    own = write_archive(hive, "b.xyz", "xyz".ljust(GUID_LENGTH, "y"))

    with patch.object(archive_hints, "read_ticket", wraps=read_ticket) as reader:
        result = lookup_archive_hints(["t1.abc.de", f"t1.{guid}", guid, "b.xyz"], [archives[0]])

    reader.assert_not_called()
    assert [hint["id"] for hint in result.archive_hints] == ["b.xyz"]
    assert result.archive_hints[0]["matches"] == [{"hive": name, "path": str(own)}]
    assert result.non_bee_ids == frozenset()


@pytest.mark.parametrize("owner", ["own", "unowned"])
def test_allowed_file_links_keep_name_and_guid_matches(archives, tmp_path, owner):
    name, hive = archives[0]
    guid = "abcde".ljust(GUID_LENGTH, "x")
    target_root = hive / "artifacts" if owner == "own" else tmp_path / "unowned"
    target = write_ticket_file(target_root, "t1.abc.de", type="t1", guid=guid)
    link = write_archive(hive, "t1.abc.de", guid, "short")
    link.unlink()
    link.symlink_to(target)
    targets = ["t1.abc.de", f"t1.{guid}", guid]

    result = lookup_archive_hints(targets, [archives[0]])

    assert [hint["id"] for hint in result.archive_hints] == targets
    assert all(hint["matches"] == [{"hive": name, "path": str(link)}] for hint in result.archive_hints)
    assert result.non_bee_ids == frozenset(targets)


@pytest.mark.parametrize("change", ["link_target", "registration", "rejected_registration"])
def test_successive_calls_refresh_resolved_ownership(archives, tmp_path, mock_global_bees_dir, change):
    name, hive = archives[0]
    guid = "abc".ljust(GUID_LENGTH, "x")
    path = write_archive(hive, "b.abc", guid)
    foreign = write_archive(archives[1][1], "b.abc", guid)
    unowned = tmp_path / "unowned"
    cemetery = hive / "cemetery"
    cemetery.rename(unowned)
    cemetery.symlink_to(unowned, target_is_directory=True)
    scopes = load_global_config()["scopes"]
    before = lookup_archive_hints(["b.abc"], [archives[0]])
    assert before.archive_hints[0]["matches"] == [{"hive": name, "path": str(path)}]

    if change == "link_target":
        cemetery.unlink()
        cemetery.symlink_to(foreign.parent.parent, target_is_directory=True)
    else:
        entry = {"path": str(unowned)}
        if change == "rejected_registration":
            entry["undertaker_schedule"] = {"interval_seconds": 0}
        write_multi_scope_config(mock_global_bees_dir, {
            **scopes, "/elsewhere/**": {"hives": {"new_owner": entry}},
        })
    assert lookup_archive_hints(["b.abc"], [archives[0]]).archive_hints == []

    if change == "link_target":
        cemetery.unlink()
        cemetery.symlink_to(unowned, target_is_directory=True)
    else:
        write_multi_scope_config(mock_global_bees_dir, scopes)
    assert lookup_archive_hints(["b.abc"], [archives[0]]) == before


@pytest.mark.parametrize("rejected", [False, True], ids=["loop_only", "parser_rejected_loop"])
def test_persistent_loop_registration_keeps_healthy_matches(
    archives, tmp_path, mock_global_bees_dir, caplog, rejected,
):
    guid = "abcde".ljust(GUID_LENGTH, "x")
    paths = [write_archive(hive, "t1.abc.de", guid) for _, hive in archives]
    # A proven loop must also leave an otherwise unowned linked cemetery usable.
    cemetery = archives[0][1] / "cemetery"
    unowned = tmp_path / "unowned"
    cemetery.rename(unowned)
    cemetery.symlink_to(unowned, target_is_directory=True)
    targets = ["t1.abc.de", f"t1.{guid}", guid]
    control = lookup_archive_hints(targets, archives)
    matches = [{"hive": name, "path": str(path)} for (name, _), path in zip(archives, paths, strict=True)]
    assert [hint["matches"] for hint in control.archive_hints] == [matches] * len(targets)
    assert control.non_bee_ids == frozenset(targets)

    loop = tmp_path / "registration_loop"
    loop.symlink_to(loop.name)
    entry = {"path": str(loop)}
    if rejected:
        entry["undertaker_schedule"] = {"interval_seconds": 0}
    write_multi_scope_config(mock_global_bees_dir, {
        **load_global_config()["scopes"], "/elsewhere/**": {"hives": {"unusable": entry}},
    })
    before = cemetery_snapshot([hive for _, hive in archives])
    caplog.clear()

    assert lookup_archive_hints(targets, archives) == control

    warning, = [record for record in caplog.records if record.levelno >= logging.WARNING]
    assert "unusable" in warning.message and "/elsewhere/**" in warning.message
    assert "loop" in warning.message.lower()
    assert loop.is_symlink()  # The failure persists for the entire lookup.
    assert cemetery_snapshot([hive for _, hive in archives]) == before


@pytest.mark.parametrize("failure,proven_loop", [
    pytest.param("eloop", True, id="oserror_eloop"),
    pytest.param("legacy_eloop", True, id="runtime_wrapping_eloop"),
    pytest.param("io", False, id="non_loop_oserror"),
    pytest.param("value", False, id="non_loop_valueerror"),
    pytest.param("runtime", False, id="loop_text_without_eloop"),
])
def test_registration_resolution_classification_preserves_ordinary_hives(
    archives, tmp_path, mock_global_bees_dir, monkeypatch, caplog, failure, proven_loop,
):
    guid = "abc".ljust(GUID_LENGTH, "x")
    paths = [write_archive(hive, "b.abc", guid) for _, hive in archives]
    cemetery = archives[0][1] / "cemetery"
    unowned = tmp_path / "unowned"
    cemetery.rename(unowned)
    cemetery.symlink_to(unowned, target_is_directory=True)
    registration = tmp_path / "unresolved"
    registration.mkdir()
    write_multi_scope_config(mock_global_bees_dir, {
        **load_global_config()["scopes"],
        "/elsewhere/**": {"hives": {"unresolved": {"path": str(registration)}}},
    })
    real_resolve = Path.resolve

    def resolve(path, *args, **kwargs):
        if path == registration:
            if failure == "eloop":
                raise OSError(errno.ELOOP, "injected loop")
            if failure == "legacy_eloop":
                try:
                    raise OSError(errno.ELOOP, "injected loop")
                except OSError as error:
                    raise RuntimeError("wrapped loop") from error
            if failure == "io":
                raise OSError(errno.EIO, "injected I/O error")
            if failure == "value":
                raise ValueError("injected non-loop failure")
            raise RuntimeError("Symlink loop text without ELOOP evidence")
        return real_resolve(path, *args, **kwargs)

    # Only exceptional resolver forms are injected; ownership and traversal remain real.
    monkeypatch.setattr(Path, "resolve", resolve)
    caplog.clear()
    result = lookup_archive_hints([guid], archives)

    expected = [{"hive": name, "path": str(path)} for (name, _), path in zip(archives, paths, strict=True)]
    assert result.archive_hints[0]["matches"] == (expected if proven_loop else expected[1:])
    assert result.non_bee_ids == frozenset()
    registration_warning, = [r for r in caplog.records if "ownership registration" in r.message]
    assert registration_warning.levelno == logging.WARNING
    assert "unresolved" in registration_warning.message and "/elsewhere/**" in registration_warning.message
    uncertain = [r for r in caplog.records if "uncertain" in r.message]
    assert len(uncertain) == (0 if proven_loop else 1)
    if uncertain:
        assert str(cemetery) in uncertain[0].message


def test_unresolvable_alias_owner_of_ordinary_cemetery_keeps_hint(
    archives, tmp_path, mock_global_bees_dir, caplog,
):
    """PM-H3-1 / SR-2.2a: an unresolved owner does not suppress ordinary archives."""
    if os.geteuid() == 0:
        pytest.skip("Root bypasses directory search permissions")
    name, hive = archives[0]
    path = write_archive(hive, "b.abc", "abc".ljust(GUID_LENGTH, "x"))
    locked = tmp_path / "locked"
    locked.mkdir()
    registration = locked / "alias"
    registration.symlink_to(hive / "cemetery", target_is_directory=True)
    write_multi_scope_config(mock_global_bees_dir, {
        **load_global_config()["scopes"],
        "/elsewhere/**": {"hives": {"inaccessible": {"path": str(registration)}}},
    })
    assert lookup_archive_hints(["b.abc"], archives).archive_hints == []
    before = cemetery_snapshot([hive])
    mode = stat.S_IMODE(locked.stat().st_mode)
    try:
        locked.chmod(0)
        with pytest.raises(PermissionError):
            registration.resolve(strict=True)
        result = lookup_archive_hints(["b.abc"], archives)
        assert result.archive_hints[0]["matches"] == [{"hive": name, "path": str(path)}]
        assert "ownership snapshot is incomplete" in caplog.text
        assert cemetery_snapshot([hive]) == before
    finally:
        locked.chmod(mode)
    assert lookup_archive_hints(["b.abc"], archives).archive_hints == []


@pytest.mark.parametrize("owner,link_kind", [
    pytest.param("external", "cemetery", id="external_foreign_cemetery"),
    pytest.param("external", "file", id="external_foreign_file"),
    pytest.param("nested", "cemetery", id="nested_foreign_cemetery"),
    pytest.param("nested", "file", id="nested_foreign_file"),
    pytest.param("own", "cemetery", id="own_cemetery_link"),
    pytest.param("own", "file", id="own_file_link"),
    pytest.param("own", "root_alias", id="ordinary_cemetery_under_root_alias"),
])
def test_inaccessible_registration_skips_links_and_keeps_ordinary_matches(
    archives, tmp_path, mock_global_bees_dir, caplog, owner, link_kind,
):
    if os.geteuid() == 0:
        pytest.skip("Root bypasses directory search permissions")
    name, hive = archives[0]
    good_name, good_hive = archives[1]
    guid = "abcde".ljust(GUID_LENGTH, "x")
    child = write_archive(hive, "t1.abc.de", guid, "short")
    good = write_archive(good_hive, "b.abc", guid)
    target_root = (tmp_path if owner == "external" else hive) / "linked_target"
    target_root.mkdir()
    searched = list(archives)
    if link_kind == "cemetery":
        (hive / "cemetery").rename(target_root / "cemetery")
        (hive / "cemetery").symlink_to(target_root / "cemetery", target_is_directory=True)
    elif link_kind == "file":
        target = write_archive(target_root, "t1.abc.de", guid, "short")
        child.unlink()
        child.symlink_to(target)
    else:
        alias = tmp_path / "searched_alias"
        alias.symlink_to(hive, target_is_directory=True)
        searched[0] = (name, alias)
        child = alias / child.relative_to(hive)
    own_name, own_root = searched[1] if link_kind == "cemetery" else searched[0]
    own = write_archive(own_root, "b.own", "own".ljust(GUID_LENGTH, "y"))
    locked = tmp_path / "locked"
    locked.mkdir()
    registered_root = target_root if owner != "own" else tmp_path / "unrelated"
    registered_root.mkdir(exist_ok=True)
    registration = locked / "alias"
    registration.symlink_to(registered_root, target_is_directory=True)
    write_multi_scope_config(mock_global_bees_dir, {
        **load_global_config()["scopes"],
        "/elsewhere/**": {"hives": {"inaccessible": {"path": str(registration)}}},
    })
    targets = ["t1.abc.de", guid, "b.abc", "b.own"]
    control = lookup_archive_hints(targets, searched)
    surviving_ids = [guid, "b.abc", "b.own"]
    surviving_matches = [[{"hive": good_name, "path": str(good)}]] * 2 + [
        [{"hive": own_name, "path": str(own)}],
    ]
    if owner != "own":
        assert [hint["id"] for hint in control.archive_hints] == surviving_ids
        assert [hint["matches"] for hint in control.archive_hints] == surviving_matches
        assert control.non_bee_ids == frozenset()
    else:
        assert [hint["id"] for hint in control.archive_hints] == targets
        assert control.archive_hints[0]["matches"] == [{"hive": name, "path": str(child)}]
        assert control.non_bee_ids == frozenset(["t1.abc.de", guid])
    snapshot_hives = [hive, good_hive, target_root]
    before = cemetery_snapshot(snapshot_hives)
    mode = stat.S_IMODE(locked.stat().st_mode)
    try:
        locked.chmod(0)
        with pytest.raises(PermissionError):
            registration.resolve(strict=True)
        caplog.clear()
        result = lookup_archive_hints(targets, searched)
        if link_kind == "root_alias":
            assert result == control
        else:
            assert [hint["id"] for hint in result.archive_hints] == surviving_ids
            assert [hint["matches"] for hint in result.archive_hints] == surviving_matches
            assert result.non_bee_ids == frozenset()
        warning, = [r for r in caplog.records if "ownership registration" in r.message]
        assert warning.levelno == logging.WARNING
        assert "inaccessible" in warning.message and "/elsewhere/**" in warning.message
        assert str(registration) in warning.message and "Permission denied" in warning.message
        uncertain = [r for r in caplog.records if "uncertain" in r.message]
        assert len(uncertain) == (0 if link_kind == "root_alias" else 1)
        if uncertain:
            assert str(hive / "cemetery" if link_kind == "cemetery" else child) in uncertain[0].message
        assert cemetery_snapshot(snapshot_hives) == before
    finally:
        locked.chmod(mode)
    # Restoring access immediately restores the complete view, without cache resets.
    assert lookup_archive_hints(targets, searched) == control


def test_looping_searched_cemetery_discards_only_that_hive(archives, caplog):
    failed_name, failed = archives[0]
    good_name, good_hive = archives[1]
    (failed / "cemetery").symlink_to("cemetery", target_is_directory=True)
    good = write_archive(good_hive, "b.abc", "abc".ljust(GUID_LENGTH, "x"))

    result = lookup_archive_hints(["b.abc"], archives)

    assert result.archive_hints[0]["matches"] == [{"hive": good_name, "path": str(good)}]
    assert result.non_bee_ids == frozenset()
    warning, = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert failed_name in warning.message and "loop" in warning.message.lower()


@pytest.mark.parametrize("failure", [
    "root_resolution", "config_load", "cemetery_resolution", "cemetery_marker",
])
def test_ownership_setup_failure_skips_walk(archives, mock_global_bees_dir, monkeypatch, caplog, failure):
    failed_name, failed = archives[0]
    good_name, good_hive = archives[1]
    guid = "abcde".ljust(GUID_LENGTH, "x")
    write_archive(failed, "t1.abc.de", guid)
    good = write_archive(good_hive, "b.abc", guid)
    injected = []
    real_resolve, real_stat = Path.resolve, Path.stat

    def resolve(path, *args, **kwargs):
        bad_path = failed if failure == "root_resolution" else failed / "cemetery"
        if path == bad_path and not injected:
            injected.append(path)
            raise PermissionError("injected ownership resolution failure")
        return real_resolve(path, *args, **kwargs)

    def stat(path, *args, **kwargs):
        if path == failed / "cemetery" / ".hive":
            injected.append(path)
            raise PermissionError("injected ownership probe failure")
        return real_stat(path, *args, **kwargs)

    def load_config():
        if not injected:
            injected.append("config")
            raise ConfigLoadError(mock_global_bees_dir / "config.json", "injected transient failure")
        return load_global_config()

    if failure == "config_load":
        monkeypatch.setattr("src.config.load_global_config", load_config)
    elif failure == "cemetery_marker":
        monkeypatch.setattr(Path, "stat", stat)
    else:
        monkeypatch.setattr(Path, "resolve", resolve)
    with caplog.at_level(logging.WARNING, logger="src.archive_hints"), patch.object(
        archive_hints, "iter_archive_ticket_files", wraps=archive_hints.iter_archive_ticket_files,
    ) as walker:
        result = lookup_archive_hints(["t1.abc.de", guid, "b.abc"], archives)

    assert injected
    walker.assert_called_once_with(good_hive / "cemetery")
    assert [hint["id"] for hint in result.archive_hints] == [guid, "b.abc"]
    assert all(hint["matches"] == [{"hive": good_name, "path": str(good)}] for hint in result.archive_hints)
    assert result.non_bee_ids == frozenset()
    assert any(r.levelno == logging.WARNING and failed_name in r.message for r in caplog.records)


@pytest.mark.parametrize("failure", ["resolution", "marker_probe", "real_loop", "legacy_loop_error"])
def test_file_ownership_failure_discards_processed_child(archives, tmp_path, monkeypatch, caplog, failure):
    failed_name, failed = archives[0]
    good_name, good_hive = archives[1]
    guid = "abcde".ljust(GUID_LENGTH, "x")
    child = write_archive(failed, "t1.abc.de", guid, "short")
    good = write_archive(good_hive, "b.abc", guid)
    link_guid = "zzzzz".ljust(GUID_LENGTH, "y")
    link = write_archive(failed, "t1.zzz.zz", link_guid, "short")
    target = write_ticket_file(tmp_path / "unowned", "t1.zzz.zz", type="t1", guid=link_guid)
    link.unlink()
    link.symlink_to(link.name if failure == "real_loop" else target)
    assert child < link
    real_resolve, real_stat = Path.resolve, Path.stat

    def resolve(path, *args, **kwargs):
        if path == link:
            # Older supported Python raises RuntimeError here; only this resolver seam is injected.
            error = RuntimeError if failure == "legacy_loop_error" else PermissionError
            raise error("injected file resolution failure")
        return real_resolve(path, *args, **kwargs)

    def stat(path, *args, **kwargs):
        if path == target.parent / ".hive":
            raise PermissionError("injected file ownership probe failure")
        return real_stat(path, *args, **kwargs)

    if failure == "marker_probe":
        monkeypatch.setattr(Path, "stat", stat)
    elif failure != "real_loop":
        monkeypatch.setattr(Path, "resolve", resolve)
    with caplog.at_level(logging.WARNING, logger="src.archive_hints"), patch.object(
        archive_hints, "read_ticket", wraps=read_ticket,
    ) as reader:
        result = lookup_archive_hints(["t1.abc.de", guid, "b.abc", "t1.zzz.zz"], archives)

    # The real child GUID read finishes before the later link fails, not while sorted() collects paths.
    reader.assert_called_once_with("t1.abc.de", file_path=child, use_cache=False)
    assert [hint["id"] for hint in result.archive_hints] == [guid, "b.abc"]
    assert all(hint["matches"] == [{"hive": good_name, "path": str(good)}] for hint in result.archive_hints)
    assert result.non_bee_ids == frozenset()
    assert any(r.levelno == logging.WARNING and failed_name in r.message for r in caplog.records)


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
