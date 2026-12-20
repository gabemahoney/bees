"""
MCP Query Operations Module

Provides query operation functions for the Bees ticket management MCP server.
Handles named query registration and execution (both named and freeform queries).

This module is part of the modular refactoring of mcp_server.py to improve
maintainability and separation of concerns.
"""

import logging
from pathlib import Path
from typing import Any

import yaml

from .config import (
    check_for_config_conflicts,
    check_query_name_conflict,
    check_schema_version,
    find_matching_scope,
    hive_not_found_error,
    load_global_config,
    no_hives_visible_message,
    resolve_named_query,
    update_global_config,
)
from .paths import build_read_hive_collection
from .pipeline import HiveNotFoundError, PipelineEvaluator
from .query_parser import QueryParser, QueryValidationError
from .repo_context import get_repo_root
from .repo_utils import get_repo_root_from_path  # noqa: F401 - kept for monkeypatching in tests

logger = logging.getLogger(__name__)

# Maps internal ticket dict keys to output field names
_FIELD_NAME_MAP = {
    "id": "ticket_id",
    "issue_type": "ticket_type",
    "status": "ticket_status",
}


def _project_tickets(
    ticket_ids: set[str],
    report: list[str],
    tickets: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Build projection of ticket data for the requested report fields.

    Args:
        ticket_ids: Set of matching ticket IDs
        report: List of field names to include (already validated)
        tickets: In-memory ticket dict from PipelineEvaluator

    Returns:
        List of dicts sorted by ticket_id ascending. Each dict contains
        ticket_id plus the requested fields. Missing values are None.
    """
    # Internal key for each report field (reverse of _FIELD_NAME_MAP)
    _output_to_internal = {v: k for k, v in _FIELD_NAME_MAP.items()}

    rows = []
    for tid in sorted(ticket_ids):
        ticket = tickets.get(tid, {})
        row: dict[str, Any] = {"ticket_id": tid}
        for field in report:
            internal_key = _output_to_internal.get(field, field)
            row[field] = ticket.get(internal_key)
        rows.append(row)
    return rows


def _add_named_query(name: str, query_yaml: str, scope: str, resolved_root: Path) -> dict[str, Any]:
    """
    Register a new named query in config-backed storage.

    Queries are validated at registration time. The query is stored in the
    global config (``~/.bees/config.json``) under either the top-level
    ``queries`` dict (scope="global") or the matched repo scope's ``queries``
    dict (scope="repo").

    Args:
        name: Name for the query (used to execute it later)
        query_yaml: YAML string representing the query structure
        scope: Where to store the query ("global" or "repo")
        resolved_root: Pre-resolved repo root path

    Returns:
        dict: Success or error status with query information
    """
    # Check for config conflicts before proceeding
    conflict_error = check_for_config_conflicts(resolved_root)
    if conflict_error is not None:
        return conflict_error
    schema_error = check_schema_version()
    if schema_error is not None:
        return schema_error

    # Validate name is not empty
    if not name or not name.strip():
        error_msg = "Query name cannot be empty"
        logger.error(error_msg)
        return {"status": "error", "error_type": "invalid_query", "message": error_msg}

    name = name.strip()

    # Validate scope
    if scope not in ("global", "repo"):
        return {
            "status": "error",
            "error_type": "invalid_scope",
            "message": f"Invalid scope '{scope}'. Must be 'global' or 'repo'.",
        }

    # Parse and validate query structure
    try:
        try:
            query_data = yaml.safe_load(query_yaml)
        except yaml.YAMLError as e:
            raise QueryValidationError(f"Invalid YAML: {e}") from e
        parser = QueryParser()
        parsed = parser.parse_and_validate(query_data)
    except QueryValidationError as e:
        error_msg = f"Invalid query structure: {e}"
        logger.error(error_msg)
        return {"status": "error", "error_type": "parse_error", "message": error_msg}
    except Exception as e:
        error_msg = f"Failed to parse query: {e}"
        logger.error(error_msg)
        return {"status": "error", "error_type": "parse_error", "message": error_msg}

    # Build stored query dict
    stored_query: dict = {"stages": parsed.stages}
    if parsed.report is not None:
        stored_query["report"] = parsed.report

    def add(global_config):
        # For scope="repo": verify resolved_root matches a registered scope
        matched_pattern = find_matching_scope(resolved_root, global_config) if scope == "repo" else None
        if scope == "repo" and matched_pattern is None:
            return {
                "status": "error",
                "error_type": "scope_not_found",
                "message": f"No registered scope matches repo root '{resolved_root}'.",
            }

        # Check for name conflicts BEFORE writing
        conflict = check_query_name_conflict(name, scope, resolved_root, global_config)
        if conflict is not None:
            return {
                "status": "error",
                "error_type": "query_name_conflict",
                "message": f"Query '{name}' already exists at {conflict['level']} level ({conflict['location']}).",
                "conflict_level": conflict["level"],
                "conflict_location": conflict["location"],
            }

        # Write parsed query to the appropriate queries dict in global config
        if scope == "global":
            if "queries" not in global_config:
                global_config["queries"] = {}
            global_config["queries"][name] = stored_query
        else:  # scope == "repo"
            scope_data = global_config["scopes"][matched_pattern]
            if "queries" not in scope_data:
                scope_data["queries"] = {}
            scope_data["queries"][name] = stored_query

        logger.info(f"Successfully registered named query: {name} (scope={scope})")
        return {
            "status": "success",
            "query_name": name,
            "scope": scope,
            "message": f"Query '{name}' registered successfully",
        }

    return update_global_config(add).response()


def _delete_named_query(name: str, resolved_root: Path) -> dict[str, Any]:
    """
    Delete a named query from config-backed storage.

    Searches for the query by name — first in global queries, then across all
    repo scopes. If the last query at a scope level is removed, the ``queries``
    key is cleaned up entirely.

    Args:
        name: Name of the query to delete
        resolved_root: Pre-resolved repo root path (used for context only)

    Returns:
        dict: Success or error status with query information
    """
    # Check for config conflicts before proceeding
    conflict_error = check_for_config_conflicts(resolved_root)
    if conflict_error is not None:
        return conflict_error
    schema_error = check_schema_version()
    if schema_error is not None:
        return schema_error

    def delete(global_config):
        # Search global queries first
        global_queries = global_config.get("queries", {})
        if name in global_queries:
            del global_queries[name]
            if not global_queries:
                global_config.pop("queries", None)
            else:
                global_config["queries"] = global_queries
            logger.info(f"Successfully deleted named query: {name} (scope=global)")
            return {
                "status": "success",
                "query_name": name,
                "message": f"Query '{name}' deleted successfully.",
            }

        # Search only the caller's matched repo scope
        matched_pattern = find_matching_scope(resolved_root, global_config)
        if matched_pattern is not None:
            scope_data = global_config["scopes"][matched_pattern]
            scope_queries = scope_data.get("queries", {})
            if name in scope_queries:
                del scope_queries[name]
                if not scope_queries:
                    scope_data.pop("queries", None)
                else:
                    scope_data["queries"] = scope_queries
                logger.info(f"Successfully deleted named query: {name} (scope={matched_pattern})")
                return {
                    "status": "success",
                    "query_name": name,
                    "message": f"Query '{name}' deleted successfully.",
                }

        return {
            "status": "error",
            "error_type": "query_not_found",
            "message": f"Query '{name}' not found.",
        }

    return update_global_config(delete).response()


def _list_named_queries(resolved_root: Path | None = None) -> dict[str, Any]:
    """
    List named queries from config-backed storage.

    Returns queries accessible from the current repo scope (matched
    repo-scoped queries + global queries).

    Args:
        resolved_root: Pre-resolved repo root path (used for scope matching)

    Returns:
        dict: Success status with list of query entries
    """
    # Check for config conflicts before proceeding
    conflict_error = check_for_config_conflicts(resolved_root)
    if conflict_error is not None:
        return conflict_error
    schema_error = check_schema_version()
    if schema_error is not None:
        return schema_error

    global_config = load_global_config()
    result_queries: list[dict[str, Any]] = []

    # Find matched scope for resolved_root
    matched_pattern = find_matching_scope(resolved_root, global_config) if resolved_root else None
    if matched_pattern is not None:
        scope_data = global_config.get("scopes", {}).get(matched_pattern, {})
        for qname, qdef in scope_data.get("queries", {}).items():
            result_queries.append({
                "name": qname,
                "definition": qdef,
                "scope": "repo",
                "repo_root": matched_pattern,
            })
    # Collect global queries
    for qname, qdef in global_config.get("queries", {}).items():
        result_queries.append({
            "name": qname,
            "definition": qdef,
            "scope": "global",
            "repo_root": None,
        })

    return {
        "status": "success",
        "queries": result_queries,
        "count": len(result_queries),
    }



async def _execute_named_query(
    query_name: str, resolved_root: Path | None = None
) -> dict[str, Any]:
    """
    Execute a named query.

    Args:
        query_name: Name of the registered query to execute
        resolved_root: Pre-resolved repo root path (injected by adapter)

    Returns:
        dict: Query results with list of matching ticket IDs and metadata.
            An optional top-level message explains an empty searched hive collection.

    Raises:
        ValueError: If query name not found or execution fails

    Example:
        execute_named_query("open_tasks")
    """
    # Check for config conflicts before proceeding
    conflict_error = check_for_config_conflicts(resolved_root)
    if conflict_error is not None:
        return conflict_error
    schema_error = check_schema_version()
    if schema_error is not None:
        return schema_error

    # Resolve query from config-backed storage
    global_config = load_global_config()
    resolution = resolve_named_query(query_name, resolved_root, global_config)

    if resolution["status"] == "out_of_scope":
        return {
            "status": "error",
            "error_type": "query_out_of_scope",
            "message": f"Query '{query_name}' exists but is not accessible from the current scope.",
        }

    if resolution["status"] == "not_found":
        # Collect all accessible query names (repo scope + global)
        available: list[str] = []
        seen: set[str] = set()
        matched_pattern = find_matching_scope(resolved_root, global_config)
        if matched_pattern is not None:
            scope_data = global_config.get("scopes", {}).get(matched_pattern, {})
            for q in sorted(scope_data.get("queries", {}).keys()):
                if q not in seen:
                    seen.add(q)
                    available.append(q)
        for q in sorted(global_config.get("queries", {}).keys()):
            if q not in seen:
                seen.add(q)
                available.append(q)
        return {
            "status": "error",
            "error_type": "query_not_found",
            "message": f"Query not found: {query_name}",
            "available_queries": available,
        }

    stages = resolution["stages"]
    report: list[str] | None = resolution.get("report")

    # Execute query using pipeline evaluator
    try:
        root = resolved_root or get_repo_root()
        hive_collection = build_read_hive_collection(root, global_config)
        empty_hives_message = no_hives_visible_message(root, global_config) if not hive_collection else None
        evaluator = PipelineEvaluator(hive_collection=hive_collection, empty_hives_message=empty_hives_message)
        result_ids = evaluator.execute_query(stages)

        logger.info(f"Query '{query_name}' returned {len(result_ids)} tickets")

        result = {
            "status": "success",
            "query_name": query_name,
            "result_count": len(result_ids),
        }
        if report is not None:
            result["tickets"] = _project_tickets(result_ids, report, evaluator.tickets)
        else:
            result["ticket_ids"] = sorted(result_ids)
        if empty_hives_message is not None:
            result["message"] = empty_hives_message
        return result

    except HiveNotFoundError as e:
        return hive_not_found_error(str(e), resolved_root)
    except Exception as e:
        error_msg = f"Failed to execute query '{query_name}': {e}"
        logger.error(error_msg)
        return {"status": "error", "error_type": "execution_error", "message": error_msg}


async def _execute_freeform_query(
    query_yaml: str, resolved_root: Path | None = None
) -> dict[str, Any]:
    """
    Execute a YAML query pipeline directly without persisting it.

    This function enables one-step ad-hoc query execution without polluting
    the query registry. The query is validated and executed immediately without
    being saved to disk.

    Args:
        query_yaml: YAML string representing the query pipeline structure
        resolved_root: Pre-resolved repo root path (injected by adapter)

    Returns:
        dict: Query results with list of matching ticket IDs and metadata
            {
                "status": "success",
                "result_count": int,
                "ticket_ids": list[str],
                "stages_executed": int
            }
            When the query has a "report" key, "tickets" (list of dicts holding
            ticket_id plus the reported fields) replaces "ticket_ids".
            An optional top-level message explains an empty searched hive collection.

    Raises:
        ValueError: If query structure is invalid or execution fails

    Example:
        _execute_freeform_query("{stages: [[type=bee], [children]]}")
        _execute_freeform_query("{stages: [[type=t1, status=open, hive=backend]], report: [title]}")
    """
    # Check for config conflicts before proceeding
    conflict_error = check_for_config_conflicts(resolved_root)
    if conflict_error is not None:
        return conflict_error
    schema_error = check_schema_version()
    if schema_error is not None:
        return schema_error

    # Parse and validate query structure
    try:
        try:
            query_data = yaml.safe_load(query_yaml)
        except yaml.YAMLError as e:
            raise QueryValidationError(f"Invalid YAML: {e}") from e
        parser = QueryParser()
        parsed = parser.parse_and_validate(query_data)
        stages = parsed.stages
        report: list[str] | None = parsed.report
        logger.info(f"Parsed and validated freeform query with {len(stages)} stages")
    except QueryValidationError as e:
        error_msg = f"Invalid query structure: {e}"
        logger.error(error_msg)
        return {"status": "error", "error_type": "parse_error", "message": error_msg}
    except Exception as e:
        error_msg = f"Failed to parse query: {e}"
        logger.error(error_msg)
        return {"status": "error", "error_type": "parse_error", "message": error_msg}

    # Execute query using pipeline evaluator
    try:
        root = resolved_root or get_repo_root()
        global_config = load_global_config()
        hive_collection = build_read_hive_collection(root, global_config)
        empty_hives_message = no_hives_visible_message(root, global_config) if not hive_collection else None
        evaluator = PipelineEvaluator(hive_collection=hive_collection, empty_hives_message=empty_hives_message)
        result_ids = evaluator.execute_query(stages)

        logger.info(f"Freeform query returned {len(result_ids)} tickets across {len(stages)} stages")

        result = {
            "status": "success",
            "result_count": len(result_ids),
            "stages_executed": len(stages),
        }
        if report is not None:
            result["tickets"] = _project_tickets(result_ids, report, evaluator.tickets)
        else:
            result["ticket_ids"] = sorted(result_ids)
        if empty_hives_message is not None:
            result["message"] = empty_hives_message
        return result

    except HiveNotFoundError as e:
        return hive_not_found_error(str(e), resolved_root)
    except Exception as e:
        error_msg = f"Failed to execute freeform query: {e}"
        logger.error(error_msg)
        return {"status": "error", "error_type": "execution_error", "message": error_msg}
