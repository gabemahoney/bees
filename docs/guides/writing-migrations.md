# Writing Config Migrations

This guide explains how to add a new config schema migration to Bees. Migrations are used when a change to `~/.bees/config.json` or ticket files is required to support new functionality.

## When to Write a Migration

A migration is needed when:
- The global config schema gains or loses a field that existing configs must be updated to reflect
- Ticket frontmatter fields are renamed or restructured
- Stored values need to be transformed (e.g., renaming a built-in resolver)

## Architecture Overview

The migration system has three components:

**`src/migrations/manifest.py`** — the registry. Contains `MANIFEST`, an ordered list of `ManifestEntry` objects, each representing one hop between adjacent schema versions. Also contains `find_pending_hops()`, which chains entries forward from a given version to build the list of hops that need to run.

**`src/migrations/runner.py`** — the executor. `run_pending_migrations()` loads the global config, calls `find_pending_hops()`, then applies each hop through `update_global_config()`. Inside the mutation it checks that fresh `schema_version` still equals the hop's source version, runs the script and advances the version in the same commit. A hop another process already advanced is skipped. `applied_hops` lists this invocation's committed hops and `final_version` comes from the fresh transaction result.

**`src/migrations/upgrade_vX_to_vY.py`** — the upgrade script. One file per hop. Contains the actual transformation logic. See the Upgrade Script section below.

The `update_config` MCP tool / `bees update-config` CLI command is the user-facing entry point — it calls `run_pending_migrations()`.

## Adding a New Migration Hop

### Step 1: Determine the version numbers

Each hop has a `from_version` and `to_version` matching the `schema_version` strings stored in `config.json`. The latest version is the `to_version` of the last entry in `MANIFEST`. Your hop's `from_version` must equal that value.

### Step 2: Write the upgrade script

Create `src/migrations/upgrade_vX_to_vY.py`. The module must expose a single public function:

```python
def upgrade(config: dict) -> None:
    ...
```

The function receives the unstamped global config dict and mutates it in place. It must be **idempotent**, including any identity.json or ticket rewrites. Its external work runs before the config commit and can run again on contention or after a crash before commit. Retrying uses fresh config state; never assume a script executes only once. The fresh source-version check prevents reapplying a hop after another process has committed it, but does not undo external work from a losing attempt.

**Do not set `schema_version`** inside the upgrade script. The runner owns that step.

### Step 3: Register in MANIFEST

Add a `ManifestEntry` to `MANIFEST` in `src/migrations/manifest.py`:

```python
from src.migrations.upgrade_vX_to_vY import upgrade as _upgrade_vX_to_vY

MANIFEST: list[ManifestEntry] = [
    # ... existing entries ...
    ManifestEntry(
        from_version="X.0",
        to_version="Y.0",
        upgrade_script=_upgrade_vX_to_vY,
        description="Short description of what this migration does",
    ),
]
```

The list must remain in version order. `find_pending_hops()` chains entries by matching `from_version` to the current schema version, so gaps or out-of-order entries will silently stop the chain.

## Writing an Idempotent Upgrade Script

The reference implementation is `src/migrations/upgrade_v2_to_v3.py`. It uses a four-phase pattern that scales well for complex migrations:

**Phase 1 — Validation (read-only)**
Scan the config and raise `ValueError` if any precondition is violated (e.g., name collisions that would corrupt the output). This phase makes no mutations in the current attempt. A `ValueError` here prevents this hop's config mutation and version advance from committing; earlier completed hops or external work from previous attempts may remain.

**Phase 2 — Config-level changes**
Mutate global config structure: add, rename, or remove keys at the global, scope, or hive level.

**Phase 3 — Cross-reference fixes**
Walk hive entries to update references that were affected by Phase 2 (e.g., renaming a value that appears in `allowed_resolvers` lists).

**Phase 4 — Ticket file migration**
Walk hive directories on disk and rewrite ticket frontmatter as needed. Use the hive `path` values from the config to locate hive directories.

Phases 3 and 4 are only needed when the migration touches ticket files or cross-references. Skip them if the change is config-only.

### Idempotency patterns

- **Key renaming**: Check for the new key before renaming. If the new key already exists, skip.
- **Key removal**: Use `dict.pop(key, None)` — safe to call even if the key is already absent.
- **File rewrites**: Check whether the old field is still present before writing. If it's already been converted, skip.
- **Registry population**: Use `if name not in existing_registry` before adding an entry.

## Error Handling

Raise `ValueError` for conditions that should block the migration entirely (e.g., name collisions in Phase 1). The runner catches ordinary `ValueError` and returns an error response without committing that hop. Config-domain exceptions retain their structured `config_load_error`, `config_conflict` or `config_hard_links_unsupported` types through CLI/MCP handling instead of being flattened into migration errors. Other exceptions propagate.

A committed hop remains successful if publication fails; the runner collects publication warnings in the response's `warnings` list. Protocol readers still see its committed version. See [Atomic Write Strategy](../architecture/configuration.md#atomic-write-strategy).

Do not catch and swallow errors from ticket file reads/writes — let them surface so the runner can report them accurately.

## Testing

Write integration tests that:
1. Build a minimal config dict representing the `from_version` state
2. Call `upgrade(config)` directly
3. Assert the dict now matches the expected `to_version` state
4. Call `upgrade(config)` again and assert the result is unchanged (idempotency)

See `tests/migrations/test_upgrade_v2_to_v3.py` for the pattern used by the existing migration.
