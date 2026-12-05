"""The gateway container: what it is told, the call that makes it, and its session as the
harness reads it (EV14b, option B).

The gateway used to run in the harness process, on the trial network's bridge address. That
address belongs to the host only where the Docker daemon is the host's own. Where the daemon
runs in a virtual machine it cannot be bound, and no trial with a credential could run. It
runs now in a stock Python image, in a container attached to the trial's internal network and
to one network of its own that has a way out.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from assay.eval.gateway import GatewayDenial
from assay.eval.gateway import UsageMeter as GatewayMeter
from assay.eval.sandbox.gateway_payload import PAYLOAD_DIR
from assay.eval.types import CredentialSpec, UpstreamSpec

PROXY_PORT = 8080
CONTROL_PORT = 8090
_USER = "65534:65534"
CONTAINER_COMMAND = ("-P", "-s", "-S", "-B", "-u", "-m", "assay.eval.gateway_serve")
_ = PAYLOAD_DIR


def config_json(
    credential: CredentialSpec,
    upstream: UpstreamSpec,
    *,
    proxy_port: int = PROXY_PORT,
    control_port: int = CONTROL_PORT,
) -> str:
    raise NotImplementedError


def create_argv(name: str, image: str, network: str, config: str) -> list[str]:
    raise NotImplementedError


_Call = Callable[[str, object | None], tuple[int, Any]]


class ContainerSession:
    placeholder: str
    address: tuple[str, int]
    provider_signal: str | None
    usage: GatewayMeter
    denials: tuple[GatewayDenial, ...]

    def __init__(self, *, placeholder: str, address: tuple[str, int], call: _Call) -> None:
        raise NotImplementedError

    def refresh(self) -> bool:
        raise NotImplementedError
