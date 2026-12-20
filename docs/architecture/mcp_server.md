# MCP Server Architecture

## Overview

The Bees MCP (Model Context Protocol) server provides a standardized interface for ticket operations while maintaining relationship consistency. Built with FastMCP 3.x on the MCP Python SDK 1.x, the server exposes tools that AI agents and clients can use to manipulate tickets and hives safely.

The shared FastMCP server is initialized with `version=get_version()` from `src/version.py`. The MCP `initialize` reply reports `serverInfo.name` as `bees` and `serverInfo.version` as the installed `bees-md` version (`unknown` when package metadata is unavailable) on both stdio and HTTP, matching `bees --version`, `start_server` and `health_check`.

## Design Goals

1. **Relationship Consistency**: Automatically maintain reciprocal relationships (see `relationships.md`)
2. **Schema Validation**: Enforce ticket type rules (e.g., subtasks must have parent, bees cannot)
3. **Atomic Operations**: All relationship updates succeed or fail together
4. **Tool-Based Interface**: Standard MCP tool schemas for interoperability
5. **Health Monitoring**: Server lifecycle management and readiness checks
6. **Consistent Error Handling**: Two-tier error model. The MCP adapter layer in `mcp_server.py` raises `ValueError` for input validation errors (malformed parameters, mutual exclusivity violations, file read failures). Core functions return structured error dicts (`{"status": "error", "error_type": "...", "message": "..."}`) for domain errors (ticket not found, hive not found, invalid status, write failures, etc.). Config-domain exceptions are adapted to `config_load_error`, `config_error`, `config_conflict` or `config_hard_links_unsupported`, including the affected `path`. Publication problems after a config commit remain success responses with a `warnings` list (see [Config API](configuration.md#config-api)).

## HTTP Transport Architecture

HTTP transport uses uvicorn ASGI server for MCP communication.

**Entry point**: `bees serve --http` starts the HTTP server. The `--host` flag sets the bind address (default `127.0.0.1`) and `--port` sets the port (default `8000`). Use `--test-config` to run with an ephemeral in-memory config that bypasses `~/.bees/config.json` (see [Test Mode](configuration.md#test-mode---test-config)). The port comes from `--port`, else `http.port` in the global config, else `8000`. The server refuses to start when the global config cannot be loaded (see Startup sequence).

**Startup sequence**. After checking the `[serve]` dependencies, the handler loads the selected global config, resolves the port and validates the scoped config, including undertaker schedules. See [startup diagnostics](#startup-diagnostics) for failures at each stage. It then builds the Starlette ASGI app, starts the undertaker scheduler if active, registers SIGINT/SIGTERM handlers and passes the app to uvicorn.

**Implementation**: The FastMCP framework provides HTTP transport through its `mcp.http_app` property, which returns a Starlette ASGI application instance. This application is passed to uvicorn, which handles the HTTP server hosting with configurable host, port, and logging settings. The architecture separates the MCP protocol handling (FastMCP) from the HTTP transport layer (uvicorn), allowing flexible deployment configurations.

**Deferred imports**: uvicorn, Starlette, and FastMCP are imported inside the `--http` handler rather than at module level, matching the same strategy used by `--stdio`. This keeps CLI startup fast for users who have not installed the `[serve]` extra.

**Documentation Structure**: The README includes a brief note about stdio transport for common usage.

## Stdio Transport Architecture

Stdio transport runs the MCP server as a subprocess communicating over stdin/stdout, the standard model for local MCP clients (Claude Code, OpenCode, etc.).

**How it works**: `bees serve --stdio` calls `mcp.run(transport="stdio", show_banner=False)`, which hands control to FastMCP's stdio loop. The process blocks until the client terminates it. Disabling the banner also skips FastMCP's PyPI update check and upgrade prompt. The module entry point in `src/mcp_server.py` also disables the banner. HTTP serves the shared app through uvicorn directly, without FastMCP's banner or update check.

**File-only logging**: All log output is redirected to `~/.bees/mcp.log` before the stdio loop starts. This is required because MCP JSON-RPC uses stdout for protocol messages — any log line written to stdout would corrupt the wire format.

**Lazy config loading**: Stdio mode does not check the config file at startup. The server starts with a malformed config, each tool call (except `health_check`) returns `config_load_error`, and calls succeed again once the file is fixed, with no restart.

**No undertaker**: The undertaker scheduler is not started in stdio mode. Stdio servers live and die with the client process, making background scheduling unnecessary and potentially harmful (the scheduler could interfere with clean shutdown).

**Config path override**: The `--config` flag calls `set_config_path()` before server initialization, allowing the caller to point at a non-default config file. This is useful for isolated test environments or multi-tenant setups.

**Deferred import strategy**: `start_server` and `mcp` are imported inside the `serve` command handler rather than at module level. This prevents `fastmcp` from being pulled in on every `bees` invocation, keeping CLI startup fast for users who have not installed the `[serve]` extra.

**`--http` flag**: Starts the HTTP server via uvicorn. See the HTTP Transport Architecture section for full details.

## Repository Root Resolution Strategy

Repository root resolution follows an adapter pattern. `mcp_server.py` owns this responsibility exclusively: each MCP tool adapter resolves the repo root from the client context (via `resolve_repo_root` from `mcp_roots.py`), sets `repo_root_context`, then delegates to the corresponding core function. Core functions read the repo root from the `repo_root_context` contextvar; they have no knowledge of MCP context.

**MCP Roots Protocol Support**:
- The MCP roots protocol is an optional protocol that allows MCP servers to automatically detect which repository the client is working in. The first root's local `file:` URI is percent-decoded to a filesystem path; only an empty host or `localhost` (case-insensitive) is local. Query and fragment are ignored. Non-local or invalid roots, including replies that fail validation, are ignored as handled protocol errors: no client root is available, so the explicit `repo_root` fallback applies.
- Root lookup sends `roots/list` only when the client advertises roots support; it does not require support for root-change notifications. The server bounds each request to five seconds (`ROOTS_LIST_TIMEOUT_SECONDS` in `src/mcp_roots.py`), even when `repo_root` is supplied. A timely reply's usable first root takes precedence over the explicit parameter and replaces this session's remembered root with the decoded path. On timeout, the server logs a warning and uses the same session's latest successful root, still ahead of explicit `repo_root`. With no earlier root, it uses `repo_root` or raises the required-root error. A client initialized with `capabilities: {}` takes the explicit-root/error fallback without a server-to-client request.
- After resolution, all 17 write adapters check a nonempty `repo_root` against the live or remembered client root before the queen write guard. A mismatch returns a structured `repo_root_mismatch` result with `status: error`, a message naming both folders and saying nothing was written, `client_root` and the supplied `repo_root`. Reads retain the resolution precedence above. Queens are refused too; their routing to other scopes by hive name is unchanged. Without a client root, the explicit fallback remains allowed.
- Remembered roots are weak-keyed by the actual SDK `ServerSession` object, so they end with the session and cannot cross into another session on stdio or a shared HTTP server. Stateless HTTP requests have separate session objects and cannot reuse another request's root. Only successful replies with a usable first root replace the remembered root; it is consulted only on timeout, not on empty replies or protocol errors. Root-change notifications do not invalidate it.
- The MCP SDK discards a reply arriving after the timeout; it may log an unknown-request-ID error. The late reply cannot update the remembered root, change the resolved root or satisfy a later request, and the session remains usable.
- **Implementation**: `get_client_repo_root(ctx)`, `resolve_repo_root(ctx, explicit_root)`, `check_repo_root_mismatch(resolved_root, explicit_root)` and `get_repo_root(ctx)` live in `src/mcp_roots.py`.
  - `get_client_repo_root` returns the first root as a Path, including the session's remembered root on timeout, or None for unsupported roots, an empty list, a timeout without an earlier root or a handled protocol error.
  - `resolve_repo_root` tries the client root (live or remembered on timeout), then explicit `repo_root`. If neither is available, it raises `ValueError` asking for `repo_root` and distinguishing no advertised roots support, no roots returned, a roots request error, and a timeout with no earlier root in this session.
  - `check_repo_root_mismatch` returns the refusal dict or `None`; it does not raise the refusal from root resolution. With a client root, an absolute explicit path is accepted when it resolves to the same absolute folder, following symlinks, or filesystem identity (`Path.samefile`) establishes equality. Filesystem checks run in worker threads. A subfolder, parent, relative path, `file://` string or different later advertised root is refused. Empty `repo_root` counts as omitted.
- **Client compatibility**:
  - Roots-enabled clients (Claude Desktop, OpenCode): Do not need `repo_root` when they supply a root within the deadline or a later timeout can use the same session's earlier root; otherwise need the explicit fallback
  - Basic MCP clients without roots support: Must provide `repo_root` for tools that require a root
  - Exception: `colonize_hive` also resolves with `resolve_repo_root`, then checks for a mismatch outside its resolution `try`/`except` and before its hive-path fallback. A mismatch returns immediately, whether the hive path is inside or outside the client root. Otherwise it uses the hive path itself as the repo root when neither the roots protocol nor `repo_root` gives a root or the hive path lies outside the root, so `repo_root` is optional for it even without roots support (see "colonize_hive Parameters" in `configuration.md`).

**MCP Adapter Layer**:
- Each tool registered in `mcp_server.py` is a thin adapter: it accepts `ctx` and optional `repo_root` from the MCP client, resolves the repo root, and delegates to a core function
- Core functions (`_create_ticket`, `_update_ticket`, etc.) are pure business logic with no fastmcp or mcp imports
- No module other than `mcp_server.py` and `mcp_roots.py` imports from `fastmcp` or `mcp`

**Parameter Design**:
- MCP adapter functions in `mcp_server.py` accept `ctx: Context | None` and optional `repo_root: str | None`; they handle resolution and inject it via `repo_root_context`
- Core functions do not accept `ctx` or `repo_root`; they read the repo root from the `repo_root_context` contextvar set by the adapter
- The shared `create_ticket` and `update_ticket` adapters accept `up_dependencies` / `down_dependencies` as aliases for `up_deps` / `down_deps` on stdio and HTTP. A Pydantic before-validator maps only the exact lowercase text `null` to null before list validation and alias resolution; all other text, including JSON-text lists, stays rejected. Null creates no dependencies or clears the field on update. Before resolving roots or calling the core, they reject both spellings of the same field with a `ValueError` naming the conflicting parameters; nothing is written, including accompanying fields or reciprocal links. Equal lists, empty lists, explicit null and the text `null` still count as supplied values. Object defaults distinguish omission from null without advertising a string sentinel in the optional array-or-null schemas. The adapters normalize one spelling to the core's long names, using its omission sentinel on update and null on create. Single-ticket replacement, clearing and batch restrictions remain in the shared core; the CLI calls that core directly and retains `--up-deps` / `--down-deps`.

## Queen Write Routing

After the adapter resolves the caller's root and passes the queen write guard, `queen_write_scope` in `src/queen_write.py` routes the shared async entry points used by CLI and MCP. It sets a request-local owning-scope context in `repo_context.py` for each call or batch group, then resets it. Configuration loading and validation use the owner's settings and inherited hives without changing the caller's root. Read-only queens and non-queen callers keep their existing paths.

When a batch spans several groups, `_run_groups()` preserves each group's nonempty `archive_hints`, including those on error answers before conversion to `failed` entries. The combined hints are distinct by input ID and follow the original target order, independently of group execution order. Existing result lists and statuses are retained; no matches means no hint key. A single group's answer passes through unchanged.

See [Write Target Resolution](configuration.md#write-target-resolution) for the operation targets, local-first lookup, conflict handling, disambiguation, settings storage, and partial batch results.

## Module Architecture

### mcp_id_utils Module

The `mcp_id_utils` module provides foundational ticket ID parsing utilities extracted from `mcp_server.py` to prevent circular dependencies. This module has zero dependencies on other Bees modules and serves as a base utility layer.

**Design Rationale**:
- Extracted during MCP server refactoring to break circular dependency chains
- Contains frequently-used parsing functions needed by multiple modules
- No external dependencies beyond Python standard library
- Position: Foundational utility with no dependencies

**Functions**:
- `parse_ticket_id(ticket_id: str) -> tuple[str, str]`: Splits ticket ID into type prefix and shortID. Examples: `b.amx` → `("b", "amx")`, `t1.amx.12` → `("t1", "amx.12")`.

**Module Dependencies**:
- Used by: `mcp_server.py`, `paths.py`, validation modules
- Imports: None (Python standard library only)

**File Location**: `src/mcp_id_utils.py`

### repo_utils Module

The `repo_utils` module provides transport-agnostic repository root detection. It contains a single function for path-based root resolution.

**Design Rationale**:
- Isolates the root resolution logic so it can be used by any module without pulling in MCP dependencies

**Functions**:
- `get_repo_root_from_path(start_path: Path) -> Path`: Returns the resolved absolute path of `start_path`. Bees does not require a git repository and does not traverse the directory tree looking for one.

**Module Dependencies**:
- Used by: `mcp_roots.py`, `mcp_hive_utils.py`, and other modules needing path-based repo detection
- Imports: `pathlib.Path`

**File Location**: `src/repo_utils.py`

### mcp_roots Module

The `mcp_roots` module owns the shared bounded `get_client_repo_root` lookup, session root memory, the `resolve_repo_root` and `get_repo_root` wrappers, and the write adapters' shared root-mismatch check.

**Functions**:
- `get_client_repo_root(ctx: Context) -> Path | None`: Shared bounded roots lookup described in Repository Root Resolution Strategy above. Returns a live root or the same session's remembered root on timeout; otherwise `None`.
- `resolve_repo_root(ctx: Context, explicit_root: str | None) -> Path`: Tries the live root or the same session's remembered root on timeout, then the explicit parameter. Raises `ValueError` identifying the lookup failure if neither is available.
- `check_repo_root_mismatch(resolved_root: Path, explicit_root: str | None) -> dict | None`: Returns `repo_root_mismatch` when a write's nonempty explicit root differs from the client root; otherwise returns `None`. Uses the same-folder rule in Repository Root Resolution Strategy above and preserves explicit fallback when no client root is available.
- `get_repo_root(ctx: Context | None) -> Path | None`: Wrapper for context-optional callers. Uses roots protocol when context is provided; falls back to `get_repo_root_from_path(Path.cwd())` when called without context (tests, CLI).

**Module Dependencies**:
- Used by: `mcp_server.py` (adapter layer)
- Imports: `anyio.fail_after` (request deadline), `anyio.to_thread` (filesystem identity checks), `weakref.WeakKeyDictionary` (session root memory), `fastmcp.Context`, MCP session, capabilities and exceptions, `repo_utils.get_repo_root_from_path`

**File Location**: `src/mcp_roots.py`

### mcp_hive_utils Module

The `mcp_hive_utils` module provides hive path validation and filesystem scanning utilities used by MCP server hive operations. Extracted from `mcp_server.py` to isolate hive-specific infrastructure code.

**Design Rationale**: Hive path validation and scanning are shared across multiple hive operations; extracted to avoid duplicating logic in `mcp_server.py`.

**Functions**:
- `validate_hive_path(path: str) -> Path`: Validates that the hive path is absolute and lies within the repo root, which it reads from the current context (`repo_context.get_repo_root()`). Creates the parent directory if it does not exist. Returns the normalized absolute path. Raises `ValueError` for a relative path, a path outside the repo root, or a parent directory it cannot create.
- `scan_for_hive(name: str, config: BeesConfig | None = None) -> Path | None`: Recursively searches repository for `.hive` marker matching hive name. Returns hive directory path if found, `None` otherwise. Updates config.json with recovered path when hive is found. Logs warnings for orphaned markers.

**Module Dependencies**:
- Used by: `mcp_server.py` (hive management tools)
- Imports: `pathlib.Path`, `json`, `logging`, `config` module, `repo_utils.get_repo_root_from_path()`

**Integration Points**:
- `colonize_hive()` uses `validate_hive_path()` to ensure hive location is valid before creation
- `scan_for_hive()` provides fallback mechanism when hive path in config.json is stale
- Both functions log detailed information for debugging hive configuration issues

**File Location**: `src/mcp_hive_utils.py`

### mcp_ticket_ops Module

The `mcp_ticket_ops` module contains the core ticket CRUD (Create, Read, Update, Delete) operations extracted from `mcp_server.py`. These are the primary ticket manipulation functions that form the foundation of the ticket management system.

**Design Rationale**: Ticket CRUD is a distinct subsystem extracted from `mcp_server.py` so the server module focuses on MCP tool registration and infrastructure.

**Functions**:
- `_create_ticket()`: Creates new tickets (bee or configured tier types like t1, t2, etc.) with comprehensive validation, hive path verification, write permissions checking, and bidirectional relationship synchronization
- `_update_ticket()`: Updates existing ticket fields with optional parameter sentinel pattern (`_UNSET`), tracking old/new relationships to sync only changes, and atomic file writes. Single mode (CLI one ID; MCP string) keeps `ticket_not_found` and its original message; batches (CLI multiple IDs; MCP list) keep `updated`, `not_found` and `failed`. Archived misses stay in `not_found` without a hive name or `failed` with one; only a hinted named-hive batch's `malformed ticket ID` reason takes the hint message. Ticket-ID misses keep `Ticket does not exist: <id>`. See [PRD §8.3](../PRD.md#83-update-ticket).
- `_append_ticket_body()`: Appends to a live ticket's body, retaining supported frontmatter fields and concatenating chunks without a separator. A nonempty append rewrites the ticket and drops unknown and deny-listed keys. Success returns `appended` and empty `not_found` and `failed` lists. Initial misses retain `ticket_not_found` and the original message, with optional hints even for empty chunks; an empty chunk is a no-op only after live existence is established. See [PRD Appendix E](../PRD.md#append_ticket_body) and the public tool entry for input handling and errors.
- `_edit_ticket_body()`: Performs literal, case-sensitive find-and-replace in one live body. CLI and MCP share validation of nonempty `old`, string inputs capped at `BODY_MAX_LENGTH`, a boolean `replace_all`, and exactly one non-overlapping match unless replacing all. Missing or ambiguous matches return `invalid_argument` without writes. It snapshots raw bytes solely for the write guard, parses through `read_ticket()`, and passes the snapshot to `write_ticket_file(expected_content=...)`. The writer compares immediately before rename, removes its temp file on failure, and evicts cache only on success. A detected change or deletion returns `concurrent_modification`; other read/write failures return structured errors. Equal old/new is a no-op. Supported frontmatter fields survive normal serialization; unknown keys are dropped on rewrite. Queen routing uses the existing owning-scope decorator. Initial target misses keep `ticket_not_found` and may carry location-only `archive_hints` from the shared lookup; archived tickets stay read-only.
- `_delete_ticket()`: Deletes ticket subtrees, cleans parent references and optionally cleans external dependency references according to `delete_with_dependencies`. CLI input (even one ID) and MCP lists keep `deleted`, `not_found` and `failed`, with archived misses in `not_found`. MCP string misses keep `ticket_not_found` without a hive name or `delete_failed` with one; only a hinted named-string bare GUID's malformed-ID message takes its hint message. Ticket-ID and Long-Form-ID missing messages stay unchanged. Requested live targets are snapshotted before deletion, so a child removed with its ancestor stays in `not_found` without a hint. See [PRD §8.4](../PRD.md#84-delete-ticket).
- `_show_ticket()`: Accepts a list of ticket ID strings and retrieves live ticket data, optionally replacing `body` with regex `matches` using `match`. Returns `status: success` with `tickets` (resolved data), `not_found` (unlocated IDs, including blanks), and `errors`. Invalid-format IDs never enter live path lookup and normally produce `id`, `reason: "Invalid ticket ID format"` and `error_type: invalid_ticket_id`. Hinted Long-Form IDs and bare GUIDs stay in `errors` with `error_type: archived_ticket` and the hint message as `reason`; archived ticket IDs stay in `not_found`. Read and reference-resolution failures retain their `{id, reason}` shape. A read failure (`ParseError`, `ValidationError`, or an `OSError` other than `FileNotFoundError`, which goes to `not_found`) is an `errors` entry and is left out of `tickets`. Per-ID errors do not discard other results or fail the call; even an all-invalid call succeeds (CLI exit 0). See [PRD §8.2](../PRD.md#82-show-ticket).

For each bee, `_show_ticket()` snapshots `allowed_resolvers` once from the registration that supplied its live ticket path, matching both hive name and path for queen reads across scopes. It passes that policy and the hive name to `_resolve_references()` before entry tasks are created. Each entry is checked before resolver dispatch or semaphore acquisition. A policy refusal invokes no resolver and adds an error only to that entry's `resolved` value; other entries still resolve, in input order, and the call succeeds. These refusals are separate from the whole-ticket reference-resolution failures described above. Missing `resolver`, `default` and `file-path` share one identity on create/update and read.

The body-edit worker boundary keeps blocking filesystem work off the event loop: `_edit_ticket_body()` validates payloads, then awaits `_edit_ticket_body_sync()` through `asyncio.to_thread()`. The worker inherits the repository and owning-scope contexts. Eligible initial target misses call `_lookup_write_archive_hints()` within this worker, using the shared hive selection and archive matching without another worker dispatch. It resolves the live hive through `_resolve_body_edit_hive()` and keeps the snapshot/read/edit/guarded-write sequence together, retaining the same no-write errors and concurrency comparison. Older CRUD operations retain their existing execution paths.

Regex matching is shared by CLI `--match` and MCP `match`. A pattern compiles once per request with Python MULTILINE and DOTALL (overridable through inline flags). Tickets return `matches` instead of `body`: non-empty, non-overlapping group-0 texts from `re.finditer`, in body order. Bodies are plain text, with no structure interpreted. Other fields and cached tickets remain unchanged. No non-empty matches omits only that ticket with a per-ID `invalid_argument` error naming the pattern; invalid regexes, empty patterns and non-string values fail the request. The registered MCP parameter advertises string-or-null using `Annotated[Any, WithJsonSchema]`, so uncoerced malformed types reach core validation and return structured results. Omitted or null returns full bodies. A no-match error never triggers archive lookup for a resolved live path. See [matching body text](../advanced-usage.md#read-matching-body-text).

Optional top-level `archive_hints` gives locations only, without returning archived contents or changing files. [PRD §8.2](../PRD.md#82-show-ticket) defines its schema, ordering, ID forms and omission rule.

**Module Dependencies**:
- Used by: `mcp_server.py` (imports and registers as MCP tools via adapter wrappers)
- Imports: `mcp_relationships` (bidirectional sync), `repo_utils` (path-based repo detection for test monkeypatching), `mcp_id_utils` (ticket ID parsing), `ticket_factory`, `reader`, `writer`, `paths`, `config`, `id_utils`, `archive_hints` (shared archive matching and messages), `queen_write` (write routing and archive hive selection), `asyncio`

**Integration Points**:
- All ticket operations above are imported by `mcp_server.py` and wrapped in MCP tool adapters
- After request-wide config-conflict, config-load and schema checks and live lookup, `_show_ticket()` calls `lookup_archive_hints()` once through `asyncio.to_thread()` for all eligible unresolved input IDs. It passes the same searched hive collection as live lookup: merged matching scopes for normal callers, the all-scope collection for queen callers (including an empty queen collection). Resolved live paths, even those whose subsequent reads fail, never become archive targets; all-live calls perform no archive scan. IDs merely mentioned in parent, children, dependency or reference fields are not archive targets. Matching and messages stay in `src/archive_hints.py`; `_apply_show_ticket_archive_hints()` only attaches non-empty hints and rewrites hinted invalid-ID errors in place. Request-wide failures retain their normal answers without hints. See [Cemetery Directory](storage.md#cemetery-directory) for archive exclusion.
- Update, delete and append use `_add_write_archive_hints()` after existing request-wide checks and live resolution, only for eligible explicit targets absent before mutation. It awaits one `asyncio.to_thread()` call per core invocation for all such IDs together. The worker runs both `select_write_archive_hives()` and the unchanged `lookup_archive_hints()`, so queen elevation checks, foreign-hive availability probes and cemetery walks happen off the event-loop thread. Each selected cemetery is walked at most once; no eligible misses means no archive selection, probes or walk. This budget excludes existing live-routing probes.
- `select_write_archive_hives()` restricts a named hive to that registration. Otherwise it uses the current configuration view; an active owning-scope context keeps the owner's merged inherited hives. Only a write queen in its original view expands to accessible foreign by-ID registrations, skipping missing or unreadable hives. Registration order is preserved and repeated name/path pairs are deduplicated; the same name at different paths remains searchable. The request root is used when no explicit root was passed. In `queen_write.py`, `_foreign_archive_hive_path()` warns with hive, scope and cause and skips parser-rejected registrations or missing, empty or non-string paths; other nonempty strings keep their existing interpretation. `_foreign_archive_scope_hives()` skips malformed scopes or hive maps, allowing later valid registrations/scopes to contribute. A malformed top-level `scopes` container makes `_foreign_archive_hives()` warn and omit foreign expansion, retaining local selections; missing/empty maps are valid. These archive-only collectors leave canonical parsing and live routing strict when they need an entry. Expected whole-selection failures (`OSError`/`ValueError`, including `ConfigLoadError`) are caught by `_add_write_archive_hints()`'s worker: warn, supply no hints and preserve the existing answer and live effects. This fallback does not cover arbitrary programming errors or failures before archive selection.
- Functions use `_update_bidirectional_relationships()` from `mcp_relationships` module to maintain consistency
- Functions read repo root from `repo_root_context` (set by `mcp_server.py` adapters before delegation)
- Functions use `parse_ticket_id()` from `mcp_id_utils` for ticket ID parsing

**Key constraints**:
- Functions are async to support concurrent operations
- `_UNSET` sentinel in `_update_ticket()` distinguishes "not provided" from "explicitly None"; for `priority` this is the difference between leaving it unchanged and clearing it. The MCP adapter rejects explicit null `body` with `invalid_argument` before delegation; omitted `body` stays unchanged
- The advertised update `body` schema retains null so the adapter can return the structured `invalid_argument` result and clear-body hint, rather than a framework schema error. The tool description documents that null is rejected.
- `priority` is checked at the core-op entry point and a bad value returns `invalid_priority` before any write or relationship sync (see [Priority Field Validation](validation.md#priority-field-validation))
- Inline body/chunk text has literal `\n` / `\t` expanded; callers pass `unescape_body=False` / `unescape_chunk=False` for file-sourced content, which is stored as written (see "Escape handling in body content")
- `_create_ticket` and single-ticket `_update_ticket` fail fast. Batch update and delete continue per ticket, collecting per-ticket validation or runtime failures in `failed`. Missing IDs in batch update go to `not_found` without `hive`, or `failed` with an explicit `hive` (reason: `Ticket does not exist: <id>`). Batch delete puts missing IDs in `not_found` with or without `hive`. Cascade deletion is always enabled to prevent orphaned tickets.
- Request-wide validation (such as schema, priority, unsupported batch fields, and queen routing ambiguity) runs before writes; runtime failures can leave earlier tickets or scope groups completed. Queen multi-scope batches retain completed groups and report a failing group's IDs under `failed` (see [Write Target Resolution](configuration.md#write-target-resolution)).
- Update, delete, append and edit hints preserve statuses, CLI exits and result entries except for the message replacements in Functions above; full outcomes are in [PRD §8.3](../PRD.md#83-update-ticket), [§8.4](../PRD.md#84-delete-ticket) and [Appendix E](../PRD.md#append_ticket_body). Eligibility and worker gates are described in Integration Points above; the public exclusions are in [PRD §16.3](../PRD.md#163-archived-ticket-exclusion). Queen group hint merging follows [Queen Write Routing](#queen-write-routing).
- Batch update screens non-ticket-ID forms before live path lookup; its named-hive malformed reason follows Functions above.
- Batch delete also screens malformed IDs before path lookup, returning them in `not_found` with or without `hive` and continuing parent-reference cleanup for deleted children.

**File Location**: `src/mcp_ticket_ops.py`

### mcp_move_bee Module

The `mcp_move_bee` module implements bee ticket relocation between hives within the same scope.

**Design Rationale**: Move logic is isolated from ticket CRUD to keep `mcp_ticket_ops` focused on in-place mutations; synchronous core (`_move_bee_core`) is separated from async MCP wrapper to simplify testing.

**Functions**:
- `_move_bee_core(bee_ids, destination_hive, force, *, _archive_search)`: Synchronous core logic. Validates the destination and compatibility before filesystem moves via `shutil.move`. The optional internal `_MoveArchiveSearch` output captures eligible unresolved targets and ordered hive registrations after preflight, before any mutation; it never enters the wire answer. Direct core calls retain their original answers without archive hints.
- `_move_archive_targets()` uses the core's initial located-bee census and `_live_child()` checks through `compute_ticket_path()` and `.exists()` to exclude live bees and children before a requested parent can move. Live targets stay excluded even if their later move fails.
- `_move_bee(bee_ids, destination_hive, force, resolved_root)`: Shared CLI/MCP async entry point under `queen_write_scope`. Delegates to the core and, only for a successful report with eligible unresolved inputs, awaits one `asyncio.to_thread(lookup_archive_hints, ...)` call for all targets together. `_apply_move_archive_hints()` attaches only nonempty hints and applies the message replacements below. The MCP tool resolves the repo root and passes `hive` as `destination_hive`.

**Module Dependencies**:
- Used by: `mcp_server.py` (registered as `move_bee` MCP tool) and `cli.py` (`move-bee`)
- Imports: `config` (hive lookup, scope resolution), `id_utils` (ticket ID validation and archive-ID classification), `repo_utils` (path-based repo detection), `paths` (ticket file location and live-child checks), `hive_compat` (cross-hive compatibility check), `repo_context`, `queen_write` (owning-view routing), `archive_hints` (shared lookup and internal child-match metadata), `asyncio` (worker-thread lookup)

**Integration Points**:
- Only bee tickets (`b.` prefix) can be moved; non-bee IDs are rejected with a descriptive failure reason
- Cross-hive moves run the same status/tier compatibility check as `clone_bee` (skipped with `force=True`), resolving the destination's values via `load_bees_config()` (hive, then most-specific matching scope, then global, then default); see "mcp_clone_bee Module"
- Scope validation uses `resolve_owning_scope()`; source lookup and archive lookup both stay within the core's configuration view (the destination's view for a write queen), including visible sibling and inherited hives. Move never uses the destination-free selector's foreign expansion.
- Bees already in the destination hive are silently skipped and reported in `skipped`
- A bee whose directory holds another hive (`hive_crossing_reason()`) is not moved and is reported in `failed` naming that hive; the other bees still move (see [Nested Hives](storage.md#nested-hives))

**Archive response**: The completed report keeps `status: success`, CLI exit 0 and `moved`, `skipped`, `not_found` and `failed`. Bee ticket IDs stay in `not_found`; child ticket IDs stay in `failed` with `cannot move non-bee tickets`. Only hinted Long-Form IDs/bare GUIDs replace `malformed ticket ID` in `failed` with the hint message, followed by exactly ` Only bee tickets can be moved.` if any match is a child. Internal `non_bee_ids` drives this suffix; it never enters `archive_hints.message` or the wire fields. See [PRD §17.4](../PRD.md#174-response) for the public contract and [shared archive invariants](#mcp_ticket_ops-module).

Whole-call destination or compatibility failures receive no hints; target eligibility is established by the initial census above. Shared lookup and exclusions follow [MCP ticket operations](#mcp_ticket_ops-module).

**File Location**: `src/mcp_move_bee.py`

### mcp_resolver_ops Module

The `mcp_resolver_ops` module implements the named resolver registry operations: registering, updating, removing, and listing resolver scripts.

**Functions**:
- `_set_resolver(name, path, timeout, unset)`: Register or update a resolver entry in the global `resolvers` config key. Extracts the `## RESOLVER CONVENTION` block from the script's module docstring automatically. Fails with `resolver_in_use` if unset is requested and the name is still referenced in any hive's `allowed_resolvers`.
- `_get_resolvers()`: Return all registered resolvers plus the built-in `default` entry.

**Module Dependencies**:
- Used by: `mcp_server.py` (registered as `set_resolver` and `get_resolvers` MCP tools)
- Imports: `config` (resolver registry load/save), `repo_context`

**File Location**: `src/mcp_resolver_ops.py`

### mcp_clone_bee Module

The `mcp_clone_bee` module implements deep cloning of a bee and its full ticket subtree within the same hive or into a named destination hive, assigning fresh IDs, GUIDs, and timestamps to every cloned ticket. Cross-hive cloning includes a compatibility check that rejects the clone if source ticket statuses or tier types are incompatible with the destination hive's configuration; the `force` flag bypasses this check. `move_bee` runs the same check. Both build their config with `load_bees_config()` and resolve the destination's statuses and tiers the same way `create_ticket` does: hive, then the most-specific matching scope, then global, then default.

**Design Rationale**: Clone logic is isolated from ticket CRUD and move operations because it combines tree traversal, ID remapping, and multi-ticket writes into a single atomic-ish workflow. Synchronous core (`_clone_bee_core`) is separated from async MCP wrapper to simplify testing, following the same pattern as `mcp_move_bee`.

**Key Functions**:
- `_clone_bee_core(bee_id, destination_hive, force, *, _archive_targets)`: Synchronous core logic. Validates the source is a bee-type ticket, resolves the destination hive (defaulting to source hive when omitted), checks scope compatibility, runs a compatibility scan against destination hive config (skipped when `force=True`), collects the full subtree in parent-before-children order, builds an old-to-new ID map with fresh IDs and GUIDs, then writes each cloned ticket with cross-references remapped to new IDs. External cross-references are preserved unchanged. The optional internal `_archive_targets` output records only initial source errors, excluding no-visible-hives and errors after live discovery; it is never returned on the wire. Direct core calls retain their original answers without hints.
- `_clone_bee(bee_id, destination_hive, force, resolved_root)`: Shared CLI/MCP async entry point under `queen_write_scope`. For an eligible initial source error, awaits one `asyncio.to_thread(_lookup_clone_archive_hints, ...)` call. That worker checks destination eligibility without replacing the original source error, excludes live children through `_live_clone_child()` before scanning, and calls shared `lookup_archive_hints()` once. `_apply_clone_archive_hints()` attaches only nonempty hints and applies the message replacement below. The MCP tool passes `hive` as `destination_hive`.

**Module Dependencies**:
- Used by: `mcp_server.py` (registered as `clone_bee` MCP tool) and `cli.py` (`clone`)
- Imports: `config` (hive lookup, scope resolution, status and tier resolution), `id_utils` (ID generation, validation and archive-ID classification), `paths` (ticket file location and live-child checks), `hive_compat` (cross-hive compatibility check), `reader` (ticket reading), `writer` (ticket writing), `repo_context`, `queen_write` (owning-view routing and shared `select_write_archive_hives()`), `archive_hints` (shared lookup and internal child-match metadata), `asyncio` (worker-thread selection/lookup)

**Integration Points**:
- Only bee tickets (`b.` prefix) can be cloned; non-bee IDs return `invalid_source_type` error
- Core error types: `invalid_source_type`, `bee_not_found`, `clone_write_error`, `hive_not_found`, `cross_scope_error`, `compatibility_error`; queen routing can also return `config_conflict`
- Root write failure aborts the entire clone; child write failures are collected in `failed` list while remaining children continue
- Internal cross-references (parent, children, dependencies) are remapped to new IDs; external references are preserved
- Cross-hive clones are rejected with `cross_scope_error` when source and destination hives belong to different scopes
- `compatibility_error` response includes `incompatible_status_values` and `incompatible_tier_types` lists; pass `force=True` to bypass

**Archive response**: An archived source keeps `status: error`, CLI exit 1 and its source error: bee ticket IDs retain `bee_not_found` and the original message; other eligible forms retain `invalid_source_type`. Only hinted invalid-source messages take the hint message, followed by exactly ` Only bee tickets (b. prefix) can be cloned.` if internal `non_bee_ids` records any child match. The suffix stays out of `archive_hints.message`, and metadata stays internal. See [PRD §18.3](../PRD.md#183-response) for the public contract and [shared archive invariants](#mcp_ticket_ops-module).

With a destination, the worker searches the core's full configuration view (the destination's view for a write queen), including visible sibling and inherited hives. Without one, it reuses `select_write_archive_hives(resolved_root=...)` in the lookup worker; expansion and per-registration continuation follow [CRUD Integration Points](#mcp_ticket_ops-module). Context variables carry the caller's root and owning scope into the thread. `_live_clone_child()` checks live-child presence through `compute_ticket_path()` and `.exists()` before scanning.

Request-wide failures and no-visible-hives `bee_not_found` receive no hints. An invalid destination suppresses hints on an early source error while preserving that error's precedence. `_lookup_clone_archive_hints()` retains its independent `OSError`/`ValueError` selection fallback, warning and returning no hints as in [CRUD Integration Points](#mcp_ticket_ops-module). Other eligibility and lookup invariants follow that module.

**File Location**: `src/mcp_clone_bee.py`

## Available MCP Tools

Every tool except `health_check` is wrapped by `_config_errors_as_result` (`src/mcp_server.py`), which catches the shared `CONFIG_ERRORS` set raised anywhere inside the tool and returns `config_load_error_result()`. This includes precommit write failures (`ConfigWriteError` / `config_error`): the dict is a normal MCP result (`isError: false`), with the same fields as the CLI error. These shared config errors are not repeated in the per-tool error lists below.

### Ticket Operations

- **create_ticket**: Create new ticket (bee or tier types) with automatic relationship synchronization. Requires `ticket_type`, `title`, and `hive` parameters. The `body` parameter is constrained by the input schema to `maxLength: 10000` characters; for bodies longer than that, create the ticket with a short stub body and use `append_ticket_body` to write the rest in chunks. Accepts `body_file` (path to a UTF-8 file) as an alternative to `body`; `body` and `body_file` are mutually exclusive. `body_file` has no size limit. Stdin (`"-"`) is not supported for `body_file` in the MCP context — pass content inline instead. Inline `body` expands literal `\n` / `\t`; `body_file` content is stored as written (see "Escape handling in body content" below). See "Chunked body workflow" below. Accepts an optional `priority`, an integer or null; null or omitted means no priority. The advertised input schema is `anyOf [integer, null]` with no string branch. A non-integer (`true`, `1.0`, `"2"`, any string other than the exact text `null`) returns an `invalid_priority` tool result and no file is written, never coerced; the exact text `null` is treated as null (see [Priority Field Validation](validation.md#priority-field-validation)).
- **update_ticket**: Update existing ticket fields with bidirectional relationship updates. In CLI and MCP, per-ticket tag updates apply `tags` full replacement first (single mode only), then `remove_tags`, then `add_tags`. A tag in both incremental lists ends up present in single and batch updates, regardless of CLI flag order. The `body` parameter is constrained by the input schema to `maxLength: 10000` characters; for longer bodies, set the body to a short stub here and use `append_ticket_body` to write the rest in chunks. Inline `body=""` explicitly clears the body in single mode. Null `body` returns `invalid_argument` without writes in single or batch mode, with a message pointing to `body=""`; omitted `body` leaves it unchanged. Accepts `body_file` (path to a UTF-8 file) as an alternative to `body`; `body` and `body_file` are mutually exclusive. `body_file` has no size limit, but empty or whitespace-only content returns `status: error`, `error_type: invalid_argument` before any write in single or batch mode. Stdin (`"-"`) is not supported for `body_file` in the MCP context — pass content inline instead. Inline `body` expands literal `\n` / `\t`; accepted `body_file` content is stored as written (see "Escape handling in body content" below). Accepts an optional `priority` with the same integer-or-null schema and `invalid_priority` handling as `create_ticket`: an integer sets it, null (or the exact text `null`) clears it (the key is removed from the file), and omitted leaves it unchanged. The advertised schema carries no default for `priority`. `priority` is batchable: with a list of IDs it applies to every ticket, alongside `status`, `add_tags`, and `remove_tags`. Optional `archive_hints` preserves string/list outcomes; see [MCP ticket operations](#mcp_ticket_ops-module).
- **append_ticket_body**: Append a chunk of text to the end of an existing ticket's body. Parameters: `ticket_id` (required), `chunk` (`maxLength: 10000` characters), `chunk_file` (path to a UTF-8 file), `hive` (optional name hint for faster lookup). Exactly one of `chunk` or `chunk_file` must be provided; they are mutually exclusive. `chunk_file` has no size limit. Stdin (`"-"`) is not supported for `chunk_file` in the MCP context — pass content inline instead. Inline `chunk` expands literal `\n` / `\t`; `chunk_file` content is appended as written (see "Escape handling in body content" below). A nonempty append rewrites the ticket: supported frontmatter fields are retained, but unknown and deny-listed keys are dropped (see [PRD §3.2](../PRD.md#32-allowed-frontmatter-fields)). Chunks are concatenated to the end of the current body in call order with no separator, no newline, and no framing injected by the server. An empty `chunk` is a success no-op for an existing live ticket, leaving its file bytes and modification time unchanged; archived targets remain missing. Success return shape: `{"status": "success", "appended": [ticket_id], "not_found": [], "failed": []}`. On a write failure the tool returns a structured error rather than raising: `{"status": "error", "error_type": "write_error", "message": ...}`. Other error types: `ticket_not_found`, `hive_not_found`, `read_error`. See "Chunked body workflow" below. Initial misses, including empty chunks, retain `ticket_not_found` with optional `archive_hints`; see [MCP ticket operations](#mcp_ticket_ops-module).
- **edit_ticket_body**: Perform a plain-text find-and-replace of exact caller-supplied text using required `ticket_id`, `old` and `new`, optional `replace_all` (default false), and optional `hive`. Both strings advertise `maxLength: 10000`. As with priority, `WithJsonSchema` advertises the accepted types while uncoerced values reach core validation, returning `invalid_argument` results for invalid types or sizes. Inputs are literal, with no escape expansion; empty `new` deletes the match. Total body length is uncapped. Success includes `updated`, `replacements`, `not_found` and `failed`. See [PRD Appendix E](../PRD.md#edit_ticket_body) for the complete contract and concurrency limits.
- **delete_ticket**: Delete one or more tickets with cascade deletion of all children and automatic relationship cleanup. Accepts a single ID string or a list of IDs. A ticket whose directory holds another hive, or lies inside one, is not deleted and nothing is changed (`delete_failed`; listed in `failed` for a list of IDs). See [Nested Hives](storage.md#nested-hives). Optional `archive_hints` preserves list/string outcomes and excludes cascaded live children; see [MCP ticket operations](#mcp_ticket_ops-module).
- **show_ticket**: Retrieve live ticket data for a list of IDs, with optional regex `match` returning `matches` instead of `body` while retaining other fields, including resolved `reference_materials` entries for bees. Returns `status: success` with `tickets`, `not_found` and `errors`; per-ID errors do not discard other results, and even an all-invalid call succeeds. Invalid-format IDs normally have `error_type: invalid_ticket_id` and never enter live path lookup; read and reference-resolution failures retain their `{id, reason}` entries, with unreadable tickets left out of `tickets`. Optional `archive_hints` leaves archived ticket-ID misses in `not_found` and marks hinted Long-Form-ID/GUID errors as `archived_ticket`; see [MCP ticket operations](#mcp_ticket_ops-module).
- **get_types**: Read raw child_tiers from global, scope, and hive configuration levels without inheritance resolution
- **set_types**: Set or unset `child_tiers` in `~/.bees/config.json` at the global or repo_scope level, or in the hive's `.hive/identity.json` at the hive level. Config-only operation; no tickets are read or modified. Hive-level `set_status_values` uses the same identity file; registry changes such as rename and abandon edit the owning scope's config entry.
- **clone_bee**: Deep-clone a bee and its full ticket subtree. Takes `bee_id` (required), `hive` (optional string — destination hive name; defaults to source hive when omitted), and `force` (optional bool — when true, bypasses cross-hive status-value and tier-type compatibility checks). Returns `{"status": "success", "ticket_id": "<new-root-id>", "written": N, "failed": [...]}` on success, with `failed` listing any child tickets that could not be written. Source and destination hives must be in the same scope. Optional `archive_hints` retains the source error; see the [clone module](#mcp_clone_bee-module).

### Query Operations
- **execute_named_query**: Execute a named query registered in `~/.bees/config.json`
- **execute_freeform_query**: Execute ad-hoc YAML query pipeline without persisting
- **add_named_query**: Register a new named query for reuse
- **delete_named_query**: Delete a named query by name (searches global then repo scope)
- **list_named_queries**: List named queries accessible from the current repo scope

### Hive Management
- **colonize_hive**: Create and register new hive directory with validation. Returns `cross_scope_hive_conflict` when the normalized hive name already exists in an overlapping scope, or `duplicate_hive_name` for the exact same scope.
- **list_hives**: List all registered hives with display names, normalized names, paths, and owning scope patterns
- **abandon_hive**: Stop tracking a hive across all matching scopes without deleting ticket files, or, with `scope`, only in the scope whose config key equals it (works when the scope's folder is gone; the caller's root is still resolved (Roots, else `repo_root`) for the queen write check, so a client without Roots still passes `repo_root`). Deletes a modified scope left with no hives and no other keys. Returns `scopes_modified` (count of scopes from which the hive was removed) and `scopes` (list of modified scope patterns). Not blocked in degraded state — serves as the primary conflict resolution mechanism. Error types: `hive_not_found`, `scope_not_found`.
- **rename_hive**: Rename hive by updating config and identity markers (ticket IDs remain unchanged). Returns `config_conflict` when the hive exists in multiple overlapping scopes (ambiguous owning scope); resolves the owning scope automatically when only one matching scope contains the hive. With folder rename (the default), returns `nested_hive` and changes nothing when the folder holds another hive and would move, carrying that hive off its registered path (a folder already named for the new normalized name stays put and is not refused); `rename_folder=False` (CLI `--no-rename-folder`) renames it in place. Error types: `config_conflict`, `hive_not_found`, `nested_hive`.
- **sanitize_hive**: Validate and auto-fix malformed tickets in a hive, leaving any hive nested inside its directory untouched, and ticket trees inside another ticket's folder that belong to no ticket of the hive (e.g. a test fixture) too, with a `foreign_ticket_subtree` warning for each (see [Foreign Ticket Subtrees](validation.md#foreign-ticket-subtrees)). `fixes_applied` lists only fixes written to disk; a fix whose write fails is reported in `errors_remaining` as `fix_not_applied` (see [Nested Hives](validation.md#nested-hives) and [Auto-Fix Capability](validation.md#auto-fix-capability)). Returns `config_conflict` when the hive exists in multiple overlapping scopes (ambiguous owning scope); resolves the owning scope automatically when only one matching scope contains the hive. Error types: `config_conflict`, `hive_not_found`.
  Unloadable files in the target hive appear in `errors_remaining` as `ticket_load_failure`, severity `error`, with filename-derived `ticket_id` and a `message` containing the failed path and original load error. These make `status: error` and `is_corrupt: true`. Parent and dependency links to known unloadable IDs in any scanned in-scope hive are reported and preserved; an unrelated sibling failure alone does not corrupt the target (see [validation rules](validation.md#validation-rules)).
- **move_bee**: Move one or more bee tickets to a different hive within the same scope. Takes `bee_ids` (list of bee IDs), `hive` (destination hive, friendly or normalized name), and `force` (optional bool — when true, bypasses cross-hive status-value and tier-type compatibility checks). Before any moves are performed, bees scans the source tree against the destination hive's configuration; if any bee has incompatible status values or tier types, all moves are aborted with a `compatibility_error`. Pass `force=True` to skip that check. Returns `status: success` and the `moved`, `skipped`, `not_found` and `failed` lists; a bee whose directory holds another hive is not moved and is in `failed`. Optional `archive_hints` retains the completed report; see the [move module](#mcp_move_bee-module).

### Resolver Registry
- **set_resolver**: Register or update a named resolver in the global `resolvers` registry. Parameters: `name` (cannot be `"default"`), `path` (absolute path to script), optional `timeout`, optional `unset` (bool) to remove. Fails with `resolver_in_use` if removed name is still referenced by a hive's `allowed_resolvers`.
- **get_resolvers**: List all registered resolvers plus the built-in `default` entry. Each entry includes `name`, `path`, `timeout`, `convention`, and `built_in`.

### Utility
- **generate_index**: Generate the markdown `index.md` for hives. Besides `repo_root`, its only parameter is the optional `hive` (there are no status or type filters). When `hive` is provided, normalizes and resolves that name, including a foreign scope's hive for a write queen; an unresolved name returns `hive_not_found` before scanning or writing. When `hive` is omitted, uses the caller's normal scoped hive collection; queen elevation does not broaden this mode. No matching scope (including no config file) returns `no_matching_scope`; a matched scope with no hives succeeds without writing. Unmatched-scope messages name the resolved caller directory, not the server's working directory. The success response is `{"status": "success", "skipped_hives": []}` (`skipped_hives` is always an empty list); markdown is written only to registered hive roots as `index.md`, not returned. Generation failures return `index_error`.
- **health_check**: Check server health status and readiness. Reports the installed `bees-md` package version (`unknown` when package metadata is unavailable), the same value `start_server` and `bees --version` return (`get_version()` in `src/version.py`)
- **update_config**: Apply pending schema migrations to `~/.bees/config.json`. When `details_only=True`, returns a preview of pending migrations without applying them (no confirmation required). When `details_only=False` (default), applies all pending migration hops — callers MUST obtain explicit user confirmation before invoking. Returns `current_version` and `pending_hops` in preview mode; returns `applied_hops` and `final_version` after applying. A config with two keys for the same canonical scope fails both modes with `config_load_error`; the user merges them by hand (see [Scopes](../advanced-usage.md#scopes)).

## Chunked body workflow

`create_ticket` and `update_ticket` cap the inline `body` parameter at 10000 characters. To write a longer body, use the stub-plus-append pattern:

1. Call `create_ticket` (or `update_ticket`) with a short stub `body` — anything from an empty string up to the first 10000-character chunk.
2. Loop `append_ticket_body` with successive chunks of at most 10000 characters each. Chunks are concatenated to the end of the body in call order with no server-injected separator.

The cap exists because the Claude Code `/v1/messages` streaming-stall watchdog will sever the connection when a single tool call takes too long to flush bytes; capping each write at 10000 characters keeps every call comfortably under that ceiling. The cap applies to the inline `body`/`chunk` parameters and is symmetric across `create_ticket`, `update_ticket`, and `append_ticket_body` so callers can plan chunking once. Callers using `body_file`/`chunk_file` bypass the cap entirely — file-based writes are streamed directly from disk and do not require chunking. The same inline cap is enforced on the `bees create-ticket`, `bees update-ticket`, and `bees append-ticket-body` CLI subcommands.

For a single-ticket update, the file alternative requires content that is not whitespace-only; use inline `body=""` (CLI `--body ""`) for an empty stub or a deliberate clear.

## Escape handling in body content

Inline and file-sourced body content are handled differently, on purpose:

- **Inline content** (MCP `body` / `chunk`, CLI `--body` / `--chunk`): the two-character sequences backslash + `n` and backslash + `t` are expanded into a real newline and tab. This undoes the double-escaping LLM callers often produce when they put multi-line text into a JSON string.
- **File-sourced content** (MCP `body_file` / `chunk_file`, CLI `--body-file` / `--chunk-file`, including `-` for stdin): accepted content is stored as written, with no escape processing. A file is not JSON, so there is no double-escaping to undo, and expanding would corrupt content such as code examples (`printf` format strings, string literals). File content is the way to store a literal backslash + `n`.

The CLI and MCP update adapters reject file content whose `strip()` result is empty immediately after the file read, before calling the core update function. This covers CLI paths, `/dev/stdin` and `-`, including newline-only input, and MCP `body_file`. They return `status: error`, `error_type: invalid_argument` (CLI exit 1), leaving all target files byte-identical in single or batch mode, including any accompanying field changes. The shared readers remain permissive; empty-file creation and empty append behavior are unchanged.

The core functions own the expansion and take a keyword-only flag: `unescape_body` on `_create_ticket`, `_update_ticket` and `_update_ticket_single`, and `unescape_chunk` on `_append_ticket_body`. Both default to `True` (inline). Every adapter that reads content from a file (the MCP tool wrappers in `src/mcp_server.py` and the CLI handlers in `src/cli.py`) passes `False`. A new body-from-file path must do the same, or it silently rewrites the file's escape sequences.

Whitespace is never trimmed, for inline and file-sourced bodies alike. Whitespace-only and newline-only file content is rejected on update; inline whitespace bodies remain accepted. `write_ticket_file` puts a blank line after the closing `---` and one newline after the body, and `parse_frontmatter` removes exactly those, so a body reads back as stored, leading whitespace and trailing newlines included, except CR line endings, which read back as `\n`. An appended chunk keeps its own newlines too: a chunk that ends in a newline leaves the next chunk on a line of its own.

## CLI Entry Point

The `bees` command is registered as a Poetry script pointing to `src/cli.py`. This file is the sole entry point for all CLI operations and has no MCP dependencies.

argparse dispatches each subcommand (`create-ticket`, `show-ticket`, `update-ticket`, `append-ticket-body`, `delete-ticket`, `get-types`, `set-types`, `update-config`, `serve`) to a dedicated handler function. The ticket subcommands use `asyncio.run()` to bridge into the async execution model. The `serve` subcommand is synchronous — in stdio mode it blocks on `mcp.run(transport="stdio", show_banner=False)` until the client process exits.

`create-ticket --body`, `update-ticket --body`, and `append-ticket-body --chunk` enforce the same 10000-character cap as their MCP counterparts; oversized values are rejected at the handler entry with exit 1 and a message on stderr naming the actual length and cap. For create/update, the message points first to the uncapped `--body-file` option, then to keeping a stub and using chunked appends. For append, it points to the uncapped `--chunk-file` option or splitting the text into several appends. See "Chunked body workflow" above.

`bees --version` (or `-V`) is a top-level flag, not a subcommand: it prints `{"status": "success", "version": "<version>"}` on stdout and exits 0, before any subcommand, repo or config is needed. After a subcommand, `--version` is an unrecognized argument and fails with the usual JSON error and exit 2. The version comes from `get_version()` in `src/version.py`, which reads the installed `bees-md` package metadata and returns `unknown` when that is missing. It is the same function `start_server` and `health_check` use, so the CLI and the MCP server always report the same value. `bees sting` mentions the flag.

Most CLI commands write JSON to stdout. When `main()` catches a `ConfigLoadError`, it prints the `config_load_error` result and exits 1. The failed transaction commits no config change, though earlier filesystem effects or completed migration hops may remain. For the same error, `bees sting` writes only `bees sting: <message>` to stderr and exits 1 so Claude Code displays the error and continues session startup. Oversized `--body` and `--chunk` values also produce stderr diagnostics. For `serve` and invalid `--test-config` input, see [startup diagnostics](#startup-diagnostics).

Precommit config write failures also return JSON on stdout, exit 1 and empty stderr, including for `colonize-hive` and `rename-hive`. Their `config_error` result names the selected config file in `path` and reports `Cannot write <config path>: <OS error>` in `message`. The failed transaction commits no config mutation; publication failure after a successful commit remains success with warnings (see [Atomic Write Strategy](configuration.md#atomic-write-strategy)).

Non-`serve` commands install a root NullHandler before dispatch, discarding otherwise unhandled log records instead of letting Python's fallback handler write them to stderr. They create no log file, including with `--config` or `--test-config`. Existing handlers installed by an in-process caller remain in place. Explicit stderr diagnostics are unaffected; `serve` continues to configure file logging to `~/.bees/mcp.log`.

The CLI handlers call the same core functions used by the MCP adapter layer (`_create_ticket`, `_show_ticket`, `_update_ticket`, `_delete_ticket`, `_get_types`, `_set_types`). There is no separate CLI business logic — the CLI is a different entry point into the same shared implementation.

## Server Startup and CLI Integration

**Entry point architecture**: Both `bees serve --stdio` and `bees serve --http` live in the `serve` subcommand handler in `src/cli.py`. The `--http` path adds undertaker scheduler startup and signal handling on top of the shared server initialization. There is no standalone `src/main.py` entry point for the HTTP server.

**`[serve]` extra guard**: After the no-flags usage check and before `mcp_server` is imported, `bees serve` (both `--stdio` and `--http`) runs `check_serve_dependencies()` from `src/serve_deps.py`. It is stdlib-only, so it runs when fastmcp or mcp is broken or missing. It never raises, and returns a message or None. It checks, in order: the installed `fastmcp` and `mcp` versions against the supported ranges (the `[serve]` bounds below); that both packages import and are real packages, not the empty namespace package Python makes from a folder with no `__init__.py` (`__file__` is None); and that every name `src/` imports from them exists (`Context`, `FastMCP`, `NotFoundError`, `FunctionTool`, `McpError`); this catches a half-installed fastmcp, since fastmcp 3.3 and later keeps its files in the separate `fastmcp-slim` distribution and an in-place upgrade across that split can leave an empty `fastmcp/` folder behind that still imports. A missing distribution is not itself a failure when the import works. Users who only need the ticket CLI commands are not required to install FastMCP, since the check runs only for `serve`. The supported ranges in `serve_deps.py` must match the `serve` extra in `pyproject.toml`.

### Startup diagnostics

A failed dependency check or MCP import prints the problem, installed versions, supported ranges, reinstall instructions and log path on stderr and exits 1. The handler also tries to log the failure to `~/.bees/mcp.log`. The pip command from `pip_fix_command()` targets the interpreter running bees. Stdio reserves stdout for the MCP stream.

The CLI rejects malformed `--test-config` JSON, a missing override file or an override without the required keys on stderr alone and exits 1. For `serve`, this happens before file logging starts, as does rejection of `--config` combined with `--test-config`.

HTTP config diagnostics depend on the stage at which the error occurs.

| Stage | Result |
|---|---|
| Initial global load or later scoped load | Both handlers catch [config load errors](configuration.md#unloadable-config-file), including duplicate canonical scopes. They log the failure, name the log on stderr, print JSON on stdout and exit 1. |
| Initial global settings validation | A plain `ValueError`, such as a non-boolean `delete_with_dependencies`, escapes with a traceback on stderr. |
| Port lookup without `--port` | The extra global load runs between the two handlers. If it raises `ConfigLoadError`, `main()` prints JSON on stdout and exits 1 without the stderr line naming the log. |
| Scoped settings validation | A plain `ValueError`, such as an invalid undertaker schedule, produces a logged error, a message on stderr and exit 2. |

Startup failures handled by `_serve_fatal()`, including caught transport errors, are logged and reported on stderr with the log path.

If the log directory cannot be created or the log file cannot be opened, both transports refuse to start with exit 1 and one stderr line naming the log path and OS error, nothing on stdout, no traceback and nothing logged to the file.

**`[serve]` version bounds**: The `serve` extra declares `fastmcp` (3.x) and `mcp` (1.x), each capped below its next major version. `mcp` is declared directly, not left to come in through `fastmcp`, because `mcp_roots.py` imports `McpError` from `mcp.shared.exceptions`. The caps are required: without them, pip resolves fastmcp 4, which pulls in mcp 2, where that import fails; the dependency check then stops `bees serve` at startup with the fix on stderr. The PEP 621 extra in `[project.optional-dependencies]` must match the Poetry caret pins; `tests/test_package_entry_point.py` checks both the caps and the match.

**Per-hive integrity model**: The server always starts regardless of hive state (the config file itself must load for `--http`, see above). Use `sanitize_hive` to detect and repair corruption in a specific hive.

**Signal handling** registers SIGINT and SIGTERM handlers to ensure cleanup before exit, supporting standard Unix process management.

## Relationship Synchronization

The relationship synchronization module (`src/relationship_sync.py`) provides core functionality for maintaining bidirectional consistency of all ticket relationships. Shared by create/update/delete MCP tools to ensure atomicity and data integrity.

**Key Functions**:
- `add_child_to_parent()`, `remove_child_from_parent()`: Handle parent-child relationships with idempotency
- `add_dependency()`, `remove_dependency()`: Handle dependency relationships bidirectionally
- `validate_ticket_exists()`, `validate_parent_child_relationship()`, `check_for_circular_dependency()`: Enforce rules and prevent cycles

**Batch Operations**: `sync_relationships_batch()` handles multiple relationship updates atomically using seven-phase execution: validation, loading, deduplication, backup (WAL), update, write-with-rollback, and cleanup.

For complete details, see `relationships.md`.

## Query System Integration

The MCP server exposes query operations through `execute_named_query()` and `execute_freeform_query()` tools. The query system implements a multi-stage pipeline for filtering and traversing tickets using search terms (type=, id=, id~, status=, title~, tag~, parent=, guid=, hive=, hive~) and graph terms (parent, children, up_dependencies, down_dependencies). An optional `report` key in the query returns chosen ticket fields instead of bare IDs.

Terms in one stage AND together, so two different `id=` terms never match. Use `id~` alternation to select several known tickets, e.g. `{stages: [["id~^(b[.]aaa|b[.]bbb)$"]], report: [title, ticket_status]}`.

The `execute_freeform_query` and `add_named_query` tool descriptions document the `report` fields and one-line flow-style example queries. They are static docstrings that repeat the values in `src/query_parser.py`; keep them in sync with the CLI help (see "Query Help Surfaces" in `queries.md`).

For complete architecture details, see `queries.md`.
