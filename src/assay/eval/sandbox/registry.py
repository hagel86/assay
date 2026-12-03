"""Registry of SandboxBackend implementations (EV6a)."""

from __future__ import annotations

from collections.abc import Callable

from assay.eval.sandbox.base import SandboxBackend

BackendFactory = Callable[[], SandboxBackend]


def register_backend(name: str, factory: BackendFactory) -> None:
    raise NotImplementedError


def backend_for(name: str) -> SandboxBackend:
    raise NotImplementedError
