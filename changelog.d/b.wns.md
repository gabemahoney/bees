Changes:

- `/publish publish-only <release-commit>` publishes a release version already committed on a release branch: it builds from an archive of that commit, tags it, then merges it into main, keeping main's newer changes. CONTRIBUTING describes this release-train path (b.wns).
