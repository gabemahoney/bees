"""Hive selection and hive name, configuration and path validation during creation."""

import shutil
from unittest.mock import patch

import pytest

from src.id_utils import is_valid_ticket_id
from src.mcp_server import _create_ticket
from src.paths import get_ticket_path
from src.reader import read_ticket
from src.repo_context import repo_root_context
from tests.conftest import write_scoped_config
from tests.helpers import setup_child_tiers
from tests.test_constants import (
    HIVE_BACKEND,
    HIVE_FRONTEND,
)


@pytest.fixture(scope="function")
def temp_tickets_dir(tmp_path, monkeypatch, mock_global_bees_dir):
    """Multi-hive fixture with 12 hives for normalization edge case tests."""
    from datetime import datetime

    monkeypatch.chdir(tmp_path)

    hive_names = ["backend", "frontend", "test_hive", "my_hive", "front_end",
                  "back_end", "myhive", "test_123", "test", "a", "_1", "my_hive_123"]
    hive_configs = {}
    for name in hive_names:
        (tmp_path / name).mkdir(exist_ok=True)
        display = name.replace("_", " ").title() if "_" in name else name.title()
        hive_configs[name] = {
            "path": str(tmp_path / name),
            "display_name": display,
            "created_at": datetime.now().isoformat(),
        }

    scope_data = {
        "hives": hive_configs,
        "child_tiers": {"t1": ["Task", "Tasks"], "t2": ["Subtask", "Subtasks"]},
    }
    write_scoped_config(mock_global_bees_dir, tmp_path, scope_data)

    with repo_root_context(tmp_path):
        yield tmp_path



class TestCreateTicketWithHive:
    """Tests for _create_ticket() with hive_name parameter."""

    @pytest.mark.parametrize(
        "ticket_type, title, expected_prefix",
        [
            pytest.param("bee", "Backend Epic", "b.", id="bee"),
            pytest.param("t1", "Backend Task", "t1.", id="task")
        ],
    )
    async def test_create_ticket_with_hive(self, temp_tickets_dir, ticket_type, title, expected_prefix):
        """Bee/task created with type-prefixed ID and stored in hive directory."""
        # Configure child_tiers if needed for t1 creation
        if ticket_type == "t1":
            setup_child_tiers({"t1": ("Task", "Tasks")})
            # t1 requires bee parent
            parent_result = await _create_ticket(ticket_type="bee", title="Parent Bee", hive_name=HIVE_BACKEND)
            parent_id = parent_result["ticket_id"]
            result = await _create_ticket(
                ticket_type=ticket_type, title=title, body="Backend work", hive_name=HIVE_BACKEND, parent=parent_id
            )
        else:
            result = await _create_ticket(
                ticket_type=ticket_type, title=title, body="Backend work", hive_name=HIVE_BACKEND
            )

        assert result["status"] == "success"
        ticket_id = result["ticket_id"]
        assert ticket_id.startswith(expected_prefix)
        assert is_valid_ticket_id(ticket_id)

        if ticket_type == "bee":
            epic_path = get_ticket_path(ticket_id, "bee", HIVE_BACKEND)
            assert epic_path.exists()
            # Hierarchical storage: ticket file is at {hive}/{ticket_id}/{ticket_id}.md
            assert epic_path.parent.name == ticket_id  # Directory name matches ticket ID
            assert epic_path.parent.parent == temp_tickets_dir / "backend"  # Bee directory under hive root
            assert read_ticket(ticket_id, file_path=epic_path).title == "Backend Epic"

    async def test_create_subtask_with_hive(self, temp_tickets_dir):
        """Subtask created with type-prefixed ID and parent link."""
        # Configure child_tiers for t1 and t2
        setup_child_tiers({"t1": ("Task", "Tasks"), "t2": ("Subtask", "Subtasks")})

        # Create bee grandparent for t1 parent
        grandparent_result = await _create_ticket(ticket_type="bee", title="Grandparent Bee", hive_name=HIVE_BACKEND)
        grandparent_id = grandparent_result["ticket_id"]

        # Create t1 parent with bee grandparent
        parent_id = (
            await _create_ticket(ticket_type="t1", title="Parent Task", hive_name=HIVE_BACKEND, parent=grandparent_id)
        )["ticket_id"]

        result = await _create_ticket(
            ticket_type="t2", title="Backend Subtask", hive_name=HIVE_BACKEND, parent=parent_id, body="Backend work",
        )
        assert result["status"] == "success"
        ticket_id = result["ticket_id"]
        assert ticket_id.startswith("t2.")
        assert is_valid_ticket_id(ticket_id)
        assert read_ticket(ticket_id, file_path=get_ticket_path(ticket_id, "subtask", HIVE_BACKEND)).parent == parent_id

    @pytest.mark.parametrize(
        "hive_name",
        [pytest.param("My Hive", id="spaces_to_underscores"), pytest.param("Front-End", id="hyphens_to_underscores")],
    )
    async def test_hive_name_normalization(self, temp_tickets_dir, hive_name):
        """Hive names accepted for storage, IDs use type prefix."""
        result = await _create_ticket(ticket_type="bee", title="Test Epic", hive_name=hive_name)
        # New format: IDs are type-prefixed, not hive-prefixed
        assert result["ticket_id"].startswith("b.")

    async def test_multiple_hives(self, temp_tickets_dir):
        """Tickets created in multiple hives stored in correct directories."""
        backend_result = await _create_ticket(ticket_type="bee", title="Backend Epic", hive_name=HIVE_BACKEND)
        frontend_result = await _create_ticket(ticket_type="bee", title="Frontend Epic", hive_name=HIVE_FRONTEND)
        # New format: both use type prefix, not hive prefix
        assert backend_result["ticket_id"].startswith("b.")
        assert frontend_result["ticket_id"].startswith("b.")
        # Verify they're stored in different directories
        backend_path = get_ticket_path(backend_result["ticket_id"], "bee", HIVE_BACKEND)
        frontend_path = get_ticket_path(frontend_result["ticket_id"], "bee", HIVE_FRONTEND)
        # Hierarchical storage: {hive}/{ticket_id}/{ticket_id}.md
        assert backend_path.parent.parent == temp_tickets_dir / "backend"
        assert frontend_path.parent.parent == temp_tickets_dir / "frontend"



class TestHiveNameValidation:
    """Tests for _create_ticket() hive_name validation."""

    @pytest.mark.parametrize(
        "hive_name",
        [
            pytest.param(HIVE_BACKEND, id="simple_alphanumeric"),
            pytest.param("back_end", id="normalized_with_underscore"),
            pytest.param("myhive", id="simple_lowercase"),
            pytest.param("test_123", id="alphanumeric_with_underscore"),
        ],
    )
    async def test_valid_hive_names_pass(self, temp_tickets_dir, hive_name):
        """Valid normalized hive names pass validation, IDs use type prefix."""
        result = await _create_ticket(ticket_type="bee", title="Test Epic", hive_name=hive_name)
        assert result["status"] == "success"
        # New format: IDs use type prefix, not hive prefix
        assert result["ticket_id"].startswith("b.")

    @pytest.mark.parametrize(
        "hive_name",
        [
            pytest.param("!@#$%", id="all_special_chars"),
            pytest.param("!!!!", id="all_exclamation_marks"),
            pytest.param("---", id="all_hyphens"),
        ],
    )
    async def test_invalid_hive_names_raise_error(self, temp_tickets_dir, hive_name):
        """Hive names normalizing to empty return error dict."""
        result = await _create_ticket(ticket_type="bee", title="Test", hive_name=hive_name)
        assert result["status"] == "error"
        assert result["error_type"] == "hive_not_found"
        assert "Invalid hive_name" in result["message"]



class TestRequiredHiveName:
    """Tests for _create_ticket() with required hive_name parameter."""

    async def test_create_ticket_without_hive_raises_error(self, temp_tickets_dir):
        """TypeError when hive_name not provided."""
        with pytest.raises(TypeError):
            await _create_ticket(ticket_type="bee", title="Test Epic")

    @pytest.mark.parametrize(
        "hive_name",
        [
            pytest.param(None, id="none_value"),
            pytest.param("", id="empty_string"),
            pytest.param("   ", id="whitespace_only"),
        ],
    )
    async def test_create_ticket_with_invalid_hive_value_raises_error(self, temp_tickets_dir, hive_name):
        """Error dict returned when hive_name is None, empty, or whitespace."""
        result = await _create_ticket(ticket_type="bee", title="Test Epic", hive_name=hive_name)
        assert result["status"] == "error"
        assert result["error_type"] == "hive_not_found"
        assert "hive_name is required" in result["message"]



class TestHiveConfigValidation:
    """Tests for hive config validation in _create_ticket()."""

    @pytest.mark.parametrize(
        "hive_name, expected_normalized",
        [
            pytest.param("nonexistent", "nonexistent", id="nonexistent_hive"),
            pytest.param("Other Hive", "other_hive", id="unnormalized_nonexistent_hive"),
        ],
    )
    async def test_create_ticket_with_nonexistent_hive_raises_error(
        self, multi_hive_config, hive_name, expected_normalized
    ):
        """Error dict returned when hive does not exist in config."""
        result = await _create_ticket(ticket_type="bee", title="Test Epic", hive_name=hive_name)
        error_msg = result["message"]
        assert result["status"] == "error"
        assert result["error_type"] == "hive_not_found"
        # Error can come from resolve_child_tiers_for_hive or hive validation
        assert ("not found in config" in error_msg or "does not exist" in error_msg)
        assert expected_normalized in error_msg



class TestHivePathValidation:
    """Tests for hive path validation in _create_ticket()."""

    async def test_missing_hive_directory_raises_error(self, multi_hive_config):
        """Error dict returned when hive path does not exist."""
        repo_root, hive_paths, config_data = multi_hive_config
        backend_dir = hive_paths[0]
        shutil.rmtree(backend_dir)

        result = await _create_ticket(ticket_type="bee", title="Test Epic", hive_name=HIVE_BACKEND)
        error_msg = result["message"]
        assert result["status"] == "error"
        assert result["error_type"] == "hive_not_found"
        assert "does not exist" in error_msg
        assert str(backend_dir) in error_msg

    async def test_hive_path_is_file_not_directory_raises_error(self, multi_hive_config):
        """Error dict returned when hive path is a file instead of directory."""
        repo_root, hive_paths, config_data = multi_hive_config
        backend_dir = hive_paths[0]
        shutil.rmtree(backend_dir)
        backend_dir.touch()

        result = await _create_ticket(ticket_type="bee", title="Test Epic", hive_name=HIVE_BACKEND)
        assert result["status"] == "error"
        assert result["error_type"] == "hive_not_found"
        assert "not a directory" in result["message"]

    async def test_unwritable_hive_directory_raises_error(self, multi_hive_config):
        """Error dict returned when hive directory is not writable, using os.access (no temp file)."""
        repo_root, hive_paths, config_data = multi_hive_config

        with patch("src.mcp_ticket_ops.os.access", return_value=False) as mock_access:
            result = await _create_ticket(ticket_type="bee", title="Test Epic", hive_name=HIVE_BACKEND)
            assert result["status"] == "error"
            assert result["error_type"] == "hive_not_found"
            assert "not writable" in result["message"]
            mock_access.assert_called_once()

