"""The image an OpenShell sandbox is made from: the task image given the three directories a
trial needs (EV19). On the docker CLI's double, which says what it was asked and writes what
a build would.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

from assay.eval.sandbox.base import SandboxError
from assay.eval.sandbox.openshell_image import TaskImages

_DIGEST = "sha256:" + "a" * 64
_MADE = "sha256:" + "b" * 64
_BASE_TAG = "assay-task-base:" + "a" * 64
_TASK_TAG = "assay-task:v1-" + "a" * 24
_LAYER = "RUN mkdir -p /work /assay/in /opt/harness && chmod 0777 /work /assay/in /opt/harness"


class _Docker:
    """The docker the gateway uses: it tags, it builds, and it says what an image's ID is.

    What a build was given is taken at the call, as a build takes it: the Dockerfile's text
    and what the context held. Both are gone from the host when the call returns.
    """

    def __init__(self, *, known: bool = False, built: str = _MADE, fail: str = "") -> None:
        self.calls: list[list[str]] = []
        self.dockerfiles: list[str] = []
        self.contexts: list[list[str]] = []
        self.known = known
        self.built = built
        self.fail = fail

    def __call__(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> tuple[int, str, str]:
        self.calls.append(list(argv))
        said = "Error response from daemon: No such image"
        if argv[1] == self.fail:
            return (1, "", said)
        if argv[1] == "image":
            return (0, _MADE + "\n", "") if self.known else (1, "", said)
        if argv[1] == "build":
            Path(argv[argv.index("--iidfile") + 1]).write_text(self.built + "\n", encoding="utf-8")
            self.dockerfiles.append(Path(argv[argv.index("-f") + 1]).read_text(encoding="utf-8"))
            self.contexts.append(sorted(path.name for path in Path(argv[-1]).iterdir()))
        return (0, "", "")


def test_a_task_image_is_given_the_layer_and_the_sandbox_s_image_is_what_that_came_to() -> None:
    docker = _Docker()
    images = TaskImages(docker)
    made = images.with_layer(_DIGEST)
    assert made == _MADE
    # Nothing made before: the task image is tagged under a name of the harness's, since a
    # bare digest cannot follow FROM, and the layer is built from that.
    assert [call[:2] for call in docker.calls] == [
        ["docker", "image"],
        ["docker", "tag"],
        ["docker", "build"],
    ]
    assert docker.calls[0][-1] == _TASK_TAG
    assert docker.calls[1] == ["docker", "tag", _DIGEST, _BASE_TAG]
    built = docker.calls[2]
    assert docker.dockerfiles == [f"FROM {_BASE_TAG}\n{_LAYER}\n"]
    assert built[built.index("-t") + 1] == _TASK_TAG
    # The context is empty: nothing of the host's but the Dockerfile goes into the build.
    assert docker.contexts == [[]]
    # Asked for the same task image again, what was made is what it gets, with no call.
    docker.calls.clear()
    assert images.with_layer(_DIGEST) == _MADE
    assert docker.calls == []


def test_an_image_made_before_is_used_and_nothing_is_tagged_or_built() -> None:
    docker = _Docker(known=True)
    assert TaskImages(docker).with_layer("python@" + _DIGEST) == _MADE
    assert docker.calls == [["docker", "image", "inspect", "--format", "{{.Id}}", _TASK_TAG]]


def test_a_build_that_does_not_say_an_image_s_id_is_the_sandbox_s_error_and_is_not_kept() -> None:
    # Seen on the real gateway: asked for no image at all, it made a sandbox from something.
    docker = _Docker(built="")
    images = TaskImages(docker)
    for _ in range(2):
        with pytest.raises(SandboxError, match="did not say which image it built"):
            images.with_layer(_DIGEST)
    assert [call[1] for call in docker.calls].count("build") == 2


def test_what_docker_refuses_and_what_is_not_pinned_are_the_sandbox_s_errors() -> None:
    with pytest.raises(SandboxError, match="pinned by digest"):
        TaskImages(_Docker()).with_layer("python:3.12-slim")
    # The task image is not known to the Docker the gateway uses.
    docker = _Docker(fail="tag")
    with pytest.raises(SandboxError, match="cannot tag the task image: .*No such image"):
        TaskImages(docker).with_layer(_DIGEST)
