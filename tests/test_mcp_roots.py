"""Tests for MCP roots protocol integration."""
import asyncio
import json
import os
import subprocess
import sys
from collections import deque
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import timedelta
from itertools import repeat
from pathlib import Path
from unittest.mock import Mock

import anyio
import pytest
from fastmcp import Client, Context
from fastmcp.client.transports import StdioTransport
from mcp import ClientSession, types
from mcp.shared.memory import create_client_server_memory_streams

from src import mcp_roots
from src.config import load_bees_config
from src.mcp_roots import get_client_repo_root, get_repo_root
from src.repo_context import repo_root_context


@asynccontextmanager
async def roots_reply_session(root, reply_mode, late_root):
    replies = ([("delayed", late_root), ("prompt", root)] if reply_mode == "delayed"
               else repeat((reply_mode, root)))
    async with scripted_roots_session(replies) as session:
        yield session


@asynccontextmanager
async def scripted_roots_session(replies, *, advertise_roots=True):
    """Run the real server/SDK, withholding roots replies at the transport boundary."""
    from src.mcp_server import mcp

    replies = iter(replies)
    reply_modes = deque()

    async def answer_roots(_ctx):
        mode, root = next(replies)
        reply_modes.append(mode)
        if mode == "error":
            return types.ErrorData(code=-32601, message="roots/list unavailable")
        return types.ListRootsResult(roots=[] if root is None else [types.Root(uri=root.as_uri())])

    # SDK 1.26 awaits callbacks in its receive loop. Holding the wire reply instead
    # lets it read tool results while the server experiences an unanswered roots/list.
    held_replies = []
    exception = None
    async with create_client_server_memory_streams() as (client_streams, server_streams):
        client_read, client_write = client_streams
        server_read, server_write = server_streams
        sdk_write, outgoing = anyio.create_memory_object_stream(1)

        async def relay_replies():
            async with outgoing:
                async for message in outgoing:
                    response = message.message.root
                    if (isinstance(response, types.JSONRPCResponse) and "roots" in response.result
                            or isinstance(response, types.JSONRPCError)):
                        mode = reply_modes.popleft()
                        if mode == "never":
                            continue
                        if mode == "delayed":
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
                    client_read, sdk_write,
                    list_roots_callback=answer_roots if advertise_roots else None,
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
            assert "repo_root" in str(result.content)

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


@pytest.fixture
def fast_roots_deadline(monkeypatch):
    monkeypatch.setattr(mcp_roots, "ROOTS_LIST_TIMEOUT_SECONDS", 0.1)


@pytest.fixture
def root_probe(fast_roots_deadline):
    """Expose each public helper through the bees server with a real MCP Context."""
    from src.mcp_server import mcp

    @mcp.tool(name="roots_regression_probe")
    async def probe(ctx: Context, operation: str = "resolve_repo_root", repo_root: str | None = None) -> dict:
        try:
            if operation == "resolve_repo_root":
                root = await mcp_roots.resolve_repo_root(ctx, repo_root)
            else:
                root = await mcp_roots.get_repo_root(ctx)
        except ValueError as error:
            return {"value_error": str(error)}
        return {"root": str(root) if root is not None else None}

    try:
        yield "roots_regression_probe"
    finally:
        mcp.local_provider.remove_tool("roots_regression_probe")


async def call_root_probe(client, tool, operation="resolve_repo_root", repo_root=None):
    result = await asyncio.wait_for(client.call_tool(tool, {
        "operation": operation, "repo_root": repo_root,
    }), timeout=3)
    assert not result.isError, result
    return result.structuredContent


def assert_roots_error(result, *, timed_out):
    """Check the distinguishable cause and fallback advice, without pinning prose."""
    message = result["value_error"].lower()
    assert "repo_root" in message, result
    is_timeout = "timed out" in message or "timeout" in message
    assert is_timeout == timed_out, result
    assert "root" in message, result
    if not timed_out:
        assert any(word in message for word in ("no roots", "support", "empty", "unavailable", "failed")), result


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_root", [False, True], ids=["no-explicit-root", "roots-beat-explicit"])
async def test_show_ticket_match_remembers_root_after_slow_reply(
    isolated_bees_env, fast_roots_deadline, explicit_root,
):
    """GH#51: a second show_ticket with match survives a slow roots/list reply."""
    helper = isolated_bees_env
    hive = helper.create_hive("remembered_roots")
    helper.write_config()
    helper.create_ticket(hive, "b.abc", "bee", "Remember me", body="1. one\n2. two\n3. three")
    replies = [("prompt", helper.base_path), ("delayed", helper.base_path)]
    async with scripted_roots_session(replies) as (client, release):
        first = await asyncio.wait_for(client.call_tool("show_ticket", {
            "ticket_ids": ["b.abc"], "match": r"(?-s:^1\. .*$)",
        }), timeout=3)
        assert not first.isError, first
        assert first.structuredContent["tickets"][0]["matches"] == ["1. one"]
        arguments = {"ticket_ids": ["b.abc"], "match": r"(?-s:^(1|3|5|9|11)\. .*$)"}
        if explicit_root:
            arguments["repo_root"] = str(helper.base_path.with_name(helper.base_path.name + "-wrong-scope"))
        second = await asyncio.wait_for(client.call_tool("show_ticket", arguments), timeout=3)
        assert not second.isError, second.content
        assert second.structuredContent["tickets"], second.structuredContent
        assert second.structuredContent["tickets"][0]["matches"] == ["1. one", "3. three"]
        await release()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["resolve_repo_root", "get_repo_root"])
@pytest.mark.parametrize("refresh", [False, True], ids=["first-root", "newest-root"])
async def test_slow_roots_reply_uses_latest_session_root(root_probe, tmp_path, operation, refresh):
    """A fresh successful reply replaces the root used on subsequent timeouts."""
    first, newest = tmp_path / "first root", tmp_path / "newest root"
    first.mkdir()
    newest.mkdir()
    replies = [("prompt", first)] + ([("prompt", newest)] if refresh else []) + [("delayed", first)]
    async with scripted_roots_session(replies) as (client, release):
        assert await call_root_probe(client, root_probe, operation) == {"root": str(first)}
        expected = newest if refresh else first
        if refresh:
            assert await call_root_probe(client, root_probe, operation) == {"root": str(newest)}
        assert await call_root_probe(
            client, root_probe, operation, repo_root=str(tmp_path / "explicit"),
        ) == {"root": str(expected)}
        await release()


@pytest.fixture
def stdio_root_workspace(tmp_path):
    """Colonize a space-named folder using an isolated CLI config and home."""
    folder = tmp_path / "my project"
    folder.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    config = tmp_path / "config.json"
    bees = Path(sys.executable).with_name("bees")
    child_env = {"HOME": str(home), "USERPROFILE": str(home), "PATH": os.environ.get("PATH", "")}
    setup = subprocess.run([
        str(bees), "colonize-hive", "--name", "h", "--path", str(folder / "h"),
        "--config", str(config),
    ], cwd=folder, env=child_env, capture_output=True, text=True, timeout=10)
    assert setup.returncode == 0, setup.stderr or setup.stdout
    assert json.loads(setup.stdout)["status"] == "success"
    transport = StdioTransport(
        command=str(bees), args=["serve", "--stdio", "--config", str(config)],
        env=child_env, cwd=str(tmp_path),
    )
    return folder, transport


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_root", [False, True], ids=["no-repo-root", "real-repo-root"])
@pytest.mark.parametrize("root_form", ["space", "remote", "nul", "non-file"])
async def test_root_uris_over_stdio(stdio_root_workspace, root_form, explicit_root):
    """Resolve real roots replies and write in the client's folder (b.dau)."""
    folder, transport = stdio_root_workspace
    uri = folder.as_uri()
    if root_form == "remote":
        uri = uri.replace("file://", "file://otherhost")
    elif root_form == "nul":
        uri += "%00tail"
    elif root_form == "non-file":
        uri = "https://example.com/root"

    async def unvalidated_roots(_ctx):
        return [types.Root.model_construct(uri=uri)]

    roots = [uri] if root_form != "non-file" else unvalidated_roots
    arguments = {"repo_root": str(folder)} if explicit_root else {}
    with anyio.fail_after(15):
        async with Client(transport, roots=roots, timeout=5) as client:
            listing = await client.call_tool("list_hives", arguments, raise_on_error=False)
            if root_form != "space" and not explicit_root:
                assert listing.is_error, listing
                reason = str(listing.content).lower()
                assert "repo_root" in reason
                assert any(word in reason for word in ("invalid", "local", "validation", "unusable"))
                return
            assert not listing.is_error, listing
            assert listing.data["hives"][0]["normalized_name"] == "h", listing
            created = await client.call_tool("create_ticket", {
                "ticket_type": "bee", "title": "URI regression", "hive": "h", **arguments,
            })
            assert created.data["status"] == "success", created
            ticket_id = created.data["ticket_id"]
            shown = await client.call_tool("show_ticket", {"ticket_ids": [ticket_id], **arguments})
            assert shown.data["tickets"][0]["title"] == "URI regression", shown
            if root_form == "space":
                refused = await client.call_tool("create_ticket", {
                    "ticket_type": "bee", "title": "Refuse URI repo_root", "hive": "h", "repo_root": uri,
                })
                assert refused.data["error_type"] == "repo_root_mismatch", refused
                assert refused.data["client_root"] == str(folder)


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_root", [False, True], ids=["missing-root", "explicit-root"])
@pytest.mark.parametrize("keep_a_open", [False, True], ids=["a-ended", "a-open"])
async def test_new_session_cannot_reuse_another_sessions_root(root_probe, tmp_path, explicit_root, keep_a_open):
    """A silent B cannot inherit A's root on the same running bees server."""
    root_a, root_b = tmp_path / "a", tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    async with AsyncExitStack() as sessions:
        client_a, _ = await sessions.enter_async_context(scripted_roots_session([("prompt", root_a)]))
        assert await call_root_probe(client_a, root_probe) == {"root": str(root_a)}
        if not keep_a_open:
            await sessions.aclose()
        client_b, _ = await sessions.enter_async_context(scripted_roots_session([("never", root_b)]))
        result = await call_root_probe(client_b, root_probe, repo_root=str(root_b) if explicit_root else None)
        if explicit_root:
            assert result == {"root": str(root_b)}
        else:
            assert_roots_error(result, timed_out=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["resolve_repo_root", "get_repo_root"])
async def test_concurrent_sessions_keep_separate_remembered_roots(root_probe, tmp_path, operation):
    """Two answered sessions retain different roots when both later time out."""
    root_a, root_b = tmp_path / "a", tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    async with scripted_roots_session([("prompt", root_a), ("delayed", root_a)]) as (client_a, release_a):
        async with scripted_roots_session([("prompt", root_b), ("delayed", root_b)]) as (client_b, release_b):
            for client, expected in ((client_a, root_a), (client_b, root_b)):
                assert await call_root_probe(client, root_probe, operation) == {"root": str(expected)}
            results = await asyncio.gather(
                call_root_probe(client_a, root_probe, operation),
                call_root_probe(client_b, root_probe, operation),
            )
            assert results == [{"root": str(root_a)}, {"root": str(root_b)}]
            await release_a()
            await release_b()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["unsupported", "empty", "error", "never"])
async def test_missing_roots_value_errors_distinguish_timeout(root_probe, mode):
    """No capability, empty roots and McpError differ from a first-call timeout."""
    async with scripted_roots_session(
        [(mode, None)], advertise_roots=mode != "unsupported",
    ) as (client, _):
        result = await call_root_probe(client, root_probe)
        assert_roots_error(result, timed_out=mode == "never")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["empty", "error"])
@pytest.mark.parametrize(
    "operation,explicit_root",
    [
        pytest.param("resolve_repo_root", True, id="resolve-explicit-fallback"),
        pytest.param("resolve_repo_root", False, id="resolve-value-error"),
        pytest.param("get_repo_root", False, id="get-none"),
    ],
)
async def test_non_timeout_failure_preserves_root_for_later_timeout(
    root_probe, tmp_path, mode, operation, explicit_root,
):
    """Empty/error replies bypass the remembered root but preserve it for a later timeout."""
    root_a, root_b = tmp_path / "a", tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    explicit = str(root_b) if explicit_root else None
    replies = [("prompt", root_a), (mode, None), ("never", root_a)]
    async with scripted_roots_session(replies) as (client, _):
        assert await call_root_probe(client, root_probe, operation) == {"root": str(root_a)}
        middle = await call_root_probe(client, root_probe, operation, repo_root=explicit)
        if operation == "get_repo_root":
            assert middle == {"root": None}
        elif explicit_root:
            assert middle == {"root": str(root_b)}
        else:
            assert_roots_error(middle, timed_out=False)
        assert await call_root_probe(client, root_probe, operation, repo_root=explicit) == {"root": str(root_a)}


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
