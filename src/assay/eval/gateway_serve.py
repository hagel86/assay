"""The gateway's control endpoint, and what its container runs (EV14b).

The gateway runs as a container on the trial's network (option B), and this is what that
container runs: ``python -P -s -B -u -m assay.eval.gateway_serve`` in a stock Python image,
with ``ASSAY_GATEWAY_CONFIG`` set. It reads the config and serves a control endpoint on
the container's own loopback, and nothing else off the loopback. The harness reaches that
endpoint through ``docker exec``: it asks whether a session is open, opens one on a call
that carries the token in its body, and reads the session's state back. The proxy itself
starts with the session, on the address that call names.

Nothing the endpoint is handed is logged. A refusal's message goes back, and that names a
variable or a key, never a value.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast
from urllib.parse import urlsplit

from assay.config.redact import scrub
from assay.eval.gateway import Gateway, GatewayConfig, GatewayError
from assay.eval.gateway_service import (
    GatewayService,
    Refused,
    ServeConfig,
    config_from_environ,
)

_LOG = logging.getLogger(__name__)

# The control endpoint is the container's own: nothing off the container reaches it.
CONTROL_HOST = "127.0.0.1"
_BODY_LIMIT = 64 * 1024
_DRAIN_LIMIT = 1024 * 1024


class _ControlServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, service: GatewayService) -> None:
        super().__init__((CONTROL_HOST, service.config.control_port), _ControlHandler)
        self.service = service

    def handle_error(self, request: Any, client_address: Any) -> None:
        """A handler died on its own: name the kind, never what it was holding."""
        kind = sys.exc_info()[0]
        _LOG.error("control handler failed: %s", kind.__name__ if kind is not None else "unknown")


class _ControlHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "assay-gateway-control"
    sys_version = ""
    timeout = 30

    def log_message(self, format: str, *args: Any) -> None:
        return

    @property
    def service(self) -> GatewayService:
        return cast("_ControlServer", self.server).service

    def _route(self) -> None:
        if urlsplit(self.path).path != "/session":
            self._put_aside()
            self._reply(404, {"error": "no such route on the control endpoint"})
        elif self.command == "GET":
            self._reply(200, self.service.state())
        elif self.command == "POST":
            self._open()
        else:
            self._put_aside()
            self._reply(405, {"error": "the control endpoint takes GET and POST"})

    # Every method comes to the one route above; each gets its own answer there.
    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _route

    def _length(self) -> int:
        """How long the body says it is. A request that does not say has none."""
        length = self.headers.get("Content-Length")
        return int(length) if length is not None and length.isdigit() else 0

    def _put_aside(self) -> None:
        """Read what can be read of a body that will not be used, so that the reply is heard."""
        remaining = min(self._length(), _DRAIN_LIMIT)
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 65536))
            if not chunk:
                return
            remaining -= len(chunk)

    def _open(self) -> None:
        length = self._length()
        if length == 0:
            self._reply(400, {"error": "the call has no body"})
            return
        if length > _BODY_LIMIT:
            self._put_aside()
            self._reply(413, {"error": "the call is larger than the control endpoint takes"})
            return
        body = self.rfile.read(length)
        try:
            parsed = json.loads(body)
        except ValueError:
            self._reply(400, {"error": "the call is not JSON"})
            return
        # Whatever goes wrong, a token that came in on this call goes back in no message.
        secrets: tuple[str, ...] = ()
        if isinstance(parsed, dict) and isinstance(parsed.get("token"), str):
            secrets = (parsed["token"],)
        try:
            reply = self.service.open(parsed)
        except Refused as refused:
            self._reply(refused.status, {"error": refused.message})
        except GatewayError as error:
            self._reply(500, {"error": scrub(str(error), secrets)})
        except Exception as error:
            # No refusal the gateway meant: say what kind, and never a value.
            self._reply(500, {"error": scrub(f"{type(error).__name__}: {error}", secrets)})
        else:
            self._reply(200, reply)

    def _reply(self, status: int, payload: dict[str, Any]) -> None:
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True


def control_server(service: GatewayService) -> _ControlServer:
    """The control endpoint, bound to the loopback and not yet serving."""
    return _ControlServer(service)


def serve(
    config: ServeConfig, *, gateway_factory: Callable[[GatewayConfig], Gateway] = Gateway
) -> _ControlServer:
    """The control endpoint, bound to the loopback and serving in a thread of its own."""
    server = control_server(GatewayService(config, gateway_factory=gateway_factory))
    threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.05},
        name="assay-gateway-control",
        daemon=True,
    ).start()
    return server


def main() -> int:
    """What the container runs: the control endpoint, from the environment, until stopped."""
    # Each record as LEVEL:logger:message. The harness reads the container's log when it
    # takes the container away, and says each record again under its own logger
    # (``gateway_container.said_in``), which it can only do from this shape.
    logging.basicConfig(level=logging.INFO, format="%(levelname)s:%(name)s:%(message)s")
    try:
        config = config_from_environ(os.environ)
    except GatewayError as error:
        _LOG.error("the gateway cannot start: %s", error)
        return 2
    server = serve(config)
    _LOG.info("gateway control endpoint listening on %s:%d", *server.server_address)
    threading.Event().wait()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
