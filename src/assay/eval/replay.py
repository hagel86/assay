"""What a trial keeps so that its session can be read again (EV15)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass

from assay.catalog.store import FileCatalog
from assay.eval.adapters.base import ReplayEvent
from assay.eval.store import EvalArtifact, EvalStore, EvalTrial
from assay.eval.types import ReplaySpec
from assay.types import Outcome

STDOUT = "agent_stdout"
STDERR = "agent_stderr"
TRANSCRIPT = "transcript"


def keeps(replay: ReplaySpec, outcome: Outcome) -> bool:
    """Whether ``replay.store`` has a trial that ended ``outcome`` kept."""
    if replay.store == "none":
        return False
    return replay.store == "all" or outcome is not Outcome.PASSED


def _cut(data: bytes, cap: int) -> tuple[bytes, bool]:
    """``data`` up to ``cap`` bytes, and whether it was over."""
    if len(data) <= cap:
        return data, False
    # Decoding drops the character the cut ran into, if it ran into one.
    return data[:cap].decode("utf-8", errors="ignore").encode("utf-8"), True


def _put(store: EvalStore, trial_id: str, kind: str, data: bytes, cap: int) -> EvalArtifact:
    data, truncated = _cut(data, cap)
    return store.put_artifact(trial_id, kind, data, truncated=truncated)


def transcript_lines(events: Sequence[ReplayEvent]) -> list[bytes]:
    """The transcript, one JSON object a line: ``seq``, ``kind`` and ``text``."""
    return [
        (json.dumps({"seq": event.seq, "kind": event.kind, "text": event.text}) + "\n").encode(
            "utf-8"
        )
        for event in events
    ]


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
    """Store what the agent printed and did, as the run's ``replay`` block says to.

    Nothing for a trial the policy does not keep. Otherwise the stdout and the stderr,
    whatever they hold, and the transcript when there are events. Each is cut to
    ``replay.max_mb`` if it is over, and its row says so. A transcript is cut between
    events, so that every line it holds is a whole one; an event too big for the cap on
    its own is left out.

    The text must already have been scrubbed: nothing here knows a secret.
    """
    if not keeps(replay, outcome):
        return ()
    cap = replay.max_mb * 1024 * 1024
    stored = [
        _put(store, trial_id, STDOUT, stdout.encode("utf-8"), cap),
        _put(store, trial_id, STDERR, stderr.encode("utf-8"), cap),
    ]
    lines = transcript_lines(events)
    if lines:
        kept = bytearray()
        truncated = False
        for line in lines:
            if len(kept) + len(line) > cap:
                truncated = True
                break
            kept += line
        stored.append(store.put_artifact(trial_id, TRANSCRIPT, bytes(kept), truncated=truncated))
    return tuple(stored)


class BadTranscript(ValueError):
    """A stored transcript that does not read as events."""


def load_transcript(catalog: FileCatalog, artifact: EvalArtifact) -> str:
    """The stored transcript, exactly as it was stored: JSON Lines."""
    return catalog.get_blob(artifact.blob_ref).decode("utf-8")


def decode_events(text: str) -> tuple[ReplayEvent, ...]:
    """The events of a stored transcript, in stored order."""
    events: list[ReplayEvent] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            fields = json.loads(line)
            events.append(ReplayEvent(seq=fields["seq"], kind=fields["kind"], text=fields["text"]))
        except (ValueError, KeyError, TypeError) as exc:
            raise BadTranscript(f"line {number} is not an event") from exc
    return tuple(events)


@dataclass(frozen=True)
class PatchStats:
    files: int
    insertions: int
    deletions: int


def patch_stats(patch: str) -> PatchStats:
    """Files touched, lines added and lines removed, read off a unified diff."""
    files = insertions = deletions = 0
    for line in patch.splitlines():
        if line.startswith("diff --git "):
            files += 1
        elif line.startswith("+") and not line.startswith("+++"):
            insertions += 1
        elif line.startswith("-") and not line.startswith("---"):
            deletions += 1
    return PatchStats(files, insertions, deletions)


def render_timeline(
    trial: EvalTrial,
    events: Sequence[ReplayEvent],
    *,
    truncated: bool = False,
    patch: str = "",
) -> str:
    """The trial's transcript as something to read: the events, then how the trial ended.

    An event that runs over several lines is one event, its later lines kept under its
    first.
    """
    lines = [f"run {trial.run_id}  arm {trial.arm_id}  task {trial.task_id}  epoch {trial.epoch}"]
    for event in events:
        first, *rest = event.text.split("\n")
        lead = f"[{event.seq}] {event.kind}: "
        lines.append(lead + first)
        lines.extend(" " * len(lead) + more for more in rest)
    if truncated:
        lines.append("(transcript truncated: later events were not kept)")
    lines.append("")
    ended = trial.outcome or trial.status
    if trial.error_code:
        ended += f"  ({trial.error_code})"
    lines.append(f"outcome: {ended}")
    stats = patch_stats(patch) if patch else None
    if stats is None:
        lines.append("patch: none")
    else:
        files = "file" if stats.files == 1 else "files"
        lines.append(f"patch: {stats.files} {files}, +{stats.insertions} -{stats.deletions}")
    return "\n".join(lines) + "\n"
