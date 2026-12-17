"""How the eval pages are laid out, as the app serves them.

A run's arms table says an arm's cost with a figure to a line, and the note of a cut-off on a
line of its own. The style sheet lets a chart take more of the page, lets the headings of a
compare page's table of arms wrap where the columns do not fit, keeps a table's box tall enough
for a row to stand clear of the heading that stays, and under a narrow window gives the arms
table's tokens and cost the room their figures need. A test reads the rules; what a browser
makes of them is said where they were made.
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


def test_the_style_sheet_s_rules_for_the_eval_pages_layout(site: Site) -> None:
    """A chart is drawn as wide as the page lets it, to a maximum; the headings of a compare
    page's table of arms wrap as a run's do, and no other table's; a run's arms table stands
    its cells closer together and keeps room for a figure of its cost on one line; and under a
    narrow window that table's tokens and cost columns take the room their figures need."""
    css = site.get("/static/app.css").text

    assert _value(_declarations(css, ".chart"), "max-width") == "40rem"
    assert _value(_declarations(css, '.pass-rate th[scope="col"]'), "white-space") == "normal"
    assert _value(_declarations(css, 'th[scope="col"]'), "white-space") == "nowrap"
    assert re.findall(r"max-height:\s*([^;]+);", _declarations(css, ".table-wrap")) == [
        "70vh",
        "60vh",
    ]
    for cell in (".arms th", ".arms td"):
        closer = _declarations(css, cell)
        assert (_value(closer, "padding-left"), _value(closer, "padding-right")) == (
            "0.5rem",
            "0.5rem",
        )
    assert _value(_declarations(css, ".arms tr > :nth-child(14)"), "min-width") == "14rem"
    assert _value(_declarations(css, ".arms tr > :nth-child(12)"), "min-width") == "14rem"
