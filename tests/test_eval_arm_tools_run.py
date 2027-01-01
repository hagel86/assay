"""A run whose arms name tools. Two arms which share a harness and a model and differ only in
their MCP servers, hooks and arguments each get their own: every trial of an arm gives its
harness what that arm names, and the prompt is the same for both. A run with an arm that names
a server or a hook and a harness whose adapter has no way to give it is refused before any
trial. What each arm named is recorded with the run and read by the report, which says of an
arm recorded before tools were that none is recorded. Nothing here spends a token, starts a
container or uses the network."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any, ClassVar, cast

import pytest
from test_eval_config import _minimal_doc
from test_eval_run import _adapter_factory, _seed_env
from test_eval_run_outcomes import _graded
from test_eval_trial import _setup_trial

from assay.catalog import migrations
from assay.catalog.store import FileCatalog
from assay.eval import tools as arm_tools
from assay.eval.adapters import adapter_for
from assay.eval.adapters.base import (
    NO_TOOLS_NAMED,
    AgentProcessResult,
    AgentReport,
    HarnessAdapter,
    Invocation,
    TrialContext,
)
from assay.eval.config import parse_eval_config
from assay.eval.report import build_report
from assay.eval.report import render_json as report_json
from assay.eval.report import render_text as report_text
from assay.eval.run import RunOutcome, run_eval
from assay.eval.sandbox.base import ExecResult, SandboxError
from assay.eval.store import EvalArm, EvalStore, EvalStoreError
from assay.eval.tasks import select_tasks
from assay.eval.types import ArmSpec, HarnessSpec, SourceSetup, ToolsSpec, canonical_json
from assay.testing.fake_sandbox import FakeBackend, FakeExecStep
from assay.testing.fake_setup import FakeSetupBackend
from assay.types import Outcome

_CLAUDE = ("/opt/harness/bin/claude", "-p", "--model", "{model}")
_STREAM = ("--output-format", "stream-json", "--verbose")
_MEMORY = {"name": "memory", "command": ["node", "{bundle_dir}/memory/index.js"]}
_HOOK = {"event": "Stop", "command": ["true"]}
_TOOLS: dict[str, Any] = {
    "mcp_servers": [_MEMORY],
    "hooks": [_HOOK],
    "args": ["--disallowedTools", "WebFetch"],
}
_TOOLS_LINE = "  tools: mcp_servers=memory  hooks=1  args=2"
# Two tasks, each twice, for one arm.
_OF_AN_ARM = 4


def _arm(named: str, tools: dict[str, Any] | None) -> ArmSpec:
    """The arm as the config reads it from a document, tools and all."""
    (arm,) = parse_eval_config(
        {
            **_minimal_doc(),
            "harnesses": {"cc": {"adapter": "claude_code", "command": list(_CLAUDE)}},
            "arms": [{"id": named, "harness": "cc", "model": "m", "tools": tools}],
        }
    ).arms
    return arm


def _config(tmp_path: Path, **arms: dict[str, Any] | None) -> tuple[Any, Any]:
    """The seeded catalog's config over one Claude Code harness and the arms ``arms`` names,
    each of the same model with the tools it is given or none. Its trees."""
    plain, trees = _seed_env(tmp_path, n_tasks=2)
    return (
        replace(
            plain,
            harnesses=(HarnessSpec(name="cc", adapter="claude_code", command=_CLAUDE),),
            arms=tuple(_arm(named, tools) for named, tools in arms.items()),
        ),
        trees,
    )


def _sandbox(n: int, *, setup: bool = False) -> FakeBackend:
    """A sandbox whose next ``n`` trials end well, each with a setup command before the agent's
    where ``setup`` says so."""
    steps: list[FakeExecStep] = []
    for _ in range(n):
        if setup:
            steps.append(FakeExecStep(ExecResult(0, False, "", "", False, 1.0)))
        steps.append(FakeExecStep(ExecResult(0, False, "", "", False, 0.1)))
    return FakeBackend(script=steps)


def _run(
    cfg: Any, trees: Any, sandbox: Any, *, adapters: Any = adapter_for, **what: Any
) -> RunOutcome:
    return run_eval(
        cfg,
        adapter_factory=adapters,
        **what,
        sandbox=sandbox,
        trees=trees,
        grader=_graded(16),
        docker_process=lambda argv, env, timeout: (0, "", ""),
    )


def _ran(
    tmp_path: Path, *, adapters: Any = adapter_for, **arms: dict[str, Any] | None
) -> tuple[Any, FakeBackend, str]:
    """A finished run of the arms named over the seeded catalog: its config, the sandbox and
    the run's id."""
    cfg, trees = _config(tmp_path, **arms)
    trials = _OF_AN_ARM * len(arms)
    sandbox = _sandbox(trials)

    out = _run(cfg, trees, sandbox, adapters=adapters)

    assert (out.exit_code, out.status, out.completed_trials) == (0, "finished", trials)
    assert out.run_id is not None
    return cfg, sandbox, out.run_id


def _trials_of(cfg: Any, sandbox: FakeBackend, run_id: str) -> list[tuple[str, Any, Any]]:
    """For each trial as it ran: its arm, the spec its sandbox was made under, and its command."""
    with FileCatalog(cfg.catalog_path()) as cat:
        rows = EvalStore(cat).trials(run_id)
    made = [cast(Any, what) for name, what in sandbox.calls if name == "create"]
    ran = [cast(Any, what)[0] for name, what in sandbox.calls if name == "exec"]
    return [(row.arm_id, spec, argv) for row, spec, argv in zip(rows, made, ran, strict=True)]


def _tools_lines(text: str) -> list[str]:
    return [one for one in text.splitlines() if one.startswith("  tools:")]


# --- what each trial is given -------------------------------------------------------------------


def test_each_trial_gives_its_harness_what_its_arm_names(tmp_path: Path) -> None:
    cfg, sandbox, run_id = _ran(tmp_path, bare=None, memory=_TOOLS)

    trials = _trials_of(cfg, sandbox, run_id)

    assert sorted(arm for arm, _, _ in trials) == ["bare"] * _OF_AN_ARM + ["memory"] * _OF_AN_ARM
    for arm, spec, argv in trials:
        if arm == "memory":
            assert argv == (
                *_CLAUDE[:3],
                "m",
                "--disallowedTools",
                "WebFetch",
                "--mcp-config",
                "/assay/in/assay-mcp.json",
                "--strict-mcp-config",
                "--settings",
                "/assay/in/assay-settings.json",
                *_STREAM,
            )
            assert set(spec.input_files) == {"prompt.txt", "assay-mcp.json", "assay-settings.json"}
        else:
            assert argv == (*_CLAUDE[:3], "m", *_STREAM)
            assert set(spec.input_files) == {"prompt.txt"}


def test_two_arms_that_differ_in_their_tools_get_the_same_prompt(tmp_path: Path) -> None:
    cfg, sandbox, run_id = _ran(tmp_path, bare=None, memory=_TOOLS)

    trials = _trials_of(cfg, sandbox, run_id)
    by_arm: dict[str, set[bytes]] = {arm: set() for arm in ("bare", "memory")}
    for arm, spec, _ in trials:
        by_arm[arm].add(spec.input_files["prompt.txt"])

    # Two tasks, so two prompts; and each is the same text for one arm as for the other.
    assert {len(held) for held in by_arm.values()} == {2}
    assert by_arm["bare"] == by_arm["memory"]
    assert all(
        b"Resolve the following issue" in held for prompt in by_arm.values() for held in prompt
    )


def test_an_arm_s_tools_are_its_own_however_another_arm_of_its_harness_is_tooled(
    tmp_path: Path,
) -> None:
    # One adapter serves both arms of the harness: what one names never reaches the other.
    cfg, sandbox, run_id = _ran(tmp_path, one={"args": ["--one"]}, two={"mcp_servers": [_MEMORY]})

    said = {arm: argv for arm, _, argv in _trials_of(cfg, sandbox, run_id)}

    assert said["one"] == (*_CLAUDE[:3], "m", "--one", *_STREAM)
    assert said["two"] == (
        *_CLAUDE[:3],
        "m",
        "--mcp-config",
        "/assay/in/assay-mcp.json",
        "--strict-mcp-config",
        *_STREAM,
    )


def test_a_trial_with_a_setup_command_gets_its_arm_s_tools_too(tmp_path: Path) -> None:
    cfg, trees = _config(tmp_path, memory=_TOOLS)
    cfg = replace(cfg, setup=(SourceSetup("src1", ("make", "deps")),))
    # Each trial: its setup command's step, then its agent's.
    setup = FakeExecStep(ExecResult(0, False, "", "", False, 1.0))
    agent = FakeExecStep(ExecResult(0, False, "", "", False, 0.1))
    sandbox = FakeSetupBackend(script=[step for _ in range(_OF_AN_ARM) for step in (setup, agent)])

    out = _run(cfg, trees, sandbox)

    assert (out.exit_code, out.completed_trials) == (0, _OF_AN_ARM) and out.run_id is not None
    ran = [cast(Any, what)[0] for name, what in sandbox.calls if name == "exec"]
    assert all("--mcp-config" in argv for argv in ran) and len(ran) == _OF_AN_ARM
    with FileCatalog(cfg.catalog_path()) as cat:
        store = EvalStore(cat)
        kept = store.setup_records(out.run_id)
        recorded = store.get_run(out.run_id)
    assert len(kept) == _OF_AN_ARM and all(one.seconds == 1.0 for one in kept)
    assert recorded is not None and recorded.setup_hash not in (None, "none")


def test_a_run_with_an_arm_its_adapter_cannot_give_its_tools_is_refused_before_any_trial(
    tmp_path: Path,
) -> None:
    plain, trees = _seed_env(tmp_path, n_tasks=2)
    cfg = replace(plain, arms=(replace(plain.arms[0], tools=_arm("a", _TOOLS).tools),))
    sandbox = _sandbox(0)

    out = _run(cfg, trees, sandbox, adapters=_adapter_factory(0))

    assert out == RunOutcome(
        exit_code=1,
        run_id=None,
        status="failed",
        planned_trials=_OF_AN_ARM,
        completed_trials=0,
        arms=("arm-a",),
        backend="docker",
        message=(
            "arm arm-a: the fake adapter has no way to give a harness MCP servers or hooks"
            " (harness fake)"
        ),
    )
    assert sandbox.calls == []
    with FileCatalog(plain.catalog_path()) as cat:
        assert EvalStore(cat).list_runs() == ()


def test_an_arm_that_names_no_tools_is_passed_over_and_the_arms_after_it_are_asked(
    tmp_path: Path,
) -> None:
    # The first arm names nothing; the one after it names a hook its adapter cannot give.
    cfg, trees = _config(tmp_path, quiet=None, lost={"hooks": [_HOOK]})
    cfg = replace(cfg, harnesses=(HarnessSpec(name="cc", adapter="cli", command=_CLAUDE),))

    out = _run(cfg, trees, _sandbox(0))

    assert (out.exit_code, out.message) == (
        1,
        "arm lost: the cli adapter has no way to give a harness hooks: no shape of them is"
        " generic (harness cc)",
    )


def test_the_report_names_each_server_of_an_arm(tmp_path: Path) -> None:
    cfg, _, run_id = _ran(
        tmp_path,
        memory={"mcp_servers": [_MEMORY, {"name": "docs", "url": "https://mcp.example.com"}]},
    )

    text, as_json = _report_of(cfg, run_id)

    assert _tools_lines(text) == ["  tools: mcp_servers=memory,docs  hooks=0  args=0"]
    assert as_json["arms"][0]["tools"] == {"mcp_servers": ["memory", "docs"], "hooks": 0, "args": 0}


class _Noting(HarnessAdapter):
    """An adapter that keeps the tools in each context it is asked to report on."""

    kind: ClassVar[str] = "noting"

    def __init__(self) -> None:
        super().__init__(HarnessSpec(name="noting", adapter="noting"))
        self.reported: list[ToolsSpec] = []

    def refused_tools(self, tools: ToolsSpec = NO_TOOLS_NAMED) -> str | None:
        _ = tools
        return None

    def invocation(self, ctx: TrialContext) -> Invocation:
        _ = ctx
        return Invocation(argv=("/bin/agent",), env={}, stdin=None, files={})

    def report(self, ctx: TrialContext, result: AgentProcessResult) -> AgentReport:
        self.reported.append(ctx.tools)
        return AgentReport(usage=None, events=(), crashed=False)


def test_the_report_is_asked_of_the_context_with_the_arm_s_tools_as_the_invocation_is(
    tmp_path: Path,
) -> None:
    adapter = _Noting()

    # No argument is named: this adapter gives none, and a run would refuse the arm for them.
    servers_and_hooks = {"mcp_servers": [_MEMORY], "hooks": [_HOOK]}
    _ran(tmp_path, adapters=lambda spec: adapter, bare=None, memory=servers_and_hooks)

    # Once for each trial of each arm, and the arm's tools in every one.
    assert len(adapter.reported) == 2 * _OF_AN_ARM
    assert set(adapter.reported) == {ToolsSpec(), _arm("memory", servers_and_hooks).tools}


def test_an_arm_that_names_arguments_alone_has_them_added_to_its_command(tmp_path: Path) -> None:
    cfg, sandbox, run_id = _ran(tmp_path, quiet={"args": ["--quiet", "--effort", "low"]})

    said = {arm: argv for arm, _, argv in _trials_of(cfg, sandbox, run_id)}

    assert said["quiet"] == (*_CLAUDE[:3], "m", "--quiet", "--effort", "low", *_STREAM)


def test_a_run_with_an_arm_naming_arguments_where_no_adapter_gives_them_is_refused(
    tmp_path: Path,
) -> None:
    # Such an adapter would run the command without them, and the run would keep them as
    # given. Refused before any trial, as an arm naming a server its adapter cannot give is.
    plain, trees = _seed_env(tmp_path, n_tasks=2)
    arms = tuple(
        replace(arm, tools=_arm(arm.id, {"args": ["--quiet"]}).tools) for arm in plain.arms
    )
    cfg = replace(plain, arms=arms)
    # Scripted for a run that would go on: nothing of it is asked for.
    sandbox = _sandbox(_OF_AN_ARM * len(arms))

    out = _run(cfg, trees, sandbox, adapters=_adapter_factory(8))

    assert (out.exit_code, out.message) == (
        1,
        f"arm {arms[0].id}: the fake adapter gives a command no extra arguments (harness fake)",
    )
    assert sandbox.calls == []
    with FileCatalog(plain.catalog_path()) as cat:
        assert EvalStore(cat).list_runs() == ()


# --- what the run hands the trial ----------------------------------------------------------------


def test_a_run_keeps_its_trials_directories_where_asked_to_for_a_tooled_arm(tmp_path: Path) -> None:
    cfg, trees = _config(tmp_path, memory=_TOOLS)
    trials = Path(cfg.workdir) / "trials"

    out = _run(cfg, trees, _sandbox(_OF_AN_ARM), keep_workdirs=True)

    assert (out.exit_code, out.completed_trials) == (0, _OF_AN_ARM) and out.run_id is not None
    with FileCatalog(cfg.catalog_path()) as cat:
        rows = EvalStore(cat).trials(out.run_id)
    assert sorted(place.name for place in trials.iterdir()) == sorted(row.trial_id for row in rows)


def test_a_trial_of_a_tooled_arm_is_given_three_attempts_as_any_trial_is(tmp_path: Path) -> None:
    # The agent's sandbox fails every time: three of the agent's sandboxes are made for a
    # trial, and then the trial ends as an infra error.
    lost = FakeExecStep(ExecResult(0, False, "", "", False, 0.1), raise_error=SandboxError("lost"))
    cfg, trees = _config(tmp_path, memory=_TOOLS)
    sandbox = FakeBackend(script=[lost] * (_OF_AN_ARM * 4))

    out = _run(cfg, trees, sandbox)

    assert (out.exit_code, out.status, out.completed_trials) == (2, "finished", _OF_AN_ARM)
    assert [name for name, _ in sandbox.calls].count("create") == _OF_AN_ARM * 3
    assert out.run_id is not None
    with FileCatalog(cfg.catalog_path()) as cat:
        ended = EvalStore(cat).trials(out.run_id)
    assert [(row.outcome, row.error_code) for row in ended] == [
        ("infra_error", "sandbox_infra")
    ] * _OF_AN_ARM


def test_what_a_caller_gives_a_trial_is_what_the_tooled_trial_is_run_with(tmp_path: Path) -> None:
    # The tools' trial hands the trial's own keyword arguments on as they were given: a secret
    # the agent prints is scrubbed from its log, and one attempt makes one sandbox.
    cfg, trees = _config(tmp_path, memory=_TOOLS)
    (adapter,) = [adapter_for(one) for one in cfg.harnesses]
    grader = _graded(1)
    canary = "sk-ant-api03-CanarySecret99887766"
    talking = FakeExecStep(ExecResult(0, False, f"fixed with {canary}\n", "", False, 0.2))
    lost = FakeExecStep(ExecResult(0, False, "", "", False, 0.1), raise_error=SandboxError("lost"))

    with FileCatalog(cfg.catalog_path()) as cat:
        store, row = _setup_trial(cat, arm_id=cfg.arms[0].id)
        (task,) = select_tasks(cat, cfg).tasks[:1]
        said = arm_tools.execute_trial(
            row,
            task,
            cfg.arms[0],
            adapter,
            FakeBackend(script=[talking]),
            trees,
            grader,
            cfg,
            workdir=tmp_path / "work",
            keep_workdirs=False,
            secrets=(canary,),
        )
        sandbox = FakeBackend(script=[lost] * 3)
        failing = arm_tools.execute_trial(
            row,
            task,
            cfg.arms[0],
            adapter,
            sandbox,
            trees,
            grader,
            cfg,
            workdir=tmp_path / "work",
            keep_workdirs=False,
            secrets=(),
            infra_max_attempts=1,
        )

    assert said.agent_log == "fixed with ***\n"
    assert (failing.outcome, failing.error_code) == (Outcome.INFRA_ERROR, "sandbox_infra")
    assert [name for name, _ in sandbox.calls].count("create") == 1


# --- what is recorded ---------------------------------------------------------------------------


def test_each_arm_s_tools_are_recorded_with_the_run_as_the_config_named_them(
    tmp_path: Path,
) -> None:
    cfg, _, run_id = _ran(tmp_path, bare=None, memory=_TOOLS)

    with FileCatalog(cfg.catalog_path()) as cat:
        arms = EvalStore(cat).arm_tools(run_id)

    assert list(arms) == ["bare", "memory"]
    assert arms["bare"] == "none"
    assert json.loads(arms["memory"]) == {
        "args": ["--disallowedTools", "WebFetch"],
        "hooks": [{"command": ["true"], "event": "Stop", "matcher": ""}],
        "mcp_servers": [
            {
                "command": ["node", "{bundle_dir}/memory/index.js"],
                "env": [],
                "headers": [],
                "name": "memory",
                "url": "",
            }
        ],
    }


def test_a_run_whose_arms_name_no_tools_records_none_for_each(tmp_path: Path) -> None:
    plain, trees = _seed_env(tmp_path, n_tasks=1)

    out = _run(plain, trees, _sandbox(4), adapters=_adapter_factory(4))

    assert out.run_id is not None
    with FileCatalog(plain.catalog_path()) as cat:
        assert EvalStore(cat).arm_tools(out.run_id) == {"arm-a": "none", "arm-b": "none"}


def _made(store: EvalStore, run_id: str, **what: Any) -> None:
    store.create_run(
        run_id=run_id,
        config_hash="h",
        config_blob="{}",
        task_set_hash="h",
        prompt_hash="h",
        seed=11,
        sandbox_backend="docker",
        budget_json="{}",
        assay_version="0.1.0",
        **what,
    )


def test_arms_of_a_run_recorded_before_tools_were_read_as_unrecorded(tmp_path: Path) -> None:
    # A catalog of the seventeenth schema, holding a run and an arm, opens and is brought to
    # the latest; nothing is invented for the arm that was recorded before tools were.
    old = tmp_path / "v17"
    old.mkdir()
    conn = sqlite3.connect(old / "catalog.sqlite")
    for _, script in migrations._migrations()[:17]:
        for stmt in script.split(";"):
            if stmt.strip():
                conn.execute(stmt)
    conn.execute("PRAGMA user_version = 17")
    conn.execute(
        "INSERT INTO eval_runs (run_id, created_at, finished_at, status, config_hash, "
        "config_blob, task_set_hash, prompt_hash, seed, sandbox_backend, budget_json, "
        "assay_version, config_hash_no_budget, token_cap_rule, setup_hash) VALUES ('run-old', "
        "'2026-12-10T00:00:00+00:00', NULL, 'running', 'h', 'h', 'h', 'h', 11, 'docker', '{}', "
        "'0.1.0', 'nb', NULL, 'none')"
    )
    conn.execute(
        "INSERT INTO eval_arms (run_id, arm_id, fingerprint, harness, harness_version, "
        "bundle_digest, credential, model, params_json) VALUES ('run-old', 'a', 'f', 'fake', "
        "'1.0', NULL, NULL, 'm', '{}')"
    )
    conn.commit()
    conn.close()

    with FileCatalog(old) as cat:
        with cat.transaction() as opened:
            assert opened.execute("PRAGMA user_version").fetchone()[0] == 18
        store = EvalStore(cat)
        assert store.arm_tools("run-old") == {}

        # A run made after the upgrade records its arms' tools, and a second note replaces
        # the first: an arm's tools are what the run last said of them.
        _made(store, "run-new")
        store.add_arm(EvalArm("run-new", "a", "f", "fake", "1.0", None, None, "m", "{}"))
        store.note_tools("run-new", {"a": "none"})
        assert store.arm_tools("run-new") == {"a": "none"}
        store.note_tools("run-new", {"a": _named(_TOOLS)})
        assert store.arm_tools("run-new") == {"a": _named(_TOOLS)}
        assert store.arm_tools("run-old") == {}


def _named(tools: dict[str, Any]) -> str:
    """What a run records of an arm naming ``tools``: the tools' canonical form."""
    return canonical_json(_arm("a", tools).tools)


def test_nothing_is_kept_of_an_arm_a_run_does_not_have(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _made(store, "one")
        store.add_arm(EvalArm("one", "a", "f", "fake", "1.0", None, None, "m", "{}"))

        with pytest.raises(EvalStoreError) as raised:
            store.note_tools("one", {"a": "none", "ghost": "none"})

        assert str(raised.value) == "run 'one' has no arm 'ghost'"
        assert store.arm_tools("one") == {}
        with pytest.raises(EvalStoreError, match="unknown eval run: 'nope'"):
            store.arm_tools("nope")


def test_nothing_is_kept_for_a_run_that_is_none(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as cat:
        with pytest.raises(EvalStoreError, match="unknown eval run: 'nope'"):
            EvalStore(cat).note_tools("nope", {"a": "none"})


# --- the report ---------------------------------------------------------------------------------


def _report_of(cfg: Any, run_id: str) -> tuple[str, dict[str, Any]]:
    with FileCatalog(cfg.catalog_path()) as cat:
        report = build_report(EvalStore(cat), run_id)
    return report_text(report), json.loads(report_json(report))


def test_the_report_says_what_each_arm_named(tmp_path: Path) -> None:
    cfg, _, run_id = _ran(tmp_path, bare=None, memory=_TOOLS)

    text, as_json = _report_of(cfg, run_id)

    assert _tools_lines(text) == ["  tools: none", _TOOLS_LINE]
    assert [one["tools"] for one in as_json["arms"]] == [
        "none",
        {"mcp_servers": ["memory"], "hooks": 1, "args": 2},
    ]


def test_the_report_says_each_part_of_the_tools_by_its_own_count(tmp_path: Path) -> None:
    cfg, _, run_id = _ran(
        tmp_path,
        bare=None,
        hooks={"hooks": [_HOOK, {"event": "Stop", "command": ["true"], "matcher": "Edit"}]},
    )

    text, as_json = _report_of(cfg, run_id)

    assert _tools_lines(text) == ["  tools: none", "  tools: mcp_servers=none  hooks=2  args=0"]
    assert [one["tools"] for one in as_json["arms"]] == [
        "none",
        {"mcp_servers": [], "hooks": 2, "args": 0},
    ]


def test_the_report_says_of_an_arm_recorded_before_tools_were_that_none_is_recorded(
    tmp_path: Path,
) -> None:
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _made(store, "old", status="finished")
        store.add_arm(EvalArm("old", "a", "f", "fake", "1.0", None, None, "m", "{}"))
        (trial,) = store.plan_trials("old", [("a", "t1", 0)])
        store.finish_trial(trial.trial_id, "passed", agent_wall_seconds=1.0)
        report = build_report(store, "old")
        text = report_text(report)
        as_json = json.loads(report_json(report))

    assert _tools_lines(text) == ["  tools: not recorded"]
    assert as_json["arms"][0]["tools"] is None
