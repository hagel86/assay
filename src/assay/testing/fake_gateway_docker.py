"""A docker CLI for tests of the gateway container: its gateway containers are processes here.

It is both runners a ``ContainerGateway`` is given: called for the plain one, ``stream``
for the streamed one. Every call is recorded. A gateway container it is told to start is
started for real: the entry point is run by this interpreter, with the payload it was
given on its path and the config it was given in its environment, its control endpoint on
the port the config names. So a test exercises the calls the harness will make on a real
container, not a copy of them.

What it does not do is Docker's. Nothing is isolated, the container's address is this
host's own loopback, and the networks are names in a set. So where two containers are given
the same port, which on a real host each has on a network of its own, the second is given
ports of its own here, and the calls naming the configured ones are made on them.

``docker start`` answers once the entry point has said it listens. Tests run side by side
on one host, as the nightly's workers do, and between the look at the ports and the entry
point's bind another process can take one: a container that stopped for that is started
again on ports of its own, three times at most. The proxy takes its own port only when a
session is opened, which is long after: a gateway that answers the call with the port it
could not have lost it all the same, and it is started again on ports of its own and the
call is made again, three times asked in all.

With ``live=False`` nothing is started: the control endpoint is answered from
``state_reply`` to a GET and with a fixed reply to a POST. With ``deaf=True`` every
control call fails as it would against an endpoint that is not there.

The environment of every call is kept too, in ``call_envs`` beside ``calls``, and what
each was given on its stdin in ``stdins``: that is where a control call's body, and so the
token, travels.
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from assay.eval.gateway_service import CONFIG_ENV
from assay.eval.sandbox.gateway_control import ControlError, read_control

# The stock Python image the gateway runs in, as the tests name it. Nothing is pulled for
# it: the double starts nothing from an image.
GATEWAY_IMAGE = "python@sha256:" + "5b5f" * 16
_ENTRY = ("-P", "-s", "-S", "-B", "-u", "-m", "assay.eval.gateway_serve")
_STATE_FORMAT = "{{.State.Status}} {{.State.ExitCode}}"
_SCRIPTED_PLACEHOLDER = "fake-placeholder-0123456789abcdefghijklmnop"
_LOCAL = "127.0.0.1"
# How long `docker start` waits for the entry point to say it listens before it answers
# anyway. The entry point takes about a sixth of a second to, with two dozen starting at
# once on this host; a mutant of its words takes as long as this. And how many times in
# all a container that lost its port is started.
_LISTEN_SECONDS = 5.0
_STARTS = 3
# What the entry point says once its control endpoint is bound, what this host says
# when it will not give a port, and what the gateway says of the proxy's port then.
_LISTENING = "gateway control endpoint listening on"
_PORT_TAKEN = os.strerror(errno.EADDRINUSE)
_CANNOT_LISTEN = "cannot listen on "


def _free_ports() -> tuple[int, int]:
    """Two ports nothing on this host has, for as long as nothing takes them."""
    with socket.socket() as first, socket.socket() as second:
        first.bind((_LOCAL, 0))
        second.bind((_LOCAL, 0))
        return int(first.getsockname()[1]), int(second.getsockname()[1])


def _on_own_ports(config: dict[str, Any]) -> dict[str, Any]:
    """``config`` on two ports nothing on this host has, for as long as nothing takes them."""
    proxy_port, control_port = _free_ports()
    return {**config, "proxy_port": proxy_port, "control_port": control_port}


def _bindable(*ports: int) -> bool:
    """Whether each port can be bound on this host now."""
    for port in ports:
        try:
            with socket.socket() as probe:
                probe.bind((_LOCAL, port))
        except OSError:
            return False
    return True


def _said(container: _Container) -> str:
    """What a started entry point has said so far."""
    if container.output is None:
        return ""
    return container.output.read_text(encoding="utf-8", errors="replace")


def _listen_for(container: _Container) -> None:
    """Wait until the started entry point has said it listens on the port it was given,
    or has stopped, or ``_LISTEN_SECONDS`` have passed."""
    assert container.process is not None
    said = f"{_LISTENING} {_LOCAL}:{container.control_port}"
    deadline = time.monotonic() + _LISTEN_SECONDS
    while container.process.poll() is None:
        if said in _said(container):
            return
        if time.monotonic() >= deadline:
            return
        time.sleep(0.01)


def _lost_its_port(container: _Container) -> bool:
    """Whether a started entry point stopped because this host would not give it its port."""
    assert container.process is not None
    return container.process.poll() is not None and _PORT_TAKEN in _said(container)


def _cannot_have_proxy_port(method: str, answer: subprocess.CompletedProcess[str]) -> bool:
    """Whether a control call's answer is the gateway's own for a proxy port it could not
    have: the call that opens a session, finished, refused and saying so."""
    if method != "POST":
        return False
    try:
        status, reply = read_control(answer.returncode, answer.stdout, answer.stderr)
    except ControlError:
        return False
    said = reply.get("error") if isinstance(reply, dict) else None
    return (
        status != 200
        and isinstance(said, str)
        and said.startswith(_CANNOT_LISTEN)
        and said.endswith(_PORT_TAKEN)
    )


@dataclass
class _Container:
    env: dict[str, str]
    networks: list[str] = field(default_factory=list)
    payload: Path | None = None
    process: subprocess.Popen[bytes] | None = None
    output: Path | None = None
    state: str = "created"
    # The ports the gateway in a live container listens on: the config's, or its own.
    proxy_port: int = 0
    control_port: int = 0


class FakeGatewayDocker:
    """A docker CLI for the gateway container's tests. See the module."""

    __test__ = False

    def __init__(
        self,
        *,
        address: str = "127.0.0.1",
        fail: Sequence[str] = (),
        live: bool = True,
        die_with: str | None = None,
        deaf: bool = False,
    ) -> None:
        """``fail`` names the docker actions that fail: ``create``, ``cp``, ``start``,
        ``logs``, ``network create``, ``network connect``, ``network rm``. ``die_with`` is
        printed by a container that exits at once instead of running the entry point.
        ``deaf`` makes every control call fail."""
        self.calls: list[list[str]] = []
        self.call_envs: list[dict[str, str]] = []
        self.stdins: list[str | None] = []
        self.address = address
        self.fail = tuple(fail)
        self.live = live
        self.die_with = die_with
        self.deaf = deaf
        self.networks: set[str] = set()
        self.containers: dict[str, _Container] = {}
        # The bodies of the calls that opened a session, live or scripted.
        self.opened: list[dict[str, Any]] = []
        # What a scripted control endpoint answers to a GET.
        self.state_reply: dict[str, Any] = {"open": False}
        self._scratch = Path(tempfile.mkdtemp(prefix="assay-fake-docker-"))

    # -- The two runners -----------------------------------------------------------------

    def __call__(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> tuple[int, str, str]:
        _ = env, timeout
        argv = list(argv)
        self.calls.append(argv)
        self.call_envs.append(dict(env))
        self.stdins.append(None)
        return self._answer(argv)

    def stream(
        self,
        argv: Sequence[str],
        env: Mapping[str, str],
        timeout: float,
        stdin: str | None,
        max_output_bytes: int,
    ) -> tuple[int | None, str, str, bool]:
        """One streamed call. As the streamed runner keeps to ``max_output_bytes``, so does
        this: what was printed past it is not kept, and the call is said to have been cut.
        """
        _ = env, timeout
        argv = list(argv)
        self.calls.append(argv)
        self.call_envs.append(dict(env))
        self.stdins.append(stdin)
        code, out, err = self._answer(argv, stdin=stdin)
        room = max(0, max_output_bytes)
        out_kept, err_kept = out.encode(), err.encode()
        cut = len(out_kept) + len(err_kept) > room
        out_kept = out_kept[:room]
        err_kept = err_kept[: max(0, room - len(out_kept))]
        return (
            code,
            out_kept.decode("utf-8", "replace"),
            err_kept.decode("utf-8", "replace"),
            cut,
        )

    def starting(self, *prefix: str) -> list[list[str]]:
        return [call for call in self.calls if call[: len(prefix)] == list(prefix)]

    # -- What a test asks of it ----------------------------------------------------------

    def alive(self, name: str) -> bool:
        process = self.containers[name].process
        return process is not None and process.poll() is None

    def logs(self, name: str) -> str:
        return _said(self.containers[name])

    def shutdown(self) -> None:
        """Stop every container it started, and take away its scratch."""
        for name in list(self.containers):
            self._stop(name)
        shutil.rmtree(self._scratch, ignore_errors=True)

    # -- docker, as far as the gateway needs it -------------------------------------------

    def _answer(self, argv: list[str], *, stdin: str | None = None) -> tuple[int, str, str]:
        assert argv[0] == "docker"
        head, *rest = argv[1:]
        if head == "image":
            return (0, "[]", "")
        if head == "network":
            return self._network(rest)
        if head == "create":
            return self._create(rest)
        if head == "cp":
            return self._copy(rest[0], rest[1])
        if head == "start":
            return self._start(rest[0])
        if head == "exec":
            return self._exec(rest[1], rest[2:], stdin)
        if head == "inspect":
            assert rest[0] == "--format"
            return self._inspect(rest[1], rest[2])
        if head == "logs":
            if "logs" in self.fail:
                return (1, "", "docker logs failed")
            # The container's two streams, merged, on stdout.
            return (0, self.logs(rest[-1]), "")
        if head == "kill":
            return self._stop(rest[0])
        if head == "rm":
            assert rest[0] == "-f"
            return self._stop(rest[1])
        return (0, "", "")

    def _network(self, rest: list[str]) -> tuple[int, str, str]:
        action, *names = rest
        if f"network {action}" in self.fail:
            return (1, "", f"docker network {action} failed")
        if action == "create":
            self.networks.add(names[-1])
            return (0, uuid.uuid4().hex + "\n", "")
        if action == "inspect":
            return (0, "192.168.97.1\n", "")
        if action == "connect":
            network, name = names
            container = self.containers.get(name)
            if container is None:
                return (1, "", f"Error response from daemon: No such container: {name}")
            container.networks.append(network)
            return (0, "", "")
        if action == "rm":
            (name,) = names
            if name not in self.networks:
                return (1, "", f"Error response from daemon: network {name} not found")
            self.networks.discard(name)
            return (0, "", "")
        return (0, "", "")

    def _create(self, rest: list[str]) -> tuple[int, str, str]:
        if "create" in self.fail:
            return (1, "", "docker create failed")
        name = rest[rest.index("--name") + 1]
        if name in self.containers:
            return (
                1,
                "",
                f"Error response from daemon: The container name {name!r} is already in use",
            )
        env: dict[str, str] = {}
        for flag, value in zip(rest[:-1], rest[1:], strict=False):
            if flag in ("--env", "-e"):
                env[value.partition("=")[0]] = value.partition("=")[2]
        network = rest[rest.index("--network") + 1]
        self.containers[name] = _Container(env=env, networks=[network])
        return (0, uuid.uuid4().hex + "\n", "")

    def _copy(self, source: str, target: str) -> tuple[int, str, str]:
        container = self.containers.get(target.partition(":")[0])
        if container is None:
            return (1, "", f"Error response from daemon: No such container: {target}")
        if "cp" in self.fail:
            return (1, "", "docker cp failed")
        if not Path(source).is_dir():
            return (1, "", f"Could not find the file {source} in this host")
        # Taken now, as `docker cp` takes it: what was copied is the container's after that,
        # whatever happens to the directory it came from.
        container.payload = self._scratch / f"{target.partition(':')[0]}-payload"
        shutil.copytree(source, container.payload)
        return (0, "", "")

    def _start(self, name: str) -> tuple[int, str, str]:
        container = self.containers.get(name)
        if container is None:
            return (1, "", f"Error response from daemon: No such container: {name}")
        if container.payload is None:
            return (1, "", f"Error response from daemon: nothing was copied into {name} to run")
        if "start" in self.fail:
            return (1, "", "docker start failed")
        container.state = "running"
        if not self.live:
            return (0, name, "")
        # Its processes listen on this host's loopback, whatever address it says a container has.
        config = json.loads(container.env[CONFIG_ENV])
        if not self._ports_free(container, config["proxy_port"], config["control_port"]):
            config = _on_own_ports(config)
        if self.die_with is not None:
            self._launch(name, container, config)
        else:
            self._serve(name, container, config)
        return (0, name, "")

    def _serve(self, name: str, container: _Container, config: dict[str, Any]) -> None:
        """Start the entry point on the ports of ``config`` and wait until it listens. `docker
        start` answers for a container that serves, and tests run side by side on one host:
        the look at the ports before is not the entry point's bind, and another process can
        take a port in between. A container that stopped for that is started again on ports
        of its own, as a second container given the same ports is."""
        for _ in range(_STARTS):
            self._launch(name, container, config)
            _listen_for(container)
            if not _lost_its_port(container):
                break
            config = _on_own_ports(config)

    def _end(self, container: _Container) -> None:
        """Stop the container's process, and wait until it has stopped: ten seconds for it to
        stop on its own, and a kill for one that has not."""
        if container.process is not None:
            container.process.terminate()
            try:
                container.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                container.process.kill()
                container.process.wait(timeout=10)

    def _launch(self, name: str, container: _Container, config: dict[str, Any]) -> None:
        """Start the container's process on the ports of ``config``, taking what an earlier
        start of it said as gone."""
        container.proxy_port = config["proxy_port"]
        container.control_port = config["control_port"]
        env = {
            **container.env,
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": str(container.payload),
            CONFIG_ENV: json.dumps(config),
        }
        command = [sys.executable, *_ENTRY]
        if self.die_with is not None:
            command = [sys.executable, "-c", f"import sys; print({self.die_with!r}); sys.exit(1)"]
        container.output = self._scratch / f"{name}.log"
        with container.output.open("wb") as sink:
            container.process = subprocess.Popen(
                command, env=env, stdin=subprocess.DEVNULL, stdout=sink, stderr=subprocess.STDOUT
            )

    def _ports_free(self, container: _Container, *ports: int) -> bool:
        """Whether no container running here has the ports, and nothing else on this host does."""
        given = {
            port
            for other in self.containers.values()
            if other is not container and other.state == "running"
            for port in (other.proxy_port, other.control_port)
        }
        return given.isdisjoint(ports) and _bindable(*ports)

    def _exec(self, name: str, call: list[str], stdin: str | None) -> tuple[int, str, str]:
        assert call[:5] == ["python", "-P", "-s", "-B", "-c"], call
        script, _, method, path, timeout = call[5:]
        if self.deaf:
            return (3, "", "cannot reach the gateway's control endpoint: ConnectionRefusedError")
        container = self.containers.get(name)
        if container is None or container.state != "running":
            return (1, "", f"Error response from daemon: Container {name} is not running")
        if not self.live:
            return self._scripted(container, method, stdin)
        asked = self._control_call(container.control_port, script, method, path, timeout, stdin)
        for _ in range(_STARTS - 1):
            if not _cannot_have_proxy_port(method, asked):
                break
            self._start_again(name, container)
            asked = self._control_call(container.control_port, script, method, path, timeout, stdin)
        return (asked.returncode, asked.stdout, asked.stderr)

    def _control_call(
        self, port: int, script: str, method: str, path: str, timeout: str, stdin: str | None
    ) -> subprocess.CompletedProcess[str]:
        """The control call's script, run by this interpreter as `docker exec` would run it in
        the container, within a minute."""
        return subprocess.run(
            [sys.executable, "-P", "-s", "-B", "-c", script, str(port), method, path, timeout],
            input=stdin,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def _start_again(self, name: str, container: _Container) -> None:
        """Start the container's entry point again, on ports of its own."""
        self._end(container)
        self._serve(name, container, _on_own_ports(json.loads(container.env[CONFIG_ENV])))

    def _scripted(
        self, container: _Container, method: str, stdin: str | None
    ) -> tuple[int, str, str]:
        if method == "GET":
            return (0, "200\n" + json.dumps(self.state_reply), "")
        self.opened.append(json.loads(stdin or "null"))
        config = json.loads(container.env[CONFIG_ENV])
        opened = {
            "base_url": f"http://{self.address}:{config['proxy_port']}",
            "placeholder": _SCRIPTED_PLACEHOLDER,
        }
        return (0, "200\n" + json.dumps(opened), "")

    def _inspect(self, format: str, name: str) -> tuple[int, str, str]:
        container = self.containers.get(name)
        if container is None:
            return (1, "", f"Error response from daemon: No such container: {name}")
        if format.startswith('{{(index .NetworkSettings.Networks "'):
            return (0, self.address + "\n", "")
        assert format == _STATE_FORMAT
        if (
            container.state == "running"
            and container.process is not None
            and container.process.poll() is not None
        ):
            return (0, f"exited {container.process.returncode}\n", "")
        return (0, ("running 0" if container.state == "running" else "created 0") + "\n", "")

    def _stop(self, name: str) -> tuple[int, str, str]:
        container = self.containers.get(name)
        if container is None:
            return (1, "", f"Error response from daemon: No such container: {name}")
        self._end(container)
        container.state = "stopped"
        return (0, name, "")
