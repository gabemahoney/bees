"""b.wpi: unreadable ticket files remain visible and never trigger destructive repairs.

Real files exercise sanitize's core, CLI and MCP tool function, reference preservation,
directory enforcement and standalone (watcher-style) linting. Scan reuse lives in
test_sanitize_hive.py; low-level scanner coverage lives in test_linter.py.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from src.linter import Linter
from src.mcp_hive_ops import _sanitize_hive
from src.mcp_server import sanitize_hive
from src.parser import ParseError
from src.paths import compute_ticket_path
from src.reader import read_ticket
from src.validator import ValidationError
from tests.helpers import tree_snapshot, write_ticket_file


def _break_ticket(root, ticket_id="b.bad", case="yaml"):
    """Return the failed path and reader error, after corrupting a factory-written ticket."""
    path = write_ticket_file(root, ticket_id)
    content = path.read_text()
    if case == "yaml":
        content = content.replace("title: Test Ticket", "title: [unclosed")
    elif case == "nofm":
        content = "No frontmatter here\n"
    elif case == "notitle":
        content = content.replace("title: Test Ticket\n", "")
    else:
        raise AssertionError(case)
    path.write_text(content)
    with pytest.raises((ParseError, ValidationError)) as failure:
        read_ticket(ticket_id, file_path=path)
    return path, str(failure.value)


def _load_failures(result):
    return [error for error in result["errors_remaining"] if error["error_type"] == "ticket_load_failure"]


def _assert_load_failure(result, path, reason):
    failures = _load_failures(result)
    assert len(failures) == 1, result
    error = failures[0]
    assert set(error) == {"ticket_id", "error_type", "severity", "message"}
    assert error["ticket_id"] == path.stem
    assert error["severity"] == "error"
    assert str(path) in error["message"]
    assert reason in error["message"]
    assert result["status"] == "error", result
    assert result["is_corrupt"] is True
    assert result["error_count"] == len(result["errors_remaining"])
    assert "already clean" not in result["message"].lower()


def _assert_protected_reference(error, target_id):
    assert error["severity"] == "error"
    assert target_id in error["message"]
    message = error["message"].lower()
    assert "load" in message and ("could not" in message or "couldn't" in message)
    assert "not cleared" in message


@pytest.mark.parametrize(
    "case,via",
    [
        ("yaml", "core"), ("nofm", "core"), ("notitle", "core"),
        ("yaml", "cli"), ("nofm", "cli"), ("notitle", "cli"),
        ("yaml", "mcp"), ("nofm", "mcp"), ("notitle", "mcp"),
    ],
)
async def test_unloadable_ticket_is_reported_every_run(isolated_bees_env, case, via):
    """A malformed-only hive is never clean; both passes report the actual path/error without writes."""
    env = isolated_bees_env
    hive = env.create_hive("target")
    env.write_config()
    path, reason = _break_ticket(hive, case=case)
    if via == "cli":
        subprocess.run(["git", "init", "-q", str(env.base_path)], check=True, capture_output=True)
    before = tree_snapshot(hive)
    observations = []
    for _ in range(2):
        exit_code = None
        if via == "core":
            result = await _sanitize_hive("target")
        elif via == "mcp":
            result = await sanitize_hive(hive="target")
        else:
            process = subprocess.run(
                [sys.executable, "-m", "src.cli", "sanitize-hive", "--hive", "target",
                 "--config", str(env.global_bees_dir / "config.json")],
                cwd=env.base_path,
                env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
                capture_output=True, text=True, timeout=30,
            )
            result = json.loads(process.stdout)
            exit_code = process.returncode
        observations.append((result, tree_snapshot(hive), exit_code))
    for result, after, exit_code in observations:
        if via == "cli":
            assert exit_code == 1, result
        _assert_load_failure(result, path, reason)
        assert result["fixes_applied"] == []
        assert after == before


@pytest.mark.parametrize(
    "field,cleanup,sibling",
    [
        pytest.param("up_dependencies", True, False, id="up-cleanup-on-own-hive"),
        pytest.param("down_dependencies", False, False, id="down-cleanup-off-own-hive"),
        pytest.param("up_dependencies", False, True, id="up-cleanup-off-sibling-hive"),
        pytest.param("down_dependencies", True, True, id="down-cleanup-on-sibling-hive"),
    ],
)
async def test_unloadable_dependency_is_kept_beside_absent_id(isolated_bees_env, field, cleanup, sibling):
    """Each dependency direction and cleanup setting protects failed IDs in own and sibling hives."""
    env = isolated_bees_env
    hive = env.create_hive("target")
    broken_hive = env.create_hive("sibling") if sibling else hive
    env.write_config()
    config_path = env.global_bees_dir / "config.json"
    config_path.write_text(json.dumps({**json.loads(config_path.read_text()), "auto_fix_dangling_refs": cleanup}))
    broken, reason = _break_ticket(broken_hive)
    broken_bytes = broken.read_bytes()
    healthy = write_ticket_file(hive, "b.okk", **{field: ["b.bad", "b.abs"]})

    result = await _sanitize_hive("target")

    ticket = read_ticket("b.okk", file_path=healthy)
    assert getattr(ticket, field) == (["b.bad"] if cleanup else ["b.bad", "b.abs"]), result
    errors = [error for error in result["errors_remaining"] if error["error_type"] == "dangling_dependency"]
    assert len(errors) == (1 if cleanup else 2), result
    protected = [error for error in errors if "b.bad" in error["message"]]
    assert len(protected) == 1, result
    assert protected[0]["ticket_id"] == "b.okk"
    _assert_protected_reference(protected[0], "b.bad")
    removals = [fix for fix in result["fixes_applied"] if fix["fix_type"] == "remove_dangling_dependency"]
    assert len(removals) == int(cleanup), result
    if cleanup:
        assert "b.abs" in removals[0]["description"]
        assert "b.bad" not in removals[0]["description"]
    if sibling:
        assert _load_failures(result) == [], result
        assert result["status"] == "error"
    else:
        _assert_load_failure(result, broken, reason)
    assert broken.read_bytes() == broken_bytes


@pytest.mark.parametrize(
    "cleanup",
    [pytest.param(False, id="cleanup-off"), pytest.param(True, id="cleanup-on")],
)
async def test_unloadable_parent_keeps_child_at_id_path_twice(isolated_bees_env, cleanup):
    """A correctly placed child retains its parent and path, even with dangling cleanup enabled."""
    env = isolated_bees_env
    hive = env.create_hive("target")
    env.write_config(child_tiers={"t1": ["Task", "Tasks"]})
    config_path = env.global_bees_dir / "config.json"
    config_path.write_text(json.dumps({**json.loads(config_path.read_text()), "auto_fix_dangling_refs": cleanup}))
    broken, reason = _break_ticket(hive)
    child = write_ticket_file(hive / "b.bad", "t1.bad.aa", type="t1", parent="b.bad")
    before = tree_snapshot(hive)
    observations = [(await _sanitize_hive("target"), tree_snapshot(hive)) for _ in range(2)]

    for result, after in observations:
        _assert_load_failure(result, broken, reason)
        errors = [error for error in result["errors_remaining"] if error["error_type"] == "dangling_parent"]
        assert len(errors) == 1, result
        assert errors[0]["ticket_id"] == "t1.bad.aa"
        _assert_protected_reference(errors[0], "b.bad")
        assert result["fixes_applied"] == []
        assert after == before
    assert read_ticket("t1.bad.aa", file_path=child).parent == "b.bad"


async def test_unloadable_duplicate_blocks_parent_and_child_moves(isolated_bees_env):
    """Q3: a readable copy cannot authorize enforcement for a failed ID or its child."""
    env = isolated_bees_env
    hive = env.create_hive("target")
    env.write_config(child_tiers={"t1": ["Task", "Tasks"]})
    broken, reason = _break_ticket(hive / "a" / "deeper")
    write_ticket_file(hive / "z", "b.bad", children=["t1.bad.aa"])
    write_ticket_file(hive / "b.bad", "t1.bad.aa", type="t1", parent="b.bad")
    before = tree_snapshot(hive)

    result = await _sanitize_hive("target")

    _assert_load_failure(result, broken, reason)
    assert result["fixes_applied"] == []
    assert tree_snapshot(hive) == before


async def test_unloadable_ancestor_keeps_grandchild_at_id_path_twice(isolated_bees_env):
    """CR1: a skipped misplaced parent must not pull its healthy child off the child's ID path."""
    env = isolated_bees_env
    hive = env.create_hive("target")
    env.write_config(child_tiers={"t1": ["Task", "Tasks"], "t2": ["Subtask", "Subtasks"]})
    broken, reason = _break_ticket(hive, case="nofm")
    write_ticket_file(hive / "z", "b.bad", children=["t1.bad.aa"])
    write_ticket_file(
        hive / "x", "t1.bad.aa", type="t1", parent="b.bad", children=["t2.bad.aa.bb"],
    )
    grandchild = write_ticket_file(
        hive / "b.bad" / "t1.bad.aa", "t2.bad.aa.bb", type="t2", parent="t1.bad.aa",
    )
    assert grandchild == compute_ticket_path("t2.bad.aa.bb", hive)
    grandchild_bytes = grandchild.read_bytes()
    grandchild_relative = grandchild.relative_to(hive).as_posix()
    before = tree_snapshot(hive)

    # Capture both passes before checking, including the damage an unfixed first pass leaves behind.
    observations = [(await _sanitize_hive("target"), tree_snapshot(hive)) for _ in range(2)]

    for result, after in observations:
        _assert_load_failure(result, broken, reason)
        assert after.get(grandchild_relative) == grandchild_bytes, result
        assert not [
            fix for fix in result["fixes_applied"]
            if fix["ticket_id"] == "t2.bad.aa.bb" and fix["fix_type"] == "move_directory"
        ], result
        assert after == before


async def test_sibling_failure_does_not_make_healthy_target_corrupt(isolated_bees_env):
    """Q1: scanning another hive does not report its unrelated malformed file on the target."""
    env = isolated_bees_env
    hive = env.create_hive("target")
    sibling = env.create_hive("sibling")
    env.write_config()
    write_ticket_file(hive, "b.okk")
    _break_ticket(sibling)
    before = tree_snapshot(sibling)

    result = await _sanitize_hive("target")

    assert result["status"] == "success", result
    assert result["errors_remaining"] == []
    assert result["is_corrupt"] is False
    assert tree_snapshot(sibling) == before


async def test_repair_clears_sanitize_load_failure(isolated_bees_env):
    env = isolated_bees_env
    hive = env.create_hive("target")
    env.write_config()
    broken, reason = _break_ticket(hive)
    before = await _sanitize_hive("target")
    write_ticket_file(hive, "b.bad", title="Repaired ticket with a different length")
    after = await _sanitize_hive("target")

    _assert_load_failure(before, broken, reason)
    assert after["status"] == "success", after
    assert after["errors_remaining"] == []
    assert after["is_corrupt"] is False


def test_standalone_linter_reports_then_forgets_repaired_failure(isolated_bees_env):
    """The watcher's run() form gets fresh failure state on the same Linter instance."""
    env = isolated_bees_env
    hive = env.create_hive("target")
    env.write_config()
    broken, reason = _break_ticket(hive)
    linter = Linter(str(hive), hive_name="target", auto_fix=True)
    before = tree_snapshot(hive)
    reports = [linter.run(), linter.run()]
    assert tree_snapshot(hive) == before
    write_ticket_file(hive, "b.bad", title="Repaired ticket with a different length")
    repaired = linter.run()

    for report in reports:
        errors = report.get_errors(error_type="ticket_load_failure")
        assert len(errors) == 1
        assert errors[0].ticket_id == "b.bad"
        assert errors[0].severity == "error"
        assert str(broken) in errors[0].message and reason in errors[0].message
        assert report.is_corrupt()
    assert repaired.errors == []
    assert not repaired.is_corrupt()
