"""CLI and MCP config writers report precommit permission failures as structured errors."""

import errno
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastmcp import Client

from src import config, mcp_server
from src import config_transactions as tx
from tests.helpers import tree_snapshot

pytestmark = [
    pytest.mark.integration,
    pytest.mark.needs_real_config,
    pytest.mark.needs_real_git_check,
    pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses directory write permissions"),
]


@pytest.fixture(params=[True, False], ids=["existing-revisions", "no-revisions"])
def readonly_config(tmp_path, monkeypatch, request):
    """Register scratch hives, then remove write access from the entire scratch ~/.bees tree."""
    home, repo = tmp_path / "home", tmp_path / "repo"
    home.mkdir()
    repo.mkdir()
    (repo / ".git").mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.chdir(repo)
    config.set_config_path(None)
    config.set_test_config_override(None)
    source = Path(__file__).resolve().parents[1]

    def cli(*argv):
        return subprocess.run(
            [sys.executable, "-m", "src.cli", *argv], cwd=repo,
            env={**os.environ, "PYTHONPATH": str(source)},
            capture_output=True, text=True, timeout=20,
        )

    for name in ("ideas", "other"):
        created = cli("colonize-hive", "--name", name, "--path", str(repo / name))
        assert created.returncode == 0, (created.stdout, created.stderr)
    added = cli("add-named-query", "--query-name", "q0", "--query-yaml", "{stages: [[type=bee]]}")
    assert added.returncode == 0, (added.stdout, added.stderr)
    resolver = repo / "resolver.py"
    resolver.write_text("# Inert resolver fixture; never executed.\n")
    path = home / ".bees" / "config.json"
    if not request.param:
        # Model a config last written without the revision protocol (Bug case E).
        data = json.loads(path.read_text())
        data.pop(tx.STAMP)
        path.write_text(json.dumps(data))
        shutil.rmtree(tx.revision_dir(path))
    modes = {p: p.stat().st_mode for p in [path.parent, *path.parent.rglob("*")]}
    try:
        for p, mode in modes.items():
            p.chmod(mode & ~0o222)
        yield SimpleNamespace(path=path, repo=repo, resolver=resolver, cli=cli, before=tree_snapshot(path.parent))
    finally:
        for p, mode in modes.items():
            p.chmod(mode)
        config.set_config_path(None)
        config.set_test_config_override(None)


@pytest.fixture(params=[
    "abandon_hive", "set_status_values", "set_types", "add_named_query", "delete_named_query",
    "set_resolver", "colonize_hive", "rename_hive",
])
def writer(readonly_config, request):
    """Equivalent CLI arguments and MCP parameters for each config-writing command."""
    env = readonly_config
    args, params = {
        "abandon_hive": (["--hive", "ideas"], {"hive": "ideas"}),
        "set_status_values": (
            ["--scope", "repo_scope", "--status-values", '["open","done"]'],
            {"scope": "repo_scope", "status_values": ["open", "done"]},
        ),
        "set_types": (
            ["--scope", "repo_scope", "--child-tiers", '{"t1":["Task","Tasks"]}'],
            {"scope": "repo_scope", "child_tiers": {"t1": ["Task", "Tasks"]}},
        ),
        "add_named_query": (
            ["--query-name", "q1", "--query-yaml", "{stages: [[type=bee]]}"],
            {"name": "q1", "query_yaml": "{stages: [[type=bee]]}"},
        ),
        "delete_named_query": (["--query-name", "q0"], {"name": "q0"}),
        "set_resolver": (["--name", "r1", "--path", str(env.resolver)], {"name": "r1", "path": str(env.resolver)}),
        "colonize_hive": (
            ["--name", "newhive", "--path", str(env.repo / "newhive")],
            {"name": "newhive", "path": str(env.repo / "newhive")},
        ),
        "rename_hive": (
            ["--old-name", "other", "--new-name", "renamed", "--no-rename-folder"],
            {"old_name": "other", "new_name": "renamed", "rename_folder": False},
        ),
    }[request.param]
    if request.param != "set_resolver":
        params["repo_root"] = str(env.repo)
    return request.param, [request.param.replace("_", "-"), *args], params


@pytest.mark.parametrize("transport", ["cli", "mcp"])
async def test_readonly_config_writers_return_structured_errors(readonly_config, writer, transport):
    env = readonly_config
    tool, argv, params = writer
    if transport == "cli":
        completed = env.cli(*argv)
        assert tree_snapshot(env.path.parent) == env.before
        assert completed.returncode == 1
        assert completed.stderr == ""
        result = json.loads(completed.stdout)
    else:
        async with Client(mcp_server.mcp) as client:
            response = await client.call_tool(tool, params, raise_on_error=False)
        assert tree_snapshot(env.path.parent) == env.before
        assert response.is_error is False
        result = response.data
    assert set(result) == {"status", "error_type", "message", "path"}
    assert result["status"] == "error"
    assert result["error_type"] == "config_error"
    assert result["path"] == str(env.path)
    assert result["message"].startswith(f"Cannot write {env.path}: [Errno {errno.EACCES}]")
    assert os.strerror(errno.EACCES) in result["message"]


def test_list_hives_still_succeeds_with_readonly_config(readonly_config):
    env = readonly_config
    completed = env.cli("list-hives")
    assert completed.returncode == 0
    assert completed.stderr == ""
    result = json.loads(completed.stdout)
    assert result["status"] == "success"
    assert {hive["normalized_name"] for hive in result["hives"]} == {"ideas", "other"}
    assert tree_snapshot(env.path.parent) == env.before
