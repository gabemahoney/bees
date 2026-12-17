"""b.np4: hive= names resolve consistently on CLI, served MCP and scheduled queries."""

import asyncio
import json
from pathlib import Path

import pytest
from fastmcp import Client

from src.config import load_bees_config, load_global_config
from src.mcp_server import mcp
from src.mcp_undertaker import UndertakerScheduler
from src.pipeline import PipelineEvaluator
from src.repo_context import repo_root_context
from tests.conftest import (
    build_query,
    write_global_queries,
    write_global_settings,
    write_multi_scope_config,
    write_queen_repos_config,
)
from tests.helpers import tree_snapshot, write_ticket_file


@pytest.fixture
def query_hives(isolated_bees_env):
    """Two Bugs bees and one Back End bee, with real files and isolated config."""
    env = isolated_bees_env
    bugs = env.create_hive("bugs", "Bugs")
    backend = env.create_hive("back_end", "Back End")
    env.write_config()
    for ticket_id in ("b.abc", "b.def"):
        write_ticket_file(bugs, ticket_id)
    write_ticket_file(backend, "b.xyz")
    return env


@pytest.fixture(params=["cli", "mcp"])
def query_call(request, cli_runner):
    """Call the CLI entry point or registered MCP tool, checking the CLI exit code."""
    def call(tool, *, exit_code=0, **arguments):
        if request.param == "cli":
            argv = [tool.replace("_", "-")]
            for key, value in arguments.items():
                option = "query-name" if tool == "add_named_query" and key == "name" else key.replace("_", "-")
                argv.extend([f"--{option}", value])
            stdout, code = cli_runner(argv)
            result = json.loads(stdout)
            assert code == exit_code, result
            return result
        async def mcp_call():
            async with Client(mcp) as client:
                return await client.call_tool(
                    tool, {"repo_root": str(Path.cwd()), **arguments}, raise_on_error=False
                )

        response = asyncio.run(mcp_call())
        assert not response.is_error, response
        return response.data

    return call


def hive_query(term):
    return json.dumps({"stages": [[term, "type=bee"]]})


def assert_unknown_hive(result, available=("bugs", "back_end")):
    assert result["status"] == "error", result
    assert result["error_type"] == "hive_not_found", result
    _, separator, names = result["message"].partition("Available:")
    assert separator, result
    assert {name.strip() for name in names.split(",")} == set(available), result


def inline_or_saved(query_call, source, query_yaml, name="scope_hive"):
    """Save global queries through the tested transport before selecting a caller."""
    if source == "inline":
        return {"query_yaml": query_yaml}
    saved = query_call("add_named_query", name=name, query_yaml=query_yaml, scope="global")
    assert saved["status"] == "success", saved
    return {"query_name": name}


def scope_scheduler(env, source, stages, log_path):
    """Configure a real run without losing foreign scopes or queen settings."""
    arguments = {"query_yaml": json.dumps({"stages": stages})} if source == "inline" else {"query_name": "scope_hive"}
    scopes = load_global_config()["scopes"]
    scopes[str(env.base_path)]["hives"]["bugs"]["undertaker_schedule"] = {
        "interval_seconds": 3600,
        **arguments,
        "log_path": str(log_path),
    }
    write_global_settings(env.global_bees_dir, scopes=scopes)
    if source == "named":
        write_global_queries(env.global_bees_dir, {"scope_hive": build_query(stages)})
    with repo_root_context(env.base_path):
        return UndertakerScheduler(load_bees_config(), env.base_path)


@pytest.mark.parametrize(
    "term,expected",
    [
        pytest.param("hive=Bugs", {"b.abc", "b.def"}, id="display"),
        pytest.param("hive=BUGS", {"b.abc", "b.def"}, id="case"),
        pytest.param("hive=Back End", {"b.xyz"}, id="spaces"),
        pytest.param("hive=back-end", {"b.xyz"}, id="hyphen"),
        pytest.param("hive=bugs", {"b.abc", "b.def"}, id="exact-key-control"),
        pytest.param("hive~^Bugs$", {"b.abc", "b.def"}, id="regex-control"),
        pytest.param("hive~nosuchhive", set(), id="regex-miss-control"),
    ],
)
def test_freeform_hive_names(query_hives, query_call, term, expected):
    result = query_call("execute_freeform_query", query_yaml=hive_query(term))
    assert result["status"] == "success", result
    assert set(result["ticket_ids"]) == expected
    assert result["result_count"] == len(expected)


@pytest.mark.parametrize("name", ["nosuchhive", "!!!"], ids=["unknown", "normalizes-empty"])
def test_freeform_unknown_hive(query_hives, query_call, name):
    result = query_call("execute_freeform_query", query_yaml=hive_query(f"hive={name}"), exit_code=1)
    assert_unknown_hive(result)


@pytest.mark.parametrize("name", ["Bugs", "nosuchhive"], ids=["display", "unknown"])
def test_named_query_hive_names(query_hives, query_call, name):
    saved = query_call("add_named_query", name="by_hive", query_yaml=hive_query(f"hive={name}"))
    assert saved["status"] == "success", saved
    result = query_call("execute_named_query", query_name="by_hive", exit_code=1 if name == "nosuchhive" else 0)
    if name == "nosuchhive":
        assert_unknown_hive(result)
    else:
        assert result["status"] == "success", result
        assert set(result["ticket_ids"]) == {"b.abc", "b.def"}
        assert result["result_count"] == 2


@pytest.mark.parametrize("name", ["Bugs", "nosuchhive"], ids=["display", "unknown"])
@pytest.mark.parametrize("source", ["inline", "named"])
def test_undertaker_query_hive_names(query_hives, query_call, name, source):
    env = query_hives
    bugs, backend = env.base_path / "bugs", env.base_path / "back_end"
    arguments = {"query_yaml": hive_query(f"hive={name}")}
    if source == "named":
        saved = query_call("add_named_query", name="archive_hive", **arguments)
        assert saved["status"] == "success", saved
        arguments = {"query_name": "archive_hive"}
    before = tree_snapshot(env.base_path)
    result = query_call(
        "undertaker", hive="bugs", **arguments, exit_code=1 if name == "nosuchhive" else 0
    )
    if name == "nosuchhive":
        assert_unknown_hive(result)
        assert tree_snapshot(env.base_path) == before
    else:
        assert result["status"] == "success", result
        assert result["archived_count"] == 2
        assert len(result["archived_guids"]) == 2
        for ticket_id in ("b.abc", "b.def"):
            assert not (bugs / ticket_id).exists()
        for guid in result["archived_guids"]:
            assert (bugs / "cemetery" / f"b.{guid}" / f"b.{guid}.md").is_file()
        assert (backend / "b.xyz" / "b.xyz.md").is_file()


@pytest.mark.parametrize("name", ["Bugs", "nosuchhive"], ids=["display", "unknown"])
@pytest.mark.parametrize("source", ["inline", "named"])
def test_scheduled_undertaker_query_hive_names(query_hives, name, source):
    env = query_hives
    log_path = env.base_path / "undertaker.log"
    arguments = {"query_yaml": hive_query(f"hive={name}")}
    if source == "named":
        arguments = {"query_name": "archive_hive"}
    env.hives["bugs"]["undertaker_schedule"] = {
        "interval_seconds": 3600,
        **arguments,
        "log_path": str(log_path),
    }
    env.write_config()
    if source == "named":
        write_global_queries(env.global_bees_dir, {"archive_hive": build_query([[f"hive={name}", "type=bee"]])})
    with repo_root_context(env.base_path):
        scheduler = UndertakerScheduler(load_bees_config(), env.base_path)
    bugs, backend = env.base_path / "bugs", env.base_path / "back_end"
    before = tree_snapshot(bugs)

    scheduler._fire(scheduler._schedules[0])

    log = log_path.read_text()
    if name == "nosuchhive":
        assert "status=error" in log, log
        assert "Hive not found" in log, log
        assert "Available" in log and "bugs" in log and "back_end" in log, log
        assert tree_snapshot(bugs) == before
    else:
        assert "status=success" in log and "archived=2" in log, log
        assert not (bugs / "b.abc").exists()
        assert not (bugs / "b.def").exists()
        assert len(list((bugs / "cemetery").glob("b.*/b.*.md"))) == 2
    assert (backend / "b.xyz" / "b.xyz.md").is_file()


@pytest.fixture
def remote_query_hive(query_hives):
    """Add a populated hive in a scope invisible to the ordinary query root."""
    env = query_hives
    other_scope = env.base_path / "other_project"
    other_scope.mkdir()
    remote = other_scope / "remote_hive"
    remote.mkdir()
    write_ticket_file(remote, "b.rmt")
    write_multi_scope_config(
        env.global_bees_dir,
        {
            str(env.base_path): {"hives": env.hives},
            str(other_scope): {"hives": {"remote_hive": {"path": str(remote), "display_name": "Remote Hive"}}},
        },
    )
    return remote


@pytest.mark.parametrize("queen", [False, True], ids=["non-queen", "queen"])
@pytest.mark.parametrize("name", ["remote_hive", "Remote Hive"], ids=["key", "display"])
@pytest.mark.parametrize("source", ["inline", "named"])
def test_hive_term_uses_query_scope(query_hives, remote_query_hive, query_call, monkeypatch, queen, name, source):
    env = query_hives
    arguments = inline_or_saved(query_call, source, hive_query(f"hive={name}"))
    if queen:
        queen_root = env.base_path / "queen"
        queen_root.mkdir()
        write_queen_repos_config(env.global_bees_dir, [(str(queen_root), None)])
        monkeypatch.chdir(queen_root)

    before = tree_snapshot(env.base_path)
    tool = "execute_freeform_query" if source == "inline" else "execute_named_query"
    result = query_call(tool, **arguments, exit_code=0 if queen else 1)

    if queen:
        assert result["status"] == "success", result
        assert result["ticket_ids"] == ["b.rmt"]
        assert result["result_count"] == 1
    else:
        assert_unknown_hive(result)
    assert tree_snapshot(env.base_path) == before


@pytest.mark.parametrize("queen", [False, True], ids=["non-queen", "queen"])
@pytest.mark.parametrize("source", ["inline", "named"])
@pytest.mark.parametrize("name", ["remote_hive", "Remote Hive", "nosuchhive"], ids=["key", "display", "unknown"])
def test_undertaker_query_scope(query_hives, remote_query_hive, query_call, monkeypatch, name, queen, source):
    env = query_hives
    arguments = inline_or_saved(query_call, source, hive_query(f"hive={name}"))
    if queen:
        write_queen_repos_config(env.global_bees_dir, [(str(env.base_path), True)])
    before = tree_snapshot(env.base_path)

    result = query_call("undertaker", hive="bugs", **arguments, exit_code=1)

    assert_unknown_hive(result)
    assert tree_snapshot(env.base_path) == before


@pytest.mark.parametrize("queen", [False, True], ids=["non-queen", "queen"])
@pytest.mark.parametrize("source", ["inline", "named"])
@pytest.mark.parametrize("name", ["remote_hive", "Remote Hive"], ids=["key", "display"])
def test_scheduled_undertaker_query_scope(query_hives, remote_query_hive, name, queen, source):
    env = query_hives
    log_path = env.base_path / "scope-undertaker.log"
    if queen:
        write_queen_repos_config(env.global_bees_dir, [(str(env.base_path), True)])
    scheduler = scope_scheduler(env, source, [[f"hive={name}"]], log_path)
    before = tree_snapshot(env.base_path)

    scheduler._fire(scheduler._schedules[0])

    log = log_path.read_text()
    assert "status=error" in log and "Hive not found" in log, log
    _, separator, available = log.partition("Available:")
    assert separator, log
    assert {value.strip() for value in available.split(",")} == {"bugs", "back_end"}, log
    after = tree_snapshot(env.base_path)
    del after[log_path.relative_to(env.base_path).as_posix()]  # Only the error log may be written.
    assert after == before


@pytest.fixture(params=["collision", "foreign-only", "foreign-graph"])
def archive_scope_case(isolated_bees_env, request):
    """A write queen whose foreign tickets must never select a local archive."""
    env = isolated_bees_env
    local = env.create_hive("bugs", "Bugs")
    write_ticket_file(local, "b.abc", status="open")
    remote_scope = env.base_path / "other_project"
    remote_scope.mkdir()
    remote = remote_scope / "foreign"
    remote.mkdir()
    remote_name = "remote" if request.param == "foreign-graph" else "bugs"
    remote_id = "b.abc" if request.param == "collision" else "b.xyz"
    dependencies = ["b.abc"] if request.param == "foreign-graph" else []
    write_ticket_file(remote, remote_id, status="finished", up_dependencies=dependencies)
    write_multi_scope_config(
        env.global_bees_dir,
        {
            str(env.base_path): {"hives": env.hives},
            str(remote_scope): {"hives": {remote_name: {"path": str(remote), "display_name": remote_name}}},
        },
    )
    write_queen_repos_config(env.global_bees_dir, [(str(env.base_path), True)])
    stages = [["id=b.xyz"], ["up_dependencies"]] if request.param == "foreign-graph" else [["status=finished"]]
    return env, local, remote, stages


@pytest.mark.parametrize("source", ["inline", "named"])
def test_undertaker_preserves_scoped_selection(archive_scope_case, query_call, source):
    env, _, _, stages = archive_scope_case
    arguments = inline_or_saved(query_call, source, json.dumps({"stages": stages}))
    before = tree_snapshot(env.base_path)

    result = query_call("undertaker", hive="bugs", **arguments)

    assert result["status"] == "success", result
    assert result["archived_count"] == 0, result
    assert tree_snapshot(env.base_path) == before


@pytest.mark.parametrize("source", ["inline", "named"])
def test_scheduled_undertaker_preserves_scoped_selection(archive_scope_case, source):
    env, local, remote, stages = archive_scope_case
    log_path = env.base_path / "selection-undertaker.log"
    scheduler = scope_scheduler(env, source, stages, log_path)
    local_before = tree_snapshot(local)
    remote_before = tree_snapshot(remote)

    scheduler._fire(scheduler._schedules[0])

    log = log_path.read_text()
    assert "status=success" in log and "archived=0" in log, log
    local_after = tree_snapshot(local)
    local_after.pop("index.md", None)  # Successful runs regenerate the local index.
    assert local_after == local_before
    assert tree_snapshot(remote) == remote_before


@pytest.mark.parametrize("directory", ["empty", "missing"])
def test_unpopulated_registered_hive_is_known(isolated_bees_env, caplog, directory):
    env = isolated_bees_env
    hive = env.base_path / "bugs"
    if directory == "empty":
        env.create_hive("bugs", "Bugs")
    else:
        env.hives["bugs"] = {"path": str(hive), "display_name": "Bugs"}
    env.write_config()
    evaluator = PipelineEvaluator()

    for name in ("bugs", "Bugs"):
        assert evaluator.execute_query([[f"hive={name}"]]) == set()
    if directory == "missing":
        assert any(
            record.levelname == "WARNING"
            and "Hive directory not found" in record.message
            and str(hive) in record.message
            for record in caplog.records
        )
        assert not hive.exists()
    # The registry also supplies diagnostics even when no ticket was loaded.
    with pytest.raises(ValueError, match="Hive not found") as error:
        evaluator.execute_query([["hive=nosuchhive"]])
    assert "Available" in str(error.value) and "bugs" in str(error.value)


def test_unknown_hive_validated_after_empty_stage(query_hives):
    evaluator = PipelineEvaluator()
    assert evaluator.execute_query([["id=b.absent"]]) == set()

    with pytest.raises(ValueError, match="Hive not found") as error:
        evaluator.execute_query([["id=b.absent"], ["hive=nosuchhive"]])

    assert "Available" in str(error.value)
    assert "bugs" in str(error.value) and "back_end" in str(error.value)
