# Changelog notes

Write one note per ticket in `<ticket id>.md`; it may hold several labels,
each on its own line followed by its entries, so a ticket's changes stay together:

```markdown
Fixes:

- Describe the change (ticket id).
```

No change edits CHANGELOG.md; unreleased work stays in notes so merges cannot
place it under a shipped version. Release prep joins the notes by section label
under the release version and deletes them in the same commit, keeping this README.

Make a soak fix on a branch off `rel-<version>`, which the Managing Intelligence
names as its base, and merge it into the release branch only, reaching main
through the release merge, so its note ships with it.
You may `git cherry-pick` a fix onto a branch off `rel-<version>`.
Never cherry-pick a commit carrying a note between main and a release branch,
because that can join the note twice.
A ticket branch whose fix already shipped through the release branch deletes
its note before merging into main, so the next release cannot list it again.
