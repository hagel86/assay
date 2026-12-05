"""The OpenShell backend selected from config, and what a run on it does before a trial (EV21).

On the double: a run comes out as one on the fake backend does, its sandboxes are named for the
run and swept on a resume, no more run at once than the backend's limit, and a gateway that
does not answer or findings without the gate's passes stop it before anything is recorded.

The tasks, the agent and the judge are the smoke test's (``test_eval_smoke``).
"""

from __future__ import annotations

import hashlib
import io
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from test_eval_openshell_backend import _Docker
from test_eval_smoke import _Agent, _Judge, _repo, _Sandbox, _seed

from assay.catalog.store import FileCatalog
from assay.config.errors import ConfigError
from assay.eval.config import parse_eval_config
from assay.eval.grader import Grader
from assay.eval.run import RunOutcome, run_eval, run_report
from assay.eval.sandbox import openshell_backend
from assay.eval.sandbox.base import SandboxBackend
from assay.eval.sandbox.openshell_backend import (
    CliResult,
    OpenShellBackend,
    cli_runner,
)
from assay.eval.sandbox.openshell_gate import FINDINGS, GATE_ITEMS
from assay.eval.sandbox.registry import backend_for
from assay.eval.store import EvalStore
from assay.eval.trees import SourceTarget, TreeCache
from assay.eval.types import EvalConfig
from assay.testing.fake_openshell import FakeOpenShell, FakeSandbox

# The findings of a run that passed the gate, as the startup check reads them.
_PASSED = (
    "# OpenShell: what the spike has shown\n\n## 4. Results\n\n"
    "| # | Assumption | Result | What was found |\n|---|---|---|---|\n"
    + "".join(f"| {item} | an assumption | pass | what was found |\n" for item in (*GATE_ITEMS, 6))
)


def _config(cat_dir: Path, work: Path, *, max_parallel: int = 1, **sandbox: object) -> EvalConfig:
    return parse_eval_config(
        {
            "schema_version": 1,
            "catalog": f"file://{cat_dir}",
            "workdir": str(work),
            "epochs": 1,
            "max_parallel": max_parallel,
            "stats": {"seed": 11, "bootstrap": 200, "permutations": 200},
            "budget": {"max_trials": 20, "max_wall_hours": 1, "max_tokens": 1_000_000},
            "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/agent"]}},
            "arms": [{"id": "idle", "harness": "fake", "model": "m1"}],
            "sandbox": {"backend": "openshell", **sandbox},
        }
    )


def _trees(tmp_path: Path, repo: str) -> TreeCache:
    return TreeCache(tmp_path / "trees", provider_for=lambda _: SourceTarget(repo))


def _rows(config: EvalConfig, run_id: str) -> dict[tuple[str, str], tuple[object, ...]]:
    """What was recorded of a run's trials, by task and arm."""
    with FileCatalog(config.catalog_path()) as cat:
        rows = EvalStore(cat).trials(run_id)
    return {
        (row.task_id, row.arm_id): (row.outcome, row.score, row.error_code, row.flags)
        for row in rows
    }


@pytest.fixture(scope="module")
def catalog(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str]:
    """A catalog of the smoke test's four tasks, three of them public, and the repository."""
    tmp = tmp_path_factory.mktemp("openshell-run")
    repo, base_sha, test_patch, gold_patch = _repo(tmp)
    cat_dir = tmp / "cat"
    with FileCatalog(cat_dir) as cat:
        _seed(cat, base_sha, test_patch, gold_patch)
    return cat_dir, repo


@pytest.fixture
def passed(tmp_path: Path) -> Path:
    """The findings of a run that passed the gate, in a file."""
    where = tmp_path / "OPENSHELL.md"
    where.write_text(_PASSED, encoding="utf-8")
    return where


def _run(
    config: EvalConfig,
    trees: TreeCache,
    sandbox: SandboxBackend,
    findings: Path | None = None,
    **what: Any,
) -> RunOutcome:
    asked: dict[str, Any] = {"findings": findings} if findings is not None else {}
    return run_eval(
        config,
        adapter_factory=_Agent,
        sandbox=sandbox,
        trees=trees,
        grader=Grader(_Judge()),
        **asked,
        **what,
    )


def test_a_run_on_the_backend_comes_out_as_one_on_the_fake_backend_does(
    tmp_path: Path, catalog: tuple[Path, str], passed: Path
) -> None:
    cat_dir, repo = catalog
    config = _config(cat_dir, tmp_path / "work")
    cli = FakeOpenShell()
    out = _run(config, _trees(tmp_path, repo), OpenShellBackend(cli=cli, docker=_Docker()), passed)
    assert (out.exit_code, out.status, out.completed_trials) == (0, "finished", 3), out.message
    # The same trials as on the fake backend, with the same outcomes.
    other = _run(
        replace(config, workdir=str(tmp_path / "work-fake")),
        _trees(tmp_path, repo),
        _Sandbox(),
    )
    assert out.run_id is not None and other.run_id is not None
    mine, theirs = _rows(config, out.run_id), _rows(config, other.run_id)
    assert len(mine) == 3 and mine == theirs
    assert {row[0] for row in mine.values()} == {"failed_tests"}
    with FileCatalog(config.catalog_path()) as cat:
        run = EvalStore(cat).get_run(out.run_id)
        assert run is not None and run.sandbox_backend == "openshell"
    # Every sandbox was named for the run, and none is left.
    tag = hashlib.sha256(out.run_id.encode()).hexdigest()[:8]
    assert cli.policies and all(name.startswith(f"assay-{tag}-") for name in cli.policies)
    assert cli.sandboxes == {}
    # This backend counts no tokens: the report says so, and calls the cap unenforced.
    shown = io.StringIO()
    assert run_report(config, out.run_id, stream=shown) == 0
    assert "tokens: unmeasured  token_cap: 1000000 not fully enforced" in shown.getvalue()


def test_the_config_selects_the_backend_and_names_the_cli_and_its_workspace(
    tmp_path: Path, catalog: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    cat_dir, _ = catalog
    config = _config(
        cat_dir,
        tmp_path,
        openshell={"binary": "/opt/openshell/bin/openshell", "workspace": "trials"},
    )
    assert isinstance(backend_for("openshell", config), OpenShellBackend)
    # The CLI that runs is the one named, under the workspace named.
    seen: dict[str, object] = {}

    def runner(
        argv: list[str], env: dict[str, str], timeout: float, stdin: bytes | None, cap: int
    ) -> tuple[int, bytes, bytes, bool]:
        seen.update(argv=list(argv), env=dict(env))
        return (0, b"", b"", False)

    monkeypatch.setattr(openshell_backend, "streaming_runner_bytes", runner)
    monkeypatch.setattr(openshell_backend, "openshell_child_env", lambda: {"PATH": "/bin"})
    cli_runner("/opt/openshell/bin/openshell", workspace="trials")(
        ["sandbox", "list"], stdin=None, timeout=1, max_output_bytes=16
    )
    assert seen == {
        "argv": ["/opt/openshell/bin/openshell", "sandbox", "list"],
        "env": {"PATH": "/bin", "OPENSHELL_WORKSPACE": "trials"},
    }
    with pytest.raises(ConfigError, match="unknown backend"):
        backend_for("no-such-backend", config)


def test_max_parallel_above_the_backend_s_limit_is_clamped_with_a_note(
    tmp_path: Path, catalog: tuple[Path, str], passed: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cat_dir, repo = catalog
    config = _config(cat_dir, tmp_path / "work", max_parallel=4, openshell={"max_parallel": 1})
    cli = FakeOpenShell()
    out = _run(
        config,
        _trees(tmp_path, repo),
        OpenShellBackend(cli=cli, docker=_Docker()),
        passed,
        workers=4,
    )
    assert (out.exit_code, out.completed_trials) == (0, 3), out.message
    assert cli.most_at_once == 1
    said = capsys.readouterr().err
    assert "max_parallel 4" in said and "openshell" in said.lower()
    assert "1" in said


def test_a_gateway_that_does_not_answer_stops_the_run_before_anything_is_recorded(
    tmp_path: Path, catalog: tuple[Path, str], passed: Path
) -> None:
    cat_dir, repo = catalog
    config = _config(cat_dir, tmp_path / "work")
    cli = FakeOpenShell(fail={"list": (1, "Error: connect error: transport error")})
    out = _run(config, _trees(tmp_path, repo), OpenShellBackend(cli=cli, docker=_Docker()), passed)
    assert (out.exit_code, out.status, out.run_id) == (1, "failed", None)
    assert out.message is not None and "does not answer" in out.message
    assert "connect error: transport error" in out.message
    # Asked once whether it is there; nothing made.
    assert [call[:2] for call in cli.calls] == [["sandbox", "list"]]


def test_a_gateway_that_stops_answering_before_the_first_trial_stops_the_run(
    tmp_path: Path, catalog: tuple[Path, str], passed: Path
) -> None:
    cat_dir, repo = catalog
    config = _config(cat_dir, tmp_path / "work")
    down = "Error: connect error: transport error"

    class AnswersOnce(FakeOpenShell):
        """The gateway answers the startup check and is gone by the sweep."""

        def _failing(self, kind: str) -> CliResult | None:
            listed = sum(call[:2] == ["sandbox", "list"] for call in self.calls)
            if kind == "list" and listed > 1:
                return CliResult(1, b"", down.encode(), False)
            return super()._failing(kind)

    cli = AnswersOnce()
    out = _run(config, _trees(tmp_path, repo), OpenShellBackend(cli=cli, docker=_Docker()), passed)
    assert (out.exit_code, out.status) == (1, "failed")
    assert out.message is not None and down in out.message, out.message
    assert [call[:2] for call in cli.calls] == [["sandbox", "list"], ["sandbox", "list"]]
    # Nothing was made, and the run, which was recorded by then, says it failed.
    assert cli.policies == {}
    assert out.run_id is not None
    with FileCatalog(config.catalog_path()) as cat:
        run = EvalStore(cat).get_run(out.run_id)
        assert run is not None and run.status == "failed"


def test_findings_without_the_gate_s_passes_stop_the_run_before_anything_is_recorded(
    tmp_path: Path, catalog: tuple[Path, str]
) -> None:
    cat_dir, repo = catalog
    config = _config(cat_dir, tmp_path / "work")
    cli = FakeOpenShell()
    backend = OpenShellBackend(cli=cli, docker=_Docker())
    trees = _trees(tmp_path, repo)
    # Item 3 failed, item 4 was only recorded, item 9 has no row.
    said = {1: "pass", 2: "pass", 3: "fail", 4: "recorded", 5: "pass", 6: "pass"}
    shut = tmp_path / "OPENSHELL.md"
    shut.write_text(
        "# Findings\n\n## 4. Results\n\n| # | Assumption | Result | What was found |\n"
        "|---|---|---|---|\n"
        + "".join(
            f"| {item} | an assumption | {result} | what was found |\n"
            for item, result in said.items()
        ),
        encoding="utf-8",
    )
    out = _run(config, trees, backend, shut)
    assert (out.exit_code, out.run_id) == (1, None)
    assert out.message is not None
    for part in ("3 (fail)", "4 (recorded)", "9 (no row)", str(shut)):
        assert part in out.message, out.message
    assert "1 (" not in out.message and "2 (" not in out.message
    # And findings that are not there to be read.
    out = _run(config, trees, backend, tmp_path / "none.md")
    assert out.exit_code == 1
    assert out.message is not None and "cannot be read" in out.message
    assert all(call[:2] == ["sandbox", "list"] for call in cli.calls)
    # Where the findings are looked for by default.
    assert FINDINGS == Path("docs") / "OPENSHELL.md"


def test_a_resume_sweeps_what_a_crashed_start_of_the_run_left(
    tmp_path: Path, catalog: tuple[Path, str], passed: Path
) -> None:
    cat_dir, repo = catalog
    config = _config(cat_dir, tmp_path / "work")
    cli = FakeOpenShell()
    backend = OpenShellBackend(cli=cli, docker=_Docker())
    trees = _trees(tmp_path, repo)
    out = _run(config, trees, backend, passed)
    assert out.exit_code == 0 and out.run_id is not None
    run_id = out.run_id
    # What a crash before this one left: one of this run's sandboxes, and one of another run's.
    tag = hashlib.sha256(run_id.encode()).hexdigest()[:8]
    mine, theirs = f"assay-{tag}-abcd", "assay-ffffffff-abcd"
    for name in (mine, theirs):
        cli.sandboxes[name] = FakeSandbox(name=name, image="sha256:" + "a" * 64)
    again = _run(config, trees, backend, passed, resume=run_id)
    assert (again.exit_code, again.status, again.run_id) == (0, "finished", run_id), again.message
    assert mine not in cli.sandboxes
    assert theirs in cli.sandboxes
