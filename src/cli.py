"""CLI entry point for the bees ticket management system.

All commands write JSON to stdout. Exit codes:
  0 = success (result["status"] == "success")
  1 = known error (result["status"] == "error")
  2 = usage/argument error
"""

import argparse
import asyncio
import json
import logging
import re
import sys
import textwrap
from contextlib import contextmanager
from contextvars import ContextVar
from functools import partial
from pathlib import Path
from typing import NoReturn

from .config import (
    CONFIG_ERRORS,
    GLOBAL_SCHEMA_VERSION,
    check_queen_write_access,
    config_label,
    config_load_error_result,
    load_global_config,
    set_config_path,
    set_test_config_override,
)
from .constants import BODY_MAX_LENGTH
from .mcp_clone_bee import _clone_bee
from .mcp_hive_ops import _abandon_hive, _list_hives, _rename_hive, _sanitize_hive, colonize_hive_core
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
from .mcp_ticket_ops import (
    _append_ticket_body,
    _create_ticket,
    _delete_ticket,
    _edit_ticket_body,
    _get_status_values,
    _get_types,
    _set_status_values,
    _set_types,
    _show_ticket,
    _update_ticket,
)
from .mcp_undertaker import _undertaker
from .migrations.runner import preview_pending_migrations, run_pending_migrations
from .query_parser import (
    MULTI_ID_QUERY_YAML,
    NON_REPORTABLE_FIELDS,
    PRIORITY_TERMS_HELP,
    QUERY_YAML_EXAMPLE,
    REPORT_QUERY_YAML_EXAMPLE,
    VALID_REPORT_FIELDS,
)
from .repo_context import repo_root_context
from .repo_utils import get_repo_root_from_path
from .serve_deps import check_serve_dependencies, format_serve_dependency_message
from .setup_claude import handle_setup_claude_cli
from .sting import handle_sting
from .version import get_version

logger = logging.getLogger(__name__)

# Sentinel for update-ticket: absent flag = "do not change"
_UNSET = "__UNSET__"

# Subparsers create separate namespaces, but share one command's option occurrences.
_seen_options: ContextVar[set[str] | None] = ContextVar("bees_seen_options", default=None)


@contextmanager
def _option_parse_scope():
    token = _seen_options.set(set()) if _seen_options.get() is None else None
    try:
        yield
    finally:
        if token is not None:
            _seen_options.reset(token)


class _SingleUseAction(argparse.Action):
    """Store a value or boolean constant, rejecting a second use of the option."""

    def __call__(self, parser, namespace, values, option_string=None):
        seen = _seen_options.get()
        if seen is None:
            raise RuntimeError("option action invoked outside a parse scope")
        if option_string is not None:
            if seen.intersection(self.option_strings):
                parser.error(f"argument {option_string}: may be given only once")
            seen.update(self.option_strings)
        setattr(namespace, self.dest, self.const if self.nargs == 0 else values)


def _add_single_use_argument(add_argument, *args, **kwargs):
    action = kwargs.get("action", "store")
    if action in ("store", "store_true", "store_false"):
        kwargs["action"] = _SingleUseAction
        if action != "store":
            value = action == "store_true"
            kwargs.update(nargs=0, const=value)
            kwargs.setdefault("default", not value)
    return add_argument(*args, **kwargs)


class BeesArgumentParser(argparse.ArgumentParser):
    """Parse exact, single-use options and write usage errors as JSON to stdout."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)

    def add_argument(self, *args, **kwargs):
        return _add_single_use_argument(super().add_argument, *args, **kwargs)

    def add_argument_group(self, *args, **kwargs):
        group = super().add_argument_group(*args, **kwargs)
        group.add_argument = partial(_add_single_use_argument, group.add_argument)
        return group

    def add_mutually_exclusive_group(self, **kwargs):
        group = super().add_mutually_exclusive_group(**kwargs)
        group.add_argument = partial(_add_single_use_argument, group.add_argument)
        return group

    def parse_args(self, args=None, namespace=None):
        with _option_parse_scope():
            return super().parse_args(args, namespace)

    def parse_known_args(self, args=None, namespace=None):
        with _option_parse_scope():
            return super().parse_known_args(args, namespace)

    def error(self, message):
        json.dump({"status": "error", "error_type": "usage_error", "message": message}, sys.stdout)
        print()
        sys.exit(2)


class _VersionAction(argparse.Action):
    """Print the installed version as a JSON success object on stdout and exit 0.

    Replaces argparse's plain-text action="version" to honor the CLI's JSON-on-stdout contract.
    """

    def __init__(self, option_strings, dest=argparse.SUPPRESS, default=argparse.SUPPRESS, help=None):
        super().__init__(option_strings=option_strings, dest=dest, default=default, nargs=0, help=help)

    def __call__(self, parser, namespace, values, option_string=None):
        _output_result({"status": "success", "version": get_version()})


def parse_json_arg(value, arg_name):
    """Parse a JSON string argument. 'null' -> None."""
    if value == "null":
        return None
    try:
        return json.loads(value)
    except json.JSONDecodeError as exc:
        raise argparse.ArgumentTypeError(f"Invalid JSON for {arg_name}: {value}") from exc


# ---------------------------------------------------------------------------
# Shared handler helpers
# ---------------------------------------------------------------------------

def _output_result(result: dict) -> None:
    """Write JSON result to stdout and exit with appropriate code."""
    json.dump(result, sys.stdout)
    print()
    sys.exit(0 if result.get("status") == "success" else 1)


def _parse_string_list_arg(value: str, arg_name: str) -> list[str] | None:
    """Parse a JSON list of strings or null before invoking a write operation."""
    parsed = parse_json_arg(value, arg_name)
    if parsed is not None and not (
        isinstance(parsed, list) and all(isinstance(item, str) for item in parsed)
    ):
        _output_result({
            "status": "error",
            "error_type": "invalid_argument",
            "message": f"{arg_name} must be a list of strings or null",
        })
    return parsed


def _run_in_repo(coro, root: Path | None = None) -> dict:
    """Resolve repo root, set context, and run an async coroutine."""
    resolved = root if root is not None else get_repo_root_from_path(Path.cwd())
    with repo_root_context(resolved):
        return asyncio.run(coro)


def _guard_queen_write_cli(root: Path) -> bool:
    """Output permission_denied and return True if queen lacks write access."""
    if write_err := check_queen_write_access(root, load_global_config()):
        _output_result(write_err)
        return True
    return False


_PRIORITY_LITERAL = re.compile(r"-?[0-9]+")


def _parse_priority_arg(value: str) -> tuple[bool, int | None]:
    """Parse a ``--priority`` value: a strict integer literal or ``null``.

    Accepts an optional ``-`` followed by digits (so ``-3``, ``0``, ``007``) or the
    word ``null``. Rejects everything else (``+3``, ``1.5``, ``true``, ``abc``, blanks).

    Returns:
        (ok, parsed): ``(True, int)`` for a literal, ``(True, None)`` for ``null``,
        ``(False, None)`` for an invalid value.
    """
    if value == "null":
        return True, None
    if _PRIORITY_LITERAL.fullmatch(value):
        return True, int(value)
    return False, None


def _invalid_priority_result(value: str) -> dict:
    """Build the ``invalid_priority`` error result for a bad ``--priority`` value."""
    return {
        "status": "error",
        "error_type": "invalid_priority",
        "message": f"Invalid priority {value!r}: priority must be an integer or null",
    }


def _reject_oversized_body_cli(arg_name: str, value: str) -> None:
    """Reject body/chunk values that exceed the BODY_MAX_LENGTH cap.

    Shared by ``handle_append_ticket_body`` (for ``--chunk``) and
    ``handle_create_ticket`` / ``handle_update_ticket`` (for ``--body``).
    Mirrors the MCP-side ``maxLength=BODY_MAX_LENGTH`` schema enforcement so
    the CLI surface returns the same kind of structured rejection without
    invoking the core ticket I/O path.

    On oversized input: write a single-line error to stderr that names the
    offending flag, the cap (10000), the actual size, and points the caller
    at the corresponding uncapped file flag first, then chunked appends. Then exit
    non-zero. On in-bounds input: return without side effects.
    """
    if len(value) <= BODY_MAX_LENGTH:
        return
    if arg_name == "--body":
        guidance = (
            "Use --body-file PATH to send the body in one call without a size cap, "
            "or create/keep a stub and use 'bees append-ticket-body --ticket-id <id> "
            f"--chunk <text>' in chunks of up to {BODY_MAX_LENGTH} characters each."
        )
    else:
        guidance = (
            "Use 'bees append-ticket-body --ticket-id <id> --chunk-file PATH' "
            "to append in one call without a size cap, "
            f"or split the text into several appends of up to {BODY_MAX_LENGTH} characters each."
        )
    print(
        f"Error: {arg_name} is {len(value)} characters, which exceeds the "
        f"{BODY_MAX_LENGTH} character inline cap. {guidance}",
        file=sys.stderr,
    )
    sys.exit(1)


def _read_body_file_arg(arg_name: str, path: str) -> str:
    """Read literal UTF-8 text for a CLI file-input flag.

    Behavior:
      - ``path == "-"``: decode raw ``sys.stdin.buffer`` bytes as strict UTF-8,
        regardless of the text stream's configured encoding or error policy.
      - File-not-found, OS/permission error, and UTF-8 decode error each
        raise ``ValueError`` naming ``arg_name`` and the path or stdin,
        never the contents. Callers emit JSON ``invalid_argument`` errors
        on stdout through ``_output_result`` (empty stderr, exit 1).
      - Otherwise return the decoded UTF-8 contents verbatim. No length
        check, trimming, or normalization is performed. Create, update and
        append allow uncapped file input; edit retains its per-input cap.
      - Create, update and append must also pass ``unescape_body=False`` /
        ``unescape_chunk=False`` to the core so literal ``\\n`` / ``\\t``
        sequences in the file are stored as-is, not expanded.
    """
    if path == "-":
        try:
            return sys.stdin.buffer.read().decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise ValueError(f"{arg_name} could not decode stdin as UTF-8 ({path}): {exc}") from None
        except OSError as exc:
            raise ValueError(f"{arg_name} could not read stdin ({path}): {exc}") from None
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except FileNotFoundError:
        raise ValueError(f"{arg_name} file not found: {path}") from None
    except OSError as exc:
        raise ValueError(f"{arg_name} could not read {path}: {exc}") from None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{arg_name} could not decode {path} as UTF-8: {exc}") from None


def _configure_file_logging() -> Path:
    """Redirect root logger to ~/.bees/mcp.log (file-only). Returns log path."""
    log_path = _serve_log_path()
    log_path.parent.mkdir(exist_ok=True)
    root_logger = logging.getLogger()
    for handler in root_logger.handlers[:]:
        root_logger.removeHandler(handler)
    file_handler = logging.FileHandler(log_path, mode="a")
    file_handler.setFormatter(
        logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
    )
    root_logger.addHandler(file_handler)
    root_logger.setLevel(logging.INFO)
    return log_path


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------

def handle_create_ticket(args):
    root = get_repo_root_from_path(Path.cwd())
    if _guard_queen_write_cli(root):
        return
    priority = None
    if args.priority is not None:
        ok, priority = _parse_priority_arg(args.priority)
        if not ok:
            _output_result(_invalid_priority_result(args.priority))
            return
    if args.body_file is not None:
        try:
            args.body = _read_body_file_arg("--body-file", args.body_file)
        except ValueError as exc:
            _output_result({"status": "error", "error_type": "invalid_argument", "message": str(exc)})
            return
    if args.body is not None and args.body_file is None:
        _reject_oversized_body_cli("--body", args.body)
    parsed_reference_materials = (
        parse_json_arg(args.reference_materials, "--reference-materials")
        if args.reference_materials is not None else None
    )
    if parsed_reference_materials is not None and not (
        isinstance(parsed_reference_materials, list)
        and all(isinstance(item, dict) for item in parsed_reference_materials)
    ):
        _output_result({"status": "error", "error_type": "invalid_argument", "message": "reference_materials must be a list of dicts or null"})  # noqa: E501
        return
    result = _run_in_repo(
        _create_ticket(
            ticket_type=args.ticket_type,
            title=args.title,
            hive_name=args.hive,
            body=args.body or "",
            parent=args.parent,
            children=_parse_string_list_arg(args.children, "--children") if args.children is not None else None,
            up_dependencies=_parse_string_list_arg(args.up_deps, "--up-deps") if args.up_deps is not None else None,
            down_dependencies=(
                _parse_string_list_arg(args.down_deps, "--down-deps") if args.down_deps is not None else None
            ),
            tags=_parse_string_list_arg(args.tags, "--tags") if args.tags is not None else None,
            status=args.status,
            reference_materials=parsed_reference_materials,
            resolved_root=root,
            unescape_body=args.body_file is None,
            priority=priority,
        ),
        root=root,
    )
    _output_result(result)


def handle_show_ticket(args):
    root = get_repo_root_from_path(Path.cwd())
    with repo_root_context(root):
        result = asyncio.run(_show_ticket(ticket_ids=args.ids, resolved_root=root, match=args.match))
    _output_result(result)


def handle_update_ticket(args):
    if args.parent is not _UNSET:
        _output_result({"status": "error", "error_type": "parent_immutable", "message": "parent cannot be changed after ticket creation"})  # noqa: E501
        return

    root = get_repo_root_from_path(Path.cwd())
    if _guard_queen_write_cli(root):
        return

    priority = _UNSET
    if args.priority is not _UNSET:
        ok, priority = _parse_priority_arg(args.priority)
        if not ok:
            _output_result(_invalid_priority_result(args.priority))
            return

    if args.body_file is not None:
        try:
            args.body = _read_body_file_arg("--body-file", args.body_file)
        except ValueError as exc:
            _output_result({"status": "error", "error_type": "invalid_argument", "message": str(exc)})
            return
        if args.body.strip() == "":
            _output_result({
                "status": "error",
                "error_type": "invalid_argument",
                "message": (
                    "File-sourced update body is empty or whitespace-only. To clear the body explicitly, "
                    "use --body '' (CLI) or body=\"\" (MCP)."
                ),
            })
            return

    if args.body is not _UNSET and args.body is not None and args.body_file is None:
        _reject_oversized_body_cli("--body", args.body)

    # Build kwargs: only pass fields that were explicitly provided (not _UNSET)
    ticket_ids = args.ids[0] if len(args.ids) == 1 else args.ids
    kwargs = {
        "ticket_ids": ticket_ids,
    }

    if args.title is not _UNSET:
        kwargs["title"] = args.title
    if args.body is not _UNSET:
        kwargs["body"] = args.body
        kwargs["unescape_body"] = args.body_file is None
    if args.status is not _UNSET:
        kwargs["status"] = args.status
    if priority is not _UNSET:
        kwargs["priority"] = priority
    if args.tags is not _UNSET:
        kwargs["tags"] = _parse_string_list_arg(args.tags, "--tags")
    if args.up_deps is not _UNSET:
        kwargs["up_dependencies"] = _parse_string_list_arg(args.up_deps, "--up-deps")
    if args.down_deps is not _UNSET:
        kwargs["down_dependencies"] = _parse_string_list_arg(args.down_deps, "--down-deps")
    if args.reference_materials is not _UNSET:
        parsed_reference_materials = parse_json_arg(args.reference_materials, "--reference-materials")
        if parsed_reference_materials is not None and not (
            isinstance(parsed_reference_materials, list)
            and all(isinstance(item, dict) for item in parsed_reference_materials)
        ):
            _output_result({"status": "error", "error_type": "invalid_argument", "message": "reference_materials must be a list of dicts or null"})  # noqa: E501
            return
        kwargs["reference_materials"] = parsed_reference_materials
    if args.add_tags is not _UNSET:
        kwargs["add_tags"] = _parse_string_list_arg(args.add_tags, "--add-tags")
    if args.remove_tags is not _UNSET:
        kwargs["remove_tags"] = _parse_string_list_arg(args.remove_tags, "--remove-tags")
    if args.hive is not _UNSET:
        kwargs["hive_name"] = args.hive

    with repo_root_context(root):
        result = asyncio.run(_update_ticket(**kwargs))
    _output_result(result)


def handle_delete_ticket(args):
    root = get_repo_root_from_path(Path.cwd())
    if _guard_queen_write_cli(root):
        return
    ticket_ids = args.ids
    result = _run_in_repo(
        _delete_ticket(
            ticket_ids=ticket_ids,
            hive_name=args.hive if args.hive is not None else None,
        ),
        root=root,
    )
    _output_result(result)


def handle_append_ticket_body(args):
    root = get_repo_root_from_path(Path.cwd())
    if _guard_queen_write_cli(root):
        return
    if args.chunk_file is not None:
        try:
            args.chunk = _read_body_file_arg("--chunk-file", args.chunk_file)
        except ValueError as exc:
            _output_result({"status": "error", "error_type": "invalid_argument", "message": str(exc)})
            return
    elif args.chunk is not None:
        _reject_oversized_body_cli("--chunk", args.chunk)
    result = _run_in_repo(
        _append_ticket_body(
            ticket_id=args.ticket_id,
            chunk=args.chunk,
            hive_name=args.hive,
            unescape_chunk=args.chunk_file is None,
            line=args.line,
        ),
        root=root,
    )
    _output_result(result)


def handle_edit_ticket_body(args):
    root = get_repo_root_from_path(Path.cwd())
    if _guard_queen_write_cli(root):
        return
    if args.old_file == "-" and args.new_file == "-":
        _output_result({
            "status": "error", "error_type": "invalid_argument",
            "message": "--old-file and --new-file cannot both read stdin ('-').",
        })
        return
    for name in ("old", "new"):
        path = getattr(args, f"{name}_file")
        if path is not None:
            try:
                text = _read_body_file_arg(f"--{name}-file", path)
            except ValueError as exc:
                _output_result({"status": "error", "error_type": "invalid_argument", "message": str(exc)})
                return
            if not text.strip():
                _output_result({
                    "status": "error", "error_type": "invalid_argument",
                    "message": f"--{name}-file input is empty or whitespace-only; "
                               "use --new '' to delete text explicitly.",
                })
                return
            setattr(args, name, text)
    _output_result(_run_in_repo(
        _edit_ticket_body(args.ticket_id, args.old, args.new, args.replace_all,
                          hive_name=args.hive, resolved_root=root),
        root=root,
    ))


def handle_get_types(args):
    root = get_repo_root_from_path(Path.cwd())
    result = _run_in_repo(_get_types(resolved_root=root))
    _output_result(result)


def handle_get_status_values(args):
    root = get_repo_root_from_path(Path.cwd())
    result = _run_in_repo(_get_status_values(resolved_root=root))
    _output_result(result)


def handle_set_types(args):
    root = get_repo_root_from_path(Path.cwd())
    if _guard_queen_write_cli(root):
        return
    if args.scope == "global":
        result = asyncio.run(
            _set_types(
                scope="global", hive_name=None, child_tiers=args.child_tiers, unset=args.unset, resolved_root=None
            )
        )
    else:
        with repo_root_context(root):
            result = asyncio.run(
                _set_types(
                    scope=args.scope, hive_name=args.hive, child_tiers=args.child_tiers,
                    unset=args.unset, resolved_root=root,
                )
            )
    _output_result(result)


def handle_set_status_values(args):
    root = get_repo_root_from_path(Path.cwd())
    if _guard_queen_write_cli(root):
        return
    if args.scope == "global":
        result = asyncio.run(
            _set_status_values(
                scope="global", hive_name=None, status_values=args.status_values, unset=args.unset, resolved_root=None
            )
        )
    else:
        with repo_root_context(root):
            result = asyncio.run(
                _set_status_values(
                    scope=args.scope,
                    hive_name=args.hive,
                    status_values=args.status_values,
                    unset=args.unset,
                    resolved_root=root,
                )
            )
    _output_result(result)


# ---------------------------------------------------------------------------
# Query handlers
# ---------------------------------------------------------------------------

def handle_add_named_query(args):
    root = get_repo_root_from_path(Path.cwd())
    if _guard_queen_write_cli(root):
        return
    result = _add_named_query(name=args.query_name, query_yaml=args.query_yaml, scope=args.scope, resolved_root=root)
    _output_result(result)


def handle_execute_named_query(args):
    root = get_repo_root_from_path(Path.cwd())
    with repo_root_context(root):
        result = asyncio.run(_execute_named_query(query_name=args.query_name, resolved_root=root))
    _output_result(result)


def handle_execute_freeform_query(args):
    root = get_repo_root_from_path(Path.cwd())
    with repo_root_context(root):
        result = asyncio.run(_execute_freeform_query(query_yaml=args.query_yaml, resolved_root=root))
    _output_result(result)


def handle_delete_named_query(args):
    root = get_repo_root_from_path(Path.cwd())
    if _guard_queen_write_cli(root):
        return
    result = _delete_named_query(name=args.query_name, resolved_root=root)
    _output_result(result)


def handle_list_named_queries(args):
    root = get_repo_root_from_path(Path.cwd())
    result = _list_named_queries(resolved_root=root)
    _output_result(result)


# ---------------------------------------------------------------------------
# Hive handlers
# ---------------------------------------------------------------------------

def handle_colonize_hive(args):
    root = get_repo_root_from_path(Path.cwd())
    if _guard_queen_write_cli(root):
        return
    parsed_child_tiers = parse_json_arg(args.child_tiers, "--child-tiers") if args.child_tiers is not None else None
    parsed_allowed_resolvers = _parse_string_list_arg(args.allowed_resolvers, "--allowed-resolvers") if args.allowed_resolvers is not None else None  # noqa: E501
    parsed_status_values = None
    status_values_explicitly_null = False
    if args.status_values is not None:
        parsed_status_values = _parse_string_list_arg(args.status_values, "--status-values")
        if parsed_status_values is None:
            status_values_explicitly_null = True
    result = _run_in_repo(
        colonize_hive_core(
            name=args.name,
            path=args.path,
            child_tiers=parsed_child_tiers,
            scope=args.scope,
            description=args.description,
            allowed_resolvers=parsed_allowed_resolvers,
            allowed_resolvers_explicitly_null=args.allowed_resolvers is not None and parsed_allowed_resolvers is None,
            status_values=parsed_status_values,
            status_values_explicitly_null=status_values_explicitly_null,
        ),
        root=root,
    )
    _output_result(result)


def handle_list_hives(args):
    result = _run_in_repo(_list_hives())
    _output_result(result)


def handle_abandon_hive(args):
    root = get_repo_root_from_path(Path.cwd())
    if _guard_queen_write_cli(root):
        return
    result = _run_in_repo(_abandon_hive(hive_name=args.hive, scope=args.scope), root=root)
    _output_result(result)


def handle_rename_hive(args):
    root = get_repo_root_from_path(Path.cwd())
    if _guard_queen_write_cli(root):
        return
    result = _run_in_repo(
        _rename_hive(old_name=args.old_name, new_name=args.new_name, rename_folder=args.rename_folder,
                     description=args.description),
        root=root,
    )
    _output_result(result)


def handle_sanitize_hive(args):
    root = get_repo_root_from_path(Path.cwd())
    if _guard_queen_write_cli(root):
        return
    result = _run_in_repo(_sanitize_hive(hive_name=args.hive), root=root)
    _output_result(result)


# ---------------------------------------------------------------------------
# Utility handlers
# ---------------------------------------------------------------------------

def handle_generate_index(args):
    root = get_repo_root_from_path(Path.cwd())
    if _guard_queen_write_cli(root):
        return
    result = _run_in_repo(_generate_index(hive_name=args.hive), root=root)
    _output_result(result)


def handle_move_bee(args):
    root = get_repo_root_from_path(Path.cwd())
    if _guard_queen_write_cli(root):
        return
    result = _run_in_repo(_move_bee(bee_ids=args.ids, destination_hive=args.hive, force=args.force), root=root)
    _output_result(result)


def handle_clone_bee(args):
    root = get_repo_root_from_path(Path.cwd())
    if _guard_queen_write_cli(root):
        return
    result = _run_in_repo(_clone_bee(bee_id=args.bee_id, destination_hive=args.hive, force=args.force), root=root)
    _output_result(result)


def handle_update_config(args):
    if args.details:
        result = preview_pending_migrations()
    else:
        result = run_pending_migrations()
    _output_result(result)


def handle_set_resolver(args):
    result = _set_resolver(
        name=args.name,
        path=args.path,
        timeout=args.timeout,
        unset=args.unset,
    )
    _output_result(result)


def handle_get_resolvers(args):
    result = _get_resolvers()
    _output_result(result)


def handle_undertaker(args):
    root = get_repo_root_from_path(Path.cwd())
    if _guard_queen_write_cli(root):
        return
    result = _run_in_repo(
        _undertaker(
            hive_name=args.hive,
            query_yaml=args.query_yaml,
            query_name=args.query_name,
        ),
        root=root,
    )
    _output_result(result)


# ---------------------------------------------------------------------------
# Shared --test-config resolution helper
# ---------------------------------------------------------------------------


class _TestConfigError(ValueError):
    """Resolution failure with CLI classification and the original serve diagnostic."""

    def __init__(self, message: str, *, usage: bool = False, path: str | None = None):
        super().__init__(f"{message}: {path}" if path is not None else message)
        self.usage = usage
        self.serve_message = message


def _resolve_test_config(value: str) -> dict:
    """Resolve --test-config as UTF-8 JSON, raising without writing to either stream."""
    if value == "":
        return {"schema_version": GLOBAL_SCHEMA_VERSION, "scopes": {}}
    elif value.startswith("{"):
        try:
            resolved = json.loads(value)
        except json.JSONDecodeError as e:
            raise _TestConfigError(f"--test-config value is not valid JSON: {e}", usage=True) from None
    else:
        config_path = Path(value)
        try:
            data = config_path.read_bytes()
        except FileNotFoundError:
            raise _TestConfigError(f"--test-config file not found: {value}") from None
        except OSError as e:
            raise _TestConfigError(f"--test-config could not read {value}: {e}") from None
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as e:
            raise _TestConfigError(f"--test-config could not decode {value} as UTF-8: {e}") from None
        try:
            resolved = json.loads(text)
        except json.JSONDecodeError as e:
            raise _TestConfigError(f"--test-config file contains invalid JSON: {e}", path=value) from None
    if (
        not isinstance(resolved, dict)
        or "schema_version" not in resolved
        or "scopes" not in resolved
    ):
        raise _TestConfigError(
            "--test-config config must have 'schema_version' and 'scopes' keys.",
            path=None if value.startswith("{") else value,
        )
    return resolved


# ---------------------------------------------------------------------------
# Serve handler
# ---------------------------------------------------------------------------


def _serve_log_path() -> Path:
    return Path.home() / ".bees" / "mcp.log"


def _serve_stderr_line(message: str, hint: str | None = None) -> str:
    """One-line stderr text: 'bees serve: <message>. <hint>. Log: <path>'."""
    text = f"bees serve: {message.rstrip('.')}."
    if hint:
        text += f" {hint.rstrip('.')}."
    text += f" Log: {_serve_log_path()}"
    return text.translate(str.maketrans({
        char: char.encode("unicode_escape").decode("ascii")
        for char in "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"
    }))


def _serve_fatal(message: str, hint: str | None = None, code: int = 1) -> NoReturn:
    """Report a fatal `bees serve` startup error and exit.

    Logs to ~/.bees/mcp.log (file logging must already be configured) and prints a short message
    naming the log to STDERR.  Never writes to stdout: in --stdio mode that is the MCP stream.
    """
    logger.error(message)
    if hint:
        logger.error(hint)
    print(_serve_stderr_line(message, hint), file=sys.stderr)
    sys.exit(code)


def _serve_dependencies_fatal(message: str) -> NoReturn:
    """Report a broken fastmcp/mcp install (multi-line message) to mcp.log and stderr, then exit 1."""
    try:
        _configure_file_logging()
        logger.error(message.replace("\n", " | "))
    except OSError:
        pass  # unwritable ~/.bees: stderr still gets the message
    print(f"{message}\nLog: {_serve_log_path()}", file=sys.stderr)
    sys.exit(1)


def _serve_configure_logging() -> None:
    """Refuse to start if file logging cannot be configured; report only to stderr."""
    try:
        _configure_file_logging()
    except OSError as exc:
        print(_serve_stderr_line(
            f"Cannot open log file {_serve_log_path()}: {exc}",
            "Check that ~/.bees is a writable directory and mcp.log is writable",
        ), file=sys.stderr)
        sys.exit(1)


def handle_serve(args):
    # Neither flag supplied → print usage and exit
    if not args.stdio and not args.http:
        # args lives on the serve subparser; re-parse to get usage from it
        args.serve_parser.print_usage()
        sys.exit(2)

    # [serve] guard: fastmcp and mcp must be present, complete and in the supported range before
    # we pull in mcp_server. Reports to stderr only (stdout is the MCP stream under --stdio).
    if (dependency_problem := check_serve_dependencies()) is not None:
        _serve_dependencies_fatal(dependency_problem)

    if args.config and args.test_config is not None:
        print("Error: --config and --test-config are mutually exclusive.", file=sys.stderr)
        sys.exit(1)

    if args.config:
        set_config_path(args.config)

    if args.test_config is not None:
        try:
            resolved = _resolve_test_config(args.test_config)
        except _TestConfigError as e:
            print(f"Error: {e.serve_message}", file=sys.stderr)
            sys.exit(1)
        set_test_config_override(resolved)
        logger.info("Test mode active: running with in-memory config, no changes will be persisted")

    if args.http:
        # Reconfigure logging to file-only (required for clean HTTP server output)
        _serve_configure_logging()

        # Deferred imports — must not happen at module level to avoid pulling
        # uvicorn/starlette/fastmcp at CLI load time.
        try:
            import uvicorn
            from starlette.requests import Request
            from starlette.responses import JSONResponse

            from .config import load_bees_config, load_global_config
            from .mcp_server import _health_check, mcp, start_server, stop_server
            from .mcp_undertaker import UndertakerScheduler
        except ImportError as e:
            _serve_dependencies_fatal(
                format_serve_dependency_message(f"a required dependency cannot be imported ({e})")
            )

        # Fail at startup, with a clear message, on a config file that cannot be loaded
        # (otherwise the first MCP call or undertaker run would find out)
        try:
            load_global_config()
        except CONFIG_ERRORS as e:
            logger.error(f"Failed to start server: {e}")
            # stderr gets a short line; stdout keeps the CLI's JSON error contract (exit 1).
            # Safe for --http: stdout is not an MCP stream here.
            print(_serve_stderr_line(f"Failed to start server: {e}"), file=sys.stderr)
            _output_result(config_load_error_result(e))

        # Nested helpers defined here to avoid top-level starlette/logging deps
        async def health_endpoint(request: Request) -> JSONResponse:
            try:
                health_data = _health_check()
                return JSONResponse(content=health_data, status_code=200)
            except Exception as exc:
                logger.error(f"Health check failed: {exc}")
                return JSONResponse(
                    content={"status": "error", "message": str(exc)}, status_code=500
                )

        def setup_http_routes(app):
            app.add_route("/health", health_endpoint, methods=["GET", "POST"])
            logger.info("HTTP routes configured: /health")
            logger.info("MCP endpoint /mcp provided by FastMCP")

        def setup_signal_handlers(shutdown_callback):
            import signal as _signal

            def _handler(signum, frame):
                logger.info(f"Received signal {signum}, shutting down gracefully...")
                shutdown_callback()

            _signal.signal(_signal.SIGINT, _handler)
            _signal.signal(_signal.SIGTERM, _handler)

        effective_port = (
            args.port if args.port is not None else load_global_config().get("http", {}).get("port", 8000)
        )

        try:
            repo_root = get_repo_root_from_path(Path.cwd())

            with repo_root_context(repo_root):
                logger.info("Validating bees config schema...")
                try:
                    bees_config = load_bees_config()
                    if bees_config is not None:
                        tier_count = len(bees_config.child_tiers) if bees_config.child_tiers else 0
                        logger.info(
                            f"Bees config validated successfully: {tier_count} tier(s) configured"
                        )
                        for hive_name, hive_cfg in bees_config.hives.items():
                            has_seconds = hive_cfg.undertaker_schedule_seconds is not None
                            has_qy = hive_cfg.undertaker_schedule_query_yaml is not None
                            has_qn = hive_cfg.undertaker_schedule_query_name is not None
                            has_any = (
                                has_seconds
                                or has_qy
                                or has_qn
                                or hive_cfg.undertaker_schedule_log_path is not None
                            )
                            if not has_any:
                                continue
                            if not has_seconds:
                                raise ValueError(
                                    f"Hive '{hive_name}' undertaker_schedule requires interval_seconds"
                                )
                            if has_qy and has_qn:
                                raise ValueError(
                                    f"Hive '{hive_name}' undertaker_schedule must specify "
                                    f"query_yaml or query_name, not both"
                                )
                            if not has_qy and not has_qn:
                                raise ValueError(
                                    f"Hive '{hive_name}' undertaker_schedule requires "
                                    f"query_yaml or query_name"
                                )
                            if hive_cfg.undertaker_schedule_log_path:
                                log_parent = Path(hive_cfg.undertaker_schedule_log_path).parent
                                if not log_parent.exists():
                                    raise ValueError(
                                        f"Hive '{hive_name}' undertaker_schedule.log_path parent "
                                        f"directory does not exist: {log_parent}"
                                    )
                            logger.info(
                                f"Hive '{hive_name}' undertaker schedule: "
                                f"every {hive_cfg.undertaker_schedule_seconds}s"
                            )
                    else:
                        logger.info("No bees config found - operating in default mode")
                except CONFIG_ERRORS as e:
                    logger.error(f"Failed to start server: {e}")
                    print(_serve_stderr_line(f"Failed to start server: {e}"), file=sys.stderr)
                    _output_result(config_load_error_result(e))
                except ValueError as e:
                    logger.error("=" * 60)
                    logger.error("INVALID BEES CONFIGURATION")
                    logger.error("=" * 60)
                    logger.error(f"Configuration validation failed: {e}")
                    logger.error("")
                    logger.error(f"Fix {config_label()} to resolve validation errors.")
                    logger.error("See documentation for child_tiers schema requirements:")
                    logger.error("  - Keys must be t1, t2, t3... with no gaps")
                    logger.error("  - Values must be [] or [singular, plural]")
                    logger.error("  - Friendly names must be unique across tiers")
                    logger.error("=" * 60)
                    print(
                        _serve_stderr_line(
                            f"Invalid bees configuration: {e}", f"Fix {config_label()}"
                        ),
                        file=sys.stderr,
                    )
                    sys.exit(2)

                logger.info("=" * 60)
                logger.info("Bees MCP Server")
                logger.info("=" * 60)
                logger.info(f"Host: {args.host}")
                logger.info(f"Port: {effective_port}")
                logger.info("=" * 60)

                start_server()

                undertaker_scheduler = None
                if bees_config is not None:
                    undertaker_scheduler = UndertakerScheduler(bees_config, repo_root)

                http_app = mcp.http_app()
                setup_http_routes(http_app)

                if undertaker_scheduler is not None and undertaker_scheduler.active:
                    undertaker_scheduler.start()

                def _shutdown():
                    if undertaker_scheduler is not None:
                        undertaker_scheduler.stop()
                    stop_server()

                setup_signal_handlers(_shutdown)

                logger.info(f"Launching HTTP server on {args.host}:{effective_port}...")
                logger.info("MCP Server is running. Press Ctrl+C to stop.")

                uvicorn.run(http_app, host=args.host, port=effective_port, log_level="info")

        except FileNotFoundError as e:
            _serve_fatal(f"Configuration error: {e}")
        except OSError as e:
            if "Address already in use" in str(e) or e.errno == 48:
                _serve_fatal(
                    f"Failed to start server: Port {effective_port} is already in use",
                    f"Please stop the other service using port {effective_port} or use a different port",
                )
            elif "Permission denied" in str(e) or e.errno == 13:
                _serve_fatal(
                    f"Failed to start server: Permission denied for {args.host}:{effective_port}",
                    "Try using a port number above 1024 or run with appropriate permissions",
                )
            else:
                _serve_fatal(
                    f"Failed to start server: Network error - {e}",
                    f"Check that {args.host}:{effective_port} is a valid address",
                )
        except RuntimeError as e:
            _serve_fatal(f"Failed to start server: {e}")
        except Exception as e:
            _serve_fatal(f"Unexpected error: {e}")
        return

    # --stdio path
    # Reconfigure logging to file-only (required for stdio MCP compatibility)
    _serve_configure_logging()

    # Deferred import — must not happen at module level to avoid pulling fastmcp
    # at CLI load time.  The [serve] guard above ensures fastmcp and mcp are usable before
    # this import executes (mcp_server imports fastmcp at its module level).
    try:
        from .mcp_server import mcp, start_server  # noqa: PLC0415
    except ImportError as e:
        _serve_dependencies_fatal(
            format_serve_dependency_message(f"a required dependency cannot be imported ({e})")
        )

    # FastMCP installs non-propagating stderr handlers at import time.
    # Route its records through the root FileHandler, including plain tracebacks.
    fastmcp_logger = logging.getLogger("fastmcp")
    fastmcp_logger.handlers.clear()
    fastmcp_logger.propagate = True

    try:
        repo_root = get_repo_root_from_path(Path.cwd())
        with repo_root_context(repo_root):
            start_server()
            mcp.run(transport="stdio", show_banner=False)
    except Exception as exc:
        _serve_fatal(f"stdio transport error: {exc}")


# ---------------------------------------------------------------------------
# Parser construction
# ---------------------------------------------------------------------------

# --query-yaml help shared by execute-freeform-query and add-named-query.
# Shown with RawTextHelpFormatter so each example stays on one copyable line.
_QUERY_YAML_HELP = (
    'YAML dict with a "stages" key and an optional "report" key.\n'
    "Pass it as one single-quoted argument in YAML flow style, e.g.:\n"
    f"  '{QUERY_YAML_EXAMPLE}'\n"
    f"  '{REPORT_QUERY_YAML_EXAMPLE}'\n"
    "Terms in one stage AND together, so two different id= terms never match.\n"
    "Use id~ alternation to select several known tickets, e.g.:\n"
    f"  bees execute-freeform-query --query-yaml '{MULTI_ID_QUERY_YAML}'"
)

# The priority search terms, shared by execute-freeform-query and add-named-query help.
_QUERY_PRIORITY_HELP = "Priority terms (search stages, AND logic with the other search terms):\n" + textwrap.indent(
    PRIORITY_TERMS_HELP, "  "
)

# The "report" section of the query help. Field lists come from query_parser so they can't drift.
_QUERY_REPORT_HELP = (
    "Report (optional) — return ticket fields instead of bare IDs:\n"
    '  Without "report", the result has "ticket_ids": a sorted list of ticket IDs.\n'
    '  With "report", the result has "tickets": one dict per match, sorted by\n'
    "  ticket_id, holding ticket_id plus each listed field. Unset fields come back\n"
    '  empty ([] or "") or null.\n'
    "  ticket_id is always included; don't list it.\n"
    "  Reportable fields:\n"
    + textwrap.fill(
        ", ".join(sorted(VALID_REPORT_FIELDS)), width=80, initial_indent="    ", subsequent_indent="    "
    )
    + "\n"
    f"  Not reportable: {', '.join(sorted(NON_REPORTABLE_FIELDS))}. Read them with show-ticket."
)


def build_parser():
    parser = BeesArgumentParser(
        prog="bees",
        description="Bees ticket management CLI. All commands output JSON to stdout, including errors. Exit 0 on success, exit 1 on error, exit 2 on usage/argument error.",  # noqa: E501
    )
    parser.add_argument(
        "-V",
        "--version",
        action=_VersionAction,
        help="Print the installed bees-md version as JSON and exit. Works without a bees repo or config.",
    )
    subparsers = parser.add_subparsers(
        title="commands",
        parser_class=BeesArgumentParser,
    )

    # --- create-ticket ---
    p_create = subparsers.add_parser("create-ticket", help="Create a new ticket")
    p_create.add_argument("--ticket-type", required=True, dest="ticket_type", help='Ticket type: "bee" for top-level, or child tier by ID ("t1", "t2") or friendly name. Run get-types to see configured tiers.')  # noqa: E501
    p_create.add_argument("--title", required=True, help="Ticket title")
    p_create.add_argument("--hive", required=True, help="Hive to create the ticket in. Run list-hives to see available hives.")  # noqa: E501
    p_create_body = p_create.add_mutually_exclusive_group()
    p_create_body.add_argument("--body", default=None, help="Ticket body (markdown). Literal \\n and \\t sequences are expanded to a newline and tab. Capped at 10000 characters; for larger bodies, create the ticket with the first 10000-character chunk and use 'bees append-ticket-body' with --ticket-id and --chunk or --chunk-file to write the rest in chunks of up to 10000 characters each. Alternative: pass --body-file PATH when shell substitution is awkward.")  # noqa: E501
    p_create_body.add_argument("--body-file", dest="body_file", default=None, metavar="PATH", help="Read body from a UTF-8 file (use '-' for stdin). Stored verbatim: escape sequences such as \\n are not interpreted. No size cap — use this to write bodies larger than 10000 characters without chunking.")  # noqa: E501
    p_create.add_argument("--parent", default=None, help="Parent ticket ID. Required for child-tier tickets; omit for bees. Parent's children field is updated automatically.")  # noqa: E501
    p_create.add_argument("--children", default=None, metavar="JSON", help="Must be null or []; non-empty lists return invalid_children without writing. Create children separately with --parent set to this ticket's ID.")  # noqa: E501
    p_create.add_argument("--up-deps", default=None, dest="up_deps", metavar="JSON", help="JSON array of ticket IDs that must be resolved BEFORE this one.")  # noqa: E501
    p_create.add_argument("--down-deps", default=None, dest="down_deps", metavar="JSON", help="JSON array of ticket IDs this ticket must be resolved BEFORE.")  # noqa: E501
    p_create.add_argument("--tags", default=None, metavar="JSON", help='JSON array of tag strings e.g. \'["bug","urgent"]\'')  # noqa: E501
    p_create.add_argument("--status", default=None, help="Ticket status. Required when the hive has status_values configured; must be one of the allowed values. Freeform otherwise.")  # noqa: E501
    p_create.add_argument("--reference-materials", default=None, dest="reference_materials", metavar="JSON", help="JSON list of reference material dicts. Tracks external resources related to the ticket. Only supported on bee (top-level) tickets.")  # noqa: E501
    p_create.add_argument("--priority", default=None, metavar="INT", help="Integer priority; may be zero or negative (e.g. --priority -3 or --priority=-3). Omit, or pass null, for no priority.")  # noqa: E501
    p_create.set_defaults(func=handle_create_ticket)

    # --- show-ticket ---
    p_show = subparsers.add_parser(
        "show-ticket",
        help="Retrieve one or more tickets",
        description=(
            "Always returns body (or matches). For fields without the body, use\n"
            "execute-freeform-query with an id= stage and report, e.g.:\n"
            "  bees execute-freeform-query --query-yaml '{stages: [[id=b.amx]], report: [ticket_status, tags]}'\n\n"
            "Retrieve one or more tickets. Invalid-format IDs go to errors with id, reason\n"
            "and error_type: invalid_ticket_id, except matching archived Long-Form IDs and\n"
            "bare GUIDs, which stay in errors with error_type: archived_ticket and the hint\n"
            "message as reason; other IDs are still reported. Even an all-invalid call\n"
            "returns status: success and exits 0. An archived ticket's ID gets an\n"
            "archive_hints entry with its hive and file path."
        ),
        epilog=(
            "Caller pattern examples (bees interprets no headings or sections):\n"
            '  bees show-ticket --ids b.amx --match "(?-s:^#+ .*$)"\n'
            r'  bees show-ticket --ids b.amx --match "^## Progress.*?(?=^## |\Z)"'
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_show.add_argument("--ids", required=True, nargs="+", metavar="ID", help="One or more ticket IDs (e.g. b.amx t1.nha)")  # noqa: E501
    p_show.add_argument(
        "--match", metavar="REGEX",
        help="Return matches instead of body: all non-empty, non-overlapping full regex matches in body order. "
             "Python MULTILINE and DOTALL are enabled; use (?-s:^#+ .*$) to match heading lines with DOTALL off. "
             r"Use ^## Progress.*?(?=^## |\Z) for text from a caller-chosen line up to the next line starting "
             "with caller-chosen text, or body end: .*? is lazy and (?=...) is a lookahead. "
             "These are caller patterns; bees interprets no headings or sections. "
             "Python rejects the global (?-s) form. Other fields stay unchanged. "
             "No match adds a per-ticket invalid_argument error (status success, exit 0); an invalid regex or "
             "empty pattern fails the request (invalid_argument, exit 1). Omit for full bodies.",
    )
    p_show.set_defaults(func=handle_show_ticket)

    # --- update-ticket ---
    p_update = subparsers.add_parser(
        "update-ticket",
        help="Update an existing ticket",
        description=(
            "Update an existing ticket's fields. Only provided flags are changed; omitted flags\n"
            "are left as-is. Pass null to JSON fields to clear them (e.g. --tags null).\n"
            "Tag order per ticket (CLI and MCP): --tags full replacement (single mode only),\n"
            "then --remove-tags, then --add-tags. A tag in both lists ends up present.\n"
            "This applies to single and batch updates, regardless of flag order.\n"
            "Use 'bees edit-ticket-body' for plain-text find-and-replace of exact text you supply.\n"
            "An archived ticket's ID gets an archive_hints entry with its hive and file path."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_update.add_argument("--ids", required=True, nargs="+", metavar="ID", help="One or more ticket IDs to update")
    p_update.add_argument("--title", default=_UNSET, help="New title")
    p_update_body = p_update.add_mutually_exclusive_group()
    p_update_body.add_argument("--body", default=_UNSET, help="New body (markdown). Pass --body \"\" to clear the body explicitly. Literal \\n and \\t sequences are expanded to a newline and tab. Capped at 10000 characters; for larger bodies, set the body to the first 10000-character chunk and use 'bees append-ticket-body' with --ticket-id and --chunk or --chunk-file to write the rest in chunks of up to 10000 characters each. Alternative: pass --body-file PATH when shell substitution is awkward.")  # noqa: E501
    p_update_body.add_argument("--body-file", dest="body_file", default=None, metavar="PATH", help="Read new body from a UTF-8 file (use '-' for stdin). Empty or whitespace-only input is rejected without writing; use --body \"\" to clear the body explicitly. Stored verbatim: escape sequences such as \\n are not interpreted. No size cap — use this to write bodies larger than 10000 characters without chunking.")  # noqa: E501
    p_update.add_argument("--status", default=_UNSET, help="New status")
    p_update.add_argument("--priority", default=_UNSET, metavar="INT|null", help="New integer priority; may be zero or negative (e.g. --priority -3 or --priority=-3). 'null' clears the priority; omitted leaves it unchanged. Applies to every ID when several are given with --ids.")  # noqa: E501
    p_update.add_argument("--tags", default=_UNSET, dest="tags", metavar="JSON", help="Full replacement tag list as JSON array (null to clear)")  # noqa: E501
    p_update.add_argument("--up-deps", default=_UNSET, dest="up_deps", metavar="JSON", help="Full replacement list of ticket IDs that must be resolved BEFORE this one (null to clear)")  # noqa: E501
    p_update.add_argument("--down-deps", default=_UNSET, dest="down_deps", metavar="JSON", help="Full replacement list of ticket IDs this ticket must be resolved BEFORE (null to clear)")  # noqa: E501
    p_update.add_argument("--reference-materials", default=_UNSET, dest="reference_materials", metavar="JSON", help="JSON list of reference material dicts tracking external resources. Bee tickets only. (null to clear)")  # noqa: E501
    p_update.add_argument("--add-tags", default=_UNSET, dest="add_tags", metavar="JSON", help="JSON array of tags to add")  # noqa: E501
    p_update.add_argument("--remove-tags", default=_UNSET, dest="remove_tags", metavar="JSON", help="JSON array of tags to remove")  # noqa: E501
    p_update.add_argument("--hive", default=_UNSET, help="Hive name for faster lookup (optional)")
    p_update.add_argument("--parent", default=_UNSET, help="Not supported: parent is immutable after ticket creation")
    p_update.set_defaults(func=handle_update_ticket)

    # --- delete-ticket ---
    p_delete = subparsers.add_parser(
        "delete-ticket",
        help="Delete one or more tickets",
        description=(
            "Delete one or more tickets. Deletion cascades — all child tickets are deleted too. "
            "An archived ticket's ID gets an archive_hints entry with its hive and file path."
        ),
    )
    p_delete.add_argument("--ids", required=True, nargs="+", metavar="ID", help="One or more ticket IDs (e.g. b.amx t1.nha)")  # noqa: E501
    p_delete.add_argument("--hive", default=None, help="Hive name for faster lookup (optional)")
    p_delete.set_defaults(func=handle_delete_ticket)

    # --- append-ticket-body ---
    p_append_body = subparsers.add_parser(
        "append-ticket-body",
        help="Append a chunk to an existing ticket body. Use this when --body would exceed the 10000 character cap on create-ticket / update-ticket: split the body into chunks of up to 10000 characters each and call this subcommand once per chunk.",  # noqa: E501
        description=(
            "Append a chunk to an existing ticket's body. Each call concatenates --chunk\n"
            "onto the end of the existing body with no separator by default. With --line,\n"
            "add one newline before a nonempty chunk if the body is nonempty and does\n"
            "not end with a newline; nothing else is added or changed. An empty body\n"
            "gets the chunk as is. No blank lines or trailing newline are added.\n"
            "To continue a line from an earlier chunk, append without --line.\n\n"
            "To place text before later text, read the text to insert after with\n"
            "show-ticket (optionally --match), then use edit-ticket-body to replace\n"
            "that text with itself followed by the new lines.\n\n"
            "Use this whenever the\n"
            "full body would exceed 10000 characters on create-ticket / update-ticket:\n"
            "create the ticket with the first 10000-character chunk, then call\n"
            "append-ticket-body repeatedly with subsequent chunks of up to 10000 characters\n"
            "each. Empty chunks are accepted as no-ops for existing live tickets; archived\n"
            "targets remain missing. An archived ticket's ID gets an archive_hints entry\n"
            "with its hive and file path."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_append_id = p_append_body.add_mutually_exclusive_group(required=True)
    p_append_id.add_argument(
        "--ticket-id",
        dest="ticket_id",
        metavar="ID",
        help="ID of the existing ticket whose body will be appended to (e.g. b.amx, t1.nha).",
    )
    p_append_id.add_argument("--ids", dest="ticket_id", metavar="ID",
                            help="Alias for --ticket-id; accepts exactly one ticket ID.")
    p_append_chunk = p_append_body.add_mutually_exclusive_group(required=True)
    p_append_chunk.add_argument(
        "--chunk",
        metavar="TEXT",
        help="Text to append to the ticket body (required: one of --chunk or --chunk-file). Literal \\n and \\t sequences are expanded to a newline and tab. Must be 10000 characters or fewer; pass an empty string for a no-op. To write bodies larger than 10000 characters, call this subcommand repeatedly with successive chunks. Alternative: pass --chunk-file PATH when shell substitution is awkward.",  # noqa: E501
    )
    p_append_chunk.add_argument(
        "--chunk-file",
        dest="chunk_file",
        default=None,
        metavar="PATH",
        help="Read the chunk text from a UTF-8 file (use '-' for stdin). Appended verbatim: escape sequences such as \\n are not interpreted. No size cap — use this to append content larger than 10000 characters in a single call. Alternative to --chunk for harnesses where shell substitution / quoting is awkward.",  # noqa: E501
    )
    p_append_body.add_argument(
        "--line",
        action="store_true",
        help="Append whole lines: add a newline before the chunk only when the nonempty body does not end with one. Works with --chunk and --chunk-file; empty chunks stay no-ops.",  # noqa: E501
    )
    p_append_body.add_argument(
        "--hive",
        default=None,
        metavar="NAME",
        help="Hive name for O(1) ticket lookup (optional).",
    )
    p_append_body.set_defaults(func=handle_append_ticket_body)

    p_edit_body = subparsers.add_parser(
        "edit-ticket-body",
        help="Replace exact text inside a ticket body",
        description="Replace literal text inside a ticket body without rewriting it yourself. "
                    "Missing or ambiguous old text returns invalid_argument without writing. "
                    "Concurrent changes detected before rename return concurrent_modification; reread and retry. "
                    "Archived targets keep ticket_not_found with an archive_hints entry naming "
                    "their hive and file path; open the files directly. Archives remain read-only.",
    )
    p_edit_id = p_edit_body.add_mutually_exclusive_group(required=True)
    p_edit_id.add_argument("--ticket-id", metavar="ID", help="Target ticket ID; archived IDs return location hints")
    p_edit_id.add_argument("--ids", dest="ticket_id", metavar="ID",
                          help="Alias for --ticket-id; accepts exactly one ticket ID.")
    p_edit_old = p_edit_body.add_mutually_exclusive_group(required=True)
    p_edit_old.add_argument("--old", help="Exact nonempty text to find; at most 10000 characters. "
                            "Backslash escapes are literal; pass actual newlines for multiline matches.")
    p_edit_old.add_argument("--old-file", metavar="PATH", help="Read exact text to find from a UTF-8 file "
                           "(use '-' for stdin). Verbatim, nonblank input; at most 10000 characters.")
    p_edit_new = p_edit_body.add_mutually_exclusive_group(required=True)
    p_edit_new.add_argument("--new", help="Literal replacement text; at most 10000 characters. "
                            "Pass an empty string to delete the matched text.")
    p_edit_new.add_argument("--new-file", metavar="PATH", help="Read replacement text from a UTF-8 file "
                           "(use '-' for stdin). Verbatim, nonblank input; at most 10000 characters. "
                           "Only one file flag may read stdin; use --new '' to delete text.")
    p_edit_body.add_argument("--replace-all", action="store_true", help="Replace all non-overlapping matches. "
                            "Default: require exactly one match.")
    p_edit_body.add_argument("--hive", default=None, help="Optional hive name for lookup")
    p_edit_body.set_defaults(func=handle_edit_ticket_body)

    # --- get-types ---
    p_types = subparsers.add_parser(
        "get-types",
        help="Show configured child tiers for all hives",
        description=(
            "Show configured child tiers for all hives. Returns child tier configuration at global, repo,"
            " and hive levels. Use this to see valid --ticket-type values for create-ticket. No arguments required."
        ),
    )
    p_types.set_defaults(func=handle_get_types)

    # --- set-types ---
    p_set_types = subparsers.add_parser(
        "set-types",
        help="Set or unset child tier configuration",
        description="Configure the child tier hierarchy at global, repo, or hive scope.",
    )
    p_set_types.add_argument(
        "--scope", required=True, choices=["global", "repo_scope", "hive"], help='Target scope: "global", "repo_scope", or "hive"'  # noqa: E501
    )
    p_set_types.add_argument("--hive", default=None, help="Hive name (required when --scope=hive)")
    p_set_types.add_argument(
        "--child-tiers",
        default=None,
        dest="child_tiers",
        type=lambda v: parse_json_arg(v, "--child-tiers"),
        help='Child tiers as JSON dict mapping tier keys to [singular, plural] names. e.g. {"t1": ["Epic","Epics"], "t2": ["Task","Tasks"]}. Pass {} for bees-only.',  # noqa: E501
    )
    p_set_types.add_argument(
        "--unset", action="store_true", default=False, help="Remove child tier config from the target scope"
    )
    p_set_types.set_defaults(func=handle_set_types)

    # --- set-status-values ---
    p_set_status_values = subparsers.add_parser(
        "set-status-values",
        help="Set or unset allowed status values",
        description=(
            "Configure allowed status values at global, repo, or hive scope."
            " If no status values are configured, any string is accepted."
        ),
    )
    p_set_status_values.add_argument(
        "--scope", required=True, choices=["global", "repo_scope", "hive"], help='Target scope: "global", "repo_scope", or "hive"'  # noqa: E501
    )
    p_set_status_values.add_argument("--hive", default=None, help="Hive name (required when --scope=hive)")
    p_set_status_values.add_argument(
        "--status-values",
        default=None,
        dest="status_values",
        type=lambda v: parse_json_arg(v, "--status-values"),
        help='JSON array of allowed status strings e.g. \'["open","in_progress","done"]\'',
    )
    p_set_status_values.add_argument(
        "--unset", action="store_true", default=False, help="Remove status value config from the target scope"
    )
    p_set_status_values.set_defaults(func=handle_set_status_values)

    # --- get-status-values ---
    p_get_status_values = subparsers.add_parser(
        "get-status-values",
        help="Show configured status values at all scope levels",
        description=(
            "Show configured status values at all scope levels (global, repo, and per-hive)."
            " Levels with nothing defined inherit from upper levels. No arguments required."
        ),
    )
    p_get_status_values.set_defaults(func=handle_get_status_values)

    # --- add-named-query ---
    p_anq = subparsers.add_parser(
        "add-named-query",
        help="Register a named query",
        description=(
            "Save a query for reuse; run it later with execute-named-query.\n\n"
            "The query is a YAML dict with a 'stages' key and an optional 'report' key,\n"
            "written the same way as for execute-freeform-query (run\n"
            "execute-freeform-query -h for every search and graph term). Example:\n"
            f"  bees add-named-query --query-name pupa-titles --query-yaml '{REPORT_QUERY_YAML_EXAMPLE}'\n\n"
            + _QUERY_PRIORITY_HELP
            + "\n\n"
            'In the report notes below, "the result" is what execute-named-query returns\n'
            "when it runs the saved query; add-named-query itself only confirms the save.\n\n"
            + _QUERY_REPORT_HELP
        ),
        formatter_class=argparse.RawTextHelpFormatter,
    )
    p_anq.add_argument("--query-name", required=True, metavar="NAME", help="Name for the query (used to execute it later)")  # noqa: E501
    p_anq.add_argument("--query-yaml", required=True, dest="query_yaml", metavar="YAML", help=_QUERY_YAML_HELP)
    p_anq.add_argument("--scope", choices=["global", "repo"], default="global", help='Where to store the query: "global" (all repos) or\n"repo" (repo scope). Default: global')  # noqa: E501
    p_anq.set_defaults(func=handle_add_named_query)

    # --- execute-named-query ---
    p_enq = subparsers.add_parser(
        "execute-named-query",
        help="Execute a registered named query",
        description="Execute a saved named query. Use list-named-queries to see available queries.",
    )
    p_enq.add_argument("--query-name", required=True, metavar="NAME", help="Name of the query to execute")
    p_enq.set_defaults(func=handle_execute_named_query)

    # --- execute-freeform-query ---
    p_efq = subparsers.add_parser(
        "execute-freeform-query",
        help="Execute an ad-hoc YAML query",
        description=(
            "Execute a YAML query pipeline against tickets.\n\n"
            "The query must be a YAML dict with a 'stages' key and an optional 'report' key.\n"
            "Each stage is a list of terms. Stages execute sequentially — results from\n"
            "stage N are passed into stage N+1 as the working set to filter or traverse.\n\n"
            "Pass the query as one single-quoted argument in YAML flow style:\n"
            f"  bees execute-freeform-query --query-yaml '{QUERY_YAML_EXAMPLE}'\n"
            f"  bees execute-freeform-query --query-yaml '{REPORT_QUERY_YAML_EXAMPLE}'\n"
            "For one ticket's fields without its body, use an id= stage and report:\n"
            "  bees execute-freeform-query --query-yaml '{stages: [[id=b.amx]], report: [ticket_status, tags]}'\n"
            'Double-quote a term that contains , [ ] { } : or #, e.g. ["title~p[0-4]"].\n'
            # Raw string: the help must show two backslashes, which YAML double quotes read as one.
            r'Inside double quotes, write each regex backslash twice: ["title~\\[bug\\]"].'
            "\n\n"
            "Search stages — filter tickets (AND logic within stage):\n"
            "  type=bee | type=t1 | type=t2 ...   exact match on ticket type\n"
            "  status=<value>                      exact match on status\n"
            "  title~<regex>                       regex match on title\n"
            "  tag~<regex>                         regex match on any tag\n"
            "  id=<ticket_id>                      exact match on ticket ID\n"
            "  id~<regex>                          regex match on ticket ID (case-insensitive)\n"
            "  parent=<ticket_id>                  exact match on parent\n"
            "  guid=<guid>                         exact match on GUID\n"
            "  hive=<name>                         match after normalizing display name or hive key\n"
            "  hive~<regex>                        case-insensitive regex on normalized hive key\n\n"
            "hive= accepts any case and space/hyphen spellings. Unknown or out-of-scope\n"
            "names return hive_not_found with available hives (exit 1), including in saved\n"
            "named and undertaker queries. hive~ with no match returns empty success.\n\n"
            + _QUERY_PRIORITY_HELP
            + "\n\n"
            "Graph stages — traverse relationships from current result set:\n"
            "  parent              get parent of each ticket\n"
            "  children            get children of each ticket\n"
            "  up_dependencies     get upstream blockers of each ticket\n"
            "  down_dependencies   get downstream dependents of each ticket\n\n"
            + _QUERY_REPORT_HELP
        ),
        formatter_class=argparse.RawTextHelpFormatter,
    )
    p_efq.add_argument("--query-yaml", required=True, dest="query_yaml", metavar="YAML", help=_QUERY_YAML_HELP)
    p_efq.set_defaults(func=handle_execute_freeform_query)

    # --- delete-named-query ---
    p_dnq = subparsers.add_parser(
        "delete-named-query",
        help="Delete a named query",
        description="Delete a saved named query by name.",
    )
    p_dnq.add_argument("--query-name", required=True, metavar="NAME", help="Name of the query to delete")
    p_dnq.set_defaults(func=handle_delete_named_query)

    # --- list-named-queries ---
    p_lnq = subparsers.add_parser(
        "list-named-queries",
        help="List all saved named queries accessible from this repo",
        description="List all saved named queries accessible from this repo. No arguments required.",
    )
    p_lnq.set_defaults(func=handle_list_named_queries)

    # --- colonize-hive ---
    p_colonize = subparsers.add_parser(
        "colonize-hive",
        help="Create and register a new hive",
        description="Create and register a new hive. A hive is a directory where related tickets are stored.",
    )
    p_colonize.add_argument("--name", required=False, default=None, help='Display name for the hive (e.g. "Back End"). Normalized internally. Optional when a .hive/identity.json marker exists at the target path.')  # noqa: E501
    p_colonize.add_argument("--path", required=True, metavar="PATH", help="Absolute path where the hive will be created. Does not need to exist.")  # noqa: E501
    p_colonize.add_argument("--child-tiers", default=None, dest="child_tiers", metavar="JSON", help='Optional per-hive tier config as JSON dict mapping tier keys to [singular, plural] names. e.g. {"t1": ["Epic","Epics"], "t2": ["Task","Tasks"]}. Pass {} for bees-only. Defaults to the existing marker, otherwise inherits from scope/global config.')  # noqa: E501
    p_colonize.add_argument("--scope", default=None, metavar="PATTERN", help="Register this hive under the given scope pattern (e.g. /projects/**) instead of the repo root.")  # noqa: E501
    p_colonize.add_argument("--description", default=None, metavar="TEXT", help="Optional short description of the hive's purpose. Defaults to the existing marker's description when omitted; an empty string clears the text.")  # noqa: E501
    p_colonize.add_argument("--status-values", default=None, dest="status_values", metavar="JSON", help='Optional JSON array of allowed status strings (e.g. \'["open","in_progress","done"]\'). Pass "null" to explicitly disable status enforcement for this hive. Defaults to the existing marker, otherwise inherits from scope/global config when omitted.')  # noqa: E501
    p_colonize.add_argument("--allowed-resolvers", default=None, dest="allowed_resolvers", metavar="JSON", help='Optional JSON list of permitted resolver names (e.g. ["my_resolver","default"]). Each name must be registered or built-in. Omission uses the existing marker value; a new hive is unrestricted. null removes the restriction; [] denies every resolver.')  # noqa: E501
    p_colonize.set_defaults(func=handle_colonize_hive)

    # --- list-hives ---
    p_list_hives = subparsers.add_parser(
        "list-hives",
        help="List all registered hives",
        description=(
            "List all registered hives. Each hive entry includes the owning"
            " scope pattern. No arguments required."
        ),
    )
    p_list_hives.set_defaults(func=handle_list_hives)

    # --- abandon-hive ---
    p_abandon = subparsers.add_parser(
        "abandon-hive",
        help="Stop tracking a hive without deleting files",
        description=(
            "Unregister a hive without deleting its files."
            " The hive can be re-registered later with colonize-hive."
        ),
    )
    p_abandon.add_argument("--hive", required=True, metavar="NAME", help="Display name or normalized name of the hive to abandon")  # noqa: E501
    p_abandon.add_argument("--scope", default=None, metavar="PATTERN", help="Abandon the hive only from this exact scope pattern (config key, e.g. /projects/wt/**), instead of every scope matching the current directory. Works when the scope's folder no longer exists. The current directory still applies to the queen write check.")  # noqa: E501
    p_abandon.set_defaults(func=handle_abandon_hive)

    # --- rename-hive ---
    p_rename = subparsers.add_parser(
        "rename-hive",
        help="Rename a hive",
        description="Rename a hive and optionally its folder on disk. Ticket IDs are not affected.",
    )
    p_rename.add_argument("--old-name", required=True, metavar="OLD_NAME", help="Current hive name")
    p_rename.add_argument("--new-name", required=True, metavar="NEW_NAME", help="New hive name")
    p_rename.add_argument(
        "--no-rename-folder",
        dest="rename_folder",
        action="store_false",
        default=True,
        help="Skip renaming the folder on disk (only update config and .hive marker)",
    )
    p_rename.add_argument("--description", default=None, metavar="TEXT", help="Optional new description for the hive.")
    p_rename.set_defaults(func=handle_rename_hive)

    # --- sanitize-hive ---
    p_sanitize = subparsers.add_parser(
        "sanitize-hive",
        help="Validate and auto-fix malformed tickets in a hive",
        description=(
            "Validate and auto-fix malformed tickets in a hive."
            " Returns a list of errors it cannot fix automatically."
        ),
    )
    p_sanitize.add_argument("--hive", required=True, metavar="NAME", help="Display name or normalized name of the hive to sanitize")  # noqa: E501
    p_sanitize.set_defaults(func=handle_sanitize_hive)

    # --- generate-index ---
    p_index = subparsers.add_parser(
        "generate-index",
        help="Generate markdown index of tickets",
        description="Generate index.md files for hives. Omit --hive to generate for all hives.",
    )
    p_index.add_argument("--hive", default=None, help="Hive name to generate index for (omit for all hives)")
    p_index.set_defaults(func=handle_generate_index)

    # --- move-bee ---
    p_move = subparsers.add_parser(
        "move-bee",
        help="Move bee tickets to a different hive",
        description=(
            "Move bee tickets to a different hive. Only bee tickets can be moved."
            " Cemetery is never a valid destination — use undertaker instead."
            " An archived ticket's ID gets an archive_hints entry with its hive and file path."
        ),
    )
    p_move.add_argument("--ids", required=True, nargs="+", metavar="ID", help="One or more bee ticket IDs (e.g. b.amx b.x4f)")  # noqa: E501
    p_move.add_argument("--hive", required=True, metavar="HIVE", help="Destination hive name (friendly or normalized)")
    p_move.add_argument("--force", action="store_true", default=False, help="Skip cross-hive compatibility checks (bypass status/tier mismatch errors).")  # noqa: E501
    p_move.set_defaults(func=handle_move_bee)

    # --- clone ---
    p_clone = subparsers.add_parser(
        "clone",
        help="Clone a bee and its entire subtree with fresh IDs",
        description=(
            "Clone a bee ticket and its entire subtree. Creates a deep copy with fresh IDs. "
            "Cross-references within the cloned tree are remapped to the new IDs; "
            "references to tickets outside the tree are copied as-is. "
            "An archived ticket's ID gets an archive_hints entry with its hive and file path."
        ),
    )
    p_clone.add_argument("--bee-id", required=True, metavar="ID", help="Source bee ticket ID to clone (e.g. b.amx)")
    p_clone.add_argument("--hive", metavar="HIVE", default=None, help="Destination hive name (friendly or normalized). Defaults to source hive.")  # noqa: E501
    p_clone.add_argument("--force", action="store_true", default=False, help="Skip compatibility check when cloning cross-hive.")  # noqa: E501
    p_clone.set_defaults(func=handle_clone_bee)

    # --- undertaker ---
    p_undertaker = subparsers.add_parser(
        "undertaker",
        help="Archive bee tickets matching a query",
        description="Archive bee tickets matching a query into the hive's /cemetery directory. Provide either --query-yaml or --query-name, not both.",  # noqa: E501
    )
    p_undertaker.add_argument("--hive", required=True, metavar="HIVE", help="Hive to operate on")
    undertaker_group = p_undertaker.add_mutually_exclusive_group()
    undertaker_group.add_argument("--query-yaml", default=None, dest="query_yaml", metavar="YAML", help="Ad-hoc YAML query string (run execute-freeform-query -h for syntax) — mutually exclusive with --query-name")  # noqa: E501
    undertaker_group.add_argument("--query-name", default=None, dest="query_name", metavar="NAME", help="Name of a saved named query (run list-named-queries to see available) — mutually exclusive with --query-yaml")  # noqa: E501
    p_undertaker.set_defaults(func=handle_undertaker)

    # --- update-config ---
    p_update_config = subparsers.add_parser(
        "update-config",
        help="Apply pending schema migrations to the global bees config",
        description="Apply all pending schema migrations to the global bees configuration. No arguments required.",
    )
    p_update_config.add_argument(
        "--details", action="store_true", default=False, help="Show pending migrations without applying them"
    )
    p_update_config.set_defaults(func=handle_update_config)

    # --- set-resolver ---
    p_set_resolver = subparsers.add_parser(
        "set-resolver",
        help="Register, update, or remove a named resolver in the global registry",
        description=(
            "Register or update a resolver script under a name in the global registry, "
            "or remove it with --unset. The convention section is extracted automatically "
            "from the script's module docstring."
        ),
    )
    p_set_resolver.add_argument("--name", required=True, help="Resolver name (cannot be 'default')")
    p_set_resolver.add_argument("--path", default=None, metavar="PATH", help="Absolute path to the resolver script (required unless --unset)")  # noqa: E501
    p_set_resolver.add_argument("--timeout", default=None, type=float, metavar="SECONDS", help="Optional timeout in seconds for the resolver")  # noqa: E501
    p_set_resolver.add_argument("--unset", action="store_true", default=False, help="Remove the resolver from the registry")  # noqa: E501
    p_set_resolver.set_defaults(func=handle_set_resolver)

    # --- get-resolvers ---
    p_get_resolvers = subparsers.add_parser(
        "get-resolvers",
        help="List all registered resolvers plus the built-in default",
        description="List all registered resolvers plus the built-in default. No arguments required.",
    )
    p_get_resolvers.set_defaults(func=handle_get_resolvers)

    # --- sting ---
    p_sting = subparsers.add_parser("sting", help="Output bees context for Claude Code sessions")
    p_sting.set_defaults(func=handle_sting)

    # --- setup ---
    p_setup = subparsers.add_parser("setup", help="Configure integrations")
    setup_sub = p_setup.add_subparsers(title="targets", parser_class=BeesArgumentParser)

    # --- setup claude ---
    p_claude = setup_sub.add_parser("claude", help="Configure Claude Code integration")
    claude_sub = p_claude.add_subparsers(title="modes", parser_class=BeesArgumentParser)

    # --- setup claude cli ---
    p_cli_mode = claude_sub.add_parser("cli", help="Install sting hooks only")
    p_cli_mode.add_argument("--remove", action="store_true", default=False, help="Remove hooks")
    p_cli_mode.add_argument("--project", action="store_true", default=False, help="Write to .claude/settings.local.json")  # noqa: E501
    p_cli_mode.set_defaults(func=handle_setup_claude_cli)

    # --- serve ---
    p_serve = subparsers.add_parser("serve", help="Start the MCP server")
    transport_group = p_serve.add_mutually_exclusive_group()
    transport_group.add_argument(
        "--stdio",
        action="store_true",
        default=False,
        help="Run MCP server over stdio transport",
    )
    transport_group.add_argument(
        "--http",
        action="store_true",
        default=False,
        help="Run MCP server over HTTP transport",
    )
    p_serve.add_argument(
        "--host",
        default="127.0.0.1",
        metavar="HOST",
        help="Host to bind the HTTP server to (default: 127.0.0.1)",
    )
    p_serve.add_argument(
        "--port",
        type=int,
        default=None,
        metavar="PORT",
        help="Port to bind the HTTP server to (default: 8000)",
    )
    p_serve.add_argument(
        "--config",
        default=None,
        metavar="PATH",
        help="Path to bees config file",
    )
    p_serve.add_argument(
        "--test-config",
        nargs="?",
        const="",
        default=None,
        dest="test_config",
        metavar="PATH_OR_JSON",
        help="Run with ephemeral in-memory config (no disk writes). "
             "Accepts a file path, inline JSON starting with '{', or no value for empty config.",
    )
    p_serve.set_defaults(func=handle_serve, serve_parser=p_serve)

    # Register --test-config and --config on every non-serve subparser so that
    # main() can enforce mutual exclusion and activate the override before dispatch.
    _non_serve_parsers = [
        p_create, p_show, p_update, p_delete, p_append_body, p_edit_body,
        p_types, p_set_types, p_set_status_values, p_get_status_values,
        p_anq, p_enq, p_efq, p_dnq, p_lnq,
        p_colonize, p_list_hives, p_abandon, p_rename, p_sanitize,
        p_index, p_move, p_clone, p_undertaker, p_update_config, p_set_resolver, p_get_resolvers, p_sting, p_cli_mode,
    ]
    for _p in _non_serve_parsers:
        _p.add_argument("--test-config", nargs="?", const="", default=None, dest="test_config")
        _p.add_argument("--config", default=None)

    return parser


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    parser = build_parser()
    args = parser.parse_args()
    if not hasattr(args, "func"):
        parser.error("a subcommand is required")
    # For non-serve subcommands: enforce --test-config/--config mutual exclusion
    # and activate in-memory override before dispatch.
    # serve handles this itself in handle_serve().
    if args.func != handle_serve:
        # Handle records without lastResort's stderr output; retain caller-installed
        # handlers (e.g. log capture). serve configures its own file logging.
        root_logger = logging.getLogger()
        if not any(isinstance(handler, logging.NullHandler) for handler in root_logger.handlers):
            root_logger.addHandler(logging.NullHandler())
        if getattr(args, "config", None) and getattr(args, "test_config", None) is not None:
            parser.error("Error: --config and --test-config are mutually exclusive.")
        if getattr(args, "config", None):
            set_config_path(args.config)
        elif getattr(args, "test_config", None) is not None:
            try:
                resolved = _resolve_test_config(args.test_config)
            except _TestConfigError as e:
                if e.usage:
                    parser.error(str(e))
                _output_result({"status": "error", "error_type": "invalid_argument", "message": str(e)})
            set_test_config_override(resolved)
            logger.info("Test mode active: running with in-memory config, no changes will be persisted")
    try:
        args.func(args)
    except argparse.ArgumentTypeError as e:
        parser.error(str(e))
    except CONFIG_ERRORS as e:
        # Report precommit config-domain failures as structured JSON with exit 1.
        _output_result(config_load_error_result(e))


if __name__ == "__main__":
    main()
