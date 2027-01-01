"""The survivors the mutation gate named in ``src/assay/eval/run.py`` (PR #313).

A resume of a run set aside answers the refusal whole — every field of the
``RunOutcome``, not the message alone — and ``assay eval status`` and
``assay eval supersede --json`` say what they say line for line.

The gate named four mutants this file deliberately holds no test for, because no
input can tell them from the original:

- ``assay.eval.run.x_run_status__mutmut_4`` and
  ``assay.eval.run.x_run_supersede__mutmut_4``: ``out`` becomes ``stream`` even
  when it is None, and ``print(file=None)`` writes to ``sys.stdout``, which is
  what the original fell back to.
- ``assay.eval.run.x_run_status__mutmut_27``: the ``or ""`` of the mark's reason
  cannot be reached — the store refuses a blank reason when it writes the mark,
  so a run it marked always carries a reason that survives a strip.
- ``assay.eval.run.x_run_supersede__mutmut_28``: the assert would pass as ``or``
  too — a successful ``store.supersede`` always sets both the instant and the
  reason, so the command's assert holds either way.
"""

from __future__ import annotations

import json
from io import StringIO
from pathlib import Path

import pytest
from test_catalog_store import FakeClock
from test_eval_run_outcomes import _nothing
from test_eval_supersede import AT, HASH, NOW, SAID, WHY, _cfg, _seed

from assay.catalog.store import FileCatalog
from assay.eval import run as eval_run
from assay.eval.run import RunOutcome, run_eval
from assay.eval.sandbox.base import EgressDenial
from assay.eval.store import EvalArm, EvalStore
from assay.testing.fake_sandbox import FakeBackend
from assay.types import Outcome

# What the one refusal a trial of the run here was kept reads as, in a status line
# (`denial_line`) and in the status JSON (`denial_json`).
DENIAL = EgressDenial(
    time=AT,
    host="example.com",
    port=443,
    reason="transparent_tcp_policy_denied",
    binary="/usr/local/bin/python3.12",
)
DENIAL_LINE = "example.com:443 transparent_tcp_policy_denied x1 from /usr/local/bin/python3.12"
DENIAL_JSON = {
    "arm": "arm-a",
    "host": "example.com",
    "port": 443,
    "reason": "transparent_tcp_policy_denied",
    "binary": "/usr/local/bin/python3.12",
    "count": 1,
}

# The status JSON the run of `_run_with_counts` carries, in the order it is printed.
STATUS_JSON = {
    "run_id": "run-1",
    "status": "finished",
    "superseded": None,
    "by_status": {"done": 1},
    "by_outcome": {"passed": 1},
    "total_wall_seconds": 1.5,
    "total_input_tokens": 7,
    "total_output_tokens": 3,
    "total_egress_denied": 1,
    "egress_denials": [DENIAL_JSON],
}


def _run_with_counts(tmp_path: Path) -> Path:
    """A catalog holding ``run-1``: one arm and one trial finished passed, at 1.5 s of
    wall time, 7 tokens in and 3 out, one refused connection kept — so a status of the
    run has a count and a denial to say."""
    cat_dir = tmp_path / "cat"
    with FileCatalog(cat_dir, clock=FakeClock(NOW)) as cat:
        store = EvalStore(cat)
        store.create_run(
            run_id="run-1",
            config_hash=HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash=HASH,
            prompt_hash=HASH,
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        store.add_arm(EvalArm("run-1", "arm-a", HASH, "fake", "1.0", None, None, "m1", "{}"))
        (trial,) = store.plan_trials("run-1", [("arm-a", "t0", 0)])
        store.finish_trial(
            trial.trial_id,
            Outcome.PASSED,
            agent_wall_seconds=1.5,
            input_tokens=7,
            output_tokens=3,
            denials=[DENIAL],
        )
        store.set_run_status("run-1", "finished")
    return cat_dir


def test_a_resume_of_a_superseded_run_answers_the_refusal_whole(tmp_path: Path) -> None:
    """A resume of a run set aside is refused before any trial, and the outcome says the
    whole refusal: failed, nothing planned or completed, the config's own arms and
    backend, and the mark said in full.

    Kills the field mutants of that refusal the gate named:
    ``assay.eval.run.x_run_eval__mutmut_206``, ``...x_run_eval__mutmut_207``,
    ``...x_run_eval__mutmut_208``, ``...x_run_eval__mutmut_209``,
    ``...x_run_eval__mutmut_210``, ``...x_run_eval__mutmut_221``,
    ``...x_run_eval__mutmut_222``, ``...x_run_eval__mutmut_223`` and
    ``...x_run_eval__mutmut_224``.
    """
    cat_dir = _seed(tmp_path, "run-1", "run-2")
    with FileCatalog(cat_dir) as cat:
        EvalStore(cat).supersede("run-1", reason=WHY, by="run-2", at=AT)
    doubles = _nothing()

    out = run_eval(_cfg(cat_dir), resume="run-1", **doubles)

    assert out == RunOutcome(
        exit_code=1,
        run_id="run-1",
        status="failed",
        planned_trials=0,
        completed_trials=0,
        arms=("arm-a",),
        backend="docker",
        message=f"cannot resume a superseded run: {SAID}",
    )
    assert isinstance(doubles["sandbox"], FakeBackend)
    assert doubles["sandbox"].calls == []


def test_the_status_text_says_the_run_whole_one_line_per_thing(tmp_path: Path) -> None:
    """The text of ``assay eval status`` says the run line for line: the run and its
    status first, one line per outcome, the wall time and the tokens, then the refused
    connections under their arm.

    Kills the print mutants of the text branch the gate named:
    ``assay.eval.run.x_run_status__mutmut_64``, ``...x_run_status__mutmut_65``,
    ``...x_run_status__mutmut_66``, ``...x_run_status__mutmut_67``,
    ``...x_run_status__mutmut_74``, ``...x_run_status__mutmut_76``,
    ``...x_run_status__mutmut_81``, ``...x_run_status__mutmut_82``,
    ``...x_run_status__mutmut_83``, ``...x_run_status__mutmut_84``,
    ``...x_run_status__mutmut_85`` and ``...x_run_status__mutmut_86``.
    """
    cat_dir = _run_with_counts(tmp_path)
    out = StringIO()

    assert eval_run.run_status(_cfg(cat_dir), "run-1", stream=out) == 0

    assert out.getvalue() == (
        "run_id: run-1  status: finished\n"
        "  passed: 1\n"
        "wall_seconds: 1.50  tokens: 7 in / 3 out  egress_denied: 1\n"
        "egress denials:\n"
        f"  arm-a: {DENIAL_LINE}\n"
    )


def test_the_status_json_holds_every_key_pretty_printed(tmp_path: Path) -> None:
    """The JSON of ``assay eval status`` carries every key with its value, printed at
    indent 2 — a key renamed, a total left out or the print flattened is not the status.

    Kills the payload mutants of the JSON branch the gate named:
    ``assay.eval.run.x_run_status__mutmut_29``, ``...x_run_status__mutmut_30``,
    ``...x_run_status__mutmut_31``, ``...x_run_status__mutmut_32``,
    ``...x_run_status__mutmut_35``, ``...x_run_status__mutmut_36``,
    ``...x_run_status__mutmut_38``, ``...x_run_status__mutmut_39``,
    ``...x_run_status__mutmut_41``, ``...x_run_status__mutmut_42``,
    ``...x_run_status__mutmut_43``, ``...x_run_status__mutmut_44``,
    ``...x_run_status__mutmut_45``, ``...x_run_status__mutmut_46``,
    ``...x_run_status__mutmut_47``, ``...x_run_status__mutmut_48``,
    ``...x_run_status__mutmut_60``, ``...x_run_status__mutmut_62`` and
    ``...x_run_status__mutmut_63``.
    """
    cat_dir = _run_with_counts(tmp_path)
    out = StringIO()

    assert eval_run.run_status(_cfg(cat_dir), "run-1", as_json=True, stream=out) == 0

    assert out.getvalue() == json.dumps(STATUS_JSON, indent=2) + "\n"


def test_the_status_of_an_unknown_run_is_one_line_on_stderr_at_exit_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A status of a run nobody recorded is refused at exit 1 with the one ``assay:``
    line on stderr, and nothing on stdout.

    Kills the error-path print mutants the gate named:
    ``assay.eval.run.x_run_status__mutmut_11``, ``...x_run_status__mutmut_12``,
    ``...x_run_status__mutmut_13`` and ``...x_run_status__mutmut_14``.
    """
    cat_dir = _seed(tmp_path, "run-1")

    assert eval_run.run_status(_cfg(cat_dir), "no-such-run", stream=StringIO()) == 1

    said = capsys.readouterr()
    assert said.out == "", said
    assert said.err == "assay: unknown eval run: 'no-such-run'\n", said


def test_the_supersede_command_prints_the_mark_as_pretty_json(tmp_path: Path) -> None:
    """``assay eval supersede --json`` prints the mark's four keys, printed at indent 2 —
    flattened or re-indented, it is not the mark the command says.

    Kills the JSON print mutants the gate named:
    ``assay.eval.run.x_run_supersede__mutmut_36``, ``...x_run_supersede__mutmut_38``
    and ``...x_run_supersede__mutmut_47``.
    """
    cat_dir = _seed(tmp_path, "run-1", "run-2")
    out = StringIO()

    code = eval_run.run_supersede(
        _cfg(cat_dir),
        "run-1",
        reason=WHY,
        by="run-2",
        as_json=True,
        stream=out,
        catalog_factory=lambda root: FileCatalog(root, clock=FakeClock(AT)),
    )

    assert code == 0
    assert out.getvalue() == (
        json.dumps(
            {
                "run_id": "run-1",
                "superseded_at": AT.isoformat(),
                "superseded_by": "run-2",
                "supersede_reason": WHY,
            },
            indent=2,
        )
        + "\n"
    )
