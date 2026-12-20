"""
Ticket CRUD Operations for Bees MCP Server

This module contains the core ticket create, read, update, and delete operations
extracted from mcp_server.py. These functions handle:
- Ticket creation (_create_ticket)
- Ticket updates (_update_ticket)
- Ticket deletion (_delete_ticket)
- Ticket retrieval (_show_ticket)

All operations include validation and error handling. Create and update operations include
bidirectional relationship sync. Delete operations use a two-phase bottom-up algorithm and
do not modify relationship fields in surviving tickets.
"""

import asyncio
import logging
import os
import re
import shutil
from dataclasses import asdict
from pathlib import Path
from typing import Any, Literal

from . import cache
from .archive_hints import ArchiveHint, lookup_archive_hints
from .builtin_resolvers import normalize_resolver_name, resolver_not_allowed_message
from .config import (
    _parse_child_tiers_data,
    _serialize_child_tiers,
    _validate_status_values,
    check_for_config_conflicts,
    check_schema_version,
    find_all_matching_scopes,
    find_matching_scope,
    hive_not_found_error,
    load_bees_config,
    load_global_config,
    no_hives_visible_message,
    resolve_child_tiers_for_hive,
    resolve_status_values_for_hive,
    update_global_config,
)
from .constants import BODY_MAX_LENGTH
from .id_utils import (
    classify_archive_id,
    is_ticket_id,
    is_valid_ticket_id,
    normalize_hive_name,
    parent_id_from_ticket_id,
    resolve_tier_info,
    ticket_type_from_prefix,
)
from .mcp_hive_ops import read_identity, write_identity
from .mcp_relationships import (
    _add_to_down_dependencies,
    _add_to_up_dependencies,
    _find_hive_for_ticket,
    _remove_child_from_parent,
    _remove_from_down_dependencies,
    _remove_from_up_dependencies,
    _update_bidirectional_relationships,
)
from .parser import ParseError
from .paths import (
    build_read_hive_collection,
    build_ticket_path_map,
    compute_ticket_path,
    get_ticket_path,
    hive_crossing_reason,
    infer_ticket_type_from_id,
    iter_ticket_files,
    walk_hive,
)
from .queen_write import queen_write_scope, select_write_archive_hives
from .reader import read_ticket
from .repo_context import get_repo_root
from .repo_utils import get_repo_root_from_path  # noqa: F401 - kept for monkeypatching in tests
from .ticket_factory import create_bee, create_child_tier
from .validator import ValidationError, validate_ticket_type
from .writer import TicketChangedError, write_ticket_file

# Logger
logger = logging.getLogger(__name__)

# Sentinel value for unset optional parameters
_UNSET: Literal["__UNSET__"] = "__UNSET__"


def _sanitize_escape_sequences(text: str) -> str:
    """Replace literal ``\\n`` / ``\\t`` sequences with a real newline / tab.

    Undoes double-escaping in inline body/chunk text (e.g. LLM JSON output).
    Apply only to inline content: file-sourced content (``--body-file``,
    ``--chunk-file``, ``body_file``, ``chunk_file``) is stored verbatim, so
    callers pass ``unescape_body=False`` / ``unescape_chunk=False`` to skip it.
    """
    return text.replace("\\n", "\n").replace("\\t", "\t")


def find_hive_for_ticket(ticket_id: str) -> str | None:
    """
    Scan all configured hives to find which one contains the given ticket.

    This is a fallback mechanism used when callers do not provide a hive_name parameter.
    Provides O(n) scanning across all hives to locate a ticket by its ID.

    Scans recursively for hierarchical storage pattern: {ticket_id}/{ticket_id}.md

    Args:
        ticket_id: The ticket ID to search for (e.g., 'b.Amx', 't1.X4F2')

    Returns:
        str: The hive name (normalized) if ticket found, None otherwise

    Example:
        >>> find_hive_for_ticket('b.Amx')
        'backend'
        >>> find_hive_for_ticket('nonexistent.id')
        None
    """
    config = load_bees_config()
    if not config or not config.hives:
        return None

    for hive_name, hive_config in config.hives.items():
        hive_path = Path(hive_config.path)
        try:
            if compute_ticket_path(ticket_id, hive_path).exists():
                return hive_name
        except ValueError:
            continue

    return None


def validate_parent_tier_relationship(
    ticket_type: str, parent_id: str | None, parent_type: str | None, hive_name: str | None = None
) -> bool:
    """
    Validate that parent ticket type matches expected tier hierarchy.

    Tier hierarchy rules:
    - bee (t0): No parent allowed
    - t1: Parent must be bee (t0)
    - t2: Parent must be t1
    - t3: Parent must be t2
    - etc.

    Args:
        ticket_type: Type of ticket being created (bee, t1, t2, etc.)
        parent_id: Parent ticket ID (can be None for bees)
        parent_type: Type of parent ticket (bee, t1, t2, etc.)
        hive_name: Optional hive name for per-hive child_tiers resolution

    Returns:
        True if validation passes

    Raises:
        ValueError: If parent type does not match expected tier for ticket_type
    """
    from .config import resolve_child_tiers_for_hive

    config = load_bees_config()

    # Bees cannot have parents (existing behavior)
    if ticket_type == "bee":
        if parent_id is not None:
            error_msg = "Bees cannot have a parent"
            logger.error(error_msg)
            raise ValueError(error_msg)
        return True

    # Resolve child_tiers based on hive_name
    if hive_name is not None:
        child_tiers = resolve_child_tiers_for_hive(hive_name, config)
    else:
        # When hive_name is None, use scope-level config.child_tiers
        # If config.child_tiers is None (not configured), default to {}
        child_tiers = config.child_tiers if config and config.child_tiers is not None else {}

    # For child tiers (t1, t2, t3...), validate against config
    if child_tiers and ticket_type in child_tiers:
        # Determine expected parent tier
        # t1 -> t0 (bee), t2 -> t1, t3 -> t2, etc.
        if ticket_type == "t1":
            expected_parent = "t0"  # t0 = bee
        else:
            # Extract tier number and calculate parent
            tier_num = int(ticket_type[1:])
            expected_parent = f"t{tier_num - 1}"

        # All child tiers require a parent
        if parent_type is None:
            expected_display = "bee" if expected_parent == "t0" else expected_parent
            error_msg = f"{ticket_type} ticket must have {expected_display} parent, got None"
            logger.error(error_msg)
            raise ValueError(error_msg)

        # Map t0 to "bee" for comparison
        actual_parent = "t0" if parent_type == "bee" else parent_type

        if actual_parent != expected_parent:
            # Format error message with user-friendly names
            expected_display = "bee" if expected_parent == "t0" else expected_parent
            actual_display = "bee" if parent_type == "bee" else parent_type
            error_msg = f"{ticket_type} ticket must have {expected_display} parent, got {actual_display}"
            logger.error(error_msg)
            raise ValueError(error_msg)

    return True


def _validate_dep_list(
    dep_ids: list[str],
    ticket_type: str,
    *,
    context_label: str | None = None,
) -> None:
    """Validate that all dependency ticket IDs exist and are the same type.

    Args:
        dep_ids: List of dependency ticket IDs to validate.
        ticket_type: Expected ticket type for all dependencies.
        context_label: Label used in cross-type error messages. Defaults to
            ``"ticket type '<ticket_type>'"``.

    Raises:
        ValueError: If a dependency does not exist or is the wrong type.
    """
    config = load_bees_config()
    hive_paths = [Path(hc.path) for hc in config.hives.values()] if config and config.hives else []
    for dep_id in dep_ids:
        dep_type = ticket_type_from_prefix(dep_id)
        if not any(compute_ticket_path(dep_id, hp).exists() for hp in hive_paths):
            error_msg = f"Dependency ticket does not exist: {dep_id}"
            logger.error(error_msg)
            raise ValueError(error_msg)
        if dep_type != ticket_type:
            subject = context_label if context_label else f"ticket type '{ticket_type}'"
            error_msg = (
                f"Cross-type dependency not allowed: {subject} "
                f"cannot depend on {dep_id} (type {dep_type})"
            )
            logger.error(error_msg)
            raise ValueError(error_msg)


def _validate_hive_path(hive_path: Path) -> None:
    """Validate that a hive path exists, is a directory, and is writable.

    Raises:
        ValueError: If the path cannot be resolved, does not exist, is not a
            directory, or is not writable.
    """
    try:
        hive_resolved_path = hive_path.resolve(strict=False)
    except (OSError, RuntimeError) as e:
        error_msg = f"Failed to resolve hive path '{hive_path}': {e}"
        logger.error(error_msg)
        raise ValueError(error_msg) from None

    if not hive_resolved_path.exists():
        error_msg = (
            f"Hive path does not exist: '{hive_resolved_path}'. "
            "Please create the directory before creating tickets."
        )
        logger.error(error_msg)
        raise ValueError(error_msg)

    if not hive_resolved_path.is_dir():
        error_msg = f"Hive path is not a directory: '{hive_resolved_path}'. Path must be a directory, not a file."
        logger.error(error_msg)
        raise ValueError(error_msg)

    if not os.access(hive_resolved_path, os.W_OK):
        error_msg = f"Hive directory is not writable: '{hive_resolved_path}'. Please check directory permissions."
        logger.error(error_msg)
        raise ValueError(error_msg)


def _priority_error(priority: Any, *, allow_unset: bool = False) -> dict[str, Any] | None:
    """Return an ``invalid_priority`` error dict unless priority is an integer or null.

    Accepts ``None`` and integers; with ``allow_unset`` also the ``_UNSET`` sentinel
    (omitted, update only). Booleans are rejected (``bool`` is an ``int`` subclass
    in Python), as are floats and strings.
    """
    if priority is None:
        return None
    if allow_unset and isinstance(priority, str) and priority == _UNSET:
        return None
    if isinstance(priority, int) and not isinstance(priority, bool):
        return None
    error_msg = f"Invalid priority {priority!r}: priority must be an integer or null"
    logger.error(error_msg)
    return {"status": "error", "error_type": "invalid_priority", "message": error_msg}


def _validate_status_value(status: str, normalized_hive: str, config=None) -> None:
    """Validate status against configured status_values for the hive."""
    status_values = resolve_status_values_for_hive(normalized_hive, config)
    if status_values is not None and status not in status_values:
        raise ValueError(f"Invalid status '{status}'. Must be one of: {', '.join(status_values)}")


@queen_write_scope(hive_param="hive_name")
async def _create_ticket(
    ticket_type: str,
    title: str,
    hive_name: str,
    body: str = "",
    parent: str | None = None,
    children: list[str] | None = None,
    up_dependencies: list[str] | None = None,
    down_dependencies: list[str] | None = None,
    tags: list[str] | None = None,
    status: str | None = None,
    reference_materials: list[dict] | None = None,
    resolved_root: Path | None = None,
    *,
    unescape_body: bool = True,
    priority: Any = None,
) -> dict[str, Any]:
    """
    Create a new ticket (bee or dynamic tier type).

    Args:
        ticket_type: Type of ticket to create - 'bee' or tier type (t1, t2, t3...) from child_tiers config.
        title: Title of the ticket (required)
        hive_name: Hive name determining storage location (required, e.g., "backend" stores in backend hive)
        body: Markdown body content of the ticket
        parent: Parent ticket ID (required for tier types, not allowed for bees)
        children: Must be null or empty; create children separately with parent set to this ticket's ID
        up_dependencies: List of ticket IDs that this ticket depends on (blocking tickets)
        down_dependencies: List of ticket IDs that depend on this ticket
        tags: List of tag strings
        status: Status of the ticket (e.g., 'open', 'in_progress', 'completed')
        reference_materials: Optional reference materials data
        resolved_root: Pre-resolved repo root path (injected by adapter)
        unescape_body: When True (inline body), expand literal ``\\n`` / ``\\t``
            sequences in ``body``. Pass False for file-sourced bodies, which are
            stored verbatim.
        priority: Optional integer priority (may be zero or negative). None means no
            priority; anything other than an integer (including a boolean) returns
            ``invalid_priority``.

    Returns:
        dict: Created ticket information including ticket_id

    Raises:
        ValueError: If ticket_type is invalid or validation fails
    """
    # Validate title is not empty
    if not title or not title.strip():
        error_msg = "Ticket title cannot be empty"
        logger.error(error_msg)
        return {"status": "error", "error_type": "invalid_title", "message": error_msg}

    # Validate priority before any write or relationship sync
    if (priority_err := _priority_error(priority)) is not None:
        return priority_err

    if children:
        return {
            "status": "error",
            "error_type": "invalid_children",
            "message": (
                "children must be null or empty. "
                "Create child tickets separately with parent set to this ticket's ID."
            ),
        }

    # Validate hive_name (required parameter)
    if not hive_name or not hive_name.strip():
        error_msg = "hive_name is required and cannot be empty"
        logger.error(error_msg)
        return {"status": "error", "error_type": "hive_not_found", "message": error_msg}

    # Check if hive_name contains at least one alphanumeric character
    if not re.search(r"[a-zA-Z0-9]", hive_name):
        error_msg = f"Invalid hive_name: '{hive_name}'. Hive name must contain at least one alphanumeric character"
        logger.error(error_msg)
        return {"status": "error", "error_type": "hive_not_found", "message": error_msg}

    if unescape_body:
        body = _sanitize_escape_sequences(body)

    # Check for config conflicts before proceeding
    conflict_error = check_for_config_conflicts(resolved_root)
    if conflict_error is not None:
        return conflict_error
    schema_error = check_schema_version()
    if schema_error is not None:
        return schema_error

    # Validate hive exists in config
    # Design Decision: create_ticket is STRICT and does not attempt hive recovery via scan_for_hive.
    # Rationale:
    #   - Write operations (create/update/delete) should be explicit and fail fast
    #   - Consistency: update_ticket and delete_ticket also fail fast without recovery attempts
    #   - scan_for_hive is a recovery mechanism for read operations, not normal write flows
    #   - Creating tickets requires explicit hive specification to avoid ambiguity
    # See docs/architecture/ for full architectural rationale
    normalized_hive = normalize_hive_name(hive_name)
    logger.info(f"create_ticket: Using repo root: {resolved_root}")

    # Check the hive before the ticket type: type validation needs the hive's tiers
    config = load_bees_config()
    logger.info(f"create_ticket: Config hives: {list(config.hives.keys()) if config else 'None'}")
    logger.info(f"create_ticket: Looking for hive: '{normalized_hive}'")
    if not config or normalized_hive not in config.hives:
        error = hive_not_found_error(
            f"Hive '{hive_name}' (normalized: '{normalized_hive}') not found in config.", resolved_root
        )
        logger.error(error["message"])
        return error

    # Validate ticket_type against config (supports tier IDs and friendly names)
    try:
        validate_ticket_type(ticket_type, normalized_hive)
    except ValidationError as e:
        return {"status": "error", "error_type": "invalid_ticket_type", "message": str(e)}

    # Resolve friendly names to canonical tier IDs (e.g. "Task" -> "t1")
    type_prefix, _ = resolve_tier_info(ticket_type, normalized_hive)
    if type_prefix == "b":
        ticket_type = "bee"
    else:
        ticket_type = type_prefix

    # Enforce bees-only hive restriction
    try:
        child_tiers = resolve_child_tiers_for_hive(normalized_hive, config)
    except ValueError as e:
        return {"status": "error", "error_type": "hive_not_found", "message": str(e)}
    if child_tiers == {} and ticket_type != "bee":
        return {
            "status": "error",
            "error_type": "invalid_ticket_type",
            "message": f"Hive '{hive_name}' is configured as bees-only. Only bee (t0) tickets can be created.",
        }

    # Validate hive path exists and is writable
    hive_path = Path(config.hives[normalized_hive].path)
    try:
        _validate_hive_path(hive_path)
    except ValueError as e:
        return {"status": "error", "error_type": "hive_not_found", "message": str(e)}

    # Validate parent-child tier hierarchy (basic validation before existence check)
    # This validates bee cannot have parent without needing to check if parent exists
    if ticket_type == "bee" and parent:
        error_msg = "Bees cannot have a parent"
        logger.error(error_msg)
        return {"status": "error", "error_type": "invalid_parent", "message": error_msg}

    # Validate parent ticket exists
    # Use a single stat on the deterministic path instead of reading/parsing YAML.
    # The type is encoded in the ID prefix (b.→bee, t1.→t1) and parents always
    # live in the same hive as their children.
    parent_type = None
    if parent:
        if not compute_ticket_path(parent, hive_path).exists():
            error_msg = f"Parent ticket does not exist: {parent}"
            logger.error(error_msg)
            return {"status": "error", "error_type": "invalid_parent", "message": error_msg}
        _prefix = parent.split(".", 1)[0]
        parent_type = "bee" if _prefix == "b" else _prefix

    # Validate parent-child tier hierarchy (full validation after parent type known)
    try:
        validate_parent_tier_relationship(ticket_type, parent, parent_type, normalized_hive)
    except ValueError as e:
        return {"status": "error", "error_type": "invalid_parent", "message": str(e)}

    # Validate dependency tickets exist
    if up_dependencies:
        try:
            _validate_dep_list(up_dependencies, ticket_type)
        except ValueError as e:
            return {"status": "error", "error_type": "invalid_dependency", "message": str(e)}

    if down_dependencies:
        try:
            _validate_dep_list(down_dependencies, ticket_type)
        except ValueError as e:
            return {"status": "error", "error_type": "invalid_dependency", "message": str(e)}

    # Check for circular dependencies
    if up_dependencies and down_dependencies:
        circular_deps = set(up_dependencies) & set(down_dependencies)
        if circular_deps:
            error_msg = (
                "Circular dependency detected: ticket cannot both depend on and be depended on "
                f"by the same tickets: {circular_deps}"
            )
            logger.error(error_msg)
            return {"status": "error", "error_type": "circular_dependency", "message": error_msg}

    # Validate status against configured status_values
    if status is not None:
        try:
            _validate_status_value(status, normalized_hive, config)
        except ValueError as e:
            return {"status": "error", "error_type": "invalid_status", "message": str(e)}
    elif (status_values := resolve_status_values_for_hive(normalized_hive, config)) is not None:
        return {
            "status": "error",
            "error_type": "status_required",
            "message": (
                "status is required when status_values are configured for this hive (pass --status). "
                f"Must be one of: {', '.join(status_values)}"
            ),
        }

    # Validate allowed_resolvers when reference_materials is provided
    if error := _reference_materials_error(
        reference_materials, hive_name, config.hives[normalized_hive].allowed_resolvers,
    ):
        return error

    # Call appropriate factory function based on ticket type
    try:
        if ticket_type == "bee":
            ticket_id, guid = create_bee(
                title=title,
                body=body,
                tags=tags,
                up_dependencies=up_dependencies,
                down_dependencies=down_dependencies,
                status=status,
                hive_name=hive_name,
                reference_materials=reference_materials,
                priority=priority,
            )
        else:
            # Handle dynamic tier types (t1, t2, t3, etc.)
            # These are validated by validate_ticket_type() against config.child_tiers
            # All child tiers require a parent, similar to task/subtask
            if parent is None:
                error_msg = f"{ticket_type} tickets require a parent"
                logger.error(error_msg)
                return {"status": "error", "error_type": "invalid_parent", "message": error_msg}

            ticket_id, guid = create_child_tier(
                ticket_type=ticket_type,
                title=title,
                parent=parent,
                body=body,
                tags=tags,
                up_dependencies=up_dependencies,
                down_dependencies=down_dependencies,
                status=status,
                hive_name=hive_name,
                priority=priority,
            )

        logger.info(f"Successfully created {ticket_type} ticket: {ticket_id}")
        cache.evict(ticket_id)

        # Update bidirectional relationships in related tickets
        _update_bidirectional_relationships(
            new_ticket_id=ticket_id,
            parent=parent,
            up_dependencies=up_dependencies,
            down_dependencies=down_dependencies,
            hive_name=normalized_hive,
        )

        return {
            "status": "success",
            "ticket_id": ticket_id,
            "ticket_type": ticket_type,
            "title": title,
            "guid": guid,
        }

    except Exception as e:
        import traceback

        logger.error(f"Failed to create {ticket_type} ticket: {e}")
        logger.error(f"Full traceback:\n{''.join(traceback.format_exc())}")
        return {"status": "error", "error_type": "create_failed", "message": str(e)}


def _apply_tag_ops(
    ticket: Any,
    add_tags: list[str] | None,
    remove_tags: list[str] | None,
) -> None:
    """Remove tags, then add tags in-place, so tags in both lists end up present."""
    if remove_tags:
        remove_set = set(dict.fromkeys(remove_tags))
        ticket.tags = [tag for tag in (ticket.tags or []) if tag not in remove_set]
    if add_tags:
        existing = set(ticket.tags or [])
        for tag in dict.fromkeys(add_tags):
            if tag not in existing:
                ticket.tags = (ticket.tags or []) + [tag]
                existing.add(tag)


def _log_raise(msg: str) -> None:
    """Log an error and raise ValueError."""
    logger.error(msg)
    raise ValueError(msg)


def _validate_deps(dep_ids: list[str], ticket_id: str, ticket_type: str) -> None:
    """Validate that all dependency IDs exist and match ticket_type."""
    config = load_bees_config()
    hive_paths = [Path(hc.path) for hc in config.hives.values()] if config and config.hives else []
    for dep_id in dep_ids:
        dep_type = ticket_type_from_prefix(dep_id)
        if not any(compute_ticket_path(dep_id, hp).exists() for hp in hive_paths):
            _log_raise(f"Dependency ticket does not exist: {dep_id}")
        if dep_type != ticket_type:
            _log_raise(
                f"Cross-type dependency not allowed: {ticket_id} (type {ticket_type}) "
                f"cannot depend on {dep_id} (type {dep_type})"
            )


def _check_deps_syncable(dep_ids: set[str]) -> None:
    """Raise ValueError unless every dependency resolves (type, hive) and reads, as the add helpers need."""
    for dep_id in sorted(dep_ids):
        dep_type = infer_ticket_type_from_id(dep_id)
        if not dep_type:
            _log_raise(f"Dependency ticket not found or unreadable: {dep_id}")
        dep_hive = _find_hive_for_ticket(dep_id)
        if not dep_hive:
            _log_raise(f"Dependency ticket hive not found: {dep_id}")
        try:
            read_ticket(dep_id, file_path=get_ticket_path(dep_id, dep_type, dep_hive))
        except (ParseError, ValidationError, FileNotFoundError) as e:
            _log_raise(f"Dependency ticket cannot be read: {dep_id}: {e}")


def _batch_update_field_error(**updates) -> dict[str, Any] | None:
    """Reject non-batchable fields without reading or writing any tickets."""
    for field_name in ("title", "body", "reference_materials", "tags", "up_dependencies", "down_dependencies"):
        if updates.get(field_name, _UNSET) is not _UNSET:
            return {
                "status": "error",
                "error_type": "invalid_field",
                "message": f"Field '{field_name}' is not supported for batch updates (list ticket_id)",
            }
    return None


def _update_ticket_preflight(ticket_ids, priority=_UNSET, **updates) -> dict[str, Any] | None:
    """Share request-wide validation between the core and queen batch routing."""
    if schema_error := check_schema_version():
        return schema_error
    if priority_error := _priority_error(priority, allow_unset=True):
        return priority_error
    if isinstance(ticket_ids, list) and ticket_ids:
        return _batch_update_field_error(**updates)
    return None


def _lookup_write_archive_hints(
    target_ids: list[str], hive_name: str | None, resolved_root: Path | None,
) -> list[ArchiveHint]:
    """Select hives and look up already eligible misses in a worker thread.

    Args:
        target_ids: Initially unresolved, eligible targets in input order.
        hive_name: Validated registered hive, or None for the current write view.
        resolved_root: Caller root, or None to use the request context.

    Returns:
        Shared lookup's wire-ready hints; non_bee_ids remains internal/unused.
        Selection OSError/ValueError (including ConfigLoadError) logs one warning
        and returns no hints. The shared lookup separately isolates archive
        filesystem/read failures and returns only confirmed matches.
    """
    try:
        searched_hives = select_write_archive_hives(hive_name, resolved_root)
    except (OSError, ValueError) as exc:
        logger.warning("Archive search selection failed: %s", exc)
        return []
    return lookup_archive_hints(target_ids, searched_hives).archive_hints


async def _add_write_archive_hints(
    result: dict[str, Any], target_ids: list[str], hive_name: str | None, resolved_root: Path | None,
) -> dict[str, Any]:
    """Add hints to a target-miss result after the caller's request-wide gates.

    Args:
        result: Existing answer to augment in place, without changing outcomes.
        target_ids: Report Slot IDs absent before mutation, in original order.
        hive_name: Validated registered hive, or None for current-view selection.
        resolved_root: Original caller root, with request-context fallback.

    Returns:
        The same result, with archive_hints only when nonempty. Ineligible IDs
        perform no selection or lookup; eligible IDs share one worker-thread
        selection and lookup. Callers own any permitted message replacements.
        Expected selection failures warn and leave the original result intact,
        as do archive lookup failures that produce no matches.
    """
    eligible = [tid for tid in target_ids if classify_archive_id(tid) != "other"]
    if eligible:
        hints = await asyncio.to_thread(_lookup_write_archive_hints, eligible, hive_name, resolved_root)
        if hints:
            result["archive_hints"] = hints
    return result


async def _missing_write_target(
    ticket_id: str, message: str, hive_name: str | None, resolved_root: Path | None,
) -> dict[str, Any]:
    """Return an initial ticket_not_found with optional archive hints.

    Args:
        ticket_id: Target that failed initial live resolution, before any read.
        message: Existing command message, retained verbatim.
        hive_name: Already validated registered hive, or None.
        resolved_root: Original caller root, or None for request-context fallback.

    Returns:
        The original error shape, plus nonempty archive_hints when matched.
        Expected archive selection failures warn and retain the original error;
        an unusable foreign registration does not prevent other matches.
    """
    result = {"status": "error", "error_type": "ticket_not_found", "message": message}
    return await _add_write_archive_hints(result, [ticket_id], hive_name, resolved_root)


def _find_live_write_hive(ticket_id: str) -> str | None:
    """Resolve a strict target ID without constructing paths for other forms.

    Args:
        ticket_id: Target ID as supplied, including long-form IDs or bare GUIDs.

    Returns:
        Its live hive name, or None. Invalid IDs still load the current config
        first, preserving configuration-error precedence over a target miss.

    Raises:
        ValueError: Configuration loading fails.
        OSError: A live lookup cannot inspect the target's path.
    """
    if is_valid_ticket_id(ticket_id):
        return find_hive_for_ticket(ticket_id)
    load_bees_config()
    return None


def _live_or_unreadable_target(ticket_id: str, hive_path: Path) -> bool:
    """Check a strict ID's initial presence without promoting I/O errors to misses.

    Args:
        ticket_id: A validated strict ticket ID.
        hive_path: Registered hive root from the selected live view.

    Returns:
        True for an existing or uninspectable path, False for absence. OSError
        is left to the command's existing operation path to report; a failed
        presence probe must never cause an archive hint.
    """
    try:
        return compute_ticket_path(ticket_id, hive_path).exists()
    except OSError:
        return True


def _snapshot_live_targets(ticket_ids: list[str], hive_paths: list[Path]) -> set[str]:
    """Snapshot requested live IDs before a batch changes any ticket.

    Args:
        ticket_ids: Original input IDs; only strict IDs enter path lookup.
        hive_paths: Selected live view's hive roots, in search order.

    Returns:
        Present or uninspectable IDs to exclude from archive lookup, including
        children that a later ancestor deletion removes. No subtree is walked.
    """
    return {
        tid for tid in ticket_ids if is_valid_ticket_id(tid)
        and any(_live_or_unreadable_target(tid, path) for path in hive_paths)
    }


def _update_batch_target(
    ticket_id: str, hive_name: str, ticket_path: Path | None, hive_path: Path | None,
    status: str | None, priority: Any, add_tags: list[str] | None, remove_tags: list[str] | None,
) -> None:
    """Read, validate and update one batch target within the per-ID error boundary.

    Args:
        ticket_id: Strict ticket ID to update.
        hive_name: Resolved registered hive name.
        ticket_path: Previously resolved live path, or None for a named hive.
        hive_path: Named hive root, used only when ticket_path is None.
        status: Replacement status, None to clear, or unchanged sentinel.
        priority: Validated replacement priority, None to clear, or unchanged.
        add_tags: Tags to add.
        remove_tags: Tags to remove before additions.

    Returns:
        None after a successful write and cache eviction.

    Raises:
        ValueError: Named target is missing or status validation fails.
        Exception: Read/write failures; the batch caller records them as failed.
    """
    if ticket_path is None:
        if hive_path is None or not compute_ticket_path(ticket_id, hive_path).exists():
            raise ValueError(f"Ticket does not exist: {ticket_id}")
        ticket_path = get_ticket_path(ticket_id, ticket_type_from_prefix(ticket_id), hive_name)
    ticket = read_ticket(ticket_id, file_path=ticket_path)
    if status is not _UNSET and status is not None:
        _validate_status_value(status, hive_name)
    if status is not _UNSET:
        ticket.status = status
    if priority != _UNSET:
        ticket.priority = priority
    _apply_tag_ops(ticket, add_tags, remove_tags)
    frontmatter_data = asdict(ticket)
    frontmatter_data.pop("body", None)
    write_ticket_file(
        ticket_id=ticket_id, ticket_type=ticket.type, frontmatter_data=frontmatter_data,
        body=ticket.body or "", hive_name=hive_name, file_path=ticket_path,
    )
    cache.evict(ticket_id)
    logger.info(f"Successfully updated ticket: {ticket_id}")


async def _update_ticket_batch(
    ticket_ids_raw: list[str],
    status: str | None | Literal["__UNSET__"],
    add_tags: list[str] | None,
    remove_tags: list[str] | None,
    title: str | None | Literal["__UNSET__"],
    body: str | None | Literal["__UNSET__"],
    reference_materials: list[dict] | None,
    tags: list[str] | None,
    up_dependencies: list[str] | None,
    down_dependencies: list[str] | None,
    hive_name: str | None,
    priority: Any = _UNSET,
    resolved_root: Path | None = None,
) -> dict[str, Any]:
    """Batch-update tickets after request-wide validation, preserving miss slots.

    Args:
        ticket_ids_raw: Target IDs; duplicate IDs are processed once.
        status: Replacement status or the unchanged sentinel.
        add_tags: Tags to add after reading each live ticket.
        remove_tags: Tags to remove before additions.
        title: Rejected when supplied for a nonempty batch.
        body: Rejected when supplied for a nonempty batch.
        reference_materials: Rejected when supplied for a nonempty batch.
        tags: Rejected when supplied for a nonempty batch.
        up_dependencies: Rejected when supplied for a nonempty batch.
        down_dependencies: Rejected when supplied for a nonempty batch.
        hive_name: Optional registered hive restricting live and archive search.
        priority: Validated replacement priority, None to clear, or unchanged.
        resolved_root: Caller root for archive selection, with context fallback.

    Returns:
        Existing updated/not_found/failed lists or request-wide error. Initially
        absent Report Slot IDs can add nonempty archive_hints. Only hinted
        named-hive failed reasons equal to 'malformed ticket ID' are replaced.
        Live validation/read/write failures never cause archive lookup.

    Raises:
        ValueError: Configuration loading fails before per-ticket processing.
        OSError: Initial no-hive live lookup fails; per-ticket errors stay failed.
    """
    if not ticket_ids_raw:
        return {"status": "success", "updated": [], "not_found": [], "failed": []}

    ticket_ids = list(dict.fromkeys(ticket_ids_raw))

    if field_error := _batch_update_field_error(
        title=title, body=body, reference_materials=reference_materials,
        tags=tags, up_dependencies=up_dependencies, down_dependencies=down_dependencies,
    ):
        return field_error

    # If hive_name provided, validate config once before the loop
    if hive_name:
        normalized_hive = normalize_hive_name(hive_name)
        config = load_bees_config()
        if not config or normalized_hive not in config.hives:
            return hive_not_found_error(f"Hive '{hive_name}' not found in configuration")
        hive_name = normalized_hive

    updated: list[str] = []
    not_found: list[str] = []
    failed: list[dict[str, str]] = []

    valid_ids = {tid for tid in ticket_ids if is_valid_ticket_id(tid)}

    # Build path map once if hive_name not provided (avoids per-ticket walks)
    if not hive_name:
        path_map = build_ticket_path_map(valid_ids)
        initially_live = set(path_map)
    else:
        path_map = None
        initially_live = _snapshot_live_targets(ticket_ids, [Path(config.hives[hive_name].path)])

    for tid in ticket_ids:
        if tid not in valid_ids:
            if hive_name:
                failed.append({"id": tid, "reason": "malformed ticket ID"})
            else:
                not_found.append(tid)
            continue

        # Resolve hive for this ticket
        if hive_name:
            resolved_hive = hive_name
            ticket_path = None
        else:
            if tid not in path_map:
                not_found.append(tid)
                continue
            resolved_hive, ticket_path = path_map[tid]

        try:
            _update_batch_target(
                tid, resolved_hive, ticket_path, Path(config.hives[hive_name].path) if hive_name else None,
                status, priority, add_tags, remove_tags,
            )
            updated.append(tid)

        except Exception as e:
            logger.error(f"Failed to update ticket {tid}: {e}")
            failed.append({"id": tid, "reason": str(e)})

    result = {"status": "success", "updated": updated, "not_found": not_found, "failed": failed}
    report_ids = set(not_found) | {failure["id"] for failure in failed}
    unresolved = [tid for tid in ticket_ids if tid in report_ids and tid not in initially_live]
    await _add_write_archive_hints(result, unresolved, hive_name, resolved_root)
    messages = {hint["id"]: hint["message"] for hint in result.get("archive_hints", [])}
    for failure in failed:
        if failure["id"] in messages and failure["reason"] == "malformed ticket ID":
            failure["reason"] = messages[failure["id"]]
    return result


def _reference_materials_error(
    reference_materials: list[dict] | None, hive_name: str, allowed_resolvers: list[str] | None,
) -> dict[str, Any] | None:
    """Validate supplied reference names against one hive policy before a write."""
    if reference_materials is None or allowed_resolvers is None:
        return None
    allowed_names = frozenset(normalize_resolver_name(name) for name in allowed_resolvers)
    for entry in reference_materials:
        if not isinstance(entry, dict):
            continue
        message = resolver_not_allowed_message(
            entry.get("resolver", "file-path"), hive_name, allowed_resolvers, allowed_names,
        )
        if message is not None:
            return {"status": "error", "error_type": "resolver_not_allowed", "message": message}
    return None


def _update_reference_materials_error(reference_materials: list[dict], hive_name: str) -> dict[str, Any] | None:
    """Preserve the live update's resolver allowlist validation at shallow nesting.

    Args:
        reference_materials: Supplied non-null reference entries.
        hive_name: Resolved live hive, whose allowlist applies.

    Returns:
        The existing resolver_not_allowed error for the first disallowed dict
        entry, otherwise None; non-dict entries retain their previous treatment.

    Raises:
        ValueError: Current configuration cannot be loaded.
    """
    config = load_bees_config()
    if not config or hive_name not in config.hives:
        return None
    return _reference_materials_error(reference_materials, hive_name, config.hives[hive_name].allowed_resolvers)


async def _update_ticket_single(
    ticket_id: str,
    title: str | None | Literal["__UNSET__"],
    body: str | None | Literal["__UNSET__"],
    up_dependencies: list[str] | None,
    down_dependencies: list[str] | None,
    tags: list[str] | None,
    add_tags: list[str] | None,
    remove_tags: list[str] | None,
    status: str | None | Literal["__UNSET__"],
    reference_materials: list[dict] | None,
    hive_name: str | None,
    resolved_root: Path | None,
    *,
    unescape_body: bool = True,
    priority: Any = _UNSET,
) -> dict[str, Any]:
    """Update a single ticket with any combination of fields.

    Args:
        ticket_id: Target ID as supplied; only strict IDs enter live lookup.
        title: Replacement title, or the unchanged sentinel.
        body: Replacement body, or the unchanged sentinel.
        up_dependencies: Replacement blocking dependencies, or unchanged.
        down_dependencies: Replacement dependent IDs, or unchanged.
        tags: Replacement tags, or unchanged.
        add_tags: Tags to add after replacement.
        remove_tags: Tags to remove before additions.
        status: Replacement status, or unchanged.
        reference_materials: Replacement references, or unchanged.
        hive_name: Optional registered hive restricting the search.
        resolved_root: Caller root for archive selection, with context fallback.
        unescape_body: Expand literal ``\\n`` / ``\\t`` when True; False stores
            file-sourced text verbatim.
        priority: Validated replacement priority, None to clear, or unchanged.

    Returns:
        Existing updated/not_found/failed success shape or structured error.
        Only initial ticket_not_found errors can gain nonempty archive_hints;
        their message is unchanged. A later live read failure gets no lookup.

    Raises:
        ValueError: Configuration or uncaught field/dependency validation fails.
        OSError: Live path discovery or a ticket write fails outside read handling.
    """
    # Resolve hive and validate ticket existence with a single config load.
    ticket_type = ticket_type_from_prefix(ticket_id)
    if hive_name:
        normalized_hive = normalize_hive_name(hive_name)
        _upd_config = load_bees_config()
        if not _upd_config or normalized_hive not in _upd_config.hives:
            return hive_not_found_error(f"Hive '{hive_name}' not found in configuration")
        hive_name = normalized_hive
        if not is_valid_ticket_id(ticket_id):
            return await _missing_write_target(
                ticket_id, f"Ticket not found in any configured hive: {ticket_id}", hive_name, resolved_root,
            )
        resolved_hive = hive_name
        _upd_hp = Path(_upd_config.hives[resolved_hive].path)
        if not compute_ticket_path(ticket_id, _upd_hp).exists():
            error_msg = f"Ticket does not exist: {ticket_id}"
            logger.error(error_msg)
            return await _missing_write_target(ticket_id, error_msg, hive_name, resolved_root)
    else:
        # find_hive_for_ticket already verifies existence via compute_ticket_path
        resolved_hive = _find_live_write_hive(ticket_id)
        if not resolved_hive:
            return await _missing_write_target(
                ticket_id, f"Ticket not found in any configured hive: {ticket_id}", hive_name, resolved_root,
            )

    # Read existing ticket
    ticket_path = get_ticket_path(ticket_id, ticket_type, resolved_hive)
    try:
        ticket = read_ticket(ticket_id, file_path=ticket_path)
    except FileNotFoundError:
        error_msg = f"Ticket file not found: {ticket_id}"
        logger.error(error_msg)
        return {"status": "error", "error_type": "ticket_not_found", "message": error_msg}
    except Exception as e:
        error_msg = f"Failed to read ticket {ticket_id}: {e}"
        logger.error(error_msg)
        return {"status": "error", "error_type": "read_error", "message": error_msg}

    # Validate relationship ticket IDs exist
    if up_dependencies is not _UNSET and up_dependencies is not None:
        try:
            _validate_deps(up_dependencies, ticket_id, ticket_type)
        except ValueError as e:
            return {"status": "error", "error_type": "invalid_dependency", "message": str(e)}

    if down_dependencies is not _UNSET and down_dependencies is not None:
        try:
            _validate_deps(down_dependencies, ticket_id, ticket_type)
        except ValueError as e:
            return {"status": "error", "error_type": "invalid_dependency", "message": str(e)}

    # Check for circular dependencies if both up and down are being updated
    if (
        up_dependencies is not _UNSET
        and up_dependencies is not None
        and down_dependencies is not _UNSET
        and down_dependencies is not None
    ):
        circular_deps = set(up_dependencies) & set(down_dependencies)
        if circular_deps:
            error_msg = (
                "Circular dependency detected: ticket cannot both depend on and be depended on "
                f"by the same tickets: {circular_deps}"
            )
            logger.error(error_msg)
            return {"status": "error", "error_type": "circular_dependency", "message": error_msg}

    # Update basic fields (non-relationship fields)
    if title is not _UNSET:
        if title is None or not title.strip():
            error_msg = "Ticket title cannot be empty"
            logger.error(error_msg)
            return {"status": "error", "error_type": "invalid_title", "message": error_msg}
        ticket.title = title

    if body is not _UNSET:
        # body can be None or empty string
        if body and unescape_body:
            body = _sanitize_escape_sequences(body)
        ticket.body = body or ""

    if tags is not _UNSET:
        # tags can be None (which means empty list)
        assert tags != _UNSET  # Type narrowing
        ticket.tags = tags if tags is not None else []

    if status is not _UNSET and status is not None:
        try:
            _validate_status_value(status, resolved_hive)
        except ValueError as e:
            return {"status": "error", "error_type": "invalid_status", "message": str(e)}

    if status is not _UNSET:
        ticket.status = status  # type: ignore[assignment]

    # priority is validated by _update_ticket; None clears it (the writer omits the key)
    if priority != _UNSET:
        ticket.priority = priority

    if reference_materials is not _UNSET and reference_materials is not None:
        if error := _update_reference_materials_error(reference_materials, resolved_hive):
            return error

    if reference_materials is not _UNSET:
        ticket.reference_materials = reference_materials

    # Apply add_tags / remove_tags
    _apply_tag_ops(ticket, add_tags, remove_tags)

    # Handle relationship updates with bidirectional consistency
    # Track old relationships to determine what changed
    old_up_deps = set(ticket.up_dependencies or [])
    old_down_deps = set(ticket.down_dependencies or [])

    # Update relationship fields if provided
    if up_dependencies is not _UNSET:
        assert up_dependencies != _UNSET  # Type narrowing
        ticket.up_dependencies = up_dependencies if up_dependencies is not None else []
    if down_dependencies is not _UNSET:
        assert down_dependencies != _UNSET  # Type narrowing
        ticket.down_dependencies = down_dependencies if down_dependencies is not None else []

    new_up_deps = set(ticket.up_dependencies or [])
    new_down_deps = set(ticket.down_dependencies or [])

    # Check every dependency being added can be synced before writing anything, so an error leaves no file changed
    try:
        if up_dependencies is not _UNSET:
            _check_deps_syncable(new_up_deps - old_up_deps)
        if down_dependencies is not _UNSET:
            _check_deps_syncable(new_down_deps - old_down_deps)
    except ValueError as e:
        return {"status": "error", "error_type": "invalid_dependency", "message": str(e)}

    # Write updated ticket
    frontmatter_data = asdict(ticket)
    # Remove body from frontmatter - it belongs in the body only
    frontmatter_data.pop("body", None)
    write_ticket_file(
        ticket_id=ticket_id,
        ticket_type=ticket_type,
        frontmatter_data=frontmatter_data,
        body=ticket.body or "",
        hive_name=resolved_hive,
    )
    cache.evict(ticket_id)

    # Sync bidirectional relationships
    try:
        # Handle up_dependencies changes
        if up_dependencies is not _UNSET:
            removed_up = old_up_deps - new_up_deps
            added_up = new_up_deps - old_up_deps

            for dep_id in removed_up:
                _remove_from_down_dependencies(ticket_id, dep_id)

            for dep_id in added_up:
                _add_to_down_dependencies(ticket_id, dep_id)

        # Handle down_dependencies changes
        if down_dependencies is not _UNSET:
            removed_down = old_down_deps - new_down_deps
            added_down = new_down_deps - old_down_deps

            for dep_id in removed_down:
                _remove_from_up_dependencies(ticket_id, dep_id)

            for dep_id in added_down:
                _add_to_up_dependencies(ticket_id, dep_id)
    except ValueError as e:
        logger.error(f"Failed to sync dependencies for {ticket_id}: {e}")
        return {"status": "error", "error_type": "invalid_dependency", "message": str(e)}

    logger.info(f"Successfully updated ticket: {ticket_id}")

    return {"status": "success", "updated": [ticket_id], "not_found": [], "failed": []}


@queen_write_scope(hive_param="hive_name", ticket_param="ticket_id")
async def _append_ticket_body(
    ticket_id: str,
    chunk: str,
    hive_name: str | None = None,
    resolved_root: Path | None = None,
    *,
    unescape_chunk: bool = True,
    line: bool = False,
) -> dict[str, Any]:
    """Append a chunk to an existing ticket's body.

    Hand-rolled append core: resolves the ticket via ``hive_name`` hint (or
    ``find_hive_for_ticket`` fallback), reads the existing ticket, concatenates
    ``existing_body + chunk`` exactly by default. With ``line=True``, it
    adds a newline before the chunk only if the nonempty body lacks one.
    It persists via ``write_ticket_file`` (atomic temp + rename),
    and evicts the cache. A nonempty append retains supported frontmatter
    fields, but drops unknown and deny-listed keys when rewriting the ticket.
    An empty chunk is a success no-op for an existing live ticket, leaving
    its file bytes and modification time unchanged.

    ``unescape_chunk`` expands literal ``\\n`` / ``\\t`` sequences in ``chunk``
    when True (inline chunk); pass False to append a file-sourced chunk
    verbatim.

    Never creates a new ticket or synchronizes bidirectional relationships.
    Supported fields other than ``body`` retain their values, subject to
    normal writer serialization (such as omitting unset priority).

    Args:
        ticket_id: Target ID; only strict IDs enter live path lookup.
        chunk: Text to append exactly after optional escape expansion.
        hive_name: Optional registered hive restricting live and archive search.
        resolved_root: Caller root for archive selection, with context fallback.
        unescape_chunk: Expand inline escapes when True; False stores verbatim.
        line: Start the chunk on a new line if the nonempty body lacks a newline.

    Return shape:
      - Success: ``{"status": "success", "appended": [ticket_id],
        "not_found": [], "failed": []}``
      - Ticket not found: ``{"status": "error",
        "error_type": "ticket_not_found", "message": ...}``
      - Hive hint unknown: ``{"status": "error",
        "error_type": "hive_not_found", "message": ...}``
      - Read failure: ``{"status": "error", "error_type": "read_error",
        "message": ...}``
      - Write failure: ``{"status": "error", "error_type": "write_error",
        "message": ...}``. Note: this diverges from
        ``_update_ticket_single``, which lets write exceptions propagate.
        See SR-7.5: a single failing chunk in a long append loop must
        return a structured error rather than crash the caller.

      Initial target misses may also carry nonempty ``archive_hints`` while
      retaining their message, even for an empty chunk. Later live read/write
      failures never trigger archive lookup. Unusable foreign registrations
      warn and are skipped; other archive selection OSError/ValueError failures
      warn and leave the original miss unchanged.

    Raises:
        ValueError: Configuration loading or live routing fails before archive
            selection; supplemental archive selection failures are isolated.
        OSError: Initial live path discovery fails outside read/write handling.
    """
    ticket_type = ticket_type_from_prefix(ticket_id)

    # Resolve hive + validate ticket existence (mirrors _update_ticket_single).
    if hive_name:
        normalized_hive = normalize_hive_name(hive_name)
        _app_config = load_bees_config()
        if not _app_config or normalized_hive not in _app_config.hives:
            return hive_not_found_error(f"Hive '{hive_name}' not found in configuration")
        hive_name = normalized_hive
        if not is_valid_ticket_id(ticket_id):
            return await _missing_write_target(
                ticket_id, f"Ticket not found in any configured hive: {ticket_id}", hive_name, resolved_root,
            )
        resolved_hive = hive_name
        _app_hp = Path(_app_config.hives[resolved_hive].path)
        if not compute_ticket_path(ticket_id, _app_hp).exists():
            error_msg = f"Ticket does not exist: {ticket_id}"
            logger.error(error_msg)
            return await _missing_write_target(ticket_id, error_msg, hive_name, resolved_root)
    else:
        resolved_hive = _find_live_write_hive(ticket_id)
        if not resolved_hive:
            return await _missing_write_target(
                ticket_id, f"Ticket not found in any configured hive: {ticket_id}", hive_name, resolved_root,
            )

    # SR-2.5: Empty-chunk is a success no-op. Skip the read, the write, and
    # the cache eviction entirely so the file on disk (including its mtime)
    # is byte-identical before and after the call. Existence checks above
    # already ran, so a not-found ticket with an empty chunk still returns
    # the ticket_not_found error per SR-7.3.
    if unescape_chunk:
        chunk = _sanitize_escape_sequences(chunk)
    if chunk == "":
        logger.info(f"Empty-chunk no-op append: {ticket_id}")
        return {
            "status": "success",
            "appended": [ticket_id],
            "not_found": [],
            "failed": [],
        }

    # Read existing ticket.
    ticket_path = get_ticket_path(ticket_id, ticket_type, resolved_hive)
    try:
        ticket = read_ticket(ticket_id, file_path=ticket_path)
    except FileNotFoundError:
        error_msg = f"Ticket file not found: {ticket_id}"
        logger.error(error_msg)
        return {"status": "error", "error_type": "ticket_not_found", "message": error_msg}
    except Exception as e:
        error_msg = f"Failed to read ticket {ticket_id}: {e}"
        logger.error(error_msg)
        return {"status": "error", "error_type": "read_error", "message": error_msg}

    body = ticket.body or ""
    separator = "\n" if line and body and not body.endswith("\n") else ""
    new_body = body + separator + chunk
    ticket.body = new_body

    # Serialize supported fields from the model; unknown and deny-listed keys
    # were filtered out by the reader and are dropped on this rewrite.
    frontmatter_data = asdict(ticket)
    frontmatter_data.pop("body", None)

    # SR-7.5: catch write failures and return a structured `write_error`
    # rather than letting the exception propagate. This is a DELIBERATE
    # divergence from `_update_ticket_single`, which still propagates write
    # exceptions. Do NOT "fix" this divergence — it exists so a single
    # failing chunk in a long append loop returns a structured error
    # instead of killing the caller. The atomic temp-file-plus-rename path
    # in `write_ticket_file` guarantees the on-disk file is unchanged on
    # failure.
    try:
        write_ticket_file(
            ticket_id=ticket_id,
            ticket_type=ticket_type,
            frontmatter_data=frontmatter_data,
            body=new_body,
            hive_name=resolved_hive,
        )
    except Exception as e:
        error_msg = f"Failed to write ticket {ticket_id}: {e}"
        logger.error(error_msg)
        return {"status": "error", "error_type": "write_error", "message": error_msg}

    cache.evict(ticket_id)

    logger.info(f"Successfully appended to ticket body: {ticket_id}")

    return {
        "status": "success",
        "appended": [ticket_id],
        "not_found": [],
        "failed": [],
    }


@queen_write_scope(hive_param="hive_name", ticket_param="ticket_id")
async def _edit_ticket_body(
    ticket_id: str,
    old: str,
    new: str,
    replace_all: bool = False,
    hive_name: str | None = None,
    resolved_root: Path | None = None,
) -> dict[str, Any]:
    """Replace exact, non-overlapping body matches with an optimistic write guard.

    Inputs are literal (no escape expansion). Only old/new payloads are capped;
    existing and resulting bodies may be longer. Missing/ambiguous matches and
    invalid inputs leave the file untouched. Other fields use normal serialization.
    Blocking work runs in one worker through to_thread, inheriting request context.
    Initial target misses may add location-only archive_hints; caller root and
    hive_name restrict the shared lookup. Archived tickets remain read-only.
    """
    for name, value in (("old", old), ("new", new)):
        if not isinstance(value, str):
            return {"status": "error", "error_type": "invalid_argument",
                    "message": f"{name} must be a string of at most {BODY_MAX_LENGTH} characters"}
        if len(value) > BODY_MAX_LENGTH:
            return {"status": "error", "error_type": "invalid_argument",
                    "message": (
                        f"{name} is {len(value)} characters, which exceeds the {BODY_MAX_LENGTH} "
                        "character per-argument cap (including --old-file/--new-file). "
                        f"Split the edit into calls of at most {BODY_MAX_LENGTH} characters per argument "
                        "(or match a shorter unique old), or replace the whole body with "
                        "update-ticket --body-file PATH (CLI) or update_ticket body_file (MCP)."
                    )}
    if not old or not isinstance(replace_all, bool):
        return {"status": "error", "error_type": "invalid_argument",
                "message": "old must be nonempty and replace_all must be a boolean"}

    return await asyncio.to_thread(_edit_ticket_body_sync, ticket_id, old, new, replace_all, hive_name, resolved_root)


def _resolve_body_edit_hive(
    ticket_id: str, hive_name: str | None, resolved_root: Path | None,
) -> str | dict[str, Any]:
    """Resolve a live edit target in the worker's inherited owning-scope view."""
    if hive_name:
        hive_name = normalize_hive_name(hive_name)
        config = load_bees_config()
        if not config or hive_name not in config.hives:
            return hive_not_found_error(f"Hive '{hive_name}' not found in configuration")
        resolved_hive = hive_name
        found = is_valid_ticket_id(ticket_id) and compute_ticket_path(
            ticket_id, Path(config.hives[resolved_hive].path),
        ).exists()
    else:
        resolved_hive = _find_live_write_hive(ticket_id)
        found = bool(resolved_hive)
    if not found:
        result = {"status": "error", "error_type": "ticket_not_found",
                  "message": f"Ticket not found in any configured hive: {ticket_id}"}
        if classify_archive_id(ticket_id) != "other":
            hints = _lookup_write_archive_hints([ticket_id], hive_name, resolved_root)
            if hints:
                result["archive_hints"] = hints
        return result
    return resolved_hive


def _edit_ticket_body_sync(
    ticket_id: str, old: str, new: str, replace_all: bool, hive_name: str | None,
    resolved_root: Path | None,
) -> dict[str, Any]:
    """Keep live lookup, snapshot, read, replacement and guarded write in one worker."""
    resolved_hive = _resolve_body_edit_hive(ticket_id, hive_name, resolved_root)
    if isinstance(resolved_hive, dict):
        return resolved_hive
    ticket_type = ticket_type_from_prefix(ticket_id)
    try:
        path = get_ticket_path(ticket_id, ticket_type, resolved_hive)
        # Snapshot before parsing so changes during the read are caught as well.
        original = path.read_bytes()
        ticket = read_ticket(ticket_id, file_path=path)
    except FileNotFoundError:
        return {"status": "error", "error_type": "ticket_not_found", "message": f"Ticket file not found: {ticket_id}"}
    except Exception as exc:
        return {"status": "error", "error_type": "read_error", "message": f"Failed to read ticket {ticket_id}: {exc}"}

    count = ticket.body.count(old)
    if count == 0 or (count > 1 and not replace_all):
        return {"status": "error", "error_type": "invalid_argument",
                "message": f"old matched {count} times; expected exactly one match unless replace_all is true"}
    body = ticket.body.replace(old, new, -1 if replace_all else 1)
    if body != ticket.body:
        frontmatter = asdict(ticket)
        frontmatter.pop("body")
        try:
            write_ticket_file(
                ticket_id, ticket_type, frontmatter, body, resolved_hive,
                file_path=path, expected_content=original,
            )
        except TicketChangedError as exc:
            return {"status": "error", "error_type": "concurrent_modification", "message": str(exc)}
        except Exception as exc:
            return {"status": "error", "error_type": "write_error",
                    "message": f"Failed to write ticket {ticket_id}: {exc}"}
    return {"status": "success", "updated": [ticket_id], "replacements": count, "not_found": [], "failed": []}


@queen_write_scope(
    hive_param="hive_name", ticket_param="ticket_ids", batch_result_key="updated", preflight=_update_ticket_preflight,
)
async def _update_ticket(
    ticket_ids: str | list[str],
    title: str | None | Literal["__UNSET__"] = _UNSET,
    body: str | None | Literal["__UNSET__"] = _UNSET,
    up_dependencies: list[str] | None = _UNSET,  # type: ignore[assignment]  # _UNSET sentinel; Literal excluded to prevent MCP schema conflict
    down_dependencies: list[str] | None = _UNSET,  # type: ignore[assignment]  # _UNSET sentinel; Literal excluded to prevent MCP schema conflict
    tags: list[str] | None = _UNSET,  # type: ignore[assignment]  # _UNSET sentinel; Literal excluded to prevent MCP schema conflict
    add_tags: list[str] | None = None,
    remove_tags: list[str] | None = None,
    status: str | None | Literal["__UNSET__"] = _UNSET,
    reference_materials: list[dict] | None = _UNSET,  # type: ignore[assignment]  # _UNSET sentinel
    hive_name: str | None = None,
    resolved_root: Path | None = None,
    *,
    unescape_body: bool = True,
    priority: Any = _UNSET,
) -> dict[str, Any]:
    """
    Update one or more existing tickets.

    Supports two call signatures:

    **Single update** (``ticket_ids`` is a ``str``):
        Updates one ticket with any combination of fields.
        Returns ``{"status": "success", "updated": [ticket_ids], "not_found": [], "failed": []}``.

    **Batch update** (``ticket_ids`` is a ``list[str]``):
        Updates multiple tickets applying status, priority, add_tags, and remove_tags to each.
        Non-batchable fields (``title``, ``body``, ``reference_materials``, ``tags``,
        ``up_dependencies``, ``down_dependencies``) return ``invalid_field`` if set.
        Returns ``{"status": "success", "updated": [...], "not_found": [...], "failed": [...]}``.
        An empty list returns success immediately with all arrays empty.

    Args:
        ticket_ids: ID of the ticket to update (str), or list of IDs for batch update (list[str])
        title: New title for the ticket (single mode only)
        body: New markdown body for the ticket (single mode only)
        up_dependencies: New list of blocking dependency ticket IDs (single mode only)
        down_dependencies: New list of dependent ticket IDs (single mode only)
        tags: New list of tags, full replace (single mode only)
        add_tags: Tags to add to the ticket (additive, deduplicates)
        remove_tags: Tags to remove from the ticket
        status: New status
        priority: New integer priority (single and batch). None clears it (removes the key);
            omitted leaves it unchanged. Anything other than an integer or None (including a
            boolean) returns ``invalid_priority`` with no write, in single and batch mode alike.
        reference_materials: New reference_materials data (arbitrary structured data, single mode only)
        hive_name: Optional hive name for O(1) lookup. If not provided, scans all hives.
        resolved_root: Pre-resolved repo root path (injected by adapter)
        unescape_body: When True (inline body), expand literal ``\\n`` / ``\\t``
            sequences in ``body``. Pass False for file-sourced bodies, which are
            stored verbatim. Only meaningful in single mode (batch mode rejects ``body``).

    Returns:
        dict: ``{"status": "success", "updated": [...], "not_found": [...], "failed": [...]}``,
        or the existing single/request-wide error shape. Initially unresolved
        targets may add nonempty ``archive_hints``. Only a hinted batch's
        named-hive ``malformed ticket ID`` failed reason is replaced; request-wide
        failures and live-ticket validation/read/write errors get no lookup.

    Raises:
        ValueError: Configuration loading or uncaught single-ticket validation fails.
        OSError: Uncaught live lookup or single-ticket write failure.

    Note:
        When updating dependencies, the change is automatically reflected
        bidirectionally in related tickets.
        Operation order per ticket: ``tags`` full-replace first, then ``remove_tags``,
        then ``add_tags``. If a tag appears in both ``add_tags`` and
        ``remove_tags``, it ends up present.
    """
    if error := _update_ticket_preflight(
        ticket_ids, priority=priority, title=title, body=body, reference_materials=reference_materials,
        tags=tags, up_dependencies=up_dependencies, down_dependencies=down_dependencies,
    ):
        return error
    if isinstance(ticket_ids, list):
        return await _update_ticket_batch(
            ticket_ids_raw=ticket_ids,
            priority=priority,
            status=status,
            add_tags=add_tags,
            remove_tags=remove_tags,
            title=title,
            body=body,
            reference_materials=reference_materials,
            tags=tags,
            up_dependencies=up_dependencies,
            down_dependencies=down_dependencies,
            hive_name=hive_name,
            resolved_root=resolved_root,
        )
    return await _update_ticket_single(
        ticket_id=ticket_ids,
        title=title,
        body=body,
        up_dependencies=up_dependencies,
        down_dependencies=down_dependencies,
        tags=tags,
        add_tags=add_tags,
        remove_tags=remove_tags,
        status=status,
        priority=priority,
        reference_materials=reference_materials,
        hive_name=hive_name,
        resolved_root=resolved_root,
        unescape_body=unescape_body,
    )


def _bulk_tier_sort_key(ticket_id: str) -> int:
    """Return sort key for tier ordering: b. = 0, t1. = 1, t2. = 2, etc."""
    prefix = ticket_id.split(".")[0]
    if prefix == "b":
        return 0
    if prefix.startswith("t") and prefix[1:].isdigit():
        return int(prefix[1:])
    return 999


def _collect_deletion_set(ticket_id: str, hive_name: str) -> list[str]:
    """Collect all ticket IDs in a subtree for bottom-up deletion.

    Walks the ticket's directory tree with walk_hive, entering only ticket-ID
    directories and skipping another hive nested in the subtree — no YAML
    parsing. Returns IDs ordered leaves-first so callers can delete without
    orphaning child directories.

    Args:
        ticket_id: Root ticket of the subtree to collect.
        hive_name: Hive that contains the ticket (used for path resolution).

    Returns:
        List of ticket IDs ordered for bottom-up deletion (leaves first,
        *ticket_id* last).

    Raises:
        ValueError: If the root ticket does not exist.
    """
    _del_config = load_bees_config()
    _del_hp = Path(_del_config.hives[hive_name].path) if _del_config and hive_name in _del_config.hives else None

    if _del_hp is None or not compute_ticket_path(ticket_id, _del_hp).exists():
        raise ValueError(f"Ticket does not exist: {ticket_id}")

    root_dir = compute_ticket_path(ticket_id, _del_hp).parent
    # The walk yields root_dir first, then descendants with each parent before its children
    descendants = [os.path.basename(dirpath) for dirpath, _dirs, _files in walk_hive(root_dir, is_ticket_id)][1:]

    # ticket_id is recorded even if its directory is already gone, for cache eviction
    return descendants[::-1] + [ticket_id]


def _clean_external_dependencies(deletion_ids: list[str], resolved_hive: str) -> None:
    """Remove deleted subtree from external tickets' dependency fields before deletion.

    For every ticket in *deletion_ids*, removes references to that ticket from
    the ``up_dependencies`` / ``down_dependencies`` arrays of tickets that are
    **outside** the deletion set.  Tickets inside the set are skipped (they are
    being deleted anyway).

    Args:
        deletion_ids: Ordered list of ticket IDs to be deleted (from
            ``_collect_deletion_set``).
        resolved_hive: Hive that contains all tickets in the deletion set.

    Raises:
        ValueError: If reading a ticket in the deletion set fails (other than
            FileNotFoundError), or if updating an external ticket fails (other
            than FileNotFoundError, which is silently skipped).
    """
    deletion_set = set(deletion_ids)
    _clean_config = load_bees_config()
    _clean_hp = (
        Path(_clean_config.hives[resolved_hive].path)
        if _clean_config and resolved_hive in _clean_config.hives
        else None
    )
    for tid in deletion_ids:
        t_type = ticket_type_from_prefix(tid)
        if _clean_hp is None or not compute_ticket_path(tid, _clean_hp).exists():
            continue

        t_path = get_ticket_path(tid, t_type, resolved_hive)
        try:
            ticket = read_ticket(tid, file_path=t_path)
        except FileNotFoundError:
            continue
        except Exception as e:
            error_msg = f"Failed to read ticket {tid} during dependency cleanup: {e}"
            logger.error(error_msg)
            raise ValueError(error_msg) from e

        for dep_id in (ticket.up_dependencies or []):
            if dep_id in deletion_set:
                continue
            try:
                _remove_from_down_dependencies(tid, dep_id)
            except FileNotFoundError:
                pass
            except Exception as e:
                error_msg = f"Failed to clean down_dependencies for {dep_id}: {e}"
                logger.error(error_msg)
                raise ValueError(error_msg) from e

        for dep_id in (ticket.down_dependencies or []):
            if dep_id in deletion_set:
                continue
            try:
                _remove_from_up_dependencies(tid, dep_id)
            except FileNotFoundError:
                pass
            except Exception as e:
                error_msg = f"Failed to clean up_dependencies for {dep_id}: {e}"
                logger.error(error_msg)
                raise ValueError(error_msg) from e

    logger.info(f"Cleanup phase complete: dependency references removed for {len(deletion_ids)} ticket(s)")


def _delete_one_core(
    ticket_id: str,
    resolved_hive: str,
    hive_path: Path | None,
    delete_with_dependencies: bool = False,
    skip_parent_cleanup: bool = False,
) -> str | None:
    """Delete a single ticket and its subtree atomically.

    Shared core logic used by both the single-delete and bulk-delete paths
    in ``_delete_ticket``.

    When ``delete_with_dependencies`` is True, first collects the full subtree
    and cleans external dependency references before deletion.  Otherwise
    deletes the root directory tree directly via ``shutil.rmtree``.

    Args:
        ticket_id: The ticket to delete.
        resolved_hive: Already-resolved hive name.
        hive_path: Path to the hive root directory (safety guard).
        delete_with_dependencies: Whether to clean external dependency
            references before deletion (default: False).

    Returns:
        The root ticket type string.

    Raises:
        ValueError: On any read/delete error, or before anything is changed
            when the ticket's directory holds another hive or lies inside one.
    """
    root_ticket_type = ticket_type_from_prefix(ticket_id)
    if hive_path is None or not compute_ticket_path(ticket_id, hive_path).exists():
        error_msg = f"Ticket does not exist: {ticket_id}"
        logger.error(error_msg)
        raise ValueError(error_msg)

    try:
        root_path = get_ticket_path(ticket_id, root_ticket_type, resolved_hive)
    except FileNotFoundError:
        logger.warning(f"Ticket directory already missing, skipping: {ticket_id}")
        return root_ticket_type

    root_dir = root_path.parent

    # Safety guard: never delete the hive root directory
    if hive_path and root_dir == hive_path:
        error_msg = f"Cannot delete hive root directory: {root_dir}"
        logger.error(error_msg)
        raise ValueError(error_msg)

    # Safety guard: never delete a directory of another hive nested in this one, or one holding such a hive
    reason = hive_crossing_reason(hive_path, root_dir, operation="delete")
    if reason is not None:
        error_msg = f"Cannot delete ticket {ticket_id}: {reason}"
        logger.error(error_msg)
        raise ValueError(error_msg)

    # ── Optional: dependency cleanup when configured ──────────────
    deletion_ids: list[str] | None = None
    if delete_with_dependencies:
        deletion_ids = _collect_deletion_set(ticket_id, resolved_hive)
        _clean_external_dependencies(deletion_ids, resolved_hive)

    # Compute parent from ticket ID for backlink cleanup (no I/O needed)
    parent_id = parent_id_from_ticket_id(ticket_id)

    # ── Atomic filesystem deletion ────────────────────────────────
    # Collect ticket IDs for cache eviction before rmtree removes the files
    if deletion_ids is not None:
        ids_to_evict = deletion_ids
    else:
        ids_to_evict = [ticket_file.stem for ticket_file in iter_ticket_files(root_dir)]

    try:
        shutil.rmtree(root_dir)
        for tid in ids_to_evict:
            cache.evict(tid)
        logger.info(f"Deleted ticket directory: {root_dir}")
    except FileNotFoundError:
        logger.warning(f"Directory already removed, skipping: {root_dir}")
    except Exception as e:
        error_msg = f"Failed to delete ticket directory {root_dir}: {e}"
        logger.error(error_msg)
        raise ValueError(error_msg) from e

    # ── Parent Backlink Cleanup ───────────────────────────────────
    if parent_id and not skip_parent_cleanup:
        try:
            _remove_child_from_parent(ticket_id, parent_id, hive_name=resolved_hive)
            logger.info(f"Removed {ticket_id} from parent {parent_id} children array")
        except FileNotFoundError:
            pass

    return root_ticket_type


def _validate_single_delete_id(ticket_id: str) -> None:
    """Keep single-delete miss errors without building paths from non-ticket IDs.

    Args:
        ticket_id: Target ID as supplied, before live path lookup.

    Returns:
        None for a strict ticket ID.

    Raises:
        ValueError: The existing deterministic-path error for dotless or
            nonnumeric prefixes, or 'Ticket does not exist' for other misses.
    """
    if is_valid_ticket_id(ticket_id):
        return
    if "." not in ticket_id:
        raise ValueError(f"Malformed ticket ID (no dot separator): {ticket_id!r}")
    prefix = ticket_id.partition(".")[0]
    if prefix != "b":
        int(prefix[1:])  # Preserve compute_ticket_path's malformed-prefix error.
    raise ValueError(f"Ticket does not exist: {ticket_id}")


async def _delete_ticket_single(
    ticket_id: str, hive_name: str | None, resolved_root: Path | None,
) -> dict[str, Any]:
    """Delete one string target after the entry point's schema check.

    Args:
        ticket_id: Single target ID as supplied.
        hive_name: Optional registered hive restricting live and archive search.
        resolved_root: Original caller root, with request-context fallback.

    Returns:
        Existing single success, hive_not_found, ticket_not_found or delete_failed
        answer. Only an initial miss may add nonempty archive_hints; only a hinted
        named-hive bare GUID replaces its malformed delete_failed message.

    Raises:
        ValueError: Configuration loading fails outside delete error handling.
        OSError: Uncaught initial live lookup or deletion failure.
    """
    if hive_name:
        resolved_hive = normalize_hive_name(hive_name)
        config = load_bees_config()
        if not config or resolved_hive not in config.hives:
            error = hive_not_found_error(f"Hive '{hive_name}' not found in configuration")
            logger.error(error["message"])
            return error
        hive_name = resolved_hive
    else:
        resolved_hive = _find_live_write_hive(ticket_id)
        if not resolved_hive:
            error_msg = f"Ticket not found in any configured hive: {ticket_id}"
            logger.error(error_msg)
            return await _missing_write_target(ticket_id, error_msg, hive_name, resolved_root)
        config = load_bees_config()

    hive_path = Path(config.hives[resolved_hive].path) if config else None
    delete_with_dependencies = load_global_config().get("delete_with_dependencies", False)
    initially_live = (
        _snapshot_live_targets([ticket_id], [hive_path] if hive_path else []) if hive_name else {ticket_id}
    )
    try:
        _validate_single_delete_id(ticket_id)
        root_ticket_type = _delete_one_core(ticket_id, resolved_hive, hive_path, delete_with_dependencies)
    except ValueError as e:
        result = {"status": "error", "error_type": "delete_failed", "message": str(e)}
        if ticket_id not in initially_live:
            await _add_write_archive_hints(result, [ticket_id], hive_name, resolved_root)
        if classify_archive_id(ticket_id) == "guid" and result.get("archive_hints"):
            result["message"] = result["archive_hints"][0]["message"]
        return result

    return {
        "status": "success", "ticket_id": ticket_id, "ticket_type": root_ticket_type,
        "message": f"Successfully deleted ticket {ticket_id}",
    }


@queen_write_scope(hive_param="hive_name", ticket_param="ticket_ids", batch_result_key="deleted")
async def _delete_ticket(
    ticket_ids: str | list[str],
    hive_name: str | None = None,
    resolved_root: Path | None = None,
) -> dict[str, Any]:
    """Delete one or more tickets and their subtrees.

    Supports two call signatures:

    **Single delete** (``ticket_ids`` is a ``str``):
        Deletes one ticket and its entire subtree atomically via
        ``shutil.rmtree``.  Returns ``{status, ticket_id, ticket_type, message}``.

    **Bulk delete** (``ticket_ids`` is a ``list[str]``):
        Iterates the list and applies the same algorithm to each ID.
        Returns ``{status, deleted, not_found, failed}``.
        An empty list returns success immediately with all arrays empty.

    Dependency cleanup is controlled by the global config key
    ``delete_with_dependencies`` (boolean, default ``False``).  When ``True``,
    external dependency references are removed from surviving tickets before
    the filesystem deletion.

    Args:
        ticket_ids: Single ticket ID (str) or list of ticket IDs (list[str]).
            When str, backward-compatible single-delete behavior.
            When list, bulk deletion of multiple independent tickets.
        hive_name: Optional hive name for O(1) lookup. If not provided, scans all hives.
        resolved_root: Pre-resolved repo root path (injected by adapter)

    Returns:
        Single mode (str input):
            dict with ``status``, ``ticket_id``, ``ticket_type``, and ``message`` keys.
        Bulk mode (list input):
            dict with ``status``, ``deleted``, ``not_found``, and ``failed`` keys.
        Initial target misses may add nonempty ``archive_hints``. Bulk hints
        apply only to not_found IDs absent before any deletion, in original
        input order; a child removed by an ancestor never gets a hint. Single
        errors keep their types/messages except the hinted named-hive bare-GUID
        malformed message, which becomes the shared archive message.

    Raises:
        ValueError: Configuration loading or uncaught parent-cleanup error.
        OSError: Uncaught live lookup, single deletion or parent-cleanup failure.
            Missing targets and caught operation failures retain structured errors.

    Note:
        When a ticket is deleted:
        - All child tickets are deleted (cascade behaviour)
        - The entire directory subtree under each ticket is removed atomically
        - Hive root directory is never deleted (safety guard)
        - A ticket whose directory holds another hive, or lies inside one, is not deleted (safety guard)
        - Dependency cleanup is opt-in via global config ``delete_with_dependencies: true``
    """
    schema_error = check_schema_version()
    if schema_error is not None:
        return schema_error
    # ── Routing: str → single-delete, list → bulk-delete ────
    if isinstance(ticket_ids, str):
        return await _delete_ticket_single(ticket_ids, hive_name, resolved_root)

    # ── Bulk-delete path (ticket_ids is list[str]) ───────────────
    if not ticket_ids:
        return {"status": "success", "deleted": [], "not_found": [], "failed": []}

    # Load config once for the entire bulk operation
    config = load_bees_config()
    if hive_name:
        normalized_hive = normalize_hive_name(hive_name)
        if not config or normalized_hive not in config.hives:
            return hive_not_found_error(f"Hive '{hive_name}' not found in configuration")
        hive_name = normalized_hive

    # Sort by tier so ancestors are processed before descendants.
    # This ensures a parent's rmtree removes child directories first;
    # children encountered afterwards land in not_found rather than failed.
    sorted_ids = sorted(ticket_ids, key=_bulk_tier_sort_key)
    delete_with_dependencies = load_global_config().get("delete_with_dependencies", False)
    hives = config.hives if config else {}
    hive_paths = [Path(hives[hive_name].path)] if hive_name else [Path(hive.path) for hive in hives.values()]
    initially_live = _snapshot_live_targets(ticket_ids, hive_paths)

    deleted: list[str] = []
    not_found: list[str] = []
    failed: list[dict[str, str]] = []
    # Track (child_id, resolved_hive) for batch parent cleanup after the loop
    deleted_with_hive: list[tuple[str, str]] = []

    for bulk_id in sorted_ids:
        if not is_valid_ticket_id(bulk_id):
            not_found.append(bulk_id)
            continue

        if hive_name:
            resolved_hive = hive_name
        else:
            resolved_hive = find_hive_for_ticket(bulk_id)
            if not resolved_hive:
                not_found.append(bulk_id)
                continue

        hive_path = Path(config.hives[resolved_hive].path) if config else None

        # If the ticket no longer exists on disk (removed by an ancestor's rmtree),
        # treat it as not_found rather than a failure.
        if hive_path is None or not compute_ticket_path(bulk_id, hive_path).exists():
            not_found.append(bulk_id)
            continue

        try:
            _delete_one_core(
                bulk_id, resolved_hive, hive_path, delete_with_dependencies, skip_parent_cleanup=True
            )
            deleted.append(bulk_id)
            deleted_with_hive.append((bulk_id, resolved_hive))
        except Exception as e:
            logger.error(f"Bulk delete failed for {bulk_id}: {e}")
            failed.append({"id": bulk_id, "reason": str(e)})

    # ── Batch parent backlink cleanup ────────────────────────────
    # Group deleted children by their parent so each parent is read/written once.
    parent_to_children: dict[tuple[str, str], list[str]] = {}
    for child_id, child_hive in deleted_with_hive:
        pid = parent_id_from_ticket_id(child_id)
        if pid:
            key = (pid, child_hive)
            parent_to_children.setdefault(key, []).append(child_id)

    for (pid, pid_hive), child_ids in parent_to_children.items():
        pid_type = ticket_type_from_prefix(pid)
        try:
            pid_path = get_ticket_path(pid, pid_type, pid_hive)
        except FileNotFoundError:
            continue
        parent_ticket = read_ticket(pid, file_path=pid_path)
        if not parent_ticket.children:
            continue
        for child_id in child_ids:
            if child_id in parent_ticket.children:
                parent_ticket.children.remove(child_id)
        frontmatter_data = asdict(parent_ticket)
        frontmatter_data.pop("body", None)
        write_ticket_file(
            ticket_id=pid,
            ticket_type=pid_type,
            frontmatter_data=frontmatter_data,
            body=parent_ticket.body or "",
            hive_name=pid_hive,
        )
        cache.evict(pid)
        logger.info(f"Batch removed {child_ids} from parent {pid} children array")

    result = {"status": "success", "deleted": deleted, "not_found": not_found, "failed": failed}
    unresolved = set(not_found) - initially_live
    archive_targets = [tid for tid in ticket_ids if tid in unresolved]
    return await _add_write_archive_hints(result, archive_targets, hive_name, resolved_root)


def _apply_show_ticket_archive_hints(result: dict[str, Any], archive_hints: list[ArchiveHint]) -> None:
    """Attach non-empty hints and update invalid-ID errors without moving entries."""
    if not archive_hints:
        return
    result["archive_hints"] = archive_hints
    hints_by_id = {hint["id"]: hint for hint in archive_hints}
    for error in result["errors"]:
        if error.get("error_type") == "invalid_ticket_id" and error["id"] in hints_by_id:
            error["reason"] = hints_by_id[error["id"]]["message"]
            error["error_type"] = "archived_ticket"


def _show_reference_policy(
    ticket_id: str, hive_name: str, ticket_path: Path, hive_collection: list[tuple[str, Any]],
) -> dict[str, Any]:
    """Snapshot policy from the registration that supplied this live ticket path.

    Queen collections can contain the same hive name in different scopes, so
    preserve lookup order and match the deterministic path as well as the name.
    """
    for name, hive_config in hive_collection:
        if name == hive_name and compute_ticket_path(ticket_id, Path(hive_config.path)) == ticket_path:
            allowed = hive_config.allowed_resolvers
            return {"allowed_resolvers": None if allowed is None else list(allowed), "hive_name": hive_name}
    raise RuntimeError(f"Cannot determine resolver policy for hive '{hive_name}'")


async def _show_ticket(
    ticket_ids: list[str], resolved_root: Path | None = None, *, match: str | None = None,
) -> dict[str, Any]:
    """
    Retrieve and return ticket data for one or more ticket IDs.

    Args:
        ticket_ids: List of ticket IDs to retrieve (e.g., ['b.Amx', 'b.Xyz'])
        resolved_root: Pre-resolved repo root path (injected by adapter)
        match: Optional Python regex, compiled with MULTILINE and DOTALL.
            Replaces body with matches: non-empty, non-overlapping full match
            texts in body order. None returns the full body. A ticket with no
            non-empty matches gets a per-ticket invalid_argument error.

    Returns:
        dict: Bulk response with ticket data
            {
                "status": "success",
                "tickets": [
                    {
                        "ticket_id": str,
                        "ticket_type": str,
                        "title": str,
                        "body": str,
                        "tags": list[str],
                        "parent": str | None,
                        "children": list[str] | None,
                        "up_dependencies": list[str] | None,
                        "down_dependencies": list[str] | None,
                        "ticket_status": str,
                        "created_at": str,
                        "schema_version": str,
                        "reference_materials": list | None,
                        "guid": str,
                        "priority": int | None  # null when unset; an invalid stored value is returned as read
                    },
                    ...
                ],
                "not_found": ["b.missing"],
                "errors": [{"id": "b.xxx", "reason": "reference resolver timed out: ..."}]
            }

        `archive_hints` is added at the top level only when non-empty. Its entries
        come from `src/archive_hints.py`: {"id": <ID as given>, "message": <string>,
        "matches": [{"hive": <registered hive name>, "path": <absolute file path>}]}.
        Archived ticket-ID misses stay in `not_found`.

        An optional top-level `message` explains an empty searched hive collection
        when at least one valid-format ID was looked up; per-ID results stay unchanged.

        With match supplied, each ticket has `matches`: list[str] instead of
        `body`. No non-empty matches omits only the affected ticket and adds an
        `errors` entry with `id`, `reason` naming the pattern and `error_type`
        `invalid_argument`. An invalid regex, empty pattern or non-string match
        fails the request with invalid_argument.

        `not_found` contains IDs of tickets that could not be located.
        `errors` contains unmatched invalid-format IDs as {"id": <ID as given>,
        "reason": "Invalid ticket ID format", "error_type": "invalid_ticket_id"}.
        A hinted Long-Form ID or bare GUID stays in `errors` with `error_type`
        `archived_ticket` and the hint's `message` as `reason`. These IDs never
        enter live ticket path lookup. Other entries contain only `id` and
        `reason`: tickets whose file could not be read or parsed (left out of
        `tickets`), or that failed during reference resolution. Per-ID errors
        do not fail the call, even when every ID is invalid. Blank IDs go to
        `not_found`.

    Example:
        >>> _show_ticket(['b.Amx', 'b.Xyz'])
        {'status': 'success', 'tickets': [{...}, {...}], 'not_found': [], 'errors': []}
    """
    # Local import to avoid circular dependency (mcp_reference_ops imports find_hive_for_ticket from here)
    from .mcp_reference_ops import _resolve_references  # noqa: PLC0415

    pattern = None
    if match is not None:
        if not isinstance(match, str) or not match:
            return {"status": "error", "error_type": "invalid_argument",
                    "message": "match must be a non-empty regex string"}
        try:
            pattern = re.compile(match, re.MULTILINE | re.DOTALL)
        except (re.error, OverflowError, RecursionError) as exc:
            return {"status": "error", "error_type": "invalid_argument",
                    "message": f"Invalid match regex {match!r}: {exc}"}

    if not ticket_ids:
        return {"status": "success", "tickets": [], "not_found": [], "errors": []}

    # Check for config conflicts before proceeding
    conflict_error = check_for_config_conflicts(resolved_root)
    if conflict_error is not None:
        return conflict_error
    schema_error = check_schema_version()
    if schema_error is not None:
        return schema_error

    tickets = []
    not_found = []
    errors = []

    # Validate IDs first; separate valid from invalid/empty
    valid_ids = []
    for ticket_id in ticket_ids:
        if not ticket_id or not ticket_id.strip():
            not_found.append(ticket_id)
            continue
        if not is_valid_ticket_id(ticket_id):
            errors.append({
                "id": ticket_id,
                "reason": "Invalid ticket ID format",
                "error_type": "invalid_ticket_id",
            })
            continue
        valid_ids.append(ticket_id)

    # Single walk across all hives to resolve paths for every ticket
    root = resolved_root or get_repo_root()
    global_config = load_global_config()
    hive_collection = build_read_hive_collection(root, global_config)
    empty_hives_message = no_hives_visible_message(root, global_config) if valid_ids and not hive_collection else None
    path_map = build_ticket_path_map(set(valid_ids), hive_collection=hive_collection)

    for ticket_id in valid_ids:
        try:
            if ticket_id not in path_map:
                not_found.append(ticket_id)
                continue

            resolved_hive, ticket_path = path_map[ticket_id]
            ticket = read_ticket(ticket_id, file_path=ticket_path)

            matches = (
                [found.group(0) for found in pattern.finditer(ticket.body) if found.start() != found.end()]
                if pattern is not None else None
            )
            if matches is not None and not matches:
                errors.append({"id": ticket_id, "reason": f"Pattern {match!r} had no non-empty matches",
                               "error_type": "invalid_argument"})
                continue
            body_data = {"body": ticket.body} if matches is None else {"matches": matches}

            # Resolve reference_materials for bee tickets via resolver pipeline
            if ticket.type == "bee":
                try:
                    resolved_reference_materials = await _resolve_references(
                        ticket.reference_materials, repo_root=resolved_root,
                        **_show_reference_policy(ticket_id, resolved_hive, ticket_path, hive_collection),
                    )
                except Exception as e:
                    logger.error(f"Reference resolver failed for {ticket_id}: {e}")
                    errors.append({"id": ticket_id, "reason": str(e)})
                    resolved_reference_materials = ticket.reference_materials
            else:
                resolved_reference_materials = ticket.reference_materials

            ticket_data = {
                "ticket_id": ticket.id,
                "ticket_type": ticket.type,
                "title": ticket.title,
                **body_data,
                "tags": ticket.tags,
                "parent": ticket.parent,
                "children": ticket.children,
                "up_dependencies": ticket.up_dependencies,
                "down_dependencies": ticket.down_dependencies,
                "ticket_status": ticket.status,
                "created_at": ticket.created_at.isoformat() if ticket.created_at else None,
                "schema_version": ticket.schema_version,
                "reference_materials": resolved_reference_materials,
                "guid": ticket.guid,
                "priority": ticket.priority,
            }
            tickets.append(ticket_data)
            logger.info(f"Successfully retrieved ticket: {ticket_id}")

        except (ValueError, FileNotFoundError):
            logger.warning(f"Ticket not found or unreadable, adding to not_found: {ticket_id}")
            not_found.append(ticket_id)
        except (ParseError, ValidationError, OSError) as e:
            # The file exists but is not a readable ticket (bad YAML, missing schema_version...)
            error_msg = f"Failed to read ticket {ticket_id}: {e}"
            logger.error(error_msg)
            errors.append({"id": ticket_id, "reason": error_msg})

    result = {"status": "success", "tickets": tickets, "not_found": not_found, "errors": errors}
    if empty_hives_message is not None:
        result["message"] = empty_hives_message
    unresolved_ids = set(not_found)
    unresolved_ids.update(
        error["id"] for error in errors if error.get("error_type") == "invalid_ticket_id"
    )
    archive_targets = [
        ticket_id for ticket_id in ticket_ids
        if ticket_id not in path_map
        and ticket_id in unresolved_ids
        and classify_archive_id(ticket_id) != "other"
    ]
    if archive_targets:
        searched_hives = [(name, hive_config.path) for name, hive_config in hive_collection]
        archive_result = await asyncio.to_thread(lookup_archive_hints, archive_targets, searched_hives)
        _apply_show_ticket_archive_hints(result, archive_result.archive_hints)
    return result


def _read_raw_hive_child_tiers(hive_path: str | None) -> dict | None:
    """Read stored hive tiers, returning null for absent or unreadable identity."""
    if not hive_path:
        return None
    try:
        identity = read_identity(Path(hive_path) / ".hive")
    except ValueError:
        return None
    return identity.get("child_tiers") if identity else None


async def _get_types(
    resolved_root: Path | None = None,
) -> dict[str, Any]:
    """Get raw child_tiers from all three configuration levels independently.

    Reads child_tiers directly from global config, scope config, and each
    hive's config without inheritance resolution. Returns raw stored values
    at each level — not the resolved/effective values.

    Args:
        resolved_root: Pre-resolved repo root path (injected by adapter)

    Returns:
        dict: Raw child_tiers at each configuration level:
            {
                "status": "success",
                "global": dict | null,
                "scope": dict | null,
                "hives": {
                    "normalized_name": dict | null,
                    ...
                }
            }

        When no scope matches resolved_root:
            {
                "status": "error",
                "error_type": "no_matching_scope",
                "message": "No scope pattern matches repo root '...'"
            }

        The "scope" value comes from the most-specific matching scope.
        Canonically equivalent stored scope keys are invalid.
        The "hives" dict contains every registered hive across all matching
        scopes; the most-specific scope's entry wins for duplicate names.
        Hives without explicit child_tiers appear with null value.
        Keys are normalized hive names.
    """
    global_config = load_global_config()

    # Read global-level child_tiers (raw)
    global_child_tiers = global_config.get("child_tiers", None)

    # Match the scope selected by repo_scope writes.
    scope_pattern = find_matching_scope(resolved_root, global_config)
    if scope_pattern is None:
        return {
            "status": "error",
            "error_type": "no_matching_scope",
            "message": f"No scope pattern matches repo root '{resolved_root}'",
        }

    scope_block = global_config["scopes"][scope_pattern]

    # Read scope-level child_tiers (raw)
    scope_child_tiers = scope_block.get("child_tiers", None)

    # Ascending specificity gives the most-specific entry precedence for duplicate hives.
    hives_child_tiers: dict[str, dict | None] = {}
    for pattern_key, _ in find_all_matching_scopes(resolved_root, global_config):
        hives_data = global_config["scopes"][pattern_key].get("hives", {})
        for hive_key in hives_data:
            normalized = normalize_hive_name(hive_key)
            hives_child_tiers[normalized] = _read_raw_hive_child_tiers(hives_data[hive_key].get("path"))

    return {
        "status": "success",
        "global": global_child_tiers,
        "scope": scope_child_tiers,
        "hives": hives_child_tiers,
    }


@queen_write_scope(hive_param="hive_name", hive_scope_only=True)
async def _set_types(
    scope: str,
    hive_name: str | None = None,
    child_tiers: dict | None = None,
    unset: bool = False,
    resolved_root: Path | None = None,
) -> dict[str, Any]:
    """Set or unset child_tiers configuration at the specified scope level.

    Args:
        scope: Target scope — "global", "repo_scope", or "hive"
        hive_name: Hive name (required when scope="hive")
        child_tiers: Child tiers dict to write (required when unset=False)
        unset: If True, remove child_tiers key from the target level
        resolved_root: Pre-resolved repo root path (required for non-global scopes)

    Returns:
        dict: Success or error response
    """
    # --- Phase 1: Parameter validation (before any config load) ---
    valid_scopes = {"global", "repo_scope", "hive"}
    if scope not in valid_scopes:
        return {
            "status": "error",
            "error_type": "invalid_scope",
            "message": f"Invalid scope '{scope}'. Must be one of: global, repo_scope, hive",
        }

    if child_tiers is not None and unset:
        return {
            "status": "error",
            "error_type": "conflicting_params",
            "message": "Cannot specify both child_tiers and unset=True",
        }

    if child_tiers is None and not unset:
        return {
            "status": "error",
            "error_type": "missing_child_tiers",
            "message": "Must provide child_tiers or set unset=True",
        }

    if scope == "hive" and not hive_name:
        return {
            "status": "error",
            "error_type": "missing_hive_name",
            "message": "hive_name is required when scope='hive'",
        }

    # --- Phase 2: Validate child_tiers (before config load) ---
    if not unset:
        try:
            parsed = _parse_child_tiers_data(child_tiers)
        except ValueError as e:
            return {
                "status": "error",
                "error_type": "invalid_child_tiers",
                "message": str(e),
            }

    # --- Phase 3: Mutate the fresh global/scope setting, or write hive identity ---
    if scope in ("global", "repo_scope"):

        def set_setting(global_config):
            target = global_config
            if scope == "repo_scope":
                pattern = find_matching_scope(resolved_root, global_config)
                if pattern is None:
                    return {
                        "status": "error",
                        "error_type": "no_matching_scope",
                        "message": f"No scope pattern matches repo root '{resolved_root}'",
                    }
                target = global_config["scopes"][pattern]
            if unset:
                target.pop("child_tiers", None)
            else:
                target["child_tiers"] = _serialize_child_tiers(parsed)
            result = {"status": "success", "scope": scope}
            if not unset:
                result["child_tiers"] = target["child_tiers"]
            return result

        return update_global_config(set_setting).response()

    global_config = load_global_config()
    if scope == "hive":
        normalized = normalize_hive_name(hive_name)
        # Resolve the matching scope for this repo first, then look up the hive within it
        pattern_key = find_matching_scope(resolved_root, global_config)
        if pattern_key is None:
            return {
                "status": "error",
                "error_type": "no_matching_scope",
                "message": f"No scope pattern matches repo root '{resolved_root}'",
            }
        hives = global_config["scopes"][pattern_key].get("hives", {})
        if normalized not in hives:
            return {
                "status": "error",
                "error_type": "hive_not_found",
                "message": f"Hive '{normalized}' not found in configuration",
            }
        hive_entry = hives[normalized]
        hive_marker_path = Path(hive_entry["path"]) / ".hive"
        hive_marker_path.mkdir(parents=True, exist_ok=True)
        identity = read_identity(hive_marker_path) or {"normalized_name": normalized}
        if unset:
            identity.pop("child_tiers", None)
        else:
            identity["child_tiers"] = _serialize_child_tiers(parsed)
        write_identity(hive_marker_path, identity)
        if unset:
            return {"status": "success", "scope": "hive", "hive_name": normalized}
        else:
            return {
                "status": "success",
                "scope": "hive",
                "hive_name": normalized,
                "child_tiers": identity["child_tiers"],
            }


async def _get_status_values(
    resolved_root: Path | None = None,
) -> dict[str, Any]:
    """Get raw status_values from all three configuration levels independently.

    Reads status_values directly from global config, scope config, and each
    hive's config without inheritance resolution. Returns raw stored values
    at each level — not the resolved/effective values.

    Args:
        resolved_root: Pre-resolved repo root path (injected by adapter)

    Returns:
        dict: Raw status_values at each configuration level:
            {
                "status": "success",
                "global": list[str] | null,
                "scope": list[str] | null,
                "hives": {
                    "normalized_name": list[str] | null,
                    ...
                }
            }

        When no scope matches resolved_root:
            {
                "status": "error",
                "error_type": "no_matching_scope",
                "message": "No scope pattern matches repo root '...'"
            }

        The "hives" dict contains every registered hive in the matched scope.
        Hives without explicit status_values appear with null value.
        Keys are normalized hive names.
    """
    global_config = load_global_config()

    # Read global-level status_values (raw)
    global_status_values = global_config.get("status_values", None)

    # Find all matching scopes (ascending specificity)
    all_scopes = find_all_matching_scopes(resolved_root, global_config)
    if not all_scopes:
        return {
            "status": "error",
            "error_type": "no_matching_scope",
            "message": f"No scope pattern matches repo root '{resolved_root}'",
        }

    # Scope-level status_values come from the most-specific matching scope
    most_specific_pattern = all_scopes[-1][0]
    scope_block = global_config["scopes"][most_specific_pattern]
    scope_status_values = scope_block.get("status_values", None)

    # Aggregate hive-level status_values across all matching scopes from identity.json.
    # Ascending specificity order means last-write-wins for duplicate hives
    # (same merge strategy as _list_hives).
    hives_status: dict[str, list[str] | None] = {}
    for pattern_key, _ in all_scopes:
        hives_data = global_config["scopes"][pattern_key].get("hives", {})
        for hive_key in hives_data:
            normalized = normalize_hive_name(hive_key)
            hive_path = hives_data[hive_key].get("path")
            if hive_path:
                marker_path = Path(hive_path) / ".hive"
                try:
                    identity = read_identity(marker_path)
                except ValueError:
                    identity = None
                hives_status[normalized] = identity.get("status_values") if identity else None
            else:
                hives_status[normalized] = None

    return {
        "status": "success",
        "global": global_status_values,
        "scope": scope_status_values,
        "hives": hives_status,
    }


@queen_write_scope(hive_param="hive_name", hive_scope_only=True)
async def _set_status_values(
    scope: str,
    hive_name: str | None = None,
    status_values: list[str] | None = None,
    unset: bool = False,
    resolved_root: Path | None = None,
) -> dict[str, Any]:
    """Set or unset status_values configuration at the specified scope level.

    Args:
        scope: Target scope — "global", "repo_scope", or "hive"
        hive_name: Hive name (required when scope="hive")
        status_values: List of allowed status strings to write (required when unset=False)
        unset: If True, remove status_values key from the target level
        resolved_root: Pre-resolved repo root path (required for non-global scopes)

    Returns:
        dict: Success or error response
    """
    # --- Phase 1: Parameter validation (before any config load) ---
    valid_scopes = {"global", "repo_scope", "hive"}
    if scope not in valid_scopes:
        return {
            "status": "error",
            "error_type": "invalid_scope",
            "message": f"Invalid scope '{scope}'. Must be one of: global, repo_scope, hive",
        }

    if status_values is not None and unset:
        return {
            "status": "error",
            "error_type": "conflicting_params",
            "message": "Cannot specify both status_values and unset=True",
        }

    if status_values is None and not unset:
        return {
            "status": "error",
            "error_type": "missing_status_values",
            "message": "Must provide status_values or set unset=True",
        }

    if scope == "hive" and not hive_name:
        return {
            "status": "error",
            "error_type": "missing_hive_name",
            "message": "hive_name is required when scope='hive'",
        }

    # --- Phase 2: Validate status_values (before config load) ---
    # Treat empty list identically to unset=True
    if not unset and status_values == []:
        unset = True
        status_values = None

    if not unset:
        try:
            _validate_status_values(status_values, "status_values")
        except ValueError as e:
            return {
                "status": "error",
                "error_type": "invalid_status_values",
                "message": str(e),
            }
        # Silently deduplicate, preserving first occurrence
        status_values = list(dict.fromkeys(status_values))

    # --- Phase 3: Mutate the fresh global/scope setting, or write hive identity ---
    if scope in ("global", "repo_scope"):

        def set_setting(global_config):
            target = global_config
            if scope == "repo_scope":
                pattern = find_matching_scope(resolved_root, global_config)
                if pattern is None:
                    return {
                        "status": "error",
                        "error_type": "no_matching_scope",
                        "message": f"No scope pattern matches repo root '{resolved_root}'",
                    }
                target = global_config["scopes"][pattern]
            if unset:
                target.pop("status_values", None)
            else:
                target["status_values"] = status_values
            result = {"status": "success", "scope": scope}
            if not unset:
                result["status_values"] = target["status_values"]
            return result

        return update_global_config(set_setting).response()

    global_config = load_global_config()
    if scope == "hive":
        normalized = normalize_hive_name(hive_name)
        all_scopes = find_all_matching_scopes(resolved_root, global_config)
        if not all_scopes:
            return {
                "status": "error",
                "error_type": "no_matching_scope",
                "message": f"No scope pattern matches repo root '{resolved_root}'",
            }
        # Find the owning scope for this hive. Iterate ascending specificity
        # so the most-specific scope with the hive wins (last-write-wins).
        owning_pattern = None
        for pattern_key, _ in all_scopes:
            scope_hives = global_config["scopes"][pattern_key].get("hives", {})
            if normalized in scope_hives:
                owning_pattern = pattern_key

        if owning_pattern is None:
            return {
                "status": "error",
                "error_type": "hive_not_found",
                "message": f"Hive '{normalized}' not found in configuration",
            }
        hive_entry = global_config["scopes"][owning_pattern]["hives"][normalized]
        hive_marker_path = Path(hive_entry["path"]) / ".hive"
        hive_marker_path.mkdir(parents=True, exist_ok=True)
        identity = read_identity(hive_marker_path) or {"normalized_name": normalized}
        if unset:
            # Store null explicitly so hive overrides scope/global inheritance
            identity.pop("status_values", None)
            identity["status_values_explicitly_null"] = True
        else:
            identity.pop("status_values_explicitly_null", None)
            identity["status_values"] = status_values
        write_identity(hive_marker_path, identity)
        if unset:
            return {"status": "success", "scope": "hive", "hive_name": normalized}
        else:
            return {
                "status": "success",
                "scope": "hive",
                "hive_name": normalized,
                "status_values": status_values,
            }
