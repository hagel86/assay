"""Trials cut off by the per-trial token cap, as the pages say of them at the level of an arm.

A trial the cap stopped carries the flag ``token_budget_exceeded``. One that had written a
patch is graded all the same, so it can pass; and its tokens and its cost are what it had
spent when the cap stopped it, so what its arm spent stands lower than an uncut run's would.
A run's page says beside an arm's tokens and its cost how many of its trials were cut off, the
compare page marks such an arm, and the trends page such a point. Grading and the pass counts
are as they were: the flag moves no figure, only the notes.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from test_catalog_store import FakeClock
from test_edit_statement import NOW, TASK_ID
from test_eval_cost import _result, _stream
from test_eval_metrics import _trial
from test_web_app import TOKEN, TOKEN_ENV, Site, build, served
from test_web_eval_compare_page import arm_rows
from test_web_eval_pages import (
    ARM_A,
    ARM_B,
    CATALOG,
    HASH,
    _cells,
    _compare_path,
    make_run,
    make_trial,
    reported,
    review_app,
    write_eval_config,
)
from test_web_eval_trends import _rows

from assay.catalog.store import FileCatalog
from assay.eval.config import load_eval_config
from assay.eval.cost import trial_costs
from assay.eval.metrics import cut_off
from assay.eval.report import build_report
from assay.eval.store import EvalStore
from assay.types import Outcome
from assay.web.eval_pages import _arm_row
from assay.web.pages import Pen

CUT = "cut-2026-12-17"  # two arms over the same nine tasks and outcomes; arm-a's three cut off
TORN = "torn-2026-12-17"  # one arm, two fifths of its trials cut off and a fifth excluded
TORN_ARM = "torn"  # the one arm of ``TORN``
# two arms: one over ten tasks, four of its trials cut off and two excluded, none of them
# measured; one with no trial
BARE = "bare-2026-12-17"
BARE_ARM, BARE_OTHER = "bare", "bare-other"
OTHERS = "sha256:" + "0123456789abcdef" * 4  # the task set and the prompt of ``BARE``'s cohort
# still running: ten trials finished, four of them cut off and two excluded, and one more
# planned that never finished
WAITING = "waiting-2026-12-17"
WAITING_ARM, WAITING_OTHER = "waiting", "waiting-other"  # the two arms of ``WAITING``
THEIRS = "sha256:" + "fedcba9876543210" * 4  # the task set and the prompt of ``WAITING``'s cohort
FLAG = "token_budget_exceeded"
NINE = "3 of 9 cut off by the cap"
TEN = "4 of 10 cut off by the cap"
NOTE = f"{NINE}; totals are lower bounds"
TEN_NOTE = f"{TEN}; totals are lower bounds"
PASSED, FAILED, TIMED_OUT, EXCLUDED = (
    Outcome.PASSED,
    Outcome.FAILED_TESTS,
    Outcome.TIMEOUT,
    Outcome.INFRA_ERROR,
)
# the nine trials of each arm of ``CUT``, a task each: its outcome, and whether the cap cut it
NINE_TRIALS = (
    (PASSED, True),
    (PASSED, True),
    (TIMED_OUT, True),
    (PASSED, False),
    (PASSED, False),
    (PASSED, False),
    (PASSED, False),
    (FAILED, False),
    (FAILED, False),
)
# the ten of ``TORN``: six passed, two of them cut off; two timed out, both cut off; two errors
TEN_TRIALS = (
    (PASSED, True),
    (PASSED, True),
    (TIMED_OUT, True),
    (TIMED_OUT, True),
    (PASSED, False),
    (PASSED, False),
    (PASSED, False),
    (PASSED, False),
    (EXCLUDED, False),
    (EXCLUDED, False),
)
# a task for each trial of ``NINE_TRIALS`` and of ``TEN_TRIALS``, no record in the catalog
NINE_TASKS = tuple(f"github:acme/gone:{number}" for number in range(1, 10))
TEN_TASKS = (*NINE_TASKS, "github:acme/gone:10")


COUNTED = {"input_tokens": 1000, "output_tokens": 100}  # a thousand tokens in, a hundred out


def _kept(catalog: FileCatalog) -> dict[str, Any]:
    """What each trial of ``CUT``'s arms holds: a token count, and a log whose line of result
    says the trial cost 0.10 USD."""
    return {**COUNTED, "agent_log_ref": catalog.put_blob(_stream(_result(0.10)))}


@pytest.fixture
def cut(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
    """The review app over a catalog that holds three finished runs. ``CUT``: arm-a and arm-b
    over the same nine tasks with the same outcomes — six passed, one timed out, two failed —
    arm-a's three first trials cut off by the cap and none of arm-b's; each trial with a token
    count and a cost. ``TORN``: one arm over ten tasks, four of its trials cut off and two
    ended in an infra error, which is a fifth of them — over the share a report allows, so its
    arm is unreliable; its trials with a token count and no cost. ``BARE``, of another cohort:
    one arm over the same ten tasks, likewise cut off and unreliable, its trials with neither
    a count nor a cost, and one arm with no trial. ``WAITING``, of a cohort of its own and
    still running: one arm over the same ten tasks with a count and a cost for each, and a
    trial planned that never finished, and one arm with no trial."""
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    build(tmp_path / CATALOG)
    eval_config = load_eval_config(write_eval_config(tmp_path))
    clock = FakeClock(NOW)
    with FileCatalog(tmp_path / CATALOG, clock=clock) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, eval_config, CUT, (ARM_A, ARM_B), status="finished")
        for arm in (ARM_A, ARM_B):
            for task, (outcome, was_cut) in zip(NINE_TASKS, NINE_TRIALS, strict=True):
                make_trial(
                    store,
                    CUT,
                    arm,
                    task,
                    outcome,
                    flags=(FLAG,) if was_cut and arm == ARM_A else (),
                    **_kept(catalog),
                )
        clock.advance(timedelta(days=1))
        make_run(store, catalog, eval_config, TORN, (TORN_ARM,), status="finished")
        for task, (outcome, was_cut) in zip(TEN_TASKS, TEN_TRIALS, strict=True):
            make_trial(
                store,
                TORN,
                TORN_ARM,
                task,
                outcome,
                flags=(FLAG,) if was_cut else (),
                **COUNTED,
            )
        clock.advance(timedelta(days=1))
        make_run(
            store,
            catalog,
            eval_config,
            BARE,
            (BARE_ARM, BARE_OTHER),
            status="finished",
            task_set=OTHERS,
            prompt=OTHERS,
        )
        for task, (outcome, was_cut) in zip(TEN_TASKS, TEN_TRIALS, strict=True):
            make_trial(store, BARE, BARE_ARM, task, outcome, flags=(FLAG,) if was_cut else ())
        clock.advance(timedelta(days=1))
        make_run(
            store,
            catalog,
            eval_config,
            WAITING,
            (WAITING_ARM, WAITING_OTHER),
            status="running",
            task_set=THEIRS,
            prompt=THEIRS,
        )
        for task, (outcome, was_cut) in zip(TEN_TASKS, TEN_TRIALS, strict=True):
            make_trial(
                store,
                WAITING,
                WAITING_ARM,
                task,
                outcome,
                flags=(FLAG,) if was_cut else (),
                **_kept(catalog),
            )
        store.plan_trials(WAITING, [(WAITING_ARM, "github:acme/gone:11", 0)])
    with served(review_app(tmp_path, eval_config)) as running:
        yield running


def _arms(page: str) -> dict[str, list[str]]:
    """A run's table of arms, its rows by arm."""
    return {cells[0]: cells for cells in _cells(page, "<h2>Arms</h2>")}


def test_cut_off_counts_the_finished_trials_that_carry_the_cap_s_flag() -> None:
    """How many of an arm's trials the per-trial token cap cut off: the finished ones — done,
    with an outcome, whatever it is — that carry the flag; a trial that never finished counts
    nowhere, nor a finished one that carries another flag alone."""
    trials = [
        _trial(1, flags=(FLAG,)),
        _trial(2, "timeout", flags=(FLAG,)),
        _trial(3, "infra_error", flags=(FLAG, "log_truncated")),
        _trial(4),
        _trial(5, "failed_tests", flags=("tests_modified",)),
        _trial(6, status="running", flags=(FLAG,)),
        _trial(7, None, flags=(FLAG,)),
    ]

    assert cut_off(trials) == 3
    assert cut_off([]) == 0
    assert cut_off([_trial(1), _trial(2, "failed_tests")]) == 0


def test_an_arm_s_row_says_nothing_of_a_cap_where_it_is_told_of_none(tmp_path: Path) -> None:
    """An arm's row is written from its report and how many of its trials were cut off; where
    that is left out none were, and no note stands in the row — beside figures that would
    carry one, a count of tokens and a cost, as beside any others."""
    eval_config = load_eval_config(write_eval_config(tmp_path))
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW)) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, eval_config, CUT, (ARM_A,), status="finished")
        make_trial(store, CUT, ARM_A, TASK_ID, Outcome.PASSED, **_kept(catalog))
        trials = store.trials(CUT)
        (arm,) = build_report(store, CUT, catalog=catalog, costs=trial_costs(catalog, trials)).arms
    row = _arm_row(Pen(()), arm, CUT)

    assert ">arm-a</a></td>" in row
    assert "<td>1100</td>" in row, "its tokens, counted"
    assert "0.1000 USD total," in row, "its cost, measured"
    assert "cut off" not in row


def test_the_arms_table_says_beside_tokens_and_cost_how_many_of_an_arm_s_trials_were_cut_off(
    cut: Site, tmp_path: Path
) -> None:
    """Beside an arm's tokens and its cost its row says how many of its trials the cap cut off
    and that the totals are lower bounds; an arm with no trial cut off says nothing of the cap.
    Its rate is what its report gives: a trial the cap cut off that wrote a patch is graded as
    any other, and counts for its task as it ended."""
    page = cut.get(f"/eval/run/{CUT}")
    printed = json.loads(reported(tmp_path / "assay-eval.yaml", "report", CUT))
    by_arm = {one["arm_id"]: one for one in printed["arms"]}

    assert page.status == 200
    rows = _arms(page.text)
    cost = "0.9000 USD total, 0.1000 per trial, 0.1000 per passing trial; 9 of 9 trials had a cost"
    assert (rows[ARM_A][11], rows[ARM_A][13]) == (f"9900 ({NOTE})", f"{cost} ({NOTE})")
    assert (rows[ARM_B][11], rows[ARM_B][13]) == ("9900", cost)
    assert "cut off" not in "".join(rows[ARM_B])
    # six tasks passed of nine, on each arm: the flag moved no pass count
    assert by_arm[ARM_A]["pass_at_1"] == by_arm[ARM_B]["pass_at_1"] == 6 / 9
    assert (
        (rows[ARM_A][5], rows[ARM_A][7])
        == (rows[ARM_B][5], rows[ARM_B][7])
        == (
            "9 / 9 / 9 / 0",
            "66.7%",
        )
    )


def test_an_arm_s_row_says_how_many_of_its_trials_were_cut_off_in_its_own_count(
    cut: Site,
) -> None:
    """The note counts the arm's own trials: of the ten of ``TORN``'s arm four were cut off,
    and the note says four of ten beside its tokens."""
    cells = _arms(cut.get(f"/eval/run/{TORN}").text)[TORN_ARM]

    assert cells[11] == f"11000 ({TEN_NOTE})"


def test_the_note_stands_beside_a_total_and_not_beside_not_measured(cut: Site) -> None:
    """The note calls the figure beside it a lower bound, so it stands where a figure does. Of
    ``TORN``'s arm the tokens were counted and no cost reported: the note stands beside the
    tokens and the cost cell says not measured and nothing more. Of ``BARE``'s arm nothing was
    counted: no note stands in its row. The count is said still where a page marks an arm."""
    torn = _arms(cut.get(f"/eval/run/{TORN}").text)[TORN_ARM]
    bare = _arms(cut.get(f"/eval/run/{BARE}").text)[BARE_ARM]

    assert (torn[13], bare[11], bare[13]) == ("not measured",) * 3
    assert "cut off" not in "".join(bare)
    compared = cut.get(_compare_path(f"{BARE}:{BARE_ARM}", f"{BARE}:{BARE_OTHER}"))
    # the other arm planned no trial, and its run has a report: it is marked with nothing
    assert [one[-1] for one in arm_rows(compared.text)] == [f"unreliable; {TEN}", ""]
    trends = cut.get(f"/eval/trends?cohort={OTHERS}:{OTHERS}")
    assert [(one[4], one[-1]) for one in _rows(trends.text) if len(one) > 1] == [
        (f"{BARE}: {BARE_ARM}", f"unreliable; {TEN}; drift alert; not drawn"),
        (f"{BARE}: {BARE_OTHER}", "drift alert"),  # the run's broken share is the arm's
    ]


def test_the_compare_page_marks_an_arm_whose_trials_were_cut_off(cut: Site) -> None:
    """In the table of arms the Mark column says of an arm with cut-off trials how many were
    cut off; where its report calls it unreliable too it says both, unreliable first; an arm
    with none cut off is marked with nothing, and no rate is moved."""
    chosen = [f"{TORN}:{TORN_ARM}", f"{CUT}:{ARM_A}", f"{CUT}:{ARM_B}"]
    page = cut.get(_compare_path(*chosen))

    assert page.status == 200
    rows = arm_rows(page.text)
    assert [one[0] for one in rows] == chosen
    assert [one[-1] for one in rows] == [f"unreliable; {TEN}", NINE, ""]
    assert [one[3] for one in rows[1:]] == ["66.7%", "66.7%"]


def test_the_trends_page_marks_a_point_whose_arm_s_trials_were_cut_off(cut: Site) -> None:
    """In the trends table the Marks of a point say how many of its arm's trials the cap cut
    off, after the word unreliable where its report says so; a point of an arm with none cut
    off says nothing of the cap."""
    page = cut.get(f"/eval/trends?cohort={HASH}:{HASH}")

    assert page.status == 200
    assert [(one[4], one[-1]) for one in _rows(page.text) if len(one) > 1] == [
        (f"{CUT}: {ARM_A}", NINE),
        (f"{TORN}: {TORN_ARM}", f"unreliable; {TEN}; drift alert; not drawn"),
        (f"{CUT}: {ARM_B}", ""),
    ]


def test_the_count_is_of_an_arm_s_finished_trials_and_not_of_its_planned_ones(cut: Site) -> None:
    """``WAITING``'s arm has ten trials finished and an eleventh planned that never finished:
    the count says four of ten — of the finished — on a run's page, on the compare page and on
    the trends page, and beside it that eleven were planned."""
    cells = _arms(cut.get(f"/eval/run/{WAITING}").text)[WAITING_ARM]

    assert (cells[5], cells[11]) == ("11 / 8 / 10 / 2", f"11000 ({TEN_NOTE})")
    compared = cut.get(_compare_path(f"{WAITING}:{WAITING_ARM}", f"{WAITING}:{WAITING_OTHER}"))
    assert [one[-1] for one in arm_rows(compared.text)] == [f"unreliable; {TEN}", ""]
    trends = cut.get(f"/eval/trends?cohort={THEIRS}:{THEIRS}")
    assert [(one[4], one[-1]) for one in _rows(trends.text) if len(one) > 1] == [
        (f"{WAITING}: {WAITING_ARM}", f"incomplete; unreliable; {TEN}; not drawn"),
        (f"{WAITING}: {WAITING_OTHER}", "incomplete"),  # a run still running is incomplete
    ]


def test_one_trial_cut_off_is_said_as_one_on_each_page_that_marks_an_arm(tmp_path: Path) -> None:
    """One trial of an arm cut off by the cap — the common case — is counted as one: beside the
    arm's tokens and its cost on a run's page, in its Mark on the compare page and in its
    point's Marks on the trends page. An arm beside it with none cut off is marked with
    nothing. Kills the mutant that says nothing of a single cut-off."""
    once = "once-2026-12-17"
    tasks = NINE_TASKS[:3]
    eval_config = load_eval_config(write_eval_config(tmp_path))
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW)) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, eval_config, once, (ARM_A, ARM_B), status="finished")
        for arm, cut in ((ARM_A, tasks[:1]), (ARM_B, ())):
            for task in tasks:
                make_trial(
                    store,
                    once,
                    arm,
                    task,
                    Outcome.PASSED,
                    flags=(FLAG,) if task in cut else (),
                    **_kept(catalog),
                )
    with served(review_app(tmp_path, eval_config)) as site:
        cells = _arms(site.get(f"/eval/run/{once}").text)
        compared = arm_rows(site.get(_compare_path(f"{once}:{ARM_A}", f"{once}:{ARM_B}")).text)
        trends = _rows(site.get(f"/eval/trends?cohort={HASH}:{HASH}").text)

    one = "1 of 3 cut off by the cap"
    cost = "0.3000 USD total, 0.1000 per trial, 0.1000 per passing trial; 3 of 3 trials had a cost"
    assert (cells[ARM_A][11], cells[ARM_A][13]) == (
        f"3300 ({one}; totals are lower bounds)",
        f"{cost} ({one}; totals are lower bounds)",
    )
    assert (cells[ARM_B][11], cells[ARM_B][13]) == ("3300", cost)
    assert [row[-1] for row in compared] == [one, ""]
    assert [(row[4], row[-1]) for row in trends if len(row) > 1] == [
        (f"{once}: {ARM_A}", one),
        (f"{once}: {ARM_B}", ""),
    ]
