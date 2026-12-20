"""How a human arm pairs: with an agent arm on the task-set hash alone — the prompt hash
and the setup are not compared across it, and the comparison says so — while two human arms,
or a human arm against a run of another task set, are unmatched; and what `assay eval
compare` takes when no arm is named and --no-baseline."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import yaml
from test_catalog_store import FakeClock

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
from assay.eval.compare import compare, render_json
from assay.eval.config import parse_eval_config
from assay.eval.store import EvalArm, EvalStore
from assay.eval.tasks import Selection
from assay.eval.types import EvalConfig
from assay.types import Outcome

HASH = "sha256:" + "a" * 64
OTHER = "sha256:" + "b" * 64


def read_results_file(tmp_path: Path, entries: list[dict[str, object]]) -> tuple[Entry, ...]:
    from assay.eval.baseline import read_results

    path = tmp_path / f"results-{len(entries)}-{entries[0]['passed']}.json"
    path.write_text(json.dumps({"results": entries}), encoding="utf-8")
    return read_results(path)


def _seed(tmp_path: Path, *, agent_prompt: str = HASH) -> Path:
    """A catalog holding one admitted task, an agent run of one arm over it — its prompt
    hash the one given — and a human baseline of the same task, recorded from the config."""
    cat_dir = tmp_path / "cat"
    doc = {
        "schema_version": 1,
        "catalog": f"file://{cat_dir}",
        "workdir": "/tmp/assay-pairing-work",
        "epochs": 1,
        "budget": {"max_trials": 50, "max_wall_hours": 1},
        "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/agent"]}},
        "arms": [{"id": "arm-a", "harness": "fake", "model": "m1"}],
    }
    with FileCatalog(cat_dir, clock=FakeClock(datetime(2026, 12, 19, 9, 0, tzinfo=UTC))) as cat:
        now = datetime(2026, 12, 19, 9, 0, tzinfo=UTC)
        ref = cat.put_blob(b"payload")
        cat.upsert_unique_record(
            TaskRecord(
                task_id="github:acme/repo:201",
                content_hash="sha256:" + "c" * 64,
                source=SourceInfo(
                    source_id="src1",
                    provider="github",
                    host="github.com",
                    owner="acme",
                    repo="repo",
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
                difficulty=Difficulty("s", "under_15_min", 15, "estimated"),
                gates=GateResults(True, True, 3, "not_run", (), 0),
                admission_status=AdmissionStatus.ADMITTED,
                rejection_code=None,
                tenant="default",
                visibility="public",
                source_status="active",
                collector_version="0.1.0",
                config_hash=HASH,
                canary_id=cat.canary_id,
                watermark=Watermark(now, 1),
                flake_runs=3,
                collected_at=now,
                updated_at=now,
            )
        )
        config = parse_eval_config(doc)
        from assay.eval.tasks import select_tasks, task_set_hash

        store = EvalStore(cat)
        store.create_run(
            run_id="agent-run",
            config_hash=HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash=task_set_hash(select_tasks(cat, config).tasks),
            prompt_hash=agent_prompt,
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        store.add_arm(EvalArm("agent-run", "arm-a", HASH, "fake", "1.0", None, None, "m1", "{}"))
        (trial,) = store.plan_trials("agent-run", [("arm-a", "github:acme/repo:201", 0)])
        store.finish_trial(trial.trial_id, Outcome.PASSED)
        store.set_run_status("agent-run", "finished")
        record_baseline(
            store,
            cat,
            config,
            select_tasks(cat, config),
            read_results_file(tmp_path, [{"task_id": "github:acme/repo:201", "passed": False}]),
            label="a person",
        )
    (tmp_path / "assay-eval.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
    return cat_dir


def _human_runs(cat_dir: Path) -> list[str]:
    with FileCatalog(cat_dir) as cat:
        return [run.run_id for run in EvalStore(cat).list_runs() if run.sandbox_backend == "human"]


def _cfg(tmp_path: Path) -> EvalConfig:
    from assay.eval.config import parse_eval_config

    return parse_eval_config(
        yaml.safe_load((tmp_path / "assay-eval.yaml").read_text(encoding="utf-8"))
    )


def test_a_human_arm_pairs_with_an_agent_arm_on_the_task_set_alone(tmp_path: Path) -> None:
    # The agent run holds another prompt template than the config's, and the comparison
    # still ranks the two: a person is given neither the prompt nor the setup.
    cat_dir = _seed(tmp_path, agent_prompt=OTHER)
    (human,) = _human_runs(cat_dir)
    with FileCatalog(cat_dir) as cat:
        (pair,) = [
            one
            for one in compare(
                EvalStore(cat),
                "agent-run:arm-a",
                f"{human}:human",
                catalog=cat,
                config=_cfg(tmp_path),
                include_superseded=True,
            ).comparisons
        ]
    assert pair.unmatched_reason is None
    assert pair.n_tasks == 1


def test_the_comparison_says_the_prompt_and_setup_are_not_compared_across_the_human(
    tmp_path: Path,
) -> None:
    cat_dir = _seed(tmp_path, agent_prompt=OTHER)
    (human,) = _human_runs(cat_dir)
    with FileCatalog(cat_dir) as cat:
        (pair,) = [
            one
            for one in compare(
                EvalStore(cat),
                "agent-run:arm-a",
                f"{human}:human",
                catalog=cat,
                config=_cfg(tmp_path),
                include_superseded=True,
            ).comparisons
        ]
        said = render_json(
            compare(
                EvalStore(cat),
                "agent-run:arm-a",
                f"{human}:human",
                catalog=cat,
                config=_cfg(tmp_path),
                include_superseded=True,
            )
        )
    assert "prompt" not in (pair.unmatched_reason or "")
    carried = json.loads(said)["comparisons"][0]
    assert "not compared" in (carried.get("note") or "")


def test_two_human_arms_are_unmatched(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path)
    with FileCatalog(cat_dir, clock=FakeClock(datetime(2026, 12, 19, 10, 0, tzinfo=UTC))) as cat:
        record_baseline(
            EvalStore(cat),
            cat,
            _cfg(tmp_path),
            _selection_again(cat, tmp_path),
            read_results_file(tmp_path, [{"task_id": "github:acme/repo:201", "passed": True}]),
            label="another person",
        )
    first, second = _human_runs(cat_dir)
    with FileCatalog(cat_dir) as cat:
        (pair,) = [
            one
            for one in compare(
                EvalStore(cat),
                f"{first}:human",
                f"{second}:human",
                catalog=cat,
                config=_cfg(tmp_path),
                include_superseded=True,
            ).comparisons
        ]
    assert pair.verdict == "unmatched"
    assert "two human arms" in (pair.unmatched_reason or "")


def _selection_again(cat: FileCatalog, tmp_path: Path) -> Selection:
    from assay.eval.tasks import select_tasks

    return select_tasks(cat, _cfg(tmp_path))


def test_a_human_arm_against_another_task_set_is_unmatched(tmp_path: Path) -> None:
    # An agent run whose task set is not the baseline's is not ranked with it.
    cat_dir = _seed(tmp_path)
    (human,) = _human_runs(cat_dir)
    with FileCatalog(cat_dir) as cat:
        from assay.eval.store import EvalStore as ES

        store = ES(cat)
        store.create_run(
            run_id="other-tasks",
            config_hash=HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash=OTHER,
            prompt_hash=HASH,
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        store.add_arm(EvalArm("other-tasks", "arm-a", HASH, "fake", "1.0", None, None, "m1", "{}"))
        (trial,) = store.plan_trials("other-tasks", [("arm-a", "github:acme/repo:202", 0)])
        store.finish_trial(trial.trial_id, Outcome.PASSED)
        store.set_run_status("other-tasks", "finished")
        (pair,) = [
            one
            for one in compare(
                store,
                "other-tasks:arm-a",
                f"{human}:human",
                catalog=cat,
                config=_cfg(tmp_path),
                include_superseded=True,
            ).comparisons
        ]
    assert pair.verdict == "unmatched"
    assert "task-set hashes differ" in (pair.unmatched_reason or "")


def test_compare_takes_the_newest_matching_baseline_unless_it_is_refused(
    tmp_path: Path,
) -> None:
    """With an arm named, the newest baseline of the same task set stands in the comparison
    with it; --no-baseline leaves it out."""
    from io import StringIO

    from assay.eval import run as eval_run

    cat_dir = _seed(tmp_path)
    (human,) = _human_runs(cat_dir)
    out = StringIO()

    code = eval_run.run_compare(
        _cfg(tmp_path),
        ["agent-run:arm-a"],
        as_json=True,
        stream=out,
        catalog_factory=lambda root: FileCatalog(root),
    )

    assert code == 0
    (pair,) = json.loads(out.getvalue())["comparisons"]
    assert pair["b"] == f"{human}:human"

    code = eval_run.run_compare(
        _cfg(tmp_path),
        ["agent-run:arm-a"],
        no_baseline=True,
        stream=StringIO(),
        catalog_factory=lambda root: FileCatalog(root),
    )

    assert code == 1
