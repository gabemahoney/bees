Behaviour changes:

- MCP write tools now refuse an explicit `repo_root` that differs from the client's own root (live or remembered), returning `repo_root_mismatch` and writing nothing instead of silently writing to the client's root. Omit `repo_root` or open the client in the intended folder; reads and clients without an available root keep their existing behavior (b.imv, GH#65).
