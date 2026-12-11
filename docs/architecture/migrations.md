# Migration System

## Overview

Bees uses a linear migration system to evolve the global config schema (`~/.bees/config.json`) across versions. Migrations are defined as ordered hops in a manifest, each transforming the config from one version to the next.

## ManifestEntry

Each migration hop is a `ManifestEntry` dataclass (`src/migrations/manifest.py`):

- **from_version**: Schema version this hop upgrades from (e.g., `"3.0"`)
- **to_version**: Schema version this hop upgrades to (e.g., `"4.0"`)
- **upgrade_script**: Callable that accepts the raw config dict and mutates it in place
- **description**: Human-readable summary of what this migration does

## Runner Sequencing

The migration runner (`src/migrations/runner.py`) applies hops in order:

1. Loads global config and reads `schema_version`
2. Calls `find_pending_hops(current_version)` to chain forward through the manifest
3. For each hop in sequence:
   - Runs a fresh mutation through `update_global_config()`
   - Skips the hop unless fresh `schema_version` equals its source version
   - Executes the upgrade script and advances `schema_version` in the same config commit
4. Returns this invocation's committed `applied_hops`, the fresh `final_version`, and any publication `warnings`

**Crash resilience**: Each hop commits separately. A later run starts from the last committed version, even when publication was interrupted. A script's external work can repeat if its process lost contention or crashed before the config commit; config commits do not atomically cover identity.json or ticket rewrites.

## Idempotency Requirement

Every upgrade script must be idempotent: running it twice on the same config produces the same result as running it once.

**Rationale**: The transaction may rerun the script on fresh input after contention, and a later invocation may repeat external work left by an uncommitted attempt. Idempotency must cover these side effects as well as the config transform. The source-version guard skips a hop another writer has already committed.

In practice this means: check whether a transformation has already been applied before applying it. For example, only move a key if it exists in the source location.

## Upgrade Function Contract

An upgrade function has this signature:

```python
def upgrade(config: dict) -> None:
```

Rules:
- **Mutate in place**: Modify the `config` dict directly. Do not return a new dict.
- **No self-version-bump**: Never set `config["schema_version"]`. The runner owns version advancement.
- **Preview support**: `preview_pending_migrations()` reads manifest descriptions without executing upgrade scripts. Required external work, such as identity.json rewrites, runs only when applying a hop and must tolerate repetition.
- **Raise on unrecoverable error**: Raise `ValueError` with a descriptive message if the config cannot be migrated. The runner catches ordinary validation errors and halts without committing that hop; config-domain errors preserve their structured types. A publication failure after commit instead produces a success warning (see [Atomic Write Strategy](configuration.md#atomic-write-strategy)).

## Worked Example: v3 to v4

The v3→v4 migration (`src/migrations/upgrade_v3_to_v4.py`) moves hive-level configuration from `config.json` into each hive's `identity.json`:

**What it does**:
- For each registered hive in every scope:
  - If accessible (`.hive/` dir exists): reads identity.json, copies `child_tiers` / `status_values` / `status_values_explicitly_null` from the config entry into identity.json, removes those keys from the config entry
  - If inaccessible (`.hive/` dir missing): deregisters the hive entirely from config
- Scope-level and global-level keys are left untouched (they remain as fallback)

**Idempotency**: A second run finds no hive-level keys to migrate in config.json (they were already removed), so it is a no-op.

## Adding a New Migration

1. **Create the upgrade script** at `src/migrations/upgrade_vN_to_vM.py` with a top-level `upgrade(config: dict) -> None` function. Ensure it is idempotent and does not set `schema_version`.

2. **Register the hop** in `src/migrations/manifest.py`:
   ```python
   from src.migrations.upgrade_vN_to_vM import upgrade as _upgrade_vN_to_vM

   # Add to the end of the MANIFEST list:
   ManifestEntry(
       from_version="N.0",
       to_version="M.0",
       upgrade_script=_upgrade_vN_to_vM,
       description="Short description of what this migration does",
   ),
   ```

3. **Update `GLOBAL_SCHEMA_VERSION`** in `src/config.py` to match the new latest version.

4. **Test**: Write tests that exercise the upgrade function on representative config dicts, verifying both the fresh-run case and the idempotent re-run case.
