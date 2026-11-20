"""
Move Bee MCP Tool — moves bee tickets between hives within the same scope.

Validates source and destination hives, checks scope compatibility,
and performs moves of bee ticket directories.
"""

import asyncio
import logging
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import cache
from .archive_hints import ArchiveLookupResult, lookup_archive_hints
from .config import (
    check_for_config_conflicts,
    check_schema_version,
    get_scope_key_for_hive,
    hive_not_found_error,
    load_bees_config,
    load_global_config,
    resolve_owning_scope,
)
from .hive_compat import check_cross_hive_compatibility
from .id_utils import classify_archive_id, is_valid_ticket_id, normalize_hive_name
from .paths import compute_ticket_path, find_ticket_file, hive_crossing_reason, iter_ticket_files
from .queen_write import queen_write_scope
from .reader import read_ticket
from .repo_context import get_repo_root
from .repo_utils import get_repo_root_from_path  # noqa: F401 - kept for monkeypatching in tests

logger = logging.getLogger(__name__)


@dataclass
class _MoveArchiveSearch:
    """Internal pre-move census, kept separate from the command's wire answer."""

    targets: list[str] = field(default_factory=list)
    hives: list[tuple[str, Path]] = field(default_factory=list)


def _live_child(ticket_id: str, hives: list[tuple[str, Path]]) -> bool:
    """Check a strict child ID without reading it or walking a subtree.

    Args:
        ticket_id: A validated non-bee ticket ID.
        hives: Ordered registrations in the core's active configuration view.

    Returns:
        True for a present or uninspectable live path; otherwise False.
        An OSError conservatively excludes the ID from archive discovery.
    """
    try:
        return any(compute_ticket_path(ticket_id, path).exists() for _, path in hives)
    except OSError:
        return True


def _move_archive_targets(
    bee_ids: list[str], located: dict, hives: list[tuple[str, Path]],
) -> list[str]:
    """Select unresolved inputs from the census before any parent can move.

    Args:
        bee_ids: Original requested IDs, including duplicates.
        located: Core census; tuples identify live bees, dictionaries misses.
        hives: Ordered registrations searched for live tickets.

    Returns:
        Eligible absent IDs in input order, retaining duplicates. Live
        children and all live bees, including failed moves, are excluded.
    """
    targets = []
    for ticket_id in bee_ids:
        kind = classify_archive_id(ticket_id)
        if kind == "other" or isinstance(located[ticket_id], tuple):
            continue
        if kind == "ticket_id" and not ticket_id.startswith("b.") and _live_child(ticket_id, hives):
            continue
        targets.append(ticket_id)
    return targets


def _apply_move_archive_hints(result: dict[str, Any], lookup: ArchiveLookupResult) -> None:
    """Attach nonempty hints and replace only hinted malformed-ID reasons.

    Args:
        result: Successful move report, mutated in place without moving slots.
        lookup: Shared lookup's hints and internal child-match metadata.

    Returns:
        None. Child suffixes depend solely on lookup metadata; other reasons,
        statuses and lists retain their original values.
    """
    if not lookup.archive_hints:
        return
    result["archive_hints"] = lookup.archive_hints
    messages = {hint["id"]: hint["message"] for hint in lookup.archive_hints}
    for failure in result["failed"]:
        ticket_id = failure["id"]
        if failure["reason"] == "malformed ticket ID" and ticket_id in messages:
            suffix = " Only bee tickets can be moved." if ticket_id in lookup.non_bee_ids else ""
            failure["reason"] = messages[ticket_id] + suffix


def _collect_tree_statuses_and_types(
    bee_dir: Path,
    bee_id: str,
) -> tuple[set[str], set[str]]:
    """Collect all status values and child-tier types from a bee's directory subtree.

    Walks the subtree with iter_ticket_files, so another hive nested in it is skipped.

    Args:
        bee_dir: Root directory of the bee ticket.
        bee_id: The root bee's ID (excluded from tier type collection).

    Returns:
        Tuple of (statuses, tier_types) where:
          - statuses: set of all non-None status strings found in the tree
          - tier_types: set of all non-None type strings for child tickets (root bee excluded)
    """
    statuses: set[str] = set()
    tier_types: set[str] = set()
    for ticket_path in iter_ticket_files(bee_dir):
        ticket_id = ticket_path.parent.name
        try:
            ticket = read_ticket(ticket_id, file_path=ticket_path)
        except Exception:
            continue
        if ticket.status is not None:
            statuses.add(ticket.status)
        if ticket_id != bee_id and ticket.type is not None:
            tier_types.add(ticket.type)
    return statuses, tier_types


def _move_bee_core(
    bee_ids: list[str],
    destination_hive: str,
    force: bool = False,
    *,
    _archive_search: _MoveArchiveSearch | None = None,
) -> dict[str, Any]:
    """Synchronous core of the move_bee operation — runs inside an active repo_root_context.

    Args:
        bee_ids: List of bee ticket IDs to move (e.g., ["b.Amx", "b.X4F"])
        destination_hive: Friendly or normalized name of the destination hive
        force: When True, skip cross-hive compatibility checks and move regardless
            of status/tier mismatches between source and destination hive configurations.
        _archive_search: Optional internal output for the async wrapper. Filled
            after preflight and before mutations; never included in the answer.

    Returns:
        dict with status and moved/skipped/not_found/failed lists.
        On error: dict with status "error", message, and error_type.
        No archive lookup runs here; direct synchronous callers keep the same
        answers. Request-wide failures leave the internal search empty.

    Note:
        After a successful move, the bee's cache entry is evicted. Child tickets
        self-heal via stale-path detection on next access.
    """
    # ── Empty list → return success immediately (no validation needed) ────
    if not bee_ids:
        return {
            "status": "success",
            "moved": [],
            "skipped": [],
            "not_found": [],
            "failed": [],
        }

    # ── Load config and validate destination hive ─────────────────────────
    destination_hive = normalize_hive_name(destination_hive)
    global_config = load_global_config()
    repo_root = get_repo_root()

    # Merged hives from all matching scopes (so source bees in less-specific scopes are
    # discoverable alongside the destination hive); non-hive settings come from the
    # most-specific scope, as for create-ticket and get-status-values.
    config = load_bees_config()

    if not config or destination_hive not in config.hives:
        return hive_not_found_error(f"Destination hive '{destination_hive}' not found.", repo_root)

    dest_path = Path(config.hives[destination_hive].path)

    # ── Prevent cemetery as a destination ────────────────────────────────
    if destination_hive == "cemetery" or dest_path.name == "cemetery":
        return {
            "status": "error",
            "message": "Cannot move bees into the cemetery.",
            "error_type": "cemetery_destination",
        }

    # ── Resolve destination hive scope (fatal if 0 or >1 matches) ────────
    dest_scope, err = resolve_owning_scope(destination_hive, global_config, repo_root)
    if err:
        return err

    # ── Locate all bees first (needed for compatibility pre-scan) ─────────
    # Map: bee_id → (ticket_file, source_hive_name) or reason for failure
    located: dict[str, tuple[Path, str] | dict[str, str]] = {}

    for bee_id in bee_ids:
        if not is_valid_ticket_id(bee_id):
            located[bee_id] = {"reason": "malformed ticket ID"}
            continue
        if not bee_id.startswith("b."):
            located[bee_id] = {"reason": "cannot move non-bee tickets"}
            continue

        ticket_file = None
        source_hive_name = None
        for hive_name, hive_config in config.hives.items():
            hive_path = Path(hive_config.path)
            found = find_ticket_file(hive_path, bee_id)
            if found is not None:
                ticket_file = found
                source_hive_name = hive_name
                break

        if ticket_file is None:
            located[bee_id] = {"not_found": True}
        else:
            located[bee_id] = (ticket_file, source_hive_name)

    # ── Compatibility pre-scan (cross-hive, skipped when force=True) ──────
    if not force:
        failed_compat: list[dict[str, Any]] = []
        for bee_id in bee_ids:
            entry = located[bee_id]
            if not isinstance(entry, tuple):
                continue  # will be handled in the move loop
            ticket_file, source_hive_name = entry
            if source_hive_name == destination_hive:
                continue  # same-hive skip

            bee_dir = ticket_file.parent
            statuses, tier_types = _collect_tree_statuses_and_types(bee_dir, bee_id)
            compat = check_cross_hive_compatibility(statuses, tier_types, destination_hive, config)
            if compat is not None:
                failed_compat.append({
                    "bee_id": bee_id,
                    "incompatible_status_values": compat["incompatible_status_values"],
                    "incompatible_tier_types": compat["incompatible_tier_types"],
                })

        if failed_compat:
            bee_list = ", ".join(f["bee_id"] for f in failed_compat)
            return {
                "status": "error",
                "error_type": "compatibility_error",
                "message": (
                    f"Compatibility check failed for bee(s): {bee_list}. "
                    f"No moves were performed. Use --force to bypass."
                ),
                "failed_bees": failed_compat,
            }

    if _archive_search is not None:
        hives = [(name, Path(hive.path)) for name, hive in config.hives.items()]
        _archive_search.targets = _move_archive_targets(bee_ids, located, hives)
        _archive_search.hives = hives

    # ── Process each bee ID ───────────────────────────────────────────────
    moved: list[str] = []
    skipped: list[str] = []
    not_found: list[str] = []
    failed: list[dict[str, str]] = []

    for bee_id in bee_ids:
        entry = located[bee_id]

        if isinstance(entry, dict):
            if entry.get("not_found"):
                not_found.append(bee_id)
            else:
                failed.append({"id": bee_id, "reason": entry["reason"]})
            continue

        ticket_file, source_hive_name = entry

        # Already in destination — skip
        if source_hive_name == destination_hive:
            skipped.append(bee_id)
            continue

        # Verify source and destination are in the same scope
        try:
            source_scopes = get_scope_key_for_hive(source_hive_name, global_config, repo_root)
        except ValueError as e:
            failed.append({"id": bee_id, "reason": str(e)})
            continue

        if len(source_scopes) > 1:
            failed.append({
                "id": bee_id,
                "reason": f"Source hive '{source_hive_name}' found in multiple scopes: {source_scopes}",
            })
            continue

        source_scope = source_scopes[0]

        if source_scope != dest_scope:
            failed.append({
                "id": bee_id,
                "reason": "source and destination hives are in different scopes",
            })
            continue

        # Perform the move
        bee_dir = ticket_file.parent
        dest_bee_path = dest_path / bee_dir.name
        if dest_bee_path.exists():
            failed.append({"id": bee_id, "reason": f"destination already exists: {dest_bee_path}"})
            continue
        # The move carries everything below bee_dir, so it must not hold another hive. dest_bee_path lies in
        # the destination hive and does not exist, so only bee_dir is checked.
        reason = hive_crossing_reason(Path(config.hives[source_hive_name].path), bee_dir)
        if reason is not None:
            failed.append({"id": bee_id, "reason": reason})
            continue
        try:
            shutil.move(str(bee_dir), str(dest_bee_path))
            cache.evict(bee_id)
            moved.append(bee_id)
        except Exception as e:
            failed.append({"id": bee_id, "reason": str(e)})

    return {
        "status": "success",
        "moved": moved,
        "skipped": skipped,
        "not_found": not_found,
        "failed": failed,
    }


@queen_write_scope(ticket_param="bee_ids", destination_param="destination_hive")
async def _move_bee(
    bee_ids: list[str],
    destination_hive: str,
    force: bool = False,
    resolved_root: Path | None = None,
) -> dict[str, Any]:
    """Move bee tickets to a different hive within the same scope.

    Delegates mutations to _move_bee_core and searches archives once in a worker
    thread for eligible IDs recorded before any move, within the owning view.

    Destination hive integrity is checked before executing the move.
    Source hive corruption does NOT block the move.

    Constraints:
        - Only bee tickets (b. prefix) can be moved; non-bee IDs are rejected
        - Source and destination hives must belong to the same scope
        - Cemetery is never a valid destination
        - Bee IDs are preserved unchanged — only the directory location changes
        - Each bee is moved atomically and independently (per-bee atomic move)
        - Cross-hive compatibility is checked before any moves are performed;
          if any bee fails, ALL moves are aborted (use force=True to bypass)

    Args:
        bee_ids (list[str]): Bee ticket IDs to move (e.g., ["b.Amx", "b.X4F"]).
                             Empty list returns success immediately with no operations performed.
        destination_hive (str): Friendly or normalized name of the destination hive (e.g., "Back End" or "back_end").
        force (bool): When True, skip cross-hive compatibility checks and move regardless of
                      status/tier mismatches between source and destination hive configurations.
        resolved_root: Pre-resolved repo root path (injected by adapter)

    Returns:
        dict: Operation result. On success:
            {
                'status': 'success',
                'moved': list[str],      # Bee IDs successfully moved
                'skipped': list[str],    # Bee IDs already in destination hive
                'not_found': list[str],  # Bee IDs not found in any registered hive
                'failed': list[dict],    # Dicts with 'id' and 'reason' for each failure
            }
        Nonempty archive_hints may accompany unresolved inputs. Each entry has
        id, message and matches (hive/path pairs). Only hinted malformed-ID
        reasons change; child matches append the bee-only restriction.
        On error (destination hive not found, cemetery destination, etc.):
            {
                'status': 'error',
                'message': str,      # Human-readable error description
                'error_type': str,   # Error category (e.g., 'hive_not_found', 'cemetery_destination')
            }
        On compatibility_error (force=False and source tree incompatible with destination):
            {
                'status': 'error',
                'error_type': 'compatibility_error',
                'message': str,
                'failed_bees': [
                    {
                        'bee_id': str,
                        'incompatible_status_values': list[str],
                        'incompatible_tier_types': list[str],
                    },
                    ...
                ]
            }
        On corrupt destination hive:
            {
                'status': 'error',
                'error_type': 'hive_corrupt',
                'hive_name': str,    # Normalized name of the corrupt hive
                'message': str,      # Human-readable error description
                'errors': list[str], # Lint error messages from integrity check
            }

    Example:
        >>> await _move_bee(["b.Amx", "b.X4F"], "backlog")
        {
            'status': 'success',
            'moved': ['b.Amx', 'b.X4F'],
            'skipped': [],
            'not_found': [],
            'failed': []
        }

    Error Conditions:
        - config_conflict: hive name appears in multiple matching scopes
        - hive_not_found: destination_hive not registered in config
        - cemetery_destination: destination is the cemetery directory
        - compatibility_error: source tree has statuses or tier types incompatible with
          destination hive's configuration (only when force=False); all moves aborted
        - hive_corrupt: destination hive fails integrity checks (source hive is not checked)
        - Malformed ID: bee_id fails ticket ID format validation → added to failed list
        - Non-bee ticket: bee_id does not start with 'b.' → added to failed list
        - Cross-scope move: source and destination in different scopes → added to failed list
        - Nested hive: another hive's root lies below the bee's directory → added to failed list, nothing moved
        - Filesystem error: shutil.move fails → added to failed list with exception message
    """
    # Check for config conflicts before proceeding
    conflict_error = check_for_config_conflicts(resolved_root)
    if conflict_error is not None:
        return conflict_error
    schema_error = check_schema_version()
    if schema_error is not None:
        return schema_error

    search = _MoveArchiveSearch()
    result = _move_bee_core(bee_ids, destination_hive, force=force, _archive_search=search)
    if result.get("status") == "success" and search.targets:
        lookup = await asyncio.to_thread(lookup_archive_hints, search.targets, search.hives)
        _apply_move_archive_hints(result, lookup)
    return result
