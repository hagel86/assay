"""The resources a source's environment is given: ``environment.resources``. The CPU and the
memory are checked as the config loads and kept as written; one conversion turns them into the
limits of a test runner; and the runner the source's validations go through is given them. A
source that names none runs its containers as it always did, with no limit of either."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from conftest import GitRepo
from test_collect_pipeline import (
    Clock,
    History,
    make_effective,
    run_once,
    three_kinds,
    three_kinds_script,
)
from test_config import document, problems_of
from test_docker import IMAGE as A_DIGEST
from test_docker import TIMEOUT, TREE, FakeProcess

from assay.catalog.store import FileCatalog
from assay.collect.pipeline import LEASE_TTL, CollectResult
from assay.collect.resources import limits_of, with_limits
from assay.config import ConfigError, parse_config
from assay.config.loader import EffectiveSourceConfig
from assay.config.schema import Resources
from assay.docker import DockerLimits, DockerTestRunner
from assay.testing.fake_testrunner import FakeTestRunner

_CPU = 'sources[0].environment.resources.cpu: expected a positive number, written as "4" or "0.5"'
_MEMORY = (
    'sources[0].environment.resources.memory: expected a size, written as "512Mi", "16Gi" or "2Ti"'
)


# --- what the loader reads -----------------------------------------------------------------------


def _read(resources: object) -> Resources:
    """The one source's ``resources`` as the loader reads them; its refusals when it refuses."""
    data = document()
    data["sources"][0]["environment"]["resources"] = resources
    return parse_config(data).sources[0].environment.resources


def test_cpu_and_memory_are_read_as_written() -> None:
    assert _read({"cpu": "4", "memory": "16Gi"}) == Resources(cpu="4", memory="16Gi")
    assert _read({"cpu": "0.5", "memory": "512Mi"}) == Resources(cpu="0.5", memory="512Mi")


def test_one_of_the_two_is_read_alone_and_none_makes_neither() -> None:
    assert _read({"cpu": "2"}) == Resources(cpu="2", memory=None)
    assert _read({"memory": "4Gi"}) == Resources(cpu=None, memory="4Gi")
    assert _read(None) == Resources()


@pytest.mark.parametrize("cpu", ["four", "0", "-1", "4.", ".5", "1e3", " 4", "4 ", ""])
def test_a_cpu_that_is_not_a_positive_number_is_refused(cpu: str) -> None:
    # Whole or decimal, and over nothing: the refusal is one fixed line.
    with pytest.raises(ConfigError) as raised:
        _read({"cpu": cpu})

    assert problems_of(raised) == [_CPU]


def test_a_cpu_that_is_not_text_is_refused() -> None:
    # A number the YAML parser read: the setting is written as text, "4", as the spec says.
    with pytest.raises(ConfigError) as raised:
        _read({"cpu": 4})

    assert problems_of(raised) == ["sources[0].environment.resources.cpu: expected a string"]


@pytest.mark.parametrize("memory", ["16", "16 G", "16g", "16gi", "0Mi", "1.5Gi", "4GiB", ""])
def test_a_memory_that_is_not_a_size_is_refused(memory: str) -> None:
    # A whole number of Mi, Gi or Ti: no bare number, no other unit, and no other case.
    with pytest.raises(ConfigError) as raised:
        _read({"memory": memory})

    assert problems_of(raised) == [_MEMORY]


def test_a_memory_that_is_not_text_is_refused() -> None:
    with pytest.raises(ConfigError) as raised:
        _read({"memory": 16})

    assert problems_of(raised) == ["sources[0].environment.resources.memory: expected a string"]


def test_a_number_of_more_digits_than_any_machine_names_is_refused() -> None:
    # Six digits of processors and of their fraction; twelve of a memory in MiB, a zettabyte and
    # more. Beyond is no size a machine has, and read on it is no number: a float holds an
    # infinity of it and a whole number of it is an error of Python's own, not the loader's line.
    assert _read({"cpu": "999999.999999", "memory": "999999999999Mi"}) == Resources(
        cpu="999999.999999", memory="999999999999Mi"
    )
    for cpu, memory in (
        ("1000000", "1000000000000Mi"),
        ("0.0000001", "1000000000000Gi"),
        ("9" * 400, "1" * 5000 + "Mi"),
    ):
        with pytest.raises(ConfigError) as raised:
            _read({"cpu": cpu, "memory": memory})

        assert problems_of(raised) == [_CPU, _MEMORY], (cpu, memory)


def test_the_smallest_memory_is_one_mebibyte_and_it_is_taken() -> None:
    # One of a unit is a size over nothing; nothing of a unit is refused.
    assert _read({"memory": "1Mi"}) == Resources(cpu=None, memory="1Mi")
    assert limits_of(Resources(memory="1Mi")) == DockerLimits(cpus=None, memory_mb=1)
    assert _read({"cpu": "0.001"}) == Resources(cpu="0.001", memory=None)
    assert limits_of(Resources(cpu="0.001")) == DockerLimits(cpus=0.001, memory_mb=None)


def test_each_of_the_two_is_said_where_both_are_wrong() -> None:
    with pytest.raises(ConfigError) as raised:
        _read({"cpu": "four", "memory": "16"})

    assert problems_of(raised) == [_CPU, _MEMORY]


# --- the limits they make ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("resources", "limits"),
    [
        (Resources(), None),
        (Resources(cpu="4", memory="16Gi"), DockerLimits(cpus=4.0, memory_mb=16384)),
        (Resources(cpu="0.5", memory="512Mi"), DockerLimits(cpus=0.5, memory_mb=512)),
        (Resources(memory="2Ti"), DockerLimits(cpus=None, memory_mb=2 * 1024 * 1024)),
        (Resources(cpu="2"), DockerLimits(cpus=2.0, memory_mb=None)),
    ],
    ids=["none", "4 and 16Gi", "0.5 and 512Mi", "2Ti alone", "2 alone"],
)
def test_resources_become_a_runner_s_limits(
    resources: Resources, limits: DockerLimits | None
) -> None:
    # None where a source names neither: its containers run with no limit, as they always did.
    assert limits_of(resources) == limits


# --- the runner the source's tests go through -----------------------------------------------------


class _Limiting(FakeTestRunner):
    """A runner that can be given limits, as the Docker one can: asked for them, it notes them
    and answers with a runner of its own, of the same script, which keeps its own runs. It
    makes none itself from then on, as a test can tell the one from the other."""

    def __init__(self, script: Sequence[tuple[int, str] | Exception]) -> None:
        super().__init__(script)
        self.limited_to: list[DockerLimits] = []
        self.under: FakeTestRunner | None = None

    def limited(self, limits: DockerLimits) -> FakeTestRunner:
        self.limited_to.append(limits)
        self.under = FakeTestRunner(self.script)
        return self.under


def _with(resources: Resources) -> EffectiveSourceConfig:
    """A source whose environment is given ``resources``."""
    effective = make_effective()
    environment = replace(effective.source.environment, resources=resources)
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


def _limited(
    tmp_path: Path, catalog: FileCatalog, history: History, effective: EffectiveSourceConfig
) -> _Limiting:
    """One run over ``effective``'s source whose runner notes what it is asked to take."""
    three_kinds(history)
    runner = _Limiting(three_kinds_script())
    result: CollectResult = run_once(history, catalog, runner, tmp_path, effective=effective)
    assert result.stopped == "done", result
    return runner


def test_the_source_s_resources_are_given_to_the_runner_that_runs_its_tests(
    tmp_path: Path, catalog: FileCatalog, history: History
) -> None:
    # A source names four processors and 16 GiB: the runner that validates its candidates is
    # asked once for those limits, and it is the runner it answered with, under them, that
    # makes every run; the one asked makes none.
    runner = _limited(tmp_path, catalog, history, _with(Resources("4", "16Gi")))

    assert runner.limited_to == [DockerLimits(cpus=4.0, memory_mb=16384)]
    assert runner.under is not None and runner.under.calls
    assert runner.calls == []


def test_a_source_that_names_no_resources_gives_its_runner_none(
    tmp_path: Path, catalog: FileCatalog, history: History
) -> None:
    runner = _limited(tmp_path, catalog, history, _with(Resources()))

    # Asked for none, it is the runner itself that makes every run.
    assert runner.limited_to == []
    assert runner.under is None and runner.calls


def test_a_source_that_names_resources_needs_a_runner_that_can_be_given_limits(
    tmp_path: Path, clock: Clock, catalog: FileCatalog, history: History
) -> None:
    # A setting nothing could honour is refused as one, before the lease is taken and before
    # anything is cloned: the catalog is as a run never reached it.
    three_kinds(history)
    runner = FakeTestRunner([])

    with pytest.raises(ConfigError) as raised:
        run_once(history, catalog, runner, tmp_path, effective=_with(Resources(memory="4Gi")))

    assert raised.value.problems == (
        "sources[payments-core].environment.resources: the test runner cannot be given limits",
    )
    assert runner.calls == []
    assert not (tmp_path / "work" / "cache").exists()
    with FileCatalog(tmp_path / "catalog", clock=clock) as other:
        assert other.acquire_lease("later", ttl=LEASE_TTL).name == "ACQUIRED"


def test_a_runner_given_limits_for_a_source_is_another_and_the_one_it_came_from_takes_none() -> (
    None
):
    # One runner may be given to every source: what one source's environment is limited to
    # bounds the next source's containers not at all.
    source = _with(Resources("4", "16Gi")).source
    first = _Limiting([])

    given = with_limits(first, source)
    bare = with_limits(_Limiting([]), _with(Resources()).source)

    assert first.limited_to == [DockerLimits(cpus=4.0, memory_mb=16384)]
    assert given is not first
    assert given is first.under
    assert bare.limited_to == []


# --- the docker runner's calls -------------------------------------------------------------------


def _limits_of(call: Any) -> list[str]:
    """What one ``docker run`` asks of the processor and the memory, flag and value."""
    said = []
    for flag in ("--cpus", "--memory", "--memory-swap"):
        if flag in call.argv:
            said += [flag, call.argv[call.argv.index(flag) + 1]]
    return said


def test_every_container_the_limited_runner_starts_carries_the_limits() -> None:
    # As the eval's sandbox has them: the memory is the limit and the swap the same, so
    # nothing is swapped out past it.
    fake = FakeProcess([(0, "", ""), (0, "", "")])
    runner = DockerTestRunner(process=fake).limited(DockerLimits(cpus=4.0, memory_mb=16384))

    runner.run(A_DIGEST, TREE, ("python", "-m", "pytest"), TIMEOUT)
    runner.run(A_DIGEST, TREE, ("python", "-m", "pytest"), TIMEOUT)

    for call in fake.calls:
        assert _limits_of(call) == [
            "--cpus",
            "4.0",
            "--memory",
            "16384m",
            "--memory-swap",
            "16384m",
        ]
        assert "--network" in call.argv and call.argv[call.argv.index("--network") + 1] == "none"


def test_the_runner_that_takes_limits_is_another_and_the_one_it_came_from_takes_none() -> None:
    fake = FakeProcess([(0, "", ""), (0, "", "")])
    given = DockerTestRunner(process=fake)

    given.limited(DockerLimits(cpus=2.0)).run(A_DIGEST, TREE, ("true",), TIMEOUT)
    given.run(A_DIGEST, TREE, ("true",), TIMEOUT)

    assert _limits_of(fake.calls[0]) == ["--cpus", "2.0"]
    assert _limits_of(fake.calls[1]) == []


@pytest.mark.parametrize(
    "limits", [DockerLimits(cpus=2.0), DockerLimits(memory_mb=4096)], ids=["cpus", "memory"]
)
def test_one_limit_alone_is_carried_and_the_other_is_not_written(limits: DockerLimits) -> None:
    fake = FakeProcess([(0, "", "")])

    DockerTestRunner(process=fake).limited(limits).run(A_DIGEST, TREE, ("true",), TIMEOUT)

    said = _limits_of(fake.calls[0])
    assert said == (
        ["--cpus", "2.0"] if limits.cpus else ["--memory", "4096m", "--memory-swap", "4096m"]
    )


def test_limits_and_caches_are_both_kept_whichever_is_given_last() -> None:
    # A source may name both: its containers are limited and find their caches.
    volumes = {"/go/pkg/mod": "assay-cache-aaa-bbb"}
    fake = FakeProcess([(0, "", ""), (0, "", "")])

    DockerTestRunner(process=fake).limited(DockerLimits(cpus=4.0)).mounting(volumes).run(
        A_DIGEST, TREE, ("true",), TIMEOUT
    )
    DockerTestRunner(process=fake).mounting(volumes).limited(DockerLimits(cpus=4.0)).run(
        A_DIGEST, TREE, ("true",), TIMEOUT
    )

    for call in fake.calls:
        argv = call.argv
        assert _limits_of(call) == ["--cpus", "4.0"], argv
        assert "assay-cache-aaa-bbb:/go/pkg/mod" in argv, argv


def test_the_runner_that_takes_limits_runs_as_the_one_it_came_from() -> None:
    # Hardening, the process runner and the user are the given runner's: a source's
    # resources change what its containers are limited to, and nothing else.
    fake = FakeProcess([(0, "", "")])
    given = DockerTestRunner(process=fake, harden=True, user="root")

    given.limited(DockerLimits(cpus=4.0, memory_mb=16384)).run(A_DIGEST, TREE, ("true",), TIMEOUT)

    argv = fake.calls[0].argv
    assert argv[argv.index("--user") + 1] == "root", argv
    assert "--cap-drop" in argv and "--init" in argv, argv
    assert _limits_of(call=fake.calls[0]) == [
        "--cpus",
        "4.0",
        "--memory",
        "16384m",
        "--memory-swap",
        "16384m",
    ]


def test_a_limit_the_runner_already_had_is_replaced_not_added_to() -> None:
    # The runner a run is given may carry limits of its own; the source's are what its
    # containers run under, and docker takes one value for a flag.
    fake = FakeProcess([(0, "", "")])
    given = DockerTestRunner(process=fake, limits=DockerLimits(cpus=1.0, pids=64))

    given.limited(DockerLimits(cpus=4.0, memory_mb=16384)).run(A_DIGEST, TREE, ("true",), TIMEOUT)

    argv = fake.calls[0].argv
    assert _limits_of(fake.calls[0]) == [
        "--cpus",
        "4.0",
        "--memory",
        "16384m",
        "--memory-swap",
        "16384m",
    ]
    assert argv.count("--cpus") == 1, argv
    assert argv[argv.index("--pids-limit") + 1] == "64", argv


def test_a_limit_of_the_runner_s_own_that_the_source_does_not_name_stands() -> None:
    # The source speaks to the processors alone: the memory the runner was given is still
    # the memory of its containers.
    fake = FakeProcess([(0, "", "")])
    given = DockerTestRunner(process=fake, limits=DockerLimits(cpus=1.0, memory_mb=4096))

    given.limited(DockerLimits(cpus=4.0)).run(A_DIGEST, TREE, ("true",), TIMEOUT)

    assert _limits_of(fake.calls[0]) == [
        "--cpus",
        "4.0",
        "--memory",
        "4096m",
        "--memory-swap",
        "4096m",
    ]


def test_the_processor_count_of_the_runner_s_own_stands_where_the_source_names_a_memory_alone() -> (
    None
):
    # The other way round: the source speaks to the memory alone.
    fake = FakeProcess([(0, "", "")])
    given = DockerTestRunner(process=fake, limits=DockerLimits(cpus=1.0, memory_mb=4096))

    given.limited(DockerLimits(memory_mb=8192)).run(A_DIGEST, TREE, ("true",), TIMEOUT)

    assert _limits_of(fake.calls[0]) == [
        "--cpus",
        "1.0",
        "--memory",
        "8192m",
        "--memory-swap",
        "8192m",
    ]


def _mounts_of(call: Any) -> list[str]:
    return [call.argv[at + 1] for at, word in enumerate(call.argv) if word == "-v"]


def test_mounting_after_taking_limits_keeps_the_volumes_of_both() -> None:
    fake = FakeProcess([(0, "", "")])
    runner = DockerTestRunner(process=fake).mounting({"/a": "assay-cache-aaa-111"})
    runner = runner.limited(DockerLimits(cpus=4.0)).mounting({"/b": "assay-cache-aaa-222"})

    runner.run(A_DIGEST, TREE, ("true",), TIMEOUT)

    assert _mounts_of(fake.calls[0]) == [
        "assay-cache-aaa-111:/a",
        "assay-cache-aaa-222:/b",
        f"{TREE}:/work",
    ]
