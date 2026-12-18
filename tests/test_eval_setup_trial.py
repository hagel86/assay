"""A trial whose task's source has a setup command. On each fresh copy of the base tree, before
any sandbox of the agent's is made, the command runs there offline; the agent's sandbox is made
of the tree as the command left it; and what the command changed is left out of the tree taken
back and put back as the base holds it, so that the patch is the agent's alone. The time the
command took is kept with the trial, apart from the agent's. A command that fails, is cut off
or cannot run ends the trial as an infra error and the agent never runs. Where the source has
no command, the trial is as it always was."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from test_eval_trial import _make_repo_and_task, _pass_log, _setup_trial, _step_ok

from assay.catalog.store import FileCatalog
from assay.eval import setup
from assay.eval.adapters.base import AgentReport, Invocation, Usage
from assay.eval.config import parse_eval_config
from assay.eval.grader import Grader
from assay.eval.sandbox.base import (
    BackendUnsupported,
    ExecResult,
    SandboxError,
    SandboxHandle,
)
from assay.eval.store import EvalStore, EvalTrial, SetupRecord
from assay.eval.tasks import EvalTask
from assay.eval.trees import TreeBuildError, TreeCache
from assay.eval.trial import TrialOutcome, render_prompt
from assay.eval.types import EvalConfig, ReplaySpec, prompt_hash
from assay.testing.fake_adapter import FakeAdapter, FakeAdapterStep
from assay.testing.fake_sandbox import FakeBackend, FakeExecStep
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
    """What one trial left: its outcome, the sandbox, the adapter, the task, the config, where
    its work directory is, and what was kept of it."""

    outcome: TrialOutcome
    sandbox: FakeSetupBackend
    adapter: FakeAdapter
    task: EvalTask
    config: EvalConfig
    work: Path
    patch: str | None
    log: str
    # The kinds of artifact kept for the trial, and what the run's store keeps of its setup.
    artifacts: tuple[str, ...]
    records: tuple[SetupRecord, ...]


@contextmanager
def _trial(
    tmp_path: Path, command: Sequence[str] | None = _INSTALL
) -> Iterator[tuple[TreeCache, EvalTask, EvalConfig, EvalStore, FileCatalog, EvalTrial]]:
    """A trial of the first arm over the task, ready to be run: the trees, the task, the
    config, the store, its open catalog and the trial's row. The base tree holds a lock
    file."""
    trees, task = _make_repo_and_task(tmp_path)
    (trees.base_tree(task) / "lock.json").write_text(_LOCKED, encoding="utf-8")
    cfg = _config(tmp_path, command)
    with FileCatalog(tmp_path / "cat") as cat:
        store, trial = _setup_trial(cat)
        yield trees, task, cfg, store, cat, trial


def _kept_of(cat: FileCatalog, outcome: TrialOutcome) -> _Kept:
    """What the catalog holds for the trial: its patch, its agent log and the kinds of its
    artifacts. None and "" where there is none."""
    row = outcome.trial
    patch = cat.get_blob(row.patch_ref).decode("utf-8") if row.patch_ref is not None else None
    log = cat.get_blob(row.agent_log_ref).decode("utf-8") if row.agent_log_ref is not None else ""
    return _Kept(patch, log, tuple(one.kind for one in EvalStore(cat).artifacts(row.trial_id)))


@dataclass(frozen=True)
class _Kept:
    patch: str | None
    log: str
    artifacts: tuple[str, ...]


def _run(
    tmp_path: Path,
    *,
    command: Sequence[str] | None = _INSTALL,
    steps: Sequence[FakeExecStep],
    secrets: Sequence[str] = (),
    keep: bool = False,
    sandbox: FakeSetupBackend | None = None,
    adapter: FakeAdapter | None = None,
    replay: ReplaySpec | None = None,
    defaults: bool = False,
    attempts: int | None = None,
) -> _Ran:
    """One trial of the first arm over the task, under the sandbox whose script is ``steps``
    where no ``sandbox`` is given: the setup command's step first where a command is named,
    then the agent's. Its result is recorded under the ``replay`` policy. With ``defaults``,
    ``execute_trial`` is asked with neither ``keep_workdirs`` nor ``secrets``, as a caller who
    leaves both to it does. ``attempts`` is the count of attempts the trial is given, where one
    is given.
    """
    with _trial(tmp_path, command) as (trees, task, cfg, store, cat, trial):
        sandbox = sandbox if sandbox is not None else FakeSetupBackend(script=list(steps))
        adapter = adapter if adapter is not None else FakeAdapter(script=[_step_ok()])
        what: dict[str, Any] = {} if defaults else {"keep_workdirs": keep, "secrets": secrets}
        if attempts is not None:
            what["infra_max_attempts"] = attempts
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
            **what,
        )
        outcome = setup.record_trial(store, cat, execution, replay=replay)
        kept = _kept_of(cat, outcome)
        records = store.setup_records("run-1")
    return _Ran(
        outcome,
        sandbox,
        adapter,
        task,
        cfg,
        tmp_path / "work",
        kept.patch,
        kept.log,
        kept.artifacts,
        records,
    )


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
    # The command changed the tree before it failed. Nothing of that is held out of a patch,
    # for the trial ended before any was made.
    failing = FakeExecStep(ExecResult(1, False, "", "no such package\n", False, 3.0), _installs)

    ran = _run(tmp_path, steps=[failing, _agent()])

    assert ran.records == (SetupRecord(ran.outcome.trial.trial_id, 3.0, ()),)


def test_the_time_of_a_command_that_could_not_run_is_kept_as_none(tmp_path: Path) -> None:
    lost = FakeExecStep(ExecResult(0, False, "", "", False, 0.0), raise_error=SandboxError("gone"))

    ran = _run(tmp_path, steps=[lost, _agent()])

    assert ran.records == (SetupRecord(ran.outcome.trial.trial_id, None, ()),)


def test_where_the_source_names_no_command_nothing_is_kept_of_a_setup(tmp_path: Path) -> None:
    ran = _run(tmp_path, command=None, steps=[_agent()])

    assert ran.records == ()


# --- what the stand-ins keep of the backend, the trees and the recording --------------------


class _Noting(FakeSetupBackend):
    """The fake backend, keeping what each copy out of a sandbox was asked to leave out."""

    def __init__(self, script: Sequence[FakeExecStep]) -> None:
        super().__init__(script=list(script))
        self.left_out: list[tuple[str, ...]] = []

    def copy_out(self, handle: SandboxHandle, dest: Path, *, exclude: Sequence[str] = ()) -> None:
        self.left_out.append(tuple(exclude))
        super().copy_out(handle, dest, exclude=exclude)


def test_the_sandbox_is_asked_to_leave_what_the_command_changed_out_of_the_copy(
    tmp_path: Path,
) -> None:
    # Not taken back over the sandbox's boundary at all, where the backend can leave it out.
    sandbox = _Noting([_ran(), _agent()])

    _run(tmp_path, steps=(), sandbox=sandbox)

    assert sandbox.left_out == [("deps", "lock.json", "pyproject.toml")]


def test_where_the_command_changed_nothing_nothing_is_asked_to_be_left_out(tmp_path: Path) -> None:
    nothing = FakeExecStep(ExecResult(0, False, "", "", False, 0.1))
    sandbox = _Noting([nothing, _agent()])

    _run(tmp_path, steps=(), sandbox=sandbox)

    assert sandbox.left_out == [()]


def test_the_agent_s_command_is_run_through_the_stand_in_as_it_always_is(tmp_path: Path) -> None:
    step = FakeAdapterStep(
        invocation=Invocation(
            argv=("/bin/fake",), env={"K": "v"}, stdin="p", files={"prompt.txt": b"p"}
        ),
        report=AgentReport(usage=Usage(100, 50), events=(), crashed=False),
    )

    ran = _run(tmp_path, steps=[_ran(), _agent()], adapter=FakeAdapter(script=[step]))

    (executed,) = [what for name, what in ran.sandbox.calls if name == "exec"]
    assert executed == (("/bin/fake",), "p", timedelta(hours=1), _TWENTY_MIB)
    assert ran.sandbox.exec_envs[-1] == {"K": "v"}
    assert ran.outcome.outcome is Outcome.PASSED


def test_each_fresh_copy_of_the_tree_has_the_command_run_again_and_three_copies_are_tried_at_most(
    tmp_path: Path,
) -> None:
    # The agent's sandbox fails after each copy: the trial's own attempts, three where a
    # caller leaves the count to it, each on a fresh copy with the command run on it.
    lost = FakeExecStep(ExecResult(0, False, "", "", False, 0.1), raise_error=SandboxError("lost"))

    ran = _run(tmp_path, steps=[_ran(), lost] * 3, defaults=True)

    # Each on a copy of its own, numbered from the first.
    assert [
        one.name.split("-setup-")[-1] for one in ran.sandbox.specs if "-setup-" in one.name
    ] == ["0", "1", "2"]
    assert len(ran.sandbox.specs) == 6
    assert (ran.outcome.outcome, ran.outcome.error_code) == (
        Outcome.INFRA_ERROR,
        "sandbox_infra",
    )
    # What is kept is the last copy's.
    assert ran.records == (
        SetupRecord(ran.outcome.trial.trial_id, 1.5, ("deps", "lock.json", "pyproject.toml")),
    )


def test_the_count_of_attempts_a_caller_gives_is_the_one_the_trial_is_given(tmp_path: Path) -> None:
    lost = FakeExecStep(ExecResult(0, False, "", "", False, 0.1), raise_error=SandboxError("lost"))

    ran = _run(tmp_path, steps=[_ran(), lost] * 3, attempts=1)

    assert (ran.outcome.outcome, ran.outcome.error_code) == (
        Outcome.INFRA_ERROR,
        "sandbox_infra",
    )
    # One copy, and one sandbox of the agent's over it.
    assert len(ran.sandbox.specs) == 2
    assert ran.sandbox.specs[0].name.endswith("-setup-0")


def test_what_the_agent_prints_is_scrubbed_with_the_secrets_the_trial_is_given(
    tmp_path: Path,
) -> None:
    # The secrets reach the trial's own run through the stand-in, as they always did.
    canary = "sk-ant-api03-CanarySecret99887766"
    talking = FakeExecStep(ExecResult(0, False, f"fixed with {canary}\n", "", False, 0.2), _fixes)

    ran = _run(tmp_path, steps=[_ran(), talking], secrets=(canary,))

    assert ran.outcome.outcome is Outcome.PASSED
    assert canary not in ran.log and "fixed with ***" in ran.log


def test_where_a_caller_leaves_the_work_directories_to_the_trial_they_are_taken_away(
    tmp_path: Path,
) -> None:
    ran = _run(tmp_path, steps=[_ran(), _agent()], defaults=True)

    assert ran.outcome.outcome is Outcome.PASSED
    assert not (ran.work / "trials" / ran.outcome.trial.trial_id).exists()


def test_a_backend_that_cannot_run_the_command_refuses_the_trial(tmp_path: Path) -> None:
    with _trial(tmp_path) as (trees, task, cfg, store, cat, trial):
        with pytest.raises(BackendUnsupported) as raised:
            setup.execute_trial(
                trial,
                task,
                cfg.arms[0],
                FakeAdapter(script=[_step_ok()]),
                FakeBackend(),
                trees,
                Grader(FakeTestRunner([(0, _pass_log())])),
                cfg,
                workdir=tmp_path / "work",
            )

    assert str(raised.value) == "the fake backend cannot run a setup command"


class _NoTree:
    """The trial's trees, whose base tree cannot be built."""

    def base_tree(self, task: EvalTask) -> Path:
        raise TreeBuildError(f"no such commit for {task.task_id}")

    def copy_for_trial(self, task: EvalTask, dest: Path) -> Path:
        raise AssertionError("no copy is made of a tree that cannot be built")


def test_where_the_base_tree_cannot_be_built_the_command_is_kept_as_one_that_did_not_run(
    tmp_path: Path,
) -> None:
    with _trial(tmp_path) as (trees, task, cfg, store, cat, trial):
        sandbox = FakeSetupBackend(script=[_ran(), _agent()])
        execution = setup.execute_trial(
            trial,
            task,
            cfg.arms[0],
            FakeAdapter(script=[_step_ok()]),
            sandbox,
            cast(TreeCache, _NoTree()),
            Grader(FakeTestRunner([(0, _pass_log())])),
            cfg,
            workdir=tmp_path / "work",
        )
        outcome = setup.record_trial(store, cat, execution)
        records = store.setup_records("run-1")

    assert (outcome.outcome, outcome.error_code) == (Outcome.INFRA_ERROR, "tree_build_failed")
    assert sandbox.calls == []
    # Nothing ran, and that is what is kept: not a record of some earlier run of the trial.
    assert records == (SetupRecord(trial.trial_id, None, ()),)


def test_the_replay_policy_given_is_the_one_the_trial_is_recorded_under(tmp_path: Path) -> None:
    none = _run(tmp_path, steps=[_ran(), _agent()], replay=ReplaySpec(store="none"))
    every = _run(tmp_path / "two", steps=[_ran(), _agent()])

    assert none.artifacts == ()
    assert every.artifacts == ("agent_stderr", "agent_stdout")
