"""What the eval pages say of a human baseline: the badge in the list of runs, the
scorecard on the run's page with its `Human` column, the picker that offers the newest
matching baseline's arm, the trends that leave the baselines out and say so, and the
baseline's own page."""

from __future__ import annotations

import json
import tempfile
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_catalog_store import FakeClock
from test_edit_statement import NOW, TASK_ID
from test_web_app import Site, served

from assay.catalog.records import (
    AdmissionStatus,
    Difficulty,
    EnvironmentRef,
    GateResults,
    SourceInfo,
    TaskRecord,
    TrackerInfo,
    Watermark,
)
from assay.catalog.store import FileCatalog
from assay.eval.baseline import Entry, record_baseline
from assay.eval.config import load_eval_config
from assay.eval.store import EvalArm, EvalStore
from assay.eval.tasks import Selection
from assay.types import Outcome

CATALOG = "catalog"
HASH = "sha256:" + "a" * 64


def _hash(text: str) -> str:
    """A content hash the record validator accepts."""
    import hashlib

    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


AGENT = "agent-2026-12-19"
LABEL = "a person, under_15_min"
BY = "hana"
BADGE = '<span class="badge badge-human-baseline">human baseline</span>'
TASK_SET = "sha256:" + "c" * 64


def _write_eval_config(root: Path, catalog: Path) -> Path:
    document: dict[str, Any] = {
        "schema_version": 1,
        "catalog": f"file://{catalog}",
        "workdir": str(root / "work"),
        "epochs": 1,
        "stats": {"bootstrap": 50},
        "budget": {"max_trials": 20, "max_wall_hours": 1},
        "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/agent"]}},
        "arms": [
            {"id": "arm-a", "harness": "fake", "model": "m1"},
            {"id": "arm-b", "harness": "fake", "model": "m2"},
        ],
    }
    path = root / "assay-eval.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    return path


def _seed_task(catalog: FileCatalog, task_id: str, bucket: str) -> None:
    now = NOW
    ref = catalog.put_blob(b"payload")
    catalog.upsert_unique_record(
        TaskRecord(
            task_id=task_id,
            content_hash=_hash(task_id),
            source=SourceInfo(
                source_id="src1",
                provider="github",
                host="github.com",
                owner="acme",
                repo="payments-core",
                pull_id=1,
                base_commit="1" * 40,
                merge_commit="2" * 40,
                created_at=now,
                merged_at=now,
                first_commit_at=now,
            ),
            tracker=TrackerInfo("none", "", None, None, "pull_request", ()),
            environment=EnvironmentRef("e1", HASH, None, ("pytest",), "pytest_json"),
            problem_statement_ref=ref,
            hints_ref=None,
            test_patch_ref=ref,
            gold_patch_ref=ref,
            fail_to_pass=("tests/test_a.py::test_one",),
            pass_to_pass=("tests/test_a.py::test_two",),
            difficulty=Difficulty("s", bucket, 15, "estimated"),
            gates=GateResults(True, True, 3, "not_run", (), 0),
            admission_status=AdmissionStatus.ADMITTED,
            rejection_code=None,
            tenant="default",
            visibility="public",
            source_status="active",
            collector_version="0.1.0",
            config_hash=HASH,
            canary_id=catalog.canary_id,
            watermark=Watermark(now, 1),
            flake_runs=3,
            collected_at=now,
            updated_at=now,
        )
    )


def _selection(config_path: Path) -> Selection:
    from assay.eval.tasks import select_tasks

    with FileCatalog(config_path.parent / CATALOG) as catalog:
        return select_tasks(catalog, load_eval_config(config_path))


@pytest.fixture
def baseline_site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[Site]:
    """The app over a catalog holding one admitted task, an agent run of one arm over it,
    and a baseline of the same task recorded from the config."""
    config_path = _write_eval_config(tmp_path, tmp_path / CATALOG)
    with FileCatalog(tmp_path / CATALOG, clock=FakeClock(NOW)) as catalog:
        _seed_task(catalog, TASK_ID, "under_15_min")
        config = load_eval_config(config_path)
        store = EvalStore(catalog)
        from assay.eval.tasks import task_set_hash
        from assay.eval.types import prompt_hash

        store.create_run(
            run_id=AGENT,
            config_hash=HASH,
            config_blob=catalog.put_blob(b"{}"),
            task_set_hash=task_set_hash(_selection(config_path).tasks),
            prompt_hash=prompt_hash(config.prompt),
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        store.add_arm(EvalArm(AGENT, "arm-a", HASH, "fake", "1.0", None, None, "m1", "{}"))
        (trial,) = store.plan_trials(AGENT, [("arm-a", TASK_ID, 0)])
        store.finish_trial(trial.trial_id, Outcome.PASSED, agent_wall_seconds=30.0)
        store.set_run_status(AGENT, "finished")
        record_baseline(
            store,
            catalog,
            config,
            _selection(config_path),
            (Entry(task_id=TASK_ID, passed=True, active_seconds=60.0),),
            label=LABEL,
            by=BY,
        )
    from test_web_eval_pages import review_app

    with served(review_app(tmp_path, load_eval_config(config_path))) as running:
        _ = monkeypatch
        yield running


def _baseline_id(tmp_path: Path) -> str:
    with FileCatalog(tmp_path / CATALOG) as catalog:
        (run,) = [one for one in EvalStore(catalog).list_runs() if one.baseline_json]
        return run.run_id


def _read_results(entries: list[dict[str, object]]) -> tuple[Entry, ...]:
    from assay.eval.baseline import read_results

    with tempfile.TemporaryDirectory() as held:
        path = Path(held) / "results.json"
        path.write_text(json.dumps({"results": entries}), encoding="utf-8")
        return read_results(path)


_ = _read_results


def test_the_runs_list_gives_a_baseline_its_badge(baseline_site: Site, tmp_path: Path) -> None:
    baseline = _baseline_id(tmp_path)

    page = baseline_site.get("/eval/").text

    at = page.index(f'<a href="/eval/run/{baseline}')
    row = page[page.rindex("<tr", 0, at) : page.index("</tr>", at)]
    assert BADGE in row
    at = page.index(f'<a href="/eval/run/{AGENT}')
    other = page[page.rindex("<tr", 0, at) : page.index("</tr>", at)]
    assert BADGE not in other


def test_the_run_page_shows_the_scorecard_with_the_human_column(
    baseline_site: Site, tmp_path: Path
) -> None:
    baseline = _baseline_id(tmp_path)

    page = baseline_site.get(f"/eval/run/{AGENT}").text

    assert "Scorecard" in page
    assert ">human<" in page
    page = baseline_site.get(f"/eval/run/{baseline}").text
    assert LABEL in page and BY in page
    assert "under_15_min" in page


def test_the_picker_offers_the_newest_matching_baseline(
    baseline_site: Site, tmp_path: Path
) -> None:
    baseline = _baseline_id(tmp_path)

    options = baseline_site.get("/eval/compare").text

    assert f"{baseline}:human" in options


def test_the_trends_leave_baselines_out_and_say_so(baseline_site: Site, tmp_path: Path) -> None:
    from assay.eval.tasks import task_set_hash
    from assay.eval.types import prompt_hash

    baseline = _baseline_id(tmp_path)
    cohort = (
        f"{task_set_hash(_selection(tmp_path / 'assay-eval.yaml').tasks)}:"
        f"{prompt_hash(load_eval_config(tmp_path / 'assay-eval.yaml').prompt)}"
    )

    default = baseline_site.get(f"/eval/trends?cohort={cohort}&facet=model&fixed=fake").text
    asked = baseline_site.get(
        f"/eval/trends?cohort={cohort}&facet=model&fixed=fake&baselines=1"
    ).text

    assert f"{baseline}: human" not in default
    assert f"{baseline}: human" in asked
    assert "1 baseline of this cohort is left out" in default


def test_the_baseline_page_says_who_recorded_it_and_what_it_holds(
    baseline_site: Site, tmp_path: Path
) -> None:
    baseline = _baseline_id(tmp_path)

    page = baseline_site.get(f"/eval/run/{baseline}").text

    assert LABEL in page
    assert BY in page
    assert "under_15_min" in page


# The agent run's page, line by line, over the fixture's one task passed by both sides: the
# arm worked 30.0s and the person 60.0s, so each cell is a hand-checked value — one of one,
# the bootstrap's degenerate interval, the ratio 30/60 — and every word of the table stands
# where it stands.
_SCORECARD_LINES = (
    '<h2 id="scorecard">Scorecard</h2>',
    "<table>",
    '<thead><tr><th scope="col">Suite</th><th scope="col">Arm</th><th scope="col">Pass</th>',
    '<th scope="col">CI</th><th scope="col">Crash-adjusted</th><th scope="col">Regressions</th>',
    '<th scope="col">Working</th><th scope="col">Tokens</th><th scope="col">Cost</th>',
    '<th scope="col">Tool calls</th></tr></thead>',
    "<tbody>",
    '<tr><th scope="row">all</th><td>arm-a</td><td class="num">1 of 1 = 100.0%</td>'
    '<td class="num">[100.0%, 100.0%]</td><td class="num">100.0%</td><td class="num">0</td>'
    '<td class="num">30.00s</td><td class="num">NA</td><td class="num">NA</td>'
    '<td class="num">NA</td></tr>',
    '<tr><th scope="row">all</th><td>human</td><td class="num">1 of 1 = 100.0%</td>'
    '<td class="num">[100.0%, 100.0%]</td><td class="num">100.0%</td><td class="num">0</td>'
    '<td class="num">60.00s</td><td class="num">NA</td><td class="num">NA</td>'
    '<td class="num">NA</td></tr>',
    '<tr><th scope="row">under_15_min</th><td>arm-a</td><td class="num">1 of 1 = 100.0%</td>'
    '<td class="num">[100.0%, 100.0%]</td><td class="num">100.0%</td><td class="num">0</td>'
    '<td class="num">30.00s</td><td class="num">NA</td><td class="num">NA</td>'
    '<td class="num">NA</td></tr>',
    '<tr><th scope="row">under_15_min</th><td>human</td><td class="num">1 of 1 = 100.0%</td>'
    '<td class="num">[100.0%, 100.0%]</td><td class="num">100.0%</td><td class="num">0</td>'
    '<td class="num">60.00s</td><td class="num">NA</td><td class="num">NA</td>'
    '<td class="num">NA</td></tr>',
    "</tbody>",
    "</table>",
    '<tr><th scope="row">all</th><td>arm-a vs human</td><td class="num">+0.0 points</td>'
    '<td class="num">[0.0%, 0.0%]</td><td class="num">tie</td>'
    '<td class="num">time ratio 0.5000</td></tr>',
    '<tr><th scope="row">under_15_min</th><td>arm-a vs human</td>'
    '<td class="num">+0.0 points</td><td class="num">[0.0%, 0.0%]</td><td class="num">tie</td>'
    '<td class="num">time ratio 0.5000</td></tr>',
    "",
    "",
)

# The baseline's own page: the line that says it is one, the facts of the record, and the
# per-tier rate — the same words the piece spells.
_BASELINE_BLOCK = (
    '<p class="warning">This run is a human baseline.</p>',
    "<dl>",
    "<dt>Label</dt><dd>a person, under_15_min</dd>",
    "<dt>Recorded by</dt><dd>hana</dd>",
    "<dt>Recorded at</dt><dd>2026-12-10T09:00:00+00:00</dd>",
    "<dt>Tasks</dt><dd>1</dd>",
    "<dt>Passed</dt><dd>1</dd>",
    "</dl>",
    '<table><thead><tr><th scope="col">Tier</th><th scope="col">Pass@1</th></tr></thead>',
    '<tr><th scope="row">under_15_min</th><td class="num">100.0%</td></tr>',
    "</table>",
)


def test_the_run_page_holds_the_scorecard_line_by_line(baseline_site: Site) -> None:
    page = baseline_site.get("/eval/run/" + AGENT).text
    at = page.index('<h2 id="scorecard">')
    said = page[at : page.index("</main>", at)]
    assert said.splitlines() == list(_SCORECARD_LINES), said


def test_the_baseline_page_holds_the_record_line_by_line(
    baseline_site: Site, tmp_path: Path
) -> None:
    baseline = _baseline_id(tmp_path)

    page = baseline_site.get(f"/eval/run/{baseline}").text

    at = page.index('<p class="warning">This run is a human baseline.</p>')
    said = page[at : page.index("</table>", at) + len("</table>")]
    assert said.splitlines() == list(_BASELINE_BLOCK), said
