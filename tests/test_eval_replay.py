"""What a trial keeps for replay, and what never reaches it (EV15, 1 of 2).

Through ``run_eval`` on the scripted sandbox and adapter, with a real catalog: the policy of
``replay.store``, the scrub, and the cap of ``replay.max_mb``. Reading it back and printing
it is the second part.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import quote

from test_eval_run import _pass_log, _seed_env

from assay.catalog.store import FileCatalog
from assay.eval.adapters.base import (
    AgentProcessResult,
    AgentReport,
    HarnessAdapter,
    Invocation,
    ReplayEvent,
    TrialContext,
)
from assay.eval.grader import Grader
from assay.eval.run import run_eval
from assay.eval.sandbox.base import ExecResult, SandboxError, SandboxHandle
from assay.eval.store import EvalArtifact, EvalStore, EvalTrial
from assay.eval.types import EvalConfig, HarnessSpec, ReplaySpec
from assay.testing.fake_adapter import FakeAdapter, FakeAdapterStep
from assay.testing.fake_sandbox import FakeBackend, FakeExecStep, FakeHandle
from assay.testing.fake_testrunner import FakeTestRunner

_TYPES = ("agent_stdout", "agent_stderr", "transcript")
# ``replay.max_mb`` cannot be set below one.
_CAP = 1024 * 1024
_EVENTS = (
    ReplayEvent(seq=1, kind="message", text="looking at add()"),
    ReplayEvent(seq=2, kind="tool_call", text="edit app.py"),
)


def _fail_log() -> str:
    return json.dumps(
        {
            "exitcode": 1,
            "tests": [
                {"nodeid": "tests/test_app.py::test_f2p", "outcome": "failed"},
                {"nodeid": "tests/test_app.py::test_p2p", "outcome": "passed"},
            ],
            "summary": {"total": 2},
        }
    )


def _fix(work: Path) -> None:
    (work / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")


def _says(stdout: str, stderr: str = "", fix: Callable[[Path], None] = _fix) -> list[FakeExecStep]:
    """Steps for two trials whose agent prints ``stdout`` and ``stderr``, and fixes ``add``."""
    said = ExecResult(0, False, stdout, stderr, False, 0.1)
    return [FakeExecStep(said, mutate=fix) for _ in range(2)]


def _step(events: Sequence[ReplayEvent]) -> FakeAdapterStep:
    return FakeAdapterStep(
        invocation=Invocation(argv=("/bin/ok",), env={}, stdin=None, files={}),
        report=AgentReport(usage=None, events=tuple(events), crashed=False),
    )


def _scripted(events: Sequence[ReplayEvent]) -> FakeAdapter:
    """An adapter that reports the same ``events`` for each trial."""
    step = _step(events)
    return FakeAdapter(script=[step, step])


class _Transcribes(FakeAdapter):
    """An adapter whose transcript is the agent's stdout, as one message."""

    def report(self, ctx: TrialContext, result: AgentProcessResult) -> AgentReport:
        said = super().report(ctx, result)
        return replace(said, events=(ReplayEvent(seq=1, kind="message", text=result.stdout),))


def _transcribing() -> _Transcribes:
    step = _step(())
    return _Transcribes(script=[step, step])


class _SaysItsPlaceholder(FakeBackend):
    """A sandbox whose agent prints the placeholder it was given, and remembers what it said."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.said: list[str] = []

    def exec(self, handle: SandboxHandle, argv: Sequence[str], **kwargs: Any) -> ExecResult:
        assert isinstance(handle, FakeHandle)
        ran = super().exec(handle, argv, **kwargs)
        self.said.append(f"my token is {handle.vars['credential']}\n")
        return replace(ran, stdout=ran.stdout + self.said[-1], stderr=ran.stderr + self.said[-1])


def _run(
    tmp_path: Path,
    *,
    sandbox: FakeBackend,
    adapter: HarnessAdapter | Callable[[HarnessSpec], HarnessAdapter],
    replay: dict[str, Any] | None = None,
    secrets: Sequence[str] = (),
    credentialed: bool = False,
) -> tuple[EvalConfig, str]:
    """One arm, one epoch, two tasks: the first trial passes and the second fails its tests."""
    cfg, trees = _seed_env(tmp_path, n_tasks=2, with_cred=credentialed, with_upstream=credentialed)
    if replay is not None:
        cfg = replace(cfg, replay=ReplaySpec(**replay))
    out = run_eval(
        cfg,
        arms=["arm-a"],
        epochs=1,
        adapter_factory=adapter if callable(adapter) else (lambda _spec: adapter),
        sandbox=sandbox,
        trees=trees,
        grader=Grader(FakeTestRunner([(0, _pass_log()), (1, _fail_log())])),
        secrets=secrets,
        # A credentialed run refuses to start without a probe that passes.
        egress_preflight=(lambda _image: True) if credentialed else None,
    )
    assert out.run_id is not None, out.message
    return cfg, out.run_id


_Kept = dict[str, tuple[bytes, EvalArtifact]]


def _stored(cat: FileCatalog, store: EvalStore, trial_id: str) -> _Kept:
    return {art.kind: (cat.get_blob(art.blob_ref), art) for art in store.artifacts(trial_id)}


def _by_outcome(cfg: EvalConfig, run_id: str) -> dict[str, tuple[EvalTrial, _Kept]]:
    """The run's trials by outcome, each with what was kept for it."""
    with FileCatalog(cfg.catalog_path()) as cat:
        store = EvalStore(cat)
        return {
            row.outcome or "": (row, _stored(cat, store, row.trial_id))
            for row in store.trials(run_id, "arm-a")
        }


def test_with_store_all_stdout_stderr_and_the_adapters_events_are_stored(
    tmp_path: Path,
) -> None:
    cfg, run_id = _run(
        tmp_path,
        sandbox=FakeBackend(script=_says("agent says hello\n", "a warning\n")),
        adapter=_scripted(_EVENTS),
        replay={"store": "all"},
    )
    kept = _by_outcome(cfg, run_id)
    # The trial that passed and the trial that failed.
    assert set(kept) == {"passed", "failed_tests"}
    for _, stored in kept.values():
        assert set(stored) == set(_TYPES)
        assert stored["agent_stdout"][0] == b"agent says hello\n"
        assert stored["agent_stderr"][0] == b"a warning\n"
        lines = stored["transcript"][0].decode("utf-8").splitlines()
        assert [json.loads(line) for line in lines] == [
            {"seq": 1, "kind": "message", "text": "looking at add()"},
            {"seq": 2, "kind": "tool_call", "text": "edit app.py"},
        ]
        assert all(art.redacted and not art.truncated for _, art in stored.values())


def test_with_store_none_nothing_is_stored(tmp_path: Path) -> None:
    cfg, run_id = _run(
        tmp_path,
        sandbox=FakeBackend(script=_says("hello\n", "a warning\n")),
        adapter=_scripted(_EVENTS),
        replay={"store": "none"},
    )
    kept = _by_outcome(cfg, run_id)
    assert set(kept) == {"passed", "failed_tests"}
    assert all(stored == {} for _, stored in kept.values())


def test_with_store_failures_only_a_trial_that_did_not_pass_keeps_them(tmp_path: Path) -> None:
    cfg, run_id = _run(
        tmp_path,
        sandbox=FakeBackend(script=_says("hello\n", "a warning\n")),
        adapter=_scripted(_EVENTS),
        replay={"store": "failures"},
    )
    kept = _by_outcome(cfg, run_id)
    assert set(kept) == {"passed", "failed_tests"}
    assert kept["passed"][1] == {}
    assert set(kept["failed_tests"][1]) == set(_TYPES)


def test_an_adapter_with_no_events_leaves_no_transcript(tmp_path: Path) -> None:
    cfg, run_id = _run(
        tmp_path,
        sandbox=FakeBackend(script=_says("hello\n")),
        adapter=_scripted(()),
        replay={"store": "all"},
    )
    for _, stored in _by_outcome(cfg, run_id).values():
        assert set(stored) == {"agent_stdout", "agent_stderr"}


def test_a_trial_whose_agent_never_ran_keeps_nothing(tmp_path: Path) -> None:
    # It did not pass, so the failures policy keeps it. But there is no output to keep.
    down = FakeExecStep(ExecResult(0, False, "", "", False, 0.0), raise_error=SandboxError("down"))
    cfg, run_id = _run(
        tmp_path,
        sandbox=FakeBackend(script=[down] * 6),
        adapter=_scripted(_EVENTS),
        replay={"store": "failures"},
    )
    kept = _by_outcome(cfg, run_id)
    assert set(kept) == {"infra_error"}
    assert all(stored == {} for _, stored in kept.values())


_SECRET = "sk-live-abc123/+=?"
_REPO_TOKEN = "repo-token-xyz"


def test_a_registered_secret_never_reaches_anything_stored(tmp_path: Path) -> None:
    # Plain, percent-encoded, the sandbox's own placeholder, and one written into the patch:
    # all in what the agent printed. None in what is kept. The arm has a credential, so that
    # there is a placeholder.
    said = f"token {_SECRET} and {quote(_SECRET, safe='')} for {_REPO_TOKEN}\n"

    def _leaky_fix(work: Path) -> None:
        (work / "app.py").write_text(f"x = 1  # {_SECRET}\n", encoding="utf-8")

    sandbox = _SaysItsPlaceholder(script=_says(said, said, fix=_leaky_fix))
    cfg, run_id = _run(
        tmp_path,
        sandbox=sandbox,
        adapter=_transcribing(),
        secrets=[_SECRET, _REPO_TOKEN],
        credentialed=True,
    )
    # What the agent printed did hold the placeholder, and so did what the adapter made of it.
    assert any("fake-placeholder-" in line for line in sandbox.said)

    with FileCatalog(cfg.catalog_path()) as cat:
        store = EvalStore(cat)
        rows = store.trials(run_id, "arm-a")
        assert len(rows) == 2
        for row in rows:
            kept = [
                cat.get_blob(ref) for ref in (row.patch_ref, row.agent_log_ref) if ref is not None
            ]
            assert len(kept) == 2, "the patch and the agent log are stored, as before"
            kept += [blob for blob, _ in _stored(cat, store, row.trial_id).values()]
            assert len(kept) == 5
            for blob in kept:
                text = blob.decode("utf-8")
                assert _SECRET not in text
                assert quote(_SECRET, safe="") not in text
                assert _REPO_TOKEN not in text
                assert "fake-placeholder-" not in text
            # Scrubbed, not dropped.
            transcript = _stored(cat, store, row.trial_id)["transcript"][0].decode("utf-8")
            assert "***" in transcript


def test_over_max_mb_a_stream_is_cut_on_a_character_boundary_and_its_row_says_so(
    tmp_path: Path,
) -> None:
    # "€" is three bytes in UTF-8, and one megabyte is not a multiple of three. A cut that
    # did not mind characters would leave the first byte of one at the end.
    cfg, run_id = _run(
        tmp_path,
        sandbox=FakeBackend(script=_says("€" * 400_000, "short\n")),
        adapter=_scripted(()),
        replay={"store": "all", "max_mb": 1},
    )
    for _, stored in _by_outcome(cfg, run_id).values():
        assert set(stored) == {"agent_stdout", "agent_stderr"}
        blob, art = stored["agent_stdout"]
        assert art.truncated is True
        assert len(blob) == _CAP - 1
        assert len(blob.decode("utf-8")) == 349_525
        assert stored["agent_stderr"] == (
            b"short\n",
            replace(art, kind="agent_stderr", truncated=False),
        )

    # At the cap is not over it.
    cfg, run_id = _run(
        tmp_path / "at",
        sandbox=FakeBackend(script=_says("a" * _CAP)),
        adapter=_scripted(()),
        replay={"store": "all", "max_mb": 1},
    )
    for _, stored in _by_outcome(cfg, run_id).values():
        assert set(stored) == {"agent_stdout", "agent_stderr"}
        assert stored["agent_stdout"][1].truncated is False
        assert len(stored["agent_stdout"][0]) == _CAP


def test_a_transcript_is_cut_between_events_and_its_row_says_so(tmp_path: Path) -> None:
    # The second event would take the blob over one megabyte. It is left out whole, so that
    # every line the blob holds is a whole event; so is the third, after it.
    events = (
        ReplayEvent(1, "message", "a" * 600_000),
        ReplayEvent(2, "tool_call", "b" * 600_000),
        ReplayEvent(3, "tool_result", "done"),
    )
    cfg, run_id = _run(
        tmp_path,
        sandbox=FakeBackend(script=_says("hello\n")),
        adapter=_scripted(events),
        replay={"store": "all", "max_mb": 1},
    )
    for _, stored in _by_outcome(cfg, run_id).values():
        assert set(stored) == set(_TYPES)
        blob, art = stored["transcript"]
        assert art.truncated is True
        lines = blob.decode("utf-8").splitlines()
        assert [json.loads(line)["seq"] for line in lines] == [1]
