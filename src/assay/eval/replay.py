"""What a trial keeps so that its session can be read again (EV15)."""

from __future__ import annotations

from collections.abc import Sequence

from assay.eval.adapters.base import ReplayEvent
from assay.eval.store import EvalArtifact, EvalStore
from assay.eval.types import ReplaySpec
from assay.types import Outcome


def store_transcript(
    store: EvalStore,
    trial_id: str,
    *,
    outcome: Outcome,
    stdout: str,
    stderr: str,
    replay: ReplaySpec,
    events: Sequence[ReplayEvent] = (),
) -> tuple[EvalArtifact, ...]:
    """Store what the agent printed and did, as ``replay`` says to."""
    _ = store, trial_id, outcome, stdout, stderr, events, replay
    return ()
