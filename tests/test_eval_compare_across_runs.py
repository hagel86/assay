"""Arms of two different runs, compared: when they are compared, when they are not and what
says so, in the comparison, on the command's line and on the compare page; and what a
mistyped id is told."""

from __future__ import annotations

import json
import re
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_catalog_store import FakeClock
from test_edit_statement import NOW, TASK_ID
from test_eval_compare import _F, _HASH, _OTHER_HASH, _P, _compare, _seed
from test_eval_compare_cli import _doc
from test_web_app import Site, shown
from test_web_eval_pages import (
    ARM_A,
    ARM_B,
    CATALOG,
    DAY,
    PAIR,
    RUN,
    _cells,
    _compare_path,
    make_run,
    make_trial,
)

# The fixtures the page tests use are pytest's to find in this module's globals.
from test_web_eval_pages import paired as paired
from test_web_eval_pages import site as site

from assay import cli
from assay.catalog.store import FileCatalog
from assay.eval.compare import Comparison, ComparisonSet, compare, render_json, render_text
from assay.eval.config import load_eval_config
from assay.eval.store import EvalArm, EvalStore, EvalStoreError
from assay.types import Outcome

NIGHT = "night"  # the original run, two arms
RERUN = "rerun"  # a rerun of one arm
OTHER_TASKS = "other-tasks-2026-12-08"
OTHER_PROMPT = "other-prompt-2026-12-08"  # the same tasks, another prompt template
OTHER_BOTH = "other-both-2026-12-08"  # another task set and another prompt template
TASKS = "task-set hashes differ"
ARMS = f"{NIGHT}:opus, {NIGHT}:sonnet, {RERUN}:haiku"  # every arm there is, sorted
PROMPT = "prompt-template hashes differ"
_RUNS: dict[str, Any] = {
    NIGHT: {"sonnet": [_P, _F, _P], "opus": [_F, _F, _P]},
    RERUN: {"haiku": [_P, _P, _F]},
}


# --- the comparison itself ------------------------------------------------------------------------


def test_two_arms_of_one_run_are_compared(tmp_path: Path) -> None:
    (pair,) = _compare(_seed(tmp_path, _RUNS), f"{NIGHT}:sonnet", f"{NIGHT}:opus")

    assert (pair.unmatched_reason, pair.n_tasks) == (None, 3)


def test_arms_of_two_runs_that_share_the_task_set_and_the_prompt_are_compared(
    tmp_path: Path,
) -> None:
    # A rerun that holds one arm, against an arm of the original run: the same tasks under the
    # same prompt template, so the two are ranked.
    (pair,) = _compare(_seed(tmp_path, _RUNS), f"{NIGHT}:sonnet", f"{RERUN}:haiku")

    assert (pair.verdict, pair.unmatched_reason) == ("tie", None)
    assert str(pair.a) == f"{NIGHT}:sonnet" and str(pair.b) == f"{RERUN}:haiku"
    assert pair.n_tasks == 3
    assert (pair.a_pass_b_fail, pair.b_pass_a_fail, pair.both_pass) == (1, 1, 1)


@pytest.mark.parametrize(
    ("options", "said"),
    [
        ({"task_set_hash": _OTHER_HASH}, TASKS),
        ({"prompt_hash": _OTHER_HASH}, PROMPT),
    ],
    ids=["task set", "prompt template"],
)
def test_arms_that_differ_in_a_field_are_not_ranked_and_the_reason_names_it_with_both_values(
    tmp_path: Path, options: dict[str, str], said: str
) -> None:
    runs = {NIGHT: _RUNS[NIGHT], RERUN: (_RUNS[RERUN], options)}
    (pair,) = _compare(_seed(tmp_path, runs), f"{NIGHT}:sonnet", f"{RERUN}:haiku")

    assert pair.verdict == "unmatched"
    assert pair.unmatched_reason == f"{said}: {_HASH} in {NIGHT}, {_OTHER_HASH} in {RERUN}"
    assert (pair.better, pair.n_tasks, pair.delta, pair.p_adjusted) == (None, 0, None, None)


def test_when_both_differ_the_reason_names_both_fields_each_with_both_values(
    tmp_path: Path,
) -> None:
    both = {"task_set_hash": _OTHER_HASH, "prompt_hash": _OTHER_HASH}
    runs = {NIGHT: _RUNS[NIGHT], RERUN: (_RUNS[RERUN], both)}
    (pair,) = _compare(_seed(tmp_path, runs), f"{RERUN}:haiku", f"{NIGHT}:sonnet")

    # in the order the arms were given: the first arm's run first in each field
    assert pair.unmatched_reason == (
        f"{TASKS}: {_OTHER_HASH} in {RERUN}, {_HASH} in {NIGHT}; "
        f"{PROMPT}: {_OTHER_HASH} in {RERUN}, {_HASH} in {NIGHT}"
    )


# --- a mistyped id ----------------------------------------------------------------


def test_an_unknown_run_is_named_with_the_runs_there_are(tmp_path: Path) -> None:
    with pytest.raises(EvalStoreError) as refused:
        _compare(_seed(tmp_path, _RUNS), f"{NIGHT}:sonnet", "nite:haiku")

    assert str(refused.value) == f"unknown run: 'nite'. Runs stored: {NIGHT}, {RERUN}"


def test_an_unknown_run_of_an_empty_catalog_is_named_with_no_run_to_list(tmp_path: Path) -> None:
    with FileCatalog(tmp_path / "cat") as cat, pytest.raises(EvalStoreError) as refused:
        compare(EvalStore(cat), "nite:haiku", f"{NIGHT}:sonnet")

    assert str(refused.value) == "unknown run: 'nite'. No run is stored"


def test_an_arm_a_run_does_not_have_is_named_with_the_arms_it_has(tmp_path: Path) -> None:
    with pytest.raises(EvalStoreError) as refused:
        _compare(_seed(tmp_path, _RUNS), f"{NIGHT}:sonet", f"{NIGHT}:sonet")

    assert str(refused.value) == f"run '{NIGHT}' has no arm 'sonet'. Its arms: opus, sonnet"


def test_an_arm_that_is_in_another_run_says_which_run_it_is_in(tmp_path: Path) -> None:
    # What was mistyped is the run's id, not the arm's: the arm is there, under another run.
    with pytest.raises(EvalStoreError) as refused:
        _compare(_seed(tmp_path, _RUNS), f"{NIGHT}:haiku", f"{NIGHT}:opus")

    assert str(refused.value) == (
        f"run '{NIGHT}' has no arm 'haiku'. Its arms: opus, sonnet. Arm 'haiku' is in run '{RERUN}'"
    )


def test_an_arm_that_is_in_more_runs_than_one_names_each_run_it_is_in(tmp_path: Path) -> None:
    # What was mistyped is the run's id, and the arm is there under two runs: both are named.
    with FileCatalog(tmp_path / "cat") as cat:
        store = EvalStore(cat)
        _run(store, NIGHT, seed=11, arms={"a": [[_P]]})
        _run(store, "holder-1", seed=11, arms={"x": [[_P]]})
        _run(store, "holder-2", seed=11, arms={"x": [[_F]]})
        with pytest.raises(EvalStoreError) as refused:
            compare(store, f"{NIGHT}:x", f"{NIGHT}:a")

    assert str(refused.value) == (
        f"run '{NIGHT}' has no arm 'x'. Its arms: a. Arm 'x' is in run 'holder-1', run 'holder-2'"
    )


def test_an_arm_no_run_holds_is_named_with_the_arms_of_its_run_and_no_other(tmp_path: Path) -> None:
    with pytest.raises(EvalStoreError) as refused:
        _compare(_seed(tmp_path, _RUNS), f"{NIGHT}:haiku-2", f"{NIGHT}:opus")

    assert str(refused.value) == f"run '{NIGHT}' has no arm 'haiku-2'. Its arms: opus, sonnet"


# --- the command's line -----------------------------------------------------------


def _config_of(tmp_path: Path) -> Path:
    cat_dir = _seed(tmp_path / "seed", _RUNS)
    path = tmp_path / "assay-eval.yaml"
    path.write_text(yaml.safe_dump(_doc(cat_dir)), encoding="utf-8")
    return path


def test_the_command_says_which_field_differs_with_both_values_and_exits_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cat_dir = _seed(
        tmp_path / "seed",
        {NIGHT: _RUNS[NIGHT], RERUN: (_RUNS[RERUN], {"task_set_hash": _OTHER_HASH})},
    )
    config = tmp_path / "assay-eval.yaml"
    config.write_text(yaml.safe_dump(_doc(cat_dir)), encoding="utf-8")

    code = cli.main(
        [
            "eval",
            "compare",
            "--config",
            str(config),
            "--a",
            f"{NIGHT}:sonnet",
            "--b",
            f"{RERUN}:haiku",
        ]
    )

    assert code == 1
    assert (
        f"verdict: unmatched ({TASKS}: {_HASH} in {NIGHT}, {_OTHER_HASH} in {RERUN})"
        in capsys.readouterr().out
    )


def test_the_command_says_which_runs_and_arms_there_are_when_an_id_is_mistyped(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config_of(tmp_path)
    base = ["eval", "compare", "--config", str(config)]

    assert cli.main([*base, "--a", "nite:sonnet", "--b", f"{NIGHT}:opus"]) == 1
    assert capsys.readouterr().err == (
        f"assay: unknown run: 'nite'. Runs stored: {NIGHT}, {RERUN}\n"
    )
    assert cli.main([*base, "--a", f"{NIGHT}:haiku", "--b", f"{NIGHT}:opus"]) == 1
    assert capsys.readouterr().err == (
        f"assay: run '{NIGHT}' has no arm 'haiku'. Its arms: opus, sonnet. "
        f"Arm 'haiku' is in run '{RERUN}'\n"
    )


# --- the compare page ----------------------------------------------------------------


@pytest.fixture
def other_tasks(paired: Site, tmp_path: Path) -> Site:
    """``paired``, with one more finished run over another task set, its prompt the same."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    # a day after the newest run, so that the page lists it first
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=1))) as catalog:
        store = EvalStore(catalog)
        make_run(
            store, catalog, config, OTHER_TASKS, (ARM_A,), status="finished", task_set=_OTHER_HASH
        )
        make_trial(store, OTHER_TASKS, ARM_A, TASK_ID, Outcome.PASSED)
    return paired


@pytest.fixture
def other_prompts(other_tasks: Site, tmp_path: Path) -> Site:
    """``other_tasks``, with a run over the same tasks under another prompt template, and one
    under another task set and another prompt template."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    for days, run_id, task_set, prompt in (
        (2, OTHER_PROMPT, _HASH, _OTHER_HASH),
        (3, OTHER_BOTH, _OTHER_HASH, _OTHER_HASH),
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
    return other_tasks


def test_an_arm_of_another_run_says_which_of_the_two_it_lacks_and_holds_it_back(
    other_prompts: Site,
) -> None:
    page = other_prompts.get(_compare_path(f"{PAIR}:{ARM_A}")).text

    for run_id, made, lacks in (
        (OTHER_TASKS, "2026-12-11 09:00 UTC", "another task set"),
        (OTHER_PROMPT, "2026-12-12 09:00 UTC", "another prompt template"),
        (OTHER_BOTH, "2026-12-13 09:00 UTC", "another task set and prompt template"),
    ):
        assert (
            f'<option value="{run_id}:{ARM_A}" disabled>{run_id}: {ARM_A} (m1)'
            f" · {made} · finished — {lacks}</option>\n" in page
        )


def test_the_form_groups_the_arms_under_their_runs(other_tasks: Site) -> None:
    page = other_tasks.get("/eval/compare").text

    groups = dict(re.findall(r'<optgroup label="([^"]+)">\n((?:<option .*\n)+)</optgroup>', page))
    other = f"task set {_OTHER_HASH[7:15]} · prompt {_HASH[7:15]} · 1 arm"
    own = f"task set {_HASH[7:15]} · prompt {_HASH[7:15]} · 5 arms"
    assert list(groups) == [other, own]
    assert groups[other] == (
        f'<option value="{OTHER_TASKS}:{ARM_A}">{OTHER_TASKS}: {ARM_A} (m1)'
        " · 2026-12-11 09:00 UTC · finished</option>\n"
    )
    assert groups[own] == (
        f'<option value="{RUN}:{ARM_A}">{RUN}: {ARM_A} (m1)'
        " · 2026-12-10 21:00 UTC · running · 1 infra error</option>\n"
        f'<option value="{RUN}:{ARM_B}">{RUN}: {ARM_B} (m2)'
        " · 2026-12-10 21:00 UTC · running · 1 grader error</option>\n"
        f'<option value="{DAY}:{ARM_A}">{DAY}: {ARM_A} (m1)'
        " · 2026-12-10 09:00 UTC · finished</option>\n"
        f'<option value="{PAIR}:{ARM_A}">{PAIR}: {ARM_A} (m1)'
        " · 2026-12-08 09:00 UTC · finished</option>\n"
        f'<option value="{PAIR}:{ARM_B}">{PAIR}: {ARM_B} (m2)'
        " · 2026-12-08 09:00 UTC · finished</option>\n"
    )


def test_with_one_arm_chosen_the_arms_that_can_pair_with_it_are_offered_and_the_others_say_why(
    other_tasks: Site,
) -> None:
    page = other_tasks.get(_compare_path(f"{PAIR}:{ARM_A}")).text

    # the same run: nothing to say
    assert (
        f'<option value="{PAIR}:{ARM_B}">{PAIR}: {ARM_B} (m2)'
        " · 2026-12-08 09:00 UTC · finished</option>\n" in page
    )
    assert (
        f'<option value="{PAIR}:{ARM_A}" selected>{PAIR}: {ARM_A} (m1)'
        " · 2026-12-08 09:00 UTC · finished</option>\n" in page
    )
    # another run over the same tasks and prompt: offered
    assert (
        f'<option value="{RUN}:{ARM_A}">{RUN}: {ARM_A} (m1)'
        " · 2026-12-10 21:00 UTC · running · 1 infra error"
        " — the same tasks, prompt and setup</option>\n" in (page)
    )
    # another run over other tasks: not offered, and it says why
    assert (
        f'<option value="{OTHER_TASKS}:{ARM_A}" disabled>{OTHER_TASKS}: {ARM_A} (m1)'
        " · 2026-12-11 09:00 UTC · finished — another task set</option>\n"
    ) in page


def test_a_pair_that_cannot_be_compared_says_on_the_page_which_field_differs_and_how(
    other_tasks: Site,
) -> None:
    page = other_tasks.get(_compare_path(f"{PAIR}:{ARM_A}", f"{OTHER_TASKS}:{ARM_A}"))

    assert page.status == 200
    (row,) = _cells(page.text, "<h2>Pairs</h2>")
    assert row[2] == f"unmatched ({TASKS}: {_HASH} in {PAIR}, {_OTHER_HASH} in {OTHER_TASKS})"


def test_an_arm_of_a_run_whose_id_holds_a_colon_is_held_to_its_own_run(
    paired: Site, tmp_path: Path
) -> None:
    # A run id is read up to the arm's last colon, as the command reads it. With runs ``n:x``
    # and ``n``, the arm ``n:x:a`` is the first run's: it is chosen and not held back, and it
    # is the second run's arm that is, since the two run over another task set.
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    for days, run_id, task_set in ((1, "n:x", _HASH), (2, "n", _OTHER_HASH)):
        with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=days))) as cat:
            store = EvalStore(cat)
            make_run(store, cat, config, run_id, (ARM_A,), status="finished", task_set=task_set)
            make_trial(store, run_id, ARM_A, TASK_ID, Outcome.PASSED)

    page = paired.get(_compare_path(f"n:x:{ARM_A}")).text

    assert (
        f'<option value="n:x:{ARM_A}" selected>n:x: {ARM_A} (m1)'
        " · 2026-12-11 09:00 UTC · finished</option>\n" in page
    )
    assert (
        f'<option value="n:{ARM_A}" disabled>n: {ARM_A} (m1)'
        " · 2026-12-12 09:00 UTC · finished — another task set</option>\n" in page
    )


def test_a_run_with_no_arm_makes_no_group_of_its_own(paired: Site, tmp_path: Path) -> None:
    # The form offers arms; a run that holds none has nothing to offer, and no empty group.
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=1))) as cat:
        make_run(EvalStore(cat), cat, config, "armless", (), status="finished")

    page = paired.get("/eval/compare").text

    assert "armless" not in page
    # it is the newest run offered, so its cohort's group opens on it, and the oldest run's
    # arms are still offered in that group, which closes after them
    own = f'<optgroup label="task set {_HASH[7:15]} · prompt {_HASH[7:15]} · 5 arms">\n'
    assert own + f'<option value="{RUN}:{ARM_A}">' in page
    assert (
        f'<option value="{PAIR}:{ARM_A}">{PAIR}: {ARM_A} (m1)'
        " · 2026-12-08 09:00 UTC · finished</option>\n"
        f'<option value="{PAIR}:{ARM_B}">{PAIR}: {ARM_B} (m2)'
        " · 2026-12-08 09:00 UTC · finished</option>\n</optgroup>\n" in page
    )


def test_with_two_arms_chosen_every_arm_is_offered_and_none_is_marked(other_tasks: Site) -> None:
    # With a pair chosen the page lays that pair out, whether it can be ranked or not. So the
    # form is free again: no arm is held back, and none says how it differs from another.
    page = other_tasks.get(_compare_path(f"{PAIR}:{ARM_A}", f"{OTHER_TASKS}:{ARM_A}")).text

    options = re.findall(r"<option [^>]*>", page)
    assert options
    assert not [option for option in options if "disabled" in option or "—" in option]


def test_a_mistyped_run_on_the_page_lists_the_runs(other_tasks: Site) -> None:
    reply = other_tasks.get(_compare_path(f"{PAIR}:{ARM_A}", "pari:arm-a"))

    assert reply.status == 404
    runs = ", ".join(sorted((RUN, DAY, OTHER_TASKS, PAIR)))
    assert shown(f"unknown run: 'pari'. Runs stored: {runs}") in reply.text


# --- what else two runs bring: a seed, and no arm ---


def _run(
    store: EvalStore,
    run_id: str,
    seed: int,
    arms: dict[str, list[list[Outcome]]],
    config_blob: str = "{}",
) -> None:
    """A finished run with ``seed`` and one arm for each of ``arms``: a task for each of its
    entries, with a trial at each epoch the entry names an outcome for. The tasks are named so
    that they sort in the order they were planned. ``config_blob`` is what the run stored as
    its config."""
    store.create_run(
        run_id=run_id,
        config_hash=_HASH,
        config_blob=config_blob,
        task_set_hash=_HASH,
        prompt_hash=_HASH,
        seed=seed,
        sandbox_backend="docker",
        budget_json="{}",
        assay_version="0.1.0",
    )
    for arm_id, tasks in arms.items():
        store.add_arm(EvalArm(run_id, arm_id, _HASH, "fake", "1.0", None, None, "m", "{}"))
        planned = store.plan_trials(
            run_id,
            [
                (arm_id, f"t{i:02d}", epoch)
                for i, epochs in enumerate(tasks)
                for epoch in range(len(epochs))
            ],
        )
        said = [outcome for epochs in tasks for outcome in epochs]
        for trial, outcome in zip(planned, said, strict=True):
            store.finish_trial(trial.trial_id, outcome, agent_wall_seconds=5.0)
    store.set_run_status(run_id, "finished")


def _numbers(pair: Comparison) -> tuple[object, ...]:
    """A pair's interval and its two p-values: what the seed moves."""
    got = json.loads(render_json(ComparisonSet((pair,))))["comparisons"][0]
    return got["ci"], got["p_raw"], got["p_adjusted"]


def test_a_run_that_has_no_arm_at_all_says_so(tmp_path: Path) -> None:
    with FileCatalog(tmp_path / "cat") as cat:
        store = EvalStore(cat)
        _run(store, NIGHT, seed=11, arms={})
        with pytest.raises(EvalStoreError) as refused:
            compare(store, f"{NIGHT}:sonnet", f"{NIGHT}:opus")

    assert str(refused.value) == f"run '{NIGHT}' has no arm 'sonnet'. Its arms: none"


def test_the_interval_is_taken_with_the_seed_of_the_first_arm_s_run(tmp_path: Path) -> None:
    # Two runs of the same arms over the same tasks whose seeds differ. A pair of two runs is
    # resampled as a pair of the first arm's run is: the seed is that run's, and nothing else's.
    # Each task is run at two epochs, and one task is passed by b at one of them: so a score is
    # not all yes and no, the test is the sign-flip one, and its p-value moves with the seed
    # (under two random seeds it is the same less than one time in a hundred).
    both, neither, split = [_P, _P], [_F, _F], [_P, _F]
    arms = {
        "a": [both] * 14 + [neither] * 9 + [both] * 14,
        "b": [neither] * 14 + [both] * 9 + [both] * 13 + [split],
    }
    with FileCatalog(tmp_path / "cat") as cat:
        store = EvalStore(cat)
        _run(store, NIGHT, seed=1, arms=arms)
        _run(store, RERUN, seed=2, arms=arms)
        config = load_eval_config(_config_of(tmp_path))
        numbers = {
            refs: _numbers(compare(store, *refs, catalog=cat, config=config).comparisons[0])
            for refs in (
                (f"{NIGHT}:a", f"{NIGHT}:b"),
                (f"{NIGHT}:a", f"{RERUN}:b"),
                (f"{RERUN}:a", f"{RERUN}:b"),
                (f"{RERUN}:a", f"{NIGHT}:b"),
            )
        }

    assert numbers[(f"{NIGHT}:a", f"{RERUN}:b")] == numbers[(f"{NIGHT}:a", f"{NIGHT}:b")]
    assert numbers[(f"{RERUN}:a", f"{NIGHT}:b")] == numbers[(f"{RERUN}:a", f"{RERUN}:b")]
    assert numbers[(f"{NIGHT}:a", f"{NIGHT}:b")] != numbers[(f"{RERUN}:a", f"{RERUN}:b")]


# --- an arm written some other way than RUN:ARM ---


def test_an_arm_written_without_its_run_is_named_and_the_arms_there_are_listed(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError) as refused:
        _compare(_seed(tmp_path, _RUNS), f"{NIGHT}:sonnet", "sonnet")

    assert str(refused.value) == f"expected an arm as RUN:ARM, got 'sonnet'. Arms stored: {ARMS}"


def test_an_arm_written_some_other_way_over_an_empty_catalog_is_told_no_arm_is_stored(
    tmp_path: Path,
) -> None:
    with FileCatalog(tmp_path / "cat") as cat, pytest.raises(ValueError) as refused:
        compare(EvalStore(cat), "sonnet", f"{NIGHT}:opus")

    assert str(refused.value) == "expected an arm as RUN:ARM, got 'sonnet'. No arm is stored"


def test_the_command_names_an_arm_written_without_its_run_and_lists_the_arms(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config_of(tmp_path)

    code = cli.main(
        ["eval", "compare", "--config", str(config), "--a", "sonnet", "--b", f"{NIGHT}:opus"]
    )

    assert code == 1
    said = f"expected an arm as RUN:ARM, got 'sonnet'. Arms stored: {ARMS}"
    assert capsys.readouterr().err == f"assay: {said}\n"


def test_an_arm_written_without_its_run_is_refused_before_any_catalog_is_made(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The id is refused before the catalog is opened, as it was before arms of other runs
    # could be compared: where no catalog was written, none is made for a typo.
    cat_dir = tmp_path / "seed" / "cat"
    config = tmp_path / "assay-eval.yaml"
    config.write_text(yaml.safe_dump(_doc(cat_dir)), encoding="utf-8")

    code = cli.main(
        ["eval", "compare", "--config", str(config), "--a", "sonnet", "--b", f"{NIGHT}:opus"]
    )

    assert code == 1
    assert capsys.readouterr().err == (
        "assay: expected an arm as RUN:ARM, got 'sonnet'. No arm is stored\n"
    )
    assert not cat_dir.exists()


def test_an_arm_written_without_its_run_is_named_where_the_catalog_cannot_be_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A catalog that was written and is no catalog: said after the id, and the id's exit code.
    cat_dir = tmp_path / "seed" / "cat"
    cat_dir.mkdir(parents=True)
    (cat_dir / "catalog.sqlite").write_bytes(b"not a database" * 100)
    config = tmp_path / "assay-eval.yaml"
    config.write_text(yaml.safe_dump(_doc(cat_dir)), encoding="utf-8")

    code = cli.main(
        ["eval", "compare", "--config", str(config), "--a", "sonnet", "--b", f"{NIGHT}:opus"]
    )

    assert code == 1
    said = capsys.readouterr().err
    assert said.startswith(
        "assay: expected an arm as RUN:ARM, got 'sonnet'. The catalog cannot be read: "
    )
    assert "is not usable: file is not a database" in said


def test_the_page_names_an_arm_written_without_its_run_and_lists_the_arms(
    other_tasks: Site,
) -> None:
    reply = other_tasks.get(_compare_path(f"{PAIR}:{ARM_A}", ARM_A))

    assert reply.status == 404
    arms = (
        f"{DAY}:{ARM_A}, {RUN}:{ARM_A}, {RUN}:{ARM_B}, {OTHER_TASKS}:{ARM_A}, "
        f"{PAIR}:{ARM_A}, {PAIR}:{ARM_B}"
    )
    assert shown(f"expected an arm as RUN:ARM, got '{ARM_A}'. Arms stored: {arms}") in reply.text


# --- the command: what it says, where, and by whose settings ---


def test_the_command_says_on_stderr_alone_that_it_needs_two_arms(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = ["eval", "compare", "--config", str(_config_of(tmp_path))]

    assert cli.main([*base, "--a", f"{NIGHT}:sonnet"]) == 1

    shown = capsys.readouterr()
    assert shown.out == ""
    assert shown.err == "assay: compare needs two arms or more (--a RUN:ARM --b RUN:ARM)\n"


@pytest.mark.parametrize("as_json", [False, True], ids=["text", "json"])
def test_the_command_prints_what_the_library_renders_and_nothing_else(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], as_json: bool
) -> None:
    config = _config_of(tmp_path)
    refs = (f"{NIGHT}:sonnet", f"{RERUN}:haiku")

    code = cli.main(
        [
            "eval",
            "compare",
            "--config",
            str(config),
            "--a",
            refs[0],
            "--b",
            refs[1],
            *(["--json"] if as_json else []),
        ]
    )

    assert code == 0
    with FileCatalog(tmp_path / "seed" / "cat") as cat:
        result = compare(EvalStore(cat), *refs, catalog=cat, config=load_eval_config(config))
    rendered = render_json(result) if as_json else render_text(result)
    shown = capsys.readouterr()
    # the rendering and one newline at the end of it, were it without one
    assert shown.out == rendered + ("" if rendered.endswith("\n") else "\n")
    assert shown.err == ""


# Two arms whose interval moves with the number of resamples: forty tasks that one passes and
# the other fails, and twenty that neither does.
_MANY = {
    "a": [[Outcome.PASSED]] * 40 + [[Outcome.FAILED_TESTS]] * 20,
    "b": [[Outcome.FAILED_TESTS]] * 60,
}
_PAIR = (f"{NIGHT}:a", f"{NIGHT}:b")


def _command_config(tmp_path: Path, stats: dict[str, int]) -> Path:
    """A config at hand whose stats are ``stats``, for a catalog at ``tmp_path / "seed" /
    "cat"``; the path it is written to."""
    cat_dir = tmp_path / "seed" / "cat"
    path = tmp_path / "assay-eval.yaml"
    path.write_text(yaml.safe_dump({**_doc(cat_dir), "stats": stats}), encoding="utf-8")
    return path


def _interval_printed(config: Path, capsys: pytest.CaptureFixture[str]) -> list[float]:
    """The interval ``assay eval compare --json`` prints for ``_PAIR``, read by ``config``."""
    code = cli.main(
        ["eval", "compare", "--config", str(config), "--a", _PAIR[0], "--b", _PAIR[1], "--json"]
    )

    assert code == 0
    interval = json.loads(capsys.readouterr().out)["comparisons"][0]["ci"]
    assert isinstance(interval, list)
    return [float(one) for one in interval]


def _interval_by_the_library(cat_dir: Path, at_hand: Path | None, *, catalog: bool) -> list[float]:
    """The interval the library takes for ``_PAIR``: with the catalog open or without it, and
    with the config at hand or with none."""
    with FileCatalog(cat_dir) as cat:
        config = load_eval_config(at_hand) if at_hand is not None else None
        result = compare(EvalStore(cat), *_PAIR, catalog=cat if catalog else None, config=config)
    interval = result.comparisons[0].ci
    assert interval is not None
    return list(interval)


def test_the_command_reads_a_run_by_the_settings_the_run_stored(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The config the run stored says 50 resamples; the one at hand says 70. The run's own are
    # what it was held to, so the interval is the one 50 gives: read from the catalog, where
    # the run stored them.
    stored = json.dumps({"stats": {"bootstrap": 50, "permutations": 50}}).encode()
    config = _command_config(tmp_path, {"bootstrap": 70, "permutations": 70})
    cat_dir = tmp_path / "seed" / "cat"
    with FileCatalog(cat_dir) as cat:
        _run(EvalStore(cat), NIGHT, seed=11, arms=_MANY, config_blob=cat.put_blob(stored))

    printed = _interval_printed(config, capsys)

    assert printed == _interval_by_the_library(cat_dir, config, catalog=True)
    assert printed != _interval_by_the_library(cat_dir, config, catalog=False)


def test_a_run_that_stored_no_settings_is_read_by_the_config_at_hand(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Nothing usable is stored: the config at hand stands in, with its 50 resamples and not
    # the default's 10,000.
    config = _command_config(tmp_path, {"bootstrap": 50, "permutations": 50})
    cat_dir = tmp_path / "seed" / "cat"
    with FileCatalog(cat_dir) as cat:
        _run(EvalStore(cat), NIGHT, seed=11, arms=_MANY)

    printed = _interval_printed(config, capsys)

    assert printed == _interval_by_the_library(cat_dir, config, catalog=True)
    assert printed != _interval_by_the_library(cat_dir, None, catalog=True)
