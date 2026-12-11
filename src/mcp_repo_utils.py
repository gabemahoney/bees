"""
MCP Repository Root Detection Utilities

Provides repository root detection functions used by MCP server operations.
Handles path resolution, extracting roots from MCP client context, and
coordinating fallback logic.
"""

import logging
from pathlib import Path

from fastmcp import Context

from .mcp_roots import get_client_repo_root

# Configure logging
logger = logging.getLogger(__name__)


def get_repo_root_from_path(start_path: Path) -> Path:
    """
    Return the resolved absolute path for the given start_path.

    Bees does not require a git repository and does not traverse the
    directory tree looking for one.

    Args:
        start_path: Path to resolve

    Returns:
        Path: Resolved absolute path of start_path

    Example:
        >>> repo_root = get_repo_root_from_path(Path('/Users/user/projects/myrepo/tickets'))
        >>> print(repo_root)
        /Users/user/projects/myrepo/tickets
    """
    return start_path.resolve()


async def resolve_repo_root(ctx: Context, explicit_root: str | None) -> Path:
    """
    Resolve repository root from MCP client context or explicit parameter.

    Tries the shared client roots lookup first, bounded to five seconds even
    with an explicit root. If no client root is available (including a timeout),
    falls back to repo_root. The shared lookup logs a warning on timeout.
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
    client_root = await get_client_repo_root(ctx)
    if client_root:
        repo_root = get_repo_root_from_path(client_root)
        logger.info(f"Resolved repo root from MCP client roots: {repo_root}")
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

    When called with MCP context, uses the shared bounded roots lookup. If roots
    are unsupported, empty, timed out or fail with a handled protocol error,
    returns None so the caller can choose a fallback. The server's working
    directory may differ from the client's, so it cannot serve as a fallback.

    Args:
        ctx: FastMCP Context object (optional, auto-injected by FastMCP)

    Returns:
        Path if repo root can be determined, None if roots protocol unavailable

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
