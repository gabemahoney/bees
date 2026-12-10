"""Direct unit tests for the ``_read_body_file_arg`` CLI helper.

Covers Epic 1 / Task 1 of the ``--body-file`` / ``--chunk-file`` feature
(Bee ``b.jsz``). The helper reads body text for a CLI flag from either a
real file path or, when ``path == "-"``, ``sys.stdin``. On UTF-8 decode
errors and I/O errors it writes a single-line ``Error:`` message to
stderr and exits non-zero; on success it returns the decoded contents.

These tests exercise the helper in isolation using ``tmp_path`` for real
files and ``monkeypatch.setattr("sys.stdin", ...)`` for the stdin path
— no mocking of ``open``, ``Path.read_text``, or ``sys.stdin`` at the
module level. They mirror the ``_reject_oversized_body_cli`` unit-test
pattern in ``tests/test_cli_append_ticket_body.py``.
"""

import io
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.helpers import write_ticket_file


@pytest.mark.parametrize("encoding", [None, "utf-8:ignore", "latin-1:ignore"],
                         ids=["default", "utf8-ignore", "latin1-ignore"])
@pytest.mark.parametrize("args,flag,payload", [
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
    assert flag.encode() in result.stderr
    assert b"could not decode stdin as UTF-8" in result.stderr
    assert b"Traceback" not in result.stderr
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
# Error paths (parametrized: same SystemExit + stderr-substring shape)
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
def test_read_body_file_arg_error_paths_exit_nonzero(setup, arg_name, tmp_path, capsys):
    from src.cli import _read_body_file_arg

    path, expected_substrs = setup(tmp_path)

    with pytest.raises(SystemExit) as excinfo:
        _read_body_file_arg(arg_name, path)

    assert excinfo.value.code != 0
    err = capsys.readouterr().err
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

    with pytest.raises(SystemExit) as excinfo:
        _read_body_file_arg("--body-file", "-")

    assert excinfo.value.code != 0
    err = capsys.readouterr().err
    assert "--body-file" in err
    assert "could not decode" in err
    assert "stdin" in err
    assert "UTF-8" in err
