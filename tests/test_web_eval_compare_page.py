"""The compare page of the eval pages (`/eval/compare`): the arms its form offers, what it
refuses, and where the numbers it holds come from."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from test_catalog_store import FakeClock
from test_edit_statement import NOW, TASK_ID
from test_web_app import OTHER, Site, shown
from test_web_eval_pages import (
    ARM_A,
    ARM_B,
    CATALOG,
    PAIR,
    THREE,
    _after,
    _block,
    _compare_path,
    _interval,
    make_run,
    make_trial,
    paired,
    reported,
    site,
    trial_path,
)

from assay.catalog.store import FileCatalog
from assay.eval.config import load_eval_config
from assay.eval.store import EvalStore
from assay.types import Outcome

# The fixtures are pytest's to find in this module's globals; named here so that is seen.
_FIXTURES = (paired, site)

STORED = "resampled-2026-12-05"  # two arms over three tasks, its stored config resamples once
UNUSABLE = "unread-2026-12-04"  # the same three tasks, its stored config is no mapping
TASK_THREE = "github:acme/gone:9"  # a task no record in the catalog holds
SPLIT = "split-2026-12-08"  # two arms that share no task both have a valid trial for


@pytest.fixture
def stored(paired: Site, tmp_path: Path) -> Site:
    """``paired``, with two more finished runs over the same three tasks: arm-a passes the
    first of them, arm-b the other two. ``STORED`` stored a config whose stats hold one
    bootstrap resample, ``UNUSABLE`` one that is no mapping at all."""
    at_hand = load_eval_config(tmp_path / "assay-eval.yaml")
    resampled = replace(at_hand, stats=replace(at_hand.stats, bootstrap=1))
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW)) as catalog:
        store = EvalStore(catalog)
        for run_id, config in ((STORED, resampled), (UNUSABLE, at_hand)):
            make_run(store, catalog, config, run_id, (ARM_A, ARM_B), status="finished")
            for arm, first, rest in (
                (ARM_A, Outcome.PASSED, Outcome.FAILED_TESTS),
                (ARM_B, Outcome.FAILED_TESTS, Outcome.PASSED),
            ):
                make_trial(store, run_id, arm, TASK_THREE, first)
                make_trial(store, run_id, arm, TASK_ID, rest)
                make_trial(store, run_id, arm, OTHER, rest)
        nothing = catalog.put_blob(b"[]")
        with catalog.transaction() as conn:
            conn.execute(
                "UPDATE eval_runs SET config_blob = ? WHERE run_id = ?", (nothing, UNUSABLE)
            )
    return paired


# --- the form, and the page without arms ---------------------------------------------------------


def test_the_form_offers_each_arm_of_every_run_under_its_run_with_its_model(paired: Site) -> None:
    page = paired.get("/eval/compare")

    assert page.status == 200
    assert (
        '<select name="arm" multiple size="8">\n'
        '<optgroup label="night-2026-12-09">\n'
        '<option value="night-2026-12-09:arm-a">night-2026-12-09: arm-a (m1)</option>\n'
        '<option value="night-2026-12-09:arm-b">night-2026-12-09: arm-b (m2)</option>\n'
        "</optgroup>\n"
        '<optgroup label="day-2026-12-08">\n'
        '<option value="day-2026-12-08:arm-a">day-2026-12-08: arm-a (m1)</option>\n'
        "</optgroup>\n"
        '<optgroup label="pair-2026-12-07">\n'
        '<option value="pair-2026-12-07:arm-a">pair-2026-12-07: arm-a (m1)</option>\n'
        '<option value="pair-2026-12-07:arm-b">pair-2026-12-07: arm-b (m2)</option>\n'
        "</optgroup>\n"
        "\n</select>"
    ) in page.text


def test_the_page_without_arms_holds_its_title_and_nothing_but_the_form(paired: Site) -> None:
    page = paired.get("/eval/compare")

    assert page.status == 200
    assert "<title>assay review – Compare arms</title>" in page.text
    assert "<h1>Compare arms</h1>" in page.text
    assert page.text.endswith("</form>\n\n</main>\n</body>\n</html>\n")
    assert '<p class="note">' not in page.text
    assert 'id="compare-json"' not in page.text


# --- how many arms a comparison asks for ---------------------------------------------------------


def test_two_chosen_arms_are_compared_and_no_note_about_how_many_is_shown(
    paired: Site, tmp_path: Path
) -> None:
    chosen = [f"{PAIR}:{ARM_A}", f"{PAIR}:{ARM_B}"]
    page = paired.get(_compare_path(*chosen))

    assert page.status == 200
    assert "Compare needs two arms or more" not in page.text
    assert '<p class="note">' not in page.text
    printed = reported(tmp_path / "assay-eval.yaml", "compare", *chosen)
    assert _block(page.text, "compare-json") == printed


def test_one_chosen_arm_is_met_with_the_needs_two_note_in_its_own_paragraph(
    paired: Site,
) -> None:
    page = paired.get(_compare_path(f"{PAIR}:{ARM_A}"))

    assert page.status == 200
    assert '<p class="note">Compare needs two arms or more.</p>' in page.text
    assert 'id="compare-json"' not in page.text


# --- what is refused, and under which title ------------------------------------------------------


def test_a_comparison_naming_a_run_that_is_none_is_refused_under_the_page_s_title(
    paired: Site,
) -> None:
    reply = paired.get(_compare_path(f"{PAIR}:{ARM_A}", "no-such-run:arm-a"))

    assert reply.status == 404
    assert "<h1>Not found</h1>" in reply.text
    assert shown("unknown run: 'no-such-run'") in reply.text


def test_an_arm_written_without_its_run_is_refused_under_the_page_s_title(paired: Site) -> None:
    reply = paired.get(_compare_path(f"{PAIR}:{ARM_A}", ARM_A))

    assert reply.status == 404
    assert "<h1>Not found</h1>" in reply.text
    assert shown(f"expected an arm as RUN:ARM, got '{ARM_A}'") in reply.text


# --- the pairs, one to a line --------------------------------------------------------------------


def test_three_chosen_arms_lay_their_pairs_out_one_to_a_line(paired: Site) -> None:
    page = paired.get(_compare_path(*THREE))
    table = _after(page.text, "<h2>Pairs</h2>")
    tbody = table[table.index("<tbody>") + len("<tbody>\n") : table.index("</tbody>")]
    rows = re.findall(r"<tr>.*?</tr>\n", tbody)

    assert page.status == 200
    assert len(rows) == 3, rows
    # the template's own newline follows the last row; nothing else sits between the rows
    assert "".join(rows) == tbody[:-1], (tbody,)


# --- where the numbers come from -----------------------------------------------------------------


def test_the_numbers_come_from_the_config_the_first_chosen_run_stored(
    stored: Site, tmp_path: Path
) -> None:
    chosen = [f"{STORED}:{ARM_A}", f"{STORED}:{ARM_B}"]
    page = stored.get(_compare_path(*chosen))

    assert page.status == 200
    printed = reported(tmp_path / "assay-eval.yaml", "compare", *chosen)
    assert _block(page.text, "compare-json") == printed
    (pair,) = json.loads(printed)["comparisons"]
    assert _interval(pair["ci"]) == "[100.0%, 100.0%]", pair["ci"]


def test_the_numbers_fall_back_to_the_config_at_hand_when_a_run_stored_none_readable(
    stored: Site, tmp_path: Path
) -> None:
    chosen = [f"{UNUSABLE}:{ARM_A}", f"{UNUSABLE}:{ARM_B}"]
    page = stored.get(_compare_path(*chosen))

    assert page.status == 200
    printed = reported(tmp_path / "assay-eval.yaml", "compare", *chosen)
    assert _block(page.text, "compare-json") == printed
    (pair,) = json.loads(printed)["comparisons"]
    assert _interval(pair["ci"]) == "[-85.0%, 100.0%]", pair["ci"]


# --- a trial's facts, as its page holds them -----------------------------------------------------


def test_two_arms_with_no_task_valid_in_both_are_said_and_laid_out_in_no_table(
    paired: Site, tmp_path: Path
) -> None:
    # The comparison refuses the pair, and the page says what it said under its form.
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=1))) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, config, SPLIT, (ARM_A, ARM_B), status="finished")
        make_trial(store, SPLIT, ARM_A, TASK_ID, Outcome.PASSED)
        make_trial(store, SPLIT, ARM_A, OTHER, Outcome.INFRA_ERROR)
        make_trial(store, SPLIT, ARM_B, TASK_ID, Outcome.INFRA_ERROR)
        make_trial(store, SPLIT, ARM_B, OTHER, Outcome.PASSED)

    page = paired.get(_compare_path(f"{SPLIT}:{ARM_A}", f"{SPLIT}:{ARM_B}"))

    assert page.status == 200
    assert (
        shown(
            f"{SPLIT}:{ARM_A} and {SPLIT}:{ARM_B} have no task valid in both"
            f" (dropped from a: {OTHER}; from b: {TASK_ID})."
        )
        in page.text
    )
    assert 'id="compare-json"' not in page.text


def test_a_trial_s_facts_follow_its_outcome_one_under_another(paired: Site) -> None:
    page = paired.get(trial_path()).text
    listed = page[page.index("<dl>") + len("<dl>\n") : page.index("</dl>")]

    assert listed == (
        '<dt>Run</dt><dd><a href="/eval/run/night-2026-12-09">night-2026-12-09</a></dd>\n'
        "<dt>Arm</dt><dd>arm-a</dd>\n"
        f'<dt>Task</dt><dd><a href="/item/github%3Aacme%2Fpayments-core%3A1">{TASK_ID}</a></dd>\n'
        "<dt>Epoch</dt><dd>0</dd>\n"
        "<dt>Status</dt><dd>done</dd>\n"
        "<dt>Outcome</dt><dd>passed</dd>\n"
        "<dt>F2P</dt><dd>2 / 2</dd>\n"
        "<dt>P2P</dt><dd>7 / 7</dd>\n"
        "<dt>Wall</dt><dd>5.0 s</dd>\n"
        "<dt>Tokens</dt><dd>1500 (1200 in, 300 out)</dd>\n"
        "<dt>Egress denied</dt><dd>0</dd>\n"
    )
