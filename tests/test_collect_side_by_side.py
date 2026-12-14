"""``collect_source`` with a run's test containers beside one another, end to end.

A pull's runs of C go beside its runs of B when the run's budget of containers
(``concurrency.containers``) has one to spare. Over a real repository and a real catalog:
the pull comes out as it does one container at a time — record, decisions and watermark —
the lease is renewed before every container on the thread that owns the catalog, and when
the lease is lost with a run of C still going, the run stops and no container is left.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator, Sequence
from datetime import timedelta
from pathlib import Path

import pytest
from conftest import GitRepo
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

from assay.catalog.records import Watermark
from assay.catalog.store import FileCatalog, LeaseStatus
from assay.collect.pipeline import CollectResult, collect_source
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
        self._seen: dict[tuple[int, str], int] = {}
        self._lock = threading.Lock()

    def run(
        self, image_digest: str, tree: Path, test_cmd: Sequence[str], timeout: timedelta
    ) -> tuple[int, str]:
        _ = image_digest, test_cmd, timeout
        pull, state = int(tree.parent.parent.name), STATE_OF[tree.name]
        with self._lock:
            number = self._seen.get((pull, state), 0) + 1
            self._seen[(pull, state)] = number
            self.timeline.append((pull, state, number, "began"))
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
        if containers is None:
            return collect_source(
                make_effective(),
                history.source,
                catalog,
                runner,  # type: ignore[arg-type]
                image_digest=IMAGE,
                workdir=where,
                holder="run-1",
            )
        from assay.collect.containers import ContainerBudget

        return collect_source(
            make_effective(),
            history.source,
            catalog,
            runner,  # type: ignore[arg-type]
            image_digest=IMAGE,
            workdir=where,
            holder="run-1",
            budget=ContainerBudget(containers),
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
    waits = {
        (state, number): threading.Barrier(2, timeout=20) for state in "BC" for number in (1, 2, 3)
    }

    def together(pull: int, state: str, number: int) -> None:
        if pull == 1 and state in "BC":
            waits[(state, number)].wait()

    beside = ByTree(answers_of_history(), gate=together)
    one = ByTree(answers_of_history())
    with (
        FileCatalog(tmp_path / "one", clock=clock) as first,
        FileCatalog(tmp_path / "beside", clock=clock) as second,
    ):
        serial = collect(history, first, one, tmp_path / "work-one")
        beside_result = collect(history, second, beside, tmp_path / "work-beside", containers=2)

        assert isinstance(beside_result, CollectResult), beside_result

        assert beside_result.stopped == "done", together
        assert (beside_result.records, beside_result.decisions, beside_result.watermark) == (
            serial.records,
            serial.decisions,
            serial.watermark,
        )
        assert beside_result.watermark == Watermark(history.landed[3].pull.merged_at, 3)
        assert record_of(second, 1) == record_of(first, 1)
        assert decision_of(second, 2) == decision_of(first, 2)
        assert decision_of(second, 3) == decision_of(first, 3)
    assert beside.most_at_once == 2 and one.most_at_once == 1
    assert sorted(entry[:2] for entry in runs_of(beside, 1)) == sorted(
        entry[:2] for entry in runs_of(one, 1)
    )


def test_the_lease_is_renewed_before_every_container_on_the_thread_that_owns_the_catalog(
    tmp_path: Path, history: History, clock: Clock
) -> None:
    three_kinds(history)
    threads: list[int] = []

    class Watched(FileCatalog):
        def acquire_lease(
            self, holder: str, *, ttl: timedelta, wait: timedelta = timedelta(0)
        ) -> LeaseStatus:
            threads.append(threading.get_ident())
            return super().acquire_lease(holder, ttl=ttl, wait=wait)

    beside = ByTree(answers_of_history())
    with Watched(tmp_path / "watched", clock=clock) as watched:
        result = collect(history, watched, beside, tmp_path / "work", containers=2)

    assert isinstance(result, CollectResult), result

    assert result.stopped == "done", result
    # Taken once for the source, renewed before each of its three candidates, and again
    # before each of the fourteen containers its two validations start.
    assert threads == [threading.get_ident()] * (1 + 3 + 14)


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
    began = sorted(entry[:2] for entry in runs_of(beside, 1) if entry[2] == "began")
    assert began == sorted(entry[:2] for entry in runs_of(beside, 1) if entry[2] == "ended")
    assert [entry.name for entry in work.iterdir()] == ["cache"]
