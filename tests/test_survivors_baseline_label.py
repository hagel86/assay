"""The recorder obeys the label's rules through its own clause, and the scorecard cell
says a fractional or a boundary rate as the mean with its percent.

A record without a recorder stores ``by`` none even when the config holds a known secret
(``x_record_baseline__mutmut_10``); the recorder takes 500 characters and refuses 501
(``x_record_baseline__mutmut_48``); DEL and the C1 controls are refused by the recorder's
own one-line rule and not only by the label's (``x_record_baseline__mutmut_50``,
``x_record_baseline__mutmut_55``, ``x_record_baseline__mutmut_56``,
``x_record_baseline__mutmut_58``); a no-break space and a capital X are plain text
(``x_record_baseline__mutmut_59``, ``x_record_baseline__mutmut_61``); a rate exactly 1e-9
from the whole fraction it rounds to is said as the mean
(``xǁScorecardCellǁpass_rate_text__mutmut_11``), and so is a fractional one
(``xǁScorecardCellǁpass_rate_text__mutmut_15``, ``xǁScorecardCellǁpass_rate_text__mutmut_16``).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_catalog_store import FakeClock, make_record

from assay.catalog.store import FileCatalog
from assay.eval.baseline import BaselineError, read_record, read_results, record_baseline
from assay.eval.config import parse_eval_config
from assay.eval.report import ScorecardCell, build_report, render_text
from assay.eval.store import EvalArm, EvalStore
from assay.eval.tasks import select_tasks, task_set_hash
from assay.types import Outcome

HASH = "sha256:" + "a" * 64
NOW = datetime(2026, 12, 19, 9, 0, tzinfo=UTC)
LABEL = "a person"
TASK = "github:acme/repo:101"
# A fake token of the tests: spelled as the neighbouring tests spell theirs.
TOKEN_ENV = "ASSAY_BASELINE_RECORDER_TOKEN_OF_THE_TEST"
TOKEN = "sk-" + "0123456789abcdef" * 2

REFUSED_RECORDER = r"^say a recorder that is one line of at most 500 characters$"


def _doc(cat_dir: Path, *, with_cred: bool = False) -> dict[str, Any]:
    """The eval config over ``cat_dir``, with a credential that reads its value from
    ``TOKEN_ENV`` when ``with_cred`` stands."""
    doc: dict[str, Any] = {
        "schema_version": 1,
        "catalog": f"file://{cat_dir}",
        "workdir": "/tmp/assay-survivors-baseline-work",
        "epochs": 1,
        "stats": {"bootstrap": 50},
        "budget": {"max_trials": 200, "max_wall_hours": 1},
        "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/agent"]}},
        "arms": [{"id": "arm-a", "harness": "fake", "model": "m1"}],
    }
    if with_cred:
        doc["budget"].update(max_tokens=1_000_000, max_tokens_per_trial=100_000)
        doc["credentials"] = {
            "sub": {
                "env_var": "CLAUDE_CODE_OAUTH_TOKEN",
                "hosts": ["api.example.com"],
                "source_env": TOKEN_ENV,
            }
        }
    return doc


def _seed(tmp_path: Path, *, with_cred: bool = False, tasks: int = 1) -> Path:
    """A catalog of admitted tasks and the eval config over it, written beside it."""
    cat_dir = tmp_path / "cat"
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        ref = cat.put_blob(b"payload")
        for number in range(tasks):
            cat.upsert_unique_record(
                make_record(
                    f"github:acme/repo:{101 + number}",
                    "src1",
                    tenant="default",
                    visibility="public",
                    problem_statement_ref=ref,
                    test_patch_ref=ref,
                )
            )
    (tmp_path / "assay-eval.yaml").write_text(
        yaml.safe_dump(_doc(cat_dir, with_cred=with_cred)), encoding="utf-8"
    )
    return cat_dir


def _config(tmp_path: Path) -> Any:
    """The config the seed wrote."""
    return parse_eval_config(yaml.safe_load((tmp_path / "assay-eval.yaml").read_text()))


def _record(tmp_path: Path, cat_dir: Path, *, label: str, by: str | None) -> str:
    """One task's results recorded under the seed's config with ``label`` and ``by``, the
    run's id — the function the ``assay eval baseline record`` command calls."""
    path = tmp_path / "results.json"
    path.write_text(json.dumps({"results": [{"task_id": TASK, "passed": True}]}), encoding="utf-8")
    entries = read_results(path)
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        return record_baseline(
            EvalStore(cat),
            cat,
            _config(tmp_path),
            select_tasks(cat, _config(tmp_path)),
            entries,
            label=label,
            by=by,
        )


def _stored_by(tmp_path: Path, cat_dir: Path, run_id: str) -> Any:
    """The recorder the run carries, read back the way the commands read it."""
    with FileCatalog(cat_dir) as cat:
        run = EvalStore(cat).get_run(run_id)
        assert run is not None
        return read_record(run_id, run.baseline_json)["by"]


def test_a_record_with_no_recorder_keeps_by_none_when_a_secret_is_known(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A record without a recorder stores ``by`` as none, read back as none — the scrub
    of the config's known secrets is offered strings only, never the none.

    Kills assay.eval.baseline.x_record_baseline__mutmut_10.
    """
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    cat_dir = _seed(tmp_path, with_cred=True)
    run_id = _record(tmp_path, cat_dir, label=LABEL, by=None)
    assert _stored_by(tmp_path, cat_dir, run_id) is None


def test_a_recorder_of_the_bound_itself_is_recorded_and_one_over_is_refused(
    tmp_path: Path,
) -> None:
    """The recorder's bound is the label's: 500 characters are recorded whole and read
    back whole, and 501 refuse the record before anything is written.

    Kills assay.eval.baseline.x_record_baseline__mutmut_48.
    """
    cat_dir = _seed(tmp_path)
    run_id = _record(tmp_path, cat_dir, label=LABEL, by="a" * 500)
    assert _stored_by(tmp_path, cat_dir, run_id) == "a" * 500
    with pytest.raises(BaselineError, match=REFUSED_RECORDER):
        _record(tmp_path, cat_dir, label=LABEL, by="a" * 501)


@pytest.mark.parametrize(
    "by",
    ["a\x7fb", "a\x9fb"],
    ids=["del", "c1-159"],
)
def test_a_recorder_holding_del_or_a_c1_control_is_refused_by_the_one_line_rule(
    tmp_path: Path, by: str
) -> None:
    """DEL and the C1 control at 159 are refused by the recorder's own one-line rule —
    not by the label's clause, which never sees the recorder.

    Kills assay.eval.baseline.x_record_baseline__mutmut_50,
    assay.eval.baseline.x_record_baseline__mutmut_55,
    assay.eval.baseline.x_record_baseline__mutmut_56,
    assay.eval.baseline.x_record_baseline__mutmut_58.
    """
    cat_dir = _seed(tmp_path)
    with pytest.raises(BaselineError, match=REFUSED_RECORDER):
        _record(tmp_path, cat_dir, label=LABEL, by=by)


@pytest.mark.parametrize(
    "by",
    ["a\xa0b", "xXx"],
    ids=["nbsp", "capital-x"],
)
def test_a_recorder_of_a_no_break_space_or_a_capital_x_is_plain_text(
    tmp_path: Path, by: str
) -> None:
    """A no-break space inside the line and a capital X are letters of a recorder, not
    controls: the record takes them and reads them back as they were given.

    Kills assay.eval.baseline.x_record_baseline__mutmut_59,
    assay.eval.baseline.x_record_baseline__mutmut_61.
    """
    cat_dir = _seed(tmp_path)
    run_id = _record(tmp_path, cat_dir, label=LABEL, by=by)
    assert _stored_by(tmp_path, cat_dir, run_id) == by


def test_a_rate_on_the_1e9_boundary_is_said_as_the_mean_not_as_a_whole_count() -> None:
    """A rate of 1e-9 over eight tasks rounds to the whole count 0 of 8, and
    ``abs(0 / 8 - 1e-9)`` is exactly 1e-9 — not less than it — so the cell says the mean
    with its decimals, as it does for every rate the whole count would contradict.

    Kills assay.eval.report.xǁScorecardCellǁpass_rate_text__mutmut_11.
    """
    cell = ScorecardCell(
        arm_id="arm-x",
        n=8,
        pass_rate=1e-9,
        ci=None,
        crash_adjusted=None,
        regressions=0,
        median_working=None,
        tokens=None,
        cost=None,
        tool_calls=None,
    )
    assert cell.pass_rate_text() == "mean 1e-09 of 1 over 8 tasks = 0.0%"


def test_a_fractional_cell_says_the_mean_of_one_and_the_percent(tmp_path: Path) -> None:
    """An arm that passes one of its three epochs on each of four tasks scores 1/3 a
    task: the scorecard says the mean with its decimals and the percent beside it, not a
    count of whole tasks that would contradict the rate.

    Kills assay.eval.report.xǁScorecardCellǁpass_rate_text__mutmut_15,
    assay.eval.report.xǁScorecardCellǁpass_rate_text__mutmut_16.
    """
    cat_dir = _seed(tmp_path, tasks=4)
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        config = _config(tmp_path)
        selection = select_tasks(cat, config)
        tasks = [one.task_id for one in selection.tasks]
        assert len(tasks) == 4
        store = EvalStore(cat)
        store.create_run(
            run_id="frac-run",
            config_hash=HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash=task_set_hash(selection.tasks),
            prompt_hash=HASH,
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        store.add_arm(EvalArm("frac-run", "arm-f", HASH, "fake", "1.0", None, None, "m1", "{}"))
        planned = store.plan_trials(
            "frac-run", [("arm-f", one, epoch) for one in tasks for epoch in range(3)]
        )
        # Every task passes its first of three epochs: a score of 1/3 a task.
        for number, trial in enumerate(planned):
            store.finish_trial(
                trial.trial_id, Outcome.PASSED if number % 3 == 0 else Outcome.FAILED_TESTS
            )
        store.set_run_status("frac-run", "finished")
        report = build_report(store, "frac-run", catalog=cat, config=config, baseline=False)
    said = render_text(report)
    assert "arm-f: pass mean 0.333 of 1 over 4 tasks = 33.3% " in said
