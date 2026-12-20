"""The install overlay (``environment.setup``, COLLECTOR 5.4) through ``collect_source``.

A candidate whose source names a setup has its dependencies installed in a container of
the source's image before any validation run: the container is committed and the
committed digest is what the validation runs in and the record pins. One lock digest is
one install; a changed lock file installs again; a failing install on a Dockerfile
source rebuilds the recipe image and tries once more, and a second failure (or any
failure on a prebuilt image) rejects the candidate as ``env_install``. A source without
a setup calls no overlay, and its record is the record ``main`` writes.
"""

from __future__ import annotations

import hashlib
import re
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import cast

import pytest
from conftest import GitRepo
from test_collect_pipeline import IMAGE, SOURCE_ID, Clock, History, good
from test_environment import PIN

from assay.catalog.records import Decision, TaskRecord
from assay.catalog.store import FileCatalog
from assay.collect.environment import Recipe, install_overlay
from assay.collect.image_cache import ImageCache, image_key
from assay.collect.journal import RunJournal, read_events
from assay.collect.pipeline import CollectResult, collect_source
from assay.config.loader import EffectiveSourceConfig
from assay.config.schema import (
    EnvironmentConfig,
    IssueTrackerConfig,
    RateLimitConfig,
    RetryConfig,
    ReviewConfig,
    SourceConfig,
)
from assay.serde import from_json_dict, to_json_dict
from assay.testing.fake_docker import DockerCall, FakeDocker, inspect_record
from assay.testing.fake_testrunner import FakeTestRunner

SETUP = ("pip", "install", "-e", ".")
COMMITTED = "sha256:" + "0dd1" * 16
COMMITTED2 = "sha256:" + "5e7e" * 16
BUILT2 = "sha256:" + "b31d" * 16
OK = (0, "", "")
FAILURE = (1, "ERROR: pip could not reach the mirror", "")


def make_effective(
    setup: Sequence[str] | None = None,
    *,
    dockerfile: bool = False,
    freeze: Sequence[str] | None = None,
    mirror: str | None = None,
    lockfiles: Sequence[str] | None = None,
    test_paths: Sequence[str] | None = None,
) -> EffectiveSourceConfig:
    """A source like the pipeline tests': with the overlay when ``setup`` is given."""
    environment = EnvironmentConfig(
        test_cmd=("python", "-m", "pytest", "tests"),
        log_parser="pytest_json",
        setup=cast("tuple[str, ...]", ()) if setup is None else tuple(setup),
        dockerfile="env/payments-core.Dockerfile" if dockerfile else None,
        freeze=cast("tuple[str, ...]", ()) if freeze is None else tuple(freeze),
        mirror_prefix=mirror,
        lockfiles=cast("tuple[str, ...]", ()) if lockfiles is None else tuple(lockfiles),
    )
    base = SourceConfig(
        id=SOURCE_ID,
        provider="github",
        repo="acme/payments-core",
        host="github.com",
        visibility="private",
        tenant="payments",
        default_branch="main",
        data_classification="internal",
        issue_tracker=IssueTrackerConfig(type="none"),
        environment=environment,
        test_paths=cast("tuple[str, ...]", ()) if test_paths is None else tuple(test_paths),
    )
    return EffectiveSourceConfig(
        source=base,
        collector_version="0.1.0",
        flake_runs=3,
        flake_policy="instance",
        review=ReviewConfig(),
        max_pulls_per_run=50,
        retry=RetryConfig(),
        rate_limit=RateLimitConfig(),
    )


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def catalog(tmp_path: Path, clock: Clock) -> Iterator[FileCatalog]:
    with FileCatalog(tmp_path / "catalog", clock=clock) as opened:
        yield opened


@pytest.fixture
def history(git_repo: GitRepo) -> History:
    return History(git_repo)


def recipe_for(tmp_path: Path) -> Recipe:
    text = f"FROM python@{PIN}\nRUN pip install requests==2.31.0\n"
    path = tmp_path / "env" / "payments-core.Dockerfile"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return Recipe(
        path=path,
        content_ref="sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest(),
        text=text,
    )


def overlay_fake(
    start_answers: Sequence[tuple[int, str, str]],
    *,
    committed: Sequence[str] = (),
    builds: Sequence[str] = (),
    presence: Sequence[str] = (),
    on_call: Mapping[str, Callable[[DockerCall], None]] | None = None,
) -> FakeDocker:
    """A fake daemon scripted for the overlay calls a run makes, in order.

    ``start_answers`` answers the ``docker start -a`` calls (one per attempt);
    ``committed`` answers the ``docker commit`` calls with the digest each commit
    produced (the daemon's answer IS the pin), ``builds`` the post-build inspects and
    ``presence`` the checks the cache makes of a stored digest.
    """
    attempts = len(start_answers)
    return FakeDocker(
        build_results=[(0, "", "")] * len(builds),
        inspect_results=[(0, inspect_record(digest), "") for digest in (*builds, *presence)],
        create_results=[OK] * attempts,
        start_results=list(start_answers),
        commit_results=[(0, digest, "") for digest in committed],
        rm_results=[OK] * attempts,
        on_call=on_call,
    )


def run_overlay_source(
    tmp_path: Path,
    catalog: FileCatalog,
    history: History,
    runner: FakeTestRunner,
    fake: FakeDocker,
    *,
    setup: Sequence[str] | None = SETUP,
    dockerfile: bool = False,
    recipe: Recipe | None = None,
    journal: RunJournal | None = None,
    freeze: Sequence[str] | None = None,
    mirror: str | None = None,
    secrets: Sequence[str] = (),
    dockerfile_ref: str | None = None,
    lockfiles: Sequence[str] | None = None,
    test_paths: Sequence[str] | None = None,
) -> tuple[CollectResult, ImageCache]:
    workdir = tmp_path / "work"
    workdir.mkdir(exist_ok=True)
    images = ImageCache(tmp_path / "images")
    result = collect_source(
        make_effective(
            setup,
            dockerfile=dockerfile,
            freeze=freeze,
            mirror=mirror,
            lockfiles=lockfiles,
            test_paths=test_paths,
        ),
        history.source,
        catalog,
        runner,  # type: ignore[arg-type]
        image_digest=IMAGE,
        workdir=workdir,
        holder="run-1",
        journal=journal,
        secrets=secrets,
        dockerfile_ref=dockerfile_ref,
        image_cache=images,
        docker_process=fake,
        recipe=recipe,
        frozen_lock_ref=None,
    )
    return result, images


def record_of(catalog: FileCatalog, number: int) -> TaskRecord:
    found = catalog.get_record(f"github:acme/payments-core:{number}")
    assert found is not None
    return found


def decision_of(catalog: FileCatalog, number: int) -> Decision:
    found = catalog.get_decision(f"github:acme/payments-core:{number}")
    assert found is not None
    return found


def journal_of(tmp_path: Path) -> list[dict[str, object]]:
    return read_events(tmp_path / "journal" / "state" / "run-1.jsonl")


def hand_lock_digest(files: Sequence[tuple[str, bytes]]) -> str:
    """The lock digest as the locks module documents it, computed here."""
    entries = sorted((path, "sha256:" + hashlib.sha256(data).hexdigest()) for path, data in files)
    digest = hashlib.sha256()
    for path, ref in entries:
        for field in (path, ref):
            data = field.encode("utf-8")
            digest.update(len(data).to_bytes(8, "big") + data)
    return "sha256:" + digest.hexdigest()


def hand_context_digest(recipe_dir: Path) -> str:
    """The staged-context digest as the environment module documents it, computed here."""
    digest = hashlib.sha256()
    for path in sorted(item for item in recipe_dir.rglob("*") if item.is_file()):
        for field in (
            path.relative_to(recipe_dir).as_posix(),
            f"{path.stat().st_mode & 0o777:o}",
            "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest(),
        ):
            data = field.encode("utf-8")
            digest.update(len(data).to_bytes(8, "big") + data)
    return "sha256:" + digest.hexdigest()


# --- the happy path ------------------------------------------------------------------


def test_a_setup_candidate_validates_in_and_pins_the_committed_image(
    tmp_path: Path, catalog: FileCatalog, history: History
) -> None:
    history.land(1)
    fake = overlay_fake([OK], committed=[COMMITTED])
    runner = FakeTestRunner(good(1))
    journal = RunJournal(tmp_path / "journal", "run-1")

    _result, images = run_overlay_source(tmp_path, catalog, history, runner, fake, journal=journal)
    journal.close()

    assert runner.calls and all(call.image_digest == COMMITTED for call in runner.calls)
    record = record_of(catalog, 1)
    assert record.environment.image_digest == COMMITTED
    assert record.environment.setup == SETUP
    assert record.environment.lock_digest == ""
    entry = images.get(image_key(SOURCE_ID, IMAGE, ""))
    assert entry is not None
    assert entry.image == COMMITTED
    assert entry.how == "overlaid"
    assert entry.command == SETUP
    assert entry.lock_digest == ""
    kinds = [str(event["kind"]) for event in journal_of(tmp_path)]
    assert "image_overlaid" in kinds, kinds
    create = fake.calls[0]
    assert create.argv[1] == "create"
    assert IMAGE in create.argv  # the image by digest, never a tag
    assert any(arg.endswith(":/work") for arg in create.argv), create.argv


def test_two_candidates_with_one_lock_digest_run_the_overlay_once(
    tmp_path: Path, catalog: FileCatalog, history: History
) -> None:
    history.land(1)
    history.land(2)
    fake = overlay_fake([OK], committed=[COMMITTED])

    # the daemon answers an inspect for the entry's own digest and for nothing else:
    # the presence check asks about the digest the entry stores, not about any image
    def daemon(argv: Sequence[str], env: Mapping[str, str], timeout: float) -> tuple[int, str, str]:
        if argv[1] == "image":
            if argv[-1] == COMMITTED:
                return 0, inspect_record(COMMITTED), ""
            return 1, "", f"no such image: {argv[-1]}"
        return fake(argv, env, timeout)

    runner = FakeTestRunner(good(1) + good(2))
    journal = RunJournal(tmp_path / "journal", "run-1")

    _result, images = run_overlay_source(
        tmp_path,
        catalog,
        history,
        runner,
        daemon,  # type: ignore[arg-type]
        journal=journal,
    )

    assert record_of(catalog, 1).environment.image_digest == COMMITTED
    assert record_of(catalog, 2).environment.image_digest == COMMITTED
    assert [call.argv[1] for call in fake.calls].count("create") == 1, fake.calls
    assert len(list((tmp_path / "images").glob("*.json"))) == 1  # one entry, one key
    events = journal_of(tmp_path)
    kinds = [str(event["kind"]) for event in events]
    assert kinds.count("image_overlaid") == 1 and "image_reused" in kinds, kinds
    reused = next(event for event in events if event["kind"] == "image_reused")
    assert reused["source"] == SOURCE_ID, reused
    assert reused["digest"] == COMMITTED, reused


def test_a_changed_lock_file_installs_again_under_another_key(
    tmp_path: Path, catalog: FileCatalog, history: History
) -> None:
    history.land(1)
    history.land(
        2,
        {
            "tests/test_n2.py": "def test_it(): ...\n",
            "requirements.lock": "requests==2.31.0\n",
        },
    )
    fake = overlay_fake([OK, OK], committed=[COMMITTED, COMMITTED2])
    runner = FakeTestRunner(good(1) + good(2))

    _result, images = run_overlay_source(tmp_path, catalog, history, runner, fake)

    lock = hand_lock_digest([("requirements.lock", b"requests==2.31.0\n")])
    second = record_of(catalog, 2)
    assert second.environment.image_digest == COMMITTED2
    assert second.environment.lock_digest == lock
    first_entry = images.get(image_key(SOURCE_ID, IMAGE, ""))
    assert first_entry is not None and first_entry.image == COMMITTED
    second_entry = images.get(image_key(SOURCE_ID, IMAGE, lock))
    assert second_entry is not None and second_entry.image == COMMITTED2


# --- the cheap path failing ----------------------------------------------------------


def test_a_mirror_placeholder_in_the_setup_does_not_defeat_the_hit(
    tmp_path: Path, catalog: FileCatalog, history: History
) -> None:
    """The overlay's hit compares the words the install ran with: the ``{mirror}`` a
    mirror fills into the setup is stored filled, so the second candidate's words
    match the entry the first made and the overlay runs once for the two."""
    history.land(1)
    history.land(2)
    fake = overlay_fake([OK], committed=[COMMITTED], presence=[COMMITTED])
    runner = FakeTestRunner(good(1) + good(2))

    _result, _images = run_overlay_source(
        tmp_path,
        catalog,
        history,
        runner,
        fake,
        setup=("pip", "install", "--index-url", "{mirror}"),
        mirror="https://mirror.example.invalid/",
    )

    # one install for the two candidates: the second's words match the entry the
    # first stored, placeholder filled and all
    assert [call.argv[1] for call in fake.calls].count("create") == 1, fake.calls


def test_a_failing_overlay_on_a_recipe_source_rebuilds_and_tries_once_more(
    tmp_path: Path, catalog: FileCatalog, history: History
) -> None:
    history.land(1)
    recipe = recipe_for(tmp_path)
    fake = overlay_fake([FAILURE, OK], builds=[BUILT2], committed=[COMMITTED])
    runner = FakeTestRunner(good(1))
    journal = RunJournal(tmp_path / "journal", "run-1")

    _result, images = run_overlay_source(
        tmp_path,
        catalog,
        history,
        runner,
        fake,
        dockerfile=True,
        recipe=recipe,
        journal=journal,
    )
    journal.close()

    assert record_of(catalog, 1).environment.image_digest == COMMITTED
    events = journal_of(tmp_path)
    kinds = [str(event["kind"]) for event in events]
    assert "image_rebuilt" in kinds, kinds
    rebuilt = next(event for event in events if event["kind"] == "image_rebuilt")
    assert rebuilt["source"] == SOURCE_ID and rebuilt["digest"] == BUILT2, rebuilt
    # the rebuilt recipe image is stored under the recipe's key, beside the overlay's
    recipe_entry = images.get(
        image_key(SOURCE_ID, recipe.content_ref, hand_context_digest(tmp_path / "env"))
    )
    assert recipe_entry is not None and recipe_entry.image == BUILT2
    assert recipe_entry.how == "built"


def test_a_second_failure_rejects_env_install_with_the_tail_and_no_record(
    tmp_path: Path, catalog: FileCatalog, history: History
) -> None:
    history.land(1)
    recipe = recipe_for(tmp_path)
    both = (1, "stdout wrote this", "and stderr wrote that")
    fake = overlay_fake([FAILURE, both], builds=[BUILT2])
    runner = FakeTestRunner(good(1))
    journal = RunJournal(tmp_path / "journal", "run-1")

    _result, _images = run_overlay_source(
        tmp_path,
        catalog,
        history,
        runner,
        fake,
        dockerfile=True,
        recipe=recipe,
        journal=journal,
    )
    journal.close()

    decision = decision_of(catalog, 1)
    assert decision.code == "env_install"
    assert decision.stage == "validate"
    # the second failure's tail is one text of both streams, in order
    assert "stdout wrote this\nand stderr wrote that" in decision.detail, decision.detail
    assert catalog.get_record("github:acme/payments-core:1") is None
    assert runner.calls == [], "no validation ran for a rejected candidate"
    kinds = [str(event["kind"]) for event in journal_of(tmp_path)]
    assert kinds.count("image_rebuilt") == 1, kinds


def test_a_rebuild_behind_a_mirror_builds_behind_it_and_keys_on_it(
    tmp_path: Path, catalog: FileCatalog, history: History
) -> None:
    """The rebuild stands over the mirror the run has, and its entry lands under the
    key the mirror names — a build made with another mirror is another image.
    Kills ``assay.collect.environment.x__rebuilt_recipe_image__mutmut_18`` and ``_29``."""
    history.land(1)
    recipe = recipe_for(tmp_path)
    mirror = "https://mirror.example.invalid/"
    builds_seen: list[str] = []

    def watch_builds(call: DockerCall) -> None:
        argv = list(call.argv)
        if argv[1] == "build" and "--build-arg" in argv:
            builds_seen.append(str(argv[argv.index("--build-arg") + 1]))

    fake = overlay_fake(
        [FAILURE, OK], builds=[BUILT2], committed=[COMMITTED], on_call={"build": watch_builds}
    )
    runner = FakeTestRunner(good(1))

    _result, images = run_overlay_source(
        tmp_path, catalog, history, runner, fake, dockerfile=True, recipe=recipe, mirror=mirror
    )

    # the helper hands the recipe image in: the run's one build is the rebuild
    assert builds_seen == [f"ASSAY_MIRROR={mirror}"], builds_seen
    mirrored = images.get(
        image_key(
            SOURCE_ID, recipe.content_ref, hand_context_digest(tmp_path / "env"), mirror=mirror
        )
    )
    assert mirrored is not None and mirrored.image == BUILT2
    assert (
        images.get(image_key(SOURCE_ID, recipe.content_ref, hand_context_digest(tmp_path / "env")))
        is None
    )


def test_the_journal_names_the_images_with_their_fields(
    tmp_path: Path, catalog: FileCatalog, history: History
) -> None:
    """The journal's image events carry the source and the digest each names: an
    argument dropped from an event call lands nowhere else."""
    history.land(1)
    recipe = recipe_for(tmp_path)
    journal = RunJournal(tmp_path / "journal", "run-1")
    fake = overlay_fake([OK], committed=[COMMITTED], builds=[BUILT2])
    runner = FakeTestRunner(good(1))

    _result, _images = run_overlay_source(
        tmp_path, catalog, history, runner, fake, dockerfile=True, recipe=recipe, journal=journal
    )
    journal.close()

    events = journal_of(tmp_path)
    overlaid = next(event for event in events if event["kind"] == "image_overlaid")
    assert overlaid["source"] == SOURCE_ID, overlaid
    assert overlaid["digest"] == COMMITTED, overlaid
    # the entry the overlay stored holds the command it ran and the lock it was made for
    import json

    stored = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted((tmp_path / "images").glob("*.json"))
    ]
    overlay_entry = next(entry for entry in stored if entry["image"] == COMMITTED)
    assert overlay_entry["command"] == list(SETUP), overlay_entry
    assert overlay_entry["lock_digest"] == overlaid["lock"], overlay_entry
    assert overlay_entry["how"] == "overlaid", overlay_entry


def test_a_rebuild_stages_as_the_first_build_did(
    tmp_path: Path, catalog: FileCatalog, history: History
) -> None:
    """The rebuild's staging is the recipe's own directory minus the source's test
    paths, its Dockerfile the staged recipe and its tag one of assay's own naming.
    Kills ``assay.collect.environment.x__rebuilt_recipe_image__mutmut_2``, ``_6``,
    ``_8``, ``_9`` and ``_10``."""
    recipe = recipe_for(tmp_path)
    env_dir = tmp_path / "env"
    (env_dir / "keep.txt").write_text("ok\n", encoding="utf-8")
    specs = env_dir / "specs"
    specs.mkdir()
    (specs / "api.yaml").write_text("paths: {}\n", encoding="utf-8")
    tree = tmp_path / "trees" / "one"
    tree.mkdir(parents=True)
    seen: list[str] = []

    def watch_the_build(call: DockerCall) -> None:
        argv = list(call.argv)
        if argv[1] != "build":
            return
        dockerfile = argv[argv.index("--file") + 1]
        tag = argv[argv.index("--tag") + 1]
        context = argv[-1]
        assert re.fullmatch(r"assay-rebuild-[0-9a-f]{12}", str(tag)), argv
        assert Path(str(dockerfile)).is_file(), argv
        assert Path(str(dockerfile)).parent == Path(str(context)), argv
        context_path = Path(str(context))
        seen.extend(
            str(one.relative_to(context_path))
            for one in sorted(context_path.rglob("*"))
            if one.is_file()
        )

    fake = overlay_fake(
        [FAILURE, OK], builds=[BUILT2], committed=[COMMITTED], on_call={"build": watch_the_build}
    )

    digest, _lock, _frozen = install_overlay(
        make_effective(SETUP, dockerfile=True, test_paths=("specs/**",)).source,
        image_digest=IMAGE,
        dockerfile_ref=IMAGE,
        tree=tree,
        lock_tree=tree,
        cache=ImageCache(tmp_path / "images"),
        process=fake,
        recipe=recipe,
        journal=None,
        put_blob=lambda data: "sha256:" + "feed" * 8,
    )

    assert digest == COMMITTED
    assert seen == ["keep.txt", "payments-core.Dockerfile"], seen


def test_a_failed_rebuilds_tail_names_no_secret(
    tmp_path: Path, catalog: FileCatalog, history: History
) -> None:
    """A rebuild whose own build fails is the cheap path failing too: the candidate
    rejects as env_install with the tail the build printed, scrubbed of the secrets
    the source resolved — the second failure the overlay's rejection names."""
    history.land(1)
    recipe = recipe_for(tmp_path)
    secret = "tok-rebuild-9y3nBv5"
    fake = FakeDocker(
        build_results=[(1, f"posting {secret} to the index", "")],
        create_results=[OK],
        start_results=[FAILURE],
        rm_results=[OK],
    )
    runner = FakeTestRunner(good(1))

    _result, _images = run_overlay_source(
        tmp_path, catalog, history, runner, fake, dockerfile=True, recipe=recipe, secrets=(secret,)
    )

    decision = decision_of(catalog, 1)
    assert decision.code == "env_install"
    assert decision.stage == "validate"
    assert secret not in decision.detail, decision.detail
    assert "***" in decision.detail, decision.detail


def test_a_failing_overlay_on_a_prebuilt_image_rejects_at_once(
    tmp_path: Path, catalog: FileCatalog, history: History
) -> None:
    history.land(1)
    fake = overlay_fake([FAILURE])
    runner = FakeTestRunner(good(1))

    _result, _images = run_overlay_source(tmp_path, catalog, history, runner, fake)

    decision = decision_of(catalog, 1)
    assert decision.code == "env_install"
    assert decision.stage == "validate"
    assert "ERROR: pip could not reach the mirror" in decision.detail
    assert catalog.get_record("github:acme/payments-core:1") is None
    assert [call.argv[1] for call in fake.calls] == ["create", "start", "rm"], fake.calls


# --- what the catalog says of the environment ----------------------------------------


def test_the_record_s_view_names_the_setup_and_the_lock_digest_with_the_environment(
    tmp_path: Path, catalog: FileCatalog, history: History
) -> None:
    history.land(1)
    fake = overlay_fake([OK], committed=[COMMITTED])
    runner = FakeTestRunner(good(1))

    _result, _images = run_overlay_source(tmp_path, catalog, history, runner, fake)

    from assay.catalog.cli import record_view

    view = record_view(catalog, record_of(catalog, 1))
    assert view["environment"] == {
        "environment_id": f"{SOURCE_ID}@{_base_commit_of(history, 1)}",
        "image_digest": COMMITTED,
        "dockerfile_ref": None,
        "test_cmd": ["python", "-m", "pytest", "tests"],
        "log_parser": "pytest_json",
        "setup": list(SETUP),
        "lock_digest": "",
        "mirror_prefix": "",
    }


def _base_commit_of(history: History, number: int) -> str:
    base = history.landed[number].merge_base.base_commit
    assert base is not None
    return base


# --- without a setup nothing changes -------------------------------------------------


def test_a_source_without_a_setup_calls_no_overlay_and_writes_the_record_main_wrote(
    tmp_path: Path, catalog: FileCatalog, history: History
) -> None:
    history.land(1)
    fake = FakeDocker()  # any docker call at all fails this test loudly
    runner = FakeTestRunner(good(1))

    _result, _images = run_overlay_source(tmp_path, catalog, history, runner, fake, setup=None)

    assert fake.calls == [], fake.calls
    assert all(call.image_digest == IMAGE for call in runner.calls)
    record = record_of(catalog, 1)
    wire = to_json_dict(record)
    environment = cast("dict[str, object]", wire["environment"])
    # main wrote the environment without the two new keys; the serde defaults read them
    # back to the values this record carries, so the record is the one main wrote.
    stripped = {
        **wire,
        "environment": {
            name: value
            for name, value in environment.items()
            if name not in ("setup", "lock_digest")
        },
    }
    assert record == from_json_dict(TaskRecord, stripped)
    assert record.environment.setup == ()
    assert record.environment.lock_digest == ""


# --- a tree the overlay leaves closed to its owner -----------------------------------


def test_a_tree_the_overlay_leaves_closed_does_not_stop_the_next_candidate(
    tmp_path: Path, catalog: FileCatalog, history: History
) -> None:
    history.land(1)
    history.land(
        2,
        {
            "tests/test_n2.py": "def test_it(): ...\n",
            "requirements.lock": "requests==2.31.0\n",
        },
    )

    def leave_a_closed_directory(call: DockerCall) -> None:
        mounted = [arg for arg in call.argv if arg.endswith(":/work")]
        assert mounted, call.argv
        tree = Path(mounted[0][: -len(":/work")])
        closed = tree / "closed"
        closed.mkdir()
        closed.chmod(0o000)

    fake = overlay_fake(
        [OK, OK],
        committed=[COMMITTED, COMMITTED2],
        on_call={"create": leave_a_closed_directory},
    )
    runner = FakeTestRunner(good(1) + good(2))

    result, _images = run_overlay_source(tmp_path, catalog, history, runner, fake)

    assert result.records == (
        "github:acme/payments-core:1",
        "github:acme/payments-core:2",
    )
    assert [call.argv[1] for call in fake.calls].count("create") == 2, fake.calls
    assert record_of(catalog, 2).environment.image_digest == COMMITTED2


# --- the freeze (COLLECTOR 5.4, freeze and mirror) ----------------------------------


def freeze_fake(committed: str, *, frozen: str = "", fail: bool = False) -> FakeDocker:
    """A fake daemon for one install and the freeze in the committed image after it.

    The setup's commit answers the image's own ``Id`` — the pin is the commit's own
    answer — and the one inspect is the presence check a second candidate's cache hit
    makes of the stored digest.
    """
    frozen_answer = (1, "pip: cannot freeze", "") if fail else (0, frozen, "")
    return FakeDocker(
        create_results=[OK, OK],
        start_results=[OK, frozen_answer],
        commit_results=[(0, committed, "")],
        inspect_results=[(0, inspect_record(committed), "")],
        rm_results=[OK, OK],
    )


def test_a_freeze_runs_in_the_committed_image_and_its_output_is_stored(
    tmp_path: Path, catalog: FileCatalog, history: History
) -> None:
    history.land(1)
    fake = freeze_fake(COMMITTED, frozen="pkg==1.0\nother==2.0\n")
    runner = FakeTestRunner(good(1))

    _result, images = run_overlay_source(
        tmp_path, catalog, history, runner, fake, setup=SETUP, freeze=("pip", "freeze")
    )

    entry = images.get(image_key(SOURCE_ID, IMAGE, ""))
    assert entry is not None
    assert entry.frozen_lock_ref is not None
    stored = catalog.get_blob(entry.frozen_lock_ref)
    assert stored == b"pkg==1.0\nother==2.0\n"
    record = record_of(catalog, 1)
    assert record.environment.frozen_lock_ref == entry.frozen_lock_ref
    assert record.environment.mirror_prefix == ""
    # the freeze's create mounts the tree and runs in the committed digest: the calls
    # are the setup's create, start, commit, rm, then the freeze's create
    freeze_create = fake.calls[4]
    assert freeze_create.argv[1] == "create"
    assert COMMITTED in freeze_create.argv


def test_two_candidates_with_one_lock_digest_freeze_once(
    tmp_path: Path, catalog: FileCatalog, history: History
) -> None:
    history.land(1)
    history.land(2)
    fake = freeze_fake(COMMITTED, frozen="pkg==1.0\n")
    runner = FakeTestRunner(good(1) + good(2))

    _result, _images = run_overlay_source(
        tmp_path, catalog, history, runner, fake, setup=SETUP, freeze=("pip", "freeze")
    )

    assert [call.argv[1] for call in fake.calls].count("create") == 2, fake.calls
    first = record_of(catalog, 1).environment.frozen_lock_ref
    second = record_of(catalog, 2).environment.frozen_lock_ref
    assert first is not None and first == second


@pytest.mark.parametrize(
    "how",
    ["empty", "failing", "timeout", "over-cap"],
    ids=["empty", "failing", "timeout", "over-cap"],
)
def test_a_freeze_that_does_not_end_well_leaves_no_reference_and_admits(
    tmp_path: Path,
    catalog: FileCatalog,
    history: History,
    how: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    history.land(1)
    if how == "empty":
        fake = freeze_fake(COMMITTED, frozen="")
    elif how == "failing":
        fake = freeze_fake(COMMITTED, fail=True)
    elif how == "timeout":
        fake = freeze_fake(COMMITTED, frozen="partial")
        fake._start[1] = (124, "partial", "")
    else:
        fake = freeze_fake(COMMITTED, frozen="x" * (5 * 1024 * 1024 + 1))
    runner = FakeTestRunner(good(1))

    _result, images = run_overlay_source(
        tmp_path, catalog, history, runner, fake, setup=SETUP, freeze=("pip", "freeze")
    )
    said = capsys.readouterr().err

    entry = images.get(image_key(SOURCE_ID, IMAGE, ""))
    assert entry is not None and entry.frozen_lock_ref is None
    assert record_of(catalog, 1).environment.frozen_lock_ref is None
    assert "freeze" in said, said
    said_line = [line for line in said.splitlines() if "freeze" in line][0]
    assert (
        said_line
        == {
            "empty": f"assay: source {SOURCE_ID}: the freeze printed nothing;"
            " the environment is recorded without a frozen lock",
            "failing": f"assay: source {SOURCE_ID}: the freeze ended with exit 1;"
            " the environment is recorded without a frozen lock",
            "timeout": f"assay: source {SOURCE_ID}: the freeze ended with exit 124;"
            " the environment is recorded without a frozen lock",
            "over-cap": f"assay: source {SOURCE_ID}: the freeze printed more than"
            f" {5 * 1024 * 1024} bytes; the environment is recorded without a frozen lock",
        }[how]
    ), said_line


def test_a_freeze_printing_the_whole_cap_is_kept(
    tmp_path: Path, catalog: FileCatalog, history: History
) -> None:
    """The cap excludes: a freeze printing exactly FREEZE_MAX_BYTES is a frozen lock
    like any other — only more than the cap is refused."""
    history.land(1)
    fake = freeze_fake(COMMITTED, frozen="x" * (5 * 1024 * 1024))
    runner = FakeTestRunner(good(1))

    _result, images = run_overlay_source(
        tmp_path, catalog, history, runner, fake, setup=SETUP, freeze=("pip", "freeze")
    )

    entry = images.get(image_key(SOURCE_ID, IMAGE, ""))
    assert entry is not None and entry.frozen_lock_ref is not None
    assert catalog.get_blob(entry.frozen_lock_ref) == b"x" * (5 * 1024 * 1024)


def test_the_record_carries_the_mirror_prefix(
    tmp_path: Path, catalog: FileCatalog, history: History
) -> None:
    history.land(1)
    mirror = "https://mirror.example.invalid/"
    fake = freeze_fake(COMMITTED, frozen="pkg==1.0\n")
    runner = FakeTestRunner(good(1))

    _result, _images = run_overlay_source(
        tmp_path,
        catalog,
        history,
        runner,
        fake,
        setup=("pip", "install", "--index-url", "{mirror}"),
        freeze=("pip", "freeze"),
        mirror=mirror,
    )

    record = record_of(catalog, 1)
    assert record.environment.mirror_prefix == mirror
    # the {mirror} placeholder was filled as written, in the setup's words
    setup_create = fake.calls[0]
    assert "--index-url" in setup_create.argv
    assert setup_create.argv[setup_create.argv.index("--index-url") + 1] == mirror
    # and in the freeze's words (the calls are the setup's create, start, commit, rm,
    # then the freeze's create)
    freeze_create = fake.calls[4]
    assert freeze_create.argv[1] == "create"


def test_the_show_names_the_frozen_lock_and_prints_its_text(
    tmp_path: Path, catalog: FileCatalog, history: History, capsys: pytest.CaptureFixture[str]
) -> None:
    history.land(1)
    fake = freeze_fake(COMMITTED, frozen="pkg==1.0\n")
    runner = FakeTestRunner(good(1))

    run_overlay_source(
        tmp_path, catalog, history, runner, fake, setup=SETUP, freeze=("pip", "freeze")
    )

    from assay.catalog.cli import run_show
    from assay.config.loader import load_config

    config = load_config(write_show_config(tmp_path))

    assert run_show(config, "github:acme/payments-core:1") == 0
    out = capsys.readouterr().out
    assert "frozen_lock sha256:" in out, out
    assert run_show(config, "github:acme/payments-core:1", frozen_lock=True) == 0
    assert capsys.readouterr().out == "pkg==1.0\n"


def test_the_show_says_none_where_no_frozen_lock_is_kept(
    tmp_path: Path, catalog: FileCatalog, history: History, capsys: pytest.CaptureFixture[str]
) -> None:
    history.land(1)
    fake = overlay_fake([OK], committed=[COMMITTED])
    runner = FakeTestRunner(good(1))

    run_overlay_source(tmp_path, catalog, history, runner, fake, setup=SETUP)

    from assay.cli import main

    config = str(write_show_config(tmp_path))
    assert (
        main(
            ["catalog", "show", "github:acme/payments-core:1", "--config", config, "--frozen-lock"]
        )
        == 0
    )
    assert capsys.readouterr().out == "none\n"


def test_the_show_takes_no_json_beside_the_frozen_lock_text(
    tmp_path: Path, catalog: FileCatalog, history: History, capsys: pytest.CaptureFixture[str]
) -> None:
    """``--frozen-lock`` prints the lock's text; ``--json`` prints the record's view.
    The pair is refused, not one wearing the other's clothes."""
    from assay.catalog.cli import run_show
    from assay.config.loader import load_config

    config = load_config(write_show_config(tmp_path))

    assert run_show(config, "github:acme/payments-core:1", as_json=True, frozen_lock=True) == 2
    assert (
        capsys.readouterr().err
        == "assay: catalog show: --frozen-lock prints the lock's text and takes no --json\n"
    )


def test_a_frozen_lock_whose_blob_is_gone_is_a_refusal(
    tmp_path: Path, catalog: FileCatalog, history: History, capsys: pytest.CaptureFixture[str]
) -> None:
    """The reference a record carries names a blob the catalog holds; a blob that has
    gone is the same refusal a gone record is, said on stderr and answered 1."""
    history.land(1)
    fake = freeze_fake(COMMITTED, frozen="pkg==1.0\n")
    runner = FakeTestRunner(good(1))

    _result, images = run_overlay_source(
        tmp_path, catalog, history, runner, fake, setup=SETUP, freeze=("pip", "freeze")
    )

    entry = images.get(image_key(SOURCE_ID, IMAGE, ""))
    assert entry is not None and entry.frozen_lock_ref is not None
    catalog._blobs._path(entry.frozen_lock_ref.removeprefix("sha256:")).unlink()

    from assay.catalog.cli import run_show
    from assay.config.loader import load_config

    config = load_config(write_show_config(tmp_path))

    assert run_show(config, "github:acme/payments-core:1", frozen_lock=True) == 1
    assert "cannot be read" in capsys.readouterr().err


def write_show_config(tmp_path: Path) -> Path:
    import yaml

    document = {
        "schema_version": 1,
        "collector_version": "0.1.0",
        "catalog": f"file://{tmp_path / 'catalog'}",
        "review": {"required": False, "mode": "auto"},
        "sources": [],
    }
    path = tmp_path / "show.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    return path


# --- two overlays of one source must not share what they read back -------------------


class _RacingDaemon:
    """A fake daemon whose read-back waits for both commits to have landed: the
    interleaving the race needs, made deterministic instead of left to the
    scheduler. It speaks both shapes of the overlay's protocol -- the tagless
    commit that answers its own digest (the code at the head) and the tagged
    commit whose tag an inspect resolves (the code the defect lived in) -- so one
    test drives either, and whichever shape runs, neither overlay pins until both
    commits are in, and what the read-back answers is the last of them."""

    def __init__(self, both_committed: threading.Barrier) -> None:
        self.commits: list[str] = []
        self.start_answers = [(0, "", ""), (0, "", "")]
        self._both_committed = both_committed

    def __call__(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> tuple[int, str, str]:
        head = argv[1] if len(argv) > 1 else ""
        if head == "create":
            return 0, "", ""
        if head == "start":
            return self.start_answers.pop(0)
        if head == "commit":
            digest = "sha256:" + f"{len(self.commits):064x}"
            self.commits.append(digest)
            self._both_committed.wait(timeout=30)
            return 0, digest, ""
        if head == "image":
            self._both_committed.wait(timeout=30)
            return 0, inspect_record(self.commits[-1]), ""
        if head in ("rm", "rmi"):
            return 0, "", ""
        raise AssertionError(list(argv))


def test_two_overlays_of_one_source_each_read_back_their_own_commit(
    tmp_path: Path, catalog: FileCatalog, history: History
) -> None:
    history.land(1)
    history.land(2)
    daemon = _RacingDaemon(threading.Barrier(2, timeout=30))
    images = ImageCache(tmp_path / "images")
    barrier = threading.Barrier(2, timeout=30)
    results: dict[str, str] = {}
    trees = {
        "one": tmp_path / "trees" / "one",
        "two": tmp_path / "trees" / "two",
    }
    for name, lock in (("one", b"requests==1.0\n"), ("two", b"requests==2.0\n")):
        trees[name].mkdir(parents=True)
        (trees[name] / "requirements.lock").write_bytes(lock)

    def install(name: str) -> None:
        barrier.wait()
        digest, _lock, _frozen = install_overlay(
            make_effective(SETUP).source,
            image_digest=IMAGE,
            dockerfile_ref=IMAGE,
            tree=trees[name],
            lock_tree=trees[name],
            cache=images,
            process=daemon,
            recipe=None,
            journal=None,
            put_blob=lambda data: "sha256:" + "feed" * 8,
        )
        results[name] = digest

    threads = [threading.Thread(target=install, args=(name,)) for name in ("one", "two")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert not any(thread.is_alive() for thread in threads)

    first, second = results["one"], results["two"]
    assert first != second, (first, second, daemon.commits)
    lock_one = hand_lock_digest([("requirements.lock", b"requests==1.0\n")])
    lock_two = hand_lock_digest([("requirements.lock", b"requests==2.0\n")])
    entry_one = images.get(image_key(SOURCE_ID, IMAGE, lock_one))
    entry_two = images.get(image_key(SOURCE_ID, IMAGE, lock_two))
    # the two trees are two lock trees, so two keys — and neither names the other's image
    assert entry_one is not None and entry_two is not None
    assert {entry_one.image, entry_two.image} == {first, second}


def test_a_retry_s_tail_names_no_secret(
    tmp_path: Path, catalog: FileCatalog, history: History
) -> None:
    """The retry's own tail is scrubbed of the secrets the source resolved. Kills
    ``assay.collect.environment.x_install_overlay__mutmut_81``."""
    history.land(1)
    recipe = recipe_for(tmp_path)
    secret = "tok-retry-7k2mBv8"
    fake = overlay_fake(
        [(1, f"pushing {secret} to the index", ""), (1, f"pulling {secret} from the index", "")],
        builds=[BUILT2],
    )
    runner = FakeTestRunner(good(1))

    _result, _images = run_overlay_source(
        tmp_path, catalog, history, runner, fake, dockerfile=True, recipe=recipe, secrets=(secret,)
    )

    decision = decision_of(catalog, 1)
    assert decision.code == "env_install"
    assert secret not in decision.detail, decision.detail
    assert "***" in decision.detail, decision.detail


def test_a_secret_in_a_failed_overlay_s_tail_is_scrubbed_from_the_decision(
    tmp_path: Path, catalog: FileCatalog, history: History
) -> None:
    history.land(1)
    fake = FakeDocker(
        create_results=[OK],
        start_results=[(1, "would send ghp_overlay-tail-secret to the registry", "")],
        rm_results=[OK],
    )
    runner = FakeTestRunner(good(1))

    _result, _images = run_overlay_source(
        tmp_path,
        catalog,
        history,
        runner,
        fake,
        setup=SETUP,
        secrets=("ghp_overlay-tail-secret",),
    )

    decision = decision_of(catalog, 1)
    assert decision.code == "env_install"
    assert "ghp_overlay-tail-secret" not in decision.detail
    assert "***" in decision.detail


def test_the_overlay_keys_on_the_mirror(tmp_path: Path) -> None:
    """The overlaid image's key names the mirror the install stood under: the same
    tree and lock behind another prefix is another install, and the images the two
    runs pin differ."""
    tree = tmp_path / "trees" / "one"
    tree.mkdir(parents=True)
    (tree / "requirements.lock").write_bytes(b"requests==2.31.0\n")
    images = ImageCache(tmp_path / "images")
    fake = overlay_fake([OK, OK], committed=[COMMITTED, COMMITTED2])

    first, _lock, _frozen = install_overlay(
        make_effective(SETUP, mirror="https://one.example.invalid/").source,
        image_digest=IMAGE,
        dockerfile_ref=IMAGE,
        tree=tree,
        lock_tree=tree,
        cache=images,
        process=fake,
        recipe=None,
        journal=None,
        put_blob=lambda data: "sha256:" + "feed" * 8,
    )
    second, _lock, _frozen = install_overlay(
        make_effective(SETUP, mirror="https://two.example.invalid/").source,
        image_digest=IMAGE,
        dockerfile_ref=IMAGE,
        tree=tree,
        lock_tree=tree,
        cache=images,
        process=fake,
        recipe=None,
        journal=None,
        put_blob=lambda data: "sha256:" + "feed" * 8,
    )

    assert [call.argv[1] for call in fake.calls].count("create") == 2, fake.calls
    assert (first, second) == (COMMITTED, COMMITTED2)


def test_the_entry_of_a_dockerfile_source_keys_on_the_recipe_ref(
    tmp_path: Path, catalog: FileCatalog, history: History
) -> None:
    history.land(1)
    recipe = recipe_for(tmp_path)
    fake = overlay_fake([OK], committed=[COMMITTED])
    runner = FakeTestRunner(good(1))

    _result, images = run_overlay_source(
        tmp_path,
        catalog,
        history,
        runner,
        fake,
        dockerfile=True,
        recipe=recipe,
        dockerfile_ref=recipe.content_ref,
    )

    lock = ""  # the pulled tree holds no lock file
    entry = images.get(image_key(SOURCE_ID, recipe.content_ref, lock))
    assert entry is not None and entry.image == COMMITTED
    assert images.get(image_key(SOURCE_ID, IMAGE, lock)) is None


def test_a_lockfiles_glob_moves_the_lock_digest(
    tmp_path: Path, catalog: FileCatalog, history: History
) -> None:
    fake = overlay_fake([OK, OK], committed=[COMMITTED, COMMITTED2])
    runner = FakeTestRunner(good(1) + good(9))

    history.land(1)
    history.land(9, {"tests/test_n9.py": "def test_it(): ...\n", "vendor/conan.lock": "pkgs\n"})
    _result, images = run_overlay_source(
        tmp_path,
        catalog,
        history,
        runner,
        fake,
        setup=SETUP,
        lockfiles=["vendor/*.lock"],
    )

    plain = images.get(image_key(SOURCE_ID, IMAGE, ""))
    extra = images.get(
        image_key(SOURCE_ID, IMAGE, hand_lock_digest([("vendor/conan.lock", b"pkgs\n")]))
    )
    assert plain is not None and plain.image == COMMITTED
    assert extra is not None and extra.image == COMMITTED2


def test_a_hit_whose_stored_command_differs_is_not_reused(
    tmp_path: Path, catalog: FileCatalog, history: History
) -> None:
    history.land(1)
    fake = overlay_fake([OK, OK], committed=[COMMITTED, COMMITTED2], presence=[COMMITTED])
    runner = FakeTestRunner(good(1) + good(2))

    _result, images = run_overlay_source(
        tmp_path, catalog, history, runner, fake, setup=("pip", "install", "-e", ".")
    )
    first = images.get(image_key(SOURCE_ID, IMAGE, ""))
    assert first is not None and first.command == ("pip", "install", "-e", ".")

    # pull 2 lands afterwards, holds the same lock set, and the source's setup changed
    # between the two installs: the entry is not what the new command is good for, so
    # the overlay runs again and the entry is rewritten
    history.land(2)
    _result, images = run_overlay_source(
        tmp_path, catalog, history, runner, fake, setup=("pip", "install", ".[fast]")
    )

    assert [call.argv[1] for call in fake.calls].count("create") == 2, fake.calls
    entry = images.get(image_key(SOURCE_ID, IMAGE, ""))
    assert entry is not None and entry.command == ("pip", "install", ".[fast]")


def test_the_rejection_carries_the_tail_as_its_message() -> None:
    """``OverlayRejected`` is an exception: its message is the tail the decision's
    detail reads, not a second copy. Kills
    ``assay.collect.environment.xǁOverlayRejectedǁ__init____mutmut_1``."""
    from assay.collect.environment import OverlayRejected

    rejected = OverlayRejected("the tail of the install")
    assert str(rejected) == "the tail of the install"
    assert rejected.detail == "the tail of the install"


def test_a_frozen_lock_without_a_trailing_newline_prints_one(
    tmp_path: Path, catalog: FileCatalog, history: History, capsys: pytest.CaptureFixture[str]
) -> None:
    """A lock text that ends without a newline prints with exactly one added — one,
    not none and not two."""
    history.land(1)
    fake = freeze_fake(COMMITTED, frozen="pkg==1.0")
    runner = FakeTestRunner(good(1))

    run_overlay_source(
        tmp_path, catalog, history, runner, fake, setup=SETUP, freeze=("pip", "freeze")
    )

    from assay.catalog.cli import run_show
    from assay.config.loader import load_config

    config = load_config(write_show_config(tmp_path))

    assert run_show(config, "github:acme/payments-core:1", frozen_lock=True) == 0
    assert capsys.readouterr().out == "pkg==1.0\n"


def test_a_frozen_lock_holding_an_invalid_byte_prints_the_replacement(
    tmp_path: Path,
    catalog: FileCatalog,
    history: History,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A blob that is not UTF-8 prints U+FFFD for the bytes that cannot decode, and
    raises nothing."""
    history.land(1)
    fake = freeze_fake(COMMITTED, frozen="pkg==1.0\n")
    runner = FakeTestRunner(good(1))

    real_put = catalog.put_blob
    monkeypatch.setattr(
        catalog,
        "put_blob",
        lambda data: real_put(data.replace(b"pkg==1.0\n", b"\xff")),
    )
    run_overlay_source(
        tmp_path, catalog, history, runner, fake, setup=SETUP, freeze=("pip", "freeze")
    )

    from assay.catalog.cli import run_show
    from assay.config.loader import load_config

    config = load_config(write_show_config(tmp_path))

    assert run_show(config, "github:acme/payments-core:1", frozen_lock=True) == 0
    assert capsys.readouterr().out == "\ufffd\n"


def test_the_show_help_names_the_frozen_lock(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``catalog show --help`` carries the flag and its help line as written. Kills
    the mutants that drop, wrap or re-case the help."""
    from assay.cli import main

    with pytest.raises(SystemExit) as stopped:
        main(["catalog", "show", "--help"])

    assert stopped.value.code == 0
    out = capsys.readouterr().out
    assert "--frozen-lock" in out, out
    assert "print the record's frozen lockfile text instead of the metadata" in " ".join(
        out.split()
    ), out


def test_a_hit_with_a_freeze_and_no_reference_freezes_then(tmp_path: Path) -> None:
    """A hit whose entry holds no frozen reference yet runs the freeze in the cached
    image — the cached digest, the tree, the mirror-filled words, an env with no
    credential in it — and rewrites the entry with the reference under the key it
    was found at, every field as it was beside the new one. Kills the reuse-path
    freeze call's mutants (``x_install_overlay__mutmut_42`` to ``_56``) and the
    re-put's (``_57`` to ``_67``)."""
    mirror = "https://mirror.example.invalid/"
    lock = hand_lock_digest([("requirements.lock", b"requests==2.31.0\n")])
    key = image_key(SOURCE_ID, IMAGE, lock, mirror=mirror)
    images = ImageCache(tmp_path / "images")
    images.put(key, image=COMMITTED, how="overlaid", command=SETUP, lock_digest=lock)
    tree = tmp_path / "trees" / "one"
    tree.mkdir(parents=True)
    (tree / "requirements.lock").write_bytes(b"requests==2.31.0\n")
    seen: dict[str, object] = {}
    blobs: list[bytes] = []

    def _keep(recorded: list[bytes], data: bytes, ref: str) -> str:
        recorded.append(data)
        return ref

    fake = overlay_fake(
        [(0, "pkg==9.9\n", "")],
        committed=[],
        presence=[COMMITTED],
        on_call={
            "create": lambda call: seen.update(
                argv=[str(one) for one in call.argv], env=dict(call.env)
            ),
        },
    )

    digest, _lock, frozen = install_overlay(
        make_effective(
            SETUP,
            freeze=("pip", "freeze", "--index-url", "{mirror}"),
            mirror=mirror,
        ).source,
        image_digest=IMAGE,
        dockerfile_ref=IMAGE,
        tree=tree,
        lock_tree=tree,
        cache=images,
        process=fake,
        secrets=("%freeze-secret%",),
        recipe=None,
        journal=None,
        put_blob=lambda data: _keep(blobs, data, "sha256:" + "feed" * 8),
    )

    assert (digest, frozen) == (COMMITTED, "sha256:" + "feed" * 8)
    argv = seen["argv"]
    assert isinstance(argv, list)
    assert COMMITTED in argv, argv  # the freeze runs in the cached image
    assert f"{tree}:/work" in argv, argv  # over the hit's own tree
    assert "https://mirror.example.invalid/" in argv, argv  # the words, mirror filled
    env = seen["env"]
    assert isinstance(env, dict)
    assert "%freeze-secret%" not in env.values(), env  # no credential in the container
    assert blobs == [b"pkg==9.9\n"], blobs  # put_blob called with the lock text
    kept = images.get(key)
    assert kept is not None
    assert (kept.image, kept.how) == (COMMITTED, "overlaid")
    assert kept.command == SETUP and kept.lock_digest == lock
    assert kept.frozen_lock_ref == "sha256:" + "feed" * 8


def test_a_miss_with_a_freeze_stores_the_lock_digest_it_made(
    tmp_path: Path, catalog: FileCatalog, history: History
) -> None:
    """A miss installs, and the entry it stores carries the lock digest the overlay
    was made for beside the frozen lock's reference. Kills
    ``assay.collect.environment.x_install_overlay__mutmut_157``."""
    history.land(
        1,
        {
            "requirements.lock": "requests==2.31.0\n",
            "src/mod1.py": "N = 1\n",
            "tests/test_1.py": "def test_it(): ...\n",
        },
    )
    fake = freeze_fake(COMMITTED, frozen="pkg==4.4\n")
    runner = FakeTestRunner(good(1))
    journal = RunJournal(tmp_path / "journal", "run-1")

    _result, images = run_overlay_source(
        tmp_path,
        catalog,
        history,
        runner,
        fake,
        setup=SETUP,
        freeze=("pip", "freeze"),
        journal=journal,
    )
    journal.close()
    print("RESULT RECORDS:", _result.records if _result else None)
    from assay.catalog.store import FileCatalog as _FC

    with _FC(tmp_path / "catalog") as _c:
        for _tid in ("github:acme/payments-core:1", "github:acme/payments-core:2"):
            _d = _c.get_decision(_tid)
            print("DEC:", _tid, None if _d is None else (_d.code, _d.stage, _d.detail[:120]))
    lock = hand_lock_digest([("requirements.lock", b"requests==2.31.0\n")])
    print("FILES:", [p.name for p in (tmp_path / "images").glob("*")])
    print("MYLOCK:", lock)
    entry = images.get(image_key(SOURCE_ID, IMAGE, lock))
    print("ENTRY:", entry)
    assert entry is not None
    assert entry.lock_digest == lock, entry
    assert entry.frozen_lock_ref is not None
    record = record_of(catalog, 1)
    assert record.environment.frozen_lock_ref == entry.frozen_lock_ref
