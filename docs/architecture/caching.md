# Caching Architecture

## Overview

Bees maintains a module-level in-memory cache of parsed ticket data, keyed by `ticket_id`. The cache is scoped to the Python process lifetime and is populated lazily by reads using the default `use_cache=True`. Its purpose is to avoid redundant file I/O and parse operations when ticket files have not changed since the last read. Explicit uncached cemetery reads leave it untouched.

Ticket-cache reads and population are internal to `read_ticket()` in `src/reader.py`. Other permitted operations follow [Cache Ownership](#cache-ownership).

## Data Structure

The cache maps a key to a tuple of file signature, file path, and parsed ticket data:

- **Key**: `ticket_id` — the ticket's unique identifier.
- **Value**: `(FileSignature | None, Path, Ticket)` — `FileSignature` is the value returned by `file_signature()` in `src/cache.py`: the file's absolute path, device, inode, size, and nanosecond mtime (`st_mtime_ns`), taken from one `stat()` call. The stored signature is `None` when the file was too recently modified to trust (see Freshness Check). `Path` is the absolute filesystem path to the ticket's markdown file. `Ticket` is the parsed dataclass defined in `src/models.py`.

The backing store (`src/cache.py`) is a plain dict with five operations: `get`, `put`, `evict`, `clear`, and `contains`. `get` returns `(FileSignature | None, Path, Ticket) | None`. `put` takes `(ticket_id, signature, path, ticket)`, where `signature` may be `None`.

## Cache Ownership

- **Reads and population:** Only `src/reader.py` may call ticket-cache `get()` or `put()` in production code. `read_ticket()` owns freshness checks and stale-entry recovery.
- **Writes and other mutations:** `write_ticket_file()` owns eviction for every file it writes, including related tickets during relationship sync; callers must not evict again. Filesystem mutations that bypass the writer must call `cache.evict(ticket_id)` after they succeed. Failed mutations do not evict. See [Write Path Eviction](#write-path-eviction).
- **Presence checks:** Any module may call `cache.contains(ticket_id)` to check whether an entry exists; it returns no cached ticket data and does not establish freshness.
- **Tests:** Tests may inspect or reset the cache directly.

## Freshness Check

A cache entry is fresh only when the file's current signature equals the stored one. A change to any of the five fields causes a re-read, and an entry cached from a different path never matches.

Equal signatures do not prove equal contents. A write that lands within one timestamp tick of the version that was read and keeps its size can leave every field unchanged, whether it rewrites the file in place or atomically replaces it onto a reused inode. The racy-timestamp guard covers this case: after the `stat()` and before reading the contents, the signature is passed through `trusted_signature()`. If the file's mtime is within `RACY_WINDOW_NS` (3 seconds) of the current time, it returns `None`, and the entry is stored with a `None` signature. `None` never equals a current signature, so a file modified in the last 3 seconds is re-read on every lookup. Once the file is older, the next read stores its signature and later lookups are served from the cache.

Two cases can still serve stale contents: a writer that sets the mtime back to an exact earlier value while keeping the same size and inode (e.g. `os.utime` or archive extraction), and clock skew larger than the window, which makes a just-written file look old enough to trust.

`file_signature()`, `trusted_signature()`, and `FileSignature` are shared by every in-memory cache of on-disk file contents. The global config and `.hive/identity.json` caches in `src/config.py` use the same signature and guard. Global config additionally checks the permanent successor revision claim before every cached return: `config.json` can be unchanged while a newer commit awaits publication. Its data, path-bearing signature and logical revision are captured together in one immutable cache entry. Pending claims trigger discovery and helping publication; after a helping attempt the entry remains untrusted so later reads retry even if publication failed. Commits and path/override changes clear global cache state. See [Config API](configuration.md#config-api).

## Lazy-Loading Lifecycle

The cache is empty on server startup. No pre-warming or background population occurs. Entries are added on demand by cached reads:

1. **First read**: Cache miss. File is read from disk, parsed, and the result is stored under `ticket_id` with the file's current signature, or `None` if the file was modified within the racy window.
2. **Subsequent reads (unchanged file)**: `stat()` is called to compute the current signature. If it matches the cached signature, the cached `Ticket` is returned with no file I/O.
3. **Subsequent reads (changed file)**: Signature mismatch. File is re-read, re-parsed, and the cache entry is updated.

The cache has no size-based eviction policy. Entries remain until explicitly evicted or cleared, or until the server process ends.

## Read-Through Behavior

`read_ticket()` is the entry point for parsed `Ticket` reads. Pipeline query loading instead builds its own dictionaries directly from frontmatter (see Bulk Read Path Caching). Its optional `file_path` selects an explicit file, and keyword-only `use_cache` controls caching. `use_cache` defaults to `True`, preserving the two cached flows below for ordinary live reads.

**Path-provided mode** (`file_path` is given):

1. Calls `stat()` on the provided path to compute its current signature.
2. Checks the cache for a `ticket_id` entry with a matching signature. The signature includes the path, so an entry cached from a different path never matches.
3. Returns the cached ticket on signature match; otherwise reads, parses, and caches the file.

**ID-only mode** (`file_path` is omitted):

1. Checks the cache for a `ticket_id` entry to retrieve its stored `Path`.
2. If found, calls `stat()` on the cached path.
   - Signature match: returns cached ticket immediately.
   - Signature mismatch: re-reads from cached path and updates cache.
   - `FileNotFoundError`: evicts the stale entry and falls through to discovery.
3. On cache miss or after stale eviction, checks the expected live ticket path in each configured hive via `compute_ticket_path()`.
4. Once a path is found, reads, parses, and caches the result (including the discovered path).
5. Raises `FileNotFoundError` if the ticket is not found in any hive.

**Uncached cemetery mode** (`use_cache=False`): Requires an explicit `file_path`; omitting it raises `ValueError`. It uses the same parsing, structural validation and field conversions as cached reads, but never consults, populates, replaces, evicts or otherwise changes the ticket cache, on success or failure. It also bypasses the cache's file-signature checks and performs no ID-only discovery.

The undertaker uses this mode when reading GUIDs from cemetery files before renaming them. These reads leave no archived entry in the live ticket cache, including when a missing GUID or a rename failure skips the rename.

`lookup_archive_hints()` in `src/archive_hints.py` uses this mode only when a short-named archive file needs its frontmatter `guid` confirmed against a Long-Form ID or bare GUID; name-only matches need no read. Since the cache is keyed by ticket ID, an archive read must neither replace a cached live ticket with the same ID nor seed later ID-only reads. With no live ticket or preexisting cache entry, an ID-only read of the archived ID after GUID confirmation still raises `FileNotFoundError`. The Archive Lookup retains no state between calls, so the next call sees archive changes without a cache reset.

## Bulk Read Path Caching

Bulk operations that load `Ticket` objects use `read_ticket()` with the default `use_cache=True`. These callers pass an explicit `file_path` after discovery:

- **`list_tickets()`** (`src/paths.py`): Discovers ticket files via `iter_ticket_files()`, then calls `read_ticket(ticket_id, file_path=path)` for each. Ticket parsing is cache-backed; only directory traversal touches the disk unconditionally.
**Pipeline exception:** `PipelineEvaluator._load_tickets()` (`src/pipeline.py`) discovers files with `iter_ticket_files()` and calls `parse_frontmatter()` directly, skipping parse failures and files without a truthy `schema_version`. It uses `validate_structure()` for required fields and checks parent and relationship-list shapes before indexing; structurally invalid files are skipped with a warning. It builds a read-only query dictionary once per evaluator and neither reads nor populates the ticket cache. A new evaluator reads the files again.

`infer_ticket_type_from_id()` (`src/paths.py`) also uses the cache, but delegates to `get_ticket_type()`, which calls `read_ticket(ticket_id)` without a path. It follows the ID-only flow in [Read-Through Behavior](#read-through-behavior), using a cached path or checking computed paths in configured hives; it does not perform a directory search.

File discovery itself (`iter_ticket_files()`, `find_ticket_file()`) still performs direct directory traversal — the cache operates at the parsed-ticket level, not the filesystem-scan level. Reads of `Ticket` objects after discovery use the cache unless explicitly disabled for cemetery files; pipeline loading follows the separate path above.

## Error Handling

The following cache effects apply only to `stat()` calls in cached reads. Uncached cemetery reads propagate read, parse and validation errors without any cache interaction.

- **`FileNotFoundError` on a provided path**: The ticket file no longer exists at the expected location. The cache entry is evicted, and the exception propagates to the caller unchanged. No warning is logged — external deletion is a valid state.
- **`FileNotFoundError` on a cached path in ID-only mode (stale path recovery)**: The cached path no longer exists, but the ticket may have moved to a different location. The cache entry is evicted and `read_ticket()` falls through to the live hive discovery described above. This is distinct from a deleted ticket — if discovery succeeds, the ticket is read and cached with its new path.
- **Any other `OSError`** (e.g., `PermissionError`): The file still exists but is temporarily unreadable. The cache entry is **not** evicted, and the exception propagates to the caller unchanged. The cache layer does not swallow or transform these errors.

## Write Path Eviction

The write path is eviction-only. Write operations never populate the cache — they only remove stale entries. After a filesystem write succeeds, the affected ticket's cache entry is evicted so the next read fetches fresh data from disk.

### Eviction Timing

Eviction always occurs **after** the filesystem operation completes successfully. If the write fails, no eviction occurs and the cache retains the last-known-good entry.

### Single Eviction Owner: `write_ticket_file()`

`write_ticket_file()` (`src/writer.py`) is the **sole eviction owner for files it writes**. It evicts the affected ticket's cache entry immediately after `os.rename()` succeeds. Eviction does **not** occur in the except/cleanup branch — a failed write leaves the cache entry intact.

**Callers must not call `cache.evict()` themselves after `write_ticket_file()`.** The writer handles eviction internally, so adding a caller-side evict would result in a redundant (harmless but incorrect) double eviction.

### Non-Writer Eviction Sites

Outside `write_ticket_file()`, these operations call `cache.evict(ticket_id)` directly after a successful mutation or when recovering a stale cached path:

- **`_delete_ticket()`** (`src/mcp_ticket_ops.py`): Evicts each ticket after `shutil.rmtree()` removes its directory. Deletion is not a write operation and does not call `write_ticket_file()`.
- **`enforce_directory_structure()`** (`src/linter.py`): `_move_ticket_dir()` evicts each ticket after relocating its directory (a refused move, or one that fails partway, evicts nothing). Moving is not a write operation.
- **`_move_bee_core()`** (`src/mcp_move_bee.py`): Evicts the moved bee after `shutil.move()` succeeds. Cached children recover through ID-only stale-path detection on their next read.
- **`read_ticket()`** (`src/reader.py`): In cached mode, evicts the cache entry on `FileNotFoundError` during `stat()` of a provided or cached path, with the different outcomes described in [Error Handling](#error-handling).

### Create Operations

Creating a new ticket does not evict any cache entry for the new ticket itself — there is no prior cache entry to remove. `write_ticket_file()` calls `cache.evict()` internally, which is a no-op when no entry exists. Relationship sync during creation adds a new child to its parent's `children` array and syncs dependency backlinks. It calls `write_ticket_file()` for each related ticket; the writer handles their evictions. Existing tickets cannot be adopted by passing `children` on create: non-empty lists return `invalid_children`, while null and empty lists remain accepted.

