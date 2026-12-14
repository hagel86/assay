"""The line of a source's candidates, on its own: handed to workers in the listing's order
and taken back in it, with every call a worker makes on what it was handed run by the
thread that lists.

Nothing here is a catalog or a journal: each is a stand-in that answers every call with
the thread that made it. What a worker does is a function that goes through them and
waits where the test says, so each order of events is made to happen and no other.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from assay.collect.together import Ended, Handed, Owner, Together
from assay.sources.base import PullRequest

T0 = datetime(2026, 11, 25, 6, 0, tzinfo=UTC)
LISTING = threading.get_ident()  # the thread that lists: the one the tests run on


def a_pull(number: int) -> PullRequest:
    return PullRequest(
        number=number,
        title=f"Pull {number}",
        body="",
        head_ref=f"fix/{number}",
        base_ref="main",
        base_sha="a" * 40,
        head_sha="b" * 40,
        merge_commit_sha="c" * 40,
        created_at=T0,
        updated_at=T0,
        merged_at=T0 + number * timedelta(hours=1),
        is_merged=True,
    )


class StandIn:
    """What a worker is handed in place of the catalog or the journal: every call, and
    every read of its one attribute, notes the thread that made it."""

    def __init__(self) -> None:
        self.threads: list[int] = []
        self._lock = threading.Lock()

    def put_blob(self, *args: Any, **kwargs: Any) -> str:
        return self._note()

    def candidate_started(self, *args: Any, **kwargs: Any) -> None:
        self._note()

    @property
    def canary_id(self) -> str:
        return self._note()

    def _note(self) -> str:
        with self._lock:
            self.threads.append(threading.get_ident())
        return "an answer"


class OnAsk:
    """A double that makes its attributes as they are asked for, each answering with what it
    was called with and noting the thread it was called on."""

    def __init__(self) -> None:
        self.threads: list[int] = []

    def __getattr__(self, name: str) -> Callable[..., tuple[str, tuple[Any, ...], dict[str, Any]]]:
        def called(*args: Any, **kwargs: Any) -> tuple[str, tuple[Any, ...], dict[str, Any]]:
            self.threads.append(threading.get_ident())
            return name, args, kwargs

        return called


class Taking:
    """What taking a candidate does, on the thread it is called on: a call on the catalog
    it was handed and a read of its attribute, then a call on the journal — or what the
    test says to raise in the last call's place. A candidate may be told to wait, before
    it makes any call or between the catalog's and the journal's, until it is let go."""

    def __init__(
        self, between: threading.Barrier | None = None, together: tuple[int, ...] = ()
    ) -> None:
        self.between = between  # waited at between the two, by the pulls in ``together``
        self.together = together
        self.threads: dict[int, int] = {}  # a pull's number: the thread that took it
        self.handed: dict[int, tuple[object, object]] = {}
        self.over: set[int] = set()  # the pulls whose taking has ended
        self.waits: dict[int, threading.Event] = {}  # by a pull: between the calls
        self.first: dict[int, threading.Event] = {}  # by a pull: before any call
        self.raises: dict[int, BaseException] = {}
        self._lock = threading.Lock()

    def hold(self, *numbers: int, first: bool = False) -> list[threading.Event]:
        """Make each of these candidates wait until its event is set: between its calls,
        or — ``first`` — before it makes any."""
        events = []
        for number in numbers:
            event = threading.Event()
            (self.first if first else self.waits)[number] = event
            events.append(event)
        return events

    def fail(self, number: int, error: BaseException) -> None:
        self.raises[number] = error

    def has_ended(self, *numbers: int) -> Callable[[], bool]:
        """Whether each of these candidates has ended its taking."""
        return lambda: set(numbers) <= self.over

    def __call__(
        self, pull: PullRequest, catalog: Any, journal: Any
    ) -> tuple[str, list[tuple[str, str]]]:
        with self._lock:
            self.threads[pull.number] = threading.get_ident()
            self.handed[pull.number] = (catalog, journal)
            first, wait = self.first.get(pull.number), self.waits.get(pull.number)
            error = self.raises.get(pull.number)
        if first is not None:
            assert first.wait(10), f"candidate {pull.number} was never let go"
        catalog.put_blob(b"the statement")
        assert catalog.canary_id == "an answer"
        if self.between is not None and pull.number in self.together:
            self.between.wait()
        if wait is not None:
            assert wait.wait(10), f"candidate {pull.number} was never let go"
        try:
            if error is not None:
                raise error
            journal.candidate_started("a", f"a:{pull.number}", pull.number)
        finally:
            with self._lock:
                self.over.add(pull.number)
        return f"a:{pull.number}", [(f"a:{pull.number}", "admitted")]


class Ends:
    """What ends a worker's runs and what lets its thread go: the threads, in order, and
    what ending a run does here — it lets go the candidate the thread was held on."""

    def __init__(self, taking: Taking) -> None:
        self._taking = taking
        self.stopped: list[int] = []
        self.let: list[int] = []

    def stop(self, thread: int) -> None:
        self.stopped.append(thread)
        for number, ident in self._taking.threads.items():
            if ident == thread:
                for event in (self._taking.first.get(number), self._taking.waits.get(number)):
                    if event is not None:
                        event.set()

    def unstop(self, thread: int) -> None:
        self.let.append(thread)


def a_line(taking: Taking, at_once: int, **more: Any) -> tuple[Together, StandIn, StandIn, Ends]:
    catalog, journal, ends = StandIn(), StandIn(), Ends(taking)
    line = Together(
        at_once,
        catalog=catalog,
        journal=journal,
        take=taking,
        ends=(ends.stop, ends.unstop),
        **more,
    )
    return line, catalog, journal, ends


def settled(line: Together) -> tuple[list[int], str | None]:
    """The pulls the line moved over before it came to a failure, and what it raised
    there, in its words, if it did."""
    numbers: list[int] = []
    said: str | None = None
    try:
        for place in line.settled():
            numbers.append(place.pull.number)
    except Exception as error:
        said = f"{type(error).__name__}: {error}"
    return numbers, said


DAEMON_GONE = "OSError: the daemon is gone"


def test_a_line_is_asked_for_at_least_one_candidate_at_a_time() -> None:
    with pytest.raises(ValueError, match="at least one worker, not 0"):
        Together(0, catalog=StandIn(), journal=None, take=Taking(), ends=None)


def test_one_at_a_time_a_candidate_is_taken_where_it_is_handed_with_the_run_s_own_things() -> None:
    # Nothing runs on another thread, and nothing stands between the candidate and the
    # catalog and the journal: it is handed the run's own.
    taking = Taking()
    line, catalog, journal, ends = a_line(taking, 1)

    assert line.take(a_pull(1)) is True
    assert line.take(a_pull(2)) is True

    assert settled(line) == ([1, 2], None)
    assert taking.threads == {1: LISTING, 2: LISTING}
    assert taking.handed == {1: (catalog, journal), 2: (catalog, journal)}
    assert catalog.threads == [LISTING] * 4  # a call and a read, for each of the two
    assert journal.threads == [LISTING, LISTING]
    line.close()
    assert (ends.stopped, ends.let) == ([], [])  # no run went on any other thread


def test_every_call_a_worker_makes_on_what_it_was_handed_is_run_by_the_thread_that_lists() -> None:
    # Two candidates at once, each waiting between two of its calls until the other has
    # made its first: so the calls of both reach the thread that lists while it has a
    # third candidate waiting for a worker.
    taking = Taking(between=threading.Barrier(2, timeout=10), together=(1, 2))
    line, catalog, journal, _ = a_line(taking, 2)
    before = threading.active_count()
    going = set(threading.enumerate())

    line.take(a_pull(1))
    started = [one for one in threading.enumerate() if one not in going]
    line.take(a_pull(2))
    line.take(a_pull(3))  # no worker is free for this one until one of the two has ended
    line.wait()

    assert settled(line) == ([1, 2, 3], None)
    workers = set(taking.threads.values())
    assert len(workers) == 2 and LISTING not in workers
    assert len(started) == 2 and all(one.daemon for one in started)  # none holds the process up
    assert catalog.threads == [LISTING] * 6  # a call and a read, for each of the three
    assert journal.threads == [LISTING] * 3
    assert all(handed[0] is not catalog for handed in taking.handed.values())
    assert threading.active_count() == before  # the two workers have ended


def test_what_is_made_as_it_is_asked_for_is_called_on_the_thread_that_lists_too() -> None:
    # A double makes its attributes as they are asked for: one such is called where the
    # worker is, and answered where the thread that lists is.
    owner = Owner()
    on_ask = OnAsk()
    handed = Handed(on_ask, owner)
    answered: list[object] = []
    done = threading.Event()

    def ask() -> None:
        try:
            answered.append(handed.anything(1, "two", three=3))  # asked for on the worker's thread
        except BaseException as error:  # said below, in place of a wait that would never end
            answered.append(error)
        finally:
            done.set()
            owner.wake()

    worker = threading.Thread(target=ask)
    worker.start()
    owner.serve(until=done.is_set)  # the thread that lists serves the call while it waits
    worker.join(10)

    assert answered == [("anything", (1, "two"), {"three": 3})]  # with all it was asked with
    assert on_ask.threads == [LISTING]  # and made on the thread that lists


def test_a_call_made_where_the_thread_that_lists_is_runs_there_with_all_it_was_asked_with() -> None:
    owner = Owner()

    def asked(*args: Any, **kwargs: Any) -> tuple[tuple[Any, ...], dict[str, Any]]:
        return args, kwargs

    assert owner.call(asked, 1, "two", three=3) == ((1, "two"), {"three": 3})


def test_with_no_journal_a_worker_is_handed_the_catalog_and_no_journal() -> None:
    # A run may keep no journal. A worker is then handed None in its place — not a stand-in
    # for nothing, whose every call would fail.
    handed_over: list[tuple[object, object]] = []

    def take(
        pull: PullRequest, catalog: Any, journal: Any
    ) -> tuple[str | None, list[tuple[str, str]]]:
        handed_over.append((catalog, journal))
        return None, []

    catalog = StandIn()
    line = Together(2, catalog=catalog, journal=None, take=take, ends=None)
    assert line.take(a_pull(1)) is True
    line.wait()

    assert len(handed_over) == 1
    assert handed_over[0][1] is None
    assert handed_over[0][0] is not catalog  # handed: its calls run where the thread that lists is


def test_of_two_candidates_that_fail_the_one_first_in_the_line_is_the_run_s_failure() -> None:
    # The first listed fails; the third, still going, fails of itself before the run has begun
    # ending. A run one candidate at a time would have stopped on the first, and so does this
    # one: its failure is the run's, whichever failed first in time.
    taking = Taking()
    taking.hold(1, 3, first=True)
    taking.fail(1, OSError("the daemon is gone"))
    taking.fail(3, RuntimeError("the report is not readable"))
    line, *_ = a_line(taking, 3)
    for number in (1, 2, 3):
        assert line.take(a_pull(number)) is True

    taking.first[1].set()
    line.serve(until=taking.has_ended(1))
    assert line.take(a_pull(4)) is False  # nothing more is taken

    taking.first[3].set()
    line.serve(until=taking.has_ended(3))
    line.wait()

    assert settled(line) == ([], DAEMON_GONE)


def test_the_line_is_settled_in_the_listing_s_order_however_the_candidates_end() -> None:
    taking = Taking()
    taking.hold(1)
    line, *_ = a_line(taking, 3)
    for number in (1, 2, 3):
        assert line.take(a_pull(number)) is True

    line.serve(until=taking.has_ended(2, 3))
    assert settled(line) == ([], None)  # the first listed is going: the line moves over nothing

    taking.waits[1].set()
    line.wait()

    assert settled(line) == ([1, 2, 3], None)


def test_a_candidate_that_fails_ends_the_others_and_is_the_failure_the_line_raises() -> None:
    # The second listed fails while the first and the third are going: no more candidate
    # is taken, the two going are ended and their threads let go — and nothing else's, the
    # thread that lists never had a run — and the line, coming to the failure, raises it.
    # The first, ended by that and not by itself, is passed over: nothing of it is the run's.
    taking = Taking()
    taking.hold(1, 3)
    taking.fail(2, OSError("the daemon is gone"))
    line, _, _, ends = a_line(taking, 3)
    for number in (1, 2, 3):
        assert line.take(a_pull(number)) is True
    line.serve(until=taking.has_ended(2))

    assert line.take(a_pull(4)) is False  # nothing more is taken
    line.wait()

    assert settled(line) == ([], DAEMON_GONE)
    assert set(taking.threads) == {1, 2, 3}
    assert sorted(ends.stopped) == sorted([taking.threads[1], taking.threads[3]])
    assert sorted(ends.let) == sorted(ends.stopped)


def test_the_candidates_ended_before_the_failure_are_the_run_s() -> None:
    taking = Taking()
    taking.hold(2)
    taking.fail(2, OSError("the daemon is gone"))
    line, *_ = a_line(taking, 2)
    line.take(a_pull(1))
    line.serve(until=taking.has_ended(1))
    line.take(a_pull(2))

    taking.waits[2].set()  # it fails now, with the first ended before it
    line.wait()

    assert settled(line) == ([1], DAEMON_GONE)


def test_a_pull_the_catalog_knows_already_takes_its_place_in_the_line_ended() -> None:
    # Nothing is taken for it, on any thread. It moves over with the line, in its place:
    # behind the candidates still going, before those that end after it.
    taking = Taking()
    taking.hold(2)
    line, *_ = a_line(taking, 3)
    line.known(a_pull(1))
    assert line.take(a_pull(2)) is True
    line.known(a_pull(3))
    line.serve(until=lambda: 2 in taking.threads)  # the second is going, and held

    assert settled(line) == ([1], None)  # the known one before it moves over; it does not yet
    assert set(taking.threads) == {2}

    taking.waits[2].set()
    line.wait()

    assert settled(line) == ([2, 3], None)  # the rest, once the one going has ended
    assert set(taking.threads) == {2}


def test_a_candidate_is_handed_over_only_once_a_worker_is_free() -> None:
    # Two candidates are going, each held before it makes any call. A third waits for one of
    # them to end — the thread that lists serving their calls meanwhile — and goes to the
    # worker that came free.
    taking = Taking()
    taking.hold(1, 2, first=True)
    line, *_ = a_line(taking, 2)
    assert line.take(a_pull(1)) is True
    assert line.take(a_pull(2)) is True
    let_go = threading.Timer(0.2, taking.first[1].set)
    let_go.start()
    try:
        assert line.take(a_pull(3)) is True
    finally:
        let_go.cancel()
        for event in taking.first.values():
            event.set()
    assert taking.over == {1}  # the first had ended, and the second had not, when it was handed
    line.wait()

    assert settled(line) == ([1, 2, 3], None)
    assert taking.threads[3] == taking.threads[1]  # to the worker that came free


def test_a_candidate_cut_off_by_a_failure_is_not_moved_over_and_the_failure_is_raised() -> None:
    # The first listed is still going when the third fails. The run ends there, and the first
    # is cut off: it finished nothing, so the line moves over nothing from it on — not over
    # the second either, which had ended but stands behind the first in the listing. The
    # failure behind is the line's all the same: it is what ends the run.
    taking = Taking()
    taking.hold(1)
    taking.fail(3, OSError("the daemon is gone"))
    line, *_ = a_line(taking, 3)
    for number in (1, 2, 3):
        line.take(a_pull(number))
    line.serve(until=taking.has_ended(2, 3))

    taking.waits[1].set()  # let go: its next call is refused, the run having begun ending
    line.wait()

    assert settled(line) == ([], DAEMON_GONE)
    assert settled(line) == ([], DAEMON_GONE)  # asked again: the same failure, and nothing moved


def test_nothing_is_taken_once_the_line_is_closed() -> None:
    taking = Taking()
    line, *_ = a_line(taking, 2)
    line.take(a_pull(1))
    line.wait()

    assert line.take(a_pull(2)) is False
    assert set(taking.threads) == {1}


def test_an_interrupt_inside_a_served_call_ends_the_serving_and_reaches_the_worker() -> None:
    # A worker's call is being run by the thread that lists when the interrupt lands there.
    # It goes on up that thread — the run is ending — and it is what the worker's call comes
    # back with, so that the worker does not wait for a thread that serves no more.
    class Interrupted:
        def put_blob(self, *args: Any, **kwargs: Any) -> str:
            raise KeyboardInterrupt

    owner = Owner()
    handed = Handed(Interrupted(), owner)
    answered: list[object] = []
    done = threading.Event()

    def ask() -> None:
        try:
            handed.put_blob()
        except BaseException as error:
            answered.append(error)
        finally:
            done.set()  # the worker's end, however it came: the serving is not to wait on
            owner.wake()

    worker = threading.Thread(target=ask)
    worker.start()
    with pytest.raises(KeyboardInterrupt):
        owner.serve(until=done.is_set)
    worker.join(10)

    assert [type(error) for error in answered] == [KeyboardInterrupt]


def test_what_a_served_call_raises_reaches_the_worker_that_asked() -> None:
    class Refusing:
        def put_blob(self, *args: Any, **kwargs: Any) -> str:
            raise ValueError("the catalog would not take it")

    owner = Owner()
    handed = Handed(Refusing(), owner)
    answered: list[object] = []
    done = threading.Event()

    def ask() -> None:
        try:
            answered.append(handed.put_blob(b"the statement"))
        except BaseException as error:
            answered.append(error)
        finally:
            done.set()
            owner.wake()

    worker = threading.Thread(target=ask)
    worker.start()
    owner.serve(until=done.is_set)
    worker.join(10)

    assert [type(one) for one in answered] == [ValueError]


def test_only_the_thread_that_lists_is_served_once_the_run_began_ending() -> None:
    owner = Owner()
    handed = Handed(StandIn(), owner)
    owner.ending = True
    answered: list[object] = []

    def ask() -> None:
        for one in (handed.put_blob, lambda: handed.canary_id):
            try:
                answered.append(one())
            except Ended as error:
                answered.append(error)

    assert handed.put_blob() == "an answer"  # asked for on the thread that lists
    worker = threading.Thread(target=ask)
    worker.start()
    worker.join(10)

    assert [type(one) for one in answered] == [Ended, Ended]


def test_an_interrupt_where_the_thread_that_lists_waits_reaches_it_and_ends_every_run() -> None:
    # Two candidates are going, each held before it makes any call: the thread that lists
    # waits for something of theirs to change, with nothing of theirs in its hands. An
    # interrupt lands there, as the one Ctrl-C sends does — on that thread alone. It reaches
    # the caller, and the run's last step ends the two going; no worker is left.
    taking = Taking()
    taking.hold(1, 2, first=True)
    line, _, _, ends = a_line(taking, 2)
    before = threading.active_count()
    assert line.take(a_pull(1)) is True
    assert line.take(a_pull(2)) is True
    deadline = time.monotonic() + 10
    while len(taking.threads) < 2:  # both workers have begun their candidate, where they are held
        assert time.monotonic() < deadline, "a worker never began"
        time.sleep(0.01)

    def interrupt() -> bool:
        raise KeyboardInterrupt

    try:
        with pytest.raises(KeyboardInterrupt):
            line.serve(until=interrupt)
    finally:
        line.close()  # the run's last step, however the run ended

    assert sorted(ends.stopped) == sorted([taking.threads[1], taking.threads[2]])
    assert sorted(ends.let) == sorted(ends.stopped)
    assert threading.active_count() == before
