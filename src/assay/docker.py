"""The docker ``TestRunner`` for a prebuilt image (COLLECTOR 5.4, 5.5).

:class:`DockerTestRunner` implements the :class:`~assay.collect.validation.TestRunner`
protocol by running the tree's test command inside one pinned image:

.. code-block:: text

    docker run --rm --network none --name assay-<uuid> \
        -v <tree>:/work -w /work <image> <test_cmd...>

Every piece of docker is behind :class:`ProcessRunner`, an injectable callable taking
``(argv, env, timeout seconds)`` and returning ``(code, stdout, stderr)``; the default
implementation :func:`subprocess_runner` shells out over ``subprocess.Popen`` with an
argv list (never a shell), the docker CLI leading its own session so a timeout kills it
together with every process it started, the wait after that kill bounded, and output
decoded as text where a byte that is not UTF-8 becomes U+FFFD (a log is text for the
parser, never re-encoded).

Decisions this module owns:

- **Digest-only.** The image is pinned by digest — ``name@sha256:<64 hex digits>`` as
  ``environment.image`` holds, or the bare ``sha256:<64 hex digits>`` a catalog
  ``EnvironmentRef.image_digest`` holds — and is passed to ``docker run`` verbatim,
  never a tag. Anything else is a :class:`ValueError` before any process runs, because
  a tag would silently change what is tested.
- **A scrubbed child environment.** The docker CLI gets only ``PATH``, ``HOME``,
  ``DOCKER_HOST`` and ``DOCKER_CONFIG`` of the caller's environment, when set, and
  nothing else: no ``ASSAY_*`` variable, no token, no secret. The two ``DOCKER_``
  variables are how an operator points the CLI at another daemon or config directory;
  ``PATH`` finds the CLI and its credential helpers, ``HOME`` their own configuration.
- **A timeout kills the container.** The container is named ``assay-<uuid>`` so that a
  run over its time box can ``docker kill`` and ``docker rm -f`` exactly it — killing
  only the client would leave the container running — and then raise
  :class:`~assay.collect.validation.RunnerTimeout`. The kill is best effort: no
  failure of the cleanup — a kill that fails, a second Ctrl-C mid-kill — is a second
  error on top of the one that got us here. The tree is validated before any process
  runs: an absolute path without ``:``, the only spelling the mount spec carries.
- **The report starts a line.** The parser (:mod:`assay.parsers.pytest_json`) reads a
  pytest-json report only where ``{`` is the first character of a line, and pytest
  prints its progress dots without a trailing newline — a report written straight
  after them is lost. The returned log is stdout and stderr joined with a newline
  between them, and a newline is pushed in before any text that decodes as a report
  but would not start a line (:func:`_report_lines`), so a report the container prints
  reaches the parser at a line start.
- **What the command printed is kept.** With a report file the log is the file's text,
  and what the test command printed would be lost with it; a caller that asks
  (``on_output``) is handed it beside the log. A run over its time box raises
  :class:`~assay.collect.validation.RunnerTimeout` carrying what the command had
  printed before the kill, as far as the process runner kept it.

A docker CLI that cannot be started, an inspect that fails, and an inspect whose
output is not a readable image record raise
:class:`~assay.collect.validation.RunnerInstallError`; docker's own exit code —
including 125, which the validation reads as an install failure — is returned as it
is. :func:`resolve_image_digest` turns a configured ``environment.image`` into the
``sha256:`` digest a catalog ``EnvironmentRef.image_digest`` stores, checking that the
daemon really holds that digest. :func:`build_image` is the Dockerfile half of the
same pin (E2): it builds a configured recipe into a tag, then reads the built image's
``Id`` back and hands the digest out — never the mutable tag — through the same pin
check.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import signal
import subprocess
import threading
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import IO, ClassVar, Protocol, cast

from assay.collect.validation import ReportFileMissing, RunnerInstallError, RunnerTimeout
from assay.config.redact import scrub

__all__ = [
    "DockerLimits",
    "DockerTestRunner",
    "ProcessRunner",
    "StreamingRunner",
    "build_image",
    "docker_child_env",
    "image_present",
    "overlay_install",
    "pinned_ref",
    "resolve_image_digest",
    "streaming_runner",
    "subprocess_runner",
]

# A digest-pinned reference: ``name@sha256:<64 hex digits>`` or the bare digest.
_PINNED = re.compile(r"(?:.+@)?(sha256:[0-9a-f]{64})")
_CHILD_ENV_KEYS = ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONFIG")
_KILL_WAIT_SECONDS = 5.0
_KILL_TIMEOUT_SECONDS = 10.0
# Reading one report file back out of a container that has exited: small, and its own box.
_COPY_TIMEOUT_SECONDS = 60.0
# A tar archive leads each member with a header of this many bytes, all of it before the
# file's text; ``docker cp CONTAINER:PATH -`` prints such an archive for the one file.
_TAR_HEADER_BYTES = 512
INSPECT_TIMEOUT_SECONDS = 60.0
_BUILD_TIMEOUT_SECONDS = 60.0 * 30  # a build pulls and compiles; its own time box
_LOG_TAIL_LINES = 40  # how much of a failed build's log the error carries
_LOG_TAIL_CHARACTERS = 4096
# ``docker run``'s own exit code when the daemon fails and the container never runs: an
# install or daemon fault, not the command's. Not a valid process exit status (wait(2)
# caps at 255, and 126 and 127 mean "found but not executable" and "not found").
DOCKER_EXIT = 125


def docker_child_env() -> dict[str, str]:
    """The environment for a docker CLI call: ``PATH``, ``HOME``, ``DOCKER_HOST`` and
    ``DOCKER_CONFIG`` of the caller's environment, when set, and nothing else — no
    ``ASSAY_*`` variable, no token, no secret reaches the docker CLI."""
    return {name: value for name in _CHILD_ENV_KEYS if (value := os.environ.get(name)) is not None}


_child_env = docker_child_env


def subprocess_runner(
    argv: Sequence[str], env: Mapping[str, str], timeout: float
) -> tuple[int, str, str]:
    """The default :class:`ProcessRunner`: run ``argv`` with ``env`` over ``subprocess``,
    capture both streams as text, and kill the whole process group when ``timeout``
    seconds pass, re-raising :class:`subprocess.TimeoutExpired`."""
    with subprocess.Popen(
        list(argv),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=dict(env),
        start_new_session=True,
    ) as proc:
        try:
            stdout_bytes, stderr_bytes = proc.communicate(timeout=timeout)
        except BaseException:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                # A process that escaped the group may hold the pipes open; wait bounded.
                proc.communicate(timeout=_KILL_WAIT_SECONDS)
            raise
    return (
        proc.returncode,
        stdout_bytes.decode("utf-8", "replace"),
        stderr_bytes.decode("utf-8", "replace"),
    )


class ProcessRunner(Protocol):
    """One docker CLI call: ``(argv, env, timeout seconds)`` -> ``(code, stdout, stderr)``.

    A call that outlives ``timeout`` raises :class:`subprocess.TimeoutExpired`; one that
    cannot start the process at all raises :class:`OSError`.
    """

    def __call__(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> tuple[int, str, str]: ...


class StreamingRunner(Protocol):
    """Streamed subprocess call for agent execution (EV6c)."""

    def __call__(
        self,
        argv: Sequence[str],
        env: Mapping[str, str],
        timeout: float,
        stdin: str | None,
        max_output_bytes: int,
    ) -> tuple[int | None, str, str, bool]: ...


def streaming_runner_bytes(
    argv: Sequence[str],
    env: Mapping[str, str],
    timeout: float,
    stdin: bytes | None,
    max_output_bytes: int,
) -> tuple[int | None, bytes, bytes, bool]:
    """Run ``argv`` with optional stdin, bounded stdout/stderr capture, and process-group kill.

    What the command wrote comes back as it was written. A caller that wants text decodes
    it, and one that is being handed an archive does not.
    """
    cap = max(0, max_output_bytes)
    lock = threading.Lock()
    remaining = [cap]
    truncated = [False]
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []

    def _drain(stream: IO[bytes] | None, target: list[bytes]) -> None:
        if stream is None:
            return
        while True:
            chunk = stream.read(8192)
            if not chunk:
                break
            with lock:
                avail = remaining[0]
                if avail > 0:
                    take = chunk[:avail]
                    target.append(take)
                    remaining[0] -= len(take)
                    if len(take) < len(chunk):
                        truncated[0] = True
                else:
                    truncated[0] = True

    def _feed(pipe: IO[bytes] | None, payload: bytes) -> None:
        if pipe is None:
            return
        try:
            pipe.write(payload)
        except OSError:
            pass
        finally:
            with contextlib.suppress(OSError):
                pipe.close()

    with subprocess.Popen(
        list(argv),
        stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=dict(env),
        start_new_session=True,
    ) as proc:
        t_out = threading.Thread(target=_drain, args=(proc.stdout, out_chunks), daemon=True)
        t_err = threading.Thread(target=_drain, args=(proc.stderr, err_chunks), daemon=True)
        t_out.start()
        t_err.start()
        t_in: threading.Thread | None = None
        if stdin is not None and proc.stdin is not None:
            t_in = threading.Thread(target=_feed, args=(proc.stdin, stdin), daemon=True)
            t_in.start()
        timed_out = False
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(proc.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=_KILL_WAIT_SECONDS)
        except BaseException:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(proc.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=_KILL_WAIT_SECONDS)
            raise
        t_out.join(timeout=_KILL_WAIT_SECONDS)
        t_err.join(timeout=_KILL_WAIT_SECONDS)
        if t_in is not None:
            t_in.join(timeout=1.0)
        code: int | None = None if timed_out else proc.returncode
    return code, b"".join(out_chunks), b"".join(err_chunks), truncated[0]


def streaming_runner(
    argv: Sequence[str],
    env: Mapping[str, str],
    timeout: float,
    stdin: str | None,
    max_output_bytes: int,
) -> tuple[int | None, str, str, bool]:
    """``streaming_runner_bytes`` for a caller that gives text and reads text."""
    code, out, err, truncated = streaming_runner_bytes(
        argv, env, timeout, None if stdin is None else stdin.encode("utf-8"), max_output_bytes
    )
    return code, out.decode("utf-8", "replace"), err.decode("utf-8", "replace"), truncated


def pinned_ref(image: str) -> tuple[str, str]:
    """The digest-pinned reference ``image`` and its ``sha256:`` digest.

    ``name@sha256:<64 hex digits>`` and the bare ``sha256:<64 hex digits>`` are pinned;
    anything else — a bare name, a tag — raises :class:`ValueError` before any process
    runs, because a tag would silently change what is tested. A reference starting with
    ``-`` is refused the same way: ``docker`` would read it as an option, not an image.
    """
    if image.startswith("-"):
        raise ValueError(f"image {image!r} starts with '-' and would be read as a docker option")
    match = _PINNED.fullmatch(image)
    if match is None:
        raise ValueError(
            "image must be pinned by digest — 'name@sha256:<64 hex digits>' or"
            f" 'sha256:<64 hex digits>' — got {image!r}"
        )
    return image, match.group(1)


_pinned = pinned_ref


@dataclass(frozen=True)
class DockerLimits:
    """Optional container resource limits for DockerTestRunner (EV6b)."""

    cpus: float | None = None
    memory_mb: int | None = None
    pids: int | None = None


def _printed(*streams: object) -> str:
    """What a killed process had written to each of its streams, as text: bytes are
    decoded as the runners decode them, and a stream it wrote nothing to is left out."""
    parts = [
        stream.decode("utf-8", "replace") if isinstance(stream, bytes) else cast(str, stream)
        for stream in streams
        if stream
    ]
    return "\n".join(parts)


def _report_lines(log: str) -> str:
    """The log with a newline pushed before any report that would not start a line.

    pytest prints its progress dots without a trailing newline, so a report written
    straight after them arrives mid-line and the parser — which only tries a ``{``
    that starts a line — would never read it. Every ``{`` that begins a decodable
    report object (an object with a list ``tests``) mid-line gets its own line; a
    report already at a line start is left alone.
    """
    if "{" not in log:
        return log
    decoder = json.JSONDecoder()
    lines: list[str] = []
    for line in log.split("\n"):
        cuts: list[int] = []
        start = 0
        while True:
            index = line.find("{", start)
            if index < 0:
                break
            try:
                candidate, _end = decoder.raw_decode(line, index)
            except json.JSONDecodeError:
                start = index + 1
                continue
            if (
                index > 0
                and isinstance(candidate, dict)
                and isinstance(candidate.get("tests"), list)
            ):
                cuts.append(index)
            start = index + 1
        for cut in reversed(cuts):
            line = line[:cut] + "\n" + line[cut:]
        lines.append(line)
    return "\n".join(lines)


def cache_volume(source_id: str, path: str) -> str:
    """The name of the volume that keeps what the containers of the source ``source_id``
    keep at ``path``, a path in the container. Named for the source and for the path, by a
    digest of each: two sources, and two paths of one, keep nothing of each other's, and the
    name is one the daemon takes whatever the id and the path are made of."""
    return f"assay-cache-{_digest(source_id)}-{_digest(path)}"


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


class DockerTestRunner:
    """The :class:`~assay.collect.validation.TestRunner` for a prebuilt image: one
    ``docker run`` per call, no network, the tree mounted at ``/work``, the time box
    enforced by killing the container."""

    __test__: ClassVar[bool] = False  # the protocol's marker: never a pytest collection target

    def __init__(
        self,
        *,
        process: ProcessRunner = subprocess_runner,
        harden: bool = False,
        limits: DockerLimits | None = None,
        user: str = "host",
    ) -> None:
        self._process = process
        self._harden = harden
        self._limits = limits
        self._user = user
        self._volumes: dict[str, str] = {}  # a path in the container: the volume mounted there
        self._live: dict[int, str] = {}  # the container each thread making a run has going
        self._stopped: set[int] = set()  # the threads told to stop, until they are unstopped
        self._lock = threading.Lock()

    def mounting(self, volumes: Mapping[str, str]) -> DockerTestRunner:
        """A runner of its own that mounts, at each of ``volumes``' keys, a path in the
        container, the volume its value names: this one is as it was, and mounts what it
        mounted. The paths are as the loader admits them for ``environment.cache_volumes``:
        absolute, and neither the root nor under ``/work``, where the tree is mounted."""
        made = DockerTestRunner(
            process=self._process, harden=self._harden, limits=self._limits, user=self._user
        )
        made._volumes = {**self._volumes, **volumes}
        return made

    def limited(self, limits: DockerLimits) -> DockerTestRunner:
        """A runner of its own that runs every container under ``limits``: this one is as it
        was. Where ``limits`` names a processor count or a memory it stands over this runner's
        own, and where it names neither of them the runner's own stand, as the processes a
        container may have always do. The limits are the source's, as the loader admits them
        for ``environment.resources``."""
        own = self._limits or DockerLimits()
        made = DockerTestRunner(
            process=self._process,
            harden=self._harden,
            limits=DockerLimits(
                cpus=limits.cpus if limits.cpus is not None else own.cpus,
                memory_mb=limits.memory_mb if limits.memory_mb is not None else own.memory_mb,
                pids=own.pids,
            ),
            user=self._user,
        )
        made._volumes = dict(self._volumes)
        return made

    def run(
        self,
        image_digest: str,
        tree: Path,
        test_cmd: Sequence[str],
        timeout: timedelta,
        *,
        report_path: str | None = None,
        on_output: Callable[[str], None] | None = None,
    ) -> tuple[int, str]:
        """Run ``test_cmd`` once and return ``(exit_code, log)``.

        With a ``report_path``, the log is the text of that file in the container: the
        container is kept past the run for ``docker cp`` to read it back, then removed.
        A file the command did not write raises :class:`ReportFileMissing`. What the
        command printed is then not the log, so it is handed to ``on_output`` when one is
        given. A run over its time box raises :class:`RunnerTimeout` carrying what the
        command had printed.
        """
        ref, _digest = _pinned(image_digest)
        if not tree.is_absolute() or ":" in str(tree):
            # A relative tree becomes a docker named volume; a ':' breaks the mount spec.
            raise ValueError(f"tree {str(tree)!r} must be an absolute path without ':'")
        name = f"assay-{uuid.uuid4()}"
        argv = [
            "docker",
            "run",
            # A report file is read back from the container, which then has to outlive
            # the run; without one docker removes it as it exits.
            *(["--rm"] if report_path is None else []),
            "--network",
            "none",
            "--name",
            name,
        ]
        if self._harden:
            user_flag = f"{os.getuid()}:{os.getgid()}" if self._user == "host" else self._user
            pids = self._limits.pids if (self._limits and self._limits.pids) else 512
            argv.extend(
                [
                    "--user",
                    user_flag,
                    "--cap-drop",
                    "ALL",
                    "--security-opt",
                    "no-new-privileges",
                    "--pids-limit",
                    str(pids),
                    "--init",
                ]
            )
        if self._limits is not None:
            if self._limits.cpus is not None:
                argv.extend(["--cpus", str(self._limits.cpus)])
            if self._limits.memory_mb is not None:
                mem = f"{self._limits.memory_mb}m"
                argv.extend(["--memory", mem, "--memory-swap", mem])
            if self._limits.pids is not None and not self._harden:
                argv.extend(["--pids-limit", str(self._limits.pids)])
        for path, volume in sorted(self._volumes.items()):  # the source's caches, in place
            argv.extend(["-v", f"{volume}:{path}"])
        argv.extend(["-v", f"{tree}:/work", "-w", "/work", ref, *test_cmd])
        env = _child_env()
        if not self._claim(name):
            return 137, ""  # stopped before it began: as a container that was killed answers
        try:
            code, stdout, stderr = self._process(argv, env, timeout.total_seconds())
        except subprocess.TimeoutExpired as error:
            self._kill(name, env)
            raise RunnerTimeout(
                f"the test run went over its {timeout} time box; container {name} was killed",
                output=_printed(error.stdout, error.stderr),
            ) from None
        except OSError as error:
            raise RunnerInstallError(f"the docker CLI could not be started: {error}") from None
        except BaseException:
            self._kill(name, env)
            raise
        finally:
            self._release()
        if report_path is None:
            return code, _report_lines(stdout + "\n" + stderr)
        if on_output is not None:
            on_output(stdout + "\n" + stderr)
        try:
            if code == DOCKER_EXIT:
                return code, _report_lines(stdout + "\n" + stderr)
            return code, self._copy_out(name, report_path, code, stdout, stderr, env)
        finally:
            self._remove(name, env)

    def _claim(self, name: str) -> bool:
        """Note that the calling thread makes its run in the container ``name``: False when
        that thread was told to stop, so that it makes none."""
        with self._lock:
            if threading.get_ident() in self._stopped:
                return False
            self._live[threading.get_ident()] = name
            return True

    def _copy_out(
        self,
        name: str,
        path: str,
        exit_code: int,
        stdout: str,
        stderr: str,
        env: Mapping[str, str],
    ) -> str:
        """The text of the file ``path`` in the exited container ``name``.

        The container argument leads ``path``, so a path is never an option to the CLI.
        A copy the daemon refuses means the file is not there:
        :class:`ReportFileMissing`, carrying what the command answered.
        """
        try:
            code, stream, _ = self._process(
                ["docker", "cp", f"{name}:{path}", "-"], env, _COPY_TIMEOUT_SECONDS
            )
        except subprocess.TimeoutExpired:
            raise RunnerTimeout(
                f"the report file {path} was not read back within "
                f"{_COPY_TIMEOUT_SECONDS:g}s; container {name} was removed",
                output=stdout + "\n" + stderr,
            ) from None
        except OSError as error:
            raise RunnerInstallError(f"the docker CLI could not be started: {error}") from None
        if code != 0:
            raise ReportFileMissing(path, exit_code, _report_lines(stdout + "\n" + stderr))
        return stream[_TAR_HEADER_BYTES:].rstrip("\x00")

    def _release(self) -> None:
        """The calling thread's run has ended: its container is no longer one to stop."""
        with self._lock:
            self._live.pop(threading.get_ident())  # claimed before the run, by this thread

    def _remove(self, name: str, env: Mapping[str, str]) -> None:
        """``docker rm -f`` the named container, best effort: the cleanup is not allowed
        to lose the answer of the run it follows."""
        try:
            self._process(["docker", "rm", "-f", name], env, _KILL_TIMEOUT_SECONDS)
        except Exception:  # noqa: BLE001 - whatever the cleanup raised, the answer stands
            pass

    def stop(self, thread: int) -> None:
        """End the run ``thread`` is making, if it is making one, and let it start none until
        :meth:`unstop`. The container is killed as often as it takes for the run to end —
        fifty times at most: one the run had not started when it was stopped is caught by
        the next."""
        with self._lock:
            self._stopped.add(thread)
        for _ in range(50):
            with self._lock:
                name = self._live.get(thread)
            if name is None:
                return
            self._kill(name, _child_env())

    def _kill(self, name: str, env: Mapping[str, str]) -> None:
        """``docker kill`` then ``docker rm -f`` the named container, best effort: no
        failure of the cleanup — a second Ctrl-C, any exception — is raised on top of
        the error that got us here; the original is what surfaces."""
        for argv in (["docker", "kill", name], ["docker", "rm", "-f", name]):
            with contextlib.suppress(BaseException):
                self._process(argv, env, _KILL_TIMEOUT_SECONDS)

    def unstop(self, thread: int) -> None:
        """Let ``thread`` make runs again."""
        with self._lock:
            self._stopped.discard(thread)


def _inspect_digests(stdout: str, ref: str) -> frozenset[str]:
    """Every ``sha256:`` digest the inspect record reports: its ``Id`` and ``RepoDigests``.

    Output that is not a readable image record raises :class:`RunnerInstallError`: an
    inspect that answers nothing usable cannot confirm the digest.
    """
    try:
        records = json.loads(stdout)
    except json.JSONDecodeError as error:
        raise RunnerInstallError(
            f"docker image inspect {ref} printed a record that is not JSON: {error}"
        ) from None
    digests: set[str] = set()
    if isinstance(records, list):
        for record in records:
            if not isinstance(record, dict):
                continue
            ident = record.get("Id")
            if isinstance(ident, str):
                digests.add(ident)
            repo_digests = record.get("RepoDigests")
            if isinstance(repo_digests, list):
                for entry in repo_digests:
                    if isinstance(entry, str):
                        digests.add(entry.rpartition("@")[2])
    if not digests:
        raise RunnerInstallError(f"docker image inspect {ref} printed no readable image record")
    return frozenset(digests)


def resolve_image_digest(image: str, *, process: ProcessRunner = subprocess_runner) -> str:
    """The ``sha256:`` digest of a configured ``environment.image``, for
    ``EnvironmentRef.image_digest``: refused before any process runs unless the image
    is pinned by digest, and refused unless :command:`docker image inspect` reports
    that digest back."""
    ref, digest = _pinned(image)
    try:
        code, stdout, stderr = process(
            ["docker", "image", "inspect", ref], _child_env(), INSPECT_TIMEOUT_SECONDS
        )
    except OSError as error:
        raise RunnerInstallError(f"the docker CLI could not be started: {error}") from None
    except subprocess.TimeoutExpired:
        raise RunnerInstallError(f"docker image inspect {ref} went over its time box") from None
    if code != 0:
        raise RunnerInstallError(
            f"docker image inspect {ref} failed (exit {code}): {(stderr or '').strip()}"
        )
    reported = _inspect_digests(stdout, ref)
    if digest not in reported:
        raise RunnerInstallError(
            f"docker image inspect {ref} does not report {digest}: it reports {sorted(reported)}"
        )
    return digest


def build_image(
    dockerfile: Path,
    context: Path,
    tag: str,
    *,
    mirror: str = "",
    process: ProcessRunner = subprocess_runner,
    secrets: Sequence[str] = (),
) -> str:
    """Build ``tag`` from ``dockerfile`` in ``context`` and pin the result by digest.

    The build is one ``docker build --file <dockerfile> --tag <tag> <context>`` through
    ``process`` with the scrubbed child environment — build arguments and secrets are
    never put in argv, and the CLI sees none of the caller's environment beyond the
    docker variables — followed by one ``docker image inspect`` of the tag. ``mirror``,
    when named, reaches the build as ``--build-arg ASSAY_MIRROR=<mirror>`` placed before
    ``--file``: an internal mirror prefix is not a secret (the loader refuses one with
    userinfo), and it is the one build argument a build is ever given. The returned
    digest is the record's ``Id`` pushed through the same pin check
    :func:`resolve_image_digest` pins configured images with, so the caller holds
    ``sha256:`` and never the mutable tag.

    A build that fails, runs over its time box, or cannot start raises
    :class:`RunnerInstallError`, whose message carries the tail of the merged build log
    — the last 40 lines, and at most the last 4096 characters — scrubbed of
    ``secrets``: enough to say why the build failed, never the whole log, never a
    credential. An inspect that fails or answers no readable ``Id`` raises it too.
    """
    argv = ["docker", "build"]
    if mirror:
        argv.extend(["--build-arg", f"ASSAY_MIRROR={mirror}"])
    argv.extend(["--file", str(dockerfile), "--tag", tag, str(context)])
    try:
        code, stdout, stderr = process(
            argv,
            _child_env(),
            _BUILD_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        raise RunnerInstallError(f"docker build {tag} went over its time box") from None
    except OSError as error:
        raise RunnerInstallError(f"the docker CLI could not be started: {error}") from None
    if code != 0:
        tail = scrub(_log_tail(stdout + "\n" + stderr), secrets)
        raise RunnerInstallError(f"docker build {tag} failed (exit {code}); log tail:\n{tail}")
    try:
        code, stdout, stderr = process(
            ["docker", "image", "inspect", tag], _child_env(), INSPECT_TIMEOUT_SECONDS
        )
    except subprocess.TimeoutExpired:
        raise RunnerInstallError(f"docker image inspect {tag} went over its time box") from None
    except OSError as error:
        raise RunnerInstallError(f"the docker CLI could not be started: {error}") from None
    if code != 0:
        raise RunnerInstallError(
            f"docker image inspect {tag} failed (exit {code}): {(stderr or '').strip()}"
        )
    ident = _inspect_id(stdout, tag)
    try:  # the read-back Id must survive the same pin a configured image is pinned by
        _, digest = _pinned(ident)
    except ValueError as error:
        raise RunnerInstallError(f"docker image inspect {tag} pins nothing: {error}") from None
    return digest


def _inspect_id(stdout: str, ref: str) -> str:
    """The ``Id`` of the inspected image: the identity the build is pinned by.

    Output that is not a readable image record, or a record that names no ``Id``,
    raises :class:`RunnerInstallError`: an inspect that answers nothing usable cannot
    pin the build.
    """
    try:
        records = json.loads(stdout)
    except json.JSONDecodeError as error:
        raise RunnerInstallError(
            f"docker image inspect {ref} printed a record that is not JSON: {error}"
        ) from None
    if isinstance(records, list):
        for record in records:
            if not isinstance(record, dict):
                continue
            ident = record.get("Id")
            if isinstance(ident, str) and ident:
                return ident
    raise RunnerInstallError(f"docker image inspect {ref} printed no image Id")


def _log_tail(text: str) -> str:
    """The tail of a merged build log: the last 40 lines, and at most the last 4096
    characters of those."""
    lines = text.strip("\n").split("\n")[-_LOG_TAIL_LINES:]
    return "\n".join(lines)[-_LOG_TAIL_CHARACTERS:]


# --- the install overlay's own calls (COLLECTOR 5.4, reuse before rebuild) ----------


def overlay_install(
    image_digest: str,
    tree: Path,
    command: Sequence[str],
    *,
    timeout: timedelta,
    process: ProcessRunner = subprocess_runner,
    secrets: Sequence[str] = (),
) -> str:
    """Install ``command`` in a container of ``image_digest`` over the tree at ``tree``
    and answer the digest of the image the committed container made.

    One ``docker create`` of the image *by digest* — the tree mounted at ``/work``, the
    command words as written, the scrubbed child environment, no credential, the network
    the image's build had (an install step needs it) — then one ``docker start -a`` under
    ``timeout``. A container that exits 0 is committed under a tag of this call's own and
    the tag's ``Id`` is pinned through the check every image is pinned by: that digest is
    what the candidate's validation runs in and its record pins. The tag is unique to
    this call, so two overlays of one source running beside each other each read their
    own commit back, and it is removed after the read, so the tags a run leaves behind
    are none. The container is removed on every exit, a raise included; no failure of
    the removal replaces the error that got us here. A non-zero exit, a time box
    overrun, a container that cannot start, and a commit or an inspect that fails raise
    :class:`RunnerInstallError` — the cheap path failing — whose message carries the
    tail of what was printed, the last 40 lines and at most the last 4096 characters,
    scrubbed of ``secrets``."""
    ref, _digest = _pinned(image_digest)
    if not tree.is_absolute() or ":" in str(tree):
        # A relative tree becomes a docker named volume; a ':' breaks the mount spec.
        raise ValueError(f"tree {str(tree)!r} must be an absolute path without ':'")
    name = f"assay-{uuid.uuid4()}"
    tag = f"assay-overlay-{uuid.uuid4().hex[:12]}"
    env = _child_env()
    try:
        _overlay_step(
            process,
            env,
            secrets,
            [
                "docker",
                "create",
                "--name",
                name,
                "-v",
                f"{tree}:/work",
                "-w",
                "/work",
                ref,
                *command,
            ],
            _CREATE_TIMEOUT_SECONDS,
            f"create {name}",
        )
        _overlay_step(
            process,
            env,
            secrets,
            ["docker", "start", "-a", name],
            timeout.total_seconds(),
            f"start {name}",
        )
        _overlay_step(
            process,
            env,
            secrets,
            ["docker", "commit", name, tag],
            _COMMIT_TIMEOUT_SECONDS,
            f"commit {tag}",
        )
        _code, stdout, _stderr = _overlay_step(
            process,
            env,
            secrets,
            ["docker", "image", "inspect", tag],
            INSPECT_TIMEOUT_SECONDS,
            f"image inspect {tag}",
        )
        ident = _inspect_id(stdout, tag)
        try:  # the read-back Id must survive the same pin a configured image is pinned by
            _, digest = _pinned(ident)
        except ValueError as error:
            raise RunnerInstallError(f"docker image inspect {tag} pins nothing: {error}") from None
        return digest
    finally:
        _remove_quietly(process, name, env)
        _untag_quietly(process, tag, env)


def _untag_quietly(process: ProcessRunner, tag: str, env: Mapping[str, str]) -> None:
    """``docker rmi`` the tag this call committed under, best effort: the digest is
    what was kept, and no failure of the cleanup is a second error on top of the one
    that got us here."""
    try:
        process(["docker", "rmi", tag], env, _KILL_TIMEOUT_SECONDS)
    except Exception:  # noqa: BLE001 - whatever the cleanup raised, the answer stands
        pass


# An overlay's create and inspect are quick, its commit writes the tree as a layer, and
# its removal follows the runner's own box.
_CREATE_TIMEOUT_SECONDS = 60.0
_COMMIT_TIMEOUT_SECONDS = _BUILD_TIMEOUT_SECONDS


def _overlay_step(
    process: ProcessRunner,
    env: Mapping[str, str],
    secrets: Sequence[str],
    argv: Sequence[str],
    timeout: float,
    what: str,
) -> tuple[int, str, str]:
    """One docker call of an overlay. A call that cannot run, runs past its box or exits
    non-zero raises :class:`RunnerInstallError` — the cheap path failing — whose message
    carries the scrubbed tail of what was printed."""
    try:
        code, stdout, stderr = process(argv, env, timeout)
    except subprocess.TimeoutExpired as error:
        tail = scrub(_log_tail(_printed(error.stdout, error.stderr)), secrets)
        raise RunnerInstallError(
            f"docker {what} went over its time box; log tail:\n{tail}"
        ) from None
    except OSError as error:
        raise RunnerInstallError(f"the docker CLI could not be started: {error}") from None
    if code != 0:
        tail = scrub(_log_tail(stdout + "\n" + stderr), secrets)
        raise RunnerInstallError(f"docker {what} failed (exit {code}); log tail:\n{tail}")
    return code, stdout, stderr


def _remove_quietly(process: ProcessRunner, name: str, env: Mapping[str, str]) -> None:
    """``docker rm -f`` the named container, best effort: no failure of the cleanup is a
    second error on top of the one that got us here."""
    try:
        process(["docker", "rm", "-f", name], env, _KILL_TIMEOUT_SECONDS)
    except Exception:  # noqa: BLE001 - whatever the cleanup raised, the answer stands
        pass


def freeze_output(
    image_digest: str,
    tree: Path,
    command: Sequence[str],
    *,
    timeout: timedelta,
    process: ProcessRunner = subprocess_runner,
    secrets: Sequence[str] = (),
) -> tuple[int, str]:
    """Run the freeze command (COLLECTOR 5.4, freeze and mirror) in one container of
    ``image_digest`` over the tree at ``tree`` — created and started attached exactly as
    an overlay's is, under ``timeout`` — and answer the command's exit code and what it
    printed on stdout. The freeze failing is data, not an error: a container that cannot
    start or one that runs past its box answers a non-zero code and what was printed, and
    no exception leaves this call. The container is removed on every exit."""
    ref, _digest = _pinned(image_digest)
    if not tree.is_absolute() or ":" in str(tree):
        raise ValueError(f"tree {str(tree)!r} must be an absolute path without ':'")
    name = f"assay-{uuid.uuid4()}"
    env = _child_env()
    try:
        _overlay_step(
            process,
            env,
            secrets,
            [
                "docker",
                "create",
                "--name",
                name,
                "-v",
                f"{tree}:/work",
                "-w",
                "/work",
                ref,
                *command,
            ],
            _CREATE_TIMEOUT_SECONDS,
            f"create {name}",
        )
        try:
            code, stdout, _stderr = process(
                ["docker", "start", "-a", name], env, timeout.total_seconds()
            )
            return code, stdout
        except subprocess.TimeoutExpired as error:
            return 124, _printed(error.stdout, error.stderr)
        except OSError:
            return 1, ""
    except RunnerInstallError:
        return 1, ""
    finally:
        _remove_quietly(process, name, env)


def image_present(digest: str, *, process: ProcessRunner = subprocess_runner) -> bool:
    """Whether the daemon holds the image ``digest``: one ``docker image inspect`` of
    the digest, whose record must name an image — a pruned image reads as absent, as do
    an inspect that cannot run and one that answers nothing readable."""
    try:
        code, stdout, _stderr = process(
            ["docker", "image", "inspect", digest], _child_env(), INSPECT_TIMEOUT_SECONDS
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if code != 0:
        return False
    try:
        _inspect_digests(stdout, digest)
    except RunnerInstallError:
        return False
    return True
