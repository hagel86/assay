"""What `assay eval compare` prints of one pair, line by line: a pair that is ranked, a tie the
sample cannot tell, a pair that is not ranked — for its tasks or prompts, for its setup alone,
for all of them — and a comparison with a statistic missing, which is refused before any line
of it is written."""

from __future__ import annotations

from typing import Any

import pytest

from assay.eval.compare import (
    BETTER,
    TIE,
    UNMATCHED,
    ArmRef,
    Comparison,
    ComparisonSet,
    render_text,
)

_HEAD = "compare: run:arm-a (a) vs run:arm-b (b)"
_NOTE = "note: the interval describes these tasks (one to three repositories), not all code."
_COUNTS = (
    "  b (a passed, b failed)=2  c (b passed, a failed)=4  both passed=3  both failed=1"
    "  discordance=60.0%"
)


def _pair(**what: Any) -> Comparison:
    """A comparison of two arms of one run over ten tasks: b passes half and a three in ten, a
    gap the sample can tell, with every statistic given. ``what`` holds what is otherwise."""
    said: dict[str, Any] = dict(
        a=ArmRef("run", "arm-a"),
        b=ArmRef("run", "arm-b"),
        verdict=BETTER,
        better=ArmRef("run", "arm-b"),
        unmatched_reason=None,
        n_tasks=10,
        dropped_a=(),
        dropped_b=(),
        pass_at_1_a=0.3,
        pass_at_1_b=0.5,
        a_pass_b_fail=2,
        b_pass_a_fail=4,
        both_pass=3,
        both_fail=1,
        discordance=0.6,
        correlation=0.25,
        delta=0.2,
        ci=(0.02, 0.38),
        test="exact_mcnemar",
        p_raw=0.125,
        p_adjusted=0.125,
        mde=0.15,
        status_a="finished",
        status_b="finished",
        valid_a=10,
        planned_a=10,
        valid_b=10,
        planned_b=10,
        unfinished_a=0,
        unfinished_b=0,
        incomplete=False,
    )
    said.update(what)
    return Comparison(**said)


def _lines(*comparisons: Comparison) -> list[str]:
    return render_text(ComparisonSet(comparisons)).splitlines()


def test_a_ranked_pair_is_printed_line_by_line_with_what_was_dropped() -> None:
    assert _lines(_pair(dropped_a=("t1", "t2"))) == [
        _HEAD,
        "  tasks valid in both: 10",
        "  dropped from a (2): t1, t2",
        "  dropped from b (0): none",
        "  pass@1 on the 10 tasks valid in both: a=30.0%  b=50.0%",
        _COUNTS,
        "  correlation of the per-task scores: 0.25",
        "  delta = mean(s_b - s_a) = +20.0 points  paired bootstrap 95% CI [+2.0, +38.0] points",
        "  p = 0.125 (exact_mcnemar)",
        "  MDE 15.0 points (the gap this run detects with 80% power)",
        "  verdict: better (b: run:arm-b)",
        "",
        _NOTE,
    ]


def test_a_tie_the_sample_cannot_tell_says_so_with_the_coverage_of_an_incomplete_run() -> None:
    # No correlation where the per-task scores do not spread; a gap no larger than the MDE is
    # absence of evidence, not evidence of no difference.
    assert _lines(
        _pair(verdict=TIE, better=None, delta=0.01, correlation=None, valid_a=8, incomplete=True)
    ) == [
        _HEAD,
        "  tasks valid in both: 10",
        "  dropped from a (0): none",
        "  dropped from b (0): none",
        "  coverage (valid/planned): a=8/10  b=10/10",
        "  pass@1 on the 10 tasks valid in both: a=30.0%  b=50.0%",
        _COUNTS,
        "  correlation of the per-task scores: NA",
        "  delta = mean(s_b - s_a) = +1.0 points  paired bootstrap 95% CI [+2.0, +38.0] points",
        "  p = 0.125 (exact_mcnemar)",
        "  MDE 15.0 points (the gap this run detects with 80% power)",
        "  verdict: tie",
        "  not detectable at this sample size: a 1.0-point gap is no larger than the MDE"
        " (15.0 points) at discordance 60.0%. This is absence of evidence, not evidence of"
        " no difference.",
        "",
        _NOTE,
    ]


def test_a_gap_as_large_as_the_mde_is_named_so_to_a_tenth_of_a_point() -> None:
    # A gap as large as the MDE is no larger than it: the note says so, with the gap's own
    # figure in points.
    (*_, last, _, _) = _lines(_pair(verdict=TIE, better=None, delta=0.15, mde=0.15))

    assert last == (
        "  not detectable at this sample size: a 15.0-point gap is no larger than the MDE"
        " (15.0 points) at discordance 60.0%. This is absence of evidence, not evidence of"
        " no difference."
    )


def test_where_more_than_two_arms_are_asked_for_the_p_value_says_what_it_was_adjusted_over() -> (
    None
):
    said = _lines(_pair(), _pair())

    assert "  p = 0.125 (exact_mcnemar; Holm-adjusted over 2 comparisons, raw 0.125)" in said
    assert said.count("  p = 0.125 (exact_mcnemar)") == 0


@pytest.mark.parametrize(
    "reason",
    [
        pytest.param("task-set hashes differ: x in one, y in two", id="other-tasks"),
        pytest.param("prompt-template hashes differ: x in one, y in two", id="other-prompts"),
        pytest.param(
            "prompt-template hashes differ: x in one, y in two; setup hashes differ:"
            " none in one, sha256:b in two",
            id="other-prompts-and-setup",
        ),
        pytest.param(
            "task-set hashes differ: x in one, y in two; setup hashes differ:"
            " an unrecorded setup command in one, sha256:b in two",
            id="other-tasks-and-a-setup-not-recorded",
        ),
    ],
)
def test_a_pair_unmatched_for_its_tasks_or_prompts_is_said_to_have_run_other_ones(
    reason: str,
) -> None:
    assert _lines(_pair(unmatched_reason=reason, verdict=UNMATCHED, better=None)) == [
        _HEAD,
        f"  verdict: unmatched ({reason})",
        "  The two arms did not run the same tasks under the same prompts, so they are not ranked.",
    ]


def test_a_pair_unmatched_for_its_setup_alone_is_not_said_to_have_run_other_tasks() -> None:
    # The two ran the same tasks under the same prompts: what differs is the setup.
    reason = "setup hashes differ: none in one, sha256:b in two"

    assert _lines(_pair(unmatched_reason=reason, verdict=UNMATCHED, better=None)) == [
        _HEAD,
        f"  verdict: unmatched ({reason})",
        "  The two arms ran under different setups, so they are not ranked.",
    ]


@pytest.mark.parametrize(
    "reason",
    [
        pytest.param(
            "setup hashes differ: an unrecorded setup command in one,"
            " an unrecorded setup command in two",
            id="neither-recorded",
        ),
        pytest.param(
            "setup hashes differ: an unrecorded setup command in one, sha256:b in two",
            id="one-unrecorded",
        ),
        pytest.param(
            "setup hashes differ: none in one, an unrecorded setup command in two",
            id="unrecorded-against-none",
        ),
    ],
)
def test_where_a_run_s_setup_command_is_not_recorded_the_two_are_not_said_to_differ(
    reason: str,
) -> None:
    # The two are not said to have run under different setups where a run of them ran a
    # command whose hash it did not record: whether they ran under one setup is not known,
    # and the line says so.
    assert _lines(_pair(unmatched_reason=reason, verdict=UNMATCHED, better=None)) == [
        _HEAD,
        f"  verdict: unmatched ({reason})",
        "  The two arms did not run under setups known to be the same, so they are not ranked.",
    ]


@pytest.mark.parametrize(
    "missing",
    [
        pytest.param(one, id=one)
        for one in (
            "pass_at_1_a",
            "pass_at_1_b",
            "discordance",
            "mde",
            "ci",
            "delta",
            "test",
            "p_raw",
            "p_adjusted",
        )
    ],
)
def test_a_ranked_pair_with_a_statistic_missing_is_refused_before_any_line_of_it(
    missing: str,
) -> None:
    with pytest.raises(AssertionError):
        _lines(_pair(**{missing: None}))
