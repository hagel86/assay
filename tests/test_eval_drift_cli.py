"""`assay eval drift`: one line per alert, then the notes, exit 0, or exit 1 where
`--fail-on-alert` asks and there is one; `--json` carries the same numbers; and `assay
eval report RUN` says the alerts of the run's own group."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
import yaml
from test_catalog_store import FakeClock
from test_eval_drift import FINGERPRINT, HASH, NOW, TASKS, _arm_run, _seed_catalog

from assay import cli
from assay.catalog.store import FileCatalog
from assay.eval.config import load_eval_config
from assay.eval.store import EvalArm, EvalStore
from assay.types import Outcome


@pytest.fixture
def dropper(tmp_path: Path) -> Path:
    """A catalog whose second run dropped seven of a kind against the first: one
    pass-rate alert, nothing else."""
    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = load_eval_config(tmp_path / "assay-eval.yaml")
        _arm_run(store, cat, config, "run-1", "arm-a", ["passed"] * 9 + ["failed"])
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "run-2", "arm-a", ["passed"] * 2 + ["failed"] * 8)
    return cat_dir


def _write_config(tmp_path: Path, cat_dir: Path) -> Path:
    held = tmp_path / "assay-eval.yaml"
    if not held.exists():
        held.write_text(
            yaml.safe_dump(
                {
                    "schema_version": 1,
                    "catalog": f"file://{cat_dir}",
                    "workdir": "/tmp/assay-drift-work",
                    "epochs": 1,
                    "stats": {"bootstrap": 50},
                    "budget": {"max_trials": 200, "max_wall_hours": 1},
                    "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/agent"]}},
                    "arms": [{"id": "arm-a", "harness": "fake", "model": "m1"}],
                }
            ),
            encoding="utf-8",
        )
    return held


def test_the_command_says_one_line_per_alert_then_the_notes(
    tmp_path: Path, dropper: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path = _write_config(tmp_path, dropper)
    code = cli.main(["eval", "drift", "--config", str(config_path)])
    out = capsys.readouterr()
    assert code == 0
    lines = out.out.splitlines()
    assert len(lines) == 1
    assert lines[0].startswith(
        "pass_rate_drift: run-2:arm-a drifted worse against run-1 by -70.0 points"
    )
    assert "adjusted p 0.0156" in lines[0]


def test_the_command_json_carries_the_same_numbers(
    tmp_path: Path, dropper: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import json

    config_path = _write_config(tmp_path, dropper)
    code = cli.main(["eval", "drift", "--config", str(config_path), "--json"])
    out = capsys.readouterr()
    assert code == 0
    carried = json.loads(out.out)
    assert carried["alerts"][0]["kind"] == "pass_rate_drift"
    assert carried["alerts"][0]["run_id"] == "run-2"
    assert carried["alerts"][0]["arm_id"] == "arm-a"
    assert carried["alerts"][0]["baseline_id"] == "run-1"
    assert carried["alerts"][0]["direction"] == "worse"
    assert carried["alerts"][0]["p"] == pytest.approx(2 / 128)
    assert carried["notes"] == []


def test_fail_on_alert_exits_one_while_there_is_one(
    tmp_path: Path, dropper: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path = _write_config(tmp_path, dropper)
    assert cli.main(["eval", "drift", "--config", str(config_path), "--fail-on-alert"]) == 1


def test_a_quiet_catalog_exits_zero_and_says_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = load_eval_config(tmp_path / "assay-eval.yaml")
        _arm_run(store, cat, config, "run-1", "arm-a", ["passed"] * 5 + ["failed"] * 5)
    config_path = _write_config(tmp_path, cat_dir)
    assert cli.main(["eval", "drift", "--config", str(config_path), "--json"]) == 0
    import json

    carried = json.loads(capsys.readouterr().out)
    assert carried == {"alerts": [], "notes": []}


def test_the_command_reads_only_the_runs_named(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = load_eval_config(tmp_path / "assay-eval.yaml")
        _arm_run(store, cat, config, "run-1", "arm-a", ["passed"] * 9 + ["failed"])
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "run-2", "arm-a", ["passed"] * 9 + ["failed"])
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "run-3", "arm-a", ["passed"] * 2 + ["failed"] * 8)
        clock.advance(timedelta(minutes=1))
        # a run nobody named, holding two broken trials of its ten: over the bound, so
        # were it read it would alert with or without a baseline
        _arm_run(store, cat, config, "broken", "arm-a", ["infra"] * 2 + ["passed"] * 8)
    config_path = _write_config(tmp_path, cat_dir)
    import json

    assert (
        cli.main(["eval", "drift", "--config", str(config_path), "--json", "--run", "run-3"]) == 0
    )
    carried = json.loads(capsys.readouterr().out)
    assert [one["run_id"] for one in carried["alerts"]] == ["run-3"]
    # run-2 was not named, but it stands in the chain: run-3 reads against it.
    assert carried["alerts"][0]["baseline_id"] == "run-2"


def test_a_run_nobody_stores_is_refused_at_exit_one(
    tmp_path: Path, dropper: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A scheduled job gating on alerts must not pass a name the store does not hold:
    one line says every name it does not hold and how many runs are stored, and the
    command exits 1."""
    config_path = _write_config(tmp_path, dropper)
    code = cli.main(
        [
            "eval",
            "drift",
            "--config",
            str(config_path),
            "--run",
            "no-such-run",
            "--run",
            "also-missing",
            "--fail-on-alert",
        ]
    )
    lines = capsys.readouterr().err.splitlines()
    assert code == 1
    assert len(lines) == 1
    assert lines[0] == (
        "assay: unknown run: 'no-such-run', 'also-missing'. The store holds 2 runs: run-1, run-2"
    )


def test_a_run_of_a_store_that_holds_none_is_refused_with_what_there_is(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A name the store does not hold, where the store holds nothing at all: the line
    says there is no run stored."""
    cat_dir = _seed_catalog(tmp_path)
    config_path = _write_config(tmp_path, cat_dir)
    assert cli.main(["eval", "drift", "--config", str(config_path), "--run", "no-such-run"]) == 1
    (line,) = capsys.readouterr().err.splitlines()
    assert line == "assay: unknown run: 'no-such-run'. The store holds no run"


def test_a_refusal_counts_the_one_run_the_store_holds(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A store of a single run: the count is said in the singular. Kills
    assay.eval.drift.x__runs_stored__mutmut_8, which makes every count a plural, and
    assay.eval.drift.x__runs_stored__mutmut_13, which makes the singular a word of
    x's."""
    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config_path = _write_config(tmp_path, cat_dir)
        config = load_eval_config(config_path)
        _arm_run(store, cat, config, "run-1", "arm-a", ["passed"] * 10)
    assert cli.main(["eval", "drift", "--config", str(config_path), "--run", "no-such-run"]) == 1
    (line,) = capsys.readouterr().err.splitlines()
    assert line == "assay: unknown run: 'no-such-run'. The store holds 1 run: run-1"


def test_a_set_aside_run_and_a_baseline_named_are_refused_at_exit_one(
    tmp_path: Path, dropper: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from test_eval_drift import _baseline_run

    config_path = _write_config(tmp_path, dropper)
    with FileCatalog(dropper) as cat:
        EvalStore(cat).supersede("run-1", reason="recorded twice", by="run-2")
    assert cli.main(["eval", "drift", "--config", str(config_path), "--run", "run-1"]) == 1
    (line,) = capsys.readouterr().err.splitlines()
    assert line == "assay: cannot read run 'run-1': it is superseded by run 'run-2'"

    with FileCatalog(dropper) as cat:
        EvalStore(cat).supersede("run-2", reason="recorded twice")
    assert cli.main(["eval", "drift", "--config", str(config_path), "--run", "run-2"]) == 1
    (line,) = capsys.readouterr().err.splitlines()
    assert line == "assay: cannot read run 'run-2': it is superseded"

    with FileCatalog(dropper, clock=FakeClock(NOW)) as cat:
        store = EvalStore(cat)
        _baseline_run(
            store, cat, load_eval_config(tmp_path / "assay-eval.yaml"), "person", ["passed"] * 10
        )
    assert cli.main(["eval", "drift", "--config", str(config_path), "--run", "person"]) == 1
    (line,) = capsys.readouterr().err.splitlines()
    assert "person" in line and "baseline" in line


def test_the_report_prints_the_alerts_of_the_runs_own_group(
    tmp_path: Path, dropper: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path = _write_config(tmp_path, dropper)
    assert cli.main(["eval", "report", "run-2", "--config", str(config_path)]) == 0
    said = capsys.readouterr().out
    assert "Alerts" in said
    assert "pass_rate_drift: run-2:arm-a drifted worse against run-1 by -70.0 points" in said
    # the section is the report's last, after the blank line a section follows by, and
    # reads the run the way the run was held
    assert "\n\nAlerts\n" in said
    assert said.rstrip("\n").endswith(
        "Alerts\npass_rate_drift: run-2:arm-a drifted worse against run-1 by -70.0 points"
        " (-90.0%, -40.0%), adjusted p 0.0156"
    )


def test_the_report_reads_the_draw_the_run_stored(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A pair whose runs drew the exact test once: the movement is no drift by the run's
    own draw, and the report says nothing of alerts."""
    import yaml
    from test_catalog_store import FakeClock
    from test_eval_drift import FINGERPRINT, HASH, NOW, _seed_catalog

    from assay.eval.store import EvalArm
    from assay.types import Outcome

    cat_dir = _seed_catalog(tmp_path)
    (tmp_path / "assay-eval.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "catalog": f"file://{cat_dir}",
                "workdir": "/tmp/assay-drift-work",
                "epochs": 1,
                "stats": {"bootstrap": 50},
                "budget": {"max_trials": 200, "max_wall_hours": 1},
                "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/agent"]}},
                "arms": [{"id": "arm-a", "harness": "fake", "model": "m1"}],
            }
        ),
        encoding="utf-8",
    )
    config_path = tmp_path / "assay-eval.yaml"
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = load_eval_config(config_path)
        blob = cat.put_blob(b'{"stats": {"permutations": 1}}')
        twenty = [
            *TASKS,
            *(f"github:acme/repo:{600 + number}" for number in range(10)),
        ]
        word = {"passed": Outcome.PASSED, "failed": Outcome.FAILED_TESTS}
        from assay.eval.types import prompt_hash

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
            for trial in planned:
                store.finish_trial(trial.trial_id, word[held[trial.task_id][trial.epoch]])
            store.set_run_status(run_id, "finished")
            clock.advance(timedelta(minutes=1))
    assert cli.main(["eval", "report", "drawn-2", "--config", str(config_path)]) == 0
    said = capsys.readouterr().out
    assert "no drift alert against run drawn-2" in said
    assert "pass_rate_drift" not in said


def test_the_report_of_a_run_with_no_baseline_says_nothing_of_drift(
    tmp_path: Path,
) -> None:
    """A run that stands first in its group holds no baseline to read against: no
    Alerts section at all, not even a word of no-drift."""
    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = load_eval_config(tmp_path / "assay-eval.yaml")
        _arm_run(store, cat, config, "run-1", "arm-a", ["passed"] * 9 + ["failed"])
    config_path = _write_config(tmp_path, cat_dir)
    import io

    from assay.eval.run import run_report

    held = io.StringIO()
    code = run_report(load_eval_config(config_path), "run-1", stream=held)
    said = held.getvalue()
    assert code == 0
    assert "Alerts" not in said


def test_the_report_of_a_tied_run_says_no_drift_alert(tmp_path: Path) -> None:
    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = load_eval_config(tmp_path / "assay-eval.yaml")
        _arm_run(store, cat, config, "run-1", "arm-a", ["passed"] * 9 + ["failed"])
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "run-2", "arm-a", ["passed"] * 9 + ["failed"])
    config_path = _write_config(tmp_path, cat_dir)
    import io

    from assay.eval.run import run_report

    held = io.StringIO()
    code = run_report(load_eval_config(config_path), "run-2", stream=held)
    said = held.getvalue()
    assert code == 0
    assert "no drift alert against run run-2" in said


def test_the_report_of_a_run_with_no_baseline_says_nothing_of_alerts(tmp_path: Path) -> None:
    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config = load_eval_config(tmp_path / "assay-eval.yaml")
        _arm_run(store, cat, config, "run-1", "arm-a", ["passed"] * 10)
    config_path = _write_config(tmp_path, cat_dir)
    import io

    from assay.eval.run import run_report

    held = io.StringIO()
    code = run_report(load_eval_config(config_path), "run-1", stream=held)
    said = held.getvalue()
    assert code == 0
    assert "Alerts" not in said


def test_a_hostile_stored_share_is_not_read_as_a_number(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A run whose stored config holds a four-hundred-digit exclusion share: the
    reading falls back to the config at hand and the command says the alert whole —
    it does not raise."""
    import json as json_module

    from test_catalog_store import FakeClock as D_Clock
    from test_eval_drift import NOW as D_NOW

    cat_dir = _seed_catalog(tmp_path)
    clock = D_Clock(D_NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config_path = _write_config(tmp_path, cat_dir)
        config = load_eval_config(config_path)
        blob = json_module.dumps({"stats": {"max_excluded_share": int("9" * 400)}}).encode()
        _arm_run(store, cat, config, "run-1", "arm-a", ["passed"] * 10)
        clock.advance(timedelta(minutes=1))
        _arm_run(store, cat, config, "run-2", "arm-a", ["infra"] * 5 + ["passed"] * 5, blob=blob)
    code = cli.main(["eval", "drift", "--config", str(config_path), "--json"])
    assert code == 0
    carried = json_module.loads(capsys.readouterr().out)
    assert [one["kind"] for one in carried["alerts"]] == [
        "infra_share_high",
        "infra_failure_drift",
    ]
    assert carried["notes"] == [
        {
            "run_id": "run-2",
            "arm_id": "arm-a",
            "baseline_id": "run-1",
            "said": (
                "run-2:arm-a: the config it stored holds max_excluded_share outside"
                " what a config may hold, so it is read by the config at hand"
            ),
        }
    ]


@pytest.mark.timeout(30)
def test_a_hostile_stored_draw_count_is_not_read_as_a_number(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A run whose stored config asks for a four-hundred-digit draw count: the reading
    falls back to the config at hand and the command answers whole. The pair's scores
    are fractions over twenty tasks, so the stored draw count is the one the reading
    would have used.

    Kills the defect the stored draw count carried: a count the config would refuse
    went to the permutation loop, which never returned."""
    import json as json_module

    from test_catalog_store import FakeClock as D_Clock
    from test_eval_drift import NOW as D_NOW

    from assay.eval.types import prompt_hash as prompt_hash_of

    cat_dir = _seed_catalog(tmp_path)
    clock = D_Clock(D_NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config_path = _write_config(tmp_path, cat_dir)
        config = load_eval_config(config_path)
        blob = json_module.dumps({"stats": {"permutations": int("9" * 400)}}).encode()
        twenty = [*TASKS, *(f"github:acme/repo:{600 + n}" for n in range(10))]
        store.create_run(
            run_id="run-1",
            config_hash=HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash=HASH,
            prompt_hash=prompt_hash_of(config.prompt),
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        store.add_arm(EvalArm("run-1", "arm-a", FINGERPRINT, "fake", "1.0", None, None, "m1", "{}"))
        planned0 = store.plan_trials(
            "run-1", [("arm-a", name, epoch) for name in twenty for epoch in range(2)]
        )
        for trial in planned0:
            store.finish_trial(trial.trial_id, Outcome.PASSED)
        store.set_run_status("run-1", "finished")
        clock.advance(timedelta(minutes=1))
        store.create_run(
            run_id="run-2",
            config_hash=HASH,
            config_blob=cat.put_blob(blob),
            task_set_hash=HASH,
            prompt_hash=prompt_hash_of(config.prompt),
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        store.add_arm(EvalArm("run-2", "arm-a", FINGERPRINT, "fake", "1.0", None, None, "m1", "{}"))
        planned = store.plan_trials(
            "run-2", [("arm-a", name, epoch) for name in twenty for epoch in range(2)]
        )
        for trial in planned:
            store.finish_trial(
                trial.trial_id,
                Outcome.PASSED if trial.epoch == 0 else Outcome.FAILED_TESTS,
            )
        store.set_run_status("run-2", "finished")
    code = cli.main(["eval", "drift", "--config", str(config_path), "--json"])
    assert code == 0
    carried = json_module.loads(capsys.readouterr().out)
    assert [one["run_id"] for one in carried["alerts"]] == ["run-2"]


def test_a_stored_block_says_only_the_settings_no_config_may_hold(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A stored block whose every setting is one a config may hold says nothing; one
    whose draw count alone is outside the bounds names it and it alone; one that holds
    two refused settings names both, in the order the reading reads them; and one whose
    resample count alone is over its cap names that. Kills the said line's mutants in
    assay.eval.report — the settings named under another word
    (x_stats_settings_said__mutmut_36 and _37 among them), and a separator the join
    never used."""
    import json as json_module

    from test_catalog_store import FakeClock as D_Clock
    from test_eval_drift import NOW as D_NOW

    cases = [
        (
            json_module.dumps(
                {"stats": {"max_excluded_share": 0.5, "bootstrap": 40, "permutations": 10**400}}
            ).encode(),
            [
                {
                    "run_id": "run-2",
                    "arm_id": "arm-a",
                    "baseline_id": "run-1",
                    "said": (
                        "run-2:arm-a: the config it stored holds permutations outside"
                        " what a config may hold, so it is read by the config at hand"
                    ),
                }
            ],
        ),
        (
            json_module.dumps(
                {"stats": {"max_excluded_share": 0.5, "bootstrap": 40, "permutations": 400}}
            ).encode(),
            [],
        ),
        (
            json_module.dumps(
                {"stats": {"max_excluded_share": 2.0, "permutations": 10**400}}
            ).encode(),
            [
                {
                    "run_id": "run-2",
                    "arm_id": "arm-a",
                    "baseline_id": "run-1",
                    "said": (
                        "run-2:arm-a: the config it stored holds max_excluded_share,"
                        " permutations outside what a config may hold, so it is read by"
                        " the config at hand"
                    ),
                }
            ],
        ),
        (
            json_module.dumps({"stats": {"bootstrap": 10001}}).encode(),
            [
                {
                    "run_id": "run-2",
                    "arm_id": "arm-a",
                    "baseline_id": "run-1",
                    "said": (
                        "run-2:arm-a: the config it stored holds bootstrap outside"
                        " what a config may hold, so it is read by the config at hand"
                    ),
                }
            ],
        ),
        # a share of exactly 1 is one a config may hold: the parser takes 0 and 1,
        # and the reading names nothing
        (json_module.dumps({"stats": {"max_excluded_share": 1}}).encode(), []),
    ]
    for number, (blob, wanted) in enumerate(cases):
        root = tmp_path / f"case-{number}"
        root.mkdir()
        cat_dir = _seed_catalog(root)
        clock = D_Clock(D_NOW)
        with FileCatalog(cat_dir, clock=clock) as cat:
            store = EvalStore(cat)
            config_path = _write_config(root, cat_dir)
            config = load_eval_config(config_path)
            _arm_run(store, cat, config, "run-1", "arm-a", ["passed"] * 10)
            clock.advance(timedelta(minutes=1))
            _arm_run(
                store, cat, config, "run-2", "arm-a", ["infra"] * 5 + ["passed"] * 5, blob=blob
            )
        assert cli.main(["eval", "drift", "--config", str(config_path), "--json"]) == 0
        carried = json_module.loads(capsys.readouterr().out)
        assert carried["notes"] == wanted


def test_a_refusal_names_the_bound_of_what_the_store_holds(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A store of more runs than the refusal names: the line says how many the store
    holds and the first five by name, and its length does not grow with the store —
    a store of ten thousand runs would refuse in a line of this width."""
    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config_path = _write_config(tmp_path, cat_dir)
        config = load_eval_config(config_path)
        for number in range(7):
            _arm_run(store, cat, config, f"kept-{number}", "arm-a", ["passed"] * 2)
            clock.advance(timedelta(minutes=1))
    assert cli.main(["eval", "drift", "--config", str(config_path), "--run", "no-such-run"]) == 1
    (line,) = capsys.readouterr().err.splitlines()
    assert line == (
        "assay: unknown run: 'no-such-run'. The store holds 7 runs:"
        " kept-0, kept-1, kept-2, kept-3, kept-4, ..."
    )
    assert len(line) < 200


def test_a_refusal_names_five_exactly_and_stops_the_ellipsis_there(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A store of five runs: the count is said and every name fits, with no ellipsis;
    a store of six: five names and the ellipsis. Kills
    assay.eval.drift.x__runs_stored__mutmut_11, which cuts the names at the fifth
    every time, and x__runs_stored__mutmut_12, which names a sixth."""
    cat_dir = _seed_catalog(tmp_path)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config_path = _write_config(tmp_path, cat_dir)
        config = load_eval_config(config_path)
        for number in range(5):
            _arm_run(store, cat, config, f"kept-{number}", "arm-a", ["passed"] * 2)
            clock.advance(timedelta(minutes=1))
    assert cli.main(["eval", "drift", "--config", str(config_path), "--run", "no-such-run"]) == 1
    (line,) = capsys.readouterr().err.splitlines()
    assert line == (
        "assay: unknown run: 'no-such-run'. The store holds 5 runs:"
        " kept-0, kept-1, kept-2, kept-3, kept-4"
    )
    six = tmp_path / "six"
    six.mkdir()
    cat_dir = _seed_catalog(six)
    clock = FakeClock(NOW)
    with FileCatalog(cat_dir, clock=clock) as cat:
        store = EvalStore(cat)
        config_path = _write_config(six, cat_dir)
        config = load_eval_config(config_path)
        for number in range(6):
            _arm_run(store, cat, config, f"kept-{number}", "arm-a", ["passed"] * 2)
            clock.advance(timedelta(minutes=1))
    assert cli.main(["eval", "drift", "--config", str(config_path), "--run", "no-such-run"]) == 1
    (line,) = capsys.readouterr().err.splitlines()
    assert line == (
        "assay: unknown run: 'no-such-run'. The store holds 6 runs:"
        " kept-0, kept-1, kept-2, kept-3, kept-4, ..."
    )
