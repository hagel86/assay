"""``collect_source`` with a run's test containers beside one another, end to end.

A pull's runs of C go beside its runs of B when the run's budget of containers
(``concurrency.containers``) has one to spare. Over a real repository and a real catalog:
the pull comes out as it does one container at a time — record, decisions and watermark —
the lease is renewed before every container on the thread that owns the catalog, and when
the lease is lost with a run of C still going, the run stops and no container is left.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import fields
from datetime import timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from conftest import GitRepo
from test_collect_cli import fake_providers, source_entry, write_config
from test_collect_pipeline import (
    IMAGE,
    Clock,
    History,
    decision_of,
    good,
    make_effective,
    never_fails,
    record_of,
    three_kinds,
)

import assay.collect.registry as registry
from assay.catalog.records import Watermark
from assay.catalog.store import FileCatalog, LeaseStatus
from assay.cli import main
from assay.collect.pipeline import CollectResult, collect_source
from assay.collect.validation import TestRunner
from assay.testing.fake_testrunner import FakeTestRunner

STATE_OF = {"base": "A", "with_tests": "B", "with_fix": "C"}


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def catalog(tmp_path: Path, clock: Clock) -> Iterator[FileCatalog]:
    with FileCatalog(tmp_path / "catalog", clock=clock) as opened:
        yield opened


@pytest.fixture
def history(git_repo: GitRepo) -> History:
    return History(git_repo)


class ByTree(FakeTestRunner):
    """A runner that answers each run by the pull whose tree it is, the tree's state and the
    run's number among its state's — never by the order the calls come in — and keeps a
    line of when each began and ended."""

    def __init__(
        self,
        answers: dict[int, list[tuple[int, str]]],
        gate: Callable[[int, str, int], None] | None = None,
    ) -> None:
        super().__init__([])
        self.answers = answers
        self.gate = gate
        self.timeline: list[tuple[int, str, int, str]] = []
        self.active = 0
        self.most_at_once = 0
        self.stops: list[int] = []  # the threads it was told to stop, in order
        self._stopped: set[int] = set()
        self._going: set[int] = set()
        self._seen: dict[tuple[int, str], int] = {}
        self._lock = threading.Lock()

    def run(
        self, image_digest: str, tree: Path, test_cmd: Sequence[str], timeout: timedelta
    ) -> tuple[int, str]:
        _ = image_digest, test_cmd, timeout
        pull, state = int(tree.parent.name), STATE_OF[tree.name]
        thread = threading.get_ident()
        with self._lock:
            if thread in self._stopped:
                return 137, ""  # told to stop before it began: as a killed container answers
            number = self._seen.get((pull, state), 0) + 1
            self._seen[(pull, state)] = number
            self.timeline.append((pull, state, number, "began"))
            self._going.add(thread)
            self.active += 1
            self.most_at_once = max(self.most_at_once, self.active)
        try:
            if self.gate is not None:
                self.gate(pull, state, number)
            return self.answers[pull][
                0 if state == "A" else (number if state == "B" else 3 + number)
            ]
        finally:
            with self._lock:
                self.timeline.append((pull, state, number, "ended"))
                self.active -= 1
                self._going.discard(thread)

    def renew(self) -> None:
        """The pipeline's runner renews its lease here; nothing is written to say so."""

    def start(
        self,
        image_digest: str,
        tree: Path,
        test_cmd: Sequence[str],
        timeout: timedelta,
        *,
        report_path: str | None = None,
        on_output: Callable[[str], None] | None = None,
    ) -> tuple[int, str]:
        _ = report_path, on_output
        return self.run(image_digest, tree, test_cmd, timeout)

    def stop(self, thread: int) -> None:
        """As the docker runner's: the run going on ``thread`` has ended when this returns,
        and none starts there until the thread is unstopped."""
        with self._lock:
            self.stops.append(thread)
            self._stopped.add(thread)
        deadline = time.monotonic() + 20
        while True:
            with self._lock:
                if thread not in self._going:
                    return
            assert time.monotonic() < deadline, f"the run on thread {thread} did not end"
            time.sleep(0.01)

    def unstop(self, thread: int) -> None:
        with self._lock:
            self._stopped.discard(thread)

    @property
    def stopped_now(self) -> set[int]:
        with self._lock:
            return set(self._stopped)


def answers_of_history() -> dict[int, list[tuple[int, str]]]:
    return {1: good(1), 3: never_fails(3)}


def collect(
    history: History,
    catalog: FileCatalog,
    runner: FakeTestRunner,
    where: Path,
    *,
    containers: int | None = None,
) -> CollectResult:
    where.mkdir(parents=True)
    try:
        return collect_source(
            make_effective(),
            history.source,
            catalog,
            runner,  # type: ignore[arg-type]
            image_digest=IMAGE,
            workdir=where,
            holder="run-1",
            containers=containers,
        )
    except Exception as error:  # what the run raised, in the result's place
        return error  # type: ignore[return-value]


def runs_of(runner: ByTree, pull: int) -> list[tuple[str, int, str]]:
    return [
        (state, number, event)
        for number_pull, state, number, event in runner.timeline
        if number_pull == pull
    ]


def test_a_pull_s_runs_of_c_go_beside_its_runs_of_b_and_it_comes_out_the_same(
    tmp_path: Path, history: History, clock: Clock
) -> None:
    # Every run of B waits until the run of C of its number is going too, so the pull is
    # taken only if the two really run together.
    three_kinds(history)
    waits = {number: threading.Barrier(2, timeout=20) for number in (1, 2, 3)}

    def together(pull: int, state: str, number: int) -> None:
        if pull == 1 and state in "BC":
            waits[number].wait()

    beside = ByTree(answers_of_history(), gate=together)
    one = ByTree(answers_of_history())
    with (
        FileCatalog(tmp_path / "one", clock=clock) as first,
        FileCatalog(tmp_path / "beside", clock=clock) as second,
    ):
        serial = collect(history, first, one, tmp_path / "work-one", containers=1)
        beside_result = collect(history, second, beside, tmp_path / "work-beside", containers=2)

        assert isinstance(beside_result, CollectResult), (beside_result, runs_of(beside, 1))

        assert beside_result.stopped == "done", together
        assert beside_result.records == serial.records
        # Each catalog has a canary of its own, and the statement carries it: in nothing
        # else do the two records differ.
        taken, one_at_a_time = record_of(second, 1), record_of(first, 1)
        assert {
            field.name
            for field in fields(taken)
            if getattr(taken, field.name) != getattr(one_at_a_time, field.name)
        } == {"canary_id", "problem_statement_ref"}
        assert (beside_result.decisions, beside_result.watermark) == (
            serial.decisions,
            serial.watermark,
        )
        assert beside_result.watermark == Watermark(history.landed[3].pull.merged_at, 3)
        assert decision_of(second, 2) == decision_of(first, 2)
        assert decision_of(second, 3) == decision_of(first, 3)
    assert beside.most_at_once == 2 and one.most_at_once == 1
    assert sorted(entry[:2] for entry in runs_of(beside, 1)) == sorted(
        entry[:2] for entry in runs_of(one, 1)
    )


class Noted(ByTree):
    """A runner that also keeps the threads its runs were made on."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.threads: set[int] = set()

    def run(
        self, image_digest: str, tree: Path, test_cmd: Any, timeout: timedelta
    ) -> tuple[int, str]:
        self.threads.add(threading.get_ident())
        return super().run(image_digest, tree, test_cmd, timeout)


def unhurried(pull: int, state: str, number: int) -> None:
    """Each run of B takes a moment: long enough for a run of C set beside it to be begun
    by another thread, where the budget has a container to spare."""
    if state == "B":
        time.sleep(0.05)


ONE_AT_A_TIME = [("A", 1), ("B", 1), ("B", 2), ("B", 3), ("C", 1), ("C", 2), ("C", 3)]


def test_a_run_asked_for_one_test_container_keeps_one_whatever_the_machine_would_give(
    tmp_path: Path, history: History, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Left to the machine, the budget of this run would be eight containers; asked for one,
    # it is one: nothing goes beside, and the validation of before is back — every run made
    # on the thread that validates, in the order it asks for them.
    monkeypatch.setattr(os, "cpu_count", lambda: 16)
    three_kinds(history)
    runner = Noted(answers_of_history(), gate=unhurried)
    with FileCatalog(tmp_path / "catalog", clock=clock) as catalog:
        result = collect(history, catalog, runner, tmp_path / "work", containers=1)

    assert isinstance(result, CollectResult), result
    assert result.stopped == "done", result
    assert runner.threads == {threading.get_ident()}
    assert [entry[:2] for entry in runs_of(runner, 1) if entry[2] == "began"] == ONE_AT_A_TIME


def test_the_command_keeps_the_containers_its_config_writes_whatever_the_machine_would_give(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    monkeypatch.setattr(os, "cpu_count", lambda: 16)  # the default would be eight
    history = History(git_repo)
    three_kinds(history)
    runner = Noted(answers_of_history(), gate=unhurried)
    config = write_config(
        tmp_path, [source_entry("a", "acme/payments-core")], concurrency={"containers": 1}
    )
    fake_providers(monkeypatch, {"a": history.source})
    monkeypatch.setattr(registry, "_RUNNER", lambda: runner)

    assert main(["collect", "--config", str(config)]) == 0

    assert runner.threads == {threading.get_ident()}
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.known_task_ids("a") == tuple(
            f"github:acme/payments-core:{number}" for number in (1, 2, 3)
        )


def test_the_lease_is_renewed_before_every_container_on_the_thread_that_owns_the_catalog(
    tmp_path: Path, history: History, clock: Clock
) -> None:
    # Each run of B waits until the run of C of its number has begun, so every run of C is
    # one the thread beside took: handed back, it starts nothing and renews nothing.
    three_kinds(history)
    threads: list[int] = []
    begun: dict[int, threading.Event] = {number: threading.Event() for number in (1, 2, 3)}

    def c_begun(pull: int, state: str, number: int) -> None:
        if pull == 1 and state == "C":
            begun[number].set()
        elif pull == 1 and state == "B":
            assert begun[number].wait(10)

    class Watched(FileCatalog):
        def acquire_lease(
            self, holder: str, *, ttl: timedelta, wait: timedelta = timedelta(0)
        ) -> LeaseStatus:
            threads.append(threading.get_ident())
            return super().acquire_lease(holder, ttl=ttl, wait=wait)

    beside = ByTree(answers_of_history(), gate=c_begun)
    with Watched(tmp_path / "watched", clock=clock) as watched:
        result = collect(history, watched, beside, tmp_path / "work", containers=2)

    assert isinstance(result, CollectResult), result

    assert result.stopped == "done", result
    # Taken once for the source, renewed before each of its three candidates, and again
    # before each container start on the thread that validates: the smoke run and the three
    # runs of B of each of its two validations. A run of C set beside one of those starts
    # under the same renewal, and one whose answer is only handed back starts nothing.
    assert threads == [threading.get_ident()] * (1 + 3 + 2 * 4)


def test_a_lease_lost_with_a_run_of_c_still_going_stops_the_run_and_leaves_no_container(
    tmp_path: Path, history: History, clock: Clock
) -> None:
    # The lease goes while the first run of B is going beside the first run of C, and C
    # is still going when the next renewal is refused: the run stops, writes nothing for
    # the pull, and returns only once that run of C has ended.
    three_kinds(history)
    lost = threading.Event()
    c_going = threading.Event()

    class Watched(FileCatalog):
        def acquire_lease(
            self, holder: str, *, ttl: timedelta, wait: timedelta = timedelta(0)
        ) -> LeaseStatus:
            if lost.is_set():
                return LeaseStatus.UNAVAILABLE
            return super().acquire_lease(holder, ttl=ttl, wait=wait)

    def gate(pull: int, state: str, number: int) -> None:
        if (pull, state, number) == (1, "C", 1):
            c_going.set()
            time.sleep(0.3)
        elif (pull, state, number) == (1, "B", 1):
            assert c_going.wait(10)
            lost.set()

    beside = ByTree(answers_of_history(), gate=gate)
    work = tmp_path / "work"
    with Watched(tmp_path / "watched", clock=clock) as watched:
        result = collect(history, watched, beside, work, containers=2)

        assert isinstance(result, CollectResult), result

        assert result.stopped == "lease_lost", result
        assert (result.records, result.decisions) == ((), ())
        assert watched.get_record("github:acme/payments-core:1") is None
        assert watched.get_decision("github:acme/payments-core:1") is None
    # The run of C was stopped — the thread beside was told to, and let go again.
    assert runs_of(beside, 1) == [
        ("A", 1, "began"),
        ("A", 1, "ended"),
        ("B", 1, "began"),
        ("C", 1, "began"),
        ("B", 1, "ended"),
        ("C", 1, "ended"),
    ]
    assert len(beside.stops) == 1
    assert beside.stopped_now == set()
    began = sorted(entry[:2] for entry in runs_of(beside, 1) if entry[2] == "began")
    assert began == sorted(entry[:2] for entry in runs_of(beside, 1) if entry[2] == "ended")
    assert [entry.name for entry in work.iterdir()] == []  # the clone went with the rest


def test_a_run_set_beside_is_started_with_what_it_was_asked_for_and_no_renewal() -> None:
    # The pipeline's runner renews the lease before each run it makes itself, on the thread
    # that asks. A run set beside another is started by the thread beside: what the run was
    # asked for — the image, the command, the time box, the report file to read, where its
    # printing goes — is handed on there, and the lease is renewed nowhere, since the thread
    # that asked for the run renewed it.
    from assay.collect.pipeline import _RenewingRunner

    asked: list[tuple[object, ...]] = []
    renewed: list[str] = []

    class Given(FakeTestRunner):
        def run(
            self,
            image_digest: str,
            tree: Path,
            test_cmd: Sequence[str],
            timeout: timedelta,
            *,
            report_path: str | None = None,
            on_output: Callable[[str], None] | None = None,
        ) -> tuple[int, str]:
            asked.append((image_digest, tree, tuple(test_cmd), timeout, report_path, on_output))
            return 0, "the report file's text"

    class Catalog:
        def acquire_lease(self, holder: str, ttl: timedelta) -> LeaseStatus:
            renewed.append(holder)
            return LeaseStatus.ACQUIRED

    def printed(text: str) -> None:
        pass

    runner = _RenewingRunner(
        cast(TestRunner, Given([])),
        cast(FileCatalog, Catalog()),
        "holder-7",
        timedelta(minutes=1),
    )
    run = (IMAGE, Path("/trees/c"), ("pytest",), timedelta(minutes=1))

    started = runner.start(*run, report_path="/tmp/report.json", on_output=printed)
    made = runner.run(*run, report_path="/tmp/report.json", on_output=printed)

    assert (started, made) == ((0, "the report file's text"), (0, "the report file's text"))
    what_it_was_asked = (IMAGE, Path("/trees/c"), ("pytest",), timedelta(minutes=1))
    assert asked == [
        (*what_it_was_asked, "/tmp/report.json", printed),
        (*what_it_was_asked, "/tmp/report.json", printed),
    ]
    assert renewed == ["holder-7"]
