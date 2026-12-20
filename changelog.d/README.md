# Changelog notes

Write one note per ticket in `<ticket id>.md`, with the CHANGELOG entry under
its section label:

```markdown
Fixes:

- Describe the change (ticket id).
```

No change edits CHANGELOG.md; unreleased work stays in notes so merges cannot
place it under a shipped version. Release prep joins the notes by section label
under the release version and deletes them in the same commit, keeping this README.
