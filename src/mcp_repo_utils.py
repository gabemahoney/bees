"""
MCP Repository Root Detection Utilities

Provides repository root detection functions used by MCP server operations.
Handles path resolution, extracting roots from MCP client context, and
coordinating fallback logic.
"""

from pathlib import Path

from .mcp_roots import (
    get_client_repo_root as get_client_repo_root,
)
from .mcp_roots import (
    get_repo_root as get_repo_root,
)
from .mcp_roots import (
    resolve_repo_root as resolve_repo_root,
)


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
