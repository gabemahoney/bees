"""Linter module for ticket validation.

This module provides the main linter infrastructure for validating tickets,
including scanning tickets from the filesystem and running validation checks.
"""

import json
import logging
import re
import shutil
import tempfile
import time
from collections.abc import Generator
from dataclasses import asdict, dataclass, replace
from dataclasses import field as dataclass_field
from pathlib import Path
from typing import Any

from src import cache
from src.builtin_resolvers import BUILTIN_RESOLVER_NAMES
from src.config import BeesConfig, load_resolver_registry, resolve_child_tiers_for_hive, resolve_status_values_for_hive
from src.constants import GUID_LENGTH, ID_CHARSET
from src.id_utils import generate_guid, is_ticket_id, is_valid_ticket_id, parent_id_from_ticket_id
from src.linter_report import LinterReport, ValidationError
from src.models import Ticket
from src.paths import (
    ForeignSubtree,
    compute_ticket_path,
    find_foreign_subtrees,
    hive_crossing_reason,
    iter_ticket_files_deep,
    walk_hive,
)
from src.reader import read_ticket
from src.writer import write_ticket_file

logger = logging.getLogger(__name__)

DISALLOWED_FIELDS = {"owner", "description", "created_by", "updated_at", "bees_version", "ticket_status"}


@dataclass
class TicketScan:
    """One completed hive scan, retaining duplicate IDs, paths, failures and foreign subtrees."""

    ticket_path_pairs: list[tuple[Ticket, Path]]
    foreign_subtrees: list[ForeignSubtree]
    load_errors: dict[Path, str] = dataclass_field(default_factory=dict)


class TicketScanner:
    """Scanner to load and iterate over all tickets from the filesystem.

    Uses the ticket reader module to load tickets from markdown files
    in the hierarchical hive directory structure. Scans recursively,
    skips hidden directories (.hive/), evicted/ and cemetery/, and never
    enters another hive nested inside this one (a subdirectory with its own
    .hive/ or a registered hive root).

    Tickets in a foreign subtree are not part of the hive and are not yielded:
    a ticket folder can hold arbitrary content, e.g. a test fixture with a
    copy of another hive's tickets (see find_foreign_subtrees()). The subtrees
    skipped by the latest scan are in foreign_subtrees.
    """

    def __init__(self, tickets_dir: str = "tickets", hive_name: str = "default"):
        """Initialize ticket scanner.

        Args:
            tickets_dir: Path to tickets directory (default: 'tickets')
            hive_name: Name of hive to use as prefix for IDs (default: 'default')
        """
        self.tickets_dir = Path(tickets_dir)
        self.hive_name = hive_name
        # Foreign subtrees by root, replaced by each scan
        self.foreign_subtrees: dict[Path, ForeignSubtree] = {}
        # Non-foreign files that could not be loaded, replaced by each scan
        self.load_errors: dict[Path, str] = {}

    def scan_all(self) -> Generator[Ticket, None, None]:
        """Scan and yield all tickets from the filesystem.

        Uses deep directory traversal via iter_ticket_files_deep — enters all
        directories except hidden ones (.hive/), evicted/, /cemetery, and other
        hives nested inside this one, but yields no ticket from a foreign
        subtree (see foreign_subtrees).
        This broader scan allows the linter to find misplaced and invalid tickets.

        Yields:
            Ticket objects (Bee, Task, or Subtask)

        Raises:
            FileNotFoundError: If tickets directory doesn't exist
        """
        for ticket, _ in self.scan_all_with_paths():
            yield ticket

    def scan_all_with_paths(self) -> Generator[tuple[Ticket, Path], None, None]:
        """Scan and yield all tickets paired with their file paths.

        Uses deep directory traversal via iter_ticket_files_deep — enters all
        directories except hidden ones (.hive/), evicted/, /cemetery, and other
        hives nested inside this one.

        Whether a ticket is foreign depends on its ancestors, so every ticket
        file is read before the first is yielded. Tickets in a foreign subtree
        are left out, and their load failures are not logged; the subtrees are
        recorded in foreign_subtrees before the first ticket is yielded.
        Non-foreign failures are recorded as path -> error text in load_errors.

        Yields:
            Tuples of (Ticket, Path) for each ticket file found

        Raises:
            FileNotFoundError: If tickets directory doesn't exist
        """
        self.load_errors = {}
        if not self.tickets_dir.exists():
            raise FileNotFoundError(f"Tickets directory not found: {self.tickets_dir}")

        loaded: list[tuple[Path, Ticket | Exception]] = []
        for md_file in iter_ticket_files_deep(self.tickets_dir):
            try:
                loaded.append((md_file, read_ticket(md_file.stem, file_path=md_file)))
            except Exception as e:
                loaded.append((md_file, e))

        # A parent that is not a string is a field-type error for the linter to report, not an ancestor
        parent_of_file = {
            md_file: result.parent
            for md_file, result in loaded
            if not isinstance(result, Exception) and isinstance(result.parent, str)
        }
        # For a duplicate ID the shallowest file wins, as a copy inside a fixture lies deeper than the original
        parent_of_id: dict[str, str] = {}
        for md_file in sorted(parent_of_file, key=lambda f: len(f.parts)):
            parent_of_id.setdefault(md_file.stem, parent_of_file[md_file])
        children_of_file = {
            md_file: result.children
            for md_file, result in loaded
            if not isinstance(result, Exception) and isinstance(result.children, list)
        }
        foreign_subtrees = find_foreign_subtrees(
            self.tickets_dir,
            [md_file for md_file, _ in loaded],
            parent_of_file.get,
            parent_of_id.get,
            children_of_file.get,
        )
        self.foreign_subtrees = {subtree.root: subtree for subtree in foreign_subtrees}
        foreign_files = {md_file for subtree in foreign_subtrees for md_file in subtree.files}
        self.load_errors = {
            md_file: str(result)
            for md_file, result in loaded
            if md_file not in foreign_files and isinstance(result, Exception)
        }

        for md_file, result in loaded:
            if md_file in foreign_files:
                continue
            if isinstance(result, Exception):
                logger.error(f"Error loading ticket {md_file}: {result}")
                continue
            yield result, md_file


class Linter:
    """Main linter class for orchestrating ticket validation.

    Coordinates ticket scanning, validation checks, and error reporting.
    Validation rules are implemented as methods that can be extended by
    other tasks.
    """

    def __init__(
        self,
        tickets_dir: str = "tickets",
        hive_name: str = "default",
        config: BeesConfig | None = None,
        auto_fix: bool = False,
        all_scope_ticket_map: dict[str, "Ticket"] | None = None,
        auto_fix_dangling_refs: bool = False,
        foreign_ticket_roots: dict[str, Path] | None = None,
        scope_load_errors: dict[Path, str] | None = None,
    ):
        """Initialize linter.

        Args:
            tickets_dir: Path to tickets directory (default: 'tickets')
            hive_name: Name of hive to use as prefix for IDs (default: 'default')
            config: BeesConfig object (optional)
            auto_fix: If True, attempt to automatically fix detected problems (default: False)
            all_scope_ticket_map: Map of all ticket IDs to Ticket objects across all hives
                in the current repo scope. None if any hive failed to load.
            auto_fix_dangling_refs: If True, automatically remove dangling dependency
                references instead of reporting them as errors (default: False).
                Dangling parent references are always reported and never cleared.
            foreign_ticket_roots: Ticket ID -> root of the foreign subtree holding it, for the
                foreign subtrees of the other hives in scope (see TicketScanner.foreign_subtrees).
                A reference to one of these is reported, never cleared, like one into this hive's
                own foreign subtrees, which run() adds. None if the caller has none (default: None)
            scope_load_errors: Failed file paths and load errors from the other scans in scope.
                References to their filename IDs are reported and never cleared. Only this
                hive's own scan failures produce ticket_load_failure errors.
        """
        if auto_fix_dangling_refs and not auto_fix:
            raise ValueError("auto_fix_dangling_refs requires auto_fix=True")
        self.tickets_dir = tickets_dir
        self.hive_name = hive_name
        self.config = config
        self.auto_fix = auto_fix
        self.all_scope_ticket_map = all_scope_ticket_map
        self.auto_fix_dangling_refs = auto_fix_dangling_refs
        self.scanner = TicketScanner(tickets_dir, hive_name)
        # Ticket ID -> file the ticket was scanned from in run(); auto-fixes write back to it
        self._ticket_paths: dict[str, Path] = {}
        # IDs of tickets whose auto-fix write failed in this run; they are not written again
        self._unwritten_ids: set[str] = set()
        # Foreign subtrees found in run(), their roots re-pointed as directory enforcement moves them
        self._foreign_subtrees: list[ForeignSubtree] = []
        # Every spelling a foreign subtree's root has had or may have in run(); no search or cleanup enters them
        self._foreign_roots: list[Path] = []
        # ID of a ticket file found only in a foreign subtree -> the subtree's root, for dangling reference checks
        self._extra_foreign_ticket_roots = dict(foreign_ticket_roots or {})
        self._foreign_ticket_roots: dict[str, Path] = dict(self._extra_foreign_ticket_roots)
        self._scope_load_errors = dict(scope_load_errors or {})
        self._unloadable_ticket_paths: dict[str, tuple[Path, str]] = {}

    def run(self, detect_only: bool = False, *, scan: TicketScan | None = None) -> LinterReport:
        """Run linter validation on all tickets.

        Scans all tickets, runs validation checks, and collects errors
        into a structured report.

        Args:
            detect_only: If True, skip enforce_directory_structure to avoid any
                disk writes. Use this when you only want to detect problems
                without modifying the filesystem. (default: False)
            scan: Completed scan of this hive to reuse, including an empty scan.
                When omitted, scan the filesystem afresh on every run.

        Returns:
            LinterReport containing all validation errors found
        """
        report = LinterReport()

        logger.info("Starting linter scan")

        # Load all tickets into a list for multiple passes (with paths for per-ticket validation)
        if scan is None:
            scan = TicketScan(
                list(self.scanner.scan_all_with_paths()),
                list(self.scanner.foreign_subtrees.values()),
                dict(self.scanner.load_errors),
            )
        ticket_path_pairs = scan.ticket_path_pairs
        tickets = [t for t, _ in ticket_path_pairs]
        ticket_count = len(tickets)
        # Last one wins for a duplicate ID, matching the ticket maps the validators build
        self._ticket_paths = {t.id: p for t, p in ticket_path_pairs}
        self._unwritten_ids = set()
        self._foreign_subtrees = [replace(subtree) for subtree in scan.foreign_subtrees]
        self._foreign_roots = [subtree.root for subtree in self._foreign_subtrees]
        own_ticket_roots: dict[str, Path] = {}
        for subtree in self._foreign_subtrees:
            for ticket_id in subtree.ticket_ids:
                own_ticket_roots.setdefault(ticket_id, subtree.root)
        # This hive's own subtrees are named by where they are in this run, so they win over the caller's
        self._foreign_ticket_roots = {**self._extra_foreign_ticket_roots, **own_ticket_roots}
        self._unloadable_ticket_paths = {}
        for path, load_error in {**self._scope_load_errors, **scan.load_errors}.items():
            self._unloadable_ticket_paths.setdefault(path.stem, (path, load_error))
        for path, load_error in scan.load_errors.items():
            report.add_error(
                ticket_id=path.stem,
                error_type="ticket_load_failure",
                message=f"Could not load ticket file '{path}': {load_error}. Repair the file manually.",
                severity="error",
            )

        # Run per-ticket validation checks
        for ticket, file_path in ticket_path_pairs:
            self.validate_ticket(ticket, report, file_path)

        # Run cross-ticket validation checks
        self.validate_disallowed_fields(tickets, report)
        self.validate_tier_exists(tickets, report)
        self.validate_id_uniqueness(tickets, report)
        self.validate_parent_children_bidirectional(tickets, report)
        self.validate_dependencies_bidirectional(tickets, report)
        # Directory enforcement below may move tickets, so the scanned paths go stale here
        self._ticket_paths = {}

        # Enforce directory structure (skipped in detect_only mode to avoid disk writes)
        if not detect_only:
            self.enforce_directory_structure(tickets, report)

        # Detect empty ticket dirs — runs in all modes; auto_fix controls whether dirs are removed
        self.detect_empty_ticket_dirs(report)

        # Warn about foreign subtrees where they are now, after enforcement moved their owners
        self.report_foreign_subtrees(self._foreign_subtrees, report)

        # Run cycle detection
        cycle_errors = self.detect_cycles(tickets)
        for error in cycle_errors:
            report.errors.append(error)

        logger.info(
            f"Linter scan complete. Scanned {ticket_count} tickets, found {len(report.errors)} validation errors"
        )

        return report

    @staticmethod
    def report_foreign_subtrees(foreign_subtrees: list[ForeignSubtree], report: LinterReport) -> None:
        """Warn once per foreign subtree about the ticket files the scan left out.

        A foreign subtree is a tree of ticket files inside another ticket's
        folder, under a non-ticket directory (see find_foreign_subtrees()). The
        linter leaves it and its tickets untouched: they are not validated,
        rewritten or moved, and the directory is not cleaned up.

        Args:
            foreign_subtrees: The subtrees the scanner skipped
            report: LinterReport to collect the warnings into
        """
        for subtree in foreign_subtrees:
            shown = ", ".join(subtree.ticket_ids[:5])
            if len(subtree.ticket_ids) > 5:
                shown += f", and {len(subtree.ticket_ids) - 5} more"
            report.add_error(
                ticket_id=subtree.owner_id,
                error_type="foreign_ticket_subtree",
                message=f"Directory '{subtree.root}' in the folder of ticket '{subtree.owner_id}' holds "
                f"{len(subtree.ticket_ids)} ticket file(s) that the linter treats as foreign to this hive "
                f"(not claimed by '{subtree.owner_id}' or its lineage) ({shown}); skipped and left untouched",
                severity="warning",
            )

    def validate_ticket(self, ticket: Ticket, report: LinterReport, file_path: Path | None = None) -> None:
        """Run validation checks on a single ticket.

        This is a stub method that will be extended by other tasks to
        add specific validation rules (ID format, uniqueness, bidirectional
        relationships, cycles, etc.).

        Args:
            ticket: Ticket to validate
            report: LinterReport to collect errors into
            file_path: Path to the ticket file on disk (optional, used for path/ID consistency checks)
        """
        # Required fields and field types validation
        self.validate_required_fields(ticket, report)
        self.validate_field_types(ticket, report)

        # Structural constraints
        self.validate_bee_constraints(ticket, report)

        # ID format validation
        self.validate_id_format(ticket, report)

        # reference_materials field presence check for bee tickets
        self.validate_reference_materials_field_presence(ticket, report)

        # reference_materials JSON-serializable validation
        self.validate_reference_materials_json_serializable(ticket, report)

        # Field format validation
        self.validate_title_format(ticket, report)
        self.validate_schema_version(ticket, report)
        self.validate_created_at(ticket, report)

        # Field value validation
        self.validate_status_field(ticket, report)

        # GUID validation
        self.validate_guid(ticket, report, file_path)

        # Path/ID consistency validation (SR-7.3)
        if file_path is not None:
            self.validate_path_matches_id(ticket, report, file_path)

    def validate_required_fields(self, ticket: Ticket, report: LinterReport) -> None:
        """Validate that required fields are present and non-empty.

        Checks that id, type, and title fields exist and are non-empty strings.

        Args:
            ticket: Ticket to validate
            report: LinterReport to collect errors into
        """
        required_fields = ["id", "type", "title"]

        for field in required_fields:
            value = getattr(ticket, field, None)

            if value is None:
                report.add_error(
                    ticket_id=ticket.id if hasattr(ticket, "id") and ticket.id else "unknown",
                    error_type="missing_required_field",
                    message=f"Missing required field: '{field}'",
                    severity="error",
                )
            elif not isinstance(value, str):
                report.add_error(
                    ticket_id=ticket.id,
                    error_type="invalid_field_type",
                    message=f"Field '{field}' must be string, got {type(value).__name__}",
                    severity="error",
                )
            elif not value.strip():
                report.add_error(
                    ticket_id=ticket.id,
                    error_type="missing_required_field",
                    message=f"Required field '{field}' cannot be empty",
                    severity="error",
                )

    def validate_field_types(self, ticket: Ticket, report: LinterReport) -> None:
        """Validate that list fields are lists of strings, parent is string or None, and priority is an integer.

        Args:
            ticket: Ticket to validate
            report: LinterReport to collect errors into
        """
        # Validate list fields
        list_fields = ["tags", "up_dependencies", "down_dependencies", "children"]

        for field in list_fields:
            value = getattr(ticket, field, None)

            if value is not None:
                if not isinstance(value, list):
                    report.add_error(
                        ticket_id=ticket.id,
                        error_type="invalid_field_type",
                        message=f"Field '{field}' must be list, got {type(value).__name__}",
                        severity="error",
                    )
                else:
                    # Check all items are strings
                    for i, item in enumerate(value):
                        if not isinstance(item, str):
                            report.add_error(
                                ticket_id=ticket.id,
                                error_type="invalid_field_type",
                                message=f"Field '{field}' must contain only strings, "
                                f"found {type(item).__name__} at index {i}",
                                severity="error",
                            )

        # Validate parent field
        if ticket.parent is not None and not isinstance(ticket.parent, str):
            report.add_error(
                ticket_id=ticket.id,
                error_type="invalid_field_type",
                message=f"Field 'parent' must be string or None, got {type(ticket.parent).__name__}",
                severity="error",
            )

        # Validate priority: an integer when the key is present (booleans are not integers).
        # A present key with a null or empty value is an error too; the reader reads both as
        # None, so the raw keys tell it apart from an absent key.
        if "priority" in getattr(ticket, "_raw_keys", frozenset()) or ticket.priority is not None:
            priority = ticket.priority
            if isinstance(priority, bool) or not isinstance(priority, int):
                report.add_error(
                    ticket_id=ticket.id,
                    error_type="invalid_field_type",
                    message=f"Field 'priority' must be integer, got {type(priority).__name__}",
                    severity="error",
                )

    def validate_bee_constraints(self, ticket: Ticket, report: LinterReport) -> None:
        """Validate that bees do not have parent field set.

        Args:
            ticket: Ticket to validate
            report: LinterReport to collect errors into
        """
        if ticket.type == "bee" and ticket.parent is not None:
            report.add_error(
                ticket_id=ticket.id,
                error_type="bee_has_parent",
                message=f"Bee ticket '{ticket.id}' must not have parent field set (found parent='{ticket.parent}')",
                severity="error",
            )

    def validate_reference_materials_field_presence(self, ticket: Ticket, report: LinterReport) -> None:
        """Validate that bee tickets have reference_materials field present in frontmatter.

        The reference_materials field must be PRESENT in bee ticket frontmatter. A null/None
        value is valid, but a completely missing reference_materials key is an error.

        Child tier tickets (t1, t2, t3, etc.) are not checked for reference_materials field.

        Args:
            ticket: Ticket to validate
            report: LinterReport to collect errors into
        """
        # Only check bee tickets
        if ticket.type != "bee":
            return

        if "reference_materials" not in getattr(ticket, "_raw_keys", frozenset()):
            report.add_error(
                ticket_id=ticket.id,
                error_type="missing_reference_materials_field",
                message=f"Bee ticket '{ticket.id}' must have 'reference_materials' field in frontmatter",
                severity="error",
            )

    def validate_id_format(self, ticket: Ticket, report: LinterReport) -> None:
        """Validate that ticket ID matches the required format.

        Checks if ticket ID matches the type-prefixed format (b.XXX, t1.XXXX, t2.XXXXX, etc.).

        Args:
            ticket: Ticket to validate
            report: LinterReport to collect errors into
        """
        if not is_valid_ticket_id(ticket.id):
            report.add_error(
                ticket_id=ticket.id,
                error_type="invalid_id",
                message=(
                    f"Ticket ID '{ticket.id}' does not match required type-prefixed format "
                    f"(b.XXX, t1.XXXX, t2.XXXXX, etc.)"
                ),
                severity="error",
            )

    def validate_title_format(self, ticket: Ticket, report: LinterReport) -> None:
        """Validate that ticket title does not contain newlines.

        Args:
            ticket: Ticket to validate
            report: LinterReport to collect errors into
        """
        if "\n" in ticket.title or "\r" in ticket.title:
            report.add_error(
                ticket_id=ticket.id,
                error_type="multiline_title",
                message="Title must not contain newlines",
                severity="warning",
            )

    def validate_schema_version(self, ticket: Ticket, report: LinterReport) -> None:
        """Validate that schema_version field matches version format (x.y or x.y.z).

        Args:
            ticket: Ticket to validate
            report: LinterReport to collect errors into
        """
        schema_version = getattr(ticket, "schema_version", None)
        if (
            schema_version is None
            or not isinstance(schema_version, str)
            or not re.match(r"^\d+\.\d+(\.\d+)?$", schema_version)
        ):
            report.add_error(
                ticket_id=ticket.id,
                error_type="invalid_schema_version",
                message="schema_version must be valid format (x.y or x.y.z)",
                severity="error",
            )

    def validate_created_at(self, ticket: Ticket, report: LinterReport) -> None:
        """Validate that created_at field is present and in valid ISO 8601 format.

        Args:
            ticket: Ticket to validate
            report: LinterReport to collect errors into
        """
        from datetime import datetime

        created_at = getattr(ticket, "created_at", None)
        if created_at is None:
            report.add_error(
                ticket_id=ticket.id,
                error_type="missing_date",
                message="created_at field is missing",
                severity="warning",
            )
        elif isinstance(created_at, datetime):
            return  # Already a valid datetime object
        elif isinstance(created_at, str):
            try:
                datetime.fromisoformat(created_at)
            except ValueError:
                report.add_error(
                    ticket_id=ticket.id,
                    error_type="invalid_date_format",
                    message="created_at must be valid ISO 8601 format",
                    severity="warning",
                )
        else:
            report.add_error(
                ticket_id=ticket.id,
                error_type="invalid_date_format",
                message="created_at must be valid ISO 8601 format",
                severity="warning",
            )

    def validate_status_field(self, ticket: Ticket, report: LinterReport) -> None:
        """Validate status field value against configured status_values.

        Checks ticket.status against the resolved status_values from config.
        If status_values is configured, only values in that list are valid.
        If status_values is None (freeform), any string is valid.

        Args:
            ticket: Ticket to validate
            report: LinterReport to collect errors into
        """
        # Skip if status is None (missing status handled elsewhere or optional)
        if ticket.status is None:
            return

        # Validate type
        if not isinstance(ticket.status, str):
            report.add_error(
                ticket_id=ticket.id,
                error_type="invalid_field_type",
                message="Field 'status' must be string",
                severity="error",
            )
            return

        # Check against configured status_values if config exists
        if self.config and self.hive_name:
            status_values = resolve_status_values_for_hive(self.hive_name, self.config)

            # If status_values is configured (not None), validate against it
            if status_values is not None:
                if ticket.status not in status_values:
                    report.add_error(
                        ticket_id=ticket.id,
                        error_type="invalid_status",
                        message=(
                            f"Field 'status' has value '{ticket.status}'"
                            f" which is not in configured status_values: {status_values}"
                        ),
                        severity="error",
                    )

    def validate_guid(self, ticket: Ticket, report: LinterReport, file_path: Path | None = None) -> None:
        """Validate the guid field on a ticket.

        Checks:
        1. guid must be present (not None)
        2. guid length must equal GUID_LENGTH
        3. All characters in guid must be in ID_CHARSET
        4. guid must start with the ticket's short_id

        Args:
            ticket: Ticket to validate
            report: LinterReport to collect errors into
            file_path: File the ticket was read from (optional); the auto-fixed
                guid is written back to it
        """
        if ticket.guid is None:
            if self.auto_fix:
                short_id = ticket.id.split(".", 1)[1]
                guid = generate_guid(short_id)
                ticket.guid = guid
                first_pending_fix = len(report.fixes)
                report.add_fix(ticket_id=ticket.id, fix_type="add_guid", description=f"Generated guid {guid}")
                self._save_modified_tickets(
                    {ticket.id: ticket},
                    {ticket.id},
                    report,
                    first_pending_fix,
                    file_paths={ticket.id: file_path} if file_path is not None else None,
                )
                return
            report.add_error(
                ticket_id=ticket.id,
                error_type="missing_guid",
                message=f"Ticket '{ticket.id}' is missing required 'guid' field",
                severity="error",
            )
            return

        if len(ticket.guid) != GUID_LENGTH:
            report.add_error(
                ticket_id=ticket.id,
                error_type="invalid_guid_length",
                message=f"Ticket '{ticket.id}' guid length is {len(ticket.guid)}, expected {GUID_LENGTH}",
                severity="error",
            )
            return

        invalid_chars = [c for c in ticket.guid if c not in ID_CHARSET]
        if invalid_chars:
            report.add_error(
                ticket_id=ticket.id,
                error_type="invalid_guid_charset",
                message=f"Ticket '{ticket.id}' guid contains invalid characters: {invalid_chars}",
                severity="error",
            )
            return

        short_id = ticket.id.split(".", 1)[1].replace(".", "")
        if not ticket.guid.startswith(short_id):
            report.add_error(
                ticket_id=ticket.id,
                error_type="invalid_guid_prefix",
                message=(
                    f"Ticket '{ticket.id}' guid must start with short_id"
                    f" '{short_id}', got '{ticket.guid[:len(short_id)]}'"
                ),
                severity="error",
            )

    def validate_path_matches_id(self, ticket: Ticket, report: LinterReport, file_path: Path) -> None:
        """Validate that the ticket's file path is consistent with its ID (SR-7.3).

        Checks that both the containing directory name and the filename stem
        match the ticket's frontmatter 'id' field.

        Args:
            ticket: Ticket to validate
            report: LinterReport to collect errors into
            file_path: Path to the ticket file on disk
        """
        dir_name = file_path.parent.name
        file_stem = file_path.stem

        mismatches = []
        if dir_name != ticket.id:
            mismatches.append(f"directory name '{dir_name}' does not match ticket id '{ticket.id}'")
        if file_stem != ticket.id:
            mismatches.append(f"filename stem '{file_stem}' does not match ticket id '{ticket.id}'")

        if mismatches:
            report.add_error(
                ticket_id=ticket.id,
                error_type="path_id_mismatch",
                message=f"Path/ID mismatch for '{file_path}': {'; '.join(mismatches)}",
                severity="error",
            )

    def validate_reference_materials_json_serializable(self, ticket: Ticket, report: LinterReport) -> None:
        """Validate that reference_materials field is JSON-serializable and well-structured.

        Only applies to bee tickets. A null reference_materials value is valid.
        When present, must be a list of dicts each with a required 'value' key and
        optional 'resolver' string key. Unregistered resolver names are flagged as warnings.

        Args:
            ticket: Ticket to validate
            report: LinterReport to collect errors into
        """
        # Only check bee tickets
        if ticket.type != "bee":
            return

        # Null/None reference_materials is valid
        if ticket.reference_materials is None:
            return

        # Empty list is valid
        if ticket.reference_materials == []:
            return

        # Must be a list
        if not isinstance(ticket.reference_materials, list):
            report.add_error(
                ticket_id=ticket.id,
                error_type="invalid_field_type",
                message="reference_materials field must be null, empty list, or list of dicts",
                severity="error",
            )
            return

        # Validate each entry
        registry = load_resolver_registry()
        for i, entry in enumerate(ticket.reference_materials):
            if not isinstance(entry, dict):
                report.add_error(
                    ticket_id=ticket.id,
                    error_type="invalid_field_type",
                    message=f"reference_materials[{i}] must be a dict",
                    severity="error",
                )
                continue

            if "value" not in entry:
                report.add_error(
                    ticket_id=ticket.id,
                    error_type="invalid_field_type",
                    message=f"reference_materials[{i}] is missing required 'value' key",
                    severity="error",
                )

            resolver = entry.get("resolver")
            if resolver is not None:
                if not isinstance(resolver, str):
                    report.add_error(
                        ticket_id=ticket.id,
                        error_type="invalid_field_type",
                        message=f"reference_materials[{i}] 'resolver' must be a string",
                        severity="error",
                    )
                elif resolver not in BUILTIN_RESOLVER_NAMES and resolver not in registry:
                    report.add_error(
                        ticket_id=ticket.id,
                        error_type="unknown_resolver",
                        message=(
                            f"reference_materials[{i}] references unregistered resolver '{resolver}'"
                        ),
                        severity="warning",
                    )

        # Try to serialize to JSON
        try:
            json.dumps(ticket.reference_materials)
        except TypeError:
            report.add_error(
                ticket_id=ticket.id,
                error_type="invalid_field_type",
                message="reference_materials field must be JSON-serializable",
                severity="error",
            )

    def validate_disallowed_fields(self, tickets: list[Ticket], report: LinterReport) -> None:
        """Validate that tickets do not contain disallowed fields in frontmatter.

        Checks raw frontmatter keys (stashed on ticket._raw_keys by the reader)
        for presence of deprecated or disallowed fields.
        Each disallowed field found generates a separate error.

        Args:
            tickets: List of all tickets to check
            report: LinterReport to collect errors into
        """
        for ticket in tickets:
            for key in getattr(ticket, '_raw_keys', frozenset()):
                if key in DISALLOWED_FIELDS:
                    report.add_error(
                        ticket_id=ticket.id,
                        error_type="disallowed_field",
                        message=f"Ticket '{ticket.id}' contains disallowed field '{key}'",
                        severity="error",
                    )

    def _get_expected_parent_type(self, ticket_type: str, child_tiers: dict[str, Any]) -> str | None:
        """Get expected parent type for a given ticket type from child_tiers config.

        Args:
            ticket_type: Type of the ticket (e.g., 'bee', 't1', 't2', 't3')
            child_tiers: Dictionary of tier keys to ChildTierConfig objects

        Returns:
            Expected parent type string, or None if ticket_type is 'bee' or invalid
        """
        # Bees have no parent
        if ticket_type == "bee":
            return None

        # Bees-only system: empty child_tiers dict means only bees exist
        if not child_tiers:
            # Any non-bee type in bees-only system is invalid (handled by validate_tier_exists)
            return None

        # Extract tier number from type (e.g., "t2" -> 2)
        if not ticket_type.startswith("t"):
            return None

        try:
            tier_num = int(ticket_type[1:])
        except (ValueError, IndexError):
            return None

        # t1 always has bee as parent
        if tier_num == 1:
            return "bee"

        # t2 and higher have previous tier as parent (e.g., t2 expects t1, t3 expects t2)
        expected_parent = f"t{tier_num - 1}"

        # Verify expected parent exists in config
        if expected_parent not in child_tiers:
            return None

        return expected_parent

    def _get_expected_child_type(self, ticket_type: str, child_tiers: dict[str, Any]) -> str | None:
        """Get expected child type for a given ticket type from child_tiers config.

        Args:
            ticket_type: Type of the ticket (e.g., 'bee', 't1', 't2', 't3')
            child_tiers: Dictionary of tier keys to ChildTierConfig objects

        Returns:
            Expected child type string, or None if ticket has no valid children
        """
        # Bees-only system: empty child_tiers dict means only bees exist
        if not child_tiers:
            return None

        # Bees have t1 as children
        if ticket_type == "bee":
            return "t1" if "t1" in child_tiers else None

        # Extract tier number from type (e.g., "t2" -> 2)
        if not ticket_type.startswith("t"):
            return None

        try:
            tier_num = int(ticket_type[1:])
        except (ValueError, IndexError):
            return None

        # Next tier is child type (e.g., t1 expects t2, t2 expects t3)
        expected_child = f"t{tier_num + 1}"

        # Verify expected child exists in config
        if expected_child not in child_tiers:
            return None

        return expected_child

    def validate_parent_field(
        self,
        ticket: Ticket,
        report: LinterReport,
        ticket_map: dict[str, Ticket],
    ) -> None:
        """Validate parent field format, ID consistency and existence.

        Args:
            ticket: Ticket to validate
            report: LinterReport to collect errors into
            ticket_map: Map of ticket IDs to Ticket objects
        """
        # Skip if ticket is a bee (bees have no parent)
        if ticket.type == "bee":
            return

        parent_id = ticket.parent

        if self._has_parent_id_mismatch(ticket):
            encoded_parent = parent_id_from_ticket_id(ticket.id)
            message = (
                f"Ticket '{ticket.id}' has frontmatter parent '{parent_id}', but its ID encodes "
                f"parent '{encoded_parent}'. Set 'parent: {encoded_parent}' to restore the ID-encoded parent."
            )
            ticket_path = self._ticket_paths.get(ticket.id)
            expected_path = compute_ticket_path(ticket.id, Path(self.tickets_dir))
            if ticket_path is not None and ticket_path.resolve() != expected_path.resolve():
                message += f" The file '{ticket_path}' sits off its ID path '{expected_path}'; restore it manually."
            report.add_error(
                ticket_id=ticket.id,
                error_type="parent_id_mismatch",
                message=message,
                severity="error",
            )

        # Missing child parents are mismatches too; skip format/existence checks only after reporting them.
        if not parent_id:
            return

        # Validate parent ID format
        if not is_valid_ticket_id(parent_id):
            report.add_error(
                ticket_id=ticket.id,
                error_type="invalid_parent_id",
                message=f"Ticket '{ticket.id}' has invalid parent ID format: '{parent_id}'",
                severity="error",
            )
            return

        if parent_id in self._unloadable_ticket_paths:
            self._report_ref_to_unloadable_ticket(ticket, "dangling_parent", "parent", parent_id, report)
            return

        # Check for dangling parent reference across all hives in scope
        if self.all_scope_ticket_map is not None and parent_id not in self.all_scope_ticket_map:
            if parent_id in self._foreign_ticket_roots:
                self._report_ref_in_foreign_subtree(ticket, "dangling_parent", "parent", parent_id, report)
            else:
                report.add_error(
                    ticket_id=ticket.id,
                    error_type="dangling_parent",
                    message=(
                        f"Ticket '{ticket.id}' references non-existent parent '{parent_id}'"
                        " (not found in any hive)"
                    ),
                    severity="error",
                )
            return

        # Check parent exists in ticket_map (only when all-scope map unavailable;
        # when it is available, cross-hive parents are already validated above)
        if self.all_scope_ticket_map is None and parent_id not in ticket_map:
            report.add_error(
                ticket_id=ticket.id,
                error_type="orphaned_ticket",
                message=f"Ticket '{ticket.id}' references non-existent parent: '{parent_id}'",
                severity="error",
            )

    @staticmethod
    def _has_parent_id_mismatch(ticket: Ticket) -> bool:
        """Whether a child's parent contradicts its valid, hierarchical ticket ID."""
        return (
            ticket.type != "bee"
            and is_valid_ticket_id(ticket.id)
            and ticket.parent != parent_id_from_ticket_id(ticket.id)
        )

    def _report_ref_in_foreign_subtree(
        self, ticket: Ticket, error_type: str, field: str, ref_id: str, report: LinterReport
    ) -> None:
        """Report an error for a reference to a ticket found only in one of this hive's foreign subtrees.

        The ticket may be one the hive lost track of rather than a missing one
        (e.g. hand-placed under a non-ticket directory in another ticket's
        folder), so the reference is never cleared, even with auto_fix_dangling_refs.

        Args:
            ticket: Ticket holding the reference
            error_type: Error type to report
            field: Name of the field holding the reference
            ref_id: The referenced ticket ID
            report: LinterReport to collect the error into
        """
        report.add_error(
            ticket_id=ticket.id,
            error_type=error_type,
            message=(
                f"Ticket '{ticket.id}' {field} references '{ref_id}', which was found only in "
                f"foreign subtree '{self._foreign_ticket_roots[ref_id]}'; not cleared"
            ),
            severity="error",
        )

    def _report_ref_to_unloadable_ticket(
        self, ticket: Ticket, error_type: str, field: str, ref_id: str, report: LinterReport
    ) -> None:
        """Preserve a reference whose target file exists but could not be loaded."""
        path, load_error = self._unloadable_ticket_paths[ref_id]
        report.add_error(
            ticket_id=ticket.id,
            error_type=error_type,
            message=(
                f"Ticket '{ticket.id}' {field} references '{ref_id}', whose file '{path}' "
                f"could not be loaded: {load_error}; not cleared"
            ),
            severity="error",
        )

    def validate_children_field(self, ticket: Ticket, report: LinterReport, ticket_map: dict[str, Ticket]) -> None:
        """Validate children field format and types.

        Args:
            ticket: Ticket to validate
            report: LinterReport to collect errors into
            ticket_map: Map of ticket IDs to Ticket objects
        """
        # Load config to get child_tiers
        from src.config import load_bees_config

        config = load_bees_config()

        if not config or self.hive_name not in config.hives:
            return

        child_tiers = resolve_child_tiers_for_hive(self.hive_name, config)
        if not child_tiers:
            return

        # Get expected child type for this ticket
        expected_child_type = self._get_expected_child_type(ticket.type, child_tiers)

        for child_id in (ticket.children or []):
            # Validate child ID format
            if not is_valid_ticket_id(child_id):
                report.add_error(
                    ticket_id=ticket.id,
                    error_type="invalid_child_id",
                    message=f"Ticket '{ticket.id}' has invalid child ID format: '{child_id}'",
                    severity="error",
                )
                continue

            # If child exists in ticket_map, validate child type
            child_ticket = ticket_map.get(child_id)
            if child_ticket and expected_child_type:
                if child_ticket.type != expected_child_type:
                    report.add_error(
                        ticket_id=ticket.id,
                        error_type="invalid_child_type",
                        message=(
                            f"Ticket '{ticket.id}' (type {ticket.type}) has child '{child_id}' "
                            f"with type {child_ticket.type}, expected {expected_child_type}"
                        ),
                        severity="error",
                    )

    def validate_up_dependencies_field(
        self,
        ticket: Ticket,
        report: LinterReport,
        ticket_map: dict[str, Ticket],
        modified_tickets: set | None = None,
    ) -> None:
        """Validate up_dependencies field format and cross-type consistency.

        Args:
            ticket: Ticket to validate
            report: LinterReport to collect errors into
            ticket_map: Map of ticket IDs to Ticket objects
            modified_tickets: Optional set to accumulate IDs of tickets modified by auto-fix
        """
        for upstream_id in list(ticket.up_dependencies):
            # Validate upstream ID format
            if not is_valid_ticket_id(upstream_id):
                report.add_error(
                    ticket_id=ticket.id,
                    error_type="invalid_dependency_id",
                    message=f"Ticket '{ticket.id}' has invalid up_dependencies ID format: '{upstream_id}'",
                    severity="error",
                )
                continue

            if upstream_id in self._unloadable_ticket_paths:
                self._report_ref_to_unloadable_ticket(
                    ticket, "dangling_dependency", "up_dependencies", upstream_id, report
                )
                continue

            # Check for dangling reference across all hives in scope
            if self.all_scope_ticket_map is not None and upstream_id not in self.all_scope_ticket_map:
                if upstream_id in self._foreign_ticket_roots:
                    self._report_ref_in_foreign_subtree(
                        ticket, "dangling_dependency", "up_dependencies", upstream_id, report
                    )
                elif self.auto_fix_dangling_refs and modified_tickets is not None:
                    ticket.up_dependencies.remove(upstream_id)
                    modified_tickets.add(ticket.id)
                    report.add_fix(
                        ticket_id=ticket.id,
                        fix_type="remove_dangling_dependency",
                        description=f"Removed dangling up_dependency '{upstream_id}' from ticket '{ticket.id}'",
                    )
                else:
                    report.add_error(
                        ticket_id=ticket.id,
                        error_type="dangling_dependency",
                        message=f"Ticket '{ticket.id}' up_dependencies references non-existent ticket '{upstream_id}'",
                        severity="error",
                    )
                continue

            # If upstream exists, validate type consistency
            upstream_ticket = ticket_map.get(upstream_id)
            if upstream_ticket and upstream_ticket.type != ticket.type:
                report.add_error(
                    ticket_id=ticket.id,
                    error_type="cross_type_dependency",
                    message=(
                        f"Ticket '{ticket.id}' (type {ticket.type}) has upstream dependency "
                        f"'{upstream_id}' with type {upstream_ticket.type}, types must match"
                    ),
                    severity="error",
                )

    def validate_down_dependencies_field(
        self,
        ticket: Ticket,
        report: LinterReport,
        ticket_map: dict[str, Ticket],
        modified_tickets: set | None = None,
    ) -> None:
        """Validate down_dependencies field format and cross-type consistency.

        Args:
            ticket: Ticket to validate
            report: LinterReport to collect errors into
            ticket_map: Map of ticket IDs to Ticket objects
            modified_tickets: Optional set to accumulate IDs of tickets modified by auto-fix
        """
        for downstream_id in list(ticket.down_dependencies):
            # Validate downstream ID format
            if not is_valid_ticket_id(downstream_id):
                report.add_error(
                    ticket_id=ticket.id,
                    error_type="invalid_dependency_id",
                    message=f"Ticket '{ticket.id}' has invalid down_dependencies ID format: '{downstream_id}'",
                    severity="error",
                )
                continue

            if downstream_id in self._unloadable_ticket_paths:
                self._report_ref_to_unloadable_ticket(
                    ticket, "dangling_dependency", "down_dependencies", downstream_id, report
                )
                continue

            # Check for dangling reference across all hives in scope
            if self.all_scope_ticket_map is not None and downstream_id not in self.all_scope_ticket_map:
                if downstream_id in self._foreign_ticket_roots:
                    self._report_ref_in_foreign_subtree(
                        ticket, "dangling_dependency", "down_dependencies", downstream_id, report
                    )
                elif self.auto_fix_dangling_refs and modified_tickets is not None:
                    ticket.down_dependencies.remove(downstream_id)
                    modified_tickets.add(ticket.id)
                    report.add_fix(
                        ticket_id=ticket.id,
                        fix_type="remove_dangling_dependency",
                        description=f"Removed dangling down_dependency '{downstream_id}' from ticket '{ticket.id}'",
                    )
                else:
                    report.add_error(
                        ticket_id=ticket.id,
                        error_type="dangling_dependency",
                        message=(
                            f"Ticket '{ticket.id}' down_dependencies references"
                            f" non-existent ticket '{downstream_id}'"
                        ),
                        severity="error",
                    )
                continue

            # If downstream exists, validate type consistency
            downstream_ticket = ticket_map.get(downstream_id)
            if downstream_ticket and downstream_ticket.type != ticket.type:
                report.add_error(
                    ticket_id=ticket.id,
                    error_type="cross_type_dependency",
                    message=(
                        f"Ticket '{ticket.id}' (type {ticket.type}) has downstream dependency "
                        f"'{downstream_id}' with type {downstream_ticket.type}, types must match"
                    ),
                    severity="error",
                )

    def validate_tier_exists(self, tickets: list[Ticket], report: LinterReport) -> None:
        """Validate that all ticket types are defined in child_tiers config.

        Checks each ticket's type against valid tier types defined in config.
        The 'bee' type is always valid (immutable base type).

        Args:
            tickets: List of all tickets to check
            report: LinterReport to collect errors into
        """
        # Load config to get valid tier types
        from src.config import load_bees_config

        config = load_bees_config()

        # Build set of valid types
        # - "bee" is always valid (immutable base type)
        # - Configured tier types (t1, t2, t3, etc.) from child_tiers
        valid_types = {"bee"}

        if config and self.hive_name in config.hives:
            child_tiers = resolve_child_tiers_for_hive(self.hive_name, config)
            if child_tiers:
                valid_types.update(child_tiers.keys())

        # Check each ticket's type
        for ticket in tickets:
            if ticket.type not in valid_types:
                report.add_error(
                    ticket_id=ticket.id,
                    error_type="unknown_tier",
                    message=f"Ticket {ticket.id} has type '{ticket.type}' which is not defined in child_tiers",
                    severity="error",
                )

    def validate_id_uniqueness(self, tickets: list[Ticket], report: LinterReport) -> None:
        """Validate that all ticket IDs are unique (case-insensitive comparison).

        Scans all tickets and detects duplicate IDs across all ticket types.
        IDs are compared case-insensitively per SR-7.2.

        Args:
            tickets: List of all tickets to check
            report: LinterReport to collect errors into
        """
        seen_ids = {}

        for ticket in tickets:
            ticket_id = ticket.id.lower()
            if ticket_id in seen_ids:
                # Duplicate found
                report.add_error(
                    ticket_id=ticket.id,
                    error_type="duplicate_id",
                    message=f"Duplicate ticket ID '{ticket.id}' found (also in {seen_ids[ticket_id]})",
                    severity="error",
                )
            else:
                seen_ids[ticket_id] = ticket.type

    def validate_parent_children_bidirectional(self, tickets: list[Ticket], report: LinterReport) -> None:
        """Validate parent/children relationships with asymmetric policy.

        For each ticket with a parent field, verifies the parent ticket lists
        this ticket in its children field (child→parent direction enforced).

        Parent→child direction is NOT enforced: parents may list children that
        don't list them back (asymmetric policy per SR-6.2).

        When auto_fix is enabled, attempts to fix orphaned child→parent relationships.
        A fix stays in report.fixes only if its ticket is written to disk.

        Args:
            tickets: List of all tickets to check
            report: LinterReport to collect errors into
        """
        # Create a lookup map for quick ticket access by ID
        ticket_map = {ticket.id: ticket for ticket in tickets}
        modified_tickets = set()
        first_pending_fix = len(report.fixes)

        for ticket in tickets:
            # Validate parent field format and existence
            self.validate_parent_field(ticket, report, ticket_map)

            # Validate children field format and types
            self.validate_children_field(ticket, report, ticket_map)

        # Validate tier hierarchy (parent type matches config expectations)
        # Load config to get child_tiers
        from src.config import load_bees_config

        config = load_bees_config()

        if config and self.hive_name in config.hives:
            child_tiers = resolve_child_tiers_for_hive(self.hive_name, config)
            if child_tiers:
                for ticket in tickets:
                    if ticket.parent and ticket.parent not in self._unloadable_ticket_paths:
                        parent_ticket = ticket_map.get(ticket.parent)
                        if not parent_ticket:
                            # Parent doesn't exist (handled by other validators)
                            continue

                        # Get expected parent type for this child's type
                        expected_parent_type = self._get_expected_parent_type(ticket.type, child_tiers)

                        # Check if parent type matches expected
                        if expected_parent_type is not None and parent_ticket.type != expected_parent_type:
                            report.add_error(
                                ticket_id=ticket.id,
                                error_type="invalid_tier_parent",
                                message=(
                                    f"Ticket {ticket.id} (type {ticket.type}) has invalid parent type "
                                    f"{parent_ticket.type}, expected {expected_parent_type}"
                                ),
                                severity="error",
                            )

        invalid_parent_ids = {
            error.ticket_id
            for error in report.errors
            if error.error_type in {"bee_has_parent", "parent_id_mismatch", "invalid_tier_parent"}
        }
        for ticket in tickets:
            if ticket.type == "bee" or ticket.id in invalid_parent_ids:
                continue

            # Check if ticket has a parent
            if ticket.parent:
                parent_id = ticket.parent
                if parent_id in self._unloadable_ticket_paths:
                    continue
                parent_ticket = ticket_map.get(parent_id)

                if not parent_ticket:
                    # Parent ticket doesn't exist (handled by validate_parent_field)
                    continue

                # Verify parent lists this ticket in its children
                if ticket.id not in (parent_ticket.children or []):
                    if self.auto_fix:
                        # Auto-fix: Add this ticket to parent's children
                        if parent_ticket.children is None:
                            parent_ticket.children = []
                        parent_ticket.children.append(ticket.id)
                        modified_tickets.add(parent_id)
                        report.add_fix(
                            ticket_id=parent_id,
                            fix_type="add_child",
                            description=f"Added '{ticket.id}' to children of '{parent_id}'",
                        )
                    else:
                        report.add_error(
                            ticket_id=ticket.id,
                            error_type="orphaned_ticket",
                            message=f"Ticket '{ticket.id}' lists '{parent_id}' as parent, "
                            f"but '{parent_id}' does not list '{ticket.id}' in its children",
                            severity="error",
                        )

        # Write modified tickets back to filesystem
        if self.auto_fix and modified_tickets:
            self._save_modified_tickets(ticket_map, modified_tickets, report, first_pending_fix)

    def validate_dependencies_bidirectional(self, tickets: list[Ticket], report: LinterReport) -> None:
        """Validate bidirectional consistency of dependency relationships.

        For each ticket with up_dependencies, verifies each upstream ticket
        lists this ticket in its down_dependencies. For each ticket with
        down_dependencies, verifies each downstream ticket lists this ticket
        in its up_dependencies.

        When auto_fix is enabled, attempts to fix orphaned dependency relationships.
        A fix stays in report.fixes only if its ticket is written to disk.

        Args:
            tickets: List of all tickets to check
            report: LinterReport to collect errors into
        """
        # Create a lookup map for quick ticket access by ID
        ticket_map = {ticket.id: ticket for ticket in tickets}
        modified_tickets = set()
        first_pending_fix = len(report.fixes)

        for ticket in tickets:
            # Validate dependency field formats and cross-type consistency
            self.validate_up_dependencies_field(ticket, report, ticket_map, modified_tickets)
            self.validate_down_dependencies_field(ticket, report, ticket_map, modified_tickets)
            # Check up_dependencies (this ticket depends on upstream tickets)
            for upstream_id in ticket.up_dependencies:
                if upstream_id in self._unloadable_ticket_paths:
                    continue
                upstream_ticket = ticket_map.get(upstream_id)

                if not upstream_ticket:
                    # Upstream ticket doesn't exist (handled by other validators)
                    continue

                # Verify upstream ticket lists this ticket in down_dependencies
                if ticket.id not in upstream_ticket.down_dependencies:
                    if self.auto_fix:
                        # Auto-fix: Add this ticket to upstream's down_dependencies
                        upstream_ticket.down_dependencies.append(ticket.id)
                        modified_tickets.add(upstream_id)
                        report.add_fix(
                            ticket_id=upstream_id,
                            fix_type="add_down_dependency",
                            description=f"Added '{ticket.id}' to down_dependencies of '{upstream_id}'",
                        )
                    else:
                        report.add_error(
                            ticket_id=ticket.id,
                            error_type="orphaned_dependency",
                            message=f"Ticket '{ticket.id}' lists '{upstream_id}' in up_dependencies, "
                            f"but '{upstream_id}' does not list '{ticket.id}' in its down_dependencies",
                            severity="error",
                        )

            # Check down_dependencies (downstream tickets depend on this ticket)
            for downstream_id in ticket.down_dependencies:
                if downstream_id in self._unloadable_ticket_paths:
                    continue
                downstream_ticket = ticket_map.get(downstream_id)

                if not downstream_ticket:
                    # Downstream ticket doesn't exist (handled by other validators)
                    continue

                # Verify downstream ticket lists this ticket in up_dependencies
                if ticket.id not in downstream_ticket.up_dependencies:
                    if self.auto_fix:
                        # Auto-fix: Add this ticket to downstream's up_dependencies
                        downstream_ticket.up_dependencies.append(ticket.id)
                        modified_tickets.add(downstream_id)
                        report.add_fix(
                            ticket_id=downstream_id,
                            fix_type="add_up_dependency",
                            description=f"Added '{ticket.id}' to up_dependencies of '{downstream_id}'",
                        )
                    else:
                        report.add_error(
                            ticket_id=ticket.id,
                            error_type="missing_backlink",
                            message=f"Ticket '{ticket.id}' lists '{downstream_id}' in down_dependencies, "
                            f"but '{downstream_id}' does not list '{ticket.id}' in its up_dependencies",
                            severity="error",
                        )

        # Write modified tickets back to filesystem
        if self.auto_fix and modified_tickets:
            self._save_modified_tickets(ticket_map, modified_tickets, report, first_pending_fix)

    def detect_empty_ticket_dirs(self, report: LinterReport) -> None:
        """Detect and optionally remove ticket directories that contain no .md file.

        A ticket directory can be left without a corresponding ticket file when
        generate_child_tier_id() claims a directory via mkdir but the subsequent
        write_ticket_file() call fails. These orphaned directories permanently block
        that ticket ID from future use.

        Directories newer than 10 minutes are skipped to avoid racing in-flight
        ticket creation. Every directory below the hive root is checked except
        those of another hive nested inside this one and foreign subtrees (see
        report_foreign_subtrees()), which are neither reported nor removed.

        In auto-fix mode, orphaned directories are removed via dir_path.rmdir().
        In report-only mode, each orphaned directory is added as a LinterError.

        Args:
            report: LinterReport to collect errors and fixes into
        """
        tickets_dir = Path(self.tickets_dir)
        if not tickets_dir.exists():
            return

        cutoff = time.time() - 600  # 10 minutes

        for dirpath, _dirs, files in walk_hive(tickets_dir, skip_dirs=self._foreign_roots):
            dir_path = Path(dirpath)
            if dir_path == tickets_dir:
                continue

            dir_name = dir_path.name
            if not is_ticket_id(dir_name):
                continue

            # Check if the expected ticket file exists (not just any .md file)
            # Using an exact check avoids false positives from macOS resource fork
            # files like ._b.xxx.md which match glob("*.md") but are not ticket files.
            if f"{dir_name}.md" in files:
                continue

            # Skip recently created directories (in-flight ticket creation)
            try:
                mtime = dir_path.stat().st_mtime
            except OSError:
                continue

            if mtime >= cutoff:
                continue

            # Directory is old and has no ticket file — act on it
            if self.auto_fix:
                try:
                    dir_path.rmdir()
                    logger.info(f"Removed empty ticket directory: {dir_path}")
                    report.add_fix(
                        ticket_id=dir_name,
                        fix_type="remove_empty_dir",
                        description=f"Removed empty ticket directory with no .md file: {dir_path}",
                    )
                except OSError as e:
                    logger.error(f"Failed to remove empty ticket directory {dir_path}: {e}")
            else:
                report.add_error(
                    ticket_id=dir_name,
                    error_type="empty_ticket_dir",
                    message=f"Directory '{dir_path}' matches a ticket ID pattern but contains no .md file",
                    severity="error",
                )

    def _build_enforcement_path_map(self) -> dict[str, Path]:
        """Find each ID's first deep-walk match, excluding current foreign roots.

        Unlike the last-scanned-copy map used for validation writes, this map
        preserves find_ticket_file()'s first-match choice, even for unloadable
        files. Rebuild after a move: descendants and duplicate walk order may
        have changed, including when a merge only partly succeeded.
        """
        paths: dict[str, Path] = {}
        for path in iter_ticket_files_deep(Path(self.tickets_dir), skip_dirs=self._foreign_roots):
            paths.setdefault(path.parent.name, path)
        return paths

    def enforce_directory_structure(self, tickets: list[Ticket], report: LinterReport) -> None:
        """Enforce hierarchical directory structure based on parent relationships.

        For each ticket with a parent, verifies the ticket's directory is located under
        the parent's directory. If not, automatically moves the ticket's directory (and
        all its children) to the correct location (see _move_ticket_dir()).

        For bees (tickets with no parent), verifies the directory is at hive root level.

        Tickets are checked parents first (see _order_parents_first()), so a
        child's expected directory is computed from where its parent is after
        the parent's own move, e.g. a bee misplaced inside its child's directory
        moves out before the child is checked.

        This rule auto-moves misplaced tickets only when their parent links are valid.
        An ID with an unloadable copy, and descendants referring to it, are skipped:
        a readable duplicate cannot establish which file or parent location to use.
        Invalid parent links likewise block descendants. No move may carry a
        ticket away from its immutable ID path, including inside an ancestor.
        A parent contradicting the ticket ID, a parent on a bee, or an invalid
        parent tier is reported without moving the ticket or rewriting its parent.
        Otherwise frontmatter is the source of truth for the directory structure.
        A move never deletes anything: an existing target directory is merged
        into, and a move that would nest the target inside the ticket's own
        directory or overwrite an entry of the target is reported as a
        move_target_conflict error instead. A move out of or into another hive
        nested inside this one, one that would carry such a hive along with the
        ticket's directory, or one into an existing directory holding such a
        hive, is never made; it is reported as a cross_hive_move_blocked error
        instead. Files are located without entering a foreign subtree (see
        report_foreign_subtrees()), so a copy of a ticket inside one is never
        taken for the ticket's file or its parent's directory.

        An invocation-local map finds ticket and parent paths with one deep
        walk while no directories move. It is discarded before every move
        attempt, including refused and failed moves. The next lookup rebuilds
        it after _move_ticket_dir() has repointed foreign roots, recovering
        carried descendants, partial merges and changes to duplicate order.

        Args:
            tickets: List of all tickets to check
            report: LinterReport to collect fixes and errors into
        """
        # Create a lookup map for quick ticket access by ID
        ticket_map = {ticket.id: ticket for ticket in tickets}

        hive_path = Path(self.tickets_dir)
        ticket_paths: dict[str, Path] | None = None
        invalid_parent_ids = {
            error.ticket_id
            for error in report.errors
            if error.error_type in {"bee_has_parent", "parent_id_mismatch", "invalid_tier_parent"}
        }
        blocked_ids = invalid_parent_ids | self._unloadable_ticket_paths.keys()

        for ticket in self._order_parents_first(tickets, ticket_map):
            if (
                ticket.id in blocked_ids
                or (isinstance(ticket.parent, str) and ticket.parent in blocked_ids)
                or self._has_parent_id_mismatch(ticket)
                or (ticket.type == "bee" and ticket.parent is not None)
            ):
                blocked_ids.add(ticket.id)
                continue
            try:
                if ticket_paths is None:
                    ticket_paths = self._build_enforcement_path_map()
                ticket_path = ticket_paths.get(ticket.id)

                if not ticket_path:
                    logger.warning(f"Could not find file for ticket {ticket.id}, skipping directory enforcement")
                    continue

                # Get current directory of this ticket
                logger.debug(f"Ticket {ticket.id}: ticket_path={ticket_path}")
                current_dir = ticket_path.parent
                logger.debug(f"Ticket {ticket.id}: current_dir (ticket_path.parent)={current_dir}")

                # Determine expected directory location
                if ticket.parent:
                    # Child ticket - should be under parent's directory
                    parent_ticket = ticket_map.get(ticket.parent)
                    if not parent_ticket:
                        # Parent doesn't exist - skip enforcement
                        continue

                    parent_path = ticket_paths.get(ticket.parent)
                    if not parent_path:
                        # Parent file not found - skip enforcement
                        continue
                    expected_parent_dir = parent_path.parent
                    expected_dir = expected_parent_dir / ticket.id

                    # Check if ticket is in the correct location (use samefile to handle symlinks)
                    needs_move = False
                    try:
                        # Use samefile to handle symlinks correctly
                        if not current_dir.samefile(expected_dir):
                            needs_move = True
                    except (FileNotFoundError, ValueError, OSError):
                        # If paths don't exist or can't be compared, compare as strings
                        if current_dir != expected_dir:
                            needs_move = True

                    if needs_move:
                        if self._move_crosses_hive(ticket.id, current_dir, expected_dir, report) or (
                            self._move_displaces_id_path(ticket.id, current_dir, expected_dir, ticket_paths, report)
                        ):
                            continue

                        # Move ticket directory to correct location
                        logger.info(
                            f"Moving ticket {ticket.id} from {current_dir} to {expected_dir} "
                            f"(parent enforcement for parent {ticket.parent})"
                        )

                        # Ensure expected parent directory exists
                        expected_parent_dir.mkdir(parents=True, exist_ok=True)

                        # Move the ticket's directory (and all children) to correct location
                        ticket_paths = None
                        if self._move_ticket_dir(ticket.id, current_dir, expected_dir, report):
                            report.add_fix(
                                ticket_id=ticket.id,
                                fix_type="move_directory",
                                description=f"Moved ticket directory to {expected_dir} (under parent {ticket.parent})",
                            )

                else:
                    # Bee (no parent) - should be at hive root level
                    expected_dir = hive_path / ticket.id

                    # Check if bee is at hive root (use samefile to handle symlinks)
                    logger.debug(f"Bee {ticket.id}: current_dir={current_dir}, expected_dir={expected_dir}")
                    needs_move = False
                    try:
                        # Use samefile to handle symlinks correctly
                        if not current_dir.samefile(expected_dir):
                            needs_move = True
                    except (FileNotFoundError, ValueError, OSError):
                        # If paths don't exist or can't be compared, compare as strings
                        if current_dir != expected_dir:
                            needs_move = True

                    if needs_move:
                        if self._move_crosses_hive(ticket.id, current_dir, expected_dir, report) or (
                            self._move_displaces_id_path(ticket.id, current_dir, expected_dir, ticket_paths, report)
                        ):
                            continue

                        logger.info(f"Moving bee {ticket.id} from {current_dir} to {expected_dir} (hive root)")

                        # Move the bee's directory to hive root
                        ticket_paths = None
                        if self._move_ticket_dir(ticket.id, current_dir, expected_dir, report):
                            report.add_fix(
                                ticket_id=ticket.id,
                                fix_type="move_directory",
                                description=f"Moved bee directory to hive root at {expected_dir}",
                            )

            except Exception as e:
                logger.error(f"Error enforcing directory structure for ticket {ticket.id}: {e}")
                report.add_error(
                    ticket_id=ticket.id,
                    error_type="directory_enforcement_failed",
                    message=f"Failed to enforce directory structure: {e}",
                    severity="error",
                )

    def _move_displaces_id_path(
        self, ticket_id: str, current_dir: Path, expected_dir: Path,
        ticket_paths: dict[str, Path], report: LinterReport,
    ) -> bool:
        """Refuse a move carrying any discovered ticket off its existing canonical ID path.

        Check canonical files even when the first-match map selects a duplicate
        elsewhere. This protects both the moved ticket and files carried inside it.
        Reuse the enforcement map rather than walking the source subtree again.
        """
        source = current_dir.resolve()
        for found_id in ticket_paths:
            if not is_valid_ticket_id(found_id):
                continue
            id_path = compute_ticket_path(found_id, Path(self.tickets_dir))
            if id_path.parent.resolve().is_relative_to(source) and id_path.is_file():
                report.add_error(
                    ticket_id=ticket_id,
                    error_type="move_target_conflict",
                    message=(
                        f"Did not move '{ticket_id}' from {current_dir} to {expected_dir}: "
                        f"ticket '{found_id}' would be moved off its ID path '{id_path}'"
                    ),
                    severity="error",
                )
                return True
        return False

    @staticmethod
    def _order_parents_first(tickets: list[Ticket], ticket_map: dict[str, Ticket]) -> list[Ticket]:
        """Return tickets ordered by how many ancestors each has in ticket_map, bees first.

        The parent chain is followed rather than the tier in the ticket's type,
        so the order holds even for a ticket whose type does not match its
        parent's. The sort is stable: tickets with the same number of ancestors
        keep their scan order. A parent cycle stops the count at the first ID
        seen twice.
        """

        def ancestor_count(ticket: Ticket) -> int:
            seen = {ticket.id}
            parent_id = ticket.parent
            while parent_id in ticket_map and parent_id not in seen:
                seen.add(parent_id)
                parent_id = ticket_map[parent_id].parent
            return len(seen) - 1

        return sorted(tickets, key=ancestor_count)

    def _move_crosses_hive(self, ticket_id: str, current_dir: Path, expected_dir: Path, report: LinterReport) -> bool:
        """Report and return True if moving current_dir to expected_dir would cross into another hive.

        A ticket directory inside another hive nested in this one (at or below a
        directory with its own .hive/, or a registered hive root) belongs to that
        hive, so this hive's linter must not move it out; nor may it move a
        ticket into or onto such a directory. The move carries everything below
        current_dir with it, so it is also blocked when another hive's root lies
        anywhere below current_dir: a hive is never moved off its path. The move
        merges into an existing expected_dir, so it is also blocked when another
        hive's root lies anywhere below expected_dir: the ticket's directory
        would then hold that hive. The checks are those of hive_crossing_reason().

        Args:
            ticket_id: ID of the ticket that would be moved
            current_dir: The ticket's current directory
            expected_dir: Directory the ticket would be moved to
            report: LinterReport to collect the error into

        Returns:
            True if the move is blocked (an error was reported), False otherwise
        """
        reason = hive_crossing_reason(Path(self.tickets_dir), current_dir, expected_dir)
        if reason is None:
            return False

        logger.error(f"Not moving ticket {ticket_id}: {reason}")
        report.add_error(
            ticket_id=ticket_id,
            error_type="cross_hive_move_blocked",
            message=f"Did not move '{ticket_id}' from {current_dir} to {expected_dir}: {reason}",
            severity="error",
        )
        return True

    def _move_ticket_dir(self, ticket_id: str, current_dir: Path, expected_dir: Path, report: LinterReport) -> bool:
        """Move a ticket's directory to expected_dir without deleting anything.

        When expected_dir does not exist, current_dir is moved there whole. When
        it exists, the entries of current_dir are moved into it and everything
        else it holds stays. A current_dir inside expected_dir (a ticket
        misplaced inside its own expected directory) is first moved to a
        temporary directory beside expected_dir, so no entry is ever moved into
        itself. Afterwards, whether the merge succeeded or failed, the temporary
        directory and the directories left empty between the old place and
        expected_dir are removed if they are empty (see
        _remove_staging_leftovers()). The temporary directory is not hidden, so
        a ticket stranded there by a failed merge or a crash is found as
        misplaced on the next run.

        Nothing is moved and a move_target_conflict error is reported when the
        move would nest expected_dir inside current_dir or overwrite something
        (see _find_move_conflict()). An entry that appears in expected_dir after
        that check is not overwritten either: the merge stops with an error (see
        _merge_dir_into()).

        Args:
            ticket_id: ID of the ticket being moved
            current_dir: The ticket's current directory
            expected_dir: Directory the ticket belongs in
            report: LinterReport to collect a conflict error into

        Returns:
            True if the ticket's directory was moved, False if a conflict was reported

        Raises:
            OSError: If a move fails partway, including FileExistsError when an
                entry name is taken in expected_dir during the merge
        """
        conflict = self._find_move_conflict(current_dir, expected_dir)
        if conflict is not None:
            logger.error(f"Not moving ticket {ticket_id}: {conflict}")
            report.add_error(
                ticket_id=ticket_id,
                error_type="move_target_conflict",
                message=f"Did not move '{ticket_id}' from {current_dir} to {expected_dir}: {conflict}",
                severity="error",
            )
            return False

        staged_dir: Path | None = None
        try:
            if not expected_dir.exists():
                shutil.move(str(current_dir), str(expected_dir))
            elif current_dir.is_relative_to(expected_dir):
                staging_root = Path(tempfile.mkdtemp(prefix=f"{ticket_id}.moving-", dir=expected_dir.parent))
                staged_dir = staging_root / current_dir.name
                try:
                    shutil.move(str(current_dir), str(staged_dir))
                    self._merge_dir_into(staged_dir, expected_dir)
                finally:
                    self._remove_staging_leftovers(staging_root, current_dir, expected_dir)
            else:
                self._merge_dir_into(current_dir, expected_dir)
        finally:
            # Also after a failed move: part of the directory may already have moved
            self._repoint_foreign_subtrees(current_dir, expected_dir, staged_dir)
        cache.evict(ticket_id)
        return True

    def _repoint_foreign_subtrees(self, current_dir: Path, expected_dir: Path, staged_dir: Path | None) -> None:
        """Follow the foreign subtrees inside current_dir to where a move of it left them.

        A foreign subtree goes with the directory holding it, so after a move,
        or a move that failed partway, it may be at its old place, under
        expected_dir, or under the temporary directory of a staged move.
        _foreign_roots keeps every one of these spellings, so no search or
        cleanup enters the subtree wherever it is; a path that does not exist is
        harmless there. Each subtree in _foreign_subtrees, which the warnings
        name, takes the first spelling that exists.

        Args:
            current_dir: The ticket's directory before the move
            expected_dir: Directory the ticket's directory was moved or merged into
            staged_dir: The ticket's directory inside the temporary directory of
                a staged move, or None if the move was not staged
        """
        for subtree in self._foreign_subtrees:
            if not subtree.root.is_relative_to(current_dir):
                continue
            rel = subtree.root.relative_to(current_dir)
            spellings = [subtree.root, expected_dir / rel]
            if staged_dir is not None:
                spellings.append(staged_dir / rel)
            self._foreign_roots.extend(path for path in spellings if path not in self._foreign_roots)
            subtree.root = next((path for path in spellings if path.exists()), subtree.root)

    @staticmethod
    def _find_move_conflict(current_dir: Path, expected_dir: Path) -> str | None:
        """Return why current_dir cannot be moved to expected_dir safely, or None if it can.

        The move is refused when expected_dir lies inside current_dir (a
        directory cannot be moved into itself), when expected_dir exists but is
        a symlink or not a directory, or when an entry of current_dir has the
        same name as an entry expected_dir keeps. When current_dir sits directly
        in expected_dir, its own entry there does not count: it leaves before
        its entries arrive.
        """
        if expected_dir.is_relative_to(current_dir):
            return f"{expected_dir} is inside the ticket's own directory"
        if expected_dir.is_symlink() or (expected_dir.exists() and not expected_dir.is_dir()):
            return f"{expected_dir} already exists and is not a directory"
        if not expected_dir.exists():
            return None
        kept_names = {entry.name for entry in expected_dir.iterdir()}
        if current_dir.parent == expected_dir:
            kept_names.discard(current_dir.name)
        clashes = sorted(kept_names.intersection(entry.name for entry in current_dir.iterdir()))
        if clashes:
            return f"{expected_dir} already holds {', '.join(clashes)}, which the ticket's directory also holds"
        return None

    @staticmethod
    def _merge_dir_into(source_dir: Path, target_dir: Path) -> None:
        """Move every entry of source_dir into target_dir, then remove the emptied source_dir.

        The caller has checked that no entry name is already taken in target_dir.
        Each name is checked again just before its entry moves, since a move
        onto a taken name would silently replace a file there or nest the entry
        inside a directory there.

        Raises:
            FileExistsError: If an entry's name has been taken in target_dir
                since the caller's check. Entries moved before it stay moved;
                it and the entries after it stay in source_dir.
        """
        for entry in sorted(source_dir.iterdir()):
            target = target_dir / entry.name
            if target.exists() or target.is_symlink():
                raise FileExistsError(f"{target} appeared during the move, so {entry} was not moved there")
            shutil.move(str(entry), str(target))
        source_dir.rmdir()

    @staticmethod
    def _remove_staging_leftovers(staging_root: Path, old_dir: Path, expected_dir: Path) -> None:
        """Remove what a move through a temporary directory leaves behind, if it is empty.

        Removes staging_root, then the directories between old_dir and
        expected_dir, innermost first, stopping at the first one that is not
        empty. Only empty directories are removed, so whatever a failed move
        left in them stays. Runs after a failed move too, so an OSError here
        is logged and never raised: it must not replace the move's own error.

        Args:
            staging_root: Temporary directory the ticket's directory was moved through
            old_dir: The ticket's directory before the move, inside expected_dir
            expected_dir: Directory the ticket's directory was merged into
        """
        try:
            staging_root.rmdir()
        except OSError as e:
            logger.warning(f"Left temporary directory {staging_root} in place: {e}")
        for leftover_dir in old_dir.parents:
            if leftover_dir == expected_dir:
                break
            try:
                leftover_dir.rmdir()
            except OSError:
                break  # not empty: it and everything above it stay

    def detect_cycles(self, tickets: list[Ticket]) -> list[ValidationError]:
        """Detect cycles in both blocking and hierarchical dependency relationships.

        Uses depth-first search (DFS) with path tracking to detect cycles in:
        1. Blocking dependencies (up_dependencies/down_dependencies)
        2. Hierarchical relationships (parent/children)

        Args:
            tickets: List of all tickets to check for cycles

        Returns:
            List of ValidationError objects for each cycle found, with cycle paths
        """
        errors = []
        ticket_map = {ticket.id: ticket for ticket in tickets}

        # Track visited nodes globally to avoid redundant cycle detection
        visited_blocking = set()
        visited_hierarchical = set()

        # Detect cycles in blocking dependencies
        for ticket in tickets:
            if ticket.id not in visited_blocking:
                cycle_path = self._detect_cycle_dfs(
                    ticket_id=ticket.id,
                    ticket_map=ticket_map,
                    visited=visited_blocking,
                    path=[],
                    path_set=set(),
                    get_neighbors=lambda t: t.up_dependencies,
                    relationship_type="blocking dependency",
                )
                if cycle_path:
                    cycle_str = " -> ".join(cycle_path)
                    errors.append(
                        ValidationError(
                            ticket_id=cycle_path[0],
                            error_type="dependency_cycle",
                            message=f"Cycle detected in blocking dependencies: {cycle_str}",
                            severity="error",
                        )
                    )

        # Detect cycles in hierarchical relationships (parent/children)
        for ticket in tickets:
            if ticket.id not in visited_hierarchical:
                cycle_path = self._detect_cycle_dfs(
                    ticket_id=ticket.id,
                    ticket_map=ticket_map,
                    visited=visited_hierarchical,
                    path=[],
                    path_set=set(),
                    get_neighbors=lambda t: [t.parent] if t.parent else [],
                    relationship_type="parent/child",
                )
                if cycle_path:
                    cycle_str = " -> ".join(cycle_path)
                    errors.append(
                        ValidationError(
                            ticket_id=cycle_path[0],
                            error_type="hierarchy_cycle",
                            message=f"Cycle detected in parent/child hierarchy: {cycle_str}",
                            severity="error",
                        )
                    )

        return errors

    def _detect_cycle_dfs(
        self,
        ticket_id: str,
        ticket_map: dict[str, Ticket],
        visited: set[str],
        path: list[str],
        path_set: set[str],
        get_neighbors,
        relationship_type: str,
    ) -> list[str] | None:
        """DFS helper to detect cycles in a specific relationship type.

        Args:
            ticket_id: Current ticket ID being explored
            ticket_map: Map of ticket IDs to Ticket objects
            visited: Set of globally visited nodes (to avoid redundant work)
            path: Current path from root to current node
            path_set: Set representation of path for O(1) cycle detection
            get_neighbors: Function to extract neighbor IDs from a ticket
            relationship_type: Type of relationship being checked (for error messages)

        Returns:
            List of ticket IDs representing the cycle path if cycle found, None otherwise
        """
        # Check if we've found a cycle
        if ticket_id in path_set:
            # Extract the cycle portion of the path
            cycle_start_idx = path.index(ticket_id)
            cycle = path[cycle_start_idx:] + [ticket_id]
            return cycle

        # Check if ticket exists
        ticket = ticket_map.get(ticket_id)
        if not ticket:
            # Missing ticket (handled by other validators)
            return None

        # Mark as visited globally
        visited.add(ticket_id)

        # Add to current path
        path.append(ticket_id)
        path_set.add(ticket_id)

        # Explore neighbors
        neighbors = get_neighbors(ticket)
        for neighbor_id in neighbors:
            if neighbor_id not in visited or neighbor_id in path_set:
                # Visit unvisited nodes or nodes in current path (potential cycle)
                cycle = self._detect_cycle_dfs(
                    ticket_id=neighbor_id,
                    ticket_map=ticket_map,
                    visited=visited,
                    path=path[:],
                    path_set=path_set.copy(),
                    get_neighbors=get_neighbors,
                    relationship_type=relationship_type,
                )
                if cycle:
                    return cycle

        # Remove from current path when backtracking
        path_set.discard(ticket_id)

        return None

    def _save_modified_tickets(
        self,
        ticket_map: dict[str, Ticket],
        modified_ids: set[str],
        report: LinterReport,
        first_pending_fix: int,
        file_paths: dict[str, Path] | None = None,
    ) -> None:
        """Save modified tickets back to filesystem, keeping only the fixes that were written.

        Auto-fixes are recorded in the report before their ticket is written.
        When a ticket's write fails, its fixes recorded at or after
        first_pending_fix are withdrawn from report.fixes and each is reported
        as a fix_not_applied error, so report.fixes lists only fixes on disk.

        A failed ticket keeps its unwritten fixes in memory, so it is never
        written again in the same run: a later write would put those fixes on
        disk. Its later fixes are withdrawn and reported the same way.

        Each ticket is written to the file it was scanned from when that is
        known, else to the path computed from its ID and this linter's hive.

        Args:
            ticket_map: Map of ticket IDs to Ticket objects
            modified_ids: Set of ticket IDs that were modified during auto-fix
            report: LinterReport holding the pending fixes
            first_pending_fix: Index in report.fixes of the first fix awaiting these writes
            file_paths: Ticket ID -> file to write (default: the files scanned by run())
        """
        if file_paths is None:
            file_paths = self._ticket_paths

        for ticket_id in sorted(modified_ids):
            if ticket_id in self._unwritten_ids:
                logger.error(f"Not saving modified ticket {ticket_id}: an earlier write of it failed in this run")
                self._withdraw_unwritten_fixes(
                    ticket_id, report, first_pending_fix, "an earlier write of the ticket failed in this run"
                )
                continue

            ticket = ticket_map[ticket_id]

            frontmatter_data = asdict(ticket)
            frontmatter_data.pop("body", None)

            # Write ticket back to file
            try:
                write_ticket_file(
                    ticket_id=ticket.id,
                    ticket_type=ticket.type,
                    frontmatter_data=frontmatter_data,
                    body=ticket.body or "",
                    hive_name=self.hive_name,
                    file_path=file_paths.get(ticket_id),
                )
                logger.info(f"Saved modified ticket {ticket_id}")
            except Exception as e:
                logger.error(f"Failed to save modified ticket {ticket_id}: {e}")
                self._unwritten_ids.add(ticket_id)
                self._withdraw_unwritten_fixes(ticket_id, report, first_pending_fix, f"writing the ticket failed: {e}")
            finally:
                # The fix mutated the ticket in memory; drop any cached copy so reads come from disk
                cache.evict(ticket_id)

    @staticmethod
    def _withdraw_unwritten_fixes(ticket_id: str, report: LinterReport, first_pending_fix: int, reason: str) -> None:
        """Withdraw a ticket's pending fixes from report.fixes and report each as a fix_not_applied error.

        Args:
            ticket_id: ID of the ticket that was not written
            report: LinterReport holding the pending fixes
            first_pending_fix: Index in report.fixes of the first fix awaiting the write
            reason: Why the ticket was not written
        """
        for fix in report.withdraw_fixes(ticket_id, first_pending_fix):
            report.add_error(
                ticket_id=ticket_id,
                error_type="fix_not_applied",
                message=f"Fix '{fix.fix_type}' was not applied ({fix.description}): {reason}",
                severity="error",
            )
