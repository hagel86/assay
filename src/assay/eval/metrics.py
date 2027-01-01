"""What the eval commands' reports do not carry, read off the arms' trials by the reports' own
rules.

Each function here reads the store as ``assay.eval.compare`` reads it — the same arms, the
same finished and valid trials, the same refusals for an arm that is none — and writes
nothing. A page shows what these give beside what the commands print.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from operator import attrgetter
from typing import Any

from assay.catalog.blobs import BlobStoreError
from assay.catalog.errors import CatalogError
from assay.catalog.store import FileCatalog
from assay.eval.compare import (
    ArmRef,
    _Arm,
    _finished,
    _load_arm,
    _runs_stored,
    _unmatched_reason,
)
from assay.eval.replay import (
    TRANSCRIPT,
    BadTranscript,
    decode_events,
    load_transcript,
)
from assay.eval.report import (
    ArmReport,
    EmptyReportError,
    Report,
    build_report,
    load_blob_config,
)
from assay.eval.setup import setup_known
from assay.eval.store import EvalArm, EvalRun, EvalStore, EvalStoreError, EvalTrial
from assay.eval.types import EvalConfig
from assay.types import Outcome

_EXCLUDED = frozenset({Outcome.INFRA_ERROR.value, Outcome.GRADER_ERROR.value})


@dataclass(frozen=True)
class Side:
    """One arm's score on one task: the trials that passed over the valid ones."""

    passed: int
    valid: int

    def __str__(self) -> str:
        return f"{self.passed}/{self.valid}"

    @property
    def score(self) -> float:
        return self.passed / self.valid


@dataclass(frozen=True)
class ScoredTask:
    """A task with what each arm made of it; ``None`` on a side with no valid trial of it.
    ``opened`` is the trial a link to the task opens: the first arm's of its lowest epoch, and
    the second arm's where the first has no trial of it."""

    task: str
    a: Side | None
    b: Side | None
    opened: EvalTrial


@dataclass(frozen=True)
class TaskFlips:
    """Where arm ``a`` and arm ``b`` disagree, task by task.

    The five lists over the tasks valid in both partition them: where one arm scores higher
    than the other, where both score 1.0, where both score 0.0, and where they score alike
    between. ``dropped`` holds the tasks one side has no valid trial of, with what the other
    made of it; a task neither has a valid trial of is in no list. A pair whose runs do not
    join carries its reason and no tasks.
    """

    a: ArmRef
    b: ArmRef
    unmatched_reason: str | None
    a_higher: tuple[ScoredTask, ...]
    b_higher: tuple[ScoredTask, ...]
    both_perfect: tuple[ScoredTask, ...]
    both_zero: tuple[ScoredTask, ...]
    same_between: tuple[ScoredTask, ...]
    dropped: tuple[ScoredTask, ...]

    @property
    def groups(self) -> tuple[tuple[str, tuple[ScoredTask, ...]], ...]:
        """The six lists, each with the words a page names it by, in the order a page lays
        them out."""
        return (
            (f"{self.b} scores higher", self.b_higher),
            (f"{self.a} scores higher", self.a_higher),
            ("both 1.0", self.both_perfect),
            ("both 0.0", self.both_zero),
            ("same score, between 0 and 1", self.same_between),
            ("dropped on one side", self.dropped),
        )


def task_flips(store: EvalStore, a: ArmRef | str, b: ArmRef | str) -> TaskFlips:
    """Where arm ``a`` and arm ``b`` disagree, task by task, on the rule of :func:`compare`:
    the same join, the same valid trials, and the same refusals for an arm that is none. A
    pair is two arms, so one arm named twice is refused."""
    try:
        a_ref, b_ref = (one if isinstance(one, ArmRef) else ArmRef.parse(one) for one in (a, b))
    except ValueError as error:
        raise ValueError(f"{error}. {ArmRef.stored(store)}") from None
    if a_ref == b_ref:
        raise ValueError(f"a pair is two arms, got {a_ref} twice")
    loaded = _loaded(store, (a_ref, b_ref))
    first, second = loaded[a_ref], loaded[b_ref]
    reason = _unmatched_reason(first.run, second.run)
    if reason is not None:
        return TaskFlips(a_ref, b_ref, reason, (), (), (), (), (), ())
    a_counts, b_counts = _task_counts(first.trials), _task_counts(second.trials)
    seen = sorted({t.task_id for t in first.trials} | {t.task_id for t in second.trials})
    # the first arm's trial of a task where it has one, and only the second's where it has none
    opened = {**_lowest(second.trials), **_lowest(first.trials)}
    scored = [
        ScoredTask(task, a_counts.get(task), b_counts.get(task), opened[task]) for task in seen
    ]
    scored = [one for one in scored if one.a is not None or one.b is not None]
    higher: list[list[ScoredTask]] = [[], []]
    alike: list[list[ScoredTask]] = [[], [], []]
    for one in scored:
        if one.a is None or one.b is None:
            continue
        x, y = one.a.score, one.b.score
        if y > x:
            higher[0].append(one)
        elif x > y:
            higher[1].append(one)
        elif x == 1.0:
            alike[0].append(one)
        elif x == 0.0:
            alike[1].append(one)
        else:
            alike[2].append(one)
    return TaskFlips(
        a_ref,
        b_ref,
        None,
        tuple(higher[1]),
        tuple(higher[0]),
        tuple(alike[0]),
        tuple(alike[1]),
        tuple(alike[2]),
        tuple(one for one in scored if one.a is None or one.b is None),
    )


def _loaded(store: EvalStore, refs: Sequence[ArmRef]) -> dict[ArmRef, _Arm]:
    """Each arm of ``refs`` with its run and its trials, read as ``compare`` reads them; an
    arm that is no run's, or that its run does not have, is refused as ``compare`` refuses it,
    with what it is and what there is to choose from."""
    runs: dict[str, EvalRun] = {}
    for ref in refs:
        if ref.run_id not in runs:
            run = store.get_run(ref.run_id)
            if run is None:
                raise EvalStoreError(f"unknown run: {ref.run_id!r}. {_runs_stored(store)}")
            runs[ref.run_id] = run
    return {ref: _load_arm(store, ref, runs[ref.run_id]) for ref in refs}


def _lowest(trials: Sequence[EvalTrial]) -> dict[str, EvalTrial]:
    """Each task's trial of its lowest epoch."""
    by_task: dict[str, list[EvalTrial]] = {}
    for trial in trials:
        by_task.setdefault(trial.task_id, []).append(trial)
    return {task: min(found, key=attrgetter("epoch")) for task, found in by_task.items()}


def _task_counts(trials: Sequence[EvalTrial]) -> dict[str, Side]:
    """Each task's passes over its valid trials, as ``task_scores`` reads them: a finished
    trial whose outcome is not excluded."""
    passed: dict[str, int] = {}
    valid: dict[str, int] = {}
    for trial in trials:
        if not _finished(trial) or trial.outcome in _EXCLUDED:
            continue
        assert trial.outcome is not None
        valid[trial.task_id] = valid.get(trial.task_id, 0) + 1
        if trial.outcome == Outcome.PASSED.value:
            passed[trial.task_id] = passed.get(trial.task_id, 0) + 1
    return {task: Side(passed.get(task, 0), count) for task, count in valid.items()}


def split_tasks(trials: Sequence[EvalTrial]) -> dict[str, Side]:
    """The tasks of an arm's ``trials`` that score between 0 and 1, by task id, each with its
    passes over its valid trials as its report scores it: over the finished trials that are not
    excluded. These are the tasks a Wilson interval is not defined for — it counts passes out of
    tasks that are each one yes or one no. A report gives an arm none where it has one of these
    or no valid trial, and an interval where it has neither."""
    return {
        task: side for task, side in _task_counts(trials).items() if side.score not in (0.0, 1.0)
    }


@dataclass(frozen=True)
class Member:
    """An arm of a cohort: its reference, the run it is of and the arm's own record."""

    ref: ArmRef
    run: EvalRun
    arm: EvalArm


@dataclass(frozen=True)
class Cohort:
    """The arms chosen that compare joins — of runs with one task set, one prompt template and
    one setup — with the tasks planned among them, each counted once. ``setup_hash`` is what
    the runs' setup is grouped by, as :func:`assay.eval.setup.setup_known` says of it."""

    task_set_hash: str
    prompt_hash: str
    setup_hash: str
    members: tuple[Member, ...]
    n_tasks: int


def cohorts(store: EvalStore, *arms: ArmRef | str) -> tuple[Cohort, ...]:
    """``arms`` grouped by the rule of :func:`compare`: a run's task-set and prompt hashes and
    the setup it ran, as a comparison reads it. A human run is paired on the task set alone,
    so its arm is of every cohort of the arms chosen over its own task set — the hashes of
    each of them being the agents' — and is grouped by its own hashes only where it pairs
    with none of them. A group's arms in the order they were named, and the groups in the
    order of the first arm in each. An arm that is no run's, that a run does not have, or
    that is written some other way than ``RUN:ARM``, is refused as compare refuses it."""
    # Imported here and not at the module's head: a line there has the mutation gate mutate
    # the whole of this file, and what it holds beside this function is as it was.
    from assay.eval.compare import is_human, pair_matched

    try:
        refs = tuple(one if isinstance(one, ArmRef) else ArmRef.parse(one) for one in arms)
    except ValueError as error:
        raise ValueError(f"{error}. {ArmRef.stored(store)}") from None
    loaded = _loaded(store, refs)
    keyed: dict[ArmRef, tuple[str, str, str]] = {}
    # the agents' cohorts by the hashes their runs are matched on, each with a run of it
    agents: dict[tuple[str, str, str], EvalRun] = {}
    for ref in refs:
        run = loaded[ref].run
        keyed[ref] = (run.task_set_hash, run.prompt_hash, setup_known(store, run))
        if not is_human(run):
            agents.setdefault(keyed[ref], run)
    by_run: dict[tuple[str, str, str], list[ArmRef]] = {}
    for ref in refs:
        run = loaded[ref].run
        held = [keyed[ref]]
        if is_human(run):
            paired = [key for key, agent in agents.items() if pair_matched(run, agent)]
            if paired:
                held = paired
        for key in held:
            by_run.setdefault(key, []).append(ref)
    return tuple(
        Cohort(
            task_set_hash=task_set,
            prompt_hash=prompt,
            setup_hash=setup,
            members=tuple(Member(ref, loaded[ref].run, _record(store, ref)) for ref in named),
            n_tasks=len({one.task_id for ref in named for one in loaded[ref].trials}),
        )
        for (task_set, prompt, setup), named in by_run.items()
    )


def _record(store: EvalStore, ref: ArmRef) -> EvalArm:
    """The arm's own record, which ``_loaded`` has made sure is there."""
    return next(one for one in store.arms(ref.run_id) if one.arm_id == ref.arm_id)


@dataclass(frozen=True)
class Timed:
    """What an arm's finished trials say of the agent time they took: how many were finished
    and how many of those passed, and — over the finished trials that hold a value, and over
    those of them that passed — how many there are and their means."""

    finished: int
    n: int
    all_mean: float | None
    passed: int
    p: int
    passing_mean: float | None


@dataclass(frozen=True)
class Counted:
    """What an arm's finished trials say of the tokens they used: how many were finished, and
    — over the measured ones — how many there are and the mean input and the mean output."""

    finished: int
    n: int
    mean_input: float | None
    mean_output: float | None


def timed(trials: Sequence[EvalTrial]) -> Timed:
    """The agent time of an arm's ``trials`` as its report counts it: over the finished trials
    — done, with an outcome, an excluded outcome among them — those that hold a value give the
    mean of all and, of those that passed, the passing mean; each is counted beside the
    finished and the passed."""
    finished = [one for one in trials if _finished(one)]
    valued = [one.agent_wall_seconds for one in finished if one.agent_wall_seconds is not None]
    passing = [
        one.agent_wall_seconds
        for one in finished
        if one.agent_wall_seconds is not None and one.outcome == Outcome.PASSED.value
    ]
    return Timed(
        finished=len(finished),
        n=len(valued),
        all_mean=_mean(valued),
        passed=sum(one.outcome == Outcome.PASSED.value for one in finished),
        p=len(passing),
        passing_mean=_mean(passing),
    )


def tokens(trials: Sequence[EvalTrial]) -> Counted:
    """The tokens of an arm's ``trials`` as its report counts them: a trial is measured where
    it is finished and holds both an input and an output count, and the mean input and the
    mean output are over the measured trials, counted beside the finished."""
    finished = [one for one in trials if _finished(one)]
    spent = [counts for one in finished if (counts := _counts(one)) is not None]
    return Counted(
        finished=len(finished),
        n=len(spent),
        mean_input=_mean([counts[0] for counts in spent]),
        mean_output=_mean([counts[1] for counts in spent]),
    )


def _counts(one: EvalTrial) -> tuple[int, int] | None:
    """The input and the output a trial counted, or None where it counted one of them not at
    all — the rule its report measures a trial by."""
    if one.input_tokens is None or one.output_tokens is None:
        return None
    return one.input_tokens, one.output_tokens


def _mean(values: Sequence[float]) -> float | None:
    """The mean of the ``values``, or None where there are none: never a zero that was not
    measured."""
    return sum(values) / len(values) if values else None


TOOL_CALL = "tool_call"  # the kind of a transcript's event that is a call of a tool
KEPT_FAILED_ONLY = "transcripts kept for failed trials only"
KEPT_NONE = "transcripts kept for none"
_CLI = "cli"  # the adapter that emits no events
STORED_ALL = "all"  # a run's rule that keeps every trial's transcript
STORED_NONE = "none"  # and the one that keeps no transcript


@dataclass(frozen=True)
class Called:
    """An arm's tool calls per trial: the mean and the median over its finished trials that
    hold a count, how many that is beside the finished, and how many finished trials hold
    none; whether a counted trial's transcript was cut, so that the figures are a lower
    bound; and, where the arm cannot be measured, why."""

    finished: int
    n: int
    missing: int
    mean: float | None
    median: float | None
    lower_bound: bool
    unmeasured: str | None


def tool_calls(catalog: FileCatalog, store: EvalStore, trial: EvalTrial) -> tuple[int | None, bool]:
    """The tool calls ``trial``'s agent made — the tool-call events of the transcript the run
    kept for it — and whether that transcript was cut, so that the count is short of the whole;
    no count where none was kept or where it does not read."""
    kept = [one for one in store.artifacts(trial.trial_id) if one.kind == TRANSCRIPT]
    if not kept:
        return None, False
    artifact = kept[0]
    try:
        events = decode_events(load_transcript(catalog, artifact))
    except (BadTranscript, BlobStoreError, CatalogError, UnicodeDecodeError):
        return None, artifact.truncated
    return sum(one.kind == TOOL_CALL for one in events), artifact.truncated


def called(
    catalog: FileCatalog,
    store: EvalStore,
    trials: Sequence[EvalTrial],
    *,
    why: str | None = None,
) -> Called:
    """An arm's tool calls per trial over its ``trials``, as its report counts them: over the
    finished trials — done, with an outcome — those that hold a count give the mean and the
    median, counted beside the finished and beside those that hold none; where any counted
    trial's transcript was cut the figures are a lower bound — a cut transcript that cannot be
    read holds no count, and makes them none. Where the arm cannot be measured ``why`` stands
    instead of every figure."""
    finished = [one for one in trials if _finished(one)]
    if why is not None:
        return Called(len(finished), 0, len(finished), None, None, False, why)
    found = [tool_calls(catalog, store, one) for one in finished]
    counts = [count for count, _ in found if count is not None]
    return Called(
        finished=len(finished),
        n=len(counts),
        missing=len(finished) - len(counts),
        mean=_mean(counts),
        median=_median(counts),
        lower_bound=any(cut for count, cut in found if count is not None),
        unmeasured=None,
    )


def unmeasured_by(stored: Mapping[str, Any], arm: EvalArm, at_hand: EvalConfig) -> str | None:
    """Why ``arm``'s tool calls cannot be counted, from the config its run stored — ``stored``,
    as the dict it was written — with the config ``at_hand`` standing in for what it does not
    say; None where the run kept every trial's transcript and the arm's adapter emits events."""
    rule = _said(stored, "replay", "store")
    if rule is None:
        rule = at_hand.replay.store
    if rule != STORED_ALL:
        return KEPT_NONE if rule == STORED_NONE else KEPT_FAILED_ONLY
    adapter = _stored_adapter(stored, arm.harness)
    if adapter is None:
        adapter = next((one.adapter for one in at_hand.harnesses if one.name == arm.harness), None)
    if adapter == _CLI:
        return f"the {_CLI} adapter emits no events"
    return None


def _stored_adapter(stored: Mapping[str, Any], harness: str) -> str | None:
    """The adapter of the ``harness`` the ``stored`` config names, None where it names no such
    one: a run stores its harnesses as a list of specs, each with its name."""
    named = _said(stored, "harnesses")
    if not isinstance(named, list):
        return None
    return next(
        (
            one["adapter"]
            for one in named
            if isinstance(one, dict)
            and one.get("name") == harness
            and isinstance(one.get("adapter"), str)
        ),
        None,
    )


def _said(stored: Mapping[str, Any], *path: str) -> Any:
    """What the ``stored`` config says at ``path``, None where it says nothing there."""
    found: Any = stored
    for key in path:
        if not isinstance(found, Mapping):
            return None
        found = found.get(key)
    return found


def _median(values: Sequence[float]) -> float | None:
    """The median of the ``values`` — of an even count, the mean of the two in the middle — or
    None where there are none."""
    ordered = sorted(values)
    if not ordered:
        return None
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2


CUT_FLAG = "token_budget_exceeded"  # the flag of a trial the per-trial token cap stopped
_CUT_OFF = "{cut} of {finished} cut off by the cap"  # how a page says of an arm what the cap did


def cut_off(trials: Iterable[EvalTrial]) -> int:
    """How many of an arm's ``trials`` the per-trial token cap cut off: the finished ones — done,
    with an outcome, whatever it is — that carry the flag ``token_budget_exceeded``. A trial the
    cap stopped had spent only what it had spent when it stopped, so over the cut-off trials an
    arm's tokens and its cost are lower bounds; one that had written a patch is graded as any
    other trial, and nothing here moves a score."""
    return sum(1 for one in trials if _finished(one) and CUT_FLAG in one.flags)


def cut_off_mark(cut: int, finished: int) -> str:
    """How a page says of an arm that ``cut`` of its ``finished`` trials were cut off by the
    per-trial token cap — the same words wherever a page says it — and nothing where none were."""
    return _CUT_OFF.format(cut=cut, finished=finished) if cut else ""


# --- a cohort over time --------------------------------------------------------------------------

BY_MODEL = "model"  # a series per model, the harness fixed
BY_HARNESS = "harness"  # a series per harness, the model fixed


@dataclass(frozen=True)
class Moment:
    """One arm of one run on a trend: when it ran, what it made of its tasks, and what tells
    it from the arm before it in its series. A moment as made says nothing and is joined to
    the one before it; ``trends`` has each after the first of its series say how it differs
    from the one before it, and whether a line joins them."""

    run: EvalRun
    arm: EvalArm
    report: ArmReport | None
    adapter: str | None
    # How many of the arm's finished trials the per-trial token cap cut off.
    cut: int
    differences: tuple[str, ...] = ()
    joined: bool = True

    @property
    def unfinished(self) -> bool:
        """Whether the run was not finished, or the arm has a trial it planned and never
        finished."""
        return self.report is not None and (
            self.run.status != FINISHED or self.report.finished_trials < self.report.planned_trials
        )

    @property
    def incomplete(self) -> bool:
        """Whether nothing can be said of the arm yet, or not all of it: its run finished no
        trial, was not finished, or left some of the arm's trials unfinished."""
        return self.report is None or self.unfinished

    @property
    def hollow(self) -> bool:
        """Whether the point is drawn hollow: it is incomplete, or its arm is unreliable."""
        return self.incomplete or (self.report is not None and self.report.unreliable)

    @property
    def marks(self) -> tuple[str, ...]:
        """What the point is said to be, in words, for the table beside the chart."""
        if self.report is None:
            return ("no finished trials",)
        said: tuple[str, ...] = ()
        if self.unfinished:
            said += ("incomplete",)
        if self.report.unreliable:
            said += ("unreliable",)
        if mark := cut_off_mark(self.cut, self.report.finished_trials):
            said += (mark,)
        return said


@dataclass(frozen=True)
class Trend:
    """One series of a trend: the arms of one facet's value across a cohort's runs, in the
    order the runs were made."""

    name: str
    moments: tuple[Moment, ...]


@dataclass(frozen=True)
class Trends:
    """A cohort's runs over time, read by one facet."""

    facet: str
    fixed: str
    series: tuple[Trend, ...]


def trends(
    store: EvalStore,
    catalog: FileCatalog,
    config: EvalConfig,
    cohort: tuple[str, str],
    facet: str,
    fixed: str,
    superseded: bool = False,
    baselines: bool = False,
) -> Trends:
    """The ``cohort``'s runs — of one task set and one prompt template — over time, read by
    ``facet``: by model with the harness ``fixed``, or by harness with the model fixed. One
    series per facet value, holding that value's arm from every run that has one, in the order
    the runs were made; each arm with its run's report — built as a run's page builds it, over
    no costs — or with none where its run finished no trial, and with how many of its finished
    trials the token cap cut off. Each arm after the first of its series says how it differs
    from those before it, and whether a line joins it to the point before it: nothing joins two
    whose harness version, adapter, params, budget, epochs or setup differ. No point is dropped.
    A run that was set aside as superseded is no point of a timeline — it is not to be read as
    a result — and is left out unless ``superseded`` asks for it."""
    # Each run with its setup as a comparison reads it: a point under another setup than the
    # one before it is joined to no line, as compare ranks no such pair.
    runs = [
        replace(one, setup_hash=setup_known(store, one))
        for one in sorted(
            (
                one
                for one in store.list_runs()
                if (one.task_set_hash, one.prompt_hash) == cohort
                and (superseded or not one.superseded)
                and (baselines or one.baseline_json is None)
            ),
            key=lambda one: (one.created_at, one.run_id),
        )
    ]
    series: dict[str, list[Moment]] = {}
    for run in runs:
        try:
            report: Report | None = build_report(
                store, run.run_id, catalog=catalog, config=config, costs={}
            )
        except EmptyReportError:
            report = None
        stored = load_blob_config(catalog, run.config_blob)
        reported = {one.arm_id: one for one in report.arms} if report is not None else {}
        trials = store.trials(run.run_id)
        for arm in store.arms(run.run_id):
            value: str | None
            if run.baseline_json is not None and arm.arm_id == "human" and baselines:
                # asked for: the human stands in a series of its own, the one harness no
                # cohort fixes
                value = "human"
            elif (value := _faceted(arm, facet, fixed)) is None:
                continue
            series.setdefault(value, []).append(
                Moment(
                    run,
                    arm,
                    reported.get(arm.arm_id),
                    _stored_adapter(stored, arm.harness),
                    cut_off(one for one in trials if one.arm_id == arm.arm_id),
                )
            )
    return Trends(
        facet, fixed, tuple(Trend(value, _differing(moments)) for value, moments in series.items())
    )


def _faceted(arm: EvalArm, facet: str, fixed: str) -> str | None:
    """The series ``arm`` belongs to by ``facet``, the other of its model and its harness being
    ``fixed``; None where that other is not."""
    if facet == BY_HARNESS:
        return arm.harness if arm.model == fixed else None
    return arm.model if arm.harness == fixed else None


def _differing(moments: Sequence[Moment]) -> tuple[Moment, ...]:
    """The ``moments`` of one series, each after the first saying how it differs from the
    moments before it, and whether a line joins it to the point before it."""
    told = []
    for number, moment in enumerate(moments):
        # the first is compared with the none before it, and nothing comes of that
        said = _differences(moments[:number], moment)
        told.append(
            replace(
                moment,
                differences=tuple(kind if not how else f"{kind} {how}" for kind, how in said),
                joined=not any(kind in _CUTS for kind, _ in said),
            )
        )
    return tuple(told)


def _differences(before: Sequence[Moment], after: Moment) -> tuple[tuple[str, str], ...]:
    """How ``after`` differs from the moments ``before`` it, each as what differs and how it
    reads — empty where how is only that it does — in a fixed order. Each thing is taken of
    the moment itself and of the last before it that has it: a run that finished no trial
    has no epochs, and one whose stored config cannot be read has no adapter, and neither
    hides a change between the runs around it. The harness version alone is taken of the
    point right before: a version nobody recorded is not one two points can be alike in, so
    it is named on each side of it and no line joins across it."""
    mine = _fields(after)
    said: list[tuple[str, str]] = []
    for kind, is_now in mine.items():
        if kind == "harness version" and isinstance(is_now, str):
            if before and (change := _version_change(before[-1].arm.harness_version, is_now)):
                said.append(change)
            continue
        was = _last_known(before, kind)
        if was is not None and is_now is not None and was != is_now:
            said.append((kind, "" if kind in _WORDLESS else f"{was} → {is_now}"))
    return tuple(said)


def _version_change(was: str, now: str) -> tuple[str, str] | None:
    """How the harness version changed from the point before to this one, as a difference is
    named — or None where nothing is to be said, the two being one recorded version. A version
    nobody recorded is unknown: from a recorded one, between two unknown ones, and into a
    recorded one it is named, so that no line joins the two points."""
    if was == now:
        return None if was else ("harness version", UNKNOWN)
    return ("harness version", f"{was or UNKNOWN} → {now or UNKNOWN}")


def _fields(moment: Moment) -> dict[str, object]:
    """What one moment is compared by another against, in the order a difference is named
    in; None where the moment cannot say."""
    return {
        "harness version": moment.arm.harness_version,
        "adapter": moment.adapter,
        "params": moment.arm.params_json,
        "budget": moment.run.budget_json,
        "epochs": _epochs_of(moment),
        "sandbox backend": moment.run.sandbox_backend,
        "assay version": moment.run.assay_version,
        "setup": moment.run.setup_hash,
    }


def _last_known(before: Sequence[Moment], kind: str) -> object:
    """The ``kind`` of the last of the ``before`` that has it, None where none does."""
    for one in reversed(before):
        if (value := _fields(one)[kind]) is not None:
            return value
    return None


def _epochs_of(moment: Moment) -> int | None:
    """The epochs the moment's run planned each task over, None where its report is none."""
    return moment.report.k_epochs if moment.report is not None else None


FINISHED = "finished"  # a run's status once it has run its course
UNKNOWN = "unknown"  # a harness version nobody recorded, as a difference or a note says it
UNKNOWN_VERSION = "version unknown"  # the same, as a table's cell of the version says it
_CUTS = frozenset(
    {"harness version", "adapter", "params", "budget", "epochs", "setup"}
)  # the differences that cut a series: no line joins across them
_WORDLESS = frozenset(
    {"params", "budget", "setup"}
)  # said to differ, not how: their texts are long
