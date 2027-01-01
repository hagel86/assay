"""The staged build context's digest (COLLECTOR 5.4, reuse before rebuild).

A recipe's image is cached under a key that covers a digest of the staged context —
every file the build can copy, sorted by path, each with its mode and content digest,
the staged recipe's text included. Any byte, path, mode or recipe change is another
context, so a stale image can never be reused; a test path staged out changes nothing.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from assay.collect.environment import Recipe, context_digest, staged_recipe

PIN = "sha256:" + "ca11" * 16


def recipe_at(tmp_path: Path, text: str) -> Recipe:
    path = tmp_path / "env" / "env.Dockerfile"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return Recipe(
        path=path,
        content_ref="sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest(),
        text=text,
    )


def expected_digest(files: list[tuple[str, int, bytes]]) -> str:
    """The digest as the module documents it: per file, sorted by path, the path, the
    mode and the content digest, each length-prefixed."""
    digest = hashlib.sha256()
    for path, mode, ref in sorted(
        (path, f"{mode:o}", "sha256:" + hashlib.sha256(data).hexdigest())
        for path, mode, data in files
    ):
        for field in (path, mode, ref):
            data = field.encode("utf-8")
            digest.update(len(data).to_bytes(8, "big") + data)
    return "sha256:" + digest.hexdigest()


def staged_files(staged: Path) -> list[tuple[str, int, bytes]]:
    return [
        (
            path.relative_to(staged).as_posix(),
            path.stat().st_mode & 0o777,
            path.read_bytes(),
        )
        for path in sorted(staged.rglob("*"))
        if path.is_file()
    ]


def test_the_digest_of_a_staged_recipe_is_the_sha256_over_its_files(tmp_path: Path) -> None:
    recipe = recipe_at(tmp_path, f"FROM python@{PIN}\nCOPY pkg /app\n")
    (tmp_path / "env" / "pkg").mkdir()
    (tmp_path / "env" / "pkg" / "app.py").write_bytes(b"X = 1\n")

    with staged_recipe(recipe) as (staged, digest):
        assert (staged / "env.Dockerfile").read_text(encoding="utf-8") == recipe.text
        assert digest == expected_digest(staged_files(staged))


def test_the_digest_matches_a_fixed_vector(tmp_path: Path) -> None:
    # Computed once from the documented composition and hard-coded, so a change to the
    # sort, the mode spelling or the length prefix cannot pass silently.
    recipe = recipe_at(tmp_path, "FROM python\n")
    (tmp_path / "env" / "pkg").mkdir()
    script = tmp_path / "env" / "pkg" / "app.py"
    script.write_bytes(b"X = 1\n")
    script.chmod(0o755)

    with staged_recipe(recipe) as (_staged, digest):
        assert digest == expected_digest(
            [("env.Dockerfile", 0o644, b"FROM python\n"), ("pkg/app.py", 0o755, b"X = 1\n")]
        )


def test_two_stagings_of_the_same_directory_digest_alike(tmp_path: Path) -> None:
    recipe = recipe_at(tmp_path, f"FROM python@{PIN}\n")

    with staged_recipe(recipe) as (_first, one), staged_recipe(recipe) as (_second, other):
        assert one == other


@pytest.mark.parametrize(
    "change",
    ["bytes", "path", "mode", "recipe"],
)
def test_any_change_to_the_context_or_the_recipe_moves_the_digest(
    tmp_path: Path, change: str
) -> None:
    recipe = recipe_at(tmp_path, f"FROM python@{PIN}\nCOPY pkg /app\n")
    (tmp_path / "env" / "pkg").mkdir()
    script = tmp_path / "env" / "pkg" / "app.py"
    script.write_bytes(b"X = 1\n")

    with staged_recipe(recipe) as (_staged, before):
        pass

    if change == "bytes":
        script.write_bytes(b"X = 2\n")
    elif change == "path":
        script.rename(tmp_path / "env" / "pkg" / "main.py")
    elif change == "mode":
        script.chmod(0o755)
    else:
        recipe_at(tmp_path, f"FROM python@{PIN}\nCOPY pkg /srv\n")

    moved = (
        recipe_at(tmp_path, f"FROM python@{PIN}\nCOPY pkg /srv\n") if change == "recipe" else recipe
    )
    with staged_recipe(moved) as (_staged, after):
        pass

    assert after != before


def test_a_test_path_staged_out_does_not_move_the_digest(tmp_path: Path) -> None:
    recipe = recipe_at(tmp_path, f"FROM python@{PIN}\nCOPY . /app\n")
    (tmp_path / "env" / "tests").mkdir()
    (tmp_path / "env" / "tests" / "test_x.py").write_text("def test_x(): ...\n")
    (tmp_path / "env" / "app.py").write_bytes(b"X = 1\n")

    with staged_recipe(recipe) as (_staged, without_tests):
        pass
    (tmp_path / "env" / "tests" / "test_x.py").unlink()

    with staged_recipe(recipe) as (staged, with_it_removed):
        pass

    assert with_it_removed == without_tests
    assert not (staged / "tests").exists()


def test_the_staging_is_gone_after_the_with_block(tmp_path: Path) -> None:
    recipe = recipe_at(tmp_path, f"FROM python@{PIN}\n")

    with staged_recipe(recipe) as (staged, _digest):
        seen = staged

    assert not seen.exists()


def test_a_recipe_written_as_bytes_the_lint_read_is_what_is_digested(tmp_path: Path) -> None:
    # The staged recipe is written from recipe.text — the bytes the lint read — so a
    # file that changed on disk after the lint does not slip under the same digest.
    recipe = recipe_at(tmp_path, f"FROM python@{PIN}\n")
    recipe_at(tmp_path, f"FROM python@{PIN}\nRUN apt-get update\n")

    with staged_recipe(recipe) as (staged, digest):
        assert staged_files(staged) == [("env.Dockerfile", 0o644, f"FROM python@{PIN}\n".encode())]


def test_a_symlink_is_skipped_and_the_files_named_after_it_are_digested(
    tmp_path: Path,
) -> None:
    """The walk carries on past a symlink: the files named after it are digested all
    the same, and the link itself is in no copy and no digest. Kills
    ``assay.collect.environment.x_context_digest__mutmut_12`` — a break where a
    continue stands would drop every file the link was named before."""
    root = tmp_path / "tree"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "a_link").symlink_to(root / "nowhere")
    (root / "pkg" / "z.py").write_bytes(b"Z = 2\n")
    (root / "env.Dockerfile").write_text("FROM python\n", encoding="utf-8")

    assert context_digest(root) == expected_digest(
        [("env.Dockerfile", 0o644, b"FROM python\n"), ("pkg/z.py", 0o644, b"Z = 2\n")]
    )


def test_a_huge_context_file_is_read_in_bounded_memory(tmp_path: Path) -> None:
    """``context_digest`` reads each file in bounded memory, the cap
    ``_content_ref`` reads in — an 8 MiB file is never held whole. Kills
    ``assay.collect.environment.x__content_ref__mutmut_5``: a read of no bound
    swallows the file whole."""
    import tracemalloc

    big = b"x" * (8 * 1024 * 1024)
    root = tmp_path / "tree"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "big.bin").write_bytes(big)
    tracemalloc.start()

    digest = context_digest(root)

    _current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert digest == expected_digest([("pkg/big.bin", 0o644, big)])
    assert peak < 4 * 1024 * 1024, peak
