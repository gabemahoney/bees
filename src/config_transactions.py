"""Permanent revision claims for lock-free, sequential config mutations.

A successful hard link is irrevocable. Publishing config.json is only a
materialized view; every reader must check for a successor before using it.
"""

import errno
import hashlib
import json
import logging
import os
import random
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)
STAMP = "config_revision"
MAX_ATTEMPTS = 50
PUBLICATION_ROUNDS = 8
RETAIN_PAYLOADS = 16


class ConfigLoadError(ValueError):
    """The selected config or committed head cannot be loaded safely."""

    error_type = "config_load_error"

    def __init__(self, path: Path | str, message: str) -> None:
        super().__init__(message)
        self.path = str(path)


class ConfigConflictError(ValueError):
    """The bounded precommit retry budget was exhausted; no change committed."""

    error_type = "config_conflict"

    def __init__(self, path: Path | str) -> None:
        self.path = str(path)
        super().__init__(f"Concurrent config updates exhausted retries for {path}. Retry the command.")


class ConfigHardLinkError(OSError):
    """The selected filesystem cannot support the atomic config commit."""

    error_type = "config_hard_links_unsupported"

    def __init__(self, path: Path | str) -> None:
        self.path = str(path)
        super().__init__(
            f"Cannot update {path}: this filesystem does not support hard links. "
            "Select a config path on a filesystem with hard-link support."
        )


class ConfigWriteError(OSError):
    """A precommit filesystem write failed; no config change committed."""

    error_type = "config_error"

    def __init__(self, path: Path | str, error: OSError) -> None:
        self.path = str(path)
        super().__init__(f"Cannot write {path}: {error}")


CONFIG_ERRORS = (ConfigLoadError, ConfigConflictError, ConfigHardLinkError, ConfigWriteError)


def transaction_step(name: str, path: Path, revision: int | None = None) -> None:
    """No-op test hook at protocol boundaries (before/after named atomic steps)."""


def revision_dir(path: Path) -> Path:
    return path.with_name(path.name + ".revisions")


def payload_hash(data: dict) -> str:
    payload = {key: value for key, value in data.items() if key != STAMP}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def valid_revision(data: dict) -> int | None:
    stamp = data.get(STAMP)
    if not isinstance(stamp, dict):
        return None
    n = stamp.get("n")
    if type(n) is not int or n < 0 or stamp.get("sha256") != payload_hash(data):
        return None
    return n


def _decode(raw: bytes, path: Path) -> dict:
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ConfigLoadError(
            path, f"Malformed JSON in {path}: {exc}. Fix the file by hand; bees will not overwrite it."
        ) from exc
    if not isinstance(data, dict):
        raise ConfigLoadError(
            path,
            f"Invalid config in {path}: the top-level value must be a JSON object, "
            f"got {type(data).__name__}. Fix the file by hand; bees will not overwrite it.",
        )
    return data


def _stat_identity(stat: os.stat_result) -> tuple:
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def _read_publication(path: Path, default: dict) -> tuple[dict, dict | None, tuple | None]:
    transaction_step("before_read", path)
    try:
        with open(path, "rb") as stream:
            raw = stream.read()
            stat = os.fstat(stream.fileno())
    except (FileNotFoundError, NotADirectoryError):
        return dict(default), None, None
    except OSError as exc:
        raise ConfigLoadError(path, f"Cannot read {path}: {exc}") from exc
    identity = {
        "sha256": hashlib.sha256(raw).hexdigest(),
        "size": stat.st_size,
        "inode": stat.st_ino,
        "mtime_ns": stat.st_mtime_ns,
    }
    transaction_step("after_read_identity", path)
    return _decode(raw, path), identity, _stat_identity(stat)


def _unchanged(path: Path, identity: tuple | None) -> bool:
    transaction_step("before_identity_check", path)
    try:
        unchanged = _stat_identity(path.stat()) == identity
    except (FileNotFoundError, NotADirectoryError):
        unchanged = identity is None
    transaction_step("after_identity_check", path)
    return unchanged


def successor_exists(path: Path, revision: int) -> bool:
    transaction_step("before_probe", path, revision + 1)
    try:
        (revision_dir(path) / str(revision + 1)).stat()
        found = True
    except (FileNotFoundError, NotADirectoryError):
        found = False
    transaction_step("after_probe", path, revision + 1)
    return found


def _highest_claim(path: Path) -> int:
    transaction_step("before_list", path)
    try:
        return max((int(p.name) for p in revision_dir(path).iterdir() if p.name.isdecimal()), default=0)
    except (FileNotFoundError, NotADirectoryError):
        return 0


def _claim_head(path: Path, revision: int) -> tuple[dict, int]:
    while True:
        while successor_exists(path, revision):
            revision += 1
        claim = revision_dir(path) / str(revision)
        transaction_step("before_claim_read", path, revision)
        data = _decode(claim.read_bytes(), claim)
        transaction_step("after_claim_read", path, revision)
        if data == {"tombstone": True}:
            # A tombstone proves a successor committed. Its name remains forever.
            revision += 1
            continue
        if valid_revision(data) != revision:
            raise ConfigLoadError(path, f"Invalid config revision claim {claim}")
        return data, revision


@dataclass
class Head:
    data: dict
    revision: int
    last_adopted: dict | None
    foreign: bool
    published_revision: int | None


def discover_head(path: Path, default: dict) -> Head:
    """Read content and identity together, then revalidate after discovering claims."""
    for _ in range(MAX_ATTEMPTS):
        publication, identity, stat_identity = _read_publication(path, default)
        published_revision = valid_revision(publication)
        if published_revision is None:
            revision = _highest_claim(path)
            data, revision = _claim_head(path, revision) if revision else (publication, 0)
        else:
            revision = published_revision
            if successor_exists(path, revision):
                data, revision = _claim_head(path, revision + 1)
            else:
                data = publication
        if not _unchanged(path, stat_identity):
            continue
        last_adopted = data.get(STAMP, {}).get("last_adopted") if valid_revision(data) is not None else None
        foreign = published_revision is None and identity != last_adopted
        if foreign:
            data, last_adopted = publication, identity
        payload = {key: value for key, value in data.items() if key != STAMP}
        payload.setdefault("scopes", {})
        return Head(payload, revision, last_adopted, foreign, published_revision)
    raise ConfigConflictError(path)


def _write_temp(directory: Path, data: dict) -> str:
    fd, name = tempfile.mkstemp(dir=str(directory), prefix=".config.json.", text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        _remove_temp(name)
        raise
    return name


def _remove_temp(name: str) -> None:
    try:
        os.unlink(name)
    except OSError:
        logger.debug("Could not remove config tempfile %s", name, exc_info=True)


def stamped(data: dict, revision: int, last_adopted: dict | None) -> dict:
    return {**data, STAMP: {"n": revision, "sha256": payload_hash(data), "last_adopted": last_adopted}}


def commit(path: Path, head: Head, data: dict) -> bool:
    """Return False for EEXIST; map precommit write failures to config errors.

    A True result is an irrevocable commit.
    """
    directory = revision_dir(path)
    try:
        directory.mkdir(parents=True, exist_ok=True)
        revision = head.revision + 1
        temporary = _write_temp(directory, stamped(data, revision, head.last_adopted))
    except OSError as exc:
        raise ConfigWriteError(path, exc) from exc
    try:
        transaction_step("before_link", path, revision)
        try:
            os.link(temporary, directory / str(revision))
        except FileExistsError:
            return False
        except OSError as exc:
            unsupported = {errno.EPERM, errno.ENOTSUP, errno.ENOSYS, errno.EXDEV}
            if exc.errno in unsupported:
                raise ConfigHardLinkError(path) from exc
            raise ConfigWriteError(path, exc) from exc
    finally:
        _remove_temp(temporary)
    return True


def publish_head(path: Path, default: dict, our_revision: int, *, after_commit: bool = False) -> str | None:
    """Best effort after commit. Return a warning if publication is unconfirmed."""
    try:
        if after_commit:
            transaction_step("after_link", path, our_revision)
        for _ in range(PUBLICATION_ROUNDS):
            head = discover_head(path, default)
            if head.foreign or (head.published_revision is not None and head.published_revision >= head.revision):
                return None
            # Reopen via _claim_head: a selected old payload may now be a tombstone.
            data, revision = _claim_head(path, head.revision)
            temporary = _write_temp(path.parent, data)
            try:
                transaction_step("before_publish", path, revision)
                os.replace(temporary, path)
                transaction_step("after_publish", path, revision)
            finally:
                _remove_temp(temporary)
            transaction_step("before_verify", path, revision)
            observed = discover_head(path, default)
            transaction_step("after_verify", path, revision)
            if observed.foreign or (
                observed.published_revision is not None and observed.published_revision >= observed.revision
            ):
                return None
    except Exception as exc:
        detail = str(exc)
    else:
        detail = "publication verification exhausted its retry budget"
    warning = (
        f"Config revision {our_revision} committed for {path}, but publication is unconfirmed: {detail}. "
        "Fixed bees readers see the committed revision. Older bees readers may see stale data; "
        "even sequential legacy writes are unsafe until publication is repaired."
    )
    logger.warning(warning)
    return warning


def tombstone_old_claims(path: Path, revision: int) -> None:
    """Bound retained payload bytes, never remove a committed revision name."""
    try:
        for claim in revision_dir(path).iterdir():
            if not claim.name.isdecimal() or int(claim.name) >= revision - RETAIN_PAYLOADS:
                continue
            if claim.stat().st_size <= len('{"tombstone": true}\n'):
                continue
            temporary = _write_temp(revision_dir(path), {"tombstone": True})
            try:
                transaction_step("before_tombstone", path, int(claim.name))
                os.replace(temporary, claim)
                transaction_step("after_tombstone", path, int(claim.name))
            finally:
                _remove_temp(temporary)
    except Exception:
        logger.warning("Could not tombstone old config claims for %s", path, exc_info=True)


def retry_delay(attempt: int) -> None:
    time.sleep(random.uniform(0.001, min(0.05, 0.002 * (attempt + 1))))
