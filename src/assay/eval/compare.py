"""Same-task paired comparison of two or more arms with the verdict table of 7.3 (EV13)."""

from __future__ import annotations

import itertools
import json
import math
import statistics
from collections.abc import Sequence
from dataclasses import dataclass, replace
from operator import attrgetter
from typing import Any, TypedDict

from assay.catalog.store import FileCatalog
from assay.eval.paired import holm, mcnemar_exact, mde, paired_bootstrap_ci, sign_flip_test
from assay.eval.report import StatsSettings, load_blob_config, stats_settings
from assay.eval.stats import dropped_tasks, task_scores, valid_trial_count
from assay.eval.store import EvalArm, EvalRun, EvalStore, EvalStoreError, EvalTrial
from assay.eval.types import EvalConfig
from assay.types import Outcome

UNMATCHED = "unmatched"
TIE = "tie"
BETTER = "better"
BETTER_BUT_UNDERPOWERED = "better_but_underpowered"

MCNEMAR = "exact McNemar"
SIGN_FLIP = "sign-flip permutation"

# 7.3: a verdict needs a gap of at least three percentage points and a p-value under 0.05.
MIN_GAP = 0.03
ALPHA = 0.05
# Standard normal quantiles, for a two-sided 95% test and for 80% power. Their sum times
# the standard error of the paired differences is the gap a test on them detects.
_Z_975 = 1.959964
_Z_80 = 0.841621


class EmptyComparisonError(ValueError):
    """Raised when two arms share no task that has a valid trial in both."""


@dataclass(frozen=True)
class ArmRef:
    """One arm of one run, written ``RUN_ID:ARM_ID`` on the command line."""

    run_id: str
    arm_id: str

    def __str__(self) -> str:
        return f"{self.run_id}:{self.arm_id}"

    @classmethod
    def parse(cls, text: str) -> ArmRef:
        """Read ``RUN_ID:ARM_ID``. A run id has no colon, so the last one separates."""
        run_id, sep, arm_id = text.rpartition(":")
        if not sep or not run_id or not arm_id:
            raise ValueError(f"expected an arm as RUN:ARM, got {text!r}")
        return cls(run_id, arm_id)

    @classmethod
    def stored(cls, store: EvalStore) -> str:
        """Every arm there is, as ``RUN:ARM`` and sorted, for an arm written some other way."""
        said = sorted(
            f"{run.run_id}:{arm.arm_id}"
            for run in store.list_runs()
            for arm in store.arms(run.run_id)
        )
        return f"Arms stored: {', '.join(said)}" if said else "No arm is stored"


@dataclass(frozen=True)
class Comparison:
    """Arm ``a`` against arm ``b`` on the tasks valid in both.

    ``a_pass_b_fail`` and ``b_pass_a_fail`` are the table's ``b`` and ``c``. ``delta`` is
    ``mean(s_b - s_a)``, a fraction, as are ``ci`` and ``mde``. ``p_adjusted`` is the
    p-value the verdict was taken on: Holm-adjusted when more than two arms were asked
    for, and then equal to ``p_raw``. An unmatched pair carries no statistics.

    The ``status`` and count fields say how far each arm's run got: ``incomplete`` when
    a run did not finish or an arm still has planned trials unfinished.
    """

    a: ArmRef
    b: ArmRef
    verdict: str
    better: ArmRef | None
    unmatched_reason: str | None
    n_tasks: int
    dropped_a: tuple[str, ...]
    dropped_b: tuple[str, ...]
    pass_at_1_a: float | None
    pass_at_1_b: float | None
    a_pass_b_fail: int
    b_pass_a_fail: int
    both_pass: int
    both_fail: int
    discordance: float | None
    correlation: float | None
    delta: float | None
    ci: tuple[float, float] | None
    test: str | None
    p_raw: float | None
    p_adjusted: float | None
    mde: float | None
    status_a: str
    status_b: str
    valid_a: int
    planned_a: int
    valid_b: int
    planned_b: int
    unfinished_a: int
    unfinished_b: int
    incomplete: bool


@dataclass(frozen=True)
class ComparisonSet:
    """Every pair asked for, in order."""

    comparisons: tuple[Comparison, ...]


def decide_verdict(
    delta: float, ci: tuple[float, float], p_adjusted: float, mde: float
) -> tuple[str, str | None]:
    """The verdict of 7.3 for two arms on the same tasks, and the side it favours.

    A ``tie`` unless the paired interval excludes 0, the p-value is under 0.05 and the
    gap is at least three points. Then the arm with the higher pass@1 is ``better`` when
    the run could have detected a gap this small, and ``better_but_underpowered`` when it
    could not. The side is ``"a"``, ``"b"`` or, for a tie, ``None``.

    ``mde < gap`` is the test, strictly. The MDE never exceeds the discordance: when no
    gap at all is detectable with 80% power it comes back equal to the largest one there
    could be, and a gap of just that size is the least reliable case, not a clean one.
    """
    gap = abs(delta)
    if not ((ci[0] > 0.0 or ci[1] < 0.0) and p_adjusted < ALPHA and gap >= MIN_GAP):
        return TIE, None
    detectable = mde < gap
    return (BETTER if detectable else BETTER_BUT_UNDERPOWERED), "b" if delta > 0.0 else "a"


def compare(
    store: EvalStore,
    *arms: ArmRef | str,
    catalog: FileCatalog | None = None,
    config: EvalConfig | None = None,
) -> ComparisonSet:
    """Compare every pair of ``arms`` (two or more) on the tasks valid in both.

    Each pair gets the statistics of 7.3 and the verdict taken on them. With more than
    two arms the p-values are Holm-adjusted across the pairs that could be compared. A
    pair whose runs differ in task-set or prompt hash is ``unmatched`` and gets none.

    The resample counts come from the config the first arm's run stored, and after that
    from ``config``, as the report reads them. The random seed is that run's.

    An arm that is no run's, that a run does not have, or that is written some other way
    than ``RUN:ARM``, is refused with what it is and what there is to choose from.
    """
    try:
        refs = tuple(a if isinstance(a, ArmRef) else ArmRef.parse(a) for a in arms)
    except ValueError as error:
        raise ValueError(f"{error}. {ArmRef.stored(store)}") from None
    if len(refs) < 2:
        raise ValueError(f"compare needs at least two arms, got {len(refs)}")

    loaded = _load_arms(store, refs)

    comparisons = []
    for a_ref, b_ref in itertools.combinations(refs, 2):
        a, b = loaded[a_ref], loaded[b_ref]
        run = a.run
        comparisons.append(
            _pair(
                a,
                b,
                settings=stats_settings(load_blob_config(catalog, run.config_blob), config),
                seed=run.seed,
            )
        )
    return ComparisonSet(_holm_adjusted(comparisons, len(refs)))


@dataclass(frozen=True)
class _Arm:
    ref: ArmRef
    run: EvalRun
    trials: tuple[EvalTrial, ...]
    scores: dict[str, float]


def _load_arms(store: EvalStore, refs: Sequence[ArmRef]) -> dict[ArmRef, _Arm]:
    """Each arm of ``refs`` with its run and its trials; an arm that is no run's, or that its
    run does not have, is refused with what it is and what there is to choose from."""
    runs: dict[str, EvalRun] = {}
    for ref in refs:
        if ref.run_id not in runs:
            run = store.get_run(ref.run_id)
            if run is None:
                raise EvalStoreError(f"unknown run: {ref.run_id!r}. {_runs_stored(store)}")
            runs[ref.run_id] = run
    return {ref: _load_arm(store, ref, runs[ref.run_id]) for ref in refs}


def _runs_stored(store: EvalStore) -> str:
    """The runs there are, for a run id that is none of them."""
    ids = sorted(run.run_id for run in store.list_runs())
    return f"Runs stored: {', '.join(ids)}" if ids else "No run is stored"


def _load_arm(store: EvalStore, ref: ArmRef, run: EvalRun) -> _Arm:
    arms = store.arms(ref.run_id)
    if all(arm.arm_id != ref.arm_id for arm in arms):
        said = f"run {ref.run_id!r} has no arm {ref.arm_id!r}. Its arms: "
        said += ", ".join(sorted(arm.arm_id for arm in arms)) if arms else "none"
        elsewhere = sorted(
            other.run_id
            for other in store.list_runs()
            if other.run_id != ref.run_id
            and any(arm.arm_id == ref.arm_id for arm in store.arms(other.run_id))
        )
        if elsewhere:
            held = ", ".join(f"run {held_by!r}" for held_by in elsewhere)
            said += f". Arm {ref.arm_id!r} is in {held}"
        raise EvalStoreError(said)
    trials = store.trials(ref.run_id, arm_id=ref.arm_id)
    return _Arm(ref, run, trials, task_scores(trials))


def _finished(trial: EvalTrial) -> bool:
    return trial.status == "done" and trial.outcome is not None


class _Coverage(TypedDict):
    """How far each arm's run got, for the banner and the coverage table."""

    status_a: str
    status_b: str
    valid_a: int
    planned_a: int
    valid_b: int
    planned_b: int
    unfinished_a: int
    unfinished_b: int
    incomplete: bool


def _coverage(a: _Arm, b: _Arm) -> _Coverage:
    return {
        "status_a": a.run.status,
        "status_b": b.run.status,
        "valid_a": valid_trial_count(a.trials),
        "planned_a": len(a.trials),
        "valid_b": valid_trial_count(b.trials),
        "planned_b": len(b.trials),
        "unfinished_a": _unfinished(a),
        "unfinished_b": _unfinished(b),
        "incomplete": _incomplete(a) or _incomplete(b),
    }


def _pair(a: _Arm, b: _Arm, *, settings: StatsSettings, seed: int) -> Comparison:
    """One comparison. An unmatched pair carries its reason and nothing else."""
    reason = _unmatched_reason(a.run, b.run)
    if reason is not None:
        return Comparison(
            a=a.ref,
            b=b.ref,
            verdict=UNMATCHED,
            better=None,
            unmatched_reason=reason,
            n_tasks=0,
            dropped_a=(),
            dropped_b=(),
            pass_at_1_a=None,
            pass_at_1_b=None,
            a_pass_b_fail=0,
            b_pass_a_fail=0,
            both_pass=0,
            both_fail=0,
            discordance=None,
            correlation=None,
            delta=None,
            ci=None,
            test=None,
            p_raw=None,
            p_adjusted=None,
            mde=None,
            **_coverage(a, b),
        )

    seen = (
        a.scores.keys()
        | b.scores.keys()
        | set(dropped_tasks(a.trials))
        | set(dropped_tasks(b.trials))
    )
    dropped_a = tuple(sorted(seen - a.scores.keys()))
    dropped_b = tuple(sorted(seen - b.scores.keys()))
    common = sorted(a.scores.keys() & b.scores.keys())
    if not common:
        raise EmptyComparisonError(
            f"{a.ref} and {b.ref} have no task valid in both"
            f" (dropped from a: {', '.join(dropped_a) or 'none'};"
            f" from b: {', '.join(dropped_b) or 'none'})"
        )
    pairs = [(a.scores[task], b.scores[task]) for task in common]
    d = [y - x for x, y in pairs]
    n = len(d)
    delta = sum(d) / n
    ci = paired_bootstrap_ci(d, resamples=settings.bootstrap, seed=seed)

    a_pass_b_fail = sum(1 for x, y in pairs if x == 1.0 and y == 0.0)
    b_pass_a_fail = sum(1 for x, y in pairs if y == 1.0 and x == 0.0)
    discordant = sum(1 for x, y in pairs if x != y)
    if all(x in (0.0, 1.0) and y in (0.0, 1.0) for x, y in pairs):
        # Binary scores: the exact test on the discordant tasks. With none discordant the
        # MDE is taken at the smallest discordance one task could show.
        test = MCNEMAR
        p_raw = mcnemar_exact(a_pass_b_fail, b_pass_a_fail)
        mde_value = mde(n, max(discordant / n, 1.0 / n))
    else:
        test = SIGN_FLIP
        p_raw = sign_flip_test(d, draws=settings.permutations, seed=seed)
        mde_value = (_Z_975 + _Z_80) * statistics.pstdev(d) / math.sqrt(n)

    return _decided(
        Comparison(
            a=a.ref,
            b=b.ref,
            verdict=TIE,
            better=None,
            unmatched_reason=None,
            n_tasks=n,
            dropped_a=dropped_a,
            dropped_b=dropped_b,
            pass_at_1_a=sum(x for x, _ in pairs) / n,
            pass_at_1_b=sum(y for _, y in pairs) / n,
            a_pass_b_fail=a_pass_b_fail,
            b_pass_a_fail=b_pass_a_fail,
            both_pass=sum(1 for x, y in pairs if x == 1.0 and y == 1.0),
            both_fail=sum(1 for x, y in pairs if x == 0.0 and y == 0.0),
            discordance=discordant / n,
            correlation=_correlation(pairs),
            delta=delta,
            ci=ci,
            test=test,
            p_raw=p_raw,
            p_adjusted=p_raw,
            mde=mde_value,
            **_coverage(a, b),
        ),
        p_raw,
    )


def _unmatched_reason(a: EvalRun, b: EvalRun) -> str | None:
    """Why two runs' arms cannot be ranked against each other, if they cannot: each field the
    rule needs equal and is not, with what each run holds, the first arm's run first."""
    said = []
    for field, named in (
        ("task_set_hash", "task-set hashes differ"),
        ("prompt_hash", "prompt-template hashes differ"),
    ):
        if getattr(a, field) != getattr(b, field):
            said.append(
                f"{named}: {getattr(a, field)} in {a.run_id}, {getattr(b, field)} in {b.run_id}"
            )
    return "; ".join(said) or None


def _unfinished(arm: _Arm) -> int:
    """Planned trials of ``arm`` that have not finished."""
    return sum(1 for t in arm.trials if not _finished(t))


def _incomplete(arm: _Arm) -> bool:
    """An arm of a run that did not finish, or that still has a trial unfinished."""
    return arm.run.status != "finished" or _unfinished(arm) > 0


def _correlation(pairs: Sequence[tuple[float, float]]) -> float | None:
    """Pearson's r of the two arms' per-task scores; ``None`` when either has no spread."""
    n = len(pairs)
    if n < 2:
        return None
    xs = [x for x, _ in pairs]
    ys = [y for _, y in pairs]
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    cov = sum((x - mean_x) * (y - mean_y) for x, y in pairs)
    spread_x = sum((x - mean_x) ** 2 for x in xs)
    spread_y = sum((y - mean_y) ** 2 for y in ys)
    if spread_x == 0.0 or spread_y == 0.0:
        return None
    return cov / math.sqrt(spread_x * spread_y)


def _decided(cmp: Comparison, p_adjusted: float) -> Comparison:
    """``cmp`` with its verdict taken on the p-value it is reported with."""
    assert cmp.delta is not None and cmp.ci is not None and cmp.mde is not None
    verdict, side = decide_verdict(cmp.delta, cmp.ci, p_adjusted, cmp.mde)
    better = None if side is None else cmp.b if side == "b" else cmp.a
    return replace(cmp, verdict=verdict, better=better, p_adjusted=p_adjusted)


def _holm_adjusted(comparisons: Sequence[Comparison], n_arms: int) -> tuple[Comparison, ...]:
    """The comparisons with their p-values Holm-adjusted when more than two arms were asked for.

    Only pairs that have a p-value are in the family: an unmatched pair is not a test.
    """
    out = list(comparisons)
    if n_arms <= 2:
        return tuple(out)
    tested = [(i, cmp.p_raw) for i, cmp in enumerate(out) if cmp.p_raw is not None]
    for (i, _), adjusted in zip(tested, holm([p for _, p in tested]), strict=True):
        out[i] = _decided(out[i], adjusted)
    return tuple(out)


def render_text(result: ComparisonSet) -> str:
    """Render the comparisons for the terminal: banners, then each pair, then the note."""
    lines: list[str] = [
        f"BANNER: INCOMPLETE (run {run_id}, {why})" for run_id, why in _incomplete_runs(result)
    ]
    # More than one pair means more than two arms, and so adjusted p-values.
    family = (
        sum(1 for cmp in result.comparisons if cmp.p_raw is not None)
        if len(result.comparisons) > 1
        else None
    )
    compared = False
    for cmp in result.comparisons:
        if lines:
            lines.append("")
        lines.extend(_render_pair(cmp, family=family))
        compared = compared or cmp.unmatched_reason is None
    if compared:
        lines.append("")
        lines.append(
            "note: the interval describes these tasks (one to three repositories), not all code."
        )
    return "\n".join(lines).rstrip() + "\n"


def render_json(result: ComparisonSet) -> str:
    """Render the comparisons as JSON carrying the exact same numbers as the text."""
    return json.dumps({"comparisons": [_json_pair(cmp) for cmp in result.comparisons]}, indent=2)


def _incomplete_runs(result: ComparisonSet) -> list[tuple[str, str]]:
    """Each run with an arm that did not get through everything, once: its id and why."""
    out: list[tuple[str, str]] = []
    for cmp in result.comparisons:
        for ref, status, unfinished in (
            (cmp.a, cmp.status_a, cmp.unfinished_a),
            (cmp.b, cmp.status_b, cmp.unfinished_b),
        ):
            if status != "finished":
                entry = (ref.run_id, f"status {status}")
            elif unfinished:
                entry = (ref.run_id, f"status finished, {unfinished} trial(s) unfinished")
            else:
                continue
            if entry not in out:
                out.append(entry)
    return out


def _render_pair(cmp: Comparison, *, family: int | None) -> list[str]:
    """One pair's block. An unmatched pair says why it is not ranked, and nothing else."""
    head = f"compare: {cmp.a} (a) vs {cmp.b} (b)"
    if cmp.unmatched_reason is not None:
        return [
            head,
            f"  verdict: {UNMATCHED} ({cmp.unmatched_reason})",
            "  The two arms did not run the same tasks under the same prompts,"
            " so they are not ranked.",
        ]
    assert (
        cmp.delta is not None
        and cmp.ci is not None
        and cmp.mde is not None
        and cmp.discordance is not None
        and cmp.pass_at_1_a is not None
        and cmp.pass_at_1_b is not None
        and cmp.test is not None
        and cmp.p_raw is not None
        and cmp.p_adjusted is not None
    )
    correlation = "NA" if cmp.correlation is None else f"{cmp.correlation:.2f}"
    p_note = (
        f"; Holm-adjusted over {family} comparisons, raw {cmp.p_raw:.3g}"
        if family is not None
        else ""
    )
    lines = [
        head,
        f"  tasks valid in both: {cmp.n_tasks}",
        f"  dropped from a ({len(cmp.dropped_a)}): {_names(cmp.dropped_a)}",
        f"  dropped from b ({len(cmp.dropped_b)}): {_names(cmp.dropped_b)}",
    ]
    if cmp.incomplete:
        lines.append(
            f"  coverage (valid/planned): a={cmp.valid_a}/{cmp.planned_a}"
            f"  b={cmp.valid_b}/{cmp.planned_b}"
        )
    lines.extend(
        [
            f"  pass@1 on the {cmp.n_tasks} tasks valid in both:"
            f" a={cmp.pass_at_1_a:.1%}  b={cmp.pass_at_1_b:.1%}",
            f"  b (a passed, b failed)={cmp.a_pass_b_fail}"
            f"  c (b passed, a failed)={cmp.b_pass_a_fail}"
            f"  both passed={cmp.both_pass}  both failed={cmp.both_fail}"
            f"  discordance={cmp.discordance:.1%}",
            f"  correlation of the per-task scores: {correlation}",
            f"  delta = mean(s_b - s_a) = {cmp.delta * 100:+.1f} points"
            f"  paired bootstrap 95% CI"
            f" [{cmp.ci[0] * 100:+.1f}, {cmp.ci[1] * 100:+.1f}] points",
            f"  p = {cmp.p_adjusted:.3g} ({cmp.test}{p_note})",
            f"  MDE {cmp.mde * 100:.1f} points (the gap this run detects with 80% power)",
        ]
    )
    if cmp.better is None:
        lines.append(f"  verdict: {cmp.verdict}")
        # The strict test that withholds "better" also makes a tie one of no evidence.
        if not cmp.mde < abs(cmp.delta):
            lines.append(
                "  not detectable at this sample size: a "
                f"{abs(cmp.delta) * 100:.1f}-point gap is no larger than the MDE"
                f" ({cmp.mde * 100:.1f} points) at discordance {cmp.discordance:.1%}."
                " This is absence of evidence, not evidence of no difference."
            )
    else:
        side = "b" if cmp.better == cmp.b else "a"
        lines.append(f"  verdict: {cmp.verdict} ({side}: {cmp.better})")
    return lines


def _names(tasks: Sequence[str]) -> str:
    return ", ".join(tasks) or "none"


def _json_pair(cmp: Comparison) -> dict[str, Any]:
    return {
        "a": str(cmp.a),
        "b": str(cmp.b),
        "verdict": cmp.verdict,
        "better": None if cmp.better is None else str(cmp.better),
        "unmatched_reason": cmp.unmatched_reason,
        "n_tasks": cmp.n_tasks,
        "dropped_a": list(cmp.dropped_a),
        "dropped_b": list(cmp.dropped_b),
        "status_a": cmp.status_a,
        "status_b": cmp.status_b,
        "coverage_a": [cmp.valid_a, cmp.planned_a],
        "coverage_b": [cmp.valid_b, cmp.planned_b],
        "incomplete": cmp.incomplete,
        "pass_at_1_a": cmp.pass_at_1_a,
        "pass_at_1_b": cmp.pass_at_1_b,
        "a_pass_b_fail": cmp.a_pass_b_fail,
        "b_pass_a_fail": cmp.b_pass_a_fail,
        "both_pass": cmp.both_pass,
        "both_fail": cmp.both_fail,
        "discordance": cmp.discordance,
        "correlation": cmp.correlation,
        "delta": cmp.delta,
        "ci": None if cmp.ci is None else list(cmp.ci),
        "test": cmp.test,
        "p_raw": cmp.p_raw,
        "p_adjusted": cmp.p_adjusted,
        "mde": cmp.mde,
    }


# --- where two arms disagree, task by task --------------------------------------------------------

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
    loaded = _load_arms(store, (a_ref, b_ref))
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


@dataclass(frozen=True)
class Member:
    """An arm of a cohort: its reference, the run it is of and the arm's own record."""

    ref: ArmRef
    run: EvalRun
    arm: EvalArm


@dataclass(frozen=True)
class Cohort:
    """The arms chosen that compare joins — of runs with one task set and one prompt template
    — with the tasks planned among them, each counted once."""

    task_set_hash: str
    prompt_hash: str
    members: tuple[Member, ...]
    n_tasks: int


def cohorts(store: EvalStore, *arms: ArmRef | str) -> tuple[Cohort, ...]:
    """``arms`` grouped by the rule of :func:`compare`, a run's task-set and prompt hashes: a
    group's arms in the order they were named, and the groups in the order of the first arm in
    each. An arm that is no run's, that a run does not have, or that is written some other way
    than ``RUN:ARM``, is refused as compare refuses it."""
    try:
        refs = tuple(one if isinstance(one, ArmRef) else ArmRef.parse(one) for one in arms)
    except ValueError as error:
        raise ValueError(f"{error}. {ArmRef.stored(store)}") from None
    loaded = _load_arms(store, refs)
    by_run: dict[tuple[str, str], list[ArmRef]] = {}
    for ref in refs:
        run = loaded[ref].run
        by_run.setdefault((run.task_set_hash, run.prompt_hash), []).append(ref)
    return tuple(
        Cohort(
            task_set_hash=task_set,
            prompt_hash=prompt,
            members=tuple(Member(ref, loaded[ref].run, _record(store, ref)) for ref in named),
            n_tasks=len({one.task_id for ref in named for one in loaded[ref].trials}),
        )
        for (task_set, prompt), named in by_run.items()
    )


def _record(store: EvalStore, ref: ArmRef) -> EvalArm:
    """The arm's own record, which ``_load_arms`` has made sure is there."""
    return next(one for one in store.arms(ref.run_id) if one.arm_id == ref.arm_id)
