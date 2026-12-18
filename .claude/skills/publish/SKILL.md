---
name: publish
description: Publish bees-md to PyPI, with a version bump or from an already committed release version.
---

# One-Time Setup

1. **Install publish deps**: `pipx install twine` (poetry is already available)
2. **PyPI token**: put the token alone in a private file (`chmod 600`) and set
   `PYPI_TOKEN_FILE` to its path. Never print, echo or log the token, or put it on
   a command line. Do not use `~/.pypirc`.
   Get a token at: pypi.org → Account Settings → API tokens

# Overview

Publishes `bees-md` to the real PyPI. With `major`, `minor` or `patch`:
bump version → build → check → upload → commit → tag → GitHub release.
With `publish-only`, the version is already committed during release prep:
fast-forward main to that commit → build → check → upload → tag that commit →
push → GitHub release. No version edit or new commit is made.
For a release train, prepare and commit the version first, then use `publish-only`.

**Run `/ci` first.** This skill does not run tests — it assumes CI has already passed.
For `publish-only`, the release gates must have passed on the supplied commit.
Follow the project's release guide for permission to publish and tag.

# Usage

```
/publish show             # Show local and published versions
/publish major            # 0.1.3 → 1.0.0
/publish minor            # 0.1.3 → 0.2.0
/publish patch            # 0.1.3 → 0.1.4
/publish publish-only <release-commit>  # Publish the version already committed there
```

A mode is **required**. `publish-only` also requires the release commit. Otherwise
stop: "Usage: `/publish show|major|minor|patch|publish-only <release-commit>`"

# Behavior

## show

If the argument is `show`:

1. Read local version from pyproject.toml:
   ```bash
   grep -m1 '^version = ' pyproject.toml | sed 's/version = "//;s/"//'
   ```

2. Fetch latest published version from PyPI:
   ```bash
   curl -sf https://pypi.org/pypi/bees-md/json | python3 -c "import sys,json; print(json.load(sys.stdin)['info']['version'])"
   ```

3. Report:
   ```
   Local  : 0.1.3
   PyPI   : 0.1.2
   ```

   If they match, add: `(up to date)`
   If local is ahead, add: `(local is ahead — ready to publish)`

Stop after reporting. Do not proceed to preflight.

## Step 1 — Preflight

1. **Valid mode?** Must be `major`, `minor`, `patch`, or `publish-only` with a release commit.

2. **On main branch?**
   ```bash
   git rev-parse --abbrev-ref HEAD
   ```
   If not `main`, stop: "Must be on main to publish. Currently on <branch>."

3. **Working tree clean?**
   ```bash
   git status --porcelain
   ```
   If dirty, stop: "Working tree is not clean. Settle uncommitted changes first."

   For `publish-only`, resolve the supplied commit and fast-forward main to it:
   ```bash
   release_commit=$(git rev-parse --verify '<release-commit>^{commit}')
   git merge --ff-only "$release_commit"
   test "$(git rev-parse HEAD)" = "$release_commit"
   ```
   Stop if any command fails, including when main is already ahead of that
   commit. Keep this exact `release_commit` for the checks and tag below.

4. **twine installed?**
   ```bash
   twine --version
   ```
   If not: "twine not found. Run: `pipx install twine`"

5. **PyPI token available?**
   ```bash
   test -f "${PYPI_TOKEN_FILE:-}" && test -r "$PYPI_TOKEN_FILE" && test -s "$PYPI_TOKEN_FILE"
   ```
   If not, stop: "No PyPI token found. See One-Time Setup above."

Read both version fields from pyproject.toml (`[project]` and `[tool.poetry]`):
```bash
grep '^version = ' pyproject.toml
```

Stop if the two fields disagree. For `publish-only`, use that existing value as
`<version>` and skip Step 2. For a bump mode, compute `<version>` by splitting
`MAJOR.MINOR.PATCH` and incrementing the appropriate part:
- `major` → increment MAJOR, reset MINOR and PATCH to 0
- `minor` → increment MINOR, reset PATCH to 0
- `patch` → increment PATCH, reset nothing

6. **Version not already published?**
   ```bash
   curl -sf https://pypi.org/pypi/bees-md/<version>/json > /dev/null 2>&1
   ```
   If it returns 200, stop: "Version <version> is already published on PyPI."

7. **Stale bee check — resolved but not marked done?**

   Query the Bugs and Ideas hives for bees whose status is neither `done` nor `invalid`. For each,
   use `show_ticket` to collect issues from both `reference_materials` entries with
   `resolver: "github"` and `https://github.com/gabemahoney/bees/issues/<N>` links
   under the body's `## Source References` only, because other sections cite
   unrelated issues. With `match: '^## Source References.*?(?=^## |\Z)'`, one call
   returns that section and keeps `reference_materials`; if no section matches,
   read without `match` for the metadata. De-duplicate by issue number, then
   check each issue's state:

   ```bash
   gh issue view <number> --repo gabemahoney/bees --json state --jq '.state'
   ```

   If any GitHub issues are closed but their corresponding bees are still open, warn:

   ```
   Warning: These bees have closed GitHub issues but are not marked done:
     b.xxx — GH#12: <title> (bee status: <status>, GitHub: closed)
     b.yyy — GH#34: <title> (bee status: <status>, GitHub: closed)
   
   Continue anyway? (yes to proceed)
   ```

   Wait for the user to confirm. This catches bugs that were fixed in the code but
   the bee status was never updated.

Report the version and mode: either "Bumping <current> → <version>" or
"Publishing existing version <version> from <release-commit> without a bump."

## Step 2 — Bump version in pyproject.toml

**Bump modes only.** `publish-only` goes directly to Step 3.

Read the current version:
```bash
grep -m1 '^version = ' pyproject.toml | sed 's/version = "//;s/"//'
```

Update **both** version fields in `pyproject.toml` (under `[project]` and `[tool.poetry]`):
```bash
sed -i.bak "s/^version = \"<current>\"/version = \"<new>\"/" pyproject.toml && rm pyproject.toml.bak
```

Verify both fields updated:
```bash
grep '^version = ' pyproject.toml
```

Both lines must show the new version. If not, stop and report the mismatch.

## Step 3 — Build

```bash
rm -rf dist/
poetry build
```

On failure, stop: "Build failed. Fix errors above before publishing."

List what was built:
```bash
ls dist/
```

## Step 4 — Check

```bash
twine check dist/bees_md-<version>*
```

On failure, stop: "Twine check failed. Fix packaging errors above."

## Step 5 — Confirm release authorization

Show a summary:
```
Ready to publish:
  Package : bees-md <version>
  Files   : <list from dist/>
  Target  : https://pypi.org/project/bees-md/
```

**`publish-only`:** Apply the project's release guide. For a release train,
require the recorded train go for this exact version and commit; an existing
go needs no new user confirmation. Without the required authorization, stop
before upload or tagging. Verify HEAD still equals `release_commit` and the
working tree is still clean. A changed commit needs fresh gates and authorization.

**`major`, `minor`, `patch`:** Ask "Proceed? (yes to continue)" and wait for the
user to confirm. If they say anything other than yes/y, stop: "Publish cancelled."
This confirmation does not satisfy a commit-specific train go. Train releases
must prepare and commit the version, pass their gates, and use `publish-only`.

## Step 6 — Upload to PyPI

Run this as one Bash subshell. It reads only the token file, writes a private
temporary Twine config, and removes it on success, failure or interruption.
Never display the config, enable tracing or use Twine's verbose output.

```bash
(
  set +x
  set -eu
  umask 077
  bees_twine_config="$(mktemp)"
  trap 'rm -f -- "$bees_twine_config"' EXIT
  trap 'exit 1' HUP INT TERM
  python3 - "$PYPI_TOKEN_FILE" "$bees_twine_config" <<'PY'
import sys
from pathlib import Path

try:
    token = Path(sys.argv[1]).read_text(encoding="utf-8").strip()
    if not token or any(ord(char) < 33 or ord(char) > 126 or char == "%" for char in token):
        raise ValueError
    Path(sys.argv[2]).write_text(
        "[distutils]\nindex-servers = pypi\n\n[pypi]\n"
        "repository = https://upload.pypi.org/legacy/\n"
        "username = __token__\npassword = " + token + "\n",
        encoding="utf-8",
    )
except (OSError, UnicodeError, ValueError):
    sys.exit("Could not prepare private Twine configuration.")
PY
  unset TWINE_USERNAME TWINE_PASSWORD TWINE_REPOSITORY_URL
  twine upload --non-interactive --repository pypi \
    --config-file "$bees_twine_config" dist/bees_md-<version>*
)
```

On failure, stop: "Upload failed. Output above."

## Step 7 — Commit and tag

**Bump modes only:** stage and commit the version bump. `publish-only` skips this
commit and keeps the release commit from preflight.
Write the version-bump message to `<commit-message-file>`, ending it with the
committing agent's own attribution trailer, if it has one. Leave one blank line
before the trailer block.
```bash
git add pyproject.toml
git commit --file '<commit-message-file>'
```

For a bump mode, set `release_commit` to the new commit's full SHA with
`git rev-parse HEAD`. For both paths, verify HEAD still equals `release_commit`
and the working tree is clean, then create an annotated tag on that commit:
```bash
git tag -a "v<version>" "$release_commit" -m "Release v<version>"
```

## Step 8 — Push to GitHub

```bash
git push origin main "v<version>"
```

On failure, stop: "Push failed. Output above."

## Step 9 — Create GitHub release

Create a GitHub release with auto-generated notes from merged PRs:

```bash
gh release create "v<version>" --title "v<version>" --generate-notes
```

On failure, warn but do not stop — the package is already published. Report: "Warning: GitHub release creation failed. Create manually at https://github.com/gabemahoney/bees/releases"

## Step 10 — Close resolved GitHub issues

Use only the release worker's ticket list: tickets merged between the previous
release tag and `release_commit`, so later work and older done tickets cannot
close issues in this release. You can identify ticket IDs from `Merge branch '<id>'`
subjects in `git log --merges --format=%s <previous-release-tag>..<release_commit>`.
Use `list_hives` to find this Project's Bugs and Ideas hives, and the bees MCP tools
to select only those released tickets whose status is `done`.

For each ticket, find issues as in Step 1 check 7, using both sources and
de-duplicating by issue number. Read its body to check coverage: if it says an
issue is covered only partly, skip that issue and list its number, ticket ID and
remaining scope for the Managing Intelligence, because a partial fix must not
close the whole issue. Check all selected tickets before closing shared issues
so a partial-coverage note is not missed. For each remaining open issue, close it
once with a comment referencing the release:

```
Resolved in v<version>: https://github.com/gabemahoney/bees/releases/tag/v<version>
```

```bash
gh issue close <number> --repo gabemahoney/bees --comment "Resolved in v<version>: https://github.com/gabemahoney/bees/releases/tag/v<version>"
```

Report each issue closed:
```
Closed GitHub issues:
  #3  — colonize-hive overwrites created_at on re-registration
  #8  — test_conftest assertion path mismatch
```

If no resolved GitHub issues are found, report: "No GitHub issues to close."

On failure to close an individual issue, warn but continue with the rest.

## Step 11 — Install locally

Reinstall the newly published version via pipx:

```bash
pipx install bees-md=={version} --force
```

On failure, stop: "Local install failed. Output above."

Report:
```
Published bees-md <version> to PyPI.
  PyPI    : https://pypi.org/project/bees-md/<version>/
  Release : https://github.com/gabemahoney/bees/releases/tag/v<version>
  Installed locally via pipx.
  GitHub issues closed: <count> (or "none")
  Partly covered issues for the Managing Intelligence: <Step 10 list: number, ticket, remaining scope> (or "none")
```
