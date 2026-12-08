"""Acceptance tests for EV14b (1 and 2 of 3): a trial's network, gateway and
placeholder, and what the gateway reports back about the trial.

Since option B the gateway is a container. Every docker call here goes to
``FakeGatewayDocker``, whose gateway containers are the real entry point started beside the
test. So a gateway a test does not script is the real proxy, reached over HTTP, steered by
the calls the harness will make on a real container.
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import socket
import subprocess
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlsplit

import pytest

from assay.docker import StreamingRunner
from assay.eval.gateway import GatewayDenial, TokenUsage
from assay.eval.gateway import (
    UsageMeter as GatewayMeter,
)
from assay.eval.sandbox import docker_backend
from assay.eval.sandbox.base import (
    BackendUnsupported,
    CredentialBinding,
    EgressDenial,
    EgressRule,
    SandboxError,
    SandboxLimits,
    SandboxSpec,
    UsageMeter,
    check_backend_contract,
)
from assay.eval.sandbox.docker_backend import DockerBackend, DockerHandle
from assay.eval.sandbox.gateway_container import ContainerGateway
from assay.eval.types import CredentialSpec, UpstreamSpec
from assay.testing.fake_gateway_docker import GATEWAY_IMAGE as _GATEWAY_IMAGE
from assay.testing.fake_gateway_docker import FakeGatewayDocker

_DIGEST = "sha256:" + "a" * 64
_LIMITS = SandboxLimits(cpus=1.0, memory_mb=512, pids=128, tmp_mb=64, max_tree_mb=50)
_HOST = "api.anthropic.com"
_TOKEN_ENV = "ASSAY_TEST_MODEL_TOKEN"
_CANARY = "sk-ant-oat01-CANARY-REAL-TOKEN-0123456789abcdef"
_BINDING = CredentialBinding(
    name="sub", env_var="CLAUDE_CODE_OAUTH_TOKEN", hosts=(_HOST,), source_env=_TOKEN_ENV
)
_UPSTREAM = UpstreamSpec(credential="sub", base_url=f"https://{_HOST}", paths=("/v1/messages",))
# What the docker CLI reports as a gateway container's address: this host's loopback, where
# the double's gateway containers really listen.
_ADDRESS = "127.0.0.1"


@pytest.fixture
def docker() -> Iterator[FakeGatewayDocker]:
    made = FakeGatewayDocker()
    yield made
    made.shutdown()


def _stream(docker: FakeGatewayDocker, ran: list[list[str]] | None = None) -> StreamingRunner:
    """The streamed runner: an agent's run is recorded, a control call goes to the double."""

    def run(
        argv: Sequence[str],
        env: Mapping[str, str],
        timeout: float,
        stdin: str | None,
        max_output_bytes: int,
    ) -> tuple[int | None, str, str, bool]:
        if argv[:2] == ["docker", "exec"]:
            return docker.stream(argv, env, timeout, stdin, max_output_bytes)
        if ran is not None:
            ran.append(list(argv))
        return (0, "", "", False)

    return run


def _flag_values(argv: Sequence[str], flag: str) -> list[str]:
    return [argv[i + 1] for i in range(len(argv) - 1) if argv[i] == flag]


def _env_flags(argv: Sequence[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for i in range(len(argv) - 1):
        if argv[i] == "-e":
            key, _, value = argv[i + 1].partition("=")
            out[key] = value
    return out


def _spec(work: Path, **what: Any) -> SandboxSpec:
    work.mkdir(parents=True, exist_ok=True)
    base: dict[str, Any] = {
        "name": "t1",
        "image": _DIGEST,
        "work_tree": work,
        "input_files": {},
        "bundle": None,
        "env": {},
        "limits": _LIMITS,
        "egress": (EgressRule(host=_HOST, port=443),),
        "credentials": (_BINDING,),
        "allowed_models": ("m1",),
    }
    return SandboxSpec(**{**base, **what})


def _backend(
    docker: FakeGatewayDocker,
    *,
    ran: list[list[str]] | None = None,
    environ: Mapping[str, str] | None = None,
    upstreams: Sequence[UpstreamSpec] = (_UPSTREAM,),
    gateway_factory: Any = None,
    gateway_image: str = _GATEWAY_IMAGE,
) -> DockerBackend:
    return DockerBackend(
        stream=_stream(docker, ran),
        process=docker,
        upstreams=tuple(upstreams),
        environ={_TOKEN_ENV: _CANARY} if environ is None else environ,
        gateway_image=gateway_image,
        gateway_factory=gateway_factory,
    )


class _FakeSession:
    def __init__(self) -> None:
        self.placeholder = "fake-placeholder-0123456789"
        self.provider_signal: str | None = None
        self.usage = GatewayMeter()
        self.denials: tuple[GatewayDenial, ...] = ()
        self.denials_counted: tuple[tuple[int, str, int], ...] = ()

    def refresh(self) -> bool:
        return True


class _FakeGateway:
    """Stands in for the gateway where a test needs to script what the session reports."""

    def __init__(self, credential: CredentialSpec, upstream: UpstreamSpec, network: str) -> None:
        self.credential = credential
        self.upstream = upstream
        self.network = network
        self.address: tuple[str, int] = (_ADDRESS, 1)
        self.base_url = f"http://{_ADDRESS}:1"
        self.session: _FakeSession | None = None
        self.opened: tuple[tuple[str, ...], int | None] | None = None
        self.closed = False

    def start(self) -> None:
        return None

    def open_session(
        self,
        *,
        allowed_models: Sequence[str],
        token_budget: int | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> _FakeSession:
        name = self.credential.source_env or ""
        if not (os.environ if environ is None else environ).get(name, "").strip():
            raise SandboxError(f"environment variable {name} is not set")
        self.opened = (tuple(allowed_models), token_budget)
        self.session = _FakeSession()
        return self.session

    def close(self) -> None:
        self.closed = True


def _request(
    base_url: str, *, path: str, placeholder: str | None, body: bytes = b'{"model":"m1"}'
) -> int:
    """One request to a trial's gateway, as the agent's harness would send it."""
    headers = {"Content-Type": "application/json"}
    if placeholder is not None:
        headers["Authorization"] = f"Bearer {placeholder}"
    target = urlsplit(base_url)
    assert target.hostname is not None and target.port is not None
    conn = http.client.HTTPConnection(target.hostname, target.port, timeout=10)
    try:
        conn.request("POST", path, body=body, headers=headers)
        return conn.getresponse().status
    finally:
        conn.close()


def _listening(address: tuple[str, int]) -> bool:
    try:
        with socket.create_connection(address, timeout=1):
            return True
    except OSError:
        return False


def _run(backend: DockerBackend, handle: Any) -> Any:
    return backend.exec(
        handle, ["/bin/agent"], stdin=None, timeout=timedelta(seconds=5), max_output_bytes=4096
    )


def _address_of(base_url: str) -> tuple[str, int]:
    target = urlsplit(base_url)
    assert target.hostname is not None and target.port is not None
    return target.hostname, target.port


def test_egress_creates_an_internal_network_and_the_container_joins_it_alone(
    tmp_path: Path, docker: FakeGatewayDocker
) -> None:
    ran: list[list[str]] = []
    backend = _backend(docker, ran=ran)
    handle = backend.create(_spec(tmp_path / "w"))
    assert isinstance(handle, DockerHandle)
    try:
        gateway = handle.gateway
        assert isinstance(gateway, ContainerGateway)
        network = handle.network_name
        assert network is not None and network.startswith("assay-eval-")
        # One internal network for the trial, and one with a way out for its gateway.
        assert docker.starting("docker", "network", "create") == [
            ["docker", "network", "create", "--internal", network],
            ["docker", "network", "create", gateway.outbound],
        ]

        _run(backend, handle)
        (run,) = ran
        assert _flag_values(run, "--network") == [network]
        assert handle.vars["base_url"].startswith(f"http://{_ADDRESS}:")
        # The container gets the placeholder under the credential's variable. The real
        # token is on the host, in the gateway, and nowhere in what Docker is given: not in
        # any argv, not in any environment of a docker CLI call, and on exactly one stdin,
        # which is the call that opens the session.
        env = _env_flags(run)
        assert env["CLAUDE_CODE_OAUTH_TOKEN"] == handle.vars["credential"]
        assert _CANARY not in " ".join(run)
        assert _CANARY not in json.dumps(docker.calls) + json.dumps(docker.call_envs)
        assert [s for s in docker.stdins if s and _CANARY in s] != []
        assert sum(1 for s in docker.stdins if s and _CANARY in s) == 1
    finally:
        backend.destroy(handle)
    # Both networks are the backend's to remove. Both containers go: the trial's, then the
    # gateway's own, which the gateway takes away itself.
    removed = sorted(call[-1] for call in docker.starting("docker", "network", "rm"))
    assert removed == sorted([network, gateway.outbound])
    assert docker.starting("docker", "rm") == [
        ["docker", "rm", "-f", handle.container_name],
        ["docker", "rm", "-f", gateway.name],
    ]
    assert backend.active_handles == 0


def test_without_egress_the_container_has_no_network_and_no_gateway_is_started(
    tmp_path: Path, docker: FakeGatewayDocker
) -> None:
    ran: list[list[str]] = []
    backend = _backend(docker, ran=ran)
    handle = backend.create(_spec(tmp_path / "w", egress=(), credentials=()))
    try:
        _run(backend, handle)
        assert _flag_values(ran[-1], "--network") == ["none"]
        assert "base_url" not in handle.vars
        assert "credential" not in handle.vars
        assert docker.starting("docker", "network") == []
    finally:
        backend.destroy(handle)


def test_two_trials_get_different_placeholders_and_the_token_is_in_no_handle(
    tmp_path: Path, docker: FakeGatewayDocker
) -> None:
    backend = _backend(docker)
    first = backend.create(_spec(tmp_path / "a", name="t1"))
    second = backend.create(_spec(tmp_path / "b", name="t2"))
    try:
        assert first.vars["credential"] != second.vars["credential"]
        assert first.vars["base_url"] != second.vars["base_url"]
        for handle in (first, second):
            assert _CANARY not in repr(handle)
            assert _CANARY not in json.dumps(dict(handle.vars))
    finally:
        backend.destroy(first)
        backend.destroy(second)


def test_what_the_gateway_cannot_serve_is_refused_before_anything_is_made(
    tmp_path: Path, docker: FakeGatewayDocker
) -> None:
    other = EgressRule(host="api.openai.com", port=443)
    one_upstream = _backend(docker)
    cases: list[tuple[DockerBackend, SandboxSpec]] = [
        # Two distinct hosts; the second is not one the credential is for either.
        (one_upstream, _spec(tmp_path / "two", egress=(EgressRule(host=_HOST), other))),
        (one_upstream, _spec(tmp_path / "nocred", credentials=())),
        (one_upstream, _spec(tmp_path / "nomodels", allowed_models=())),
        (_backend(docker, upstreams=()), _spec(tmp_path / "noupstream")),
        # No image for the gateway to run in.
        (_backend(docker, gateway_image=""), _spec(tmp_path / "noimage")),
    ]
    for backend, spec in cases:
        with pytest.raises(BackendUnsupported):
            backend.create(spec)
        assert backend.active_handles == 0
    assert docker.calls == []


def test_denials_are_the_gateways_refusals_and_nothing_else(
    tmp_path: Path, docker: FakeGatewayDocker, caplog: pytest.LogCaptureFixture
) -> None:
    backend = _backend(docker)
    handle = backend.create(_spec(tmp_path / "w"))
    # The proxy's own lines about the requests come back into the harness's log when the
    # trial is taken away, so that is inside what is looked at too.
    with caplog.at_level(logging.INFO, logger="assay.eval.gateway"):
        try:
            _run(backend, handle)
            base_url, placeholder = handle.vars["base_url"], handle.vars["credential"]
            assert _request(base_url, path="/v1/messages", placeholder=None) == 401
            assert _request(base_url, path="/admin", placeholder=placeholder) == 404
            refused = _request(
                base_url,
                path="/v1/messages",
                placeholder=placeholder,
                body=b'{"model":"another-model"}',
            )
            assert refused == 403
            denials = backend.denials(handle)
        finally:
            backend.destroy(handle)
    address = _address_of(base_url)
    assert [(d.host, d.port, d.reason) for d in denials] == [
        (*address, "bad_credential"),
        (*address, "path"),
        (*address, "model_not_allowed"),
    ]
    assert all(isinstance(d.time, datetime) for d in denials)
    # After destroy it is the snapshot still: the session itself is gone by then.
    assert backend.denials(handle) == denials
    assert _CANARY not in caplog.text
    assert placeholder not in caplog.text


def test_a_trial_refused_hundreds_of_times_is_read_back_and_counted_in_full(
    tmp_path: Path, docker: FakeGatewayDocker
) -> None:
    # A session's state is read through a call whose answer is capped at 64 KiB. With
    # every refusal said one by one, some 700 of them went past the cap: the state could
    # no longer be read, and a trial that had run to its end was the infrastructure's
    # failure. So the first are said one by one and the rest only counted.
    backend = _backend(docker)
    handle = backend.create(_spec(tmp_path / "w"))
    try:
        _run(backend, handle)
        base_url = handle.vars["base_url"]
        for _ in range(800):
            assert _request(base_url, path="/v1/messages", placeholder=None) == 401
        result = _run(backend, handle)
        denials = backend.denials(handle)
    finally:
        backend.destroy(handle)
    assert result.exit_code == 0
    assert result.provider_signal is None
    address = _address_of(base_url)
    assert 0 < len(denials) <= 256
    assert [(d.host, d.port, d.reason) for d in denials] == [(*address, "bad_credential")] * len(
        denials
    )
    # The list is the first of them. The count is of every one.
    assert denials.counted == (("bad_credential", 800),)
    assert denials.total == 800


def test_exec_reports_the_gateways_usage_signal_and_denials(
    tmp_path: Path, docker: FakeGatewayDocker
) -> None:
    made: list[_FakeGateway] = []

    def factory(credential: CredentialSpec, upstream: UpstreamSpec, network: str) -> _FakeGateway:
        gateway = _FakeGateway(credential, upstream, network)
        made.append(gateway)
        return gateway

    backend = _backend(docker, gateway_factory=factory)
    handle = backend.create(_spec(tmp_path / "w"))
    assert isinstance(handle, DockerHandle)
    (gateway,) = made
    session = gateway.session
    assert session is not None
    assert gateway.credential.name == "sub"
    assert gateway.upstream == _UPSTREAM
    assert gateway.network == handle.network_name
    assert gateway.opened == (("m1",), None)
    try:
        session.usage.tokens = TokenUsage(25, 150, 3, 7)
        session.provider_signal = "provider_limit"
        at = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
        session.denials = (GatewayDenial(at, 401, "bad_credential"),)
        result = _run(backend, handle)
        # Input side: input tokens and both cache counts. Output: output tokens.
        assert result.usage == UsageMeter(input_tokens=35, output_tokens=150, known=True)
        assert result.provider_signal == "provider_limit"
        assert backend.denials(handle) == (
            EgressDenial(time=at, host=_ADDRESS, port=1, reason="bad_credential"),
        )

        # Usage the gateway could not read all of is reported as not known, not as zero.
        session.usage.unknown = True
        session.provider_signal = "credential_rejected"
        result = _run(backend, handle)
        assert result.usage == UsageMeter(input_tokens=35, output_tokens=150, known=False)
        assert result.provider_signal == "credential_rejected"
    finally:
        backend.destroy(handle)
    assert gateway.closed is True

    plain = backend.create(_spec(tmp_path / "plain", egress=(), credentials=()))
    try:
        result = _run(backend, plain)
        assert result.usage is None
        assert result.provider_signal is None
    finally:
        backend.destroy(plain)


def test_the_per_trial_token_cap_is_given_to_the_gateways_session(
    tmp_path: Path, docker: FakeGatewayDocker
) -> None:
    # The gateway is where the cap is enforced, one 429 past it, so the session is the
    # thing that has to know it.
    made: list[_FakeGateway] = []

    def factory(credential: CredentialSpec, upstream: UpstreamSpec, network: str) -> _FakeGateway:
        gateway = _FakeGateway(credential, upstream, network)
        made.append(gateway)
        return gateway

    backend = _backend(docker, gateway_factory=factory)
    handle = backend.create(_spec(tmp_path / "capped", token_budget=1_500_000))
    try:
        (gateway,) = made
        assert gateway.opened == (("m1",), 1_500_000)
    finally:
        backend.destroy(handle)


def test_the_network_and_the_session_are_removed_when_exec_raises(
    tmp_path: Path, docker: FakeGatewayDocker
) -> None:
    def stream(
        argv: Sequence[str],
        env: Mapping[str, str],
        timeout: float,
        stdin: str | None,
        max_output_bytes: int,
    ) -> tuple[int | None, str, str, bool]:
        if argv[:2] == ["docker", "exec"]:
            return docker.stream(argv, env, timeout, stdin, max_output_bytes)
        raise OSError("docker went away")

    backend = DockerBackend(
        stream=stream,
        process=docker,
        upstreams=(_UPSTREAM,),
        environ={_TOKEN_ENV: _CANARY},
        gateway_image=_GATEWAY_IMAGE,
    )
    handle = backend.create(_spec(tmp_path / "w"))
    address = _address_of(handle.vars["base_url"])
    assert _listening(address)
    with pytest.raises(SandboxError):
        _run(backend, handle)
    # The trial's network and the gateway's own are both gone, and the gateway with them.
    assert len(docker.starting("docker", "network", "rm")) == 2
    assert not _listening(address)
    backend.destroy(handle)
    assert backend.active_handles == 0
    assert len(docker.starting("docker", "network", "rm")) == 2


def test_a_create_that_fails_after_the_network_exists_leaves_nothing_behind(
    tmp_path: Path, docker: FakeGatewayDocker, caplog: pytest.LogCaptureFixture
) -> None:
    made: list[_FakeGateway] = []

    def factory(credential: CredentialSpec, upstream: UpstreamSpec, network: str) -> _FakeGateway:
        gateway = _FakeGateway(credential, upstream, network)
        made.append(gateway)
        return gateway

    # The token is missing: the failure names the variable, and never a value. This is the
    # gateway in its container, asked for a session with no token to open it with.
    backend = _backend(docker, environ={})
    with caplog.at_level(logging.INFO), pytest.raises(SandboxError) as caught:
        backend.create(_spec(tmp_path / "w0"))
    assert _TOKEN_ENV in str(caught.value)
    assert "sk-ant" not in str(caught.value)
    # The gateway's container and its own network went when it was closed, and the trial's
    # network with the sandbox; nothing is left.
    (gateway_name,) = docker.containers
    assert docker.starting("docker", "rm") == [["docker", "rm", "-f", gateway_name]]
    assert not docker.networks
    assert len(docker.starting("docker", "network", "rm")) == 2
    assert backend.active_handles == 0

    # The same with a gateway a test scripts.
    backend = _backend(docker, environ={}, gateway_factory=factory)
    with pytest.raises(SandboxError) as caught:
        backend.create(_spec(tmp_path / "w"))
    (gateway,) = made
    assert gateway.closed is True
    assert _TOKEN_ENV in str(caught.value)
    assert "sk-ant" not in str(caught.value)
    assert len(docker.starting("docker", "network", "rm")) == 3
    assert backend.active_handles == 0

    # The same when docker will not say what address the gateway container has. The
    # container is taken away with the network.
    docker = FakeGatewayDocker(address="not-an-address")
    try:
        backend = _backend(docker)
        with pytest.raises(SandboxError, match="did not say what address"):
            backend.create(_spec(tmp_path / "w2"))
        assert len(docker.starting("docker", "network", "rm")) == 2
        assert len(docker.starting("docker", "rm")) == 1
        assert backend.active_handles == 0
    finally:
        docker.shutdown()

    # The same when the gateway itself will not start: asked to sit on an address it must
    # never take. The failure is its message.
    docker = FakeGatewayDocker(address="0.0.0.0")
    try:
        backend = _backend(docker)
        with pytest.raises(SandboxError, match="refusing to bind to '0.0.0.0'"):
            backend.create(_spec(tmp_path / "w3"))
        assert len(docker.starting("docker", "network", "rm")) == 2
        assert backend.active_handles == 0
        assert _CANARY not in caplog.text
    finally:
        docker.shutdown()

    # And when it is the gateway container that dies at once: what it said is the failure.
    docker = FakeGatewayDocker(die_with="ModuleNotFoundError: No module named 'yaml'")
    try:
        backend = _backend(docker)
        with pytest.raises(SandboxError, match="No module named 'yaml'"):
            backend.create(_spec(tmp_path / "w4"))
        assert len(docker.starting("docker", "network", "rm")) == 2
        assert backend.active_handles == 0
    finally:
        docker.shutdown()

    # And when the session cannot be opened for a reason that is not the gateway's own:
    # the gateway that did start is closed, and the failure goes on as it was.
    docker = FakeGatewayDocker()
    try:

        class Unopenable(_FakeGateway):
            def open_session(
                self,
                *,
                allowed_models: Sequence[str],
                token_budget: int | None = None,
                environ: Mapping[str, str] | None = None,
            ) -> _FakeSession:
                raise OSError("nothing can listen on the bridge address")

        def unopenable(
            credential: CredentialSpec, upstream: UpstreamSpec, network: str
        ) -> _FakeGateway:
            gateway = Unopenable(credential, upstream, network)
            made.append(gateway)
            return gateway

        backend = _backend(docker, gateway_factory=unopenable)
        with pytest.raises(OSError, match="bridge address"):
            backend.create(_spec(tmp_path / "w5"))
        assert made[-1].closed is True
        assert len(docker.starting("docker", "network", "rm")) == 1
        assert backend.active_handles == 0
    finally:
        docker.shutdown()


def test_a_gateway_that_will_not_say_what_it_saw_after_the_run_is_the_infrastructure_s(
    tmp_path: Path, docker: FakeGatewayDocker
) -> None:
    # A trial whose gateway has gone silent is not one to grade: the run is the
    # infrastructure's failure, and the sandbox is taken away.

    class Blind(_FakeSession):
        def refresh(self) -> bool:
            return False

    class Vanishing(_FakeGateway):
        def open_session(
            self,
            *,
            allowed_models: Sequence[str],
            token_budget: int | None = None,
            environ: Mapping[str, str] | None = None,
        ) -> _FakeSession:
            self.session = Blind()
            return self.session

    made: list[_FakeGateway] = []

    def factory(credential: CredentialSpec, upstream: UpstreamSpec, network: str) -> _FakeGateway:
        gateway = Vanishing(credential, upstream, network)
        made.append(gateway)
        return gateway

    backend = _backend(docker, gateway_factory=factory)
    handle = backend.create(_spec(tmp_path / "w"))
    try:
        with pytest.raises(SandboxError, match="would not say what it saw"):
            _run(backend, handle)
        assert isinstance(handle, DockerHandle)
        assert handle.torn_down is True
        assert handle.gateway is None and handle.session is None
    finally:
        backend.destroy(handle)
    assert made[0].closed is True
    assert len(docker.starting("docker", "network", "rm")) == 1


class _Held:
    """What the daemon is to do with a call to the session. While ``left`` is above zero, a
    call of ``method`` comes back as ``said``, or raises it. A test sets ``left`` to what it
    wants, right before the call is made."""

    def __init__(self, count: int = 0, method: str = "GET") -> None:
        self.left = count
        self.method = method
        # As the real runner brings back a call that ran out of its time box: no exit code,
        # and nothing said.
        self.said: tuple[int | None, str, str, bool] | Exception = (None, "", "", False)


class _Call(NamedTuple):
    """One call the harness asked the runner to make: what it gave it."""

    argv: list[str]
    env: dict[str, str]
    box: float


def _holding_the_daemon(
    docker: FakeGatewayDocker, held: _Held, monkeypatch: pytest.MonkeyPatch
) -> list[_Call]:
    """Have the daemon do what ``held`` says with calls to the session. Every other call goes
    to the double. What is returned is every control call asked for, held or answered."""
    answer = docker.stream
    asked: list[_Call] = []

    def stream(
        argv: Sequence[str],
        env: Mapping[str, str],
        timeout: float,
        stdin: str | None,
        max_output_bytes: int,
    ) -> tuple[int | None, str, str, bool]:
        argv = list(argv)
        asked.append(_Call(argv, dict(env), timeout))
        if held.left and argv[-3:-1] == [held.method, "/session"]:
            held.left -= 1
            if isinstance(held.said, Exception):
                raise held.said
            return held.said
        return answer(argv, env, timeout, stdin, max_output_bytes)

    monkeypatch.setattr(docker, "stream", stream)
    return asked


def _session_reads(asked: Sequence[_Call]) -> list[_Call]:
    return [call for call in asked if call.argv[-3:-1] == ["GET", "/session"]]


def _gateway_of_the_test(docker: FakeGatewayDocker) -> ContainerGateway:
    """A gateway on the double, its calls made through the double's runner."""
    return ContainerGateway(
        image=_GATEWAY_IMAGE,
        credential=CredentialSpec(
            name=_BINDING.name,
            env_var=_BINDING.env_var,
            hosts=_BINDING.hosts,
            source_env=_BINDING.source_env,
        ),
        upstream=_UPSTREAM,
        network="assay-eval-net-1",
        process=docker,
        stream=docker.stream,
    )


def _said_of_the_read(caplog: pytest.LogCaptureFixture) -> list[str]:
    """What the harness warned of a read it could not make. The gateway's own lines come
    into the same log, and are not the harness's."""
    return [
        record.getMessage()
        for record in caplog.records
        if "could not be read" in record.getMessage()
    ]


@pytest.mark.parametrize("runner_says", ["no exit code", "a raised time box"])
def test_a_session_read_the_daemon_holds_past_its_time_box_is_asked_for_again(
    docker: FakeGatewayDocker,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    runner_says: str,
) -> None:
    # On OrbStack, about once in eighty, the docker exec by which the harness reads a
    # session is held past the harness's time box when it comes right after a container has
    # left the gateway's network. Reading a session changes nothing on the gateway, so it is
    # asked for again, each ask with a time box of its own.
    held = _Held()
    if runner_says == "a raised time box":
        held.said = subprocess.TimeoutExpired(["docker", "exec"], 10.0)
    asked = _holding_the_daemon(docker, held, monkeypatch)
    gateway = _gateway_of_the_test(docker)
    try:
        gateway.start()
        session = gateway.open_session(allowed_models=("m1",), environ={_TOKEN_ENV: _CANARY})
        asked.clear()
        held.left = 1
        with caplog.at_level(logging.WARNING, logger="assay.eval.sandbox.gateway_container"):
            read = session.refresh()

        # Read on the second ask: the first was held, the second answered. Each ask was given
        # the harness's time box, the one it was given before anything was asked again, and the
        # script in the container its own.
        assert read is True
        reads = _session_reads(asked)
        assert len(reads) == 2, asked
        assert [call.box for call in reads] == [10.0, 10.0]
        assert [call.argv[-1] for call in reads] == ["10.0", "10.0"]
        said = _said_of_the_read(caplog)
        assert len(said) == 1 and "time box" in said[0], said
    finally:
        gateway.close()


def test_a_call_that_opens_the_session_and_the_daemon_holds_is_made_once(
    docker: FakeGatewayDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Made again is a read only. A call that opens a session changes the gateway, and one
    # that was held may have been made: asked again, it would find the session open.
    held = _Held(method="POST")
    asked = _holding_the_daemon(docker, held, monkeypatch)
    gateway = _gateway_of_the_test(docker)
    try:
        gateway.start()
        held.left = 3
        with pytest.raises(SandboxError, match="time box"):
            gateway.open_session(allowed_models=("m1",), environ={_TOKEN_ENV: _CANARY})

        opens = [call for call in asked if call.argv[-3:-1] == ["POST", "/session"]]
        assert len(opens) == 1, asked
        assert gateway.session is None
    finally:
        gateway.close()


def test_a_read_that_comes_back_refused_is_asked_for_once_and_no_more(
    docker: FakeGatewayDocker, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Told from a call that ran out of its time box is one that came back and could not
    # reach the endpoint. It is answered as it was, once: nothing says a second ask would
    # reach it.
    held = _Held()
    held.said = (
        3,
        "",
        "cannot reach the gateway's control endpoint: ConnectionRefusedError\n",
        False,
    )
    asked = _holding_the_daemon(docker, held, monkeypatch)
    gateway = _gateway_of_the_test(docker)
    try:
        gateway.start()
        session = gateway.open_session(allowed_models=("m1",), environ={_TOKEN_ENV: _CANARY})
        asked.clear()
        held.left = 3
        with caplog.at_level(logging.WARNING, logger="assay.eval.sandbox.gateway_container"):
            read = session.refresh()

        assert read is False
        assert len(_session_reads(asked)) == 1, asked
        # The warning says what the container said: it is all there is to go on.
        said = _said_of_the_read(caplog)
        assert len(said) == 1 and "time box" not in said[0], said
        assert "exit 3" in said[0] and "ConnectionRefusedError" in said[0], said
    finally:
        gateway.close()


def test_a_read_whose_call_cannot_start_is_asked_for_once_and_no_more(
    docker: FakeGatewayDocker, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # The docker CLI itself failing to start is a refusal too, and of the harness's own
    # making: nothing says a second ask would start.
    held = _Held()
    held.said = OSError(2, "No such file or directory")
    asked = _holding_the_daemon(docker, held, monkeypatch)
    gateway = _gateway_of_the_test(docker)
    try:
        gateway.start()
        session = gateway.open_session(allowed_models=("m1",), environ={_TOKEN_ENV: _CANARY})
        asked.clear()
        held.left = 3
        with caplog.at_level(logging.WARNING, logger="assay.eval.sandbox.gateway_container"):
            read = session.refresh()

        assert read is False
        assert len(_session_reads(asked)) == 1, asked
        said = _said_of_the_read(caplog)
        assert len(said) == 1 and "time box" not in said[0], said
        assert "cannot reach the gateway container" in said[0] and "No such file" in said[0], said
    finally:
        gateway.close()


def test_a_call_to_the_gateway_is_given_the_docker_cli_s_environment_and_nothing_else(
    docker: FakeGatewayDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The harness's own environment is where a token is read from. What reaches a docker CLI
    # call is the four variables the CLI is allowed, and no other.
    monkeypatch.setenv("ASSAY_TEST_NOT_FOR_DOCKER", "a-sentinel-of-the-test")
    held = _Held()
    asked = _holding_the_daemon(docker, held, monkeypatch)
    gateway = _gateway_of_the_test(docker)
    try:
        gateway.start()
        session = gateway.open_session(allowed_models=("m1",), environ={_TOKEN_ENV: _CANARY})
        assert session.refresh() is True

        assert asked
        for call in asked:
            # The names, and not the values: a value is not to be printed.
            assert set(call.env) <= {"PATH", "HOME", "DOCKER_HOST", "DOCKER_CONFIG"}, sorted(
                call.env
            )
    finally:
        gateway.close()


def test_a_trial_goes_on_when_the_daemon_holds_one_read_of_its_session(
    tmp_path: Path, docker: FakeGatewayDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The same, after the agent's run: the trial is the agent's work, and is not lost to a
    # read the daemon held.
    held = _Held()
    asked = _holding_the_daemon(docker, held, monkeypatch)
    backend = _backend(docker)
    handle = backend.create(_spec(tmp_path / "w"))
    try:
        asked.clear()
        held.left = 1
        lost: Exception | None = None
        try:
            result = _run(backend, handle)
        except SandboxError as error:
            lost = error

        assert lost is None, f"the run did not go on: {lost}"
        assert (result.exit_code, result.timed_out) == (0, False)
        assert len(_session_reads(asked)) == 2, asked
    finally:
        backend.destroy(handle)


def test_a_trial_whose_every_session_read_the_daemon_holds_is_the_infrastructure_s_failure(
    tmp_path: Path,
    docker: FakeGatewayDocker,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Asked for three times and held each time, the read is given up, and the trial is what
    # it was: the infrastructure's failure, which a resume runs again. No more than three.
    held = _Held()
    asked = _holding_the_daemon(docker, held, monkeypatch)
    backend = _backend(docker)
    handle = backend.create(_spec(tmp_path / "w"))
    try:
        asked.clear()
        held.left = 3
        with caplog.at_level(logging.WARNING, logger="assay.eval.sandbox.gateway_container"):
            with pytest.raises(SandboxError, match="would not say what it saw of the run"):
                _run(backend, handle)

        # Three asks, each with the time box of its own; then the failure, and a warning for
        # each ask. The sandbox's taking-away is answered: it held three, and no more.
        reads = _session_reads(asked)
        assert len(reads) == 4, reads
        assert [call.box for call in reads] == [10.0] * 4
        assert [call.argv[-1] for call in reads] == ["10.0"] * 4
        assert held.left == 0
        said = _said_of_the_read(caplog)
        assert [line.split(": ")[0] for line in said] == [
            "the trial's gateway state could not be read, asked 1 of 3 times",
            "the trial's gateway state could not be read, asked 2 of 3 times",
            "the trial's gateway state could not be read, asked 3 of 3 times",
        ], said
        assert all("time box" in line for line in said), said
        assert isinstance(handle, DockerHandle) and handle.torn_down is True
    finally:
        backend.destroy(handle)


def test_the_proxy_s_request_log_is_relayed_into_the_harness_s_log_when_the_trial_ends(
    tmp_path: Path, docker: FakeGatewayDocker, caplog: pytest.LogCaptureFixture
) -> None:
    backend = _backend(docker)
    handle = backend.create(_spec(tmp_path / "w"))
    with caplog.at_level(logging.INFO, logger="assay.eval.gateway"):
        try:
            assert _request(handle.vars["base_url"], path="/v1/messages", placeholder=None) == 401
        finally:
            backend.destroy(handle)
    lines = [record.getMessage() for record in caplog.records]
    assert [line for line in lines if " request " in line and "status=401" in line], lines
    assert _CANARY not in caplog.text
    assert handle.vars["credential"] not in caplog.text


def test_the_backend_still_passes_its_contract_with_egress_configured(
    tmp_path: Path, docker: FakeGatewayDocker
) -> None:
    backend = _backend(docker, upstreams=())
    check_backend_contract(
        lambda: backend,
        tmp_path / "contract",
        active_count=lambda b: getattr(b, "active_handles", 0),
        failing_spec=lambda work: _spec(work, name="no-upstream-for-it"),
    )
    assert backend.active_handles == 0


def test_the_environment_given_to_exec_is_the_agents_except_under_the_credentials_name(
    tmp_path: Path, docker: FakeGatewayDocker
) -> None:
    # Rendered once the sandbox exists, the invocation's environment reaches `exec`, the
    # only place it can: two of its values did not exist at `create`.
    ran: list[list[str]] = []
    backend = _backend(docker, ran=ran)
    handle = backend.create(_spec(tmp_path / "w"))
    try:
        backend.exec(
            handle,
            ["/bin/agent"],
            stdin=None,
            timeout=timedelta(seconds=5),
            max_output_bytes=4096,
            env={
                "ANTHROPIC_BASE_URL": handle.vars["base_url"],
                "CLAUDE_CODE_OAUTH_TOKEN": "what-the-harness-said",
                "DISABLE_TELEMETRY": "1",
            },
        )
    finally:
        backend.destroy(handle)
    (run,) = ran
    env = _env_flags(run)
    assert env.get("ANTHROPIC_BASE_URL") == handle.vars["base_url"]
    assert env.get("DISABLE_TELEMETRY") == "1"
    # Under the credential's name it is the session's placeholder, whatever was passed.
    assert env.get("CLAUDE_CODE_OAUTH_TOKEN") == handle.vars["credential"]
    assert "what-the-harness-said" not in run


def test_the_gateway_is_given_the_credentials_provider_and_shape(
    tmp_path: Path, docker: FakeGatewayDocker
) -> None:
    made: list[_FakeGateway] = []

    def factory(credential: CredentialSpec, upstream: UpstreamSpec, network: str) -> _FakeGateway:
        made.append(_FakeGateway(credential, upstream, network))
        return made[-1]

    binding = CredentialBinding(
        name="sub",
        env_var="TOKEN",
        hosts=(_HOST,),
        source_env=_TOKEN_ENV,
        openshell_provider="prov-one",
        shape="openai",
    )
    backend = _backend(docker, gateway_factory=factory)

    try:
        handle = backend.create(_spec(tmp_path / "w", credentials=(binding,)))

        (gateway,) = made
        assert (gateway.credential.openshell_provider, gateway.credential.shape) == (
            "prov-one",
            "openai",
        )
    finally:
        backend.destroy(handle)


def test_the_gateway_container_is_given_the_ports_the_backend_was_made_with(
    tmp_path: Path, docker: FakeGatewayDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    given: dict[str, Any] = {}

    def started(**kwargs: Any) -> _FakeGateway:
        given.update(kwargs)
        return _FakeGateway(kwargs["credential"], kwargs["upstream"], kwargs["network"])

    monkeypatch.setattr(docker_backend, "ContainerGateway", started)
    backend = DockerBackend(
        stream=_stream(docker),
        process=docker,
        upstreams=(_UPSTREAM,),
        environ={_TOKEN_ENV: _CANARY},
        gateway_image=_GATEWAY_IMAGE,
        gateway_proxy_port=18081,
        gateway_control_port=18082,
    )

    try:
        handle = backend.create(_spec(tmp_path / "w"))

        assert (given["proxy_port"], given["control_port"]) == (18081, 18082)
        assert given["image"] == _GATEWAY_IMAGE
    finally:
        backend.destroy(handle)
