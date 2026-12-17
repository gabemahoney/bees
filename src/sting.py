"""Bees sting command — emits CLI reference in non-MCP sessions.

When invoked:
  1. Detect if CWD is in a bees-managed scope. No match → silent exit 0.
  2. Scan known Claude config locations for a bees MCP server entry.
     Match in global or current-project scope → MCP mode → silent exit 0.
  3. Otherwise print the plain-text CLI reference and exit 0.

A config file that cannot be loaded (malformed JSON, unreadable) is reported on
stderr and the command exits 1 with empty stdout. This runs as a session hook:
Claude Code never shows stderr from a hook that exits 0, but treats exit 1 as a
non-blocking error and shows the first stderr line, so the message names the
file and the problem on its first line. Session start still proceeds, and
nothing is injected into the session. Sting makes no config mutation, but loading
config can repair publication of an existing commit.
"""

import json
import logging
import re
import sys
import textwrap
from pathlib import Path

from .config import ConfigLoadError, find_matching_scope, load_global_config
from .query_parser import (
    MULTI_ID_QUERY_YAML,
    NON_REPORTABLE_FIELDS,
    PRIORITY_TERMS_HELP,
    QUERY_YAML_EXAMPLE,
    REPORT_QUERY_YAML_EXAMPLE,
    VALID_REPORT_FIELDS,
)
from .repo_utils import get_repo_root_from_path

logger = logging.getLogger(__name__)

# Matches "bees", "bees-mcp", "my_bees", but NOT "frisbees"
_BEES_PATTERN = re.compile(r"(?i)(?:^|[-_])bees(?:$|[-_])")

_CLI_REFERENCE = f"""\
You are in a bees-managed project; bees is a ticket management system.
Tickets are called bees. They are stored in directories called hives.
Bees support a tier hierarchy: bees are top-level tickets; child tiers (t1, t2, etc.)
are sub-tickets nested under a parent.
Use the bees CLI for all ticket operations.
All commands output JSON to stdout, including errors.
Exit 0 on success, exit 1 on error, exit 2 on usage/argument error.
Run bees <command> -h for full usage on any command.
Run bees --version (or -V) to print the installed bees-md version as JSON.

  create-ticket           Create: --ticket-type TYPE --title TEXT --hive NAME [--body TEXT | --body-file PATH]
  show-ticket             Retrieve: --ids ID [ID ...] [--match REGEX]; match extracts body text
  update-ticket           Update: --ids ID [ID ...] [--body TEXT | --body-file PATH]; batch mode for status/tags
  append-ticket-body      Append: (--ticket-id ID | --ids ID)
                          (--chunk TEXT | --chunk-file PATH) [--line] [--hive NAME]
  edit-ticket-body        Replace: (--ticket-id ID | --ids ID)
                          (--old TEXT | --old-file PATH) (--new TEXT | --new-file PATH) [--replace-all] [--hive NAME]
  delete-ticket           Delete: --ids ID [ID ...] [--hive NAME]; cascades to child subtrees
  execute-freeform-query  Run an ad-hoc YAML query pipeline
  execute-named-query     Run a saved named query
  add-named-query         Save a query for reuse
  list-named-queries      List all saved queries
  delete-named-query      Delete a saved query by name
  colonize-hive           Create and register a new hive
  list-hives              List all registered hives
  abandon-hive            Unregister a hive (files kept on disk)
  rename-hive             Rename a hive and optionally its folder on disk
  sanitize-hive           Validate and auto-fix malformed tickets in a hive
  get-types               Show allowed ticket types for all hives
  set-types               Configure tier hierarchy at global, repo, or hive scope
  get-status-values       Show configured status values at all scope levels
  set-status-values       Configure allowed statuses at global, repo, or hive scope
  set-resolver            Configure a named reference resolver
  get-resolvers           List configured reference resolvers
  generate-index          Generate index.md files for hives
  undertaker              Archive bee tickets to /cemetery
  move-bee                Move: --ids ID [ID ...] --hive NAME
  clone                   Copy a bee and its child subtree with fresh IDs: --bee-id ID [--hive NAME]
  update-config           Apply pending schema migrations to global config (--details for preview)

append-ticket-body and edit-ticket-body take --ids ID or --ticket-id ID (exactly one ID).
Passing both flags or several IDs is a usage error and writes nothing.
append-ticket-body requires one of --chunk or --chunk-file; combining them is a no-write usage error.
--chunk-file reads UTF-8 verbatim without a size cap; '-' reads stdin.
Appends concatenate exactly by default. With --line, add one newline before a nonempty
chunk only if the nonempty body lacks a final newline; nothing else is added or changed.
Works with --chunk and --chunk-file; empty chunks remain success no-ops.
To continue a line from an earlier chunk, append without --line.
To place text before later text, read the text to insert after with show-ticket (optionally
--match), then use edit-ticket-body to replace that text with itself followed by the new lines.
For literal body edits, use --old TEXT or --old-file PATH and --new TEXT or --new-file PATH.
File input is verbatim, nonblank and capped at 10000 characters per input; '-' reads stdin
on at most one side. Use --new '' to delete the matched text.

Match body text with one Python regex (MULTILINE and DOTALL; inline flags can override), e.g.
  bees show-ticket --ids b.amx --match "BEGIN.*?END"
Turn DOTALL off in a scoped group to match heading lines individually:
  bees show-ticket --ids b.amx --match "(?-s:^#+ .*$)"
Python rejects the global (?-s) form.
For text from a caller-chosen line up to the next line starting with caller-chosen text,
or the body's end, use a lazy match (.*?) and a lookahead ((?=...)), e.g.:
  bees show-ticket --ids b.amx --match "^## Progress.*?(?=^## |\\Z)"
These are caller patterns; bees interprets no headings or sections.
Each ticket returns matches instead of body: all non-empty, non-overlapping full match texts
in body order; other fields stay unchanged. Bodies are plain text, with no markup interpreted.
No non-empty matches omits that ticket with a per-ID invalid_argument error naming the pattern;
other IDs still return with status success (exit 0). An invalid regex or empty pattern fails
the request (invalid_argument, exit 1). Omit --match for full bodies (MCP match: null also works).
show-ticket always returns body (or matches). For one ticket's fields without its body,
use execute-freeform-query with an id= stage and report:
  bees execute-freeform-query --query-yaml '{{stages: [[id=b.amx]], report: [ticket_status, tags]}}'

Queries: pass --query-yaml as one single-quoted YAML flow-style argument, e.g.
  bees execute-freeform-query --query-yaml '{QUERY_YAML_EXAMPLE}'
  bees execute-freeform-query --query-yaml '{REPORT_QUERY_YAML_EXAMPLE}'
Terms in one stage AND together, so two different id= terms never match.
Use id~ alternation to select several known tickets, e.g.:
  bees execute-freeform-query --query-yaml '{MULTI_ID_QUERY_YAML}'
Without report, a query returns "ticket_ids". With report, it returns "tickets": one dict
per match with ticket_id plus the listed fields.
Reportable fields: {", ".join(sorted(VALID_REPORT_FIELDS))}
Not reportable: {", ".join(sorted(NON_REPORTABLE_FIELDS))}. Read them with show-ticket.
Priority search terms:
{textwrap.indent(PRIORITY_TERMS_HELP, "  ")}
Run bees execute-freeform-query -h for every search and graph term."""


def _key_matches_bees(key: str) -> bool:
    """Return True if the MCP server key matches the bees pattern."""
    return bool(_BEES_PATTERN.search(key))


def _has_bees_in_mcp_servers(mcp_servers: object) -> bool:
    """Return True if any key in mcp_servers dict matches the bees pattern."""
    if not isinstance(mcp_servers, dict):
        return False
    return any(_key_matches_bees(k) for k in mcp_servers)


def _detect_mcp(repo_root: Path) -> bool:
    """Scan the three Claude config locations for a bees MCP server entry.

    Returns True if bees MCP is configured for the global scope or for the
    current repo_root project scope.  A match scoped to a *different* project
    does NOT count.
    """
    home = Path.home()

    # --- Location 1 & 2: ~/.claude.json ---
    claude_json = home / ".claude.json"
    try:
        raw = claude_json.read_text(encoding="utf-8")
        data = json.loads(raw)

        # 1. Top-level mcpServers (global scope)
        if _has_bees_in_mcp_servers(data.get("mcpServers")):
            return True

        # 2. Per-project entry matching current repo root
        projects = data.get("projects")
        if isinstance(projects, dict):
            repo_root_str = str(repo_root)
            project_data = projects.get(repo_root_str)
            if isinstance(project_data, dict):
                if _has_bees_in_mcp_servers(project_data.get("mcpServers")):
                    return True
    except FileNotFoundError:
        pass
    except (json.JSONDecodeError, OSError):
        pass  # malformed or unreadable — skip silently

    # --- Location 3: <repo_root>/.mcp.json ---
    dot_mcp = repo_root / ".mcp.json"
    try:
        raw = dot_mcp.read_text(encoding="utf-8")
        data = json.loads(raw)
        if _has_bees_in_mcp_servers(data.get("mcpServers")):
            return True
    except FileNotFoundError:
        pass
    except (json.JSONDecodeError, OSError):
        pass

    # --- Location 4: ~/.claude/settings.json ---
    settings_json = home / ".claude" / "settings.json"
    try:
        raw = settings_json.read_text(encoding="utf-8")
        data = json.loads(raw)
        if _has_bees_in_mcp_servers(data.get("mcpServers")):
            return True
    except FileNotFoundError:
        pass
    except (json.JSONDecodeError, OSError):
        pass

    # --- Location 5: <repo_root>/.claude/settings.local.json ---
    settings_local = repo_root / ".claude" / "settings.local.json"
    try:
        raw = settings_local.read_text(encoding="utf-8")
        data = json.loads(raw)
        if _has_bees_in_mcp_servers(data.get("mcpServers")):
            return True
    except FileNotFoundError:
        pass
    except (json.JSONDecodeError, OSError):
        pass

    return False


def handle_sting(args):
    """Handle the `bees sting` command."""
    # Step 1 — Scope detection
    repo_root = get_repo_root_from_path(Path.cwd())
    try:
        global_config = load_global_config()
    except ConfigLoadError as e:
        print(f"bees sting: {e}", file=sys.stderr)
        sys.exit(1)
    matching_scope = find_matching_scope(repo_root, global_config)
    if matching_scope is None:
        sys.exit(0)

    # Step 2 — MCP detection
    if _detect_mcp(repo_root):
        sys.exit(0)

    # Step 3 — Output CLI reference
    print(_CLI_REFERENCE)
    sys.exit(0)
