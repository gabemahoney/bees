"""Tests for MCP roots protocol integration."""
import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock

import anyio
import pytest
from mcp import ClientSession, types
from mcp.shared.memory import create_client_server_memory_streams

from src import mcp_roots
from src.config import load_bees_config
from src.mcp_repo_utils import get_client_repo_root, get_repo_root
from src.repo_context import repo_root_context


@asynccontextmanager
async def roots_reply_session(root, reply_mode, late_root):
    """Run the real server/SDK, withholding roots replies at the transport boundary."""
    from src.mcp_server import mcp

    async def answer_roots(_ctx):
        reply_root = late_root if reply_mode == "delayed" and first_roots_reply else root
        return types.ListRootsResult(roots=[types.Root(uri=reply_root.as_uri())])

    # SDK 1.26 awaits callbacks in its receive loop. Holding the wire reply instead
    # lets it read tool results while the server experiences an unanswered roots/list.
    held_replies = []
    first_roots_reply = True
    exception = None
    async with create_client_server_memory_streams() as (client_streams, server_streams):
        client_read, client_write = client_streams
        server_read, server_write = server_streams
        sdk_write, outgoing = anyio.create_memory_object_stream(1)

        async def relay_replies():
            nonlocal first_roots_reply
            async with outgoing:
                async for message in outgoing:
                    response = message.message.root
                    if isinstance(response, types.JSONRPCResponse) and "roots" in response.result:
                        if reply_mode == "never":
                            continue
                        if reply_mode == "delayed" and first_roots_reply:
                            first_roots_reply = False
                            held_replies.append(message)
                            continue
                    await client_write.send(message)

        async def release_late_reply():
            assert len(held_replies) == 1
            await client_write.send(held_replies.pop())
            # The ping follows the late reply on the same stream, so its response
            # proves the server consumed the reply before the next tool call.
            await asyncio.wait_for(client.send_ping(), timeout=3)

        async with anyio.create_task_group() as tasks, mcp._lifespan_manager():
            tasks.start_soon(
                mcp._mcp_server.run, server_read, server_write,
                mcp._mcp_server.create_initialization_options(),
            )
            tasks.start_soon(relay_replies)
            try:
                async with ClientSession(
                    client_read, sdk_write, list_roots_callback=answer_roots,
                    read_timeout_seconds=timedelta(seconds=3),
                ) as client:
                    await client.initialize()
                    try:
                        yield client, release_late_reply
                    except BaseException as error:
                        exception = error
            finally:
                tasks.cancel_scope.cancel()
        # Preserve assertion failures across AnyIO task-group cancellation.
        if exception is not None:
            raise exception


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply_mode,explicit_root",
    [
        pytest.param("never", False, id="never-missing-root"),
        pytest.param("never", True, id="never-explicit-root"),
        pytest.param("delayed", False, id="late-reply-session-survives"),
        pytest.param("prompt", False, id="prompt-baseline"),
    ],
)
async def test_roots_reply_deadline_over_sdk(isolated_bees_env, monkeypatch, caplog, reply_mode, explicit_root):
    """Real MCP show_ticket calls finish despite missing/late roots replies (b.zmx)."""
    # Real SDK replies cross several tasks; allow scheduling margin on shared CI.
    monkeypatch.setattr(mcp_roots, "ROOTS_LIST_TIMEOUT_SECONDS", 0.5, raising=False)
    helper = isolated_bees_env
    # A sibling lies outside the registered scope and cannot find the target.
    # Reusing the late response instead of requesting fresh roots must fail.
    late_root = helper.base_path.with_name(helper.base_path.name + "-late-root")
    late_root.mkdir()
    hive = helper.create_hive("roots_timeout")
    helper.write_config(child_tiers={"t1": ["Task", "Tasks"]})
    helper.create_ticket(hive, "b.abc", "bee", "Parent", children=["t1.abc.de"])
    helper.create_ticket(hive / "b.abc", "t1.abc.de", "t1", "Roots deadline", parent="b.abc")
    arguments = {"ticket_ids": ["t1.abc.de"]}
    if explicit_root:
        arguments["repo_root"] = str(helper.base_path)

    async with roots_reply_session(helper.base_path, reply_mode, late_root) as (client, release_late_reply):
        result = await asyncio.wait_for(client.call_tool("show_ticket", arguments), timeout=4)
        if reply_mode == "prompt" or explicit_root:
            assert not result.isError, result
            assert result.structuredContent["status"] == "success"
            assert result.structuredContent["tickets"][0]["ticket_id"] == "t1.abc.de", result
        else:
            assert result.isError, result
            assert "Please provide repo_root parameter" in str(result.content)

        if reply_mode != "prompt":
            assert any(
                "root" in record.message.lower()
                and ("timeout" in record.message.lower() or "timed out" in record.message.lower())
                for record in caplog.records
            ), caplog.text

        if reply_mode == "delayed":
            await release_late_reply()
            later = await asyncio.wait_for(client.call_tool("show_ticket", arguments), timeout=4)
            assert not later.isError, later
            assert later.structuredContent["tickets"][0]["ticket_id"] == "t1.abc.de", later


@pytest.mark.asyncio
async def test_get_client_repo_root_with_valid_context():
    """Test extracting repo root from context with roots."""
    ctx = Mock()
    mock_root = Mock()
    mock_root.uri = "file:///Users/test/projects/finance-tracker"

    # Mock the async list_roots method
    async def mock_list_roots():
        return [mock_root]

    ctx.list_roots = mock_list_roots

    result = await get_client_repo_root(ctx)
    assert result == Path("/Users/test/projects/finance-tracker")


@pytest.mark.asyncio
async def test_get_client_repo_root_returns_none_on_empty_roots():
    """Test returns None when client provides empty roots."""
    ctx = Mock()

    # Mock the async list_roots method returning empty list
    async def mock_list_roots():
        return []

    ctx.list_roots = mock_list_roots

    result = await get_client_repo_root(ctx)
    assert result is None


@pytest.mark.asyncio
async def test_get_client_repo_root_returns_none_on_none_roots():
    """Test returns None when client's list_roots returns None."""
    ctx = Mock()

    # Mock the async list_roots method returning None
    async def mock_list_roots():
        return None

    ctx.list_roots = mock_list_roots

    result = await get_client_repo_root(ctx)
    assert result is None


@pytest.mark.asyncio
async def test_get_repo_root_with_context():
    """Test get_repo_root uses context to find .git directory."""
    ctx = Mock()
    mock_root = Mock()
    # Use actual test repo path
    test_repo = Path(__file__).parent.parent
    mock_root.uri = f"file://{test_repo}"

    # Mock the async list_roots method
    async def mock_list_roots():
        return [mock_root]

    ctx.list_roots = mock_list_roots

    result = await get_repo_root(ctx)
    assert result == test_repo
    assert result is not None



@pytest.mark.asyncio
async def test_load_bees_config_with_repo_root():
    """Test load_bees_config uses explicit repo_root."""
    test_repo = Path(__file__).parent.parent

    # This should work with the test repo's actual config
    with repo_root_context(test_repo):
        config = load_bees_config()

    # Config might be None if no .bees/config.json exists yet, which is fine
    # The important thing is it doesn't raise an error about wrong directory
    assert config is None or hasattr(config, 'hives')



# Phase 2 Tests - Critical MCP Tools

@pytest.mark.asyncio
async def test_list_hives_uses_context():
    """Test that list_hives uses resolved_root to find hives."""
    from src.mcp_hive_ops import _list_hives

    test_repo = Path(__file__).parent.parent

    # Should use resolved_root to find hives
    with repo_root_context(test_repo):
        result = await _list_hives(resolved_root=test_repo)
    assert "status" in result
    # May have hives or not, but should succeed
    assert result["status"] == "success"


@pytest.mark.asyncio
async def test_create_ticket_uses_context():
    """Test that create_ticket uses repo_root_context."""
    from src.mcp_ticket_ops import _create_ticket

    test_repo = Path(__file__).parent.parent

    # Should use repo_root_context to find hive config
    # Returns error dict when hive doesn't exist, validating context was used
    # May return invalid_ticket_type (validate_ticket_type fails first) or hive_not_found
    with repo_root_context(test_repo):
        result = await _create_ticket(
            ticket_type="task",
            title="Test",
            hive_name="nonexistent_hive_for_test",
        )
    assert result["status"] == "error"
    assert result["error_type"] in ("hive_not_found", "invalid_ticket_type")


@pytest.mark.asyncio
async def test_colonize_hive_uses_context():
    """Test that colonize_hive uses repo_root to find repo root."""
    from src.mcp_hive_ops import colonize_hive_core

    test_repo = Path(__file__).parent.parent

    # Create a hive in the test repo
    hive_path = test_repo / "test_context_hive"
    hive_path.mkdir(exist_ok=True)

    try:
        with repo_root_context(test_repo):
            result = await colonize_hive_core(
                name="Test Context Hive",
                path=str(hive_path),
                repo_root=test_repo,
            )

        # Should succeed using context
        assert result["status"] == "success"
        assert result["normalized_name"] == "test_context_hive"

        # Clean up created hive
        import shutil
        if hive_path.exists():
            shutil.rmtree(hive_path)
    finally:
        # Cleanup
        import shutil
        if hive_path.exists():
            shutil.rmtree(hive_path)


# Phase 4 Tests - get_repo_root() Error Behavior

@pytest.mark.asyncio
@pytest.mark.needs_real_git_check
async def test_get_repo_root_uses_cwd_when_no_context():
    """Test get_repo_root falls back to cwd when ctx=None (for CLI/tests)."""
    # get_repo_root() is allowed to fall back to Path.cwd() when ctx=None
    # This is intentional for CLI and test usage, unlike get_config_path()
    # which was changed to require explicit repo_root
    result = await get_repo_root(ctx=None)
    # Should return the current working directory's git repo root
    # (which will be the bees repo since tests run from there)
    assert result is not None
    assert result == Path(__file__).parent.parent


@pytest.mark.asyncio
async def test_get_repo_root_returns_none_on_empty_roots():
    """Test get_repo_root returns None when context has empty roots."""
    ctx = Mock()

    # Mock list_roots to return empty list (client supports roots but none configured)
    async def mock_list_roots():
        return []

    ctx.list_roots = mock_list_roots

    # Should return None when roots are empty
    result = await get_repo_root(ctx=ctx)
    assert result is None


@pytest.mark.asyncio
async def test_get_repo_root_returns_none_on_none_roots():
    """Test get_repo_root returns None when context returns None roots."""
    ctx = Mock()

    # Mock list_roots to return None (client doesn't support roots protocol)
    async def mock_list_roots():
        return None

    ctx.list_roots = mock_list_roots

    # Should return None when roots protocol unavailable
    result = await get_repo_root(ctx=ctx)
    assert result is None


# Phase 5 Tests - MCP Functions Work With Context

@pytest.mark.asyncio
async def test_create_ticket_works_with_context():
    """Test _create_ticket works with repo_root_context."""
    from src.mcp_ticket_ops import _create_ticket

    test_repo = Path(__file__).parent.parent

    # Should work with repo_root_context
    # Returns error dict when hive doesn't exist, validating context was used
    # May return invalid_ticket_type (validate_ticket_type fails first) or hive_not_found
    with repo_root_context(test_repo):
        result = await _create_ticket(
            ticket_type="task",
            title="Test Task",
            hive_name="nonexistent_test_hive",
        )
    assert result["status"] == "error"
    assert result["error_type"] in ("hive_not_found", "invalid_ticket_type")


@pytest.mark.asyncio
async def test_show_ticket_works_with_context():
    """Test _show_ticket works with resolved_root."""
    from src.mcp_ticket_ops import _show_ticket

    test_repo = Path(__file__).parent.parent

    # Should work with resolved_root
    # Will return not_found for nonexistent ticket
    with repo_root_context(test_repo):
        result = await _show_ticket(
            ticket_ids=["b.zzz"],
            resolved_root=test_repo,
        )
    assert result["status"] == "success"
    assert "b.zzz" in result["not_found"]


@pytest.mark.asyncio
async def test_execute_freeform_query_works_with_context():
    """Test _execute_freeform_query works with resolved_root."""
    from src.mcp_query_ops import _execute_freeform_query

    test_repo = Path(__file__).parent.parent

    # Should work with resolved_root
    # Simple query that should execute successfully (needs stages key)
    with repo_root_context(test_repo):
        result = await _execute_freeform_query(
            query_yaml="stages:\n  - [type=bee]",
            resolved_root=test_repo,
        )

    # Should succeed and return proper structure
    assert "status" in result
    assert result["status"] == "success"
