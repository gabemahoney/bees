"""Public clone archive hints: source report slots, destination views and selector consumption.

Core cloning and failure details stay in test_clone_bee.py/test_cli_clone_bee.py.
Rejected-registration continuation is checked here through destination-free clone;
other selector edge cases and matching/cache rules stay in their own suites.
"""

import asyncio
import json
import logging
import shutil
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src import archive_hints, mcp_clone_bee
from src.config import load_global_config, save_global_config
from src.constants import GUID_LENGTH
from src.reader import read_ticket
from src.repo_context import get_owning_scope, get_repo_root
from tests import archive_helpers
from tests.archive_helpers import assert_hint, prepend_archive_registration, write_archive, write_live
from tests.conftest import write_multi_scope_config, write_queen_repos_config
from tests.helpers import break_config_with_trailing_comma, tree_snapshot

write_case = archive_helpers.write_case
write_call = archive_helpers.write_call
write_both = archive_helpers.write_both


clone_case = archive_helpers.destination_case


@pytest.fixture
def clone_io():
    """Wrap the real selector, lookup and walker; retain their thread/view observations."""
    observations, selections = [], []
    real_lookup = mcp_clone_bee.lookup_archive_hints
    real_select = mcp_clone_bee.select_write_archive_hives

    def lookup(targets, hives):
        observations.append(SimpleNamespace(
            targets=list(targets), hives=list(hives), thread=threading.get_ident(),
            root=get_repo_root(), owner=get_owning_scope(),
        ))
        return real_lookup(targets, hives)

    def select(*args, **kwargs):
        hives = real_select(*args, **kwargs)
        selections.append(SimpleNamespace(
            hives=hives, thread=threading.get_ident(), root=get_repo_root(), owner=get_owning_scope(),
        ))
        return hives

    with (
        patch.object(mcp_clone_bee, "lookup_archive_hints", side_effect=lookup) as scan,
        patch.object(mcp_clone_bee, "select_write_archive_hives", side_effect=select) as selector,
        patch.object(archive_hints, "iter_archive_ticket_files",
                     wraps=archive_hints.iter_archive_ticket_files) as walk,
    ):
        yield SimpleNamespace(lookup=scan, select=selector, walk=walk,
                              observations=observations, selections=selections)


def assert_no_clone_archive_io(io):
    """Ineligible clone calls perform no new selection, lookup or cemetery walk."""
    io.select.assert_not_called()
    io.lookup.assert_not_called()
    io.walk.assert_not_called()


@pytest.mark.parametrize("child", [False, True], ids=["bee", "child"])
@pytest.mark.parametrize("form", ["short", "long", "guid"], ids=["ticket_id", "long_form", "bare_guid"])
@pytest.mark.parametrize("named", [False, True], ids=["source_hive_default", "valid_destination"])
def test_archived_report_slots_transport_parity_and_worker_budget(clone_case, write_both, clone_io, child, form, named):
    env = clone_case
    short, guid, path = env.specimens[child]
    target = {"short": short, "long": f"{short.split('.')[0]}.{guid}", "guid": guid}[form]
    before = tree_snapshot(env.root)
    with patch.object(mcp_clone_bee.asyncio, "to_thread", wraps=asyncio.to_thread) as threaded:
        result = write_both("clone_bee", target, env.hives, hive="destination" if named else None, exit_code=1,
                            root=env.root)
    assert threaded.call_count == 2
    hint, = result["archive_hints"]
    assert_hint(hint, target, [(env.name, path)])
    if form == "short" and not child:
        error_type, message = "bee_not_found", f"Bee '{target}' not found in any registered hive."
    else:
        error_type = "invalid_source_type"
        message = hint["message"] + (" Only bee tickets (b. prefix) can be cloned." if child else "")
    assert result == {"status": "error", "error_type": error_type, "message": message, "archive_hints": [hint]}
    assert "Only bee tickets" not in hint["message"]
    assert tree_snapshot(env.root) == before  # No live clone directory or file, even on invalid-source paths.
    assert clone_io.lookup.call_count == 2 and clone_io.walk.call_count == len(env.hives) * 2
    assert [call.args[0] for call in clone_io.walk.call_args_list] == [hive / "cemetery" for hive in env.hives] * 2
    for obs in clone_io.observations:
        assert obs.targets == [target] and obs.hives == [(env.name, env.source), ("destination", env.destination)]
        assert obs.thread != threading.get_ident() and obs.root == env.root and obs.owner is None
    assert clone_io.select.call_count == (0 if named else 2)
    for selection in clone_io.selections:
        assert selection.thread != threading.get_ident() and selection.root == env.root and selection.owner is None
        assert selection.hives == [(env.name, env.source), ("destination", env.destination)]
    if not named:
        # CLI supplies repo context; MCP also passes its resolved root explicitly.
        assert [call.kwargs for call in clone_io.select.call_args_list] == [
            {"resolved_root": None}, {"resolved_root": env.root},
        ]


def test_bare_guid_bee_and_child_matches_propagate_child_suffix(clone_case, write_both):
    env = clone_case
    guid = "abcde".ljust(GUID_LENGTH, "z")
    bee = write_archive(env.source, "b.abc", guid)
    child = write_archive(env.source, "t1.abc.de", guid, parent=bee.parent.name)
    before = tree_snapshot(env.root)
    result = write_both("clone_bee", guid, env.hives, hive="destination", exit_code=1)
    hint, = result["archive_hints"]
    assert_hint(hint, guid, [(env.name, bee), (env.name, child)])
    assert result == {"status": "error", "error_type": "invalid_source_type", "archive_hints": [hint],
                      "message": hint["message"] + " Only bee tickets (b. prefix) can be cloned."}
    assert "Only bee tickets" not in hint["message"]
    assert tree_snapshot(env.root) == before


def test_destination_free_clone_continues_after_rejected_registration(
    clone_case, write_both, mock_global_bees_dir, caplog,
):
    env = clone_case
    alpha, beta = env.root / "owner_a/alpha", env.root / "owner_b/beta"
    _, guid, local_path = env.specimens[0]
    paths = [write_archive(hive, "b.abc", guid) for hive in (alpha, beta)]
    config = load_global_config()
    for hive in (alpha, beta):
        config["scopes"][str(hive.parent)] = {"hives": {"shared": {"path": str(hive)}}}
    save_global_config(config)
    skipped = prepend_archive_registration(alpha.parent, undertaker_schedule={"interval_seconds": 0})
    write_queen_repos_config(mock_global_bees_dir, [(str(env.root), True)])
    before = tree_snapshot(env.root)

    def check(result):
        hint, = result["archive_hints"]
        assert_hint(hint, guid, [(env.name, local_path), ("shared", paths[0]), ("shared", paths[1])])
        assert result == {"status": "error", "error_type": "invalid_source_type", "archive_hints": [hint],
                          "message": hint["message"]}
        warning, = [record for record in caplog.records if record.levelno == logging.WARNING]
        assert all(word in warning.message for word in (str(alpha.parent), "rejected", "interval_seconds"))
        assert tree_snapshot(env.root) == before

    write_both(
        "clone_bee", guid, [*env.hives, alpha, beta, skipped], exit_code=1, root=env.root,
        prepare=caplog.clear, check=check,
    )


@pytest.mark.parametrize("target,error_type", [
    pytest.param("b.zzz", "bee_not_found", id="missing_short_id"),
    pytest.param("b.zz!", "invalid_source_type", id="malformed_id"),
    pytest.param("z" * GUID_LENGTH, "invalid_source_type", id="unowned_guid"),
])
def test_no_match_preserves_baseline(clone_case, write_both, target, error_type):
    env = clone_case
    before = tree_snapshot(env.root)
    result = write_both("clone_bee", target, env.hives, hive="destination", exit_code=1)
    message = (f"Bee '{target}' not found in any registered hive." if error_type == "bee_not_found" else
               f"'{target}' is not a valid bee ticket ID. Only bee tickets (b. prefix) can be cloned.")
    assert result == {"status": "error", "error_type": error_type, "message": message}
    assert tree_snapshot(env.root) == before


@pytest.mark.parametrize("reused", [False, True], ids=["live_bee", "reused_archived_id"])
@pytest.mark.parametrize("named", [False, True], ids=["default_hive", "supplied_destination"])
def test_live_clone_tree_and_related_ids_never_trigger_archive_work(clone_case, write_call, clone_io, reused, named):
    env = clone_case
    target = "b.abc" if reused else "b.xyz"
    child = f"t1.{target[2:]}.ab"
    write_live(env.source, target, children=[child], up_dependencies=["b.dep"])
    write_live(env.source / target, child, parent=target, down_dependencies=["b.par"])
    for tid in (child, "b.dep", "b.par"):
        write_archive(env.source, tid, tid.partition(".")[2].replace(".", "").ljust(GUID_LENGTH, "z"))
    destination = env.destination if named else env.source
    original = tree_snapshot(env.source / target)
    hints = []
    for via in ("cli", "mcp"):
        before_dirs = {path.name for path in destination.iterdir()}
        result = write_call("clone_bee", target, env.hives, via=via, hive="destination" if named else None,
                            force=True, root=env.root)
        assert set(result) == {"status", "ticket_id", "written", "failed"}
        assert result["status"] == "success" and result["written"] == 2 and result["failed"] == []
        new_id = result["ticket_id"]
        assert new_id != target
        assert {path.name for path in destination.iterdir()} - before_dirs == {new_id}
        cloned = read_ticket(new_id, file_path=destination / new_id / f"{new_id}.md")
        assert cloned.title == "Live title" and cloned.body == "Live body"
        assert cloned.up_dependencies == ["b.dep"] and cloned.parent is None
        assert len(cloned.children) == 1 and cloned.children != [child]
        new_child = cloned.children[0]
        child_copy = read_ticket(new_child, file_path=destination / new_id / new_child / f"{new_child}.md")
        assert child_copy.parent == new_id and child_copy.title == "Live title"
        assert child_copy.down_dependencies == ["b.par"]
        assert tree_snapshot(env.source / target) == original
        hints.append(result.get("archive_hints"))
        # Restore the exact live inputs before the other transport; generated IDs differ by design.
        shutil.rmtree(destination / new_id)
    assert hints == [None, None]
    assert_no_clone_archive_io(clone_io)


@pytest.mark.parametrize("named", [False, True], ids=["no_destination", "valid_destination"])
def test_live_child_collision_never_enters_selector_or_lookup(clone_case, write_both, clone_io, named):
    env = clone_case
    write_live(env.source, "b.abc", children=["t1.abc.de"])
    write_live(env.source / "b.abc", "t1.abc.de", parent="b.abc")
    before = tree_snapshot(env.root)
    result = write_both("clone_bee", "t1.abc.de", env.hives, hive="destination" if named else None, exit_code=1)
    assert result == {"status": "error", "error_type": "invalid_source_type",
                      "message": ("'t1.abc.de' is not a valid bee ticket ID. "
                                  "Only bee tickets (b. prefix) can be cloned.")}
    assert tree_snapshot(env.root) == before
    assert_no_clone_archive_io(clone_io)


def test_live_foreign_queen_clone_adds_no_archive_selection(
    clone_case, write_call, clone_io, mock_global_bees_dir,
):
    env = clone_case
    foreign = env.root / "foreign"
    archive = write_archive(foreign, "b.fgn", "fgn".ljust(GUID_LENGTH, "x"))
    write_live(foreign, "b.fgn")
    config = load_global_config()
    config["scopes"][str(env.root / "owner")] = {"hives": {"foreign": {"path": str(foreign)}}}
    save_global_config(config)
    write_queen_repos_config(mock_global_bees_dir, [(str(env.root), True)])
    for via in ("cli", "mcp"):
        result = write_call("clone_bee", "b.fgn", [*env.hives, foreign], via=via, root=env.root)
        assert set(result) == {"status", "ticket_id", "written", "failed"}
        assert result["status"] == "success" and result["written"] == 1 and result["failed"] == []
        new_id = result["ticket_id"]
        assert new_id != "b.fgn"
        assert (foreign / new_id / f"{new_id}.md").is_file() and archive.is_file()
        shutil.rmtree(foreign / new_id)
    # Existing foreign live routing may probe the hive, but no archive selector runs.
    assert_no_clone_archive_io(clone_io)
    assert get_owning_scope() is None


@pytest.mark.parametrize("failure", ["root", "child"], ids=["live_root_failure", "live_child_failure"])
def test_live_write_failures_and_generated_ids_are_ineligible(clone_case, write_call, clone_io, monkeypatch, failure):
    env = clone_case
    write_live(env.source, "b.abc", children=["t1.abc.de"])
    write_live(env.source / "b.abc", "t1.abc.de", parent="b.abc")
    real_write = mcp_clone_bee.write_ticket_file

    def fail_write(*args, **kwargs):
        if (kwargs["ticket_type"] == "bee") == (failure == "root"):
            raise OSError("injected live write failure")
        return real_write(*args, **kwargs)

    monkeypatch.setattr(mcp_clone_bee, "write_ticket_file", fail_write)
    for via in ("cli", "mcp"):
        before_dirs = {path.name for path in env.destination.iterdir()}
        result = write_call("clone_bee", "b.abc", env.hives, via=via, hive="destination", force=True,
                            exit_code=1 if failure == "root" else 0)
        if failure == "root":
            assert result == {"status": "error", "error_type": "clone_write_error",
                              "message": "Failed to write cloned root bee: injected live write failure"}
        else:
            assert set(result) == {"status", "ticket_id", "written", "failed"}
            assert result["status"] == "success" and result["written"] == 1
            assert result["failed"] == [{"id": "t1.abc.de", "reason": "injected live write failure"}]
            assert (env.destination / result["ticket_id"] / f"{result['ticket_id']}.md").is_file()
        for generated in {path.name for path in env.destination.iterdir()} - before_dirs:
            shutil.rmtree(env.destination / generated)
    assert_no_clone_archive_io(clone_io)


@pytest.mark.parametrize("target,error_type", [
    pytest.param("b.abc", "bee_not_found", id="archived_missing_bee"),
    pytest.param("t1.abc.de", "invalid_source_type", id="archived_child"),
    pytest.param("abc".ljust(GUID_LENGTH, "x"), "invalid_source_type", id="archived_guid"),
])
def test_invalid_destination_preserves_early_source_error_and_suppresses_lookup(
    clone_case, write_both, clone_io, target, error_type,
):
    env = clone_case
    before = tree_snapshot(env.root)
    result = write_both("clone_bee", target, env.hives, hive="unregistered", exit_code=1)
    message = (f"Bee '{target}' not found in any registered hive." if error_type == "bee_not_found" else
               f"'{target}' is not a valid bee ticket ID. Only bee tickets (b. prefix) can be cloned.")
    assert result == {"status": "error", "error_type": error_type, "message": message}
    assert tree_snapshot(env.root) == before
    assert_no_clone_archive_io(clone_io)


def test_unregistered_destination_after_live_source_still_has_no_lookup(clone_case, write_both, clone_io):
    env = clone_case
    write_live(env.source, "b.abc")
    before = tree_snapshot(env.root)
    result = write_both("clone_bee", "b.abc", env.hives, hive="unregistered", exit_code=1)
    assert result["status"] == "error" and result["error_type"] == "hive_not_found"
    assert "archive_hints" not in result and tree_snapshot(env.root) == before
    assert_no_clone_archive_io(clone_io)


def test_no_visible_hives_is_whole_call_not_source_miss(clone_case, write_both, clone_io, mock_global_bees_dir):
    env = clone_case
    write_multi_scope_config(mock_global_bees_dir, {
        str(env.root / "elsewhere"): {"hives": {env.name: {"path": str(env.source)}}},
    })
    result = write_both("clone_bee", "b.abc", env.hives, exit_code=1)
    assert result["status"] == "error" and result["error_type"] == "bee_not_found"
    assert "not found" in result["message"] and "archive_hints" not in result
    assert_no_clone_archive_io(clone_io)


@pytest.mark.parametrize("gate", ["config_load", "config_conflict", "schema", "readonly_queen", "owner_view"],
                         ids=["config_load", "config_conflict", "schema", "queen_permission", "owner_preflight"])
def test_preflight_guards_bypass_archive_work(
    clone_case, write_both, clone_io, mock_global_bees_dir, monkeypatch, gate,
):
    env = clone_case
    destination, expected_type = "destination", "config_conflict"
    if gate == "config_load":
        break_config_with_trailing_comma(mock_global_bees_dir / "config.json")
        expected_type = "config_load_error"
    elif gate == "schema":
        error = {"status": "error", "error_type": "schema_version_mismatch", "message": "Upgrade needed"}
        monkeypatch.setattr(mcp_clone_bee, "check_schema_version", lambda: error)
        expected_type = "schema_version_mismatch"
    elif gate == "readonly_queen":
        write_queen_repos_config(mock_global_bees_dir, [(str(env.root), False)])
        expected_type = "permission_denied"
    else:
        config = load_global_config()
        if gate == "config_conflict":
            # Clone resolves scope conflicts after source discovery, unlike move.
            write_live(env.source, "b.abc")
            config["scopes"][str(env.root) + "/**"] = {"hives": {env.name: {"path": str(env.source)}}}
        else:
            destination = "foreign"
            config["scopes"][str(env.root / "owner") + "/**"] = {
                "hives": {destination: {"path": str(env.destination)}}}
            config["scopes"][str(env.root) + "/*"] = {"hives": {}}
        save_global_config(config)
        if gate == "owner_view":
            write_queen_repos_config(mock_global_bees_dir, [(str(env.root), True)])
    before = tree_snapshot(env.root)
    result = write_both("clone_bee", "b.abc", env.hives, hive=destination, exit_code=1)
    assert result["status"] == "error" and result["error_type"] == expected_type
    assert "archive_hints" not in result and tree_snapshot(env.root) == before
    assert_no_clone_archive_io(clone_io)


def test_malformed_only_never_selects_archives(clone_case, write_both, clone_io):
    env = clone_case
    result = write_both("clone_bee", "b.zz!", env.hives, exit_code=1)
    assert result["error_type"] == "invalid_source_type" and "archive_hints" not in result
    assert_no_clone_archive_io(clone_io)


@pytest.mark.parametrize("view", ["ordinary", "queen_local", "queen_foreign"],
                         ids=["ordinary_merged", "queen_local_destination", "queen_foreign_owner"])
def test_destination_view_includes_siblings_and_inherited_hives_only(
    hive_env, write_both, clone_io, mock_global_bees_dir, view,
):
    root, local, name = hive_env
    sibling, inherited, foreign, secret = (root / folder for folder in ("sibling", "inherited", "foreign", "secret"))
    hives = [local, sibling, inherited, foreign, secret]
    guid = "abc".ljust(GUID_LENGTH, "x")
    paths = {hive: write_archive(hive, "b.abc", guid) for hive in hives}
    later = write_archive(sibling, "b.abc", "abc".ljust(GUID_LENGTH, "y"))
    owner = str(root / "outside" / "owner")
    ancestor = str(root / "outside") + "/**" if view == "queen_foreign" else str(root.parent) + "/**"
    owned = {"destination": {"path": str(foreign)}, "sibling": {"path": str(sibling)}}
    local_hives = {name: {"path": str(local)}}
    if view != "queen_foreign":
        local_hives["sibling"] = {"path": str(sibling)}
        owned.pop("sibling")
    write_multi_scope_config(mock_global_bees_dir, {
        ancestor: {"hives": {"inherited": {"path": str(inherited)}}},
        str(root): {"hives": local_hives},
        owner: {"hives": owned},
        str(root / "secret_scope"): {"hives": {"secret": {"path": str(secret)}}},
    })
    if view != "ordinary":
        write_queen_repos_config(mock_global_bees_dir, [(str(root), True)])
    before = tree_snapshot(root)
    destination = "destination" if view == "queen_foreign" else name
    result = write_both("clone_bee", "b.abc", hives, hive=destination, exit_code=1, root=root)
    visible = [("inherited", inherited)] + (
        [("destination", foreign), ("sibling", sibling)] if view == "queen_foreign"
        else [(name, local), ("sibling", sibling)]
    )
    matches = []
    for registered, hive in visible:
        matches.append((registered, paths[hive]))
        if hive == sibling:
            matches.append((registered, later))
    hint, = result["archive_hints"]
    assert_hint(hint, "b.abc", matches)
    assert result == {"status": "error", "error_type": "bee_not_found", "archive_hints": [hint],
                      "message": "Bee 'b.abc' not found in any registered hive."}
    excluded = paths[local] if view == "queen_foreign" else paths[foreign]
    assert str(excluded) not in json.dumps(result) and str(paths[secret]) not in json.dumps(result)
    assert clone_io.lookup.call_count == 2 and clone_io.walk.call_count == len(visible) * 2
    clone_io.select.assert_not_called()
    for obs in clone_io.observations:
        assert obs.hives == visible and obs.targets == ["b.abc"]
        assert obs.owner == (owner if view == "queen_foreign" else None)
        assert obs.root == root and obs.thread != threading.get_ident()
    assert tree_snapshot(root) == before and get_owning_scope() is None


def test_archive_only_outside_ordinary_view_keeps_baseline(clone_case, write_both, clone_io, mock_global_bees_dir):
    env = clone_case
    write_multi_scope_config(mock_global_bees_dir, {
        str(env.root): {"hives": {"destination": {"path": str(env.destination)}}},
        str(env.root / "elsewhere"): {"hives": {env.name: {"path": str(env.source)}}},
    })
    result = write_both("clone_bee", "b.abc", env.hives, hive="destination", exit_code=1)
    assert result == {"status": "error", "error_type": "bee_not_found",
                      "message": "Bee 'b.abc' not found in any registered hive."}
    assert all(obs.hives == [("destination", env.destination)] for obs in clone_io.observations)
    clone_io.select.assert_not_called()


def test_destination_free_queen_consumes_real_selector_off_event_loop(
    clone_case, write_both, clone_io, mock_global_bees_dir,
):
    env = clone_case
    foreign = env.root / "foreign"
    path = write_archive(foreign, "b.fgn", "fgn".ljust(GUID_LENGTH, "x"))
    config = load_global_config()
    config["scopes"][str(env.root / "owner")] = {"hives": {"registered_foreign": {"path": str(foreign)}}}
    save_global_config(config)
    write_queen_repos_config(mock_global_bees_dir, [(str(env.root), True)])
    before = tree_snapshot(env.root)
    result = write_both("clone_bee", "b.fgn", [*env.hives, foreign], exit_code=1, root=env.root)
    hint, = result["archive_hints"]
    assert_hint(hint, "b.fgn", [("registered_foreign", path)])
    assert result == {"status": "error", "error_type": "bee_not_found", "archive_hints": [hint],
                      "message": "Bee 'b.fgn' not found in any registered hive."}
    assert clone_io.select.call_count == clone_io.lookup.call_count == 2
    assert clone_io.walk.call_count == 6
    expected = [(env.name, env.source), ("destination", env.destination), ("registered_foreign", foreign)]
    for selection, obs in zip(clone_io.selections, clone_io.observations, strict=True):
        assert selection.hives == obs.hives == expected and obs.targets == ["b.fgn"]
        assert selection.thread == obs.thread != threading.get_ident()
        assert selection.root == obs.root == env.root and selection.owner is obs.owner is None
    assert [call.kwargs for call in clone_io.select.call_args_list] == [
        {"resolved_root": None}, {"resolved_root": env.root},
    ]
    assert tree_snapshot(env.root) == before
