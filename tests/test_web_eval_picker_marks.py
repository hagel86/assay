"""What the picker of a compare page says of each arm: its run, its arm and its model, when the
run was made, how the run stands, and how many of the arm's own trials ended in an infra or a
grader error — the errors a reader comparing arms wants to see before choosing one."""

from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path

from test_catalog_store import FakeClock
from test_edit_statement import NOW, TASK_ID
from test_web_app import Site
from test_web_eval_pages import (
    ARM_A,
    ARM_B,
    CATALOG,
    DAY,
    PAIR,
    RUN,
    make_run,
    make_trial,
    paired,
    site,
)

from assay.catalog.store import FileCatalog
from assay.eval.config import load_eval_config
from assay.eval.store import EvalStore
from assay.types import Outcome

# The fixtures are pytest's to find in this module's globals; named here so that is seen.
_FIXTURES = (paired, site)

INFRA, GRADER, PASSED = Outcome.INFRA_ERROR, Outcome.GRADER_ERROR, Outcome.PASSED
SHAKY = "shaky-2026-12-12"  # two arms: one with two infra errors and a grader error, one sound
HALTED = "halted-2026-12-12"  # a run that was interrupted
BROKEN = "broken-2026-12-12"  # a run that failed
MADE = "2026-12-12 09:00 UTC"  # when the three above were made


def _options(page: str) -> dict[str, str]:
    """The picker's options by their value, each as the text it shows."""
    found = re.findall(
        r'<option value="([^"]*)"(?: selected)?(?: disabled)?>([^<]*)</option>', page
    )
    assert found and len(found) == page.count("<option"), "an option as the picker alone writes one"
    return dict(found)


def _made(
    tmp_path: Path, *runs: tuple[str, tuple[str, ...], str, dict[str, tuple[Outcome, ...]]]
) -> None:
    """Store each of the ``runs`` — its id, its arms, its status and, by arm, how each of its
    trials over TASK_ID ended — through the site's catalog."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=2))) as catalog:
        store = EvalStore(catalog)
        for run_id, arms, status, ended in runs:
            make_run(store, catalog, config, run_id, arms, status=status)
            for arm, outcomes in ended.items():
                for epoch, outcome in enumerate(outcomes):
                    make_trial(store, run_id, arm, TASK_ID, outcome, epoch=epoch)


def test_each_option_says_when_its_run_was_made_and_how_it_stands(paired: Site) -> None:
    """Each option reads its run, its arm and its model, then when the run was made in UTC and
    how it stands; an arm whose trials ended in an infra or a grader error says how many of
    each, and an arm with none says nothing of errors."""
    options = _options(paired.get("/eval/compare").text)

    assert [options[one] for one in (f"{RUN}:{ARM_A}", f"{RUN}:{ARM_B}", f"{DAY}:{ARM_A}")] == [
        f"{RUN}: arm-a (m1) · 2026-12-10 21:00 UTC · running · 1 infra error",
        f"{RUN}: arm-b (m2) · 2026-12-10 21:00 UTC · running · 1 grader error",
        f"{DAY}: arm-a (m1) · 2026-12-10 09:00 UTC · finished",
    ]
    assert [options[one] for one in (f"{PAIR}:{ARM_A}", f"{PAIR}:{ARM_B}")] == [
        f"{PAIR}: arm-a (m1) · 2026-12-08 09:00 UTC · finished",
        f"{PAIR}: arm-b (m2) · 2026-12-08 09:00 UTC · finished",
    ]


def test_an_option_counts_the_errors_of_its_own_arm_only_infra_first(
    paired: Site, tmp_path: Path
) -> None:
    """Two infra errors and one grader error of an arm are counted in its option, infra before
    grader; the other arm of the run, with none, says nothing of errors."""
    _made(
        tmp_path,
        (
            SHAKY,
            (ARM_A, ARM_B),
            "finished",
            {ARM_A: (GRADER, INFRA, PASSED, INFRA), ARM_B: (PASSED,)},
        ),
    )

    options = _options(paired.get("/eval/compare").text)

    assert (
        options[f"{SHAKY}:{ARM_A}"]
        == f"{SHAKY}: arm-a (m1) · {MADE} · finished · 2 infra errors, 1 grader error"
    )
    assert options[f"{SHAKY}:{ARM_B}"] == f"{SHAKY}: arm-b (m2) · {MADE} · finished"


def test_an_option_says_a_run_interrupted_or_failed_as_the_run_stands(
    paired: Site, tmp_path: Path
) -> None:
    """A run that was interrupted and one that failed are said so, where a finished one says
    finished and a running one running."""
    _made(
        tmp_path,
        (HALTED, (ARM_A,), "interrupted", {ARM_A: (PASSED, INFRA)}),
        (BROKEN, (ARM_A,), "failed", {ARM_A: (INFRA,)}),
    )

    options = _options(paired.get("/eval/compare").text)

    assert (
        options[f"{HALTED}:{ARM_A}"]
        == f"{HALTED}: arm-a (m1) · {MADE} · interrupted · 1 infra error"
    )
    assert options[f"{BROKEN}:{ARM_A}"] == f"{BROKEN}: arm-a (m1) · {MADE} · failed · 1 infra error"


def test_the_way_an_arm_pairs_still_follows_its_option(paired: Site, tmp_path: Path) -> None:
    """What an option says of how its arm pairs with the one chosen follows the arm's own
    facts, as it did."""
    _made(tmp_path, (SHAKY, (ARM_A,), "finished", {ARM_A: (INFRA,)}))

    page = paired.get(f"/eval/compare?arm={PAIR}%3A{ARM_A}").text

    assert _options(page)[f"{SHAKY}:{ARM_A}"] == (
        f"{SHAKY}: arm-a (m1) · {MADE} · finished · 1 infra error"
        " — the same tasks, prompt and setup"
    )
