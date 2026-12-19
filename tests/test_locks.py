"""The dependency lock digest of a tree (COLLECTOR 5.4, reuse before rebuild).

``lock_digest`` is spelling over a tree: the sorted (relative path, content digest) of
the lock files it holds, hashed length-prefixed, ``""`` when it holds none. No package
manager is run or parsed — the tests pin the digest, its movement, and what is not
read (symlinks), all without one.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest
from hypothesis import given
from hypothesis import strategies as st

from assay.collect.locks import DEFAULT_LOCKFILES, lock_digest

PYTHON_LOCK = ("requirements.lock", b"requests==2.31.0\n")
NPM_LOCK = ("web/package-lock.json", b'{\n  "lockfileVersion": 3\n}\n')


def content_ref(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def expected_digest(files: list[tuple[str, bytes]]) -> str:
    """The digest as the module documents it: per file, sorted by path, the path and its
    content digest, each length-prefixed so field borders cannot blur."""
    digest = hashlib.sha256()
    for path, ref in sorted((path, content_ref(data)) for path, data in files):
        for field in (path, ref):
            data = field.encode("utf-8")
            digest.update(len(data).to_bytes(8, "big") + data)
    return "sha256:" + digest.hexdigest()


def make_tree(tmp_path: Path, files: list[tuple[str, bytes]]) -> Path:
    for name, data in files:
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return tmp_path


# --- the digest over known files ---------------------------------------------------


def test_the_digest_is_the_sha256_over_the_sorted_length_prefixed_files(
    tmp_path: Path,
) -> None:
    tree = make_tree(tmp_path, [PYTHON_LOCK, NPM_LOCK])

    assert lock_digest(tree) == expected_digest([PYTHON_LOCK, NPM_LOCK])


def test_the_digest_matches_a_fixed_vector(tmp_path: Path) -> None:
    # Computed once from the documented composition over these two files and hard-coded,
    # so a change to the sort, the length prefix or the encoding cannot pass silently.
    tree = make_tree(tmp_path, [PYTHON_LOCK, NPM_LOCK])

    assert lock_digest(tree) == (
        "sha256:7de814e7ab20a15327399697f0809d8019da29216297d22476a9ac1594a97d1e"
    )


@pytest.mark.parametrize("changed", [0, 1])
def test_a_file_added_changed_or_removed_moves_the_digest(tmp_path: Path, changed: int) -> None:
    before = lock_digest(make_tree(tmp_path / "a", [PYTHON_LOCK, NPM_LOCK]))

    if changed == 0:  # one lock's bytes change
        after = lock_digest(make_tree(tmp_path / "b", [PYTHON_LOCK, (NPM_LOCK[0], b"{}\n")]))
    else:  # a further lock is added
        after = lock_digest(
            make_tree(tmp_path / "c", [PYTHON_LOCK, NPM_LOCK, ("go.sum", b"one two\n")])
        )

    assert after != before


def test_a_file_removed_moves_the_digest(tmp_path: Path) -> None:
    before = lock_digest(make_tree(tmp_path / "a", [PYTHON_LOCK, NPM_LOCK]))

    tree = make_tree(tmp_path / "b", [PYTHON_LOCK, NPM_LOCK])
    (tree / NPM_LOCK[0]).unlink()

    assert lock_digest(tree) != before


def test_an_empty_tree_and_a_tree_with_no_lock_file_give_the_empty_digest(
    tmp_path: Path,
) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    no_lock = make_tree(tmp_path / "code", [("src/app.py", b"X = 1\n")])

    assert lock_digest(empty) == ""
    assert lock_digest(no_lock) == ""


def test_the_order_the_files_were_written_in_does_not_matter(tmp_path: Path) -> None:
    first = make_tree(tmp_path / "a", [NPM_LOCK, PYTHON_LOCK])
    second = make_tree(tmp_path / "b", [PYTHON_LOCK, NPM_LOCK])

    assert lock_digest(first) == lock_digest(second)


@given(st.permutations([0, 1, 2, 3]))
def test_any_permutation_of_the_same_lock_files_digests_alike(
    tmp_path_factory: pytest.TempPathFactory, order: list[int]
) -> None:
    # The law: the digest covers the set of (path, bytes), never the order a walk met
    # them in. Any shuffle of the writes lands on one digest.
    files = [PYTHON_LOCK, NPM_LOCK, ("go.sum", b"one two\n"), ("Gemfile.lock", b"GEM\n")]
    root = Path(tmp_path_factory.mktemp("locks-order"))
    first = make_tree(root / "a", [files[index] for index in order])
    second = make_tree(root / "b", files)

    assert lock_digest(first) == lock_digest(second)


def test_the_digest_is_the_same_in_a_fresh_process(tmp_path: Path) -> None:
    tree = make_tree(tmp_path, [PYTHON_LOCK, NPM_LOCK])
    code = (
        "from pathlib import Path; from assay.collect.locks import lock_digest;"
        f"print(lock_digest(Path({str(tree)!r})))"
    )

    fresh = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "PYTHONHASHSEED": "12345"},
    )

    assert fresh.stdout.strip() == lock_digest(tree)


# --- what is and is not a lock file ------------------------------------------------


def test_the_names_the_default_list_knows_are_read_at_any_depth(tmp_path: Path) -> None:
    tree = make_tree(tmp_path, [("a/b/c/Gemfile.lock", b"GEM\n")])

    assert lock_digest(tree) == expected_digest([("a/b/c/Gemfile.lock", b"GEM\n")])


def test_a_file_the_default_list_does_not_name_is_not_read(tmp_path: Path) -> None:
    # "notes.txt" sorts before "requirements.lock": a walk that stops at a file the
    # list does not name would miss the lock behind it
    tree = make_tree(
        tmp_path,
        [("conan.lock", b"pkgs\n"), ("notes.txt", b"...\n"), ("requirements.lock", b"one\n")],
    )

    assert lock_digest(tree) == expected_digest([("requirements.lock", b"one\n")])


def test_a_configured_glob_adds_names(tmp_path: Path) -> None:
    tree = make_tree(tmp_path, [("vendor/conan.lock", b"pkgs\n")])

    assert lock_digest(tree) == ""
    assert lock_digest(tree, extra=("vendor/*.lock",)) == expected_digest(
        [("vendor/conan.lock", b"pkgs\n")]
    )


def test_the_default_list_names_the_lockfiles_six_managers_leave_in_evidence() -> None:
    # The list is spelling only — but it must name what the recipe lint's lockfile
    # evidence already knows (npm, Maven, Gradle, .NET), and the locks of the managers
    # it judges by flag (Cargo) and the common spellings of the rest.
    for spelling in (
        "**/package-lock.json",
        "**/npm-shrinkwrap.json",
        "**/Cargo.lock",
        "**/lockfile.json",
        "**/gradle.lockfile",
        "**/packages.lock.json",
        "**/go.sum",
        "**/poetry.lock",
        "**/uv.lock",
        "**/Pipfile.lock",
        "**/requirements.lock",
        "**/yarn.lock",
        "**/pnpm-lock.yaml",
        "**/Gemfile.lock",
        "**/composer.lock",
        "**/mix.lock",
        "**/Package.resolved",
        "**/pubspec.lock",
    ):
        assert spelling in DEFAULT_LOCKFILES, spelling


# --- what is never read ------------------------------------------------------------


def test_a_symlink_named_for_a_lockfile_is_not_followed(tmp_path: Path) -> None:
    outside = make_tree(tmp_path / "outside", [("real.lock", b"secret contents\n")])
    tree = make_tree(tmp_path / "tree", [("requirements.lock", b"requests==2.31.0\n")])
    os.symlink(outside / "real.lock", tree / "Cargo.lock")

    # the symlink sorts before the real lock: a walk that stops at the link would
    # miss the lock behind it
    assert lock_digest(tree) == expected_digest([("requirements.lock", b"requests==2.31.0\n")])


def test_a_symlinked_directory_is_not_descended(tmp_path: Path) -> None:
    outside = make_tree(tmp_path / "outside", [("Cargo.lock", b"secret contents\n")])
    tree = tmp_path / "tree"
    tree.mkdir()
    os.symlink(outside, tree / "vendor")

    assert lock_digest(tree) == ""


# --- large trees and large files ---------------------------------------------------


def test_a_huge_lock_file_is_read_in_bounded_memory(tmp_path: Path) -> None:
    import tracemalloc

    big = b"x" * (8 * 1024 * 1024)  # 8 MiB in one lock file
    tree = make_tree(tmp_path, [("Cargo.lock", big)])
    tracemalloc.start()

    digest = lock_digest(tree)

    _current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert digest == expected_digest([("Cargo.lock", big)])
    assert peak < 4 * 1024 * 1024, peak  # the file is never held whole


def test_a_tree_of_ten_thousand_files_is_walked_without_recursion(tmp_path: Path) -> None:
    files = [
        (f"pkg/d/place/locks-a-{index:04d}/Cargo.lock", b"same bytes\n") for index in range(100)
    ]
    files += [(f"pkg/d/place/filler-{index:04d}/app.py", b"X = 1\n") for index in range(9_900)]
    tree = make_tree(tmp_path, files)

    assert lock_digest(tree) == expected_digest(
        [(path, data) for path, data in files if path.endswith("Cargo.lock")]
    )


def test_a_matched_lock_file_nobody_can_read_is_skipped(tmp_path: Path) -> None:
    tree = make_tree(tmp_path, [("requirements.lock", b"one\n"), ("Cargo.lock", b"secret\n")])
    os.chmod(tree / "Cargo.lock", 0o000)

    # the digest is over what could be read: a tree with a lock file nobody can read
    # digests as one without it
    assert lock_digest(tree) == expected_digest([("requirements.lock", b"one\n")])
    os.chmod(tree / "Cargo.lock", 0o644)  # let the test's own cleanup take the tree away


def test_a_lock_file_that_vanishes_before_the_read_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = make_tree(tmp_path, [("a/requirements.lock", b"one\n"), ("b/Cargo.lock", b"two\n")])
    real_open = cast("Callable[..., object]", Path.open)

    def flaky_open(path: Path, *args: object, **kwargs: object) -> object:
        if path.name == "Cargo.lock":
            # a lock file that has gone behaves like one that cannot be read
            raise FileNotFoundError(2, "No such file or directory")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", flaky_open)

    assert lock_digest(tree) == expected_digest([("a/requirements.lock", b"one\n")])


def test_a_lockfiles_glob_ending_in_a_slash_ends_the_dry_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # pinned here: the run refuses a lockfiles glob that can match no file, as it
    # refuses every glob here
    import yaml

    document = {
        "schema_version": 1,
        "collector_version": "0.1.0",
        "catalog": f"file://{tmp_path / 'catalog'}",
        "review": {"required": False, "mode": "auto"},
        "sources": [
            {
                "id": "a",
                "provider": "github",
                "repo": "acme/a",
                "visibility": "public",
                "tenant": "platform",
                "default_branch": "main",
                "issue_tracker": {"type": "none"},
                "environment": {
                    "image": "registry.example.net/assay/a@sha256:" + "ab12" * 16,
                    "test_cmd": ["python", "-m", "pytest", "tests"],
                    "lockfiles": ["**/conan.lock/"],
                },
            }
        ],
    }
    config = tmp_path / "collector.yaml"
    config.write_text(yaml.safe_dump(document), encoding="utf-8")

    from assay.cli import main

    code = main(["collect", "--config", str(config), "--dry-run"])
    said = capsys.readouterr().err

    assert code != 0, said
    assert "**/conan.lock/" in said, said
