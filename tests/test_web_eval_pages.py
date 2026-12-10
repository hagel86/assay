"""The eval pages of the local review app (`assay web --eval-config FILE`).

The pages are read-only, over the catalog the eval config names, and the real server answers
them as it answers the review pages. The eval runs are built over the review catalog's own
items, so a trial's task is a record whose statement can be edited after the run; no agent
runs, no container starts, and nothing is written by a page.
"""

from __future__ import annotations

import io
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
import yaml
from test_catalog_store import FakeClock
from test_collect_cli import source_entry
from test_edit_statement import CLEAN, NOW, TASK_ID
from test_review import write_config
from test_web_app import OTHER, TOKEN, TOKEN_ENV, Site, build, flat, served

from assay.catalog.store import FileCatalog
from assay.config import load_config
from assay.eval.adapters.base import ReplayEvent
from assay.eval.config import load_eval_config
from assay.eval.replay import store_transcript
from assay.eval.run import run_compare, run_report
from assay.eval.store import EvalArm, EvalStore, EvalTrial
from assay.eval.types import EvalConfig, ReplaySpec, canonical_json
from assay.review import queue
from assay.types import Outcome
from assay.web.app import WebApp

CATALOG = "catalog"
HASH = "sha256:" + "a" * 64
RUN = "night-2026-12-09"  # two arms and five trials: finished ones of every kind, one pending
DAY = "day-2026-12-08"  # one arm, one passed trial, finished, nothing kept to read again
ARM_A, ARM_B = "arm-a", "arm-b"
NO_RECORD = "github:acme/gone:1"  # a task that is no record in the catalog
SCRIPT = "<script>alert(1)</script>"
PATCH = (
    "diff --git a/src/pay.py b/src/pay.py\n"
    "--- a/src/pay.py\n"
    "+++ b/src/pay.py\n"
    "@@ -1,3 +1,3 @@\n"
    " def retry():\n"
    "-    return 1\n"
    f"+    return 2 {SCRIPT}\n"
)
GRADE_LOG = f"collected 12 items\n10 passed, 2 failed {SCRIPT}\n"
GRADER_ERROR = f"no pytest-json report was found in the log {SCRIPT}\n"
AGENT_ERROR = f"the sandbox could not be started: {SCRIPT}\n"
STDOUT = f"cloned the tree {SCRIPT}\n"
EVENTS = (
    ReplayEvent(seq=1, kind="tool", text="cat src/pay.py"),
    ReplayEvent(seq=2, kind="assistant", text=f"The retry needs a cap. {SCRIPT}"),
)


def write_eval_config(root: Path) -> Path:
    """An assay-eval.yaml whose catalog is the review catalog's."""
    path = root / "assay-eval.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "catalog": f"file://{root / CATALOG}",
                "workdir": str(root / "work"),
                "epochs": 1,
                "stats": {"bootstrap": 50},
                "budget": {"max_trials": 20, "max_wall_hours": 1},
                "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/agent"]}},
                "arms": [
                    {"id": ARM_A, "harness": "fake", "model": "m1"},
                    {"id": ARM_B, "harness": "fake", "model": "m2"},
                ],
            }
        ),
        encoding="utf-8",
    )
    return path


def make_run(
    store: EvalStore,
    catalog: FileCatalog,
    config: EvalConfig,
    run_id: str,
    arms: tuple[str, ...],
    *,
    status: str = "running",
) -> None:
    """A run with an arm for each of ``arms``, storing ``config`` as a run stores its own."""
    store.create_run(
        run_id=run_id,
        config_hash=HASH,
        config_blob=catalog.put_blob(canonical_json(config).encode("utf-8")),
        task_set_hash=HASH,
        prompt_hash=HASH,
        seed=11,
        sandbox_backend="docker",
        budget_json="{}",
        assay_version="0.1.0",
    )
    for number, arm_id in enumerate(arms, start=1):
        store.add_arm(EvalArm(run_id, arm_id, HASH, "fake", "1.0", None, None, f"m{number}", "{}"))
    if status != "running":
        store.set_run_status(run_id, status)


def make_trial(
    store: EvalStore, run_id: str, arm: str, task: str, outcome: Outcome | None, **kept: Any
) -> EvalTrial:
    """The trial of ``task`` at epoch 0 on ``arm``, finished as ``outcome`` says."""
    planned = store.plan_trials(run_id, [(arm, task, 0)])[0]
    if outcome is not None:
        store.finish_trial(planned.trial_id, outcome, **kept)
    return planned


def eval_runs(root: Path, config: EvalConfig) -> None:
    """Two eval runs over the catalog's items, and an edit of TASK_ID's statement after
    both were planned."""
    clock = FakeClock(NOW)
    with FileCatalog(root, clock=clock) as catalog:
        store = EvalStore(catalog)

        def run(run_id: str, arms: tuple[str, ...], **given: Any) -> None:
            make_run(store, catalog, config, run_id, arms, **given)

        def trial(
            run_id: str, arm: str, task: str, outcome: Outcome | None, **kept: Any
        ) -> EvalTrial:
            return make_trial(store, run_id, arm, task, outcome, **kept)

        run(DAY, (ARM_A,), status="finished")
        trial(DAY, ARM_A, TASK_ID, Outcome.PASSED, agent_wall_seconds=3.0)
        clock.advance(timedelta(hours=12))

        run(RUN, (ARM_A, ARM_B))
        passed = trial(
            RUN,
            ARM_A,
            TASK_ID,
            Outcome.PASSED,
            agent_wall_seconds=5.0,
            f2p_passed=2,
            f2p_total=2,
            p2p_passed=7,
            p2p_total=7,
            input_tokens=1200,
            output_tokens=300,
            patch_ref=catalog.put_blob(PATCH.encode("utf-8")),
            grade_log_ref=catalog.put_blob(GRADE_LOG.encode("utf-8")),
        )
        store_transcript(
            store,
            passed.trial_id,
            outcome=Outcome.PASSED,
            stdout=STDOUT,
            stderr="",
            replay=ReplaySpec(),
            events=EVENTS,
        )
        trial(
            RUN,
            ARM_A,
            OTHER,
            Outcome.INFRA_ERROR,
            error_code="sandbox_unavailable",
            agent_log_ref=catalog.put_blob(AGENT_ERROR.encode("utf-8")),
        )
        trial(
            RUN,
            ARM_B,
            TASK_ID,
            Outcome.GRADER_ERROR,
            error_code="no_report",
            grade_log_ref=catalog.put_blob(GRADER_ERROR.encode("utf-8")),
        )
        trial(
            RUN,
            ARM_B,
            OTHER,
            Outcome.FAILED_TESTS,
            agent_wall_seconds=7.0,
            patch_ref=catalog.put_blob(PATCH.encode("utf-8")),
        )
        trial(RUN, ARM_A, NO_RECORD, None)

        queue.edit_statement(
            catalog, TASK_ID, reviewer="hana", reason="it showed the fix", text=CLEAN
        )


def review_app(root: Path, eval_config: EvalConfig | None) -> WebApp:
    """The app over the review config of ``test_web_app``, with an eval config or without."""
    entry = source_entry("payments-core", "acme/payments-core")
    entry["auth"] = {"method": "token", "token_env": TOKEN_ENV}
    config = load_config(str(write_config(root, [entry])))
    try:
        return WebApp(config, eval_config=eval_config)
    except TypeError:
        pytest.fail("the app takes no eval config")


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
    """The app over the catalog of ``test_web_app``, serving the eval runs stored in it."""
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    build(tmp_path / CATALOG)
    eval_config = load_eval_config(write_eval_config(tmp_path))
    eval_runs(tmp_path / CATALOG, eval_config)
    with served(review_app(tmp_path, eval_config)) as running:
        yield running


def trial_path(run: str = RUN, arm: str = ARM_A, task: str = TASK_ID, epoch: int = 0) -> str:
    """A trial's path: its run, arm and task each one path segment."""
    task_, arm_, run_ = quote(task, safe=""), quote(arm, safe=""), quote(run, safe="")
    return f"/eval/run/{run_}/trial/{arm_}/{task_}/{epoch}"


def reported(config_path: Path, *arguments: str) -> str:
    """What the eval commands print for ``--json``, as the page is to hold it."""
    out = io.StringIO()
    config = load_eval_config(config_path)
    if arguments[0] == "report":
        run_report(config, arguments[1], as_json=True, stream=out)
    else:
        run_compare(config, list(arguments[1:]), as_json=True, stream=out)
    return out.getvalue()


def digest(root: Path) -> bytes:
    return (root / CATALOG / "catalog.sqlite").read_bytes()


# --- what there is, and what is refused ----------------------------------------------------------


def test_without_an_eval_config_there_are_no_eval_pages(tmp_path: Path) -> None:
    with served(review_app(tmp_path, None)) as plain:
        queue_page = plain.get("/")
        reply = plain.get("/eval/")

    assert '<a href="/eval/">' not in queue_page.text
    assert reply.status == 404
    assert "No eval config was given: start the app with --eval-config FILE." in reply.text


def test_the_queue_links_to_the_eval_pages_and_they_list_the_runs(site: Site) -> None:
    assert '<a href="/eval/">Eval runs</a>' in flat(site.get("/").text)
    page = site.get("/eval/")

    assert page.status == 200
    body = page.text
    assert '<a href="/">Review queue</a>' in flat(body)
    assert '<a href="/eval/compare">Compare arms</a>' in flat(body)
    table = body[body.index("<tbody>") + len("<tbody>\n") :]
    rows = table[: table.index("</tbody>")].rstrip("\n")
    assert rows == (
        '<tr><td><a href="/eval/run/night-2026-12-09">night-2026-12-09</a></td>'
        "<td>running</td><td>arm-a (m1), arm-b (m2)</td>"
        "<td>5 trials: 1 failed_tests, 1 grader_error, 1 infra_error, 1 passed; "
        "1 pending</td></tr>\n"
        '<tr><td><a href="/eval/run/day-2026-12-08">day-2026-12-08</a></td><td>finished</td>'
        "<td>arm-a (m1)</td><td>1 trial: 1 passed</td></tr>"
    )


def test_a_catalog_with_no_run_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    build(tmp_path / CATALOG)
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    eval_config = load_eval_config(write_eval_config(tmp_path))
    with served(review_app(tmp_path, eval_config)) as empty:
        reply = empty.get("/eval/")

    assert reply.status == 200
    assert "<p>No eval run is stored in the catalog.</p>" in reply.text


@pytest.mark.parametrize("path", ["/eval/", f"/eval/run/{RUN}", trial_path(), "/eval/compare"])
def test_every_eval_page_refuses_a_post_and_writes_nothing(
    site: Site, tmp_path: Path, path: str
) -> None:
    before = digest(tmp_path)

    for origin in ("same", ""):
        reply = site.post(path, {"reviewer": "hana"}, origin=origin)

        assert reply.status == 405, (path, origin)
        assert reply.headers.get("allow") == "GET"
        assert "These pages are read-only" in reply.text
        assert "night-2026-12-09" not in reply.text
    assert digest(tmp_path) == before
