"""Exact flag spelling across the parser tree and the installed CLI entry point (b.qhp)."""

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from src.cli import BeesArgumentParser, build_parser
from tests.helpers import tree_snapshot


def _parsers():
    parsers = []

    class RecordingParser(BeesArgumentParser):
        def __init__(self, *args, **kwargs):
            self.flag_spellings = set()
            super().__init__(*args, **kwargs)
            parsers.append(self)

        def add_argument(self, *args, **kwargs):
            self.flag_spellings.update(flag for flag in args if flag.startswith("--"))
            return super().add_argument(*args, **kwargs)

        def add_mutually_exclusive_group(self, **kwargs):
            group = super().add_mutually_exclusive_group(**kwargs)
            original_add = group.add_argument

            def add_argument(*args, **kwargs):
                self.flag_spellings.update(flag for flag in args if flag.startswith("--"))
                return original_add(*args, **kwargs)

            group.add_argument = add_argument
            return group

        def error(self, message):
            raise AssertionError(message)

    with patch("src.cli.BeesArgumentParser", RecordingParser):
        build_parser()
    return [pytest.param(parser, id=parser.prog) for parser in parsers]


@pytest.mark.parametrize("parser", _parsers())
def test_every_parser_rejects_flag_prefixes(parser):
    """Every prefix stays unknown and leaves a valid baseline namespace unchanged."""
    assert parser.allow_abbrev is False
    baselines = {
        "create-ticket": ["--ticket-type", "bee", "--title", "Test", "--hive", "test"],
        "show-ticket": ["--ids", "b.abc"],
        "update-ticket": ["--ids", "b.abc"],
        "delete-ticket": ["--ids", "b.abc"],
        "append-ticket-body": ["--ids", "b.abc", "--chunk", "text"],
        "edit-ticket-body": ["--ids", "b.abc", "--old", "text", "--new", "replacement"],
        "set-types": ["--scope", "global"],
        "set-status-values": ["--scope", "global"],
        "add-named-query": ["--query-name", "test", "--query-yaml", "{stages: [[type=bee]]}"],
        "execute-named-query": ["--query-name", "test"],
        "execute-freeform-query": ["--query-yaml", "{stages: [[type=bee]]}"],
        "delete-named-query": ["--query-name", "test"],
        "colonize-hive": ["--path", "/unused"],
        "abandon-hive": ["--hive", "test"],
        "rename-hive": ["--old-name", "test", "--new-name", "renamed"],
        "sanitize-hive": ["--hive", "test"],
        "move-bee": ["--ids", "b.abc", "--hive", "test"],
        "clone": ["--bee-id", "b.abc"],
        "undertaker": ["--hive", "test"],
        "set-resolver": ["--name", "test"],
    }
    baseline_args = baselines.get(parser.prog.removeprefix("bees "), [])
    baseline, unknown = parser.parse_known_args(baseline_args)
    assert unknown == []
    flags = parser.flag_spellings
    prefixes = {
        flag[:length]
        for flag in flags if flag.startswith("--")
        for length in range(3, len(flag))
        if flag[:length] not in flags
    }
    for prefix in prefixes:
        for spelling in (prefix, prefix + "=value"):
            parsed, unknown = parser.parse_known_args([*baseline_args, spelling])
            assert unknown == [spelling]
            assert parsed == baseline


@pytest.fixture
def spelling_cli(isolated_bees_env):
    """Run this checkout's console script against two tickets and an explicit scratch config."""
    env = isolated_bees_env
    hive = env.create_hive("test", "Test")
    env.write_config()
    env.create_ticket(hive, "b.abc", "bee", "Alpha", body="T")
    env.create_ticket(hive, "b.def", "bee", "Beta", body="T")
    config = str(env.global_bees_dir / "config.json")

    def run(*args):
        args = [arg.replace("{config}", config) for arg in args]
        if args[0] not in ("--vers", "--version", "-V", "-h"):
            args += ["--config", config]
        return subprocess.run(
            [str(Path(sys.executable).with_name("bees")), *args],
            cwd=env.base_path, capture_output=True, text=True, timeout=15,
        )

    return env.base_path, run


@pytest.mark.parametrize("args", [
    pytest.param(["append-ticket-body", "--id", "b.abc", "--chunk", "z"], id="append-id"),
    pytest.param(["append-ticket-body", "--id", "b.abc", "--ids", "b.def", "--chunk", "P"], id="id-then-ids"),
    pytest.param(["append-ticket-body", "--ids", "b.abc", "--id", "b.def", "--chunk", "Q"], id="ids-then-id"),
    pytest.param(["append-ticket-body", "--ids", "b.abc", "--ticket-id", "b.def", "--chunk", "R"], id="two-aliases"),
    pytest.param(["show-ticket", "--id", "b.abc", "--ids", "b.def"], id="show-id-and-ids"),
    pytest.param(["show-ticket", "--id", "b.abc"], id="show-id"),
    pytest.param(["show-ticket", "--i=b.abc"], id="show-prefix-equals"),
    pytest.param(["append-ticket-body", "--ticket", "b.abc", "--chunk", "T"], id="append-ticket"),
    pytest.param(["edit-ticket-body", "--id", "b.abc", "--old", "T", "--new", "U"], id="edit-id"),
    pytest.param(["update-ticket", "--ids", "b.abc", "--stat", "done", "--add", '["x"]'], id="update-stat-add"),
    pytest.param(["create-ticket", "--ticket-t", "bee", "--tit", "gamma", "--hiv", "test"], id="create-prefixes"),
    pytest.param(["execute-freeform-query", "--q", "{stages: [[type=bee]]}"], id="query-prefix"),
    pytest.param(["list-hives", "--conf", "{config}"], id="config-prefix"),
    pytest.param(["delete-ticket", "--i", "b.abc"], id="delete-prefix"),
    pytest.param(["--vers"], id="version-prefix"),
    pytest.param(["show-tick", "--ids", "b.abc"], id="command-prefix"),
    pytest.param(["create-ticket", "--t", "bee", "--title", "gamma", "--hive", "test"], id="ambiguous-prefix"),
])
def test_cli_rejects_prefixes_without_writing(spelling_cli, args):
    root, run = spelling_cli
    before = tree_snapshot(root)
    result = run(*args)
    after = tree_snapshot(root)
    assert after == before
    assert result.returncode == 2, result.stdout
    assert result.stderr == ""
    error = json.loads(result.stdout)
    assert error["status"] == "error"
    assert error["error_type"] == "usage_error"
    if args[0] in ("--vers", "list-hives") or ("--id" in args and "--ids" in args):
        assert "unrecognized arguments:" in error["message"]


@pytest.mark.parametrize("selector", ["--ids", "--ticket-id"])
@pytest.mark.parametrize("equals", [False, True], ids=["separate-value", "equals-value"])
def test_cli_full_flags_and_aliases_still_write(spelling_cli, selector, equals):
    _, run = spelling_cli
    flag = lambda name, value: [f"{name}={value}"] if equals else [name, value]  # noqa: E731
    for command, options in [
        ("append-ticket-body", flag("--chunk", "Z")),
        ("edit-ticket-body", [*flag("--old", "Z"), *flag("--new", "U")]),
    ]:
        result = run(command, *flag(selector, "b.abc"), *options)
        assert result.returncode == 0, result.stdout
        assert result.stderr == ""
        assert json.loads(result.stdout)["status"] == "success"
    result = run("show-ticket", *flag("--ids", "b.abc"))
    assert result.returncode == 0, result.stdout
    assert result.stderr == ""
    assert json.loads(result.stdout)["tickets"][0]["body"] == "TU"


@pytest.mark.parametrize("flag", ["-h", "-V", "--version"])
def test_cli_short_flags_and_version_still_work(spelling_cli, flag):
    root, run = spelling_cli
    before = tree_snapshot(root)
    result = run(flag)
    assert result.returncode == 0, result.stdout
    assert result.stderr == ""
    assert tree_snapshot(root) == before
    if flag == "-h":
        assert "usage: bees" in result.stdout
    else:
        assert json.loads(result.stdout)["status"] == "success"
