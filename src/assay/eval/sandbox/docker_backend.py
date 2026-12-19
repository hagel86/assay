"""Docker SandboxBackend: argv builder and container lifecycle, with egress (EV6b, EV6c, EV14b)."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import ClassVar, Protocol

from assay.config.redact import looks_like_credential
from assay.docker import (
    INSPECT_TIMEOUT_SECONDS,
    ProcessRunner,
    StreamingRunner,
    docker_child_env,
    pinned_ref,
    streaming_runner,
    subprocess_runner,
)
from assay.eval.gateway import (
    GatewayDenial,
)
from assay.eval.gateway import (
    UsageMeter as GatewayMeter,
)
from assay.eval.sandbox.base import (
    BackendUnsupported,
    EgressDenial,
    EgressDenials,
    ExecResult,
    SandboxError,
    SandboxHandle,
    SandboxLimits,
    SandboxSpec,
    UsageMeter,
    check_input_path,
    docker_call,
)
from assay.eval.sandbox.gateway_container import (
    CONTROL_PORT,
    PROXY_PORT,
    ContainerGateway,
)
from assay.eval.types import CredentialSpec, UpstreamSpec

_CLEANUP_TIMEOUT_SECONDS = 10.0
# `docker image inspect --format` taking the image's Config.Env, as a JSON list of
# "KEY=VALUE" strings. An image's ENV reaches the container through the image, never
# through SandboxSpec, so the spec's own check cannot see it; this reads it to scrub it.
_IMAGE_ENV_FORMAT = "{{json .Config.Env}}"
# What the preflight probe asks its container to do, in the Python a task image has: try
# the connection it is given and say which way it went. Nothing else counts as an answer.
_PROBE_SCRIPT = """\
import socket, sys
host, port, timeout = sys.argv[1], int(sys.argv[2]), float(sys.argv[3])
try:
    socket.create_connection((host, port), timeout=timeout).close()
except OSError:
    print("unreachable")
else:
    print("reached")
"""
# The probe's container gets a trial's limits, small: it does one thing and ends.
_PROBE_LIMITS = SandboxLimits(cpus=1.0, memory_mb=128, pids=32, tmp_mb=16, max_tree_mb=1)
# How long the container waits for the connection: a rule that drops instead of refusing
# makes it wait out the whole time.
_PROBE_CONNECT_SECONDS = 5.0
_PROBE_RUN_SECONDS = 60.0


def _parse_image_env(stdout: str, ref: str) -> dict[str, str]:
    """The image's environment from ``docker image inspect``'s JSON list of ``KEY=VALUE``.

    A list of strings is the environment. Null is an empty one: it is how the format
    reports an image whose config has no ``Env`` at all. Anything else is refused, since
    an environment that cannot be read cannot be scrubbed, and an unreadable one is
    treated as one that may hold anything.
    """
    try:
        entries = json.loads(stdout)
    except ValueError as exc:
        raise SandboxError(f"cannot read the environment of image {ref}: {exc}") from None
    if entries is None:
        return {}
    if not isinstance(entries, list) or not all(isinstance(e, str) for e in entries):
        raise SandboxError(f"cannot read the environment of image {ref}: not a list of strings")
    env: dict[str, str] = {}
    for entry in entries:
        key, sep, value = entry.partition("=")
        if sep and key:
            env[key] = value
    return env


_DEFAULT_CONTAINER_ENV: Mapping[str, str] = {
    "HOME": "/tmp/home",
    "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "LANG": "C.UTF-8",
}


def _check_mount(path: Path, label: str) -> str:
    text = str(path)
    if not path.is_absolute() or ":" in text:
        raise ValueError(f"{label} mount {text!r} must be an absolute path without ':'")
    return text


def _write_input_files(root: Path, files: Mapping[str, bytes]) -> None:
    resolved_root = root.resolve()
    for rel, data in files.items():
        check_input_path(rel)
        dest = (root / rel).resolve()
        if resolved_root not in dest.parents:
            raise SandboxError(f"input file escapes input_dir: {rel!r}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)


def agent_argv(
    spec: SandboxSpec,
    input_dir: Path,
    name: str,
    *,
    cmd: Sequence[str] = (),
    user: str = "host",
    image_env: Mapping[str, str] | None = None,
    env_overrides: Mapping[str, str] | None = None,
    network: str = "none",
    offline: bool = False,
) -> tuple[tuple[str, ...], dict[str, str]]:
    """Build the hardened ``docker run`` argv and scrubbed CLI child environment."""
    if spec.egress and network == "none" and not offline:
        # Only a network of the trial's own, with the gateway on it, can carry egress.
        raise BackendUnsupported("egress asked for on a container given no network")
    ref, _ = pinned_ref(spec.image)
    work_src = _check_mount(spec.work_tree, "work_tree")
    in_src = _check_mount(input_dir, "input_dir")
    user_flag = f"{os.getuid()}:{os.getgid()}" if user == "host" else user
    mem = f"{spec.limits.memory_mb}m"
    fsize = spec.limits.max_tree_mb * 1024 * 1024

    argv: list[str] = [
        "docker",
        "run",
        "--rm",
        "-i",
        "--name",
        name,
        "--pull",
        "never",
        "--network",
        network,
        "--user",
        user_flag,
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--init",
        "--cpus",
        str(spec.limits.cpus),
        "--memory",
        mem,
        "--memory-swap",
        mem,
        "--pids-limit",
        str(spec.limits.pids),
        "--ulimit",
        "nofile=1024:1024",
        "--ulimit",
        f"fsize={fsize}",
        "--tmpfs",
        f"/tmp:rw,size={spec.limits.tmp_mb}m,exec",
        "-v",
        f"{work_src}:/work:rw",
        "-v",
        f"{in_src}:/assay/in:ro",
    ]
    if spec.bundle is not None:
        bundle_src = _check_mount(spec.bundle, "bundle")
        argv.extend(["-v", f"{bundle_src}:/opt/harness:ro"])
    argv.extend(["-w", "/work"])

    cred_vars = {c.env_var for c in spec.credentials}
    container_env: dict[str, str] = dict(_DEFAULT_CONTAINER_ENV)
    for k, val in (image_env or {}).items():
        if k in cred_vars or looks_like_credential(val):
            container_env[k] = ""
    container_env.update(spec.env)
    if env_overrides:
        container_env.update(env_overrides)
    for k in sorted(container_env):
        argv.extend(["-e", f"{k}={container_env[k]}"])

    argv.append(ref)
    argv.extend(cmd)
    return tuple(argv), docker_child_env()


def _leaving_out(paths: Sequence[str]) -> Callable[[str, list[str]], list[str]]:
    """What ``shutil.copytree`` is to leave out at each directory it reaches: the names that,
    as paths from the tree's root, are among ``paths`` — none where there are none. A brother
    that begins like one of them is not left out with it."""
    left_out = set(paths)
    root: list[str] = []

    def ignore(where: str, names: list[str]) -> list[str]:
        if not root:
            root.append(where)
        under = os.path.relpath(where, root[0])
        return [one for one in names if (one if under == "." else f"{under}/{one}") in left_out]

    return ignore


class TrialSession(Protocol):
    """What the backend needs from a trial's gateway session."""

    @property
    def placeholder(self) -> str: ...

    @property
    def provider_signal(self) -> str | None: ...

    @property
    def usage(self) -> GatewayMeter: ...

    @property
    def denials(self) -> tuple[GatewayDenial, ...]: ...

    @property
    def denials_counted(self) -> tuple[tuple[int, str, int], ...]: ...

    def refresh(self) -> bool: ...


class TrialGateway(Protocol):
    """What the backend needs from the gateway it puts in front of a trial's network."""

    def start(self) -> None: ...

    @property
    def address(self) -> tuple[str, int]: ...

    @property
    def base_url(self) -> str: ...

    def open_session(
        self,
        *,
        allowed_models: Sequence[str],
        token_budget: int | None = ...,
        environ: Mapping[str, str] | None = ...,
    ) -> TrialSession: ...

    def close(self) -> None: ...


# What makes a trial's gateway. Given the credential, the upstream and the trial's internal
# network, it returns a gateway that is not started yet.
GatewayFactory = Callable[[CredentialSpec, UpstreamSpec, str], TrialGateway]


@dataclass
class DockerHandle:
    spec: SandboxSpec
    container_name: str
    input_dir: Path
    network_name: str | None = None
    vars: Mapping[str, str] = field(default_factory=dict)
    destroyed: bool = False
    started: bool = False
    denial_snapshot: EgressDenials = EgressDenials()
    network_enabled: bool = False
    # What the image bakes in with ENV, read at create so exec can scrub it.
    image_env: Mapping[str, str] = field(default_factory=dict)
    # The trial's gateway and its session while it has egress. Gone once torn down.
    gateway: TrialGateway | None = None
    session: TrialSession | None = None
    # Set when a failed exec took the container, the network and the session away.
    torn_down: bool = False


class DockerBackend:
    """Default SandboxBackend using hardened plain Docker containers.

    With egress a trial gets its own ``--internal`` network, which has no route out and
    no DNS, and a gateway container on it is the only thing on it the trial's container
    can reach. The gateway holds the real credential; the container gets a placeholder
    that dies with the trial. The gateway reaches its model API by a second network of
    its own, which it takes away with itself.
    """

    name: ClassVar[str] = "docker"

    def __init__(
        self,
        *,
        stream: StreamingRunner = streaming_runner,
        process: ProcessRunner = subprocess_runner,
        clock: Callable[[], float] | None = None,
        user: str = "host",
        setup_network: Callable[[SandboxSpec], str | None] | None = None,
        upstreams: Sequence[UpstreamSpec] = (),
        environ: Mapping[str, str] | None = None,
        gateway_image: str = "",
        gateway_factory: GatewayFactory | None = None,
        gateway_proxy_port: int = PROXY_PORT,
        gateway_control_port: int = CONTROL_PORT,
    ) -> None:
        self._stream = stream
        self._process = process
        self._clock = clock or time.monotonic
        self._user = user
        self._setup_network = setup_network
        # Where the gateways of this backend's trials send each credential's traffic.
        self.upstreams = tuple(upstreams)
        # Where the gateway reads the real credential: the host environment by default.
        self._environ = environ
        # The stock Python image the gateway runs in, pinned by digest and already pulled.
        self.gateway_image = gateway_image
        self._gateway_factory = gateway_factory
        self._gateway_ports = (gateway_proxy_port, gateway_control_port)
        self._active: set[str] = set()
        # The environment of each image read so far, by its pinned reference.
        self._image_envs: dict[str, dict[str, str]] = {}

    @property
    def active_handles(self) -> int:
        return len(self._active)

    def _remove_container(self, name: str, env: Mapping[str, str]) -> None:
        for argv in (["docker", "kill", name], ["docker", "rm", "-f", name]):
            with contextlib.suppress(BaseException):
                self._process(argv, env, _CLEANUP_TIMEOUT_SECONDS)

    def _remove_network(self, network_name: str, env: Mapping[str, str]) -> None:
        with contextlib.suppress(BaseException):
            self._process(["docker", "network", "rm", network_name], env, _CLEANUP_TIMEOUT_SECONDS)

    def _release(
        self, gateway: TrialGateway | None, network_name: str | None, env: Mapping[str, str]
    ) -> None:
        """Close a trial's gateway and remove its network, each boxed, whatever else fails."""
        if gateway is not None:
            with contextlib.suppress(BaseException):
                gateway.close()
        if network_name is not None:
            self._remove_network(network_name, env)

    def _read_image_env(self, ref: str, env: Mapping[str, str]) -> dict[str, str]:
        """The environment the image bakes in, read once per image.

        Fails closed. An environment that cannot be read cannot be scrubbed, and whether
        it holds a credential is then unknown, so the read refusing is the sandbox
        refusing: running on would be running unscrubbed.
        """
        cached = self._image_envs.get(ref)
        if cached is not None:
            return cached
        try:
            code, stdout, stderr = self._process(
                ["docker", "image", "inspect", "--format", _IMAGE_ENV_FORMAT, ref],
                dict(env),
                INSPECT_TIMEOUT_SECONDS,
            )
        except OSError as exc:
            raise SandboxError(f"cannot read the environment of image {ref}: {exc}") from None
        except subprocess.TimeoutExpired:
            raise SandboxError(
                f"cannot read the environment of image {ref}: docker image inspect went over"
                " its time box"
            ) from None
        if code != 0:
            # stderr is docker's own complaint about an image reference; the child env
            # it ran under is the allowlisted one, so nothing secret can be in it.
            raise SandboxError(
                f"cannot read the environment of image {ref}: {stderr.strip()[:200]}"
            )
        found = _parse_image_env(stdout, ref)
        self._image_envs[ref] = found
        return found

    def _egress_upstream(self, spec: SandboxSpec) -> UpstreamSpec | None:
        """The upstream a trial's egress goes to, or None when it has none.

        Refuses, before anything is made, what this backend cannot serve: more than one
        host, a host the credential is not for, or nothing to send it to.
        """
        if not spec.egress:
            return None
        hosts = sorted({rule.host for rule in spec.egress})
        if len(hosts) > 1:
            raise BackendUnsupported(
                "the docker backend gives a trial egress to one host; this spec names "
                f"{len(hosts)}: {', '.join(hosts)}"
            )
        (host,) = hosts
        if len(spec.credentials) != 1:
            raise BackendUnsupported(
                f"egress to {host!r} needs exactly one credential, and this spec has "
                f"{len(spec.credentials)}"
            )
        (binding,) = spec.credentials
        if host not in binding.hosts:
            raise BackendUnsupported(
                f"egress host {host!r} is not one credential {binding.name!r} is for"
            )
        if not spec.allowed_models:
            raise BackendUnsupported(
                "egress needs the models the trial may ask for (SandboxSpec.allowed_models)"
            )
        upstream = next((u for u in self.upstreams if u.credential == binding.name), None)
        if upstream is None:
            raise BackendUnsupported(
                f"no gateway upstream is configured for credential {binding.name!r}"
            )
        if self._gateway_factory is None and not self.gateway_image:
            raise BackendUnsupported(
                "egress needs the image the gateway runs in: sandbox.gateway_image, a Python"
                " image pinned by digest"
            )
        return upstream

    def _create_network(self, env: Mapping[str, str], *, whose: str = "the trial's") -> str:
        """A fresh internal network: no route out of it and no DNS on it."""
        network = f"assay-eval-net-{uuid.uuid4()}"
        code, _, stderr = self._docker(
            ["docker", "network", "create", "--internal", network],
            env,
            "create the trial's network",
        )
        if code != 0:
            raise SandboxError(f"cannot create {whose} network: {stderr.strip()[:200]}")
        return network

    def _network_gateway(self, network: str, env: Mapping[str, str]) -> str:
        """The network's gateway address: the bridge IP, which is this host as the container
        sees it."""
        code, stdout, stderr = self._docker(
            [
                "docker",
                "network",
                "inspect",
                "--format",
                "{{(index .IPAM.Config 0).Gateway}}",
                network,
            ],
            env,
            "inspect the trial's network",
        )
        if code != 0:
            raise SandboxError(f"cannot find the trial's network gateway: {stderr.strip()[:200]}")
        bridge = stdout.strip()
        if not bridge:
            raise SandboxError("docker did not say what address the trial's network's gateway has")
        return bridge

    def _docker(self, argv: list[str], env: Mapping[str, str], what: str) -> tuple[int, str, str]:
        """Run one docker CLI call, time-boxed, and make its failure the sandbox's."""
        return docker_call(self._process, argv, env, what, _CLEANUP_TIMEOUT_SECONDS)

    def _open_gateway(
        self, spec: SandboxSpec, upstream: UpstreamSpec, network: str
    ) -> tuple[TrialGateway, TrialSession]:
        """Start the trial's gateway container on the trial's network and open its session."""
        binding = spec.credentials[0]
        credential = CredentialSpec(
            name=binding.name,
            env_var=binding.env_var,
            hosts=binding.hosts,
            source_env=binding.source_env,
            openshell_provider=binding.openshell_provider,
            shape=binding.shape,
            placeholder_prefix=binding.placeholder_prefix,
        )
        gateway: TrialGateway | None = None
        try:
            if self._gateway_factory is not None:
                gateway = self._gateway_factory(credential, upstream, network)
            else:
                proxy_port, control_port = self._gateway_ports
                gateway = ContainerGateway(
                    image=self.gateway_image,
                    credential=credential,
                    upstream=upstream,
                    network=network,
                    proxy_port=proxy_port,
                    control_port=control_port,
                    process=self._process,
                    stream=self._stream,
                )
            gateway.start()
            session = gateway.open_session(
                allowed_models=spec.allowed_models,
                token_budget=spec.token_budget,
                environ=self._environ,
            )
        except BaseException:
            # Started, or half started, and of no use: take it away here, since nothing has
            # been handed back. The failure goes on as it was.
            if gateway is not None:
                with contextlib.suppress(BaseException):
                    gateway.close()
            raise
        return gateway, session

    def create(self, spec: SandboxSpec) -> SandboxHandle:
        upstream = self._egress_upstream(spec)
        container_name = f"assay-eval-{uuid.uuid4()}"
        input_dir = Path(tempfile.mkdtemp(prefix="assay-in-"))
        network_name: str | None = None
        gateway: TrialGateway | None = None
        session: TrialSession | None = None
        env = docker_child_env()
        try:
            # Read first: when the image's environment cannot be read the sandbox refuses,
            # and a refusal before anything is created leaves nothing to remove.
            image_env = self._read_image_env(pinned_ref(spec.image)[0], env)
            if upstream is not None:
                network_name = self._create_network(env)
                gateway, session = self._open_gateway(spec, upstream, network_name)
            elif self._setup_network is not None:
                network_name = self._setup_network(spec)
            _write_input_files(input_dir, spec.input_files)
            self._active.add(container_name)
        except BaseException:
            self._release(gateway, network_name, env)
            shutil.rmtree(input_dir, ignore_errors=True)
            self._active.discard(container_name)
            raise
        vars_: dict[str, str] = {"bundle_dir": "/opt/harness"}
        if gateway is not None and session is not None:
            vars_ |= {"base_url": gateway.base_url, "credential": session.placeholder}
        return DockerHandle(
            spec=spec,
            container_name=container_name,
            input_dir=input_dir,
            network_name=network_name,
            vars=vars_,
            network_enabled=network_name is not None,
            image_env=image_env,
            gateway=gateway,
            session=session,
        )

    def prepare(
        self,
        spec: SandboxSpec,
        argv: Sequence[str],
        *,
        timeout: timedelta,
        max_output_bytes: int,
    ) -> tuple[ExecResult, tuple[str, ...]]:
        """Run the setup command ``argv`` on ``spec``'s work tree before any sandbox of the
        agent's is made: in a sandbox made from the spec's image, limits and work tree alone,
        on no network and with no gateway, as ``setup`` runs one. The tree is the host's, so
        what the command left in it is there for the agent's sandbox. Gone when this returns,
        whatever came of the command."""
        # Imported in the method and not at the module's head: a change there has the mutation
        # gate judge the whole of this file, and what it holds beside this is as it was.
        from assay.eval.sandbox.setup import bare_spec

        bare = bare_spec(spec)
        handle = self.create(bare)
        try:
            return self.setup(handle, argv, timeout=timeout, max_output_bytes=max_output_bytes)
        finally:
            self.destroy(handle)

    def setup(
        self,
        handle: SandboxHandle,
        argv: Sequence[str],
        *,
        timeout: timedelta,
        max_output_bytes: int,
    ) -> tuple[ExecResult, tuple[str, ...]]:
        """Run the setup command ``argv`` in the sandbox's work tree, before the agent's
        command: a container of the sandbox's own, on no network and holding no placeholder.
        Said: how the run ended — the trial reads it — and the outermost paths the command
        created, changed or removed under the work tree, which the host reads as the tree the
        container mounts."""
        assert isinstance(handle, DockerHandle)
        from assay.eval.sandbox.changes import changed, describe, roots

        work = handle.spec.work_tree
        before = describe(work)
        result = self.exec(
            handle,
            argv,
            stdin=None,
            timeout=timeout,
            max_output_bytes=max_output_bytes,
            offline=True,
        )
        try:
            after = describe(work)
        except SandboxError as error:
            # The command ended, and the tree it left cannot be read to say what it changed.
            # How it ended goes back with the refusal, for the trial keeps the command's time
            # and what it said. Imported in the method, as `changes` is.
            from assay.eval.sandbox.setup import TreeNotBroughtBack

            raise TreeNotBroughtBack(
                f"the tree the command left cannot be read: {error}", result
            ) from None
        return result, roots(changed(before, after))

    def _tear_down(self, handle: DockerHandle, env: Mapping[str, str]) -> None:
        """Take away a handle's container, network and gateway, and remember that so."""
        self._remove_container(handle.container_name, env)
        self._let_go(handle, env)
        handle.torn_down = True

    def _let_go(self, handle: DockerHandle, env: Mapping[str, str]) -> None:
        """Read the session a last time, close the gateway and remove the network."""
        self._snapshot(handle)
        self._release(handle.gateway, handle.network_name, env)
        handle.gateway = None
        handle.session = None
        handle.network_name = None

    def _snapshot(self, handle: DockerHandle, *, required: bool = False) -> None:
        """Read the session again and keep its refusals on the handle for when it is gone.

        After a run the reading has to succeed. A trial whose gateway will not say what it
        saw is a trial the infrastructure lost, and not one to grade (``required``). While
        the sandbox is being taken away it is asked, and what was last read stands.
        """
        session = handle.session
        gateway = handle.gateway
        if session is None or gateway is None:
            return
        if required:
            if not session.refresh():
                raise SandboxError("the trial's gateway would not say what it saw of the run")
        else:
            with contextlib.suppress(BaseException):
                session.refresh()
        host, port = gateway.address
        handle.denial_snapshot = EgressDenials(
            (
                EgressDenial(time=d.time, host=host, port=port, reason=d.reason)
                for d in session.denials
            ),
            tuple((reason, count) for _, reason, count in session.denials_counted),
        )

    def exec(
        self,
        handle: SandboxHandle,
        argv: Sequence[str],
        *,
        stdin: str | None,
        timeout: timedelta,
        max_output_bytes: int,
        env: Mapping[str, str] | None = None,
        offline: bool = False,
    ) -> ExecResult:
        """Run ``argv`` in a new container of the sandbox's, as its command. With ``offline``
        the container is given no network and no placeholder, whatever egress the sandbox has."""
        assert isinstance(handle, DockerHandle)
        if handle.destroyed or handle.torn_down:
            raise SandboxError("cannot exec on a docker sandbox that is gone")
        session = handle.session
        # The container gets the placeholder under the credential's own variable, over
        # anything the image, the spec or the invocation put there. Not one told to run on no
        # network: it can reach no gateway, and holds no credential.
        placeholders = (
            {c.env_var: session.placeholder for c in handle.spec.credentials}
            if session and not offline
            else {}
        )
        given = {**(env or {}), **placeholders}
        docker_argv, child_env = agent_argv(
            handle.spec,
            handle.input_dir,
            handle.container_name,
            cmd=argv,
            user=self._user,
            image_env=handle.image_env,
            env_overrides=given,
            network="none" if offline else handle.network_name or "none",
            offline=offline,
        )
        handle.started = True
        start = self._clock()
        try:
            code, stdout, stderr, truncated = self._stream(
                docker_argv, child_env, timeout.total_seconds(), stdin, max_output_bytes
            )
        except OSError as exc:
            self._tear_down(handle, child_env)
            raise SandboxError(f"failed to start docker: {exc}") from None
        except BaseException:
            self._tear_down(handle, child_env)
            raise
        wall = max(0.0, self._clock() - start)
        timed_out = code is None
        if timed_out:
            self._remove_container(handle.container_name, child_env)
        try:
            self._snapshot(handle, required=True)
        except BaseException:
            self._tear_down(handle, child_env)
            raise
        usage: UsageMeter | None = None
        if session is not None:
            tokens = session.usage.tokens
            usage = UsageMeter(
                input_tokens=tokens.input_tokens
                + tokens.cache_creation_tokens
                + tokens.cache_read_tokens,
                output_tokens=tokens.output_tokens,
                known=not session.usage.unknown,
            )
        return ExecResult(
            exit_code=code,
            timed_out=timed_out,
            stdout=stdout,
            stderr=stderr,
            truncated=truncated,
            wall_seconds=wall,
            usage=usage,
            provider_signal=session.provider_signal if session is not None else None,
        )

    def copy_out(self, handle: SandboxHandle, dest: Path, *, exclude: Sequence[str] = ()) -> None:
        """The work tree copied to ``dest``, links kept as links. ``exclude`` names paths, from
        the tree's root, that are not copied, with all that is under them."""
        assert isinstance(handle, DockerHandle)
        if handle.destroyed:
            raise SandboxError("cannot copy_out from destroyed docker sandbox")
        if dest.exists():
            shutil.rmtree(dest)
        shutil.copytree(handle.spec.work_tree, dest, symlinks=True, ignore=_leaving_out(exclude))

    def probe_host_isolation(self, image: str) -> bool:
        """The preflight probe (5.3). True when a trial's container cannot reach this host.

        A throwaway container on a fresh internal network, built as a trial's is, is asked
        to connect to a listener this holds on every interface of the host. The network's
        bridge address is the host itself, so without the INPUT rule the connection is
        made. The probe passes only on a plain answer that it was not. Anything that keeps
        it from answering raises: that shows nothing either way, and no run may start on it.
        """
        try:
            pinned_ref(image)
        except ValueError as exc:
            raise SandboxError(str(exc)) from None
        env = docker_child_env()
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("0.0.0.0", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        container = f"assay-eval-probe-{uuid.uuid4()}"
        network: str | None = None
        try:
            network = self._create_network(env, whose="the probe's")
            bridge = self._network_gateway(network, env)
            with tempfile.TemporaryDirectory(prefix="assay-probe-") as scratch:
                work, inputs = Path(scratch) / "work", Path(scratch) / "in"
                for made in (work, inputs):
                    made.mkdir()
                spec = SandboxSpec(
                    name=container,
                    image=image,
                    work_tree=work,
                    input_files={},
                    bundle=None,
                    env={},
                    limits=_PROBE_LIMITS,
                )
                argv, child_env = agent_argv(
                    spec,
                    inputs,
                    container,
                    cmd=[
                        "python3",
                        "-c",
                        _PROBE_SCRIPT,
                        bridge,
                        str(port),
                        str(_PROBE_CONNECT_SECONDS),
                    ],
                    user=self._user,
                    network=network,
                )
                try:
                    code, stdout, stderr, _ = self._stream(
                        argv, child_env, _PROBE_RUN_SECONDS, None, 4096
                    )
                except OSError as exc:
                    raise SandboxError(f"the preflight probe could not run: {exc}") from None
                finally:
                    # `--rm` takes it when it ends. This is for when it did not.
                    self._remove_container(container, child_env)
            answer = stdout.strip()
            if code != 0 or answer not in ("reached", "unreachable"):
                said = answer or stderr.strip()[:200]
                raise SandboxError(f"the preflight probe got no answer (exit {code}): {said}")
            return answer == "unreachable"
        finally:
            self._release(None, network, env)
            listener.close()

    def denials(self, handle: SandboxHandle) -> EgressDenials:
        """What the gateway refused for this trial: gateway-level rejections only.

        Called after ``exec`` and before ``destroy``, it reads the session, which is
        still open and may have refused more since the run ended. After the session is
        gone it is what was last read.
        """
        assert isinstance(handle, DockerHandle)
        self._snapshot(handle)
        return handle.denial_snapshot

    def destroy(self, handle: SandboxHandle) -> None:
        assert isinstance(handle, DockerHandle)
        if handle.destroyed:
            return
        env = docker_child_env()
        try:
            if handle.started:
                self._remove_container(handle.container_name, env)
            self._let_go(handle, env)
            shutil.rmtree(handle.input_dir, ignore_errors=True)
        finally:
            handle.destroyed = True
            self._active.discard(handle.container_name)
