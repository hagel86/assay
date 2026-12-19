"""A trial's setup command: the command the eval config names for a task's source, run offline
in a fresh copy of the base tree before any sandbox of the agent's is made, so that the agent
can run the repository's own tests. ``execute_trial`` and ``record_trial`` are
``assay.eval.trial``'s with the setup command in them; where the task's source names none,
each is the other, call for call.

What the command changed in the tree is left out of the tree taken back from the agent's
sandbox, and the base is put back under those paths before the patch is made of it: the patch
is then the agent's alone, and how it is graded is as it always was. Left out by path, and by
nothing else: what the agent changed under a path the command changed is not in the patch, and
a file the command made that the agent moved elsewhere is, under its new name. A setup command
is then to change no path the agent has work under.

A command that fails, is cut off or cannot run ends the trial as an ``INFRA_ERROR`` by the code
``setup_failed``, and the agent never runs: a trial is never run on without its setup. The
command is no agent's: its time is kept apart from the agent's, and it has no gateway to spend
a token of the trial's through.
"""

from __future__ import annotations

import dataclasses
import os
import stat
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import cast

from assay.catalog.store import FileCatalog
from assay.config.redact import scrub
from assay.eval import trial as lifecycle
from assay.eval.adapters.base import HarnessAdapter
from assay.eval.grader import Grader
from assay.eval.sandbox.base import (
    BackendUnsupported,
    CredentialBinding,
    EgressDenials,
    EgressRule,
    ExecResult,
    SandboxBackend,
    SandboxError,
    SandboxHandle,
    SandboxLimits,
    SandboxSpec,
)
from assay.eval.sandbox.changes import as_before, under_a_link
from assay.eval.sandbox.setup import SetupSandbox, TreeNotBroughtBack, setup_spec
from assay.eval.store import EvalStore, EvalTrial, SetupRecord
from assay.eval.tasks import EvalTask
from assay.eval.trees import TreeCache
from assay.eval.trial import TrialExecution, TrialOutcome
from assay.eval.types import ArmSpec, EvalConfig, ReplaySpec, SourceSetup
from assay.types import Outcome

SETUP_FAILED = "setup_failed"
# The end of what a setup command said that a failed trial keeps, in characters.
TAIL = 4_000


class SetupFailed(Exception):
    """The trial's setup command did not end as it should: it failed, was cut off, or could
    not run. Its message is what is kept of it in the trial's agent log: no credential in it."""


@dataclass(frozen=True)
class WithSetup(TrialExecution):
    """A trial's result, with what its setup command said: how long the command took and what
    it changed. None where no copy of the tree got as far as the command."""

    setup: SetupRecord | None = None

    @classmethod
    def of(cls, execution: TrialExecution, setup: SetupRecord | None) -> WithSetup:
        """``execution`` as one of these, carrying ``setup``."""
        said = {
            one.name: getattr(execution, one.name) for one in dataclasses.fields(TrialExecution)
        }
        return cls(**said, setup=setup)


def _the_say_of(result: ExecResult, secrets: Sequence[str]) -> str:
    """How long a run took, and the end of what the command said. What it said is scrubbed
    whole before its end is taken: a secret the end would cut is taken out whole, and not
    left in part."""
    said = scrub(result.stdout + result.stderr, secrets)
    return f" after {result.wall_seconds:.2f}s\n{said[-TAIL:]}"


def _why_it_failed(result: ExecResult, command: SourceSetup, secrets: Sequence[str]) -> str | None:
    """The trial's agent log for a setup command that did not end as it should: what came of
    the run, and what :func:`_the_say_of` keeps of it. None where the command ended as it
    should."""
    if result.timed_out:
        head = f"assay: the setup command was cut off at {command.timeout}"
    elif result.exit_code == 0:
        return None
    else:
        head = f"assay: the setup command exited {result.exit_code}"
    return f"{head}{_the_say_of(result, secrets)}"


def _credentials(
    config: EvalConfig,
) -> tuple[tuple[EgressRule, ...], tuple[CredentialBinding, ...]]:
    """Each credential the config names with the rules that let its hosts be reached, as a
    trial's sandbox is given them. The spec a setup command's ``prepare`` is asked of carries
    them and nothing else of a trial's, and what every backend makes of it is the command's
    sandbox: the image, the limits and the work tree alone, with each one's variable empty over
    anything the image bakes in under its name and no credential in it. The command is no
    arm's, and reads none of them whatever arm is to work in the tree."""
    bindings = tuple(CredentialBinding(**dataclasses.asdict(one)) for one in config.credentials)
    rules = tuple(EgressRule(host=host) for one in bindings for host in one.hosts)
    return rules, bindings


def _open_again(tree: Path) -> None:
    """``tree``, and each directory under it, open to its owner again — to read it, to change
    it and to enter it — where the setup command left it closed. Nothing can list a directory
    that is closed to take away what is in it: the trial's directory would stay after the trial,
    and the trial's next run would find it there. A link is not followed, for what it names is
    not the copy's. What cannot be opened is left as it is."""
    waiting = [tree]
    while waiting:
        here = waiting.pop()
        # A directory that is another user's keeps its mode: it is read all the same, for
        # what is under it may be the trial's own.
        try:
            os.chmod(here, here.stat().st_mode | stat.S_IRWXU)
        except OSError:
            pass
        try:
            with os.scandir(here) as under:
                waiting += [Path(one.path) for one in under if one.is_dir(follow_symlinks=False)]
        except OSError:
            pass


@dataclass
class _Tree:
    """The trial's trees, as ``execute_trial`` reads them. Each fresh copy of the base tree has
    the task's setup command run on it; what the command changed in the copy, and how long it
    took, is kept by the copy for the tree taken back from the agent's sandbox."""

    trees: TreeCache
    sandbox: SetupSandbox
    command: SourceSetup
    trial_id: str
    image: str
    limits: SandboxLimits
    # The most the command may say, as the agent's command's.
    cap: int
    secrets: Sequence[str]
    # Each credential the config names with the rules for its hosts, as the spec given to
    # `prepare` carries them: the command's sandbox is made with each variable empty.
    egress: tuple[EgressRule, ...] = ()
    credentials: tuple[CredentialBinding, ...] = ()
    # Of each copy the command ran on: the base tree it was made of, and what was kept of the
    # command on it.
    ran: dict[Path, tuple[Path, SetupRecord]] = field(default_factory=dict)
    copies: int = 0
    # What was kept of the command on the last copy it ran on; None where it ran on none.
    kept: SetupRecord | None = None

    def base_tree(self, task: EvalTask) -> Path:
        return self.trees.base_tree(task)

    def copy_for_trial(self, task: EvalTask, dest: Path) -> Path:
        """`TreeCache.copy_for_trial`, and then the setup command on the copy. One that does not
        end as it should raises ``SetupFailed``: nothing of the agent's is made after it,
        and the copy is opened again where the command left it closed."""
        if dest.exists():
            # A directory a run before left closed is opened again before the base is copied
            # over it: a worker killed in a trial destroys no sandbox.
            _open_again(dest)
        self.trees.copy_for_trial(task, dest)
        name = f"assay-eval-{self.trial_id}-setup-{self.copies}"
        self.copies += 1
        base = self.base_tree(task)
        # The spec carries the config's credentials as a trial's does, and none of its
        # environment: `prepare` makes the command's sandbox from its image, limits and work
        # tree alone, each credential's variable in it empty.
        spec = dataclasses.replace(
            setup_spec(name, self.image, dest, self.limits),
            egress=self.egress,
            credentials=self.credentials,
        )
        try:
            result, moved = self.sandbox.prepare(
                spec,
                self.command.command,
                timeout=self.command.timeout,
                max_output_bytes=self.cap,
            )
        except TreeNotBroughtBack as not_brought:
            # The command ended, and the tree it left is not here for the agent's sandbox, so
            # nothing is kept for any copy of it. How it ended is said first, as of any command
            # that did not end well, and the time is the trial's; nothing is held.
            ran = not_brought.result
            self.kept = SetupRecord(self.trial_id, ran.wall_seconds, ())
            ended = _why_it_failed(ran, self.command, self.secrets)
            if ended is None:
                ended = f"assay: the setup command ended{_the_say_of(ran, self.secrets)}"
            _open_again(dest)
            raise SetupFailed(
                f"{ended}assay: its tree could not be brought back:"
                f" {scrub(str(not_brought), self.secrets)}\n"
            ) from None
        except SandboxError as error:
            # Nothing is kept of a run that did not begin: the trial ends with none, and says so.
            said = scrub(str(error), self.secrets)
            raise SetupFailed(f"assay: the setup command could not run: {said}\n") from None
        ended = _why_it_failed(result, self.command, self.secrets)
        self._keep(
            dest,
            base,
            SetupRecord(self.trial_id, result.wall_seconds, moved if ended is None else ()),
        )
        if ended is not None:
            # The copy is opened again where the command left it closed, so that the trial's
            # directory is taken away as any other's is, or run over where it is kept.
            _open_again(dest)
            raise SetupFailed(ended)
        return dest

    def _keep(self, dest: Path, base: Path, record: SetupRecord) -> None:
        self.ran[dest] = (base, record)
        self.kept = record


class _AfterSetup:
    """The trial's sandbox backend, as ``execute_trial`` is given it: the backend as it is,
    except for the tree it takes back of a sandbox. What the setup command changed in the
    sandbox's copy of the tree is left out of the copy — nothing is where the command changed
    nothing — and the base is put back under those paths."""

    def __init__(self, sandbox: SetupSandbox, tree: _Tree) -> None:
        self._sandbox = sandbox
        self._tree = tree
        # Each sandbox made, and the copy of the tree it was made over.
        self._made: list[tuple[SandboxHandle, Path]] = []

    def create(self, spec: SandboxSpec) -> SandboxHandle:
        handle = self._sandbox.create(spec)
        self._made.append((handle, spec.work_tree))
        return handle

    def exec(
        self,
        handle: SandboxHandle,
        argv: Sequence[str],
        *,
        stdin: str | None,
        timeout: timedelta,
        max_output_bytes: int,
        env: Mapping[str, str] | None = None,
    ) -> ExecResult:
        return self._sandbox.exec(
            handle,
            argv,
            stdin=stdin,
            timeout=timeout,
            max_output_bytes=max_output_bytes,
            env=env,
        )

    def copy_out(self, handle: SandboxHandle, dest: Path) -> None:
        (work,) = [tree for made, tree in self._made if made is handle]
        base, kept = self._tree.ran[work]
        self._sandbox.copy_out(handle, dest, exclude=kept.held)
        # Where the agent left a link above a path the command changed, nothing is put back:
        # the tree is as the agent left it, and the patch made of it is refused for the link,
        # as it is where no command ran. It is the agent's doing, and not an infra error to be
        # run again.
        if not any(under_a_link(dest, path) for path in kept.held):
            as_before(base, dest, kept.held)

    def denials(self, handle: SandboxHandle) -> EgressDenials:
        return self._sandbox.denials(handle)

    def destroy(self, handle: SandboxHandle) -> None:
        self._sandbox.destroy(handle)
        # Nothing changes a tree once its sandbox is gone. It is opened again where the
        # sandbox left a directory of it closed, so that the trial's directory is taken away
        # as any other's is.
        for made, tree in self._made:
            if made is handle:
                _open_again(tree)


def execute_trial(
    trial: EvalTrial,
    task: EvalTask,
    arm: ArmSpec,
    adapter: HarnessAdapter,
    sandbox: SandboxBackend,
    trees: TreeCache,
    grader: Grader,
    config: EvalConfig,
    *,
    workdir: Path,
    keep_workdirs: bool = False,
    secrets: Sequence[str] = (),
    infra_max_attempts: int = 3,
) -> TrialExecution:
    """`assay.eval.trial.execute_trial`, with the setup command the config names for the
    task's source run on each fresh copy of the tree before the agent's sandbox is made.
    Where the source names none, it is that, call for call.

    The result is a ``WithSetup`` carrying what was kept of the command. A command that does
    not end as it should ends the trial here as an ``INFRA_ERROR`` by ``setup_failed``, with
    what came of it in the agent log, and the agent's command never runs.
    """

    def run(sandbox_of: SandboxBackend, trees_of: TreeCache) -> TrialExecution:
        return lifecycle.execute_trial(
            trial,
            task,
            arm,
            adapter,
            sandbox_of,
            trees_of,
            grader,
            config,
            workdir=workdir,
            keep_workdirs=keep_workdirs,
            secrets=secrets,
            infra_max_attempts=infra_max_attempts,
        )

    command = config.setup_for(task.source_id)
    if command is None:
        return run(sandbox, trees)
    if not isinstance(sandbox, SetupSandbox):
        raise BackendUnsupported(f"the {sandbox.name} backend cannot run a setup command")
    tree = _Tree(
        trees,
        sandbox,
        command,
        trial.trial_id,
        task.image,
        SandboxLimits(
            cpus=config.sandbox.cpus,
            memory_mb=config.sandbox.memory_mb,
            pids=config.sandbox.pids,
            tmp_mb=config.sandbox.tmp_size_mb,
            max_tree_mb=config.sandbox.max_tree_mb,
        ),
        config.sandbox.max_log_mb * 1024 * 1024,
        secrets,
        *_credentials(config),
    )
    try:
        # Each stands in for what it wraps, as far as `execute_trial` reads it.
        after = cast(SandboxBackend, _AfterSetup(sandbox, tree))
        return WithSetup.of(run(after, cast(TreeCache, tree)), tree.kept)
    except SetupFailed as failed:
        return WithSetup(
            trial_id=trial.trial_id,
            outcome=Outcome.INFRA_ERROR,
            error_code=SETUP_FAILED,
            agent_log=str(failed),
            setup=tree.kept,
        )


def record_trial(
    store: EvalStore,
    catalog: FileCatalog,
    execution: TrialExecution,
    *,
    replay: ReplaySpec | None = None,
) -> TrialOutcome:
    """`assay.eval.trial.record_trial`, and then what the trial's setup command said kept for
    the trial, where its source names one: kept whatever came of the command, so that a trial
    run again leaves nothing of the command's last run behind."""
    outcome = lifecycle.record_trial(store, catalog, execution, replay=replay)
    if isinstance(execution, WithSetup):
        store.note_setup(execution.setup or SetupRecord(execution.trial_id, None, ()))
    return outcome


def _say(line: str) -> None:
    print(line, file=sys.stderr)


def unsupported(sandbox: SandboxBackend) -> str | None:
    """Why ``sandbox`` cannot run a setup command, or None where it can: one that is no
    ``SetupSandbox`` has no ``prepare``, and no trial's setup can run on it."""
    if isinstance(sandbox, SetupSandbox):
        return None
    return f"the {sandbox.name} backend cannot run a setup command"


def note_unused(
    config: EvalConfig, tasks: Sequence[EvalTask], say: Callable[[str], None] = _say
) -> None:
    """Say of each setup command the config names for a source no task of ``tasks`` is from,
    for no trial of the run runs it. Said and not refused: a config may keep a source's command
    after its tasks have left the selection."""
    sources = {task.source_id for task in tasks}
    for named in config.setup:
        if named.source_id not in sources:
            say(
                f"assay: a setup command is named for source {named.source_id!r}, and no selected"
                " task is from it: no trial runs it"
            )
