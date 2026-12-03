"""Registry of SandboxBackend implementations (EV6a)."""

from __future__ import annotations

from collections.abc import Callable

from assay.config.errors import ConfigError
from assay.eval.sandbox.base import BackendUnsupported, SandboxBackend

BackendFactory = Callable[[], SandboxBackend]


def _unimplemented_docker() -> SandboxBackend:
    raise BackendUnsupported("docker backend is implemented in EV6b/EV6c")


_BACKENDS: dict[str, BackendFactory] = {"docker": _unimplemented_docker}


def register_backend(name: str, factory: BackendFactory) -> None:
    """Register a sandbox backend factory by name."""
    _BACKENDS[name] = factory


def backend_for(name: str) -> SandboxBackend:
    """Instantiate the registered sandbox backend for ``name`` or raise ConfigError."""
    factory = _BACKENDS.get(name)
    if factory is None:
        raise ConfigError([f"sandbox.backend: unknown backend {name!r}"])
    return factory()
