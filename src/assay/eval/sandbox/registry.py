"""Registry of SandboxBackend implementations (EV6a, EV6c, EV14b)."""

from __future__ import annotations

from collections.abc import Callable

from assay.config.errors import ConfigError
from assay.eval.sandbox.base import SandboxBackend
from assay.eval.sandbox.docker_backend import DockerBackend
from assay.eval.sandbox.openshell_backend import OpenShellBackend, cli_runner
from assay.eval.types import EvalConfig

# A backend is built from the run's config: some of what it serves is said there and
# nowhere else, such as which upstreams a credential's traffic goes to.
BackendFactory = Callable[[EvalConfig], SandboxBackend]


def _docker(config: EvalConfig) -> SandboxBackend:
    """The Docker backend: the upstreams and the gateway's image the config names."""
    return DockerBackend(
        upstreams=config.gateway.upstreams, gateway_image=config.sandbox.gateway_image
    )


def _openshell(config: EvalConfig) -> SandboxBackend:
    """The OpenShell backend: the CLI the config names, in its workspace. Every sandbox it
    makes is named for the run once the run says which one it is (``start_run``)."""
    opened = config.sandbox.openshell
    return OpenShellBackend(cli=cli_runner(opened.binary, opened.workspace))


_BACKENDS: dict[str, BackendFactory] = {"docker": _docker, "openshell": _openshell}


def register_backend(name: str, factory: BackendFactory) -> None:
    """Register a sandbox backend factory by name."""
    _BACKENDS[name] = factory


def backend_for(name: str, config: EvalConfig) -> SandboxBackend:
    """Instantiate the registered sandbox backend for ``name`` or raise ConfigError."""
    factory = _BACKENDS.get(name)
    if factory is None:
        raise ConfigError([f"sandbox.backend: unknown backend {name!r}"])
    return factory(config)
