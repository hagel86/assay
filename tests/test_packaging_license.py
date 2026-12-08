"""The built distributions carry the license: expression, wheel text, sdist file.

``license = "Apache-2.0"`` and ``license-files = ["LICENSE"]`` in ``pyproject.toml`` mean
nothing until a build turns them into what a user downloads: the wheel's metadata carries
``License-Expression: Apache-2.0`` and the license text under ``.dist-info/licenses/``, and
the sdist carries ``LICENSE`` at its top level with the same expression in its ``PKG-INFO``.
The build goes to a temporary directory, and must leave the repository tree untouched.
"""

from __future__ import annotations

import shutil
import subprocess
import tarfile
import zipfile
from collections.abc import Iterator
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_EXPRESSION = "License-Expression: Apache-2.0"


def _uv() -> str:
    """The uv executable, whose presence the suite's own runner (`uv run pytest`) guarantees."""
    found = shutil.which("uv")
    if found is None:
        pytest.fail("uv is not on PATH; the suite is run with `uv run pytest`")
    return found


def _repository_status() -> str:
    """What the repository tree looks like to git, for the no-writes check."""
    done = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=_REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout


@pytest.fixture(scope="module")
def dist(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """Both archives, built into a temporary directory that never touches the tree."""
    out = tmp_path_factory.mktemp("dist")
    before = _repository_status()
    done = subprocess.run(
        [_uv(), "build", "--out-dir", str(out)],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, f"uv build failed:\n{done.stdout}\n{done.stderr}"
    yield out
    assert _repository_status() == before, "the build wrote into the repository tree"
    assert not (_REPO_ROOT / "dist").exists(), "the build wrote a dist/ into the repository"


def test_wheel_metadata_and_licenses_dir_carry_the_license(dist: Path) -> None:
    (wheel_path,) = dist.glob("*.whl")
    with zipfile.ZipFile(wheel_path) as wheel:
        names = wheel.namelist()
        metadata_name = next(
            name for name in names if name.endswith(".dist-info/METADATA")
        )
        metadata = wheel.read(metadata_name).decode()
        assert _EXPRESSION in metadata
        license_name = metadata_name[: -len("METADATA")] + "licenses/LICENSE"
        assert license_name in names, f"{license_name} is missing from the wheel"
        licenses = wheel.read(license_name).decode()
    assert "Apache License" in licenses
    assert "Copyright 2026 Sheldon Hagel" in licenses


def test_sdist_top_level_license_and_pkg_info_carry_the_license(dist: Path) -> None:
    (sdist_path,) = dist.glob("*.tar.gz")
    with tarfile.open(sdist_path) as tar:
        names = tar.getnames()
        top = next(name for name in names if name.endswith("/PKG-INFO")).split("/")[0]
        assert f"{top}/LICENSE" in names, f"{top}/LICENSE is missing from the sdist"
        pkg_info = tar.extractfile(f"{top}/PKG-INFO")
        assert pkg_info is not None
        assert _EXPRESSION in pkg_info.read().decode()
        license_text = tar.extractfile(f"{top}/LICENSE")
        assert license_text is not None
        assert "Sheldon Hagel" in license_text.read().decode()
