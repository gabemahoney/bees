"""Parent/child relationships and dependencies during ticket creation."""

import pytest

from src.mcp_server import _create_ticket
from src.mcp_ticket_ops import _update_ticket
from src.paths import get_ticket_path
from src.reader import read_ticket
from tests.helpers import setup_child_tiers
from tests.test_constants import (
    HIVE_BACKEND,
    TITLE_PARENT_BEE,
)


class TestBidirectionalRelationships:
    """Tests for bidirectional relationship updates."""

    @pytest.mark.parametrize("parent_type,child_type", [("bee", "t1"), ("t1", "t2")])
    async def test_parent_children_bidirectional_sync(self, parent_type, child_type, hive_tier_config):
        """Parent's children array updated when creating child with parent field."""
        repo_root, hive_path, tier_config = hive_tier_config

        # Test requires child_type to be configured - set it up if not present
        from tests.helpers import setup_child_tiers
        if child_type == "t1" and "t1" not in tier_config:
            setup_child_tiers({"t1": ("Task", "Tasks")})
        elif child_type == "t2" and "t2" not in tier_config:
            setup_child_tiers({"t1": ("Task", "Tasks"), "t2": ("Subtask", "Subtasks")})

        # Create parent - if parent_type needs a parent, create grandparent first
        if parent_type == "bee":
            parent_result = await _create_ticket(
                ticket_type=parent_type, title=f"Parent {parent_type.capitalize()}", hive_name=HIVE_BACKEND
            )
        else:
            grandparent_result = await _create_ticket(
                ticket_type="bee", title="Grandparent Bee", hive_name=HIVE_BACKEND
            )
            grandparent_id = grandparent_result["ticket_id"]
            parent_result = await _create_ticket(
                ticket_type=parent_type,
                title=f"Parent {parent_type.capitalize()}",
                parent=grandparent_id,
                hive_name=HIVE_BACKEND,
            )
        parent_id = parent_result["ticket_id"]

        child_result = await _create_ticket(
            ticket_type=child_type, title=f"Child {child_type.capitalize()}", parent=parent_id, hive_name=HIVE_BACKEND
        )
        child_id = child_result["ticket_id"]

        parent = read_ticket(parent_id, file_path=get_ticket_path(parent_id, parent_type, HIVE_BACKEND))
        child = read_ticket(child_id, file_path=get_ticket_path(child_id, child_type, HIVE_BACKEND))
        assert child.parent == parent_id
        assert child_id in parent.children

    @pytest.mark.parametrize(
        "dependency_field,expected_reverse_field",
        [("up_dependencies", "down_dependencies"), ("down_dependencies", "up_dependencies")],
    )
    async def test_dependencies_bidirectional_sync(self, dependency_field, expected_reverse_field, hive_tier_config):
        """Dependencies automatically update the reverse relationship field."""
        repo_root, hive_path, tier_config = hive_tier_config

        # Test requires t1 to be configured - set it up if not present
        from tests.helpers import setup_child_tiers
        if "t1" not in tier_config:
            setup_child_tiers({"t1": ("Task", "Tasks")})

        # Create bee parent for t1 tickets
        parent_result = await _create_ticket(ticket_type="bee", title="Parent Bee", hive_name=HIVE_BACKEND)
        parent_id = parent_result["ticket_id"]

        ticket1_result = await _create_ticket(
            ticket_type="t1", title="Task 1", parent=parent_id, hive_name=HIVE_BACKEND
        )
        ticket1_id = ticket1_result["ticket_id"]

        ticket2_result = await _create_ticket(
            ticket_type="t1", title="Task 2", parent=parent_id, hive_name="backend", **{dependency_field: [ticket1_id]},
        )
        ticket2_id = ticket2_result["ticket_id"]

        ticket1 = read_ticket(ticket1_id, file_path=get_ticket_path(ticket1_id, "t1", HIVE_BACKEND))
        ticket2 = read_ticket(ticket2_id, file_path=get_ticket_path(ticket2_id, "t1", HIVE_BACKEND))
        assert ticket1_id in getattr(ticket2, dependency_field)
        assert ticket2_id in getattr(ticket1, expected_reverse_field)

    async def test_multiple_children_bidirectional_update(self, hive_tier_config):
        """Multiple children correctly update parent's children array."""
        repo_root, hive_path, tier_config = hive_tier_config

        # Test requires t1 to be configured - set it up if not present
        from tests.helpers import setup_child_tiers
        if "t1" not in tier_config:
            setup_child_tiers({"t1": ("Task", "Tasks")})

        parent_result = await _create_ticket(ticket_type="bee", title=TITLE_PARENT_BEE, hive_name=HIVE_BACKEND)
        parent_id = parent_result["ticket_id"]

        child1_id = (await _create_ticket(
            ticket_type="t1", title="Child 1", parent=parent_id, hive_name=HIVE_BACKEND
        ))["ticket_id"]
        child2_id = (await _create_ticket(
            ticket_type="t1", title="Child 2", parent=parent_id, hive_name=HIVE_BACKEND
        ))["ticket_id"]

        parent = read_ticket(parent_id, file_path=get_ticket_path(parent_id, "bee", HIVE_BACKEND))
        assert child1_id in parent.children
        assert child2_id in parent.children



class TestCrossTypeDependencyValidation:
    """Tests for cross-type dependency rejection in _create_ticket and _update_ticket."""

    @pytest.mark.parametrize(
        "dep_field",
        [
            pytest.param("up_dependencies", id="up_deps"),
            pytest.param("down_dependencies", id="down_deps"),
        ],
    )
    async def test_create_ticket_rejects_cross_type_dependency(self, dep_field, hive_tier_config):
        """Creating a t1 ticket with a bee as a dependency returns error dict."""
        repo_root, hive_path, tier_config = hive_tier_config
        if "t1" not in tier_config:
            setup_child_tiers({"t1": ("Task", "Tasks")})

        bee_result = await _create_ticket(ticket_type="bee", title="Parent Bee", hive_name=HIVE_BACKEND)
        bee_id = bee_result["ticket_id"]  # type "bee" — cross-type for a t1 dep

        result = await _create_ticket(
            ticket_type="t1",
            title="Task with Cross-Type Dep",
            parent=bee_id,
            **{dep_field: [bee_id]},
            hive_name=HIVE_BACKEND,
        )
        assert result["status"] == "error"
        assert result["error_type"] == "invalid_dependency"
        assert "Cross-type dependency" in result["message"]

    @pytest.mark.parametrize(
        "dep_field",
        [
            pytest.param("up_dependencies", id="up_deps"),
            pytest.param("down_dependencies", id="down_deps"),
        ],
    )
    async def test_update_ticket_rejects_cross_type_dependency(self, dep_field, hive_tier_config):
        """Updating a t1 ticket with a bee as a dependency returns error dict."""
        repo_root, hive_path, tier_config = hive_tier_config
        if "t1" not in tier_config:
            setup_child_tiers({"t1": ("Task", "Tasks")})

        bee_result = await _create_ticket(ticket_type="bee", title="Parent Bee", hive_name=HIVE_BACKEND)
        bee_id = bee_result["ticket_id"]

        t1_result = await _create_ticket(
            ticket_type="t1", title="Task", parent=bee_id, hive_name=HIVE_BACKEND
        )
        t1_id = t1_result["ticket_id"]

        result = await _update_ticket(
            ticket_ids=t1_id,
            **{dep_field: [bee_id]},
            hive_name=HIVE_BACKEND,
        )
        assert result["status"] == "error"
        assert result["error_type"] == "invalid_dependency"
        assert "Cross-type dependency" in result["message"]



class TestParentRelationships:
    """Tests for parent and children fields during ticket creation and updates."""

    @pytest.mark.parametrize(
        "kwarg,value",
        [
            pytest.param("parent", "b.ABC", id="parent_param_removed"),
            pytest.param("children", ["t1.ABCD"], id="children_param_removed"),
        ],
    )
    async def test_update_ticket_rejects_parent_children_kwargs(self, kwarg, value, hive_tier_config):
        """update_ticket no longer accepts parent or children kwargs — passing them raises TypeError."""
        bee_id = (await _create_ticket(
            ticket_type="bee", title="Test Bee", hive_name=HIVE_BACKEND
        ))["ticket_id"]
        with pytest.raises(TypeError):
            await _update_ticket(ticket_ids=bee_id, **{kwarg: value})

    async def test_create_with_parent_then_update_other_fields_succeeds(self, hive_tier_config):
        """Creating ticket with parent, then updating non-relationship fields succeeds."""
        repo_root, hive_path, tier_config = hive_tier_config

        # Configure t1 if not present
        if "t1" not in tier_config:
            setup_child_tiers({"t1": ("Task", "Tasks")})

        # Create parent and child
        parent_result = await _create_ticket(
            ticket_type="bee", title="Parent Bee", hive_name=HIVE_BACKEND
        )
        parent_id = parent_result["ticket_id"]

        child_result = await _create_ticket(
            ticket_type="t1", title="Original Title", parent=parent_id, hive_name=HIVE_BACKEND
        )
        child_id = child_result["ticket_id"]

        # Update non-relationship fields should succeed
        await _update_ticket(
            ticket_ids=child_id,
            title="Updated Title",
            status="in_progress",
            tags=["updated", "test"],
            hive_name=HIVE_BACKEND,
        )

        # Verify updates applied
        child_ticket = read_ticket(child_id, file_path=get_ticket_path(child_id, "t1", HIVE_BACKEND))
        assert child_ticket.title == "Updated Title"
        assert child_ticket.status == "in_progress"
        assert "updated" in child_ticket.tags

        # Verify parent relationship unchanged
        assert child_ticket.parent == parent_id
        parent_ticket = read_ticket(parent_id, file_path=get_ticket_path(parent_id, "bee", HIVE_BACKEND))
        assert child_id in parent_ticket.children

    async def test_create_time_parent_bidirectional_sync_works(self, hive_tier_config):
        """Regression: Creating ticket with parent still updates parent's children array."""
        repo_root, hive_path, tier_config = hive_tier_config

        # Configure t1 if not present
        if "t1" not in tier_config:
            setup_child_tiers({"t1": ("Task", "Tasks")})

        # This test verifies create-time behavior is unchanged
        parent_result = await _create_ticket(
            ticket_type="bee", title="Parent", hive_name=HIVE_BACKEND
        )
        parent_id = parent_result["ticket_id"]

        child_result = await _create_ticket(
            ticket_type="t1", title="Child", parent=parent_id, hive_name=HIVE_BACKEND
        )
        child_id = child_result["ticket_id"]

        # Verify bidirectional sync worked at creation time
        child_ticket = read_ticket(child_id, file_path=get_ticket_path(child_id, "t1", HIVE_BACKEND))
        assert child_ticket.parent == parent_id

        parent_ticket = read_ticket(parent_id, file_path=get_ticket_path(parent_id, "bee", HIVE_BACKEND))
        assert child_id in parent_ticket.children

    async def test_update_dependencies_still_works(self, hive_tier_config):
        """Regression: Updating dependencies (not parent/children) still works after immutability change."""
        repo_root, hive_path, tier_config = hive_tier_config

        # Test requires t1 to be configured - set it up if not present
        from tests.helpers import setup_child_tiers
        if "t1" not in tier_config:
            setup_child_tiers({"t1": ("Task", "Tasks")})

        # Create bee parent for t1 tickets
        parent_result = await _create_ticket(ticket_type="bee", title="Parent Bee", hive_name=HIVE_BACKEND)
        parent_id = parent_result["ticket_id"]

        # Create three tickets
        ticket1 = await _create_ticket(ticket_type="t1", title="Task 1", parent=parent_id, hive_name=HIVE_BACKEND)
        ticket1_id = ticket1["ticket_id"]

        ticket2 = await _create_ticket(ticket_type="t1", title="Task 2", parent=parent_id, hive_name=HIVE_BACKEND)
        ticket2_id = ticket2["ticket_id"]

        ticket3 = await _create_ticket(ticket_type="t1", title="Task 3", parent=parent_id, hive_name=HIVE_BACKEND)
        ticket3_id = ticket3["ticket_id"]

        # Update ticket2 to depend on ticket1 and block ticket3
        await _update_ticket(
            ticket_ids=ticket2_id,
            up_dependencies=[ticket1_id],
            down_dependencies=[ticket3_id],
            hive_name=HIVE_BACKEND,
        )

        # Verify bidirectional dependency sync
        ticket2_data = read_ticket(ticket2_id, file_path=get_ticket_path(ticket2_id, "t1", HIVE_BACKEND))
        assert ticket1_id in ticket2_data.up_dependencies
        assert ticket3_id in ticket2_data.down_dependencies

        ticket1_data = read_ticket(ticket1_id, file_path=get_ticket_path(ticket1_id, "t1", HIVE_BACKEND))
        assert ticket2_id in ticket1_data.down_dependencies

        ticket3_data = read_ticket(ticket3_id, file_path=get_ticket_path(ticket3_id, "t1", HIVE_BACKEND))
        assert ticket2_id in ticket3_data.up_dependencies

