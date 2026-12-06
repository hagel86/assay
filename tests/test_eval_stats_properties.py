"""What must hold of every input to the statistics, held over what Hypothesis draws.

Item 5 of the testing-methods brief. ``test_eval_stats.py`` and ``test_eval_paired.py`` pin
reference values. Here Hypothesis draws the inputs, and of each function a law is checked:

- a task's score is a fraction of its valid trials: the same in any order, however many
  times each trial is repeated, and with an excluded trial as good as absent;
- pass@1 is the mean of the scores, and nothing pooled over trials;
- a Wilson interval holds the observed share, starts at exactly 0 at no passes and ends at
  exactly 1 at all of them, mirrors itself about one half, and is centred off the share,
  toward one half (the mutant ``center = p`` breaks that law);
- the two exact paired tests are one test written twice: McNemar and the sign-flip
  enumeration agree, and a sign-flip p-value is the same with the signs flipped, the
  differences scaled or zeros added;
- Holm's adjustments keep the order of the p-values, never fall below them, and follow a
  permutation;
- an exact test rejects a true null no more often than it says, and a higher target needs a
  larger gap.

A failure prints the input that broke the law.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Sequence
from random import Random

import pytest
from hypothesis import assume, example, given, settings
from hypothesis import strategies as st
from test_eval_stats import _Row

from assay.eval.paired import holm, mcnemar_exact, mde, power, sign_flip_test
from assay.eval.stats import (
    StatsError,
    cluster_bootstrap_ci,
    dropped_tasks,
    pass_at_1,
    task_scores,
    valid_trial_count,
    wilson,
)
from assay.types import Outcome

_PASSED = Outcome.PASSED.value
_EXCLUDED = frozenset({Outcome.INFRA_ERROR.value, Outcome.GRADER_ERROR.value})
_CRASH = Outcome.HARNESS_CRASH.value
_OUTCOMES = [outcome.value for outcome in Outcome]
_TRIALS = st.lists(
    st.builds(
        _Row,
        st.from_regex(r"t[1-9][0-9]?", fullmatch=True),
        st.none() | st.sampled_from(_OUTCOMES),
        st.sampled_from(["pending", "running", "done"]),
    ),
    max_size=25,
)
# Differences in whole numbers, as floats: their sums are exact, so that a sum as large as
# the one observed is so, and not a rounding away from it.
_DIFFS = st.lists(st.integers(-(10**6), 10**6).map(float), max_size=12)


def _valid(trials: Sequence[_Row], *, drop_crashes: bool = False) -> dict[str, list[_Row]]:
    """The trials that count toward a score, by task: finished, and not one the platform
    failed (a crash too, where the arm is not to be blamed for one)."""
    excluded = _EXCLUDED | {_CRASH} if drop_crashes else _EXCLUDED
    by_task: dict[str, list[_Row]] = {}
    for trial in trials:
        if trial.status == "done" and trial.outcome is not None and trial.outcome not in excluded:
            by_task.setdefault(trial.task_id, []).append(trial)
    return by_task


@settings(max_examples=200)
@given(trials=_TRIALS, drop_crashes=st.booleans())
def test_a_task_s_score_is_its_passes_over_its_valid_trials(
    trials: list[_Row], drop_crashes: bool
) -> None:
    scores = task_scores(trials, drop_crashes=drop_crashes)
    valid = _valid(trials, drop_crashes=drop_crashes)
    # Every task is scored or dropped, and none is both.
    assert set(scores) == set(valid)
    assert set(dropped_tasks(trials)) == {trial.task_id for trial in trials} - set(_valid(trials))
    assert valid_trial_count(trials) == sum(len(own) for own in _valid(trials).values())
    for task, own in valid.items():
        passed = sum(trial.outcome == _PASSED for trial in own)
        assert scores[task] == pytest.approx(passed / len(own))
        # The bounds, and what the two ends mean.
        assert 0.0 <= scores[task] <= 1.0
        assert (scores[task] == 1.0) == (passed == len(own))
        assert (scores[task] == 0.0) == (passed == 0)


@given(trials=_TRIALS)
def test_scores_ignore_the_order_the_excluded_trials_and_the_repetitions(
    trials: list[_Row],
) -> None:
    scores = task_scores(trials)
    shuffled = list(trials)
    Random(7).shuffle(shuffled)
    assert task_scores(shuffled) == scores
    assert dropped_tasks(shuffled) == dropped_tasks(trials)
    kept = [trial for trial in trials if trial.status == "done" and trial.outcome not in _EXCLUDED]
    assert task_scores(kept) == scores
    # A score is a fraction, not a count: every trial three times over scores the same.
    assert task_scores(trials * 3) == scores


@given(trials=_TRIALS)
def test_pass_at_1_is_the_mean_of_the_task_scores_and_nothing_pooled(trials: list[_Row]) -> None:
    scores = task_scores(trials)
    if not scores:
        with pytest.raises(StatsError):
            pass_at_1(scores)
        return
    mean = sum(scores.values()) / len(scores)
    assert pass_at_1(scores) == pytest.approx(mean)
    assert pass_at_1(list(scores.values())) == pytest.approx(mean)
    assert min(scores.values()) <= pass_at_1(scores) <= max(scores.values())
    assert pass_at_1(dict(reversed(list(scores.items())))) == pytest.approx(mean)
    assert pass_at_1(task_scores(trials * 3)) == pytest.approx(mean)


@given(n=st.integers(1, 4000), x=st.integers(0, 4000))
def test_a_wilson_interval_holds_the_share_and_mirrors_itself_about_one_half(
    n: int, x: int
) -> None:
    assume(x <= n)
    share = x / n
    low, high = wilson(x, n)
    assert 0.0 <= low <= share <= high <= 1.0
    other_low, other_high = wilson(n - x, n)
    assert (other_low, other_high) == pytest.approx((1.0 - high, 1.0 - low))
    # With no confidence asked for, the interval is the share.
    assert wilson(x, n, z=0.0) == pytest.approx((share, share))


@settings(max_examples=300)
# Drawn once in about fourteen runs of the file: the share as near one half as counting
# allows, where the pull is smallest.
@example(n=1959, x=979)
@given(n=st.integers(3, 2000), x=st.integers(1, 2000))
def test_a_wilson_interval_is_centred_off_the_share_toward_one_half(n: int, x: int) -> None:
    # The interval is not the share plus and minus a margin. Its centre is pulled toward
    # one half, by z^2 / (2n): with fewer than half the tasks passed, more of it lies above
    # the share than below, and with more than half, below. One centred on the share
    # itself, as the mutant `center = p` makes, has as much on either side.
    assume(2 * x != n and x < n)
    low, high = wilson(x, n)
    share = x / n
    off = (low + high) - 2.0 * share
    # The pull on each side is z^2 (1/2 - share) / (n + z^2), and a share counted in whole
    # tasks is at least 1/(2n) from one half. With z near 2 it is never less than
    # 2 / (n (n + 4)): small for many tasks, and never nothing.
    assert abs(off) > 2 / (n * (n + 4))
    assert (off > 0.0) == (share < 0.5)


@given(n=st.integers(1, 2000), x=st.integers(0, 2000))
def test_a_wilson_interval_moves_with_the_passes_and_narrows_with_the_tasks(n: int, x: int) -> None:
    assume(x < n)
    low, high = wilson(x, n)
    next_low, next_high = wilson(x + 1, n)
    assert low <= next_low and high <= next_high
    narrow = wilson(2 * x, 2 * n)
    assert narrow[1] - narrow[0] <= (high - low) + 1e-12


def test_a_wilson_interval_refuses_what_is_not_a_share_of_tasks() -> None:
    for x, n in [(0, 0), (3, -1), (-1, 50), (51, 50)]:
        with pytest.raises(StatsError):
            wilson(x, n)


@given(
    scores=st.lists(st.floats(0.0, 1.0), min_size=1, max_size=40),
    seed=st.integers(0, 10**6),
)
def test_a_bootstrap_interval_holds_the_mean_and_stays_inside_the_scores(
    scores: list[float], seed: int
) -> None:
    mean = sum(scores) / len(scores)
    low, high = cluster_bootstrap_ci(scores, resamples=300, seed=seed)
    # Within a rounding: a mean is a sum and a division, and can sit one ulp outside the
    # scores it was taken from.
    assert low - 1e-12 <= mean <= high + 1e-12
    assert min(scores) - 1e-12 <= low and high <= max(scores) + 1e-12
    assert cluster_bootstrap_ci(scores, resamples=300, seed=seed) == (low, high)
    # One resample is one mean: an interval of no width.
    once = cluster_bootstrap_ci(scores, resamples=1, seed=seed)
    assert once[0] == once[1]


# Scores in whole numbers, as floats: a resample's mean is then exact, and two resamples of
# the same values have the same mean to the last bit.
_SMALL = st.lists(st.integers(0, 9).map(float), min_size=2, max_size=4)
_BOOTSTRAPS = 20_000


def _of_the_mean(scores: list[float]) -> list[tuple[float, float]]:
    """The bootstrap distribution of the mean, exactly: each resample of ``scores`` with
    replacement is one of the ``n ** n`` ordered draws, each as likely as the next."""
    n = len(scores)
    weights: dict[float, float] = {}
    for draws in itertools.product(range(n), repeat=n):
        mean = sum(scores[i] for i in draws) / n
        weights[mean] = weights.get(mean, 0.0) + 1.0 / n**n
    return sorted(weights.items())


def _percentile(of_the_mean: list[tuple[float, float]], q: float) -> float:
    """The smallest mean of which the distribution has at least ``q``."""
    seen = 0.0
    for mean, weight in of_the_mean:
        seen += weight
        if seen >= q - 1e-12:
            return mean
    return of_the_mean[-1][0]


def _is_settled(of_the_mean: list[tuple[float, float]], q: float, draws: int) -> bool:
    """Whether the ``q``-th of ``draws`` resamples is sure, to six standard deviations, to be
    a resample whose mean is one value of the distribution, and not one at the edge of
    where two values change over. Where it is not, a sample says nothing exact."""
    place = q * (draws - 1)
    seen = 0.0
    for _, weight in of_the_mean:
        before = seen
        seen += weight
        for edge in (before, seen):
            if 0.0 < edge < 1.0:
                spread = 6.0 * math.sqrt(draws * edge * (1.0 - edge))
                if abs(draws * edge - place) <= spread:
                    return False
    return True


@settings(max_examples=40)
@given(scores=_SMALL, seed=st.integers(0, 10**6))
@example(scores=[0.0, 0.0, 0.0, 1.0], seed=11)
def test_a_bootstrap_interval_is_the_2_and_a_half_and_the_97_and_a_half_percent_of_the_means(
    scores: list[float], seed: int
) -> None:
    # A 95% interval is the 2.5th and the 97.5th percentile of the resample means, and not
    # any other two. The distribution is enumerated outright, with no drawing in it.
    of_the_mean = _of_the_mean(scores)
    assume(_is_settled(of_the_mean, 0.025, _BOOTSTRAPS))
    assume(_is_settled(of_the_mean, 0.975, _BOOTSTRAPS))
    low, high = cluster_bootstrap_ci(scores, resamples=_BOOTSTRAPS, seed=seed)
    assert low == pytest.approx(_percentile(of_the_mean, 0.025))
    assert high == pytest.approx(_percentile(of_the_mean, 0.975))


def test_a_bootstrap_interval_of_four_scores_whose_means_are_quarters() -> None:
    # A resample of 0, 0, 0, 1 has for its mean the number of ones it drew over four. Three
    # or four ones come in 5 of 100 resamples, and two or fewer in 95: the top of the 95%
    # interval is 3/4. The top of a 50% one would be 1/2, which is where this would end if
    # the percentiles were not the 2.5th and the 97.5th.
    assert cluster_bootstrap_ci([0.0, 0.0, 0.0, 1.0], resamples=_BOOTSTRAPS, seed=11) == (
        0.0,
        0.75,
    )


@given(b=st.integers(0, 14), c=st.integers(0, 14))
def test_mcnemar_is_the_sign_flip_enumeration_and_the_same_either_way_round(b: int, c: int) -> None:
    p = mcnemar_exact(b, c)
    assert 0.0 < p <= 1.0
    assert mcnemar_exact(c, b) == p
    # An even split shows nothing.
    if b == c:
        assert p == 1.0
    # The same test, enumerated exactly: b differences one way and c the other.
    if 0 < b + c <= 16:
        assert p == pytest.approx(sign_flip_test([1.0] * b + [-1.0] * c))
    # The more even the split, the less there is to see.
    few = min(b, c)
    if 2 * (few + 1) <= b + c:
        assert p <= mcnemar_exact(few + 1, b + c - few - 1)


@given(d=_DIFFS)
def test_a_sign_flip_p_value_is_the_same_with_the_signs_flipped_the_scale_changed_or_zeros_added(
    d: list[float],
) -> None:
    if not d:
        with pytest.raises(StatsError):
            sign_flip_test(d)
        return
    p = sign_flip_test(d)
    assert 0.0 < p <= 1.0
    assert sign_flip_test([-x for x in d]) == pytest.approx(p)
    assert sign_flip_test([x * 8.0 for x in d]) == pytest.approx(p)
    assert sign_flip_test(d + [0.0, 0.0]) == pytest.approx(p)
    # Enumerated outright: every assignment of signs, counted.
    wanted = abs(sum(d))
    signs = list(itertools.product((1.0, -1.0), repeat=len(d)))
    as_far = sum(
        1 for one in signs if abs(sum(s * x for s, x in zip(one, d, strict=True))) >= wanted
    )
    assert p == pytest.approx(as_far / len(signs))


@given(ps=st.lists(st.floats(0.0, 1.0), max_size=12))
def test_holm_keeps_the_order_never_falls_below_and_follows_a_permutation(ps: list[float]) -> None:
    adjusted = holm(ps)
    assert len(adjusted) == len(ps)
    for raw, adj in zip(ps, adjusted, strict=True):
        assert raw - 1e-15 <= adj <= 1.0
    for i, raw in enumerate(ps):
        for j, other in enumerate(ps):
            if raw < other:
                assert adjusted[i] <= adjusted[j] + 1e-15
    order = list(range(len(ps)))
    Random(3).shuffle(order)
    assert holm([ps[i] for i in order]) == tuple(adjusted[i] for i in order)
    if ps:
        # One more hypothesis can only make each adjustment larger.
        one_more = holm([*ps, 0.5])
        assert all(later >= adj for later, adj in zip(one_more, adjusted, strict=False))
    with pytest.raises(StatsError):
        holm([*ps, 1.5])


@given(p=st.floats(0.0, 1.0), many=st.integers(1, 30))
def test_holm_of_equal_p_values_is_each_times_the_number_of_them(p: float, many: int) -> None:
    assert holm([p] * many) == pytest.approx((min(1.0, p * many),) * many)


def _rejected_through(ps: list[float], alpha: float) -> int:
    """How many of the p-values Holm's step-down procedure rejects at ``alpha``: the
    smallest first, then the next while each is under its own share, m, m - 1, ... of it,
    and nothing past the first that is not."""
    m = len(ps)
    rejected = 0
    for rank, p in enumerate(sorted(ps)):
        # With a rounding's room: the level tried is a product, and p under its share of
        # it is that product divided and multiplied again.
        if p * (m - rank) > alpha * (1.0 + 1e-12):
            break
        rejected += 1
    return rejected


def _level_that_rejects(ps: list[float], rank: int) -> float:
    """The smallest level at which Holm's procedure rejects the ``rank``-th smallest of
    ``ps``: a level is one of the p-values over 1, 2, ... of them, and they are tried in
    order. That is what an adjusted p-value is."""
    m = len(ps)
    for alpha in sorted({min(1.0, p * k) for p in ps for k in range(1, m + 1)} | {1.0}):
        if _rejected_through(ps, alpha) > rank:
            return alpha
    return 1.0


@example(ps=[0.01, 0.02, 0.03])
@given(ps=st.lists(st.floats(0.0, 1.0), min_size=1, max_size=12))
def test_holm_s_adjusted_p_values_are_the_levels_at_which_its_procedure_rejects(
    ps: list[float],
) -> None:
    # The procedure itself, not the formula for it: each adjusted p-value is the smallest
    # level at which the step-down rejections reach that hypothesis. Bonferroni's, each
    # p-value times m, is larger wherever the procedure goes on past a hypothesis that was
    # let through: of 0.01, 0.02 and 0.03 it says 0.03, 0.06, 0.09, and Holm 0.03, 0.04, 0.04.
    adjusted = holm(ps)
    order = sorted(range(len(ps)), key=lambda i: ps[i])
    for rank, i in enumerate(order):
        assert adjusted[i] == pytest.approx(_level_that_rejects(ps, rank))
    assert holm([0.01, 0.02, 0.03]) == pytest.approx((0.03, 0.04, 0.04))


@settings(deadline=None, max_examples=60)
@given(n=st.integers(1, 30), q=st.floats(0.0, 1.0), gap=st.floats(0.0, 1.0))
def test_an_exact_mcnemar_rejects_a_true_null_no_more_often_than_it_says(
    n: int, q: float, gap: float
) -> None:
    assume(gap <= q)
    size = power(n, q, 0.0)
    assert 0.0 <= size <= 0.05 + 1e-9
    at_gap = power(n, q, gap)
    assert size - 1e-9 <= at_gap <= 1.0
    assert power(n, q, q) >= at_gap - 1e-9


@settings(deadline=None, max_examples=40)
@given(n=st.integers(1, 40), q=st.floats(0.01, 1.0))
def test_the_smallest_detectable_gap_is_detected_and_a_higher_target_needs_a_larger_one(
    n: int, q: float
) -> None:
    smallest = mde(n, q)
    assert 0.0 <= smallest <= q
    if power(n, q, q) >= 0.80:
        assert power(n, q, smallest) >= 0.80 - 1e-9
    else:
        assert smallest == q
    assert mde(n, q, target_power=0.5) <= smallest + 1e-9
    assert mde(n, q, target_power=0.95) >= smallest - 1e-9
    assert math.isfinite(smallest)


@settings(deadline=None, max_examples=40)
@given(n=st.integers(1, 6), q=st.floats(0.05, 1.0), gap=st.floats(0.0, 1.0))
def test_the_power_is_what_enumerating_every_pair_s_outcome_says(
    n: int, q: float, gap: float
) -> None:
    # Of a pair: both arms pass or both fail, each with (1 - q) / 2; one passes and the
    # other fails, the better arm's way with q * theta and the other with q * (1 - theta).
    # Every assignment of those four outcomes to the n pairs, with its probability, and
    # the exact test on the discordant counts: that is the power, with no binomial in it.
    assume(gap <= q)
    theta = min(1.0, max(0.0, 0.5 + gap / (2.0 * q)))
    kinds = ((1.0 - q) / 2.0, (1.0 - q) / 2.0, q * theta, q * (1.0 - theta))
    enumerated = 0.0
    for pairs in itertools.product(range(4), repeat=n):
        b = pairs.count(2)
        c = pairs.count(3)
        if mcnemar_exact(b, c) <= 0.05:
            enumerated += math.prod(kinds[kind] for kind in pairs)
    assert power(n, q, gap) == pytest.approx(enumerated, abs=1e-12, rel=1e-9)


@settings(deadline=None, max_examples=60)
@example(n=8, q=0.5, gap=0.3)
@given(n=st.integers(7, 40), q=st.floats(0.05, 1.0), gap=st.floats(0.0, 1.0))
def test_the_power_is_what_enumerating_every_discordant_pair_of_counts_says(
    n: int, q: float, gap: float
) -> None:
    # Four outcomes to the n pairs are 4 ** n assignments: too many to count past six
    # pairs. The same distribution, counted by its discordant counts: b pairs the better
    # arm's way and c the other's, the rest of one mind, with the ways of choosing them.
    # Past six pairs the exact test can be met by more than one number of discordant
    # pairs, and the power is the sum over them, each weighted, and no one of them alone.
    assume(gap <= q)
    theta = min(1.0, max(0.0, 0.5 + gap / (2.0 * q)))
    better, worse = q * theta, q * (1.0 - theta)
    enumerated = 0.0
    for b in range(n + 1):
        for c in range(n + 1 - b):
            if mcnemar_exact(b, c) <= 0.05:
                ways = math.comb(n, b) * math.comb(n - b, c)
                enumerated += ways * better**b * worse**c * (1.0 - q) ** (n - b - c)
    assert power(n, q, gap) == pytest.approx(enumerated, rel=1e-9, abs=1e-12)
