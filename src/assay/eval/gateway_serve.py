"""The gateway's control endpoint, and what its container runs (EV14b, stub)."""

from __future__ import annotations

from collections.abc import Callable
from http.server import ThreadingHTTPServer

from assay.eval.gateway import Gateway, GatewayConfig
from assay.eval.gateway_service import GatewayService, ServeConfig

CONTROL_HOST = "127.0.0.1"


def control_server(service: GatewayService) -> ThreadingHTTPServer:
    raise NotImplementedError


def serve(
    config: ServeConfig, *, gateway_factory: Callable[[GatewayConfig], Gateway] = Gateway
) -> ThreadingHTTPServer:
    raise NotImplementedError


def main() -> int:
    raise NotImplementedError


if __name__ == "__main__":
    raise SystemExit(main())
