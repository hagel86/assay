"""Staged build context and build_recipe edge cases."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from test_environment import RECIPE_TEXT, TAG, a_recipe, listing, recipe

from assay.collect.environment import build_recipe, staged_context
from assay.testing.fake_docker import DIGEST, FakeDocker


def test_staging_continues_copying_files_after_skipping_an_excluded_or_test_file(
    tmp_path: Path,
) -> None:
    """Skipping an excluded or test file does not stop copying later files in the same directory."""
    root = tmp_path / "ctx"
    root.mkdir()
    (root / "a_test.py").write_text("def test_a(): ...\n", encoding="utf-8")
    (root / "z_keep.py").write_text("keep = 1\n", encoding="utf-8")

    with staged_context(root) as staged:
        assert listing(staged) == ["z_keep.py"], listing(staged)


def test_build_recipe_forwards_exclude_entries_to_the_staged_context(tmp_path: Path) -> None:
    """Files named in build_recipe's exclude parameter are absent from the staged context."""
    recipe_path = recipe(tmp_path)
    (recipe_path.parent / "secret.txt").write_text("do-not-copy\n", encoding="utf-8")
    (recipe_path.parent / "keep.txt").write_text("ok\n", encoding="utf-8")
    fake = FakeDocker()
    seen: list[str] = []

    def spy(argv: Sequence[str], env: Mapping[str, str], timeout: float) -> tuple[int, str, str]:
        if argv[1:2] == ["build"]:
            staged = Path(argv[-1])
            seen.extend(listing(staged))
        return fake(argv, env, timeout)

    built = build_recipe(
        a_recipe(recipe_path, RECIPE_TEXT),
        TAG,
        exclude=("secret.txt",),
        process=spy,
    )

    assert built == DIGEST
    assert seen == ["a.Dockerfile", "keep.txt"], seen
