"""Public move archive hints: report slots, initial liveness, owning views and async budget.

Core movement failures stay in test_move_bee.py; archive matching/layout/cache
and the reusable write selector remain in their existing suites.
"""

import asyncio
import json
import shutil
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src import archive_hints, mcp_move_bee
from src.config import load_global_config, save_global_config
from src.constants import GUID_LENGTH
from src.mcp_hive_ops import write_identity
from src.reader import read_ticket
from src.repo_context import get_owning_scope, get_repo_root
from tests import archive_helpers
from tests.archive_helpers import assert_hint, write_archive, write_live
from tests.conftest import write_multi_scope_config, write_queen_repos_config
from tests.helpers import break_config_with_trailing_comma, tree_snapshot

write_case = archive_helpers.write_case
write_call = archive_helpers.write_call
write_both = archive_helpers.write_both


@pytest.fixture
def move_case(write_case):
    """Shared archive specimens plus a registered destination in the same scope."""
    root, source, name, specimens = write_case
    destination = root / "destination"
    destination.mkdir()
    write_archive(destination, "b.dst", "dst".ljust(GUID_LENGTH, "x"))
    config = load_global_config()
    config["scopes"][str(root)]["hives"]["destination"] = {"path": str(destination)}
    save_global_config(config)
    return SimpleNamespace(root=root, source=source, name=name, destination=destination,
                           hives=[source, destination], specimens=specimens)


@pytest.fixture
def move_io():
    """Observe real lookup and traversal with the active worker's request context."""
    observations = []
    real_lookup = mcp_move_bee.lookup_archive_hints

    def lookup(targets, hives):
        observations.append(SimpleNamespace(
            targets=list(targets), hives=list(hives), thread=threading.get_ident(),
            root=get_repo_root(), owner=get_owning_scope(),
        ))
        return real_lookup(targets, hives)

    with (
        patch.object(mcp_move_bee, "lookup_archive_hints", side_effect=lookup) as scan,
        patch.object(archive_hints, "iter_archive_ticket_files",
                     wraps=archive_hints.iter_archive_ticket_files) as walk,
    ):
        yield SimpleNamespace(lookup=scan, walk=walk, observations=observations)


def assert_no_move_archive_io(io):
    """Ineligible move calls perform neither lookup nor cemetery enumeration."""
    io.lookup.assert_not_called()
    io.walk.assert_not_called()


@pytest.mark.parametrize("child", [False, True], ids=["bee", "child"])
@pytest.mark.parametrize("form", ["short", "long", "guid"], ids=["ticket_id", "long_form", "bare_guid"])
def test_archived_report_slots_and_transport_parity(move_case, write_both, child, form):
    env = move_case
    short, guid, path = env.specimens[child]
    target = {"short": short, "long": f"{short.split('.')[0]}.{guid}", "guid": guid}[form]
    before = tree_snapshot(env.root)
    result = write_both("move_bee", [target], env.hives, hive="destination")
    hint, = result["archive_hints"]
    assert_hint(hint, target, [(env.name, path)])
    expected = {"status": "success", "moved": [], "skipped": [], "not_found": [], "failed": [],
                "archive_hints": [hint]}
    if form == "short" and not child:
        expected["not_found"] = [target]
    else:
        reason = "cannot move non-bee tickets" if form == "short" else hint["message"] + (
            " Only bee tickets can be moved." if child else ""
        )
        expected["failed"] = [{"id": target, "reason": reason}]
    assert result == expected
    assert not hint["message"].endswith(" Only bee tickets can be moved.")
    assert tree_snapshot(env.root) == before


def test_bare_guid_with_bee_and_child_matches_requires_suffix(move_case, write_both):
    env = move_case
    guid = "abcde".ljust(GUID_LENGTH, "z")
    bee = write_archive(env.source, "b.abc", guid)
    child = write_archive(env.source, "t1.abc.de", guid, parent=bee.parent.name)
    result = write_both("move_bee", [guid], env.hives, hive="destination")
    hint, = result["archive_hints"]
    assert_hint(hint, guid, [(env.name, bee), (env.name, child)])
    assert result["failed"] == [{"id": guid, "reason": hint["message"] + " Only bee tickets can be moved."}]
    assert "Only bee tickets" not in hint["message"]


@pytest.mark.parametrize("target,slot,reason", [
    pytest.param("b.zzz", "not_found", None, id="missing_short_id"),
    pytest.param("b.zz!", "failed", "malformed ticket ID", id="malformed_id"),
    pytest.param("z" * GUID_LENGTH, "failed", "malformed ticket ID", id="unowned_guid"),
])
def test_no_match_keeps_baseline(move_case, write_both, target, slot, reason):
    env = move_case
    result = write_both("move_bee", [target], env.hives, hive="destination")
    expected = {"status": "success", "moved": [], "skipped": [], "not_found": [], "failed": []}
    expected[slot] = [target] if reason is None else [{"id": target, "reason": reason}]
    assert result == expected


@pytest.mark.parametrize("reused", [False, True], ids=["live", "reused_archived_id"])
@pytest.mark.parametrize("skip", [False, True], ids=["really_moves", "already_in_destination"])
def test_live_bee_never_walks_populated_cemetery(move_case, write_both, move_io, reused, skip):
    env = move_case
    target = "b.abc" if reused else "b.xyz"
    source = env.destination if skip else env.source

    def prepare():
        if skip and (env.source / target).exists():
            shutil.move(str(env.source / target), str(env.destination / target))
        if not skip and (env.destination / target).exists():
            shutil.move(str(env.destination / target), str(env.source / target))
        write_live(source, target)

    def check(result):
        assert result == {"status": "success", "moved": [] if skip else [target],
                          "skipped": [target] if skip else [], "not_found": [], "failed": []}
        ticket = read_ticket(target, file_path=env.destination / target / f"{target}.md")
        assert ticket.title == "Live title" and ticket.body == "Live body"
        if not skip:
            assert not (env.source / target).exists()

    write_both("move_bee", [target], env.hives, hive="destination", prepare=prepare, check=check)
    assert_no_move_archive_io(move_io)


def test_live_child_collision_never_becomes_archive_target(move_case, write_both, move_io):
    env = move_case
    write_live(env.source, "b.abc", children=["t1.abc.de"])
    child = write_live(env.source / "b.abc", "t1.abc.de", parent="b.abc")
    before = child.read_bytes()
    result = write_both("move_bee", ["t1.abc.de"], env.hives, hive="destination")
    assert result == {"status": "success", "moved": [], "skipped": [], "not_found": [],
                      "failed": [{"id": "t1.abc.de", "reason": "cannot move non-bee tickets"}]}
    assert child.read_bytes() == before
    assert_no_move_archive_io(move_io)


@pytest.mark.parametrize("child_first", [False, True], ids=["parent_then_child", "child_then_parent"])
def test_moving_parent_uses_initial_child_liveness(move_case, write_both, move_io, child_first):
    env = move_case
    targets = ["b.abc", "t1.abc.de"]
    if child_first:
        targets.reverse()

    def prepare():
        if (env.destination / "b.abc").exists():
            shutil.move(str(env.destination / "b.abc"), str(env.source / "b.abc"))
        write_live(env.source, "b.abc", children=["t1.abc.de"])
        write_live(env.source / "b.abc", "t1.abc.de", parent="b.abc")

    def check(result):
        assert result == {"status": "success", "moved": ["b.abc"], "skipped": [], "not_found": [],
                          "failed": [{"id": "t1.abc.de", "reason": "cannot move non-bee tickets"}]}
        assert not (env.source / "b.abc").exists()
        assert (env.destination / "b.abc/t1.abc.de/t1.abc.de.md").is_file()

    write_both("move_bee", targets, env.hives, hive="destination", force=True, prepare=prepare, check=check)
    assert_no_move_archive_io(move_io)


def test_one_awaited_batch_only_initially_unresolved_explicit_targets(move_case, write_both, move_io):
    env = move_case
    bee, guid, bee_path = env.specimens[0]
    child, child_guid, child_path = env.specimens[1]
    long_bee = f"b.{guid}"
    unowned = "z" * GUID_LENGTH
    targets = [child_guid, "b.xyz", bee, child, long_bee, child_guid, "b.zz!", bee, "b.zzz", unowned]
    # These archive collisions occur only in live relationships, never explicit targets.
    for tid in ("b.par", "b.dep", "t1.xyz.ab"):
        write_archive(env.source, tid, tid.partition(".")[2].replace(".", "").ljust(GUID_LENGTH, "x"))

    def prepare():
        if (env.destination / "b.xyz").exists():
            shutil.move(str(env.destination / "b.xyz"), str(env.source / "b.xyz"))
        write_live(env.source, parent="b.par", children=["t1.xyz.ab"], up_dependencies=["b.dep"])
        write_live(env.source / "b.xyz", "t1.xyz.ab", parent="b.xyz")

    def check(result):
        assert result["moved"] == ["b.xyz"] and result["skipped"] == []
        assert (env.destination / "b.xyz/t1.xyz.ab/t1.xyz.ab.md").is_file()
        assert not (env.source / "b.xyz").exists()

    with patch.object(mcp_move_bee.asyncio, "to_thread", wraps=asyncio.to_thread) as threaded:
        result = write_both("move_bee", targets, env.hives, hive="destination", force=True,
                            prepare=prepare, check=check)
    assert threaded.call_count == move_io.lookup.call_count == 2
    assert move_io.walk.call_count == 2 * len(env.hives)
    expected_targets = [child_guid, bee, child, long_bee, child_guid, bee, "b.zzz", unowned]
    for obs in move_io.observations:
        assert obs.targets == expected_targets
        assert obs.hives == [(env.name, env.source), ("destination", env.destination)]
        assert obs.thread != threading.get_ident() and obs.root == env.root and obs.owner is None
    assert [call.args[0] for call in move_io.walk.call_args_list] == [hive / "cemetery" for hive in env.hives] * 2
    assert result["not_found"] == [bee, bee, "b.zzz"]
    hints = result["archive_hints"]
    expected = [(child_guid, child_path), (bee, bee_path), (child, child_path), (long_bee, bee_path)]
    assert [hint["id"] for hint in hints] == [tid for tid, _ in expected]
    for hint, (tid, path) in zip(hints, expected, strict=True):
        assert_hint(hint, tid, [(env.name, path)])
    assert result["failed"] == [
        {"id": child_guid, "reason": hints[0]["message"] + " Only bee tickets can be moved."},
        {"id": child, "reason": "cannot move non-bee tickets"},
        {"id": long_bee, "reason": hints[3]["message"]},
        {"id": child_guid, "reason": hints[0]["message"] + " Only bee tickets can be moved."},
        {"id": "b.zz!", "reason": "malformed ticket ID"},
        {"id": unowned, "reason": "malformed ticket ID"},
    ]
    assert set(result) == {"status", "moved", "skipped", "not_found", "failed", "archive_hints"}


@pytest.mark.parametrize("failure", ["collision", "filesystem"], ids=["destination_collision", "move_raises"])
def test_resolved_live_failure_is_not_archive_eligible(move_case, write_both, move_io, monkeypatch, failure):
    env = move_case
    write_live(env.source, "b.abc")
    if failure == "collision":
        (env.destination / "b.abc").mkdir()
    else:
        def fail_move(*args):
            raise OSError("injected move failure")
        monkeypatch.setattr(mcp_move_bee.shutil, "move", fail_move)
    before = tree_snapshot(env.root)
    result = write_both("move_bee", ["b.abc"], env.hives, hive="destination")
    assert set(result) == {"status", "moved", "skipped", "not_found", "failed"}
    assert result["status"] == "success" and result["moved"] == result["skipped"] == result["not_found"] == []
    assert result["failed"] == [{"id": "b.abc", "reason": (
        f"destination already exists: {env.destination / 'b.abc'}" if failure == "collision"
        else "injected move failure"
    )}]
    assert tree_snapshot(env.root) == before
    assert_no_move_archive_io(move_io)


@pytest.mark.parametrize("failure", ["unregistered", "cemetery", "incompatible_live"],
                         ids=["unknown_destination", "cemetery_destination", "compatibility_preflight"])
def test_whole_call_failure_suppresses_lookup(move_case, write_both, move_io, failure):
    env = move_case
    targets, destination = ["b.abc"], "destination"
    expected_type = "hive_not_found"
    if failure == "unregistered":
        destination = "unregistered"
    elif failure == "cemetery":
        config = load_global_config()
        config["scopes"][str(env.root)]["hives"]["destination"]["path"] = str(env.source / "cemetery")
        save_global_config(config)
        expected_type = "cemetery_destination"
    else:
        write_live(env.source, status="pupa")
        (env.destination / ".hive").mkdir()
        write_identity(env.destination / ".hive", {"normalized_name": "destination", "status_values": ["open"]})
        targets = ["b.xyz", "b.abc"]
        expected_type = "compatibility_error"
    before = tree_snapshot(env.root)
    result = write_both("move_bee", targets, env.hives, hive=destination, exit_code=1)
    assert result["status"] == "error" and result["error_type"] == expected_type
    assert "archive_hints" not in result
    if failure == "incompatible_live":
        assert result["failed_bees"] == [{"bee_id": "b.xyz", "incompatible_status_values": ["pupa"],
                                          "incompatible_tier_types": []}]
    assert tree_snapshot(env.root) == before
    assert_no_move_archive_io(move_io)


@pytest.mark.parametrize("gate", ["config_load", "config_conflict", "schema", "readonly_queen", "owner_view"],
                         ids=["config_load", "config_conflict", "schema", "queen_permission", "owner_preflight"])
def test_preflight_guards_bypass_archive_work(move_case, write_both, move_io, mock_global_bees_dir, monkeypatch, gate):
    env = move_case
    destination, expected_type = "destination", "config_conflict"
    if gate == "config_load":
        break_config_with_trailing_comma(mock_global_bees_dir / "config.json")
        expected_type = "config_load_error"
    elif gate == "schema":
        error = {"status": "error", "error_type": "schema_version_mismatch", "message": "Upgrade needed"}
        monkeypatch.setattr(mcp_move_bee, "check_schema_version", lambda: error)
        expected_type = "schema_version_mismatch"
    elif gate == "readonly_queen":
        write_queen_repos_config(mock_global_bees_dir, [(str(env.root), False)])
        expected_type = "permission_denied"
    else:
        config = load_global_config()
        if gate == "config_conflict":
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
    result = write_both("move_bee", ["b.abc"], env.hives, hive=destination, exit_code=1)
    assert result["status"] == "error" and result["error_type"] == expected_type
    assert "archive_hints" not in result
    assert tree_snapshot(env.root) == before
    assert_no_move_archive_io(move_io)


def test_empty_mcp_and_malformed_only_calls_do_not_scan(move_case, write_call, write_both, move_io):
    env = move_case
    assert write_call("move_bee", [], env.hives, via="mcp", hive="destination") == {
        "status": "success", "moved": [], "skipped": [], "not_found": [], "failed": [],
    }
    result = write_both("move_bee", ["b.zz!"], env.hives, hive="destination")
    assert result["failed"] == [{"id": "b.zz!", "reason": "malformed ticket ID"}]
    assert_no_move_archive_io(move_io)


@pytest.mark.parametrize("view", ["ordinary", "queen_local", "queen_foreign"],
                         ids=["ordinary_merged", "queen_local_destination", "queen_foreign_owner"])
def test_destination_view_includes_siblings_and_inherited_hives_only(
    hive_env, write_both, move_io, mock_global_bees_dir, view,
):
    root, local, name = hive_env
    sibling, inherited, foreign, secret = (root / folder for folder in ("sibling", "inherited", "foreign", "secret"))
    hives = [local, sibling, inherited, foreign, secret]
    guid = "abc".ljust(GUID_LENGTH, "x")
    paths = {hive: write_archive(hive, "b.abc", guid) for hive in hives}
    later = write_archive(sibling, "b.abc", "abc".ljust(GUID_LENGTH, "y"))
    hidden = write_archive(secret, "b.hid", "hid".ljust(GUID_LENGTH, "x"))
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
    destination = "destination" if view == "queen_foreign" else name
    result = write_both("move_bee", ["b.abc", "b.hid"], hives, hive=destination, root=root)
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
    assert result["not_found"] == ["b.abc", "b.hid"]
    assert result["moved"] == result["skipped"] == result["failed"] == []
    excluded = paths[local] if view == "queen_foreign" else paths[foreign]
    assert str(excluded) not in json.dumps(result) and str(hidden) not in json.dumps(result)
    assert move_io.lookup.call_count == 2 and move_io.walk.call_count == len(visible) * 2
    for obs in move_io.observations:
        assert obs.hives == visible and obs.targets == ["b.abc", "b.hid"]
        assert obs.owner == (owner if view == "queen_foreign" else None)
        assert obs.root == root and obs.thread != threading.get_ident()
    assert get_owning_scope() is None
