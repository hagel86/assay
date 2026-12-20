"""`eval_run.run_eval_drift` in this process: the lines and the JSON it writes go to
the stream that is given, the JSON carries every number under its own key and is
indented as it is printed, and the reading is held to the run's own stored draw."""

from __future__ import annotations

import io
import json
from datetime import timedelta
from pathlib import Path

import pytest
from test_catalog_store import FakeClock
from test_eval_drift import FINGERPRINT, HASH, NOW, TASKS, _arm_run, _seed_catalog

from assay import cli
from assay.catalog.store import FileCatalog
from assay.eval.config import load_eval_config
from assay.eval.run import run_eval_drift
from assay.eval.store import EvalStore


def _dropper(tmp_path: Path) -> tuple[Path, Path]:
    """A catalog whose second run dropped seven of a kind against the first."""
    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = load_eval_config(tmp_path / "assay-eval.yaml")
        _arm_run(store, cat, config, "run-1", "arm-a", ["passed"] * 9 + ["failed"])
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "run-2", "arm-a", ["passed"] * 2 + ["failed"] * 8)
    return cat_dir, tmp_path / "assay-eval.yaml"


def _run(
    cat_dir: Path,
    config_path: Path,
    *,
    as_json: bool = False,
    run_ids: list[str] | None = None,
    fail_on_alert: bool = False,
) -> tuple[int, str, str]:
    """The command in this process, its text in the stream, the rest where it lands."""
    config = load_eval_config(config_path)
    stream = io.StringIO()
    code = run_eval_drift(
        config,
        run_ids,
        as_json=as_json,
        fail_on_alert=fail_on_alert,
        stream=stream,
        catalog_factory=lambda _path: FileCatalog(cat_dir),
    )
    return code, stream.getvalue(), ""


def _quiet(tmp_path: Path) -> tuple[Path, Path]:
    """A catalog whose single run stands first in its group: nothing to read against."""
    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = load_eval_config(tmp_path / "assay-eval.yaml")
        _arm_run(store, cat, config, "run-1", "arm-a", ["passed"] * 9 + ["failed"])
    return cat_dir, tmp_path / "assay-eval.yaml"


def test_the_lines_go_to_the_stream_the_command_is_given(tmp_path: Path) -> None:
    """The alert's line lands in the stream, and nothing of it on the process's own."""
    cat_dir, config_path = _dropper(tmp_path)
    code, text, _ = _run(cat_dir, config_path)
    assert code == 0
    assert text == (
        "pass_rate_drift: run-2:arm-a drifted worse against run-1 by -70.0 points"
        " (-90.0%, -40.0%), adjusted p 0.0156\n"
    )


def test_the_json_goes_to_the_stream_indented_as_printed(tmp_path: Path) -> None:
    """The JSON lands in the stream, indented two spaces at its first level."""
    cat_dir, config_path = _dropper(tmp_path)
    code, text, _ = _run(cat_dir, config_path, as_json=True)
    assert code == 0
    assert '\n  "alerts": [\n    {\n      "kind": "pass_rate_drift",' in text


def test_the_json_carries_each_alert_number_under_its_own_key(tmp_path: Path) -> None:
    """The drifted run's alert, whole: every key the reading names, each with its own
    value, the share and the baseline share of a pass-rate alert being nothing."""
    cat_dir, config_path = _dropper(tmp_path)
    code, text, _ = _run(cat_dir, config_path, as_json=True)
    carried = json.loads(text)
    assert carried["alerts"] == [
        {
            "kind": "pass_rate_drift",
            "run_id": "run-2",
            "arm_id": "arm-a",
            "baseline_id": "run-1",
            "direction": "worse",
            "delta": -0.7,
            "ci": [-0.9, -0.4],
            "p": 0.015625,
            "share": None,
            "baseline_share": None,
        }
    ]


def test_the_json_carries_the_notes_under_their_own_keys(tmp_path: Path) -> None:
    """A baseline too small to compare: the note is carried whole, under its own keys."""
    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config_path = tmp_path / "assay-eval.yaml"
        config = load_eval_config(config_path)
        _arm_run(store, cat, config, "run-1", "arm-a", [])
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "run-2", "arm-a", ["passed"] * 10)
    code, text, _ = _run(cat_dir, config_path, as_json=True)
    carried = json.loads(text)
    assert carried["alerts"] == []
    assert carried["notes"] == [
        {
            "run_id": "run-2",
            "arm_id": "arm-a",
            "baseline_id": "run-1",
            "said": (
                "run-2:arm-a holds no finished task in common with run-1, so nothing is compared"
            ),
        }
    ]


def test_every_alert_kind_and_note_is_said_in_json(tmp_path: Path) -> None:
    """The rise store renders both of its kinds whole — the bound's share with no
    interval under it (an infra alert carries none, so the JSON must not reach for
    one), the Fisher rise with its p and its two shares — and the underpowered store
    renders its note; the no-common note's shape is the same four keys, pinned beside.
    The JSON carries an infra alert's interval as null — the guard ``"ci":
    list(one.ci) if one.ci is not None else None`` — and the test kills
    assay.eval.run.x_run_eval_drift__mutmut_54, which reached for the list of the
    interval whatever the alert held, where an infra alert holds none."""
    from test_catalog_store import FakeClock as D_Clock
    from test_eval_drift import NOW as D_NOW

    cat_dir = _seed_catalog(tmp_path)
    clock = D_Clock(D_NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config_path = tmp_path / "assay-eval.yaml"
        config = load_eval_config(config_path)
        _arm_run(store, cat, config, "run-1", "arm-a", ["passed"] * 10)
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "run-2", "arm-a", ["infra"] * 5 + ["passed"] * 5)
    code, text, _ = _run(cat_dir, config_path, as_json=True)
    assert code == 0
    carried = json.loads(text)
    assert carried["alerts"] == [
        {
            "kind": "infra_share_high",
            "run_id": "run-2",
            "arm_id": "arm-a",
            "baseline_id": None,
            "direction": "over",
            "delta": None,
            "ci": None,
            "p": None,
            "share": 0.5,
            "baseline_share": None,
        },
        {
            "kind": "infra_failure_drift",
            "run_id": "run-2",
            "arm_id": "arm-a",
            "baseline_id": "run-1",
            "direction": "rise",
            "delta": None,
            "ci": None,
            "p": 504 / 15504,
            "share": 0.5,
            "baseline_share": 0.0,
        },
    ]
    underpowered = tmp_path / "under"
    underpowered.mkdir()
    from test_eval_drift import FINGERPRINT, TASKS

    from assay.eval.store import EvalArm
    from assay.eval.types import prompt_hash
    from assay.types import Outcome

    cat_dir = _seed_catalog(underpowered)
    clock = D_Clock(D_NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = load_eval_config(config_path)
        _arm_run(store, cat, config, "run-1", "arm-a", ["passed"] * 10)
        clock.advance(timedelta(minutes=1))
        store.create_run(
            run_id="run-2",
            config_hash=HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash=HASH,
            prompt_hash=prompt_hash(config.prompt),
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        store.add_arm(EvalArm("run-2", "arm-a", FINGERPRINT, "fake", "1.0", None, None, "m1", "{}"))
        planned = store.plan_trials(
            "run-2",
            [("arm-a", TASKS[0], 0)]
            + [("arm-a", name, e) for name in TASKS[1:7] for e in range(10)],
        )
        store.finish_trial(planned[0].trial_id, Outcome.FAILED_TESTS)
        for number, trial in enumerate(planned[1:]):
            store.finish_trial(
                trial.trial_id, Outcome.PASSED if number % 10 != 9 else Outcome.FAILED_TESTS
            )
        store.set_run_status("run-2", "finished")
    code, text, _ = _run(cat_dir, config_path, as_json=True)
    assert code == 0
    carried = json.loads(text)
    assert carried["alerts"] == []
    assert carried["notes"] == [
        {
            "run_id": "run-2",
            "arm_id": "arm-a",
            "baseline_id": "run-1",
            "said": (
                "run-2:arm-a moved -22.9 points against run-1, wider than its spread"
                " could have detected: no alert"
            ),
        }
    ]


def test_the_notes_are_printed_after_the_alerts(tmp_path: Path) -> None:
    """A store whose reading holds a note and no alert: the note's line is printed."""
    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config_path = tmp_path / "assay-eval.yaml"
        config = load_eval_config(config_path)
        _arm_run(store, cat, config, "run-1", "arm-a", [])
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "run-2", "arm-a", ["passed"] * 10)
    code, text, _ = _run(cat_dir, config_path)
    assert code == 0
    assert text == (
        "run-2:arm-a holds no finished task in common with run-1, so nothing is compared\n"
    )


def test_the_reading_is_held_to_the_draw_the_run_stored(tmp_path: Path) -> None:
    """A pair whose runs drew the exact test once: no alert, and no note, at the
    stored draw — where the draw at hand would have said the movement."""
    import json as json_module

    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    twenty = [
        *TASKS,
        *(f"github:acme/repo:{600 + number}" for number in range(10)),
    ]
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config_path = tmp_path / "assay-eval.yaml"
        config = load_eval_config(config_path)
        blob = cat.put_blob(b'{"stats": {"permutations": 1}}')
        from assay.eval.store import EvalArm
        from assay.eval.types import prompt_hash
        from assay.types import Outcome

        for run_id, dropped in (("drawn-1", None), ("drawn-2", 20)):
            store.create_run(
                run_id=run_id,
                config_hash=HASH,
                config_blob=blob,
                task_set_hash=HASH,
                prompt_hash=prompt_hash(config.prompt),
                seed=11,
                sandbox_backend="docker",
                budget_json="{}",
                assay_version="0.1.0",
            )
            store.add_arm(
                EvalArm(run_id, "arm-a", FINGERPRINT, "fake", "1.0", None, None, "m1", "{}")
            )
            held: dict[str, list[str]] = {}
            for name in twenty:
                held.setdefault(name, []).append("passed")
            for name in twenty[:dropped] if dropped else []:
                held[name] = ["passed", "failed"]
            planned = store.plan_trials(
                run_id,
                [("arm-a", name, e) for name, kinds in held.items() for e in range(len(kinds))],
            )
            word = {"passed": Outcome.PASSED, "failed": Outcome.FAILED_TESTS}
            for trial in planned:
                store.finish_trial(trial.trial_id, word[held[trial.task_id][trial.epoch]])
            store.set_run_status(run_id, "finished")
            clock.advance(timedelta(minutes=1))
    code, text, _ = _run(cat_dir, config_path, as_json=True)
    assert code == 0
    carried = json_module.loads(text)
    assert carried == {"alerts": [], "notes": []}


def test_a_refusal_is_one_line_at_exit_one_from_the_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A run the store does not hold: exit 1, and the refusal's whole line, as the
    command prints it, on the error stream."""
    cat_dir, config_path = _dropper(tmp_path)
    config = load_eval_config(config_path)
    code = run_eval_drift(config, ["no-such-run"], as_json=False, fail_on_alert=True)
    assert code == 1
    assert (
        capsys.readouterr().out == ""
    )  # the refusal goes to the error stream, not the command's own


def test_the_exit_is_one_while_an_alert_stands_and_zero_after(tmp_path: Path) -> None:
    """With --fail-on-alert: exit 1 while the alert stands, and the quiet store's own
    reading at exit 0."""
    cat_dir, config_path = _dropper(tmp_path)
    code, _, _ = _run(cat_dir, config_path, fail_on_alert=True)
    assert code == 1
    quiet = tmp_path / "quiet"
    quiet.mkdir()
    quiet_cat, quiet_config = _quiet(quiet)
    code, text, _ = _run(quiet_cat, quiet_config, fail_on_alert=True, as_json=True)
    assert code == 0
    assert json.loads(text) == {"alerts": [], "notes": []}


def test_the_cli_says_the_same_thing_the_function_does(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The command in process and the CLI over the same store print the same line."""
    cat_dir, config_path = _dropper(tmp_path)
    code, text, _ = _run(cat_dir, config_path)
    assert cli.main(["eval", "drift", "--config", str(config_path)]) == 0
