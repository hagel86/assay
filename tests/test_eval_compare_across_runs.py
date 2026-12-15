"""Arms of two different runs, compared: when they are compared, when they are not and what
says so, in the comparison, on the command's line and on the compare page; and what a
mistyped id is told."""

from __future__ import annotations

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
from test_web_eval_pages import (
    paired as paired,
)
from test_web_eval_pages import (
    site as site,
)

from assay import cli
from assay.catalog.store import FileCatalog
from assay.eval.compare import compare
from assay.eval.config import load_eval_config
from assay.eval.store import EvalStore, EvalStoreError
from assay.types import Outcome

# The fixtures are pytest's to find in this module's globals; named here so that is seen.
_FIXTURES = (paired,)

NIGHT = "night"  # the original run, two arms
RERUN = "rerun"  # a rerun of one arm
OTHER_TASKS = "other-tasks-2026-12-08"
TASKS = "task-set hashes differ"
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


def test_the_form_groups_the_arms_under_their_runs(other_tasks: Site) -> None:
    page = other_tasks.get("/eval/compare").text

    groups = dict(re.findall(r'<optgroup label="([^"]+)">\n((?:<option .*\n)+)</optgroup>', page))
    assert list(groups) == [OTHER_TASKS, RUN, DAY, PAIR]
    assert groups[OTHER_TASKS] == (
        f'<option value="{OTHER_TASKS}:{ARM_A}">{OTHER_TASKS}: {ARM_A} (m1)</option>\n'
    )
    assert groups[PAIR] == (
        f'<option value="{PAIR}:{ARM_A}">{PAIR}: {ARM_A} (m1)</option>\n'
        f'<option value="{PAIR}:{ARM_B}">{PAIR}: {ARM_B} (m2)</option>\n'
    )


def test_with_one_arm_chosen_the_arms_that_can_pair_with_it_are_offered_and_the_others_say_why(
    other_tasks: Site,
) -> None:
    page = other_tasks.get(_compare_path(f"{PAIR}:{ARM_A}")).text

    # the same run: nothing to say
    assert f'<option value="{PAIR}:{ARM_B}">{PAIR}: {ARM_B} (m2)</option>\n' in page
    assert f'<option value="{PAIR}:{ARM_A}" selected>{PAIR}: {ARM_A} (m1)</option>\n' in page
    # another run over the same tasks and prompt: offered
    assert (
        f'<option value="{RUN}:{ARM_A}">{RUN}: {ARM_A} (m1) — the same tasks and prompt</option>\n'
        in (page)
    )
    # another run over other tasks: not offered, and it says why
    assert (
        f'<option value="{OTHER_TASKS}:{ARM_A}" disabled>{OTHER_TASKS}: {ARM_A} (m1)'
        " — another task set</option>\n"
    ) in page


def test_a_pair_that_cannot_be_compared_says_on_the_page_which_field_differs_and_how(
    other_tasks: Site,
) -> None:
    page = other_tasks.get(_compare_path(f"{PAIR}:{ARM_A}", f"{OTHER_TASKS}:{ARM_A}"))

    assert page.status == 200
    (row,) = _cells(page.text, "<h2>Pairs</h2>")
    assert row[2] == f"unmatched ({TASKS}: {_HASH} in {PAIR}, {_OTHER_HASH} in {OTHER_TASKS})"


def test_a_mistyped_run_on_the_page_lists_the_runs(other_tasks: Site) -> None:
    reply = other_tasks.get(_compare_path(f"{PAIR}:{ARM_A}", "pari:arm-a"))

    assert reply.status == 404
    runs = ", ".join(sorted((RUN, DAY, OTHER_TASKS, PAIR)))
    assert shown(f"unknown run: 'pari'. Runs stored: {runs}") in reply.text
