"""
Unit tests for the body_file and chunk_file parameters on MCP tools.

Covers:
- _read_file_content helper: reads UTF-8 files without a size cap (cap applies
  only to inline body/chunk params via JSON Schema maxLength).
- create_ticket body_file parameter
- update_ticket body_file parameter
- append_ticket_body chunk_file parameter
"""

import json

import pytest

from src.constants import BODY_MAX_LENGTH
from src.mcp_server import (
    _read_file_content,
    _show_ticket,
)
from src.mcp_server import (
    append_ticket_body as _append_ticket_body_tool,
)
from src.mcp_server import (
    create_ticket as _create_ticket_tool,
)
from src.mcp_server import (
    update_ticket as _update_ticket_tool,
)
from src.paths import compute_ticket_path
from src.repo_context import repo_root_context
from src.ticket_factory import create_bee
from tests.conftest import write_scoped_config

# In FastMCP 3.x, @mcp.tool() returns the original function unchanged —
# no FunctionTool wrapper, so use the imports directly.
create_ticket = _create_ticket_tool
update_ticket = _update_ticket_tool
append_ticket_body = _append_ticket_body_tool


_HIVE = "backend"


# ---------------------------------------------------------------------------
# Module-level helpers for parametrized error paths
# ---------------------------------------------------------------------------


def _missing_path(tmp_path):
    return str(tmp_path / "nonexistent.txt")


def _bad_utf8_path(tmp_path):
    path = tmp_path / "bad.bin"
    path.write_bytes(b"\xff\xfe\xfd")
    return str(path)


def _directory_path(tmp_path):
    # Reading a directory raises OSError on POSIX.
    return str(tmp_path)


# ---------------------------------------------------------------------------
# Fixture
# ---------------------------------------------------------------------------


@pytest.fixture
def body_file_hive(tmp_path, monkeypatch, mock_global_bees_dir):
    """Single-hive repo for MCP body_file / chunk_file tests."""
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)

    hive_path = tmp_path / _HIVE
    hive_path.mkdir()

    hive_id_dir = hive_path / ".hive"
    hive_id_dir.mkdir()
    (hive_id_dir / "identity.json").write_text(
        json.dumps({
            "normalized_name": _HIVE,
            "display_name": "Backend",
            "created_at": "2026-02-05T00:00:00",
        })
    )

    write_scoped_config(
        mock_global_bees_dir,
        tmp_path,
        {"hives": {_HIVE: {"path": str(hive_path), "display_name": "Backend"}}, "child_tiers": {}},
    )

    with repo_root_context(tmp_path):
        yield hive_path


# ============================================================================
# _read_file_content helper
# ============================================================================


class TestReadFileContent:

    def test_happy_path(self, tmp_path):
        """Reads UTF-8 file and returns decoded content."""
        body = "hello ☃ world"  # non-ASCII to exercise real UTF-8 decode path
        f = tmp_path / "body.txt"
        f.write_text(body, encoding="utf-8")
        assert _read_file_content("body_file", str(f)) == body

    def test_at_cap_succeeds(self, tmp_path):
        """Exactly BODY_MAX_LENGTH chars: accepted and returned unchanged."""
        body = "a" * BODY_MAX_LENGTH
        f = tmp_path / "atcap.txt"
        f.write_text(body, encoding="utf-8")
        assert _read_file_content("body_file", str(f)) == body

    def test_oversized_succeeds(self, tmp_path):
        """BODY_MAX_LENGTH + 1 chars from a file: no cap applies, content returned."""
        content = "a" * (BODY_MAX_LENGTH + 1)
        f = tmp_path / "big.txt"
        f.write_text(content, encoding="utf-8")
        assert _read_file_content("body_file", str(f)) == content

    def test_stdin_rejected(self):
        """path='-' raises ValueError; stdin is not supported in MCP context."""
        with pytest.raises(ValueError, match="does not support stdin"):
            _read_file_content("body_file", "-")

    @pytest.mark.parametrize(
        "setup_fn,match",
        [
            pytest.param(_missing_path, "file not found", id="not_found"),
            pytest.param(_bad_utf8_path, "could not decode", id="utf8_decode_error"),
            pytest.param(_directory_path, "could not read", id="os_error"),
        ],
    )
    def test_error_paths(self, tmp_path, setup_fn, match):
        """File-not-found, UTF-8 decode error, and OS error each raise ValueError."""
        with pytest.raises(ValueError, match=match):
            _read_file_content("body_file", setup_fn(tmp_path))


# ============================================================================
# create_ticket — body_file parameter
# ============================================================================


class TestCreateTicketBodyFile:

    async def test_body_file_creates_ticket_with_file_contents(self, body_file_hive, tmp_path):
        """body_file reads a UTF-8 file and the ticket body matches that content."""
        content = "ticket body from file ☃"
        f = tmp_path / "body.txt"
        f.write_text(content, encoding="utf-8")

        result = await create_ticket(ticket_type="bee", title="File Body", hive=_HIVE, body_file=str(f))

        assert result["status"] == "success"
        shown = await _show_ticket([result["ticket_id"]])
        assert shown["tickets"][0]["body"] == content

    async def test_body_and_body_file_mutually_exclusive(self, body_file_hive, tmp_path):
        """Providing both body and body_file raises ValueError before any ticket I/O."""
        f = tmp_path / "body.txt"
        f.write_text("file content", encoding="utf-8")

        with pytest.raises(ValueError, match="mutually exclusive"):
            await create_ticket(
                ticket_type="bee", title="Test", hive=_HIVE,
                body="inline body", body_file=str(f),
            )

    async def test_body_file_nonexistent_raises(self, body_file_hive, tmp_path):
        """A missing body_file path raises ValueError."""
        with pytest.raises(ValueError, match="file not found"):
            await create_ticket(
                ticket_type="bee", title="Test", hive=_HIVE,
                body_file=str(tmp_path / "nonexistent.txt"),
            )

    async def test_body_file_oversized_succeeds(self, body_file_hive, tmp_path):
        """body_file larger than BODY_MAX_LENGTH is accepted (regression guard for b.cit fix).

        Before the fix, _read_file_content applied the 10k cap and this would
        have raised or truncated. Now it must return the full content.
        """
        content = "a" * (BODY_MAX_LENGTH + 1)
        f = tmp_path / "big.txt"
        f.write_text(content, encoding="utf-8")

        result = await create_ticket(ticket_type="bee", title="Big Body", hive=_HIVE, body_file=str(f))

        assert result["status"] == "success"
        shown = await _show_ticket([result["ticket_id"]])
        assert shown["tickets"][0]["body"] == content


# ============================================================================
# update_ticket — body_file parameter
# ============================================================================


class TestUpdateTicketBodyFile:

    @pytest.mark.parametrize("batch", [False, True], ids=["single", "batch"])
    async def test_empty_body_file_rejected_without_writes(self, body_file_hive, tmp_path, batch):
        """Empty file input is a request error, including with a valid batch status."""
        ticket_ids = [create_bee(title="Seed", hive_name=_HIVE, body=f"seed {i}")[0]
                      for i in range(2 if batch else 1)]
        snapshots = {compute_ticket_path(tid, body_file_hive): compute_ticket_path(tid, body_file_hive).read_bytes()
                     for tid in ticket_ids}
        path = tmp_path / "empty.txt"
        path.write_bytes(b"")

        result = await update_ticket(
            ticket_ids=ticket_ids if batch else ticket_ids[0], body_file=str(path),
            **({"status": "done"} if batch else {}),
        )

        assert result == {
            "status": "error",
            "error_type": "invalid_argument",
            "message": "File-sourced update body is empty. To clear the body explicitly, "
                       "use --body '' (CLI) or body=\"\" (MCP).",
        }
        assert {path: path.read_bytes() for path in snapshots} == snapshots

    async def test_inline_empty_body_clears(self, body_file_hive):
        """An explicit inline empty body remains the supported clear operation."""
        ticket_id, _ = create_bee(title="Seed", hive_name=_HIVE, body="seed")

        result = await update_ticket(ticket_ids=ticket_id, body="")

        assert result["status"] == "success"
        shown = await _show_ticket([ticket_id])
        assert shown["tickets"][0]["body"] == ""

    @pytest.mark.parametrize("new_content", [
        pytest.param("updated body from file ☃", id="text"),
        pytest.param("\n", id="newline"),
        pytest.param(" \t  ", id="whitespace"),
    ])
    async def test_body_file_updates_ticket_body(self, body_file_hive, tmp_path, new_content):
        """Nonempty file text, including whitespace-only text, round-trips exactly."""
        ticket_id, _ = create_bee(title="Seed", hive_name=_HIVE, body="seed")
        f = tmp_path / "update.txt"
        f.write_text(new_content, encoding="utf-8")

        result = await update_ticket(ticket_ids=ticket_id, body_file=str(f))

        assert result["status"] == "success"
        shown = await _show_ticket([ticket_id])
        assert shown["tickets"][0]["body"] == new_content

    async def test_body_and_body_file_mutually_exclusive(self, body_file_hive, tmp_path):
        """Providing both body and body_file on update raises ValueError."""
        ticket_id, _ = create_bee(title="Seed", hive_name=_HIVE, body="seed")
        f = tmp_path / "body.txt"
        f.write_text("file content", encoding="utf-8")

        with pytest.raises(ValueError, match="mutually exclusive"):
            await update_ticket(ticket_ids=ticket_id, body="inline", body_file=str(f))

    async def test_body_file_oversized_succeeds(self, body_file_hive, tmp_path):
        """update body_file larger than BODY_MAX_LENGTH is accepted (regression guard for b.cit fix)."""
        ticket_id, _ = create_bee(title="Seed", hive_name=_HIVE, body="seed")
        content = "a" * (BODY_MAX_LENGTH + 1)
        f = tmp_path / "big.txt"
        f.write_text(content, encoding="utf-8")

        result = await update_ticket(ticket_ids=ticket_id, body_file=str(f))

        assert result["status"] == "success"
        shown = await _show_ticket([ticket_id])
        assert shown["tickets"][0]["body"] == content


# ============================================================================
# append_ticket_body — chunk_file parameter
# ============================================================================


class TestAppendTicketBodyChunkFile:

    async def test_chunk_file_appends_to_body(self, body_file_hive, tmp_path):
        """chunk_file reads file and appends its contents to the existing body."""
        ticket_id, _ = create_bee(title="Append Target", hive_name=_HIVE, body="seed")
        chunk = " appended chunk"
        f = tmp_path / "chunk.txt"
        f.write_text(chunk, encoding="utf-8")

        result = await append_ticket_body(ticket_id=ticket_id, chunk_file=str(f))

        assert result["status"] == "success"
        shown = await _show_ticket([ticket_id])
        assert shown["tickets"][0]["body"] == "seed" + chunk

    async def test_chunk_and_chunk_file_mutually_exclusive(self, body_file_hive, tmp_path):
        """Providing both chunk and chunk_file raises ValueError."""
        ticket_id, _ = create_bee(title="Append Target", hive_name=_HIVE, body="seed")
        f = tmp_path / "chunk.txt"
        f.write_text("file content", encoding="utf-8")

        with pytest.raises(ValueError, match="mutually exclusive"):
            await append_ticket_body(ticket_id=ticket_id, chunk="inline", chunk_file=str(f))

    async def test_neither_chunk_nor_chunk_file_raises(self, body_file_hive):
        """Omitting both chunk and chunk_file raises ValueError."""
        ticket_id, _ = create_bee(title="Append Target", hive_name=_HIVE, body="seed")
        with pytest.raises(ValueError, match="Either chunk or chunk_file"):
            await append_ticket_body(ticket_id=ticket_id)

    async def test_chunk_file_oversized_succeeds(self, body_file_hive, tmp_path):
        """chunk_file larger than BODY_MAX_LENGTH is accepted (regression guard for b.cit fix)."""
        ticket_id, _ = create_bee(title="Append Target", hive_name=_HIVE, body="seed")
        chunk = "a" * (BODY_MAX_LENGTH + 1)
        f = tmp_path / "big.txt"
        f.write_text(chunk, encoding="utf-8")

        result = await append_ticket_body(ticket_id=ticket_id, chunk_file=str(f))

        assert result["status"] == "success"
        shown = await _show_ticket([ticket_id])
        assert shown["tickets"][0]["body"] == "seed" + chunk
