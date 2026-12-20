Behaviour changes:

- Stored references whose resolver the hive's allowlist excludes now show a per-entry error instead of being resolved, including after clone, `move-bee`, hand edits or a tightened allowlist. A missing `resolver` key, `default` and `file-path` now count as one name on write and read, so a `["file-path"]` allowlist no longer refuses entries without a resolver key (b.rqo).
