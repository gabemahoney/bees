Fixes:

- Over-cap inline `body`, `chunk`, `old` and `new` refusals (CLI and MCP) now state the length and the 10000-character inline cap and name the uncapped route: `--body-file`/`body_file` (or a stub plus appends) for create and update, `--chunk-file`/`chunk_file` or split appends for append, and split edits or `update-ticket --body-file`/`update_ticket` `body_file` for `edit-ticket-body`. Error types are unchanged; MCP `update_ticket` no longer adds a stray `literal_error` (b.qmw, GH#68).
