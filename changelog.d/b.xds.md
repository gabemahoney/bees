Fixes:

- `start_watcher()`'s no-hives error now names the repo root and the config bees read (`No hives configured for '<repo root>' in <config>. Cannot start watcher.`) instead of always `~/.bees/config.json` (b.xds).
