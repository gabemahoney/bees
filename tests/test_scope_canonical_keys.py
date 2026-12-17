"""b.9va: reject canonical scope twins and prevent colonization from creating them."""

import asyncio
import inspect
import json
import os
import re
import subprocess
import sys
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastmcp import Client
from fastmcp.client.transports import StdioTransport

from src import config, config_transactions, mcp_hive_ops, mcp_query_ops, mcp_server, mcp_ticket_ops
from src.repo_context import owning_scope_context, repo_root_context
from tests.helpers import assert_scope_repair_hint, backdate, tree_snapshot


@pytest.fixture
def scope_case(isolated_bees_env, monkeypatch):
    """A valid selected config with an existing hive, marker and ticket to protect."""
    helper = isolated_bees_env
    root = helper.base_path
    hive = helper.create_hive("hv")
    marker = hive / ".hive"
    marker.mkdir()
    mcp_hive_ops.write_identity(marker, {"normalized_name": "hv", "display_name": "Hv"})
    helper.create_ticket(hive, "b.abc", "bee", "Existing ticket")
    helper.write_config()
    path = helper.global_bees_dir / "config.json"
    home = root / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    config.set_config_path(str(path))
    data = deepcopy(config.load_global_config())
    with repo_root_context(root):
        try:
            yield SimpleNamespace(root=root, hive=hive, path=path, data=data, keys=(str(root), f"{root}/"))
        finally:
            config.set_test_config_override(None)
            config.set_config_path(None)


def _twins(case, reverse=False, foreign=False):
    data = deepcopy(case.data)
    if foreign:
        keys = (str(case.root / "elsewhere"), f"{case.root}/elsewhere/")
        entries = [(keys[0], {}), (keys[1], {})]
        data["scopes"].update(reversed(entries) if reverse else entries)
    else:
        keys = case.keys
        entries = [(keys[0], data["scopes"][keys[0]]), (keys[1], {})]
        data["scopes"] = dict(reversed(entries) if reverse else entries)
    return data, keys


def _write_raw(case, data):
    # Invalid input comes from an external file edit, never a validating save API.
    case.path.write_text(json.dumps(data))


def _snapshot(case):
    return tree_snapshot(case.path.parent), tree_snapshot(case.hive)


def _assert_invalid(result, keys):
    assert result["status"] == "error", result
    assert result["error_type"] == "config_load_error", result
    assert "invalid config" in result["message"].lower(), result
    assert_scope_repair_hint(result["message"])
    for key in keys:
        # A bare key must be named separately, not merely be a prefix of its twin.
        assert re.search(re.escape(key) + r"(?![/\w])", result["message"]), result
    # The migration decision will determine the exact repair instruction.


@pytest.mark.parametrize("input_form", ["file", "inline"])
def test_cli_test_config_error_identifies_supplied_input(scope_case, input_form):
    """Real CLI overrides identify the supplied input, even with no default config."""
    data, keys = _twins(scope_case)
    raw = json.dumps(data)
    supplied = scope_case.root / "supplied.json"
    if input_form == "file":
        supplied.write_text(raw)
    default = Path.home() / ".bees" / "config.json"
    assert not default.exists()
    before = _snapshot(scope_case)

    completed = subprocess.run(
        [str(Path(sys.executable).with_name("bees")), "get-types", "--test-config",
         str(supplied) if input_form == "file" else raw],
        cwd=scope_case.root,
        env={name: os.environ[name] for name in ("HOME", "USERPROFILE", "TMPDIR") if name in os.environ},
        capture_output=True, text=True, timeout=15,
    )

    assert completed.returncode == 1, (completed.stdout, completed.stderr)
    result = json.loads(completed.stdout)
    _assert_invalid(result, keys)
    assert result["path"] == "<test-config>"
    message = result["message"].lower()
    assert "supplied test config" in message and "--test-config" in message
    assert str(default) not in result["message"]
    assert str(scope_case.path) not in result["message"]
    assert "~/.bees/config.json" not in result["message"]
    assert not default.exists()
    if input_form == "file":
        assert supplied.read_bytes() == raw.encode()
    assert _snapshot(scope_case) == before


@pytest.fixture
def call_scope(scope_case, cli_runner, mock_mcp_context):
    """Exercise real core/adapter/CLI functions with explicit config and repo selection."""
    def call(via, operation, **kwargs):
        if via == "cli":
            argv = [operation.replace("_", "-"), "--config", str(scope_case.path)]
            for key, value in kwargs.items():
                argument = json.dumps(value) if isinstance(value, (dict, list)) else value
                argv.extend([f"--{key.replace('_', '-')}", argument])
            stdout, code = cli_runner(argv)
            result = json.loads(stdout)
            assert code == (0 if result["status"] == "success" else 1), result
            return result
        if via == "mcp":
            return asyncio.run(getattr(mcp_server, operation)(
                ctx=mock_mcp_context(scope_case.root), repo_root=str(scope_case.root), **kwargs
            ))
        module = mcp_hive_ops if operation == "list_hives" else (
            mcp_query_ops if "named_query" in operation or operation == "list_named_queries" else mcp_ticket_ops
        )
        if "hive" in kwargs:
            kwargs["hive_name"] = kwargs.pop("hive")
        try:
            result = getattr(module, f"_{operation}")(resolved_root=scope_case.root, **kwargs)
            return asyncio.run(result) if inspect.isawaitable(result) else result
        except config.ConfigLoadError as exc:
            return config.config_load_error_result(exc)

    return call


@pytest.mark.parametrize("reverse", [False, True], ids=["bare-first", "slash-first"])
@pytest.mark.parametrize("via,operation,kwargs", [
    ("core", "get_status_values", {}),
    ("core", "set_status_values", {"scope": "repo_scope", "status_values": ["alpha", "beta"]}),
    ("core", "create_ticket", {"ticket_type": "bee", "title": "Rejected", "hive": "hv", "status": "gamma"}),
    ("core", "set_types", {"scope": "repo_scope", "child_tiers": {"t1": ["Task", "Tasks"]}}),
    ("core", "list_hives", {}),
    ("core", "list_named_queries", {}),
    ("core", "add_named_query", {"name": "new_query", "query_yaml": "stages: [[type=bee]]", "scope": "repo"}),
    ("cli", "get_status_values", {}),
    ("cli", "set_status_values", {"scope": "repo_scope", "status_values": ["alpha", "beta"]}),
    ("cli", "create_ticket", {"ticket_type": "bee", "title": "Rejected", "hive": "hv", "status": "gamma"}),
    ("mcp", "set_types", {"scope": "repo_scope", "child_tiers": {"t1": ["Task", "Tasks"]}}),
    ("mcp", "list_hives", {}),
    ("mcp", "add_named_query", {"name": "new_query", "query_yaml": "stages: [[type=bee]]", "scope": "repo"}),
], ids=lambda value: value if isinstance(value, str) else None)
def test_twin_config_rejects_operations_without_writes(scope_case, call_scope, reverse, via, operation, kwargs):
    data, keys = _twins(scope_case, reverse)
    _write_raw(scope_case, data)
    before = _snapshot(scope_case)

    result = call_scope(via, operation, **kwargs)

    _assert_invalid(result, keys)
    assert _snapshot(scope_case) == before


@pytest.mark.parametrize("mode,operation", [
    ("foreign", "get_status_values"), ("foreign", "set_status_values"),
    ("queen", "list_hives"), ("owner", "set_status_values"),
])
def test_twins_cannot_hide_outside_cwd_or_behind_queen_context(scope_case, call_scope, mode, operation):
    data, keys = _twins(scope_case, foreign=mode in ("foreign", "queen"))
    if mode == "queen":
        data["queen_repos"] = [{"path": str(scope_case.root), "write": True}]
    _write_raw(scope_case, data)
    before = _snapshot(scope_case)
    context = owning_scope_context(scope_case.keys[0], frozenset(data["scopes"])) if mode == "owner" else nullcontext()
    kwargs = {"scope": "repo_scope", "status_values": ["alpha"]} if operation == "set_status_values" else {}

    with context:
        result = call_scope("core", operation, **kwargs)

    _assert_invalid(result, keys)
    assert _snapshot(scope_case) == before


def test_list_hives_preserves_late_config_error(scope_case, monkeypatch):
    """A twin edit after valid conflict/schema guards retains the config-domain error."""
    data, keys = _twins(scope_case)

    def load_after_edit():
        assert config.load_global_config() == scope_case.data
        _write_raw(scope_case, data)
        return config.load_global_config()

    monkeypatch.setattr(mcp_hive_ops, "load_global_config", load_after_edit)
    hive_before = tree_snapshot(scope_case.hive)

    result = asyncio.run(mcp_hive_ops._list_hives(resolved_root=scope_case.root))

    _assert_invalid(result, keys)
    assert result["path"] == str(scope_case.path)
    assert scope_case.path.read_bytes() == json.dumps(data).encode()
    assert tree_snapshot(scope_case.hive) == hive_before


@pytest.mark.parametrize("selector", [config.find_matching_scope, config.find_all_matching_scopes])
@pytest.mark.parametrize("mode", ["ordinary", "foreign", "owner"])
def test_direct_selectors_reject_twins_before_filtering(scope_case, selector, mode):
    data, keys = _twins(scope_case, foreign=mode == "foreign")
    context = owning_scope_context(scope_case.keys[0], frozenset(data["scopes"])) if mode == "owner" else nullcontext()
    with context, pytest.raises(config.ConfigLoadError) as caught:
        selector(scope_case.root, data)
    result = config.config_load_error_result(caught.value)
    _assert_invalid(result, keys)
    assert result["path"] == "<config-dictionary>"
    message = result["message"].lower()
    assert "supplied" in message and "dictionary" in message
    assert str(scope_case.path) not in result["message"]
    assert "saved config" not in message and "on disk" not in message


def test_direct_ownership_preserves_config_error_with_valid_disk_config(scope_case):
    data, keys = _twins(scope_case)
    before = _snapshot(scope_case)
    try:
        owner, result = config.resolve_owning_scope("hv", data, scope_case.root)
    except config.ConfigLoadError as exc:
        owner, result = None, config.config_load_error_result(exc)
    assert owner is None, (owner, result)
    _assert_invalid(result, keys)
    assert _snapshot(scope_case) == before


@pytest.mark.parametrize("source", ["rewritten-file", "mutated-cache"])
def test_warm_cache_does_not_accept_twins(scope_case, source):
    backdate(scope_case.path)
    warm = config.load_global_config()
    assert config.load_global_config() is warm
    data, keys = _twins(scope_case)
    if source == "rewritten-file":
        _write_raw(scope_case, data)
    else:
        warm["scopes"] = data["scopes"]
    before = _snapshot(scope_case)

    with pytest.raises(config.ConfigLoadError) as caught:
        config.load_global_config()

    result = config.config_load_error_result(caught.value)
    _assert_invalid(result, keys)
    if source == "rewritten-file":
        assert result["path"] == str(scope_case.path)
        assert str(scope_case.path) in result["message"]
    else:
        assert result["path"] == "<cached-config>"
        assert "in-memory" in result["message"].lower() and "cached config" in result["message"].lower()
        assert str(scope_case.path) not in result["message"]
    assert _snapshot(scope_case) == before


@pytest.mark.parametrize("operation", ["read", "write"])
@pytest.mark.parametrize("storage", ["disk", "override"])
def test_config_load_and_mutation_reject_existing_twins(scope_case, operation, storage):
    data, keys = _twins(scope_case)
    override = deepcopy(scope_case.data)
    if storage == "override":
        config.set_test_config_override(override)
        override["scopes"] = data["scopes"]
    else:
        _write_raw(scope_case, data)
    original = deepcopy(override)
    before = _snapshot(scope_case)
    with pytest.raises(config.ConfigLoadError) as caught:
        if operation == "read":
            config.load_global_config()
        else:
            config.update_global_config(lambda current: current.update(status_values=["alpha"]))
    result = config.config_load_error_result(caught.value)
    _assert_invalid(result, keys)
    if storage == "disk":
        assert result["path"] == str(scope_case.path)
        assert str(scope_case.path) in result["message"]
    else:
        assert result["path"] == "<test-config>"
        assert "supplied test config" in result["message"].lower()
        assert str(scope_case.path) not in result["message"]
    assert override == original
    assert _snapshot(scope_case) == before


@pytest.mark.parametrize("storage", ["disk", "override"])
@pytest.mark.parametrize("writer", ["mutation", "snapshot"])
def test_config_writers_cannot_publish_twins(scope_case, storage, writer):
    original = deepcopy(scope_case.data)
    if storage == "override":
        config.set_test_config_override(original)
    data, keys = _twins(scope_case)
    before = _snapshot(scope_case)

    with pytest.raises(config.ConfigLoadError) as caught:
        if writer == "mutation":
            config.update_global_config(lambda current: current["scopes"].update({keys[1]: {}}))
        else:
            config.save_global_config(data)

    result = config.config_load_error_result(caught.value)
    _assert_invalid(result, keys)
    assert result["path"] == "<proposed-config>"
    message = result["message"].lower()
    assert "proposed" in message and "rejected before saving" in message
    assert "saved config" in message and "unchanged" in message
    assert str(scope_case.path) not in result["message"]
    assert original == scope_case.data
    assert _snapshot(scope_case) == before


def test_stdio_starts_but_tools_reject_twins(scope_case):
    data, keys = _twins(scope_case)
    _write_raw(scope_case, data)
    before = _snapshot(scope_case)

    async def run():
        transport = StdioTransport(
            command=str(Path(sys.executable).with_name("bees")),
            args=["serve", "--stdio", "--config", str(scope_case.path)],
            cwd=str(scope_case.root),
            env={name: os.environ[name] for name in ("HOME", "USERPROFILE", "TMPDIR") if name in os.environ},
            keep_alive=False, log_file=scope_case.root / "stdio.log",
        )
        async with Client(transport, timeout=15) as client:
            results = []
            for tool, kwargs in [("get_status_values", {}), ("set_types", {"scope": "repo_scope", "child_tiers": {}})]:
                result = await client.call_tool(
                    tool, {"repo_root": str(scope_case.root), **kwargs}, raise_on_error=False
                )
                assert not result.is_error, result
                results.append(result.data)
            return results

    for result in asyncio.run(run()):
        _assert_invalid(result, keys)
    assert _snapshot(scope_case) == before


@pytest.mark.parametrize("via,seed,explicit_first", [
    ("core", None, False), ("core", None, True),
    ("core", "bare", False), ("core", "slash", True), ("cli", None, False),
])
def test_colonize_reuses_equivalent_scope_keys(scope_case, cli_runner, via, seed, explicit_first):
    settings = {"queries": {"saved": {"stages": [["type=bee"]]}}, "status_values": ["open"], "child_tiers": {}}
    seed_key = scope_case.keys[seed == "slash"] if seed else None
    expected_key = seed_key or (f"{scope_case.root}/" if explicit_first else str(scope_case.root))
    data = {"schema_version": config.GLOBAL_SCHEMA_VERSION, "scopes": {seed_key: deepcopy(settings)} if seed else {}}
    _write_raw(scope_case, data)
    for index, name in enumerate(("one", "two")):
        explicit = explicit_first if index == 0 else not explicit_first
        hive = scope_case.root / name
        hive.mkdir()
        if via == "cli":
            argv = ["colonize-hive", "--name", name, "--path", str(hive), "--config", str(scope_case.path)]
            if explicit:
                argv += ["--scope", str(scope_case.root)]
            stdout, code = cli_runner(argv)
            result = json.loads(stdout)
            assert code == 0, result
        else:
            result = asyncio.run(mcp_hive_ops._colonize_hive(
                name=name, path=str(hive), repo_root=scope_case.root, scope=str(scope_case.root) if explicit else None
            ))
        assert result["status"] == "success", result
        scopes = config.load_global_config()["scopes"]
        assert list(scopes) == [expected_key], scopes

    scope = scopes[expected_key]
    if seed_key:
        assert {field: scope[field] for field in settings} == settings
    assert set(scope["hives"]) == {"one", "two"}
    for name in ("one", "two"):
        assert scope["hives"][name]["path"] == str(scope_case.root / name)
        assert (scope_case.root / name / ".hive" / "identity.json").is_file()


def test_colonize_duplicate_name_under_equivalent_scope_is_preflight_error(scope_case):
    destination = scope_case.root / "duplicate"
    destination.mkdir()
    before = _snapshot(scope_case)
    destination_before = tree_snapshot(destination)

    result = asyncio.run(mcp_hive_ops._colonize_hive(
        name="hv", path=str(destination), repo_root=scope_case.root, scope=str(scope_case.root)
    ))

    assert result["status"] == "error", result
    assert result["error_type"] == "duplicate_hive_name", result
    assert result["validation_details"]["target_scope"] == str(scope_case.root)
    assert result["validation_details"]["conflicting_scope"] == str(scope_case.root)
    assert _snapshot(scope_case) == before
    assert tree_snapshot(destination) == destination_before
    assert not (destination / ".hive").exists()


def test_colonize_keeps_exact_and_recursive_scopes_distinct(scope_case):
    hive = scope_case.root / "broad"
    hive.mkdir()
    result = asyncio.run(mcp_hive_ops._colonize_hive(
        name="broad", path=str(hive), repo_root=scope_case.root, scope=f"{scope_case.root}/**"
    ))
    assert result["status"] == "success", result
    scopes = config.load_global_config()["scopes"]
    assert set(scopes) == {str(scope_case.root), f"{scope_case.root}/**"}
    assert set(scopes[str(scope_case.root)]["hives"]) == {"hv"}
    assert set(scopes[f"{scope_case.root}/**"]["hives"]) == {"broad"}


def test_colonize_retry_reuses_key_committed_by_another_writer(scope_case, monkeypatch):
    _write_raw(scope_case, {"schema_version": config.GLOBAL_SCHEMA_VERSION, "scopes": {}})
    other_scope = {"hives": {"one": {"path": str(scope_case.root / "one")}}, "status_values": ["open"]}
    advanced = False

    def competing_commit(name, path, revision=None):
        nonlocal advanced
        if name == "before_link" and not advanced:
            advanced = True
            config.update_global_config(lambda data: data["scopes"].update({str(scope_case.root): other_scope}))

    monkeypatch.setattr(config_transactions, "transaction_step", competing_commit)
    hive = scope_case.root / "two"
    hive.mkdir()
    result = asyncio.run(mcp_hive_ops._colonize_hive(
        name="two", path=str(hive), repo_root=scope_case.root, scope=str(scope_case.root)
    ))

    assert advanced
    assert result["status"] == "success", result
    scopes = config.load_global_config()["scopes"]
    assert set(scopes) == {str(scope_case.root)}, scopes
    assert set(scopes[str(scope_case.root)]["hives"]) == {"one", "two"}
    assert scopes[str(scope_case.root)]["status_values"] == ["open"]
