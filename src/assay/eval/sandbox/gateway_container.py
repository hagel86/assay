"""The gateway container: what it is told, the call that makes it, and its session as the
harness reads it (EV14b, option B).

The gateway used to run in the harness process, on the trial network's bridge address. That
address belongs to the host only where the Docker daemon is the host's own. Where the daemon
runs in a virtual machine it cannot be bound, and no trial with a credential could run. It
runs now in a stock Python image, in a container attached to the trial's internal network and
to one network of its own that has a way out.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any

from assay.eval.gateway import GatewayDenial, TokenUsage
from assay.eval.gateway import UsageMeter as GatewayMeter
from assay.eval.gateway_service import CONFIG_ENV
from assay.eval.sandbox.base import SandboxError
from assay.eval.sandbox.gateway_payload import PAYLOAD_DIR
from assay.eval.types import CredentialSpec, UpstreamSpec

_LOG = logging.getLogger(__name__)

PROXY_PORT = 8080
CONTROL_PORT = 8090
# Nobody, with nothing it could gain: the gateway needs no capability and no file of its own.
_USER = "65534:65534"
# How the container runs the entry point. ``-S`` leaves site-packages out, so the payload on
# ``PYTHONPATH`` and the standard library are all there is to import from.
CONTAINER_COMMAND = ("-P", "-s", "-S", "-B", "-u", "-m", "assay.eval.gateway_serve")


def config_json(
    credential: CredentialSpec,
    upstream: UpstreamSpec,
    *,
    proxy_port: int = PROXY_PORT,
    control_port: int = CONTROL_PORT,
) -> str:
    """What the container is told before it runs, as the one string it is told in."""
    return json.dumps(
        {
            "proxy_port": proxy_port,
            "control_port": control_port,
            "upstream": {
                "credential": upstream.credential,
                "base_url": upstream.base_url,
                "paths": list(upstream.paths),
                "extra_headers": [list(header) for header in upstream.extra_headers],
            },
            "credential": {
                "name": credential.name,
                "env_var": credential.env_var,
                "hosts": list(credential.hosts),
                "source_env": credential.source_env,
                "shape": credential.shape,
                "placeholder_prefix": credential.placeholder_prefix,
            },
        }
    )


def create_argv(name: str, image: str, network: str, config: str) -> list[str]:
    """The call that makes the gateway's container.

    Hardened, on the trial's network, and told its config. It has no volume, no published
    port and no added host: what it has is what it is given here.
    """
    return [
        "docker",
        "create",
        "--name",
        name,
        "--pull",
        "never",
        "--network",
        network,
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--user",
        _USER,
        "--pids-limit",
        "64",
        "--workdir",
        "/",
        "--env",
        f"PYTHONPATH=/{PAYLOAD_DIR}",
        "--env",
        f"{CONFIG_ENV}={config}",
        image,
        "python",
        *CONTAINER_COMMAND,
    ]


_Call = Callable[[str, object | None], tuple[int, Any]]


class ContainerSession:
    """The trial's session as the harness sees it: what the control endpoint last said of it."""

    def __init__(self, *, placeholder: str, address: tuple[str, int], call: _Call) -> None:
        self.placeholder = placeholder
        self.address = address
        self.provider_signal: str | None = None
        self.usage = GatewayMeter()
        self.denials: tuple[GatewayDenial, ...] = ()
        self._call = call

    def refresh(self) -> bool:
        """Read the session's state again.

        False when it could not be read, and then what was last read stands: a refusal
        that cannot be looked at now is no reason to forget the ones that could.
        """
        try:
            status, state = self._call("GET", None)
        except SandboxError as error:
            _LOG.warning("the trial's gateway state could not be read: %s", error)
            return False
        try:
            self._take(status, state)
        except (KeyError, TypeError, ValueError):
            _LOG.warning("the trial's gateway said something that is not a session's state")
            return False
        return True

    def _take(self, status: int, state: Any) -> None:
        if status != 200 or not isinstance(state, dict) or state.get("open") is not True:
            raise ValueError("no session is open there")
        usage = state["usage"]
        signal = state["provider_signal"]
        if signal is not None and not isinstance(signal, str):
            raise ValueError("provider_signal is not text")
        tokens = TokenUsage(
            usage["input_tokens"],
            usage["output_tokens"],
            usage["cache_creation_tokens"],
            usage["cache_read_tokens"],
        )
        unknown = usage["unknown"] is True
        denials = tuple(
            GatewayDenial(datetime.fromisoformat(d["time"]), d["status"], d["reason"])
            for d in state["denials"]
        )
        # All of it is read before any of it is taken: a state that cannot be read whole
        # changes nothing.
        self.provider_signal = signal
        self.usage = GatewayMeter()
        self.usage.tokens = tokens
        self.usage.unknown = unknown
        self.denials = denials


class ContainerGateway:
    """The trial's gateway: the gateway module in a container on the trial's network (stub)."""

    def __init__(
        self,
        *,
        image: str,
        credential: CredentialSpec,
        upstream: UpstreamSpec,
        network: str,
        proxy_port: int = PROXY_PORT,
        control_port: int = CONTROL_PORT,
        process: Any = None,
        stream: Any = None,
        environ: Mapping[str, str] | None = None,
        child_env: Mapping[str, str] | None = None,
        clock: Any = None,
        sleep: Any = None,
        stage: Any = None,
        ready_seconds: float = 30.0,
    ) -> None:
        self.image = image
        self.credential = credential
        self.upstream = upstream
        self.network = network
        self.proxy_port = proxy_port
        self.control_port = control_port
        self.name = "assay-eval-gw-stub"
        self.outbound = "assay-eval-out-stub"

    @property
    def address(self) -> tuple[str, int]:
        raise NotImplementedError

    @property
    def base_url(self) -> str:
        raise NotImplementedError

    @property
    def session(self) -> ContainerSession | None:
        raise NotImplementedError

    def start(self) -> None:
        raise NotImplementedError

    def open_session(
        self,
        *,
        allowed_models: Sequence[str],
        token_budget: int | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> ContainerSession:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError
