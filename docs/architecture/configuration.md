# Configuration Architecture

This document describes the configuration system architecture for the Bees ticket management system, covering the global scoped config, hive registry, name normalization rules, API design, and consistency guarantees.

## Global Scoped Configuration

Bees uses a single global config file at `~/.bees/config.json` with scoped directory pattern matching. Each scope maps a directory pattern to a set of hives and settings.

**Schema Structure**:
```json
{
  "schema_version": "4.0",
  "child_tiers": {
    "t1": ["Epic", "Epics"],
    "t2": ["Task", "Tasks"],
    "t3": ["Subtask", "Subtasks"]
  },
  "queries": {
    "global_open_bees": {"stages": [["type=bee", "status=open"]]}
  },
  "resolvers": {
    "guid_resolver": {
      "path": "/projects/myrepo/resolvers/guid_resolver.py",
      "timeout": 10,
      "convention": "Store the GUID string from the .guid file in the reference_materials value field."
    }
  },
  "scopes": {
    "/Users/dev/projects/myrepo": {
      "hives": {
        "normalized_name": {
          "display_name": "Display Name",
          "path": "/absolute/path/to/hive",
          "created_at": "2026-02-03T10:30:45.123456"
        }
      },
      "child_tiers": {
        "t1": ["Story", "Stories"],
        "t2": ["Feature", "Features"]
      },
      "queries": {
        "open_tasks": {"stages": [["type=t1", "status=open"]]},
        "all_bees_with_children": {"stages": [["type=bee"], ["children"]]}
      }
    },
    "/Users/dev/projects/bees/**": {
      "hives": { ... },
      "child_tiers": { ... }
    }
  }
}
```

**Top-Level Fields**:
- `schema_version`: Config format version, currently "4.0"
- `child_tiers`: (Optional) Global-level child_tiers configuration (dict or null). See Child Tiers Configuration below.
- `queries`: (Optional) Global-level named queries dictionary. See Named Queries Configuration below.
- `resolvers`: (Optional) Named resolver registry. Dict mapping resolver names to `{path, timeout?, convention?}` objects. Managed via `set-resolver` / `get-resolvers`. See Named Resolver Registry below.
- `delete_with_dependencies`: (Optional) Boolean, default `false`. When `true`, deleting a ticket automatically removes its ID from surviving tickets' `up_dependencies` and `down_dependencies` arrays before deletion. **Global-only** — cannot be set at scope or hive level.
- `auto_fix_dangling_refs`: (Optional) Boolean, default `false`. When `true`, `sanitize_hive` automatically removes genuinely absent dependency IDs from ticket files, recording each fix as `remove_dangling_dependency`. References found only in foreign subtrees or known to have unloadable files in scanned in-scope hives are reported and preserved; a per-file load failure does not disable unrelated cleanup. This option never clears a child's parent: a dangling parent produces the same error as when the option is off, and directory enforcement skips the child. A missing, null, empty or contradictory child parent produces `parent_id_mismatch`. **Global-only** — cannot be set at scope or hive level.
- `queen_repos`: (Optional) List of queen repo entries granting elevated cross-scope access. Absent or empty means no queen repos. Non-existent paths are silently ignored; invalid entries produce an `invalid_config` error at tool call time. See Queen Repos Configuration below.
- `scopes`: Dictionary mapping directory patterns to scope configurations

**Scope Fields**:
- `hives`: Dictionary mapping normalized hive names to HiveConfig objects
- `child_tiers`: (Optional) Scope-level child_tiers configuration (dict or null). See Child Tiers Configuration below.
- `queries`: (Optional) Scope-level named queries dictionary. See Named Queries Configuration below.

**Hive Fields**:
- `path`: Absolute path to hive directory
- `display_name`: User-friendly display name
- `created_at`: ISO 8601 timestamp of hive creation
- `allowed_resolvers`: (Optional) List of resolver names permitted for this hive (list of strings or null). Each name must exist in the global `resolvers` registry or be one of the built-in names (`"file-path"`, `"github"`, `"bees"`, or `"default"`). Enforced on create/update and when `show_ticket` resolves stored entries: a refused entry gets an error in `resolved` without calling its resolver; other entries still resolve and the call succeeds. See Named Resolver Registry below for policy and alias rules.

**Note**: Ticket IDs are globally unique across all hives. Dependencies can reference tickets in any hive, with same-tier restriction (bee→bee, t1→t1, etc.).

**Implementation**: See `src/config.py` for BeesConfig, HiveConfig dataclasses, scope matching, and load/save functions.

## Queen Repos Configuration

The `queen_repos` field grants cross-scope reads and, with `write: true`, writes to hives registered anywhere in the global config. The queen does not need a matching scope of its own. See [Queen Repos](../advanced-usage.md#queen-repos) for the write-operation and target mapping.

### Schema

`queen_repos` is a top-level list of objects. Each object has:

- `path` (required, string): Absolute path to the repository root that receives elevated access.
- `write` (optional, boolean, default `false`): When `false` (or absent), the repo has read-only elevated access. When `true`, the repo also has write access across all hives.

### Examples

```json
{
  "queen_repos": [
    { "path": "/Users/dev/projects/read-only-queen" },
    { "path": "/Users/dev/projects/write-queen", "write": true }
  ]
}
```

### Behavior

- **Non-existent paths**: If a `path` entry does not exist on disk, it is silently ignored. No error is raised and other entries continue to be evaluated normally.
- **Invalid entries**: Entries with the wrong type for any field, or entries missing the required `path` key, produce an `invalid_config` error at tool call time.

### Write Target Resolution

CLI and MCP share the write routing in `queen_write.py`. Only a queen with `write: true` uses it; read-only queens retain the `permission_denied` write guard, and non-queen callers retain normal scope filtering.

An explicit hive name takes precedence over ticket lookup. If the hive is visible in the queen's own matching scopes, the call keeps the queen's existing merged view, including normal specificity and conflict handling. That name always means the local hive; a missing ticket there does not redirect the call to a foreign hive of the same name. Otherwise, the name selects its foreign owning scope. Without a hive name, ticket writes select the owner by ticket ID. Move and clone with a destination select the destination hive's view for the whole operation.

By-ID lookup checks the queen's own hives first, searching foreign scopes only for locally missing IDs. Missing or unreadable foreign hives are skipped with a warning; IDs available only there count as not found (`not_found` in batch results).

For foreign targets, a name registered in multiple scopes or an ID found in multiple scopes returns `config_conflict` naming the candidate scopes. Disambiguate with CLI cwd in the owning project or its MCP root (`repo_root` when Roots are unavailable). Ticket operations can also omit the hive name and use a unique ticket ID. A required hive name needs the owning root; it cannot be replaced by an ID.

The request-local owning-scope context supplies the owner's non-hive settings and inherited hives. Tier and status validation still follows hive → owning scope → global → default resolution. Parent and dependency links must be visible in that owner view; move and clone keep their existing same-scope restrictions. Hive-level `set_types` / `set_status_values` write the hive's `.hive/identity.json`; registry changes such as rename and abandon edit the owning scope's entry in `~/.bees/config.json`. The context is reset after each call or batch group.

For a wildcard owner, routing must establish the inherited view without guessing a concrete root. If that view depends on the root (for example, `/projects/app/**` inheriting `/projects/*` only at some depths), return `config_conflict` describing the root-dependent scopes. The caller must run from or select a concrete owning project root.

Batch update and delete without a named hive resolve IDs and validate routing before writing, then execute groups per scope. A runtime group failure preserves completed groups and reports each failing group's ID and reason under `failed`. Missing IDs go to `not_found` in these by-ID batches. With an explicit `hive`, batch update puts missing IDs in `failed` with reason `Ticket does not exist: <id>`; batch delete uses `not_found` with or without `hive`. Single-group calls retain their ordinary result shape.

`colonize_hive`, repo/scope-level settings, and named-query writes retain their existing targeting rules. Named-hive routing also covers sanitize, undertaker, and index generation; index generation without a hive keeps its existing scope view. An explicit `abandon_hive(scope=...)` retains its exact-key selection.

## Scope Pattern Matching

Scope keys are directory paths with optional wildcard suffixes. Every scope pattern has a canonical form, and the system uses specificity rules to select the best matching scope when multiple patterns match the same repository root.

### Canonical Forms

All scope patterns reduce to one of three canonical forms:

- **Exact / trailing-slash** (`/foo/`): matches only the named directory itself. No subdirectories or children are included. A bare path with no wildcard suffix (e.g., `/foo`) is treated as this form.
- **Single-level wildcard** (`/foo/*`): matches any immediate child directory of the prefix — exactly one path segment deeper. It does not match the prefix directory itself or any grandchildren.
- **Recursive wildcard** (`/foo/**`): matches the prefix directory itself and any descendant directory at any depth.

`canonicalize_scope_pattern()` keeps a terminal `/`, `/*` or `/**` and appends `/` to a bare path. For comparison, `/foo` and `/foo/` both mean `/foo/`. `colonize_hive` reuses an equivalent key exactly as stored. When creating a key, it uses the bare repo path by default and the canonical form for an explicit `scope`.

### Specificity

When multiple scope patterns match a repository root, the most specific pattern wins. Specificity is expressed as a two-key tuple:

1. **Segment count** (primary): the number of literal path segments in the bare prefix (the pattern minus its wildcard suffix). More segments means higher specificity.
2. **Wildcard tier** (secondary): a numeric rank for the terminal wildcard — exact/trailing-slash = 0, `/*` = 1, `/**` = 2. Within the same segment count, a lower wildcard tier is more specific: an exact/trailing-slash match (0) outranks `/*` (1), which outranks `/**` (2).

**One key per canonical scope.** Two stored keys for the same canonical scope make the entire config invalid, even if neither key matches the current repo. Reads and writes that consult scopes fail with `config_load_error` before scope selection. The “Invalid config” message names both keys, their canonical scope and the source. Merge the two blocks by hand under one key in that source; [Scopes](../advanced-usage.md#scopes) gives the steps. There is no automatic migration: `update-config` loads the config with the same check and fails with the same error.

### Conflict Detection

Distinct scopes can match the same repo. For example, `/foo/**` and `/foo/` both match `/foo`. The exact scope supplies the repo settings, and both contribute hives.

For registration, `scopes_overlap()` treats identical bare prefixes as overlapping. For a descendant prefix, `/**` reaches any depth, `/*` reaches one level and an exact path reaches no descendants. Bees rejects a duplicate normalized hive name in overlapping scopes. See [Hive Name Conflict Rule](#hive-name-conflict-rule).

### Functions

- `match_scope_pattern(repo_root: Path, pattern: str) -> bool`: Check whether repo_root matches a scope pattern; results are cached per pattern
- `find_matching_scope(repo_root: Path, global_config: dict) -> str | None` returns the most specific matching key, or the owning key for a routed queen write.
- `find_all_matching_scopes(repo_root: Path, global_config: dict) -> list[tuple[str, BeesConfig]]` returns matching scopes from least to most specific, with the owning scope last for a routed queen write.
- `get_scoped_config(repo_root) -> BeesConfig | None` merges hives from those scopes and takes non-hive settings from the most specific scope or the routed owner.
- `canonicalize_scope_pattern(pattern: str) -> str`: Convert a raw scope pattern to its canonical form
- `validate_scope_pattern(pattern: str) -> None`: Raise ValueError if the pattern contains wildcards in invalid positions (only terminal `/*` or `/**` are allowed)
- `compute_scope_specificity(pattern: str) -> tuple[int, int]`: Return a `(segment_count, wildcard_tier)` tuple for ranking patterns by specificity
- `scopes_overlap(pattern_a: str, pattern_b: str) -> bool` checks for overlap when registering a hive.
- `_validate_scope_keys(global_config, *, source="config-dictionary")` raises `ConfigLoadError` for duplicate canonical scopes. Loaders, selectors and writers share this check.
- `resolve_scope_key(pattern: str, global_config: dict) -> str` validates the keys and returns the equivalent stored key if present. Otherwise it returns the supplied spelling for creation.

## Child Tiers Configuration

Child tiers define the ticket hierarchy for a hive (e.g., t1=Epic, t2=Task, t3=Subtask). Configuration is supported at three levels with fallback behavior.

### Configuration Levels

**Global Level** (top-level in `~/.bees/config.json`):
```json
{
  "child_tiers": {
    "t1": ["Epic", "Epics"],
    "t2": ["Task", "Tasks"]
  },
  "scopes": { ... }
}
```

**Scope Level** (within a scope):
```json
{
  "scopes": {
    "/path/to/repo": {
      "child_tiers": {
        "t1": ["Story", "Stories"],
        "t2": ["Feature", "Features"]
      },
      "hives": { ... }
    }
  }
}
```

**Hive Level** (within `.hive/identity.json` in the hive directory):
```json
{
  "normalized_name": "normalized_name",
  "display_name": "Display Name",
  "created_at": "2026-02-03T10:30:45.123456",
  "child_tiers": {
    "t1": ["Task", "Tasks"],
    "t2": ["Subtask", "Subtasks"]
  }
}
```

Hive-level child_tiers are stored in `.hive/identity.json`, not in the config.json hive entry. The `colonize_hive` tool writes this value at creation time.

### Resolution Order

The `resolve_child_tiers_for_hive()` function determines which child_tiers to use via fallback chain:

1. **Hive level**: Read `child_tiers` from the hive's `.hive/identity.json`
2. **Scope level**: Check scope's `child_tiers`
3. **Global level**: Check top-level `child_tiers`
4. **Default**: Return `{}` (bees-only, no child tiers)

### Fallback Semantics

**null or omitted**: Fall through to next level in the chain
**{} (empty dict)**: Stop fallback chain and use bees-only (no child tiers)
**{tier_key: [names]}**: Stop fallback chain and use this exact configuration

### No Merging

Each level completely replaces the child_tiers configuration — there is NO merging of tier definitions between levels. When a level provides a non-null child_tiers value, that exact configuration is used and the fallback chain stops.

**Implementation**: See `resolve_child_tiers_for_hive()` in `src/config.py`.

### Ticket Operation Integration

Per-hive child_tiers resolution is enforced in ticket operations to ensure tickets match their hive's tier configuration.

**create_ticket Enforcement** (`src/mcp_ticket_ops.py`):
- Resolves child_tiers for target hive using `resolve_child_tiers_for_hive()`
- Validates ticket type against resolved tiers via `validate_ticket_type()`
- Rejects child tier creation in bees-only hives (child_tiers = {})

**Bees-Only Hives**:
- When resolved child_tiers is `{}`, hive only accepts bee (t0) tickets
- Attempting to create t1/t2/t3 raises: `"Hive '{name}' is configured as bees-only. Only bee (t0) tickets can be created."`
- Enables hierarchical project hubs without child tier clutter

**update_ticket Resolution** (`src/mcp_ticket_ops.py`):
- Accepts optional `hive_name` parameter for O(1) config lookup
- Falls back to O(n) scan if hive_name not provided
- Does NOT enforce type validation (type is immutable after creation)
- Resolves hive purely for locating ticket file

**Example Scenarios**:

*Hive with custom tiers*:
```json
"hives": {
  "backend": {
    "child_tiers": {
      "t1": ["Task", "Tasks"],
      "t2": ["Subtask", "Subtasks"]
    }
  }
}
```
- create_ticket with type="t3" → Error: "Invalid ticket type 't3' for hive 'backend'"
- create_ticket with type="t1" → Success

*Bees-only hive*:
```json
"hives": {
  "hub": {
    "child_tiers": {}
  }
}
```
- create_ticket with type="bee" → Success
- create_ticket with type="t1" → Error: "Hive 'hub' is configured as bees-only. Only bee (t0) tickets can be created."

### get_types MCP Tool / get-types CLI

The `get_types` MCP tool (and `bees get-types` CLI command) reads raw `child_tiers` from all three configuration levels independently, without inheritance resolution. This provides visibility into how child tiers are configured at each level before fallback is applied.

**Parameters**:
- `repo_root` (MCP only, optional): The repo root to look up, used when neither a live MCP root nor the same session's remembered root on timeout is available (see [Repository Root Resolution Strategy](mcp_server.md#repository-root-resolution-strategy)). The CLI takes no arguments and uses the repo root of the current directory.

**Return value**:
- `global`: The raw `child_tiers` from the top-level config (dict or null)
- `scope`: The raw `child_tiers` from the most-specific matching scope block (dict or null)
- `hives`: A dictionary mapping each normalized hive name to its raw `child_tiers` (dict or null per hive)

All values are raw/stored — not resolved through the fallback chain. Null indicates the key is absent or unset at that level. `{}` (empty dict) indicates explicitly configured bees-only mode. Every hive registered in any scope that matches the repo root appears in the `hives` dictionary regardless of whether it has explicit child_tiers. When a hive name appears in multiple matching scopes, the most-specific scope's entry wins.

**Scope targets**:
- `find_matching_scope()` selects the raw `scope` value, as it does for `set_types` writes to `repo_scope`.
- `find_all_matching_scopes()` supplies the hives from all matching scopes.

**Errors** include `no_matching_scope` when no pattern matches and `config_load_error` for [duplicate scope keys](#specificity).

**CLI examples**:

View child tiers at all levels:
```
bees get-types
```

**Implementation**: See `_get_types()` in `src/mcp_ticket_ops.py`.

### set_types MCP Tool / set-types CLI

The `set_types` MCP tool (and `bees set-types` CLI command) writes or removes the `child_tiers` key at any of the three configuration levels without requiring manual edits to `~/.bees/config.json`.

**Parameters**:
- `scope` (required): `"global"`, `"repo_scope"`, or `"hive"`
- `hive` (CLI `--hive`): Required when `scope="hive"`; normalized before lookup
- `child_tiers` (CLI `--child-tiers`): The value to write. `{}` is valid (bees-only). Required unless `unset=True`.
- `unset`: Remove the `child_tiers` key from the target level (idempotent)
- `repo_root` (MCP only, optional): The repo root to use when neither a live MCP root nor the same session's remembered root on timeout is available (see [Repository Root Resolution Strategy](mcp_server.md#repository-root-resolution-strategy)). With a client root, a nonempty value must name the same folder under that strategy's comparison rule; otherwise the adapter returns `repo_root_mismatch`, naming both folders in `client_root`, `repo_root` and the message, and writes nothing. This check precedes the queen write guard and applies to every scope, including `"global"`. A client without roots support must pass it for every scope. The CLI has no such flag and uses the repo root of the current directory.

**Scope targets**:
- `global`: Reads/writes the top-level `child_tiers` key in `~/.bees/config.json`
- `repo_scope`: Uses `find_matching_scope()` to locate the matching scope block; returns `no_matching_scope` if none matches
- `hive`: Normalizes the `hive` parameter and looks up the hive in the selected scope (the owning scope for a routed queen write); returns `hive_not_found` if absent

**Write path**: Global and repo-scope writes use `update_global_config()` to validate and mutate fresh state, retrying if another config writer commits first (see [Atomic Write Strategy](#atomic-write-strategy)). Hive-level writes use `write_identity()` to update the hive's `.hive/identity.json` and invalidate its identity cache.

**Validation order inside `_set_types` (SR-2.3)**. CLI and MCP load the config first to check write access. Hive routing can load it again. Either check can return `config_load_error` before the setter body runs.

1. Check the scope, required arguments and conflicting options.
2. Validate supplied tiers with `_parse_child_tiers_data()`.
3. Load fresh state and apply the write.

**Error types**: `invalid_scope`, `missing_hive_name`, `hive_not_found`, `no_matching_scope`, `invalid_child_tiers`, `missing_child_tiers`, `conflicting_params`, `config_load_error`

**Implementation**: See `_set_types()` in `src/mcp_ticket_ops.py`.

## Hive Registry

The hive registry tracks all registered hives within a scope, mapping normalized names to their filesystem locations and metadata.

**Structure**: The `hives` dictionary within a scope serves as the authoritative registry:
- Keys: Normalized hive names (see Name Normalization section)
- Values: HiveConfig objects with display_name, path, and created_at fields

**Lookup Strategy**:
1. Primary: Load global config → match scope → check hives dictionary using normalized name
2. Fallback: Scan filesystem for `.hive/identity.json` markers if config lookup fails

**Identity Markers**: Each hive directory contains `.hive/identity.json` with:
```json
{
  "normalized_name": "back_end",
  "display_name": "Back End",
  "created_at": "2026-02-03T10:30:45.123456",
  "child_tiers": {
    "t1": ["Task", "Tasks"],
    "t2": ["Subtask", "Subtasks"]
  },
  "status_values": ["pupa", "worker", "finished"]
}
```

The `child_tiers` and `status_values` keys in identity.json are the authoritative source for hive-level overrides of these settings. Absent keys mean the hive inherits from scope/global. See the Child Tiers Configuration and Status Values Configuration sections for resolution semantics.

**Operations**:
- [`colonize_hive`](#scope-parameter-semantics) registers a hive and creates its identity marker. It updates only the target scope, preserving its named queries and leaving inherited hives in their own scopes.
- `abandon_hive(name, scope=None)`: Remove from all matching scopes' hive registries, or only from the scope named by `scope`, leave filesystem intact. A modified scope left fully empty is deleted. See abandon_hive Multi-Scope Behavior below.
- `rename_hive(old_name, new_name)`: Update scope registry and identity marker. Ticket IDs are globally unique and NOT rewritten during rename. When the hive exists in exactly one matching scope (the "owning scope"), the operation targets that scope automatically. Error types: `config_conflict` (hive exists in multiple overlapping scopes — use `abandon_hive` to resolve), `hive_not_found` (hive is not visible to the current repo).
- `sanitize_hive(name)`: Validate and auto-fix malformed tickets in a hive. When the hive exists in exactly one matching scope (the owning scope), the operation targets that scope automatically. Error types: `config_conflict` (hive exists in multiple overlapping scopes — use `abandon_hive` to resolve), `hive_not_found` (hive is not visible to the current repo).

The **owning scope** is the single scope that defines a hive when no conflict exists. In a multi-scope environment, if only one matching scope contains the hive, that scope is the owning scope and operations proceed without ambiguity.

**Functions**:
- `get_scope_key_for_hive(normalized_hive_name: str, global_config: dict, repo_root: Path) -> list[str]`: Returns all matching scope keys that contain the given hive, filtered to scopes that match repo_root.

## Name Normalization

Hive names are normalized to ensure consistent identification across the system while preserving user-friendly display names.

**Normalization Rules** (`normalize_hive_name()` in `src/id_utils.py`):
1. Convert to lowercase
2. Replace spaces and hyphens with underscores
3. Remove all special characters (keep only letters, numbers, underscores)
4. Ensure name starts with letter or underscore (prefix with underscore if starts with digit)

**Examples**:
- "Back End" → "back_end"
- "front-end" → "front_end"
- "Multi Word Name" → "multi_word_name"
- "2024-project" → "_2024_project"

**Collision prevention**. `colonize_hive_core` checks the normalized name against overlapping scopes before creating the `.hive` marker. Path validation may already have created missing parent directories. See [scope parameter semantics](#scope-parameter-semantics) for retries and errors.

`HiveConfig.display_name` preserves the original name for display and reports.

## Config API

The config module provides a type-safe dataclass API for all config operations.

**Global Config (low-level)**:
- `load_global_config() -> dict`: Read the validated logical head, including committed changes not yet published to `config.json`, and strip the internal `config_revision` stamp. With no publication or claims, returns the default empty config. Unloadable files raise `ConfigLoadError` (see [Unloadable Config File](#unloadable-config-file)). Reads also help publish pending commits.
- `update_global_config(mutate) -> ConfigUpdateResult`: Apply a callback to a private copy of fresh state and commit its changes. Put config-dependent validation inside the callback, since contention can cause it to run again. See [Atomic Write Strategy](#atomic-write-strategy).
- `ConfigUpdateResult`: Holds the callback's `value`, resulting unstamped `config`, new `revision` (None for no-op or in-memory updates), and optional publication `warning`. Its `response()` adds the warning to a CLI/MCP result's `warnings` list.
- `save_global_config(global_config: dict) -> ConfigUpdateResult`: Deliberate full replacement for tests/tooling, committed through the transaction protocol. It checks the replacement for duplicate canonical scopes even when replacing invalid state. Production commands use mutations because retrying a stale replacement would discard unrelated changes.

**Read cache**: `load_global_config()` captures data, selected-path file signature and logical revision in one immutable cache entry, so concurrent invalidation cannot mix their provenance. The signature uses the [racy-timestamp guard](caching.md#freshness-check): files modified within the last 3 seconds are re-read. Before every cached return, the loader also checks the permanent successor claim; an unchanged `config.json` alone does not establish freshness. A pending head is returned and publication is attempted; after a helping attempt, the cache remains untrusted so the next read retries discovery/publication. Commits, selected-path changes through `set_config_path()`, and `set_test_config_override()` clear the global cache.

Each hive's `.hive/identity.json` keeps its existing signature-based cache, keyed by hive path. `write_identity()` (`src/mcp_hive_ops.py`) invalidates that hive's entries by resolved path.

**Scoped Config (high-level)**:
- `load_bees_config() -> BeesConfig | None`: Load config for current repo_root from context
- `save_bees_config(config: BeesConfig, scope_pattern: str) -> ConfigUpdateResult`: Tooling replacement of the modeled fields in an existing scope, through a transaction. Unmodeled keys (named `queries`, `schema_version`, unknown keys) are kept from fresh state. Production commands mutate fresh scope data instead. `config` must hold that scope's own data, never the merged view `load_bees_config()` returns, which would copy other scopes' hives into this one.
- `parse_scope_to_bees_config(scope_data: dict) -> BeesConfig`: Parse a scope dict into BeesConfig
- `serialize_bees_config_to_scope(config: BeesConfig, existing_scope: dict | None = None) -> dict`: Serialize BeesConfig to scope dict. `BeesConfig` models only `hives`, `child_tiers` and `status_values`. With `existing_scope` (the scope's current dict) the result starts from it, so every other key survives; the three modeled keys always come from `config`, and `child_tiers` and `status_values` are dropped when None.

**Context Management**: `repo_root` flows through Python's `contextvars.ContextVar` (see `src/repo_context.py`), eliminating the need to thread it through function parameters. MCP entry points set the context via `repo_root_context(resolved_root)`.

## Unloadable Config File

A config file that exists but cannot be loaded is an error, never an empty config; a failed transaction load commits nothing.

**What counts**: `load_global_config()` raises `ConfigLoadError` (a `ValueError` subclass with a `path` attribute) when the publication has malformed JSON (an empty file included), when its top-level value is not a JSON object, or when it cannot be read: invalid UTF-8, a directory at the path, or any other OS error, such as `~/.bees` not being readable. An unreadable or invalid selected head claim also fails the load. The message names the file and the problem; for a parse error or a wrong top-level type it also says bees will not overwrite the file. With no committed claims, a missing file, a missing `~/.bees` directory, or `~/.bees` being a regular file returns the default empty config. Pending claims remain authoritative even if the publication is missing. The first changing transaction creates the publication. Invalid global settings such as a non-boolean `delete_with_dependencies` raise a plain `ValueError`.

[Duplicate canonical scopes](#specificity) raise `ConfigLoadError` even in valid JSON. Bees checks all scope keys on load, including cache hits and test overrides. It checks both the input and proposed result of each ordinary mutation. The error’s `path` identifies the selected file or the in-memory source (`<test-config>`, `<cached-config>`, `<config-dictionary>` or `<proposed-config>`). For `<proposed-config>`, bees rejects the change before saving and leaves the saved config unchanged.

**Failed-load boundary**: A failed transaction load commits none of the attempted config mutation and does not replace malformed config content. An initially unloadable config prevents `colonize_hive` from creating its marker. Colonize loads again inside the fresh registration transaction, however, and that later load can fail after the marker was written. Markers and other external files are outside the config transaction; a config error does not establish that no earlier filesystem effects occurred. Malformed content needs manual repair. Separately, a successful load can help publish an existing valid commit.

**Recovery**: A failed file or cache load clears the read cache. Once the file is fixed, the next call loads it without a server restart. For `<test-config>`, correct the supplied JSON or file and invoke bees again.

**Result shape**: `config_load_error_result()` builds the structured error `{"status": "error", "error_type": "config_load_error", "message": ..., "path": ...}`. Each entry point reports it its own way:

| Entry point | Behavior |
|---|---|
| CLI subcommands other than `serve` and `sting` | `main()` prints the error JSON to stdout and exits 1 |
| `bees serve --http` | A `ConfigLoadError` at startup produces JSON on stdout and exit 1. The initial global and scoped load handlers also name the log on stderr. The extra port lookup without `--port` omits that line. See [startup diagnostics](mcp_server.md#startup-diagnostics) for plain `ValueError` and override input errors. |
| `bees serve --stdio` | Starts anyway; tool calls return the error until the file is fixed (see [mcp_server.md](mcp_server.md#available-mcp-tools)) |
| `check_for_config_conflicts()` and `check_schema_version()` | Return the error dict |
| Undertaker scheduler | `_fire` catches any `ValueError` from loading the config (a `ConfigLoadError`, or an invalid setting such as `"delete_with_dependencies": "yes"`), logs it and skips that run, so the scheduler thread keeps going; the next interval re-reads the file and resumes once it is fixed |
| `bees sting` (session hook) | Prints `bees sting: <message>` to stderr, prints nothing to stdout, and exits 1. Claude Code never shows stderr from a hook that exits 0, while exit 1 is a non-blocking hook error: the message is shown, session start still proceeds and nothing is injected into the session |
| Directory walks (`walk_hive()`, `find_nested_hive_root()`, `find_enclosing_hive_root()` and their callers, see [storage.md](storage.md)) | Propagate `ConfigLoadError` if a required config load fails; continuing with no registered hive roots could enter a nested hive. `walk_hive()` uses a supplied `global_config` without loading again. |

**Other config errors**: `config_load_error_result()` also preserves `ConfigWriteError` (`config_error`, precommit filesystem write failure), `ConfigConflictError` (`config_conflict`, exhausted retry budget) and `ConfigHardLinkError` (`config_hard_links_unsupported`). These have the same `status`, `error_type`, `message`, and `path` fields; CLI commands print the error JSON on stdout with exit 1 and empty stderr, and MCP tools return the dict as a normal result (`isError: false`). None commits the attempted mutation. `config_conflict` is also used for overlapping hive definitions; the message distinguishes that condition from transaction contention.

For `ConfigWriteError`, an `OSError` subclass, `path` names the selected config file (including a custom `--config` path), and `message` is `Cannot write <config path>: <OS error>`. The same four-field result applies to `colonize-hive` and `rename-hive`. Colonize's marker can remain after the failed config write; rename attempts to roll back a folder rename when its config transaction fails. Rename's separate in-callback path-race error remains `config_save_error`.

**Implementation**: Config error classes are defined in `src/config_transactions.py` and re-exported by `src/config.py`, which provides `config_load_error_result()` and `load_global_config()`.

## Reference Materials Resolution

The reference_materials system enables per-entry resolution of values from bee tickets. Each entry in the `reference_materials` list can specify its own named resolver; resolution happens automatically when tickets are read via `show_ticket`.

Resolver calls for a ticket may run concurrently, with at most eight calls at once and each call's own timeout starting when it gets a slot.

### Per-Entry Resolution

Resolution is driven by each entry's `resolver` key (defaults to `"file-path"` when absent):

```json
{
  "reference_materials": [
    {"value": "src/main.py"},
    {"value": "abc-guid-123", "resolver": "guid_resolver"}
  ]
}
```

**Resolver selection per entry**:
- No `resolver` key, `"file-path"`, or `"default"`: Use the built-in `file-path` resolver (file-path validation)
- `"github"`: Use the built-in GitHub resolver (fetches issue/PR data via `gh api`)
- `"bees"`: Use the built-in bees resolver (identity — returns value as-is)
- Named resolver (e.g., `"guid_resolver"`): Look up in the global `resolvers` registry and invoke as subprocess

There is no fallback chain at the scope or hive level for resolver selection. The resolver is chosen per entry, not per hive.

The hive's `allowed_resolvers` policy is checked before invoking any resolver or acquiring a concurrency slot. A missing `resolver` key, `"default"`, and `"file-path"` have the same identity for both write and read checks; stored entry fields are preserved. See [allowed_resolvers on HiveConfig](#allowed_resolvers-on-hiveconfig).

### Custom Resolver Interface

Custom resolvers are invoked through `asyncio.create_subprocess_exec`, with no shell, using two named arguments:

- `--repo-root {path}`: Absolute path to repository root
- `--value {value}`: The entry's `value` field, passed as one raw argument without shell quoting. Non-string values are JSON-encoded; null values return null without invoking the resolver.

**Output Requirements**:
- Must print valid JSON to stdout
- Exit code must be 0 for success
- Non-zero exit code treated as error

**Timeout Handling**:
- Configured per resolver in the global `resolvers` registry via the `timeout` field
- On POSIX, each custom resolver runs in its own session, and so its own process group. On timeout, bees sends SIGKILL to the whole group, so the resolver's child processes die with it.
- Where process groups are unavailable, only the resolver process is killed.
- After the kill, bees waits at most about 1 second for the pipes to reach EOF and the resolver to exit, then closes the pipes itself. A timed-out call therefore returns within about the timeout plus 1 second, even if a process outside the killed group still holds the pipes (a child that started its own session, or any child where process groups are unavailable). Such a process is not killed.
- The timeout surfaces as a `Resolver timed out after N seconds` error in that entry's `resolved` value. Other entries are unaffected.
- Cancelling the call (e.g. a cancelled request, or Ctrl-C) kills the resolver the same way, group included where available, with the same bounded cleanup. A resolver in its own session does not receive the terminal's Ctrl-C itself.

### Implementation

**Functions**:
- `_resolve_references(reference_materials, repo_root, *, allowed_resolvers=None, hive_name=None) -> list | None`: Resolve entries using a snapshot of the hive policy. Policy refusals and expected resolver failures stay in each entry's `resolved` value; unexpected exceptions cancel and await outstanding entries before propagating. Results keep input order.
- `resolve_file_path(value, repo_root) -> dict`: Built-in default resolver; validates file path existence.
- `_invoke_custom_resolver(command, value, repo_root, timeout) -> Any`: Invoke a named resolver script as a subprocess.

**Integration**: `show_ticket` in `src/mcp_ticket_ops.py` calls `_resolve_references()` for every bee ticket, whether or not `allowed_resolvers` is configured. Before creating entry tasks, it snapshots the policy from the same hive registration that supplied the ticket path, including for queen reads across scopes. The `reference_materials` field in the response contains the original entries augmented with a `resolved` key for each entry.

## Status Values Configuration

Status values configuration constrains which status strings are valid for tickets in a given hive. This enables project-specific status workflows while maintaining flexibility for different team needs.

### Configuration Levels

Status values can be configured at three levels:

**Global Level** (top-level in `~/.bees/config.json`):
```json
{
  "status_values": ["pupa", "larva", "worker", "finished"],
  "scopes": { ... }
}
```

**Scope Level** (within a scope in `~/.bees/config.json`):
```json
{
  "scopes": {
    "/path/to/repo": {
      "status_values": ["todo", "in_progress", "done"],
      "hives": { ... }
    }
  }
}
```

**Hive Level** (within `.hive/identity.json` in the hive directory):
```json
{
  "normalized_name": "normalized_name",
  "display_name": "Display Name",
  "created_at": "2026-02-03T10:30:45.123456",
  "status_values": ["open", "closed"]
}
```

Hive-level status_values are stored in `.hive/identity.json`, not in the config.json hive entry. The `colonize_hive` tool writes this value at creation time.

### Resolution Order

Status values are resolved using a 3-level fallback chain with a default:

1. **Hive level**: Read `status_values` from the hive's `.hive/identity.json`
2. **Scope level**: Check scope's `status_values`
3. **Global level**: Check top-level `status_values`
4. **Default**: Return `None` (freeform - any string accepted)

### Fallback Semantics

**Key absent from identity.json**: Fall through to next level in the chain
**null in identity.json**: Explicit override — stop inheritance and return `None` (freeform)
**Non-empty list in identity.json**: Stop fallback chain and use this exact configuration
**[] (empty list) at scope/global**: Fall through to next level (treated as absent)
**Non-empty list at scope/global**: Stop fallback chain and use this exact configuration

### No Merging

Each level completely replaces the status_values configuration — there is NO merging of status values between levels. When a level provides a non-empty status_values list, that exact configuration is used and the fallback chain stops.

### Validation Rules

**status_values**:
- Must be list of strings or null
- Empty list `[]` is treated as absent (falls through to next level)
- Global validation: `load_global_config()` checks global-level field
- Scope validation: `parse_scope_to_bees_config()` checks scope-level field
- Hive validation: Hive-level status_values are read from `.hive/identity.json` at resolution time

### Implementation

**Function**:
- `resolve_status_values_for_hive(normalized_hive, config) -> list[str] | None`: Resolve status_values using 3-level fallback. Returns None for freeform mode (any string accepted).

### Linter Integration

The linter validates ticket status fields against resolved status_values configuration:
- Calls `resolve_status_values_for_hive()` to get allowed values for each ticket's hive
- If resolved list is non-empty: Validates status is in the allowed list (error: `invalid_status`)
- If resolved list is None (freeform mode): Accepts any string value
- Type validation: status must always be a string regardless of configuration (error: `invalid_field_type`)

### set_status_values MCP Tool / set-status-values CLI

The `set_status_values` MCP tool (and `bees set-status-values` CLI command) writes or removes the `status_values` key at any of the three configuration levels without requiring manual edits to `~/.bees/config.json`.

**Parameters**:
- `scope` (required): `"global"`, `"repo_scope"`, or `"hive"`
- `hive` (CLI `--hive`): Required when `scope="hive"`; normalized before lookup
- `status_values` (CLI `--status-values`): List of allowed status strings to write (e.g., `["open", "worker", "finished"]`). Required unless `unset=True`. Empty list `[]` is treated identically to `unset=True`.
- `unset`: If True, remove `status_values` from the target level (idempotent)
- `repo_root` (MCP only, optional): The repo root to use when neither a live MCP root nor the same session's remembered root on timeout is available (see [Repository Root Resolution Strategy](mcp_server.md#repository-root-resolution-strategy)). With a client root, a nonempty value must name the same folder under that strategy's comparison rule; otherwise the adapter returns `repo_root_mismatch`, naming both folders in `client_root`, `repo_root` and the message, and writes nothing. This check precedes the queen write guard and applies to every scope, including `"global"`. A client without roots support must pass it for every scope. The CLI has no such flag and uses the repo root of the current directory.

**Scope targets**:
- `global`: Reads/writes the top-level `status_values` key in `~/.bees/config.json`
- `repo_scope`: Uses `find_matching_scope()` to locate the matching scope block; returns `no_matching_scope` if none matches
- `hive`: Normalizes the `hive` parameter and searches matching scopes' hive entries, using the most-specific definition (the owning scope for a routed queen write); returns `hive_not_found` if absent

**Write path**: Global and repo-scope writes use the same fresh mutation transaction as [set_types](#set_types-mcp-tool--set-types-cli). Hive-level writes use `write_identity()` to update the hive's `.hive/identity.json` and invalidate its identity cache.

**Input normalization**:
- **Empty list equals unset**: Passing `status_values=[]` is treated identically to `unset=True` — the `status_values` key is removed from the target level rather than written as an empty list
- **Deduplication**: Duplicate entries are silently removed, preserving first occurrence (e.g., `["open", "open", "done"]` → `["open", "done"]`)

**Validation order inside `_set_status_values`**. CLI and MCP load the config to check write access before calling the setter. Hive routing can load it again. Either check can return `config_load_error` before these steps.

1. Check the scope, required arguments and conflicting options.
2. Treat an empty list as unset, then validate and deduplicate any remaining values.
3. Load fresh state and apply the write.

**Error types**: `invalid_scope`, `missing_hive_name`, `hive_not_found`, `no_matching_scope`, `invalid_status_values`, `missing_status_values`, `conflicting_params`, `config_load_error`

**Examples**:

Global set:
```
bees set-status-values --scope=global --status-values '["pupa","worker","finished"]'
```

Hive set:
```
bees set-status-values --scope=hive --hive features --status-values '["pupa","worker"]'
```

Global unset:
```
bees set-status-values --scope=global --unset
```

**Implementation**: See `_set_status_values()` in `src/mcp_ticket_ops.py`.

### get_status_values MCP Tool / get-status-values CLI

The `get_status_values` MCP tool (and `bees get-status-values` CLI command) reads raw `status_values` from all three configuration levels independently, without inheritance resolution. This provides visibility into how status values are configured at each level before fallback is applied.

**Parameters**:
- `repo_root` (MCP only, optional): The repo root to look up, used when neither a live MCP root nor the same session's remembered root on timeout is available (see [Repository Root Resolution Strategy](mcp_server.md#repository-root-resolution-strategy)). The CLI takes no arguments and uses the repo root of the current directory.

**Return value**:
- `global`: The raw `status_values` from the top-level config (list of strings or null)
- `scope`: The raw `status_values` from the most-specific matching scope block (list of strings or null)
- `hives`: A dictionary mapping each normalized hive name to its raw `status_values` (list of strings or null per hive)

All values are raw/stored — not resolved through the fallback chain. Null indicates the key is absent or unset at that level. Every hive registered in any scope that matches the repo root appears in the `hives` dictionary, whether or not it has explicit status_values. When a hive name is registered in more than one matching scope, the most-specific scope's entry wins.

**Scope targets**:
- `find_all_matching_scopes()` supplies the hives from all matching scopes and the most specific scope for the raw `scope` value.

**Errors** include `no_matching_scope` when no pattern matches and `config_load_error` for [duplicate scope keys](#specificity).

**CLI examples**:

View status values at all levels:
```
bees get-status-values
```

**Implementation**: See `_get_status_values()` in `src/mcp_ticket_ops.py`.

## Named Queries Configuration

Named queries allow reusable query pipelines to be stored in config and executed by name. Queries are stored at two levels: global (top-level) and repo scope.

### Data Structure

The `queries` key is a dictionary mapping query name strings to query dicts. Each query dict has a `stages` key containing a list of stages (list of lists of strings) and, when the registered query had one, a `report` key containing the list of report field names, matching the output of `QueryParser.parse_and_validate()`.

**Global Level** (top-level in `~/.bees/config.json`):
```json
{
  "queries": {
    "open_bees": {"stages": [["type=bee", "status=open"]]},
    "bees_with_children": {"stages": [["type=bee"], ["children"]]},
    "pupa_titles": {"stages": [["type=bee", "status=pupa"]], "report": ["title", "ticket_status"]}
  },
  "scopes": { ... }
}
```

**Repo Scope Level** (within a scope):
```json
{
  "scopes": {
    "/path/to/repo": {
      "queries": {
        "open_tasks": {"stages": [["type=t1", "status=open"]]},
        "finished_epics": {"stages": [["type=t1", "status=finished"]]}
      },
      "hives": { ... }
    }
  }
}
```

### Resolution Order

The `resolve_named_query()` function determines which query to use:

1. **Repo scope**: Check the matched scope's `queries` dict
2. **Global level**: Check the top-level `queries` dict
3. **Out-of-scope detection**: If found in a different repo's scope, return `out_of_scope` (not accessible)
4. **Not found**: Query does not exist anywhere

Repo scope queries shadow global queries of the same name — if the same name exists at both levels, the repo scope version is used.

### Conflict Detection

Before saving a new query, `check_query_name_conflict()` prevents name collisions:

**For scope="repo"**: Checks the caller's own repo scope `queries` and the global `queries`. Other repo scopes are invisible (mutually inaccessible).

**For scope="global"**: Checks the global `queries` and every scope entry in the entire config. A global query cannot shadow or be shadowed by any existing query.

If a conflict is detected, the operation returns a `query_name_conflict` error with the conflict level and location.

### Validation

Queries are validated at registration time via `QueryParser.parse_and_validate()`. Only structurally valid query pipelines can be stored. The validated query is persisted as a dict with a `stages` key, plus a `report` key when present — `{"stages": [...], "report": [...]}`. The original YAML string is not retained.

### Implementation

**Functions**:
- `resolve_named_query(name, repo_root, global_config) -> dict`: Resolve a query name using 2-level fallback with out-of-scope detection. In `src/config.py`.
- `check_query_name_conflict(name, scope, repo_root, global_config) -> dict | None`: Check for name conflicts before saving. In `src/config.py`.
- `_add_named_query(name, query_yaml, scope, resolved_root) -> dict`: Register a new named query in config-backed storage. In `src/mcp_query_ops.py`.
- `_delete_named_query(name, resolved_root) -> dict`: Remove a named query from config-backed storage with empty-dict cleanup; searches global then repo scope. In `src/mcp_query_ops.py`.
- `_list_named_queries(resolved_root) -> dict`: List queries accessible from the current repo scope (matched repo-scoped queries + global queries). In `src/mcp_query_ops.py`.

## Named Resolver Registry

The named resolver registry stores resolver scripts by name in the top-level `resolvers` key of `~/.bees/config.json`. This is global — resolver names are shared across all scopes.

### Schema

```json
{
  "resolvers": {
    "guid_resolver": {
      "path": "/projects/myrepo/resolvers/guid_resolver.py",
      "timeout": 10,
      "convention": "Store the GUID from the .guid file in the reference_materials value field."
    },
    "path_resolver": {
      "path": "/projects/myrepo/resolvers/path_resolver.py"
    }
  }
}
```

Each resolver entry:
- `path` (required): Absolute path to the resolver script.
- `timeout` (optional): Execution timeout in seconds. Must be positive.
- `convention` (optional): Free-text description of what to store in the `reference_materials` value field. Auto-extracted from the script's `## RESOLVER CONVENTION` docstring block when registering.

The names `"file-path"`, `"github"`, `"bees"`, and `"default"` are reserved for built-in resolvers and cannot be registered or overwritten. (`"default"` is a backward-compatible alias for `"file-path"`.)

### Commands

- `bees set-resolver --name <name> --path <path> [--timeout <s>]` — Register or update a resolver.
- `bees set-resolver --name <name> --unset` — Remove a resolver. Fails if any hive's `allowed_resolvers` still references the name.
- `bees get-resolvers` — List all registered resolvers plus the three built-in entries (`file-path`, `github`, `bees`).

### Built-in Resolvers

`get-resolvers` always returns the built-in entries with `built_in: true` and `path: null`. They cannot be overwritten via `set-resolver`.

- **`file-path`** (also aliased as `"default"`): Used when no `resolver` key is specified in a `reference_materials` entry. Accepts a string file path (absolute or relative), resolves relative paths against `repo_root`, and checks for existence.
- **`github`**: Resolves GitHub issue and pull request URLs. Invokes `gh api` to fetch issue/PR data and returns `{"issue": ..., "comments": ...}`. Requires the `gh` CLI on PATH.
- **`bees`**: Identity resolver for Bee ticket IDs. Returns the value as-is.

### allowed_resolvers on HiveConfig

`allowed_resolvers` on a hive entry restricts which resolver names may be used for that hive. Each name must exist in the registry or be one of the built-in names (`"file-path"`, `"github"`, `"bees"`, or `"default"`). Validated at colonize time — unknown names return `unknown_resolver`.

Create/update reject supplied entries whose resolver is excluded with `resolver_not_allowed`, before writing. On every `show_ticket` read, excluded stored entries get `status: error`, their original value as `raw_value`, and an `error` naming the resolver and hive in their `resolved` value. Their resolvers are not called; other entries still resolve and the call succeeds (CLI exit 0). This also applies after cloning, `move-bee`, hand edits or a tightened allowlist.

An absent or null allowlist is unrestricted; `[]` denies all resolvers, including built-ins. A missing entry `resolver` key, `"default"`, and `"file-path"` count as one name on write and read. Allowlist members use that same identity, so either `["default"]` or `["file-path"]` permits all three forms.

```json
{
  "scopes": {
    "/path/to/repo": {
      "hives": {
        "my_hive": {
          "path": "/path/to/repo/.bees/hives/my_hive",
          "display_name": "My Hive",
          "created_at": "2026-01-01T00:00:00",
          "allowed_resolvers": ["guid_resolver", "file-path"]
        }
      }
    }
  }
}
```

Set via `colonize-hive --allowed-resolvers '["guid_resolver","file-path"]'`.

### Implementation

- `ResolverEntry` dataclass in `src/config.py`
- `load_resolver_registry()` in `src/config.py`; production resolver changes use `update_global_config()`. `save_resolver_registry()` remains a deliberate whole-registry replacement for tests/tooling and returns `ConfigUpdateResult`.
- `_set_resolver()` / `_get_resolvers()` in `src/mcp_resolver_ops.py`

### Config Migration: `default` → `file-path`

When bees upgrades a config that was written before the `file-path` rename, it migrates any `"default"` references in the resolver registry and `allowed_resolvers` lists to `"file-path"`. This migration is applied by the v2→v3 schema upgrade, which runs when `update-config` is invoked. No manual action is required.

## Hive Colonization

The `colonize_hive` MCP tool creates and registers new hives with optional per-hive child_tiers configuration.

### colonize_hive Parameters

**Required Parameters**:
- `name`: Display name for the hive (e.g., "Back End", "Frontend")
- `path`: Absolute path to the directory where the hive should be created

**Optional Parameters**:
- `child_tiers`: Per-hive child tiers configuration (dict or None)
- `scope`: Scope pattern under which to register the hive (str or None)
- `description`: Short description of the hive's purpose (str or None). When given, it is stored in the hive's `.hive/identity.json` and its config.json entry, and returned by `colonize_hive` and `list_hives`.
- `allowed_resolvers`: List of resolver names permitted for this hive (list of strings or None). Each name must exist in the global resolver registry or be one of the built-in names (`"file-path"`, `"github"`, `"bees"`, or `"default"`). Returns `unknown_resolver` error if any name is unregistered.
- `repo_root` (MCP only, str or None): The repo root to use when neither a live MCP root nor the same session's remembered root on timeout is available (see [Repository Root Resolution Strategy](mcp_server.md#repository-root-resolution-strategy)), or when reading the roots fails with an unexpected error. With a client root, a nonempty value naming a different folder returns `repo_root_mismatch`, naming both folders and writing nothing. This returned error is checked outside the root-resolution `try`/`except`, before the hive-path fallback and the queen write guard, so a hive path inside or outside the client root cannot bypass it. Otherwise the tool keeps the resolved root only when the hive path lies inside it, because `validate_hive_path()` rejects a hive outside the repo root. It uses the hive path itself as the repo root instead when the hive path lies outside the resolved root, or when neither the roots protocol nor `repo_root` gives a root. So a client without roots support may leave `repo_root` out. Without an MCP context, as in direct Python calls, the tool uses `repo_root` if given, else the hive path (see the `colonize_hive` adapter in `src/mcp_server.py`). The CLI has no such flag and uses the repo root of the current directory.

### scope Parameter Semantics

By default, `colonize_hive` targets the exact repo root even when a wildcard matches. An explicit `scope` selects an exact path or a shared wildcard pattern. Only terminal `/*` and `/**` wildcards are valid.

Before registration and on every transaction retry, `resolve_scope_key()` looks for the [equivalent stored key](#canonical-forms). For example, if `/projects/myrepo` exists, passing `/projects/myrepo/` adds the hive to that same block. Bees checks the normalized hive name against the selected scope and all overlapping scopes.

**Error types**:
- `config_load_error` for duplicate canonical scope keys in the config
- `invalid_scope_pattern`: The scope string contains wildcards in invalid positions (mid-path or without a leading `/`)
- `duplicate_hive_name`: The normalized hive name already exists in the exact same scope pattern
- `cross_scope_hive_conflict`: The normalized hive name already exists in an overlapping (but not identical) scope, which would make the hive inaccessible or ambiguous for repos that match both scopes

### child_tiers Parameter Semantics

The `child_tiers` parameter supports three semantic states that control how the hive resolves its tier configuration:

**1. `None` (default, parameter omitted)**:
- Hive does NOT store a child_tiers key in identity.json
- Enables fallback chain: hive → scope → global → default
- Hive inherits tier configuration from parent scope or global level
- Use when hive should follow standard project tier configuration

**2. `{}` (empty dictionary)**:
- Hive stores `"child_tiers": {}` in identity.json (empty dict persisted)
- Stops fallback chain immediately
- Hive operates in bees-only mode (no child tiers allowed)
- Use for project hub hives that only track top-level bees

**3. Populated dictionary (e.g., `{"t1": ["Task", "Tasks"]}`)**:
- Hive stores exact tier configuration in identity.json
- Stops fallback chain immediately
- Hive uses its own custom tier hierarchy
- Use when hive needs different tier structure than project default

### Validation

When `child_tiers` is provided (not None), validation occurs at Step 4.5 in `colonize_hive_core()`:
- Calls `_parse_child_tiers_data()` to validate structure
- Validates tier keys follow pattern `t[0-9]+` (t1, t2, t3, etc.)
- Validates no gaps in tier sequence (t1, t2 valid; t1, t3 invalid)
- Validates friendly names are 2-element arrays `[singular, plural]`
- Returns error if validation fails

### Storage

**Config Storage** (`~/.bees/config.json`):
```json
{
  "scopes": {
    "/path/to/repo": {
      "hives": {
        "backend": {
          "path": "/path/to/repo/tickets/backend",
          "display_name": "Back End",
          "created_at": "2026-02-16T12:00:00"
        },
        "hub": {
          "path": "/path/to/repo/tickets/hub",
          "display_name": "Project Hub",
          "created_at": "2026-02-16T12:00:00"
        },
        "frontend": {
          "path": "/path/to/repo/tickets/frontend",
          "display_name": "Frontend",
          "created_at": "2026-02-16T12:00:00"
        }
      }
    }
  }
}
```

Hive entries in config.json store path, display name, and metadata. Hive-level `child_tiers` and `status_values` are stored in each hive's `.hive/identity.json` file (see Identity Markers in the Hive Registry section).

**Identity Storage** (`.hive/identity.json` within each hive directory):

In this example:
- `backend` hive has custom tiers (t1, t2) in its identity.json → Uses own configuration
- `hub` hive has `"child_tiers": {}` in its identity.json → Bees-only mode
- `frontend` hive has no `child_tiers` key in its identity.json → Inherits from scope/global

**Note**: The `.hive/identity.json` marker stores `child_tiers` and `status_values` as the authoritative source for hive-level overrides. The runtime resolution functions read from identity.json at the hive level, not from config.json hive entries.

### Usage Examples

**Default behavior (inherit from scope/global)**:
```python
colonize_hive("Frontend", "/path/to/repo/tickets/frontend")
# child_tiers omitted → inherits from scope/global config
```

**Bees-only hive (project hub)**:
```python
colonize_hive(
    "Project Hub",
    "/path/to/repo/tickets/hub",
    child_tiers={}
)
# Empty dict → bees-only mode, no child tiers allowed
```

**Custom hive-specific tiers**:
```python
colonize_hive(
    "Backend",
    "/path/to/repo/tickets/backend",
    child_tiers={
        "t1": ["Task", "Tasks"],
        "t2": ["Subtask", "Subtasks"]
    }
)
# Custom tiers → hive uses own tier configuration
```

### Integration with Tier Resolution

The `child_tiers` parameter integrates with the 3-level fallback chain described in the "Child Tiers Configuration" section:

1. If hive has `child_tiers` key in identity.json (empty or populated), use that value
2. If hive has no `child_tiers` key in identity.json, fall back to scope level
3. If scope has no `child_tiers`, fall back to global level
4. If global has no `child_tiers`, default to `{}` (bees-only)

The distinction between "key absent" and "key present with empty dict" ({}) in identity.json is critical for correct fallback behavior.

### Implementation

**Functions**:
- `colonize_hive_core(name, path, child_tiers, ctx)`: Core implementation in `src/mcp_hive_ops.py`
- `_colonize_hive(name, path, child_tiers, ctx)`: MCP tool wrapper
- `_parse_child_tiers_data(data)`: Validation function in `src/config.py`

## Atomic Write Strategy

Config mutations use permanent revision claims and optimistic retry without file locks. Concurrent commands using this protocol behave as if run one at a time: changes to different scopes or keys survive, and for the same key the later commit wins. This covers config changes, including registry, settings, queries, migration hops and internal path repairs; it does not make hive markers or ticket files part of the config transaction.

### Commit and Publication

1. Discover the newest committed state, then run the mutation and its config-dependent validation on a private copy. An unchanged result needs no new claim; a no-op on a pending head still helps publish it.
2. Write the candidate as complete JSON to a tempfile in `<config>.revisions/` and fsync it. Its `config_revision` stamp carries `n`, the SHA-256 of canonical JSON (sorted keys, compact separators, excluding the stamp), and `last_adopted` (see below). Loaders strip this stamp before returning data.
3. Hard-link the tempfile to `<config>.revisions/<n>`. This atomic create-if-absent is the irrevocable commit point. `EEXIST` means another writer committed first: discard the candidate and rerun the mutation against fresh state. Validation can now fail, as it would if the commands ran in sequence. There are at most 50 mutation attempts, with jittered backoff of 1–50 ms; exhaustion raises `config_conflict` before this mutation commits. Head discovery also has a 50-attempt identity-revalidation bound.
4. Publish the head through a fsynced tempfile beside the selected config and `os.replace()`. Publication is a complete-JSON view of committed state, not the commit itself. Rediscover head and repair any regressed publication, up to eight rounds; stop once the publication reaches the discovered head or a foreign write is observed. All revision and temporary paths derive from the selected config path, including `--config`.

Before commit, validation or filesystem write failures abort the mutation. OS errors creating `<config>.revisions/` or creating, writing or fsyncing the revision tempfile raise `ConfigWriteError` (`config_error`). A failed `os.link()` does the same unless it reports `EEXIST` (retry on fresh state) or `EPERM`, `ENOTSUP`, `ENOSYS` or `EXDEV` (`config_hard_links_unsupported`, with no unprotected fallback). These failures commit none of the attempted config mutation.

After commit, publication failures or an exhausted publication budget return success with a `warnings` list and log the warning. The claim remains committed, so callers must not roll it back. Protocol readers return committed state and help publish it, including on later reads after a failed helping attempt.

### Permanent Claims and Recovery

Claim names are never removed. Readers start at a valid publication's revision and probe successive claim names until one is absent; without a valid stamp, discovery starts from the highest listed claim. Thus even a warm cache must check for a successor before returning. A writer killed after linking cannot block others or lose its commit: a later reader or writer discovers it. A slow publisher repairs its own regression through the bounded verification loop; if it dies, readers use claims and help repair publication. Tempfiles may remain after a killed process.

To limit retained payload bytes, claims more than 16 revisions below the newest are replaced atomically with tiny tombstones. Their names remain permanent, and a reader that opens a tombstone follows successors. Tombstoning is best effort; failure does not fail the command. One small file per committed write remains, so file count grows with config writes. Do not delete revision names to reclaim space: successor discovery depends on the unbroken chain.

### Foreign Writes and Limits

A publication with a missing or content-mismatched stamp is a foreign full-file write, such as a hand edit or older bees write. It becomes the latest full state; the next changing transaction adopts it. The stamp's inherited `last_adopted` records its SHA-256, size, inode and nanosecond mtime, so the same foreign publication is not adopted again over newer claims after old payloads become tombstones. Discovery reads content and identity through one file descriptor and rechecks the publication's identity after probing claims; if it changed, discovery restarts.

Writers outside the protocol racing with protocol writers can still overwrite changes. Every process sharing a config must use the fixed protocol for the concurrency guarantee. After an unconfirmed-publication warning, even a sequential older reader can see stale data and an older writer can discard committed changes; let a protocol reader repair publication before using legacy tools. Filesystems without hard links are unsupported for writes. Power-loss durability and Windows/network-filesystem behavior beyond the tested POSIX primitives are not established.

To restore a stamped backup as a new full state, remove its top-level `config_revision` first. An unchanged stamped restore is indistinguishable from a delayed publication and newer claims take precedence.

**Implementation**: `update_global_config()` in `src/config.py`; discovery, hard-link commits, publication and tombstoning in `src/config_transactions.py`.

## Test Mode (--test-config)

The `--test-config` flag activates an in-memory config mode for isolated testing. When active, `~/.bees/config.json` is never read from or written to for the lifetime of the process.

### Accepted Value Forms

The flag accepts three value forms:

- **Bare flag or no value**: Produces an empty in-memory config — `{"schema_version": "4.0", "scopes": {}}`
- **Value starting with `{`**: Parsed as inline JSON
- **Any other value**: Treated as a file path; the file is read and parsed as JSON

### Schema Validation

After resolving the config dict from whichever form is provided, the dict is validated (must contain `schema_version` and `scopes` keys at minimum) before dispatch or server startup. Files are decoded as UTF-8. Resolution failures exit before any command runs or global config is read or written. Bees checks [scope key uniqueness](#specificity) when it loads the override. HTTP loads it at startup, while stdio loads it on demand.

Outside `serve`, failures print one JSON object on stdout with only `status: error`, `error_type` and `message`, and leave stderr empty. Malformed inline JSON is `usage_error` (exit 2). Missing or unreadable files, invalid UTF-8, invalid JSON in files (including empty files), and values missing the required object keys are `invalid_argument` (exit 1). Messages name `--test-config`, the reason and, for file errors, the path, without echoing file contents. The `--config`/`--test-config` usage error takes precedence over resolution.

Under `serve --stdio` and `serve --http`, resolution failures print one line on stderr, leave stdout empty and exit 1, without a traceback.

### In-Memory Behavior

The resolved config dict is installed into `_GLOBAL_CONFIG_OVERRIDE`. For the remainder of the process lifetime:

- `load_global_config()` returns `_GLOBAL_CONFIG_OVERRIDE` directly, skipping disk I/O and the read cache
- `update_global_config()` runs the callback on a private copy under `_TEST_CONFIG_LOCK` and installs it into the override only on success; a failing callback leaves the override unchanged. Tooling save wrappers use this same path.

All config mutations (hive registration, named query additions, etc.) are applied to the in-memory dict only. Transactions return before config stat, revision-directory creation, hard linking or publication. Setting or clearing the override clears global cache state.

### Ephemeral State

Config state is discarded on process exit. Nothing is written to `~/.bees/config.json` on shutdown. Each server invocation with `--test-config` starts from the provided initial config.

### Mutual Exclusion with --config

`--test-config` and `--config` cannot be used together. Outside `serve`, providing both flags returns JSON on stdout with status `error`, error type `usage_error`, message "Error: --config and --test-config are mutually exclusive.", exit 2 and empty stderr, before loading either config or dispatching the command. `serve` retains its separate handling: that message on stderr and exit 1.

### Thread Safety

`_TEST_CONFIG_LOCK` (a process-local `threading.Lock`) protects override lookup and mutation installation from the undertaker daemon thread and the async event loop. Disk transactions run outside it and use no file locks.

Config-write callbacks and the helpers they call must use only the config passed to them and must not reload the global config or call config-write or override APIs while the override lock is held.

### Scope

`--test-config` applies to `bees serve` and all non-serve CLI subcommands. Ticket file reads and writes are unaffected — only the global config layer is redirected to memory.

**Implementation**: See `_GLOBAL_CONFIG_OVERRIDE`, `_TEST_CONFIG_LOCK`, and `set_test_config_override()` in `src/config.py`.

## Hive Scope Inheritance

When multiple scope patterns in the global config match a repository root, bees collects hives from all of them. This produces a merged union of hives visible to the repo — the hive scope inheritance model.

### Multi-Scope Hive Collection

Bees merges hives from matching scopes in order of increasing specificity. For operations that allow duplicate hive names, such as `get_types` and `get_status_values`, the more specific definition takes precedence. `list_hives` checks for hive name conflicts before listing hives.

### Hive Name Conflict Rule

A conflict exists when two overlapping scopes that both match the current repo root define a hive with the same normalized name. Because both scopes contribute hives to the merged view, the system cannot safely determine which definition to use. The function `detect_hive_conflicts()` in `src/config.py` scans all matching scopes and returns a `ConflictRecord` for every conflicting (hive name, scope A, scope B) pair. Conflicts in scopes that do not match the current repo root are invisible and have no effect.

### Degraded State

When one or more hive name conflicts exist, the system enters degraded state. In degraded state, all hive-dependent operations are blocked and return an error with `error_type: config_conflict`. The error message enumerates each conflict, listing the hive name and the two scope patterns involved.

**Blocked operations** (return `config_conflict` error in degraded state):

- Ticket operations: `create_ticket`, `show_ticket`
- Hive management: `list_hives`, `rename_hive`, `sanitize_hive`
- Movement and indexing: `move_bee`, `generate_index`
- Query operations: `add_named_query`, `delete_named_query`, `list_named_queries`, `execute_named_query`, `execute_freeform_query`

**Not blocked** (continue to work in degraded state):

- `abandon_hive` and `colonize_hive` — these are the primary tools for resolving conflicts
- `update_ticket`, `delete_ticket`, `clone_bee` — ticket mutations that do not require hive registry resolution
- `set_types`, `set_status_values`, `get_types`, `get_status_values` — config-only operations that do not depend on the hive registry
- `health_check`

The conflict guard is implemented by `check_for_config_conflicts()` in `src/config.py`, which each blocked operation calls before executing any business logic.

### Resolving Conflicts

The primary resolution mechanism is `abandon_hive`. Because it is not blocked in degraded state, an operator can call it on the conflicting hive name to remove the duplicate definition. When `abandon_hive` removes a hive that exists in multiple matching scopes, it removes the hive from all of them in a single config save, resolving the conflict atomically.

Alternatively, `colonize_hive` can be used to re-register a hive under a different scope or with a different name, depending on the operator's intent.

When re-registering, omitted name, child tiers, status values, description and allowed resolvers default from `.hive/identity.json`. Explicit values take precedence. Description and allowed resolvers are retained in both the rewritten marker and registration. Explicit null removes the allowlist from both, making the hive unrestricted; MCP description null likewise removes the description. CLI `--description ""` clears the text. An empty resolver list denies every resolver. A marker without an allowlist stays unrestricted.

After the conflict is resolved, subsequent operations resume normal behavior.

### The scope Field in list_hives Output

Each hive entry returned by `list_hives` includes a `scope` field — the scope pattern string that owns the hive definition. This makes it possible to identify which scope contributed each hive when multiple scopes match the repo root. The field is always present on every hive entry.

### abandon_hive Multi-Scope Behavior

The `abandon_hive` tool removes a hive from the config registry across all matching scopes in a single operation. Its success response includes two fields that reflect this multi-scope behavior:

- `scopes_modified` (int): The count of scope patterns from which the hive was removed. A value of 1 means the hive existed in a single scope; a value of 2 or more indicates the hive was defined in multiple overlapping scopes (the conflict scenario).
- `scopes` (list of strings) contains the actual stored keys from which bees removed the hive.

Inside one `update_global_config()` mutation, the tool uses `get_scope_key_for_hive()` to find all matching scopes in fresh state, removes the hive from each, and drops any scope left empty. A retry repeats selection and validation against the new head.

**Scope selector**: with the optional `scope` parameter (CLI `--scope PATTERN`), the tool skips scope matching and modifies only the config key equal to `scope`. The match is a plain string comparison with no normalization, glob matching, or repo root resolution, so it reaches a scope whose folder no longer exists. Bees never checks the filesystem for this. The success response then has `scopes_modified: 1` and `scopes: [scope]`. `scope` picks only the target scope: the caller's repo root is still resolved as for any tool (over MCP: Roots, else `repo_root`; the CLI and in-process calls without an MCP context use cwd) and the queen write guard checks it, with or without `scope`, so an MCP client without Roots still passes `repo_root`.

**Empty scope removal**: after the pop, each modified scope whose dict has no hives and no other keys (`child_tiers`, `status_values`, `queries`, or anything else) is deleted from `scopes` in the same save. A leftover empty scope would otherwise stay the most specific match for its path and hide a broader scope's settings (see `get_scoped_config()`). A scope that still holds another hive or any other key stays.

**Error types**:
- `hive_not_found` — without `scope`, the normalized hive name does not exist in any scope matching the current repo root; with `scope`, it is not in that scope's `hives` (the message names the hive and scope, without the unmatched-directory text).
- `scope_not_found` — copy the key exactly from `scopes` in the selected config. `/foo` and `/foo/` are equivalent for [colonization](#scope-parameter-semantics), but only the stored spelling selects the scope for removal.

Neither error commits an abandonment mutation. Loading config can still help publish previously committed state.

**Implementation**: See `_abandon_hive()` in `src/mcp_hive_ops.py`.

### Directories No Scope Matches

A non-queen repo root that no scope matches sees no hives. [Queen repos](#queen-repos-configuration) can list and read across scopes without a local match; write queens route writes as described in [Write Target Resolution](#write-target-resolution). `hive_not_found_error()` in `src/config.py` builds the `hive_not_found` results a command returns when the hive it names is missing from the config it can see (create, update, append, delete, move, undertaker with visible hives, clone's destination hive, named-hive `generate_index`, abandon without `scope`, and rename or sanitize through `resolve_owning_scope()`). `create_ticket` checks the hive before validating the ticket type, so an unknown hive is reported as `hive_not_found` for any type. When `no_matching_scope_message()` finds no scope matching the repo root, it appends a line that names that directory, says no scope in the config bees selected (the `--config` path or the expanded default path) matches it, or names "the supplied test config" in `--test-config` mode, and suggests registering a scope for it or a wildcard scope over its parent. Callers pass the resolved repo root (the CLI's current repo root, the MCP adapter's resolved root), so the directory is always named. Without a named hive, `generate_index` returns that message as `no_matching_scope` when no scope matches (including no config file); a matched scope with no hives succeeds without writing. `list_hives`, `show_ticket` (when a valid-format ID was looked up), `execute_freeform_query`, `execute_named_query`, the undertaker (`hive_not_found`) and clone's source lookup (`bee_not_found`) use `no_hives_visible_message()` when no hives are visible, so the scope explanation appears once: `"No hives configured"` only when the config holds no hives at all, else the unmatched-scope text, or a note that the matching scopes hold no hives. Bees never inspects the directory itself (no git or worktree detection); the message depends only on scope matching. Read results render the message from the same loaded config snapshot used by `build_read_hive_collection()` to select the searched hives, without diagnostic-only reloads. Query callers pass that rendered message to `PipelineEvaluator`; explicit-collection diagnostics never load config or look up repo context and use the plain warning when no message was supplied. Implicit evaluators select and describe hives from one loaded snapshot; primary config validation errors still fail normally.
