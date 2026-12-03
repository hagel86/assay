"""Acceptance tests for EV4: base-tree builder and cache."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from assay import git
from assay.eval.tasks import EvalTask
from assay.eval.trees import MissingCommitError, SourceTarget, TreeBuildError, TreeCache


def _init_repo(tmp_path: Path) -> tuple[Path, str, str]:
    repo = tmp_path / "origin"
    repo.mkdir()
    env = {
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }

    def run(*args: str) -> str:
        res = subprocess.run(
            ["git", "-C", str(repo), *args],
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        return res.stdout.strip()

    run("init", "--quiet", "--initial-branch=main")
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    run("add", "app.py")
    run("commit", "-m", "base commit")
    base_sha = run("rev-parse", "HEAD")

    (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
    (repo / "future.py").write_text("secret = True\n", encoding="utf-8")
    run("add", "app.py", "future.py")
    run("commit", "-m", "future merge commit")
    merge_sha = run("rev-parse", "HEAD")
    return repo, base_sha, merge_sha


def _task(base_commit: str, content_seed: str = "a") -> EvalTask:
    return EvalTask(
        task_id="github:org/repo:1",
        content_hash="sha256:" + (content_seed * 64)[:64],
        source_id="src1",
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
