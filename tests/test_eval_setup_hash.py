"""What a run records of its setup. A run is to record, when it is made, a hash of the setup
commands its trials run — "none" where no task of the run is from a source the config names a
command for — so that two runs whose setup differs are not paired silently. A run recorded
before the column existed loads and reads unrecorded. A resume keeps what the run stored. The
hash is over each command with its time, by source, for the sources the run's tasks are from
and no other."""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Sequence
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from test_eval_run import _seed_env
from test_eval_setup_run import _INSTALL, _TRIALS, _config, _fails, _passes, _run

from assay.catalog import migrations
from assay.catalog.store import FileCatalog
from assay.eval import setup
from assay.eval.compare import compare
from assay.eval.store import EvalRun, EvalStore
from assay.eval.tasks import EvalTask, select_tasks
from assay.eval.types import SETUP_TIMEOUT, EvalConfig, SourceSetup, canonical_json

_DIGEST = "sha256:" + "c" * 64


def _sources(cfg: EvalConfig, **commands: Sequence[str] | None) -> EvalConfig:
    """The config with a setup command for each source named: ``None`` for none."""
    return replace(
        cfg,
        setup=tuple(
            SourceSetup(source, tuple(command), SETUP_TIMEOUT)
            for source, command in commands.items()
            if command is not None
        ),
    )


def _tasks_of(cfg: EvalConfig) -> list[EvalTask]:
    with FileCatalog(cfg.catalog_path()) as cat:
        return list(select_tasks(cat, cfg).tasks)


# --- the hash -----------------------------------------------------------------------------------


def test_where_no_task_of_the_run_is_from_a_source_with_a_command_the_setup_is_none(
    tmp_path: Path,
) -> None:
    plain, _ = _seed_env(tmp_path, n_tasks=2)

    assert setup.hash_of(plain, _tasks_of(plain)) == "none"
    assert setup.hash_of(_sources(plain, **{"other/repo": _INSTALL}), _tasks_of(plain)) == "none"


def test_the_hash_is_a_digest_of_each_command_with_its_time_by_source(tmp_path: Path) -> None:
    # The form is kept from one version to the next: a run's hash is read by whatever
    # compares it later. Of each source the run's tasks are from, in order of its id: the
    # id, the command's words, and the command's time in seconds.
    plain, _ = _seed_env(tmp_path, n_tasks=2)
    cfg = _sources(plain, src1=("make", "deps"))

    held = setup.hash_of(cfg, _tasks_of(cfg))

    assert (
        held
        == "sha256:"
        + hashlib.sha256(
            canonical_json((("src1", ("make", "deps"), 600),)).encode("utf-8")
        ).hexdigest()
    )


def _with_another_source(cfg: EvalConfig, source: str = "other") -> None:
    """Two more admitted tasks of the source ``source`` in the config's catalog, which the
    selection lists before the ones it had."""
    with FileCatalog(cfg.catalog_path()) as cat:
        first = cat.get_record("github:org/repo:1")
        assert first is not None
        for number in (1, 2):
            cat.upsert_record(
                replace(
                    first,
                    task_id=f"github:org/{source}:{number}",
                    content_hash=f"sha256:{100 + number:064x}",
                    source=replace(first.source, source_id=source, repo=source),
                )
            )


def test_the_hash_is_over_the_tasks_the_run_plans_and_no_other(tmp_path: Path) -> None:
    # A limit that leaves no planned task of a source the config names a command for: no trial
    # runs it, and the run records `none` — as a run of the same tasks under a config naming
    # none does, so the two are ranked together.
    plain, trees = _seed_env(tmp_path, n_tasks=2)
    _with_another_source(plain)
    named = _config(plain, "src1")

    with_setup = _run(named, trees, _passes(_TRIALS, setup=False), limit=2)
    without = _run(plain, trees, _passes(_TRIALS, setup=False), limit=2)

    # Two tasks, two arms and two epochs: eight trials in each run.
    assert (with_setup.exit_code, with_setup.completed_trials) == (0, 8)
    assert (without.exit_code, without.completed_trials) == (0, 8)
    assert with_setup.run_id is not None and without.run_id is not None
    with FileCatalog(plain.catalog_path()) as cat:
        store = EvalStore(cat)
        assert store.setup_records(with_setup.run_id) == ()
        recorded = store.get_run(with_setup.run_id)
        (pair,) = compare(
            store, f"{with_setup.run_id}:arm-a", f"{without.run_id}:arm-a"
        ).comparisons

    assert recorded is not None and recorded.setup_hash == "none"
    assert (pair.unmatched_reason, pair.n_tasks) == (None, 2)


def test_the_hash_is_over_the_sources_the_run_s_tasks_are_from_and_no_other(
    tmp_path: Path,
) -> None:
    plain, _ = _seed_env(tmp_path, n_tasks=2)
    tasks = _tasks_of(plain)
    one = _sources(plain, src1=_INSTALL)
    with_another = _sources(plain, src1=_INSTALL, **{"other/repo": ("cargo", "fetch")})

    assert setup.hash_of(one, tasks) == setup.hash_of(with_another, tasks)


@pytest.mark.parametrize(
    "other",
    [
        pytest.param({"src1": ("make", "all")}, id="another-command"),
        pytest.param({"src1": ("make", "deps", "--quiet")}, id="a-word-more"),
        pytest.param({}, id="no-command"),
    ],
)
def test_the_hash_moves_where_the_setup_the_run_s_tasks_run_differs(
    tmp_path: Path, other: dict[str, Sequence[str]]
) -> None:
    plain, _ = _seed_env(tmp_path, n_tasks=2)
    tasks = _tasks_of(plain)

    named = setup.hash_of(_sources(plain, src1=_INSTALL), tasks)

    assert named != setup.hash_of(_sources(plain, **other), tasks)


def test_the_hash_moves_where_the_time_a_command_is_given_moves(tmp_path: Path) -> None:
    plain, _ = _seed_env(tmp_path, n_tasks=2)
    tasks = _tasks_of(plain)
    ten = _config(plain, "src1")
    longer = replace(ten, setup=(SourceSetup("src1", _INSTALL, timedelta(minutes=11)),))

    assert setup.hash_of(ten, tasks) != setup.hash_of(longer, tasks)


def test_the_hash_is_the_same_however_the_sources_are_listed(tmp_path: Path) -> None:
    # Two sources the run's tasks are from, each with a command: the hash does not depend on
    # the order the config lists them in.
    plain, _ = _seed_env(tmp_path, n_tasks=2)
    _with_another_source(plain)
    tasks = _tasks_of(plain)
    assert sorted(one.source_id for one in tasks) == ["other", "other", "src1", "src1"]
    first = replace(
        plain,
        setup=(
            SourceSetup("src1", _INSTALL, SETUP_TIMEOUT),
            SourceSetup("other", ("make",), SETUP_TIMEOUT),
        ),
    )
    reversed_ = replace(plain, setup=tuple(reversed(first.setup)))

    assert setup.hash_of(first, tasks) == setup.hash_of(reversed_, tasks)


def test_a_command_kept_for_a_source_no_task_is_from_moves_no_hash(tmp_path: Path) -> None:
    plain, _ = _seed_env(tmp_path, n_tasks=2)
    tasks = _tasks_of(plain)
    named = _config(plain, "src1")
    with_another_kept = replace(
        named,
        setup=(*named.setup, SourceSetup("other/repo", ("make", "all"), SETUP_TIMEOUT)),
    )

    assert setup.hash_of(named, tasks) == setup.hash_of(with_another_kept, tasks)


# --- the store ----------------------------------------------------------------------------------


def _read(store: EvalStore, run_id: str) -> EvalRun:
    run = store.get_run(run_id)
    assert run is not None
    return run


def _made(store: EvalStore, run_id: str, **what: object) -> None:
    store.create_run(
        run_id=run_id,
        config_hash=_DIGEST,
        config_blob="{}",
        task_set_hash=_DIGEST,
        prompt_hash=_DIGEST,
        seed=11,
        sandbox_backend="docker",
        budget_json="{}",
        assay_version="0.1.0",
        **what,  # type: ignore[arg-type]
    )


def test_a_run_records_the_setup_hash_it_is_made_with_and_is_read_with_it_every_way(
    tmp_path: Path,
) -> None:
    held = "sha256:" + "d" * 64
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _made(store, "one", setup_hash=held)
        _made(store, "two", setup_hash="none")
        _made(store, "three")

        assert [run.setup_hash for run in store.list_runs()] == [None, "none", held]
        by_id = [_read(store, one) for one in ("one", "two", "three")]
        assert [run.setup_hash for run in by_id] == [held, "none", None]
        assert [store.run_status(one).run.setup_hash for one in ("one", "three")] == [
            held,
            None,
        ]


def test_a_run_stored_before_the_setup_was_recorded_loads_and_reads_unrecorded(
    tmp_path: Path,
) -> None:
    # A catalog of the sixteenth schema, holding a run, opens and is brought to the latest;
    # nothing is invented for the column that was not there to fill.
    old = tmp_path / "v16"
    old.mkdir()
    conn = sqlite3.connect(old / "catalog.sqlite")
    for _, script in migrations._migrations()[:16]:
        for stmt in script.split(";"):
            if stmt.strip():
                conn.execute(stmt)
    conn.execute("PRAGMA user_version = 16")
    conn.execute(
        "INSERT INTO eval_runs (run_id, created_at, finished_at, status, config_hash, "
        "config_blob, task_set_hash, prompt_hash, seed, sandbox_backend, budget_json, "
        "assay_version, config_hash_no_budget, token_cap_rule) VALUES ('run-old', "
        "'2026-12-10T00:00:00+00:00', NULL, 'running', 'h', 'h', 'h', 'h', 11, 'docker', '{}', "
        "'0.1.0', 'nb', NULL)"
    )
    conn.commit()
    conn.close()

    with FileCatalog(old) as cat:
        with cat.transaction() as opened:
            assert opened.execute("PRAGMA user_version").fetchone()[0] == 18
            assert [
                (row[1], row[2], row[3])
                for row in opened.execute("PRAGMA table_info(eval_runs)")
                if row[1] == "setup_hash"
            ] == [("setup_hash", "TEXT", 0)], "a column of text that may be empty"
        store = EvalStore(cat)
        by_id = store.get_run("run-old")
        (listed,) = store.list_runs()
        of_status = store.run_status("run-old").run
        assert by_id is not None

        # By every way a run is read, its setup is not recorded.
        assert [run.setup_hash for run in (by_id, listed, of_status)] == [None, None, None]


# --- a run --------------------------------------------------------------------------------------


def test_a_run_records_the_hash_of_the_setup_its_trials_run(tmp_path: Path) -> None:
    plain, trees = _seed_env(tmp_path, n_tasks=2)
    named = _config(plain, "src1")

    out = _run(named, trees, _passes(_TRIALS, setup=True))

    assert out.run_id is not None
    with FileCatalog(plain.catalog_path()) as cat:
        stored = EvalStore(cat).get_run(out.run_id)
    assert stored is not None and stored.setup_hash == setup.hash_of(named, _tasks_of(named))
    assert stored.setup_hash not in (None, "none")


def test_a_run_whose_config_names_no_command_records_none(tmp_path: Path) -> None:
    plain, trees = _seed_env(tmp_path, n_tasks=2)
    for cfg in (plain, _config(plain, "other/repo")):
        out = _run(cfg, trees, _passes(_TRIALS, setup=False))

        assert out.run_id is not None
        with FileCatalog(plain.catalog_path()) as cat:
            stored = EvalStore(cat).get_run(out.run_id)
        assert stored is not None and stored.setup_hash == "none"


def test_a_resume_keeps_the_setup_the_run_stored(tmp_path: Path) -> None:
    plain, trees = _seed_env(tmp_path, n_tasks=2)
    named = _sources(plain, src1=("make", "deps", "--offline"))

    first = _run(named, trees, _fails(_TRIALS))
    assert first.exit_code == 2 and first.run_id is not None
    # The config's setup is changed for the resume: it is refused as one that would decide
    # the run differently, and the run keeps what it stored.
    changed = _sources(plain, src1=("make", "all"))
    refused = _run(changed, trees, _passes(_TRIALS, setup=True), resume=first.run_id)
    assert (refused.exit_code, refused.status) == (1, "failed")

    again = _run(named, trees, _passes(_TRIALS, setup=True), resume=first.run_id)
    assert (again.exit_code, again.completed_trials) == (0, first.completed_trials)
    with FileCatalog(plain.catalog_path()) as cat:
        stored = EvalStore(cat).get_run(first.run_id)
    assert stored is not None and stored.setup_hash == setup.hash_of(named, _tasks_of(named))


def test_a_resume_of_a_run_that_recorded_no_setup_invents_none(tmp_path: Path) -> None:
    # A run made where each trial kept its setup and the run kept none of it. Resumed under
    # the config it was made with, its trials run the command again and keep that; the run
    # keeps what it stored, and none is invented for it.
    plain, trees = _seed_env(tmp_path, n_tasks=2)
    named = _sources(plain, src1=("make", "deps", "--offline"))
    first = _run(named, trees, _fails(_TRIALS))
    assert first.exit_code == 2 and first.run_id is not None
    with FileCatalog(plain.catalog_path()) as cat:
        with cat.transaction() as conn:
            conn.execute("UPDATE eval_runs SET setup_hash = NULL WHERE run_id = ?", (first.run_id,))

    again = _run(named, trees, _passes(_TRIALS, setup=True), resume=first.run_id)

    assert (again.exit_code, again.completed_trials) == (0, first.completed_trials)
    with FileCatalog(plain.catalog_path()) as cat:
        stored = EvalStore(cat).get_run(first.run_id)
        kept = EvalStore(cat).setup_records(first.run_id)
    assert stored is not None and stored.setup_hash is None
    # Every trial of the run ran the command again and kept that.
    assert len(kept) == first.planned_trials and all(one.seconds == 1.0 for one in kept)
