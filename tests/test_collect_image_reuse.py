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
from assay.catalog.store import FileCatalog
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

    def the_context_stands(call: Any) -> None:
        """The build's context is a directory that exists while docker reads it."""
        assert Path(str(call.argv[-1])).is_dir(), call.argv

    fake = FakeDocker(inspect_id=BUILT, on_call={"build": the_context_stands})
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


# --- a freeze with no setup: once per image, at the recipe image --------------------


def freeze_entry(source: dict[str, Any]) -> dict[str, Any]:
    entry = dict(source)
    environment = dict(entry["environment"])
    environment["freeze"] = ["pip", "freeze"]
    entry["environment"] = environment
    return entry


def test_the_once_per_image_freeze_mounts_an_assay_named_empty_tree_and_keeps_the_entry(
    tmp_path: Path,
) -> None:
    """The freeze of a source with no setup runs over an empty mount of assay's own —
    its name says whose it is — and rewriting the cache entry with the reference keeps
    the entry as it was. Kills ``assay.collect.run.x__frozen_at_build__mutmut_12``,
    ``_13``, ``_14`` (the mount's name) and ``_41``, ``_42`` (the fields the rewrite
    must not lose)."""
    from datetime import timedelta
    from types import SimpleNamespace

    from assay.collect.image_cache import ImageCache, ImageEntry
    from assay.collect.run import _frozen_at_build

    source = SimpleNamespace(
        id="a",
        environment=SimpleNamespace(
            freeze=("pip", "freeze", "--index-url", "{mirror}"),
            setup=(),
            mirror_prefix="https://mirror.example.invalid/",
            setup_timeout=timedelta(minutes=10),
        ),
        secret_values=(),
    )
    entry = SimpleNamespace(source=source, secret_values=())
    images = ImageCache(tmp_path / "images")
    key = "k"
    cached = ImageEntry(
        image=BUILT,
        created_at="now",
        how="built",
        command=("kept",),
        lock_digest="ld",
    )
    images.put(key, image=cached.image, how=cached.how, command=cached.command, lock_digest="ld")
    fake = FakeDocker(
        create_results=[(0, "", "")],
        start_results=[(0, "pkg==1.0\n", "")],
        rm_results=[(0, "", "")],
    )

    with FileCatalog(tmp_path / "catalog") as catalog:
        frozen = _frozen_at_build(entry, catalog, images, key, cached, fake)  # type: ignore[arg-type]
        assert frozen is not None
        assert catalog.get_blob(frozen) == b"pkg==1.0\n"

    create = fake.calls[0]
    assert "https://mirror.example.invalid/" in [str(one) for one in create.argv], create.argv
    mount = str(create.argv[create.argv.index("-v") + 1])
    assert mount.endswith(":/work"), mount
    assert Path(mount.split(":")[0]).name.startswith("assay-freeze-"), mount
    kept = images.get(key)
    assert kept is not None
    assert kept.command == ("kept",)
    assert kept.lock_digest == "ld"
    assert kept.frozen_lock_ref == frozen


def test_a_freeze_with_no_setup_runs_once_per_image_and_the_record_carries_the_reference(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    git_repo: Any,
) -> None:
    from test_collect_cli import fake_providers as _fp
    from test_collect_cli import write_config as _wc
    from test_collect_pipeline import History, good

    import assay.collect.registry as _registry
    from assay.testing.fake_testrunner import FakeTestRunner

    history = History(git_repo)
    history.land(1)
    entry = freeze_entry(recipe_entry("a", "acme/payments-core", tmp_path))
    config = _wc(tmp_path, [entry])
    _fp(monkeypatch, {"a": history.source})
    # one build+inspect, one freeze (create, start with the lock text), one rm
    fake = FakeDocker(
        create_results=[(0, "", "")],
        start_results=[(0, "pkg==9.9\n", "")],
        inspect_results=[(0, inspect_record(BUILT), "")],
        rm_results=[(0, "", "")],
    )
    monkeypatch.setattr(_registry, "_BUILD_PROCESS", lambda: fake)
    runner = FakeTestRunner(good(1))
    monkeypatch.setattr(_registry, "_RUNNER", lambda: runner)

    code = main(["collect", "--config", str(config)])
    first_err = capsys.readouterr().err

    assert code == 0, first_err
    record = _record_of(tmp_path, "github:acme/payments-core:1")
    assert record is not None
    assert record.environment.frozen_lock_ref is not None
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.get_blob(record.environment.frozen_lock_ref) == b"pkg==9.9\n"
    assert [call.argv[1] for call in fake.calls] == [
        "build",
        "image",
        "create",
        "start",
        "rm",
    ], fake.calls

    # the second run reuses the image and its entry holds the reference: no freeze runs
    second = FakeDocker(inspect_results=[(0, inspect_record(BUILT), "")])
    monkeypatch.setattr(_registry, "_BUILD_PROCESS", lambda: second)
    code = main(["collect", "--config", str(config)])
    capsys.readouterr()
    assert code == 0
    assert [call.argv[1] for call in second.calls] == ["image"], second.calls


def test_a_freeze_that_prints_nothing_is_said_on_stderr_and_the_record_carries_no_reference(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    git_repo: Any,
) -> None:
    from test_collect_cli import fake_providers as _fp
    from test_collect_cli import write_config as _wc
    from test_collect_pipeline import History, good

    import assay.collect.registry as _registry
    from assay.testing.fake_testrunner import FakeTestRunner

    history = History(git_repo)
    history.land(1)
    entry = freeze_entry(recipe_entry("a", "acme/payments-core", tmp_path))
    config = _wc(tmp_path, [entry])
    _fp(monkeypatch, {"a": history.source})
    fake = FakeDocker(
        create_results=[(0, "", "")],
        start_results=[(0, "", "")],
        inspect_results=[(0, inspect_record(BUILT), "")],
        rm_results=[(0, "", "")],
    )
    monkeypatch.setattr(_registry, "_BUILD_PROCESS", lambda: fake)
    runner = FakeTestRunner(good(1))
    monkeypatch.setattr(_registry, "_RUNNER", lambda: runner)

    code = main(["collect", "--config", str(config)])
    said = capsys.readouterr().err

    assert code == 0
    assert "freeze" in said, said
    record = _record_of(tmp_path, "github:acme/payments-core:1")
    assert record is not None
    assert record.environment.frozen_lock_ref is None


def _record_of(tmp_path: Path, task_id: str) -> Any:
    from assay.catalog.store import FileCatalog

    with FileCatalog(tmp_path / "catalog") as catalog:
        return catalog.get_record(task_id)


def test_an_unmirrored_build_is_given_no_build_arg_and_keys_without_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A source that names no mirror builds without the build argument and stores its
    entry under the mirrorless key, which a second run reads as its own. Kills the
    survivor that answered the no-mirror build with a placeholder mirror."""
    entry = recipe_entry("a", "acme/a", tmp_path)
    args_seen: list[str] = []

    def watch_the_build(call: Any) -> None:
        argv = list(call.argv)
        if argv[1] == "build":
            args_seen.extend(str(one) for one in argv if str(one).startswith("ASSAY_MIRROR"))

    fake = FakeDocker(inspect_id=BUILT, on_call={"build": watch_the_build})
    _out, _err = collect(tmp_path, monkeypatch, capsys, [entry], fake)

    assert args_seen == [], args_seen
    second = FakeDocker(inspect_id=BUILT)
    _out2, reused_err = collect(tmp_path, monkeypatch, capsys, [entry], second)
    assert [call.argv[1] for call in second.calls] == ["image"], second.calls
    assert reused_err.startswith("assay: source a: image sha256:")


def test_a_source_with_a_mirror_builds_behind_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A configured mirror reaches the build as ``ASSAY_MIRROR`` — the one build
    argument a build is ever given. Kills ``assay.collect.run.x__recipe_image__mutmut_56``."""
    entry = recipe_entry("a", "acme/a", tmp_path)
    entry["environment"]["mirror_prefix"] = "https://mirror.example.invalid/"
    mirror_seen: list[str] = []

    def the_mirror_rides(call: Any) -> None:
        argv = list(call.argv)
        if "--build-arg" in argv:
            mirror_seen.append(str(argv[argv.index("--build-arg") + 1]))

    fake = FakeDocker(inspect_id=BUILT, on_call={"build": the_mirror_rides})
    _out, _err = collect(tmp_path, monkeypatch, capsys, [entry], fake)

    assert mirror_seen == ["ASSAY_MIRROR=https://mirror.example.invalid/"], mirror_seen


def test_a_failed_builds_tail_names_no_secret(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A build that fails has its tail scrubbed of the secrets the source resolved.
    Kills ``assay.collect.run.x__recipe_image__mutmut_58``."""
    from test_collect_cli import write_config as _wc

    token_var = "ASSAY_REUSE_TAIL_TOKEN"
    token = "tok-reuse-tail-9y3nBv5"
    entry = recipe_entry("a", "acme/a", tmp_path)
    entry["auth"] = {"method": "token", "token_env": token_var}
    monkeypatch.setenv(token_var, token)
    config = _wc(tmp_path, [entry])
    from test_collect_cli import fake_providers as _fp

    _fp(monkeypatch, {"a": gated_source()})
    fake = FakeDocker(build_results=[(1, f"posting {token} to the index", "")])
    monkeypatch.setattr(registry, "_BUILD_PROCESS", lambda: fake)

    from assay.cli import main as _main

    code = _main(["collect", "--config", str(config)])
    said = capsys.readouterr().err

    assert code == 2, said
    assert token not in said, said
    assert "***" in said, said


def test_the_same_source_behind_another_mirror_builds_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A build made with another mirror is another image: the same source run
    without its mirror builds again — the first run's entry, stored under the
    mirrorless key only because the mirror was dropped, would hand the unmirrored
    run an image built behind the mirror. Kills
    ``assay.collect.run.x__recipe_image__mutmut_16``."""
    entry = recipe_entry("a", "acme/payments-core", tmp_path)
    entry["environment"]["mirror_prefix"] = "https://mirror.example.invalid/"
    mirrored_config = write_config(tmp_path, [entry])
    fake_providers(monkeypatch, {"a": gated_source()})
    builds: list[list[str]] = []

    def watch_the_builds(call: Any) -> None:
        if list(call.argv)[1] == "build":
            builds.append([str(one) for one in call.argv])

    fake = FakeDocker(
        build_results=[(0, "", ""), (0, "", "")],
        inspect_results=[
            (0, inspect_record(BUILT), ""),
            (0, inspect_record(BUILT), ""),
        ],
        on_call={"build": watch_the_builds},
    )
    monkeypatch.setattr(registry, "_BUILD_PROCESS", lambda: fake)

    assert main(["collect", "--config", str(mirrored_config)]) == 0
    assert any("ASSAY_MIRROR=https://mirror.example.invalid/" in one for one in builds[0])

    plain = recipe_entry("a", "acme/payments-core", tmp_path)
    plain_config = write_config(tmp_path, [plain])
    assert main(["collect", "--config", str(plain_config)]) == 0

    assert len(builds) == 2, fake.calls
    assert all("ASSAY_MIRROR" not in one for one in builds[1])


def test_a_source_without_a_freeze_keeps_no_frozen_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    git_repo: Any,
) -> None:
    """Two sources in one run — the first naming a freeze and collecting its own
    pull, the second naming none and collecting another — admit records whose
    frozen locks differ: the first carries the reference, the second keeps none.
    Kills ``assay.collect.run.x__run_sources__mutmut_14``: the per-entry reset
    that would leave the first source's reference on the second's record."""
    from test_collect_cli import fake_providers as _fp
    from test_collect_cli import write_config as _wc
    from test_collect_pipeline import History
    from test_collect_pipeline import good as _good

    import assay.collect.registry as _registry
    from assay.testing.fake_testrunner import FakeTestRunner

    history = History(git_repo)
    history.land(
        1,
        {"src/main.py": "a = 1\n", "tests/test_f.py": "def test_f(): ...\n"},
    )
    history.land(
        2,
        {"src/other.py": "b = 2\n", "tests/test_p.py": "def test_p(): ...\n"},
    )
    frozen_entry = recipe_entry("frozen", "acme/frozen", tmp_path)
    frozen_entry["paths"] = {"include": ["src/main.py", "tests/test_f.py"]}
    frozen_entry["environment"]["freeze"] = ["pip", "freeze"]
    plain_entry = recipe_entry("plain", "acme/plain", tmp_path)
    plain_entry["paths"] = {"include": ["src/other.py", "tests/test_p.py"]}
    config = _wc(tmp_path, [frozen_entry, plain_entry])
    _fp(monkeypatch, {"frozen": history.source, "plain": history.source})
    fake = FakeDocker(
        build_results=[(0, "", ""), (0, "", "")],
        inspect_results=[(0, inspect_record(BUILT), "")] * 6,
        create_results=[(0, "", "")],
        start_results=[(0, "pkg==7.7\n", "")],
        rm_results=[(0, "", "")],
    )
    monkeypatch.setattr(_registry, "_BUILD_PROCESS", lambda: fake)
    monkeypatch.setattr(_registry, "_RUNNER", lambda: FakeTestRunner(_good(1) * 4))

    code = main(["collect", "--config", str(config)])
    capsys.readouterr()
    assert code == 0
    frozen_record = _record_of(tmp_path, "github:acme/frozen:1")
    assert frozen_record is not None
    assert frozen_record.environment.frozen_lock_ref is not None
    plain_record = _record_of(tmp_path, "github:acme/plain:2")
    assert plain_record is not None
    assert plain_record.environment.frozen_lock_ref is None


def test_a_reuse_whose_entry_has_no_reference_freezes_in_the_reused_image(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    git_repo: Any,
) -> None:
    """A reuse whose entry was stored before the source named a freeze runs the
    freeze then, in the reused image, over the entry's own key — the catalog, the
    cache, the key and the process the call names are the ones it reads. Kills
    ``assay.collect.run.x__recipe_image__mutmut_33``, ``_35``, ``_36``, ``_37`` and
    ``_39``."""
    from test_collect_cli import fake_providers as _fp
    from test_collect_cli import write_config as _wc
    from test_collect_pipeline import History
    from test_collect_pipeline import good as _good

    import assay.collect.registry as _registry
    from assay.testing.fake_testrunner import FakeTestRunner

    history = History(git_repo)
    history.land(1)
    entry = recipe_entry("a", "acme/payments-core", tmp_path)
    config = _wc(tmp_path, [entry])
    _fp(monkeypatch, {"a": history.source})
    first = FakeDocker(
        build_results=[(0, "", "")],
        inspect_results=[(0, inspect_record(BUILT), "")],
    )
    monkeypatch.setattr(_registry, "_BUILD_PROCESS", lambda: first)
    monkeypatch.setattr(_registry, "_RUNNER", lambda: FakeTestRunner(_good(1)))

    code = main(["collect", "--config", str(config)])
    _ = capsys.readouterr()
    assert code == 0

    # the second run names a freeze and has a new pull: the recipe and its context
    # are unchanged, so the image is reused — and the entry holds no reference yet,
    # so the reuse runs the freeze in the reused image
    history.land(2, {"src/main2.py": "b = 2\n", "tests/test_2.py": "def test_2(): ...\n"})
    entry["environment"]["freeze"] = ["pip", "freeze"]
    config = _wc(tmp_path, [entry])
    second = FakeDocker(
        inspect_results=[(0, inspect_record(BUILT), "")],
        create_results=[(0, "", "")],
        start_results=[(0, "pkg==5.5\n", "")],
        rm_results=[(0, "", "")],
    )
    monkeypatch.setattr(_registry, "_BUILD_PROCESS", lambda: second)
    code = main(["collect", "--config", str(config)])
    capsys.readouterr()
    assert code == 0

    record = _record_of(tmp_path, "github:acme/payments-core:2")
    assert record is not None
    assert record.environment.frozen_lock_ref is not None
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.get_blob(record.environment.frozen_lock_ref) == b"pkg==5.5\n"
    assert [call.argv[1] for call in second.calls] == ["image", "create", "start", "rm"], (
        second.calls
    )
    freeze_create = second.calls[1]
    assert BUILT in [str(one) for one in freeze_create.argv], freeze_create.argv
    # the rewrite lands under the entry's own key: one file, holding the reference
    entry_files = list((tmp_path / "catalog" / "images").glob("*.json"))
    assert len(entry_files) == 1 and entry_files[0].name != "None.json", entry_files
    import json

    stored = json.loads(entry_files[0].read_text(encoding="utf-8"))
    assert stored["frozen_lock_ref"] == record.environment.frozen_lock_ref, stored


def test_a_prebuilt_source_keeps_no_frozen_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    git_repo: Any,
) -> None:
    """A prebuilt image has no recipe, so nothing reassigns the run's frozen
    reference on its path: its record keeps no frozen lock — ``None``, not the
    empty string a per-entry reset would leave. Kills
    ``assay.collect.run.x__run_sources__mutmut_14``'s reset."""
    from test_collect_cli import fake_providers as _fp
    from test_collect_cli import write_config as _wc
    from test_collect_pipeline import History
    from test_collect_pipeline import good as _good

    import assay.collect.registry as _registry
    from assay.testing.fake_testrunner import FakeTestRunner

    history = History(git_repo)
    history.land(1, {"src/a.py": "a = 1\n", "tests/test_p.py": "def test_p(): ...\n"})
    premade_entry = source_entry("premade", "acme/payments-core")
    premade_entry["paths"] = {"include": ["src/**", "tests/test_p*"]}
    config = _wc(tmp_path, [premade_entry])
    _fp(monkeypatch, {"premade": history.source})
    fake = FakeDocker(inspect_id=BUILT)
    monkeypatch.setattr(_registry, "_BUILD_PROCESS", lambda: fake)
    monkeypatch.setattr(_registry, "_RUNNER", lambda: FakeTestRunner(_good(1)))

    code = main(["collect", "--config", str(config)])
    _ = capsys.readouterr()

    assert code == 0
    premade_record = _record_of(tmp_path, "github:acme/payments-core:1")
    assert premade_record is not None
    assert premade_record.environment.frozen_lock_ref is None


def test_a_no_mirror_source_freeze_runs_its_words_as_written(tmp_path: Path) -> None:
    """A source that names no mirror runs its freeze words as written — the helper
    fills ``{mirror}`` only where a mirror stands, so the literal stays in the
    argv the create step receives. Kills
    ``assay.collect.run.x__frozen_at_build__mutmut_4``, ``_5``, ``_6`` and ``_9``."""
    from datetime import timedelta
    from types import SimpleNamespace

    from assay.collect.image_cache import ImageCache, ImageEntry
    from assay.collect.run import _frozen_at_build

    source = SimpleNamespace(
        id="a",
        environment=SimpleNamespace(
            freeze=("pip", "freeze", "--index-url", "{mirror}"),
            setup=(),
            mirror_prefix="",
            setup_timeout=timedelta(minutes=10),
        ),
        secret_values=(),
    )
    entry = SimpleNamespace(source=source, secret_values=())
    images = ImageCache(tmp_path / "images")
    key = "k"
    cached = ImageEntry(
        image=BUILT, created_at="now", how="built", command=("kept",), lock_digest="ld"
    )
    images.put(key, image=cached.image, how=cached.how, command=cached.command, lock_digest="ld")
    fake = FakeDocker(
        create_results=[(0, "", "")],
        start_results=[(0, "pkg==1.0\n", "")],
        rm_results=[(0, "", "")],
    )

    with FileCatalog(tmp_path / "catalog") as catalog:
        frozen = _frozen_at_build(entry, catalog, images, key, cached, fake)  # type: ignore[arg-type]
        assert frozen is not None

    create = fake.calls[0]
    argv = [str(one) for one in create.argv]
    assert "https://" not in " ".join(argv), argv
    assert "--index-url" in argv and "{mirror}" in argv, argv
