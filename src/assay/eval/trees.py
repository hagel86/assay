"""Host-side base-tree builder and cache for eval tasks (EV4)."""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from assay import git
from assay.collect.registry import ProviderRequest, provider_factory
from assay.config.loader import effective_source_config, load_config
from assay.config.redact import scrub
from assay.eval.tasks import EvalTask
from assay.transport.urllib_backend import UrllibBackend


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
    """Resolve source clone URLs and credential env-var names from a collector config file."""
    cfg = load_config(collector_config)

    def _resolve(source_id: str) -> SourceTarget:
        eff = effective_source_config(cfg, source_id)
        auth = eff.source.auth
        cred_env = auth.token_env.name if auth is not None and auth.token_env is not None else None
        factory = provider_factory(eff.source.provider)
        provider = factory(
            ProviderRequest(
                source=eff.source,
                token=None,
                token_name=cred_env,
                retry=eff.retry,
                rate_limit=eff.rate_limit,
                backend=UrllibBackend(),
                sleep=time.sleep,
            )
        )
        return SourceTarget(clone_url=provider.clone_url(), credential_env=cred_env)

    return _resolve


def _safe_key(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def _digest_part(content_hash: str) -> str:
    return content_hash.split(":", 1)[-1]


def _secrets_for(cred_env: str | None) -> tuple[str, ...]:
    if not cred_env:
        return ()
    val = os.environ.get(cred_env, "")
    return (val,) if val else ()


def open_again(tree: Path) -> None:
    """``tree``, and each directory under it, open to its owner again — to read it, to change
    it and to enter it — where an agent or a command left it closed, so that what an attempt
    left standing can be taken away or copied over. A link is not followed, for what it names
    is not the copy's, and neither is a link handed as the tree itself. What cannot be
    opened — a directory of another user's — is left as it is."""
    import stat

    # A link handed as the tree itself names what is not the copy's: it is left exactly as
    # it is, and so is everything it names.
    if tree.is_symlink():
        return
    waiting = [tree]
    while waiting:
        here = waiting.pop()
        # A directory that is another user's keeps its mode: it is read all the same, for
        # what is under it may be the trial's own. What is no directory — a file handed
        # over by mistake — is left exactly as it is, execute bit and all.
        if not here.is_dir():
            continue
        try:
            os.chmod(here, here.stat().st_mode | stat.S_IRWXU)
        except OSError:
            pass
        try:
            with os.scandir(here) as under:
                waiting += [Path(one.path) for one in under if one.is_dir(follow_symlinks=False)]
        except OSError:
            pass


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
        if history not in ("none", "shallow"):
            raise ValueError(f"unsupported tree history mode: {history!r}")
        self.root = Path(root)
        self._provider_for = provider_for
        self._history = history
        self._clone = clone
        self._lock = threading.Lock()

    def _ensure_clone(self, source_id: str) -> tuple[Path, tuple[str, ...]]:
        target = self._provider_for(source_id)
        secrets = _secrets_for(target.credential_env)
        clone_dir = self.root / "clones" / _safe_key(source_id)
        if clone_dir.is_dir():
            return clone_dir, secrets
        clone_dir.parent.mkdir(parents=True, exist_ok=True)
        tmp_dir = Path(tempfile.mkdtemp(prefix="clone-", dir=clone_dir.parent))
        stage = tmp_dir / "repo"
        try:
            self._clone(target.clone_url, stage, credential_env=target.credential_env)
            os.replace(stage, clone_dir)
        except Exception as exc:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise TreeBuildError(
                scrub(f"failed to clone source {source_id!r}: {exc}", secrets)
            ) from None
        else:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        return clone_dir, secrets

    def base_tree(self, task: EvalTask) -> Path:
        """Return the cached base tree for ``task``, building it once per content_hash."""
        cached = self.root / "trees" / self._history / _digest_part(task.content_hash)
        if cached.is_dir():
            return cached
        with self._lock:
            if cached.is_dir():
                return cached
            return self._build_base_tree(task, cached)

    def _build_base_tree(self, task: EvalTask, cached: Path) -> Path:
        clone_dir, secrets = self._ensure_clone(task.source_id)
        cached.parent.mkdir(parents=True, exist_ok=True)
        tmp_dir = Path(tempfile.mkdtemp(prefix="tree-", dir=cached.parent))
        stage = tmp_dir / "work"
        try:
            if self._history == "shallow":
                git.export_history(clone_dir, stage, task.base_commit, depth=1)
            else:
                git.checkout(clone_dir, task.base_commit)
                git.export_tree(clone_dir, stage)
            os.replace(stage, cached)
        except git.GitError as exc:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            msg = scrub(f"failed to export {task.base_commit} for {task.task_id}: {exc}", secrets)
            low = (exc.stderr or str(exc)).lower()
            if (
                any(
                    needle in low
                    for needle in (
                        "unable to read tree",
                        "reference is not a tree",
                        "did not match",
                        "not a valid object",
                        "bad object",
                        "unknown revision",
                    )
                )
                or "cat-file" in str(exc).lower()
            ):
                raise MissingCommitError(msg) from None
            raise TreeBuildError(msg) from None
        except Exception as exc:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise TreeBuildError(
                scrub(f"failed to build base tree for {task.task_id}: {exc}", secrets)
            ) from None
        else:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        return cached

    def copy_for_trial(self, task: EvalTask, dest: Path) -> Path:
        """Copy the cached base tree into a fresh trial work directory ``dest``. What a run
        before left standing there is opened again before it is taken away: a directory the
        agent left closed must not hold the copy, and the trial with it, hostage."""
        src = self.base_tree(task)
        dest = Path(dest)
        if dest.exists():
            open_again(dest)
            shutil.rmtree(dest)
        shutil.copytree(src, dest, symlinks=True)
        return dest
