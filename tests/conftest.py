"""Shared builders for fully populated records used by the type and serde tests."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Generator, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import UUID

import pytest

import assay
from assay.catalog.records import (
    AdmissionStatus,
    Difficulty,
    EnvironmentRef,
    GateResults,
    SourceInfo,
    TaskRecord,
    TrackerInfo,
    Watermark,
)
from assay.types import (
    AdapterCapabilities,
    Event,
    EventKind,
    ModelPin,
    NetworkPolicy,
    Outcome,
    PreparedRun,
    Resources,
    RunConfig,
    RunHandle,
    RunResult,
    TaskSpec,
    TestAccess,
    Tier,
    TimeBudget,
    Timing,
    TokenUsage,
)

TICKET_CREATED = datetime(2026, 11, 12, 10, 0, tzinfo=UTC)
CREATED = datetime(2026, 11, 14, 9, 12, tzinfo=UTC)
FIRST_COMMIT = datetime(2026, 11, 15, 8, 2, tzinfo=UTC)
MERGED = datetime(2026, 11, 16, 15, 40, tzinfo=UTC)
COLLECTED = datetime(2026, 11, 17, 6, 0, tzinfo=UTC)
RUN_ID = UUID("0f2d9c1e-6b3a-4c5d-8e7f-9a0b1c2d3e4f")
IMAGE_DIGEST = "sha256:" + "5c9d" * 16
BLOB_A = "sha256:" + "41ab" * 16
BLOB_B = "sha256:" + "0b31" * 16

# The tests of a run in which every test is to run (tests/test_must_run.py) run pytest again.
pytest_plugins = ["pytester"]

# Whether this run is one in which every test is to run, as CI's Docker job is: what a Docker
# test needs is there for it, so a test that skipped would be one that did not run, said as
# nothing. Set to 1, it fails the run instead (the two hooks below).
MUST_RUN = "ASSAY_TEST_MUST_RUN"


def _skipped_where_every_test_is_to_run(
    report: pytest.TestReport | pytest.CollectReport,
) -> str | None:
    """Why ``report`` is a skip that fails this run, or None when it is none: the run is not
    one in which every test is to run, the report is no skip, or the failure was expected,
    which is a test that ran."""
    if os.environ.get(MUST_RUN) != "1" or not report.skipped or hasattr(report, "wasxfail"):
        return None
    said = report.longrepr
    if isinstance(said, (tuple, list)):
        said = said[-1]
    # pytest's own word for it comes before the reason; the message has its own.
    return str(said).removeprefix("Skipped: ")


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport | None, pytest.TestReport | None]:
    """A test that skipped fails the run where every test is to run, saying why it skipped."""
    report = yield
    if report is not None and (why := _skipped_where_every_test_is_to_run(report)) is not None:
        report.outcome = "failed"
        report.longrepr = f"it skipped, and every test was to run in this one: {why}"
    return report


@pytest.hookimpl(wrapper=True)
def pytest_collectreport(report: pytest.CollectReport) -> Generator[None, object, object]:
    """A file given up whole is an error of collection where every test is to run: counted as
    one skipped, it would pass for a file of tests that had run."""
    if (why := _skipped_where_every_test_is_to_run(report)) is not None:
        report.outcome = "failed"
        report.longrepr = f"it was given up whole, and every test was to run in this one: {why}"
    return (yield)


def make_task_spec(**overrides: object) -> TaskSpec:
    fields: dict[str, object] = {
        "task_id": "github:acme/payments-core:4821",
        "repo_id": "github:acme/payments-core",
        "family_id": "github:acme/payments-core",
        "tier": Tier.MEDIUM,
        "human_minutes": 30,
        "image": "registry.example.net/assay/payments-core@sha256:" + "5c9d" * 16,
        "base_commit": "3c1a2b4d5e6f708192a3b4c5d6e7f8091a2b3c4d",
        "problem_statement": "Refunds are retried twice when the gateway times out.",
        "requirements_brief": "A timed-out refund is retried at most once.",
        "instruction_template_id": "strict-v1",
        "test_cmd": ("python", "-m", "pytest", "tests"),
        "fail_to_pass": ("tests/test_refund.py::test_retry_twice",),
        "pass_to_pass": ("tests/test_refund.py::test_success", "tests/test_refund.py::test_void"),
        "test_patch_ref": BLOB_B,
        "gold_patch_ref": BLOB_A,
        "test_access": TestAccess.READ_ONLY,
        "network": NetworkPolicy.MODEL_API_ONLY,
        "resources": Resources(
            cpu_guaranteed=1.0, mem_guaranteed_gb=2.0, cpu_limit=2.0, mem_limit_gb=4.0
        ),
        "budget": TimeBudget(wall_seconds=1800, working_seconds=1500),
        "created_at": CREATED,
        "merged_at": MERGED,
        "variant_of": "github:acme/payments-core:4820",
        "impossible": False,
        "canary_id": "4f0c9d1e-7b2a-4c3d-9e8f-1a2b3c4d5e6f",
    }
    fields.update(overrides)
    return TaskSpec(**fields)  # type: ignore[arg-type]


def make_run_config(**overrides: object) -> RunConfig:
    main_pin = ModelPin(
        requested_name="claude-sonnet-5-5",
        resolved_name="claude-sonnet-5-5-20261101",
        release_date=date(2026, 11, 1),
        knowledge_cutoff=date(2026, 6, 1),
    )
    background_pin = ModelPin(
        requested_name="claude-haiku-5-5",
        resolved_name="claude-haiku-5-5-20261001",
        release_date=None,
        knowledge_cutoff=None,
    )
    fields: dict[str, object] = {
        "run_id": RUN_ID,
        "task_id": "github:acme/payments-core:4821",
        "epoch": 2,
        "adapter_name": "claude-code",
        "adapter_version": "0.3.0",
        "hut_version": "2.1.14",
        "models": {"main": main_pin, "background": background_pin},
        "reasoning_effort": "high",
        "thinking": True,
        "temperature": None,
        "permission_mode": "unattended",
        "seed": 7,
        "proxy_endpoint": "http://127.0.0.1:8765",
        "system_prompt_ref": "sha256:" + "aa02" * 16,
        "limits": TimeBudget(wall_seconds=1800, working_seconds=1500),
        "labels": {"arm": "control", "cohort": "mvp"},
    }
    fields.update(overrides)
    return RunConfig(**fields)  # type: ignore[arg-type]


def make_run_result(**overrides: object) -> RunResult:
    fields: dict[str, object] = {
        "run_id": RUN_ID,
        "task_id": "github:acme/payments-core:4821",
        "epoch": 2,
        "outcome": Outcome.PASSED,
        "valid_reward": True,
        "patch_ref": "sha256:" + "ee07" * 16,
        "f2p_passed": 1,
        "f2p_total": 1,
        "p2p_passed": 2,
        "p2p_total": 2,
        "test_exit_code": 0,
        "timing": Timing(
            wall_seconds=812.5,
            working_seconds=640.25,
            provider_wait_seconds=95.0,
            permission_wait_seconds=0.0,
            human_active_seconds=0.0,
        ),
        "permission_denials": 0,
        "human_interventions": 0,
        "tokens": {
            "main": TokenUsage(
                input=120_000, output=8_400, reasoning=2_100, cache_read=60_000, cache_write=4_000
            ),
            "background": TokenUsage(
                input=900, output=120, reasoning=0, cache_read=0, cache_write=0
            ),
        },
        "cost_usd": 1.2345,
        "model_calls": 41,
        "tool_calls": 97,
        "turns": 38,
        "protocol_retries": 2,
        "files_changed": 3,
        "lines_changed": 118,
        "protected_paths_touched": ("tests/conftest.py",),
        "eval_awareness_suspected": False,
        "config_fingerprint": "sha256:" + "beef" * 16,
        "event_log_ref": "sha256:" + "cafe" * 16,
        "error": None,
    }
    fields.update(overrides)
    return RunResult(**fields)  # type: ignore[arg-type]


def make_task_record(**overrides: object) -> TaskRecord:
    fields: dict[str, object] = {
        "task_id": "github:acme/payments-core:4821",
        "content_hash": "sha256:" + "9f2c" * 16,
        "source": SourceInfo(
            source_id="payments-core",
            provider="github",
            host="github.com",
            owner="acme",
            repo="payments-core",
            pull_id=4821,
            base_commit="3c1a2b4d5e6f708192a3b4c5d6e7f8091a2b3c4d",
            merge_commit="b77e1f2e3d4c5b6a7988070615243344a5b6c7d8",
            created_at=CREATED,
            merged_at=MERGED,
            first_commit_at=FIRST_COMMIT,
        ),
        "tracker": TrackerInfo(
            kind="jira",
            host="https://acme.atlassian.net",
            ticket_id="PAY-123",
            ticket_created_at=TICKET_CREATED,
            statement_source="ticket",
            link_sources=("dev_panel", "regex:title"),
        ),
        "environment": EnvironmentRef(
            environment_id="payments-core@3c1a",
            image_digest=IMAGE_DIGEST,
            dockerfile_ref="sha256:" + "d0c0" * 16,
            test_cmd=("python", "-m", "pytest", "tests"),
            log_parser="pytest_json",
        ),
        "problem_statement_ref": BLOB_A,
        "hints_ref": "sha256:" + "7d10" * 16,
        "test_patch_ref": BLOB_B,
        "gold_patch_ref": "sha256:" + "ee07" * 16,
        "fail_to_pass": ("tests/test_refund.py::test_retry_twice",),
        "pass_to_pass": ("tests/test_refund.py::test_success",),
        "difficulty": Difficulty(
            size="s", human_bucket="15_min_1_h", human_minutes=30, human_origin="estimated"
        ),
        "gates": GateResults(
            g1_oracle=True,
            g2_pre_fix_failure=True,
            g3_flake_runs=3,
            g4_exploit="not_run",
            leak_flags=(),
            redactions=1,
        ),
        "admission_status": AdmissionStatus.ADMITTED,
        "rejection_code": None,
        "tenant": "payments",
        "visibility": "private",
        "source_status": "active",
        "collector_version": "1.0.0+sha.4be1c90",
        "config_hash": "sha256:" + "aa02" * 16,
        "canary_id": "4f0c9d1e-7b2a-4c3d-9e8f-1a2b3c4d5e6f",
        "watermark": Watermark(last_merged_at=MERGED, last_pull_number=4821),
        "flake_runs": 3,
        "collected_at": COLLECTED,
        "updated_at": COLLECTED,
        "data_classification": "internal",
    }
    fields.update(overrides)
    return TaskRecord(**fields)  # type: ignore[arg-type]


def make_run_handle() -> RunHandle:
    events = [
        Event(
            seq=0,
            ts=MERGED,
            kind=EventKind.RUN_STARTED,
            span_id="s0",
            parent_span_id=None,
            data={"cwd": "/work", "attempt": 1},
        ),
        Event(
            seq=1,
            ts=MERGED,
            kind=EventKind.TOOL_CALL,
            span_id="s1",
            parent_span_id="s0",
            agent="main",
            model="claude-sonnet-5-5-20261101",
            data={"tool": "edit", "path": "refund.py"},
            content_ref="sha256:" + "1111" * 16,
        ),
    ]
    return RunHandle(
        prepared=PreparedRun(
            sandbox_id="sbx-01", workdir="/work", env={"ASSAY_TASK": "4821", "PYTHON": "python3"}
        ),
        events=events,
    )


@pytest.fixture
def task_spec() -> TaskSpec:
    return make_task_spec()


@pytest.fixture
def run_config() -> RunConfig:
    return make_run_config()


@pytest.fixture
def run_result() -> RunResult:
    return make_run_result()


@pytest.fixture
def run_handle() -> RunHandle:
    return make_run_handle()


@pytest.fixture
def task_record() -> TaskRecord:
    return make_task_record()


def make_capabilities() -> AdapterCapabilities:
    return AdapterCapabilities(
        can_pin_hut_version=True,
        headless=True,
        transcript_source="native_stream",
        exposes_reasoning="raw",
        can_disable_web_search=True,
        can_set_reasoning_effort=True,
        can_enforce_read_only_tests=False,
        unattended_mode=True,
        uses_model_proxy=True,
        tool_counts_verified=True,
        integrations=("ide", "browser_extension"),
        declared_confound=None,
    )


GIT_ENV = {
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Assay Test",
    "GIT_AUTHOR_EMAIL": "assay@example.invalid",
    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00+00:00",
    "GIT_COMMITTER_NAME": "Assay Test",
    "GIT_COMMITTER_EMAIL": "assay@example.invalid",
    "GIT_COMMITTER_DATE": "2026-01-01T00:00:00+00:00",
}


# No test of the default suite calls the real docker. One that reached the daemon could
# remove what a run in progress left in it, and passed or failed by what the machine had
# running. A test not marked ``integration`` or ``openshell`` has a fake docker first on the
# PATH: it writes down how it was called, and fails. A test that called it fails on that and
# says how. In the default suite the fake is first from before anything is collected, since
# importing a module can call docker too.
LIVE_MARKERS = ("integration", "openshell")
_fake_docker: Path | None = None
_active_sessions = 0


def fake_docker() -> Path:
    """The directory holding the fake ``docker``, made on first use and removed when the run
    is over. Its ``calls`` file has a line for each call, as the shell was given it."""
    active = sys.modules.get(__name__)
    if (
        active is not None
        and active.__dict__ is not globals()
        and getattr(active, "__file__", None) == __file__
    ):
        active_fn = getattr(active, "fake_docker", None)
        if callable(active_fn):
            res = active_fn()
            if isinstance(res, Path):
                return res
    global _fake_docker
    if _fake_docker is None:
        _fake_docker = Path(tempfile.mkdtemp(prefix="assay-fake-docker-"))
        script = _fake_docker / "docker"
        script.write_text(
            "#!/bin/sh\n"
            'echo "docker is not for a test that is not marked integration or openshell" >&2\n'
            f'printf \'%s\\n\' "$*" >> "{_fake_docker}/calls"\n'
            "exit 1\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
    return _fake_docker


def _with_fake_docker_first(path: str) -> str:
    """``path`` with the fake docker's directory in front, once."""
    where = str(fake_docker())
    if path.startswith(where + os.pathsep):
        return path
    return where + os.pathsep + path


def _without_path_entry(path: str, entry: str) -> str:
    """``path`` with every exact ``entry`` segment removed."""
    return os.pathsep.join(p for p in path.split(os.pathsep) if p != entry)


def _is_the_default_suite(config: pytest.Config) -> bool:
    """Whether this run selects nothing marked ``integration`` or ``openshell``, as the
    default run does: its mark expression is the one ``addopts`` gives."""
    asked = config.getoption("markexpr")
    return bool(asked) and asked in config.getini("addopts")


def pytest_sessionstart(session: pytest.Session) -> None:
    global _active_sessions
    _active_sessions += 1
    if _is_the_default_suite(session.config):
        os.environ["PATH"] = _with_fake_docker_first(os.environ.get("PATH", ""))


# Last of the sessions' ends, after pytest has finished with its temporary directories: the
# session's own root is not to be taken away from under them. It is the session's own: one
# that runs pytest again in this process ends only itself.
@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    global _active_sessions, _fake_docker
    _active_sessions = max(0, _active_sessions - 1)
    if _active_sessions == 0 and _fake_docker is not None:
        if "PATH" in os.environ:
            os.environ["PATH"] = _without_path_entry(os.environ["PATH"], str(_fake_docker))
        shutil.rmtree(_fake_docker, ignore_errors=True)
        _fake_docker = None
    own = session.config.stash.get(_own_temps, None)
    if own is not None:
        own.take_away()
        del session.config.stash[_own_temps]


@pytest.fixture(autouse=True)
def no_real_docker(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Every test not marked ``integration`` or ``openshell``: the fake docker first on the
    PATH, and an error on any call made to it while the test runs."""
    if {mark.name for mark in request.node.iter_markers()} & set(LIVE_MARKERS):
        yield
        return
    calls = fake_docker() / "calls"
    monkeypatch.setenv("PATH", _with_fake_docker_first(os.environ.get("PATH", "")))
    before = calls.read_text(encoding="utf-8") if calls.exists() else ""
    yield
    after = calls.read_text(encoding="utf-8") if calls.exists() else ""
    if after != before:
        pytest.fail(f"this test called docker:\n{after[len(before) :].rstrip()}", pytrace=False)


@dataclass(frozen=True)
class GitRepo:
    """A real repository in a temporary directory, built through the git CLI."""

    path: Path

    def git(self, *args: str) -> str:
        done = subprocess.run(["git", "-C", str(self.path), *args], check=True, capture_output=True)
        # Decoded by hand: text mode would turn a CRLF in a diff into a bare newline.
        return done.stdout.decode("utf-8", "surrogateescape")

    def commit(self, files: Mapping[str, str | None], message: str = "change") -> str:
        """Write the files (``None`` deletes one), commit them all, and return the new SHA."""
        for name, text in files.items():
            target = self.path / name
            if text is None:
                target.unlink()
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD").strip()


@pytest.fixture
def git_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> GitRepo:
    """An empty repository on ``main``. The process environment is isolated from the machine's
    git config and carries a fixed author, committer and date, so commits are reproducible and
    every git call a test makes (the repository's own or the code under test's) sees it."""
    for name, value in GIT_ENV.items():
        monkeypatch.setenv(name, value)
    path = tmp_path / "repo"
    path.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    return GitRepo(path)


_ROOT = Path(__file__).resolve().parents[1]


def serve_the_unmutated_package() -> None:
    """Under ``mutmut``, make ``assay.__file__`` name the package mutmut did not mutate.

    mutmut runs the tests from ``mutants/``, a copy of the tree in which every function is
    wrapped so that a call can be sent to a mutant, and the wrapped files import mutmut.
    The gateway's entry point runs by a bare ``python -S``, out of a copy of the package
    that ``stage_gateway_payload`` makes beside ``assay.__file__``, and a bare interpreter
    has no mutmut to import. So from here on that copy is made from the original package,
    which stands beside the copy of the tree, and the gateway's side of those tests is the
    unmutated one. The harness's side, in this process, is still mutated and still traced.

    Anywhere else, and in a copy with no original beside it, the package is left as it is.
    """
    imported_from = Path(assay.__file__).resolve()
    cwd = Path.cwd().resolve()
    if cwd.name != _MUTMUT_COPY or not imported_from.is_relative_to(cwd):
        return
    original = cwd.parent / imported_from.relative_to(cwd)
    if original.is_file():
        assay.__file__ = str(original)


_MUTMUT_COPY = "mutants"  # the directory mutmut copies the tree to, and runs the tests in


@dataclass(frozen=True)
class _OwnTemps:
    """A session's own temporary root, and the root pytest was given before it."""

    root: Path
    given: str | None

    def take_away(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)
        if self.given is None:
            os.environ.pop("PYTEST_DEBUG_TEMPROOT", None)
        else:
            os.environ["PYTEST_DEBUG_TEMPROOT"] = self.given


# Where a session keeps the root it made, for it alone to take away when it ends.
_own_temps: pytest.StashKey[_OwnTemps] = pytest.StashKey()


def keep_temps_apart(config: pytest.Config) -> None:
    """Under ``mutmut``, keep this session's temporary files under a root of its own.

    mutmut runs as many sessions at once as the machine has processors, and pytest has them
    all keep their temporary files under one directory for the user. There each session, as
    it starts, re-makes the link ``pytest-current``, and at its end takes the link away if
    what it points at is gone. A session that looks at what the link points at in the moment
    another has taken the link away and not made it again takes it away itself, and ends on
    ``FileNotFoundError`` before it has said anything of its mutant. So a root of the
    session's own is made before anything is collected, under the one pytest was given or
    else under the machine's, and kept with the session: when the session ends it is taken
    away, and the process has its environment back for the session that follows it in the
    same process.
    """
    if Path.cwd().resolve().name != _MUTMUT_COPY:
        return
    given = os.environ.get("PYTEST_DEBUG_TEMPROOT")
    root = Path(tempfile.mkdtemp(prefix="pytest-mutmut-", dir=given or None))
    config.stash[_own_temps] = _OwnTemps(root, given)
    os.environ["PYTEST_DEBUG_TEMPROOT"] = str(root)


def pytest_configure(config: pytest.Config) -> None:
    """Make the repository's own scripts (``tools/``) importable by name from the tests; under
    mutmut, make the gateway's payload one a bare interpreter can import, and keep the
    sessions it runs at once out of one another's temporary files."""
    if str(_ROOT) not in sys.path:
        sys.path.insert(0, str(_ROOT))
    serve_the_unmutated_package()
    keep_temps_apart(config)
