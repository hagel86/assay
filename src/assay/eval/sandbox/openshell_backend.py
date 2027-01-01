"""The OpenShell SandboxBackend: one sandbox per trial, through the ``openshell`` CLI (EV19).

Not registered for config selection here; EV21 does that.

What differs from the Docker backend, each for something the EV18 spike found on a real
gateway:

- The image carries ``/work``, ``/assay/in`` and ``/opt/harness``, because a sandbox has no
  mounts and its root is read-only. ``openshell_image`` gives the task image that layer.
- The tree, the inputs and the bundle go in as one archive through ``sandbox upload``, since
  a sandbox has nothing mounted.
- The credential is a provider's. The backend never reads the token: it passes a placeholder
  of its own minting in with ``--env`` and reads the variable back, since OpenShell puts its
  own there.
- A sandbox outlives its commands: what one leaves running goes on. After the agent's command
  the backend kills everything outside the sandbox's own process groups.
- The agent's command writes what it has to say into two files, printed once it has ended. A
  child of the command's that went on holding its output would keep the CLI waiting half a
  minute, and what a command that outlasted its wait wrote first is only in its files.
- The work tree comes back as one archive over ``exec``, unpacked through the safe filter, and
  the denials are read from the sandbox's log, which lags what it logs.
- Every sandbox is named for its run, so that what a crashed run left is found and swept.
- Every sandbox is made under the policy its own spec generates (``openshell_policy``): a run's
  arms may have different credentials. The file is the backend's own, and is gone once the
  sandbox is made.

The backend asks the CLI for ``sandbox create``, ``upload``, ``exec``, ``delete`` and ``list``,
and for ``logs``. It never changes a policy, never approves a proposal, and never lets the CLI
make a provider out of what the host has.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import secrets
import shutil
import tarfile
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import ClassVar, Protocol

from assay.docker import ProcessRunner, streaming_runner_bytes, subprocess_runner
from assay.eval.sandbox.base import (
    BackendUnsupported,
    EgressDenial,
    EgressDenials,
    ExecResult,
    SandboxError,
    SandboxHandle,
    SandboxSpec,
)
from assay.eval.sandbox.openshell_image import TaskImages
from assay.eval.sandbox.openshell_inside import (
    ERR_FILE,
    GROUPS_LINE,
    HARNESS,
    INPUTS,
    KILL_LEFT,
    OUT_FILE,
    PLACEHOLDER_LINE,
    RUN,
    SAID,
    SETTLE,
    TREE,
    VARIABLE_NAME,
    WORK,
    denials_in,
    pack,
)
from assay.eval.sandbox.openshell_policy import build_policy
from assay.eval.sandbox.unpack import UnpackRefused, unpack

_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class CliResult:
    """What one ``openshell`` command came back with."""

    code: int | None
    stdout: bytes
    stderr: bytes
    truncated: bool


class CliRunner(Protocol):
    """One ``openshell`` command, each of its streams kept up to ``max_output_bytes``."""

    def __call__(
        self, argv: Sequence[str], *, stdin: bytes | None, timeout: float, max_output_bytes: int
    ) -> CliResult: ...


# What an ``openshell`` CLI call is given of the host's environment: where its own config and
# its gateway are found, and nothing that could carry a token. The CLI's variables name a
# gateway, a workspace and how long to wait; none of them is a credential.
_CHILD_ENV_KEYS = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "TMPDIR",
    "LANG",
    "LC_ALL",
    "TERM",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
    "OPENSHELL_GATEWAY",
    "OPENSHELL_GATEWAY_ENDPOINT",
    "OPENSHELL_GATEWAY_INSECURE",
    "OPENSHELL_WORKSPACE",
    "OPENSHELL_COLOR",
    "OPENSHELL_PROVISION_TIMEOUT",
    "OPENSHELL_CREATE_RETRY_TIMEOUT",
)


def openshell_child_env() -> dict[str, str]:
    """The environment of an ``openshell`` CLI call: the allowlisted variables of the caller's
    environment, when set, and nothing else. No ``ASSAY_*`` variable, no token, no other
    secret reaches the CLI."""
    return {name: value for name in _CHILD_ENV_KEYS if (value := os.environ.get(name)) is not None}


def cli_runner(binary: str = "openshell", workspace: str = "default") -> CliRunner:
    """Run ``binary``, with the allowlisted environment, in OpenShell's workspace ``workspace``.
    Its output comes back as bytes.

    A missing binary is the system's error (``OSError``); the caller makes it the sandbox's.
    """

    def run(
        argv: Sequence[str], *, stdin: bytes | None, timeout: float, max_output_bytes: int
    ) -> CliResult:
        code, out, err, truncated = streaming_runner_bytes(
            [binary, *argv],
            {**openshell_child_env(), "OPENSHELL_WORKSPACE": workspace},
            timeout,
            stdin,
            max_output_bytes,
        )
        return CliResult(code=code, stdout=out, stderr=err, truncated=truncated)

    return run


# A gateway takes no more (0.1.11 says so).
NAME_LIMIT = 19
# The CLI's limits: what it passes a command on stdin, and one --env value.
STDIN_LIMIT = 4 * 1024 * 1024
ENV_VALUE_LIMIT = 8 * 1024
# What the CLI answers when its wait ran out, and what a command that exits 124 answers.
TIMED_OUT = 124
# Where the archive is put in the sandbox before the settle command unpacks it.
ARCHIVE = "/tmp/assay-tree.tar"


def _prefix_of(run_id: str) -> str:
    """What the name of every sandbox made for ``run_id`` begins with. A run's name is kept
    to eight hex characters and a frame, as a gateway takes no more than 19 in all."""
    tag = hashlib.sha256(run_id.encode()).hexdigest()[:8] if run_id else uuid.uuid4().hex[:8]
    return f"assay-{tag}-"


# Read for when a trial has no credential, so that the settle command is the same.
NO_VARIABLE = "ASSAY_WITHOUT_CREDENTIAL"

_CLI_TIMEOUT = 300.0
_SETTLE_SECONDS = 300.0
_KILL_SECONDS = 60.0
_TREE_SECONDS = 600.0
_SAID_SECONDS = 60.0
_CALL_MARGIN_SECONDS = 30.0
# The sandbox's log lags what it logs by about half a second, so it is let to settle after
# the last command before it is read.
_LOG_SETTLE_SECONDS = 1.0
_LOG_LINES = "100000"
_LOG_CAP = 16 * 1024 * 1024
# What an archive may be over the tree it holds, for the headers of many small files.
_TREE_SLACK = 64 * 1024 * 1024

_WORK_DIR = "/" + WORK
_INPUTS_DIR = "/" + INPUTS


@dataclass
class OpenShellHandle:
    """A trial's sandbox while it stands."""

    spec: SandboxSpec
    name: str
    vars: Mapping[str, str]
    network_enabled: bool
    # The process groups that were the sandbox's own before anything of the trial ran.
    groups: tuple[int, ...] = ()
    # What the sandbox's log has said so far of the connections it refused.
    denials: tuple[EgressDenial, ...] = ()
    destroyed: bool = False


def _settled(said: bytes) -> tuple[str, tuple[int, ...]]:
    """What the settle command said: the credential's variable inside, and the sandbox's own
    process groups."""
    lines = said.decode("utf-8", "replace").splitlines()
    placeholder = next(
        (line[len(PLACEHOLDER_LINE) :] for line in lines if line.startswith(PLACEHOLDER_LINE)),
        None,
    )
    groups = next(
        (line[len(GROUPS_LINE) :].split() for line in lines if line.startswith(GROUPS_LINE)),
        None,
    )
    if placeholder is None or not groups:
        raise SandboxError(
            "the sandbox did not say what the credential's variable holds and which process"
            " groups are its own"
        )
    return placeholder, tuple(int(group) for group in groups)


class OpenShellBackend:
    """``SandboxBackend`` on OpenShell: a sandbox per trial, made and driven through the CLI.

    ``cli`` runs one ``openshell`` command. ``docker`` is the Docker the gateway uses, where
    the task image gets its layer.
    ``run`` names the run: every sandbox's name begins with it, so that what a crashed run
    left can be found and swept on a resume.
    """

    name: ClassVar[str] = "openshell"

    def __init__(
        self,
        *,
        cli: CliRunner,
        docker: ProcessRunner = subprocess_runner,
        run: str = "",
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        stdin_limit: int = STDIN_LIMIT,
    ) -> None:
        self._cli = cli
        self._images = TaskImages(docker)
        self._prefix = _prefix_of(run)
        self._clock = clock
        self._sleep = sleep
        self._stdin_limit = stdin_limit
        # The sandboxes this backend made and has not deleted.
        self._live: set[str] = set()
        # When the last command in a sandbox ended, if one did since the log was last read.
        self._last_command_end: float | None = None

    @property
    def prefix(self) -> str:
        """What the name of every sandbox this backend makes begins with."""
        return self._prefix

    @property
    def active_handles(self) -> int:
        return len(self._live)

    def check_gateway(self) -> None:
        """Ask the gateway for its sandboxes, to be told that it is there. Nothing is made.

        The gateway's own error is the sandbox's: a gateway that is down says ``connect error``
        and exits 1 at once, and one that is not there at all is the system's error.
        """
        self._listed()

    def start_run(self, run_id: str) -> list[str]:
        """The run ``run_id`` is starting, or being resumed: every sandbox from here on is
        named for it, and what an earlier start of it left behind is swept. Says what was."""
        self._prefix = _prefix_of(run_id)
        return self.sweep()

    # -- Making a sandbox ------------------------------------------------------------------

    def create(self, spec: SandboxSpec) -> SandboxHandle:
        self._check(spec)
        # Refused before anything is made: what no policy can be written for.
        policy_text = build_policy(spec)
        image = self._images.with_layer(spec.image)
        name = self._fresh_name()
        handle = OpenShellHandle(
            spec=spec,
            name=name,
            vars={"bundle_dir": "/" + HARNESS},
            network_enabled=bool(spec.egress),
        )
        # OpenShell puts its own placeholder in place of one passed in. Ours is there for the
        # case it ever does not, and is never the token.
        env = {
            **spec.env,
            **{c.env_var: f"assay-placeholder-{secrets.token_hex(16)}" for c in spec.credentials},
        }
        self._check_env(env)
        # Said before the call: a create that fails after it provisioned leaves its sandbox.
        self._live.add(name)
        try:
            self._make(name, image, spec, env, policy_text)
            self._upload(name, spec)
            variable = spec.credentials[0].env_var if spec.credentials else NO_VARIABLE
            settled = self._helper(name, SETTLE, (ARCHIVE, variable), seconds=_SETTLE_SECONDS)
            if settled.code != 0:
                raise self._refusal(settled, "settle the sandbox")
            placeholder, handle.groups = _settled(settled.stdout)
            if spec.credentials and not placeholder:
                raise SandboxError(
                    "nothing in the sandbox holds the place of the credential: its variable"
                    f" {variable} is empty inside"
                )
        except BaseException:
            self._live.discard(name)
            self._delete(name)
            raise
        if spec.credentials:
            handle.vars = {
                **handle.vars,
                "base_url": f"https://{spec.credentials[0].hosts[0]}",
                "credential": placeholder,
            }
        return handle

    def _fresh_name(self) -> str:
        """A name for a sandbox that none of this backend's live ones has. A create that is
        refused takes a sandbox away by its name, so a name that is taken must never be asked
        for: the refusal would take the other sandbox, a trial's own, with it."""
        name = f"{self._prefix}{uuid.uuid4().hex[:4]}"
        while name in self._live:
            name = f"{self._prefix}{uuid.uuid4().hex[:4]}"
        return name

    def _make(
        self,
        name: str,
        image: str,
        spec: SandboxSpec,
        env: Mapping[str, str],
        policy_text: str,
    ) -> None:
        """Ask the CLI for the sandbox, under the policy and with what the spec gives it.

        The policy is written to a file of the backend's own, in the scratch directory, for
        the call alone: it is taken away after it, whichever way the call went.
        """
        fd, where = tempfile.mkstemp(prefix="assay-policy-", suffix=".yaml")
        policy = Path(where)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as held:
                held.write(policy_text)
            made = self._ask_for(name, image, spec, env, policy)
        finally:
            policy.unlink()
        if made.code != 0:
            raise self._refusal(made, "make the sandbox")

    def _ask_for(
        self, name: str, image: str, spec: SandboxSpec, env: Mapping[str, str], policy: Path
    ) -> CliResult:
        """The CLI's answer to the create call."""
        made = self._call(
            [
                "sandbox",
                "create",
                "--from",
                image,
                "--name",
                name,
                "--detach",
                "--output",
                "json",
                "--policy",
                str(policy),
                "--cpu",
                f"{spec.limits.cpus:g}",
                "--memory",
                f"{spec.limits.memory_mb}Mi",
                "--no-auto-providers",
                "--approval-mode",
                "manual",
                *(
                    part
                    for credential in spec.credentials
                    for part in ("--provider", credential.openshell_provider or "")
                ),
                *(part for key, value in env.items() for part in ("--env", f"{key}={value}")),
            ]
        )
        return made

    def _upload(self, name: str, spec: SandboxSpec) -> None:
        """Put the trial's files in: one archive of the tree, the inputs and the bundle."""
        with tempfile.TemporaryDirectory(prefix="assay-tree-") as scratch:
            archive = Path(scratch) / "tree.tar"
            pack(archive, spec)
            sent = self._call(["sandbox", "upload", "--no-git-ignore", name, str(archive), ARCHIVE])
        if sent.code != 0:
            raise self._refusal(sent, "put the trial's files into the sandbox")

    @staticmethod
    def _check(spec: SandboxSpec) -> None:
        """Refuse, before anything is made, what this backend cannot serve."""
        if spec.egress and not spec.credentials:
            raise BackendUnsupported(
                "egress needs a credential, and on this backend a provider carries it: the spec"
                " names none"
            )
        for binding in spec.credentials:
            if not binding.openshell_provider:
                raise BackendUnsupported(
                    f"credential {binding.name!r} names no openshell_provider, and on this backend"
                    " a provider carries the credential"
                )
            if VARIABLE_NAME.fullmatch(binding.env_var) is None:
                raise BackendUnsupported(
                    f"credential {binding.name!r} names a variable that is not one"
                )

    @staticmethod
    def _check_env(env: Mapping[str, str]) -> None:
        for key, value in env.items():
            if "\n" in value or len(value.encode("utf-8")) > ENV_VALUE_LIMIT:
                raise BackendUnsupported(
                    f"environment variable {key} holds a newline or more than {ENV_VALUE_LIMIT}"
                    " bytes, and the openshell CLI passes neither"
                )

    # -- Running in a sandbox ---------------------------------------------------------------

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
        box = self._standing(handle)
        data = None if stdin is None else stdin.encode("utf-8")
        if data is not None and len(data) > self._stdin_limit:
            raise SandboxError(
                f"a command's stdin is over {self._stdin_limit} bytes, the most OpenShell passes:"
                f" what it has to say goes in a file under {_INPUTS_DIR}"
            )
        # The credential's variable is the sandbox's own, read back at the settle. It is passed
        # to no command again, whatever the caller puts under its name.
        credentials = {credential.env_var for credential in box.spec.credentials}
        given = {key: value for key, value in (env or {}).items() if key not in credentials}
        self._check_env(given)
        seconds = max(1, math.ceil(timeout.total_seconds()))
        # No file of the command's holds more than the tree may, as on Docker. dash counts a
        # file limit in blocks of 512 bytes.
        blocks = max(1, box.spec.limits.max_tree_mb * 1024 * 1024 // 512)
        start = self._clock()
        try:
            ran = self._command(
                box.name,
                ["sh", "-c", RUN, "sh", str(blocks), *argv],
                env=given,
                stdin=data,
                seconds=seconds,
                cap=max_output_bytes,
            )
        except BaseException:
            self.destroy(handle)
            raise
        wall = max(0.0, self._clock() - start)
        self._kill_left(box)
        # The CLI answers 124 for a wait that ran out and for a command that exits 124. The
        # first cannot come back before the limit; the second rarely takes that long.
        timed_out = ran.code is None or (ran.code == TIMED_OUT and wall >= seconds - 1.0)
        said, cut = self._what_was_said(box, ran, cut_off=timed_out, cap=max_output_bytes)
        return ExecResult(
            exit_code=None if timed_out else ran.code,
            timed_out=timed_out,
            stdout=said[0].decode("utf-8", "replace"),
            stderr=said[1].decode("utf-8", "replace"),
            truncated=cut,
            wall_seconds=wall,
        )

    def prepare(
        self,
        spec: SandboxSpec,
        argv: Sequence[str],
        *,
        timeout: timedelta,
        max_output_bytes: int,
    ) -> tuple[ExecResult, tuple[str, ...]]:
        """Run the setup command ``argv`` on ``spec``'s work tree before any sandbox of the
        agent's is made. The sandbox is made from the spec's image, limits and work tree alone:
        with no provider, so no credential variable is in it, and under a policy with no
        network in it, which refuses every connection as a trial without egress is refused.
        The tree is the sandbox's own: the tree it hands back stands on the host in place of
        the one sent, and the agent's sandbox is made of it. The sandbox is gone when this
        returns, whatever came of the command."""
        # Imported in the method and not at the module's head: a change there has the mutation
        # gate judge the whole of this file, and what it holds beside this is as it was.
        from assay.eval.sandbox.setup import TreeNotBroughtBack, bare_spec

        bare = bare_spec(spec)
        box = self.create(bare)
        try:
            result, moved = self.setup(
                box, argv, timeout=timeout, max_output_bytes=max_output_bytes
            )
            try:
                self._land(self._tree_of(self._standing(box)), spec.work_tree)
            except SandboxError as error:
                # The command ended, and the tree it left is refused on its way out: a link in
                # it, or more than may be taken back. How the command ended goes with the
                # refusal, for the trial keeps it as it keeps a command that did not end well.
                raise TreeNotBroughtBack(str(error), result) from None
        finally:
            self.destroy(box)
        return result, moved

    def setup(
        self,
        handle: SandboxHandle,
        argv: Sequence[str],
        *,
        timeout: timedelta,
        max_output_bytes: int,
    ) -> tuple[ExecResult, tuple[str, ...]]:
        """Run the setup command ``argv`` in the sandbox, before the agent's command, as the
        agent's is run. Said: how the run ended — the trial reads it — and the outermost paths
        the command created, changed or removed under the work tree. The tree is the sandbox's
        own, so it is listed before the command runs and once it has ended, and what the two
        listings disagree on is what it changed. The command runs as the agent's does, in the
        work tree, and in no sandbox that has a provider or a network policy: there it could
        reach the credential's host, with the sandbox's credential variable in its environment.
        `prepare` makes such a sandbox for it; on any other this refuses and nothing runs.
        """
        # Imported in the methods and not at the module's head: a change there has the mutation
        # gate judge the whole of this file, and what it holds beside these is as it was.
        from assay.eval.sandbox.changes import changed, roots
        from assay.eval.sandbox.setup import TreeNotBroughtBack

        box = self._standing(handle)
        if box.spec.credentials:
            # A credential is carried on this backend by a provider, and a sandbox with a
            # provider is made under a policy with the credential's host in it. In such a one
            # the command could reach that host, with the sandbox's credential variable in its
            # environment. It runs in none: `prepare` makes the sandbox it runs in.
            raise SandboxError(
                "a setup command runs in a sandbox with no provider and no network policy: this"
                " one has a provider"
            )
        before = self._listing(box, seconds=300.0, cap=64 * 1024 * 1024)
        result = self.exec(
            handle, argv, stdin=None, timeout=timeout, max_output_bytes=max_output_bytes
        )
        try:
            after = self._listing(box, seconds=300.0, cap=64 * 1024 * 1024)
        except SandboxError as error:
            # The command ended, and the tree it left cannot be listed to say what it changed.
            # How it ended goes back with the refusal, for the trial keeps the command's time
            # and what it said.
            raise TreeNotBroughtBack(str(error), result) from None
        return result, roots(changed(before, after))

    def _what_was_said(
        self, box: OpenShellHandle, ran: CliResult, *, cut_off: bool, cap: int
    ) -> tuple[tuple[bytes, bytes], bool]:
        """What the command said, and whether the cap cut any of it. The run prints it once the
        command has ended. For a command whose wait ran out the run printed nothing: what the
        command wrote first is in its files, read now that nothing of it is left to write on."""
        if not cut_off:
            return (ran.stdout, ran.stderr), ran.truncated
        out, out_cut = self._said(box, OUT_FILE, cap)
        err, err_cut = self._said(box, ERR_FILE, cap)
        return (out, err), out_cut or err_cut

    def _said(self, box: OpenShellHandle, where: str, cap: int) -> tuple[bytes, bool]:
        """What the command wrote to ``where`` before its wait ran out: the bytes, and whether
        the cap cut them. Nothing when the file cannot be read: that is said, and is not the
        trial's to answer for."""
        try:
            ran = self._helper(box.name, SAID, (where,), seconds=_SAID_SECONDS, cap=cap)
        except SandboxError as error:
            _LOG.warning("sandbox %s: %s", box.name, error)
            return b"", False
        return (ran.stdout, ran.truncated) if ran.code == 0 else (b"", False)

    def _kill_left(self, box: OpenShellHandle) -> None:
        """Kill what the agent's command left running. Only that command can leave anything.

        The groups read at the settle are the sandbox's own, and each of them is there to be
        found: the settle leaves its own command's out, since that one is gone by now and a
        command that starts processes in a loop takes its number again. A sandbox refuses a
        kill by group, so the script kills one pid at a time. Its failure is a warning: the
        command's result stands.
        """
        try:
            ran = self._helper(
                box.name,
                KILL_LEFT,
                tuple(str(group) for group in box.groups),
                seconds=_KILL_SECONDS,
            )
            if ran.code != 0:
                raise self._refusal(ran, "make sure nothing is left running")
        except SandboxError as error:
            _LOG.warning("sandbox %s: %s", box.name, error)

    # -- What comes back --------------------------------------------------------------------

    def copy_out(self, handle: SandboxHandle, dest: Path, *, exclude: Sequence[str] = ()) -> None:
        """The work tree put at ``dest``. ``exclude`` names paths, from the tree's root, that
        are not taken back, with all that is under them."""
        self._land(self._tree_of(self._standing(handle), exclude), dest)

    def _tree_of(self, box: OpenShellHandle, exclude: Sequence[str] = ()) -> bytes:
        """The work tree as one archive, as the sandbox writes it — without the paths
        ``exclude`` names, from the tree's root, and what is under them. The CLI is let to
        capture four times the tree's bound and more, for the headers of many small files. An
        archive cut off before it was all taken is refused, not unpacked."""
        cap = _TREE_SLACK + 4 * box.spec.limits.max_tree_mb * 1024 * 1024
        if exclude:
            from assay.eval.sandbox.openshell_inside import TREE_HELD

            # The paths named are moved under one holding of the tree's own, which the archive
            # leaves out. Moved, since the tree is gone with the sandbox; under a name made for
            # this one archive, since `tar` matches an exclude by pattern, and a path of the
            # tree could otherwise be named like one left out. The holding goes with the copy,
            # and what was under it with the holding: a copy taken again carries neither. A
            # holding found in the tree before anything is moved is none of this command's,
            # and ends it.
            holding = f"./.assay-held-{secrets.token_hex(6)}"
            ran = self._helper(
                box.name,
                TREE_HELD,
                (holding, *(f"./{path}" for path in exclude)),
                seconds=_TREE_SECONDS,
                cap=cap,
            )
        else:
            ran = self._helper(box.name, TREE, seconds=_TREE_SECONDS, cap=cap)
        if ran.code != 0:
            raise self._refusal(ran, "take the trial's tree out of the sandbox")
        if ran.truncated:
            raise SandboxError(
                f"the trial's tree came back as more than {cap} bytes of archive: too much to"
                " take back"
            )
        return ran.stdout

    def _listing(self, box: OpenShellHandle, *, seconds: float, cap: int) -> dict[str, str]:
        """The work tree as the sandbox lists it, for what a command changed there. The
        listing is small — a line for each file, link and directory — and is let to be as long
        as the tree's archive may be. One that fails, that is cut off before it was all taken
        or that is in no form to read is refused: half a listing would read as a tree of fewer
        files."""
        from assay.eval.sandbox.changes import read_listing
        from assay.eval.sandbox.openshell_inside import LIST

        ran = self._helper(box.name, LIST, seconds=seconds, cap=cap)
        if ran.code != 0:
            raise self._refusal(ran, "list the work tree")
        if ran.truncated:
            raise SandboxError(
                f"the listing of the work tree came back as more than {cap} bytes: too much to"
                " take back"
            )
        try:
            text = ran.stdout.decode("utf-8")
        except UnicodeDecodeError:
            # A name in no encoding the backend reads is nowhere to be left out or put back by.
            raise SandboxError("cannot read the listing of the work tree") from None
        return read_listing(text)

    @staticmethod
    def _land(archive: bytes, dest: Path) -> None:
        """Put an archive of a tree where the trial's tree goes, through the safe filter. It is
        unpacked beside the destination and moved into place, so that a tree the filter refuses
        leaves the destination as it was. A staging a run before left standing is opened again
        before it is taken away: a directory the sandbox left closed must not hold it."""
        from assay.eval.trees import open_again

        staging = dest.parent / f".{dest.name}.assay-incoming"
        open_again(staging)
        shutil.rmtree(staging, ignore_errors=True)
        try:
            unpack(archive, staging)
            staging.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                shutil.rmtree(dest)
            staging.replace(dest)
        except (UnpackRefused, tarfile.TarError) as error:
            raise SandboxError(f"the tree the sandbox handed back is not unpacked: {error}") from (
                None
            )
        except OSError as error:
            raise SandboxError(f"cannot put the trial's tree where it goes: {error}") from None
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def denials(self, handle: SandboxHandle) -> EgressDenials:
        """What the sandbox's log says was refused, read in full after the last command. After
        the sandbox is gone it is what was last read. Every one is kept and none is only
        counted: a sandbox's log is capped, and beyond the cap nothing is read."""
        assert isinstance(handle, OpenShellHandle)
        if handle.destroyed:
            return EgressDenials(handle.denials)
        if self._last_command_end is not None:
            self._sleep(max(0.0, _LOG_SETTLE_SECONDS - (self._clock() - self._last_command_end)))
            self._last_command_end = None
        log = self._call(
            ["logs", handle.name, "--source", "sandbox", "-n", _LOG_LINES],
            max_output_bytes=_LOG_CAP,
        )
        if log.code != 0:
            raise self._refusal(log, "read the sandbox's log")
        if log.truncated:
            _LOG.warning(
                "sandbox %s: its log is over %d bytes: some of it is not read",
                handle.name,
                _LOG_CAP,
            )
        found = denials_in(log.stdout.decode("utf-8", "replace"))
        # The log is read in full each time: what was read is kept, each denial once.
        handle.denials = tuple(dict.fromkeys((*handle.denials, *found)))
        return EgressDenials(handle.denials)

    # -- Ending a sandbox -------------------------------------------------------------------

    def destroy(self, handle: SandboxHandle) -> None:
        assert isinstance(handle, OpenShellHandle)
        if handle.destroyed:
            return
        handle.destroyed = True
        self._live.discard(handle.name)
        self._delete(handle.name)

    def delete(self, name: str) -> None:
        """Delete a sandbox by its name: one that a run which crashed left."""
        self._delete(name)

    def sweep(self) -> list[str]:
        """Delete what a run which crashed left: every sandbox named for this run, and none
        of this backend's live ones. Says which it deleted."""
        names = sorted(
            name
            for name in self._listed()
            if name.startswith(self._prefix) and name not in self._live
        )
        for name in names:
            self._delete(name)
        return names

    def _listed(self) -> list[str]:
        """The names of every sandbox the gateway has, page after page."""
        names: list[str] = []
        token = ""
        while True:
            page = self._call(
                ["sandbox", "list", "--output", "json", *(["--page-token", token] if token else [])]
            )
            if page.code != 0:
                raise self._refusal(page, "list the gateway's sandboxes")
            try:
                said = json.loads(page.stdout)
                names += [str(item["name"]) for item in said["sandboxes"]]
                token = str(said.get("next_page_token") or "")
            except (ValueError, KeyError, TypeError, AttributeError):
                raise SandboxError("the gateway did not say which sandboxes it has") from None
            if not token:
                return names

    def _delete(self, name: str) -> None:
        """Delete a sandbox whatever else is going on. A failure is a warning: the run goes on,
        and the sandbox stays until a sweep."""
        try:
            gone = self._call(["sandbox", "delete", name])
            if gone.code != 0:
                raise self._refusal(gone, "delete it")
        except SandboxError as error:
            _LOG.warning("sandbox %s could not be deleted: %s", name, error)

    # -- One command ------------------------------------------------------------------------

    def _helper(
        self, name: str, script: str, args: Sequence[str] = (), *, seconds: float, cap: int = 4096
    ) -> CliResult:
        """One of the backend's own commands in a sandbox: a script given to ``sh``."""
        return self._command(name, ["sh", "-c", script, "sh", *args], seconds=seconds, cap=cap)

    def _command(
        self,
        name: str,
        command: Sequence[str],
        *,
        env: Mapping[str, str] = {},
        stdin: bytes | None = None,
        seconds: float,
        cap: int,
    ) -> CliResult:
        """One command in a sandbox, as the CLI runs it, with OpenShell's wait set to ``seconds``.

        The CLI is given longer than that to come back by itself."""
        argv = [
            "sandbox",
            "exec",
            "-n",
            name,
            "--no-login-shell",
            "--workdir",
            _WORK_DIR,
            "--timeout",
            str(math.ceil(seconds)),
            *(part for key, value in env.items() for part in ("--env", f"{key}={value}")),
            "--",
            *command,
        ]
        try:
            return self._call(
                argv, stdin=stdin, timeout=seconds + _CALL_MARGIN_SECONDS, max_output_bytes=cap
            )
        finally:
            self._last_command_end = self._clock()

    def _call(
        self,
        argv: Sequence[str],
        *,
        stdin: bytes | None = None,
        timeout: float = _CLI_TIMEOUT,
        max_output_bytes: int = 1 << 20,
    ) -> CliResult:
        try:
            return self._cli(argv, stdin=stdin, timeout=timeout, max_output_bytes=max_output_bytes)
        except OSError as error:
            raise SandboxError(f"cannot run the openshell CLI: {error}") from None

    @staticmethod
    def _refusal(ran: CliResult, what: str) -> SandboxError:
        said = (
            ran.stderr.decode("utf-8", "replace").strip()
            or ran.stdout.decode("utf-8", "replace").strip()
        )
        return SandboxError(f"cannot {what}: {said[-300:] or f'exit {ran.code}'}")

    @staticmethod
    def _standing(handle: SandboxHandle) -> OpenShellHandle:
        assert isinstance(handle, OpenShellHandle)
        if handle.destroyed:
            raise SandboxError("cannot use an OpenShell sandbox that is gone")
        return handle
