"""The task image given what a sandbox needs in it, on the Docker the gateway uses (EV19).

A sandbox has no mounts, and under the strict policy its root is read-only. So ``/work``,
``/assay/in`` and ``/opt/harness``, which the Docker backend gets from its mounts, have to be
in the image the sandbox is made from. One layer puts them there and does nothing else.

A bare digest cannot follow ``FROM``: BuildKit reads ``sha256:<digest>`` as a repository named
``sha256``, and refuses a bare 64-hex string outright. The eval harness names a task image by
bare digest. So the task image is tagged under a name of the harness's own first, and the
layer is built from the tag. The tag is the task image's own digest, and can name nothing but
an image the Docker already has.

What comes out is used by its ID. The gateway, asked for no image at all, made a sandbox from
something else (seen on 5 Dec 2026), so an ID the build did not say is refused.
"""

from __future__ import annotations

import re
import tempfile
from pathlib import Path

from assay.docker import (
    INSPECT_TIMEOUT_SECONDS,
    ProcessRunner,
    docker_child_env,
    pinned_ref,
    subprocess_runner,
)
from assay.eval.sandbox.base import SandboxError, docker_call

_LAYER = "RUN mkdir -p /work /assay/in /opt/harness && chmod 0777 /work /assay/in /opt/harness"
# Changed whenever the layer is, so that an image made before is not mistaken for one of now.
_RECIPE = 1
_BUILD_TIMEOUT = 30 * 60.0
_ID = re.compile(r"sha256:[0-9a-f]{64}")


class TaskImages:
    """The images sandboxes are made from: the task image with the layer on it, made once each."""

    def __init__(self, docker: ProcessRunner = subprocess_runner) -> None:
        self._docker = docker
        self._made: dict[str, str] = {}

    def with_layer(self, image: str) -> str:
        """The task image ``image`` with the layer on it: its ID, for ``sandbox create --from``."""
        try:
            ref, digest = pinned_ref(image)
        except ValueError as error:
            raise SandboxError(str(error)) from None
        if digest not in self._made:
            self._made[digest] = self._build(ref, digest)
        return self._made[digest]

    def _build(self, ref: str, digest: str) -> str:
        """The image for a task image: as a run before kept it, or as it is made now.

        It is kept under a tag that names the task image's digest, so a later run finds it
        with one inspect and builds nothing.
        """
        tag = f"assay-task:v{_RECIPE}-{digest[7:31]}"
        kept = self._kept(tag)
        return kept if kept is not None else self._make(ref, digest, tag)

    def _kept(self, tag: str) -> str | None:
        """The ID of the image kept under ``tag``, or None. Asked, not demanded: that it is
        not there is the answer."""
        code, out, _ = docker_call(
            self._docker,
            ["docker", "image", "inspect", "--format", "{{.Id}}", tag],
            docker_child_env(),
            "look for the task image with its layer",
            INSPECT_TIMEOUT_SECONDS,
        )
        found = _ID.fullmatch(out.strip()) if code == 0 else None
        return None if found is None else found.group()

    def _make(self, ref: str, digest: str, tag: str) -> str:
        """Tag the task image under a name of the harness's and build the layer on it."""
        base = f"assay-task-base:{digest[7:]}"
        with tempfile.TemporaryDirectory(prefix="assay-image-") as scratch:
            root = Path(scratch)
            dockerfile, context, said = root / "Dockerfile", root / "context", root / "id"
            context.mkdir()
            dockerfile.write_text(f"FROM {base}\n{_LAYER}\n", encoding="utf-8")
            self._call(["docker", "tag", ref, base], "tag the task image")
            # The context is empty: nothing of the host's but the Dockerfile goes into the build.
            self._call(
                [
                    "docker",
                    "build",
                    "--iidfile",
                    str(said),
                    "-t",
                    tag,
                    "-f",
                    str(dockerfile),
                    str(context),
                ],
                "build the task image's layer",
                _BUILD_TIMEOUT,
            )
            built = (
                _ID.fullmatch(said.read_text(encoding="utf-8").strip()) if said.exists() else None
            )
        if built is None:
            raise SandboxError(
                "docker did not say which image it built, so no sandbox is made from it"
            )
        return built.group()

    def _call(self, argv: list[str], what: str, seconds: float = INSPECT_TIMEOUT_SECONDS) -> str:
        """One docker CLI call that has to succeed: its stdout, or the sandbox's refusal."""
        code, out, err = docker_call(self._docker, argv, docker_child_env(), what, seconds)
        if code != 0:
            raise SandboxError(f"cannot {what}: {err.strip()[:200]}")
        return out
