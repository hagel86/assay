"""The stage the hostile-agent tests run on.

- **A provider**, ``provider.test``, in a container: the test's model API. The gateway
  forwards to an ``https`` address and to nothing else, so the test makes a certificate
  authority, signs the provider's certificate with it, and puts the authority in the trust
  store of each gateway container. The provider is attached, by that name, to each gateway's
  outbound network.
``Backend`` is the Docker backend with the wiring: after it makes a trial's sandbox it puts
the provider on that trial's gateway's own network and has the gateway trust the test's
authority. Nothing under ``src/`` knows of any of this.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import shutil
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from test_eval_docker_egress_docker import _MADE_UP, _MADE_UP_ENV, _docker

from assay.eval.sandbox.base import (
    CredentialBinding,
    SandboxHandle,
    SandboxLimits,
    SandboxSpec,
)
from assay.eval.sandbox.docker_backend import DockerBackend, DockerHandle
from assay.eval.sandbox.gateway_container import ContainerGateway
from assay.eval.types import UpstreamSpec

PROVIDER_HOST = "provider.test"
PROVIDER_PORT = 8443
BASE_URL = f"https://{PROVIDER_HOST}:{PROVIDER_PORT}"
UPSTREAM = UpstreamSpec(credential="sub", base_url=BASE_URL, paths=("/v1/messages",))
# The credential of every trial in these tests: where the gateway reads the real token.
BINDING = CredentialBinding(
    name="sub", env_var="CLAUDE_CODE_OAUTH_TOKEN", hosts=(PROVIDER_HOST,), source_env=_MADE_UP_ENV
)
LIMITS = SandboxLimits(cpus=1.0, memory_mb=512, pids=128, tmp_mb=64, max_tree_mb=50)
MODEL = "claude-sonnet-4-5"
# Where a stock Python image keeps, as one file, the certificates it trusts.
TRUST_STORE = "/etc/ssl/certs/ca-certificates.crt"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def source(name: str) -> str:
    """One of this package's scripts, as text to run in a container."""
    return (Path(__file__).with_name(name)).read_text(encoding="utf-8")


def _openssl(*argv: str) -> None:
    if shutil.which("openssl") is None:
        pytest.skip("openssl is not installed: the provider's certificate cannot be made here")
    subprocess.run(["openssl", *argv], check=True, capture_output=True, text=True)


@contextmanager
def _authority(where: Path) -> Iterator[bytes]:
    """A certificate authority of the test's own, and the provider's certificate it signs.

    What is yielded is the authority in PEM: what each gateway container is given to trust.
    """
    where.mkdir(parents=True)
    _openssl(
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-keyout",
        str(where / "ca-key.pem"),
        "-out",
        str(where / "ca.pem"),
        "-days",
        "2",
        "-subj",
        "/CN=assay test authority",
    )
    _openssl(
        "req",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-keyout",
        str(where / "key.pem"),
        "-out",
        str(where / "ask.csr"),
        "-subj",
        f"/CN={PROVIDER_HOST}",
    )
    (where / "ext.cnf").write_text(f"subjectAltName=DNS:{PROVIDER_HOST}\n", encoding="utf-8")
    _openssl(
        "x509",
        "-req",
        "-in",
        str(where / "ask.csr"),
        "-CA",
        str(where / "ca.pem"),
        "-CAkey",
        str(where / "ca-key.pem"),
        "-CAcreateserial",
        "-out",
        str(where / "cert.pem"),
        "-days",
        "2",
        "-extfile",
        str(where / "ext.cnf"),
    )
    # The provider's key is the container's to read, and the container's user is not the one
    # that made it. OpenSSL 3 writes a private key readable by its maker alone.
    (where / "key.pem").chmod(0o644)
    yield (where / "ca.pem").read_bytes()


def _both_streams(name: str) -> str:
    """What a container said on either stream: its records, and a crash's own words."""
    done = subprocess.run(
        ["docker", "logs", name], capture_output=True, text=True, timeout=60, check=False
    )
    return done.stdout + done.stderr


def _wait_listening(name: str) -> None:
    deadline = time.monotonic() + 20
    while True:
        said = _both_streams(name)
        if '"listening"' in said:
            return
        state = _docker(["inspect", "--format", "{{.State.Status}}", name]).strip()
        if state != "running" or time.monotonic() >= deadline:
            pytest.fail(
                f"{name} did not say it is listening (it is {state}). It said: {said[-600:]}"
            )
        time.sleep(0.05)


class _Peer:
    """A container of the test's own: what it was asked, as it wrote it down."""

    def __init__(self, name: str) -> None:
        self.name = name

    def asked(self) -> list[dict[str, Any]]:
        records = []
        for line in _docker(["logs", self.name]).splitlines():
            if not line.startswith("{"):
                pytest.fail(f"{self.name} said something that is not a record: {line[:200]}")
            records.append(json.loads(line))
        return [record for record in records if "listening" not in record]


@dataclass
class Stage:
    """The provider, and the authority the gateways are made to trust."""

    work: Path
    image: str
    authority: bytes
    provider: _Peer
    gateways: list[ContainerGateway] = field(default_factory=list)
    # Each gateway's own network, which the provider was put on.
    out_networks: list[str] = field(default_factory=list)

    def take_provider_off(self) -> None:
        """The provider off every gateway network it was put on, and each of them that has
        nothing left on it taken away. A network with something on it is not removed, and
        the gateway's own taking-away knows nothing of the provider."""
        for network in self.out_networks:
            # A call of the test's own, failing as one (pytest's, which is not an Exception
            # either): taken as nothing here, since what is left is asked of the daemon below.
            with contextlib.suppress(BaseException):
                _docker(["network", "disconnect", network, self.provider.name])
        for network in self.out_networks:
            with contextlib.suppress(BaseException):
                _docker(["network", "rm", network])

    # Each gateway's placeholder, taken while its session is open: gone with the sandbox.
    placeholders: list[str] = field(default_factory=list)

    def mode(self, what: str) -> None:
        """What the provider answers from now on: a status, ``5xx``, or ``hold``."""
        _docker(
            ["exec", self.provider.name, "python", "-c", f"open('/tmp/mode', 'w').write({what!r})"]
        )

    def trust_the_authority(self, gateway: ContainerGateway) -> None:
        """The gateway container's trust store: its own certificates, the test's authority
        after them."""
        had = _docker(["exec", gateway.name, "cat", TRUST_STORE])
        merged = self.work / f"trust-{len(self.gateways)}.pem"
        merged.write_bytes(had.encode() + self.authority)
        _docker(["cp", str(merged), f"{gateway.name}:{TRUST_STORE}"])


# Called when a trial's sandbox is made, before anything runs in it.
Wired = Callable[[DockerHandle], None]


class Backend(DockerBackend):
    """The Docker backend, with the test's provider on each gateway's own network, by name,
    and the test's authority in each gateway's trust."""

    def __init__(self, stage: Stage, *, gateway_image: str, wired: Wired | None = None) -> None:
        super().__init__(
            upstreams=(UPSTREAM,), gateway_image=gateway_image, environ={_MADE_UP_ENV: _MADE_UP}
        )
        self.stage = stage
        self._wired = wired

    def destroy(self, handle: SandboxHandle) -> None:
        self.stage.take_provider_off()
        super().destroy(handle)

    def create(self, spec: SandboxSpec) -> DockerHandle:
        handle = super().create(spec)
        assert isinstance(handle, DockerHandle)
        try:
            gateway = handle.gateway
            assert isinstance(gateway, ContainerGateway)
            _docker(
                [
                    "network",
                    "connect",
                    "--alias",
                    PROVIDER_HOST,
                    gateway.outbound,
                    self.stage.provider.name,
                ]
            )
            self.stage.trust_the_authority(gateway)
            self.stage.gateways.append(gateway)
            self.stage.out_networks.append(gateway.outbound)
            session = gateway.session
            assert session is not None
            self.stage.placeholders.append(session.placeholder)
            if self._wired is not None:
                self._wired(handle)
        except BaseException:
            self.destroy(handle)
            raise
        return handle


@contextmanager
def stage(image: str, work: Path) -> Iterator[Stage]:
    """The provider, up for as long as the test needs it. On the way out, nothing of the
    stage is to be left on the daemon, and the stage says so if anything is."""
    network = f"assay-test-peers-{uuid.uuid4().hex[:8]}"
    provider = _Peer(f"assay-test-provider-{uuid.uuid4().hex[:8]}")
    made: Stage | None = None

    def take_away() -> list[str]:
        with contextlib.suppress(BaseException):
            _docker(["rm", "-f", provider.name])
        with contextlib.suppress(BaseException):
            _docker(["network", "rm", network])
        if made is None:
            return []
        named = _docker(["network", "ls", "--format", "{{.Name}}"]).split()
        return [name for name in made.out_networks if name in named]

    _docker(["network", "create", network])
    try:
        with _authority(work / "certs") as authority:
            _docker(
                [
                    "run",
                    "-d",
                    "--name",
                    provider.name,
                    "--pull",
                    "never",
                    "--network",
                    network,
                    "--user",
                    "65534:65534",
                    "-v",
                    f"{work / 'certs'}:/srv:ro",
                    image,
                    "python",
                    "-u",
                    "-c",
                    source("provider.py"),
                    str(PROVIDER_PORT),
                    "/srv/cert.pem",
                    "/srv/key.pem",
                    sha(_MADE_UP),
                ]
            )
            _wait_listening(provider.name)
            made = Stage(
                work=work,
                image=image,
                authority=authority,
                provider=provider,
            )
            yield made
    except BaseException:
        # What failed inside is the failure; the stage is still taken away.
        take_away()
        raise
    left = take_away()
    assert left == [], f"the stage left gateway networks behind: {left}"
