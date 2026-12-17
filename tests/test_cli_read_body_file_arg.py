"""CLI body-text file reads: literal UTF-8 and JSON failures without writes.

Exercise all five command/flag combinations through the real CLI subprocess,
including strict stdin decoding regardless of its configured encoding. Inject
stdin OSError in-process through main(); test helper return/raise behavior too.
"""

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.helpers import run_cli_capture_both, tree_snapshot, write_ticket_file


@pytest.mark.parametrize("encoding", [None, "utf-8:ignore", "latin-1:ignore"],
                         ids=["default", "utf8-ignore", "latin1-ignore"])
@pytest.mark.parametrize("args,flag,payload", [
    pytest.param(["create-ticket", "--ticket-type", "bee", "--title", "No write",
                  "--hive", "test_hive", "--body-file", "-"],
                 "--body-file", b"changed\xff", id="create"),
    pytest.param(["edit-ticket-body", "--ticket-id", "b.abc", "--old-file", "-", "--new", "changed"],
                 "--old-file", b"original\xff", id="edit-old"),
    pytest.param(["edit-ticket-body", "--ticket-id", "b.abc", "--old", "original", "--new-file", "-"],
                 "--new-file", b"changed\xff", id="edit-new"),
    pytest.param(["update-ticket", "--ids", "b.abc", "--body-file", "-"],
                 "--body-file", b"changed\xff", id="update"),
    pytest.param(["append-ticket-body", "--ticket-id", "b.abc", "--chunk-file", "-"],
                 "--chunk-file", b"changed\xff", id="append"),
])
def test_raw_stdin_rejects_invalid_utf8(make_hive, mock_global_bees_dir, args, flag, payload, encoding):
    path = write_ticket_file(make_hive(), "b.abc", body="original")
    before = path.read_bytes(), path.stat().st_mtime_ns
    env = os.environ.copy()
    env.pop("PYTHONIOENCODING", None)
    if encoding is not None:
        env["PYTHONIOENCODING"] = encoding
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    result = subprocess.run(
        [sys.executable, "-m", "src.cli", *args,
         "--test-config", str(mock_global_bees_dir / "config.json")],
        input=payload, capture_output=True, env=env, timeout=30,
    )
    assert result.returncode == 1
    error = json.loads(result.stdout)
    assert error["status"] == "error"
    assert error["error_type"] == "invalid_argument"
    assert flag in error["message"]
    assert "could not decode stdin as UTF-8" in error["message"]
    assert result.stderr == b""
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before

# ---------------------------------------------------------------------------
# Happy paths
# ---------------------------------------------------------------------------


def test_read_body_file_arg_returns_utf8_file_contents(tmp_path, capsys):
    from src.cli import _read_body_file_arg

    # Non-ASCII codepoint to confirm UTF-8 decoding (not latin-1 fallback).
    body = "hello ☃ world"  # snowman
    path = tmp_path / "body.txt"
    path.write_text(body, encoding="utf-8")

    result = _read_body_file_arg("--body-file", str(path))

    assert result == body
    assert capsys.readouterr().err == ""


def test_read_body_file_arg_reads_stdin_when_path_is_dash(monkeypatch, capsys):
    from src.cli import _read_body_file_arg

    body = "stdin body é"  # latin small e with acute
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(body.encode("utf-8")), encoding="latin-1"))

    result = _read_body_file_arg("--body-file", "-")

    assert result == body
    assert capsys.readouterr().err == ""


def test_read_body_file_arg_returns_empty_string_for_empty_file(tmp_path, capsys):
    from src.cli import _read_body_file_arg

    path = tmp_path / "empty.txt"
    path.write_bytes(b"")

    result = _read_body_file_arg("--body-file", str(path))

    assert result == ""
    assert capsys.readouterr().err == ""


# ---------------------------------------------------------------------------
# Error paths
# ---------------------------------------------------------------------------


def _setup_missing_file(tmp_path):
    return str(tmp_path / "does_not_exist.txt"), ["file not found"]


def _setup_decode_error(tmp_path):
    path = tmp_path / "bad_utf8.bin"
    # 0xff is never a valid UTF-8 start byte.
    path.write_bytes(b"\xff\xfe\xfd")
    return str(path), ["could not decode", "UTF-8"]


def _setup_directory_as_path(tmp_path):
    # Reading a directory raises OSError (IsADirectoryError on POSIX),
    # which the helper handles via its OSError branch. Preferred over
    # chmod 000 since it works under root and on macOS/Linux CI alike.
    return str(tmp_path), ["could not read"]


@pytest.mark.parametrize(
    "setup,arg_name",
    [
        pytest.param(_setup_missing_file, "--body-file", id="missing_file"),
        pytest.param(_setup_decode_error, "--chunk-file", id="utf8_decode_error"),
        pytest.param(_setup_directory_as_path, "--body-file", id="directory_as_path"),
    ],
)
def test_read_body_file_arg_error_paths_raise_value_error(setup, arg_name, tmp_path, capsys):
    from src.cli import _read_body_file_arg

    path, expected_substrs = setup(tmp_path)

    with pytest.raises(ValueError) as excinfo:
        _read_body_file_arg(arg_name, path)

    assert capsys.readouterr() == ("", "")
    err = str(excinfo.value)
    assert arg_name in err
    assert path in err
    for substr in expected_substrs:
        assert substr in err


@pytest.mark.parametrize("encoding,errors", [("utf-8", "surrogateescape"), ("utf-8", "ignore"),
                                            ("latin-1", "strict")])
def test_read_body_file_arg_stdin_utf8_decode_error(monkeypatch, capsys, encoding, errors):
    # Real stdin may use surrogateescape, ignore or a non-UTF-8 encoding.
    # The helper must decode its raw bytes independently of that policy.
    from src.cli import _read_body_file_arg

    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(b"\xff"), encoding=encoding, errors=errors))

    with pytest.raises(ValueError) as excinfo:
        _read_body_file_arg("--body-file", "-")

    assert capsys.readouterr() == ("", "")
    err = str(excinfo.value)
    assert "--body-file" in err
    assert "could not decode" in err
    assert "stdin" in err
    assert "UTF-8" in err


FILE_COMMANDS = [
    pytest.param(["create-ticket", "--ticket-type", "bee", "--title", "No write", "--hive", "test_hive"],
                 "--body-file", id="create"),
    pytest.param(["update-ticket", "--ids", "b.abc"], "--body-file", id="update"),
    pytest.param(["append-ticket-body", "--ticket-id", "b.abc"], "--chunk-file", id="append"),
    pytest.param(["edit-ticket-body", "--ticket-id", "b.abc", "--new", "changed"],
                 "--old-file", id="edit-old"),
    pytest.param(["edit-ticket-body", "--ticket-id", "b.abc", "--old", "original"],
                 "--new-file", id="edit-new"),
]


@pytest.mark.parametrize("argv,flag", FILE_COMMANDS)
@pytest.mark.parametrize("failure,reason", [
    ("missing", "file not found"), ("directory", "could not read"),
    ("permission", "Permission denied"), ("decode", "could not decode"),
    ("stdin-decode", "could not decode stdin as UTF-8"),
])
def test_file_read_failure_json_subprocess(make_hive, mock_global_bees_dir, tmp_path,
                                          argv, flag, failure, reason):
    hive = make_hive()
    ticket = write_ticket_file(hive, "b.abc", body="original")
    source = tmp_path / "input.txt"
    if failure == "directory":
        source.mkdir()
    elif failure in ("permission", "decode"):
        source.write_bytes(b"private file contents\xff")
    if failure == "permission":
        if os.geteuid() == 0:
            pytest.skip("root bypasses file read permissions")
        source.chmod(0)
    path = "-" if failure == "stdin-decode" else str(source)
    before, mtime = tree_snapshot(hive), ticket.stat().st_mtime_ns
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    try:
        result = subprocess.run(
            [sys.executable, "-m", "src.cli", *argv, flag, path,
             "--test-config", str(mock_global_bees_dir / "config.json")],
            input=b"private stdin contents\xff", capture_output=True, env=env, timeout=30,
        )
    finally:
        if failure == "permission":
            source.chmod(0o600)
    assert result.returncode == 1
    assert result.stderr == b""
    error = json.loads(result.stdout)  # rejects extra JSON objects or tracebacks
    assert error["status"] == "error"
    assert error["error_type"] == "invalid_argument"
    assert error["message"].startswith(f"{flag} ")
    assert reason in error["message"]
    assert ("stdin" if path == "-" else path) in error["message"]
    assert b"private file contents" not in result.stdout
    assert b"private stdin contents" not in result.stdout
    assert tree_snapshot(hive) == before
    assert ticket.stat().st_mtime_ns == mtime


@pytest.mark.parametrize("argv,flag", FILE_COMMANDS)
def test_stdin_oserror_json(make_hive, monkeypatch, capsys, argv, flag):
    hive = make_hive()
    ticket = write_ticket_file(hive, "b.abc", body="original")
    before, mtime = tree_snapshot(hive), ticket.stat().st_mtime_ns

    class BrokenStdin(io.BytesIO):
        def read(self, *args):
            raise OSError("injected stdin failure")

    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(BrokenStdin()))
    stdout, stderr, code = run_cli_capture_both([*argv, flag, "-"], capsys)
    assert code == 1
    assert stderr == ""
    assert json.loads(stdout) == {
        "status": "error", "error_type": "invalid_argument",
        "message": f"{flag} could not read stdin (-): injected stdin failure",
    }
    assert tree_snapshot(hive) == before
    assert ticket.stat().st_mtime_ns == mtime
