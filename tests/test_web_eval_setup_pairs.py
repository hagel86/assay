"""The compare page and the trends page pair runs as `assay eval compare` does: by the tasks,
the prompt and the setup their trials ran. An arm of a run under another setup is held back in
the picker and says why, and chosen all the same it is of another cohort and is not charted
with the first. A run whose setup command is not recorded is a cohort of its own. On the
trends a point under another setup is joined to no line and names the change."""

from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path

import pytest
from test_catalog_store import FakeClock
from test_edit_statement import NOW, TASK_ID
from test_eval_compare import _OTHER_HASH
from test_web_app import Site
from test_web_eval_pages import (
    ARM_A,
    CATALOG,
    HASH,
    PAIR,
    _cells,
    _compare_path,
    _terms,
    make_run,
    make_trial,
)
from test_web_eval_pages import paired as paired
from test_web_eval_pages import site as site
from test_web_eval_trends import AT_HAND, FIRST, TREND, _wave, opened

from assay.catalog.store import FileCatalog
from assay.eval.compare import ArmRef, compare
from assay.eval.config import load_eval_config
from assay.eval.metrics import BY_HARNESS, cohorts, trends
from assay.eval.store import EvalArm, EvalStore, SetupRecord
from assay.types import Outcome

SETUP = "sha256:" + "e" * 64  # what a run records whose trials ran one setup command
TOOLED = "tooled-2026-12-11"  # a run that recorded that setup
ALIKE = "alike-2026-12-12"  # another that recorded the same
BLIND = "blind-2026-12-13"  # one that recorded none
LOST = "lost-2026-12-14"  # one that ran a command whose hash it did not record
# The runs the site already holds recorded no setup and kept none: they read as `none`.
THEIRS = (PAIR, BLIND)


def _said(page: str, ref: str) -> str:
    """How the picker offers ``ref``: the opening of its option, without the arm's own line."""
    found = re.search(rf'<option value="{ref}"([^>]*)>(.*?)</option>', page)
    assert found is not None, ref
    held, line = str(found[1]), str(found[2])
    return ("held" if "disabled" in held else "offered") + " " + line.partition(" — ")[2]


@pytest.fixture
def tooled(paired: Site, tmp_path: Path) -> Site:
    """``paired``, with four more finished runs over the same tasks and prompt, each of one
    arm with one passed trial: ``TOOLED`` and ``ALIKE`` recording ``SETUP``, ``BLIND``
    recording none, and ``LOST`` keeping a setup record for its trial and no hash."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    for days, run_id, held in (
        (1, TOOLED, SETUP),
        (2, ALIKE, SETUP),
        (3, BLIND, "none"),
        (4, LOST, None),
    ):
        with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=days))) as cat:
            store = EvalStore(cat)
            make_run(store, cat, config, run_id, (ARM_A,), status="finished")
            trial = make_trial(store, run_id, ARM_A, TASK_ID, Outcome.PASSED)
            if held is None:
                store.note_setup(SetupRecord(trial.trial_id, 1.0, ("deps",)))
            else:
                with cat.transaction() as conn:
                    conn.execute(
                        "UPDATE eval_runs SET setup_hash = ? WHERE run_id = ?", (held, run_id)
                    )
    return paired


# --- the compare page ---------------------------------------------------------------------------


def test_an_arm_of_a_run_under_another_setup_is_held_back_and_says_why(tooled: Site) -> None:
    # A run that recorded no setup and ran none: offered are the arms of runs that recorded
    # none, held as of another setup are those of runs that recorded a command, and held
    # saying so is that of a run which ran a command it did not record, for whether the two
    # ran under one setup is not known.
    page = tooled.get(_compare_path(f"{PAIR}:{ARM_A}")).text

    assert _said(page, f"{TOOLED}:{ARM_A}") == "held another setup"
    assert _said(page, f"{ALIKE}:{ARM_A}") == "held another setup"
    assert _said(page, f"{LOST}:{ARM_A}") == "held a setup not recorded"
    assert _said(page, f"{BLIND}:{ARM_A}") == "offered the same tasks, prompt and setup"


def test_the_arms_of_a_run_under_the_same_setup_are_offered_and_the_rest_are_held(
    tooled: Site,
) -> None:
    page = tooled.get(_compare_path(f"{TOOLED}:{ARM_A}")).text

    assert _said(page, f"{ALIKE}:{ARM_A}") == "offered the same tasks, prompt and setup"
    for other in THEIRS:
        assert _said(page, f"{other}:{ARM_A}") == "held another setup"
    # The one that ran a command nobody recorded is held back too, and is not said to be of
    # another setup: whether the two ran under one is not known.
    assert _said(page, f"{LOST}:{ARM_A}") == "held a setup not recorded"


def test_an_arm_of_a_run_whose_setup_command_is_not_recorded_is_held_back_saying_so(
    tooled: Site,
) -> None:
    # Whichever of the two is chosen, the pair holds a run whose setup command is not
    # recorded: whether they ran under one setup is not known, and the picker says that.
    page = tooled.get(_compare_path(f"{LOST}:{ARM_A}")).text

    for other in (TOOLED, ALIKE, BLIND, PAIR):
        assert _said(page, f"{other}:{ARM_A}") == "held a setup not recorded"


def _lost_run(tmp_path: Path, run_id: str, *, prompt: str = HASH) -> None:
    """One more finished run over another task set, under ``prompt``, with a trial that kept a
    record and no hash: a command ran in it whose hash nobody recorded."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=5))) as cat:
        store = EvalStore(cat)
        make_run(
            store,
            cat,
            config,
            run_id,
            (ARM_A,),
            status="finished",
            task_set=_OTHER_HASH,
            prompt=prompt,
        )
        trial = make_trial(store, run_id, ARM_A, TASK_ID, Outcome.PASSED)
        store.note_setup(SetupRecord(trial.trial_id, 1.0, ("deps",)))


def test_an_arm_over_other_tasks_and_under_a_setup_nobody_recorded_names_what_differs(
    tmp_path: Path, tooled: Site
) -> None:
    # Two more finished runs over another task set, one under the same prompt and one under
    # another, each with a trial that kept a setup record and no hash. Beside an arm of a run
    # that recorded its setup each is held back, named for all that differs, the setup last and
    # as not recorded.
    _lost_run(tmp_path, "other-tasks-lost")
    _lost_run(tmp_path, "other-both-lost", prompt=_OTHER_HASH)
    page = tooled.get(_compare_path(f"{TOOLED}:{ARM_A}")).text

    assert _said(page, "other-tasks-lost:arm-a") == "held another task set and a setup not recorded"
    assert _said(page, "other-both-lost:arm-a") == (
        "held another task set, prompt template and a setup not recorded"
    )


def test_a_pair_over_other_tasks_with_a_setup_nobody_recorded_is_said_to_use_other_tasks(
    tmp_path: Path, tooled: Site
) -> None:
    # Two runs that differ in their tasks, and one ran a command nobody recorded: the pair is
    # unmatched for both, and the page says the two use different tasks or prompts, and not that
    # their setups are not known to be the same.
    _lost_run(tmp_path, "other-tasks-lost")
    page = tooled.get(_compare_path(f"{LOST}:{ARM_A}", "other-tasks-lost:arm-a")).text

    assert "<td>unmatched" in page and "Task diff" not in page
    assert "task-set hashes differ" in page and "an unrecorded setup command" in page
    assert (
        '<p class="flag">These arms use different tasks or prompts, so they are not charted'
        " together.</p>\n"
    ) in page
    assert "setups known to be the same" not in page


def test_a_pair_whose_setups_are_not_known_to_differ_is_not_said_to_have_run_under_other_ones(
    tooled: Site,
) -> None:
    # One ran a command nobody recorded: the pair is unmatched for its setup alone and is not
    # charted together, and where the task diff would stand the page says that the two did
    # not run under setups known to be the same, and not that they ran under different ones.
    page = tooled.get(_compare_path(f"{LOST}:{ARM_A}", f"{TOOLED}:{ARM_A}")).text

    assert "<td>unmatched" in page and "Task diff" not in page
    assert (
        '<p class="flag">These arms did not run under setups known to be the same, so they'
        " are not charted together.</p>\n"
    ) in page
    assert "ran under different setups" not in page


def test_arms_of_runs_under_another_setup_are_of_two_cohorts_and_only_the_first_is_charted(
    tooled: Site,
) -> None:
    first = tooled.get(_compare_path(f"{TOOLED}:{ARM_A}", f"{PAIR}:{ARM_A}")).text

    (row,) = _cells(first, "<h2>Pairs</h2>")
    assert row[2] == f"unmatched (setup hashes differ: {SETUP} in {TOOLED}, not recorded in {PAIR})"
    # The cohort charted is the first arm's, and its header says the setup it ran under; the
    # other arm is of another cohort and is not charted with it.
    assert ["Setup", SETUP[7:15]] in _terms(first)
    assert "not charted: other cohort" in first

    second = tooled.get(_compare_path(f"{PAIR}:{ARM_A}", f"{TOOLED}:{ARM_A}")).text

    (row,) = _cells(second, "<h2>Pairs</h2>")
    assert row[2] == f"unmatched (setup hashes differ: not recorded in {PAIR}, {SETUP} in {TOOLED})"
    assert all(term != "Setup" for term, _ in _terms(second))
    assert "not charted: other cohort" in second


def test_an_arm_of_a_run_that_differs_in_more_than_setup_names_each_and_all_at_once(
    tmp_path: Path, tooled: Site
) -> None:
    # Three more finished runs, each recording the setup the arm chosen lacks: one over
    # another task set, one under another prompt template, and one over and under both.
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    for days, run_id, task_set, prompt in (
        (5, "other-tasks-tooled", _OTHER_HASH, HASH),
        (6, "other-prompt-tooled", HASH, _OTHER_HASH),
        (7, "other-both-tooled", _OTHER_HASH, _OTHER_HASH),
    ):
        with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=days))) as cat:
            store = EvalStore(cat)
            make_run(
                store,
                cat,
                config,
                run_id,
                (ARM_A,),
                status="finished",
                task_set=task_set,
                prompt=prompt,
            )
            make_trial(store, run_id, ARM_A, TASK_ID, Outcome.PASSED)
            with cat.transaction() as conn:
                conn.execute(
                    "UPDATE eval_runs SET setup_hash = ? WHERE run_id = ?", (SETUP, run_id)
                )
    # The arm chosen is of a run that recorded no setup and ran none.
    page = tooled.get(_compare_path(f"{PAIR}:{ARM_A}")).text

    assert _said(page, "other-tasks-tooled:arm-a") == "held another task set and setup"
    assert _said(page, "other-prompt-tooled:arm-a") == "held another prompt template and setup"
    assert _said(page, "other-both-tooled:arm-a") == (
        "held another task set, prompt template and setup"
    )


def test_the_header_of_a_cohort_whose_command_nobody_recorded_says_so(tooled: Site) -> None:
    first = tooled.get(_compare_path(f"{LOST}:{ARM_A}", f"{TOOLED}:{ARM_A}")).text

    assert ["Setup", "an unrecorded setup command"] in _terms(first)
    assert "not charted: other cohort" in first


def test_a_pair_that_differs_in_setup_alone_is_said_to(tmp_path: Path, tooled: Site) -> None:
    page = tooled.get(_compare_path(f"{TOOLED}:{ARM_A}", f"{BLIND}:{ARM_A}")).text

    # The pair's row names setup; where the task diff would stand, the page says the two ran
    # under different setups, and not that they ran other tasks or prompts.
    assert "<td>unmatched" in page and "Task diff" not in page
    assert (
        '<p class="flag">These arms ran under different setups, so they are not charted'
        " together.</p>\n"
    ) in page
    assert "different tasks or prompts" not in page


@pytest.mark.parametrize("tooled_too", [False, True], ids=["prompt-alone", "prompt-and-setup"])
def test_a_pair_that_differs_in_its_prompt_is_said_to(
    tmp_path: Path, tooled: Site, tooled_too: bool
) -> None:
    # The pair's row names the prompt template, and the setup too where the runs differ in it;
    # where the task diff would stand, the page says the two use different tasks or prompts,
    # and not that they ran under other setups alone.
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=6))) as cat:
        store = EvalStore(cat)
        make_run(
            store, cat, config, "other-prompt", (ARM_A,), status="finished", prompt=_OTHER_HASH
        )
        make_trial(store, "other-prompt", ARM_A, TASK_ID, Outcome.PASSED)
        if tooled_too:
            with cat.transaction() as conn:
                conn.execute(
                    "UPDATE eval_runs SET setup_hash = ? WHERE run_id = 'other-prompt'", (SETUP,)
                )
    page = tooled.get(_compare_path(f"{PAIR}:{ARM_A}", "other-prompt:arm-a")).text

    assert "<td>unmatched" in page and "prompt-template hashes differ" in page
    assert "Task diff" not in page
    assert (
        '<p class="flag">These arms use different tasks or prompts, so they are not charted'
        " together.</p>\n"
    ) in page


def test_arms_are_grouped_by_the_setup_their_runs_ran_too(tmp_path: Path, tooled: Site) -> None:
    with FileCatalog(tmp_path / CATALOG) as cat:
        store = EvalStore(cat)
        groups = cohorts(
            store,
            *(f"{run_id}:{ARM_A}" for run_id in (PAIR, TOOLED, ALIKE, LOST, BLIND)),
        )

    # A group's arms in the order they were named, and the groups in the order of the first
    # arm in each: a run that ran a command nobody recorded is a group of its own.
    assert [
        (getattr(one, "setup_hash", None), [str(member.ref) for member in one.members])
        for one in groups
    ] == [
        ("none", [f"{PAIR}:{ARM_A}", f"{BLIND}:{ARM_A}"]),
        (SETUP, [f"{TOOLED}:{ARM_A}", f"{ALIKE}:{ARM_A}"]),
        (f"an unrecorded setup command in {LOST}", [f"{LOST}:{ARM_A}"]),
    ]


PERSON = "person-2026-12-15"  # a human baseline over the site's tasks, under another prompt
ANOTHER = "another-2026-12-16"  # a second one, under the first one's prompt


def _a_person(tmp_path: Path, run_id: str, *, task_set: str = HASH) -> None:
    """A finished human run over ``task_set`` that carries the record and holds one passed
    trial of its ``human`` arm, under another prompt template than the site's runs."""
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=8))) as cat:
        store = EvalStore(cat)
        store.create_run(
            run_id=run_id,
            config_hash=HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash=task_set,
            prompt_hash=_OTHER_HASH,
            seed=11,
            sandbox_backend="human",
            budget_json="{}",
            assay_version="0.1.0",
            baseline_json='{"at": "2026-12-19T09:00:00+00:00", "by": null, "label": "a person",'
            ' "passed": 1, "tasks": 1}',
        )
        store.add_arm(EvalArm(run_id, "human", HASH, "human", "", None, None, "human", "{}"))
        make_trial(store, run_id, "human", TASK_ID, Outcome.PASSED)
        store.set_run_status(run_id, "finished")


def _grouped(store: EvalStore, *arms: ArmRef | str) -> list[tuple[str, str, list[str]]]:
    """How ``cohorts`` groups the ``arms``: each group's prompt template hash, the setup its
    runs are grouped by, and the arms of it in the order they were named."""
    return [
        (one.prompt_hash, one.setup_hash, [str(member.ref) for member in one.members])
        for one in cohorts(store, *arms)
    ]


def test_a_human_arm_is_of_every_cohort_of_the_arms_it_pairs_with(
    tmp_path: Path, tooled: Site
) -> None:
    # The human is paired on the task set alone. By its own hashes the baseline is a cohort
    # apart, under another prompt template; it is of every cohort of the arms chosen over its
    # task set, whatever setup they ran, and of none over other tasks. A group's hashes are
    # the agents' runs', and its arms stand in the order they were named.
    _a_person(tmp_path, PERSON)
    _lost_run(tmp_path, "other-tasks-lost")
    person = f"{PERSON}:human"
    with FileCatalog(tmp_path / CATALOG) as cat:
        groups = _grouped(
            EvalStore(cat),
            person,
            f"{PAIR}:{ARM_A}",
            f"{TOOLED}:{ARM_A}",
            f"{LOST}:{ARM_A}",
            "other-tasks-lost:arm-a",
        )

    assert groups == [
        (HASH, "none", [person, f"{PAIR}:{ARM_A}"]),
        (HASH, SETUP, [person, f"{TOOLED}:{ARM_A}"]),
        (HASH, f"an unrecorded setup command in {LOST}", [person, f"{LOST}:{ARM_A}"]),
        (HASH, "an unrecorded setup command in other-tasks-lost", ["other-tasks-lost:arm-a"]),
    ]


def test_a_human_arm_named_after_the_arms_it_pairs_with_joins_their_groups_in_their_order(
    tmp_path: Path, tooled: Site
) -> None:
    # Named after the agents' arms, the human is still of each of their cohorts, and the
    # groups keep the order of the agents named: the first arm of each is the agent's. An
    # arm named as the reference its text is read to is taken as that reference.
    _a_person(tmp_path, PERSON)
    person = f"{PERSON}:human"
    with FileCatalog(tmp_path / CATALOG) as cat:
        groups = _grouped(
            EvalStore(cat), ArmRef(TOOLED, ARM_A), person, f"{PAIR}:{ARM_A}", ArmRef(ALIKE, ARM_A)
        )

    assert groups == [
        (HASH, SETUP, [f"{TOOLED}:{ARM_A}", person, f"{ALIKE}:{ARM_A}"]),
        (HASH, "none", [person, f"{PAIR}:{ARM_A}"]),
    ]


def test_a_human_arm_chosen_with_no_arm_over_its_tasks_is_a_cohort_of_its_own(
    tmp_path: Path, tooled: Site
) -> None:
    # A record alone makes a run nobody's partner: chosen beside an arm over other tasks,
    # or alone, the human is grouped by its own hashes as any run is.
    _a_person(tmp_path, PERSON)
    _lost_run(tmp_path, "other-tasks-lost")
    person = f"{PERSON}:human"
    with FileCatalog(tmp_path / CATALOG) as cat:
        store = EvalStore(cat)
        beside = _grouped(store, person, "other-tasks-lost:arm-a")
        alone = _grouped(store, person)

    assert beside == [
        (_OTHER_HASH, "none", [person]),
        (HASH, "an unrecorded setup command in other-tasks-lost", ["other-tasks-lost:arm-a"]),
    ]
    assert alone == [(_OTHER_HASH, "none", [person])]


def test_two_human_arms_are_grouped_by_their_own_hashes_as_no_arm_pairs_them(
    tmp_path: Path, tooled: Site
) -> None:
    # Two human arms are not ranked against each other: neither is of a cohort by pairing,
    # so they share one only where their runs' own hashes are alike.
    _a_person(tmp_path, PERSON)
    _a_person(tmp_path, ANOTHER)
    with FileCatalog(tmp_path / CATALOG) as cat:
        store = EvalStore(cat)
        alike = _grouped(store, f"{PERSON}:human", f"{ANOTHER}:human")
        with cat.transaction() as conn:
            conn.execute("UPDATE eval_runs SET prompt_hash = ? WHERE run_id = ?", (HASH, ANOTHER))
        apart = _grouped(store, f"{PERSON}:human", f"{ANOTHER}:human")

    assert alike == [(_OTHER_HASH, "none", [f"{PERSON}:human", f"{ANOTHER}:human"])]
    assert apart == [
        (_OTHER_HASH, "none", [f"{PERSON}:human"]),
        (HASH, "none", [f"{ANOTHER}:human"]),
    ]


def test_an_arm_written_some_other_way_is_refused_as_compare_refuses_it(
    tmp_path: Path, tooled: Site
) -> None:
    # What the arm is and what there is to choose from, in compare's own words.
    with FileCatalog(tmp_path / CATALOG) as cat:
        store = EvalStore(cat)
        with pytest.raises(ValueError) as by_compare:
            compare(store, ARM_A)
        with pytest.raises(ValueError) as by_cohorts:
            cohorts(store, ARM_A)

    assert str(by_cohorts.value) == str(by_compare.value)
    assert str(by_cohorts.value).startswith(
        "expected an arm as RUN:ARM, got 'arm-a'. Arms stored: "
    )


# --- the trends ---------------------------------------------------------------------------------


def test_a_point_under_another_setup_is_joined_to_no_line_and_names_the_change(
    site: Site, tmp_path: Path
) -> None:
    clock = FakeClock(FIRST)
    with opened(tmp_path, clock) as (store, catalog, configs):
        _wave(clock, store, catalog, configs, "blind-1", {ARM_A: {}})
        for run_id in ("tooled-1", "tooled-2"):
            _wave(clock, store, catalog, configs, run_id, {ARM_A: {}})
            with catalog.transaction() as conn:
                conn.execute(
                    "UPDATE eval_runs SET setup_hash = ? WHERE run_id = ?", (SETUP, run_id)
                )
        found = trends(store, catalog, configs[AT_HAND], (TREND, TREND), BY_HARNESS, "m1")

    (series,) = found.series
    # The change is named and no line joins across it; two points under one setup are joined.
    assert [(one.run.run_id, one.joined, one.differences) for one in series.moments] == [
        ("blind-1", True, ()),
        ("tooled-1", False, ("setup",)),
        ("tooled-2", True, ()),
    ]
