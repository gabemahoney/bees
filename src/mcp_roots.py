"""
MCP Roots Protocol Utilities

Utilities for extracting repository root from MCP client context
via the roots protocol. Split out from mcp_server.py so they can
be imported by tests without pulling in the full server.
"""

import logging
from pathlib import Path

from anyio import fail_after
from fastmcp import Context
from fastmcp.exceptions import NotFoundError
from mcp.shared.exceptions import McpError
from mcp.types import ClientCapabilities, RootsCapability

from .repo_utils import get_repo_root_from_path

logger = logging.getLogger(__name__)

ROOTS_LIST_TIMEOUT_SECONDS = 5


async def get_client_repo_root(ctx: Context) -> Path | None:
    """
    Extract repository root from MCP client context if client supports roots protocol.

    Bound the roots request to ROOTS_LIST_TIMEOUT_SECONDS (five seconds).
    On timeout, log a warning and return None so callers can fall back.
    The SDK discards late replies and may log an unknown-request-ID error;
    the session remains usable.

    Args:
        ctx: FastMCP Context object provided by MCP client

    Returns:
        First root as a Path if provided before the deadline; None for unsupported
        roots, an empty list, a timeout or a handled protocol error

    Example:
        >>> ctx = get_context()  # From MCP client
        >>> repo = await get_client_repo_root(ctx)
        >>> if repo:
        >>>     print(f"Client repo: {repo}")
        >>> else:
        >>>     print("No client root available")
    """
    # Unadvertised roots requests can wait forever on clients with no responder.
    if not ctx.session.check_client_capability(ClientCapabilities(roots=RootsCapability())):
        logger.info("Client did not advertise roots support")
        return None
    try:
        logger.info(f"Calling ctx.list_roots() - ctx type: {type(ctx)}, ctx: {ctx}")
        # Bound the request without cancelling the enclosing tool or session.
        with fail_after(ROOTS_LIST_TIMEOUT_SECONDS):
            roots = await ctx.list_roots()
        logger.info(f"ctx.list_roots() returned: {roots}")

        if not roots or len(roots) == 0:
            logger.warning("Client returned empty roots list")
            return None

        # Log all roots for debugging
        logger.info(f"Client provided {len(roots)} root(s):")
        for i, root in enumerate(roots):
            logger.info(f"  Root {i}: {root.uri}")

        # Take first root and convert FileUrl to Path
        first_root = roots[0]
        root_uri_str = str(first_root.uri)

        # Strip file:// prefix if present
        if root_uri_str.startswith("file://"):
            root_path = root_uri_str[7:]  # Remove "file://"
        else:
            root_path = root_uri_str

        logger.info(f"Using first root as client repo root: {root_path}")
        return Path(root_path)

    except TimeoutError:
        logger.warning("roots/list timed out after %s seconds", ROOTS_LIST_TIMEOUT_SECONDS)
        return None
    except (NotFoundError, McpError) as e:
        # Method not found (-32601) means client doesn't support roots
        # This is normal for clients that don't implement the roots protocol
        logger.info(f"Client doesn't support roots protocol - {type(e).__name__}: {e}")
        return None
    except Exception as e:
        # Catch any other exceptions to help debug
        logger.error(f"Unexpected error in get_client_repo_root: {type(e).__name__}: {e}")
        raise


async def resolve_repo_root(ctx: Context, explicit_root: str | None) -> Path:
    """
    Resolve repository root from MCP client context or explicit parameter.

    Tries the bounded client roots lookup first, even with an explicit root.
    If no client root is available (including a timeout), falls back to repo_root.
    If neither is available, raises error with clear instructions.

    Args:
        ctx: FastMCP Context object provided by MCP client
        explicit_root: Optional repo_root path used when no client root is available

    Returns:
        Path: Resolved repository root path

    Raises:
        ValueError: If neither roots protocol nor explicit_root are available

    Example:
        >>> # Roots protocol supported
        >>> resolved = await resolve_repo_root(ctx, None)
        >>> # Explicit param fallback
        >>> resolved = await resolve_repo_root(ctx, "/path/to/repo")
    """
    # Try Roots protocol first
    logger.info(f"resolve_repo_root called with explicit_root={explicit_root!r}")
    client_root = await get_client_repo_root(ctx)
    if client_root:
        repo_root = get_repo_root_from_path(client_root)
        logger.info(f"Resolved repo root from MCP client roots: {repo_root}")
        if explicit_root:
            logger.info(
                f"NOTE: explicit_root={explicit_root!r} was provided but ignored (roots protocol took priority)"
            )
        return repo_root

    # Roots not available, try explicit parameter
    if explicit_root:
        explicit_path = Path(explicit_root)
        logger.info(f"Resolved repo root from explicit parameter: {explicit_path}")
        return explicit_path

    # Neither available - raise error
    raise ValueError(
        "Your MCP client does not support the roots protocol. "
        "Please provide repo_root parameter when calling this tool."
    )


async def get_repo_root(ctx: Context | None) -> Path | None:
    """
    Find the project root from MCP client context.

    When called with MCP context, uses the bounded roots lookup. If roots are
    unsupported, empty, timed out or fail with a handled protocol error, returns
    None so the caller can choose a fallback. The server's working directory
    may differ from the client's, so it cannot serve as a fallback.

    Args:
        ctx: FastMCP Context object (optional, auto-injected by FastMCP)

    Returns:
        Path if repo root can be determined, None if roots protocol unavailable

    Raises:
        ValueError: If a root path cannot be determined (only when ctx is None)

    Example:
        >>> ctx = get_context()
        >>> repo_root = await get_repo_root(ctx)
        >>> if repo_root:
        >>>     print(repo_root)
        >>> else:
        >>>     # Handle roots protocol unavailable
    """
    if ctx:
        client_root = await get_client_repo_root(ctx)
        if client_root:
            repo_root = get_repo_root_from_path(client_root)
            logger.info(f"Using client repo root from MCP context: {repo_root}")
            return repo_root
        else:
            # No client root: unsupported, empty, timed out or a handled protocol error
            # Return None so caller can implement appropriate fallback
            # (We can't fall back to server's cwd since MCP server runs in different repo)
            logger.warning("MCP client doesn't support roots protocol or list_roots() failed")
            return None
    else:
        # No context (tests, CLI) - use cwd
        return get_repo_root_from_path(Path.cwd())
