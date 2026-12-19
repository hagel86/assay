"""Acceptance tests for EV2: migrations 0008-0009 and EvalStore."""

from __future__ import annotations

import hashlib
import sqlite3
import threading
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from assay.catalog import migrations
from assay.catalog.blobs import BlobMissing
from assay.catalog.errors import CatalogSchemaTooNew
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
from assay.eval.store import EvalArm, EvalStore, EvalStoreError
from assay.types import Outcome

_HASH = "sha256:" + "a" * 64


def _sample_record(catalog: FileCatalog, task_id: str = "github:org/repo:1") -> TaskRecord:
    ref = catalog.put_blob(b"payload")
    now = datetime(2026, 12, 1, tzinfo=UTC)
    return TaskRecord(
        task_id=task_id,
        content_hash=_HASH,
        source=SourceInfo(
            source_id="src1",
            provider="github",
            host="github.com",
            owner="org",
            repo="repo",
            pull_id=1,
            base_commit="1" * 40,
            merge_commit="2" * 40,
            created_at=now,
            merged_at=now,
            first_commit_at=now,
        ),
        tracker=TrackerInfo(
            kind="none",
            host="",
            ticket_id=None,
            ticket_created_at=None,
            statement_source="pull_request",
            link_sources=(),
        ),
        environment=EnvironmentRef(
            environment_id="env1",
            image_digest=_HASH,
            dockerfile_ref=None,
            test_cmd=("pytest",),
            log_parser="pytest_json",
        ),
        problem_statement_ref=ref,
        hints_ref=None,
        test_patch_ref=ref,
        gold_patch_ref=ref,
        fail_to_pass=("tests/test_a.py::test_one",),
        pass_to_pass=("tests/test_a.py::test_two",),
        difficulty=Difficulty(
            size="s",
            human_bucket="under_15_min",
            human_minutes=15,
            human_origin="estimated",
        ),
        gates=GateResults(
            g1_oracle=True,
            g2_pre_fix_failure=True,
            g3_flake_runs=3,
            g4_exploit="not_run",
            leak_flags=(),
            redactions=0,
        ),
        admission_status=AdmissionStatus.ADMITTED,
        rejection_code=None,
        tenant="default",
        visibility="public",
        source_status="active",
        collector_version="0.1.0",
        config_hash=_HASH,
        canary_id=catalog.canary_id,
        watermark=Watermark(last_merged_at=now, last_pull_number=1),
        flake_runs=3,
        collected_at=now,
        updated_at=now,
    )


def _seed_run(store: EvalStore, run_id: str = "run-1") -> None:
    store.create_run(
        run_id=run_id,
        config_hash=_HASH,
        config_blob=_HASH,
        task_set_hash=_HASH,
        prompt_hash=_HASH,
        seed=11,
        sandbox_backend="docker",
        budget_json='{"max_trials": 10, "max_wall_hours": 1}',
        assay_version="0.1.0",
    )
    store.add_arm(
        EvalArm(
            run_id=run_id,
            arm_id="arm-a",
            fingerprint=_HASH,
            harness="fake",
            harness_version="1.0",
            bundle_digest=None,
            credential=None,
            model="m1",
            params_json="{}",
        )
    )


def test_fresh_catalog_is_v20_and_v7_upgrades_preserving_records(tmp_path: Path) -> None:
    fresh = tmp_path / "fresh"
    with FileCatalog(fresh) as cat:
        with cat.transaction() as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 20

    old_dir = tmp_path / "v7"
    old_dir.mkdir()
    conn = sqlite3.connect(old_dir / "catalog.sqlite")
    for _, script in migrations._migrations()[:7]:
        for stmt in script.split(";"):
            if stmt.strip():
                conn.execute(stmt)
    conn.execute("PRAGMA user_version = 7")
    conn.commit()
    conn.close()

    with FileCatalog(old_dir) as cat:
        rec = _sample_record(cat)
        cat.upsert_record(rec)
    # Re-pin schema to 7 keeping records row to simulate pre-EV2 upgrade. The columns
    # the later migrations added to a table of the first seven are taken away too.
    conn = sqlite3.connect(old_dir / "catalog.sqlite")
    conn.execute("DROP TABLE eval_artifacts")
    conn.execute("DROP TABLE eval_trials")
    conn.execute("DROP TABLE eval_arms")
    conn.execute("DROP TABLE eval_runs")
    conn.execute("DROP TABLE eval_denials")
    conn.execute("DROP TABLE eval_trial_setup")
    conn.execute("DROP TABLE eval_arm_tools")
    conn.execute("DROP TABLE statement_edits")
    conn.execute("ALTER TABLE decisions DROP COLUMN logs")
    conn.execute("ALTER TABLE decisions DROP COLUMN detail")
    conn.execute("PRAGMA user_version = 7")
    conn.commit()
    conn.close()

    with FileCatalog(old_dir) as upgraded:
        with upgraded.transaction() as c:
            assert c.execute("PRAGMA user_version").fetchone()[0] == 20
        assert upgraded.get_record("github:org/repo:1") is not None


def test_a_v9_catalog_upgrades_keeping_every_trial_and_its_result(tmp_path: Path) -> None:
    # A run recorded before provider_signal existed: the migration must add the column
    # without touching a single stored result.
    old_dir = tmp_path / "v9"
    old_dir.mkdir()
    conn = sqlite3.connect(old_dir / "catalog.sqlite")
    for _, script in migrations._migrations()[:9]:
        for stmt in script.split(";"):
            if stmt.strip():
                conn.execute(stmt)
    conn.execute("PRAGMA user_version = 9")
    conn.commit()
    conn.close()

    frozen = sqlite3.connect(old_dir / "catalog.sqlite")
    columns_before = [row[1] for row in frozen.execute("PRAGMA table_info(eval_trials)").fetchall()]
    assert "provider_signal" not in columns_before
    frozen.execute(
        "INSERT INTO eval_runs (run_id, created_at, finished_at, status, config_hash, "
        "config_blob, task_set_hash, prompt_hash, seed, sandbox_backend, budget_json, "
        "assay_version) VALUES ('run-old', '2026-12-01T00:00:00+00:00', NULL, 'running', "
        "'h', 'h', 'h', 'h', 11, 'docker', '{}', '0.1.0')"
    )
    frozen.execute(
        "INSERT INTO eval_trials (trial_id, run_id, arm_id, task_id, epoch, status, outcome, "
        "score, error_code, f2p_passed, f2p_total) VALUES "
        "('t-pass', 'run-old', 'arm-a', 'task-1', 0, 'done', 'passed', 1, NULL, 1, 1), "
        "('t-infra', 'run-old', 'arm-a', 'task-1', 1, 'done', 'infra_error', NULL, 'boom', 0, 1), "
        "('t-pending', 'run-old', 'arm-a', 'task-1', 2, 'pending', NULL, NULL, NULL, NULL, NULL)"
    )
    frozen.execute(
        "INSERT INTO eval_artifacts (trial_id, kind, blob_ref, redacted, truncated) "
        "VALUES ('t-pass', 'agent_stdout', 'blob-old-1', 1, 0)"
    )
    frozen.commit()
    frozen.close()

    with FileCatalog(old_dir) as cat:
        with cat.transaction() as c:
            assert c.execute("PRAGMA user_version").fetchone()[0] == 20
        rows = {r.trial_id: r for r in EvalStore(cat).trials("run-old")}
        assert rows["t-pass"].outcome == "passed" and rows["t-pass"].score == 1
        assert rows["t-infra"].outcome == "infra_error" and rows["t-infra"].error_code == "boom"
        assert rows["t-pending"].status == "pending"
        # No signal was ever recorded for these, and none is invented.
        assert all(r.provider_signal is None for r in rows.values())

        # The added column is live: a trial finished after the upgrade can carry a signal.
        store = EvalStore(cat)
        # The artifact the run kept before the upgrade is read back whole.
        assert [
            (a.kind, a.blob_ref, a.redacted, a.truncated) for a in store.artifacts("t-pass")
        ] == [("agent_stdout", "blob-old-1", True, False)]
        store.finish_trial("t-pending", Outcome.INFRA_ERROR, error_code="x", provider_signal="s")
        stored = next(r for r in store.trials("run-old") if r.trial_id == "t-pending")
        assert stored.provider_signal == "s"
        # The three rows the upgrade found are exactly the three it was given.
        assert len(store.trials("run-old")) == 3

        # The run gained config_hash_no_budget. A run recorded before the column existed
        # reads None for it, never a made-up value: a resume then has nothing to check the
        # config against and says so rather than refusing or inventing a match.
        run = store.get_run("run-old")
        assert run is not None
        assert run.config_hash_no_budget is None
        assert (run.config_hash, run.budget_json) == ("h", "{}")

        # A run created after the upgrade records it.
        store.create_run(
            run_id="run-new",
            config_hash="h2",
            config_blob="h2",
            task_set_hash="h2",
            prompt_hash="h2",
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
            config_hash_no_budget="nb",
        )
        fresh = store.get_run("run-new")
        assert fresh is not None and fresh.config_hash_no_budget == "nb"
        assert fresh.config_hash == "h2"


def test_plan_trials_is_idempotent_and_creates_pending_rows(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        items = [("arm-a", "t1", 0), ("arm-a", "t1", 1), ("arm-a", "t2", 0)]
        first = store.plan_trials("run-1", items)
        second = store.plan_trials("run-1", items)
        assert len(first) == 3
        assert len(second) == 3
        assert {t.trial_id for t in first} == {t.trial_id for t in second}
        assert all(t.status == "pending" for t in store.trials("run-1", "arm-a"))


def test_a_negative_epoch_refuses_the_whole_batch_and_writes_nothing(tmp_path: Path) -> None:
    # Epochs are counted from zero, so there is no trial a negative one could stand for.
    # The check is made over the whole batch before a row is written, and it names the
    # epoch. The table refuses a negative epoch as well, but by silently ignoring the
    # row: without this check plan_trials fails on the row it then cannot read back, with
    # a TypeError that says nothing about which epoch was wrong.
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _seed_run(store)

        with pytest.raises(EvalStoreError, match="epoch must be >= 0"):
            store.plan_trials("run-1", [("arm-a", "t1", -1)])
        assert store.trials("run-1") == ()

        with pytest.raises(EvalStoreError, match="epoch must be >= 0"):
            store.plan_trials("run-1", [("arm-a", "t1", 0), ("arm-a", "t2", -1)])
        assert store.trials("run-1") == ()

        # The run is none the worse for it: a batch with no bad epoch plans as usual.
        planned = store.plan_trials("run-1", [("arm-a", "t1", 0)])
        assert [t.epoch for t in planned] == [0]
        assert len(store.trials("run-1")) == 1


def test_add_arm_refuses_a_second_arm_under_the_same_id_and_keeps_the_first(
    tmp_path: Path,
) -> None:
    # INSERT OR IGNORE hid a conflict: a second arm under an id already used was dropped
    # without a word, leaving the run measuring whatever the first one was. An arm's
    # identity is its id within the run, so a second one under it is refused.
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        first = store.arms("run-1")
        assert len(first) == 1 and first[0].model == "m1"

        clash = replace(first[0], fingerprint="sha256:" + "e" * 64, model="a-different-model")
        with pytest.raises(EvalStoreError) as exc_info:
            store.add_arm(clash)
        assert "arm-a" in str(exc_info.value)

        # Refused means unchanged: the first arm is still the one on record.
        after = store.arms("run-1")
        assert after == first

        # A different id under the same run is a different arm and is added.
        store.add_arm(replace(first[0], arm_id="arm-b", model="m2"))
        assert [a.arm_id for a in store.arms("run-1")] == ["arm-a", "arm-b"]

        # An arm of a run that does not exist is refused too.
        with pytest.raises(EvalStoreError):
            store.add_arm(replace(first[0], run_id="no-such-run", arm_id="arm-z"))


def test_list_runs_names_every_run_newest_first_and_none_for_none(tmp_path: Path) -> None:
    # The clock stands still: every run is made at one tick, so the order is the order
    # they were made in, the last made first.
    now = datetime(2026, 12, 1, tzinfo=UTC)
    with FileCatalog(tmp_path, clock=lambda: now) as cat:
        store = EvalStore(cat)
        try:
            listed = store.list_runs()
        except AttributeError:
            pytest.fail("the store cannot list its runs")
        assert listed == ()

        _seed_run(store, "run-1")
        first = store.get_run("run-1")
        _seed_run(store, "run-2")
        second = store.get_run("run-2")

        assert store.list_runs() == (second, first)
        store.set_run_status("run-1", "finished")
        assert store.list_runs() == (second, store.get_run("run-1"))


def test_claim_trial_hands_each_pending_row_to_one_concurrent_caller(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        store.plan_trials("run-1", [("arm-a", f"t{i}", 0) for i in range(12)])

    claimed: list[list[str]] = [[], []]
    barrier = threading.Barrier(2)

    def worker(idx: int) -> None:
        with FileCatalog(tmp_path) as local_cat:
            local_store = EvalStore(local_cat)
            barrier.wait()
            while True:
                t = local_store.claim_trial("run-1")
                if t is None:
                    break
                claimed[idx].append(t.trial_id)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    all_ids = claimed[0] + claimed[1]
    assert len(all_ids) == 12
    assert len(set(all_ids)) == 12


def test_finish_trial_scores_rejects_unknown_and_blocks_outcome_change(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        t_pass, t_fail, t_infra = store.plan_trials(
            "run-1", [("arm-a", "t1", 0), ("arm-a", "t2", 0), ("arm-a", "t3", 0)]
        )
        done_pass = store.finish_trial(t_pass.trial_id, Outcome.PASSED, f2p_passed=1, f2p_total=1)
        done_fail = store.finish_trial(t_fail.trial_id, "failed_tests", agent_wall_seconds=4.5)
        done_infra = store.finish_trial(t_infra.trial_id, Outcome.INFRA_ERROR, error_code="boom")

        assert done_pass.score == 1
        assert done_fail.score == 0
        assert done_infra.score is None

        with pytest.raises(EvalStoreError):
            store.finish_trial(t_pass.trial_id, "not_an_outcome")
        with pytest.raises(EvalStoreError):
            store.finish_trial(t_pass.trial_id, Outcome.FAILED_TESTS)

        status = store.run_status("run-1")
        assert status.by_outcome["passed"] == 1
        assert status.by_outcome["failed_tests"] == 1
        assert status.by_outcome["infra_error"] == 1
        assert status.total_wall_seconds == pytest.approx(4.5)


def test_requeue_trial_refuses_every_terminal_outcome_and_keeps_its_result(
    tmp_path: Path,
) -> None:
    # A trial with a terminal result is never run again, so requeueing it could only
    # erase a recorded score. The store enforces that itself: no caller has to remember.
    terminal = (
        Outcome.PASSED,
        Outcome.FAILED_TESTS,
        Outcome.REGRESSION,
        Outcome.TIMEOUT,
        Outcome.BLOCKED,
        Outcome.FLAGGED_FOR_HUMAN,
        Outcome.HARNESS_CRASH,
        Outcome.INVALID,
    )
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        trials = store.plan_trials("run-1", [("arm-a", f"t{i}", 0) for i in range(len(terminal))])
        for trial, outcome in zip(trials, terminal, strict=True):
            done = store.finish_trial(trial.trial_id, outcome, f2p_passed=1, f2p_total=1)
            assert done.status == "done" and done.outcome == outcome.value

            with pytest.raises(EvalStoreError) as exc_info:
                store.requeue_trial(trial.trial_id)
            assert outcome.value in str(exc_info.value)

            # Refused means untouched: the result, its score and its outcome all survive.
            after = next(r for r in store.trials("run-1") if r.trial_id == trial.trial_id)
            assert (after.status, after.outcome, after.score) == (
                done.status,
                done.outcome,
                done.score,
            )

        with pytest.raises(EvalStoreError):
            store.requeue_trial("no-such-trial")


def test_requeue_trial_still_takes_pending_running_and_retryable_trials(tmp_path: Path) -> None:
    # The positive control: what a resume and an interrupt rely on keeps working.
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        spec = [("arm-a", "pending", 0), ("arm-a", "running", 0), ("arm-a", "infra", 0)]
        spec.append(("arm-a", "grader", 0))
        pending, running, infra, grader = store.plan_trials("run-1", spec)
        claimed = store.claim_trial("run-1", trial_id=running.trial_id)
        assert claimed is not None and claimed.status == "running"
        store.finish_trial(infra.trial_id, Outcome.INFRA_ERROR, error_code="boom")
        store.finish_trial(grader.trial_id, Outcome.GRADER_ERROR, error_code="conflict")

        for trial in (pending, running, infra, grader):
            store.requeue_trial(trial.trial_id)

        rows = {r.trial_id: r for r in store.trials("run-1")}
        for trial in (pending, running, infra, grader):
            row = rows[trial.trial_id]
            assert (row.status, row.outcome, row.error_code) == ("pending", None, None)
        # The store hands back exactly the four, none twice.
        handed = [store.claim_trial("run-1") for _ in range(4)]
        assert all(t is not None for t in handed)
        assert len({t.trial_id for t in handed if t is not None}) == 4
        assert store.claim_trial("run-1") is None


def test_eval_writes_leave_collector_tables_unchanged_and_store_artifacts(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as cat:
        rec = _sample_record(cat)
        cat.upsert_record(rec)
        cat.record_decision(
            "github:org/repo:2",
            source_id="src1",
            outcome="rejected",
            code="no_test_change",
            stage="gate",
            collector_version="0.1.0",
            config_hash=_HASH,
        )
        with cat.transaction() as conn:
            before = {
                tbl: conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
                for tbl in ("records", "decisions", "watermarks")
            }

        store = EvalStore(cat)
        _seed_run(store)
        (trial,) = store.plan_trials("run-1", [("arm-a", "t1", 0)])
        art = store.put_artifact(trial.trial_id, "agent_stdout", b"hello", truncated=False)
        assert cat.get_blob(art.blob_ref) == b"hello"
        assert store.artifacts(trial.trial_id) == (art,)

        with cat.transaction() as conn:
            after = {
                tbl: conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
                for tbl in ("records", "decisions", "watermarks")
            }
        assert before == after


def _blob_count(root: Path) -> int:
    blobs = root / "blobs"
    return sum(1 for _ in blobs.rglob("*") if _.is_file()) if blobs.is_dir() else 0


def test_put_artifact_for_an_unknown_trial_leaves_no_orphan_blob(tmp_path: Path) -> None:
    # The blob was written before the trial was looked up, so an unknown trial — or a bad
    # kind that passes the first check — stranded a blob nothing references. Nothing is
    # garbage-collected, so it would sit there for good.
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        (trial,) = store.plan_trials("run-1", [("arm-a", "t1", 0)])
        before = _blob_count(tmp_path)

        with pytest.raises(EvalStoreError):
            store.put_artifact("no-such-trial", "agent_stdout", b"stranded", truncated=False)
        assert _blob_count(tmp_path) == before
        with pytest.raises(BlobMissing):
            cat.get_blob("sha256:" + hashlib.sha256(b"stranded").hexdigest())

        # The positive control: a real trial stores its artifact and exactly one blob.
        art = store.put_artifact(trial.trial_id, "agent_stdout", b"kept", truncated=False)
        assert _blob_count(tmp_path) == before + 1
        assert cat.get_blob(art.blob_ref) == b"kept"
        assert store.artifacts(trial.trial_id) == (art,)

        # A replace takes the trial's one slot. The superseded blob stays: the blob store
        # has no deletion and no garbage collection, by design, so this is stated as the
        # behaviour rather than left to be discovered.
        replaced = store.put_artifact(trial.trial_id, "agent_stdout", b"newer", truncated=False)
        assert _blob_count(tmp_path) == before + 2
        assert cat.get_blob(replaced.blob_ref) == b"newer"
        assert store.artifacts(trial.trial_id) == (replaced,)


def test_older_schema_ceiling_still_raises_catalog_schema_too_new(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with FileCatalog(tmp_path):
        pass
    older = migrations._migrations()[:7]
    monkeypatch.setattr(migrations, "_migrations", lambda: older)
    with pytest.raises(CatalogSchemaTooNew):
        FileCatalog(tmp_path)
