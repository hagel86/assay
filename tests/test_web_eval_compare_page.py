"""The compare page of the eval pages (`/eval/compare`): the arms its form offers, what it
refuses, and where the numbers it holds come from."""

from __future__ import annotations

import html
import json
import re
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlencode

import pytest
from test_catalog_store import FakeClock
from test_edit_statement import NOW, TASK_ID
from test_web_app import OTHER, Site, shown
from test_web_eval_pages import (
    ARM_A,
    ARM_B,
    CATALOG,
    PAIR,
    RUN,
    THREE,
    _after,
    _block,
    _compare_path,
    _interval,
    _text,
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
    # and nothing else stands where it would: the comparison follows the pairs' table itself
    assert "</table>\n</div>\n<h2>Comparison</h2>" in page.text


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
