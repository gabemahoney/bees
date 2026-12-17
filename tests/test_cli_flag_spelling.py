"""Exact flag spelling and single occurrences across the CLI parser tree (b.qhp, b.3sk)."""

import argparse
import itertools
import json
import os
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
            self.option_actions = []
            self.required_groups = []
            super().__init__(*args, **kwargs)
            parsers.append(self)

        def add_argument(self, *args, **kwargs):
            self.flag_spellings.update(flag for flag in args if flag.startswith("--"))
            action = super().add_argument(*args, **kwargs)
            self.option_actions.append(action)
            return action

        def add_mutually_exclusive_group(self, **kwargs):
            group = super().add_mutually_exclusive_group(**kwargs)
            original_add = group.add_argument
            actions = []
            if kwargs.get("required"):
                self.required_groups.append(actions)

            def add_argument(*args, **kwargs):
                self.flag_spellings.update(flag for flag in args if flag.startswith("--"))
                action = original_add(*args, **kwargs)
                self.option_actions.append(action)
                actions.append(action)
                return action

            group.add_argument = add_argument
            return group

    with patch("src.cli.BeesArgumentParser", RecordingParser):
        build_parser()
    return parsers


@pytest.mark.parametrize("parser", _parsers(), ids=lambda parser: parser.prog)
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
    env.create_hive("other", "Other")
    env.write_config()
    env.create_ticket(hive, "b.abc", "bee", "Alpha", body="T")
    env.create_ticket(hive, "b.def", "bee", "Beta", body="T")
    config = str(env.global_bees_dir / "config.json")
    for name, content in (("first.txt", "F1"), ("second.txt", "F2")):
        (env.base_path / name).write_text(content)

    def run(*args, add_config=True):
        args = [arg.replace("{config}", config).replace("{root}", str(env.base_path)) for arg in args]
        if add_config and args[0] not in ("--vers", "--version", "-V", "-h"):
            args += ["--config", config]
        return subprocess.run(
            [str(Path(sys.executable).with_name("bees")), *args],
            cwd=env.base_path, capture_output=True, text=True, timeout=15,
            env={**os.environ, "HOME": str(env.base_path), "USERPROFILE": str(env.base_path)},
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


def _option_args(action, equals=False):
    """Valid parser-level input, without invoking handlers or inspecting argparse internals."""
    flag = action.option_strings[0]
    if action.nargs == 0:
        return [flag]
    value = {"child_tiers": "{}", "status_values": "[]"}.get(action.dest, "value")
    if action.choices is not None:
        value = next(iter(action.choices))
    elif action.type in (int, float):
        value = "123"
    if equals:
        return [f"{flag}={value}"]
    return [flag, value, value] if action.nargs == "+" else [flag, value]


def _repeat_cases():
    for parser in _parsers():
        for action in parser.option_actions:
            if action.option_strings and not {"-h", "-V"}.intersection(action.option_strings):
                yield pytest.param(parser, action, id=f"{parser.prog}:{action.option_strings[0]}")


def _assert_usage_error(stdout, stderr, code, flag):
    assert code == 2, stdout
    assert stderr == ""
    error = json.loads(stdout)
    assert error["status"] == "error"
    assert error["error_type"] == "usage_error"
    assert flag in error["message"]


@pytest.mark.parametrize("parser,action", _repeat_cases())
def test_every_option_rejects_repeats(parser, action, capsys):
    required = [a for a in parser.option_actions if a.required and a is not action]
    for group in parser.required_groups:
        if action not in group:
            required.append(group[0])
    baseline = [arg for a in required for arg in _option_args(a)]
    forms = [_option_args(action, equals=False)]
    if action.nargs != 0:
        forms.append(_option_args(action, equals=True))
    if action.nargs == "?":
        forms.append([action.option_strings[0]])
    for first, second in itertools.product(forms, repeat=2):
        parser.parse_args([*baseline, *first])
        assert capsys.readouterr() == ("", "")
        with pytest.raises(SystemExit) as exc:
            parser.parse_args([*baseline, *first, *second])
        captured = capsys.readouterr()
        _assert_usage_error(captured.out, captured.err, exc.value.code, action.option_strings[0])


@pytest.mark.parametrize("parser", _parsers(), ids=lambda parser: parser.prog)
def test_repeated_help_still_exits_on_first_occurrence(parser, capsys):
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["-h", "--help"])
    captured = capsys.readouterr()
    assert exc.value.code == 0
    assert "usage:" in captured.out
    assert captured.err == ""


@pytest.mark.parametrize("method", ["parse_args", "parse_known_args"])
def test_occurrences_reset_between_parse_calls(method, capsys):
    parser = BeesArgumentParser()
    parser.add_argument("--flag", "-f", default="same")
    parse = getattr(parser, method)
    namespace = argparse.Namespace(flag="same")
    for _ in range(2):
        parse(["--flag", "same"], namespace)
        assert vars(namespace) == {"flag": "same"}
        with pytest.raises(SystemExit) as exc:
            parse(["--flag=same", "-f", "same"], namespace)
        captured = capsys.readouterr()
        _assert_usage_error(captured.out, captured.err, exc.value.code, "-f")
    parse(["--flag=--flag"], namespace)
    assert vars(namespace) == {"flag": "--flag"}


@pytest.mark.parametrize("flag,nargs", [("--config", None), ("--test-config", "?")])
def test_repeats_across_subparser_namespaces(flag, nargs, capsys):
    parser = BeesArgumentParser()
    parser.add_argument(flag, nargs=nargs)
    child = parser.add_subparsers(parser_class=BeesArgumentParser).add_parser("child")
    child.add_argument(flag, nargs=nargs)
    with pytest.raises(SystemExit) as exc:
        parser.parse_args([flag, "first", "child", f"{flag}=second"])
    captured = capsys.readouterr()
    _assert_usage_error(captured.out, captured.err, exc.value.code, flag)
    parser.parse_args(["child", flag, "single"])


def test_distinct_options_sharing_destination_are_not_repeats():
    parser = BeesArgumentParser()
    parser.add_argument("--one", dest="shared")
    child = parser.add_subparsers(parser_class=BeesArgumentParser).add_parser("child")
    child.add_argument_group("options").add_argument("--two", dest="shared")
    assert vars(parser.parse_args(["--one=A", "child", "--two=B"])) == {"shared": "B"}


def test_named_group_rejects_repeated_option(capsys):
    parser = BeesArgumentParser()
    parser.add_argument_group("options").add_argument("--flag")
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["--flag=A", "--flag=B"])
    captured = capsys.readouterr()
    _assert_usage_error(captured.out, captured.err, exc.value.code, "--flag")


def test_option_action_without_parse_scope_fails_closed():
    parser = BeesArgumentParser()
    action = parser.add_argument("--flag")
    namespace = argparse.Namespace()
    with pytest.raises(RuntimeError):
        action(parser, namespace, "value", "--flag")
    assert vars(namespace) == {}


@pytest.mark.parametrize("args,flag", [
    (["append-ticket-body", "--ids", "b.abc", "--ids", "b.def", "--chunk", "Z"], "--ids"),
    (["append-ticket-body", "--ticket-id", "b.abc", "--ticket-id=b.def", "--chunk", "Z"], "--ticket-id"),
    (["append-ticket-body", "--ids", "b.abc", "--chunk", "X", "--chunk=Y"], "--chunk"),
    (["append-ticket-body", "--ids", "b.abc", "--chunk-file", "{root}/first.txt",
      "--chunk-file={root}/second.txt"], "--chunk-file"),
    (["append-ticket-body", "--ids", "b.abc", "--chunk", "Z", "--hive", "other", "--hive=test"], "--hive"),
    (["edit-ticket-body", "--ids", "b.abc", "--ids=b.def", "--old", "T", "--new", "U"], "--ids"),
    (["edit-ticket-body", "--ids", "b.abc", "--old", "missing", "--old=T", "--new", "U"], "--old"),
    (["edit-ticket-body", "--ids", "b.abc", "--old", "T", "--new", "U", "--new=V"], "--new"),
    (["edit-ticket-body", "--ids", "b.abc", "--old", "T", "--new", "U",
      "--replace-all", "--replace-all"], "--replace-all"),
    (["show-ticket", "--ids", "b.abc", "--ids=b.def"], "--ids"),
    (["show-ticket", "--ids", "b.abc", "--match", "T", "--match=T"], "--match"),
    (["update-ticket", "--ids", "b.abc", "--ids=b.def", "--status", "done"], "--ids"),
    (["update-ticket", "--ids", "b.abc", "--status", "open", "--status=done"], "--status"),
    (["update-ticket", "--ids", "b.abc", "--title", "X", "--title=Y"], "--title"),
    (["update-ticket", "--ids", "b.abc", "--add-tags", '["x"]', '--add-tags=["y"]'], "--add-tags"),
    (["update-ticket", "--ids", "b.abc", "--priority", "1", "--priority=-3"], "--priority"),
    (["create-ticket", "--ticket-type", "bee", "--title", "X", "--title=Y", "--hive", "test"], "--title"),
    (["create-ticket", "--ticket-type", "bee", "--title", "X", "--hive", "test", "--hive=other"], "--hive"),
    (["delete-ticket", "--ids", "b.abc", "--ids=b.def"], "--ids"),
    (["move-bee", "--ids", "b.abc", "--ids=b.def", "--hive", "other"], "--ids"),
    (["move-bee", "--ids", "b.abc", "--hive", "other", "--force", "--force"], "--force"),
    (["execute-freeform-query", "--query-yaml", "{stages: [[type=bee]]}",
      "--query-yaml={stages: [[type=bee]]}"], "--query-yaml"),
    (["list-hives", "--config", "{root}/missing.json", "--config={config}"], "--config"),
    (["list-hives", "--config", "{config}", "--config={root}/missing.json"], "--config"),
    (["list-hives", "--test-config", "{}", "--test-config={config}"], "--test-config"),
    (["list-hives", "--test-config", "--test-config"], "--test-config"),
    (["setup", "claude", "cli", "--remove", "--remove"], "--remove"),
    (["serve", "--stdio", "--stdio"], "--stdio"),
], ids=lambda value: " ".join(value) if isinstance(value, list) else value)
def test_cli_repeats_write_nothing(spelling_cli, args, flag):
    root, run = spelling_cli
    before = tree_snapshot(root)
    result = run(*args, add_config=flag not in ("--config", "--test-config"))
    _assert_usage_error(result.stdout, result.stderr, result.returncode, flag)
    assert tree_snapshot(root) == before


def test_repeated_version_still_exits_on_first_occurrence(spelling_cli):
    _, run = spelling_cli
    result = run("-V", "--version", "--version")
    assert result.returncode == 0
    assert result.stderr == ""
    assert json.loads(result.stdout)["status"] == "success"
