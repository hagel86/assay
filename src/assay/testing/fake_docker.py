"""A scripted docker CLI for tests of code that builds, inspects or overlays images.

``FakeDocker`` is a :class:`assay.docker.ProcessRunner`: it records every call and
answers per docker subcommand — ``build`` from ``build_results``, ``image inspect``
from ``inspect_results``, and the overlay's ``create``, ``start``, ``commit`` and
``rm`` from their own lists — so a test scripts the daemon's answers without a daemon.
A call past its script's end, or a subcommand nothing was scripted for, fails loudly,
so a test sees any docker call it did not script. ``on_call`` maps a subcommand to a
hook run as its call is answered: a test of code that mounts a tree scripts what a
container would have written into it.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

DIGEST = "sha256:" + "d0e5" * 16
OTHER = "sha256:" + "ee07" * 16


@dataclass(frozen=True)
class DockerCall:
    """One docker CLI call the code under test made: its argv, env and time box."""

    argv: tuple[str, ...]
    env: dict[str, str]
    timeout: float


def inspect_record(image_id: str) -> str:
    """The ``docker image inspect`` stdout for one image: a record naming its ``Id``."""
    return json.dumps([{"Id": image_id, "RepoDigests": []}])


def _answer(
    script: list[tuple[int, str, str] | BaseException], argv: Sequence[str]
) -> tuple[int, str, str]:
    if not script:
        raise AssertionError(f"the fake docker was called past its script: {list(argv)}")
    item = script.pop(0)
    if isinstance(item, BaseException):
        raise item
    return item


class FakeDocker:
    """A scripted ``ProcessRunner`` for the docker CLI.

    Script items are ``(code, stdout, stderr)`` answers or exceptions to raise.
    ``build_results`` answers ``docker build`` calls in order, ``inspect_results``
    ``docker image inspect`` calls in order — by default one successful inspect whose
    record names :data:`DIGEST` — and ``create_results``, ``start_results``,
    ``commit_results`` and ``rm_results`` the overlay's calls, in order, each empty by
    default so an unscripted overlay call fails loudly. ``on_call`` maps a subcommand to
    a hook run with the recorded call as it is answered, before the answer comes back.
    """

    __test__ = False

    def __init__(
        self,
        *,
        build_results: Sequence[tuple[int, str, str] | BaseException] = ((0, "", ""),),
        inspect_results: Sequence[tuple[int, str, str] | BaseException] | None = None,
        inspect_id: str = DIGEST,
        create_results: Sequence[tuple[int, str, str] | BaseException] = (),
        start_results: Sequence[tuple[int, str, str] | BaseException] = (),
        commit_results: Sequence[tuple[int, str, str] | BaseException] = (),
        rm_results: Sequence[tuple[int, str, str] | BaseException] = (),
        on_call: Mapping[str, Callable[[DockerCall], None]] | None = None,
    ) -> None:
        self._build = list(build_results)
        default = [(0, inspect_record(inspect_id), "")]
        self._inspect: list[tuple[int, str, str] | BaseException] = list(
            default if inspect_results is None else inspect_results
        )
        self._create = list(create_results)
        self._start = list(start_results)
        self._commit = list(commit_results)
        self._rm = list(rm_results)
        self._on_call = dict(on_call) if on_call else {}
        self.calls: list[DockerCall] = []

    def __call__(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> tuple[int, str, str]:
        head = argv[1] if len(argv) > 1 else ""
        call = DockerCall(tuple(argv), dict(env), timeout)
        self.calls.append(call)
        hook = self._on_call.get(head)
        if hook is not None:
            hook(call)
        if head == "build":
            return _answer(self._build, argv)
        if head == "image":
            return _answer(self._inspect, argv)
        if head == "create":
            return _answer(self._create, argv)
        if head == "start":
            return _answer(self._start, argv)
        if head == "commit":
            return _answer(self._commit, argv)
        if head == "rm":
            return _answer(self._rm, argv)
        raise AssertionError(f"the fake docker was called with an unscripted command: {list(argv)}")
