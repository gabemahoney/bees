"""Two public CLI processes must preserve successful, unrelated config changes.

Only the first replacement of the scratch config is delayed: both writers
prepare their writes, then A replaces before B. The same-key control also
orders hard-link commits A before B. Retries run without either barrier.
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.integration

_SOURCE = Path(__file__).resolve().parents[1]
_WORKER = r'''
import os
import sys
import socket
from pathlib import Path

source, config_arg, sync_arg, role, fd, commit_order, *cli = sys.argv[1:]
control = socket.socket(fileno=int(fd))
control.settimeout(8)
channel = control.makefile("rwb", buffering=0)

def checkpoint(name):
    channel.write((name + "\n").encode())
    assert channel.readline() == b"go\n", (role, name)

sys.path.insert(0, source)
config = Path(config_arg)
sync = Path(sync_arg)
from src.config import set_config_path
set_config_path(config_arg)
original_replace = os.replace
first = True

original_link = os.link
first_link = True

def ordered_link(src, dst, *args, **kwargs):
    global first_link
    if not first_link or commit_order != "yes":
        return original_link(src, dst, *args, **kwargs)
    first_link = False
    checkpoint("link-ready")
    try:
        return original_link(src, dst, *args, **kwargs)
    finally:
        checkpoint("link-done")

os.link = ordered_link

def ordered_replace(src, dst, *args, **kwargs):
    global first
    if Path(dst) != config or not first:
        return original_replace(src, dst, *args, **kwargs)
    first = False
    (sync / (role + ".ready")).touch()
    checkpoint("publish-ready")
    result = original_replace(src, dst, *args, **kwargs)
    (sync / (role + ".done")).touch()
    checkpoint("publish-done")
    return result

os.replace = ordered_replace
from src.cli import main
sys.argv = ["bees", *cli, "--config", config_arg]
main()
'''


@pytest.fixture
def race():
    """All CLI state, including HOME and hive markers, lives in one /tmp root."""
    root = Path(tempfile.mkdtemp(prefix="bees-config-race-test-", dir="/tmp"))
    try:
        scopes = [root / "scope-a", root / "scope-b"]
        for scope in scopes:
            scope.mkdir()
        scripts = [root / "a.py", root / "b.py"]
        for script in scripts:
            script.write_text("# Inert resolver fixture; never executed.\n")
        yield SimpleNamespace(
            root=root, config=root / "config.json", scopes=scopes, scripts=scripts,
            data={"schema_version": "4.0", "scopes": {}},
        )
    finally:
        shutil.rmtree(root)


def _hive(race, index=0):
    scope = race.scopes[index]
    hive = scope / "bugs"
    marker = hive / ".hive"
    marker.mkdir(parents=True)
    (marker / "identity.json").write_text(json.dumps({
        "normalized_name": "bugs", "display_name": "Bugs", "created_at": "2026-01-01",
    }))
    race.data["scopes"][str(scope)] = {
        "hives": {"bugs": {"path": str(hive), "display_name": "Bugs"}},
    }
    return hive


def _resolver(race, index=0, name="custom"):
    return ["set-resolver", "--name", name, "--path", str(race.scripts[index])]


def _colonize(race, index=0):
    return ["colonize-hive", "--name", "bugs", "--path", str(race.scopes[index] / "bugs")]


def _run_pair(race, cli_a, cli_b, *, separate_scopes=False, commit_order=False):
    race.config.write_text(json.dumps(race.data))
    sync = race.root / "sync"
    sync.mkdir()
    stop = threading.Event()
    sampled = threading.Event()
    reader_errors = []
    responses = []
    children = []
    controls = []
    peers = []

    def read_config():
        while not stop.is_set():
            try:
                value = json.loads(race.config.read_text())
                if not isinstance(value, dict) or "scopes" not in value:
                    raise ValueError(f"Invalid config object: {value!r}")
            except (OSError, ValueError) as exc:
                reader_errors.append(repr(exc))
            finally:
                sampled.set()
            stop.wait(0.0005)

    reader = threading.Thread(target=read_config, daemon=True)
    reader.start()
    try:
        assert sampled.wait(2), "Concurrent config reader did not start"
        child_env = {**os.environ, "HOME": str(race.root), "USERPROFILE": str(race.root)}
        deadline = time.monotonic() + 15
        for index, cli in enumerate((cli_a, cli_b)):
            controller, peer = socket.socketpair()
            controller.settimeout(10)
            controls.append(controller.makefile("rwb", buffering=0))
            peers.extend((controller, peer))
            children.append(subprocess.Popen(
                [sys.executable, "-c", _WORKER, str(_SOURCE), str(race.config), str(sync),
                 "ab"[index], str(peer.fileno()), "yes" if commit_order else "no", *cli],
                pass_fds=(peer.fileno(),),
                cwd=race.scopes[index if separate_scopes else 0], env=child_env,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            ))
            peer.close()
        def expect(index, name):
            assert controls[index].readline() == (name + "\n").encode(), (index, name)

        def advance(index):
            controls[index].write(b"go\n")

        if commit_order:
            for index in (0, 1):
                expect(index, "link-ready")
            for index in (0, 1):
                advance(index)
                expect(index, "link-done")
                advance(index)
        for index in (0, 1):
            expect(index, "publish-ready")
        for index in (0, 1):
            advance(index)
            expect(index, "publish-done")
            advance(index)
        for index, child in enumerate(children):
            try:
                stdout, stderr = child.communicate(timeout=max(0.01, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                pytest.fail(f"Config race worker {'ab'[index]} exceeded the 15s pair deadline")
            responses.append({"role": "ab"[index], "exit": child.returncode, "stdout": stdout, "stderr": stderr})
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=2)
        for control in controls:
            control.close()
        for peer in peers:
            peer.close()
        stop.set()
        reader.join(timeout=2)

    assert not reader.is_alive(), "Concurrent config reader did not stop"
    assert not reader_errors, f"Concurrent reader observed invalid JSON: {reader_errors[:3]}"
    # Check both responses even when one worker failed, retaining synchronization errors.
    assert all(response["exit"] == 0 for response in responses), responses
    for response in responses:
        assert json.loads(response["stdout"])["status"] == "success", responses
    assert all((sync / f"{role}.done").exists() for role in "ab"), "Ordered replacements did not both run"
    return json.loads(race.config.read_text())


def _assert_resolver(final, race, index=1, name="custom"):
    assert final.get("resolvers", {}).get(name, {}).get("path") == str(race.scripts[index])


def test_different_scope_abandon_preserves_both_removals(race):
    _hive(race, 0)
    _hive(race, 1)
    cli = ["abandon-hive", "--hive", "bugs"]
    final = _run_pair(race, cli, cli, separate_scopes=True)
    assert final["scopes"] == {}


def test_different_scope_colonize_preserves_both_registrations(race):
    final = _run_pair(race, _colonize(race, 0), _colonize(race, 1), separate_scopes=True)
    assert set(final["scopes"]) == set(map(str, race.scopes))
    for scope in race.scopes:
        assert final["scopes"][str(scope)]["hives"]["bugs"]["path"] == str(scope / "bugs")


def test_distinct_resolver_names_both_survive(race):
    final = _run_pair(race, _resolver(race, 0, "first"), _resolver(race, 1, "second"))
    assert set(final["resolvers"]) == {"first", "second"}
    _assert_resolver(final, race, 0, "first")
    _assert_resolver(final, race, 1, "second")


@pytest.mark.parametrize("resolver_first", [True, False], ids=["resolver-then-colonize", "colonize-then-resolver"])
def test_resolver_and_colonize_both_survive(race, resolver_first):
    commands = [_resolver(race), _colonize(race)]
    if not resolver_first:
        commands.reverse()
    final = _run_pair(race, *commands)
    _assert_resolver(final, race, 0)
    assert final["scopes"][str(race.scopes[0])]["hives"]["bugs"]["path"] == str(race.scopes[0] / "bugs")


def test_same_resolver_key_later_b_wins(race):
    final = _run_pair(race, _resolver(race, 0), _resolver(race, 1), commit_order=True)
    assert set(final["resolvers"]) == {"custom"}
    _assert_resolver(final, race)


def test_rename_and_resolver_both_survive(race):
    hive = _hive(race)
    final = _run_pair(race, ["rename-hive", "--old-name", "bugs", "--new-name", "Issues",
                             "--no-rename-folder"], _resolver(race, 1))
    _assert_resolver(final, race)
    hives = final["scopes"][str(race.scopes[0])]["hives"]
    assert set(hives) == {"issues"}
    assert hives["issues"]["path"] == str(hive)
    assert hives["issues"]["display_name"] == "Issues"


@pytest.mark.parametrize("scope", ["global", "repo_scope"])
@pytest.mark.parametrize("command,flag,key,value", [
    ("set-types", "--child-tiers", "child_tiers", {"t1": ["Task", "Tasks"]}),
    ("set-status-values", "--status-values", "status_values", ["open", "done"]),
], ids=["types", "status-values"])
def test_settings_and_resolver_both_survive(race, scope, command, flag, key, value):
    _hive(race)
    final = _run_pair(race, [command, "--scope", scope, flag, json.dumps(value)], _resolver(race, 1))
    _assert_resolver(final, race)
    target = final if scope == "global" else final["scopes"][str(race.scopes[0])]
    assert target.get(key) == value


@pytest.mark.parametrize("scope", ["global", "repo"])
def test_add_query_and_resolver_both_survive(race, scope):
    _hive(race)
    query = {"stages": [["type=bee"]], "report": ["title"]}
    final = _run_pair(race, ["add-named-query", "--query-name", "saved", "--scope", scope,
                             "--query-yaml", json.dumps(query)], _resolver(race, 1))
    _assert_resolver(final, race)
    target = final if scope == "global" else final["scopes"][str(race.scopes[0])]
    assert target.get("queries", {}).get("saved") == query


@pytest.mark.parametrize("scope", ["global", "repo"])
def test_delete_query_and_resolver_both_survive(race, scope):
    _hive(race)
    target = race.data if scope == "global" else race.data["scopes"][str(race.scopes[0])]
    target["queries"] = {"obsolete": {"stages": [["type=bee"]]}}
    final = _run_pair(race, ["delete-named-query", "--query-name", "obsolete"], _resolver(race, 1))
    _assert_resolver(final, race)
    target = final if scope == "global" else final["scopes"][str(race.scopes[0])]
    assert "obsolete" not in target.get("queries", {})


def test_migration_and_resolver_both_survive(race):
    # v3 stores hive settings in config.json. The real v3->v4 hop moves them
    # into identity.json; set-resolver is also permitted on this older schema.
    hive = _hive(race)
    race.data["schema_version"] = "3.0"
    race.data["scopes"][str(race.scopes[0])]["hives"]["bugs"]["status_values"] = ["open", "done"]
    final = _run_pair(race, _resolver(race, 0), ["update-config"])
    assert final["schema_version"] == "4.0"
    assert "status_values" not in final["scopes"][str(race.scopes[0])]["hives"]["bugs"]
    assert json.loads((hive / ".hive" / "identity.json").read_text())["status_values"] == ["open", "done"]
    _assert_resolver(final, race, 0)
