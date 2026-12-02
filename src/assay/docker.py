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
  :class:`~assay.collect.validation.RunnerTimeout`. The kill is best effort: a kill
  that fails is not a second error on top of the timeout.
- **The report starts a line.** The parser (:mod:`assay.parsers.pytest_json`) reads a
  pytest-json report only where ``{`` is the first character of a line, and pytest
  prints its progress dots without a trailing newline — a report written straight
  after them is lost. The returned log is stdout and stderr joined with a newline
  between them, and a newline is pushed in before any text that decodes as a report
  but would not start a line (:func:`_report_lines`), so a report the container prints
  reaches the parser at a line start.

A docker CLI that cannot be started, an inspect that fails, and an inspect whose
output is not a readable image record raise
:class:`~assay.collect.validation.RunnerInstallError`; docker's own exit code —
including 125, which the validation reads as an install failure — is returned as it
is. :func:`resolve_image_digest` turns a configured ``environment.image`` into the
``sha256:`` digest a catalog ``EnvironmentRef.image_digest`` stores, checking that the
daemon really holds that digest.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import timedelta
from pathlib import Path
from typing import Protocol

__all__ = ["DockerTestRunner", "ProcessRunner", "resolve_image_digest", "subprocess_runner"]


def subprocess_runner(
    argv: Sequence[str], env: Mapping[str, str], timeout: float
) -> tuple[int, str, str]:
    """The default :class:`ProcessRunner`: run ``argv`` with ``env`` over ``subprocess``,
    capture both streams as text, and kill the whole process group when ``timeout``
    seconds pass, re-raising :class:`subprocess.TimeoutExpired`."""
    raise NotImplementedError


class ProcessRunner(Protocol):
    """One docker CLI call: ``(argv, env, timeout seconds)`` -> ``(code, stdout, stderr)``.

    A call that outlives ``timeout`` raises :class:`subprocess.TimeoutExpired`; one that
    cannot start the process at all raises :class:`OSError`.
    """

    def __call__(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> tuple[int, str, str]: ...


class DockerTestRunner:
    """The :class:`~assay.collect.validation.TestRunner` for a prebuilt image: one
    ``docker run`` per call, no network, the tree mounted at ``/work``, the time box
    enforced by killing the container."""

    def __init__(self, *, process: ProcessRunner = subprocess_runner) -> None:
        raise NotImplementedError

    def run(
        self, image_digest: str, tree: Path, test_cmd: Sequence[str], timeout: timedelta
    ) -> tuple[int, str]:
        raise NotImplementedError


def resolve_image_digest(image: str, *, process: ProcessRunner = subprocess_runner) -> str:
    """The ``sha256:`` digest of a configured ``environment.image``, for
    ``EnvironmentRef.image_digest``: refused before any process runs unless the image
    is pinned by digest, and refused unless :command:`docker image inspect` reports
    that digest back."""
    raise NotImplementedError
