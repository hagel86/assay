"""The task image given what a sandbox needs in it, on the Docker the gateway uses (EV19)."""

from __future__ import annotations

from assay.docker import ProcessRunner, subprocess_runner


class TaskImages:
    """The images sandboxes are made from, one per task image."""

    def __init__(self, docker: ProcessRunner = subprocess_runner) -> None:
        self._docker = docker

    def with_layer(self, image: str) -> str:
        """The task image with the layer on it, by its ID."""
        raise NotImplementedError
