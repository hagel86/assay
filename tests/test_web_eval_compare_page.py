"""The compare page of the eval pages (`/eval/compare`): the arms its form offers, what it
refuses, and where the numbers it holds come from."""

from __future__ import annotations

import html
import json
import re
import xml.etree.ElementTree as ET
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest
import yaml
from test_catalog_store import FakeClock
from test_edit_statement import NOW, TASK_ID
from test_eval_metrics import KEPT_FAILED_ONLY, KEPT_NONE, _events, _kept
from test_web_app import OTHER, TOKEN, TOKEN_ENV, Site, build, served, shown
from test_web_charts import attr, by_id, tagged, text_of
from test_web_eval_pages import (
    ARM_A,
    ARM_B,
    CATALOG,
    DAY,
    PAIR,
    RUN,
    THREE,
    _after,
    _block,
    _cells,
    _compare_path,
    _interval,
    _pct,
    _terms,
    _text,
    make_run,
    make_trial,
    paired,
    reported,
    review_app,
    site,
    trial_path,
    write_eval_config,
)
from test_web_eval_run_pages import rows_of, svgs

from assay.catalog.store import FileCatalog
from assay.eval.config import load_eval_config
from assay.eval.replay import TRANSCRIPT
from assay.eval.store import EvalStore
from assay.types import Outcome
from assay.web import charts

# The fixtures are pytest's to find in this module's globals; named here so that is seen.
_FIXTURES = (paired, site)

STORED = "resampled-2026-12-05"  # two arms over three tasks, its stored config resamples once
UNUSABLE = "unread-2026-12-04"  # the same three tasks, its stored config is no mapping
TASK_THREE = "github:acme/gone:9"  # a task no record in the catalog holds
TWICE = "twice-2026-12-09"  # two arms over two tasks, each flipped the same way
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
        '<optgroup label="task set aaaaaaaa · prompt aaaaaaaa · 5 arms">\n'
        '<option value="night-2026-12-09:arm-a">night-2026-12-09: arm-a (m1)'
        " · 2026-12-10 21:00 UTC · running · 1 infra error</option>\n"
        '<option value="night-2026-12-09:arm-b">night-2026-12-09: arm-b (m2)'
        " · 2026-12-10 21:00 UTC · running · 1 grader error</option>\n"
        '<option value="day-2026-12-08:arm-a">day-2026-12-08: arm-a (m1)'
        " · 2026-12-10 09:00 UTC · finished</option>\n"
        '<option value="pair-2026-12-07:arm-a">pair-2026-12-07: arm-a (m1)'
        " · 2026-12-08 09:00 UTC · finished</option>\n"
        '<option value="pair-2026-12-07:arm-b">pair-2026-12-07: arm-b (m2)'
        " · 2026-12-08 09:00 UTC · finished</option>\n"
        "</optgroup>\n"
        "\n</select>"
    ) in page.text


def test_the_picker_groups_the_arms_by_cohort_and_names_each_cohort(unlike: Site) -> None:
    """One group for each cohort — the runs of one task set and one prompt template — in the
    order of the cohort's newest run, and under its label every arm of every run of the
    cohort, the newest run's first. The label names the cohort by the first eight hex digits
    of its task set's hash and of its prompt's, and counts the arms."""
    page = unlike.get("/eval/compare").text

    groups = dict(re.findall(r'<optgroup label="([^"]+)">\n((?:<option .*\n)+)</optgroup>', page))
    assert list(groups) == [
        "task set bbbbbbbb · prompt aaaaaaaa · 1 arm",
        "task set aaaaaaaa · prompt aaaaaaaa · 5 arms",
    ]
    assert re.findall(r"<option value=\"([^\"]*)\"", page) == [
        f"{UNALIKE}:{ARM_A}",
        f"{RUN}:{ARM_A}",
        f"{RUN}:{ARM_B}",
        f"day-2026-12-08:{ARM_A}",
        f"{PAIR}:{ARM_A}",
        f"{PAIR}:{ARM_B}",
    ]


def test_the_page_without_arms_holds_its_title_and_nothing_but_the_form(paired: Site) -> None:
    page = paired.get("/eval/compare")

    assert page.status == 200
    assert "<title>assay review – Compare arms</title>" in page.text
    assert "<h1>Compare arms</h1>" in page.text
    assert page.text.endswith(
        "</form>\n"
        '<p class="note">Compare needs two arms or more.</p>\n\n</main>\n</body>\n</html>\n'
    )
    assert re.findall(r'<p class="note">(.*?)</p>', page.text) == [
        "Compare needs two arms or more."
    ]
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
        "<dt>Tool calls</dt><dd>0</dd>\n"
    )


# --- the task-level diff of the chosen pair -------------------------------------------------------

UNALIKE = "unlike-2026-12-03"  # a run over another task set, whose arm joins no other's
OTHER_TASKS = "sha256:" + "b" * 64  # the hash of a task set no other run of the site has


@pytest.fixture
def unlike(paired: Site, tmp_path: Path) -> Site:
    """``paired``, with a run whose task set hash is another's, so its arm pairs with none."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=3))) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, config, UNALIKE, (ARM_A,), status="finished", task_set=OTHER_TASKS)
        make_trial(store, UNALIKE, ARM_A, TASK_ID, Outcome.PASSED)
    return paired


def task_diff(page: str) -> str:
    """The task diff of a compare page: from its heading to the next one."""
    return _after(page, "<h2>Task diff</h2>").split("\n<h2>", 1)[0]


def caption_of(page: str) -> str:
    """What the task diff table's caption says, as a browser reads it."""
    found = re.findall(r'<caption id="task-diff-caption">(.*?)</caption>', page, re.S)
    assert len(found) == 1, "the page names its task diff table exactly once"
    return _text(found[0])


def groups_of(markup: str) -> list[list[list[str]]]:
    """Each `<tbody>` of the table in ``markup`` as its rows, each row the text of its cells."""
    bodies = re.findall(r"<tbody>\n(.*?)</tbody>\n", markup, re.S)
    return [
        [
            [_text(cell) for cell in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", row, re.S)]
            for row in re.findall(r"<tr>.*?</tr>\n", body)
        ]
        for body in bodies
    ]


def with_pair(*arms: str, **pair: str) -> str:
    """The compare page of ``arms`` with the pair of the task diff named in the query."""
    return _compare_path(*arms) + "&" + urlencode(pair)


_FIRST, _SECOND, _THIRD = THREE


@pytest.mark.parametrize(
    ("asked", "caption"),
    [
        ([], f"Task diff: {_FIRST} against {_SECOND}"),
        ([("a", _THIRD), ("b", _FIRST)], f"Task diff: {_THIRD} against {_FIRST}"),
        ([("a", _THIRD)], f"Task diff: {_THIRD} against {_FIRST}"),
        ([("b", _THIRD)], f"Task diff: {_FIRST} against {_THIRD}"),
        ([("a", _FIRST)], f"Task diff: {_FIRST} against {_SECOND}"),
        ([("b", _FIRST)], f"Task diff: {_SECOND} against {_FIRST}"),
        ([("a", _THIRD), ("a", _FIRST)], f"Task diff: {_THIRD} against {_FIRST}"),
        ([("b", _THIRD), ("b", _FIRST)], f"Task diff: {_FIRST} against {_THIRD}"),
    ],
)
def test_a_and_b_select_the_pair_and_default_to_the_first_two_arms(
    paired: Site, asked: list[tuple[str, str]], caption: str
) -> None:
    """The pair is the first two arms chosen, in the order chosen; ``a`` and ``b`` name another
    pair, by the first value of each where one is written twice; and where they name one of
    it, the other is the first arm chosen that is not it — the second where the first was
    named."""
    page = paired.get(_compare_path(*THREE) + "&" + urlencode(asked))

    assert page.status == 200
    assert caption_of(page.text) == caption


def test_compare_page_task_diff_table_names_both_arms_in_its_caption(paired: Site) -> None:
    a, b = f"{PAIR}:{ARM_A}", f"{PAIR}:{ARM_B}"
    page = paired.get(_compare_path(a, b)).text

    assert (
        '<div class="table-wrap" tabindex="0" role="region" aria-labelledby="task-diff-caption">'
        '\n<table class="task-diff">\n<caption id="task-diff-caption">'
        f"Task diff: {a} against {b}</caption>"
    ) in task_diff(page)
    assert (
        f'<thead><tr><th scope="col">Task</th><th scope="col">{a}</th>'
        f'<th scope="col">{b}</th></tr></thead>'
    ) in task_diff(page)


def test_compare_page_task_diff_opens_each_group_with_a_rowgroup_header_naming_it_and_its_count(
    paired: Site,
) -> None:
    """Six groups in their order, each opened by a header that names it and counts its tasks:
    arm-a of PAIR passes TASK_ID where arm-b fails it, and both fail OTHER."""
    a, b = f"{PAIR}:{ARM_A}", f"{PAIR}:{ARM_B}"
    page = paired.get(_compare_path(a, b)).text

    assert groups_of(task_diff(page)) == [
        [[f"{b} scores higher (0)"]],
        [[f"{a} scores higher (1)"], [TASK_ID, "1/1", "0/1"]],
        [["both 1.0 (0)"]],
        [["both 0.0 (1)"], [OTHER, "0/1", "0/1"]],
        [["same score, between 0 and 1 (0)"]],
        [["dropped on one side (0)"]],
    ]
    assert task_diff(page).count('<th scope="rowgroup" colspan="3">') == 6


def test_the_task_diff_table_holds_nothing_but_its_groups_and_their_rows(
    paired: Site, tmp_path: Path
) -> None:
    """Between the table's groups, and between a group's rows, no text stands: each follows
    the one before it on a line of its own."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    tasks = [f"github:acme/gone:{n}" for n in (1, 2)]
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=2))) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, config, TWICE, (ARM_A, ARM_B), status="finished")
        for task in tasks:
            make_trial(store, TWICE, ARM_A, task, Outcome.PASSED)
            make_trial(store, TWICE, ARM_B, task, Outcome.FAILED_TESTS)
    page = paired.get(_compare_path(f"{TWICE}:{ARM_A}", f"{TWICE}:{ARM_B}")).text

    assert groups_of(task_diff(page))[1] == [
        [f"{TWICE}:{ARM_A} scores higher (2)"],
        [tasks[0], "1/1", "0/1"],
        [tasks[1], "1/1", "0/1"],
    ]
    (table,) = re.findall(r'<table class="task-diff">.*?</table>', task_diff(page), re.S)
    words = r"<(?:t[hd][^>]*|caption[^>]*)>.*?</(?:t[hd]|caption)>"  # a cell, the caption
    bare = re.sub(words, "", table, flags=re.S)
    assert re.sub(r"<[^>]+>", "", bare).strip("\n") == ""


@pytest.fixture
def split(paired: Site, tmp_path: Path) -> Site:
    """``paired``, with two arms that share no task both have a valid trial for."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=1))) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, config, SPLIT, (ARM_A, ARM_B), status="finished")
        make_trial(store, SPLIT, ARM_A, TASK_ID, Outcome.PASSED)
        make_trial(store, SPLIT, ARM_A, OTHER, Outcome.INFRA_ERROR)
        make_trial(store, SPLIT, ARM_B, TASK_ID, Outcome.INFRA_ERROR)
        make_trial(store, SPLIT, ARM_B, OTHER, Outcome.PASSED)
    return paired


def test_a_side_with_no_valid_trial_of_a_task_is_not_measured_on_it(split: Site) -> None:
    """Where one arm has no valid trial of a task the other made valid, the task is dropped from
    that side, which the table says by measuring nothing on it."""
    page = split.get(_compare_path(f"{SPLIT}:{ARM_A}", f"{SPLIT}:{ARM_B}")).text

    assert groups_of(task_diff(page)) == [
        [[f"{SPLIT}:{ARM_B} scores higher (0)"]],
        [[f"{SPLIT}:{ARM_A} scores higher (0)"]],
        [["both 1.0 (0)"]],
        [["both 0.0 (0)"]],
        [["same score, between 0 and 1 (0)"]],
        [
            ["dropped on one side (2)"],
            [TASK_ID, "1/1", "not measured"],
            [OTHER, "not measured", "1/1"],
        ],
    ]


def test_an_arm_chosen_twice_names_no_pair_and_is_refused(paired: Site) -> None:
    """One arm named twice among the arms chosen is no pair: the page says so in the words the
    task diff refuses a pair of one arm, and not with an empty name nobody wrote."""
    reply = paired.get(_compare_path(f"{PAIR}:{ARM_A}", f"{PAIR}:{ARM_A}"))

    assert reply.status == 404
    assert shown(f"a pair is two arms, got {PAIR}:{ARM_A} twice") in reply.text


def test_an_arm_chosen_twice_among_others_is_refused_and_nothing_is_laid_out(
    paired: Site,
) -> None:
    """An arm named twice among three chosen is no three arms: it would stand twice in the
    table of arms and twice on the chart. The page refuses it as it refuses a pair of one arm,
    before any comparison is made."""
    a, b, _ = THREE
    reply = paired.get(_compare_path(a, b, a))

    assert reply.status == 404
    assert "<title>assay review – Not found</title>" in reply.text
    assert shown(f"a pair is two arms, got {a} twice") in reply.text
    assert "<h2>Pass rate</h2>" not in reply.text
    assert 'id="compare-json"' not in reply.text


def test_compare_page_task_diff_links_every_task_to_a_trial(paired: Site) -> None:
    """A task is a link to the trial of it the first arm ran, and each link opens that trial."""
    page = paired.get(_compare_path(f"{PAIR}:{ARM_A}", f"{PAIR}:{ARM_B}")).text
    links = re.findall(r'<th scope="row"><a href="([^"]+)">(.*?)</a></th>', task_diff(page))

    assert [(html.unescape(href), _text(name)) for href, name in links] == [
        (trial_path(PAIR, ARM_A, TASK_ID), TASK_ID),
        (trial_path(PAIR, ARM_A, OTHER), OTHER),
    ]
    for href, _ in links:
        reply = paired.get(html.unescape(href))
        assert reply.status == 200
        assert f'<dt>Run</dt><dd><a href="/eval/run/{PAIR}">{PAIR}</a></dd>' in reply.text


def test_task_diff_links_quote_their_identifiers(paired: Site, tmp_path: Path) -> None:
    """A run, an arm and a task whose names hold what a path or a query reads specially each
    reach the trial page as what they are."""
    run, arm, task = "quirk&y#run?\"x/1'<z>", "arm&b#c?\"/d'<e>", "github:acme/a&b#c?\"/x'<y>:1"
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=3))) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, config, run, (arm,), status="finished")
        make_trial(store, run, arm, task, Outcome.PASSED)
        make_run(store, catalog, config, f"{run}-twin", (arm,), status="finished")
        make_trial(store, f"{run}-twin", arm, task, Outcome.FAILED_TESTS)

    a, b = f"{run}:{arm}", f"{run}-twin:{arm}"
    page = paired.get(_compare_path(a, b)).text
    (href,) = re.findall(r'<th scope="row"><a href="([^"]+)">', task_diff(page))

    assert html.unescape(href) == trial_path(run, arm, task)
    assert f'<caption id="task-diff-caption">{shown(f"Task diff: {a} against {b}")}</caption>' in (
        task_diff(page)
    )
    assert (f'<th scope="col">{shown(a)}</th><th scope="col">{shown(b)}</th>') in task_diff(page)
    # the name of a row and the name of its group are written through the pen, as the links are
    assert f'<th scope="row"><a href="{href}">{shown(task)}</a></th>' in task_diff(page)
    assert f'<th scope="rowgroup" colspan="3">{shown(a)} scores higher (1)</th>' in task_diff(page)
    for raw in (run, arm, task):
        assert raw not in task_diff(page)
    reply = paired.get(html.unescape(href))
    assert reply.status == 200
    assert f"<dt>Arm</dt><dd>{shown(arm)}</dd>" in reply.text


def test_task_diff_is_not_shown_for_an_unmatched_pair(unlike: Site) -> None:
    page = unlike.get(_compare_path(f"{PAIR}:{ARM_A}", f"{UNALIKE}:{ARM_A}"))

    assert page.status == 200
    assert "<td>unmatched" in page.text
    assert "<h2>Task diff</h2>" not in page.text
    assert "task-diff" not in page.text
    # and where the table would stand only the sentence that says why nothing is charted
    assert (
        '</table>\n</div>\n<p class="flag">These arms use different tasks or prompts, so they are '
        "not charted together.</p>\n<h2>Time</h2>"
    ) in page.text


@pytest.mark.parametrize(
    ("pair", "said"),
    [
        (
            {"a": f"{PAIR}:{ARM_A}", "b": f"{PAIR}:{ARM_A}"},
            f"a pair is two arms, got {PAIR}:{ARM_A} twice",
        ),
        ({"a": f"{RUN}:{ARM_A}"}, f"{RUN}:{ARM_A} is not among the arms chosen."),
        ({"b": f"{RUN}:{ARM_A}"}, f"{RUN}:{ARM_A} is not among the arms chosen."),
        ({"b": ARM_B}, f"expected an arm as RUN:ARM, got '{ARM_B}'"),
    ],
)
def test_a_pair_that_is_not_two_of_the_arms_chosen_is_refused(
    paired: Site, pair: dict[str, str], said: str
) -> None:
    reply = paired.get(with_pair(f"{PAIR}:{ARM_A}", f"{PAIR}:{ARM_B}", **pair))

    assert reply.status == 404
    assert "<h1>Not found</h1>" in reply.text
    assert shown(said) in reply.text


# --- cohorts: what is charted together ------------------------------------------------------------


def pairs_head(page: str) -> list[str]:
    """The names of the pairs table's columns, as a browser reads them."""
    table = _after(page, "<h2>Pairs</h2>")
    head = table[: table.index("</thead>")]
    return [_text(one) for one in re.findall(r"<th[^>]*>(.*?)</th>", head, re.S)]


def test_the_pairs_table_says_how_many_tasks_each_side_dropped(charted: Site) -> None:
    """The pairs table ends with a column "Dropped a/b": for each pair, how many of the tasks
    it had in sight each side dropped, the first arm's count and then the second's."""
    page = charted.get(_compare_path(f"{DROPS}:{ARM_A}", f"{DROPS}:{ARM_B}")).text

    assert pairs_head(page)[-2:] == ["Status", "Dropped a/b"]
    (row,) = _cells(page, "<h2>Pairs</h2>")
    assert len(row) == 11 and row[-1] == "1 / 0"


def test_picker_says_adding_arms_changes_adjusted_p_values(paired: Site) -> None:
    """The picker says what choosing more arms does to the p-values; it is said inside the
    form, and on a page with nothing chosen too."""
    page = paired.get("/eval/compare").text
    form = page[page.index("<form") : page.index("</form>")]

    assert '<p class="hint">Adding arms changes adjusted p-values.</p>\n' in form
    assert page.count("adjusted p-values") == 1


def test_pairwise_p_is_labelled_holm_adjusted_with_more_than_two_arms_and_raw_with_two(
    paired: Site,
) -> None:
    two = paired.get(_compare_path(f"{PAIR}:{ARM_A}", f"{PAIR}:{ARM_B}")).text
    three = paired.get(_compare_path(*THREE)).text

    assert "p (raw)" in pairs_head(two)
    assert "p (Holm-adjusted, 3 pairs)" in pairs_head(three)
    assert not any(one.endswith("adjusted)") for one in pairs_head(two) + pairs_head(three))


# --- the cohort of the arms charted ---------------------------------------------------------------

COHORT = "cohort-2026-12-05"  # two arms over two tasks, its hashes unlike any other run's
CAPPED = "capped-2026-12-06"  # a run of one arm over the same tasks, its budget setting a cap
SHELL = "openshell-2026-12-06"  # the same, on another sandbox backend


def cap_note(run: str) -> str:
    """What a page says of a capped ``run`` that recorded no rule."""
    return f"The token-cap rule is not recorded (made before PR #271) for {run}."


@pytest.fixture
def differing(paired: Site, tmp_path: Path) -> Site:
    """``paired``, with two more runs of one arm over the same tasks: ``CAPPED`` stored a
    budget with a per-trial token cap and another assay version, ``SHELL`` ran on OpenShell."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=2))) as catalog:
        store = EvalStore(catalog)
        make_run(
            store,
            catalog,
            config,
            CAPPED,
            (ARM_A,),
            status="finished",
            budget_json='{"max_tokens_per_trial": 500}',
        )
        make_trial(store, CAPPED, ARM_A, TASK_ID, Outcome.PASSED)
        make_run(store, catalog, config, SHELL, (ARM_A,), status="finished", backend="openshell")
        make_trial(store, SHELL, ARM_A, TASK_ID, Outcome.FAILED_TESTS)
        with catalog.transaction() as conn:
            conn.execute(
                "UPDATE eval_runs SET assay_version = ? WHERE run_id = ?", ("0.2.0", CAPPED)
            )
    return paired


def cohort_terms(page: str) -> list[list[str]]:
    """The cohort header's terms, as a browser reads them."""
    return _terms(_after(page, "<h2>Cohort</h2>"))


def warnings_of(page: str) -> list[str]:
    """What the cohort header warns, each warning as a browser reads it; nothing where it
    warns nothing."""
    found = re.findall(
        r'<ul class="warnings">\n(.*?)</ul>\n', _after(page, "<h2>Cohort</h2>"), re.S
    )
    assert len(found) <= 1, "the cohort header warns in one list"
    return [_text(one) for one in re.findall(r"<li>(.*?)</li>", found[0], re.S)] if found else []


def test_cohort_header_shows_task_set_prompt_and_n_tasks(paired: Site, tmp_path: Path) -> None:
    """The header names the cohort charted: its task set and prompt by the first eight
    characters of each hash, and the tasks planned among its arms."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=2))) as catalog:
        store = EvalStore(catalog)
        make_run(
            store,
            catalog,
            config,
            COHORT,
            (ARM_A, ARM_B),
            status="finished",
            task_set="sha256:" + "0123456789abcdef" * 4,
            prompt="sha256:" + "fedcba9876543210" * 4,
        )
        make_trial(store, COHORT, ARM_A, TASK_ID, Outcome.PASSED)
        make_trial(store, COHORT, ARM_A, OTHER, Outcome.PASSED)
        make_trial(store, COHORT, ARM_B, TASK_ID, Outcome.PASSED)
    page = paired.get(_compare_path(f"{COHORT}:{ARM_A}", f"{COHORT}:{ARM_B}")).text

    assert cohort_terms(page) == [
        ["Task set", "01234567"],
        ["Prompt", "fedcba98"],
        ["Tasks", "2"],
        ["Budget per arm", "{}"],
    ]


def test_cohort_header_warns_when_budget_backend_or_version_differ(differing: Site) -> None:
    """One warning for each of budget, sandbox backend and assay version that is not the same
    among the arms charted, each naming every value and the first arm that has it; none where
    all three agree."""
    page = differing.get(
        _compare_path(f"{PAIR}:{ARM_A}", f"{CAPPED}:{ARM_A}", f"{SHELL}:{ARM_A}")
    ).text
    alike = differing.get(_compare_path(f"{PAIR}:{ARM_A}", f"{PAIR}:{ARM_B}")).text

    assert warnings_of(page) == [
        f"The budget differs: {{}} ({PAIR}:{ARM_A}) and "
        f'{{"max_tokens_per_trial": 500}} ({CAPPED}:{ARM_A}).',
        f"The sandbox backend differs: docker ({PAIR}:{ARM_A}) and openshell ({SHELL}:{ARM_A}).",
        f"The assay version differs: 0.1.0 ({PAIR}:{ARM_A}) and 0.2.0 ({CAPPED}:{ARM_A}).",
    ]
    assert warnings_of(alike) == []
    assert '<ul class="warnings">' not in alike
    # where the arms agree the header shows the one budget; where they do not, it says so
    assert [term for term in cohort_terms(page) if term[0] == "Budget per arm"] == [
        ["Budget per arm", "differs among these arms"]
    ]
    assert [term for term in cohort_terms(alike) if term[0] == "Budget per arm"] == [
        ["Budget per arm", "{}"]
    ]
    # and where they agree on all three nothing follows the header's terms
    header = _after(alike, "<h2>Cohort</h2>").split("\n<h2>", 1)[0]
    assert header.endswith("</dl>")


def test_an_agreed_field_is_passed_over_and_the_fields_after_it_are_still_read(
    differing: Site,
) -> None:
    """Where the arms charted hold one budget but not one sandbox backend, the one warning is
    of the backend."""
    page = differing.get(_compare_path(f"{PAIR}:{ARM_A}", f"{SHELL}:{ARM_A}")).text

    assert warnings_of(page) == [
        f"The sandbox backend differs: docker ({PAIR}:{ARM_A}) and openshell ({SHELL}:{ARM_A})."
    ]


def test_a_warning_names_three_values_first_to_last_joined_by_and(
    paired: Site, tmp_path: Path
) -> None:
    """Where three arms charted hold three budgets, the warning names each value with the
    first arm that holds it, the last two joined by and."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    others = ("tight-2026-12-05", "loose-2026-12-05")
    caps = ('{"max_tokens_per_trial": 100}', '{"max_tokens_per_trial": 900}')
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=5))) as catalog:
        store = EvalStore(catalog)
        for run_id, budget in zip(others, caps, strict=True):
            make_run(
                store, catalog, config, run_id, (ARM_A,), status="finished", budget_json=budget
            )
            make_trial(store, run_id, ARM_A, TASK_ID, Outcome.PASSED)
    page = paired.get(
        _compare_path(f"{PAIR}:{ARM_A}", f"{others[0]}:{ARM_A}", f"{others[1]}:{ARM_A}")
    ).text

    assert warnings_of(page) == [
        f"The budget differs: {{}} ({PAIR}:{ARM_A}), "
        f'{{"max_tokens_per_trial": 100}} ({others[0]}:{ARM_A}) and '
        f'{{"max_tokens_per_trial": 900}} ({others[1]}:{ARM_A}).'
    ]


def test_compare_prints_the_cap_rule_note_when_a_run_has_a_per_trial_cap(differing: Site) -> None:
    capped = differing.get(_compare_path(f"{PAIR}:{ARM_A}", f"{CAPPED}:{ARM_A}")).text
    uncapped = differing.get(_compare_path(f"{PAIR}:{ARM_A}", f"{SHELL}:{ARM_A}")).text

    assert f'<p class="flag">{cap_note(CAPPED)}</p>\n' in capped
    assert "PR #271" not in uncapped
    # the note is all that stands between the picker and the cohort header; without it nothing
    above, _, _ = capped.partition("<h2>Cohort</h2>")
    assert above.endswith(f'<p class="flag">{cap_note(CAPPED)}</p>\n')
    above, _, _ = uncapped.partition("<h2>Cohort</h2>")
    assert above.endswith("</form>\n")


def test_the_cap_rule_note_stands_where_only_an_arm_of_another_cohort_set_a_cap(
    unlike: Site, tmp_path: Path
) -> None:
    """The note on the cap rule stands wherever a run of an arm chosen set a cap — of the
    cohort charted or of another, whose arms are not charted."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=2))) as catalog:
        store = EvalStore(catalog)
        make_run(
            store,
            catalog,
            config,
            CAPPED,
            (ARM_A,),
            status="finished",
            task_set=OTHER_TASKS,
            budget_json='{"max_tokens_per_trial": 500}',
        )
        make_trial(store, CAPPED, ARM_A, TASK_ID, Outcome.PASSED)
    page = unlike.get(_compare_path(f"{PAIR}:{ARM_A}", f"{CAPPED}:{ARM_A}")).text

    assert "not charted: other cohort" in page, "the capped run is of another cohort"
    assert f'<p class="flag">{cap_note(CAPPED)}</p>\n<h2>Cohort</h2>' in page


# --- the arms charted: a table of each, and a chart -------------------------------------------

DROPS = "drops-2026-12-04"  # two arms over two tasks: arm-a's trial of OTHER was an infra error
EPOCHS = "epochs-2026-12-03"  # one arm whose one task has two epochs, one passed and one failed
REPEATS = "repeats-2026-12-10"  # one arm: its one task passed at both epochs, its other an error
PENDING = "pending-2026-12-02"  # one arm whose one trial never finished
HALF = "half-2026-12-01"  # two arms with half their trials excluded, no config a report reads
UNPLOTTED = "not charted: other cohort"


@pytest.fixture
def charted(paired: Site, tmp_path: Path) -> Site:
    """``paired``, with ``DROPS``, ``EPOCHS``, ``REPEATS`` and ``PENDING``, each over the same
    tasks as ``PAIR``."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=4))) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, config, DROPS, (ARM_A, ARM_B), status="finished")
        make_trial(store, DROPS, ARM_A, TASK_ID, Outcome.PASSED)
        make_trial(store, DROPS, ARM_A, OTHER, Outcome.INFRA_ERROR)
        make_trial(store, DROPS, ARM_B, TASK_ID, Outcome.PASSED)
        make_trial(store, DROPS, ARM_B, OTHER, Outcome.PASSED)
        make_run(store, catalog, config, EPOCHS, (ARM_A,), status="finished")
        make_trial(store, EPOCHS, ARM_A, TASK_ID, Outcome.PASSED)
        make_trial(store, EPOCHS, ARM_A, TASK_ID, Outcome.FAILED_TESTS, epoch=1)
        make_run(store, catalog, config, REPEATS, (ARM_A,), status="finished")
        make_trial(store, REPEATS, ARM_A, TASK_ID, Outcome.PASSED)
        make_trial(store, REPEATS, ARM_A, TASK_ID, Outcome.PASSED, epoch=1)
        make_trial(store, REPEATS, ARM_A, OTHER, Outcome.INFRA_ERROR)
        make_run(store, catalog, config, PENDING, (ARM_A,), status="finished")
        make_trial(store, PENDING, ARM_A, TASK_ID, None)
    return paired


@pytest.fixture
def unlike_too(unlike: Site, tmp_path: Path) -> Site:
    """``unlike`` with the runs of ``charted``, for a page that charts one cohort among two."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=4))) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, config, DROPS, (ARM_A, ARM_B), status="finished")
        make_trial(store, DROPS, ARM_A, TASK_ID, Outcome.PASSED)
        make_trial(store, DROPS, ARM_A, OTHER, Outcome.INFRA_ERROR)
        make_trial(store, DROPS, ARM_B, TASK_ID, Outcome.PASSED)
        make_trial(store, DROPS, ARM_B, OTHER, Outcome.PASSED)
    return unlike


def rates(page: str) -> str:
    """The pass rate section of a compare page: from its heading to the next of its level."""
    return _after(page, "<h2>Pass rate</h2>").split("\n<h2>", 1)[0]


def arm_rows(page: str) -> list[list[str]]:
    """The rows of the table of arms, each as the text of its cells."""
    return rows_of(rates(page))


def arm_head(page: str) -> list[str]:
    """The names of the table of arms' columns."""
    head = rates(page)
    head = head[: head.index("</thead>")]
    return [_text(one) for one in re.findall(r"<th[^>]*>(.*?)</th>", head, re.S)]


def chart_labels(page: str) -> list[str]:
    """The names of the arms the wide drawing of the page's pass rate chart plots."""
    wide, _ = svgs(page)[0]
    assert "chart-wide" in attr(wide, "class")
    return [text_of(one) for one in tagged(wide, "chart-label")]


def descs(page: str) -> list[str]:
    """What each drawing of the page's pass rate chart says of itself, wide first."""
    said = []
    for root, _ in svgs(rates(page)):
        desc = attr(root, "aria-labelledby").split()[1]
        said.append(text_of(by_id(root, desc)))
    return said


def summary_of(page: str) -> str:
    """The summary line under the page's pass rate chart."""
    (found,) = re.findall(r'<p class="summary">(.*?)</p>', rates(page), re.S)
    return _text(found)


def test_per_arm_rows_give_what_the_report_says_of_each_arm(stored: Site, tmp_path: Path) -> None:
    """One row per arm chosen: its model, its harness and version, its pass rate and intervals,
    its valid, finished and planned trials and its dropped tasks, each what ``assay eval
    report`` prints for its run; and for the pair, its pass rate over the tasks valid in both."""
    a, b = f"{STORED}:{ARM_A}", f"{STORED}:{ARM_B}"
    page = stored.get(_compare_path(a, b)).text
    printed = json.loads(reported(tmp_path / "assay-eval.yaml", "report", STORED))
    (pair,) = json.loads(reported(tmp_path / "assay-eval.yaml", "compare", a, b))["comparisons"]
    by_arm = {one["arm_id"]: one for one in printed["arms"]}
    assert pair["n_tasks"] == 3, "the two arms' valid tasks are all three"

    assert arm_rows(page) == [
        [
            ref,
            by_arm[arm]["model"],
            f"{by_arm[arm]['harness']} {by_arm[arm]['harness_version']}",
            _pct(by_arm[arm]["pass_at_1"]),
            _interval(by_arm[arm]["bootstrap_ci"])
            + (
                " (degenerate)"
                if by_arm[arm]["bootstrap_ci"][0] == by_arm[arm]["bootstrap_ci"][1]
                else ""
            ),
            _interval(by_arm[arm]["wilson_ci"]),
            f"{by_arm[arm]['valid_trials']} / {by_arm[arm]['finished_trials']}"
            f" / {by_arm[arm]['planned_trials']}",
            str(len(by_arm[arm]["dropped_tasks"])),
            _pct(rate),
            "",
        ]
        for ref, arm, rate in ((a, ARM_A, pair["pass_at_1_a"]), (b, ARM_B, pair["pass_at_1_b"]))
    ]
    assert arm_head(page) == [
        "Arm",
        "Model",
        "Harness",
        "Pass@1 on its own valid tasks",
        "Bootstrap CI",
        "Wilson CI",
        "Valid / finished / planned",
        "Dropped tasks",
        f"Pass@1 on the 3 tasks valid in both {a} and {b}",
        "Mark",
    ]


def test_pair_pass_rate_is_over_the_tasks_valid_in_both_beside_each_arm_s_own(
    unlike_too: Site,
) -> None:
    """Where a side of the pair dropped a task, its pass rate over the tasks valid in both is
    not the one over its own valid tasks; each column says what it is over."""
    a, b = f"{DROPS}:{ARM_A}", f"{DROPS}:{ARM_B}"
    page = unlike_too.get(_compare_path(a, b)).text
    row = next(one for one in arm_rows(page) if one[0] == a)

    assert (row[3], row[8]) == ("100.0%", "100.0%"), "arm-a passed the one task both made valid"
    assert arm_head(page)[8] == f"Pass@1 on the 1 tasks valid in both {a} and {b}"
    b_row = next(one for one in arm_rows(page) if one[0] == b)
    assert (b_row[3], b_row[8]) == ("100.0%", "100.0%"), "arm-b passed both its own"
    assert [one[7] for one in arm_rows(page)] == ["1", "0"], "dropped tasks, by arm"


def test_wilson_interval_is_shown_when_defined_and_says_not_defined_otherwise(
    charted: Site,
) -> None:
    """A Wilson interval is defined where every task scores 0 or 1, and is said not to be where
    a task's epochs split; the bootstrap interval is defined for both."""
    page = charted.get(_compare_path(f"{PAIR}:{ARM_A}", f"{EPOCHS}:{ARM_A}")).text
    (defined, undefined) = [one[5] for one in arm_rows(page)]

    assert re.fullmatch(r"\[[0-9.]+%, [0-9.]+%\]", defined), defined
    assert undefined == "not defined"
    assert all(re.fullmatch(r"\[[0-9.]+%, [0-9.]+%\].*", one[4]) for one in arm_rows(page))


def test_pass_rate_chart_draws_only_arms_of_the_first_arms_cohort(unlike_too: Site) -> None:
    """The chart is of the first arm's cohort: an arm chosen of another cohort has its row in
    the table, marked as not charted, and no point on the chart."""
    chosen = [f"{PAIR}:{ARM_A}", f"{UNALIKE}:{ARM_A}", f"{PAIR}:{ARM_B}"]
    page = unlike_too.get(_compare_path(*chosen)).text

    assert chart_labels(page) == [ARM_A, ARM_B]
    rows = arm_rows(page)
    assert [one[0] for one in rows] == chosen
    assert rows[1] == [chosen[1], UNPLOTTED]
    assert [one[-1] for one in rows] == ["", UNPLOTTED, ""]


def test_the_arms_charted_are_of_arm_a_s_cohort_however_the_arms_are_chosen(
    unlike_too: Site,
) -> None:
    """Where ``a`` and ``b`` name a pair of another cohort than the first chosen arm's, the
    chart, the cohort header and the charted rows are that cohort's, and it is the first
    chosen arm that is said not charted."""
    chosen = [f"{UNALIKE}:{ARM_A}", f"{DROPS}:{ARM_A}", f"{DROPS}:{ARM_B}"]
    page = unlike_too.get(with_pair(*chosen, a=chosen[1], b=chosen[2])).text

    assert chart_labels(page) == [ARM_A, ARM_B]
    rows = arm_rows(page)
    assert [one[0] for one in rows] == chosen
    assert rows[0] == [chosen[0], UNPLOTTED]
    assert [one[1] == UNPLOTTED for one in rows] == [True, False, False]
    of_drops = unlike_too.get(_compare_path(chosen[1], chosen[2])).text
    of_unlike = unlike_too.get(_compare_path(chosen[0], chosen[1])).text
    assert cohort_terms(page) == cohort_terms(of_drops) != cohort_terms(of_unlike)


def test_an_arm_of_another_cohort_has_a_row_of_two_cells_the_second_spanning_the_rest(
    unlike_too: Site,
) -> None:
    """An arm not charted has its name and one cell more, which spans every column the arms
    charted fill one to a value; and it has the one row."""
    chosen = [f"{PAIR}:{ARM_A}", f"{UNALIKE}:{ARM_A}", f"{PAIR}:{ARM_B}"]
    page = unlike_too.get(_compare_path(*chosen)).text

    assert len(arm_head(page)) == 10
    assert f'<tr><th scope="row">{chosen[1]}</th><td colspan="9">{UNPLOTTED}</td></tr>\n' in page
    assert page.count(f'<th scope="row">{chosen[1]}</th>') == 1


@pytest.mark.parametrize("first", [0, 1], ids=["pair off the first arm", "pair off the second"])
def test_an_arm_chosen_that_is_of_no_pair_says_so_in_the_paired_column(
    charted: Site, tmp_path: Path, first: int
) -> None:
    """Of three arms charted the pair is two, whichever two the query names; the third's
    paired cell says it is not of the pair, and the two of the pair keep their rates."""
    chosen = [f"{PAIR}:{ARM_A}", f"{EPOCHS}:{ARM_A}", f"{DROPS}:{ARM_B}"]
    a, b = chosen[first], chosen[2]
    (pair,) = json.loads(reported(tmp_path / "assay-eval.yaml", "compare", a, b))["comparisons"]
    page = charted.get(with_pair(*chosen, a=a, b=b)).text
    rows = arm_rows(page)
    rates = {a: _pct(pair["pass_at_1_a"]), b: _pct(pair["pass_at_1_b"])}

    assert [one[0] for one in rows] == chosen
    assert [one[8] for one in rows] == [rates.get(ref, "not of the pair") for ref in chosen]
    assert arm_head(page)[8] == f"Pass@1 on the {pair['n_tasks']} tasks valid in both {a} and {b}"


def test_a_pair_named_the_other_way_round_keeps_each_arm_s_own_rate(
    stored: Site, tmp_path: Path
) -> None:
    """Where ``a`` and ``b`` name the pair in the order the comparison did not lay it out, the
    paired column's head names them as asked, and each arm keeps the rate over the tasks valid
    in both that is its own."""
    a, b = f"{STORED}:{ARM_A}", f"{STORED}:{ARM_B}"
    (pair,) = json.loads(reported(tmp_path / "assay-eval.yaml", "compare", a, b))["comparisons"]
    assert pair["pass_at_1_a"] != pair["pass_at_1_b"], "the two rates tell one arm from the other"
    page = stored.get(with_pair(a, b, a=b, b=a)).text
    rows = arm_rows(page)

    assert arm_head(page)[8] == f"Pass@1 on the {pair['n_tasks']} tasks valid in both {b} and {a}"
    assert [one[8] for one in rows] == [_pct(pair["pass_at_1_a"]), _pct(pair["pass_at_1_b"])]
    assert caption_of(page) == f"Task diff: {b} against {a}"


def test_cross_cohort_url_charts_no_arm_of_the_other_cohort(unlike_too: Site) -> None:
    """Of two arms of two cohorts the chart draws the first arm's alone; the table names the
    other, as not charted; and their pair is not ranked."""
    page = unlike_too.get(_compare_path(f"{PAIR}:{ARM_A}", f"{UNALIKE}:{ARM_A}")).text

    assert chart_labels(page) == [ARM_A]
    assert arm_rows(page)[1] == [f"{UNALIKE}:{ARM_A}", UNPLOTTED]
    assert "<td>unmatched" in page


def test_the_table_of_arms_and_its_chart_are_named_and_hold_nothing_else(stored: Site) -> None:
    """The table of arms and the chart over it are named as a run's page names its own, once
    each and on both drawings; and between the table's rows no text stands."""
    page = stored.get(_compare_path(f"{STORED}:{ARM_A}", f"{STORED}:{ARM_B}")).text

    assert page.count('<caption id="pass-rate-caption">Pass rate per arm</caption>') == 1
    assert page.count('<svg role="img" aria-labelledby="compare-title compare-desc"') == 1
    assert (
        page.count('<svg role="img" aria-labelledby="compare-narrow-title compare-narrow-desc"')
        == 1
    )
    for drawing in ("compare", "compare-narrow"):
        assert page.count(f'<title id="{drawing}-title">Pass rate per arm</title>\n') == 1
        assert page.count(f'<desc id="{drawing}-desc">') == 1
    (table,) = re.findall(r'<table class="pass-rate">.*?</table>', rates(page), re.S)
    words = r"<(?:t[hd][^>]*|caption[^>]*)>.*?</(?:t[hd]|caption)>"  # a cell, the caption
    bare = re.sub(words, "", table, flags=re.S)
    assert re.sub(r"<[^>]+>", "", bare).strip("\n") == ""


def test_an_arm_the_report_calls_unreliable_is_marked_so_in_the_table_of_arms(
    paired: Site, tmp_path: Path
) -> None:
    """The last cell of an arm's row says unreliable where its run's report says so of it, and
    nothing where the report does not."""
    page = paired.get(_compare_path(f"{RUN}:{ARM_A}", f"{PAIR}:{ARM_A}")).text
    marks = [
        "unreliable"
        if json.loads(reported(tmp_path / "assay-eval.yaml", "report", run))["arms"][0][
            "unreliable"
        ]
        else ""
        for run in (RUN, PAIR)
    ]

    assert marks == ["unreliable", ""]
    assert [one[-1] for one in arm_rows(page)] == marks


def test_cross_cohort_pair_renders_unmatched_verdict_and_no_charts(unlike_too: Site) -> None:
    """A pair of two cohorts is not ranked, and where its task diff would stand the page says
    why the two are not charted together; a pair of one cohort reads no such sentence."""
    page = unlike_too.get(_compare_path(f"{PAIR}:{ARM_A}", f"{UNALIKE}:{ARM_A}")).text

    assert "<td>unmatched" in page
    assert (
        '<p class="flag">These arms use different tasks or prompts, so they are not '
        "charted together.</p>\n"
    ) in page
    assert "Task diff" not in page
    assert "Cost against pass rate" not in page and "Tool calls" not in page
    assert arm_head(page)[-2] == (
        f"Pass@1 on the 0 tasks valid in both {PAIR}:{ARM_A} and {UNALIKE}:{ARM_A}"
    )
    alike = unlike_too.get(_compare_path(f"{PAIR}:{ARM_A}", f"{PAIR}:{ARM_B}")).text
    assert "not charted together" not in alike
    assert "<h2>Task diff</h2>" in alike


def test_arms_of_a_run_whose_stored_config_is_unreadable_are_read_by_the_config_at_hand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run that stored no config a report can read is reported by the config the app was
    given: half its trials excluded is within the share that config allows, so its arms are
    reliable there, where the share a report falls back to would make them unreliable."""
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    build(tmp_path / CATALOG)
    path = write_eval_config(tmp_path)
    document: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    document["stats"]["max_excluded_share"] = 0.5
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    at_hand = load_eval_config(path)
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW)) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, at_hand, HALF, (ARM_A, ARM_B), status="finished")
        for arm in (ARM_A, ARM_B):
            make_trial(store, HALF, arm, TASK_ID, Outcome.PASSED)
            make_trial(store, HALF, arm, OTHER, Outcome.INFRA_ERROR)
        nothing = catalog.put_blob(b"[]")
        with catalog.transaction() as conn:
            conn.execute("UPDATE eval_runs SET config_blob = ? WHERE run_id = ?", (nothing, HALF))
    with served(review_app(tmp_path, at_hand)) as app:
        page = app.get(_compare_path(f"{HALF}:{ARM_A}", f"{HALF}:{ARM_B}")).text

    rows = arm_rows(page)
    assert [(one[3], one[7], one[-1]) for one in rows] == [
        ("100.0%", "1", ""),
        ("100.0%", "1", ""),
    ]
    assert "unreliable" not in page and "swatch-hollow" not in page


def test_an_arm_of_a_run_with_no_finished_trial_is_listed_and_draws_no_point(
    charted: Site,
) -> None:
    page = charted.get(_compare_path(f"{PAIR}:{ARM_A}", f"{PENDING}:{ARM_A}")).text

    # named by its run too, as the arm not drawn is of the same id
    assert chart_labels(page) == ["pair-2026-12-07\u2026"]
    after = charted.get(_compare_path(f"{PENDING}:{ARM_A}", f"{PAIR}:{ARM_A}")).text
    assert chart_labels(after) == ["pair-2026-12-07\u2026"]  # named by run too, as above
    assert arm_rows(page)[1] == [
        f"{PENDING}:{ARM_A}",
        "m1",
        "fake 1.0",
        "not measured",
        "not measured",
        "not defined",
        "0 / 0 / 1",
        "0",
        "not measured",
        "no finished trials",
    ]
    # nothing of the two could be compared, so the paired column is over no task
    assert arm_head(page)[-2] == (
        f"Pass@1 on the 0 tasks valid in both {PAIR}:{ARM_A} and {PENDING}:{ARM_A}"
    )


def test_arms_of_one_id_in_several_runs_are_named_by_run_and_id_on_the_chart(
    paired: Site,
) -> None:
    """Where the arms charted are one arm id of several runs, each is named by its run too,
    cut to what the chart has room for; the table under the chart holds every name whole."""
    page = paired.get(_compare_path(*THREE)).text

    assert chart_labels(page) == [
        "night-2026-12-0\u2026",
        "day-2026-12-08:\u2026",
        "pair-2026-12-07\u2026",
    ]
    assert summary_of(page).startswith(
        "night-2026-12-09:arm-a and day-2026-12-08:arm-a share the highest pass rate, 100.0%."
    )
    assert [one[0] for one in arm_rows(page)] == THREE


def test_chart_desc_and_summary_say_the_delta_is_on_the_tasks_valid_in_both_when_a_side_drops(
    charted: Site,
) -> None:
    """Where a side of the pair dropped a task, the chart says its dots are each arm's own and
    the delta is over the tasks valid in both; where neither did, it says nothing of the kind."""
    a, b = f"{DROPS}:{ARM_A}", f"{DROPS}:{ARM_B}"
    page = charted.get(_compare_path(a, b)).text
    said = (
        "dots are pass@1 on each arm's own valid tasks (a: 1, b: 2); "
        "the pairwise delta is on the 1 tasks valid in both"
    )

    assert set(descs(page)) == {summary_of(page)}
    assert summary_of(page).endswith(said), summary_of(page)
    alike = charted.get(_compare_path(f"{PAIR}:{ARM_A}", f"{PAIR}:{ARM_B}")).text
    assert "dots are pass@1" not in alike
    assert alike.count("has the highest pass rate") == len(descs(alike)) + 1
    assert summary_of(alike) == "arm-a has the highest pass rate, 50.0%."


def test_the_dots_note_counts_each_arm_s_tasks_not_its_trials(charted: Site) -> None:
    """Where an arm's one task passed at both its epochs, it has one valid task and two valid
    trials; the note counts the tasks, as the chart's dots are one to a task."""
    a, b = f"{REPEATS}:{ARM_A}", f"{DROPS}:{ARM_B}"
    page = charted.get(_compare_path(a, b)).text

    assert summary_of(page).endswith(
        "dots are pass@1 on each arm's own valid tasks (a: 1, b: 2); "
        "the pairwise delta is on the 1 tasks valid in both"
    ), summary_of(page)


def test_compare_chart_desc_equals_its_summary(charted: Site) -> None:
    for chosen in (
        [f"{PAIR}:{ARM_A}", f"{PAIR}:{ARM_B}"],
        [f"{DROPS}:{ARM_A}", f"{DROPS}:{ARM_B}"],
        [f"{PAIR}:{ARM_A}", f"{EPOCHS}:{ARM_A}", f"{DROPS}:{ARM_B}"],
    ):
        page = charted.get(_compare_path(*chosen)).text

        assert len(descs(page)) == 2, "a drawing for a wide window and one for a narrow"
        assert set(descs(page)) == {summary_of(page)}


def test_compare_urls_quote_their_identifiers(paired: Site, tmp_path: Path) -> None:
    """A run and an arm whose names hold what a query reads specially: the picker's option for
    the arm, as a form sends it, opens the comparison of it, with the option still selected."""
    run, arm, twin = 'quirk&y#run?"x/1', 'arm&b#c?"/d', 'quirk&y#run?"x/2'
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=5))) as catalog:
        store = EvalStore(catalog)
        for run_id in (run, twin):
            make_run(store, catalog, config, run_id, (arm,), status="finished")
            make_trial(store, run_id, arm, TASK_ID, Outcome.PASSED)
    picker = paired.get("/eval/compare").text
    offered = [html.unescape(one) for one in re.findall(r'<option value="([^"]*)"', picker)]
    chosen = [one for one in offered if one.rpartition(":")[0] in (run, twin)]
    assert sorted(chosen) == sorted([f"{run}:{arm}", f"{twin}:{arm}"]), "as the picker offers them"

    page = paired.get("/eval/compare?" + urlencode({"arm": chosen}, doseq=True))

    assert page.status == 200, page.text[:300]
    assert re.findall(r'<option value="([^"]*)" selected', page.text) == list(map(shown, chosen))
    assert [one[0] for one in arm_rows(page.text)] == chosen
    assert shown(run) in rates(page.text) and shown(arm) in rates(page.text)


# --- time and tokens: what each arm's finished trials cost ----------------------------------------

METERED = "metered-2026-12-06"  # three arms whose trials kept their agent time and their tokens
THIRD = "arm-c"
METERED_ARMS = [f"{METERED}:{ARM_A}", f"{METERED}:{ARM_B}", f"{METERED}:{THIRD}"]
TIME_LABEL = "agent time; finished trials incl. excluded outcomes"
NO_PASSING = "no passing trials with a value"
NOT_MEASURED = "not measured"
FEW_TRIALS = "Small sample: fewer than 10 trials measured."


@pytest.fixture
def metered(paired: Site, tmp_path: Path) -> Site:
    """``paired``, with a run of three arms over TASK_ID and OTHER whose trials kept an agent
    time and token counts as a run keeps them. Arm-a's two trials are timed and counted, one of
    them an excluded outcome; arm-b has one time, no passing time and no counted tokens; arm-c
    has one time and one count, and one trial that reported no usage."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=6))) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, config, METERED, (ARM_A, ARM_B, THIRD), status="finished")
        make_trial(
            store,
            METERED,
            ARM_A,
            TASK_ID,
            Outcome.PASSED,
            agent_wall_seconds=10.0,
            input_tokens=1000,
            output_tokens=200,
        )
        make_trial(
            store,
            METERED,
            ARM_A,
            OTHER,
            Outcome.INFRA_ERROR,
            agent_wall_seconds=30.0,
            input_tokens=3000,
            output_tokens=400,
        )
        make_trial(
            store,
            METERED,
            ARM_B,
            TASK_ID,
            Outcome.FAILED_TESTS,
            agent_wall_seconds=50.0,
            input_tokens=5000,
        )
        make_trial(store, METERED, ARM_B, OTHER, Outcome.PASSED)
        make_trial(
            store,
            METERED,
            THIRD,
            TASK_ID,
            Outcome.PASSED,
            agent_wall_seconds=5.0,
            input_tokens=700,
            output_tokens=70,
        )
        make_trial(store, METERED, THIRD, OTHER, Outcome.FAILED_TESTS, flags=("usage_unknown",))
    return paired


def section(page: str, heading: str) -> str:
    """The part of a compare page from its ``heading`` to the next of its level."""
    return _after(page, f"<h2>{heading}</h2>").split("\n<h2>", 1)[0]


def head_of(part: str) -> list[str]:
    """The names of the columns of the first table in ``part``."""
    head = part[: part.index("</thead>")]
    return [_text(one) for one in re.findall(r"<th[^>]*>(.*?)</th>", head, re.S)]


def caption(page: str, name: str) -> str:
    """What the table named ``name`` is called, as a browser reads it; the page names it once."""
    found = re.findall(rf'<caption id="{name}-caption">(.*?)</caption>', page, re.S)
    assert len(found) == 1, f"the page names its {name} table exactly once"
    return _text(found[0])


def summary_in(part: str) -> str:
    """The one summary line of a section."""
    (found,) = re.findall(r'<p class="summary">(.*?)</p>', part, re.S)
    return _text(found)


def bar_classes(part: str) -> list[str]:
    """The class of each bar of the section's wide drawing, in the order drawn."""
    (wide,) = [root for root, _ in svgs(part) if "chart-wide" in attr(root, "class").split()]
    return [attr(one, "class") for one in tagged(wide, "bar")]


def test_time_table_gives_mean_and_passing_mean_per_arm_with_both_measured_counts(
    metered: Site, tmp_path: Path
) -> None:
    """One row per arm charted: the mean agent time of its finished trials that hold a value,
    and of those that passed, as its run's report gives them, each with how many trials stand
    behind it beside how many could — the finished, and the passed."""
    page = metered.get(_compare_path(*METERED_ARMS)).text

    assert caption(page, "time") == "Agent time per trial"
    assert head_of(section(page, "Time")) == [
        "Arm",
        "All mean (s)",
        "n of N",
        "Passing mean (s)",
        "p of P",
    ]
    assert summary_in(section(page, "Time")) == (
        f"All finished trials: {ARM_A} 20.0 s, {ARM_B} 50.0 s, {THIRD} 5.0 s. "
        f"Passing trials: {ARM_A} 10.0 s, {ARM_B} {NOT_MEASURED}, {THIRD} 5.0 s."
    )
    assert rows_of(section(page, "Time")) == [
        [ARM_A, "20.0 s", "2 of 2", "10.0 s", "1 of 1"],
        [ARM_B, "50.0 s", "1 of 2", NO_PASSING, "0 of 1"],
        [THIRD, "5.0 s", "1 of 2", "5.0 s", "1 of 1"],
    ]
    printed = json.loads(reported(tmp_path / "assay-eval.yaml", "report", METERED))["arms"]
    assert [one["mean_wall_seconds"] for one in printed] == [20.0, 50.0, 5.0]
    assert [one["mean_wall_seconds_passing"] for one in printed] == [10.0, None, 5.0]


def test_passing_count_zero_says_no_passing_trials_with_a_value(metered: Site) -> None:
    """Where an arm's passing trials hold no time, its passing mean says so in words and is
    never a zero or a blank, and no passing bar is drawn for the arm."""
    page = metered.get(_compare_path(METERED_ARMS[0], METERED_ARMS[1])).text

    assert rows_of(section(page, "Time"))[1][3:] == [NO_PASSING, "0 of 1"]
    assert bar_classes(section(page, "Time")) == ["bar bar-solid", "bar bar-hatch", "bar bar-solid"]


def test_time_section_is_labelled_with_the_report_rule_for_excluded_outcomes(
    metered: Site,
) -> None:
    """The section says what it counts — the agent time of the finished trials, an excluded
    outcome among them — and counts so: the infra error's time stands in its arm's mean."""
    page = metered.get(_compare_path(METERED_ARMS[0], METERED_ARMS[1])).text

    assert f'<p class="hint">{TIME_LABEL}</p>' in section(page, "Time")
    assert rows_of(section(page, "Time"))[0][1:3] == ["20.0 s", "2 of 2"]  # (10 + 30) / 2


def test_time_bars_use_hatch_not_only_colour_for_passing(metered: Site) -> None:
    """Of each arm's two bars the first is solid and the second, the passing mean, hatched; an
    arm with no passing time has the first alone."""
    page = metered.get(_compare_path(*METERED_ARMS)).text

    assert bar_classes(section(page, "Time")) == [
        "bar bar-solid",
        "bar bar-hatch",
        "bar bar-solid",
        "bar bar-solid",
        "bar bar-hatch",
    ]


def test_time_bars_have_a_legend_naming_each_series(metered: Site) -> None:
    page = metered.get(_compare_path(*METERED_ARMS)).text

    assert re.findall(
        r'<li><span class="swatch (swatch-\w+)"></span> (.*?)</li>', section(page, "Time")
    ) == [
        ("swatch-solid", "All finished trials"),
        ("swatch-hatch", "Passing trials"),
    ]


@pytest.mark.parametrize("heading", ["Time", "Tokens"])
def test_time_and_token_chart_desc_equal_their_summaries(metered: Site, heading: str) -> None:
    """Each drawing of each chart says of itself what the line under it says."""
    page = metered.get(_compare_path(*METERED_ARMS)).text

    part = section(page, heading)
    told = summary_in(part)
    assert told
    for drawing, _ in svgs(part):
        assert text_of(by_id(drawing, attr(drawing, "aria-labelledby").split()[1])) == told


def test_the_page_holds_the_hatch_pattern_once_where_a_bar_is_hatched(
    metered: Site, stored: Site
) -> None:
    page = metered.get(_compare_path(*METERED_ARMS)).text

    bare = stored.get(_compare_path(f"{STORED}:{ARM_A}", f"{STORED}:{ARM_B}")).text

    assert page.count('<pattern id="hatch"') == 1
    assert page.endswith("</svg>\n\n</main>\n</body>\n</html>\n")  # the pattern, last of all
    (held,) = [
        ET.fromstring(one) for one in re.findall(r'<svg class="hatch-defs".*?</svg>', page, re.S)
    ]
    assert held.attrib == {
        "class": "hatch-defs",
        "width": "0",
        "height": "0",
        "aria-hidden": "true",
        "focusable": "false",
    }
    (pattern,) = held.iter("pattern")
    assert pattern.attrib == {
        "id": "hatch",
        "width": "6",
        "height": "6",
        "patternUnits": "userSpaceOnUse",
        "patternTransform": "rotate(45)",
    }
    (line,) = held.iter("line")
    assert line.attrib == {"class": "hatch-line", "x1": "0", "y1": "0", "x2": "0", "y2": "6"}
    assert '<pattern id="hatch"' not in bare  # nothing is hatched where nothing was measured
    assert bare.endswith(
        "</pre></details>\n\n</main>\n</body>\n</html>\n"
    )  # and nothing stands for it


def _named_image(page: str, heading: str, drawing: str, name: str) -> None:
    """The section's chart is an image on both its drawings, each named by its own title and
    description, its title the words of its table's caption; and its table's rows stand one to
    a line with no text between them."""
    part = section(page, heading)

    assert caption(page, drawing) == name
    for named in (drawing, f"{drawing}-narrow"):
        assert (
            page.count(
                f'<svg role="img" aria-labelledby="{named}-title {named}-desc" class="chart '
            )
            == 1
        )
        assert page.count(f'<title id="{named}-title">{name}</title>\n') == 1
        assert page.count(f'<desc id="{named}-desc">') == 1
    (table,) = re.findall(rf'<table class="{drawing}">.*?</table>', part, re.S)
    words = r"<(?:t[hd][^>]*|caption[^>]*)>.*?</(?:t[hd]|caption)>"  # a cell, the caption
    bare = re.sub(words, "", table, flags=re.S)
    assert re.sub(r"<[^>]+>", "", bare).strip("\n") == ""


def test_the_page_holds_the_hatch_pattern_where_only_the_cost_bars_are_hatched(
    priced: Site,
) -> None:
    """The pattern a hatched bar is filled with stands on a page whose only hatched bars are
    the cost chart's: no bar of its time and token charts is hatched there, and the pattern is
    on the page once all the same."""
    page = priced.get(_compare_path(*PRICED_ARMS)).text

    assert bar_classes(section(page, "Cost")) == ["bar bar-solid", "bar bar-hatch"] * 2
    assert section(page, "Time").count("<svg") == section(page, "Tokens").count("<svg") == 0
    assert page.count('<pattern id="hatch"') == 1


@pytest.mark.parametrize(
    ("heading", "drawing", "name"),
    [("Time", "time", "Agent time per trial"), ("Tokens", "tokens", "Tokens per trial")],
)
def test_each_section_s_chart_is_a_named_image_on_both_its_drawings(
    metered: Site, heading: str, drawing: str, name: str
) -> None:
    page = metered.get(_compare_path(*METERED_ARMS)).text

    _named_image(page, heading, drawing, name)


_ABOVE_TIME = f'<p class="hint">{TIME_LABEL}</p>\n<p class="flag">{FEW_TRIALS}</p>\n'
_ABOVE_TOKENS = f'<p class="flag">{charts.SMALL}</p>\n'  # the metered arms stand on few tasks


@pytest.mark.parametrize(
    ("heading", "drawing", "name", "above"),
    [
        ("Time", "time", "Agent time per trial", _ABOVE_TIME),
        ("Tokens", "tokens", "Tokens per trial", _ABOVE_TOKENS),
    ],
)
def test_each_chart_is_titled_by_a_heading_of_its_own_above_it(
    metered: Site, heading: str, drawing: str, name: str, above: str
) -> None:
    """Each chart is titled by a heading of the third level under its section's heading of the
    second: its section's rule and its small-sample note stand above that heading and nothing
    else does, the chart stands right under it, and the heading is the chart's title — the
    words of its table's caption — written once on the page."""
    page = metered.get(_compare_path(*METERED_ARMS)).text

    assert page.count(f"<h3>{name}</h3>\n") == 1
    over, chart = section(page, heading).split(f"<h3>{name}</h3>\n", 1)
    assert over == f"<h2>{heading}</h2>\n{above}"
    assert chart.startswith(
        f'<svg role="img" aria-labelledby="{drawing}-title {drawing}-desc" class="chart '
    )


def test_time_notes_a_small_sample_where_an_arm_measured_fewer_than_ten_trials(
    metered: Site, tmp_path: Path
) -> None:
    """Where any arm charted holds a time on fewer than ten finished trials, and on at least
    one, the section says so; where every arm holds ten or more, it says nothing."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    plenty = "plenty-2026-12-06"
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=7))) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, config, plenty, (ARM_A, ARM_B), status="finished")
        for arm in (ARM_A, ARM_B):
            for number in range(10):
                task = f"github:acme/rates:{number}"  # a task no record holds
                make_trial(store, plenty, arm, task, Outcome.PASSED, agent_wall_seconds=1.0)

    few = section(metered.get(_compare_path(*METERED_ARMS)).text, "Time")
    many = section(
        metered.get(_compare_path(f"{plenty}:{ARM_A}", f"{plenty}:{ARM_B}")).text, "Time"
    )

    assert few.count(f'<p class="flag">{FEW_TRIALS}</p>') == 1
    assert few.startswith(  # the rule, then the note, then the chart's title, then the chart
        f'<h2>Time</h2>\n<p class="hint">{TIME_LABEL}</p>\n<p class="flag">{FEW_TRIALS}</p>\n'
        "<h3>Agent time per trial</h3>\n<svg "
    )
    assert FEW_TRIALS not in many
    assert many.startswith(  # the rule, then the chart's title, then the chart
        f'<h2>Time</h2>\n<p class="hint">{TIME_LABEL}</p>\n<h3>Agent time per trial</h3>\n'
        '<svg role="img" '
    )
    assert rows_of(many)[0][1:3] == ["1.0 s", "10 of 10"]


def test_the_tokens_chart_notes_a_small_sample_where_a_plotted_arm_stands_on_fewer_than_ten_tasks(
    metered: Site, tmp_path: Path
) -> None:
    """Where any arm charted with a token count has a report that stands on fewer than ten
    tasks, the section says so above the chart's title — the one arm that does, beside another
    that stands on ten; where every plotted arm stands on ten, it says nothing, and an arm with
    no count of its own says nothing, on however few tasks. The tasks are the report's — the
    ones with a valid trial: an arm whose counted trials were all excluded is charted, stands
    on none, and is said so, though its figures stand on ten measured trials over ten tasks."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    plenty = "counted-2026-12-06"
    excluded = "arm-x"  # ten counted trials, each an infra error: no valid task among them
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=7))) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, config, plenty, (ARM_A, ARM_B, THIRD, excluded), status="finished")
        for number in range(10):
            make_trial(
                store,
                plenty,
                ARM_A,
                f"github:acme/tokens:{number}",  # a task no record holds
                Outcome.PASSED,
                input_tokens=1000,
                output_tokens=100,
            )
        make_trial(
            store, plenty, ARM_B, TASK_ID, Outcome.PASSED, input_tokens=5000, output_tokens=50
        )
        make_trial(store, plenty, THIRD, TASK_ID, Outcome.PASSED)  # no count: nothing plotted
        for number in range(10):
            make_trial(
                store,
                plenty,
                excluded,
                f"github:acme/void:{number}",
                Outcome.INFRA_ERROR,
                input_tokens=1000,
                output_tokens=100,
            )

    def page_of(*arms: str) -> str:
        return metered.get(_compare_path(*(f"{plenty}:{one}" for one in arms))).text

    def tokens_of(*arms: str) -> str:
        return section(page_of(*arms), "Tokens")

    few = section(metered.get(_compare_path(*METERED_ARMS)).text, "Tokens")
    mixed = tokens_of(ARM_A, ARM_B, THIRD)
    many = tokens_of(ARM_A, THIRD)
    noted = f'<h2>Tokens</h2>\n<p class="flag">{charts.SMALL}</p>\n<h3>Tokens per trial</h3>\n<svg '

    assert (
        bar_classes(mixed)
        == [  # arm-a's and arm-b's; the third arm's counts stand on none
            "bar bar-solid",
            "bar bar-hatch",
        ]
        * 2
    )
    assert rows_of(mixed)[1][3] == "1 of 1", "arm-b's figure stands on one trial, so one task"
    assert few.startswith(noted)
    assert mixed.startswith(noted), "arm-b's figure stands on one task"
    assert bar_classes(many) == ["bar bar-solid", "bar bar-hatch"], "arm-a alone is plotted"
    assert rows_of(many)[0][3] == "10 of 10", "arm-a's figure stands on ten tasks"
    assert charts.SMALL not in many
    assert many.startswith(  # the chart's title, then the chart
        '<h2>Tokens</h2>\n<h3>Tokens per trial</h3>\n<svg role="img" '
    )
    void = tokens_of(ARM_A, excluded)
    assert rows_of(void)[1][3] == "10 of 10", "its figures stand on ten measured trials"
    assert void.startswith(noted), "and its report stands on no valid task"
    assert charts.SMALL not in section(page_of(ARM_A, excluded), "Pass rate")  # no point


def test_token_table_gives_input_and_output_means_over_measured_trials(
    metered: Site, tmp_path: Path
) -> None:
    """One row per arm charted: the mean input and the mean output over its measured trials —
    finished, with both counts — with how many that is beside how many were finished, and the
    state its run's report gives its token counts; an arm with no counted trial says not
    measured."""
    page = metered.get(_compare_path(*METERED_ARMS)).text

    assert caption(page, "tokens") == "Tokens per trial"
    assert head_of(section(page, "Tokens")) == [
        "Arm",
        "Mean input",
        "Mean output",
        "Measured",
        "State",
    ]
    assert rows_of(section(page, "Tokens")) == [
        [ARM_A, "2,000", "300", "2 of 2", "measured"],
        [ARM_B, NOT_MEASURED, NOT_MEASURED, "0 of 2", "unmeasured"],
        [THIRD, "700", "70", "1 of 2", "partial"],
    ]
    printed = json.loads(reported(tmp_path / "assay-eval.yaml", "report", METERED))["arms"]
    assert [one["measured_token_trials"] for one in printed] == [2, 0, 1]
    assert [one["tokens"] for one in printed] == ["measured", "unmeasured", "partial"]


def test_token_bars_use_hatch_not_only_colour_for_output(metered: Site) -> None:
    """Of each arm's two bars the first is solid, the input, and the second hatched, the
    output; an arm with no counted trial has neither."""
    page = metered.get(_compare_path(*METERED_ARMS)).text
    part = section(page, "Tokens")

    assert bar_classes(part) == [
        "bar bar-solid",
        "bar bar-hatch",
        "bar bar-solid",
        "bar bar-hatch",
    ]
    assert re.findall(r'<li><span class="swatch (swatch-\w+)"></span> (.*?)</li>', part) == [
        ("swatch-solid", "Input"),
        ("swatch-hatch", "Output"),
    ]


def test_unmeasured_tokens_say_not_measured_and_draw_no_bar(metered: Site) -> None:
    page = metered.get(_compare_path(METERED_ARMS[0], METERED_ARMS[1])).text
    part = section(page, "Tokens")

    assert rows_of(part)[1][1:3] == [NOT_MEASURED, NOT_MEASURED]
    assert bar_classes(part) == ["bar bar-solid", "bar bar-hatch"]
    (wide,) = [root for root, _ in svgs(part) if "chart-wide" in attr(root, "class").split()]
    assert [text_of(one) for one in tagged(wide, "chart-value")] == [
        "2,000",
        "300",
        NOT_MEASURED,
    ]  # once for the arm, over its column
    assert (
        summary_in(part)
        == f"Input: {ARM_A} 2,000, {ARM_B} not measured. Output: {ARM_A} 300, {ARM_B} not measured."
    )


def test_an_all_unmeasured_section_shows_its_table_and_no_svg(paired: Site) -> None:
    """A section whose arms are all unmeasured shows its table, each arm not measured, and a
    summary line saying so, and draws nothing; a section beside it with a value is drawn."""
    page = paired.get(_compare_path(f"{PAIR}:{ARM_A}", f"{PAIR}:{ARM_B}")).text

    tokens = section(page, "Tokens")
    assert "<svg" not in tokens
    assert rows_of(tokens) == [
        [ARM_A, NOT_MEASURED, NOT_MEASURED, "0 of 2", "unmeasured"],
        [ARM_B, NOT_MEASURED, NOT_MEASURED, "0 of 2", "unmeasured"],
    ]
    assert summary_in(tokens) == "No arm measured its tokens."
    assert len(svgs(section(page, "Time"))) == 2


def test_an_arm_of_a_run_with_no_finished_trial_is_unmeasured_in_time_and_tokens(
    charted: Site,
) -> None:
    """An arm whose run finished no trial has no report: in each section it is not measured,
    over no trial, and its token counts are unmeasured."""
    page = charted.get(_compare_path(f"{PAIR}:{ARM_A}", f"{PENDING}:{ARM_A}")).text

    assert rows_of(section(page, "Time"))[1] == [
        f"{PENDING}:{ARM_A}",
        NOT_MEASURED,
        "0 of 0",
        NO_PASSING,
        "0 of 0",
    ]
    assert rows_of(section(page, "Tokens"))[1] == [
        f"{PENDING}:{ARM_A}",
        NOT_MEASURED,
        NOT_MEASURED,
        "0 of 0",
        "unmeasured",
    ]


def test_a_reported_zero_is_shown_as_0(metered: Site, tmp_path: Path) -> None:
    """A trial that reported a time of zero and counts of zero is a measurement: the tables say
    0, never not measured, and a bar stands for it."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    zero = "zero-2026-12-06"
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=8))) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, config, zero, (ARM_A,), status="finished")
        make_trial(
            store,
            zero,
            ARM_A,
            TASK_ID,
            Outcome.PASSED,
            agent_wall_seconds=0.0,
            input_tokens=0,
            output_tokens=0,
        )

    page = metered.get(_compare_path(f"{zero}:{ARM_A}", METERED_ARMS[1])).text

    assert rows_of(section(page, "Time"))[0] == [ARM_A, "0.0 s", "1 of 1", "0.0 s", "1 of 1"]
    assert rows_of(section(page, "Tokens"))[0] == [ARM_A, "0", "0", "1 of 1", "measured"]
    assert bar_classes(section(page, "Tokens")) == ["bar bar-solid", "bar bar-hatch"]
    assert summary_in(section(page, "Time")).startswith(f"All finished trials: {ARM_A} 0.0 s")


def test_time_and_token_sections_state_empty_when_no_arm_has_a_value(stored: Site) -> None:
    """Where no arm charted holds a time, and none a token count, each section says so in a
    summary line, draws nothing and notes no small sample, and still shows each arm as not
    measured with its counts."""
    page = stored.get(_compare_path(f"{STORED}:{ARM_A}", f"{STORED}:{ARM_B}")).text

    for heading, empty in (
        ("Time", "No arm measured its agent time."),
        ("Tokens", "No arm measured its tokens."),
    ):
        assert "<svg" not in section(page, heading)
        assert summary_in(section(page, heading)) == empty
    assert FEW_TRIALS not in section(page, "Time")  # no chart stands to carry a note
    assert charts.SMALL not in section(page, "Tokens")
    assert rows_of(section(page, "Time")) == [
        [ARM_A, NOT_MEASURED, "0 of 3", NO_PASSING, "0 of 1"],
        [ARM_B, NOT_MEASURED, "0 of 3", NO_PASSING, "0 of 2"],
    ]
    assert rows_of(section(page, "Tokens")) == [
        [ARM_A, NOT_MEASURED, NOT_MEASURED, "0 of 3", "unmeasured"],
        [ARM_B, NOT_MEASURED, NOT_MEASURED, "0 of 3", "unmeasured"],
    ]


def test_time_and_token_tables_hold_the_arms_charted_and_no_other(unlike_too: Site) -> None:
    """An arm chosen of another cohort than arm a's stands in neither table nor chart: each
    section is of the arms charted alone, in the order chosen."""
    chosen = [f"{PAIR}:{ARM_A}", f"{UNALIKE}:{ARM_A}", f"{PAIR}:{ARM_B}"]
    page = unlike_too.get(_compare_path(*chosen)).text

    for heading in ("Time", "Tokens"):
        part = section(page, heading)
        assert [one[0] for one in rows_of(part)] == [ARM_A, ARM_B]  # charted: by their own ids
        assert chosen[1] not in part
    (wide,) = [
        root
        for root, _ in svgs(section(page, "Time"))
        if "chart-wide" in attr(root, "class").split()
    ]
    assert [text_of(one) for one in tagged(wide, "chart-label")] == [ARM_A, ARM_B]


# --- cost: what each arm's harness reported, and against its pass rate ---------------------------

PRICED = "priced-2026-12-06"  # three arms: two whose trials' logs carry a cost, one whose log none
PRICED_ARMS = [f"{PRICED}:{ARM_A}", f"{PRICED}:{ARM_B}", f"{PRICED}:{THIRD}"]
COST_TITLE = "Cost per trial"
COST_LABEL = "USD, harness-reported; finished trials incl. excluded outcomes"
RATE_TITLE = "Cost against pass rate"
NO_COST = "No arm's harness reported a cost."
UNPRICED = "unpriced-2026-12-05"  # a run over another task set, its one trial's log with a cost
VOID = "void-2026-12-07"  # one arm whose finished trials were all excluded, each log with a cost
NOT_DEFINED = "not defined"


def _log(cost: float | None) -> bytes:
    """A harness's line of result as a log: with the cost where it reported one."""
    line: dict[str, Any] = {"type": "result", "subtype": "success"}
    if cost is not None:
        line["total_cost_usd"] = cost
    return (json.dumps(line) + "\n").encode()


def _price(store: EvalStore, catalog: FileCatalog, config: Any, run_id: str) -> None:
    """Make ``run_id`` finished over three arms, storing ``config`` as its own: arm-a passed
    both tasks, at 0.10 and 0.30 USD; arm-b passed one and failed one, at 0.50 and 0.70 USD;
    arm-c passed its one task, its log says no cost."""
    make_run(store, catalog, config, run_id, (ARM_A, ARM_B, THIRD), status="finished")
    for arm, task, outcome, cost in (
        (ARM_A, TASK_ID, Outcome.PASSED, 0.10),
        (ARM_A, OTHER, Outcome.PASSED, 0.30),
        (ARM_B, TASK_ID, Outcome.PASSED, 0.50),
        (ARM_B, OTHER, Outcome.FAILED_TESTS, 0.70),
        (THIRD, TASK_ID, Outcome.PASSED, None),
    ):
        make_trial(store, run_id, arm, task, outcome, agent_log_ref=catalog.put_blob(_log(cost)))


@pytest.fixture
def priced(paired: Site, tmp_path: Path) -> Site:
    """``paired``, with ``PRICED``, made under the config at hand."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=9))) as catalog:
        _price(EvalStore(catalog), catalog, config, PRICED)
    return paired


@pytest.fixture
def void(paired: Site, tmp_path: Path) -> Site:
    """``paired``, with ``VOID``, made under the config at hand: arm-a's two trials were both
    infra errors, each with a log that carries a cost, 0.40 and 0.80 USD."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=8))) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, config, VOID, (ARM_A,), status="finished")
        for task, cost in ((TASK_ID, 0.40), (OTHER, 0.80)):
            make_trial(
                store,
                VOID,
                ARM_A,
                task,
                Outcome.INFRA_ERROR,
                agent_log_ref=catalog.put_blob(_log(cost)),
            )
    return paired


ONCE = "rejudged-2026-12-06"  # the priced run, made under a config that stored one resample


@pytest.fixture
def once(paired: Site, tmp_path: Path) -> Site:
    """``paired``, with ``ONCE``: the priced run's arms and trials, under a config whose stats
    hold one bootstrap resample where the config at hand asks for fifty."""
    at_hand = load_eval_config(tmp_path / "assay-eval.yaml")
    resampling_once = replace(at_hand, stats=replace(at_hand.stats, bootstrap=1))
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=9))) as catalog:
        _price(EvalStore(catalog), catalog, resampling_once, ONCE)
    return paired


def wide_of(part: str) -> ET.Element:
    """The wide drawing of a section's chart, as a tree."""
    (wide,) = [root for root, _ in svgs(part) if "chart-wide" in attr(root, "class").split()]
    return wide


def narrow_of(part: str) -> ET.Element:
    """The narrow drawing of a section's chart, as a tree."""
    (narrow,) = [root for root, _ in svgs(part) if "chart-narrow" in attr(root, "class").split()]
    return narrow


def test_cost_table_prints_four_decimals_and_says_harness_reported(priced: Site) -> None:
    """The cost section says its figures are the harness's own, in USD, and prints a cost to
    four decimals — the tenth of a cent."""
    page = priced.get(_compare_path(*PRICED_ARMS)).text

    assert caption(page, "cost") == COST_TITLE
    assert f'<p class="hint">{COST_LABEL}</p>' in section(page, "Cost")
    assert head_of(section(page, "Cost")) == [
        "Arm",
        "All mean (USD)",
        "n of N",
        "Passing mean (USD)",
        "p of P",
    ]
    for said in ("0.2000", "0.6000", "0.5000"):
        assert said in page, said


def test_cost_table_gives_both_passing_and_all_means_with_both_measured_counts(
    priced: Site, tmp_path: Path
) -> None:
    """One row per arm charted: the mean cost of its finished trials the harness reported one
    for, and of those that passed, as its run's report gives them, each with how many trials
    stand behind it beside how many could — the finished, and the passed; an arm whose harness
    reported none says not measured over no trial."""
    page = priced.get(_compare_path(*PRICED_ARMS)).text

    assert rows_of(section(page, "Cost")) == [
        [ARM_A, "0.2000", "2 of 2", "0.2000", "2 of 2"],
        [ARM_B, "0.6000", "2 of 2", "0.5000", "1 of 1"],  # the failed trial's cost stands in all
        [THIRD, NOT_MEASURED, "0 of 1", NOT_MEASURED, "0 of 1"],
    ]
    printed = json.loads(reported(tmp_path / "assay-eval.yaml", "report", PRICED))["arms"]
    assert [one["mean_cost_usd"] for one in printed] == [0.2, 0.6, None]
    assert [one["mean_cost_usd_passing"] for one in printed] == [0.2, 0.5, None]
    assert [one["measured_cost_trials"] for one in printed] == [2, 2, 0]


def test_cost_bars_give_mean_per_trial_and_per_passing_trial_with_measured_n(
    priced: Site,
) -> None:
    """A solid bar for what an arm cost per trial and a hatched one for what it cost per
    passing trial, each with its value over it; an arm whose harness reported no cost has
    neither, and is said so once."""
    part = section(priced.get(_compare_path(*PRICED_ARMS)).text, "Cost")

    assert bar_classes(part) == [
        "bar bar-solid",
        "bar bar-hatch",
        "bar bar-solid",
        "bar bar-hatch",
    ]
    assert [text_of(one) for one in tagged(wide_of(part), "chart-value")] == [
        "0.2000",
        "0.2000",
        "0.6000",
        "0.5000",
        NOT_MEASURED,
    ]
    assert summary_in(part) == (
        f"All finished trials: {ARM_A} 0.2000, {ARM_B} 0.6000, {THIRD} not measured. "
        f"Passing trials: {ARM_A} 0.2000, {ARM_B} 0.5000, {THIRD} not measured."
    )


def test_cost_bars_have_a_legend_naming_each_series(priced: Site) -> None:
    part = section(priced.get(_compare_path(*PRICED_ARMS)).text, "Cost")

    assert re.findall(r'<li><span class="swatch (swatch-\w+)"></span> (.*?)</li>', part) == [
        ("swatch-solid", "All finished trials"),
        ("swatch-hatch", "Passing trials"),
    ]


def test_only_the_cost_section_reads_cost_blobs_and_only_for_the_charted_arms_finished_trials(
    priced: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A compare page reads a trial's log for its cost in the cost section alone, and there
    only the finished trials of the arms charted: not a trial that never finished, though its
    log stands by it and it holds an outcome; not one that finished with no outcome; and not
    an arm of another cohort."""
    read: list[str] = []
    get_blob = FileCatalog.get_blob

    def counting(self: FileCatalog, ref: str, *args: Any, **given: Any) -> bytes:
        read.append(ref)
        return get_blob(self, ref, *args, **given)

    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=10))) as catalog:
        store = EvalStore(catalog)
        make_run(
            store, catalog, config, UNPRICED, (ARM_A,), status="finished", task_set=OTHER_TASKS
        )
        make_trial(
            store,
            UNPRICED,
            ARM_A,
            TASK_ID,
            Outcome.PASSED,
            agent_log_ref=catalog.put_blob(_log(9.0)),
        )
        pending = make_trial(store, PRICED, ARM_A, "github:acme/pending:1", None)
        running = make_trial(  # one that holds an outcome, but never finished
            store, PRICED, ARM_A, "github:acme/running:1", Outcome.PASSED
        )
        unjudged = make_trial(store, PRICED, ARM_A, "github:acme/unjudged:1", None)
        with catalog.transaction() as conn:  # a log kept for each of the three
            for trial, cost in ((pending, 8.0), (running, 6.0), (unjudged, 7.0)):
                conn.execute(
                    "UPDATE eval_trials SET agent_log_ref = ? WHERE trial_id = ?",
                    (catalog.put_blob(_log(cost)), trial.trial_id),
                )
            conn.execute(
                "UPDATE eval_trials SET status = 'done' WHERE trial_id = ?", (unjudged.trial_id,)
            )
            conn.execute(
                "UPDATE eval_trials SET status = 'running' WHERE trial_id = ?", (running.trial_id,)
            )
        every = {
            one.agent_log_ref
            for run_id in (PRICED, UNPRICED)
            for one in store.trials(run_id)
            if one.agent_log_ref
        }
        finished = {  # done, with an outcome: what the cost section counts as finished
            one.agent_log_ref
            for arm in (ARM_A, ARM_B, THIRD)
            for one in store.trials(PRICED, arm_id=arm)
            if one.status == "done" and one.outcome is not None and one.agent_log_ref
        }
    assert len(every - finished) == 4, "three trials' logs and another cohort's are set apart"
    monkeypatch.setattr(FileCatalog, "get_blob", counting)
    page = priced.get(_compare_path(*PRICED_ARMS))

    assert page.status == 200
    assert "<h2>Cost</h2>" in page.text
    assert read, "the page read a blob: the counting saw what it read"
    assert every & set(read) == finished, sorted((every & set(read)) ^ finished)
    assert rows_of(section(page.text, "Cost"))[0] == [ARM_A, "0.2000", "2 of 2", "0.2000", "2 of 2"]


def test_arm_without_cost_is_listed_as_not_measured_beside_the_scatter(priced: Site) -> None:
    """The scatter plots an arm that has a cost; the table beside it lists every arm charted,
    an arm without one as not measured, with its rate and interval."""
    page = priced.get(_compare_path(*PRICED_ARMS)).text
    part = section(page, RATE_TITLE)

    assert caption(page, "cost-rate") == RATE_TITLE
    assert head_of(part) == ["Arm", "Mean cost USD", "Pass", "CI"]
    rows = rows_of(part)
    assert [one[:3] for one in rows] == [
        [ARM_A, "0.2000", "100.0%"],
        [ARM_B, "0.6000", "50.0%"],
        [THIRD, NOT_MEASURED, "100.0%"],
    ]
    assert all(re.fullmatch(r"\[[0-9.]+%, [0-9.]+%\].*", one[3]) for one in rows), rows
    assert [text_of(one) for one in tagged(wide_of(part), "chart-label")] == [ARM_A, ARM_B]
    assert summary_in(part) == f"{ARM_A} 0.2000 at 100.0%; {ARM_B} 0.6000 at 50.0%."


def test_scatter_is_absent_when_no_arm_has_a_cost(paired: Site) -> None:
    """Where no arm's harness reported a cost, the cost section says so and draws nothing, and
    the scatter says there is no point to plot; each still shows its table, every arm not
    measured."""
    page = paired.get(_compare_path(f"{PAIR}:{ARM_A}", f"{PAIR}:{ARM_B}")).text

    cost, rate = section(page, "Cost"), section(page, RATE_TITLE)
    assert "<svg" not in cost and summary_in(cost) == NO_COST
    assert [one[1:3] for one in rows_of(cost)] == [[NOT_MEASURED, "0 of 2"]] * 2
    assert "<svg" not in rate and summary_in(rate) == "No points to plot."
    assert [one[1] for one in rows_of(rate)] == [NOT_MEASURED] * 2
    assert [one[2] for one in rows_of(rate)] == ["50.0%", "0.0%"]


def test_scatter_plots_higher_cost_further_right(priced: Site) -> None:
    """On the page's scatter an arm that cost more per trial stands further right, and one that
    passed more stands higher; the scale of cost is written under the plot."""
    page = priced.get(_compare_path(*PRICED_ARMS)).text
    wide = wide_of(section(page, RATE_TITLE))

    assert [(one.get("cx"), one.get("cy")) for one in tagged(wide, "point")] == [
        ("126.4", "14"),
        ("267.2", "103"),
    ]
    assert [text_of(one) for one in tagged(wide, "tick")][-3:] == ["0.0000", "0.5000", "1.0000"]


def test_scatter_is_not_shown_for_an_unmatched_pair(unlike_too: Site) -> None:
    """Where the pair named is of two cohorts nothing is scattered: the section is not there.
    The cost of the arms charted still is, and a pair that joins is scattered."""
    page = unlike_too.get(_compare_path(f"{PAIR}:{ARM_A}", f"{UNALIKE}:{ARM_A}")).text

    assert f"<h2>{RATE_TITLE}</h2>" not in page
    assert "<h2>Cost</h2>" in page
    joined = unlike_too.get(_compare_path(f"{PAIR}:{ARM_A}", f"{PAIR}:{ARM_B}")).text
    assert f"<h2>{RATE_TITLE}</h2>" in joined


def test_no_log_of_an_arm_not_charted_is_read_for_a_cost(
    priced: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where a run has an arm that is not charted, the cost section reads none of its trials'
    logs: of a charted arm, the finished trials of that arm alone."""
    read: list[str] = []
    get_blob = FileCatalog.get_blob

    def counting(self: FileCatalog, ref: str, *args: Any, **given: Any) -> bytes:
        read.append(ref)
        return get_blob(self, ref, *args, **given)

    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=10))) as catalog:
        store = EvalStore(catalog)
        (others,) = [one.agent_log_ref for one in store.trials(PRICED, arm_id=THIRD)]
        mine = {
            one.agent_log_ref for arm in (ARM_A, ARM_B) for one in store.trials(PRICED, arm_id=arm)
        }
    assert others and len(mine) == 4
    monkeypatch.setattr(FileCatalog, "get_blob", counting)
    page = priced.get(_compare_path(f"{PRICED}:{ARM_A}", f"{PRICED}:{ARM_B}"))

    assert page.status == 200
    assert mine <= set(read), "every log of the charted arms is read"
    assert others not in read, "the arm that is not charted has its log unread"
    assert [one[0] for one in rows_of(section(page.text, "Cost"))] == [ARM_A, ARM_B]


def test_a_cost_table_counts_no_trial_of_another_run_s_arm_of_the_same_id(site: Site) -> None:
    """Two arms of two runs of one cohort that share an id are each a row of the cost table,
    with the finished trials of its own run's arm alone counted behind it."""
    part = section(site.get(_compare_path(f"{DAY}:{ARM_A}", f"{RUN}:{ARM_A}")).text, "Cost")

    assert rows_of(part) == [
        [f"{DAY}:{ARM_A}", NOT_MEASURED, "0 of 1", NOT_MEASURED, "0 of 1"],
        [f"{RUN}:{ARM_A}", NOT_MEASURED, "0 of 2", NOT_MEASURED, "0 of 1"],
    ]


def test_an_arm_with_a_cost_and_no_valid_trial_is_listed_and_not_scattered(
    priced: Site, void: Site
) -> None:
    """An arm whose harness reported a cost but whose finished trials were all excluded has a
    cost and no pass rate: the cost table gives its cost over no passing trial, the scatter's
    table gives its cost, its rate as not measured and its interval as not defined, and it is
    not scattered."""
    page = priced.get(_compare_path(f"{VOID}:{ARM_A}", f"{PRICED}:{ARM_A}")).text
    part = section(page, RATE_TITLE)

    assert page.count("<h2>Cost</h2>") == 1
    assert [one[:3] for one in rows_of(section(page, "Cost"))] == [
        [f"{VOID}:{ARM_A}", "0.6000", "2 of 2"],
        [f"{PRICED}:{ARM_A}", "0.2000", "2 of 2"],
    ]
    assert [one[3:] for one in rows_of(section(page, "Cost"))] == [
        [NOT_MEASURED, "0 of 0"],
        ["0.2000", "2 of 2"],
    ]
    rows = rows_of(part)
    assert [one[:3] for one in rows] == [
        [f"{VOID}:{ARM_A}", "0.6000", NOT_MEASURED],
        [f"{PRICED}:{ARM_A}", "0.2000", "100.0%"],
    ]
    assert rows[0][3] == NOT_DEFINED, "no valid trial: no interval"
    assert re.fullmatch(r"\[[0-9.]+%, [0-9.]+%\].*", rows[1][3]), rows[1]
    labels = [text_of(one) for one in tagged(wide_of(part), "chart-label")]
    assert labels == ["priced-2026-12-…"]  # the charted arm alone, its name cut to sixteen
    assert summary_in(part) == f"{PRICED}:{ARM_A} 0.2000 at 100.0%."


def test_the_cost_sections_stand_after_tokens_and_before_the_comparison(priced: Site) -> None:
    page = priced.get(_compare_path(*PRICED_ARMS)).text

    assert re.findall(r"<h2>(.*?)</h2>", page) == [
        "Cohort",
        "Pass rate",
        "Pairs",
        "Task diff",
        "Time",
        "Tokens",
        "Cost",
        "Cost against pass rate",
        "Tool calls",
        "Comparison",
    ]


@pytest.mark.parametrize("heading", ["Cost", "Cost against pass rate"])
def test_cost_charts_desc_equal_their_summaries(priced: Site, heading: str) -> None:
    """Each drawing of each cost chart says of itself what the line under it says."""
    part = section(priced.get(_compare_path(*PRICED_ARMS)).text, heading)
    told = summary_in(part)
    assert told

    assert len(svgs(part)) == 2, "a drawing for a wide window and one for a narrow"
    for drawing, _ in svgs(part):
        assert text_of(by_id(drawing, attr(drawing, "aria-labelledby").split()[1])) == told


@pytest.mark.parametrize(
    ("heading", "drawing", "name"),
    [
        ("Cost", "cost", "Cost per trial"),
        ("Cost against pass rate", "cost-rate", "Cost against pass rate"),
    ],
)
def test_each_cost_chart_is_a_named_image_on_both_its_drawings(
    priced: Site, heading: str, drawing: str, name: str
) -> None:
    page = priced.get(_compare_path(*PRICED_ARMS)).text

    _named_image(page, heading, drawing, name)


_ABOVE_COST = f'<p class="hint">{COST_LABEL}</p>\n<p class="flag">{charts.SMALL}</p>\n'
_ABOVE_COST_RATE = f'<p class="flag">{charts.SMALL}</p>\n'  # the priced arms stand on few tasks
MANY_PRICED = "priced-many-2026-12-08"  # arm-a over ten tasks, each with a cost; arm-b over one


@pytest.mark.parametrize(
    ("heading", "drawing", "name", "above"),
    [
        ("Cost", "cost", "Cost per trial", _ABOVE_COST),
        ("Cost against pass rate", "cost-rate", "Cost against pass rate", _ABOVE_COST_RATE),
    ],
)
def test_each_cost_chart_is_titled_by_a_heading_of_its_own_above_it(
    priced: Site, heading: str, drawing: str, name: str, above: str
) -> None:
    """Each cost chart is titled by a heading of the third level under its section's heading
    of the second, with the section's rule and its note of a small sample above that heading
    and nothing else, as the time and token charts are; the heading is the chart's title, the
    words of its table's caption, written once on the page."""
    page = priced.get(_compare_path(*PRICED_ARMS)).text

    assert page.count(f"<h3>{name}</h3>\n") == 1
    over, chart = section(page, heading).split(f"<h3>{name}</h3>\n", 1)
    assert over == f"<h2>{heading}</h2>\n{above}"
    assert chart.startswith(
        f'<svg role="img" aria-labelledby="{drawing}-title {drawing}-desc" class="chart '
    )


def _price_many(store: EvalStore, catalog: FileCatalog, config: Any, run_id: str) -> None:
    """Make ``run_id`` finished over three arms, storing ``config`` as its own: arm-a passed ten
    tasks, each at 0.10 USD; arm-b passed its one task, at 0.50 USD; arm-c passed its one task,
    its log says no cost."""
    make_run(store, catalog, config, run_id, (ARM_A, ARM_B, THIRD), status="finished")
    for number in range(10):
        make_trial(
            store,
            run_id,
            ARM_A,
            f"github:acme/costs:{number}",  # a task no record holds
            Outcome.PASSED,
            agent_log_ref=catalog.put_blob(_log(0.10)),
        )
    make_trial(
        store,
        run_id,
        ARM_B,
        TASK_ID,
        Outcome.PASSED,
        agent_log_ref=catalog.put_blob(_log(0.50)),
    )
    make_trial(
        store, run_id, THIRD, TASK_ID, Outcome.PASSED, agent_log_ref=catalog.put_blob(_log(None))
    )


@pytest.fixture
def priced_many(priced: Site, tmp_path: Path) -> Site:
    """``priced``, with ``MANY_PRICED``, made under the config at hand."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=11))) as catalog:
        _price_many(EvalStore(catalog), catalog, config, MANY_PRICED)
    return priced


def test_the_cost_chart_notes_a_small_sample_where_a_plotted_arm_stands_on_fewer_than_ten_tasks(
    priced_many: Site,
) -> None:
    """Where any arm the cost chart draws a bar for has a report that stands on fewer than ten
    tasks, the section says so under its rule, above the chart's title — the one arm that does,
    beside another that stands on ten; where every plotted arm stands on ten, it says nothing,
    and an arm with no cost of its own says nothing, on however few tasks."""

    def cost_of(*arms: str) -> str:
        path = _compare_path(*(f"{MANY_PRICED}:{one}" for one in arms))
        return section(priced_many.get(path).text, "Cost")

    few = section(priced_many.get(_compare_path(*PRICED_ARMS)).text, "Cost")
    mixed, many = cost_of(ARM_A, ARM_B, THIRD), cost_of(ARM_A, THIRD)
    noted = (
        f'<h2>Cost</h2>\n<p class="hint">{COST_LABEL}</p>\n'
        f'<p class="flag">{charts.SMALL}</p>\n<h3>{COST_TITLE}</h3>\n<svg '
    )

    assert bar_classes(mixed) == ["bar bar-solid", "bar bar-hatch"] * 2  # arm-a's and arm-b's
    assert rows_of(mixed)[1][2] == "1 of 1", "arm-b's figure stands on one trial, so one task"
    assert few.startswith(noted), "the priced arms stand on two tasks"
    assert mixed.startswith(noted), "arm-b's figure stands on one task"
    assert bar_classes(many) == ["bar bar-solid", "bar bar-hatch"], "arm-a alone is plotted"
    assert rows_of(many)[0][2] == "10 of 10", "arm-a's figure stands on ten trials"
    assert charts.SMALL not in many, "the third arm's one task is not plotted: it has no cost"
    assert many.startswith(  # the rule, then the chart's title, then the chart
        f'<h2>Cost</h2>\n<p class="hint">{COST_LABEL}</p>\n<h3>{COST_TITLE}</h3>\n<svg role="img" '
    )


def test_the_scatter_notes_a_small_sample_where_a_plotted_arm_stands_on_fewer_than_ten_tasks(
    priced_many: Site,
) -> None:
    """Where any arm the scatter draws a point for has a report that stands on fewer than ten
    tasks, the section says so above the chart's title — the one arm that does, beside another
    that stands on ten; where every plotted arm stands on ten, it says nothing, and an arm with
    no cost of its own, which is no point, says nothing on its one task."""

    def rate_of(*arms: str) -> str:
        path = _compare_path(*(f"{MANY_PRICED}:{one}" for one in arms))
        return section(priced_many.get(path).text, RATE_TITLE)

    def labels(part: str) -> list[str]:
        return [text_of(one) for one in tagged(wide_of(part), "chart-label")]

    few = section(priced_many.get(_compare_path(*PRICED_ARMS[:2])).text, RATE_TITLE)
    mixed, many = rate_of(ARM_A, ARM_B), rate_of(ARM_A, THIRD)
    noted = (
        f'<h2>Cost against pass rate</h2>\n<p class="flag">{charts.SMALL}</p>\n'
        f"<h3>{RATE_TITLE}</h3>\n<svg "
    )

    assert labels(mixed) == [ARM_A, ARM_B]
    assert few.startswith(noted), "the priced arms stand on two tasks"
    assert mixed.startswith(noted), "arm-b's point stands on one task"
    assert labels(many) == [ARM_A], "arm-a alone is a point: the third arm has no cost"
    assert charts.SMALL not in many
    assert many.startswith(
        f'<h2>Cost against pass rate</h2>\n<h3>{RATE_TITLE}</h3>\n<svg role="img" '
    )


def test_each_point_s_whisker_spans_its_arm_s_interval(priced: Site, tmp_path: Path) -> None:
    """A point's whisker runs from its arm's interval's low end to its high, read as its run's
    report prints them: where the two differ the line has length."""
    page = priced.get(_compare_path(*PRICED_ARMS)).text
    wide = wide_of(section(page, RATE_TITLE))
    arms = [
        one
        for one in json.loads(reported(tmp_path / "assay-eval.yaml", "report", PRICED))["arms"]
        if one["mean_cost_usd"] is not None
    ]
    (low, high) = arms[1]["bootstrap_ci"]
    assert low != high, "arm-b passed one of two: its interval is a span"

    def down(rate: float) -> float:  # where a rate stands on the plot: 1.0 at 14, 0.5 at 103
        return 192.0 - 178.0 * rate

    assert len(tagged(wide, "whisker")) == len(arms)
    for line, arm in zip(tagged(wide, "whisker"), arms, strict=True):
        near, far = float(attr(line, "y1")), float(attr(line, "y2"))
        assert abs(near - down(arm["bootstrap_ci"][1])) < 0.001, "the high end, the nearer"
        assert abs(far - down(arm["bootstrap_ci"][0])) < 0.001, "the low end, the farther"


# --- what judges the figures set beside a cost ---------------------------------------------------


def _intervals(page: str) -> list[str]:
    """The interval beside each arm's cost on the page, in the order of its table."""
    return [one[3] for one in rows_of(section(page, RATE_TITLE))]


def _printed_intervals(config: Path, run_id: str) -> list[str]:
    """What ``assay eval report --json`` prints of each arm's interval, as a cell says it: a
    degenerate one, whose two ends are one, said so."""
    arms = json.loads(reported(config, "report", run_id))["arms"]
    return [
        _interval(one["bootstrap_ci"])
        + (" (degenerate)" if one["bootstrap_ci"][0] == one["bootstrap_ci"][1] else "")
        for one in arms
    ]


def test_the_interval_beside_a_cost_is_taken_by_the_config_the_run_stored(
    priced: Site, once: Site, tmp_path: Path
) -> None:
    """The pass rate and the interval set beside each arm's cost are its run's report's,
    judged by the config the run stored: one bootstrap resample here, where the config at
    hand asks for fifty, and the same trials judged by it give another interval."""
    page = once.get(_compare_path(f"{ONCE}:{ARM_A}", f"{ONCE}:{ARM_B}", f"{ONCE}:{THIRD}")).text
    printed = _printed_intervals(tmp_path / "assay-eval.yaml", ONCE)
    by_fifty = _printed_intervals(tmp_path / "assay-eval.yaml", PRICED)

    assert printed != by_fifty, "one resample gives an interval unlike fifty's"
    assert _intervals(page) == printed


def test_the_interval_beside_a_cost_of_a_run_that_stored_no_config_is_the_config_at_hand_s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run that stored no config a report can read has the interval beside its cost judged
    by the config the app was given: one resample there, where a report's own default would
    take fifty."""
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    build(tmp_path / CATALOG)
    path = write_eval_config(tmp_path)
    document: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    document["stats"]["bootstrap"] = 1
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    at_hand = load_eval_config(path)
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=9))) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, at_hand, ONCE, (ARM_A, ARM_B), status="finished")
        make_trial(
            store, ONCE, ARM_A, TASK_ID, Outcome.PASSED, agent_log_ref=catalog.put_blob(_log(0.1))
        )
        make_trial(
            store, ONCE, ARM_B, TASK_ID, Outcome.PASSED, agent_log_ref=catalog.put_blob(_log(0.5))
        )
        make_trial(
            store,
            ONCE,
            ARM_B,
            OTHER,
            Outcome.FAILED_TESTS,
            agent_log_ref=catalog.put_blob(_log(0.7)),
        )
        nothing = catalog.put_blob(b"[]")
        with catalog.transaction() as conn:
            conn.execute("UPDATE eval_runs SET config_blob = ? WHERE run_id = ?", (nothing, ONCE))
    with served(review_app(tmp_path, at_hand)) as app:
        page = app.get(_compare_path(f"{ONCE}:{ARM_A}", f"{ONCE}:{ARM_B}")).text

    printed = _printed_intervals(path, ONCE)
    assert _intervals(page) == printed


# --- tool calls: what each arm's agent called, off the kept transcripts -------------------------

CALLS = (
    "calls-2026-12-06"  # four arms: three of an adapter that emits events, the fourth of the cli
)
CLI = "arm-d"  # the arm of the cli adapter, which emits none
CALLS_ARMS = [f"{CALLS}:{one}" for one in (ARM_A, ARM_B, THIRD, CLI)]
FAILED_ONLY = "failed-only-2026-12-05"  # a run that kept the failed trials' transcripts only
NONE_KEPT = "none-kept-2026-12-04"  # a run that kept no transcript at all
UNREADABLE = "unreadable-2026-12-03"  # a run whose kept transcripts cannot be read
CALLS_TITLE = "Tool calls per trial"
CALLS_RULE = "tool-call events; finished trials incl. excluded outcomes"
NO_CALLS = "No arm's tool calls were counted."
NO_EVENTS = "the cli adapter emits no events"


def _emitting(config: Any) -> Any:
    """``config`` with its harness one that emits events, and a second, ``scripted``, of the
    cli adapter beside it."""
    (script,) = config.harnesses
    return replace(
        config,
        harnesses=(replace(script, adapter="claude_code"), replace(script, name="scripted")),
    )


@pytest.fixture
def calling(unlike: Site, tmp_path: Path) -> Site:
    """``unlike``, with three finished runs whose harnesses emit events where they do. ``CALLS``
    kept every trial's transcript: arm-a's first trial made 14 calls, on a transcript that was
    cut, and its second has none kept; arm-b's made none, then 5, and it holds a trial that
    never finished, of 9; arm-c's one trial has none kept; arm-d is the cli adapter's.
    ``FAILED_ONLY`` kept the failed trials' transcripts only, ``NONE_KEPT`` none. In
    ``UNREADABLE`` each arm's one trial keeps a cut transcript that cannot be read: arm-a's
    is no event, and arm-b's blob is gone."""
    at_hand = load_eval_config(tmp_path / "assay-eval.yaml")
    emitting = _emitting(at_hand)
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=10))) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, emitting, CALLS, (ARM_A, ARM_B, THIRD, CLI), status="finished")
        with catalog.transaction() as conn:  # the fourth arm runs the cli adapter's harness
            conn.execute(
                "UPDATE eval_arms SET harness = 'scripted' WHERE run_id = ? AND arm_id = ?",
                (CALLS, CLI),
            )
        cut = make_trial(store, CALLS, ARM_A, TASK_ID, Outcome.PASSED)
        _kept(store, cut, _events(*["tool_call"] * 14), cut=True)
        make_trial(store, CALLS, ARM_A, OTHER, Outcome.PASSED)
        _kept(
            store,
            make_trial(store, CALLS, ARM_B, TASK_ID, Outcome.PASSED),
            _events("message", "tool_result"),
        )
        _kept(
            store,
            make_trial(store, CALLS, ARM_B, OTHER, Outcome.PASSED),
            _events(*["tool_call"] * 5),
        )
        make_trial(store, CALLS, THIRD, TASK_ID, Outcome.PASSED)
        make_trial(store, CALLS, CLI, TASK_ID, Outcome.PASSED)
        pending = store.plan_trials(CALLS, [(ARM_B, "github:acme/gone:9", 0)])[0]
        _kept(store, pending, _events(*["tool_call"] * 9))
        make_run(store, catalog, emitting, UNREADABLE, (ARM_A, ARM_B), status="finished")
        _kept(
            store,
            make_trial(store, UNREADABLE, ARM_A, TASK_ID, Outcome.PASSED),
            "this line is no event\n",
            cut=True,
        )
        gone = make_trial(store, UNREADABLE, ARM_B, TASK_ID, Outcome.PASSED)
        # its own bytes: a blob is stored once for every trial that kept it, so one shared
        # with a later-kept transcript would be written again
        _kept(
            store,
            gone,
            json.dumps({"seq": 1, "kind": "tool_call", "text": "of this trial alone"}) + "\n",
            cut=True,
        )
        (kept,) = [one for one in store.artifacts(gone.trial_id) if one.kind == TRANSCRIPT]
        digest = kept.blob_ref.removeprefix("sha256:")
        (catalog.root / "blobs" / digest[:2] / digest).unlink()
        for run_id, store_rule in ((FAILED_ONLY, "failed"), (NONE_KEPT, "none")):
            kept = replace(emitting, replay=replace(emitting.replay, store=store_rule))
            make_run(store, catalog, kept, run_id, (ARM_A,), status="finished")
            # a transcript of a passing trial, which such a run would not have kept: were it
            # read, the arm would show a count
            _kept(
                store,
                make_trial(store, run_id, ARM_A, TASK_ID, Outcome.PASSED),
                _events("tool_call"),
            )
    return unlike


def calls_rows(page: str) -> list[list[str]]:
    """The rows of a compare page's tool calls table, each as the text of its cells."""
    return rows_of(section(page, "Tool calls"))


def test_compare_tool_call_table_gives_mean_and_median_and_says_not_measured(
    calling: Site,
) -> None:
    """One row per arm charted: the mean and the median of its finished trials that hold a
    count, how many that is beside how many were finished, how many finished trials hold no
    transcript, and whether a cut transcript makes the figures a lower bound. An arm of the
    cli adapter is not measured and says why."""
    page = calling.get(_compare_path(*CALLS_ARMS)).text
    part = section(page, "Tool calls")

    assert f'<p class="hint">{CALLS_RULE}</p>' in part
    assert head_of(part) == [
        "Arm",
        "Mean",
        "Median",
        "Counted n of N",
        "No transcript",
        "Lower bound",
    ]
    assert calls_rows(page) == [
        [ARM_A, "≥ 14", "≥ 14", "1 of 2", "1", "yes"],
        [ARM_B, "2.5", "2.5", "2 of 2", "0", "no"],
        [THIRD, "not measured", "not measured", "0 of 1", "1", "no"],
        [CLI, f"not measured: {NO_EVENTS}", "not measured", "0 of 1", "—", "no"],
    ]


def test_tool_call_table_gives_no_transcript_count_against_finished_n(calling: Site) -> None:
    """The trials with no count are counted beside the finished: a trial that never finished is
    in neither, though its transcript says 9 calls, and one that finished with no transcript
    kept is among the missing and never among the counted."""
    page = calling.get(_compare_path(*CALLS_ARMS)).text

    assert [one[3:5] for one in calls_rows(page)] == [
        ["1 of 2", "1"],
        ["2 of 2", "0"],
        ["0 of 1", "1"],
        ["0 of 1", "—"],
    ]


def test_ge_prefix_appears_when_any_trial_is_truncated(calling: Site) -> None:
    """Where any of an arm's trials has a cut transcript its figures are a lower bound: each
    is prefixed "≥" and the last column says so; where none was cut, neither."""
    page = calling.get(_compare_path(*CALLS_ARMS)).text

    assert [(one[1], one[2], one[5]) for one in calls_rows(page)] == [
        ("≥ 14", "≥ 14", "yes"),
        ("2.5", "2.5", "no"),
        ("not measured", "not measured", "no"),
        (f"not measured: {NO_EVENTS}", "not measured", "no"),
    ]


def test_events_adapter_trial_with_no_transcript_row_is_none_not_zero(calling: Site) -> None:
    """An arm whose every finished trial has no transcript kept holds no count: not measured,
    over no trial — never a mean of zero."""
    page = calling.get(_compare_path(f"{CALLS}:{ARM_A}", f"{CALLS}:{THIRD}")).text

    assert calls_rows(page)[1] == [THIRD, "not measured", "not measured", "0 of 1", "1", "no"]


def test_an_arm_whose_run_kept_failed_trials_transcripts_only_is_not_measured(
    calling: Site,
) -> None:
    """A run that kept the failed trials' transcripts only gives no mean — it would stand over
    a failing few — and one that kept none gives none either; each arm says which, and no
    transcript of theirs is read for a count."""
    page = calling.get(
        _compare_path(f"{FAILED_ONLY}:{ARM_A}", f"{NONE_KEPT}:{ARM_A}", f"{CALLS}:{ARM_B}")
    ).text

    assert calls_rows(page) == [
        [
            f"{FAILED_ONLY}:{ARM_A}",
            f"not measured: {KEPT_FAILED_ONLY}",
            "not measured",
            "0 of 1",
            "—",
            "no",
        ],
        [f"{NONE_KEPT}:{ARM_A}", f"not measured: {KEPT_NONE}", "not measured", "0 of 1", "—", "no"],
        [ARM_B, "2.5", "2.5", "2 of 2", "0", "no"],  # the one arm-b, bare as it stands alone
    ]


def test_an_arm_whose_kept_transcripts_cannot_be_read_is_not_measured_and_no_lower_bound(
    calling: Site,
) -> None:
    """An arm whose finished trials' transcripts were kept and cannot be read holds no count:
    not measured, its trials among those with no transcript, and — where such a transcript was
    cut — no lower bound, as no figure stands to be one. The page itself stands."""
    reply = calling.get(
        _compare_path(f"{UNREADABLE}:{ARM_A}", f"{UNREADABLE}:{ARM_B}", f"{CALLS}:{ARM_B}")
    )

    assert reply.status == 200
    assert calls_rows(reply.text) == [
        [ARM_A, "not measured", "not measured", "0 of 1", "1", "no"],
        [f"{UNREADABLE}:{ARM_B}", "not measured", "not measured", "0 of 1", "1", "no"],
        [f"{CALLS}:{ARM_B}", "2.5", "2.5", "2 of 2", "0", "no"],  # arm-b is two arms here
    ]


# --- tool calls: what one trial's page says of its own ----------------------------------------


def calls_fact(page: str) -> list[str]:
    """The last fact of a trial's page, which is its tool calls; the fact before it is checked,
    so that a fact slipped in under another name is seen."""
    terms = _terms(page)
    assert terms[-2][0] == "Egress denied", terms
    return terms[-1]


def test_a_trial_s_page_says_how_many_tool_calls_its_transcript_holds(calling: Site) -> None:
    """The last fact of a trial's page is its tool calls: the tool-call events of the transcript
    the run kept for it — a whole number, zero where the transcript holds none, and "≥" before
    it where the transcript was cut."""

    def fact(run: str, arm: str, task: str) -> list[str]:
        return calls_fact(calling.get(trial_path(run, arm, task)).text)

    assert fact(CALLS, ARM_A, TASK_ID) == ["Tool calls", "≥ 14"]
    assert fact(CALLS, ARM_B, TASK_ID) == ["Tool calls", "0"]
    assert fact(CALLS, ARM_B, OTHER) == ["Tool calls", "5"]


def test_a_trial_whose_tool_calls_cannot_be_counted_says_so_and_why(
    calling: Site, tmp_path: Path
) -> None:
    """Where no transcript of the trial can be read, the fact says not measured, and why as the
    comparison of arms says it of the trial's arm: the run kept the failed trials' transcripts
    only, or kept none, or the arm's adapter emits no events. Where the run keeps every
    transcript and the adapter emits, it says that none is stored for the trial; where one is
    stored and cannot be read, it says that."""
    with FileCatalog(tmp_path / CATALOG) as catalog:
        store = EvalStore(catalog)
        for run_id in (FAILED_ONLY, NONE_KEPT):  # a passing trial, of which such a run keeps none
            make_trial(store, run_id, ARM_A, OTHER, Outcome.PASSED)

    def fact(run: str, arm: str, task: str) -> list[str]:
        return calls_fact(calling.get(trial_path(run, arm, task)).text)

    assert fact(FAILED_ONLY, ARM_A, OTHER) == ["Tool calls", f"not measured: {KEPT_FAILED_ONLY}"]
    assert fact(NONE_KEPT, ARM_A, OTHER) == ["Tool calls", f"not measured: {KEPT_NONE}"]
    assert fact(CALLS, CLI, TASK_ID) == ["Tool calls", f"not measured: {NO_EVENTS}"]
    assert fact(CALLS, ARM_A, OTHER) == [
        "Tool calls",
        "not measured: no transcript is stored for this trial",
    ]
    for arm in (ARM_A, ARM_B):
        assert fact(UNREADABLE, arm, TASK_ID) == [
            "Tool calls",
            "not measured: the transcript stored for this trial cannot be read",
        ]


def test_a_trial_s_page_stands_where_the_config_its_run_stored_is_gone(
    calling: Site, tmp_path: Path
) -> None:
    """A trial's page read no stored config before it said its tool calls, and a run whose stored
    config cannot be read still had its trial pages. So it still does, both where the bytes of
    that config were changed where they are stored and where its ref names nothing stored: a
    trial whose transcript can be read is counted, and one with none stored says not measured for
    the one reason that needs no config — no transcript is stored for it — whatever the config at
    hand would say of its arm."""

    def fact(arm: str, task: str) -> list[str]:
        page = calling.get(trial_path(CALLS, arm, task))
        assert page.status == 200
        return calls_fact(page.text)

    def standing() -> None:
        assert fact(ARM_A, TASK_ID) == ["Tool calls", "≥ 14"]
        for arm, task in ((ARM_A, OTHER), (CLI, TASK_ID)):
            assert fact(arm, task) == [
                "Tool calls",
                "not measured: no transcript is stored for this trial",
            ]

    with FileCatalog(tmp_path / CATALOG) as catalog:
        run = EvalStore(catalog).get_run(CALLS)
        assert run is not None
        digest = run.config_blob.removeprefix("sha256:")
        path = catalog.root / "blobs" / digest[:2] / digest
    held = path.read_bytes()
    path.write_bytes(b"x" + held[1:])  # not what its ref names any more
    standing()
    path.write_bytes(held)

    with FileCatalog(tmp_path / CATALOG) as catalog:
        with catalog.transaction() as conn:
            conn.execute(
                "UPDATE eval_runs SET config_blob = ? WHERE run_id = ?",
                ("sha256:" + "0" * 64, CALLS),
            )
    standing()


def test_tool_call_bars_give_mean_and_median_per_arm_with_a_legend(calling: Site) -> None:
    """A solid bar for what an arm called per trial on average and a hatched one for its
    median, each with its value over it — "≥" before the values of an arm whose figures are a
    lower bound, on both drawings and in the line under the chart, and before no other — an
    arm with no count having neither and said so once; the two series named in a legend."""
    part = section(calling.get(_compare_path(*CALLS_ARMS)).text, "Tool calls")

    assert bar_classes(part) == ["bar bar-solid", "bar bar-hatch"] * 2
    said = ["not measured"]  # what an arm with no count is said, once on the wide drawing
    assert [text_of(one) for one in tagged(wide_of(part), "chart-value")] == [
        "≥ 14",
        "≥ 14",
        "2.5",
        "2.5",
        *said,
        *said,
    ]
    assert [text_of(one) for one in tagged(narrow_of(part), "chart-value")] == [
        "≥ 14",
        "≥ 14",
        "2.5",
        "2.5",
        *said,
        *said,
        *said,
        *said,  # once a series on the narrow drawing
    ]
    told = (
        f"Mean: {ARM_A} ≥ 14, {ARM_B} 2.5, {THIRD} not measured, {CLI} not measured. "
        f"Median: {ARM_A} ≥ 14, {ARM_B} 2.5, {THIRD} not measured, {CLI} not measured."
    )
    assert summary_in(part) == told
    for drawing, _ in svgs(part):  # each drawing's description says what that line says
        assert text_of(by_id(drawing, attr(drawing, "aria-labelledby").split()[1])) == told
    assert re.findall(r'<li><span class="swatch (swatch-\w+)"></span> (.*?)</li>', part) == [
        ("swatch-solid", "Mean"),
        ("swatch-hatch", "Median"),
    ]


def test_tool_calls_are_not_shown_for_an_unmatched_pair(calling: Site) -> None:
    """Where the pair named is of two cohorts no tool calls are shown; a pair that joins shows
    them."""
    page = calling.get(_compare_path(f"{CALLS}:{ARM_A}", f"{UNALIKE}:{ARM_A}")).text

    assert "<h2>Tool calls</h2>" not in page
    # nothing stands in its place: the cost table is the last thing before the comparison
    assert page[: page.index("<h2>Comparison</h2>")].endswith("</table>\n</div>\n")
    joined = calling.get(_compare_path(f"{CALLS}:{ARM_A}", f"{CALLS}:{ARM_B}")).text
    assert "<h2>Tool calls</h2>" in joined


def test_tool_calls_read_no_transcript_of_an_arm_of_another_cohort(
    calling: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The transcripts read for tool calls are the finished trials' of the arms charted, and
    no other: not an arm of another cohort's, though its trial keeps one, and not a trial
    that never finished. That arm has no row of its own."""
    read: list[str] = []
    get_blob = FileCatalog.get_blob

    def counting(self: FileCatalog, ref: str, *args: Any, **given: Any) -> bytes:
        read.append(ref)
        return get_blob(self, ref, *args, **given)

    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW)) as catalog:
        store = EvalStore(catalog)
        alien = make_trial(store, UNALIKE, ARM_A, OTHER, Outcome.PASSED)
        _kept(store, alien, _events("tool_call"))
        kept = {
            trial.trial_id: one.blob_ref
            for run_id in (CALLS, UNALIKE)
            for trial in store.trials(run_id)
            for one in store.artifacts(trial.trial_id)
            if one.kind == TRANSCRIPT
        }
        charted = {
            ref
            for trial in store.trials(CALLS, arm_id=ARM_B) + store.trials(CALLS, arm_id=ARM_A)[:1]
            if (ref := kept.get(trial.trial_id)) and trial.status == "done"
        }
    assert len(kept) == 5 and len(charted) == 3, "the transcripts the page could read"
    monkeypatch.setattr(FileCatalog, "get_blob", counting)
    page = calling.get(_compare_path(f"{CALLS}:{ARM_A}", f"{CALLS}:{ARM_B}", f"{UNALIKE}:{ARM_A}"))

    assert page.status == 200
    assert "<h2>Tool calls</h2>" in page.text
    assert set(kept.values()) & set(read) == charted, sorted(
        (set(kept.values()) & set(read)) ^ charted
    )
    assert [one[0] for one in calls_rows(page.text)] == [ARM_A, ARM_B]


def test_where_no_arm_s_tool_calls_can_be_counted_the_section_says_so(paired: Site) -> None:
    """Where no arm can be counted — here every arm's adapter emits no events — the section
    says so and draws nothing, and each arm says why it is not measured."""
    page = paired.get(_compare_path(f"{PAIR}:{ARM_A}", f"{PAIR}:{ARM_B}")).text
    part = section(page, "Tool calls")

    assert "<svg" not in part
    assert f"<h3>{CALLS_TITLE}</h3>\n" in part, "the title stands over an empty section too"
    assert summary_in(part) == NO_CALLS
    assert calls_rows(page) == [
        [one, f"not measured: {NO_EVENTS}", "not measured", "0 of 2", "—", "no"]
        for one in (ARM_A, ARM_B)
    ]


def test_tool_call_chart_is_a_named_image_and_its_desc_equals_its_summary(calling: Site) -> None:
    """The chart is an image on both its drawings, each named by its own title and
    description, its title the words of its table's caption; each drawing's description says
    what the line under the chart says."""
    page = calling.get(_compare_path(*CALLS_ARMS)).text
    part = section(page, "Tool calls")

    assert caption(page, "tool-calls") == CALLS_TITLE
    told = summary_in(part)
    assert told, "the chart has a line under it"
    assert len(svgs(part)) == 2, "a drawing for a wide window and one for a narrow"
    for drawing, _ in svgs(part):
        named = attr(drawing, "aria-labelledby").split()
        assert text_of(by_id(drawing, named[0])) == CALLS_TITLE
        assert text_of(by_id(drawing, named[1])) == told
    _named_image(page, "Tool calls", "tool-calls", CALLS_TITLE)


def test_tool_call_chart_is_titled_by_a_heading_of_its_own_above_it(calling: Site) -> None:
    """The chart is titled by a heading of the third level under its section's heading, with
    the section's rule and its note of a small sample above that heading and nothing else, as
    the charts before it are; the heading is the chart's title, the words of its table's
    caption, written once on the page."""
    page = calling.get(_compare_path(*CALLS_ARMS)).text

    assert page.count(f"<h3>{CALLS_TITLE}</h3>\n") == 1
    over, chart = section(page, "Tool calls").split(f"<h3>{CALLS_TITLE}</h3>\n", 1)
    assert over == (
        f'<h2>Tool calls</h2>\n<p class="hint">{CALLS_RULE}</p>\n'
        f'<p class="flag">{charts.SMALL}</p>\n'  # the calling arms stand on few tasks
    )
    assert chart.startswith(
        '<svg role="img" aria-labelledby="tool-calls-title tool-calls-desc" class="chart '
    )


def test_the_raw_comparison_stands_closed_under_a_summary_that_names_it(
    paired: Site, tmp_path: Path
) -> None:
    """The raw comparison is kept and folded away: a details that opens closed — it carries no
    `open` — whose summary says what it holds, with the comparison itself inside it, whole."""
    chosen = [f"{PAIR}:{ARM_A}", f"{PAIR}:{ARM_B}"]
    page = paired.get(_compare_path(*chosen)).text
    printed = reported(tmp_path / "assay-eval.yaml", "compare", *chosen)

    found = re.findall(
        r"<details([^>]*)><summary>(.*?)</summary>\s*(<pre id=\"compare-json\">.*?</pre>)"
        r"</details>",
        page,
        re.S,
    )
    assert [(opened, said, html.unescape(held)) for opened, said, held in found] == [
        (
            "",
            "What <code>assay eval compare --json</code> prints",
            f'<pre id="compare-json">{printed}</pre>',
        ),
    ]


MANY_CALLS = "calls-many-2026-12-07"  # arm-a over ten tasks, each with a transcript; arm-b over one


@pytest.fixture
def calling_many(calling: Site, tmp_path: Path) -> Site:
    """``calling``, with ``MANY_CALLS``: arm-a passed ten tasks, each trial keeping three calls;
    arm-b passed its one task, its trial keeping two; arm-c passed its one task and kept
    none."""
    at_hand = load_eval_config(tmp_path / "assay-eval.yaml")
    emitting = _emitting(at_hand)
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=12))) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, emitting, MANY_CALLS, (ARM_A, ARM_B, THIRD), status="finished")
        for number in range(10):
            trial = make_trial(
                store, MANY_CALLS, ARM_A, f"github:acme/calls:{number}", Outcome.PASSED
            )
            _kept(store, trial, _events("tool_call", "tool_call", "tool_call"))
        _kept(
            store,
            make_trial(store, MANY_CALLS, ARM_B, TASK_ID, Outcome.PASSED),
            _events("tool_call", "tool_call"),
        )
        make_trial(store, MANY_CALLS, THIRD, TASK_ID, Outcome.PASSED)
    return calling


def test_the_tool_calls_chart_notes_a_small_sample_of_fewer_than_ten_tasks(
    calling: Site, calling_many: Site
) -> None:
    """Where any arm the chart draws a bar for has a report that stands on fewer than ten tasks,
    the section says so under its rule, above the chart's title — the one arm that does, beside
    another that stands on ten; where every plotted arm stands on ten, it says nothing, and an
    arm with no count of its own says nothing, on however few tasks."""

    def page_of(*arms: str) -> str:
        return calling_many.get(_compare_path(*(f"{MANY_CALLS}:{one}" for one in arms))).text

    few = section(calling.get(_compare_path(*CALLS_ARMS[:3])).text, "Tool calls")
    mixed, many = page_of(ARM_A, ARM_B, THIRD), page_of(ARM_A, THIRD)
    noted = (
        f'<h2>Tool calls</h2>\n<p class="hint">{CALLS_RULE}</p>\n'
        f'<p class="flag">{charts.SMALL}</p>\n<h3>{CALLS_TITLE}</h3>\n<svg '
    )

    assert (
        bar_classes(section(mixed, "Tool calls"))
        == [
            "bar bar-solid",
            "bar bar-hatch",
        ]
        * 2
    ), "arm-a's and arm-b's"
    assert calls_rows(mixed)[1][3] == "1 of 1", "arm-b's figures stand on one trial, so one task"
    assert few.startswith(noted), "the calling arms stand on two tasks"
    assert section(mixed, "Tool calls").startswith(noted), "arm-b's figures stand on one task"
    assert bar_classes(section(many, "Tool calls")) == [
        "bar bar-solid",
        "bar bar-hatch",
    ], "arm-a alone is plotted"
    assert calls_rows(many)[0][3] == "10 of 10", "arm-a's figures stand on ten trials"
    calls = section(many, "Tool calls")
    assert charts.SMALL not in calls, "the third arm's one task is not plotted: it has no count"
    assert calls.startswith(
        f'<h2>Tool calls</h2>\n<p class="hint">{CALLS_RULE}</p>\n<h3>{CALLS_TITLE}</h3>\n'
        '<svg role="img" '
    )


def test_the_page_holds_the_hatch_pattern_where_only_the_tool_call_bars_are_hatched(
    calling: Site,
) -> None:
    """The pattern a hatched bar is filled with stands on a page whose only hatched bars are
    the tool calls chart's: no bar of the time, token or cost charts is hatched there, and the
    pattern is on the page once all the same."""
    page = calling.get(_compare_path(*CALLS_ARMS[:3])).text

    assert bar_classes(section(page, "Tool calls")) == ["bar bar-solid", "bar bar-hatch"] * 2
    for heading in ("Time", "Tokens", "Cost"):
        assert section(page, heading).count("<svg") == 0, heading
    assert page.count('<pattern id="hatch"') == 1


# --- why a Wilson interval is not defined ------------------------------------------------

WILSON_RULE = "Wilson CI counts passes out of tasks that are each one yes or one no"
THREEFOLD = "threefold-2026-12-11"  # one arm, one task at three epochs: passed, passed, failed
ERRORS = "errors-2026-12-11"  # one arm whose two finished trials were an infra and a grader error
UNWAITING = "unwaiting-2026-12-11"  # an arm of another cohort, its one trial never finished
SPLIT_TWICE = "split-twice-2026-12-12"  # one arm, two tasks that each score between 0 and 1
TWO_SPLIT_ARMS = "two-split-arms-2026-12-13"  # two arms, each with a task scoring between 0 and 1
UNFINISHED = "unfinished-2026-12-12"  # two arms: one passed its task, the other's never finished
EARLY = "github:acme/gone:zzz"  # of SPLIT_TWICE, planned first and sorting after LATE
LATE = "github:acme/gone:aaa"


def wilson_note(page: str) -> str:
    """The note under the table of arms that says why a Wilson interval is not defined, as a
    browser reads it; empty where none stands."""
    found = re.findall(r'<p class="note">(Wilson CI.*?)</p>', rates(page), re.S)
    assert len(found) <= 1, "the page says why once"
    return _text(found[0]) if found else ""


def under_the_table(page: str) -> str:
    """What stands between the end of the table of arms' box and the next heading, as the page
    holds it: a note, or nothing."""
    closed = "</table>\n</div>"
    tail = _after(_after(page, '<table class="pass-rate">'), closed)
    return tail[len(closed) : tail.index("<h2>")].strip()


@pytest.fixture
def folded(charted: Site, tmp_path: Path) -> Site:
    """``charted``, with four finished runs: ``THREEFOLD`` and ``ERRORS``, each of one arm;
    ``SPLIT_TWICE``, of one arm whose two tasks each score between 0 and 1, ``EARLY`` at 1 of 2
    and planned first, ``LATE`` at 2 of 3; and ``UNFINISHED``, of two arms, one that passed its
    task and one whose trial never finished."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=7))) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, config, THREEFOLD, (ARM_A,), status="finished")
        for epoch, outcome in enumerate((Outcome.PASSED, Outcome.PASSED, Outcome.FAILED_TESTS)):
            make_trial(store, THREEFOLD, ARM_A, TASK_ID, outcome, epoch=epoch)
        make_run(store, catalog, config, ERRORS, (ARM_A,), status="finished")
        make_trial(store, ERRORS, ARM_A, TASK_ID, Outcome.INFRA_ERROR)
        make_trial(store, ERRORS, ARM_A, OTHER, Outcome.GRADER_ERROR)
        make_run(store, catalog, config, SPLIT_TWICE, (ARM_A,), status="finished")
        for task, epochs in (
            (EARLY, (Outcome.PASSED, Outcome.FAILED_TESTS)),
            (LATE, (Outcome.PASSED, Outcome.PASSED, Outcome.FAILED_TESTS)),
        ):
            for epoch, outcome in enumerate(epochs):
                make_trial(store, SPLIT_TWICE, ARM_A, task, outcome, epoch=epoch)
        make_run(store, catalog, config, UNFINISHED, (ARM_A, ARM_B), status="finished")
        make_trial(store, UNFINISHED, ARM_A, TASK_ID, Outcome.PASSED)
        make_trial(store, UNFINISHED, ARM_B, TASK_ID, None)
    return charted


def test_under_the_table_each_arm_whose_wilson_is_not_defined_is_named_with_why(
    folded: Site,
) -> None:
    """A Wilson interval is not defined for an arm with a task that scores between 0 and 1 —
    one that passes one epoch of two, or two of three —, for an arm whose run finished no
    trial, and for one with no valid trial. The cell says not defined, and a note under the
    table names each such arm and says which of these it is."""
    chosen = [
        f"{PAIR}:{ARM_A}",
        f"{EPOCHS}:{ARM_A}",
        f"{THREEFOLD}:{ARM_A}",
        f"{PENDING}:{ARM_A}",
        f"{ERRORS}:{ARM_A}",
    ]
    page = folded.get(_compare_path(*chosen)).text

    cells = [one[5] for one in arm_rows(page)]
    assert re.fullmatch(r"\[[0-9.]+%, [0-9.]+%\]", cells[0]), "defined where every task is 0 or 1"
    assert cells[1:] == ["not defined"] * 4, "the cells say no more than they did"
    said = (
        f"{WILSON_RULE}, so it is not defined for "
        f"{EPOCHS}:{ARM_A}: one of its tasks scores 1 of 2; "
        f"{THREEFOLD}:{ARM_A}: one of its tasks scores 2 of 3; "
        f"{PENDING}:{ARM_A}: no finished trial; {ERRORS}:{ARM_A}: no valid trial."
    )
    assert wilson_note(page) == said
    # under the table, the last thing in its section
    assert rates(page).endswith(f'</table>\n</div>\n<p class="note">{said}</p>')


def test_no_note_stands_where_every_arm_s_task_scores_0_or_1(stored: Site) -> None:
    """Where each arm charted has a Wilson interval, nothing under the table speaks of it: the
    column's heading names it, once."""
    page = stored.get(_compare_path(f"{STORED}:{ARM_A}", f"{STORED}:{ARM_B}")).text

    assert all(re.fullmatch(r"\[[0-9.]+%, [0-9.]+%\]", one[5]) for one in arm_rows(page))
    assert wilson_note(page) == ""
    assert page.count("Wilson CI") == 1
    assert under_the_table(page) == ""


def test_an_arm_that_is_not_charted_is_in_no_note(folded: Site, tmp_path: Path) -> None:
    """An arm chosen of another cohort is in the table as not charted and has no Wilson cell,
    though its run finished no trial: a note stands for the charted arm without an interval,
    and names charted arms alone."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=8))) as catalog:
        store = EvalStore(catalog)
        make_run(
            store, catalog, config, UNWAITING, (ARM_A,), status="finished", task_set=OTHER_TASKS
        )
        make_trial(store, UNWAITING, ARM_A, TASK_ID, None)
    page = folded.get(
        _compare_path(f"{PAIR}:{ARM_A}", f"{EPOCHS}:{ARM_A}", f"{UNWAITING}:{ARM_A}")
    ).text

    assert arm_rows(page)[2] == [f"{UNWAITING}:{ARM_A}", UNPLOTTED]
    assert wilson_note(page) == (
        f"{WILSON_RULE}, so it is not defined for {EPOCHS}:{ARM_A}: one of its tasks scores 1 of 2."
    )


def test_where_an_arm_has_two_tasks_that_score_between_the_note_names_the_first_as_sorted(
    folded: Site,
) -> None:
    """An arm with two tasks that each score between 0 and 1, the one planned first sorting
    after the other: the note names the first as task ids are sorted, with that task's own
    passes over its valid trials."""
    page = folded.get(_compare_path(f"{PAIR}:{ARM_A}", f"{SPLIT_TWICE}:{ARM_A}")).text

    assert wilson_note(page) == (
        f"{WILSON_RULE}, so it is not defined for {SPLIT_TWICE}:{ARM_A}: "
        "one of its tasks scores 2 of 3."
    )


def test_an_arm_whose_own_trials_never_finished_is_said_to_have_no_finished_trial(
    folded: Site,
) -> None:
    """An arm of a run whose report stands over its other arm, and whose own trial never
    finished, has no interval as a run that finished no trial has none, and the note says so;
    an arm whose finished trials were all excluded has no valid trial, and it says that."""
    page = folded.get(_compare_path(f"{UNFINISHED}:{ARM_A}", f"{UNFINISHED}:{ARM_B}")).text
    errors = folded.get(_compare_path(f"{UNFINISHED}:{ARM_A}", f"{ERRORS}:{ARM_A}")).text
    (passed, waiting) = arm_rows(page)

    assert re.fullmatch(r"\[[0-9.]+%, [0-9.]+%\]", passed[5]), "it passed its one task"
    assert (waiting[5], waiting[6]) == ("not defined", "0 / 0 / 1")
    assert wilson_note(page) == (
        f"{WILSON_RULE}, so it is not defined for {UNFINISHED}:{ARM_B}: no finished trial."
    )
    assert wilson_note(errors) == (
        f"{WILSON_RULE}, so it is not defined for {ERRORS}:{ARM_A}: no valid trial."
    )


def test_where_arms_of_one_run_split_on_different_tasks_each_is_named_with_its_own(
    folded: Site, tmp_path: Path
) -> None:
    """Two arms of one run, each with a task that scores between 0 and 1, and the tasks not the
    same: each is named with its own task's count, read off its own trials and not off the
    run's."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=9))) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, config, TWO_SPLIT_ARMS, (ARM_A, ARM_B), status="finished")
        for arm, task, epochs in (
            (ARM_A, "github:acme/gone:aaa", (Outcome.PASSED, Outcome.FAILED_TESTS)),
            (ARM_B, "github:acme/gone:bbb", (Outcome.PASSED, Outcome.PASSED, Outcome.FAILED_TESTS)),
        ):
            for epoch, outcome in enumerate(epochs):
                make_trial(store, TWO_SPLIT_ARMS, arm, task, outcome, epoch=epoch)
    page = folded.get(_compare_path(f"{TWO_SPLIT_ARMS}:{ARM_A}", f"{TWO_SPLIT_ARMS}:{ARM_B}")).text

    said = (
        f"{WILSON_RULE}, so it is not defined for {TWO_SPLIT_ARMS}:{ARM_A}: one of its tasks "
        f"scores 1 of 2; {TWO_SPLIT_ARMS}:{ARM_B}: one of its tasks scores 2 of 3."
    )
    assert under_the_table(page) == f'<p class="note">{said}</p>'


def test_where_no_split_task_is_found_the_note_names_none_and_the_page_stands(
    charted: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The report gives an arm no interval and, read again, no task of it scores between 0 and
    1. None of the store's writes can bring that about — a finished trial only adds a valid
    trial, and a requeue touches excluded outcomes alone — and a read-only page must not answer
    500 on it: the page stands, and the note says a task of the arm scores between 0 and 1,
    naming none. Kills the mutants of the reading that give up on no task found."""
    monkeypatch.setattr("assay.web.eval_pages.split_tasks", lambda trials: {})
    page = charted.get(_compare_path(f"{PAIR}:{ARM_A}", f"{EPOCHS}:{ARM_A}"))

    assert page.status == 200
    assert wilson_note(page.text) == (
        f"{WILSON_RULE}, so it is not defined for {EPOCHS}:{ARM_A}: "
        "a task of it scores between 0 and 1."
    )


def test_the_note_escapes_the_run_and_the_arm_it_names(folded: Site, tmp_path: Path) -> None:
    """A run and an arm are named as they were made, and a note is text on a page: a run whose
    id and an arm whose id read as markup are written escaped where the note names them. Kills
    the mutants of the note that write what it says unescaped, and the one that escapes the run
    and not the arm."""
    hostile, hostile_arm = 'run"<x>&', 'arm"<y>'
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=10))) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, config, hostile, (hostile_arm,), status="finished")
        make_trial(store, hostile, hostile_arm, TASK_ID, Outcome.PASSED, epoch=0)
        make_trial(store, hostile, hostile_arm, TASK_ID, Outcome.FAILED_TESTS, epoch=1)
    page = folded.get(_compare_path(f"{hostile}:{hostile_arm}", f"{PAIR}:{ARM_A}"))

    assert page.status == 200
    assert under_the_table(page.text) == (
        '<p class="note">'
        f"{WILSON_RULE}, so it is not defined for run&quot;&lt;x&gt;&amp;:arm&quot;&lt;y&gt;: "
        "one of its tasks scores 1 of 2.</p>"
    )
