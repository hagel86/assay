"""The limits ``environment.resources`` gives the test containers the collector starts for a
source: the processor count and the memory its validations run under."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, TypeVar

from assay.config.errors import ConfigError
from assay.config.resources import cpus_of, mib_of
from assay.docker import DockerLimits

if TYPE_CHECKING:
    from assay.config.schema import Resources, SourceConfig

_R = TypeVar("_R")


def limits_of(resources: Resources) -> DockerLimits | None:
    """The limits ``resources`` names: the processors of its ``cpu`` and the memory of its
    ``memory`` in MiB, each where it names one. None where it names neither, as the containers
    then run with no limit, as they always did. The texts are as the loader admits them."""
    cpus = None if resources.cpu is None else cpus_of(resources.cpu)
    memory = None if resources.memory is None else mib_of(resources.memory)
    if cpus is None and memory is None:
        return None
    return DockerLimits(cpus=cpus, memory_mb=memory)


def with_limits(runner: _R, source: SourceConfig) -> _R:
    """``runner`` with the limits the source's environment names (``environment.resources``):
    every test container the collector starts for the source runs under them. As it was, where
    the source names none. A source that names either needs a runner that can be given limits:
    under any other the setting would stand for nothing and no run would say so, so it is a
    config error, raised before the lease is taken."""
    limits = limits_of(source.environment.resources)
    if limits is None:
        return runner
    giver: Callable[[DockerLimits], _R] | None = getattr(runner, "limited", None)
    if giver is None:
        raise ConfigError(
            [f"sources[{source.id}].environment.resources: the test runner cannot be given limits"]
        )
    return giver(limits)
