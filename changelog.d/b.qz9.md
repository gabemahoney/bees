Changes:

- `show-ticket` (MCP `show_ticket`) now resolves a ticket's reference entries concurrently, up to 8 at a time, instead of one after another, keeping results in entry order. Per-entry errors, timeouts and resolver process cleanup are unchanged; multi-ID calls still handle tickets one at a time (b.qz9, GH#66).
