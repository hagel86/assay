"""Acceptance tests for EV4: base-tree builder and cache."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

from assay import __version__, git
from assay.config.errors import ConfigError
from assay.eval.tasks import EvalTask
from assay.eval.trees import (
    MissingCommitError,
    SourceTarget,
    TreeBuildError,
    TreeCache,
    provider_for_collector_config,
)

_GIT_ENV = {
    "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}


def _git(repo: Path, *args: str) -> str:
    """Run git in ``repo`` with a fixed identity and no user or system config."""
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        env=_GIT_ENV,
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


def _init_repo(tmp_path: Path) -> tuple[Path, str, str]:
    repo = tmp_path / "origin"
    repo.mkdir()
    _git(repo, "init", "--quiet", "--initial-branch=main")
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "base commit")
    base_sha = _git(repo, "rev-parse", "HEAD")

    (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
    (repo / "future.py").write_text("secret = True\n", encoding="utf-8")
    _git(repo, "add", "app.py", "future.py")
    _git(repo, "commit", "-m", "future merge commit")
    merge_sha = _git(repo, "rev-parse", "HEAD")
    return repo, base_sha, merge_sha


def _task(base_commit: str, content_seed: str = "a", *, source_id: str = "src1") -> EvalTask:
    return EvalTask(
        task_id="github:org/repo:1",
        content_hash="sha256:" + (content_seed * 64)[:64],
        source_id=source_id,
        base_commit=base_commit,
        image="sha256:" + "b" * 64,
        test_cmd=("pytest",),
        log_parser="pytest_json",
        problem_statement="Fix x",
        test_patch="",
        fail_to_pass=("tests/test_a.py::test_1",),
        pass_to_pass=(),
        human_minutes=15.0,
        human_bucket="under_15_min",
        hints=None,
        visibility="public",
    )


def test_history_none_has_no_git_and_matches_base_commit(tmp_path: Path) -> None:
    repo, base_sha, _ = _init_repo(tmp_path)
    cache = TreeCache(
        tmp_path / "cache",
        provider_for=lambda _: SourceTarget(str(repo)),
        history="none",
    )
    tree = cache.base_tree(_task(base_sha))
    assert (tree / "app.py").read_text(encoding="utf-8") == "x = 1\n"
    assert not (tree / "future.py").exists()
    assert not (tree / ".git").exists()


def test_history_shallow_has_one_commit_and_hides_future_and_metadata(tmp_path: Path) -> None:
    repo, base_sha, merge_sha = _init_repo(tmp_path)
    cache = TreeCache(
        tmp_path / "cache",
        provider_for=lambda _: SourceTarget(str(repo)),
        history="shallow",
    )
    tree = cache.base_tree(_task(base_sha))
    assert (tree / "app.py").read_text(encoding="utf-8") == "x = 1\n"
    assert not (tree / "future.py").exists()
    assert (tree / ".git").is_dir()

    log = subprocess.run(
        ["git", "-C", str(tree), "rev-list", "--count", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert log.stdout.strip() == "1"

    cat_future = subprocess.run(
        ["git", "-C", str(tree), "cat-file", "-e", merge_sha],
        capture_output=True,
        text=True,
    )
    assert cat_future.returncode != 0

    for subcmd in (("remote",), ("tag",), ("branch",)):
        out = subprocess.run(
            ["git", "-C", str(tree), *subcmd], check=True, capture_output=True, text=True
        )
        if subcmd == ("branch",):
            assert "main" not in out.stdout
        else:
            assert out.stdout.strip() == ""
    assert not (tree / ".git" / "hooks").exists()


def test_second_base_tree_uses_cache_and_copy_for_trial_is_independent(tmp_path: Path) -> None:
    repo, base_sha, _ = _init_repo(tmp_path)
    clone_calls: list[tuple[str, Path, str | None]] = []

    def counting_clone(url: str, dest: Path, *, credential_env: str | None = None) -> None:
        clone_calls.append((url, dest, credential_env))
        git.clone(url, dest, credential_env=credential_env)

    cache = TreeCache(
        tmp_path / "cache",
        provider_for=lambda _: SourceTarget(str(repo)),
        clone=counting_clone,
    )
    task = _task(base_sha)
    first = cache.base_tree(task)
    second = cache.base_tree(task)
    assert first == second
    assert len(clone_calls) == 1

    trial_dir = tmp_path / "trial-work"
    copied = cache.copy_for_trial(task, trial_dir)
    (copied / "app.py").write_text("x = 999\n", encoding="utf-8")
    assert (first / "app.py").read_text(encoding="utf-8") == "x = 1\n"


def test_private_clone_passes_cred_name_and_never_leaks_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base_sha, _ = _init_repo(tmp_path)
    secret = "ghp_PrivateTokenNeverLeak987654321"
    monkeypatch.setenv("ASSAY_TEST_PRIVATE_TOK", secret)

    captured: list[tuple[list[str], dict[str, str]]] = []
    real_popen = subprocess.Popen

    class SpyPopen(real_popen):  # type: ignore[misc, valid-type]
        def __init__(self, args: Any, *pargs: Any, **kwargs: Any) -> None:
            argv = [str(a) for a in args]
            env = dict(kwargs.get("env") or {})
            captured.append((argv, env))
            if len(argv) >= 2 and argv[1] == "clone":
                argv = [
                    str(repo) if a == "https://private.example/org/repo.git" else a for a in argv
                ]
            super().__init__(argv, *pargs, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", SpyPopen)
    cache = TreeCache(
        tmp_path / "cache",
        provider_for=lambda _: SourceTarget(
            "https://private.example/org/repo.git", credential_env="ASSAY_TEST_PRIVATE_TOK"
        ),
        history="shallow",
    )
    tree = cache.base_tree(_task(base_sha))
    assert secret not in str(tree)
    for path in tree.rglob("*"):
        if path.is_file():
            assert secret.encode() not in path.read_bytes()

    assert captured, "expected git subprocess calls"
    clone_seen = False
    for argv, env in captured:
        assert all(secret not in part for part in argv)
        if len(argv) >= 2 and argv[1] == "clone":
            clone_seen = True
            assert "ASSAY_TEST_PRIVATE_TOK" in env.get("GIT_CONFIG_VALUE_0", "")
            assert secret not in env.get("GIT_CONFIG_VALUE_0", "")
        else:
            assert all(secret not in val for val in env.values())
    assert clone_seen

    def failing_clone(url: str, dest: Path, *, credential_env: str | None = None) -> None:
        raise git.GitError(f"fatal: auth failed with {secret}", 128, secret)

    err_cache = TreeCache(
        tmp_path / "cache-err",
        provider_for=lambda _: SourceTarget(
            "https://private.example/org/repo.git", credential_env="ASSAY_TEST_PRIVATE_TOK"
        ),
        clone=failing_clone,
    )
    with pytest.raises(TreeBuildError) as exc_info:
        err_cache.base_tree(_task(base_sha, content_seed="z"))
    assert secret not in str(exc_info.value)


def test_missing_base_commit_raises_typed_error(tmp_path: Path) -> None:
    repo, _, _ = _init_repo(tmp_path)
    cache = TreeCache(
        tmp_path / "cache",
        provider_for=lambda _: SourceTarget(str(repo)),
        history="none",
    )
    with pytest.raises(MissingCommitError):
        cache.base_tree(_task("f" * 40))


def test_the_error_of_a_tree_that_cannot_be_moved_into_the_cache_says_from_where_and_to_where(
    tmp_path: Path,
) -> None:
    repo, base_sha, _ = _init_repo(tmp_path)
    root = tmp_path / "cache"
    cache = TreeCache(root, provider_for=lambda _: SourceTarget(str(repo)))
    # A file sits where the tree is moved to, so the move fails once the tree is built.
    cached = root / "trees" / "none" / ("a" * 64)
    cached.parent.mkdir(parents=True)
    cached.write_text("not a directory", encoding="utf-8")

    with pytest.raises(TreeBuildError) as refused:
        cache.base_tree(_task(base_sha))

    # It says what could not be moved, the tree staged in a directory of its own beside the
    # cache's trees, and where it was to go.
    said = str(refused.value)
    staged = re.escape(str(cached.parent)) + r"/tree-[^/']+"
    assert re.fullmatch(
        rf"failed to build base tree for github:org/repo:1: "
        rf"\[Errno \d+\] [^:]+: '{staged}/work' -> '{re.escape(str(cached))}'",
        said,
    ), said


def test_a_history_mode_that_is_not_known_is_refused_by_its_name(tmp_path: Path) -> None:
    with pytest.raises(ValueError) as refused:
        TreeCache(
            tmp_path / "cache",
            provider_for=lambda _: SourceTarget("unused"),
            history="full",
        )
    assert str(refused.value) == "unsupported tree history mode: 'full'"


def test_each_source_is_cloned_under_the_cache_root_and_the_second_after_the_first(
    tmp_path: Path,
) -> None:
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
    repo_a, base_a, _ = _init_repo(tmp_path / "a")
    repo_b, base_b, _ = _init_repo(tmp_path / "b")
    repos = {"src-a": repo_a, "src-b": repo_b}
    staged: list[Path] = []

    def noting_clone(url: str, dest: Path, *, credential_env: str | None = None) -> None:
        staged.append(dest)
        git.clone(url, dest, credential_env=credential_env)

    root = tmp_path / "cache"
    cache = TreeCache(root, provider_for=lambda s: SourceTarget(str(repos[s])), clone=noting_clone)

    tree_a = cache.base_tree(_task(base_a, source_id="src-a"))
    tree_b = cache.base_tree(_task(base_b, content_seed="b", source_id="src-b"))

    assert (tree_a / "app.py").read_text(encoding="utf-8") == "x = 1\n"
    assert (tree_b / "app.py").read_text(encoding="utf-8") == "x = 1\n"
    # Each clone is made beside where it stays, under the cache root's `clones`, in a staging
    # directory of its own, and stays. The path a clone is given is said in full: a clone
    # given another path is told so here.
    assert [dest.parent.parent for dest in staged] == [root / "clones"] * 2
    assert [dest.name for dest in staged] == ["repo", "repo"]
    assert [dest.parent.name[:6] for dest in staged] == ["clone-", "clone-"]
    assert len(list((root / "clones").iterdir())) == 2


def test_same_source_different_content_hash_reuses_single_clone(tmp_path: Path) -> None:
    repo, base_sha, merge_sha = _init_repo(tmp_path)
    clone_calls: list[tuple[str, Path, str | None]] = []

    def counting_clone(url: str, dest: Path, *, credential_env: str | None = None) -> None:
        clone_calls.append((url, dest, credential_env))
        git.clone(url, dest, credential_env=credential_env)

    cache = TreeCache(
        tmp_path / "cache",
        provider_for=lambda _: SourceTarget(str(repo)),
        history="none",
        clone=counting_clone,
    )
    tree_a = cache.base_tree(_task(base_sha, content_seed="a"))
    tree_b = cache.base_tree(_task(merge_sha, content_seed="b"))

    assert tree_a != tree_b
    assert len(clone_calls) == 1
    assert (tree_a / "app.py").read_text(encoding="utf-8") == "x = 1\n"
    assert not (tree_a / "future.py").exists()
    assert (tree_b / "app.py").read_text(encoding="utf-8") == "x = 2\n"
    assert (tree_b / "future.py").read_text(encoding="utf-8") == "secret = True\n"


def test_provider_for_collector_config_resolves_targets_and_errors(tmp_path: Path) -> None:
    repo, base_sha, _ = _init_repo(tmp_path)
    digest = "sha256:" + "a" * 64
    cfg_path = tmp_path / "collector.yaml"
    cfg_path.write_text(
        f"""\
schema_version: 1
collector_version: "{__version__}"
catalog: "file://{tmp_path / "catalog"}"
sources:
  - id: public-gh
    provider: github
    repo: acme/pub
    visibility: public
    tenant: eng
    default_branch: main
    auth: {{method: none}}
    issue_tracker: {{type: none}}
    environment:
      image: "registry.example/pub@{digest}"
      test_cmd: [pytest]
      log_parser: pytest_json
  - id: enterprise-gh
    provider: github
    host: github.example.com
    repo: acme/priv
    visibility: private
    tenant: eng
    default_branch: main
    auth: {{method: token, token_env: ASSAY_GH_PRIV_TOKEN}}
    issue_tracker: {{type: none}}
    environment:
      image: "registry.example/priv@{digest}"
      test_cmd: [pytest]
      log_parser: pytest_json
  - id: unsupported-gl
    provider: gitlab
    host: https://gitlab.example.net
    repo: acme/gl
    visibility: public
    tenant: eng
    default_branch: main
    auth: {{method: none}}
    issue_tracker: {{type: none}}
    environment:
      image: "registry.example/gl@{digest}"
      test_cmd: [pytest]
      log_parser: pytest_json
""",
        encoding="utf-8",
    )

    resolve = provider_for_collector_config(cfg_path)
    assert resolve("public-gh") == SourceTarget(
        clone_url="https://github.com/acme/pub.git",
        credential_env=None,
    )
    assert resolve("enterprise-gh") == SourceTarget(
        clone_url="https://github.example.com/acme/priv.git",
        credential_env="ASSAY_GH_PRIV_TOKEN",
    )
    with pytest.raises(ConfigError):
        resolve("no-such-source")
    with pytest.raises(ConfigError):
        resolve("unsupported-gl")

    seen: list[tuple[str, str | None]] = []

    def local_clone(url: str, dest: Path, *, credential_env: str | None = None) -> None:
        seen.append((url, credential_env))
        git.clone(str(repo), dest)

    cache = TreeCache(
        tmp_path / "cache",
        provider_for=resolve,
        history="none",
        clone=local_clone,
    )
    tree = cache.base_tree(_task(base_sha, source_id="enterprise-gh"))
    assert seen == [("https://github.example.com/acme/priv.git", "ASSAY_GH_PRIV_TOKEN")]
    assert (tree / "app.py").read_text(encoding="utf-8") == "x = 1\n"


def _commit_a_symlink(repo: Path) -> str:
    """A commit holding ``target.txt`` and ``link``, a relative link to it."""
    (repo / "target.txt").write_text("followed\n", encoding="utf-8")
    os.symlink("target.txt", repo / "link")
    _git(repo, "add", "target.txt", "link")
    _git(repo, "commit", "-m", "add a symlink")
    return _git(repo, "rev-parse", "HEAD")


@pytest.mark.parametrize("history", ["none", "shallow"])
def test_a_trials_copy_of_the_base_tree_keeps_its_symlinks(tmp_path: Path, history: str) -> None:
    # A symlink in a repository is a path, not the contents of whatever it points at. The
    # base tree is the agent's whole view of the repository, and a trial's copy of it is
    # where the agent works, so both carry the link as a link. Followed instead, the copy
    # would hold this machine's contents of the target under the link's name.
    repo, _, _ = _init_repo(tmp_path)
    link_sha = _commit_a_symlink(repo)
    cache = TreeCache(
        tmp_path / f"cache-{history}",
        provider_for=lambda _: SourceTarget(str(repo)),
        history=history,
    )
    task = _task(link_sha)
    tree = cache.base_tree(task)
    assert (tree / "link").is_symlink()
    assert os.readlink(tree / "link") == "target.txt"

    dest = tmp_path / f"trial-{history}"
    cache.copy_for_trial(task, dest)
    assert (dest / "link").is_symlink()
    assert os.readlink(dest / "link") == "target.txt"
    assert (dest / "target.txt").read_text(encoding="utf-8") == "followed\n"
