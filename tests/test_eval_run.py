"""Acceptance tests for EV10a: assay eval run core (serial)."""

from __future__ import annotations

import json
import os
import subprocess
import threading
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from conftest import copy_work_tree

import assay.eval.run as run_module
from assay.catalog.errors import CatalogUnwritable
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
from assay.config.errors import ConfigError
from assay.eval.adapters.base import AgentReport, HarnessAdapter, Invocation
from assay.eval.config import eval_config_hash, load_eval_config, parse_eval_config
from assay.eval.grader import Grader
from assay.eval.patch import Extracted, extract_patch
from assay.eval.run import RunOutcome, plan, run_eval
from assay.eval.sandbox.base import ExecResult, SandboxError
from assay.eval.sandbox.docker_backend import DockerBackend
from assay.eval.sandbox.registry import backend_for
from assay.eval.store import EvalStore
from assay.eval.tasks import select_tasks
from assay.eval.trees import SourceTarget, TreeCache
from assay.eval.types import EvalConfig, HarnessSpec
from assay.testing.fake_adapter import FakeAdapter, FakeAdapterStep
from assay.testing.fake_gateway_docker import GATEWAY_IMAGE
from assay.testing.fake_sandbox import FakeBackend, FakeExecStep
from assay.testing.fake_testrunner import FakeTestRunner

_HASH = "sha256:" + "a" * 64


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


def _written(path: Path, doc: Mapping[str, Any]) -> Path:
    """The config document written as the file a run is given."""
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return path


def _seed_env(
    tmp_path: Path,
    n_tasks: int = 4,
    *,
    max_trials: int = 50,
    max_wall_hours: float = 1.0,
    seed: int = 11,
    with_cred: bool = False,
    with_upstream: bool = False,
    distinct: bool = False,
    sandbox: dict[str, Any] | None = None,
) -> tuple[EvalConfig, TreeCache]:
    """A catalog of ``n_tasks`` admitted tasks over one repository, and a config over it.
    With ``distinct``, every task has a base commit of its own whose ``task.py`` names
    the task, so a trial's tree says which task it is. With ``sandbox``, the config's
    sandbox block is that."""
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

    def head() -> str:
        return subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            env=env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    bases = {i: base_sha for i in range(1, n_tasks + 1)}
    if distinct:
        for i in range(1, n_tasks + 1):
            (repo / "task.py").write_text(f"TASK = {i}\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], env=env, check=True)
            subprocess.run(
                ["git", "-C", str(repo), "commit", "-m", f"task {i}"],
                env=env,
                check=True,
                capture_output=True,
            )
            bases[i] = head()

    with_tests = tmp_path / "with_tests"
    copy_work_tree(repo, with_tests)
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
                        source_id="src1",
                        provider="github",
                        host="github.com",
                        owner="org",
                        repo="repo",
                        pull_id=i,
                        base_commit=bases[i],
                        merge_commit="2" * 40,
                        created_at=now,
                        merged_at=now,
                        first_commit_at=now,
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

    doc: dict[str, Any] = {
        "schema_version": 1,
        "catalog": f"file://{cat_dir}",
        "workdir": str(tmp_path / "work"),
        "epochs": 2,
        "stats": {"seed": seed},
        "budget": {"max_trials": max_trials, "max_wall_hours": max_wall_hours},
        "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/agent"]}},
        "arms": [
            {"id": "arm-a", "harness": "fake", "model": "m1"},
            {"id": "arm-b", "harness": "fake", "model": "m2"},
        ],
    }
    if with_cred:
        doc["budget"]["max_tokens"] = 1_000_000
        doc["budget"]["max_tokens_per_trial"] = 100_000
        doc["credentials"] = {
            "sub": {
                "env_var": "CLAUDE_CODE_OAUTH_TOKEN",
                "hosts": ["api.anthropic.com"],
                "source_env": "ASSAY_CLAUDE_TOKEN",
            }
        }
        doc["arms"][0]["credential"] = "sub"
        # The gateway runs in a container, and only the config can say in which image.
        doc["sandbox"] = {"gateway_image": GATEWAY_IMAGE}
    if sandbox is not None:
        doc["sandbox"] = sandbox
    if with_upstream:
        doc["gateway"] = {
            "upstreams": [
                {
                    "credential": "sub",
                    "base_url": "https://api.anthropic.com",
                    "paths": ["/v1/messages"],
                }
            ]
        }
    cfg = load_eval_config(_written(tmp_path / "eval.yaml", doc))
    trees = TreeCache(tmp_path / "trees", provider_for=lambda _: SourceTarget(str(repo)))
    return cfg, trees


def _adapter_factory(n: int) -> Any:
    steps = [
        FakeAdapterStep(
            invocation=Invocation(argv=("/bin/ok",), env={}, stdin=None, files={}),
            report=AgentReport(usage=None, events=(), crashed=False),
        )
        for _ in range(n)
    ]
    shared = FakeAdapter(script=steps)

    def _make(spec: HarnessSpec) -> HarnessAdapter:
        _ = spec
        return shared

    return _make


def test_run_eval_limit_writes_rows_shuffles_interleaves_and_uses_single_thread(
    tmp_path: Path,
) -> None:
    cfg, trees = _seed_env(tmp_path, n_tasks=4, seed=7)
    cfg_other, _ = _seed_env(tmp_path / "other", n_tasks=4, seed=99)
    with FileCatalog(cfg.catalog_path()) as cat:
        sel = select_tasks(cat, cfg)
    p1 = plan(cfg, sel, limit=3)
    p2 = plan(cfg, sel, limit=3)
    p_other = plan(cfg_other, sel, limit=3)
    assert p1.items == p2.items
    assert len(p1.items) == 3 * 2 * 2
    assert p1.items != p_other.items
    # Interleaving: consecutive items do not run all of one arm before the second arm
    assert {p1.items[0].arm_id, p1.items[1].arm_id} == {"arm-a", "arm-b"}

    seen_threads: set[int] = set()

    class _ThreadCheckingStore(EvalStore):
        def finish_trial(self, *args: Any, **kwargs: Any) -> Any:
            seen_threads.add(threading.get_ident())
            return super().finish_trial(*args, **kwargs)

    n = len(p1.items)
    sb = FakeBackend(
        script=[FakeExecStep(ExecResult(0, False, "", "", False, 0.1)) for _ in range(n)]
    )
    gr = Grader(FakeTestRunner([(0, _pass_log()) for _ in range(n)]))
    out = run_eval(
        cfg,
        limit=3,
        store_factory=_ThreadCheckingStore,
        adapter_factory=_adapter_factory(n),
        sandbox=sb,
        trees=trees,
        grader=gr,
    )
    assert out.exit_code == 0
    assert out.run_id is not None
    assert out.completed_trials == n
    assert len(seen_threads) == 1
    with FileCatalog(cfg.catalog_path()) as cat:
        rows = EvalStore(cat).trials(out.run_id)
        assert len(rows) == n
        assert all(r.status == "done" for r in rows)


def test_plan_refuses_a_limit_below_one(tmp_path: Path) -> None:
    # `tasks[:limit]` with -1 drops the LAST task and plans the rest: a different run
    # from the one asked for, with no error. A limit is a count of tasks, so it is at
    # least 1; None keeps every task.
    cfg, _ = _seed_env(tmp_path, n_tasks=4)
    with FileCatalog(cfg.catalog_path()) as cat:
        sel = select_tasks(cat, cfg)
    assert len(sel.tasks) == 4

    for bad in (-1, -3, 0):
        with pytest.raises(ConfigError) as exc_info:
            plan(cfg, sel, limit=bad)
        assert "limit" in " ".join(exc_info.value.problems)

    # The positive control: a real limit plans exactly that many tasks, and no limit
    # plans all of them, so the refusal above is not a blanket one.
    assert len({item.task_id for item in plan(cfg, sel, limit=3).items}) == 3
    assert len({item.task_id for item in plan(cfg, sel).items}) == 4


def test_dry_run_and_max_trials_cap_and_wall_cap(tmp_path: Path) -> None:
    cfg, trees = _seed_env(tmp_path, n_tasks=3, max_trials=10, max_wall_hours=1.0)
    # 3 tasks * 2 arms * 2 epochs = 12 > max_trials(10) -> refused with exit 1
    refused = run_eval(cfg, dry_run=True, trees=trees)
    assert refused.exit_code == 1
    assert refused.planned_trials == 12

    # Limit 2 -> 8 <= 10 -> dry_run succeeds, runs 0 trials
    dry = run_eval(cfg, limit=2, dry_run=True, trees=trees)
    assert dry.exit_code == 0
    assert dry.planned_trials == 8
    assert dry.backend == "docker"
    assert dry.arms == ("arm-a", "arm-b")

    # Clock jumps past max_wall_hours after 1 trial -> interrupted, exit 2, resumable
    ticks = iter([0.0, 10.0, 4000.0])
    sb = FakeBackend(
        script=[FakeExecStep(ExecResult(0, False, "", "", False, 0.1)) for _ in range(8)]
    )
    gr = Grader(FakeTestRunner([(0, _pass_log()) for _ in range(8)]))
    stopped = run_eval(
        cfg,
        limit=2,
        adapter_factory=_adapter_factory(8),
        sandbox=sb,
        trees=trees,
        grader=gr,
        clock=lambda: next(ticks, 4000.0),
    )
    assert stopped.exit_code == 2
    assert stopped.status == "interrupted"
    assert stopped.completed_trials == 1
    assert stopped.run_id is not None

    # Resume with fresh clock finishes the remaining 7 trials
    resumed = run_eval(
        cfg,
        resume=stopped.run_id,
        adapter_factory=_adapter_factory(7),
        sandbox=FakeBackend(
            script=[FakeExecStep(ExecResult(0, False, "", "", False, 0.1)) for _ in range(7)]
        ),
        trees=trees,
        grader=Grader(FakeTestRunner([(0, _pass_log()) for _ in range(7)])),
        clock=lambda: 0.0,
        docker_process=lambda a, e, t: (0, "", ""),
    )
    assert resumed.exit_code == 0
    assert resumed.completed_trials == 8


def test_a_run_with_nothing_planned_is_refused_and_starts_nothing(tmp_path: Path) -> None:
    # A selection that comes out empty (an id that names no task, a tenant that is not the
    # catalog's, a catalog path that made a new, empty catalog) is not a run that finished.
    # It used to be reported as exactly that, with exit 0, and the truth came out only at
    # `eval report`.
    cfg, trees = _seed_env(tmp_path, n_tasks=4)
    cfg = replace(cfg, tasks=replace(cfg.tasks, ids=("github:org/repo:none",)))
    sandbox = FakeBackend()
    out = run_eval(
        cfg,
        trees=trees,
        adapter_factory=_adapter_factory(0),
        sandbox=sandbox,
        grader=Grader(FakeTestRunner([])),
    )
    assert (out.exit_code, out.status, out.run_id) == (1, "failed", None)
    assert "0 trials" in out.message and "4 excluded" in out.message, out.message
    assert sandbox.calls == []

    # A dry run of the same plan is still answered: it is how the selection is looked at.
    assert run_eval(cfg, dry_run=True, trees=trees).planned_trials == 0


def test_keyboard_interrupt_resume_retries_infra_and_cleans_leftovers(tmp_path: Path) -> None:
    cfg, trees = _seed_env(tmp_path, n_tasks=2, max_trials=10)
    # 2 tasks * 2 arms * 1 epoch = 4 trials:
    # trial 1 passes, trial 2 INFRA_ERROR (3 failed attempts), trial 3 raises KeyboardInterrupt!
    sb1 = FakeBackend(
        script=[
            FakeExecStep(ExecResult(0, False, "", "", False, 0.1)),
            FakeExecStep(
                ExecResult(0, False, "", "", False, 0.0), raise_error=SandboxError("down")
            ),
            FakeExecStep(
                ExecResult(0, False, "", "", False, 0.0), raise_error=SandboxError("down")
            ),
            FakeExecStep(
                ExecResult(0, False, "", "", False, 0.0), raise_error=SandboxError("down")
            ),
            FakeExecStep(ExecResult(0, False, "", "", False, 0.0), raise_error=KeyboardInterrupt()),
        ]
    )
    interrupted = run_eval(
        cfg,
        epochs=1,
        adapter_factory=_adapter_factory(10),
        sandbox=sb1,
        trees=trees,
        grader=Grader(FakeTestRunner([(0, _pass_log())])),
    )
    assert interrupted.exit_code == 3
    assert interrupted.status == "interrupted"
    assert interrupted.run_id is not None

    docker_calls: list[list[str]] = []
    cleaned = [False]

    def fake_docker(
        argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> tuple[int, str, str]:
        _ = env, timeout
        docker_calls.append(list(argv))
        if argv[:3] == ["docker", "ps", "-aq"]:
            return (0, "cid-1\n", "")
        if argv[:3] == ["docker", "network", "ls"]:
            return (0, "assay-eval-oldnet\n", "")
        return (0, "", "")

    # On resume: trial 1 (PASSED) is skipped; trial 2 (INFRA_ERROR) + trials 3 & 4 run = 3 trials
    resumed = run_eval(
        cfg,
        resume=interrupted.run_id,
        adapter_factory=_adapter_factory(3),
        sandbox=FakeBackend(
            script=[FakeExecStep(ExecResult(0, False, "", "", False, 0.1)) for _ in range(3)]
        ),
        trees=trees,
        grader=Grader(FakeTestRunner([(0, _pass_log()) for _ in range(3)])),
        docker_process=fake_docker,
        cleanup_hook=lambda: cleaned.__setitem__(0, True),
    )
    assert resumed.exit_code == 0
    assert cleaned[0] is True
    assert ["docker", "rm", "-f", "cid-1"] in docker_calls
    assert ["docker", "network", "rm", "assay-eval-oldnet"] in docker_calls
    with FileCatalog(cfg.catalog_path()) as cat:
        rows = EvalStore(cat).trials(interrupted.run_id)
        assert len(rows) == 4
        assert all(r.outcome == "passed" for r in rows)


def test_infra_error_exits_2_unopenable_catalog_exits_4_and_failed_preflight_exits_1(
    tmp_path: Path,
) -> None:
    cfg, trees = _seed_env(tmp_path, n_tasks=1, max_trials=10)
    # 1. Run ending with INFRA_ERROR exits 2
    sb_err = FakeBackend(
        script=[
            FakeExecStep(ExecResult(0, False, "", "", False, 0.0), raise_error=SandboxError("bad"))
            for _ in range(6)
        ]
    )
    out_infra = run_eval(
        cfg,
        epochs=1,
        adapter_factory=_adapter_factory(6),
        sandbox=sb_err,
        trees=trees,
        grader=Grader(FakeTestRunner([])),
    )
    assert out_infra.exit_code == 2

    # 2. Unopenable catalog exits 4
    def broken_catalog(path: Path) -> FileCatalog:
        raise CatalogUnwritable(f"cannot open {path}")

    out_cat = run_eval(cfg, catalog_factory=broken_catalog)
    assert out_cat.exit_code == 4

    # 3. Egress run whose firewall preflight fails exits 1 and starts no trial
    cfg_egress, trees_e = _seed_env(tmp_path / "eg", n_tasks=1, with_cred=True)
    sb_never = FakeBackend(script=[])
    out_pre = run_eval(
        cfg_egress,
        epochs=1,
        sandbox=sb_never,
        trees=trees_e,
        egress_preflight=lambda image: False,
    )
    assert out_pre.exit_code == 1
    assert len(sb_never.calls) == 0


def test_parallel_workers_cap_overlap_single_thread_store_and_record_worker_exception(
    tmp_path: Path,
) -> None:
    import time

    cfg, trees = _seed_env(tmp_path, n_tasks=3, max_trials=20)
    # 3 tasks * 2 arms * 1 epoch = 6 trials with max_parallel=2
    lock = threading.Lock()
    state = {"active": 0, "max_active": 0, "calls": 0}
    store_threads: set[int] = set()

    class _OverlapBackend(FakeBackend):
        def exec(
            self,
            handle: Any,
            argv: Sequence[str],
            *,
            stdin: str | None,
            timeout: Any,
            max_output_bytes: int,
            env: Mapping[str, str] | None = None,
        ) -> ExecResult:
            _ = env
            with lock:
                state["active"] += 1
                state["calls"] += 1
                call_num = state["calls"]
                state["max_active"] = max(state["max_active"], state["active"])
            try:
                time.sleep(0.05)
                if call_num == 3:
                    raise RuntimeError("unexpected worker crash")
                return ExecResult(0, False, "", "", False, 0.05)
            finally:
                with lock:
                    state["active"] -= 1

    class _ThreadStore(EvalStore):
        def finish_trial(self, *args: Any, **kwargs: Any) -> Any:
            store_threads.add(threading.get_ident())
            return super().finish_trial(*args, **kwargs)

    class _ThreadSafeAdapter(FakeAdapter):
        def invocation(self, ctx: Any) -> Invocation:
            _ = ctx
            return Invocation(argv=("/bin/ok",), env={}, stdin=None, files={})

        def report(self, ctx: Any, result: Any) -> AgentReport:
            _ = ctx, result
            return AgentReport(usage=None, events=(), crashed=False)

    out = run_eval(
        cfg,
        epochs=1,
        workers=2,
        store_factory=_ThreadStore,
        adapter_factory=lambda spec: _ThreadSafeAdapter(spec),
        sandbox=_OverlapBackend(),
        trees=trees,
        grader=Grader(FakeTestRunner([(0, _pass_log()) for _ in range(6)])),
    )
    assert state["max_active"] == 2
    assert len(store_threads) == 1
    assert out.exit_code == 2  # one worker RuntimeError -> INFRA_ERROR
    assert out.run_id is not None
    with FileCatalog(cfg.catalog_path()) as cat:
        rows = EvalStore(cat).trials(out.run_id)
        assert len(rows) == 6
        assert all(r.status == "done" for r in rows)
        assert sum(1 for r in rows if r.outcome == "infra_error") == 1
        assert sum(1 for r in rows if r.outcome == "passed") == 5


def _graded_log(f2p: str) -> str:
    """A pytest-json report with its fail-to-pass test in the outcome ``f2p``, and the
    exit code pytest answers for it."""
    return json.dumps(
        {
            "exitcode": 0 if f2p == "passed" else 1,
            "tests": [
                {"nodeid": "tests/test_app.py::test_f2p", "outcome": f2p},
                {"nodeid": "tests/test_app.py::test_p2p", "outcome": "passed"},
            ],
            "summary": {"total": 2},
        }
    )


class _ByTask:
    """A test runner that answers by the task whose tree it is given — an odd task's
    fail-to-pass test passes and an even task's stays red — reading the tree alone, so two
    trials graded at once get what the same two get one after the other."""

    __test__ = False

    def run(
        self, image_digest: str, tree: Path, test_cmd: Sequence[str], timeout: Any
    ) -> tuple[int, str]:
        _ = image_digest, test_cmd, timeout
        number = int((tree / "task.py").read_text(encoding="utf-8").partition("=")[2])
        return (0, _graded_log("passed")) if number % 2 else (1, _graded_log("failed"))


class _AnsweringAdapter(FakeAdapter):
    """An adapter that keeps nothing of a trial, for worker threads that share it."""

    def invocation(self, ctx: Any) -> Invocation:
        _ = ctx
        return Invocation(argv=("/bin/ok",), env={}, stdin=None, files={})

    def report(self, ctx: Any, result: Any) -> AgentReport:
        _ = ctx, result
        return AgentReport(usage=None, events=(), crashed=False)


class _Together(FakeBackend):
    """A sandbox whose every command waits until ``at_once`` commands run together."""

    def __init__(self, at_once: int) -> None:
        super().__init__(script=[])
        self._barrier = threading.Barrier(at_once)
        self._lock = threading.Lock()
        self.active = 0
        self.most_at_once = 0

    def exec(
        self,
        handle: Any,
        argv: Sequence[str],
        *,
        stdin: str | None,
        timeout: Any,
        max_output_bytes: int,
        env: Mapping[str, str] | None = None,
    ) -> ExecResult:
        _ = handle, argv, stdin, timeout, max_output_bytes, env
        with self._lock:
            self.active += 1
            self.most_at_once = max(self.most_at_once, self.active)
        try:
            self._barrier.wait(timeout=20)
            return ExecResult(0, False, "", "", False, 0.0)
        finally:
            with self._lock:
                self.active -= 1


def _machine_of(monkeypatch: pytest.MonkeyPatch, cpus: int | None, memory_mb: int | None) -> None:
    """Make the machine tell of ``cpus`` processors and ``memory_mb`` MiB of memory, by the
    page as ``os.sysconf`` tells it — or, for ``None`` in either place, not tell at all."""
    monkeypatch.setattr(os, "cpu_count", lambda: cpus)
    pages = {"SC_PHYS_PAGES": memory_mb * 256, "SC_PAGE_SIZE": 4096} if memory_mb else {}

    def sysconf(name: str) -> int:
        if name not in pages:
            raise ValueError(f"unrecognized configuration name: {name}")
        return pages[name]

    monkeypatch.setattr(os, "sysconf", sysconf, raising=False)


def test_a_config_silent_on_max_parallel_runs_what_the_machine_holds_as_one_at_a_time_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A config that says nothing of how many trials run at once leaves it to the machine:
    # one trial for every sandbox.cpus processors and every sandbox.memory_mb of memory.
    # Eight processors and 16 GiB make four at once for a sandbox of two processors and
    # 4 GiB. Four tasks and two arms are eight trials, and each waits in its sandbox until
    # four run together, so nothing comes of it unless four really do. Every trial comes
    # out as the same trial does when the eight run one after the other.
    _machine_of(monkeypatch, cpus=8, memory_mb=16 * 1024)
    silent, _ = _seed_env(tmp_path / "read", n_tasks=1, distinct=True)
    assert silent.max_parallel == 0  # the config holds no number of its own

    def outcomes(where: Path, backend: FakeBackend, workers: int) -> dict[Any, Any]:
        cfg, trees = _seed_env(where, n_tasks=4, max_trials=20, distinct=True)
        out = run_eval(
            cfg,
            epochs=1,
            workers=workers,
            adapter_factory=lambda _spec: _AnsweringAdapter(script=[]),
            sandbox=backend,
            trees=trees,
            grader=Grader(_ByTask()),
        )
        assert out.exit_code == 0, out.message
        assert out.run_id is not None
        with FileCatalog(cfg.catalog_path()) as cat:
            rows = EvalStore(cat).trials(out.run_id)
        return {
            (row.task_id, row.arm_id): (
                row.status,
                row.outcome,
                row.score,
                row.f2p_passed,
                row.p2p_passed,
            )
            for row in rows
        }

    one_at_a_time = FakeBackend(
        script=[FakeExecStep(ExecResult(0, False, "", "", False, 0.0)) for _ in range(8)]
    )
    serial = outcomes(tmp_path / "serial", one_at_a_time, 1)
    together = _Together(at_once=4)
    # 0 is what the command passes for a config that says nothing.
    assert outcomes(tmp_path / "together", together, 0) == serial
    assert together.most_at_once == 4
    assert serial == {
        (f"github:org/repo:{number}", arm): (
            "done",
            "passed" if number % 2 else "failed_tests",
            1 if number % 2 else 0,
            number % 2,
            1,
        )
        for number in range(1, 5)
        for arm in ("arm-a", "arm-b")
    }


def test_what_the_machine_holds_comes_from_its_processors_and_its_memory_together(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, _ = _seed_env(tmp_path, n_tasks=1)
    assert cfg.max_parallel == 0
    _machine_of(monkeypatch, cpus=8, memory_mb=64 * 1024)
    assert run_module._workers_for(cfg, 0) == 4  # eight processors, two a sandbox
    _machine_of(monkeypatch, cpus=8, memory_mb=10 * 1024)
    held = run_module._workers_for(cfg, 0)
    assert held == 2 and type(held) is int  # ten GiB, four a sandbox
    _machine_of(monkeypatch, cpus=8, memory_mb=None)  # memory the machine does not tell of
    held = run_module._workers_for(cfg, 0)
    assert held == 4 and type(held) is int  # bounds nothing
    _machine_of(monkeypatch, cpus=1, memory_mb=None)
    assert run_module._workers_for(cfg, 0) == 1  # and gives no processor more than there are
    _machine_of(monkeypatch, cpus=1, memory_mb=64 * 1024)
    assert run_module._workers_for(cfg, 0) == 1  # one processor
    _machine_of(monkeypatch, cpus=8, memory_mb=512)  # less memory than one sandbox takes
    assert run_module._workers_for(cfg, 0) == 1  # never fewer than one
    _machine_of(monkeypatch, cpus=None, memory_mb=None)  # nothing told: one processor
    half = replace(cfg, sandbox=replace(cfg.sandbox, cpus=0.5))
    assert run_module._workers_for(half, 0) == 2
    assert run_module._workers_for(cfg, 3) == 3  # a number asked for is that number
    assert run_module._workers_for(cfg, 1) == 1


def test_on_the_openshell_backend_a_silent_config_runs_the_backend_s_limit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    on_gateway, _ = _seed_env(tmp_path, n_tasks=1, sandbox={"backend": "openshell"})
    assert on_gateway.max_parallel == 0
    assert run_module._workers_for(on_gateway, 0) == 8
    assert run_module._workers_for(on_gateway, 1) == 1  # one asked for is one
    assert capsys.readouterr() == ("", "")  # nothing above the limit: nothing to say
    sandbox = on_gateway.sandbox
    capped = replace(
        on_gateway,
        sandbox=replace(sandbox, openshell=replace(sandbox.openshell, max_parallel=3)),
    )
    assert run_module._workers_for(capped, 0) == 3
    assert run_module._workers_for(capped, 3) == 3  # at the limit: still nothing to say
    assert capsys.readouterr() == ("", "")
    # Asked for more than the limit, a run is held to it and told so, on stderr.
    assert run_module._workers_for(capped, 6) == 3
    said = capsys.readouterr()
    assert (
        "max_parallel 6 is above sandbox.openshell.max_parallel (3): running 3 at once" in said.err
    )
    assert "max_parallel" not in said.out


def test_off_the_gateway_the_backend_s_limit_holds_nothing_and_nothing_is_said(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The limit is the gateway's own: a run on another backend may go past it.
    cfg, _ = _seed_env(tmp_path, n_tasks=1)
    sandbox = replace(cfg.sandbox, openshell=replace(cfg.sandbox.openshell, max_parallel=3))
    off_gateway = replace(cfg, sandbox=sandbox)

    assert run_module._workers_for(off_gateway, 12) == 12
    assert capsys.readouterr() == ("", "")


def test_resume_dry_run_plans_without_executing_or_mutating_state(tmp_path: Path) -> None:
    cfg, trees = _seed_env(tmp_path, n_tasks=2, max_trials=10, max_wall_hours=1.0)
    # 2 tasks * 2 arms * 1 epoch = 4 trials; stop after 1 trial at wall cap.
    ticks = iter([0.0, 10.0, 4000.0])
    stopped = run_eval(
        cfg,
        epochs=1,
        adapter_factory=_adapter_factory(4),
        sandbox=FakeBackend(
            script=[FakeExecStep(ExecResult(0, False, "", "", False, 0.1)) for _ in range(4)]
        ),
        trees=trees,
        grader=Grader(FakeTestRunner([(0, _pass_log()) for _ in range(4)])),
        clock=lambda: next(ticks, 4000.0),
    )
    assert stopped.exit_code == 2
    assert stopped.status == "interrupted"
    assert stopped.completed_trials == 1
    assert stopped.run_id is not None

    cleanup_called = [False]
    sb_detect = FakeBackend(
        script=[FakeExecStep(ExecResult(0, False, "", "", False, 0.1)) for _ in range(3)]
    )
    dry_res = run_eval(
        cfg,
        resume=stopped.run_id,
        dry_run=True,
        adapter_factory=_adapter_factory(3),
        sandbox=sb_detect,
        trees=trees,
        grader=Grader(FakeTestRunner([(0, _pass_log()) for _ in range(3)])),
        docker_process=lambda a, e, t: (0, "", ""),
        cleanup_hook=lambda: cleanup_called.__setitem__(0, True),
    )
    assert dry_res.exit_code == 0
    assert dry_res.status == "dry_run"
    assert dry_res.run_id == stopped.run_id
    assert dry_res.planned_trials == 4
    assert dry_res.completed_trials == 1
    assert set(dry_res.arms) == {"arm-a", "arm-b"}
    assert dry_res.backend == "docker"
    assert len(sb_detect.calls) == 0
    assert cleanup_called[0] is False

    # Dry-run resume also works without trees/sandbox/collector_config.
    sb_never = FakeBackend(script=[])
    dry_no_trees = run_eval(
        cfg,
        resume=stopped.run_id,
        dry_run=True,
        sandbox=sb_never,
        trees=None,
    )
    assert dry_no_trees.exit_code == 0
    assert dry_no_trees.status == "dry_run"
    assert dry_no_trees.planned_trials == 4
    assert dry_no_trees.completed_trials == 1

    # DB state must remain untouched by --dry-run.
    with FileCatalog(cfg.catalog_path()) as cat:
        store = EvalStore(cat)
        run_row = store.get_run(stopped.run_id)
        assert run_row is not None
        assert run_row.status == "interrupted"
        rows = store.trials(stopped.run_id)
        assert sum(1 for r in rows if r.status == "done") == 1
        assert sum(1 for r in rows if r.status == "pending") == 3

    # Budget check still applies to --resume --dry-run.
    tight_doc = {
        "schema_version": 1,
        "catalog": cfg.catalog,
        "workdir": str(tmp_path / "work"),
        "epochs": 1,
        "stats": {"seed": 11},
        "budget": {"max_trials": 2, "max_wall_hours": 1.0},
        "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/agent"]}},
        "arms": [
            {"id": "arm-a", "harness": "fake", "model": "m1"},
            {"id": "arm-b", "harness": "fake", "model": "m2"},
        ],
    }
    tight_res = run_eval(
        parse_eval_config(tight_doc),
        resume=stopped.run_id,
        dry_run=True,
        sandbox=sb_never,
        trees=None,
    )
    assert tight_res.exit_code == 1
    assert tight_res.status == "failed"
    assert len(sb_never.calls) == 0

    # Unknown run_id under --resume --dry-run fails cleanly without touching trees/sandbox.
    missing_res = run_eval(cfg, resume="no-such-run", dry_run=True, sandbox=sb_never, trees=None)
    assert missing_res.exit_code == 1
    assert missing_res.status == "failed"


def _interrupted_run(tmp_path: Path, n_tasks: int) -> tuple[EvalConfig, TreeCache, str]:
    """A run of n_tasks x 2 arms x 1 epoch stopped by an interrupt, so rows stay pending.

    The first trial passes and the sandbox raises KeyboardInterrupt on the second, before
    any later trial starts. The adapter has a step for every trial so that it is the
    sandbox, not an unscripted adapter, that stops the run.
    """
    cfg, trees = _seed_env(tmp_path, n_tasks=n_tasks, max_trials=10)
    out = run_eval(
        cfg,
        epochs=1,
        adapter_factory=_adapter_factory(n_tasks * 2),
        sandbox=FakeBackend(
            script=[
                FakeExecStep(ExecResult(0, False, "", "", False, 0.1)),
                FakeExecStep(
                    ExecResult(0, False, "", "", False, 0.0), raise_error=KeyboardInterrupt()
                ),
            ]
        ),
        trees=trees,
        grader=Grader(FakeTestRunner([(0, _pass_log())])),
    )
    assert out.exit_code == 3 and out.status == "interrupted"
    assert out.run_id is not None
    return cfg, trees, out.run_id


def test_resume_names_a_retired_task_and_runs_nothing(tmp_path: Path) -> None:
    # A task the catalog retired since the run started is no longer selected, so the
    # run's stored rows name a task the resume cannot load. It must say which task and
    # stop cleanly, not crash on a lookup, and must not run the other trials first.
    cfg, trees, run_id = _interrupted_run(tmp_path, n_tasks=3)
    with FileCatalog(cfg.catalog_path()) as cat:
        doomed = next(
            t.task_id for t in cat.list_records() if t.admission_status is AdmissionStatus.ADMITTED
        )
        record = cat.get_record(doomed)
        assert record is not None
        cat.upsert_record(
            replace(
                record,
                admission_status=AdmissionStatus.RETIRED,
                retire_reason="dup",
                retired_at=datetime(2026, 12, 2, tzinfo=UTC),
            )
        )

    sb = FakeBackend(
        script=[FakeExecStep(ExecResult(0, False, "", "", False, 0.1)) for _ in range(6)]
    )
    try:
        out = run_eval(
            cfg,
            resume=run_id,
            adapter_factory=_adapter_factory(6),
            sandbox=sb,
            trees=trees,
            grader=Grader(FakeTestRunner([(0, _pass_log()) for _ in range(6)])),
            docker_process=lambda a, e, t: (0, "", ""),
        )
    except KeyError as error:
        pytest.fail(f"resume crashed on the retired task instead of refusing: {error!r}")

    assert out.exit_code == 1
    assert out.status == "failed"
    assert doomed in out.message
    assert "retired" in out.message
    assert len(sb.calls) == 0
    # Nothing was written: the run stays interrupted, its rows stay as they were.
    with FileCatalog(cfg.catalog_path()) as cat:
        store = EvalStore(cat)
        assert store.get_run(run_id).status == "interrupted"  # type: ignore[union-attr]
        assert sum(1 for r in store.trials(run_id) if r.status == "done") == 1


def test_a_resume_runs_again_a_trial_that_ran_out_of_time_in_a_storm_and_no_other_timeout(
    tmp_path: Path,
) -> None:
    # Out of time while the provider was refusing is the platform's doing (SPEC.md, 4.5), so
    # a resume runs the trial again, patch or no patch. Out of time with the provider
    # answering is the agent's own, and is left as it was scored.
    def fix(work: Path) -> None:
        (work / "app.py").write_text("x = 2\n", encoding="utf-8")

    stormed = FakeExecStep(
        ExecResult(None, True, "", "503", False, 30.0, provider_signal="provider_error"), mutate=fix
    )
    slow = FakeExecStep(ExecResult(None, True, "", "", False, 30.0), mutate=fix)
    cfg, trees = _seed_env(tmp_path, n_tasks=2, max_trials=10)

    def docker_process(
        argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> tuple[int, str, str]:
        return (0, "", "")

    grader = Grader(FakeTestRunner([(0, _pass_log()) for _ in range(4)]))
    first = run_eval(
        cfg,
        arms=["arm-a"],
        epochs=1,
        adapter_factory=_adapter_factory(4),
        sandbox=FakeBackend(script=[stormed, slow]),
        trees=trees,
        grader=grader,
        docker_process=docker_process,
    )
    assert first.run_id is not None
    with FileCatalog(cfg.catalog_path()) as cat:
        rows = EvalStore(cat).trials(first.run_id)
    assert sorted((r.outcome, r.error_code) for r in rows) == [
        ("infra_error", "provider_error"),
        ("timeout", "agent_timeout"),
    ]

    # One trial is run again, and one only.
    sb = FakeBackend(script=[FakeExecStep(ExecResult(0, False, "", "", False, 0.1))])
    run_eval(
        cfg,
        resume=first.run_id,
        adapter_factory=_adapter_factory(4),
        sandbox=sb,
        trees=trees,
        grader=grader,
        docker_process=docker_process,
    )
    assert [name for name, _ in sb.calls].count("create") == 1
    with FileCatalog(cfg.catalog_path()) as cat:
        rows = EvalStore(cat).trials(first.run_id)
    assert sorted((r.outcome, r.error_code) for r in rows) == [
        ("passed", None),
        ("timeout", "agent_timeout"),
    ]


def _resume(cfg: EvalConfig, trees: TreeCache, run_id: str) -> tuple[RunOutcome, FakeBackend]:
    """Resume run_id with a sandbox that can serve every remaining trial."""
    sb = FakeBackend(
        script=[FakeExecStep(ExecResult(0, False, "", "", False, 0.1)) for _ in range(8)]
    )
    out = run_eval(
        cfg,
        resume=run_id,
        adapter_factory=_adapter_factory(8),
        sandbox=sb,
        trees=trees,
        grader=Grader(FakeTestRunner([(0, _pass_log()) for _ in range(8)])),
        docker_process=lambda a, e, t: (0, "", ""),
    )
    return out, sb


def test_resume_refuses_a_config_that_would_decide_differently(tmp_path: Path) -> None:
    # A resume runs the plan the run already stored. A config that changes what that plan
    # is — here epochs, which decides how many trials each task has — is refused, since
    # the stored rows and the config would disagree about what the run is.
    cfg, trees, run_id = _interrupted_run(tmp_path, n_tasks=2)
    changed = replace(cfg, epochs=cfg.epochs + 1)
    assert eval_config_hash(changed) != eval_config_hash(cfg)

    out, sb = _resume(changed, trees, run_id)
    assert out.exit_code == 1
    assert out.status == "failed"
    assert "config" in out.message
    assert len(sb.calls) == 0
    with FileCatalog(cfg.catalog_path()) as cat:
        assert EvalStore(cat).get_run(run_id).status == "interrupted"  # type: ignore[union-attr]


def test_resume_takes_a_larger_budget_and_refuses_a_smaller_one(tmp_path: Path) -> None:
    # The budget decides only when a run stops, never what it runs, so a resume may
    # raise a cap — a run stopped at max_wall_hours is continued with a larger one — but
    # a lowered cap would stop it earlier than the stored plan intends.
    cfg, trees, run_id = _interrupted_run(tmp_path, n_tasks=2)

    larger = replace(cfg, budget=replace(cfg.budget, max_wall_hours=cfg.budget.max_wall_hours + 1))
    out_larger, sb_larger = _resume(larger, trees, run_id)
    assert out_larger.exit_code == 0
    assert out_larger.status == "finished"
    assert out_larger.completed_trials == 4
    assert len([c for c in sb_larger.calls if c[0] == "exec"]) == 3

    # A fresh interrupted run, then a resume with a smaller wall cap.
    cfg2, trees2, run_id2 = _interrupted_run(tmp_path / "smaller", n_tasks=2)
    smaller = replace(
        cfg2, budget=replace(cfg2.budget, max_wall_hours=cfg2.budget.max_wall_hours / 2)
    )
    out_smaller, sb_smaller = _resume(smaller, trees2, run_id2)
    assert out_smaller.exit_code == 1
    assert out_smaller.status == "failed"
    assert "budget" in out_smaller.message
    assert len(sb_smaller.calls) == 0
    with FileCatalog(cfg2.catalog_path()) as cat:
        assert EvalStore(cat).get_run(run_id2).status == "interrupted"  # type: ignore[union-attr]


def test_resume_of_a_run_recorded_before_the_budget_less_hash(tmp_path: Path) -> None:
    # Runs recorded before config_hash_no_budget was stored have None for it. They must
    # still resume — the config check has nothing to compare against and steps aside —
    # and the budget check must still protect them.
    cfg, trees, run_id = _interrupted_run(tmp_path / "plain", n_tasks=2)
    with FileCatalog(cfg.catalog_path()) as cat:
        with cat.transaction() as conn:
            conn.execute(
                "UPDATE eval_runs SET config_hash_no_budget = NULL WHERE run_id = ?", (run_id,)
            )
        assert EvalStore(cat).get_run(run_id).config_hash_no_budget is None  # type: ignore[union-attr]
    out, _ = _resume(cfg, trees, run_id)
    assert out.exit_code == 0 and out.status == "finished"

    cfg2, trees2, run_id2 = _interrupted_run(tmp_path / "lowered", n_tasks=2)
    with FileCatalog(cfg2.catalog_path()) as cat:
        with cat.transaction() as conn:
            conn.execute(
                "UPDATE eval_runs SET config_hash_no_budget = NULL WHERE run_id = ?", (run_id2,)
            )
    lowered = replace(
        cfg2, budget=replace(cfg2.budget, max_wall_hours=cfg2.budget.max_wall_hours / 2)
    )
    out2, sb2 = _resume(lowered, trees2, run_id2)
    assert out2.exit_code == 1 and out2.status == "failed"
    assert "budget" in out2.message
    assert len(sb2.calls) == 0


@pytest.mark.parametrize(
    ("replanning", "flag"),
    [
        ({"arms": ["arm-a"]}, "--arm"),
        ({"limit": 1}, "--limit"),
        ({"epochs": 1}, "--epochs"),
    ],
)
def test_resume_refuses_the_flags_that_replan_a_run(
    tmp_path: Path, replanning: dict[str, Any], flag: str
) -> None:
    # A resume runs the plan the run already stored. --arm, --limit and --epochs each
    # describe a different plan, so with --resume they can only be ignored or mislead;
    # the resume refuses and names the flag rather than quietly running something else.
    cfg, trees, run_id = _interrupted_run(tmp_path, n_tasks=2)
    sb = FakeBackend(
        script=[FakeExecStep(ExecResult(0, False, "", "", False, 0.1)) for _ in range(8)]
    )
    out = run_eval(
        cfg,
        resume=run_id,
        adapter_factory=_adapter_factory(8),
        sandbox=sb,
        trees=trees,
        grader=Grader(FakeTestRunner([(0, _pass_log()) for _ in range(8)])),
        docker_process=lambda a, e, t: (0, "", ""),
        **replanning,
    )
    assert out.exit_code == 1
    assert out.status == "failed"
    assert flag in out.message
    assert len(sb.calls) == 0
    with FileCatalog(cfg.catalog_path()) as cat:
        # Nothing ran and nothing was requeued: the run is exactly as it was interrupted.
        store = EvalStore(cat)
        assert store.get_run(run_id).status == "interrupted"  # type: ignore[union-attr]
        assert sum(1 for r in store.trials(run_id) if r.status == "done") == 1


def test_wall_cap_after_final_trial_completes_finishes_not_interrupted(tmp_path: Path) -> None:
    cfg, trees = _seed_env(tmp_path, n_tasks=1, max_trials=10, max_wall_hours=1.0)
    # 1 task * 2 arms * 1 epoch = 2 trials. Deadline expires after the 2nd trial finishes.
    ticks = iter([0.0, 10.0, 20.0, 4000.0])
    out = run_eval(
        cfg,
        epochs=1,
        adapter_factory=_adapter_factory(2),
        sandbox=FakeBackend(
            script=[FakeExecStep(ExecResult(0, False, "", "", False, 0.1)) for _ in range(2)]
        ),
        trees=trees,
        grader=Grader(FakeTestRunner([(0, _pass_log()) for _ in range(2)])),
        clock=lambda: next(ticks, 4000.0),
    )
    assert out.exit_code == 0
    assert out.status == "finished"
    assert out.completed_trials == 2
    assert out.planned_trials == 2
    assert out.run_id is not None
    with FileCatalog(cfg.catalog_path()) as cat:
        run_row = EvalStore(cat).get_run(out.run_id)
        assert run_row is not None
        assert run_row.status == "finished"


class _ParallelFakeAdapter(FakeAdapter):
    """FakeAdapter with no script: every trial gets the same invocation and report."""

    def invocation(self, ctx: Any) -> Invocation:
        _ = ctx
        return Invocation(argv=("/bin/ok",), env={}, stdin=None, files={})

    def report(self, ctx: Any, result: Any) -> AgentReport:
        _ = ctx, result
        return AgentReport(usage=None, events=(), crashed=False)


def test_parallel_wall_cap_after_final_trial_completes_finishes_not_interrupted(
    tmp_path: Path,
) -> None:
    cfg, trees = _seed_env(tmp_path, n_tasks=1, max_trials=10, max_wall_hours=1.0)
    # 1 task * 2 arms * 1 epoch = 2 trials, 2 workers. The wall cap expires with both
    # trials finished and nothing left to start.
    ticks = iter([0.0, 10.0, 10.0])
    out = run_eval(
        cfg,
        epochs=1,
        workers=2,
        adapter_factory=lambda spec: _ParallelFakeAdapter(spec),
        sandbox=FakeBackend(
            script=[FakeExecStep(ExecResult(0, False, "", "", False, 0.1)) for _ in range(2)]
        ),
        trees=trees,
        grader=Grader(FakeTestRunner([(0, _pass_log()) for _ in range(2)])),
        clock=lambda: next(ticks, 4000.0),
    )
    assert out.exit_code == 0
    assert out.status == "finished"
    assert out.completed_trials == 2
    assert out.planned_trials == 2
    assert out.run_id is not None
    with FileCatalog(cfg.catalog_path()) as cat:
        run_row = EvalStore(cat).get_run(out.run_id)
        assert run_row is not None
        assert run_row.status == "finished"
        rows = EvalStore(cat).trials(out.run_id)
        assert sum(1 for r in rows if r.status == "done") == 2


def test_parallel_wall_cap_with_pending_trials_interrupts_after_in_flight_finish(
    tmp_path: Path,
) -> None:
    # 2 tasks * 2 arms * 1 epoch = 4 trials, 2 workers: the cap expires with 2 running and
    # 2 still pending. Those 2 finish and are recorded; nothing new starts; exit 2.
    cfg, trees = _seed_env(tmp_path, n_tasks=2, max_trials=10, max_wall_hours=1.0)
    ticks = iter([0.0, 10.0, 10.0])
    sb = FakeBackend(
        script=[FakeExecStep(ExecResult(0, False, "", "", False, 0.1)) for _ in range(4)]
    )
    out = run_eval(
        cfg,
        epochs=1,
        workers=2,
        adapter_factory=lambda spec: _ParallelFakeAdapter(spec),
        sandbox=sb,
        grader=Grader(FakeTestRunner([(0, _pass_log()) for _ in range(4)])),
        trees=trees,
        clock=lambda: next(ticks, 4000.0),
    )
    assert out.exit_code == 2
    assert out.status == "interrupted"
    assert out.completed_trials == 2
    assert out.planned_trials == 4
    assert out.run_id is not None
    with FileCatalog(cfg.catalog_path()) as cat:
        run_row = EvalStore(cat).get_run(out.run_id)
        assert run_row is not None
        assert run_row.status == "interrupted"
        rows = EvalStore(cat).trials(out.run_id)
        assert sum(1 for r in rows if r.status == "done") == 2
        assert sum(1 for r in rows if r.status == "pending") == 2
        assert sum(1 for r in rows if r.status == "running") == 0
    # Only the 2 claimed trials reached the backend; nothing new started after the cap.
    assert len([c for c in sb.calls if c[0] == "create"]) == 2


# ---- EV14b: a run with egress ---------------------------------------------------------


def test_an_egress_run_is_refused_without_a_preflight_probe_and_runs_with_one_that_passes(
    tmp_path: Path,
) -> None:
    # The probe is what shows the host firewall holds (5.3). No probe is not a passed
    # probe: a run with egress fails closed, and starts no trial.
    cfg, trees = _seed_env(tmp_path, n_tasks=1, with_cred=True)
    never = FakeBackend(script=[])
    refused = run_eval(cfg, epochs=1, sandbox=never, trees=trees)
    assert refused.exit_code == 1
    assert refused.status == "failed"
    assert refused.message is not None and "preflight" in refused.message
    assert refused.run_id is None
    assert never.calls == []

    checked = FakeBackend(script=[FakeExecStep(ExecResult(0, False, "", "", False, 0.0))] * 2)
    ran = run_eval(
        cfg,
        epochs=1,
        sandbox=checked,
        trees=trees,
        adapter_factory=_adapter_factory(2),
        grader=Grader(FakeTestRunner([])),
        egress_preflight=lambda image: True,
    )
    assert len(checked.specs) == 2
    assert ran.status == "finished"


def test_a_rejected_credential_stops_the_run_at_once(tmp_path: Path) -> None:
    # One trial whose provider rejected the credential says how every other one would
    # end. No further trial is started, and the ones already running finish. The run is
    # interrupted, so a resume retries once the credential is fixed.
    rejected = ExecResult(0, False, "", "", False, 0.0, provider_signal="credential_rejected")
    # Three trials are planned. With two workers the second was already running when the
    # first came back, so it finishes too; the third is never started.
    for workers, started in ((1, 1), (2, 2)):
        cfg, trees = _seed_env(tmp_path / f"w{workers}", n_tasks=3, with_cred=True)
        sandbox = FakeBackend(script=[FakeExecStep(rejected) for _ in range(6)])
        out = run_eval(
            cfg,
            arms=["arm-a"],
            epochs=1,
            workers=workers,
            adapter_factory=_adapter_factory(6),
            sandbox=sandbox,
            trees=trees,
            grader=Grader(FakeTestRunner([])),
            egress_preflight=lambda image: True,
        )
        assert out.exit_code == 2
        assert out.status == "interrupted"
        assert out.message is not None and "credential" in out.message
        assert len(sandbox.specs) == started
        assert out.run_id is not None
        with FileCatalog(cfg.catalog_path()) as cat:
            store = EvalStore(cat)
            run = store.get_run(out.run_id)
            assert run is not None and run.status == "interrupted"
            rows = store.trials(out.run_id)
        ended = [row for row in rows if row.status == "done"]
        assert [(row.outcome, row.error_code) for row in ended] == [
            ("infra_error", "credential_rejected")
        ] * started
        assert len([row for row in rows if row.status != "done"]) == 3 - started


def test_the_docker_backend_a_run_builds_serves_the_configured_upstreams(tmp_path: Path) -> None:
    # Without them the backend refuses an egress spec: it has nowhere to send the trial.
    wired, _ = _seed_env(tmp_path, n_tasks=1, with_cred=True, with_upstream=True)
    backend = backend_for("docker", wired)
    assert isinstance(backend, DockerBackend)
    assert backend.upstreams == wired.gateway.upstreams
    assert backend.gateway_image == wired.sandbox.gateway_image
    bare, _ = _seed_env(tmp_path / "bare", n_tasks=1)
    bare_backend = backend_for("docker", bare)
    assert isinstance(bare_backend, DockerBackend)
    assert bare_backend.upstreams == ()


def test_the_preflight_probe_is_asked_about_the_image_an_egress_trial_runs_in(
    tmp_path: Path,
) -> None:
    # The probe is a throwaway container. It runs in an image a trial will run in: the
    # only one the run knows is there, and pinned.
    cfg, trees = _seed_env(tmp_path, n_tasks=1, with_cred=True)
    asked: list[str] = []

    def passes(image: str) -> bool:
        asked.append(image)
        return True

    ran = FakeBackend(script=[FakeExecStep(ExecResult(0, False, "", "", False, 0.0))] * 2)
    run_eval(
        cfg,
        epochs=1,
        sandbox=ran,
        trees=trees,
        adapter_factory=_adapter_factory(2),
        grader=Grader(FakeTestRunner([])),
        egress_preflight=passes,
    )
    with FileCatalog(cfg.catalog_path()) as cat:
        image = select_tasks(cat, cfg).tasks[0].image
    assert asked == [image]
    assert len(ran.specs) == 2


def test_a_preflight_probe_that_cannot_run_refuses_the_run_and_says_why(tmp_path: Path) -> None:
    # A probe that did not finish has shown nothing. The run is refused, as for a probe
    # that failed, and the message tells the two apart.
    cfg, trees = _seed_env(tmp_path, n_tasks=1, with_cred=True)
    never = FakeBackend(script=[])

    def cannot(image: str) -> bool:
        raise SandboxError(f"the probe cannot start in {image}")

    refused = run_eval(cfg, epochs=1, sandbox=never, trees=trees, egress_preflight=cannot)
    assert refused.exit_code == 1
    assert refused.status == "failed"
    assert refused.message is not None
    assert "could not run" in refused.message
    assert "the probe cannot start" in refused.message
    assert never.calls == []
