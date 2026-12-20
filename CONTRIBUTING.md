# Contributing

## Development Setup

```bash
# Clone and install with MCP server support (needed for dev)
poetry install -E serve
```

The `serve` extra installs `fastmcp` and its dependencies, required for running the MCP server (`bees serve`). Without it, only the CLI is available.

### Install paths

| Command | What you get |
|---------|-------------|
| `poetry install` | CLI only (pyyaml) |
| `poetry install -E serve` | CLI + MCP server (fastmcp) |
| `pip install bees-md` | CLI only |
| `pip install 'bees-md[serve]'` | CLI + MCP server |

### Running

```bash
poetry run bees --help          # CLI
poetry run bees serve --http    # MCP server (requires -E serve)
```

## CLI/MCP Parity

Any capability added via CLI flags must have a corresponding MCP tool parameter, and vice versa. When adding a new CLI flag that accepts a file path (e.g. `--body-file`), add the equivalent `_file` parameter to the corresponding MCP tool (e.g. `body_file`). The narrow exception is `edit-ticket-body --old-file`/`--new-file`: these CLI conveniences avoid shell quoting, while MCP `edit_ticket_body` continues to accept strings directly, without file parameters. Stdin (`"-"`) is also CLI-only: CLI file flags may accept `-` as a path to read from stdin; MCP tool file parameters must not (stdin is not available in the MCP context — raise `ValueError` when the path is `"-"`).

File-sourced content is stored as written, on both surfaces. Inline body text has literal `\n` / `\t` expanded into a newline / tab (to undo LLM JSON double-escaping), but file content must not be: a new body or chunk file flag or parameter must pass `unescape_body=False` / `unescape_chunk=False` to the core function.

## Testing and Publishing

Package name: `bees-md`
PyPI: https://pypi.org/project/bees-md/

### Run the test suite

Use the `/ci` skill from Claude Code. It publishes the current code to test.pypi, builds a Docker image, and runs the full release test suite in parallel phases.

```
/ci
```

The integration tests run only in Docker: through `/ci`, or for one phase, `docker/run_test.sh <phase>` (see [Running the Integration Suite](docs/architecture/testing.md#running-the-integration-suite)). Never run `tests/integration.sh` on your machine: it runs only inside a CI container, and it overwrites `~/.bees/config.json`. To start from a test number, run `/ci <test-number>`.

Before the first run on a machine, set up the [CI prerequisites](docs/architecture/testing.md#ci-prerequisites): Claude auth for the CI containers, a TestPyPI token, the tools CI runs, and a bugs hive.

Test failures are filed as bugs against a bees HTTP server on the host, on port 8473 by default. `/ci` starts that server if nothing is listening there. It binds the address the containers reach the host at: the Docker bridge gateway on Linux Docker Engine, `127.0.0.1` on Docker Desktop. The server has no authentication, so when the run ends, `/ci` stops a server that `/ci` started, including one an interrupted earlier run left running. A server you started yourself keeps running. If another service already uses port 8473, set `BEES_CI_PORT` to a free port in the environment Claude Code runs in. If a host firewall blocks traffic from containers to the host on that port, `/ci` stops before the tests start and says so.

The containers run the test plan `b.qi9` from this checkout's `docker/testplans`. `/ci` records each phase's result there, as its epic's status, so a later `/ci` runs only the phases that did not pass; `/ci full` runs them all. It records them only through a hive, under any name, that bees resolves for this checkout to its `docker/testplans`. Without one, for example in a worktree whose `docker/testplans` is not registered, `/ci` records nothing and runs every phase each time, so it cannot resume a run. It says so when it starts.

Bugs go into this repo's bugs hive: the hive named `bugs`, else the only hive whose name contains `bugs`. A bugs hive in this repo's own scope wins over one in a broader scope it inherits from. If no hive fits, or several do, set `BEES_BUGS_HIVE` to the hive's name. Hives are looked up for this checkout; set `BEES_REPO_ROOT` to look them up for another path. Each bug gets the first status value configured for the bugs hive, its scope or globally, or no status if none is set. A phase with no result after 60 minutes is reported as timed out; set `BEES_CI_PHASE_TIMEOUT_MINUTES` to change the limit.

### Run the unit suite in Docker

[`docker/Dockerfile.unit`](docker/Dockerfile.unit) runs the full pytest suite from
the checkout, with all extras and development dependencies from `poetry.lock`.
It installs Poetry in a separate environment and runs tests as a non-root user.
Build and run from the repository root:

```bash
docker build -f docker/Dockerfile.unit -t bees-unit .
docker run --rm --network none bees-unit
```

The build needs network access to install dependencies; the test run needs none.
With BuildKit (the default in current Docker), the adjacent
`Dockerfile.unit.dockerignore` excludes host Git metadata, virtual environments
and caches from the build context. The legacy builder, used by some job
schedulers, ignores this file: use the clean snapshot recipe below. The image
initializes its own Git repository.

For the box's job scheduler, run this from the repository root. Replace
`<commit>` with the commit being checked, `<jobsched>` with the scheduler's
documented executable path, and the channel and bot placeholders with the
values supplied by the box. Start with a new, empty directory on every run;
never reuse an old scratch Dockerfile.

```bash
set -euo pipefail
bees_unit_context="$(mktemp -d "${TMPDIR:-/tmp}/bees-unit.XXXXXX")"
git archive --format=tar '<commit>' | tar -xf - -C "$bees_unit_context"
cp "$bees_unit_context/docker/Dockerfile.unit" "$bees_unit_context/Dockerfile"
'<jobsched>' submit --context "$bees_unit_context" --name bees-unit \
  --channel '<channel-id>' --bot '<bot-name>' --network off --receiver worker
```

The scheduler uses `Dockerfile` at the context root and the image's default
command. `--network off` disables networking for the test run; builds still
have network access. Supply no host mounts or credentials. Keep the context
unchanged until the job finishes. Use the returned job ID:

```bash
'<jobsched>' wait --timeout 20m '<job-id>'
'<jobsched>' status '<job-id>'
'<jobsched>' results '<job-id>'
```

Repeat `wait` if it reports `timeout`. A successful wait only means the job
ended: check its final status, exit code and pytest output. This image is
separate from `docker/Dockerfile.test`, which `/ci` uses for release integration
tests.

### Publish to PyPI

Use the [`/publish` skill](.claude/skills/publish/SKILL.md). For a release whose
version was already bumped and committed during release prep, use the
publish-only path. It builds and checks an archive of that exact commit, uploads
to PyPI, tags the same commit, pushes only the tag and creates the GitHub Release
without another bump. It then merges the release into main, fast-forwarding
only when main is an ancestor of the release commit; otherwise it makes a merge
commit and checks the version and CHANGELOG. It removes any local release
worktree and branch, keeping the remote branch. Follow the project's release
guide for authorization; push main only when the guide and task allow it.
Uploads use a private token file via `PYPI_TOKEN_FILE`, never `~/.pypirc`.
Release trains use this path after preparing, committing and gating the version.

```
/publish publish-only <release-commit>
```

When a version bump is still needed, use `/publish major`, `/publish minor` or
`/publish patch`. `/publish show` only reports versions.
