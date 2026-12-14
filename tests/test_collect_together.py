"""A source's candidates taken together, each on a thread of its own, end to end.

``concurrency.candidates_per_source`` says how many of a source's candidates are taken at
once. Over a real repository and a real catalog — whose one connection serves the thread
that opened it only — the candidates come out as they do one at a time: records, decisions
and watermark. Every write to the catalog and to the journal is made on the thread that
lists; the watermark moves over a candidate only once every candidate before it has
ended; and a run that crashes, is interrupted or loses its lease leaves the rest to the
next run.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from conftest import GitRepo
from test_collect_cli import fake_providers, source_entry, write_config
from test_collect_pipeline import History, good
from test_collect_side_by_side import ByTree

import assay.collect.registry as registry
from assay.catalog.store import FileCatalog
from assay.cli import main

PULLS = (1, 2, 3, 4)
TASK = "github:acme/payments-core:{}"
# Four candidates at once need four validators' worth of containers wherever the test runs.
TOGETHER = {"candidates_per_source": 4, "containers": 8}


def landed(git_repo: GitRepo, numbers: tuple[int, ...] = PULLS) -> History:
    """Pulls merged one after the other, each with one test that fails before its fix."""
    history = History(git_repo)
    for number in numbers:
        history.land(number)
    return history


def answers(numbers: tuple[int, ...] = PULLS) -> dict[int, list[tuple[int, str]]]:
    return {number: good(number) for number in numbers}


def test_candidates_are_taken_together_as_the_config_says(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo
) -> None:
    # Each candidate's smoke run waits until three others are going too: the source is
    # mined only if four candidates are in a worker's hands at once.
    history = landed(git_repo)
    waits = threading.Barrier(4, timeout=10)

    def together(pull: int, state: str, number: int) -> None:
        if state == "A":
            try:
                waits.wait()
            except threading.BrokenBarrierError:  # fewer than four are going at once
                pytest.fail("a source's candidates are not taken together", pytrace=False)

    runner = ByTree(answers(), gate=together)
    config = write_config(
        tmp_path, [source_entry("a", "acme/payments-core")], concurrency=dict(TOGETHER)
    )
    fake_providers(monkeypatch, {"a": history.source})
    monkeypatch.setattr(registry, "_RUNNER", lambda: runner)

    rc = main(["collect", "--config", str(config)])

    assert rc == 0
    with FileCatalog(tmp_path / "catalog") as catalog:
        assert catalog.known_task_ids("a") == tuple(TASK.format(number) for number in PULLS)
