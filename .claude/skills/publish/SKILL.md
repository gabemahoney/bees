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
archive that commit → build → check → upload → tag that commit → push the tag →
GitHub release → merge into main → tear down the release branch and worktree.
No version edit or version-bump commit is made.
For a release train, follow **Release prep** on the release branch, then use
`publish-only`.

**Run `/ci` first.** Publishing assumes CI has already passed.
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

If shell variables don't persist, substitute literal SHAs and paths between commands.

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

## Release prep

Read `changelog.d/README.md` for the note format and soak-fix rules before prep,
so fixes and their notes follow the same release path.
In the version-prep commit, join every note in `changelog.d/` into a new
`## <version> (<date>)` section at the top of CHANGELOG.md and `git rm` those notes,
keeping `README.md` for its format instructions.
Use the prep date, labels in the order Breaking, Behaviour changes, Changes,
Fixes, and entries within each label in ticket-ID order, so release sections
stay consistent.
Join later release-branch notes into that release's section the same way and
change no other section, so only released work enters its history.
When turning an rc heading into the final heading, change only the version,
so the date still records prep.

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

   For `publish-only`, resolve the supplied commit without changing main:
   ```bash
   release_commit=$(git rev-parse --verify '<release-commit>^{commit}')
   ```
   Stop if resolution fails. Keep this full SHA for the build, authorization
   and tag. Record whether `git merge-base --is-ancestor main "$release_commit"`
   returns 0 (yes) or 1 (no); stop on any other result. This selects the later
   merge, not whether publishing can proceed.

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

Read both version fields (`[project]` and `[tool.poetry]`). For `publish-only`,
read the committed file, because main may hold a different version:
```bash
git show "$release_commit:pyproject.toml"
```
For bump modes, read the working tree as before:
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

   For `publish-only`, also check the local and origin tags:
   ```bash
   git show-ref --verify --quiet "refs/tags/v<version>"
   git ls-remote --tags origin "refs/tags/v<version>"
   ```
   Proceed only if the local check returns 1 and the remote check succeeds with no tag,
   because an existing release tag must not be replaced.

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

## Step 2 — Bump version and join changelog notes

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
Follow **Release prep** to join and remove the notes using the new version.

## Step 3 — Build

**`publish-only`:** Build from a new, empty archive directory so main's later
work cannot enter the release:
```bash
release_build="$(mktemp -d)"
git archive --format=tar --output="$release_build/source.tar" "$release_commit"
tar -xf "$release_build/source.tar" -C "$release_build"
rm "$release_build/source.tar"
poetry -C "$release_build" build
publish_dist="$release_build/dist"
```

**Bump modes:** Build from the working tree:
```bash
rm -rf dist/
poetry build
publish_dist=dist
```

Stop on any command failure: "Build failed. Fix errors above before publishing."

List what was built:
```bash
ls "$publish_dist/"
```

If `publish-only` stops before upload succeeds, keep `$release_build` and its
Poetry venv to retry from Step 4. If you abandon the run, use Step 6's cleanup
commands instead, so temporary resources do not accumulate.

## Step 4 — Check

```bash
twine check "$publish_dist/"bees_md-<version>*
```

On failure, stop: "Twine check failed. Fix packaging errors above."

## Step 5 — Confirm release authorization

Show a summary:
```
Ready to publish:
  Package : bees-md <version>
  Files   : <list from publish_dist/>
  Target  : https://pypi.org/project/bees-md/
```

**`publish-only`:** Apply the project's release guide. For a release train,
require the recorded train go for this exact version and commit; an existing
go needs no new user confirmation. Without the required authorization, stop
before upload or tagging. Verify the train go names the full `release_commit`
SHA, the build archive came from it, and the working tree is still clean.
A changed commit needs fresh gates and authorization.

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
    --config-file "$bees_twine_config" "$publish_dist/"bees_md-<version>*
)
```

On failure, stop: "Upload failed. Output above."

After a `publish-only` upload succeeds, clean up its temporary build resources:
```bash
poetry -C "$release_build" env remove --all
rm -rf "$release_build"
```

## Step 7 — Commit and tag

**Bump modes only:** stage and commit the version, CHANGELOG.md and removed notes
together, so the release consumes its notes. `publish-only` skips this commit
and keeps the release commit from preflight.
Write the version-bump message to `<commit-message-file>`, ending it with the
committing agent's own attribution trailer, if it has one. Leave one blank line
before the trailer block.
```bash
git add pyproject.toml CHANGELOG.md changelog.d/
git commit --file '<commit-message-file>'
```

For a bump mode, set `release_commit` to the new commit's full SHA with
`git rev-parse HEAD` and verify HEAD still equals it. For both paths, verify the
working tree is clean, then create an annotated tag on the release commit:
```bash
git tag -a "v<version>" "$release_commit" -m "Release v<version>"
```
For `publish-only`, verify `git rev-parse "v<version>^{commit}"` equals
`release_commit`, because the tag must name the approved commit rather than main.

## Step 8 — Push to GitHub

**`publish-only`:** Push only the tag; main is merged after publishing:
```bash
git push origin "refs/tags/v<version>"
git ls-remote --tags origin "refs/tags/v<version>^{}"
```
Stop unless the remote's peeled tag SHA equals `release_commit`.

**Bump modes:**
```bash
git push origin main "v<version>"
```

On failure, stop: "Push failed. Output above."

## Step 9 — Create GitHub release

Create a GitHub release with auto-generated notes from merged PRs:

```bash
gh release create "v<version>" --verify-tag --title "v<version>" --generate-notes
```

On failure, warn but do not stop — the package is already published. Report: "Warning: GitHub release creation failed. Create manually at https://github.com/gabemahoney/bees/releases"

## Step 10 — Close resolved GitHub issues

Use only the release worker's ticket list: tickets merged between the previous
release tag and `release_commit`, so later work and older done tickets cannot
close issues in this release. You can identify ticket IDs from `Merge branch '<id>'`
subjects in `git log --merges --format=%s <previous-release-tag>..<release_commit>`.
Skip `Merge branch 'rel-*'` subjects, because they merge earlier releases rather
than identify tickets.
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

## Step 11 — Merge the release into main

**`publish-only` only.** On clean `main` in the main checkout, use `rel-<version>`.
If missing locally, fetch it before creating it from `origin/rel-<version>`,
so the remote-tracking ref is current:
```bash
git fetch origin "rel-<version>"
git branch "rel-<version>" "origin/rel-<version>"
```
Stop if neither exists or the branch tip differs from `release_commit`.
Record the branch point now, because merging changes it:
```bash
branch_point=$(git merge-base main "$release_commit")
```
Recheck whether main is an ancestor of `release_commit`, because it may have
moved since preflight. If it is, fast-forward:
```bash
git merge --ff-only "$release_commit"
```
Otherwise:
```bash
git merge --no-ff "rel-<version>" -m "Merge branch 'rel-<version>': release <version>"
```
Resolve only `pyproject.toml` conflicts: keep the release's version lines and
main's other changes, then complete the merge.
For any other conflict, run `git merge --abort`, then stop and report to the
Managing Intelligence, because only `pyproject.toml` conflicts have a defined resolution.

After the `--no-ff` merge completes, with or without a resolved `pyproject.toml`
conflict, remove any consumed notes still in HEAD and amend the merge, because
the next release would join them again (paths have no spaces):
```bash
for note in $(git log --format= --name-only --diff-filter=D "$branch_point..$release_commit" -- changelog.d | sort -u); do
  if git cat-file -e "HEAD:$note" 2>/dev/null; then
    git rm -- "$note"
  fi
done
git diff --cached --quiet || git commit --amend --no-edit
```
A fast-forward needs no removal or amend.
Then check:

- Both version fields in HEAD's `pyproject.toml` must equal `<version>`. Excluding
  version lines, changes shown by `git diff "$release_commit" HEAD -- pyproject.toml`
  must exactly match those in `git diff "$branch_point" HEAD^1 -- pyproject.toml`
  (main's changes since branching;
  `HEAD^1` is main before merging). For a fast-forward, the first diff must be empty.
- `git diff "$release_commit" HEAD -- CHANGELOG.md` must be empty, so released
  history matches the release commit.
- No path the removal loop's `git log` query prints may exist in HEAD, to catch
  skipped or failed removal.

For merge commits, repair only `pyproject.toml` deviations, amend and recheck;
never revert main's changes. Never edit CHANGELOG.md; consumed-note removal above
is the only note edit allowed during the merge, so released history stays intact.
Stop and report any other failed check, test or lint to the Managing
Intelligence, because the merge is unverified.
Refresh the Poetry install, then run the tests that read the version:
```bash
poetry install --extras serve
poetry run pytest tests/test_docs_cli_examples.py tests/test_integration_docs.py \
  tests/test_serve_deps.py tests/test_package_entry_point.py \
  tests/test_mcp_server_lifecycle.py tests/test_cli_sting.py
poetry run ruff check .
```
Push main only where the release guide and your task allow it.

## Step 12 — Tear down the release worktree and branch

**`publish-only` only.** Once checks pass, run `git worktree remove <release-worktree>`
if present (`--force` only for ignored files), then `git branch -d "rel-<version>"`.
Keep the remote branch. Use plain git.

## Step 13 — Install locally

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
