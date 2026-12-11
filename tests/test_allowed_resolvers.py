"""Resolver allowlist parsing, persistence, colonize validation and re-registration policy."""

import asyncio
import json
import shutil
from pathlib import Path

import pytest

from src.config import (
    BeesConfig,
    HiveConfig,
    ResolverEntry,
    load_global_config,
    parse_scope_to_bees_config,
    save_resolver_registry,
    serialize_bees_config_to_scope,
)
from src.mcp_hive_ops import colonize_hive_core
from src.repo_context import repo_root_context

TS = "2026-02-01T12:00:00"
_HIVE_BASE = {"path": "/path", "display_name": "Test", "created_at": TS}


def _scope_with_allowed(allowed_resolvers):
    """Build a minimal scope dict with allowed_resolvers on the single hive."""
    hive_data = {**_HIVE_BASE, "allowed_resolvers": allowed_resolvers}
    return {"hives": {"test": hive_data}}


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

        argv = [operation.replace("_", "-")]
        for key, value in kwargs.items():
            flag = "ids" if key == "ticket_ids" else key.replace("_", "-")
            arg = json.dumps(value) if isinstance(value, (list, dict)) or value is None else str(value)
            argv.extend([f"--{flag}", arg])
        stdout, code = cli_runner(argv)
        result = json.loads(stdout)
        assert code == (0 if result["status"] == "success" else 1), stdout
        return result

    return call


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
