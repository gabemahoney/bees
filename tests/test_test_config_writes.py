"""Config-write callback deadlocks under --test-config (b.bmr).

Real CLI, stdio MCP and callback runs use bounded child processes: a failed
case must never leave the pytest process holding the non-reentrant config lock.
Disk transaction semantics belong in test_config_transactions.py.
"""

import json
import os
import select
import subprocess
import sys
import time
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path

import pytest

from src.parser import parse_frontmatter
from tests.helpers import write_ticket_file

TIMEOUT = 10


@pytest.fixture
def child_env():
    # Inherit conftest's session temp home; import this checkout, not installed bees.
    return {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}


@pytest.fixture
def hive_config(tmp_path):
    hive = tmp_path / "real"
    (hive / ".hive").mkdir(parents=True)
    return {
        "schema_version": "4.0",
        "scopes": {str(tmp_path): {"hives": {"real": {"path": str(hive), "display_name": "real"}}}},
    }


@pytest.fixture
def old_config(hive_config, tmp_path):
    data = deepcopy(hive_config)
    data["schema_version"] = "2.0"
    data["scopes"][str(tmp_path)]["hives"]["real"]["status_values"] = ["open", "done"]
    ticket = write_ticket_file(
        tmp_path / "real", "b.abc", body="Migration keeps this body.",
        omit_reference_materials=True, raw_fields={"egg": "legacy-reference"},
    )
    return data, ticket


def _run(module, args, root, env, *, data=None):
    # subprocess.run kills AND reaps a timed-out child before propagating TimeoutExpired.
    return subprocess.run(
        [sys.executable, "-m", module, *args], cwd=root, env=env,
        input=json.dumps(data) if data is not None else None,
        capture_output=True, text=True, timeout=TIMEOUT,
    )


def _callback(operation, data, root, env, *, guard=False):
    args = [operation, "--guard"] if guard else [operation]
    proc = _run("tests.config_write_probe", args, root, env, data=data)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return json.loads(proc.stdout)


def _assert_missing(result):
    assert result["status"] == "error", result
    assert result["error_type"] == "hive_not_found", result


def _assert_migrated(result, ticket):
    assert result["status"] == "success", result
    assert result["applied_hops"] == [
        {"from_version": "2.0", "to_version": "3.0"},
        {"from_version": "3.0", "to_version": "4.0"},
    ]
    assert result["final_version"] == "4.0"
    fields, body = parse_frontmatter(ticket)
    assert "egg" not in fields
    assert fields["reference_materials"] == [{"value": "legacy-reference"}]
    assert body == "Migration keeps this body."
    identity = json.loads((ticket.parent.parent / ".hive" / "identity.json").read_text())
    assert identity["status_values"] == ["open", "done"]


@pytest.mark.parametrize("scope_case", ["matched", "unmatched", "bare"])
def test_cli_abandon_missing_matches_disk(scope_case, hive_config, tmp_path, child_env):
    data = deepcopy(hive_config)
    if scope_case == "unmatched":
        data["scopes"] = {str(tmp_path / "elsewhere"): data["scopes"].pop(str(tmp_path))}
    elif scope_case == "bare":
        data["scopes"] = {}
    disk_path = tmp_path / "selected.json"
    disk_path.write_text(json.dumps(data))
    disk = _run("src.cli", ["abandon-hive", "--hive", "nosuch", "--config", str(disk_path)],
                tmp_path, child_env)
    assert disk.returncode == 1, disk.stdout + disk.stderr
    expected = json.loads(disk.stdout)
    _assert_missing(expected)
    assert ("No scope" in expected["message"]) == (scope_case != "matched")
    if scope_case != "matched":
        assert str(tmp_path) in expected["message"]

    args = ["abandon-hive", "--hive", "nosuch", "--test-config"]
    if scope_case != "bare":
        args.append(json.dumps(data))
    memory = _run("src.cli", args, tmp_path, child_env)
    assert memory.returncode == 1, memory.stdout + memory.stderr
    actual = json.loads(memory.stdout)
    _assert_missing(actual)
    assert actual["message"].replace("the supplied test config", str(disk_path)) == expected["message"]


@pytest.mark.parametrize("mode", ["disk", "test-file", "test-inline", "bare"])
def test_cli_abandon_missing_scope_names_selected_config(mode, hive_config, tmp_path, child_env):
    path = tmp_path / "selected.json"
    path.write_text(json.dumps(hive_config))
    home = tmp_path / "home"
    home.mkdir()
    env = {**child_env, "HOME": str(home), "USERPROFILE": str(home)}
    if mode == "disk":
        selection, label = ["--config", str(path)], str(path)
    else:
        value = {"test-file": [str(path)], "test-inline": [json.dumps(hive_config)], "bare": []}[mode]
        selection, label = ["--test-config", *value], "the supplied test config"
    proc = _run("src.cli", ["abandon-hive", "--hive", "real", "--scope", "/missing", *selection],
                tmp_path, env)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    result = json.loads(proc.stdout)
    assert result["error_type"] == "scope_not_found"
    assert f"No scope '/missing' in {label}." in result["message"]
    assert 'Use the actual stored key under "scopes" exactly.' in result["message"]
    assert not (home / ".bees" / "config.json").exists()


@pytest.mark.parametrize("mode", ["memory", "disk"])
def test_cli_update_config_from_v2(mode, old_config, tmp_path, child_env):
    data, ticket = old_config
    if mode == "disk":
        path = tmp_path / "selected.json"
        path.write_text(json.dumps(data))
        selection = ["--config", str(path)]
    else:
        selection = ["--test-config", json.dumps(data)]
    proc = _run("src.cli", ["update-config", *selection], tmp_path, child_env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    _assert_migrated(json.loads(proc.stdout), ticket)


class _StdioClient:
    def __init__(self, proc):
        self.proc = proc
        self.buffer = b""
        self.next_id = 0

    def send(self, message):
        self.proc.stdin.write((json.dumps(message) + "\n").encode())
        self.proc.stdin.flush()

    def request(self, method, params):
        self.next_id += 1
        request_id = self.next_id
        self.send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        deadline = time.monotonic() + TIMEOUT
        while True:
            remaining = deadline - time.monotonic()
            assert remaining > 0, f"No response to {method} {params} within {TIMEOUT}s"
            if b"\n" in self.buffer:
                line, self.buffer = self.buffer.split(b"\n", 1)
                response = json.loads(line)
                if response.get("id") == request_id:
                    assert "error" not in response, response
                    return response["result"]
                continue
            ready, _, _ = select.select([self.proc.stdout], [], [], remaining)
            if ready:
                chunk = os.read(self.proc.stdout.fileno(), 65536)
                assert chunk, "MCP server closed stdout before answering"
                self.buffer += chunk

    def call(self, name, arguments):
        result = self.request("tools/call", {"name": name, "arguments": arguments})
        text = next(item["text"] for item in result["content"] if item["type"] == "text")
        return json.loads(text)


@contextmanager
def _stdio_server(data, root, env):
    # stderr goes to a file so logging can never fill a pipe and stall the server.
    with (root / "stdio.log").open("wb") as log:
        proc = subprocess.Popen(
            [sys.executable, "-m", "src.cli", "serve", "--stdio", "--test-config", json.dumps(data)],
            cwd=root, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log,
        )
        try:
            client = _StdioClient(proc)
            init = client.request("initialize", {
                "protocolVersion": "2025-03-26", "capabilities": {},
                "clientInfo": {"name": "config-write-regression", "version": "1"},
            })
            assert init["serverInfo"]["name"] == "bees"
            client.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            yield client
        finally:
            proc.kill()
            proc.wait(timeout=5)
            proc.stdin.close()
            proc.stdout.close()


@pytest.mark.parametrize("hive", ["nosuch", "real"], ids=["missing", "existing-control"])
def test_stdio_abandon_keeps_server_responsive(hive, hive_config, tmp_path, child_env):
    with _stdio_server(hive_config, tmp_path, child_env) as client:
        result = client.call("abandon_hive", {"hive": hive, "repo_root": str(tmp_path)})
        if hive == "nosuch":
            _assert_missing(result)
        else:
            assert result["status"] == "success", result
        following = client.call("list_hives", {"repo_root": str(tmp_path)})
        assert following["status"] == "success", following
        assert [entry["normalized_name"] for entry in following["hives"]] == (
            ["real"] if hive == "nosuch" else []
        )


def test_stdio_update_config_keeps_server_responsive(old_config, tmp_path, child_env):
    data, ticket = old_config
    with _stdio_server(data, tmp_path, child_env) as client:
        result = client.call("update_config", {})
        _assert_migrated(result, ticket)
        following = client.call("list_hives", {"repo_root": str(tmp_path)})
        assert following["status"] == "success", following
        assert [entry["normalized_name"] for entry in following["hives"]] == ["real"]
        preview = client.call("update_config", {"details_only": True})
        assert preview["status"] == "success", preview
        assert preview["current_version"] == "4.0"
        assert preview["pending_hops"] == []


@pytest.mark.parametrize("matched", [True, False], ids=["matched", "unmatched"])
def test_abandon_callback_preserves_override(matched, hive_config, tmp_path, child_env):
    if not matched:
        hive_config["scopes"] = {str(tmp_path / "elsewhere"): hive_config["scopes"].pop(str(tmp_path))}
    output = _callback("abandon", hive_config, tmp_path, child_env)
    _assert_missing(output["result"])
    assert ("No scope" in output["result"]["message"]) == (not matched)
    assert output["config"] == hive_config


def test_migration_callback_updates_override(old_config, tmp_path, child_env):
    data, ticket = old_config
    output = _callback("migrate", data, tmp_path, child_env)
    _assert_migrated(output["result"], ticket)
    assert output["config"]["schema_version"] == "4.0"
    entry = output["config"]["scopes"][str(tmp_path)]["hives"]["real"]
    assert entry["path"] == str(tmp_path / "real")
    assert "status_values" not in entry


def test_migration_keeps_other_scope_nested_hive_resolver(old_config, tmp_path, child_env):
    data, outer_ticket = old_config
    outer = data["scopes"][str(tmp_path)]["hives"]["real"]
    # A ticket-shaped directory would be traversed without the registration boundary.
    nested_root = tmp_path / "real" / "b.nst"
    nested_ticket = write_ticket_file(
        nested_root, "b.def", omit_reference_materials=True, raw_fields={"egg": "nested-reference"},
    )
    assert not (nested_root / ".hive").exists()
    nested = {"path": str(nested_root), "display_name": "Nested"}
    # Keep outer first: it must not convert the inner egg before the inner pass.
    data["scopes"][str(tmp_path / "elsewhere")] = {"hives": {"nested": nested}}
    for entry, resolver in [(outer, "outer_resolver"), (nested, "nested_resolver")]:
        script = tmp_path / f"{resolver}.py"
        script.write_text('"""Legacy resolver fixture."""\n')
        entry["egg_resolver"] = str(script)

    output = _callback("migrate", data, tmp_path, child_env)
    assert output["result"]["status"] == "success", output
    for ticket, value, resolver in [
        (outer_ticket, "legacy-reference", "outer_resolver"),
        (nested_ticket, "nested-reference", "nested_resolver"),
    ]:
        fields, _ = parse_frontmatter(ticket)
        assert "egg" not in fields
        assert fields["reference_materials"] == [{"value": value, "resolver": resolver}]


def test_rename_callback_handles_vanished_hive(hive_config, tmp_path, child_env):
    output = _callback("rename-vanished", hive_config, tmp_path, child_env)
    _assert_missing(output["result"])
    assert "No scope" in output["result"]["message"]
    assert str(tmp_path) in output["result"]["message"]
    assert output["config"] == {"schema_version": "4.0", "scopes": {}}
    assert (tmp_path / "real").is_dir()
    assert not (tmp_path / "renamed").exists()


@pytest.mark.parametrize("operation", ["abandon", "migrate", "rename-vanished"])
def test_callbacks_do_not_reload_under_override_lock(operation, old_config, tmp_path, child_env):
    data, _ = old_config
    if operation != "migrate":
        data["schema_version"] = "4.0"
        data["scopes"][str(tmp_path)]["hives"]["real"].pop("status_values")
    output = _callback(operation, data, tmp_path, child_env, guard=True)
    if operation == "migrate":
        assert output["result"]["status"] == "success", output
    else:
        _assert_missing(output["result"])


def test_explicit_scope_missing_hive_control(hive_config, tmp_path, child_env):
    """Runs after the deadlock cases, proving a failure cannot poison later config calls."""
    proc = _run("src.cli", ["abandon-hive", "--hive", "nosuch", "--scope", str(tmp_path),
                            "--test-config", json.dumps(hive_config)], tmp_path, child_env)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    _assert_missing(json.loads(proc.stdout))
