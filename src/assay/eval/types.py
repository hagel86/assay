"""Frozen eval config types and arm fingerprinting."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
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


def prompt_hash(prompt: PromptSpec) -> str:
    raise NotImplementedError


def arm_fingerprint(
    config: EvalConfig, arm: ArmSpec, *, bundle_digest: str | None = None
) -> str:
    raise NotImplementedError


class Fingerprint:
    @staticmethod
    def for_arm(
        config: EvalConfig, arm: ArmSpec, *, bundle_digest: str | None = None
    ) -> str:
        return arm_fingerprint(config, arm, bundle_digest=bundle_digest)
