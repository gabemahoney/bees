"""Path resolution utilities for ticket file management."""

import errno
import logging
import os
import stat
from collections.abc import Callable, Generator, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .id_utils import is_long_form_id, is_ticket_id, normalize_hive_name, parent_id_from_ticket_id
from .reader import get_ticket_type, read_ticket
from .types import TicketType

logger = logging.getLogger(__name__)

# Directory that marks a hive root; it holds the hive's identity.json
HIVE_MARKER_DIR = ".hive"

# Directories a deep walk never enters, besides hidden ones
_DEEP_WALK_EXCLUDED_DIRS = frozenset({"evicted", "cemetery"})


def _is_deep_walk_dir(name: str) -> bool:
    """Return True if a deep walk enters a subdirectory with this name."""
    return not name.startswith(".") and name not in _DEEP_WALK_EXCLUDED_DIRS


def _relpath_inside(path: str, base: str) -> str | None:
    """Return path relative to base if path is strictly inside base, else None."""
    try:
        rel = os.path.relpath(path, base)
    except ValueError:  # path and base are on different drives
        return None
    if rel in (os.curdir, os.pardir) or rel.startswith(os.pardir + os.sep):
        return None
    return rel


def _registered_root_paths_inside(hive_path: str, top: str, bases: set[str]) -> Iterator[str]:
    """Yield one registration's contained roots in the walk root's spelling."""
    for registered_root in {os.path.abspath(hive_path), os.path.realpath(hive_path)}:
        for base in bases:
            rel = _relpath_inside(registered_root, base)
            if rel is not None:
                yield os.path.join(top, rel)


def _registered_hive_roots_inside(top: str, global_config: dict | None = None) -> frozenset[str]:
    """Return the roots of registered hives strictly inside top, spelled as os.walk(top) spells them.

    Hive roots come from every scope of the supplied config, or one loaded here.
    Both top and each registration are matched as given and with symlinks resolved.
    """
    from .config import CONFIG_ERRORS, load_global_config

    if global_config is None:
        try:
            global_config = load_global_config()
        except CONFIG_ERRORS:
            # Not a degraded-mode case: an empty set would let a walk enter a nested hive
            raise
        except (OSError, ValueError) as e:
            logger.warning(f"Cannot read registered hive roots from the global config: {e}")
            return frozenset()

    bases = {os.path.abspath(top), os.path.realpath(top)}
    inside: set[str] = set()
    for scope_data in global_config.get("scopes", {}).values():
        hives = scope_data.get("hives") if isinstance(scope_data, dict) else None
        if not isinstance(hives, dict):
            continue
        for hive_data in hives.values():
            hive_path = hive_data.get("path") if isinstance(hive_data, dict) else None
            if not isinstance(hive_path, str) or not hive_path:
                continue
            inside.update(_registered_root_paths_inside(hive_path, top, bases))
    return frozenset(inside)


def _is_other_hive_root(top: str, dirpath: str, dirnames: list[str], other_hive_roots: frozenset[str]) -> bool:
    """Return True if dirpath, as os.walk(top) yields it, is the root of a hive other than top.

    other_hive_roots is _registered_hive_roots_inside(top).
    """
    return dirpath != top and (HIVE_MARKER_DIR in dirnames or dirpath in other_hive_roots)


def walk_hive(
    hive_root: str | os.PathLike,
    enter: Callable[[str], bool] | None = None,
    skip_dirs: Iterable[str | os.PathLike] = (),
    *,
    onerror: Callable[[OSError], None] | None = None,
    global_config: dict | None = None,
) -> Iterator[tuple[str, list[str], list[str]]]:
    """Walk a hive's directory tree top-down like os.walk, never entering another hive.

    A directory below hive_root belongs to another hive when it holds its own
    .hive/ directory or is the root of a hive registered in any scope of the
    global config. Such a directory is not yielded and nothing under it is
    visited. hive_root itself is always walked, so it may be a hive root or a
    ticket directory inside one.

    The .hive/ check reads the directory listing os.walk already made, and the
    global config is loaded once per walk unless supplied, so pruning adds no per-directory I/O.

    Args:
        hive_root: Directory to walk.
        enter: Predicate on a subdirectory name; only subdirectories it accepts
            are entered. None enters every subdirectory.
        skip_dirs: Directories below hive_root to prune like another hive's
            root, e.g. the foreign subtrees of find_foreign_subtrees(). Paths
            not inside hive_root are ignored.
        onerror: Passed to os.walk for directory-listing errors. None keeps
            os.walk's default of ignoring them.
        global_config: Config snapshot for registered roots; None loads it.

    Yields:
        (dirpath, dirnames, filenames) as os.walk yields them, with dirnames
        already filtered by enter and sorted. dirnames may still name another
        hive's root; that directory is pruned when the walk reaches it.
    """
    top = os.fspath(hive_root)
    other_hive_roots = _registered_hive_roots_inside(top, global_config)
    skipped: set[str] = set()
    for skip_dir in skip_dirs:
        rel = _relpath_inside(os.path.abspath(skip_dir), os.path.abspath(top))
        if rel is not None:
            skipped.add(os.path.join(top, rel))
    for dirpath, dirs, files in os.walk(top, onerror=onerror):
        if dirpath in skipped or _is_other_hive_root(top, dirpath, dirs, other_hive_roots):
            dirs[:] = []
            continue
        dirs[:] = sorted(d for d in dirs if enter is None or enter(d))
        yield dirpath, dirs, files


def find_nested_hive_root(top: str | os.PathLike) -> Path | None:
    """Return the first root of another hive found strictly below top, or None.

    Walks every directory below top, hidden ones included, top-down. A
    directory is another hive's root when it holds its own .hive/ directory
    or is the root of a hive registered in any scope of the global config.
    Check this before deleting top, so another hive is never deleted with it.
    """
    top_str = os.fspath(top)
    other_hive_roots = _registered_hive_roots_inside(top_str)
    for dirpath, dirs, _files in os.walk(top_str):
        if _is_other_hive_root(top_str, dirpath, dirs, other_hive_roots):
            return Path(dirpath)
    return None


def find_enclosing_hive_root(hive_root: Path, path: Path) -> Path | None:
    """Return the root of another hive that path lies in below hive_root, or None.

    Checks each directory from just below hive_root down to path itself,
    outermost first, and returns the first that holds its own .hive/ directory
    or is the root of a hive registered in any scope of the global config.
    Returns None when path is hive_root itself or is not inside it.
    """
    top = os.fspath(hive_root)
    rel = _relpath_inside(os.path.abspath(path), os.path.abspath(top))
    if rel is None:
        return None
    other_hive_roots = _registered_hive_roots_inside(top)
    candidate = top
    for part in Path(rel).parts:
        candidate = os.path.join(candidate, part)
        if candidate in other_hive_roots or os.path.isdir(os.path.join(candidate, HIVE_MARKER_DIR)):
            return Path(candidate)
    return None


class _ArchivePathLoopError(ValueError):
    """An ownership path whose resolution reported a proven symlink loop."""


def _resolve_archive_path(path: Path) -> Path:
    """Resolve ownership paths, distinguishing loops from uncertain failures.

    Resolve strictly first so access errors cannot masquerade as unowned paths.
    Missing targets retain their resolved spelling. Normalize ELOOP, including
    Python 3.10's wrapping RuntimeError, to a distinct ValueError subclass.
    Other RuntimeErrors become ordinary ValueErrors without proving a loop;
    other failures propagate so registration uncertainty or scan failure stays
    visible to the caller.
    """
    try:
        try:
            return path.resolve(strict=True)
        except (FileNotFoundError, NotADirectoryError):
            return path.resolve()
    except (OSError, RuntimeError) as error:
        cause = error.__context__ if isinstance(error, RuntimeError) else error
        message = f"Cannot resolve archive ownership path {path}: {error}"
        if isinstance(cause, OSError) and cause.errno == errno.ELOOP:
            raise _ArchivePathLoopError(message) from error
        if isinstance(error, RuntimeError):
            raise ValueError(message) from error
        raise


@dataclass(frozen=True)
class ArchiveRootSnapshot:
    """Resolved registrations and whether linked-target ownership can be judged."""

    roots: frozenset[Path]
    complete: bool


def _archive_registered_roots() -> ArchiveRootSnapshot:
    """Snapshot resolved roots and uncertainty from every scope's registrations.

    Ignore entries without a non-empty string path; unrelated hive settings
    need no parsing. Warn and omit loops, which cannot identify usable roots.
    Other resolution failures warn and mark the snapshot incomplete: an alias
    may still name an accessible foreign hive. Keep every resolvable root even
    if archive selection rejected its settings. With an incomplete snapshot,
    callers reject linked targets before judging their nearest owner; ordinary
    cemeteries retain their usual traversal.
    Global config-loading failures still propagate to the per-hive handler.
    """
    from .config import load_global_config

    scopes = load_global_config().get("scopes", {})
    if not isinstance(scopes, dict):
        raise ValueError("Cannot determine archive ownership: scopes must be a dict")
    roots = set()
    complete = True
    for scope_name, scope in scopes.items():
        hives = scope.get("hives") if isinstance(scope, dict) else None
        if not isinstance(hives, dict):
            continue
        for hive_name, hive in hives.items():
            path = hive.get("path") if isinstance(hive, dict) else None
            if not isinstance(path, str) or not path:
                continue
            try:
                roots.add(_resolve_archive_path(Path(path)))
            except (OSError, ValueError) as error:
                is_loop = isinstance(error, _ArchivePathLoopError)
                complete = complete and is_loop
                logger.warning(
                    "Skipping archive ownership registration for hive '%s' in scope '%s': %s%s",
                    hive_name, scope_name, error, "" if is_loop else "; ownership snapshot is incomplete",
                )
    return ArchiveRootSnapshot(frozenset(roots), complete)


def _archive_hive_marker(directory: Path) -> bool:
    """Check for a .hive directory without hiding ownership-probe failures."""
    try:
        return stat.S_ISDIR((directory / HIVE_MARKER_DIR).stat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


class ArchiveHiveBoundary:
    """A hive scan's resolved root and shared all-scope registration snapshot.

    This archive-only check leaves lexical traversal and mutation guards alone.
    Construct it per hive scan, then check the cemetery and any listed file
    symlinks. An incomplete snapshot rejects linked targets before any nearest
    owner check: an omitted owner may lie below this searched root. Ordinary
    cemeteries remain eligible. The caller may reuse the snapshot within a lookup;
    no configuration, uncertainty or path state survives that lookup call.
    """

    def __init__(
        self, hive_root: Path, get_registered_roots: Callable[[], ArchiveRootSnapshot] = _archive_registered_roots
    ):
        """Resolve this hive before loading roots; own-root/config errors propagate.

        The loader records unresolved registrations and may reuse a snapshot.
        Resolve this hive independently so its own failure still rejects it.
        """
        self.hive_root = _resolve_archive_path(hive_root)
        self.registrations = get_registered_roots()

    def is_foreign(self, path: Path, *, is_file: bool = False) -> bool:
        """Reject foreign ownership or linked targets with incomplete registrations.

        path is the hive's direct cemetery or, with is_file, a yielded symlink.
        An incomplete snapshot warns and rejects every file symlink and any
        cemetery resolving away from the resolved hive root's cemetery path,
        even into this hive: an omitted nearer owner may be there. Aliases of
        the hive root alone do not make its ordinary cemetery a linked target.

        Otherwise check the directory, or file target's parent, then ancestors.
        The searched root is its own boundary, even unmarked/unregistered;
        other owners have a .hive directory or a resolved registration. The
        nearest owner wins, and no owner permits search. True means skip.
        Resolution/probe errors propagate; they never mean unowned. The caller
        retains the original path spelling for matching and returned hints.
        """
        resolved = _resolve_archive_path(path)
        if not self.registrations.complete and (is_file or resolved != self.hive_root / "cemetery"):
            logger.warning(
                "Skipping archive path %s in hive %s: ownership is uncertain because registrations could not resolve",
                path, self.hive_root,
            )
            return True
        directory = resolved.parent if is_file else resolved
        for candidate in (directory, *directory.parents):
            if candidate == self.hive_root:
                return False
            if candidate in self.registrations.roots or _archive_hive_marker(candidate):
                return True
        return False


def hive_crossing_reason(
    hive_root: Path, src: Path, dest: Path | None = None, operation: Literal["move", "delete"] = "move"
) -> str | None:
    """Return why moving src to dest, or deleting src, would cross into another hive, or None.

    Check this before moving or deleting a whole directory of the hive at
    hive_root, so another hive is never carried, deleted or entered with it.
    In order, the operation is refused when:

    - src, then dest, lies inside another hive nested below hive_root (see
      find_enclosing_hive_root()): that directory belongs to the other hive
    - another hive's root lies anywhere below src (see find_nested_hive_root()):
      the move would carry it off its path, the delete would remove it
    - dest already exists and another hive's root lies anywhere below it: src,
      or its entries, would land in a directory holding that hive

    Args:
        hive_root: Root of the hive src belongs to
        src: Directory to be moved or deleted
        dest: Where src would be moved, or None to skip the checks on dest
            (a delete, or a move whose dest lies in another hive)
        operation: "move" or "delete"; only changes the wording of the reason

    Returns:
        The reason the operation is refused, naming the other hive's root, or
        None if it may go ahead
    """
    for path in (src, dest):
        if path is None:
            continue
        other_hive_root = find_enclosing_hive_root(hive_root, path)
        if other_hive_root is not None:
            return f"{path} is inside another hive rooted at {other_hive_root}"
    other_hive_root = find_nested_hive_root(src)
    if other_hive_root is not None:
        consequence = "which the delete would remove" if operation == "delete" else "which the move would carry"
        return f"{src} holds another hive rooted at {other_hive_root}, {consequence}"
    if dest is not None and dest.exists():
        other_hive_root = find_nested_hive_root(dest)
        if other_hive_root is not None:
            return f"{dest} already exists and holds another hive rooted at {other_hive_root}"
    return None


def iter_ticket_files(hive_root: Path, *, global_config: dict | None = None) -> Generator[Path, None, None]:
    """Yield all ticket .md files in a hive using selective directory traversal.

    Only recurses into directories whose names match the ticket ID pattern,
    naturally excluding /cemetery, eggs/, .hive/, evicted/, and any future
    special directories. Never enters another hive nested inside this one
    (a subdirectory with its own .hive/ or a registered hive root; see
    walk_hive()). Pass global_config to use its registered roots without reloading.

    Yields:
        Path objects for files matching {ticket_id}/{ticket_id}.md pattern.
        Skips index.md files.
    """
    for dirpath, _dirs, files in walk_hive(hive_root, enter=is_ticket_id, global_config=global_config):
        dir_name = Path(dirpath).name
        if is_ticket_id(dir_name):
            md_name = f"{dir_name}.md"
            if md_name in files:
                yield Path(dirpath) / md_name


def _is_archive_dir(name: str) -> bool:
    return is_ticket_id(name) or is_long_form_id(name)


def _raise_walk_error(error: OSError) -> None:
    raise error


def _is_archive_ticket_file(dir_name: str, filename: str) -> bool:
    """Match a listed file to an eligible archive directory, allowing a file-only rename."""
    if filename == f"{dir_name}.md":
        return True
    if not is_ticket_id(dir_name) or not filename.endswith(".md"):
        return False
    stem = filename[:-3]
    if not is_long_form_id(stem):
        return False
    dir_tier, _, dir_id = dir_name.partition(".")
    tier, _, guid = stem.partition(".")
    return tier == dir_tier and guid.startswith(dir_id.replace(".", ""))


def iter_archive_ticket_files(cemetery_root: Path) -> Generator[Path, None, None]:
    """Yield archived ticket files, including files renamed before their directories.

    Enter only ticket-ID and Long-Form-ID directories, pruning nested hives
    through walk_hive(). Files must match the directory name or be a Long-Form
    name with the same tier and short-ID prefix as an unrenamed directory.
    Non-ticket folders (including artifacts and foreign subtrees) are skipped.

    The caller selects the cemetery and checks that it is not itself inside
    another hive. Traversal errors propagate so a caller can discard the whole
    hive's partial results. Paths come only from the directory listings.
    """
    for dirpath, _dirs, files in walk_hive(cemetery_root, enter=_is_archive_dir, onerror=_raise_walk_error):
        dir_name = Path(dirpath).name
        if not _is_archive_dir(dir_name):
            continue
        for filename in sorted(files):
            if _is_archive_ticket_file(dir_name, filename):
                yield Path(dirpath) / filename


def iter_ticket_files_deep(
    hive_root: Path, *, skip_dirs: Iterable[str | os.PathLike] = ()
) -> Generator[Path, None, None]:
    """Yield all ticket .md files, including misplaced ones.

    Broader traversal for the linter: enters all directories except hidden
    ones (naturally excludes .hive/), evicted/ and cemetery/, finding tickets
    even in wrong locations or with non-standard directory names. Never enters
    another hive nested inside this one (a subdirectory with its own .hive/
    or a registered hive root; see walk_hive()). Only yields files matching
    the {dirname}/{dirname}.md naming convention.

    By default yields every match, including tickets inside a foreign subtree
    (a tree that another ticket's folder holds under a non-ticket directory; see
    find_foreign_subtrees()). Callers like the linter's TicketScanner filter
    those out after discovery. Once foreign roots are known, pass them as
    skip_dirs to prune their subtrees through walk_hive().

    Use iter_ticket_files() for normal operations on well-structured hives.
    Use this function when scanning for misplaced or invalid tickets.
    """
    for dirpath, _dirs, files in walk_hive(hive_root, enter=_is_deep_walk_dir, skip_dirs=skip_dirs):
        dir_name = Path(dirpath).name
        md_name = f"{dir_name}.md"
        if md_name in files:
            yield Path(dirpath) / md_name


@dataclass
class ForeignSubtree:
    """A directory tree inside a ticket's folder that holds tickets foreign to the hive.

    Attributes:
        root: The subtree's root directory (a non-ticket directory below the owner)
        owner_id: ID of the ticket whose folder holds the subtree (the nearest
            ticket-ID directory above root)
        ticket_ids: Names of the {dirname}/{dirname}.md files found in the
            subtree and left out of the scan
        files: The same files, as paths, in the order of ticket_ids
    """

    root: Path
    owner_id: str
    ticket_ids: list[str]
    files: list[Path] = field(default_factory=list)


def _id_lineage(start_id: str, first_parent: str | None, parent_of_id: Callable[[str], str | None]) -> set[str]:
    """Return the IDs start_id descends from, by its frontmatter and by its own spelling.

    The union of two chains: first_parent followed through parent_of_id (the
    frontmatter chain; a cycle stops at the first ID seen twice), and the
    parents encoded in the ID itself (t2.abc.de.fg -> t1.abc.de -> b.abc, see
    parent_id_from_ticket_id()). start_id itself is not included.
    """
    lineage: set[str] = set()
    parent_id = first_parent
    while parent_id and parent_id not in lineage:
        lineage.add(parent_id)
        parent_id = parent_of_id(parent_id)
    encoded = parent_id_from_ticket_id(start_id)
    # An ID that is no ticket ID (a malformed tier, e.g. t0.abc.de) ends the chain
    while encoded and is_ticket_id(encoded) and encoded not in lineage:
        lineage.add(encoded)
        encoded = parent_id_from_ticket_id(encoded)
    return lineage


def find_foreign_subtrees(
    hive_root: Path,
    ticket_files: Iterable[Path],
    parent_of_file: Callable[[Path], str | None],
    parent_of_id: Callable[[str], str | None],
    children_of_file: Callable[[Path], Iterable[str] | None] | None = None,
) -> list[ForeignSubtree]:
    """Return the foreign subtrees among the ticket files found below hive_root.

    A ticket folder can hold arbitrary content, e.g. a test fixture with a copy
    of another hive's tickets, which is no part of the hive. The rule decides
    per directory, outermost first, using only the ticket files whose stem is a
    ticket ID (other {dirname}/{dirname}.md files, like design/design.md, are
    never tickets for this rule):

    - A candidate is a directory X below hive_root whose name is not a ticket
      ID and that has a ticket-ID directory among its ancestors below hive_root.
    - The top tickets of X are the ticket files under X with no other ticket
      file's directory between X and them.
    - A top ticket T is vouched for when (a) T's ID is related to one of the
      ticket-ID directory names above X (equal to it, its ancestor, or its
      descendant, by frontmatter or by the ID's own spelling), or T's own
      frontmatter parent P has a settled ticket file whose ``children`` list
      contains T (a real ticket hand-moved under an unrelated ticket's plain
      folder; the parent need not be above X), and (b) no ticket file with T's
      ID exists at a settled location outside X. A settled ticket file is one
      whose path below hive_root passes through no candidate directory (no
      non-ticket-ID directory with a ticket-ID directory above it). Copies
      inside other candidate directories, like fixtures or other misplacements,
      do not count, so the verdict does not depend on the order the candidates
      are examined in.
    - X is foreign when it has at least one top ticket and either none is
      vouched for, or any top ticket has a copy of its ID at a settled location
      outside X. A real misplaced ticket never has a settled duplicate, so such
      a copy marks X as a fixture or copy even when other top tickets in it
      (e.g. one that exists only there) look related to the directories above.
      A foreign X is the foreign root: nothing under it is examined further, and
      its owner is the nearest ticket-ID directory above it.
    - Otherwise the walk goes on below X. A mixed X (some top tickets vouched
      for, some not, none with a settled duplicate) is not foreign; its
      unvouched tickets are the linter's to move.

    So tickets misplaced under a plain directory (``wrong/b.abc``), under the
    wrong parent, in a child's directory (``t1.abc.de/misc/b.abc``) or in a
    directory under their own ID's (``b.abc/misc/b.abc``), including a
    ``<id>.moving-XXXX`` directory left by a failed move, are not foreign.

    Args:
        hive_root: Root of the hive the files were found in
        ticket_files: {dirname}/{dirname}.md files found below hive_root
        parent_of_file: Maps a ticket file to the parent in its own frontmatter,
            or None for a bee, a file that failed to load or a parent that is
            not a string
        parent_of_id: Maps a ticket ID to the parent in the frontmatter of the
            scanned ticket with that ID, or None. Continues the chain above.
        children_of_file: Maps a ticket file to the ``children`` in its own
            frontmatter, or None for a file that failed to load or children that
            are not a list. None (the default) vouches by lineage only.

    Returns:
        The foreign subtrees, outermost and in path order. Each one's
        ticket_ids and files hold the stems and paths of every file in
        ticket_files under its root.
    """
    all_files: list[tuple[tuple[str, ...], Path]] = [
        (ticket_file.parent.relative_to(hive_root).parts, ticket_file) for ticket_file in ticket_files
    ]
    # Directory (as parts below hive_root) -> its ticket file, for stems that are ticket IDs
    ticket_dirs = {parts: ticket_file for parts, ticket_file in all_files if is_ticket_id(ticket_file.stem)}
    dirs_by_id: dict[str, list[tuple[str, ...]]] = {}
    for parts, ticket_file in ticket_dirs.items():
        dirs_by_id.setdefault(ticket_file.stem, []).append(parts)

    # Candidate directory -> directories of its top tickets
    candidates: dict[tuple[str, ...], list[tuple[str, ...]]] = {}
    for parts in ticket_dirs:
        for i in range(len(parts) - 1):
            if is_ticket_id(parts[i]) or not any(is_ticket_id(part) for part in parts[:i]):
                continue
            if any(parts[:k] in ticket_dirs for k in range(i + 2, len(parts))):
                continue
            candidates.setdefault(parts[: i + 1], []).append(parts)

    lineage_of_dir: dict[tuple[str, ...], set[str]] = {}

    def dir_lineage(parts: tuple[str, ...]) -> set[str]:
        if parts not in lineage_of_dir:
            ticket_file = ticket_dirs.get(parts)
            first_parent = parent_of_file(ticket_file) if ticket_file else parent_of_id(parts[-1])
            lineage_of_dir[parts] = _id_lineage(parts[-1], first_parent, parent_of_id)
        return lineage_of_dir[parts]

    def settled(parts: tuple[str, ...]) -> bool:
        """Return True if no directory in parts is a candidate (a non-ticket-ID directory below a ticket-ID one)."""
        return not any(
            not is_ticket_id(part) and any(is_ticket_id(above) for above in parts[:i]) for i, part in enumerate(parts)
        )

    def has_settled_copy(x: tuple[str, ...], top: tuple[str, ...]) -> bool:
        """Return True if a file with the ID of the top ticket in directory top lies at a settled place outside x."""
        return any(other[: len(x)] != x and settled(other) for other in dirs_by_id[top[-1]])

    def listed_by_parent(top: tuple[str, ...]) -> bool:
        """Return True if the parent in the frontmatter of the top ticket in top is settled and lists it as a child."""
        if children_of_file is None:
            return False
        ticket_id = top[-1]
        parent_id = parent_of_file(ticket_dirs[top])
        if not parent_id:
            return False
        for parent_dir in dirs_by_id.get(parent_id, []):
            if settled(parent_dir) and ticket_id in (children_of_file(ticket_dirs[parent_dir]) or ()):
                return True
        return False

    def vouched(top: tuple[str, ...], above: list[tuple[str, ...]]) -> bool:
        """Return True if the top ticket in directory top is claimed by a directory above it or listed by its parent."""
        ticket_id = top[-1]
        lineage = _id_lineage(ticket_id, parent_of_file(ticket_dirs[top]), parent_of_id)
        return listed_by_parent(top) or any(
            voucher[-1] == ticket_id or voucher[-1] in lineage or ticket_id in dir_lineage(voucher) for voucher in above
        )

    roots: list[tuple[str, ...]] = []
    owners: dict[tuple[str, ...], str] = {}
    for x in sorted(candidates, key=lambda parts: (len(parts), parts)):
        if any(x[: len(root)] == root for root in roots):
            continue
        above = [x[: j + 1] for j, part in enumerate(x) if is_ticket_id(part)]

        tops = candidates[x]
        if any(has_settled_copy(x, top) for top in tops) or not any(vouched(top, above) for top in tops):
            roots.append(x)
            owners[x] = above[-1][-1]

    return [
        ForeignSubtree(
            root=hive_root.joinpath(*root),
            owner_id=owners[root],
            ticket_ids=[ticket_file.stem for parts, ticket_file in all_files if parts[: len(root)] == root],
            files=[ticket_file for parts, ticket_file in all_files if parts[: len(root)] == root],
        )
        for root in sorted(roots)
    ]


def build_ticket_path_map(
    ticket_ids: set[str],
    hive_collection: list[tuple[str, Any]] | None = None,
) -> dict[str, tuple[str, Path]]:
    """Walk all hives once to find paths for multiple tickets.

    Returns {ticket_id: (hive_name, path)} for all found tickets.

    Args:
        ticket_ids: Set of ticket IDs to locate.
        hive_collection: Optional list of (hive_name, hive_config) pairs. When
            provided, used instead of calling load_bees_config(). Allows callers
            (e.g. queen repos) to supply a merged collection spanning multiple
            scopes, including duplicate normalized names.
    """
    if hive_collection is not None:
        hive_items: list[tuple[str, Any]] = hive_collection
    else:
        from .config import load_bees_config

        config = load_bees_config()
        if not config or not config.hives:
            return {}
        hive_items = list(config.hives.items())

    result: dict[str, tuple[str, Path]] = {}
    needed = set(ticket_ids)
    for hive_name, hive_config in hive_items:
        if not needed:
            break
        hive_path = Path(hive_config.path)
        if not hive_path.exists():
            continue
        for tid in list(needed):
            candidate = compute_ticket_path(tid, hive_path)
            if candidate.exists():
                result[tid] = (hive_name, candidate)
                needed.discard(tid)
    return result


def _build_queen_hive_collection(
    resolved_root: Path | None, global_config: dict | None = None,
) -> list[tuple[str, Any]] | None:
    """Return a merged hive collection for queen repos, or None for non-queens.

    When resolved_root is a queen repo, flattens all hive configs from every
    scope in global config into a flat list of (hive_name, hive_config) pairs.
    Hives with the same normalized name from different scopes are both included
    so all paths are walked. Returns None for non-queen repos (existing behavior).

    Args:
        resolved_root: Repo root path, or None if unknown.
        global_config: Already-loaded config snapshot; load it only when omitted.

    Returns:
        List of (hive_name, hive_config) pairs for queen repos, else None.
    """
    if resolved_root is None:
        return None
    from .config import check_queen_elevation, get_all_scopes_config, load_global_config

    if global_config is None:
        global_config = load_global_config()
    is_queen, _ = check_queen_elevation(resolved_root, global_config)
    if not is_queen:
        return None
    all_scopes = get_all_scopes_config(global_config)
    merged: list[tuple[str, Any]] = []
    for scope_config in all_scopes.values():
        for hive_name, hive_config in scope_config.hives.items():
            merged.append((hive_name, hive_config))
    return merged


def build_read_hive_collection(repo_root: Path, global_config: dict) -> list[tuple[str, Any]]:
    """Select ordinary merged-scope or queen all-scope hives from one loaded snapshot."""
    from .config import get_scoped_config

    queen_collection = _build_queen_hive_collection(repo_root, global_config)
    if queen_collection is not None:
        return queen_collection
    config = get_scoped_config(repo_root, global_config)
    return list(config.hives.items()) if config else []


def _build_queen_hive_scope_map(resolved_root: Path | None) -> "dict[str, Any] | None":
    """Return {hive_name: BeesConfig} for queen repos for per-hive scope config lookup.

    Returns None for non-queen repos. When multiple scopes share the same normalized
    hive name, the first scope encountered wins (consistent with _build_queen_hive_collection).
    """
    if resolved_root is None:
        return None
    from .config import BeesConfig, check_queen_elevation, get_all_scopes_config, load_global_config

    global_config = load_global_config()
    is_queen, _ = check_queen_elevation(resolved_root, global_config)
    if not is_queen:
        return None
    scope_map: dict[str, BeesConfig] = {}
    for scope_cfg in get_all_scopes_config(global_config).values():
        for hive_name in scope_cfg.hives:
            scope_map.setdefault(hive_name, scope_cfg)
    return scope_map


def compute_ticket_path(ticket_id: str, hive_root: Path) -> Path:
    """Compute the expected filesystem path for a ticket without any directory scan.

    Since child IDs encode the full parent hierarchy, the path is fully deterministic:

        b.abc        → hive_root/b.abc/b.abc.md
        t1.abc.de    → hive_root/b.abc/t1.abc.de/t1.abc.de.md
        t2.abc.de.fg → hive_root/b.abc/t1.abc.de/t2.abc.de.fg/t2.abc.de.fg.md

    No filesystem access is performed — call ``.exists()`` on the result to check.
    """
    if "." not in ticket_id:
        raise ValueError(f"Malformed ticket ID (no dot separator): {ticket_id!r}")
    dot_idx = ticket_id.index(".")
    prefix = ticket_id[:dot_idx]  # "b", "t1", "t2", …
    short_id = ticket_id[dot_idx + 1 :]  # "abc", "abc.de", "abc.de.fg", …
    segments = short_id.split(".")

    # Start at hive root, then descend through the bee directory
    path = hive_root / f"b.{segments[0]}"

    if prefix != "b":
        tier_num = int(prefix[1:])
        for level in range(1, tier_num + 1):
            level_id = f"t{level}." + ".".join(segments[: level + 1])
            path = path / level_id

    return path / f"{ticket_id}.md"


def find_ticket_file(
    hive_root: Path, ticket_id: str, deep: bool = False, skip_dirs: Iterable[str | os.PathLike] = ()
) -> Path | None:
    """Find a specific ticket's .md file using selective directory traversal.

    Returns the first matching {ticket_id}/{ticket_id}.md file found. Never
    enters another hive nested inside this one (see walk_hive()).

    Args:
        hive_root: Root path of the hive to search
        ticket_id: Ticket ID to find
        deep: If False (default), only enters ticket-ID directories.
              If True, enters all non-hidden directories except evicted/ and
              cemetery/ (for finding misplaced tickets).
        skip_dirs: Directories never entered, e.g. the foreign subtrees of
              find_foreign_subtrees(), so a copy of the ticket inside one is
              never found in place of the hive's own

    Returns:
        Path to the ticket's .md file, or None if not found
    """
    md_name = f"{ticket_id}.md"
    enter = _is_deep_walk_dir if deep else is_ticket_id
    for dirpath, _dirs, files in walk_hive(hive_root, enter=enter, skip_dirs=skip_dirs):
        if Path(dirpath).name == ticket_id and md_name in files:
            return Path(dirpath) / md_name

    return None


def get_ticket_path(ticket_id: str, ticket_type: TicketType, hive_name: str) -> Path:
    """
    Get the full file path for a ticket based on its ID and hive name.

    Tickets are stored in hierarchical directory structure where each ticket
    has its own directory: {ticket_id}/{ticket_id}.md

    For existing tickets, scans the hive recursively to find the ticket file.
    For new tickets (file doesn't exist), use compute_ticket_directory() instead.

    Args:
        ticket_id: The ticket ID (e.g., "b.Amx", "t1.X4F2")
        ticket_type: The type of ticket (kept for API compatibility)
        hive_name: The hive name for storage location (required)

    Returns:
        Path object pointing to the ticket's markdown file

    Raises:
        ValueError: If ticket_id is empty or hive not found in config
        FileNotFoundError: If ticket file doesn't exist in the hive

    Examples:
        >>> get_ticket_path("b.Amx", "bee", "backend")
        PosixPath('/path/to/backend/b.Amx/b.Amx.md')
    """
    if not ticket_id:
        raise ValueError("ticket_id cannot be empty")

    if not hive_name:
        raise ValueError("hive_name cannot be empty")

    # Normalize hive_name for config lookup (handles display names like "Back End" -> "back_end")
    normalized_hive = normalize_hive_name(hive_name)

    # Load config to get hive path
    from .config import load_bees_config

    config = load_bees_config()

    if not config or normalized_hive not in config.hives:
        raise ValueError(f"Hive '{hive_name}' (normalized: '{normalized_hive}') not found in config")

    base_dir = Path(config.hives[normalized_hive].path)

    result = compute_ticket_path(ticket_id, base_dir)
    if result.exists():
        return result

    raise FileNotFoundError(f"Ticket file for '{ticket_id}' not found in hive '{hive_name}'")


def compute_ticket_directory(ticket_id: str, parent_id: str | None, hive_name: str) -> Path:
    """
    Compute the target directory path for a ticket within a hive.

    Used for new ticket creation to determine where the ticket directory should be created.

    Hierarchical structure:
    - Bees (no parent): {hive_root}/{ticket_id}/
    - Children (with parent): {parent_dir}/{ticket_id}/

    Args:
        ticket_id: The ticket ID (e.g., "b.Amx", "t1.X4F2")
        parent_id: The parent ticket ID (None for bees at root level)
        hive_name: The hive name for storage location

    Returns:
        Path object pointing to the ticket's directory

    Raises:
        ValueError: If ticket_id is empty or hive not found in config
        FileNotFoundError: If parent ticket doesn't exist (for child tickets)

    Examples:
        >>> compute_ticket_directory("b.Amx", None, "backend")
        PosixPath('/path/to/backend/b.Amx')

        >>> compute_ticket_directory("t1.X4F2", "b.Amx", "backend")
        PosixPath('/path/to/backend/b.Amx/t1.X4F2')
    """
    if not ticket_id:
        raise ValueError("ticket_id cannot be empty")

    if not hive_name:
        raise ValueError("hive_name cannot be empty")

    # Normalize hive_name for config lookup
    normalized_hive = normalize_hive_name(hive_name)

    # Load config to get hive path
    from .config import load_bees_config

    config = load_bees_config()

    if not config or normalized_hive not in config.hives:
        raise ValueError(f"Hive '{hive_name}' (normalized: '{normalized_hive}') not found in config")

    base_dir = Path(config.hives[normalized_hive].path)

    # If no parent, ticket directory is at hive root
    if parent_id is None:
        return base_dir / ticket_id

    # If parent exists, find parent's directory and nest under it
    try:
        # Use a dummy type since we're just finding the path
        parent_path = get_ticket_path(parent_id, "bee", hive_name)
        parent_dir = parent_path.parent
        return parent_dir / ticket_id
    except FileNotFoundError as err:
        raise FileNotFoundError(f"Parent ticket '{parent_id}' not found in hive '{hive_name}'") from err


def ensure_ticket_directory_exists(hive_name: str) -> None:
    """
    Ensure the hive root directory exists, creating it if necessary.

    With flat storage, all tickets are stored in hive root, so we only need
    to ensure the hive directory itself exists (no type-specific subdirectories).

    Args:
        hive_name: Name of the hive (required)

    Raises:
        ValueError: If hive_name is not provided
    """
    if not hive_name:
        raise ValueError("hive_name is required")

    hive_dir = Path.cwd() / hive_name
    hive_dir.mkdir(parents=True, exist_ok=True)


def infer_ticket_type_from_id(ticket_id: str) -> TicketType | None:
    """
    Infer ticket type from its ID by reading YAML frontmatter from ticket file.

    Searches all configured hives recursively to find the ticket file using
    the hierarchical pattern {ticket_id}/{ticket_id}.md. Type is determined
    from the 'type' field in the YAML frontmatter.

    Args:
        ticket_id: The ticket ID (e.g., "b.Amx", "t1.X4F2")

    Returns:
        The ticket type ('bee', 't1', 't2', etc.) if found, None if not found

    Examples:
        >>> infer_ticket_type_from_id("b.Amx")
        'bee'

        >>> infer_ticket_type_from_id("nonexistent.id")
        None
    """
    if not ticket_id:
        return None

    return get_ticket_type(ticket_id)


def list_tickets(ticket_type: TicketType | None = None) -> list[Path]:
    """
    List all ticket files from all configured hives, optionally filtered by type.

    Scans hive directories recursively for hierarchical ticket storage.
    Excludes special directories (eggs, evicted, .hive), other hives nested
    inside a hive, and index.md files.
    Only includes files matching the pattern {ticket_id}/{ticket_id}.md.

    Args:
        ticket_type: Optional ticket type to filter by. If None, returns all tickets.
                    Valid types: "bee" or any tier from child_tiers config (t1, t2, t3, etc.)

    Returns:
        List of Path objects pointing to ticket markdown files across all hives

    Raises:
        ValueError: If ticket_type is not a valid type according to child_tiers config

    Examples:
        >>> list_tickets("bee")
        [PosixPath('/path/to/backend/b.Amx/b.Amx.md'), ...]

        >>> list_tickets("t1")  # Filter by tier
        [PosixPath('/path/to/backend/b.Amx/t1.X4F2/t1.X4F2.md'), ...]

        >>> list_tickets()  # All tickets from all hives
        [PosixPath('backend/b.Amx/b.Amx.md'), ...]
    """
    from .config import load_bees_config

    all_tickets = []

    # Load hive configuration
    config = load_bees_config()

    if not config or not config.hives:
        # No hives configured - return empty list
        return []

    # Validate ticket_type if provided
    if ticket_type is not None:
        from .validator import BASE_TIER

        # Build valid types: base tier + tier IDs + friendly names
        valid_types = {BASE_TIER}
        if config.child_tiers:
            # Add tier IDs (t1, t2, t3...)
            valid_types.update(config.child_tiers.keys())

            # Add friendly names (singular/plural if provided)
            for tier_config in config.child_tiers.values():
                if tier_config.singular:
                    valid_types.add(tier_config.singular)
                if tier_config.plural:
                    valid_types.add(tier_config.plural)

        if ticket_type not in valid_types:
            available = ", ".join(sorted(valid_types))
            raise ValueError(f"Invalid ticket type '{ticket_type}'. Valid types for this configuration: {available}")

    # Iterate all hives
    for _hive_name, hive_config in config.hives.items():
        hive_path = Path(hive_config.path)

        if not hive_path.exists():
            continue

        # Selective traversal: only enters ticket-ID directories
        ticket_files = list(iter_ticket_files(hive_path))

        for ticket_file in ticket_files:
            try:
                ticket_id = ticket_file.stem
                ticket = read_ticket(ticket_id, file_path=ticket_file)
                if ticket_type is None or ticket.type == ticket_type:
                    all_tickets.append(ticket_file)
            except Exception as e:
                import warnings

                warnings.warn(f"Failed to load ticket {ticket_file}: {e}. Skipping.", stacklevel=2)
                continue

    return sorted(all_tickets)
