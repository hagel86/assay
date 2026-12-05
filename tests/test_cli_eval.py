"""Acceptance tests for EV10b: eval CLI commands (tasks, status, run)."""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from assay import cli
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
from assay.eval.adapters.base import AgentReport, Invocation
from assay.eval.grader import Grader
from assay.eval.patch import Extracted, extract_patch
from assay.eval.sandbox.base import ExecResult
from assay.eval.sandbox.docker_backend import DockerBackend
from assay.eval.store import EvalArm, EvalStore
from assay.eval.trees import SourceTarget, TreeCache
from assay.testing.fake_adapter import FakeAdapter
from assay.testing.fake_gateway_docker import GATEWAY_IMAGE, FakeGatewayDocker
from assay.testing.fake_sandbox import FakeBackend, FakeExecStep
from assay.testing.fake_testrunner import FakeTestRunner
from assay.types import Outcome

_HASH = "sha256:" + "a" * 64
_TOKEN_ENV = "ASSAY_CLAUDE_TOKEN"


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


def _seed_catalog_and_trees(tmp_path: Path, n_tasks: int = 3) -> tuple[Path, TreeCache]:
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "tests" / "test_app.py").write_text("def test_p2p(): assert True\n", encoding="utf-8")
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
        "def test_p2p(): assert True\ndef test_f2p(): assert True\n", encoding="utf-8"
    )
    ex = extract_patch(repo, with_tests)
    assert isinstance(ex, Extracted)

    cat_dir = tmp_path / "cat"
    now = datetime(2026, 12, 1, tzinfo=UTC)
    with FileCatalog(cat_dir) as cat:
        test_ref = cat.put_blob(ex.patch.encode("utf-8"))
        gold_ref = cat.put_blob(b"diff --git a/g b/g\n")
        for i in range(1, n_tasks + 1):
            stmt_ref = cat.put_blob(f"Task {i}".encode())
            cat.upsert_record(
                TaskRecord(
                    task_id=f"github:org/repo:{i}",
                    content_hash=f"sha256:{i:064x}",
                    source=SourceInfo(
                        "src1",
                        "github",
                        "github.com",
                        "org",
                        "repo",
                        i,
                        base_sha,
                        "2" * 40,
                        now,
                        now,
                        now,
                    ),
                    tracker=TrackerInfo("none", "", None, None, "pull_request", ()),
                    environment=EnvironmentRef("e1", _HASH, None, ("pytest",), "pytest_json"),
                    problem_statement_ref=stmt_ref,
                    hints_ref=None,
                    test_patch_ref=test_ref,
                    gold_patch_ref=gold_ref,
                    fail_to_pass=("tests/test_app.py::test_f2p",),
                    pass_to_pass=("tests/test_app.py::test_p2p",),
                    difficulty=Difficulty("s", "under_15_min", 10, "estimated"),
                    gates=GateResults(True, True, 3, "not_run", (), 0),
                    admission_status=AdmissionStatus.ADMITTED,
                    rejection_code=None,
                    tenant="default",
                    visibility="public",
                    source_status="active",
                    collector_version="0.1.0",
                    config_hash=_HASH,
                    canary_id=cat.canary_id,
                    watermark=Watermark(now, i),
                    flake_runs=3,
                    collected_at=now,
                    updated_at=now,
                )
            )
    return cat_dir, TreeCache(tmp_path / "trees", provider_for=lambda _: SourceTarget(str(repo)))


def _write_eval_yaml(
    tmp_path: Path, cat_dir: Path, work_dir: Path, *, with_cred: bool = False
) -> Path:
    doc: dict[str, Any] = {
        "schema_version": 1,
        "catalog": f"file://{cat_dir}",
        "workdir": str(work_dir),
        "epochs": 1,
        "budget": {"max_trials": 20, "max_wall_hours": 1},
        "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/agent"]}},
        "arms": [{"id": "arm-a", "harness": "fake", "model": "m1"}],
    }
    if with_cred:
        # Token caps are mandatory for an arm behind a gateway (6.4).
        doc["budget"].update(max_tokens=1_000_000, max_tokens_per_trial=100_000)
        doc["credentials"] = {
            "sub": {
                "env_var": "CLAUDE_CODE_OAUTH_TOKEN",
                "hosts": ["api.anthropic.com"],
                "source_env": _TOKEN_ENV,
            }
        }
        doc["gateway"] = {
            "upstreams": [
                {
                    "credential": "sub",
                    "base_url": "https://api.anthropic.com",
                    "paths": ["/v1/messages"],
                }
            ]
        }
        doc["arms"][0]["credential"] = "sub"
        # The gateway runs in a container, and only the config can say in which image.
        doc["sandbox"] = {"gateway_image": GATEWAY_IMAGE}
        # A second arm with no credential, to be run with no network at all.
        doc["arms"].append({"id": "arm-b", "harness": "fake", "model": "m2"})
        doc["harnesses"]["fake"]["env"] = {
            "ANTHROPIC_BASE_URL": "{base_url}",
            "CLAUDE_CODE_OAUTH_TOKEN": "{credential}",
        }
    path = tmp_path / "assay-eval.yaml"
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return path


def test_eval_tasks_json_lists_selected_and_excluded_without_docker(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cat_dir, _ = _seed_catalog_and_trees(tmp_path, n_tasks=3)
    with FileCatalog(cat_dir) as cat:
        cat.retire(
            "github:org/repo:3",
            reason="obsolete",
            retired_by="tester",
            retired_at=datetime(2026, 12, 2, tzinfo=UTC),
        )
    cfg_path = _write_eval_yaml(tmp_path, cat_dir, tmp_path / "work")
    code = cli.main(["eval", "tasks", "--config", str(cfg_path), "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload["selected"]) == 2
    assert any(item["task_id"] == "github:org/repo:3" for item in payload["excluded"])


def test_eval_status_prints_counts_and_exits_1_for_unknown_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cat_dir, _ = _seed_catalog_and_trees(tmp_path, n_tasks=1)
    cfg_path = _write_eval_yaml(tmp_path, cat_dir, tmp_path / "work")
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        store.create_run(
            run_id="run-known",
            config_hash=_HASH,
            config_blob=_HASH,
            task_set_hash=_HASH,
            prompt_hash=_HASH,
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        store.add_arm(EvalArm("run-known", "arm-a", _HASH, "fake", "1", None, None, "m1", "{}"))
        (t,) = store.plan_trials("run-known", [("arm-a", "github:org/repo:1", 0)])
        store.finish_trial(t.trial_id, Outcome.PASSED, agent_wall_seconds=1.5)

    assert cli.main(["eval", "status", "run-known", "--config", str(cfg_path)]) == 0
    assert "passed" in capsys.readouterr().out
    assert cli.main(["eval", "status", "no-such-run", "--config", str(cfg_path)]) == 1


def test_eval_run_cli_prints_run_id_and_bad_config_lists_all_problems(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cat_dir, trees = _seed_catalog_and_trees(tmp_path, n_tasks=4)
    cfg_path = _write_eval_yaml(tmp_path, cat_dir, tmp_path / "work")

    class _SimpleAdapter(FakeAdapter):
        def invocation(self, ctx: Any) -> Invocation:
            _ = ctx
            return Invocation(argv=("/bin/ok",), env={}, stdin=None, files={})

        def report(self, ctx: Any, result: Any) -> AgentReport:
            _ = ctx, result
            return AgentReport(usage=None, events=(), crashed=False)

    monkeypatch.setattr(
        eval_run,
        "_CLI_SANDBOX_FACTORY",
        lambda c: FakeBackend(
            script=[FakeExecStep(ExecResult(0, False, "", "", False, 0.1)) for _ in range(3)]
        ),
    )
    monkeypatch.setattr(eval_run, "_CLI_TREES_FACTORY", lambda c: trees)
    monkeypatch.setattr(
        eval_run,
        "_CLI_GRADER_FACTORY",
        lambda c: Grader(FakeTestRunner([(0, _pass_log()) for _ in range(3)])),
    )
    monkeypatch.setattr(eval_run, "_CLI_ADAPTER_FACTORY", lambda spec: _SimpleAdapter(spec))

    code = cli.main(["eval", "run", "--config", str(cfg_path), "--limit", "3"])
    assert code == 0
    assert "run_id:" in capsys.readouterr().out

    bad = tmp_path / "bad.yaml"
    bad.write_text(
        yaml.safe_dump({"schema_version": 1, "mystery": 1, "catalog": "http://bad", "workdir": ""}),
        encoding="utf-8",
    )
    assert cli.main(["eval", "run", "--config", str(bad)]) == 1
    stderr = capsys.readouterr().err
    assert "mystery" in stderr
    assert "catalog" in stderr


def test_eval_report_cli_json_and_text(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cat_dir, _ = _seed_catalog_and_trees(tmp_path, n_tasks=2)
    cfg_path = _write_eval_yaml(tmp_path, cat_dir, tmp_path / "work")
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        store.create_run(
            run_id="run-rep",
            config_hash=_HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash=_HASH,
            prompt_hash=_HASH,
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
            status="finished",
        )
        store.add_arm(EvalArm("run-rep", "arm-a", _HASH, "fake", "1.0", None, None, "m1", "{}"))
        t1, t2 = store.plan_trials(
            "run-rep", [("arm-a", "github:org/repo:1", 0), ("arm-a", "github:org/repo:2", 0)]
        )
        store.finish_trial(t1.trial_id, Outcome.PASSED, agent_wall_seconds=2.0)
        store.finish_trial(t2.trial_id, Outcome.FAILED_TESTS, agent_wall_seconds=4.0)

    assert cli.main(["eval", "report", "run-rep", "--config", str(cfg_path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["arms"][0]["pass_at_1"] == pytest.approx(0.5)
    assert cli.main(["eval", "report", "run-rep", "--config", str(cfg_path)]) == 0
    assert "pass@1" in capsys.readouterr().out


def _flag_values(argv: Sequence[str], flag: str) -> list[str]:
    return [argv[i + 1] for i in range(len(argv) - 1) if argv[i] == flag]


class _PassingAdapter(FakeAdapter):
    """An agent that prints nothing and did not crash."""

    def invocation(self, ctx: Any) -> Invocation:
        _ = ctx
        return Invocation(argv=("/bin/ok",), env={}, stdin=None, files={})

    def report(self, ctx: Any, result: Any) -> AgentReport:
        _ = ctx, result
        return AgentReport(usage=None, events=(), crashed=False)


def test_eval_run_cli_probes_the_host_before_any_egress_trial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Through the CLI an arm behind a credential gets the Docker backend's probe. Its
    # container is asked first, on a network of its own. The trials start only once it has
    # passed, and the credentialed one runs behind a gateway on a network of its own.
    cat_dir, trees = _seed_catalog_and_trees(tmp_path, n_tasks=1)
    cfg_path = _write_eval_yaml(tmp_path, cat_dir, tmp_path / "work", with_cred=True)
    monkeypatch.setenv(_TOKEN_ENV, "sk-ant-oat01-TEST-TOKEN-0123456789abcdef")

    # Every docker call goes to the gateway container's double, whose containers are the real
    # entry point. So the credentialed trial gets a real gateway, started beside the test.
    docker = FakeGatewayDocker()
    runs: list[list[str]] = []
    answer = "unreachable"

    def stream(
        argv: Sequence[str],
        env: Mapping[str, str],
        timeout: float,
        stdin: str | None,
        max_output_bytes: int,
    ) -> tuple[int | None, str, str, bool]:
        # A gateway's control call is the double's. The probe's container is asked for an
        # answer. An agent's run is recorded.
        if argv[:2] == ["docker", "exec"]:
            return docker.stream(argv, env, timeout, stdin, max_output_bytes)
        runs.append(list(argv))
        if argv[list(argv).index(_HASH) + 1] == "python3":  # the probe's container
            return (0, answer + "\n", "", False)
        return (0, "", "", False)

    def backend(config: Any) -> DockerBackend:
        return DockerBackend(
            process=docker,
            stream=stream,
            upstreams=config.gateway.upstreams,
            gateway_image=config.sandbox.gateway_image,
            # Any port will do here: the double's gateway containers all sit on one address.
            gateway_proxy_port=0,
            gateway_control_port=0,
        )

    monkeypatch.setattr(eval_run, "_CLI_SANDBOX_FACTORY", backend)
    monkeypatch.setattr(eval_run, "_CLI_TREES_FACTORY", lambda c: trees)
    monkeypatch.setattr(
        eval_run,
        "_CLI_GRADER_FACTORY",
        lambda c: Grader(FakeTestRunner([(0, _pass_log()) for _ in range(2)])),
    )
    monkeypatch.setattr(eval_run, "_CLI_ADAPTER_FACTORY", lambda spec: _PassingAdapter(spec))

    try:
        code = cli.main(["eval", "run", "--config", str(cfg_path)])
        assert code == 0, capsys.readouterr().err
        # The internal ones are the probe's network and the trial's. The gateway's own, with a
        # way out, is not internal, and is taken away by the gateway.
        networks = [
            call[4]
            for call in docker.calls
            if call[:4] == ["docker", "network", "create", "--internal"]
        ]
        probe, *trials = runs
        assert probe[probe.index(_HASH) + 1] == "python3"
        assert _flag_values(probe, "--network") == [networks[0]]
        # Two trials: the credentialed one behind a gateway on the network made for it, and
        # the other with no network at all.
        assert len(trials) == 2
        assert sorted(_flag_values(trial, "--network")[0] for trial in trials) == sorted(
            ["none", networks[1]]
        )
        assert len(networks) == 2

        # When the probe's container reaches the listener, nothing else is run.
        answer = "reached"
        runs.clear()
        code = cli.main(["eval", "run", "--config", str(cfg_path)])
        assert code == 1
        assert "preflight" in capsys.readouterr().err
        assert len(runs) == 1
    finally:
        # Whatever the run leaves, the double's processes and scratch go too.
        docker.shutdown()
