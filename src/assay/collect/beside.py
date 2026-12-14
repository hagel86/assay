"""A validation's runs of C beside its runs of B, whatever runner the validation is given.

A validation asks its runner for a smoke run (A), then so many runs of B and as many of C.
What it is given here stands between it and that runner. For every run of B it asks for, a
run of C of the same number is set going on another thread, in the tree of C — while the
run's budget of test containers has one to spare — and asked for a run of C, this hands
back that run's answer on the thread that asked, with what it printed before it. So the
runs of C are over about when the runs of B are, and nothing of what decides a verdict
changes: the same code reads the same answers in the same order, and a run that raised
raises again on the thread that asked for it.

The thread that asks is the one that renews the lease: it renews before each container it
starts, and that renewal covers the run set beside that start. A run of C never gets a
renewal of its own.

A validation that ends among its runs of B has had runs of C made for nothing — none
further than its own runs of B — and one still going is stopped: when the validation raises,
and before the next validation's smoke run.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Protocol, runtime_checkable

from assay.collect.containers import ContainerBudget
from assay.collect.validation import ReportFileRunner

# How the pipeline names the tree of C, beside the tree of B.
WITH_FIX = "with_fix"


class _Runner(Protocol):
    """What this asks of the runner it stands before: ``renew`` and ``start`` on the thread
    that asks for a run."""

    def renew(self) -> None: ...

    def start(
        self,
        image_digest: str,
        tree: Path,
        test_cmd: Sequence[str],
        timeout: timedelta,
        *,
        report_path: str | None = None,
        on_output: Callable[[str], None] | None = None,
    ) -> tuple[int, str]: ...


@runtime_checkable
class _Stoppable(Protocol):
    """The runner that makes containers, which can end a run going on a thread."""

    def stop(self, thread: int) -> None: ...

    def unstop(self, thread: int) -> None: ...


def ends_of(containers: object) -> tuple[Callable[[int], None], Callable[[int], None]]:
    """What ends a run going on a thread of the runner ``containers``, which makes them,
    and what lets that thread start runs again once it has ended."""
    assert isinstance(containers, _Stoppable)
    return containers.stop, containers.unstop


@dataclass
class _Run:
    """One run of C set beside a run of B: what it takes, and how it answered."""

    image_digest: str
    tree: Path
    test_cmd: Sequence[str]
    timeout: timedelta
    report_path: str | None
    taken: bool = False  # by the thread beside
    for_the_asker: bool = False  # the thread that asks for it makes it, and all after it
    output: list[str] = field(default_factory=list)
    answer: tuple[int, str] | None = None
    error: BaseException | None = None
    done: threading.Event = field(default_factory=threading.Event)


class _SideLane:
    """The runs of C one validation asks for, made in their order on a thread beside the
    validation's, one run at a time."""

    def __init__(
        self,
        runner: _Runner,
        budget: ContainerBudget,
        stop: Callable[[int], None],
        unstop: Callable[[int], None],
    ) -> None:
        self._runner = runner
        self._budget = budget
        self._stop = stop
        self._unstop = unstop
        self._runs: list[_Run] = []
        self._thread: threading.Thread | None = None
        self._ended = threading.Event()  # set by stop: nothing more is taken beside
        self._lock = threading.Lock()

    def ask(self, run: _Run) -> None:
        """Make ``run`` beside, after those asked for before it."""
        with self._lock:
            self._runs.append(run)
            if self._thread is None:  # no thread is at the lane: one comes for the runs asked
                self._thread = threading.Thread(target=self._go)
                self._thread.start()

    def hand_back(
        self, number: int, on_output: Callable[[str], None] | None
    ) -> tuple[int, str] | None:
        """The answer of the run ``number`` asked for, when the thread beside took it: waited
        for, and handed back on the calling thread with what it printed first. None when the
        thread beside did not take it: the caller makes it, and every run asked for after
        it, so the runs of C keep their order in the one tree."""
        with self._lock:
            asked = number - 1  # where it is among the runs asked for, from none
            run = self._runs[asked] if number <= len(self._runs) else None
            if run is None or not run.taken:
                for later in self._runs[asked:]:
                    later.for_the_asker = True
                return None
        run.done.wait()
        if on_output is not None:
            for line in run.output:
                on_output(line)
        if run.error is not None:
            raise run.error
        assert run.answer is not None  # a run that ended with no error has its answer
        return run.answer

    def _take(self) -> _Run | None:
        """The next run asked for and not taken, with a container to spare for it; None when
        there is none, or the lane was stopped. Then this thread is done with the lane: the
        next run asked for brings another, so none is left behind a thread on its way out."""
        with self._lock:
            run = next((one for one in self._runs if not one.taken and not one.for_the_asker), None)
            if not self._ended.is_set() and run is not None and self._budget.try_take():
                run.taken = True
                return run
            self._thread = None
            return None

    def _go(self) -> None:
        while True:
            run = self._take()
            if run is None:
                return
            try:
                run.answer = self._runner.start(
                    run.image_digest,
                    run.tree,
                    run.test_cmd,
                    run.timeout,
                    report_path=run.report_path,
                    on_output=run.output.append,
                )
            except BaseException as error:  # it reaches the thread that asks for the run
                run.error = error
            finally:
                run.done.set()
                self._budget.give_back()

    @property
    def ended(self) -> bool:
        """Whether the lane was stopped: nothing more is taken beside it, and a run it was
        making has ended — or is being ended — when :meth:`stop` returns."""
        return self._ended.is_set()

    def stop(self) -> None:
        """No more runs beside: the one going is stopped, and has ended when this returns."""
        with self._lock:
            self._ended.set()
            thread = self._thread
            going = [one for one in self._runs if one.taken and not one.done.is_set()]
        if thread is None or not going:
            return
        assert thread.ident is not None  # a thread that has started a run has its number
        self._stop(thread.ident)
        going[0].done.wait()
        self._unstop(thread.ident)


def _fix_beside(tree: Path) -> Path:
    """The tree of C beside a tree of B, as the pipeline lays a candidate's trees out."""
    return tree.parent / WITH_FIX


class Beside(ReportFileRunner):
    """What a validation is given as its runner, around the runner that renews the lease and
    makes containers. It has the call of a runner that reads a run's report from a file.

    A validation is told by its runs. The first is its smoke run, asked for in the tree
    of the base, and its tree is kept: until a run of B names the validation's two trees,
    a run in any other tree is the first of B. For every run then asked for in B's tree, a
    run is set beside in the tree that ``c_of`` names for it, C's, and the runs asked for
    in C's tree are handed the answers of those. A run in a tree that is none of the three
    begins the next validation.

    A run of B or of C may raise and the validation go on — a run that left no report file
    is one the other runs of its state decide over — so the trees are kept through a raise,
    and the validation's container with them: it is let go when the validation ends, by the
    next validation's smoke run or before the lease is. A smoke run that raises ends its
    validation before any run of B: that one is forgotten, and its container let go.
    """

    def __init__(
        self,
        runner: _Runner,
        budget: ContainerBudget,
        *,
        c_of: Callable[[Path], Path],
        stop: Callable[[int], None],
        unstop: Callable[[int], None],
    ) -> None:
        self._runner = runner
        self._budget = budget
        self._c_of = c_of
        self._stop = stop
        self._unstop = unstop
        # Set while the validation going holds a container of the run's budget. An event and
        # not a flag: it is asked by its truth alone, and of a flag set to False the generator
        # makes a mutant that no test could tell from it.
        self._held = threading.Event()
        self._forget()

    def _forget(self) -> None:
        """No validation is going, and none of one's trees is known: the next run asked for,
        whatever its tree, begins a validation."""
        self._lane: _SideLane | None = None
        self._base: Path | None = None
        self._tests: Path | None = None
        self._fix: Path | None = None
        self._of_c = 0

    @classmethod
    def around(cls, runner: _Runner, budget: ContainerBudget, containers: object) -> Beside:
        """A :class:`Beside` before ``runner``, for the pipeline's trees. ``containers`` is
        the runner that makes the containers, and it can stop a run going on a thread
        (:class:`_Stoppable`)."""
        stop, unstop = ends_of(containers)
        return cls(runner, budget, c_of=_fix_beside, stop=stop, unstop=unstop)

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
        of_a_tree = tree == self._tests or tree == self._fix
        smoke = (
            self._base is None or tree == self._base or (self._tests is not None and not of_a_tree)
        )
        if smoke:  # a validation begins with its smoke run
            self.stop()
            self._budget.take()  # the validation's own container, for as long as it goes
            self._held.set()
            self._forget()
            self._lane = _SideLane(self._runner, self._budget, self._stop, self._unstop)
            self._base = tree
        lane = self._lane
        assert lane is not None
        of_c = tree == self._fix
        try:
            if of_c:
                self._of_c += 1
                answer = lane.hand_back(self._of_c, on_output)
                if answer is not None:
                    return answer
            self._runner.renew()
            if not smoke and not of_c:  # a run of B: a run of C goes beside it
                if self._fix is None:
                    self._tests, self._fix = tree, self._c_of(tree)
                lane.ask(_Run(image_digest, self._fix, test_cmd, timeout, report_path))
            return self._runner.start(
                image_digest, tree, test_cmd, timeout, report_path=report_path, on_output=on_output
            )
        except BaseException:
            if smoke:
                # Its smoke run raised: the validation is over before it began. Nothing more
                # goes beside, its container is let go, and nothing tells its trees.
                self.stop()
                self._forget()
            else:
                # A run of B or of C raised: the validation may go on, and nothing more goes
                # beside it. Its container is its own until the validation ends.
                lane.stop()
            raise

    def stop(self) -> None:
        """The validation's container is let go, and nothing of it goes on beside: the run
        going beside is stopped, and has ended when this returns. A validation already
        stopped has let its container go; nothing is let go twice.

        The lane stays where it is, stopped: a validation that asks for more after this —
        one ended from another thread, still in its runs — is handed back nothing by it and
        sets nothing beside, until the renewal before its next container ends it."""
        lane = self._lane
        if lane is not None and not lane.ended:
            lane.stop()
        if self._held.is_set():
            self._held.clear()
            self._budget.give_back()
