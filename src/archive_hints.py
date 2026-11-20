"""Read-only archive discovery and hint formatting shared by ticket commands."""

import logging
import stat
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import TypedDict

from .id_utils import ArchiveIDKind, classify_archive_id, is_long_form_id, is_ticket_id
from .parser import ParseError
from .paths import ArchiveHiveBoundary, ArchiveRootSnapshot, _archive_registered_roots, iter_archive_ticket_files
from .reader import read_ticket
from .validator import ValidationError

logger = logging.getLogger(__name__)


class ArchiveMatch(TypedDict):
    hive: str
    path: str


class ArchiveHint(TypedDict):
    id: str
    message: str
    matches: list[ArchiveMatch]


@dataclass(frozen=True)
class ArchiveLookupResult:
    """Wire-ready hints and internal metadata for bee-only commands."""

    archive_hints: list[ArchiveHint]
    non_bee_ids: frozenset[str]


@dataclass(frozen=True)
class _Target:
    id: str
    kind: ArchiveIDKind
    tier: str | None
    value: str  # GUID or the dot-stripped short ID


def _eligible_targets(target_ids: Iterable[str]) -> list[_Target]:
    targets = []
    for target_id in dict.fromkeys(target_ids):
        kind = classify_archive_id(target_id)
        if kind == "other":
            continue
        if kind == "guid":
            tier, value = None, target_id
        else:
            tier, _, value = target_id.partition(".")
            value = value.replace(".", "")
        targets.append(_Target(target_id, kind, tier, value))
    return targets


def _matching_ids(file_path: Path, targets: list[_Target]) -> list[str]:
    """Match listed names, reading once only if a short name needs GUID confirmation."""
    stem = file_path.stem
    tier, _, value = stem.partition(".")
    long_form = is_long_form_id(stem)
    short_form = is_ticket_id(stem) and not long_form
    matches = []
    confirm = []
    for target in targets:
        if target.kind == "ticket_id":
            if stem == target.id or (long_form and target.tier == tier and value.startswith(target.value)):
                matches.append(target.id)
        elif long_form:
            if value == target.value and (target.tier is None or target.tier == tier):
                matches.append(target.id)
        elif short_form and (target.tier is None or target.tier == tier):
            if target.value.startswith(value.replace(".", "")):
                confirm.append(target)

    if confirm:
        try:
            guid = read_ticket(stem, file_path=file_path, use_cache=False).guid
        except (OSError, ParseError, ValidationError) as error:
            logger.warning("Cannot confirm archived ticket GUID in %s: %s", file_path, error)
        else:
            matches.extend(target.id for target in confirm if target.value == guid)
    return matches


def _lookup_hive(
    targets: list[_Target], hive_name: str, hive_path: Path | str,
    get_registered_roots: Callable[[], ArchiveRootSnapshot],
) -> tuple[dict[str, list[ArchiveMatch]], set[str]]:
    """Keep results private until traversal and resolved ownership checks succeed.

    Reject foreign-owned cemeteries before walking and foreign file symlinks
    before matching or GUID reads. Regular files need no ownership recheck;
    walk_hive prunes nested hives and never follows descendant directory links.
    Ownership uses the lookup's shared registration snapshot and preserves
    lexical hint paths. Looping registrations are omitted; other unresolved
    registrations make every linked cemetery and file symlink uncertain, even
    if its target is inside the searched root. Skip them while keeping ordinary
    cemeteries/files. Complete snapshots retain nearest-owner checks, allowing
    own/unowned targets. Own-path resolution, probe and config errors still
    propagate so the caller discards this hive's matches and internal metadata.
    """
    matches: dict[str, list[ArchiveMatch]] = {}
    non_bee_ids: set[str] = set()
    hive_root = Path(hive_path).absolute()
    cemetery = hive_root / "cemetery"
    try:
        cemetery_mode = cemetery.stat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return matches, non_bee_ids
    if not stat.S_ISDIR(cemetery_mode):
        return matches, non_bee_ids
    boundary = ArchiveHiveBoundary(hive_root, get_registered_roots)
    if boundary.is_foreign(cemetery):
        return matches, non_bee_ids

    for file_path in sorted(iter_archive_ticket_files(cemetery), key=str):
        if stat.S_ISLNK(file_path.lstat().st_mode) and boundary.is_foreign(file_path, is_file=True):
            continue
        for target_id in _matching_ids(file_path, targets):
            matches.setdefault(target_id, []).append({"hive": hive_name, "path": str(file_path)})
            if file_path.stem.partition(".")[0] != "b":
                non_bee_ids.add(target_id)
    return matches, non_bee_ids


def _build_hint(target_id: str, matches: list[ArchiveMatch]) -> ArchiveHint:
    locations = "; ".join(f"hive '{match['hive']}': {match['path']}" for match in matches)
    if len(matches) == 1:
        message = (
            f"{target_id} is an archived ticket in {locations}. "
            "bees does not read archived tickets; open the file directly."
        )
    else:
        message = (
            f"{target_id} matches {len(matches)} archived tickets: {locations}. "
            "bees does not read archived tickets; open the files directly."
        )
    return {"id": target_id, "message": message, "matches": matches}


def lookup_archive_hints(
    target_ids: Iterable[str], searched_hives: Iterable[tuple[str, Path | str]]
) -> ArchiveLookupResult:
    """Find all archive matches for unresolved targets in already selected hives.

    Call once per command core invocation, with targets in input order and
    (registered hive name, path) pairs in search order. Async callers run this
    synchronous filesystem scan through asyncio.to_thread(). The caller owns
    live lookup and scope selection; this function never constructs paths from
    targets, returns ticket contents, writes files, or keeps state between calls.

    Hints are ordered by each target's first input occurrence; their matches by
    hive search order, then path. Read failures reject only GUID confirmations.
    A registration snapshot is shared only within this call. Unresolved roots
    warn once: loops are omitted, other failures mark ownership incomplete.
    Incomplete snapshots warn and skip linked cemeteries and all file symlinks;
    ordinary cemeteries/files remain eligible. Walk, own-path, probe and config
    failures discard that hive's matches and metadata; later hives retry failed
    config loads. Foreign cemeteries/file links are skipped before matching.
    Callers omit empty archive_hints and use its hint messages for replacements.
    non_bee_ids stays off the wire.
    """
    targets = _eligible_targets(target_ids)
    if not targets:
        return ArchiveLookupResult([], frozenset())

    matches: dict[str, list[ArchiveMatch]] = {}
    non_bee_ids: set[str] = set()
    get_registered_roots = cache(_archive_registered_roots)
    for hive_name, hive_path in searched_hives:
        try:
            hive_matches, hive_non_bee_ids = _lookup_hive(targets, hive_name, hive_path, get_registered_roots)
        except (OSError, ValueError) as error:
            logger.warning("Cannot search archive in hive '%s': %s", hive_name, error)
            continue
        for target_id, locations in hive_matches.items():
            matches.setdefault(target_id, []).extend(locations)
        non_bee_ids.update(hive_non_bee_ids)

    hints = [_build_hint(target.id, matches[target.id]) for target in targets if target.id in matches]
    return ArchiveLookupResult(hints, frozenset(non_bee_ids))
