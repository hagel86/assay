"""What the gateway's container is told and keeps: the config, and its one session (EV14b)."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from assay.eval.gateway import Gateway, GatewayConfig
from assay.eval.types import CredentialSpec, UpstreamSpec

CONFIG_ENV = "ASSAY_GATEWAY_CONFIG"


class Refused(Exception):
    def __init__(self, status: int, message: str) -> None:
        raise NotImplementedError


class ServeConfig:
    pass


def parse_config(raw: object) -> ServeConfig:
    raise NotImplementedError


def config_from_environ(environ: Mapping[str, str]) -> ServeConfig:
    raise NotImplementedError


class GatewayService:
    def __init__(
        self,
        config: ServeConfig,
        *,
        gateway_factory: Callable[[GatewayConfig], Gateway] = Gateway,
    ) -> None:
        raise NotImplementedError


_ = (CredentialSpec, UpstreamSpec)
