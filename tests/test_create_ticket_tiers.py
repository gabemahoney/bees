"""Per-hive tier configuration and enforcement during ticket creation and updates."""

import json
from unittest.mock import patch

import pytest

from src.mcp_server import _create_ticket
from src.mcp_ticket_ops import _update_ticket
from src.paths import get_ticket_path
from src.reader import read_ticket
from src.repo_context import repo_root_context
from src.ticket_factory import create_bee, create_child_tier
from tests.conftest import write_scoped_config
from tests.test_constants import (
    HIVE_BACKEND,
    HIVE_DOCS,
    HIVE_FRONTEND,
)


@pytest.fixture(scope="function")
def per_hive_tier_env(bees_repo, monkeypatch, mock_global_bees_dir):
    """Multi-hive environment with different per-hive child_tiers configs.

    - backend: t1 + t2 (full hierarchy)
    - frontend: t1 only (no subtasks)
    - docs: bees-only (empty child_tiers)
    Scope-level fallback: t1 only.
    """
    repo_root = bees_repo
    monkeypatch.chdir(repo_root)

    hive_names = [HIVE_BACKEND, HIVE_FRONTEND, HIVE_DOCS]
    hives_config = {}
    for hive_name in hive_names:
        hive_path = repo_root / hive_name
        hive_path.mkdir(parents=True, exist_ok=True)
        hive_identity = hive_path / ".hive"
        hive_identity.mkdir(parents=True, exist_ok=True)
        (hive_identity / "identity.json").write_text(json.dumps({
            "normalized_name": hive_name,
            "display_name": hive_name.title(),
            "created_at": "2026-02-05T00:00:00",
        }))
        hives_config[hive_name] = {
            "path": str(hive_path),
            "display_name": hive_name.title(),
        }

    scope_data = {
        "hives": hives_config,
        "child_tiers": {"t1": ["Task", "Tasks"]},
    }
    hive_child_tiers = {
        HIVE_BACKEND: {"t1": ["Task", "Tasks"], "t2": ["Subtask", "Subtasks"]},
        HIVE_FRONTEND: {"t1": ["Epic", "Epics"]},
        HIVE_DOCS: {},
    }
    write_scoped_config(mock_global_bees_dir, repo_root, scope_data, hive_child_tiers=hive_child_tiers)

    with repo_root_context(repo_root):
        yield repo_root



class TestPerHiveTierEnforcement:
    """Tests for per-hive tier rejection and error message quality (SR-12.5).

    Core rejection scenarios (bees-only, override, fallback) covered by TestPerHiveChildTiers.
    This class focuses on cross-hive validation matrix and error message quality.
    """

    @pytest.mark.parametrize("hive_name", [
        pytest.param(HIVE_BACKEND, id="backend_full_tiers"),
        pytest.param(HIVE_FRONTEND, id="frontend_t1_only"),
        pytest.param(HIVE_DOCS, id="docs_bees_only"),
    ])
    async def test_bee_type_always_valid_regardless_of_hive_config(self, per_hive_tier_env, hive_name):
        """Bee type accepted in every hive regardless of child_tiers config."""
        result = await _create_ticket(ticket_type="bee", title=f"Bee in {hive_name}", hive_name=hive_name)
        assert result["status"] == "success"
        assert result["ticket_type"] == "bee"

    async def test_error_message_references_hive_name(self, per_hive_tier_env):
        """Rejection error dict includes hive name and lists valid types."""
        result = await _create_ticket(ticket_type="t2", title="Should Fail", hive_name=HIVE_FRONTEND)
        error = result["message"]
        assert result["status"] == "error"
        assert result["error_type"] == "invalid_ticket_type"
        assert HIVE_FRONTEND in error
        assert "Must be one of:" in error

    async def test_error_message_lists_hive_specific_valid_types(self, per_hive_tier_env):
        """Error for docs hive shows only 'bee'; error for frontend shows 'bee, t1'."""
        # Docs hive: only bee valid
        docs_result = await _create_ticket(ticket_type="t1", title="Fail", hive_name=HIVE_DOCS)
        docs_error = docs_result["message"]
        assert docs_result["status"] == "error"
        assert docs_result["error_type"] == "invalid_ticket_type"
        assert "bee" in docs_error
        # t1 should NOT be listed as valid for docs hive
        if "Must be one of:" in docs_error:
            valid_types_section = docs_error.split("Must be one of:")[1]
            assert "t1" not in valid_types_section

        # Frontend hive: bee + t1 valid
        frontend_result = await _create_ticket(ticket_type="t2", title="Fail", hive_name=HIVE_FRONTEND)
        frontend_error = frontend_result["message"]
        assert frontend_result["status"] == "error"
        assert "bee" in frontend_error
        assert "t1" in frontend_error

    @pytest.mark.parametrize(
        "hive_name,ticket_type,should_succeed",
        [
            pytest.param(HIVE_BACKEND, "t1", True, id="backend_t1_valid"),
            pytest.param(HIVE_BACKEND, "t2", True, id="backend_t2_valid"),
            pytest.param(HIVE_FRONTEND, "t1", True, id="frontend_t1_valid"),
            pytest.param(HIVE_FRONTEND, "t2", False, id="frontend_t2_invalid"),
            pytest.param(HIVE_DOCS, "t1", False, id="docs_t1_invalid"),
            pytest.param(HIVE_DOCS, "t2", False, id="docs_t2_invalid"),
        ],
    )
    async def test_cross_hive_tier_matrix(self, per_hive_tier_env, hive_name, ticket_type, should_succeed):
        """Matrix test: each type validated against each hive's own child_tiers."""
        bee = await _create_ticket(ticket_type="bee", title="Parent Bee", hive_name=hive_name)
        bee_id = bee["ticket_id"]

        if ticket_type == "t1":
            if should_succeed:
                result = await _create_ticket(
                    ticket_type="t1", title="Test T1", parent=bee_id, hive_name=hive_name,
                )
                assert result["status"] == "success"
            else:
                result = await _create_ticket(
                    ticket_type="t1", title="Test T1", parent=bee_id, hive_name=hive_name,
                )
                assert result["status"] == "error"
                assert result["error_type"] == "invalid_ticket_type"
                assert "Invalid type:" in result["message"]

        elif ticket_type == "t2":
            if should_succeed:
                t1 = await _create_ticket(
                    ticket_type="t1", title="Parent T1", parent=bee_id, hive_name=hive_name,
                )
                result = await _create_ticket(
                    ticket_type="t2", title="Test T2", parent=t1["ticket_id"], hive_name=hive_name,
                )
                assert result["status"] == "success"
            else:
                result = await _create_ticket(
                    ticket_type="t2", title="Test T2", parent=bee_id, hive_name=hive_name,
                )
                assert result["status"] == "error"
                assert result["error_type"] == "invalid_ticket_type"
                assert "Invalid type:" in result["message"]



class TestPerHiveChildTiers:
    """Tests for per-hive child_tiers configuration and enforcement."""

    async def test_create_ticket_bees_only_hive_rejects_child_tier(
        self, tmp_path, monkeypatch, mock_global_bees_dir
    ):
        """Bees-only hive (child_tiers = {}) rejects child tier with clear error."""
        from src.config import load_bees_config, resolve_child_tiers_for_hive
        from src.mcp_hive_ops import write_identity

        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        monkeypatch.chdir(repo_root)

        # Create two hives: backend allows t1, frontend is bees-only
        backend_hive = repo_root / "backend"
        backend_hive.mkdir()
        frontend_hive = repo_root / "frontend"
        frontend_hive.mkdir()

        # Write identity.json with hive-level child_tiers
        for hive_dir, name, ct in [
            (backend_hive, "backend", {"t1": ["Task", "Tasks"]}),
            (frontend_hive, "frontend", {}),
        ]:
            marker = hive_dir / ".hive"
            marker.mkdir(parents=True, exist_ok=True)
            identity = {
                "normalized_name": name,
                "display_name": name.title(),
                "created_at": "2026-02-05T00:00:00",
                "child_tiers": ct,
            }
            write_identity(marker, identity)

        scope_data = {
            "hives": {
                "backend": {"path": str(backend_hive), "display_name": "Backend"},
                "frontend": {"path": str(frontend_hive), "display_name": "Frontend"},
            },
        }
        write_scoped_config(mock_global_bees_dir, repo_root, scope_data)

        with repo_root_context(repo_root):
            # Verify config is loaded correctly
            config = load_bees_config()
            assert "backend" in config.hives
            assert "frontend" in config.hives
            assert resolve_child_tiers_for_hive("frontend", config) == {}

            # Create bee parent in frontend hive (should succeed)
            bee_result = await _create_ticket(
                ticket_type="bee",
                title="Frontend Bee",
                hive_name="frontend",
            )
            assert bee_result["status"] == "success"

            # Attempt to create t1 in bees-only frontend hive (should fail)
            t1_result = await _create_ticket(
                ticket_type="t1",
                title="Frontend Task",
                parent=bee_result["ticket_id"],
                hive_name="frontend",
            )
            error_msg = t1_result["message"]
            assert t1_result["status"] == "error"
            assert t1_result["error_type"] == "invalid_ticket_type"
            assert "Invalid type:" in error_msg
            assert "frontend" in error_msg

    async def test_create_ticket_bees_only_hive_allows_bee(
        self, tmp_path, monkeypatch, mock_global_bees_dir
    ):
        """Bees-only hive allows bee creation."""
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        monkeypatch.chdir(repo_root)

        bees_only_hive = repo_root / "bees_only"
        bees_only_hive.mkdir()

        scope_data = {
            "hives": {
                "bees_only": {
                    "path": str(bees_only_hive),
                    "display_name": "Bees Only",
                    "child_tiers": {},  # Explicitly bees-only
                },
            },
        }
        write_scoped_config(mock_global_bees_dir, repo_root, scope_data)

        with repo_root_context(repo_root):
            # Create bee in bees-only hive (should succeed)
            result = await _create_ticket(
                ticket_type="bee",
                title="Bee in Bees-Only Hive",
                hive_name="bees_only",
            )
            assert result["status"] == "success"
            assert result["ticket_id"].startswith("b.")

            # Verify ticket exists
            ticket = read_ticket(
                result["ticket_id"], file_path=get_ticket_path(result["ticket_id"], "bee", "bees_only")
            )
            assert ticket.title == "Bee in Bees-Only Hive"

    async def test_create_ticket_hive_tiers_override_global(
        self, tmp_path, monkeypatch, mock_global_bees_dir
    ):
        """Hive-specific child_tiers override scope-level child_tiers."""
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        monkeypatch.chdir(repo_root)

        backend_hive = repo_root / "backend"
        backend_hive.mkdir()
        frontend_hive = repo_root / "frontend"
        frontend_hive.mkdir()

        scope_data = {
            "hives": {
                "backend": {
                    "path": str(backend_hive),
                    "display_name": "Backend",
                    # Hive-specific config with t1 and t2
                    "child_tiers": {
                        "t1": ["Epic", "Epics"],
                        "t2": ["Feature", "Features"],
                    },
                },
                "frontend": {
                    "path": str(frontend_hive),
                    "display_name": "Frontend",
                    # No child_tiers - should fall back to scope level
                },
            },
            # Scope-level (global) config
            "child_tiers": {"t1": ["Task", "Tasks"]},
        }
        write_scoped_config(mock_global_bees_dir, repo_root, scope_data)

        with repo_root_context(repo_root):
            # Backend hive should use hive-specific tiers (t1 and t2)
            bee_backend = await _create_ticket(
                ticket_type="bee",
                title="Backend Bee",
                hive_name="backend",
            )
            bee_backend_id = bee_backend["ticket_id"]

            # Create t1 in backend (should use hive-specific config)
            t1_backend = await _create_ticket(
                ticket_type="t1",
                title="Backend T1",
                parent=bee_backend_id,
                hive_name="backend",
            )
            assert t1_backend["status"] == "success"

            # Create t2 in backend (should work because hive-specific config includes t2)
            t2_backend = await _create_ticket(
                ticket_type="t2",
                title="Backend T2",
                parent=t1_backend["ticket_id"],
                hive_name="backend",
            )
            assert t2_backend["status"] == "success"

            # Frontend hive should use scope-level tiers (t1 only)
            bee_frontend = await _create_ticket(
                ticket_type="bee",
                title="Frontend Bee",
                hive_name="frontend",
            )
            bee_frontend_id = bee_frontend["ticket_id"]

            # Create t1 in frontend (should use scope-level config)
            t1_frontend = await _create_ticket(
                ticket_type="t1",
                title="Frontend T1",
                parent=bee_frontend_id,
                hive_name="frontend",
            )
            assert t1_frontend["status"] == "success"

            # Try to create t2 in frontend
            # Should fail - scope config doesn't have t2
            t2_frontend_result = await _create_ticket(
                ticket_type="t2",
                title="Frontend T2",
                parent=t1_frontend["ticket_id"],
                hive_name="frontend",
            )
            assert t2_frontend_result["status"] == "error"
            assert t2_frontend_result["error_type"] == "invalid_ticket_type"
            assert "Invalid type:" in t2_frontend_result["message"]

    async def test_create_ticket_hive_falls_back_to_global(
        self, tmp_path, monkeypatch, mock_global_bees_dir
    ):
        """Hive without child_tiers uses scope-level (global) child_tiers."""
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        monkeypatch.chdir(repo_root)

        hive_path = repo_root / "backend"
        hive_path.mkdir()

        scope_data = {
            "hives": {
                "backend": {
                    "path": str(hive_path),
                    "display_name": "Backend",
                    # No child_tiers - falls back to scope level
                },
            },
            # Scope-level config
            "child_tiers": {
                "t1": ["Task", "Tasks"],
                "t2": ["Subtask", "Subtasks"],
            },
        }
        write_scoped_config(mock_global_bees_dir, repo_root, scope_data)

        with repo_root_context(repo_root):
            # Create bee parent
            bee_result = await _create_ticket(
                ticket_type="bee",
                title="Backend Bee",
                hive_name="backend",
            )
            bee_id = bee_result["ticket_id"]

            # Create t1 (should use scope-level config)
            t1_result = await _create_ticket(
                ticket_type="t1",
                title="Backend Task",
                parent=bee_id,
                hive_name="backend",
            )
            assert t1_result["status"] == "success"
            t1_id = t1_result["ticket_id"]

            # Create t2 (should also work with scope-level config)
            t2_result = await _create_ticket(
                ticket_type="t2",
                title="Backend Subtask",
                parent=t1_id,
                hive_name="backend",
            )
            assert t2_result["status"] == "success"

            # Verify tickets exist
            t1_ticket = read_ticket(t1_id, file_path=get_ticket_path(t1_id, "t1", "backend"))
            assert t1_ticket.title == "Backend Task"
            t2_ticket = read_ticket(
                t2_result["ticket_id"], file_path=get_ticket_path(t2_result["ticket_id"], "t2", "backend")
            )
            assert t2_ticket.title == "Backend Subtask"

    async def test_create_ticket_passes_hive_name_to_id_gen(
        self, tmp_path, monkeypatch, mock_global_bees_dir
    ):
        """Verify hive_name is propagated to ID generation functions."""
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        monkeypatch.chdir(repo_root)

        hive_path = repo_root / "backend"
        hive_path.mkdir()

        scope_data = {
            "hives": {
                "backend": {
                    "path": str(hive_path),
                    "display_name": "Backend",
                    "child_tiers": {"t1": ["Task", "Tasks"]},
                },
            },
        }
        write_scoped_config(mock_global_bees_dir, repo_root, scope_data)

        with repo_root_context(repo_root):
            # Test bee creation passes hive_name to ID generation
            with patch(
                "src.ticket_factory.generate_unique_ticket_id"
            ) as mock_gen_id:
                # Use valid ID format: b.XXX (3 chars from ID_CHARSET)
                mock_gen_id.return_value = "b.abc"
                create_bee(title="Test Bee", hive_name="backend")
                # Verify generate_unique_ticket_id called with hive_name
                assert mock_gen_id.called
                call_kwargs = mock_gen_id.call_args.kwargs
                assert "hive_name" in call_kwargs
                assert call_kwargs["hive_name"] == "backend"

            # Test child tier creation passes hive_name to ID generation
            # First create a real bee parent
            bee_result = await _create_ticket(
                ticket_type="bee",
                title="Parent Bee",
                hive_name="backend",
            )
            bee_id = bee_result["ticket_id"]

            bee_short = bee_id.split(".", 1)[1]
            with patch(
                "src.ticket_factory.generate_child_tier_id"
            ) as mock_gen_child_id:
                # Return a valid child ID that embeds the parent's short ID
                mock_gen_child_id.return_value = f"t1.{bee_short}.xy"
                create_child_tier(
                    ticket_type="t1",
                    title="Test Task",
                    parent=bee_id,
                    hive_name="backend",
                )
                # Verify generate_child_tier_id called with parent_id and parent_dir
                assert mock_gen_child_id.called
                call_kwargs = mock_gen_child_id.call_args.kwargs
                assert call_kwargs["parent_id"] == bee_id
                expected_parent_dir = hive_path / bee_id
                assert call_kwargs["parent_dir"] == expected_parent_dir



class TestUpdateTicketPerHive:
    """Tests for _update_ticket() with per-hive child_tiers enforcement."""

    async def test_update_ticket_in_hive_with_custom_tiers(
        self, tmp_path, monkeypatch, mock_global_bees_dir
    ):
        """Update ticket in hive with custom tiers - title, status, tags."""
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        monkeypatch.chdir(repo_root)

        backend_hive = repo_root / "backend"
        backend_hive.mkdir()

        scope_data = {
            "hives": {
                "backend": {
                    "path": str(backend_hive),
                    "display_name": "Backend",
                    "child_tiers": {
                        "t1": ["Epic", "Epics"],
                        "t2": ["Feature", "Features"],
                    },
                },
            },
        }
        write_scoped_config(mock_global_bees_dir, repo_root, scope_data)

        with repo_root_context(repo_root):
            # Create bee parent
            bee_result = await _create_ticket(
                ticket_type="bee",
                title="Backend Bee",
                hive_name="backend",
            )
            bee_id = bee_result["ticket_id"]

            # Create t1 ticket
            t1_result = await _create_ticket(
                ticket_type="t1",
                title="Original Epic",
                parent=bee_id,
                hive_name="backend",
                status="open",
                tags=["original"],
            )
            assert t1_result["status"] == "success"
            t1_id = t1_result["ticket_id"]

            # Update the t1 ticket
            update_result = await _update_ticket(
                ticket_ids=t1_id,
                title="Updated Epic",
                status="in_progress",
                tags=["updated", "backend"],
                hive_name="backend",
            )
            assert update_result["status"] == "success"

            # Verify updates applied
            updated_ticket = read_ticket(t1_id, file_path=get_ticket_path(t1_id, "t1", "backend"))
            assert updated_ticket.title == "Updated Epic"
            assert updated_ticket.status == "in_progress"
            assert "updated" in updated_ticket.tags
            assert "backend" in updated_ticket.tags

            # Verify parent relationship unchanged
            assert updated_ticket.parent == bee_id

    async def test_update_ticket_resolves_hive_from_ticket_location(
        self, tmp_path, monkeypatch, mock_global_bees_dir
    ):
        """Update ticket without hive_name - should auto-resolve from location."""
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        monkeypatch.chdir(repo_root)

        backend_hive = repo_root / "backend"
        backend_hive.mkdir()

        scope_data = {
            "hives": {
                "backend": {
                    "path": str(backend_hive),
                    "display_name": "Backend",
                    "child_tiers": {"t1": ["Task", "Tasks"]},
                },
            },
        }
        write_scoped_config(mock_global_bees_dir, repo_root, scope_data)

        with repo_root_context(repo_root):
            # Create bee with explicit hive_name
            bee_result = await _create_ticket(
                ticket_type="bee",
                title="Test Bee",
                hive_name="backend",
            )
            bee_id = bee_result["ticket_id"]

            # Update without hive_name - should auto-resolve
            update_result = await _update_ticket(
                ticket_ids=bee_id,
                title="Updated Bee",
                status="in_progress",
            )
            assert update_result["status"] == "success"

            # Verify update applied
            updated_ticket = read_ticket(bee_id, file_path=get_ticket_path(bee_id, "bee", "backend"))
            assert updated_ticket.title == "Updated Bee"
            assert updated_ticket.status == "in_progress"

    async def test_update_ticket_across_hives_independent(
        self, tmp_path, monkeypatch, mock_global_bees_dir
    ):
        """Update tickets in two hives with different tier configs independently."""
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        monkeypatch.chdir(repo_root)

        backend_hive = repo_root / "backend"
        backend_hive.mkdir()
        frontend_hive = repo_root / "frontend"
        frontend_hive.mkdir()

        scope_data = {
            "hives": {
                "backend": {
                    "path": str(backend_hive),
                    "display_name": "Backend",
                    "child_tiers": {
                        "t1": ["Epic", "Epics"],
                        "t2": ["Feature", "Features"],
                    },
                },
                "frontend": {
                    "path": str(frontend_hive),
                    "display_name": "Frontend",
                    "child_tiers": {"t1": ["Story", "Stories"]},
                },
            },
        }
        write_scoped_config(mock_global_bees_dir, repo_root, scope_data)

        with repo_root_context(repo_root):
            # Create backend tickets
            backend_bee = await _create_ticket(
                ticket_type="bee",
                title="Backend Bee",
                hive_name="backend",
            )
            backend_bee_id = backend_bee["ticket_id"]

            backend_t1 = await _create_ticket(
                ticket_type="t1",
                title="Backend Epic",
                parent=backend_bee_id,
                hive_name="backend",
            )
            backend_t1_id = backend_t1["ticket_id"]

            # Create frontend tickets
            frontend_bee = await _create_ticket(
                ticket_type="bee",
                title="Frontend Bee",
                hive_name="frontend",
            )
            frontend_bee_id = frontend_bee["ticket_id"]

            frontend_t1 = await _create_ticket(
                ticket_type="t1",
                title="Frontend Story",
                parent=frontend_bee_id,
                hive_name="frontend",
            )
            frontend_t1_id = frontend_t1["ticket_id"]

            # Update backend ticket
            await _update_ticket(
                ticket_ids=backend_t1_id,
                title="Updated Backend Epic",
                status="in_progress",
                tags=["backend"],
                hive_name="backend",
            )

            # Update frontend ticket
            await _update_ticket(
                ticket_ids=frontend_t1_id,
                title="Updated Frontend Story",
                status="completed",
                tags=["frontend"],
                hive_name="frontend",
            )

            # Verify backend updates
            backend_ticket = read_ticket(backend_t1_id, file_path=get_ticket_path(backend_t1_id, "t1", "backend"))
            assert backend_ticket.title == "Updated Backend Epic"
            assert backend_ticket.status == "in_progress"
            assert "backend" in backend_ticket.tags

            # Verify frontend updates
            frontend_ticket = read_ticket(frontend_t1_id, file_path=get_ticket_path(frontend_t1_id, "t1", "frontend"))
            assert frontend_ticket.title == "Updated Frontend Story"
            assert frontend_ticket.status == "completed"
            assert "frontend" in frontend_ticket.tags

            # Verify tickets remain independent
            assert backend_ticket.parent == backend_bee_id
            assert frontend_ticket.parent == frontend_bee_id

