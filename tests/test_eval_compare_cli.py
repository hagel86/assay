"""Acceptance tests for EV13 (2 of 2): the assay eval compare command."""

from __future__ import annotations

import io
import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
import yaml

from assay import cli
from assay.catalog.store import FileCatalog
from assay.eval.compare import ComparisonSet, compare, render_json, render_text
from assay.eval.config import parse_eval_config
from assay.eval.run import run_compare
from assay.eval.store import EvalArm, EvalStore
from assay.eval.types import EvalConfig
from assay.types import Outcome

_HASH = "sha256:" + "a" * 64
_OTHER_HASH = "sha256:" + "b" * 64
_P, _F, _X = Outcome.PASSED, Outcome.FAILED_TESTS, Outcome.INFRA_ERROR

# Arms of one run of sixty tasks, as the outcomes of t0, t1, ...
_ARMS = {
    "zero": [_F] * 60,
    # Against zero: a 66.7-point gap, p near 0, MDE 30.2 points: better.
    "clear": [_P] * 40 + [_F] * 20,
    # Against zero: a 10-point gap with raw p = 0.03125.
    "small": [_P] * 6 + [_F] * 54,
    # Against zero: raw p = 0.25.
    "three": [_P] * 3 + [_F] * 57,
    "two": [_P] * 2 + [_F] * 58,
    # Against two: two to six, a 6.7-point gap under a 13.1-point MDE.
    "six": [_F] * 2 + [_P] * 6 + [_F] * 52,
}

_Runs = Mapping[str, Mapping[str, Sequence[Outcome | None]] | tuple[Any, Mapping[str, Any]]]


def _doc(cat_dir: Path) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "catalog": f"file://{cat_dir}",
        "workdir": str(cat_dir.parent / "work"),
        "epochs": 1,
        "budget": {"max_trials": 500, "max_wall_hours": 1},
        "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/a"]}},
        "arms": [{"id": "a", "harness": "fake", "model": "m-a"}],
    }


def _cfg(cat_dir: Path) -> EvalConfig:
    return parse_eval_config(_doc(cat_dir))


def _seed(tmp_path: Path, runs: _Runs) -> Path:
    """A catalog holding one run per entry of ``runs``; returns its directory.

    ``runs[run][arm]`` gives that arm one finished trial per entry, over ``t0``,
    ``t1``, ... in order (``None`` leaves the trial pending). An entry that is a
    tuple carries its own run options (``status``, ``task_set_hash``, ``prompt_hash``).
    """
    cat_dir = tmp_path / "cat"
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        for run_id, entry in runs.items():
            arms, options = entry if isinstance(entry, tuple) else (entry, {})
            what: dict[str, Any] = {
                "status": "finished",
                "task_set_hash": _HASH,
                "prompt_hash": _HASH,
                **options,
            }
            store.create_run(
                run_id=run_id,
                config_hash=_HASH,
                config_blob="{}",
                task_set_hash=what["task_set_hash"],
                prompt_hash=what["prompt_hash"],
                seed=11,
                sandbox_backend="docker",
                budget_json="{}",
                assay_version="0.1.0",
            )
            for arm_id, outcomes in arms.items():
                store.add_arm(
                    EvalArm(run_id, arm_id, _HASH, "fake", "1.0", None, None, f"m-{arm_id}", "{}")
                )
                items = [(arm_id, f"t{i}", 0) for i in range(len(outcomes))]
                for trial, outcome in zip(store.plan_trials(run_id, items), outcomes, strict=True):
                    if outcome is not None:
                        store.finish_trial(trial.trial_id, outcome, agent_wall_seconds=5.0)
            store.set_run_status(run_id, what["status"])
    return cat_dir


def _result(cat_dir: Path, *refs: str) -> ComparisonSet:
    with FileCatalog(cat_dir) as cat:
        return compare(EvalStore(cat), *refs, catalog=cat, config=_cfg(cat_dir))


def test_a_verdict_names_the_side_and_the_arm(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, {"run-1": _ARMS})
    text = render_text(_result(cat_dir, "run-1:zero", "run-1:clear"))
    assert "compare: run-1:zero (a) vs run-1:clear (b)" in text
    assert "tasks valid in both: 60" in text
    assert "dropped from a (0): none" in text
    assert "dropped from b (0): none" in text
    assert "pass@1 on the 60 tasks valid in both: a=0.0%  b=66.7%" in text
    assert (
        "b (a passed, b failed)=0  c (b passed, a failed)=40  both passed=0"
        "  both failed=20  discordance=66.7%" in text
    )
    assert "delta = mean(s_b - s_a) = +66.7 points" in text
    assert "CI [+55.0, +78.3] points" in text
    assert "MDE 30.2 points" in text
    assert "verdict: better (b: run-1:clear)" in text
    assert "not all code" in text
    assert "not detectable" not in text
    assert "BANNER" not in text

    other_way = render_text(_result(cat_dir, "run-1:clear", "run-1:zero"))
    assert "delta = mean(s_b - s_a) = -66.7 points" in other_way
    assert "verdict: better (a: run-1:clear)" in other_way


def test_a_tie_the_run_could_not_have_detected_says_so(tmp_path: Path) -> None:
    text = render_text(_result(_seed(tmp_path, {"run-1": _ARMS}), "run-1:two", "run-1:six"))
    assert "verdict: tie" in text
    assert "not detectable at this sample size" in text
    assert "discordance 13.3%" in text
    assert "MDE 13.1 points" in text


def test_an_interrupted_run_carries_the_banner_the_coverage_and_the_dropped_tasks(
    tmp_path: Path,
) -> None:
    cat_dir = _seed(
        tmp_path,
        {
            "run-1": (
                {"a": [_P, _F, _P, _F], "b": [_F, _F, None, _X]},
                {"status": "interrupted"},
            )
        },
    )
    result = _result(cat_dir, "run-1:a", "run-1:b")
    text = render_text(result)
    assert "BANNER: INCOMPLETE (run run-1, status interrupted)" in text
    assert "tasks valid in both: 2" in text
    assert "dropped from a (0): none" in text
    assert "dropped from b (2): t2, t3" in text
    assert "coverage (valid/planned): a=4/4  b=2/4" in text
    got = json.loads(render_json(result))["comparisons"][0]
    assert got["incomplete"] is True
    assert got["status_a"] == got["status_b"] == "interrupted"
    assert got["coverage_a"] == [4, 4]
    assert got["coverage_b"] == [2, 4]


def test_an_unmatched_pair_prints_its_reason_and_nothing_to_rank_it_by(tmp_path: Path) -> None:
    cat_dir = _seed(
        tmp_path,
        {
            "run-1": _ARMS,
            "other-tasks": ({"a": [_P, _F]}, {"task_set_hash": _OTHER_HASH}),
            "other-prompt": ({"a": [_P, _F]}, {"prompt_hash": _OTHER_HASH}),
        },
    )
    cases = (
        ("other-tasks", "task-set hashes differ"),
        ("other-prompt", "prompt-template hashes differ"),
    )
    for other, reason in cases:
        result = _result(cat_dir, "run-1:zero", f"{other}:a")
        text = render_text(result)
        said = f"{reason}: {_HASH} in run-1, {_OTHER_HASH} in {other}"
        assert f"verdict: unmatched ({said})" in text
        assert "not ranked" in text
        for absent in ("delta", "pass@1", "MDE", "p =", "CI"):
            assert absent not in text
        got = json.loads(render_json(result))["comparisons"][0]
        assert got["verdict"] == "unmatched"
        assert got["unmatched_reason"] == said
        assert got["delta"] is None


def test_json_carries_the_numbers_the_text_shows(tmp_path: Path) -> None:
    result = _result(_seed(tmp_path, {"run-1": _ARMS}), "run-1:zero", "run-1:clear")
    (cmp,) = result.comparisons
    got = json.loads(render_json(result))["comparisons"][0]
    assert got["a"] == "run-1:zero"
    assert got["b"] == "run-1:clear"
    assert got["verdict"] == "better"
    assert got["better"] == "run-1:clear"
    assert got["unmatched_reason"] is None
    assert got["n_tasks"] == 60 == cmp.n_tasks
    assert got["dropped_a"] == [] == list(cmp.dropped_a)
    assert got["pass_at_1_a"] == pytest.approx(0.0)
    assert got["pass_at_1_b"] == pytest.approx(40 / 60)
    assert (got["a_pass_b_fail"], got["b_pass_a_fail"]) == (0, 40)
    assert (got["both_pass"], got["both_fail"]) == (0, 20)
    assert got["discordance"] == pytest.approx(40 / 60)
    assert got["delta"] == pytest.approx(40 / 60)
    assert got["ci"] == pytest.approx(list(cmp.ci or ()))
    assert got["test"] == "exact McNemar"
    assert got["p_adjusted"] == got["p_raw"]
    assert got["p_adjusted"] == pytest.approx(cmp.p_adjusted or 0.0, abs=1e-9)
    assert got["mde"] == pytest.approx(cmp.mde or 0.0)
    assert got["incomplete"] is False


def test_more_than_two_arms_print_every_pair_and_name_the_adjustment(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, {"run-1": _ARMS})
    result = _result(cat_dir, "run-1:zero", "run-1:three", "run-1:small")
    text = render_text(result)
    assert text.count("compare: ") == 3
    assert "compare: run-1:zero (a) vs run-1:three (b)" in text
    assert "compare: run-1:zero (a) vs run-1:small (b)" in text
    assert "compare: run-1:three (a) vs run-1:small (b)" in text
    assert "Holm-adjusted over 3 comparisons, raw 0.0312" in text
    # Alone this pair is better_but_underpowered; adjusted it is a tie.
    assert "verdict: better_but_underpowered" not in text
    got = [c["p_adjusted"] for c in json.loads(render_json(result))["comparisons"]]
    assert got == pytest.approx([0.5, 0.09375, 0.5])


def test_eval_compare_cli_prints_text_or_json_and_exits_1_when_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cat_dir = _seed(
        tmp_path,
        {
            "run-1": _ARMS,
            "other": ({"a": [_P, _F]}, {"task_set_hash": _OTHER_HASH}),
        },
    )
    cfg_path = tmp_path / "assay-eval.yaml"
    cfg_path.write_text(yaml.safe_dump(_doc(cat_dir)), encoding="utf-8")
    base = ["eval", "compare", "--config", str(cfg_path)]

    assert cli.main([*base, "--a", "run-1:zero", "--b", "run-1:clear"]) == 0
    out = capsys.readouterr().out
    assert "verdict: better (b: run-1:clear)" in out

    assert cli.main([*base, "--a", "run-1:zero", "--b", "run-1:clear", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["comparisons"][0]["verdict"] == "better"

    three = cli.main(
        [*base, "--json", "--a", "run-1:zero", "--b", "run-1:three", "--b", "run-1:small"]
    )
    assert three == 0
    assert len(json.loads(capsys.readouterr().out)["comparisons"]) == 3

    assert cli.main([*base, "--a", "run-1:zero", "--b", "other:a"]) == 1
    assert (
        f"verdict: unmatched (task-set hashes differ: {_HASH} in run-1, {_OTHER_HASH} in other)"
        in capsys.readouterr().out
    )

    assert cli.main([*base, "--a", "run-1:zero"]) == 1
    assert "two arms" in capsys.readouterr().err

    assert cli.main([*base, "--a", "nope:zero", "--b", "run-1:clear"]) == 1
    assert "unknown run" in capsys.readouterr().err

    assert cli.main([*base, "--a", "run-1:nobody", "--b", "run-1:clear"]) == 1
    assert "no arm" in capsys.readouterr().err

    assert cli.main([*base, "--a", "run-1zero", "--b", "run-1:clear"]) == 1
    assert "RUN:ARM" in capsys.readouterr().err


def test_eval_compare_cli_compares_two_arms_that_agree_on_every_task(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Nothing is discordant between them: still a comparison, with its MDE, and exit 0.
    cat_dir = _seed(tmp_path, {"run-1": {"a": [_P, _P, _F], "b": [_P, _P, _F]}})
    cfg_path = tmp_path / "assay-eval.yaml"
    cfg_path.write_text(yaml.safe_dump(_doc(cat_dir)), encoding="utf-8")
    assert (
        cli.main(
            [
                "eval",
                "compare",
                "--config",
                str(cfg_path),
                "--a",
                "run-1:a",
                "--b",
                "run-1:b",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "verdict: tie" in out
    assert "discordance=0.0%" in out
    mde = re.search(r"^  MDE (\d+\.\d) points", out, re.MULTILINE)
    assert mde is not None, out


def test_run_compare_writes_to_the_given_stream(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, {"run-1": _ARMS})
    out = io.StringIO()
    code = run_compare(_cfg(cat_dir), ["run-1:zero", "run-1:clear"], stream=out)
    assert code == 0
    assert "verdict: better (b: run-1:clear)" in out.getvalue()
