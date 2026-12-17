"""Focused contract checks for permanent config claims and mutation adapters."""

import ast
import asyncio
import errno
import json
import os
import shutil
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path

import pytest

from src import config
from src import config_transactions as tx
from tests.helpers import backdate, tree_snapshot


@pytest.fixture
def config_path():
    root = Path(tempfile.mkdtemp(dir="/tmp", prefix="bees-transactions-"))
    path = root / "selected.json"
    config.set_config_path(str(path))
    try:
        yield path
    finally:
        config.set_test_config_override(None)
        config.set_config_path(None)
        shutil.rmtree(root)


def _put(key, value):
    def mutate(data):
        data[key] = value
        return {"status": "success", "key": key}

    return mutate


def test_mutations_preserve_other_fields_and_strip_stamp(config_path):
    first = config.update_global_config(_put("first", 1))
    second = config.update_global_config(_put("second", 2))
    raw = json.loads(config_path.read_text())
    assert first.revision == 1
    assert second.revision == 2
    assert tx.valid_revision(raw) == 2
    assert config.load_global_config() == {
        "schema_version": config.GLOBAL_SCHEMA_VERSION, "scopes": {}, "first": 1, "second": 2,
    }
    assert tx.STAMP not in second.config
    assert (tx.revision_dir(config_path) / "2").read_bytes() == config_path.read_bytes()


def test_missing_read_and_noop_create_no_files(config_path, monkeypatch):
    def unexpected_publication(*args, **kwargs):
        pytest.fail("revision-zero no-op attempted publication")

    monkeypatch.setattr(tx, "publish_head", unexpected_publication)
    assert config.load_global_config()["scopes"] == {}
    result = config.update_global_config(lambda data: "unchanged")
    assert result.value == "unchanged"
    assert result.revision is None
    assert not config_path.exists()
    assert not tx.revision_dir(config_path).exists()


def test_callback_failure_never_commits(config_path):
    config.update_global_config(_put("original", True))
    original = config_path.read_bytes()

    def fail(data):
        data["partial"] = True
        raise ValueError("validation failed")

    with pytest.raises(ValueError, match="validation failed"):
        config.update_global_config(fail)
    assert config_path.read_bytes() == original
    assert not (tx.revision_dir(config_path) / "2").exists()


@pytest.mark.parametrize("operation", ["read", "update"])
def test_unreadable_claim_is_a_structured_load_failure(config_path, monkeypatch, operation):
    directory = tx.revision_dir(config_path)
    directory.mkdir()
    (directory / "1").write_text(json.dumps(tx.stamped({"scopes": {}}, 1, None)))

    def unreadable(path):
        raise PermissionError("claim denied")

    monkeypatch.setattr(Path, "read_bytes", unreadable)
    with pytest.raises(config.ConfigLoadError, match="claim denied"):
        if operation == "read":
            config.load_global_config()
        else:
            config.update_global_config(_put("mine", 1))
    assert not (directory / "2").exists()


def test_eexist_retries_mutation_on_fresh_head(config_path, monkeypatch):
    attempts = []

    def race(name, path, revision=None):
        if name == "before_link":
            monkeypatch.setattr(tx, "transaction_step", lambda *args: None)
            config.update_global_config(_put("other", True))

    def mutate(data):
        attempts.append(deepcopy(data))
        data["mine"] = True

    monkeypatch.setattr(tx, "transaction_step", race)
    monkeypatch.setattr(tx, "retry_delay", lambda attempt: None)
    result = config.update_global_config(mutate)
    assert len(attempts) == 2
    assert "other" not in attempts[0]
    assert attempts[1]["other"] is True
    assert result.revision == 2
    assert config.load_global_config()["mine"] is True
    assert config.load_global_config()["other"] is True


@pytest.mark.parametrize(
    "step,error_number",
    [
        pytest.param("mkdir", errno.EACCES, id="mkdir-permission-denied"),
        pytest.param("mkstemp", errno.EROFS, id="tempfile-read-only-filesystem"),
        pytest.param("write", errno.ENOSPC, id="temp-write-disk-full"),
        pytest.param("fsync", errno.EIO, id="temp-fsync-io-error"),
        pytest.param("link", errno.EACCES, id="link-permission-denied"),
        pytest.param("link", errno.EROFS, id="link-read-only-filesystem"),
        pytest.param("link", None, id="link-without-errno"),
    ],
)
def test_precommit_os_errors_are_config_errors(config_path, monkeypatch, step, error_number):
    """Each precommit I/O failure names the selected config and leaves no claim or tempfile."""
    config_path.write_text(json.dumps({"schema_version": config.GLOBAL_SCHEMA_VERSION, "scopes": {}}))
    directory = tx.revision_dir(config_path)
    if step != "mkdir":
        directory.mkdir()
    head = tx.discover_head(config_path, {})
    before = tree_snapshot(config_path.parent)
    failure = OSError(error_number, os.strerror(error_number)) if error_number is not None else OSError("Disk full")

    def fail(*args, **kwargs):
        if step == "write":
            args[1].write('{"partial":')
        raise failure

    target, attribute = {
        "mkdir": (Path, "mkdir"),
        "mkstemp": (tx.tempfile, "mkstemp"),
        "write": (tx.json, "dump"),
        "fsync": (tx.os, "fsync"),
        "link": (tx.os, "link"),
    }[step]
    with monkeypatch.context() as patch:
        patch.setattr(target, attribute, fail)
        with pytest.raises(config.CONFIG_ERRORS) as error:
            tx.commit(config_path, head, {**head.data, "mine": True})
    assert tree_snapshot(config_path.parent) == before
    assert isinstance(error.value, OSError)
    assert config.config_load_error_result(error.value) == {
        "status": "error", "error_type": "config_error", "path": str(config_path),
        "message": f"Cannot write {config_path}: {failure}",
    }


@pytest.mark.parametrize("error_number", [errno.EPERM, errno.ENOTSUP, errno.ENOSYS, errno.EXDEV])
def test_unsupported_hard_links_fail_before_commit(config_path, monkeypatch, error_number):
    def unsupported(*args):
        raise OSError(error_number, "unsupported")

    monkeypatch.setattr(tx.os, "link", unsupported)
    with pytest.raises(config.ConfigHardLinkError) as error:
        config.update_global_config(_put("mine", 1))
    assert error.value.path == str(config_path)
    assert config.config_load_error_result(error.value)["error_type"] == "config_hard_links_unsupported"
    assert not config_path.exists()
    assert not list(tx.revision_dir(config_path).iterdir())


def test_conflict_exhaustion_is_precommit(config_path, monkeypatch):
    def occupied(*args):
        raise FileExistsError()

    monkeypatch.setattr(tx.os, "link", occupied)
    monkeypatch.setattr(tx, "MAX_ATTEMPTS", 3)
    monkeypatch.setattr(tx, "retry_delay", lambda attempt: None)
    with pytest.raises(config.ConfigConflictError) as error:
        config.update_global_config(_put("mine", 1))
    assert config.config_load_error_result(error.value) == {
        "status": "error", "error_type": "config_conflict", "path": str(config_path),
        "message": str(error.value),
    }
    assert not config_path.exists()
    assert not list(tx.revision_dir(config_path).iterdir())


def test_publication_failure_returns_warning_and_logical_read(config_path, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(tx.os, "replace", lambda *args: (_ for _ in ()).throw(OSError("publish failed")))
        result = config.update_global_config(_put("mine", 1))
    assert result.revision == 1
    assert result.response()["status"] == "success"
    assert "legacy writes are unsafe" in result.response()["warnings"][0]
    assert not config_path.exists()
    claim = json.loads((tx.revision_dir(config_path) / "1").read_text())
    assert claim["mine"] == 1 and tx.valid_revision(claim) == 1
    assert config.load_global_config()["mine"] == 1
    assert tx.valid_revision(json.loads(config_path.read_text())) == 1


@pytest.mark.parametrize("publication_fails", [False, True])
def test_noop_resolver_recovers_publication_without_new_claim(config_path, monkeypatch, publication_fails):
    from src.mcp_resolver_ops import _set_resolver

    script = config_path.parent / "resolver.py"
    script.write_text("# Inert resolver fixture\n")

    def fail_publication(*args):
        raise OSError("publication unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(tx.os, "replace", fail_publication)
        first = _set_resolver("custom", path=str(script))
    assert first["status"] == "success" and first["warnings"]
    assert not config_path.exists()
    link_steps = []
    monkeypatch.setattr(tx, "transaction_step", lambda name, *args: link_steps.append(name) if "link" in name else None)
    with monkeypatch.context() as patch:
        if publication_fails:
            patch.setattr(tx.os, "replace", fail_publication)
        repeated = _set_resolver("custom", path=str(script))
    assert repeated["status"] == "success"
    assert sorted(p.name for p in tx.revision_dir(config_path).iterdir()) == ["1"]
    assert not link_steps
    if publication_fails:
        assert "publication unavailable" in repeated["warnings"][0]
        assert not config_path.exists()
    else:
        assert "warnings" not in repeated
        assert tx.valid_revision(json.loads(config_path.read_text())) == 1


def test_noop_foreign_write_is_not_replaced_by_older_claim(config_path, monkeypatch):
    config.update_global_config(_put("old", True))
    foreign = json.dumps({"scopes": {}, "foreign": True})
    config_path.write_text(foreign)

    def unexpected_publication(*args, **kwargs):
        pytest.fail("foreign no-op attempted publication")

    monkeypatch.setattr(tx, "publish_head", unexpected_publication)
    result = config.update_global_config(lambda data: None)
    assert result.revision is None and result.warning is None
    assert config_path.read_text() == foreign
    assert not (tx.revision_dir(config_path) / "2").exists()


def test_delayed_publisher_repairs_newer_head(config_path, monkeypatch):
    def interleave(name, path, revision=None):
        if name == "before_publish" and revision == 1:
            monkeypatch.setattr(tx, "transaction_step", lambda *args: None)
            successor = config.update_global_config(_put("second", 2))
            assert successor.warning is None

    monkeypatch.setattr(tx, "transaction_step", interleave)
    result = config.update_global_config(_put("first", 1))
    assert result.warning is None
    raw = json.loads(config_path.read_text())
    assert tx.valid_revision(raw) == 2
    assert (raw["first"], raw["second"]) == (1, 2)
    # Discovery does not help publication: check convergence before a loader
    # could repair the old publisher's materialized view.
    head = tx.discover_head(config_path, {})
    assert head.revision == tx.valid_revision(raw)
    assert raw == json.loads((tx.revision_dir(config_path) / str(head.revision)).read_bytes())


def test_same_key_follows_commit_order_when_publication_order_differs(config_path, monkeypatch):
    events = []

    def interleave(name, path, revision=None):
        if name == "before_publish" and revision == 1:
            monkeypatch.setattr(tx, "transaction_step", lambda *args: None)
            writer_a = config.update_global_config(_put("shared", "A"))
            events.append(("A", writer_a.revision, tx.valid_revision(json.loads(path.read_text()))))

    monkeypatch.setattr(tx, "transaction_step", interleave)
    writer_b = config.update_global_config(_put("shared", "B"))
    events.append(("B", writer_b.revision, tx.valid_revision(json.loads(config_path.read_text()))))
    # B committed first, A published first. The later irrevocable commit wins.
    assert events == [("A", 2, 2), ("B", 1, 2)]
    assert json.loads(config_path.read_text())["shared"] == "A"


def test_publication_round_limit_warns_without_retracting_commit(config_path, monkeypatch):
    config.update_global_config(_put("first", 1))
    old_publication = config_path.read_bytes()
    publications = []

    def regress(name, path, revision=None):
        if name == "after_publish":
            publications.append(revision)
            path.write_bytes(old_publication)

    with monkeypatch.context() as patch:
        patch.setattr(tx, "transaction_step", regress)
        result = config.update_global_config(_put("second", 2))
    assert result.revision == 2
    assert "retry budget" in result.warning
    assert len(publications) == tx.PUBLICATION_ROUNDS
    assert tx.valid_revision(json.loads(config_path.read_text())) == 1
    assert config.load_global_config()["second"] == 2


@pytest.mark.parametrize("invalid_stamp", [None, {}, {"n": True}, {"n": -1}, {"n": "1"}])
def test_invalid_stamp_is_foreign(config_path, invalid_stamp):
    raw = {"scopes": {}, "mine": 1, tx.STAMP: invalid_stamp}
    config_path.write_text(json.dumps(raw))
    head = tx.discover_head(config_path, {})
    assert head.foreign
    assert tx.STAMP not in head.data
    assert head.last_adopted["sha256"]


def test_changed_payload_with_preserved_stamp_is_foreign(config_path):
    raw = tx.stamped({"scopes": {}, "mine": 1}, 7, None)
    assert tx.valid_revision(raw) == 7
    raw["mine"] = 2
    assert tx.valid_revision(raw) is None
    config_path.write_text(json.dumps(raw))
    assert tx.discover_head(config_path, {}).foreign


def test_unpublished_foreign_adoption_is_inherited(config_path, monkeypatch):
    config_path.write_text(json.dumps({"scopes": {}, "foreign": True}))
    original = config_path.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(tx.os, "replace", lambda *args: (_ for _ in ()).throw(OSError("publish failed")))
        first = config.update_global_config(_put("first", 1))
        second = config.update_global_config(_put("second", 2))
    assert first.warning and second.warning
    assert config_path.read_bytes() == original
    one = json.loads((tx.revision_dir(config_path) / "1").read_text())
    two = json.loads((tx.revision_dir(config_path) / "2").read_text())
    assert one[tx.STAMP]["last_adopted"] == two[tx.STAMP]["last_adopted"]
    assert not tx.discover_head(config_path, {}).foreign
    loaded = config.load_global_config()
    assert (loaded["foreign"], loaded["first"], loaded["second"]) == (True, 1, 2)


def test_stamp_removal_adopts_restore_as_later_full_write(config_path):
    config.update_global_config(_put("first", 1))
    backup = json.loads(config_path.read_text())
    config.update_global_config(_put("second", 2))
    del backup[tx.STAMP]
    config_path.write_text(json.dumps(backup))
    result = config.update_global_config(_put("restored", True))
    assert result.revision == 3
    assert "first" in result.config
    assert "second" not in result.config


def test_old_claim_names_survive_tombstoning(config_path):
    for number in range(tx.RETAIN_PAYLOADS + 3):
        config.update_global_config(_put("counter", number))
    directory = tx.revision_dir(config_path)
    assert len(list(directory.iterdir())) == tx.RETAIN_PAYLOADS + 3
    assert json.loads((directory / "1").read_text()) == {"tombstone": True}
    assert config.load_global_config()["counter"] == tx.RETAIN_PAYLOADS + 2


def test_cached_read_checks_unpublished_successor(config_path, monkeypatch):
    config.update_global_config(_put("first", 1))
    old = time.time_ns() - 10_000_000_000
    os.utime(config_path, ns=(old, old))
    config.load_global_config()
    # Commit directly, emulating a different process without local invalidation.
    head = tx.discover_head(config_path, {})
    assert tx.commit(config_path, head, {**head.data, "second": 2})
    assert config.load_global_config()["second"] == 2


def test_cached_read_retries_failed_publication_on_next_read(config_path, monkeypatch):
    config.update_global_config(_put("first", 1))
    old = time.time_ns() - 10_000_000_000
    os.utime(config_path, ns=(old, old))
    config.load_global_config()
    head = tx.discover_head(config_path, {})
    assert tx.commit(config_path, head, {**head.data, "second": 2})

    def fail_publication(*args):
        raise OSError("publication unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(tx.os, "replace", fail_publication)
        assert config.load_global_config()["second"] == 2
    assert tx.valid_revision(json.loads(config_path.read_text())) == 1
    assert config.load_global_config()["second"] == 2
    assert tx.valid_revision(json.loads(config_path.read_text())) == 2


def test_cached_read_keeps_one_entry_snapshot_during_invalidation(config_path, monkeypatch):
    config.update_global_config(_put("first", 1))
    old = time.time_ns() - 10_000_000_000
    os.utime(config_path, ns=(old, old))
    expected = config.load_global_config()

    def invalidate(name, path, revision=None):
        if name == "before_probe":
            config._clear_global_config_cache()

    monkeypatch.setattr(tx, "transaction_step", invalidate)
    assert config.load_global_config() == expected


def test_override_mutation_has_no_disk_access_and_failure_is_atomic(config_path, monkeypatch):
    override = {"scopes": {}, "original": True}
    config.set_test_config_override(override)

    def disk_forbidden(*args, **kwargs):
        pytest.fail("override touched disk")

    def fail(data):
        data["partial"] = True
        raise ValueError("rejected")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", disk_forbidden)
        patch.setattr(Path, "mkdir", disk_forbidden)
        patch.setattr(tx.os, "link", disk_forbidden)
        assert config.load_global_config() is override
        with pytest.raises(ValueError, match="rejected"):
            config.update_global_config(fail)
        assert override == {"scopes": {}, "original": True}
        result = config.update_global_config(_put("mine", 1))
        assert result.revision is None
        assert config.load_global_config()["mine"] == 1
        assert config.update_global_config(lambda data: None).warning is None
    assert not config_path.exists()


def test_switching_selected_path_clears_revision_cache(config_path):
    config.update_global_config(_put("first", 1))
    backdate(config_path)
    first = config.load_global_config()
    assert first["first"] == 1 and "second" not in first
    assert config.load_global_config() is first
    other = config_path.with_name("other.json")
    config.set_config_path(str(other))
    config.update_global_config(_put("second", 2))
    backdate(other)
    second = config.load_global_config()
    assert second["second"] == 2 and "first" not in second
    assert config.load_global_config() is second
    assert (tx.revision_dir(other) / "1").exists()
    config.set_config_path(str(config_path))
    restored = config.load_global_config()
    assert restored["first"] == 1 and "second" not in restored
    assert config.load_global_config() is restored
    assert (tx.revision_dir(config_path) / "1").exists()


@pytest.mark.parametrize("error_kind", ["load", "conflict", "hard_link"])
@pytest.mark.parametrize("transport", ["cli", "mcp_sync", "mcp_async"])
async def test_domain_errors_keep_structured_type(config_path, monkeypatch, capsys, error_kind, transport):
    from src import cli, mcp_server

    errors = {
        "load": config.ConfigLoadError(config_path, "unreadable"),
        "conflict": config.ConfigConflictError(config_path),
        "hard_link": config.ConfigHardLinkError(config_path),
    }
    error = errors[error_kind]

    def fail(*args):
        raise error

    async def fail_async():
        raise error

    if transport == "cli":
        monkeypatch.setattr(cli, "handle_set_resolver", fail)
        monkeypatch.setattr("sys.argv", ["bees", "set-resolver", "--name", "custom", "--unset",
                                        "--config", str(config_path)])
        with pytest.raises(SystemExit) as exit_error:
            cli.main()
        assert exit_error.value.code == 1
        captured = capsys.readouterr()
        assert not captured.err
        result = json.loads(captured.out)
    elif transport == "mcp_sync":
        result = mcp_server._config_errors_as_result(fail)()
    else:
        result = await mcp_server._config_errors_as_result(fail_async)()
    assert result == config.config_load_error_result(error)


@pytest.mark.parametrize("failure", ["precommit", "publication"])
async def test_rename_rolls_folder_back_only_before_commit(config_path, monkeypatch, failure):
    from src.mcp_hive_ops import _rename_hive, colonize_hive_core

    root = config_path.parent
    old_path, new_path = root / "source", root / "renamed"
    created = await colonize_hive_core("Source", str(old_path), repo_root=root)
    assert created["status"] == "success"
    before = tree_snapshot(root)
    original_replace = tx.os.replace

    def fail_link(*args):
        raise OSError("cannot commit")

    def fail_publication(source, destination):
        if Path(destination) == config_path:
            raise OSError("cannot publish")
        return original_replace(source, destination)

    with monkeypatch.context() as patch:
        if failure == "precommit":
            patch.setattr(tx.os, "link", fail_link)
        else:
            patch.setattr(tx.os, "replace", fail_publication)
        result = await _rename_hive("Source", "Renamed", resolved_root=root)
    if failure == "precommit":
        assert tree_snapshot(root) == before
        assert result == {
            "status": "error", "error_type": "config_error", "path": str(config_path),
            "message": f"Cannot write {config_path}: cannot commit",
        }
        assert old_path.exists() and not new_path.exists()
        assert "source" in config.load_global_config()["scopes"][str(root)]["hives"]
    else:
        assert result["status"] == "success"
        assert result["warnings"]
        assert new_path.exists() and not old_path.exists()
        assert "renamed" in config.load_global_config()["scopes"][str(root)]["hives"]


@pytest.mark.parametrize("rename_folder", [False, True])
async def test_rename_retry_uses_committed_path_after_reregistration(config_path, monkeypatch, rename_folder):
    from src.mcp_hive_ops import _abandon_hive, _rename_hive, colonize_hive_core

    root = config_path.parent
    original_path, replacement_path = root / "original", root / "replacement"
    created = await colonize_hive_core("Old", str(original_path), repo_root=root)
    assert created["status"] == "success"
    original_marker = (original_path / ".hive/identity.json").read_bytes()
    intervened = False

    async def reregister():
        abandoned = await _abandon_hive("Old", resolved_root=root)
        registered = await colonize_hive_core("Old", str(replacement_path), repo_root=root)
        assert abandoned["status"] == registered["status"] == "success"

    def before_first_link(name, path, revision=None):
        nonlocal intervened
        if name == "before_link" and not intervened:
            intervened = True
            with ThreadPoolExecutor(max_workers=1) as executor:
                executor.submit(asyncio.run, reregister()).result(timeout=5)

    monkeypatch.setattr(tx, "transaction_step", before_first_link)
    renamed = await _rename_hive("Old", "New", resolved_root=root, rename_folder=rename_folder)
    assert intervened
    hives = config.load_global_config()["scopes"][str(root)]["hives"]
    assert (original_path / ".hive/identity.json").read_bytes() == original_marker
    replacement_marker = json.loads((replacement_path / ".hive/identity.json").read_text())
    if rename_folder:
        assert renamed["status"] == "error"
        assert renamed["error_type"] == "config_save_error"
        assert not (root / "new").exists()
        assert hives["old"]["path"] == str(replacement_path)
        assert replacement_marker["normalized_name"] == "old"
    else:
        assert renamed["status"] == "success"
        assert renamed["path"] == hives["new"]["path"] == str(replacement_path)
        assert replacement_marker["normalized_name"] == "new"
        assert replacement_marker["display_name"] == "New"


@pytest.mark.parametrize("operation", ["colonize", "unset"])
async def test_resolver_reference_validation_is_fresh_on_retry(config_path, monkeypatch, operation):
    from src.mcp_hive_ops import colonize_hive_core
    from src.mcp_resolver_ops import _set_resolver

    root = config_path.parent
    config.update_global_config(_put("resolvers", {"custom": {"path": "/tmp/resolver.py"}}))

    def interleave(name, path, revision=None):
        if name != "before_link":
            return
        monkeypatch.setattr(tx, "transaction_step", lambda *args: None)

        def other_writer(data):
            if operation == "colonize":
                data["resolvers"].pop("custom")
            else:
                data["scopes"][str(root)] = {"hives": {
                    "bugs": {"path": str(root / "bugs"), "allowed_resolvers": ["custom"]},
                }}

        config.update_global_config(other_writer)

    monkeypatch.setattr(tx, "transaction_step", interleave)
    monkeypatch.setattr(tx, "retry_delay", lambda attempt: None)
    if operation == "colonize":
        result = await colonize_hive_core("Bugs", str(root / "bugs"), repo_root=root,
                                          allowed_resolvers=["custom"])
        assert result["error_type"] == "unknown_resolver"
        assert not config.load_global_config()["scopes"]
    else:
        result = _set_resolver("custom", unset=True)
        assert result["error_type"] == "resolver_in_use"
        assert "custom" in config.load_global_config()["resolvers"]


def test_migration_skips_hop_advanced_by_other_writer(config_path, monkeypatch):
    from src.migrations import runner
    from src.migrations.manifest import ManifestEntry

    config_path.write_text(json.dumps({"schema_version": "1.0", "scopes": {}}))
    calls = []

    def upgrade(fresh):
        calls.append(fresh["schema_version"])
        fresh["converted"] = True

    hop = ManifestEntry(from_version="1.0", to_version="2.0", upgrade_script=upgrade)
    monkeypatch.setattr(runner, "find_pending_hops", lambda version: [hop])

    def interleave(name, path, revision=None):
        if name == "before_link":
            monkeypatch.setattr(tx, "transaction_step", lambda *args: None)
            config.update_global_config(_put("schema_version", "2.0"))

    monkeypatch.setattr(tx, "transaction_step", interleave)
    monkeypatch.setattr(tx, "retry_delay", lambda attempt: None)
    result = runner.run_pending_migrations()
    assert calls == ["1.0"]
    assert result["applied_hops"] == []
    assert result["final_version"] == "2.0"
    assert "converted" not in config.load_global_config()


@pytest.mark.parametrize("operation", ["register", "unset", "colonize_builtin"])
async def test_null_resolver_registry_preserves_existing_behavior(config_path, operation):
    from src.mcp_hive_ops import colonize_hive_core
    from src.mcp_resolver_ops import _set_resolver

    config.update_global_config(_put("resolvers", None))
    if operation == "register":
        script = config_path.parent / "resolver.py"
        script.write_text("# Inert resolver fixture\n")
        result = _set_resolver("custom", path=str(script))
        assert result["status"] == "success"
        assert "custom" in config.load_global_config()["resolvers"]
    elif operation == "unset":
        assert _set_resolver("custom", unset=True)["error_type"] == "not_found"
    else:
        result = await colonize_hive_core("Bugs", str(config_path.parent / "bugs"),
                                          repo_root=config_path.parent, allowed_resolvers=["file-path"])
        assert result["status"] == "success"


def test_production_writers_use_mutations_instead_of_snapshot_saves():
    forbidden = {"save_global_config", "save_bees_config", "save_resolver_registry"}
    violations = []
    for path in (Path(__file__).resolve().parents[1] / "src").rglob("*.py"):
        if path.name == "config.py":
            continue
        tree = ast.parse(path.read_text())
        aliases = {
            alias.asname or alias.name: alias.name
            for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
            for alias in node.names if alias.name in forbidden
        }
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = (aliases.get(node.func.id, node.func.id) if isinstance(node.func, ast.Name)
                    else node.func.attr if isinstance(node.func, ast.Attribute) else None)
            if name in forbidden:
                violations.append(f"{path.name}:{node.lineno}: {name}")
    assert violations == []


@pytest.mark.parametrize("error_class", [config.ConfigConflictError, config.ConfigHardLinkError])
def test_nested_hive_guard_does_not_swallow_config_domain_failures(config_path, monkeypatch, error_class):
    from src.paths import _registered_hive_roots_inside

    def fail():
        raise error_class(config_path)

    monkeypatch.setattr(config, "load_global_config", fail)
    with pytest.raises(error_class):
        _registered_hive_roots_inside(str(config_path.parent))
