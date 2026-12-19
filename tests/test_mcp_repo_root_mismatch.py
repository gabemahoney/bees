"""b.imv: registered MCP writes refuse conflicting explicit roots without saving.

Reads and clients without an available root retain their existing routing.
HTTP transport and colonize_hive's path-specific cases live in their own suites.
"""

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastmcp import Client
from mcp import ClientSession

from src import mcp_roots
from src.mcp_server import mcp
from tests.conftest import write_multi_scope_config, write_queen_repos_config
from tests.helpers import snapshot_diff, tree_snapshot, write_ticket_file
from tests.test_mcp_roots import scripted_roots_session

pytestmark = [pytest.mark.asyncio, pytest.mark.needs_real_git_check]


@pytest.fixture
def roots_env(tmp_path, mock_global_bees_dir, monkeypatch):
    """Two real scopes with same-named hives and distinct tickets/settings."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    a, b = tmp_path / "folderA", tmp_path / "folderB"
    scopes = {}
    for root, label, ticket_id in ((a, "a", "b.aaa"), (b, "b", "b.bbb")):
        root.mkdir()
        (root / ".git").mkdir()
        hives = {}
        for name in ("shared", f"{label}_only"):
            hive = root / name
            hive.mkdir()
            hives[name] = {"path": str(hive), "display_name": name}
        scopes[str(root)] = {
            "hives": hives,
            "child_tiers": {"t1": [f"{label} task", f"{label} tasks"]},
            "status_values": ["open", f"{label}_only"],
            "queries": {
                "scoped": {"stages": [["type=bee"]]},
                f"{label}_query": {"stages": [["type=bee"]]},
            },
        }
        write_ticket_file(root / "shared", ticket_id, title=f"From {label}", body="Original body.")
    write_multi_scope_config(mock_global_bees_dir, scopes)
    monkeypatch.chdir(a)
    return SimpleNamespace(a=a, b=b, tree=tmp_path, config_dir=mock_global_bees_dir)


async def call_tool(client, tool, arguments):
    result = await asyncio.wait_for(client.call_tool(tool, arguments), timeout=4)
    # FastMCP Client and the SDK timeout harness expose different result APIs.
    if isinstance(client, ClientSession):
        assert not result.isError, result
        return result.structuredContent
    assert not result.is_error, result
    return result.structured_content


def assert_refused(result, env, explicit, before):
    """Check the public error and the entire scratch tree, even on old code."""
    problems = []
    expected = {
        "status": "error", "error_type": "repo_root_mismatch",
        "client_root": str(env.a.resolve()), "repo_root": explicit,
    }
    if any(result.get(key) != value for key, value in expected.items()):
        problems.append(f"Expected {expected!r}; got {result!r}")
    message = result.get("message", "")
    if not (str(env.a.resolve()) in message and explicit in message
            and "nothing was written" in message.lower()):
        problems.append(f"Missing folders/no-write explanation: {message!r}")
    after = tree_snapshot(env.tree)
    if after != before:
        problems.append(f"Disk changed (added, removed, changed): {snapshot_diff(before, after)!r}")
    assert not problems, "\n".join(problems)


WRITE_CASES = [
    pytest.param("create_ticket", {"ticket_type": "bee", "hive": "shared", "title": "Misdirected",
                                   "status": "open"}, id="create_ticket"),
    pytest.param("create_ticket", {"ticket_type": "bee", "hive": "b_only", "title": "Foreign hive",
                                   "status": "open"}, id="create_ticket_b_only"),
    pytest.param("update_ticket", {"ticket_ids": "b.aaa", "title": "Misdirected"}, id="update_ticket"),
    pytest.param("update_ticket", {"ticket_ids": "b.bbb", "title": "Foreign ticket"}, id="update_ticket_b_only"),
    pytest.param("update_ticket", {"ticket_ids": "b.aaa"}, id="update_ticket_noop"),
    pytest.param("append_ticket_body", {"ticket_id": "b.aaa", "chunk": "Added"}, id="append_ticket_body"),
    pytest.param("edit_ticket_body", {"ticket_id": "b.aaa", "old": "Original", "new": "Changed"},
                 id="edit_ticket_body"),
    pytest.param("delete_ticket", {"ticket_ids": ["b.aaa"]}, id="delete_ticket"),
    pytest.param("move_bee", {"bee_ids": ["b.aaa"], "hive": "a_only"}, id="move_bee"),
    pytest.param("clone_bee", {"bee_id": "b.aaa", "hive": "a_only"}, id="clone_bee"),
    pytest.param("set_types", {"scope": "repo_scope", "child_tiers": {}}, id="set_types"),
    pytest.param("set_status_values", {"scope": "repo_scope", "status_values": ["changed"]},
                 id="set_status_values"),
    pytest.param("colonize_hive", {"name": "new_hive"}, id="colonize_hive"),
    pytest.param("abandon_hive", {"hive": "shared"}, id="abandon_hive"),
    pytest.param("rename_hive", {"old_name": "shared", "new_name": "renamed"}, id="rename_hive"),
    pytest.param("sanitize_hive", {"hive": "shared"}, id="sanitize_hive"),
    pytest.param("generate_index", {"hive": "shared"}, id="generate_index"),
    pytest.param("undertaker", {"hive": "shared", "query_yaml": "{stages: [[type=bee]]}"}, id="undertaker"),
    pytest.param("add_named_query", {"name": "new_query", "query_yaml": "{stages: [[type=bee]]}",
                                     "scope": "repo"}, id="add_named_query"),
    pytest.param("delete_named_query", {"name": "scoped"}, id="delete_named_query"),
]


@pytest.mark.parametrize("tool,arguments", WRITE_CASES)
async def test_each_write_refuses_mismatched_root(roots_env, tool, arguments):
    env = roots_env
    arguments = dict(arguments, repo_root=str(env.b))
    if tool == "colonize_hive":
        arguments["path"] = str(env.a / "new_hive")
    async with Client(mcp, roots=[env.a.as_uri()]) as client:
        before = tree_snapshot(env.tree)
        result = await call_tool(client, tool, arguments)
        assert_refused(result, env, str(env.b), before)


@pytest.mark.parametrize("spelling", ["exact", "trailing_slash", "symlink", "symlinked_client", "empty",
                                     "dot", "dotdot", "omitted"])
async def test_same_folder_spellings_write_in_client_root(roots_env, spelling):
    env = roots_env
    alias = env.tree / "alias"
    alias.symlink_to(env.a, target_is_directory=True)
    (env.a / "sub").mkdir()
    client_root = alias if spelling == "symlinked_client" else env.a
    explicit = {
        "exact": str(env.a), "trailing_slash": f"{env.a}/", "symlink": str(alias),
        "symlinked_client": str(env.a), "empty": "", "dot": f"{env.a}/.",
        "dotdot": f"{env.a}/sub/..",
    }.get(spelling)
    arguments = {"ticket_type": "bee", "title": "Allowed", "hive": "shared", "status": "open"}
    if spelling != "omitted":
        arguments["repo_root"] = explicit
    b_before = tree_snapshot(env.b)
    async with Client(mcp, roots=[client_root.as_uri()]) as client:
        result = await call_tool(client, "create_ticket", arguments)
        assert result["status"] == "success", result
        path = env.a / "shared" / result["ticket_id"] / f"{result['ticket_id']}.md"
        assert path.is_file()
        assert "Allowed" in path.read_text()
    assert tree_snapshot(env.b) == b_before


async def test_samefile_only_identity_writes_in_client_root(roots_env, monkeypatch):
    env = roots_env
    alias = env.tree / "identity_alias"
    alias.mkdir()
    assert alias.is_absolute() and alias.resolve() != env.a.resolve()
    real_samefile = Path.samefile

    def samefile(path, other):
        # Model a bind-mount alias for this pair only; other identity checks stay real.
        if (path, Path(other)) in ((alias, env.a), (env.a, alias)):
            return True
        return real_samefile(path, other)

    monkeypatch.setattr(Path, "samefile", samefile)
    b_before = tree_snapshot(env.b)
    config_before = tree_snapshot(env.config_dir)
    async with Client(mcp, roots=[env.a.as_uri()]) as client:
        result = await call_tool(client, "create_ticket", {
            "ticket_type": "bee", "title": "Same physical folder", "hive": "shared", "status": "open",
            "repo_root": str(alias),
        })
        assert result["status"] == "success", result
        ticket_id = result["ticket_id"]
        path = env.a / "shared" / ticket_id / f"{ticket_id}.md"
        assert path.is_file()
        assert "Same physical folder" in path.read_text()
    assert tree_snapshot(env.b) == b_before
    assert tree_snapshot(env.config_dir) == config_before
    assert tree_snapshot(alias) == {}


@pytest.mark.parametrize("spelling", ["subfolder", "missing_subfolder", "parent", "relative", "file_uri"])
async def test_different_folder_spellings_refused(roots_env, spelling):
    env = roots_env
    (env.a / "sub").mkdir()
    explicit = {
        "subfolder": str(env.a / "sub"), "missing_subfolder": str(env.a / "missing"),
        "parent": str(env.a.parent), "relative": ".", "file_uri": env.a.as_uri(),
    }[spelling]
    async with Client(mcp, roots=[env.a.as_uri()]) as client:
        before = tree_snapshot(env.tree)
        result = await call_tool(client, "create_ticket", {
            "ticket_type": "bee", "title": "Refused", "hive": "shared", "status": "open",
            "repo_root": explicit,
        })
        assert_refused(result, env, explicit, before)


async def test_second_advertised_root_does_not_authorize_write(roots_env):
    env = roots_env
    async with Client(mcp, roots=[env.a.as_uri(), env.b.as_uri()]) as client:
        before = tree_snapshot(env.tree)
        result = await call_tool(client, "create_ticket", {
            "ticket_type": "bee", "title": "Second root", "hive": "shared", "status": "open",
            "repo_root": str(env.b),
        })
        assert_refused(result, env, str(env.b), before)


@pytest.mark.parametrize("tool,arguments", [
    pytest.param("show_ticket", {"ticket_ids": ["b.aaa", "b.bbb"]}, id="show_ticket"),
    pytest.param("get_types", {}, id="get_types"),
    pytest.param("get_status_values", {}, id="get_status_values"),
    pytest.param("list_hives", {}, id="list_hives"),
    pytest.param("execute_freeform_query", {"query_yaml": "{stages: [[type=bee]]}"},
                 id="execute_freeform_query"),
    pytest.param("execute_named_query", {"query_name": "scoped"}, id="execute_named_query"),
    pytest.param("list_named_queries", {}, id="list_named_queries"),
])
async def test_reads_keep_client_root_precedence(roots_env, tool, arguments):
    env = roots_env
    async with Client(mcp, roots=[env.a.as_uri()]) as client:
        baseline = await call_tool(client, tool, arguments)
        before = tree_snapshot(env.tree)
        result = await call_tool(client, tool, dict(arguments, repo_root=str(env.b)))
        assert result["status"] == "success", result
        assert result == baseline
        assert tree_snapshot(env.tree) == before
        if tool == "show_ticket":
            assert [ticket["ticket_id"] for ticket in result["tickets"]] == ["b.aaa"]
            assert result["not_found"] == ["b.bbb"]
        elif tool.startswith("execute_"):
            assert result["ticket_ids"] == ["b.aaa"]
        elif tool == "list_hives":
            assert {hive["path"] for hive in result["hives"]} == {str(env.a / "shared"), str(env.a / "a_only")}
        elif tool == "get_types":
            assert result["scope"] == {"t1": ["a task", "a tasks"]}
            assert set(result["hives"]) == {"shared", "a_only"}
        elif tool == "get_status_values":
            assert result["scope"] == ["open", "a_only"]
            assert set(result["hives"]) == {"shared", "a_only"}
        elif tool == "list_named_queries":
            assert {query["name"] for query in result["queries"]} == {"scoped", "a_query"}
            assert {query["repo_root"] for query in result["queries"]} == {str(env.a)}


@pytest.mark.parametrize("mode", ["unsupported", "empty", "error"])
async def test_no_available_client_root_writes_to_explicit_root(roots_env, mode):
    env = roots_env

    async def roots_callback(_ctx):
        if mode == "error":
            raise RuntimeError("roots/list unavailable for regression test")
        return []

    a_before = tree_snapshot(env.a)
    async with Client(mcp, roots=None if mode == "unsupported" else roots_callback) as client:
        result = await call_tool(client, "create_ticket", {
            "ticket_type": "bee", "title": "Fallback B", "hive": "shared", "status": "open",
            "repo_root": str(env.b),
        })
        assert result["status"] == "success", result
        ticket_id = result["ticket_id"]
        assert (env.b / "shared" / ticket_id / f"{ticket_id}.md").is_file()
    assert tree_snapshot(env.a) == a_before


@pytest.mark.parametrize("remembered", [False, True], ids=["first_timeout_fallback", "remembered_root_refused"])
async def test_timeout_write_uses_session_root_or_explicit_fallback(roots_env, monkeypatch, remembered, caplog):
    env = roots_env
    monkeypatch.setattr(mcp_roots, "ROOTS_LIST_TIMEOUT_SECONDS", 0.1)
    replies = ([("prompt", env.a)] if remembered else []) + [("never", env.a)]
    a_before = tree_snapshot(env.a)
    async with scripted_roots_session(replies) as (client, _):
        if remembered:
            first = await call_tool(client, "show_ticket", {"ticket_ids": ["b.aaa"]})
            assert first["tickets"][0]["ticket_id"] == "b.aaa"
        before = tree_snapshot(env.tree)
        result = await call_tool(client, "create_ticket", {
            "ticket_type": "bee", "title": "Timed out", "hive": "shared", "status": "open",
            "repo_root": str(env.b),
        })
        assert "roots/list timed out" in caplog.text
        if remembered:
            assert_refused(result, env, str(env.b), before)
        else:
            assert result["status"] == "success", result
            ticket_id = result["ticket_id"]
            assert (env.b / "shared" / ticket_id / f"{ticket_id}.md").is_file()
            assert tree_snapshot(env.a) == a_before


@pytest.mark.parametrize("write_access", [False, True], ids=["read_only_queen", "write_queen"])
async def test_queen_mismatch_precedes_write_permission(roots_env, write_access):
    env = roots_env
    write_queen_repos_config(env.config_dir, [(str(env.a), write_access)])
    async with Client(mcp, roots=[env.a.as_uri()]) as client:
        before = tree_snapshot(env.tree)
        result = await call_tool(client, "create_ticket", {
            "ticket_type": "bee", "title": "Queen refused", "hive": "b_only", "status": "open",
            "repo_root": str(env.b),
        })
        assert_refused(result, env, str(env.b), before)


async def test_queen_still_writes_foreign_hive_by_name(roots_env):
    env = roots_env
    write_queen_repos_config(env.config_dir, [(str(env.a), True)])
    a_before = tree_snapshot(env.a)
    async with Client(mcp, roots=[env.a.as_uri()]) as client:
        result = await call_tool(client, "create_ticket", {
            "ticket_type": "bee", "title": "Queen foreign", "hive": "b_only", "status": "b_only",
        })
        assert result["status"] == "success", result
        ticket_id = result["ticket_id"]
        path = env.b / "b_only" / ticket_id / f"{ticket_id}.md"
        assert path.is_file()
        assert "Queen foreign" in path.read_text()
    assert tree_snapshot(env.a) == a_before
