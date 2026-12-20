"""
MCP Server for Bees Ticket Management System

Provides FastMCP server infrastructure with tool registration for ticket operations.
This module owns the MCP adapter layer: resolving repo_root from context and
injecting it into the pure core functions.
"""

import functools
import inspect
import logging
import textwrap
import warnings
from pathlib import Path
from typing import Annotated, Any, Literal

from fastmcp import Context, FastMCP
from fastmcp.tools import FunctionTool
from pydantic import BeforeValidator, Field, WithJsonSchema
from pydantic.json_schema import PydanticJsonSchemaWarning
from pydantic_core import PydanticCustomError

from .config import (  # noqa: F401 - re-exported for test mocking
    CONFIG_ERRORS,
    check_queen_write_access,
    config_load_error_result,
    load_bees_config,
    load_global_config,
)
from .constants import BODY_MAX_LENGTH
from .mcp_clone_bee import _clone_bee
from .mcp_hive_ops import (
    _abandon_hive,
    _colonize_hive,
    _list_hives,
    _rename_hive,
    _sanitize_hive,
    colonize_hive_core,  # noqa: F401 - re-exported
)
from .mcp_hive_utils import scan_for_hive, validate_hive_path  # noqa: F401 - re-exported
from .mcp_index_ops import _generate_index
from .mcp_move_bee import _move_bee
from .mcp_query_ops import (
    _add_named_query,
    _delete_named_query,
    _execute_freeform_query,
    _execute_named_query,
    _list_named_queries,
)
from .mcp_resolver_ops import _get_resolvers, _set_resolver
from .mcp_roots import (  # noqa: F401 - re-exported
    check_repo_root_mismatch,
    get_client_repo_root,
    get_repo_root,
    resolve_repo_root,
)
from .mcp_ticket_ops import (
    _append_ticket_body,
    _create_ticket,
    _delete_ticket,
    _edit_ticket_body,
    _get_status_values,
    _get_types,
    _priority_error,
    _set_status_values,
    _set_types,
    _show_ticket,
    _update_ticket,
)
from .mcp_undertaker import _undertaker
from .migrations.runner import preview_pending_migrations, run_pending_migrations
from .query_parser import MULTI_ID_QUERY_YAML, PRIORITY_TERMS_HELP, VALID_REPORT_FIELDS
from .repo_context import repo_root_context
from .repo_utils import get_repo_root_from_path  # noqa: F401 - re-exported
from .version import get_version

# Ensure log directory exists
log_dir = Path.home() / ".bees"
log_dir.mkdir(exist_ok=True)

# Configure logging to file for MCP stdio compatibility
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    filename=log_dir / "mcp.log",
    filemode="a",
)
logger = logging.getLogger(__name__)

# Initialize FastMCP server
mcp = FastMCP(
    "bees",
    version=get_version(),
    instructions=(
        "IMPORTANT: When this MCP server is available, ALWAYS use these MCP tools "
        "instead of running `bees` CLI commands via Bash. MCP tools return structured "
        "data directly and are the preferred interface for all ticket and hive operations. "
        "Never invoke the `bees` CLI (e.g. `bees show`, `bees list`, `bees update`) when "
        "an equivalent MCP tool exists — use the tool instead."
    ),
)

# Server state
_server_running = False

# Sentinel for __UNSET__ pattern
_UNSET: Literal["__UNSET__"] = "__UNSET__"


# Priority as seen by pydantic vs. by the client. Pydantic gets ``Any`` so the value reaches
# the handler untouched (no coercion, no raw ValidationError) and the core's ``_priority_error``
# can answer a bad value with ``error_type: invalid_priority``. The advertised JSON schema stays
# exactly integer-or-null.
_PriorityParam = Annotated[Any, WithJsonSchema({"anyOf": [{"type": "integer"}, {"type": "null"}]})]


# update_ticket's Python default for priority: an object no JSON value can equal, so omitted is
# distinguishable from a client sending the text "__UNSET__" (which is an invalid priority).
_PRIORITY_OMITTED: Any = object()

# Keep omitted colonize metadata distinct from an explicit JSON null.
_COLONIZE_OMITTED: Any = object()

# Explicit null and empty lists still count as supplied dependency arguments.
_DEPENDENCY_OMITTED: Any = object()


def _tool_from_function(fn) -> FunctionTool:
    """Build a FunctionTool, silencing pydantic's note that the default is not JSON serializable.

    Object defaults track omitted arguments. Pydantic leaves these defaults out of the
    advertised schema, keeping nullable parameters optional without a null default.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", PydanticJsonSchemaWarning)
        return FunctionTool.from_function(fn)


def _null_text_to_none(value: Any) -> Any:
    """Map the exact text "null" to None; pass every other value through untouched.

    LLM tool-call layers can deliver JSON null as the text "null". Priority and
    dependency lists cannot be strings. Mirrors CLI JSON-null handling.
    """
    return None if isinstance(value, str) and value == "null" else value


# Normalize before list validation and alias resolution, retaining the array-or-null schema.
_DependencyParam = Annotated[list[str] | None, BeforeValidator(_null_text_to_none)]


def _inline_body_validator(param: str, file_param: str) -> BeforeValidator:
    """Give oversized strings an actionable schema error without changing the schema."""
    def validate(value: Any) -> Any:
        if isinstance(value, str) and len(value) > BODY_MAX_LENGTH:
            guidance = (
                f"Pass {file_param} with a file path to send it in one call without a size cap, "
                "or create/keep a stub and use append_ticket_body in chunks "
                f"of up to {BODY_MAX_LENGTH} characters each."
                if param == "body" else
                f"Pass {file_param} with a file path to append in one call without a size cap, "
                f"or split the text into several appends of up to {BODY_MAX_LENGTH} characters each."
            )
            raise PydanticCustomError(
                "string_too_long",
                f"{param} is {len(value)} characters, which exceeds the "
                f"{BODY_MAX_LENGTH} character inline cap. {guidance}",
            )
        return value

    return BeforeValidator(validate)


def _resolve_dependency_alias(short_name: str, long_name: str, short_value: Any, long_value: Any) -> Any:
    """Refuse duplicate spellings and map an omitted pair to the core update sentinel."""
    if short_value is not _DEPENDENCY_OMITTED:
        if long_value is not _DEPENDENCY_OMITTED:
            raise ValueError(f"{short_name} and {long_name} are mutually exclusive; pass only one")
        return short_value
    return _UNSET if long_value is _DEPENDENCY_OMITTED else long_value


def _inject_query_help(fn):
    """Fill the query help placeholders in a tool docstring from query_parser.

    The tool description is built from the docstring, so substituting here keeps the
    reportable fields, priority terms and multi-ID example single-sourced. Apply below @mcp.tool().
    A placeholder line keeps its indent; multi-line text is indented to match.
    """
    fields = textwrap.fill(", ".join(sorted(VALID_REPORT_FIELDS)), width=60, subsequent_indent="    ")
    replacements = {
        "@REPORTABLE_FIELDS@": fields,
        "@PRIORITY_TERMS_HELP@": PRIORITY_TERMS_HELP,
        "@MULTI_ID_QUERY_YAML@": MULTI_ID_QUERY_YAML,
    }
    lines = []
    for line in (fn.__doc__ or "").split("\n"):
        for token, text in replacements.items():
            if token in line:
                indent = line[: len(line) - len(line.lstrip())]
                first, *rest = text.split("\n")
                line = "\n".join([line.replace(token, first)] + [indent + extra for extra in rest])
        lines.append(line)
    fn.__doc__ = "\n".join(lines)
    return fn


def _config_errors_as_result(fn):
    """Return shared config-domain exceptions as structured error results.

    Catch CONFIG_ERRORS from synchronous and asynchronous tools and preserve their
    error_type, message and path through config_load_error_result(). The failed
    transaction commits none of its attempted config mutation; earlier external
    effects or completed migration hops may remain. Apply below @mcp.tool().
    """
    if inspect.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def async_wrapper(*args, **kwargs):
            try:
                return await fn(*args, **kwargs)
            except CONFIG_ERRORS as e:
                logger.error(f"{fn.__name__}: config operation failed: {e}")
                return config_load_error_result(e)

        return async_wrapper

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except CONFIG_ERRORS as e:
            logger.error(f"{fn.__name__}: config operation failed: {e}")
            return config_load_error_result(e)

    return wrapper


def _guard_queen_write(resolved_root: Path) -> dict | None:
    """Return permission_denied error dict if queen lacks write access, else None."""
    return check_queen_write_access(resolved_root, load_global_config())


def _read_file_content(param_name: str, path: str) -> str:
    """Read a file and return its UTF-8 decoded content.

    The BODY_MAX_LENGTH cap does NOT apply here — file-sourced content goes
    through a direct filesystem read, not the MCP JSON payload, so there is no
    transport-layer size constraint.  The cap is enforced only on inline
    ``body`` / ``chunk`` params via the JSON Schema ``maxLength`` annotation.

    Args:
        param_name: Name of the parameter (used in error messages, e.g. "body_file").
        path: Absolute or relative path to the file to read.

    Raises:
        ValueError: If path is "-", the file is not found, cannot be read, or
                    is not valid UTF-8.
    """
    if path == "-":
        raise ValueError(
            f"{param_name} does not support stdin ('-') in MCP context; pass the content inline instead"
        )
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except FileNotFoundError:
        raise ValueError(f"{param_name} file not found: {path}") from None
    except OSError as exc:
        raise ValueError(f"{param_name} could not read {path}: {exc}") from exc
    try:
        content = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{param_name} could not decode {path} as UTF-8: {exc}") from exc
    return content


# ── Server lifecycle ──────────────────────────────────────────────────────────

def start_server() -> dict[str, Any]:
    """
    Start the MCP server.

    Returns:
        dict: Server status information
    """
    global _server_running

    try:
        logger.info("Starting Bees MCP Server...")
        _server_running = True
        logger.info("Bees MCP Server started successfully")

        return {"status": "running", "name": "bees", "version": get_version()}
    except Exception as e:
        logger.error(f"Failed to start server: {e}")
        _server_running = False
        raise


def stop_server() -> dict[str, Any]:
    """
    Stop the MCP server.

    Returns:
        dict: Server status information
    """
    global _server_running

    try:
        logger.info("Stopping Bees MCP Server...")
        _server_running = False
        logger.info("Bees MCP Server stopped successfully")

        return {"status": "stopped", "name": "bees"}
    except Exception as e:
        logger.error(f"Failed to stop server: {e}")
        raise


def _health_check() -> dict[str, Any]:
    """
    Check the health status of the MCP server.

    Returns:
        dict: Health status including server state and readiness
    """
    return {
        "status": "healthy" if _server_running else "stopped",
        "server_running": _server_running,
        "name": "bees",
        "version": get_version(),
        "ready": _server_running,
    }


# ── Tool registrations (adapter layer) ───────────────────────────────────────

@mcp.tool()
def health_check() -> dict[str, Any]:
    """Check the health status of the MCP server."""
    return _health_check()


@_config_errors_as_result
async def create_ticket(
    ticket_type: str,
    title: str,
    hive: str,
    body: Annotated[str, Field(max_length=BODY_MAX_LENGTH), _inline_body_validator("body", "body_file")] = "",
    body_file: str | None = None,
    parent: str | None = None,
    children: list[str] | None = None,
    up_deps: _DependencyParam = _DEPENDENCY_OMITTED,
    down_deps: _DependencyParam = _DEPENDENCY_OMITTED,
    tags: list[str] | None = None,
    status: str | None = None,
    ctx: Context | None = None,
    repo_root: str | None = None,
    reference_materials: list[dict] | None = None,
    priority: _PriorityParam = None,
    up_dependencies: _DependencyParam = _DEPENDENCY_OMITTED,
    down_dependencies: _DependencyParam = _DEPENDENCY_OMITTED,
) -> dict[str, Any]:
    """Create a new ticket in a hive.

    For bodies longer than 10000 characters, create the ticket with a short
    stub body and then loop `append_ticket_body` to add the rest in chunks
    each no larger than 10000 characters. Oversized inline bodies will be
    refused by the input schema (`maxLength=10000` on `body`).

    Args:
        ticket_type: Tier type — "bee" (top-level) or a child tier by ID ("t1", "t2")
                     or friendly name ("Task", "Epic"). Use get_types to see configured tiers.
        title: Short title for the ticket.
        hive: Hive to create the ticket in. Use list_hives to see available hives.
        body: Optional markdown body. Must be at most 10000 characters; for
              longer bodies use a short stub here and loop `append_ticket_body`.
              Literal \\n and \\t sequences are expanded to a newline and tab.
              Mutually exclusive with body_file.
        body_file: Path to a file whose UTF-8 contents are used as the body.
                   Stored verbatim: escape sequences such as \\n are not interpreted.
                   Mutually exclusive with body. No size cap applies to file-sourced content.
        parent: Parent ticket ID. Required for child-tier tickets; omit for bees.
                The parent ticket's children field is updated automatically.
        children: Must be null or empty; non-empty lists return invalid_children without writing.
                  Create children separately with parent set to this ticket's ID.
        up_deps: Ticket IDs that must be resolved before this one. Alias: up_dependencies.
        down_deps: Ticket IDs that this one must be resolved before. Alias: down_dependencies.
        up_dependencies: Alias for up_deps; pass only one spelling per field.
        down_dependencies: Alias for down_deps; pass only one spelling per field.
                           Sending both spellings is refused before writing, even for null or [].
                           Null or the exact text "null" creates no dependencies with either spelling.
        tags: List of string tags.
        status: Freeform if no status_values are configured for the hive; otherwise must be
                one of the hive's configured values. Required when status_values are configured.
        reference_materials: Tracks external resources related to the ticket.
                             Only supported on bee (t0) tickets.
        priority: Optional integer priority; may be zero or negative. Null or omitted means
                  no priority. Only an integer or null is accepted; booleans, floats and
                  strings return error_type invalid_priority.

    """
    up_deps = _resolve_dependency_alias("up_deps", "up_dependencies", up_deps, up_dependencies)
    down_deps = _resolve_dependency_alias("down_deps", "down_dependencies", down_deps, down_dependencies)
    if body_file is not None and body != "":
        raise ValueError("body and body_file are mutually exclusive")
    if body_file is not None:
        body = _read_file_content("body_file", body_file)
    if ctx:
        resolved_root = await resolve_repo_root(ctx, repo_root)
    else:
        resolved_root = get_repo_root_from_path(Path.cwd())
    if ctx and (err := await check_repo_root_mismatch(resolved_root, repo_root)):
        return err
    if err := _guard_queen_write(resolved_root):
        return err
    with repo_root_context(resolved_root):
        return await _create_ticket(
            ticket_type=ticket_type,
            title=title,
            hive_name=hive,
            body=body,
            parent=parent,
            children=children,
            up_dependencies=None if up_deps == _UNSET else up_deps,
            down_dependencies=None if down_deps == _UNSET else down_deps,
            tags=tags,
            status=status,
            reference_materials=reference_materials,
            resolved_root=resolved_root,
            unescape_body=body_file is None,
            priority=_null_text_to_none(priority),
        )


@_config_errors_as_result
async def update_ticket(
    ticket_ids: str | list[str],
    title: str | None | Literal["__UNSET__"] = _UNSET,
    body: Annotated[
        Annotated[str, Field(max_length=BODY_MAX_LENGTH)] | None | Literal["__UNSET__"],
        _inline_body_validator("body", "body_file"),
    ] = _UNSET,
    body_file: str | None = None,
    up_deps: _DependencyParam = _DEPENDENCY_OMITTED,
    down_deps: _DependencyParam = _DEPENDENCY_OMITTED,
    tags: list[str] | None = _UNSET,  # type: ignore[assignment]
    add_tags: list[str] | None = None,
    remove_tags: list[str] | None = None,
    status: str | None | Literal["__UNSET__"] = _UNSET,
    reference_materials: list[dict] | None = _UNSET,  # type: ignore[assignment]
    ctx: Context | None = None,
    repo_root: str | None = None,
    hive: str | None = None,
    priority: _PriorityParam = _PRIORITY_OMITTED,  # sentinel; advertised schema stays integer-or-null, no default
    up_dependencies: _DependencyParam = _DEPENDENCY_OMITTED,
    down_dependencies: _DependencyParam = _DEPENDENCY_OMITTED,
) -> dict[str, Any]:
    """Update one or more existing tickets.

    Supports single update (ticket_ids as str) or batch update (ticket_ids as list[str]).
    Batch mode only allows status, priority, add_tags, and remove_tags — other fields return invalid_field.

    Per ticket: `tags` full replace first, then `remove_tags`, then `add_tags`.
    A tag in both `add_tags` and `remove_tags` ends up present.

    An archived ticket's ID gets an `archive_hints` entry with its hive and file path.

    For bodies longer than 10000 characters, update the ticket with a short
    stub body and then loop `append_ticket_body` to add the rest in chunks
    each no larger than 10000 characters. Oversized inline bodies will be
    refused by the input schema (`maxLength=10000` on `body`).

    Args:
        ticket_ids: Ticket ID to update, or list of IDs for batch update.
        title: New title (single mode only).
        body: New markdown body (single mode only). Must be at most 10000
              characters when provided as a string; for longer bodies use a
              short stub here and loop `append_ticket_body`.
              An empty string clears the body explicitly; null returns
              invalid_argument without writing. Omitted leaves it unchanged.
              Literal \\n and \\t sequences are expanded to a newline and tab.
              Mutually exclusive with body_file.
        body_file: Path to a file whose UTF-8 contents are used as the body
                   (single mode only). Mutually exclusive with body.
                   Stored verbatim: escape sequences such as \\n are not interpreted.
                   No size cap applies to file-sourced content.
                   Empty or whitespace-only content returns invalid_argument without writing;
                   use body="" to clear the body explicitly.
        up_deps: Full replacement list of blocking ticket IDs (single mode only). Alias: up_dependencies.
        down_deps: Full replacement list of dependent ticket IDs (single mode only). Alias: down_dependencies.
        up_dependencies: Alias for up_deps (single mode only); pass only one spelling per field.
        down_dependencies: Alias for down_deps (single mode only); pass only one spelling per field.
                           Sending both spellings is refused before writing, even for null or [].
                           For either spelling, null, the exact text "null" or [] clears the field;
                           omission keeps it unchanged.
        tags: Full replacement list of tags (single mode only).
        add_tags: Tags to add (single and batch).
        remove_tags: Tags to remove (single and batch).
        status: New status value (single and batch).
        reference_materials: New reference_materials data (single mode only). Only supported on bee tickets.
        hive: Optional hive name for faster lookup.
        priority: New integer priority, may be zero or negative (single and batch). Null clears
                  the priority; omitted leaves it unchanged. Only an integer or null is accepted;
                  booleans, floats and strings return error_type invalid_priority.

    """
    up_deps = _resolve_dependency_alias("up_deps", "up_dependencies", up_deps, up_dependencies)
    down_deps = _resolve_dependency_alias("down_deps", "down_dependencies", down_deps, down_dependencies)
    if body is None:
        return {
            "status": "error",
            "error_type": "invalid_argument",
            "message": 'Update body cannot be null. To clear the body explicitly, use body="".',
        }
    if body_file is not None and body != _UNSET:
        raise ValueError("body and body_file are mutually exclusive")
    if priority is _PRIORITY_OMITTED:
        priority = _UNSET
    else:
        # Sent explicitly: validate as a plain value, so the text "__UNSET__" is rejected.
        priority = _null_text_to_none(priority)
        if priority_err := _priority_error(priority):
            return priority_err
    if body_file is not None:
        body = _read_file_content("body_file", body_file)
        if body.strip() == "":
            return {
                "status": "error",
                "error_type": "invalid_argument",
                "message": (
                    "File-sourced update body is empty or whitespace-only. To clear the body explicitly, "
                    "use --body '' (CLI) or body=\"\" (MCP)."
                ),
            }
    if ctx:
        resolved_root = await resolve_repo_root(ctx, repo_root)
    else:
        resolved_root = get_repo_root_from_path(Path.cwd())
    if ctx and (err := await check_repo_root_mismatch(resolved_root, repo_root)):
        return err
    if err := _guard_queen_write(resolved_root):
        return err
    with repo_root_context(resolved_root):
        return await _update_ticket(
            ticket_ids=ticket_ids,
            title=title,
            body=body,
            up_dependencies=up_deps,
            down_dependencies=down_deps,
            tags=tags,
            add_tags=add_tags,
            remove_tags=remove_tags,
            status=status,
            reference_materials=reference_materials,
            hive_name=hive,
            resolved_root=resolved_root,
            unescape_body=body_file is None,
            priority=priority,
        )


# Register explicitly so non-serializable omission defaults produce no pydantic warning.
mcp.add_tool(_tool_from_function(create_ticket))
mcp.add_tool(_tool_from_function(update_ticket))


@mcp.tool()
@_config_errors_as_result
async def append_ticket_body(
    ticket_id: str,
    chunk: Annotated[
        str, Field(max_length=BODY_MAX_LENGTH), _inline_body_validator("chunk", "chunk_file"),
    ] | None = None,
    chunk_file: str | None = None,
    hive: str | None = None,
    ctx: Context | None = None,
    repo_root: str | None = None,
    line: bool = False,
) -> dict[str, Any]:
    """Append a chunk of text to the end of an existing ticket's body.

    Inline ``chunk`` values are capped at 10000 Unicode codepoints (not bytes,
    not lines) by the input schema.  To exceed this limit, pass a file path via
    ``chunk_file`` instead — file-sourced content is read directly from the
    filesystem and is not subject to the MCP payload cap.

    Use this tool to build up a ticket body in multiple calls. Call order
    is preserved exactly as submitted from a single caller: chunks are
    concatenated to the end of the current body in the order you invoke
    this tool, with no separator, newline or framing by default. With
    ``line: true``, add one newline before the chunk only when the body is
    nonempty and does not end with a newline; nothing else is added or changed.
    An empty body gets the chunk as is. No blank lines or trailing newline
    are added. To continue a line from an earlier chunk, omit ``line`` or
    set it to false. Empty ``chunk`` is a valid no-op success for an existing live
    ticket; archived targets remain missing.

    An archived ticket's ID gets an `archive_hints` entry with its hive and file path.

    Workflow: call `create_ticket` (or `update_ticket`) first, then loop
    `append_ticket_body` to add the rest. A nonempty append rewrites the
    ticket: supported frontmatter fields are retained, but unknown and
    deny-listed keys are dropped. An empty chunk leaves the existing live
    ticket file unchanged.

    To place text before later text, read the text to insert after with
    ``show_ticket`` (optionally ``match``), then use ``edit_ticket_body`` to
    replace that text with itself followed by the new lines.

    Args:
        ticket_id: The ticket whose body is being appended to.
        chunk: The text to append. May be the empty string. Must be at
               most 10000 characters. Literal \\n and \\t sequences are
               expanded to a newline and tab. Mutually exclusive with chunk_file.
        chunk_file: Path to a file whose UTF-8 contents are appended verbatim
                    (escape sequences such as \\n are not interpreted).
                    Mutually exclusive with chunk. No size cap applies to
                    file-sourced content.
        hive: Optional hive name for faster O(1) lookup.
        line: Append whole lines with chunk or chunk_file. Default false.
              Empty chunks remain no-ops.
    """
    if chunk is not None and chunk_file is not None:
        raise ValueError("chunk and chunk_file are mutually exclusive")
    if chunk is None and chunk_file is None:
        raise ValueError("Either chunk or chunk_file must be provided")
    if chunk_file is not None:
        chunk = _read_file_content("chunk_file", chunk_file)
    if ctx:
        resolved_root = await resolve_repo_root(ctx, repo_root)
    else:
        resolved_root = get_repo_root_from_path(Path.cwd())
    if ctx and (err := await check_repo_root_mismatch(resolved_root, repo_root)):
        return err
    if err := _guard_queen_write(resolved_root):
        return err
    with repo_root_context(resolved_root):
        return await _append_ticket_body(
            ticket_id=ticket_id,
            chunk=chunk,
            hive_name=hive,
            resolved_root=resolved_root,
            unescape_chunk=chunk_file is None,
            line=line,
        )


@mcp.tool()
@_config_errors_as_result
async def edit_ticket_body(
    ticket_id: str,
    old: Annotated[Any, WithJsonSchema({"type": "string", "maxLength": BODY_MAX_LENGTH})],
    new: Annotated[Any, WithJsonSchema({"type": "string", "maxLength": BODY_MAX_LENGTH})],
    replace_all: Annotated[Any, WithJsonSchema({"type": "boolean"})] = False,
    hive: str | None = None,
    ctx: Context | None = None,
    repo_root: str | None = None,
) -> dict[str, Any]:
    """Edit text inside a live ticket's body with exact find-and-replace.

    Use edit_ticket_body for plain-text find-and-replace of exact text you supply.
    Missing or ambiguous old text returns invalid_argument without writing.
    Each old/new argument is capped at 10000 characters; the total body is not.
    Text is literal: backslash escapes are not expanded. Send actual newlines
    for multiline matches. Empty new explicitly deletes the matched text.
    A detected file change before rename returns concurrent_modification;
    read the ticket again and retry. The guard is best-effort, not a filesystem CAS.
    Supported frontmatter fields are retained; rewrites drop unknown keys.
    As with priority validation, the core checks uncoerced inputs so invalid
    values return an invalid_argument result over both CLI and MCP.
    Archived targets keep ticket_not_found with an archive_hints entry naming
    their hive and file path; open the files directly. Archives remain read-only.

    Args:
        ticket_id: Target ticket ID; archived IDs return location hints.
        old: Nonempty exact text to find, at most 10000 characters.
        new: Literal replacement, at most 10000 characters; empty deletes.
        replace_all: Replace all non-overlapping occurrences; default requires one.
        hive: Optional hive name for lookup.
    """
    resolved_root = await resolve_repo_root(ctx, repo_root) if ctx else get_repo_root_from_path(Path.cwd())
    if ctx and (err := await check_repo_root_mismatch(resolved_root, repo_root)):
        return err
    if err := _guard_queen_write(resolved_root):
        return err
    with repo_root_context(resolved_root):
        return await _edit_ticket_body(ticket_id, old, new, replace_all, hive_name=hive, resolved_root=resolved_root)


@mcp.tool()
@_config_errors_as_result
async def delete_ticket(
    ticket_ids: str | list[str],
    ctx: Context | None = None,
    repo_root: str | None = None,
    hive: str | None = None,
) -> dict[str, Any]:
    """Delete one or more tickets and their child subtrees.

    Supports single delete (ticket_ids as str) or bulk delete (ticket_ids as list[str]).
    Deletion cascades — all child tickets are deleted along with the root.

    Dependency cleanup is controlled by the global config key
    ``delete_with_dependencies`` (boolean, default False).

    An archived ticket's ID gets an `archive_hints` entry with its hive and file path.

    Args:
        ticket_ids: Ticket ID to delete, or list of IDs for bulk delete.
        hive: Optional hive name for faster lookup.

    """
    if ctx:
        resolved_root = await resolve_repo_root(ctx, repo_root)
    else:
        resolved_root = get_repo_root_from_path(Path.cwd())
    if ctx and (err := await check_repo_root_mismatch(resolved_root, repo_root)):
        return err
    if err := _guard_queen_write(resolved_root):
        return err
    with repo_root_context(resolved_root):
        return await _delete_ticket(
            ticket_ids=ticket_ids,
            hive_name=hive,
            resolved_root=resolved_root,
        )


@mcp.tool()
@_config_errors_as_result
async def show_ticket(
    ticket_ids: list[str],
    ctx: Context | None = None,
    repo_root: str | None = None,
    match: Annotated[Any, WithJsonSchema({
        "anyOf": [{"type": "string"}, {"type": "null"}],
        "description": "Optional Python regex with MULTILINE and DOTALL enabled. "
                       "Use (?-s:^#+ .*$) to match heading lines with DOTALL off in that group. "
                       r"Use ^## Progress.*?(?=^## |\Z) for text from a caller-chosen line up to the next line "
                       "starting with caller-chosen text, or body end, using a lazy match and lookahead. "
                       "These are caller patterns; bees interprets no headings or sections. "
                       "Python rejects the global (?-s) form. Omitted or null returns the full body.",
    })] = None,
) -> dict[str, Any]:
    r"""Retrieve one or more tickets by ID.

    Always returns body (or matches). For fields without the body, use
    execute_freeform_query with an id= stage and report, e.g.:
        {stages: [[id=b.amx]], report: [ticket_status, tags]}

    Every ticket entry includes `priority`: the integer, or null when unset.
    Optional `match` is a Python regex with MULTILINE and DOTALL enabled. Use
    `(?-s:^#+ .*$)` to match heading lines with DOTALL off in that group;
    use `^## Progress.*?(?=^## |\Z)` for text from a caller-chosen line up to
    the next line starting with caller-chosen text, or the body's end, using
    a lazy match (.*?) and lookahead ((?=...)). These are caller patterns;
    bees interprets no headings or sections.
    Python rejects the global `(?-s)` form. Each ticket returns `matches` instead of `body`:
    all non-empty, non-overlapping full match texts in body order. Other fields
    are unchanged. Omitted or null match returns the full body. No non-empty
    matches omits that ticket and adds an invalid_argument error naming the
    pattern; other IDs still return with status success. Bodies are plain text;
    no markup is interpreted. The core validates uncoerced match values so an
    invalid regex, empty pattern or non-string value returns a structured
    status error, error_type invalid_argument tool result.
    Invalid-format IDs go to `errors` with `id`, `reason` and
    `error_type: invalid_ticket_id`, except matching archived Long-Form IDs and
    bare GUIDs, which stay in `errors` with `error_type: archived_ticket` and the
    hint message as `reason`; other IDs are still reported. Even an all-invalid
    call returns `status: success`.
    An archived ticket's ID gets an `archive_hints` entry with its hive and file path.
    When no hives are visible and a valid-format ID was looked up, an optional
    top-level `message` explains why; status and per-ID results stay unchanged.

    Args:
        ticket_ids: List of ticket IDs to retrieve (e.g., ["b.amx", "b.xyz"]).
        match: Optional Python regex with MULTILINE and DOTALL enabled. Use
            (?-s:^#+ .*$) to match heading lines with DOTALL off in that group.
            Use ^## Progress.*?(?=^## |\Z) for text from a caller-chosen line up to
            the next line starting with caller-chosen text, or body end, using
            a lazy match and lookahead. These are caller patterns; bees interprets
            no headings or sections.
            Python rejects the global (?-s) form. Omitted or null returns the full body.
    """
    if ctx:
        resolved_root = await resolve_repo_root(ctx, repo_root)
    else:
        resolved_root = get_repo_root_from_path(Path.cwd())
    with repo_root_context(resolved_root):
        return await _show_ticket(
            ticket_ids=ticket_ids,
            resolved_root=resolved_root,
            match=match,
        )


@mcp.tool()
@_config_errors_as_result
async def get_types(
    ctx: Context | None = None,
    repo_root: str | None = None,
) -> dict[str, Any]:
    """Shows allowed ticket types for all available hives."""
    if ctx:
        resolved_root = await resolve_repo_root(ctx, repo_root)
    else:
        resolved_root = get_repo_root_from_path(Path.cwd())
    with repo_root_context(resolved_root):
        return await _get_types(
            resolved_root=resolved_root,
        )


@mcp.tool()
@_config_errors_as_result
async def set_types(
    scope: str,
    ctx: Context | None = None,
    repo_root: str | None = None,
    hive: str | None = None,
    child_tiers: dict | None = None,
    unset: bool = False,
) -> dict[str, Any]:
    """Set or unset the ticket tier configuration at a given scope.

    Configures the tier hierarchy (e.g., t1 → t2 → t3) at global,
    repo_scope, or hive level.

    Args:
        scope: Target scope — "global", "repo_scope", or "hive".
        hive: Required when scope="hive".
        child_tiers: Dict mapping tier keys to [singular, plural] names.
                     e.g. {"t1": ["t1", "t1s"], "t2": ["t2", "t2s"]}
                     Pass {} for bees-only (no child tiers). Required unless unset=True.
        unset: If True, removes child_tiers from the target scope.
    """
    if ctx:
        resolved_root = await resolve_repo_root(ctx, repo_root)
    else:
        resolved_root = get_repo_root_from_path(Path.cwd())
    if ctx and (err := await check_repo_root_mismatch(resolved_root, repo_root)):
        return err
    if err := _guard_queen_write(resolved_root):
        return err
    if scope == "global":
        return await _set_types(
            scope="global",
            hive_name=None,
            child_tiers=child_tiers,
            unset=unset,
            resolved_root=None,
        )
    else:
        with repo_root_context(resolved_root):
            return await _set_types(
                scope=scope,
                hive_name=hive,
                child_tiers=child_tiers,
                unset=unset,
                resolved_root=resolved_root,
            )


@mcp.tool()
@_config_errors_as_result
async def set_status_values(
    scope: str,
    ctx: Context | None = None,
    repo_root: str | None = None,
    hive: str | None = None,
    status_values: list[str] | None = None,
    unset: bool = False,
) -> dict[str, Any]:
    """Set or unset the allowed status values at a given scope.

    Configures which status strings are valid for tickets at global, repo_scope,
    or hive level. If no status_values are configured, any string is accepted.

    Args:
        scope: Target scope — "global", "repo_scope", or "hive".
        hive: Required when scope="hive".
        status_values: List of allowed status strings (e.g., ["open", "in_progress", "closed"]).
                       Required unless unset=True.
        unset: If True, removes status_values from the target scope.
    """
    if ctx:
        resolved_root = await resolve_repo_root(ctx, repo_root)
    else:
        resolved_root = get_repo_root_from_path(Path.cwd())
    if ctx and (err := await check_repo_root_mismatch(resolved_root, repo_root)):
        return err
    if err := _guard_queen_write(resolved_root):
        return err
    if scope == "global":
        return await _set_status_values(
            scope="global",
            hive_name=None,
            status_values=status_values,
            unset=unset,
            resolved_root=None,
        )
    else:
        with repo_root_context(resolved_root):
            return await _set_status_values(
                scope=scope,
                hive_name=hive,
                status_values=status_values,
                unset=unset,
                resolved_root=resolved_root,
            )


@mcp.tool()
@_config_errors_as_result
async def get_status_values(
    ctx: Context | None = None,
    repo_root: str | None = None,
) -> dict[str, Any]:
    """Get the configured status values at all scope levels (global, repo_scope, and per-hive).

    Shows what is explicitly set at each level. Levels with nothing defined inherit from upper levels.
    """
    if ctx:
        resolved_root = await resolve_repo_root(ctx, repo_root)
    else:
        resolved_root = get_repo_root_from_path(Path.cwd())
    with repo_root_context(resolved_root):
        return await _get_status_values(
            resolved_root=resolved_root,
        )


@_config_errors_as_result
async def colonize_hive(
    name: str,
    path: str,
    child_tiers: dict[str, list] | None = None,
    scope: str | None = None,
    description: str | None = _COLONIZE_OMITTED,
    allowed_resolvers: list[str] | None = _COLONIZE_OMITTED,
    ctx: Context | None = None,
    repo_root: str | None = None,
) -> dict[str, Any]:
    """Create and register a new hive. A hive is a directory where a group of related tickets are stored.

    Always ask the user for the hive name and path if not explicitly provided.

    Args:
        name: Display name for the hive (e.g., "Back End"). Normalized internally.
        path: Absolute path where the hive will be created. Does not need to exist.
        child_tiers: Optional per-hive tier config. Defaults to the existing marker,
                     otherwise inherits from scope/global if omitted.
                     Pass {} for bees-only.
        scope: Optional scope pattern to register the hive under (e.g. /projects/**).
               When provided, the hive is placed under this explicit scope instead of
               the auto-detected scope for the repo root.
        description: Optional short description. Omission preserves the existing marker's
                     description; explicit null removes it, and an empty string clears the text.
        allowed_resolvers: Optional list of resolver names permitted for this hive.
                           Each name must be registered or built-in. Omission preserves the
                           existing marker's list; explicit null removes the restriction.
                           A new hive is unrestricted when omitted. [] denies all resolvers.
    """
    # Special colonize_hive fallback logic:
    # 1. With ctx, resolve the repo root via resolve_repo_root(ctx, repo_root):
    #    MCP Roots protocol first, then the explicit repo_root parameter
    # 2. If that raises (no roots and no repo_root, or list_roots() failed
    #    unexpectedly before repo_root was reached), use repo_root if given,
    #    else path-based detection from the hive path
    # 3. If the hive path is outside the root from 1 or 2, use path-based detection
    #    (validate_hive_path rejects a hive outside the repo root)
    # 4. Without ctx (direct Python calls), use repo_root if given, else the hive path
    hive_path = Path(path)

    if ctx:
        try:
            candidate_root = await resolve_repo_root(ctx, repo_root)
            logger.info(f"colonize_hive adapter: Resolved repo root: {candidate_root}")
        except Exception as e:
            logger.warning(f"colonize_hive adapter: Repo root resolution failed ({e}), using repo_root or hive path")
            candidate_root = Path(repo_root) if repo_root else get_repo_root_from_path(hive_path)
        if err := await check_repo_root_mismatch(candidate_root, repo_root):
            return err
        # Verify the hive path is within the candidate root
        try:
            hive_path.resolve(strict=False).relative_to(candidate_root.resolve())
            resolved_root = candidate_root
        except ValueError:
            # Hive path is outside the candidate root — use hive path
            logger.warning(
                f"colonize_hive adapter: Hive path {hive_path} outside repo root {candidate_root}, using hive path"
            )
            resolved_root = get_repo_root_from_path(hive_path)
    elif repo_root:
        resolved_root = Path(repo_root)
    else:
        resolved_root = get_repo_root_from_path(hive_path)

    if err := _guard_queen_write(resolved_root):
        return err

    return await _colonize_hive(
        name=name,
        path=path,
        child_tiers=child_tiers,
        repo_root=resolved_root,
        scope=scope,
        description=None if description is _COLONIZE_OMITTED else description,
        allowed_resolvers=None if allowed_resolvers is _COLONIZE_OMITTED else allowed_resolvers,
        description_explicitly_null=description is None,
        allowed_resolvers_explicitly_null=allowed_resolvers is None,
    )


mcp.add_tool(_tool_from_function(colonize_hive))


@mcp.tool()
@_config_errors_as_result
async def list_hives(
    ctx: Context | None = None,
    repo_root: str | None = None,
) -> dict[str, Any]:
    """List all available hives.

    Returns a merged union of hives from all matching scopes. Each hive entry
    includes a 'scope' field with the owning scope pattern.
    """
    if ctx:
        resolved_root = await resolve_repo_root(ctx, repo_root)
    else:
        resolved_root = get_repo_root_from_path(Path.cwd())
    with repo_root_context(resolved_root):
        return await _list_hives(resolved_root=resolved_root)


@mcp.tool()
@_config_errors_as_result
async def abandon_hive(
    hive: str,
    scope: str | None = None,
    ctx: Context | None = None,
    repo_root: str | None = None,
) -> dict[str, Any]:
    """Stop tracking a hive without deleting its ticket files.

    Removes the hive from the registry but leaves all files intact on disk.
    A scope left with no hives and no other settings is removed from the
    config. The hive can be re-registered later with colonize_hive.

    Args:
        hive: Display name or normalized name of the hive to abandon.
        scope: Exact scope pattern (config key) to abandon the hive from,
            instead of every scope matching the repo root. Works when the
            scope's folder is gone. The caller's root is still resolved
            (Roots, else repo_root) for the queen write check, so a client
            without Roots still passes repo_root.
    """
    if ctx:
        resolved_root = await resolve_repo_root(ctx, repo_root)
    else:
        resolved_root = get_repo_root_from_path(Path.cwd())
    if ctx and (err := await check_repo_root_mismatch(resolved_root, repo_root)):
        return err
    if err := _guard_queen_write(resolved_root):
        return err
    with repo_root_context(resolved_root):
        return await _abandon_hive(hive_name=hive, resolved_root=resolved_root, scope=scope)


@mcp.tool()
@_config_errors_as_result
async def rename_hive(
    old_name: str,
    new_name: str,
    rename_folder: bool = True,
    description: str | None = None,
    ctx: Context | None = None,
    repo_root: str | None = None,
) -> dict[str, Any]:
    """Rename a hive and optionally its folder on disk. Ticket IDs are not affected.

    Args:
        old_name: Current hive name.
        new_name: New hive name.
        rename_folder: If True (default), also renames the folder on disk to match the new normalized hive name.
        description: Optional new description for the hive.
    """
    if ctx:
        resolved_root = await resolve_repo_root(ctx, repo_root)
    else:
        resolved_root = get_repo_root_from_path(Path.cwd())
    if ctx and (err := await check_repo_root_mismatch(resolved_root, repo_root)):
        return err
    if err := _guard_queen_write(resolved_root):
        return err
    with repo_root_context(resolved_root):
        return await _rename_hive(
            old_name=old_name, new_name=new_name, resolved_root=resolved_root, rename_folder=rename_folder,
            description=description,
        )


@mcp.tool()
@_config_errors_as_result
async def sanitize_hive(
    hive: str,
    ctx: Context | None = None,
    repo_root: str | None = None,
) -> dict[str, Any]:
    """Validate and auto-fix malformed tickets in a hive.

    Returns a list of errors it cannot fix automatically — these will need to be
    resolved by you or the user.

    Args:
        hive: Display name or normalized name of the hive to sanitize.
    """
    if ctx:
        resolved_root = await resolve_repo_root(ctx, repo_root)
    else:
        resolved_root = get_repo_root_from_path(Path.cwd())
    if ctx and (err := await check_repo_root_mismatch(resolved_root, repo_root)):
        return err
    if err := _guard_queen_write(resolved_root):
        return err
    with repo_root_context(resolved_root):
        return await _sanitize_hive(hive_name=hive, resolved_root=resolved_root)


@mcp.tool()
@_inject_query_help
@_config_errors_as_result
async def add_named_query(
    name: str,
    query_yaml: str,
    scope: str = "global",
    ctx: Context | None = None,
    repo_root: str | None = None,
) -> dict[str, Any]:
    """Register a named query for reuse. See execute_freeform_query for query syntax.

    Terms in one stage AND together, so two different id= terms never match.
    Use id~ alternation to select several known tickets, e.g.:
        @MULTI_ID_QUERY_YAML@

    The query YAML may include an optional "report" key (list of field names).
    When present, execute_named_query will return "tickets" (list of dicts, one
    per match, holding ticket_id plus the listed fields) instead of "ticket_ids"
    (list of strings). ticket_id is always included and should not be listed.

    Reportable fields: @REPORTABLE_FIELDS@

    Not reportable: body, reference_materials — not available in query
        results; use show_ticket.

    Priority search terms (see execute_freeform_query):
        @PRIORITY_TERMS_HELP@

    Args:
        name: Name for the query (used to execute it later).
        query_yaml: YAML dict with a "stages" key and optional "report" key,
                    written on one line in YAML flow style.
                    Example: "{stages: [[type=bee, status=pupa], [children]]}"
                    With report: "{stages: [[type=bee, status=pupa]], report: [title, ticket_status]}"
        scope: Where to store the query — "global" (all repos) or "repo" (current repo only).
               Defaults to "global".
    """
    if ctx:
        resolved_root = await resolve_repo_root(ctx, repo_root)
    else:
        resolved_root = get_repo_root_from_path(Path.cwd())
    if ctx and (err := await check_repo_root_mismatch(resolved_root, repo_root)):
        return err
    if err := _guard_queen_write(resolved_root):
        return err
    with repo_root_context(resolved_root):
        return _add_named_query(name=name, query_yaml=query_yaml, scope=scope, resolved_root=resolved_root)


@mcp.tool()
@_config_errors_as_result
async def execute_named_query(
    query_name: str,
    ctx: Context | None = None,
    repo_root: str | None = None,
) -> dict[str, Any]:
    """Execute a registered named query by name.

    Queries are registered with add_named_query and stored as a dict with a
    "stages" key (and optional "report" key). See execute_freeform_query for
    the full query syntax and report projection reference.

    If the named query was registered with a "report" key, the response
    includes "tickets" (list of dicts). Otherwise it includes "ticket_ids"
    (list of strings).

    Successful results include an optional top-level `message` when the searched
    hive collection is empty, explaining why no hives are visible.

    Args:
        query_name: Name of the query to execute.
    """
    if ctx:
        resolved_root = await resolve_repo_root(ctx, repo_root)
    else:
        resolved_root = get_repo_root_from_path(Path.cwd())
    with repo_root_context(resolved_root):
        return await _execute_named_query(
            query_name=query_name,
            resolved_root=resolved_root,
        )


@mcp.tool()
@_inject_query_help
@_config_errors_as_result
async def execute_freeform_query(
    query_yaml: str,
    ctx: Context | None = None,
    repo_root: str | None = None,
) -> dict[str, Any]:
    r"""Execute a YAML query pipeline without saving it.

    The query must be a YAML dict with a "stages" key and an optional "report"
    key. Each stage is a list of terms. Stages execute sequentially — results
    from stage N are passed into stage N+1 as the working set to filter or
    traverse.

    Example (one line, YAML flow style):
        {stages: [[type=bee, status=pupa], [children]]}

    For one ticket's fields without its body, use an id= stage and report:
        {stages: [[id=b.amx]], report: [ticket_status, tags]}

    Double-quote a term that contains , [ ] { } : or #, e.g. ["title~p[0-4]"].
    Inside double quotes, write each regex backslash twice: ["title~\\[bug\\]"].

    Terms in one stage AND together, so two different id= terms never match.
    Use id~ alternation to select several known tickets, e.g.:
        @MULTI_ID_QUERY_YAML@

    Search stages — filter tickets (AND logic within stage):
        type=bee | type=t1 | type=t2 ...   exact match on ticket type
        status=<value>                      exact match on status
        title~<regex>                       regex match on title
        tag~<regex>                         regex match on any tag
        id=<ticket_id>                      exact match on ticket ID
        id~<regex>                          regex match on ticket ID (case-insensitive)
        parent=<ticket_id>                  exact match on parent
        guid=<guid>                         exact match on GUID
        hive=<name>                         match after normalizing display name or hive key
        hive~<regex>                        case-insensitive regex on normalized hive key

    hive= accepts any case and space/hyphen spellings. Unknown or out-of-scope
    names return hive_not_found with available hives, including in saved named
    and undertaker queries. hive~ with no match returns empty success.

    Successful results include an optional top-level `message` when the searched
    hive collection is empty, explaining why no hives are visible.

    Priority terms (search stages, AND logic with the other search terms):
        @PRIORITY_TERMS_HELP@

    Graph stages — traverse relationships from current result set:
        parent              get parent of each ticket
        children            get children of each ticket
        up_dependencies     get upstream blockers of each ticket
        down_dependencies   get downstream dependents of each ticket

    Report projection (optional):
        Add a "report" key with a list of field names to return structured
        ticket data instead of a plain ID list. ticket_id is always included
        automatically and should not be listed.

        Reportable fields: @REPORTABLE_FIELDS@

        Not reportable: body, reference_materials — not available in query
            results; use show_ticket.

        Example:
            {stages: [[type=bee, status=pupa]], report: [title, ticket_status]}

        Without report → response includes "ticket_ids" (list of strings).
        With report    → response includes "tickets" (list of dicts, one per
                         match, sorted by ticket_id). Unset fields come back
                         empty ([] or "") or null.

    Args:
        query_yaml: YAML dict with a "stages" key and optional "report" key,
                    written on one line in YAML flow style.
                    Example: "{stages: [[type=bee, status=pupa], [children]]}"
                    With report: "{stages: [[type=bee, status=pupa]], report: [title, ticket_status]}"
    """
    if ctx:
        resolved_root = await resolve_repo_root(ctx, repo_root)
    else:
        resolved_root = get_repo_root_from_path(Path.cwd())
    with repo_root_context(resolved_root):
        return await _execute_freeform_query(
            query_yaml=query_yaml,
            resolved_root=resolved_root,
        )


@mcp.tool()
@_config_errors_as_result
async def delete_named_query(
    name: str,
    ctx: Context | None = None,
    repo_root: str | None = None,
) -> dict[str, Any]:
    """Delete a named query by name. Searches all scopes (global first, then repo).

    Args:
        name: Name of the query to delete
    """
    if ctx:
        resolved_root = await resolve_repo_root(ctx, repo_root)
    else:
        resolved_root = get_repo_root_from_path(Path.cwd())
    if ctx and (err := await check_repo_root_mismatch(resolved_root, repo_root)):
        return err
    if err := _guard_queen_write(resolved_root):
        return err
    with repo_root_context(resolved_root):
        return _delete_named_query(name=name, resolved_root=resolved_root)


@mcp.tool()
@_config_errors_as_result
async def list_named_queries(
    ctx: Context | None = None,
    repo_root: str | None = None,
) -> dict[str, Any]:
    """List named queries accessible from the current repo scope and global."""
    if ctx:
        resolved_root = await resolve_repo_root(ctx, repo_root)
    else:
        resolved_root = get_repo_root_from_path(Path.cwd())
    with repo_root_context(resolved_root):
        return _list_named_queries(resolved_root=resolved_root)


@mcp.tool()
@_config_errors_as_result
async def generate_index(
    hive: str | None = None,
    ctx: Context | None = None,
    repo_root: str | None = None,
) -> dict[str, Any]:
    """Generate index.md pages for hives.

    Args:
        hive: Optional hive name. If omitted, generates for all hives.
    """
    if ctx:
        resolved_root = await resolve_repo_root(ctx, repo_root)
    else:
        resolved_root = get_repo_root_from_path(Path.cwd())
    if ctx and (err := await check_repo_root_mismatch(resolved_root, repo_root)):
        return err
    if err := _guard_queen_write(resolved_root):
        return err
    with repo_root_context(resolved_root):
        return await _generate_index(
            hive_name=hive,
            resolved_root=resolved_root,
        )


@mcp.tool()
@_config_errors_as_result
async def undertaker(
    hive: str,
    query_yaml: str | None = None,
    query_name: str | None = None,
    ctx: Context | None = None,
    repo_root: str | None = None,
) -> dict[str, Any]:
    """Archive bee tickets matching a query into the hive's /cemetery directory.

    Args:
        hive: Hive to operate on (required)
        query_yaml: YAML string for freeform query (mutually exclusive with query_name)
        query_name: Name of a registered query (mutually exclusive with query_yaml)

    To schedule automatic archiving (runs only under `bees serve --http`), add an
    undertaker_schedule block to the hive's entry in ~/.bees/config.json. Hives are
    nested under "scopes" -> <scope pattern> -> "hives":
        {
            "scopes": {
                "/path/to/repo": {
                    "hives": {
                        "example_hive": {
                            "path": "/path/to/hive",
                            "undertaker_schedule": {
                                "interval_seconds": 60,
                                "query_yaml": "{stages: [[status=finished]]}"
                            }
                        }
                    }
                }
            }
        }
    Use query_name instead of query_yaml to reference a named query.
    """
    if ctx:
        resolved_root = await resolve_repo_root(ctx, repo_root)
    else:
        resolved_root = get_repo_root_from_path(Path.cwd())
    if ctx and (err := await check_repo_root_mismatch(resolved_root, repo_root)):
        return err
    if err := _guard_queen_write(resolved_root):
        return err
    with repo_root_context(resolved_root):
        return await _undertaker(
            hive_name=hive,
            query_yaml=query_yaml,
            query_name=query_name,
            resolved_root=resolved_root,
        )


@mcp.tool()
@_config_errors_as_result
async def move_bee(
    bee_ids: list[str],
    hive: str,
    force: bool = False,
    ctx: Context | None = None,
    repo_root: str | None = None,
) -> dict[str, Any]:
    """Move bee tickets to a different hive.

    Only bee tickets can be moved. Cemetery is never a valid destination — use undertaker instead.

    An archived ticket's ID gets an `archive_hints` entry with its hive and file path.

    Args:
        bee_ids: Bee ticket IDs to move (e.g., ["b.amx", "b.x4f"]).
        hive: Friendly or normalized name of the destination hive (e.g., "Back End" or "back_end").
        force: When True, skip cross-hive compatibility checks (bypass status/tier mismatch errors).

    """
    if ctx:
        resolved_root = await resolve_repo_root(ctx, repo_root)
    else:
        resolved_root = get_repo_root_from_path(Path.cwd())
    if ctx and (err := await check_repo_root_mismatch(resolved_root, repo_root)):
        return err
    if err := _guard_queen_write(resolved_root):
        return err
    with repo_root_context(resolved_root):
        return await _move_bee(
            bee_ids=bee_ids,
            destination_hive=hive,
            force=force,
            resolved_root=resolved_root,
        )


@mcp.tool()
@_config_errors_as_result
async def clone_bee(
    bee_id: str,
    hive: str | None = None,
    force: bool = False,
    ctx: Context | None = None,
    repo_root: str | None = None,
) -> dict[str, Any]:
    """Clone a bee ticket and its entire subtree.

    Creates a deep copy with fresh IDs. Cross-references within the cloned
    tree are remapped to the new IDs; references to tickets outside the
    tree are copied as-is.

    An archived ticket's ID gets an `archive_hints` entry with its hive and file path.

    Args:
        bee_id: Bee ticket ID to clone (e.g. b.amx, b. prefix required).
        hive: Destination hive name. Defaults to source hive.
        force: Skip compatibility check for cross-hive clones.

    Returns:
        {"status": "success", "ticket_id": "<new-id>", "written": N, "failed": [...]}
    """
    if ctx:
        resolved_root = await resolve_repo_root(ctx, repo_root)
    else:
        resolved_root = get_repo_root_from_path(Path.cwd())
    if ctx and (err := await check_repo_root_mismatch(resolved_root, repo_root)):
        return err
    if err := _guard_queen_write(resolved_root):
        return err
    with repo_root_context(resolved_root):
        return await _clone_bee(
            bee_id=bee_id,
            destination_hive=hive,
            force=force,
            resolved_root=resolved_root,
        )


@mcp.tool()
@_config_errors_as_result
def set_resolver(
    name: str,
    path: str | None = None,
    timeout: float | None = None,
    unset: bool = False,
) -> dict[str, Any]:
    """Register, update, or remove a named resolver in the global registry.

    In register/update mode (unset=False): registers the script at *path* under
    *name*, extracting the RESOLVER CONVENTION section from its module docstring
    automatically. The *path* must exist on disk.

    In unset mode (unset=True): removes *name* from the registry. Fails if the
    resolver is still referenced by any hive's allowed_resolvers.

    The name "default" is reserved and cannot be used.

    Args:
        name: Resolver name. Cannot be "default".
        path: Absolute path to the resolver script. Required unless unset=True.
        timeout: Optional timeout in seconds for this resolver.
        unset: If True, remove the resolver instead of registering/updating it.
    """
    return _set_resolver(name=name, path=path, timeout=timeout, unset=unset)


@mcp.tool()
@_config_errors_as_result
def get_resolvers() -> dict[str, Any]:
    """Return all registered resolvers plus the built-in default.

    Each entry includes: name, path, timeout, convention, built_in.
    The "default" entry (built_in=True) is always first and represents the
    inline resolver used when no custom resolver is configured for a hive.
    """
    return _get_resolvers()


@mcp.tool()
@_config_errors_as_result
def update_config(details_only: bool = False) -> dict[str, Any]:
    """Apply pending schema migrations to the global bees configuration.

    When details_only=True, returns a preview of pending migrations without
    applying them. No confirmation is required for details_only=True.

    IMPORTANT: When details_only=False, you MUST ask the user for explicit
    confirmation before calling this tool. This tool modifies the global bees
    configuration. It is safe to run when migrations are already up to date
    (it will be a no-op), but it writes to disk and should not be called
    without user awareness.

    Applies all pending migration hops from the migration manifest to the
    global config file (~/.bees/config.json), persisting schema_version after
    each successful hop so that partial failures leave the config at the last
    successfully applied version.

    No repo_root or hive context is required — this operates on the global
    bees config only.

    Args:
        details_only: If True, return pending migration info without applying
            anything. Defaults to False.

    Returns:
        When details_only=True with no pending migrations:
            {"status": "success", "message": "Config is up to date (version X). No pending migrations.",
             "current_version": "<current>", "pending_hops": []}
        When details_only=True with pending migrations:
            {"status": "success", "current_version": "<current>",
             "pending_hops": [{"from_version": "...", "to_version": "...", "description": "..."}]}
        On success with no pending migrations (details_only=False):
            {"status": "success", "message": "Already up to date", "version": "<current>"}
        On success with applied migrations (details_only=False):
            {"status": "success", "message": "Applied N migration(s)",
             "applied_hops": [{"from_version": "...", "to_version": "..."}],
             "final_version": "<new_version>"}
    """
    if details_only:
        return preview_pending_migrations()
    return run_pending_migrations()


if __name__ == "__main__":
    logger.info("Running Bees MCP Server directly")
    start_server()
    mcp.run(show_banner=False)
