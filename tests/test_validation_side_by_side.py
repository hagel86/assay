"""A candidate's runs of C beside its runs of B (``concurrency.containers``).

The validation decides with the same code whether its test containers run one after another
or two at a time: what runs beside is a wrapper around the runner it is given. For every
run of B the validation asks for, a run of C of the same number is set going on another
thread, in the tree of C; asked for a run of C, the wrapper hands back that run's answer.
Here every path a validation can take is run both ways over one runner that answers each
run by its state and number, and the two must come out the same: the verdict, and every
run a rejection keeps with what that run answered. What may differ is only which
containers were started — a run of C that the one-at-a-time validation never asks for may
have been made for nothing, and no run of C before the run of B of its number was asked.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from test_validation import (
    ALL_PASS,
    CMD,
    DIGEST,
    FIVE,
    FOUR,
    THREE,
    TIMEOUT,
    TREES,
    TWO,
    TWO_FAIL,
    ran,
)

from assay.collect.validation import (
    Rejected,
    ReportFileMissing,
    RunnerInstallError,
    RunnerTimeout,
    Trees,
    Validated,
    validate,
)

RunResult = tuple[int, str]
Answer = RunResult | Exception
C_PASS = {**ALL_PASS, FIVE: "failed"}  # the fix turns ONE and TWO green
FLAKY_IN_B = [
    ran(TWO_FAIL),
    ran({**TWO_FAIL, "tests/test_a.py::test_one": "passed"}),
    ran(TWO_FAIL),
]
FLAKY_IN_C = [ran(C_PASS), ran({**C_PASS, "tests/test_a.py::test_two": "failed"}), ran(C_PASS)]
CRASH = OSError("the daemon is gone")
READ_NONE = json.dumps({"tests": [{"outcome": "passed"}]})  # a report no test of can be read
TWICE_NAMED = (
    1,
    json.dumps(
        {"tests": [{"nodeid": TWO, "outcome": "passed"}, {"nodeid": TWO, "outcome": "passed"}]}
    ),
)


def whole(a: Answer, b: Answer, c: Answer, runs: int = 3) -> list[Answer]:
    """A one-at-a-time validation's list of answers: A once, then B and C ``runs`` times."""
    return [a, *([b] * runs), *([c] * runs)]


def answers(per_state: Sequence[Answer], runs: int = 3) -> dict[tuple[str, int], Answer]:
    return {
        **{("A", number + 1): answer for number, answer in enumerate(per_state[:1])},
        **{("B", number + 1): answer for number, answer in enumerate(per_state[1 : 1 + runs])},
        **{("C", number + 1): answer for number, answer in enumerate(per_state[1 + runs :])},
    }


SCENARIOS: dict[str, tuple[list[Answer], dict[str, object]]] = {
    "validated": (whole(ran(ALL_PASS), ran(TWO_FAIL), ran(C_PASS)), {}),
    "flaky in B": ([ran(ALL_PASS), *FLAKY_IN_B, *([ran(C_PASS)] * 3)], {}),
    "flaky in C": ([ran(ALL_PASS), *([ran(TWO_FAIL)] * 3), *FLAKY_IN_C], {}),
    "a flake pruned": (
        [ran(ALL_PASS), *([ran(TWO_FAIL)] * 3), *FLAKY_IN_C],
        {"flake_policy": "test"},
    ),
    "a regression": (whole(ran(ALL_PASS), ran(TWO_FAIL), ran({**C_PASS, THREE: "failed"})), {}),
    "an abnormal transition": (
        whole(ran(ALL_PASS), ran(TWO_FAIL), ran({**C_PASS, FOUR: "skipped"})),
        {},
    ),
    "nothing fails before the fix": (whole(ran(ALL_PASS), ran(ALL_PASS), ran(C_PASS)), {}),
    "an install failure in B": (
        [ran(ALL_PASS), ran(TWO_FAIL), RunnerInstallError("no docker"), *([ran(TWO_FAIL)] * 4)],
        {},
    ),
    "a timeout in B": (
        [ran(ALL_PASS), ran(TWO_FAIL), ran(TWO_FAIL), RunnerTimeout("over the box")],
        {},
    ),
    "a timeout in C": (
        [ran(ALL_PASS), *([ran(TWO_FAIL)] * 3), ran(C_PASS), RunnerTimeout("over the box")],
        {},
    ),
    "one run of C reports nothing": (
        [
            ran(ALL_PASS),
            *([ran(TWO_FAIL)] * 3),
            ReportFileMissing("/tmp/report.json", 1, "boom"),
            ran(C_PASS),
            ran(C_PASS),
        ],
        {},
    ),
    "every run of B reports nothing": (
        [ran(ALL_PASS), *([(1, "nothing here")] * 3), *([ran(C_PASS)] * 3)],
        {},
    ),
    "one run of C reports no test case": (
        [ran(ALL_PASS), *([ran(TWO_FAIL)] * 3), (1, "{{{ not a report"), ran(C_PASS), ran(C_PASS)],
        {},
    ),
    "a report of C that cannot be read": (
        [ran(ALL_PASS), *([ran(TWO_FAIL)] * 3), ran(C_PASS), (1, READ_NONE), *([ran(C_PASS)] * 3)],
        {},
    ),
    "a report of B that cannot be read": (
        [ran(ALL_PASS), ran(TWO_FAIL), (0, READ_NONE), *([ran(TWO_FAIL)] * 4)],
        {},
    ),
    "a report of C names a test twice": (
        [ran(ALL_PASS), *([ran(TWO_FAIL)] * 3), TWICE_NAMED, *([ran(C_PASS)] * 3)],
        {},
    ),
    "the base run times out": (
        [RunnerTimeout("over the box"), *([ran(TWO_FAIL)] * 3), *([ran(C_PASS)] * 3)],
        {},
    ),
    "the base run reports nothing": (
        [
            ReportFileMissing("/tmp/report.json", 1, ""),
            *([ran(TWO_FAIL)] * 3),
            *([ran(C_PASS)] * 3),
        ],
        {},
    ),
    "with build_failure_as_fail": (
        whole(ran(ALL_PASS), ran(TWO_FAIL), ran(C_PASS)),
        {"build_failure_as_fail": True},
    ),
    "one repeat": (whole(ran(ALL_PASS), ran(TWO_FAIL), ran(C_PASS), runs=1), {"flake_runs": 1}),
}
CRASHES: dict[str, list[Answer]] = {
    "a run of C crashes": [ran(ALL_PASS), *([ran(TWO_FAIL)] * 3), ran(C_PASS), CRASH],
    "a run of B crashes": [ran(ALL_PASS), CRASH, *([ran(TWO_FAIL)] * 3)],
    "the base run crashes": [CRASH, *([ran(TWO_FAIL)] * 3), *([ran(C_PASS)] * 3)],
}


@dataclass
class Run:
    state: str
    number: int
    began: float
    ended: float | None = None
    thread: int = 0
    image: str = ""  # what the run was asked with: the image, the command, the time box
    command: tuple[str, ...] = ()
    box: timedelta = timedelta(0)
    report: str | None = None  # and the report file to read, where one was named
    raised: bool = False  # the run raised instead of answering


@dataclass
class _Clock:
    tick: int = 0


KILLED = (137, "")  # what docker answers for a container that was killed


class ByState:
    """A test runner that answers each run by its state and number, never by the order the
    calls come in, and keeps when each began and ended, on which thread, and what each was
    asked with. ``gate``, when given, is called inside each run before it answers;
    ``renew_hook`` where the pipeline's runner renews its lease, before each container the
    caller asks for starts. It has the calls the pipeline's runner has beside ``run``:
    ``renew`` and ``start`` to renew and to start a run where the caller is, ``stop`` and
    ``unstop`` for a run going on another thread."""

    __test__ = False

    def __init__(
        self,
        answers: Mapping[tuple[str, int], Answer],
        gate: Callable[[str, int], None] | None = None,
        renew_hook: Callable[[], None] | None = None,
    ) -> None:
        self.answers = answers
        self.gate = gate
        self.renew_hook = renew_hook
        self.runs: list[Run] = []
        self.threads: set[int] = set()
        self.active = 0
        self.most_at_once = 0
        self.stops: list[int] = []  # the threads it was told to stop, in order
        self.halt = threading.Event()  # set by a stop: what waits for it goes on
        self._stopped: set[int] = set()
        self._going: set[int] = set()
        self._clock = _Clock()
        self._lock = threading.Lock()

    def run(
        self,
        image_digest: str,
        tree: Path,
        test_cmd: Sequence[str],
        timeout: timedelta,
        *,
        report_path: str | None = None,
        on_output: Callable[[str], None] | None = None,
    ) -> RunResult:
        _ = on_output
        state = {TREES.base: "A", TREES.with_tests: "B", TREES.with_fix: "C"}[tree]
        run = self._begin(state, (image_digest, tuple(test_cmd), timeout, report_path))
        if run is None:  # told to stop before it began: as a killed container answers
            return KILLED
        try:
            if self.gate is not None:
                self.gate(state, run.number)
            answer = self.answers[(state, run.number)]
            if isinstance(answer, Exception):
                run.raised = True
                raise answer
            return answer
        finally:
            with self._lock:
                self._clock.tick += 1
                run.ended = self._clock.tick
                self.active -= 1
                self._going.discard(threading.get_ident())

    def _begin(
        self, state: str, asked: tuple[str, tuple[str, ...], timedelta, str | None]
    ) -> Run | None:
        with self._lock:
            thread = threading.get_ident()
            if thread in self._stopped:
                return None
            self._clock.tick += 1
            number = 1 + sum(1 for other in self.runs if other.state == state)
            run = Run(state, number, self._clock.tick, thread=thread)
            run.image, run.command, run.box, run.report = asked
            self.runs.append(run)
            self.threads.add(thread)
            self._going.add(thread)
            self.active += 1
            self.most_at_once = max(self.most_at_once, self.active)
            return run

    def renew(self) -> None:
        if self.renew_hook is not None:
            self.renew_hook()

    def start(
        self,
        image_digest: str,
        tree: Path,
        test_cmd: Sequence[str],
        timeout: timedelta,
        *,
        report_path: str | None = None,
        on_output: Callable[[str], None] | None = None,
    ) -> RunResult:
        return self.run(
            image_digest, tree, test_cmd, timeout, report_path=report_path, on_output=on_output
        )

    def stop(self, thread: int) -> None:
        """As the docker runner's: the run going on ``thread`` has ended when this returns,
        and none starts there until the thread is unstopped."""
        with self._lock:
            self.stops.append(thread)
            self._stopped.add(thread)
        self.halt.set()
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


def validate_with(
    runner: ByState, at_once: int | None = None, budget: object | None = None, **more: object
) -> object:
    """The validation's verdict over ``runner``. With neither ``at_once`` nor a ``budget``
    shared with other validations, it is the validation as it was, one container at a time;
    with one of them, the runs of C go beside the runs of B in a run of that many
    containers. What it raised comes back in the verdict's place."""
    try:
        flake_runs = cast(int, more.pop("flake_runs", 3))
        if at_once is None and budget is None:
            return validate(
                runner,  # type: ignore[arg-type]
                image_digest=DIGEST,
                trees=TREES,
                test_cmd=CMD,
                timeout=TIMEOUT,
                flake_runs=flake_runs,
                **more,  # type: ignore[arg-type]
            )
        from assay.collect.beside import Beside
        from assay.collect.containers import ContainerBudget

        beside = Beside(
            runner,
            budget if budget is not None else ContainerBudget(at_once),  # type: ignore[arg-type]
            c_of=lambda _tree: TREES.with_fix,
            stop=runner.stop,
            unstop=runner.unstop,
        )
        try:
            return validate(
                beside,
                image_digest=DIGEST,
                trees=TREES,
                test_cmd=CMD,
                timeout=TIMEOUT,
                flake_runs=flake_runs,
                **more,  # type: ignore[arg-type]
            )
        finally:
            beside.stop()
    except Exception as error:
        return error


def both_ways(
    table: Mapping[tuple[str, int], Answer], **kwargs: Any
) -> tuple[object, ByState, object, ByState]:
    one, beside = ByState(table), ByState(table)
    first = validate_with(one, **kwargs)
    second = validate_with(beside, at_once=4, **kwargs)
    return first, one, second, beside


def validate_over(runner: ByState, budget: object) -> object:
    """The validation's verdict over ``runner`` beside the runs of other validations in the
    same ``budget``; or what it raised."""
    try:
        return validate_with(runner, budget=budget)
    except Exception as error:
        return error


def only_the_same(second: ByState, first: ByState) -> None:
    """The runs made beside were the runs made one at a time, each once, and runs of C no
    further than the runs of B asked for."""
    expected = made(first)
    found = made(second)
    assert len(found) == len(set(found)), found
    assert sorted(expected) == sorted(entry for entry in found if entry in set(expected))
    spare = [entry for entry in found if entry not in set(expected)]
    asked = {number for state, number in expected if state == "B"}
    assert all(state == "C" and number in asked for state, number in spare), spare
    assert all(run.ended is not None for run in (*first.runs, *second.runs))


def same(second: object, first: object) -> bool:
    if isinstance(first, Exception) or isinstance(second, Exception):
        return type(second) is type(first) and str(second) == str(first)
    if isinstance(first, Rejected) and isinstance(second, Rejected):
        return second == first and second.runs == first.runs
    return second == first


def made(runner: ByState) -> list[tuple[str, int]]:
    return [(run.state, run.number) for run in runner.runs]


@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
def test_every_path_comes_out_the_same_with_c_beside_b_as_one_after_another(
    scenario: str,
) -> None:
    per_state, kwargs = SCENARIOS[scenario]
    table = answers(per_state, runs=cast(int, kwargs.get("flake_runs", 3)))

    first, one, second, beside = both_ways(table, **kwargs)

    assert same(second, first), (first, second)
    only_the_same(beside, one)


@pytest.mark.parametrize("scenario", sorted(CRASHES))
def test_a_crash_reaches_the_caller_the_same_from_either_path(scenario: str) -> None:
    # A run that raises raises on the thread that asked for it, wherever its container ran.
    table = answers(CRASHES[scenario])

    first, one, second, beside = both_ways(table)

    assert same(second, first), (first, second)
    only_the_same(beside, one)


def test_c_s_runs_really_are_made_beside_b_s() -> None:
    # Every run of B waits until the run of C of its number is going too, so the validation
    # ends only if each pair really runs together — and never more than those two at once.
    # The runs of C keep their order, one at a time on a thread beside the validation's:
    # the third can begin only once the first two have ended, and it begins while the third
    # run of B is still going, so the whole of C ran beside the runs of B.
    waits = {number: threading.Barrier(2, timeout=20) for number in (1, 2, 3)}
    table = answers(whole(ran(ALL_PASS), ran(TWO_FAIL), ran(C_PASS)))

    def together(state: str, number: int) -> None:
        if state in "BC":
            waits[number].wait()

    runner = ByState(table, gate=together)

    outcome = validate_with(runner, at_once=4)

    assert isinstance(outcome, Validated)
    assert runner.most_at_once == 2
    assert sorted(made(runner)) == [
        ("A", 1),
        ("B", 1),
        ("B", 2),
        ("B", 3),
        ("C", 1),
        ("C", 2),
        ("C", 3),
    ]
    runs = {(run.state, run.number): run for run in runner.runs}
    for number in (1, 2, 3):
        # Each run of C was going while the run of B of its number was.
        before, after = runs[("B", number)], runs[("C", number)]
        assert before.ended is not None and after.ended is not None
        assert max(before.began, after.began) < min(before.ended, after.ended)
    on_the_side = {runs[("C", number)].thread for number in (1, 2, 3)}
    assert threading.get_ident() not in on_the_side  # never on the validation's own thread


def test_the_order_the_gates_need_is_kept() -> None:
    runner = ByState(answers(whole(ran(ALL_PASS), ran(TWO_FAIL), ran(C_PASS))))

    validate_with(runner, at_once=4)

    runs = {(run.state, run.number): run for run in runner.runs}
    base = runs[("A", 1)]
    assert base.ended is not None
    for state in "BC":
        for number in (1, 2, 3):
            # A is the smoke run: nothing of B or C starts before it has ended.
            assert runs[(state, number)].began > base.ended
            # A state's repeats keep their order, in the one tree: each sees what the run
            # before it left there.
            if number > 1:
                before = runs[(state, number - 1)]
                assert before.ended is not None
                assert runs[(state, number)].began > before.ended


def test_one_container_at_a_time_is_the_validation_of_before() -> None:
    table = answers(whole(ran(ALL_PASS), ran(TWO_FAIL), ran(C_PASS)))
    one, beside = ByState(table), ByState(table)

    first = validate_with(one)
    second = validate_with(beside, at_once=1)

    assert same(second, first)
    assert (
        made(beside)
        == made(one)
        == [
            ("A", 1),
            ("B", 1),
            ("B", 2),
            ("B", 3),
            ("C", 1),
            ("C", 2),
            ("C", 3),
        ]
    )
    assert beside.most_at_once == 1
    assert beside.threads == {threading.get_ident()}


def test_a_second_container_comes_from_the_run_s_budget_and_goes_back_to_it() -> None:
    # Two validations share a budget of two. While the first keeps a run of C beside its
    # runs of B it holds both containers, and the second cannot so much as start its smoke
    # run; once the run of C ends a container is free and the second goes on. Whatever the
    # two then take beside, every container is back in the budget when both have ended.
    try:
        from assay.collect.containers import ContainerBudget

        budget = ContainerBudget(2)
    except Exception as error:  # no budget of containers yet
        pytest.fail(f"a run's budget of two containers: {error!r}")
    table = answers(whole(ran(ALL_PASS), ran(TWO_FAIL), ran(C_PASS)))
    c_going = threading.Event()
    both_going = threading.Event()
    let_c_finish = threading.Event()
    first_runner = ByState(table)
    second_runner = ByState(table)

    def first_gate(state: str, number: int) -> None:
        if (state, number) == ("C", 1):
            c_going.set()
            assert let_c_finish.wait(20)
        elif (state, number) == ("B", 1):
            assert c_going.wait(20)
            assert first_runner.active == 2
            both_going.set()

    first_runner.gate = first_gate
    verdicts: dict[str, object] = {}

    def first() -> None:
        verdicts["first"] = validate_over(first_runner, budget)

    def second() -> None:
        verdicts["second"] = validate_over(second_runner, budget)

    # Daemon threads: one left going by a fault fails the test below, and never the session's end.
    opening = threading.Thread(target=first, daemon=True)
    opening.start()
    try:
        assert both_going.wait(20)
        assert budget.free == 0
        later = threading.Thread(target=second, daemon=True)
        later.start()
        # The second validation waits for a container: nothing of it has begun.
        time.sleep(0.2)
        assert made(second_runner) == []
    finally:
        let_c_finish.set()
    opening.join(20)
    later.join(20)

    assert not opening.is_alive() and not later.is_alive()
    assert isinstance(verdicts["first"], Validated)
    assert isinstance(verdicts["second"], Validated)
    assert budget.free == 2
    assert all(run.ended is not None for run in (*first_runner.runs, *second_runner.runs))


def test_the_budget_defaults_from_the_machine_s_processors(monkeypatch: pytest.MonkeyPatch) -> None:
    try:
        from assay.collect.containers import ContainerBudget

        # One container for every two of the machine's processors, and one at least; a
        # machine that does not tell of its processors counts one. A number written in the
        # config is that number; none is no budget.
        monkeypatch.setattr(os, "cpu_count", lambda: 18)
        found: tuple[object, ...] = (
            ContainerBudget.for_the_run(None).permits,
            ContainerBudget.for_the_run(3).permits,
        )
        monkeypatch.setattr(os, "cpu_count", lambda: 3)
        found = (*found, ContainerBudget.for_the_run(None).permits)
        monkeypatch.setattr(os, "cpu_count", lambda: None)
        found = (*found, ContainerBudget.for_the_run(None).permits)
        with pytest.raises(ValueError, match="^a run's budget of containers is at least 1, not 0$"):
            ContainerBudget(0)
    except Exception as error:  # no budget of containers yet
        pytest.fail(f"the budget of a run by the machine's processors: {error!r}")

    assert found == (9, 3, 1, 1)


def test_before_each_container_starts_the_lease_is_renewed_on_the_calling_thread() -> None:
    # The hook is what renews the lease. It runs on the thread that asks for a run, never on
    # the thread of a run set beside another, and no run begins without one: a renewal is
    # made before each start on the asking thread, and covers the run set beside that
    # start. A run whose answer is only handed back starts nothing, and renews nothing.
    # Each pair waits for each other, so every run of C is one the thread beside took.
    waits = {number: threading.Barrier(2, timeout=20) for number in (1, 2, 3)}
    events: list[tuple[str, int]] = []
    lock = threading.Lock()
    caller = threading.get_ident()

    def began(state: str, number: int) -> None:
        with lock:
            events.append(("began", threading.get_ident()))
        if state in "BC":
            waits[number].wait()

    def before_run() -> None:
        with lock:
            events.append(("hook", threading.get_ident()))

    runner = ByState(
        answers(whole(ran(ALL_PASS), ran(TWO_FAIL), ran(C_PASS))),
        gate=began,
        renew_hook=before_run,
    )

    outcome = validate_with(runner, at_once=4)

    assert isinstance(outcome, Validated)
    hooks = [thread for kind, thread in events if kind == "hook"]
    assert hooks == [caller] * 4  # the smoke run, and one before each of the three runs of B
    begins = [thread for kind, thread in events if kind == "began"]
    assert len(begins) == 7
    assert set(begins) == {caller, *runner.threads}
    assert set(begins) != {caller}  # some ran on the thread beside
    # After the first renewal one container starts, and after each of the others two — the
    # run of B and the run of C set beside it — before the next renewal: none is made for
    # nothing, and nothing starts without one.
    started_after = [0]
    for kind, _ in events:
        if kind == "hook":
            started_after.append(0)
        else:
            started_after[-1] += 1
    assert started_after == [0, 1, 2, 2, 2]


class Reporting(ByState):
    """A runner as the pipeline asks it to be when a source names a report file: each run
    hands back what the command printed beside the report it reads from the file, and
    keeps which file each run was asked to read."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.report_files: list[str | None] = []

    def run(
        self,
        image_digest: str,
        tree: Path,
        test_cmd: Sequence[str],
        timeout: timedelta,
        *,
        report_path: str | None = None,
        on_output: Callable[[str], None] | None = None,
    ) -> RunResult:
        self.report_files.append(report_path)
        if on_output is not None:
            on_output(f"printed by the run in {tree.name}")
        return ByState.run(self, image_digest, tree, test_cmd, timeout, report_path=report_path)

    def start(
        self,
        image_digest: str,
        tree: Path,
        test_cmd: Sequence[str],
        timeout: timedelta,
        *,
        report_path: str | None = None,
        on_output: Callable[[str], None] | None = None,
    ) -> RunResult:
        return self.run(
            image_digest, tree, test_cmd, timeout, report_path=report_path, on_output=on_output
        )


@pytest.mark.parametrize("scenario", ["validated", "one run of C reports nothing"])
def test_what_a_run_set_beside_prints_reaches_the_one_who_asked_on_its_own_thread(
    scenario: str,
) -> None:
    # A caller that names a report file may also ask each run for what the command printed,
    # as the run goes. A run of C made beside prints where it is made: its printing is kept,
    # and handed to the caller on its own thread when it asks for that run — before what the
    # run came to, a refusal too — and nothing is printed by the thread beside.
    from assay.collect.beside import Beside
    from assay.collect.containers import ContainerBudget

    per_state, _ = SCENARIOS[scenario]
    runner = Reporting(answers(per_state))
    lines: list[str] = []
    threads: set[int] = set()
    lock = threading.Lock()

    def say(text: str) -> None:
        with lock:
            threads.add(threading.get_ident())
            lines.append(text)

    def ask(tree: Path) -> RunResult:
        return beside.run(DIGEST, tree, CMD, TIMEOUT, report_path="/tmp/report.json", on_output=say)

    beside = Beside(
        runner,
        ContainerBudget(4),
        c_of=lambda _tree: TREES.with_fix,
        stop=runner.stop,
        unstop=runner.unstop,
    )
    # The calls a validation makes: A, three of B, then three of C — the first of which
    # raises where one reports nothing, and the validation refuses there.
    try:
        for tree in [TREES.base, *([TREES.with_tests] * 3)]:
            ask(tree)
        if scenario == "validated":
            for _ in (1, 2, 3):
                ask(TREES.with_fix)
        else:
            with pytest.raises(ReportFileMissing):
                ask(TREES.with_fix)
    finally:
        beside.stop()

    of_c = 3 if scenario == "validated" else 1
    assert lines == [
        "printed by the run in a",
        *(["printed by the run in b"] * 3),
        *(["printed by the run in c"] * of_c),
    ]
    assert threads == {threading.get_ident()}
    # Every run, those made beside included, was asked for the report file with the rest.
    assert len(runner.report_files) >= 5 and set(runner.report_files) == {"/tmp/report.json"}
    assert {run.report for run in runner.runs} == {"/tmp/report.json"}


class _LeaseLost(Exception):
    pass


def test_what_the_renewal_raises_ends_the_validation_with_no_run_left_going() -> None:
    # The lease is found gone before the second run of B would start, while the run of C set
    # beside the first is still going: the validation raises that, and the run of C has been
    # stopped — it was waiting for nothing the validation would ask — before it does.
    hooks = []

    def before_run() -> None:
        hooks.append(1)
        if len(hooks) == 3:
            raise _LeaseLost("the lease is gone")

    runner = ByState(
        answers(whole(ran(ALL_PASS), ran(TWO_FAIL), ran(C_PASS))), renew_hook=before_run
    )

    def wait_to_be_stopped(state: str, number: int) -> None:
        if (state, number) == ("C", 1):
            assert not runner.halt.wait(0.3)  # ended by the stop, not by its own time

    runner.gate = wait_to_be_stopped
    error = validate_with(runner, at_once=4)

    assert isinstance(error, _LeaseLost) and str(error) == "the lease is gone"
    # The third renewal was for the second run of B: it never began.
    assert sorted(made(runner)) == [("A", 1), ("B", 1), ("C", 1)]
    assert all(run.ended is not None for run in runner.runs)
    on_the_side = [run.thread for run in runner.runs if run.state == "C"]
    assert runner.stops == on_the_side  # the run beside was told to stop, and only it
    assert runner.stopped_now == set()  # and its thread let go again


def test_a_run_still_going_beside_is_stopped_when_the_validation_is_stopped() -> None:
    # A validation is stopped while the run of C set beside its last run of B is still going:
    # that run is stopped as the docker runner stops a container, and has ended when stop
    # returns. Nothing of it goes on into the next validation. The runner is made as the
    # pipeline makes it, over the pipeline's layout of trees.
    from assay.collect.beside import Beside
    from assay.collect.containers import ContainerBudget

    laid = Trees(
        Path("/trees/one/base"), Path("/trees/one/with_tests"), Path("/trees/one/with_fix")
    )
    as_tested = {
        laid.base: TREES.base,
        laid.with_tests: TREES.with_tests,
        laid.with_fix: TREES.with_fix,
    }

    class AsLaidOut(ByState):
        """``ByState`` over the pipeline's trees, each answered as the tree it stands for."""

        __test__ = False

        def run(
            self,
            image_digest: str,
            tree: Path,
            test_cmd: Sequence[str],
            timeout: timedelta,
            *,
            report_path: str | None = None,
            on_output: Callable[[str], None] | None = None,
        ) -> RunResult:
            return super().run(
                image_digest,
                as_tested[tree],
                test_cmd,
                timeout,
                report_path=report_path,
                on_output=on_output,
            )

    runner = AsLaidOut(answers(whole(ran(ALL_PASS), ran(TWO_FAIL), ran(C_PASS))))

    def wait_to_be_stopped(state: str, number: int) -> None:
        if (state, number) == ("C", 1):
            assert not runner.halt.wait(5)  # ended by the stop, not by its own time

    runner.gate = wait_to_be_stopped
    beside = Beside.around(runner, ContainerBudget(4), runner)
    beside.run(DIGEST, laid.base, CMD, TIMEOUT)  # a validation's smoke run
    beside.run(DIGEST, laid.with_tests, CMD, TIMEOUT)  # a run of B: a run of C goes beside it
    deadline = time.monotonic() + 10
    while not any(run.state == "C" for run in runner.runs):
        assert time.monotonic() < deadline, "the run beside never began"
        time.sleep(0.01)
    beside.stop()  # the source ends, the validation among its runs of B

    (beside_run,) = [run for run in runner.runs if run.state == "C"]
    assert runner.stops == [beside_run.thread]  # the run beside was told to stop, and only it
    assert beside_run.ended is not None  # and it had ended when stop returned
    assert runner.stopped_now == set()  # its thread let go again


class TwoCandidates:
    """A runner for two validations, one after the other, each in trees of its own: the
    first is ended by its smoke run, which raises; the second is validated. ``gate``, when
    given, is called inside each of the second validation's runs before it answers. It has
    the calls of a runner the pipeline stops a run beside: ``renew``, ``start``, ``stop``
    and ``unstop``."""

    __test__ = False

    def __init__(self, gate: Callable[[str, int], None] | None = None) -> None:
        self.gate = gate
        self.first = Trees(
            Path("/trees/one/base"), Path("/trees/one/with_tests"), Path("/trees/one/with_fix")
        )
        self.second = Trees(
            Path("/trees/two/base"), Path("/trees/two/with_tests"), Path("/trees/two/with_fix")
        )
        self.begun: list[tuple[int, str, int]] = []  # a candidate, its state, the clock's tick
        self.ended: list[tuple[int, str, int]] = []
        self.tick = 0
        self._lock = threading.Lock()

    def _state(self, tree: Path) -> tuple[int, str]:
        for number, trees in enumerate((self.first, self.second), 1):
            for state, of in (("A", trees.base), ("B", trees.with_tests), ("C", trees.with_fix)):
                if tree == of:
                    return number, state
        raise AssertionError(f"no tree of either candidate is {tree}")

    def renew(self) -> None:
        pass

    def start(
        self,
        image_digest: str,
        tree: Path,
        test_cmd: Sequence[str],
        timeout: timedelta,
        *,
        report_path: str | None = None,
        on_output: Callable[[str], None] | None = None,
    ) -> RunResult:
        _ = image_digest, test_cmd, timeout, report_path, on_output
        number, state = self._state(tree)
        with self._lock:
            self.tick += 1
            self.begun.append((number, state, self.tick))
        if number == 1:
            raise ReportFileMissing("/tmp/report.json", 1, "")  # the smoke run raises
        run = sum(1 for other, at, _ in self.begun if (other, at) == (2, state))  # this one counted
        if self.gate is not None:
            self.gate(state, run)
        with self._lock:
            self.tick += 1
            self.ended.append((number, state, self.tick))
        return ran({"A": ALL_PASS, "B": TWO_FAIL, "C": C_PASS}[state])

    def stop(self, thread: int) -> None:
        pass  # every run here ends at once: nothing is left going to stop

    def unstop(self, thread: int) -> None:
        pass


def test_c_goes_beside_b_from_the_first_run_after_a_smoke_run_that_raised() -> None:
    """The first run of B of each validation has the run of C of its number set beside it,
    the first validation after one whose smoke run raised included. Each validation is told
    by the trees it runs in — its own base, B and C — and by nothing the one before it
    came to."""
    from assay.collect.beside import Beside
    from assay.collect.containers import ContainerBudget

    waits = {number: threading.Barrier(2, timeout=20) for number in (1, 2, 3)}

    def together(state: str, run: int) -> None:
        if state in "BC":  # each run waits until the run beside it is going too
            waits[run].wait()

    runner = TwoCandidates(gate=together)
    beside = Beside.around(runner, ContainerBudget(4), runner)
    try:
        first = validate(
            beside,
            image_digest=DIGEST,
            trees=runner.first,
            test_cmd=CMD,
            timeout=TIMEOUT,
            flake_runs=3,
        )
        second = validate(
            beside,
            image_digest=DIGEST,
            trees=runner.second,
            test_cmd=CMD,
            timeout=TIMEOUT,
            flake_runs=3,
        )
    finally:
        beside.stop()

    assert isinstance(first, Rejected)
    assert isinstance(second, Validated), second
    assert Counter((number, state) for number, state, _ in runner.begun) == {
        (1, "A"): 1,
        (2, "A"): 1,
        (2, "B"): 3,
        (2, "C"): 3,
    }
    smoke_ended = next(tick for number, state, tick in runner.ended if (number, state) == (2, "A"))
    assert all(
        tick > smoke_ended for number, state, tick in runner.begun if (number, state) == (2, "C")
    )


def test_every_run_is_made_with_what_the_validation_asked_for() -> None:
    # The image, the command and the time box the validation names reach the runner as they
    # were given: for the smoke run and each run of B, and for a run of C whether the
    # validation makes it or the thread beside does. Each pair waits for each other, so
    # every run of C here was made beside.
    waits = {number: threading.Barrier(2, timeout=20) for number in (1, 2, 3)}

    def together(state: str, number: int) -> None:
        if state in "BC":
            waits[number].wait()

    runner = ByState(answers(whole(ran(ALL_PASS), ran(TWO_FAIL), ran(C_PASS))), gate=together)

    outcome = validate_with(runner, at_once=4)

    assert isinstance(outcome, Validated), outcome
    assert len(runner.runs) == 7
    assert {(run.image, run.command, run.box, run.report) for run in runner.runs} == {
        (DIGEST, CMD, TIMEOUT, None)
    }


def test_asked_for_a_run_it_was_never_asked_to_make_the_lane_hands_back_nothing() -> None:
    # A validation asks for a run of C only after the run of B whose beside it is. Asked for
    # one beyond those it was asked to make, the lane hands back nothing: the validation
    # makes it. The one it was asked for is made beside, and handed back.
    from assay.collect.beside import _Run, _SideLane
    from assay.collect.containers import ContainerBudget

    runner = ByState(answers(whole(ran(ALL_PASS), ran(TWO_FAIL), ran(C_PASS))))
    lane = _SideLane(cast(Any, runner), ContainerBudget(4), runner.stop, runner.unstop)
    assert lane.hand_back(1, None) is None  # nothing was asked for
    lane.ask(_Run(DIGEST, TREES.with_fix, CMD, TIMEOUT, None))
    assert lane.hand_back(3, None) is None  # one beyond what was asked for

    lane.stop()


def test_a_run_the_thread_beside_missed_leaves_every_later_run_to_the_validation() -> None:
    # The budget has nothing to spare for the first run of C, so the validation makes that
    # one itself. A state's runs keep their order in the one tree, so every run after it is
    # the validation's own too, though a container is free again by then.
    from assay.collect.beside import _Run, _SideLane
    from assay.collect.containers import ContainerBudget

    budget = ContainerBudget(2)
    budget.take()  # the validation's own, for as long as it goes
    assert budget.try_take()  # another validation's, for the moment
    begun, go = threading.Event(), threading.Event()

    def held(state: str, number: int) -> None:
        assert (state, number) == ("C", 1)
        begun.set()
        assert go.wait(10)

    runner = ByState(answers(whole(ran(ALL_PASS), ran(TWO_FAIL), ran(C_PASS))), gate=held)
    lane = _SideLane(cast(Any, runner), budget, runner.stop, runner.unstop)
    first = _Run(DIGEST, TREES.with_fix, CMD, TIMEOUT, None)
    second = _Run(DIGEST, TREES.with_fix, CMD, TIMEOUT, None)
    lane.ask(first)
    assert lane.hand_back(1, None) is None  # no container was to spare: made by the validation
    budget.give_back()

    lane.ask(second)
    assert begun.wait(10)
    go.set()
    assert lane.hand_back(2, None) == ran(C_PASS)  # the second, made beside

    lane.stop()
    assert len(runner.runs) == 1


def test_a_lane_that_was_stopped_takes_nothing_more() -> None:
    # A validation that raised ends what goes beside it. Asked for a run after that, the
    # lane makes nothing: the validation makes the run itself.
    from assay.collect.beside import _Run, _SideLane
    from assay.collect.containers import ContainerBudget

    begun = threading.Event()

    def began_here(state: str, number: int) -> None:
        begun.set()

    runner = ByState(answers(whole(ran(ALL_PASS), ran(TWO_FAIL), ran(C_PASS))), gate=began_here)
    lane = _SideLane(cast(Any, runner), ContainerBudget(4), runner.stop, runner.unstop)
    lane.stop()

    lane.ask(_Run(DIGEST, TREES.with_fix, CMD, TIMEOUT, None))
    assert not begun.wait(0.3)

    assert lane.hand_back(1, None) is None
    assert made(runner) == []


def test_a_run_asked_for_beside_and_not_yet_taken_keeps_no_one_waiting_when_the_lane_stops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The thread beside has come to the lane and not yet taken the run asked for when the
    # lane is stopped — a validation's run of B raising the instant it asked. Nothing goes on
    # there to end: the thread that stops is not kept waiting for a run never made.
    from assay.collect.beside import _Run, _SideLane
    from assay.collect.containers import ContainerBudget

    at_the_lane, go = threading.Event(), threading.Event()
    runner = ByState(answers(whole(ran(ALL_PASS), ran(TWO_FAIL), ran(C_PASS))))
    lane = _SideLane(cast(Any, runner), ContainerBudget(4), runner.stop, runner.unstop)
    come = lane._go

    def slowly() -> None:
        at_the_lane.set()
        assert go.wait(10), "the thread beside was never let go"
        come()

    monkeypatch.setattr(lane, "_go", slowly)
    lane.ask(_Run(DIGEST, TREES.with_fix, CMD, TIMEOUT, None))
    assert at_the_lane.wait(10)

    stopping = threading.Thread(target=lane.stop, daemon=True)
    stopping.start()
    go.set()  # the thread beside goes on, and takes nothing: the lane is stopped
    stopping.join(10)

    assert not stopping.is_alive()
    assert made(runner) == []
    assert runner.stops == []  # nothing went on to end


def test_a_smoke_run_in_the_base_tree_of_the_validation_before_begins_its_own() -> None:
    # Two candidates can be rebuilt from one base tree. The first is rejected by its smoke
    # run, before any run of B; the second's smoke run is in that same base tree. It is still
    # the smoke run of a validation of its own: the first run, and alone.
    from assay.collect.beside import Beside
    from assay.collect.containers import ContainerBudget

    class OverOneBase(TwoCandidates):
        """Two candidates rebuilt from one base tree: the first run there is the first
        candidate's smoke run, which answers as docker's own failure does, so that
        validation is rejected on it alone."""

        def __init__(self) -> None:
            super().__init__()
            self.second = Trees(self.first.base, self.second.with_tests, self.second.with_fix)
            self.smoke_runs = 0

        def _state(self, tree: Path) -> tuple[int, str]:
            if tree == self.first.base:
                with self._lock:
                    self.smoke_runs += 1
                    return (1 if self.smoke_runs == 1 else 2), "A"
            return super()._state(tree)

        def start(
            self,
            image_digest: str,
            tree: Path,
            test_cmd: Sequence[str],
            timeout: timedelta,
            *,
            report_path: str | None = None,
            on_output: Callable[[str], None] | None = None,
        ) -> RunResult:
            number, state = self._state(tree)
            if (number, state) == (1, "A"):
                with self._lock:
                    self.tick += 1
                    self.begun.append((1, "A", self.tick))
                    self.tick += 1
                    self.ended.append((1, "A", self.tick))
                return 125, ""  # docker's own failure: the environment could not be installed
            return super().start(
                image_digest, tree, test_cmd, timeout, report_path=report_path, on_output=on_output
            )

    runner = OverOneBase()
    beside = Beside.around(runner, ContainerBudget(4), runner)
    try:
        first = validate(
            beside,
            image_digest=DIGEST,
            trees=runner.first,
            test_cmd=CMD,
            timeout=TIMEOUT,
            flake_runs=3,
        )
        second = validate(
            beside,
            image_digest=DIGEST,
            trees=runner.second,
            test_cmd=CMD,
            timeout=TIMEOUT,
            flake_runs=3,
        )
    finally:
        beside.stop()

    assert isinstance(first, Rejected)
    assert isinstance(second, Validated), second
    assert Counter((number, state) for number, state, _ in runner.begun) == {
        (1, "A"): 1,
        (2, "A"): 1,
        (2, "B"): 3,
        (2, "C"): 3,
    }
    smoke_ended = next(tick for number, state, tick in runner.ended if (number, state) == (2, "A"))
    assert all(
        tick > smoke_ended for number, state, tick in runner.begun if (number, state) == (2, "C")
    )


def test_a_validation_whose_smoke_run_raised_gives_its_container_back() -> None:
    # A validation holds a container from its smoke run on. When that run raises, the
    # validation is over: its container goes back to the run's budget, and the next
    # validation on the same runner takes one and goes on — with one container in all.
    from assay.collect.beside import Beside
    from assay.collect.containers import ContainerBudget

    runner = TwoCandidates()
    budget = ContainerBudget(1)
    beside = Beside.around(runner, budget, runner)
    verdicts: dict[str, object] = {}

    def second() -> None:
        verdicts["second"] = validate(
            beside,
            image_digest=DIGEST,
            trees=runner.second,
            test_cmd=CMD,
            timeout=TIMEOUT,
            flake_runs=3,
        )

    later = threading.Thread(target=second, daemon=True)
    try:
        first = validate(
            beside,
            image_digest=DIGEST,
            trees=runner.first,
            test_cmd=CMD,
            timeout=TIMEOUT,
            flake_runs=3,
        )
        assert isinstance(first, Rejected)
        assert budget.free == 1  # the validation's own container, back in the budget
        later.start()
        later.join(10)
    finally:
        beside.stop()

    assert not later.is_alive(), "the next validation waits for a container for ever"
    assert isinstance(verdicts["second"], Validated), verdicts["second"]
    assert budget.free == 1


def test_a_validation_that_goes_on_after_a_run_that_raised_keeps_its_container() -> None:
    # A run of B may raise and the validation go on: the other runs of its state decide over
    # the one that left no report. The validation is going still, and it holds its container
    # until it ends — with one container in all, nothing else goes beside in the meantime.
    from assay.collect.beside import Beside
    from assay.collect.containers import ContainerBudget

    budget = ContainerBudget(1)
    free_at: list[tuple[str, int]] = []  # a state, and what the budget had free as its run began

    class BuildBreaks(TwoCandidates):
        """The first candidate's runs after its smoke run raise: its tree of B builds in no
        container. What the budget had free is noted as each of its runs begins."""

        __test__ = False

        def start(
            self,
            image_digest: str,
            tree: Path,
            test_cmd: Sequence[str],
            timeout: timedelta,
            *,
            report_path: str | None = None,
            on_output: Callable[[str], None] | None = None,
        ) -> RunResult:
            number, state = self._state(tree)
            if number == 2:
                return super().start(
                    image_digest,
                    tree,
                    test_cmd,
                    timeout,
                    report_path=report_path,
                    on_output=on_output,
                )
            with self._lock:
                self.tick += 1
                self.begun.append((number, state, self.tick))
                self.tick += 1
                self.ended.append((number, state, self.tick))
                free_at.append((state, budget.free))
            if state == "A":
                return ran(ALL_PASS)
            raise ReportFileMissing("/tmp/report.json", 1, "")

    runner = BuildBreaks()
    beside = Beside.around(runner, budget, runner)
    try:
        first = validate(
            beside,
            image_digest=DIGEST,
            trees=runner.first,
            test_cmd=CMD,
            timeout=TIMEOUT,
            flake_runs=2,
        )
        assert isinstance(first, Rejected)
        assert budget.free == 0  # held until the next validation's smoke run lets it go
        second = validate(
            beside,
            image_digest=DIGEST,
            trees=runner.second,
            test_cmd=CMD,
            timeout=TIMEOUT,
            flake_runs=2,
        )
    finally:
        beside.stop()

    assert isinstance(second, Validated), second
    assert len(free_at) >= 3, free_at  # a smoke run, and runs that went on after one raised
    assert [free for _, free in free_at] == [0] * len(free_at), free_at
    assert budget.free == 1
