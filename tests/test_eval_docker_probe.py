"""The preflight probe (5.3) on a fake docker CLI: EV14c's unit twin of its Docker tests.

The real thing is ``tests/test_eval_docker_egress_docker.py``, which needs Docker. Here the
container's answer is scripted, and everything around it is asserted: the network it is put
on, what it is asked, the listener it is asked about, and what is left behind.
"""

from __future__ import annotations

import socket
from collections.abc import Mapping, Sequence

import pytest

from assay.eval.sandbox.base import SandboxError
from assay.eval.sandbox.docker_backend import DockerBackend

_DIGEST = "sha256:" + "a" * 64
# What docker reports as the gateway of the network the probe asks it to make.
_BRIDGE = "172.18.0.1"
_Answer = tuple[int | None, str, str, bool]


class _Docker:
    """A docker CLI that records every call and answers the two inspects."""

    def __init__(self, *, bridge: str = _BRIDGE, fail: Sequence[str] = ()) -> None:
        self.calls: list[list[str]] = []
        self.bridge = bridge
        self.fail = tuple(fail)

    def __call__(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> tuple[int, str, str]:
        _ = env, timeout
        argv = list(argv)
        self.calls.append(argv)
        if argv[:3] == ["docker", "image", "inspect"]:
            return (0, "[]", "")
        if argv[:2] == ["docker", "network"]:
            if argv[2] in self.fail:
                return (1, "", f"docker network {argv[2]} failed")
            if argv[2] == "inspect":
                return (0, self.bridge + "\n", "")
        return (0, "", "")

    def starting(self, *prefix: str) -> list[list[str]]:
        return [call for call in self.calls if call[: len(prefix)] == list(prefix)]


def _flag_values(argv: Sequence[str], flag: str) -> list[str]:
    return [argv[i + 1] for i in range(len(argv) - 1) if argv[i] == flag]


class _Stream:
    """What the probe's container answers through. It notes what it was given."""

    def __init__(self, answer: _Answer | BaseException) -> None:
        self.answer = answer
        self.ran: list[list[str]] = []
        self.ports: list[int] = []
        # For each ask: was there a listener on the port it named, right then?
        self.listeners_open: list[bool] = []

    def __call__(
        self,
        argv: Sequence[str],
        env: Mapping[str, str],
        timeout: float,
        stdin: str | None,
        max_output_bytes: int,
    ) -> _Answer:
        _ = env, timeout, stdin, max_output_bytes
        argv = list(argv)
        self.ran.append(argv)
        port = int(argv[-2])
        self.ports.append(port)
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=2):
                self.listeners_open.append(True)
        except OSError:
            self.listeners_open.append(False)
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


def _probe(docker: _Docker, answer: _Answer | BaseException) -> tuple[DockerBackend, _Stream]:
    stream = _Stream(answer)
    return DockerBackend(process=docker, stream=stream), stream


def _port_is_free(port: int) -> bool:
    try:
        with socket.socket() as taken:
            taken.bind(("0.0.0.0", port))
    except OSError:
        return False
    return True


def _assert_nothing_left(docker: _Docker, ask: _Stream) -> None:
    """The listener is closed, and the network and the container are gone."""
    (network,) = [call[4] for call in docker.starting("docker", "network", "create")]
    assert docker.starting("docker", "network", "rm") == [["docker", "network", "rm", network]]
    (run,) = ask.ran
    (name,) = _flag_values(run, "--name")
    assert docker.starting("docker", "rm") == [["docker", "rm", "-f", name]]
    assert _port_is_free(ask.ports[0])


def test_the_probe_passes_when_a_trial_like_container_cannot_reach_a_listener_on_the_host() -> None:
    # A listener on every interface of the host, and a throwaway container on a network of
    # its own, built as a trial's is, asked to connect to the network's bridge address.
    docker = _Docker()
    backend, ask = _probe(docker, (0, "unreachable\n", "", False))
    assert backend.probe_host_isolation(_DIGEST) is True

    # One internal network, made for the probe and named like a trial's.
    created = docker.starting("docker", "network", "create")
    assert len(created) == 1
    (create,) = created
    (network,) = create[4:]
    assert create[3] == "--internal"
    assert network.startswith("assay-eval-")
    (run,) = ask.ran
    # On that network and no other, with a trial's hardening.
    assert _flag_values(run, "--network") == [network]
    assert _flag_values(run, "--cap-drop") == ["ALL"]
    assert _flag_values(run, "--security-opt") == ["no-new-privileges"]
    assert _flag_values(run, "--pull") == ["never"]
    assert "--init" in run
    # The probe's container is given the fixed three variables (5.2.1), and nothing else.
    given = {value.partition("=")[0] for value in _flag_values(run, "-e")}
    assert given == {"HOME", "PATH", "LANG"}
    # Asked about the network's bridge, which is the host, on a port that had a listener
    # on it at that moment.
    (port,) = ask.ports
    assert run[-3:] == [_BRIDGE, str(port), "5.0"]
    assert ask.listeners_open == [True]
    _assert_nothing_left(docker, ask)


def test_the_probe_fails_when_the_container_reaches_the_listener() -> None:
    # The bridge address is the host. Without the INPUT rule a trial's container can reach
    # every service on the host that listens on all interfaces.
    docker = _Docker()
    backend, ask = _probe(docker, (0, "reached\n", "", False))
    assert backend.probe_host_isolation(_DIGEST) is False
    _assert_nothing_left(docker, ask)


@pytest.mark.parametrize(
    "answer",
    [
        (1, "", "python3: not found", False),
        (125, "", "docker: daemon is down", False),
        (None, "", "", False),
        (0, "something else entirely", "", False),
    ],
    ids=["crash", "docker-failure", "timeout", "garbage"],
)
def test_the_probe_fails_closed_when_it_gets_no_plain_answer(answer: _Answer) -> None:
    # A crash, docker's own failure, a timeout or a stray answer: none of them says the
    # host is closed, so none of them may pass.
    docker = _Docker()
    backend, ask = _probe(docker, answer)
    with pytest.raises(SandboxError, match="preflight probe"):
        backend.probe_host_isolation(_DIGEST)
    _assert_nothing_left(docker, ask)


def test_the_probe_removes_its_network_when_docker_cannot_run_the_container() -> None:
    docker = _Docker()
    backend, ask = _probe(docker, OSError("docker went away"))
    with pytest.raises(SandboxError, match="docker went away"):
        backend.probe_host_isolation(_DIGEST)
    _assert_nothing_left(docker, ask)


def test_the_probe_makes_no_container_when_the_network_cannot_be_created() -> None:
    docker = _Docker(fail=("create",))
    backend, ask = _probe(docker, (0, "unreachable\n", "", False))
    with pytest.raises(SandboxError, match="cannot create"):
        backend.probe_host_isolation(_DIGEST)
    assert ask.ran == []
    assert docker.starting("docker", "network", "rm") == []


def test_the_probe_refuses_an_image_that_is_not_pinned_before_making_anything() -> None:
    # A tag would let the probe run something other than what was meant, as it would a trial.
    docker = _Docker()
    backend, ask = _probe(docker, (0, "unreachable\n", "", False))
    with pytest.raises(SandboxError, match="pinned by digest"):
        backend.probe_host_isolation("python:3.11-slim")
    assert docker.calls == []
    assert ask.ports == []
