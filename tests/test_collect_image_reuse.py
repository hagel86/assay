"""Reuse of a recipe's built image before rebuilding it (COLLECTOR 5.4), through
``assay collect``.

The docker CLI is a ``FakeDocker`` on the registry's build seam; the providers are
faked as ``tests/test_collect_cli.py`` fakes them. The first run builds and stores;
the second runs no ``docker build`` while the recipe, the staged context and the
image stand; a changed recipe, a changed context file and a pruned image each build
again. A dry run builds nothing, and a build failure stays that source's error.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
from test_collect_cli import (
    dockerfile_entry,
    fake_providers,
    gated_source,
    source_entry,
    write_config,
)
from test_collect_journal import events_of
from test_environment import PIN

import assay.collect.registry as registry
from assay.cli import main
from assay.testing.fake_docker import FakeDocker, inspect_record

BUILT = "sha256:" + "b31d" * 16
REBUILT = "sha256:" + "4d22" * 16
CLEAN_RECIPE = f"FROM python@{PIN}\nRUN pip install requests==2.31.0\n"


def collect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    sources: list[dict[str, Any]],
    fake: FakeDocker,
) -> tuple[str, str]:
    config = write_config(tmp_path, sources)
    fake_providers(monkeypatch, {entry["id"]: gated_source() for entry in sources})
    monkeypatch.setattr(registry, "_BUILD_PROCESS", lambda: fake)
    code = main(["collect", "--config", str(config)])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    return captured.out, captured.err


def recipe_entry(source_id: str, repo: str, tmp_path: Path) -> dict[str, Any]:
    return dockerfile_entry(source_id, repo, tmp_path, CLEAN_RECIPE)


def test_the_first_run_builds_and_the_second_reuses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    entry = recipe_entry("a", "acme/a", tmp_path)
    fake = FakeDocker(inspect_id=BUILT)
    _out, err = collect(tmp_path, monkeypatch, capsys, [entry], fake)
    assert [call.argv[1] for call in fake.calls] == ["build", "image"]
    assert err.startswith("assay: source a: image sha256:")
    assert err.rstrip().endswith(" built"), err

    second = FakeDocker(inspect_id=BUILT)
    _out, reused_err = collect(tmp_path, monkeypatch, capsys, [entry], second)

    # The second run inspects the stored digest once and builds nothing.
    assert [call.argv[1] for call in second.calls] == ["image"], second.calls
    assert second.calls[0].argv == ("docker", "image", "inspect", BUILT)
    assert reused_err.startswith("assay: source a: image sha256:")
    assert reused_err.rstrip().endswith(" reused"), reused_err
    events = [
        event
        for path in sorted((tmp_path / "catalog" / "state").glob("*.jsonl"))
        for event in events_of(path)
    ]
    kinds = [str(event["kind"]) for event in events]
    assert "image_built" in kinds and "image_reused" in kinds, kinds
    built = next(event for event in events if event["kind"] == "image_built")
    assert built["source"] == "a" and built["digest"] == BUILT, built
    reused = next(event for event in events if event["kind"] == "image_reused")
    assert reused["source"] == "a" and reused["digest"] == BUILT, reused


def test_a_changed_recipe_builds_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    entry = recipe_entry("a", "acme/a", tmp_path)
    collect(tmp_path, monkeypatch, capsys, [entry], FakeDocker(inspect_id=BUILT))

    recipe = tmp_path / "env" / "a.Dockerfile"
    recipe.write_text(f"FROM python@{PIN}\nRUN pip install requests==2.32.0\n", encoding="utf-8")

    second = FakeDocker(inspect_id=REBUILT)
    collect(tmp_path, monkeypatch, capsys, [entry], second)

    assert [call.argv[1] for call in second.calls] == ["build", "image"], second.calls


def test_a_changed_context_file_builds_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    entry = recipe_entry("a", "acme/a", tmp_path)
    collect(tmp_path, monkeypatch, capsys, [entry], FakeDocker(inspect_id=BUILT))

    (tmp_path / "env" / "constraints.txt").write_text("requests==2.31.0\n", encoding="utf-8")

    second = FakeDocker(inspect_id=REBUILT)
    collect(tmp_path, monkeypatch, capsys, [entry], second)

    assert [call.argv[1] for call in second.calls] == ["build", "image"], second.calls


def test_a_test_file_added_to_the_context_does_not_build_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The staged context is what the key covers: a test path is staged out, so a test
    # file added beside the recipe is no change to the context.
    entry = recipe_entry("a", "acme/a", tmp_path)
    collect(tmp_path, monkeypatch, capsys, [entry], FakeDocker(inspect_id=BUILT))

    (tmp_path / "env" / "tests").mkdir()
    (tmp_path / "env" / "tests" / "test_x.py").write_text("def test_x(): ...\n", encoding="utf-8")

    second = FakeDocker(inspect_id=BUILT)
    collect(tmp_path, monkeypatch, capsys, [entry], second)

    assert [call.argv[1] for call in second.calls] == ["image"], second.calls


def test_a_pruned_image_builds_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    entry = recipe_entry("a", "acme/a", tmp_path)
    collect(tmp_path, monkeypatch, capsys, [entry], FakeDocker(inspect_id=BUILT))

    # The stored digest no longer names an image the daemon holds: one inspect says so.
    second = FakeDocker(
        inspect_results=[(1, "", "No such image: assay-a"), (0, inspect_record(REBUILT), "")]
    )
    _out, err = collect(tmp_path, monkeypatch, capsys, [entry], second)

    assert [call.argv[1] for call in second.calls] == ["image", "build", "image"], second.calls
    assert err.rstrip().endswith(" built"), err


def test_a_dry_run_builds_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    entry = recipe_entry("a", "acme/a", tmp_path)
    fake = FakeDocker(inspect_id=BUILT)
    config = write_config(tmp_path, [entry])
    fake_providers(monkeypatch, {"a": gated_source()})
    monkeypatch.setattr(registry, "_BUILD_PROCESS", lambda: fake)

    assert main(["collect", "--config", str(config), "--dry-run"]) == 0

    assert fake.calls == [], fake.calls
    assert not (tmp_path / "catalog").exists()


def test_the_built_entry_is_stored_under_the_catalog(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from assay.collect.image_cache import ImageCache, image_cache_dir

    entry = recipe_entry("a", "acme/a", tmp_path)
    collect(tmp_path, monkeypatch, capsys, [entry], FakeDocker(inspect_id=BUILT))

    images = image_cache_dir(tmp_path / "catalog")
    cache = ImageCache(images)
    entries = [cache.get(path.stem) for path in images.glob("*.json")]
    found = [one for one in entries if one is not None]

    assert len(found) == 1
    assert found[0].image == BUILT
    assert found[0].how == "built"


def test_a_build_failure_stays_that_source_s_error_and_the_other_source_still_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    entry = recipe_entry("a", "acme/a", tmp_path)
    fake = FakeDocker(build_results=[(1, "the build died", "")])
    config = write_config(tmp_path, [entry, source_entry("b", "acme/b")])
    fake_providers(monkeypatch, {"a": gated_source(), "b": gated_source()})
    monkeypatch.setattr(registry, "_BUILD_PROCESS", lambda: fake)

    code = main(["collect", "--config", str(config)])
    captured = capsys.readouterr()

    assert code == 2, captured.out + captured.err
    assert "assay: source a: docker build assay-a failed (exit 1)" in captured.err
    assert "the build died" in captured.err
    assert "b: done, 0 new record(s)" in captured.out
    assert not list((tmp_path / "catalog" / "images").glob("*.json")), "no entry for a failed build"


def test_a_build_that_runs_out_of_time_is_that_source_s_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    entry = recipe_entry("a", "acme/a", tmp_path)
    fake = FakeDocker(build_results=[subprocess.TimeoutExpired("docker build", 1800.0)])
    config = write_config(tmp_path, [entry])
    fake_providers(monkeypatch, {"a": gated_source()})
    monkeypatch.setattr(registry, "_BUILD_PROCESS", lambda: fake)

    code = main(["collect", "--config", str(config)])
    captured = capsys.readouterr()

    assert code == 2, captured.out + captured.err
    assert "docker build assay-a went over its time box" in captured.err


def test_no_secret_reaches_the_stored_entry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("ASSAY_TOKEN_A", "ghp_cache-never-sees-it")
    entry = recipe_entry("a", "acme/a", tmp_path)
    entry["auth"] = {"method": "token", "token_env": "ASSAY_TOKEN_A"}
    collect(tmp_path, monkeypatch, capsys, [entry], FakeDocker(inspect_id=BUILT))

    for path in (tmp_path / "catalog" / "images").glob("*.json"):
        assert "ghp_cache-never-sees-it" not in path.read_text(encoding="utf-8")
