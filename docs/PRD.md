# Bees Ticket Management System — Product Requirements Document

**Version**: 1.0
**Date**: 2026-03-02
**Source Version**: v0.1.3
**Purpose**: Definitive specification for rebuilding the system from scratch. Every feature, behavior, data format, error type, and edge case is documented here. A reimplementation that passes the integration test suite (b.qi9) is considered functionally equivalent.

---

## Table of Contents

1. [System Overview](#1-system-overview)
2. [Core Concepts](#2-core-concepts)
3. [Ticket Data Model](#3-ticket-data-model)
4. [Ticket ID System](#4-ticket-id-system)
5. [File Format](#5-file-format)
6. [Configuration System](#6-configuration-system)
7. [Hive Management](#7-hive-management)
8. [Ticket CRUD Operations](#8-ticket-crud-operations)
9. [Relationship Management](#9-relationship-management)
10. [Tier System](#10-tier-system)
11. [Status Values System](#11-status-values-system)
12. [Query System](#12-query-system)
13. [Named Queries](#13-named-queries)
14. [Reference Materials System](#14-reference-materials-system)
15. [Index Generation](#15-index-generation)
16. [Undertaker (Archival)](#16-undertaker-archival)
17. [Move Bee](#17-move-bee)
18. [Clone Bee](#18-clone-bee)
19. [Linter / Sanitizer](#19-linter--sanitizer)
20. [Filesystem Watcher](#20-filesystem-watcher)
21. [Caching](#21-caching)
22. [CLI Interface](#22-cli-interface)
23. [MCP Server](#23-mcp-server)
24. [Sting / Hook System](#24-sting--hook-system)
25. [Error Type Reference](#25-error-type-reference)
26. [Integration Test Acceptance Criteria](#26-integration-test-acceptance-criteria)

---

## 1. System Overview

Bees is a **file-based ticket management system** designed for LLM-assisted development workflows. There is no database — all state lives on disk as Markdown files with YAML frontmatter. The system exposes all functionality through two interfaces:

- **CLI**: JSON output to stdout, exit codes for status
- **MCP Server**: FastMCP-based, supports stdio and HTTP transports

### 1.1 Design Constraints

- No database — Markdown files with YAML frontmatter only
- No daemons required (undertaker scheduling is optional, HTTP-mode only)
- Limited caching — stat-based in-memory only (path, device, inode, size, mtime); no persistent/distributed cache
- Scale target: tens of hives, thousands of tickets
- Max bees per scope: 39,304 (34³)
- Max children per parent: 1,156 (34²)

### 1.2 Design Principles

- **CLI/MCP parity**: Any capability exposed via CLI flags must have a corresponding MCP tool parameter, and vice versa. This ensures agents using MCP tools have the same capabilities as CLI users. Exceptions: stdin (`"-"`) support is CLI-only, and `edit-ticket-body`'s `--old-file`/`--new-file` are CLI conveniences for avoiding shell quoting; MCP `edit_ticket_body` accepts the text directly as strings. Other CLI file flags accept `-` as a path to read from stdin, while MCP tool file parameters do not (stdin is not available in the MCP context).

### 1.3 Distribution

- Package name: `bees-md`
- CLI entry point: `bees`
- MCP server is an optional component (can be installed separately from the CLI)

---

## 2. Core Concepts

### 2.1 Hive

A hive is a registered directory that stores a group of related tickets. Hives are registered in a global config file (`~/.bees/config.json`) and belong to "scopes" (repo-path-keyed configuration groups). Each hive can have its own tier hierarchy, status constraints, and allowed resolvers.

### 2.2 Ticket

A ticket is a Markdown file with YAML frontmatter. The filename and containing directory share the same name as the ticket ID: `{ticket_id}/{ticket_id}.md`.

### 2.3 Scope

A scope is a path pattern in the config that maps a repository root (or set of repositories) to a configuration block containing hives, tier config, status values, and queries.

### 2.4 Cemetery

A special directory within each hive (`{hive_root}/cemetery/`) where archived tickets are stored. Cemetery contents are excluded from ordinary ticket reads and modifications, iteration, queries, linting and indexing. The location-only exception covers `show-ticket`, `update-ticket`, `delete-ticket`, `append-ticket-body`, `edit-ticket-body`, `move-bee` and `clone` (MCP `show_ticket`, `update_ticket`, `delete_ticket`, `append_ticket_body`, `edit_ticket_body`, `move_bee` and `clone_bee`): a matching unresolved input ID gets an `archive_hints` entry naming its hive and file path, without returning archived contents or changing the files. Open the reported files directly; see §16.3 for search scopes.

---

## 3. Ticket Data Model

### 3.1 Fields

| Field | Type | Required | Default | Notes |
|-------|------|----------|---------|-------|
| `id` | string | Yes | generated | Must match filename and directory name |
| `type` | string | Yes | — | `"bee"` or tier ID (`"t1"`, `"t2"`, ... `"t9"`) |
| `title` | string | Yes | — | Non-empty; single-line (multiline triggers linter warning) |
| `status` | string \| null | No | null | Validated against hive's `status_values` if configured |
| `tags` | list[string] | No | [] | Empty list is omitted from file |
| `parent` | string \| null | No | null | Required for child tiers; forbidden for bees; **immutable after creation** |
| `children` | list[string] | No | [] | Auto-maintained bidirectionally; empty list omitted from file |
| `up_dependencies` | list[string] | No | [] | Tickets that block this one; same-type constraint |
| `down_dependencies` | list[string] | No | [] | Tickets this one blocks; auto-synced bidirectionally |
| `reference_materials` | list[dict] \| null | No | null | **Bee tickets only**; list of `{value, resolver?}` entries |
| `priority` | int \| null | No | null | Optional on every tier; zero and negative allowed; null means no priority and the key is omitted from the file. Must be an integer (a boolean is not); the linter flags anything else |
| `guid` | string | No | generated | 32-char; auto-generated at creation; **immutable** |
| `created_at` | string (ISO 8601) | No | generated | Set at creation time; **never modified on update** |
| `schema_version` | string | Yes | `"0.1"` | Auto-injected on write; presence validates file as a bees ticket |
| `description` | string | No | `""` | Stored as Markdown body (after closing `---`), NOT in frontmatter |

### 3.2 Allowed Frontmatter Fields

The supported ticket frontmatter fields are `id`, `type`, `title`, `status`, `tags`, `parent`, `children`, `up_dependencies`, `down_dependencies`, `reference_materials`, `priority`, `guid`, `created_at`, and `schema_version` (section 3.1). The `description` field is stored in the Markdown body (after the closing `---`), not in frontmatter.

The linter reports `disallowed_field` only for this deny-list: `owner`, `description`, `created_by`, `updated_at`, `bees_version`, and `ticket_status`. Other unknown frontmatter keys, such as `area`, are not flagged. All unknown and deny-listed keys are discarded when bees rewrites that ticket, including through `update-ticket`, a nonempty `append-ticket-body`, or a `sanitize-hive` auto-fix for another issue. Tickets that are not rewritten keep those keys on disk.

---

## 4. Ticket ID System

### 4.1 Character Set

34 characters, designed to avoid visual ambiguity:

```
ID_CHARSET = "123456789abcdefghijkmnopqrstuvwxyz"
```

**Excludes**: `0` (confusable with O), `l` (confusable with 1). The charset is all-lowercase plus digits 1-9, minus `l`.

### 4.2 ID Format by Tier

| Tier | Prefix | Short ID Length | Total Length | Example |
|------|--------|----------------|--------------|---------|
| bee (t0) | `b.` | 3 | 5 | `b.amx` |
| t1 | `t1.` | 3+2 = 5 | 8-9 | `t1.amx.1j` |
| t2 | `t2.` | 3+2+2 = 7 | 11-12 | `t2.amx.1j.4p` |
| tN | `tN.` | 3 + N×2 | varies | — |
| t9 (max) | `t9.` | 3+18 = 21 | varies | — |

### 4.3 ID Format Regex

```
^(b\.[1-9a-km-z]{3}|t(\d+)\.[1-9a-km-z]{3}(\.[1-9a-km-z]{2})+)$
```

### 4.4 Hierarchical ID Derivation

Child IDs encode their full ancestor chain. The bee's 3-char short ID appears in every descendant:

```
b.abc           → bee (root)
t1.abc.de       → child of b.abc
t2.abc.de.fg    → child of t1.abc.de
t3.abc.de.fg.hi → child of t2.abc.de.fg
```

The parent ID can be computed from any child ID purely by string manipulation — no filesystem scan needed:
- `b.abc` → parent is `None`
- `t1.abc.de` → parent is `b.abc`
- `t2.abc.de.fg` → parent is `t1.abc.de`

### 4.5 ID Generation

- **Bee**: 3 random characters from `ID_CHARSET`
- **Child**: parent's short ID + `.` + 2 random characters from `ID_CHARSET`
- **Uniqueness**: Bee IDs are unique across all hives in the scope. Child IDs are unique within their parent directory. After 2 collisions, a full exclusion set is built.

### 4.6 GUID

- Length: 32 characters
- Character set: same as `ID_CHARSET`
- Prefix: starts with the ticket's short ID (dots stripped from the full ID)
- Remainder: random characters from `ID_CHARSET` to fill to 32 chars
- Purpose: stable identifier for archived tickets (cemetery filenames)
- **Immutable** after creation

```
GUID_LENGTH = 32
```

### 4.7 ID Validation Errors

| Input | Error |
|-------|-------|
| `None` | `"ticket_id cannot be None"` |
| `""` | `"ticket_id cannot be empty"` |
| `"   "` (whitespace) | `"ticket_id cannot be empty"` |
| `"no-dot-format"` | `"Invalid ticket_id format…Expected format"` |
| `".empty-prefix"` | `"Both prefix and shortID required"` |
| `"b."` | `"Both prefix and shortID required"` |
| `"b.../../etc"` | `error_type: invalid_ticket_id` |

---

## 5. File Format

### 5.1 Ticket File Structure

```markdown
---
id: b.amx
type: bee
title: My Ticket Title
status: pupa
tags:
- backend
- api
up_dependencies:
- b.xyz
down_dependencies: []
reference_materials: null
guid: amx9f7k2r8p3m1n4q6t5v8wx2y3zab1c
created_at: '2026-01-15T10:30:00'
schema_version: '0.1'
---

Optional markdown body here. This becomes the `description` field.
```

A blank line follows the closing `---`, and one newline follows the body; a ticket with an empty body ends at the closing `---` line. Reading removes exactly those, so the body round-trips verbatim, leading whitespace and trailing newlines included, except CR line endings, which read back as `\n`.

The closing delimiter is the first line after the opening `---` that starts with `---`; a file without one fails to parse. Three dashes anywhere else, inside a value or on an indented line of a multi-line value, are part of the YAML, so a value such as `a---b` or `---` (in a title, status, tag or reference material) is stored and read back as written. The writer never starts a frontmatter line with `---`: each field's line starts with its key, list items start with `- `, the lines of a multi-line value are indented, and other line breaks are escaped (see 5.2).

### 5.2 Serialization Rules

| Type | Serialization |
|------|--------------|
| `int` | `key: 1` (unquoted) |
| `float` | `key: 2.5` (unquoted) |
| `None` | `key: null` |
| `True` | `key: true` |
| `False` | `key: false` |
| plain string | `key: Hello World` (unquoted) |
| string YAML reads as another type: null, bool, int, float, timestamp (YAML 1.1, any case), merge `<<` or value `=` (`null`, `~`, `Yes`, `off`, `42`, `1.5`, `0x1F`, `1:20`, `2024-06-15`); also the keywords `null`, `true`, `false`, `yes`, `no`, `on`, `off` in any case, and anything Python `float()` accepts (`1e3`, `nan`, `inf`), which YAML 1.2 readers would take for a number | `key: 'true'` (single-quoted). A string that only starts like one stays plain: `2024-01-15 sync` (version 0.8.4 quoted it) |
| string with `": "` | `key: 'Fix: the bug'` (single-quoted) |
| string starting with `?`, `:`, `,`, `[`, `]`, `{`, `}`, `#`, `&`, `*`, `!`, `\|`, `>`, `'`, `"`, `@`, `` ` ``, `%` | single-quoted |
| string `-` alone or starting with `- ` | `key: '- x'` (single-quoted). `-x` stays plain |
| string ending with `:` | single-quoted |
| string containing ` #` | single-quoted |
| string with leading/trailing whitespace | single-quoted |
| one-line string containing a tab | single-quoted, tab kept raw |
| empty string | `key: ''` |
| `'` inside a single-quoted string | doubled: `key: 'it''s: here'` |
| datetime | `key: '2024-06-15T10:30:00'` (single-quoted ISO) |
| empty list | **OMITTED entirely** from frontmatter |
| `priority` that is null or empty | **OMITTED entirely** from frontmatter, never written as `priority: null`. A file with `priority: null` or an empty value reads as unset and is rewritten without the key. A set priority is kept on every rewrite of the ticket |
| non-empty list | block style: `key:\n- item1\n- item2`; each item quoted by the string rules above |
| multi-line string (no trailing newline) | literal block `\|-` |
| multi-line string (exactly one trailing newline) | literal block `\|` |
| multi-line string (more than one trailing newline, or only newlines) | literal block `\|+` |
| multi-line string whose first non-empty line starts with a space | literal block with indentation indicator `2`: `\|2-`, `\|2` or `\|2+` |
| string with a line break other than `\n` (`\r`, NEL U+0085, LS U+2028, PS U+2029) | Falls back to standard YAML serialization; the string is double-quoted with the break escaped: `key: "a\r---b"` |
| string with a character YAML cannot hold raw: a control character other than tab and `\n`, a byte order mark, a non-character such as U+FFFF, a lone surrogate | Falls back to standard YAML serialization; the string is double-quoted with the character escaped: `key: "a\ab"` |
| multi-line list item | Falls back to standard YAML serialization (a literal block under `- `) |
| nested dict | Falls back to standard YAML serialization |

Every string value reads back exactly as it was written. The writer uses the first style that does: plain, then single-quoted, then (for a value holding `\n`) a literal block. A value no style can hold sends the whole frontmatter to standard YAML serialization.

### 5.3 Atomic Writes

All ticket file writes must be atomic — a reader must never see a partially-written file. The required approach:

1. Write content to a temporary file in the **same directory** as the target (ensuring same filesystem)
2. Atomically rename the temp file to the target path

On failure, the temp file must be cleaned up. The config file (`~/.bees/config.json`) uses this pattern for publication of committed state; its separate commit and concurrency requirements are in [§6.6](#66-atomic-config-writes).

### 5.5 Schema Version

- Current: `"0.1"`
- Format: `x.y` or `x.y.z` (semver-like)
- Valid examples: `"0.1"`, `"1.0"`, `"1.0.0"`, `"2.1.3"`
- Invalid examples: `"v1.0.0"` (v-prefix), `"1.0.0-beta"` (prerelease), `"1"` (single segment)
- Linter severity: invalid schema_version = **error**

---

## 6. Configuration System

### 6.1 Global Config File

- **Location**: `~/.bees/config.json`
- **Config directory**: `~/.bees/`
- **Schema version**: `"2.0"`
- **No environment variables** — all config is file-based

### 6.2 Config Structure

```json
{
  "schema_version": "2.0",
  "scopes": {
    "/path/to/repo": {
      "hives": {
        "normalized_name": {
          "path": "/absolute/path/to/hive",
          "display_name": "Human Readable Name",
          "created_at": "2026-01-01T00:00:00",
          "child_tiers": {"t1": ["Task", "Tasks"], "t2": ["Subtask", "Subtasks"]},
          "status_values": ["larva", "pupa", "worker", "finished"],
          "allowed_resolvers": ["guid_resolver", "default"],
          "undertaker_schedule": {
            "interval_seconds": 3600,
            "query_yaml": "{stages: [[status=finished]]}",
            "log_path": "/path/to/log"
          }
        }
      },
      "child_tiers": null,
      "status_values": null,
      "queries": {}
    }
  },
  "child_tiers": null,
  "status_values": null,
  "queries": {},
  "delete_with_dependencies": false,
  "auto_fix_dangling_refs": false,
  "mermaid_charts": true,
  "http": {"port": 8000}
}
```

### 6.3 Scope Pattern Matching

Scope keys are directory path patterns with optional wildcards:
- `*`: matches within one path segment (not `/`)
- `**`: matches recursively across path segments
- Exact path: matches only that directory

The most specific matching scope wins. Two keys for the same scope are an invalid config.

### 6.4 Three-Level Fallback Pattern

Used by `child_tiers`, `status_values`:

```
hive level → scope level → global level → hardcoded default
```

| Setting | `null`/absent | `{}` empty dict | `[]` empty list | Explicit value |
|---------|--------------|-----------------|-----------------|----------------|
| `child_tiers` | Fall through | **Stop chain** (bees-only) | N/A | Stop chain, use value |
| `status_values` | Fall through | N/A | **Fall through** (treated as unset) | Stop chain, use value |

### 6.5 Global-Only Config Flags

| Flag | Type | Default | Effect |
|------|------|---------|--------|
| `delete_with_dependencies` | bool | `false` | When deleting a ticket, also clean up dependency backlinks in surviving tickets |
| `auto_fix_dangling_refs` | bool | `false` | Linter auto-removes dangling dependency links during sanitize; never clears parents |
| `mermaid_charts` | bool | `true` | Include mermaid dependency graphs in generated index.md |

### 6.6 Atomic Config Writes

Concurrent config mutations through the current protocol must behave as if the commands ran one at a time, without file locks. Unrelated successful changes to different scopes or keys survive; when commands change the same key, the later commit wins. Readers must see complete JSON and include committed changes even while publication to `config.json` lags.

Config writes require filesystem hard-link support. A commit is irrevocable; publishing its state to `config.json` uses tempfile-and-rename as in §5.3. Contention retries the mutation on fresh state, including config-dependent validation. A failed validation, exhausted retry budget (`config_conflict`) or unsupported hard links (`config_hard_links_unsupported`) commits none of the attempted mutation. Publication failure after commit returns success with a `warnings` list; current readers still see the commit and help publish it. Hive markers and ticket files are outside this config transaction.

Every process sharing the config must use the protocol for this guarantee. Older bees and racing hand edits can still overwrite changes; after an unconfirmed-publication warning, even sequential older clients can read or write stale state. See [Atomic Write Strategy](architecture/configuration.md#atomic-write-strategy) for protocol mechanics, limits and restoring stamped backups.

### 6.7 Test Config Mode

`--test-config` CLI flag: in-memory config, never touches `~/.bees/config.json`.

Accepts:
- Bare flag (empty config)
- Inline JSON string (`{...}`)
- File path to a config file

Mutually exclusive with `--config`. Ephemeral (discarded on exit).

### 6.8 Repo Root Resolution

- **CLI**: resolved to the current working directory (no git traversal required)
- **MCP**: via MCP roots protocol or explicit `repo_root` parameter

---

## 7. Hive Management

### 7.1 Hive Directory Structure

```
{hive_root}/
├── .hive/
│   └── identity.json        # Hive marker
├── cemetery/                 # Archived tickets
├── b.amx/                   # Bee directory
│   ├── b.amx.md             # Bee ticket
│   └── t1.amx.1j/           # Child tier directory
│       ├── t1.amx.1j.md
│       └── t2.amx.1j.4p/
│           └── t2.amx.1j.4p.md
├── b.xyz/
│   └── b.xyz.md
└── index.md                 # Auto-generated index
```

### 7.2 Hive Identity File

`.hive/identity.json`:
```json
{
  "normalized_name": "back_end",
  "display_name": "Back End",
  "created_at": "2026-01-01T00:00:00",
  "version": "1.0.0"
}
```

Does NOT contain `child_tiers` — that's config only.

### 7.3 Hive Name Normalization

Rules:
1. Lowercase
2. Spaces and hyphens → underscores
3. Remove non-alphanumeric/underscore characters
4. If starts with digit, prefix with `_`

| Display Name | Normalized |
|-------------|-----------|
| `"Back End"` | `"back_end"` |
| `"front-end"` | `"front_end"` |
| `"2024-proj"` | `"_2024_proj"` |
| `"UPPERCASE"` | `"uppercase"` |
| `"!!!"` | empty string → **error** |

### 7.4 colonize_hive

Creates a new hive:
1. Normalize the display name
2. Validate path is absolute and within repo root
3. Check for duplicate normalized name
4. Create `{path}/.hive/` directory
5. Write `.hive/identity.json`
6. Register in `~/.bees/config.json` under the matching scope
7. If no matching scope exists, create exact-path scope entry

Parameters: `name` (display name), `path` (absolute), optional `child_tiers`, `scope`, `description`, `allowed_resolvers`

Returns: `{status: "success", normalized_name, display_name, path}`

Errors: `duplicate_name_error`, `filesystem_error`, `config_error`

### 7.5 list_hives

Returns all hives registered in the caller's scope.

Response:
```json
{
  "status": "success",
  "hives": [
    {"normalized_name": "back_end", "display_name": "Back End", "path": "/abs/path"}
  ]
}
```

Empty list when no config or no hives. With an empty list, `message` is `"No hives configured"` only when the config has no hives at all. When hives exist in other scopes, it explains instead: no scope matches the caller's directory (naming it, with the hint to register a scope for it or use a wildcard scope over its parent), or the matching scopes hold no hives.

### 7.6 abandon_hive

Removes hive from config registry. Leaves all files on disk intact. Can be re-registered later with `colonize_hive`.

Parameters: `hive`, optional `scope`

Behavior:
- Without `scope`: removes the hive from every scope matching the caller's repo root
- With `scope`: removes it only from the scope whose config key is exactly `scope` (plain string match: no normalization, glob matching or repo root resolution), so it works when that scope's folder no longer exists. `scope` picks only the target scope: the caller's root is still resolved (Roots, else `repo_root`) for the queen write check, so a client without Roots still passes `repo_root`
- A scope left with no hives and no other keys (`child_tiers`, `status_values`, `queries`, ...) is deleted from the config; a scope that still holds anything stays

Errors: `hive_not_found` (hive not in a matching scope, or not in the named `scope`), `scope_not_found` (`scope` is not a key in the config; the message says it must equal a key under `"scopes"` exactly and gives the key forms)

### 7.7 rename_hive

Updates the hive's display name, normalized name (config key), and optionally renames the directory on disk.

Parameters: `old_name`, `new_name`, `rename_folder` (default `true`), optional `description`

Behavior:
- Updates config key from old normalized to new normalized
- Updates `display_name` in config
- Updates `.hive/identity.json`
- With `rename_folder=true`: physically moves directory on disk. Refused with nothing changed when the folder holds another hive (a directory with its own `.hive/`, or a registered hive root, anywhere below it), since the move would leave that hive's registered path stale. A folder that already has the new normalized name does not move, so that rename is not refused
- With `rename_folder=false`: only updates registry, no disk rename

Ticket IDs and cross-references are NOT updated.

Errors: `hive_not_found`, `name_conflict`, `validation_error` (normalizes to empty), `path_conflict` (target dir exists), `nested_hive` (folder holds another hive; rename with `rename_folder=false` instead), `folder_rename_error`

### 7.8 Hive Path Validation

- Must be absolute path
- Must be within repo root (security constraint)
- Parent directories created if missing
- Trailing slashes normalized
- Symlinks resolved

### 7.9 Hive Discovery (scan_for_hive)

Searches recursively for `.hive/identity.json` matching a normalized name. Depth limit: 10 levels. Used as fallback when a registered hive path is stale.

---

## 8. Ticket CRUD Operations

### 8.1 Create Ticket

Parameters:
- `ticket_type` (required): `"bee"`, `"t1"`, `"t2"`, ..., or friendly name (`"Task"`, `"Subtask"`)
- `title` (required): non-empty string
- `hive` (required): display name or normalized name
- `body`: optional markdown body
- `body_file`: optional path to a UTF-8 file whose contents become the body; mutually exclusive with `body`
- `parent`: required for child tiers; forbidden for bees
- `children`: must be null or empty; non-empty lists return `invalid_children` before anything is written. Create children separately with `parent` set to this ticket's ID
- `up_deps` (alias `up_dependencies`): optional list of blocking ticket IDs (stored as `up_dependencies`)
- `down_deps` (alias `down_dependencies`): optional list of dependent ticket IDs (stored as `down_dependencies`)
- `tags`: optional list of strings
- `status`: optional; validated against `status_values` if configured
- `reference_materials`: optional; bee tickets only; list of `{value, resolver?}` dicts
- `priority`: optional integer (zero and negative allowed) or null; null or omitted means no priority. Strictly an integer: a boolean, float, or string is rejected with `invalid_priority`, never coerced. Over MCP the rejection is a normal tool result, not a raw input-validation error. The one exception is the exact lowercase text `null` (how some LLM tool-call layers deliver JSON null), which is treated as null, as CLI `--priority null` is

MCP accepts either dependency spelling, matching the long names returned by reads and query reports. Null or the exact lowercase text `null` creates no dependencies; all other text, including JSON-text lists, is rejected. The advertised schema remains array-or-null. Passing both spellings of one field is refused with a clear error before anything is written, including reciprocal links, even for equal lists, empty lists, null or the text `null`. Different fields may use different spellings. The CLI retains only `--up-deps` / `--down-deps`.

Process:
1. Refuse duplicate MCP dependency spellings; validate `priority` is an integer or null and `children` is null or empty, before anything is written
2. Resolve `hive` (accepts display name or normalized name)
3. Validate `ticket_type` against hive's tier config (friendly names resolved to canonical)
4. If child tier: validate parent exists and is correct tier (t1 needs bee parent, t2 needs t1, etc.)
5. If `status_values` configured: validate status is in allowed list
6. Generate unique ticket ID
7. Generate GUID
8. Set `created_at` to current time
9. Set `schema_version` to current constant
10. Create ticket directory
11. Write ticket file (atomic)
12. Sync bidirectional relationships (parent↔children, deps↔deps)

Returns: `{status: "success", ticket_id, guid}`

Errors: `invalid_ticket_type`, `invalid_parent`, `invalid_children`, `invalid_status`, `invalid_dependency`, `circular_dependency`, `invalid_priority`

### 8.2 Show Ticket

Parameters: `ticket_ids` (list of IDs), optional `match` (Python regex string; CLI `--match REGEX`).

Returns:
```json
{
  "status": "success",
  "tickets": [{"ticket_id": "b.abc", "title": "...", "body": "...", ...other ticket fields...}],
  "not_found": ["b.zzz"],
  "errors": []
}
```

- Invalid ID format → goes to `errors` as `{"id": "<ID as given>", "reason": "Invalid ticket ID format", "error_type": "invalid_ticket_id"}`; never passed to live ticket path lookup. A matching archived Long-Form ID or bare GUID stays in `errors`, but its `error_type` becomes `archived_ticket` and its `reason` becomes its archive hint's `message`
- Per-ID errors do not fail the call or prevent other IDs from being reported. Even when every ID is invalid, return `status: success` with empty `tickets` and `not_found` arrays and one `errors` entry per invalid ID (CLI exit 0)
- Valid ticket ID but no live ticket → goes to `not_found`, including a matching archived ticket ID
- When the searched hive collection is empty and at least one valid-format ID was looked up, an optional top-level `message` explains why no hives are visible, using the same text as `list_hives` for the root searched (the CLI cwd root or MCP resolved root); status, per-ID results and archive-hint rules stay unchanged. The key is absent otherwise, including calls with only invalid or blank IDs. Queens search all scopes, so they receive the message only when that collection is empty
- Found ticket → fully populated in `tickets` array, with `matches` instead of `body` when `match` is supplied
- Found ticket whose file cannot be read or parsed (bad YAML, no `schema_version`, no closing `---`) → goes to `errors` as `{"id", "reason": "Failed to read ticket <id>: ..."}` and is left out of `tickets`; the call still succeeds and the other IDs are reported as usual
- Reference materials are resolved per-entry using named resolvers (each entry augmented with a `resolved` key)
- `priority` is always returned for every found ticket: the stored integer, or `null` when the ticket has no priority. A stored value that is not a valid integer (e.g. `"2"`, `true`, `1.5`, hand-edited into the file) is returned as read, not coerced or hidden; the linter flags it

With `match`, omit `body` and return `matches`: all non-empty, non-overlapping full match texts (group 0) from Python `re.finditer`, in body order. Compile with MULTILINE and DOTALL, so `.` crosses newlines and `^`/`$` anchor at line starts/ends; inline flags such as `(?-s:...)` can override the defaults. Skip zero-width matches. Bodies are plain text: no headings, sections or markup are required or interpreted. Omitted or null `match` returns the full body. All other ticket fields and reference resolution remain unchanged; no files are written.

Matching applies independently per ticket. No non-empty matches omits that ticket from `tickets` and adds an `errors` entry with its `id`, `error_type: invalid_argument` and a `reason` naming the pattern. Other IDs still return, with `status: success` and CLI exit 0 even when every ticket has a no-match error. An invalid regex, empty pattern or non-string, non-null `match` returns a request-wide structured `status: error`, `error_type: invalid_argument` result (CLI exit 1), including with an empty ID list. MCP returns this as normal tool data rather than a framework validation error; values are not coerced.

`archive_hints` is an optional top-level list, present only when at least one unresolved input ID matches an archived ticket. Each entry has `id` (the input as given), `message` (the archive locations and instruction to open the files directly), and `matches` (a list of objects with registered `hive` name and absolute file `path`). There is one entry per distinct matched input ID, ordered by first input occurrence; repeated IDs keep their existing response entries. Every matching location is listed, in hive search order and then path order, including multiple files in one hive or matches across hives.

Archived bees and child tickets can match by their original ticket ID, Long-Form ID (tier prefix plus a dot and the 32-character GUID), or bare GUID, including files whose archive rename was skipped. Search uses the same hive collection as live lookup: the caller's matching scopes, or all scopes for a queen caller. Only explicit unresolved input IDs get hints, never IDs mentioned in relationships or references. A live match takes precedence, including a reused ID or a live path whose subsequent read fails; all-live calls do not scan cemeteries.

An archived ticket ID remains in `not_found`; a hinted Long-Form ID or bare GUID remains in `errors` with `archived_ticket` and the same message as its hint. Hints do not change `status: success`, CLI exit 0, or other IDs' results. Unmatched and malformed IDs retain their normal responses; request-wide failures return no hints. No archived frontmatter or body is returned, and archive files remain unchanged. Open the reported files directly to read them.

### 8.3 Update Ticket

Parameters:
- `ticket_ids` (required): single ID or list of IDs
- `title`: new title (single mode only)
- `body`: new body text (single mode only)
- `body_file`: path to a UTF-8 file whose contents become the new body (single mode only); mutually exclusive with `body`
- `status`: new status value (single and batch)
- `priority`: new integer priority, or null to clear (single and batch)
- `tags`: full replacement list (single mode only)
- `add_tags`: tags to add incrementally (single and batch)
- `remove_tags`: tags to remove incrementally (single and batch)
- `up_deps` (alias `up_dependencies`): full replacement list of `up_dependencies` (single mode only)
- `down_deps` (alias `down_dependencies`): full replacement list of `down_dependencies` (single mode only)
- `reference_materials`: new reference_materials value (single mode only, bee tickets only)
- `hive`: optional, speeds up ticket lookup by narrowing the search to one hive

**Batch mode**: when `ticket_ids` is a list, only `status`, `priority`, `add_tags`, `remove_tags` are allowed.

**Tag operation order (CLI and MCP)**: per ticket, apply `tags` full replacement first (single mode only), then `remove_tags`, then `add_tags`. A tag in both incremental lists ends up present, whether or not it was present before. This order applies in single and batch mode regardless of CLI flag order.

**Dependency aliases (MCP)**: either spelling replaces the full list in single mode; null, the exact lowercase text `null` or `[]` clears it and omission preserves it. All other text, including JSON-text lists, is rejected; the advertised schema remains array-or-null. Passing both spellings of the same field is refused with a clear error before any write, including accompanying field changes and reciprocal links, even for equal lists, empty lists, null or the text `null`. Both spellings retain the batch restriction. CLI flags remain `--up-deps` / `--down-deps`.

**Immutable fields**: `parent` and `children` cannot be set via update — attempting to pass these returns an error.

**Partial updates**: only specified supported fields change; unspecified supported fields are preserved. Unknown and deny-listed frontmatter keys are dropped when the ticket is rewritten (section 3.2). `created_at` is never modified.

**Reference materials behavior**: unchanged when `reference_materials` parameter not passed; set to new value (including null) when passed.

**Priority behavior**: unchanged when `priority` is not passed; an integer sets it; null clears it (the key is removed from the file). A value that is not an integer or null is rejected with `invalid_priority` before any write or relationship sync. In batch mode an invalid value rejects the whole call and no ticket is written.

**Body behavior**: in single mode, inline `--body ""` (CLI) or `body=""` (MCP) explicitly clears the body. MCP `body: null` and empty or whitespace-only file-sourced update bodies are rejected: file input covers CLI `--body-file PATH`, `/dev/stdin` or `-`, and MCP `body_file`. Omitted `body` leaves the body unchanged. The null-body error points to `body=""` to clear explicitly. The result is `status: error`, `error_type: invalid_argument` (CLI exit 1), and no ticket is written in single or batch mode, including any accompanying field changes. Ticket files remain byte-identical. This rejection takes precedence over batch-field errors.

File input is rejected when `content.strip() == ""`, including newline-only input. Inline whitespace bodies remain accepted, and accepted file bodies retain all leading and trailing whitespace. Body updates, including inline clears, remain unsupported in batch mode. Empty-file creation and empty append behavior are unchanged.

Returns (single and batch success): `{status: "success", updated: [...], not_found: [...], failed: [...]}`. The CLI uses single mode for one ID and batch mode for two or more; MCP uses single mode for a string and batch mode for a list, even a one-item list.

An initially unresolved target that matches an archived bee or child adds optional top-level `archive_hints`, including on an error response. Its fields follow §8.2: one entry per distinct matched input `id` in first-input order, a `message` directing the caller to open the files, and `matches` giving every registered `hive` name and absolute file `path`, in hive search order then path order. Original ticket IDs, Long-Form IDs and bare GUIDs are supported, including skipped archive renames. No match means no `archive_hints` key.

| Update shape | Archived target's existing result | Message |
|---|---|---|
| Single, with or without `hive` | `status: error`, `error_type: ticket_not_found` | Original message retained |
| Batch, without `hive` | ID in `not_found` | Unchanged |
| Batch, with `hive` | Entry in `failed` | Ticket-ID misses keep `Ticket does not exist: <id>`; only a hinted Long-Form ID or bare GUID's `malformed ticket ID` reason becomes its hint's `message` |

For update-ticket, delete-ticket (§8.4) and append-ticket-body (Appendix E), a named hive restricts archive search to that hive. Otherwise search uses the configuration view in which the command runs. A write queen in its original view also searches accessible foreign hives used by its by-ID lookup, skipping missing or unreadable foreign hives; an active owning-scope view stays narrowed to the owner's merged inherited hives. A queen batch split across scopes combines hints from every group, including error groups, in distinct original target-ID order; one group's answer passes through unchanged.

Only explicit targets absent before any mutation get hints. Relationship IDs, live or reused-live IDs, and live targets whose later operation fails get none; an all-live call performs no archive scan. Unmatched IDs and whole-call failures such as invalid update priority or an unregistered hive retain their answers without hints. Apart from the specified message replacements, hints preserve statuses, CLI exits and all other result entries: update single errors exit 1, while a completed batch retains `status: success` and exits 0 even with missing or failed entries. Archived contents are never returned and archive files remain unchanged; open the reported files directly.

Errors: `ticket_not_found`, `invalid_title` (empty), `invalid_dependency`, `circular_dependency`, `invalid_status`, `invalid_priority`, `invalid_argument` (null body or empty/whitespace-only file-sourced body)

### 8.4 Delete Ticket

Parameters: `ticket_ids` (single ID or list of IDs), optional `hive`

Behavior:
1. **Cascading delete**: deletes the entire subtree (all children recursively)
2. **Parent cleanup**: removes deleted ticket from parent's `children` array
3. **Dependency cleanup**: controlled by `delete_with_dependencies` global config flag
   - `false` (default): dependency backlinks in surviving tickets are left as dangling references
   - `true`: removes all dependency backlinks in surviving tickets before deletion
4. **Nested hive guard**: a ticket whose directory holds another hive (a directory with its own `.hive/`, or a registered hive root), or lies inside one, is not deleted and nothing is changed, dependencies included. Single delete returns `delete_failed`; bulk delete lists it in `failed`

Returns (CLI, even one ID; MCP list): `{status: "success", deleted: [...], not_found: [...], failed: [...]}`. MCP string success instead returns `status`, `ticket_id`, `ticket_type` and `message`.

Bulk delete is resilient: IDs not found go to `not_found`, errors go to `failed`, remaining IDs continue processing.

Initially unresolved archived bees and children, by ticket ID, Long-Form ID or bare GUID, add optional top-level `archive_hints` with the shape, ordering, searched hives and exclusions in §8.3. Every matching location is reported; the key is absent when none match. No archived contents are returned and no archive files are changed; open the reported files directly.

| Delete shape | Archived target's existing result | Message |
|---|---|---|
| CLI or MCP list, with or without `hive` | ID in `not_found` | Unchanged |
| MCP string, without `hive` | `status: error`, `error_type: ticket_not_found` | Original message retained |
| MCP string, with `hive` | `status: error`, `error_type: delete_failed` | Ticket-ID and Long-Form-ID misses keep `Ticket does not exist: <id>`; only a hinted bare GUID's `Malformed ticket ID (no dot separator): '<id>'` message becomes its hint's `message` |

The optional hint can therefore accompany an error without changing its error type. Bulk responses retain `status: success` (CLI exit 0), and other entries and outcomes are unchanged. A live child removed earlier with its ancestor stays in `not_found` without a hint, even if an archive has the same ID. Live deletion failures, relationship IDs and whole-call failures receive no hint.

---

## 9. Relationship Management

### 9.1 Bidirectional Consistency Principle

Every relationship is maintained bidirectionally. Both sides are updated atomically on every create/update.

### 9.2 Parent/Child Relationships

- Set at creation time via `parent` parameter
- **Immutable** after creation — cannot be changed via update
- When a child is created with `parent=X`:
  - Child's `parent` field is set to X
  - Parent X's `children` list gets child's ID added
- When a child is deleted:
  - Parent's `children` list gets child's ID removed

### 9.3 Dependency Relationships

- `up_dependencies`: tickets that must be resolved before this one (blockers)
- `down_dependencies`: tickets that this one must be resolved before (dependents)
- **Same-type constraint**: dependencies must be between tickets of the same type (bees→bees, t1→t1, etc.)
- **Cross-hive**: dependencies can cross hive boundaries
- **Bidirectional sync**: when ticket A adds `up_dependencies: [B]`, ticket B automatically gets `down_dependencies: [A]`

### 9.4 Circular Dependency Prevention

Cycle detection covers self-referencing (1-node), direct (2-node), and transitive (3+ node) cycles. All are rejected with `circular_dependency` error.

### 9.5 Tier Requirements

| Ticket Type | Required Parent Type |
|-------------|---------------------|
| bee | None (forbidden) |
| t1 | bee |
| t2 | t1 |
| t3 | t2 |
| tN | t(N-1) |

Error message: `"t1 ticket must have bee parent, got {parent_type}"`

---

## 10. Tier System

### 10.1 Configuration Format

```json
{
  "child_tiers": {
    "t1": ["Epic", "Epics"],
    "t2": ["Task", "Tasks"],
    "t3": ["Subtask", "Subtasks"]
  }
}
```

- Keys: `t1` through `t9` (maximum)
- Values: 2-element array `[singular, plural]` OR empty array `[]` for unnamed tier
- Sequence must be contiguous — no gaps (cannot have `t3` without `t1` and `t2`)
- Friendly names must be unique across all tiers (both singular and plural)
- `t10` and above are rejected (T9 cap)

### 10.2 Resolution Chain

`hive config` → `scope config` → `global config` → `bees-only {}`

- `null` / absent: fall through to next level
- `{}` (empty dict): **stop chain**, bees-only mode
- Populated dict: **stop chain**, use these tiers
- No merging between levels

### 10.3 Friendly Name Resolution

When creating tickets, both canonical names (`t1`, `t2`) and friendly names (`Task`, `Subtask`, `Epic`) are accepted. The response always uses the canonical tier name.

### 10.4 get_types

Returns tier configuration at all scope levels:

```json
{
  "status": "success",
  "global": null,
  "scope": null,
  "hives": {
    "hive_name": {"t1": ["Task", "Tasks"], "t2": ["Subtask", "Subtasks"]}
  }
}
```

- `{}` = bees-only explicitly set
- `null` = not set (inherits from parent level)

### 10.5 set_types

Parameters: `scope` (`"global"`, `"repo_scope"`, `"hive"`), optional `hive` (required when `scope="hive"`), optional `child_tiers`, optional `unset`

Errors: `invalid_scope`, `missing_hive_name`, `invalid_child_tiers`, `missing_child_tiers`, `conflicting_params`, `hive_not_found`, `no_matching_scope`

Unset behavior:
- Global unset: removes `child_tiers` key entirely from config
- Hive unset: removes `child_tiers` key from hive entry (distinct from setting to null)
- Idempotent: unset when already absent → success

---

## 11. Status Values System

### 11.1 Behavior

- If no `status_values` configured anywhere in the fallback chain: any string accepted
- If configured: tickets must use one of the allowed values
- When `status_values` are configured, `create-ticket` requires `--status` with one of the allowed values, as its help explains. Omitting it returns `status_required`: `"status is required when status_values are configured for this hive (pass --status). Must be one of: <comma-separated allowed values>"`.
- When no `status_values` configured and ticket created without `--status`: status is null

### 11.2 Resolution

`hive` → `scope` → `global` → `None` (freeform)

Special cases:
- `[]` (empty list) → treated as unset, falls through
- Explicit `null` at hive level → **stops chain**, disables inheritance (freeform for this hive)
- Duplicate values in list → deduplicated on write

### 11.3 set_status_values

Parameters: `scope` (`"global"`, `"repo_scope"`, `"hive"`), optional `hive` (required when `scope="hive"`), optional `status_values` (list), optional `unset`

Errors: `invalid_scope`, `missing_hive_name`, `missing_status_values`, `conflicting_params`, `invalid_status_values` (empty string in list), `hive_not_found`, `no_matching_scope`

### 11.4 get_status_values

Returns raw values at each level (NOT merged/resolved):

```json
{
  "status": "success",
  "global": null,
  "scope": ["pupa", "worker"],
  "hives": {
    "hive_name": ["pupa", "worker", "finished"]
  }
}
```

Error: `no_matching_scope` when called from outside any registered repo

---

## 12. Query System

### 12.1 Query Format

A query is a YAML dict with a required `stages` key and an optional `report` key (§12.7). `stages` is a list of stages; each stage is a list of terms. Stages execute sequentially — results from stage N feed into stage N+1.

```yaml
{stages: [[type=bee, status=pupa], [children], [status=worker]]}
```

Stage 1 searches, stage 2 traverses to children, stage 3 filters the children.

Queries are passed as a single string (`--query-yaml` on the CLI, `query_yaml` on MCP tools and in `undertaker_schedule`) and parsed with `yaml.safe_load` as-is; escape sequences such as a literal `\n` are not interpreted. Documentation and help show queries on one line in YAML flow style so they work as one single-quoted shell argument. A term containing `,` `[` `]` `{` `}` `:` or `#` must be double-quoted, e.g. `["title~p[0-4]"]`. YAML double quotes treat a backslash as an escape, so each regex backslash inside them is written twice: `["title~\\[bug\\]"]` is the regex `\[bug\]` (literal brackets); the single-backslash form `["title~\[bug\]"]` is a YAML parse error.

Terms in one stage AND together, so two different `id=` terms never match. To select several known tickets, use `id~` alternation with anchors and literal dots, keeping the `report` projection:

```bash
bees execute-freeform-query --query-yaml '{stages: [["id~^(b[.]aaa|b[.]bbb)$"]], report: [title, ticket_status]}'
```

### 12.2 Search Terms

| Term | Description |
|------|-------------|
| `type=bee` | Exact match on ticket type |
| `type=t1` | Exact match on tier type |
| `id=b.abc` | Exact match on ticket ID |
| `id~REGEX` | Regex search on ticket ID (case-insensitive, like `title~`, `tag~` and `hive~`) |
| `status=pupa` | Exact match on status |
| `parent=b.abc` | Exact match on parent field |
| `guid=abc...` | Exact match on GUID |
| `hive=backend` | Match after normalizing the display name or hive key |
| `title~regex` | Regex match on title (case-insensitive) |
| `tag~regex` | Regex match on any tag (case-insensitive) |
| `hive~regex` | Case-insensitive regex on the normalized hive key |
| `priority=N` | Priority equals the integer N |
| `priority!=N` | Priority is set and not N |
| `priority<N`, `priority<=N`, `priority>N`, `priority>=N` | Numeric comparison of priority with N |
| `priority=none` | Ticket has no priority (lowercase `none`, `=` only) |

`hive=` accepts display names, any case and space/hyphen spellings: `hive=Back End`, `hive=BACK_END` and `hive=back-end` all select `back_end`. Before any stage runs, every exact hive value is normalized and checked against the query evaluator's configured hive collection. An unknown name or one outside that collection, including one that normalizes to empty, returns `hive_not_found` listing the available hive keys (CLI exit 1), even if an earlier stage would produce no results. Registered empty hives in the collection remain valid; a registered hive whose directory is missing retains its current warning. `hive~` patterns are not normalized, and a regex matching no hive succeeds with empty results.

These rules apply to freeform, saved named and undertaker queries on CLI and MCP. Freeform and named queries use the caller's scope-merged hives, or all scopes' hives for a queen. Undertaker queries (inline, saved or in `undertaker_schedule`) use the current/owning-scope configuration view, including for queens. A global named query can be accessible while its `hive=` term fails because that hive is outside the executing evaluator's collection. A queen's undertaker also returns `hive_not_found` for a hive outside its current/owning-scope view. The undertaker still archives only from its target hive.

Priority term rules:
- `N` is an integer literal: an optional leading `-`, then ASCII digits; negatives and zero are allowed and leading zeros are accepted (`priority=007` is 7). A `+` sign, whitespace, a decimal, or an empty value is not an integer.
- A ticket with no priority never matches a numeric term, including `priority!=N`. `priority=none` matches only tickets with no priority, never a priority of 0.
- A stored priority that is not a valid integer (a hand-edited string, float, or boolean) matches no priority term; the linter flags it.
- `none` is accepted only as `priority=none`: `priority!=none`, `priority<none`, and `priority=None` are malformed.
- Priority terms are search terms: they combine by AND with the other search terms in a stage and cannot share a stage with a graph term.
- A malformed priority term (an unknown operator, a non-integer value, or `none` with another operator) fails with a `parse_error` of the form `Invalid query structure: ...`. Nothing is run or saved, and an undertaker schedule whose query is malformed errors and archives nothing.

### 12.3 Graph Traversal Terms

| Term | Description |
|------|-------------|
| `parent` | Get parent of each ticket in current result set |
| `children` | Get all children of each ticket in current result set |
| `up_dependencies` | Get upstream blockers of each ticket |
| `down_dependencies` | Get downstream dependents of each ticket |

### 12.4 Stage Rules

- All terms within a stage are **ANDed**; two different `id=` terms never match. Use `id~` alternation to select several known tickets
- A stage must be **pure**: either all search terms OR a single graph traversal term
- **Cannot mix** search and graph terms within a single stage
- After all `hive=` terms have been validated, an empty result at any stage **short-circuits** (returns empty immediately)

### 12.5 Pipeline Execution

1. Load tickets from the query evaluator's configured hive collection (§12.2) into memory (fresh load, bypasses cache)
2. Validate every `hive=` term against that collection's registered hive keys (§12.2)
3. Execute stages sequentially (search stages filter, graph stages traverse), short-circuiting on empty results
4. Deduplicate results
5. Return the sorted ticket IDs, or, when the query has `report`, one dict per ticket with the reported fields (§12.7)

There is no hive filter parameter; use `hive=` or `hive~` terms to limit a query to certain hives.

### 12.6 Regex Support

- Case-insensitive flags
- Alternation (`|`)
- Negative lookahead
- Character classes
- Anchors (`^`, `$`)

### 12.7 Report Fields

The optional `report` key is a list of field names. Without it, a query returns `ticket_ids` (sorted list of IDs). With it, a query returns `tickets`: one dict per match, sorted by `ticket_id`, holding `ticket_id` plus each listed field. Unset fields come back empty (`[]` or `""`) or `null`.

```yaml
{stages: [[type=bee, status=pupa]], report: [title, ticket_status]}
```

| Field group | Fields |
|-------------|--------|
| Reportable | `children`, `created_at`, `down_dependencies`, `guid`, `hive`, `parent`, `priority`, `schema_version`, `tags`, `ticket_status`, `ticket_type`, `title`, `up_dependencies` |
| Not reportable | `body`, `reference_materials` — read with `show_ticket` |

Validation (`parse_error` on failure):
- `report` must be a list
- Each entry must be a string (a nested list, number, `null` or dict is rejected) → `each "report" entry must be a field name (a string), got <type> at index <i>`
- `ticket_id` is always returned; if listed it is silently dropped
- A list that is empty after dropping `ticket_id` → `report list cannot be empty`
- `body` / `reference_materials` → `report field "<name>" is not available in query results; use show_ticket to retrieve it`
- Any other unknown field → `report field "<name>" is not recognized`

---

## 13. Named Queries

### 13.1 Storage

Named queries are stored in `~/.bees/config.json`:
- `scope="global"`: in top-level `"queries"` key
- `scope="repo"`: in `scopes[repo_path].queries`

The YAML string is parsed and validated at registration time; only the parsed stage list (and the `report` list, if given) is persisted, not the original YAML string: `{"stages": [...], "report": [...]}`.

### 13.2 Resolution

When executing: repo scope checked first → global. If found in a different repo's scope → `query_out_of_scope`.

### 13.3 add_named_query

Conflict rules:
- `scope="global"`: checks ALL repo scopes + global for conflicts
- `scope="repo"`: checks caller's repo scope + global; other repos' scopes are NOT a conflict

Error: `query_name_conflict` (includes `conflict_level` and `conflict_location`)

### 13.4 delete_named_query

- Searches global first, then repo scopes
- After deleting last query from a scope: `"queries"` key removed entirely (not left as empty dict)
- Error: `query_not_found`

### 13.5 list_named_queries

Returns all accessible queries (repo scope + global).

### 13.6 execute_named_query / execute_freeform_query

Returns, without `report`:
```json
{
  "status": "success",
  "result_count": 1,
  "ticket_ids": ["b.abc"],
  "stages_executed": 2
}
```

With `report` (§12.7), `tickets` replaces `ticket_ids`:
```json
{
  "status": "success",
  "result_count": 1,
  "tickets": [{"ticket_id": "b.abc", "title": "...", "ticket_status": "pupa"}],
  "stages_executed": 1
}
```

`execute_named_query` returns `query_name` in place of `stages_executed`. A named query uses the `report` list stored with it.

Successful query results include an optional top-level `message` with the same no-hives explanation as `list_hives` for the root searched (CLI cwd root or MCP resolved root) only when the evaluator's hive collection is empty, including across all scopes for queens; empty results from a nonempty hive collection have no such message.

Errors: `query_not_found` (includes `available_queries` list), `query_out_of_scope`, `parse_error`, `hive_not_found` for an unknown or out-of-scope `hive=` term (§12.2).

---

## 14. Reference Materials System

### 14.1 Reference Materials Field

- Only on **bee tickets** (child tiers must NOT have `reference_materials`)
- Type: list of dicts or null — each dict has a required `value` key and an optional `resolver` key
- Default: null
- Example: `[{"value": "src/main.py"}, {"value": "abc-guid", "resolver": "guid_resolver"}]`

### 14.2 Resolution

Resolution happens per-entry when `show_ticket` is called. Each entry's `resolver` key (defaulting to `"default"`) selects a resolver from the global named resolver registry.

**Default resolver** (built-in, no subprocess):
- Accepts a string file path (absolute or relative)
- Resolves relative paths against `repo_root`
- Returns `{"status": "success", "resolved_path": str}` on success
- Returns `{"status": "error", "raw_value": value, "error": str}` on failure

**Custom resolver invocation**:
```bash
/path/to/resolver.sh --repo-root /path/to/repo --value <value>
```

- String values: passed as raw text
- Non-string values: JSON-encoded before passing
- `null` values: short-circuit, returned as-is without subprocess call
- Output: valid JSON to stdout (any JSON value)
- Errors: to stderr
- Exit code 0 = success, non-zero = failure

**Timeout**: configured per resolver in the global `resolvers` registry via the `timeout` field.

**Response**: `show_ticket` returns each entry with an added `resolved` key containing the resolution result. Entries that fail resolution appear in the `errors` list in the response.

### 14.3 Named Resolver Registry

Resolvers are registered globally under the top-level `resolvers` key in `~/.bees/config.json`. See Named Resolver Registry in `docs/architecture/configuration.md` for full details.

Each hive may optionally restrict which resolvers are valid via the `allowed_resolvers` config key. Resolution fails with an error if the entry's resolver name is not in the hive's `allowed_resolvers` list.

---

## 15. Index Generation

### 15.1 Output

`{hive_root}/index.md` — overwritten on each generation.

### 15.2 Structure

```markdown
# Ticket Index

*Generated: 2026-01-15 10:30:00*

```mermaid
graph TD
  b_abc["My Bee"]:::pupa
  b_xyz["Other Bee"]:::worker
  b_xyz --> b_abc
  click b_abc "b.abc/b.abc.md"
```

<details id="b-abc">
<summary>My Bee (b.abc) — pupa</summary>

<details>
<summary>Tasks</summary>

- [My Task](b.abc/t1.abc.de/t1.abc.de.md) [t1.abc.de] — worker

</details>
</details>

<details>
<summary>Tickets without parents</summary>
...
</details>
```

### 15.3 Mermaid Dependency Graph

- Nodes: bee-level tickets only
- Edges: `up_dependencies` between bees
- Node CSS classes map to status: `larva`, `pupa`, `worker`, `finished`, `failed`
- Click directives link to ticket files
- Only included if dependency edges exist
- Disabled globally via `mermaid_charts: false`
- Also generated per-parent for child-tier dependency edges

### 15.4 Ordering

Topological sort by `up_dependencies`. Ties broken by natural sort on title.

### 15.5 Rendering Rules

- Bee with children → `<details>` with `id` attribute
- Bee without children → `<div>` with plain markdown link
- Empty parents show tier-aware message (e.g. "*No epics*")
- Unparented tickets under separate "Unparented Tickets" section
- Zero tickets: only `# Ticket Index` header + timestamp
- Link format: `[title](relative-path) [ticket-id]` — hierarchical paths

### 15.6 Staleness Check

An index is stale when any ticket file's modification time is newer than the `index.md` file's modification time.

### 15.7 generate_index

Parameters: optional `hive`

- With `hive`: normalizes the name and generates for that registered hive only, including a foreign scope's hive for a write queen. An unresolved name returns `hive_not_found` without writing an index.
- Without: generates for all hives in the caller's matching scopes; queen elevation does not broaden this collection. If no scope matches the caller (including no config file), returns `no_matching_scope`. A matched scope with no hives succeeds without writing.
- Writes only to registered hive roots. Unmatched-scope errors name the caller's directory (the resolved MCP root, not the server's working directory).

Returns: `{status: "success", skipped_hives: []}` (the markdown is written to each hive's `index.md`, not returned)

Errors: `hive_not_found`, `no_matching_scope`, `index_error` (generation failure). The CLI `generate-index` uses the same results and exits 1 on error.

---

## 16. Undertaker (Archival)

### 16.1 Manual Archival

Parameters: `hive` (required), exactly one of `query_yaml` or `query_name`

Process:
1. Execute query to get candidate tickets
2. Filter to bees only (non-bee tickets → `skipped` list)
3. **Phase 1 (atomic)**: move each bee's directory into the cemetery. Every bee is located and checked before the cemetery is created or anything moves; the run fails with no bee moved if a bee's directory is missing, holds another hive, or its cemetery target is or lies inside another hive, or already exists (for example an earlier archived bee that kept the same plain ID name, since bee IDs are unique only within the live hive). A target that appears after that check is refused at that bee's move, so a bee is never nested inside another
4. **Phase 2 (best-effort rename)**: within cemetery, rename directories and files from `{shortID}` to `{guid}` format

Cemetery layout: each archived ticket keeps its place in its bee's directory tree, at `{tier}.{guid}/{tier}.{guid}.md` nested under its parent's directory (e.g. `cemetery/b.{guid}/t1.{guid}/t1.{guid}.md`). A ticket whose rename is skipped (no guid, an unreadable ticket, or a failed rename) keeps its plain ID name, as do the tickets of bees moved by a run whose phase 1 then fails, since phase 2 does not run

Returns: `{status, archived_count, archived_guids, skipped}`

Errors:
- Both `query_yaml` and `query_name` → `conflicting_params` from the core; the CLI rejects both options as a usage error (exit 2). Neither query input → `invalid_query` JSON from the core (CLI exit 1).
- Unknown target hive or no visible hives → `hive_not_found`. An unknown or out-of-scope `hive=` term in either query input also returns `hive_not_found`, listing available hive keys (CLI exit 1); nothing moved (§12.2).
- Named query missing → `query_not_found`; named query outside the current scope → `query_out_of_scope`.
- Query parsing or validation failure → `parse_error`; query execution failure → `execution_error`. Nothing moved.
- Phase 1 preflight refusal: bee directory not found → `ticket_not_found`; a move that would carry or enter another hive, or a cemetery target that already exists → `execution_error`. The error names the bee and the cause; nothing moved.
- Phase 1 move failure (including a cemetery target that appeared after the check) → `execution_error` naming the bee; bees moved earlier in the run stay moved. Phase 2 does not run.

### 16.2 Scheduled Archival (HTTP Mode Only)

Per-hive configuration in `undertaker_schedule`, inside the hive's entry under `scopes` → `<scope pattern>` → `hives` → `<hive>` (see §6.2):
```json
{
  "interval_seconds": 3600,
  "query_yaml": "{stages: [[status=finished]]}",
  "query_name": null,
  "log_path": "/path/to/log"
}
```

- `interval_seconds`: required positive int
- `query_yaml` OR `query_name` required (not both)
- Query hive terms follow §12.2: an unknown or out-of-scope `hive=` returns `hive_not_found` and archives nothing; `hive~` with no match succeeds empty.
- Background daemon thread
- After each successful run: regenerates index for the hive
- **Only active in HTTP mode** (not stdio, not CLI): `bees serve --http` starts it for the hives in the scopes matching the directory the server is launched from

### 16.3 Archived Ticket Exclusion

Cemetery contents are excluded from ordinary ticket reads and modifications, queries, linting, indexing and live path resolution via positive-match traversal (the live filesystem scanner only enters directories matching ticket ID patterns). The location-only exception covers the seven CLI commands and MCP tools in §2.4. They can add optional top-level `archive_hints` for initially unresolved explicit target IDs, with the fields and ordering in §8.2. Archived bees and children match by original ticket ID, Long-Form ID (tier prefix plus a dot and its 32-character GUID), or bare GUID, including files whose archive rename was skipped. Each hint lists every matching registered hive name and absolute file path, including multiple matches within or across hives. No matches means no key. Live or reused-live IDs take precedence, including live children rejected by move/clone and targets whose later operation fails; relationship IDs get no hints. No archived frontmatter or body is returned and no archive file is changed; open the reported files directly.

Search is command-specific. `show-ticket` uses its live-lookup collection: the caller's matching scopes, or all scopes for a queen. Named-hive update/delete/append/edit search only that hive. Without a hive name, those writes and destination-free clone use their current configuration view; a write queen in its original view also searches applicable accessible foreign hives from its by-ID lookup, skipping missing or unreadable foreign hives. An active owning-scope view stays narrowed to its merged inherited hives. Move and clone with a destination search the core's full configuration view (the destination's view for a write queen), including visible sibling and inherited hives, without expanding to all queen scopes. Archives outside the selected hives get no hint. Request-wide failures get no hints; clone's no-visible-hives `bee_not_found` also gets none. Existing validation and source/destination error precedence stays unchanged.

---

## 17. Move Bee

### 17.1 Parameters

- `bee_ids`: list of bee ticket IDs to move
- `hive`: destination hive, display name or normalized name
- `force`: boolean (default false)

### 17.2 Behavior

- Only bee tickets can be moved (non-bees → `failed`)
- Cemetery is never a valid destination
- Source and destination must be in the same scope
- Moves entire directory tree (including child subdirectories)
- Bee whose directory holds another hive (a directory with its own `.hive/`, or a registered hive root) → `failed`, not moved
- Ticket ID in frontmatter is unchanged after move
- Already in destination → `skipped`
- Not found → `not_found`
- One failure doesn't stop batch

### 17.3 Compatibility Check

When `force=false` (default):
1. Scans ALL specified bees and their subtrees for statuses and tier types
2. Validates against destination hive's config:
   - Status check: source statuses must be subset of destination's `status_values` (if configured)
   - Tier check: source tier types must be configured in destination's `child_tiers` (if configured)
3. If ANY bee fails compatibility, ALL are aborted

`force=true` bypasses all compatibility checks.

### 17.4 Response

```json
{
  "status": "success",
  "moved": ["b.abc"],
  "skipped": ["b.def"],
  "not_found": ["b.zzz"],
  "failed": [{"id": "t1.abc.de", "reason": "cannot move non-bee tickets"}]
}
```

Errors: `hive_not_found`, `cemetery_destination`, `compatibility_error`

Initially unresolved archived targets add optional top-level `archive_hints` as in §8.2: one entry per distinct matched input ID in first-input order, with `id` as supplied, a `message` explaining archive locations and direct-file access, and `matches` listing every registered `hive` name and absolute file `path` in hive search order then path order. The key is absent without matches. Bees and children match by ticket ID, Long-Form ID or bare GUID, including skipped archive renames.

The completed report retains `status: success`, CLI exit 0 and all four lists. An archived bee ticket ID stays in `not_found`; an archived child ticket ID stays in `failed` with `cannot move non-bee tickets`. A hinted Long-Form ID or bare GUID stays in `failed`, with its `malformed ticket ID` reason replaced by the hint's `message`. Append exactly ` Only bee tickets can be moved.` to that reason when any match is a child; the suffix never enters `archive_hints.message`.

Search uses the core's configuration view (the destination's view for a write queen), including sibling and inherited hives visible there. Only explicit targets absent before any move qualify; live or reused-live IDs and live children get no hint, even if their later move fails or a requested parent moves them. Relationship IDs are not targets. All-live calls do not scan cemeteries. Whole-call failures and unmatched inputs keep their existing answers without hints. No archived contents are returned and no archive files are changed; open the reported files directly.

---

## 18. Clone Bee

### 18.1 Parameters

- `bee_id`: single bee ticket ID to clone
- `hive`: optional destination hive (default: same hive)
- `force`: boolean (default false)

### 18.2 Behavior

- Only bee tickets (b. prefix) can be cloned
- Source and destination must be in the same scope
- Compatibility pre-check (unless `force=true`): same as move

Process:
1. Collect source tree in parent-before-children order
2. Generate new root bee ID
3. Generate new child IDs (preserving hierarchy)
4. Build ID remapping table (old → new)
5. For each ticket: remap `parent`, `children`, `up_dependencies`, `down_dependencies` to new IDs
6. Preserve external references (to tickets outside the subtree) unchanged
7. Copy: `title`, `status`, `tags`, `priority` (every ticket at every tier; unset stays unset), `reference_materials` (root only), `description`
8. Generate new: `id`, `guid`, `created_at`, `schema_version`
9. Write each ticket file

Root bee write failure: fatal, entire operation fails
Child write failures: non-fatal, recorded in `failed` list

### 18.3 Response

```json
{
  "status": "success",
  "ticket_id": "b.xyz",
  "written": 3,
  "failed": []
}
```

Errors: `invalid_source_type` (non-bee ID), `bee_not_found`, `clone_write_error`, `compatibility_error`, `hive_not_found` (unregistered destination), `cross_scope_error`

An initially unresolved archived source adds optional top-level `archive_hints` with the fields, match ordering and three ID forms in §17.4 and §8.2, for bees and children alike. The single input has one hint entry when matched, and no key otherwise. This does not make clone succeed: it retains `status: error` and CLI exit 1. An archived bee ticket ID keeps `bee_not_found` and its original message. An archived child ticket ID, Long-Form ID or bare GUID keeps `invalid_source_type`; only its message becomes the hint's `message`, followed by exactly ` Only bee tickets (b. prefix) can be cloned.` when any match is a child. The suffix never enters `archive_hints.message`; all other fields stay unchanged.

With a destination, search uses the core's full configuration view (the destination's view for a write queen), including visible sibling and inherited hives. Without one, it uses the current view and the shared no-hive-name selection, including applicable accessible foreign hives for a write queen in its original view (§16.3). Only the initially unresolved explicit source qualifies; live/reused-live sources, live children, generated IDs and relationship IDs get no hints. All-live calls do not scan cemeteries. Request-wide failures, including an invalid destination, and `bee_not_found` with no visible hives get no hint. Early source errors retain precedence even when the destination is invalid; hint selection never substitutes a destination error. Unmatched inputs and failures after live source discovery keep their answers. No archived contents are returned and no archive files are changed; open the reported files directly.

---

## 19. Linter / Sanitizer

### 19.1 sanitize_hive

Runs the linter with `auto_fix=True` on all tickets in the specified hive.

Returns:
```json
{
  "status": "error",
  "is_corrupt": true,
  "fixes_applied": [
    {"ticket_id": "b.abc", "fix_type": "add_child", "description": "..."}
  ],
  "errors_remaining": [
    {"ticket_id": "b.abc", "error_type": "disallowed_field", "message": "...", "severity": "error"}
  ]
}
```

- `fixes_applied` lists only fixes written to disk. A fix whose ticket write fails is left out and reported in `errors_remaining` as `fix_not_applied`.
- Each unloadable ticket file in the target hive produces a `ticket_load_failure` error, including an unloadable copy of an otherwise readable ID. `ticket_id` is the filename stem; `message` names the file path and original load error. Such failures return `status: error`, `is_corrupt: true` and CLI exit 1 on every run until repaired. An unrelated unloadable file in another in-scope hive does not by itself make the target corrupt; references to it are reported as described below.
- A hive nested inside the hive's directory (a subdirectory with its own `.hive/`, or the root of a hive registered in any scope) is left alone: its tickets are not scanned, fixed, moved or removed.
- Ticket files inside another ticket's folder, under a directory that is not a ticket (e.g. a test fixture without a `.hive/`, holding a copy of a hive's tickets), and not belonging to that ticket or one of its ancestors, are left alone the same way: they are not scanned, fixed, moved or removed, and sanitize reports one `foreign_ticket_subtree` warning per directory. A fixture with its own `.hive/` is a nested hive and gets no warning. A hive ticket hand-moved into such a directory is moved home when its parent lists it as a child; one nobody claims stays there, skipped. A reference from any hive in scope to a ticket found only in such a directory is reported as dangling and never cleared.

### 19.2 Linter Validation Rules

| Error Type | Severity | Auto-fixable | Description |
|------------|----------|-------------|-------------|
| `ticket_load_failure` | error | No | One per target-hive ticket file that could not be loaded; message names its path and original load error; repair manually |
| `invalid_id` | error | No | ID format doesn't match regex |
| `path_id_mismatch` | error | No | Directory/filename doesn't match ticket ID |
| `duplicate_id` | error | No | Same ID in multiple files (marks report corrupt) |
| `multiline_title` | warning | No | Title contains `\n` or `\r` |
| `invalid_schema_version` | error | No | Not valid semver |
| `missing_date` | warning | No | `created_at` null or missing |
| `invalid_date_format` | warning | No | `created_at` not parseable ISO 8601 |
| `missing_guid` | error | Yes (generates) | No GUID field |
| `invalid_guid_length` | error | No | Not 32 chars |
| `invalid_guid_charset` | error | No | Invalid chars |
| `invalid_guid_prefix` | error | No | Doesn't start with short_id |
| `disallowed_field` | error | No dedicated fix | Only `owner`, `description`, `created_by`, `updated_at`, `bees_version`, `ticket_status` in frontmatter; other unknown keys are not flagged. Any ticket rewrite drops both kinds of keys (§3.2) |
| `invalid_field_type` | error | No | Status not string; `reference_materials` invalid format; `priority` present but not an integer (string, float, boolean, list, or an explicit null or empty value) |
| `invalid_status` | error | No | Status not in configured `status_values` |
| `unknown_tier` | error | No | Undefined tier type for hive |
| `invalid_tier_parent` | error | No | Parent is wrong tier for child |
| `bee_has_parent` | error | No | Bee has a parent, although bees must be at the hive root |
| `parent_id_mismatch` | error | No | Child's frontmatter parent is missing, null, empty or contradicts the parent encoded in its ID; message names both parents and the required correction, plus an off-ID-path file location when present |
| `orphaned_ticket` | error | Backlink only | Child references missing parent, or existing parent omits child from `children`; only the missing backlink is auto-fixed |
| `dangling_parent` | error | No | Parent missing, found only in a foreign subtree, or known to have an unloadable file; never cleared, and directory enforcement skips the child |
| `invalid_parent_id` | error | No | Parent field has invalid format |
| `invalid_child_id` | error | No | Child ID format invalid |
| `invalid_child_type` | error | No | Child type doesn't match tier expectations |
| `invalid_dependency_id` | error | No | Dependency ID format invalid |
| `cross_type_dependency` | error | No | Dependency between different ticket types |
| `dangling_dependency` | error | Conditional* | Dependency missing, found only in a foreign subtree, or known to have an unloadable file |
| `orphaned_dependency` | error | Yes | Upstream missing down_dep backlink |
| `missing_backlink` | error | Yes | Downstream missing up_dep backlink |
| `dependency_cycle` | error | No | Circular dependency chain |
| `hierarchy_cycle` | error | No | Circular parent-child chain |
| `cross_hive_move_blocked` | error | No | Directory enforcement would move a ticket into or out of a nested hive, carry a nested hive along with the ticket's directory, or move it into an existing target directory that holds one; nothing is moved |
| `move_target_conflict` | error | No | Directory enforcement would carry a discovered ticket off its existing ID path, overwrite an entry the existing target directory already holds, move into a target that is a symlink or not a directory, or nest the target inside the ticket's own directory; nothing is moved |
| `directory_enforcement_failed` | error | No | A directory move failed partway, e.g. an entry name was taken in the target during the merge; nothing is overwritten or deleted, a ticket left behind is moved later in the run or on the next run, and a non-ticket file left behind stays until moved by hand |
| `foreign_ticket_subtree` | warning | No | A directory in another ticket's folder holds ticket files that the linter treats as foreign to this hive, not claimed by the folder's ticket or its lineage (e.g. a test fixture); one warning per directory, naming up to five IDs; the tickets are skipped and left untouched |
| `fix_not_applied` | error | No | An auto-fix's ticket write failed, or an earlier write of that ticket failed in the same run (it is not written again); the fix is not in `fixes_applied` |
| `hive_load_failure` | — | No | Whole-hive scan failed; disables scope-map missing-reference checks and removal, while preserving known unloadable references |

*Conditional: `dangling_dependency` is auto-fixed only when `auto_fix_dangling_refs: true` in global config and the ID is genuinely absent. The option affects only dependency links; a child's parent is never cleared. References found only in a foreign subtree or known to have an unloadable file in any scanned in-scope hive are never cleared. Each parent or dependency reference to an unloadable ID is an error naming the referenced ID, failed path and original load error, and stating "not cleared", even if another copy is readable. A per-file failure does not prevent cleanup of unrelated genuinely absent dependency IDs.

### 19.3 Auto-Fix Categories

1. **Directory structure enforcement** (always enabled): moves misplaced ticket directories to correct location based on valid frontmatter `parent` links, checking parents before their children, merging into an existing target directory and never deleting anything (a ticket misplaced inside its own expected directory is moved up, not lost; a parent misplaced inside its child's directory moves out first, and both settle in one run); never into or out of a nested hive, carrying one along, or into an existing target directory that holds one; never touches a foreign subtree (ticket files in another ticket's folder under a non-ticket directory), which moves along with its owner
2. **Bidirectional field repair** (when `auto_fix=True`): `add_child`, `add_down_dependency`, `add_up_dependency`. Neither `add_child` nor `move_directory` follows a parent link flagged `parent_id_mismatch`, `bee_has_parent` or `invalid_tier_parent`. Parent and dependency backlink repair skips referenced IDs with an unloadable copy, even if another copy is readable.
3. **Dangling dependency removal** (when `auto_fix_dangling_refs: true`): `remove_dangling_dependency`. A dangling child parent is reported with the same error as when the option is off; the parent is preserved and the child is not moved.

Directory enforcement skips an ID with an unloadable copy and its descendants through `parent` links, even if another copy is readable. Invalid parent links also block enforcement for descendants. Before moving any directory, sanitize refuses a move that would carry a discovered ticket off its existing ID path, including a ticket carried inside an ancestor's directory. It reports `move_target_conflict` naming the protected file and moves nothing.

### 19.4 Source of Truth

Frontmatter (`parent`, `children`) describes relationships; a child's immutable parent is encoded in its ID (§4.4). The linter auto-corrects filesystem misplacements when the parent link agrees with that ID and the tier rules. A missing, null, empty or contradictory child parent produces `parent_id_mismatch` on every run; sanitize never rewrites it or reports the hive clean while the error remains. Restore `parent:` to the ID-encoded parent manually. If the file has already been moved off its ID path, the message names its current and expected paths; restore its location manually too. Sanitize does not auto-repair that damage.

An unloadable ticket's relationships cannot be inferred from its absence in the loaded-ticket map. Repair the file manually, then run sanitize again to resume validation and repairs involving it. Sanitize keeps reporting its load failure until it becomes readable and never reports the target hive clean while that failure remains. The asymmetric `children` policy is unchanged: a listed child that cannot be loaded is not removed from the list or given a new missing-child error.

---

## 20. Filesystem Watcher

### 20.1 Behavior

- Watches all configured hive directories recursively
- Triggers on `.md` file changes (not `index.md`, not directories)
- 2-second debounce (configurable)
- On trigger: runs linter with `auto_fix=True` on all hives → regenerates all indexes
- Rapid changes cancel and reschedule the pending timer. Events arriving during a regeneration keep their pending timer when that run finishes, so later events can still reset the quiet period.
- Thread-safe

### 20.2 Activation

- No CLI command or flag starts the watcher: `bees serve` has no watcher flag, and neither `bees serve --stdio` nor `bees serve --http` runs it
- The only entry point is `start_watcher()` in `src/watcher.py`, which nothing in the CLI or MCP server calls; when called, it runs in the foreground until interrupted
- Without the watcher, lint with `sanitize_hive` (`bees sanitize-hive`) and regenerate indexes with `generate_index` (`bees generate-index`); HTTP mode also regenerates a hive's index after each scheduled undertaker run (§16.2)

### 20.3 Error Handling

- Errors logged; state cleaned
- Per-hive isolation: one hive failure doesn't stop others
- Nonexistent hive paths silently skipped

Error: `"No hives configured"` if no hives in config

---

## 21. Caching

### 21.1 Overview

The system maintains an in-memory cache of parsed tickets, keyed by ticket ID. Each cache entry stores the file's signature (path, device, inode, size, and nanosecond modification time), path, and parsed ticket data. The signature is left empty when the file was modified within the last 3 seconds of being read.

### 21.2 Cache Behavior

- **Read**: if the file's signature hasn't changed since caching, return the cached ticket; otherwise re-read and re-parse
- **Recently modified files**: a file modified within the last 3 seconds is re-read on every lookup until it is older, because a same-size write within one timestamp tick can leave the signature unchanged
- **Write**: evict the cache entry after a successful write (never populate cache during writes)
- **Delete**: evict the cache entry after deletion
- **Move**: evict the cache entry after a ticket is moved

### 21.3 Lifecycle

- Empty on startup (no pre-warming)
- Lazy-populated on first read of each ticket
- No size-based eviction: entries retained for lifetime of the server process
- Query pipeline loads all tickets fresh (bypasses cache) to ensure consistency

---

## 22. CLI Interface

### 22.1 General Behavior

- All output: JSON to stdout
- Exit codes: 0 = success, 1 = error, 2 = usage/argument error
- Errors are JSON to stdout (never to stderr, never tracebacks)
- Usage/argument errors carry `error_type: usage_error` and exit 2, including unknown flags or subcommands, missing required arguments, invalid choices, mutually exclusive options and malformed JSON arguments. Invoking `bees` without a subcommand is the same JSON usage error, with message "a subcommand is required".
- Flags must be spelled in full; prefixes return a JSON `usage_error` on stdout, exit 2 and write nothing.
- Each flag may be given at most once per command, except `-h`/`--help` and `-V`/`--version`; a repeat, as `--flag value` or `--flag=value`, returns a JSON `usage_error` on stdout naming the flag, exit 2, and reads or writes nothing (give several IDs as one `--ids A B`).
- Outside `serve`, combining `--config` and `--test-config` returns `usage_error`, exit 2 and empty stderr, with message "Error: --config and --test-config are mutually exclusive.". `serve` retains its startup behavior: this conflict prints that message on stderr and exits 1; no transport flag prints usage and exits 2 (see §23.1).
- All commands resolve repo root from CWD
- Flags on every subcommand, given after the subcommand name: `--config <path>`, `--test-config [<json|path>]`

### 22.2 Error Response Format

```json
{"status": "error", "error_type": "snake_case_string", "message": "Human readable"}
```

CLI argument errors use `usage_error` (exit 2), including malformed JSON. CLI JSON list-shape errors use `invalid_argument` (exit 1), such as a non-list value supplied to `--tags`. Both errors put the JSON response on stdout with empty stderr.

### 22.3 Complete Command List

| Command | Key Arguments |
|---------|--------------|
| `create-ticket` | `--ticket-type --title --hive [--body \| --body-file --parent --children --up-deps --down-deps --tags --status --priority --reference-materials]` |
| `show-ticket` | `--ids ID [ID ...] [--match REGEX]` |
| `update-ticket` | `--ids ID [ID ...] [--title --body \| --body-file --status --priority --tags --up-deps --down-deps --reference-materials --add-tags --remove-tags --hive]` |
| `append-ticket-body` | `(--ticket-id ID or --ids ID) (--chunk \| --chunk-file) [--line] [--hive]` |
| `edit-ticket-body` | `(--ticket-id ID or --ids ID) (--old TEXT or --old-file PATH) (--new TEXT or --new-file PATH) [--replace-all] [--hive]` |
| `delete-ticket` | `--ids ID [ID ...] [--hive]` |
| `get-types` | (none) |
| `set-types` | `--scope [--hive] [--child-tiers JSON] [--unset]` |
| `get-status-values` | (none) |
| `set-status-values` | `--scope [--hive] [--status-values JSON] [--unset]` |
| `add-named-query` | `--query-name --query-yaml [--scope global\|repo]` |
| `execute-named-query` | `--query-name` |
| `execute-freeform-query` | `--query-yaml` |
| `list-named-queries` | (none) |
| `delete-named-query` | `--query-name` |
| `colonize-hive` | `[--name] --path [--child-tiers JSON] [--scope PATTERN] [--description TEXT] [--status-values JSON] [--allowed-resolvers JSON]` |
| `list-hives` | (none) |
| `abandon-hive` | `--hive [--scope PATTERN]` |
| `rename-hive` | `--old-name --new-name [--no-rename-folder] [--description TEXT]` |
| `sanitize-hive` | `--hive` |
| `generate-index` | `[--hive]` |
| `undertaker` | `--hive [--query-yaml \| --query-name]` |
| `move-bee` | `--ids ID [ID ...] --hive DEST [--force]` |
| `clone` | `--bee-id ID [--hive DEST] [--force]` |
| `serve` | `[--stdio \| --http] [--host] [--port] [--config] [--test-config]` |
| `sting` | (none) |
| `setup claude cli` | `[--project] [--remove]` |

### 22.4 JSON Argument Passing

List and dict arguments are passed as JSON strings on the command line:
```bash
bees create-ticket --ticket-type bee --title "My Bee" --hive "Test Hive" \
  --tags '["urgent","backend"]' --reference-materials '[{"value":"src/main.py"}]'
```

---

## 23. MCP Server

### 23.1 Server Details

- Server name: `"bees"`
- Protocol: MCP (Model Context Protocol)
- Transports: stdio (`bees serve --stdio`) or HTTP (`bees serve --http`); `bees serve` with neither flag prints usage and exits 2
- HTTP default: `127.0.0.1:8000` (configurable via `http.port` in config or `--port` flag)
- Every tool except `health_check`, `set_resolver`, `get_resolvers` and `update_config` accepts an optional `repo_root` parameter. Those four take no `repo_root`: they act only on the server's own state or the global config (`~/.bees/config.json`)
- MCP server dependencies should not be required for CLI-only usage

### 23.2 Repo Root Resolution (MCP)

The MCP server needs to know which repository the caller is working in, so it can find the right scope and hives.

1. **Roots-enabled clients** (e.g., Claude Desktop, Claude Code, OpenCode): The server requests roots and bounds the request to five seconds, even when `repo_root` is supplied. It reads the first root URI, strips the `file://` prefix, and uses that root, never the explicit parameter, when the reply arrives in time. Each successful, non-empty reply replaces the remembered root for that MCP session. On timeout, the server logs a warning and uses that session's latest successful root, still ahead of `repo_root`. Remembered roots end with their session and are never shared between sessions, including on a shared HTTP server. A late reply is discarded without changing the remembered root or ending the session, though the MCP SDK may log an unknown-request-ID error. When a write tool (`create_ticket`, `update_ticket`, `append_ticket_body`, `edit_ticket_body`, `delete_ticket`, `move_bee`, `clone_bee`, `set_types`, `set_status_values`, `colonize_hive`, `abandon_hive`, `rename_hive`, `sanitize_hive`, `generate_index`, `undertaker`, `add_named_query`, `delete_named_query`) gets a `repo_root` that is not the same folder as the client root it would use, live or remembered, it refuses with `repo_root_mismatch`, naming both folders, and writes nothing. The same folder means both paths resolve to one absolute folder, following symlinks; a subfolder, a parent folder, a relative path or a `file://` string is a different folder, as is any root the client lists after its first, and an empty `repo_root` counts as omitted. Queen repos are refused the same way; a queen still reaches another scope's hives by naming the hive, which is unchanged. Read tools still use the client root, as above.
2. **No client root available** (unsupported Roots, empty roots, a timeout with no earlier successful root in this session, or a handled protocol error): The caller must pass `repo_root` explicitly for tools that require a root. If omitted, the server returns an error instructing the client to supply `repo_root` and identifying the cause: no advertised Roots support, no roots returned, a roots request error, or a timeout with no earlier root. Remembered roots are used only on timeout. Clients without Roots support are not sent a roots request. The exception is `colonize_hive`: if neither the Roots Protocol nor `repo_root` gives a repo root, it uses the hive path itself as the repo root. It does the same when the hive path lies outside the resolved repo root.

### 23.3 Complete MCP Tool List

| MCP Tool | CLI Equivalent | Notes |
|----------|---------------|-------|
| `health_check` | — | Returns the server status (`healthy` or `stopped`), `server_running`, `ready`, `name`, and `version` (the installed `bees-md` package version, or `unknown` if its metadata is unavailable) |
| `create_ticket` | `create-ticket` | |
| `update_ticket` | `update-ticket` | A sentinel distinguishes omitted fields from explicit null; null `body` returns `invalid_argument` without writes, while omitted `body` stays unchanged. Use `body=""` to clear in single mode; optional `archive_hints` preserves single/batch outcomes (§8.3) |
| `append_ticket_body` | `append-ticket-body` | Appends to a live ticket's body; missing targets keep `ticket_not_found`, with optional `archive_hints` (Appendix E) |
| `edit_ticket_body` | `edit-ticket-body` | Exact find-and-replace within a live ticket body; optional replace-all and optimistic concurrent-change check; archived targets keep `ticket_not_found` with optional `archive_hints` (Appendix E) |
| `delete_ticket` | `delete-ticket` | Accepts single ID or list; optional `archive_hints` preserves their distinct outcomes (§8.4) |
| `show_ticket` | `show-ticket` | Optional `match` replaces `body` with regex `matches`; returns `{tickets, not_found, errors}` with optional `archive_hints` for matching archived input IDs (§8.2) |
| `get_types` | `get-types` | |
| `set_types` | `set-types` | |
| `get_status_values` | `get-status-values` | |
| `set_status_values` | `set-status-values` | |
| `colonize_hive` | `colonize-hive` | |
| `list_hives` | `list-hives` | |
| `abandon_hive` | `abandon-hive` | Optional `scope` (exact scope key) picks the scope to abandon from; the caller's root still applies to the queen write check |
| `rename_hive` | `rename-hive` | |
| `sanitize_hive` | `sanitize-hive` | |
| `add_named_query` | `add-named-query` | |
| `execute_named_query` | `execute-named-query` | |
| `execute_freeform_query` | `execute-freeform-query` | |
| `delete_named_query` | `delete-named-query` | |
| `list_named_queries` | `list-named-queries` | |
| `generate_index` | `generate-index` | On success returns `{status, skipped_hives: []}`; errors in §15.7 |
| `undertaker` | `undertaker` | |
| `move_bee` | `move-bee` | `force: bool = False`; optional top-level `archive_hints` for unresolved archived targets (§17.4) |
| `clone_bee` | `clone` | `hive: str\|None`, `force: bool = False`; initial source errors may include optional top-level `archive_hints` (§18.3) |

### 23.4 HTTP-Specific Features

- Health check endpoint: `GET /health`
- Undertaker scheduler (background thread)
- Port: defaults to `config["http"]["port"]` or 8000; `--port` flag overrides

### 23.5 Stdio-Specific Behavior

- All logs redirected to `~/.bees/mcp.log` (stdout reserved for JSON-RPC)
- No undertaker scheduling
- `--config` flag for custom config path

---

## 24. Sting / Hook System

### 24.1 Sting Command

`bees sting` — intended to run as a Claude hook (SessionStart, PreCompact).

Logic:
1. Check if CWD is in a bees-managed scope → if not, exit 0 silently
2. Scan Claude config locations for bees MCP server entry → if found, exit 0 silently
3. If no MCP detected: print CLI reference to stdout and exit 0

The CLI reference documents `show-ticket --match` for regex body matching with unchanged ticket fields and per-ID no-match errors. It lists every ticket command; the integration commands `sting`, `setup` and `serve` are left out. It also includes a query quick reference: both one-line flow-style `--query-yaml` examples, what `report` changes in the result, the reportable fields (including `priority`), the non-reportable fields (`body`, `reference_materials`, read with `show-ticket`), and the priority search terms. The examples, field lists and priority terms come from the same constants as `execute-freeform-query -h`.

MCP entry detection regex: `(?i)(?:^|[-_])bees(?:$|[-_])` (matches `bees`, `bees-mcp` but not `frisbees`)

Claude config scan locations:
- `~/.claude.json` (global `mcpServers` + per-project)
- `<repo>/.mcp.json`
- `~/.claude/settings.json`
- `<repo>/.claude/settings.local.json`

### 24.2 Setup Claude CLI

`bees setup claude cli [--project] [--remove]`

Installs hook entries:
```json
{
  "hooks": {
    "SessionStart": [{"hooks": [{"type": "command", "command": "bees sting"}]}],
    "PreCompact": [{"hooks": [{"type": "command", "command": "bees sting"}]}]
  }
}
```

- Default target: `~/.claude/settings.json`
- With `--project`: `<cwd>/.claude/settings.local.json`
- `--remove`: removes the hooks; **idempotent** (removing when not present → success)
- Re-running install when already present → success, no duplicates

---

## 25. Error Type Reference

### 25.1 Ticket Operations

| Error Type | When |
|------------|------|
| `ticket_not_found` | Ticket ID doesn't exist |
| `invalid_ticket_type` | Type not configured for hive |
| `invalid_ticket_id` | ID format doesn't match regex or path traversal attempt; show-ticket uses `archived_ticket` instead for a matching archived Long-Form ID or bare GUID |
| `archived_ticket` | show-ticket's `errors` entry for a hinted archived Long-Form ID or bare GUID; `reason` is its archive hint's `message` (§8.2) |
| `invalid_title` | Empty or whitespace-only title |
| `invalid_argument` | Invalid edit text (empty old, missing/ambiguous match, or over-cap argument); also invalid update body input (§8.3) |
| `concurrent_modification` | Ticket file changed or disappeared before a guarded body edit's rename; reread and retry |
| `invalid_dependency` | Dependency ticket doesn't exist |
| `circular_dependency` | Adding dep would create a cycle |
| `invalid_parent` | Parent wrong type or doesn't exist |
| `invalid_status` | Status not in configured `status_values` |
| `invalid_priority` | `priority` is not an integer or null (boolean, float, and string rejected; CLI `--priority` not an integer literal or `null`) |
| `invalid_source_type` | Clone non-bee ID |
| `bee_not_found` | Clone target doesn't exist |
| `clone_write_error` | Root bee write failed during clone |
| `compatibility_error` | Move/clone to incompatible hive |

### 25.2 Hive Operations

| Error Type | When |
|------------|------|
| `hive_not_found` | Hive name not registered. When no scope matches the caller's directory, the message names that directory, says no scope matches it, and hints to register a scope for it or use a wildcard scope over its parent |
| `scope_not_found` | `abandon_hive` `scope` is not a key in the config |
| `duplicate_name_error` | Colonize duplicate name |
| `name_conflict` | Rename to existing name |
| `validation_error` | Name normalizes to empty |
| `path_conflict` | Rename target directory exists |
| `nested_hive` | Folder rename of a hive whose folder holds another hive |
| `folder_rename_error` | OS error during rename |
| `filesystem_error` | identity.json write failure |
| `config_error` | Config save failure |
| `cemetery_destination` | Move to cemetery |
| `list_hives_error` | Error listing hives |

### 25.3 Query Operations

| Error Type | When |
|------------|------|
| `query_not_found` | Named query doesn't exist (includes `available_queries`) |
| `query_out_of_scope` | Query exists in different repo's scope |
| `query_name_conflict` | Name already exists (includes `conflict_level`, `conflict_location`) |
| `invalid_scope` | Scope not `global`, `repo_scope`, or `repo` |
| `scope_not_found` | No matching scope for repo |
| `invalid_query` | Empty query name, or undertaker called without either `query_yaml` or `query_name` |
| `parse_error` | Invalid YAML, query structure, or `report` list (§12.7) |
| `execution_error` | Query execution failure; undertaker also uses it for refused or failed archive moves (§16.1). Preflight refusal moves nothing; a failure during the moves leaves earlier moves in place |

### 25.4 Config Operations

| Error Type | When |
|------------|------|
| `config_load_error` | Config publication or selected revision claim is malformed or unreadable |
| `config_conflict` | Config transaction retry budget exhausted without committing the mutation; also used for overlapping hive definitions, distinguished by the message |
| `config_hard_links_unsupported` | Filesystem cannot support the config commit; the mutation is not committed |
| `missing_hive_name` | Hive scope without hive name |
| `missing_status_values` | No values and not unset |
| `missing_child_tiers` | No tiers and not unset |
| `conflicting_params` | Mutually exclusive inputs supplied together: both value and unset=true, or both undertaker `query_yaml` and `query_name` |
| `invalid_status_values` | Empty string in values list |
| `invalid_child_tiers` | Invalid format |
| `no_matching_scope` | No scope matches repo; includes `generate_index` without a named hive (also when no config file exists), with a message naming the caller's directory |

### 25.5 Reference Materials Operations

| Error Type | When |
|------------|------|
| `missing_config` | Custom resolver without `resolved_root` |

### 25.6 Repo Root (MCP)

| Error Type | When |
|------------|------|
| `repo_root_mismatch` | A write tool's explicit `repo_root` is not the same folder as the roots client's root (live or remembered); nothing is written. Includes `client_root` and `repo_root` |

---

## 26. Integration Test Acceptance Criteria

The integration test suite lives at `b.qi9` in the testplans hive. It consists of 6 phases and 268 numbered test cases across 28+ test areas. A reimplementation is considered functionally equivalent if it passes all these tests.

### 26.1 Phase Structure

| Phase | ID | Tests | Description |
|-------|-----|-------|-------------|
| 1 | t1.qi9.8h | 1-3 | Installation & Environment |
| 2 | t1.qi9.w8 | 4-99 | CLI Exhaustive Tests (Part 1) |
| 3 | t1.qi9.de | 301-320 | Stdio MCP Server Tests |
| 4 | t1.qi9.4u | 321-360 | HTTP MCP Server Tests and installed-CLI body-edit parity |
| 5 | t1.qi9.h5 | 100-194 | CLI Exhaustive Tests (Part 2) |
| 6 | t1.qi9.kw | 195-208 | Resolver Registry Tests |

Phases 1, 2, 5 and 6 are numbered in order from 1; the LLM-run Phases 3 and 4 from 301, so adding a script-phase CLI test renumbers none of theirs.

### 26.2 Test Areas Summary

| # | Area | Key Features Tested |
|---|------|-------------------|
| 1 | Hive Management | colonize, list, rename (with/without folder), duplicate rejection |
| 2 | Tier Configuration | get/set/unset at global/repo/hive; inheritance |
| 3 | Ticket CRUD | create, show (single/bulk), update (all fields), delete (single/bulk/cascade), hierarchy sync, immutable parent, add_tags/remove_tags |
| 4 | Dependencies | up/down deps, bidirectional sync, delete_with_dependencies, default dangling |
| 5 | ID and GUID Validation | ID format per tier, charset exclusion, path traversal rejection, GUID format |
| 6 | Status Behavior | freeform default, sanitizer linting invalid status |
| 7 | Freeform Queries | filter by type/status/title/tag/hive, graph traversal |
| 8 | Named Queries | add (global/repo), execute, list, conflict rejection, delete |
| 9 | Reference Materials | reference_materials entries, custom resolver, per-entry resolution |
| 10 | Index Generation | all hives and specific hive |
| 11 | Undertaker | archive via YAML/named query, cemetery naming, exclusion |
| 12 | Move Bee | cross-hive, ID preserved, reject non-bee, skip-at-dest, compatibility, --force |
| 13 | Sanitizer | clean hive ok, auto-fix bidirectional, disallowed fields, parent/ID mismatches including null/empty parents, dangling parents preserved, auto_fix_dangling_refs for dependencies only |
| 14 | Error Handling | all errors as clean JSON (no tracebacks), correct error_types |
| 15 | Test Config Mode | ephemeral empty, inline JSON, file-based, never writes real config |
| 16 | Setup Command | install/remove sting hooks, global and project, idempotent |
| 17 | Sting Command | silent in MCP-detected mode, clean exit outside scope |
| 18 | Status Values | set/unset at all scopes, get mixed config, required/invalid validation |
| 19 | http.port Config | reads from config, --port overrides |
| 20 | list-named-queries | Bug fix regression |
| 21 | T9 Cap | t10+ rejected with clear error |
| 22 | ID Format Validation | excluded chars rejected, length per tier |
| 23 | ID Charset / Hierarchy | 3-level hierarchy, bidirectional parent/children, ID lengths |
| 24 | Fast Parser | search filters and graph traversals return correct results |
| 25 | Clone Bee | flat/tree clone, remapped refs, non-bee rejection, cross-hive, compatibility, --force |
| 26 | Uninstall | remove hooks, pipx uninstall |
| 27 | Priority | set on create, show (null when unset), change and clear (single and batch), every filter term including priority=none, report, named query, invalid values rejected, priority:N tags stay tags; CLI (Phase 2) and MCP over HTTP (Phase 4) |
| 28 | Ticket body edits | multiline section insertion, line replacement, explicit deletion, replace-all, missing/ambiguous matches without writes, literal backslashes versus real newlines, and old/new size boundaries; installed CLI and HTTP MCP (Phase 4, Tests 349-360) |

### 26.3 Cross-Cutting Test Requirements

Every integration test expects:
1. **Exit code 0 for success, 1 for errors, 2 for usage**
2. **JSON output to stdout** — never tracebacks, never errors to stderr
3. **Clean error format**: `{status: "error", error_type: "...", message: "..."}`
4. **Bidirectional consistency**: every relationship sync verified from both sides
5. **Failure boundaries**: verify each operation's documented failure boundary. A failed config transaction commits none of its attempted mutation; earlier filesystem effects or completed migration hops may remain (§6.6).
6. **Idempotent operations**: where stated (remove hooks, abandon absent hive is exception)

---

## Appendix A: File Paths

| Path | Purpose |
|------|---------|
| `~/.bees/config.json` | Published view of global config; readers also discover committed revisions (§6.6) |
| `<config>.revisions/<n>` | Permanent config revision claim; older payloads become small tombstones |
| `~/.bees/mcp.log` | MCP server log (stdio mode) |
| `~/.bees/server.log` | HTTP server log |
| `{hive_root}/.hive/identity.json` | Hive marker |
| `{hive_root}/{id}/{id}.md` | Ticket file |
| `{hive_root}/cemetery/` | Archived tickets |
| `{hive_root}/index.md` | Generated index |
| `{ticket_dir}/.{id}_{random}.md.tmp` | Temp file during atomic write |
| `<config parent>/.config.json.{random}` | Temp file during config publication |
| `<config>.revisions/.config.json.{random}` | Temp file for a config commit or tombstone |

## Appendix B: Constants

```
SCHEMA_VERSION = "0.1"
ID_CHARSET = "123456789abcdefghijkmnopqrstuvwxyz"  # 34 chars
GUID_LENGTH = 32
BEES_CONFIG_DIR = ".bees"
BEES_CONFIG_FILENAME = "config.json"
GLOBAL_SCHEMA_VERSION = "2.0"
```

## Appendix C: Excluded Directories During Traversal

The ticket filesystem scanner only enters directories matching ticket ID patterns. This implicitly excludes:
- `cemetery/`
- `.hive/`
- `evicted/`
- Any other non-ticket-ID directory

## Appendix D: Recommended Status Values

The project uses these statuses by convention (not enforced unless `status_values` configured):
- `larva`: Not completely documented. Not ready to work.
- `pupa`: Completely documented. Ready to work.
- `worker`: Work in progress.
- `finished`: Work completed.

## Appendix E: MCP Tool Descriptions

These are the descriptions exposed to MCP clients for each tool.

### `health_check`
Check the health status of the MCP server.

### `create_ticket`
Create a new ticket in a hive.

Pass only one dependency spelling per field. Both spellings are mutually exclusive and refused before writing, even for equal lists, empty lists, null or the exact lowercase text `null`. With either spelling, null or that exact text creates no dependencies; all other text is rejected. The advertised schema remains array-or-null.

Args:
- `ticket_type`: Tier type — "bee" (top-level) or a child tier by ID ("t1", "t2") or friendly name ("Task", "Epic"). Use get_types to see configured tiers.
- `title`: Short title for the ticket.
- `hive`: Hive to create the ticket in. Use list_hives to see available hives.
- `body`: Optional markdown body. Must be at most 10000 characters; for longer bodies use a short stub here and loop `append_ticket_body`. Literal \n and \t sequences are expanded to a newline and tab. Mutually exclusive with body_file.
- `body_file`: Path to a file whose UTF-8 contents are used as the body. Stored verbatim: escape sequences such as \n are not interpreted. Mutually exclusive with body. No size cap applies to file-sourced content.
- `parent`: Parent ticket ID. Required for child-tier tickets; omit for bees. The parent ticket's children field is updated automatically.
- `children`: Must be null or empty; non-empty lists return `invalid_children` before anything is written. Create children separately with `parent` set to this ticket's ID.
- `up_deps` / `up_dependencies`: Ticket IDs that must be resolved before this one; aliases.
- `down_deps` / `down_dependencies`: Ticket IDs that this one must be resolved before; aliases.
- `tags`: List of string tags.
- `status`: Freeform if no status_values are configured for the hive; otherwise must be one of the hive's configured values. Required when status_values are configured.
- `reference_materials`: Tracks external resources related to the ticket. A list of `{value, resolver?}` dicts. Only supported on bee (t0) tickets.
- `priority`: Integer priority, may be zero or negative; null or omitted means no priority. Must be an integer: a string (other than the exact text `null`, which means null), float, or boolean returns `invalid_priority`.

### `update_ticket`
Update one or more existing tickets.

Pass only one dependency spelling per field. Both spellings are mutually exclusive and refused before writing, even for equal lists, empty lists, null or the exact lowercase text `null`. Either spelling replaces the full list; null, that exact text or `[]` clears it, and omission preserves it. All other text is rejected; the advertised schema remains array-or-null.

Supports single update (ticket_ids as str) or batch update (ticket_ids as list[str]). Batch mode only allows status, priority, add_tags, and remove_tags — other fields are rejected.

Per ticket: `tags` full replace first, then `remove_tags`, then `add_tags`.
A tag in both `add_tags` and `remove_tags` ends up present.

An archived ticket's ID gets an `archive_hints` entry with its hive and file path. The optional top-level list is absent when no target matches an archive. Single misses keep `ticket_not_found`; batch misses stay in `not_found` without `hive`, or `failed` with it. Only a hinted named-hive batch's `malformed ticket ID` reason becomes its hint's message (§8.3); other outcomes and messages remain unchanged.

Args:
- `ticket_ids`: Ticket ID to update, or list of IDs for batch update.
- `title`: New title (single mode only).
- `body`: New markdown body (single mode only). Must be at most 10000 characters when provided as a string; for longer bodies use a short stub here and loop `append_ticket_body`. An empty string clears the body explicitly; null returns `invalid_argument` without writing in single or batch mode. Omitted leaves it unchanged. Literal \n and \t sequences are expanded to a newline and tab. Mutually exclusive with body_file.
- `body_file`: Path to a file whose UTF-8 contents are used as the body (single mode only). Mutually exclusive with body. Stored verbatim: escape sequences such as \n are not interpreted. No size cap applies to file-sourced content. Empty or whitespace-only content returns invalid_argument without writing; use body="" to clear the body explicitly.
- `up_deps` / `up_dependencies`: Full replacement list of blocking ticket IDs (single mode only); aliases.
- `down_deps` / `down_dependencies`: Full replacement list of dependent ticket IDs (single mode only); aliases.
- `tags`: Full replacement list of tags (single mode only).
- `add_tags`: Tags to add (single and batch).
- `remove_tags`: Tags to remove (single and batch).
- `status`: New status value (single and batch).
- `priority`: New integer priority (single and batch); null (or the exact text `null`) clears it, omitted leaves it unchanged. Must be an integer or null; anything else returns `invalid_priority`.
- `reference_materials`: New reference materials data (single mode only). Only supported on bee tickets.
- `hive`: Optional hive name for faster lookup.

### `append_ticket_body`
Append a chunk of text to the end of an existing ticket's body.

Call `create_ticket` or `update_ticket` first, then loop `append_ticket_body` to build a longer body. Inline chunks are capped at 10000 Unicode codepoints; file-sourced chunks have no size cap. Exactly one of `chunk` or `chunk_file` must be provided. MCP does not support stdin (`"-"`) for `chunk_file`. Inline chunks expand literal \n and \t; file content is appended verbatim. Chunks follow call order from a single caller, with no separator, newline or framing added by default. A nonempty append rewrites the ticket: supported frontmatter fields are retained, but unknown and deny-listed keys are dropped (section 3.2).

With optional `line: true` (CLI `--line`), one newline is added before a nonempty chunk only when the body is nonempty and does not already end with a newline; nothing else is added or changed. An empty body gets the chunk as is. No blank lines or trailing newline are added. Successive line-mode chunks `- a` and `- b` after `x` give `x\n- a\n- b`. This works with both chunk sources. To continue a line from an earlier chunk, append without `--line` (MCP omit `line` or set it to false).

To place text before later text, read the text to insert after with `show-ticket` (optionally `--match`; MCP `show_ticket` / `match`), then use `edit-ticket-body` (MCP `edit_ticket_body`) to replace that text with itself followed by the new lines. This covers placing progress before later text such as a `## Retrospective notes` heading. Append only writes at the end.

An empty chunk is a success no-op for an existing live ticket, leaving its file bytes and modification time unchanged. Success returns `status: success`, `appended: [ticket_id]`, and empty `not_found` and `failed` lists. Missing targets, including archived ones with an empty chunk, keep `status: error`, `error_type: ticket_not_found` and their original message (CLI exit 1); live success exits 0. Other error types include `hive_not_found`, `read_error` and `write_error`.

An archived ticket's ID gets an `archive_hints` entry with its hive and file path. This optional top-level list may accompany `ticket_not_found`; it follows §8.3's fields, ordering, ID forms, hive scope and exclusions, and is omitted when no archive matches. Archive contents are never returned and files remain unchanged; open the reported files directly.

Args:
- `ticket_id`: The ticket whose body is being appended to.
- `chunk`: Text to append, possibly empty; at most 10000 characters. Literal \n and \t sequences expand to a newline and tab. Mutually exclusive with chunk_file.
- `chunk_file`: Path to a UTF-8 file whose contents are appended verbatim, without escape processing or a size cap. Mutually exclusive with chunk.
- `line`: Optional boolean, default false. Append whole lines using the newline rule above. Empty chunks remain success no-ops for live tickets.
- `hive`: Optional hive name for faster lookup.

### `edit_ticket_body`

Perform a plain-text find-and-replace of exact caller-supplied text inside a live ticket's body. Supply the text to find in `old` and its replacement in `new`; include enough surrounding text in both to make the match unique.

Parameters:
- `ticket_id`: Required target ticket ID (one ticket per call); archived IDs return location hints.
- `old`: Required nonempty exact text to find, at most 10000 Unicode codepoints.
- `new`: Required literal replacement text, at most 10000 Unicode codepoints. Empty explicitly deletes the match.
- `replace_all`: Optional boolean, default false. Replace all non-overlapping matches; otherwise require exactly one.
- `hive`: Optional hive name for lookup.
- `repo_root`: Optional explicit root for clients without MCP Roots.

Text is case-sensitive and literal, including whitespace and backslashes: no regex, trimming or escape expansion. Pass actual newlines for multiline matches. The existing/resulting body's total length is uncapped. Identical `old` and `new` is a success no-op that leaves bytes and mtime unchanged. A rewrite retains supported frontmatter fields and drops unknown and deny-listed keys (§3.2).

Missing or ambiguous matches (unless `replace_all=true`), and empty `old`, return `status: error`, `error_type: invalid_argument` without writing. The core also validates argument types and the per-argument size cap; the MCP input schema advertises `maxLength: 10000` on both strings. Other errors are `ticket_not_found`, `hive_not_found`, `read_error`, `write_error` and `concurrent_modification`. Archived targets keep `ticket_not_found` and its message, with optional top-level `archive_hints` following §8.3 (fields, ordering, ID forms, hive scope and exclusions). No match means no key. Archives remain read-only; no archived contents are returned and no archive file is changed. Open the reported files directly.

Success returns `status: success`, `updated: [ticket_id]`, `replacements: <match count>`, `not_found: []` and `failed: []`. Failure leaves the target unchanged by this operation. Before rename, compare the current file bytes to those captured before the read; a detected change or deletion returns `concurrent_modification` without overwriting it. The check is best-effort, because the ticket writer has no atomic compare-and-swap or shared writer lock; another writer can race between comparison and rename. Keep one writer per ticket for stronger coordination.

### `delete_ticket`
Delete one or more tickets and their child subtrees.

Supports single delete (ticket_ids as str) or bulk delete (ticket_ids as list[str]). Deletion cascades — all child tickets are deleted along with the root.

Dependency cleanup is controlled by the global config key `delete_with_dependencies` (boolean, default False).

An archived ticket's ID gets an `archive_hints` entry with its hive and file path. The optional top-level list is absent when no target matches an archive. List misses stay in `not_found`; string misses keep `ticket_not_found` without `hive` or `delete_failed` with it. Only a hinted named-hive string bare GUID's malformed-ID message becomes its hint's message (§8.4). A live child removed with its ancestor gets no hint.

Args:
- `ticket_ids`: Ticket ID to delete, or list of IDs for bulk delete.
- `hive`: Optional hive name for faster lookup.

### `show_ticket`
Retrieve one or more tickets by ID.

Always returns `body` (or `matches`). For fields without the body, use `execute_freeform_query` with an `id=` stage and `report`, e.g. `{stages: [[id=b.amx]], report: [ticket_status, tags]}`.

Every ticket entry includes `priority`: the integer, or null when unset. Invalid-format IDs go to `errors` with `id`, `reason` and `error_type: invalid_ticket_id`, except matching archived Long-Form IDs and bare GUIDs, which stay in `errors` with `error_type: archived_ticket` and the hint message as `reason`; other IDs are still reported. Even an all-invalid call returns `status: success`.

An archived ticket's ID gets an `archive_hints` entry with its hive and file path. The list is absent when no input ID matches an archive; hinted ticket IDs remain in `not_found` (§8.2).

Args:
- `ticket_ids`: List of ticket IDs to retrieve (e.g., ["b.amx", "b.xyz"]).
- `match`: Optional Python regex string with MULTILINE and DOTALL enabled. Use `(?-s:^#+ .*$)` to match heading lines with DOTALL off in that group. Python rejects the global `(?-s)` form. Returns `matches` instead of `body`: all non-empty, non-overlapping full match texts in body order. Omitted or null returns full bodies. No non-empty matches omits that ticket with a per-ID `invalid_argument` error naming the pattern; other IDs still return. An invalid regex, empty pattern or non-string value returns a request-wide structured `invalid_argument` result (§8.2).

Use `^## Progress.*?(?=^## |\Z)` for text from a caller-chosen line up to the next line starting with caller-chosen text, or body end, using a lazy match and lookahead. These are caller patterns; bees interprets no headings or sections.

### `get_types`
Shows allowed ticket types for all available hives.

### `set_types`
Set or unset the ticket tier configuration at a given scope.

Configures the tier hierarchy (e.g., t1 → t2 → t3) at global, repo_scope, or hive level.

Args:
- `scope`: Target scope — "global", "repo_scope", or "hive".
- `hive`: Required when scope="hive".
- `child_tiers`: Dict mapping tier keys to [singular, plural] names. e.g. {"t1": ["t1", "t1s"], "t2": ["t2", "t2s"]}. Pass {} for bees-only (no child tiers). Required unless unset=True.
- `unset`: If True, removes child_tiers from the target scope.

### `get_status_values`
Get the configured status values at all scope levels (global, repo_scope, and per-hive).

Shows what is explicitly set at each level. Levels with nothing defined inherit from upper levels.

### `set_status_values`
Set or unset the allowed status values at a given scope.

Configures which status strings are valid for tickets at global, repo_scope, or hive level. If no status_values are configured, any string is accepted.

Args:
- `scope`: Target scope — "global", "repo_scope", or "hive".
- `hive`: Required when scope="hive".
- `status_values`: List of allowed status strings (e.g., ["open", "in_progress", "closed"]). Required unless unset=True.
- `unset`: If True, removes status_values from the target scope.

### `colonize_hive`
Create and register a new hive. A hive is a directory where a group of related tickets are stored.

Always ask the user for the hive name and path if not explicitly provided.

Args:
- `name`: Display name for the hive (e.g., "Back End"). Normalized internally.
- `path`: Absolute path where the hive will be created. Does not need to exist.
- `child_tiers`: Optional per-hive tier config. Inherits from scope/global if omitted. Pass {} for bees-only.
- `scope`: Optional scope pattern to register the hive under (e.g. /projects/**). When provided, the hive is placed under this explicit scope instead of the auto-detected scope for the repo root.
- `description`: Optional short description of the hive's purpose.
- `allowed_resolvers`: Optional list of resolver names permitted for this hive (e.g., `["guid_resolver", "default"]`).

### `list_hives`
List all available hives.

### `abandon_hive`
Stop tracking a hive without deleting its ticket files.

Removes the hive from the registry but leaves all files intact on disk. A scope left with no hives and no other settings is removed from the config. The hive can be re-registered later with colonize_hive.

Args:
- `hive`: Display name or normalized name of the hive to abandon.
- `scope`: Exact scope pattern (config key) to abandon the hive from, instead of every scope matching the repo root. Works when the scope's folder is gone. The caller's root is still resolved (Roots, else repo_root) for the queen write check, so a client without Roots still passes repo_root.

### `rename_hive`
Rename a hive and optionally its folder on disk. Ticket IDs are not affected.

Args:
- `old_name`: Current hive name.
- `new_name`: New hive name.
- `rename_folder`: If True (default), also renames the folder on disk to match the new normalized hive name.
- `description`: Optional new description for the hive.

### `sanitize_hive`
Validate and auto-fix malformed tickets in a hive.

Returns a list of errors it cannot fix automatically — these will need to be resolved by you or the user.

Includes `ticket_load_failure` for each unloadable file in the target hive, with its path and load error. Parent and dependency references to known unloadable files are reported and preserved regardless of dangling cleanup settings. See §19 for scope and repair rules.

Args:
- `hive`: Display name or normalized name of the hive to sanitize.

### `add_named_query`
Register a named query for reuse. See execute_freeform_query for query syntax.

Terms in one stage AND together, so two different id= terms never match.
Use id~ alternation to select several known tickets, e.g.:
    {stages: [["id~^(b[.]aaa|b[.]bbb)$"]], report: [title, ticket_status]}

The query YAML may include an optional "report" key (list of field names). When present, execute_named_query returns "tickets" (list of dicts, one per match, holding ticket_id plus the listed fields) instead of "ticket_ids" (list of strings). ticket_id is always included and should not be listed.

Reportable fields: children, created_at, down_dependencies, guid, hive, parent, priority, schema_version, tags, ticket_status, ticket_type, title, up_dependencies

Not reportable: body, reference_materials — not available in query results; use show_ticket.

Priority search terms (see execute_freeform_query):
    priority=N | priority!=N | priority<N | priority<=N | priority>N | priority>=N
        compare priority with the integer N (negatives allowed, e.g. priority<=0, priority>-2)
    priority=none
        tickets with no priority (lowercase "none", "=" only)
    A ticket with no priority never matches a numeric term, including priority!=N;
    use priority=none to find those tickets.

Args:
- `name`: Name for the query (used to execute it later).
- `query_yaml`: YAML dict with a "stages" key and optional "report" key, written on one line in YAML flow style. Example: `{stages: [[type=bee, status=pupa], [children]]}`. With report: `{stages: [[type=bee, status=pupa]], report: [title, ticket_status]}`
- `scope`: Where to store the query — "global" (all repos) or "repo" (current repo only). Defaults to "global".

### `execute_named_query`
Execute a registered named query by name. If the query was registered with a "report" key, the response includes "tickets" (list of dicts); otherwise "ticket_ids" (list of strings).

Args:
- `query_name`: Name of the query to execute.

### `execute_freeform_query`
Execute a YAML query pipeline without saving it.

Terms in one stage AND together, so two different id= terms never match.
Use id~ alternation to select several known tickets, e.g.:
    {stages: [["id~^(b[.]aaa|b[.]bbb)$"]], report: [title, ticket_status]}

The query must be a YAML dict with a "stages" key and an optional "report" key. Each stage is a list of terms. Stages execute sequentially — results from stage N are passed into stage N+1 as the working set to filter or traverse.

Example (one line, YAML flow style): `{stages: [[type=bee, status=pupa], [children]]}`

For one ticket's fields without its body, use an id= stage and report:
    {stages: [[id=b.amx]], report: [ticket_status, tags]}

Double-quote a term that contains , [ ] { } : or #, e.g. `["title~p[0-4]"]`.
Inside double quotes, write each regex backslash twice: `["title~\\[bug\\]"]`.

Search stages — filter tickets (AND logic within stage):
- `type=bee | type=t1 | type=t2 ...` — exact match on ticket type
- `status=<value>` — exact match on status
- `title~<regex>` — regex match on title
- `tag~<regex>` — regex match on any tag
- `id=<ticket_id>` — exact match on ticket ID
- `id~<regex>` — regex match on ticket ID (case-insensitive)
- `parent=<ticket_id>` — exact match on parent
- `guid=<guid>` — exact match on GUID
- `hive=<name>` — match after normalizing display name or hive key
- `hive~<regex>` — case-insensitive regex on normalized hive key

`hive=` accepts any case and space/hyphen spellings. Unknown or out-of-scope names return `hive_not_found` with available hives, including in saved named and undertaker queries. `hive~` with no match returns empty success (§12.2).

Priority terms (search stages, AND logic with the other search terms):
    priority=N | priority!=N | priority<N | priority<=N | priority>N | priority>=N
        compare priority with the integer N (negatives allowed, e.g. priority<=0, priority>-2)
    priority=none
        tickets with no priority (lowercase "none", "=" only)
    A ticket with no priority never matches a numeric term, including priority!=N;
    use priority=none to find those tickets.

Graph stages — traverse relationships from current result set:
- `parent` — get parent of each ticket
- `children` — get children of each ticket
- `up_dependencies` — get upstream blockers of each ticket
- `down_dependencies` — get downstream dependents of each ticket

Report projection (optional): add a "report" key with a list of field names to return structured ticket data instead of a plain ID list. ticket_id is always included automatically and should not be listed.
- Reportable fields: children, created_at, down_dependencies, guid, hive, parent, priority, schema_version, tags, ticket_status, ticket_type, title, up_dependencies
- Not reportable: body, reference_materials — not available in query results; use show_ticket.
- Example: `{stages: [[type=bee, status=pupa]], report: [title, ticket_status]}`
- Without report → response includes "ticket_ids" (list of strings). With report → response includes "tickets" (list of dicts, one per match, sorted by ticket_id). Unset fields come back empty ([] or "") or null.

Args:
- `query_yaml`: YAML dict with a "stages" key and optional "report" key, written on one line in YAML flow style. Example: `{stages: [[type=bee, status=pupa], [children]]}`. With report: `{stages: [[type=bee, status=pupa]], report: [title, ticket_status]}`

### `delete_named_query`
Delete a named query by name. Searches all scopes (global first, then repo).

Args:
- `name`: Name of the query to delete.

### `list_named_queries`
List named queries accessible from the current repo scope and global.

### `generate_index`
Generate index.md pages for hives.

Args:
- `hive`: Optional registered hive name. If omitted, generates for all hives in the caller's matching scopes. See §15.7 for resolution errors and empty scopes.

### `undertaker`
Archive bee tickets matching a query into the hive's /cemetery directory.

Args:
- `hive`: Hive to operate on (required).
- `query_yaml`: YAML string for freeform query (mutually exclusive with query_name).
- `query_name`: Name of a registered query (mutually exclusive with query_yaml).

To schedule automatic archiving (runs only under `bees serve --http`), add an `undertaker_schedule` block to the hive's entry in `~/.bees/config.json`. Hives are nested under "scopes" -> <scope pattern> -> "hives":
```json
{
  "scopes": {
    "/path/to/repo": {
      "hives": {
        "example_hive": {
          "path": "/path/to/hive",
          "undertaker_schedule": {
            "interval_seconds": 60,
            "query_yaml": "{stages: [[status=finished]]}"
          }
        }
      }
    }
  }
}
```
Use query_name instead of query_yaml to reference a named query.

### `move_bee`
Move bee tickets to a different hive.

Only bee tickets can be moved. Cemetery is never a valid destination — use undertaker instead.

An archived ticket's ID gets an `archive_hints` entry with its hive and file path.

Args:
- `bee_ids`: Bee ticket IDs to move (e.g., ["b.amx", "b.x4f"]).
- `hive`: Friendly or normalized name of the destination hive (e.g., "Back End" or "back_end").
- `force`: When True, skip cross-hive compatibility checks (bypass status/tier mismatch errors).

Returns a completed `status: success` report with `moved`, `skipped`, `not_found` and `failed` lists (CLI exit 0). Optional top-level `archive_hints` has the fields, matching, scope and exclusions in §17.4. Archived bee ticket IDs stay in `not_found`, child ticket IDs stay in `failed` with their non-bee reason, and hinted Long-Form IDs/bare GUIDs stay in `failed` with the hint message replacing the malformed-ID reason, plus the child-match suffix specified there. Whole-call errors get no hints. Archived contents and files remain untouched; open the reported files directly.

### `clone_bee`
Clone a bee ticket and its entire subtree.

Creates a deep copy with fresh IDs. Cross-references within the cloned tree are remapped to the new IDs; references to tickets outside the tree are copied as-is.

An archived ticket's ID gets an `archive_hints` entry with its hive and file path.

Args:
- `bee_id`: Bee ticket ID to clone (e.g. b.amx, b. prefix required).
- `hive`: Destination hive name. Defaults to source hive.
- `force`: Skip compatibility check for cross-hive clones.

Returns: `{"status": "success", "ticket_id": "<new-id>", "written": N, "failed": [...]}` on a live clone. An archived source retains `status: error`, CLI exit 1 and `bee_not_found` for a bee ticket ID, or `invalid_source_type` for a child ticket ID, Long-Form ID or bare GUID. It may add optional top-level `archive_hints` as in §18.3; only hinted `invalid_source_type` messages change, with that section's child-match suffix confined to the error message. `bee_not_found` text stays unchanged. The destination-specific view or destination-free shared selection, live precedence and no-visible-hives/whole-call exclusions follow §18.3. No archived contents are returned or files changed; open the reported files directly.

## Appendix F: CLI Help Text

### `bees` (top-level)

```
usage: bees [-h] {create-ticket,show-ticket,update-ticket,delete-ticket,edit-ticket-body,
            get-types,set-types,set-status-values,get-status-values,
            add-named-query,execute-named-query,execute-freeform-query,
            delete-named-query,list-named-queries,colonize-hive,list-hives,
            abandon-hive,rename-hive,sanitize-hive,generate-index,move-bee,
            clone,undertaker,sting,setup,serve} ...

Bees ticket management CLI. All commands output JSON to stdout, including
errors. Exit 0 on success, exit 1 on error, exit 2 on usage/argument error.

commands:
    create-ticket       Create a new ticket
    show-ticket         Retrieve one or more tickets
    update-ticket       Update an existing ticket
    edit-ticket-body    Replace exact text inside a ticket body
    delete-ticket       Delete one or more tickets
    get-types           Show configured child tiers for all hives
    set-types           Set or unset child tier configuration
    set-status-values   Set or unset allowed status values
    get-status-values   Show configured status values at all scope levels
    add-named-query     Register a named query
    execute-named-query Execute a registered named query
    execute-freeform-query Execute an ad-hoc YAML query
    delete-named-query  Delete a named query
    list-named-queries  List all saved named queries accessible from this repo
    colonize-hive       Create and register a new hive
    list-hives          List all registered hives
    abandon-hive        Stop tracking a hive without deleting files
    rename-hive         Rename a hive
    sanitize-hive       Validate and auto-fix malformed tickets in a hive
    generate-index      Generate markdown index of tickets
    move-bee            Move bee tickets to a different hive
    clone               Clone a bee and its entire subtree with fresh IDs
    undertaker          Archive bee tickets matching a query
    sting               Output bees context for Claude Code sessions
    setup               Configure integrations
    serve               Start the MCP server
```

### `bees append-ticket-body`

```
usage: bees append-ticket-body [-h] (--ticket-id ID | --ids ID)
                               (--chunk TEXT | --chunk-file PATH)
                               [--line]
                               [--hive NAME] [--test-config [TEST_CONFIG]]
                               [--config CONFIG]

Append a chunk to an existing ticket's body. Each call concatenates --chunk
onto the end of the existing body with no separator by default. With --line,
add one newline before a nonempty chunk if the body is nonempty and does
not end with a newline; nothing else is added or changed. An empty body
gets the chunk as is. No blank lines or trailing newline are added.
To continue a line from an earlier chunk, append without --line.

To place text before later text, read the text to insert after with
show-ticket (optionally --match), then use edit-ticket-body to replace
that text with itself followed by the new lines.

Use this whenever the
full body would exceed 10000 characters on create-ticket / update-ticket:
create the ticket with the first 10000-character chunk, then call
append-ticket-body repeatedly with subsequent chunks of up to 10000 characters
each. Empty chunks are accepted as no-ops for existing live tickets; archived
targets remain missing. An archived ticket's ID gets an archive_hints entry
with its hive and file path.

options:
  -h, --help            show this help message and exit
  --ticket-id ID        ID of the existing ticket whose body will be appended
                        to (e.g. b.amx, t1.nha).
  --ids ID              Alias for --ticket-id; accepts exactly one ticket ID.
  --chunk TEXT          Text to append to the ticket body (required: one of
                        --chunk or --chunk-file). Literal \n and \t sequences
                        are expanded to a newline and tab. Must be 10000
                        characters or fewer; pass an empty string for a no-op.
                        To write bodies larger than 10000 characters, call
                        this subcommand repeatedly with successive chunks.
                        Alternative: pass --chunk-file PATH when shell
                        substitution is awkward.
  --chunk-file PATH     Read the chunk text from a UTF-8 file (use '-' for
                        stdin). Appended verbatim: escape sequences such as \n
                        are not interpreted. No size cap — use this to append
                        content larger than 10000 characters in a single call.
                        Alternative to --chunk for harnesses where shell
                        substitution / quoting is awkward.
  --line                Append whole lines: add a newline before the chunk only
                        when the nonempty body does not end with one. Works with
                        --chunk and --chunk-file; empty chunks stay no-ops.
  --hive NAME           Hive name for O(1) ticket lookup (optional).
  --test-config [TEST_CONFIG]
  --config CONFIG
```

Select exactly one ticket with either `--ids ID` or `--ticket-id ID`. Passing both flags or several IDs is a usage error (exit 2) without writing.

Note: `--chunk` and `--chunk-file` are mutually exclusive (exactly one is required); pass `--chunk-file -` to read the chunk from stdin.

### `bees edit-ticket-body`

```text
usage: bees edit-ticket-body [-h] (--ticket-id ID | --ids ID)
                             (--old OLD | --old-file PATH)
                             (--new NEW | --new-file PATH)
                             [--replace-all] [--hive HIVE]

Replace exact text inside a live ticket body. Archived targets keep ticket_not_found
with an archive_hints entry naming their hive and file path; open the files
directly. Archives remain read-only.

options:
  --ticket-id ID  Target ticket ID; archived IDs return location hints
  --ids ID        Alias for --ticket-id; accepts exactly one ticket ID
  --old OLD      Exact nonempty text to find; at most 10000 characters
  --old-file PATH Read text to find from a UTF-8 file, or '-' for stdin
  --new NEW      Literal replacement; at most 10000 characters; empty deletes
  --new-file PATH Read replacement from a UTF-8 file, or '-' for stdin
  --replace-all  Replace all non-overlapping matches; default requires exactly one
  --hive HIVE    Optional hive name for lookup
```

Select exactly one ticket with either `--ids ID` or `--ticket-id ID`. Passing both flags or several IDs is a usage error (exit 2) without writing. These aliases are CLI-only; MCP tools keep their `ticket_id` parameter.

Arguments are literal; pass actual newlines for multiline matches. Missing or ambiguous `old` returns an `invalid_argument` JSON result and exit 1 without writing. Detected concurrent changes return `concurrent_modification`; reread and retry. See the MCP tool reference above for success fields and the guard's limitations.

Each side requires exactly one string or file flag. File input is used verbatim, with no path expansion; at most one side may read stdin. Empty or whitespace-only file input, missing or unreadable files, directories and invalid UTF-8 are refused without writing. Each input, including files and stdin, is capped at 10000 Unicode characters. Use `--new ''` to delete text explicitly. MCP `edit_ticket_body` continues to accept strings only.

### `bees create-ticket`

```
usage: bees create-ticket --ticket-type TYPE --title TITLE --hive HIVE
                          [--body BODY | --body-file PATH] [--parent ID]
                          [--children JSON] [--up-deps JSON] [--down-deps JSON]
                          [--tags JSON] [--status STATUS] [--reference-materials JSON]
                          [--priority INT]

  --ticket-type TYPE    "bee" for top-level, or child tier by ID ("t1", "t2")
                        or friendly name. Run get-types to see configured tiers.
  --title TITLE         Ticket title
  --hive HIVE           Hive to create the ticket in
  --body BODY           Ticket body (markdown). Literal \n and \t sequences
                        are expanded to a newline and tab. Capped at 10000
                        characters; for larger bodies, create the ticket with
                        the first 10000-character chunk and use 'bees append-
                        ticket-body' with --ticket-id and --chunk or --chunk-
                        file to write the rest in chunks of up to 10000
                        characters each. Alternative: pass --body-file PATH
                        when shell substitution is awkward.
  --body-file PATH      Read body from a UTF-8 file (use '-' for stdin).
                        Stored verbatim: escape sequences such as \n are not
                        interpreted. No size cap — use this to write bodies
                        larger than 10000 characters without chunking.
  --parent ID           Parent ticket ID. Required for child-tier tickets.
  --children JSON       Must be null or []; non-empty lists return invalid_children
                        without writing. Create children separately with --parent
                        set to this ticket's ID.
  --up-deps JSON        JSON array of ticket IDs that must be resolved BEFORE this one
  --down-deps JSON      JSON array of ticket IDs this ticket must be resolved BEFORE
  --tags JSON           JSON array of tag strings e.g. '["bug","urgent"]'
  --status STATUS       Ticket status. Required when the hive has status_values
                        configured; must be one of the allowed values.
                        Freeform otherwise.
  --reference-materials JSON  JSON list of reference material dicts. Only supported on bee tickets.
  --priority INT        Integer priority; may be zero or negative (e.g. --priority -3
                        or --priority=-3). Omit, or pass null, for no priority.
```

Note: `--body` and `--body-file` are mutually exclusive; pass `--body-file -` to read the body from stdin.

### `bees show-ticket`

```
usage: bees show-ticket [-h] --ids ID [ID ...] [--match REGEX]
                        [--test-config [TEST_CONFIG]] [--config CONFIG]

Always returns body (or matches). For fields without the body, use
execute-freeform-query with an id= stage and report, e.g.:
  bees execute-freeform-query --query-yaml '{stages: [[id=b.amx]], report: [ticket_status, tags]}'

Retrieve one or more tickets. Invalid-format IDs go to errors with id, reason
and error_type: invalid_ticket_id, except matching archived Long-Form IDs and
bare GUIDs, which stay in errors with error_type: archived_ticket and the hint
message as reason; other IDs are still reported. Even an all-invalid call
returns status: success and exits 0. An archived ticket's ID gets an
archive_hints entry with its hive and file path.

options:
  -h, --help            show this help message and exit
  --ids ID [ID ...]     One or more ticket IDs (e.g. b.amx t1.nha)
  --match REGEX         Return matches instead of body: all non-empty, non-
                        overlapping full regex matches in body order. Python
                        MULTILINE and DOTALL are enabled; use (?-s:^#+ .*$) to
                        match heading lines with DOTALL off. Use ^##
                        Progress.*?(?=^## |\Z) for text from a caller-chosen
                        line up to the next line starting with caller-chosen
                        text, or body end: .*? is lazy and (?=...) is a
                        lookahead. These are caller patterns; bees interprets
                        no headings or sections. Python rejects the global
                        (?-s) form. Other fields stay unchanged. No match adds
                        a per-ticket invalid_argument error (status success,
                        exit 0); an invalid regex or empty pattern fails the
                        request (invalid_argument, exit 1). Omit for full
                        bodies.
  --test-config [TEST_CONFIG]
  --config CONFIG

Caller pattern examples (bees interprets no headings or sections):
  bees show-ticket --ids b.amx --match "(?-s:^#+ .*$)"
  bees show-ticket --ids b.amx --match "^## Progress.*?(?=^## |\Z)"
```

### `bees update-ticket`

```
usage: bees update-ticket [-h] --ids ID [ID ...] [--title TITLE]
                          [--body BODY | --body-file PATH] [--status STATUS]
                          [--priority INT|null] [--tags JSON] [--up-deps JSON]
                          [--down-deps JSON] [--reference-materials JSON]
                          [--add-tags JSON] [--remove-tags JSON] [--hive HIVE]
                          [--parent PARENT] [--test-config [TEST_CONFIG]]
                          [--config CONFIG]

Update an existing ticket's fields. Only provided flags are changed; omitted flags
are left as-is. Pass null to JSON fields to clear them (e.g. --tags null).
Tag order per ticket (CLI and MCP): --tags full replacement (single mode only),
then --remove-tags, then --add-tags. A tag in both lists ends up present.
This applies to single and batch updates, regardless of flag order.
Use 'bees edit-ticket-body' for plain-text find-and-replace of exact text you supply.
An archived ticket's ID gets an archive_hints entry with its hive and file path.

options:
  -h, --help            show this help message and exit
  --ids ID [ID ...]     One or more ticket IDs to update
  --title TITLE         New title
  --body BODY           New body (markdown). Pass --body "" to clear the body
                        explicitly. Literal \n and \t sequences are expanded
                        to a newline and tab. Capped at 10000 characters; for
                        larger bodies, set the body to the first
                        10000-character chunk and use 'bees append-ticket-
                        body' with --ticket-id and --chunk or --chunk-file to
                        write the rest in chunks of up to 10000 characters
                        each. Alternative: pass --body-file PATH when shell
                        substitution is awkward.
  --body-file PATH      Read new body from a UTF-8 file (use '-' for stdin).
                        Empty or whitespace-only input is rejected without
                        writing; use --body "" to clear the body explicitly.
                        Stored verbatim: escape sequences such as \n are not
                        interpreted. No size cap — use this to write bodies
                        larger than 10000 characters without chunking.
  --status STATUS       New status
  --priority INT|null   New integer priority; may be zero or negative (e.g.
                        --priority -3 or --priority=-3). 'null' clears the
                        priority; omitted leaves it unchanged. Applies to
                        every ID when several are given with --ids.
  --tags JSON           Full replacement tag list as JSON array (null to
                        clear)
  --up-deps JSON        Full replacement list of ticket IDs that must be
                        resolved BEFORE this one (null to clear)
  --down-deps JSON      Full replacement list of ticket IDs this ticket must
                        be resolved BEFORE (null to clear)
  --reference-materials JSON
                        JSON list of reference material dicts tracking
                        external resources. Bee tickets only. (null to clear)
  --add-tags JSON       JSON array of tags to add
  --remove-tags JSON    JSON array of tags to remove
  --hive HIVE           Hive name for faster lookup (optional)
  --parent PARENT       Not supported: parent is immutable after ticket
                        creation
  --test-config [TEST_CONFIG]
  --config CONFIG
```

Note: `--body` and `--body-file` are mutually exclusive; pass `--body-file -` or `--body-file /dev/stdin` to read the body from stdin. Empty or whitespace-only file/stdin input, including newline-only input, returns `status: error`, `error_type: invalid_argument` and exit 1 without writing any target ticket or accompanying field changes in single or batch mode. Use `--body ""` to clear explicitly in single mode; inline whitespace bodies remain accepted, and accepted file bodies retain their leading and trailing whitespace (§8.3).

### `bees delete-ticket`

```
usage: bees delete-ticket [-h] --ids ID [ID ...] [--hive HIVE]
                          [--test-config [TEST_CONFIG]] [--config CONFIG]

Delete one or more tickets. Deletion cascades — all child tickets are deleted
too. An archived ticket's ID gets an archive_hints entry with its hive and
file path.

options:
  -h, --help            show this help message and exit
  --ids ID [ID ...]     One or more ticket IDs (e.g. b.amx t1.nha)
  --hive HIVE           Hive name for faster lookup (optional)
  --test-config [TEST_CONFIG]
  --config CONFIG
```

### `bees get-types`

```
usage: bees get-types

Show configured child tiers for all hives. Returns child tier configuration at
global, repo, and hive levels. No arguments required.
```

### `bees set-types`

```
usage: bees set-types --scope {global,repo_scope,hive} [--hive HIVE]
                      [--child-tiers JSON] [--unset]

  --scope               Target scope: "global", "repo_scope", or "hive"
  --hive HIVE           Hive name (required when --scope=hive)
  --child-tiers JSON    JSON dict e.g. {"t1": ["Epic","Epics"], "t2": ["Task","Tasks"]}
                        Pass {} for bees-only.
  --unset               Remove child tier config from the target scope
```

### `bees set-status-values`

```
usage: bees set-status-values --scope {global,repo_scope,hive} [--hive HIVE]
                              [--status-values JSON] [--unset]

  --scope               Target scope: "global", "repo_scope", or "hive"
  --hive HIVE           Hive name (required when --scope=hive)
  --status-values JSON  JSON array e.g. '["open","in_progress","done"]'
  --unset               Remove status value config from the target scope
```

### `bees get-status-values`

```
usage: bees get-status-values

Show configured status values at all scope levels. No arguments required.
```

### `bees add-named-query`

```
usage: bees add-named-query --query-name NAME --query-yaml YAML
                            [--scope {global,repo}]

Save a query for reuse; run it later with execute-named-query.

Terms in one stage AND together, so two different id= terms never match.
Use id~ alternation to select several known tickets, e.g.:
  bees execute-freeform-query --query-yaml '{stages: [["id~^(b[.]aaa|b[.]bbb)$"]], report: [title, ticket_status]}'

The query is a YAML dict with a 'stages' key and an optional 'report' key,
written the same way as for execute-freeform-query (run
execute-freeform-query -h for every search and graph term). Example:
  bees add-named-query --query-name pupa-titles --query-yaml '{stages: [[type=bee, status=pupa]], report: [title, ticket_status]}'

Priority terms (search stages, AND logic with the other search terms):
  priority=N | priority!=N | priority<N | priority<=N | priority>N | priority>=N
      compare priority with the integer N (negatives allowed, e.g. priority<=0, priority>-2)
  priority=none
      tickets with no priority (lowercase "none", "=" only)
  A ticket with no priority never matches a numeric term, including priority!=N;
  use priority=none to find those tickets.

In the report notes below, "the result" is what execute-named-query returns
when it runs the saved query; add-named-query itself only confirms the save.

Report (optional) — same section as execute-freeform-query (below)

  --query-name NAME     Name for the query (used to execute it later)
  --query-yaml YAML     YAML dict with a "stages" key and an optional "report" key.
                        Pass it as one single-quoted argument in YAML flow style, e.g.:
                          '{stages: [[type=bee, status=pupa], [children]]}'
                          '{stages: [[type=bee, status=pupa]], report: [title, ticket_status]}'
                        Terms in one stage AND together, so two different id= terms never match.
                        Use id~ alternation to select several known tickets, e.g.:
                          bees execute-freeform-query --query-yaml '{stages: [["id~^(b[.]aaa|b[.]bbb)$"]], report: [title, ticket_status]}'
  --scope {global,repo} Where to store: "global" (all repos) or "repo". Default: global
```

### `bees execute-named-query`

```
usage: bees execute-named-query --query-name NAME

  --query-name NAME     Name of the query to execute
```

### `bees execute-freeform-query`

```
usage: bees execute-freeform-query --query-yaml YAML

Execute a YAML query pipeline against tickets.

Terms in one stage AND together, so two different id= terms never match.
Use id~ alternation to select several known tickets, e.g.:
  bees execute-freeform-query --query-yaml '{stages: [["id~^(b[.]aaa|b[.]bbb)$"]], report: [title, ticket_status]}'

The query must be a YAML dict with a 'stages' key and an optional 'report' key.
Pass the query as one single-quoted argument in YAML flow style:
  bees execute-freeform-query --query-yaml '{stages: [[type=bee, status=pupa], [children]]}'
  bees execute-freeform-query --query-yaml '{stages: [[type=bee, status=pupa]], report: [title, ticket_status]}'
For one ticket's fields without its body, use an id= stage and report:
  bees execute-freeform-query --query-yaml '{stages: [[id=b.amx]], report: [ticket_status, tags]}'
Double-quote a term that contains , [ ] { } : or #, e.g. ["title~p[0-4]"].
Inside double quotes, write each regex backslash twice: ["title~\\[bug\\]"].

Search stages / Priority terms / Graph stages — term lists as in execute_freeform_query (Appendix E)

Report (optional) — return ticket fields instead of bare IDs:
  Without "report", the result has "ticket_ids": a sorted list of ticket IDs.
  With "report", the result has "tickets": one dict per match, sorted by
  ticket_id, holding ticket_id plus each listed field. Unset fields come back
  empty ([] or "") or null.
  ticket_id is always included; don't list it.
  Reportable fields:
    children, created_at, down_dependencies, guid, hive, parent, priority,
    schema_version, tags, ticket_status, ticket_type, title, up_dependencies
  Not reportable: body, reference_materials. Read them with show-ticket.

  --query-yaml YAML     YAML dict with a "stages" key and an optional "report" key.
                        Pass it as one single-quoted argument in YAML flow style, e.g.:
                          '{stages: [[type=bee, status=pupa], [children]]}'
                          '{stages: [[type=bee, status=pupa]], report: [title, ticket_status]}'
                        Terms in one stage AND together, so two different id= terms never match.
                        Use id~ alternation to select several known tickets, e.g.:
                          bees execute-freeform-query --query-yaml '{stages: [["id~^(b[.]aaa|b[.]bbb)$"]], report: [title, ticket_status]}'
```

### `bees delete-named-query`

```
usage: bees delete-named-query --query-name NAME

  --query-name NAME     Name of the query to delete
```

### `bees list-named-queries`

```
usage: bees list-named-queries

List all saved named queries accessible from this repo. No arguments required.
```

### `bees colonize-hive`

```
usage: bees colonize-hive [--name NAME] --path PATH [--child-tiers JSON]
                          [--scope PATTERN] [--description TEXT]
                          [--status-values JSON] [--allowed-resolvers JSON]

  --name NAME           Display name for the hive (e.g. "Back End"). Optional
                        when a .hive/identity.json marker exists at the target path.
  --path PATH           Absolute path where the hive will be created
  --child-tiers JSON    Optional per-hive tier config as JSON dict
  --scope PATTERN       Register this hive under the given scope pattern (e.g.
                        /projects/**) instead of the repo root
  --description TEXT    Optional short description of the hive's purpose
  --status-values JSON  Optional JSON array of allowed status strings; "null"
                        explicitly disables status enforcement for this hive
  --allowed-resolvers JSON
                        Optional JSON array of resolver names permitted for this hive
```

### `bees list-hives`

```
usage: bees list-hives

List all registered hives. No arguments required.
```

### `bees abandon-hive`

```
usage: bees abandon-hive --hive NAME [--scope PATTERN]

  --hive NAME           Display name or normalized name of the hive to abandon
  --scope PATTERN       Abandon the hive only from this exact scope pattern
                        (config key, e.g. /projects/wt/**), instead of every
                        scope matching the current directory. Works when the
                        scope's folder no longer exists. The current directory
                        still applies to the queen write check.
```

### `bees rename-hive`

```
usage: bees rename-hive --old-name NAME --new-name NAME [--no-rename-folder]
                        [--description TEXT]

  --old-name NAME       Current hive name
  --new-name NAME       New hive name
  --no-rename-folder    Skip renaming the folder on disk
  --description TEXT    Optional new description for the hive
```

### `bees sanitize-hive`

```
usage: bees sanitize-hive --hive NAME

  --hive NAME           Display name or normalized name of the hive to sanitize
```

### `bees generate-index`

```
usage: bees generate-index [--hive HIVE]

  --hive HIVE           Hive name (omit for all hives)
```

### `bees move-bee`

```
usage: bees move-bee [-h] --ids ID [ID ...] --hive HIVE [--force]
                     [--test-config [TEST_CONFIG]] [--config CONFIG]

Move bee tickets to a different hive. Only bee tickets can be moved. Cemetery
is never a valid destination — use undertaker instead. An archived ticket's ID
gets an archive_hints entry with its hive and file path.

options:
  -h, --help            show this help message and exit
  --ids ID [ID ...]     One or more bee ticket IDs (e.g. b.amx b.x4f)
  --hive HIVE           Destination hive name (friendly or normalized)
  --force               Skip cross-hive compatibility checks (bypass
                        status/tier mismatch errors).
  --test-config [TEST_CONFIG]
  --config CONFIG
```

### `bees clone`

```
usage: bees clone [-h] --bee-id ID [--hive HIVE] [--force]
                  [--test-config [TEST_CONFIG]] [--config CONFIG]

Clone a bee ticket and its entire subtree. Creates a deep copy with fresh IDs.
Cross-references within the cloned tree are remapped to the new IDs;
references to tickets outside the tree are copied as-is. An archived ticket's
ID gets an archive_hints entry with its hive and file path.

options:
  -h, --help            show this help message and exit
  --bee-id ID           Source bee ticket ID to clone (e.g. b.amx)
  --hive HIVE           Destination hive name (friendly or normalized).
                        Defaults to source hive.
  --force               Skip compatibility check when cloning cross-hive.
  --test-config [TEST_CONFIG]
  --config CONFIG
```

### `bees undertaker`

```
usage: bees undertaker --hive HIVE [--query-yaml YAML | --query-name NAME]

  --hive HIVE           Hive to operate on
  --query-yaml YAML     Ad-hoc YAML query string (mutually exclusive with --query-name)
  --query-name NAME     Name of a saved query (mutually exclusive with --query-yaml)
```

### `bees sting`

```
usage: bees sting

Output bees context for Claude Code sessions. Intended as a hook command.
```

### `bees setup claude cli`

```
usage: bees setup claude cli [--project] [--remove]

  --project             Write hooks to project-level settings instead of global
  --remove              Remove sting hooks instead of installing them
```

### `bees serve`

```
usage: bees serve [--stdio | --http] [--host HOST] [--port PORT]
                  [--config PATH] [--test-config [PATH_OR_JSON]]

  --stdio               Run MCP server over stdio transport
  --http                Run MCP server over HTTP transport
  --host HOST           Host to bind HTTP server to (default: 127.0.0.1)
  --port PORT           Port to bind HTTP server to (default: 8000)
  --config PATH         Path to bees config file
  --test-config         Ephemeral in-memory config (no disk writes). Accepts
                        file path, inline JSON starting with '{', or no value.
```
