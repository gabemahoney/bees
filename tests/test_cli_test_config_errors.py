"""Subprocess contracts for --test-config resolution errors before CLI/serve dispatch."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.helpers import tree_snapshot


@pytest.fixture
def config_error_cli(tmp_path):
    """Run the installed worktree CLI with a private HOME and repository."""
    home = tmp_path / "home"
    home.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "--quiet", str(repo)], check=True)

    def run(argv):
        before = tree_snapshot(repo), tree_snapshot(home)
        result = subprocess.run(
            [str(Path(sys.executable).with_name("bees")), *argv],
            cwd=repo,
            env={**os.environ, "HOME": str(home), "USERPROFILE": str(home)},
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert (tree_snapshot(repo), tree_snapshot(home)) == before
        return result

    return run


@pytest.fixture
def config_error_input(tmp_path, request):
    """Build a real resolution failure and its expected diagnostic fragment."""
    case = request.param
    path = tmp_path / "input.json"
    if case == "inline-malformed":
        yield '{bad "PRIVATE_CONFIG_CONTENT"', "value is not valid JSON", None
        return
    if case == "inline-shape":
        yield '{"a": 1, "PRIVATE_CONFIG_CONTENT": true}', "'schema_version' and 'scopes'", None
        return
    if case == "directory":
        path.mkdir()
        reason = "could not read"
    elif case == "missing":
        reason = "file not found"
    else:
        content, reason = {
            "utf8": (b'\xffPRIVATE_CONFIG_CONTENT', "UTF-8"),
            "permission": (b'PRIVATE_CONFIG_CONTENT', "could not read"),
            "bad-json": (b'{PRIVATE_CONFIG_CONTENT', "file contains invalid JSON"),
            "empty": (b'', "file contains invalid JSON"),
            "file-shape": (b'[]', "'schema_version' and 'scopes'"),
        }[case]
        path.write_bytes(content)
        if case == "permission":
            if os.geteuid() == 0:
                pytest.skip("root can read files without permission bits")
            path.chmod(0)
    try:
        yield str(path), reason, path
    finally:
        if case == "permission":
            path.chmod(0o600)


@pytest.mark.parametrize("argv", [
    pytest.param(["list-hives"], id="list-hives"),
    pytest.param(["create-ticket", "--ticket-type", "bee", "--title", "t", "--hive", "h"], id="create-ticket"),
])
@pytest.mark.parametrize("config_error_input", [
    "directory", "utf8", "permission", "missing", "bad-json", "empty",
    "inline-malformed", "file-shape", "inline-shape",
], indirect=True)
def test_non_serve_test_config_errors(config_error_cli, config_error_input, argv):
    value, reason, path = config_error_input
    result = config_error_cli([*argv, "--test-config", value])
    expected_type, expected_code = ("usage_error", 2) if value.startswith("{bad") else ("invalid_argument", 1)
    assert result.stderr == ""
    assert result.returncode == expected_code
    error = json.loads(result.stdout)
    assert set(error) == {"status", "error_type", "message"}
    assert error["status"] == "error"
    assert error["error_type"] == expected_type
    assert "--test-config" in error["message"]
    assert reason in error["message"]
    if path is not None:
        assert str(path) in error["message"]
    assert "Error: " not in error["message"]
    assert "PRIVATE_CONFIG_CONTENT" not in result.stdout
    assert "Traceback" not in result.stdout


@pytest.mark.parametrize("transport", [
    pytest.param(["--stdio"], id="stdio"),
    pytest.param(["--http", "--port", "0"], id="http"),
])
@pytest.mark.parametrize("config_error_input", ["directory", "utf8"], indirect=True)
def test_serve_test_config_read_errors(config_error_cli, config_error_input, transport):
    value, reason, path = config_error_input
    result = config_error_cli(["serve", *transport, "--test-config", value])
    assert result.returncode == 1
    assert result.stdout == ""
    assert len(result.stderr.splitlines()) == 1
    assert "--test-config" in result.stderr
    assert reason in result.stderr
    assert str(path) in result.stderr
    assert "Traceback" not in result.stderr
    assert "PRIVATE_CONFIG_CONTENT" not in result.stderr
