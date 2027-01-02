"""The survivors the mutation gate named in ``src/assay/eval/run.py`` (PR #319).

``assay eval run`` hands the run every option the command line named, a dry run
makes no sandbox, no trees and no grader, the run's result is said whole — the
JSON payload key for key and the text line for line — on the stream that was
asked, or on stdout when none was; ``assay eval status`` says the mark of a run
set aside in JSON and in text; and a secret is taken only from the variables the
config names.

The run itself is faked at the ``run_eval`` seam (it records what it was handed),
and the sandbox, trees and grader factories are faked beside it: no Docker, no
network, no token.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from test_cli_eval import _write_eval_yaml
from test_eval_supersede import AT, SAID, TOKEN_ENV, WHY, _cfg, _seed

from assay import cli
from assay.catalog.store import FileCatalog
from assay.eval import run as eval_run
from assay.eval.run import RunOutcome
from assay.eval.store import EvalStore
from assay.eval.types import EvalConfig

# What the faked run answers with, and what the command says of it whole.
_OUTCOME = RunOutcome(
    exit_code=0,
    run_id="r-1",
    status="finished",
    planned_trials=6,
    completed_trials=6,
    arms=("alpha", "beta"),
    backend="fake",
)
_SAY = "run_id: r-1\nstatus: finished  planned: 6  completed: 6  backend: fake\n"
_JSON_SAY = (
    json.dumps(
        {
            "run_id": "r-1",
            "status": "finished",
            "exit_code": 0,
            "planned_trials": 6,
            "completed_trials": 6,
            "arms": ["alpha", "beta"],
            "backend": "fake",
            "message": "",
        },
        indent=2,
    )
    + "\n"
)

# What ``assay eval status`` says of the run ``_set_aside`` stands up.
_SET_ASIDE_SAY = (
    "run_id: run-1  status: finished\n"
    f"{SAID}\n"
    "  passed: 1\n"
    "wall_seconds: 0.00  tokens: 0 in / 0 out  egress_denied: 0\n"
)
_SET_ASIDE_JSON = (
    json.dumps(
        {
            "run_id": "run-1",
            "status": "finished",
            "superseded": {"by": "run-2", "at": AT.isoformat(), "reason": WHY},
            "by_status": {"done": 1},
            "by_outcome": {"passed": 1},
            "total_wall_seconds": 0.0,
            "total_input_tokens": 0,
            "total_output_tokens": 0,
            "total_egress_denied": 0,
            "egress_denials": [],
        },
        indent=2,
    )
    + "\n"
)


def _record_run_eval(monkeypatch: pytest.MonkeyPatch, seen: dict[str, Any]) -> None:
    """Put a faked run where ``run_cli_eval`` looks for it: it records what it
    was handed and answers :data:`_OUTCOME`, making nothing of its own."""

    def fake_run_eval(_config: EvalConfig, **kwargs: Any) -> RunOutcome:
        seen.update(kwargs)
        return _OUTCOME

    monkeypatch.setattr(eval_run, "run_eval", fake_run_eval)


def _make_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fakes for the sandbox, trees and grader factories: they make ``None``."""
    for name in ("_CLI_SANDBOX_FACTORY", "_CLI_TREES_FACTORY", "_CLI_GRADER_FACTORY"):
        monkeypatch.setattr(eval_run, name, lambda _config: None)


def _forbidden_factory(kind: str) -> Callable[[EvalConfig], object]:
    """A factory a dry run must never reach."""

    def factory(_config: EvalConfig) -> object:
        raise AssertionError(f"a dry run made a {kind}")

    return factory


def _set_aside(tmp_path: Path) -> Path:
    """A catalog holding ``run-1`` — one arm, one trial passed — set aside for
    ``run-2``, so a status of it has a mark to say."""
    cat_dir = _seed(tmp_path, "run-1", "run-2")
    with FileCatalog(cat_dir) as cat:
        EvalStore(cat).supersede("run-1", reason=WHY, by="run-2", at=AT)
    return cat_dir


def test_eval_run_hands_every_option_to_the_run_and_a_dry_run_makes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``eval run`` hands the run every option the command named, whole and in
    order, and a dry run makes no sandbox, no trees and no grader.

    Kills the argument mutants of the handover the gate named:
    ``assay.eval.run.x_run_cli_eval__mutmut_23``, ``...x_run_cli_eval__mutmut_25``,
    ``...x_run_cli_eval__mutmut_26``, ``...x_run_cli_eval__mutmut_27``,
    ``...x_run_cli_eval__mutmut_28``, ``...x_run_cli_eval__mutmut_29``,
    ``...x_run_cli_eval__mutmut_38``, ``...x_run_cli_eval__mutmut_40``,
    ``...x_run_cli_eval__mutmut_41``, ``...x_run_cli_eval__mutmut_42``,
    ``...x_run_cli_eval__mutmut_43`` and ``...x_run_cli_eval__mutmut_44``;
    and the dry-run mutants of the three factories:
    ``assay.eval.run.x_run_cli_eval__mutmut_10``, ``...x_run_cli_eval__mutmut_14``
    and ``...x_run_cli_eval__mutmut_18``.
    """
    cfg_path = _write_eval_yaml(tmp_path, tmp_path / "catalog", tmp_path / "work")
    seen: dict[str, Any] = {}
    _record_run_eval(monkeypatch, seen)
    monkeypatch.setattr(eval_run, "_CLI_SANDBOX_FACTORY", _forbidden_factory("sandbox"))
    monkeypatch.setattr(eval_run, "_CLI_TREES_FACTORY", _forbidden_factory("trees"))
    monkeypatch.setattr(eval_run, "_CLI_GRADER_FACTORY", _forbidden_factory("grader"))
    argv = [
        "eval",
        "run",
        "--config",
        str(cfg_path),
        "--arm",
        "alpha",
        "--arm",
        "beta",
        "--limit",
        "3",
        "--epochs",
        "2",
        "--resume",
        "run-9",
        "--dry-run",
        "--include-held-out",
        "--keep-workdirs",
    ]

    assert cli.main(argv) == 0

    assert seen == {
        "arms": ["alpha", "beta"],
        "limit": 3,
        "epochs": 2,
        "resume": "run-9",
        "dry_run": True,
        "include_held_out": True,
        "keep_workdirs": True,
        "workers": 0,
        "adapter_factory": eval_run._CLI_ADAPTER_FACTORY,
        "sandbox": None,
        "trees": None,
        "grader": None,
        "egress_preflight": None,
        "secrets": (),
    }, seen
    said = capsys.readouterr()
    assert said.out == _SAY, said
    assert said.err == "", said


def test_eval_run_makes_its_sandbox_trees_and_grader_over_the_one_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without ``--dry-run``, the run's sandbox, trees and grader are made, each
    over the config the command loaded, before any trial is planned.

    Kills the factory mutants the gate named:
    ``assay.eval.run.x_run_cli_eval__mutmut_20`` (the grader factory is handed
    ``None``), ``...x_run_cli_eval__mutmut_45`` (``workers`` left out) and
    ``...x_run_cli_eval__mutmut_46`` (the adapter factory left out).
    """
    cfg_path = _write_eval_yaml(tmp_path, tmp_path / "catalog", tmp_path / "work")
    seen: dict[str, Any] = {}
    _record_run_eval(monkeypatch, seen)
    sandbox, trees, grader = object(), object(), object()
    given: list[tuple[str, EvalConfig]] = []

    def _making(kind: str, made: object) -> Callable[[EvalConfig], object]:
        def factory(config: EvalConfig) -> object:
            given.append((kind, config))
            return made

        return factory

    monkeypatch.setattr(eval_run, "_CLI_SANDBOX_FACTORY", _making("sandbox", sandbox))
    monkeypatch.setattr(eval_run, "_CLI_TREES_FACTORY", _making("trees", trees))
    monkeypatch.setattr(eval_run, "_CLI_GRADER_FACTORY", _making("grader", grader))

    assert cli.main(["eval", "run", "--config", str(cfg_path)]) == 0

    assert seen == {
        "arms": None,
        "limit": None,
        "epochs": None,
        "resume": None,
        "dry_run": False,
        "include_held_out": False,
        "keep_workdirs": False,
        "workers": 0,
        "adapter_factory": eval_run._CLI_ADAPTER_FACTORY,
        "sandbox": sandbox,
        "trees": trees,
        "grader": grader,
        "egress_preflight": None,
        "secrets": (),
    }, seen
    # The three were made over the one config the command loaded.
    assert [kind for kind, _config in given] == ["sandbox", "trees", "grader"], given
    assert given[0][1] is given[1][1] and given[1][1] is given[2][1], given


def test_a_run_asked_for_json_prints_the_whole_payload_to_the_stream_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``--json`` prints the result whole — every key with its value, at indent
    2, on the stream that was asked and nowhere else. A key renamed, a value
    left out, the payload replaced by ``None``, or the print flattened,
    re-indented or taken off the stream: none of that is the result said.

    Kills the ``out`` mutant ``assay.eval.run.x_run_cli_eval__mutmut_8``, the
    ``json.dumps`` mutants ``...x_run_cli_eval__mutmut_54``,
    ``...x_run_cli_eval__mutmut_55``, ``...x_run_cli_eval__mutmut_56``,
    ``...x_run_cli_eval__mutmut_57``, ``...x_run_cli_eval__mutmut_58``,
    ``...x_run_cli_eval__mutmut_59``, ``...x_run_cli_eval__mutmut_60``,
    ``...x_run_cli_eval__mutmut_61`` and ``...x_run_cli_eval__mutmut_79``, and
    the key mutants ``...x_run_cli_eval__mutmut_62`` through
    ``...x_run_cli_eval__mutmut_78``.
    """
    cfg = _cfg(tmp_path / "catalog")
    seen: dict[str, Any] = {}
    _record_run_eval(monkeypatch, seen)
    _make_nothing(monkeypatch)
    out = StringIO()

    assert eval_run.run_cli_eval(cfg, arms=["alpha", "beta"], as_json=True, stream=out) == 0

    assert out.getvalue() == _JSON_SAY, out.getvalue()
    said = capsys.readouterr()
    assert said.out == "", said
    assert seen["arms"] == ["alpha", "beta"], seen


def test_a_run_prints_its_lines_to_the_stream_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without ``--json``, the run is said line for line — the run id, then the
    status with its counts and backend — on the stream that was asked, and
    nowhere else. The lines may not be blanked, nor the print taken off the
    stream.

    Kills the ``out`` mutants ``assay.eval.run.x_run_cli_eval__mutmut_5`` and
    ``...x_run_cli_eval__mutmut_6``, and the print mutants of the text branch:
    ``assay.eval.run.x_run_cli_eval__mutmut_82``, ``...x_run_cli_eval__mutmut_84``,
    ``...x_run_cli_eval__mutmut_85``, ``...x_run_cli_eval__mutmut_86``,
    ``...x_run_cli_eval__mutmut_87`` and ``...x_run_cli_eval__mutmut_88``.
    """
    cfg = _cfg(tmp_path / "catalog")
    seen: dict[str, Any] = {}
    _record_run_eval(monkeypatch, seen)
    _make_nothing(monkeypatch)
    out = StringIO()

    assert eval_run.run_cli_eval(cfg, stream=out) == 0

    assert out.getvalue() == _SAY, out.getvalue()
    said = capsys.readouterr()
    assert said.out == "", said
    assert said.err == "", said
    assert seen["dry_run"] is False, seen


def test_a_run_with_no_stream_prints_where_stdout_stands_when_it_prints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """With no stream asked, the lines go to stdout as it stands at print time,
    not to the stream parameter however it reads.

    Kills ``assay.eval.run.x_run_cli_eval__mutmut_7``: ``out`` always taken to
    be the stream (``None`` here) would print where stdout stands only at print
    time — so the fake run moves stdout while the command is inside it, and the
    lines must still land where stdout stood when the command began.
    """
    cfg = _cfg(tmp_path / "catalog")
    _make_nothing(monkeypatch)
    moved = StringIO()
    stood_for = sys.stdout

    def run_and_move_stdout(_config: EvalConfig, **_kwargs: Any) -> RunOutcome:
        sys.stdout = moved
        return _OUTCOME

    monkeypatch.setattr(eval_run, "run_eval", run_and_move_stdout)
    try:
        assert eval_run.run_cli_eval(cfg) == 0
    finally:
        sys.stdout = stood_for

    assert moved.getvalue() == "", moved.getvalue()
    assert capsys.readouterr().out == _SAY


def test_a_run_called_bare_runs_quiet_and_not_dry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A caller that names no option runs not dry, taking no held-out task,
    keeping no workdir, and saying the lines, not JSON: the defaults are the
    command's behaviour, not the other way round.

    Kills the default mutants of the entry's signature:
    ``assay.eval.run.x_run_cli_eval__mutmut_1`` (``dry_run``),
    ``...x_run_cli_eval__mutmut_2`` (``include_held_out``),
    ``...x_run_cli_eval__mutmut_3`` (``keep_workdirs``) and
    ``...x_run_cli_eval__mutmut_4`` (``as_json``).
    """
    cfg = _cfg(tmp_path / "catalog")
    seen: dict[str, Any] = {}
    _record_run_eval(monkeypatch, seen)
    _make_nothing(monkeypatch)

    assert eval_run.run_cli_eval(cfg) == 0

    assert seen == {
        "arms": None,
        "limit": None,
        "epochs": None,
        "resume": None,
        "dry_run": False,
        "include_held_out": False,
        "keep_workdirs": False,
        "workers": 2,
        "adapter_factory": eval_run._CLI_ADAPTER_FACTORY,
        "sandbox": None,
        "trees": None,
        "grader": None,
        "egress_preflight": None,
        "secrets": (),
    }, seen
    assert capsys.readouterr().out == _SAY


def test_the_status_of_a_set_aside_run_says_the_mark_line_for_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The text of ``assay eval status`` says the mark of a run set aside whole,
    on its own line between the run's line and the counts, on the stream that
    was asked. It may not be blanked, nor the print taken off the stream.

    Kills the print mutants of the mark the gate named:
    ``assay.eval.run.x_run_status__mutmut_69``, ``...x_run_status__mutmut_70``,
    ``...x_run_status__mutmut_71`` and ``...x_run_status__mutmut_72``.
    """
    cat_dir = _set_aside(tmp_path)
    out = StringIO()

    assert eval_run.run_status(_cfg(cat_dir), "run-1", stream=out) == 0

    assert out.getvalue() == _SET_ASIDE_SAY, out.getvalue()
    said = capsys.readouterr()
    assert said.out == "", said


def test_the_status_json_of_a_set_aside_run_carries_the_mark_whole(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The JSON of ``assay eval status`` carries the mark as the object it is —
    who set it aside, when, and why, under those names. A field read as ``None``
    cannot survive the command's own assert, and a mark flattened to ``None`` or
    a key renamed is not the mark.

    Kills the mark mutants the gate named:
    ``assay.eval.run.x_run_status__mutmut_17``, ``...x_run_status__mutmut_18``,
    ``...x_run_status__mutmut_20``, ``...x_run_status__mutmut_21``,
    ``...x_run_status__mutmut_22``, ``...x_run_status__mutmut_23``,
    ``...x_run_status__mutmut_24``, ``...x_run_status__mutmut_25``,
    ``...x_run_status__mutmut_26``, ``...x_run_status__mutmut_27`` and
    ``...x_run_status__mutmut_28``.
    """
    cat_dir = _set_aside(tmp_path)
    out = StringIO()

    assert eval_run.run_status(_cfg(cat_dir), "run-1", as_json=True, stream=out) == 0

    assert out.getvalue() == _SET_ASIDE_JSON, out.getvalue()
    said = capsys.readouterr()
    assert said.out == "", said


def test_known_secrets_takes_only_the_variables_the_config_names(
    tmp_path: Path,
) -> None:
    """A secret is read from the variable the config names, taken as the gateway
    takes it — without the whitespace at either end — and a variable that holds
    nothing contributes nothing, quietly. It may not be read with no fallback
    (a missing variable is ordinary) nor with a fallback that invents a token.

    Kills ``assay.eval.run.x_known_secrets__mutmut_4`` (``None`` in place of the
    empty fallback), ``...x_known_secrets__mutmut_6`` (the fallback taken out)
    and ``...x_known_secrets__mutmut_7`` (``"XXXX"`` in place of it).
    """
    config = _cfg(tmp_path / "catalog", with_cred=True)

    assert eval_run.known_secrets(config, env={TOKEN_ENV: "  tok \n"}) == ("tok",)
    assert eval_run.known_secrets(config, env={"OTHER": "x"}) == ()
