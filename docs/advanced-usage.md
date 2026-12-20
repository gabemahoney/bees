# Advanced Usage

Tickets are stored as simple markdown files with yaml front-matter for metadata.
Suggested usage is for LLMs to create tickets (to keep metadata integrity) while humans view and modify the markdown.

## Client Setup

Install MCP support before configuring a server:

```bash
pipx install 'bees-md[serve]'
```

For tools that require a project root, Bees uses the client's first MCP root when the client advertises Roots support and replies within five seconds, even if `repo_root` was supplied. Each successful, non-empty reply replaces the remembered root for that MCP session. On timeout, Bees logs a warning and uses that session's latest successful root, ahead of explicit `repo_root`. The remembered root ends with the session and is never shared with another session, including on a shared HTTP server.

Write tools refuse a nonempty `repo_root` that does not name that same folder, returning `repo_root_mismatch` with `client_root`, the supplied `repo_root`, and a message naming both folders; nothing is written. Omit `repo_root` to write from the client's root, or open the client in the intended folder. Absolute paths that resolve to the same folder, including symlinks, are accepted; a subfolder, parent, relative path, `file://` string or a different root listed after the first is refused. Empty `repo_root` counts as omitted. This applies to queens too; they still reach other scopes by naming the hive. Read tools keep using the client root even when `repo_root` differs.

If a timeout occurs before the session has supplied any root, Bees falls back to explicit `repo_root`; without it, the tool returns an error asking for `repo_root` without writing anything. The error distinguishes this timeout from no advertised Roots support, an empty roots list, or a roots request error. A late reply is discarded and cannot update the remembered root; the session stays usable (the MCP SDK may log an unknown-request-ID error).

Clients without Roots support, including raw HTTP clients initialized with `capabilities: {}`, must pass `repo_root`. Bees uses it directly without requesting roots. See [Repository Root Resolution Strategy](architecture/mcp_server.md#repository-root-resolution-strategy) for fallback details and the `colonize_hive` exception.

### Claude Code

For a server available in all your projects, register stdio at user scope:

```bash
claude mcp add --transport stdio --scope user bees -- bees serve --stdio
```

For shared project configuration, run this in the project root instead. Claude Code writes `.mcp.json`:

```bash
claude mcp add --transport stdio --scope project bees -- bees serve --stdio
```

To use HTTP, start Bees in a terminal and leave it running while clients use it:

```bash
bees serve --http --host 127.0.0.1 --port 8000
```

Register that endpoint in another terminal:

```bash
claude mcp add --transport http --scope user bees http://127.0.0.1:8000/mcp
```

Choose `--scope project` instead of `--scope user` for project-scoped HTTP registration. Check connections with `claude mcp list`. When switching transports for the same name, remove its existing registration first, using the scope where it was registered:

```bash
claude mcp remove bees --scope user
```

These scopes and commands follow the [Claude Code MCP reference](https://code.claude.com/docs/en/mcp).

### OpenCode

In OpenCode v2, add a server under `mcp.servers` in your project's `opencode.jsonc`, or in `~/.config/opencode/opencode.jsonc` for all projects. Merge the entry with existing configuration. For stdio:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servers": {
      "bees": {
        "type": "local",
        "command": ["bees", "serve", "--stdio"]
      }
    }
  }
}
```

For HTTP, start Bees with the HTTP command above and use this server entry instead:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servers": {
      "bees": {
        "type": "remote",
        "url": "http://127.0.0.1:8000/mcp",
        "oauth": false
      }
    }
  }
}
```

Bees does not configure HTTP authentication, so the example disables OAuth and binds the server to loopback. Check the connection with `opencode mcp list`. See OpenCode's [MCP configuration](https://opencode.ai/docs/mcp-servers/) and [configuration locations](https://opencode.ai/docs/config/) for the client schema.

### CLI Hooks

For Claude Code CLI use, install the Bees reference hooks:

```bash
bees setup claude cli
```

This adds `bees sting` to `SessionStart` and `PreCompact` in user settings. Use `--project` to install into the current project's `.claude/settings.local.json` instead. Remove the hooks from the same scope in which you installed them:

```bash
bees setup claude cli --remove
bees setup claude cli --project --remove
```

## Upgrades and Server Recovery

Stop running Bees servers before reinstalling, then restart them afterward. For a pipx installation, use a clean reinstall when upgrading:

```bash
pipx uninstall bees-md
pipx install 'bees-md[serve]'
```

An in-place upgrade can leave `fastmcp` incompletely installed. If `bees serve` reports missing, incomplete or incompatible MCP dependencies, follow its clean-reinstall instructions. For a pip installation, use the Python interpreter from that installation's environment; for example, when it is `python3`:

```bash
python3 -m pip uninstall -y bees-md fastmcp fastmcp-slim mcp
python3 -m pip install 'bees-md[serve]'
```

Removing the related MCP distributions clears incomplete files before reinstalling the serve extra.

## Uninstall

Stop any HTTP server you started, remove the CLI hooks from the scopes where they were installed, and remove each client registration. For a user-scoped Claude Code registration:

```bash
bees setup claude cli --remove
claude mcp remove bees --scope user
```

Use `--project` for project hooks and `--scope project` for a project MCP registration. For OpenCode, remove the `bees` entry from the same configuration file where you added it. Then remove the package:

```bash
pipx uninstall bees-md
```

For a pip installation, uninstall `bees-md` with that environment's Python interpreter instead. Package removal leaves your ticket directories and Bees configuration in place.

## Hives

Bees supports grouping tickets into hives which are simply folders where a group of related tickets are stored.
Each ticket is stored in its own directory within the hive, with child tickets nested as subdirectories.

When you create new tickets you should tell the LLM which Hive to create them in.
Modifying or deleting tickets does not require you to specify the Hive.

A hive can live inside another hive's folder, for example a Plans hive at `Ideas/Plans` inside an Ideas hive. Bees treats the inner folder as a separate hive: listing, querying and sanitizing the outer hive never read or change the inner hive's tickets. Keep the inner hive outside any ticket folder: bees will not delete, move or archive a ticket whose folder holds a hive, and reports an error naming that hive instead (an undertaker run then archives nothing). Sanitize never moves a misplaced ticket whose folder holds a hive, or onto a folder that holds one, and reports `cross_hive_move_blocked` instead. Renaming the outer hive also fails, with `nested_hive`, when that would move its folder; rename it with `--no-rename-folder` to keep the folder where it is.

A ticket's folder can also hold tickets that are not part of the hive, such as a test fixture with its own `tickets/` folder. Sanitize leaves those alone and reports one `foreign_ticket_subtree` warning for each folder it skipped. (A fixture with its own `.hive/` folder is a separate hive, as above, and gets no warning.) A ticket of your hive misplaced under a plain subfolder of an unrelated ticket is moved home if its parent lists it as a child; otherwise it is skipped like a fixture and not moved, so move it by hand. A reference to a ticket found only in such a folder is reported as dangling, never cleared.

> [!TIP]
> Its a good idea to disallow your LLM agents from reading or writing to your hive directories. Otherwise, LLMs may route around bees and potentially write malformed tickets.



## Ticket Hierarchy

Tickets can have any levels of descendants. The default is one top level ticket type which is always called a
`bee`.
Tell your LLM if you want to set up more levels of hierarchy. They can be per repo or global for all repos.

## Directory Structure

The hierarchy is expressed on disk in the hive folder:

```
hive_root/
  b.amx/
    b.amx.md
    t1.amx.12/
      t1.amx.12.md
      t2.amx.12.49/
        t2.amx.12.49.md
```

- Each ticket is a directory containing its `.md` ticket file.
- Directory name matches ticket ID
- Child tickets are subdirectories of their parent
- Bees (top-level tickets) are directories at hive root (e.g b.amx)

## Index

Each Hive can have an `index.md` file which a human can use to navigate and view that Hive's tickets. Generate it on demand via `bees generate-index` or the MCP `generate_index` tool. If you have an undertaker schedule configured in HTTP mode, the index is regenerated automatically after each archival run.

## Dependencies

Tickets can depend on other tickets of the same type only (Bees depend on Bees, t1 on t1, t2 on t2, etc.).
Dependencies work across any hive.

MCP `create_ticket` and `update_ticket` accept `up_dependencies` or `up_deps` for blockers, and `down_dependencies` or `down_deps` for dependents. The long names match the fields returned by `show_ticket` and query reports. Choose one spelling per field: sending both spellings returns an error before anything is written, even when the values are equal, empty lists or null. Different fields may use different spellings in the same call.

On an update, either spelling replaces the whole dependency list; `[]` or `null` clears it, and omission keeps it unchanged. Dependency updates require a single ticket ID, since batch updates do not support dependency fields. CLI flags remain `--up-deps` and `--down-deps`.

## Tags

Tickets support a `tags` field — a list of string tags for categorizing and filtering work. Tags can be set on creation, replaced entirely, or updated incrementally by adding and removing individual values.

## Priority

Tickets can carry an optional integer `priority`. It may be zero or negative, and a ticket without one simply has no priority. Set it on creation with `--priority N`, change it later with `update-ticket --priority N`, and clear it with `--priority null`. Leaving `--priority` out of an update keeps the current value. Anything that is not an integer or `null` (such as `1.5`, `true`, or `abc`) is rejected with an `invalid_priority` error and nothing is written. Pass a negative value as `--priority -3` or `--priority=-3`. `show-ticket` always returns `priority`, `null` when none is set.

```bash
bees create-ticket --ticket-type bee --title "Urgent fix" --hive backend --priority 1
bees update-ticket --ids b.amx --priority -3
bees update-ticket --ids b.amx b.x4f --priority 2    # several IDs at once
bees update-ticket --ids b.amx --priority null       # clear it
```

The MCP `create_ticket` and `update_ticket` tools take `priority` the same way: an integer, or `null` (also accepted as the text `null`).

**Mixed versions.** Bees 0.8.4 and earlier do not know the field: they drop `priority` whenever they rewrite a ticket (for example on an update or a status change), and their linter reports it as `disallowed_field`. They also cannot run a saved named query that uses priority terms. If some machines or agents on a shared hive run an older bees, upgrade them all before relying on priority.

## Ticket Status

Any string is valid as a status.

You can lock down allowed values per-hive or per-scope with `status_values` in `~/.bees/config.json`. When configured, updates with invalid statuses are rejected. See [Configuration](#configuration).

## CLI JSON List Options

For CLI `update-ticket` and MCP `update_ticket`, each ticket's tag updates apply `tags` full replacement first (single mode only), then `remove_tags` (`--remove-tags`), then `add_tags` (`--add-tags`). A tag in both incremental lists ends up present, whether or not it was present before. The order is the same for single and batch updates and does not depend on CLI flag order.

Pass a JSON array of strings or `null` to `create-ticket --tags/--children/--up-deps/--down-deps`, `update-ticket --tags/--add-tags/--remove-tags/--up-deps/--down-deps`, and `colonize-hive --status-values/--allowed-resolvers`. A different JSON shape, including an array with a non-string item, returns exit 1 with a JSON `invalid_argument` error on stdout and message "<option> must be a list of strings or null" (including the option's `--` prefix). Nothing is written to stderr, and tickets, hives and config are unchanged. Malformed JSON returns exit 2 with `status: error`, `error_type: usage_error` and a message naming the option, on stdout with empty stderr.

Other CLI argument errors, including unknown flags or subcommands, missing required arguments, invalid choices and mutually exclusive options, use the same `usage_error` JSON format and exit 2. Invoking `bees` without a subcommand also returns this error ("a subcommand is required"). Outside `serve`, passing both `--config` and `--test-config` returns this error with message "Error: --config and --test-config are mutually exclusive.". For `serve`, that config conflict retains its stderr message and exit 1; omitting both transport flags prints usage and exits 2.

Flags must be spelled in full; prefixes return a JSON `usage_error` on stdout, exit 2 and write nothing.
Each flag may be given at most once per command, except `-h`/`--help` and `-V`/`--version`; a repeat, as `--flag value` or `--flag=value`, returns a JSON `usage_error` on stdout naming the flag, exit 2, and reads or writes nothing (give several IDs as one `--ids A B`).

`--add-tags null` and `--remove-tags null` leave tags alone. `create-ticket --children` accepts only `null` or `[]`; a non-empty list returns exit 1 with `error_type: invalid_children` before anything is written. Create children separately with `--parent` set to the existing parent's ID. MCP `create_ticket(children=...)` follows the same rule.

## Reference Materials

Each bee ticket has an optional `reference_materials` field — a list of dicts, each with a `value` key and an optional `resolver` key. A common use case is storing a list of file paths or external identifiers relevant to the ticket. The `--reference-materials` argument on `create-ticket` and `update-ticket` must be `null` or a JSON array of dicts; any other value is rejected at the CLI with exit 1 and an error response.

### Reference Material Resolvers

Three built-in resolvers are available immediately after installation: `file-path` (validates file paths, used when no resolver is specified), `github` (fetches GitHub issue/PR data), and `bees` (returns a Bee ticket ID as-is). Custom resolvers can also be configured to resolve `reference_materials` values at read time. Tell your LLM to set up a custom resolver using `bees set-resolver` or by updating the configuration. See [Configuration](#configuration) and [Custom Resolvers](custom-resolvers.md).

The hive's `allowed_resolvers` applies on create/update and read. On `show-ticket`, an excluded resolver is not called: its entry gets an error in `resolved`, other entries still resolve, and the call succeeds. This also covers entries stored before an allowlist change or brought in by clone, `move-bee` or hand edits.

## Undertaker

The undertaker archives completed bee tickets by moving them out of the active hive into a `/cemetery` directory, where they are excluded from normal operations and queries. Given an unresolved archived ID, `show-ticket`, `update-ticket`, `delete-ticket`, `append-ticket-body`, `edit-ticket-body`, `move-bee` and `clone` (and their MCP tools) can report its hive and file path so you can open the file directly. You can run the undertaker manually by telling your LLM to run it on a hive with a query that matches the tickets to archive.

When running bees as an HTTP server, the undertaker can also be scheduled to run automatically. Tell your LLM to configure an undertaker schedule on a hive with an interval and a query. See [Configuration](#configuration).

## Named Queries

Queries can be saved by name and reused across sessions. Tell your LLM to create a named query with a name and a YAML query pipeline. Once registered, you can ask your LLM to run it by name. To limit a query to certain hives, put a `hive=` or `hive~` term in it. Terms in one stage AND together, so two different `id=` terms never match; use `id~` alternation to select several known tickets.

## Configuration

Bees commands manage much of the configuration, such as registering, renaming and abandoning hives, tiers, status values, resolvers and named queries. Some settings are set only by editing the config file, such as a scope's pattern, queen repos, `undertaker_schedule`, `delete_with_dependencies`, `auto_fix_dangling_refs` and `mermaid_charts`. The following is for reference if you want to inspect or edit it yourself.

Bees uses a single global config file at `~/.bees/config.json`, auto-created when you create your first hive.

If the file is not valid JSON or cannot be read, bees commands fail with a `config_load_error` that names the file and the problem, and bees never overwrites it. Fix the file and the next command works; a running server needs no restart.

Concurrent config commands using the current transaction protocol behave as if run one at a time. Changes to different scopes or keys survive; for the same key, the later commit wins. Bees retries against fresh state when another command commits first. If contention exhausts the 50-attempt budget, the command returns `config_conflict` without committing its change; retry it. Config writes require hard-link support on the selected filesystem; otherwise they fail with `config_hard_links_unsupported`.

If a config write fails before committing, for example because its revision directory is read-only or the disk is full, the command returns `config_error` with the selected config file in `path` and `Cannot write <config path>: <OS error>` in `message`. The CLI prints this JSON on stdout, exits 1 and leaves stderr empty; MCP returns the same dict as a normal tool result. The attempted config change is not committed. Earlier filesystem effects, such as a `colonize-hive` marker, can remain. Correct the reported write problem before retrying.

A successful change may include a `warnings` list saying publication to `config.json` is unconfirmed. The change is committed in `<config>.revisions/`, and current bees readers see it and help repair publication. Older bees can read stale data and discard those changes even when run afterward; allow a current reader to repair publication before using older tools. The concurrency guarantee requires every process sharing the config to use the protocol. Older versions and hand edits racing with commands can still overwrite changes.

Bees adds an internal `config_revision` stamp and retains revision files beside the config. Keep the revision directory and its filenames intact; old payloads become small tombstones, leaving one small file per committed change. To restore a backup as a new config, remove its top-level `config_revision` first. Otherwise an unchanged stamped backup is treated as an older publication and newer commits take precedence. A hand edit with no stamp or a mismatched content hash is adopted as a new full-file state. See [Atomic Write Strategy](architecture/configuration.md#atomic-write-strategy) for the protocol and limits.

### Scopes

Scopes map repository paths to settings and hives. Bees uses the most specific matching scope for repo settings.

`bees colonize-hive` targets the exact repo path by default. To share a hive across worktrees or related repos, pass a wildcard pattern with `--scope`. Either way, bees reuses an existing key for the same scope, keeping its spelling. For a new key, the default stores the bare path (`/projects/myrepo`) and an explicit `--scope` stores the canonical form (`/projects/myrepo/` for an exact path).

**Keep only one key per scope.** If the config contains both `/projects/myrepo` and `/projects/myrepo/`, reads and writes that use scopes fail with `config_load_error`, even from another repo. The “Invalid config” message identifies the source, both keys and their shared canonical scope. `update-config` fails the same way and does not merge them. To fix the config by hand:

1. Back up the file the error names, usually `~/.bees/config.json`.
2. Choose the key to keep. Either spelling works. The bare path (`/projects/myrepo`) matches what `colonize-hive` creates by default.
3. Move the other block's contents into the kept block:
   - `hives`: copy each hive entry. If both blocks register the same hive name, keep one entry.
   - `child_tiers` and `status_values`: copy any setting the kept block lacks. If both blocks set it differently, keep the value you want.
   - `queries`: copy each named query. If both blocks define the same name, keep one.
4. Delete the other key and its block, then save the file. Leave `config_revision` and the revision directory as they are. Bees adopts the edited file as the new config.
5. Run `bees list-hives` from the repo to check. The next command loads the fixed file, and a running server needs no restart.

If the message names "the supplied test config" (its `path` is `<test-config>`), make the same fix in the JSON or file you passed to `--test-config`.

An exact scope and a recursive scope can coexist. In this example, `myrepo` uses its own settings and sees hives from both scopes.

```json
{
  "scopes": {
    "/Users/username/projects/myrepo": { ... },
    "/Users/username/projects/**": { ... }
  }
}
```

If no scope matches a non-queen directory, `list_hives` returns an empty list. When another scope has hives, the message names the directory and says no scope matches it. When the registry is empty, the message is "No hives configured". Commands that look up a hive by name usually return `hive_not_found`. Run bees from a matched directory or register a scope for the current one. Successful `show_ticket` reads with valid-format IDs and freeform/named queries also include this explanation as an optional top-level `message` when their searched hive collection is empty.

Hive paths are absolute. Worktrees that share a wildcard scope write tickets to the same hive directory, usually in the main checkout. To keep tickets on each worktree’s branch, give each worktree its own hive.

1. From the worktree, register a hive inside it (for example, `<worktree>/.bees/bugs`) with `--scope "<worktree>/**"` to include its subdirectories. If the main checkout already registers that hive name under `<repo>/**`, a worktree inside `<repo>` gets `cross_scope_hive_conflict`. Keep worktrees outside that scope or give the main checkout an exact scope.
2. Run `abandon_hive` from the worktree before removing it. If the worktree is already gone, run `bees abandon-hive --hive bugs --scope "<worktree>/**"` from any directory. For `abandon-hive --scope` (MCP `abandon_hive` with `scope`), copy the stored key exactly, including any trailing slash. Read it from the config file if the scope is no longer visible to `list_hives`. [Queen repos](#queen-repos) can list hives across all scopes.

Bees removes an empty scope when you abandon its last hive. If the scope still holds a named query, tiers or status values, it stays in the config until you remove it by hand.

### Scope Specificity

Scope patterns have three canonical forms:

- **Exact path** (e.g. `/projects/myrepo/`) matches only that directory. The bare path `/projects/myrepo` means the same thing.
- **`/*`** (e.g. `/projects/*`): matches any immediate child directory of the prefix — exactly one level deeper.
- **`/**`** (e.g. `/projects/**`): matches the prefix directory itself and any descendant directory at any depth.

Deeper paths are more specific. At the same depth, an exact path outranks `/*`, which outranks `/**`.

`list_hives` includes hives from all matching scopes and shows the owning scope’s stored key in each hive’s `scope` field. If two distinct scopes matching your repo contain the same normalized hive name, `list_hives` returns `config_conflict`. This can happen even when one scope is more specific.

To register a hive under a shared scope instead of the default exact-path scope, pass `--scope <pattern>` to `bees colonize-hive` (or `scope` to the `colonize_hive` MCP tool):

```
bees colonize-hive --name Shared --path /projects/shared/tickets --scope "/projects/**"
```

Any repo matching `/projects/**` can see the shared hive, including a repo with its own exact scope.

**Worked example**: After the call above, `~/.bees/config.json` contains:

```json
{
  "scopes": {
    "/projects/**": {
      "hives": {
        "shared": {
          "path": "/projects/shared/tickets",
          "display_name": "Shared",
          "created_at": "2026-03-06T10:00:00.000000"
        }
      }
    }
  }
}
```

From `/projects/myrepo`, `bees list-hives` returns the shared hive with its stored scope key.

```json
{
  "status": "success",
  "hives": [
    {
      "display_name": "Shared",
      "normalized_name": "shared",
      "path": "/projects/shared/tickets",
      "scope": "/projects/**"
    }
  ]
}
```

### Queen Repos

A **queen repo** can list and read tickets from every hive in `~/.bees/config.json`, and, with `write: true`, write to those hives across scopes.
This is useful for dashboard, reporting, or orchestration repos that need a global view across all projects.

Queen repos are registered manually in `~/.bees/config.json` via the `queen_repos` key. **LLMs cannot register a queen repo through bees tools** — you must edit the config file yourself.
Add an entry under `queen_repos` at the top level:

```json
{
  "queen_repos": [
    { "path": "/Users/dev/projects/my-dashboard" },
    { "path": "/Users/dev/projects/orchestrator", "write": true }
  ],
  "scopes": { ... }
}
```

- **`path`** (required): Absolute path to the repo root that receives elevated access.
- **`write`** (optional, default `false`): When `false`, the queen repo has read-only access across all hives. Write operations (`create_ticket`, `update_ticket`, `delete_ticket`, hive management, etc.) return a `permission_denied` error. Set to `true` to grant full write access.

Once configured, a queen repo calling `list_hives` receives hives from all scopes (each entry includes a `scope` field). `show_ticket`, `execute_freeform_query` and `execute_named_query` search across all hives. The queen needs no scope or hives of its own for these reads.

With `write: true`, both CLI and MCP calls can target other scopes' hives:

| Target | Write operations |
|---|---|
| Ticket ID | `update_ticket`, `append_ticket_body`, `edit_ticket_body`, `delete_ticket`, and `clone_bee` without a destination |
| Named hive | `create_ticket`; `update_ticket`, `append_ticket_body`, `edit_ticket_body`, and `delete_ticket` with `hive` |
| Destination hive | `move_bee` and `clone_bee` with `hive` |
| Hive-level settings | `set_types` and `set_status_values` with `scope="hive"` |
| Hive management | `rename_hive`, `abandon_hive`, `sanitize_hive`, `undertaker`, and `generate_index` for a named hive |

By-ID writes check the queen's own hives first and search other scopes only for IDs not found locally. Missing or unreadable foreign hives are skipped with a warning; tickets available only there count as not found (`not_found` in batch results).

Writes use the owning scope's settings, including tiers and allowed status values, and the hives it inherits from less-specific scopes. Parent and dependency links resolve within that view. Move and clone use the destination hive's view for the whole operation; sources must be visible there, and the existing same-scope and compatibility checks still apply.

A hive name visible in the queen's own matching scopes always means its own hive, even when other scopes register that name. An explicit local hive never falls back to a foreign hive to find a ticket. For a target outside that local view, a hive name registered in several scopes, or a ticket ID found in several scopes, returns `config_conflict` naming the scopes. Run the CLI from the owning project, or select that project as the MCP root (`repo_root` for clients without Roots). For ticket operations, you can instead omit `hive` and use a unique ticket ID. Operations that require a hive name need the owning project's root to disambiguate.

If a wildcard owning scope would inherit different hives depending on the concrete project root, bees returns `config_conflict` describing the root-dependent view. Run from, or supply the root of, the concrete owning project.

Batch update and delete calls without `hive` group IDs by owning scope. Routing ambiguity is checked before any writes. In a multi-scope batch, completed groups stand if another group fails; that group's IDs and error reasons appear under `failed`. Missing IDs go to `not_found` in these by-ID batches. With an explicit `hive`, batch update puts missing IDs in `failed` with reason `Ticket does not exist: <id>`; batch delete uses `not_found` with or without `hive`. Inspect both lists even when `status` is `success`.

`colonize_hive`, repo/scope-level settings, and named-query writes keep their existing targeting rules. Read-only queens still receive `permission_denied` for writes; non-queen callers keep their normal scoped access.

Paths that don't exist on disk are silently ignored. Entries with invalid structure produce an `invalid_config` error at tool-call time.

### Hives

Each scope contains a `hives` map — the ticket folders registered for that repo.

```json
{
  "scopes": {
    "/Users/username/projects/myrepo": {
      "hives": {
        "features": {
          "path": "/Users/username/projects/myrepo/tickets/features",
          "display_name": "Features",
          "created_at": "2026-02-03T04:15:00.000000"
        },
        "bugs": {
          "path": "/Users/username/projects/myrepo/tickets/bugs",
          "display_name": "Bugs",
          "created_at": "2026-02-03T04:15:00.000000"
        }
      }
    }
  }
}
```

### Ticket Hierarchy (child_tiers)

By default only top-level tickets (bees) exist. You can configure child tiers to add hierarchy — e.g. `Bee → Epic → Task`.

`child_tiers` can be set at three levels. For a given hive, the first defined level wins:

1. **Hive-level** — applies only to that hive
2. **Scope-level** — default for all hives in the scope
3. **Global-level** (top-level in config.json) — default for all scopes

If `child_tiers` is absent at a level, resolution falls through to the next. An empty `{}` stops the chain (bees-only for that hive).

Use `bees set-types` (or the `set_types` MCP tool) to modify `child_tiers` at any level without manually editing `~/.bees/config.json`.

Say you have a repo with three hives: a **bugs** hive where simple bug reports don't need hierarchy, a **features** hive where each bug is grouped under an Epic, and a **refactor** hive where Epics are broken into Tasks. Each hive gets its own `child_tiers` config, overriding the global default (bees-only):

- **bugs** — bees only (explicit `{}` stops fallthrough)
- **features** — bees + epics
- **refactor** — bees + epics + tasks

```json
{
  "scopes": {
    "/Users/username/projects/myrepo": {
      "hives": {
        "bugs": {
          "path": "...",
          "child_tiers": {}
        },
        "features": {
          "path": "...",
          "child_tiers": {
            "t1": ["Epic", "Epics"]
          }
        },
        "refactor": {
          "path": "...",
          "child_tiers": {
            "t1": ["Epic", "Epics"],
            "t2": ["Task", "Tasks"]
          }
        }
      }
    }
  },
  "child_tiers": {}
}
```

### Status Values

When the hive has `status_values` configured (including inherited values),
`create-ticket` requires `--status` with one of those values. If it is omitted,
the `status_required` error names `--status` and lists the allowed values.

Lock down allowed status values per-scope or per-hive:

```json
{
  "scopes": {
    "/path/to/repo": {
      "status_values": ["pupa", "larva", "worker", "finished"]
    }
  }
}
```

Set allowed values at global, repo scope, or hive level:

```bash
bees set-status-values --scope=global --status-values '["pupa","larva","worker","finished"]'
bees set-status-values --scope=repo_scope --status-values '["todo","in_progress","done"]'
bees set-status-values --scope=hive --hive backend --status-values '["open","closed"]'
bees set-status-values --scope=global --unset
```

View raw status_values at all configuration levels:

```bash
bees get-status-values
```

### Reference Material Resolvers

Resolvers are registered globally by name and referenced per-entry in `reference_materials`, subject to the hive's `allowed_resolvers` on write and read. An absent or null allowlist allows all resolvers; `[]` denies all, including built-ins. A missing `resolver` key, `default` and `file-path` count as one name for these checks. Use `bees set-resolver` to register a resolver script:

```
bees set-resolver --name my_resolver --path /path/to/resolve.sh --timeout 5
```

To use a named resolver, set the `resolver` key on a `reference_materials` entry when creating or updating a ticket:

```json
{"value": "some-identifier", "resolver": "my_resolver"}
```

See [Custom Resolvers](custom-resolvers.md) for the complete resolver interface.

### Undertaker Schedule

HTTP mode supports scheduled auto-archival. Add an `undertaker_schedule` block to any hive:

```json
{
  "scopes": {
    "/path/to/repo": {
      "hives": {
        "backend": {
          "path": "...",
          "undertaker_schedule": {
            "interval_seconds": 3600,
            "query_yaml": "{stages: [[status=finished]]}"
          }
        }
      }
    }
  }
}
```

The scheduler starts automatically when `bees serve --http` starts, for the hives in the scopes that match the directory the server is started from. `bees serve --stdio` does not run it. If `~/.bees/config.json` cannot be loaded when a run is due (not valid JSON, unreadable, or an invalid setting), that run is skipped with an error in the log, and the schedule resumes at the next interval once the file is fixed. Use `query_name` instead of `query_yaml` to reference a named query.

### delete_with_dependencies

Boolean flag (default `false`) that controls dependency cleanup when tickets are deleted. When `true`, deleting a ticket automatically removes its ID from any surviving tickets' `up_dependencies` and `down_dependencies` fields before deletion. When `false` (default), dangling references are left in place and can be detected by the linter.

This is a **global-only** setting — it cannot be set at scope or hive level.

```json
{
  "delete_with_dependencies": true
}
```

### auto_fix_dangling_refs

Boolean flag (default `false`) that controls whether `sanitize-hive` automatically removes dangling dependency links. When `true`, `sanitize-hive` removes non-existent IDs from `up_dependencies` and `down_dependencies` and records each fix in the response. When `false` (default), dangling dependency links are only reported. The option never clears a child's parent: a dangling parent produces the same error with either setting, and the child is not moved.

References to IDs found only in a foreign subtree or known to have an unloadable file in a scanned in-scope hive are reported and preserved with either setting. An unloadable file does not prevent removal of unrelated genuinely absent dependency IDs.

This is a **global-only** setting — it cannot be set at scope or hive level.

Each fix is recorded in `fixes_applied` in the `sanitize-hive` response:
- `remove_dangling_dependency`: A non-existent ID was removed from `up_dependencies` or `down_dependencies`

`fixes_applied` lists only fixes written to disk. If a ticket file can't be written, its fixes are reported in `errors_remaining` as `fix_not_applied` instead.

```json
{
  "auto_fix_dangling_refs": true,
  "scopes": { ... }
}
```

## Ticket ID Format

All tickets use type-prefixed format: `{type_prefix}.{shortID}`

**Format by tier:**
- Bee (t0): `b.XXX` (3-char) — Examples: `b.amx`, `b.x4f`
- t1: `t1.XXX.XX` — Example: `t1.amx.12`
- t2: `t2.XXX.XX.XX` — Example: `t2.amx.12.49`
- Tier N: segments separated by periods, 2 chars per child tier

**Character set:** Modified Crockford Base32 — 34 lowercase characters: `1–9, a–k, m–z` (excludes `0`, `O`, `I`, `l`, and all uppercase)

Child IDs embed the parent's short ID as a prefix (hierarchical): bee `b.amx` → T1 `t1.amx.12` → T2 `t2.amx.12.49`.

## Capacity Limits

- **Maximum bees**: 39,304 across all hives. When exhausted, attempting to create a new bee returns the error "Too many bees."
- **Maximum children per parent**: 1,156 per parent ticket. When exhausted, ticket creation fails with an error identifying the parent at capacity.


## Ticket Operations

```bash
bees create-ticket --ticket-type bee --title "Bug fix" --hive backend
bees create-ticket --ticket-type bee --title "Long writeup" --hive backend --body "stub - see appended chunks"
bees create-ticket --ticket-type bee --title "From file" --hive backend --body-file ./writeup.md
bees show-ticket --ids b.amx t1.amx.12
bees show-ticket --ids b.amx --match "BEGIN.*?END"
bees update-ticket --ids b.amx --status worker --tags '["urgent"]'
bees update-ticket --ids b.amx --add-tags '["reviewed"]' --remove-tags '["urgent"]'
bees update-ticket --ids b.amx b.x4f --status worker
bees update-ticket --ids b.amx --body-file -    # read new body containing non-whitespace text from stdin
bees append-ticket-body --ticket-id b.amx --chunk "more body text up to 10000 characters"
bees append-ticket-body --ticket-id b.amx --chunk-file ./next-chunk.md
bees append-ticket-body --ticket-id b.amx --line --chunk "- progress recorded"
bees delete-ticket --ids b.amx
bees get-types
bees set-types --scope global --child-tiers '{"t1":["Epic","Epics"]}'
bees set-types --scope repo_scope --child-tiers '{"t1":["Task","Tasks"]}'
bees set-types --scope hive --hive backend --child-tiers '{}'
bees set-types --scope global --unset
bees get-status-values
bees set-status-values --scope=global --status-values '["pupa","worker","finished"]'
bees set-status-values --scope=hive --hive features --status-values '["pupa","worker"]'
bees set-status-values --scope=global --unset
```

`show-ticket` and `delete-ticket` accept multiple IDs. `update-ticket` accepts multiple IDs when using `--status`, `--priority`, `--add-tags`, or `--remove-tags` (batch updates do not support `--title`, `--body`, or `--reference-materials`).

`create-ticket --body` and `update-ticket --body` cap the inline body at 10000 characters; oversized values are rejected up front. To write a longer body, create or update the ticket with a short stub body and then call `append-ticket-body` repeatedly with chunks of up to 10000 characters each. By default, chunks are concatenated to the end of the body in call order with no separator. Whitespace in bodies and chunks is kept as given, leading whitespace and trailing newlines included.

Use `--line` to append whole lines with either `--chunk` or `--chunk-file` (including stdin). If the body is nonempty and does not end with a newline, one newline is added before the chunk; nothing else is added or changed. An empty body gets the chunk as is. No blank lines or trailing newline are added. For example, successive line-mode chunks `- a` and `- b` after `x` produce `x`, `- a`, and `- b` on separate lines, with no final newline. To continue a line from an earlier chunk, append without `--line`. An empty chunk from either source is a success no-op in either mode, leaving the existing live ticket's bytes and modification time unchanged. Archived and missing targets still return `ticket_not_found`, with `archive_hints` for archive matches.

To place text before later text, read the text to insert after with `show-ticket`, optionally using `--match`, then use `edit-ticket-body` to replace that text with itself followed by the new lines. This also places progress before later text such as a `## Retrospective notes` heading; append always writes at the end.

`--body`/`--body-file` and `--chunk`/`--chunk-file` are mutually exclusive; the file flags read content from the named path (or stdin when the path is `-`). The 10000-character cap applies only to the inline `--body` and `--chunk` flags; `--body-file` and `--chunk-file` have no size limit.

`update-ticket --body-file` rejects empty or whitespace-only content from a file or stdin (`-` or `/dev/stdin`). It returns `status: error`, `error_type: invalid_argument` and exit 1, leaving every target file byte-identical in single or batch mode, including any accompanying field changes. To clear a body explicitly in single mode, pass `--body ""`. Inline `--body " "` remains accepted; file bodies containing text keep their leading and trailing whitespace.

The two kinds of flag treat escape sequences differently. The inline `--body` and `--chunk` flags turn a literal `\n` or `\t` (a backslash followed by `n` or `t`) into a real newline or tab. Content from `--body-file` and `--chunk-file` is stored as written, with no escape processing, so a `\n` in the file stays a backslash followed by `n`. Use the file flags for content that must keep literal escape sequences, such as code examples.

The MCP tools expose equivalent `body_file` and `chunk_file` parameters with the same semantics: `create_ticket` and `update_ticket` accept `body_file` as an alternative to `body`, and `append_ticket_body` accepts `chunk_file` as an alternative to `chunk`. In both cases the parameters are mutually exclusive. MCP `append_ticket_body` also accepts `line: true` for the same whole-line behavior with either source; omit `line` or set it to false to continue a line from an earlier chunk. The 10000-character cap applies only to the inline `body` and `chunk` parameters; `body_file` and `chunk_file` have no size limit. Escape sequences work as on the CLI: inline `body` and `chunk` expand a literal `\n` or `\t`, while `body_file` and `chunk_file` content is stored as written. The one difference from the CLI is that stdin (`"-"`) is not supported in the MCP context — content that would otherwise come from stdin must be passed inline, or written to a file first if it holds literal escape sequences.

MCP `update_ticket` likewise rejects `body: null` or an empty or whitespace-only `body_file` with `status: error`, `error_type: invalid_argument` and no writes in single or batch mode; use inline `body=""` with a single ID string to clear explicitly. Omitted `body` leaves it unchanged; inline `body=" "` remains accepted and file bodies containing text keep their surrounding whitespace. Empty-file creation and empty append behavior are unchanged.

### Read matching body text

`show-ticket` always returns the body (or `matches`). For one ticket's fields without its body, use `execute-freeform-query` with an `id=` stage and `report` (MCP `execute_freeform_query` takes the same YAML in `query_yaml`):

```bash
bees execute-freeform-query --query-yaml '{stages: [[id=b.amx]], report: [ticket_status, tags]}'
```

Use `show-ticket --match "BEGIN.*?END"` or MCP `show_ticket` with `match="BEGIN.*?END"` to extract text from each requested body. The CLI takes one regex value. Omitting it (or passing MCP `match: null`) returns the full body.

Patterns use Python regular expressions with MULTILINE and DOTALL enabled: `.` crosses newlines and `^`/`$` anchor at line starts and ends. Inline flags can override these defaults. For example, `bees show-ticket --ids b.amx --match "(?-s:^#+ .*$)"` turns DOTALL off in that group and returns one match per heading line. Python rejects the global `(?-s)` form; use a scoped group `(?-s:...)` instead. Bodies are plain text; no headings, sections or markup are interpreted.

To return text from a caller-chosen line up to the next line starting with caller-chosen text, or the body's end, use a lazy match and lookahead:

```bash
bees show-ticket --ids b.amx --match "^## Progress.*?(?=^## |\Z)"
```

Here `.*?` matches lazily and `(?=^## |\Z)` stops before the next line starting with `## ` or at body end. The chosen starting text is `## Progress`. MCP `show_ticket` accepts the same pattern in `match`. This is the caller's pattern; bees interprets no headings or sections.

Each returned ticket omits `body` and instead has `matches`: a list of all non-empty, non-overlapping full match texts (group 0), in body order. Capture groups do not change the returned shape. Zero-width matches are skipped. Every other field, including resolved references, is returned as usual, and no ticket is written.

Matching applies independently to each requested ID. A ticket with no non-empty matches is omitted from `tickets` and gets an `errors` entry with `id`, `error_type: invalid_argument`, and a `reason` naming the pattern. Other tickets still return; `not_found` and archive hints work as usual. Per-ticket errors retain `status: success` and CLI exit 0, even if no ticket matches, so inspect `errors`.

An invalid regex, empty pattern or non-string, non-null `match` returns a request-wide structured `status: error`, `error_type: invalid_argument` result (CLI exit 1). MCP returns this as normal tool data rather than a framework validation error; values are not coerced. An empty string is an error, while omitted or null `match` returns the full body.

### Plain-text find-and-replace of exact text

Use `edit-ticket-body` (MCP `edit_ticket_body`) for plain-text find-and-replace in a body. Supply the exact text to find in `old` and its replacement in `new`. Include enough surrounding text in both to make the match unique.

```bash
bees edit-ticket-body --ticket-id b.amx --old "- Pending decision" --new "- Approved decision"
bees edit-ticket-body --ticket-id b.amx --old "obsolete line" --new ""
bees edit-ticket-body --ticket-id b.amx --old "old wording" --new "new wording" --replace-all
bees edit-ticket-body --ticket-id b.amx --old-file old.md --new-file new.md
bees edit-ticket-body --ticket-id b.amx --old "old wording" --new-file -
```

To insert a note under a heading, pass the heading and an existing line as `old`, and the same text followed by the new note as `new`. Multiline matches require actual newlines in the argument or MCP string. Both arguments are literal: a backslash followed by `n` or `t` stays that way, unlike inline `--body`/`--chunk`.

Use `--old-file PATH` instead of `--old`, and `--new-file PATH` instead of `--new`, to read UTF-8 text verbatim, including literal backslashes, quotes, backticks and dollar signs. Each side requires exactly one of its string or file flags; mixing string and file input across sides is allowed. `-` reads stdin, on at most one side. Paths are opened as given, without shell, environment-variable, tilde or glob expansion. Empty or whitespace-only file input, unreadable files and invalid UTF-8 are refused without writing. To delete text, use `--new ''`; an empty replacement file is refused. These file flags are CLI-only; MCP `edit_ticket_body` continues to accept strings.

Read or UTF-8 decode failures for `--body-file` (create/update), `--chunk-file` (append), `--old-file` and `--new-file` (edit) print one JSON object on stdout with `status: error`, `error_type: invalid_argument` and a `message` naming the flag, path (or stdin) and reason. Stderr is empty, the CLI exits 1, and nothing is written. Messages never echo file or stdin contents.

`old` must be nonempty and match exactly once. A missing match or multiple matches returns `status: error`, `error_type: invalid_argument` (CLI exit 1), with the ticket file unchanged. `--replace-all` / `replace_all=true` allows multiple non-overlapping matches; a missing match still fails. Empty `new` explicitly deletes the matched text. Identical `old` and `new` is a success no-op. Each input, including file and stdin input, is capped at 10000 Unicode characters; the existing and resulting bodies may be longer. `--hive` / `hive` optionally selects the hive.

Success includes `updated: [ticket_id]`, `replacements` (the match count), and empty `not_found` and `failed` lists. Supported frontmatter fields retain their values; a rewrite drops unknown keys, as other body writes do. Initial archived-target misses keep `ticket_not_found` and may include location-only `archive_hints`; archived tickets stay read-only. Open the reported files directly.

A detected change or deletion between reading and writing returns `concurrent_modification`, preserving the other writer's file. Read the ticket again and retry with current text. This check is best-effort: the filesystem cannot atomically compare and replace, so keep one writer per ticket to avoid the remaining race between the check and rename.

## Query Operations

```bash
bees execute-freeform-query --query-yaml '{stages: [[type=bee, status=pupa], [children]]}'
bees execute-freeform-query --query-yaml '{stages: [[type=bee, status=pupa]], report: [title, ticket_status]}'
bees add-named-query --query-name open-bees --query-yaml '{stages: [[type=bee, status=open]]}'
bees add-named-query --query-name repo-open-titles --query-yaml '{stages: [[type=bee, status=open]], report: [title]}' --scope repo
bees execute-named-query --query-name open-bees
bees delete-named-query --query-name open-bees
bees list-named-queries
```

Pass `--query-yaml` as one single-quoted argument written in YAML flow style, as above. See [YAML Query Syntax](#yaml-query-syntax).

## Hive Management

```bash
bees colonize-hive --name Backend --path /abs/path [--scope <pattern>] [--child-tiers '{"t1":["Task","Tasks"]}'] [--allowed-resolvers '["guid_resolver","default"]']
bees list-hives
bees abandon-hive --hive backend [--scope <pattern>]
bees rename-hive --old-name old_name --new-name new_name
bees sanitize-hive --hive backend
```

Sanitize reports `parent_id_mismatch` when a child's frontmatter `parent` is missing, null, empty or contradicts the parent encoded in its ID. The message names the ticket, both parents and the correction: manually restore `parent:` to the ID-encoded parent. If the file is already off its ID path, the message names the current and expected paths; restore the location manually too. Sanitize never rewrites the contradictory parent or auto-repairs an already-moved mismatched ticket, and keeps reporting the error on every run until corrected. It skips directory moves and `add_child` backlinks driven by that parent, by a parent on a bee (`bee_has_parent`), or by a wrong-tier parent (`invalid_tier_parent`).

If a ticket file cannot be loaded, sanitize reports `ticket_load_failure` with its path and load error, returns an error (CLI exit 1), and keeps reporting it until you repair the file. Parent and dependency references to known unloadable tickets are kept; directory enforcement skips IDs with an unloadable copy and their descendants, including when another copy is readable. Invalid parent links also block enforcement for descendants. A proposed directory move that would carry a discovered ticket off its existing ID path is refused with `move_target_conflict`, naming the protected file; this includes tickets carried inside an ancestor's directory. Repair the file or unresolved parent placement manually and rerun sanitize.

## Resolver Registry

```bash
bees set-resolver --name my_resolver --path /abs/path/to/script.py [--timeout 10]
bees set-resolver --name my_resolver --unset
bees get-resolvers
```

## Utilities

```bash
bees generate-index [--hive backend]
bees clone --bee-id b.amx
bees clone --bee-id b.amx --hive other-hive
bees clone --bee-id b.amx --hive other-hive --force
bees move-bee --ids b.amx b.x4f --hive backlog
bees move-bee --ids b.amx b.x4f --hive backlog --force
bees undertaker --hive backend --query-yaml '{stages: [[status=finished]]}'
```

`bees generate-index` writes `index.md` only at registered hive roots. With `--hive`, an unresolved name returns `hive_not_found`; without it, the command indexes the caller's matching scopes, returning `no_matching_scope` if none match (including no config file). These unmatched-scope errors name the caller's directory and exit 1; a matched scope with no hives succeeds without writing.

### Move Bee

`bees move-bee --ids <bee-ids> --hive <hive>` moves one or more bee tickets to a different hive within the same scope. Bee IDs are preserved — only the directory location changes.

Cross-hive moves check that the source tree's status values and tier types are compatible with the destination hive's configuration. If incompatibilities are found, the move is rejected with a `compatibility_error` and no bees are moved. Pass `--force` to skip the compatibility check and move regardless.

### Clone

`bees clone --bee-id <bee-id>` creates a deep copy of a bee and its full child-tier subtree, assigning fresh IDs, GUIDs, and timestamps. Internal cross-references are remapped to the new IDs; external references are preserved.

By default the clone lands in the source bee's own hive. Use `--hive <hive-name>` to clone into a different hive — source and destination must be in the same scope. Before writing, bees checks that the source tree's status values and tier types are compatible with the destination hive's configuration. If incompatibilities are found, the clone is rejected with a `compatibility_error` listing the offending values. Pass `--force` to skip that check and clone regardless.

### Cemetery

The undertaker archives bee tickets by moving them into a `/cemetery` directory inside the hive, renaming them by GUID for stable long-term identity. Archived tickets stay excluded from ordinary ticket reads, modifications, queries, linting, indexing and live path resolution. The location-only exception covers `show-ticket`, `update-ticket`, `delete-ticket`, `append-ticket-body`, `edit-ticket-body`, `move-bee` and `clone` (MCP `show_ticket`, `update_ticket`, `delete_ticket`, `append_ticket_body`, `edit_ticket_body`, `move_bee` and `clone_bee`): they can add optional top-level `archive_hints` for matching initially unresolved explicit target IDs, without returning archived contents or changing the files.

For an archived bee or child ticket, pass its original ticket ID, its Long-Form ID (tier prefix plus a dot and its 32-character GUID), or its bare GUID. Each hint gives the input `id`, a `message` directing you to open the files, and `matches` naming every matching location with its registered `hive` name and absolute file `path`, including multiple matches in one hive or across hives. Entries follow distinct input-ID order; matches follow hive search order then path order. No match means no `archive_hints` key. Open the reported files directly; these commands do not read or restore archived contents. A live ticket with the same ID takes precedence, including a reused ID or a live child rejected by move/clone. Targets found live before mutation get no hints even if the operation later fails; relationship IDs get none, and all-live calls do not scan cemeteries.

Search follows each command's scope. `show-ticket` uses its live collection: the caller's matching scopes, or all scopes for a queen. Update/delete/append/edit with `--hive` search only that hive. Without it, those writes and destination-free clone use the current configuration view; a write queen in its original view also searches accessible foreign hives used by its by-ID lookup, skipping missing or unreadable ones. An active owning-scope view remains narrowed to its merged inherited hives. Move and clone with a destination search the core's full view (the destination's view for a write queen), including visible sibling and inherited hives, without expanding to all queen scopes. Other hives get no hints.

Hints preserve command statuses, CLI exits and report placement; each command's response section defines its message and error-type changes. Move's completed report still succeeds with unresolved entries; clone's archived-source error still fails. Request-wide failures and clone's no-visible-hives error get no hints, and existing error precedence stays unchanged. See [PRD §17.4](PRD.md#174-response) and [§18.3](PRD.md#183-response) for move/clone's report fields and bee-only suffixes.

An archived ticket keeps its ticket ID name when it could not be renamed (for example, one without a GUID), or when the run that archived its bee failed at a later bee's move: that run stops before renaming, so the bees it had already moved keep their ID names. A later bee can reuse such an ID. Archiving that bee fails with an error naming the existing cemetery entry, and the run archives nothing; rename or move that entry, then run the undertaker again.

## YAML Query Syntax

Queries are pipelines of filter stages. Each stage narrows the result set from the previous stage. Terms within a stage are ANDed. A stage can contain only search terms OR only graph terms, never both.

A query is a YAML dict with a `stages` key (a list of stages, each a list of terms) and an optional `report` key. Write it on one line in YAML flow style and pass it as one single-quoted argument:

```bash
bees execute-freeform-query --query-yaml '{stages: [[type=bee, status=pupa], [children]]}'
```

Double-quote a term that contains `,` `[` `]` `{` `}` `:` or `#`, e.g. `'{stages: [["title~p[0-4]"]]}'`. Inside double quotes, write each regex backslash twice, e.g. `'{stages: [["title~\\[bug\\]"]]}'` matches titles containing a literal `[bug]`.

Terms in one stage AND together, so two different `id=` terms never match. To select several known tickets, use `id~` alternation with anchors and literal dots, keeping the `report` projection:

```bash
bees execute-freeform-query --query-yaml '{stages: [["id~^(b[.]aaa|b[.]bbb)$"]], report: [title, ticket_status]}'
```

### Search Terms

| Term | Match |
|------|-------|
| `type=VALUE` | Exact match on ticket type (`bee`, `t1`, `t2`, etc.) |
| `id=VALUE` | Exact match on ticket ID |
| `id~REGEX` | Regex search on ticket ID (case-insensitive, like `title~`, `tag~` and `hive~`) |
| `status=VALUE` | Exact match on status |
| `parent=VALUE` | Exact match on parent ticket ID |
| `guid=VALUE` | Exact match on ticket GUID |
| `hive=VALUE` | Match after normalizing the display name or hive key |
| `title~REGEX` | Regex match on title |
| `tag~REGEX` | Regex match on any tag |
| `hive~REGEX` | Case-insensitive regex on the normalized hive key |
| `priority=N`, `priority!=N`, `priority<N`, `priority<=N`, `priority>N`, `priority>=N` | Compare priority with the integer N (negatives allowed, e.g. `priority<=0`, `priority>-2`) |
| `priority=none` | Tickets with no priority (lowercase `none`, `=` only) |

`hive=` accepts display names, any case and space/hyphen spellings: `hive=Back End`, `hive=BACK_END` and `hive=back-end` all select `back_end`. Every exact hive term is checked before any stage runs against the query's configured hive collection. Unknown names or names outside that collection, including values that normalize to empty, return `hive_not_found` with available hive keys (CLI exit 1). Registered empty hives in the collection remain valid; a registered hive whose directory is missing retains its warning. `hive~` patterns are not normalized, and a regex with no match succeeds empty.

Freeform and saved named queries use the caller's scope-merged hives (all scopes for a queen). Undertaker queries, whether inline, saved or in `undertaker_schedule`, use the current/owning-scope view, including for queens. A global named query can be accessible while its `hive=` term names a hive outside the executing query's collection and fails. A queen's undertaker also returns `hive_not_found` for a hive outside its current/owning-scope view and archives nothing.

A ticket with no priority never matches a numeric priority term, including `priority!=N`; use `priority=none` to find those tickets. `priority=none` matches only unset tickets, never a priority of 0. A hand-edited priority that is not an integer matches no priority term. A malformed term (such as `priority=abc`, `priority=1.5`, `priority<none`, or `priority=None`) is rejected with a `parse_error`; nothing is run or saved, and an undertaker schedule with such a query errors and archives nothing.

```bash
bees execute-freeform-query --query-yaml '{stages: [[type=bee, priority<=1]], report: [title, priority]}'
```

### Graph Terms

| Term | Traversal |
|------|-----------|
| `children` | Traverse to child tickets |
| `parent` | Traverse to parent ticket |
| `up_dependencies` | Traverse to blocking tickets |
| `down_dependencies` | Traverse to blocked tickets |

### Report

Without `report`, a query returns `ticket_ids`: a sorted list of matching ticket IDs. With `report`, it returns `tickets`: one dict per match, sorted by `ticket_id`, holding `ticket_id` plus each listed field. Unset fields come back empty (`[]` or `""`) or `null`.

```bash
bees execute-freeform-query --query-yaml '{stages: [[type=bee, status=pupa]], report: [title, ticket_status]}'
```

Reportable fields: `children`, `created_at`, `down_dependencies`, `guid`, `hive`, `parent`, `priority`, `schema_version`, `tags`, `ticket_status`, `ticket_type`, `title`, `up_dependencies`. `priority` is `null` for a ticket with none.

`ticket_id` is always included, so don't list it. `body` and `reference_materials` are not reportable; read them with `bees show-ticket`.

### Examples

Filter by type and status:
```yaml
{stages: [[type=bee, status=larva]]}
```

AND logic — multiple filters in one stage:
```yaml
{stages: [[type=bee, status=larva, tag~urgent]]}
```

Get children of a specific ticket:
```yaml
{stages: [[id=b.amx], [children]]}
```

Find larva bees then get their children:
```yaml
{stages: [[type=bee, status=larva], [children]]}
```

Find siblings (go up then down):
```yaml
{stages: [[id=t1.amx.12], [parent], [children]]}
```

Two-hop dependency chain:
```yaml
{stages: [[id=b.amx], [up_dependencies], [up_dependencies]]}
```

Titles and tags of urgent bees in the backend hive:
```yaml
{stages: [[type=bee, hive=backend, tag~urgent]], report: [title, tags]}
```

### Named Queries

Named queries are stored in `~/.bees/config.json` alongside other bees configuration. Queries can be registered at two levels: **global** (accessible from any repo) or **repo scope** (accessible only from repos matching that scope). Repo-scoped queries shadow global queries of the same name. A named query keeps its `report` list, so running it returns the same fields.

### Mermaid Charts

The hive index can include Mermaid dependency graphs. To enable them globally:

```json
{
  "mermaid_charts": true
}
```

Set at the top level of `~/.bees/config.json`. Defaults to `false` when absent.
