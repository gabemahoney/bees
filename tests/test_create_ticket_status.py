"""Ticket creation status validation and CLI status errors and help."""

import json

from src.mcp_server import _create_ticket
from src.paths import get_ticket_path
from src.reader import read_ticket
from tests.test_constants import HIVE_BACKEND


class TestCreateTicketStatusValidation:
    """Tests for status validation in _create_ticket."""

    async def test_invalid_status_fails(self, isolated_bees_env):
        """Create ticket with invalid status returns an error dict."""
        helper = isolated_bees_env
        helper.create_hive(HIVE_BACKEND)
        helper.write_config(status_values=["open", "closed", "in_progress"])

        result = await _create_ticket(
            ticket_type="bee",
            title="Test Bee",
            hive_name=HIVE_BACKEND,
            status="bogus",
        )
        assert result["status"] == "error"
        assert result["error_type"] == "invalid_status"
        assert "Invalid status" in result["message"]

    async def test_valid_status_passes(self, isolated_bees_env):
        """Create ticket with valid status succeeds."""
        helper = isolated_bees_env
        helper.create_hive(HIVE_BACKEND)
        helper.write_config(status_values=["open", "closed", "in_progress"])

        result = await _create_ticket(
            ticket_type="bee",
            title="Test Bee",
            hive_name=HIVE_BACKEND,
            status="closed",
        )
        assert result["status"] == "success"

    async def test_omitted_status_no_status_values_succeeds(self, isolated_bees_env):
        """No status_values configured + status omitted → succeeds, ticket.status is None."""
        helper = isolated_bees_env
        helper.create_hive(HIVE_BACKEND)
        helper.write_config()

        result = await _create_ticket(
            ticket_type="bee",
            title="Test Bee",
            hive_name=HIVE_BACKEND,
        )
        assert result["status"] == "success"
        ticket = read_ticket(result["ticket_id"], file_path=get_ticket_path(result["ticket_id"], "bee", HIVE_BACKEND))
        assert ticket.status is None

    async def test_omitted_status_with_status_values_raises(self, isolated_bees_env):
        """status_values configured + status omitted → returns error dict requiring status."""
        helper = isolated_bees_env
        helper.create_hive(HIVE_BACKEND)
        helper.write_config(status_values=["larva", "pupa", "worker", "finished"])

        result = await _create_ticket(
            ticket_type="bee",
            title="Test Bee",
            hive_name=HIVE_BACKEND,
        )
        assert result["status"] == "error"
        assert result["error_type"] == "status_required"
        assert "status is required" in result["message"]
        assert "--status" in result["message"]
        assert "Must be one of: larva, pupa, worker, finished" in result["message"]

    async def test_freeform_any_status_accepted(self, isolated_bees_env):
        """Without status_values configured, any status string accepted."""
        helper = isolated_bees_env
        helper.create_hive(HIVE_BACKEND)
        helper.write_config()

        result = await _create_ticket(
            ticket_type="bee",
            title="Test Bee",
            hive_name=HIVE_BACKEND,
            status="any_random_status",
        )
        assert result["status"] == "success"

    def test_create_ticket_cli_outputs_json_error_for_missing_status(
        self, cli_runner, isolated_bees_env
    ):
        """CLI exits 1 with JSON error (not traceback) when status is required but omitted."""
        isolated_bees_env.create_hive(HIVE_BACKEND)
        isolated_bees_env.write_config(status_values=["larva", "pupa", "worker", "finished"])

        stdout, exit_code = cli_runner(
            ["create-ticket", "--ticket-type", "bee", "--hive", HIVE_BACKEND, "--title", "Test Bee"]
        )

        assert exit_code == 1
        result = json.loads(stdout)
        assert result["status"] == "error"
        assert result["error_type"] == "status_required"
        assert "status is required" in result["message"]
        assert "--status" in result["message"]
        assert "Must be one of: larva, pupa, worker, finished" in result["message"]

    def test_create_ticket_help_documents_required_status(self, cli_runner):
        """The status option explains its conditional requirement and allowed values."""
        stdout, exit_code = cli_runner(["create-ticket", "-h"])

        assert exit_code == 0
        status_help = stdout.split("\n  --status STATUS", 1)[1].split("\n  --", 1)[0]
        status_help = " ".join(status_help.split()).lower()
        assert "required when the hive has status_values configured" in status_help
        assert "must be one of the allowed values" in status_help

