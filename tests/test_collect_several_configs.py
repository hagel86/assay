"""Several configs in one ``assay collect``: their globs, their turns at one catalog, the summary.

Every test talks to ``assay.cli.main`` the way a user does, with the providers and the test
runner faked through ``assay.collect.registry`` as ``tests/test_collect_cli.py`` fakes them.
A config lives in a directory of its own, ``<name>/assay.yml``, with its catalog beside it,
and the lines of its run are printed under that directory's name.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from datetime import datetime, timedelta
from itertools import product
from pathlib import Path
from typing import Any

import pytest
import yaml
from conftest import GIT_ENV, GitRepo
from test_collect_cli import T0, _FailingSource, fake_providers, gated_source, source_entry
from test_collect_pipeline import History, good

from assay import cli
from assay.catalog.records import AdmissionStatus, Watermark
from assay.catalog.store import FileCatalog, LeaseStatus
from assay.cli import main
from assay.collect import registry
from assay.collect.batch import NoConfigMatch, _counts, collect_configs, expand_configs
from assay.collect.journal import RunJournal
from assay.collect.paths import DEFAULT_TEST_PATHS
from assay.git import GitError
from assay.sources.base import SourceProvider
from assay.testing.fake_source import FakeSource
from assay.testing.fake_testrunner import FakeTestRunner

ZEROS = "admitted 0, review 0, rejected 0, errored 0"
ONE_ADMITTED = "admitted 1, review 0, rejected 0, errored 0"
HELD = "the catalog's lease is held by another run"
_A_SECOND = 1.0
# How long a run holds its processor for a run that should not come. A wrong count of
# processors shows itself in far less; a slow machine is given this much to bring one.
GRACE = 0.5


# What the dry run prints of one config whose source names no test paths of its own.
DEFAULTS = ", ".join(DEFAULT_TEST_PATHS)
_DRY_RUN = f"would process 1 source(s)\na: credentials: none needed\na: test_paths: {DEFAULTS}\n"


def _config(directory: Path, filename: str, sources: list[dict[str, Any]], **extra: Any) -> Path:
    """``directory/filename``: the first-slice document, its catalog beside it."""
    directory.mkdir(parents=True, exist_ok=True)
    document: dict[str, Any] = {
        "schema_version": 1,
        "collector_version": "0.1.0",
        "catalog": f"file://{directory / 'catalog'}",
        "review": {"required": False, "mode": "auto"},
        "sources": sources,
    }
    document.update(extra)
    path = directory / filename
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    return path


@pytest.fixture
def git_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fixed author and committer the ``git_repo`` fixture gives a repository, for the
    repositories the configs here build beside themselves: with no identity of the
    machine's to fall back on, as a fresh runner has none."""
    for name, value in GIT_ENV.items():
        monkeypatch.setenv(name, value)


def _skipping(
    directory: Path, filename: str = "assay.yml", source_id: str = "a", **extra: Any
) -> Path:
    """A config whose one source lists one pull the metadata gate skips: a short run."""
    return _config(directory, filename, [source_entry(source_id, "acme/skipping")], **extra)


def _admitting(
    directory: Path, filename: str = "assay.yml", source_id: str = "a", **extra: Any
) -> tuple[Path, FakeSource]:
    """A config whose one source lists a repository holding one good pull: collected, it
    admits one task. The repository is built beside the config's directory, and the config's
    test command is its source's id, which is how the runners below tell the configs apart."""
    repository = directory.with_name(f"{directory.name}-repo")
    repository.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repository)], check=True)
    history = History(GitRepo(repository))
    # The pull's files name the source: two of these tasks in one catalog are two tasks,
    # not one and its duplicate.
    history.land(1, files={"tests/test_n1.py": f"# {source_id}\n", "src/mod.py": "N = 1\n"})
    path = _config(
        directory,
        filename,
        [source_entry(source_id, f"acme/{source_id}", environment={"test_cmd": [source_id]})],
        **extra,
    )
    return path, history.source


class _ByCommand:
    """One fake runner per test command, so runs of different configs never share a script."""

    __test__ = False

    def __init__(self, *commands: str) -> None:
        self._runners = {command: FakeTestRunner(good(1)) for command in commands}

    def run(
        self, image_digest: str, tree: Path, test_cmd: tuple[str, ...], timeout: timedelta
    ) -> tuple[int, str]:
        return self._runners[test_cmd[0]].run(image_digest, tree, test_cmd, timeout)


class _Noted(SourceProvider):
    """A source around another: it notes when its listing begins and ends, and waits for the
    others first when a barrier is given — the note tells side by side from one after the
    other, and the barrier holds two listings until both have begun."""

    name = "fake"

    def __init__(
        self, inner: SourceProvider, note: list[str], tag: str, barrier: threading.Barrier | None
    ) -> None:
        self._inner = inner
        self._note = note
        self._tag = tag
        self._barrier = barrier

    def list_merged_pulls(self, since: datetime | None) -> Iterator[Any]:
        self._note.append(f"{self._tag} in")
        if self._barrier is not None:
            self._barrier.wait(timeout=20)
        yield from self._inner.list_merged_pulls(since)
        self._note.append(f"{self._tag} out")

    def get_pull(self, number: int) -> Any:
        return self._inner.get_pull(number)

    def get_diff(self, number: int) -> list[Any]:
        return self._inner.get_diff(number)

    def get_commits(self, number: int) -> list[Any]:
        return self._inner.get_commits(number)

    def get_file(self, path: str, ref: str) -> bytes:
        return self._inner.get_file(path, ref)

    def clone_url(self) -> str:
        return self._inner.clone_url()

    def resolve_merge_base(self, pull: Any) -> Any:
        return self._inner.resolve_merge_base(pull)


class _Interrupting(SourceProvider):
    """A source whose listing sends the command's own thread the signal Ctrl-C sends —
    to that thread alone, where a signal to the process may land on any — then holds its
    config's run until the test lets it go."""

    name = "fake"
    main = threading.get_ident()  # the command's own thread: the one this class is defined in
    let_go = threading.Event()

    def list_merged_pulls(self, since: datetime | None) -> Iterator[Any]:
        signal.pthread_kill(self.main, signal.SIGINT)
        assert self.let_go.wait(timeout=20)
        yield from gated_source().list_merged_pulls(since)

    def get_pull(self, number: int) -> Any:
        raise AssertionError("not reached")

    def get_diff(self, number: int) -> list[Any]:
        raise AssertionError("not reached")

    def get_commits(self, number: int) -> list[Any]:
        raise AssertionError("not reached")

    def get_file(self, path: str, ref: str) -> bytes:
        raise AssertionError("not reached")

    def clone_url(self) -> str:
        raise AssertionError("not reached")

    def resolve_merge_base(self, pull: Any) -> Any:
        raise AssertionError("not reached")


def _two_skipping(tmp_path: Path) -> tuple[Path, Path]:
    """``cats/assay.yml`` and ``dogs/assay.yaml``, each with one skipping source of its own."""
    return _skipping(tmp_path / "cats"), _skipping(tmp_path / "dogs", "assay.yaml", "b")


def _noted_two(
    monkeypatch: pytest.MonkeyPatch, note: list[str], barrier: threading.Barrier | None
) -> None:
    """Serve both configs' sources wrapped in a note, with one barrier between them."""
    fake_providers(
        monkeypatch,
        {
            "a": _Noted(gated_source(), note, "cats", barrier),
            "b": _Noted(gated_source(), note, "dogs", barrier),
        },
    )


def _hold_lease(catalog: Path) -> FileCatalog:
    """Hold the catalog's lease as another run would, and leave it held."""
    other = FileCatalog(catalog)
    assert other.acquire_lease("another-run", ttl=timedelta(minutes=10)) is LeaseStatus.ACQUIRED
    return other


def _admitted(catalog: Path, task_id: str) -> bool:
    with FileCatalog(catalog) as opened:
        record = opened.get_record(task_id)
        return record is not None and record.admission_status is AdmissionStatus.ADMITTED


def _watermark(catalog: Path, source_id: str) -> Watermark | None:
    with FileCatalog(catalog) as opened:
        return opened.get_watermark(source_id)


# --- two configs, two catalogs -------------------------------------------------------------------


def test_two_configs_with_catalogs_of_their_own_are_both_collected_and_the_summary_names_both(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    git_identity: None,
) -> None:
    cats, cats_source = _admitting(tmp_path / "cats", "assay.yml", "a")
    dogs, dogs_source = _admitting(tmp_path / "dogs", "assay.yaml", "b")
    fake_providers(monkeypatch, {"a": cats_source, "b": dogs_source})
    monkeypatch.setattr(registry, "_RUNNER", lambda: _ByCommand("a", "b"))

    rc = main(["collect", "--config", str(cats), "--config", str(dogs)])

    assert rc == 0
    assert _admitted(tmp_path / "cats" / "catalog", "github:acme/a:1")
    assert _admitted(tmp_path / "dogs" / "catalog", "github:acme/b:1")
    lines = capsys.readouterr().out.splitlines()
    assert lines[-2:] == [f"cats: {ONE_ADMITTED}", f"dogs: {ONE_ADMITTED}"], lines
    run = lines[:-2]
    assert "cats: a: done, 1 new record(s)" in run, run
    assert "dogs: b: done, 1 new record(s)" in run, run
    assert all(line.startswith(("cats: ", "dogs: ")) for line in run), run


def test_configs_naming_one_catalog_take_turns_and_the_catalog_is_whole_afterwards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_identity: None
) -> None:
    store = f"file://{tmp_path / 'store'}"
    cats, cats_source = _admitting(tmp_path / "cats", "assay.yml", "a", catalog=store)
    dogs, dogs_source = _admitting(tmp_path / "dogs", "assay.yaml", "b", catalog=store)
    note: list[str] = []
    fake_providers(
        monkeypatch,
        {
            "a": _Noted(cats_source, note, "cats", None),
            "b": _Noted(dogs_source, note, "dogs", None),
        },
    )
    monkeypatch.setattr(registry, "_RUNNER", lambda: _ByCommand("a", "b"))

    rc = main(["collect", "--config", str(cats), "--config", str(dogs)])

    assert rc == 0
    assert note == ["cats in", "cats out", "dogs in", "dogs out"], note
    assert _admitted(tmp_path / "store", "github:acme/a:1")
    assert _admitted(tmp_path / "store", "github:acme/b:1")


def test_configs_naming_one_catalog_all_run_under_no_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Without the turns, the second would meet the first one's lease, and --no-wait would
    # leave it alone: held by another run, as far as it can tell.
    store = f"file://{tmp_path / 'store'}"
    cats = _skipping(tmp_path / "cats", catalog=store)
    dogs = _skipping(tmp_path / "dogs", "assay.yaml", "b", catalog=store)
    fake_providers(monkeypatch, {"a": gated_source(), "b": gated_source()})

    rc = main(["collect", "--config", str(cats), "--config", str(dogs), "--no-wait"])

    assert rc == 0
    assert HELD not in capsys.readouterr().out
    assert _watermark(tmp_path / "store", "a") == Watermark(T0, 1)
    assert _watermark(tmp_path / "store", "b") == Watermark(T0, 1)


def test_a_config_of_one_catalog_started_beside_another_would_find_the_lease_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The same, made to show itself. The first config's listing, the lease held, waits a
    # second for the second's run to start, and that run having started, until it has ended;
    # the second's run, started, first waits for that listing to have begun. So a run started
    # beside the first always asks for the lease while the first holds it — and only the
    # turns keep it from being started there.
    store = f"file://{tmp_path / 'store'}"
    cats = _skipping(tmp_path / "cats", catalog=store)
    dogs = _skipping(tmp_path / "dogs", "assay.yaml", "b", catalog=store)
    first_listing, second_started, second_ended = (threading.Event() for _ in range(3))

    class _Held(_Noted):
        """The first config's source: its listing waits, as said above."""

        def list_merged_pulls(self, since: datetime | None) -> Iterator[Any]:
            first_listing.set()
            if second_started.wait(timeout=_A_SECOND):
                assert second_ended.wait(timeout=20), "the second config's run never ended"
            yield from self._inner.list_merged_pulls(since)

    fake_providers(monkeypatch, {"a": _Held(gated_source(), [], "cats", None), "b": gated_source()})

    def run(path: Path) -> int:
        if path != dogs:
            return main(["collect", "--config", str(path), "--no-wait"])
        second_started.set()
        assert first_listing.wait(timeout=20), "the first config's listing never began"
        try:
            return main(["collect", "--config", str(path), "--no-wait"])
        finally:
            second_ended.set()

    rc = collect_configs([cats, dogs], run=run)

    out = capsys.readouterr().out
    assert rc == 0, out
    assert HELD not in out, out
    assert _watermark(tmp_path / "store", "a") == Watermark(T0, 1), out
    assert _watermark(tmp_path / "store", "b") == Watermark(T0, 1), out


def test_configs_with_catalogs_of_their_own_run_side_by_side_and_no_line_is_mixed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cats, dogs = _two_skipping(tmp_path)
    # Each listing waits for the other: the two runs are in their listings at one time, or
    # the barrier breaks and its run fails.
    _noted_two(monkeypatch, [], threading.Barrier(2))

    rc = main(["collect", "--config", str(cats), "--config", str(dogs)])

    assert rc == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[-2:] == [f"cats: {ZEROS}", f"dogs: {ZEROS}"], lines
    assert sorted(lines[:-2]) == [
        "cats: a: done, 0 new record(s)",
        "dogs: b: done, 0 new record(s)",
    ], lines


def test_jobs_one_collects_one_config_at_a_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cats, dogs = _two_skipping(tmp_path)
    note: list[str] = []
    _noted_two(monkeypatch, note, None)

    rc = main(["collect", "--config", str(cats), "--config", str(dogs), "--jobs", "1"])

    assert rc == 0
    assert note == ["cats in", "cats out", "dogs in", "dogs out"], note


def test_without_jobs_one_processor_collects_one_config_at_a_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cats, dogs = _two_skipping(tmp_path)
    note: list[str] = []
    _noted_two(monkeypatch, note, None)
    monkeypatch.setattr(os, "cpu_count", lambda: 1)

    rc = main(["collect", "--config", str(cats), "--config", str(dogs)])

    assert rc == 0
    assert note == ["cats in", "cats out", "dogs in", "dogs out"], note


def test_jobs_over_the_processor_count_is_honoured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cats, dogs = _two_skipping(tmp_path)
    monkeypatch.setattr(os, "cpu_count", lambda: 1)
    _noted_two(monkeypatch, [], threading.Barrier(2))

    rc = main(["collect", "--config", str(cats), "--config", str(dogs), "--jobs", "2"])

    assert rc == 0


def test_jobs_below_one_is_a_usage_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cats = _skipping(tmp_path / "cats")

    with pytest.raises(SystemExit) as stopped:
        main(["collect", "--config", str(cats), "--jobs", "0"])

    assert stopped.value.code == 1
    err = capsys.readouterr().err
    assert "usage: assay collect" in err
    assert err.splitlines()[-1] == "assay collect: error: --jobs must be 1 or more"
    assert not (tmp_path / "cats" / "catalog").exists()


# --- one config fails, the others still run -------------------------------------------------------


def test_a_config_that_cannot_be_read_fails_alone_and_the_other_still_finishes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    git_identity: None,
) -> None:
    cats, cats_source = _admitting(tmp_path / "cats", "assay.yml", "a")
    dogs = _config(
        tmp_path / "dogs", "assay.yaml", [source_entry("b", "acme/dogs", provider="gitlab")]
    )
    fake_providers(monkeypatch, {"a": cats_source})
    monkeypatch.setattr(registry, "_RUNNER", lambda: _ByCommand("a"))

    rc = main(["collect", "--config", str(cats), "--config", str(dogs)])

    captured = capsys.readouterr()
    assert rc == 1
    assert "dogs: assay: " in captured.err and "gitlab" in captured.err, captured.err
    assert "assay: 1 of 2 configs failed: dogs (exit code 1)" in captured.err
    assert captured.out.splitlines()[-2:] == [
        f"cats: {ONE_ADMITTED}",
        "dogs: admitted 0, review 0, rejected 0, errored 1",
    ], captured.out
    assert _admitted(tmp_path / "cats" / "catalog", "github:acme/a:1")
    assert not (tmp_path / "dogs" / "catalog").exists()


def test_a_config_file_that_is_not_there_fails_alone_and_the_others_still_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cats, dogs = _two_skipping(tmp_path)
    birds = tmp_path / "birds" / "assay.yml"
    fake_providers(monkeypatch, {"a": gated_source(), "b": gated_source()})

    rc = main(["collect", "--config", str(cats), "--config", str(birds), "--config", str(dogs)])

    captured = capsys.readouterr()
    assert rc == 1
    assert f"birds: assay: {birds}: file not found" in captured.err, captured.err
    assert "assay: 1 of 3 configs failed: birds (exit code 1)" in captured.err
    assert _watermark(tmp_path / "cats" / "catalog", "a") == Watermark(T0, 1)
    assert _watermark(tmp_path / "dogs" / "catalog", "b") == Watermark(T0, 1)


def test_a_config_whose_source_errored_is_counted_errored_and_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cats, dogs = _two_skipping(tmp_path)
    fake_providers(
        monkeypatch,
        {
            "a": gated_source(),
            "b": _FailingSource(GitError("git ls-remote failed")),
        },
    )

    rc = main(["collect", "--config", str(cats), "--config", str(dogs)])

    captured = capsys.readouterr()
    assert rc == 2
    assert "dogs: assay: source b: git ls-remote failed" in captured.err, captured.err
    assert "assay: 1 of 2 configs failed: dogs (exit code 2)" in captured.err
    assert captured.out.splitlines()[-2:] == [
        f"cats: {ZEROS}",
        "dogs: admitted 0, review 0, rejected 0, errored 1",
    ], captured.out


def test_the_largest_exit_code_of_the_configs_is_the_commands_and_it_is_zero_only_when_all_did(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = [_skipping(tmp_path / name, source_id=name) for name in ("a", "b", "c")]
    failures: list[tuple[tuple[int, ...], int, str]] = []
    for codes in product(range(5), repeat=3):
        capsys.readouterr()

        def run(path: Path, answer: tuple[int, ...] = codes) -> int:
            return answer[paths.index(path)]

        rc = collect_configs(paths, run=run, jobs=2)

        failed = [
            f"{path.parent.name} (exit code {code})"
            for path, code in zip(paths, codes, strict=True)
            if code
        ]
        expected = f"assay: {len(failed)} of 3 configs failed: " + ", ".join(failed)
        err = capsys.readouterr().err
        if (rc != max(codes)) or ((expected in err) != bool(failed)) or ("Traceback" in err):
            failures.append((codes, rc, err))
    assert failures == []


def test_a_run_that_crashes_is_its_own_config_s_error_and_the_others_still_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = [_skipping(tmp_path / name, source_id=name) for name in ("a", "b", "c")]
    ran: list[Path] = []

    def run(path: Path) -> int:
        ran.append(path)
        if path == paths[0]:
            raise RuntimeError("a bug in the collector")
        return 0

    rc = collect_configs(paths, run=run, jobs=1)

    captured = capsys.readouterr()
    assert rc == 1
    assert ran == paths
    assert "a: Traceback (most recent call last):" in captured.err, captured.err
    assert "a: RuntimeError: a bug in the collector" in captured.err, captured.err
    assert "assay: 1 of 3 configs failed: a (exit code 1)" in captured.err
    assert captured.out.splitlines()[-3:] == [
        "a: admitted 0, review 0, rejected 0, errored 1",
        f"b: {ZEROS}",
        f"c: {ZEROS}",
    ], captured.out


@pytest.mark.skipif(
    not hasattr(signal, "pthread_kill"), reason="this platform cannot signal one thread"
)
def test_an_interrupt_starts_no_further_config_and_ends_with_3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A config already running ends its run: nothing can stop it half way. The one waiting
    # behind it, for the catalog or for a free slot, is never started.
    store = f"file://{tmp_path / 'store'}"
    cats = _skipping(tmp_path / "cats", catalog=store)
    dogs = _skipping(tmp_path / "dogs", "assay.yaml", "b", catalog=store)
    fake_providers(monkeypatch, {"a": _Interrupting(), "b": gated_source()})
    threading.Timer(0.5, _Interrupting.let_go.set).start()

    try:
        rc = main(["collect", "--config", str(cats), "--config", str(dogs), "--jobs", "1"])
    except KeyboardInterrupt:
        pytest.fail("the interrupt escaped the collect command")

    captured = capsys.readouterr()
    assert rc == 3
    assert "assay: interrupted" in captured.err
    assert captured.out.splitlines()[-2:] == [f"cats: {ZEROS}", "dogs: not run"], captured.out
    assert _watermark(tmp_path / "store", "a") == Watermark(T0, 1)
    assert _watermark(tmp_path / "store", "b") is None


def test_an_interrupt_ending_a_config_starts_no_further_one_and_goes_on_to_the_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = f"file://{tmp_path / 'store'}"
    # One catalog, so the second waits for the first; the interrupt ends the first.
    paths = [_skipping(tmp_path / "a", source_id="a", catalog=store)]
    paths.append(_skipping(tmp_path / "b", "assay.yaml", "b", catalog=store))
    ran: list[Path] = []

    def run(path: Path) -> int:
        ran.append(path)
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        collect_configs(paths, run=run, jobs=1)

    assert ran == paths[:1]
    assert capsys.readouterr().out.splitlines() == ["a: not run", "b: not run"]


# --- the other options apply to every config ------------------------------------------------------


def test_a_named_source_is_collected_from_every_config_that_has_it_and_fails_only_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cats = _config(
        tmp_path / "cats", "assay.yml", [source_entry("a", "acme/a"), source_entry("b", "acme/b")]
    )
    dogs = _skipping(tmp_path / "dogs", "assay.yaml", "a")
    fake_providers(monkeypatch, {"a": gated_source(), "b": gated_source()})

    rc = main(["collect", "--config", str(cats), "--config", str(dogs), "--source", "b"])

    captured = capsys.readouterr()
    assert rc == 1
    assert f"dogs: assay: {dogs}: sources: no source with id 'b'" in captured.err, captured.err
    assert "assay: 1 of 2 configs failed: dogs (exit code 1)" in captured.err
    assert _watermark(tmp_path / "cats" / "catalog", "a") is None
    assert _watermark(tmp_path / "cats" / "catalog", "b") == Watermark(T0, 1)
    assert not (tmp_path / "dogs" / "catalog").exists()


def test_a_dry_run_is_a_dry_run_of_every_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cats, dogs = _two_skipping(tmp_path)
    fake_providers(monkeypatch, {"a": gated_source(), "b": gated_source()})

    rc = main(["collect", "--config", str(cats), "--config", str(dogs), "--dry-run"])

    lines = capsys.readouterr().out.splitlines()
    assert rc == 0
    assert lines[-2:] == [f"cats: {ZEROS}", f"dogs: {ZEROS}"], lines
    assert sorted(lines[:-2]) == [
        "cats: a: credentials: none needed",
        f"cats: a: test_paths: {DEFAULTS}",
        "cats: would process 1 source(s)",
        "dogs: b: credentials: none needed",
        f"dogs: b: test_paths: {DEFAULTS}",
        "dogs: would process 1 source(s)",
    ], lines
    assert not (tmp_path / "cats" / "catalog").exists()
    assert not (tmp_path / "dogs" / "catalog").exists()


def test_no_wait_leaves_a_lease_another_run_holds_alone_in_every_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cats, dogs = _two_skipping(tmp_path)
    fake_providers(monkeypatch, {"a": gated_source(), "b": gated_source()})
    holds = [
        _hold_lease(tmp_path / "cats" / "catalog"),
        _hold_lease(tmp_path / "dogs" / "catalog"),
    ]

    rc = main(["collect", "--config", str(cats), "--config", str(dogs), "--no-wait"])

    lines = capsys.readouterr().out.splitlines()
    assert rc == 0
    assert lines[-2:] == [f"cats: {ZEROS}", f"dogs: {ZEROS}"], lines
    assert sorted(lines[:-2]) == [f"cats: a: {HELD}", f"dogs: b: {HELD}"], lines
    assert _watermark(tmp_path / "cats" / "catalog", "a") is None
    assert _watermark(tmp_path / "dogs" / "catalog", "b") is None
    for hold in holds:
        hold.close()


# --- which files ---------------------------------------------------------------------------------


def test_a_glob_matches_yml_and_yaml_and_only_config_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    yml = _skipping(tmp_path / "a", "assay.yml", "a")
    yaml_config = _skipping(tmp_path / "b", "assay.yaml", "b")
    _skipping(tmp_path / "c", "assay.txt", "c")
    (tmp_path / "d" / "notes.yml").parent.mkdir()
    (tmp_path / "d" / "notes.yml").write_text("not a config: [", encoding="utf-8")
    fake_providers(monkeypatch, {"a": gated_source(), "b": gated_source()})

    rc = main(["collect", "--config", str(tmp_path / "*" / "assay.y*ml")])

    lines = capsys.readouterr().out.splitlines()
    assert rc == 0
    assert lines[-2:] == [f"a: {ZEROS}", f"b: {ZEROS}"], lines
    assert _watermark(yml.parent / "catalog", "a") == Watermark(T0, 1)
    assert _watermark(yaml_config.parent / "catalog", "b") == Watermark(T0, 1)
    assert not (tmp_path / "c" / "catalog").exists()
    assert not (tmp_path / "d" / "catalog").exists()


def test_a_glob_matching_nothing_is_a_usage_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pattern = str(tmp_path / "empty" / "assay.y*ml")
    (tmp_path / "empty").mkdir()

    with pytest.raises(SystemExit) as stopped:
        main(["collect", "--config", pattern])

    assert stopped.value.code == 1
    err = capsys.readouterr().err
    assert "usage: assay collect" in err
    assert f"no config file matches '{pattern}'" in err


def test_configs_are_the_files_named_each_once_in_the_order_given(tmp_path: Path) -> None:
    first = _skipping(tmp_path / "one", "assay.yml")
    second = _skipping(tmp_path / "two", "assay.yml")
    third = _skipping(tmp_path / "three", "assay.yml")

    named = expand_configs(
        [
            str(second),
            str(tmp_path / "*" / "assay.yml"),
            str(first),
            str(tmp_path / "one" / "assay.yml"),
            str(tmp_path / "no-such-file"),
            str(tmp_path / "one"),  # a directory: refused when it runs, as today
        ]
    )

    assert named == [
        second,
        first,
        third,
        tmp_path / "no-such-file",
        tmp_path / "one",
    ]


def test_a_config_named_twice_or_found_by_a_glob_is_one_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cats = _skipping(tmp_path / "cats")

    first = main(["collect", "--config", str(cats), "--config", str(cats), "--dry-run"])
    again = main(["collect", "--config", str(tmp_path / "cats" / "*.yml"), "--dry-run"])

    assert (first, again) == (0, 0)
    assert capsys.readouterr().out == 2 * _DRY_RUN


def test_one_config_prints_what_it_always_printed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cats = _skipping(tmp_path / "cats")
    fake_providers(monkeypatch, {"a": gated_source()})

    dry = main(["collect", "--config", str(cats), "--dry-run"])
    dry_out = capsys.readouterr().out
    real = main(["collect", "--config", str(cats)])
    real_out = capsys.readouterr().out
    interrupted = main(["collect", "--config", str(cats), "--source", "nope"])

    assert (dry, real, interrupted) == (0, 0, 1)
    assert dry_out == _DRY_RUN
    assert real_out == "a: done, 0 new record(s)\n"


# --- names ---------------------------------------------------------------------------------------


def test_configs_whose_directories_share_a_name_are_named_by_their_path_from_the_common_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tools = _skipping(tmp_path / "tools" / "cats", "assay.yml", "a")
    pets = _skipping(tmp_path / "pets" / "cats", "assay.yaml", "b")
    fake_providers(monkeypatch, {"a": gated_source(), "b": gated_source()})

    rc = main(["collect", "--config", str(tools), "--config", str(pets), "--dry-run"])

    lines = capsys.readouterr().out.splitlines()
    assert rc == 0
    assert lines[-2:] == [f"tools/cats: {ZEROS}", f"pets/cats: {ZEROS}"], lines
    assert "tools/cats: would process 1 source(s)" in lines
    assert "pets/cats: would process 1 source(s)" in lines


def test_two_configs_in_one_directory_are_named_by_their_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    one = _skipping(tmp_path / "cats", "assay.yml", "a")
    two = _skipping(tmp_path / "cats", "tests.yaml", "b")
    fake_providers(monkeypatch, {"a": gated_source(), "b": gated_source()})

    rc = main(["collect", "--config", str(one), "--config", str(two), "--dry-run"])

    lines = capsys.readouterr().out.splitlines()
    assert rc == 0
    assert lines[-2:] == [f"assay.yml: {ZEROS}", f"tests.yaml: {ZEROS}"], lines


def test_the_help_says_the_config_may_repeat_and_name_a_glob_and_describes_jobs(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as stopped:
        main(["collect", "--help"])

    help_text = " ".join(capsys.readouterr().out.split())
    assert stopped.value.code == 0
    assert "--config FILE the collector YAML; repeatable, and each may be a glob" in help_text
    assert "--jobs N collect this many configs at once" in help_text


def test_a_pattern_naming_an_existing_file_is_that_file_whatever_its_name_holds(
    tmp_path: Path,
) -> None:
    odd = _skipping(tmp_path / "odd", "assay[1].yml")

    assert expand_configs([str(odd.parent / "assay[1].yml")]) == [odd]
    with pytest.raises(NoConfigMatch) as unmatched:
        expand_configs([str(tmp_path / "*" / "assay[2].yml")])
    assert str(unmatched.value) == f"no config file matches '{tmp_path / '*' / 'assay[2].yml'}'"


# --- what one config is run with, and how many run at once ------------------------------------


def test_a_config_is_collected_under_the_command_s_own_options_and_no_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[list[str]] = []

    def noting_main(argv: list[str]) -> int:
        seen.append(argv)
        return 0

    monkeypatch.setattr(cli, "main", noting_main)
    parser, _ = cli._build_parser()

    for flags in ([], ["--no-wait"], ["--dry-run"], ["--source", "a", "--no-wait", "--dry-run"]):
        args = parser.parse_args(["collect", "--config", "any", *flags])
        cli._one_config(args)(Path("cats/assay.yml"))

    assert seen == [
        ["collect", "--config", "cats/assay.yml"],
        ["collect", "--config", "cats/assay.yml", "--no-wait"],
        ["collect", "--config", "cats/assay.yml", "--dry-run"],
        ["collect", "--config", "cats/assay.yml", "--source", "a", "--dry-run", "--no-wait"],
    ]


def _begun(tag: str, note: list[str], hold: threading.Lock) -> None:
    with hold:
        note.append(f"{tag} in")


def _ended(tag: str, note: list[str], hold: threading.Lock) -> None:
    with hold:
        note.append(f"{tag} out")


def test_without_jobs_as_many_configs_run_at_once_as_there_are_processors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = [_skipping(tmp_path / name) for name in ("cats", "dogs", "fish")]
    monkeypatch.setattr(os, "cpu_count", lambda: 2)
    note: list[str] = []
    pair = threading.Barrier(2)
    hold = threading.Lock()

    def run(path: Path) -> int:
        tag = path.parent.name
        _begun(tag, note, hold)
        if tag != "fish":
            # The first two meet, and hold their two processors a moment: with a third
            # one free, the last config would begin in that time.
            pair.wait(timeout=20)
            time.sleep(GRACE)
        _ended(tag, note, hold)
        return 0

    rc = collect_configs(paths, run=run)

    assert rc == 0
    assert sorted(note[:2]) == ["cats in", "dogs in"], note
    assert sorted(note) == sorted(
        f"{tag} {end}" for tag in ("cats", "dogs", "fish") for end in ("in", "out")
    ), note
    # The third began once one of the first two had ended.
    assert note.index("fish in") > min(note.index("cats out"), note.index("dogs out")), note


def test_a_machine_that_reports_no_processor_count_collects_one_config_at_a_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = [_skipping(tmp_path / name) for name in ("cats", "dogs")]
    monkeypatch.setattr(os, "cpu_count", lambda: None)
    note: list[str] = []
    pair = threading.Barrier(2)
    hold = threading.Lock()

    def run(path: Path) -> int:
        tag = path.parent.name
        _begun(tag, note, hold)
        # A run alone holds its processor a moment, the time in which a second one free
        # would begin the other config.
        try:
            pair.wait(timeout=GRACE)
        except threading.BrokenBarrierError:
            pass
        _ended(tag, note, hold)
        return 0

    rc = collect_configs(paths, run=run)

    assert rc == 0
    assert note == ["cats in", "cats out", "dogs in", "dogs out"], note


# --- the lines of a run -------------------------------------------------------------------------


def test_a_line_a_config_s_run_leaves_unfinished_is_written_under_its_name_at_the_end(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cats = _skipping(tmp_path / "cats")

    def run(path: Path) -> int:
        print("first")
        sys.stdout.write("and the start of another")
        return 0

    rc = collect_configs([cats], run=run)

    assert rc == 0
    assert capsys.readouterr().out.splitlines() == [
        "cats: first",
        "cats: and the start of another",
        f"cats: {ZEROS}",
    ]


def test_a_line_another_thread_prints_while_a_config_runs_is_written_as_it_is(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cats = _skipping(tmp_path / "cats")

    def run(path: Path) -> int:
        helper = threading.Thread(target=lambda: print("from a thread of the run's own"))
        helper.start()
        helper.join()
        print("from the run")
        return 0

    rc = collect_configs([cats], run=run)

    assert rc == 0
    assert capsys.readouterr().out.splitlines() == [
        "from a thread of the run's own",
        "cats: from the run",
        f"cats: {ZEROS}",
    ]


# --- what a run added to the catalog -------------------------------------------------------------


def test_a_dry_run_after_a_real_one_counts_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    git_identity: None,
) -> None:
    cats, cats_source = _admitting(tmp_path / "cats", "assay.yml", "a")
    dogs, dogs_source = _admitting(tmp_path / "dogs", "assay.yaml", "b")
    fake_providers(monkeypatch, {"a": cats_source, "b": dogs_source})
    monkeypatch.setattr(registry, "_RUNNER", lambda: _ByCommand("a", "b"))
    configs = ["--config", str(cats), "--config", str(dogs)]

    assert main(["collect", *configs]) == 0
    assert capsys.readouterr().out.splitlines()[-2:] == [
        f"cats: {ONE_ADMITTED}",
        f"dogs: {ONE_ADMITTED}",
    ]
    assert main(["collect", *configs, "--dry-run"]) == 0

    assert capsys.readouterr().out.splitlines()[-2:] == [f"cats: {ZEROS}", f"dogs: {ZEROS}"]


def test_when_more_than_one_journal_was_added_the_one_that_started_last_is_read(
    tmp_path: Path,
) -> None:
    catalog = tmp_path / "catalog"
    # The run that started last is the one whose file sorts first.
    for run_id, started, outcome in (
        ("aaa", "2026-12-01T00:00:09+00:00", "admitted"),
        ("zzz", "2026-12-01T00:00:01+00:00", "rejected"),
    ):
        journal = RunJournal(catalog, run_id)
        journal.append(
            {
                "ts": started,
                "kind": "candidate_finished",
                "source": "a",
                "task_id": "github:acme/a:1",
                "outcome": outcome,
            }
        )

    assert _counts(catalog, set(), 0) == (1, 0, 0, 0)


# --- which files, and their names -----------------------------------------------------------------


def test_a_double_star_reaches_configs_at_any_depth(tmp_path: Path) -> None:
    shallow = _skipping(tmp_path / "teams" / "cats")
    deep = _skipping(tmp_path / "teams" / "pets" / "dogs", "assay.yaml", "b")

    found = expand_configs([str(tmp_path / "teams" / "**" / "assay.y*ml")])

    assert found == [shallow, deep]


def test_configs_at_different_depths_are_named_by_their_own_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    shallow = _skipping(tmp_path / "teams" / "cats", "assay.yml", "a")
    deep = _skipping(tmp_path / "teams" / "pets" / "dogs", "assay.yaml", "b")
    fake_providers(monkeypatch, {"a": gated_source(), "b": gated_source()})

    rc = main(["collect", "--config", str(shallow), "--config", str(deep), "--dry-run"])

    lines = capsys.readouterr().out.splitlines()
    assert rc == 0
    assert lines[-2:] == [f"cats: {ZEROS}", f"dogs: {ZEROS}"], lines
    assert "dogs: would process 1 source(s)" in lines, lines
    assert all("pets" not in line for line in lines), lines
