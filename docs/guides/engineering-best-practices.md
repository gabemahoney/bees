# Engineering Best Practices

A practical checklist for writing and reviewing code. Prioritize substance over style — focus on things that break, leak, or rot.

## 1. Dead & Obsolete Code

Remove it. Don't comment it out, don't leave it "just in case."

- Commented-out code blocks
- Unused functions, variables, or imports
- Old implementations left behind after a refactor
- Debugging artifacts: `print()`, `console.log()`, stray `TODO` comments

Version control is your safety net — delete with confidence.

## 2. Architecture & Design

Code should be consistent with its neighbors and no more complex than necessary.

- **Match existing patterns.** If the codebase uses a convention, follow it. Don't introduce a second way of doing the same thing.
- **Separate concerns.** Business logic, API handling, and data access belong in different layers. Don't mix them.
- **YAGNI.** Don't build abstractions for hypothetical future requirements. Three similar lines of code are better than a premature helper function.
- **Keep interfaces consistent.** If similar modules expose similar APIs, a new module should too.
- **Treat ticket bodies as plain text.** Bees never assumes a lexical or semantic structure in ticket bodies: no headings, sections or markup are required or interpreted. Body features work on plain text and caller-supplied patterns.
- **Lock-free designs for read-then-write paths need a full Idea, PRD and SRD.** A lock-free design for any read-then-write path goes through a full Idea → PRD → SRD, and the SRD needs a TLA+ Formal Model of the concurrent write protocol. (The User, 2026-10-25, Slack C0C7J562ML6 ts 1792950652.291689: "This is any case where there is a read then a write." … "This needs a proper prd, srd treatment. The srd needs a tla model". The User approved this text on 2026-12-16: https://thehive-3122986.slack.com/archives/C0CDXQLSK1Q/p1797447012802409.)

## 3. Security & Correctness

These are non-negotiable. A security bug is not a "nice to have" fix.

- **Input validation:** Validate all user input at system boundaries (Pydantic models, type checks, schema validation).
- **SQL queries:** Always parameterized (`?`, `:param`). Never f-strings or string concatenation.
- **File paths:** Use `Path()`, validate against expected workspace. Never trust user-supplied paths directly.
- **Secrets:** Load from environment or config. Never hardcode API keys, passwords, or tokens.
- **Authentication:** Verify auth on every protected endpoint. Don't assume middleware handled it.
- **Error responses:** Never expose stack traces, internal paths, or sensitive data to end users.

## 4. Code Quality

Write code that the next person can read without a decoder ring.

- **Function length:** If it's over 50 lines or nests more than 3 levels deep, extract helpers.
- **DRY violations:** If you're copying a block of code, it's time for a shared function.
- **Magic values:** Named constants over mystery numbers and strings.
- **Naming:** A function's name should tell you what it does. A variable's name should tell you what it holds.
- **Comments:** Only where the logic isn't self-evident. Don't narrate the obvious.
- **Bare except clauses:** Always catch specific exceptions. `except:` hides bugs.

## 5. Error Handling

Errors are a first-class concern, not an afterthought.

- **Specific exceptions.** Catch what you expect. Let unexpected errors propagate.
- **Resource cleanup.** Files, connections, and locks should use context managers (`with` statements, try/finally).
- **Critical paths.** Any I/O, network call, or external dependency needs error handling.
- **Actionable messages.** Error messages should help the user (or the next developer) understand what went wrong and what to do about it.

## 6. Testing

Tests prove the code works. Missing tests mean you're guessing.

- **New functions need tests.** No exceptions.
- **Cover edge cases.** Empty inputs, null values, boundary conditions.
- **Test error paths.** Don't just test the happy path — verify expected exceptions are raised.
- **Keep tests accurate.** When code changes, update the tests. Stale tests are worse than no tests.
- **Test the right thing.** Each test should verify one behavior. If a test name needs "and" in it, split it.

## 7. Performance

Don't optimize prematurely, but don't create obvious bottlenecks either.

- **N+1 queries.** Database calls inside loops are almost always wrong. Batch them.
- **Memory.** Don't load entire files into memory when you can stream.
- **Connection pooling.** Reuse database connections instead of creating one per request.
- **Async discipline.** Don't use synchronous I/O inside async functions — it blocks the event loop.
- **Cache invalidation.** If you cache something, define when and how it expires.

## 8. Ticket Reads and the Cache

The ticket cache is an internal optimization inside `read_ticket()`. Ticket reads must call `read_ticket()`, except for the pipeline bulk load described below.

- **Use `read_ticket()` for ordinary ticket reads.** MCP handlers, linting and relationship sync must use it for shared parsing, validation and cache rules. Outside the pipeline bulk-load exception, never open ticket markdown files and parse them directly.
- **Pipeline bulk-load exception:** `PipelineEvaluator._load_tickets()` in `src/pipeline.py` discovers files with `iter_ticket_files()` and calls `parse_frontmatter()` directly, skipping parse failures and files without a truthy `schema_version`. It applies `read_ticket()`'s `validate_structure()` to require non-empty string `id`, `type` and `title` fields. It also requires `parent` to be a string or null and `children`, `up_dependencies` and `down_dependencies` to be lists of strings when present. Files failing these structural checks are skipped with a warning before indexing or reverse-relationship construction, so malformed siblings cannot abort queries or undertaker; business rules remain the linter's concern. It builds its own query dictionaries once at initialization, reuses them for query stages and batch queries, and never writes ticket files. It neither reads nor populates the ticket cache. This keeps bulk loading efficient by avoiding per-ticket cache overhead and cache pollution from one-shot query loads. A new evaluator reads the files again. See [Bulk Read Path Caching](../architecture/caching.md#bulk-read-path-caching).
- **Use `use_cache=False` for cemetery files only, with an explicit `file_path`.** Ordinary live reads retain the default `use_cache=True`. Archive Lookup's GUID confirmations use this uncached mode so they cannot replace a cached live ticket or seed an ID-only read with archived data. It bypasses all ticket-cache operations on success and failure; see [caching.md](../architecture/caching.md#read-through-behavior).
- **Follow the [cache ownership rules](../architecture/caching.md#cache-ownership).** Only `src/reader.py` may read or populate ticket-cache data in production. Presence checks via `cache.contains(ticket_id)` are allowed from any module, and tests may inspect or reset the cache directly. Eviction ownership is summarized below.
- **Use the shared file-signature helpers for other file caches.** `file_signature()`, `trusted_signature()`, and `FileSignature` in `src/cache.py` are the freshness check for any in-memory cache of on-disk file contents, and any module may import them (`src/config.py` does, for the global config and `identity.json` caches). Take the signature before reading the file and key the entry on `trusted_signature()` of it, never the raw signature, so a file modified within `RACY_WINDOW_NS` (3 s) of the read is re-read instead of served stale. See [caching.md](../architecture/caching.md#freshness-check).
- **Mutate config through `update_global_config()`.** Keep config-dependent selection, validation and changes inside the callback, since it can run again on fresh state after contention. Snapshot save helpers are for deliberate replacements in tests/tooling. A config cache hit must also pass the successor-claim check; the publication's file signature alone is insufficient. See [Config API](../architecture/configuration.md#config-api).

### Write-Path Rules

- **Let `write_ticket_file()` evict its writes.** It evicts after the write succeeds, including each related ticket written during relationship sync. Callers must not evict again.
- **Evict after successful mutations that bypass the writer.** A move or delete must call `cache.evict(ticket_id)` for each affected ticket after the filesystem operation succeeds; failures do not evict.
- **Never populate the cache on the write path.** Write operations must not call `cache.put()`. The cache is populated lazily by `read_ticket()` on the next read. Populating on write bypasses file-signature validation and can serve data that is already stale.

## 9. Ticket File Discovery

Select the utility from `src/paths.py` for ordinary live discovery, broad lint scans or cemetery discovery as described below. Never use raw walks or glob patterns over hive or cemetery directories.

- **Always use `iter_ticket_files()`, `iter_ticket_files_deep()` or `iter_archive_ticket_files()` for ticket-file traversal.** All live in `src/paths.py`. They walk with `walk_hive()`, filter directories selectively, never enter a nested hive below the walk root, and correctly handle ticket directories whose names end in `.md` (e.g. slug `md`).
- **Never use `glob("*.md")` or `rglob("*.md")` over hive directories.** These raw globs match directories whose names end in `.md`, causing `IsADirectoryError` when the caller tries to open them as files.
- **Use `iter_ticket_files()` for normal operations** on well-structured hives (production code, migrations, indexing).
- **Use `iter_ticket_files_deep()` for broad scans** (linting, misplaced-file detection) — it enters all non-hidden directories except `evicted/` and `cemetery/`.
- **Use `iter_archive_ticket_files(cemetery_root)` for cemetery scans.** It recognizes ticket-ID and Long-Form-ID directories and archive rename layouts, excluding non-ticket folders and foreign subtrees rooted in them. The caller must first select the cemetery and use `ArchiveHiveBoundary` for the resolved-ownership checks described in [storage.md](../architecture/storage.md#directory-traversal), as `lookup_archive_hints()` does.
- **Use `walk_hive(root, enter=...)` when you need directories rather than ticket files** (empty-directory cleanup, a subtree walk for delete or the undertaker). Its optional keyword-only `onerror` is forwarded to `os.walk`, with default `None` preserving existing error handling; the cemetery walker supplies a raising callback so Archive Lookup can discard a failed hive's matches. Never walk a hive or ticket directory tree with `os.walk`, a recursive `os.scandir` or `rglob`: a raw walk descends into a nested hive (a subdirectory with its own `.hive/`, or the root of a hive registered in any scope) and treats that hive's tickets as this hive's own.
- **Check `hive_crossing_reason(hive_root, src, dest, operation=...)` before moving or deleting a ticket directory, and `find_nested_hive_root(dir)` before moving a hive folder.** `hive_crossing_reason` is the shared check: it runs `find_enclosing_hive_root`, which catches a source, target or deleted directory inside a nested hive, and `find_nested_hive_root`, which catches a nested hive anywhere below the directory being moved or deleted, or below an existing target the move would merge into, and returns the reason naming the other hive, or `None`. A move into or out of a nested hive, one that carries one or merges into a directory holding one, or a delete that would remove one must not happen: refuse it before changing anything, naming the other hive. The linter reports it as `cross_hive_move_blocked`, move-bee lists the bee in `failed`, the undertaker fails the run with no bee moved, delete fails the ticket (`delete_failed`, or `failed` in a bulk delete), and `rename_hive` with folder rename returns `nested_hive`.
- **Keep foreign subtrees out of any broad scan, and pass them as `skip_dirs` when locating or walking a ticket's files for a fix.** A ticket's folder can hold ticket files that are not the hive's (a test fixture, found by `find_foreign_subtrees()`), and a copy of a hive ticket's ID inside one must not be taken for the ticket. `iter_ticket_files_deep()` also yields tickets in foreign subtrees, so scan through `TicketScanner`, which leaves them out and records the subtrees in `foreign_subtrees`, or filter with `find_foreign_subtrees()`. `find_ticket_file()` and `walk_hive()` take the subtrees' roots as `skip_dirs`.
- **Never `rmtree` an existing target directory to make room for a move.** The target can hold the directory being moved (a ticket misplaced inside its own expected directory) or other tickets and files. Merge into it instead: refuse the move when an entry name clashes or the target lies inside the source, check each name again just before moving that entry (the target can change after the first check), and after a move, failed or not, remove leftover directories with `rmdir` only, so nothing a failed move left behind is deleted. The linter's `_move_ticket_dir()` does this; the linter reports a refused move as `move_target_conflict` and a failed one as `directory_enforcement_failed`.
- **Never `shutil.move` a directory onto an existing target unless you mean to merge (as above).** `shutil.move` onto an existing directory moves the source inside it, nesting one ticket tree in another. Refuse when the target exists (`exists()` or `is_symlink()`, so a dangling symlink counts), and check again just before the move, since another run can create it in between. The undertaker refuses an existing cemetery target this way.
- **Use `compute_ticket_path(ticket_id, hive_root)` to build a ticket's expected path deterministically** without any filesystem scan. Call `.exists()` on the result to check presence. Never construct ticket paths manually via string concatenation or `Path` arithmetic.
- **Use `find_ticket_file(hive_root, ticket_id)` to locate a specific ticket** when you need to search rather than compute. Pass `deep=True` only when looking for misplaced tickets.
- **Use `get_ticket_path(ticket_id, ticket_type, hive_name)` for existing tickets** when you have the hive name — it calls `compute_ticket_path` internally and raises `FileNotFoundError` if the file is absent.

## 10. Ticket Writes

Always use the canonical write utility. Never write ticket files directly.

- **Always use `write_ticket_file()` from `src/writer.py`.** It performs atomic writes (temp file + rename) and automatically evicts the written ticket from the cache. Direct file writes skip the atomic rename (leaving partially-written files on disk if interrupted) and miss cache eviction (leaving stale data for the rest of the server process).
- **Never use `Path.write_text()` or `open().write()` on ticket markdown files.** These bypass both atomicity and cache eviction.
- **Never use file-system locks** (`fcntl.flock`, `lockf`, lock files). A lock can fail to unlock, and other writes must pause until it does, which creates backups.

## 11. Configuration Loading

Always load config through the canonical loader. Never read config.json directly.

- **Always use `load_bees_config()` or `load_global_config()` from `src/config.py`.** These functions handle scope matching, hive name normalization, and file-signature-based caching. Direct `json.load()` reads skip scope matching (leaking out-of-scope hives), miss schema migrations, and re-read the entire config on every call.
- **Use `resolve_child_tiers_for_hive()` and `resolve_status_values_for_hive()` from `src/config.py`** for per-hive settings. These implement 4-level fallback resolution: (1) hive identity.json, (2) scope config, (3) global config, (4) default. Directly accessing `config["child_tiers"]` skips hive-level overrides from identity.json.

## 12. ID Generation and Validation

Always use the collision-safe generator and strict validator.

- **Always use `generate_unique_ticket_id()` from `src/id_utils.py`** when creating tickets. It checks all hive roots for collisions and has density-aware fallback. Never call `generate_ticket_id()` directly — it skips collision detection and can silently produce duplicate IDs.
- **Always use `is_valid_ticket_id()` from `src/id_utils.py`** to validate ticket IDs at system boundaries. Ad-hoc regex checks miss format and length constraints.
- **Always use `normalize_hive_name()` from `src/id_utils.py`** when looking up hives by name. Hive names in config are normalized; ad-hoc `.lower().replace(" ", "_")` misses edge cases like hyphens, multiple spaces, or leading digits.

## 13. Project Conventions

Every project has its own norms. Respect them.

- Check `CLAUDE.md`, `CONTRIBUTING.md`, or equivalent for documented standards.
- Follow the project's file organization and naming conventions.
- Use the project's designated linters and formatters (ruff, black, eslint, prettier, etc.).
- Match the commit message format the team uses.
- When in doubt, look at how existing code handles the same situation.

## 14. Prioritization

Not all issues are equal. When reviewing or writing code, focus in this order:

1. **Security vulnerabilities** — fix immediately
2. **Logic errors** — fix immediately
3. **Missing tests** — add before merging
4. **Architecture problems** — address in current work if feasible
5. **Code quality** — address if touched, don't go hunting
6. **Style nits** — let the linter handle it
