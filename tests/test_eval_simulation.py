"""Whole runs on the fakes, seeded and randomized, and what holds of every one of them.

Item 4 of the testing-methods brief. Each seed is a run: so many tasks, arms and epochs, a
cap on tokens, on trials and on wall time, and a script of what each trial comes to, all
drawn by the seed. A trial is graded (it passes or it fails), cut off by the provider
before or after it wrote a patch, over its own cap, timed out, kept from its container by
the daemon, a harness crash, a sandbox that failed, invalid (a patch with a symlink in it,
or a judge's log with no report in it); it measured its tokens or did not. Now
and then the provider rejects a credential or cuts off several trials in a row, the user
interrupts, or the budget refuses the plan. Most runs are resumed, once or twice, each on
a script of its own and sometimes with the token cap raised; now and then a resume lowers a
cap instead, which is refused.

After every start and every resume, the same things are checked:

- every planned trial is on the books exactly once, and none is left ``running``;
- the token cap holds across resumes: no trial started once everything the run had ever
  spent stood at the cap;
- a resume runs what the run owes it, never again a trial that completed, and leaves what
  completed as it was; one that lowers a cap is refused before anything runs, and says which;
- the run's totals are the sum of its trials, and its count of tokens is the rows' and
  what they replaced;
- what stops a run stops it: nothing starts after three provider limits in a row, nor
  after the provider rejected a credential;
- the agent's exit code matches the trial's outcome, and the run's exit code matches how
  the run ended, the message saying truly why;
- no sandbox is left behind, and no trial started past the wall;
- a start asks the docker CLI for nothing, and a resume that goes on asks it for the two
  questions of its sweep of what a crashed start left, and for nothing else;
- one task in every seed uses ``log_parser: junit_xml`` and its judge writes JUnit XML: that
  task is selected and graded from that XML as ``passed`` or ``failed_tests``, never
  ``invalid`` when a valid report was written.

One worker, and clocks of the run's own, so a seed gives the same run every time. What is
checked is checked of a serial run: with several workers two trials are in flight when a
cap bites, and which was cut off first is not a seed's to say. Those paths are
``test_eval_run.py``'s and ``test_eval_budget.py``'s. A fixed small set of seeds runs with
the suite, and a larger one, marked ``nightly``, on the schedule. A failure names its seed,
and ``-k seed-17`` runs that one alone.
"""

from __future__ import annotations

import json
import random
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_eval_run import _seed_env

from assay.catalog.store import FileCatalog
from assay.eval.adapters.base import (
    AgentProcessResult,
    AgentReport,
    HarnessAdapter,
    Invocation,
    TrialContext,
)
from assay.eval.grader import Grader
from assay.eval.run import RunOutcome, run_eval
from assay.eval.sandbox.base import (
    ExecResult,
    SandboxError,
    SandboxHandle,
    SandboxSpec,
    UsageMeter,
)
from assay.eval.store import EvalStore, EvalTrial
from assay.eval.types import BudgetSpec, HarnessSpec
from assay.testing.fake_adapter import FakeAdapter, FakeAdapterStep
from assay.testing.fake_sandbox import FakeBackend, FakeExecStep, FakeHandle
from assay.types import Outcome

# The seeds that run with the suite, and the set the nightly job runs: those, and 300 more.
# Each is a whole run, and takes about half a second. The 40 reach every path the
# scenarios draw at least twice.
CI_SEEDS = range(40)
NIGHTLY_SEEDS = range(340)

_AT_CAP = "stopped at budget.max_tokens"
_AT_LIMITS = "stopped after 3 consecutive provider_limit trials"
_AT_WALL = "stopped at budget.max_wall_hours"
_BY_USER = "interrupted by user"
_REJECTED = "stopped at once: the provider rejected a credential (trial "

_CRASH = 137  # the agent's exit code that the adapter below reads as a crash
_DAEMON = 125  # docker's own, when the container never ran
_PER_TRIAL = 600  # above what any drawn trial uses, so only a signal says a trial went over

# What a trial can come to.
_GRADED = "graded"
_LIMIT = "limit"
_PATCHED_LIMIT = "cut off after a patch"
_TIMEOUT = "timed out"
_OWN_CAP = "over its own cap"
_DAEMON_DOWN = "daemon"
_CRASHED = "crash"
_SANDBOX = "sandbox"
_REJECTED_CRED = "rejected"
_INTERRUPTED = "interrupted"
_SYMLINK = "a patch with a symlink in it"
_NO_REPORT = "a judge's log with no report in it"
# The kinds that ask the judge, once.
_GRADED_KINDS = frozenset({_GRADED, _PATCHED_LIMIT, _TIMEOUT, _NO_REPORT})
_KINDS: tuple[tuple[str, int], ...] = (
    (_GRADED, 26),
    (_LIMIT, 10),
    (_PATCHED_LIMIT, 8),
    (_TIMEOUT, 8),
    (_OWN_CAP, 8),
    (_DAEMON_DOWN, 6),
    (_CRASHED, 6),
    (_SANDBOX, 6),
    (_SYMLINK, 6),
    (_NO_REPORT, 6),
)
# The outcomes the platform is at fault for. A resume runs a trial with one of them again,
# and any other finished trial never. Said here in this file's own words, and not read from
# the store: a change there is what this is to notice.
_RUN_AGAIN = frozenset({"infra_error", "grader_error"})
_SIGNALS = {
    _LIMIT: "provider_limit",
    _PATCHED_LIMIT: "provider_limit",
    _OWN_CAP: "token_budget_exceeded",
    _REJECTED_CRED: "credential_rejected",
}
_OWN_EXITS: dict[str, int | None] = {_TIMEOUT: None, _CRASHED: _CRASH, _DAEMON_DOWN: _DAEMON}
_PASSED, _FAILED = Outcome.PASSED.value, Outcome.FAILED_TESTS.value
_INFRA, _HARNESS, _TIMEOUT_OUT = (
    Outcome.INFRA_ERROR.value,
    Outcome.HARNESS_CRASH.value,
    Outcome.TIMEOUT.value,
)
_ENDED: dict[str, tuple[str, str | None]] = {
    _LIMIT: (_INFRA, "provider_limit"),
    _OWN_CAP: (_TIMEOUT_OUT, "token_budget_exceeded"),
    _TIMEOUT: (_TIMEOUT_OUT, "agent_timeout"),
    _DAEMON_DOWN: (_INFRA, "docker_daemon_error"),
    _CRASHED: (_HARNESS, "harness_crash"),
    _SANDBOX: (_INFRA, "sandbox_infra"),
    _REJECTED_CRED: (_INFRA, "credential_rejected"),
    _SYMLINK: ("invalid", "symlink"),
    _NO_REPORT: ("invalid", "unparseable_report"),
}


@dataclass(frozen=True)
class Draw:
    """What one trial's run ends with, as the sandbox reports it."""

    kind: str
    tokens: int | None  # what it used, input and output together; None: it gave no count
    seconds: int
    passes: bool
    exit_code: int | None


_LOWERED = "lowered"  # what a run's entry is when its resume asks for a lower cap


@dataclass(frozen=True)
class Scenario:
    """A run and its resumes, as a seed draws them."""

    tasks: int
    arms: int
    epochs: int
    max_trials: int
    cap: int | None
    wall_hours: float
    # Each run's script, and by what a resume multiplies the token cap (the first run: 1);
    # or ``_LOWERED``, a resume that asks for a lower cap.
    runs: tuple[tuple[tuple[Draw, ...], int | str], ...]

    @property
    def planned(self) -> int:
        return self.tasks * self.arms * self.epochs


def _draw(rng: random.Random) -> Draw:
    kind = rng.choices([k for k, _ in _KINDS], weights=[w for _, w in _KINDS])[0]
    return Draw(
        kind,
        None if rng.random() < 0.15 else rng.randint(50, 450),
        rng.randint(10, 120),
        rng.random() < 0.7,
        _OWN_EXITS.get(kind, rng.choice([0, 1])),
    )


def _script(rng: random.Random, planned: int) -> tuple[Draw, ...]:
    """One run's script: a draw for every exec the run can make. A trial takes one, a
    sandbox that fails takes three, and a trial run again takes what its new run gives."""
    draws = [_draw(rng) for _ in range(3 * planned + 3)]
    # Now and then a storm: the provider cuts off several trials in a row, early enough
    # that trials are still waiting when the third has been cut off.
    if rng.random() < 0.4:
        where, long = rng.randrange(max(1, planned - 3)), rng.randint(3, 5)
        draws[where : where + long] = [
            replace(draw, kind=_LIMIT) for draw in draws[where : where + long]
        ]
    # Now and then a credential the provider rejects, where it falls among the trials.
    if rng.random() < 0.25:
        where = rng.randrange(planned)
        draws[where] = replace(draws[where], kind=_REJECTED_CRED)
    return tuple(draws)


def _scenario(seed: int) -> Scenario:
    rng = random.Random(seed)
    tasks, arms, epochs = rng.randint(2, 4), rng.choice([1, 2]), rng.choice([1, 2])
    planned = tasks * arms * epochs
    first = list(_script(rng, planned))
    # Now and then the user interrupts a trial: which one says the seed.
    if rng.random() < 0.45:
        where = rng.randrange(planned)
        first[where] = replace(first[where], kind=_INTERRUPTED)
    factors: list[int | str] = rng.choices(
        [1, 2, 4, _LOWERED], weights=[5, 2, 2, 1], k=rng.randint(0, 2)
    )
    resumes = [(_script(rng, planned), factor) for factor in factors]
    cap, wall = _caps(rng, first[:planned])
    return Scenario(
        tasks=tasks,
        arms=arms,
        epochs=epochs,
        # Now and then a plan the budget refuses before a trial runs.
        max_trials=rng.choice([50, 50, 50, rng.randint(1, planned + 2)]),
        cap=cap,
        wall_hours=wall,
        runs=((tuple(first), 1), *resumes),
    )


def _caps(rng: random.Random, script: Sequence[Draw]) -> tuple[int | None, float]:
    """The run's caps. Now and then one is what the first trials reach exactly, so that the
    trial after them is the first that may not start: the smallest number of measured
    trials whose tokens come to 300, and a whole number of seconds of the first trials."""
    cap: int | None = rng.choice([None, 300, 600, 1000, 2500])
    # A share of the wall time the script takes, run end to end.
    wall = rng.choice([0.3, 0.6, 0.9, 1.5, 4.0]) * sum(draw.seconds for draw in script) / 3600.0
    if cap is not None and rng.random() < 0.5:
        spent = [draw.tokens for draw in script if draw.tokens is not None]
        reached = next((sum(spent[:many]) for many in (1, 2, 3) if sum(spent[:many]) >= 300), None)
        if reached is not None:
            cap = reached
    # A sandbox that failed, and the trial the user interrupted, take no time.
    timed = [draw.seconds for draw in script if draw.kind not in (_SANDBOX, _INTERRUPTED)]
    if timed and rng.random() < 0.3:
        taken = sum(timed[: rng.randint(1, min(3, len(timed)))])
        if (taken / 3600.0) * 3600.0 == taken:  # whole seconds, there and back
            wall = taken / 3600.0
    return cap, wall


class _Clock:
    """The run's clocks. One is the wall: it moves as trials take their time, and at
    nothing else. The other stamps each row as it is written, a second at a time, so that
    the order of the stamps is the order the rows were written in."""

    def __init__(self) -> None:
        self.now = 0.0
        self._stamps = 0

    def __call__(self) -> float:
        return self.now

    def stamp(self) -> datetime:
        self._stamps += 1
        return datetime(2026, 12, 2, tzinfo=UTC) + timedelta(seconds=self._stamps)


# What a resume asks of the docker CLI, in this order: the containers and the networks of
# runs left behind. On a machine with a daemon the real CLI answers by taking every one of
# them away, whichever run it belonged to; so the run here is given a stand-in.
_SWEEP = (
    ("docker", "ps", "-aq", "--filter", "name=assay-eval-"),
    ("docker", "network", "ls", "-q", "--filter", "name=assay-eval-"),
)


class _Docker:
    """The docker CLI as far as a simulated run may know it: each question written down,
    and answered as a daemon with nothing left would answer it."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, ...]] = []

    def __call__(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> tuple[int, str, str]:
        self.asked.append(tuple(argv))
        return 0, "", ""


class _Adapter(FakeAdapter):
    """The scripted adapter, which calls a crash what the agent's exit code says is one."""

    def report(self, ctx: TrialContext, result: AgentProcessResult) -> AgentReport:
        return replace(super().report(ctx, result), crashed=result.exit_code == _CRASH)


def _adapters(report: AgentReport, many: int) -> Callable[[HarnessSpec], HarnessAdapter]:
    """A factory of the scripted adapter. Every trial is asked the same thing, and there is
    room for ``many`` reports: an attempt asks once."""
    invocation = Invocation(argv=("/bin/ok",), env={}, stdin=None, files={})
    script = [FakeAdapterStep(invocation=invocation, report=report)] * many
    return lambda _spec: _Adapter(script=script)


class _Backend(FakeBackend):
    """The scripted sandbox, which notes when it was asked for each trial's sandbox, the
    wall by then, and what it answered each exec with."""

    def __init__(self, steps: Sequence[FakeExecStep], draws: Sequence[Draw], clock: _Clock) -> None:
        super().__init__(script=steps)
        self.draws = list(draws)
        self.clock = clock
        self.started: list[tuple[str, float]] = []
        self.answered: list[tuple[str, Draw]] = []

    def create(self, spec: SandboxSpec) -> SandboxHandle:
        # A sandbox for each attempt; the trial is noted when its first is asked for.
        trial = _trial_of(spec.name)
        if not self.started or self.started[-1][0] != trial:
            self.started.append((trial, self.clock()))
        return super().create(spec)

    def exec(
        self,
        handle: SandboxHandle,
        argv: Sequence[str],
        *,
        stdin: str | None,
        timeout: timedelta,
        max_output_bytes: int,
        env: Mapping[str, str] | None = None,
    ) -> ExecResult:
        assert isinstance(handle, FakeHandle)
        self.answered.append((_trial_of(handle.spec.name), self.draws[len(self.answered)]))
        return super().exec(
            handle, argv, stdin=stdin, timeout=timeout, max_output_bytes=max_output_bytes, env=env
        )


def _trial_of(sandbox: str) -> str:
    """The trial a sandbox was made for: its name is the trial's id, and the attempt's."""
    return sandbox.removeprefix("assay-eval-").rsplit("-", 1)[0]


def _fix(work: Path) -> None:
    (work / "app.py").write_text("x = 2\n", encoding="utf-8")


def _result(draw: Draw) -> ExecResult:
    """What the agent's run ended with, for a trial that had one."""
    return ExecResult(
        draw.exit_code,
        draw.kind == _TIMEOUT,
        "",
        "",
        False,
        draw.seconds,
        usage=None if draw.tokens is None else UsageMeter(draw.tokens - 20, 20, True),
        provider_signal=_SIGNALS.get(draw.kind),
    )


def _answers(draw: Draw, clock: _Clock) -> list[FakeExecStep]:
    """The sandbox's answers to a trial drawn as this one: one exec, three where it fails."""

    def took(work: Path) -> None:
        if draw.kind in (_GRADED, _PATCHED_LIMIT, _NO_REPORT, _SYMLINK):
            _fix(work)
        if draw.kind == _SYMLINK:
            # A link, which no patch may carry: the extractor refuses the whole of it.
            (work / "link.py").symlink_to("app.py")
        clock.now += draw.seconds

    if draw.kind == _SANDBOX:
        failing = FakeExecStep(_result(draw), raise_error=SandboxError("scripted: it is down"))
        return [failing, failing, failing]  # one for each of the trial's attempts
    if draw.kind == _INTERRUPTED:
        return [
            FakeExecStep(
                ExecResult(None, False, "", "", False, 0.0), raise_error=KeyboardInterrupt()
            )
        ]
    return [FakeExecStep(_result(draw), mutate=took)]


def _staged(script: Sequence[Draw], clock: _Clock) -> tuple[list[FakeExecStep], list[Draw]]:
    """The sandbox's whole script, and behind each exec the draw that answers it."""
    steps: list[FakeExecStep] = []
    draws: list[Draw] = []
    for draw in script:
        answers = _answers(draw, clock)
        steps.extend(answers)
        draws.extend([draw] * len(answers))
    return steps, draws


def _log(passes: bool) -> str:
    """What the judge's test run printed, in pytest's JSON: the fix is in, or it is not."""
    return json.dumps(
        {
            "exitcode": 0 if passes else 1,
            "tests": [
                {
                    "nodeid": "tests/test_app.py::test_f2p",
                    "outcome": "passed" if passes else "failed",
                },
                {"nodeid": "tests/test_app.py::test_p2p", "outcome": "passed"},
            ],
            "summary": {"total": 2},
        }
    )


_JUNIT_CMD = ("gotestsum", "--junitfile", "-")


def _junit_log(passes: bool) -> str:
    """What the judge's test run printed, in JUnit XML: the fix is in, or it is not."""
    f2p = (
        '<testcase classname="example.com/app" name="TestF2P"/>'
        if passes
        else '<testcase classname="example.com/app" name="TestF2P">'
        '<failure message="Failed" type="">got 1, want 2</failure></testcase>'
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<testsuites tests="2" failures="{0 if passes else 1}" errors="0">\n'
        '  <testsuite name="example.com/app" tests="2">\n'
        f"    {f2p}\n"
        '    <testcase classname="example.com/app" name="TestP2P"/>\n'
        "  </testsuite>\n"
        "</testsuites>\n"
    )


class _Judge:
    """The scripted judge: answers JUnit XML for a ``junit_xml`` task and pytest JSON for the
    rest, consuming one draw per graded trial in order."""

    def __init__(self, draws: Sequence[Draw]) -> None:
        self._draws = iter(draws)
        self.calls: list[tuple[tuple[str, ...], Draw]] = []

    def run(
        self,
        image_digest: str,
        tree: Path,
        test_cmd: Sequence[str],
        timeout: timedelta,
    ) -> tuple[int, str]:
        _ = (image_digest, tree, timeout)
        draw = next(self._draws)
        cmd = tuple(test_cmd)
        self.calls.append((cmd, draw))
        if draw.kind == _NO_REPORT:
            return 0, json.dumps({"exitcode": 0, "summary": {"total": 0}})
        log = _junit_log(draw.passes) if cmd == _JUNIT_CMD else _log(draw.passes)
        return (0 if draw.passes else 1, log)


def _came_to(draw: Draw) -> tuple[str, str | None]:
    """What a trial drawn as this one ends as: its outcome, and why where there is a why.

    Only what the judge saw of the agent's work decides between passed and failed; a trial
    that timed out is a timeout, whatever the judge then saw of it.
    """
    if draw.kind in (_GRADED, _PATCHED_LIMIT):
        return (_PASSED, None) if draw.passes else (_FAILED, None)
    return _ENDED[draw.kind]


def _terminal(row: EvalTrial) -> bool:
    """A trial that completed, as a resume sees it: done, with a result it is not run again for."""
    return row.status == "done" and row.outcome not in _RUN_AGAIN


def _tokens(row: EvalTrial) -> int:
    if row.input_tokens is None or row.output_tokens is None:
        return 0
    return row.input_tokens + row.output_tokens


def _rows(catalog: Path, run_id: str) -> tuple[EvalTrial, ...]:
    with FileCatalog(catalog) as cat:
        return EvalStore(cat).trials(run_id)


def _lowered(budget: BudgetSpec, cap: int | None) -> tuple[BudgetSpec, str]:
    """A budget with one cap lowered, and the cap's name as the run says it: the token cap
    where the run has one, the wall where it has none."""
    if cap is not None:
        return replace(budget, max_tokens=cap // 2), "max_tokens"
    return replace(budget, max_wall_hours=budget.max_wall_hours / 2.0), "max_wall_hours"


def _simulate(seed: int, tmp_path: Path) -> None:
    scenario = _scenario(seed)
    cfg, trees = _seed_env(
        tmp_path,
        n_tasks=scenario.tasks,
        max_trials=scenario.max_trials,
        max_wall_hours=scenario.wall_hours,
    )
    cfg = replace(cfg, budget=replace(cfg.budget, max_tokens_per_trial=_PER_TRIAL))
    clock = _Clock()
    catalog = cfg.catalog_path()
    # One task in every seed uses junit_xml so task selection and grading exercise both parsers.
    junit_task = f"github:org/repo:{scenario.tasks}"
    with FileCatalog(catalog) as cat:
        rec = cat.get_record(junit_task)
        assert rec is not None
        cat.upsert_record(
            replace(
                rec,
                environment=replace(rec.environment, test_cmd=_JUNIT_CMD, log_parser="junit_xml"),
                fail_to_pass=("example.com/app::TestF2P",),
                pass_to_pass=("example.com/app::TestP2P",),
            )
        )
    run_id: str | None = None
    for nth, (script, factor) in enumerate(scenario.runs):
        if run_id is None:
            before: Mapping[str, EvalTrial] = {}
        else:
            before = {row.trial_id: row for row in _rows(catalog, run_id)}
        if isinstance(factor, str):
            budget, lowered = _lowered(cfg.budget, scenario.cap)
        else:
            budget = replace(
                cfg.budget, max_tokens=None if scenario.cap is None else scenario.cap * factor
            )
            lowered = None
        steps, draws = _staged(script, clock)
        backend = _Backend(steps, draws, clock)
        # Only a graded trial asks the judge, once. Any other call is refused.
        judge = _Judge([draw for draw in draws if draw.kind in _GRADED_KINDS])
        deadline = clock.now + budget.max_wall_hours * 3600.0
        docker = _Docker()
        out = run_eval(
            replace(cfg, budget=budget),
            # A resume runs the plan the run stored: it takes neither the arms nor the epochs.
            arms=(["arm-a"] if scenario.arms == 1 else None) if run_id is None else None,
            epochs=scenario.epochs if run_id is None else None,
            workers=1,
            resume=run_id,
            docker_process=docker,
            catalog_factory=lambda path: FileCatalog(path, clock=clock.stamp),
            adapter_factory=_adapters(
                AgentReport(usage=None, events=(), crashed=False), 3 * len(steps) + 3
            ),
            sandbox=backend,
            trees=trees,
            grader=Grader(judge),
            clock=clock,
        )
        _check(
            seed,
            f"run {nth + 1}",
            scenario,
            budget,
            out,
            backend,
            before,
            catalog,
            deadline,
            lowered,
            docker,
            junit_task,
            judge,
        )
        if out.run_id is None:
            return
        run_id = out.run_id


def _check(
    seed: int,
    where: str,
    scenario: Scenario,
    budget: BudgetSpec,
    out: RunOutcome,
    backend: _Backend,
    before: Mapping[str, EvalTrial],
    catalog: Path,
    deadline: float,
    lowered: str | None,
    docker: _Docker,
    junit_task: str,
    judge: _Judge,
) -> None:
    """Everything that holds of one start or resume. Every failure names its seed."""

    def said(what: str) -> str:
        return f"seed {seed}, {where}: {what}"

    # What the run asked of the docker CLI, and all of it: nothing on a start and on a
    # resume refused before it runs; the sweep's two questions, once each, on a resume that
    # goes on. Until this was written the simulation passed no stand-in, and each of its
    # resumes asked the real CLI: on a machine with a daemon, running the suite took away
    # the containers and networks of any eval running there.
    assert docker.asked == (list(_SWEEP) if before and lowered is None else []), said(
        f"the run asked of the docker CLI: {docker.asked}"
    )

    if out.run_id is None:
        assert (
            out.exit_code == 1
            and out.status == "failed"
            and out.planned_trials == scenario.planned
            and out.completed_trials == 0
            and out.message
            == f"planned {scenario.planned} trials exceeds budget.max_trials ({budget.max_trials})"
            and backend.started == []
        ), said(f"a plan the budget refuses is refused before anything runs: {out}")
        return
    rows = _rows(catalog, out.run_id)
    if lowered is not None:
        # A resume that lowers a cap is refused before anything runs, and says which cap.
        assert (
            out.exit_code == 1
            and out.status == "failed"
            and out.message == f"cannot resume: the budget lowers {lowered} below the run's"
            and out.planned_trials == len(rows)
            and out.completed_trials == sum(1 for row in rows if row.status == "done")
            and backend.started == []
            and rows == tuple(before.values())
        ), said(f"a resume that lowers {lowered} was not refused, as it is to be: {out}")
        return

    # Every planned trial is on the books exactly once, and none is left running.
    arms = ("arm-a", "arm-b") if scenario.arms == 2 else ("arm-a",)
    tasks = tuple(f"github:org/repo:{i}" for i in range(1, scenario.tasks + 1))
    assert len(rows) == out.planned_trials == scenario.planned, said(
        f"{len(rows)} rows, {out.planned_trials} planned, {scenario.planned} drawn"
    )
    assert {(r.arm_id, r.task_id, r.epoch) for r in rows} == {
        (arm, task, epoch) for arm in arms for task in tasks for epoch in range(scenario.epochs)
    }, said("a planned trial is missing, or on the books twice")
    assert {r.status for r in rows} <= {"pending", "done"}, said("a trial was left running")
    assert tuple(sorted(out.arms)) == arms, said(f"the run says it ran {out.arms}")

    # What ran here, in the order it was written down; and one worker runs one at a time.
    finished = [
        row
        for row in rows
        if row.finished_at is not None
        and row.finished_at
        != (before[row.trial_id].finished_at if row.trial_id in before else None)
    ]
    finished.sort(key=lambda row: row.finished_at or "")
    started = [trial for trial, _ in backend.started]
    assert len(started) - len(finished) in (0, 1), said(
        f"{len(started)} sandboxes made, {len(finished)} trials written down"
    )
    assert started[: len(finished)] == [row.trial_id for row in finished], said(
        "a trial started before the one before it was written down"
    )
    # The one trial not written down is the one the user interrupted.
    cut = len(started) == len(finished) + 1
    if cut:
        assert backend.answered[-1][1].kind == _INTERRUPTED, said(
            "a trial was started and not written down, and not interrupted by the user"
        )

    # Each trial's row says what its run came to: the outcome, the tokens, the time, the exit.
    junit_graded = 0
    for row in finished:
        draw = [drawn for trial, drawn in backend.answered if trial == row.trial_id][-1]
        if row.task_id == junit_task and draw.kind in _GRADED_KINDS:
            junit_graded += 1
            if draw.kind in (_GRADED, _PATCHED_LIMIT):
                expected = _PASSED if draw.passes else _FAILED
                assert row.outcome == expected and row.error_code is None, said(
                    f"junit_xml trial {row.trial_id} graded from JUnit XML as "
                    f"({row.outcome!r}, {row.error_code!r}), expected ({expected!r}, None)"
                )
        ran = draw.kind != _SANDBOX
        measured = (draw.tokens - 20, 20) if ran and draw.tokens is not None else (None, None)
        assert (
            row.outcome,
            row.error_code,
            row.input_tokens,
            row.output_tokens,
            row.agent_exit_code,
            row.agent_wall_seconds,
        ) == (
            *_came_to(draw),
            *measured,
            draw.exit_code if ran else None,
            draw.seconds if ran else None,
        ), said(f"{row.trial_id} came to {draw}, and is on the books as {row}")
    assert sum(1 for cmd, _ in judge.calls if cmd == _JUNIT_CMD) == junit_graded, said(
        f"judge answered {sum(1 for cmd, _ in judge.calls if cmd == _JUNIT_CMD)} JUnit runs, "
        f"expected {junit_graded}"
    )

    # The token cap, across resumes. The run counts everything it ever spent, an attempt
    # run again keeping what its first one spent; no trial started once that stood at the cap.
    counted = sum(_tokens(row) for row in before.values())
    for row in finished:
        if budget.max_tokens is not None:
            assert counted < budget.max_tokens, said(
                f"{row.trial_id} started with {counted} tokens spent of a cap of "
                f"{budget.max_tokens}"
            )
        counted += _tokens(row)
    if cut and budget.max_tokens is not None:
        # The trial the user interrupted started too, after every one of these was written down.
        assert counted < budget.max_tokens, said(
            f"{started[-1]} started with {counted} tokens spent of a cap of {budget.max_tokens}"
        )
    replaced = sum(_tokens(before[row.trial_id]) for row in finished if row.trial_id in before)
    assert counted == sum(_tokens(row) for row in rows) + replaced, said(
        "the run's count is not the rows' and what they replaced"
    )

    # What stops a run stops it: nothing starts after three provider limits in a row.
    for nth in range(3, len(finished) + 1):
        in_a_row = all(row.error_code == "provider_limit" for row in finished[nth - 3 : nth])
        assert not (in_a_row and nth < len(started)), said(
            "a trial started after three provider limits in a row"
        )
    # Nor after the provider rejected a credential: that was the last trial started.
    rejected = [n for n, row in enumerate(finished) if row.error_code == "credential_rejected"]
    assert not rejected or len(finished) == len(started) == rejected[0] + 1, said(
        "a trial started after the provider rejected a credential"
    )

    # How the run ended: the exit code, the status, the message, and whether that is so.
    pending = sum(1 for row in rows if row.status == "pending")
    platform = any(row.outcome in _RUN_AGAIN for row in rows)
    if out.status == "finished":
        assert out.exit_code == (2 if platform else 0) and out.message == "" and pending == 0, said(
            f"the run finished, and said: {out}; {pending} still pending"
        )
    else:
        assert out.status == "interrupted" and pending > 0, said(
            f"the run did not finish, and said: {out}; {pending} pending"
        )
        if out.exit_code == 3:
            assert cut and out.message == _BY_USER, said(f"interrupted, and said: {out}")
        else:
            assert out.exit_code == 2, said(f"interrupted, and said: {out}")
            if out.message == _AT_CAP:
                assert budget.max_tokens is not None and counted >= budget.max_tokens, said(
                    f"stopped at a cap of {budget.max_tokens} with {counted} counted"
                )
            elif out.message == _AT_LIMITS:
                assert [(row.outcome, row.error_code) for row in finished[-3:]] == [
                    (_INFRA, "provider_limit")
                ] * 3, said("stopped for limits in a row, which are not the last three")
            elif out.message == _AT_WALL:
                assert backend.clock.now >= deadline, said(
                    f"stopped at the wall with the clock at {backend.clock.now}, wall {deadline}"
                )
            else:
                last = finished[-1]
                assert last.error_code == "credential_rejected" and out.message == (
                    f"{_REJECTED}{last.trial_id})"
                ), said(f"interrupted for a reason that is not so: {out.message}")

    # The run's totals are the sum of its trials.
    with FileCatalog(catalog) as cat:
        status = EvalStore(cat).run_status(out.run_id)
    assert (status.total_input_tokens, status.total_output_tokens) == (
        sum(row.input_tokens or 0 for row in rows),
        sum(row.output_tokens or 0 for row in rows),
    ), said("the run's tokens are not the sum of its trials'")
    assert status.total_wall_seconds == pytest.approx(
        sum(row.agent_wall_seconds or 0 for row in rows)
    ), said("the run's wall time is not the sum of its trials'")
    assert dict(status.by_status) == dict(Counter(row.status for row in rows)), said(
        f"the run counts its trials as {dict(status.by_status)}"
    )
    assert dict(status.by_outcome) == {
        outcome: many
        for outcome, many in Counter(row.outcome for row in rows).items()
        if outcome is not None
    }, said(f"the run counts its outcomes as {dict(status.by_outcome)}")
    assert out.completed_trials == status.by_status.get("done", 0), said(
        f"{out.completed_trials} completed, {status.by_status.get('done', 0)} done"
    )
    assert status.run.status == out.status, said("the run's status is not what it said")

    # What a resume ran: what was owed, never again what completed, and that as it was.
    assert backend.active_handles == 0, said("a sandbox was left behind")
    assert all(moment < deadline for _, moment in backend.started), said(
        "a trial started past the wall"
    )
    run_here = set(started)
    owed = (
        {row.trial_id for row in before.values() if not _terminal(row)}
        if before
        else {row.trial_id for row in rows}
    )
    assert run_here <= owed, said("a trial that was not owed was run")
    completed = {trial for trial, row in before.items() if _terminal(row)}
    assert not run_here & completed, said("a trial that had completed was run again")
    after = {row.trial_id: row for row in rows}
    assert all(after[trial] == before[trial] for trial in completed), said(
        "the row of a completed trial changed"
    )


def _id(seed: int) -> str:
    return f"seed-{seed}"


@pytest.mark.parametrize("seed", CI_SEEDS, ids=_id)
def test_a_whole_run_on_the_fakes_keeps_to_its_budgets_and_its_books(
    tmp_path: Path, seed: int
) -> None:
    _simulate(seed, tmp_path)


@pytest.mark.nightly
@pytest.mark.parametrize("seed", NIGHTLY_SEEDS, ids=_id)
def test_the_same_over_many_more_seeds_nightly(tmp_path: Path, seed: int) -> None:
    _simulate(seed, tmp_path)
