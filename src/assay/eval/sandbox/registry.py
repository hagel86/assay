"""Registry of SandboxBackend implementations (EV6a, EV6c)."""

from __future__ import annotations

from collections.abc import Callable

from assay.config.errors import ConfigError
from assay.eval.sandbox.base import SandboxBackend
from assay.eval.sandbox.docker_backend import DockerBackend
from assay.eval.types import EvalConfig

BackendFactory = Callable[[], SandboxBackend]

_BACKENDS: dict[str, BackendFactory] = {"docker": DockerBackend}


def register_backend(name: str, factory: BackendFactory) -> None:
    """Register a sandbox backend factory by name."""
    _BACKENDS[name] = factory


def backend_for(name: str, config: EvalConfig | None = None) -> SandboxBackend:
    """Instantiate the registered sandbox backend for ``name`` or raise ConfigError."""
    _ = config
    factory = _BACKENDS.get(name)
    if factory is None:
        raise ConfigError([f"sandbox.backend: unknown backend {name!r}"])
    return factory()
