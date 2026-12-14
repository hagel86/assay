"""A source's candidates taken together, each on a thread of its own, with every write to
the catalog and to the journal made by the thread that lists.

The thread that lists keeps the order the listing gives. It hands each candidate to a
worker when one is free, and takes the candidates back as they end — in the listing's
order, and only up to the first one still going. So the run's result, the watermark and
the journal's pages move over a candidate only once every candidate before it has ended,
and a crash, an interrupt, a lost lease or a limit on the run leaves the rest to the next
run, as it does when candidates are taken one after another.

A worker is given the catalog and the journal *handed*: a call on either is run by the
thread that lists, which serves them while it waits for a worker to be free, and the
worker waits for what it answers or raises. However many workers go, one thread writes.

With one candidate at a time no other thread is started: the candidate is taken where it
is handed, with the run's own catalog and journal.
"""

from __future__ import annotations

import inspect
import queue
import threading
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

from assay.sources.base import PullRequest

# What taking a candidate comes back with: the task id of the record it earned, if any,
# and the ``(task id, code)`` of every decision it wrote.
Answer = tuple[str | None, list[tuple[str, str]]]
Take = Callable[[PullRequest, Any, Any], Answer]


class Ended(Exception):
    """The run is ending: nothing more is done for the worker that asked, and the
    candidate it was taking is not the run's."""


@dataclass
class _Ask:
    """One call a worker handed over, with what it came to."""

    function: Callable[..., Any]
    args: tuple[Any, ...]
    kwargs: dict[str, Any]
    done: threading.Event = field(default_factory=threading.Event)
    answer: Any = None
    error: BaseException | None = None


@dataclass
class _Place:
    """A listed pull's place in the line, and how its candidate ended."""

    pull: PullRequest
    known: bool = False  # the catalog knows it already: nothing was taken
    answer: Answer | None = None
    error: BaseException | None = None
    done: threading.Event = field(default_factory=threading.Event)


class Owner:
    """The thread that lists. It runs what the workers hand it while it waits for them,
    and each worker waits for its call's answer."""

    def __init__(self) -> None:
        self.thread = threading.get_ident()
        self._asks: queue.Queue[_Ask | None] = queue.Queue()  # a call, or None: something changed
        self.ending = threading.Event()  # set once nothing more is done for a worker

    def call(self, function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """``function(*args, **kwargs)`` on this thread; a worker that asks waits for it."""
        if threading.get_ident() == self.thread:
            return function(*args, **kwargs)
        if self.ending.is_set():
            raise Ended() from None
        ask = _Ask(function, args, kwargs)
        self._asks.put(ask)
        ask.done.wait()
        if ask.error is not None:
            raise ask.error
        return ask.answer

    def wake(self) -> None:
        """Tell the thread that lists, where it waits for something to change, that
        something has."""
        self._asks.put(None)

    def serve(self, until: Callable[[], bool]) -> None:
        """Run what the workers hand over until ``until`` holds. It is asked whenever
        something changes: a call comes in, or a worker says it is free or has failed."""
        while not until():
            item = self._asks.get()
            if not isinstance(item, _Ask):
                continue
            try:
                if self.ending.is_set():  # asked for before the run began ending: not run now
                    raise Ended() from None
                item.answer = item.function(*item.args, **item.kwargs)
            except Exception as error:  # it reaches the worker that asked
                item.error = error
            except BaseException as error:  # an interrupt is the run's own: it ends the serving
                item.error = error  # and is the answer the worker's call gets
                raise
            finally:
                item.done.set()


class Handed:
    """What a worker is given in place of the catalog or the journal. A call is run by
    :class:`Owner` and the worker waits for it; an attribute's value is read there too."""

    def __init__(self, real: object, owner: Owner) -> None:
        self._real = real
        self._owner = owner

    def __getattr__(self, name: str) -> Any:
        try:
            found = inspect.getattr_static(self._real, name)
        except AttributeError:
            found = getattr(self._real, name)  # made on ask, as a double's are
        if not callable(found):
            return self._owner.call(getattr, self._real, name)
        return lambda *args, **kwargs: self._owner.call(getattr(self._real, name), *args, **kwargs)


class Together:
    """The line of one source's candidates: handed to workers in the listing's order and
    taken back in it.

    ``at_once`` candidates are in a worker's hands at the most; with one, each is taken
    on the thread that hands it over, before :meth:`take` returns. ``take`` is what takes
    one candidate: called with the pull and the catalog and the journal it is to use.
    ``ends`` is what ends every run going on a worker's thread and what lets that thread
    start runs again once it has ended; None under a runner that cannot, and then nothing
    can be ended before its time box.
    """

    def __init__(
        self,
        at_once: int,
        *,
        catalog: Any,
        journal: Any,
        take: Take,
        ends: tuple[Callable[[int], None], Callable[[int], None]] | None,
    ) -> None:
        if at_once < 1:
            raise ValueError(f"candidates are taken together by at least one worker, not {at_once}")
        self._at_once = at_once
        self._owner = Owner()
        self._catalog: Any = catalog
        self._journal: Any = journal
        if at_once > 1:  # a worker writes through the thread that lists
            self._catalog = Handed(catalog, self._owner)
            self._journal = None if journal is None else Handed(journal, self._owner)
        self._take = take
        self._ends = ends
        self._places: deque[_Place] = deque()
        self._waiting: queue.SimpleQueue[_Place | None] = queue.SimpleQueue()
        self._threads: list[threading.Thread] = []
        self._free = at_once  # workers without a candidate
        self._running: set[int] = set()  # the threads with one
        self._lock = threading.Lock()

    def known(self, pull: PullRequest) -> None:
        """A pull the catalog knows already: it takes its place in the line, ended."""
        self._places.append(_Place(pull, known=True))

    def take(self, pull: PullRequest) -> bool:
        """Hand ``pull`` to a worker, waiting for one to be free and serving the workers
        meanwhile. False when nothing more is taken — a candidate has failed, or the line is
        closed — and then this pull is not taken either."""
        place = _Place(pull)
        self._places.append(place)
        if self._at_once == 1:
            self._go(place)
            return True
        if self._owner.ending.is_set():  # closed: nothing more is taken
            return False
        if not self._threads:
            self._start()
        self._owner.serve(until=lambda: self._failed() is not None or self._free > 0)
        if self._failed() is not None:  # a candidate in flight has failed: none more is taken
            return False
        with self._lock:
            self._free -= 1
        self._waiting.put(place)
        return True

    def _failed(self) -> _Place | None:
        """The first candidate in the line that failed of itself and has ended. One ended
        because the run began ending is no failure of its own; a failure ends the run
        wherever in the line it stands."""
        return next(
            (
                place
                for place in self._places
                if place.error is not None
                and not isinstance(place.error, Ended)
                and place.done.is_set()
            ),
            None,
        )

    def serve(self, until: Callable[[], bool]) -> None:
        """Run what the workers hand over until ``until`` holds: for the thread that lists
        whenever it waits for something a worker does. It is asked each time a worker hands
        a call over, ends one, or says it is free."""
        self._owner.serve(until=until)

    def settled(self) -> Iterator[_Place]:
        """The line's ended front, in the listing's order, up to the first candidate still
        going — or ended when the run began ending, which is not the run's to move over.
        What the first failed candidate raised is raised here: when the line comes to it,
        or when it can move no further."""
        while self._places:
            place = self._places[0]
            if place.known or (place.done.is_set() and place.error is None):
                self._places.popleft()
                yield place
                continue
            # Still going, or ended when the run began ending: from here nothing is the
            # run's to move over.
            failed = self._failed()
            if failed is not None:
                error = failed.error
                assert error is not None
                raise error
            return

    def wait(self) -> None:
        """Every candidate handed over has ended, when this returns. One that failed has
        ended the others, their runs stopped, since nothing more will be taken."""
        self._owner.serve(until=lambda: self._failed() is not None or self._free == self._at_once)
        self.close()

    def close(self) -> None:
        """Nothing more is taken, and nothing goes on: the runs going on are ended, and
        every worker has ended when this returns. Each thread is let start runs again."""
        self._owner.ending.set()
        with self._lock:
            going = list(self._running)
        if self._ends is not None:
            for thread in going:
                self._ends[0](thread)
        self._owner.serve(until=lambda: not self._running)
        if self._ends is not None:
            for thread in going:
                self._ends[1](thread)
        for _worker in self._threads:
            self._waiting.put(None)
        for worker in self._threads:
            worker.join()

    def _start(self) -> None:
        """The workers."""
        for _ in range(self._at_once):
            thread = threading.Thread(target=self._work, daemon=True)
            self._threads.append(thread)
            thread.start()

    def _go(self, place: _Place) -> None:
        try:
            place.answer = self._take(place.pull, self._catalog, self._journal)
        except BaseException as error:
            place.error = error
        finally:
            place.done.set()
            self._owner.wake()

    def _work(self) -> None:
        while True:
            place = self._waiting.get()
            if place is None:
                return
            thread = threading.get_ident()
            with self._lock:
                self._running.add(thread)
            try:
                self._go(place)
            finally:
                with self._lock:
                    self._running.discard(thread)
                    self._free += 1
                self._owner.wake()
