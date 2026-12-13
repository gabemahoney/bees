"""Real archive builders and public-command checks; matching cases stay in their own suites."""

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src import archive_hints, mcp_server, mcp_ticket_ops
from src.config import load_global_config, save_global_config
from src.constants import GUID_LENGTH
from src.repo_context import get_owning_scope, get_repo_root
from tests.helpers import tree_snapshot, write_ticket_file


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

def write_live(hive, ticket_id="b.xyz", **fields):
    """Write stable live fields; pass a parent directory for a child and override fields as needed."""
    tier, _, suffix = ticket_id.partition(".")
    defaults = dict(title="Live title", body="Live body", priority=2,
                    guid=suffix.replace(".", "").ljust(GUID_LENGTH, "s"),
                    type="bee" if tier == "b" else tier)
    defaults.update(fields)
    return write_ticket_file(
        hive, ticket_id, **defaults,
    )

def prepend_archive_registration(scope, **fields):
    """Prepend a populated 'rejected' hive to a foreign scope, overriding registration fields."""
    hive = Path(scope) / "rejected"
    write_archive(hive, "b.abc", "abc".ljust(GUID_LENGTH, "x"))
    config = load_global_config()
    data = config["scopes"][str(scope)]
    data["hives"] = {"rejected": {"path": str(hive), **fields}, **data["hives"]}
    save_global_config(config)
    return hive


def cemetery_snapshot(hives):
    """Include file locations, bytes and nanosecond mtimes, including hidden files."""
    snapshots = {}
    for hive in hives:
        root = hive / "cemetery"
        tree = tree_snapshot(root)
        mtimes = {name: (root / name).stat().st_mtime_ns for name, data in tree.items() if data is not None}
        snapshots[str(root)] = (tree, mtimes)
    return snapshots

def assert_hint(hint, target, matches):
    """Check the public hint fields and meaning without duplicating the message inventory."""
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


@pytest.fixture
def write_case(hive_env):
    """Isolated backend with a renamed archived bee/child and a live bee."""
    root, hive, name = hive_env
    guid = "abc".ljust(GUID_LENGTH, "x")
    child_guid = "abcde".ljust(GUID_LENGTH, "y")
    bee = write_archive(hive, "b.abc", guid)
    child = write_archive(hive, "t1.abc.de", child_guid, parent=bee.parent.name)
    write_live(hive)
    return root, hive, name, [("b.abc", guid, bee), ("t1.abc.de", child_guid, child)]


@pytest.fixture
def destination_case(write_case):
    """Shared archive specimens plus a registered, populated destination in source-first order."""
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
def write_call(cli_runner, mock_mcp_context):
    """Call a public write/move/clone transport; check exits, archive immutability and content isolation."""
    def call(operation, targets, hives, *, via, hive=None, exit_code=0, root=None, **kwargs):
        before = cemetery_snapshot(hives)
        try:
            if via == "cli":
                argv = ["clone" if operation == "clone_bee" else operation.replace("_", "-")]
                if operation == "clone_bee":
                    argv += ["--bee-id", targets]
                elif operation in {"append_ticket_body", "edit_ticket_body"}:
                    argv += ["--ticket-id", targets]
                else:
                    argv += ["--ids", *([targets] if isinstance(targets, str) else targets)]
                if hive:
                    argv += ["--hive", hive]
                for key, value in kwargs.items():
                    if isinstance(value, bool):
                        if value:
                            argv += ["--" + key.replace("_", "-")]
                        continue
                    argv += ["--" + key.replace("_", "-"),
                             json.dumps(value) if isinstance(value, (list, dict)) or value is None else str(value)]
                stdout, code = cli_runner(argv)
                result = json.loads(stdout)
                assert code == exit_code, result
            else:
                key = {
                    "append_ticket_body": "ticket_id", "edit_ticket_body": "ticket_id",
                    "move_bee": "bee_ids", "clone_bee": "bee_id",
                }.get(operation, "ticket_ids")
                if root is not None:
                    kwargs.update(ctx=mock_mcp_context(root), repo_root=str(root))
                result = asyncio.run(getattr(mcp_server, operation)(**{key: targets}, hive=hive, **kwargs))
        finally:
            assert cemetery_snapshot(hives) == before
        wire = json.dumps(result)
        for internal in ("non_bee_ids", "_archive_search", "_archive_targets"):
            assert internal not in wire
        for marker in ("ARCHIVE_TITLE_SENTINEL", "ARCHIVE_BODY_SENTINEL", "ARCHIVE_TAG_SENTINEL"):
            assert marker not in wire
        return result
    return call


@pytest.fixture
def write_both(write_call):
    """Restore live inputs before each transport and compare complete answers and hints."""
    def call(operation, targets, hives, *, prepare=None, check=None, **kwargs):
        results = []
        for via in ("cli", "mcp"):
            if prepare:
                prepare()
            result = write_call(operation, targets, hives, via=via, **kwargs)
            if check:
                check(result)
            results.append(result)
        assert results[0].get("archive_hints") == results[1].get("archive_hints")
        assert results[0] == results[1]
        return results[0]
    return call


@pytest.fixture
def archive_io():
    """Observe real selection, lookup and cemetery traversal without replacing their behavior."""
    observations = []
    selections = []
    real_lookup = mcp_ticket_ops.lookup_archive_hints
    real_select = mcp_ticket_ops.select_write_archive_hives

    def select_hives(*args, **kwargs):
        selections.append((threading.get_ident(), get_repo_root(), get_owning_scope()))
        return real_select(*args, **kwargs)

    def lookup(targets, hives):
        observations.append(SimpleNamespace(
            targets=list(targets), hives=list(hives), thread=threading.get_ident(),
            root=get_repo_root(), owner=get_owning_scope(),
        ))
        return real_lookup(targets, hives)

    with (
        patch.object(mcp_ticket_ops, "select_write_archive_hives", side_effect=select_hives) as select,
        patch.object(mcp_ticket_ops, "lookup_archive_hints", side_effect=lookup) as lookup_spy,
        patch.object(archive_hints, "iter_archive_ticket_files",
                     wraps=archive_hints.iter_archive_ticket_files) as walk,
    ):
        yield SimpleNamespace(select=select, lookup=lookup_spy, walk=walk,
                              observations=observations, selections=selections)


def assert_no_archive_io(io):
    """Require no new selection, lookup or cemetery traversal for an ineligible call."""
    io.select.assert_not_called()
    io.lookup.assert_not_called()
    io.walk.assert_not_called()
