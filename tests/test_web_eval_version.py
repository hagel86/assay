"""A harness recorded with no version, as a run's page and the compare page say of it: that it
is unknown, where they wrote its name with nothing after it.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from test_catalog_store import FakeClock
from test_edit_statement import NOW, TASK_ID
from test_web_app import OTHER, Site
from test_web_eval_compare_page import arm_rows
from test_web_eval_pages import (
    ARM_A,
    ARM_B,
    CATALOG,
    _cells,
    _compare_path,
    make_run,
    make_trial,
    site,
)

from assay.catalog.store import FileCatalog
from assay.eval.config import load_eval_config
from assay.eval.store import EvalStore
from assay.types import Outcome

# The fixtures are pytest's to find in this module's globals; named here so that is seen.
_FIXTURES = (site,)

BARE = "bare-2026-12-17"  # a finished run whose harness's version nobody recorded
UNKNOWN = "version unknown"


@pytest.fixture
def unversioned(site: Site, tmp_path: Path) -> Site:
    """``site``, with ``BARE``: two arms over two tasks, its harness of the ``cli`` adapter
    recorded with no version."""
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW + timedelta(days=4))) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, config, BARE, (ARM_A, ARM_B), status="finished")
        make_trial(store, BARE, ARM_A, TASK_ID, Outcome.PASSED)
        make_trial(store, BARE, ARM_A, OTHER, Outcome.FAILED_TESTS)
        make_trial(store, BARE, ARM_B, TASK_ID, Outcome.FAILED_TESTS)
        with catalog.transaction() as conn:
            conn.execute("UPDATE eval_arms SET harness_version = '' WHERE run_id = ?", (BARE,))
    return site


def test_a_run_s_page_names_a_harness_whose_version_nobody_recorded_and_says_it_is_unknown(
    unversioned: Site,
) -> None:
    rows = {
        cells[0]: cells
        for cells in _cells(unversioned.get(f"/eval/run/{BARE}").text, "<h2>Arms</h2>")
    }

    assert [rows[ARM_A][1], rows[ARM_B][1]] == [f"fake {UNKNOWN}"] * 2


def test_the_compare_page_says_a_harness_s_version_is_unknown_where_none_was_recorded(
    unversioned: Site,
) -> None:
    page = unversioned.get(_compare_path(f"{BARE}:{ARM_A}", f"{BARE}:{ARM_B}")).text

    (first, second) = arm_rows(page)

    assert (first[1], second[1]) == ("m1", "m2"), "their models, as before"
    assert [one[2] for one in (first, second)] == [f"fake {UNKNOWN}"] * 2
