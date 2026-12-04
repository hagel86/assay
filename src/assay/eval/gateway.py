"""Credential gateway: a reverse proxy that holds the real model-API token (EV14a)."""

from __future__ import annotations

import http.client
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from assay.eval.types import CredentialSpec, UpstreamSpec


class GatewayError(RuntimeError):
    """Raised for a gateway that cannot be configured, opened or reached."""


def https_connection(host: str, port: int, timeout: float) -> http.client.HTTPConnection:
    """The connection to an upstream: TLS, to the host the config names."""
    raise NotImplementedError


@dataclass(frozen=True)
class GatewayConfig:
    """One gateway in front of one upstream, for one credential."""

    credential: CredentialSpec
    upstream: UpstreamSpec
    host: str
    port: int = 0
    max_body_bytes: int = 1_048_576
    upstream_timeout_seconds: float = 600.0


class GatewaySession:
    """One trial's time on the gateway: what it presents, may ask for, and may spend."""

    def __init__(
        self, placeholder: str, allowed_models: Sequence[str], token_budget: int | None
    ) -> None:
        self.placeholder = placeholder
        self.allowed_models = tuple(allowed_models)
        self.token_budget = token_budget


class Gateway:
    def __init__(
        self,
        config: GatewayConfig,
        *,
        connection_factory: Callable[[str, int, float], http.client.HTTPConnection] = (
            https_connection
        ),
    ) -> None:
        raise NotImplementedError

    @property
    def address(self) -> tuple[str, int]:
        raise NotImplementedError

    @property
    def base_url(self) -> str:
        raise NotImplementedError

    def open_session(
        self,
        *,
        allowed_models: Sequence[str],
        token_budget: int | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> GatewaySession:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError
