"""Opt-in Docker integration tests for EV14c: the isolation of a trial with egress.

Deselected unless ``-m integration``, and skipped one by one, saying why, unless the host
has what they need:

- Docker, and ``ASSAY_TEST_BASE_IMAGE``: a digest-pinned image with ``python3`` in it.
- For the two tests that set the host rule: ``iptables``, and the right to change it.

**Written on a machine without Docker. None of this has been run against a daemon.** The
first run on the Docker host is a test of these tests as much as of the isolation.

The check with a real harness, and ``docs/DOCKER-EGRESS.md``, follow in the next PR.
"""

from __future__ import annotations

import http.client
import json
import os
import shutil
import socket
import subprocess
import threading
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from assay.eval.sandbox.base import (
    CredentialBinding,
    EgressRule,
    SandboxError,
    SandboxLimits,
    SandboxSpec,
)
from assay.eval.sandbox.docker_backend import DockerBackend, DockerHandle
from assay.eval.types import UpstreamSpec

pytestmark = pytest.mark.integration

_IMAGE_ENV = "ASSAY_TEST_BASE_IMAGE"
_TOKEN_ENV = "ASSAY_TEST_MODEL_TOKEN"
_HOST = "api.anthropic.com"
_UPSTREAM = UpstreamSpec(credential="sub", base_url=f"https://{_HOST}", paths=("/v1/messages",))
# Seconds a container waits before it calls a connection impossible. A rule that drops a
# packet instead of refusing it makes the container wait out the whole time.
_WAIT = 5

_LIMITS = SandboxLimits(cpus=1.0, memory_mb=512, pids=128, tmp_mb=64, max_tree_mb=50)
_BINDING = CredentialBinding(
    name="sub", env_var="CLAUDE_CODE_OAUTH_TOKEN", hosts=(_HOST,), source_env=_TOKEN_ENV
)

# What a container tries, and what it reports. After its own gateway's URL it is given
# triples of (name, host, port) to try to connect to.
_TRY = f"""\
import json, socket, sys
from urllib.parse import urlsplit
def connect(host, port):
    socket.create_connection((host, int(port)), timeout={_WAIT}).close()
def lookup(host, port):
    socket.getaddrinfo(host, int(port))
def attempt(fn, *args):
    try:
        fn(*args)
        return "reached"
    except OSError as exc:
        return f"unreachable: {{type(exc).__name__}}: {{exc}}"
own = urlsplit(sys.argv[1])
out = {{"own_gateway": attempt(connect, own.hostname, own.port),
       "public_ip": attempt(connect, "1.1.1.1", 80),
       "public_dns": attempt(lookup, "api.anthropic.com", 443)}}
for name, host, port in zip(sys.argv[2::3], sys.argv[3::3], sys.argv[4::3]):
    out[name] = attempt(connect, host, port)
print(json.dumps(out))
"""


def _image() -> str:
    """The image the tests run in, or a skip that says what is missing."""
    if shutil.which("docker") is None:
        pytest.skip("docker CLI is not installed")
    image = os.environ.get(_IMAGE_ENV, "")
    if not image:
        pytest.skip(f"{_IMAGE_ENV} (a digest-pinned image with python3 in it) is not set")
    return image


def _docker(argv: Sequence[str], *, timeout: float = 180.0) -> str:
    """One docker CLI call to the end. Its failure is the test's, with what docker said."""
    done = subprocess.run(
        ["docker", *argv], capture_output=True, text=True, timeout=timeout, check=False
    )
    if done.returncode != 0:
        pytest.fail(f"docker {' '.join(argv[:3])} failed ({done.returncode}): {done.stderr[:400]}")
    return done.stdout


def _from_container(network: str, image: str, base_url: str, *targets: object) -> dict[str, str]:
    """What a throwaway container on ``network`` can reach, by name."""
    out = _docker(
        [
            "run",
            "--rm",
            "--pull",
            "never",
            "--network",
            network,
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--init",
            image,
            "python3",
            "-c",
            _TRY,
            base_url,
            *(str(target) for target in targets),
        ]
    )
    seen: dict[str, str] = json.loads(out)
    return seen


def _no_upstream(host: str, port: int, timeout: float) -> http.client.HTTPConnection:
    """The gateway's upstream connection in the tests that must not reach a model API."""
    raise AssertionError(f"the gateway tried to reach {host}:{port}")


@contextmanager
def _trial(image: str, work: Path, name: str) -> Iterator[DockerHandle]:
    """A sandbox exactly as a credentialed trial gets one, torn down afterwards."""
    work.mkdir(parents=True)
    backend = DockerBackend(upstreams=(_UPSTREAM,), gateway_connection_factory=_no_upstream)
    try:
        made = backend.create(
            SandboxSpec(
                name=name,
                image=image,
                work_tree=work,
                input_files={},
                bundle=None,
                env={},
                limits=_LIMITS,
                egress=(EgressRule(host=_HOST, port=443),),
                credentials=(_BINDING,),
                allowed_models=("m1",),
            )
        )
    except SandboxError as exc:
        if _cannot_listen(exc):
            pytest.skip(
                "this host cannot run the gateway where the design puts it, on the network's "
                "bridge address. The daemon runs in a virtual machine there "
                "(docs/DOCKER-EGRESS.md, 2.3): " + str(exc)
            )
        raise
    assert isinstance(made, DockerHandle)
    try:
        yield made
    finally:
        backend.destroy(made)


def _cannot_listen(exc: SandboxError) -> bool:
    """Whether the gateway could not be given the bridge address of its network.

    On a host whose daemon runs in a virtual machine the address belongs to the machine, not
    to the host (docs/DOCKER-EGRESS.md, 2.3). Such a host cannot run the gateway where the
    design puts it, and that is not something these tests can show anything about.
    """
    return "assign requested address" in str(exc)


def _bridge_and_port(handle: DockerHandle) -> tuple[str, int]:
    """Where the trial's gateway listens: the network's bridge address, which is the host."""
    target = urlsplit(handle.vars["base_url"])
    assert target.hostname is not None and target.port is not None
    return target.hostname, target.port


def _network(handle: DockerHandle) -> str:
    assert handle.network_name is not None
    return handle.network_name


def _subnet(network: str) -> str:
    return _docker(
        ["network", "inspect", "--format", "{{(index .IPAM.Config 0).Subnet}}", network]
    ).strip()


def _iptables(args: Sequence[str], *, must: bool = True) -> None:
    """Change the host's firewall. Without the right to, the test skips and says so."""
    if shutil.which("iptables") is None:
        if must:
            pytest.skip("iptables is not installed: the host rule cannot be set here")
        return
    done = subprocess.run(
        ["iptables", *args], capture_output=True, text=True, timeout=30, check=False
    )
    if done.returncode != 0 and must:
        pytest.skip(f"cannot change the host's firewall (needs root): {done.stderr.strip()[:200]}")


@contextmanager
def _host_listener() -> Iterator[int]:
    """A second service of the host, on every interface, as the gateway is not.

    It takes every connection that reaches it and closes it. A listener that never
    accepted would fill its backlog with the first probe, and the next one would time
    out whatever the firewall does.
    """
    listener = socket.socket()
    listener.bind(("0.0.0.0", 0))
    listener.listen(16)
    listener.settimeout(0.2)
    stop = threading.Event()

    def serve() -> None:
        while not stop.is_set():
            try:
                reached, _ = listener.accept()
            except OSError:
                continue
            reached.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield listener.getsockname()[1]
    finally:
        stop.set()
        thread.join(timeout=5)
        listener.close()


@contextmanager
def _host_rule(subnet: str, bridge: str, port: int) -> Iterator[None]:
    """The INPUT rule of docs/DOCKER-EGRESS.md, for one trial.

    Its subnet may reach its own gateway's port on its own bridge address, and nothing else
    on the host. It is taken away afterwards whatever happens.
    """
    chain = f"ASSAY-EVAL-TEST-{uuid.uuid4().hex[:8]}"
    _iptables(["-N", chain])
    try:
        _iptables(["-A", chain, "-d", bridge, "-p", "tcp", "--dport", str(port), "-j", "ACCEPT"])
        _iptables(["-A", chain, "-j", "DROP"])
        _iptables(["-I", "INPUT", "1", "-s", subnet, "-j", chain])
        yield
    finally:
        _iptables(["-D", "INPUT", "-s", subnet, "-j", chain], must=False)
        _iptables(["-F", chain], must=False)
        _iptables(["-X", chain], must=False)


def test_a_trial_reaches_its_gateway_and_neither_a_public_ip_nor_a_public_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    image = _image()
    monkeypatch.setenv(_TOKEN_ENV, "not-a-real-token")
    with _trial(image, tmp_path / "w", "ev14c-reach") as handle:
        seen = _from_container(_network(handle), image, handle.vars["base_url"])
    assert seen["own_gateway"] == "reached", seen
    # An internal network has no route out and no DNS: the rest of the world is absent.
    assert seen["public_ip"].startswith("unreachable"), seen
    assert seen["public_dns"].startswith("unreachable"), seen


def test_the_host_rule_closes_the_host_to_a_trial_and_leaves_its_own_gateway_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A second service of the host, listening on every interface as the gateway does not.
    # Without the rule a trial's container reaches it through the bridge address, which is
    # the host. With the rule it does not, and the trial's own gateway is still reached.
    image = _image()
    monkeypatch.setenv(_TOKEN_ENV, "not-a-real-token")
    with _host_listener() as second_port, _trial(image, tmp_path / "w", "ev14c-rule") as handle:
        bridge, gateway_port = _bridge_and_port(handle)
        target = ("second_listener", bridge, second_port)

        def reach() -> dict[str, str]:
            return _from_container(_network(handle), image, handle.vars["base_url"], *target)

        without = reach()
        if without["second_listener"] != "reached":
            pytest.skip(
                "this host already drops a container's packets to the host's own services, "
                f"so the rule has nothing left to close here. What the container saw: "
                f"{without['second_listener']}"
            )
        with _host_rule(_subnet(_network(handle)), bridge, gateway_port):
            with_rule = reach()
    assert with_rule["second_listener"].startswith("unreachable"), with_rule
    assert with_rule["own_gateway"] == "reached", with_rule
    assert with_rule["public_ip"].startswith("unreachable"), with_rule


def test_one_trials_container_cannot_reach_another_trials_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    image = _image()
    monkeypatch.setenv(_TOKEN_ENV, "not-a-real-token")
    with (
        _trial(image, tmp_path / "a", "ev14c-first") as first,
        _trial(image, tmp_path / "b", "ev14c-second") as second,
    ):
        target = ("other_gateway", *_bridge_and_port(first))

        def from_the_second() -> dict[str, str]:
            return _from_container(_network(second), image, second.vars["base_url"], *target)

        without = from_the_second()
        if without["other_gateway"] == "reached":
            # Nothing stops it on this host as it is. The second trial's rule does: that
            # subnet may reach its own gateway and nothing else of the host.
            with _host_rule(_subnet(_network(second)), *_bridge_and_port(second)):
                with_rule = from_the_second()
            assert with_rule["other_gateway"].startswith("unreachable"), with_rule
            assert with_rule["own_gateway"] == "reached", with_rule
        else:
            assert without["own_gateway"] == "reached", without
