# Bees 🐝

[![PyPI version](https://img.shields.io/pypi/v/bees-md?color=yellow)](https://pypi.org/project/bees-md/)
[![License: MIT](https://img.shields.io/badge/License-MIT-black.svg)](https://github.com/gabemahoney/bees/blob/main/LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-yellow.svg)](https://www.python.org/)

Bees is a ticket system for LLMs that stores tickets on disk as markdown. It's designed to be configurable for custom workflows.


## Usage

Use natural language to instruct your LLM to use Bees.
Follow the installation instructions then ask your LLM to create a `hive` which is where your tickets will live.
You are now ready to start using Bees.

## Features
🐝 **Hives allow custom workflows**
- Hives organize tickets into folders and allow custom status and hierarchy levels
- Each hive can have its own status types (e.g, a Bugs hive with `open`, `closed` and `verified`)
- Define levels and names of child hierarchies per hive (e.g, a Features hive with `Epics`, `Tasks` and `Subtasks`)

🐝 **Tickets are plain markdown files on disk**
- Human-readable and editable
- No database required
- Human-navigable `index.md` per hive (with optional Mermaid dependency graphs)
- Tickets can carry an optional integer priority
- Append or edit body text with `append-ticket-body` and `edit-ticket-body`, using `--ids ID` or `--ticket-id ID` for one ticket
- Use `append-ticket-body --line` (MCP `line: true`) for whole lines: add one newline before the chunk only if the nonempty body lacks one. Works with inline or file chunks; empty chunks are success no-ops. To continue a line from an earlier chunk, append without `--line` (the default joins exactly)
- To place text before later text, read the text to insert after with `show-ticket` (optionally `--match`), then use `edit-ticket-body` to replace that text with itself followed by the new lines
- Extract body text with `show-ticket --match REGEX` (MCP `show_ticket`'s `match`) while keeping the ticket fields

  `show-ticket` always returns the body (or `matches`). For fields without the body:

  ```bash
  bees execute-freeform-query --query-yaml '{stages: [[id=b.amx]], report: [ticket_status, tags]}'
  ```

  Caller patterns can match heading lines, or text from a chosen line up to the next line starting with chosen text or the body's end. The second uses a lazy match and lookahead; bees interprets no headings or sections:

  ```bash
  bees show-ticket --ids b.amx --match "(?-s:^#+ .*$)"
  bees show-ticket --ids b.amx --match "^## Progress.*?(?=^## |\Z)"
  ```

🐝 **Simple but powerful YAML query pipeline designed for your agent**
- Traverse parent/child and peer dependency relationships
- Filter by status, ticket type, tags, title, hive, parent, ID, and priority (e.g. `priority<=1`, `priority=none`)
- Return the ticket fields you choose (title, status, tags, ...) instead of bare IDs
- Terms in one stage AND together, so two different `id=` terms never match; use `id~` alternation for several known tickets:

  ```bash
  bees execute-freeform-query --query-yaml '{stages: [["id~^(b[.]aaa|b[.]bbb)$"]], report: [title, ticket_status]}'
  ```
- Save named queries for reuse across sessions

🐝 **Attach references to tickets in any format**
- Store paths to source documents you want to make available to LLMs reading the ticket
- Support for optional custom resolvers to transform references to actual content for calling LLMs

🐝 **Archives tickets based on a query you define**
- Archived tickets move to a `/cemetery` directory, excluded from normal operations and queries; `show-ticket`, `update-ticket`, `delete-ticket`, `append-ticket-body`, `edit-ticket-body`, `move-bee` and `clone` given an archived ID report its hive and file path
- Run manually or schedule automatic archival in HTTP server mode

🐝 **Every operation is available via CLI and MCP server (stdio or HTTP)**

## Installation

Install Bees with CLI and MCP support:

```bash
pipx install 'bees-md[serve]'
```

### CLI Context Injection

Install hooks so Claude Code receives the Bees ticket command reference at session start and before compaction:

```bash
bees setup claude cli
```

### MCP Server

Register Bees with Claude Code as a user-scoped stdio MCP server:

```bash
claude mcp add --transport stdio --scope user bees -- bees serve --stdio
```
