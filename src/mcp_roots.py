"""
MCP Roots Protocol Utilities

Utilities for extracting repository root from MCP client context
via the roots protocol. Split out from mcp_server.py so they can
be imported by tests without pulling in the full server.
"""

import logging
import os
from pathlib import Path
from urllib.parse import unquote_to_bytes, urlsplit
from weakref import WeakKeyDictionary

from anyio import fail_after, to_thread
from fastmcp import Context
from fastmcp.exceptions import NotFoundError
from mcp.server.session import ServerSession
from mcp.shared.exceptions import McpError
from mcp.types import ClientCapabilities, RootsCapability
from pydantic import ValidationError

from .repo_utils import get_repo_root_from_path

logger = logging.getLogger(__name__)

ROOTS_LIST_TIMEOUT_SECONDS = 5

# Keys are the actual SDK sessions, never client-supplied IDs or headers.
# Values must not retain the session, so closed sessions can be collected.
_session_roots: WeakKeyDictionary[ServerSession, Path] = WeakKeyDictionary()


def _root_uri_to_path(uri: str) -> Path | None:
    """Decode a local file URI to its POSIX path, preserving filename bytes."""
    try:
        parts = urlsplit(uri)
    except ValueError:
        return None
    if not parts.scheme:
        return Path(uri)
    if parts.scheme != "file" or parts.netloc.lower() not in ("", "localhost"):
        return None
    # An escaped slash cannot be part of a POSIX filename component.
    if "%2f" in parts.path.lower():
        return None
    decoded = os.fsdecode(unquote_to_bytes(parts.path))
    if "\x00" in decoded:
        return None
    path = Path(decoded)
    return path if path.is_absolute() else None


async def _lookup_client_repo_root(ctx: Context) -> tuple[Path | None, str | None]:
    """Return a live/session root, or the reason no root is available."""
    session = ctx.session
    if not session.check_client_capability(ClientCapabilities(roots=RootsCapability())):
        logger.info("Client did not advertise roots support")
        return None, "Your MCP client advertises no roots support."
    try:
        # Bound only the request, leaving the enclosing tool/session usable.
        with fail_after(ROOTS_LIST_TIMEOUT_SECONDS):
            roots = await ctx.list_roots()
    except TimeoutError:
        remembered_root = _session_roots.get(session)
        logger.warning(
            "roots/list timed out after %s seconds; %s",
            ROOTS_LIST_TIMEOUT_SECONDS,
            "using this session's earlier root" if remembered_root is not None else "no earlier root in this session",
        )
        if remembered_root is not None:
            return remembered_root, None
        return None, (
            f"roots/list timed out after {ROOTS_LIST_TIMEOUT_SECONDS} seconds "
            "with no earlier root in this session."
        )
    except ValidationError:
        logger.info("Client roots/list reply failed validation")
        return None, "Your MCP client's roots/list reply failed validation."
    except (NotFoundError, McpError) as error:
        logger.info("Client doesn't support roots protocol or roots/list failed: %s", error)
        return None, "Your MCP client's roots/list request failed with a roots error."

    if not roots:
        logger.warning("Client returned empty roots list")
        return None, "Your MCP client returned no roots."

    logger.info("Client provided %s root(s)", len(roots))
    root = _root_uri_to_path(str(roots[0].uri))
    if root is None:
        logger.info("Client's first root is not a valid local folder URI")
        return None, "Your MCP client's first root is not a valid local folder URI."
    logger.info("Using first root as client repo root: %s", root)
    _session_roots[session] = root
    return root, None


async def get_client_repo_root(ctx: Context) -> Path | None:
    """
    Extract repository root from MCP client context if client supports roots protocol.

    Bound the roots request to ROOTS_LIST_TIMEOUT_SECONDS (five seconds).
    On timeout, log a warning and reuse this session's latest successful root,
    or return None if this session has never supplied one. Live replies replace
    the remembered root; empty replies and protocol errors do not use it.
    Remembered roots expire with the SDK session; root-change notifications do
    not invalidate them.
    The SDK discards late replies and may log an unknown-request-ID error;
    the session remains usable.

    Args:
        ctx: FastMCP Context object provided by MCP client

    Returns:
        First root as a Path, including a remembered root on timeout; None for
        unsupported roots, an empty list, a first timeout or a protocol error

    Example:
        >>> ctx = get_context()  # From MCP client
        >>> repo = await get_client_repo_root(ctx)
        >>> if repo:
        >>>     print(f"Client repo: {repo}")
        >>> else:
        >>>     print("No client root available")
    """
    root, _ = await _lookup_client_repo_root(ctx)
    return root


async def resolve_repo_root(ctx: Context, explicit_root: str | None) -> Path:
    """
    Resolve repository root from MCP client context or explicit parameter.

    Tries the bounded client roots lookup first, even with an explicit root.
    On timeout, this session's latest successful root takes priority over an
    explicit root. If no client root is available, falls back to repo_root.
    If neither is available, raises an error distinguishing the lookup failure.
    Read adapters use this precedence unchanged. Write adapters must call
    check_repo_root_mismatch() on the result before authorizing or writing:
    a non-empty explicit root must name the same absolute folder as the live
    or remembered client root. Without a client root, the explicit fallback
    is returned unchanged and remains allowed.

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
    client_root, failure_reason = await _lookup_client_repo_root(ctx)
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
        f"{failure_reason} "
        "Please provide repo_root parameter when calling this tool."
    )


async def check_repo_root_mismatch(resolved_root: Path, explicit_root: str | None) -> dict | None:
    """Check a write's explicit root against resolve_repo_root()'s result.

    Its unchanged explicit fallback matches immediately, including relative
    paths used by clients without roots. A client root is always absolute.
    """
    if not explicit_root:
        return None
    explicit_path = Path(explicit_root)
    if explicit_path == resolved_root:
        return None
    if explicit_path.is_absolute():
        try:
            if (
                await to_thread.run_sync(explicit_path.resolve, False) == resolved_root
                or await to_thread.run_sync(explicit_path.samefile, resolved_root)
            ):
                return None
        except (OSError, RuntimeError, ValueError):
            # Missing or unresolvable paths cannot establish folder identity.
            pass
    return {
        "status": "error",
        "error_type": "repo_root_mismatch",
        "message": (
            f"Refused: repo_root '{explicit_root}' is not this MCP client's root '{resolved_root}'. "
            "Nothing was written. Writes use the client's own root: omit repo_root, "
            f"or open the client in '{explicit_root}' to write there."
        ),
        "client_root": str(resolved_root),
        "repo_root": explicit_root,
    }


async def get_repo_root(ctx: Context | None) -> Path | None:
    """
    Find the project root from MCP client context.

    When called with MCP context, uses the bounded roots lookup. On timeout,
    reuses this session's latest successful root. If roots are unsupported,
    empty, time out without an earlier root or fail with a handled protocol error,
    returns None so the caller can choose a fallback. The server's working
    directory may differ from the client's, so it cannot serve as a fallback.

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
            # No client root: unsupported, empty, first timeout or protocol error
            # Return None so caller can implement appropriate fallback
            # (We can't fall back to server's cwd since MCP server runs in different repo)
            logger.warning("MCP client doesn't support roots protocol or list_roots() failed")
            return None
    else:
        # No context (tests, CLI) - use cwd
        return get_repo_root_from_path(Path.cwd())
