"""What a trial hands its seams, and what it keeps of them: the context the adapter is asked
with, the spec the sandbox is made under, the timeout the exec is given, what is scrubbed into
the agent log and kept of the streams, the flags a trial pins on itself, the counts a grader
returns and where it is asked to work, the size a generated tree may reach, and what stands in
for a patch that was cut off, crashed or never came. Nothing here spends a token, starts a
container or uses the network."""

from __future__ import annotations

import os
import stat
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from test_eval_trial import _config, _make_repo_and_task, _pass_log, _setup_trial

from assay.catalog.store import FileCatalog
from assay.docker import DOCKER_EXIT
from assay.eval.adapters.base import AgentProcessResult, AgentReport, Invocation, ReplayEvent, Usage
from assay.eval.grader import Grader
from assay.eval.sandbox.base import ExecResult, SandboxError, UsageMeter
from assay.eval.setup import execute_trial as setup_execute_trial
from assay.eval.trees import SourceTarget, TreeBuildError, TreeCache
from assay.eval.trial import execute_trial
from assay.eval.types import PatchSpec, SourceSetup
from assay.testing.fake_adapter import FakeAdapter, FakeAdapterStep
from assay.testing.fake_sandbox import FakeBackend, FakeExecStep
from assay.testing.fake_setup import FakeSetupBackend
from assay.testing.fake_testrunner import FakeTestRunner
from assay.types import EventKind, Outcome


class _RecordingGrader(Grader):
    """The grader as a seam: it keeps where it was asked to work and answers a pass."""

    def __init__(self) -> None:
        super().__init__(FakeTestRunner([(0, _pass_log())]))
        self.workdirs: list[Path] = []
        self.secrets: list[tuple[str, ...]] = []

    def grade(
        self,
        task: Any,
        base_tree: Path,
        patch: str,
        *,
        workdir: Path,
        secrets: Any = (),
    ) -> Any:
        self.workdirs.append(workdir)
        self.secrets.append(tuple(secrets))
        return SimpleNamespace(
            outcome=Outcome.PASSED,
            error_code=None,
            f2p_passed=1,
            f2p_total=1,
            p2p_passed=1,
            p2p_total=1,
            exit_code=0,
            log="grade log\n",
            flags=(),
        )


def _said(
    *,
    exit_code: int | None = 0,
    timed_out: bool = False,
    stdout: str = "",
    stderr: str = "",
    truncated: bool = False,
    wall_seconds: float = 0.2,
    usage: UsageMeter | None = None,
    provider_signal: str | None = None,
    mutate: Any = None,
    raise_error: BaseException | None = None,
    script_length: int = 1,
) -> FakeBackend:
    step = FakeExecStep(
        ExecResult(
            exit_code,
            timed_out,
            stdout,
            stderr,
            truncated,
            wall_seconds,
            usage=usage,
            provider_signal=provider_signal,
        ),
        mutate=mutate,
        raise_error=raise_error,
    )
    return FakeBackend(script=[step] * script_length)


def _step(*, events: tuple[ReplayEvent, ...] = (), crashed: bool = False) -> FakeAdapterStep:
    return FakeAdapterStep(
        invocation=Invocation(argv=(), env={}, stdin=None, files={"prompt.txt": b"p"}),
        report=AgentReport(usage=None, events=events, crashed=crashed),
    )


def _trial_of(tmp_path: Path) -> tuple[Any, Any, Any, Path, Any]:
    trees, task = _make_repo_and_task(tmp_path)
    cfg = _config(tmp_path)
    with FileCatalog(tmp_path / "cat") as cat:
        _store, trial = _setup_trial(cat)
        return trees, task, cfg, Path(cfg.workdir), trial


def _run(
    tmp_path: Path,
    trees: Any,
    task: Any,
    cfg: Any,
    work: Path,
    trial: Any,
    sandbox: Any,
    adapter: Any,
    grader: Any,
) -> Any:
    return execute_trial(
        trial,
        task,
        cfg.arms[0],
        adapter,
        sandbox,
        trees,
        grader,
        cfg,
        workdir=work,
        secrets=(),
    )


def test_a_trial_hands_its_seams_what_the_config_and_task_say(tmp_path: Path) -> None:
    trees, task, cfg, work, trial = _trial_of(tmp_path)
    task = replace(task, human_minutes=None)
    seen: list[Any] = []
    sandbox = _said(stdout="the agent said", stderr="the agent errored")
    grader = _RecordingGrader()

    class _Recording(FakeAdapter):
        def __init__(self) -> None:
            super().__init__(script=[_step()])

        def invocation(self, ctx: Any) -> Invocation:
            seen.append(ctx)
            return Invocation(argv=(), env={}, stdin=None, files={"prompt.txt": b"p"})

    said = _run(tmp_path, trees, task, cfg, work, trial, sandbox, _Recording(), grader)

    assert said.outcome is Outcome.PASSED
    # The context is the trial's own, asked of twice: once before the sandbox exists and
    # once with its words.
    assert len(seen) == 2
    for ctx in seen:
        assert ctx.task_id == task.task_id
        assert ctx.arm_id == trial.arm_id
        assert ctx.workdir == "/work"
        assert ctx.vars == {"bundle_dir": "/opt/harness"}
    # The exec is given the default timeout where neither the arm nor the task names one.
    (argv, stdin, timeout, max_output_bytes) = next(
        cast(Any, what) for name, what in sandbox.calls if name == "exec"
    )
    assert timeout == cfg.sandbox.default_timeout == timedelta(minutes=30)
    # The grader is asked to work where the attempt keeps its grading, and its counts land.
    attempt = work / "trials" / trial.trial_id / "attempt-0"
    assert grader.workdirs == [attempt / "grade"]
    assert said.f2p_passed == 1 and said.f2p_total == 1
    assert said.p2p_passed == 1 and said.p2p_total == 1
    # What the harness printed is kept of the streams.
    assert said.agent_log == "the agent said\nthe agent errored"
    assert said.agent_stdout == "the agent said"
    assert said.agent_stderr == "the agent errored"
    assert said.provider_signal is None


def test_a_harness_that_names_a_bundle_makes_a_sandbox_of_it(tmp_path: Path) -> None:
    trees, task, cfg, work, trial = _trial_of(tmp_path)
    cfg = replace(
        cfg,
        harnesses=(replace(cfg.harnesses[0], bundle="/srv/bundle"),),
    )
    sandbox = _said()

    _run(
        tmp_path,
        trees,
        task,
        cfg,
        work,
        trial,
        sandbox,
        FakeAdapter(script=[_step()]),
        _RecordingGrader(),
    )

    assert sandbox.specs[0].bundle == Path("/srv/bundle")


def test_an_empty_command_names_no_binary_of_the_harness(tmp_path: Path) -> None:
    trees, task, cfg, work, trial = _trial_of(tmp_path)
    adapter = FakeAdapter(script=[_step()])
    sandbox = _said()

    said = _run(tmp_path, trees, task, cfg, work, trial, sandbox, adapter, _RecordingGrader())

    assert said.outcome is Outcome.PASSED
    assert sandbox.specs[0].agent_binary == ""


def test_the_report_is_asked_of_what_the_sandbox_said(tmp_path: Path) -> None:
    trees, task, cfg, work, trial = _trial_of(tmp_path)
    asked: list[AgentProcessResult] = []

    class _Reporting(FakeAdapter):
        def __init__(self) -> None:
            super().__init__(script=[_step()])

        def report(self, ctx: Any, result: AgentProcessResult) -> AgentReport:
            asked.append(result)
            return AgentReport(usage=Usage(1, 2), events=(), crashed=False)

    sandbox = _said(stdout="the agent said", stderr="the agent errored", wall_seconds=0.5)

    said = _run(tmp_path, trees, task, cfg, work, trial, sandbox, _Reporting(), _RecordingGrader())

    assert said.outcome is Outcome.PASSED
    (asked_once,) = asked
    assert asked_once.exit_code == 0
    assert asked_once.timed_out is False
    assert asked_once.stdout == "the agent said"
    assert asked_once.stderr == "the agent errored"
    assert asked_once.wall_seconds == 0.5
    # The counts the harness said are the trial's own.
    assert said.input_tokens == 1 and said.output_tokens == 2


def test_the_flags_a_trial_pins_on_itself(tmp_path: Path) -> None:
    trees, task, cfg, work, trial = _trial_of(tmp_path)
    sandbox = _said(stdout="{}", stderr="", truncated=True, usage=UsageMeter(1, 1, False))

    said = _run(
        tmp_path,
        trees,
        task,
        cfg,
        work,
        trial,
        sandbox,
        FakeAdapter(script=[_step()]),
        _RecordingGrader(),
    )

    assert said.outcome is Outcome.PASSED
    assert said.flags == ("log_truncated", "usage_unknown")


def test_the_events_the_adapter_said_are_kept(tmp_path: Path) -> None:
    trees, task, cfg, work, trial = _trial_of(tmp_path)
    events = (ReplayEvent(seq=1, kind=EventKind.ASSISTANT_MESSAGE.value, text="it said"),)
    adapter = FakeAdapter(
        script=[
            FakeAdapterStep(
                invocation=_step().invocation,
                report=AgentReport(usage=None, events=events, crashed=False),
            )
        ]
    )
    sandbox = _said()

    said = _run(tmp_path, trees, task, cfg, work, trial, sandbox, adapter, _RecordingGrader())

    assert [(one.seq, one.kind, one.text) for one in said.events] == [
        (one.seq, one.kind, one.text) for one in events
    ]


def test_what_a_sandbox_error_leaves_in_the_log(tmp_path: Path) -> None:
    trees, task, cfg, work, trial = _trial_of(tmp_path)
    sandbox = _said(raise_error=SandboxError("docker blew up"), script_length=3)

    said = _run(
        tmp_path,
        trees,
        task,
        cfg,
        work,
        trial,
        sandbox,
        FakeAdapter(script=[_step()]),
        _RecordingGrader(),
    )

    assert (said.outcome, said.error_code) == (Outcome.INFRA_ERROR, "sandbox_infra")
    assert said.agent_log == "docker blew up"


def test_a_tree_of_the_cap_s_size_is_graded_and_one_over_it_is_not(tmp_path: Path) -> None:
    cap = 1024 * 1024

    def _tree_size(work_tree: Path) -> int:
        return sum(
            one.stat().st_size
            for one in work_tree.rglob("*")
            if one.is_file() and not one.is_symlink()
        )

    def sized(work_tree: Path, total: int) -> None:
        held = sum(
            one.stat().st_size
            for one in work_tree.rglob("*")
            if one.is_file() and not one.is_symlink() and one.name != "app.py"
        )
        (work_tree / "app.py").write_bytes(b"\0" * (total - held))

    trees, task, cfg, work, trial = _trial_of(tmp_path)
    cfg = replace(
        cfg,
        patch=PatchSpec(allow_binary=True, max_kb=1024),
        sandbox=replace(cfg.sandbox, max_tree_mb=1),
    )

    def writes_the_cap(work_tree: Path) -> None:
        sized(work_tree, cap)

    sandbox = _said(stdout="done\n", stderr="", mutate=writes_the_cap)
    said = _run(
        tmp_path,
        trees,
        task,
        cfg,
        work,
        trial,
        sandbox,
        FakeAdapter(script=[_step()]),
        _RecordingGrader(),
    )
    assert said.outcome is Outcome.PASSED

    trees, task, cfg, work, trial = _trial_of(tmp_path / "over")
    cfg = replace(
        cfg,
        patch=PatchSpec(allow_binary=True, max_kb=1024),
        sandbox=replace(cfg.sandbox, max_tree_mb=1),
    )
    events = (ReplayEvent(seq=1, kind=EventKind.ASSISTANT_MESSAGE.value, text="it said"),)
    adapter = FakeAdapter(
        script=[
            FakeAdapterStep(
                invocation=Invocation(argv=(), env={}, stdin=None, files={"prompt.txt": b"p"}),
                report=AgentReport(usage=None, events=events, crashed=False),
            )
        ]
    )

    def writes_a_little_over_the_cap(work_tree: Path) -> None:
        sized(work_tree, cap + 512)

    sandbox = _said(stdout="done\n", stderr="", mutate=writes_a_little_over_the_cap)
    said = _run(tmp_path, trees, task, cfg, work, trial, sandbox, adapter, _RecordingGrader())
    assert (said.outcome, said.error_code) == (Outcome.INVALID, "tree_too_large")
    assert said.trial_id == trial.trial_id
    # What the agent said is kept with the trial that ends here, whatever ended it.
    assert said.agent_log == "done\n"
    assert said.agent_stdout == "done\n"
    assert said.agent_stderr == ""
    assert [(one.seq, one.kind, one.text) for one in said.events] == [
        (one.seq, one.kind, one.text) for one in events
    ]


def test_what_a_cut_off_and_a_crashed_trial_keep_of_their_patch(tmp_path: Path) -> None:
    trees, task, cfg, work, trial = _trial_of(tmp_path)
    cfg = replace(cfg, budget=replace(cfg.budget, max_tokens_per_trial=10))

    sandbox = _said(stdout="", stderr="", provider_signal="token_budget_exceeded")
    said = _run(
        tmp_path,
        trees,
        task,
        cfg,
        work,
        trial,
        sandbox,
        FakeAdapter(script=[_step()]),
        _RecordingGrader(),
    )
    assert (said.outcome, said.error_code) == (Outcome.TIMEOUT, "token_budget_exceeded")
    assert said.patch_text == ""

    trees, task, cfg, work, trial = _trial_of(tmp_path / "daemon")
    cfg = replace(cfg, patch=PatchSpec(allow_binary=True, max_kb=1024))

    def writes_a_patch(work_tree: Path) -> None:
        (work_tree / "app.py").write_text("x = 2\n", encoding="utf-8")

    sandbox = _said(stdout="", stderr="", mutate=writes_a_patch, exit_code=DOCKER_EXIT)
    said = _run(
        tmp_path / "daemon",
        trees,
        task,
        cfg,
        work,
        trial,
        sandbox,
        FakeAdapter(script=[_step()]),
        _RecordingGrader(),
    )
    assert (said.outcome, said.error_code) == (Outcome.INFRA_ERROR, "docker_daemon_error")
    assert said.patch_text is not None and "x = 2" in said.patch_text

    trees, task, cfg, work, trial = _trial_of(tmp_path / "crash")
    crashed = FakeAdapter(script=[_step(crashed=True)])
    sandbox = _said(stdout="", stderr="")
    said = _run(
        tmp_path / "crash",
        trees,
        task,
        cfg,
        work,
        trial,
        sandbox,
        crashed,
        _RecordingGrader(),
    )
    assert (said.outcome, said.error_code) == (Outcome.HARNESS_CRASH, "harness_crash")
    assert said.patch_text == ""


def test_the_scrubbing_of_a_word_the_sandbox_never_gave(tmp_path: Path) -> None:
    trees, task, cfg, work, trial = _trial_of(tmp_path)
    sandbox = _said(stdout="the output said XXXX plainly\n", stderr="")

    said = _run(
        tmp_path,
        trees,
        task,
        cfg,
        work,
        trial,
        sandbox,
        FakeAdapter(script=[_step()]),
        _RecordingGrader(),
    )

    assert "XXXX" in said.agent_log


def test_what_a_tree_that_cannot_be_built_leaves_in_the_log(tmp_path: Path) -> None:
    trees, task, cfg, work, trial = _trial_of(tmp_path)

    class _Broken(TreeCache):
        def base_tree(self, task: Any) -> Path:
            raise TreeBuildError("the clone blew up")

    broken = _Broken(tmp_path / "cache", provider_for=lambda source: SourceTarget(str(tmp_path)))

    said = _run(
        tmp_path,
        broken,
        task,
        cfg,
        work,
        trial,
        FakeBackend(),
        FakeAdapter(script=[_step()]),
        _RecordingGrader(),
    )

    assert (said.outcome, said.error_code) == (Outcome.INFRA_ERROR, "tree_build_failed")
    assert said.agent_log == "the clone blew up"


def test_a_sandbox_that_cannot_be_made_ends_the_trial_as_infra(tmp_path: Path) -> None:
    trees, task, cfg, work, trial = _trial_of(tmp_path)
    names = frozenset(f"assay-eval-{trial.trial_id}-{attempt}" for attempt in range(3))
    sandbox = FakeBackend(script=[], fail_create_names=names)

    said = _run(
        tmp_path,
        trees,
        task,
        cfg,
        work,
        trial,
        sandbox,
        FakeAdapter(script=[_step()]),
        _RecordingGrader(),
    )

    assert (said.outcome, said.error_code) == (Outcome.INFRA_ERROR, "sandbox_infra")


def test_a_patch_over_the_configured_size_is_refused(tmp_path: Path) -> None:
    trees, task, cfg, work, trial = _trial_of(tmp_path)
    cfg = replace(cfg, patch=PatchSpec(allow_binary=False, max_kb=1))

    def writes_a_big_change(work_tree: Path) -> None:
        (work_tree / "app.py").write_text("x = 2\n" + "# " + "filler " * 400, encoding="utf-8")

    sandbox = _said(stdout="changed\n", stderr="", mutate=writes_a_big_change)

    said = _run(
        tmp_path,
        trees,
        task,
        cfg,
        work,
        trial,
        sandbox,
        FakeAdapter(script=[_step()]),
        _RecordingGrader(),
    )

    assert said.outcome is Outcome.INVALID
    assert said.error_code == "patch_too_large"
    assert said.outcome is Outcome.INVALID
    assert said.error_code == "patch_too_large"


def test_a_patch_refused_on_a_trial_the_provider_cut_off_says_the_cut_off(
    tmp_path: Path,
) -> None:
    # The provider's cut-off is said before a refused patch is: the trial answers the
    # cut-off, with the agent's words kept, and not the patch's refusal.
    trees, task, cfg, work, trial = _trial_of(tmp_path)
    cfg = replace(cfg, patch=PatchSpec(allow_binary=False, max_kb=1))

    def writes_a_big_change(work_tree: Path) -> None:
        (work_tree / "app.py").write_text("x = 2\n" + "# " + "filler " * 400, encoding="utf-8")

    sandbox = _said(
        stdout="changed\n",
        stderr="",
        mutate=writes_a_big_change,
        provider_signal="provider_error",
    )

    said = _run(
        tmp_path,
        trees,
        task,
        cfg,
        work,
        trial,
        sandbox,
        FakeAdapter(script=[_step()]),
        _RecordingGrader(),
    )

    assert (said.outcome, said.error_code) == (Outcome.INFRA_ERROR, "provider_error")


def test_the_secrets_are_handed_to_the_grader(tmp_path: Path) -> None:
    trees, task, cfg, work, trial = _trial_of(tmp_path)
    canary = "sk-ant-api03-CanarySecret99887766"
    grader = _RecordingGrader()

    said = execute_trial(
        trial,
        task,
        cfg.arms[0],
        FakeAdapter(script=[_step()]),
        _said(stdout="done\n", stderr=""),
        trees,
        grader,
        cfg,
        workdir=work,
        secrets=(canary,),
    )

    assert said.outcome is Outcome.PASSED
    assert grader.secrets == [(canary,)]


def test_what_the_sandbox_said_of_the_provider_is_kept(tmp_path: Path) -> None:
    trees, task, cfg, work, trial = _trial_of(tmp_path)
    sandbox = _said(stdout="{}\n", stderr="", provider_signal="provider_said_something_new")

    said = _run(
        tmp_path,
        trees,
        task,
        cfg,
        work,
        trial,
        sandbox,
        FakeAdapter(script=[_step()]),
        _RecordingGrader(),
    )

    assert said.outcome is Outcome.PASSED
    assert said.provider_signal == "provider_said_something_new"


def test_the_tree_of_the_sandbox_that_is_gone_is_opened_and_no_other_s(
    tmp_path: Path,
) -> None:
    trees, task, cfg, work, trial = _trial_of(tmp_path)
    cfg = replace(cfg, setup=(SourceSetup("src1", ("make", "deps")),))

    def first_s_closes(work_tree: Path) -> None:
        (work_tree / "gen").mkdir()
        (work_tree / "gen" / "made.txt").write_text("made\n", encoding="utf-8")
        os.chmod(work_tree / "gen", 0o000)

    first = FakeExecStep(ExecResult(0, False, "installed\n", "", False, 1.0), first_s_closes)
    agent = FakeExecStep(ExecResult(0, False, "done\n", "", False, 0.2))
    sandbox = FakeSetupBackend(script=[first, agent])
    gen = work / "trials" / trial.trial_id / "attempt-0" / "work" / "gen"
    try:
        said = setup_execute_trial(
            trial,
            task,
            cfg.arms[0],
            FakeAdapter(script=[_step()]),
            sandbox,
            trees,
            _RecordingGrader(),
            cfg,
            workdir=work,
            keep_workdirs=True,
        )

        assert said.outcome is Outcome.PASSED
        assert stat.S_IMODE(gen.stat().st_mode) & 0o700 == 0o700
        assert sandbox.calls[-1][0] == "destroy"
    finally:
        if gen.exists():
            os.chmod(gen, 0o700)
