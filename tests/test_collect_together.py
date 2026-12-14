"""A source's candidates taken together, each on a thread of its own, end to end.

``concurrency.candidates_per_source`` says how many of a source's candidates are taken at
once. Over a real repository and a real catalog — whose one connection serves the thread
that opened it only — the candidates come out as they do one at a time: records, decisions
and watermark. Every write to the catalog and to the journal is made on the thread that
lists; the watermark moves over a candidate only once every candidate before it has
ended; and a run that crashes, is interrupted or loses its lease leaves the rest to the
next run.
"""

from __future__ import annotations

import signal
import threading
import time
from dataclasses import fields
from datetime import timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from conftest import GitRepo
from test_collect_cli import fake_providers, source_entry, write_config
from test_collect_journal import (
    _parses_as_object,
    catalog_rows,
    events_of,
    kinds,
    report_of,
)
from test_collect_pipeline import IMAGE, SOURCE_ID, Clock, History, good, make_effective, record_of
from test_collect_side_by_side import ByTree

import assay.collect.registry as registry
from assay import git
from assay.catalog.records import Watermark
from assay.catalog.store import FileCatalog, LeaseStatus
from assay.cli import main
from assay.collect.pipeline import CollectResult, collect_source
from assay.collect.validation import TestRunner

PULLS = (1, 2, 3, 4)
TASK = "github:acme/payments-core:{}"
# Four candidates at once need four validators' worth of containers wherever the test runs.
TOGETHER = {"candidates_per_source": 4, "containers": 8}


def landed(git_repo: GitRepo, numbers: tuple[int, ...] = PULLS) -> History:
    """Pulls merged one after the other, each with one test that fails before its fix."""
    history = History(git_repo)
    for number in numbers:
        history.land(number)
    return history


def answers(numbers: tuple[int, ...] = PULLS) -> dict[int, list[tuple[int, str]]]:
    return {number: good(number) for number in numbers}


def mark_of(history: History, number: int) -> Watermark:
    return Watermark(history.landed[number].pull.merged_at, number)


def mined(
    history: History,
    catalog: FileCatalog,
    runner: ByTree,
    where: Path,
    *,
    candidates: int,
    containers: int | None = None,
    journal: Any = None,
    effective: Any = None,
) -> CollectResult | Exception:
    """One source mined with so many candidates taken at once; what it raised comes back in
    the result's place."""
    where.mkdir(parents=True, exist_ok=True)
    try:
        return collect_source(
            effective or make_effective(),
            history.source,
            catalog,
            cast(TestRunner, runner),
            image_digest=IMAGE,
            workdir=where,
            holder="run-1",
            journal=journal,
            containers=containers,
            candidates=candidates,
        )
    except Exception as error:
        return error


def records_written(monkeypatch: pytest.MonkeyPatch) -> dict[str, threading.Event]:
    """An event per task id, set once the catalog holds that candidate's record: the
    candidate has ended, with its record written. Told by the write itself — the catalog
    is not read beside the run, whose lease renewal is refused the instant a reader holds
    the database."""
    written: dict[str, threading.Event] = {}
    real = FileCatalog.upsert_unique_record

    def upsert(self: FileCatalog, record: Any) -> Any:
        answer = real(self, record)
        written.setdefault(record.task_id, threading.Event()).set()
        return answer

    monkeypatch.setattr(FileCatalog, "upsert_unique_record", upsert)
    return written


def once_written(written: dict[str, threading.Event], numbers: tuple[int, ...]) -> None:
    """Wait until each of these pulls' records is written."""
    for number in numbers:
        event = written.setdefault(TASK.format(number), threading.Event())  # made here first
        assert event.wait(10), f"pull {number}'s record never written"


def runs_of(runner: ByTree, event: str) -> list[tuple[int, str, int]]:
    """Each run that ``event`` happened to: its pull, state and number."""
    return sorted(
        (pull, state, number)
        for pull, state, number, happened in runner.timeline
        if happened == event
    )


# --- taken together, and the same for it ---------------------------------------------------------


def test_candidates_are_taken_together_as_the_config_says(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    # Each candidate's smoke run waits until three others are going too: the source is
    # mined only if four candidates are in a worker's hands at once.
    history = landed(git_repo)
    waits = threading.Barrier(4, timeout=10)

    def together(pull: int, state: str, number: int) -> None:
        if state == "A":
            try:
                waits.wait()
            except threading.BrokenBarrierError:  # fewer than four are going at once
                pytest.fail("a source's candidates are not taken together", pytrace=False)

    runner = ByTree(answers(), gate=together)
    config = write_config(
        tmp_path, [source_entry("a", "acme/payments-core")], concurrency=dict(TOGETHER)
    )
    fake_providers(monkeypatch, {"a": history.source})
    monkeypatch.setattr(registry, "_RUNNER", lambda: runner)

    rc = main(["collect", "--config", str(config)])

    assert rc == 0
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.known_task_ids("a") == tuple(TASK.format(number) for number in PULLS)


def test_a_source_mined_with_candidates_together_comes_out_as_one_at_a_time(
    tmp_path: Path, git_repo: GitRepo
) -> None:
    history = landed(git_repo)
    clock = Clock()
    with (
        FileCatalog(tmp_path / "one", clock=clock) as first,
        FileCatalog(tmp_path / "together", clock=clock) as second,
    ):
        serial = mined(history, first, ByTree(answers()), tmp_path / "work-one", candidates=1)
        taken_together = mined(
            history,
            second,
            ByTree(answers()),
            tmp_path / "work-together",
            candidates=4,
            containers=8,
        )

        assert isinstance(serial, CollectResult) and isinstance(taken_together, CollectResult), (
            serial,
            taken_together,
        )
        assert taken_together.stopped == "done"
        assert (
            taken_together.records,
            taken_together.decisions,
            taken_together.known,
            taken_together.watermark,
        ) == (serial.records, serial.decisions, serial.known, serial.watermark)
        assert taken_together.records == tuple(TASK.format(number) for number in PULLS)
        # Each catalog has a canary of its own, and the statement carries it: in nothing
        # else do two records differ.
        for number in PULLS:
            taken, one_at_a_time = record_of(second, number), record_of(first, number)
            assert {
                field.name
                for field in fields(taken)
                if getattr(taken, field.name) != getattr(one_at_a_time, field.name)
            } == {"canary_id", "problem_statement_ref"}


def test_with_one_test_container_the_candidates_go_one_at_a_time_on_the_thread_that_lists(
    tmp_path: Path, git_repo: GitRepo
) -> None:
    # However many the config allows to be taken together, a run with one test container
    # has no room for a second candidate's validation: each is taken where it is handed,
    # in the listing's order, as when candidates are taken one after another.
    history = landed(git_repo)

    class Noted(ByTree):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.threads: set[int] = set()

        def run(
            self, image_digest: str, tree: Path, test_cmd: Any, timeout: timedelta
        ) -> tuple[int, str]:
            self.threads.add(threading.get_ident())
            return super().run(image_digest, tree, test_cmd, timeout)

    runner = Noted(answers())
    with FileCatalog(tmp_path / "catalog", clock=Clock()) as catalog:
        result = mined(history, catalog, runner, tmp_path / "work", candidates=4, containers=1)

    assert isinstance(result, CollectResult) and result.stopped == "done", result
    assert result.records == tuple(TASK.format(number) for number in PULLS)
    assert runner.threads == {threading.get_ident()}
    # Each run is noted as it begins and as it ends; the runs of a candidate keep their order.
    assert [pull for pull, *_ in runner.timeline] == [1] * 14 + [2] * 14 + [3] * 14 + [4] * 14


def test_the_cache_clone_is_made_once_by_whichever_candidate_needs_it_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    # Four candidates are taken together, and each builds its trees off the source's cache
    # clone. Whichever comes to need it first makes it; the others find it there. Each
    # candidate's own clone is made off it, once.
    history = landed(git_repo)
    clones: list[tuple[str, int]] = []
    real = git.clone

    def counted(url: str, *args: Any, **kwargs: Any) -> None:
        clones.append((url, threading.get_ident()))
        real(url, *args, **kwargs)

    monkeypatch.setattr(git, "clone", counted)
    with FileCatalog(tmp_path / "catalog", clock=Clock()) as catalog:
        result = mined(
            history, catalog, ByTree(answers()), tmp_path / "work", candidates=4, containers=8
        )

    assert isinstance(result, CollectResult) and result.stopped == "done", result
    url = history.source.clone_url()
    of_the_cache = [clone for clone in clones if clone[0] == url]
    assert len(of_the_cache) == 1 and of_the_cache[0][1] != threading.get_ident()
    assert len(clones) == 1 + len(PULLS)


def test_a_candidate_waits_for_the_cache_clone_another_candidate_is_making(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    # Git makes the cache clone's directory the moment the clone begins, and fills it after.
    # A candidate that comes to need trees while another is still making that clone waits
    # for it: its trees are not rebuilt from a cache half made, nor is the pull decided on as
    # though its own checkout had failed.
    history = landed(git_repo)
    url = history.source.clone_url()
    making, let_go = threading.Event(), threading.Event()
    real = git.clone

    def slow(url_asked: str, where: Path, *args: Any, **kwargs: Any) -> None:
        if url_asked == url:  # the run's cache clone
            where.mkdir(parents=True)  # its directory is there before anything is in it
            making.set()
            assert let_go.wait(10), "the clone was never let go"
        real(url_asked, where, *args, **kwargs)

    monkeypatch.setattr(git, "clone", slow)
    release = threading.Timer(2.0, let_go.set)
    release.start()
    try:
        with FileCatalog(tmp_path / "catalog", clock=Clock()) as catalog:
            result = mined(
                history, catalog, ByTree(answers()), tmp_path / "work", candidates=4, containers=8
            )
    finally:
        release.cancel()
        let_go.set()

    assert making.is_set()
    assert isinstance(result, CollectResult) and result.stopped == "done", result
    assert result.records == tuple(TASK.format(number) for number in PULLS), result.decisions
    assert result.decisions == ()


# --- one thread writes --------------------------------------------------------------------------


def test_every_write_to_the_catalog_and_the_journal_is_made_on_the_thread_that_lists(
    tmp_path: Path, git_repo: GitRepo
) -> None:
    history = landed(git_repo)
    listing = threading.get_ident()
    threads: set[int] = set()
    lock = threading.Lock()

    def note() -> None:
        with lock:
            threads.add(threading.get_ident())

    class Watched(FileCatalog):
        def acquire_lease(
            self, holder: str, *, ttl: timedelta, wait: timedelta = timedelta(0)
        ) -> LeaseStatus:
            note()
            return super().acquire_lease(holder, ttl=ttl, wait=wait)

        def put_blob(self, *args: Any, **kwargs: Any) -> Any:
            note()
            return super().put_blob(*args, **kwargs)

        def record_decision(self, *args: Any, **kwargs: Any) -> Any:
            note()
            return super().record_decision(*args, **kwargs)

        def upsert_unique_record(self, *args: Any, **kwargs: Any) -> Any:
            note()
            return super().upsert_unique_record(*args, **kwargs)

        def set_watermark(self, *args: Any, **kwargs: Any) -> None:
            note()
            super().set_watermark(*args, **kwargs)

    class Journal:
        """What the run's journal is asked: each line, with the thread that wrote it."""

        def __init__(self) -> None:
            self.lines: list[tuple[str, int, Any]] = []

        def candidate_started(self, source: str, task_id: str, pull: int) -> None:
            self.lines.append(("started", threading.get_ident(), pull))

        def candidate_finished(
            self, source: str, task_id: str, outcome: str, code: str | None, stage: str | None
        ) -> None:
            self.lines.append(("finished", threading.get_ident(), task_id))

        def page(
            self,
            source: str,
            number: int,
            pulls: int,
            cursor: tuple[Any, int] | None,
        ) -> None:
            self.lines.append(("page", threading.get_ident(), cursor))

    journal = Journal()
    with Watched(tmp_path / "watched", clock=Clock()) as watched:
        result = mined(
            history,
            watched,
            ByTree(answers()),
            tmp_path / "work",
            candidates=4,
            containers=8,
            journal=journal,
        )

    assert isinstance(result, CollectResult) and result.stopped == "done", result
    assert threads == {listing}
    assert {thread for _, thread, _ in journal.lines} == {listing}
    written = [kind for kind, _, _ in journal.lines]
    assert written.count("started") == 4 and written.count("finished") == 4
    # The page line comes last, once the line has moved over every candidate, to the
    # fourth pull's cursor.
    assert journal.lines[-1] == ("page", listing, (history.landed[4].pull.merged_at, 4))


# --- the watermark and the rest of the listing ---------------------------------------------------


def test_the_watermark_moves_over_a_candidate_only_once_every_candidate_before_it_has_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    # The second listed is held until the first, the third and the fourth have ended and a
    # fifth has got to its runs of B. The third and the fourth are held until the fifth is in
    # its smoke run, so the first is the one whose ending frees a worker for the fifth: with
    # every candidate before the second in the listing ended, the watermark has moved over
    # the first only, and the catalog knows the first, the third and the fourth. The
    # watermark never passes a candidate still going.
    #
    # What the catalog holds is read on the thread that lists, in the renewal before the
    # fifth's first run of B — never through a second connection beside a run, whose reads
    # can refuse the run's own writes.
    history = landed(git_repo, (1, 2, 3, 4, 5))
    written = records_written(monkeypatch)
    fifth_smoking, begun = threading.Event(), threading.Event()
    seen: dict[str, Any] = {}
    held: list[tuple[Watermark | None, tuple[str, ...]]] = []
    renew = FileCatalog.acquire_lease

    def renewing(self: FileCatalog, holder: str, **asks: Any) -> LeaseStatus:
        held.append((self.get_watermark(SOURCE_ID), self.known_task_ids(SOURCE_ID)))
        return renew(self, holder, **asks)

    monkeypatch.setattr(FileCatalog, "acquire_lease", renewing)

    def gate(pull: int, state: str, number: int) -> None:
        if pull in (3, 4) and state == "C" and number == 3:
            assert fifth_smoking.wait(10), "the fifth never began"
        elif pull == 5 and state == "A":
            fifth_smoking.set()
            once_written(written, (1, 3, 4))
        elif pull == 5 and state == "B" and number == 1:
            seen["watermark"], seen["known"] = held[-1]  # as the renewal before this run found it
            begun.set()
        elif pull == 2 and state == "A":
            assert begun.wait(10), "the fifth never got to its runs of B"

    runner = ByTree(answers((1, 2, 3, 4, 5)), gate=gate)
    with FileCatalog(tmp_path / "catalog", clock=Clock()) as catalog:
        result = mined(history, catalog, runner, tmp_path / "work", candidates=4, containers=8)

    assert isinstance(result, CollectResult) and result.stopped == "done", result
    assert seen == {
        "watermark": mark_of(history, 1),
        "known": tuple(TASK.format(number) for number in (1, 3, 4)),
    }
    assert result.watermark == mark_of(history, 5)


def test_a_crash_in_one_candidate_ends_the_run_and_the_next_run_takes_what_is_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    # The second listed crashes once the first, the third and the fourth have ended, their
    # records in the catalog. The run ends there: the watermark has moved over the first
    # only — the third and the fourth are behind the second in the listing — and the next
    # run takes the second alone: it repeats no candidate and skips none.
    history = landed(git_repo)
    written = records_written(monkeypatch)

    def gate(pull: int, state: str, number: int) -> None:
        if pull == 2 and state == "A":
            once_written(written, (1, 3, 4))
            raise OSError("the daemon is gone")

    with FileCatalog(tmp_path / "catalog", clock=Clock()) as catalog:
        first = mined(
            history,
            catalog,
            ByTree(answers(), gate=gate),
            tmp_path / "work-first",
            candidates=4,
            containers=8,
        )

        assert (type(first), str(first)) == (OSError, "the daemon is gone"), first
        assert catalog.get_watermark(SOURCE_ID) == mark_of(history, 1)
        assert catalog.known_task_ids(SOURCE_ID) == tuple(
            TASK.format(number) for number in (1, 3, 4)
        )
        again = ByTree(answers())
        second = mined(
            history, catalog, again, tmp_path / "work-second", candidates=4, containers=8
        )

        assert isinstance(second, CollectResult) and second.stopped == "done", second
        assert (second.records, second.known) == ((TASK.format(2),), (1, 3, 4))
        assert catalog.get_watermark(SOURCE_ID) == mark_of(history, 4)

    assert {pull for pull, *_ in again.timeline} == {2}


def test_the_watermark_stays_before_a_candidate_cut_off_by_another_s_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    # The first listed is still in its runs of B when the fourth crashes. The run ends there:
    # the first is cut off — its runs are stopped once the run has begun ending — and it
    # finished nothing, so the watermark has not moved at all, though the second and the
    # third, behind it in the listing, ended with their records written. The next run takes
    # the first and the fourth, and skips those two.
    history = landed(git_repo)
    written = records_written(monkeypatch)
    runner: ByTree

    def gate(pull: int, state: str, number: int) -> None:
        if pull == 4 and state == "A":
            once_written(written, (2, 3))
            raise OSError("the daemon is gone")
        if (pull, state, number) == (1, "B", 3):
            deadline = time.monotonic() + 10
            while not runner.stopped_now:  # held until a thread is told to stop: the run is ending
                assert time.monotonic() < deadline, "the run never began ending"
                time.sleep(0.01)

    runner = ByTree(answers(), gate=gate)
    again = ByTree(answers())
    with FileCatalog(tmp_path / "catalog", clock=Clock()) as catalog:
        first = mined(history, catalog, runner, tmp_path / "work-first", candidates=4, containers=8)

        assert (type(first), str(first)) == (OSError, "the daemon is gone"), first
        assert catalog.get_watermark(SOURCE_ID) is None  # not over the candidate cut off
        assert catalog.known_task_ids(SOURCE_ID) == tuple(TASK.format(number) for number in (2, 3))
        second = mined(
            history, catalog, again, tmp_path / "work-second", candidates=4, containers=8
        )

        assert isinstance(second, CollectResult) and second.stopped == "done", second
        assert (second.records, second.known) == ((TASK.format(1), TASK.format(4)), (2, 3))
        assert catalog.get_watermark(SOURCE_ID) == mark_of(history, 4)

    assert {pull for pull, *_ in again.timeline} == {1, 4}


def test_the_bound_of_a_run_counts_candidates_as_it_does_one_at_a_time(
    tmp_path: Path, git_repo: GitRepo
) -> None:
    history = landed(git_repo)
    effective = make_effective(max_pulls_per_run=2)
    first_runner, second_runner = ByTree(answers()), ByTree(answers())

    with FileCatalog(tmp_path / "catalog", clock=Clock()) as catalog:
        first = mined(
            history,
            catalog,
            first_runner,
            tmp_path / "work-first",
            candidates=4,
            containers=8,
            effective=effective,
        )
        second = mined(
            history,
            catalog,
            second_runner,
            tmp_path / "work-second",
            candidates=4,
            containers=8,
            effective=effective,
        )

    assert isinstance(first, CollectResult) and isinstance(second, CollectResult), (
        first,
        second,
    )
    assert first.stopped == "max_pulls"
    assert first.records == (TASK.format(1), TASK.format(2))
    assert {pull for pull, *_ in first_runner.timeline} == {1, 2}  # the third was never taken
    assert second.stopped == "done"
    assert (second.records, second.known) == ((TASK.format(3), TASK.format(4)), (1, 2))
    assert {pull for pull, *_ in second_runner.timeline} == {3, 4}


def test_a_lease_lost_under_one_candidate_ends_the_run_and_stops_the_others(
    tmp_path: Path, git_repo: GitRepo
) -> None:
    history = landed(git_repo)
    lost = threading.Event()

    def gate(pull: int, state: str, number: int) -> None:
        if (pull, state, number) == (1, "B", 1):  # the first candidate is in its runs of B
            lost.set()

    class Watched(FileCatalog):
        def acquire_lease(
            self, holder: str, *, ttl: timedelta, wait: timedelta = timedelta(0)
        ) -> LeaseStatus:
            if lost.is_set():
                return LeaseStatus.UNAVAILABLE
            return super().acquire_lease(holder, ttl=ttl, wait=wait)

    runner = ByTree(answers(), gate=gate)
    with Watched(tmp_path / "watched", clock=Clock()) as watched:
        result = mined(history, watched, runner, tmp_path / "work", candidates=4, containers=8)

        assert isinstance(result, CollectResult) and result.stopped == "lease_lost", result
        # Nothing goes on, every thread is let go, and the lease is another run's to take.
        assert runner.stopped_now == set()
        assert runs_of(runner, "began") == runs_of(runner, "ended")
        with FileCatalog(tmp_path / "watched") as other:  # one that does not refuse
            acquired = other.acquire_lease("another-run", ttl=timedelta(minutes=1))
        assert acquired is LeaseStatus.ACQUIRED


@pytest.mark.parametrize("candidates", [1, 4])
def test_a_run_set_beside_for_a_validation_that_ended_early_is_stopped_before_the_source_ends(
    tmp_path: Path, git_repo: GitRepo, candidates: int
) -> None:
    # The last candidate is rejected among its runs of B — its third run of B answers as
    # docker's own failure does — with the first run of C set beside it still going. No run
    # of C will be asked for: it was made for nothing, and the source's end stops it, before
    # the lease is let go.
    history = landed(git_repo)
    table = answers()
    table[4] = [table[4][0], table[4][1], table[4][2], (125, ""), *table[4][4:]]
    runner: ByTree

    def hold_c(pull: int, state: str, number: int) -> None:
        if (pull, state, number) == (4, "C", 1):
            deadline = time.monotonic() + 10
            while not runner.stopped_now:  # going until a thread is told to stop
                assert time.monotonic() < deadline, "the run set beside was never stopped"
                time.sleep(0.01)

    runner = ByTree(table, gate=hold_c)
    with FileCatalog(tmp_path / "catalog", clock=Clock()) as catalog:
        result = mined(
            history, catalog, runner, tmp_path / "work", candidates=candidates, containers=8
        )

    assert isinstance(result, CollectResult) and result.stopped == "done", result
    assert result.records == tuple(TASK.format(number) for number in (1, 2, 3))
    assert [task for task, _code in result.decisions] == [TASK.format(4)]
    assert runs_of(runner, "began") == runs_of(runner, "ended")  # the source being over
    assert len(runner.stops) == 1  # the thread beside was told to stop, and let go again
    assert runner.stopped_now == set()


def test_an_interrupt_ends_the_run_with_no_run_left_going_and_the_lease_let_go(
    tmp_path: Path, git_repo: GitRepo
) -> None:
    # A worker sends the thread that lists the signal Ctrl-C sends — to that thread alone
    # — once the first candidate is in its runs of B. The interrupt reaches the command's
    # own thread, every run going is ended, and the lease is let go.
    history = landed(git_repo)
    listing = threading.get_ident()

    def gate(pull: int, state: str, number: int) -> None:
        if (pull, state, number) == (1, "B", 1):
            signal.pthread_kill(listing, signal.SIGINT)

    runner = ByTree(answers(), gate=gate)
    with FileCatalog(tmp_path / "catalog", clock=Clock()) as catalog:
        with pytest.raises(KeyboardInterrupt):
            mined(history, catalog, runner, tmp_path / "work", candidates=4, containers=8)

        assert runner.stopped_now == set()
        assert runs_of(runner, "began") == runs_of(runner, "ended")
        assert (
            catalog.acquire_lease("another-run", ttl=timedelta(minutes=1)) is LeaseStatus.ACQUIRED
        )


# --- the whole command: a killed run, its resume, and the journal --------------------------------


def crashed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> tuple[History, Path, Path]:
    """A reference run over four good pulls, and a run that dies in its third listed
    candidate once the first, the second and the fourth have ended, their records in the
    catalog; the two configs."""
    history = landed(git_repo)

    def gate(pull: int, state: str, number: int) -> None:
        if pull == 3 and state == "A":
            once_written(written, (1, 2, 4))
            raise KeyboardInterrupt("crash hook")

    (tmp_path / "ref").mkdir()
    (tmp_path / "main").mkdir()
    config_ref = write_config(
        tmp_path / "ref",
        [source_entry("a", "acme/payments-core")],
        catalog=f"file://{tmp_path / 'cat-ref'}",
        concurrency=dict(TOGETHER),
    )
    config_main = write_config(
        tmp_path / "main",
        [source_entry("a", "acme/payments-core")],
        catalog=f"file://{tmp_path / 'cat-main'}",
        concurrency=dict(TOGETHER),
    )
    fake_providers(monkeypatch, {"a": history.source})
    monkeypatch.setattr(registry, "_RUNNER", lambda: ByTree(answers()))
    assert main(["collect", "--config", str(config_ref)]) == 0
    written = records_written(monkeypatch)  # the reference run's writes are not waited for
    monkeypatch.setattr(registry, "_RUNNER", lambda: ByTree(answers(), gate=gate))
    assert main(["collect", "--config", str(config_main)]) == 3
    return history, config_main, tmp_path / "main"


def test_a_run_killed_midway_resumes_without_skipping_or_repeating_a_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    history, config, _ = crashed(tmp_path, monkeypatch, git_repo)
    monkeypatch.setattr(registry, "_RUNNER", lambda: ByTree(answers()))

    rc = main(["collect", "resume", "--config", str(config)])

    assert rc == 0
    assert catalog_rows(tmp_path / "cat-main") == catalog_rows(tmp_path / "cat-ref")
    # The resume fetched exactly the candidate the killed run had not finished: neither of
    # the two before it that the watermark had not reached, nor the one after it that had
    # ended all the same.
    fetched = [number for _, number in history.calls("get_diff")]
    assert len(fetched) == 9  # the reference's four, the killed run's four, the resume's one
    assert sorted(fetched[:4]) == sorted(fetched[4:8]) == ["1", "2", "3", "4"]
    assert fetched[8:] == ["3"]


def test_a_torn_tail_of_the_journal_is_repaired_before_a_resumed_run_appends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, capsys: Any
) -> None:
    history, config, _ = crashed(tmp_path, monkeypatch, git_repo)
    (path,) = (tmp_path / "cat-main" / "state").glob("*.jsonl")  # beside that catalog
    lines = path.read_bytes().split(b"\n")
    assert lines[-1] == b""
    # a kill -9 mid-line: cut the last line short, leaving a partial JSON line
    path.write_bytes(b"\n".join(lines[:-2]) + b"\n" + lines[-2][:20])
    monkeypatch.setattr(registry, "_RUNNER", lambda: ByTree(answers()))

    assert main(["collect", "resume", "--config", str(config)]) == 0

    raw_lines = path.read_bytes().split(b"\n")[:-1]  # the trailing empty piece aside
    unwritable = [line for line in raw_lines if not _parses_as_object(line)]
    assert not unwritable, f"the journal holds {len(unwritable)} unreadable line(s)"
    events = events_of(path)
    assert kinds(events).count("resumed") == 1
    assert events[-1]["kind"] == "run_end" and events[-1]["state"] == "finished"
    capsys.readouterr()  # the resume's own stdout, before status's report is read

    assert main(["collect", "status", "--config", str(config), "--json"]) == 0
    report = report_of(capsys)
    assert report["state"] == "finished"
    assert report["total"]["candidates"] == 5  # four begun by the killed run, one by the resume
    assert report["total"]["admitted"] == 4


def test_no_candidate_is_taken_once_one_in_flight_has_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    # Two candidates at once. The listing hands over the first and the second, and waits
    # with the third until a worker is free. The first fails there: no worker is waited for
    # any longer and the third is not taken, the second is cut off, and the run ends with
    # the first's failure; the next run takes what is left.
    history = landed(git_repo)
    runner: ByTree

    def gate(pull: int, state: str, number: int) -> None:
        if (pull, state, number) == (2, "A", 1):  # in flight until the run begins ending
            deadline = time.monotonic() + 10
            while not runner.stopped_now:
                assert time.monotonic() < deadline, "the run never began ending"
                time.sleep(0.01)
        if (pull, state, number) == (1, "A", 1):
            deadline = time.monotonic() + 10
            while not any(one == 2 and what == "began" for one, _, _, what in runner.timeline):
                assert time.monotonic() < deadline, "the second was never taken"
            raise OSError("the daemon is gone")

    runner = ByTree(answers(), gate=gate)
    again = ByTree(answers())
    with FileCatalog(tmp_path / "catalog", clock=Clock()) as catalog:
        first = mined(history, catalog, runner, tmp_path / "work", candidates=2, containers=2)

        assert (type(first), str(first)) == (OSError, "the daemon is gone"), first
        assert catalog.get_watermark(SOURCE_ID) is None
        assert catalog.known_task_ids(SOURCE_ID) == ()
        second = mined(history, catalog, again, tmp_path / "work", candidates=2, containers=2)

    assert isinstance(second, CollectResult) and second.stopped == "done", second
    assert second.records == tuple(TASK.format(number) for number in PULLS)
    assert {pull for pull, *_ in runner.timeline} == {1, 2}  # neither the third nor the fourth
