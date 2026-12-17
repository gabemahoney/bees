"""Tests for _get_types core function, get_types MCP adapter, and get-types CLI."""

import asyncio
import json
from pathlib import Path

import pytest

from src.config import (
    ConfigLoadError,
    config_load_error_result,
    get_global_config_path,
    load_global_config,
    save_global_config,
    set_config_path,
)
from src.mcp_ticket_ops import _get_types
from tests.helpers import assert_scope_repair_hint, tree_snapshot
from tests.test_constants import (
    CHILD_TIERS_GLOBAL,
    CHILD_TIERS_HIVE,
    CHILD_TIERS_SCOPE,
    HIVE_BACKEND,
    HIVE_BUGS,
    HIVE_FEATURES,
)


@pytest.fixture(params=["core", "mcp", "cli"])
def get_types_via(request, cli_runner):
    """Call get_types through the core, MCP adapter or CLI."""

    def call(root):
        if request.param == "core":
            try:
                return asyncio.run(_get_types(resolved_root=root))
            except ConfigLoadError as exc:
                return config_load_error_result(exc)
        if request.param == "mcp":
            from src.mcp_server import get_types

            return asyncio.run(get_types(ctx=None, repo_root=str(root)))
        try:
            stdout, exit_code = cli_runner(["get-types", "--config", str(get_global_config_path())])
        finally:
            set_config_path(None)
        result = json.loads(stdout)
        assert exit_code == (0 if result["status"] == "success" else 1)
        return result

    return call


@pytest.mark.parametrize("duplicate", [False, True], ids=["hive-less-specific", "duplicate-hive"])
@pytest.mark.parametrize("scope_tiers", [None, CHILD_TIERS_SCOPE], ids=["scope-unset", "scope-set"])
def test_get_types_overlapping_scopes(isolated_bees_env, get_types_via, duplicate, scope_tiers):
    """All matching scopes contribute hives; the most specific entry wins."""
    helper = isolated_bees_env
    broad_hive = helper.create_hive(HIVE_FEATURES)
    helper.create_hive(HIVE_BUGS)
    helper.write_config(CHILD_TIERS_GLOBAL)
    marker = broad_hive / ".hive" / "identity.json"
    marker.parent.mkdir()
    marker.write_text(json.dumps({"normalized_name": HIVE_FEATURES, "child_tiers": CHILD_TIERS_HIVE}))

    specific_hives = {}
    expected_hives = {HIVE_FEATURES: CHILD_TIERS_HIVE, HIVE_BUGS: None}
    if duplicate:
        specific_hive = helper.create_hive(HIVE_BACKEND)
        specific_marker = specific_hive / ".hive" / "identity.json"
        specific_marker.parent.mkdir()
        specific_marker.write_text(json.dumps({"normalized_name": HIVE_FEATURES, "child_tiers": {}}))
        specific_hives[HIVE_FEATURES] = {"path": str(specific_hive)}
        expected_hives[HIVE_FEATURES] = {}

    config = load_global_config()
    broad_scope = config["scopes"][str(helper.base_path)]
    specific_scope = {"hives": specific_hives}
    if scope_tiers is not None:
        specific_scope["child_tiers"] = scope_tiers
    # Put the exact scope first to prove specificity, not insertion order, wins.
    config["scopes"] = {
        str(helper.base_path): specific_scope,
        f"{helper.base_path}/**": broad_scope,
        str(helper.base_path / "unmatched"): {"hives": {HIVE_BACKEND: {"path": str(broad_hive)}}},
    }
    config["child_tiers"] = CHILD_TIERS_GLOBAL
    save_global_config(config)

    result = get_types_via(helper.base_path)

    assert result == {
        "status": "success",
        "global": CHILD_TIERS_GLOBAL,
        "scope": scope_tiers,
        "hives": expected_hives,
    }


def test_get_types_no_matching_scope_all_interfaces(isolated_bees_env, get_types_via):
    """Each interface preserves the no_matching_scope error."""
    helper = isolated_bees_env
    helper.write_config()
    config = load_global_config()
    config["scopes"] = {str(helper.base_path / "unmatched"): {"hives": {}}}
    save_global_config(config)

    result = get_types_via(helper.base_path)

    assert result["status"] == "error"
    assert result["error_type"] == "no_matching_scope"


@pytest.mark.parametrize("reverse", [False, True], ids=["bare-first", "slash-first"])
def test_get_types_rejects_canonical_twins(isolated_bees_env, get_types_via, reverse):
    """Equivalent stored keys are invalid regardless of their insertion order."""
    helper = isolated_bees_env
    root = helper.base_path
    helper.create_hive("hv")
    helper.write_config()
    config = load_global_config()
    entries = [(str(root), config["scopes"][str(root)]), (f"{root}/", {})]
    config["scopes"] = dict(reversed(entries) if reverse else entries)
    # Seed invalid input without using an API whose successful output must be valid.
    (helper.global_bees_dir / "config.json").write_text(json.dumps(config))
    before = tree_snapshot(root)

    result = get_types_via(root)

    assert result["status"] == "error", result
    assert result["error_type"] == "config_load_error", result
    assert "invalid config" in result["message"].lower()
    assert_scope_repair_hint(result["message"])
    for key, _ in entries:
        assert f"'{key}'" in result["message"] or f'"{key}"' in result["message"]
    assert tree_snapshot(root) == before


@pytest.mark.parametrize(
    "identity_case", ["missing-path", "missing-marker", "corrupt-marker", "unset", "null", "empty"]
)
def test_get_types_raw_identity_edge_cases(isolated_bees_env, identity_case):
    """Identity edge cases preserve raw null and explicitly empty tiers."""
    helper = isolated_bees_env
    hive = helper.create_hive(HIVE_FEATURES)
    helper.write_config(CHILD_TIERS_SCOPE)
    if identity_case == "missing-path":
        config = load_global_config()
        config["scopes"][str(helper.base_path)]["hives"][HIVE_FEATURES].pop("path")
        save_global_config(config)
    elif identity_case != "missing-marker":
        marker = hive / ".hive" / "identity.json"
        marker.parent.mkdir()
        identity = {"normalized_name": HIVE_FEATURES}
        if identity_case in ("null", "empty"):
            identity["child_tiers"] = {} if identity_case == "empty" else None
        marker.write_text("{" if identity_case == "corrupt-marker" else json.dumps(identity))

    result = asyncio.run(_get_types(resolved_root=helper.base_path))

    assert result["status"] == "success"
    assert result["hives"] == {HIVE_FEATURES: {} if identity_case == "empty" else None}


class TestGetTypesCore:
    """Test _get_types() core function at all three config levels."""

    @pytest.mark.asyncio
    async def test_global_set_others_null(self, isolated_bees_env):
        """Global child_tiers set; scope and all hives null."""
        helper = isolated_bees_env
        helper.create_hive(HIVE_FEATURES)
        helper.write_config()

        config = load_global_config()
        config["scopes"][str(helper.base_path)].pop("child_tiers", None)
        config["child_tiers"] = CHILD_TIERS_GLOBAL
        save_global_config(config)

        result = await _get_types(resolved_root=helper.base_path)

        assert result["status"] == "success"
        assert result["global"] == CHILD_TIERS_GLOBAL
        assert result["scope"] is None
        assert result["hives"][HIVE_FEATURES] is None

    @pytest.mark.asyncio
    async def test_scope_set_others_null(self, isolated_bees_env):
        """Scope child_tiers set; global and all hives null."""
        helper = isolated_bees_env
        helper.create_hive(HIVE_FEATURES)
        helper.write_config(CHILD_TIERS_SCOPE)

        result = await _get_types(resolved_root=helper.base_path)

        assert result["status"] == "success"
        assert result["global"] is None
        assert result["scope"] == CHILD_TIERS_SCOPE
        assert result["hives"][HIVE_FEATURES] is None

    @pytest.mark.asyncio
    async def test_hive_set_others_null(self, isolated_bees_env):
        """One hive's child_tiers set; global and scope null."""
        helper = isolated_bees_env
        hive_dir = helper.create_hive(HIVE_FEATURES)
        helper.write_config()

        config = load_global_config()
        config["scopes"][str(helper.base_path)].pop("child_tiers", None)
        save_global_config(config)

        # Write child_tiers to identity.json (source of truth for hive-level)
        marker = hive_dir / ".hive" / "identity.json"
        marker.parent.mkdir(exist_ok=True)
        marker.write_text(json.dumps({"normalized_name": HIVE_FEATURES, "child_tiers": CHILD_TIERS_HIVE}))

        result = await _get_types(resolved_root=helper.base_path)

        assert result["status"] == "success"
        assert result["global"] is None
        assert result["scope"] is None
        assert result["hives"][HIVE_FEATURES] == CHILD_TIERS_HIVE

    @pytest.mark.asyncio
    async def test_all_three_levels_set(self, isolated_bees_env):
        """All three levels set; returned independently, no merging."""
        helper = isolated_bees_env
        hive_dir = helper.create_hive(HIVE_FEATURES)
        helper.write_config(CHILD_TIERS_SCOPE)

        config = load_global_config()
        config["child_tiers"] = CHILD_TIERS_GLOBAL
        save_global_config(config)

        # Write child_tiers to identity.json (source of truth for hive-level)
        marker = hive_dir / ".hive" / "identity.json"
        marker.parent.mkdir(exist_ok=True)
        marker.write_text(json.dumps({"normalized_name": HIVE_FEATURES, "child_tiers": CHILD_TIERS_HIVE}))

        result = await _get_types(resolved_root=helper.base_path)

        assert result["status"] == "success"
        assert result["global"] == CHILD_TIERS_GLOBAL
        assert result["scope"] == CHILD_TIERS_SCOPE
        assert result["hives"][HIVE_FEATURES] == CHILD_TIERS_HIVE

    @pytest.mark.asyncio
    async def test_nothing_configured(self, isolated_bees_env):
        """Nothing set anywhere; all null, status success."""
        helper = isolated_bees_env
        helper.create_hive(HIVE_FEATURES)
        helper.write_config()

        config = load_global_config()
        config["scopes"][str(helper.base_path)].pop("child_tiers", None)
        save_global_config(config)

        result = await _get_types(resolved_root=helper.base_path)

        assert result["status"] == "success"
        assert result["global"] is None
        assert result["scope"] is None
        assert result["hives"][HIVE_FEATURES] is None

    @pytest.mark.asyncio
    async def test_hive_empty_dict_vs_null(self, isolated_bees_env):
        """One hive has {}, another has null; appear as {} and null."""
        helper = isolated_bees_env
        hive_dir = helper.create_hive(HIVE_FEATURES)
        helper.create_hive(HIVE_BUGS)
        helper.write_config()

        config = load_global_config()
        config["scopes"][str(helper.base_path)].pop("child_tiers", None)
        save_global_config(config)

        # Write empty child_tiers to identity.json for HIVE_FEATURES; HIVE_BUGS has none
        marker = hive_dir / ".hive" / "identity.json"
        marker.parent.mkdir(exist_ok=True)
        marker.write_text(json.dumps({"normalized_name": HIVE_FEATURES, "child_tiers": {}}))

        result = await _get_types(resolved_root=helper.base_path)

        assert result["status"] == "success"
        assert result["hives"][HIVE_FEATURES] == {}
        assert result["hives"][HIVE_BUGS] is None

    @pytest.mark.asyncio
    async def test_multiple_hives_mixed(self, isolated_bees_env):
        """Multiple hives with mixed configurations."""
        helper = isolated_bees_env
        hive_dir_features = helper.create_hive(HIVE_FEATURES)
        helper.create_hive(HIVE_BUGS)
        hive_dir_backend = helper.create_hive(HIVE_BACKEND)
        helper.write_config(CHILD_TIERS_SCOPE)

        # Write child_tiers to identity.json for HIVE_FEATURES and HIVE_BACKEND; HIVE_BUGS has none
        for hive_dir, hive_name, tiers in [
            (hive_dir_features, HIVE_FEATURES, CHILD_TIERS_HIVE),
            (hive_dir_backend, HIVE_BACKEND, CHILD_TIERS_SCOPE),
        ]:
            marker = hive_dir / ".hive" / "identity.json"
            marker.parent.mkdir(exist_ok=True)
            marker.write_text(json.dumps({"normalized_name": hive_name, "child_tiers": tiers}))

        result = await _get_types(resolved_root=helper.base_path)

        assert result["status"] == "success"
        assert HIVE_FEATURES in result["hives"]
        assert HIVE_BUGS in result["hives"]
        assert HIVE_BACKEND in result["hives"]
        assert result["hives"][HIVE_FEATURES] == CHILD_TIERS_HIVE
        assert result["hives"][HIVE_BACKEND] == CHILD_TIERS_SCOPE
        assert result["hives"][HIVE_BUGS] is None

    @pytest.mark.asyncio
    async def test_no_matching_scope(self, isolated_bees_env):
        """No scope matches; returns no_matching_scope error."""
        helper = isolated_bees_env
        helper.create_hive(HIVE_FEATURES)
        helper.write_config(CHILD_TIERS_SCOPE)

        result = await _get_types(resolved_root=Path("/tmp/nonexistent-repo-xyz"))

        assert result["status"] == "error"
        assert result["error_type"] == "no_matching_scope"


class TestGetTypesMCPAdapter:
    """Test get_types MCP tool adapter."""

    @pytest.mark.asyncio
    async def test_adapter_no_spurious_hive_name_kwarg(self, isolated_bees_env):
        """Regression b.Qrh: adapter must not forward hive_name to _get_types.

        Before fix, get_types had a hive_name param and forwarded it to
        _get_types which does not accept it, raising TypeError.
        """
        from src.mcp_server import get_types

        helper = isolated_bees_env
        helper.create_hive(HIVE_FEATURES)
        helper.write_config()

        result = await get_types(ctx=None, repo_root=str(helper.base_path))
        assert result["status"] == "success"
        assert "hives" in result

    @pytest.mark.asyncio
    async def test_adapter_returns_all_keys(self, isolated_bees_env):
        """Call get_types(ctx=None, repo_root=...), check all four keys present."""
        from src.mcp_server import get_types

        helper = isolated_bees_env
        hive_dir = helper.create_hive(HIVE_FEATURES)
        helper.write_config(CHILD_TIERS_SCOPE)

        config = load_global_config()
        config["child_tiers"] = CHILD_TIERS_GLOBAL
        save_global_config(config)

        # Write child_tiers to identity.json (source of truth for hive-level)
        marker = hive_dir / ".hive" / "identity.json"
        marker.parent.mkdir(exist_ok=True)
        marker.write_text(json.dumps({"normalized_name": HIVE_FEATURES, "child_tiers": CHILD_TIERS_HIVE}))

        result = await get_types(ctx=None, repo_root=str(helper.base_path))

        assert result["status"] == "success"
        assert result["global"] == CHILD_TIERS_GLOBAL
        assert result["scope"] == CHILD_TIERS_SCOPE
        assert HIVE_FEATURES in result["hives"]
        assert result["hives"][HIVE_FEATURES] == CHILD_TIERS_HIVE


class TestGetTypesCLI:
    """CLI integration tests for `bees get-types`."""

    def test_cli_get_types(self, cli_runner, isolated_bees_env):
        """get-types exits 0 and returns valid JSON with all four keys."""
        isolated_bees_env.create_hive(HIVE_FEATURES)
        isolated_bees_env.write_config(CHILD_TIERS_SCOPE)

        stdout, exit_code = cli_runner(["get-types"])

        assert exit_code == 0
        result = json.loads(stdout)
        assert result["status"] == "success"
        assert "global" in result
        assert "scope" in result
        assert "hives" in result
