"""What `assay eval compare`, `replay` and `report` hand the builders and print where.

The commands are driven over a real catalog of runs made directly on the store — no agent
runs, no Docker, no network — and each test pins one behaviour the mutation gate named:
the stream a comparison or a report is printed over, the `include_superseded` wish compare
hands on and its default, the too-few-arms refusal's exact words, the arm and epoch a
replay reads and the words it says for what is missing, the raw transcript `--json`
replays, and the baseline wish and the exact render the report prints.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from test_catalog_store import FakeClock

from assay.catalog.store import FileCatalog
from assay.eval.config import parse_eval_config
from assay.eval.report import build_report, render_text
from assay.eval.run import run_compare, run_replay, run_report
from assay.eval.store import EvalArm, EvalStore
from assay.eval.types import EvalConfig
from assay.types import Outcome

HASH = "sha256:" + "a" * 64
NOW = datetime(2026, 12, 19, 9, 0, tzinfo=UTC)
AT = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
TOO_FEW = "assay: compare needs two arms or more (--a RUN:ARM --b RUN:ARM)\n"
LINE = '{"seq": 1, "kind": "message", "text": "hi"}'


def _doc(cat_dir: Path) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "catalog": f"file://{cat_dir}",
        "workdir": "/tmp/assay-survivor-work",
        "epochs": 1,
        "budget": {"max_trials": 20, "max_wall_hours": 1},
        "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/agent"]}},
        "arms": [{"id": "arm-a", "harness": "fake", "model": "m1"}],
    }


def _cfg(cat_dir: Path) -> EvalConfig:
    return parse_eval_config(_doc(cat_dir))


def _new_run(
    store: EvalStore,
    cat: FileCatalog,
    run_id: str,
    *,
    backend: str = "docker",
    baseline_json: str | None = None,
    task_set: str = HASH,
) -> None:
    """A run of the store, still running, over the task set."""
    store.create_run(
        run_id=run_id,
        config_hash=HASH,
        config_blob=cat.put_blob(b"{}"),
        task_set_hash=task_set,
        prompt_hash=HASH,
        seed=11,
        sandbox_backend=backend,
        budget_json="{}",
        assay_version="0.1.0",
        baseline_json=baseline_json,
    )


def _passed_trial(store: EvalStore, run_id: str, arm_id: str, task: str, *, epoch: int = 0) -> str:
    """One arm, one finished trial that passed over the task at the epoch; its trial id."""
    (trial,) = store.plan_trials(run_id, [(arm_id, task, epoch)])
    store.finish_trial(trial.trial_id, Outcome.PASSED, agent_wall_seconds=5.0)
    return trial.trial_id


def _an_arm(store: EvalStore, run_id: str, arm_id: str, *, model: str = "m1") -> None:
    store.add_arm(EvalArm(run_id, arm_id, HASH, "fake", "1.0", None, None, model, "{}"))


def _finished(store: EvalStore, run_id: str) -> None:
    store.set_run_status(run_id, "finished")


def _seed_runs(tmp_path: Path, *run_ids: str) -> Path:
    """A catalog holding one finished run per id — one arm, one passed trial over t0."""
    cat_dir = tmp_path / "cat"
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        store = EvalStore(cat)
        for run_id in run_ids:
            _new_run(store, cat, run_id)
            _an_arm(store, run_id, "arm-a")
            _passed_trial(store, run_id, "arm-a", "t0")
            _finished(store, run_id)
    return cat_dir


def _a_baseline(store: EvalStore, cat: FileCatalog, run_id: str, *, task_set: str = HASH) -> None:
    """A finished human run that carries the record and holds t0, of the task set."""
    _new_run(
        store,
        cat,
        run_id,
        backend="human",
        task_set=task_set,
        baseline_json=json.dumps(
            {"label": "a person", "by": None, "at": NOW.isoformat(), "tasks": 1, "passed": 1}
        ),
    )
    store.add_arm(EvalArm(run_id, "human", HASH, "human", "", None, None, "human", "{}"))
    _passed_trial(store, run_id, "human", "t0")
    _finished(store, run_id)


# --- compare -------------------------------------------------------------------------------------


def test_compare_leaves_a_superseded_arm_out_until_asked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The default hands `compare` an `include_superseded` of False, so an arm of a set-aside
    run is refused naming the run that replaces it; asked for, the pair is compared and
    printed over the stream.

    Kills assay.eval.run.x_run_compare__mutmut_2 (the default flipped to True, so the
    refusal never comes), and x_run_compare__mutmut_53 with x_run_compare__mutmut_58 (the
    wish handed on as None, or not handed on at all, so an asked-for set-aside arm is
    refused all the same).
    """
    cat_dir = _seed_runs(tmp_path, "run-1", "run-2")
    with FileCatalog(cat_dir) as cat:
        EvalStore(cat).supersede("run-1", reason="replaced", by="run-2", at=AT)

    out = StringIO()
    assert run_compare(_cfg(cat_dir), ["run-1:arm-a", "run-2:arm-a"], stream=out) == 1
    said = capsys.readouterr()
    assert said.out == ""
    assert said.err == (
        "assay: cannot compare an arm of run 'run-1': it is superseded by run 'run-2'\n"
    )
    assert out.getvalue() == ""

    asked = StringIO()
    code = run_compare(
        _cfg(cat_dir), ["run-1:arm-a", "run-2:arm-a"], include_superseded=True, stream=asked
    )
    assert code == 0
    text = asked.getvalue()
    assert "compare: run-1:arm-a (a) vs run-2:arm-a (b)" in text
    assert "verdict: tie" in text


def test_compare_prints_over_the_stream_it_was_given(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A comparison goes to the stream, and nothing to the console.

    Kills assay.eval.run.x_run_compare__mutmut_5 (the stream read as if it were always
    None, so the comparison lands on the console and the stream stays empty).
    """
    cat_dir = _seed_runs(tmp_path, "run-1", "run-2")
    out = StringIO()

    assert run_compare(_cfg(cat_dir), ["run-1:arm-a", "run-2:arm-a"], stream=out) == 0

    assert capsys.readouterr().out == ""
    assert out.getvalue().startswith("compare: run-1:arm-a (a) vs run-2:arm-a (b)")
    assert "verdict: tie" in out.getvalue()


def test_compare_with_no_baseline_takes_two_arms(tmp_path: Path) -> None:
    """`--no-baseline` with exactly two arms compares them: the too-few-arms bound stands at
    two, not one and not three.

    Kills assay.eval.run.x_run_compare__mutmut_20 (the bound read as two or fewer) and
    x_run_compare__mutmut_21 (as fewer than three), each of which refuses this pair at
    exit 1 with nothing printed.
    """
    cat_dir = _seed_runs(tmp_path, "run-1", "run-2")
    out = StringIO()

    code = run_compare(_cfg(cat_dir), ["run-1:arm-a", "run-2:arm-a"], no_baseline=True, stream=out)

    assert code == 0
    assert "verdict: tie" in out.getvalue()


def test_compare_with_no_baseline_refuses_one_arm_in_those_words(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--no-baseline` with one arm is refused, the words on stderr and the console clean.

    Kills assay.eval.run.x_run_compare__mutmut_22 (the message printed as None),
    x_run_compare__mutmut_23 (printed to stdout), x_run_compare__mutmut_24 (an empty
    line), x_run_compare__mutmut_25 (stdout again), x_run_compare__mutmut_26 (the words
    wrapped in XX), x_run_compare__mutmut_27 (the flags lower cased) and
    x_run_compare__mutmut_28 (the whole line upper cased).
    """
    cat_dir = _seed_runs(tmp_path, "run-1")

    assert run_compare(_cfg(cat_dir), ["run-1:arm-a"], no_baseline=True) == 1

    said = capsys.readouterr()
    assert said.err == TOO_FEW
    assert said.out == ""


# --- replay --------------------------------------------------------------------------------------


def test_replay_reads_only_the_arm_it_was_asked_for(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A trial another arm holds is not the trial asked for: the command says the run has no
    trial of that arm for the task, at exit 1.

    Kills assay.eval.run.x_run_replay__mutmut_12 (the store read for every arm) and
    x_run_replay__mutmut_14 (the arm left out of the read), each of which replays the
    other arm's trial and exits 0.
    """
    cat_dir = tmp_path / "cat"
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        store = EvalStore(cat)
        _new_run(store, cat, "run-1")
        _an_arm(store, "run-1", "arm-a")
        _passed_trial(store, "run-1", "arm-a", "task-a")
        _an_arm(store, "run-1", "arm-b", model="m2")
        other = _passed_trial(store, "run-1", "arm-b", "task-b")
        store.put_artifact(other, "transcript", (LINE + "\n").encode("utf-8"))
        _finished(store, "run-1")
    config = _cfg(cat_dir)

    assert run_replay(config, "run-1", "task-b", "arm-a") == 1
    assert capsys.readouterr().err == (
        "assay: run run-1 has no trial of arm arm-a for task task-b\n"
    )


def test_replay_names_the_epochs_the_run_holds(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An epoch the run does not hold is refused naming the epochs it does, joined by a
    comma and a space.

    Kills assay.eval.run.x_run_replay__mutmut_35 (the epochs joined by XX, XX).
    """
    cat_dir = tmp_path / "cat"
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        store = EvalStore(cat)
        _new_run(store, cat, "run-1")
        _an_arm(store, "run-1", "arm-a")
        _passed_trial(store, "run-1", "arm-a", "task-a", epoch=0)
        _passed_trial(store, "run-1", "arm-a", "task-a", epoch=1)
        _finished(store, "run-1")
    config = _cfg(cat_dir)

    assert run_replay(config, "run-1", "task-a", "arm-a", epoch=5) == 1
    assert capsys.readouterr().err == (
        "assay: run run-1 has no trial of arm arm-a for task task-a at epoch 5."
        " Its epochs are: 0, 1\n"
    )


def test_replay_names_what_a_transcript_less_trial_kept(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without a transcript the command names what was kept instead: the one stream it
    holds, and `nothing` where it holds none at all.

    Kills assay.eval.run.x_run_replay__mutmut_54 (a stream read as any artifact of another
    kind, so the one kept stream is named as the other one) and
    x_run_replay__mutmut_60 with x_run_replay__mutmut_61 (the empty store's word spelled
    XXnothingXX, or NOTHING).
    """
    cat_dir = tmp_path / "cat"
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        store = EvalStore(cat)
        _new_run(store, cat, "run-1")
        _an_arm(store, "run-1", "arm-a")
        stdout_only = _passed_trial(store, "run-1", "arm-a", "task-a")
        store.put_artifact(stdout_only, "agent_stdout", b"hello\n")
        _passed_trial(store, "run-1", "arm-a", "task-b")
        _finished(store, "run-1")
    config = _cfg(cat_dir)

    assert run_replay(config, "run-1", "task-a", "arm-a") == 1
    said = capsys.readouterr()
    assert said.out == ""
    assert said.err.endswith("Stored for it: agent_stdout.\n"), said.err

    assert run_replay(config, "run-1", "task-b", "arm-a") == 1
    assert capsys.readouterr().err.endswith("Stored for it: nothing.\n")


def test_replay_json_prints_the_stored_lines_even_when_they_are_no_events(tmp_path: Path) -> None:
    """`--json` replays what was stored without reading it as events: a transcript that is
    no event log is printed raw all the same, at exit 0.

    Kills assay.eval.run.x_run_replay__mutmut_69 (the events decoded even for the json
    wish, so a bad transcript is refused instead of printed).
    """
    cat_dir = tmp_path / "cat"
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        store = EvalStore(cat)
        _new_run(store, cat, "run-1")
        _an_arm(store, "run-1", "arm-a")
        trial = _passed_trial(store, "run-1", "arm-a", "task-a")
        store.put_artifact(trial, "transcript", b"not an event\n")
        _finished(store, "run-1")
    out = StringIO()

    code = run_replay(_cfg(cat_dir), "run-1", "task-a", "arm-a", as_json=True, stream=out)

    assert code == 0
    assert out.getvalue() == "not an event\n"


def test_replay_json_ends_the_stored_text_with_one_newline(tmp_path: Path) -> None:
    """The stored transcript is printed exactly as it was stored, ended with one newline
    where it had none.

    Kills assay.eval.run.x_run_replay__mutmut_84 (the newline never added) and
    x_run_replay__mutmut_88 (XX added around it).
    """
    cat_dir = tmp_path / "cat"
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        store = EvalStore(cat)
        _new_run(store, cat, "run-1")
        _an_arm(store, "run-1", "arm-a")
        trial = _passed_trial(store, "run-1", "arm-a", "task-a")
        store.put_artifact(trial, "transcript", LINE.encode("utf-8"))
        _finished(store, "run-1")
    out = StringIO()

    code = run_replay(_cfg(cat_dir), "run-1", "task-a", "arm-a", as_json=True, stream=out)

    assert code == 0
    assert out.getvalue() == LINE + "\n"


# --- report --------------------------------------------------------------------------------------


def test_report_with_no_baseline_hands_the_wish_it_was_given(tmp_path: Path) -> None:
    """`--no-baseline` reaches `build_report` as False, so the scorecard asks for no
    baseline and holds no human cell, where the default would have stood in the newest
    baseline of the same task set.

    Kills assay.eval.run.x_run_report__mutmut_14 (the wish handed on as None) and
    x_run_report__mutmut_19 (the wish not handed on at all), each of which reads the
    default baseline over the run's own no-baseline wish.
    """
    cat_dir = _seed_runs(tmp_path, "agent-run")
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        _a_baseline(EvalStore(cat), cat, "person-1")
    out = StringIO()

    code = run_report(_cfg(cat_dir), "agent-run", baseline=False, as_json=True, stream=out)

    assert code == 0
    said = json.loads(out.getvalue())["scorecard"]
    assert said["asked"] is False
    assert said["baseline"] is None
    assert all(one["arm_id"] != "human" for one in said["suites"][0]["cells"])


def test_report_prints_the_render_ended_exactly_as_it_was_rendered(tmp_path: Path) -> None:
    """What the command prints is the render, ended as the render ends: one newline, no
    more, nothing extra.

    Kills assay.eval.run.x_run_report__mutmut_31 (the end handed as None, so print adds
    its own), x_run_report__mutmut_34 (the end dropped, the same), x_run_report__mutmut_36
    (the render's own newline never honoured, so a second is added),
    x_run_report__mutmut_38 (XXXX appended) and x_run_report__mutmut_40 (the render's
    ending never recognised, so a second newline is added).
    """
    cat_dir = _seed_runs(tmp_path, "run-1")
    with FileCatalog(cat_dir) as cat:
        expected = render_text(
            build_report(EvalStore(cat), "run-1", catalog=cat, config=_cfg(cat_dir))
        )
    out = StringIO()

    code = run_report(_cfg(cat_dir), "run-1", stream=out)

    assert code == 0
    assert expected.endswith("\n")
    assert not expected.endswith("\n\n")
    assert out.getvalue() == expected
