# Changelog

## 0.9.12rc1 (2026-12-20)

Behaviour changes:

- MCP write tools now refuse an explicit `repo_root` that differs from the client's own root (live or remembered), returning `repo_root_mismatch` and writing nothing instead of silently writing to the client's root. Omit `repo_root` or open the client in the intended folder; reads and clients without an available root keep their existing behavior (b.imv, GH#65).
- Stored references whose resolver the hive's allowlist excludes now show a per-entry error instead of being resolved, including after clone, `move-bee`, hand edits or a tightened allowlist. A missing `resolver` key, `default` and `file-path` now count as one name on write and read, so a `["file-path"]` allowlist no longer refuses entries without a resolver key (b.rqo).

Changes:

- Keep unreleased changelog entries in per-ticket notes, join them during release preparation, and check that merging a release preserves main's newer notes and the released history (b.2ar).
- The maintainers' `/publish` skill now finds a ticket's GitHub issues under its `## Source References` as well as in `github` reference materials, and closes only the issues of tickets in the release, listing partly covered ones instead of closing them (b.8ov).
- `show-ticket` (MCP `show_ticket`) now resolves a ticket's reference entries concurrently, up to 8 at a time, instead of one after another, keeping results in entry order. Per-entry errors, timeouts and resolver process cleanup are unchanged; multi-ID calls still handle tickets one at a time (b.qz9, GH#66).
- `/publish publish-only <release-commit>` publishes a release version already committed on a release branch: it builds from an archive of that commit, tags it, then merges it into main, keeping main's newer changes. CONTRIBUTING describes this release-train path (b.wns).

Fixes:

- `show-ticket` and freeform/named queries (CLI and MCP) now explain why no hives are visible when their searched collection is empty, through an optional `message` while preserving successful read results (b.66e, GH#72).
- Percent-decode MCP roots' local file URIs so folders with spaces, percent signs or non-ASCII names resolve correctly, including with a real-path `repo_root`. Non-local or invalid roots use the existing no-client-root fallback. A hand-written percent-encoded scope key (for example, `.../my%20project`) will stop matching; use the decoded path instead (b.dau).
- Over-cap inline `body`, `chunk`, `old` and `new` refusals (CLI and MCP) now state the length and the 10000-character inline cap and name the uncapped route: `--body-file`/`body_file` (or a stub plus appends) for create and update, `--chunk-file`/`chunk_file` or split appends for append, and split edits or `update-ticket --body-file`/`update_ticket` `body_file` for `edit-ticket-body`. Error types are unchanged; MCP `update_ticket` no longer adds a stray `literal_error` (b.qmw, GH#68).
- `start_watcher()` (`src/watcher.py`, PRD §20) now regenerates indexes after changes. Its debounced regeneration ran on a timer thread without the caller's repo root and failed with `repo_root not set in context` (b.ube).
- `start_watcher()`'s no-hives error now names the repo root and the config bees read (`No hives configured for '<repo root>' in <config>. Cannot start watcher.`) instead of always `~/.bees/config.json` (b.xds).

## 0.9.11 (2026-12-19)

Behaviour changes:

- CLI `update-ticket` and MCP `update_ticket` now apply `tags` full replacement (single mode only), then `remove_tags`, then `add_tags` per ticket. A tag in both incremental lists ends up present instead of removed, in single and batch updates regardless of CLI flag order (b.syj, GH#59).
- Unknown `hive=` names or names outside the query's configured hive collection now return `hive_not_found`, listing available hives (CLI exit 1), instead of succeeding with empty results. This affects saved named queries and undertaker queries, including `undertaker_schedule`. Freeform/named queries use scope-merged hives (all scopes for queens); undertaker queries retain their current/owning-scope view, including for queens. `hive~` with no match still succeeds empty (b.np4, GH#57).
- A config with two keys for the same scope, such as `/projects/myrepo` and `/projects/myrepo/`, is now invalid. Every command that uses scopes, `update-config` included, fails with `config_load_error`, naming the file, both keys and their shared scope. Before, bees silently picked one key, so settings written to one block could be ignored by another command. There is no automatic migration. To fix the config by hand:
  - Back up the file the error names, usually `~/.bees/config.json`.
  - Keep one of the two keys. Move the other block's `hives`, `child_tiers`, `status_values` and `queries` into it, keeping one entry where both blocks define the same name or setting.
  - Delete the other key and save. Leave `config_revision` and the revision directory as they are.
  - The next command loads the fixed file, and a running server needs no restart. See [Scopes](docs/advanced-usage.md#scopes) (b.9va).
- A config write that fails before committing, for example under a read-only `~/.bees` or on a full disk, now returns `error_type: config_error` from every config-writing command and tool. `colonize-hive` used to return `config_write_error` and `rename-hive` `config_save_error` for these failures; callers matching those types for write failures should match `config_error` instead. `rename-hive` keeps `config_save_error` for its other save failures (b.9f4, GH#62).

Changes:

- Fix `get-types` (MCP `get_types`) to list in `hives` every hive registered in any scope matching the repo root, not only the most specific scope's; the most specific scope's entry wins for a duplicate hive name. `scope` still reports the most specific matching scope's raw `child_tiers` (b.dyo, GH#53).

- Session-start CLI guidance now lists per-command selector and body flags; MCP tools are unchanged (b.unc, GH#50).

- `show-ticket` help, MCP descriptions, `bees sting` and the README now say it always returns the body (or `matches`) and point to `execute-freeform-query` with an `id=` stage and `report` for a ticket's fields without its body. `--match` help adds a lazy-match and lookahead example for text up to the next line starting with chosen text. Behaviour is unchanged (b.jvb, GH#56).

- `update-ticket` help and MCP `edit_ticket_body` descriptions now call `edit-ticket-body` a plain-text find-and-replace of exact text you supply, not a body-section edit. Behaviour is unchanged (b.y5f).

- Normalize `hive=` values like other hive-name inputs, accepting display names, any case and space/hyphen spellings in freeform, named and undertaker queries on CLI and MCP (b.np4, GH#57).

- Return JSON `invalid_argument` errors on stdout for CLI body-text file and stdin read/decode failures (`--body-file`, `--chunk-file`, `--old-file`, `--new-file`), with empty stderr, exit 1 and no writes or content echoed (b.1ig).

- Fix `--test-config` resolution errors to return JSON on stdout outside `serve`: malformed inline JSON is `usage_error` (exit 2); file read, UTF-8, file JSON and shape errors are `invalid_argument` (exit 1). Serve keeps one stderr line and exit 1; file read failures no longer print tracebacks (b.nnb).

- Add `--line` to `append-ticket-body` (MCP `line: true`) to append whole lines, adding one newline before the chunk only when a nonempty body lacks one. Default concatenation, empty-chunk no-ops and archive hints are unchanged (b.wu2, GH#55).

- **Breaking:** CLI flags must be spelled in full on every command, including `setup` and `serve`. Undocumented prefixes now return JSON `usage_error`, exit 2 and write nothing. Use the full flag spelling; exact flags, `--flag=value`, short flags and documented aliases remain supported (b.qhp).

- **Breaking:** Each CLI flag may now be given only once per command, on every command including `setup` and `serve`; this covers `--config`, `--test-config` and zero-argument flags such as `--force`. A repeat (`--flag value` or `--flag=value`) returns JSON `usage_error` naming the flag, exit 2 and empty stderr, and reads or writes nothing. Give several IDs as one `--ids A B`; single occurrences, aliases, mutual exclusion and `-h`/`-V` are unchanged (b.3sk).

- Refuse configs with two keys for the same canonical scope on every load, cached read, `--test-config` override and config write, instead of resolving the tie. The error names the config's source. `colonize-hive`, with or without `--scope`, now reuses an existing key for the same scope instead of adding a second one. A new key keeps its spelling: the bare repo path by default, or the canonical form for an explicit `--scope` (b.9va).

- Fix `--test-config` hangs: `abandon-hive` naming a hive that no matching scope holds, and `update-config` migrating a schema 2.0 config with an existing registered hive folder, no longer deadlock. Under `serve --test-config` the server keeps answering later requests (b.bmr).

- Route FastMCP's own log lines under `bees serve --stdio`, such as its startup line and tool-call failure tracebacks, to `~/.bees/mcp.log` instead of stderr. stdout is unchanged, and fatal startup errors still also print one stderr line naming the log (b.5tr).

- Return JSON `config_error` instead of a traceback (CLI) or raw tool error (MCP) when a config write fails before committing, such as under a read-only `~/.bees`. `path` names the selected config and `message` reads `Cannot write <config path>: <OS error>`. The CLI prints it on stdout, exits 1 and leaves stderr empty; the attempted config change is not committed (b.9f4, GH#62).

- `bees serve` (stdio and HTTP) now exits 1 with one stderr line naming the log path when it can't open `~/.bees/mcp.log`, such as under a read-only `~/.bees`, instead of a Python traceback. Line breaks inside serve's one-line stderr messages are escaped (b.ut5).

- Name the config bees actually read in no-matching-scope messages, `abandon-hive --scope` misses and `serve`'s invalid-config message: the `--config` path, or "the supplied test config" under `--test-config`, instead of always `~/.bees/config.json` (b.jqg).

## 0.9.10 (2026-12-16)

Changes:

- Add archive location hints to CLI `edit-ticket-body` and MCP `edit_ticket_body` for archived ticket IDs, Long-Form IDs and bare GUIDs. They retain `ticket_not_found`; archived tickets stay read-only (b.cp3).

- Accept the exact text `null` as null for `up_deps`, `up_dependencies`, `down_deps` and `down_dependencies` on MCP `create_ticket` and `update_ticket`: create stores no dependencies and update clears the field. Duplicate spellings remain mutually exclusive before writing; other text stays rejected and schemas stay array-or-null (b.c17).

- Add `--ids ID` as a single-ticket alias for `--ticket-id ID` on `append-ticket-body` and `edit-ticket-body`. Passing both flags or several IDs is refused without writing; MCP tools are unchanged (b.b6g).

## 0.9.9 (2026-12-13)

Changes:

- Fix intermittent MCP `repo_root` errors after a successful roots reply: later `roots/list` timeouts reuse the same session's latest successful root, ahead of explicit `repo_root`, while keeping the 5-second bound and isolating roots between sessions. Errors now distinguish timeouts without an earlier root from unsupported roots, empty replies and roots request errors (b.t8n, GH#51).

## 0.9.8 (2026-12-12)

Behaviour changes:

- Config writes now require hard links on the filesystem holding `config.json`. Concurrent config commands no longer lose each other's changes; an unconfirmed publication returns success with a warning, and older bees versions or hand edits racing a write are outside the concurrency guarantee (b.bie, GH#46).
- Re-running `colonize-hive` without `--description` or resolver flags now keeps the hive's existing description and resolver allowlist instead of dropping them (b.j7a, GH#45).
- MCP tools no longer request `roots/list` from clients that don't advertise roots, and wait at most 5 seconds for an answer; without roots, pass `repo_root` explicitly or get its required-parameter error instead of a hang (b.9oz, b.zmx).

Changes:

- Limit MCP `roots/list` waits to 5 seconds, then log a warning and use explicit `repo_root` or return the existing required-parameter error when roots are unavailable (b.zmx).

- Respect MCP clients' advertised roots capability before requesting `roots/list`, so basic HTTP clients use explicit `repo_root` or receive its required-parameter error without hanging (b.9oz).

- Accept `up_dependencies` / `down_dependencies` as aliases for `up_deps` / `down_deps` on MCP `create_ticket` and `update_ticket`. Passing both spellings of one field is refused before writing, including equal, empty or null values. CLI flags remain `--up-deps` / `--down-deps` (b.dgq, GH#47).

- Clarify CLI, sting and MCP match help with the scoped DOTALL override `(?-s:^#+ .*$)` for individual heading lines and note that Python rejects `(?-s)`. MULTILINE and DOTALL defaults are unchanged (b.6er).

- Fix concurrent config commands losing unrelated changes: mutations retry against fresh state, and the later commit wins for the same key (b.bie, GH#46). Config writes now require hard links. Unconfirmed publication returns success with a warning; older bees and racing hand edits remain outside the concurrency guarantee.

- Preserve a hive's description and resolver allowlist in its marker and registration when re-running `colonize-hive` without those flags, retaining resolver restrictions on ticket creation and updates. Explicit resolver null still removes the restriction; explicit MCP description null still removes the description (b.j7a, GH#45).

## 0.9.7 (2026-12-10)

Behaviour changes:

- CLI file flags reading stdin (`-`) now decode it as strict UTF-8 whatever stdin's configured encoding or error policy: `create-ticket --body-file`, `update-ticket --body-file`, `append-ticket-body --chunk-file` and the new `edit-ticket-body --old-file`/`--new-file`. Invalid bytes are now refused with an error instead of being silently replaced or changed (b.yva).

Changes:

- Add `bees edit-ticket-body --old-file PATH` and `--new-file PATH` to read literal UTF-8 find/replace text from files or stdin (`-`), retaining the 10000-character input limit and refusing blank file input. All CLI file-input flags now strictly decode stdin as UTF-8 regardless of its configured encoding/error policy, including `update-ticket --body-file` and `append-ticket-body --chunk-file` (b.yva).

- Fix multi-ID query examples in CLI help, sting, MCP help and reference docs to show a complete flow-style query with the regex term double-quoted (b.k7n, GH#43).

## 0.9.6 (2026-12-07)

Behaviour changes:

- `sanitize-hive` with `auto_fix_dangling_refs` no longer clears a child's `parent`. A parent that is missing or contradicts the ID-encoded parent is reported (`parent_id_mismatch`) and kept, and the ticket is not moved; the option now removes only dangling dependency links (b.gww).
- New: `show-ticket --match REGEX` (MCP `show_ticket(match=...)`) returns the regex's non-empty matches in place of the body. The `--sections` option developed for b.s1k was replaced by `--match` before release and never shipped (b.s1k, b.z89).

Changes:

- Add CLI `show-ticket --match REGEX` and MCP `show_ticket(match=...)` to return all non-empty regex matches across body lines, with the usual ticket fields and per-ticket no-match errors (b.z89).

- Complete `bees sting`'s ticket command reference with body editing, cloning and resolver commands, guard it against parser drift, and point `update-ticket -h` to `edit-ticket-body` for section edits (b.8ms).

- Add `id~<regex>` query filtering to select several known tickets with an `id~` alternation and a `report` projection; query help and docs clarify that terms in a stage AND together and two different `id=` terms never match (b.ubn).

- `sanitize-hive` now reports unloadable ticket files instead of calling the hive clean, preserves parent and dependency references to them even with dangling cleanup enabled, skips directory enforcement for IDs with an unloadable copy and their descendants, and refuses moves that would carry a discovered ticket off its ID path (`move_target_conflict`) (b.wpi).
- Non-`serve` CLI commands now discard unhandled log records instead of duplicating warnings and JSON errors on stderr; no CLI log file is created (b.58p).
- Undertaker now locates matched tickets in one hive walk before archiving, avoiding a search per matched ID while preserving archive, cascade and skip results (b.7mt).
- `sanitize-hive` now reuses the target hive's ticket scan for linting instead of reading its tickets twice (b.vur).
- `sanitize-hive` now reports parent/ID mismatches, including null or empty child parents, instead of moving tickets or adding invalid child backlinks; `auto_fix_dangling_refs` no longer clears parents and only removes dangling dependency links (b.gww).

## 0.9.5 (2026-12-02)

- Add exact ticket-body find-and-replace through MCP `edit_ticket_body` and CLI `edit-ticket-body`, with optional replace-all, no-write match errors and a concurrent-change check (b.bgu).
- Empty file-sourced update bodies now return `invalid_argument` without writing over CLI (exit 1) and MCP; use inline `--body ""` or `body=""` to clear explicitly (b.y94).
- MCP null update bodies and CLI/MCP whitespace-only file-sourced update bodies now return `invalid_argument` without writing, including accompanying fields; use inline `body=""` or `--body ""` to clear explicitly (b.g9x).
- Creating a ticket with non-empty `children` now returns `invalid_children` before writing over CLI (exit 1) and MCP; create children separately with `parent`. Null and empty lists remain accepted (b.ygb).
- CLI usage errors now include `error_type: usage_error`; no subcommand and conflicting `--config`/`--test-config` outside `serve` also return JSON on stdout with exit 2 and empty stderr (b.af1).
- CLI list options for `create-ticket`, `update-ticket` and `colonize-hive` now reject JSON values other than lists of strings or `null` with exit 1 and an `invalid_argument` JSON error before writing tickets, hives or config (b.xd3).
- Malformed JSON options for `create-ticket`, `update-ticket` and `colonize-hive` now report JSON errors on stdout with exit 2 instead of tracebacks; CLI help clarifies usage/argument error exit codes (b.qfp).
- Queries and undertaker now skip ticket files with malformed required fields or relationship shapes, allowing healthy tickets to load and query results to sort normally (b.3ki).
- Clarify the engineering guide's pipeline bulk-load exception to `read_ticket()`: query evaluators parse frontmatter directly for performance without populating the ticket cache (b.cum).
- Index generation now lists only each hive's own tickets, excluding tickets in registered nested hives (b.e11).
- Hive walks and mutation guards now recognize markerless nested hives registered through symlinks, protecting their tickets from enclosing-hive scans and deletes (b.zxb).
- Correct stale move-bee, caching, storage and validation documentation; simplify README and PyPI README setup, moving alternate client, upgrade and uninstall steps to `docs/advanced-usage.md`; replace architecture code/config examples with prose (b.65v).
- Split ticket creation tests by feature area, preserving all existing test cases (b.uqx).
- Undertaker errors now include `error_type`, including `hive_not_found` for unknown or invisible hives (b.b8w).
- Undertaker cemetery reads no longer cache archived tickets when an archive rename is skipped (b.eir).
- Corrected frontmatter docs: the linter flags only six deny-listed keys; ticket rewrites drop all unknown and deny-listed keys (b.oji).
- `sanitize-hive` no longer slows quadratically on clean hives: directory enforcement walks the hive once instead of once per ticket (b.dpy).
- Update, append, delete and undertaker now accept hive display names in CLI and MCP calls (b.rzt).
- `create-ticket` help now explains when `--status` is required, and the `status_required` error names the flag and lists the allowed values (b.bf4).
- `show-ticket`, `update-ticket`, `delete-ticket`, `append-ticket-body`, `move-bee` and
  `clone` (MCP `show_ticket`, `update_ticket`, `delete_ticket`, `append_ticket_body`,
  `move_bee` and `clone_bee`) now add `archive_hints` for archived ticket IDs,
  Long-Form IDs and bare GUIDs, naming their hives and file paths for direct file access (b.a6p).
- Added `docker/Dockerfile.unit` and instructions for running the full unit suite offline through a job scheduler (b.gd4).
- PRD Appendix F now matches the CLI's `--body` and `--body-file` help for `create-ticket` and `update-ticket` (b.chx).
- The tree now passes the ruff lint check with no diagnostics (b.6i5).
- Single-ID `update-ticket` and `append-ticket-body` calls with `--hive` now return
  `ticket_not_found` JSON for malformed IDs, matching calls without `--hive` (b.g27).
- `delete-ticket` batches with `--hive` now report malformed IDs in `not_found`
  and finish parent-link cleanup for deleted children (b.jkb).
- `update-ticket` batches now continue past malformed IDs, reporting them in
  `not_found` without `--hive` or `failed` with `--hive` (b.zgg).
- The `--body` help for `create-ticket` and `update-ticket` now names `append-ticket-body`'s `--ticket-id` and `--chunk`/`--chunk-file` flags (b.nb9).
- `show-ticket` (MCP `show_ticket`) now reports each invalid-format ID in `errors`
  with `id`, `reason: "Invalid ticket ID format"` and `error_type: "invalid_ticket_id"`
  (matching archived Long-Form IDs and bare GUIDs use `archived_ticket` and the hint message instead),
  while still returning valid tickets in the same call. A call containing only
  invalid IDs now returns `status: success` and CLI exit 0 instead of exit 1;
  callers should inspect `errors` for per-ID failures (b.myu).
