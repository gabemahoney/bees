"""Core ticket creation, child tickets, ID format, tier rules and validation."""

from unittest.mock import patch

import pytest

from src.mcp_server import _create_ticket
from src.paths import get_ticket_path
from src.reader import read_ticket
from tests.helpers import setup_child_tiers
from tests.test_constants import (
    HIVE_BACKEND,
    TICKET_ID_NONEXISTENT,
    TITLE_TEST_BEE,
    TITLE_TEST_SUBTASK,
    TITLE_TEST_TASK,
)


class TestCreateBee:
    """Tests for creating bee tickets."""

    async def test_create_bee_without_parent_success(self, hive_tier_config):
        """Bee without parent succeeds with correct fields and file."""
        result = await _create_ticket(
            ticket_type="bee", title=TITLE_TEST_BEE,
            body="Test bee description", tags=["test", "bee"], hive_name=HIVE_BACKEND,
        )
        assert result["status"] == "success"
        assert "ticket_id" in result
        assert result["ticket_type"] == "bee"
        assert result["title"] == TITLE_TEST_BEE

        ticket_id = result["ticket_id"]
        # Verify new ID format: b.XXX (3 chars)
        assert ticket_id.startswith("b.")
        assert len(ticket_id) == 5  # "b." + 3 chars

        ticket_path = get_ticket_path(ticket_id, "bee", HIVE_BACKEND)
        assert ticket_path.exists()

        ticket = read_ticket(ticket_id, file_path=ticket_path)
        assert ticket.title == TITLE_TEST_BEE
        assert ticket.body == "Test bee description"
        assert "test" in ticket.tags

    async def test_create_bee_with_parent_fails(self, hive_tier_config):
        """Bee with parent returns error dict."""
        result = await _create_ticket(
            ticket_type="bee", title=TITLE_TEST_BEE, parent=TICKET_ID_NONEXISTENT, hive_name=HIVE_BACKEND
        )
        assert result["status"] == "error"
        assert result["error_type"] == "invalid_parent"
        assert "Bees cannot have a parent" in result["message"]

    async def test_create_bee_with_dependencies(self, hive_tier_config):
        """Bee with dependencies creates bidirectional links."""
        dep_result = await _create_ticket(ticket_type="bee", title="Dependency Epic", hive_name=HIVE_BACKEND)
        dep_id = dep_result["ticket_id"]

        result = await _create_ticket(
            ticket_type="bee", title=TITLE_TEST_BEE, up_dependencies=[dep_id], hive_name=HIVE_BACKEND
        )
        assert result["status"] == "success"
        ticket_id = result["ticket_id"]

        ticket = read_ticket(ticket_id, file_path=get_ticket_path(ticket_id, "bee", HIVE_BACKEND))
        assert dep_id in ticket.up_dependencies

        dep_ticket = read_ticket(dep_id, file_path=get_ticket_path(dep_id, "bee", HIVE_BACKEND))
        assert ticket_id in dep_ticket.down_dependencies



class TestCreateTicketCacheEviction:
    """Tests that _create_ticket evicts cache after writing."""

    async def test_create_bee_evicts_cache(self, hive_tier_config):
        """Cache is evicted for the new ticket ID after bee creation."""
        with patch("src.mcp_ticket_ops.cache") as mock_cache:
            result = await _create_ticket(
                ticket_type="bee", title="Cache Test", hive_name=HIVE_BACKEND,
            )
        assert result["status"] == "success"
        mock_cache.evict.assert_called_with(result["ticket_id"])

    @pytest.mark.parametrize("hive_tier_config", ["two_tier", "three_tier", "four_tier"], indirect=True)
    async def test_create_child_evicts_cache(self, hive_tier_config):
        """Cache is evicted for the new ticket ID after child tier creation."""
        parent = await _create_ticket(
            ticket_type="bee", title="Parent", hive_name=HIVE_BACKEND,
        )
        with patch("src.mcp_ticket_ops.cache") as mock_cache:
            result = await _create_ticket(
                ticket_type="t1", title="Child Cache Test",
                parent=parent["ticket_id"], hive_name=HIVE_BACKEND,
            )
        assert result["status"] == "success"
        mock_cache.evict.assert_called_with(result["ticket_id"])



class TestCreateChildTicket:
    """Tests for creating task and subtask tickets."""

    @pytest.mark.parametrize(
        "parent_type,child_type,child_title,child_desc,child_tags,expected_prefix,expected_len",
        [
            pytest.param(
                "bee", "t1", TITLE_TEST_TASK, "Task description", ["backend"], "t1.", 9, id="task_with_bee_parent"
            ),
            pytest.param(
                "t1", "t2", TITLE_TEST_SUBTASK, "Subtask description", None, "t2.", 12, id="subtask_with_task_parent"
            ),
        ],
    )
    async def test_create_child_with_parent_success(
        self,
        parent_type,
        child_type,
        child_title,
        child_desc,
        child_tags,
        expected_prefix,
        expected_len,
        hive_tier_config,
    ):
        """Child ticket with valid parent succeeds with bidirectional link."""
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
                ticket_type=parent_type, title=f"Parent {parent_type.capitalize()}", hive_name=HIVE_BACKEND,
            )
        else:
            # Parent is a child tier (like t1), so it needs a bee parent
            grandparent_result = await _create_ticket(
                ticket_type="bee", title="Grandparent Bee", hive_name=HIVE_BACKEND,
            )
            grandparent_id = grandparent_result["ticket_id"]
            parent_result = await _create_ticket(
                ticket_type=parent_type,
                title=f"Parent {parent_type.capitalize()}",
                parent=grandparent_id,
                hive_name=HIVE_BACKEND,
            )
        parent_id = parent_result["ticket_id"]

        child_kwargs = dict(
            ticket_type=child_type, title=child_title, parent=parent_id, body=child_desc, hive_name=HIVE_BACKEND
        )
        if child_tags:
            child_kwargs["tags"] = child_tags
        result = await _create_ticket(**child_kwargs)

        assert result["status"] == "success"
        child_id = result["ticket_id"]
        assert result["ticket_type"] == child_type

        # Verify new ID format
        assert child_id.startswith(expected_prefix)
        assert len(child_id) == expected_len

        child = read_ticket(child_id, file_path=get_ticket_path(child_id, child_type, HIVE_BACKEND))
        assert child.parent == parent_id

        parent = read_ticket(parent_id, file_path=get_ticket_path(parent_id, parent_type, HIVE_BACKEND))
        assert child_id in parent.children

    @pytest.mark.parametrize(
        "ticket_type,title,parent,expected_error",
        [
            pytest.param(
                "t1",
                TITLE_TEST_TASK,
                TICKET_ID_NONEXISTENT,
                "Parent ticket does not exist",
                id="task_nonexistent_parent",
            ),
            pytest.param(
                "t2", TITLE_TEST_SUBTASK, None, "t2 ticket must have t1 parent, got None", id="subtask_without_parent"
            ),
        ],
    )
    async def test_create_child_with_invalid_parent_fails(
        self, ticket_type, title, parent, expected_error, hive_tier_config,
    ):
        """Child ticket with invalid/missing parent returns error dict."""
        repo_root, hive_path, tier_config = hive_tier_config

        # Test requires ticket_type to be configured - set it up if not present
        from tests.helpers import setup_child_tiers
        if ticket_type == "t1" and "t1" not in tier_config:
            setup_child_tiers({"t1": ("Task", "Tasks")})
        elif ticket_type == "t2" and "t2" not in tier_config:
            setup_child_tiers({"t1": ("Task", "Tasks"), "t2": ("Subtask", "Subtasks")})
        kwargs = dict(ticket_type=ticket_type, title=title, hive_name=HIVE_BACKEND)
        if parent is not None:
            kwargs["parent"] = parent
        result = await _create_ticket(**kwargs)
        assert result["status"] == "error"
        assert expected_error in result["message"]



class TestIDFormatValidation:
    """Tests for validating new type-prefixed ID format across all tiers."""

    @pytest.mark.parametrize(
        "ticket_type,expected_prefix,expected_len,parent_type",
        [
            pytest.param("bee", "b.", 5, None, id="bee_format"),
            pytest.param("t1", "t1.", 9, "bee", id="task_format"),
            pytest.param("t2", "t2.", 12, "t1", id="subtask_format"),
        ],
    )
    async def test_ticket_id_format_for_all_tiers(
        self, ticket_type, expected_prefix, expected_len, parent_type, hive_tier_config
    ):
        """All tier types generate IDs with correct format: bee→b.XXX, t1→t1.XXXX, t2→t2.XXXXX."""
        repo_root, hive_path, tier_config = hive_tier_config

        # Test requires ticket_type to be configured - set it up if not present
        from tests.helpers import setup_child_tiers
        if ticket_type == "t1" and "t1" not in tier_config:
            setup_child_tiers({"t1": ("Task", "Tasks")})
        elif ticket_type == "t2" and "t2" not in tier_config:
            setup_child_tiers({"t1": ("Task", "Tasks"), "t2": ("Subtask", "Subtasks")})

        # Create parent if needed
        parent_id = None
        if parent_type:
            if parent_type == "bee":
                parent_result = await _create_ticket(
                    ticket_type=parent_type, title=f"Parent {parent_type}", hive_name=HIVE_BACKEND
                )
            else:
                # parent_type is a child tier (like t1), so it needs a bee parent
                grandparent_result = await _create_ticket(
                    ticket_type="bee", title="Grandparent Bee", hive_name=HIVE_BACKEND
                )
                grandparent_id = grandparent_result["ticket_id"]
                parent_result = await _create_ticket(
                    ticket_type=parent_type,
                    title=f"Parent {parent_type}",
                    parent=grandparent_id,
                    hive_name=HIVE_BACKEND,
                )
            parent_id = parent_result["ticket_id"]

        # Create ticket
        kwargs = {"ticket_type": ticket_type, "title": f"Test {ticket_type}", "hive_name": HIVE_BACKEND}
        if parent_id:
            kwargs["parent"] = parent_id

        result = await _create_ticket(**kwargs)

        assert result["status"] == "success"
        ticket_id = result["ticket_id"]

        # Verify ID format
        assert ticket_id.startswith(expected_prefix), f"Expected ID to start with {expected_prefix}, got {ticket_id}"
        assert len(ticket_id) == expected_len, (
            f"Expected ID length {expected_len}, got {len(ticket_id)} for {ticket_id}"
        )

        # Verify ticket exists and is readable
        ticket_path = get_ticket_path(ticket_id, ticket_type, HIVE_BACKEND)
        assert ticket_path.exists()
        ticket = read_ticket(ticket_id, file_path=ticket_path)
        assert ticket.id == ticket_id



class TestHierarchicalPrefix:
    """Tests verifying child IDs embed parent short ID as a prefix (SRD SR-9.1, SR-9.3)."""

    async def test_t1_id_embeds_parent_bee_short_id(self, hive_tier_config):
        """T1 ticket ID starts with parent bee's short ID."""
        setup_child_tiers({"t1": ("Task", "Tasks")})
        bee_result = await _create_ticket(ticket_type="bee", title="Parent Bee", hive_name=HIVE_BACKEND)
        bee_id = bee_result["ticket_id"]
        bee_short_id = bee_id.split(".", 1)[1]  # e.g., "abc" from "b.abc"

        t1_result = await _create_ticket(ticket_type="t1", title="Child Task", parent=bee_id, hive_name=HIVE_BACKEND)
        t1_id = t1_result["ticket_id"]
        t1_short_id = t1_id.split(".", 1)[1]  # e.g., "abcXY"

        assert t1_short_id.startswith(bee_short_id), (
            f"T1 short ID '{t1_short_id}' should start with bee short ID '{bee_short_id}'"
        )

    async def test_t2_id_embeds_parent_t1_short_id(self, hive_tier_config):
        """T2 ticket ID starts with parent T1's short ID."""
        setup_child_tiers({"t1": ("Task", "Tasks"), "t2": ("Subtask", "Subtasks")})
        bee_result = await _create_ticket(ticket_type="bee", title="Grandparent Bee", hive_name=HIVE_BACKEND)
        bee_id = bee_result["ticket_id"]

        t1_result = await _create_ticket(ticket_type="t1", title="Parent Task", parent=bee_id, hive_name=HIVE_BACKEND)
        t1_id = t1_result["ticket_id"]
        t1_short_id = t1_id.split(".", 1)[1]

        t2_result = await _create_ticket(ticket_type="t2", title="Child Subtask", parent=t1_id, hive_name=HIVE_BACKEND)
        t2_id = t2_result["ticket_id"]
        t2_short_id = t2_id.split(".", 1)[1]

        assert t2_short_id.startswith(t1_short_id), (
            f"T2 short ID '{t2_short_id}' should start with T1 short ID '{t1_short_id}'"
        )

    async def test_multiple_t1_children_all_embed_parent_prefix(self, hive_tier_config):
        """Multiple T1 children under same bee all embed parent's short ID (SRD SR-9.3)."""
        setup_child_tiers({"t1": ("Task", "Tasks")})
        bee_result = await _create_ticket(ticket_type="bee", title="Parent", hive_name=HIVE_BACKEND)
        bee_id = bee_result["ticket_id"]
        bee_short_id = bee_id.split(".", 1)[1]

        for i in range(5):
            t1_result = await _create_ticket(ticket_type="t1", title=f"Task {i}", parent=bee_id, hive_name=HIVE_BACKEND)
            t1_short_id = t1_result["ticket_id"].split(".", 1)[1]
            assert t1_short_id.startswith(bee_short_id), (
                f"T1 short ID '{t1_short_id}' should start with bee short ID '{bee_short_id}'"
            )



class TestValidation:
    """Tests for input validation and error handling."""

    @pytest.mark.parametrize(
        "title,expected_error",
        [
            pytest.param("", "Ticket title cannot be empty", id="empty_title"),
            pytest.param("   ", "Ticket title cannot be empty", id="whitespace_only_title"),
        ],
    )
    async def test_invalid_title_fails(self, title, expected_error, hive_tier_config):
        """Empty or whitespace-only title returns error dict."""
        result = await _create_ticket(ticket_type="bee", title=title, hive_name=HIVE_BACKEND)
        assert result["status"] == "error"
        assert result["error_type"] == "invalid_title"
        assert expected_error in result["message"]

    @pytest.mark.parametrize(
        "ticket_type,extra_assertion",
        [
            pytest.param("invalid", None, id="invalid_type"),
            pytest.param("epic", "Must be one of:", id="epic_type_renamed"),
        ],
    )
    async def test_invalid_ticket_type_fails(self, ticket_type, extra_assertion, hive_tier_config):
        """Invalid ticket_type returns error dict."""
        result = await _create_ticket(ticket_type=ticket_type, title=TITLE_TEST_BEE, hive_name=HIVE_BACKEND)
        error_msg = result["message"]
        assert result["status"] == "error"
        assert result["error_type"] == "invalid_ticket_type"
        assert "Invalid type:" in error_msg
        if extra_assertion:
            assert extra_assertion in error_msg



class TestDynamicTierTypes:
    """Tests for dynamic tier type validation from child_tiers config."""

    async def test_legacy_types_always_valid(self, hive_tier_config):
        """Legacy types 't1' and 't2' are valid when configured."""
        repo_root, hive_path, tier_config = hive_tier_config

        # Test requires t1 and t2 to be configured - set them up if not present
        from tests.helpers import setup_child_tiers
        if "t1" not in tier_config or "t2" not in tier_config:
            setup_child_tiers({"t1": ("Task", "Tasks"), "t2": ("Subtask", "Subtasks")})

        # Create bee parent for t1
        bee_result = await _create_ticket(ticket_type="bee", title="Parent Bee", hive_name=HIVE_BACKEND)
        bee_id = bee_result["ticket_id"]

        task_result = await _create_ticket(ticket_type="t1", title="Legacy Task", parent=bee_id, hive_name=HIVE_BACKEND)
        assert task_result["status"] == "success"

        subtask_result = await _create_ticket(
            ticket_type="t2", title="Legacy Subtask", parent=task_result["ticket_id"], hive_name=HIVE_BACKEND,
        )
        assert subtask_result["status"] == "success"

    async def test_undefined_tier_type_rejected(self, hive_tier_config):
        """Tier types not in child_tiers config return error dict."""
        result = await _create_ticket(ticket_type="t99", title="Invalid Tier", hive_name=HIVE_BACKEND)
        error_msg = result["message"]
        assert result["status"] == "error"
        assert result["error_type"] == "invalid_ticket_type"
        assert "Invalid type:" in error_msg
        assert "t99" in error_msg

    async def test_create_dynamic_tier_tickets_success(self, hive_tier_config):
        """T1 tier ticket creation succeeds when configured."""
        from src.paths import infer_ticket_type_from_id

        setup_child_tiers({"t1": ("Task", "Tasks")})

        bee_result = await _create_ticket(ticket_type="bee", title="Parent Bee", hive_name=HIVE_BACKEND)
        assert bee_result["status"] == "success"
        bee_id = bee_result["ticket_id"]
        assert infer_ticket_type_from_id(bee_id) == "bee"

        t1_result = await _create_ticket(
            ticket_type="t1", title="T1 Task", parent=bee_id,
            body="First tier ticket", tags=["tier1"], hive_name=HIVE_BACKEND,
        )
        assert t1_result["status"] == "success"
        t1_id = t1_result["ticket_id"]
        # New format: t1 tickets use "t1." prefix
        assert t1_id.startswith("t1.")

        t1_path = get_ticket_path(t1_id, "t1", HIVE_BACKEND)
        assert t1_path.exists(), f"T1 ticket file not found at {t1_path}"

        t1_ticket = read_ticket(t1_id, file_path=t1_path)
        assert t1_ticket.type == "t1"
        assert t1_ticket.title == "T1 Task"
        assert t1_ticket.parent == bee_id
        assert "tier1" in t1_ticket.tags
        assert infer_ticket_type_from_id(t1_id) == "t1"

    async def test_dynamic_tier_with_dependencies(self, hive_tier_config):
        """Dynamic tier tickets support dependencies with bidirectional sync."""
        setup_child_tiers({"t1": ("Task", "Tasks")})

        bee_id = (await _create_ticket(ticket_type="bee", title="Parent Bee", hive_name=HIVE_BACKEND))["ticket_id"]

        t1_blocking_id = (await _create_ticket(
            ticket_type="t1", title="Blocking Task", parent=bee_id, hive_name=HIVE_BACKEND
        ))["ticket_id"]

        t1_blocked_id = (await _create_ticket(
            ticket_type="t1", title="Blocked Task", parent=bee_id,
            up_dependencies=[t1_blocking_id], hive_name=HIVE_BACKEND,
        ))["ticket_id"]

        blocked_ticket = read_ticket(t1_blocked_id, file_path=get_ticket_path(t1_blocked_id, "t1", HIVE_BACKEND))
        assert t1_blocking_id in blocked_ticket.up_dependencies

        blocking_ticket = read_ticket(t1_blocking_id, file_path=get_ticket_path(t1_blocking_id, "t1", HIVE_BACKEND))
        assert t1_blocked_id in blocking_ticket.down_dependencies

    @pytest.mark.parametrize(
        "create_kwargs,expected_error",
        [
            pytest.param(
                dict(
                    ticket_type="t1",
                    title=TITLE_TEST_TASK,
                    up_dependencies=[TICKET_ID_NONEXISTENT],
                    hive_name=HIVE_BACKEND,
                ),
                "Dependency ticket does not exist",
                id="nonexistent_dependency",
            ),
        ],
    )
    async def test_dependency_validation_fails(self, create_kwargs, expected_error, hive_tier_config):
        """Invalid dependency references return error dict."""
        repo_root, hive_path, tier_config = hive_tier_config

        # Test requires t1 to be configured - set it up if not present
        from tests.helpers import setup_child_tiers
        if "t1" not in tier_config:
            setup_child_tiers({"t1": ("Task", "Tasks")})

        # Create bee parent for t1 ticket
        parent_result = await _create_ticket(ticket_type="bee", title="Parent Bee", hive_name=HIVE_BACKEND)
        parent_id = parent_result["ticket_id"]

        # Add parent to create_kwargs
        create_kwargs["parent"] = parent_id

        result = await _create_ticket(**create_kwargs)
        assert result["status"] == "error"
        assert expected_error in result["message"]

    async def test_circular_dependency_fails(self, hive_tier_config):
        """Circular dependency (same ticket in up and down) fails."""
        repo_root, hive_path, tier_config = hive_tier_config

        # Test requires t1 to be configured - set it up if not present
        from tests.helpers import setup_child_tiers
        if "t1" not in tier_config:
            setup_child_tiers({"t1": ("Task", "Tasks")})

        # Create bee parent for t1 tickets
        parent_result = await _create_ticket(ticket_type="bee", title="Parent Bee", hive_name=HIVE_BACKEND)
        parent_id = parent_result["ticket_id"]

        task_id = (
            await _create_ticket(ticket_type="t1", title="Existing Task", parent=parent_id, hive_name=HIVE_BACKEND)
        )["ticket_id"]

        result = await _create_ticket(
            ticket_type="t1", title=TITLE_TEST_TASK, parent=parent_id,
            up_dependencies=[task_id], down_dependencies=[task_id], hive_name=HIVE_BACKEND,
        )
        assert result["status"] == "error"
        assert result["error_type"] == "circular_dependency"
        assert "Circular dependency detected" in result["message"]



class TestEdgeCases:
    """Tests for edge cases and special scenarios."""

    async def test_create_ticket_with_all_optional_fields(self, hive_tier_config):
        """All optional fields populated correctly."""
        result = await _create_ticket(
            ticket_type="bee", title="Full Epic", body="Full description",
            tags=["label1", "label2"], status="in_progress", hive_name=HIVE_BACKEND,
        )
        assert result["status"] == "success"

        ticket = read_ticket(result["ticket_id"], file_path=get_ticket_path(result["ticket_id"], "bee", HIVE_BACKEND))
        assert ticket.title == "Full Epic"
        assert ticket.body == "Full description"
        assert len(ticket.tags) == 2
        assert ticket.status == "in_progress"

    @pytest.mark.parametrize(
        "title,body,verify_fn",
        [
            pytest.param("Minimal Epic", None, lambda t: t.title == "Minimal Epic", id="minimal_fields"),
            pytest.param(
                "Unicode Test: \u4f60\u597d \U0001f680",
                None,
                lambda t: t.title == "Unicode Test: \u4f60\u597d \U0001f680",
                id="unicode_title",
            ),
            pytest.param("Long Description Test", "x" * 10000, lambda t: len(t.body) == 10000, id="long_description"),
        ],
    )
    async def test_create_bee_with_special_content(self, title, body, verify_fn, hive_tier_config):
        """Bee tickets with special content variations."""
        kwargs = dict(ticket_type="bee", title=title, hive_name=HIVE_BACKEND)
        if body is not None:
            kwargs["body"] = body
        result = await _create_ticket(**kwargs)
        assert result["status"] == "success"
        ticket = read_ticket(result["ticket_id"], file_path=get_ticket_path(result["ticket_id"], "bee", HIVE_BACKEND))
        assert verify_fn(ticket)



class TestMultiTierEdgeCases:
    """Edge case tests for multi-tier configurations."""

    @pytest.mark.parametrize(
        "tier_config,tier_chain",
        [
            pytest.param(
                {"t1": ("Epic", "Epics"), "t2": ("Feature", "Features"), "t3": ("Story", "Stories")},
                [("t1", "T1 Epic"), ("t2", "T2 Feature"), ("t3", "T3 Story")],
                id="four_tier",
            ),
            pytest.param(
                {
                    "t1": ("Initiative", "Initiatives"),
                    "t2": ("Epic", "Epics"),
                    "t3": ("Feature", "Features"),
                    "t4": ("Task", "Tasks"),
                },
                [("t1", "T1"), ("t2", "T2"), ("t3", "T3"), ("t4", "T4")],
                id="five_tier",
            ),
        ],
    )
    async def test_create_tickets_with_deep_tier_config(self, tier_config, tier_chain, hive_tier_config):
        """Tickets created across multiple tier levels with correct parent-child links."""
        setup_child_tiers(tier_config)

        bee_result = await _create_ticket(ticket_type="bee", title="Root Bee", hive_name=HIVE_BACKEND)
        bee_id = bee_result["ticket_id"]
        assert bee_result["status"] == "success"

        parent_id = bee_id
        created_ids = []
        for tier_type, tier_title in tier_chain:
            result = await _create_ticket(
                ticket_type=tier_type, title=tier_title, parent=parent_id, hive_name=HIVE_BACKEND
            )
            assert result["status"] == "success"
            created_ids.append(result["ticket_id"])
            parent_id = result["ticket_id"]

        deepest_type, deepest_title = tier_chain[-1]
        deepest_ticket = read_ticket(
            created_ids[-1], file_path=get_ticket_path(created_ids[-1], deepest_type, HIVE_BACKEND)
        )
        assert deepest_ticket.title == deepest_title
        assert deepest_ticket.parent == created_ids[-2] if len(created_ids) > 1 else bee_id
        assert deepest_ticket.type == deepest_type

        for i in range(len(created_ids) - 1):
            ticket = read_ticket(
                created_ids[i], file_path=get_ticket_path(created_ids[i], tier_chain[i][0], HIVE_BACKEND)
            )
            expected_parent = created_ids[i - 1] if i > 0 else bee_id
            assert ticket.parent == expected_parent
            assert created_ids[i + 1] in ticket.children

    async def test_empty_child_tiers_allows_only_bee(self, hive_tier_config):
        """Empty child_tiers allows only bee, rejects t1."""
        setup_child_tiers({})

        # Bee should work
        assert (await _create_ticket(ticket_type="bee", title="Bee Only", hive_name=HIVE_BACKEND))[
            "status"
        ] == "success"

        # t1 should fail when child_tiers is empty
        result = await _create_ticket(ticket_type="t1", title="T1 Should Fail", hive_name=HIVE_BACKEND)
        error_msg = result["message"]
        assert result["status"] == "error"
        assert result["error_type"] == "invalid_ticket_type"
        assert "Invalid type:" in error_msg

    @pytest.mark.parametrize(
        "wrong_child_type,wrong_parent_type,parent_tier_idx,expected_error",
        [
            pytest.param("t2", "bee", None, "t2 ticket must have t1 parent, got bee", id="t2_with_bee_parent"),
            pytest.param("t3", "t1", 0, "t3 ticket must have t2 parent, got t1", id="t3_with_t1_parent"),
        ],
    )
    async def test_multi_tier_hierarchy_enforcement(
        self, wrong_child_type, wrong_parent_type, parent_tier_idx, expected_error, hive_tier_config,
    ):
        """Hierarchy rules enforced across all tier levels."""
        setup_child_tiers({"t1": ("Epic", "Epics"), "t2": ("Feature", "Features"), "t3": ("Story", "Stories")})

        bee_id = (await _create_ticket(ticket_type="bee", title="Bee", hive_name=HIVE_BACKEND))["ticket_id"]

        if wrong_parent_type == "bee":
            wrong_parent_id = bee_id
        else:
            wrong_parent_id = (
                await _create_ticket(ticket_type="t1", title="T1", parent=bee_id, hive_name=HIVE_BACKEND)
            )["ticket_id"]

        result = await _create_ticket(
            ticket_type=wrong_child_type, title=f"{wrong_child_type} with wrong parent",
            parent=wrong_parent_id, hive_name=HIVE_BACKEND,
        )
        assert result["status"] == "error"
        assert expected_error in result["message"]

