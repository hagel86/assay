"""Acceptance tests for EV9: trial lifecycle (run_trial)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from conftest import copy_work_tree

from assay.catalog.store import FileCatalog
from assay.collect.validation import RunnerTimeout
from assay.eval.adapters.base import AgentReport, Invocation, Usage
from assay.eval.adapters.cli_adapter import CliAdapter
from assay.eval.config import parse_eval_config
from assay.eval.grader import Grader
from assay.eval.patch import Extracted, extract_patch
from assay.eval.sandbox.base import (
    EgressDenial,
    EgressDenials,
    ExecResult,
    SandboxError,
)
from assay.eval.store import EvalArm, EvalStore, EvalTrial
from assay.eval.tasks import EvalTask
from assay.eval.trees import SourceTarget, TreeCache
from assay.eval.trial import (
    TrialError,
    TrialExecution,
    TrialOutcome,
    record_trial,
    render_prompt,
    run_trial,
)
from assay.eval.types import EvalConfig
from assay.testing.fake_adapter import FakeAdapter, FakeAdapterStep
from assay.testing.fake_gateway_docker import GATEWAY_IMAGE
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
    copy_work_tree(repo, with_tests)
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


# ---- EV14b: a trial with a credential goes through its sandbox's gateway --------------

_TOKEN_ENV = "ASSAY_TEST_MODEL_TOKEN"
_CANARY = "sk-ant-oat01-CANARY-REAL-TOKEN-0123456789abcdef"
_FIXED_ADD = "def add(a, b):\n    return a + b\n"
# What a step says it would return when it raises instead.
_NEVER_RETURNED = ExecResult(0, False, "", "", False, 0.0)


def _fix_add(work: Path) -> None:
    (work / "app.py").write_text(_FIXED_ADD, encoding="utf-8")


def _egress_config(tmp_path: Path, **arm: Any) -> EvalConfig:
    """One arm behind a credential, on a harness that takes the gateway URL and placeholder."""
    return parse_eval_config(
        {
            "schema_version": 1,
            "catalog": f"file://{tmp_path / 'cat'}",
            "workdir": str(tmp_path / "work"),
            # Token caps are mandatory for an arm behind a gateway (6.4).
            "budget": {
                "max_trials": 20,
                "max_wall_hours": 1,
                "max_tokens": 1_000_000,
                "max_tokens_per_trial": 100_000,
            },
            "harnesses": {
                "cc": {
                    "adapter": "cli",
                    "command": ["/bin/agent", "--base-url", "{base_url}"],
                    "env": {
                        "ANTHROPIC_BASE_URL": "{base_url}",
                        "CLAUDE_CODE_OAUTH_TOKEN": "{credential}",
                        "DISABLE_TELEMETRY": "1",
                    },
                }
            },
            "arms": [{"id": "cc", "harness": "cc", "model": "m1", "credential": "sub", **arm}],
            "credentials": {
                "sub": {
                    "env_var": "CLAUDE_CODE_OAUTH_TOKEN",
                    "hosts": ["api.anthropic.com"],
                    "source_env": _TOKEN_ENV,
                }
            },
            # An arm behind a credential on the docker backend needs the gateway's image.
            "sandbox": {"gateway_image": GATEWAY_IMAGE},
        }
    )


def _fake_placeholder(trial: EvalTrial) -> str:
    """What the scripted sandbox hands the trial's first attempt (see ``FakeBackend.create``)."""
    return f"fake-placeholder-assay-eval-{trial.trial_id}-0"


def _egress_trial(
    tmp_path: Path,
    cat: FileCatalog,
    run_id: str,
    step: FakeExecStep | Callable[[EvalTrial], FakeExecStep],
    *,
    attempts: int = 3,
    **arm: Any,
) -> tuple[TrialOutcome, FakeBackend, FakeTestRunner]:
    """One credentialed trial through the real ``cli`` adapter and a scripted sandbox."""
    trees, task = _make_repo_and_task(tmp_path / run_id)
    cfg = _egress_config(tmp_path / run_id, **arm)
    store, trial = _setup_trial(cat, run_id=run_id)
    make = (lambda _: step) if isinstance(step, FakeExecStep) else step
    sandbox = FakeBackend(script=[make(trial)])
    runner = FakeTestRunner([(0, _pass_log())])
    outcome = run_trial(
        trial,
        task,
        cfg.arms[0],
        CliAdapter(cfg.harness_by_name("cc")),
        sandbox,
        trees,
        Grader(runner),
        store,
        cat,
        cfg,
        workdir=tmp_path / run_id / "work",
        infra_max_attempts=attempts,
    )
    return outcome, sandbox, runner


def test_the_invocation_is_rendered_again_once_the_sandbox_exists(tmp_path: Path) -> None:
    # The gateway's address is chosen when it starts and the placeholder when its session
    # opens, both inside `create`. So the rendering that fills the spec cannot have them,
    # and the one the agent runs with is made after `create`, from what the handle carries.
    ran = FakeExecStep(result=ExecResult(0, False, "", "", False, 1.0), mutate=_fix_add)
    with FileCatalog(tmp_path / "cat") as cat:
        outcome, sandbox, _ = _egress_trial(tmp_path, cat, "r-render", ran)
        assert outcome.outcome is Outcome.PASSED
    (spec,) = sandbox.specs
    placeholder = f"fake-placeholder-{spec.name}"
    # Given to `create`: the allowlist, with nothing yet where the sandbox's two go.
    assert dict(spec.env) == {
        "ANTHROPIC_BASE_URL": "",
        "CLAUDE_CODE_OAUTH_TOKEN": "",
        "DISABLE_TELEMETRY": "1",
    }
    # Given to `exec`: the same, filled in from the handle.
    ((_, given),) = [call for call in sandbox.calls if call[0] == "exec"]
    argv, stdin, _, _ = cast(tuple[Any, ...], given)
    assert argv == ("/bin/agent", "--base-url", "https://api.anthropic.com")
    assert stdin is None
    assert sandbox.exec_envs == [
        {
            "ANTHROPIC_BASE_URL": "https://api.anthropic.com",
            "CLAUDE_CODE_OAUTH_TOKEN": placeholder,
            "DISABLE_TELEMETRY": "1",
        }
    ]


def test_the_spec_names_the_models_the_trial_may_ask_for(tmp_path: Path) -> None:
    # The gateway refuses a model the trial was not told it may use. An arm that lists
    # none is allowed its own model.
    ran = FakeExecStep(result=ExecResult(0, False, "", "", False, 1.0), mutate=_fix_add)
    with FileCatalog(tmp_path / "cat") as cat:
        _, own_model, _ = _egress_trial(tmp_path, cat, "r-model-own", ran)
        _, listed, _ = _egress_trial(
            tmp_path, cat, "r-model-list", ran, allowed_models=["m1", "background"]
        )
    assert own_model.specs[0].allowed_models == ("m1",)
    assert listed.specs[0].allowed_models == ("m1", "background")


def test_a_rejected_credential_ends_the_trial_as_infra_even_with_a_patch(tmp_path: Path) -> None:
    # The provider would not take the credential. What the agent wrote after that cannot
    # be trusted as its work (D9): the patch is kept to look at, and is not graded.
    refused = ExecResult(0, False, "", "", False, 1.0, provider_signal="credential_rejected")
    with FileCatalog(tmp_path / "cat") as cat:
        outcome, _, runner = _egress_trial(
            tmp_path, cat, "r-rejected", FakeExecStep(result=refused, mutate=_fix_add)
        )
    assert (outcome.outcome, outcome.error_code, outcome.score) == (
        Outcome.INFRA_ERROR,
        "credential_rejected",
        None,
    )
    assert outcome.trial.patch_ref is not None
    assert outcome.trial.provider_signal == "credential_rejected"
    assert runner.calls == []


def test_a_provider_limit_is_infra_without_a_patch_and_only_a_flag_with_one(
    tmp_path: Path,
) -> None:
    # Cut off by the provider with nothing produced: the platform's doing, which a resume
    # retries. The same after the agent had written its fix: the work is graded as it is.
    limited = ExecResult(1, False, "", "429", False, 1.0, provider_signal="provider_limit")
    with FileCatalog(tmp_path / "cat") as cat:
        nothing, _, runner_none = _egress_trial(
            tmp_path, cat, "r-limit-none", FakeExecStep(result=limited)
        )
        something, _, runner_some = _egress_trial(
            tmp_path, cat, "r-limit-some", FakeExecStep(result=limited, mutate=_fix_add)
        )
    assert (nothing.outcome, nothing.error_code, nothing.score) == (
        Outcome.INFRA_ERROR,
        "provider_limit",
        None,
    )
    assert runner_none.calls == []
    assert (something.outcome, something.error_code, something.score) == (Outcome.PASSED, None, 1)
    assert len(runner_some.calls) == 1
    assert "provider_limit_seen" in nothing.trial.flags
    assert "provider_limit_seen" in something.trial.flags


def test_a_provider_error_is_infra_without_a_patch_and_only_a_flag_with_one(
    tmp_path: Path,
) -> None:
    # The provider's own errors are the limit's equals (SPEC.md, 4.7, lists "rate limit,
    # 5xx" alike). With nothing produced: the platform's doing, which a resume retries, and
    # not the harness's crash. With a patch, the work is graded as it is.
    errored = ExecResult(1, False, "", "503", False, 1.0, provider_signal="provider_error")
    with FileCatalog(tmp_path / "cat") as cat:
        nothing, _, runner_none = _egress_trial(
            tmp_path, cat, "r-error-none", FakeExecStep(result=errored)
        )
        something, _, runner_some = _egress_trial(
            tmp_path, cat, "r-error-some", FakeExecStep(result=errored, mutate=_fix_add)
        )
    assert (nothing.outcome, nothing.error_code, nothing.score) == (
        Outcome.INFRA_ERROR,
        "provider_error",
        None,
    )
    assert runner_none.calls == []
    assert (something.outcome, something.error_code, something.score) == (Outcome.PASSED, None, 1)
    assert len(runner_some.calls) == 1
    assert "provider_error_seen" in nothing.trial.flags
    assert "provider_error_seen" in something.trial.flags


@pytest.mark.parametrize("signal", ["provider_limit", "provider_error"])
def test_a_patch_whose_trial_ran_out_of_time_in_a_storm_is_the_platform_s_and_is_not_graded(
    tmp_path: Path, signal: str
) -> None:
    # The clock ran out while the provider was refusing, by its limit or by an error of its
    # own. The agent was not working in that time (SPEC.md, 4.5: working time counts only
    # time spent working, not retrying on a rate limit), so the time is not the agent's
    # spent. That is the platform's doing, which a resume retries, and not a timeout of the
    # agent's: the patch is kept to look at, and is not graded.
    stormed = ExecResult(None, True, "", "503", False, 30.0, provider_signal=signal)
    with FileCatalog(tmp_path / "cat") as cat:
        ended, _, runner = _egress_trial(
            tmp_path, cat, f"r-stormed-{signal}", FakeExecStep(result=stormed, mutate=_fix_add)
        )
    assert (ended.outcome, ended.error_code, ended.score) == (Outcome.INFRA_ERROR, signal, None)
    assert ended.trial.patch_ref is not None
    assert f"{signal}_seen" in ended.trial.flags
    assert runner.calls == []

    # The control: out of time with the provider answering. The time is the agent's own, and
    # what it wrote is graded as a timeout is.
    slow = ExecResult(None, True, "", "", False, 30.0)
    with FileCatalog(tmp_path / "cat") as cat:
        timed_out, _, runner_slow = _egress_trial(
            tmp_path, cat, f"r-slow-{signal}", FakeExecStep(result=slow, mutate=_fix_add)
        )
    assert (timed_out.outcome, timed_out.error_code, timed_out.score) == (
        Outcome.TIMEOUT,
        "agent_timeout",
        0,
    )
    assert len(runner_slow.calls) == 1


def test_a_spent_token_budget_is_a_timeout_without_a_patch_and_only_a_flag_with_one(
    tmp_path: Path,
) -> None:
    # The trial spent its own per-trial cap, and the gateway turned the rest of its calls
    # away. That is the trial's doing and not the platform's, so it is scored and not
    # excluded: with nothing produced it is a timeout; with a patch the work is graded.
    spent = ExecResult(1, False, "", "429", False, 1.0, provider_signal="token_budget_exceeded")
    with FileCatalog(tmp_path / "cat") as cat:
        nothing, sandbox, runner_none = _egress_trial(
            tmp_path, cat, "r-spent-none", FakeExecStep(result=spent)
        )
        something, _, runner_some = _egress_trial(
            tmp_path, cat, "r-spent-some", FakeExecStep(result=spent, mutate=_fix_add)
        )
    assert (nothing.outcome, nothing.error_code, nothing.score) == (
        Outcome.TIMEOUT,
        "token_budget_exceeded",
        0,
    )
    assert runner_none.calls == []
    assert "token_budget_exceeded" in nothing.trial.flags
    assert (something.outcome, something.error_code, something.score) == (Outcome.PASSED, None, 1)
    assert len(runner_some.calls) == 1
    assert "token_budget_exceeded" in something.trial.flags
    # The cap the gateway is to enforce is the run's, handed over with the sandbox's spec.
    (spec,) = sandbox.specs
    assert spec.token_budget == 100_000


def _plain_trial(
    tmp_path: Path, cat: FileCatalog, run_id: str, step: FakeExecStep, *, cap: int
) -> tuple[TrialOutcome, FakeBackend, FakeTestRunner]:
    """One trial with no credential, so no gateway, on an adapter that reports 150 tokens."""
    trees, task = _make_repo_and_task(tmp_path / run_id)
    cfg = _config(tmp_path / run_id)
    cfg = replace(cfg, budget=replace(cfg.budget, max_tokens_per_trial=cap))
    store, trial = _setup_trial(cat, run_id=run_id)
    sandbox = FakeBackend(script=[step])
    runner = FakeTestRunner([(0, _pass_log())])
    outcome = run_trial(
        trial,
        task,
        cfg.arms[0],
        FakeAdapter(script=[_step_ok()]),
        sandbox,
        trees,
        Grader(runner),
        store,
        cat,
        cfg,
        workdir=tmp_path / run_id / "work",
    )
    return outcome, sandbox, runner


def test_usage_an_adapter_reports_is_checked_against_the_per_trial_cap_after_the_trial(
    tmp_path: Path,
) -> None:
    # No gateway here, so nothing can stop the trial half way. What the adapter says the
    # trial spent is checked once it is over, and a trial over the cap is treated as one
    # the gateway cut off.
    ran = ExecResult(0, False, "", "", False, 1.0)
    with FileCatalog(tmp_path / "cat") as cat:
        over, _, runner_over = _plain_trial(
            tmp_path, cat, "r-adapter-kept", FakeExecStep(result=ran, mutate=_fix_add), cap=100
        )
        at_it, _, _ = _plain_trial(
            tmp_path, cat, "r-adapter-at", FakeExecStep(result=ran, mutate=_fix_add), cap=150
        )
        nothing, sandbox, runner_none = _plain_trial(
            tmp_path, cat, "r-adapter-none", FakeExecStep(result=ran), cap=100
        )
    assert (over.outcome, over.error_code, over.score) == (Outcome.PASSED, None, 1)
    assert len(runner_over.calls) == 1
    assert "token_budget_exceeded" in over.trial.flags
    # At the cap is not over it.
    assert at_it.outcome is Outcome.PASSED
    assert "token_budget_exceeded" not in at_it.trial.flags
    assert (nothing.outcome, nothing.error_code, nothing.score) == (
        Outcome.TIMEOUT,
        "token_budget_exceeded",
        0,
    )
    assert runner_none.calls == []
    assert sandbox.specs[0].token_budget == 100


def test_denials_are_counted_and_flagged_on_the_trial_and_change_no_outcome(
    tmp_path: Path,
) -> None:
    at = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
    refused = (
        EgressDenial(time=at, host="172.18.0.1", port=40001, reason="bad_credential"),
        EgressDenial(time=at, host="172.18.0.1", port=40001, reason="path"),
    )
    ran = FakeExecStep(result=ExecResult(0, False, "", "", False, 1.0), mutate=_fix_add)
    with FileCatalog(tmp_path / "cat") as cat:
        denied, _, _ = _egress_trial(tmp_path, cat, "r-denied", replace(ran, denials=refused))
        clean, _, _ = _egress_trial(tmp_path, cat, "r-clean", ran)
    assert denied.outcome is Outcome.PASSED
    assert denied.trial.egress_denied == 2
    assert "egress_denied" in denied.trial.flags
    assert clean.outcome is Outcome.PASSED
    assert clean.trial.egress_denied == 0
    assert "egress_denied" not in clean.trial.flags


def test_refusals_the_gateway_counted_and_did_not_keep_are_counted_on_the_trial(
    tmp_path: Path,
) -> None:
    # The gateway keeps the first of a trial's refusals one by one and counts the rest,
    # since its state is read back through a call with a cap on its answer. The count on
    # the trial is of every one of them.
    at = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
    kept = (EgressDenial(time=at, host="172.18.0.1", port=40001, reason="bad_credential"),)
    refused = EgressDenials(kept, (("bad_credential", 800),))
    ran = FakeExecStep(result=ExecResult(0, False, "", "", False, 1.0), mutate=_fix_add)
    with FileCatalog(tmp_path / "cat") as cat:
        denied, _, _ = _egress_trial(tmp_path, cat, "r-counted", replace(ran, denials=refused))
    assert denied.outcome is Outcome.PASSED
    assert denied.trial.egress_denied == 800
    assert "egress_denied" in denied.trial.flags


def test_a_trial_s_count_of_what_it_was_refused_is_of_every_one_before_anything_is_kept() -> None:
    # Read off the trial as it ends, before the store has it: as the Docker egress harness
    # reads it. The first refusals one by one, and every refusal under its reason.
    at = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
    kept = (EgressDenial(time=at, host="172.18.0.1", port=40001, reason="bad_credential"),)
    refused = EgressDenials(kept, (("bad_credential", 800), ("path", 2)))
    execution = TrialExecution(trial_id="t-1", outcome=Outcome.PASSED, denials=refused)
    assert execution.egress_denied == 802
    assert tuple(execution.denials) == kept


def test_neither_the_token_nor_the_placeholder_is_in_anything_a_trial_stores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # The token sits where a gateway would read it; nothing in a trial may pick it up. The
    # placeholder is the agent's to spend, and an agent may print it or write it into a
    # file. Neither may be in a blob, a database field, a log line or a stored message.
    monkeypatch.setenv(_TOKEN_ENV, _CANARY)
    caplog.set_level(logging.DEBUG)

    def leaker(trial: EvalTrial) -> FakeExecStep:
        key = _fake_placeholder(trial)

        def agent_wrote(work: Path) -> None:
            (work / "app.py").write_text(f"# my key: {key}\n{_FIXED_ADD}", encoding="utf-8")

        return FakeExecStep(
            result=ExecResult(0, False, f"authorized as {key}", "", False, 1.0),
            mutate=agent_wrote,
        )

    def repeats(trial: EvalTrial) -> FakeExecStep:
        key = _fake_placeholder(trial)
        return FakeExecStep(
            result=_NEVER_RETURNED, raise_error=SandboxError(f"container had {key}")
        )

    with FileCatalog(tmp_path / "cat") as cat:
        kept, _, _ = _egress_trial(tmp_path, cat, "r-leak", leaker)
        failed, _, _ = _egress_trial(tmp_path, cat, "r-leak-msg", repeats, attempts=1)
        assert kept.outcome is Outcome.PASSED
        assert failed.outcome is Outcome.INFRA_ERROR
    stored = {path: path.read_bytes() for path in (tmp_path / "cat").rglob("*") if path.is_file()}
    assert any(path.name == "catalog.sqlite" for path in stored)
    for secret in (_CANARY, _fake_placeholder(kept.trial), _fake_placeholder(failed.trial)):
        assert secret not in caplog.text
        for path, data in stored.items():
            assert secret.encode("utf-8") not in data, path


def test_no_exception_leaves_a_trial_with_the_placeholder_in_its_message(tmp_path: Path) -> None:
    # A backend can fail in any way at all. Whatever it says on the way out is scrubbed
    # before it leaves the trial, the one place that knows the placeholder.
    def blows_up(trial: EvalTrial) -> FakeExecStep:
        key = _fake_placeholder(trial)
        return FakeExecStep(
            result=_NEVER_RETURNED, raise_error=RuntimeError(f"bug: argv was --token {key}")
        )

    with FileCatalog(tmp_path / "cat") as cat:
        with pytest.raises(TrialError, match="bug: argv was --token \\*\\*\\*") as caught:
            _egress_trial(tmp_path, cat, "r-escaped", blows_up, attempts=1)
    assert "fake-placeholder-" not in str(caught.value)


def test_the_spec_names_the_harness_binary_the_invocation_runs(tmp_path: Path) -> None:
    # A policy that lets the harness reach its credential's host has to know which binary it
    # is (EV20): the spec carries the invocation's own first word.
    trees, task = _make_repo_and_task(tmp_path)
    cfg = _config(tmp_path)
    with FileCatalog(tmp_path / "cat") as cat:
        store, trial = _setup_trial(cat)
        sandbox = FakeBackend(
            script=[
                FakeExecStep(
                    result=ExecResult(
                        exit_code=0,
                        timed_out=False,
                        stdout="",
                        stderr="",
                        truncated=False,
                        wall_seconds=0.1,
                    )
                )
            ]
        )
        res = run_trial(
            trial,
            task,
            cfg.arms[0],
            FakeAdapter(script=[_step_ok()]),
            sandbox,
            trees,
            Grader(FakeTestRunner([(0, _pass_log())])),
            store,
            cat,
            cfg,
            workdir=tmp_path / "work",
            secrets=(),
        )
    assert res.outcome is Outcome.PASSED
    assert sandbox.specs[0].agent_binary == "/bin/fake"
