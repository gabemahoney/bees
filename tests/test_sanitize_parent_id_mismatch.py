"""b.gww: sanitize reports contradictory parents without damaging ID-based CLI lookup.

Scope: real temporary git hives, private --config, hand-edited parent fields,
two sanitize passes, and the MCP sanitize adapter using the same core.
Linter validator-level coverage belongs in test_linter*.py.
"""

import asyncio
import json
import subprocess
from types import SimpleNamespace

import pytest
import yaml
from fastmcp import Client

import src.config
from src.mcp_server import mcp
from src.paths import compute_ticket_path
from tests.helpers import tree_snapshot

pytestmark = [pytest.mark.needs_real_config, pytest.mark.needs_real_git_check, pytest.mark.no_repo_context]


@pytest.fixture
def private_hive(tmp_path, monkeypatch, cli_runner):
    """Create through the checkout's CLI in a real git repo; every command gets a private config."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(src.config, "_CONFIG_PATH_OVERRIDE", None)
    monkeypatch.setattr(src.config, "_GLOBAL_CONFIG_OVERRIDE", None)
    config = tmp_path / "config.json"
    hive = repo / "hone"

    def run(*argv):
        stdout, code = cli_runner([*argv, "--config", str(config)])
        return json.loads(stdout), code

    def success(*argv):
        result, code = run(*argv)
        assert code == 0, result
        assert result["status"] == "success", result
        return result

    success("colonize-hive", "--name", "hone", "--path", str(hive),
            "--child-tiers", '{"t1": ["Task", "Tasks"]}')

    def create(ticket_type, title, parent=None):
        argv = ["create-ticket", "--ticket-type", ticket_type, "--title", title, "--hive", "hone"]
        if parent is not None:
            argv.extend(["--parent", parent])
        return success(*argv)["ticket_id"]

    return SimpleNamespace(path=hive, config_path=config, run=run, success=success, create=create)


@pytest.mark.parametrize(
    "case,via",
    [
        pytest.param("bee_parent", "cli", id="a-bee-with-parent-cli"),
        pytest.param("other_bee", "cli", id="b-child-with-other-bee-parent-cli"),
        pytest.param("same_tier", "cli", id="c-child-with-same-tier-parent-cli"),
        pytest.param("damaged", "cli", id="already-moved-off-id-path-cli"),
        pytest.param("other_bee", "mcp", id="child-with-other-bee-parent-mcp"),
        pytest.param("null_parent", "cli", id="child-with-null-parent-cli"),
        pytest.param("missing_parent_cleanup", "cli", id="missing-parent-with-dangling-cleanup-cli"),
        pytest.param("encoded_parent_missing", "cli", id="encoded-parent-absent-with-dangling-cleanup-cli"),
    ],
)
def test_sanitize_reports_invalid_parent_on_both_runs(private_hive, case, via):
    """Neither run reparents a corrupt ticket; diagnostics persist and readable tickets stay readable."""
    env = private_hive
    original_parent = env.create("bee", "original parent")
    other_bee = env.create("bee", "other bee")
    ids = [original_parent, other_bee]
    if case == "bee_parent":
        target, encoded_parent, edited_parent = original_parent, None, other_bee
        expected_errors = {"bee_has_parent"}
    else:
        target = env.create("t1", "existing child", original_parent)
        ids.append(target)
        encoded_parent, edited_parent = original_parent, other_bee
        expected_errors = {"parent_id_mismatch"}
        if case == "null_parent":
            edited_parent = None
        if case == "missing_parent_cleanup":
            edited_parent = next(parent for parent in ("b.zzz", "b.yyy", "b.xxx") if parent not in ids)
            missing = env.success("show-ticket", "--ids", edited_parent)
            assert missing["not_found"] == [edited_parent] and missing["tickets"] == []
        if case == "encoded_parent_missing":
            edited_parent = encoded_parent
            expected_errors = {"dangling_parent"}
            # Remove only the bee file: its correctly placed child must stay readable by ID.
            compute_ticket_path(original_parent, env.path).unlink()
            ids.remove(original_parent)
            missing = env.success("show-ticket", "--ids", original_parent)
            assert missing["not_found"] == [original_parent] and missing["tickets"] == []
        if case in {"missing_parent_cleanup", "encoded_parent_missing"}:
            config = json.loads(env.config_path.read_text())
            config["auto_fix_dangling_refs"] = True
            env.config_path.write_text(json.dumps(config))
        if case == "same_tier":
            edited_parent = env.create("t1", "other child", other_bee)
            ids.append(edited_parent)
            expected_errors.add("invalid_tier_parent")

    # Check every ID before the hand edit, then change only the frontmatter parent line.
    env.success("show-ticket", "--ids", *ids)
    id_path = compute_ticket_path(target, env.path)
    lines = id_path.read_text().splitlines(keepends=True)
    end = lines.index("---\n", 1)
    parent_line = next((i for i in range(1, end) if lines[i].startswith("parent:")), None)
    parent_yaml = "null" if edited_parent is None else edited_parent
    if parent_line is None:
        lines.insert(1, f"parent: {parent_yaml}\n")
    else:
        lines[parent_line] = f"parent: {parent_yaml}\n"
    id_path.write_text("".join(lines))
    stored_path = id_path
    if case == "damaged":
        # Reproduce a hive already damaged by an earlier sanitize, without relying on that bug.
        destination = compute_ticket_path(other_bee, env.path).parent / target
        id_path.parent.rename(destination)
        stored_path = destination / id_path.name

    before = tree_snapshot(env.path)
    observations = []

    async def sanitize_over_mcp():
        async with Client(mcp) as client:
            response = await client.call_tool(
                "sanitize_hive", {"hive": "hone", "repo_root": str(env.path.parent)}, raise_on_error=False
            )
        return response.data

    # Collect both passes before assertions so even an unfixed run demonstrates the false-clean second pass.
    for _ in range(2):
        if via == "cli":
            result, code = env.run("sanitize-hive", "--hive", "hone")
        else:
            result, code = asyncio.run(sanitize_over_mcp()), None
        shown, show_code = env.run("show-ticket", "--ids", *ids)
        observations.append((result, code, shown, show_code, tree_snapshot(env.path)))

    diagnostics = [
        {"result": result, "exit_code": code, "not_found": shown.get("not_found")}
        for result, code, shown, _, _ in observations
    ]
    for result, code, shown, show_code, after in observations:
        errors = result["errors_remaining"]
        target_errors = {e["error_type"]: e for e in errors if e["ticket_id"] == target}
        assert expected_errors <= target_errors.keys(), diagnostics
        assert result["status"] == "error", result
        if via == "cli":
            assert code == 1, result
        assert result["is_corrupt"] is True
        assert "already clean" not in result["message"].lower()
        assert not {"clear_dangling_parent", "move_directory", "add_child"} & {
            f["fix_type"] for f in result["fixes_applied"]
        }, result
        assert after == before
        if "parent_id_mismatch" in expected_errors:
            message = target_errors["parent_id_mismatch"]["message"]
            assert all(value in message for value in (target, encoded_parent)), message
            assert f"parent: {encoded_parent}" in message, message
            if edited_parent is None:
                assert any(value in message.lower() for value in ("null", "none")), message
            else:
                assert edited_parent in message, message
            if case == "damaged":
                assert stored_path != id_path
                assert all(str(path) in message for path in (stored_path, id_path)), message
                assert "off its id path" in message.lower(), message
        elif case == "encoded_parent_missing":
            message = target_errors["dangling_parent"]["message"]
            assert target in message and encoded_parent in message, message
        if case != "damaged":
            assert show_code == 0, shown
            assert shown["status"] == "success", shown
            assert shown["not_found"] == [] and shown["errors"] == [], shown
            tickets = {t["ticket_id"]: t for t in shown["tickets"]}
            assert set(tickets) == set(ids)
            assert tickets[target]["parent"] == edited_parent
            if edited_parent in tickets:
                assert target not in (tickets[edited_parent]["children"] or [])

    # Read directly, including the already-damaged case where ID lookup cannot find the file.
    frontmatter = yaml.safe_load(stored_path.read_text().split("---", 2)[1])
    assert frontmatter["parent"] == edited_parent
