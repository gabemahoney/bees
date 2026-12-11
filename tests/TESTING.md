# Bees Test Suite Documentation

Complete guide to the pytest fixture architecture and testing patterns for the Bees ticket management system.

## Table of Contents

- [Fixture Overview](#fixture-overview)
- [Quick Start Guide](#quick-start-guide)
- [Mock Patching Strategy](#mock-patching-strategy)
- [Decision Tree: Choosing the Right Fixture](#decision-tree-choosing-the-right-fixture)
- [Fixture Reference](#fixture-reference)

---

## Fixture Overview

Fixtures are organized into three categories: **autouse**, **opt-in context**, and **test data builders**.

### Autouse Fixtures (Apply to All Tests)

These fixtures run automatically for every test unless explicitly opted out:

#### 1. guard_real_home (function scope)
- The whole session runs with `HOME` (and `USERPROFILE`) pointing at a temp dir, set when `conftest.py` is imported, before any `src` import. `~/.bees/` and `~/.claude/` resolve there, also in subprocesses. The temp home is deleted at session end, or at interpreter exit if the session never gets there.
- Fails a test that resolves the home dir into the real home, or touches `.bees`, `.claude` or `.claude.json` under it

#### 2. mock_global_bees_dir (function scope)
- Gives each test its own global config: patches `get_global_bees_dir()` and `get_global_config_path()` to `tmp_path/global_bees/`
- Opt-out: `@pytest.mark.needs_real_config` uses the unpatched `~/.bees/`, which is in the session temp home (shared by all such tests), never the real one

#### 3. mock_git_repo_check (function scope)
- Mocks git repo validation to accept tmp_path directories
- Patches `get_repo_root_from_path()` and config functions
- Opt-out: `@pytest.mark.needs_real_git_check`

#### 4. set_repo_root_context (function scope)
- Sets repo_root context to `Path.cwd()` for all tests
- Enables `get_repo_root()` calls in production code
- Opt-out: `@pytest.mark.no_repo_context`

### Opt-In Context Fixtures

Use these when you need explicit control over context or MCP mocking:

#### 5. repo_root_ctx
- Sets context to tmp_path (not `Path.cwd()`)
- Use when you need specific path without chdir
- Creates `.bees` directory automatically

#### 6. mock_mcp_context
- Factory for creating mock MCP Context objects
- Returns `create_mock_context(repo_path=None)` function
- Use for testing MCP tool functions (`_create_ticket`, etc.)

#### 7. isolated_bees_env
- Complete isolated environment with BeesTestHelper
- Changes to tmp_path, creates `.bees`, returns helper
- Helper methods: `create_hive()`, `write_config()`, `create_ticket()`
- Use for integration tests with complex setup

### Test Data Builder Fixtures

These fixtures create pre-configured test scenarios:

#### 8. bees_repo
- Minimal setup: tmp_path with `.bees` directory
- Foundation for parameterized fixtures

#### 9. hive_tier_config (PARAMETERIZED)
- Tests different tier structures: bees-only, 2-tier, 3-tier, 4-tier
- Returns `(repo_root, hive_path, tier_config_dict)`
- Automatically runs tests with all tier configurations

#### 10. multi_hive_config (PARAMETERIZED)
- Tests multi-hive scenarios with different hive configurations
- Params: isolated (2 hives), connected (2 hives), mixed (3 hives)
- Returns `(repo_root, hive_paths_list, config_dict)`
- Automatically tests multi-hive interactions (cross-hive relationships are always supported)

#### 11. ticket_hierarchy (PARAMETERIZED)
- Tests different ticket structures: single bee, bee+task, full hierarchy, siblings, dependencies
- Creates actual ticket files with proper relationships
- Returns `(repo_root, hive_path, ticket_ids_dict)`
- Automatically tests common ticket relationship scenarios

### Local Network Fixtures (CI Script Tests)

For tests of the `docker/` CI scripts that talk HTTP, without a real server or network:

#### 12. stub_server
- Factory: starts a stub HTTP server on `127.0.0.1` with an OS-assigned port
- Answers from a routes map; returns the server with `.url` and the `.requests` it received
- Shut down after the test

#### 13. closed_port_url
- URL of a `127.0.0.1` port that nothing listens on
- Use to test a connection failure

### Upgrade Compatibility Fixture

#### 14. compat_084
- A copy of the bees-md 0.8.4 corpus (`tests/fixtures/compat_0_8_4/tree`) in `tmp_path/root`, its hives registered in the test's global config (`global_config.json` with `{{ROOT}}` replaced), cwd and repo context at `root/repo`
- Yields the root; ticket files are at the paths `compat_084_rels()` gives, relative to it
- Used by `test_upgrade_compat.py` and `test_upgrade_compat_ops.py`; see "Upgrade Compatibility Tests" in `docs/architecture/testing.md`

### Plain Hive Fixture

#### 15. make_hive
- Factory: `make_hive(dirname="hive")` creates `tmp_path/dirname`, registers it as hive `test_hive` (tiers `t1`, `t2`) in the test's global config, and returns its path
- No `.git` and no `.hive/` marker; the hive sits directly in `tmp_path`, which is cwd and the repo context
- Used by `test_linter_directory_enforcement.py` and `test_foreign_subtree.py`; write tickets into it with `write_ticket_file()`

### Watcher Debounce Fixture

#### 16. fake_timers (local to test_watcher.py)
- Patches `src.watcher.threading.Timer` and yields the timers in creation order; `start()` records readiness without starting a thread
- Call `fire()` to run a started timer's callback synchronously; cancelled or already-fired timers do nothing
- Records each timer's interval and cancellation state, so debounce tests can check rescheduling without real-time sleeps
- Cancels every recorded timer at teardown

### Config Transaction Fixtures

The disk-protocol suites select configs under fresh `tempfile.mkdtemp(dir="/tmp")` roots, independently of pytest's temporary root:

- `test_config_transactions.py`'s `config_path` selects `selected.json` through `set_config_path()`, then resets the path/override and removes the root at teardown. Its selected-path cache test uses `backdate()` to warm trusted caches for two configs, checks positive values and isolation on switching away/back, and verifies cached-object reuse. The canonical slow-publisher case is `test_delayed_publisher_repairs_newer_head` in this file.
- `test_config_concurrent_writes.py`'s `race` returns a namespace holding the config, two scope paths, inert resolver scripts and seed data. Its child CLI processes use that explicit `--config` and an isolated HOME beneath the root; socket acknowledgements order publication and, for the same-key control, commits.
- `test_config_interleavings.py`'s `selected` clears any override, selects `config.json`, and resets both on teardown. `_seed()` creates a valid revision chain at the retention boundary. The no-op production hook `src.config_transactions.transaction_step(name, path, revision=None)` lets tests pause named discovery, commit, publication, verification and tombstoning steps while keeping the underlying filesystem operations real.

The scheduler exhausts shuffles of six first-occurrence hook boundaries plus completion; retries/repeated hooks run within a chunk. Process crash checks kill at 64 observed occurrences in two baseline traces. A separate stress case uses `selected` with four writer processes making 12 distinct-key mutations each and a raw reader process. Barriers/events coordinate startup and sampling during writes; natural contention follows, with a 30-second workload deadline and bounded child cleanup. It checks all 48 successful receipts, then uses a fresh process to read all changes and help any pending publication before checking raw/head convergence. These are bounded checks, not exhaustive raw-hook schedules or a formal model. See [Config transaction suites](../docs/architecture/testing.md#config-transaction-suites) for coverage and platform limits. Shared tooling fixtures may continue to use snapshot-save helpers for deliberate replacements.

### Archive Lookup Test Builders

Lookup/layout helpers stay local to their test files. Command suites share `tests/archive_helpers.py`; `conftest.py`, `helpers.py` and constants need no archive-specific changes.

- `test_archive_paths.py`'s `archive_file(root, ticket_id, layout="short")` writes through `tests.helpers.write_ticket_file`, derives an explicit GUID from the dot-stripped short ID padded to `GUID_LENGTH`, and returns the resulting file path. `short` leaves both names unchanged, `partial` renames only the file, and `long` renames both file and directory. Passing an archived parent's directory as `root` builds nested layouts. Walker-only cases use `tmp_path` and the autouse isolation; nested-hive cases use the scoped-config writers. A real descendant directory link containing an eligible ticket remains untraversed while its ordinary neighbor is yielded; supplied cemetery ownership belongs to the lookup suite.
- `test_archive_hints.py`'s `archives` fixture uses `multi_hive_config` with its `two_hives_isolated` variant and returns `(registered_name, Path)` pairs in configuration order. Other multi-hive variants would repeat the same lookup contract. `write_archive(hive, ticket_id, guid, layout="long", parents=(), **fields)` creates the direct cemetery layout through the shared writer, with an explicit GUID, optional parent directory names and frontmatter overrides. Its three layout names mean the same as above. These fixtures bypass the undertaker so the lookup tests cannot inherit its preexisting cache state.
- Its local `foreign_hive` fixture builds a separate directory with either a marker alone or an unrelated-scope registration alone (direct or through an alias), preserving the searched hives' registrations. Real cemetery links to the foreign root, cemetery or interior directory must be rejected before traversal. File-link cases protect both name-only and GUID-confirmation matching, with a reader spy proving no foreign read and an ordinary own-match control. Accepted aliased/nested searched roots, unowned cemeteries and own/unowned file links retain the lexical hint paths. Symlinks are created directly; creation failures are not skipped.
- `test_cache.py`'s `TestUncachedArchiveRead` uses the `two_tier` variant of `hive_tier_config`, the shared ticket-file writer and `backdate()` for the cached live entry. The cache and lookup regressions rely on the normal per-test cache isolation, and never clear it between the uncached operation/GUID confirmation and the assertions about cache contents or ID-only reads.
- `test_show_ticket_archive_hints.py` binds `archive_case = archive_helpers.write_case`, reusing the shared specimen tuple below. Its builders, cemetery snapshot and hint assertion also come from `tests/archive_helpers.py`. `show_both`, `assert_live` and show-specific spies/assertions stay local. `show_both` parses the CLI's whole stdout, checks its exit code and compares the entire answer with the actual MCP tool function's answer, checking cemetery immutability and archived-content sentinels around each call. Its optional `check` callback checks additional state after each transport. The foreign-link regression moves the shared archive tree solely to a foreign cemetery/interior target registered outside the caller's scope, requires the complete ordinary miss, and directly snapshots that foreign tree's locations, bytes and nanosecond mtimes through the callback.

`tests/archive_helpers.py` provides the reusable command-level API:

- `write_archive(hive, ticket_id, guid, parent=None) -> Path` writes through `tests.helpers.write_ticket_file` beneath `hive/cemetery`, then renames both file and directory to the Long-Form ID. Pass an archived bee's directory name as `parent` for a nested child. The explicit GUID must be valid for the ID. Distinct `ARCHIVE_TITLE_SENTINEL`, `ARCHIVE_BODY_SENTINEL` and `ARCHIVE_TAG_SENTINEL` fields detect content leaks. Direct construction avoids inheriting the undertaker's cache state.
- `write_live(hive, ticket_id="b.xyz", **fields) -> Path` preserves the stable show-suite fields and GUID, accepts field overrides and derives a child tier/GUID when given a child ID. For a live child, pass the live parent's directory as `hive` and set `parent`; the helper returns the actual written path.
- `prepend_archive_registration(scope, **fields) -> Path` adds a `rejected` hive before the existing registrations in a foreign scope, with the common archived `b.abc` specimen (GUID `"abc".ljust(GUID_LENGTH, "x")`). Keyword fields override its valid path registration, allowing a rejected schedule or path without changing later registrations. The returned hive must be included in call snapshots. Scope and clone tests reuse it; `rejected_queen` in the scope suite pairs the unchanged `queen_case` with the expanded snapshot list and an invalid schedule.
- `cemetery_snapshot(hives)` compares every cemetery's relative directory/file locations, bytes and file `st_mtime_ns`, hidden files included, using `tree_snapshot`. `assert_hint(hint, target, matches)` checks exactly the public hint/match keys, the original target, ordered `(registered_name, absolute_existing_path)` matches and meaningful archive/open-directly wording; it does not duplicate the lookup suite's exact message inventory.
- `write_case` is a function-scoped fixture built on `hive_env`, returning `(root, hive, registered_name, specimens)`. `specimens[0]` is the archived bee and `specimens[1]` its nested archived child, each `(short_id, guid, path)`; a live `b.xyz` is also present. Show uses it through its local `archive_case` alias.
- `destination_case(write_case)` is a function-scoped fixture returning `SimpleNamespace(root=root, source=source, name=registered_source_name, destination=destination, hives=[source, destination], specimens=specimens)`. It retains the shared source specimens, creates `root / "destination"` with archived `b.dst` (GUID `"dst".ljust(GUID_LENGTH, "x")`), and registers it as `destination` in the root scope through `load_global_config()`/`save_global_config()`, preserving source-first hive order. Move and clone bind `move_case = archive_helpers.destination_case` and `clone_case = archive_helpers.destination_case`, retaining their local `write_case` binding to resolve its dependency. A destination-free clone call omits `hive` while retaining the populated destination in `env.hives`; `root=env.root` supplies explicit MCP context when needed.
- `write_call` is a fixture returning `call(operation, targets, hives, *, via, hive=None, exit_code=0, root=None, **kwargs)`. It invokes the whole CLI command or actual `src.mcp_server` function, parses all CLI stdout/checks its exit code, and snapshots every supplied cemetery around that call, including error paths. It rejects archived content and internal `non_bee_ids`, `_archive_search` and `_archive_targets`. Supported operations include update/delete/append, `move_bee` (list targets, CLI `move-bee --ids`, MCP `bee_ids`) and `clone_bee` (string target, CLI `clone --bee-id`, MCP `bee_id`); `hive` names the destination for move/clone, and boolean options such as `force` become CLI flags. `root` supplies an explicit MCP context; the CLI uses the fixture's cwd and the command's repo-context fallback. `write_both` calls both transports, restores live input through optional `prepare()` before each, checks effects through optional `check(result)` after each, and compares both hints and complete answers. MCP-only shapes use `write_call` directly.
- `archive_io` wraps real selection, lookup and cemetery traversal, exposing call spies plus target/hive/thread/repo/owner observations. `assert_no_archive_io(io)` requires zero selection, lookup and walks. Fixtures are bound locally from the helper module in the four write suites, so they do not require global conftest changes.

Scope cases reuse the existing multi-scope/queen config writers. Matching, parsing and filesystem operations remain real; only deterministic failures and otherwise unreachable group-result combinations use narrow injection. See [Archive Lookup suites](../docs/architecture/testing.md#archive-lookup-suites) for coverage responsibilities.

The scope suite builds malformed-registration cases with real invalid schedules and null/numeric/empty/missing paths; an empty-path setup includes a cwd cemetery witness. Scope/hives-map shapes and valid missing/empty maps use the same config writers. A selector-level loader seam supplies a malformed top-level `scopes` after a valid local view is loaded; an injected `OSError` supplies whole-selection failure. Keep archive misses in long-ID/GUID form when isolating selection from strict-ID live routing.

The move and clone suites bind the same shared call/specimen fixtures locally. Their `move_case`/`clone_case` aliases use the shared `destination_case` described above; command-specific scope/configuration and boundary arrangements remain local. Their command-local `move_io`/`clone_io` fixtures wrap the real lookup and walker, recording target/hive order, thread, repo root and owning scope. `clone_io` also delegates to the real no-destination selector and records its returned hives and context. Their no-I/O assertions require zero lookup/walks and, for clone, zero selector calls.

Clone's rejected-registration setup keeps `destination_case`'s populated destination while omitting the call's `hive` argument, with later registrations in the rejected entry's scope and a later foreign scope.

Move parity cases restore moved live directories in `prepare()` and check actual movement after each call, including a parent/child batch in either order. Clone errors can use `write_both` because their complete answers are stable; successful clones and live write failures use `write_call` separately, check generated files/relationships, and remove only their temporary generated output before the next transport. All supplied cemeteries, including populated unsearched scopes, are checked around each call. Coverage responsibilities are in [Archive Lookup suites](../docs/architecture/testing.md#archive-lookup-suites).

Filesystem and parsing operations remain real. Use narrow spies for lookup scan/read observations and deterministic injection at resolution, config loading, marker probing or enumeration for failure cases. For later file-link failures, arrange an actual own-child GUID read first and retain a healthy hive's shared-ID specimen. A narrow `Path.resolve` injection supplies older Python's `RuntimeError` loop form. Freshness setups change files, link targets or all-scope registrations and call again immediately, without sleeps, cache clears or state resets; no cost-instrumentation test is added for the ownership helper.

### Creation Relationship Transports

`test_create_ticket_relationships.py`'s local `create_via` fixture uses `isolated_bees_env` for a private two-tier hive and calls the real CLI entry or the in-memory FastMCP `create_ticket` tool. Its rejection tests snapshot the whole temporary environment, including the hive and config, to verify that non-empty `children` changes nothing; separate cases keep null and empty lists accepted.

### Integration Phase Replay

`test_integration_phases.py`'s `replay` fixture runs a generated shell script containing the integration runner's helpers and calls, with each test replaced by a passing stub. It never runs real bees commands or `tests/integration.sh`. Named starts include `test_undertaker_show_archive_hint`, which replays only `test_undertaker_setup` and `test_undertaker_yaml_query` before that check. In Docker, the real check uses their archived bee and saved GUID to verify successful CLI output, the original ID still not found live, and the hint's registered hive, existing absolute file path and message. The matching plain-English case is under b.qi9's Phase 5 epic; generic range and routing checks validate the shifted script numbers against the worktree's plan.

### Removed Deprecated Fixtures
The following fixtures were removed from conftest.py and migrated to parameterized alternatives:
- `single_hive` -> `hive_tier_config`
- `multi_hive` -> `multi_hive_config`
- `hive_with_tickets` -> `ticket_hierarchy`
- `temp_tickets_dir` -> local fixture in `test_create_ticket_hives.py`

---

## Fixture Relationships

### Dependency Hierarchy

```
tmp_path (pytest built-in)
    │
    ├─→ bees_repo
    │   ├─→ hive_tier_config (PARAMETERIZED - tests 4 tier configs)
    │   ├─→ multi_hive_config (PARAMETERIZED - tests 3 multi-hive scenarios)
    │   ├─→ ticket_hierarchy (PARAMETERIZED - tests 5 ticket structures)
    │   │
    │
    ├─→ repo_root_ctx
    ├─→ mock_mcp_context
    └─→ isolated_bees_env
```

Autouse fixtures work alongside any of these fixtures.

### Using Parameterized Fixtures

Parameterized fixtures automatically run your test multiple times with different configurations. Access the current parameter via `request.param` or use the fixture's return value which contains config details.

**Example:**
```python
def test_with_tiers(hive_tier_config):
    repo_root, hive_path, tier_config = hive_tier_config
    # Test runs 4 times: bees-only, 2-tier, 3-tier, 4-tier
    # tier_config tells you which configuration is active
```

---

## Quick Start Guide

### Simple Unit Test (Uses Autouse Fixtures Only)

```python
def test_create_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".bees").mkdir()

    # Autouse fixtures provide context and mock git validation
    create_config()  # Works! Context is set to Path.cwd()
    assert (tmp_path / ".bees" / "config.json").exists()
```

### Integration Test with Isolated Environment

```python
def test_query_across_hives(isolated_bees_env):
    helper = isolated_bees_env

    backend = helper.create_hive("backend")
    frontend = helper.create_hive("frontend")
    helper.write_config()

    helper.create_ticket(backend, "b.Amx", "bee", "Epic")

    results = execute_named_query("all_epics")
    assert len(results) == 1
```

### Testing MCP Functions

```python
async def test_mcp_create_ticket(mock_mcp_context, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".bees").mkdir()

    ctx = mock_mcp_context()  # Creates mock Context

    result = await _create_ticket(
        ctx=ctx,
        ticket_type="bee",
        title="Test",
        hive_name="backend"
    )
    assert result["status"] == "success"
```

### Testing Core Functions with Explicit Context

```python
def test_with_explicit_context(repo_root_ctx):
    # Context is set to tmp_path (from fixture)
    config_path = get_config_path()
    assert config_path == repo_root_ctx / ".bees" / "config.json"
```

### Pre-Built Test Scenario (Parameterized)

```python
def test_ticket_relationships(ticket_hierarchy):
    repo_root, hive_path, tickets = ticket_hierarchy

    # Test runs 5 times with different structures
    # Access tickets via dictionary keys
    if "bee" in tickets and "task" in tickets:
        # This runs for bee_with_task and full_hierarchy params
        bee = show_ticket(tickets["bee"])
        assert tickets["task"] in bee["children"]
```

### Tickets With a Priority

`priority` is optional and the reader passes any stored value through unvalidated, so tests build tickets holding valid, invalid and unset priorities:

- `make_ticket(priority=...)` (`tests/helpers.py`) puts the value on the `Ticket` object exactly as given, valid or not. The default `None` is unset.
- `write_ticket_file(..., raw_fields={"priority": "<YAML text>"})` writes `priority: <YAML text>` verbatim after the other fields. Use it for values the writer would quote or drop: `"'2'"` is a quoted string, `""` an empty value, `"null"` an explicit null, `"true"` a boolean. Leave `raw_fields` out for a ticket without the key. Passing `priority=2` as an override also works for a plain integer.
- `create_bee` and `create_child_tier` (`src/ticket_factory.py`) take `priority=<int>`, and `_create_bee_with_id` and `_create_child_tier_with_id` forward a `priority` keyword. `None` writes no key.

Shared case tables live in `tests/test_constants.py`. Parametrize over `.values()` and take `ids=` from the dict itself:

| Constant | Shape | Holds |
|----------|-------|-------|
| `INVALID_PRIORITY_FRONTMATTER` | `{id: (raw YAML text, value the reader returns, type name in the linter error)}` | Frontmatter forms that are not integers: boolean, float, whole float, quoted string, null, empty, list. Null and empty read as `None` (unset) but the linter still flags the present key. Write the raw text with `write_ticket_file(raw_fields={"priority": raw})` |
| `PRIORITY_FRONTMATTER` | same shape | The invalid forms above plus valid integers: zero, positive, negative, beyond 64-bit (type name `int`) |
| `INVALID_PRIORITY_INPUTS` | `{id: Python value}` | Values create and update must reject with `invalid_priority`, as the ticket operations and MCP receive them: `True`, `False`, floats, numeric string, word, list |
| `LLM_TEXT_INVALID_PRIORITY_INPUTS` | `{id: string}` | Priority values as an LLM tool-call layer delivers them over MCP: `'1.5'`, `'true'`, `'"2"'`, and near-misses of the one accepted text, `null` (`'"null"'`, `Null`, `NULL`, ` null`), and the update sentinel's text `'__UNSET__'`. MCP create and update must return `invalid_priority` for each; only the exact lowercase `null` means null |
| `INVALID_PRIORITY_CLI_ARGS` | `{id: argument string}` | `--priority` arguments the CLI must reject: float, `true`, word, exponent, underscore, plus sign, leading space, empty, `NULL` |
| `INVALID_PRIORITY_TERMS` | `{id: query term}` | Priority query terms the parser must reject: missing or non-integer value, float, `none` with an operator other than `=`, `None`/`NONE`, doubled or misordered operators, `~`, plus sign, space |

`priority_tickets` (`tests/conftest.py`, on `isolated_bees_env`) builds one hive, `test_hive`, with four bees and four `t1` children holding priorities 2, 0, -1 and unset, plus an unset bee tagged `priority:1` (`PRIORITY_TAGGED_BEE_ID` in `tests/test_constants.py`). It returns `{ticket_id: priority}` with `None` for unset; compute expected query matches from that dict rather than hard-coding IDs.

`tests/test_priority_field.py` has the pattern for a rewrite test: a ticket per case, a rewrite action, then the frontmatter re-read with `parse_frontmatter` (not the ticket cache), compared by value and type, with a sentinel for "no key".

---

## Mock Patching Strategy

Patch the name or attribute that the code under test actually looks up. Inspect its import statement first; the target differs between a directly imported function and an imported module.

### Why Source-Level Patching?

With a direct function import:

```python
from some_module import some_function
```

the using module binds its own `some_function` name. Patching `some_module.some_function` afterward does not change that existing binding; patch `using_module.some_function` instead.

With `import some_module`, the using module holds a reference to the module object and looks up `some_module.some_function` on each call. Patching that attribute affects other code sharing the same module object, including code that imported the module before the patch. A lookup-site target expresses which dependency the test intends to replace; it does not make a shared module-attribute patch private to that caller.

### Example Problem (Import-Level Patching - INCORRECT)

```python
# production_code.py
from shutil import rmtree  # Creates local binding to shutil.rmtree

def delete_dir(path):
    rmtree(path)  # Uses the local binding

# test_code.py
@patch('shutil.rmtree')  # ❌ WRONG: Only patches shutil module
def test_delete(mock_rmtree):
    delete_dir("/tmp/test")  # Still calls real rmtree!
```

**The Problem:**
- `production_code.py` imported `rmtree` before the test ran
- The local binding in `production_code.py` still points to the real function
- `@patch('shutil.rmtree')` does not replace the existing directly imported `production_code.rmtree` binding

### Correct Solution (Source-Level Patching)

```python
# test_code.py
@patch('production_code.rmtree')
def test_delete(mock_rmtree):
    delete_dir("/tmp/test")  # Calls the replacement in production_code
    mock_rmtree.assert_called_once_with("/tmp/test")
```

**The Solution:**
- Patch where the function is USED, not where it's DEFINED
- For `from module import function`, patch `'using_module.function'`
- For `import module`, patch `'using_module.module.function'`; this changes an attribute of the shared module object

### Real Example from Bees Codebase

`src/config_transactions.py` imports `json` and hashes config payloads using `json.dumps`. Patch `src.config_transactions.json.dumps` when injecting a serialization result or failure there. `src.config` has no `json` binding. Because the imported `json` module is shared, this attribute patch also affects other callers of that module's `dumps` during the patch.

### Mock Patching Patterns in This Test Suite

| Target | Lookup being patched |
| --- | --- |
| `patch('src.config_transactions.json.dumps')` | Config protocol hashing through the imported `json` module |
| `patch('src.mcp_ticket_ops.shutil.rmtree')` | Ticket deletion through the imported `shutil` module |
| `patch('src.mcp_ticket_ops.load_global_config')` | The function directly imported into the ticket-operations module |
| `monkeypatch.setattr('src.config_transactions.json.dumps', fake_dumps)` | The same protocol lookup, using pytest's setter with its replacement argument |

Patching `json.dumps` or `shutil.rmtree` can affect already-imported module references; it does not update functions previously bound by `from ... import ...`. `builtin.open` is an invalid target: the Python module is `builtins`. Patching `builtins.open` affects calls that resolve the builtin, but not a separate local binding such as `from io import open`.

### How to Determine Correct Patch Target

1. Find where the function is USED (not where it's defined)
2. Check the import statement in that module
3. Patch the directly imported name or the imported module's looked-up attribute, as appropriate

**Example:**
```python
# Step 1: Find usage
# File: src/config_transactions.py
json.dumps(payload, sort_keys=True, separators=(",", ":"))

# Step 2: Check import
# File: src/config_transactions.py
import json

# Step 3: Build patch target
patch('src.config_transactions.json.dumps')
```

### Module Reload Mechanism

Some tests use `importlib.reload()` to reset module state between tests. This is necessary when testing import-time side effects or module-level state.

**When to Use reload():**
- Testing module initialization code
- Resetting module-level variables
- Testing different import configurations
- Coordinating with `@pytest.mark.needs_real_git_check`

**Example:**
```python
import importlib
import src.config

def test_config_initialization():
    # Reset config module to test initialization
    importlib.reload(src.config)
    # Now test import-time behavior
```

### Relationship with needs_real_git_check Marker

The `@pytest.mark.needs_real_git_check` marker disables `mock_git_repo_check` fixture. Use this when you need to test actual git repository validation logic.

**When to Use:**
- ✅ Testing `get_repo_root_from_path()` function itself
- ✅ Testing error handling for non-git directories
- ✅ Integration tests that interact with real git repos

**When NOT to Use:**
- ❌ Regular unit tests (mocks make tests faster and more reliable)
- ❌ Tests in tmp_path (tmp_path isn't a git repo)
- ❌ Testing ticket creation/updates (doesn't need git validation)

**Example:**
```python
@pytest.mark.needs_real_git_check
def test_repo_validation():
    # This test uses REAL git validation (no mocking)
    # Will fail if not run in a git repository
    repo_root = get_repo_root_from_path(Path.cwd())
    assert (repo_root / '.git').exists()
```

### Common Pitfalls and Solutions

**Pitfall 1: "Mock not called" errors**
- Problem: Patched an attribute that the code under test does not look up
- Solution: Inspect the import form and patch the actual lookup: a directly imported name or an imported module's attribute

**Pitfall 2: Real filesystem/network calls in tests**
- Problem: Forgot to mock external dependencies
- Solution: Use real isolated temporary files for filesystem behavior; patch the actual lookup site when injecting a failure or replacing an external dependency

**Pitfall 3: Mock works in one test file but not another**
- Problem: Different modules import the same function differently
- Solution: Patch each directly imported function binding that the test exercises; module-attribute patches may already affect several callers sharing that module

**Pitfall 4: Tests pass individually but fail when run together**
- Problem: Module-level state persists between tests
- Solution: Use `importlib.reload()` or ensure proper fixture cleanup

### Summary: Golden Rules

1. Patch where the code looks up the dependency
2. Inspect whether it uses a directly imported function or a shared module attribute
3. Use an existing target and supply the replacement argument to `monkeypatch.setattr`
4. Scope patches with fixtures, decorators or context managers so they are restored after the test
5. Use `@pytest.mark.needs_real_git_check` only for testing validation logic itself

---

## Decision Tree: Choosing the Right Fixture

### Question 1: What are you testing?

**MCP tool function (_create_ticket, _show_ticket, etc.)**
- → Use: `mock_mcp_context`

**Core function (create_bee, get_config_path, etc.)**
- Need custom environment setup?
  - → Use: `isolated_bees_env` (for complex scenarios)
- Simple test?
  - → Use: `tmp_path + monkeypatch.chdir` (autouse handles rest)

**CI script in `docker/` (file_bug.py, check_bees_server.py, etc.)**
- → Load it with `load_script()` from `tests/helpers.py`
- Needs an HTTP server to talk to?
  - → Use: `stub_server`, or `closed_port_url` for nothing listening

**Testing ticket operations/queries?**
- Need pre-existing tickets?
  - → Use: `ticket_hierarchy` (tests 5 structures automatically)
- Need multiple hives?
  - → Use: `multi_hive_config` (tests 3 scenarios automatically)

### Question 2: Do you need to override autouse fixtures?

**Need real git validation?**
- → Add: `@pytest.mark.needs_real_git_check`

**Need to control context manually?**
- → Add: `@pytest.mark.no_repo_context + repo_root_ctx`

### Question 3: What's the simplest fixture for your needs?

Always prefer simpler fixtures:
- `tmp_path + autouse` > `repo_root_ctx`
- Parameterized fixtures > `isolated_bees_env` (for common scenarios)
- Pre-built fixtures > manual setup

### Question 4: Should I use parameterized fixtures?

**Testing tier-related behavior (ticket types, hierarchies)?**
- → Use: `hive_tier_config` (tests all tier configs automatically)

**Testing multi-hive behavior?**
- → Use: `multi_hive_config` (tests different hive configurations)

**Testing ticket relationships/queries?**
- → Use: `ticket_hierarchy` (tests different structures automatically)

---

## Fixture Reference

### guard_real_home

**Scope:** Function
**Autouse:** Yes

Fails a test that resolves the home directory to, or touches bees/Claude files under, the real home.

**Session temp home:**
The suite never reads or writes the real home directory, so a change another tool makes to the real `~/.bees/config.json` during a run is kept. At import, before any `src` import, `conftest.py` creates a temp dir (`bees-test-home-*`) and points `HOME` and `USERPROFILE` at it for the whole session. This runs at import, not in a fixture, because importing `src.mcp_server` creates `~/.bees/` and sets up logging into `~/.bees/mcp.log`. `~/.bees/` (config and `mcp.log`) and `~/.claude/` then resolve to the temp home, in the test process and in subprocesses that inherit its environment.
- Before `HOME` moves, `PYTHONUSERBASE` is pinned to the original user base (unless already set), so child Python processes still find packages installed with `pip install --user`.
- At session end (`pytest_unconfigure`), file log handlers in the temp home are closed, `HOME`, `USERPROFILE` and `PYTHONUSERBASE` are restored, and the temp home is deleted.
- An `atexit` hook also deletes the temp home when the session never reaches `pytest_unconfigure` (e.g. `pytest --version`, an import error while loading `conftest.py`). Neither runs on SIGKILL or an unhandled SIGTERM, which leave the temp dir behind.

**Guard:**
- An audit hook blocks file operations (open, create, delete, list, rename, copy, ...) on `.bees`, `.claude` and `.claude.json` under the real home, before they happen. It raises `RealHomeAccessError`, deliberately not an `OSError`, and records the access.
- Absolute paths are always checked. A relative path is resolved against the cwd for builtin `open()` (so also `Path.read_text`/`write_text`) and for calls without a `dir_fd`. A relative path given with a real `dir_fd` is skipped: that is how `shutil.rmtree` and `os.fwalk` walk a tree, by bare entry names.
- Known gaps, with the cwd in the real home: relative `os.open()` paths and relative symlink targets are not caught.
- Before and after each test, this fixture fails the test if `Path.home()`, `os.path.expanduser("~")` or the unpatched `src.config.get_global_bees_dir()` resolves into the real home, or if the hook recorded access during the test, even when the error was swallowed.
- At session end, the run fails and lists every recorded access, also from imports or collection. Only an otherwise-passing exit status (tests passed, or none collected) becomes a failure; a worse one (interrupted, internal or usage error) is kept.
- Other paths under the real home (the checkout, the virtualenv, tool caches) are not guarded.

**A test that needs its own home:**
Set `HOME` and `USERPROFILE` to `tmp_path` with `monkeypatch`. `test_cli_serve.py` does this for every test in the file with its autouse `serve_log_path` fixture, so `bees serve` file logging writes `tmp_path/.bees/mcp.log`; the fixture also restores the root logger's handlers and level. Failure tests read the log path from the `serve_log_path` fixture to check that stderr names it and that `mcp.log` holds the reason.

---

### test_cli_serve.py fixtures

File-local fixtures; `serve_log_path` is described under `guard_real_home` above.

`healthy_serve_dependencies` (autouse) patches `src.cli.check_serve_dependencies` to report a usable install. The tests then do not depend on which fastmcp and mcp versions the test environment holds. A test of the real self-check requests the `real_dependency_check` fixture, which undoes the patch, and fakes a broken install with `patch.dict("sys.modules", ...)` or `monkeypatch.setitem(sys.modules, ...)`.

`server_mocks` (opt-in, module level) stubs everything `handle_serve` starts: `start_server`, `stop_server`, `mcp`, the health check, the config loaders, the undertaker scheduler and `uvicorn.run`. It returns a namespace of the mocks (`mcp`, `http_app`, `start`, `uvicorn_run`, `load_global_config`, `repo_root`), so a run that gets past a guard starts nothing real. A test class requests it, usually through an autouse fixture.

---

### mock_global_bees_dir

**Scope:** Function
**Autouse:** Yes
**Opt-out:** `@pytest.mark.needs_real_config`

Gives each test its own global config: patches `src.config.get_global_bees_dir()` and `get_global_config_path()` to `tmp_path/global_bees/` (created empty), clears the `src.config` caches and any in-memory config override, and returns that directory. Request it by name to write the global config, e.g. with `write_scoped_config()`.

A test marked `@pytest.mark.needs_real_config` keeps the unpatched `~/.bees/`, which is in the session temp home (shared by all such tests), never the real one. The fixture then returns `None`; the caches are still cleared.

---

### mock_git_repo_check

**Scope:** Function
**Autouse:** Yes
**Opt-out:** `@pytest.mark.needs_real_git_check`

Mock git repository detection to allow tests in non-git temporary directories.

**Purpose:**
Production code validates repo_root by checking for `.git` directories. Tests run in temporary directories (tmp_path) that aren't git repos. This fixture mocks `get_repo_root_from_path()` to treat tmp_path as valid.

**What Gets Mocked:**
1. `get_repo_root_from_path()` - Returns path with `.git`/`.bees` or falls back to cwd
2. `get_config_path()` - Uses `Path.cwd()` when repo_root is None
3. `ensure_bees_dir()` - Uses `Path.cwd()` when repo_root is None

**Why Multiple Patches Are Needed:**
Python creates name bindings at import time. When `mcp_server.py` does:
```python
from .mcp_repo_utils import get_repo_root_from_path
```

It creates a local binding in mcp_server's namespace. Patching only mcp_repo_utils won't affect the already-imported name in mcp_server.

We must patch all 5 import locations:
- `src.mcp_repo_utils.get_repo_root_from_path`
- `src.mcp_server.get_repo_root_from_path`
- `src.mcp_ticket_ops.get_repo_root_from_path`
- `src.mcp_query_ops.get_repo_root_from_path`
- `src.main.get_repo_root_from_path`

**Interaction with set_repo_root_context:**
This fixture mocks the repo detection logic, while `set_repo_root_context` sets the contextvars for `get_repo_root()`. They work together:
- `mock_git_repo_check`: Makes validation functions accept tmp_path
- `set_repo_root_context`: Provides context for `get_repo_root()` calls

---

### set_repo_root_context

**Scope:** Function
**Autouse:** Yes
**Opt-out:** `@pytest.mark.no_repo_context`

Automatically set repo_root context for all tests using contextvars.

**Purpose:**
Many core functions call `get_repo_root()` from `src.repo_context` to access the repository root. Tests need this context set, but manually wrapping every test with `repo_root_context()` is verbose and error-prone.

This autouse fixture automatically sets the context to `Path.cwd()` for all tests, enabling seamless use of context-dependent functions.

**What It Does:**
- Sets `repo_root_context` to `Path.cwd()` (typically a tmp_path in tests)
- Wraps the entire test in a context manager
- Automatically cleans up context after test completes

**Common Pattern:**
Most tests combine this with `monkeypatch.chdir(tmp_path)`:

```python
def test_something(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # Sets cwd to tmp_path
    # set_repo_root_context uses Path.cwd(), so context = tmp_path
    result = some_function()  # Can safely call get_repo_root()
```

---

### isolated_bees_env

**Scope:** Function

Create isolated Bees environment with helper for building test scenarios.

**Purpose:**
Provides a complete, isolated Bees environment with a helper object that simplifies creating hives, config, and tickets for integration tests.

Use this for tests that need full environment setup: multiple hives, complex ticket hierarchies, or testing cross-hive operations.

**What It Provides:**
1. Changes cwd to tmp_path (isolated from project)
2. Creates `.bees/` directory
3. Returns BeesTestHelper with methods for building test data

**BeesTestHelper Methods:**

`create_hive(hive_name: str, display_name: str | None = None) -> Path`
- Creates hive directory at base_path / hive_name
- Registers hive in internal registry (call `write_config()` after)
- Returns Path to hive directory

`write_config() -> None`
- Writes `.bees/config.json` with all registered hives
- Call after creating all hives

`create_ticket(hive_dir: Path, ticket_id: str, ticket_type: str, title: str, status: str = "open", **extra_fields) -> Path`
- Creates ticket markdown file with YAML frontmatter
- Writes to hive_dir / "{ticket_id}.md"
- Returns Path to created ticket file

**Complete Usage Example:**
```python
def test_cross_hive_query(isolated_bees_env):
    helper = isolated_bees_env

    # Create hives
    backend_dir = helper.create_hive("backend", "Backend")
    frontend_dir = helper.create_hive("frontend", "Frontend")
    helper.write_config()

    # Create tickets
    helper.create_ticket(
        backend_dir,
        "b.Amx",
        "bee",
        "Backend Epic",
        status="open",
        children=[]
    )

    # Test query across hives
    results = execute_named_query("open_tickets")
    assert len(results) == 2
```

---

### repo_root_ctx

**Scope:** Function

Opt-in fixture for explicitly managing repo_root context in tests.

**Purpose:**
Provides explicit control over repo_root context when you need to:
- Override the autouse `set_repo_root_context` fixture
- Use a specific path different from `Path.cwd()`
- Test context behavior with controlled setup

**What It Provides:**
1. Creates `.bees` directory in tmp_path
2. Sets `repo_root_context` to tmp_path (not `Path.cwd()`)
3. Yields tmp_path for test use
4. Automatically cleans up context after test

**Difference from set_repo_root_context (autouse):**
- `set_repo_root_context`: Uses `Path.cwd()` as repo_root (autouse)
- `repo_root_ctx`: Uses tmp_path directly as repo_root (opt-in)

This matters when you don't call `monkeypatch.chdir(tmp_path)`.

---

### mock_mcp_context

**Scope:** Function

Factory fixture for creating mock MCP Context objects for testing MCP tool functions.

**Purpose:**
MCP tool functions (in `mcp_ticket_ops.py`, `mcp_query_ops.py`) receive a `ctx: Context` parameter from FastMCP. This fixture creates mock Context objects that implement the MCP Roots protocol for testing.

**What It Provides:**
Returns a factory function: `create_mock_context(repo_path=None)`
- `repo_path`: Optional path to use as repo root (defaults to tmp_path)
- Returns: Mock Context object with `list_roots()` method

**Mock Context Behavior:**
`ctx.list_roots()` returns a list with one mock root:
- `root.uri = "file://{repo_path}"`

This allows `resolve_repo_root(ctx)` to extract repo_path from the URI.

**Usage Example:**
```python
async def test_create_ticket_mcp(mock_mcp_context, tmp_path, monkeypatch):
    # Setup environment
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".bees").mkdir()

    # Create mock context
    ctx = mock_mcp_context()  # Uses tmp_path by default

    # Call MCP tool function
    result = await _create_ticket(
        ctx=ctx,
        ticket_type="bee",
        title="Test Epic",
        hive_name="backend"
    )

    assert result["status"] == "success"
```

---

### bees_repo

**Scope:** Function

Foundation fixture providing minimal bees repository structure.

**Purpose:**
Creates the absolute minimum structure needed for a bees repository: just a temporary directory with a `.bees/` subdirectory. This is the building block that parameterized fixtures build upon.

**What Gets Created:**
1. Temporary directory (via pytest's tmp_path)
2. `.bees/` subdirectory (no config.json yet)
3. That's it - minimal setup only

**Return Value:**
`Path`: The repository root (tmp_path with `.bees/` directory)

**When to Use:**
- ✅ Building custom test scenarios with manual hive/config setup
- ✅ Testing config initialization logic
- ✅ Base for other fixtures (internal use)

Don't use if you need hives or tickets - use parameterized fixtures instead.

---

### hive_tier_config (PARAMETERIZED)

**Scope:** Function
**Parameters:** `bees_only`, `two_tier`, `three_tier`, `four_tier`

PARAMETERIZED fixture for testing different tier configurations automatically.

**Purpose:**
Tests that need to verify behavior across different tier structures should use this fixture. Pytest will automatically run your test 4 times - once for each tier configuration.

**What Gets Created:**
1. Single hive (backend) with `.hive` identity marker
2. `.bees/config.json` with tier configuration
3. Changes cwd to repo_root (via monkeypatch)

**Parameterization Details:**

1. **bees_only**: `child_tiers = {}` (only bees allowed, no child tickets)
2. **two_tier**: `child_tiers = {t1: ["Task", "Tasks"]}`
3. **three_tier**: `child_tiers = {t1: ["Task", "Tasks"], t2: ["Subtask", "Subtasks"]}`
4. **four_tier**: `child_tiers = {t1: ["Task", "Tasks"], t2: ["Subtask", "Subtasks"], t3: ["Work Item", "Work Items"]}`

**Return Value:**
`tuple: (repo_root, hive_path, tier_config_dict)`

**Usage Example:**
```python
def test_create_child_ticket(hive_tier_config):
    repo_root, hive_path, tier_config = hive_tier_config

    # Create bee (works in all tier configs)
    bee_id = create_bee("Test Bee", hive_name="backend")

    # Conditional logic based on tier config
    if "t1" in tier_config:
        # This runs for two_tier, three_tier, four_tier (not bees_only)
        task_id = create_child_tier(ticket_type="t1", title="Test Task", parent=bee_id, hive_name="backend")
        assert ticket_exists(task_id)
```

---

### multi_hive_config (PARAMETERIZED)

**Scope:** Function
**Parameters:** `two_hives_isolated`, `two_hives_connected`, `three_hives_mixed`

PARAMETERIZED fixture for testing multi-hive scenarios automatically.

**Purpose:**
Tests that need to verify multi-hive behavior should use this fixture. Pytest will automatically run your test 3 times with different hive configurations.

**Parameterization Details:**

1. **two_hives_isolated:**
   - Hives: backend, frontend
   - child_tiers: {t1: Task, t2: Subtask}

2. **two_hives_connected:**
   - Hives: backend, frontend
   - child_tiers: {t1: Task, t2: Subtask}

3. **three_hives_mixed:**
   - Hives: backend, frontend, api
   - child_tiers: {t1: Task, t2: Subtask, t3: Work Item}

**Return Value:**
`tuple: (repo_root, hive_paths_list, config_dict)`

**Usage Example:**
```python
def test_multi_hive_queries(multi_hive_config):
    repo_root, hive_paths, config = multi_hive_config
    backend_path, frontend_path = hive_paths[0], hive_paths[1]

    # Create tickets in different hives
    bee1 = create_bee("Backend Epic", hive_name="backend")
    bee2 = create_bee("Frontend Epic", hive_name="frontend")

    # Cross-hive relationships are now always supported
    update_ticket(bee2, up_dependencies=[bee1])
```

---

### ticket_hierarchy (PARAMETERIZED)

**Scope:** Function
**Parameters:** `single_bee`, `bee_with_task`, `full_hierarchy`, `bee_with_siblings`, `tickets_with_deps`

PARAMETERIZED fixture for testing with pre-existing ticket structures.

**Purpose:**
Tests that operate on existing tickets (queries, relationship updates, validation) should use this fixture. Pytest will automatically run your test 5 times - once for each ticket structure.

**Parameterization Details:**

1. **single_bee:**
   - Creates: 1 bee ticket
   - Returns: `{"bee": "b.Xxx"}`

2. **bee_with_task:**
   - Creates: 1 bee, 1 task (task.parent = bee)
   - Returns: `{"bee": "b.Xxx", "task": "t1.Xxxx"}`

3. **full_hierarchy:**
   - Creates: 1 bee, 1 task, 1 subtask (bee→task→subtask)
   - Returns: `{"bee": "b.Xxx", "task": "t1.Xxxx", "subtask": "t2.Xxxxx"}`

4. **bee_with_siblings:**
   - Creates: 3 independent bee tickets (no relationships)
   - Returns: `{"bee1": "...", "bee2": "...", "bee3": "..."}`

5. **tickets_with_deps:**
   - Creates: 2 bees with dependency (bee2.up_dependencies = [bee1])
   - Returns: `{"blocker": "...", "blocked": "..."}`

**Return Value:**
`tuple: (repo_root, hive_path, ticket_ids_dict)`

**Usage Example:**
```python
def test_parent_query(ticket_hierarchy):
    repo_root, hive_path, tickets = ticket_hierarchy

    # Check which structure we're testing
    if "task" in tickets:
        # Runs for bee_with_task and full_hierarchy
        task_id = tickets["task"]
        bee_id = tickets["bee"]

        # Test querying parent relationship
        task = show_ticket(task_id)
        assert task["parent"] == bee_id
```

---

### stub_server

**Scope:** Function

Factory fixture for a stub HTTP server, for tests of the `docker/` CI scripts.

**What It Provides:**
Returns a factory function: `start(routes)`. Each call starts a server on `127.0.0.1` with an OS-assigned port, in a background thread, and returns it. All servers are shut down after the test.
- `routes`: maps `(method, path)` to one of:
  - `(status, headers, body)`: the response (`body` is bytes)
  - `None`: accept the request, then hang up without a response
  - a responder: called with `(headers, body)` (header names lowercased), returns one of the two above
- Unknown routes answer `404`. Handles `GET`, `POST` and `DELETE`.
- `server.url`: base URL, e.g. `http://127.0.0.1:<port>`
- `server.requests`: requests received, each with `.method`, `.path` and `.headers`

**Usage Example:**
```python
cbs = load_script(DOCKER_DIR / "check_bees_server.py")

def test_other_mcp_server_is_not_bees(stub_server):
    body = mcp_initialize_response("other-server").encode()
    server = stub_server({("POST", "/mcp"): (200, {"Content-Type": "application/json"}, body)})

    code, reason = cbs.check_bees_server(server.url, timeout=2)

    assert code == 2, reason
    assert server.requests[0].path == "/mcp"
```

`mcp_initialize_response(name)` in `tests/helpers.py` builds the body of an MCP `initialize` answer.

---

### closed_port_url

**Scope:** Function

Base URL (`http://127.0.0.1:<port>`) of an OS-assigned port that was just released, so nothing listens on it. Use it to test how a CI script reports a server it cannot connect to.

---

### Deprecated Fixtures

The following fixtures remain for backward compatibility but should not be used in new tests:

- **single_hive**: Removed. Use `hive_tier_config` instead
- **multi_hive**: Removed. Use `multi_hive_config` instead
- **hive_with_tickets**: Removed. Use `ticket_hierarchy` instead
- **temp_tickets_dir**: Removed from conftest. Local fixture in `test_create_ticket_hives.py`
