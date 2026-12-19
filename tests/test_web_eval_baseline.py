"""What the eval pages say of a human baseline: the badge in the list of runs, the
scorecard on the run's page with its `Human` column, the picker that offers the newest
matching baseline's arm, the trends that leave the baselines out and say so, and the
baseline's own page."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from test_web_app import Site
from test_web_eval_pages import ARM_A, ARM_B, CATALOG, RUN, site

from assay.catalog.store import FileCatalog
from assay.eval.baseline import Entry
from assay.eval.config import load_eval_config
from assay.eval.store import EvalStore
from assay.types import Outcome

# The fixtures are pytest's to find in this module's globals; named here so that is seen.
_FIXTURES = (site,)

LABEL = "a person, under_15_min"
BY = "hana"
BADGE = '<span class="badge badge-human-baseline">human baseline</span>'


def _read_results(entries: list[dict[str, object]]) -> tuple[Entry, ...]:
    from assay.eval.baseline import read_results

    with tempfile.TemporaryDirectory() as held:
        path = Path(held) / "results.json"
        path.write_text(json.dumps({"results": entries}), encoding="utf-8")
        return read_results(path)


def _baseline(tmp_path: Path) -> str:
    """Record a baseline of the site's own task over the site's catalog, and return the
    run's id."""
    from assay.eval.baseline import record_baseline
    from assay.eval.tasks import select_tasks

    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / CATALOG) as catalog:
        return record_baseline(
            EvalStore(catalog),
            catalog,
            config,
            select_tasks(catalog, config),
            _read_results([{"task_id": "github:acme/payments-core:1", "passed": True}]),
            label=LABEL,
            by=BY,
        )


def test_the_runs_list_gives_a_baseline_its_badge(site: Site, tmp_path: Path) -> None:
    baseline = _baseline(tmp_path)

    page = site.get("/eval/").text

    assert BADGE in page
    at = page.index(f'<a href="/eval/run/{baseline}')
    row = page[page.rindex("<tr", 0, at) : page.index("</tr>", at)]
    assert BADGE in row
    _ = RUN


def test_the_run_page_shows_the_scorecard_with_the_human_column(site: Site, tmp_path: Path) -> None:
    baseline = _baseline(tmp_path)

    page = site.get(f"/eval/run/{baseline}").text

    assert "Scorecard" in page
    assert ">human<" in page
    assert LABEL in page


def test_the_picker_offers_the_newest_matching_baseline(site: Site, tmp_path: Path) -> None:
    baseline = _baseline(tmp_path)

    options = site.get("/eval/compare").text

    assert f"{baseline}:human" in options


def test_the_trends_leave_baselines_out_and_say_so(site: Site, tmp_path: Path) -> None:
    from test_web_eval_pages import HASH

    baseline = _baseline(tmp_path)
    cohort = f"{HASH}:{HASH}"

    default = site.get(f"/eval/trends?cohort={cohort}&facet=model&fixed=fake").text
    asked = site.get(f"/eval/trends?cohort={cohort}&facet=model&fixed=fake&baselines=1").text

    assert f"{baseline}: human" not in default
    assert f"{baseline}: human" in asked
    assert "1 baseline" in default
    _ = (ARM_A, ARM_B, Outcome)


def test_the_baseline_page_says_who_recorded_it_and_what_it_holds(
    site: Site, tmp_path: Path
) -> None:
    baseline = _baseline(tmp_path)

    page = site.get(f"/eval/run/{baseline}").text

    assert LABEL in page
    assert BY in page
    assert "1 task" in page
    assert "1 passed" in page
    assert "under_15_min" in page
