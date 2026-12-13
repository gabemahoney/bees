"""Shared write hint eligibility, async budgets, scope selection and queen merge.

Uses actual CLI/MCP writes and scoped configs, including unusable foreign
registrations. Narrow seams cover selection failures and otherwise unreachable
group results. Matching and ordinary queen routing matrices stay in their suites.
"""

import asyncio
import json
import logging
import os
import stat
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src import mcp_clone_bee, mcp_ticket_ops, queen_write
from src.config import load_bees_config, load_global_config, save_global_config
from src.constants import GUID_LENGTH
from src.reader import read_ticket
from src.repo_context import get_owning_scope, owning_scope_context
from tests import archive_helpers
from tests.archive_helpers import (
    assert_hint,
    assert_no_archive_io,
    prepend_archive_registration,
    write_archive,
    write_live,
)
from tests.conftest import write_multi_scope_config, write_queen_repos_config
from tests.helpers import break_config_with_trailing_comma, tree_snapshot

archive_io = archive_helpers.archive_io
write_both = archive_helpers.write_both
write_call = archive_helpers.write_call
write_case = archive_helpers.write_case


@pytest.mark.parametrize("operation,targets,kwargs", [
    pytest.param("update_ticket", "b.abc", {"priority": 7}, id="update_single"),
    pytest.param("update_ticket", ["b.abc", "b.xyz"], {"priority": 7}, id="update_batch"),
    pytest.param("delete_ticket", ["b.abc"], {}, id="delete_batch"),
    pytest.param("append_ticket_body", "b.abc", {"chunk": " More"}, id="append"),
    pytest.param("edit_ticket_body", "b.abc", {"old": "Live", "new": "Edited"}, id="edit"),
])
def test_unregistered_hive_prevents_archive_io(write_case, write_both, archive_io, operation, targets, kwargs):
    _, hive, _, _ = write_case
    before = tree_snapshot(hive)
    result = write_both(operation, targets, [hive], hive="unregistered", exit_code=1, **kwargs)
    assert result["status"] == "error" and result["error_type"] == "hive_not_found"
    assert "archive_hints" not in result
    assert tree_snapshot(hive) == before
    assert_no_archive_io(archive_io)


def test_mcp_string_delete_unregistered_hive(write_case, write_call, archive_io):
    _, hive, _, _ = write_case
    result = write_call("delete_ticket", "b.abc", [hive], via="mcp", hive="unregistered")
    assert result["status"] == "error" and result["error_type"] == "hive_not_found"
    assert "archive_hints" not in result
    assert_no_archive_io(archive_io)


@pytest.mark.parametrize("operation,key", [("update_ticket", "updated"), ("delete_ticket", "deleted")])
def test_empty_mcp_batch_skips_selection(write_case, write_call, archive_io, operation, key):
    _, hive, _, _ = write_case
    assert write_call(operation, [], [hive], via="mcp") == {
        "status": "success", key: [], "not_found": [], "failed": [],
    }
    assert_no_archive_io(archive_io)


@pytest.mark.parametrize("operation", ["update_ticket", "delete_ticket"])
@pytest.mark.parametrize("single", [False, True], ids=["batch", "single"])
def test_schema_gate_precedes_archive_io(write_case, write_call, archive_io, monkeypatch, operation, single):
    _, hive, _, _ = write_case
    error = {"status": "error", "error_type": "schema_version_mismatch", "message": "Schema needs upgrade"}
    monkeypatch.setattr(mcp_ticket_ops, "check_schema_version", lambda: error)
    targets = "b.abc" if single else ["b.abc", "b.xyz"]
    for via in (["mcp"] if operation == "delete_ticket" and single else ["cli", "mcp"]):
        assert write_call(operation, targets, [hive], via=via, exit_code=1) == error
    assert_no_archive_io(archive_io)


@pytest.mark.parametrize("operation,targets,kwargs", [
    pytest.param("update_ticket", "b.abc", {"priority": 7}, id="update"),
    pytest.param("delete_ticket", ["b.abc"], {}, id="delete"),
    pytest.param("append_ticket_body", "b.abc", {"chunk": " More"}, id="append"),
    pytest.param("edit_ticket_body", "b.abc", {"old": "Live", "new": "Edited"}, id="edit"),
])
def test_broken_global_config_precedes_archive_io(
    write_case, write_both, archive_io, mock_global_bees_dir, operation, targets, kwargs,
):
    _, hive, _, _ = write_case
    config = mock_global_bees_dir / "config.json"
    broken = break_config_with_trailing_comma(config)
    result = write_both(operation, targets, [hive], exit_code=1, **kwargs)
    assert result["status"] == "error" and result["error_type"] == "config_load_error"
    assert "archive_hints" not in result and result["path"] == str(config)
    assert config.read_bytes() == broken
    assert_no_archive_io(archive_io)


@pytest.mark.parametrize("operation,key", [("update_ticket", "updated"), ("delete_ticket", "deleted")])
@pytest.mark.parametrize("named", [False, True], ids=["all_hives", "named_hive"])
def test_one_worker_batch_only_initially_absent_explicit_targets(
    write_case, write_both, archive_io, operation, key, named,
):
    root, hive, name, specimens = write_case
    bee, guid, bee_path = specimens[0]
    child, child_guid, child_path = specimens[1]
    long_bee = f"b.{guid}"
    ids = [child_guid, "b.xyz", bee, child, long_bee, child_guid, "b.zz!", bee, "b.zzz", "b.xyz"]

    def prepare():
        # Related IDs have archive matches but are not operation targets.
        write_live(hive, parent="b.par", children=["t1.xyz.ab"], up_dependencies=["b.dep"])

    def check(result):
        path = hive / "b.xyz/b.xyz.md"
        if operation == "update_ticket":
            assert read_ticket("b.xyz", file_path=path).priority == 7
        else:
            assert not path.exists()

    for tid in ("b.par", "b.dep", "t1.xyz.ab"):
        write_archive(hive, tid, tid.partition(".")[2].replace(".", "").ljust(GUID_LENGTH, "x"))
    main_thread = threading.get_ident()
    with patch.object(mcp_ticket_ops.asyncio, "to_thread", wraps=asyncio.to_thread) as threaded:
        result = write_both(operation, ids, [hive], hive=name if named else None,
                            prepare=prepare, check=check, **({"priority": 7} if key == "updated" else {}))
    assert threaded.call_count == archive_io.lookup.call_count == archive_io.select.call_count == 2
    assert archive_io.walk.call_count == 2
    assert result[key] == ["b.xyz"]
    expected = [child_guid, bee, child, long_bee, "b.zzz"] if key == "updated" else [
        child_guid, bee, child, long_bee, child_guid, bee, "b.zzz",
    ]
    for observation in archive_io.observations:
        assert observation.targets == expected
        assert observation.hives == [(name, hive)]
        assert observation.thread != main_thread and observation.root == root and observation.owner is None
    assert all(thread != main_thread and repo == root and owner is None
               for thread, repo, owner in archive_io.selections)
    expected_hints = [(child_guid, child_path), (bee, bee_path), (child, child_path), (long_bee, bee_path)]
    assert [hint["id"] for hint in result["archive_hints"]] == [tid for tid, _ in expected_hints]
    for hint, (tid, path) in zip(result["archive_hints"], expected_hints, strict=True):
        assert_hint(hint, tid, [(name, path)])
    if key == "deleted":
        assert result["not_found"] == [bee, long_bee, "b.zz!", bee, "b.zzz", "b.xyz", child, child_guid, child_guid]
        assert result["failed"] == []
    elif named:
        assert [entry["id"] for entry in result["failed"]] == [child_guid, bee, child, long_bee, "b.zz!", "b.zzz"]
        assert result["not_found"] == []
    else:
        assert result["not_found"] == [child_guid, bee, child, long_bee, "b.zz!", "b.zzz"]
        assert result["failed"] == []


@pytest.mark.parametrize("operation,kwargs", [
    pytest.param("append_ticket_body", {"chunk": " More"}, id="append"),
    pytest.param("edit_ticket_body", {"old": "Live", "new": "Edited"}, id="edit"),
])
def test_body_write_lookup_is_one_awaited_worker_call(write_case, write_both, archive_io, operation, kwargs):
    root, hive, name, specimens = write_case
    _, guid, path = specimens[1]
    main_thread = threading.get_ident()
    with patch.object(mcp_ticket_ops.asyncio, "to_thread", wraps=asyncio.to_thread) as threaded:
        result = write_both(operation, guid, [hive], exit_code=1, **kwargs)
    assert threaded.call_count == archive_io.lookup.call_count == archive_io.walk.call_count == 2
    assert_hint(result["archive_hints"][0], guid, [(name, path)])
    assert all(obs.thread != main_thread and obs.root == root and obs.targets == [guid]
               for obs in archive_io.observations)


@pytest.mark.parametrize("operation,kwargs", [
    pytest.param("update_ticket", {"priority": 7}, id="update"),
    pytest.param("delete_ticket", {}, id="delete"),
    pytest.param("append_ticket_body", {"chunk": " More"}, id="append"),
    pytest.param("edit_ticket_body", {"old": "Live", "new": "Edited"}, id="edit"),
])
@pytest.mark.parametrize("named", [False, True], ids=["visible_hives", "named_only"])
def test_scope_boundaries_and_ordered_multiple_matches(
    hive_env, write_both, mock_global_bees_dir, operation, kwargs, named,
):
    root, local, name = hive_env
    shared, foreign = root / "shared", root / "foreign"
    guid = "abc".ljust(GUID_LENGTH, "x")
    later = write_archive(shared, "b.abc", "abc".ljust(GUID_LENGTH, "y"))
    first = write_archive(shared, "b.abc", guid)
    local_path = write_archive(local, "b.abc", guid)
    hidden = write_archive(foreign, "b.abc", guid)
    write_multi_scope_config(mock_global_bees_dir, {
        str(root): {"hives": {"shared": {"path": str(shared)}, name: {"path": str(local)}}},
        str(root / "outside"): {"hives": {"secret": {"path": str(foreign)}}},
    })
    targets = ["b.abc"] if operation == "delete_ticket" else "b.abc"
    result = write_both(operation, targets, [local, shared, foreign], hive=name if named else None,
                        exit_code=0 if operation == "delete_ticket" else 1, **kwargs)
    matches = [(name, local_path)] if named else [("shared", first), ("shared", later), (name, local_path)]
    assert_hint(result["archive_hints"][0], "b.abc", matches)
    assert str(hidden) not in json.dumps(result) and "secret" not in json.dumps(result)
    if named:
        assert str(shared) not in json.dumps(result)


@pytest.mark.parametrize("operation,kwargs", [
    pytest.param("update_ticket", {"priority": 7}, id="update"),
    pytest.param("delete_ticket", {}, id="delete"),
    pytest.param("append_ticket_body", {"chunk": " More"}, id="append"),
    pytest.param("edit_ticket_body", {"old": "Live", "new": "Edited"}, id="edit"),
])
@pytest.mark.parametrize("named", [False, True], ids=["outside_caller_scope", "outside_named_hive"])
def test_archive_only_outside_search_view_keeps_baseline_answer(
    hive_env, write_both, mock_global_bees_dir, operation, kwargs, named,
):
    root, local, name = hive_env
    foreign = root / "hidden"
    write_archive(foreign, "b.abc", "abc".ljust(GUID_LENGTH, "x"))
    config = {str(root): {"hives": {name: {"path": str(local)}}}}
    if named:
        config[str(root)]["hives"]["hidden"] = {"path": str(foreign)}
    else:
        config[str(root / "outside")] = {"hives": {"hidden": {"path": str(foreign)}}}
    write_multi_scope_config(mock_global_bees_dir, config)
    result = write_both(operation, ["b.abc"] if operation == "delete_ticket" else "b.abc", [local, foreign],
                        hive=name if named else None, exit_code=0 if operation == "delete_ticket" else 1, **kwargs)
    if operation == "delete_ticket":
        assert result == {"status": "success", "deleted": [], "not_found": ["b.abc"], "failed": []}
    else:
        message = ("Ticket does not exist: b.abc" if named and operation != "edit_ticket_body"
                   else "Ticket not found in any configured hive: b.abc")
        assert result == {"status": "error", "error_type": "ticket_not_found", "message": message}
    assert str(foreign) not in json.dumps(result)


@pytest.fixture
def queen_case(hive_env, mock_global_bees_dir):
    """One write queen with a local hive and two same-named foreign hives."""
    root, local, _ = hive_env
    alpha, beta = root / "owner_a/alpha", root / "owner_b/beta"
    scopes = {str(root): {"hives": {"local": {"path": str(local)}}}}
    for hive in (alpha, beta):
        hive.mkdir(parents=True)
        scopes[str(hive.parent)] = {"hives": {"shared": {"path": str(hive)}}}
    write_multi_scope_config(mock_global_bees_dir, scopes)
    write_queen_repos_config(mock_global_bees_dir, [(str(root), True)])
    paths = [write_archive(hive, "b.abc", "abc".ljust(GUID_LENGTH, "x")) for hive in (local, alpha, beta)]
    return SimpleNamespace(root=root, local=local, alpha=alpha, beta=beta,
                           hives=[local, alpha, beta], paths=paths)


@pytest.mark.parametrize("operation,kwargs", [
    pytest.param("update_ticket", {"priority": 7}, id="update"),
    pytest.param("delete_ticket", {}, id="delete"),
    pytest.param("append_ticket_body", {"chunk": " More"}, id="append"),
    pytest.param("edit_ticket_body", {"old": "Live", "new": "Edited"}, id="edit"),
])
@pytest.mark.parametrize("local", [False, True], ids=["no_local_hives", "own_and_foreign"])
def test_queen_all_archived_search_skips_unavailable_foreign_hives(
    queen_case, write_both, archive_io, monkeypatch, operation, kwargs, local,
):
    env = queen_case
    config = load_global_config()
    missing, unreadable = env.root / "missing", env.root / "unreadable"
    unreadable.mkdir()
    own = config["scopes"][str(env.root)] if local else {"hives": {}}
    config["scopes"] = {
        str(env.root): own,
        str(env.root / "missing_owner"): {"hives": {"missing": {"path": str(missing)}}},
        str(env.root / "unreadable_owner"): {"hives": {"unreadable": {"path": str(unreadable)}}},
        **{key: value for key, value in config["scopes"].items() if key != str(env.root)},
        str(env.root / "duplicate_registration"): {"hives": {"shared": {"path": str(env.alpha)}}},
    }
    config["scopes"][str(env.beta.parent)]["status_values"] = "invalid unrelated settings"
    save_global_config(config)
    real_is_dir = Path.is_dir
    probes = []

    def is_dir(path):
        if path in (missing, unreadable, env.alpha, env.beta):
            probes.append((path, threading.get_ident()))
        if path == unreadable:
            raise OSError("foreign registration inaccessible")
        return real_is_dir(path)

    monkeypatch.setattr(queen_write.Path, "is_dir", is_dir)
    # Long form avoids existing foreign live probes, isolating new archive I/O.
    target = "b." + "abc".ljust(GUID_LENGTH, "x")
    targets = [target] if operation == "delete_ticket" else target
    result = write_both(operation, targets, env.hives + [missing, unreadable],
                        exit_code=0 if operation == "delete_ticket" else 1, **kwargs)
    matches = list(zip(["local", "shared", "shared"], env.paths, strict=True))
    assert_hint(result["archive_hints"][0], target, matches if local else matches[1:])
    assert archive_io.lookup.call_count == 2
    assert archive_io.walk.call_count == (6 if local else 4)
    main_thread = threading.get_ident()
    assert probes and all(thread != main_thread for _, thread in probes)
    assert all(obs.root == env.root and obs.owner is None for obs in archive_io.observations)


@pytest.mark.parametrize("operation,kwargs", [
    pytest.param("update_ticket", {"priority": 7}, id="update"),
    pytest.param("delete_ticket", {}, id="delete"),
    pytest.param("append_ticket_body", {"chunk": " More"}, id="append"),
    pytest.param("edit_ticket_body", {"old": "Live", "new": "Edited"}, id="edit"),
])
def test_named_queen_stays_in_one_hive(queen_case, write_both, operation, kwargs):
    env = queen_case
    result = write_both(operation, ["b.abc"] if operation == "delete_ticket" else "b.abc", env.hives,
                        hive="local", exit_code=0 if operation == "delete_ticket" else 1, **kwargs)
    assert_hint(result["archive_hints"][0], "b.abc", [("local", env.paths[0])])


@pytest.mark.parametrize("wildcard", [False, True], ids=["literal_owner", "wildcard_owner"])
@pytest.mark.parametrize("named", [False, True], ids=["merged_owner_view", "named_inherited_hive"])
@pytest.mark.parametrize("operation,kwargs", [
    pytest.param("update_ticket", {"priority": 7}, id="update"),
    pytest.param("edit_ticket_body", {"old": "Live", "new": "Edited"}, id="edit"),
])
def test_active_owner_uses_inherited_view_and_carries_context_to_worker(
    queen_case, write_both, archive_io, wildcard, named, operation, kwargs,
):
    env = queen_case
    config = load_global_config()
    owner = str(env.alpha.parent) + ("/**" if wildcard else "")
    ancestor = str(env.root / "owner_a") + "/**"
    if ancestor == owner:
        ancestor = str(env.root) + "/**"
    # Parent and owner register distinct names, so both survive the merged view.
    config["scopes"].pop(str(env.alpha.parent))
    config["scopes"][ancestor] = {"hives": {"inherited": {"path": str(env.alpha)}}}
    config["scopes"][owner] = {"hives": {"owned": {"path": str(env.beta)}}}
    save_global_config(config)
    with owning_scope_context(owner, frozenset({ancestor, owner})):
        assert set(load_bees_config().hives) == {"inherited", "owned"}
        result = write_both(operation, "b.abc", env.hives, hive="inherited" if named else None,
                            exit_code=1, root=env.root, **kwargs)
    matches = [("inherited", env.paths[1])]
    if not named:
        matches.append(("owned", env.paths[2]))
    assert_hint(result["archive_hints"][0], "b.abc", matches)
    assert str(env.paths[0]) not in json.dumps(result)
    assert all(obs.owner == owner and obs.root == env.root and obs.thread != threading.get_ident()
               for obs in archive_io.observations)
    assert get_owning_scope() is None


@pytest.mark.parametrize("operation,key", [("update_ticket", "updated"), ("delete_ticket", "deleted")])
def test_real_queen_batch_retains_live_effects_and_ordered_archive_hints(
    queen_case, write_both, archive_io, operation, key,
):
    env = queen_case
    child_guid = "abcde".ljust(GUID_LENGTH, "y")
    child = write_archive(env.beta, "t1.abc.de", child_guid, parent=env.paths[2].parent.name)
    ids = ["b.bbb", child_guid, "b.qqq", "b.abc", "b.aaa", child_guid]

    def prepare():
        for hive, tid in ((env.local, "b.qqq"), (env.alpha, "b.aaa"), (env.beta, "b.bbb")):
            write_live(hive, tid)

    def check(result):
        for hive, tid in ((env.local, "b.qqq"), (env.alpha, "b.aaa"), (env.beta, "b.bbb")):
            path = hive / tid / f"{tid}.md"
            if operation == "update_ticket":
                assert read_ticket(tid, file_path=path).priority == 7
            else:
                assert not path.exists()

    result = write_both(operation, ids, env.hives, prepare=prepare, check=check,
                        root=env.root, **({"priority": 7} if key == "updated" else {}))
    assert result["status"] == "success" and result["failed"] == []
    assert result[key] == ["b.bbb", "b.qqq", "b.aaa"]
    assert result["not_found"] == ([child_guid, "b.abc"] if key == "updated" else ["b.abc", child_guid])
    assert [hint["id"] for hint in result["archive_hints"]] == [child_guid, "b.abc"]
    assert_hint(result["archive_hints"][0], child_guid, [("shared", child)])
    assert_hint(result["archive_hints"][1], "b.abc", list(zip(["local", "shared", "shared"], env.paths, strict=True)))
    # Live owner groups do no lookup; the unresolved group runs once per transport.
    assert archive_io.lookup.call_count == 2 and archive_io.walk.call_count == 6
    assert all(obs.targets == [child_guid, "b.abc"] and obs.owner is None for obs in archive_io.observations)


@pytest.mark.parametrize("operation,kwargs", [
    pytest.param("update_ticket", {"priority": 7}, id="update"),
    pytest.param("delete_ticket", {}, id="delete"),
    pytest.param("append_ticket_body", {"chunk": " More"}, id="append"),
    pytest.param("edit_ticket_body", {"old": "Live", "new": "Edited"}, id="edit"),
])
def test_all_live_queen_adds_no_foreign_archive_probes(
    queen_case, write_both, archive_io, monkeypatch, operation, kwargs,
):
    env = queen_case
    probes = []
    original = queen_write._foreign_hive_path

    def observe(*args):
        probes.append(threading.get_ident())
        return original(*args)

    monkeypatch.setattr(queen_write, "_foreign_hive_path", observe)
    # The reused archive ID exists only in a foreign live hive: routing must probe,
    # but all those existing probes are inline, with no worker archive selection.
    result = write_both(operation, ["b.abc"] if operation == "delete_ticket" else "b.abc", env.hives,
                        prepare=lambda: write_live(env.alpha, "b.abc"), **kwargs)
    assert result["status"] == "success" and "archive_hints" not in result
    assert_no_archive_io(archive_io)
    assert probes and all(thread == threading.get_ident() for thread in probes)


@pytest.mark.parametrize("operation,targets,kwargs", [
    pytest.param("update_ticket", ["b.aaa", "b.abc"], {"priority": 7}, id="update"),
    pytest.param("delete_ticket", ["b.aaa", "b.abc"], {}, id="delete"),
    pytest.param("append_ticket_body", "b.abc", {"chunk": " More"}, id="append"),
    pytest.param("edit_ticket_body", "b.abc", {"old": "Live", "new": "Edited"}, id="edit"),
])
def test_readonly_queen_preflight_never_selects_archives(
    queen_case, write_both, archive_io, mock_global_bees_dir, operation, targets, kwargs,
):
    env = queen_case
    write_live(env.alpha, "b.aaa")
    write_queen_repos_config(mock_global_bees_dir, [(str(env.root), False)])
    before = tree_snapshot(env.root)
    result = write_both(operation, targets, env.hives, exit_code=1, **kwargs)
    assert result["status"] == "error" and result["error_type"] == "permission_denied"
    assert "archive_hints" not in result
    assert tree_snapshot(env.root) == before
    assert_no_archive_io(archive_io)


@pytest.mark.parametrize("failure", ["ambiguous_id", "owner_view"], ids=["ambiguous_id", "ambiguous_inheritance"])
@pytest.mark.parametrize("operation", ["update_ticket", "delete_ticket"])
def test_queen_batch_preflight_keeps_archive_witness_out_of_lookup(
    queen_case, write_both, archive_io, operation, failure,
):
    env = queen_case
    write_live(env.alpha, "b.aaa")
    write_live(env.beta, "b.bbb")
    if failure == "ambiguous_id":
        write_live(env.alpha, "b.bbb")
    else:
        config = load_global_config()
        config["scopes"][str(env.beta.parent) + "/**"] = config["scopes"].pop(str(env.beta.parent))
        config["scopes"][str(env.root) + "/*"] = {"hives": {}}
        save_global_config(config)
    before = tree_snapshot(env.root)
    result = write_both(operation, ["b.aaa", "b.bbb", "b.abc"], env.hives, exit_code=1,
                        **({"priority": 7} if operation == "update_ticket" else {}))
    assert result["status"] == "error" and result["error_type"] == "config_conflict"
    assert "archive_hints" not in result
    assert tree_snapshot(env.root) == before
    assert_no_archive_io(archive_io)


@pytest.mark.parametrize("hints", [False, True], ids=["empty_hint_omission", "success_and_error_hints"])
def test_group_result_seam_preserves_all_hints_and_failed_conversion(
    queen_case, write_both, monkeypatch, hints,
):
    env = queen_case
    for hive, tid in ((env.alpha, "b.aaa"), (env.alpha, "b.aab"), (env.beta, "b.bbb")):
        write_live(hive, tid)
    entries = {}
    for tid in ("b.aaa", "b.aab", "b.bbb"):
        path = write_archive(env.local, tid, tid[2:].ljust(GUID_LENGTH, "x"))
        entries[tid] = {"id": tid, "message": f"{tid} archive seam", "matches": [{"hive": "local", "path": str(path)}]}

    async def group_result(fn, bound, scope, *args):
        if scope == str(env.beta.parent):
            result = {"status": "error", "error_type": "write_error", "message": "beta failed"}
            order = ["b.bbb"]
        else:
            result = {"status": "success", "updated": ["b.aaa"], "not_found": ["b.aab"], "failed": []}
            order = ["b.aab", "b.aaa"]
        result["archive_hints"] = [entries[tid] for tid in order] if hints else []
        return result

    monkeypatch.setattr(queen_write, "_call_in_scope", group_result)
    before = tree_snapshot(env.root)
    result = write_both("update_ticket", ["b.aaa", "b.bbb", "b.aab", "b.aaa"], env.hives, priority=7)
    expected = {"status": "success", "updated": ["b.aaa"], "not_found": ["b.aab"],
                "failed": [{"id": "b.bbb", "reason": "beta failed"}]}
    if hints:
        expected["archive_hints"] = [entries[tid] for tid in ("b.aaa", "b.bbb", "b.aab")]
    assert result == expected
    assert tree_snapshot(env.root) == before


def test_single_group_response_passes_through_unchanged(queen_case, write_call, monkeypatch):
    env = queen_case
    write_live(env.alpha, "b.aaa")
    response = {"status": "error", "error_type": "seam_error", "message": "one group",
                "archive_hints": [{"id": "b.aaa", "message": "seam hint", "matches": []}], "extra": "retained"}

    async def group_result(*args):
        return response

    monkeypatch.setattr(queen_write, "_call_in_scope", group_result)
    result = write_call("update_ticket", ["b.aaa"], env.hives, via="mcp", priority=7)
    assert result is response


def assert_foreign_warning(caplog, scope, *cause, hive=None):
    """Require a useful warning for this call's rejected registration or scope."""
    warning, = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert str(scope) in warning.message
    assert all(word in warning.message for word in cause)
    if hive:
        assert hive in warning.message


@pytest.fixture
def rejected_queen(queen_case):
    """Existing queen layout with a parser-rejected hive before the first foreign match."""
    env = queen_case
    skipped = prepend_archive_registration(env.alpha.parent, undertaker_schedule={"interval_seconds": 0})
    return env, [*env.hives, skipped]


@pytest.mark.parametrize("rejected", [False, True], ids=["loop_only", "parser_rejected_loop"])
def test_persistent_loop_registration_preserves_public_write(queen_case, write_both, tmp_path, caplog, rejected):
    env = queen_case
    loop = tmp_path / "registration_loop"
    loop.symlink_to(loop.name)
    entry = {"path": str(loop)}
    if rejected:
        entry["undertaker_schedule"] = {"interval_seconds": 0}
    scope = str(env.alpha.parent)
    config = load_global_config()
    config["scopes"][scope]["hives"] = {"unusable": entry, **config["scopes"][scope]["hives"]}
    save_global_config(config)
    target = "b." + "abc".ljust(GUID_LENGTH, "x")

    def prepare():
        write_live(env.local)
        caplog.clear()

    def check(result):
        assert read_ticket("b.xyz", file_path=env.local / "b.xyz/b.xyz.md").priority == 7
        warning, = [r for r in caplog.records if "ownership registration" in r.message]
        assert warning.levelno == logging.WARNING
        assert "unusable" in warning.message and scope in warning.message and "loop" in warning.message.lower()

    result = write_both("update_ticket", ["b.xyz", target], env.hives, priority=7, prepare=prepare, check=check)

    hint, = result["archive_hints"]
    assert result == {"status": "success", "updated": ["b.xyz"], "not_found": [target],
                      "failed": [], "archive_hints": [hint]}
    assert_hint(hint, target, list(zip(["local", "shared", "shared"], env.paths, strict=True)))
    assert loop.is_symlink()


def test_inaccessible_alias_preserves_public_write_without_foreign_hint(
    write_case, write_both, mock_global_bees_dir, tmp_path, caplog,
):
    if os.geteuid() == 0:
        pytest.skip("Root bypasses directory search permissions")
    root, hive, name, specimens = write_case
    _, guid, path = specimens[0]
    # The nearer foreign owner is below the searched root and has no marker.
    foreign = hive / "foreign"
    target_file = write_archive(foreign, "b.abc", guid)
    path.unlink()
    path.symlink_to(target_file)
    healthy = root / "healthy"
    healthy_match = write_archive(healthy, "b.abc", guid)
    own_guid = "own".ljust(GUID_LENGTH, "y")
    own_match = write_archive(hive, "b.own", own_guid)
    locked = tmp_path / "locked"
    locked.mkdir()
    alias = locked / "alias"
    alias.symlink_to(foreign, target_is_directory=True)
    write_multi_scope_config(mock_global_bees_dir, {
        str(root): {"hives": {name: {"path": str(hive)}, "healthy": {"path": str(healthy)}}},
        "/elsewhere/**": {"hives": {"foreign": {"path": str(alias)}}},
    })
    targets = ["b.xyz", f"b.{guid}", f"b.{own_guid}"]

    def prepare():
        write_live(hive)
        caplog.clear()

    def check(result):
        assert read_ticket("b.xyz", file_path=hive / "b.xyz/b.xyz.md").priority == 7

    control = write_both("update_ticket", targets, [hive, healthy, foreign], priority=7,
                         prepare=prepare, check=check)
    hints = control["archive_hints"]
    assert control == {"status": "success", "updated": ["b.xyz"], "not_found": targets[1:],
                       "failed": [], "archive_hints": hints}
    assert len(hints) == 2
    assert_hint(hints[0], targets[1], [("healthy", healthy_match)])
    assert_hint(hints[1], targets[2], [(name, own_match)])

    def check_locked(result):
        check(result)
        assert result == control
        warning, = [r for r in caplog.records if "ownership registration" in r.message]
        assert warning.levelno == logging.WARNING
        assert "foreign" in warning.message and "/elsewhere/**" in warning.message
        uncertain, = [r for r in caplog.records if "uncertain" in r.message]
        assert str(path) in uncertain.message

    mode = stat.S_IMODE(locked.stat().st_mode)
    try:
        locked.chmod(0)
        with pytest.raises(PermissionError):
            alias.resolve(strict=True)
        write_both("update_ticket", targets, [hive, healthy, foreign], priority=7,
                   prepare=prepare, check=check_locked)
    finally:
        locked.chmod(mode)


@pytest.mark.parametrize("operation,key,fields,cause", [
    pytest.param("update_ticket", "updated", {"undertaker_schedule": {"interval_seconds": 0}},
                 "interval_seconds", id="update_rejected_schedule"),
    pytest.param("delete_ticket", "deleted", {"undertaker_schedule": {"interval_seconds": 0}},
                 "interval_seconds", id="delete_rejected_schedule"),
    pytest.param("update_ticket", "updated", {"path": None}, "path", id="update_null_path"),
])
def test_unusable_registration_preserves_mixed_write(
    queen_case, write_both, caplog, operation, key, fields, cause,
):
    env = queen_case
    skipped = prepend_archive_registration(env.alpha.parent, **fields)
    guid, unowned = "abc".ljust(GUID_LENGTH, "x"), "zzz".ljust(GUID_LENGTH, "z")
    misses = [guid, f"b.{guid}", unowned, f"b.{unowned}"]

    def prepare():
        caplog.clear()
        write_live(env.local)

    def check(result):
        live = env.local / "b.xyz"
        if operation == "update_ticket":
            assert read_ticket("b.xyz", file_path=live / "b.xyz.md").priority == 7
        else:
            assert not live.exists()
        assert_foreign_warning(caplog, env.alpha.parent, cause, hive="rejected")

    result = write_both(
        operation, [guid, "b.xyz", *misses[1:]], [*env.hives, skipped],
        prepare=prepare, check=check, **({"priority": 7} if key == "updated" else {}),
    )
    hints = result["archive_hints"]
    assert result == {
        "status": "success", key: ["b.xyz"], "failed": [], "archive_hints": hints,
        "not_found": misses if key == "updated" else [misses[1], misses[3], misses[0], misses[2]],
    }
    assert [hint["id"] for hint in hints] == [guid, f"b.{guid}"]
    matches = list(zip(["local", "shared", "shared"], env.paths, strict=True))
    for hint in hints:
        assert_hint(hint, hint["id"], matches)


@pytest.mark.parametrize("operation,target,kwargs,matched", [
    pytest.param("update_ticket", "b." + "abc".ljust(GUID_LENGTH, "x"), {"priority": 7}, True,
                 id="update_archived_long"),
    pytest.param("append_ticket_body", "abc".ljust(GUID_LENGTH, "x"), {"chunk": " More"}, True,
                 id="append_archived_guid"),
    pytest.param("update_ticket", "zzz".ljust(GUID_LENGTH, "z"), {"priority": 7}, False,
                 id="update_unowned_guid"),
])
def test_rejected_registration_preserves_single_miss(
    rejected_queen, write_both, caplog, operation, target, kwargs, matched,
):
    env, hives = rejected_queen
    before = tree_snapshot(env.root)
    result = write_both(
        operation, target, hives, exit_code=1, prepare=caplog.clear,
        check=lambda result: assert_foreign_warning(caplog, env.alpha.parent, "interval_seconds", hive="rejected"),
        **kwargs,
    )
    expected = {"status": "error", "error_type": "ticket_not_found",
                "message": f"Ticket not found in any configured hive: {target}"}
    if matched:
        hint, = result["archive_hints"]
        assert_hint(hint, target, list(zip(["local", "shared", "shared"], env.paths, strict=True)))
        expected["archive_hints"] = [hint]
    assert result == expected
    assert tree_snapshot(env.root) == before


def test_rejected_registration_preserves_distinct_single_delete_shapes(rejected_queen, write_call, caplog):
    env, hives = rejected_queen
    target = "b." + "abc".ljust(GUID_LENGTH, "x")
    before = tree_snapshot(env.root)
    for via in ("cli", "mcp"):
        caplog.clear()
        result = write_call("delete_ticket", target, hives, via=via)
        hint, = result["archive_hints"]
        assert_hint(hint, target, list(zip(["local", "shared", "shared"], env.paths, strict=True)))
        expected = ({"status": "success", "deleted": [], "not_found": [target], "failed": []} if via == "cli" else
                    {"status": "error", "error_type": "ticket_not_found",
                     "message": f"Ticket not found in any configured hive: {target}"})
        assert result == {**expected, "archive_hints": [hint]}
        assert_foreign_warning(caplog, env.alpha.parent, "interval_seconds", hive="rejected")
        assert tree_snapshot(env.root) == before


@pytest.mark.parametrize("kind,value,cause", [
    pytest.param("path", 17, ("path", "string"), id="numeric_path"),
    pytest.param("path", "", ("path", "non-empty"), id="empty_path"),
    pytest.param("missing_path", None, ("path", "non-empty"), id="missing_path"),
    pytest.param("scope", [], ("scope", "dict"), id="non_dict_scope"),
    pytest.param("hives", [], ("hives", "dict"), id="non_dict_hives"),
    pytest.param("scope", {}, (), id="valid_missing_hives"),
    pytest.param("hives", {}, (), id="valid_empty_hives"),
])
def test_foreign_registration_shapes_preserve_later_hints(queen_case, write_call, caplog, kind, value, cause):
    env = queen_case
    skipped = prepend_archive_registration(env.alpha.parent)
    config = load_global_config()
    scope = str(env.alpha.parent)
    entry = config["scopes"][scope]["hives"]["rejected"]
    if kind == "scope":
        config["scopes"][scope] = value
    elif kind == "hives":
        config["scopes"][scope]["hives"] = value
    elif kind == "missing_path":
        entry.pop("path")
    else:
        entry["path"] = value
    save_global_config(config)
    guid = "abc".ljust(GUID_LENGTH, "x")
    hives = [*env.hives, skipped]
    if kind == "missing_path" or (kind == "path" and value == ""):
        # Path("") would otherwise search cwd under the foreign hive's name.
        write_archive(env.root, "b.abc", guid)
        hives.append(env.root)
    caplog.clear()
    result = write_call("update_ticket", guid, hives, via="mcp", priority=7)
    hint, = result["archive_hints"]
    matches = [("local", env.paths[0])]
    if kind not in ("scope", "hives"):
        matches.append(("shared", env.paths[1]))
    matches.append(("shared", env.paths[2]))
    assert_hint(hint, guid, matches)
    assert result == {"status": "error", "error_type": "ticket_not_found", "archive_hints": [hint],
                      "message": f"Ticket not found in any configured hive: {guid}"}
    if cause:
        assert_foreign_warning(caplog, scope, *cause, hive="rejected" if kind not in ("scope", "hives") else None)
    else:
        assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


@pytest.mark.parametrize("container", ["malformed", "missing", "empty"])
def test_selector_preserves_local_hives_without_foreign_map(queen_case, monkeypatch, caplog, container):
    env = queen_case
    local_view, config = load_bees_config(), load_global_config()
    if container == "missing":
        config.pop("scopes")
    else:
        config["scopes"] = None if container == "malformed" else {}
    # Ordinary routing loads valid scopes first; only the supplemental selector
    # sees this later malformed/empty registry, with its local view already loaded.
    monkeypatch.setattr(queen_write, "load_bees_config", lambda: local_view)
    monkeypatch.setattr(queen_write, "load_global_config", lambda: config)
    caplog.clear()
    assert queen_write.select_write_archive_hives(resolved_root=env.root) == [("local", env.local)]
    if container == "malformed":
        assert_foreign_warning(caplog, env.root, "scopes", "dict")
    else:
        assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


@pytest.mark.parametrize("operation", ["update_ticket", "clone_bee"])
def test_selection_failure_preserves_original_answer(queen_case, write_call, monkeypatch, caplog, operation):
    env = queen_case
    target = "b." + "abc".ljust(GUID_LENGTH, "x")
    write_live(env.local)
    before = tree_snapshot(env.root)

    def fail_selection(*args, **kwargs):
        raise OSError("archive selection unavailable")

    consumer = mcp_ticket_ops if operation == "update_ticket" else mcp_clone_bee
    monkeypatch.setattr(consumer, "select_write_archive_hives", fail_selection)
    caplog.clear()
    if operation == "update_ticket":
        result = write_call(operation, ["b.xyz", target], env.hives, via="mcp", priority=7)
        assert read_ticket("b.xyz", file_path=env.local / "b.xyz/b.xyz.md").priority == 7
        assert result == {"status": "success", "updated": ["b.xyz"], "not_found": [target], "failed": []}
    else:
        result = write_call(operation, target, env.hives, via="mcp")
        assert result == {"status": "error", "error_type": "invalid_source_type",
                          "message": (f"'{target}' is not a valid bee ticket ID. "
                                      "Only bee tickets (b. prefix) can be cloned.")}
        assert tree_snapshot(env.root) == before
    warning, = [record for record in caplog.records if record.levelno >= logging.WARNING]
    assert warning.levelno == logging.WARNING
    assert "archive" in warning.message.lower() and "select" in warning.message.lower()
    assert "archive selection unavailable" in warning.message


def test_rejected_registration_still_fails_required_live_routing(rejected_queen, write_call):
    env, hives = rejected_queen
    write_live(env.local)
    before = tree_snapshot(env.root)
    with pytest.raises(ValueError, match="interval_seconds"):
        write_call("update_ticket", ["b.xyz", "b.zzz"], hives, via="mcp", priority=7)
    assert read_ticket("b.xyz", file_path=env.local / "b.xyz/b.xyz.md").priority == 2
    assert tree_snapshot(env.root) == before
