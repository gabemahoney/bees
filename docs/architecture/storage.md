# Storage Architecture

## Overview

Bees uses a hierarchical storage architecture where each ticket is stored in its own directory, with child tickets nested as subdirectories within their parent's directory. This document covers hive directory structure, identity markers, ticket schema, and storage design decisions.

## Hive Directory Structure

Each hive uses a hierarchical directory layout where ticket ownership relationships are reflected in the filesystem structure:

```
hive_root/
├── .hive/
│   └── identity.json       # Hive metadata and identity marker
├── cemetery/               # Archive for retired tickets (undertaker)
├── b.amx/                      # Bee directory
│   ├── b.amx.md                # Bee ticket file
│   ├── t1.amx.1j/              # Child task directory
│   │   ├── t1.amx.1j.md        # Task ticket file
│   │   └── t2.amx.1j.4p/       # Grandchild subtask directory
│   │       └── t2.amx.1j.4p.md # Subtask ticket file
│   └── t1.amx.3k/              # Another child task
│       └── t1.amx.3k.md
└── b.xyz/                      # Another bee
    └── b.xyz.md
```

### Directory Components

**`.hive/identity.json`**: Identity marker file containing hive metadata and hive-level configuration
- `normalized_name`: Internal hive identifier (lowercase, underscores)
- `display_name`: Original display name preserving case
- `created_at`: Timestamp of hive creation
- `version`: Schema version at creation time
- `child_tiers`: (optional) Per-hive tier configuration override
- `status_values`: (optional) Per-hive status values override — can be a list (override active), `null` (explicit override — use no labels), or absent (inherit from scope/global)

**`/cemetery`**: Archive directory for retired tickets managed by the undertaker. Archived tickets keep their directory layout under `{tier}.{guid}` names (see [Location and File Naming](#location-and-file-naming)). Excluded from ordinary ticket reads and modifications, queries, linting, indexing and live path resolution; `show-ticket`, `update-ticket`, `delete-ticket`, `append-ticket-body`, `edit-ticket-body`, `move-bee` and `clone` can report an unresolved archived ID's hive and file path as a hint. Not auto-created during colonization.

**`evicted/`**: Reserved directory for completed/archived tickets (not auto-created during colonization)

**Ticket directories**: Each ticket is a directory named with its ticket ID, containing the ticket markdown file
- Directory name matches ticket ID exactly (e.g., `b.amx/` contains `b.amx.md`)
- Child tickets are subdirectories of their parent's directory
- Bees (top-level tickets) are directories at hive root level

### Identity Marker

The `.hive/identity.json` file serves as the authoritative marker that identifies a directory as a Bees hive. This marker enables:

- **Hive recovery**: `scan_for_hive()` can locate hives that have been moved or whose config entries are stale
- **Hive identification**: Verifies directory is a valid hive before operations
- **Hive boundary**: A `.hive/` directory below another hive's root starts a nested hive, and walks of the enclosing hive stop there (see [Nested Hives](#nested-hives))
- **Metadata storage**: Preserves display name and creation timestamp

The marker stores the normalized and display names, creation timestamp and version. Optional child-tier overrides map each tier ID to its singular and plural display names. An optional status override lists the allowed labels; an explicit null selects no labels, while an absent field inherits configuration.

**Creation**: Automatically created during hive colonization (`colonize_hive()`)

**Updates**: Updated during hive rename operations to reflect new names

**Recovery**: If missing, can be recreated during rename operations (recovery scenario)

**Dual purpose**: The identity marker serves both hive discovery and hive-level configuration storage. Configuration fields (`child_tiers`, `status_values`) use presence-based semantics: field present = hive-level override active; field absent = fall through to scope/global configuration via the resolution chain.

## Cemetery Directory

### Purpose

The cemetery is an archive for tickets that have been retired by the undertaker. When a ticket reaches the end of its lifecycle, it is moved to the cemetery rather than deleted, preserving a historical record outside ordinary ticket operations. The seven commands listed above and their MCP tools can locate an unresolved archived ID's file through `archive_hints`, without returning its contents or changing it.

### Location and File Naming

The cemetery lives at `{hive_root}/cemetery/`. The undertaker moves each archived bee's directory tree into it whole (phase 1, to `cemetery/<bee directory name>`), then renames each ticket's directory and file in that tree from `{tier}.{shortID}` to `{tier}.{guid}` (phase 2). Archived tickets therefore keep the hierarchical layout under GUID names, e.g. `cemetery/b.{guid}/b.{guid}.md` with a child at `cemetery/b.{guid}/t1.{guid}/t1.{guid}.md`. A ticket whose rename is skipped (no guid, an unreadable ticket, or a failed rename) keeps its plain ID name. So does every ticket of a bee moved by a run whose phase 1 then fails at a later bee's move (including the move-time re-check in [Archive Name Collisions](#archive-name-collisions)): phase 1 returns the error before phase 2 runs, and no later run renames them, since the undertaker queries only the live hive.

When a query matches bees, the undertaker locates all matched IDs in one strict `iter_ticket_files()` walk before moving anything. It retains paths in traversal order: the first matching bee path is used, and all non-bee paths are kept to recognize surviving duplicates. A non-bee is `skipped` if any of its paths lies outside the moved bee directories; otherwise it is `cascaded`, including an ID already absent at the location scan. Classification uses that pre-move snapshot without another hive walk. Queries matching no bees return their non-bee IDs as skipped without a location scan.

### Archive Name Collisions

Bee generation checks live candidate directories across the currently loaded hives and does not search cemeteries (see [Uniqueness](#uniqueness)), so a new bee can reuse the ID of a bee archived under its plain ID name. Moving it to `cemetery/<bee directory name>` would nest it inside the earlier bee's directory, so the undertaker refuses any bee whose cemetery target already exists, as a directory, a file or a dangling symlink:
- Every bee is checked before the cemetery is created or anything moves; one existing target fails the whole run with nothing moved (`Phase 1 failed: not archiving bee '<id>': <target> already exists in the cemetery. No bees were moved.`)
- The target is checked again just before each move, since another run can create it after the first check. That bee stays in the hive and the run fails; as for any phase 1 move failure, bees moved earlier in the run stay in the cemetery and keep their plain ID names, since phase 2 does not run
- A bee archived under its GUID name leaves no collision: a bee reusing its ID is archived beside it under its own GUID

### Exclusion from Active Operations

The cemetery is excluded from ordinary ticket reads and modifications, queries, linting, indexing and live path resolution. Strict traversal excludes it without a blocklist, as a natural consequence of the positive-match approach described in the Directory Traversal section below. The linter's deep traversal, which also enters non-ticket directories, skips `cemetery/` by name.

The location-only exception covers `show-ticket`, `update-ticket`, `delete-ticket`, `append-ticket-body`, `edit-ticket-body`, `move-bee` and `clone` (MCP `show_ticket`, `update_ticket`, `delete_ticket`, `append_ticket_body`, `edit_ticket_body`, `move_bee` and `clone_bee`). Initially unresolved explicit archived targets can receive `archive_hints`, without returning contents or changing files; callers open the reported files directly. See [PRD §8.2](../PRD.md#82-show-ticket) for the schema, ordering and ID forms, and [§16.3](../PRD.md#163-archived-ticket-exclusion) for scope and eligibility.

Archive lookup receives only the command's searched hives; archives outside that collection supply no hints. The public boundary is defined in [PRD §16.3](../PRD.md#163-archived-ticket-exclusion), and selection is described in [MCP ticket operations](mcp_server.md#mcp_ticket_ops-module).

## Ticket ID System

### Purpose

Provide type-prefixed ticket identifiers that encode parent hierarchy and avoid visual ambiguity on case-insensitive filesystems.

### ID Format

- **Type-prefixed format**: `{type_prefix}.{shortID}`
- **Bee (t0)**: `b.xxx` (3-char) — Examples: `b.amx`, `b.x4f`, `b.r8p`
- **Tier 1 (t1)**: `t1.xxx.yy` (3-char base + 2-char segment) — Examples: `t1.amx.12`, `t1.r8p.9c`
- **Tier 2 (t2)**: `t2.xxx.yy.zz` (3-char base + two 2-char segments) — Examples: `t2.amx.12.49`, `t2.r8p.9c.zk`
- **Tier N**: `t{N}.xxx(.yy){N}` — 3-char base + N period-separated 2-char segments
- **Depth**: Each additional tier adds a two-character segment; the ID validator has no T9 depth cap

### Character Set

**Lowercase-only Modified Crockford Base32** (34 characters):
- **Allowed**: digits `1–9` and lowercase letters `a–k`, `m–z`
- **Excluded**: `0` (zero), uppercase `O`, uppercase `I`, lowercase `l`, and all uppercase letters

### Hierarchical Prefix

A child ticket's shortID is the parent's shortID plus 2 new random characters. The full parent chain is embedded in the ID — no filesystem lookup required to determine ancestry.

Example chain:
- Bee: `b.abc`
- T1 child: `t1.abc.12`
- T2 grandchild: `t2.abc.12.49`

### Uniqueness

Creation and linting use different collision checks:
- **Bees**: Generation checks candidate directories across all existing hive paths in the currently loaded configuration, even when a target hive is supplied. After repeated collisions, it gathers root entries from those hives into an exclusion set. This is a collision check, not an atomic reservation or a guarantee across invisible scopes.
- **Child tiers**: Generation claims a new directory under the parent, retrying if the directory already exists.
- **Linting**: Duplicate detection compares IDs case-insensitively within the scanned hive.

## Ticket Schema Versioning

### Purpose

Add schema versioning to ticket YAML frontmatter for future-proof ticket identification and schema evolution support.

### Version Field in Frontmatter

- **Field name**: `schema_version`
- **Current version**: `"0.1"` (from `src/constants.py`)
- **Location**: YAML frontmatter
- **Requirement**: Mandatory for all tickets
- **Set at**: Ticket creation time (automatically by factory functions)

### Schema Version Constant

Single source of truth: `SCHEMA_VERSION` in `src/constants.py`

### Ticket Frontmatter

Tickets carry their ID, type, title, schema version, status and creation timestamp in YAML frontmatter. Bees also carry `reference_materials`, which may be null. A child carries its parent's ID in `parent`; its type identifies the configured tier. The `Ticket` model in `src/models.py` defines the fields.

**Unsupported Frontmatter Fields**: The linter reports `disallowed_field` only for `owner`, `description`, `created_by`, `updated_at`, `bees_version`, and `ticket_status`. Other unknown keys are not flagged. The reader's `_filter_ticket_fields()` keeps only Ticket model fields, so unknown and deny-listed keys are dropped whenever bees rewrites that ticket, including `update-ticket`, nonempty `append-ticket-body`, and `sanitize-hive` auto-fixes for other issues. Tickets not rewritten keep their keys on disk. See Disallowed Fields Detection in [validation.md](validation.md#validation-rules).

**Priority Field**: `priority` is an optional field on every tier (the `Ticket` model carries it for bees and child tiers alike).

- **Stored value**: an integer when set. The reader is permissive like every other field: it passes the stored value through unvalidated, so a non-integer value loads as written and is reported by the linter (see [Type/Value Validation](validation.md#typevalue-validation)).
- **Unset**: an unset priority is never written to the file. A `null` or empty-string value reads as unset, and the writer drops it on both serializer paths (the fast serializer and the `yaml.dump` fallback), so a ticket with a null or empty priority is rewritten without the key. Any other value is written exactly as stored.
- **Rewrite paths**: every operation that rewrites a ticket file keeps the priority, because rewrites serialize the whole `Ticket` model rather than a field subset. `move-bee` moves the ticket directories, so the files are untouched. `clone-bee` copies the priority to every copy in the cloned subtree.
- **Output**: `show-ticket` returns `priority`, `null` when the ticket has none.

### Validation

The `read_ticket()` function validates `schema_version` field presence in frontmatter:

- Validation occurs immediately after parsing frontmatter
- Raises `ValidationError` if field is missing
- Error message: "Markdown file is not a valid Bees ticket: missing 'schema_version' field in frontmatter"
- Critical for hierarchical storage: distinguishes ticket files from other markdown files in directory tree

### Guarded body edits

`edit_ticket_body` captures the original file bytes before calling the normal ticket reader. Its write passes those bytes as `expected_content` to `write_ticket_file()`. After serializing and closing the temporary file, the writer compares the current target bytes immediately before the atomic rename. A changed or missing target raises `TicketChangedError`, removes the temporary file, and leaves the target and cache untouched by the writer. The edit core returns `concurrent_modification`, asking the caller to reread and retry. Comparing the whole file also protects concurrent metadata changes.

This is a best-effort optimistic check. The filesystem offers no atomic compare-and-swap, and filesystem locks are prohibited by the engineering guide. A write can still race between comparison and rename. Other write operations retain their existing behavior; callers needing stronger coordination must keep one writer per ticket. All ticket parsing still goes through `read_ticket()`; the byte snapshot is used only for comparison.

### Cache-Backed Reads

Parsed `Ticket` objects are loaded through `read_ticket()`, which by default uses an in-memory cache validated against each file's stat signature. Single-ticket reads and bulk operations like `list_tickets()` and `infer_ticket_type_from_id()` retain this default; Archive Lookup's GUID-confirmation reads explicitly use the uncached mode. See [caching.md](caching.md#read-through-behavior) for both read paths and the pipeline exception: query evaluators parse frontmatter directly into dictionaries without using the ticket cache.

### Design Rationale

- **String version** (not int) allows flexibility for minor versions or branches (e.g., "1.1.1", "2.0-beta")
- **Stored in frontmatter** (not body) for efficient scanning without parsing full markdown
- **Set at creation time** (not dynamically) creates immutable audit trail of when ticket was created
- **Enables future schema evolution**: queries can filter by version

## Frontmatter Delimiters

**Design Decision**: A ticket file starts with a `---` line, and its frontmatter ends at the closing delimiter: the first later line that starts with `---` (`parse_frontmatter` in `src/parser.py`). Three dashes anywhere else, inside a value or on an indented line of a multi-line value, are part of the YAML. A file with no closing line is a `ParseError` ("invalid frontmatter format"). The line need only start with `---`, so a hand-written closing line with trailing spaces or text still closes the frontmatter; any text after the `---` starts the body. The YAML handed to `yaml.safe_load` runs up to and including the newline that ends the last frontmatter line, and keeps any empty lines before the closing delimiter: they belong to a keep-chomped (`|+`) value written last, which would otherwise lose its trailing newlines. If that slice is a YAML error (a hand-edited file whose last frontmatter line ends with a tab), the parse is retried once with the slice fully stripped, so such a file still reads.

**Writer contract**: `serialize_frontmatter` (`src/writer.py`) never starts a line between the delimiters with `---`, in the fast serializer and the `yaml.dump` fallback alike. Each field's line starts with its key, list items start with `- `, and the lines of a multi-line value are indented. Files are read with universal newlines, so a raw `\r` in a value would start a new line, and YAML also breaks lines at NEL, LS and PS. So a string holding any of those is written double-quoted with the break escaped, and a multi-line list item goes to the `yaml.dump` fallback, which indents its lines. A writer change that breaks this lets a value close the frontmatter early: the read then fails, or silently drops the later fields.

**Quoting contract**: every string the writer writes reads back exactly through `parse_frontmatter`. The fast serializer (`fast_serialize_frontmatter`) writes each string in the first style that is proven to read back unchanged, and raises `ValueError` for the rest, so `serialize_frontmatter` writes the whole frontmatter with the `yaml.dump` fallback (which double-quotes and escapes):

- **Plain**, only when `_is_plain_safe` proves it: printable characters only, with no tab, line break or byte order mark; no leading YAML indicator; no leading or trailing whitespace; not `-` alone or `- ` followed by text (a block sequence); no `: `, trailing `:` or ` #`; and PyYAML's own resolver, the one `yaml.safe_load` uses, resolves it to a string, not null, bool, int, float, timestamp, merge or value. Asking the resolver, not a hand-kept list of keywords and number shapes, is what keeps values such as `0x1F`, `1:20`, `<<` and `=` quoted. Two further checks quote what PyYAML would read as a string but another reader would not, and keep the output of version 0.8.4 so an unchanged save does not rewrite files: `null`, `true`, `false`, `yes`, `no`, `on`, `off` and `~` in any case, and anything Python `float()` accepts (`1e3`, `nan`, `inf`). A string that only starts like a timestamp, such as `2024-01-15 sync`, is plain (0.8.4 quoted it; the one intended difference).
- **Single-quoted**, for any other one-line string of printable characters. Tabs are allowed here: PyYAML ends a plain scalar at a tab, but keeps it inside quotes.
- **Literal block (`|`)**, for a string holding `\n` and otherwise only printable characters and tabs. Chomping follows the trailing newlines: `-` for none, clip for one, `+` for more than one or for a value of only newlines. When the first non-empty line starts with a space, the indentation indicator `2` is given, since YAML would otherwise take that space as the block's indentation.
- **Fallback**: control characters, a byte order mark, non-printable code points (non-characters, lone surrogates), line breaks other than `\n`, and multi-line list items.

A new check in the fast serializer must keep this contract: when in doubt, raise `ValueError` and let the fallback write the value.

**Other readers**: `docker/ci_plan.py` (`read_frontmatter`, stdlib only) and the v2→v3 migration (`_parse_md_frontmatter`) also end the frontmatter at the first later line that starts with `---`. A new reader must do the same, never split the file on every `---`. The migration also reads and writes the body the way `parse_frontmatter` and `write_ticket_file` do (only the closing line's end, the blank separator line and one trailing newline are removed and added again), so migrating a ticket keeps a body's leading blank lines and trailing newlines. It also applies the same one-time stripped retry on a YAML error, and writes the frontmatter with the writer's `BlockScalarDumper`, so values holding `\r`, NEL, LS or PS are double-quoted and survive the migration.

## Ticket Type System

### Type Definition

**Location**: `src/types.py`. `TicketType` admits the literal bee type and strings for dynamically configured child tiers.

### Design Decision

Dynamic tier types come from the hive-resolved `child_tiers` configuration, with hive, scope, global and default fallback.

**Rationale**:
- **Extensibility**: Supports arbitrary tier hierarchies (t1, t2, t3...) without code changes
- **Type Safety**: Preserves "bee" as explicit literal while allowing string-based tier types
- **Configuration-Driven**: Valid types determined by the hive-resolved `child_tiers`

### Runtime Validation

The type system enforces validation at two levels:

**1. MCP Function Validation** (`src/mcp_ticket_ops.py`):
- Builds valid types set from `{"bee"}` + `child_tiers` config keys
- Called by `_create_ticket()` before any ticket creation operations
- Raises `ValueError` for unrecognized types

**2. Model Validation** (`src/models.py::Ticket.__post_init__`):
- Permissive — accepts any type value at instantiation
- Allows corrupt tickets to load for linter inspection

### Valid Types by Configuration

A bees-only hive has an empty child-tier override and accepts only bees. A hive defining t1 accepts bees and t1 children; adding t2 and t3 permits those deeper tiers. Creation also accepts each configured tier's singular and plural display names.

## Hierarchical Storage Architecture

### Design Decision

Bees uses hierarchical storage where each ticket is a directory containing its markdown file, with child tickets nested as subdirectories within their parent's directory.

### Rationale

- **Human-navigable structure**: Parent-child relationships visible from filesystem itself
- **Natural organization**: Directory nesting mirrors ticket ownership hierarchy
- **Source of truth principle**: Filesystem placement follows valid, ID-consistent parent links; see [Source of Truth Principle](#source-of-truth-principle)
- **Auto-maintained structure**: Linter, outside detect-only mode, enforces correct directory locations for parent links that agree with the ticket ID and tier rules
- **Accidental move recovery**: File manager accidents are auto-corrected on next linter run when parent links remain valid

### Implementation

**Path Format**: `{hive_root}/{ticket_id}/{ticket_id}.md` for bees, with recursive nesting for children

Examples:
```
# Hierarchical storage
backend/b.amx/b.amx.md
backend/b.amx/t1.amx.1j/t1.amx.1j.md
backend/b.amx/t1.amx.1j/t2.amx.1j.4p/t2.amx.1j.4p.md
frontend/b.r8p/b.r8p.md
```

### Directory Naming Convention

**Critical Constraint**: Directory name must exactly match ticket ID
- Pattern: `{ticket_id}/{ticket_id}.md`
- Example: Ticket `b.amx` lives in directory `b.amx/` as file `b.amx.md`
- Violation: File `b.amx.md` in directory `other_name/` is invalid and will be moved by linter

### Key Functions

**`walk_hive()`** (`src/paths.py`):
- The one directory walker for hives: walks top-down like `os.walk`, yielding sorted subdirectory lists
- Takes an optional `enter` predicate on subdirectory names; only accepted subdirectories are entered
- Takes optional `skip_dirs`, directories below the walk root pruned like another hive's root (the linter passes its foreign subtrees); paths not inside the walk root are ignored
- Takes optional keyword-only `onerror`, forwarded to `os.walk` for directory-listing errors; the default `None` preserves existing callers' behavior of ignoring those errors
- Never enters another hive nested below the walk root (see [Nested Hives](#nested-hives)); the walk root itself is always walked, so it may be a hive root or a ticket directory
- Used by the ticket walkers below and directly by empty-directory cleanup, delete's subtree collection, and the undertaker's archive renames

**`find_enclosing_hive_root()`** (`src/paths.py`):
- Returns the root of another hive nested below a hive root that a given path lies in, or `None`
- Used through `hive_crossing_reason()` to refuse moving or deleting a directory that lies inside a nested hive, or a move into or onto one

**`find_nested_hive_root()`** (`src/paths.py`):
- Returns the first root of another hive found anywhere below a directory, or `None`
- Walks every directory below it, including hidden ones, `evicted/` and `cemetery/`, unlike the pruned walks
- Used through `hive_crossing_reason()` to refuse moving or deleting a directory that holds a nested hive, or a move into an existing target directory that holds one
- Used directly by `rename_hive` (folder rename) to refuse moving a hive folder that holds another hive

**`hive_crossing_reason()`** (`src/paths.py`):
- The shared check before moving a whole directory of a hive to a target, or deleting it (see [Nested Hives](#nested-hives))
- Returns why the operation would cross into another hive, naming the path and that hive's root, or `None`. In order: the source, then the target, lies inside another hive (`find_enclosing_hive_root()`); another hive's root lies below the source, which the move would carry or the delete would remove (`find_nested_hive_root()`); the target already exists and holds another hive
- The target is optional: without one (a delete, or a move into another hive) only the source is checked
- Used by the linter's directory enforcement (`_move_crosses_hive()`), move-bee, the undertaker's phase 1 and delete

**`find_foreign_subtrees()`** (`src/paths.py`):
- Returns the foreign subtrees (`ForeignSubtree`: root, owner ticket ID, ticket IDs, ticket files) among the ticket files found below a hive root (see [Foreign Ticket Subtrees](#foreign-ticket-subtrees))
- Takes the hive root, the ticket files, and two functions giving a ticket's parent from its file and from its ID, to know the ancestors, and an optional `children_of_file` giving a file's `children`, so a ticket its parent lists is vouched for (without it, lineage only)
- Used by the linter's `TicketScanner` to leave such tickets out of its scan

**`iter_ticket_files()`** (`src/paths.py`):
- Primary traversal function for well-structured hives
- Uses positive-match traversal: only enters directories whose names match the ticket ID pattern
- Yields paths matching the `{ticket_id}/{ticket_id}.md` convention
- Never enters a nested hive
- Used by `list_tickets()`, query operations, index generation, and the subtree scans of move-bee, clone-bee and delete (cache eviction)

**`iter_ticket_files_deep()`** (`src/paths.py`):
- Broader traversal for the linter
- Enters all directories except hidden ones, `evicted/` and `cemetery/`, and never enters a nested hive
- Finds tickets even in wrong locations or with non-standard directory names
- By default yields tickets in foreign subtrees too; the linter's `TicketScanner` filters those out after discovery
- Optional keyword-only `skip_dirs` accepts an iterable of string or path-like roots to prune through `walk_hive()`; roots outside the hive are ignored, and the default empty iterable preserves discovery behavior
- Used for scanning misplaced or invalid tickets and for directory enforcement's temporary path map, which prunes known foreign roots; see [Directory Structure Enforcement](validation.md#validation-rules) for map lifetime and duplicate selection

**`iter_archive_ticket_files(cemetery_root)`** (`src/paths.py`):
- Cemetery traversal from an explicitly selected root, used by `lookup_archive_hints()` in `src/archive_hints.py`
- Uses `walk_hive()` with ticket-ID or Long-Form-ID directory recognition and a raising `onerror` callback
- Yields archived ticket files across complete, skipped and file-only renames; see [Directory Traversal](#directory-traversal) for layout and boundary rules

**`find_ticket_file()`** (`src/paths.py`):
- Locates a specific ticket's file by ID using selective traversal
- Supports both strict mode (default, ticket-ID directories only) and deep mode (for finding misplaced tickets)
- Never enters a nested hive, in either mode, nor any directory in the optional `skip_dirs`
- Used by move-bee and clone-bee to locate a ticket (strict mode); the undertaker locates its matches together with one `iter_ticket_files()` walk

**`get_ticket_path()`** (`src/paths.py`):
- Builds the path with `compute_ticket_path()`, with no directory walk
- Returns the path only if the file exists there
- Raises `FileNotFoundError` if ticket doesn't exist

**`compute_ticket_directory()`** (`src/paths.py`):
- Computes target directory path for new ticket creation
- For bees (no parent): Returns `{hive_root}/{ticket_id}/`
- For children (with parent): Returns `{parent_dir}/{ticket_id}/`
- Used by ticket writer to determine where to create new ticket directory

**`list_tickets()`** (`src/paths.py`):
- Delegates to `iter_ticket_files()` for selective traversal
- Collects tickets across registered hives. Per-hive index generation scans that hive directly with `iter_ticket_files()`, preserving nested-hive ownership instead of filtering this combined list by path prefix.
- Validates `schema_version` field presence in frontmatter
- Performance: O(n) where n = ticket directories in hive tree

**`infer_ticket_type_from_id()`** (`src/paths.py`):
- Delegates to `get_ticket_type()` for an ID-only `read_ticket()`, using a cached path or `compute_ticket_path()` over configured hives, with no directory walk; see [Read-Through Behavior](caching.md#read-through-behavior)
- Parses YAML frontmatter to extract `type` field
- Validates `schema_version` field presence
- Returns type from frontmatter (authoritative source)

### Directory Traversal

**Design Decision**: Strict traversal uses positive matching to discover live ticket directories: only directories whose names match the ticket ID pattern are entered. Cemetery discovery has its own utility that also recognizes Long-Form IDs; it does not change live discovery.

**Rationale**:
- **No hardcoded exclusion lists**: Adding new special directories (like `/cemetery`) requires no code changes to traversal logic
- **Self-maintaining**: Any non-ticket directory at any level of the tree is automatically ignored
- **Forward-compatible**: Future special directories are excluded by default without updates

**Traversal utilities**:

- **Strict** (`iter_ticket_files`): Only enters ticket-ID directories. Used for all normal operations — queries, indexing, path resolution. Naturally excludes `/cemetery`, `.hive/`, `evicted/`, and any other non-ticket directory.
- **Deep** (`iter_ticket_files_deep`): Enters all non-hidden directories except `evicted/` and `cemetery/` (hidden ones include `.hive/`). Used by the linter to find misplaced tickets that may have ended up in unexpected locations. This broader scan is necessary because a misplaced ticket's parent directory won't match the ticket ID pattern, so strict traversal would miss it.
- **Cemetery** (`iter_archive_ticket_files`): Starts at the selected cemetery root and enters only directories recognized by `is_ticket_id()` or `is_long_form_id()`. A Long-Form ID is a tier prefix followed by a full GUID. Hidden and non-ticket directories, including `artifacts/` and foreign subtrees rooted in non-ticket folders, are excluded.

The cemetery walker yields a directory's matching `<directory name>.md` file. In a ticket-ID directory, it also yields a Long-Form-named `.md` file when its tier matches and its GUID starts with the directory's short-ID characters, dots removed. These rules cover complete, skipped and file-only archive renames under renamed or unrenamed parents. Discovery uses listed names, without parsing frontmatter. All three utilities distinguish listed files from subdirectories, so ticket directories ending in `.md` remain traversable and are never yielded as files.

All three utilities use `walk_hive()` to prune nested hives. Because the walk root itself is always visited, `lookup_archive_hints()` selects only the direct `cemetery/` under each supplied registered path and checks resolved ownership before walking. Absent or non-directory cemeteries are skipped.

`ArchiveHiveBoundary` in `src/paths.py` resolves each searched root independently. `_archive_registered_roots()` builds an `ArchiveRootSnapshot` from raw registration paths in every scope, including resolvable registrations whose other settings archive selection rejected. `lookup_archive_hints()` shares a returned snapshot across hive scans within that call and refreshes it on the next call. `_resolve_archive_path()` distinguishes proven symlink loops (`ELOOP`) from other resolution failures: a looping registration is omitted with a warning without making the snapshot incomplete; any other registration resolution error warns and marks it incomplete. Registration warnings name the hive, scope and cause and occur once per registration per lookup.

With a complete snapshot, `is_foreign()` checks the resolved cemetery itself, then its ancestors nearest first: an owner has a `.hive/` directory or is a registered root, with registrations compared by resolved path. The searched root establishes its own boundary, even without a marker or registration. Thus aliased and nested searched roots retain their own archives. A foreign-owned cemetery is skipped before traversal; no owner permits search, including a cemetery linked outside the searched root. For each yielded file symlink, the same check starts at its resolved target's parent before any name matching or GUID read. Foreign links are omitted without losing own matches; own and unowned links remain eligible.

With an incomplete snapshot, every yielded file symlink and every linked cemetery is skipped with a warning before nearest-owner checks, even when its target lies inside the searched root. A cemetery counts as linked when its resolved path differs from the resolved searched root plus `cemetery`; an alias in the searched root's own spelling alone does not qualify. Ordinary cemeteries and regular files keep their normal boundary and traversal rules, preserving healthy matches, including ordinary files beside a skipped file link.
A hive registered only through a path bees cannot resolve is not known as an owner, so if that path points at a searched hive's ordinary cemetery, that cemetery counts as the searched hive's.

Descendant directory symlinks are not traversed, and regular yielded files need no repeated ownership resolution. Hint paths retain the registered lexical absolute spelling. These archive-only checks leave `find_enclosing_hive_root()`'s lexical mutation-guard contract and the shared walker's existing pruning unchanged.

The cemetery walker supplies a raising `onerror` callback so directory-listing failures reach the Archive Lookup. An `OSError` or `ValueError` (including `ConfigLoadError`) from traversal, resolving the searched root, cemetery or yielded file link, marker probing or loading global config warns and discards that hive's complete partial result and internal child-match metadata, preserving healthy hives' matches. Failed config loads are retried for later hives. These failures never count as an unowned target; they differ from the registration errors and per-path skips above.

### Nested Hives

**Design Decision**: A hive may sit inside another hive's directory (e.g. hive `plans` at `Ideas/Plans/` inside hive `ideas` at `Ideas/`). The nested hive's tickets belong to it alone: no walk of the enclosing hive enters its directory.

**Boundary**: A directory below the walk root belongs to another hive when it holds its own `.hive/` directory or is the root of a hive registered in any scope of the global config. Either is enough, so an unregistered directory with a `.hive/` and a registered hive root without one both count. Both the walk root and each registration match by absolute path and resolved location, so a registration through a symlink also protects a markerless nested hive. Returned boundary paths retain the walk root's spelling for traversal and mutation-guard comparisons.

**Pruning**: `walk_hive()` neither yields such a directory nor visits anything under it, including roots registered through aliases that resolve inside the walk. The walks over a hive's tree all go through it: the linter scan, `find_ticket_file()`, directory enforcement, empty-directory cleanup, `list_tickets()`, queries, index generation, and the subtree scans of move-bee, clone-bee, delete and the undertaker. Only `find_nested_hive_root()` walks without pruning, since it is looking for such a directory. The `.hive/` check uses the listing `os.walk` already made. Registration paths are resolved once per walk from the config supplied to `walk_hive()` or `iter_ticket_files()`; when none is supplied, the global config is loaded once, so pruning adds no per-directory I/O. A required config load that fails because the file is malformed or unreadable raises `ConfigLoadError`; the walk never handles that failure by continuing with no registered hive roots (see [configuration.md](configuration.md#unloadable-config-file)).

**Rationale**:
- **Own configuration**: The nested hive has its own tiers, status values and layout. Linting its tickets against the enclosing hive's config would flag their tiers `unknown_tier` and move its bees to the enclosing hive's root, out of their own hive.
- **One owner per ticket**: Each ticket is scanned, fixed and moved only by the hive it lives in.

**Whole-directory moves and deletes**: Pruning applies to walks, but moving or deleting a directory takes everything in it. So every operation that moves or deletes a whole ticket directory first checks it with `hive_crossing_reason()`, and `rename_hive` checks a hive folder it would move with `find_nested_hive_root()`. Each refuses before changing anything, with a message naming the other hive's root:
- move-bee: a bee whose directory holds another hive is listed in `failed`; the other bees still move
- The undertaker: every bee is checked before anything is created or moved. A bee whose directory holds another hive, or whose `/cemetery` target is or lies inside one, or already exists and holds one, fails the whole run (`Phase 1 failed: ... No bees were moved.`). An existing target that holds no hive is refused too (see [Archive Name Collisions](#archive-name-collisions))
- delete: a ticket whose directory holds another hive or lies inside one is not deleted, and no dependency is cleaned (`delete_failed`; in a bulk delete it is listed in `failed` and the other IDs proceed)
- `rename_hive` with folder rename: a hive folder holding another hive is not renamed (`nested_hive`), since the move would leave that hive's registered path stale. Renaming with `rename_folder=False` still works, as does a rename whose folder already has the new normalized name, since that folder does not move
- The linter's directory enforcement: never carries a nested hive along with a ticket's directory, nor moves a ticket's directory into an existing target directory that holds one (see [Linter Enforcement](#linter-enforcement))

**Limits**:
- An unregistered nested hive (one marked only by `.hive/`) is walked by no registered hive, so its tickets are not in `sanitize_hive`'s cross-hive ticket map (see [validation.md](validation.md#nested-hives)).

### Foreign Ticket Subtrees

A ticket's folder can hold arbitrary content, e.g. a test fixture with its own `tickets/` tree and no `.hive/` marker, at `b.abc/fixtures/tickets/`. It follows the `{ticket_id}/{ticket_id}.md` convention, so it looks like the hive's own tickets once something walks into it. A foreign subtree is such a tree under a non-ticket directory inside an unrelated ticket's folder; the linter leaves it alone and warns about it. The rule, the limits and the enforcement are in [validation.md](validation.md#foreign-ticket-subtrees).

### Integration with Schema Versioning

- Hierarchical storage scans YAML `type` field AND `schema_version` to identify tickets
- Schema version distinguishes ticket markdown files from other markdown files in directory tree
- Hierarchical pattern enforcement (directory name = file stem) provides additional validation layer
- Validation requirement: all ticket files must match both hierarchical pattern AND have `schema_version` field

## Source of Truth Principle

### Frontmatter and ID Consistency

**Design Decision**: YAML frontmatter fields (`parent`, `children`) describe ticket relationships, and filesystem structure is derived from valid parent links. A child's immutable parent is encoded in its ID; `parent` must agree with `parent_id_from_ticket_id()`. An edited `parent` cannot override that ID or authorize reparenting.

**Rationale**:
- **ID consistency**: Keeps frontmatter relationships and directory placement compatible with ID-based lookups
- **Programmatic access**: Relationships can be queried without filesystem traversal
- **Validation simplicity**: Linter can detect and correct misplaced tickets automatically
- **Recovery from accidents**: Manual file moves are auto-corrected on next linter run when parent links remain valid

### Linter Enforcement

Outside detect-only mode, the linter's `enforce_directory_structure()` method ensures filesystem matches valid frontmatter parent links:
- Skips `move_directory` and parent backlink repair (`add_child`) for tickets flagged `parent_id_mismatch`, `bee_has_parent` or `invalid_tier_parent`
- Reports `parent_id_mismatch` on every run when a child's frontmatter parent is missing, null, empty or contradicts its ID, naming both parents and the required `parent:` correction. If the file is already off its ID path, the message names its current and expected locations too. Sanitize never rewrites that parent or auto-restores the already-moved file; both need manual repair, and the hive remains in error until the mismatch is resolved
- A dangling child parent is never cleared, including with `auto_fix_dangling_refs` enabled, and the child is not moved; the same missing-parent error is reported with either setting
- Skips directory enforcement for an ID with an unloadable copy and descendants linked through it, even if another copy is readable; invalid parent links also block descendants. See [load failures and reference safety](validation.md#validation-rules)
- Refuses a directory move that would carry a discovered ticket off its existing ID path, including inside an ancestor's directory, with `move_target_conflict` naming the protected file
- Reads the valid `parent` field from ticket frontmatter
- Verifies ticket directory is located under parent's directory
- If misplaced, automatically moves ticket directory (and all children) to correct location
- For bees (no parent), verifies directory is at hive root level
- Checks tickets parents first (by ancestor count through `parent` links), so a parent misplaced inside its child's directory moves out first and the child follows in the same run
- Never deletes anything: an existing target directory is merged into, including one that holds the misplaced ticket itself (e.g. a bee at `b.abc/misc/b.abc/`, moved through a temporary `b.abc.moving-XXXX/` directory beside the target). A move that would overwrite an entry of the target, or nest the target inside the ticket's own directory, is refused with `move_target_conflict` and nothing is moved. Each entry name is checked again just before it moves, so a name taken during the merge is never overwritten either (see [validation.md](validation.md#validation-rules), Directory Structure Enforcement)
- A move that fails partway is reported as `directory_enforcement_failed`; afterwards only emptied directories (the temporary one and those left on the way) are removed. A ticket left behind is found as misplaced later in the same run or on the next; a non-ticket file left behind stays until moved by hand
- Never makes a move that crosses a nested hive's boundary: out of a nested hive, into or onto one, carrying one along with the ticket's directory, or into an existing target directory that holds one. It reports `cross_hive_move_blocked` and moves nothing (see [validation.md](validation.md#nested-hives))

**Auto-correction flow**:
1. User accidentally moves `t1.amx.12/` directory to wrong location via file manager
2. `sanitize_hive` runs the linter (the watcher in `src/watcher.py` would also trigger it, but nothing in the CLI or MCP server starts the watcher)
3. Linter reads `parent` field from `t1.amx.12.md` frontmatter
4. Linter verifies `t1.amx.12/` directory is under parent's directory
5. If misplaced, linter moves `t1.amx.12/` directory to correct location under parent
6. `generate_index` brings `index.md` up to date

## Immutable Parent Relationships

### Design Decision

Parent relationships cannot be changed after ticket creation. Once a ticket is created with a parent, that relationship is permanent.

### Rationale

- **Stable directory hierarchy**: Prevents filesystem churn from re-parenting operations
- **Simplifies validation**: No need to handle directory moves during update operations
- **Clearer ownership**: Tickets permanently belong to their original parent
- **Prevents structural instability**: Re-parenting can break deeply nested hierarchies

### Implementation

The `update_ticket()` interface in `src/mcp_ticket_ops.py` does not expose parent or children parameters. Parent is set at creation; child creation and deletion maintain parent backlinks. Deleting a ticket removes its directory subtree and removes it from its surviving parent's children. External dependency cleanup is separately controlled by the global `delete_with_dependencies` setting.

## Hive Colonization

### Directory Creation

When creating a new hive via `colonize_hive`, supply its name and path, with optional child-tier overrides:

1. **Name Normalization**: Converts display name to normalized identifier
2. **Path Validation**: Requires an absolute path within the caller root; creates missing parent directories
3. **Uniqueness Check**: Verifies normalized name doesn't exist in registry
4. **child_tiers Validation**: Validates optional per-hive tier configuration if provided (Step 4.5)
5. **Directory Structure**: Creates `/.hive` directory
6. **Identity Marker**: Writes `.hive/identity.json` with hive metadata and optional hive-level config overrides
7. **Config Registration**: Registers hive in `~/.bees/config.json`

**Note**: Only the `.hive/` directory is created during colonization. Ticket directories are created when tickets are written.

### child_tiers Parameter

The optional `child_tiers` parameter allows setting per-hive tier configuration at hive creation time:

**Parameter Semantics**:
- `None` (default): Hive inherits tier configuration from scope/global via fallback chain
- `{}` (empty dict): Hive operates in bees-only mode (no child tiers)
- Populated dict: Hive uses its own tier hierarchy, mapping tier IDs to singular and plural display names

**Config storage**: Hive-level child-tier and status overrides live in `.hive/identity.json`. A custom hierarchy stops fallback; an empty child-tier override selects bees-only mode; an absent override inherits from scope or global configuration. Scope and global defaults remain in `~/.bees/config.json`, whose scope registrations locate the hives.

For complete details on child_tiers resolution and fallback behavior, see `docs/architecture/configuration.md`.

### Re-registering an Existing Hive

An already registered name is rejected. Re-registering an existing marker after abandonment preserves its `created_at` value and rewrites identity metadata and resolved overrides; creating the marker directory leaves existing ticket directories in place.

## Storage Best Practices

### Ticket Identification

Always validate `schema_version` field when scanning for tickets to distinguish ticket files from other markdown content. Additionally, verify hierarchical pattern: directory name must match file stem.

### Path Resolution

**For existing tickets**: Use `get_ticket_path()`, which computes the expected path and checks its existence without scanning; see [Key Functions](#key-functions).

**For new tickets**: Use `compute_ticket_directory()` to determine where to create the ticket directory based on parent relationship

Never construct ticket paths manually. Always use provided path resolution functions.

### Directory Creation

When creating new tickets:
1. Use `compute_ticket_directory()` to determine target directory path
2. Create the ticket directory: `{ticket_id}/`
3. Write the markdown file inside: `{ticket_id}/{ticket_id}.md`
4. For child tickets, ensure parent directory exists first

### Type Information

Read ticket type from the YAML frontmatter `type` field, not from filesystem location.

### Directory Structure Enforcement

For a misplaced ticket with valid parent links, let the linter restore its directory structure:
- Linter will auto-detect on next run (`sanitize_hive`; the watcher is not started by the CLI or MCP server)
- Linter will move ticket directory (and all children) to correct location
- Run `generate_index` afterwards to refresh `index.md`

For `parent_id_mismatch`, restore `parent:` to the ID-encoded parent named in the error. If the message also reports an off-ID-path file, restore that location manually; sanitize leaves this damage in place and continues reporting it on subsequent runs.

### Hive Recovery

Config-based lookup is primary method. The `.hive/identity.json` marker enables recovery via `scan_for_hive()` when config entries are stale, but write operations should fail fast without automatic recovery.
