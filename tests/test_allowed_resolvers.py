"""Resolver allowlist parsing, persistence, registration and read/write enforcement."""

import asyncio
import json
import shutil
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.config import (
    BeesConfig,
    HiveConfig,
    ResolverEntry,
    load_global_config,
    parse_scope_to_bees_config,
    save_global_config,
    save_resolver_registry,
    serialize_bees_config_to_scope,
)
from src.mcp_hive_ops import colonize_hive_core, read_identity, write_identity
from src.repo_context import repo_root_context
from tests.conftest import write_multi_scope_config, write_queen_repos_config
from tests.helpers import tree_snapshot, write_ticket_file
from tests.test_constants import GITHUB_ISSUE_URL

TS = "2026-02-01T12:00:00"
_HIVE_BASE = {"path": "/path", "display_name": "Test", "created_at": TS}


def _scope_with_allowed(allowed_resolvers):
    """Build a minimal scope dict with allowed_resolvers on the single hive."""
    hive_data = {**_HIVE_BASE, "allowed_resolvers": allowed_resolvers}
    return {"hives": {"test": hive_data}}


@pytest.fixture
def set_hive_allowlist():
    """Set the isolated registration and marker policy, including post-migration spellings."""
    def set_allowed(hive, allowed):
        config = load_global_config()
        config["scopes"][str(hive.parent)]["hives"][hive.name]["allowed_resolvers"] = allowed
        save_global_config(config)
        marker = hive / ".hive"
        identity = read_identity(marker)
        identity["allowed_resolvers"] = allowed
        write_identity(marker, identity)

    return set_allowed


@pytest.fixture
def fake_resolver(tmp_path):
    """Register an immediately exiting fake resolver with an invocation marker."""
    invoked = tmp_path / "invoked.log"
    script = tmp_path / "fake.py"
    script.write_text(
        "from pathlib import Path\n"
        f"with Path({str(invoked)!r}).open('a') as log:\n    log.write('invoked\\n')\n"
        "print('{\"status\": \"success\", \"executed\": true}')\n"
    )
    save_resolver_registry({"fake": ResolverEntry(path=str(script), timeout=5)})
    return invoked


class TestAllowedResolversParsing:
    """Tests for allowed_resolvers field parsing via parse_scope_to_bees_config."""

    def test_absent_key_yields_none(self):
        scope = {"hives": {"test": dict(_HIVE_BASE)}}
        config = parse_scope_to_bees_config(scope)
        assert config.hives["test"].allowed_resolvers is None

    def test_null_value_yields_none(self):
        config = parse_scope_to_bees_config(_scope_with_allowed(None))
        assert config.hives["test"].allowed_resolvers is None

    def test_empty_list_preserved(self):
        config = parse_scope_to_bees_config(_scope_with_allowed([]))
        assert config.hives["test"].allowed_resolvers == []

    def test_valid_string_list_preserved(self):
        config = parse_scope_to_bees_config(_scope_with_allowed(["fast", "slow"]))
        assert config.hives["test"].allowed_resolvers == ["fast", "slow"]

    @pytest.mark.parametrize(
        "bad_value,expected_fragment",
        [
            pytest.param(42, "must be a list or null", id="non_list_int"),
            pytest.param("string", "must be a list or null", id="non_list_string"),
            pytest.param([1, "ok"], "must be a string", id="non_string_element_int"),
            pytest.param(["ok", None], "must be a string", id="non_string_element_none"),
        ],
    )
    def test_invalid_values_raise(self, bad_value, expected_fragment):
        with pytest.raises(ValueError, match=expected_fragment):
            parse_scope_to_bees_config(_scope_with_allowed(bad_value))


class TestAllowedResolversSerialize:
    """Tests for allowed_resolvers round-trip through serialize/parse."""

    def test_none_is_omitted_from_serialization(self):
        config = BeesConfig(hives={"test": HiveConfig(path="/p", display_name="T", created_at=TS)})
        scope = serialize_bees_config_to_scope(config)
        assert "allowed_resolvers" not in scope["hives"]["test"]

    def test_empty_list_is_serialized(self):
        hive = HiveConfig(path="/p", display_name="T", created_at=TS, allowed_resolvers=[])
        scope = serialize_bees_config_to_scope(BeesConfig(hives={"test": hive}))
        assert scope["hives"]["test"]["allowed_resolvers"] == []

    def test_round_trip_preserves_list(self):
        names = ["alpha", "beta"]
        hive = HiveConfig(path="/p", display_name="T", created_at=TS, allowed_resolvers=names)
        scope = serialize_bees_config_to_scope(BeesConfig(hives={"test": hive}))
        restored = parse_scope_to_bees_config(scope)
        assert restored.hives["test"].allowed_resolvers == names


class TestColonizeHiveAllowedResolvers:
    """Tests for allowed_resolvers validation in colonize_hive_core."""

    @pytest.fixture
    def repo(self, tmp_path, monkeypatch):
        """Minimal git repo with a hive directory ready to colonize."""
        (tmp_path / ".git").mkdir()
        hive_path = tmp_path / "myhive"
        hive_path.mkdir()
        monkeypatch.chdir(tmp_path)
        with repo_root_context(tmp_path):
            yield tmp_path, hive_path

    async def test_no_allowed_resolvers_succeeds(self, repo):
        _, hive_path = repo
        result = await colonize_hive_core("My Hive", str(hive_path))
        assert result["status"] == "success"
        assert "allowed_resolvers" not in result

    async def test_empty_allowed_resolvers_succeeds(self, repo):
        _, hive_path = repo
        result = await colonize_hive_core("My Hive", str(hive_path), allowed_resolvers=[])
        assert result["status"] == "success"
        assert result["allowed_resolvers"] == []

    async def test_default_name_allowed_without_registry(self, repo):
        """'default' is a built-in sentinel and never needs to be in the registry."""
        _, hive_path = repo
        result = await colonize_hive_core("My Hive", str(hive_path), allowed_resolvers=["default"])
        assert result["status"] == "success"

    async def test_registered_resolver_succeeds(self, repo):
        _, hive_path = repo
        save_resolver_registry({"fast": ResolverEntry(path="/bin/fast")})
        result = await colonize_hive_core("My Hive", str(hive_path), allowed_resolvers=["fast"])
        assert result["status"] == "success"
        assert result["allowed_resolvers"] == ["fast"]

    async def test_registered_plus_default_succeeds(self, repo):
        _, hive_path = repo
        save_resolver_registry({"fast": ResolverEntry(path="/bin/fast")})
        result = await colonize_hive_core(
            "My Hive", str(hive_path), allowed_resolvers=["fast", "default"]
        )
        assert result["status"] == "success"

    async def test_unknown_resolver_returns_error(self, repo):
        _, hive_path = repo
        result = await colonize_hive_core("My Hive", str(hive_path), allowed_resolvers=["no_such"])
        assert result["status"] == "error"
        assert result["error_type"] == "unknown_resolver"
        assert "no_such" in result["validation_details"]["unknown_names"]

    async def test_partially_unknown_resolver_reports_unknowns(self, repo):
        _, hive_path = repo
        save_resolver_registry({"known": ResolverEntry(path="/bin/k")})
        result = await colonize_hive_core(
            "My Hive", str(hive_path), allowed_resolvers=["known", "ghost"]
        )
        assert result["status"] == "error"
        assert result["error_type"] == "unknown_resolver"
        assert result["validation_details"]["unknown_names"] == ["ghost"]

    @pytest.mark.parametrize(
        "field,value,error_type",
        [
            pytest.param("allowed_resolvers", "bees", "corrupt_marker", id="string_allowlist"),
            pytest.param("allowed_resolvers", 42, "corrupt_marker", id="non_list_allowlist"),
            pytest.param("allowed_resolvers", [1], "corrupt_marker", id="non_string_resolver"),
            pytest.param("description", 42, "corrupt_marker", id="non_string_description"),
            pytest.param("allowed_resolvers", ["unknown"], "unknown_resolver", id="unknown_resolver"),
        ],
    )
    async def test_invalid_marker_metadata_refused_without_writes(self, repo, field, value, error_type):
        _, hive_path = repo
        marker = hive_path / ".hive" / "identity.json"
        marker.parent.mkdir()
        original = json.dumps({"normalized_name": "my_hive", "display_name": "My Hive", field: value})
        marker.write_text(original)
        config_before = load_global_config()

        result = await colonize_hive_core(None, str(hive_path))

        assert result["status"] == "error", result
        assert result["error_type"] == error_type
        assert marker.read_text() == original
        assert load_global_config() == config_before

    @pytest.mark.parametrize("field,value", [("description", 42), ("allowed_resolvers", "bees")])
    async def test_unrelated_marker_metadata_keeps_tiers_and_statuses(self, repo, field, value):
        from src.mcp_ticket_ops import (
            _create_ticket,
            _get_status_values,
            _get_types,
            _set_status_values,
            _set_types,
        )

        root, hive_path = repo
        tiers = {"t1": ["Task", "Tasks"]}
        statuses = ["draft", "done"]
        result = await colonize_hive_core(
            "My Hive", str(hive_path), child_tiers=tiers, status_values=statuses,
        )
        assert result["status"] == "success", result
        marker_path = hive_path / ".hive" / "identity.json"
        marker = json.loads(marker_path.read_text())
        marker[field] = value
        marker_path.write_text(json.dumps(marker))

        created = await _create_ticket("bee", "Invalid status", "my_hive", status="forbidden", resolved_root=root)
        assert created["status"] == "error", created
        assert created["error_type"] == "invalid_status"
        assert (await _get_types(resolved_root=root))["hives"]["my_hive"] == tiers
        assert (await _get_status_values(resolved_root=root))["hives"]["my_hive"] == statuses
        assert (await _set_types("hive", "my_hive", child_tiers={}, resolved_root=root))["status"] == "success"
        assert (await _set_status_values("hive", "my_hive", status_values=["todo"], resolved_root=root))[
            "status"
        ] == "success"
        updated = json.loads(marker_path.read_text())
        assert updated[field] == value
        assert updated["child_tiers"] == {}
        assert updated["status_values"] == ["todo"]


@pytest.fixture(params=["cli", "mcp"])
def hive_api(request, cli_runner):
    """Exercise the real CLI handlers or MCP tool functions with isolated config fixtures."""
    from src import mcp_server

    def call(operation, **kwargs):
        if request.param == "mcp":
            if operation == "colonize_hive":
                kwargs.setdefault("name", "My Hive")  # MCP requires a name even with a marker.
            return asyncio.run(getattr(mcp_server, operation)(repo_root=str(Path.cwd()), **kwargs))

        argv = ["clone" if operation == "clone_bee" else operation.replace("_", "-")]
        for key, value in kwargs.items():
            flag = "ids" if key in ("ticket_ids", "bee_ids") else key.replace("_", "-")
            if flag == "ids" and isinstance(value, list):
                argv.extend(["--ids", *value])
                continue
            arg = json.dumps(value) if isinstance(value, (list, dict)) or value is None else str(value)
            argv.extend([f"--{flag}", arg])
        stdout, code = cli_runner(argv)
        result = json.loads(stdout)
        assert code == (0 if result["status"] == "success" else 1), stdout
        return result

    return call


@pytest.mark.parametrize("multi_hive_config", ["two_hives_isolated"], indirect=True)
@pytest.mark.parametrize("ingress", ["tighten", "clone", "move"])
def test_show_refuses_disallowed_resolvers_and_keeps_file_aliases(
    multi_hive_config, hive_api, set_hive_allowlist, fake_resolver, ingress,
):
    """Stored references obey their current hive's policy, including clone/move bypasses (b.rqo)."""
    root, (source, destination), _ = multi_hive_config
    target = root / "spec.md"
    target.write_text("reference contents")
    entries = [
        {"value": "spec.md", "label": "implicit"},
        {"value": "hello", "resolver": "fake", "label": "blocked-first"},
        {"value": "spec.md", "resolver": "default", "label": "legacy"},
        {"value": {"key": "raw value"}, "resolver": "fake", "label": "blocked-second"},
        {"value": "spec.md", "resolver": "file-path", "label": "canonical"},
    ]
    created = hive_api(
        "create_ticket", ticket_type="bee", title="Stored references", hive=source.name,
        reference_materials=entries,
    )
    assert created["status"] == "success", created
    ticket_id = created["ticket_id"]
    restricted = source if ingress == "tighten" else destination
    set_hive_allowlist(restricted, ["file-path"])
    if ingress == "clone":
        cloned = hive_api("clone_bee", bee_id=ticket_id, hive=restricted.name)
        assert cloned["status"] == "success" and cloned["failed"] == [], cloned
        ticket_id = cloned["ticket_id"]
    elif ingress == "move":
        moved = hive_api("move_bee", bee_ids=[ticket_id], hive=restricted.name)
        assert moved["status"] == "success" and moved["moved"] == [ticket_id], moved
        assert moved["failed"] == [], moved
    assert (restricted / ticket_id / f"{ticket_id}.md").is_file()

    with patch("src.mcp_reference_ops.asyncio.create_subprocess_exec", wraps=asyncio.create_subprocess_exec) as spawn:
        shown = hive_api("show_ticket", ticket_ids=[ticket_id])

    assert shown["status"] == "success" and shown["errors"] == [] and shown["not_found"] == [], shown
    assert len(shown["tickets"]) == 1
    resolved = shown["tickets"][0]["reference_materials"]
    assert [{k: v for k, v in entry.items() if k != "resolved"} for entry in resolved] == entries
    for i in (0, 2, 4):
        assert resolved[i]["resolved"] == {"status": "success", "resolved_path": str(target)}
    for i in (1, 3):
        refused = resolved[i]["resolved"]
        assert refused["status"] == "error", refused
        assert refused["raw_value"] == entries[i]["value"]
        assert "fake" in refused["error"] and restricted.name in refused["error"]
    spawn.assert_not_called()
    assert not fake_resolver.exists()


@pytest.mark.parametrize("hive_tier_config", ["bees_only"], indirect=True)
@pytest.mark.parametrize("operation", ["create_ticket", "update_ticket"])
@pytest.mark.parametrize("resolver", [None, "default", "file-path"], ids=["missing", "default", "file-path"])
@pytest.mark.parametrize("allowed", [["file-path"], ["default"]], ids=["migrated", "legacy"])
def test_migrated_file_path_allowlist_accepts_write_aliases(
    hive_tier_config, hive_api, set_hive_allowlist, operation, resolver, allowed,
):
    """Migrated and legacy policies accept every file-path alias on write and read (b.rqo)."""
    root, hive, _ = hive_tier_config
    (root / "spec.md").write_text("reference contents")
    set_hive_allowlist(hive, allowed)
    entry = {"value": "spec.md"}
    if resolver is not None:
        entry["resolver"] = resolver
    kwargs = {"ticket_type": "bee", "title": "Alias reference"}
    if operation == "update_ticket":
        seed = hive_api("create_ticket", hive=hive.name, **kwargs)
        assert seed["status"] == "success", seed
        kwargs = {"ticket_ids": seed["ticket_id"]}
    result = hive_api(operation, hive=hive.name, reference_materials=[entry], **kwargs)
    assert result["status"] == "success", result
    ticket_id = result["ticket_id"] if operation == "create_ticket" else seed["ticket_id"]
    from src.reader import read_ticket

    stored = read_ticket(ticket_id, file_path=hive / ticket_id / f"{ticket_id}.md")
    assert stored.reference_materials == [entry]
    shown = hive_api("show_ticket", ticket_ids=[ticket_id])
    assert shown["status"] == "success" and shown["errors"] == [], shown
    assert shown["tickets"][0]["reference_materials"] == [
        {**entry, "resolved": {"status": "success", "resolved_path": str(root / "spec.md")}},
    ]


@pytest.mark.parametrize("hive_tier_config", ["bees_only"], indirect=True)
@pytest.mark.parametrize("operation", ["create_ticket", "update_ticket"])
@pytest.mark.parametrize("resolver", [[], {}], ids=["list", "dict"])
@pytest.mark.parametrize("allowed", [["file-path"], []], ids=["restricted", "deny-all"])
def test_malformed_resolver_write_is_structured_and_unchanged(
    hive_tier_config, hive_api, set_hive_allowlist, operation, resolver, allowed,
):
    """Unhashable entry names are policy errors with no disk changes over CLI and MCP (CR1)."""
    root, hive, _ = hive_tier_config
    set_hive_allowlist(hive, allowed)
    kwargs = {"ticket_type": "bee", "title": "Rejected reference"}
    if operation == "update_ticket":
        seed = hive_api("create_ticket", hive=hive.name, **kwargs)
        assert seed["status"] == "success", seed
        kwargs = {"ticket_ids": seed["ticket_id"]}
    before = tree_snapshot(root)

    result = hive_api(operation, hive=hive.name, reference_materials=[{"value": "raw", "resolver": resolver}], **kwargs)

    assert result["status"] == "error" and result["error_type"] == "resolver_not_allowed", result
    assert hive.name in result["message"] and str(resolver) in result["message"]
    assert tree_snapshot(root) == before


@pytest.mark.parametrize("hive_tier_config", ["bees_only"], indirect=True)
@pytest.mark.parametrize("resolver", [[], {}], ids=["list", "dict"])
@pytest.mark.parametrize("allowed", [["file-path"], None], ids=["restricted", "unrestricted"])
def test_show_malformed_resolver_refuses_only_that_entry(
    hive_tier_config, hive_api, set_hive_allowlist, resolver, allowed,
):
    """Malformed names fail per entry under restricted and unrestricted policies (CR1, CR3/TR1)."""
    root, hive, _ = hive_tier_config
    (root / "spec.md").write_text("reference contents")
    entries = [{"value": "raw", "resolver": resolver}, {"value": "spec.md", "resolver": "file-path"}]
    write_ticket_file(hive, "b.abc", reference_materials=entries)
    set_hive_allowlist(hive, allowed)
    with patch("src.mcp_reference_ops.asyncio.create_subprocess_exec", wraps=asyncio.create_subprocess_exec) as spawn:
        shown = hive_api("show_ticket", ticket_ids=["b.abc"])

    assert shown["status"] == "success" and shown["errors"] == [] and shown["not_found"] == [], shown
    resolved = shown["tickets"][0]["reference_materials"]
    assert [{k: v for k, v in entry.items() if k != "resolved"} for entry in resolved] == entries
    assert resolved[0]["resolved"]["status"] == "error"
    assert resolved[0]["resolved"]["raw_value"] == "raw"
    error = resolved[0]["resolved"]["error"]
    assert str(resolver) in error
    assert ("unregistered resolver" if allowed is None else hive.name) in error
    assert resolved[1]["resolved"] == {"status": "success", "resolved_path": str(root / "spec.md")}
    spawn.assert_not_called()


@pytest.mark.parametrize("hive_tier_config", ["bees_only"], indirect=True)
@pytest.mark.parametrize("allowed", [None, []], ids=["unrestricted", "deny-all"])
def test_show_null_and_empty_policy_control_resolver_execution(
    hive_tier_config, hive_api, set_hive_allowlist, fake_resolver, allowed,
):
    """Null runs resolvers; an empty policy refuses every entry before a process can start (CR2)."""
    root, hive, _ = hive_tier_config
    (root / "spec.md").write_text("reference contents")
    entries = [{"value": "raw", "resolver": "fake"}, {"value": "spec.md", "resolver": "file-path"}]
    write_ticket_file(hive, "b.abc", reference_materials=entries)
    set_hive_allowlist(hive, allowed)
    with patch("src.mcp_reference_ops.asyncio.create_subprocess_exec", wraps=asyncio.create_subprocess_exec) as spawn:
        shown = hive_api("show_ticket", ticket_ids=["b.abc"])

    assert shown["status"] == "success" and shown["errors"] == [] and shown["not_found"] == [], shown
    resolved = shown["tickets"][0]["reference_materials"]
    assert [{k: v for k, v in entry.items() if k != "resolved"} for entry in resolved] == entries
    if allowed is None:
        assert resolved[0]["resolved"] == {"status": "success", "executed": True}
        assert resolved[1]["resolved"] == {"status": "success", "resolved_path": str(root / "spec.md")}
        assert spawn.call_count == 1
        assert fake_resolver.read_text() == "invoked\n"
    else:
        for entry in resolved:
            refusal = entry["resolved"]
            assert refusal["status"] == "error" and refusal["raw_value"] == entry["value"]
            assert hive.name in refusal["error"] and entry["resolver"] in refusal["error"]
        spawn.assert_not_called()
        assert not fake_resolver.exists()


@pytest.mark.parametrize("multi_hive_config", ["two_hives_isolated"], indirect=True)
@pytest.mark.parametrize("owner_allowed", [True, False], ids=["owner-allows", "owner-refuses"])
def test_show_queen_duplicate_hive_name_uses_later_owner_policy(
    multi_hive_config, mock_global_bees_dir, monkeypatch, hive_api, owner_allowed,
):
    """Same-named queen hives use the later owning path's policy in both directions (CR2)."""
    root, hives, _ = multi_hive_config
    queen = root / "queen"
    queen.mkdir()
    target = root / "spec.md"
    target.write_text("reference contents")
    scopes = {}
    for i, hive in enumerate(hives):
        allowed = owner_allowed if i == 1 else not owner_allowed
        policy = ["file-path"] if allowed else []
        marker = hive / ".hive"
        identity = read_identity(marker)
        identity.update(normalized_name="shared", allowed_resolvers=policy)
        write_identity(marker, identity)
        scopes[str(hive)] = {"hives": {"shared": {"path": str(hive), "allowed_resolvers": policy}}}
    write_multi_scope_config(mock_global_bees_dir, scopes)
    write_queen_repos_config(mock_global_bees_dir, [(str(queen), False)])
    entry = {"value": str(target), "resolver": "file-path"}
    write_ticket_file(hives[1], "b.abc", title="Later owner", reference_materials=[entry])
    monkeypatch.chdir(queen)
    with repo_root_context(queen):
        shown = hive_api("show_ticket", ticket_ids=["b.abc"])

    assert shown["status"] == "success" and shown["errors"] == [] and shown["not_found"] == [], shown
    assert len(shown["tickets"]) == 1 and shown["tickets"][0]["title"] == "Later owner"
    resolved = shown["tickets"][0]["reference_materials"][0]
    assert {k: v for k, v in resolved.items() if k != "resolved"} == entry
    if owner_allowed:
        assert resolved["resolved"] == {"status": "success", "resolved_path": str(target)}
    else:
        assert resolved["resolved"]["status"] == "error" and resolved["resolved"]["raw_value"] == str(target)
        assert "file-path" in resolved["resolved"]["error"] and "shared" in resolved["resolved"]["error"]


@pytest.mark.parametrize("hive_tier_config", ["bees_only"], indirect=True)
@pytest.mark.parametrize("refused_resolver", ["blocked", "github"])
async def test_show_refused_entry_takes_no_slot_and_preserves_entry_order(
    hive_tier_config, set_hive_allowlist, monkeypatch, refused_resolver,
):
    """Custom and GitHub refusals take no slot while permitted calls finish backwards (b.rqo, TR2)."""
    from src.mcp_ticket_ops import _create_ticket, _show_ticket

    root, hive, _ = hive_tier_config
    save_resolver_registry({name: ResolverEntry(path="unused.py", timeout=5) for name in ("permitted", "blocked")})
    entries = [{"value": i, "resolver": "permitted", "label": str(i)} for i in range(3)]
    refused_value = GITHUB_ISSUE_URL if refused_resolver == "github" else "denied"
    entries.insert(1, {"value": refused_value, "resolver": refused_resolver, "label": "refused"})
    created = await _create_ticket(
        "bee", "Concurrent policy", hive_name=hive.name, reference_materials=entries, resolved_root=root,
    )
    assert created["status"] == "success", created
    set_hive_allowlist(hive, ["permitted"])
    gates = [asyncio.Event() for _ in range(3)]
    started = [asyncio.Event() for _ in gates]
    finished = [asyncio.Event() for _ in gates]
    completion, calls, acquisitions = [], [], []

    class ObservedSemaphore(asyncio.Semaphore):
        async def acquire(self):
            acquisitions.append(True)
            return await super().acquire()

    async def invoke(*, value, **kwargs):
        calls.append(value)
        if value == refused_value:
            return {"status": "success", "unexpected": True}
        started[value].set()
        try:
            await gates[value].wait()
            completion.append(value)
            return {"value": value}
        finally:
            finished[value].set()

    monkeypatch.setattr("src.mcp_reference_ops.asyncio.Semaphore", ObservedSemaphore)
    monkeypatch.setattr("src.mcp_reference_ops._invoke_custom_resolver", invoke)
    github = MagicMock(side_effect=AssertionError("Excluded GitHub resolver must never be called"))
    monkeypatch.setattr("src.mcp_reference_ops.resolve_github", github)
    task = asyncio.create_task(_show_ticket([created["ticket_id"]], resolved_root=root))
    try:
        await asyncio.wait_for(asyncio.gather(*(event.wait() for event in started)), timeout=5)
        for i in reversed(range(3)):
            gates[i].set()
            await asyncio.wait_for(finished[i].wait(), timeout=5)
        shown = await asyncio.wait_for(task, timeout=5)
        github.assert_not_called()
        assert completion == [2, 1, 0]
        assert len(acquisitions) == 3, "Refused entries must not acquire a resolver semaphore slot"
        assert sorted(calls) == [0, 1, 2]
        assert shown["status"] == "success" and shown["errors"] == [], shown
        resolved = shown["tickets"][0]["reference_materials"]
        assert [{k: v for k, v in entry.items() if k != "resolved"} for entry in resolved] == entries
        assert [resolved[i]["resolved"] for i in (0, 2, 3)] == [{"value": i} for i in range(3)]
        assert resolved[1]["resolved"]["status"] == "error"
        assert resolved[1]["resolved"]["raw_value"] == refused_value
        assert refused_resolver in resolved[1]["resolved"]["error"] and hive.name in resolved[1]["resolved"]["error"]
    finally:
        for gate in gates:
            gate.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.fixture
def copied_hive(tmp_path, monkeypatch, hive_api):
    """Create a restricted hive and copy it into a fresh scope, as with a clone."""
    original = tmp_path / "original"
    original.mkdir()
    monkeypatch.chdir(original)
    hive_path = original / "tickets"
    result = hive_api(
        "colonize_hive", name="My Hive", path=str(hive_path), scope=f"{original}/**",
        description="Keep this description", allowed_resolvers=["bees"], child_tiers={},
    )
    assert result["status"] == "success", result
    seed = hive_api("create_ticket", ticket_type="bee", title="Seed", hive="my_hive")
    assert seed["status"] == "success", seed
    clone = tmp_path / "clone"
    clone_path = clone / "tickets"
    shutil.copytree(hive_path, clone_path)
    monkeypatch.chdir(clone)
    return clone_path, seed["ticket_id"]


class TestRecolonizeHiveMetadata:
    """Re-registering a copied marker preserves metadata and the enforced policy (b.j7a)."""

    def test_recolonize_preserves_metadata(self, copied_hive, hive_api):
        hive_path, _ = copied_hive
        result = hive_api("colonize_hive", path=str(hive_path), scope=f"{hive_path.parent}/**")
        assert result["status"] == "success", result
        marker = json.loads((hive_path / ".hive" / "identity.json").read_text())
        registration = load_global_config()["scopes"][f"{hive_path.parent}/**"]["hives"]["my_hive"]
        expected = {"description": "Keep this description", "allowed_resolvers": ["bees"]}
        for data in (marker, registration):
            assert {field: data.get(field) for field in expected} == expected

    @pytest.mark.parametrize("operation", ["create_ticket", "update_ticket"])
    def test_explicit_null_removes_allowlist(self, copied_hive, hive_api, operation):
        hive_path, seed_id = copied_hive
        result = hive_api(
            "colonize_hive", path=str(hive_path), scope=f"{hive_path.parent}/**", allowed_resolvers=None,
        )
        assert result["status"] == "success", result
        marker = json.loads((hive_path / ".hive" / "identity.json").read_text())
        registration = load_global_config()["scopes"][f"{hive_path.parent}/**"]["hives"]["my_hive"]
        for data in (marker, registration):
            assert "allowed_resolvers" not in data
            assert data["description"] == "Keep this description"
        kwargs = {"ticket_type": "bee", "title": "Unrestricted"} if operation == "create_ticket" else {
            "ticket_ids": seed_id,
        }
        result = hive_api(
            operation, hive="my_hive", reference_materials=[{"resolver": "file-path", "value": "README.md"}],
            **kwargs,
        )
        assert result["status"] == "success", result

    async def test_mcp_explicit_null_description_clears(self, copied_hive):
        from src.mcp_server import colonize_hive

        hive_path, _ = copied_hive
        result = await colonize_hive(
            "My Hive", str(hive_path), scope=f"{hive_path.parent}/**",
            description=None, repo_root=str(hive_path.parent),
        )
        assert result["status"] == "success", result
        marker = json.loads((hive_path / ".hive" / "identity.json").read_text())
        registration = load_global_config()["scopes"][f"{hive_path.parent}/**"]["hives"]["my_hive"]
        for data in (marker, registration):
            assert "description" not in data
            assert data["allowed_resolvers"] == ["bees"]

    @pytest.mark.parametrize("explicit_null", [False, True], ids=["omitted", "null"])
    async def test_registered_mcp_metadata_presence(self, copied_hive, explicit_null):
        from fastmcp import Client

        from src.mcp_server import mcp

        hive_path, _ = copied_hive
        async with Client(mcp, roots=[hive_path.parent.as_uri()]) as client:
            tool = next(tool for tool in await client.list_tools() if tool.name == "colonize_hive")
            for field in ("description", "allowed_resolvers"):
                assert field not in tool.inputSchema.get("required", [])
                assert "default" not in tool.inputSchema["properties"][field]
                assert {item.get("type") for item in tool.inputSchema["properties"][field]["anyOf"]} == {
                    "string" if field == "description" else "array", "null",
                }
            kwargs = {"description": None, "allowed_resolvers": None} if explicit_null else {}
            response = await client.call_tool("colonize_hive", {
                "name": "My Hive", "path": str(hive_path), "scope": f"{hive_path.parent}/**", **kwargs,
            })
            assert response.data["status"] == "success", response.data
        marker = json.loads((hive_path / ".hive" / "identity.json").read_text())
        registration = load_global_config()["scopes"][f"{hive_path.parent}/**"]["hives"]["my_hive"]
        for data in (marker, registration):
            if explicit_null:
                assert "description" not in data
                assert "allowed_resolvers" not in data
            else:
                assert data["description"] == "Keep this description"
                assert data["allowed_resolvers"] == ["bees"]

    @pytest.mark.parametrize("operation", ["create_ticket", "update_ticket"])
    def test_recolonize_keeps_resolver_enforcement(self, copied_hive, hive_api, operation):
        hive_path, seed_id = copied_hive
        result = hive_api("colonize_hive", path=str(hive_path), scope=f"{hive_path.parent}/**")
        assert result["status"] == "success", result
        kwargs = {"ticket_type": "bee", "title": "Blocked"} if operation == "create_ticket" else {
            "ticket_ids": seed_id,
        }
        result = hive_api(
            operation, hive="my_hive", reference_materials=[{"resolver": "file-path", "value": "README.md"}],
            **kwargs,
        )
        assert result["status"] == "error", result
        assert result["error_type"] == "resolver_not_allowed", result

    @pytest.mark.parametrize("allowed", [["bees"], [], None], ids=["restricted", "deny_all", "unrestricted"])
    def test_recolonize_preserves_marker_allowlist(self, copied_hive, hive_api, allowed):
        hive_path, _ = copied_hive
        marker_path = hive_path / ".hive" / "identity.json"
        marker = json.loads(marker_path.read_text())
        if allowed is None:
            marker.pop("allowed_resolvers")
        else:
            marker["allowed_resolvers"] = allowed
        marker_path.write_text(json.dumps(marker))
        result = hive_api("colonize_hive", path=str(hive_path), scope=f"{hive_path.parent}/**")
        assert result["status"] == "success", result
        registration = load_global_config()["scopes"][f"{hive_path.parent}/**"]["hives"]["my_hive"]
        for data in (json.loads(marker_path.read_text()), registration):
            assert data.get("allowed_resolvers") == allowed
        created = hive_api(
            "create_ticket", ticket_type="bee", title="Policy check", hive="my_hive",
            reference_materials=[{"resolver": "file-path" if allowed is None else "bees", "value": "README.md"}],
        )
        assert created["status"] == ("error" if allowed == [] else "success"), created
        if allowed == []:
            assert created["error_type"] == "resolver_not_allowed"

    @pytest.mark.parametrize(
        "initial,allowed,description",
        [
            pytest.param(["bees"], ["bees", "file-path"], "Replacement", id="widen"),
            pytest.param(["bees", "file-path"], ["bees"], "Replacement", id="narrow"),
            pytest.param(["bees"], [], "", id="deny_all_and_clear_description"),
        ],
    )
    def test_explicit_values_override_marker(self, copied_hive, hive_api, initial, allowed, description):
        hive_path, _ = copied_hive
        marker_path = hive_path / ".hive" / "identity.json"
        marker = json.loads(marker_path.read_text())
        marker["allowed_resolvers"] = initial
        marker_path.write_text(json.dumps(marker))
        result = hive_api(
            "colonize_hive", path=str(hive_path), scope=f"{hive_path.parent}/**",
            allowed_resolvers=allowed, description=description,
        )
        assert result["status"] == "success", result
        marker = json.loads((hive_path / ".hive" / "identity.json").read_text())
        registration = load_global_config()["scopes"][f"{hive_path.parent}/**"]["hives"]["my_hive"]
        for data in (marker, registration):
            assert data["allowed_resolvers"] == allowed
            assert data["description"] == description
        for resolver in ("bees", "file-path"):
            created = hive_api(
                "create_ticket", ticket_type="bee", title="Explicit policy", hive="my_hive",
                reference_materials=[{"resolver": resolver, "value": "README.md"}],
            )
            assert created["status"] == ("success" if resolver in allowed else "error"), created
            if resolver not in allowed:
                assert created["error_type"] == "resolver_not_allowed"
