"""How the eval pages are laid out, as the app serves them.

A run's arms table says an arm's cost with a figure to a line, and the note of a cut-off on a
line of its own. The style sheet lets a chart take more of the page, lets the headings of a
compare page's table of arms wrap where the columns do not fit, and of no other table of its
class, keeps a table's box tall enough for a row to stand clear of the heading that stays, and
under a narrow window gives the arms table's tokens and cost the room their figures need. A
test reads the sheet as a browser does, in a window of one width or another; what the browser
makes of it is said where each rule was made.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from test_edit_statement import TASK_ID
from test_eval_cost import _result, _stream
from test_web_app import TOKEN, TOKEN_ENV, Site, _declarations, _value, build, flat, served
from test_web_eval_pages import (
    ARM_A,
    ARM_B,
    CATALOG,
    RUN,
    _compare_path,
    make_run,
    make_trial,
    review_app,
    site,
    write_eval_config,
)

from assay.catalog.store import FileCatalog
from assay.eval.config import load_eval_config
from assay.eval.store import EvalStore
from assay.types import Outcome
from assay.web.app import WebApp

# The fixtures are pytest's to find in this module's globals; named here so that is seen.
_FIXTURES = (site,)

PRICED = "priced-2026-12-18"  # a finished run: each trial of arm-a cost what its log says
LINE = " <br>"  # the end of a line inside a cell whose figures stand one to a line
NOTE = f"{LINE}(1 of 2 cut off by the cap; totals are lower bounds)"


def _priced_app(root: Path, monkeypatch: pytest.MonkeyPatch) -> WebApp:
    """The review app over a catalog that holds ``PRICED``: arm-a's two trials cost 0.25 and
    0.45 USD as their harness reported it, the first of them cut off by the token cap; arm-b
    counted no tokens and reported no cost."""
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    build(root / CATALOG)
    eval_config = load_eval_config(write_eval_config(root))
    with FileCatalog(root / CATALOG) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, eval_config, PRICED, (ARM_A, ARM_B), status="finished")
        for task, outcome, cost, cut in (
            (TASK_ID, Outcome.PASSED, 0.25, True),
            ("github:acme/gone:2", Outcome.FAILED_TESTS, 0.45, False),
        ):
            make_trial(
                store,
                PRICED,
                ARM_A,
                task,
                outcome,
                input_tokens=1000,
                output_tokens=100,
                agent_log_ref=catalog.put_blob(_stream(_result(cost))),
                flags=("token_budget_exceeded",) if cut else (),
            )
        make_trial(store, PRICED, ARM_B, TASK_ID, Outcome.PASSED)
    return review_app(root, eval_config)


def _cells_of(page: str, column: int) -> dict[str, str]:
    """Of each arm's row in the table of arms, the markup of one of its cells."""
    rows = [
        re.findall(r"<td[^>]*>(.*?)</td>", row) for row in re.findall(r"<tr>(.*?)</tr>", page, re.S)
    ]
    return {re.sub(r"<[^>]+>", "", cells[0]): cells[column] for cells in rows if len(cells) == 14}


def test_an_arm_s_cost_cell_lays_its_figures_one_to_a_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cost cell of an arm's row says its total, its mean per trial, its mean per passing
    trial and how many trials had a cost, each on a line of its own; read without the line
    breaks it is the sentence it was."""
    with served(_priced_app(tmp_path, monkeypatch)) as running:
        page = flat(running.get(f"/eval/run/{PRICED}").text)

    cost = _cells_of(page, 13)[ARM_A]
    assert cost == (
        f"0.7000 USD total,{LINE}0.3500 per trial,{LINE}0.2500 per passing trial;"
        f"{LINE}2 of 2 trials had a cost{NOTE}"
    )
    assert re.sub(r"<[^>]+>", "", cost) == (
        "0.7000 USD total, 0.3500 per trial, 0.2500 per passing trial; 2 of 2 trials had a cost"
        " (1 of 2 cut off by the cap; totals are lower bounds)"
    )


def test_the_note_of_a_cut_off_stands_on_a_line_of_its_own_beside_an_arm_s_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The note of how many trials the cap cut off stands under an arm's tokens as under its
    cost. An arm that counted nothing has its one word and no note."""
    with served(_priced_app(tmp_path, monkeypatch)) as running:
        page = flat(running.get(f"/eval/run/{PRICED}").text)

    assert _cells_of(page, 11) == {ARM_A: f"2200{NOTE}", ARM_B: "not measured"}
    assert _cells_of(page, 13)[ARM_B] == "not measured"


_MEDIA = re.compile(r"(@media [^{]+)\{((?:[^{}]+\{[^{}]*\})*[^{}]*)\}", re.S)
_REM = 16  # a rem in pixels, as the root's font size names it
# the compare page's table of arms: a pass-rate table with an eighth column, where a run's
# own has seven
_COMPARED = '.pass-rate:has(th:nth-child(8)) th[scope="col"]'


def _served(css: str, width: int) -> str:
    """The style sheet as a browser reads it in a window ``width`` pixels wide: every rule
    outside a media query, and the rules of each query that holds there, each where it stands
    in the sheet — so that of two rules of one weight that both hold, the later still wins."""
    bare = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    kept: list[str] = []
    at = 0
    for found in _MEDIA.finditer(bare):
        kept.append(bare[at : found.start()])
        if _holds(found[1], width):
            kept.append(found[2])
        at = found.end()
    kept.append(bare[at:])
    return "".join(kept)


def _holds(condition: str, width: int) -> bool:
    """Whether the sheet's media query ``condition`` holds in a window ``width`` pixels wide.
    Each that names a width names one edge in rem: a minimum, which holds from the edge up, or
    a maximum, which holds to it. The sheet's one query of another kind is for a dark colour
    scheme, and holds nowhere in the light window the sheet is read in."""
    found = re.fullmatch(r"@media \((min|max)-width: ([0-9.]+)rem\)", condition.strip())
    if found is None:
        assert condition.strip() == "@media (prefers-color-scheme: dark)", condition
        return False
    edge = float(found[2]) * _REM
    return width >= edge if found[1] == "min" else width <= edge


def test_the_sheet_is_read_as_a_browser_reads_it() -> None:
    """Of the reader of the style sheet: a rule outside a query holds in every window, one in a
    query holds where its query does, and of two rules of one weight that both hold the later
    in the sheet wins, whichever query each stands in."""
    sheet = (
        "a { x: outside; }\n"
        "@media (min-width: 30rem) { a { x: wide; } }\n"
        "@media (max-width: 30rem) { a { x: narrow; } c { z: here; } }\n"
        "@media (min-width: 30rem) { a { x: wider; } }\n"
    )
    at = [_served(sheet, width) for width in (400, 480, 1280)]

    assert [_value(_declarations(one, "a"), "x") for one in at] == ["narrow", "wider", "wider"]
    assert [_value(_declarations(one, "c"), "z") for one in at] == ["here", "here", ""]
    assert _declarations(at[0], "a") != _declarations(sheet, "a"), (
        "a query that does not hold is left out"
    )


def test_the_style_sheet_s_rules_for_the_eval_pages_layout(site: Site) -> None:
    """A chart is drawn as wide as the page lets it, to a maximum. The headings of a run's arms
    table wrap in every window, and a scoped heading alone does not. From 30rem up the headings
    of a compare page's table of arms wrap too; the rule names that table by its eighth column,
    and nothing is said of any other table of its class, so a run's table of pass rate per arm
    keeps its headings on one line. Under 30rem no pass-rate table's headings wrap, where the
    table scrolls sideways whatever they do and a heading wrapped would take the room of the
    rows. A run's arms table stands its cells closer together in every window and keeps 11rem
    for its cost column; up to 30rem its tokens and cost columns take 14rem and a table's box is
    60vh tall, where above it the box is 70vh. The sheet is read in windows either side of each
    edge of 30rem, so that a rule moved to another edge is seen."""
    css = site.get("/static/app.css").text
    # 30rem is 480 pixels: the narrow rules hold up to it and the wide ones from it
    narrow = [_served(css, width) for width in (400, 470)]
    edge = _served(css, 480)
    wide = [_served(css, width) for width in (490, 1280)]

    assert _declarations(wide[-1], ".chart") == _declarations(css, ".chart"), "no rule but one"
    for sheet in (*narrow, edge, *wide):
        assert _value(_declarations(sheet, ".chart"), "max-width") == "40rem"
        assert _value(_declarations(sheet, 'th[scope="col"]'), "white-space") == "nowrap"
        assert _value(_declarations(sheet, '.arms th[scope="col"]'), "white-space") == "normal"
        assert _declarations(sheet, '.pass-rate th[scope="col"]') == ""
        for cell in (".arms th", ".arms td"):
            closer = _declarations(sheet, cell)
            assert (_value(closer, "padding-left"), _value(closer, "padding-right")) == (
                "0.5rem",
                "0.5rem",
            )
    for sheet in (edge, *wide):
        assert _value(_declarations(sheet, _COMPARED), "white-space") == "normal"
    for sheet in (*narrow, edge):
        assert _value(_declarations(sheet, ".table-wrap"), "max-height") == "60vh"
        for column in (".arms tr > :nth-child(12)", ".arms tr > :nth-child(14)"):
            assert _value(_declarations(sheet, column), "min-width") == "14rem"
    for sheet in narrow:
        assert _declarations(sheet, _COMPARED) == ""
    for sheet in wide:
        assert _value(_declarations(sheet, ".table-wrap"), "max-height") == "70vh"
        assert _value(_declarations(sheet, ".arms tr > :nth-child(14)"), "min-width") == "11rem"
        assert _declarations(sheet, ".arms tr > :nth-child(12)") == ""


def test_a_compare_page_s_table_of_arms_has_an_eighth_column_and_a_run_s_has_not(
    site: Site,
) -> None:
    """The rule that lets headings wrap names the compare page's table of arms by an eighth
    column: that table has ten, and a run's own table of pass rate per arm has seven, so the
    rule reaches the one and not the other."""
    own = site.get(f"/eval/run/{RUN}").text
    compared = site.get(_compare_path(f"{RUN}:{ARM_A}", f"{RUN}:{ARM_B}")).text

    for page, columns in ((own, 7), (compared, 10)):
        (table,) = re.findall(r'<table class="pass-rate">.*?</table>', page, re.S)
        assert len(re.findall(r'<th scope="col">', table)) == columns
