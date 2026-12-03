"""Host-side base-tree builder and cache for eval tasks (EV4)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from assay import git
from assay.eval.tasks import EvalTask


class TreeBuildError(Exception):
    """Raised when a task's base tree cannot be built (mapped to INFRA_ERROR)."""


class MissingCommitError(TreeBuildError):
    """Raised when a task's base_commit is missing from the source repository."""


@dataclass(frozen=True)
class SourceTarget:
    clone_url: str
    credential_env: str | None = None


CloneFn = Callable[..., None]
ProviderForFn = Callable[[str], SourceTarget]


def provider_for_collector_config(collector_config: Path | str) -> ProviderForFn:
    raise NotImplementedError


class TreeCache:
    """Builds and caches history-free or shallow base trees keyed by task content_hash."""

    def __init__(
        self,
        root: Path,
        *,
        provider_for: ProviderForFn,
        history: str = "none",
        clone: CloneFn = git.clone,
    ) -> None:
        self.root = Path(root)
        self._provider_for = provider_for
        self._history = history
        self._clone = clone

    def base_tree(self, task: EvalTask) -> Path:
        raise NotImplementedError

    def copy_for_trial(self, task: EvalTask, dest: Path) -> Path:
        raise NotImplementedError
