"""Caches a source keeps between its test containers: ``environment.cache_volumes``."""

from __future__ import annotations

import re
import subprocess
import uuid
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml
from conftest import GitRepo
from test_collect_cli import source_entry
from test_collect_pipeline import (
    SOURCE_ID,
    Clock,
    History,
    make_effective,
    run_once,
    three_kinds,
    three_kinds_script,
)
from test_docker import IMAGE as A_DIGEST
from test_docker import TIMEOUT, TREE, FakeProcess
from test_docker_integration import docker_ready, pinned_reference

from assay.catalog.store import FileCatalog
from assay.collect.gate import with_caches as mounting_caches
from assay.collect.pipeline import LEASE_TTL, CollectResult
from assay.config.errors import ConfigError
from assay.config.loader import EffectiveSourceConfig, load_config
from assay.docker import DockerLimits, DockerTestRunner, cache_volume
from assay.testing.fake_testrunner import FakeTestRunner

A_NAME = re.compile(r"assay-cache-[0-9a-f]{12}-[0-9a-f]{12}")  # a volume docker accepts


def loaded(tmp_path: Path, cache_volumes: object) -> Any:
    """The one source's ``cache_volumes`` as the loader reads them from ``cache_volumes``;
    the loader's refusals when it refuses them."""
    path = tmp_path / "collector.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "collector_version": "0.1.0",
                "catalog": f"file://{tmp_path / 'catalog'}",
                "sources": [
                    source_entry("a", "acme/widget", environment={"cache_volumes": cache_volumes})
                ],
            }
        ),
        encoding="utf-8",
    )
    try:
        return load_config(path).sources[0].environment.cache_volumes
    except ConfigError as error:
        return error.problems


def test_a_source_may_name_the_paths_its_containers_keep_between_runs(tmp_path: Path) -> None:
    # A language's build or package cache, where the source's image keeps it: each path is
    # mounted as a volume of the source's own in every container the runner starts. A
    # directory at the root is a place like any other, and a space is no control character.
    paths = ["/go/pkg/mod", "/root/.cache/go-build", "/cache", "/home/builder/my cache"]
    assert loaded(tmp_path, paths) == tuple(paths)


def test_a_source_that_names_no_path_keeps_none(tmp_path: Path) -> None:
    assert loaded(tmp_path, None) == ()
    assert loaded(tmp_path, []) == ()


# The ids are spelled out: three of the values hold a control character.
@pytest.mark.parametrize(
    "value",
    [
        "go/pkg/mod",
        "",
        "/work",
        "/work/cache",
        "/work/",
        "//work/cache",
        "/",
        "//go/pkg/mod",
        "/go/pkg//mod",
        "/go/pkg/mod/",
        "/go/../mod",
        "/tmp/../go/pkg/mod",
        "/go/pkg:mod",
        "/tmp/\x00go",
        "/tmp/go\nmod",
        "/tmp/go\x7fmod",
    ],
    ids=[
        "relative",
        "empty",
        "the-tree",
        "in-the-tree",
        "in-the-tree-with-a-slash",
        "the-tree-behind-a-doubled-slash",
        "the-root",
        "a-doubled-leading-slash",
        "a-doubled-slash",
        "a-trailing-slash",
        "climbing",
        "climbing-into-the-tree",
        "a-colon",
        "with-a-nul",
        "with-a-newline",
        "with-a-delete",
    ],
)
def test_a_path_that_is_no_place_to_keep_a_cache_is_refused(tmp_path: Path, value: str) -> None:
    # The tree is mounted at /work: a volume there would hide a candidate's files. The root
    # would hide the image's. A relative path, one that climbs, one with a colon (which
    # separates a volume from its path when it is mounted) or a control character names no
    # directory a container can keep.
    assert loaded(tmp_path, [value]) == (
        "sources[0].environment.cache_volumes: expected a list of absolute paths in the "
        "container, outside /work and not / itself, with no '..', no ':' and no control "
        "character",
    )


def test_a_path_listed_twice_is_refused(tmp_path: Path) -> None:
    assert loaded(tmp_path, ["/go/pkg/mod", "/go/pkg/mod"]) == (
        "sources[0].environment.cache_volumes: /go/pkg/mod is listed twice",
    )


@pytest.mark.parametrize("value", ["go/pkg/mod", ["/go/pkg/mod", 1], [None]])
def test_no_list_of_paths_is_refused(tmp_path: Path, value: object) -> None:
    # Not a list, or a list with something in it that is no path: refused as one line, and
    # nothing of it is read as a path.
    assert loaded(tmp_path, value) == (
        "sources[0].environment.cache_volumes: expected a list of absolute paths in the "
        "container, outside /work and not / itself, with no '..', no ':' and no control "
        "character",
    )


# --- the source's runner -----------------------------------------------------------------------


class MountingRunner(FakeTestRunner):
    """A runner that can mount volumes, as the Docker one can: it notes what it is asked to
    mount, and answers its script either way."""

    def __init__(self, script: Sequence[tuple[int, str] | Exception]) -> None:
        super().__init__(script)
        self.mounted: list[dict[str, str]] = []

    def mounting(self, volumes: Mapping[str, str]) -> MountingRunner:
        self.mounted.append(dict(volumes))
        return self


def with_caches(*paths: str, source_id: str = SOURCE_ID) -> EffectiveSourceConfig:
    """A source naming the paths ``paths`` as the ones its containers keep between runs."""
    effective = make_effective(id=source_id)
    environment = replace(effective.source.environment, cache_volumes=paths)
    return replace(effective, source=replace(effective.source, environment=environment))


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


def mounted(
    tmp_path: Path, catalog: FileCatalog, history: History, effective: EffectiveSourceConfig
) -> MountingRunner:
    """One run over ``effective``'s source whose runner notes what it is asked to mount."""
    three_kinds(history)
    runner = MountingRunner(three_kinds_script())
    result: CollectResult = run_once(history, catalog, runner, tmp_path, effective=effective)
    assert result.stopped == "done", result
    return runner


def test_the_source_s_caches_are_mounted_on_the_runner_that_runs_its_tests(
    tmp_path: Path, catalog: FileCatalog, history: History
) -> None:
    # A source names two paths: the runner that validates its candidates is asked once to
    # mount a volume at each, and it is that runner, with them, that makes every run.
    runner = mounted(
        tmp_path,
        catalog,
        history,
        with_caches("/go/pkg/mod", "/root/.cache/go-build"),
    )

    assert len(runner.mounted) == 1
    assert sorted(runner.mounted[0]) == ["/go/pkg/mod", "/root/.cache/go-build"]
    for _path, name in runner.mounted[0].items():
        assert A_NAME.fullmatch(name), name
    assert len(set(runner.mounted[0].values())) == 2  # a volume of its own for each path
    assert runner.calls, "no test was run"


def test_a_source_that_names_no_path_mounts_nothing(
    tmp_path: Path, catalog: FileCatalog, history: History
) -> None:
    runner = mounted(tmp_path, catalog, history, with_caches())

    assert runner.mounted == []
    assert runner.calls


def test_two_sources_keep_nothing_of_each_other_s_caches(
    tmp_path: Path, clock: Clock, history: History
) -> None:
    # The same path under two sources: two volumes. What the containers of one source keep
    # is not what the other's find.
    three_kinds(history)
    names = []
    for source_id in ("payments-core", "billing"):
        runner = MountingRunner(three_kinds_script())
        with FileCatalog(tmp_path / f"catalog-{source_id}", clock=clock) as catalog:
            result = run_once(
                history,
                catalog,
                runner,
                tmp_path,
                effective=with_caches("/go/pkg/mod", source_id=source_id),
            )
        assert result.stopped == "done", result
        names.append(runner.mounted[0]["/go/pkg/mod"])
    assert names[0] != names[1]


def test_a_source_that_names_caches_needs_a_runner_that_can_mount_them(
    tmp_path: Path, clock: Clock, catalog: FileCatalog, history: History
) -> None:
    # A setting nothing could honour is refused as one, before the lease is taken and before
    # anything is cloned: the catalog is as a run never reached it.
    three_kinds(history)
    runner = FakeTestRunner([])

    with pytest.raises(ConfigError) as raised:
        run_once(history, catalog, runner, tmp_path, effective=with_caches("/go/pkg/mod"))

    assert raised.value.problems == (
        "sources[payments-core].environment.cache_volumes: the test runner cannot mount a volume",
    )
    assert runner.calls == []
    assert not (tmp_path / "work" / "cache").exists()
    with FileCatalog(tmp_path / "catalog", clock=clock) as other:
        assert other.acquire_lease("later", ttl=LEASE_TTL).name == "ACQUIRED"


# --- the docker runner's calls ------------------------------------------------------------------


def mounts_of(call: Any) -> list[str]:
    """What one ``docker run`` mounts, in the order it asks for it."""
    return [call.argv[at + 1] for at, word in enumerate(call.argv) if word == "-v"]


def test_each_cached_path_is_mounted_from_its_volume_in_every_container() -> None:
    # Every container the runner starts finds the source's caches where the image keeps
    # them: what one container left there, the next one reads.
    fake = FakeProcess([(0, "", ""), (0, "", "")])
    runner = DockerTestRunner(process=fake).mounting(
        {"/root/.cache/go-build": "assay-cache-aaa-ccc"}
    )
    runner = runner.mounting({"/go/pkg/mod": "assay-cache-aaa-bbb"})  # named out of order, later

    runner.run(A_DIGEST, TREE, ("go", "test", "./..."), TIMEOUT)
    runner.run(A_DIGEST, TREE, ("go", "test", "./..."), TIMEOUT)

    for call in fake.calls:
        assert mounts_of(call) == [
            "assay-cache-aaa-bbb:/go/pkg/mod",
            "assay-cache-aaa-ccc:/root/.cache/go-build",
            f"{TREE}:/work",
        ]


def test_the_runner_that_mounts_is_another_and_the_one_it_came_from_mounts_nothing() -> None:
    # One runner may be given to every source: what one source keeps is not mounted for
    # the next.
    fake = FakeProcess([(0, "", ""), (0, "", "")])
    given = DockerTestRunner(process=fake)

    given.mounting({"/go/pkg/mod": "assay-cache-aaa-bbb"}).run(A_DIGEST, TREE, ("true",), TIMEOUT)
    given.run(A_DIGEST, TREE, ("true",), TIMEOUT)

    assert mounts_of(fake.calls[0]) == ["assay-cache-aaa-bbb:/go/pkg/mod", f"{TREE}:/work"]
    assert mounts_of(fake.calls[1]) == [f"{TREE}:/work"]


def test_the_runner_that_mounts_runs_as_the_one_it_came_from() -> None:
    # Hardening, limits, the user and the process runner are the given runner's: a source's
    # caches change what is mounted, and nothing else about the container.
    fake = FakeProcess([(0, "", "")])
    given = DockerTestRunner(process=fake, harden=True, limits=DockerLimits(pids=64), user="root")

    given.mounting({"/go/pkg/mod": "assay-cache-aaa-bbb"}).run(A_DIGEST, TREE, ("true",), TIMEOUT)

    argv = fake.calls[0].argv
    assert argv[argv.index("--user") + 1] == "root", argv
    assert argv[argv.index("--pids-limit") + 1] == "64", argv
    assert "--cap-drop" in argv, argv
    assert "assay-cache-aaa-bbb:/go/pkg/mod" in argv, argv


def test_a_volume_is_named_for_its_source_and_its_path_and_keeps_its_name() -> None:
    # The same name from one run to the next is what makes a cache a cache; another
    # source's, or another path's, is another volume. The name is one the daemon takes
    # whatever the id and the path are made of.
    name = cache_volume("payments-core", "/go/pkg/mod")
    assert A_NAME.fullmatch(name), name
    assert cache_volume("payments-core", "/go/pkg/mod") == name
    assert cache_volume("billing", "/go/pkg/mod") != name
    assert cache_volume("payments-core", "/go/pkg/other") != name
    for odd in ("../elsewhere", "a/b", "with space", "\u01c1", "a" * 300):
        assert A_NAME.fullmatch(cache_volume(odd, odd)), odd


def test_a_source_s_caches_reach_its_containers_as_volumes_of_its_own() -> None:
    # From the config to the container: the paths a source names, each mounted from the
    # volume named for that source and that path.
    fake = FakeProcess([(0, "", "")])
    source = with_caches("/go/pkg/mod", "/root/.cache/go-build").source
    runner = mounting_caches(DockerTestRunner(process=fake), source)

    runner.run(A_DIGEST, TREE, source.environment.test_cmd, TIMEOUT)

    assert mounts_of(fake.calls[0]) == [
        f"{cache_volume(SOURCE_ID, '/go/pkg/mod')}:/go/pkg/mod",
        f"{cache_volume(SOURCE_ID, '/root/.cache/go-build')}:/root/.cache/go-build",
        f"{TREE}:/work",
    ]


# --- real containers ----------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.skipif(not docker_ready(), reason="docker is not available")
def test_what_a_container_leaves_at_a_cached_path_the_next_one_finds(tmp_path: Path) -> None:
    # Real containers of one image. A file written to a cached path in one is there in the
    # next; it is in no container where no cache is mounted, and in none of another
    # source's. The volumes are this test's own, by ids no source has, and go at the end.
    reference = pinned_reference()
    stamp = uuid.uuid4().hex[:8]
    mine = cache_volume(f"cache-volume-test-{stamp}-a", "/cache-x")
    theirs = cache_volume(f"cache-volume-test-{stamp}-b", "/cache-x")
    mounted = DockerTestRunner().mounting({"/cache-x": mine})
    try:
        code, log = mounted.run(
            reference, tmp_path, ["sh", "-c", "echo kept-by-one > /cache-x/note"], TIMEOUT
        )
        assert code == 0, log

        code, log = mounted.run(reference, tmp_path, ["cat", "/cache-x/note"], TIMEOUT)

        assert (code, log.strip()) == (0, "kept-by-one"), (code, log)
        others = [DockerTestRunner().mounting({"/cache-x": theirs}), DockerTestRunner()]
        for other in others:
            code, log = other.run(reference, tmp_path, ["cat", "/cache-x/note"], TIMEOUT)
            assert code != 0 and "kept-by-one" not in log, log
    finally:
        for volume in (mine, theirs):
            subprocess.run(
                ["docker", "volume", "rm", "--force", volume], capture_output=True, check=False
            )
