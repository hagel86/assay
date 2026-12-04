"""Acceptance tests for EV9: trial lifecycle (run_trial)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

from assay.catalog.store import FileCatalog
from assay.collect.validation import RunnerTimeout
from assay.eval.adapters.base import AgentReport, Invocation, Usage
from assay.eval.config import parse_eval_config
from assay.eval.grader import Grader
from assay.eval.patch import Extracted, extract_patch
from assay.eval.sandbox.base import ExecResult, SandboxError
from assay.eval.store import EvalArm, EvalStore, EvalTrial
from assay.eval.tasks import EvalTask
from assay.eval.trees import SourceTarget, TreeCache
from assay.eval.trial import TrialExecution, record_trial, render_prompt, run_trial
from assay.eval.types import EvalConfig
from assay.testing.fake_adapter import FakeAdapter, FakeAdapterStep
from assay.testing.fake_sandbox import FakeBackend, FakeExecStep
from assay.testing.fake_testrunner import FakeTestRunner
from assay.types import Outcome

_HASH = "sha256:" + "a" * 64


def _make_repo_and_task(tmp_path: Path) -> tuple[TreeCache, EvalTask]:
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo / "tests" / "test_app.py").write_text(
        "def test_p2p():\n    assert True\n", encoding="utf-8"
    )
    env = {
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_AUTHOR_NAME": "T",
        "GIT_AUTHOR_EMAIL": "t@e",
        "GIT_COMMITTER_NAME": "T",
        "GIT_COMMITTER_EMAIL": "t@e",
    }
    subprocess.run(["git", "-C", str(repo), "init", "--quiet"], env=env, check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], env=env, check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "base"], env=env, check=True, capture_output=True
    )
    base_sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    with_tests = tmp_path / "with_tests"
    shutil.copytree(repo, with_tests)
    (with_tests / "tests" / "test_app.py").write_text(
        "from app import add\n"
        "def test_p2p():\n    assert True\n"
        "def test_f2p():\n    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    ex = extract_patch(repo, with_tests)
    assert isinstance(ex, Extracted)

    task = EvalTask(
        task_id="github:org/repo:1",
        content_hash="sha256:" + "1" * 64,
        source_id="src1",
        base_commit=base_sha,
        image=_HASH,
        test_cmd=("pytest",),
        log_parser="pytest_json",
        problem_statement="Fix add(a, b) so 1+2==3\nCANARY:c-1\n",
        test_patch=ex.patch,
        fail_to_pass=("tests/test_app.py::test_f2p",),
        pass_to_pass=("tests/test_app.py::test_p2p",),
        human_minutes=10.0,
        human_bucket="under_15_min",
        hints=None,
        visibility="public",
    )
    trees = TreeCache(tmp_path / "tree-cache", provider_for=lambda _: SourceTarget(str(repo)))
    return trees, task


def _config(tmp_path: Path) -> EvalConfig:
    return parse_eval_config(
        {
            "schema_version": 1,
            "catalog": f"file://{tmp_path / 'cat'}",
            "workdir": str(tmp_path / "work"),
            "budget": {"max_trials": 20, "max_wall_hours": 1},
            "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/agent"]}},
            "arms": [
                {"id": "arm-a", "harness": "fake", "model": "m1"},
                {"id": "arm-b", "harness": "fake", "model": "m2"},
            ],
        }
    )


def _setup_trial(
    cat: FileCatalog, run_id: str = "run-1", arm_id: str = "arm-a"
) -> tuple[EvalStore, EvalTrial]:
    store = EvalStore(cat)
    if store.get_run(run_id) is None:
        store.create_run(
            run_id=run_id,
            config_hash=_HASH,
            config_blob=_HASH,
            task_set_hash=_HASH,
            prompt_hash=_HASH,
            seed=11,
            sandbox_backend="docker",
            budget_json='{"max_trials": 20, "max_wall_hours": 1}',
            assay_version="0.1.0",
        )
    store.add_arm(
        EvalArm(
            run_id=run_id,
            arm_id=arm_id,
            fingerprint=_HASH,
            harness="fake",
            harness_version="1.0",
            bundle_digest=None,
            credential=None,
            model="m1",
            params_json="{}",
        )
    )
    (trial,) = store.plan_trials(run_id, [(arm_id, "github:org/repo:1", 0)])
    return store, trial


def _pass_log() -> str:
    return json.dumps(
        {
            "exitcode": 0,
            "tests": [
                {"nodeid": "tests/test_app.py::test_f2p", "outcome": "passed"},
                {"nodeid": "tests/test_app.py::test_p2p", "outcome": "passed"},
            ],
            "summary": {"total": 2},
        }
    )


def _step_ok(crashed: bool = False) -> FakeAdapterStep:
    return FakeAdapterStep(
        invocation=Invocation(argv=("/bin/fake",), env={}, stdin="p", files={"prompt.txt": b"p"}),
        report=AgentReport(usage=Usage(100, 50), events=(), crashed=crashed),
    )


def test_passing_trial_records_blobs_scrubs_canary_and_cleans_workdir(tmp_path: Path) -> None:
    trees, task = _make_repo_and_task(tmp_path)
    cfg = _config(tmp_path)
    canary = "sk-ant-api03-CanarySecret99887766"

    with FileCatalog(tmp_path / "cat") as cat:
        store, trial = _setup_trial(cat)
        adapter = FakeAdapter(script=[_step_ok()])
        sandbox = FakeBackend(
            script=[
                FakeExecStep(
                    result=ExecResult(
                        exit_code=0,
                        timed_out=False,
                        stdout=f"fixed using {canary}",
                        stderr="",
                        truncated=False,
                        wall_seconds=1.2,
                    ),
                    mutate=lambda w: (w / "app.py").write_text(
                        "def add(a, b):\n    return a + b\n", encoding="utf-8"
                    ),
                )
            ]
        )
        grader = Grader(FakeTestRunner([(0, _pass_log())]))

        res = run_trial(
            trial,
            task,
            cfg.arms[0],
            adapter,
            sandbox,
            trees,
            grader,
            store,
            cat,
            cfg,
            workdir=tmp_path / "work",
            secrets=(canary,),
        )
        assert res.outcome is Outcome.PASSED
        assert res.score == 1
        assert res.trial.patch_ref is not None
        assert "return a + b" in cat.get_blob(res.trial.patch_ref).decode("utf-8")
        assert res.trial.agent_log_ref is not None
        agent_log = cat.get_blob(res.trial.agent_log_ref).decode("utf-8")
        assert canary not in agent_log
        assert "***" in agent_log
        assert not (tmp_path / "work" / "trials" / trial.trial_id).exists()

        # SandboxSpec never saw canary or gold patch
        spec = sandbox.specs[0]
        assert all(canary not in v for v in spec.env.values())
        assert all(canary.encode() not in b for b in spec.input_files.values())

        # Re-running an already done trial is idempotent (no new sandbox call)
        calls_before = len(sandbox.calls)
        again = run_trial(
            res.trial,
            task,
            cfg.arms[0],
            adapter,
            sandbox,
            trees,
            grader,
            store,
            cat,
            cfg,
            workdir=tmp_path / "work",
        )
        assert again.outcome is Outcome.PASSED
        assert len(sandbox.calls) == calls_before


def test_prompt_hash_identical_across_arms(tmp_path: Path) -> None:
    _, task = _make_repo_and_task(tmp_path)
    cfg = _config(tmp_path)
    p1 = render_prompt(cfg.prompt, task)
    p2 = render_prompt(cfg.prompt, task)
    assert p1 == p2
    assert hashlib.sha256(p1.encode()).hexdigest() == hashlib.sha256(p2.encode()).hexdigest()
    assert task.problem_statement in p1


def test_timeout_crash_rejected_patch_and_infra_retries(tmp_path: Path) -> None:
    trees, task = _make_repo_and_task(tmp_path)
    cfg = _config(tmp_path)

    with FileCatalog(tmp_path / "cat") as cat:
        # 1. Timeout: grading still runs, outcome TIMEOUT, score 0
        store, t1 = _setup_trial(cat, run_id="r-timeout")
        runner1 = FakeTestRunner([(0, _pass_log())])
        res1 = run_trial(
            t1,
            task,
            cfg.arms[0],
            FakeAdapter(script=[_step_ok()]),
            FakeBackend(
                script=[
                    FakeExecStep(
                        result=ExecResult(
                            exit_code=None,
                            timed_out=True,
                            stdout="",
                            stderr="",
                            truncated=False,
                            wall_seconds=30.0,
                        )
                    )
                ]
            ),
            trees,
            Grader(runner1),
            store,
            cat,
            cfg,
            workdir=tmp_path / "work",
        )
        assert res1.outcome is Outcome.TIMEOUT
        assert res1.score == 0
        assert len(runner1.calls) == 1

        # 2. Harness crash with empty patch -> HARNESS_CRASH, score 0
        _, t2 = _setup_trial(cat, run_id="r-crash")
        res2 = run_trial(
            t2,
            task,
            cfg.arms[0],
            FakeAdapter(script=[_step_ok(crashed=True)]),
            FakeBackend(
                script=[
                    FakeExecStep(
                        result=ExecResult(
                            exit_code=2,
                            timed_out=False,
                            stdout="",
                            stderr="boom",
                            truncated=False,
                            wall_seconds=0.5,
                        )
                    )
                ]
            ),
            trees,
            Grader(FakeTestRunner([])),
            store,
            cat,
            cfg,
            workdir=tmp_path / "work",
        )
        assert res2.outcome is Outcome.HARNESS_CRASH
        assert res2.score == 0

        # 3. Rejected patch (symlink) -> INVALID, score 0, grader NOT called
        _, t3 = _setup_trial(cat, run_id="r-invalid")
        runner3 = FakeTestRunner([])
        res3 = run_trial(
            t3,
            task,
            cfg.arms[0],
            FakeAdapter(script=[_step_ok()]),
            FakeBackend(
                script=[
                    FakeExecStep(
                        result=ExecResult(
                            exit_code=0,
                            timed_out=False,
                            stdout="",
                            stderr="",
                            truncated=False,
                            wall_seconds=0.5,
                        ),
                        mutate=lambda w: os.symlink("/etc/passwd", w / "badlink"),
                    )
                ]
            ),
            trees,
            Grader(runner3),
            store,
            cat,
            cfg,
            workdir=tmp_path / "work",
        )
        assert res3.outcome is Outcome.INVALID
        assert res3.score == 0
        assert len(runner3.calls) == 0

        # 4. Backend raising infra error -> 3 retries, INFRA_ERROR, score None, workdir cleaned
        _, t4 = _setup_trial(cat, run_id="r-infra")
        sb4 = FakeBackend(
            script=[
                FakeExecStep(
                    result=ExecResult(0, False, "", "", False, 0.0),
                    raise_error=SandboxError("docker daemon down"),
                )
                for _ in range(3)
            ]
        )
        res4 = run_trial(
            t4,
            task,
            cfg.arms[0],
            FakeAdapter(script=[_step_ok(), _step_ok(), _step_ok()]),
            sb4,
            trees,
            Grader(FakeTestRunner([])),
            store,
            cat,
            cfg,
            workdir=tmp_path / "work",
        )
        assert res4.outcome is Outcome.INFRA_ERROR
        assert res4.score is None
        assert sum(1 for op, _ in sb4.calls if op == "exec") == 3
        assert not (tmp_path / "work" / "trials" / t4.trial_id).exists()

        # 5. Grader INFRA_ERROR keeps score None
        _, t5 = _setup_trial(cat, run_id="r-ginfra")
        res5 = run_trial(
            t5,
            task,
            cfg.arms[0],
            FakeAdapter(script=[_step_ok()]),
            FakeBackend(script=[FakeExecStep(result=ExecResult(0, False, "", "", False, 0.2))]),
            trees,
            Grader(FakeTestRunner([RunnerTimeout("t"), RunnerTimeout("t"), RunnerTimeout("t")])),
            store,
            cat,
            cfg,
            workdir=tmp_path / "work",
        )
        assert res5.outcome is Outcome.INFRA_ERROR
        assert res5.score is None


def _run_agent_exit(
    tmp_path: Path, cat: FileCatalog, run_id: str, exit_code: int
) -> Outcome | None:
    trees, task = _make_repo_and_task(tmp_path / run_id)
    cfg = _config(tmp_path / run_id)
    store, trial = _setup_trial(cat, run_id=run_id)
    # No stdout: docker's own failure and an agent that died both look like this.
    res = run_trial(
        trial,
        task,
        cfg.arms[0],
        FakeAdapter(script=[_step_ok(crashed=True)]),
        FakeBackend(
            script=[
                FakeExecStep(
                    result=ExecResult(exit_code, False, "", "docker: daemon error", False, 0.1)
                )
            ]
        ),
        trees,
        Grader(FakeTestRunner([])),
        store,
        cat,
        cfg,
        workdir=tmp_path / run_id / "work",
    )
    assert res.score is None or res.score == 0
    return res.outcome


def test_docker_exit_125_is_an_infra_error_not_a_harness_crash(tmp_path: Path) -> None:
    # 125 is docker's own exit code: the daemon failed and the container never ran.
    # Nothing the harness did, so it is not charged to the harness as a crash; it is
    # infrastructure, which a resume retries.
    with FileCatalog(tmp_path / "cat") as cat:
        assert _run_agent_exit(tmp_path, cat, "r-docker-125", 125) is Outcome.INFRA_ERROR

        # The control: the agent itself dying with a non-zero code is still its crash.
        assert _run_agent_exit(tmp_path, cat, "r-crash-2", 2) is Outcome.HARNESS_CRASH
        assert _run_agent_exit(tmp_path, cat, "r-crash-137", 137) is Outcome.HARNESS_CRASH

        rows = {r.run_id: r for r in EvalStore(cat).trials("r-docker-125")}
        assert rows["r-docker-125"].error_code == "docker_daemon_error"


def test_a_harness_that_ran_out_of_time_timed_out_however_it_reported(tmp_path: Path) -> None:
    # A harness killed at the time limit does not get to say how the trial ended. Its
    # report comes out crashed, and an agent that had written nothing leaves an unchanged
    # tree, which is exactly what a crash with no diff looks like. The clock ended the
    # trial, so it is a timeout. The difference is not a label: a crash is dropped from
    # the crash-adjusted pass rate and a timeout counts as a failure, so charging this to
    # the harness would flatter that rate.
    with FileCatalog(tmp_path / "cat") as cat:
        run_id = "r-timeout-crash"
        trees, task = _make_repo_and_task(tmp_path / run_id)
        cfg = _config(tmp_path / run_id)
        store, trial = _setup_trial(cat, run_id=run_id)
        runner = FakeTestRunner([(0, _pass_log())])
        res = run_trial(
            trial,
            task,
            cfg.arms[0],
            FakeAdapter(script=[_step_ok(crashed=True)]),
            FakeBackend(script=[FakeExecStep(result=ExecResult(None, True, "", "", False, 30.0))]),
            trees,
            Grader(runner),
            store,
            cat,
            cfg,
            workdir=tmp_path / run_id / "work",
        )
        assert res.outcome is Outcome.TIMEOUT
        assert res.error_code == "agent_timeout"
        assert res.score == 0
        # Graded like any other timeout, not settled before the grader runs.
        assert len(runner.calls) == 1


def test_record_trial_persists_the_provider_signal(tmp_path: Path) -> None:
    # A sandbox reports why a credential-backed arm could not reach its provider (a 429,
    # a rejected token). EV14b and EV16 read it back from the run, so recording a trial
    # must keep it: it was carried on TrialExecution and dropped at the store.
    with FileCatalog(tmp_path / "cat") as cat:
        store, trial = _setup_trial(cat, run_id="r-signal")
        execution = TrialExecution(
            trial_id=trial.trial_id,
            outcome=Outcome.INFRA_ERROR,
            error_code="provider_limit",
            provider_signal="rate_limit",
        )
        recorded = record_trial(store, cat, execution)
        assert recorded.outcome is Outcome.INFRA_ERROR

        row = next(r for r in store.trials("r-signal") if r.trial_id == trial.trial_id)
        assert row.provider_signal == "rate_limit"

        # A trial with no signal stores none, rather than a placeholder.
        _, trial_plain = _setup_trial(cat, run_id="r-plain")
        record_trial(
            store,
            cat,
            TrialExecution(trial_id=trial_plain.trial_id, outcome=Outcome.PASSED, f2p_passed=1),
        )
        plain = next(r for r in store.trials("r-plain") if r.trial_id == trial_plain.trial_id)
        assert plain.provider_signal is None
