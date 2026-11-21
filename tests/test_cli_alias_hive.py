"""b.zxb: public CLI commands respect markerless hives registered through aliases.

Path helper coverage lives in test_paths.py; these reproduce the delete,
sanitize and index failures using the CLI dispatcher and real temporary files.
"""

import json
import shutil

import pytest

from tests.helpers import cli_success, tree_snapshot


@pytest.fixture(params=["inner", "b.zzz"])
def alias_hive(request, isolated_bees_env, cli_runner):
    """Register two hives, then move markerless B inside A and leave its alias."""
    root = isolated_bees_env.base_path
    outer, registered = root / "hivea", root / "hiveb"
    ids = []
    for name, path in (("hivea", outer), ("hiveb", registered)):
        cli_success(cli_runner, "colonize-hive", "--name", name, "--path", str(path))
        created = cli_success(cli_runner, "create-ticket", "--ticket-type", "bee",
                              "--title", f"{name} bee", "--hive", name)
        ids.append(created["ticket_id"])
    host_id, nested_id = ids
    nested = outer / host_id / request.param
    shutil.rmtree(registered / ".hive")
    registered.rename(nested)
    registered.symlink_to(nested, target_is_directory=True)
    return outer, host_id, nested, nested_id


def test_delete_refuses_host_of_alias_registered_hive(alias_hive, cli_runner):
    outer, host_id, nested, _ = alias_hive
    before = tree_snapshot(outer)

    stdout, _ = cli_runner(["delete-ticket", "--ids", host_id, "--hive", "hivea"])
    result = json.loads(stdout)

    assert result["deleted"] == []
    failure, = result["failed"]
    assert failure["id"] == host_id
    assert f"holds another hive rooted at {nested}" in failure["reason"]
    assert tree_snapshot(outer) == before


def test_sanitize_leaves_alias_registered_hive_alone(alias_hive, cli_runner):
    outer, _, nested, nested_id = alias_hive
    before = tree_snapshot(nested)

    result = cli_success(cli_runner, "sanitize-hive", "--hive", "hivea")

    assert tree_snapshot(nested) == before
    assert not (outer / nested_id).exists()
    assert result["errors_remaining"] == []
    assert result["fixes_applied"] == []


@pytest.mark.parametrize("alias_hive", ["b.zzz"], indirect=True)
def test_index_excludes_alias_registered_hive(alias_hive, cli_runner):
    outer, host_id, nested, nested_id = alias_hive
    before = tree_snapshot(nested)

    cli_success(cli_runner, "generate-index", "--hive", "hivea")

    index = (outer / "index.md").read_text()
    assert host_id in index
    assert nested_id not in index
    assert tree_snapshot(nested) == before
