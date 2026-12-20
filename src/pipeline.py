"""Pipeline evaluator for query execution system.

This module implements the main pipeline evaluator that loads all tickets into
memory once, then executes stages sequentially against in-memory data.
"""

import logging
from pathlib import Path
from typing import Any

from src.graph_executor import GraphExecutor
from src.id_utils import normalize_hive_name
from src.query_parser import QueryParser
from src.search_executor import SearchExecutor
from src.validator import ValidationError, validate_structure

logger = logging.getLogger(__name__)


class HiveNotFoundError(ValueError):
    """An exact hive term names no hive in the evaluator's configured collection."""


def _validate_ticket_structure(frontmatter: dict[str, Any]) -> None:
    """Validate required fields and the relationship shapes used by query execution."""
    validate_structure(frontmatter)
    parent = frontmatter.get("parent")
    if parent is not None and not isinstance(parent, str):
        raise ValidationError("Field 'parent' must be a string or null")
    for field in ("children", "up_dependencies", "down_dependencies"):
        value = frontmatter.get(field, [])
        if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
            raise ValidationError(f"Field '{field}' must be a list of strings")


def _load_ticket_data(md_file: Path, hive_name: str) -> dict[str, Any] | None:
    """Parse and build one query dictionary without accessing the ticket cache.

    Parse failures and files without a truthy schema_version are silently skipped.
    Structurally invalid tickets are skipped with a warning before indexing;
    business rules remain the linter's concern.
    """
    from src.parser import parse_frontmatter

    try:
        fm, _ = parse_frontmatter(md_file)
    except Exception:
        return None
    if not fm.get("schema_version"):
        return None

    try:
        _validate_ticket_structure(fm)
    except ValidationError as e:
        logger.warning(f"Skipping {md_file}: {e}")
        return None

    return {
        "id": fm["id"],
        "title": fm.get("title"),
        "issue_type": fm.get("type") or "",  # 'type' field maps to 'issue_type'
        "status": fm.get("status") or "",
        "tags": fm.get("tags", []),
        "parent": fm.get("parent"),
        "children": fm.get("children", []),
        "up_dependencies": fm.get("up_dependencies", []),
        "down_dependencies": fm.get("down_dependencies", []),
        "hive": hive_name,
        "guid": fm.get("guid"),
        "created_at": fm.get("created_at"),
        "schema_version": fm.get("schema_version"),
        # As read: None when absent, null or empty; invalid stored values pass through.
        "priority": None if fm.get("priority") == "" else fm.get("priority"),
    }


class PipelineEvaluator:
    """Main pipeline evaluator for multi-stage query execution.

    Loads all tickets into memory once from tickets/ directory (markdown files with
    YAML frontmatter), then executes query stages sequentially with result passing
    between stages.

    Features:
    - Single disk load per pipeline instance
    - Sequential stage execution with result passing
    - Deduplication after each stage
    - Short-circuit on empty results
    - Stage type detection and routing to appropriate executor
    - Batch query execution support
    """

    def __init__(
        self, tickets_dir: str | None = None, hive_collection: list[tuple[str, Any]] | None = None,
        *, empty_hives_message: str | None = None,
    ):
        """Initialize pipeline and load all tickets into memory from configured hives.

        Args:
            tickets_dir: DEPRECATED - kept for backward compatibility, not used
            hive_collection: Optional list of (hive_name, hive_config) pairs to use
                instead of loading from the local bees config. When provided, all
                pairs are walked (including duplicates with the same name from
                different scopes). When None, loads the current root's scoped config.
            empty_hives_message: Pre-rendered warning for an empty explicit collection.
                Without it, use the plain warning; explicit-collection diagnostics never look up config or context.

        Raises:
            FileNotFoundError: If hive directories not found
            ValueError: If YAML frontmatter contains invalid syntax
        """
        # DEPRECATED: tickets_dir parameter is kept for backward compatibility
        # but is no longer used. Tickets are now loaded from hives defined in config.

        # In-memory ticket storage: ticket_id -> ticket_data
        self.tickets: dict[str, dict[str, Any]] = {}
        self.hive_names: set[str] = set()

        # Optional external hive collection (used by queen-aware callers)
        self.hive_collection = hive_collection
        self.empty_hives_message = empty_hives_message

        # Initialize executors
        self.search_executor = SearchExecutor()
        self.graph_executor = GraphExecutor()

        # Load all tickets into memory from all hives
        self._load_tickets()

        logger.info(f"Loaded {len(self.tickets)} tickets into memory from all hives")

    def _load_tickets(self) -> None:
        """Load configured hives, then build reverse relationships in a separate pass.

        iter_ticket_files() respects hive boundaries and excludes special directories
        and index files. Missing hives warn and skip. _load_ticket_data() handles
        per-file parsing, structural validation and skips before indexing.
        This bulk path intentionally bypasses read_ticket() and the ticket cache
        (engineering best practices Section 8): query dictionaries are loaded once,
        reused for this evaluator's lifetime, and never written back to ticket files.
        Neither loading helper reads from nor populates the ticket cache.
        """
        # Determine which hives to load from
        empty_hives_message = self.empty_hives_message
        if self.hive_collection is not None:
            hive_items = self.hive_collection
        else:
            from src.config import get_scoped_config, load_global_config, no_hives_visible_message
            from src.repo_context import get_repo_root

            root = get_repo_root()
            global_config = load_global_config()
            config = get_scoped_config(root, global_config)
            hive_items = list(config.hives.items()) if config else []
            if not hive_items:
                empty_hives_message = no_hives_visible_message(root, global_config)

        # Registration determines validity even when a hive is empty or missing on disk.
        self.hive_names = {name for name, _ in hive_items}
        if not hive_items:
            logger.warning(empty_hives_message or "No hives configured, no tickets will be loaded")
            return

        # Load tickets from each hive
        for hive_name, hive_config in hive_items:
            hive_path = Path(hive_config.path)

            if not hive_path.exists():
                logger.warning(f"Hive directory not found: {hive_path} (hive: {hive_name})")
                continue

            logger.debug(f"Loading tickets from hive '{hive_name}' at {hive_path}")

            # Selective traversal: only enters ticket-ID directories
            from src.paths import iter_ticket_files

            for md_file in iter_ticket_files(hive_path):
                ticket_data = _load_ticket_data(md_file, hive_name)
                if ticket_data is not None:
                    self.tickets[ticket_data["id"]] = ticket_data

        # Second pass: Build reverse relationships (children from parents, etc)
        self._build_reverse_relationships()

    def _build_reverse_relationships(self) -> None:
        """Build reverse relationships after all tickets are loaded.

        This creates bidirectional relationships:
        - If ticket A has parent B, add A to B's children list
        - If ticket A is blocked_by B, add A to B's down_dependencies list

        This second pass is needed because markdown files store relationships from
        one direction only (child -> parent, blocked -> blocker).
        """
        for ticket_id, ticket_data in self.tickets.items():
            # Build children list on parent tickets
            parent_id = ticket_data.get("parent")
            if parent_id and parent_id in self.tickets:
                parent = self.tickets[parent_id]
                if ticket_id not in parent["children"]:
                    parent["children"].append(ticket_id)

            # Build down_dependencies (tickets blocked by this ticket)
            up_deps = ticket_data.get("up_dependencies", [])
            for blocker_id in up_deps:
                if blocker_id in self.tickets:
                    blocker = self.tickets[blocker_id]
                    if ticket_id not in blocker["down_dependencies"]:
                        blocker["down_dependencies"].append(ticket_id)

    def get_stage_type(self, stage: list[str]) -> str:
        """Determine if stage contains search or graph terms.

        Args:
            stage: List of term strings from query

        Returns:
            'search' if stage has search terms, 'graph' if graph terms

        Raises:
            ValueError: If stage is empty or has mixed term types
        """
        if not stage:
            raise ValueError("Cannot determine type of empty stage")

        search_prefixes = QueryParser.SEARCH_TERMS
        graph_terms = {"parent", "children", "up_dependencies", "down_dependencies"}

        has_search = any(any(term.startswith(prefix) for prefix in search_prefixes) for term in stage)
        has_graph = any(term in graph_terms for term in stage)

        if has_search and has_graph:
            raise ValueError(
                f"Stage has mixed search and graph terms: {stage}. Each stage must be purely search or graph."
            )

        if has_search:
            return "search"
        elif has_graph:
            return "graph"
        else:
            raise ValueError(f"Stage has no recognized search or graph terms: {stage}")

    def _validate_hive_terms(self, stages: list[list[str]]) -> None:
        """Reject exact hive terms outside this evaluator's configured collection."""
        for stage in stages:
            for term in stage:
                if not term.startswith("hive="):
                    continue
                hive_value = term[len("hive="):]
                if normalize_hive_name(hive_value) not in self.hive_names:
                    raise HiveNotFoundError(
                        f"Hive not found: {hive_value}. Available: {', '.join(sorted(self.hive_names))}"
                    )

    def execute_query(self, stages: list[list[str]]) -> set[str]:
        """Execute multi-stage query pipeline with sequential evaluation.

        Executes stages in order, passing result set from stage N to stage N+1.
        Deduplicates ticket IDs after each stage. Short-circuits if any stage
        returns empty set.

        Args:
            stages: List of stages from QueryParser.parse()

        Returns:
            Set of ticket IDs that passed through all stages

        Raises:
            HiveNotFoundError: If an exact hive term names no configured hive
            ValueError: If stage type cannot be determined or is mixed
        """
        # Validate the whole query before an empty stage can short-circuit execution.
        self._validate_hive_terms(stages)
        # Start with all ticket IDs for first stage
        current_results = set(self.tickets.keys())

        logger.info(f"Starting query execution with {len(stages)} stages")
        logger.info(f"Initial ticket count: {len(current_results)}")

        # Execute each stage sequentially
        for stage_idx, stage in enumerate(stages):
            logger.info(f"Executing stage {stage_idx}: {stage}")

            # Determine stage type and route to appropriate executor
            stage_type = self.get_stage_type(stage)

            if stage_type == "search":
                # Search stage: filter current results
                # Build filtered ticket dict with only current_results tickets
                filtered_tickets = {tid: self.tickets[tid] for tid in current_results if tid in self.tickets}
                current_results = self.search_executor.execute(filtered_tickets, stage)
            else:  # graph
                # Graph stage: traverse relationships from current results
                # Each graph term in stage ANDed together
                for term in stage:
                    current_results = self.graph_executor.traverse(self.tickets, current_results, term)
                    # Short-circuit within stage if empty
                    if not current_results:
                        break

            # Deduplicate (set operations already deduplicate, but explicit for clarity)
            current_results = set(current_results)

            logger.info(f"Stage {stage_idx} result count: {len(current_results)}")

            # Short-circuit if stage returned no results
            if not current_results:
                logger.info("Query short-circuited due to empty result set")
                break

        logger.info(f"Query execution complete. Final result count: {len(current_results)}")
        return current_results

    def execute_batch(self, queries: list[list[list[str]]]) -> list[set[str]]:
        """Execute multiple queries in batch using same in-memory ticket data.

        Reuses cached ticket data for efficient multi-query execution without
        re-loading from disk.

        Args:
            queries: List of queries, where each query is a list of stages

        Returns:
            List of result sets, one per query
        """
        logger.info(f"Starting batch execution of {len(queries)} queries")

        results = []
        for query_idx, query_stages in enumerate(queries):
            logger.info(f"Executing batch query {query_idx}")
            result = self.execute_query(query_stages)
            results.append(result)

        logger.info("Batch execution complete")
        return results
