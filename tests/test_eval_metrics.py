"""What the eval commands' reports do not carry, read off an arm's trials by the reports' own
rules: the agent time and the tokens of the finished trials."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from test_catalog_store import FakeClock
from test_edit_statement import NOW, TASK_ID
from test_web_app import OTHER
from test_web_eval_pages import make_run, make_trial, write_eval_config

from assay.catalog.errors import CatalogError
from assay.catalog.store import FileCatalog
from assay.eval.config import load_eval_config
from assay.eval.metrics import (
    Called,
    Counted,
    Side,
    Timed,
    called,
    split_tasks,
    timed,
    tokens,
    tool_calls,
    unmeasured_by,
)
from assay.eval.stats import task_scores
from assay.eval.store import EvalArm, EvalStore, EvalTrial
from assay.eval.types import EvalConfig, canonical_json
from assay.types import Outcome


def _trial(number: int, outcome: str | None = "passed", **kept: Any) -> EvalTrial:
    """A finished trial of arm ``a`` that ended in ``outcome``, holding what ``kept`` says; its
    status may be given among ``kept`` to make a trial that is not finished."""
    return EvalTrial(
        f"t{number}", "r", "a", f"x{number}", 0, kept.pop("status", "done"), outcome, **kept
    )


def test_timed_gives_each_mean_over_the_finished_trials_that_hold_a_value() -> None:
    """The agent time of an arm's trials: the mean over the finished trials that hold a value —
    an excluded outcome among them, as its report counts it — and the mean over those of them
    that passed; each counted beside the finished and the passed."""
    trials = [
        _trial(1, agent_wall_seconds=10.0),
        _trial(2, agent_wall_seconds=30.0),
        _trial(3, "infra_error", agent_wall_seconds=50.0),
        _trial(4, agent_wall_seconds=None),
        _trial(5, status="running", agent_wall_seconds=70.0),
        _trial(6, None, agent_wall_seconds=70.0),
    ]

    found = timed(trials)

    assert found == Timed(finished=4, n=3, all_mean=30.0, passed=3, p=2, passing_mean=20.0)


def test_a_mean_that_does_not_divide_whole_keeps_its_fraction() -> None:
    """A mean is a mean and not a count: three times of 10, 10 and 20 seconds make thirteen and
    a third, and five tokens over three trials make one and two thirds."""
    trials = [
        _trial(1, agent_wall_seconds=10.0, input_tokens=1, output_tokens=1),
        _trial(2, agent_wall_seconds=10.0, input_tokens=2, output_tokens=2),
        _trial(3, agent_wall_seconds=20.0, input_tokens=2, output_tokens=2),
    ]

    found, spent = timed(trials), tokens(trials)

    assert (found.all_mean, found.passing_mean) == (40 / 3, 40 / 3)
    assert (spent.mean_input, spent.mean_output) == (5 / 3, 5 / 3)


def test_timed_passing_mean_is_none_where_no_passing_trial_holds_a_value() -> None:
    found = timed([_trial(1, "failed_tests", agent_wall_seconds=10.0), _trial(2)])

    assert found == Timed(finished=2, n=1, all_mean=10.0, passed=1, p=0, passing_mean=None)


@pytest.mark.parametrize(
    ("trials", "finished", "passed"),
    [
        ([], 0, 0),
        ([_trial(1)], 1, 1),
        ([_trial(1, status="running", agent_wall_seconds=1.0)], 0, 0),
        ([_trial(1, None, agent_wall_seconds=1.0)], 0, 0),
    ],
    ids=["none", "no value", "unfinished", "no outcome"],
)
def test_timed_measures_nothing_where_no_finished_trial_holds_a_value(
    trials: list[EvalTrial], finished: int, passed: int
) -> None:
    found = timed(trials)

    assert found == Timed(
        finished=finished, n=0, all_mean=None, passed=passed, p=0, passing_mean=None
    )


def test_a_time_of_zero_is_a_measurement() -> None:
    found = timed([_trial(1, agent_wall_seconds=0.0)])

    assert found.n == 1 and found.all_mean == 0.0 and found.passing_mean == 0.0


def test_tokens_give_each_mean_over_the_measured_finished_trials() -> None:
    """A trial is measured where it is finished and holds both an input and an output count;
    the mean input and the mean output are over the measured trials, which are counted beside
    the finished."""
    trials = [
        _trial(1, input_tokens=100, output_tokens=40),
        _trial(2, "failed_tests", input_tokens=300, output_tokens=20),
        _trial(3, input_tokens=999),
        _trial(4, status="running", input_tokens=50, output_tokens=50),
        _trial(5, None, input_tokens=50, output_tokens=50),
    ]

    found = tokens(trials)

    assert found == Counted(finished=3, n=2, mean_input=200.0, mean_output=30.0)


@pytest.mark.parametrize(
    ("trials", "finished"),
    [
        ([], 0),
        ([_trial(1)], 1),
        ([_trial(1, input_tokens=5)], 1),
        ([_trial(1, output_tokens=5)], 1),
        ([_trial(1, status="running", input_tokens=5, output_tokens=5)], 0),
    ],
    ids=["none", "no count", "input only", "output only", "unfinished"],
)
def test_tokens_measure_nothing_where_no_finished_trial_is_measured(
    trials: list[EvalTrial], finished: int
) -> None:
    found = tokens(trials)

    assert found == Counted(finished=finished, n=0, mean_input=None, mean_output=None)


def test_a_count_of_zero_tokens_is_a_measurement() -> None:
    found = tokens([_trial(1, input_tokens=0, output_tokens=0)])

    assert found == Counted(finished=1, n=1, mean_input=0.0, mean_output=0.0)


# --- tool calls, counted off the transcripts a run kept -------------------------------------------

RUN = "calls-2026-12-06"
KEPT_FAILED_ONLY = "transcripts kept for failed trials only"
KEPT_NONE = "transcripts kept for none"


def _events(*kinds: str) -> str:
    """A transcript of one event of each of the ``kinds``, in order."""
    return "".join(
        json.dumps({"seq": number, "kind": kind, "text": "x"}) + "\n"
        for number, kind in enumerate(kinds, start=1)
    )


def _kept(store: EvalStore, trial: EvalTrial, transcript: str, *, cut: bool = False) -> None:
    store.put_artifact(trial.trial_id, "transcript", transcript.encode("utf-8"), truncated=cut)


@pytest.fixture
def stored(tmp_path: Path) -> Iterator[tuple[EvalStore, FileCatalog]]:
    """A store of one finished run with two arms, over the catalog's tasks, and its catalog."""
    write_eval_config(tmp_path)
    config = load_eval_config(tmp_path / "assay-eval.yaml")
    with FileCatalog(tmp_path / "catalog", clock=FakeClock(NOW)) as catalog:
        store = EvalStore(catalog)
        make_run(store, catalog, config, RUN, ("a", "b"), status="finished")
        yield store, catalog


def test_tool_calls_counts_tool_call_events(stored: tuple[EvalStore, FileCatalog]) -> None:
    store, catalog = stored
    trial = make_trial(store, RUN, "a", TASK_ID, Outcome.PASSED)
    _kept(store, trial, _events("message", "tool_call", "tool_result", "tool_call"))

    assert tool_calls(catalog, store, trial) == (2, False)


def test_transcript_without_tool_calls_is_zero(stored: tuple[EvalStore, FileCatalog]) -> None:
    """A trial whose agent called no tool made zero calls: a count, and not a missing one."""
    store, catalog = stored
    trial = make_trial(store, RUN, "a", TASK_ID, Outcome.PASSED)
    _kept(store, trial, _events("message", "tool_result"))

    assert tool_calls(catalog, store, trial) == (0, False)


def test_no_transcript_row_is_none_not_zero(stored: tuple[EvalStore, FileCatalog]) -> None:
    """A trial with no transcript kept has no count — it may have called no tool, or its events
    were never kept — and is never read as zero."""
    store, catalog = stored
    trial = make_trial(store, RUN, "a", TASK_ID, Outcome.PASSED)

    assert tool_calls(catalog, store, trial) == (None, False)


def test_a_transcript_that_cannot_be_read_is_no_count(
    stored: tuple[EvalStore, FileCatalog],
) -> None:
    store, catalog = stored
    trial = make_trial(store, RUN, "a", TASK_ID, Outcome.PASSED)
    _kept(store, trial, "this line is no event\n")

    assert tool_calls(catalog, store, trial) == (None, False)


def test_truncated_transcript_sets_the_lower_bound_flag(
    stored: tuple[EvalStore, FileCatalog],
) -> None:
    """A transcript the run cut holds fewer events than the agent made: what it counts is a
    lower bound, and the flag says so."""
    store, catalog = stored
    whole = make_trial(store, RUN, "a", TASK_ID, Outcome.PASSED)
    cut = make_trial(store, RUN, "a", OTHER, Outcome.PASSED)
    _kept(store, whole, _events("tool_call"))
    _kept(store, cut, _events("tool_call", "tool_call"), cut=True)

    assert tool_calls(catalog, store, whole) == (1, False)
    assert tool_calls(catalog, store, cut) == (2, True)


def _blob(store: EvalStore, catalog: FileCatalog, trial: EvalTrial) -> Path:
    """The file ``trial``'s transcript is stored as, in the catalog's blob store."""
    (kept,) = [one for one in store.artifacts(trial.trial_id) if one.kind == "transcript"]
    digest = kept.blob_ref.removeprefix("sha256:")
    return catalog.root / "blobs" / digest[:2] / digest


def test_a_transcript_whose_blob_is_gone_is_no_count(
    stored: tuple[EvalStore, FileCatalog],
) -> None:
    """A transcript whose blob is no longer stored gives no count: nothing is left to say
    what the agent called, so it is never read as zero."""
    store, catalog = stored
    trial = make_trial(store, RUN, "a", TASK_ID, Outcome.PASSED)
    _kept(store, trial, _events("tool_call"))
    _blob(store, catalog, trial).unlink()

    assert tool_calls(catalog, store, trial) == (None, False)


def test_a_transcript_whose_blob_is_corrupt_is_no_count(
    stored: tuple[EvalStore, FileCatalog],
) -> None:
    """A transcript whose stored bytes no longer hash to its ref is not trusted for a count."""
    store, catalog = stored
    trial = make_trial(store, RUN, "a", TASK_ID, Outcome.PASSED)
    _kept(store, trial, _events("tool_call"))
    _blob(store, catalog, trial).write_bytes(
        _events("tool_call", "tool_call", "tool_call").encode("utf-8")
    )

    assert tool_calls(catalog, store, trial) == (None, False)


def test_a_transcript_that_is_not_utf8_is_no_count(
    stored: tuple[EvalStore, FileCatalog],
) -> None:
    """A transcript stored as bytes that are not UTF-8 cannot be read for its events."""
    store, catalog = stored
    trial = make_trial(store, RUN, "a", TASK_ID, Outcome.PASSED)
    store.put_artifact(trial.trial_id, "transcript", b"\xff\xfe\x00tool_call")

    assert tool_calls(catalog, store, trial) == (None, False)


def test_a_transcript_the_catalog_fails_to_give_is_no_count(
    stored: tuple[EvalStore, FileCatalog], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A catalog that fails while giving the transcript costs that one trial its count, and
    would cost the page its figure for the arm and nothing else."""

    def failing(self: FileCatalog, ref: str) -> bytes:
        raise CatalogError("the catalog cannot be read")

    store, catalog = stored
    trial = make_trial(store, RUN, "a", TASK_ID, Outcome.PASSED)
    _kept(store, trial, _events("tool_call"))
    monkeypatch.setattr(FileCatalog, "get_blob", failing)

    assert tool_calls(catalog, store, trial) == (None, False)


def test_a_cut_transcript_that_cannot_be_read_makes_the_figures_no_lower_bound(
    stored: tuple[EvalStore, FileCatalog],
) -> None:
    """A cut transcript that cannot be read holds no count, so nothing of it stands under the
    arm's figures: alone it leaves the arm with no figure and no lower bound, and beside a
    whole transcript it leaves the figures whole. The cut is still said of the trial."""
    store, catalog = stored
    _kept(
        store,
        make_trial(store, RUN, "a", "github:acme/gone:0", Outcome.PASSED),
        _events("tool_call"),
    )
    _kept(
        store,
        make_trial(store, RUN, "a", "github:acme/gone:1", Outcome.PASSED),
        "this line is no event\n",
        cut=True,
    )
    by_task = {one.task_id: one for one in store.trials(RUN, arm_id="a")}
    whole, unreadable = by_task["github:acme/gone:0"], by_task["github:acme/gone:1"]

    assert tool_calls(catalog, store, unreadable) == (None, True)
    assert called(catalog, store, [unreadable]) == Called(1, 0, 1, None, None, False, None)
    assert called(catalog, store, [whole, unreadable]) == Called(2, 1, 1, 1.0, 1.0, False, None)


def _calls(store: EvalStore, counts: list[int | None]) -> list[EvalTrial]:
    """A trial of arm ``a`` for each count: a transcript of that many calls, none where the
    count is None."""
    made = []
    for number, count in enumerate(counts):
        trial = make_trial(store, RUN, "a", f"github:acme/gone:{number}", Outcome.PASSED)
        if count is not None:
            _kept(store, trial, _events(*["tool_call"] * count))
        made.append(trial)
    return made


def test_called_gives_the_mean_and_the_median_over_the_counted_trials_only(
    stored: tuple[EvalStore, FileCatalog],
) -> None:
    """Over an arm's finished trials: the mean and the median of the trials that hold a count,
    how many that is beside the finished, and how many finished trials hold none. A trial that
    never finished counts nowhere, whatever its transcript says."""
    store, catalog = stored
    _calls(store, [14, 2, 6, None])
    pending = store.plan_trials(RUN, [("a", "github:acme/gone:9", 0)])[0]
    _kept(store, pending, _events(*["tool_call"] * 9))

    found = called(catalog, store, store.trials(RUN, arm_id="a"))

    assert pending.status != "done"
    assert found == Called(
        finished=4, n=3, missing=1, mean=22 / 3, median=6.0, lower_bound=False, unmeasured=None
    )


def test_called_says_so_where_a_counted_trial_s_transcript_was_cut(
    stored: tuple[EvalStore, FileCatalog],
) -> None:
    store, catalog = stored
    _calls(store, [3, 5])
    _kept(
        store,
        make_trial(store, RUN, "a", "github:acme/gone:7", Outcome.PASSED),
        _events("tool_call"),
        cut=True,
    )

    found = called(catalog, store, store.trials(RUN, arm_id="a"))

    assert (found.n, found.lower_bound) == (3, True)


def test_called_of_an_arm_that_cannot_be_measured_says_why_and_figures_nothing(
    stored: tuple[EvalStore, FileCatalog],
) -> None:
    """Where the run kept no transcript a mean could stand on, the arm figures nothing: no
    mean, no count, and the reason; its finished trials are still counted, as no transcript."""
    store, catalog = stored
    _calls(store, [14, 2])

    found = called(catalog, store, store.trials(RUN, arm_id="a"), why=KEPT_FAILED_ONLY)

    assert found == Called(
        finished=2,
        n=0,
        missing=2,
        mean=None,
        median=None,
        lower_bound=False,
        unmeasured=KEPT_FAILED_ONLY,
    )


@pytest.fixture
def at_hand(tmp_path: Path) -> EvalConfig:
    """The config the app is given for the same run: every transcript kept, its one harness
    ``fake`` a cli adapter."""
    return load_eval_config(write_eval_config(tmp_path))


def test_failed_only_replay_store_is_not_measured_and_says_why(at_hand: EvalConfig) -> None:
    """A run that kept transcripts for failed trials only has no mean of tool calls: the
    passing trials', the most of them, were never kept."""
    arm = EvalArm(RUN, "a", "h", "fake", "1.0", None, None, "m", "{}")

    assert unmeasured_by({"replay": {"store": "failed"}}, arm, at_hand) == KEPT_FAILED_ONLY


def test_none_replay_store_is_not_measured_and_says_why(at_hand: EvalConfig) -> None:
    arm = EvalArm(RUN, "a", "h", "fake", "1.0", None, None, "m", "{}")

    assert unmeasured_by({"replay": {"store": "none"}}, arm, at_hand) == KEPT_NONE


def test_cli_adapter_arm_is_not_measured(at_hand: EvalConfig) -> None:
    """The cli adapter emits no events, so a transcript of its trials counts nothing."""
    arm = EvalArm(RUN, "a", "h", "scripted", "1.0", None, None, "m", "{}")
    config = {"harnesses": [{"name": "scripted", "adapter": "cli"}]}

    assert unmeasured_by(config, arm, at_hand) == "the cli adapter emits no events"


def test_an_arm_whose_run_kept_every_transcript_of_an_events_adapter_is_measured(
    at_hand: EvalConfig,
) -> None:
    """What the run stored is read before the config at hand, which keeps none here."""
    arm = EvalArm(RUN, "a", "h", "claude", "1.0", None, None, "m", "{}")
    config = {
        "replay": {"store": "all"},
        "harnesses": [{"name": "claude", "adapter": "claude_code"}],
    }

    assert (
        unmeasured_by(config, arm, replace(at_hand, replay=replace(at_hand.replay, store="none")))
        is None
    )


def test_what_the_stored_config_does_not_say_the_config_at_hand_does(at_hand: EvalConfig) -> None:
    """A run's stored config that cannot be read, or that says nothing of the arm's harness, is
    stood in for by the config the app was given: by its rule of what was kept, read first,
    and by its adapter."""
    arm = EvalArm(RUN, "a", "h", "fake", "1.0", None, None, "m", "{}")
    keeping_none = replace(at_hand, replay=replace(at_hand.replay, store="none"))

    assert unmeasured_by({}, arm, at_hand) == "the cli adapter emits no events"
    assert unmeasured_by({}, arm, keeping_none) == KEPT_NONE
    said = {"replay": {"store": "all"}, "harnesses": [{"name": "fake", "adapter": "claude_code"}]}
    assert unmeasured_by(said, arm, at_hand) is None


def test_called_gives_the_median_of_an_even_count_as_the_mean_of_the_middle_two(
    stored: tuple[EvalStore, FileCatalog],
) -> None:
    store, catalog = stored
    _calls(store, [14, 2, 100, 6])

    found = called(catalog, store, store.trials(RUN, arm_id="a"))

    assert (found.mean, found.median) == (30.5, 10.0)


def test_the_adapter_is_read_off_the_config_a_run_stores_as_it_stores_it(
    at_hand: EvalConfig,
) -> None:
    """A run stores its config as the app writes it, its harnesses a list of specs each named;
    the arm's adapter is read off that, as it is stored."""
    (script,) = at_hand.harnesses
    emitting = replace(at_hand, harnesses=(replace(script, adapter="claude_code"),))
    stored = json.loads(canonical_json(emitting))
    assert stored["harnesses"] == [
        {**json.loads(canonical_json(script)), "adapter": "claude_code"}
    ], "a list of specs, each named"
    arm = EvalArm(RUN, "a", "h", "fake", "1.0", None, None, "m", "{}")

    assert unmeasured_by(stored, arm, at_hand) is None
    both = replace(emitting, harnesses=(*emitting.harnesses, replace(script, name="scripted")))
    said = json.loads(canonical_json(both))
    off_hand = replace(at_hand, harnesses=(replace(script, adapter="claude_code"),))

    assert unmeasured_by(said, arm, off_hand) is None  # still the emitting one, by its own name
    scripted = EvalArm(RUN, "a", "h", "scripted", "1.0", None, None, "m", "{}")
    assert unmeasured_by(said, scripted, off_hand) == "the cli adapter emits no events"


# --- a task that scores between 0 and 1 ---------------------------------------------------------


def _of(trial: str, task: str, epoch: int, outcome: str | None, status: str = "done") -> EvalTrial:
    """A trial of arm ``a``: its id, its task, its epoch, how it ended and its status."""
    return EvalTrial(trial, "r", "a", task, epoch, status, outcome)


def test_split_tasks_give_each_task_that_scores_between_0_and_1_as_its_report_scores_it() -> None:
    """The tasks of an arm's trials whose score is neither 0 nor 1 — some of their valid trials
    passed and some failed — each with its passes over its valid trials, as a report scores a
    task: a finished trial that is not excluded is a valid one. A task every valid trial of
    which passed or failed alike is not among them, nor one with no valid trial."""
    trials = [
        _of("t1", "x", 0, "passed"),
        _of("t2", "x", 1, "passed"),
        _of("t3", "x", 2, "failed_tests"),  # two of three
        _of("t4", "y", 0, "passed"),
        _of("t5", "y", 1, "passed"),  # every one
        _of("t6", "z", 0, "failed_tests"),  # none
        _of("t7", "w", 0, "infra_error"),
        _of("t8", "w", 1, "grader_error"),  # no valid trial
        _of("t9", "v", 0, "passed"),
        _of("t10", "v", 1, None, status="running"),  # one valid trial, passed
    ]

    assert split_tasks(trials) == {"x": Side(2, 3)}
    assert split_tasks([]) == {}


@settings(max_examples=200)
@given(
    st.lists(
        st.tuples(
            st.sampled_from("xyz"),
            st.integers(0, 2),
            st.sampled_from([None, *(one.value for one in Outcome)]),
            st.sampled_from(["done", "running", "pending"]),
        ),
        max_size=14,
    )
)
def test_wilson_is_defined_exactly_where_no_task_is_split(
    trials: list[tuple[str, int, str | None, str]],
) -> None:
    """A law apart from the code, between what a page reads and what a report goes by: a
    report gives an arm a Wilson interval where every task of it scores 0 or 1, and the tasks
    ``split_tasks`` gives are exactly those that score between — so wherever the report has no
    interval for an arm with a task, there is a task here to name. Kills the mutants of
    ``split_tasks`` that take a trial the report leaves out, an excluded or an unfinished one,
    and that which leaves out a task the report's own rule splits."""
    stored = [
        _of(f"t{number}", task, epoch, outcome, status)
        for number, (task, epoch, outcome, status) in enumerate(trials)
    ]

    scores = task_scores(stored)

    assert bool(split_tasks(stored)) == any(one not in (0.0, 1.0) for one in scores.values())
    for task, side in split_tasks(stored).items():
        assert scores[task] == side.score
