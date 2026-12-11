"""Bounded real-filesystem schedules for b.bie's permanent revision protocol.

Enumerate all shuffles of two writers at six first-occurrence boundaries:
read/identity, probe, link, publish, verify, tombstone, plus completion. Repeated
hooks within a phase (including retries) run to the next selected boundary.
This is exhaustive for those seven chunks, not for all instruction schedules.
Threads make thousands of replays affordable; SIGKILL checks use OS processes.
"""

import itertools
import json
import multiprocessing
import os
import shutil
import signal
import tempfile
import threading
import time
from pathlib import Path

import pytest

from src import config
from src import config_transactions as tx


@pytest.fixture
def selected():
    """Select a fresh /tmp config, independently of pytest's temporary root."""
    root = Path(tempfile.mkdtemp(prefix="bees-interleavings-", dir="/tmp"))
    path = root / "config.json"
    config.set_test_config_override(None)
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
    return mutate


def _seed(path, revision=17):
    """A valid chain just before both new writers make claim 1 collectable."""
    directory = tx.revision_dir(path)
    directory.mkdir()
    for n in range(1, revision + 1):
        data = tx.stamped({"schema_version": "4.0", "scopes": {}, "seed": n}, n, None)
        (directory / str(n)).write_text(json.dumps(data))
    path.write_text(json.dumps(data))
    config._clear_global_config_cache()


def _raw(path):
    data = json.loads(path.read_bytes())
    assert data["schema_version"] == "4.0" and isinstance(data["scopes"], dict)
    assert tx.valid_revision(data) is not None, data
    return data


def _converged(path, expected):
    # Inspect the materialized view BEFORE a logical read can repair it.
    raw = _raw(path)
    head = tx.discover_head(path, {})
    assert tx.valid_revision(raw) == head.revision
    assert raw == json.loads((tx.revision_dir(path) / str(head.revision)).read_bytes())
    for key, value in expected.items():
        assert raw.get(key) == value, (key, raw)


class _ScheduleAborted(BaseException):
    pass


class _Scheduler:
    boundaries = {
        "after_read_identity", "after_probe", "before_link", "before_publish",
        "before_verify", "before_tombstone",
    }

    def __init__(self, path, shared):
        self.path = path
        self.shared = shared
        self.condition = threading.Condition()
        self.pending = {"a": None, "b": None}
        self.done = set()
        self.results = {}
        self.errors = []
        self.seen = {"a": set(), "b": set()}
        self.abort = False
        self.threads = [threading.Thread(target=self.writer, name=role, args=(role,)) for role in "ab"]

    def checkpoint(self, role, name):
        with self.condition:
            self.pending[role] = name
            self.condition.notify_all()
            if not self.condition.wait_for(lambda: self.abort or self.pending[role] is None, timeout=10):
                raise _ScheduleAborted("scheduler failed to release " + role + ":" + name)
            if self.abort:
                raise _ScheduleAborted()

    def hook(self, name, path, revision=None):
        role = threading.current_thread().name
        if role not in self.seen:
            return
        assert path == self.path
        if name in self.boundaries and name not in self.seen[role]:
            self.seen[role].add(name)
            self.checkpoint(role, name)

    def writer(self, role):
        try:
            self.checkpoint(role, "start")
            self.results[role] = config.update_global_config(_put("shared" if self.shared else role, role))
        except _ScheduleAborted:
            pass
        except BaseException as exc:
            self.errors.append(exc)
        finally:
            with self.condition:
                self.done.add(role)
                self.condition.notify_all()

    def run(self, word):
        for thread in self.threads:
            thread.start()
        try:
            with self.condition:
                assert self.condition.wait_for(lambda: all(self.pending.values()), timeout=10)
            for role in word:
                with self.condition:
                    if role in self.done:
                        continue
                    self.pending[role] = None
                    self.condition.notify_all()
                    assert self.condition.wait_for(
                        lambda role=role: role in self.done or self.pending[role] is not None, timeout=10,
                    ), (word, role, self.pending)
                # Both writers are parked: sample every atomic chunk's visible JSON.
                _raw(self.path)
            assert self.done == {"a", "b"}, (word, self.pending)
            assert not self.errors, (word, self.errors)
            assert {result.revision for result in self.results.values()} == {18, 19}, word
            assert all(result.warning is None for result in self.results.values()), (word, self.results)
            later = max(self.results, key=lambda role: self.results[role].revision)
            expected = {"shared": later} if self.shared else {"a": "a", "b": "b"}
            _converged(self.path, {"seed": 17, **expected})
        finally:
            with self.condition:
                self.abort = True
                self.condition.notify_all()
            for thread in self.threads:
                thread.join(timeout=10)
                assert not thread.is_alive()


@pytest.mark.parametrize("shared", [False, True], ids=["disjoint", "same-key"])
def test_all_two_writer_phase_interleavings(selected, monkeypatch, shared):
    # C(14,7) = 3,432 shuffles per mutation kind. A writer can finish early
    # when another writer has already performed its publication/tombstoning.
    monkeypatch.setattr(tx, "retry_delay", lambda attempt: None)
    seen = set()
    for positions in itertools.combinations(range(14), 7):
        word = "".join("a" if index in positions else "b" for index in range(14))
        _seed(selected)
        schedule = _Scheduler(selected, shared)
        monkeypatch.setattr(tx, "transaction_step", schedule.hook)
        try:
            schedule.run(word)
        except Exception as exc:
            raise AssertionError(f"writer schedule {word}: {exc}") from exc
        seen.update(set.union(*schedule.seen.values()))
        shutil.rmtree(tx.revision_dir(selected))
    assert seen == _Scheduler.boundaries


class _Paused:
    def __init__(self, monkeypatch, action, boundary, occurrence=1):
        self.reached = threading.Event()
        self.release = threading.Event()
        self.errors = []
        self.result = None
        self.calls = 0

        def hook(name, path, revision=None):
            if threading.current_thread() is self.thread and name == boundary:
                self.calls += 1
                if self.calls == occurrence:
                    self.reached.set()
                    if not self.release.wait(10):
                        raise _ScheduleAborted("paused writer was not released")

        def run():
            try:
                self.result = action()
            except BaseException as exc:
                self.errors.append(exc)

        self.thread = threading.Thread(target=run)
        monkeypatch.setattr(tx, "transaction_step", hook)

    def __enter__(self):
        self.thread.start()
        if not self.reached.wait(10):
            self.release.set()
            self.thread.join(timeout=10)
            pytest.fail(f"writer did not reach pause: {self.errors}")
        return self

    def __exit__(self, *args):
        self.release.set()
        self.thread.join(timeout=10)
        assert not self.thread.is_alive()
        assert not self.errors, self.errors


def test_consumed_commit_is_not_retracted_or_revalidated(selected, monkeypatch):
    _seed(selected, 1)
    calls = []

    def add_query(data):
        calls.append(1)
        queries = data.setdefault("queries", {})
        assert "qa" not in queries, "a consumed commit was retried"
        queries["qa"] = {"stages": [["type=bee"]]}

    with _Paused(monkeypatch, lambda: config.update_global_config(add_query), "after_link") as writer:
        successor = config.update_global_config(_put("other", True))
        assert successor.revision == 3
        assert "qa" in successor.config["queries"]
    assert calls == [1]
    assert writer.result.revision == 2 and writer.result.warning is None
    _converged(selected, {"other": True, "queries": {"qa": {"stages": [["type=bee"]]}}})


@pytest.mark.parametrize("mode", ["identity-changed", "inherited-adoption", "adopted-again"])
def test_delayed_foreign_bootstrap_cannot_erase_commits(selected, monkeypatch, mode):
    selected.write_text(json.dumps({"schema_version": "4.0", "scopes": {}, "foreign": True}))
    original_replace = tx.os.replace

    def replace(source, destination):
        if mode == "inherited-adoption" and Path(destination) == selected:
            raise OSError("publication held during foreign adoption")
        return original_replace(source, destination)

    with _Paused(monkeypatch, lambda: config.update_global_config(_put("delayed", True)), "after_read_identity"):
        with monkeypatch.context() as patch:
            patch.setattr(tx.os, "replace", replace)
            for n in range(18):
                result = config.update_global_config(_put("survivor", n))
                assert bool(result.warning) == (mode == "inherited-adoption")
        assert json.loads((tx.revision_dir(selected) / "1").read_text()) == {"tombstone": True}
        if mode == "adopted-again":
            foreign = _raw(selected)
            del foreign[tx.STAMP]
            foreign["external"] = True
            selected.write_text(json.dumps(foreign))
            config.update_global_config(_put("adopter", True))
    expected = {"foreign": True, "survivor": 17, "delayed": True}
    if mode == "adopted-again":
        expected.update(external=True, adopter=True)
    _converged(selected, expected)


@pytest.mark.parametrize("operation,occurrence", [("read", 1), ("publish", 2)])
def test_selected_claim_tombstoned_before_open_is_followed(selected, monkeypatch, operation, occurrence):
    _seed(selected, 1)
    # Claim 1 is pending, so both reader discovery and publisher reopening use it.
    selected.write_text(json.dumps(tx.stamped({"schema_version": "4.0", "scopes": {}}, 0, None)))
    action = config.load_global_config if operation == "read" else lambda: tx.publish_head(selected, {}, 1)
    with _Paused(monkeypatch, action, "before_claim_read", occurrence) as delayed:
        for n in range(18):
            config.update_global_config(_put("survivor", n))
        assert json.loads((tx.revision_dir(selected) / "1").read_text()) == {"tombstone": True}
    if operation == "read":
        assert delayed.result["survivor"] == 17
    else:
        assert delayed.result is None
    _converged(selected, {"seed": 1, "survivor": 17})


@pytest.mark.parametrize("boundary", [
    "after_link", "after_publish", "before_verify", "after_verify", "before_tombstone", "after_tombstone",
])
def test_postcommit_hook_errors_keep_irrevocable_success(selected, monkeypatch, boundary):
    _seed(selected)
    hit = []

    def fail(name, path, revision=None):
        if name == boundary:
            hit.append(revision)
            raise OSError("injected postcommit " + boundary)

    with monkeypatch.context() as patch:
        patch.setattr(tx, "transaction_step", fail)
        result = config.update_global_config(_put("committed", True))
    assert hit and result.revision == 18
    assert bool(result.warning) == ("tombstone" not in boundary)
    assert json.loads((tx.revision_dir(selected) / "18").read_bytes())["committed"] is True
    config._clear_global_config_cache()
    assert config.load_global_config()["committed"] is True
    _converged(selected, {"committed": True})


def _child(path, channel, action):
    # fork retains the isolated pytest HOME, but never its selected-path cache.
    config.set_test_config_override(None)
    config.set_config_path(str(path))
    if action == "write":
        def hook(name, selected_path, revision=None):
            channel.send((name, revision))
            assert channel.recv() == "go"
        tx.transaction_step = hook
        result = config.update_global_config(_put("killed", True))
        channel.send(("done", result.revision))
    else:
        tx.transaction_step = lambda *args: None
        channel.send(config.load_global_config())
    channel.close()


def _process(path, action):
    context = multiprocessing.get_context("fork")
    parent, child = context.Pipe()
    process = context.Process(target=_child, args=(path, child, action))
    process.start()
    child.close()
    return process, parent


def _receive(channel):
    assert channel.poll(10), "child failed to reach its next boundary"
    return channel.recv()


def _stop(process, channel):
    if process.is_alive():
        process.kill()
    process.join(timeout=5)
    channel.close()
    assert not process.is_alive()


def _fresh_read(path):
    process, channel = _process(path, "read")
    try:
        value = _receive(channel)
        process.join(timeout=5)
        assert process.exitcode == 0
        return value
    finally:
        _stop(process, channel)


def _stress_writer(path, channel, barrier, observed_commit, role, count):
    config.set_test_config_override(None)
    config.set_config_path(str(path))
    try:
        barrier.wait(timeout=10)
        receipts = []
        for index in range(count):
            key = f"worker_{role}_{index}"

            def mutate(data, key=key, index=index):
                data[key] = index
                return {"status": "success", "key": key}

            result = config.update_global_config(mutate)
            receipts.append((key, index, result.revision, result.response()))
            if index == 0:
                assert observed_commit.wait(10), "reader did not sample an in-flight commit"
        channel.send(receipts)
    except BaseException as exc:
        channel.send({"error": repr(exc)})
        raise
    finally:
        channel.close()


def _stress_reader(path, channel, barrier, observed_commit, stop):
    try:
        samples = 1
        revisions = {tx.valid_revision(_raw(path))}
        barrier.wait(timeout=10)
        while not stop.is_set():
            revision = tx.valid_revision(_raw(path))
            revisions.add(revision)
            samples += 1
            if revision > 1:
                observed_commit.set()
        channel.send({"samples": samples, "revisions": sorted(revisions)})
    except BaseException as exc:
        channel.send({"error": repr(exc)})
        raise
    finally:
        channel.close()


def test_bounded_multi_process_stress_preserves_all_successful_changes(selected):
    config.update_global_config(_put("seed", True))
    context = multiprocessing.get_context("fork")
    writers, mutations = 4, 12
    barrier = context.Barrier(writers + 2)  # writers, raw reader, parent
    observed_commit, stop = context.Event(), context.Event()
    children = []
    deadline = time.monotonic() + 30
    try:
        for role in range(writers + 1):
            parent, child = context.Pipe(duplex=False)
            target = _stress_reader if role == writers else _stress_writer
            args = (selected, child, barrier, observed_commit)
            process = context.Process(
                target=target, args=(*args, stop) if role == writers else (*args, role, mutations),
            )
            process.start()
            child.close()
            children.append((process, parent))
        barrier.wait(timeout=10)
        receipts = []
        for process, channel in children[:writers]:
            assert channel.poll(max(0, deadline - time.monotonic())), "stress writer exceeded deadline"
            result = channel.recv()
            assert isinstance(result, list) and len(result) == mutations, result
            receipts.extend(result)
            process.join(timeout=max(0, deadline - time.monotonic()))
            assert process.exitcode == 0
        stop.set()
        reader, channel = children[-1]
        assert channel.poll(max(0, deadline - time.monotonic())), "stress reader exceeded deadline"
        reading = channel.recv()
        reader.join(timeout=max(0, deadline - time.monotonic()))
        assert reader.exitcode == 0 and "error" not in reading, reading
        assert reading["samples"] > 1 and any(revision > 1 for revision in reading["revisions"])
    finally:
        stop.set()
        for process, channel in children:
            _stop(process, channel)

    expected = {f"worker_{role}_{index}": index for role in range(writers) for index in range(mutations)}
    assert len(receipts) == len(expected)
    assert {key: value for key, value, _, _ in receipts} == expected
    assert {revision for _, _, revision, _ in receipts} == set(range(2, len(expected) + 2))
    for key, _, _, response in receipts:
        assert response["status"] == "success" and response["key"] == key, response
    # A fresh reader also helps any publication left with a committed warning.
    assert _fresh_read(selected) == {"schema_version": "4.0", "scopes": {}, "seed": True, **expected}
    _converged(selected, {"seed": True, **expected})


@pytest.mark.parametrize("bootstrap", [False, True], ids=["stamped", "foreign"])
def test_sigkill_at_every_observed_hook_boundary(selected, bootstrap):
    def seed():
        if bootstrap:
            selected.write_text(json.dumps({"schema_version": "4.0", "scopes": {}, "seed": 17}))
            config._clear_global_config_cache()
        else:
            _seed(selected)

    seed()
    trace = []
    process, channel = _process(selected, "write")
    try:
        while True:
            step = _receive(channel)
            if step[0] == "done":
                break
            trace.append(step)
            channel.send("go")
        process.join(timeout=5)
        assert process.exitcode == 0
    finally:
        _stop(process, channel)
    required = {"before_link", "after_link", "before_list"} if bootstrap else {
        "before_link", "after_link", "before_tombstone", "after_tombstone",
    }
    assert required <= {n for n, _ in trace}
    link_index = next(index for index, (name, _) in enumerate(trace) if name == "before_link")
    for kill_index, expected_step in enumerate(trace):
        if tx.revision_dir(selected).exists():
            shutil.rmtree(tx.revision_dir(selected))
        seed()
        process, channel = _process(selected, "write")
        try:
            for index in range(kill_index + 1):
                step = _receive(channel)
                assert step == trace[index], (kill_index, expected_step, step)
                if index < kill_index:
                    channel.send("go")
            process.kill()
            process.join(timeout=5)
            assert process.exitcode == -signal.SIGKILL
        finally:
            _stop(process, channel)
        committed = kill_index > link_index
        before = _fresh_read(selected)
        assert before["seed"] == 17
        assert before.get("killed", False) == committed, (kill_index, expected_step)
        other = config.update_global_config(_put("survivor", True))
        assert other.config.get("killed", False) == committed
        after = _fresh_read(selected)
        assert after["seed"] == 17
        assert after["survivor"] is True and after.get("killed", False) == committed
        _converged(selected, {"seed": 17, "survivor": True, **({"killed": True} if committed else {})})


def test_killed_regressing_publisher_after_retention_with_warm_cache(selected):
    _seed(selected, 1)
    process, channel = _process(selected, "write")
    try:
        while True:
            name, revision = _receive(channel)
            if name == "before_publish":
                break
            channel.send("go")
        assert revision == 2
        # A reader's trusted cache is independent of the other OS writer.
        old = time.time_ns() - 10_000_000_000
        os.utime(selected, ns=(old, old))
        config.load_global_config()
        for n in range(20):
            config.update_global_config(_put("survivor", n))
        os.utime(selected, ns=(old, old))
        assert config.load_global_config()["survivor"] == 19
        assert config._GLOBAL_CONFIG_CACHE is not None
        assert json.loads((tx.revision_dir(selected) / "2").read_bytes()) == {"tombstone": True}
        channel.send("go")
        assert _receive(channel) == ("after_publish", 2)
        process.kill()
        process.join(timeout=5)
        assert process.exitcode == -signal.SIGKILL
        assert tx.valid_revision(_raw(selected)) == 2
        assert config.load_global_config()["survivor"] == 19
        assert _fresh_read(selected)["survivor"] == 19
        _converged(selected, {"survivor": 19, "killed": True})
    finally:
        _stop(process, channel)
