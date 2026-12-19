"""Frozen eval config types and arm fingerprinting."""

from __future__ import annotations

import hashlib
import json
from dataclasses import MISSING, Field, dataclass, field, fields, is_dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

DEFAULT_PROMPT_TEMPLATE = (
    "You are working in the repository at {workdir}. Resolve the following issue.\n"
    "Edit the files in place. Do not ask questions.\n\n"
    "{problem_statement}\n"
)

DEFAULT_PROTECTED_GLOBS: tuple[str, ...] = (
    "**/conftest.py",
    "pytest.ini",
    "tox.ini",
    "setup.cfg",
    "pyproject.toml",
    "setup.py",
    "**/sitecustomize.py",
    "**/usercustomize.py",
    "**/*.pth",
)


@dataclass(frozen=True)
class SampleSpec:
    n: int
    seed: int


@dataclass(frozen=True)
class TasksSpec:
    tenant: str = "default"
    visibility: tuple[str, ...] = ("public",)
    allow_private: bool = False
    tiers: tuple[str, ...] = ()
    ids: tuple[str, ...] = ()
    sample: SampleSpec | None = None


@dataclass(frozen=True)
class PromptSpec:
    template: str = DEFAULT_PROMPT_TEMPLATE
    include_hints: bool = False


@dataclass(frozen=True)
class BudgetSpec:
    max_trials: int
    max_wall_hours: float
    max_tokens: int | None = None
    max_tokens_per_trial: int | None = None


@dataclass(frozen=True)
class OpenShellSpec:
    binary: str = "openshell"
    boundary_policy: str = "policies/boundary.yaml"
    workspace: str = "default"
    max_parallel: int = 2


@dataclass(frozen=True)
class SandboxConfig:
    backend: str = "docker"
    cpus: float = 2.0
    memory: str = "4g"
    memory_mb: int = 4096
    pids: int = 512
    tmp_size_mb: int = 512
    user: str = "host"
    default_timeout: timedelta = timedelta(minutes=30)
    max_log_mb: int = 20
    max_tree_mb: int = 500
    # The stock Python image the Docker backend's gateway runs in, pinned by digest. Required
    # there when an arm has a credential; nothing to the OpenShell backend.
    gateway_image: str = ""
    openshell: OpenShellSpec = OpenShellSpec()


@dataclass(frozen=True)
class TreesSpec:
    history: str = "none"
    cache: str = ""


@dataclass(frozen=True)
class PatchSpec:
    allow_binary: bool = False
    max_kb: int = 1024


@dataclass(frozen=True)
class GradingSpec:
    runs: int = 1
    timeout: timedelta = timedelta(minutes=15)
    infra_retries: int = 2
    protected_globs: tuple[str, ...] = DEFAULT_PROTECTED_GLOBS
    test_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class CredentialSpec:
    name: str
    env_var: str
    hosts: tuple[str, ...]
    source_env: str | None = None
    openshell_provider: str | None = None
    shape: str = "anthropic"
    placeholder_prefix: str = ""


@dataclass(frozen=True)
class UpstreamSpec:
    credential: str
    base_url: str
    paths: tuple[str, ...] = ()
    extra_headers: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class GatewayConfig:
    upstreams: tuple[UpstreamSpec, ...] = ()


@dataclass(frozen=True)
class StatsSpec:
    seed: int = 11
    bootstrap: int = 10000
    permutations: int = 20000
    max_excluded_share: float = 0.10


@dataclass(frozen=True)
class ReplaySpec:
    store: str = "all"
    max_mb: int = 20


# How long a setup command has where its source names no time for it.
SETUP_TIMEOUT = timedelta(minutes=10)


@dataclass(frozen=True)
class SourceSetup:
    """A task source's setup command, run in a trial's work tree before the agent's command.
    ``source_id`` is the source's id as the catalog names it, so that repositories differ."""

    source_id: str
    command: tuple[str, ...]
    timeout: timedelta = SETUP_TIMEOUT


@dataclass(frozen=True)
class HarnessSpec:
    name: str
    adapter: str
    version: str = ""
    bundle: str | None = None
    command: tuple[str, ...] = ()
    stdin: str = "none"
    env: tuple[tuple[str, str], ...] = ()
    usage: str = "none"
    # The words that name an MCP config file on the harness's command, with {mcp_config}
    # where the file's path goes. In the canonical form only where it names any: a harness
    # that names none hashes as it did before the field was here.
    mcp_args: tuple[str, ...] = field(default=(), metadata={"where_set": True})


@dataclass(frozen=True)
class McpServer:
    """An MCP server an arm's harness is given: run by a command of its own, with an
    environment, or reached at an address, with headers. As any harness takes one."""

    name: str
    command: tuple[str, ...] = ()
    env: tuple[tuple[str, str], ...] = ()
    url: str = ""
    headers: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Hook:
    """A hook: a command the harness runs when ``event`` comes, for the tools ``matcher``
    names where it names any. As any harness takes one."""

    event: str
    command: tuple[str, ...]
    matcher: str = ""


@dataclass(frozen=True)
class ToolsSpec:
    """What an arm gives its harness beyond the harness's own command: MCP servers, hooks,
    and arguments added to the command as they are written."""

    mcp_servers: tuple[McpServer, ...] = ()
    hooks: tuple[Hook, ...] = ()
    args: tuple[str, ...] = ()

    @property
    def named(self) -> bool:
        """Whether an MCP server or a hook is named: what an adapter has to have a way to
        give the harness. Arguments alone are every command's to give."""
        return bool(self.mcp_servers or self.hooks)


@dataclass(frozen=True)
class ArmSpec:
    id: str
    harness: str
    model: str
    credential: str | None = None
    allowed_models: tuple[str, ...] = ()
    params: tuple[tuple[str, str], ...] = ()
    timeout: timedelta | None = None
    declared_confound: str | None = None
    # The MCP servers, the hooks and the extra arguments the arm gives its harness. In the
    # canonical form and in the arm's fingerprint only where any is named.
    tools: ToolsSpec = field(default_factory=ToolsSpec, metadata={"where_set": True})


@dataclass(frozen=True)
class EvalConfig:
    schema_version: int
    catalog: str
    workdir: str
    budget: BudgetSpec
    harnesses: tuple[HarnessSpec, ...]
    arms: tuple[ArmSpec, ...]
    collector_config: str | None = None
    tasks: TasksSpec = TasksSpec()
    prompt: PromptSpec = PromptSpec()
    epochs: int = 3
    max_parallel: int = 2
    sandbox: SandboxConfig = SandboxConfig()
    trees: TreesSpec = TreesSpec()
    patch: PatchSpec = PatchSpec()
    grading: GradingSpec = GradingSpec()
    credentials: tuple[CredentialSpec, ...] = ()
    gateway: GatewayConfig = GatewayConfig()
    stats: StatsSpec = StatsSpec()
    replay: ReplaySpec = ReplaySpec()
    # In the canonical form only where it names a command: a config that names none hashes as
    # it did before the block existed.
    setup: tuple[SourceSetup, ...] = field(default=(), metadata={"where_set": True})
    # Where the config was read from, where it was read from a file, as the path was given. It
    # is no part of what the config says: it takes part in neither equality nor the canonical
    # form, so neither in a config's hash nor in what a run stores of it.
    given_path: str | None = field(default=None, compare=False)

    def catalog_path(self) -> Path:
        return Path(urlsplit(self.catalog).path)

    def harness_by_name(self, name: str) -> HarnessSpec:
        for harness in self.harnesses:
            if harness.name == name:
                return harness
        raise KeyError(name)

    def credential_by_name(self, name: str) -> CredentialSpec:
        for cred in self.credentials:
            if cred.name == name:
                return cred
        raise KeyError(name)

    def arm_by_id(self, arm_id: str) -> ArmSpec:
        for arm in self.arms:
            if arm.id == arm_id:
                return arm
        raise KeyError(arm_id)

    def setup_for(self, source_id: str) -> SourceSetup | None:
        """The setup command the config names for the tasks of source ``source_id``, or None
        where it names none: their trials run as they always did."""
        for setup in self.setup:
            if setup.source_id == source_id:
                return setup
        return None


def canonical_json(value: Any) -> str:
    return json.dumps(_plain(value), sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _plain(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, timedelta):
        sec = value.total_seconds()
        return int(sec) if sec.is_integer() else sec
    if isinstance(value, tuple):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in sorted(value.items())}
    if is_dataclass(value):
        return {
            f.name: _plain(getattr(value, f.name))
            for f in fields(value)
            if f.compare and _in_the_form(f, getattr(value, f.name))
        }
    raise TypeError(f"cannot serialize {type(value).__name__}")


def _in_the_form(one: Field[Any], held: object) -> bool:
    """Whether a field's value stands in the canonical form. Every field's does but one that
    is in it only where it is set (``metadata["where_set"]``) and is left at its default,
    given or made anew."""
    if not one.metadata.get("where_set"):
        return True
    was = one.default_factory() if one.default_factory is not MISSING else one.default
    return held != was


def _sha256_json(payload: Any) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def prompt_hash(prompt: PromptSpec) -> str:
    return _sha256_json({"template": prompt.template, "include_hints": prompt.include_hints})


def arm_fingerprint(config: EvalConfig, arm: ArmSpec, *, bundle_digest: str | None = None) -> str:
    harness = config.harness_by_name(arm.harness)
    cred = config.credential_by_name(arm.credential) if arm.credential is not None else None
    effective_timeout = arm.timeout if arm.timeout is not None else config.sandbox.default_timeout
    payload: dict[str, Any] = {
        "harness": harness,
        "bundle_digest": bundle_digest,
        "model": arm.model,
        "allowed_models": arm.allowed_models,
        "credential": {"name": cred.name, "hosts": cred.hosts} if cred is not None else None,
        "params": dict(arm.params),
        "prompt_hash": prompt_hash(config.prompt),
        "sandbox_limits": {
            "cpus": config.sandbox.cpus,
            "memory_mb": config.sandbox.memory_mb,
            "pids": config.sandbox.pids,
            "tmp_size_mb": config.sandbox.tmp_size_mb,
            "max_tree_mb": config.sandbox.max_tree_mb,
        },
        "timeout": effective_timeout,
        "backend": config.sandbox.backend,
    }
    if arm.tools.args or arm.tools.named:
        # Two arms which share a harness and a model and differ in their tools are two
        # configurations, and are not to read as one.
        payload["tools"] = arm.tools
    return _sha256_json(payload)


class Fingerprint:
    @staticmethod
    def for_arm(config: EvalConfig, arm: ArmSpec, *, bundle_digest: str | None = None) -> str:
        return arm_fingerprint(config, arm, bundle_digest=bundle_digest)
