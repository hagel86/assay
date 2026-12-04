"""Same-task paired comparison of two or more arms with the verdict table of 7.3 (EV13)."""

from __future__ import annotations

import itertools
import math
import statistics
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import TypedDict

from assay.catalog.store import FileCatalog
from assay.eval.paired import holm, mcnemar_exact, mde, paired_bootstrap_ci, sign_flip_test
from assay.eval.report import StatsSettings, load_blob_config, stats_settings
from assay.eval.stats import dropped_tasks, task_scores, valid_trial_count
from assay.eval.store import EvalRun, EvalStore, EvalStoreError, EvalTrial
from assay.eval.types import EvalConfig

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


@dataclass(frozen=True)
class Comparison:
    """Arm ``a`` against arm ``b`` on the tasks valid in both.

    ``a_pass_b_fail`` and ``b_pass_a_fail`` are the table's ``b`` and ``c``. ``delta`` is
    ``mean(s_b - s_a)``, a fraction, as are ``ci`` and ``mde``. ``p_adjusted`` is the
    p-value the verdict was taken on: Holm-adjusted when more than two arms were asked
    for, and then equal to ``p_raw``. An unmatched pair carries no statistics.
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
    """
    refs = tuple(a if isinstance(a, ArmRef) else ArmRef.parse(a) for a in arms)
    if len(refs) < 2:
        raise ValueError(f"compare needs at least two arms, got {len(refs)}")

    runs: dict[str, EvalRun] = {}
    for ref in refs:
        if ref.run_id not in runs:
            run = store.get_run(ref.run_id)
            if run is None:
                raise EvalStoreError(f"unknown run: {ref.run_id!r}")
            runs[ref.run_id] = run
    loaded = {ref: _load_arm(store, ref, runs[ref.run_id]) for ref in refs}

    comparisons = []
    for a_ref, b_ref in itertools.combinations(refs, 2):
        a, b = loaded[a_ref], loaded[b_ref]
        run = runs[a_ref.run_id]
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


def _load_arm(store: EvalStore, ref: ArmRef, run: EvalRun) -> _Arm:
    if all(arm.arm_id != ref.arm_id for arm in store.arms(ref.run_id)):
        raise EvalStoreError(f"run {ref.run_id!r} has no arm {ref.arm_id!r}")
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
    incomplete: bool


def _coverage(a: _Arm, b: _Arm) -> _Coverage:
    return {
        "status_a": a.run.status,
        "status_b": b.run.status,
        "valid_a": valid_trial_count(a.trials),
        "planned_a": len(a.trials),
        "valid_b": valid_trial_count(b.trials),
        "planned_b": len(b.trials),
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
    """Why two runs' arms cannot be ranked against each other, if they cannot."""
    if a.task_set_hash != b.task_set_hash:
        return "task-set hashes differ"
    if a.prompt_hash != b.prompt_hash:
        return "prompt-template hashes differ"
    return None


def _incomplete(arm: _Arm) -> bool:
    """An arm of a run that did not finish, or that still has a trial unfinished."""
    return arm.run.status != "finished" or any(not _finished(t) for t in arm.trials)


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
    """Render the comparisons for the terminal, banners first."""
    raise NotImplementedError


def render_json(result: ComparisonSet) -> str:
    """Render them as JSON carrying the exact same numbers as the text."""
    raise NotImplementedError
