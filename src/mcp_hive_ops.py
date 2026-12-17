"""
Hive Lifecycle Operations Module

This module handles all hive lifecycle management operations including:
- Hive creation (colonization)
- Hive listing
- Hive abandonment
- Hive renaming
- Hive sanitization/validation

These operations are complex (~700-800 lines) and need focused isolation
from the main MCP server infrastructure.
"""

import json
import logging
import os
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from .builtin_resolvers import BUILTIN_RESOLVER_NAMES
from .config import (
    CONFIG_ERRORS,
    BeesConfig,
    HiveConfig,
    _parse_resolvers_data,
    canonicalize_scope_pattern,
    check_for_config_conflicts,
    check_queen_elevation,
    check_schema_version,
    check_scope_conflict,
    compute_scope_specificity,
    config_load_error_result,
    find_all_matching_scopes,
    get_all_scopes_config,
    get_scope_key_for_hive,
    hive_not_found_error,
    invalidate_identity_cache,
    load_global_config,
    match_scope_pattern,
    no_hives_visible_message,
    parse_scope_to_bees_config,
    resolve_owning_scope,
    scopes_overlap,
    serialize_bees_config_to_scope,
    update_global_config,
    validate_scope_pattern,
)
from .constants import SCHEMA_VERSION
from .id_utils import normalize_hive_name
from .mcp_hive_utils import validate_hive_path
from .paths import find_nested_hive_root
from .queen_write import queen_write_scope
from .repo_context import get_repo_root, repo_root_context
from .repo_utils import get_repo_root_from_path

logger = logging.getLogger(__name__)


def _find_exact_scope(repo_root: Path, global_config: dict) -> str | None:
    """Return the scope pattern that matches repo_root exactly (no wildcards), or None."""
    for pattern in global_config.get("scopes", {}):
        if match_scope_pattern(repo_root, pattern):
            _, wildcard_tier = compute_scope_specificity(pattern)
            if wildcard_tier == 0:
                return pattern
    return None


def _build_identity_dict(data: dict) -> dict:
    out: dict = {}
    for field in ("normalized_name", "display_name", "created_at", "version"):
        if field in data:
            out[field] = data[field]
    for field in ("child_tiers", "schema_version", "description", "allowed_resolvers"):
        if data.get(field) is not None:
            out[field] = data[field]
    if data.get("status_values_explicitly_null"):
        out["status_values"] = None
    elif data.get("status_values") is not None:
        out["status_values"] = data["status_values"]
    return out


def write_identity(hive_marker_path: Path, data: dict) -> None:
    identity_file = hive_marker_path / "identity.json"
    filtered = _build_identity_dict(data)
    temp_fd = None
    temp_path = None

    try:
        temp_fd, temp_path = tempfile.mkstemp(
            dir=str(hive_marker_path), prefix=".identity.json.", text=True
        )
        with os.fdopen(temp_fd, "w") as f:
            temp_fd = None
            json.dump(filtered, f, indent=2)
            f.write("\n")
        os.replace(temp_path, identity_file)
        temp_path = None
    except Exception as e:
        if temp_fd is not None:
            try:
                os.close(temp_fd)
            except Exception:
                pass
        if temp_path is not None and os.path.exists(temp_path):
            try:
                os.unlink(temp_path)
            except Exception:
                pass
        raise OSError(f"Failed to write identity to {identity_file}: {e}") from e

    invalidate_identity_cache(hive_marker_path.parent)


def read_identity(hive_marker_path: Path) -> dict | None:
    identity_file = hive_marker_path / "identity.json"
    if not identity_file.exists():
        return None
    try:
        with open(identity_file, encoding="utf-8") as f:
            raw = json.load(f)
    except json.JSONDecodeError as e:
        raise ValueError(f"Corrupt identity file {identity_file}: {e}") from e
    except OSError as e:
        raise ValueError(f"Cannot read identity file {identity_file}: {e}") from e

    if not isinstance(raw, dict):
        raise ValueError(f"Identity file {identity_file}: expected object, got {type(raw).__name__}")

    if "normalized_name" not in raw:
        raise ValueError(f"Identity file {identity_file}: missing required field 'normalized_name'")
    if not isinstance(raw["normalized_name"], str):
        raise ValueError(
            f"Identity file {identity_file}: 'normalized_name' must be a string, "
            f"got {type(raw['normalized_name']).__name__}"
        )

    if "child_tiers" in raw and raw["child_tiers"] is not None:
        ct = raw["child_tiers"]
        if not isinstance(ct, dict) or not all(isinstance(k, str) for k in ct):
            raise ValueError(
                f"Identity file {identity_file}: 'child_tiers' must be a dict with string keys"
            )

    if "status_values" in raw and raw["status_values"] is not None:
        sv = raw["status_values"]
        if not isinstance(sv, list) or not all(isinstance(v, str) for v in sv):
            raise ValueError(
                f"Identity file {identity_file}: 'status_values' must be a list of strings or null"
            )

    return raw


async def colonize_hive_core(
    name: str | None,
    path: str,
    child_tiers: dict[str, list] | None = None,
    repo_root: Path | None = None,
    scope: str | None = None,
    description: str | None = None,
    allowed_resolvers: list[str] | None = None,
    status_values: list[str] | None = None,
    status_values_explicitly_null: bool = False,
    description_explicitly_null: bool = False,
    allowed_resolvers_explicitly_null: bool = False,
) -> dict[str, Any]:
    """
    Create a new hive directory structure at the specified path.

    This is the core implementation that coordinates validation and hive setup:
    - Normalizes the hive display name using the config system
    - Validates the path is absolute and within the repo
    - The directory does not need to exist beforehand; it will be created automatically
    - Checks for duplicate normalized hive names in the registry
    - Creates the hive directory structure (.hive marker)
    - Registers the hive in ~/.bees/config.json

    Args:
        name: Display name for the hive (e.g., 'Back End')
        path: Absolute path where the hive should be created
        child_tiers: Optional per-hive child tiers configuration (e.g., {"t1": ["Task", "Tasks"]})
                     If None, hive inherits from scope/global config
                     If {}, hive is bees-only (no child tiers)
        repo_root: Pre-resolved repo root path (injected by adapter)
    Returns:
        dict: Success/error status with validation details
            On success: {
                'status': 'success',
                'message': 'Hive created successfully',
                'normalized_name': str,
                'display_name': str,
                'path': str,
                'child_tiers': dict | None
            }
            On error: {
                'status': 'error',
                'message': str,
                'error_type': str,
                'validation_details': dict
            }

    Example:
        >>> await colonize_hive_core('Back End', '/Users/user/projects/myrepo/tickets', repo_root=root)
        {'status': 'success', 'normalized_name': 'back_end', 'display_name': 'Back End', ...}
    """
    try:
        # Step 0: Detect existing .hive marker and apply defaults
        hive_marker_path = Path(path) / ".hive"
        existing_marker: dict | None = None
        try:
            existing_marker = read_identity(hive_marker_path)
            if existing_marker is not None:
                identity_file = hive_marker_path / "identity.json"
                marker_description = existing_marker.get("description")
                if marker_description is not None and not isinstance(marker_description, str):
                    raise ValueError(f"Identity file {identity_file}: 'description' must be a string or null")
                marker_allowed = existing_marker.get("allowed_resolvers")
                if marker_allowed is not None and not (
                    isinstance(marker_allowed, list) and all(isinstance(value, str) for value in marker_allowed)
                ):
                    raise ValueError(
                        f"Identity file {identity_file}: 'allowed_resolvers' must be a list of strings or null"
                    )
        except ValueError as e:
            return {
                "status": "error",
                "message": f"Corrupt .hive marker: {e}",
                "error_type": "corrupt_marker",
                "validation_details": {"path": str(hive_marker_path)},
            }

        # Apply marker defaults: caller-provided values take precedence
        if existing_marker is not None:
            if name is None:
                name = existing_marker.get("display_name")
            if description is None and not description_explicitly_null:
                description = existing_marker.get("description")
            if allowed_resolvers is None and not allowed_resolvers_explicitly_null:
                allowed_resolvers = existing_marker.get("allowed_resolvers")
            if child_tiers is None:
                marker_ct = existing_marker.get("child_tiers")
                if marker_ct is not None:
                    child_tiers = marker_ct
            if status_values is None and not status_values_explicitly_null:
                marker_sv = existing_marker.get("status_values")
                if marker_sv is not None:
                    status_values = marker_sv
                elif "status_values" in existing_marker and existing_marker["status_values"] is None:
                    status_values_explicitly_null = True

        # Step 1: Validate and normalize hive name
        if name is None:
            return {
                "status": "error",
                "message": "--name is required when no .hive/identity.json marker exists",
                "error_type": "validation_error",
                "validation_details": {
                    "field": "name",
                    "reason": "No name provided and no existing marker to derive it from",
                },
            }

        normalized_name = normalize_hive_name(name)
        logger.info(f"Normalized hive name '{name}' to '{normalized_name}'")

        if not normalized_name:
            return {
                "status": "error",
                "message": "Invalid hive name: normalizes to empty string",
                "error_type": "validation_error",
                "validation_details": {
                    "field": "name",
                    "provided_value": name,
                    "reason": "Name contains no alphanumeric characters",
                },
            }

        # Step 1b: Scope validation (when caller provides an explicit scope)
        canonical_scope: str | None = None
        if scope is not None:
            # 1b-i: validate pattern syntax
            try:
                validate_scope_pattern(scope)
            except ValueError as e:
                return {
                    "status": "error",
                    "message": str(e),
                    "error_type": "invalid_scope_pattern",
                    "validation_details": {"field": "scope", "provided_value": scope, "reason": str(e)},
                }

            # 1b-ii: canonicalize
            canonical_scope = canonicalize_scope_pattern(scope)

        # Step 2: Determine repo root for downstream operations
        if repo_root is None:
            # Try context first (set by CLI's _run_in_repo or MCP entry points)
            try:
                repo_root = get_repo_root()
                logger.info(f"colonize_hive: Found repo root from context: {repo_root}")
            except RuntimeError:
                # Context not set — fall back to deriving from hive path
                hive_path = Path(path)
                try:
                    repo_root = get_repo_root_from_path(hive_path)
                    logger.info(f"colonize_hive: Found repo root from hive path: {repo_root}")
                except ValueError as e:
                    return {
                        "status": "error",
                        "message": str(e),
                        "error_type": "repo_detection_error",
                        "validation_details": {"field": "path", "provided_value": path, "reason": str(e)},
                    }

        def validate_registration(global_config):
            if canonical_scope is not None:
                # 1b-iii: conflict check
                conflicting = check_scope_conflict(canonical_scope, global_config)
                if conflicting is not None:
                    return {
                        "status": "error",
                        "message": f"Scope pattern conflicts with existing scope '{conflicting}'",
                        "error_type": "conflicting_scope",
                        "validation_details": {
                            "field": "scope",
                            "provided_value": scope,
                            "canonical_value": canonical_scope,
                            "conflicting_scope": conflicting,
                        },
                    }

            # Step 4: Cross-scope conflict detection
            # Determine the target scope and check all overlapping scopes
            # for a hive with the same normalized name.
            if canonical_scope is not None:
                target_scope = canonical_scope
            else:
                target_scope = _find_exact_scope(repo_root, global_config)
                if target_scope is None:
                    target_scope = str(repo_root)

            for candidate_scope, scope_data in global_config.get("scopes", {}).items():
                if scopes_overlap(target_scope, candidate_scope):
                    candidate_hives = scope_data.get("hives", {})
                    if normalized_name in candidate_hives:
                        if target_scope == candidate_scope:
                            return {
                                "status": "error",
                                "error_type": "duplicate_hive_name",
                                "message": f"Hive '{normalized_name}' already exists in scope '{candidate_scope}'.",
                                "validation_details": {
                                    "normalized_name": normalized_name,
                                    "conflicting_scope": candidate_scope,
                                    "target_scope": target_scope,
                                },
                            }
                        else:
                            return {
                                "status": "error",
                                "error_type": "cross_scope_hive_conflict",
                                "message": (
                                    f"Hive '{normalized_name}' already exists in overlapping scope "
                                    f"'{candidate_scope}'. Cannot add to target scope '{target_scope}'."
                                ),
                                "validation_details": {
                                    "normalized_name": normalized_name,
                                    "conflicting_scope": candidate_scope,
                                    "target_scope": target_scope,
                                },
                            }

            # Step 4.6: Validate allowed_resolvers if provided
            if allowed_resolvers is not None:
                resolvers_data = global_config.get("resolvers")
                registry = _parse_resolvers_data(resolvers_data) if resolvers_data is not None else {}
                unknown = [r for r in allowed_resolvers if r not in BUILTIN_RESOLVER_NAMES and r not in registry]
                if unknown:
                    return {
                        "status": "error",
                        "message": f"Unknown resolver name(s): {unknown}. Register them first with set-resolver.",
                        "error_type": "unknown_resolver",
                        "validation_details": {
                            "field": "allowed_resolvers",
                            "unknown_names": unknown,
                        },
                    }

            return None

        # Set repo_root context for all downstream operations
        with repo_root_context(repo_root):
            # Step 3: Validate path
            try:
                validated_path = validate_hive_path(path)
                logger.info(f"colonize_hive: Validated hive path: {validated_path}")
            except ValueError as e:
                return {
                    "status": "error",
                    "message": str(e),
                    "error_type": "path_validation_error",
                    "validation_details": {"field": "path", "provided_value": path, "reason": str(e)},
                }

            error = validate_registration(load_global_config())
            if error is not None:
                return error

            # Step 4.5: Validate child_tiers if provided
            if child_tiers is not None:
                try:
                    from .config import _parse_child_tiers_data

                    _parse_child_tiers_data(child_tiers)
                    logger.info(f"Validated child_tiers: {child_tiers}")
                except ValueError as e:
                    return {
                        "status": "error",
                        "message": f"Invalid child_tiers configuration: {e}",
                        "error_type": "child_tiers_validation_error",
                        "validation_details": {"field": "child_tiers", "provided_value": child_tiers, "reason": str(e)},
                    }

            # Step 5: Create hive directory structure
            # Create .hive marker folder with identity data
            hive_marker_path = validated_path / ".hive"
            try:
                hive_marker_path.mkdir(parents=True, exist_ok=True)
            except (PermissionError, OSError) as e:
                return {
                    "status": "error",
                    "message": f"Failed to create .hive marker directory: {e}",
                    "error_type": "filesystem_error",
                    "validation_details": {
                        "operation": "create_hive_marker",
                        "path": str(hive_marker_path),
                        "reason": str(e),
                    },
                }

            # Store hive identity in marker file
            # Preserve existing created_at if the marker already exists on disk,
            # so re-registration on a new machine doesn't churn committed files.
            created_at = datetime.now().isoformat()
            if existing_marker is not None and "created_at" in existing_marker:
                created_at = existing_marker["created_at"]

            identity_data = {
                "normalized_name": normalized_name,
                "display_name": name,
                "created_at": created_at,
                "version": SCHEMA_VERSION,
                "child_tiers": child_tiers,
                "status_values": status_values,
                "status_values_explicitly_null": status_values_explicitly_null,
                "description": description,
                "allowed_resolvers": allowed_resolvers,
            }
            try:
                write_identity(hive_marker_path, identity_data)
                logger.info(f"Created .hive marker at {hive_marker_path} with identity: {identity_data}")
            except OSError as e:
                return {
                    "status": "error",
                    "message": f"Failed to write .hive identity file: {e}",
                    "error_type": "filesystem_error",
                    "validation_details": {
                        "operation": "write_identity_file",
                        "path": str(hive_marker_path),
                        "reason": str(e),
                    },
                }

            # Step 6: Register hive in global scoped config
            try:
                new_hive = HiveConfig(
                    path=str(validated_path),
                    display_name=name,
                    created_at=created_at,
                    description=description,
                    allowed_resolvers=allowed_resolvers,
                )

                def register(global_config):
                    error = validate_registration(global_config)
                    if error is not None:
                        return error
                    pattern = canonical_scope or _find_exact_scope(repo_root, global_config) or str(repo_root)
                    scope_data = global_config.setdefault("scopes", {}).setdefault(pattern, {"hives": {}})
                    scope_data.setdefault("hives", {})[normalized_name] = serialize_bees_config_to_scope(
                        BeesConfig(hives={normalized_name: new_hive})
                    )["hives"][normalized_name]
                    return None

                update = update_global_config(register)
                if update.value is not None:
                    return update.response()

                logger.info(f"colonize_hive: Registered hive '{normalized_name}' in global config")
                logger.info(f"colonize_hive: Final repo root used: {repo_root}")
            except CONFIG_ERRORS as e:
                return config_load_error_result(e)
            except (PermissionError, OSError) as e:
                return {
                    "status": "error",
                    "message": f"Failed to write config file: {e}",
                    "error_type": "config_write_error",
                    "validation_details": {"operation": "write_config", "reason": str(e)},
                }
            except Exception as e:
                return {
                    "status": "error",
                    "message": f"Failed to register hive in config: {e}",
                    "error_type": "config_error",
                    "validation_details": {"operation": "register_hive", "reason": str(e)},
                }

            # Success!
            result = {
                "status": "success",
                "message": "Hive created and registered successfully",
                "normalized_name": normalized_name,
                "display_name": name,
                "path": str(validated_path),
                "child_tiers": child_tiers,
            }
            if description is not None:
                result["description"] = description
            if allowed_resolvers is not None:
                result["allowed_resolvers"] = allowed_resolvers
            return update.response(result)

    except CONFIG_ERRORS as e:
        # Raised by load_global_config() before the .hive marker or the config is written
        logger.error(f"Cannot load global config in colonize_hive: {e}")
        return config_load_error_result(e)
    except ValueError as e:
        logger.error(f"Config validation error in colonize_hive: {e}")
        return {"status": "error", "error_type": "invalid_config", "message": str(e)}
    except Exception as e:
        # Catch-all for unexpected errors
        logger.error(f"Unexpected error in colonize_hive: {e}")
        return {
            "status": "error",
            "message": f"Unexpected error: {e}",
            "error_type": "unexpected_error",
            "validation_details": {"exception_type": type(e).__name__, "exception_message": str(e)},
        }


async def _colonize_hive(
    name: str,
    path: str,
    child_tiers: dict[str, list] | None = None,
    repo_root: Path | None = None,
    scope: str | None = None,
    description: str | None = None,
    allowed_resolvers: list[str] | None = None,
    description_explicitly_null: bool = False,
    allowed_resolvers_explicitly_null: bool = False,
) -> dict[str, Any]:
    """
    Create and register a new hive at the specified path.

    This MCP tool wrapper exposes the colonize_hive() core function, which:
    - Normalizes the hive display name
    - Validates the path is absolute, exists, and within the repository
    - Checks for duplicate normalized hive names
    - Creates the hive directory structure (.hive marker)
    - Registers the hive in ~/.bees/config.json

    LLM USAGE INSTRUCTIONS:
        ALWAYS ask the user for the hive name and path if they are not explicitly provided.
        - Ask: "What should the hive be named?" if name is not provided
        - Ask: "Where should the hive be located (absolute path)?" if path is not provided
        DO NOT proceed with this tool call until both parameters are provided by the user.

    Args:
        name: Display name for the hive (e.g., 'Back End', 'Frontend')
               Will be normalized for internal use (e.g., 'back_end', 'frontend')
        path: Absolute path to the directory where the hive should be created
              Must be within the repository root
        child_tiers: Optional per-hive child tiers configuration
                     Format: {"t1": ["Task", "Tasks"], "t2": ["Subtask", "Subtasks"]}
                     If None: hive inherits from scope/global config
                     If {}: hive is bees-only (no child tiers)
        repo_root: Pre-resolved repo root path (injected by adapter)
        scope: Optional scope pattern to register the hive under (e.g., '/projects/**').
               When provided the hive is placed under this explicit scope rather than the
               auto-detected scope for repo_root.

    Returns:
        dict: Operation result with status and details
            On success: {
                'status': 'success',
                'message': 'Hive created and registered successfully',
                'normalized_name': str,  # Internal hive identifier
                'display_name': str,     # Original display name
                'path': str,             # Absolute path to hive directory
                'child_tiers': dict | None  # Child tiers config if provided
            }
            On error: {
                'status': 'error',
                'message': str,          # Human-readable error description
                'error_type': str,       # Error category
                'validation_details': dict  # Additional error context
            }

    Raises:
        ValueError: If validation fails or operation cannot be completed

    Example:
        >>> _colonize_hive('Back End', '/Users/user/projects/myrepo/tickets/backend')
        {
            'status': 'success',
            'message': 'Hive created and registered successfully',
            'normalized_name': 'back_end',
            'display_name': 'Back End',
            'path': '/Users/user/projects/myrepo/tickets/backend'
        }

    Error Conditions:
        - Invalid name: Name normalizes to empty string (no alphanumeric chars)
        - Invalid path: Path is not absolute, parent directory doesn't exist, or outside repo
        - Duplicate name: Normalized name already exists in registry
        - Invalid child_tiers: Gaps in tier keys, invalid format, or validation fails
        - Filesystem error: Cannot create directories or write files
        - Config error: Cannot read or write ~/.bees/config.json
    """
    try:
        result = await colonize_hive_core(
            name=name, path=path, child_tiers=child_tiers, repo_root=repo_root,
            scope=scope, description=description, allowed_resolvers=allowed_resolvers,
            description_explicitly_null=description_explicitly_null,
            allowed_resolvers_explicitly_null=allowed_resolvers_explicitly_null,
        )

        if result.get("status") == "error":
            logger.error(f"colonize_hive failed: {result.get('message', 'Unknown error')}")
            return result

        logger.info(f"Successfully colonized hive '{name}' at {path}")
        return result

    except CONFIG_ERRORS as e:
        return config_load_error_result(e)
    except Exception as e:
        error_msg = f"Failed to colonize hive: {e}"
        logger.error(error_msg)
        return {"status": "error", "error_type": "hive_error", "message": error_msg}


async def _list_hives(resolved_root: Path | None = None) -> dict[str, Any]:
    """
    List all registered hives visible from the repository.

    Collects hives from all matching scopes (via find_all_matching_scopes),
    producing a merged union sorted alphabetically by normalized_name.
    When the same hive name appears in multiple scopes, the most-specific
    scope wins (last-write-wins during iteration order).

    Each hive entry includes a 'scope' field indicating which scope pattern
    owns the hive definition.

    Args:
        resolved_root: Pre-resolved repo root path (injected by adapter)

    Returns:
        dict: List of hives with their details
            On success with hives: {
                'status': 'success',
                'hives': [
                    {
                        'display_name': str,      # User-facing hive name
                        'normalized_name': str,   # Internal identifier
                        'path': str,              # Absolute path to hive directory
                        'scope': str              # Owning scope pattern
                    },
                    ...
                ]
            }
            On success with no hives: {
                'status': 'success',
                'hives': [],
                'message': str  # 'No hives configured' when the config has none;
                                # otherwise why none are visible here (e.g. no scope matches)
            }

    Example:
        >>> await _list_hives(resolved_root=Path('/projects/myrepo'))
        {
            'status': 'success',
            'hives': [
                {
                    'display_name': 'Back End',
                    'normalized_name': 'back_end',
                    'path': '/Users/user/projects/myrepo/tickets/backend',
                    'scope': '/projects/myrepo'
                },
                {
                    'display_name': 'Frontend',
                    'normalized_name': 'frontend',
                    'path': '/Users/user/projects/myrepo/tickets/frontend',
                    'scope': '/projects/**'
                }
            ]
        }
    """
    try:
        logger.info("DEBUG _list_hives ENTRY")
        if resolved_root is None:
            resolved_root = get_repo_root()

        # Check for config conflicts before proceeding
        conflict_error = check_for_config_conflicts(resolved_root)
        logger.info(f"_list_hives: resolved_root={resolved_root}, conflict_error={conflict_error}")
        if conflict_error is not None:
            return conflict_error
        schema_error = check_schema_version()
        if schema_error is not None:
            return schema_error

        # Collect hives from all matching scopes (least→most specific)
        global_cfg = load_global_config()

        is_queen, _ = check_queen_elevation(resolved_root, global_cfg)

        if is_queen:
            # Queen repos see ALL hives from ALL scopes, no deduplication
            all_scopes = get_all_scopes_config(global_cfg)
            logger.info(f"_list_hives (queen): {len(all_scopes)} total scope(s)")
            hives_list: list[dict[str, str]] = []
            for pattern, config in all_scopes.items():
                for normalized_name, hive_config in config.hives.items():
                    entry = {
                        "display_name": hive_config.display_name,
                        "normalized_name": normalized_name,
                        "path": hive_config.path,
                        "scope": pattern,
                    }
                    if hive_config.description is not None:
                        entry["description"] = hive_config.description
                    hives_list.append(entry)
            if not hives_list:
                logger.info("No hives configured")
                return {"status": "success", "hives": [], "message": "No hives configured"}
            return {"status": "success", "hives": sorted(hives_list, key=lambda h: h["normalized_name"])}

        scope_configs = find_all_matching_scopes(resolved_root, global_cfg)
        logger.info(f"_list_hives: {len(scope_configs)} matching scope(s): {[p for p, _ in scope_configs]}")

        # Build dict keyed by normalized_name; more-specific scopes override
        hives_by_name: dict[str, dict[str, str]] = {}
        for pattern, config in scope_configs:
            for normalized_name, hive_config in config.hives.items():
                entry = {
                    "display_name": hive_config.display_name,
                    "normalized_name": normalized_name,
                    "path": hive_config.path,
                    "scope": pattern,
                }
                if hive_config.description is not None:
                    entry["description"] = hive_config.description
                hives_by_name[normalized_name] = entry

        if not hives_by_name:
            message = no_hives_visible_message(resolved_root, global_cfg)
            logger.info(message)
            return {"status": "success", "hives": [], "message": message}

        # Sort alphabetically by normalized_name
        hives_list = sorted(hives_by_name.values(), key=lambda h: h["normalized_name"])

        logger.info(f"Listed {len(hives_list)} hives")
        return {"status": "success", "hives": hives_list}

    except ValueError as e:
        error_msg = str(e)
        logger.error(f"Config validation error in list_hives: {error_msg}")
        return {"status": "error", "error_type": "invalid_config", "message": error_msg}
    except Exception as e:
        error_msg = f"Failed to list hives: {e}"
        logger.error(error_msg)
        return {"status": "error", "error_type": "list_hives_error", "message": error_msg}


@queen_write_scope(hive_param="hive_name", explicit_scope_param="scope")
async def _abandon_hive(
    hive_name: str, resolved_root: Path | None = None, scope: str | None = None
) -> dict[str, Any]:
    """
    Stop tracking a hive without deleting ticket files.

    Removes the hive entry from ~/.bees/config.json (across ALL matching
    scopes, or only the scope named by ``scope``) while leaving all ticket
    files and the .hive marker intact on the filesystem.  A modified scope
    left with no hives and no other keys is deleted from the config.  This
    must work in degraded state (config conflicts), so no conflict guard is
    applied.

    Args:
        hive_name: Display name or normalized name of the hive to abandon
        resolved_root: Pre-resolved repo root path (injected by adapter)
        scope: Exact scope pattern (config key) to abandon the hive from.
            Matched as a plain string, without normalization, glob matching
            or root resolution, so it works when the scope's folder is gone.

    Returns:
        dict: Operation result with status and details
            {
                'status': 'success',
                'message': str,
                'display_name': str,
                'normalized_name': str,
                'path': str,
                'scopes_modified': int,
                'scopes': list[str]
            }

    Error Conditions:
        - Scope not found: ``scope`` is not a key in the config's scopes
        - Hive not found: Normalized name doesn't exist in any matching scope,
          or in the scope named by ``scope``
        - Config read/write errors
    """
    normalized_name = normalize_hive_name(hive_name)
    logger.info(f"Attempting to abandon hive '{hive_name}' (normalized: '{normalized_name}')")

    if scope is None and resolved_root is None:
        resolved_root = get_repo_root()

    def abandon(global_config):
        if scope is not None:
            scope_data = global_config.get("scopes", {}).get(scope)
            if scope_data is None:
                message = (
                    f"No scope '{scope}' in ~/.bees/config.json. The scope must equal a key under \"scopes\""
                    " exactly: colonize_hive's default key is the exact repo path with no trailing slash,"
                    " and keys registered with a scope pattern end in /, /* or /**."
                )
                logger.error(message)
                return {"status": "error", "error_type": "scope_not_found", "message": message}
            if normalized_name not in scope_data.get("hives", {}):
                message = f"Hive '{hive_name}' (normalized: '{normalized_name}') does not exist in scope '{scope}'"
                logger.error(message)
                return {"status": "error", "error_type": "hive_not_found", "message": message}
            scope_keys = [scope]
        else:
            # Find all scopes that define this hive
            try:
                scope_keys = get_scope_key_for_hive(normalized_name, global_config, resolved_root)
            except ValueError:
                error = hive_not_found_error(
                    f"Hive '{hive_name}' (normalized: '{normalized_name}') does not exist in config",
                    resolved_root, global_config,
                )
                logger.error(error["message"])
                return error

        # Capture display_name and path from first scope for response
        first_scope_data = global_config["scopes"][scope_keys[0]]
        first_hive_data = first_scope_data.get("hives", {})[normalized_name]
        display_name = first_hive_data.get("display_name", hive_name)
        hive_path = first_hive_data.get("path", "")

        # Remove hive from every matching scope
        for scope_key in scope_keys:
            scope_data = global_config["scopes"][scope_key]
            hives = scope_data.get("hives", {})
            hives.pop(normalized_name, None)
            logger.info(f"Removed hive '{normalized_name}' from scope '{scope_key}'")
            if not hives and set(scope_data) <= {"hives"}:
                del global_config["scopes"][scope_key]
                logger.info(f"Removed empty scope '{scope_key}'")

        logger.info(f"Removed hive '{normalized_name}' from {len(scope_keys)} scope(s)")

        return {
            "status": "success",
            "message": f'Hive "{display_name}" abandoned successfully',
            "display_name": display_name,
            "normalized_name": normalized_name,
            "path": hive_path,
            "scopes_modified": len(scope_keys),
            "scopes": scope_keys,
        }

    return update_global_config(abandon).response()


@queen_write_scope(hive_param="old_name")
async def _rename_hive(
    old_name: str, new_name: str, resolved_root: Path | None = None, rename_folder: bool = True,
    description: str | None = None,
) -> dict[str, Any]:
    """
    Rename a hive by updating its name in config and .hive marker, and optionally
    renaming the folder on disk.

    With the new ID system, hive names are NOT part of ticket IDs, so renaming
    a hive only requires updating configuration and metadata. Ticket files and
    IDs remain unchanged.

    This operation updates:
    - Config: changes hive key from old_name to new_name, updates display_name
    - .hive marker: updates normalized_name and display_name in hive directory marker file
    - Folder on disk: renames the hive directory to match the new normalized name (when rename_folder=True)

    This operation does NOT update:
    - Ticket IDs (no longer contain hive name)
    - Ticket filenames (unchanged, based on ID)
    - Frontmatter (id field unchanged)

    Args:
        old_name: Current hive name (will be normalized for lookup)
        new_name: Desired new hive name (will be normalized and validated for uniqueness)
        resolved_root: Pre-resolved repo root path (injected by adapter)
        rename_folder: If True (default), also renames the folder on disk to match the new
                       normalized hive name. If False, only updates config and .hive marker.

    Returns:
        dict: Success/error status with operation details
            On success: {
                'status': 'success',
                'message': 'Hive renamed successfully',
                'old_name': str,
                'new_name': str,
                'old_path': str,   # only when rename_folder=True
                'new_path': str    # only when rename_folder=True
            }
            On error: {
                'status': 'error',
                'message': str,
                'error_type': str
            }

    Raises:
        ValueError: If old_name doesn't exist or new_name conflicts with existing hive

    Example:
        >>> rename_hive('backend', 'api_layer')
        {'status': 'success', 'old_name': 'backend', 'new_name': 'api_layer', ...}
    """
    # Check for config conflicts before proceeding
    conflict_error = check_for_config_conflicts(resolved_root)
    if conflict_error is not None:
        return conflict_error
    schema_error = check_schema_version()
    if schema_error is not None:
        return schema_error

    # Step 1: Normalize both names
    normalized_old = normalize_hive_name(old_name)
    normalized_new = normalize_hive_name(new_name)
    logger.info(
        f"Renaming hive from '{old_name}' (normalized: '{normalized_old}') "
        f"to '{new_name}' (normalized: '{normalized_new}')"
    )

    # Validate normalized names are not empty
    if not normalized_old:
        return {
            "status": "error",
            "message": f"Invalid old hive name: '{old_name}' normalizes to empty string",
            "error_type": "validation_error",
        }

    if not normalized_new:
        return {
            "status": "error",
            "message": f"Invalid new hive name: '{new_name}' normalizes to empty string",
            "error_type": "validation_error",
        }

    # Step 2: Multi-scope lookup guard
    repo_root = resolved_root if resolved_root is not None else get_repo_root()
    global_config = load_global_config()
    scope_pattern, err = resolve_owning_scope(normalized_old, global_config, repo_root)
    if err:
        return err

    # Load hive config from the owning scope
    config = parse_scope_to_bees_config(global_config["scopes"][scope_pattern])
    if not config or normalized_old not in config.hives:
        return {
            "status": "error",
            "message": f"Hive '{old_name}' (normalized: '{normalized_old}') does not exist in config",
            "error_type": "hive_not_found",
        }

    # Step 3: Validate new name doesn't conflict with existing hives
    if normalized_new in config.hives:
        return {
            "status": "error",
            "message": (
                f"Hive '{new_name}' (normalized: '{normalized_new}') already exists. "
                f"Cannot rename to existing hive name."
            ),
            "error_type": "name_conflict",
        }

    # Get hive config for later operations
    hive_path = Path(config.hives[normalized_old].path)
    _old_display_name = config.hives[normalized_old].display_name
    logger.info(f"Validation passed. Hive path: {hive_path}")

    # Step 3.5: Rename folder on disk if requested
    old_path_str = str(hive_path)
    new_hive_path = hive_path  # default: unchanged
    if rename_folder:
        new_hive_path = hive_path.parent / normalized_new
        same_folder = new_hive_path.resolve() == hive_path.resolve()
        # Check if target path already exists (and isn't the same directory)
        if new_hive_path.exists() and not same_folder:
            return {
                "status": "error",
                "message": f"Target path already exists: {new_hive_path}",
                "error_type": "path_conflict",
            }
        # Another hive below the folder would be moved off its registered path with it, unless the
        # folder already has the new name and stays where it is
        nested_hive_root = None if same_folder else find_nested_hive_root(hive_path)
        if nested_hive_root is not None:
            return {
                "status": "error",
                "message": (
                    f"Cannot rename folder: {hive_path} holds another hive rooted at {nested_hive_root}, "
                    "which the rename would move off its registered path. "
                    "Rename the hive without renaming its folder (rename_folder=False, CLI --no-rename-folder)."
                ),
                "error_type": "nested_hive",
            }
        try:
            shutil.move(str(hive_path), str(new_hive_path))
            logger.info(f"Renamed folder on disk: {hive_path} → {new_hive_path}")
        except (OSError, shutil.Error) as e:
            return {
                "status": "error",
                "message": f"Failed to rename folder on disk: {e}",
                "error_type": "folder_rename_error",
            }
        # Update the in-memory path to point to the new location
        config.hives[normalized_old].path = str(new_hive_path)
        hive_path = new_hive_path

    # Resolve the owner and edit only the fresh hive entry on each attempt.
    def rename(global_config):
        fresh_scope, error = resolve_owning_scope(normalized_old, global_config, repo_root)
        if error:
            return error
        hives = global_config["scopes"][fresh_scope].get("hives", {})
        if normalized_new in hives:
            return {
                "status": "error",
                "error_type": "name_conflict",
                "message": f"Hive {new_name!r} already exists. Cannot rename to existing hive name.",
            }
        entry = hives[normalized_old]
        if rename_folder and entry["path"] != old_path_str:
            return {
                "status": "error",
                "error_type": "config_save_error",
                "message": "Hive path changed while renaming its folder. Retry the command.",
            }
        entry["display_name"] = new_name
        if rename_folder:
            entry["path"] = str(new_hive_path)
        if description is not None:
            entry["description"] = description
        hives[normalized_new] = hives.pop(normalized_old)
        return {"path": entry["path"]}

    update = None
    error = None
    try:
        update = update_global_config(rename)
        if update.value.get("status") == "error":
            error = update.value
    except CONFIG_ERRORS as exc:
        error = config_load_error_result(exc)
    except (ValueError, OSError) as exc:
        error = {"status": "error", "message": f"Failed to save config: {exc}", "error_type": "config_save_error"}
    if error is not None:
        # All transaction exceptions precede commit; publication only warns.
        if rename_folder:
            try:
                shutil.move(str(new_hive_path), str(Path(old_path_str)))
                logger.info(f"Rolled back folder rename: {new_hive_path} → {old_path_str}")
            except (OSError, shutil.Error) as rollback_err:
                logger.error(f"Rollback failed: {rollback_err}")
        return update.response(error) if update is not None else error

    hive_path = Path(update.value["path"])

    # Step 5: Update .hive marker file with new identity
    # NOTE: With new ID format, we do NOT rename ticket files or rewrite IDs.
    # Ticket IDs are globally unique and independent of hive names.
    try:
        hive_marker_path = hive_path / ".hive"
        hive_marker_path.mkdir(exist_ok=True)

        identity_data = read_identity(hive_marker_path) or {}

        identity_data["normalized_name"] = normalized_new
        identity_data["display_name"] = new_name
        if "created_at" not in identity_data:
            identity_data["created_at"] = datetime.now().isoformat()
        if "version" not in identity_data:
            identity_data["version"] = SCHEMA_VERSION

        write_identity(hive_marker_path, identity_data)
        logger.info(f"Updated .hive marker with new identity: {normalized_new}")
    except Exception as e:
        return {
            "status": "error",
            "message": f"Failed to update .hive marker: {e}",
            "error_type": "marker_update_error",
        }

    # Step 6: Operation complete - no linter needed since no ticket data changed
    logger.info(f"Hive rename complete: '{old_name}' → '{new_name}' (config and marker updated, tickets unchanged)")

    # Success! Return summary
    result = {
        "status": "success",
        "message": f"Hive renamed successfully from '{old_name}' to '{new_name}'",
        "old_name": old_name,
        "old_normalized": normalized_old,
        "new_name": new_name,
        "new_normalized": normalized_new,
        "path": str(hive_path),
    }
    if rename_folder:
        result["old_path"] = old_path_str
        result["new_path"] = str(new_hive_path)
    return update.response(result)


@queen_write_scope(hive_param="hive_name")
async def _sanitize_hive(hive_name: str, resolved_root: Path | None = None) -> dict[str, Any]:
    """
    Validate and auto-fix malformed tickets in a hive.

    Runs the linter on all tickets in the specified hive with hive-aware validations:
    - Validates ticket IDs match hive prefix format (hive_name.bees-*)
    - Runs existing linter rules (structure, required fields, bidirectional relationships, etc.)
    - Attempts to automatically fix detected problems where possible

    Args:
        hive_name: Display name or normalized form of hive to sanitize
        resolved_root: Pre-resolved repo root path (injected by adapter)

    Returns:
        Dict with:
        - status: 'success' or 'error'
        - message: Summary message
        - fixes_applied: List of fix actions taken (if any)
        - errors_remaining: List of unfixable errors (if any)
        - is_corrupt: Whether database is corrupt after sanitization

    Example:
        >>> sanitize_hive("Backend")
        {
            "status": "success",
            "message": "Hive sanitized successfully",
            "fixes_applied": [...],
            "errors_remaining": [],
            "is_corrupt": False
        }
    """
    # Check for config conflicts before proceeding
    conflict_error = check_for_config_conflicts(resolved_root)
    if conflict_error is not None:
        return conflict_error

    from .linter import Linter, TicketScan, TicketScanner

    # Normalize hive name
    normalized = normalize_hive_name(hive_name)

    # Multi-scope lookup guard
    repo_root = resolved_root if resolved_root is not None else get_repo_root()
    global_config = load_global_config()
    scope_pattern, err = resolve_owning_scope(normalized, global_config, repo_root)
    if err:
        return err
    config = parse_scope_to_bees_config(global_config["scopes"][scope_pattern])

    # Check if hive is registered
    if not config or normalized not in config.hives:
        return {
            "status": "error",
            "message": f"Hive '{hive_name}' (normalized: '{normalized}') is not registered. "
            f"Use colonize_hive() to register a new hive.",
            "error_type": "hive_not_found",
        }

    # Get hive configuration
    hive_config = config.hives[normalized]
    hive_path = Path(hive_config.path)

    # Verify hive directory exists
    if not hive_path.exists():
        return {
            "status": "error",
            "message": f"Hive directory does not exist: {hive_path}",
            "error_type": "directory_not_found",
        }

    # Build a map of all tickets across all hives in scope for cross-hive validation
    all_scope_ticket_map: dict | None = {}
    # Tickets the scans left out as foreign (see TicketScanner.foreign_subtrees) -> their subtree's root,
    # so a reference to one of them in any hive is reported rather than cleared as dangling
    foreign_ticket_roots: dict[str, Path] = {}
    scope_load_errors: dict[Path, str] = {}
    hive_load_errors = []
    target_scan: TicketScan | None = None
    for scan_hive_name, scan_hive_config in config.hives.items():
        if all_scope_ticket_map is None:
            continue
        scan_hive_path = Path(scan_hive_config.path)
        try:
            scanner = TicketScanner(str(scan_hive_path), scan_hive_name)
            ticket_path_pairs = list(scanner.scan_all_with_paths())
            scope_load_errors.update(scanner.load_errors)
            if scan_hive_name == normalized:
                target_scan = TicketScan(
                    ticket_path_pairs, list(scanner.foreign_subtrees.values()), dict(scanner.load_errors)
                )
            for ticket, _path in ticket_path_pairs:
                all_scope_ticket_map[ticket.id] = ticket
            for subtree in scanner.foreign_subtrees.values():
                for ticket_id in subtree.ticket_ids:
                    foreign_ticket_roots.setdefault(ticket_id, subtree.root)
        except Exception as e:
            all_scope_ticket_map = None
            hive_load_errors.append({
                "ticket_id": None,
                "error_type": "hive_load_failure",
                "message": f"Hive '{scan_hive_name}' failed to load: {str(e)}",
            })

    # Run linter with hive-aware validations and auto-fix enabled
    logger.info(f"Running linter on hive '{normalized}' with auto-fix enabled")
    auto_fix_dangling_refs = global_config.get("auto_fix_dangling_refs", False)

    try:
        linter = Linter(
            tickets_dir=str(hive_path),
            hive_name=normalized,
            config=config,
            auto_fix=True,
            all_scope_ticket_map=all_scope_ticket_map,
            auto_fix_dangling_refs=auto_fix_dangling_refs,
            foreign_ticket_roots=foreign_ticket_roots,
            scope_load_errors=scope_load_errors,
        )

        # If a scope hive failed before the target was visited, run() still
        # scans the target itself; otherwise reuse its completed scan.
        report = linter.run(scan=target_scan)

        # Build response with fixes and errors
        fixes_applied = [
            {"ticket_id": fix.ticket_id, "fix_type": fix.fix_type, "description": fix.description}
            for fix in report.fixes
        ]

        errors_remaining = hive_load_errors + [
            {
                "ticket_id": error.ticket_id,
                "error_type": error.error_type,
                "message": error.message,
                "severity": error.severity,
            }
            for error in report.errors
        ]

        is_corrupt = report.is_corrupt()

        # Build summary message
        if not fixes_applied and not errors_remaining:
            message = f"Hive '{hive_name}' is already clean. No issues found."
        elif fixes_applied and not errors_remaining:
            message = f"Hive '{hive_name}' sanitized successfully. Applied {len(fixes_applied)} fix(es)."
        elif fixes_applied and errors_remaining:
            message = (
                f"Hive '{hive_name}' partially sanitized. Applied {len(fixes_applied)} fix(es), "
                f"but {len(errors_remaining)} error(s) remain unfixable."
            )
        else:
            message = f"Hive '{hive_name}' has {len(errors_remaining)} unfixable error(s)."

        return {
            "status": "success" if not is_corrupt else "error",
            "message": message,
            "hive_name": hive_name,
            "normalized_name": normalized,
            "fixes_applied": fixes_applied,
            "errors_remaining": errors_remaining,
            "is_corrupt": is_corrupt,
            "fix_count": len(fixes_applied),
            "error_count": len(errors_remaining),
        }

    except Exception as e:
        logger.error(f"Error during sanitization of hive '{normalized}': {e}", exc_info=True)
        return {"status": "error", "message": f"Failed to sanitize hive: {e}", "error_type": "sanitization_error"}
