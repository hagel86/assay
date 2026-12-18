"""SandboxBackend protocol, validated SandboxSpec, bundle_digest, and contract check (EV6a)."""

from __future__ import annotations

import hashlib
import re
import stat
import subprocess
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import ClassVar, Protocol

from assay.config.redact import looks_like_credential
from assay.docker import ProcessRunner

_PINNED = re.compile(r"(?:.+@)?(sha256:[0-9a-f]{64})")


class BackendUnsupported(Exception):
    """Raised when a sandbox backend cannot enforce a requested spec."""


class SandboxError(Exception):
    """Raised on sandbox infrastructure failure or invalid lifecycle calls."""


@dataclass(frozen=True)
class EgressRule:
    host: str
    port: int = 443


@dataclass(frozen=True)
class CredentialBinding:
    name: str
    env_var: str
    hosts: tuple[str, ...]
    shape: str = "anthropic"
    source_env: str | None = None
    openshell_provider: str | None = None
    placeholder_prefix: str = ""


@dataclass(frozen=True)
class SandboxLimits:
    cpus: float
    memory_mb: int
    pids: int
    tmp_mb: int
    max_tree_mb: int


@dataclass(frozen=True)
class SandboxSpec:
    name: str
    image: str
    work_tree: Path
    input_files: Mapping[str, bytes]
    bundle: Path | None
    env: Mapping[str, str]
    limits: SandboxLimits
    egress: tuple[EgressRule, ...] = ()
    credentials: tuple[CredentialBinding, ...] = ()
    allowed_models: tuple[str, ...] = ()
    # The trial's token cap, for a backend that can enforce one as the trial runs.
    token_budget: int | None = None
    # The harness's binary: the one a policy lets reach the credential's hosts, as the
    # invocation names it. Empty where no egress is asked for.
    agent_binary: str = ""

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("SandboxSpec.name must not be empty")
        if _PINNED.fullmatch(self.image) is None:
            raise ValueError("SandboxSpec.image must be digest-pinned (sha256:<64 hex>)")
        for key, val in self.env.items():
            if looks_like_credential(val):
                raise ValueError(f"SandboxSpec.env[{key!r}] must not hold a credential")
        egress_hosts: set[str] = set()
        for rule in self.egress:
            if not rule.host or "*" in rule.host or rule.port < 1:
                raise ValueError(f"invalid egress rule: {rule.host!r}:{rule.port}")
            egress_hosts.add(rule.host)
        for cred in self.credentials:
            if not cred.hosts:
                raise ValueError(f"credential {cred.name!r} must name at least one host")
            for host in cred.hosts:
                if "*" in host or host not in egress_hosts:
                    raise ValueError(
                        f"credential {cred.name!r} host {host!r} must be in SandboxSpec.egress"
                    )


@dataclass(frozen=True)
class UsageMeter:
    input_tokens: int
    output_tokens: int
    known: bool


@dataclass(frozen=True)
class ExecResult:
    exit_code: int | None
    timed_out: bool
    stdout: str
    stderr: str
    truncated: bool
    wall_seconds: float
    usage: UsageMeter | None = None
    provider_signal: str | None = None


@dataclass(frozen=True)
class EgressDenial:
    time: datetime
    host: str
    port: int
    reason: str
    # The executable the sandbox's log names for the connection, when it names one.
    binary: str = ""
    # How many refusals this one stands for. One, where the sandbox kept every refusal; more
    # where it counted the ones like it together and kept but the first of them.
    count: int = 1


def check_input_path(name: str) -> None:
    """Refuse an input file's path that would not stay in the trial's input directory."""
    if not name or name.startswith("/") or ".." in Path(name).parts:
        raise SandboxError(f"unsafe input file path: {name!r}")


class EgressDenials(tuple[EgressDenial, ...]):
    """What a trial's gateway refused for it: the first of it, one refusal at a time.

    A session's state is read back through a call with a cap on its answer, so a trial
    refused a thousand times has its first refusals kept one by one and the rest only
    counted. Iterating, and ``len()``, are of the ones kept. ``counted`` is every refusal
    under its reason, the kept ones included, where the gateway counts; ``total`` is how
    many were refused in all.
    """

    counted: tuple[tuple[str, int], ...]

    def __new__(
        cls,
        kept: Iterable[EgressDenial] = (),
        counted: tuple[tuple[str, int], ...] = (),
    ) -> EgressDenials:
        self = super().__new__(cls, kept)
        self.counted = counted
        return self

    @property
    def total(self) -> int:
        """A backend that counts says so in ``counted``; one that keeps every refusal and
        counts none has the kept ones for its count."""
        return sum(count for _, count in self.counted) if self.counted else len(self)


def docker_call(
    process: ProcessRunner, argv: list[str], env: Mapping[str, str], what: str, seconds: float
) -> tuple[int, str, str]:
    """Run one docker CLI call, time-boxed, and make its failure the sandbox's.

    ``what`` completes "cannot …" in the message, as ``"create the trial's network"`` does.
    """
    try:
        return process(argv, dict(env), seconds)
    except OSError as error:
        raise SandboxError(f"cannot {what}: {error}") from None
    except subprocess.TimeoutExpired:
        raise SandboxError(f"cannot {what}: docker went over its time box") from None


class SandboxHandle(Protocol):
    vars: Mapping[str, str]


class SandboxBackend(Protocol):
    name: ClassVar[str]

    def create(self, spec: SandboxSpec) -> SandboxHandle: ...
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
    ) -> ExecResult: ...

    def setup(
        self,
        handle: SandboxHandle,
        argv: Sequence[str],
        *,
        timeout: timedelta,
        max_output_bytes: int,
    ) -> tuple[ExecResult, tuple[str, ...]]: ...
    def copy_out(
        self, handle: SandboxHandle, dest: Path, *, exclude: Sequence[str] = ()
    ) -> None: ...
    def denials(self, handle: SandboxHandle) -> EgressDenials: ...
    def destroy(self, handle: SandboxHandle) -> None: ...


def bundle_digest(path: Path) -> str:
    """Content digest of a harness bundle directory (paths, exec bits, bytes; ignores mtimes)."""
    root = Path(path)
    if not root.is_dir():
        raise FileNotFoundError(f"bundle directory not found: {root}")
    h = hashlib.sha256()
    entries = sorted(p for p in root.rglob("*") if p.is_file())
    for entry in entries:
        rel = entry.relative_to(root).as_posix()
        executable = (
            "1" if (entry.stat().st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)) else "0"
        )
        data = entry.read_bytes()
        h.update(f"{rel}\0{executable}\0{len(data)}\0".encode())
        h.update(data)
    return "sha256:" + h.hexdigest()


def check_backend_contract(
    backend_factory: Callable[[], SandboxBackend],
    tmp_path: Path,
    *,
    active_count: Callable[[SandboxBackend], int] | None = None,
    failing_spec: Callable[[Path], SandboxSpec] | None = None,
) -> None:
    """Reusable contract test every SandboxBackend implementation must pass."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    limits = SandboxLimits(cpus=1.0, memory_mb=512, pids=64, tmp_mb=64, max_tree_mb=50)
    image = "sha256:" + "0" * 64
    backend = backend_factory()

    # 1. Basic lifecycle, empty egress has no network, copy_out works then fails after destroy.
    w0 = tmp_path / "w0"
    w0.mkdir()
    (w0 / "seed.txt").write_text("seed", encoding="utf-8")
    spec0 = SandboxSpec(
        name="contract-0",
        image=image,
        work_tree=w0,
        input_files={"prompt.txt": b"hi"},
        bundle=None,
        env={},
        limits=limits,
        egress=(),
        credentials=(),
    )
    h0 = backend.create(spec0)
    assert not h0.vars.get("base_url"), "empty egress must not expose a gateway base_url"
    assert not getattr(h0, "network_enabled", False), "empty egress must not enable networking"
    backend.exec(h0, ["/bin/true"], stdin=None, timeout=timedelta(seconds=5), max_output_bytes=4096)
    out0 = tmp_path / "out0"
    backend.copy_out(h0, out0)
    assert (out0 / "seed.txt").exists()
    denials_before = backend.denials(h0)
    backend.destroy(h0)
    backend.destroy(h0)  # idempotent
    assert backend.denials(h0) == denials_before
    try:
        backend.copy_out(h0, tmp_path / "out0_after")
    except Exception:
        pass
    else:
        raise AssertionError("copy_out must raise after destroy")

    # 2. Two concurrent handles have isolated work trees.
    w1, w2 = tmp_path / "w1", tmp_path / "w2"
    w1.mkdir()
    w2.mkdir()
    h1 = backend.create(
        SandboxSpec(
            name="contract-1",
            image=image,
            work_tree=w1,
            input_files={},
            bundle=None,
            env={},
            limits=limits,
        )
    )
    h2 = backend.create(
        SandboxSpec(
            name="contract-2",
            image=image,
            work_tree=w2,
            input_files={},
            bundle=None,
            env={},
            limits=limits,
        )
    )
    try:
        backend.exec(
            h1, ["/bin/true"], stdin=None, timeout=timedelta(seconds=5), max_output_bytes=4096
        )
        backend.exec(
            h2, ["/bin/true"], stdin=None, timeout=timedelta(seconds=5), max_output_bytes=4096
        )
        o1, o2 = tmp_path / "out1", tmp_path / "out2"
        backend.copy_out(h1, o1)
        backend.copy_out(h2, o2)
        files1 = {p.relative_to(o1).as_posix() for p in o1.rglob("*") if p.is_file()}
        files2 = {p.relative_to(o2).as_posix() for p in o2.rglob("*") if p.is_file()}
        assert files1.isdisjoint(files2) or (not files1 and not files2), (
            "two live handles must not share writable files"
        )
    finally:
        backend.destroy(h1)
        backend.destroy(h2)

    if active_count is not None:
        assert active_count(backend) == 0, "all handles must be released after destroy"

    # 3. Failed create leaves no leaked handle/session behind.
    if failing_spec is not None:
        wf = tmp_path / "wf"
        wf.mkdir()
        try:
            backend.create(failing_spec(wf))
        except Exception:
            pass
        else:
            raise AssertionError("expected failing_spec create to raise")
        if active_count is not None:
            assert active_count(backend) == 0, "failed create must clean up partial state"
