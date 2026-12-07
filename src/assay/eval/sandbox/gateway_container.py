"""The trial's gateway as a container on the trial's network (EV14b, option B).

The gateway used to run in the harness process, on the trial network's bridge address, which
belongs to the host only where the Docker daemon is the host's own. Where the daemon runs in
a virtual machine it cannot be bound, and no trial with a credential could run. It runs now
in a stock Python image, in a container on the trial's internal network and on one network
of its own that has a way out.

The harness steers the container through the control endpoint on its loopback
(``gateway_serve``), reached with ``docker exec``. The token goes in on the stdin of the
call that opens the session: in no argv, in no environment of the container, on no disk.
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import logging
import os
import re
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from assay.config.redact import scrub
from assay.docker import (
    ProcessRunner,
    StreamingRunner,
    docker_child_env,
    pinned_ref,
    streaming_runner,
    subprocess_runner,
)
from assay.eval.gateway import GatewayDenial, TokenUsage
from assay.eval.gateway import UsageMeter as GatewayMeter
from assay.eval.gateway_service import CONFIG_ENV
from assay.eval.sandbox.base import SandboxError, docker_call
from assay.eval.sandbox.gateway_control import (
    ControlError,
    ControlTimedOut,
    control_argv,
    control_stdin,
    read_control,
)
from assay.eval.sandbox.gateway_payload import PAYLOAD_DIR, stage_gateway_payload
from assay.eval.types import CredentialSpec, UpstreamSpec

_LOG = logging.getLogger(__name__)

PROXY_PORT = 8080
CONTROL_PORT = 8090
# Nobody, with nothing it could gain: the gateway needs no capability and no file of its own.
_USER = "65534:65534"
# How the container runs the entry point. ``-S`` leaves site-packages out, so the payload on
# ``PYTHONPATH`` and the standard library are all there is to import from.
CONTAINER_COMMAND = ("-P", "-s", "-S", "-B", "-u", "-m", "assay.eval.gateway_serve")

_READY_SECONDS = 30.0
_POLL_SECONDS = 0.1
_CALL_SECONDS = 10.0
# How many times the session's state is asked for when the daemon holds the call past its
# time box. Each ask has the time box of its own.
SESSION_READS = 3
_STATE = "{{.State.Status}} {{.State.ExitCode}}"


class GatewayCallTimedOut(SandboxError):
    """A call to the gateway's control endpoint ran over its time box: the daemon held it.
    Reading a session changes nothing on the gateway, so a read that ends so is one to make
    again. Nothing else is: a call that opens or changes a session is made once."""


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

# How the container writes a record, and the levels it may write one at.
_SAID = re.compile(r"([A-Z]+):([A-Za-z_][\w.]*):(.*)")
_LEVELS = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}


def said_in(text: str) -> list[tuple[str, int, str]]:
    """What a gateway container's log says: ``(logger, level, message)`` for each record.

    The container writes a record as ``LEVEL:logger:message``, under a logger of this
    package's. What it writes with no such shape (the lines of a traceback, for one) is the
    rest of the record before it; with none before it, it is said as it is, as a warning of
    this module's.
    """
    said: list[tuple[str, int, str]] = []
    for line in text.splitlines():
        found = _SAID.fullmatch(line)
        if found is not None and found[1] in _LEVELS and found[2].startswith("assay."):
            said.append((found[2], _LEVELS[found[1]], found[3]))
        elif said:
            said[-1] = (*said[-1][:2], f"{said[-1][2]}\n{line}")
        else:
            said.append((_LOG.name, logging.WARNING, line))
    return said


class ContainerSession:
    """The trial's session as the harness sees it: what the control endpoint last said of it."""

    def __init__(self, *, placeholder: str, address: tuple[str, int], call: _Call) -> None:
        self.placeholder = placeholder
        self.address = address
        self.provider_signal: str | None = None
        self.usage = GatewayMeter()
        self.denials: tuple[GatewayDenial, ...] = ()
        self.denials_counted: tuple[tuple[int, str, int], ...] = ()
        self._call = call

    def refresh(self) -> bool:
        """Read the session's state again.

        False when it could not be read, and then what was last read stands: a refusal
        that cannot be looked at now is no reason to forget the ones that could.

        A call the daemon holds past its time box is asked for again, up to
        ``SESSION_READS`` times in all. Reading changes nothing on the gateway, and on
        OrbStack the daemon holds one now and then, right after a container has left a
        network.
        """
        for ask in range(1, SESSION_READS + 1):
            try:
                status, state = self._call("GET", None)
            except GatewayCallTimedOut as error:
                _LOG.warning(
                    "the trial's gateway state could not be read, asked %d of %d times: %s",
                    ask,
                    SESSION_READS,
                    error,
                )
            except SandboxError as error:
                _LOG.warning("the trial's gateway state could not be read: %s", error)
                return False
            else:
                try:
                    self._take(status, state)
                except (KeyError, TypeError, ValueError):
                    _LOG.warning("the trial's gateway said something that is not a session's state")
                    return False
                return True
        return False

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
        counted = tuple((d["status"], d["reason"], d["count"]) for d in state["denials_counted"])
        # All of it is read before any of it is taken: a state that cannot be read whole
        # changes nothing.
        self.provider_signal = signal
        self.usage = GatewayMeter()
        self.usage.tokens = tokens
        self.usage.unknown = unknown
        self.denials = denials
        self.denials_counted = counted


class ContainerGateway:
    """The trial's gateway: the gateway module in a container on the trial's network.

    ``network`` is the trial's internal network. The gateway makes one more, for its way
    out, and takes its container and that network away when it is closed.
    """

    def __init__(
        self,
        *,
        image: str,
        credential: CredentialSpec,
        upstream: UpstreamSpec,
        network: str,
        proxy_port: int = PROXY_PORT,
        control_port: int = CONTROL_PORT,
        process: ProcessRunner = subprocess_runner,
        stream: StreamingRunner = streaming_runner,
        environ: Mapping[str, str] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        ready_seconds: float = _READY_SECONDS,
    ) -> None:
        self.image = image
        self.credential = credential
        self.upstream = upstream
        self.network = network
        self.proxy_port = proxy_port
        self.control_port = control_port
        self.name = f"assay-eval-gw-{uuid.uuid4()}"
        self.outbound = f"assay-eval-out-{uuid.uuid4()}"
        self._process = process
        self._stream = stream
        # Where the token is read from: the environment given, or the host's.
        self._environ = os.environ if environ is None else environ
        # The environment of every docker CLI call: the allowlisted one, so no token reaches it.
        self._child_env = dict(docker_child_env())
        self._clock = clock
        self._sleep = sleep
        self._ready_seconds = ready_seconds
        self._address: tuple[str, int] | None = None
        self._session: ContainerSession | None = None
        self._secrets: tuple[str, ...] = ()
        self._network_made = False
        self._container_made = False

    @property
    def address(self) -> tuple[str, int]:
        """Where the proxy listens: the container's address on the trial's network."""
        if self._address is None:
            raise SandboxError("the gateway container is not started")
        return self._address

    @property
    def base_url(self) -> str:
        host, port = self.address
        return f"http://{host}:{port}"

    @property
    def session(self) -> ContainerSession | None:
        return self._session

    def start(self) -> None:
        """Make the container, give it what it runs on, attach it, start it, wait for its answer."""
        if self._address is not None:
            raise SandboxError("this gateway container is already started")
        try:
            image = pinned_ref(self.image)[0]
        except ValueError as error:
            raise SandboxError(f"the gateway image: {error}") from None
        try:
            # Said before each call, not after: a call that times out may still have made
            # its thing, and it has to be taken away then too.
            self._network_made = True
            self._must(
                ["docker", "network", "create", self.outbound],
                "create the gateway's outbound network",
            )
            self._container_made = True
            self._must(
                create_argv(
                    self.name,
                    image,
                    self.network,
                    config_json(
                        self.credential,
                        self.upstream,
                        proxy_port=self.proxy_port,
                        control_port=self.control_port,
                    ),
                ),
                "create the gateway container",
            )
            with tempfile.TemporaryDirectory(prefix="assay-gateway-") as scratch:
                payload = stage_gateway_payload(Path(scratch))
                self._must(
                    ["docker", "cp", str(payload), f"{self.name}:/"],
                    "copy what the gateway runs on into its container",
                )
            self._must(
                ["docker", "network", "connect", self.outbound, self.name],
                "attach the gateway to its outbound network",
            )
            self._must(["docker", "start", self.name], "start the gateway container")
            self._wait_ready()
            self._address = (self._own_address(), self.proxy_port)
        except BaseException:
            self._take_away()
            raise

    def open_session(
        self,
        *,
        allowed_models: Sequence[str],
        token_budget: int | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> ContainerSession:
        """Open the trial's session, reading the real token as the in-process gateway did.

        Once, from the variable the credential's ``source_env`` names, in ``environ`` or else
        the environment the gateway was made with; then to the container on the call's stdin.
        A missing or empty one is refused there, naming the variable and never a value.
        """
        if self._address is None:
            raise SandboxError("the gateway container is not started")
        if self._session is not None:
            raise SandboxError("the gateway container already serves a session")
        name = self.credential.source_env
        source = self._environ if environ is None else environ
        token = ("" if name is None else source.get(name, "")).strip()
        status, reply = self._control(
            "POST",
            {
                "host": self._address[0],
                "allowed_models": list(allowed_models),
                "token_budget": token_budget,
                "token": token,
            },
        )
        placeholder = reply.get("placeholder") if isinstance(reply, dict) else None
        if status != 200 or not isinstance(placeholder, str) or not placeholder:
            said = reply.get("error") if isinstance(reply, dict) else None
            why = said if isinstance(said, str) else f"its control endpoint answered {status}"
            raise SandboxError(scrub(f"the gateway would not open the session: {why}", (token,)))
        # Where the proxy listens is what the container says: the host asked for, the port it got.
        self._address = self._where_it_listens(reply.get("base_url"))
        session = ContainerSession(
            placeholder=placeholder, address=self._address, call=self._control
        )
        self._secrets = tuple(part for part in (token, placeholder) if part)
        self._session = session
        return session

    def close(self) -> None:
        """Say what the container said, then take it and its network away.

        Twice, nothing happens the second time.
        """
        if not self._container_made and not self._network_made:
            return
        try:
            self._relay()
        finally:
            self._take_away()
            self._session = None

    def _relay(self) -> None:
        """Say what the container said in the harness's log, while it can still be read.

        Each record again as it was said there, scrubbed once more on the way: the
        harness's log is the harness's to keep clean. A log that cannot be read costs a
        warning and no more, since a trial's refusals and usage are not read from it.
        """
        if not self._container_made:
            return
        try:
            code, out, err = self._docker(
                ["docker", "logs", self.name], "read what the gateway container said"
            )
            if code != 0:
                raise SandboxError(err.strip()[:200] or f"docker logs exited {code}")
            # The container logs on its stderr. The double, which merges the two streams,
            # answers on its stdout.
            for logger, level, message in said_in(out + err):
                logging.getLogger(logger).log(level, "%s", scrub(message, self._secrets))
        except Exception as error:
            _LOG.warning(
                "the gateway container's log could not be read: %s",
                scrub(str(error), self._secrets),
            )

    def _docker(self, argv: list[str], what: str) -> tuple[int, str, str]:
        """Run one docker CLI call, time-boxed, and make its failure the sandbox's."""
        return docker_call(self._process, argv, self._child_env, what, _CALL_SECONDS)

    def _must(self, argv: list[str], what: str) -> str:
        """One docker CLI call that has to succeed: its stdout, or the sandbox's refusal."""
        code, out, err = self._docker(argv, what)
        if code != 0:
            raise SandboxError(scrub(f"cannot {what}: {err.strip()[:200]}", self._secrets))
        return out

    def _control(self, method: str, body: object | None) -> tuple[int, Any]:
        """One call to the control endpoint: the script run in the container by ``docker exec``."""
        try:
            code, out, err, _ = self._stream(
                control_argv(self.name, self.control_port, method),
                dict(self._child_env),
                _CALL_SECONDS,
                control_stdin(body),
                64 * 1024,
            )
        except OSError as error:
            raise SandboxError(f"cannot reach the gateway container: {error}") from None
        except subprocess.TimeoutExpired:
            raise GatewayCallTimedOut(
                "cannot reach the gateway container: docker exec went over its time box"
            ) from None
        try:
            return read_control(code, out, err)
        except ControlTimedOut as error:
            raise GatewayCallTimedOut(scrub(str(error), self._secrets)) from None
        except ControlError as error:
            raise SandboxError(scrub(str(error), self._secrets)) from None

    def _where_it_listens(self, told: object) -> tuple[str, int]:
        where = urlsplit(told if isinstance(told, str) else "")
        host, port = where.hostname, where.port
        if self._address is None or host != self._address[0] or port is None:
            raise SandboxError("the gateway did not say where its proxy listens")
        return host, port

    def _wait_ready(self) -> None:
        deadline = self._clock() + self._ready_seconds
        while True:
            try:
                status, state = self._control("GET", None)
                ready = status == 200 and state == {"open": False}
            except SandboxError:
                ready = False
            if ready:
                return
            self._still_running()
            if self._clock() >= deadline:
                raise SandboxError(
                    "the gateway container did not answer its control endpoint within"
                    f" {self._ready_seconds:g} s"
                )
            self._sleep(_POLL_SECONDS)

    def _asked(self, format: str, what: str) -> str:
        """One fact about the container, as ``docker inspect --format`` gives it."""
        return self._must(["docker", "inspect", "--format", format, self.name], what).strip()

    def _still_running(self) -> None:
        """Fail, with what the container said, when it has stopped instead of serving."""
        said = self._asked(_STATE, "ask how the gateway container is")
        if said.split()[:1] == ["running"]:
            return
        tail = ""
        with contextlib.suppress(BaseException):
            code, out, err = self._docker(
                ["docker", "logs", "--tail", "40", self.name], "read the gateway container's log"
            )
            if code == 0:
                tail = " | ".join((out + err).strip().splitlines()[-4:])[:600]
        raise SandboxError(
            scrub(f"the gateway container is {said or 'gone'}: {tail}", self._secrets)
        )

    def _own_address(self) -> str:
        asked = '{{(index .NetworkSettings.Networks "' + self.network + '").IPAddress}}'
        said = self._asked(asked, "ask for the gateway container's address")
        try:
            return str(ipaddress.ip_address(said))
        except ValueError:
            raise SandboxError(
                "docker did not say what address the gateway container has on the trial's network"
            ) from None

    def _take_away(self) -> None:
        if self._container_made:
            for argv in (["docker", "kill", self.name], ["docker", "rm", "-f", self.name]):
                with contextlib.suppress(BaseException):
                    self._docker(argv, "stop the gateway container")
        if self._network_made:
            with contextlib.suppress(BaseException):
                self._docker(
                    ["docker", "network", "rm", self.outbound],
                    "remove the gateway's outbound network",
                )
        self._container_made = False
        self._network_made = False
        self._address = None
