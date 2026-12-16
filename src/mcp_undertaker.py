"""
Undertaker MCP Tool — archives bee tickets and their descendants to /cemetery.

Two-phase archival:
  Phase 1 (atomic mv): Move each matched bee's directory tree into /cemetery.
          If any move fails, return error immediately. Nothing is moved if a
          bee's directory holds another hive, its cemetery target lies in
          another hive, or that target already exists (an earlier archived bee
          that kept the same plain ID name, since IDs can be reused).
  Phase 2 (best-effort rename): Within cemetery, rename ticket dirs and files
          from {tier}.{shortID} to {tier}.{guid} using the guid from frontmatter.
          Failures are logged and skipped.

MANUAL USE
----------
Call the `undertaker` MCP tool directly to archive bees matching a query:

    undertaker(hive="bugs", query_yaml="{stages: [[status=finished]]}")
    undertaker(hive="bugs", query_name="finished_bugs")

Exactly one of query_yaml or query_name must be provided.

SCHEDULED USE
-------------
To automatically archive bees on a recurring schedule, add an
`undertaker_schedule` block to the hive's entry in ~/.bees/config.json.
Hives are nested under "scopes" -> <scope pattern> -> "hives":

    {
      "scopes": {
        "/path/to/repo": {
          "hives": {
            "bugs": {
              "path": "/path/to/hive",
              "undertaker_schedule": {
                "interval_seconds": 3600,
                "query_yaml": "{stages: [[status=finished]]}",
                "log_path": "/tmp/undertaker-bugs.log"
              }
            }
          }
        }
      }
    }

Config fields:
  interval_seconds  (required) — how often to run, in seconds
  query_yaml        (required if no query_name) — inline YAML query pipeline
  query_name        (required if no query_yaml) — name of a saved named query
  log_path          (optional) — append each run result to this file

The scheduler runs only under `bees serve --http`; `bees serve --stdio` does
not start it. On HTTP server startup it reads the undertaker_schedule blocks
of hives in the scopes matching the repo the server was launched from, and
runs in a background daemon thread. Restart the server after changing this
config.
"""

import logging
import shutil
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from .config import (
    BeesConfig,
    hive_not_found_error,
    load_bees_config,
    load_global_config,
    no_hives_visible_message,
    resolve_named_query,
)
from .id_utils import is_ticket_id, normalize_hive_name
from .index_generator import generate_index
from .paths import hive_crossing_reason, iter_ticket_files, walk_hive
from .pipeline import HiveNotFoundError, PipelineEvaluator
from .queen_write import queen_write_scope
from .query_parser import QueryParser, QueryValidationError
from .reader import read_ticket
from .repo_context import get_repo_root, repo_root_context

logger = logging.getLogger(__name__)


def _undertaker_core(
    hive_name: str,
    query_yaml: str | None = None,
    query_name: str | None = None,
) -> dict[str, Any]:
    """Synchronous core of the undertaker — runs inside an active repo_root_context.

    Args:
        hive_name: Hive to operate on (required)
        query_yaml: YAML string for freeform query (mutually exclusive with query_name)
        query_name: Name of a registered query (mutually exclusive with query_yaml)

    Returns:
        dict with status, archived_count, archived_guids, skipped, cascaded
    """
    # ── Step 1: Validate params ──────────────────────────────────────────
    if query_yaml and query_name:
        return {
            "status": "error",
            "error_type": "conflicting_params",
            "message": "Provide either query_yaml or query_name, not both.",
        }
    if not query_yaml and not query_name:
        return {
            "status": "error",
            "error_type": "invalid_query",
            "message": "Provide either query_yaml or query_name.",
        }

    # ── Validate hive ────────────────────────────────────────────────────
    normalized_hive = normalize_hive_name(hive_name)
    config = load_bees_config()
    if not config or not config.hives:
        return {
            "status": "error",
            "error_type": "hive_not_found",
            "message": no_hives_visible_message(get_repo_root(), load_global_config()),
        }

    if normalized_hive not in config.hives:
        available = sorted(config.hives.keys())
        return hive_not_found_error(f"Hive not found: {hive_name}. Available: {', '.join(available)}")

    hive_path = Path(config.hives[normalized_hive].path)

    # ── Step 2: Execute query ────────────────────────────────────────────
    try:
        if query_name:
            repo_root = get_repo_root()
            global_config = load_global_config()
            resolution = resolve_named_query(query_name, repo_root, global_config)
            if resolution["status"] == "out_of_scope":
                return {
                    "status": "error",
                    "error_type": "query_out_of_scope",
                    "message": f"Query '{query_name}' exists but is not accessible from the current scope.",
                }
            if resolution["status"] == "not_found":
                return {
                    "status": "error",
                    "error_type": "query_not_found",
                    "message": f"Query not found: {query_name}",
                }
            stages = resolution["stages"]
        else:
            try:
                query_data = yaml.safe_load(query_yaml)
            except yaml.YAMLError as e:
                raise QueryValidationError(f"Invalid YAML: {e}") from e
            parser = QueryParser()
            parsed = parser.parse_and_validate(query_data)
            stages = parsed.stages
    except Exception as e:
        return {"status": "error", "error_type": "parse_error", "message": f"Query error: {e}"}

    try:
        evaluator = PipelineEvaluator()
        result_ids = evaluator.execute_query(stages)
        result_ids = {tid for tid in result_ids if evaluator.tickets.get(tid, {}).get("hive") == normalized_hive}
    except HiveNotFoundError as e:
        return hive_not_found_error(str(e))
    except Exception as e:
        return {"status": "error", "error_type": "execution_error", "message": f"Query execution failed: {e}"}

    if not result_ids:
        return {
            "status": "success",
            "archived_count": 0,
            "archived_guids": [],
            "skipped": [],
            "cascaded": [],
        }

    # ── Step 3: Filter to bees only ──────────────────────────────────────
    bee_ids = sorted(tid for tid in result_ids if tid.startswith("b."))
    non_bee_ids = sorted(tid for tid in result_ids if not tid.startswith("b."))

    if not bee_ids:
        return {
            "status": "success",
            "archived_count": 0,
            "archived_guids": [],
            "skipped": non_bee_ids,
            "cascaded": [],
        }

    # ── Step 4: Phase 1 — atomic mv ─────────────────────────────────────
    cemetery_dir = hive_path / "cemetery"

    # Locate matches in one strict walk, retaining traversal order and duplicate
    # paths: bees use the first match, while any surviving non-bee copy is skipped.
    match_paths: dict[str, list[Path]] = {}
    for ticket_file in iter_ticket_files(hive_path):
        if ticket_file.stem in result_ids:
            match_paths.setdefault(ticket_file.stem, []).append(ticket_file)

    # Locate every bee and refuse before anything is created or moved if a
    # move would carry another hive or put a bee inside one, or if its
    # cemetery target already exists: shutil.move would nest the bee inside it
    bee_dirs: list[tuple[str, Path]] = []  # (bee_id, bee_dir)
    for bee_id in bee_ids:
        paths = match_paths.get(bee_id)
        if not paths:
            return {
                "status": "error",
                "error_type": "ticket_not_found",
                "message": f"Phase 1 failed: directory for bee '{bee_id}' not found in hive.",
            }

        bee_dir = paths[0].parent
        dest = cemetery_dir / bee_dir.name
        reason = hive_crossing_reason(hive_path, bee_dir, dest)
        if reason is None and (dest.exists() or dest.is_symlink()):
            reason = f"{dest} already exists in the cemetery"
        if reason is not None:
            return {
                "status": "error",
                "error_type": "execution_error",
                "message": f"Phase 1 failed: not archiving bee '{bee_id}': {reason}. No bees were moved.",
            }
        bee_dirs.append((bee_id, bee_dir))

    cemetery_dir.mkdir(exist_ok=True)

    # Record bee directory paths before moving so we can detect cascade-moved children
    bee_dir_paths: set[Path] = set()

    moved_bees: list[tuple[str, Path]] = []  # (bee_id, cemetery_dest)
    for bee_id, bee_dir in bee_dirs:
        bee_dir_paths.add(bee_dir)
        dest = cemetery_dir / bee_dir.name
        # Check again just before the move: the target can appear after the
        # pre-check (another run), and shutil.move would nest the bee inside it
        if dest.exists() or dest.is_symlink():
            return {
                "status": "error",
                "error_type": "execution_error",
                "message": f"Phase 1 failed: could not move '{bee_id}': {dest} already exists in the cemetery",
            }
        try:
            shutil.move(str(bee_dir), str(dest))
            moved_bees.append((bee_id, dest))
        except Exception as e:
            return {
                "status": "error",
                "error_type": "execution_error",
                "message": f"Phase 1 failed: could not move '{bee_id}': {e}",
            }

    # ── Step 4b: Separate cascaded children from truly skipped ──────────
    # Check the pre-move paths against moved directories without rescanning.
    # With duplicate IDs, any copy outside those directories keeps the ID live.
    cascaded: list[str] = []
    skipped: list[str] = []
    for tid in non_bee_ids:
        if not any(
            bee_dir_paths.isdisjoint(ticket_file.parents)
            for ticket_file in match_paths.get(tid, [])
        ):
            # Ticket no longer exists in the live hive — it was cascade-moved
            # with its parent bee directory.
            cascaded.append(tid)
        else:
            # Ticket still exists — it wasn't inside any moved bee directory.
            skipped.append(tid)
    cascaded.sort()
    skipped.sort()

    # ── Step 5: Phase 2 — best-effort rename ────────────────────────────
    archived_count = 0
    archived_guids: list[str] = []

    for _bee_id, subtree_root in moved_bees:
        # Visit children before parents so child renames complete first: reverse the
        # top-down walk, which also skips another hive nested in the subtree
        for dirpath, _dirs, files in reversed(list(walk_hive(subtree_root))):
            dir_name = Path(dirpath).name
            if not is_ticket_id(dir_name):
                continue

            md_name = f"{dir_name}.md"
            if md_name not in files:
                continue

            # This is a ticket directory — count it
            archived_count += 1

            # Read guid from frontmatter
            md_path = Path(dirpath) / md_name
            try:
                ticket = read_ticket(ticket_id=dir_name, file_path=md_path, use_cache=False)
                guid = ticket.guid
            except Exception as e:
                logger.warning("undertaker: could not read ticket %s: %s", dir_name, e)
                continue

            if not guid:
                continue

            archived_guids.append(guid)

            # Rename file and directory
            tier_prefix = dir_name.split(".")[0]  # "b", "t1", "t2", etc.
            new_base = f"{tier_prefix}.{guid}"

            try:
                new_md_path = Path(dirpath) / f"{new_base}.md"
                md_path.rename(new_md_path)
            except Exception as e:
                logger.warning("undertaker: rename file failed for %s: %s", md_path, e)
                continue  # skip dir rename if file rename failed

            try:
                new_dir_path = Path(dirpath).parent / new_base
                Path(dirpath).rename(new_dir_path)
            except Exception as e:
                logger.warning("undertaker: rename dir failed for %s: %s", dirpath, e)

    return {
        "status": "success",
        "archived_count": archived_count,
        "archived_guids": sorted(archived_guids),
        "skipped": skipped,
        "cascaded": cascaded,
    }


@queen_write_scope(hive_param="hive_name")
async def _undertaker(
    hive_name: str,
    query_yaml: str | None = None,
    query_name: str | None = None,
    resolved_root: Path | None = None,
) -> dict[str, Any]:
    """Archive bee tickets matching a query into the hive's /cemetery directory.

    Thin async wrapper that resolves repo_root, sets context, and delegates
    to _undertaker_core.

    Args:
        hive_name: Hive to operate on (required)
        query_yaml: YAML string for freeform query (mutually exclusive with query_name)
        query_name: Name of a registered query (mutually exclusive with query_yaml)
        resolved_root: Pre-resolved repo root path (injected by adapter)

    Returns:
        dict with status, archived_count, archived_guids, skipped, cascaded
    """
    if resolved_root is not None:
        with repo_root_context(resolved_root):
            return _undertaker_core(hive_name, query_yaml=query_yaml, query_name=query_name)
    return _undertaker_core(hive_name, query_yaml=query_yaml, query_name=query_name)


class UndertakerScheduler:
    """Background scheduler that periodically runs the undertaker on configured hives.

    Spawns a daemon thread that sleeps in short increments and fires the
    undertaker for each hive whose interval has elapsed.
    """

    def __init__(self, bees_config: BeesConfig, repo_root: Path) -> None:
        self._repo_root = repo_root
        self._schedules: list[dict[str, Any]] = []
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

        for hive_name, hive_cfg in bees_config.hives.items():
            if hive_cfg.undertaker_schedule_seconds is None:
                continue
            self._schedules.append({
                "hive_name": hive_name,
                "interval": hive_cfg.undertaker_schedule_seconds,
                "query_yaml": hive_cfg.undertaker_schedule_query_yaml,
                "query_name": hive_cfg.undertaker_schedule_query_name,
                "log_path": hive_cfg.undertaker_schedule_log_path,
            })

    @property
    def active(self) -> bool:
        """True if there are hives with undertaker schedules configured."""
        return len(self._schedules) > 0

    def start(self) -> None:
        """Start the background scheduler thread."""
        if not self.active:
            return
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()
        logger.info(
            "Undertaker scheduler started for %d hive(s)", len(self._schedules)
        )

    def stop(self) -> None:
        """Signal the scheduler to stop and wait for it to finish."""
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=10)
            self._thread = None
        logger.info("Undertaker scheduler stopped")

    def _run_loop(self) -> None:
        """Main loop: check schedules every second, fire when interval elapsed."""
        now = time.monotonic()
        for sched in self._schedules:
            sched["last_run"] = now
        while not self._stop_event.is_set():
            now = time.monotonic()
            for sched in self._schedules:
                if now - sched["last_run"] >= sched["interval"]:
                    sched["last_run"] = now
                    self._fire(sched)
            self._stop_event.wait(timeout=1.0)

    def _fire(self, sched: dict[str, Any]) -> None:
        """Execute one undertaker run for a scheduled hive."""
        hive_name = sched["hive_name"]
        try:
            with repo_root_context(self._repo_root):
                fresh_config = load_bees_config()
        except ValueError as e:
            # Covers ConfigLoadError (unreadable or malformed file) and invalid settings.
            # Raising here would end the scheduler thread for good. Skip this run; the next
            # interval re-reads the file, so fixing it resumes the schedule without a restart.
            logger.error(
                "undertaker-scheduler: hive=%s config could not be loaded, skipping this run: %s",
                hive_name,
                e,
            )
            return
        if fresh_config is None:
            logger.warning(
                "undertaker-scheduler: hive=%s could not read config, skipping",
                hive_name,
            )
            return
        hive_config = fresh_config.hives.get(hive_name)
        if not hive_config or hive_config.undertaker_schedule_seconds is None:
            logger.info(
                "undertaker-scheduler: hive=%s no longer in config, skipping",
                hive_name,
            )
            return
        try:
            with repo_root_context(self._repo_root):
                result = _undertaker_core(
                    hive_name,
                    query_yaml=sched["query_yaml"],
                    query_name=sched["query_name"],
                )
            entry = (
                f"[{datetime.now(timezone.utc).isoformat()}] "
                f"[undertaker-scheduler] hive={hive_name} "
                f"query_name={sched.get('query_name') or ''} "
                f"query_yaml={sched.get('query_yaml') or ''} "
                f"status={result.get('status')} "
                f"archived={result.get('archived_count', 0)} "
                f"guids={result.get('archived_guids', [])} "
                f"skipped={result.get('skipped', [])} "
                f"cascaded={result.get('cascaded', [])}"
            )
            if result.get("status") == "error":
                entry += f" error={result.get('message', '')}"
            logger.info(entry)

            # Regenerate hive index after archival so index.md stays current
            if result.get("status") == "success":
                try:
                    with repo_root_context(self._repo_root):
                        generate_index(hive_name=hive_name)
                    logger.info(
                        "undertaker-scheduler: hive=%s index regenerated", hive_name
                    )
                except Exception as idx_err:
                    logger.warning(
                        "undertaker-scheduler: hive=%s index regeneration failed: %s",
                        hive_name,
                        idx_err,
                    )

            # Append to per-hive log file if configured
            log_path = sched.get("log_path")
            if log_path:
                try:
                    with open(log_path, "a", encoding="utf-8") as f:
                        f.write(entry + "\n")
                except Exception as log_err:
                    logger.warning(
                        "undertaker-scheduler: could not write to log %s: %s",
                        log_path,
                        log_err,
                    )
        except Exception as e:
            logger.error(
                "undertaker-scheduler: unexpected error for hive=%s: %s",
                hive_name,
                e,
            )
