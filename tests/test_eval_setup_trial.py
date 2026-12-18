"""A trial whose task's source has a setup command. On each fresh copy of the base tree, before
any sandbox of the agent's is made, the command runs there offline; the agent's sandbox is made
of the tree as the command left it; and what the command changed is left out of the tree taken
back and put back as the base holds it, so that the patch is the agent's alone. The time the
command took is kept with the trial, apart from the agent's. A command that fails, is cut off
or cannot run ends the trial as an infra error and the agent never runs. Where the source has
no command, the trial is as it always was."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

from test_eval_trial import _make_repo_and_task, _pass_log, _setup_trial, _step_ok

from assay.catalog.store import FileCatalog
from assay.eval import setup
from assay.eval.config import parse_eval_config
from assay.eval.grader import Grader
from assay.eval.sandbox.base import ExecResult, SandboxError
from assay.eval.store import SetupRecord
from assay.eval.tasks import EvalTask
from assay.eval.trial import TrialOutcome, render_prompt
from assay.eval.types import EvalConfig, prompt_hash
from assay.testing.fake_adapter import FakeAdapter
from assay.testing.fake_sandbox import FakeExecStep
from assay.testing.fake_setup import FakeSetupBackend
from assay.testing.fake_testrunner import FakeTestRunner
from assay.types import Outcome

_INSTALL = ("make", "deps")
# The time a setup command is given where its source names none, and the most it may say.
_TEN_MINUTES = timedelta(minutes=10)
_TWENTY_MIB = 20 * 1024 * 1024
# The end of what the command said that a failed trial keeps.
_TAIL = 4_000
# A file the base commit holds, which the setup command writes over.
_LOCKED = '{"locked": false}\n'
_BASE_TEST_FILE = "def test_p2p():\n    assert True\n"


def _config(tmp_path: Path, command: Sequence[str] | None = _INSTALL) -> EvalConfig:
    """A config over one fake harness, with a setup command for the task's source or none."""
    doc: dict[str, Any] = {
        "schema_version": 1,
        "catalog": f"file://{tmp_path / 'cat'}",
        "workdir": str(tmp_path / "work"),
        "budget": {"max_trials": 20, "max_wall_hours": 1},
        "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/agent"]}},
        "arms": [{"id": "arm-a", "harness": "fake", "model": "m1"}],
    }
    if command is not None:
        doc["setup"] = {"sources": {"src1": {"command": list(command)}}}
    return parse_eval_config(doc)


def _installs(work: Path) -> None:
    """What a package manager does to a work tree: a dependency tree of its own, larger than
    any patch, with a link and a nested repository in it; a file under a protected glob; and
    the tracked lock file written over."""
    (work / "deps" / "pkg").mkdir(parents=True, exist_ok=True)
    (work / "deps" / "pkg" / "index.js").write_text("module\n" * 400_000, encoding="utf-8")
    (work / "deps" / "pkg" / ".git").mkdir()
    (work / "deps" / "run.js").symlink_to("pkg/index.js")
    (work / "pyproject.toml").write_text("[tool.x]\n", encoding="utf-8")
    (work / "lock.json").write_text('{"locked": true}\n', encoding="utf-8")


def _ran(seconds: float = 1.5, said: str = "installed\n") -> FakeExecStep:
    """A setup command that ends well and installs."""
    return FakeExecStep(ExecResult(0, False, said, "", False, seconds), _installs)


def _fixes(work: Path) -> None:
    """What the agent does: the fix, in the file the task is about."""
    (work / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")


def _agent(seconds: float = 0.2, sees: dict[str, Any] | None = None) -> FakeExecStep:
    """An agent's command that ends well and fixes the task; where ``sees`` is given, it notes
    in it what its work tree holds and what the task's test file says before it works."""

    def look_and_fix(work: Path) -> None:
        if sees is not None:
            sees["names"] = sorted(one.name for one in work.iterdir())
            sees["test_file"] = (work / "tests" / "test_app.py").read_text(encoding="utf-8")
        _fixes(work)

    return FakeExecStep(ExecResult(0, False, "done\n", "", False, seconds), look_and_fix)


@dataclass
class _Ran:
    """What one trial left: its outcome, the sandbox, the adapter, the store, the task, the
    config, where its work directory is, and what was kept of it."""

    outcome: TrialOutcome
    sandbox: FakeSetupBackend
    adapter: FakeAdapter
    task: EvalTask
    config: EvalConfig
    work: Path
    patch: str | None
    log: str
    # What the run's store keeps of the trial's setup.
    records: tuple[SetupRecord, ...]


def _run(
    tmp_path: Path,
    *,
    command: Sequence[str] | None = _INSTALL,
    steps: Sequence[FakeExecStep],
    secrets: Sequence[str] = (),
    keep: bool = False,
) -> _Ran:
    """One trial of the first arm over the task, under the sandbox whose script is ``steps``:
    the setup command's step first where a command is named, then the agent's. The base tree
    holds a lock file. The trial's result is recorded, and its patch and agent log read back."""
    trees, task = _make_repo_and_task(tmp_path)
    (trees.base_tree(task) / "lock.json").write_text(_LOCKED, encoding="utf-8")
    cfg = _config(tmp_path, command)
    with FileCatalog(tmp_path / "cat") as cat:
        store, trial = _setup_trial(cat)
        sandbox = FakeSetupBackend(script=list(steps))
        adapter = FakeAdapter(script=[_step_ok()])
        execution = setup.execute_trial(
            trial,
            task,
            cfg.arms[0],
            adapter,
            sandbox,
            trees,
            Grader(FakeTestRunner([(0, _pass_log())])),
            cfg,
            workdir=tmp_path / "work",
            keep_workdirs=keep,
            secrets=secrets,
        )
        outcome = setup.record_trial(store, cat, execution, replay=cfg.replay)
        kept = outcome.trial
        patch = cat.get_blob(kept.patch_ref).decode("utf-8") if kept.patch_ref is not None else None
        log = (
            cat.get_blob(kept.agent_log_ref).decode("utf-8")
            if kept.agent_log_ref is not None
            else ""
        )
        records = store.setup_records("run-1")
    return _Ran(outcome, sandbox, adapter, task, cfg, tmp_path / "work", patch, log, records)


def _asked(sandbox: FakeSetupBackend) -> list[str]:
    """What the sandbox was asked for, in order."""
    return [name for name, _ in sandbox.calls]


_WITH_SETUP = ["create", "setup", "destroy", "create", "exec", "copy_out", "destroy"]
_AS_ALWAYS = ["create", "exec", "copy_out", "destroy"]


# --- the command, then the agent ----------------------------------------------------------------


def test_the_command_runs_on_a_fresh_copy_of_the_tree_before_the_agent_s_sandbox_is_made(
    tmp_path: Path,
) -> None:
    ran = _run(tmp_path, steps=[_ran(), _agent()])

    bare, agent = ran.sandbox.specs[:2]
    assert _asked(ran.sandbox) == _WITH_SETUP
    # The sandbox the command runs in: the task's image, the trial's limits and the tree just
    # copied, and nothing else — no egress, no credential, no prompt, no bundle.
    assert (bare.image, bare.work_tree.parent.name, bare.work_tree.name) == (
        ran.task.image,
        "attempt-0",
        "work",
    )
    assert (bare.egress, bare.credentials, bare.input_files, bare.bundle, bare.env) == (
        (),
        (),
        {},
        None,
        {},
    )
    assert bare.limits == agent.limits
    assert bare.name.endswith("-setup-0") and agent.name.endswith("-0")
    assert agent.work_tree == bare.work_tree
    # The prompt is the agent's: the sandbox made for the command was given no input file.
    assert agent.input_files == {"prompt.txt": b"p"}
    # The command as it was named, with the time its source gives it and the trial's cap for
    # what it may say, on no network.
    (said,) = [what for name, what in ran.sandbox.calls if name == "setup"]
    assert said == (_INSTALL, "none", _TEN_MINUTES, _TWENTY_MIB)


def test_where_the_source_names_no_command_the_trial_is_run_as_it_always_was(
    tmp_path: Path,
) -> None:
    ran = _run(tmp_path, command=None, steps=[_agent()])

    assert _asked(ran.sandbox) == _AS_ALWAYS
    (agent,) = ran.sandbox.specs
    assert agent.name.endswith("-0") and agent.input_files
    assert (ran.outcome.outcome, ran.outcome.score) == (Outcome.PASSED, 1)
    assert ran.patch is not None and "+    return a + b" in ran.patch


def test_the_agent_is_asked_for_the_same_prompt_with_a_setup_command_as_without(
    tmp_path: Path,
) -> None:
    # Nothing of the setup goes into the prompt: the same text reaches the adapter's
    # invocation, and the prompt hash is the same.
    with_setup = _run(tmp_path, steps=[_ran(), _agent()])
    without = _run(tmp_path / "two", command=None, steps=[_agent()])

    asked = [ctx.prompt for name, ctx in with_setup.adapter.calls if name == "invocation"]
    again = [ctx.prompt for name, ctx in without.adapter.calls if name == "invocation"]
    assert len(asked) == len(again) == 2
    assert asked == again == [render_prompt(with_setup.config.prompt, with_setup.task)] * 2
    assert prompt_hash(with_setup.config.prompt) == prompt_hash(without.config.prompt)


def test_the_agent_s_sandbox_is_made_of_the_tree_as_the_command_left_it(tmp_path: Path) -> None:
    sees: dict[str, Any] = {}

    _run(tmp_path, steps=[_ran(), _agent(sees=sees)])

    assert {"app.py", "deps", "lock.json", "pyproject.toml"} <= set(sees["names"])


def test_no_test_of_the_hidden_patch_is_in_the_tree_when_the_command_runs_or_the_agent_starts(
    tmp_path: Path,
) -> None:
    seen: list[str] = []

    def look(work: Path) -> None:
        seen.append((work / "tests" / "test_app.py").read_text(encoding="utf-8"))

    command = FakeExecStep(ExecResult(0, False, "", "", False, 0.1), look)
    sees: dict[str, Any] = {}

    _run(tmp_path, steps=[command, _agent(sees=sees)])

    assert seen == [_BASE_TEST_FILE]
    assert sees["test_file"] == _BASE_TEST_FILE


# --- the patch ----------------------------------------------------------------------------------


def test_what_the_command_made_is_in_no_patch_and_the_agent_s_work_is_all_that_is_graded(
    tmp_path: Path,
) -> None:
    ran = _run(tmp_path, steps=[_ran(), _agent()])

    assert (ran.outcome.outcome, ran.outcome.score) == (Outcome.PASSED, 1)
    assert ran.patch is not None
    assert "+    return a + b" in ran.patch and "-    return a - b" in ran.patch
    # Neither the dependency tree, with the link and the nested repository in it, nor the
    # file under a protected glob, nor the tracked file the command wrote over.
    for name in ("deps", "pyproject.toml", "lock.json"):
        assert name not in ran.patch
    assert {"tests_modified", "protected_dropped"}.isdisjoint(ran.outcome.trial.flags)


def test_the_tree_taken_back_leaves_what_the_command_changed_out_and_the_base_is_put_back(
    tmp_path: Path,
) -> None:
    ran = _run(tmp_path, steps=[_ran(), _agent()], keep=True)
    attempt = ran.work / "trials" / ran.outcome.trial.trial_id / "attempt-0"

    # The agent's sandbox was made of the tree as the command left it.
    assert (attempt / "work" / "deps" / "pkg" / "index.js").is_file()
    assert (attempt / "work" / "lock.json").read_text(encoding="utf-8") == '{"locked": true}\n'
    # The copy taken back is without the tree and the protected file, and the lock file in
    # it is the base's; the agent's fix is in it.
    out = attempt / "out"
    assert not (out / "deps").exists() and not (out / "pyproject.toml").exists()
    assert (out / "lock.json").read_text(encoding="utf-8") == _LOCKED
    assert (out / "app.py").read_text(encoding="utf-8") == ("def add(a, b):\n    return a + b\n")


def test_a_command_that_changed_nothing_leaves_the_copy_whole(tmp_path: Path) -> None:
    nothing = FakeExecStep(ExecResult(0, False, "", "", False, 0.1))
    ran = _run(tmp_path, steps=[nothing, _agent()], keep=True)

    out = ran.work / "trials" / ran.outcome.trial.trial_id / "attempt-0" / "out"
    assert (ran.outcome.outcome, ran.outcome.score) == (Outcome.PASSED, 1)
    assert sorted(one.name for one in out.iterdir()) == ["app.py", "lock.json", "tests"]


# --- a command that does not end well -----------------------------------------------------------


def test_a_command_that_fails_ends_the_trial_as_an_infra_error_and_the_agent_never_runs(
    tmp_path: Path,
) -> None:
    failing = FakeExecStep(ExecResult(1, False, "installing\n", "no such package\n", False, 3.25))

    ran = _run(tmp_path, steps=[failing, _agent()])

    assert (ran.outcome.outcome, ran.outcome.error_code) == (Outcome.INFRA_ERROR, "setup_failed")
    assert (ran.outcome.trial.status, ran.outcome.trial.agent_wall_seconds) == ("done", None)
    assert ran.log == "assay: the setup command exited 1 after 3.25s\ninstalling\nno such package\n"
    assert _asked(ran.sandbox) == ["create", "setup", "destroy"]
    assert ran.adapter.calls == []
    assert (ran.patch, ran.outcome.trial.grade_log_ref) == (None, None)
    assert not (ran.work / "trials" / ran.outcome.trial.trial_id).exists()


def test_a_command_that_is_cut_off_ends_the_trial_the_same_way(tmp_path: Path) -> None:
    cut = FakeExecStep(ExecResult(None, True, "", "", True, 600.0))

    ran = _run(tmp_path, steps=[cut, _agent()])

    assert (ran.outcome.outcome, ran.outcome.error_code) == (Outcome.INFRA_ERROR, "setup_failed")
    assert ran.log == ("assay: the setup command was cut off at 0:10:00 after 600.00s\n")
    assert _asked(ran.sandbox) == ["create", "setup", "destroy"]
    assert ran.adapter.calls == []


def test_a_command_that_cannot_run_ends_the_trial_the_same_way_naming_what_the_sandbox_said(
    tmp_path: Path,
) -> None:
    # Nothing could be made of the sandbox, or the tree could not be read: the backend's
    # refusal, in its words.
    lost = FakeExecStep(
        ExecResult(0, False, "", "", False, 0.0), raise_error=SandboxError("no such image")
    )

    ran = _run(tmp_path, steps=[lost, _agent()])

    assert (ran.outcome.outcome, ran.outcome.error_code) == (Outcome.INFRA_ERROR, "setup_failed")
    assert ran.log == "assay: the setup command could not run: no such image\n"
    assert ran.adapter.calls == []


def test_what_the_command_said_is_scrubbed_as_every_log_is(tmp_path: Path) -> None:
    canary = "sk-ant-api03-CanarySecret99887766"
    failing = FakeExecStep(ExecResult(1, False, f"token {canary}\n", "", False, 0.5))

    ran = _run(tmp_path, steps=[failing, _agent()], secrets=(canary,))

    assert canary not in ran.log
    assert ran.log == "assay: the setup command exited 1 after 0.50s\ntoken ***\n"


def test_the_end_of_what_the_command_said_is_kept_not_all_of_it(tmp_path: Path) -> None:
    said = "".join(f"line {number:06d}\n" for number in range(1000))
    failing = FakeExecStep(ExecResult(1, False, said, "", False, 0.5))

    ran = _run(tmp_path, steps=[failing, _agent()])

    (first, kept) = ran.log.split("\n", 1)
    assert first == "assay: the setup command exited 1 after 0.50s"
    assert len(kept) == _TAIL
    assert kept.endswith("line 000999\n") and "line 000000\n" not in kept


# --- what is kept of the command ----------------------------------------------------------------


def test_the_time_the_command_took_is_kept_with_the_trial_apart_from_the_agent_s(
    tmp_path: Path,
) -> None:
    ran = _run(tmp_path, steps=[_ran(seconds=1.5), _agent(seconds=0.2)])

    assert ran.records == (
        SetupRecord(ran.outcome.trial.trial_id, 1.5, ("deps", "lock.json", "pyproject.toml")),
    )
    assert ran.outcome.trial.agent_wall_seconds == 0.2
    assert (ran.outcome.trial.input_tokens, ran.outcome.trial.output_tokens) == (100, 50)


def test_the_time_of_a_command_that_did_not_end_well_is_kept_with_nothing_held(
    tmp_path: Path,
) -> None:
    failing = FakeExecStep(ExecResult(1, False, "", "", False, 3.0))

    ran = _run(tmp_path, steps=[failing, _agent()])

    assert ran.records == (SetupRecord(ran.outcome.trial.trial_id, 3.0, ()),)


def test_the_time_of_a_command_that_could_not_run_is_kept_as_none(tmp_path: Path) -> None:
    lost = FakeExecStep(ExecResult(0, False, "", "", False, 0.0), raise_error=SandboxError("gone"))

    ran = _run(tmp_path, steps=[lost, _agent()])

    assert ran.records == (SetupRecord(ran.outcome.trial.trial_id, None, ()),)


def test_where_the_source_names_no_command_nothing_is_kept_of_a_setup(tmp_path: Path) -> None:
    ran = _run(tmp_path, command=None, steps=[_agent()])

    assert ran.records == ()
