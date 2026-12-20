"""Messages for a directory that no scope in the selected config matches (b.7cu, b.jqg).

Hive 'bugs' is registered under a scope for ``<tmp>/repo/**``; commands run from
``<tmp>/wt``, which no scope matches. The hive_not_found errors and list-hives
must name that directory, say no scope matched it and give the general hint,
on the CLI and through the MCP tools.
"""

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.config import get_global_config_path
from tests.conftest import write_global_queries, write_multi_scope_config, write_queen_repos_config
from tests.helpers import tree_snapshot, write_ticket_file

NO_SCOPE_PHRASE = "No scope in "
HINT_PHRASE = "wildcard scope over its parent"


@pytest.fixture
def unmatched_dir(tmp_path, monkeypatch, mock_global_bees_dir):
    """Register hive 'bugs' for <tmp>/repo/** and chdir to <tmp>/wt, which no scope matches."""
    repo = tmp_path / "repo"
    hive_dir = repo / ".bees" / "bugs"
    hive_dir.mkdir(parents=True)
    wt = tmp_path / "wt"
    wt.mkdir()
    write_multi_scope_config(mock_global_bees_dir, {
        f"{repo}/**": {
            "hives": {"bugs": {"path": str(hive_dir), "display_name": "Bugs"}},
            "child_tiers": {},
        },
    })
    monkeypatch.chdir(wt)
    return wt


def assert_names_unmatched_dir(message: str, directory) -> None:
    assert str(directory) in message
    assert f"{NO_SCOPE_PHRASE}{get_global_config_path()} matches" in message
    assert HINT_PHRASE in message
    assert f"{directory.parent}/**" in message
    assert "None" not in message
    assert "MCP context" not in message


@pytest.mark.parametrize("collection", [None, []], ids=["implicit", "explicit"])
def test_empty_pipeline_log_keeps_scope_explanation(unmatched_dir, caplog, collection):
    from src.config import load_global_config, no_hives_visible_message
    from src.pipeline import PipelineEvaluator
    from src.repo_context import repo_root_context

    expected = no_hives_visible_message(unmatched_dir, load_global_config())
    with repo_root_context(unmatched_dir):
        assert PipelineEvaluator(hive_collection=collection, empty_hives_message=expected).execute_query(
            [["type=bee"]]
        ) == set()
    assert expected in caplog.messages


# Every CLI command that reports hive_not_found for a hive named with --hive (or --old-name)
HIVE_NOT_FOUND_COMMANDS = [
    pytest.param(["create-ticket", "--ticket-type", "bee", "--title", "T", "--hive", "bugs"], id="create-ticket"),
    pytest.param(["create-ticket", "--ticket-type", "t1", "--title", "T", "--hive", "bugs"], id="create-ticket-t1"),
    pytest.param(["create-ticket", "--ticket-type", "Task", "--title", "T", "--hive", "bugs"], id="create-ticket-task"),
    pytest.param(["update-ticket", "--ids", "b.abc", "--title", "X", "--hive", "bugs"], id="update-ticket"),
    pytest.param(
        ["update-ticket", "--ids", "b.abc", "b.abd", "--status", "done", "--hive", "bugs"], id="update-ticket-batch"
    ),
    pytest.param(["append-ticket-body", "--ticket-id", "b.abc", "--chunk", "x", "--hive", "bugs"], id="append-body"),
    pytest.param(["delete-ticket", "--ids", "b.abc", "--hive", "bugs"], id="delete-ticket"),
    pytest.param(["delete-ticket", "--ids", "b.abc", "b.abd", "--hive", "bugs"], id="delete-ticket-bulk"),
    pytest.param(["move-bee", "--ids", "b.abc", "--hive", "bugs"], id="move-bee"),
    pytest.param(["abandon-hive", "--hive", "bugs"], id="abandon-hive"),
    pytest.param(["rename-hive", "--old-name", "bugs", "--new-name", "other"], id="rename-hive"),
    pytest.param(["sanitize-hive", "--hive", "bugs"], id="sanitize-hive"),
]


class TestCliFromUnmatchedDir:
    @pytest.mark.parametrize("argv", HIVE_NOT_FOUND_COMMANDS)
    def test_hive_not_found_explains_unmatched_scope(self, cli_runner, unmatched_dir, argv):
        stdout, exit_code = cli_runner(argv)
        result = json.loads(stdout)
        assert exit_code == 1
        assert result["error_type"] == "hive_not_found"
        assert_names_unmatched_dir(result["message"], unmatched_dir)

    def test_clone_explains_unmatched_scope(self, cli_runner, unmatched_dir):
        stdout, exit_code = cli_runner(["clone", "--bee-id", "b.abc", "--hive", "bugs"])
        result = json.loads(stdout)
        assert exit_code == 1
        assert result["error_type"] == "bee_not_found"
        assert "no hives configured" not in result["message"]
        assert_names_unmatched_dir(result["message"], unmatched_dir)

    def test_undertaker_explains_unmatched_scope(self, cli_runner, unmatched_dir):
        stdout, exit_code = cli_runner(["undertaker", "--hive", "bugs", "--query-yaml", "{stages: [[type=bee]]}"])
        result = json.loads(stdout)
        assert exit_code == 1
        assert_names_unmatched_dir(result["message"], unmatched_dir)

    def test_list_hives_says_no_scope_matches(self, cli_runner, unmatched_dir):
        stdout, exit_code = cli_runner(["list-hives"])
        result = json.loads(stdout)
        assert exit_code == 0
        assert result["hives"] == []
        assert result["message"] != "No hives configured"
        assert_names_unmatched_dir(result["message"], unmatched_dir)

    def test_list_hives_with_empty_config_keeps_no_hives_configured(self, cli_runner, tmp_path, mock_global_bees_dir):
        write_multi_scope_config(mock_global_bees_dir, {})
        stdout, _ = cli_runner(["list-hives"])
        assert json.loads(stdout)["message"] == "No hives configured"


class TestCliFromMatchedDir:
    def test_unknown_hive_has_no_scope_explanation(self, cli_runner, unmatched_dir, monkeypatch):
        """A directory a scope matches gets the plain hive_not_found text, no unmatched-scope hint."""
        monkeypatch.chdir(unmatched_dir.parent / "repo")
        stdout, _ = cli_runner(["update-ticket", "--ids", "b.abc", "--title", "X", "--hive", "nope"])
        result = json.loads(stdout)
        assert result["error_type"] == "hive_not_found"
        assert result["message"] == "Hive 'nope' not found in configuration"

    def test_create_child_tier_in_unknown_hive_is_hive_not_found(self, cli_runner, unmatched_dir, monkeypatch):
        """t1 into an unregistered hive returns hive_not_found instead of crashing on type validation."""
        monkeypatch.chdir(unmatched_dir.parent / "repo")
        stdout, exit_code = cli_runner(["create-ticket", "--ticket-type", "t1", "--title", "T", "--hive", "nope"])
        result = json.loads(stdout)
        assert exit_code == 1
        assert result["error_type"] == "hive_not_found"
        assert NO_SCOPE_PHRASE not in result["message"]

    def test_list_hives_with_empty_matching_scope(self, cli_runner, unmatched_dir, mock_global_bees_dir):
        """A matched scope with no hives, while another scope holds some, says so instead of 'No hives configured'."""
        write_multi_scope_config(mock_global_bees_dir, {
            f"{unmatched_dir.parent / 'repo'}/**": {
                "hives": {"bugs": {"path": str(unmatched_dir.parent / "repo" / ".bees" / "bugs"), "display_name": "B"}},
            },
            str(unmatched_dir): {"hives": {}},
        })
        stdout, _ = cli_runner(["list-hives"])
        result = json.loads(stdout)
        assert result["hives"] == []
        assert result["message"] == f"No hives in the scopes matching '{unmatched_dir}'"


class TestMcpFromUnmatchedDir:
    async def test_create_ticket(self, unmatched_dir, mock_mcp_context):
        from src.mcp_server import create_ticket

        result = await create_ticket(ctx=mock_mcp_context(unmatched_dir), ticket_type="bee", title="T", hive="bugs")
        assert result["error_type"] == "hive_not_found"
        assert_names_unmatched_dir(result["message"], unmatched_dir)

    async def test_list_hives(self, unmatched_dir, mock_mcp_context):
        from src.mcp_server import list_hives

        result = await list_hives(ctx=mock_mcp_context(unmatched_dir))
        assert result["status"] == "success"
        assert result["hives"] == []
        assert result["message"] != "No hives configured"
        assert_names_unmatched_dir(result["message"], unmatched_dir)


@pytest.fixture
def malformed_identity_dir(unmatched_dir, monkeypatch):
    """chdir to the matched repo whose 'bugs' hive has malformed child_tiers in identity.json."""
    repo = unmatched_dir.parent / "repo"
    marker = repo / ".bees" / "bugs" / ".hive"
    marker.mkdir()
    (marker / "identity.json").write_text(json.dumps(
        {"normalized_name": "bugs", "display_name": "Bugs", "child_tiers": {"t1": "Task"}}
    ))
    monkeypatch.chdir(repo)
    return repo


class TestCreateBeeWithMalformedIdentityChildTiers:
    """A bee create in a hive whose identity.json child_tiers is malformed returns a JSON error, not a traceback."""

    def test_cli(self, cli_runner, malformed_identity_dir):
        stdout, exit_code = cli_runner(["create-ticket", "--ticket-type", "bee", "--title", "T", "--hive", "bugs"])
        result = json.loads(stdout)
        assert exit_code == 1
        assert result["status"] == "error"
        assert result["error_type"] == "hive_not_found"

    async def test_mcp(self, malformed_identity_dir, mock_mcp_context):
        from src.mcp_server import create_ticket

        result = await create_ticket(
            ctx=mock_mcp_context(malformed_identity_dir), ticket_type="bee", title="T", hive="bugs"
        )
        assert result["status"] == "error"
        assert result["error_type"] == "hive_not_found"


@pytest.fixture
def selected_config_case(unmatched_dir, mock_global_bees_dir):
    """Selected disk config, unmatched cwd and private subprocess HOME."""
    path = mock_global_bees_dir / "config.json"
    home = unmatched_dir.parent / "home"
    home.mkdir()
    return SimpleNamespace(
        root=unmatched_dir, path=path, home=home,
        env={**os.environ, "HOME": str(home), "USERPROFILE": str(home),
             "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
    )


@pytest.mark.parametrize("mode", ["disk", "test-file", "test-inline", "default"])
@pytest.mark.parametrize("argv,exit_code,error_type", [
    pytest.param(["list-hives"], 0, None, id="list-hives"),
    pytest.param(["create-ticket", "--ticket-type", "bee", "--title", "T", "--hive", "bugs"],
                 1, "hive_not_found", id="create-ticket"),
])
def test_cli_no_scope_names_selected_config(selected_config_case, mode, argv, exit_code, error_type):
    case = selected_config_case
    label = str(case.path)
    if mode == "default":
        default = case.home / ".bees" / "config.json"
        default.parent.mkdir()
        default.write_bytes(case.path.read_bytes())
        label = str(default)
        selection = []
    elif mode == "disk":
        selection = ["--config", str(case.path)]
    else:
        selection = ["--test-config", str(case.path) if mode == "test-file" else case.path.read_text()]
        label = "the supplied test config"
    proc = subprocess.run(
        [sys.executable, "-m", "src.cli", *argv, *selection], cwd=case.root, env=case.env,
        capture_output=True, text=True, timeout=15,
    )
    assert proc.returncode == exit_code, proc.stdout + proc.stderr
    result = json.loads(proc.stdout)
    assert result.get("error_type") == error_type
    assert f"No scope in {label} matches '{case.root}'" in result["message"]
    assert HINT_PHRASE in result["message"]
    if mode != "default":
        assert not (case.home / ".bees" / "config.json").exists()


def test_cli_generate_index_names_selected_config(selected_config_case):
    case = selected_config_case
    proc = subprocess.run(
        [sys.executable, "-m", "src.cli", "generate-index", "--config", str(case.path)],
        cwd=case.root, env=case.env, capture_output=True, text=True, timeout=15,
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    result = json.loads(proc.stdout)
    assert result["error_type"] == "no_matching_scope"
    assert f"No scope in {case.path} matches '{case.root}'" in result["message"]


@pytest.mark.parametrize("tool,args,error_type", [
    pytest.param("list_hives", {}, None, id="list-hives"),
    pytest.param("create_ticket", {"ticket_type": "bee", "title": "T", "hive": "bugs"},
                 "hive_not_found", id="create-ticket"),
    pytest.param("show_ticket", {"ticket_ids": ["b.abc"]}, None, id="show-ticket"),
    pytest.param("execute_freeform_query", {"query_yaml": "{stages: [[type=bee]]}"}, None, id="freeform"),
    pytest.param("execute_named_query", {"query_name": "allbees"}, None, id="named"),
])
async def test_stdio_no_scope_names_selected_config(selected_config_case, tool, args, error_type):
    from fastmcp import Client
    from fastmcp.client.transports import StdioTransport

    case = selected_config_case
    if tool == "execute_named_query":
        write_global_queries(case.path.parent, {"allbees": {"stages": [["type=bee"]]}})
    transport = StdioTransport(
        command=sys.executable, args=["-m", "src.cli", "serve", "--stdio", "--config", str(case.path)],
        cwd=str(case.root), env=case.env, keep_alive=False, log_file=case.root / "stdio.log",
    )
    async with Client(transport, timeout=15) as client:
        reply = await client.call_tool(tool, {"repo_root": str(case.root), **args})
        result = reply.data
        assert result.get("error_type") == error_type
        assert f"No scope in {case.path} matches '{case.root}'" in result["message"]


@pytest.fixture(params=["unmatched", "empty_scope", "no_config", "in_scope", "missing", "invalid", "blank",
                       "queen", "empty_queen", "empty_hive"])
def read_visibility_case(request, tmp_path, monkeypatch, mock_global_bees_dir):
    """Real scoped config with optional empty visibility, plus an accessible global query."""
    state = request.param
    repo, outside = tmp_path / "repo", tmp_path / "outside"
    hive = repo / "bugs"
    hive.mkdir(parents=True)
    outside.mkdir()
    config_path = mock_global_bees_dir / "config.json"
    if state != "no_config":
        scopes = {str(repo): {"hives": {"bugs": {"path": str(hive), "display_name": "Bugs"}}}}
        if state == "empty_scope":
            scopes[str(outside)] = {"hives": {}}
        if state == "empty_queen":
            scopes = {str(outside): {"hives": {}}}
        write_multi_scope_config(mock_global_bees_dir, scopes)
        write_global_queries(mock_global_bees_dir, {
            "allbees": {"stages": [["type=bee"]]},
        })
        if state in {"queen", "empty_queen"}:
            write_queen_repos_config(mock_global_bees_dir, [(str(outside), False)])
    if state != "empty_hive":
        write_ticket_file(hive, "b.abc", title="Visible ticket")
    root = repo if state in {"in_scope", "missing", "empty_hive"} else outside
    monkeypatch.chdir(root)
    return SimpleNamespace(state=state, root=root, repo=repo, path=config_path, tree=tmp_path)


def visibility_read_args(case, operation):
    if operation == "show_ticket":
        ids = {"invalid": ["bad-id"], "blank": ["", " "]}.get(
            case.state, ["b.zzz"] if case.state == "missing" else ["b.abc", "b.zzz", "bad-id", ""]
        )
        return {"ticket_ids": ids}
    if operation == "execute_named_query":
        return {"query_name": "allbees"}
    return {"query_yaml": "{stages: [[type=bee]]}"}


def assert_visibility_read(result, case, operation, arguments):
    if case.state == "no_config" and operation == "execute_named_query":
        assert result == {"status": "error", "error_type": "query_not_found",
                          "message": "Query not found: allbees", "available_queries": []}
        return
    assert result["status"] == "success", result
    no_hives = case.state in {"unmatched", "empty_scope", "no_config", "invalid", "blank", "empty_queen"}
    expected_message = no_hives and (operation != "show_ticket" or case.state not in {"invalid", "blank"})
    if expected_message:
        message = result["message"]
        if case.state in {"no_config", "empty_queen"}:
            assert message == "No hives configured"
        elif case.state == "empty_scope":
            assert message == f"No hives in the scopes matching '{case.root}'"
        else:
            assert_names_unmatched_dir(message, case.root)
    else:
        assert "message" not in result
    found = case.state in {"in_scope", "queen", "missing"}
    if operation == "show_ticket":
        ids = arguments["ticket_ids"]
        assert [ticket["ticket_id"] for ticket in result["tickets"]] == (
            ["b.abc"] if found and "b.abc" in ids else []
        )
        assert result["not_found"] == (
            [i for i in ids if not i.strip()]
            + [i for i in ids if i.strip() and i != "bad-id" and not (i == "b.abc" and found)]
        )
        assert result["errors"] == ([{"id": "bad-id", "reason": "Invalid ticket ID format",
                                       "error_type": "invalid_ticket_id"}] if "bad-id" in ids else [])
        assert "archive_hints" not in result
    else:
        assert result["ticket_ids"] == (["b.abc"] if found else [])
        assert result["result_count"] == int(found)


@pytest.mark.needs_real_git_check
@pytest.mark.parametrize("operation", ["show_ticket", "execute_freeform_query", "execute_named_query"])
def test_cli_read_visibility_message(read_visibility_case, cli_runner, operation):
    case = read_visibility_case
    arguments = visibility_read_args(case, operation)
    argv = [operation.replace("_", "-")]
    for key, value in arguments.items():
        argv += ["--ids" if key == "ticket_ids" else "--" + key.replace("_", "-")]
        argv += value if isinstance(value, list) else [value]
    stdout, exit_code = cli_runner(argv)
    assert exit_code == int(case.state == "no_config" and operation == "execute_named_query")
    assert_visibility_read(json.loads(stdout), case, operation, arguments)


@pytest.mark.needs_real_git_check
@pytest.mark.parametrize("root_mode", ["no_roots", "client_root", "client_root_with_repo_root"])
@pytest.mark.parametrize("operation", ["show_ticket", "execute_freeform_query", "execute_named_query"])
async def test_mcp_read_visibility_message(read_visibility_case, operation, root_mode):
    from fastmcp import Client

    from src.mcp_server import mcp

    case = read_visibility_case
    arguments = visibility_read_args(case, operation)
    if root_mode != "client_root":
        arguments["repo_root"] = str(case.root if root_mode == "no_roots" else case.repo)
    async with Client(mcp, roots=None if root_mode == "no_roots" else [case.root.as_uri()]) as client:
        reply = await client.call_tool(operation, arguments)
        assert not reply.is_error
        assert_visibility_read(reply.data, case, operation, arguments)


@pytest.mark.needs_real_git_check
async def test_unmatched_mcp_write_still_refuses_mismatched_root(read_visibility_case):
    from fastmcp import Client

    from src.mcp_server import mcp

    case = read_visibility_case
    async with Client(mcp, roots=[case.root.as_uri()]) as client:
        before = tree_snapshot(case.tree)
        reply = await client.call_tool("update_ticket", {
            "ticket_ids": ["b.abc"], "title": "Refused", "repo_root": str(case.root / "other"),
        })
        assert reply.data["error_type"] == "repo_root_mismatch"
        assert tree_snapshot(case.tree) == before


@pytest.mark.needs_real_git_check
@pytest.mark.parametrize("operation", ["execute_freeform_query", "execute_named_query"])
def test_cli_empty_query_report_visibility_message(unmatched_dir, cli_runner, mock_global_bees_dir, operation):
    write_global_queries(mock_global_bees_dir, {"titles": {"stages": [["type=bee"]], "report": ["title"]}})
    arguments = (["--query-name", "titles"] if operation == "execute_named_query" else
                 ["--query-yaml", "{stages: [[type=bee]], report: [title]}"])
    stdout, exit_code = cli_runner([operation.replace("_", "-"), *arguments])
    assert exit_code == 0
    result = json.loads(stdout)
    assert result["tickets"] == [] and result["result_count"] == 0
    assert "ticket_ids" not in result
    assert_names_unmatched_dir(result["message"], unmatched_dir)


@pytest.mark.needs_real_git_check
@pytest.mark.parametrize("operation", ["execute_freeform_query", "execute_named_query"])
async def test_empty_query_report_visibility_message(unmatched_dir, operation):
    from fastmcp import Client

    from src.config import get_global_bees_dir
    from src.mcp_server import mcp

    write_global_queries(get_global_bees_dir(), {"titles": {"stages": [["type=bee"]], "report": ["title"]}})
    arguments = ({"query_name": "titles"} if operation == "execute_named_query" else
                 {"query_yaml": "{stages: [[type=bee]], report: [title]}"})
    async with Client(mcp, roots=[unmatched_dir.as_uri()]) as client:
        reply = await client.call_tool(operation, arguments)
        result = reply.data
        assert result["status"] == "success"
        assert result["tickets"] == [] and result["result_count"] == 0
        assert "ticket_ids" not in result
        assert_names_unmatched_dir(result["message"], unmatched_dir)


@pytest.mark.parametrize("operation", ["show_ticket", "execute_freeform_query", "execute_named_query"])
@pytest.mark.parametrize("registry", ["empty", "foreign_scope"])
async def test_read_diagnostic_survives_config_change(
    unmatched_dir, monkeypatch, mock_global_bees_dir, operation, registry,
):
    from src import mcp_query_ops, mcp_server, mcp_ticket_ops
    from src.config import load_global_config, no_hives_visible_message
    from src.pipeline import PipelineEvaluator

    if registry == "empty":
        write_multi_scope_config(mock_global_bees_dir, {})
    write_global_queries(mock_global_bees_dir, {"allbees": {"stages": [["type=bee"]]}})
    expected = no_hives_visible_message(unmatched_dir, load_global_config())
    target, name = ((mcp_ticket_ops, "build_ticket_path_map") if operation == "show_ticket" else
                    (PipelineEvaluator, "execute_query"))
    read = getattr(target, name)
    later_load = Mock(side_effect=AssertionError("Completed reads must not reload config for diagnostics"))

    def read_then_damage(*args, **kwargs):
        result = read(*args, **kwargs)
        (mock_global_bees_dir / "config.json").write_text("{malformed")
        monkeypatch.setattr("src.config.load_global_config", later_load)
        monkeypatch.setattr(mcp_ticket_ops if operation == "show_ticket" else mcp_query_ops,
                            "load_global_config", later_load)
        return result

    monkeypatch.setattr(target, name, read_then_damage)
    arguments = ({"ticket_ids": ["b.abc"]} if operation == "show_ticket" else
                 {"query_name": "allbees"} if operation == "execute_named_query" else
                 {"query_yaml": "{stages: [[type=bee]]}"})
    result = await getattr(mcp_server, operation)(**arguments)
    later_load.assert_not_called()
    assert result["status"] == "success", result
    assert result["message"] == expected
    if operation == "show_ticket":
        assert result["tickets"] == [] and result["not_found"] == ["b.abc"] and result["errors"] == []
    else:
        assert result["ticket_ids"] == [] and result["result_count"] == 0
