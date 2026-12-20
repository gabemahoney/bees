Fixes:

- `start_watcher()` (`src/watcher.py`, PRD §20) now regenerates indexes after changes. Its debounced regeneration ran on a timer thread without the caller's repo root and failed with `repo_root not set in context` (b.ube).
