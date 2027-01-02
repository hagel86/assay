"""Staged build context and build_recipe edge cases."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path

import pytest
from test_environment import RECIPE_TEXT, TAG, a_recipe, listing, recipe

from assay.collect import environment
from assay.collect.environment import build_recipe, staged_context
from assay.collect.validation import RunnerInstallError
from assay.testing.fake_docker import DIGEST, FakeDocker


@pytest.fixture(autouse=True)
def _build_recipe_in_process(tmp_path: Path) -> Iterator[None]:
    """Build once in process before each test here, so every test in this file is
    held to ``build_recipe``'s mutants: the mutation run selects the tests whose
    coverage it can see in this process, and the C-locale test's own build runs in
    a subprocess, invisible to that selection."""
    built = build_recipe(a_recipe(recipe(tmp_path), RECIPE_TEXT), TAG, process=FakeDocker())
    assert built == DIGEST
    yield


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


def test_build_recipe_forwards_test_paths_to_the_staged_context(tmp_path: Path) -> None:
    """A file only a configured test path names is absent from the staged context the
    build copies — the default matcher alone never names it."""
    recipe_path = recipe(tmp_path)
    (recipe_path.parent / "specs").mkdir()
    (recipe_path.parent / "specs" / "api.yaml").write_text("paths: {}\n", encoding="utf-8")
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
        test_paths=("specs/**",),
        process=spy,
    )

    assert built == DIGEST
    # the emptied directory itself stays (the staging keeps it), its file does not
    assert seen == ["a.Dockerfile", "keep.txt", "specs"], seen


def test_build_recipe_scrubs_a_secret_from_a_failed_builds_tail(tmp_path: Path) -> None:
    """A build that fails leaves a tail scrubbed of the secrets the source resolved."""
    fake = FakeDocker(build_results=[(1, "pushing with ghp_buildsecret to the registry", "")])

    with pytest.raises(RunnerInstallError) as raised:
        build_recipe(
            a_recipe(recipe(tmp_path), RECIPE_TEXT),
            TAG,
            process=fake,
            secrets=("ghp_buildsecret",),
        )

    said = str(raised.value)
    assert "ghp_buildsecret" not in said, said
    assert "***" in said, said


def test_build_recipe_writes_staged_dockerfile_as_utf8_under_c_locale(tmp_path: Path) -> None:
    """The staged Dockerfile is written as UTF-8 even under a C/ASCII locale."""
    recipe_path = recipe(tmp_path)
    text = RECIPE_TEXT + "# café\n"
    script = (
        "from pathlib import Path\n"
        "from assay.collect.environment import Recipe, build_recipe\n"
        "from assay.testing.fake_docker import DIGEST, FakeDocker\n"
        "fake = FakeDocker()\n"
        "seen = []\n"
        "def spy(argv, env, timeout):\n"
        "    if argv[1:2] == ['build']:\n"
        "        seen.append(Path(argv[argv.index('--file') + 1]).read_bytes())\n"
        "    return fake(argv, env, timeout)\n"
        f"text = {ascii(text)}\n"
        f"r = Recipe(path=Path({str(recipe_path)!r}), content_ref='sha256:' + '0'*64, text=text)\n"
        f"digest = build_recipe(r, {TAG!r}, process=spy)\n"
        "assert digest == DIGEST, digest\n"
        "assert seen == [text.encode('utf-8')], seen\n"
    )
    src_root = str(Path(environment.__file__).resolve().parents[2])
    existing_pp = os.environ.get("PYTHONPATH", "")
    env = {
        **os.environ,
        "LC_ALL": "C",
        "PYTHONUTF8": "0",
        "PYTHONCOERCECLOCALE": "0",
        "PYTHONPATH": f"{src_root}{os.pathsep}{existing_pp}" if existing_pp else src_root,
    }

    result = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, (result.stdout, result.stderr)


def test_build_recipe_writes_the_staged_dockerfile_as_utf8_in_process(tmp_path: Path) -> None:
    """The staged Dockerfile is the UTF-8 bytes of the recipe's text. Asserted in
    process — where the mutation run's per-test coverage can see this test beside
    ``build_recipe`` (the C-locale test beside this one only exercises it in a
    subprocess, which that run's selection cannot see) — so a staged write that
    leaned on the platform's default encoding fails or mojibakes the café comment
    wherever the default is not UTF-8."""
    recipe_path = recipe(tmp_path)
    text = RECIPE_TEXT + "# café\n"
    fake = FakeDocker()
    seen: list[bytes] = []

    def spy(argv: Sequence[str], env: Mapping[str, str], timeout: float) -> tuple[int, str, str]:
        if argv[1:2] == ["build"]:
            staged = Path(argv[-1])
            seen.append((staged / "a.Dockerfile").read_bytes())
        return fake(argv, env, timeout)

    built = build_recipe(a_recipe(recipe_path, text), TAG, process=spy)

    assert built == DIGEST
    assert seen == [text.encode("utf-8")], seen


def test_build_recipe_builds_behind_the_mirror_from_the_staged_recipe(
    tmp_path: Path,
) -> None:
    """The mirror stands over the build, and the Dockerfile the build reads is the
    staged copy of the recipe, written from the text the lint saw. Kills
    ``assay.collect.environment.x__build_recipe__mutmut_11`` (a mirror of None),
    ``_14`` (the staged Dockerfile's path) and ``_17`` (the mirror argument)."""
    recipe_path = recipe(tmp_path)
    mirror = "https://mirror.example.invalid/"
    fake = FakeDocker()
    seen: dict[str, str] = {}

    def spy(argv: Sequence[str], env: Mapping[str, str], timeout: float) -> tuple[int, str, str]:
        args = [str(one) for one in argv]
        if "--build-arg" in args:
            seen["mirror"] = args[args.index("--build-arg") + 1]
        if "--file" in args:
            staged = Path(args[args.index("--file") + 1])
            seen["dockerfile"] = staged.name
            seen["text"] = staged.read_text(encoding="utf-8")
            seen["dir"] = str(staged.parent)
        return fake(argv, env, timeout)

    built = build_recipe(a_recipe(recipe_path, RECIPE_TEXT), TAG, process=spy, mirror=mirror)

    assert built == DIGEST
    assert seen["mirror"] == f"ASSAY_MIRROR={mirror}", seen
    assert seen["dockerfile"] == "a.Dockerfile", seen
    assert seen["dir"] != str(recipe_path.parent), seen
    assert seen["text"] == RECIPE_TEXT
