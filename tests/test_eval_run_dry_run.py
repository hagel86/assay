"""What a dry run refuses: a run whose arm names a server or a hook its adapter has no way to
give, or arguments its adapter gives no command, or that names a setup command its backend
cannot run, is refused by `assay eval run --dry-run` as the real run refuses it before its
first trial — the same words, exit 1, and nothing made or recorded. A dry run of a config
that passes them answers `dry_run` at exit 0 with the planned count, and an adapter of no
name is said in a dry run too. Nothing here spends a token, starts a container or uses the
network."""

from __future__ import annotations

import io
import json
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from test_eval_run import _adapter_factory, _seed_env
from test_eval_run_outcomes import _graded

import assay.eval.run as run_module
from assay.catalog.store import FileCatalog
from assay.config.errors import ConfigError
from assay.eval.config import config_hash_without_budget, parse_eval_config
from assay.eval.grader import Grader
from assay.eval.run import RunOutcome, run_cli_eval, run_eval
from assay.eval.sandbox.docker_backend import DockerBackend
from assay.eval.store import EvalArm, EvalStore
from assay.eval.trees import SourceTarget, TreeCache
from assay.eval.types import ArmSpec, HarnessSpec, SourceSetup, canonical_json
from assay.testing.fake_sandbox import FakeBackend
from assay.testing.fake_testrunner import FakeTestRunner

_SERVER = {"name": "memory", "command": ["node", "{bundle_dir}/memory/index.js"]}
_HOOK = {"event": "Stop", "command": ["true"]}


def _arm(tools: dict[str, Any] | None, arm_id: str = "one") -> ArmSpec:
    """The arm as the config reads it from a document, tools and all."""
    (arm,) = parse_eval_config(
        {
            "schema_version": 1,
            "catalog": "file:///srv/assay/catalog",
            "workdir": "/srv/assay/eval-work",
            "budget": {"max_trials": 50, "max_wall_hours": 12},
            "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/agent"]}},
            "arms": [{"id": arm_id, "harness": "fake", "model": "m", "tools": tools}],
        }
    ).arms
    return arm


def plain_trees(root: Path) -> TreeCache:
    return TreeCache(root, provider_for=lambda source: SourceTarget(str(root)))


def _holds_no_run(cfg: Any) -> None:
    with FileCatalog(cfg.catalog_path()) as cat:
        assert EvalStore(cat).list_runs() == ()


def test_a_dry_run_refuses_an_arm_its_harness_has_no_way_to_take(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plain, _ = _seed_env(tmp_path, n_tasks=2)
    harness = replace(plain.harnesses[0], command=("/bin/agent", "--model", "{model}"))
    cfg = replace(plain, harnesses=(harness,), arms=(_arm({"mcp_servers": [_SERVER]}),))

    said = io.StringIO()
    code = run_cli_eval(cfg, keep_workdirs=False, dry_run=True, stream=said)

    assert code == 1
    assert "status: failed  planned: 4  completed: 0  backend: docker" in said.getvalue()
    assert "run_id:" not in said.getvalue()
    assert (
        "arm one: the cli adapter has no way to give a harness MCP servers: mcp_args"
        " under the harness names the words that take an MCP config file (harness fake)"
    ) in capsys.readouterr().err
    _holds_no_run(cfg)


def test_a_dry_run_refuses_arguments_where_no_adapter_gives_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plain, _ = _seed_env(tmp_path, n_tasks=1)
    cfg = replace(plain, arms=(_arm({"args": ["--quiet"]}),))
    monkeypatch.setattr(run_module, "_CLI_ADAPTER_FACTORY", _adapter_factory(0))

    code = run_cli_eval(cfg, keep_workdirs=False, dry_run=True)

    assert code == 1
    read = capsys.readouterr()
    assert "status: failed  planned: 2  completed: 0  backend: docker" in read.out
    assert "arm one: the fake adapter gives a command no extra arguments (harness fake)" in (
        read.err
    )
    _holds_no_run(cfg)


def test_a_dry_run_refuses_a_setup_its_backend_cannot_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The config's backend is the one asked whether it can run a setup command: a backend
    # with no way to run one is refused here as a run refuses it. Where such a backend comes
    # from is the caller's to give (the config names docker or openshell alone, and both have
    # a way), so the test gives one, as a caller of the run would.
    plain, _ = _seed_env(tmp_path, n_tasks=1)
    cfg = replace(plain, setup=(SourceSetup("src1", ("make", "deps")),))
    monkeypatch.setattr(run_module, "backend_for", lambda name, config: FakeBackend())

    said = io.StringIO()
    code = run_cli_eval(cfg, keep_workdirs=False, dry_run=True, stream=said)

    assert code == 1
    assert "the fake backend cannot run a setup command" in capsys.readouterr().err
    _holds_no_run(cfg)


def test_a_dry_run_of_a_good_config_answers_dry_run_at_exit_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain, _ = _seed_env(tmp_path, n_tasks=2)
    sandbox = FakeBackend()
    monkeypatch.setattr(run_module, "_CLI_SANDBOX_FACTORY", lambda cfg: sandbox)

    said = io.StringIO()
    code = run_cli_eval(plain, keep_workdirs=False, dry_run=True, stream=said)

    assert code == 0
    assert "status: dry_run  planned: 8  completed: 0  backend: docker" in said.getvalue()
    _holds_no_run(plain)
    assert sandbox.calls == []


def test_a_resume_s_dry_run_is_refused_the_same_way(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plain, _ = _seed_env(tmp_path, n_tasks=1)
    harness = replace(plain.harnesses[0], command=("/bin/agent", "--model", "{model}"))
    cfg = replace(plain, harnesses=(harness,), arms=(_arm({"hooks": [_HOOK]}),))
    with FileCatalog(cfg.catalog_path()) as cat:
        store = EvalStore(cat)
        store.create_run(
            run_id="run-1",
            config_hash="h",
            config_hash_no_budget=config_hash_without_budget(cfg),
            config_blob="{}",
            task_set_hash="h",
            prompt_hash="h",
            seed=11,
            sandbox_backend="docker",
            budget_json=canonical_json(cfg.budget),
            assay_version="0.1.0",
        )
        store.add_arm(
            EvalArm("run-1", "one", "f", "fake", "1.0", None, None, "m", "{}"),
        )
        store.plan_trials("run-1", [("one", "github:org/repo:1", 0)])

    said = io.StringIO()
    code = run_cli_eval(cfg, resume="run-1", keep_workdirs=False, dry_run=True, stream=said)

    assert code == 1
    assert "run_id: run-1" in said.getvalue()
    assert (
        "arm one: the cli adapter has no way to give a harness hooks: no shape of them is"
        " generic (harness fake)"
    ) in capsys.readouterr().err
    with FileCatalog(cfg.catalog_path()) as cat:
        store = EvalStore(cat)
        assert [row.run_id for row in store.list_runs()] == ["run-1"]
        row = store.get_run("run-1")
        assert row is not None and row.status == "running"


def test_an_adapter_of_no_name_is_said_in_a_dry_run_too(tmp_path: Path) -> None:
    plain, _ = _seed_env(tmp_path, n_tasks=1)
    harness = replace(plain.harnesses[0], adapter="no-such-adapter")
    cfg = replace(plain, harnesses=(harness,))

    with pytest.raises(ConfigError) as said:
        run_cli_eval(cfg, keep_workdirs=False, dry_run=True, stream=io.StringIO())

    assert "unknown adapter" in str(said.value)


def test_a_dry_run_asks_only_about_the_arms_its_command_would_plan(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Where the command plans an arm of its own, the adapters are built as a run of those
    # arms builds them: an arm whose harness no planned arm serves is not asked of, and its
    # harness's way with its tools refuses nothing.
    plain, _ = _seed_env(tmp_path, n_tasks=1)
    harness = replace(plain.harnesses[0], command=("/bin/agent", "--model", "{model}"))
    other = HarnessSpec(name="other", adapter="cli", command=("/bin/other", "--model", "{model}"))
    lost = parse_eval_config(
        {
            "schema_version": 1,
            "catalog": "file:///srv/assay/catalog",
            "workdir": "/srv/assay/eval-work",
            "budget": {"max_trials": 50, "max_wall_hours": 12},
            "harnesses": {"other": {"adapter": "cli", "command": ["/bin/other"]}},
            "arms": [
                {
                    "id": "lost",
                    "harness": "other",
                    "model": "m",
                    "tools": {"mcp_servers": [_SERVER]},
                }
            ],
        }
    ).arms[0]
    cfg = replace(plain, harnesses=(harness, other), arms=(lost,))

    said = io.StringIO()
    code = run_cli_eval(cfg, arms=["lost"], keep_workdirs=False, dry_run=True, stream=said)
    assert code == 1
    assert "arm lost:" in capsys.readouterr().err

    kept = _arm({"args": ["--quick"]}, arm_id="kept")
    cfg = replace(plain, harnesses=(harness, other), arms=(kept, lost))

    said = io.StringIO()
    code = run_cli_eval(cfg, arms=["kept"], keep_workdirs=False, dry_run=True, stream=said)
    assert code == 0
    assert "status: dry_run" in said.getvalue()
    _holds_no_run(cfg)


def test_a_dry_run_asks_the_backend_of_its_setup_where_one_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Where the config names no setup command, the backend is asked of nothing: a backend
    # with no way to run one refuses no run that names none.
    plain, _ = _seed_env(tmp_path, n_tasks=1)
    monkeypatch.setattr(run_module, "backend_for", lambda name, config: FakeBackend())

    said = io.StringIO()
    code = run_cli_eval(plain, keep_workdirs=False, dry_run=True, stream=said)

    assert code == 0
    assert "status: dry_run" in said.getvalue()
    _holds_no_run(plain)


def test_a_refused_dry_run_answers_with_the_counts_of_the_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plain, _ = _seed_env(tmp_path, n_tasks=2)
    with FileCatalog(plain.catalog_path()) as cat:
        held = cat.list_records()[0]
        cat.upsert_record(replace(held, visibility="held_out"))
    arm_one = _arm({"mcp_servers": [_SERVER]}, arm_id="one")
    arm_two = _arm({"mcp_servers": [_SERVER]}, arm_id="two")
    cfg = replace(plain, arms=(arm_one, arm_two))

    # The held-out task is not planned: one task, two epochs, two arms.
    said = io.StringIO()
    assert run_cli_eval(cfg, keep_workdirs=False, dry_run=True, stream=said) == 1
    assert "planned: 4  completed: 0" in said.getvalue()

    said = io.StringIO()
    assert (
        run_cli_eval(cfg, include_held_out=True, keep_workdirs=False, dry_run=True, stream=said)
        == 1
    )
    assert "planned: 8  completed: 0" in said.getvalue()

    said = io.StringIO()
    assert run_cli_eval(cfg, epochs=1, keep_workdirs=False, dry_run=True, stream=said) == 1
    assert "planned: 2  completed: 0" in said.getvalue()

    said = io.StringIO()
    assert (
        run_cli_eval(
            cfg, include_held_out=True, limit=1, keep_workdirs=False, dry_run=True, stream=said
        )
        == 1
    )
    assert "planned: 4  completed: 0" in said.getvalue()

    out = io.StringIO()
    assert (
        run_cli_eval(cfg, arms=["one"], keep_workdirs=False, dry_run=True, as_json=True, stream=out)
        == 1
    )
    said_json = json.loads(out.getvalue())
    assert said_json == {
        "run_id": None,
        "status": "failed",
        "exit_code": 1,
        "planned_trials": 2,
        "completed_trials": 0,
        "arms": ["one"],
        "backend": "docker",
        "message": mock.ANY,
    }
    # The JSON is printed at two-space indent: a line of the body, and no more.
    assert out.getvalue().startswith('{\n  "run_id": null,\n')
    _holds_no_run(cfg)


def test_the_command_hands_the_run_what_was_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain, _ = _seed_env(tmp_path, n_tasks=1, with_cred=True)
    harness = replace(plain.harnesses[0])
    cfg = replace(plain, harnesses=(harness,))
    monkeypatch.setenv("ASSAY_CLAUDE_TOKEN", "the token the gateway holds")
    trees = object()
    grader = object()
    asked: dict[str, Any] = {}

    def recorder(config: Any, **kwargs: Any) -> Any:
        asked.update(kwargs)
        return RunOutcome(
            exit_code=0,
            run_id="run-x",
            status="finished",
            planned_trials=1,
            completed_trials=1,
            arms=tuple(arm.id for arm in config.arms),
            backend=config.sandbox.backend,
        )

    monkeypatch.setattr(run_module, "run_eval", recorder)
    monkeypatch.setattr(run_module, "_CLI_TREES_FACTORY", lambda config: trees)
    monkeypatch.setattr(run_module, "_CLI_GRADER_FACTORY", lambda config: grader)

    class _Docker(DockerBackend):
        pass

    monkeypatch.setattr(
        run_module,
        "_CLI_SANDBOX_FACTORY",
        lambda config: _Docker(upstreams=(), gateway_image=config.sandbox.gateway_image),
    )

    said = io.StringIO()
    code = run_cli_eval(
        cfg,
        arms=["arm-a"],
        limit=1,
        epochs=1,
        dry_run=False,
        include_held_out=True,
        keep_workdirs=True,
        stream=said,
    )

    assert code == 0
    assert asked["arms"] == ["arm-a"]
    assert asked["limit"] == 1
    assert asked["epochs"] == 1
    assert asked["resume"] is None
    assert asked["dry_run"] is False
    assert asked["include_held_out"] is True
    assert asked["keep_workdirs"] is True
    assert asked["workers"] == cfg.max_parallel
    assert asked["adapter_factory"] is run_module._CLI_ADAPTER_FACTORY
    assert isinstance(asked["sandbox"], DockerBackend)
    assert asked["trees"] is trees
    assert asked["grader"] is grader
    assert asked["egress_preflight"] is not None
    assert asked["secrets"] == ("the token the gateway holds",)


def test_the_command_hands_a_refusing_non_dry_run_to_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plain, _ = _seed_env(tmp_path, n_tasks=1)
    cfg = replace(plain, arms=(_arm({"mcp_servers": [_SERVER]}),))
    asked: dict[str, Any] = {}

    def recorder(config: Any, **kwargs: Any) -> Any:
        asked.update(kwargs)
        return RunOutcome(
            exit_code=1,
            run_id=None,
            status="failed",
            planned_trials=2,
            completed_trials=0,
            arms=tuple(arm.id for arm in config.arms),
            backend=config.sandbox.backend,
            message="arm one: refused as a run refuses it",
        )

    monkeypatch.setattr(run_module, "run_eval", recorder)
    monkeypatch.setattr(run_module, "_CLI_ADAPTER_FACTORY", _adapter_factory(0))
    monkeypatch.setattr(run_module, "_CLI_TREES_FACTORY", lambda config: object())
    monkeypatch.setattr(run_module, "_CLI_GRADER_FACTORY", lambda config: object())

    code = run_cli_eval(cfg, keep_workdirs=False, dry_run=False)

    assert code == 1
    assert "arm one: refused as a run refuses it" in capsys.readouterr().err
    # The run itself was handed what the command was given, whatever it refuses.
    assert asked["dry_run"] is False
    assert asked["resume"] is None
    assert asked["arms"] is None
    _holds_no_run(cfg)


def test_the_command_hands_a_resume_its_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plain, _ = _seed_env(tmp_path, n_tasks=1)
    asked: dict[str, Any] = {}

    def recorder(config: Any, **kwargs: Any) -> Any:
        asked.update(kwargs)
        return RunOutcome(
            exit_code=0,
            run_id="run-1",
            status="finished",
            planned_trials=2,
            completed_trials=2,
            arms=("one",),
            backend="docker",
        )

    monkeypatch.setattr(run_module, "run_eval", recorder)
    monkeypatch.setattr(run_module, "_CLI_TREES_FACTORY", lambda config: object())
    monkeypatch.setattr(run_module, "_CLI_GRADER_FACTORY", lambda config: object())

    said = io.StringIO()
    code = run_cli_eval(
        plain,
        resume="run-1",
        keep_workdirs=False,
        dry_run=False,
        stream=said,
    )

    assert code == 0
    assert asked["resume"] == "run-1"
    assert "run_id: run-1" in said.getvalue()
    assert asked["arms"] is None and asked["limit"] is None and asked["epochs"] is None


def test_the_grader_is_built_of_the_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plain, _ = _seed_env(tmp_path, n_tasks=1)
    built: list[Any] = []

    def _grader_factory(config: Any) -> Any:
        built.append(config)
        return object()

    def recorder(config: Any, **kwargs: Any) -> Any:
        return RunOutcome(
            exit_code=0,
            run_id="run-x",
            status="finished",
            planned_trials=2,
            completed_trials=2,
            arms=("one",),
            backend="docker",
        )

    monkeypatch.setattr(run_module, "run_eval", recorder)
    monkeypatch.setattr(run_module, "_CLI_TREES_FACTORY", lambda config: object())
    monkeypatch.setattr(run_module, "_CLI_GRADER_FACTORY", _grader_factory)

    code = run_cli_eval(plain, keep_workdirs=False, dry_run=False)

    assert code == 0
    assert built == [plain]


def test_a_dry_run_of_run_eval_itself_refuses_as_a_run_does(tmp_path: Path) -> None:
    plain, trees = _seed_env(tmp_path, n_tasks=1)
    cfg = replace(plain, arms=(_arm({"mcp_servers": [_SERVER]}),))
    sandbox = FakeBackend()

    said = run_eval(
        cfg,
        dry_run=True,
        sandbox=sandbox,
        trees=trees,
        grader=_graded(0),
    )

    assert said.status == "failed"
    assert said.exit_code == 1
    assert (
        "arm one: the cli adapter has no way to give a harness MCP servers: mcp_args"
        " under the harness names the words that take an MCP config file (harness fake)"
    ) in said.message
    assert sandbox.calls == []
    _holds_no_run(cfg)


def test_a_dry_run_says_of_a_setup_command_no_task_runs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plain, trees = _seed_env(tmp_path, n_tasks=1)
    cfg = replace(plain, setup=(SourceSetup("src-gone", ("make", "deps")),))

    said = run_eval(
        cfg,
        dry_run=True,
        adapter_factory=_adapter_factory(0),
        trees=trees,
        grader=_graded(0),
    )

    assert said.status == "dry_run"
    assert said.exit_code == 0
    assert "no selected task is from it" in capsys.readouterr().err


def test_a_dry_run_answers_the_budget_refusal_before_the_tools_refusal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plain, _ = _seed_env(tmp_path, n_tasks=4)
    cfg = replace(
        plain,
        budget=replace(plain.budget, max_trials=1),
        arms=(_arm({"mcp_servers": [_SERVER]}),),
    )

    said = run_eval(
        cfg,
        dry_run=True,
        sandbox=FakeBackend(),
        trees=plain_trees(tmp_path / "trees"),
        grader=_graded(0),
    )

    assert said.status == "failed"
    assert "exceeds budget.max_trials" in said.message
    assert not (Path(plain.workdir) / "trials").exists()


def test_a_refused_dry_run_builds_nothing_of_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain, _ = _seed_env(tmp_path, n_tasks=1)
    cfg = replace(plain, arms=(_arm({"mcp_servers": [_SERVER]}),))
    built: list[str] = []

    def _sandbox_factory(config: Any) -> Any:
        built.append("sandbox")
        return object()

    def _trees_factory(config: Any) -> Any:
        built.append("trees")
        return object()

    def _grader_factory(config: Any) -> Any:
        built.append("grader")
        return object()

    monkeypatch.setattr(run_module, "_CLI_SANDBOX_FACTORY", _sandbox_factory)
    monkeypatch.setattr(run_module, "_CLI_TREES_FACTORY", _trees_factory)
    monkeypatch.setattr(run_module, "_CLI_GRADER_FACTORY", _grader_factory)

    said = io.StringIO()
    code = run_cli_eval(cfg, keep_workdirs=False, dry_run=True, stream=said)

    assert code == 1
    assert built == []
    _holds_no_run(cfg)


def test_a_dry_run_asks_the_sandbox_the_run_was_given(tmp_path: Path) -> None:
    plain, trees = _seed_env(tmp_path, n_tasks=1)
    cfg = replace(plain, setup=(SourceSetup("src1", ("make", "deps")),))
    sandbox = FakeBackend()

    said = run_eval(
        cfg,
        dry_run=True,
        sandbox=sandbox,
        trees=trees,
        grader=_graded(0),
    )

    assert said.status == "failed"
    assert "the fake backend cannot run a setup command" in said.message


def test_a_worker_error_is_scrubbed_of_the_secret(tmp_path: Path) -> None:
    plain, _ = _seed_env(tmp_path, n_tasks=1)
    canary = "sk-ant-api03-CanarySecret99887766"

    class _BrokenTrees(TreeCache):
        def base_tree(self, task: Any) -> Any:
            raise RuntimeError(f"the trees broke with {canary} in the message")

    broken = _BrokenTrees(
        tmp_path / "trees", provider_for=lambda source: SourceTarget(str(tmp_path))
    )

    said = run_eval(
        plain,
        dry_run=False,
        sandbox=FakeBackend(),
        trees=broken,
        grader=Grader(FakeTestRunner([])),
        secrets=(canary,),
    )

    assert said.status == "finished" and said.run_id is not None
    with FileCatalog(plain.catalog_path()) as cat:
        rows = EvalStore(cat).trials(said.run_id)
        assert rows and rows[0].error_code == "worker_error"
        assert rows[0].agent_log_ref is not None
        kept = cat.get_blob(rows[0].agent_log_ref).decode("utf-8")
    assert "the trees broke with" in kept
    assert canary not in kept
    assert "***" in kept
