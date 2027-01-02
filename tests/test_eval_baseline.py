"""A human baseline is a run of the store with one arm: migration 0020 admits `human` as a
sandbox backend and keeps every row, `record_baseline` writes the run, its arm and its
trials from a person's results file, the file is read and refused before anything is
written, and the fingerprint the arm carries is the one every arm's is taken by."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_catalog_store import FakeClock

from assay import cli
from assay.catalog import migrations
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
from assay.eval import run as eval_run
from assay.eval.baseline import (
    BaselineError,
    Entry,
    read_record,
    read_results,
    record_baseline,
)
from assay.eval.config import parse_eval_config
from assay.eval.store import EvalStore
from assay.eval.tasks import Selection, select_tasks, task_set_hash
from assay.eval.types import EvalConfig

HASH = "sha256:" + "a" * 64
NOW = datetime(2026, 12, 19, 9, 0, tzinfo=UTC)
LABEL = "a person, under_15_min"
BY = "hana"


def h(text: str) -> str:
    """A content hash the record validator accepts."""
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


T_A = "github:acme/repo:101"
T_B = "github:acme/repo:102"
T_C = "github:acme/repo:103"


def _seed(tmp_path: Path, clock: FakeClock | None = None) -> Path:
    """A catalog with three admitted tasks — t-a and t-b under_15_min, t-c over_1_hr — and
    the eval config over it written to ``tmp_path / "assay-eval.yaml"``."""
    cat_dir = tmp_path / "cat"
    with FileCatalog(cat_dir, clock=clock or FakeClock(NOW)) as cat:
        now = NOW
        ref = cat.put_blob(b"payload")
        for task_id, bucket in ((T_A, "under_15_min"), (T_B, "under_15_min"), (T_C, "over_1_hr")):
            cat.upsert_unique_record(
                TaskRecord(
                    task_id=task_id,
                    content_hash=h(task_id),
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
                    difficulty=Difficulty("s", bucket, 15, "estimated"),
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
    (tmp_path / "assay-eval.yaml").write_text(yaml.safe_dump(_doc(cat_dir)), encoding="utf-8")
    return cat_dir


TOKEN_ENV = "ASSAY_BASELINE_TOKEN_OF_THE_TEST"
TOKEN = "sk-" + "0123456789abcdef" * 2


def _doc(cat_dir: Path, *, with_cred: bool = False) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "schema_version": 1,
        "catalog": f"file://{cat_dir}",
        "workdir": "/tmp/assay-baseline-work",
        "epochs": 1,
        "stats": {"bootstrap": 50},
        "budget": {"max_trials": 20, "max_wall_hours": 1},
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


def _cfg(cat_dir: Path, *, with_cred: bool = False) -> EvalConfig:
    return parse_eval_config(_doc(cat_dir, with_cred=with_cred))


def _open(cat_dir: Path) -> EvalStore:
    return EvalStore(FileCatalog(cat_dir))


def _selection(cat_dir: Path) -> Selection:
    with FileCatalog(cat_dir) as cat:
        return select_tasks(cat, _cfg(cat_dir))


def _write(tmp_path: Path, entries: list[dict[str, Any]]) -> Path:
    path = tmp_path / "results.json"
    path.write_text(json.dumps({"results": entries}), encoding="utf-8")
    return path


# --- migration 0020 ------------------------------------------------------------------------------


def test_a_v19_catalog_migrates_to_20_intact_and_the_check_still_refuses_other_backends(
    tmp_path: Path,
) -> None:
    old_dir = tmp_path / "v19"
    old_dir.mkdir()
    conn = sqlite3.connect(old_dir / "catalog.sqlite")
    for _, script in migrations._migrations()[:19]:
        for statement in script.split(";"):
            if statement.strip():
                conn.execute(statement)
    conn.execute("PRAGMA user_version = 19")
    conn.execute(
        "INSERT INTO eval_runs (run_id, created_at, finished_at, status, config_hash, "
        "config_blob, task_set_hash, prompt_hash, seed, sandbox_backend, budget_json, "
        "assay_version, config_hash_no_budget, token_cap_rule, setup_hash, superseded_at, "
        "superseded_by, supersede_reason) VALUES ('run-old', '2026-12-01T00:00:00+00:00', "
        "'2026-12-01T01:00:00+00:00', 'finished', 'h', 'h', 'h', 'h', 11, 'docker', '{}', "
        "'0.1.0', 'nb', 'cache_read_tenth', 'none', NULL, NULL, NULL)"
    )
    conn.execute(
        "INSERT INTO eval_arms (run_id, arm_id, fingerprint, harness, harness_version, "
        "bundle_digest, credential, model, params_json) VALUES "
        "('run-old', 'arm-a', 'h', 'fake', '1.0', 'd', NULL, 'm1', '{}')"
    )
    conn.execute(
        "INSERT INTO eval_trials (trial_id, run_id, arm_id, task_id, epoch, status, outcome, "
        "score) VALUES ('t-old', 'run-old', 'arm-a', 'task-1', 0, 'done', 'passed', 1)"
    )
    conn.execute(
        "INSERT INTO eval_arm_tools (run_id, arm_id, tools_json) VALUES"
        " ('run-old', 'arm-a', 'none')"
    )
    conn.commit()
    conn.close()

    with FileCatalog(old_dir) as cat:
        with cat.transaction() as c:
            assert c.execute("PRAGMA user_version").fetchone()[0] == 20
        store = EvalStore(cat)
        run = store.get_run("run-old")
        assert run is not None
        # No baseline is invented for a run an agent made.
        assert run.baseline_json is None
        assert (run.status, run.sandbox_backend) == ("finished", "docker")
        assert [(a.arm_id, a.bundle_digest) for a in store.arms("run-old")] == [("arm-a", "d")]
        assert [(r.outcome, r.score) for r in store.trials("run-old")] == [("passed", 1)]

    # The rebuilt table keeps the CHECK, over the three backends it knows.
    fresh = tmp_path / "fresh"
    with FileCatalog(fresh) as cat:
        with cat.transaction() as c:
            (said,) = c.execute("SELECT sql FROM sqlite_master WHERE name = 'eval_runs'").fetchone()
        assert "human" in said
        with cat.transaction() as c:
            with pytest.raises(sqlite3.IntegrityError):
                c.execute(
                    "INSERT INTO eval_runs (run_id, created_at, finished_at, status,"
                    " config_hash, config_blob, task_set_hash, prompt_hash, seed,"
                    " sandbox_backend, budget_json, assay_version) VALUES"
                    " ('x', '2026-12-01T00:00:00+00:00', NULL, 'finished', 'h', 'h', 'h',"
                    " 'h', 11, 'bogus', '{}', '0.1.0')"
                )


# --- the store's calls ---------------------------------------------------------------------------


def test_record_baseline_writes_a_finished_human_run_and_its_trials(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path)
    entries = read_results(
        _write(
            tmp_path,
            [
                {"task_id": T_A, "passed": True, "active_seconds": 3120},
                {"task_id": T_C, "passed": False},
            ],
        )
    )
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        config = _cfg(cat_dir)
        selection = _selection(cat_dir)
        run_id = record_baseline(
            EvalStore(cat), cat, config, selection, entries, label=LABEL, by=BY
        )
        store = EvalStore(cat)
        run = store.get_run(run_id)
        assert run is not None
        assert (run.status, run.sandbox_backend) == ("finished", "human")
        assert run.task_set_hash == task_set_hash(selection.tasks)
        baseline = json.loads(run.baseline_json or "{}")
        assert baseline == {
            "label": LABEL,
            "by": BY,
            "at": "2026-12-19T09:00:00+00:00",
            "tasks": 2,
            "passed": 1,
        }
        # The run carries the config's own hashes and blob, so it pairs with the runs of
        # the same cohort, and its budget as the config holds it.
        from assay.eval.config import config_hash_without_budget, eval_config_hash
        from assay.eval.types import canonical_json

        assert run.config_hash == eval_config_hash(config)
        assert run.config_hash_no_budget == config_hash_without_budget(config)
        assert run.budget_json == canonical_json(config.budget)
        assert run.config_blob is not None
        # The blob is the config itself, as the run stored it, not some stand-in.
        assert cat.get_blob(run.config_blob) == canonical_json(config).encode("utf-8")
        assert json.loads(json.dumps(baseline)) == baseline
        assert run.baseline_json == json.dumps(baseline, sort_keys=True)
        (arm,) = store.arms(run_id)
        assert (arm.arm_id, arm.harness, arm.model) == ("human", "human", "human")
        assert arm.harness_version == ""
        assert arm.bundle_digest is None and arm.credential is None
        assert arm.params_json == "{}"
        rows = store.trials(run_id)
        assert len(rows) == 2
        by_task = {row.task_id: row for row in rows}
        passed = by_task[T_A]
        failed = by_task[T_C]
        assert (passed.epoch, passed.status, passed.outcome, passed.score) == (
            0,
            "done",
            "passed",
            1,
        )
        assert passed.agent_wall_seconds == 3120.0
        assert (failed.outcome, failed.score, failed.agent_wall_seconds) == (
            "failed_tests",
            0,
            None,
        )
        assert passed.patch_ref is None and passed.grade_log_ref is None
        # The trial keeps the statement its task held, as plan_trials records it.
        assert passed.statement_ref is not None


def test_a_baseline_with_a_task_the_selection_lacks_is_refused_before_anything_is_written(
    tmp_path: Path,
) -> None:
    cat_dir = _seed(tmp_path)
    entries = [
        {"task_id": T_A, "passed": True},
        {"task_id": "github:acme/other:999", "passed": False},
    ]
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        store = EvalStore(cat)
        with pytest.raises(Exception, match="github:acme/other:999"):
            record_baseline(
                store,
                cat,
                _cfg(cat_dir),
                _selection(cat_dir),
                read_results(_write(tmp_path, entries)),
                label=LABEL,
            )
        assert store.list_runs() == ()


# The person's results over the three tasks, in the order the file names them.
_THREE = ((T_A, True), (T_B, False), (T_C, True))


def _the_three(tmp_path: Path) -> tuple[Entry, ...]:
    """The results file of ``_THREE`` as the recorder reads it."""
    return read_results(
        _write(tmp_path, [{"task_id": task, "passed": passed} for task, passed in _THREE])
    )


def _dying_before(store: EvalStore, monkeypatch: pytest.MonkeyPatch, trial_number: int) -> None:
    """Make the store's next finish of a trial the process's last: ``record_baseline`` writes
    the run, its arm and its trials one write at a time, and this is the interrupt — a Ctrl-C,
    a catalog held by another — dealt before the ``trial_number``-th trial is finished."""
    finish = store.finish_trial
    calls: list[str] = []

    def dying(trial_id: str, *args: Any, **kept: Any) -> Any:
        calls.append(trial_id)
        if len(calls) == trial_number:
            raise KeyboardInterrupt("the process dies mid-record")
        return finish(trial_id, *args, **kept)

    monkeypatch.setattr(store, "finish_trial", dying)


def test_the_run_is_marked_finished_only_once_its_last_trial_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run stands as ``running`` while its arm and its trials are written, and is marked
    ``finished`` — with the instant — after the last of them. A recording cut short
    therefore leaves a run still going, which no reading takes for a baseline; made
    ``finished`` at its first write, it was one to every report and comparison while its
    trials were still to be written."""
    cat_dir = _seed(tmp_path)
    seen: list[tuple[str, int]] = []
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        store = EvalStore(cat)
        finish = store.finish_trial

        def finishing(trial_id: str, *args: Any, **kept: Any) -> Any:
            (held,) = store.list_runs()
            done = [one for one in store.trials(held.run_id) if one.status == "done"]
            seen.append((held.status, len(done)))
            return finish(trial_id, *args, **kept)

        monkeypatch.setattr(store, "finish_trial", finishing)
        run_id = record_baseline(
            store, cat, _cfg(cat_dir), _selection(cat_dir), _the_three(tmp_path), label=LABEL
        )
        run = store.get_run(run_id)
    assert run is not None
    assert seen == [("running", 0), ("running", 1), ("running", 2)]
    assert (run.status, run.finished_at) == ("finished", "2026-12-19T09:00:00+00:00")


def test_a_recording_cut_short_leaves_a_run_still_going(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The process dies between two of the trials. The run it leaves keeps its record, which
    counts the three tasks the file named, its arm and the trial written before it; the two
    trials after are pending, and the run is still ``running``. Finished from its first
    write, it was a baseline to every reading with a person who had attempted a third of
    what the record said."""
    cat_dir = _seed(tmp_path)
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        store = EvalStore(cat)
        _dying_before(store, monkeypatch, 2)
        with pytest.raises(KeyboardInterrupt):
            record_baseline(
                store, cat, _cfg(cat_dir), _selection(cat_dir), _the_three(tmp_path), label=LABEL
            )
        (left,) = store.list_runs()
        run = store.get_run(left.run_id)
        trials = store.trials(left.run_id)
        arms = store.arms(left.run_id)
    assert run is not None
    assert (run.status, run.finished_at) == ("running", None)
    assert json.loads(run.baseline_json or "{}")["tasks"] == 3
    assert [arm.arm_id for arm in arms] == ["human"]
    assert sorted((one.task_id, one.status, one.outcome) for one in trials) == [
        (T_A, "done", "passed"),
        (T_B, "pending", None),
        (T_C, "pending", None),
    ]


def test_the_fingerprint_is_stable_and_equal_from_a_fresh_subprocess(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path)
    with FileCatalog(cat_dir) as cat:
        entries = read_results(_write(tmp_path, [{"task_id": T_A, "passed": True}]))
        run_id = record_baseline(
            EvalStore(cat), cat, _cfg(cat_dir), _selection(cat_dir), entries, label=LABEL
        )
        (arm,) = EvalStore(cat).arms(run_id)

    program = (
        "import yaml\n"
        "from dataclasses import replace\n"
        "from assay.eval.baseline import HUMAN_HARNESS\n"
        "from assay.eval.config import parse_eval_config\n"
        "from assay.eval.types import ArmSpec, arm_fingerprint\n"
        f"doc = yaml.safe_load(open({str(tmp_path / 'assay-eval.yaml')!r}))\n"
        "config = parse_eval_config(doc)\n"
        "config = replace(config, harnesses=(*config.harnesses, HUMAN_HARNESS))\n"
        "arm = ArmSpec(id='human', harness='human', model='human')\n"
        "print(arm_fingerprint(config, arm))\n"
    )
    said = subprocess.run(
        [sys.executable, "-I", "-c", program], capture_output=True, text=True, check=True
    )
    assert arm.fingerprint == said.stdout.strip()


def _record(tmp_path: Path, *, label: str, by: str | None = BY) -> str:
    """A baseline recorded over one task with ``label`` and ``by``, its run's id."""
    cat_dir = _seed(tmp_path)
    entries = read_results(_write(tmp_path, [{"task_id": T_A, "passed": True}]))
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        return record_baseline(
            EvalStore(cat), cat, _cfg(cat_dir), _selection(cat_dir), entries, label=label, by=by
        )


def test_a_label_of_more_than_500_characters_refuses_the_record(tmp_path: Path) -> None:
    with pytest.raises(BaselineError, match="500"):
        _record(tmp_path, label="x" * 501)


def test_a_recorder_of_two_lines_or_of_more_than_the_bound_is_refused(
    tmp_path: Path,
) -> None:
    with pytest.raises(BaselineError, match="at most"):
        _record(tmp_path, label=LABEL, by="a" * 501)
    with pytest.raises(BaselineError, match="one line"):
        _record(tmp_path, label=LABEL, by="hana\nmalory")
    assert _open(tmp_path / "cat").list_runs() == ()


def test_the_label_and_the_recorder_are_scrubbed_of_the_configs_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    cat_dir = _seed(tmp_path)
    entries = read_results(_write(tmp_path, [{"task_id": T_A, "passed": True}]))
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        config = _cfg(cat_dir, with_cred=True)
        run_id = record_baseline(
            EvalStore(cat),
            cat,
            config,
            _selection(cat_dir),
            entries,
            label=f"the person {TOKEN}",
            by=f"hana {TOKEN}",
        )
        run = EvalStore(cat).get_run(run_id)
        assert run is not None
        baseline = json.loads(run.baseline_json or "{}")
        assert baseline["label"] == "the person ***"
        assert baseline["by"] == "hana ***"
        assert TOKEN not in (run.baseline_json or "")


def test_a_label_of_the_bound_itself_is_recorded_whole(tmp_path: Path) -> None:
    run_id = _record(tmp_path, label="x" * 500)
    run = _open(tmp_path / "cat").get_run(run_id)
    assert run is not None
    assert json.loads(run.baseline_json or "{}")["label"] == "x" * 500


def test_a_label_that_is_blank_or_no_text_at_all_is_refused(tmp_path: Path) -> None:
    from typing import Any, cast

    for label in ("   ", cast(Any, 5)):
        with pytest.raises(BaselineError, match=r"^say a label that survives a strip$"):
            _record(tmp_path, label=label)


def test_a_label_that_is_no_one_line_of_text_refuses_the_record(tmp_path: Path) -> None:
    for mark in ("\t", "\n", "\x08", "\x7f", "\x85", "\x9f", "\u2028", "\u2029"):
        with pytest.raises(BaselineError, match=r"^say a label that is one line"):
            _record(tmp_path, label=f"a {mark} b")


def test_the_label_s_rule_refuses_the_controls_and_not_the_rest(tmp_path: Path) -> None:
    # A no-break space, a capital X and an accented letter are letters of a label, not
    # controls: the record takes them, and the label is read back as it was given.
    for label in ("a\u00a0b", "xXx", "\u00c9migr\u00e9"):
        run_id = _record(tmp_path, label=label)
        run = _open(tmp_path / "cat").get_run(run_id)
        assert run is not None
        assert json.loads(run.baseline_json or "{}")["label"] == label


def test_a_label_that_cannot_be_stored_as_text_refuses_the_record(tmp_path: Path) -> None:
    with pytest.raises(BaselineError, match=r"^the label cannot be stored as text$"):
        _record(tmp_path, label="label \ud800")


def test_a_recorder_that_cannot_be_stored_as_text_refuses_the_record(tmp_path: Path) -> None:
    with pytest.raises(BaselineError, match=r"^the recorder cannot be stored as text$"):
        _record(tmp_path, label=LABEL, by="\ud800")


def test_a_label_is_recorded_stripped_of_its_padding(tmp_path: Path) -> None:
    run_id = _record(tmp_path, label=f"  {LABEL}  ")
    run = _open(tmp_path / "cat").get_run(run_id)
    assert run is not None
    assert json.loads(run.baseline_json or "{}")["label"] == LABEL


# --- the file ------------------------------------------------------------------------------------


def test_the_file_of_the_right_shape_reads_as_entries(tmp_path: Path) -> None:
    entries = read_results(
        _write(
            tmp_path,
            [
                {"task_id": T_A, "passed": True, "active_seconds": 3120},
                {"task_id": T_B, "passed": False},
            ],
        )
    )
    assert [(one.task_id, one.passed, one.active_seconds) for one in entries] == [
        (T_A, True, 3120.0),
        (T_B, False, None),
    ]


def test_an_active_seconds_of_zero_or_of_a_fraction_is_a_time_of_at_least_zero(
    tmp_path: Path,
) -> None:
    entries = read_results(
        _write(
            tmp_path,
            [
                {"task_id": T_A, "passed": True, "active_seconds": 0},
                {"task_id": T_B, "passed": True, "active_seconds": 0.5},
            ],
        )
    )
    assert [one.active_seconds for one in entries] == [0.0, 0.5]


def test_a_file_that_is_not_there_is_refused_saying_what_could_not_be_read(
    tmp_path: Path,
) -> None:
    with pytest.raises(BaselineError, match="cannot read the results file"):
        read_results(tmp_path / "no-such-results.json")


def test_an_entry_that_is_no_object_is_refused_saying_so(tmp_path: Path) -> None:
    path = tmp_path / "results.json"
    path.write_text('{"results": [["t"]]}', encoding="utf-8")
    with pytest.raises(BaselineError, match="is not an object"):
        read_results(path)


def test_an_entry_with_no_task_id_or_an_empty_one_is_refused_saying_so(
    tmp_path: Path,
) -> None:
    for task_id in ("", 5, None):
        path = tmp_path / "results.json"
        path.write_text(
            json.dumps({"results": [{"task_id": task_id, "passed": True}]}), encoding="utf-8"
        )
        with pytest.raises(BaselineError, match="names no task_id"):
            read_results(path)


def test_a_file_nested_too_deeply_is_refused_as_a_baseline_error(tmp_path: Path) -> None:
    path = tmp_path / "results.json"
    path.write_text("[" * 200_000 + "]" * 200_000, encoding="utf-8")
    with pytest.raises(BaselineError):
        read_results(path)


def test_an_active_seconds_beyond_any_float_is_refused_as_a_baseline_error(
    tmp_path: Path,
) -> None:
    path = tmp_path / "results.json"
    document = {"results": [{"task_id": T_A, "passed": True, "active_seconds": 10**400}]}
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(BaselineError, match="too big"):
        read_results(path)


def test_a_file_that_is_no_utf_8_text_is_refused_as_a_baseline_error(tmp_path: Path) -> None:
    path = tmp_path / "results.json"
    path.write_bytes(b'{"results": [{"task_id": "t", \xff]}')
    with pytest.raises(BaselineError):
        read_results(path)


# --- the command ---------------------------------------------------------------------------------


def test_the_command_records_a_baseline_and_prints_the_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cat_dir = _seed(tmp_path, clock=FakeClock(NOW))
    results = _write(tmp_path, [{"task_id": T_A, "passed": True, "active_seconds": 60}])

    code = cli.main(
        [
            "eval",
            "baseline",
            "record",
            "--config",
            str(tmp_path / "assay-eval.yaml"),
            "--file",
            str(results),
            "--label",
            LABEL,
            "--by",
            BY,
        ]
    )

    assert code == 0
    store = _open(cat_dir)
    (run,) = store.list_runs()
    assert capsys.readouterr().out == f"{run.run_id}\n"
    baseline = json.loads(run.baseline_json or "{}")
    assert baseline["tasks"] == 1 and baseline["passed"] == 1 and baseline["by"] == BY


def test_the_command_records_json_with_the_id_and_the_counts(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, clock=FakeClock(NOW))
    results = _write(
        tmp_path, [{"task_id": T_A, "passed": True}, {"task_id": T_C, "passed": False}]
    )
    out = StringIO()

    code = eval_run.run_baseline_record(
        _cfg(cat_dir),
        file=results,
        label=LABEL,
        by=BY,
        as_json=True,
        stream=out,
        catalog_factory=lambda root: FileCatalog(root, clock=FakeClock(NOW)),
    )

    assert code == 0
    said = json.loads(out.getvalue())
    assert set(said) == {"run_id", "tasks", "passed"}
    assert (said["tasks"], said["passed"]) == (2, 1)
    assert out.getvalue() == json.dumps(said, indent=2) + "\n"


@pytest.mark.parametrize(
    ("document", "said"),
    [
        ("not json at all", "JSON"),
        ("[]", "shape"),
        ('{"results": []}', "hold no entry"),
        (
            '{"results": [{"task_id": "' + T_A + '", "passed": true},'
            ' {"task_id": "' + T_A + '", "passed": false}]}',
            "twice",
        ),
        ('{"results": [{"task_id": "' + T_A + '"}]}', "passed"),
        ('{"results": [{"task_id": "' + T_A + '", "passed": "yes"}]}', "boolean"),
        (
            '{"results": [{"task_id": "' + T_A + '", "passed": true, "active_seconds": -1}]}',
            "at least 0",
        ),
        (
            '{"results": [{"task_id": "' + T_A + '", "passed": true, "active_seconds": true}]}',
            "number",
        ),
    ],
    ids=[
        "not json",
        "wrong shape",
        "empty",
        "duplicate task",
        "no passed",
        "non-boolean passed",
        "negative seconds",
        "non-number seconds",
    ],
)
def test_a_refusal_of_the_file_is_one_line_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], document: str, said: str
) -> None:
    cat_dir = _seed(tmp_path)
    results = tmp_path / "results.json"
    results.write_text(document, encoding="utf-8")
    before = _open(cat_dir).list_runs()

    code = cli.main(
        [
            "eval",
            "baseline",
            "record",
            "--config",
            str(tmp_path / "assay-eval.yaml"),
            "--file",
            str(results),
            "--label",
            LABEL,
        ]
    )

    assert code == 1
    err = capsys.readouterr().err
    assert len(err.splitlines()) == 1 and err.startswith("assay: "), err
    assert said in err
    assert _open(cat_dir).list_runs() == before


def test_an_entry_for_a_task_the_selection_lacks_is_refused_naming_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cat_dir = _seed(tmp_path)
    results = _write(tmp_path, [{"task_id": "github:acme/other:999", "passed": True}])

    code = cli.main(
        [
            "eval",
            "baseline",
            "record",
            "--config",
            str(tmp_path / "assay-eval.yaml"),
            "--file",
            str(results),
            "--label",
            LABEL,
        ]
    )

    assert code == 1
    assert "github:acme/other:999" in capsys.readouterr().err
    assert _open(cat_dir).list_runs() == ()


def test_a_command_label_that_cannot_be_stored_is_refused_one_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cat_dir = _seed(tmp_path)
    results = _write(tmp_path, [{"task_id": T_A, "passed": True}])

    code = cli.main(
        [
            "eval",
            "baseline",
            "record",
            "--config",
            str(tmp_path / "assay-eval.yaml"),
            "--file",
            str(results),
            "--label",
            "label \ud800",
        ]
    )

    assert code == 1
    err = capsys.readouterr().err
    assert len(err.splitlines()) == 1 and err.startswith("assay: "), err
    assert "cannot be stored as text" in err
    assert _open(cat_dir).list_runs() == ()


# --- the show ------------------------------------------------------------------------------------


def test_show_says_what_the_baseline_holds(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, clock=FakeClock(NOW))
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        entries = read_results(
            _write(
                tmp_path,
                [
                    {"task_id": T_A, "passed": True, "active_seconds": 60},
                    {"task_id": T_C, "passed": False},
                ],
            )
        )
        run_id = record_baseline(
            EvalStore(cat), cat, _cfg(cat_dir), _selection(cat_dir), entries, label=LABEL, by=BY
        )
    out = StringIO()

    code = eval_run.run_baseline_show(
        _cfg(cat_dir), run_id, stream=out, catalog_factory=lambda root: FileCatalog(root)
    )

    assert code == 0
    assert out.getvalue() == (
        f"label: {LABEL}\nby: {BY}\nat: {NOW.isoformat()}\ntasks: 2\npassed: 1\n"
    )


def test_show_json_carries_the_baseline(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, clock=FakeClock(NOW))
    with FileCatalog(cat_dir) as cat:
        entries = read_results(_write(tmp_path, [{"task_id": T_A, "passed": True}]))
        run_id = record_baseline(
            EvalStore(cat), cat, _cfg(cat_dir), _selection(cat_dir), entries, label=LABEL, by=BY
        )
    out = StringIO()

    code = eval_run.run_baseline_show(
        _cfg(cat_dir),
        run_id,
        as_json=True,
        stream=out,
        catalog_factory=lambda root: FileCatalog(root),
    )

    assert code == 0
    said = json.loads(out.getvalue())
    assert said["label"] == LABEL and said["by"] == BY
    assert (said["tasks"], said["passed"]) == (1, 1)
    assert out.getvalue() == json.dumps(said, indent=2) + "\n"


def test_show_of_a_run_that_is_no_baseline_names_it(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path)
    out = StringIO()

    code = eval_run.run_baseline_show(
        _cfg(cat_dir),
        "no-such-run",
        stream=out,
        catalog_factory=lambda root: FileCatalog(root),
    )

    assert code == 1
    assert out.getvalue() == ""


def test_the_command_records_the_id_line_as_it_is_asked(tmp_path: Path) -> None:
    """Without the json wish the command says the run's id alone, over the stream it was
    given, and the record carries the label it was given."""
    cat_dir = _seed(tmp_path, clock=FakeClock(NOW))
    results = _write(tmp_path, [{"task_id": T_A, "passed": True}])
    out = StringIO()

    code = eval_run.run_baseline_record(
        _cfg(cat_dir),
        file=results,
        label=LABEL,
        by=BY,
        stream=out,
        catalog_factory=lambda root: FileCatalog(root, clock=FakeClock(NOW)),
    )

    assert code == 0
    run_id = out.getvalue().strip()
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        held = EvalStore(cat).get_run(run_id)
        assert held is not None
        baseline = json.loads(held.baseline_json or "{}")
    assert baseline["label"] == LABEL


def test_a_deeply_nested_blob_is_refused_naming_the_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A run whose ``baseline_json`` nests past what the interpreter follows is refused
    in one line naming the run, not a traceback."""
    from assay.eval.config import config_hash_without_budget, eval_config_hash
    from assay.eval.store import EvalArm
    from assay.eval.types import canonical_json

    cat_dir = _seed(tmp_path)
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        store = EvalStore(cat)
        config = _cfg(cat_dir)
        deep = "[" * 20_000 + "]" * 20_000
        store.create_run(
            run_id="deep-run",
            config_hash=eval_config_hash(config),
            config_hash_no_budget=config_hash_without_budget(config),
            config_blob=cat.put_blob(canonical_json(config).encode("utf-8")),
            task_set_hash=task_set_hash(_selection(cat_dir).tasks),
            prompt_hash=HASH,
            seed=11,
            sandbox_backend="human",
            budget_json="{}",
            assay_version="0.1.0",
            status="finished",
            baseline_json=deep,
        )
        store.add_arm(EvalArm("deep-run", "human", HASH, "human", "", None, None, "human", "{}"))

    code = cli.main(
        ["eval", "baseline", "show", "deep-run", "--config", str(tmp_path / "assay-eval.yaml")]
    )
    assert code == 1
    err = capsys.readouterr().err
    assert len(err.splitlines()) == 1 and "deep-run" in err


def test_the_reader_names_utf_8_on_a_host_whose_own_encoding_is_ascii(
    tmp_path: Path,
) -> None:
    """The reader names the encoding itself, so a results file is the UTF-8 it is
    written in whatever the host reads: on a child whose locale is C, whose locale
    coercion is off and whose UTF-8 mode is off, a file whose task id holds a
    non-ASCII letter reads back as one entry.

    Kills ``assay.eval.baseline.x_read_results__mutmut_2@5314e8c7``, which drops the
    encoding from ``read_text`` and leaves the host's default. The child is needed
    because a process's own encoding is fixed at its start: on this host the suite
    runs UTF-8, and no change inside the running process makes the default the
    mutant would take into ascii. The child imports assay from this tree's ``src``,
    prints the entries escaped so its ascii stdout carries them, and exits saying so
    where the reader refuses. The same file is read in this process too: a proof
    that runs in a child counts only when the function it pins is called here as
    well.
    """
    import os

    import assay.eval.baseline as reader

    # Written by hand and not by _write: that one's json.dumps escapes the non-ASCII
    # letter, and a file of escapes is ascii bytes, which the host's default decodes
    # too. The file holds the raw UTF-8 the reader is held to.
    path = tmp_path / "results.json"
    path.write_text(
        json.dumps(
            {"results": [{"task_id": "github:acme/répo:101", "passed": True}]}, ensure_ascii=False
        ),
        encoding="utf-8",
    )
    program = (
        "import sys\n"
        "from pathlib import Path\n"
        "from assay.eval.baseline import read_results\n"
        "try:\n"
        "    entries = read_results(Path(sys.argv[1]))\n"
        "except Exception as exc:\n"
        "    print(type(exc).__name__)\n"
        "    raise SystemExit(3)\n"
        "print(len(entries), ascii(entries[0].task_id))\n"
    )
    env = dict(os.environ)  # the child's environment, built at the call
    env.pop("PYTHONUTF8", None)
    env["LC_ALL"] = "C"
    env["LANG"] = "C"
    env["PYTHONCOERCECLOCALE"] = "0"
    # The tree the reader itself was imported from, not the package's own file: where
    # only some modules are loaded from a copy of the tree — the mutation gate does that —
    # the package's file would point the child at the original and prove nothing.
    env["PYTHONPATH"] = str(Path(reader.__file__).resolve().parents[2])
    said = subprocess.run(
        [sys.executable, "-X", "utf8=0", "-B", "-c", program, str(path)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert said.returncode == 0, said.stdout + said.stderr
    assert said.stdout.strip() == "1 'github:acme/r\\xe9po:101'"
    entries = read_results(path)
    assert [(one.task_id, one.passed) for one in entries] == [
        ("github:acme/répo:101", True),
    ]


def test_show_of_a_run_the_store_does_not_hold_is_one_line_naming_the_id(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _seed(tmp_path)
    code = cli.main(
        ["eval", "baseline", "show", "no-such-run", "--config", str(tmp_path / "assay-eval.yaml")]
    )
    assert code == 1
    err = capsys.readouterr().err
    assert len(err.splitlines()) == 1 and "no-such-run" in err


def test_a_baseline_blob_that_is_no_record_is_refused_naming_the_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A run whose ``baseline_json`` was written by anything other than the record
    command is refused in one line naming the run — the blob is bytes a host can write."""
    cat_dir = _seed(tmp_path)
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        store = EvalStore(cat)
        config = _cfg(cat_dir)
        from assay.eval.config import config_hash_without_budget, eval_config_hash
        from assay.eval.store import EvalArm
        from assay.eval.types import canonical_json

        store.create_run(
            run_id="blob-run",
            config_hash=eval_config_hash(config),
            config_hash_no_budget=config_hash_without_budget(config),
            config_blob=cat.put_blob(canonical_json(config).encode("utf-8")),
            task_set_hash=task_set_hash(_selection(cat_dir).tasks),
            prompt_hash=HASH,
            seed=11,
            sandbox_backend="human",
            budget_json="{}",
            assay_version="0.1.0",
            status="finished",
            baseline_json=json.dumps({"tasks": 2, "passed": 1}),
        )
        store.add_arm(EvalArm("blob-run", "human", HASH, "human", "", None, None, "human", "{}"))

    for blob in ('{"tasks": 2, "passed": 1}', "not json", "[]"):
        with FileCatalog(cat_dir) as cat:
            store = EvalStore(cat)
            with cat.transaction() as conn:
                conn.execute(
                    "UPDATE eval_runs SET baseline_json = ? WHERE run_id = 'blob-run'", (blob,)
                )
        code = cli.main(
            ["eval", "baseline", "show", "blob-run", "--config", str(tmp_path / "assay-eval.yaml")]
        )
        assert code == 1
        err = capsys.readouterr().err
        assert len(err.splitlines()) == 1 and err.startswith("assay: "), err
        assert "blob-run" in err


def test_show_of_a_set_aside_baseline_says_the_mark_before_the_record(
    tmp_path: Path,
) -> None:
    """The mark's line stands before the record's first line, the same words
    `eval status` prints: the replacement, the time in UTC, and the reason."""
    cat_dir = _seed(tmp_path)
    entries = read_results(_write(tmp_path, [{"task_id": T_A, "passed": True}]))
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        run_id = record_baseline(
            EvalStore(cat), cat, _cfg(cat_dir), _selection(cat_dir), entries, label=LABEL
        )
        store = EvalStore(cat)
        store.create_run(
            run_id="replacement",
            config_hash=HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash="sha256:" + "b" * 64,
            prompt_hash=HASH,
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        store.supersede(run_id, reason="recorded twice", by="replacement")

    from assay.eval.run import run_baseline_show
    from assay.eval.store import superseded_line

    with FileCatalog(cat_dir) as cat2:
        store = EvalStore(cat2)
        held_run = store.get_run(run_id)
        assert held_run is not None and held_run.superseded_at is not None
        want_mark = superseded_line(
            held_run.superseded_by,
            held_run.superseded_at,
            held_run.supersede_reason or "",
        )

    held = StringIO()
    code = run_baseline_show(_cfg(cat_dir), run_id, stream=held)
    said = held.getvalue()
    assert code == 0
    lines = said.splitlines()
    assert lines[0] == f"SUPERSEDED ({want_mark})"
    assert lines[1] == f"label: {LABEL}"


def test_show_of_a_set_aside_baseline_without_a_replacement_names_none(
    tmp_path: Path,
) -> None:
    cat_dir = _seed(tmp_path)
    entries = read_results(_write(tmp_path, [{"task_id": T_A, "passed": True}]))
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        run_id = record_baseline(
            EvalStore(cat), cat, _cfg(cat_dir), _selection(cat_dir), entries, label=LABEL
        )
        store = EvalStore(cat)
        store.supersede(run_id, reason="recorded twice")

    from assay.eval.run import run_baseline_show
    from assay.eval.store import superseded_line

    with FileCatalog(cat_dir) as cat2:
        store = EvalStore(cat2)
        held_run = store.get_run(run_id)
        assert held_run is not None and held_run.superseded_at is not None
        want_mark = superseded_line(None, held_run.superseded_at, held_run.supersede_reason or "")

    held = StringIO()
    code = run_baseline_show(_cfg(cat_dir), run_id, stream=held)
    said = held.getvalue()
    assert code == 0
    lines = said.splitlines()
    assert lines[0] == f"SUPERSEDED ({want_mark})"


def test_show_names_its_refusals_exactly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A run that is none, and a run that is no baseline, are each one line on stderr."""
    cat_dir = _seed(tmp_path, clock=FakeClock(NOW))
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        agent = "an-agent-run"
        store = EvalStore(cat)
        store.create_run(
            run_id=agent,
            config_hash=HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash=HASH,
            prompt_hash=HASH,
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )

    for run_id, said in (
        ("no-such-run", "assay: unknown eval run: 'no-such-run'"),
        (agent, f"assay: run {agent!r} is no baseline run"),
    ):
        code = eval_run.run_baseline_show(
            _cfg(cat_dir),
            run_id,
            catalog_factory=lambda root: FileCatalog(root),
        )
        assert code == 1
        assert capsys.readouterr().err.strip() == said


def test_show_says_nobody_where_no_recorder_was_named(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cat_dir = _seed(tmp_path, clock=FakeClock(NOW))
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        entries = read_results(_write(tmp_path, [{"task_id": T_A, "passed": True}]))
        run_id = record_baseline(
            EvalStore(cat), cat, _cfg(cat_dir), _selection(cat_dir), entries, label=LABEL
        )
    out = StringIO()

    code = eval_run.run_baseline_show(
        _cfg(cat_dir), run_id, stream=out, catalog_factory=lambda root: FileCatalog(root)
    )

    assert code == 0
    assert "by: nobody recorded\n" in out.getvalue()


def test_a_record_that_misses_its_recorder_or_its_instant_is_refused_one_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A run whose ``baseline_json`` carries a record with no recorder and no instant
    is refused in one line naming the run, and nothing is printed: the reader takes
    only records that carry all five keys, so `show` cannot crash reading a record it
    took."""
    cat_dir = _seed(tmp_path)
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        store = EvalStore(cat)
        config = _cfg(cat_dir)
        from assay.eval.config import config_hash_without_budget, eval_config_hash
        from assay.eval.store import EvalArm
        from assay.eval.types import canonical_json

        store.create_run(
            run_id="bare-run",
            config_hash=eval_config_hash(config),
            config_hash_no_budget=config_hash_without_budget(config),
            config_blob=cat.put_blob(canonical_json(config).encode("utf-8")),
            task_set_hash=task_set_hash(_selection(cat_dir).tasks),
            prompt_hash=HASH,
            seed=11,
            sandbox_backend="human",
            budget_json="{}",
            assay_version="0.1.0",
            status="finished",
            baseline_json=json.dumps({"label": "x", "tasks": 2, "passed": 1}),
        )
        store.add_arm(EvalArm("bare-run", "human", HASH, "human", "", None, None, "human", "{}"))

    code = cli.main(
        ["eval", "baseline", "show", "bare-run", "--config", str(tmp_path / "assay-eval.yaml")]
    )
    assert code == 1
    said = capsys.readouterr()
    assert said.out == ""
    assert len(said.err.splitlines()) == 1 and "bare-run" in said.err


@pytest.mark.parametrize(
    "record",
    [
        {"label": "x", "tasks": 2, "passed": 1},
        {"label": "x", "by": 3, "tasks": 2, "passed": 1},
        {"label": "x", "by": None, "tasks": 2, "passed": 1},
        {"label": "x", "by": None, "at": 3, "tasks": 2, "passed": 1},
    ],
    ids=["no-recorder", "recorder-no-str", "no-instant", "instant-no-str"],
)
def test_a_record_that_misses_its_recorder_or_its_instant_is_refused_naming_the_run(
    record: dict[str, Any],
) -> None:
    """The reader requires the recorder (a string or none) and the instant (a string)
    beside the label and the two counts: a record that misses one, or carries one of
    another type, is refused naming the run — `baseline show` prints both out of the
    record it takes, and a record without them crashed it."""
    with pytest.raises(BaselineError, match="run 'run-1'"):
        read_record("run-1", json.dumps(record))
