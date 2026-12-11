"""The view a decision is read as, the rules a kept run answers to, and an unstated detail.

``assay catalog show-decision`` and ``assay review show`` read a decision through
``decision_view``: the view names every field by the name a reader asks for, keeps a
run's log out of it until ``log`` is asked for, its JSON line names its keys in
alphabetical order, and a stored log is read as text even where its bytes are no UTF-8.
A ``DecisionRun`` refuses a state no candidate has, a run numbered from zero, an exit
code below zero, a negative size or cut, a size on a run that names no blob, and a blob
named by no digest — each with its message word for word. A pipeline stage that says
only its code stores its decision with an empty detail.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from conftest import GitRepo
from test_catalog_record_rules import decision, exact
from test_collect_pipeline import Clock, History, decision_of, good, run_once

from assay.catalog.decisions import decision_view, print_decision
from assay.catalog.records import DecisionRun
from assay.catalog.store import FileCatalog
from assay.testing.fake_testrunner import FakeTestRunner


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


# --- the view a reader of a decision is given -----------------------------------------------------


def test_a_view_asked_without_log_keeps_the_log_out_of_its_runs(catalog: FileCatalog) -> None:
    # The log is added to a run's fields only when it was asked for: a plain view carries
    # what the run is, and no log key at all.
    ref = catalog.put_blob(b"printed\n")

    view = decision_view(catalog, decision(runs=(DecisionRun("B", 1, 1, ref=ref, size=8),)))

    runs = view["runs"]
    assert isinstance(runs, list), runs
    assert runs == [{"state": "B", "run": 1, "exit_code": 1, "ref": ref, "size": 8, "cut": 0}], runs


def test_the_view_names_every_field_of_the_decision_its_reader_is_given(
    catalog: FileCatalog,
) -> None:
    view = decision_view(catalog, decision())

    assert view == {
        "task_id": "github:acme/payments-core:4822",
        "source_id": "payments-core",
        "outcome": "skipped",
        "code": "no_statement",
        "stage": "validate",
        "duplicate_of": None,
        "collector_version": "0.1.0",
        "config_hash": "sha256:" + "aa02" * 16,
        "decided_at": "2026-11-17T06:00:00+00:00",
        "detail": "",
        "runs": [],
    }, view


def test_a_log_whose_bytes_are_no_utf8_is_read_with_the_bad_bytes_replaced(
    catalog: FileCatalog,
) -> None:
    # A broken setup can print bytes that are no UTF-8: the log a reader is shown reads
    # on, each bad byte replaced, where a strict read would give up.
    ref = catalog.put_blob(b"a broken \xff byte\n")
    kept = DecisionRun("C", 1, None, ref=ref, size=16)

    view = decision_view(catalog, decision(runs=(kept,)), log=True)

    runs = view["runs"]
    assert isinstance(runs, list), runs
    first = runs[0]
    assert isinstance(first, dict), first
    assert first["log"] == "a broken \ufffd byte\n", first["log"]


def test_print_decision_prints_the_view_as_one_json_line_whose_keys_are_sorted(
    catalog: FileCatalog, capsys: pytest.CaptureFixture[str]
) -> None:
    print_decision(decision_view(catalog, decision()), as_json=True, log=False)

    printed = capsys.readouterr().out
    digest = "sha256:" + "aa02" * 16
    assert printed == (
        '{"code": "no_statement", "collector_version": "0.1.0",'
        f' "config_hash": "{digest}",'
        ' "decided_at": "2026-11-17T06:00:00+00:00", "detail": "", "duplicate_of": null,'
        ' "outcome": "skipped", "runs": [], "source_id": "payments-core",'
        ' "stage": "validate", "task_id": "github:acme/payments-core:4822"}\n'
    ), printed


# --- the rules a kept run is held to --------------------------------------------------------------


def test_a_run_is_of_a_state_a_candidate_has() -> None:
    with pytest.raises(
        ValueError, match=exact("DecisionRun.state must be one of 'A', 'B', 'C', got 'D'")
    ):
        DecisionRun("D", 1, 0)


def test_a_run_is_numbered_from_one() -> None:
    with pytest.raises(ValueError, match=exact("DecisionRun.run must be > 0, got 0")):
        DecisionRun("A", 0, 0)


def test_a_run_s_exit_code_is_none_or_zero_or_more() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "DecisionRun.exit_code must be None (the runner raised) or an exit code,"
            " 0 or more, got -1"
        ),
    ):
        DecisionRun("B", 1, -1)


def test_a_run_s_size_is_not_negative() -> None:
    with pytest.raises(ValueError, match=exact("DecisionRun.size must be >= 0, got -1")):
        DecisionRun("A", 1, 0, size=-1)


def test_a_run_s_cut_is_not_negative() -> None:
    with pytest.raises(ValueError, match=exact("DecisionRun.cut must be >= 0, got -1")):
        DecisionRun("A", 1, 0, cut=-1)


def test_a_run_that_names_no_blob_keeps_no_size() -> None:
    with pytest.raises(
        ValueError, match=exact("DecisionRun.size must be 0 when no blob is named, got 6")
    ):
        DecisionRun("A", 1, 0, size=6)


def test_a_run_names_its_blob_by_digest() -> None:
    with pytest.raises(
        ValueError,
        match=exact(
            "DecisionRun.ref must be a sha256:<64 hex digits> reference, got 'the log blob'"
        ),
    ):
        DecisionRun("A", 1, 0, ref="the log blob", size=10)


def test_a_run_that_names_its_blob_by_its_digest_is_accepted() -> None:
    ref = "sha256:" + "41ab" * 16

    kept = DecisionRun("B", 2, 137, ref=ref, size=11, cut=3)

    assert (kept.ref, kept.size, kept.cut) == (ref, 11, 3)


def test_a_run_whose_runner_raised_is_accepted() -> None:
    assert DecisionRun("C", 3, None).exit_code is None


# --- what a stage that says only its code stores --------------------------------------------------


def test_a_gate_skip_is_stored_with_no_detail(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    # A stage with no reason beyond its code calls decide with no detail: what is stored
    # is an empty detail, as the plain reading and the JSON both show.
    history.land(1)
    history.land(2, {"src/only.py": "X = 2\n"})

    result = run_once(history, catalog, FakeTestRunner(good(1)), tmp_path)

    assert result.records == ("github:acme/payments-core:1",), result
    skipped = decision_of(catalog, 2)
    assert (skipped.outcome, skipped.code, skipped.stage) == (
        "skipped",
        "no_test_change",
        "gate",
    ), skipped
    assert skipped.detail == "", skipped.detail
