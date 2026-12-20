"""What a run keeps of the connections its sandboxes were refused, and where it says so (EV21).

The count was kept from the start (``egress_denied``). The host, the port and the reason are
kept with it now, per trial, and ``eval status`` and ``eval report`` list them per arm. The text
comes from a sandbox's log, which the agent has a hand in: it is scrubbed before it is kept.

A gateway keeps but the first of a trial's refusals one by one and counts the rest. Every one
is counted, and the rest are listed under their reason, as many as they are.
"""

from __future__ import annotations

import io
import json
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from test_eval_openshell_backend import _Docker
from test_eval_openshell_run import _config, _run, _trees, catalog, passed
from test_eval_smoke import _Sandbox
from test_eval_trial import _config as _trial_config
from test_eval_trial import _make_repo_and_task, _pass_log, _setup_trial, _step_ok

from assay.catalog.store import FileCatalog
from assay.eval.grader import Grader
from assay.eval.run import run_report, run_status
from assay.eval.sandbox.base import EgressDenial, EgressDenials, ExecResult, SandboxHandle
from assay.eval.sandbox.openshell_backend import OpenShellBackend
from assay.eval.sandbox.openshell_inside import denials_in
from assay.eval.store import EvalStore
from assay.eval.trial import run_trial
from assay.testing.fake_adapter import FakeAdapter
from assay.testing.fake_openshell import FakeOpenShell
from assay.testing.fake_sandbox import FakeBackend, FakeExecStep, FakeHandle
from assay.testing.fake_testrunner import FakeTestRunner

# The fixtures are pytest's to find in this module's globals; named here so that is seen.
_FIXTURES = (catalog, passed)

# What a sandbox's log says of three refused connections: one twice, from the same binary.
_LOG = (
    "[1796453081.427] [sandbox] [OCSF ] [ocsf] NET:OPEN [MED] DENIED"
    " /usr/local/bin/python3.12(111) -> example.com:443 [reason:transparent_tcp_policy_denied]\n"
    "[1796453082.100] [sandbox] [OCSF ] [ocsf] NET:OPEN [MED] DENIED"
    " /usr/local/bin/python3.12(112) -> example.com:443 [reason:transparent_tcp_policy_denied]\n"
    "[1796453083.400] [sandbox] [OCSF ] [ocsf] NET:REFUSE [MED] DENIED httpbin.org"
    " [reason:policy_dns_ineligible]\n"
)
_OPEN = {
    "host": "example.com",
    "port": 443,
    "reason": "transparent_tcp_policy_denied",
    "binary": "/usr/local/bin/python3.12",
}
_REFUSED = {"host": "httpbin.org", "port": 0, "reason": "policy_dns_ineligible", "binary": ""}


def test_the_binary_the_log_names_is_kept_with_the_denial() -> None:
    opened, again, refused = denials_in(_LOG)
    assert (opened.host, opened.port, opened.reason, opened.binary) == (
        "example.com",
        443,
        "transparent_tcp_policy_denied",
        "/usr/local/bin/python3.12",
    )
    assert (again.time > opened.time, again.host, again.port, again.binary) == (
        True,
        "example.com",
        443,
        "/usr/local/bin/python3.12",
    )
    # A name in no policy is refused before there is a connection, so no binary is named.
    assert (refused.host, refused.port, refused.binary) == ("httpbin.org", 0, "")


def test_a_run_keeps_each_denial_and_status_and_report_list_them_per_arm(
    tmp_path: Path, catalog: tuple[Path, str], passed: Path
) -> None:
    cat_dir, repo = catalog
    config = _config(cat_dir, tmp_path / "work")
    cli = FakeOpenShell(log=_LOG)
    out = _run(config, _trees(tmp_path, repo), OpenShellBackend(cli=cli, docker=_Docker()), passed)
    assert (out.exit_code, out.completed_trials) == (0, 3), out.message
    assert out.run_id is not None
    with FileCatalog(config.catalog_path()) as cat:
        rows = EvalStore(cat).denials(out.run_id)
    # Three trials, three refusals each, each with the trial it belongs to.
    assert len(rows) == 9 and {row.arm_id for row in rows} == {"idle"}
    assert {(row.denial.host, row.denial.port) for row in rows} == {
        ("example.com", 443),
        ("httpbin.org", 0),
    }
    assert len({row.trial_id for row in rows}) == 3

    shown = io.StringIO()
    assert run_status(config, out.run_id, stream=shown) == 0
    said = shown.getvalue()
    assert (
        "idle: example.com:443 transparent_tcp_policy_denied x6"
        " from /usr/local/bin/python3.12" in said
    ), said
    assert "httpbin.org:0 policy_dns_ineligible x3" in said, said
    shown = io.StringIO()
    assert run_status(config, out.run_id, as_json=True, stream=shown) == 0
    listed = json.loads(shown.getvalue())["egress_denials"]
    assert [{"arm": "idle", **_OPEN, "count": 6}, {"arm": "idle", **_REFUSED, "count": 3}] == listed

    shown = io.StringIO()
    assert run_report(config, out.run_id, stream=shown) == 0
    said = shown.getvalue()
    assert "egress_denied: 9" in said, said
    assert (
        "    example.com:443 transparent_tcp_policy_denied x6 from /usr/local/bin/python3.12\n"
        "    httpbin.org:0 policy_dns_ineligible x3\n" in said
    ), said
    shown = io.StringIO()
    assert run_report(config, out.run_id, as_json=True, stream=shown) == 0
    (arm,) = json.loads(shown.getvalue())["arms"]
    assert arm["egress_denials"] == [{**_OPEN, "count": 6}, {**_REFUSED, "count": 3}]
    assert arm["egress_denied"] == 9


def test_a_run_with_nothing_refused_says_so_without_a_list(tmp_path: Path) -> None:
    (tmp_path / "blobs").mkdir()
    with FileCatalog(tmp_path) as cat:
        store, trial = _setup_trial(cat)
        store.finish_trial(trial.trial_id, "passed", egress_denied=0)
        assert store.denials("run-1") == ()


def test_a_requeued_trial_s_denials_go_with_its_result_and_its_retry_brings_its_own(
    tmp_path: Path,
) -> None:
    (tmp_path / "blobs").mkdir()
    now = datetime(2026, 12, 5, tzinfo=UTC)
    with FileCatalog(tmp_path) as cat:
        store, trial = _setup_trial(cat)
        first = EgressDenial(now, "example.com", 443, "transparent_tcp_policy_denied", "/bin/a")
        store.finish_trial(
            trial.trial_id, "infra_error", error_code="sandbox_infra", denials=(first,)
        )
        rows = store.denials("run-1")
        assert [(row.denial, row.arm_id, row.task_id, row.epoch) for row in rows] == [
            (first, "arm-a", "github:org/repo:1", 0)
        ]
        store.requeue_trial(trial.trial_id)
        assert store.denials("run-1") == ()
        # Finished again, with another one: only that is kept, and the count follows it.
        second = EgressDenial(now, "httpbin.org", 0, "policy_dns_ineligible")
        finished = store.finish_trial(trial.trial_id, "failed_tests", denials=(second,))
        assert [row.denial for row in store.denials("run-1")] == [second]
        assert finished.egress_denied == 1


def test_a_catalog_from_before_the_denials_were_kept_opens_as_it_was(tmp_path: Path) -> None:
    (tmp_path / "blobs").mkdir()
    with FileCatalog(tmp_path) as cat:
        store, trial = _setup_trial(cat)
        store.finish_trial(trial.trial_id, "passed", egress_denied=2)
    old = sqlite3.connect(tmp_path / "catalog.sqlite", isolation_level=None)
    old.execute("DROP TABLE IF EXISTS eval_denials")
    # Rewound to 10: what the migrations after it added goes too — to a table of the first ten,
    # and a table of their own.
    old.execute("ALTER TABLE decisions DROP COLUMN logs")
    old.execute("ALTER TABLE decisions DROP COLUMN detail")
    old.execute("ALTER TABLE eval_trials DROP COLUMN statement_ref")
    old.execute("ALTER TABLE eval_runs DROP COLUMN token_cap_rule")
    old.execute("ALTER TABLE eval_runs DROP COLUMN setup_hash")
    old.execute("ALTER TABLE eval_runs DROP COLUMN superseded_at")
    old.execute("ALTER TABLE eval_runs DROP COLUMN superseded_by")
    old.execute("ALTER TABLE eval_runs DROP COLUMN supersede_reason")
    old.execute("DROP TABLE statement_edits")
    old.execute("DROP TABLE eval_trial_setup")
    old.execute("DROP TABLE eval_arm_tools")
    old.execute("PRAGMA user_version = 10")
    old.close()
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        assert store.denials("run-1") == ()
        (row,) = store.trials("run-1")
        assert (row.outcome, row.egress_denied) == ("passed", 2)
    check = sqlite3.connect(tmp_path / "catalog.sqlite")
    assert check.execute("PRAGMA user_version").fetchone()[0] == 20
    check.close()


def test_a_denial_is_scrubbed_before_it_is_kept(tmp_path: Path) -> None:
    trees, task = _make_repo_and_task(tmp_path)
    cfg = _trial_config(tmp_path)
    with FileCatalog(tmp_path / "cat") as cat:
        store, trial = _setup_trial(cat)
        # The placeholder, put where the agent chose the text: the host it asked for.
        placeholder = f"fake-placeholder-assay-eval-{trial.trial_id}-0"
        leak = EgressDenial(
            datetime.now(UTC),
            f"{placeholder}.evil.example.com",
            443,
            "refused",
            f"/bin/{placeholder}",
        )
        sandbox = FakeBackend(
            script=[FakeExecStep(result=ExecResult(0, False, "", "", False, 0.5), denials=(leak,))]
        )
        run_trial(
            trial,
            task,
            cfg.arms[0],
            FakeAdapter(script=[_step_ok()]),
            sandbox,
            trees,
            Grader(FakeTestRunner([(0, _pass_log())])),
            store,
            cat,
            cfg,
            workdir=tmp_path / "work",
            secrets=(placeholder,),
        )
        rows = store.denials("run-1")
        assert placeholder not in repr(rows)
        assert [(row.denial.host, row.denial.binary) for row in rows] == [
            ("***.evil.example.com", "/bin/***")
        ]


class _Refused(_Sandbox):
    """The smoke test's sandbox, which says of every trial that it was refused as it was made to."""

    def __init__(self, said: EgressDenials) -> None:
        super().__init__()
        self.said = said

    def exec(self, handle: SandboxHandle, argv: Sequence[str], **asked: object) -> ExecResult:
        assert isinstance(handle, FakeHandle)
        handle.denial_snapshot = self.said
        return super().exec(handle, argv, **asked)


def test_refusals_a_sandbox_counted_and_did_not_keep_are_listed_under_their_reason(
    tmp_path: Path, catalog: tuple[Path, str]
) -> None:
    # A gateway keeps the first of a trial's refusals one by one and counts the rest, since
    # its state is read back through a call with a cap on its answer. Each refusal is in one
    # line of a run's listing: the ones kept as they were, the rest under their reason.
    cat_dir, repo = catalog
    config = _config(cat_dir, tmp_path / "work")
    at = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
    said = EgressDenials(
        (
            EgressDenial(
                at, "example.com", 443, "transparent_tcp_policy_denied", "/usr/local/bin/python3.12"
            ),
            EgressDenial(at, "httpbin.org", 0, "policy_dns_ineligible"),
        ),
        (
            ("transparent_tcp_policy_denied", 6),
            ("policy_dns_ineligible", 1),
            ("bad_credential", 800),
        ),
    )
    out = _run(config, _trees(tmp_path, repo), _Refused(said))
    assert (out.exit_code, out.completed_trials) == (0, 3), out.message
    assert out.run_id is not None
    # A refusal the sandbox only counted has no host, port or binary.
    only_counted = {"host": "", "port": 0, "binary": ""}
    # Three trials, each kept two and counted 5 and 800 beyond them.
    listed = [
        {"arm": "idle", **only_counted, "reason": "bad_credential", "count": 2400},
        {"arm": "idle", **only_counted, "reason": "transparent_tcp_policy_denied", "count": 15},
        {"arm": "idle", **_OPEN, "count": 3},
        {"arm": "idle", **_REFUSED, "count": 3},
    ]

    shown = io.StringIO()
    assert run_status(config, out.run_id, stream=shown) == 0
    text = shown.getvalue()
    assert "egress_denied: 2421" in text, text
    assert (
        "idle: bad_credential x2400 (only counted);"
        " transparent_tcp_policy_denied x15 (only counted);"
        " example.com:443 transparent_tcp_policy_denied x3 from /usr/local/bin/python3.12;"
        " httpbin.org:0 policy_dns_ineligible x3\n" in text
    ), text
    shown = io.StringIO()
    assert run_status(config, out.run_id, as_json=True, stream=shown) == 0
    assert json.loads(shown.getvalue())["egress_denials"] == listed

    shown = io.StringIO()
    assert run_report(config, out.run_id, stream=shown) == 0
    text = shown.getvalue()
    assert "egress_denied: 2421" in text, text
    assert (
        "    bad_credential x2400 (only counted)\n"
        "    transparent_tcp_policy_denied x15 (only counted)\n"
        "    example.com:443 transparent_tcp_policy_denied x3 from /usr/local/bin/python3.12\n"
        "    httpbin.org:0 policy_dns_ineligible x3\n" in text
    ), text
    shown = io.StringIO()
    assert run_report(config, out.run_id, as_json=True, stream=shown) == 0
    (arm,) = json.loads(shown.getvalue())["arms"]
    assert arm["egress_denials"] == [{k: v for k, v in row.items() if k != "arm"} for row in listed]
    assert arm["egress_denied"] == 2421

    with FileCatalog(config.catalog_path()) as cat:
        rows = EvalStore(cat).denials(out.run_id)
    # Within a trial: the ones it kept, in their order, then the rest under their reason.
    assert [(row.denial.host, row.denial.reason) for row in rows] == [
        ("example.com", "transparent_tcp_policy_denied"),
        ("httpbin.org", "policy_dns_ineligible"),
        ("", "transparent_tcp_policy_denied"),
        ("", "bad_credential"),
    ] * 3


def test_a_counted_refusal_s_reason_is_scrubbed_before_it_is_kept(tmp_path: Path) -> None:
    trees, task = _make_repo_and_task(tmp_path)
    cfg = _trial_config(tmp_path)
    with FileCatalog(tmp_path / "cat") as cat:
        store, trial = _setup_trial(cat)
        # A reason is the sandbox's text, as the host and the binary are, and a counted one
        # is kept as they are.
        placeholder = f"fake-placeholder-assay-eval-{trial.trial_id}-0"
        said = EgressDenials((), ((f"refused for {placeholder}", 3),))
        sandbox = FakeBackend(
            script=[FakeExecStep(result=ExecResult(0, False, "", "", False, 0.5), denials=said)]
        )
        run_trial(
            trial,
            task,
            cfg.arms[0],
            FakeAdapter(script=[_step_ok()]),
            sandbox,
            trees,
            Grader(FakeTestRunner([(0, _pass_log())])),
            store,
            cat,
            cfg,
            workdir=tmp_path / "work",
            secrets=(placeholder,),
        )
        rows = store.denials("run-1")
        assert placeholder not in repr(rows)
        assert [(row.denial.host, row.denial.reason) for row in rows] == [("", "refused for ***")]
