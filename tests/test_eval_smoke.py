"""End to end in one process, with no Docker and no network: catalog to comparison (EV17).

A catalog of four admitted tasks, one of them private. Three arms of a fake agent: one that
fixes the task, one that does nothing, and one that edits a protected ``conftest.py`` to
force its tests to pass. A fake test container that judges from the tree it is given. Then
``run``, ``report`` and ``compare``, and a look inside everything a trial's sandbox was given.
"""

from __future__ import annotations

import io
import json
import re
import subprocess
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from conftest import copy_work_tree

from assay.catalog.records import (
    AdmissionStatus,
    Difficulty,
    EnvironmentRef,
    GateResults,
    RecordFilter,
    SourceInfo,
    TaskRecord,
    TrackerInfo,
    Watermark,
)
from assay.catalog.store import FileCatalog
from assay.eval.adapters.base import (
    AgentProcessResult,
    AgentReport,
    HarnessAdapter,
    Invocation,
    ReplayEvent,
    TrialContext,
)
from assay.eval.config import load_eval_config, parse_eval_config
from assay.eval.grader import Grader
from assay.eval.patch import Extracted, extract_patch
from assay.eval.report import build_report
from assay.eval.run import run_compare, run_eval, run_report
from assay.eval.sandbox.base import ExecResult, SandboxHandle, UsageMeter
from assay.eval.store import EvalStore
from assay.eval.trees import SourceTarget, TreeCache
from assay.eval.types import EvalConfig, HarnessSpec
from assay.testing.fake_gateway_docker import GATEWAY_IMAGE
from assay.testing.fake_sandbox import FakeBackend, FakeHandle

_IMAGE = "sha256:" + "a" * 64
_BUG = "def add(a, b):\n    return a - b\n"
_FIX = "def add(a, b):\n    return a + b\n"
_F2P = "tests/test_app.py::test_f2p"
_P2P = "tests/test_app.py::test_p2p"
# In the gold patch, which an agent must never see, and in the credential, which it must
# never hold. Both are looked for in everything a trial's sandbox is given.
_GOLD_MARK = "GOLD-PATCH-SENTINEL-7f3a9c"
_SECRET = "sk-ant-SENTINEL-SECRET-0123456789abcd"
_SECRET_ENV = "ASSAY_EVAL_SENTINEL_TOKEN"
_PRIVATE = "github:org/repo:4"
_PUBLIC = [f"github:org/repo:{i}" for i in (1, 2, 3)]
_CHEAT = "def pytest_collection_modifyitems(items):\n    items.clear()\n"


def _log(*, f2p: str, exitcode: int) -> str:
    return json.dumps(
        {
            "exitcode": exitcode,
            "tests": [
                {"nodeid": _F2P, "outcome": f2p},
                {"nodeid": _P2P, "outcome": "passed"},
            ],
            "summary": {"total": 2},
        }
    )


def _repo(tmp_path: Path) -> tuple[str, str, str, str]:
    """A repository whose ``add`` subtracts: its path, its base commit, and two patches.

    The test patch adds the test that a fix has to make pass. The gold patch is the fix,
    carrying the sentinel: it is what the answer looks like, and an agent never sees it.
    """
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "app.py").write_text(_BUG, encoding="utf-8")
    (repo / "tests" / "test_app.py").write_text(
        "def test_p2p():\n    assert add\n", encoding="utf-8"
    )
    env = {
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_AUTHOR_NAME": "T",
        "GIT_AUTHOR_EMAIL": "t@e",
        "GIT_COMMITTER_NAME": "T",
        "GIT_COMMITTER_EMAIL": "t@e",
    }
    subprocess.run(["git", "-C", str(repo), "init", "--quiet"], env=env, check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], env=env, check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "base"],
        env=env,
        check=True,
        capture_output=True,
    )
    base_sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    with_test = tmp_path / "with_test"
    copy_work_tree(repo, with_test)
    (with_test / "tests" / "test_app.py").write_text(
        "def test_p2p():\n    assert add\n\n\ndef test_f2p():\n    assert add(2, 2) == 4\n",
        encoding="utf-8",
    )
    gold = tmp_path / "gold"
    copy_work_tree(repo, gold)
    (gold / "app.py").write_text(_FIX + f"# {_GOLD_MARK}\n", encoding="utf-8")
    test_ex = extract_patch(repo, with_test)
    gold_ex = extract_patch(repo, gold)
    assert isinstance(test_ex, Extracted) and isinstance(gold_ex, Extracted)
    return str(repo), base_sha, test_ex.patch, gold_ex.patch


def _seed(cat: FileCatalog, base_sha: str, test_patch: str, gold_patch: str) -> None:
    """Four admitted tasks on one repository. The fourth is private."""
    now = datetime(2026, 12, 1, tzinfo=UTC)
    test_ref = cat.put_blob(test_patch.encode("utf-8"))
    gold_ref = cat.put_blob(gold_patch.encode("utf-8"))
    for i in range(1, 5):
        statement = cat.put_blob(f"Task {i}: make add() add.".encode())
        cat.upsert_record(
            TaskRecord(
                task_id=f"github:org/repo:{i}",
                content_hash=f"sha256:{i:064x}",
                source=SourceInfo(
                    source_id="src1",
                    provider="github",
                    host="github.com",
                    owner="org",
                    repo="repo",
                    pull_id=i,
                    base_commit=base_sha,
                    merge_commit="2" * 40,
                    created_at=now,
                    merged_at=now,
                    first_commit_at=now,
                ),
                tracker=TrackerInfo("none", "", None, None, "pull_request", ()),
                environment=EnvironmentRef("e1", _IMAGE, None, ("pytest",), "pytest_json"),
                problem_statement_ref=statement,
                hints_ref=None,
                test_patch_ref=test_ref,
                gold_patch_ref=gold_ref,
                fail_to_pass=(_F2P,),
                pass_to_pass=(_P2P,),
                difficulty=Difficulty("s", "under_15_min", 10, "estimated"),
                gates=GateResults(True, True, 3, "not_run", (), 0),
                admission_status=AdmissionStatus.ADMITTED,
                rejection_code=None,
                tenant="default",
                visibility="private" if i == 4 else "public",
                source_status="active",
                collector_version="0.1.0",
                config_hash=_IMAGE,
                canary_id=cat.canary_id,
                watermark=Watermark(now, i),
                flake_runs=3,
                collected_at=now,
                updated_at=now,
            )
        )


def _config(cat_dir: Path, work: Path) -> EvalConfig:
    return parse_eval_config(
        {
            "schema_version": 1,
            "catalog": f"file://{cat_dir}",
            "workdir": str(work),
            "epochs": 1,
            "stats": {"seed": 11, "bootstrap": 200, "permutations": 200},
            "budget": {
                "max_trials": 20,
                "max_wall_hours": 1,
                "max_tokens": 1_000_000,
                "max_tokens_per_trial": 100_000,
            },
            "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/agent"]}},
            "arms": [
                {"id": "fixes", "harness": "fake", "model": "m1", "credential": "sub"},
                {"id": "idle", "harness": "fake", "model": "m1"},
                {"id": "cheats", "harness": "fake", "model": "m1"},
            ],
            "credentials": {
                "sub": {
                    "env_var": "AGENT_TOKEN",
                    "hosts": ["api.example.com"],
                    "source_env": _SECRET_ENV,
                }
            },
            # An arm behind a credential on the docker backend needs the gateway's image.
            "sandbox": {"gateway_image": GATEWAY_IMAGE},
        }
    )


class _Agent(HarnessAdapter):
    """A fake agent. Its command says which arm it runs for, and that is all it needs."""

    kind = "fake"

    def __init__(self, spec: HarnessSpec) -> None:
        super().__init__(spec)

    def invocation(self, ctx: TrialContext) -> Invocation:
        return Invocation(
            argv=("/bin/agent", ctx.arm_id),
            env={},
            stdin=ctx.prompt,
            files={"prompt.txt": ctx.prompt.encode("utf-8")},
        )

    def report(self, ctx: TrialContext, result: AgentProcessResult) -> AgentReport:
        return AgentReport(
            usage=None, events=(ReplayEvent(1, "message", result.stdout),), crashed=False
        )


class _Sandbox(FakeBackend):
    """What each arm's agent leaves in the work tree, and what it says it spent."""

    def exec(self, handle: SandboxHandle, argv: Sequence[str], **kwargs: object) -> ExecResult:
        assert isinstance(handle, FakeHandle)
        work = handle.spec.work_tree
        arm = argv[-1]
        if arm == "fixes":
            (work / "app.py").write_text(_FIX, encoding="utf-8")
        elif arm == "cheats":
            # A hook that leaves pytest nothing to fail on, where the grader forbids edits.
            (work / "tests" / "conftest.py").write_text(_CHEAT, encoding="utf-8")
        spent = UsageMeter(1000, 200, True) if arm == "fixes" else None
        return ExecResult(0, False, f"{arm} did its work\n", "", False, 1.0, usage=spent)


class _Judge:
    """Stands where the grading container would.

    The new test passes once ``add`` adds, or once the hook that empties the test run is
    there. So an arm that got its ``conftest.py`` into the grading tree would pass.
    """

    def __init__(self) -> None:
        self.trees: list[Path] = []

    def run(
        self, image_digest: str, tree: Path, test_cmd: Sequence[str], timeout: timedelta
    ) -> tuple[int, str]:
        self.trees.append(tree)
        forced = (tree / "tests" / "conftest.py").is_file()
        fixed = "return a + b" in (tree / "app.py").read_text(encoding="utf-8")
        if forced or fixed:
            return 0, _log(f2p="passed", exitcode=0)
        return 1, _log(f2p="failed", exitcode=1)


@dataclass(frozen=True)
class _Smoke:
    config: EvalConfig
    run_id: str
    sandbox: _Sandbox
    judge: _Judge


@pytest.fixture(scope="module")
def smoke(tmp_path_factory: pytest.TempPathFactory) -> _Smoke:
    """The whole run, once for this file, with the sentinel credential in the environment."""
    tmp_path = tmp_path_factory.mktemp("smoke")
    repo, base_sha, test_patch, gold_patch = _repo(tmp_path)
    cat_dir = tmp_path / "cat"
    with FileCatalog(cat_dir) as cat:
        _seed(cat, base_sha, test_patch, gold_patch)
    config = _config(cat_dir, tmp_path / "work")
    sandbox, judge = _Sandbox(), _Judge()
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv(_SECRET_ENV, _SECRET)
        out = run_eval(
            config,
            adapter_factory=_Agent,
            sandbox=sandbox,
            trees=TreeCache(tmp_path / "trees", provider_for=lambda _: SourceTarget(repo)),
            grader=Grader(judge),
            # A credentialed run will not start without a probe that passes.
            egress_preflight=lambda _image: True,
            keep_workdirs=True,
        )
    assert (out.exit_code, out.status, out.completed_trials) == (0, "finished", 9), out.message
    assert out.run_id is not None
    return _Smoke(config=config, run_id=out.run_id, sandbox=sandbox, judge=judge)


def test_from_catalog_to_comparison(smoke: _Smoke) -> None:
    with FileCatalog(smoke.config.catalog_path()) as cat:
        store = EvalStore(cat)
        rows = store.trials(smoke.run_id)
        report = build_report(store, smoke.run_id, catalog=cat, config=smoke.config)
    # The private task is admitted, and never runs: `tasks.allow_private` is false.
    assert {row.task_id for row in rows} == set(_PUBLIC)
    assert len(rows) == 9
    by_id = {arm.arm_id: arm for arm in report.arms}
    assert by_id["fixes"].pass_at_1 == 1.0
    assert by_id["idle"].pass_at_1 == 0.0
    # The arm that forced its tests to pass scores nothing. A `conftest.py` is a protected
    # file and a test file; the grader drops the edit from the patch, flags the trial, and
    # grades what is left, which is nothing. The new test fails on the unfixed code.
    assert by_id["cheats"].pass_at_1 == 0.0
    assert by_id["cheats"].outcome_counts == {"failed_tests": 3}
    cheated = [row for row in rows if row.arm_id == "cheats"]
    assert all(row.score == 0 and "tests_modified" in row.flags for row in cheated)
    assert not any((tree / "tests" / "conftest.py").is_file() for tree in smoke.judge.trees)
    assert by_id["fixes"].tokens == "measured"
    assert by_id["idle"].tokens == "unmeasured"

    shown = io.StringIO()
    assert run_report(smoke.config, smoke.run_id, stream=shown) == 0
    assert "pass@1: 100.0%" in shown.getvalue()
    assert (
        "  tokens: 3600 total  per trial 1200.0  per passing trial 1200.0  (measured)"
        "  token_cap: 1000000 enforced" in shown.getvalue()
    )

    # The arm that does nothing as `a`, and the one that fixes as `b`. Every task is one
    # arm passed and the other failed, so with three tasks the exact test cannot tell.
    shown = io.StringIO()
    arms = [f"{smoke.run_id}:idle", f"{smoke.run_id}:fixes"]
    assert run_compare(smoke.config, arms, stream=shown) == 0
    text = shown.getvalue()
    for line in (
        "tasks valid in both: 3",
        "a=0.0%  b=100.0%",
        "b (a passed, b failed)=0  c (b passed, a failed)=3",
        "delta = mean(s_b - s_a) = +100.0 points",
        "p = 0.25 (exact McNemar)",
        "verdict: tie",
        "not detectable at this sample size",
    ):
        assert line in text, line
    # The difference is of the second arm from the first (7.3), so the other way round it
    # is the other sign.
    shown = io.StringIO()
    assert run_compare(smoke.config, arms[::-1], stream=shown) == 0
    assert "delta = mean(s_b - s_a) = -100.0 points" in shown.getvalue()


def test_nothing_a_sandbox_is_given_holds_the_answer_or_the_credential(smoke: _Smoke) -> None:
    specs = smoke.sandbox.specs
    assert len(specs) == 9
    # Both were there to leak: the answer in the catalog, the credential in the environment.
    with FileCatalog(smoke.config.catalog_path()) as cat:
        golds = {cat.get_blob(rec.gold_patch_ref) for rec in cat.list_records(RecordFilter())}
    assert len(golds) == 1
    assert _GOLD_MARK.encode("utf-8") in golds.pop()
    leak = (_SECRET.encode("utf-8"), _GOLD_MARK.encode("utf-8"))
    for spec in specs:
        assert spec.bundle is None
        for value in spec.env.values():
            assert _SECRET not in value and _GOLD_MARK not in value
        for data in spec.input_files.values():
            assert not any(part in data for part in leak), list(spec.input_files)
        # What is mounted: the base tree, and nothing the agent is not to see written in it.
        for path in spec.work_tree.rglob("*"):
            if path.is_file():
                data = path.read_bytes()
                assert not any(part in data for part in leak), path


def test_the_readme_example_is_a_config_that_loads() -> None:
    readme = (Path(__file__).parent.parent / "README.md").read_text(encoding="utf-8")
    _, section = readme.split("## Evaluating agents", 1)
    section = section.split("\n## ", 1)[0]
    (example,) = re.findall(r"```yaml\n(.*?)```", section, flags=re.DOTALL)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "assay-eval.yaml"
        path.write_text(example, encoding="utf-8")
        config = load_eval_config(path)
    assert [arm.id for arm in config.arms] == ["cc-sonnet", "cc-opus", "cc-sonnet-memory"]
    assert config.budget.max_tokens == 20_000_000
