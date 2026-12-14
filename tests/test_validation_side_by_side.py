"""A candidate's runs of C beside its runs of B (``concurrency.containers``).

The validation decides with the same code whether its test containers run one after another
or two at a time. Here every path a validation can take is run both ways over one runner
that answers each run by its state and number, and the two must come out the same: the
verdict, and every run a rejection keeps with what that run answered. What may differ is
only which containers were started — a run of C that the one-at-a-time validation never
makes may have been made for nothing, and no more than one such run in a validation.
"""

from __future__ import annotations

import json
import threading
import time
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


@dataclass
class _Clock:
    tick: int = 0


class ByState:
    """A test runner that answers each run by its state and number, never by the order the
    calls come in, and keeps when each began and ended. ``gate``, when given, is called
    inside each run before it answers."""

    __test__ = False

    def __init__(
        self,
        answers: Mapping[tuple[str, int], Answer],
        gate: Callable[[str, int], None] | None = None,
    ) -> None:
        self.answers = answers
        self.gate = gate
        self.runs: list[Run] = []
        self.threads: set[int] = set()
        self.active = 0
        self.most_at_once = 0
        self._clock = _Clock()
        self._lock = threading.Lock()

    def run(
        self, image_digest: str, tree: Path, test_cmd: Sequence[str], timeout: timedelta
    ) -> RunResult:
        _ = image_digest, test_cmd, timeout
        state = {TREES.base: "A", TREES.with_tests: "B", TREES.with_fix: "C"}[tree]
        run = self._begin(state)
        try:
            if self.gate is not None:
                self.gate(state, run.number)
            answer = self.answers[(state, run.number)]
            if isinstance(answer, Exception):
                raise answer
            return answer
        finally:
            with self._lock:
                self._clock.tick += 1
                run.ended = self._clock.tick
                self.active -= 1

    def _begin(self, state: str) -> Run:
        with self._lock:
            self._clock.tick += 1
            number = 1 + sum(1 for other in self.runs if other.state == state)
            run = Run(state, number, self._clock.tick)
            self.runs.append(run)
            self.threads.add(threading.get_ident())
            self.active += 1
            self.most_at_once = max(self.most_at_once, self.active)
            return run


def validate_with(runner: ByState, at_once: int | None = None, **more: object) -> object:
    """The validation's verdict over ``runner``; with ``at_once``, in a run of that many
    containers. What it raised comes back in the verdict's place."""
    try:
        if at_once is None:
            return validate(
                runner,  # type: ignore[arg-type]
                image_digest=DIGEST,
                trees=TREES,
                test_cmd=CMD,
                timeout=TIMEOUT,
                flake_runs=cast(int, more.pop("flake_runs", 3)),
                **more,  # type: ignore[arg-type]
            )
        from assay.collect.containers import ContainerBudget

        return validate(
            runner,  # type: ignore[arg-type]
            image_digest=DIGEST,
            trees=TREES,
            test_cmd=CMD,
            timeout=TIMEOUT,
            flake_runs=cast(int, more.pop("flake_runs", 3)),
            budget=ContainerBudget(at_once),
            **more,  # type: ignore[arg-type]
        )
    except Exception as error:
        return error


def both_ways(
    table: Mapping[tuple[str, int], Answer], **kwargs: Any
) -> tuple[object, ByState, object, ByState]:
    one, beside = ByState(table), ByState(table)
    first = validate_with(one, **kwargs)
    second = validate_with(beside, at_once=4, **kwargs)  # type: ignore[arg-type]
    return first, one, second, beside


def validate_over(runner: ByState, budget: object) -> object:
    """The validation's verdict over ``runner`` in the run-wide ``budget``; or what it raised."""
    try:
        return validate(
            runner,  # type: ignore[arg-type]
            image_digest=DIGEST,
            trees=TREES,
            test_cmd=CMD,
            timeout=TIMEOUT,
            flake_runs=3,
            budget=budget,  # type: ignore[arg-type]
        )
    except Exception as error:
        return error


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
    # The runs one at a time makes, it makes in its order; beside, the same ones, and at
    # most one run of C more, which the verdict never asked for.
    expected = made(one)
    assert sorted(expected) == sorted(entry for entry in made(beside) if entry in set(expected))
    spare = [entry for entry in made(beside) if entry not in set(expected)]
    assert len(spare) <= 1, spare
    assert all(state == "C" for state, _ in spare), spare
    assert all(run.ended is not None for run in (*one.runs, *beside.runs))


@pytest.mark.parametrize("scenario", sorted(CRASHES))
def test_a_crash_reaches_the_caller_the_same_from_either_path(scenario: str) -> None:
    table = answers(CRASHES[scenario])

    first, one, second, beside = both_ways(table)

    assert same(second, first), (first, second)
    assert made(beside)[: len(made(one))] == made(one)
    assert all(run.ended is not None for run in (*one.runs, *beside.runs))


def test_c_s_runs_really_are_made_beside_b_s() -> None:
    # Every run of B waits until the run of C of its number is going too: the validation
    # ends only if the two really run together, and never more than those two at once.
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
    # run of B it holds both containers, and the second cannot start its smoke run; once
    # the run of C ends the second goes on, and neither then has a container to spare.
    try:
        from assay.collect.containers import ContainerBudget

        budget = ContainerBudget(2)
    except Exception as error:  # no budget of containers yet
        pytest.fail(f"a run's budget of two containers: {error!r}")
    table = answers(whole(ran(ALL_PASS), ran(TWO_FAIL), ran(C_PASS)))
    both_going = threading.Event()
    let_c_finish = threading.Event()
    first_runner = ByState(table)
    second_runner = ByState(table)

    def first_gate(state: str, number: int) -> None:
        if (state, number) == ("C", 1):
            assert let_c_finish.wait(20)
        elif (state, number) == ("B", 1) and first_runner.active == 2:
            both_going.set()

    first_runner.gate = first_gate
    verdicts: dict[str, object] = {}

    def first() -> None:
        verdicts["first"] = validate_over(first_runner, budget)

    def second() -> None:
        verdicts["second"] = validate_over(second_runner, budget)

    opening = threading.Thread(target=first)
    opening.start()
    try:
        assert both_going.wait(20)
        assert budget.free == 0
        later = threading.Thread(target=second)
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
    assert second_runner.most_at_once == 1


def test_the_budget_defaults_from_the_machine_s_processors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    try:
        import assay.collect.containers as containers

        monkeypatch.setattr(containers.os, "cpu_count", lambda: 18)
        # One container for every two of the machine's processors, and one at least; a
        # number written in the config is that number.
        asked = containers.ContainerBudget.for_the_run
        found: tuple[object, ...] = (asked(None).permits, asked(3).permits)
        monkeypatch.setattr(containers.os, "cpu_count", lambda: 3)
        found = (*found, asked(None).permits)
    except Exception as error:  # no budget of containers yet
        pytest.fail(f"the budget of a run by the machine's processors: {error!r}")

    assert found == (9, 3, 1)


def test_before_every_run_a_hook_runs_on_the_calling_thread() -> None:
    # The hook is what renews the lease: it runs once before each container starts, never
    # on the thread of a run set beside another, and no run begins without one.
    runner = ByState(answers(whole(ran(ALL_PASS), ran(TWO_FAIL), ran(C_PASS))))
    events: list[tuple[str, int]] = []
    lock = threading.Lock()
    caller = threading.get_ident()

    def began(state: str, number: int) -> None:
        _ = state, number
        with lock:
            events.append(("began", threading.get_ident()))

    def before_run() -> None:
        with lock:
            events.append(("hook", threading.get_ident()))

    runner.gate = began

    outcome = validate_with(runner, at_once=4, before_run=before_run)

    assert isinstance(outcome, Validated)
    assert [thread for kind, thread in events if kind == "hook"] == [caller] * 7
    assert {thread for kind, thread in events if kind == "began"} == {
        caller,
        *runner.threads,
    }
    # No run begins without a hook of its own since the run before it began, and no hook
    # is left over: seven hooks, seven runs.
    spare_hooks = 0
    for kind, _ in events:
        if kind == "hook":
            spare_hooks += 1
        else:
            assert spare_hooks >= 1
            spare_hooks = 0
    assert spare_hooks == 0


class _LeaseLost(Exception):
    pass


def test_what_the_hook_raises_ends_the_validation_with_no_run_left_going() -> None:
    # The lease is found gone before the third container would start: the validation
    # raises that, and the run of C set beside the run of B has ended before it does.
    runner = ByState(
        answers(whole(ran(ALL_PASS), ran(TWO_FAIL), ran(C_PASS))),
        gate=lambda state, number: time.sleep(0.3) if (state, number) == ("C", 1) else None,
    )
    hooks = []

    def before_run() -> None:
        hooks.append(1)
        if len(hooks) == 3:
            raise _LeaseLost("the lease is gone")

    error = validate_with(runner, at_once=4, before_run=before_run)

    assert isinstance(error, _LeaseLost) and str(error) == "the lease is gone"
    # The third hook was for the run of B itself: it never began.
    assert sorted(made(runner)) == [("A", 1), ("C", 1)]
    assert all(run.ended is not None for run in runner.runs)
