"""The survivors the mutation gate named in the scorecard's renderers, closed one by one.

The text of `assay eval report` is pinned line by line: the heading and the two ways a
scorecard has no baseline, a cell where every number is measured, a cell where none is,
and the paired rows against the human; the JSON carries every number under its own name.
`assay eval compare` pins the pair the comparison makes: no note between two agents, the
note that the prompt and the setup are not compared across the human, that note kept on
an unmatched pair, and a pair taken by the sign-flip test with its numbers said whole.
The report is built from the scorecard dataclasses with numbers chosen by hand, the
comparison from runs of the store whose differences are constant, so the interval, the
p-value and the MDE are known before they are rendered.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from assay.catalog.store import FileCatalog
from assay.eval.compare import compare
from assay.eval.compare import render_json as compare_json
from assay.eval.compare import render_text as compare_text
from assay.eval.report import (
    Report,
    Scorecard,
    ScorecardCell,
    ScorecardPaired,
    ScorecardSuite,
)
from assay.eval.report import (
    render_json as report_json,
)
from assay.eval.report import (
    render_text as report_text,
)
from assay.eval.store import EvalArm, EvalStore
from assay.types import Outcome

_HASH = "sha256:" + "a" * 64
_TASKS = "sha256:" + "b" * 64
_PROMPT = "sha256:" + "c" * 64
_P, _F = Outcome.PASSED, Outcome.FAILED_TESTS
_HUMAN_NOTE = (
    "the human is given neither the prompt nor the setup,"
    " so the prompt hash and the setup are not compared across it"
)


# --- the scorecard's text ---------------------------------------------------------------------


def _lines(*lines: str) -> str:
    """A report's text as its lines, each ending in one newline and the last in one alone."""
    return "\n".join(lines) + "\n"


def _report(scorecard: Scorecard) -> Report:
    return Report(
        run_id="run-1",
        status="finished",
        task_set_hash=_TASKS,
        prompt_hash=_PROMPT,
        seed=11,
        sandbox_backend="docker",
        max_excluded_share=0.1,
        incomplete=False,
        unreliable=False,
        arms=(),
        scorecard=scorecard,
    )


_HEAD = (
    "run_id: run-1  status: finished",
    "sandbox_backend: docker  seed: 11",
    f"task_set_hash: {_TASKS}",
    f"prompt_hash: {_PROMPT}",
    "setup_hash: not recorded",
    "note: intervals describe this task set (1-3 repositories), not all code.",
    "",
)

# A cell where every number is measured, and one where nothing is.
_MEASURED = ScorecardCell(
    arm_id="opus",
    n=5,
    pass_rate=0.6,
    ci=(0.2, 0.8),
    crash_adjusted=0.5,
    regressions=2,
    median_working=10.0,
    tokens=1234,
    cost=0.5,
    tool_calls=17,
)
_BARE = ScorecardCell(
    arm_id="sonnet",
    n=0,
    pass_rate=None,
    ci=None,
    crash_adjusted=None,
    regressions=0,
    median_working=None,
    tokens=None,
    cost=None,
    tool_calls=None,
)
# A paired row fully said, and one with nothing to compare.
_PAIRED = ScorecardPaired("opus", -0.3, (0.1, 0.5), "worse", "0.5000")
_UNMATCHED = ScorecardPaired("gamma", None, None, "unmatched", "NA")


def test_the_scorecard_says_so_where_no_baseline_is_asked_or_found() -> None:
    """A scorecard is headed `Scorecard`; asked for and not found, it says no baseline of
    the same task set is recorded; not asked for, that no baseline was asked for.

    The run the helper builds is a docker run, so the not-found line here is the one a
    docker run says. Kills assay.eval.report.x_render_text__mutmut_99 (the heading
    wrapped in XX) and _104 (the not-asked line wrapped in XX); the human run's own
    line is the note tests' to say.
    """
    assert report_text(_report(Scorecard(None, False, ()))) == _lines(
        *_HEAD,
        "Scorecard",
        "  no baseline asked for",
    )
    assert report_text(_report(Scorecard(None, True, ()))) == _lines(
        *_HEAD,
        "Scorecard",
        "  no baseline of the same task set is recorded",
    )


def test_the_scorecard_renders_a_measured_cell_exactly() -> None:
    """A cell with every number measured is one line: the passes and the rate, the
    interval as two percents, the crash-adjusted rate, the regressions, the working
    time, the tokens, the tool calls and the cost, under the suite's name.

    Kills assay.eval.report.x_render_text__mutmut_111 (the interval dropped for None),
    _113 (the interval's condition read as always true: NA where a rate is held),
    _116 (the condition inverted), _117 and _120 (a bound divided by 100), _118 (the
    upper bound said twice), _119 and _122 (a bound times 101), _123 (the crash-adjusted
    rate dropped for None), _125 (its condition read as always true), _128 (inverted),
    _129 (divided by 100), _130 (times 101), _131 (the working time dropped for None),
    _133 (its condition read as always true), _137 (the tokens dropped for None), _139
    (their condition read as always true), _142 (inverted), _143 (the count read as
    str(None)), _144 (the cost dropped for None), _146 (its condition read as always
    true), _150 (the tool calls dropped for None), _152 (their condition read as always
    true), _155 (inverted) and _156 (the count read as str(None)).
    """
    suite = ScorecardSuite("all", 3, (_MEASURED,), ())
    said = report_text(_report(Scorecard("base-run", True, (suite,))))
    assert said == _lines(
        *_HEAD,
        "Scorecard",
        "  baseline: base-run",
        "  all (3 tasks)",
        "    opus: pass 3 of 5 = 60.0% [20.0%, 80.0%] crash-adjusted 50.0% regressions 2"
        " working 10.00s tokens 1234 tool calls 17;"
        " cost 0.5000 (the harness-reported list price, not a bill)",
    )


def test_the_scorecard_renders_a_cell_with_nothing_measured_as_na() -> None:
    """A cell with no task measured says NA in each number's place, and its rate as
    0 of 0.

    Kills assay.eval.report.x_render_text__mutmut_111 (the interval dropped for None),
    _112 (the interval's condition read as always false: the bounds read off a None),
    _114 and _115 (the interval's NA wrapped in XX, then lowered), _123 (the
    crash-adjusted rate dropped for None), _124 (its condition read as always false),
    _126 and _127 (its NA wrapped in XX, then lowered), _131 (the working time dropped
    for None), _134 and _135 (its NA wrapped in XX, then lowered), _137 (the tokens
    dropped for None), _138 (their condition read as always false), _140 and _141 (their
    NA wrapped in XX, then lowered), _144 (the cost dropped for None), _147 and _148
    (its NA wrapped in XX, then lowered), _150 (the tool calls dropped for None), _151
    (their condition read as always false) and _153, _154 (their NA wrapped in XX, then
    lowered).
    """
    suite = ScorecardSuite("all", 3, (_BARE,), ())
    said = report_text(_report(Scorecard("base-run", True, (suite,))))
    assert said == _lines(
        *_HEAD,
        "Scorecard",
        "  baseline: base-run",
        "  all (3 tasks)",
        "    sonnet: pass 0 of 0 = NA NA crash-adjusted NA regressions 0 working NA"
        " tokens NA tool calls NA; cost NA (the harness-reported list price, not a bill)",
    )


def test_the_scorecard_renders_the_paired_rows_exactly() -> None:
    """A paired row says the difference in points with its sign, the interval in points,
    the call and the ratio of the times; a row with nothing to compare says NA.

    Kills assay.eval.report.x_render_text__mutmut_159 (the difference's condition read
    as always false: the points read off a None), _161 and _162 (its NA wrapped in XX,
    then lowered), _166 (the interval dropped for None), _167 (the interval's condition
    read as always false: the bounds read off a None), _168 (the condition read as
    always true: NA where points are held), _169 (its NA wrapped in XX), _170 (the NA
    lowered), _171 (the condition inverted), _172 and _175 (a bound divided by 100),
    _173 (the upper bound said twice) and _174, _177 (a bound times 101).
    """
    suite = ScorecardSuite("all", 3, (), (_PAIRED, _UNMATCHED))
    said = report_text(_report(Scorecard("base-run", True, (suite,))))
    assert said == _lines(
        *_HEAD,
        "Scorecard",
        "  baseline: base-run",
        "  all (3 tasks)",
        "    opus vs human: delta -30.0 points [+10.0, +50.0] worse; time ratio 0.5000",
        "    gamma vs human: delta NA NA unmatched; time ratio NA",
    )


# --- the scorecard's JSON ---------------------------------------------------------------------


def test_the_scorecards_json_carries_every_number_under_its_name() -> None:
    """The report's JSON holds the scorecard key by key: the baseline and whether it was
    asked for, each suite with its name and task count, each cell's ten numbers, each
    paired row's five.

    Kills assay.eval.report.x_render_json__mutmut_44 and _45 (the suite's key wrapped in
    XX, then upper-cased), _46 and _47 (the task count's key), _52 and _53 (the cell's
    n), _56 and _57 (its interval), _58 (the interval's condition read as always false:
    null where an interval is held), _66 and _67 (the median working time), _68 and _69
    (the tokens), _70 and _71 (the cost), _72 and _73 (the tool calls) and _88, _89 (the
    paired row's ratio).
    """
    suite = ScorecardSuite("all", 3, (_MEASURED,), (_PAIRED,))
    shown = report_json(_report(Scorecard("base-run", True, (suite,))))

    assert shown.startswith('{\n  "run_id": "run-1",\n')
    assert json.loads(shown) == {
        "run_id": "run-1",
        "status": "finished",
        "superseded": None,
        "task_set_hash": _TASKS,
        "prompt_hash": _PROMPT,
        "setup_hash": None,
        "seed": 11,
        "sandbox_backend": "docker",
        "max_excluded_share": 0.1,
        "incomplete": False,
        "unreliable": False,
        "scorecard": {
            "baseline": "base-run",
            "asked": True,
            "suites": [
                {
                    "suite": "all",
                    "n_tasks": 3,
                    "cells": [
                        {
                            "arm_id": "opus",
                            "n": 5,
                            "pass_rate": 0.6,
                            "ci": [0.2, 0.8],
                            "crash_adjusted": 0.5,
                            "regressions": 2,
                            "median_working": 10.0,
                            "tokens": 1234,
                            "cost": 0.5,
                            "tool_calls": 17,
                        }
                    ],
                    "paired": [
                        {
                            "arm_id": "opus",
                            "delta": -0.3,
                            "ci": [0.1, 0.5],
                            "call": "worse",
                            "ratio": "0.5000",
                        }
                    ],
                }
            ],
        },
        "arms": [],
    }


# --- the pairs the comparison makes -----------------------------------------------------------


def _plan(store: EvalStore, run_id: str, arm_id: str, tasks: list[Outcome | list[Outcome]]) -> None:
    """Give ``arm_id`` one trial per entry of ``tasks``, finished as the entry says; a
    list is one outcome per epoch."""
    items: list[tuple[str, str, int]] = []
    outcomes: list[Outcome] = []
    for index, task in enumerate(tasks):
        per_task = [task] if isinstance(task, Outcome) else list(task)
        for epoch, outcome in enumerate(per_task):
            items.append((arm_id, f"t{index}", epoch))
            outcomes.append(outcome)
    for trial, outcome in zip(store.plan_trials(run_id, items), outcomes, strict=True):
        store.finish_trial(trial.trial_id, outcome)


def _run(
    store: EvalStore,
    run_id: str,
    *,
    backend: str,
    arms: dict[str, list[Outcome | list[Outcome]]],
) -> None:
    store.create_run(
        run_id=run_id,
        config_hash=_HASH,
        config_blob="{}",
        task_set_hash=_TASKS,
        prompt_hash=_HASH,
        seed=11,
        sandbox_backend=backend,
        budget_json="{}",
        assay_version="0.1.0",
        status="finished",
    )
    for arm_id, tasks in arms.items():
        store.add_arm(EvalArm(run_id, arm_id, _HASH, arm_id, "1.0", None, None, arm_id, "{}"))
        _plan(store, run_id, arm_id, tasks)


def _seed(tmp_path: Path) -> tuple[Path, str, str]:
    """A catalog holding one agent run of two arms over two tasks and two human runs of
    the same task set; returns its directory and the human runs' ids. The differences
    are constant within every pair, so each interval is known before it is rendered."""
    cat_dir = tmp_path / "cat"
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        # alpha passes both tasks; gamma passes the first of its two epochs on each, so
        # its score is one half and the pair is taken by the sign-flip test.
        _run(
            store,
            "agent-run",
            backend="docker",
            arms={"alpha": [_P, _P], "gamma": [[_P, _F], [_P, _F]]},
        )
        # the first person fails both tasks; the second passes both.
        _run(store, "person-1", backend="human", arms={"human": [_F, _F]})
        _run(store, "person-2", backend="human", arms={"human": [_P, _P]})
    return cat_dir, "person-1", "person-2"


def _compared(cat_dir: Path, *refs: str) -> dict[str, Any]:
    with FileCatalog(cat_dir) as cat:
        carried: dict[str, Any] = json.loads(compare_json(compare(EvalStore(cat), *refs)))
    said: dict[str, Any] = carried["comparisons"][0]
    return said


def test_an_agent_pair_says_no_note_and_is_taken_by_the_sign_flip_test(tmp_path: Path) -> None:
    """Two agent arms carry no note; the pair with fractional scores goes by the
    sign-flip permutation, exact at two differing tasks: the differences are -1/2
    twice, so the interval is [-50.0, -50.0] points, the p-value 1/2, the MDE 0, and
    the verdict a tie.

    Kills assay.eval.compare.x__pair__mutmut_8 (the note's condition read as always
    true: two agents would be told the human's note), _165 (the sign-flip MDE dropped
    for None, which the verdict refuses to read) and _181 (the first arm's pass@1
    dropped for None).
    """
    cat_dir, _first, _second = _seed(tmp_path)

    said = _compared(cat_dir, "agent-run:alpha", "agent-run:gamma")
    assert said == {
        "a": "agent-run:alpha",
        "b": "agent-run:gamma",
        "verdict": "tie",
        "better": None,
        "unmatched_reason": None,
        "n_tasks": 2,
        "dropped_a": [],
        "dropped_b": [],
        "status_a": "finished",
        "status_b": "finished",
        "coverage_a": [2, 2],
        "coverage_b": [4, 4],
        "incomplete": False,
        "pass_at_1_a": 1.0,
        "pass_at_1_b": 0.5,
        "a_pass_b_fail": 0,
        "b_pass_a_fail": 0,
        "both_pass": 0,
        "both_fail": 0,
        "discordance": 1.0,
        "correlation": None,
        "delta": -0.5,
        "ci": [-0.5, -0.5],
        "test": "sign-flip permutation",
        "p_raw": 0.5,
        "p_adjusted": 0.5,
        "mde": 0.0,
        "superseded_a": False,
        "superseded_b": False,
        "note": None,
    }
    with FileCatalog(cat_dir) as cat:
        said_text = compare_text(compare(EvalStore(cat), "agent-run:alpha", "agent-run:gamma"))
    assert said_text == _lines(
        "compare: agent-run:alpha (a) vs agent-run:gamma (b)",
        "  tasks valid in both: 2",
        "  dropped from a (0): none",
        "  dropped from b (0): none",
        "  pass@1 on the 2 tasks valid in both: a=100.0%  b=50.0%",
        "  b (a passed, b failed)=0  c (b passed, a failed)=0  both passed=0  both failed=0"
        "  discordance=100.0%",
        "  correlation of the per-task scores: NA",
        "  delta = mean(s_b - s_a) = -50.0 points  paired bootstrap 95% CI [-50.0, -50.0] points",
        "  p = 0.5 (sign-flip permutation)",
        "  MDE 0.0 points (the gap this run detects with 80% power)",
        "  verdict: tie",
        "",
        "note: the interval describes these tasks (one to three repositories), not all code.",
    )


def test_a_pair_with_the_human_says_its_prompt_and_setup_are_not_compared(tmp_path: Path) -> None:
    """An agent arm against the person's carries the note that neither the prompt nor
    the setup is compared across the human.

    Kills assay.eval.compare.x__pair__mutmut_9 (the note's first half wrapped in XX),
    _10 (upper-cased) and _11 (the second half wrapped in XX).
    """
    cat_dir, first, _second = _seed(tmp_path)

    said = _compared(cat_dir, "agent-run:alpha", f"{first}:human")
    assert said == {
        "a": "agent-run:alpha",
        "b": f"{first}:human",
        "verdict": "tie",
        "better": None,
        "unmatched_reason": None,
        "n_tasks": 2,
        "dropped_a": [],
        "dropped_b": [],
        "status_a": "finished",
        "status_b": "finished",
        "coverage_a": [2, 2],
        "coverage_b": [2, 2],
        "incomplete": False,
        "pass_at_1_a": 1.0,
        "pass_at_1_b": 0.0,
        "a_pass_b_fail": 2,
        "b_pass_a_fail": 0,
        "both_pass": 0,
        "both_fail": 0,
        "discordance": 1.0,
        "correlation": None,
        "delta": -1.0,
        "ci": [-1.0, -1.0],
        "test": "exact McNemar",
        "p_raw": 0.5,
        "p_adjusted": 0.5,
        "mde": 1.0,
        "superseded_a": False,
        "superseded_b": False,
        "note": _HUMAN_NOTE,
    }


def test_two_human_arms_keep_the_note_even_unmatched(tmp_path: Path) -> None:
    """Two people are not ranked against each other, and the pair still says that
    neither the prompt nor the setup is compared across the human.

    Kills assay.eval.compare.x__pair__mutmut_30 (the unmatched pair's note read as
    None) and _55 (the note's keyword dropped, leaving the default).
    """
    cat_dir, first, second = _seed(tmp_path)

    said = _compared(cat_dir, f"{first}:human", f"{second}:human")
    assert said == {
        "a": f"{first}:human",
        "b": f"{second}:human",
        "verdict": "unmatched",
        "better": None,
        "unmatched_reason": "two human arms are not ranked against each other",
        "n_tasks": 0,
        "dropped_a": [],
        "dropped_b": [],
        "status_a": "finished",
        "status_b": "finished",
        "coverage_a": [2, 2],
        "coverage_b": [2, 2],
        "incomplete": False,
        "pass_at_1_a": None,
        "pass_at_1_b": None,
        "a_pass_b_fail": 0,
        "b_pass_a_fail": 0,
        "both_pass": 0,
        "both_fail": 0,
        "discordance": None,
        "correlation": None,
        "delta": None,
        "ci": None,
        "test": None,
        "p_raw": None,
        "p_adjusted": None,
        "mde": None,
        "superseded_a": False,
        "superseded_b": False,
        "note": _HUMAN_NOTE,
    }
