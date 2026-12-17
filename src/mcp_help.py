"""
Help documentation and MCP tool reference for Bees ticket management system.

This module contains the help function that provides comprehensive documentation
for all available MCP tools, their parameters, and core system concepts.
"""

from typing import Any

from .query_parser import MULTI_ID_QUERY_YAML


def _help() -> dict[str, Any]:
    """
    Display available MCP tools and their parameters.

    Returns comprehensive list of all available Bees MCP commands with their
    parameters, types, and brief descriptions—similar to --help output.

    CRITICAL: NEVER modify tickets or directory structure directly via file operations.
    ALWAYS use the MCP server tools (create_ticket, update_ticket, delete_ticket, etc.).
    Direct file modifications bypass validation, relationship sync, and can corrupt the ticket database.

    HIVES
    - Isolated ticket directories within repo, tracked in ~/.bees/config.json
    - Identity marker: .hive/identity.json contains normalized_name, display_name, created_at
    - Tickets stored flat at hive root
    - Naming: Display name normalized (lowercase, spaces→underscores, special chars removed)
    - Config keys and ticket ID prefixes use normalized names
    - Discovery: Primary lookup in config.json, fallback scan_for_hive() for .hive markers

    QUEEN REPOS
    - See the QUEEN REPOS section in the returned concepts for cross-scope access and write targeting.

    TICKET TYPES
    - Dynamic tier system: Ticket types are configured in ~/.bees/config.json under child_tiers
    - t0 (Bee): Top-level tier, always present, optional children array, no parent field allowed
    - Child tiers (t1, t2, t3...): Configured dynamically via child_tiers config
    - Each child tier requires a parent from the tier above (t1 parent is t0, t2 parent is t1, etc.)
    - Tier names are configurable with optional singular/plural friendly names
    - ID format: <type>.<id> where type=b (bee), t1, t2, etc. (e.g., b.Amx, t1.X4F2, t2.nQ3xA)
    - Schema: Markdown with YAML frontmatter, schema_version field marks valid tickets

    CHILD_TIERS CONFIGURATION
    - Three-level resolution: hive-level → scope-level → global-level → bees-only default
    - Resolution: For a given hive, check hive child_tiers first, then scope, then global. First defined level wins.
    - Absent semantics: None or missing child_tiers at a level = fall through to next level
    - Present semantics: child_tiers present at a level (even empty {}) = stops the chain
    - Empty {} stops the chain and means bees-only for that hive (no child tiers)
    - Structure: {"t1": ["Task", "Tasks"], "t2": ["Subtask", "Subtasks"]}
    - Tier keys must follow pattern t[0-9]+ (t1, t2, t3, etc.), sequential starting at t1
    - Friendly names [singular, plural] are optional (use [] for unnamed tiers)
    - Hive-level override example: A hive with child_tiers: {"t1": ["Epic", "Epics"]} uses Epics
      even if scope defines Tasks/Subtasks. Another hive with child_tiers: {} is bees-only.
      A hive with no child_tiers key inherits from scope or global.
    - Use get_types with optional hive_name parameter to see resolved tiers for a specific hive
    - Use set_types to set or unset child_tiers at any scope (global, repo_scope, or hive)
    - Controls which ticket types are valid when creating tickets
    - Determines tier hierarchy for parent-child relationships

    STATUS_VALUES
    - Three-level resolution: hive-level → scope-level → global-level → freeform default
    - Resolution: For a given hive, check hive status_values first, then scope, then global. First defined level wins.
    - Absent semantics: None or missing status_values at a level = fall through to next level
    - Present semantics: Non-empty status_values list at a level = stops the chain
    - Empty list [] treated as absent (falls through to next level)
    - Each level completely overrides lower levels (no merging between levels)
    - When no level defines status_values: freeform mode (any string value accepted)
    - Structure: status_values: ["open", "in_progress", "completed"]

    PARENT/CHILD RELATIONSHIPS
    - Valid pairs: Follow tier hierarchy (t0→t1, t1→t2, t2→t3, etc.)
    - Hierarchy determined by child_tiers configuration in ~/.bees/config.json
    - Create children separately with parent=B; B.children is updated to include each new child
    - On create, non-empty children returns invalid_children before writing; null and [] are accepted
    - Updates cannot change parent or children
    - Delete cascade: Two-phase bottom-up algorithm deletes entire child subtree (fail-fast on read errors)
    - Delete behavior: Delete a child to remove it from its parent's children array;
      other relationship fields in surviving tickets are not modified; dangling refs detected by linter
    - Child tier constraint: All child tiers (t1, t2, t3...) require parent field

    DEPENDENCIES
    - up_dependencies: Tickets this one depends on (blockers)
    - down_dependencies: Tickets depending on this one (blocked items)
    - Bidirectional sync: Setting A.up_dependencies=[B] auto-updates B.down_dependencies=[A]
    - Same-type restriction: Bees→Bees, Tasks→Tasks, Subtasks→Subtasks only
    - Circular detection: Validates no direct or transitive cycles
    - Delete behavior: By default, surviving tickets are not modified (dependency arrays may contain stale
      refs). Set delete_with_dependencies: true in global config to remove the deleted subtree from
      external tickets' dependency arrays before deletion.

    QUERIES
    - Multi-stage pipeline: Each stage filters or traverses previous result set
    - Terms in one stage AND together, so two different id= terms never match.
    - Use id~ alternation to select several known tickets, e.g.:
        @MULTI_ID_QUERY_YAML@
    - Search terms (AND logic): type=, id=, id~regex, status=, title~regex, tag~regex, hive=, hive~regex
    - Priority terms (search): priority=N, priority!=N, priority<N, priority<=N, priority>N, priority>=N
      (N an integer, negatives allowed); priority=none matches only tickets with no priority
    - Graph terms (traversal): parent, children, up_dependencies, down_dependencies
    - Stage purity: Each stage is ONLY search OR ONLY graph, never mixed
    - Named queries: Stored in ~/.bees/config.json under named_queries, validated on save

    Returns:
        dict: Contains 'commands' list with command details and 'concepts' with technical reference
    """
    commands = [
        {"name": "health_check", "description": "Check MCP server health status", "parameters": []},
        {
            "name": "create_ticket",
            "description": (
                "Create a new ticket (bee, task, or subtask). Dependency fields accept short or long names; "
                "both spellings of one field are mutually exclusive and refused before writing, even for null or []."
            ),
            "parameters": [
                {
                    "name": "ticket_type",
                    "type": "str",
                    "required": True,
                    "description": (
                        "Type: bee (t0) or child tier (t1, t2, t3...). Valid types depend on "
                        "child_tiers configuration in ~/.bees/config.json. Bee (t0) is always valid."
                    ),
                },
                {"name": "title", "type": "str", "required": True, "description": "Ticket title"},
                {"name": "hive", "type": "str", "required": True, "description": "Hive name for ticket"},
                {"name": "body", "type": "str", "required": False, "description": "Ticket body"},
                {
                    "name": "body_file", "type": "str", "required": False,
                    "description": "UTF-8 body file; mutually exclusive with body",
                },
                {"name": "parent", "type": "str", "required": False, "description": "Parent ticket ID"},
                {
                    "name": "children",
                    "type": "list[str] | null",
                    "required": False,
                    "description": (
                        "Must be null or []; non-empty lists return invalid_children before writing. "
                        "Create children separately with parent set to this ticket's ID."
                    ),
                },
                {
                    "name": "up_deps",
                    "type": "list[str]",
                    "required": False,
                    "description": "Blocking ticket IDs; alias: up_dependencies",
                },
                {
                    "name": "down_deps",
                    "type": "list[str]",
                    "required": False,
                    "description": "Blocked ticket IDs; alias: down_dependencies",
                },
                {
                    "name": "up_dependencies", "type": "list[str] | null", "required": False,
                    "description": "Alias for up_deps; pass only one spelling",
                },
                {
                    "name": "down_dependencies", "type": "list[str] | null", "required": False,
                    "description": "Alias for down_deps; pass only one spelling",
                },
                {"name": "tags", "type": "list[str]", "required": False, "description": "Tag strings"},
                {"name": "status", "type": "str", "required": False, "description": "Status"},
                {
                    "name": "priority",
                    "type": "int | null",
                    "required": False,
                    "description": "Integer priority, may be zero or negative; null or omitted means no priority",
                },
                {
                    "name": "reference_materials",
                    "type": "list[dict] | null",
                    "required": False,
                    "description": (
                        "Reference materials for the bee; null or list of dicts with required 'value' key and "
                        "optional 'resolver' string key"
                    ),
                },
                {
                    "name": "repo_root", "type": "str", "required": False,
                    "description": "Explicit repo root path (fallback for non-Roots clients)",
                },
            ],
        },
        {
            "name": "update_ticket",
            "description": (
                "Update one ticket, or batch-update status, priority, add_tags and remove_tags. "
                "Per ticket in CLI and MCP, apply tags full replacement (single mode only), then remove_tags, "
                "then add_tags; a tag in both lists ends up present, regardless of CLI flag order. "
                "Dependency fields accept short or long names in single mode; both spellings of one field "
                "are mutually exclusive and refused before writing, even for null or []."
            ),
            "parameters": [
                {
                    "name": "ticket_ids", "type": "str | list[str]", "required": True,
                    "description": "Ticket ID or list of IDs to update",
                },
                {
                    "name": "hive", "type": "str", "required": False,
                    "description": "Hive to search; omit for by-ID scope lookup",
                },
                {"name": "title", "type": "str", "required": False, "description": "New title"},
                {"name": "body", "type": "str", "required": False, "description": "New body"},
                {
                    "name": "body_file", "type": "str", "required": False,
                    "description": "UTF-8 body file; mutually exclusive with body",
                },
                {
                    "name": "up_deps", "type": "list[str] | null", "required": False,
                    "description": "Replacement blocking IDs (single mode); alias: up_dependencies. Null or [] clears",
                },
                {
                    "name": "down_deps", "type": "list[str] | null", "required": False,
                    "description": "Replacement blocked IDs (single mode); alias: down_dependencies. Null or [] clears",
                },
                {
                    "name": "up_dependencies", "type": "list[str] | null", "required": False,
                    "description": "Alias for up_deps (single mode); pass only one spelling. Omitted keeps the field",
                },
                {
                    "name": "down_dependencies", "type": "list[str] | null", "required": False,
                    "description": "Alias for down_deps (single mode); pass only one spelling. Omitted keeps the field",
                },
                {
                    "name": "tags", "type": "list[str]", "required": False,
                    "description": "Full replacement first (single mode)",
                },
                {
                    "name": "add_tags", "type": "list[str]", "required": False,
                    "description": "Tags to add last (single and batch); overlap stays present",
                },
                {
                    "name": "remove_tags", "type": "list[str]", "required": False,
                    "description": "Tags to remove before additions (single and batch)",
                },
                {"name": "status", "type": "str", "required": False, "description": "New status"},
                {
                    "name": "reference_materials", "type": "list[dict] | null", "required": False,
                    "description": "New reference materials; null clears them",
                },
                {
                    "name": "repo_root", "type": "str", "required": False,
                    "description": "Explicit repo root path (fallback for non-Roots clients)",
                },
                {
                    "name": "priority",
                    "type": "int | null",
                    "required": False,
                    "description": (
                        "New integer priority, may be zero or negative; null clears it, omitted leaves it "
                        "unchanged. Works in batch updates"
                    ),
                },
            ],
        },
        {
            "name": "edit_ticket_body",
            "description": "Plain-text find-and-replace of exact text you supply; missing/ambiguous matches return "
                           "invalid_argument without writes. Detected changes return concurrent_modification. "
                           "Archived targets keep ticket_not_found with archive_hints; archives remain read-only.",
            "parameters": [
                {"name": "ticket_id", "type": "str", "required": True,
                 "description": "Target ticket ID; archived IDs return location hints"},
                {"name": "old", "type": "str", "required": True,
                 "description": "Nonempty literal text to find; at most 10000 characters"},
                {"name": "new", "type": "str", "required": True,
                 "description": "Literal replacement; at most 10000 characters; empty deletes"},
                {"name": "replace_all", "type": "bool", "required": False,
                 "description": "Replace all non-overlapping matches; default requires exactly one"},
                {"name": "hive", "type": "str", "required": False, "description": "Optional hive name"},
                {"name": "repo_root", "type": "str", "required": False,
                 "description": "Explicit repo root path (fallback for non-Roots clients)"},
            ],
        },
        {
            "name": "delete_ticket",
            "description": "Delete one or more tickets and cascade to children",
            "parameters": [
                {
                    "name": "ticket_ids", "type": "str | list[str]", "required": True,
                    "description": "Ticket ID or list of IDs to delete",
                },
                {
                    "name": "hive", "type": "str", "required": False,
                    "description": "Hive to search; omit for by-ID scope lookup",
                },
                {
                    "name": "repo_root", "type": "str", "required": False,
                    "description": "Explicit repo root path (fallback for non-Roots clients)",
                },
            ],
        },
        {
            "name": "show_ticket",
            "description": "Retrieve tickets; always returns body (or matches). For fields without the body, "
                           "use execute_freeform_query with an id= stage and report, e.g. "
                           "{stages: [[id=b.amx]], report: [ticket_status, tags]}. "
                           "Optional match replaces body with matches while retaining other fields. "
                           "No non-empty matches omits that ticket with a per-ID invalid_argument error; "
                           "other IDs still return with status success. An invalid regex, empty pattern or "
                           "non-string match returns a request-wide structured invalid_argument result.",
            "parameters": [
                {"name": "ticket_ids", "type": "list[str]", "required": True, "description": "Ticket IDs to retrieve"},
                {"name": "match", "type": "str", "required": False,
                 "description": "Python regex with MULTILINE and DOTALL enabled. "
                                "Use (?-s:^#+ .*$) to match heading lines with DOTALL off in that group. "
                                r"Use ^## Progress.*?(?=^## |\Z) for text from a caller-chosen line up to the next "
                                "line starting with caller-chosen text, or body end, using a lazy match and "
                                "lookahead. These are caller patterns; bees interprets no headings or sections. "
                                "Python rejects the global (?-s) form. "
                                "Returns non-empty, non-overlapping full match texts in body order as matches. "
                                "Bodies are plain text. Omitted or null returns full bodies."},
            ],
        },
        {
            "name": "get_types",
            "description": "Get valid ticket types, resolved for a specific hive or scope default",
            "parameters": [
                {
                    "name": "hive_name", "type": "str", "required": False,
                    "description": "Hive name to resolve tiers for (uses scope default if omitted)",
                },
            ],
        },
        {
            "name": "set_types",
            "description": "Set or unset child_tiers configuration at the global, repo_scope, or hive level",
            "parameters": [
                {
                    "name": "scope", "type": "str", "required": True,
                    "description": "Target scope: 'global', 'repo_scope', or 'hive'",
                },
                {
                    "name": "hive", "type": "str", "required": False,
                    "description": "Hive name (required when scope='hive')",
                },
                {
                    "name": "child_tiers", "type": "dict", "required": False,
                    "description": (
                        "Dict mapping tier keys to [singular, plural] arrays."
                        " {} for bees-only. Required unless unset=True."
                    ),
                },
                {
                    "name": "unset", "type": "bool", "required": False,
                    "description": "If True, remove child_tiers from the target level (idempotent)",
                },
                {
                    "name": "repo_root", "type": "str", "required": False,
                    "description": "Optional explicit repo root path (fallback for non-Roots clients)",
                },
            ],
        },
        {
            "name": "add_named_query",
            "description": "Register a named query for reuse",
            "parameters": [
                {"name": "name", "type": "str", "required": True, "description": "Query name"},
                {"name": "query_yaml", "type": "str", "required": True, "description": "YAML query structure"},
            ],
        },
        {
            "name": "execute_named_query",
            "description": "Execute a named query",
            "parameters": [
                {"name": "query_name", "type": "str", "required": True, "description": "Name of saved query"},
            ],
        },
        {
            "name": "execute_freeform_query",
            "description": "Execute a query from YAML string",
            "parameters": [
                {"name": "query_yaml", "type": "str", "required": True, "description": "YAML query pipeline"},
            ],
        },
        {
            "name": "generate_index",
            "description": "Write index.md only at registered hive roots. An unresolved hive returns"
            " hive_not_found. Without hive, index the caller's matching scopes; no matching scope"
            " (including no config) returns no_matching_scope naming the caller's directory."
            " A matched scope with no hives succeeds without writing.",
            "parameters": [
                {
                    "name": "hive", "type": "str", "required": False,
                    "description": "Registered hive name to index (normalized); a write queen can target"
                    " a foreign hive. Omit for all hives in the caller's matching scopes.",
                },
                {
                    "name": "repo_root", "type": "str", "required": False,
                    "description": "Explicit repo root path (fallback for non-Roots clients)",
                },
            ],
        },
        {
            "name": "colonize_hive",
            "description": "Create and register a new hive",
            "parameters": [
                {"name": "name", "type": "str", "required": True, "description": "Display name for hive"},
                {"name": "path", "type": "str", "required": True, "description": "Absolute path to hive directory"},
            ],
        },
        {"name": "list_hives", "description": "List all registered hives with ticket counts", "parameters": []},
        {
            "name": "abandon_hive",
            "description": "Unregister a hive (files unchanged)",
            "parameters": [
                {"name": "hive", "type": "str", "required": True, "description": "Hive to abandon"},
                {
                    "name": "scope", "type": "str", "required": False,
                    "description": "Exact scope key to abandon from, instead of the scopes matching"
                    " the caller's root; works when its folder is gone. The caller's root (Roots,"
                    " else repo_root) still applies to the queen write check",
                },
                {
                    "name": "repo_root", "type": "str", "required": False,
                    "description": "Explicit repo root path (fallback for non-Roots clients)",
                },
            ],
        },
        {
            "name": "rename_hive",
            "description": "Rename hive and its registry entry; ticket IDs remain unchanged",
            "parameters": [
                {"name": "old_name", "type": "str", "required": True, "description": "Current hive name"},
                {"name": "new_name", "type": "str", "required": True, "description": "New hive name"},
                {
                    "name": "rename_folder", "type": "bool", "required": False,
                    "description": "Rename the hive folder too (default true)",
                },
                {"name": "description", "type": "str", "required": False, "description": "New hive description"},
                {
                    "name": "repo_root", "type": "str", "required": False,
                    "description": "Explicit repo root path (fallback for non-Roots clients)",
                },
            ],
        },
        {
            "name": "sanitize_hive",
            "description": "Validate and auto-fix malformed tickets in hive",
            "parameters": [
                {"name": "hive", "type": "str", "required": True, "description": "Hive to sanitize"},
                {
                    "name": "repo_root", "type": "str", "required": False,
                    "description": "Explicit repo root path (fallback for non-Roots clients)",
                },
            ],
        },
        {
            "name": "move_bee",
            "description": "Move bee tickets to a different hive within the same scope",
            "parameters": [
                {
                    "name": "bee_ids",
                    "type": "list[str]",
                    "required": True,
                    "description": "Bee ticket IDs to move (e.g., ['b.Amx', 'b.X4F'])",
                },
                {
                    "name": "hive",
                    "type": "str",
                    "required": True,
                    "description": "Normalized name of the destination hive",
                },
                {
                    "name": "force", "type": "bool", "required": False,
                    "description": "Bypass status/tier compatibility checks (default false)",
                },
                {
                    "name": "repo_root",
                    "type": "str",
                    "required": False,
                    "description": "Optional explicit repo root path",
                },
            ],
            "returns": (
                "On success: {status, moved: list, skipped: list, not_found: list, failed: list[{id, reason}]}. "
                "Matching unresolved archived IDs add optional archive_hints: list[{id, message, "
                "matches: list[{hive, path}]}], without changing report slots or status. "
                "On error: {status: 'error', message, error_type}."
            ),
        },
    ]

    concepts = """
CRITICAL: NEVER modify tickets or directory structure directly via file operations.
ALWAYS use the MCP server tools (create_ticket, update_ticket, delete_ticket, etc.).
Direct file modifications bypass validation, relationship sync, and can corrupt the ticket database.

HIVES
- Isolated ticket directories within repo, tracked in ~/.bees/config.json
- Identity marker: .hive/identity.json contains normalized_name, display_name, created_at
- Tickets stored flat at hive root
- Naming: Display name normalized (lowercase, spaces→underscores, special chars removed)
- Config keys and ticket ID prefixes use normalized names
- Discovery: Primary lookup in config.json, fallback scan_for_hive() for .hive markers
- Archived IDs: show_ticket, update_ticket, delete_ticket, append_ticket_body, edit_ticket_body, move_bee and clone_bee
  can return archive_hints with hive/file locations; open the files directly to read them.

QUEEN REPOS
- Registered manually in ~/.bees/config.json under queen_repos; list_hives, show_ticket and queries read all scopes.
- write: true also permits cross-scope writes through CLI and MCP; read-only queens get permission_denied.
- By ticket ID: update_ticket, append_ticket_body, edit_ticket_body, delete_ticket, clone_bee without a destination.
- By-ID lookup checks own hives first, searching foreign scopes only for locally missing IDs. Missing/unreadable
  foreign hives are skipped with a warning; tickets only there count as not found (not_found in batch results).
- By named hive: create_ticket and ticket writes with hive; move_bee/clone_bee use the destination hive's view.
- Hive writes: rename_hive, abandon_hive, sanitize_hive, undertaker, named-hive generate_index,
  and set_types/set_status_values with scope=hive.
- The owner's tiers, status values and inherited hives apply; parent/dependency links resolve in that view.
  Move/clone retain source visibility, same-scope and compatibility checks.
- A hive name visible in the queen's own matching scopes always means its own hive, with no foreign fallback.
- Outside that local view, a name registered in several scopes or an ID found in several returns config_conflict
  naming the scopes. Run the CLI from the owning project or select its MCP root (repo_root without Roots).
  For ticket operations, omit hive and use a unique ticket ID; required hive names need the owning root.
- A wildcard owner's root-dependent inherited view returns config_conflict; select a concrete owning root.
- Batch update/delete without hive group IDs per scope. In multi-scope batches, completed groups stand;
  failing groups' IDs and reasons appear in failed. Missing IDs go to not_found in these by-ID batches.
  With explicit hive, batch update puts missing IDs in failed (Ticket does not exist: <id>);
  batch delete uses not_found with or without hive. Inspect both lists even on success.
- colonize_hive, repo/scope-level settings and named-query writes retain their existing targeting rules.
  Non-queen callers keep their normal scoped access.

TICKET TYPES
- Dynamic tier system: Ticket types are configured in ~/.bees/config.json under child_tiers
- t0 (Bee): Top-level tier, always present, optional children array, no parent field allowed
- Child tiers (t1, t2, t3...): Configured dynamically via child_tiers config
- Each child tier requires a parent from the tier above (t1 parent is t0, t2 parent is t1, etc.)
- Tier names are configurable with optional singular/plural friendly names
- ID format: <type>.<id> where type=b (bee), t1, t2, etc. (e.g., b.Amx, t1.X4F2, t2.nQ3xA)
- Schema: Markdown with YAML frontmatter, schema_version field marks valid tickets

CHILD_TIERS CONFIGURATION
- Three-level resolution: hive-level → scope-level → global-level → bees-only default
- Resolution: For a given hive, check hive child_tiers first, then scope, then global. First defined level wins.
- Absent semantics: None or missing child_tiers at a level = fall through to next level
- Present semantics: child_tiers present at a level (even empty {}) = stops the chain
- Empty {} stops the chain and means bees-only for that hive (no child tiers)
- Structure: {"t1": ["Task", "Tasks"], "t2": ["Subtask", "Subtasks"]}
- Tier keys must follow pattern t[0-9]+ (t1, t2, t3, etc.), sequential starting at t1
- Friendly names [singular, plural] are optional (use [] for unnamed tiers)
- Hive-level override example: A hive with child_tiers: {"t1": ["Epic", "Epics"]} uses Epics
  even if scope defines Tasks/Subtasks. Another hive with child_tiers: {} is bees-only.
  A hive with no child_tiers key inherits from scope or global.
- Use get_types with optional hive_name parameter to see resolved tiers for a specific hive
- Use set_types to set or unset child_tiers at any scope (global, repo_scope, or hive)
- Controls which ticket types are valid when creating tickets
- Determines tier hierarchy for parent-child relationships

STATUS_VALUES
- Three-level resolution: hive-level → scope-level → global-level → freeform default
- Resolution: For a given hive, check hive status_values first, then scope, then global. First defined level wins.
- Absent semantics: None or missing status_values at a level = fall through to next level
- Present semantics: Non-empty status_values list at a level = stops the chain
- Empty list [] treated as absent (falls through to next level)
- Each level completely overrides lower levels (no merging between levels)
- When no level defines status_values: freeform mode (any string value accepted)
- Structure: status_values: ["open", "in_progress", "completed"]

PARENT/CHILD RELATIONSHIPS
- Valid pairs: Follow tier hierarchy (t0→t1, t1→t2, t2→t3, etc.)
- Hierarchy determined by child_tiers configuration in ~/.bees/config.json
- Create children separately with parent=B; B.children is updated to include each new child
- On create, non-empty children returns invalid_children before writing; null and [] are accepted
- Updates cannot change parent or children
- Delete cascade: Two-phase bottom-up algorithm deletes entire child subtree (fail-fast on read errors)
- Delete behavior: Delete a child to remove it from its parent's children array;
  other relationship fields in surviving tickets are not modified; dangling refs detected by linter
- Child tier constraint: All child tiers (t1, t2, t3...) require parent field

DEPENDENCIES
- up_dependencies: Tickets this one depends on (blockers)
- down_dependencies: Tickets depending on this one (blocked items)
- Bidirectional sync: Setting A.up_dependencies=[B] auto-updates B.down_dependencies=[A]
- Same-type restriction: Bees→Bees, Tasks→Tasks, Subtasks→Subtasks only
- Circular detection: Validates no direct or transitive cycles
- Delete behavior: By default, surviving tickets are not modified (dependency arrays may contain stale
  refs). Set delete_with_dependencies: true in global config to remove the deleted subtree from
  external tickets' dependency arrays before deletion.

QUERIES
- Multi-stage pipeline: Each stage filters or traverses previous result set
- Terms in one stage AND together, so two different id= terms never match.
- Use id~ alternation to select several known tickets, e.g.:
    @MULTI_ID_QUERY_YAML@
- Search terms (AND logic): type=, id=, id~regex, status=, title~regex, tag~regex, hive=, hive~regex
- Priority terms (search): priority=N, priority!=N, priority<N, priority<=N, priority>N, priority>=N
  (N an integer, negatives allowed); priority=none matches only tickets with no priority
- Graph terms (traversal): parent, children, up_dependencies, down_dependencies
- Stage purity: Each stage is ONLY search OR ONLY graph, never mixed
- Named queries: Stored in ~/.bees/config.json under named_queries, validated on save
"""

    concepts = concepts.replace("@MULTI_ID_QUERY_YAML@", MULTI_ID_QUERY_YAML)
    return {"status": "success", "commands": commands, "concepts": concepts}


_help.__doc__ = _help.__doc__.replace("@MULTI_ID_QUERY_YAML@", MULTI_ID_QUERY_YAML)
