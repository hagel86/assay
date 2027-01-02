"""A run that is broken or replaced is set aside, not deleted: migration 0019 keeps every
row and reads none for the mark, `supersede` writes it and refuses what it cannot mean, the
command says it in one line, compare leaves a superseded arm out unless it is asked for, and
the report, the status and a resume say the mark wherever the run is read."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_catalog_store import FakeClock
from test_eval_run_outcomes import _nothing

from assay import cli
from assay.catalog import migrations
from assay.catalog.store import FileCatalog
from assay.eval import run as eval_run
from assay.eval.compare import compare, render_json
from assay.eval.config import parse_eval_config
from assay.eval.report import build_report
from assay.eval.report import render_json as render_report_json
from assay.eval.report import render_text as render_report_text
from assay.eval.run import RunOutcome
from assay.eval.store import EvalArm, EvalStore, EvalStoreError
from assay.eval.types import EvalConfig
from assay.testing.fake_sandbox import FakeBackend
from assay.types import Outcome

HASH = "sha256:" + "a" * 64
NOW = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
AT = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
WHY = "replaced by the rerun"
SAID = f"superseded by run-2 on 2026-12-18 12:00 UTC: {WHY}"
SAID_NONE = f"superseded on 2026-12-18 12:00 UTC: {WHY}"
TOKEN_ENV = "ASSAY_SUPERSEDE_TOKEN_OF_THE_TEST"
TOKEN = "sk-" + "0123456789abcdef" * 2


def _seed(
    tmp_path: Path,
    *run_ids: str,
    status: str = "finished",
    task_set: str = HASH,
    clock: FakeClock | None = None,
    backend: str = "docker",
) -> Path:
    """A catalog holding one run per id, one arm each and, over task ``t0``, one trial that
    passed — so a report of the run has something to stand on."""
    cat_dir = tmp_path / "cat"
    with FileCatalog(cat_dir, clock=clock or FakeClock(NOW)) as cat:
        store = EvalStore(cat)
        for run_id in run_ids:
            store.create_run(
                run_id=run_id,
                config_hash=HASH,
                # the config a run stores is a blob the catalog holds, as a run stores it
                config_blob=cat.put_blob(b"{}"),
                task_set_hash=task_set,
                prompt_hash=HASH,
                seed=11,
                sandbox_backend=backend,
                budget_json="{}",
                assay_version="0.1.0",
            )
            store.add_arm(EvalArm(run_id, "arm-a", HASH, "fake", "1.0", None, None, "m1", "{}"))
            (trial,) = store.plan_trials(run_id, [("arm-a", "t0", 0)])
            store.finish_trial(trial.trial_id, Outcome.PASSED)
            if status != "running":
                store.set_run_status(run_id, status)
    return cat_dir


def _doc(cat_dir: Path, *, with_cred: bool = False) -> dict[str, Any]:
    """An eval-config document over the catalog at ``cat_dir``; with ``with_cred``, one
    credential whose value the environment holds."""
    doc: dict[str, Any] = {
        "schema_version": 1,
        "catalog": f"file://{cat_dir}",
        "workdir": "/tmp/assay-supersede-work",
        "epochs": 1,
        "budget": {"max_trials": 20, "max_wall_hours": 1},
        "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/agent"]}},
        "arms": [{"id": "arm-a", "harness": "fake", "model": "m1"}],
    }
    if with_cred:
        doc["budget"].update(max_tokens=1_000_000, max_tokens_per_trial=100_000)
        doc["credentials"] = {
            "sub": {
                "env_var": "CLAUDE_CODE_OAUTH_TOKEN",
                "hosts": ["api.example.com"],
                "source_env": TOKEN_ENV,
            }
        }
        doc["gateway"] = {
            "upstreams": [
                {
                    "credential": "sub",
                    "base_url": "https://api.example.com",
                    "paths": ["/v1/messages"],
                }
            ]
        }
        doc["sandbox"] = {
            "gateway_image": "python@sha256:" + "0" * 64,
        }
        doc["arms"][0]["credential"] = "sub"
    return doc


def _cfg(cat_dir: Path, **given: Any) -> EvalConfig:
    return parse_eval_config(_doc(cat_dir, **given))


def _open(cat_dir: Path, clock: FakeClock | None = None) -> EvalStore:
    return EvalStore(FileCatalog(cat_dir, clock=clock) if clock else FileCatalog(cat_dir))


# --- migration 0019 ------------------------------------------------------------------------------


def test_a_v19_catalog_migrates_to_20_keeping_every_row_and_reading_none(tmp_path: Path) -> None:
    old_dir = tmp_path / "v18"
    old_dir.mkdir()
    conn = sqlite3.connect(old_dir / "catalog.sqlite")
    for _, script in migrations._migrations()[:18]:
        for statement in script.split(";"):
            if statement.strip():
                conn.execute(statement)
    conn.execute("PRAGMA user_version = 18")
    conn.execute(
        "INSERT INTO eval_runs (run_id, created_at, finished_at, status, config_hash, "
        "config_blob, task_set_hash, prompt_hash, seed, sandbox_backend, budget_json, "
        "assay_version) VALUES ('run-old', '2026-12-01T00:00:00+00:00', "
        "'2026-12-01T01:00:00+00:00', 'finished', 'h', 'h', 'h', 'h', 11, 'docker', '{}', '0.1.0')"
    )
    conn.execute(
        "INSERT INTO eval_arms (run_id, arm_id, fingerprint, harness, harness_version, "
        "bundle_digest, credential, model, params_json) VALUES "
        "('run-old', 'arm-a', 'h', 'fake', '1.0', NULL, NULL, 'm1', '{}')"
    )
    conn.execute(
        "INSERT INTO eval_trials (trial_id, run_id, arm_id, task_id, epoch, status, outcome, "
        "score) VALUES ('t-old', 'run-old', 'arm-a', 'task-1', 0, 'done', 'passed', 1)"
    )
    conn.commit()
    conn.close()

    with FileCatalog(old_dir) as cat:
        with cat.transaction() as c:
            assert c.execute("PRAGMA user_version").fetchone()[0] == 20
        store = EvalStore(cat)
        run = store.get_run("run-old")
        assert run is not None
        # No mark is invented for a run recorded before the columns existed.
        assert (run.superseded_at, run.superseded_by, run.supersede_reason) == (None, None, None)
        assert run.superseded is False
        assert (run.status, run.finished_at) == ("finished", "2026-12-01T01:00:00+00:00")
        assert [arm.arm_id for arm in store.arms("run-old")] == ["arm-a"]
        rows = store.trials("run-old")
        assert [(row.task_id, row.status, row.outcome, row.score) for row in rows] == [
            ("task-1", "done", "passed", 1)
        ]


# --- the store -----------------------------------------------------------------------------------


def test_supersede_marks_a_finished_run_and_every_way_of_reading_it_agrees(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, "run-1", "run-2")
    store = _open(cat_dir)
    before = store.get_run("run-1")
    assert before is not None and before.finished_at is not None
    marked = store.supersede("run-1", reason=f"  {WHY}  ", by="run-2", at=AT)

    assert marked.superseded is True
    assert marked.superseded_at == AT
    assert marked.superseded_by == "run-2"
    # The reason is stored stripped.
    assert marked.supersede_reason == WHY
    # The mark does not say the run anything it was not: it finished, and finished when it did.
    assert (marked.status, marked.finished_at) == ("finished", before.finished_at)
    assert store.get_run("run-1") == marked

    # Every run is listed by default, the marked one included.
    assert [run.run_id for run in store.list_runs()] == ["run-2", "run-1"]
    # Asked to leave the set-aside runs out, the store leaves them out.
    assert [run.run_id for run in store.list_runs(include_superseded=False)] == ["run-2"]
    status = store.run_status("run-1")
    assert (status.run.superseded, status.run.supersede_reason) == (True, WHY)


def test_supersede_without_a_replacement_names_none(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, "run-1")
    store = _open(cat_dir)
    marked = store.supersede("run-1", reason=WHY, at=AT)

    assert marked.superseded_by is None
    assert marked.supersede_line == SAID_NONE


def test_supersede_of_a_run_with_a_replacement_says_it_in_one_line(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, "run-1", "run-2")
    store = _open(cat_dir)
    marked = store.supersede("run-1", reason=WHY, by="run-2", at=AT)

    assert marked.supersede_line == SAID


def test_the_mark_is_said_at_the_instant_the_host_does_not_keep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stamp is the instant in UTC wherever the host keeps its own clock: the host is
    set to a zone ten hours behind UTC, and an instant given two hours ahead of it still
    reads two hours earlier and says UTC."""
    monkeypatch.setenv("TZ", "HST10")
    time.tzset()
    try:
        assert time.tzname == ("HST", "HST")  # the zone is in force
        cat_dir = _seed(tmp_path, "run-1", "run-2")
        store = _open(cat_dir)
        marked = store.supersede(
            "run-1",
            reason=WHY,
            by="run-2",
            at=datetime(2026, 12, 18, 14, 0, tzinfo=timezone(timedelta(hours=2))),
        )
    finally:
        time.tzset()

    assert marked.supersede_line == (f"superseded by run-2 on 2026-12-18 12:00 UTC: {WHY}")


def test_a_reason_holding_a_lone_surrogate_is_refused(tmp_path: Path) -> None:
    """A reason the catalog cannot store is refused in words, not by the database's own
    error: an invalid UTF-8 byte reaches the command as a lone surrogate."""
    cat_dir = _seed(tmp_path, "run-1")
    store = _open(cat_dir)

    with pytest.raises(EvalStoreError, match="cannot be stored"):
        store.supersede("run-1", reason="bad \ud800 day")

    after = _open(cat_dir).get_run("run-1")
    assert after is not None and after.superseded is False


def test_a_by_holding_a_lone_surrogate_is_refused(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, "run-1", "run-2")
    store = _open(cat_dir)

    with pytest.raises(EvalStoreError, match="cannot be stored"):
        store.supersede("run-1", reason=WHY, by="\ud800")

    after = _open(cat_dir).get_run("run-1")
    assert after is not None and after.superseded is False


def test_the_command_of_an_unencodable_reason_is_one_line_at_exit_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cat_dir = _seed(tmp_path, "run-1", "run-2")

    code = eval_run.run_supersede(
        _cfg(cat_dir), "run-1", reason="bad \ud800 day", by="run-2", stream=StringIO()
    )

    assert code == 1
    err = capsys.readouterr().err
    assert len(err.splitlines()) == 1, err
    assert "assay:" in err


def test_a_reason_holding_a_c1_control_is_refused(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, "run-1")
    store = _open(cat_dir)

    with pytest.raises(EvalStoreError, match="one line"):
        store.supersede("run-1", reason=f"first{chr(133)}second")

    after = _open(cat_dir).get_run("run-1")
    assert after is not None and after.superseded is False


def test_a_reason_holding_the_top_of_the_c1_range_is_refused(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, "run-1")
    store = _open(cat_dir)

    with pytest.raises(EvalStoreError, match="one line"):
        store.supersede("run-1", reason=f"a{chr(0x9F)}b")

    after = _open(cat_dir).get_run("run-1")
    assert after is not None and after.superseded is False


def test_a_no_break_space_is_text_and_a_capital_x_is_a_letter(tmp_path: Path) -> None:
    """The rule refuses the controls and the separators, not letters of words: a
    no-break space and a capital X are read back as they were given."""
    cat_dir = _seed(tmp_path, "run-1")
    store = _open(cat_dir)

    marked = store.supersede("run-1", reason="arm X hit the cap\u00a0twice")
    assert marked.supersede_reason == "arm X hit the cap\u00a0twice"


def test_a_reason_holding_a_unicode_line_separator_is_refused(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, "run-1")
    store = _open(cat_dir)

    with pytest.raises(EvalStoreError, match="one line"):
        store.supersede("run-1", reason=f"a{chr(0x2028)}b")

    after = _open(cat_dir).get_run("run-1")
    assert after is not None and after.superseded is False


def test_a_reason_longer_than_the_bound_is_refused(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, "run-1")
    store = _open(cat_dir)

    with pytest.raises(EvalStoreError, match="500"):
        store.supersede("run-1", reason="x" * 501)

    after = _open(cat_dir).get_run("run-1")
    assert after is not None and after.superseded is False


def test_a_reason_of_the_bound_itself_is_kept_whole(tmp_path: Path) -> None:
    """A reason of exactly 500 characters is inside the bound, wherever the characters sit."""
    cat_dir = _seed(tmp_path, "run-1")
    store = _open(cat_dir)

    marked = store.supersede("run-1", reason="x" * 500)
    assert marked.supersede_reason == "x" * 500
    # The bound counts characters, not the bytes a character is made of.
    marked = store.supersede("run-1", reason="x" * 499 + "\u00e9")
    assert marked.supersede_reason == "x" * 499 + "\u00e9"

    after = _open(cat_dir).get_run("run-1")
    assert after is not None and after.supersede_reason == "x" * 499 + "\u00e9"


@pytest.mark.parametrize(
    ("run_id", "given", "said"),
    [
        ("no-such-run", {}, "unknown eval run"),
        ("run-1", {}, "say why"),
        ("run-1", {"by": "run-1"}, "its own replacement"),
        ("run-1", {"by": "no-such-run"}, "unknown superseding run"),
    ],
    ids=["unknown run", "blank reason", "itself", "unknown replacement"],
)
def test_a_refusal_writes_nothing(
    tmp_path: Path, run_id: str, given: dict[str, str], said: str
) -> None:
    cat_dir = _seed(tmp_path, "run-1", "run-2")
    store = _open(cat_dir)
    before = store.get_run("run-1")
    assert before is not None

    with pytest.raises(EvalStoreError, match=said):
        store.supersede(run_id, reason="   " if said == "say why" else WHY, by=given.get("by"))

    assert store.get_run("run-1") == before
    assert [run.run_id for run in store.list_runs(include_superseded=False)] == [
        "run-2",
        "run-1",
    ]


def test_a_running_run_is_refused(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, "run-1", status="running")
    store = _open(cat_dir)
    before = store.get_run("run-1")

    with pytest.raises(EvalStoreError, match="it is running"):
        store.supersede("run-1", reason=WHY)

    assert store.get_run("run-1") == before


def test_a_supersede_at_a_naive_instant_is_refused_naming_at(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, "run-1")
    store = _open(cat_dir)

    with pytest.raises(Exception, match="at must be"):
        store.supersede("run-1", reason=WHY, at=datetime(2026, 12, 18, 12, 0))

    after = _open(cat_dir).get_run("run-1")
    assert after is not None and after.superseded is False


def test_a_reason_of_none_is_refused_with_nothing_written(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, "run-1")
    store = _open(cat_dir)
    before = store.get_run("run-1")

    with pytest.raises(EvalStoreError, match="say why"):
        store.supersede("run-1", reason=None)  # type: ignore[arg-type]

    assert store.get_run("run-1") == before


def test_a_reason_holding_a_newline_is_refused_with_nothing_written(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cat_dir = _seed(tmp_path, "run-1", "run-2")
    before = _open(cat_dir).get_run("run-1")

    code = eval_run.run_supersede(
        _cfg(cat_dir),
        "run-1",
        reason="first line\nsecond line",
        by="run-2",
        stream=StringIO(),
    )

    assert code == 1
    err = capsys.readouterr().err
    assert len(err.splitlines()) == 1, err
    assert "one line" in err
    assert _open(cat_dir).get_run("run-1") == before


def test_a_reason_holding_a_tab_is_refused(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, "run-1")
    store = _open(cat_dir)

    with pytest.raises(EvalStoreError, match="one line"):
        store.supersede("run-1", reason="first\tsecond")

    after = _open(cat_dir).get_run("run-1")
    assert after is not None and after.superseded is False


def test_a_reason_holding_the_delete_character_is_refused(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, "run-1")
    store = _open(cat_dir)

    with pytest.raises(EvalStoreError, match="one line"):
        store.supersede("run-1", reason="first\x7fsecond")

    after = _open(cat_dir).get_run("run-1")
    assert after is not None and after.superseded is False


def test_a_by_pasted_credential_is_not_echoed(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, "run-1", "run-2")
    store = _open(cat_dir)

    with pytest.raises(EvalStoreError) as excinfo:
        store.supersede("run-1", reason=WHY, by="ghp_" + "0123456789abcdef" * 2)

    assert "str" in str(excinfo.value)
    assert "ghp_" not in str(excinfo.value)


def test_a_second_supersede_replaces_the_mark_and_moves_nothing_else(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, "run-1", "run-2")
    store = _open(cat_dir)
    first = store.supersede("run-1", reason="the wrong run was named", by="run-2", at=AT)
    later = datetime(2026, 12, 18, 15, 0, tzinfo=UTC)

    again = store.supersede("run-1", reason=WHY, at=later)

    assert (again.superseded_by, again.supersede_reason, again.superseded_at) == (
        None,
        WHY,
        later,
    )
    # What the mark does not speak of is as the run kept it.
    assert (again.status, again.finished_at) == (first.status, first.finished_at)
    assert store.get_run("run-1") == again
    assert [run.run_id for run in store.list_runs(include_superseded=False)] == ["run-2"]


def test_status_says_the_mark_in_text(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, "run-1", "run-2")
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        store.supersede("run-1", reason=WHY, by="run-2", at=AT)
    out = StringIO()

    code = eval_run.run_status(_cfg(cat_dir), "run-1", stream=out)

    assert code == 0
    assert SAID in out.getvalue()


def test_status_json_carries_the_mark(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, "run-1", "run-2")
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        store.supersede("run-1", reason=WHY, by="run-2", at=AT)
    out = StringIO()

    code = eval_run.run_status(_cfg(cat_dir), "run-1", as_json=True, stream=out)

    assert code == 0
    carried = json.loads(out.getvalue())
    assert carried["superseded"] == {
        "by": "run-2",
        "at": "2026-12-18T12:00:00+00:00",
        "reason": WHY,
    }


def test_status_json_of_an_unmarked_run_is_none(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, "run-1")
    out = StringIO()

    assert eval_run.run_status(_cfg(cat_dir), "run-1", as_json=True, stream=out) == 0
    assert json.loads(out.getvalue()).get("superseded") is None


def test_status_text_of_an_unmarked_run_says_nothing_of_it(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, "run-1")
    out = StringIO()

    assert eval_run.run_status(_cfg(cat_dir), "run-1", stream=out) == 0
    assert "superseded" not in out.getvalue()


def test_a_resume_of_a_superseded_run_is_refused_before_any_trial(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, "run-1", "run-2")
    with FileCatalog(cat_dir) as cat:
        EvalStore(cat).supersede("run-1", reason=WHY, by="run-2", at=AT)
    doubles = _nothing()

    out = eval_run.run_eval(_cfg(cat_dir), resume="run-1", **doubles)

    assert out == RunOutcome(
        exit_code=1,
        run_id="run-1",
        status="failed",
        planned_trials=0,
        completed_trials=0,
        arms=tuple(a.id for a in _cfg(cat_dir).arms),
        backend="docker",
        message=f"cannot resume a superseded run: {SAID}",
    )
    assert isinstance(doubles["sandbox"], FakeBackend)
    assert doubles["sandbox"].calls == []


def test_the_refusal_of_a_resume_names_the_backend_the_run_ran_on(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, "run-1", "run-2", backend="openshell")
    with FileCatalog(cat_dir) as cat:
        EvalStore(cat).supersede("run-1", reason=WHY, by="run-2", at=AT)

    out = eval_run.run_eval(_cfg(cat_dir), resume="run-1", **_nothing())

    assert out.exit_code == 1
    assert out.backend == "openshell", out
    assert out.message == f"cannot resume a superseded run: {SAID}"


def test_a_dry_run_of_a_resume_of_a_superseded_run_is_refused_too(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, "run-1", "run-2")
    with FileCatalog(cat_dir) as cat:
        EvalStore(cat).supersede("run-1", reason=WHY, at=AT)

    out = eval_run.run_eval(_cfg(cat_dir), resume="run-1", dry_run=True, **_nothing())

    assert out.exit_code == 1
    assert out.message == f"cannot resume a superseded run: {SAID_NONE}"


def test_the_compare_command_refuses_a_superseded_arm_in_one_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cat_dir = _seed(tmp_path, "run-1", "run-2")
    with FileCatalog(cat_dir) as cat:
        EvalStore(cat).supersede("run-1", reason=WHY, by="run-2", at=AT)
    out = StringIO()

    code = eval_run.run_compare(
        _cfg(cat_dir),
        ["run-1:arm-a", "run-2:arm-a"],
        stream=out,
        catalog_factory=lambda root: FileCatalog(root),
    )

    assert code == 1
    err = capsys.readouterr().err
    assert len(err.splitlines()) == 1 and "superseded by run 'run-2'" in err, err
    assert out.getvalue() == ""


def test_the_compare_command_takes_a_superseded_arm_when_asked(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, "run-1", "run-2")
    with FileCatalog(cat_dir) as cat:
        EvalStore(cat).supersede("run-1", reason=WHY, by="run-2", at=AT)
    out = StringIO()

    code = eval_run.run_compare(
        _cfg(cat_dir),
        ["run-1:arm-a", "run-2:arm-a"],
        as_json=True,
        include_superseded=True,
        stream=out,
        catalog_factory=lambda root: FileCatalog(root),
    )

    assert code == 0
    carried = json.loads(out.getvalue())
    assert carried["comparisons"][0]["superseded_a"] is True


def test_the_compare_command_hands_run_compare_the_superseded_wish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "assay-eval.yaml"
    config.write_text(yaml.safe_dump(_doc(tmp_path / "cat")), encoding="utf-8")
    seen: dict[str, object] = {}

    def fake_run_compare(
        cfg: EvalConfig,
        arms: Sequence[str],
        *,
        as_json: bool = False,
        include_superseded: bool = False,
        no_baseline: bool = False,
    ) -> int:
        _ = cfg
        seen.update(
            arms=list(arms),
            as_json=as_json,
            include_superseded=include_superseded,
            no_baseline=no_baseline,
        )
        return 0

    monkeypatch.setattr(eval_run, "run_compare", fake_run_compare)
    argv = [
        "eval",
        "compare",
        "--config",
        str(config),
        "--a",
        "run-1:arm-a",
        "--b",
        "run-2:arm-a",
        "--include-superseded",
    ]
    assert cli.main(argv) == 0
    assert seen == {
        "arms": ["run-1:arm-a", "run-2:arm-a"],
        "as_json": False,
        "include_superseded": True,
        "no_baseline": False,
    }, seen
    seen.clear()
    assert (
        cli.main(
            ["eval", "compare", "--config", str(config), "--a", "run-1:arm-a", "--b", "run-2:arm-a"]
        )
        == 0
    )
    assert seen == {
        "arms": ["run-1:arm-a", "run-2:arm-a"],
        "as_json": False,
        "include_superseded": False,
        "no_baseline": False,
    }, seen


# --- the line every way of saying it says --------------------------------------------------------


def test_the_line_names_the_replacement_when_there_is_one() -> None:
    from assay.eval.store import superseded_line

    assert superseded_line("run-2", AT, WHY) == SAID


def test_the_line_of_a_mark_without_a_replacement_names_none() -> None:
    from assay.eval.store import superseded_line

    assert superseded_line(None, AT, WHY) == SAID_NONE


# --- the command ---------------------------------------------------------------------------------


def test_the_command_prints_one_line_and_marks_the_run(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, "run-1", "run-2")
    out = StringIO()

    code = eval_run.run_supersede(
        _cfg(cat_dir),
        "run-1",
        reason=WHY,
        by="run-2",
        stream=out,
        catalog_factory=lambda root: FileCatalog(root, clock=FakeClock(AT)),
    )

    assert code == 0
    said = out.getvalue()
    assert said == f"run-1: {SAID}\n"
    store = _open(cat_dir)
    marked = store.get_run("run-1")
    assert marked is not None and marked.superseded is True


def test_the_command_prints_json_with_the_mark_exactly(tmp_path: Path) -> None:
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
        "{\n"
        '  "run_id": "run-1",\n'
        '  "superseded_at": "2026-12-18T12:00:00+00:00",\n'
        '  "superseded_by": "run-2",\n'
        '  "supersede_reason": "replaced by the rerun"\n'
        "}\n"
    )
    said = json.loads(out.getvalue())
    assert said == {
        "run_id": "run-1",
        "superseded_at": "2026-12-18T12:00:00+00:00",
        "superseded_by": "run-2",
        "supersede_reason": WHY,
    }


@pytest.mark.parametrize(
    ("run_id", "given", "said"),
    [
        ("no-such-run", {}, "unknown eval run"),
        ("run-1", {}, "say why"),
        ("run-1", {"by": "run-1"}, "its own replacement"),
        ("run-1", {"by": "no-such-run"}, "unknown superseding run"),
    ],
    ids=["unknown run", "blank reason", "itself", "unknown replacement"],
)
def test_a_refusal_of_the_command_is_one_line_at_exit_1(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    run_id: str,
    given: dict[str, str],
    said: str,
) -> None:
    cat_dir = _seed(tmp_path, "run-1", "run-2")
    before = _open(cat_dir).get_run("run-1")

    code = eval_run.run_supersede(
        _cfg(cat_dir),
        run_id,
        reason="   " if said == "say why" else WHY,
        by=given.get("by"),
        stream=StringIO(),
    )

    assert code == 1
    err = capsys.readouterr().err
    assert len(err.splitlines()) == 1 and err.startswith("assay: "), err
    assert said in err
    assert _open(cat_dir).get_run("run-1") == before


def test_a_running_run_is_refused_by_the_command_in_one_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cat_dir = _seed(tmp_path, "run-1", status="running")

    code = eval_run.run_supersede(_cfg(cat_dir), "run-1", reason=WHY, stream=StringIO())

    assert code == 1
    err = capsys.readouterr().err
    assert len(err.splitlines()) == 1 and "it is running" in err, err


def test_a_reason_holding_a_credential_is_stored_scrubbed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    cat_dir = _seed(tmp_path, "run-1")

    code = eval_run.run_supersede(
        _cfg(cat_dir, with_cred=True),
        "run-1",
        reason=f"the rerun held {TOKEN}",
        stream=StringIO(),
        catalog_factory=lambda root: FileCatalog(root, clock=FakeClock(AT)),
    )

    assert code == 0
    marked = _open(cat_dir).get_run("run-1")
    assert marked is not None
    assert marked.supersede_reason == "the rerun held ***"
    assert TOKEN not in (marked.supersede_reason or "")


def test_a_catalog_that_cannot_be_opened_exits_4(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "assay-eval.yaml"
    doc = _doc(Path("/dev/null/assay/catalog"))
    config.write_text(yaml.safe_dump(doc), encoding="utf-8")

    code = cli.main(["eval", "supersede", "run-1", "--config", str(config), "--reason", WHY])

    assert code == 4
    assert "/dev/null" in capsys.readouterr().err


def test_the_command_through_the_cli_prints_one_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cat_dir = _seed(tmp_path, "run-1", "run-2", clock=FakeClock(AT))
    config = tmp_path / "assay-eval.yaml"
    config.write_text(yaml.safe_dump(_doc(cat_dir)), encoding="utf-8")

    code = cli.main(
        ["eval", "supersede", "run-1", "--config", str(config), "--reason", WHY, "--by", "run-2"]
    )

    assert code == 0
    said = capsys.readouterr().out
    assert said.startswith("run-1: superseded by run-2 on "), said
    assert said.endswith(f" UTC: {WHY}\n"), said


def test_the_command_hands_run_supersede_what_was_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "assay-eval.yaml"
    config.write_text(yaml.safe_dump(_doc(tmp_path / "cat")), encoding="utf-8")
    seen: dict[str, object] = {}

    def fake_run_supersede(
        cfg: EvalConfig,
        run_id: str,
        *,
        reason: str,
        by: str | None = None,
        as_json: bool = False,
    ) -> int:
        _ = cfg
        seen.update(run_id=run_id, reason=reason, by=by, as_json=as_json)
        return 0

    monkeypatch.setattr(eval_run, "run_supersede", fake_run_supersede)
    argv = [
        "eval",
        "supersede",
        "run-7",
        "--config",
        str(config),
        "--reason",
        WHY,
        "--by",
        "run-8",
        "--json",
    ]
    assert cli.main(argv) == 0
    assert seen == {"run_id": "run-7", "reason": WHY, "by": "run-8", "as_json": True}, seen
    seen.clear()
    assert cli.main(["eval", "supersede", "run-7", "--config", str(config), "--reason", WHY]) == 0
    assert seen == {"run_id": "run-7", "reason": WHY, "by": None, "as_json": False}, seen


# --- compare -------------------------------------------------------------------------------------


def test_compare_refuses_an_arm_of_a_superseded_run_naming_the_superseding_run(
    tmp_path: Path,
) -> None:
    cat_dir = _seed(tmp_path, "run-1", "run-2")
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        store.supersede("run-1", reason=WHY, by="run-2", at=AT)
        with pytest.raises(EvalStoreError) as excinfo:
            compare(store, "run-1:arm-a", "run-2:arm-a", catalog=cat, config=_cfg(cat_dir))

    assert "superseded by run 'run-2'" in str(excinfo.value)


def test_compare_refuses_an_arm_of_a_run_superseded_without_a_replacement(
    tmp_path: Path,
) -> None:
    cat_dir = _seed(tmp_path, "run-1", "run-2")
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        store.supersede("run-1", reason=WHY, at=AT)
        with pytest.raises(EvalStoreError) as excinfo:
            compare(store, "run-1:arm-a", "run-2:arm-a", catalog=cat, config=_cfg(cat_dir))

    assert "cannot compare an arm of run 'run-1': it is superseded" in str(excinfo.value)
    assert "superseded by run" not in str(excinfo.value)


def test_an_unmatched_pair_carries_zero_counts_and_the_marks(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, "run-1", "run-2")
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        store.supersede("run-1", reason=WHY, by="run-2", at=AT)
        with pytest.raises(EvalStoreError):
            compare(store, "run-1:arm-a", "run-2:arm-a", catalog=cat, config=_cfg(cat_dir))
        store.create_run(
            run_id="run-3",
            config_hash=HASH,
            config_blob=HASH,
            task_set_hash="sha256:" + "b" * 64,
            prompt_hash=HASH,
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        store.add_arm(EvalArm("run-3", "arm-a", HASH, "fake", "1.0", None, None, "m1", "{}"))
        (trial,) = store.plan_trials("run-3", [("arm-a", "t0", 0)])
        store.finish_trial(trial.trial_id, Outcome.PASSED)
        result = compare(
            store,
            "run-1:arm-a",
            "run-3:arm-a",
            catalog=cat,
            config=_cfg(cat_dir),
            include_superseded=True,
        )

    (pair,) = result.comparisons
    assert pair.verdict == "unmatched"
    assert pair.unmatched_reason is not None
    assert (pair.a_pass_b_fail, pair.b_pass_a_fail, pair.both_pass, pair.both_fail) == (0, 0, 0, 0)
    assert (pair.superseded_a, pair.superseded_b) == (True, False)


def test_compare_takes_a_superseded_arm_when_asked_and_the_json_says_so_per_arm(
    tmp_path: Path,
) -> None:
    cat_dir = _seed(tmp_path, "run-1", "run-2")
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        store.supersede("run-1", reason=WHY, by="run-2", at=AT)
        result = compare(
            store,
            "run-1:arm-a",
            "run-2:arm-a",
            catalog=cat,
            config=_cfg(cat_dir),
            include_superseded=True,
        )

    (pair,) = result.comparisons
    assert pair.unmatched_reason is None
    assert (pair.superseded_a, pair.superseded_b) == (True, False)
    carried = json.loads(render_json(result))["comparisons"][0]
    assert carried["superseded_a"] is True and carried["superseded_b"] is False


def test_compare_of_unmarked_runs_says_nothing_of_superseded(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, "run-1", "run-2")
    with FileCatalog(cat_dir) as cat:
        result = compare(
            EvalStore(cat), "run-1:arm-a", "run-2:arm-a", catalog=cat, config=_cfg(cat_dir)
        )

    (pair,) = result.comparisons
    assert (pair.superseded_a, pair.superseded_b) == (False, False)
    carried = json.loads(render_json(result))["comparisons"][0]
    assert carried.get("superseded_a") is False and carried.get("superseded_b") is False


# --- report, status, resume ----------------------------------------------------------------------


def test_the_report_says_a_superseded_run_at_the_top(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, "run-1", "run-2")
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        store.supersede("run-1", reason=WHY, by="run-2", at=AT)
        report = build_report(store, "run-1", catalog=cat, config=_cfg(cat_dir))

    assert render_report_text(report).splitlines()[0] == f"BANNER: SUPERSEDED ({SAID})"
    carried = json.loads(render_report_json(report))
    assert carried["superseded"] == {
        "by": "run-2",
        "at": "2026-12-18T12:00:00+00:00",
        "reason": WHY,
    }


def test_the_report_of_a_run_nobody_set_aside_says_none(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, "run-1")
    with FileCatalog(cat_dir) as cat:
        report = build_report(EvalStore(cat), "run-1", catalog=cat, config=_cfg(cat_dir))

    assert "SUPERSEDED" not in render_report_text(report)
    assert json.loads(render_report_json(report)).get("superseded") is None


def test_trends_default_leaves_a_marked_run_out(tmp_path: Path) -> None:
    cat_dir = _seed(tmp_path, "run-1", "run-2")
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        store.supersede("run-1", reason=WHY, by="run-2", at=AT)
        from assay.eval.metrics import trends

        found = trends(store, cat, _cfg(cat_dir), (HASH, HASH), "model", "fake")

    named = [moment.run.run_id for one in found.series for moment in one.moments]
    assert "run-1" not in named and "run-2" in named


def _a_baseline_of_the_cohort(store: EvalStore, cat: FileCatalog, run_id: str) -> None:
    """A baseline of the seeded cohort, written as the store holds one: a finished run of a
    single ``human`` arm that carries the record."""
    store.create_run(
        run_id=run_id,
        config_hash=HASH,
        config_blob=cat.put_blob(b"{}"),
        task_set_hash=HASH,
        prompt_hash=HASH,
        seed=11,
        sandbox_backend="human",
        budget_json="{}",
        assay_version="0.1.0",
        baseline_json='{"at": "2026-12-18T12:00:00+00:00", "by": null, "label": "a person",'
        ' "passed": 1, "tasks": 1}',
    )
    store.add_arm(EvalArm(run_id, "human", HASH, "human", "", None, None, "human", "{}"))
    (trial,) = store.plan_trials(run_id, [("human", "t0", 0)])
    store.finish_trial(trial.trial_id, Outcome.PASSED)
    store.set_run_status(run_id, "finished")


def test_trends_default_leaves_a_baseline_out(tmp_path: Path) -> None:
    """The baseline is no point of an agent's timeline and is left out unless asked for."""
    cat_dir = _seed(tmp_path, "run-2")
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        _a_baseline_of_the_cohort(store, cat, "person-1")
        from assay.eval.metrics import trends

        found = trends(store, cat, _cfg(cat_dir), (HASH, HASH), "model", "fake")

    assert [one.name for one in found.series] == ["m1"]


def test_trends_asked_gives_the_human_a_series_of_its_own(tmp_path: Path) -> None:
    """Asked for, the human stands in a series of its own and the agent's series stands
    beside it, not under its name."""
    cat_dir = _seed(tmp_path, "run-2")
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        _a_baseline_of_the_cohort(store, cat, "person-1")
        from assay.eval.metrics import trends

        found = trends(store, cat, _cfg(cat_dir), (HASH, HASH), "model", "fake", baselines=True)

    assert sorted(one.name for one in found.series) == ["human", "m1"]


def test_trends_asked_reads_a_record_with_the_arm_it_stands_on(tmp_path: Path) -> None:
    """A record alone does not make a run the human: the store holds, as a row written
    other than by the recorder, a run that carries a baseline record on an agent's arm —
    and asked for baselines it stands in that arm's series by its model, not in the
    human's. The record and the arm are read together, or the run is nobody's."""
    from assay.eval.metrics import trends

    cat_dir = _seed(tmp_path, "run-2")
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        store.create_run(
            run_id="half-marked",
            config_hash=HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash=HASH,
            prompt_hash=HASH,
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
            baseline_json='{"at": "2026-12-18T12:00:00+00:00", "by": null, "label": "a person",'
            ' "passed": 1, "tasks": 1}',
        )
        store.add_arm(EvalArm("half-marked", "arm-a", HASH, "fake", "1.0", None, None, "m1", "{}"))
        (trial,) = store.plan_trials("half-marked", [("arm-a", "t0", 0)])
        store.finish_trial(trial.trial_id, Outcome.PASSED)
        store.set_run_status("half-marked", "finished")

        found = trends(store, cat, _cfg(cat_dir), (HASH, HASH), "model", "fake", baselines=True)

    assert [one.name for one in found.series] == ["m1"]
    assert sorted(moment.run.run_id for moment in found.series[0].moments) == [
        "half-marked",
        "run-2",
    ]


def test_trends_counts_what_the_cap_cut_of_each_arm(tmp_path: Path) -> None:
    """Each arm's moment says how many of its own trials the per-trial token cap stopped:
    the capped arm's one, the other arm's none."""
    from assay.eval.metrics import CUT_FLAG, trends

    cat_dir = tmp_path / "cat"
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        store.create_run(
            run_id="run-2",
            config_hash=HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash=HASH,
            prompt_hash=HASH,
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        store.add_arm(EvalArm("run-2", "arm-a", HASH, "fake", "1.0", None, None, "m1", "{}"))
        store.add_arm(EvalArm("run-2", "arm-b", HASH, "fake", "2.0", None, None, "m2", "{}"))
        first, second = store.plan_trials("run-2", [("arm-a", "t0", 0), ("arm-b", "t0", 0)])
        store.finish_trial(first.trial_id, Outcome.PASSED, flags=(CUT_FLAG,))
        store.finish_trial(second.trial_id, Outcome.PASSED)

        found = trends(store, cat, _cfg(cat_dir), (HASH, HASH), "model", "fake")

    cut = {moment.arm.arm_id: moment.cut for one in found.series for moment in one.moments}
    assert cut == {"arm-a": 1, "arm-b": 0}


def test_trends_says_when_the_setup_is_not_the_one_before(tmp_path: Path) -> None:
    """Each run's setup is read as a comparison reads it: two runs that kept commands they
    cannot name have the difference named between their points, for no run's unrecorded
    command is another's."""
    from assay.eval.store import SetupRecord

    cat_dir = tmp_path / "cat"
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        for run_id in ("run-1", "run-2"):
            store.create_run(
                run_id=run_id,
                config_hash=HASH,
                config_blob=cat.put_blob(b"{}"),
                task_set_hash=HASH,
                prompt_hash=HASH,
                seed=11,
                sandbox_backend="docker",
                budget_json="{}",
                assay_version="0.1.0",
            )
            store.add_arm(EvalArm(run_id, "arm-a", HASH, "fake", "1.0", None, None, "m1", "{}"))
            (trial,) = store.plan_trials(run_id, [("arm-a", "t0", 0)])
            store.note_setup(SetupRecord(trial.trial_id, 5.0, ("deps",)))
            store.finish_trial(trial.trial_id, Outcome.PASSED)
        from assay.eval.metrics import trends

        found = trends(store, cat, _cfg(cat_dir), (HASH, HASH), "model", "fake")

    (series,) = found.series
    second = series.moments[1]
    assert "setup" in second.differences
